"""Daily PoolRiskSnapshot: one measured risk row per paper pool and trading day.

Design: docs/04/pantheon_paper_risk_management_2026-11-24/SD_PAPER_RISK_MANAGEMENT_2026-11-24.md 3.1.

Measurement only. Nothing here is read by an order, sizing, admission, allocation, approval
or policy path. ``risk_budget_factor`` is recorded with its inputs and applied by nothing
(operator decision Q4: first quarter record-only).

Every value comes from facts the telemetry owner already holds: the paper valuation event
(equity, cash, positions at the marks), the governed calendar evidence carried on the marks,
and the limits of the bound risk policy stamped on the valuation event. A value that cannot
be computed is ``None`` with a reason in ``nulls``; it is never zero and never carried
forward. History dependent fields are recomputed from the whole retained series after every
write, so replays, duplicates, out-of-order events and restarts converge on the same rows.
"""

from __future__ import annotations

import hashlib
import bisect
import functools
import json
import logging
import math
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from services.capital.risk_policy import LADDER_REDUCE_ONLY, drawdown_ladder_step

_LOG = logging.getLogger(__name__)
SCHEMA_VERSION = "pool_risk_snapshot.v1"
RETENTION_TRADING_DAYS = 400
WINDOW_DAYS = 20
OBSERVATION_ROWS = 20  # the most a consumer or a daily-cycle prompt is given
PERIODS_PER_YEAR = 252
CVAR_TAIL = 0.05
# Governed close per market. A row is written only after this local close.
_CLOSES = {"TW": ("Asia/Taipei", time(13, 30))}
_DEFAULT_MARKET = "TW"
_BASE_FIELDS = (
    "as_of", "pool_id", "persona_capital_binding_id", "policy_ref", "equity", "initial_cash",
    "gross_notional", "net_notional", "cash", "top_name_notional", "gross_limit",
    "drawdown_limit", "drawdown_warn_limit", "equity_basis", "calendar_basis", "nulls_base",
)


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


# A full journal is compared with every retained row, so the same few hundred strings are read
# millions of times per pass. Results are immutable and depend on the string alone.
_TIME_CACHE_SIZE = 8192


def _parse(value: Any) -> Optional[datetime]:
    return _parse_text(value) if isinstance(value, str) else None


@functools.lru_cache(maxsize=_TIME_CACHE_SIZE)
def _parse_text(value: str) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def holidays_from_marks(mark_refs: Sequence[Mapping[str, Any]]) -> tuple[set[date], Optional[str]]:
    """Holidays and market from the governed calendar evidence on the marks, if any."""
    holidays: set[date] = set()
    market = None
    for ref in mark_refs or ():
        evidence = ref.get("calendar_evidence") if isinstance(ref, Mapping) else None
        if not isinstance(evidence, Mapping):
            continue
        market = market or evidence.get("market")
        for day in (evidence.get("holidays") or {}):
            try:
                holidays.add(date.fromisoformat(day))
            except (TypeError, ValueError):
                continue
    return holidays, market


@lru_cache(maxsize=2048)
def _governed_session(day: date) -> bool:
    # The governed catalog is constant in-process; re-parsing it per row dominated replay time.
    from services.execution.lean_runtime.instrument_candidates import is_trading_day as governed
    return bool(governed(day, ()))


def is_trading_day(day: date, holidays: set[date]) -> bool:
    return day not in holidays and _governed_session(day)


def _market_close(day: date, market: str) -> Optional[datetime]:
    zone = _CLOSES.get(market)
    if zone is None:
        return None
    return datetime.combine(day, zone[1], tzinfo=ZoneInfo(zone[0])).astimezone(timezone.utc)


def _digest(base: Mapping[str, Any]) -> str:
    text = json.dumps({k: base.get(k) for k in _BASE_FIELDS}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def build_base(*, valuation: Mapping[str, Any], metadata: Mapping[str, Any], pool_id: Any,
               binding: Any, event_created_at: Any) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Base facts of a closing row from one known owner valuation, or (None, reason).

    ``valuation`` is the retained quarter-equity observation (status known); ``metadata`` the
    valuation event metadata that carries position_facts and risk_policy_facts.
    """
    if not pool_id:
        return None, "pool_id_missing"
    refs = valuation.get("mark_refs") or []
    holidays, market = holidays_from_marks(refs)
    market = market or _DEFAULT_MARKET
    calendar_basis = "governed_calendar_evidence" if holidays or any(
        isinstance(r, Mapping) and r.get("calendar_evidence") for r in refs) else "weekday_default_no_evidence"
    mark_days = [_parse(r.get("as_of")) for r in refs if isinstance(r, Mapping)]
    mark_days = [m for m in mark_days if m]
    as_of = _parse(valuation.get("as_of"))
    if as_of is None:
        return None, "valuation_as_of_missing"
    day = (max(mark_days) if mark_days else as_of).date()
    if not is_trading_day(day, holidays):
        return None, "not_a_trading_day"
    close = _market_close(day, market)
    created = _parse(event_created_at)
    if close is None:
        return None, "market_close_unknown"
    if created is None or created < close:
        return None, "before_market_close"
    return _base_row(day, valuation, metadata, pool_id, binding, calendar_basis, "owner_valuation"), None


def _extract_policy_fields(
    policy: Any,
) -> tuple[dict[str, Any], Optional[float], Optional[float], Optional[float], dict[str, str], Optional[dict[str, Any]]]:
    policy = policy if isinstance(policy, Mapping) else {}
    ref = {k: policy.get(k) for k in ("risk_policy_id", "risk_policy_version", "risk_policy_digest")}
    if not all(ref.values()):
        ref = {"unavailable_reason": policy.get("unavailable_reason") or "risk_policy_facts_missing"}
    elif policy.get("_basis"):
        ref["basis"] = policy["_basis"]
    nulls: dict[str, str] = {}
    gross_limit = _finite(policy.get("gross_limit"))
    gross_limit = gross_limit if gross_limit and gross_limit > 0 else None
    if gross_limit is None:
        nulls["gross_limit"] = "policy_gross_limit_missing"
    dd_limit = _finite(policy.get("drawdown_risk_off"))
    dd_limit = dd_limit if dd_limit and dd_limit > 0 else None
    if dd_limit is None:
        nulls["drawdown_limit"] = "policy_drawdown_risk_off_missing"
    dd_warn = _finite(policy.get("drawdown_warn"))
    dd_warn = dd_warn if dd_warn and dd_warn > 0 else None
    seen_unavailable = policy.get("_unavailable") if "risk_policy_id" in ref else None
    unavail = dict(seen_unavailable) if isinstance(seen_unavailable, Mapping) else None
    return ref, gross_limit, dd_limit, dd_warn, nulls, unavail


def _policy_from_row(row: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    if not _policy_resolved(row):
        return None
    ref = row["policy_ref"]
    out: dict[str, Any] = {
        "risk_policy_id": ref.get("risk_policy_id"),
        "risk_policy_version": ref.get("risk_policy_version"),
        "risk_policy_digest": ref.get("risk_policy_digest"),
    }
    if row.get("gross_limit") is not None:
        out["gross_limit"] = row.get("gross_limit")
    if row.get("drawdown_limit") is not None:
        out["drawdown_risk_off"] = row.get("drawdown_limit")
    if row.get("drawdown_warn_limit") is not None:
        out["drawdown_warn"] = row.get("drawdown_warn_limit")
    if ref.get("basis"):
        out["_basis"] = ref["basis"]
    return out


def _base_row(day: date, valuation: Mapping[str, Any], metadata: Mapping[str, Any], pool_id: Any,
              binding: Any, calendar_basis: str, equity_basis: str) -> dict[str, Any]:
    nulls: dict[str, str] = {}
    equity = _finite(valuation.get("equity")) if valuation else None
    if equity is None or equity <= 0:
        equity = None
        nulls["equity"] = "no_known_owner_valuation"
    facts = (metadata or {}).get("position_facts")
    gross = net = top = None
    if isinstance(facts, list):
        notionals = [_finite(f.get("notional")) for f in facts if isinstance(f, Mapping)]
        if all(n is not None for n in notionals):
            gross = round(sum(abs(n) for n in notionals), 6)
            net = round(sum(notionals), 6)
            top = round(max((abs(n) for n in notionals), default=0.0), 6)
        else:
            for key in ("gross_notional", "net_notional", "top_name_notional"):
                nulls[key] = "position_mark_missing"
    elif valuation and not valuation.get("mark_refs"):
        gross = net = top = 0.0  # a flat book holds nothing: a fact, not a default
    else:
        for key in ("gross_notional", "net_notional", "top_name_notional"):
            nulls[key] = "position_facts_missing"
    ref, gross_limit, dd_limit, dd_warn, policy_nulls, seen_unavailable = _extract_policy_fields(
        (metadata or {}).get("risk_policy_facts")
    )
    nulls.update(policy_nulls)
    cash = _finite((valuation or {}).get("cash"))
    if cash is None:
        cash = _finite((metadata or {}).get("ledger_cash"))
    if cash is None:
        nulls["cash"] = "cash_missing"
    extra = {"policy_unavailable": seen_unavailable} if seen_unavailable is not None else {}
    return {
        **extra,
        "as_of": day.isoformat(), "pool_id": str(pool_id),
        "persona_capital_binding_id": binding, "policy_ref": ref,
        "equity": equity, "initial_cash": _finite((valuation or {}).get("initial_cash")),
        "gross_notional": gross, "net_notional": net, "cash": cash, "top_name_notional": top,
        "gross_limit": gross_limit, "drawdown_limit": dd_limit,
        "drawdown_warn_limit": dd_warn,
        "equity_basis": equity_basis, "calendar_basis": calendar_basis, "nulls_base": nulls,
        "valuation_as_of": (valuation or {}).get("as_of"),
    }


def build_idle_base(*, day: date, valuation: Optional[Mapping[str, Any]], metadata: Mapping[str, Any],
                    pool_id: Any, binding: Any, holidays: set[date], never_filled: bool,
                    calendar_basis: Optional[str] = None) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """A flat book after the close: nothing held, equity is the cash ledger's own value."""
    if not pool_id:
        return None, "pool_id_missing"
    if not is_trading_day(day, holidays):
        return None, "not_a_trading_day"
    basis = "flat_cash_ledger"
    base_valuation: dict[str, Any] = dict(valuation or {})
    if never_filled and base_valuation.get("initial_cash") is not None:
        base_valuation.setdefault("equity", base_valuation["initial_cash"])
        base_valuation["equity"] = base_valuation["initial_cash"]
        base_valuation["cash"] = base_valuation["initial_cash"]
        basis = "flat_never_filled_initial_cash"
    elif base_valuation.get("equity") is None and base_valuation.get("cash") is not None:
        base_valuation["equity"] = base_valuation["cash"]
    base_valuation["mark_refs"] = []
    cal_basis = (
        calendar_basis
        if calendar_basis is not None
        else ("weekday_default_no_evidence" if not holidays else "governed_calendar_evidence")
    )
    row = _base_row(day, base_valuation, {**(metadata or {}), "position_facts": []}, pool_id, binding,
                    cal_basis, basis)
    return row, None


def _returns(rows: Sequence[Mapping[str, Any]], holidays: set[date]) -> list[tuple[float, float]]:
    """(return, pnl) between consecutive trading days that both have equity; gaps break the series."""
    out = []
    for prev, cur in zip(rows, rows[1:]):
        if (prev.get("equity") or 0.0) <= 0 or (cur.get("equity") or 0.0) <= 0:
            out.append(None)
            continue
        expected = date.fromisoformat(prev["as_of"]) + timedelta(days=1)
        while not is_trading_day(expected, holidays):
            expected += timedelta(days=1)
        if expected != date.fromisoformat(cur["as_of"]):
            out.append(None)
            continue
        out.append((cur["equity"] / prev["equity"] - 1.0, cur["equity"] - prev["equity"]))
    return out


def _stdev(values: Sequence[float]) -> float:
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def finalize(rows: list[dict[str, Any]], *, holidays: Optional[set[date]] = None,
             budget_full: Optional[float] = None, unseen_until: Optional[str] = None) -> list[dict[str, Any]]:
    """Recompute every history dependent field from the retained series (deterministic).

    ``unseen_until`` is the latest day of an account read nothing retained may measure: no peak is
    bounded while a retained row is that old. An unproven reading leaves every later ladder state unproven, and the peak too once a
    policy version change may or may not have reset it.
    """
    holidays = holidays or set()
    rows.sort(key=lambda r: r["as_of"])
    returns = _returns(rows, holidays)
    ladder: Optional[dict[str, Any]] = None
    peak = None
    proven_high = 0.0  # highest initial cash or equity a proven row shows
    refused_high = 0.0  # highest unproven peak bound that may be a read the ledger refused
    doubted = unbounded = False
    if unseen_until and len(rows) >= RETENTION_TRADING_DAYS and rows[0]["as_of"] > unseen_until:
        unseen_until = None  # retention dropped those days, and a full replay drops them too
    for index, row in enumerate(rows):
        nulls = dict(row.get("nulls_base") or {})
        equity = row.get("equity")
        if equity is not None and equity <= 0:  # no ratio or peak can be taken from it
            equity = None
            nulls["equity"] = "equity_not_positive"
        ladder_known = False
        unverified = bool(row.get("measurement_unverified"))
        unbounded = unbounded or bool(unseen_until)
        if equity is not None:
            ref = row.get("policy_ref") if isinstance(row.get("policy_ref"), Mapping) else {}
            policy_key = (f"{ref.get('risk_policy_id')}@{ref.get('risk_policy_version')}"
                          if ref.get("risk_policy_id") else "")
            warn, risk_off = row.get("drawdown_warn_limit"), row.get("drawdown_limit")
            thresholds = (warn, risk_off) if (warn and risk_off and 0.0 < warn < risk_off < 1.0) else None
            seed = row.get("initial_cash") if row.get("initial_cash") else None
            prior = ladder or {}
            if prior.get("policy_key") and policy_key and prior["policy_key"] != policy_key and (
                (doubted and equity < prior["peak"]) or (unverified and prior["state"] == LADDER_REDUCE_ONLY)
            ):  # only a reduce_only ladder resets its peak here, and whether it was one is not proven
                unbounded = True
            high = _finite(row.get("_peak_equity_candidate"))
            if high is not None and high > equity:  # an unproven higher reading still bounds later drawdown
                ladder, _ = drawdown_ladder_step(ladder, equity=high, thresholds=thresholds, policy_key=policy_key,
                                                 as_of=row["as_of"], seed_peak=seed)
            ladder, _ = drawdown_ladder_step(ladder, equity=equity, thresholds=thresholds, policy_key=policy_key,
                                             as_of=row["as_of"], seed_peak=seed)
            ladder_known = thresholds is not None
            peak = ladder["peak"]
            proven_high = max(proven_high, _finite(seed) or 0.0, 0.0 if row.get("measurement_unverified") else equity)
            refused_high = max(refused_high, _finite(row.get(_REFUSED_PEAK)) or 0.0)
        doubted = doubted or unverified
        ladder_known = ladder_known and not doubted and not unbounded
        row["peak_equity"] = peak if equity is not None and not unbounded else None
        if equity is None or peak is None:
            row["drawdown_pct"] = None
            nulls["drawdown_pct"] = nulls.get("equity", "equity_missing")
        elif unverified or unbounded:
            row["drawdown_pct"] = None
            nulls["drawdown_pct"] = row.get("measurement_unverified") or MEASUREMENT_UNVERIFIED
            ladder_known = False
        elif proven_high < peak <= refused_high:
            # Only unproven readings reach this peak, and the amount is one the journal also read: a
            # history where it happened and one where it did not persist the same legacy summary.
            row["drawdown_pct"] = None
            nulls["drawdown_pct"] = MEASUREMENT_UNVERIFIED
            ladder_known = False
        else:
            row["drawdown_pct"] = round(max(0.0, (peak - equity) / peak), 10)
        for key, field in (("gross_exposure", "gross_notional"), ("net_exposure", "net_notional"),
                           ("top_name_weight", "top_name_notional")):
            if equity is None or row.get(field) is None:
                row[key] = None
                nulls[key] = nulls.get(field) or nulls.get("equity", "equity_missing")
            else:
                row[key] = round(row[field] / equity, 10)
        row["leverage"] = row["gross_exposure"]
        if row["leverage"] is None:
            nulls["leverage"] = nulls.get("gross_exposure", "gross_exposure_missing")
        cash = row.get("cash")
        if cash is None or equity is None:
            row["cash_reserve_pct"] = None
            nulls["cash_reserve_pct"] = nulls.get("cash") or nulls.get("equity", "equity_missing")
        else:
            row["cash_reserve_pct"] = round(cash / equity, 10)
        gl, dl = row.get("gross_limit"), row.get("drawdown_limit")
        row["gross_utilisation"] = (round(row["gross_exposure"] / gl, 10)
                                    if row["gross_exposure"] is not None and gl else None)
        if row["gross_utilisation"] is None:
            nulls["gross_utilisation"] = nulls.get("gross_limit") or nulls.get("gross_exposure", "gross_exposure_missing")
        row["drawdown_utilisation"] = (round(row["drawdown_pct"] / dl, 10)
                                       if row["drawdown_pct"] is not None and dl else None)
        if row["drawdown_utilisation"] is None:
            nulls["drawdown_utilisation"] = nulls.get("drawdown_limit") or nulls.get("drawdown_pct", "drawdown_pct_missing")
        window = returns[max(0, index - WINDOW_DAYS):index]  # the WINDOW_DAYS returns ending at this row
        full = len(window) == WINDOW_DAYS and all(item is not None for item in window)
        if full:
            row["realized_vol_20d"] = round(_stdev([r for r, _ in window]) * math.sqrt(PERIODS_PER_YEAR), 10)
            pnls = sorted(p for _, p in window)
            tail = max(1, math.ceil(CVAR_TAIL * len(pnls)))
            row["cvar_95"] = round(sum(pnls[:tail]) / tail, 6)
        else:
            row["realized_vol_20d"] = row["cvar_95"] = None
            nulls["realized_vol_20d"] = nulls["cvar_95"] = "under_20_consecutive_returns"
        # Not derivable from the valuation event alone; named honestly rather than zero-filled.
        row["effective_bets"] = None
        nulls["effective_bets"] = "owned_by_pool_health_member_books"
        row["turnover_20d"] = None
        nulls["turnover_20d"] = "no_fill_notional_on_event"
        if ladder_known and ladder is not None:
            row["ladder_state"] = ladder["state"]
        else:
            row["ladder_state"] = None
            nulls["ladder_state"] = nulls.get("equity") or (
                MEASUREMENT_UNVERIFIED if doubted or unbounded else "policy_drawdown_ladder_missing")
        row["breaches"] = None
        nulls["breaches"] = "no_rejections_retained"
        row["nulls"] = nulls
        row["digest"] = _digest(row)
        row["schema_version"] = SCHEMA_VERSION
    attach_risk_budget_factor(rows, budget_full=budget_full)
    return rows


def attach_risk_budget_factor(rows: list[dict[str, Any]], *, budget_full: Optional[float]) -> None:
    """RECORD ONLY (Q4). Same definition as the allocation consumer: min(1, utilisation / budget_full).

    Computed from the trailing observation window; nothing that sizes, admits or allocates reads it.
    """
    for index, row in enumerate(rows):
        window = rows[max(0, index - OBSERVATION_ROWS + 1):index + 1]
        values = [r.get("gross_utilisation") for r in window]
        known = len(window) == OBSERVATION_ROWS and all(v is not None for v in values)
        # Owner-valued rows only: a placeholder row (no valuation) is heartbeat-derived and does not survive
        # heartbeat retention, so it must not shape the recorded inputs of a row that does.
        inputs = {"window_rows": sum(1 for r in window if r.get("equity") is not None), "budget_full": budget_full, "applied": False}
        if known and budget_full and budget_full > 0:
            mean = sum(values) / len(values)
            inputs["mean_gross_utilisation"] = round(mean, 10)
            row["risk_budget_factor"] = round(min(1.0, mean / budget_full), 8)
        else:
            row["risk_budget_factor"] = None
            inputs["reason"] = ("budget_full_unknown" if not budget_full else
                                "fewer_than_20_known_gross_utilisation_days")
        row["risk_budget_factor_inputs"] = inputs


_POLICY_ROW_FIELDS = ("policy_ref", "gross_limit", "drawdown_limit", "drawdown_warn_limit")
_POLICY_NULL_KEYS = ("gross_limit", "drawdown_limit")
_QUARANTINE_UNAVAILABLE_REASON = "pre_upgrade_row_policy_unverified"
_PRE_QUARANTINE_KEY = "_pre_quarantine_policy"


def _policy_resolved(row: Mapping[str, Any]) -> bool:
    ref = row.get("policy_ref")
    return isinstance(ref, Mapping) and bool(ref.get("risk_policy_id")) and not ref.get("unavailable_reason")


def _policy_unavailable(row: Mapping[str, Any]) -> bool:
    ref = row.get("policy_ref")
    return isinstance(ref, Mapping) and bool(ref.get("unavailable_reason"))


def _is_quarantined_pre_upgrade_row(row: Mapping[str, Any]) -> bool:
    ref = row.get("policy_ref")
    return isinstance(ref, Mapping) and ref.get("unavailable_reason") == _QUARANTINE_UNAVAILABLE_REASON


def _row_has_own_valuation_policy(row: Mapping[str, Any]) -> bool:
    """True when a rank>=2 valuation row carries its own resolved policy (no borrowed basis)."""
    if int(row.get("_rank", 1)) < 2 or not _policy_resolved(row):
        return False
    ref = row.get("policy_ref")
    return isinstance(ref, Mapping) and not ref.get("basis")


def _is_missing_policy_row(row: Mapping[str, Any]) -> bool:
    """True when a rank>=1 row (idle or valuation) only holds the policy-less missing-facts marker."""
    return (
        int(row.get("_rank", 1)) >= 1
        and _policy_unavailable(row)
        and row["policy_ref"].get("unavailable_reason") == "risk_policy_facts_missing"
        and not row.get("_policy_observed_at")
    )


def _is_rank1_missing_policy_row(row: Mapping[str, Any]) -> bool:
    """True when a rank=1 row only holds the policy-less missing-facts marker."""
    return int(row.get("_rank", 1)) == 1 and _is_missing_policy_row(row)


def _merge_account_facts_state(
    prev_acc: Optional[Mapping[str, Any]],
    prev_obs_at: Any,
    prev_rev: Optional[int],
    *,
    init_cash: float,
    cash: float,
    fc: int,
    event_day_iso: Optional[str],
    event_created_at: Any,
    incoming_rev: Optional[int],
    below_floor: bool = False,
) -> tuple[dict[str, Any], Optional[str], Optional[int], bool]:
    """Chronologically merge account facts without adding keys inside ``ACCOUNT_KEY``.

    Returns ``(account_dict, observed_at_str, ledger_revision, accepted)``.
    """
    incoming_obs = _bounded_ladder_text(event_created_at, _MAX_POLICY_OBSERVED_AT_BYTES)
    prev_obs_str = _bounded_ladder_text(prev_obs_at, _MAX_POLICY_OBSERVED_AT_BYTES)
    inc_rev = incoming_rev if isinstance(incoming_rev, int) and not isinstance(incoming_rev, bool) else None
    p_rev = prev_rev if isinstance(prev_rev, int) and not isinstance(prev_rev, bool) else None

    if not isinstance(prev_acc, Mapping):
        new_acc: dict[str, Any] = {"initial_cash": init_cash, "cash": cash, "fill_count": fc}
        if event_day_iso:
            new_acc["as_of"] = event_day_iso
        return new_acc, incoming_obs, inc_rev, True

    prev_fc = prev_acc.get("fill_count")
    if prev_fc is None:
        new_acc = {"initial_cash": init_cash, "cash": cash, "fill_count": fc}
        if event_day_iso:
            new_acc["as_of"] = event_day_iso
        return new_acc, incoming_obs, inc_rev, True

    if fc < prev_fc:
        return dict(prev_acc), prev_obs_str, p_rev, False
    if fc > prev_fc:
        new_acc = {"initial_cash": init_cash, "cash": cash, "fill_count": fc}
        if event_day_iso:
            new_acc["as_of"] = event_day_iso
        return new_acc, incoming_obs, inc_rev, True

    if below_floor:  # an adopted read without a revision does not forget the newest one seen
        incoming_is_older = True
    elif inc_rev is not None and p_rev is not None and inc_rev != p_rev:
        incoming_is_older = inc_rev < p_rev
    elif prev_obs_str is not None and incoming_obs is not None:
        incoming_is_older = _ts_compare(incoming_obs, prev_obs_str) == -1
    elif isinstance(prev_acc.get("as_of"), str) and prev_acc["as_of"] and event_day_iso:
        incoming_is_older = event_day_iso < prev_acc["as_of"]
    else:
        incoming_is_older = False

    if prev_acc.get("initial_cash") == init_cash and prev_acc.get("cash") == cash:
        prev_as_of = prev_acc.get("as_of")
        candidates = [d for d in (prev_as_of, event_day_iso) if isinstance(d, str) and d]
        merged_acc: dict[str, Any] = {"initial_cash": init_cash, "cash": cash, "fill_count": fc}
        if candidates:
            merged_acc["as_of"] = min(candidates)
        if incoming_is_older:
            return merged_acc, prev_obs_str, p_rev, True
        return (
            merged_acc,
            incoming_obs if incoming_obs is not None else prev_obs_str,
            inc_rev,
            True,
        )

    if incoming_is_older:
        return dict(prev_acc), prev_obs_str, p_rev, False
    new_acc = {"initial_cash": init_cash, "cash": cash, "fill_count": fc}
    if event_day_iso:
        new_acc["as_of"] = event_day_iso
    return new_acc, incoming_obs, inc_rev, True


def _below_revision_floor(floor: Any, fill_count: Any, revision: Any, at: Any) -> bool:
    """True for a read taken after a newer revision at the same fill count was already seen."""
    return (
        bool(floor) and type(revision) is int and floor[0] == fill_count
        and type(floor[1]) is int and revision < floor[1]
        and _ts_compare(at, floor[2]) == 1
    )


def _raised_revision_floor(floor: Any, fill_count: Any, revision: Any, at: Any) -> Any:
    """``[fill_count, newest revision, when it was first seen]`` after this read."""
    seen = _bounded_ladder_text(at, _MAX_POLICY_OBSERVED_AT_BYTES)
    if _ledger_count(revision) is None or _ledger_count(fill_count) is None or seen is None:
        return floor
    if floor:
        held, new = [floor[0], floor[1]], [fill_count, revision]
        if held > new or (held == new and _ts_compare(seen, floor[2]) != -1):
            return floor
    return [fill_count, revision, seen]


def _newer_unavailable(existing: Any, incoming: Any) -> Optional[dict[str, Any]]:
    ex_ok = isinstance(existing, Mapping)
    in_ok = isinstance(incoming, Mapping)
    if ex_ok and in_ok:
        cmp_res = _ts_compare(incoming.get("observed_at"), existing.get("observed_at"))
        if cmp_res == 1:
            return dict(incoming)
        if cmp_res is None and str(incoming.get("observed_at") or "") > str(existing.get("observed_at") or ""):
            return dict(incoming)
        return dict(existing)
    if ex_ok:
        return dict(existing)
    if in_ok:
        return dict(incoming)
    return None


def _merge_policy(measured: Mapping[str, Any], policy_src: Mapping[str, Any],
                  unavailable: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """Keep measured facts from ``measured`` and resolved policy fields from ``policy_src``."""
    merged = {k: v for k, v in measured.items()
              if k not in ("policy_unavailable", "previous_digest", "revision", "digest", "_observed_at", "_policy_observed_at")}
    for k in _POLICY_ROW_FIELDS:
        merged[k] = policy_src.get(k)
    if policy_src.get("_policy_observed_at") is not None:
        merged["_policy_observed_at"] = policy_src.get("_policy_observed_at")
    nulls = {k: v for k, v in (measured.get("nulls_base") or {}).items() if k not in _POLICY_NULL_KEYS}
    nulls.update({k: v for k, v in (policy_src.get("nulls_base") or {}).items() if k in _POLICY_NULL_KEYS})
    merged["nulls_base"] = nulls
    if unavailable is not None:
        merged["policy_unavailable"] = dict(unavailable)
    return merged


def _policy_carried_from_prior_day(row: Mapping[str, Any]) -> bool:
    """True when a resolved row only carried forward an earlier trading day's policy read."""
    if not _policy_resolved(row):
        return False
    row_day = _iso_day_str(row.get("as_of"))
    if row_day is None:
        return False
    pobs_day = _taipei_date(row.get("_policy_observed_at"))
    return pobs_day is not None and pobs_day.isoformat() < row_day


def _row_has_own_day_proven_policy(row: Mapping[str, Any]) -> bool:
    """True when a resolved row carries a policy read observed on the row's own Taipei date."""
    if not _policy_resolved(row):
        return False
    row_day = _iso_day_str(row.get("as_of"))
    if row_day is None:
        return False
    pobs_day = _taipei_date(row.get("_policy_observed_at"))
    return pobs_day is not None and pobs_day.isoformat() == row_day


def _different_bindings(
    row: Mapping[str, Any],
    base: Mapping[str, Any],
    *,
    retire_unlabelled: bool = False,
) -> bool:
    old_bid = str(row.get("_runtime_binding_id") or "").strip()
    new_bid = str(base.get("_runtime_binding_id") or "").strip()
    if old_bid and new_bid and old_bid != new_bid:
        return True
    if retire_unlabelled and not old_bid and bool(new_bid):
        return True
    return False


def _ledger_order_older(order: Any, than: Any) -> bool:
    """True when ``order`` ([fill_count, ledger_revision]) precedes ``than`` in the ledger's own order."""
    if not all(isinstance(v, (list, tuple)) and len(v) == 2 for v in (order, than)):
        return False
    if order[0] != than[0]:
        return order[0] < than[0]
    return order[1] is not None and than[1] is not None and order[1] < than[1]


def _compare_readings(order: Any, at: Any, than_order: Any, than_at: Any) -> Optional[int]:
    """1 newer, -1 older, 0 same: the ledger's own order first, observation time when it cannot tell."""
    if _ledger_order_older(order, than_order):
        return -1
    if _ledger_order_older(than_order, order):
        return 1
    return _ts_compare(at, than_at)


def upsert(rows: list[dict[str, Any]], base: dict[str, Any], *, rank: int,
           observed_at: Any = None, retire_unlabelled: bool = False,
           retired_bindings: Optional[Sequence[str] | set[str] | frozenset[str]] = None) -> tuple[list[dict[str, Any]], str]:
    """Insert or replace the one row of (pool, day). Returns (rows, outcome).

    Outcomes: inserted, unchanged (duplicate/replay), replaced (late correction, previous digest kept),
    ignored_stale (an older or weaker observation of a day that already has a better one).
    ``rank``: 2 owner valuation, 1 flat/idle derivation. A better-ranked or later valuation wins
    regardless of arrival order.

    Policy facts: for the same pool, day, and binding a row whose policy is unavailable never
    replaces resolved policy facts resolved on that same day; the resolved facts stay and
    ``policy_unavailable`` (reason, observed_at) is kept beside them. A row that only carried
    forward a prior day's policy does not block a same-day failed read. A newer or equal-key
    resolved observation replaces an unavailable row; an older resolved observation resolved on
    that day contributes only its policy fields to a newer unavailable row so both arrival orders
    converge. Observations from different bindings never merge policy facts or
    ``policy_unavailable`` across bindings, and retired bindings never reclaim a row.
    """
    base = {**base, "_rank": rank}
    if _policy_unavailable(base) and observed_at is not None:
        base["_observed_at"] = observed_at
    new_digest = _digest(base)
    retired_set = (
        {str(b).strip() for b in retired_bindings if isinstance(b, str) and b.strip()}
        if retired_bindings
        else None
    )
    for index, row in enumerate(rows):
        if row["as_of"] != base["as_of"] or row["pool_id"] != base["pool_id"]:
            continue
        diff_binding = _different_bindings(row, base, retire_unlabelled=retire_unlabelled)
        old_key = (row.get("_rank", 1), row.get("valuation_as_of") or "")
        new_key = (rank, base.get("valuation_as_of") or "")
        if diff_binding:
            base_bid = str(base.get("_runtime_binding_id") or "").strip()
            if retired_set and base_bid and base_bid in retired_set:
                return rows, "ignored_stale"
            if new_key < old_key:
                return rows, "ignored_stale"
            if row.get("_rank", 1) == 0 and rank > 0:
                rows[index] = {**base, "revision": 1}
                return rows, "replaced"
            rows[index] = {**base, "previous_digest": row.get("digest"),
                           "revision": int(row.get("revision") or 1) + 1}
            if _PRE_QUARANTINE_KEY in row:
                rows[index][_PRE_QUARANTINE_KEY] = row[_PRE_QUARANTINE_KEY]
            return rows, "replaced"
        if _is_quarantined_pre_upgrade_row(row):
            if new_key <= old_key:
                return rows, "ignored_stale"
            q_nulls = {k: v for k, v in (base.get("nulls_base") or {}).items() if k not in _POLICY_NULL_KEYS}
            q_nulls["gross_limit"] = "policy_gross_limit_missing"
            q_nulls["drawdown_limit"] = "policy_drawdown_risk_off_missing"
            q_row = {
                k: v for k, v in base.items()
                if k not in ("policy_unavailable", "_policy_observed_at", "_runtime_binding_id")
            }
            if row.get("_runtime_binding_id"):
                q_row["_runtime_binding_id"] = row["_runtime_binding_id"]
            if _PRE_QUARANTINE_KEY in row:
                q_row[_PRE_QUARANTINE_KEY] = row[_PRE_QUARANTINE_KEY]
            q_row["policy_ref"] = {"unavailable_reason": _QUARANTINE_UNAVAILABLE_REASON}
            q_row["gross_limit"] = None
            q_row["drawdown_limit"] = None
            q_row["drawdown_warn_limit"] = None
            q_row["nulls_base"] = q_nulls
            q_row["previous_digest"] = row.get("digest")
            q_row["revision"] = int(row.get("revision") or 1) + 1
            rows[index] = q_row
            return rows, "replaced"
        if row.get("digest") == new_digest or _digest(row) == new_digest:
            # policy_unavailable sits outside the digest: reconcile newer failed reads and
            # clear stale failures superseded by a newer or equal resolved timestamp.
            newer = base.get("policy_unavailable")
            kept = row.get("policy_unavailable") if isinstance(row.get("policy_unavailable"), Mapping) else None
            updated_row = row
            changed_meta = False
            base_pobs = base.get("_policy_observed_at")
            row_pobs = updated_row.get("_policy_observed_at")
            eff_pobs = (
                base_pobs
                if _policy_resolved(row) and base_pobs is not None and (
                    row_pobs is None or _ts_compare(base_pobs, row_pobs) == 1
                )
                else row_pobs
            )
            if _policy_resolved(row) and eff_pobs != row_pobs:
                updated_row = {**updated_row, "_policy_observed_at": eff_pobs}
                changed_meta = True
            base_mobs = base.get("_measurement_observed_at")
            row_mobs = updated_row.get("_measurement_observed_at")
            if base_mobs is not None and (row_mobs is None or _compare_readings(
                base.get("_measurement_order"), base_mobs, row.get("_measurement_order"), row_mobs
            ) == 1):
                updated_row = {**updated_row, "_measurement_observed_at": base_mobs}
                if base.get("_measurement_order"):
                    updated_row["_measurement_order"] = base["_measurement_order"]
                changed_meta = True
            if _policy_resolved(row):
                cand_unavail = _newer_unavailable(kept, newer)
                if (
                    isinstance(cand_unavail, Mapping)
                    and eff_pobs is not None
                    and cand_unavail.get("observed_at") is not None
                    and _ts_compare(cand_unavail.get("observed_at"), eff_pobs) != 1
                ):
                    cand_unavail = None
                if cand_unavail != kept:
                    if cand_unavail is not None:
                        updated_row = {**updated_row, "policy_unavailable": dict(cand_unavail)}
                    else:
                        updated_row = {k: v for k, v in updated_row.items() if k != "policy_unavailable"}
                    changed_meta = True
            if changed_meta:
                rows[index] = updated_row
                return rows, "replaced"
            return rows, "unchanged"
        row_mobs = row.get("_measurement_observed_at")
        base_mobs = base.get("_measurement_observed_at")
        meas_age = (
            _compare_readings(base.get("_measurement_order"), base_mobs, row.get("_measurement_order"), row_mobs)
            if row_mobs is not None and base_mobs is not None else None
        )
        base_older_meas = meas_age == -1
        base_newer_meas = meas_age == 1
        if _policy_unavailable(base) and _policy_resolved(row) and not _policy_carried_from_prior_day(row):
            if _is_rank1_missing_policy_row(base):
                row_pobs = row.get("_policy_observed_at")
                kept_u = row.get("policy_unavailable") if isinstance(row.get("policy_unavailable"), Mapping) else None
                if (
                    kept_u is not None
                    and row_pobs is not None
                    and kept_u.get("observed_at") is not None
                    and _ts_compare(kept_u.get("observed_at"), row_pobs) != 1
                ):
                    kept_u = None
                if (new_key > old_key or (new_key == old_key and not base_older_meas)) and row.get("_rank", 1) != 0:
                    merged = _merge_policy(base, row, kept_u)
                    if new_key == old_key:
                        merged["_rank"] = row.get("_rank", 1)
                    if _digest(merged) == _digest(row) and row.get("policy_unavailable") == kept_u:
                        if base_mobs is not None and (row_mobs is None or base_newer_meas):
                            rows[index] = {**row, "_measurement_observed_at": base_mobs}
                            if base.get("_measurement_order"):
                                rows[index]["_measurement_order"] = base["_measurement_order"]
                            return rows, "replaced"
                        return rows, "unchanged"
                    rows[index] = {**merged, "previous_digest": row.get("digest"),
                                   "revision": int(row.get("revision") or 1) + 1}
                    return rows, "replaced"
                return rows, "unchanged"
            fail_obs = observed_at or base.get("_observed_at") or base.get("valuation_as_of")
            row_pobs = row.get("_policy_observed_at")
            if row_pobs is not None and fail_obs is not None and _ts_compare(fail_obs, row_pobs) != 1:
                if new_key < old_key:
                    return rows, "unchanged"
                if new_key == old_key and not base_newer_meas:
                    return rows, "unchanged"
                if row.get("_rank", 1) != 0:
                    kept_u = row.get("policy_unavailable") if isinstance(row.get("policy_unavailable"), Mapping) else None
                    if (
                        kept_u is not None
                        and kept_u.get("observed_at") is not None
                        and _ts_compare(kept_u.get("observed_at"), row_pobs) != 1
                    ):
                        kept_u = None
                    merged = _merge_policy(base, row, kept_u)
                    rows[index] = {**merged, "previous_digest": row.get("digest"),
                                   "revision": int(row.get("revision") or 1) + 1}
                    return rows, "replaced"
            seen = _newer_unavailable(
                row.get("policy_unavailable"),
                {"reason": base["policy_ref"]["unavailable_reason"], "observed_at": fail_obs},
            )
            if new_key > old_key and row.get("_rank", 1) != 0:
                merged = _merge_policy(base, row, seen)
            elif new_key == old_key and row.get("_rank", 1) != 0:
                measured_src = row if base_older_meas else base
                merged = _merge_policy(measured_src, row, seen)
                merged["_rank"] = row.get("_rank", 1)
            else:
                merged = _merge_policy(row, row, seen)
                merged["_rank"] = row.get("_rank", 1)
            if _digest(merged) == _digest(row) and row.get("policy_unavailable") == seen:
                if merged.get("_measurement_observed_at") != row.get("_measurement_observed_at"):
                    rows[index] = {**row, "_measurement_observed_at": merged["_measurement_observed_at"]}
                    return rows, "replaced"
                return rows, "unchanged"
            if _digest(merged) == _digest(row):
                updated_row = {**row, "policy_unavailable": seen}
                if merged.get("_measurement_observed_at") is not None:
                    updated_row["_measurement_observed_at"] = merged["_measurement_observed_at"]
                rows[index] = updated_row
                return rows, "replaced"
            rows[index] = {**merged, "previous_digest": row.get("digest"),
                           "revision": int(row.get("revision") or 1) + 1}
            return rows, "replaced"
        if (
            _policy_resolved(base)
            and _policy_unavailable(row)
            and not _policy_carried_from_prior_day(base)
        ):
            base_pobs = base.get("_policy_observed_at")
            row_fail_obs = row.get("_observed_at") or row.get("_policy_observed_at") or row.get("valuation_as_of")
            row_fail_obj = (
                {"reason": row["policy_ref"]["unavailable_reason"], "observed_at": row_fail_obs}
                if not _is_rank1_missing_policy_row(row)
                and int(row.get("_rank", 1)) >= 1
                and (base_pobs is None or row_fail_obs is None or _ts_compare(row_fail_obs, base_pobs) == 1)
                else None
            )
            base_u = base.get("policy_unavailable")
            if (
                isinstance(base_u, Mapping)
                and base_pobs is not None
                and base_u.get("observed_at") is not None
                and _ts_compare(base_u.get("observed_at"), base_pobs) != 1
            ):
                base_u = None
            seen = _newer_unavailable(row_fail_obj, base_u)
            use_row_measured = new_key < old_key or (
                new_key == old_key
                and (
                    base_older_meas
                    if (row.get("_rank", 1) == 1 and row_mobs is not None and base_mobs is not None)
                    else (
                        row_fail_obs is not None
                        and base_pobs is not None
                        and _ts_compare(row_fail_obs, base_pobs) == 1
                    )
                )
            )
            if use_row_measured:
                merged = _merge_policy(row, base, seen)
                merged["_rank"] = row.get("_rank", 1)
                rows[index] = {**merged, "previous_digest": row.get("digest"),
                               "revision": int(row.get("revision") or 1) + 1}
                return rows, "replaced"
            if seen is not None:
                base = {**base, "policy_unavailable": seen}
            else:
                base = {k: v for k, v in base.items() if k != "policy_unavailable"}
        if new_key < old_key:
            if (
                _policy_resolved(row)
                and _policy_resolved(base)
                and not _policy_carried_from_prior_day(base)
            ):
                row_pobs = row.get("_policy_observed_at")
                base_pobs = base.get("_policy_observed_at")
                eff_pobs = (
                    base_pobs
                    if base_pobs is not None and (row_pobs is None or _ts_compare(base_pobs, row_pobs) == 1)
                    else row_pobs
                )
                kept_u = row.get("policy_unavailable") if isinstance(row.get("policy_unavailable"), Mapping) else None
                base_u = base.get("policy_unavailable") if isinstance(base.get("policy_unavailable"), Mapping) else None
                cand_u = _newer_unavailable(kept_u, base_u)
                if (
                    isinstance(cand_u, Mapping)
                    and eff_pobs is not None
                    and cand_u.get("observed_at") is not None
                    and _ts_compare(cand_u.get("observed_at"), eff_pobs) != 1
                ):
                    cand_u = None
                if (
                    not _row_has_own_valuation_policy(row)
                    and base_pobs is not None
                    and (row_pobs is None or _ts_compare(base_pobs, row_pobs) == 1)
                ):
                    merged = _merge_policy(row, base, cand_u)
                    merged["_rank"] = row.get("_rank", 1)
                    if _digest(merged) == _digest(row):
                        updated_row = dict(row)
                        changed_meta = False
                        if updated_row.get("_policy_observed_at") != base_pobs:
                            updated_row["_policy_observed_at"] = base_pobs
                            changed_meta = True
                        if cand_u != kept_u:
                            if cand_u is not None:
                                updated_row["policy_unavailable"] = dict(cand_u)
                            else:
                                updated_row.pop("policy_unavailable", None)
                            changed_meta = True
                        if not changed_meta:
                            return rows, "unchanged"
                        rows[index] = updated_row
                        return rows, "replaced"
                    rows[index] = {**merged, "previous_digest": row.get("digest"),
                                   "revision": int(row.get("revision") or 1) + 1}
                    return rows, "replaced"
                if cand_u != kept_u:
                    updated_row = dict(row)
                    if cand_u is not None:
                        updated_row["policy_unavailable"] = dict(cand_u)
                    else:
                        updated_row.pop("policy_unavailable", None)
                    rows[index] = updated_row
                    return rows, "replaced"
            return rows, "ignored_stale"
        if new_key == old_key:
            if _policy_resolved(row) and _policy_resolved(base):
                if row.get("_rank", 1) == 1 and rank == 1:
                    row_pobs = row.get("_policy_observed_at")
                    base_pobs = base.get("_policy_observed_at")
                    measured_src = row if base_older_meas else base
                    policy_src = (
                        row
                        if row_pobs is not None and base_pobs is not None and _ts_compare(base_pobs, row_pobs) == -1
                        else base
                    )
                    eff_pobs = policy_src.get("_policy_observed_at")
                    kept_u = row.get("policy_unavailable") if isinstance(row.get("policy_unavailable"), Mapping) else None
                    base_u = base.get("policy_unavailable") if isinstance(base.get("policy_unavailable"), Mapping) else None
                    cand_u = _newer_unavailable(kept_u, base_u)
                    if (
                        isinstance(cand_u, Mapping)
                        and eff_pobs is not None
                        and cand_u.get("observed_at") is not None
                        and _ts_compare(cand_u.get("observed_at"), eff_pobs) != 1
                    ):
                        cand_u = None
                    if measured_src is row and policy_src is row and cand_u == kept_u:
                        return rows, "ignored_stale"
                    if measured_src is not base or policy_src is not base:
                        merged = _merge_policy(measured_src, policy_src, cand_u)
                        merged["_rank"] = 1
                        if _digest(merged) == _digest(row):
                            updated_row = dict(row)
                            changed_meta = False
                            if eff_pobs != row_pobs:
                                if eff_pobs is not None:
                                    updated_row["_policy_observed_at"] = eff_pobs
                                else:
                                    updated_row.pop("_policy_observed_at", None)
                                changed_meta = True
                            eff_mobs = merged.get("_measurement_observed_at")
                            if eff_mobs != row_mobs:
                                if eff_mobs is not None:
                                    updated_row["_measurement_observed_at"] = eff_mobs
                                else:
                                    updated_row.pop("_measurement_observed_at", None)
                                changed_meta = True
                            if cand_u != kept_u:
                                if cand_u is not None:
                                    updated_row["policy_unavailable"] = dict(cand_u)
                                else:
                                    updated_row.pop("policy_unavailable", None)
                                changed_meta = True
                            if not changed_meta:
                                return rows, "unchanged"
                            rows[index] = updated_row
                            return rows, "replaced"
                        rows[index] = {**merged, "previous_digest": row.get("digest"),
                                       "revision": int(row.get("revision") or 1) + 1}
                        return rows, "replaced"
                else:
                    row_own = _row_has_own_valuation_policy(row)
                    base_own = _row_has_own_valuation_policy(base)
                    if row_own and not base_own:
                        return rows, "ignored_stale"
                    row_pobs = row.get("_policy_observed_at")
                    base_pobs = base.get("_policy_observed_at")
                    if row_own == base_own and row_pobs is not None and base_pobs is not None and _ts_compare(base_pobs, row_pobs) == -1:
                        return rows, "ignored_stale"
            elif _policy_unavailable(row) and _policy_unavailable(base):
                row_missing = _is_rank1_missing_policy_row(row)
                base_missing = _is_rank1_missing_policy_row(base)
                if row_mobs is not None and base_mobs is not None:
                    measured_src = row if base_older_meas else base
                else:
                    meas_row_obs = row.get("_observed_at") or row.get("_policy_observed_at")
                    meas_base_obs = base.get("_observed_at") or base.get("_policy_observed_at")
                    measured_src = (
                        row
                        if meas_row_obs is not None and meas_base_obs is not None and _ts_compare(meas_base_obs, meas_row_obs) == -1
                        else base
                    )
                if row_missing and not base_missing:
                    policy_src = base
                elif not row_missing and base_missing:
                    policy_src = row
                else:
                    row_pobs = row.get("_observed_at") or row.get("_policy_observed_at")
                    base_pobs = base.get("_observed_at") or base.get("_policy_observed_at")
                    policy_src = (
                        row
                        if row_pobs is not None and base_pobs is not None and _ts_compare(base_pobs, row_pobs) == -1
                        else base
                    )
                if measured_src is row and policy_src is row:
                    return rows, "ignored_stale"
                if measured_src is not base or policy_src is not base:
                    merged = _merge_policy(measured_src, policy_src, None)
                    merged["_rank"] = row.get("_rank", 1)
                    if policy_src.get("_observed_at") is not None:
                        merged["_observed_at"] = policy_src["_observed_at"]
                    if _digest(merged) == _digest(row):
                        updated_row = dict(row)
                        changed_meta = False
                        for mk in ("_observed_at", "_policy_observed_at", "_measurement_observed_at"):
                            if merged.get(mk) != row.get(mk):
                                if merged.get(mk) is not None:
                                    updated_row[mk] = merged[mk]
                                else:
                                    updated_row.pop(mk, None)
                                changed_meta = True
                        if not changed_meta:
                            return rows, "unchanged"
                        rows[index] = updated_row
                        return rows, "replaced"
                    rows[index] = {**merged, "previous_digest": row.get("digest"),
                                   "revision": int(row.get("revision") or 1) + 1}
                    return rows, "replaced"
        if _policy_resolved(base) and isinstance(base.get("policy_unavailable"), Mapping):
            base_pobs = base.get("_policy_observed_at")
            b_u_obs = base["policy_unavailable"].get("observed_at")
            if base_pobs is not None and b_u_obs is not None and _ts_compare(b_u_obs, base_pobs) != 1:
                base = {k: v for k, v in base.items() if k != "policy_unavailable"}
        if isinstance(row.get("policy_unavailable"), Mapping) and _policy_resolved(base):
            base_pobs = base.get("_policy_observed_at")
            row_u_obs = row["policy_unavailable"].get("observed_at")
            if base_pobs is None or row_u_obs is None or _ts_compare(row_u_obs, base_pobs) == 1:
                merged_unavail = _newer_unavailable(base.get("policy_unavailable"), row["policy_unavailable"])
                if merged_unavail is not None:
                    base = {**base, "policy_unavailable": merged_unavail}
        if row.get("_rank", 1) == 0 and rank > 0:
            rows[index] = {**base, "revision": 1}
            return rows, "replaced"
        replaced = {**base, "previous_digest": row.get("digest"), "revision": int(row.get("revision") or 1) + 1}
        rows[index] = replaced
        return rows, "replaced"
    rows.append({**base, "revision": 1})
    return rows, "inserted"


def enforce_retention(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cap per pool: delete the oldest days beyond RETENTION_TRADING_DAYS on write."""
    rows.sort(key=lambda r: (r["pool_id"], r["as_of"]))
    kept: list[dict[str, Any]] = []
    by_pool: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_pool.setdefault(row["pool_id"], []).append(row)
    for pool_rows in by_pool.values():
        kept.extend(pool_rows[-RETENTION_TRADING_DAYS:])
    return kept


def observations(rows: Sequence[Mapping[str, Any]], *, limit: int = OBSERVATION_ROWS) -> list[dict[str, Any]]:
    """pool_observations in the shape pool health consumes; at most the last ``limit`` rows."""
    out = []
    for row in list(rows)[-limit:]:
        out.append({
            "date": row["as_of"],
            "source_ref": f"pool_risk_snapshot:{row['pool_id']}:{row['as_of']}:{str(row.get('digest'))[:12]}",
            "gross_notional": row.get("gross_exposure"), "gross_limit": row.get("gross_limit"),
            "drawdown": row.get("drawdown_pct"), "drawdown_limit": row.get("drawdown_limit"),
        })
    return out


# ---------------------------------------------------------------------------
# Projection hook: called by the runtime summary store after an event is folded in.
# ---------------------------------------------------------------------------

ROWS_KEY = "_pool_risk_snapshot_rows"          # retained store, <= 400 days per pool, never served whole
HOLIDAYS_KEY = "_pool_risk_holidays"
POLICY_KEY = "_pool_risk_policy_facts"         # last bound-policy facts a valuation or state snapshot stamped
POLICY_RESOLVED_DAY_KEY = "_pool_risk_policy_resolved_day"  # Taipei date of the latest resolved read in POLICY_KEY
POLICY_OBSERVED_AT_KEY = "_pool_risk_policy_observed_at"    # ISO timestamp of the latest read in POLICY_KEY
POLICY_HISTORY_KEY = "_pool_risk_policy_history"            # dated pre-row policy changes on the current binding
POLICY_HISTORY_TRUNCATED_KEY = "_pool_risk_policy_history_truncated_through"
_MAX_POLICY_HISTORY_DAYS = 64
_MAX_POLICY_UNAVAILABLE_REASON_BYTES = 64
_ALLOWED_POLICY_BASES = frozenset({"last_valuation_event", "runtime_state_snapshot"})
_POLICY_TEXT_FIELD_CAPS = {
    "risk_policy_id": 64,
    "risk_policy_version": 32,
    "risk_policy_digest": 64,
    "unavailable_reason": _MAX_POLICY_UNAVAILABLE_REASON_BYTES,
}
_POLICY_NUM_FIELDS = frozenset({"gross_limit", "max_leverage", "drawdown_risk_off", "drawdown_warn"})
LADDER_EVIDENCE_KEY = "_pool_risk_ladder_evidence"          # bounded pool-scoped monotonic ladder/pre-ladder evidence
_MAX_LADDER_EVIDENCE_POOLS = 8
_MAX_TRACKED_BINDINGS = 64
_MAX_PRE_LADDER_POLICY_REFS = 16
_MAX_LADDER_POOL_ID_BYTES = 64
_MAX_LADDER_BINDING_ID_BYTES = 64
_MAX_LADDER_POLICY_ID_BYTES = 64
_MAX_LADDER_POLICY_VERSION_BYTES = 32
_MAX_LADDER_POLICY_DIGEST_BYTES = 64
_MAX_POLICY_OBSERVED_AT_BYTES = 40
ACCOUNT_KEY = "_pool_risk_account_facts"       # last account facts (initial_cash, cash, fill_count)
ACCOUNT_OBSERVED_AT_KEY = "_pool_risk_account_observed_at"  # ISO timestamp of latest read in ACCOUNT_KEY (<=40 B)
LAST_WRITE_KEY = "_pool_risk_snapshot_last_write"
ACCOUNT_UNVERIFIED_KEY = "_pool_risk_account_unverified"  # ACCOUNT_KEY came from an unordered legacy write
ACCOUNT_ORDER_KEY = "_pool_risk_account_order"  # [fill_count, ledger_revision] of the reading in ACCOUNT_KEY
MEASUREMENT_UNVERIFIED = "pre_upgrade_measurement_order_unproven"
_MAX_LEDGER_COUNT = 2**63 - 1
PRECLOSE_READS_KEY = "_pool_risk_preclose_reads"  # latest account read per day that wrote no close row
PRECLOSE_CONFIRMED_KEY = "_pool_risk_preclose_confirmed_at"
_MAX_PRECLOSE_READ_DAYS = 64
UNBOUNDED_READS_KEY = "_pool_risk_unbounded_reads"  # per day, latest read refused for its counters (64 days)
UNSEEN_READ_KEY = "_pool_risk_unseen_read_day"  # latest day of a pre-upgrade account read nothing retains
HEARTBEAT_SEEN_KEY = "_pool_risk_heartbeat_seen"  # last heartbeat this writer folded, "" for none
LAST_ARRIVAL_KEY = "_pool_risk_older_writer_last_event_at"  # noted once, only over an older writer's policy
LAST_SEEN_KEY = "_pool_risk_older_writer_latest_event_at"  # noted with it when that arrival moved time back
LAST_ARRIVAL_ID_KEY = "_pool_risk_older_writer_last_event_id"  # which event that arrival was
NAMED_EVENTS_KEY = "_pool_risk_older_writer_named_events"  # [id, time, kind, binding, source?, facts?] it held
NAMED_BOUNDS_KEY = "_pool_risk_older_writer_binding_bounds"  # [binding, first, latest, last arrival id, _older_marks]
_MAX_NAMED_EVENTS = 5000  # distinct ids, the reader's event bound; more can never be proven
_MAX_NAMED_EVIDENCE_BYTES = 2_800_000  # their entries as json.dumps text; past it nothing is proven
_NAMED_METRICS = {  # summary metric -> the event keys that carry it
    "pnl": ("pnl",), "drawdown": ("drawdown", "drawdown_pct"), "sharpe_ratio": ("sharpe_ratio",),
    "avg_slippage_bps": ("avg_slippage_bps", "slippage_bps"), "total_trades": ("total_trades",),
}
_METRIC_PROVENANCE = {"pnl": ("initial_cash", "pnl_period_start_at", "pnl_currency")}  # stored with it
_NAMED_SERIES = {"quarter_equity_observations": "quarter", "order_execution_observations": "order"}
_MAX_NAMED_EVENT_ID_BYTES = 128
_UNBOUNDED_REFUSAL = "_unbounded_refusal"  # row marker: refused read time (<=40 B) a proven reading must pass
_NON_EQUITY_REFUSAL = "_non_equity_read"  # row refused because its day's reading is not an equity
_PRECLOSE_REFUSAL = "_preclose_refusal"  # row refused for a pre-close read; judged again on every pass
_REFUSED_PEAK = "_refused_read_peak"  # unproven peak bound whose amount the journal also read
ACCOUNT_JOURNAL_KEY = "_pool_risk_account_journal"  # {binding: [[at, fills, revision, initial_cash, cash]]}
_MAX_ACCOUNT_JOURNAL_READS = 128
_MAX_ACCOUNT_JOURNAL_BINDINGS = 4
ACCOUNT_REVISION_FLOOR_KEY = "_pool_risk_account_revision_floor"  # [fill_count, newest revision, seen at, binding]
_POLICY_FACT_KEYS = (
    "risk_policy_id", "risk_policy_version", "risk_policy_digest",
    "gross_limit", "max_leverage", "drawdown_risk_off", "drawdown_warn",
    "unavailable_reason",
)


def _taipei_date(created_at: Any) -> Optional[date]:
    return _taipei_date_text(created_at) if isinstance(created_at, str) else None


@functools.lru_cache(maxsize=_TIME_CACHE_SIZE)
def _taipei_date_text(created_at: str) -> Optional[date]:
    created = _parse(created_at)
    if created is None:
        return None
    return created.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date()


def _budget_full() -> Optional[float]:
    """budget_full of the pool policy the allocation consumer already uses; unknown -> None."""
    import os
    path = os.environ.get("PANTHEON_POOL_POLICY_PATH") or os.path.join(
        os.path.dirname(__file__), "..", "control-plane", "persona", "config", "pool_policy.json")
    try:
        with open(path, encoding="utf-8") as handle:
            return _finite(json.load(handle).get("budget_full"))
    except (OSError, ValueError):
        return None


def _taipei_day_after_close(created_at: Any) -> Optional[date]:
    created = _parse(created_at)
    if created is None:
        return None
    local = created.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0]))
    return local.date() if local.time() >= _CLOSES[_DEFAULT_MARKET][1] else None


def _iso_day_str(value: Any) -> Optional[str]:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _bounded_ladder_text(value: Any, max_bytes: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(json.dumps(text, ensure_ascii=True).encode("utf-8")) > max_bytes + 2:
        return None
    return text


def _entry_seq(value: Any) -> int:
    if isinstance(value, Mapping):
        raw = value.get("_seq")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    return 0


def _ts_compare(a: Any, b: Any) -> Optional[int]:
    if a is None or b is None:
        return None
    dt_a = _parse(a)
    dt_b = _parse(b)
    if dt_a is not None and dt_b is not None:
        return -1 if dt_a < dt_b else (1 if dt_a > dt_b else 0)
    sa = str(a).strip()
    sb = str(b).strip()
    if not sa or not sb:
        return None
    return -1 if sa < sb else (1 if sa > sb else 0)


def _instant(value: Any) -> Any:
    """A key equal for two times exactly when ``_ts_compare`` finds them equal; falsy for no time."""
    return None if value is None else _parse(value) or str(value).strip()


def _current_runtime_binding_id(current: Mapping[str, Any]) -> Optional[str]:
    return str(current.get("runtime_binding_id") or current.get("binding_id") or "").strip() or None


def _row_has_ladder_evidence(row: Mapping[str, Any]) -> bool:
    dd_lim = _finite(row.get("drawdown_limit"))
    dd_warn = _finite(row.get("drawdown_warn_limit"))
    return (
        (dd_lim is not None and dd_lim > 0.0)
        or (dd_warn is not None and dd_warn > 0.0)
        or row.get("ladder_state") is not None
    )


def _policy_has_ladder_evidence(policy: Any) -> bool:
    if not isinstance(policy, Mapping):
        return False
    dd_off = _finite(policy.get("drawdown_risk_off"))
    dd_warn = _finite(policy.get("drawdown_warn"))
    return (dd_off is not None and dd_off > 0.0) or (dd_warn is not None and dd_warn > 0.0)


def _ladder_evidence_entry(
    current: Mapping[str, Any], pool_id: Any
) -> tuple[Optional[str], dict[str, dict[str, Any]], dict[str, Any], bool]:
    pool_str = _bounded_ladder_text(pool_id, _MAX_LADDER_POOL_ID_BYTES)
    if pool_str is None:
        return None, {}, {}, False
    raw_store = current.get(LADDER_EVIDENCE_KEY)
    store: dict[str, dict[str, Any]] = {}
    if isinstance(raw_store, Mapping):
        for key, value in raw_store.items():
            b_key = _bounded_ladder_text(key, _MAX_LADDER_POOL_ID_BYTES)
            if b_key is not None and isinstance(value, Mapping):
                store[b_key] = dict(value)
    existed = pool_str in store
    entry = dict(store.get(pool_str) or {})
    return pool_str, store, entry, existed


def _save_ladder_evidence(
    current: dict[str, Any],
    store: dict[str, dict[str, Any]],
    pool_str: str,
    entry: dict[str, Any],
) -> None:
    b_pool = _bounded_ladder_text(pool_str, _MAX_LADDER_POOL_ID_BYTES)
    if b_pool is None:
        return
    next_seq = max((_entry_seq(v) for k, v in store.items() if k != b_pool), default=0) + 1
    entry = {**entry, "_seq": next_seq}
    store[b_pool] = entry
    if len(store) > _MAX_LADDER_EVIDENCE_POOLS:
        referenced = set()
        for r in current.get(ROWS_KEY) or []:
            if isinstance(r, Mapping):
                rp = _bounded_ladder_text(r.get("pool_id"), _MAX_LADDER_POOL_ID_BYTES)
                if rp is not None:
                    referenced.add(rp)
        keep = [b_pool]
        for key in sorted(
            (k for k in referenced if k != b_pool and k in store),
            key=lambda k: (-_entry_seq(store[k]), k),
        ):
            if len(keep) < _MAX_LADDER_EVIDENCE_POOLS:
                keep.append(key)
        for key in sorted(
            (k for k in store if k not in keep),
            key=lambda k: (-_entry_seq(store[k]), k),
        ):
            if len(keep) < _MAX_LADDER_EVIDENCE_POOLS:
                keep.append(key)
        store = {k: store[k] for k in keep}
    ordered_by_age = sorted(store, key=lambda k: (_entry_seq(store[k]), k))
    rebased = {k: {**store[k], "_seq": idx} for idx, k in enumerate(ordered_by_age, start=1)}
    current[LADDER_EVIDENCE_KEY] = {k: rebased[k] for k in sorted(rebased)}


def _track_ladder_binding(entry: dict[str, Any], binding_id: Any) -> bool:
    if not isinstance(binding_id, str) or not binding_id.strip():
        return False
    bid = _bounded_ladder_text(binding_id, _MAX_LADDER_BINDING_ID_BYTES)
    if bid is None:
        if not entry.get("tracked_bindings_capped"):
            entry["tracked_bindings_capped"] = True
            return True
        return False
    raw_list = entry.get("tracked_bindings")
    tracked: list[str] = []
    changed = False
    if isinstance(raw_list, list):
        for item in raw_list:
            b_item = _bounded_ladder_text(item, _MAX_LADDER_BINDING_ID_BYTES)
            if b_item is not None:
                tracked.append(b_item)
            elif isinstance(item, str) and item.strip():
                if not entry.get("tracked_bindings_capped"):
                    entry["tracked_bindings_capped"] = True
                    changed = True
    if bid in tracked:
        return changed
    if len(tracked) >= _MAX_TRACKED_BINDINGS:
        if not entry.get("tracked_bindings_capped"):
            entry["tracked_bindings_capped"] = True
            return True
        return changed
    tracked.append(bid)
    entry["tracked_bindings"] = sorted(set(tracked))
    return True


def _record_ladder_error_day(entry: dict[str, Any], obs_iso: Optional[str]) -> bool:
    if obs_iso is None:
        if not entry.get("error_without_day"):
            entry["error_without_day"] = True
            return True
        return False
    prev = _iso_day_str(entry.get("first_error_day"))
    if prev is None or obs_iso < prev:
        entry["first_error_day"] = obs_iso
        return True
    return False


def _record_ladder_evidence_fact(
    entry: dict[str, Any],
    raw: Mapping[str, Any],
    obs_iso: Optional[str],
    *,
    record_unresolved_error: bool = True,
) -> bool:
    changed = False
    if _policy_has_ladder_evidence(raw):
        if obs_iso is None:
            if not entry.get("ladder_without_day"):
                entry["ladder_without_day"] = True
                changed = True
        else:
            prev = _iso_day_str(entry.get("first_ladder_day"))
            if prev is None or obs_iso < prev:
                entry["first_ladder_day"] = obs_iso
                changed = True
        return changed
    unavail = raw.get("unavailable_reason")
    if unavail and not raw.get("risk_policy_digest"):
        if record_unresolved_error and unavail not in ("risk_policy_facts_missing", _QUARANTINE_UNAVAILABLE_REASON):
            changed = _record_ladder_error_day(entry, obs_iso) or changed
        return changed
    if not raw.get("risk_policy_digest"):
        return changed
    pid = raw.get("risk_policy_id")
    ver = raw.get("risk_policy_version")
    dig = raw.get("risk_policy_digest")
    if (
        (unavail and unavail not in ("risk_policy_facts_missing", _QUARANTINE_UNAVAILABLE_REASON))
        or not all(isinstance(v, str) and v.strip() for v in (pid, ver, dig))
    ):
        return _record_ladder_error_day(entry, obs_iso) or changed
    b_pid = _bounded_ladder_text(pid, _MAX_LADDER_POLICY_ID_BYTES)
    b_ver = _bounded_ladder_text(ver, _MAX_LADDER_POLICY_VERSION_BYTES)
    b_dig = _bounded_ladder_text(dig, _MAX_LADDER_POLICY_DIGEST_BYTES)
    if b_pid is None or b_ver is None or b_dig is None:
        if not entry.get("non_ladder_refs_capped"):
            entry["non_ladder_refs_capped"] = True
            changed = True
        return changed
    key = (b_pid, b_ver, b_dig)
    raw_refs = entry.get("non_ladder_refs")
    refs = [dict(r) for r in raw_refs if isinstance(r, Mapping)] if isinstance(raw_refs, list) else []
    for item in refs:
        if (
            item.get("risk_policy_id") == key[0]
            and item.get("risk_policy_version") == key[1]
            and item.get("risk_policy_digest") == key[2]
        ):
            prev_day = _iso_day_str(item.get("first_day")) if "first_day" in item and item.get("first_day") is not None else None
            if obs_iso is None:
                if item.get("first_day") is not None:
                    item["first_day"] = None
                    changed = True
            elif "first_day" in item and item.get("first_day") is None:
                pass
            elif prev_day is None or obs_iso < prev_day:
                item["first_day"] = obs_iso
                changed = True
            if changed:
                entry["non_ladder_refs"] = refs
            return changed
    if len(refs) >= _MAX_PRE_LADDER_POLICY_REFS:
        if not entry.get("non_ladder_refs_capped"):
            entry["non_ladder_refs_capped"] = True
            changed = True
        return changed
    refs.append({
        "risk_policy_id": key[0],
        "risk_policy_version": key[1],
        "risk_policy_digest": key[2],
        "first_day": obs_iso,
    })
    refs.sort(key=lambda r: (
        str(r.get("risk_policy_id") or ""),
        str(r.get("risk_policy_version") or ""),
        str(r.get("risk_policy_digest") or ""),
    ))
    entry["non_ladder_refs"] = refs
    return True


def _iter_lineage_strings(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _is_valid_lineage_seq(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and all(
        isinstance(item, str) and bool(item.strip()) for item in value
    )


def _inspect_summary_lineage(current: Mapping[str, Any], pool_str: str = "") -> tuple[list[str], bool]:
    """Collect every referenced binding in deterministic order and flag any malformed lineage source."""
    ordered: list[str] = []
    seen: set[str] = set()
    malformed = False

    def _add(bid: Any) -> None:
        if isinstance(bid, str):
            text = bid.strip()
            if text and text not in seen:
                seen.add(text)
                ordered.append(text)

    def _inspect_seq_field(container: Mapping[str, Any], key: str) -> None:
        nonlocal malformed
        if key not in container:
            return
        val = container.get(key)
        if val is None:
            return
        if not _is_valid_lineage_seq(val):
            malformed = True
            return
        for item in val:
            _add(item)

    def _inspect_ledger_book(container: Mapping[str, Any]) -> None:
        nonlocal malformed
        if "ledger_book" not in container:
            return
        book = container.get("ledger_book")
        if book is None:
            return
        if not isinstance(book, Mapping):
            malformed = True
            return
        if "account_facts" not in book:
            return
        facts = book.get("account_facts")
        if facts is None:
            return
        if not isinstance(facts, Mapping):
            malformed = True
            return
        _inspect_seq_field(facts, "binding_lineage")

    _inspect_seq_field(current, "paper_account_lineage_binding_ids")
    _inspect_ledger_book(current)

    if "_binding_switch" in current:
        switch = current.get("_binding_switch")
        if switch is not None:
            if not isinstance(switch, Mapping):
                malformed = True
            else:
                _inspect_seq_field(switch, "chain")
                if "held" in switch:
                    held = switch.get("held")
                    if held is not None:
                        if not isinstance(held, Mapping):
                            malformed = True
                        else:
                            _inspect_ledger_book(held)

    _inspect_seq_field(current, "_retired_binding_ids")

    if ROWS_KEY in current:
        raw_rows = current.get(ROWS_KEY)
        if raw_rows is not None:
            if not isinstance(raw_rows, list):
                malformed = True
            else:
                for row in raw_rows:
                    if not isinstance(row, Mapping):
                        malformed = True
                        continue
                    if pool_str and str(row.get("pool_id") or "").strip() != pool_str:
                        continue
                    if "_runtime_binding_id" in row:
                        rbid = row.get("_runtime_binding_id")
                        if rbid is not None:
                            if not isinstance(rbid, str) or not rbid.strip():
                                malformed = True
                            else:
                                _add(rbid)

    _add(_current_runtime_binding_id(current))
    return ordered, malformed


def _has_malformed_summary_lineage(current: Mapping[str, Any], pool_str: str = "") -> bool:
    return _inspect_summary_lineage(current, pool_str)[1]


def known_summary_bindings_ordered(current: Mapping[str, Any], pool_str: str = "") -> list[str]:
    """Collect every binding referenced anywhere in ``current`` in deterministic order."""
    return _inspect_summary_lineage(current, pool_str)[0]


def _known_summary_bindings(current: Mapping[str, Any], pool_str: str = "") -> set[str]:
    return set(known_summary_bindings_ordered(current, pool_str))


def _has_pre_upgrade_state(current: Mapping[str, Any], pool_str: str) -> bool:
    if POLICY_KEY in current:
        return True
    if _has_malformed_summary_lineage(current, pool_str):
        return True
    cur_binding = _current_runtime_binding_id(current)
    known = _known_summary_bindings(current, pool_str)
    if any(b != cur_binding for b in known):
        return True
    raw_rows = current.get(ROWS_KEY)
    if isinstance(raw_rows, list) and any(
        isinstance(r, Mapping) and (not pool_str or str(r.get("pool_id") or "").strip() == pool_str)
        for r in raw_rows
    ):
        return True
    return _is_named_only_older_summary(current)


def _is_named_only_older_summary(current: Mapping[str, Any]) -> bool:
    """A summary only an older writer folded, or was found so, that already names source events.

    This writer marks every paper event it folds (``HEARTBEAT_SEEN_KEY``) and saves the older names
    once, so a summary it started itself carries neither sign.
    """
    if NAMED_EVENTS_KEY in current:
        return True
    return HEARTBEAT_SEEN_KEY not in current and bool(_summary_named_events(current))


_LEGACY_POLICY_CLAIM = "legacy_policy"  # ladder-evidence key: the older writer's last POLICY_KEY


def _policy_key_facts(policy: Mapping[str, Any]) -> tuple[Any, ...]:
    text = tuple(v.strip() if isinstance(v, str) else None for v in (
        policy.get(k) for k in ("risk_policy_id", "risk_policy_version", "risk_policy_digest")))
    return text + tuple(_finite(policy.get(k)) for k in (
        "gross_limit", "max_leverage", "drawdown_risk_off", "drawdown_warn"))


def _bounded_policy_claim(
    policy: Mapping[str, Any], day_iso: Optional[str], binding_id: Optional[str]
) -> dict[str, Any]:
    """The dated facts of ``policy`` within the ladder byte caps, else a marker nothing explains."""
    kept: dict[str, Any] = {"day": day_iso}
    policy = {**policy, "binding_id": binding_id}
    for key, cap in (
        ("binding_id", _MAX_LADDER_BINDING_ID_BYTES),
        ("_basis", _MAX_LADDER_BINDING_ID_BYTES),
        ("risk_policy_id", _MAX_LADDER_POLICY_ID_BYTES),
        ("risk_policy_version", _MAX_LADDER_POLICY_VERSION_BYTES),
        ("risk_policy_digest", _MAX_LADDER_POLICY_DIGEST_BYTES),
        ("unavailable_reason", _MAX_POLICY_UNAVAILABLE_REASON_BYTES),
    ):
        if policy.get(key) is None:
            continue
        kept[key] = _bounded_ladder_text(policy[key], cap)
        if kept[key] is None:
            return {"oversize": True}
    for key in ("gross_limit", "max_leverage", "drawdown_risk_off", "drawdown_warn"):
        kept[key] = _finite(policy.get(key))
    side = policy.get("_unavailable")
    if isinstance(side, Mapping):
        reason = _bounded_ladder_text(side.get("reason"), _MAX_POLICY_UNAVAILABLE_REASON_BYTES)
        at = _bounded_ladder_text(side.get("observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
        if (side.get("reason") is not None and reason is None) or (side.get("observed_at") and at is None):
            return {"oversize": True}
        kept["_unavailable"] = {"reason": reason, "observed_at": at}
    return kept


def _read_basis(event_type: Any) -> str:
    """The ``_basis`` either writer stores for a policy read of this kind of event."""
    return "runtime_state_snapshot" if event_type == "runtime_state_snapshot" else "last_valuation_event"


def _is_claims_read(source: tuple[str, str], claim: tuple[Any, Any]) -> bool:
    """Whether a read's (binding, basis) is the claim's; a part the claim does not state is open."""
    return all(not wanted or wanted == seen for wanted, seen in zip(claim, source))


def _older_writer_latest(stored: Mapping[str, Any]) -> Optional[str]:
    """The latest instant an untouched older store read: a late delivery moves its last arrival back."""
    times = [(at, text) for text in (stored.get("last_event_at"), stored.get("_binding_latest_event_at"))
             if (at := _parse(text)) is not None]
    return str(max(times)[1]) if times else None


def _older_writer_seen(stored: Mapping[str, Any]) -> Optional[datetime]:
    """The instant past which the older writer read nothing, or ``None`` when that is not known."""
    if stored.get(LAST_ARRIVAL_KEY) is not None:
        return _parse(stored.get(LAST_SEEN_KEY) or stored.get(LAST_ARRIVAL_KEY))
    return None if HEARTBEAT_SEEN_KEY in stored else _parse(_older_writer_latest(stored))


def _older_writer_arrival_id(stored: Mapping[str, Any]) -> Any:
    """Which event the older writer folded last, or ``None`` when that is not known."""
    noted = stored.get(LAST_ARRIVAL_KEY) is not None
    return stored.get(LAST_ARRIVAL_ID_KEY if noted else "last_event_id")


def ladder_order_anchors(stored: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Event ids and instants whose ingest position shows what the older writer had read.

    Its last arrival and latest instant can be plain reads that neither the policy history nor an
    inventory holds, so the reader is asked for them by name. They order reads and witness nothing.
    """
    pool_str = str(stored.get("capital_pool_id") or "").strip()
    store = stored.get(LADDER_EVIDENCE_KEY)
    entry = store.get(pool_str) if isinstance(store, Mapping) else None
    claim = entry.get(_LEGACY_POLICY_CLAIM) if isinstance(entry, Mapping) else None
    claim = claim if isinstance(claim, Mapping) else {}
    ids = (_older_writer_arrival_id(stored), _bounds_arrival_id(stored), claim.get("last_arrival_id"),
           *(named[0] for named in _required_events(stored)))
    instants = (stored.get(LAST_ARRIVAL_KEY) or stored.get("last_event_at"), _older_writer_latest(stored),
                stored.get(LAST_SEEN_KEY), claim.get("last_arrival"), claim.get("latest_read"),
                _older_binding_marks(stored).get("attempt"),
                *(_older_binding_bounds(stored) or ())[1:3])
    return (sorted({v for v in ids if isinstance(v, str) and v}),
            sorted({v for v in instants if isinstance(v, str) and _parse(v) is not None}))


def ladder_order_values(stored: Mapping[str, Any]) -> dict[str, str]:
    """Values of the older writer whose source read the history can leave out, to ask the reader for."""
    marks = _older_binding_marks(stored)
    attempt, trace = marks.get("attempt"), marks.get("trace")
    return {**({"order_attempt": attempt} if _parse(attempt) is not None else {}),
            **({"order_trace": trace} if isinstance(trace, str) and trace else {})}


def _facts_digest(facts: Any) -> str:
    """A bounded fingerprint of a source's facts; ``1`` and ``1.0`` are the same number."""
    def plain(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(k): plain(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [plain(v) for v in value]
        return int(value) if isinstance(value, float) and value.is_integer() else value

    text = json.dumps(plain(facts), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _row_facts(row: Mapping[str, Any]) -> str:
    """The facts of an observation row; its identity and time are matched on their own."""
    return _facts_digest({k: v for k, v in row.items()
                          if k not in ("event_id", "runtime_id", "binding_id", "as_of")})


def _summary_named_events(summary: Mapping[str, Any]) -> list[list[Any]]:
    """Every source event a stored summary names, as ``[id, time, kind, binding, source, facts]``.

    Its last one and last heartbeat (no ``source`` or ``facts``), each metric, the retirement, the
    lifecycle identity (``facts`` is its policy and trace), each counterfactual row and each quarter
    equity and order observation, held or waiting for a book. A receipt that keeps the id alone has
    its list as ``source`` (``_RECEIPTS``): the list still says what kind of event wrote it, even when
    another source names the same id. The binding switch list only grew by strictly later beats, so
    each of its receipts has ``[previous id, is last]`` as ``facts`` and the last one ``heartbeat_at``. ``time`` is the one stored
    for that source, which for a metric or observation is its as-of and not always the event's.
    ``facts`` fingerprints the value stored from it. A missing, or too long to keep, id, time or
    binding stays ``None``, which nothing can match. Past either cap, on the distinct ids to read or
    on the bytes of the entries, a last entry that nothing can match is added.
    """
    named: list[list[Any]] = []
    seen: set[str] = set()
    ids: set[Optional[str]] = set()
    size, over = 0, False

    def add(event_id: Any, at: Any, kind: Any, binding: Any, *source: Any) -> None:
        entry = [_bounded_ladder_text(event_id, _MAX_NAMED_EVENT_ID_BYTES),
                 _bounded_ladder_text(at, _MAX_POLICY_OBSERVED_AT_BYTES),
                 _bounded_ladder_text(kind, _MAX_LADDER_BINDING_ID_BYTES),
                 _bounded_ladder_text(binding, _MAX_LADDER_BINDING_ID_BYTES), *source]
        nonlocal size, over
        key = json.dumps(entry)
        if key in seen:
            return
        seen.add(key)
        if ((entry[0] not in ids and len(ids) >= _MAX_NAMED_EVENTS)
                or size + len(key) > _MAX_NAMED_EVIDENCE_BYTES):
            over = True
            return
        ids.add(entry[0])
        size += len(key)
        named.append(entry)

    from services.telemetry import runtime_summary  # it imports this module

    current = _current_runtime_binding_id(summary)
    switch = summary.get("_binding_switch")
    switch = switch if isinstance(switch, Mapping) else {}
    held = switch.get("held")
    holders = (summary, held if isinstance(held, Mapping) else {})
    beats = [event_id for event_id in switch.get("heartbeat_ids") or () if event_id]
    for index, event_id in enumerate(beats):
        last = index == len(beats) - 1
        previous = _bounded_ladder_text(beats[index - 1], _MAX_NAMED_EVENT_ID_BYTES) if index else None
        add(event_id, switch.get("heartbeat_at") if last else None, None, current,
            "switch_heartbeat", [previous, last])
    refs: list[tuple[Any, Any, str]] = []
    for holder in holders:
        bound = current if holder is summary else _current_runtime_binding_id(holder)
        for id_key, at_key, kind in (
                ("last_event_id", "last_event_at", holder.get("last_event_type")),
                ("last_heartbeat_event_id", "last_heartbeat_at", "heartbeat")):
            if holder.get(id_key):
                add(holder[id_key], holder.get(at_key), kind, bound)
        for metric in _NAMED_METRICS:
            if holder.get(f"{metric}_event_id") or holder.get(f"{metric}_at"):
                facts = {key: holder.get(key) for key in (metric, *_METRIC_PROVENANCE.get(metric, ()))}
                digest: Any = _facts_digest(facts)
                # The fill counter raises total_trades past its event's value, which then only bounds it.
                total, fills = _finite(holder.get(metric)), _finite(holder.get("executed_trade_count"))
                if metric == "total_trades" and total is not None and fills and total <= fills:
                    digest = int(total)
                add(holder.get(f"{metric}_event_id"), holder.get(f"{metric}_at"), None,
                    holder.get(f"{metric}_binding_id"), metric, digest)
        if holder.get("retired_event_id"):
            add(holder["retired_event_id"], holder.get("retired_at"), None,
                holder.get("retired_binding_id"), "retired", _facts_digest({}))
        identity = holder.get("last_lifecycle_identity")
        if isinstance(identity, Mapping) and identity.get("event_id"):
            meta = identity.get("metadata") if isinstance(identity.get("metadata"), Mapping) else {}
            add(identity["event_id"], identity.get("created_at"), identity.get("event_type"),
                _event_binding_id(identity, meta), "lifecycle",
                _facts_digest([meta.get("risk_policy_facts"), identity.get("trace_id")]))
        for row in holder.get("instrument_counterfactuals") or ():
            if isinstance(row, Mapping):
                facts = {key: row.get(key) for key in runtime_summary._COUNTERFACTUAL_ROW_FIELDS}
                add(row.get("event_id"), row.get("observed_at"),
                    runtime_summary.PERSONA_INSTRUMENT_COUNTERFACTUAL_EVENT_TYPE, None,
                    "counterfactual", _facts_digest(facts))
        for key, source in _NAMED_SERIES.items():
            for row in holder.get(key) or ():
                if isinstance(row, Mapping):
                    add(row.get("event_id"), row.get("as_of"), None, row.get("binding_id"),
                        source, _row_facts(row))
        # The lifecycle list restarts with its binding; counted fills are carried across bindings.
        refs.extend((event_id, bound, "recent_lifecycle")
                    for event_id in holder.get("recent_lifecycle_event_ids") or ())
        refs.extend((event_id, None, "counted_fill") for event_id in holder.get("_counted_fill_ids") or ())
    for event_id, bound, receipt in refs:
        if event_id:
            add(event_id, None, None, bound, receipt, None)
    return [*named, [None, None, None, None]] if over else named


def _source_facts(ev: Mapping[str, Any], source: str) -> list[tuple[Any, Any]]:
    """The ``(time, facts)`` ``ev`` can have given a summary's ``source``, by the projection's rules."""
    from services.telemetry import runtime_summary  # it imports this module

    meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
    metrics = ev.get("metrics") if isinstance(ev.get("metrics"), Mapping) else {}
    created, kind = ev.get("created_at"), ev.get("event_type")
    if source == "lifecycle":
        trace_id = _lifecycle_trace_id(ev)
        return [(created, _facts_digest([meta.get("risk_policy_facts"), trace_id]))] if trace_id else []
    if source == "counterfactual":
        if kind != runtime_summary.PERSONA_INSTRUMENT_COUNTERFACTUAL_EVENT_TYPE:
            return []
        facts = {key: meta.get(key) for key in runtime_summary._COUNTERFACTUAL_ROW_FIELDS}
        for key in ("decision_id", "instrument_id"):
            facts[key] = str(facts.get(key) or "").strip()
        return [(created, _facts_digest(facts))]
    if source == "retired":
        if kind != "runtime_retired":
            return []
        return [(str(meta.get("retired_at") or "").strip() or created, _facts_digest({}))]
    if meta.get("derived_from_threshold_evaluation") is True and source != "quarter":
        return []
    if source == "order":
        return [(row.get("as_of"), _row_facts(row))
                for row in runtime_summary._order_execution_observations(dict(ev))]
    if source == "quarter":
        boundary = runtime_summary._strict_rfc3339(created)[1]
        row = runtime_summary._quarter_observation(dict(ev), str(created), boundary)
        return [] if row is None else [(row.get("as_of"), _row_facts(row))]
    carried = next((key for key in _NAMED_METRICS.get(source, ()) if key in metrics), None)
    if carried is None:
        return []
    facts = {source: metrics[carried], **{key: metrics.get(key) for key in _METRIC_PROVENANCE.get(source, ())}}
    own = ev.get(f"{source}_as_of")
    at = own if isinstance(own, str) and _parse(own.strip()) is not None else created
    return [(at, _facts_digest(facts))]


def _source_matches(ev: Mapping[str, Any], source: str, at: Any, stored: Any) -> bool:
    """Whether ``ev`` gives ``source`` the stored time and facts."""
    for seen_at, facts in _source_facts(ev, source):
        if not (seen_at == at or (_parse(at) is not None and _parse(seen_at) == _parse(at))):
            continue
        if not isinstance(stored, int):
            if facts == stored:
                return True
            continue
        metrics = ev.get("metrics") or {}
        value = _finite(metrics.get(source))
        if value is not None and value <= stored:
            return True
    return False


_RECEIPTS = ("recent_lifecycle", "counted_fill", "switch_heartbeat")


def _lifecycle_trace_id(ev: Mapping[str, Any]) -> str:
    """The trace id that makes ``ev`` a lifecycle identity, or ``""`` when it is not one."""
    from services.telemetry import runtime_summary  # it imports this module

    if ev.get("event_type") not in runtime_summary._LIFECYCLE_IDENTITY_EVENT_TYPES:
        return ""
    return runtime_summary._event_trace_identity(ev)[0]


def _receipt_written_by(stored: Mapping[str, Any], ev: Mapping[str, Any], receipt: str, binding: Any) -> bool:
    """Whether the projection could have put ``ev`` on the ``receipt`` list of ``stored``."""
    from services.telemetry import runtime_summary  # it imports this module

    meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
    bound = _event_binding_id(ev, meta)
    if receipt == "switch_heartbeat":
        return ev.get("event_type") == "heartbeat" and bound != "" and bound == binding
    if receipt == "recent_lifecycle":
        # A read folded before the summary had a binding names none.
        return bool(_lifecycle_trace_id(ev)) and (not bound or not binding or bound == binding)
    account = meta.get("paper_account")
    identity = {key: stored.get(key) for key in ("deployment_stage", "tenant_id", "runtime_id", "capital_pool_id")}
    return ev.get("event_type") == "paper_fill_simulated" and (
        account is None or not runtime_summary._fill_paper_account_mismatch(identity, account))


def _switch_order_holds(
    found: Mapping[Any, tuple[Any, ...]], event_id: Any, at: Any, order: Sequence[Any],
) -> bool:
    """Whether a binding switch heartbeat is still later than the one before it, the last at ``at``."""
    previous, last = order
    seen_at = _parse(found[event_id][0])
    if seen_at is None or (last and _parse(at) != seen_at):
        return False
    if previous is None:
        return True
    before = _parse(found[previous][0]) if previous in found else None
    return before is not None and before < seen_at


def _required_events(stored: Mapping[str, Any]) -> list[Sequence[Any]]:
    """Every event the history must hold: those named now and those the older writer named."""
    return [*(stored.get(NAMED_EVENTS_KEY) or []), *_summary_named_events(stored)]


def _binding_bounds(summary: Mapping[str, Any]) -> Optional[list[Optional[str]]]:
    """``[binding, first, latest]`` event time of the summary's binding, or ``None`` when not recorded."""
    binding = _bounded_ladder_text(_current_runtime_binding_id(summary), _MAX_LADDER_BINDING_ID_BYTES)
    first, latest = (_bounded_ladder_text(summary.get(key), _MAX_POLICY_OBSERVED_AT_BYTES)
                     for key in ("_binding_first_event_at", "_binding_latest_event_at"))
    return [binding, first, latest] if binding and (first or latest) else None


def _older_binding_bounds(stored: Mapping[str, Any]) -> Optional[Sequence[Any]]:
    """The older writer's ``_binding_bounds``: saved once this writer noted it, else still on the summary."""
    noted = stored.get(HEARTBEAT_SEEN_KEY) is not None
    return stored.get(NAMED_BOUNDS_KEY) if noted else _binding_bounds(stored)


# What the older writer keeps of a binding from the first read that states it until a rollover.
_STICKY_KEYS = ("trace_id", "correlation_envelope", "connectivity_status", "broker_status", "queue_lag_ms",
                "event_delivery_lag_ms", "reported_health_summary", "runtime_package", "member_virtual_books",
                "ledger_book", "ledger_fill_count", "_valuation_attempt_at", "_valuation_margins",
                "_marks_by_symbol", "_corporate_actions_seen")
_MAX_OLDER_QUOTES = 256


def _quote_times(summary: Mapping[str, Any]) -> dict[str, Any]:
    marks = summary.get("_marks_by_symbol")
    return {str(k): v.get("as_of") for k, v in marks.items() if isinstance(v, Mapping)} \
        if isinstance(marks, Mapping) else {}


def _older_marks(summary: Mapping[str, Any]) -> dict[str, Any]:
    """What the older writer kept of its binding that this writer later advances or clears."""
    fills = summary.get("ledger_fill_count")
    lineage = summary.get("paper_account_lineage_binding_ids")
    switch = summary.get("_binding_switch")
    held = switch.get("held") if isinstance(switch, Mapping) else None
    quotes = _quote_times(summary)
    actions = summary.get("_corporate_actions_seen")
    return {
        "attempt": _bounded_ladder_text(summary.get("_valuation_attempt_at"), _MAX_POLICY_OBSERVED_AT_BYTES),
        "fills": fills if isinstance(fills, int) else None,
        "lineage": [b for v in lineage[-64:] if (b := _bounded_ladder_text(v, _MAX_LADDER_BINDING_ID_BYTES))]
        if isinstance(lineage, list) else None,
        "traced": bool(summary.get("trace_id")),
        # A lifecycle identity names its own source; any other trace id needs a read that states it.
        "trace": None if summary.get("last_lifecycle_identity") else
        _bounded_ladder_text(summary.get("trace_id"), _MAX_NAMED_EVENT_ID_BYTES),
        "kept": [k for k in _STICKY_KEYS if k in summary or k in (held or {})],
        "quotes": quotes if len(quotes) <= _MAX_OLDER_QUOTES else None,
        "actions": list(actions) if isinstance(actions, Mapping) else [],
    }


def _older_binding_marks(stored: Mapping[str, Any]) -> Mapping[str, Any]:
    """The older writer's ``_older_marks``, saved with its binding times."""
    if stored.get(HEARTBEAT_SEEN_KEY) is None:
        return _older_marks(stored)
    bounds = stored.get(NAMED_BOUNDS_KEY) or ()
    return bounds[4] if len(bounds) > 4 else {}


def _read_alone(ev: Mapping[str, Any]) -> Mapping[str, Any]:
    """What the projection keeps of ``ev`` read on its own: the older writer's rules for one read."""
    from services.telemetry import runtime_summary  # it imports this module

    store = runtime_summary.RuntimeSummaryProjectionStore()  # no path: nothing is persisted
    probe = {"deployment_stage": "paper", "tenant_id": "probe", "runtime_id": "probe", **ev}
    store.project_event(json.loads(json.dumps(probe, default=str)))
    return next(iter(store._summaries.values()), {})


def _value_unread(marks: Mapping[str, Any], binding: Any, found: Iterable[tuple[Any, ...]]) -> bool:
    """Whether the older writer's latest valuation attempt or trace id has no source left.

    Only a read that would itself have set the value shows it; ``found`` starts
    ``(time, kind, binding, event)``.
    """
    attempt, trace = _parse(marks.get("attempt")), marks.get("trace")
    if attempt is None and not trace:
        return False
    for seen in found:
        if seen[2] != binding:
            continue
        alone = _read_alone(seen[3])
        if attempt is not None and _parse(alone.get("_valuation_attempt_at")) == attempt:
            attempt = None
        if trace and alone.get("trace_id") == trace:
            trace = None
        if attempt is None and not trace:
            return False
    return True


def _binding_end_unread(bounds: Optional[Sequence[Any]], found: Iterable[tuple[Any, ...]]) -> bool:
    """Whether the first or latest instant the older writer accepted of its binding has no source left.

    Each is the time of an event it folded, whose id a later one may have replaced. Any event of that
    binding at that instant it can have read, a plain heartbeat included, shows the time; ``found``
    starts ``(time, kind, binding)``.
    """
    if not bounds:
        return False
    read = {_parse(seen[0]) for seen in found if seen[2] == bounds[0]}
    return any(end is not None and _parse(end) not in read for end in bounds[1:3])


def _left_value_missing(marks: Mapping[str, Any], alone: Mapping[str, Any]) -> bool:
    """Whether a value ``alone`` states is one the older file would still hold and does not."""
    kept = marks.get("kept")
    if kept is not None and any(k in alone and k not in kept for k in _STICKY_KEYS):
        return True
    attempt, held = _parse(alone.get("_valuation_attempt_at")), _parse(marks.get("attempt"))
    if attempt is not None and (held is None or attempt > held):
        return True
    fills = alone.get("ledger_fill_count")
    if isinstance(fills, int) and (marks.get("fills") is None or fills > marks["fills"]):
        return True
    if alone.get("trace_id") and marks.get("traced") is False:
        return True
    quotes = marks.get("quotes")
    if quotes is not None:
        for symbol, at in _quote_times(alone).items():
            older = _parse(quotes.get(symbol))
            if older is None or (_parse(at) is not None and _parse(at) > older):
                return True
    actions = marks.get("actions")
    # A full list drops the oldest actions.
    return actions is not None and len(actions) < 256 \
        and any(a not in actions for a in alone.get("_corporate_actions_seen") or ())


def _left_trace_missing(
    stored: Mapping[str, Any], named: Sequence[Sequence[Any]], ev: Mapping[str, Any],
    bounds: Sequence[Any],
) -> bool:
    """Whether reading ``ev`` would have left something ``stored`` does not hold, by the older writer's rules.

    A receipt, observation, metric or running maximum it would still keep and does not shows it was
    never read. What a bounded list, the series' quarter floor or its lineage filter can have dropped
    shows nothing. ``bounds`` are its binding times: only that binding's reads are asked about.
    """
    from services.telemetry import runtime_summary  # it imports this module

    meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
    metrics = ev.get("metrics") if isinstance(ev.get("metrics"), Mapping) else {}
    created, kind = ev.get("created_at"), ev.get("event_type")
    boundary = runtime_summary._strict_rfc3339(created)[1]
    marks = _older_binding_marks(stored)
    if _left_value_missing(marks, _read_alone(ev)):
        return True
    # A retirement stays for its binding; a later one only replaces its id.
    if kind == "runtime_retired" and not any(entry[4:5] == ["retired"] for entry in named):
        return True
    if kind == "paper_fill_simulated" and _receipt_written_by(stored, ev, "counted_fill", None):
        counted = {entry[0] for entry in named if entry[4:5] == ["counted_fill"]}
        if ev.get("event_id") not in counted and len(counted) < runtime_summary._COUNTED_FILL_IDS_LIMIT:
            return True
    if _lifecycle_trace_id(ev):
        # Every one is listed until newer ones push it off the end of the bounded list.
        listed = {entry[0] for entry in named if entry[4:5] == ["recent_lifecycle"]}
        if len(listed) < runtime_summary._DEFAULT_RECENT_LIFECYCLE_EVENT_LIMIT:
            return True
    if kind == runtime_summary.PERSONA_INSTRUMENT_COUNTERFACTUAL_EVENT_TYPE:
        key = tuple(str(meta.get(k) or "").strip() for k in ("decision_id", "instrument_id"))
        rows = stored.get("instrument_counterfactuals") or ()
        kept = {(str(r.get("decision_id")), str(r.get("instrument_id"))) for r in rows if isinstance(r, Mapping)}
        # A full list keeps the greatest "decision|instrument" keys.
        if all(key) and key not in kept and (
                len(rows) < runtime_summary._MAX_INSTRUMENT_COUNTERFACTUAL_ROWS
                or "|".join(key) > min("|".join(k) for k in kept)):
            return True
    echo = meta.get("derived_from_threshold_evaluation") is True
    # A metric is kept until one at least as late replaces it.
    for metric, carriers in _NAMED_METRICS.items():
        if echo or not any(key in metrics for key in carriers):
            continue
        own = ev.get(f"{metric}_as_of")
        seen_at = _parse(own.strip() if isinstance(own, str) else None) or _parse(created)
        held = [at for entry in named if entry[4:5] == [metric] and (at := _parse(entry[1]))]
        if seen_at is not None and not any(at >= seen_at for at in held):
            return True
    series = [("quarter", runtime_summary._quarter_observation(dict(ev), str(created), boundary))]
    if not echo:
        series += [("order", row) for row in runtime_summary._order_execution_observations(dict(ev))]
    newest = [at for entry in named if entry[4:5] in (["quarter"], ["order"]) and (at := _parse(entry[1]))]
    for source, row in series:
        if row is None:
            continue
        probe = {"paper_account_lineage_binding_ids": marks.get("lineage"),
                 "quarter_equity_observations": [{**row, "binding_id": _event_binding_id(ev, meta)}]}
        # The older writer also trimmed to the quarter of its binding's latest event.
        latest = _parse(bounds[2])
        runtime_summary._bound_account_series(
            probe, event_at=max([*newest, *([latest] if latest else [])], default=None))
        if not probe["quarter_equity_observations"]:
            continue
        # A quarter row is kept once however many reads state it; an order row is kept per event.
        if source != "quarter" or not any(
                entry[4:5] == ["quarter"] and _parse(entry[1]) == _parse(row.get("as_of"))
                and entry[5] == _row_facts(row) for entry in named):
            return True
    return False


def _older_writer_readable(
    stored: Mapping[str, Any], found: Mapping[Any, tuple[Any, ...]], named: Sequence[Sequence[Any]],
    bounds: Sequence[Any], arrival_id: Any,
) -> list[tuple[Any, ...]]:
    """The events of ``found`` the older writer can have read of the ``bounds`` binding, from what it kept.

    Those it named it did. Another one counts only if reading it could have left the file as it is:
    nothing it would have kept may be missing, and a heartbeat needs the file to keep one of that
    binding. A heartbeat, or any other kind but a lifecycle identity, must also have been ingested by
    the last arrival: nothing else shows it was read. A database can ingest state snapshots in another
    order than they were delivered in, so a later one counts too, except that at the first instant it
    has to state a limit, or it could start the ladder later.
    ``found`` is ``(time, kind, binding, event, ingest position)``. Without a recorded arrival, or a
    position for it, there is no order to hold anything to; an arrival not found proves none.
    """
    last = found.get(arrival_id)
    if not arrival_id or (last is not None and last[4] is None):
        return list(found.values())
    ids = {entry[0] for entry in named}
    own = [entry for entry in named if entry[3] in (bounds[0], None, "")]
    beat_kept = any(entry[2] == "heartbeat" or entry[4:5] == ["switch_heartbeat"] for entry in own)
    cut = last[4] if last is not None else None
    first = _parse(bounds[1])

    def can_have_read(seen: tuple[Any, ...]) -> bool:
        at, kind, _, ev, seq = seen
        if seen[2] != bounds[0] or _left_trace_missing(stored, named, ev, bounds):
            return False
        if _lifecycle_trace_id(ev):
            return True  # a full receipt list can have dropped it
        in_order = isinstance(cut, int) and isinstance(seq, int) and seq <= cut
        if kind == "heartbeat":
            return beat_kept and in_order
        if in_order or kind != "runtime_state_snapshot":
            return in_order
        facts = (ev.get("metadata") or {}).get("risk_policy_facts")
        return _parse(at) != first or (isinstance(facts, Mapping) and bool(facts.get("risk_policy_digest"))
                                       and (_finite(facts.get("drawdown_risk_off")) or 0) > 0)

    return [seen for event_id, seen in found.items() if event_id in ids or can_have_read(seen)]


def _outside_binding_bounds(bounds: Optional[Sequence[Any]], binding: Any, seen_binding: str, at: Any) -> bool:
    """Whether a source of the older writer's name lies outside what it had accepted of that binding.

    A read folded before the summary had a binding names none and can only precede the first one.
    """
    if not bounds or bounds[0] != (seen_binding or binding):
        return False
    seen_at, first, latest = _parse(at), _parse(bounds[1]), _parse(bounds[2])
    if seen_at is None:
        return True
    if seen_binding and first is not None and seen_at < first:
        return True
    return latest is not None and seen_at > latest


def _named_event_unproven(
    stored: Mapping[str, Any], events: Sequence[Mapping[str, Any]], order_anchors: Sequence[Mapping[str, Any]],
) -> bool:
    """True when a named event is gone, or is no longer of that time, kind and binding.

    One the older writer named must also lie within the event times it recorded for that binding,
    and each of those two times must itself still have a source.

    Another read of equal value does not stand in for it. One the list leaves out must be
    fetched by name and shown to be a read the history never holds, such as a plain heartbeat.
    """
    found: dict[Any, tuple[Any, Any, Any, Mapping[str, Any], Any]] = {}
    for anchor in order_anchors:
        if anchor.get("omissible"):
            found[anchor.get("event_id")] = (anchor.get("created_at"), anchor.get("event_type"),
                                             anchor.get("binding_id"), anchor.get("event") or {},
                                             anchor.get("ingested_seq"))
    for ev in events:
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        found[ev.get("event_id")] = (ev.get("created_at"), ev.get("event_type"), _event_binding_id(ev, meta), ev,
                                     ev.get("ingested_seq"))
    required = list(_required_events(stored))
    pool_str = str(stored.get("capital_pool_id") or "").strip()
    evidence = stored.get(LADDER_EVIDENCE_KEY)
    entry = evidence.get(pool_str) if isinstance(evidence, Mapping) else None
    claim = entry.get(_LEGACY_POLICY_CLAIM) if isinstance(entry, Mapping) else None
    if isinstance(claim, Mapping) and claim.get("last_arrival_id"):
        required.append([claim["last_arrival_id"], claim.get("last_arrival"), None, claim.get("binding_id")])
    # Only the older writer's names answer to its bounds; this writer's later events extend past them.
    noted = stored.get(HEARTBEAT_SEEN_KEY) is not None
    bounds = _older_binding_bounds(stored)
    older_names = len(stored.get(NAMED_EVENTS_KEY) or []) if noted else len(required)
    if bounds:
        read = _older_writer_readable(stored, found, required[:older_names], bounds, _bounds_arrival_id(stored))
        if _binding_end_unread(bounds, read) or _value_unread(_older_binding_marks(stored), bounds[0], read):
            return True
    for index, (event_id, at, kind, binding, *source) in enumerate(required):
        if event_id not in found:
            return True
        seen_at, seen_kind, seen_binding, ev, _ = found[event_id]
        if index < older_names and _outside_binding_bounds(bounds, binding, seen_binding, seen_at):
            return True
        if source and source[0] in _RECEIPTS:
            # Only the id and the list were kept, so only what that list admits can be required.
            if not _receipt_written_by(stored, ev, source[0], binding):
                return True
            if source[0] == "switch_heartbeat" and not _switch_order_holds(found, event_id, at, source[1]):
                return True
            continue
        # An unreadable as-of is stored as the event gave it, so it matches only itself.
        if at is None:
            return True
        if source:
            unbound = source[0] in ("lifecycle", "counterfactual")  # these need not record one
            if (binding is None and not unbound) or not _source_matches(ev, source[0], at, source[1]):
                return True
        elif not (seen_at == at or (_parse(at) is not None and _parse(seen_at) == _parse(at))):
            return True
        if (kind and seen_kind != kind) or (binding and seen_binding != binding):
            return True
    return False


def _writes_policy(ev: Mapping[str, Any]) -> bool:
    """Whether this kind of event writes its policy facts to the store: a state read or a known valuation."""
    kind = ev.get("event_type")
    if kind in ("runtime_state_snapshot", "heartbeat"):
        return True
    meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
    return kind == "pnl_snapshot" and _pnl_snapshot_observation(ev, meta) is not None


def _rejected_a_read(stored: Mapping[str, Any]) -> bool:
    """Whether the projection ever rejected an event for its binding; it counts each one."""
    diagnostics = stored.get("projection_diagnostics")
    return isinstance(diagnostics, Mapping) and bool(diagnostics.get("binding_rollover_rejection_count"))


def _event_binding_id(ev: Mapping[str, Any], meta: Mapping[str, Any]) -> str:
    return str(ev.get("binding_id") or ev.get("runtime_binding_id")
               or meta.get("binding_id") or meta.get("runtime_binding_id") or "").strip()


def _bounds_arrival_id(stored: Mapping[str, Any]) -> Any:
    """The older writer's last arrival, saved with its binding times before this writer replaces it."""
    if stored.get(HEARTBEAT_SEEN_KEY) is None:
        return stored.get("last_event_id")
    bounds = stored.get(NAMED_BOUNDS_KEY) or ()
    return bounds[3] if len(bounds) > 3 else None


def _accepted_in_ingest_order(events: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The events the projection folds when they arrive as ingested: its binding rollover rules.

    A retired binding never returns and another one takes over only with proof of a newer
    generation, so a rejected read wrote nothing and can witness nothing.
    """
    def arrival(item: tuple[int, Mapping[str, Any]]) -> tuple[int, int]:
        seq = item[1].get("ingested_seq")
        return (0, seq) if isinstance(seq, int) else (1, item[0])

    accepted: list[Mapping[str, Any]] = []
    current = ""
    effective_at = first_at = None
    retired: set[str] = set()
    for _, ev in sorted(enumerate(events), key=arrival):
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        bid = _event_binding_id(ev, meta)
        at, candidate = _parse(ev.get("created_at")), _event_binding_effective_at(ev, meta)
        if current and not bid:
            continue
        if current and bid != current:
            if bid in retired:
                continue
            if str(ev.get("rollback_parent") or "").strip() == current and (at or candidate) is not None:
                newer = True
            elif effective_at is not None and candidate is not None:
                newer = candidate > effective_at
            else:
                newer = effective_at is None and candidate is not None and first_at is not None \
                    and candidate > first_at
            if not newer:
                facts = meta.get("account_facts")
                lineage = facts.get("binding_lineage") if isinstance(facts, Mapping) else None
                revision = facts.get("ledger_revision") if isinstance(facts, Mapping) else None
                newer = (ev.get("event_type") in ("runtime_state_snapshot", "heartbeat")
                         and isinstance(revision, int) and not isinstance(revision, bool)
                         and isinstance(lineage, (list, tuple)) and isinstance(facts.get("positions"), list)
                         and list(lineage[-1:]) == [bid] and current in lineage[:-1])
            if not newer:
                continue
            retired.add(current)
            effective_at = first_at = None
        current = bid or current
        if at is not None and (first_at is None or at < first_at):
            first_at = at
        if effective_at is None and candidate is not None and (first_at is None or candidate <= first_at):
            effective_at = candidate
        accepted.append(ev)
    return accepted


def _accepted_in_either_order(events: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """For what this writer stored: live projection folds in ingest order, a verified replay by time."""
    by_time = sorted(enumerate(events), key=_replay_event_sort_key)
    kept = {id(ev) for ev in _accepted_in_ingest_order(events)}
    replayed = [{**ev, "ingested_seq": n, "_source": ev} for n, (_, ev) in enumerate(by_time)]
    kept |= {id(ev["_source"]) for ev in _accepted_in_ingest_order(replayed)}
    return [ev for ev in events if id(ev) in kept]


def stored_evidence_unlisted(
    stored: Mapping[str, Any], events: Sequence[Mapping[str, Any]],
    order_anchors: Sequence[Mapping[str, Any]] = (),
) -> bool:
    """True when dated policy evidence kept outside the rows names a read the events do not list.

    A rebuild from such events would erase it: an older ladder day, a pre-ladder error or policy,
    or a later read that removed a limit or found no facts. A claim with a read time needs the
    read of that instant. The older writer kept none, so its claim needs the day's latest listed
    read, the one a rebuild ends on; reads after its last arrival, once this writer noted it, are
    ones it never saw. It wrote in arrival order, so the policy read ingested last up to its last
    arrival also explains the claim. That arrival is the event it names, never another one of the
    same instant. It did let a late delivery of an earlier day replace a later day's facts, which
    holds only when that late read is the one ingest order shows it kept.

    Only a read the writer accepted and would have written is a witness. A claim without a read
    time is the older writer's, which folded in ingest order.
    """
    listed: dict[str, Any] = {}
    ingested: list[tuple[Any, ...]] = []  # policy reads: (seq, at, resolved, day, value, source)
    positions: dict[Any, tuple[int, datetime]] = {}  # event id -> ingest position and instant
    first_at: dict[datetime, int] = {}  # instant -> the first ingest position that reached it
    for ev in (*order_anchors, *events):
        at, seq = _parse(ev.get("created_at")), ev.get("ingested_seq")
        if at is not None and isinstance(seq, int):
            positions[ev.get("event_id")] = (seq, at)
            first_at[at] = min(seq, first_at.get(at, seq))
    # Claims with a read time, and claims of the older writer without one, as
    # (at, day, value, seq, source); a source is the read's (binding, basis).
    stamped: tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]] = ([], [])
    older: tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]] = ([], [])
    if _rejected_a_read(stored):
        in_time = {id(ev) for ev in _accepted_in_either_order(events)}
        in_ingest = {id(ev) for ev in _accepted_in_ingest_order(events)}
    else:  # nothing was ever rejected, so ingest order need not be the order of arrival
        in_time = in_ingest = {id(ev) for ev in events}
    pool_key = str(stored.get("capital_pool_id") or "").strip()
    evidence = stored.get(LADDER_EVIDENCE_KEY)
    evidence = evidence.get(pool_key) if isinstance(evidence, Mapping) else None
    # Ladder dates not yet rebuilt by a verified replay come from what was folded on arrival.
    folded = in_ingest if isinstance(evidence, Mapping) and evidence.get("pre_upgrade_unverified") else in_time
    for ev in events:
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        raw = meta.get("risk_policy_facts")
        at, seq = _parse(ev.get("created_at")), ev.get("ingested_seq")
        if not isinstance(raw, Mapping):
            continue
        day = _taipei_date(ev.get("created_at"))
        day_iso = day.isoformat() if day is not None else None
        if id(ev) in folded:
            _record_ladder_evidence_fact(listed, raw, day_iso)
        if at is None or not _writes_policy(ev):
            continue
        source = (_event_binding_id(ev, meta), _read_basis(ev.get("event_type")))
        for kept, (resolved_reads, unresolved_reads) in ((in_time, stamped), (in_ingest, older)):
            if id(ev) not in kept:
                continue
            if raw.get("risk_policy_digest"):
                resolved_reads.append((at, day_iso, _policy_key_facts(raw), seq, source))
            if raw.get("unavailable_reason"):
                unresolved_reads.append((at, day_iso, str(raw["unavailable_reason"]), seq, source))
        if isinstance(seq, int) and id(ev) in in_ingest:
            if raw.get("risk_policy_digest"):
                ingested.append((seq, at, True, day_iso, _policy_key_facts(raw), source))
            elif raw.get("unavailable_reason"):
                ingested.append((seq, at, False, day_iso, str(raw["unavailable_reason"]), source))

    def position(event_id: Any, last_arrival: Any) -> Optional[int]:
        held = positions.get(event_id) if isinstance(event_id, str) else None
        return held[0] if held is not None and held[1] == _parse(last_arrival) else None

    def found(kind: int, value: Any, day_iso: Optional[str], read_at: Any, seen_until: Optional[datetime],
              last_arrival: Any, cut: Optional[int], claim: tuple[Any, Any]) -> bool:
        if read_at:
            at = _parse(read_at)
            return any(seen_at == at and seen == value and _is_claims_read(source, claim)
                       for seen_at, _, seen, _, source in stamped[kind])
        reads = older[kind]

        def ends_on(listed_reads: Sequence[tuple[Any, ...]]) -> bool:
            dated = [read for read in listed_reads if (day_iso is None or read[1] == day_iso)
                     and not (seen_until is not None and read[0] > seen_until)]
            latest = max((read[0] for read in dated), default=None)
            last = [read for read in dated if read[0] == latest]
            return bool(last) and all(read[2] == value for read in last) \
                and any(_is_claims_read(read[4], claim) for read in last)

        arrived = _parse(last_arrival)
        if cut is not None and seen_until is not None:
            held = [read for read in ingested
                    if read[0] <= cut and read[2] == (kind == 0)
                    and (day_iso is None or read[3] == day_iso)
                    and read[1] <= seen_until]
            # A delivery that moved time back was the last one folded, so its own read can be what is held.
            if arrived < seen_until and any(
                    read[0] == cut and read[4] == value and _is_claims_read(read[5], claim) for read in held):
                return True
            # The older writer overwrote in arrival order: its last policy read is what it held.
            if first_at.get(seen_until, cut + 1) <= cut and held:
                last_write = max(held, key=lambda read: read[0])
                if last_write[4] == value and _is_claims_read(last_write[5], claim):
                    return True
        # What was ingested after the older writer's last arrival, it never read.
        return ends_on(reads) and (cut is None or ends_on(
            [read for read in reads if isinstance(read[3], int) and read[3] <= cut]))

    def delivered_late(value: Any, day_iso: Optional[str], cut: Optional[int], claim: tuple[Any, Any]) -> bool:
        """The older writer's last policy write up to its arrival was an earlier day's read, after it
        had read the claimed day: it kept that day's date over the earlier day's facts."""
        if cut is None or day_iso is None:
            return False
        held = [read for read in ingested if read[0] <= cut and read[2]]
        # The claimed day's own read may be of either kind, but only of the claim's binding.
        if not any(read[3] == day_iso and _is_claims_read(read[5], (claim[0], None)) for read in held):
            return False
        _, _, _, day, seen, source = max(held, key=lambda read: read[0])  # the read that overwrote the day's
        return day is not None and day < day_iso and seen == value and _is_claims_read(source, claim)

    noted = stored.get(LAST_ARRIVAL_KEY) is not None
    older_arrival = stored.get(LAST_ARRIVAL_KEY) if noted else stored.get("last_event_at")
    seen_until = _older_writer_seen(stored)

    # The stored policy and its history are dropped at a rollover, so both are the current binding's.
    bound = _current_runtime_binding_id(stored)

    def unexplained(policy: Any, day_iso: Optional[str], *, binding: Any = bound, read_at: Any = None,
                    claim_arrival: Any = None, claim_seen: Any = None, claim_id: Any = None) -> bool:
        last_arrival = older_arrival if claim_arrival is None else claim_arrival
        cut = position(_older_writer_arrival_id(stored) if claim_arrival is None else claim_id, last_arrival)
        until = seen_until if claim_arrival is None else _parse(claim_seen or claim_arrival)
        if not isinstance(policy, Mapping):
            return False
        if policy.get("oversize"):
            return True
        if policy.get("risk_policy_digest"):
            facts, claim = _policy_key_facts(policy), (binding, policy.get("_basis"))
            if not found(0, facts, day_iso, read_at, until, last_arrival, cut, claim) and not (
                    not read_at and delivered_late(facts, day_iso, cut, claim)):
                return True
        elif (reason := policy.get("unavailable_reason")) not in (None, _QUARANTINE_UNAVAILABLE_REASON):
            if not found(1, str(reason), day_iso, read_at, until, last_arrival, cut,
                         (binding, policy.get("_basis"))):
                return True
        side = policy.get("_unavailable")
        if isinstance(side, Mapping) and side.get("reason") not in (None, _QUARANTINE_UNAVAILABLE_REASON):
            u_day = _taipei_date(side.get("observed_at"))
            return not found(1, str(side["reason"]), u_day.isoformat() if u_day is not None else None,
                             side.get("observed_at"), until, last_arrival, cut, (binding, None))
        return False

    current_policy = stored.get(POLICY_KEY)
    if isinstance(current_policy, Mapping):
        day_iso = _iso_day_str(stored.get(POLICY_RESOLVED_DAY_KEY))
        if day_iso is None and not current_policy.get("risk_policy_digest"):
            read_day = _taipei_date(stored.get(POLICY_OBSERVED_AT_KEY))
            day_iso = read_day.isoformat() if read_day is not None else None
        if unexplained(current_policy, day_iso, read_at=stored.get(POLICY_OBSERVED_AT_KEY)):
            return True
    history = stored.get(POLICY_HISTORY_KEY)
    if isinstance(history, Mapping) and any(
        unexplained(v, _iso_day_str(k), read_at=v.get("_observed_at") if isinstance(v, Mapping) else None)
        for k, v in history.items()
    ):
        return True

    pool_str = str(stored.get("capital_pool_id") or "").strip()
    raw_store = stored.get(LADDER_EVIDENCE_KEY)
    entry = raw_store.get(pool_str) if isinstance(raw_store, Mapping) else None
    if not isinstance(entry, Mapping):
        return False
    claim = entry.get(_LEGACY_POLICY_CLAIM)
    if isinstance(claim, Mapping) and unexplained(
            claim, claim.get("day"), claim_arrival=claim.get("last_arrival"), claim_seen=claim.get("latest_read"),
            claim_id=claim.get("last_arrival_id"), binding=claim.get("binding_id")):
        return True
    # The older writer dated no unresolved read, so any listed read of the kind explains an undated one.
    for flag, dated in (("ladder_without_day", "first_ladder_day"), ("error_without_day", "first_error_day")):
        if entry.get(flag) and not (listed.get(flag) or listed.get(dated)):
            return True
    for key in ("first_ladder_day", "first_error_day"):
        held, found = _iso_day_str(entry.get(key)), listed.get(key)
        if held is not None and (found is None or found > held):
            return True

    def ref_days(source: Mapping[str, Any]) -> dict[tuple[Any, ...], Optional[str]]:
        return {
            (r.get("risk_policy_id"), r.get("risk_policy_version"), r.get("risk_policy_digest")): r.get("first_day")
            for r in source.get("non_ladder_refs") or [] if isinstance(r, Mapping)
        }

    found_refs = ref_days(listed)
    for ref, held in ref_days(entry).items():
        if ref not in found_refs:
            return True
        found = found_refs[ref]
        if held is not None and found is not None and found > held:
            return True
    return False


def preserve_stored_policy_evidence(current: dict[str, Any], *, pool_id: Any = None) -> bool:
    """Save dated policy facts from POLICY_KEY into LADDER_EVIDENCE_KEY before overwrite/clear.

    Never copies preserved evidence back into POLICY_KEY or reuses it as a limit.
    """
    target_pool = pool_id if pool_id is not None else current.get("capital_pool_id")
    stored = current.get(POLICY_KEY)
    if not target_pool or not isinstance(stored, Mapping):
        return False
    has_unavail_side = isinstance(stored.get("_unavailable"), Mapping)
    if (
        stored.get("unavailable_reason") == _QUARANTINE_UNAVAILABLE_REASON
        and not stored.get("risk_policy_digest")
        and not has_unavail_side
    ):
        return False
    if not (
        _policy_has_ladder_evidence(stored)
        or stored.get("risk_policy_digest")
        or stored.get("unavailable_reason")
        or has_unavail_side
    ):
        return False
    pool_str, store, entry, existed = _ladder_evidence_entry(current, target_pool)
    if pool_str is None:
        return False
    before = json.dumps(entry, sort_keys=True, default=str)
    if not existed:
        entry["pre_upgrade_unverified"] = True
    obs_iso = _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
    if obs_iso is None and stored.get("unavailable_reason") and not stored.get("risk_policy_digest"):
        u_ts = stored["_unavailable"].get("observed_at") if has_unavail_side else current.get(POLICY_OBSERVED_AT_KEY)
        u_day = _taipei_date(u_ts)
        obs_iso = u_day.isoformat() if u_day is not None else None
    _record_ladder_evidence_fact(entry, stored, obs_iso, record_unresolved_error=True)
    # Only the older writer left no read time. The evidence above drops its amounts, so keep them once.
    if not current.get(POLICY_OBSERVED_AT_KEY):
        claim = _bounded_policy_claim(stored, obs_iso, _current_runtime_binding_id(current))
        arrival = current.get(LAST_ARRIVAL_KEY) or current.get("last_event_at")
        arrival = _bounded_ladder_text(arrival, _MAX_POLICY_OBSERVED_AT_BYTES)
        if arrival is not None:
            claim["last_arrival"] = arrival
            event_id = _bounded_ladder_text(_older_writer_arrival_id(current), _MAX_LADDER_BINDING_ID_BYTES)
            if event_id is not None:
                claim["last_arrival_id"] = event_id
            latest = current.get(LAST_SEEN_KEY) if current.get(LAST_ARRIVAL_KEY) else _older_writer_latest(current)
            latest = _bounded_ladder_text(latest, _MAX_POLICY_OBSERVED_AT_BYTES)
            if _ts_compare(latest, arrival) == 1:
                claim["latest_read"] = latest
        entry.setdefault(_LEGACY_POLICY_CLAIM, claim)
    if has_unavail_side:
        u_map = stored["_unavailable"]
        u_reason = u_map.get("reason")
        if u_reason and u_reason != "risk_policy_facts_missing":
            u_day = _taipei_date(u_map.get("observed_at"))
            _record_ladder_error_day(entry, u_day.isoformat() if u_day is not None else None)
    after = json.dumps(entry, sort_keys=True, default=str)
    if not existed or after != before:
        _save_ladder_evidence(current, store, pool_str, entry)
        return True
    return False


def _record_ladder_evidence(
    current: dict[str, Any],
    pool_id: Any,
    raw: Any,
    observed_at: Any,
    *,
    binding_id: Any = None,
    track_binding: bool = True,
) -> None:
    """Record monotonic pool-scoped ladder/pre-ladder evidence independent of POLICY_KEY."""
    if not pool_id or not isinstance(raw, Mapping):
        return
    if not (
        _policy_has_ladder_evidence(raw)
        or raw.get("risk_policy_digest")
        or raw.get("unavailable_reason")
    ):
        return
    pool_str, store, entry, existed = _ladder_evidence_entry(current, pool_id)
    if pool_str is None:
        return
    changed = False
    if not existed and _has_pre_upgrade_state(current, pool_str):
        preserve_stored_policy_evidence(current, pool_id=pool_str)
        pool_str, store, entry, existed = _ladder_evidence_entry(current, pool_str)
        if pool_str is None:
            return
        if not entry.get("pre_upgrade_unverified"):
            entry["pre_upgrade_unverified"] = True
            changed = True
    obs_day = _taipei_date(observed_at)
    obs_iso = obs_day.isoformat() if obs_day is not None else None
    if track_binding:
        changed = _track_ladder_binding(entry, binding_id) or changed
    changed = _record_ladder_evidence_fact(entry, raw, obs_iso, record_unresolved_error=True) or changed
    if changed or not existed:
        _save_ladder_evidence(current, store, pool_str, entry)


def _mark_ladder_history_truncated(current: dict[str, Any], pool_id: Any) -> None:
    pool_str, store, entry, existed = _ladder_evidence_entry(current, pool_id)
    if pool_str is None:
        return
    if not entry.get("history_truncated") or not existed:
        entry["history_truncated"] = True
        _save_ladder_evidence(current, store, pool_str, entry)


def _mark_policy_history_truncated(current: dict[str, Any], pool_id: Any, day_iso: Optional[str]) -> None:
    d_iso = _iso_day_str(day_iso)
    if d_iso is not None:
        prev = _iso_day_str(current.get(POLICY_HISTORY_TRUNCATED_KEY))
        if prev is None or d_iso > prev:
            current[POLICY_HISTORY_TRUNCATED_KEY] = d_iso
    if pool_id:
        _mark_ladder_history_truncated(current, pool_id)


def _sanitize_policy_history_entry(
    raw: Any,
    *,
    basis: Any = None,
    observed_at: Any = None,
    unavailable: Any = None,
) -> tuple[Optional[dict[str, Any]], bool]:
    """Validate and bound one POLICY_HISTORY_KEY entry. Returns (sanitized, overflowed)."""
    if not isinstance(raw, Mapping):
        return None, True
    raw_basis = basis if basis is not None else raw.get("_basis")
    if raw_basis is None:
        clean_basis = "last_valuation_event"
    elif isinstance(raw_basis, str) and raw_basis in _ALLOWED_POLICY_BASES:
        clean_basis = raw_basis
    else:
        return None, True

    raw_obs = observed_at if observed_at is not None else raw.get("_observed_at")
    clean_obs: Optional[str] = None
    if raw_obs is not None:
        clean_obs = _bounded_ladder_text(raw_obs, _MAX_POLICY_OBSERVED_AT_BYTES)
        if clean_obs is None:
            return None, True

    raw_u = unavailable if unavailable is not None else raw.get("_unavailable")
    clean_u: Optional[dict[str, str]] = None
    if raw_u is not None:
        if not isinstance(raw_u, Mapping) or any(k not in ("reason", "observed_at") for k in raw_u):
            return None, True
        u_reason = _bounded_ladder_text(raw_u.get("reason"), _MAX_POLICY_UNAVAILABLE_REASON_BYTES)
        if u_reason is None:
            return None, True
        clean_u = {"reason": u_reason}
        if raw_u.get("observed_at") is not None:
            u_obs = _bounded_ladder_text(raw_u.get("observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
            if u_obs is None:
                return None, True
            clean_u["observed_at"] = u_obs

    entry: dict[str, Any] = {}
    for key in _POLICY_FACT_KEYS:
        if key not in raw or raw[key] is None:
            continue
        val = raw[key]
        if key in _POLICY_TEXT_FIELD_CAPS:
            bounded = _bounded_ladder_text(val, _POLICY_TEXT_FIELD_CAPS[key])
            if bounded is None:
                return None, True
            entry[key] = bounded
        elif key in _POLICY_NUM_FIELDS:
            num = _finite(val)
            if num is None:
                return None, True
            if num > 0:
                entry[key] = num
    if not entry.get("risk_policy_digest") and not entry.get("unavailable_reason"):
        return None, True
    entry["_basis"] = clean_basis
    if clean_obs is not None:
        entry["_observed_at"] = clean_obs
    if clean_u is not None:
        entry["_unavailable"] = clean_u
    return entry, False


def _policy_core_tuple(
    ref: Mapping[str, Any],
    gross_limit: Optional[float],
    dd_limit: Optional[float],
    dd_warn: Optional[float],
    unavail: Optional[Mapping[str, Any]],
) -> tuple[Any, ...]:
    if "risk_policy_id" in ref:
        ref_key: tuple[Any, ...] = (
            "resolved",
            ref.get("risk_policy_id"),
            ref.get("risk_policy_version"),
            ref.get("risk_policy_digest"),
        )
    else:
        ref_key = ("unavailable", ref.get("unavailable_reason"))
    u_key = (unavail.get("reason"), unavail.get("observed_at")) if isinstance(unavail, Mapping) else None
    return (ref_key, gross_limit, dd_limit, dd_warn, u_key)


def _policy_core_equal(row: Mapping[str, Any], hist_entry: Mapping[str, Any]) -> bool:
    r_ref, r_gl, r_dl, r_dw, _r_nulls, r_u = _extract_policy_fields(_target_policy_from_row(row))
    h_ref, h_gl, h_dl, h_dw, _h_nulls, h_u = _extract_policy_fields(hist_entry)
    return _policy_core_tuple(r_ref, r_gl, r_dl, r_dw, r_u) == _policy_core_tuple(
        h_ref, h_gl, h_dl, h_dw, h_u
    )


def _row_covers_history_entry(row: Mapping[str, Any], hist_entry: Mapping[str, Any]) -> bool:
    if not _policy_core_equal(row, hist_entry):
        return False
    h_obs = hist_entry.get("_observed_at")
    if h_obs is None:
        return True
    r_obs = row.get("_policy_observed_at")
    if r_obs is None:
        return False
    return _ts_compare(r_obs, h_obs) != -1


def _is_unverified_pre_upgrade_row(row: Mapping[str, Any], *, is_pre_upgrade: bool) -> bool:
    if int(row.get("_rank", 1)) < 1:
        return False
    if _is_quarantined_pre_upgrade_row(row):
        return False
    if not str(row.get("_runtime_binding_id") or "").strip():
        return True
    if is_pre_upgrade and not str(row.get("_policy_observed_at") or "").strip() and (
        _row_has_ladder_evidence(row) or _policy_resolved(row)
    ):
        return True
    return False


def _is_policy_key_pre_upgrade_unverified(current: Mapping[str, Any], pool_str: str) -> bool:
    """True when POLICY_KEY holds pre-upgrade resolved policy facts with no timestamp proof."""
    if not pool_str or not _is_summary_pre_upgrade_unverified(current, pool_str):
        return False
    stored = current.get(POLICY_KEY)
    if not isinstance(stored, Mapping):
        return False
    if (
        stored.get("unavailable_reason") == _QUARANTINE_UNAVAILABLE_REASON
        and not stored.get("risk_policy_digest")
    ):
        return False
    if not (_policy_has_ladder_evidence(stored) or bool(stored.get("risk_policy_digest"))):
        return False
    return not str(current.get(POLICY_OBSERVED_AT_KEY) or "").strip()


def _quarantine_day_bound(
    current: Mapping[str, Any],
    pool_str: str,
    *,
    max_day_iso: Optional[str] = None,
    include_latest_event_at: bool = True,
) -> Optional[str]:
    candidates: list[str] = []
    for raw_d in (current.get(POLICY_RESOLVED_DAY_KEY), max_day_iso):
        d = _iso_day_str(raw_d)
        if d is not None:
            candidates.append(d)
    raw_rows = current.get(ROWS_KEY)
    if isinstance(raw_rows, list):
        for r in raw_rows:
            if (
                isinstance(r, Mapping)
                and (not pool_str or str(r.get("pool_id") or "").strip() == pool_str)
                and int(r.get("_rank", 0)) >= 1
            ):
                d = _iso_day_str(r.get("as_of"))
                if d is not None:
                    candidates.append(d)
    if include_latest_event_at:
        latest_ev_day = _taipei_date(current.get("_binding_latest_event_at") or current.get("last_event_at"))
        if latest_ev_day is not None:
            candidates.append(latest_ev_day.isoformat())
    return max(candidates) if candidates else None


def _quarantine_pre_upgrade_policy_key(
    current: dict[str, Any],
    pool_str: str,
    *,
    max_day_iso: Optional[str] = None,
    include_latest_event_at: bool = True,
) -> bool:
    """Replace unproven pre-upgrade POLICY_KEY ladder limits with a fail-closed marker."""
    q_day = _quarantine_day_bound(
        current, pool_str, max_day_iso=max_day_iso, include_latest_event_at=include_latest_event_at
    )
    if _is_policy_key_pre_upgrade_unverified(current, pool_str):
        preserve_stored_policy_evidence(current, pool_id=pool_str)
        stored = current[POLICY_KEY]
        basis = str(stored.get("_basis") or "last_valuation_event")
        if basis not in _ALLOWED_POLICY_BASES:
            basis = "last_valuation_event"
        current[POLICY_KEY] = {
            "unavailable_reason": _QUARANTINE_UNAVAILABLE_REASON,
            "_basis": basis,
        }
        if q_day is not None:
            current[POLICY_RESOLVED_DAY_KEY] = q_day
        else:
            current.pop(POLICY_RESOLVED_DAY_KEY, None)
        current.pop(POLICY_OBSERVED_AT_KEY, None)
        return True
    stored = current.get(POLICY_KEY)
    if (
        isinstance(stored, Mapping)
        and stored.get("unavailable_reason") == _QUARANTINE_UNAVAILABLE_REASON
        and not stored.get("risk_policy_digest")
        and q_day is not None
    ):
        prev_q = _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
        if prev_q is None or q_day > prev_q:
            current[POLICY_RESOLVED_DAY_KEY] = q_day
            return True
    return False


def _apply_policy_to_row(row: dict[str, Any], target_policy: Optional[Mapping[str, Any]]) -> bool:
    """Reconcile a row's policy fields to ``target_policy``. Returns True if the row changed."""
    ref, gross_limit, dd_limit, dd_warn, policy_nulls, seen_unavailable = _extract_policy_fields(target_policy)
    old_nulls = {k: v for k, v in (row.get("nulls_base") or {}).items() if k in _POLICY_NULL_KEYS}
    old_unavail = dict(row["policy_unavailable"]) if isinstance(row.get("policy_unavailable"), Mapping) else None
    if (
        row.get("policy_ref") == ref
        and row.get("gross_limit") == gross_limit
        and row.get("drawdown_limit") == dd_limit
        and row.get("drawdown_warn_limit") == dd_warn
        and old_nulls == policy_nulls
        and old_unavail == seen_unavailable
    ):
        return False
    prev_digest = row.get("digest")
    row["policy_ref"] = ref
    row["gross_limit"] = gross_limit
    row["drawdown_limit"] = dd_limit
    row["drawdown_warn_limit"] = dd_warn
    new_nulls = {k: v for k, v in (row.get("nulls_base") or {}).items() if k not in _POLICY_NULL_KEYS}
    new_nulls.update(policy_nulls)
    row["nulls_base"] = new_nulls
    if seen_unavailable is not None:
        row["policy_unavailable"] = seen_unavailable
    else:
        row.pop("policy_unavailable", None)
    if prev_digest is not None:
        row["previous_digest"] = prev_digest
    row["revision"] = int(row.get("revision") or 1) + 1
    return True


def _pnl_snapshot_observation(ev: Mapping[str, Any], meta: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """Derive a known quarter_equity_observation using the same rule as live projection."""
    if meta.get("derived_from_threshold_evaluation") is True:
        return None
    metrics = ev.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    from services.execution.lean_runtime.performance_telemetry import quarter_equity_observation

    obs = quarter_equity_observation(
        metrics,
        meta,
        as_of=ev.get("pnl_as_of") or metrics.get("pnl_as_of") or meta.get("valuation_as_of"),
    )
    if isinstance(obs, dict) and obs.get("status") == "known":
        return obs
    return None


def _event_binding_effective_at(ev: Mapping[str, Any], meta: Mapping[str, Any]) -> Optional[datetime]:
    """Extract parsed effective_at timestamp matching live _binding_effective_boundary."""
    created_dt = _parse(ev.get("created_at"))
    candidates: list[Any] = [
        meta.get("runtime_binding_effective_at"),
        meta.get("binding_effective_at"),
    ]
    for container_key in ("runtime_binding", "binding"):
        container = meta.get(container_key)
        if isinstance(container, Mapping):
            candidates.append(container.get("effective_at"))
    for val in candidates:
        parsed = _parse(val)
        if parsed is None:
            continue
        if created_dt is not None and parsed > created_dt:
            continue
        return parsed
    return None


def _event_binding_effective_day(ev: Mapping[str, Any], meta: Mapping[str, Any]) -> Optional[str]:
    """Extract Taipei ISO day of an event's binding effective boundary when non-contradictory."""
    parsed = _event_binding_effective_at(ev, meta)
    if parsed is None:
        return None
    return parsed.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date().isoformat()


def _replay_event_sort_key(item: tuple[int, Mapping[str, Any]]) -> tuple[int, str, int]:
    idx, ev = item
    dt = _parse(ev.get("created_at"))
    if dt is not None:
        return (0, dt.isoformat(), idx)
    return (1, str(ev.get("created_at") or ""), idx)


def _prepare_verified_replay_events(
    current: Mapping[str, Any],
    pool_str: str,
    events: Sequence[Mapping[str, Any]],
    *,
    binding_order: Sequence[str] = (),
    binding_effective_ats: Optional[Mapping[str, str]] = None,
) -> tuple[bool, list[Mapping[str, Any]], dict[str, datetime], set[str]]:
    """Apply live binding-generation rollover and retired-binding reclaim rules to replay.

    Returns ``(ok, accepted_events, effective_at_by_binding, retired_bindings)``.
    Returns ``(False, [], {}, set())`` on any binding-generation contradiction or ambiguity
    that prevents proving the replay matches live execution.
    """
    sorted_events = [
        ev for _, ev in sorted(enumerate(events), key=_replay_event_sort_key) if isinstance(ev, Mapping)
    ]
    effective_order: list[str] = []
    for b in binding_order:
        if isinstance(b, str) and b.strip() and b.strip() not in effective_order:
            effective_order.append(b.strip())
    order_index = {b: i for i, b in enumerate(effective_order)}

    catalog_eff_at: dict[str, datetime] = {}
    if isinstance(binding_effective_ats, Mapping):
        for raw_b, raw_ts in binding_effective_ats.items():
            if not isinstance(raw_b, str) or not raw_b.strip():
                continue
            dt = _parse(raw_ts)
            if dt is None:
                return False, [], {}, set()
            catalog_eff_at[raw_b.strip()] = dt

    for i in range(len(effective_order)):
        b_i = effective_order[i]
        dt_i = catalog_eff_at.get(b_i)
        if dt_i is None:
            continue
        for j in range(i + 1, len(effective_order)):
            b_j = effective_order[j]
            dt_j = catalog_eff_at.get(b_j)
            if dt_j is not None and dt_j <= dt_i:
                return False, [], {}, set()

    cur_binding = _current_runtime_binding_id(current)
    cur_first_at = _parse(current.get("_binding_first_event_at"))
    if cur_binding and cur_binding in order_index:
        for raw_rb in current.get("_retired_binding_ids") or ():
            if isinstance(raw_rb, str) and raw_rb.strip() in order_index:
                if order_index[raw_rb.strip()] > order_index[cur_binding]:
                    return False, [], {}, set()
    if cur_binding and cur_binding in catalog_eff_at:
        cur_sum_eff = _parse(current.get("_binding_effective_at"))
        if cur_sum_eff is not None and cur_sum_eff != catalog_eff_at[cur_binding]:
            return False, [], {}, set()

    active_bid: Optional[str] = None
    retired_bids: set[str] = set()
    active_eff_at: Optional[datetime] = None
    active_first_at: Optional[datetime] = None
    seen_eff_at: dict[str, datetime] = {}
    accepted_events: list[Mapping[str, Any]] = []

    def _ambiguous_later_binding(bid: str, event_at: datetime) -> bool:
        if bid not in order_index:
            return False
        idx = order_index[bid]
        for later_b in effective_order[idx + 1:]:
            later_eff = catalog_eff_at.get(later_b)
            if later_eff is not None and event_at >= later_eff:
                return True
            if later_b == cur_binding and cur_first_at is not None and event_at >= cur_first_at:
                return True
        return False

    for ev in sorted_events:
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        bid = str(
            ev.get("binding_id")
            or ev.get("runtime_binding_id")
            or meta.get("binding_id")
            or meta.get("runtime_binding_id")
            or ""
        ).strip()
        event_at = _parse(ev.get("created_at"))
        ev_type = str(ev.get("event_type") or "")
        if not bid or event_at is None:
            return False, [], {}, set()
        ev_eff_at = _event_binding_effective_at(ev, meta)
        if bid in catalog_eff_at:
            if event_at < catalog_eff_at[bid]:
                return False, [], {}, set()
            if ev_eff_at is not None and ev_eff_at != catalog_eff_at[bid]:
                return False, [], {}, set()
        if ev_eff_at is not None:
            if bid in seen_eff_at and seen_eff_at[bid] != ev_eff_at:
                return False, [], {}, set()
            seen_eff_at[bid] = ev_eff_at
        cand_eff_at = ev_eff_at

        if active_bid is None:
            if _ambiguous_later_binding(bid, event_at):
                return False, [], {}, set()
            active_bid = bid
            active_eff_at = cand_eff_at
            active_first_at = event_at
            accepted_events.append(ev)
            continue

        if bid == active_bid:
            if _ambiguous_later_binding(bid, event_at):
                return False, [], {}, set()
            if active_first_at is None or event_at < active_first_at:
                active_first_at = event_at
            if active_eff_at is None and cand_eff_at is not None and (
                active_first_at is None or cand_eff_at <= active_first_at
            ):
                active_eff_at = cand_eff_at
            accepted_events.append(ev)
            continue

        if bid in retired_bids:
            # Retired bindings are immutable tombstones and can never reclaim the projection.
            continue

        rollback_parent = str(ev.get("rollback_parent") or "").strip()
        accepted_rollover = False
        if rollback_parent and rollback_parent == active_bid and (
            event_at is not None or cand_eff_at is not None
        ):
            accepted_rollover = True
        elif active_eff_at is not None and cand_eff_at is not None:
            accepted_rollover = cand_eff_at > active_eff_at
        elif cand_eff_at is not None and active_eff_at is None:
            accepted_rollover = active_first_at is not None and cand_eff_at > active_first_at

        if not accepted_rollover and ev_type in ("runtime_state_snapshot", "heartbeat"):
            af = meta.get("account_facts")
            rev = af.get("ledger_revision") if isinstance(af, Mapping) else None
            if (
                isinstance(af, Mapping)
                and isinstance(rev, int)
                and not isinstance(rev, bool)
                and not af.get("unavailable_reason")
                and isinstance(af.get("positions"), list)
            ):
                lineage = af.get("binding_lineage")
                if (
                    isinstance(lineage, (list, tuple))
                    and list(lineage[-1:]) == [bid]
                    and active_bid in lineage[:-1]
                ):
                    accepted_rollover = True

        if accepted_rollover:
            if active_bid in order_index and bid in order_index and order_index[bid] < order_index[active_bid]:
                return False, [], {}, set()
            if _ambiguous_later_binding(bid, event_at):
                return False, [], {}, set()
            retired_bids.add(active_bid)
            active_bid = bid
            active_eff_at = cand_eff_at
            active_first_at = event_at
            accepted_events.append(ev)
            continue

        # Discard only when persisted _binding_first_event_at proves live projection
        # rejected this candidate before cur_binding became active; otherwise fail closed
        # because an omitted plain heartbeat may have switched generations earlier.
        if (
            cur_binding
            and bid == cur_binding
            and cur_first_at is not None
            and event_at < cur_first_at
        ):
            continue
        return False, [], {}, set()

    if cur_binding and active_bid != cur_binding:
        return False, [], {}, set()
    merged_eff_ats = dict(seen_eff_at)
    merged_eff_ats.update(catalog_eff_at)
    return True, accepted_events, merged_eff_ats, retired_bids


def _target_policy_from_row(row: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    if _policy_resolved(row):
        pol = _policy_from_row(row)
        if pol is not None and isinstance(row.get("policy_unavailable"), Mapping):
            pol["_unavailable"] = dict(row["policy_unavailable"])
        return pol
    if _policy_unavailable(row):
        return {"unavailable_reason": row["policy_ref"]["unavailable_reason"]}
    return None


_LEGACY_SEARCH_STEPS = 100000  # per day; past it only the in-order and reversed arrivals prove a row
_LEGACY_SEARCH_KINDS = 64  # distinct writes of one day; more are not reordered
_LEGACY_STARTS = 32  # distinct states a day can start from; past it that day and later ones cannot refute
_LEGACY_LATE = 8  # distinct late writes tried, of the previous day or of earlier ones; more are not tried
_LEGACY_START = (None, -1, None, None, None, None, None, None, None)  # see _legacy_apply


def _untimed_publications(steps: Sequence[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """``steps`` with the publications no order can tell apart made equal, so repeats cost their count.

    Without a refusal, all a book changes is whether it is flat. Neighbouring revisions that agree on that
    are one revision, and a time only decides between two books of one revision that disagree.
    """
    publications = [step[5] for step in steps if step[5] is not None]
    if any(refused_at is not None for _, _, refused_at in publications):
        return list(steps)
    flats: dict[int, set[bool]] = {}
    times: dict[int, str] = {}
    for _, book, _ in publications:
        if book is not None:
            flats.setdefault(book[0], set()).add(book[2])
            times[book[0]] = min(book[1], times.get(book[0], book[1]))
    same: dict[int, int] = {}  # revision -> the highest of its run
    top: Optional[int] = None
    for revision in sorted(flats, reverse=True):
        if top is None or len(flats[revision]) > 1 or flats[revision] != flats[top]:
            top = revision
        same[revision] = top
    return [
        step if step[5] is None or step[5][1] is None or len(flats[step[5][1][0]]) > 1 else
        (*step[:5], (step[5][0], (same[step[5][1][0]], times[same[step[5][1][0]]], step[5][1][2]), None), *step[6:])
        for step in steps
    ]


def _legacy_row_revisions(
    events: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, int], Callable[..., int], Callable[..., tuple[set[Any], bool]]]:
    """What the b9495a9d writer can have left on each day's row, given the inventory's own events.

    Returns ``(in_order, any_order, end_states)``. Delivery order was not retained, so ``end_states(day)`` gives
    ``(state, revision)`` over the arrival orders of that day's events, and whether that is all of them. One read
    or policy of an earlier listed day may also arrive during this one; those ends only add to what a row can be.
    ``any_order(day, pair, needed)`` is the highest flat-row revision of an order ending on ``pair``. Only a
    judgement that replaces no amount may rely on it: a possible arrival order is not evidence that an amount
    was overwritten.
    """
    by_day: dict[str, list[tuple[Any, ...]]] = {}
    for step in _untimed_publications([step for ev in events for step in _legacy_steps(ev)]):
        by_day.setdefault(step[0].isoformat(), []).append(step)
    state = _LEGACY_START
    before: dict[str, tuple[Any, ...]] = {}
    in_order: dict[str, int] = {}
    for day in sorted(by_day):
        before[day] = _next_day(state)
        state, revision, _ = _legacy_run(before[day], by_day[day])
        if revision and _legacy_flat_row(state):
            in_order[day] = revision

    # An earlier day's arrival order decides what the writer carried into the next one, so each day is
    # searched from every state the days before it can have left, not only the in-order one.
    searched: dict[str, tuple[set[Any], bool]] = {}
    pending = sorted(by_day)
    # (in-day starts, all of them, starts only a late delivery leaves, the previous day's (starts, writes))
    carried: list[Any] = [(frozenset({_LEGACY_START}), True, frozenset(), None)]
    older: dict[tuple[Any, ...], tuple[Any, ...]] = {}  # what days before the previous one can deliver late

    def search(day: str) -> None:
        starts, known, late_starts, previous = carried[0]
        steps = by_day[day]
        kinds: dict[tuple[Any, ...], int] = {}
        for step in steps:
            kinds[step] = kinds.get(step, 0) + 1
        writes = tuple(sorted(kinds.items(), key=repr))
        ends, complete = _day_end_states(starts, writes)
        ends = set(ends)
        if not complete:
            # Partly searched: any order tried can prove a row, and nothing can refute one.
            ends |= {_legacy_run(first, order) for first in (before[day], *starts)
                     for order in (steps, steps[::-1])}
        late = set(_day_end_states(late_starts, writes)[0]) if late_starts else set()
        if previous is not None:
            late |= _late_end_states(*previous, writes)
        # From further back only the policy read is carried: the account and book it came with are long replaced.
        if len(older) <= _LEGACY_LATE:
            for arrived in older.values():
                added = dict(writes)
                added[arrived] = added.get(arrived, 0) + 1
                late |= _day_end_states(starts, tuple(sorted(added.items(), key=repr)))[0]
        if previous is not None:
            for step, _ in previous[1]:
                if (step[2] is not None or step[3] is not None) and _only_moves_policy(step, previous[1]):
                    claim = step[7][0] if step[7] else None
                    older[(step[2], step[3], claim)] = (step[0], False, *step[2:4], None, None, None, step[7])
        searched[day] = (ends | late, known and complete)
        following = sorted({_next_day(end[0]) for end in ends}, key=repr)
        bounded = len(following) <= _LEGACY_STARTS
        if not bounded:
            following = following[:_LEGACY_STARTS]
        extra = sorted({_next_day(end[0]) for end in late} - set(following), key=repr)[:_LEGACY_STARTS]
        carried[0] = (
            frozenset(following), known and complete and bounded, frozenset(extra),
            (starts | late_starts, writes),
        )

    def end_states(day: str) -> tuple[set[Any], bool]:
        if day not in by_day:
            return set(), True
        while day not in searched:
            search(pending.pop(0))
        return searched[day]

    def any_order(day: str, pair: tuple[float, float], needed: int) -> int:
        if day not in by_day:
            return 1
        return max(
            [in_order.get(day, 1)]
            + [n for state, n, _ in end_states(day)[0] if _legacy_flat_row(state) and state[6][0] == pair and n <= needed]
        )

    return in_order, any_order, end_states


def _legacy_flat_row(state: tuple[Any, ...]) -> bool:
    return state[6] is not None and state[6][0] != "valued"


def _next_day(state: tuple[Any, ...]) -> tuple[Any, ...]:
    """A new day starts a new row; everything else the writer held carries over."""
    return (*state[:6], None, *state[7:])


def _legacy_run(state: tuple[Any, ...], steps: Sequence[Any]) -> tuple[tuple[Any, ...], int, Any]:
    """``(state, revision, replaced)``: ``replaced`` is the day's row that the last write replaced."""
    revision, replaced = 0, None
    for step in steps:
        before = state[6]
        state, wrote = _legacy_apply(state, step)
        revision += wrote
        if wrote:
            replaced = before
    return state, revision, replaced


def _only_moves_policy(step: tuple[Any, ...], writes: Sequence[tuple[tuple[Any, ...], int]]) -> bool:
    """A policy-bearing write whose late arrival could move no amount: its book is older than another of its
    day's and its account is one another write also states."""
    others = [s for s, _ in writes if s != step]
    account, publication = step[4], step[5]
    if (step[2] is None and step[3] is None) or (account is not None and all(s[4] != account for s in others)):
        return False
    if publication is None:
        return True
    _, book, refused_at = publication
    return refused_at is None and (
        book is None or any(
            s[5] and s[5][1] and (book[0] < s[5][1][0] or (book[0], book[2]) == (s[5][1][0], s[5][1][2]))
            for s in others)
    )


def _late_end_states(
    firsts: frozenset,
    earlier: tuple[tuple[tuple[Any, ...], int], ...],
    writes: tuple[tuple[tuple[Any, ...], int], ...],
) -> set[Any]:
    """The day's ends when one stale write of the previous day (``earlier``, from ``firsts``) arrives during it.

    That write changes what the writer holds but derives no row of this day. Its own day is searched without
    it. No end found here refutes a row, and past a bound none is added, so the row stays refused.
    """
    carrying = [step for step, _ in earlier if _only_moves_policy(step, earlier)]
    if len(carrying) > _LEGACY_LATE:
        return set()
    ends: set[Any] = set()
    for step in carrying:
        rest = tuple((s, n - (s == step)) for s, n in earlier if n - (s == step))
        starts = sorted({_next_day(end[0]) for end in _day_end_states(firsts, rest)[0]}, key=repr)
        if not starts:
            continue
        added = dict(writes)
        arrived = (step[0], False, *step[2:6], None, step[7])
        added[arrived] = added.get(arrived, 0) + 1
        ends |= _day_end_states(
            frozenset(starts[:_LEGACY_STARTS]), tuple(sorted(added.items(), key=repr)))[0]
    return ends


@functools.lru_cache(maxsize=16384)  # a day takes a few searches; 400 retained days of the 8 tracked pools
def _day_end_states(
    firsts: frozenset, kinds: tuple[tuple[tuple[Any, ...], int], ...]
) -> tuple[frozenset, bool]:
    """``(ends, complete)``: every ``(state, revision, replaced)`` some arrival order of the day's writes can leave,
    from any state in ``firsts``.

    Orders that consumed the same writes and reached the same state merge, keeping their revisions as bits, so
    repeated writes cost their count and not their permutations. Cached: every judgement of one startup shares
    one search per day. Past the step bound, a depth-first walk of the same size returns the orders it can
    finish: each is a possible arrival, so it proves its row, and ``complete`` says none of them refutes one.
    """
    if len(kinds) > _LEGACY_SEARCH_KINDS:
        return frozenset(), False
    steps = [step for step, _ in kinds]
    left_all = tuple(n for _, n in kinds)
    layer: dict[tuple[tuple[int, ...], tuple[Any, ...]], dict[Any, int]] = {
        (left_all, first): {None: 1} for first in firsts}
    applied: dict[tuple[tuple[Any, ...], int], tuple[tuple[Any, ...], bool]] = {}
    budget = _LEGACY_SEARCH_STEPS
    for _ in range(sum(left_all)):
        following: dict[tuple[tuple[int, ...], tuple[Any, ...]], dict[Any, int]] = {}
        for (left, state), written in layer.items():
            for i, step in enumerate(steps):
                if not left[i]:
                    continue
                budget -= 1
                if budget < 0:
                    return _some_end_states(firsts, kinds), False
                if (state, i) not in applied:
                    applied[(state, i)] = _legacy_apply(state, step)
                reached, wrote = applied[(state, i)]
                node = ((*left[:i], left[i] - 1, *left[i + 1:]), reached)
                merged = following.setdefault(node, {})
                for replaced, revisions in written.items():
                    if wrote:
                        replaced, revisions = state[6], revisions << 1
                    merged[replaced] = merged.get(replaced, 0) | revisions
        layer = following
    return frozenset(
        (state, n, replaced) for (_, state), written in layer.items() for replaced, revisions in written.items()
        for n in range(revisions.bit_length()) if revisions >> n & 1
    ), True


def _some_end_states(firsts: frozenset, kinds: tuple[tuple[tuple[Any, ...], int], ...]) -> frozenset:
    stack = [(tuple(n for _, n in kinds), first, 0, None) for first in sorted(firsts, key=repr)]
    seen, ends, budget = {node[:3] for node in stack}, set(), _LEGACY_SEARCH_STEPS
    apply = functools.lru_cache(maxsize=None)(_legacy_apply)
    while stack and budget > 0:
        left, state, revision, replaced = stack.pop()
        if not any(left):
            ends.add((state, revision, replaced))
            continue
        for i, (step, _) in enumerate(kinds):
            if left[i]:
                budget -= 1
                reached, wrote = apply(state, step)
                node = ((*left[:i], left[i] - 1, *left[i + 1:]), reached, revision + wrote)
                if node not in seen:
                    seen.add(node)
                    stack.append((*node, state[6] if wrote else replaced))
    return frozenset(ends)


def warm_legacy_writes(events: Sequence[Mapping[str, Any]]) -> None:
    """Search each day's arrival orders now, so a caller's later judgements under its lock find them cached."""
    end_states = _legacy_row_revisions(events)[2]
    for day in {step[0].isoformat() for ev in events for step in _legacy_steps(ev)}:
        end_states(day)


def _legacy_steps(ev: Mapping[str, Any]) -> list[tuple[Any, ...]]:
    """What one event does to the b9495a9d writer: ``(day, closes, resolved policy, failure, account,
    ledger publication, valuation, binding claim)``; a valuation of another day than the event's own is a second
    step. The publication is ``(fill count, book, refused at)``."""
    meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
    ev_type = str(ev.get("event_type") or "")
    day = _taipei_date(ev.get("created_at"))
    if day is None:
        return []
    failed = policy = account = flat = valuation = None
    raw = meta.get("risk_policy_facts")
    if isinstance(raw, Mapping) and _writes_policy(ev):
        if raw.get("unavailable_reason") and not raw.get("risk_policy_digest"):
            failed = str(raw["unavailable_reason"])
        elif raw.get("risk_policy_digest"):
            limits = (_finite(raw.get(k)) for k in ("gross_limit", "drawdown_risk_off", "drawdown_warn"))
            policy = (
                *(raw.get(k) for k in ("risk_policy_id", "risk_policy_version", "risk_policy_digest")),
                "runtime_state_snapshot" if ev_type == "runtime_state_snapshot" else "last_valuation_event",
                *(v if v is not None and v > 0 else None for v in limits),
            )
    acc = meta.get("account_facts")
    if ev_type in ("runtime_state_snapshot", "heartbeat") and isinstance(acc, Mapping):
        fc = _ledger_count(acc.get("fill_count"))
        positions, book, refused_at = acc.get("positions"), None, None
        # The older writer publishes positions only from a ledger book that states its revision; a book
        # without one is at most a refusal, and it derives a row only from a published flat book.
        if "ledger_revision" in acc:
            revision = acc.get("ledger_revision")
            if isinstance(revision, int) and not isinstance(revision, bool):
                book = (revision, str(ev.get("created_at")), isinstance(positions, list) and all(
                    isinstance(p, Mapping) and _finite(p.get("quantity")) == 0.0 for p in positions))
            elif isinstance(acc.get("unavailable_reason"), str) and acc["unavailable_reason"]:
                refused_at = str(ev.get("created_at"))
        if fc is not None or book is not None or refused_at is not None:
            flat = (fc, book, refused_at)
        if fc is not None and _account_pair(acc) is not None:
            account = (_account_pair(acc), fc)
    valued_day = None
    if ev_type == "pnl_snapshot":
        observed = _pnl_snapshot_observation(ev, meta)
        base, _ = build_base(valuation=observed, metadata=meta, pool_id="pool", binding=None,
                             event_created_at=ev.get("created_at")) if observed else (None, None)
        if base is not None:
            valued_day = date.fromisoformat(base["as_of"])
            valuation = (
                json.dumps(base, sort_keys=True),
                ev.get("created_at") if _policy_unavailable(base) else None,  # only a failed read is dated
            )
    closes = _taipei_day_after_close(ev.get("created_at")) == day
    own = valuation if valued_day == day else None
    bound = None
    bid = str(ev.get("binding_id") or ev.get("runtime_binding_id") or "").strip()
    if bid:
        lineage = acc.get("binding_lineage") if ev_type in ("runtime_state_snapshot", "heartbeat") and \
            isinstance(acc, Mapping) else None
        bound = (
            bid, _event_binding_effective_at(ev, meta), str(ev.get("rollback_parent") or "").strip(),
            tuple(str(b) for b in lineage) if isinstance(lineage, (list, tuple)) else (),
        )
    steps = [(day, closes, policy, failed, account, flat, own, bound)]
    if valuation is not None and own is None:
        steps.append((valued_day, False, None, None, None, None, valuation, bound))
    return steps


def _legacy_apply(state: tuple[Any, ...], step: tuple[Any, ...]) -> tuple[tuple[Any, ...], bool]:
    """One b9495a9d write. State: account, fill count, stored policy, its day, failure reason and day, row,
    ledger book ``(revision, published at, flat)``, ``(binding, effective at, retired bindings)``. Returns the state and whether the day's row revision moved.

    As that writer did, a failed read never replaces resolved policy, neither in the store nor on the row, the
    revision moves only when the row changes, and a valued row is never rewritten by a flat one.
    """
    account, fill_count, policy, resolved_day, unresolved, unavail_day, row, book, held = state
    day, closes, new_policy, failed, new_account, publication, valuation, claim = step
    if claim is not None:
        bid, effective_at, parent, lineage = claim
        current, current_at, retired = held or (bid, effective_at, frozenset())
        if bid != current:
            # As that writer did: a retired binding never returns, and another one takes over only with
            # evidence of a newer generation. Its account, policy and book start empty; rows stay.
            if bid in retired or not (
                parent == current
                or (effective_at is not None and (current_at is None or effective_at > current_at))
                or (lineage[-1:] == (bid,) and current in lineage[:-1])
            ):
                return state, False
            held = (bid, effective_at, retired | {current})
            account, fill_count, policy, unresolved, unavail_day, book = None, -1, None, None, None, None
        else:
            held = (current, current_at or effective_at, retired)
    if failed is not None:
        unresolved, unavail_day = failed, day
    if new_policy is not None:
        policy, resolved_day = new_policy, max(day, resolved_day or day)
    if new_account is not None and new_account[1] >= max(fill_count, 0):
        account = new_account[0]
    if publication is not None:
        count, candidate, refused_at = publication
        if count is not None:
            fill_count = max(fill_count, count)
        stored_at = book[1] if book is not None else None
        if candidate is not None:
            # A newer revision, or the same one published later; a refusal newer than it stays.
            if stored_at is None or candidate[0] > book[0] or (
                candidate[0] == book[0] and _ts_compare(candidate[1], stored_at) == 1
            ):
                refusal = book[3] if book is not None else None
                if refusal is not None and _ts_compare(refusal, candidate[1]) != 1:
                    refusal = None
                book = (*candidate, refusal)
        elif refused_at is not None:
            if book is None:
                book = (None, None, False, refused_at)
            elif (stored_at is None or _ts_compare(refused_at, stored_at) == 1) and (
                book[3] is None or _ts_compare(refused_at, book[3]) == 1
            ):
                book = (*book[:3], refused_at)
    flat = book is not None and book[2] and book[3] is None
    wrote = False
    if valuation is not None:
        row, wrote = _legacy_value(row, day, *valuation)
    if flat and account is not None and closes and (row is None or row[0] != "valued"):
        if policy is None:
            fields: Any = unresolved
        elif resolved_day != day and (unavail_day == day or failed):
            fields = unresolved
        else:
            fields = policy
        if row is not None and isinstance(row[1], tuple) and not isinstance(fields, tuple):
            fields = row[1]
        if row != (account, fields):
            row, wrote = (account, fields), True
    return (account, fill_count, policy, resolved_day, unresolved, unavail_day, row, book, held), wrote


def _legacy_value(row: Optional[tuple[Any, ...]], day: date, base: str, observed_at: Any) -> tuple[Any, bool]:
    """A closing valuation written over the day's row, as ``("valued", row without its revision)``."""
    held: list[dict[str, Any]] = []
    if row is not None and row[0] == "valued":
        held = [{**json.loads(row[1]), "revision": 0}]
    elif row is not None:
        fields = row[1]
        stated = isinstance(fields, tuple)
        limits = fields[4:6] if stated else (None, None)
        held = [{
            "as_of": day.isoformat(), "pool_id": "pool", "_rank": 1, "revision": 0,
            # A merged valuation takes the flat row's policy reasons into its digest.
            "nulls_base": {key: reason for key, reason, limit in zip(_POLICY_NULL_KEYS, (
                "policy_gross_limit_missing", "policy_drawdown_risk_off_missing"), limits) if limit is None},
            "policy_ref": dict(zip(("risk_policy_id", "risk_policy_version", "risk_policy_digest", "basis"), fields))
            if stated else {"unavailable_reason": fields or "risk_policy_facts_missing"},
            **({"gross_limit": fields[4], "drawdown_limit": fields[5], "drawdown_warn_limit": fields[6]}
               if stated else {}),
        }]
    rows, _ = upsert(held, json.loads(base), rank=2, observed_at=observed_at)
    wrote = row is None or rows[0]["revision"] != 0
    written = {k: v for k, v in rows[0].items() if k not in ("revision", "previous_digest")}
    return ("valued", json.dumps(written, sort_keys=True)), wrote


def _build_verified_replay_plan(
    current: Mapping[str, Any],
    pool_str: str,
    events: Sequence[Mapping[str, Any]],
    *,
    binding_order: Sequence[str] = (),
    binding_effective_days: Optional[Mapping[str, str]] = None,
    binding_effective_ats: Optional[Mapping[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Simulate verified replay and strictly prove ownership of every persisted row.

    Returns ``None`` if any persisted row's owning binding cannot be proven without
    borrowing across bindings. Never mutates ``current``.
    """
    sorted_events = [ev for _, ev in sorted(enumerate(events), key=_replay_event_sort_key) if isinstance(ev, Mapping)]

    # Seed binding effective boundaries from catalog, event metadata, and current summary.
    binding_effective_day: dict[str, str] = {}
    parsed_eff_ats: dict[str, datetime] = {}

    def _set_effective_day(bid_raw: Any, iso_day: Optional[str]) -> None:
        if not isinstance(bid_raw, str) or not bid_raw.strip():
            return
        d = _iso_day_str(iso_day)
        if d is None:
            return
        b = bid_raw.strip()
        if b not in binding_effective_day or d < binding_effective_day[b]:
            binding_effective_day[b] = d

    if isinstance(binding_effective_days, Mapping):
        for b, d in binding_effective_days.items():
            _set_effective_day(b, d)
    if isinstance(binding_effective_ats, Mapping):
        for b, ts in binding_effective_ats.items():
            eff_dt = ts if isinstance(ts, datetime) else _parse(ts)
            if eff_dt is not None and isinstance(b, str) and b.strip():
                bs = b.strip()
                if bs not in parsed_eff_ats or eff_dt < parsed_eff_ats[bs]:
                    parsed_eff_ats[bs] = eff_dt
                _set_effective_day(
                    bs, eff_dt.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date().isoformat()
                )
    cur_binding = _current_runtime_binding_id(current)
    cur_first_at = _parse(current.get("_binding_first_event_at"))
    cur_eff_dt = _parse(current.get("_binding_effective_at"))
    if cur_binding and cur_eff_dt is not None:
        if cur_binding not in parsed_eff_ats or cur_eff_dt < parsed_eff_ats[cur_binding]:
            parsed_eff_ats[cur_binding] = cur_eff_dt
        _set_effective_day(
            cur_binding, cur_eff_dt.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date().isoformat()
        )

    # Simulate rank-1 and rank-2 rows together using the exact same observation/build_base/
    # build_idle_base/upsert rules as live projection, with strict per-binding isolation.
    sim_rows: list[dict[str, Any]] = []
    existing_holidays = {date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []}
    sim_holidays: set[date] = set()
    first_holiday_day: Optional[str] = None
    # Per-binding chronological timeline (strictly per binding — zero cross-binding carryover).
    binding_first_day: dict[str, str] = {}
    binding_first_dt: dict[str, datetime] = {}
    binding_last_day: dict[str, str] = {}
    binding_order_seen: list[str] = []
    # (binding_id, day_iso) -> state dict
    day_state: dict[tuple[str, str], dict[str, Any]] = {}
    # binding_id -> {day_iso: (resolved_policy_dict, observed_at)}
    binding_resolved_days: dict[str, dict[str, tuple[dict[str, Any], Optional[str]]]] = {}
    # binding_id -> latest policy state
    binding_latest_policy: dict[str, dict[str, Any]] = {}
    b_flat: dict[str, bool] = {}
    b_has_idle_val: dict[str, bool] = {}
    b_saw_fc_zero: dict[str, bool] = {}
    b_saw_fc_pos: dict[str, bool] = {}
    b_known_val: dict[str, dict[str, Any]] = {}
    b_account: dict[str, dict[str, Any]] = {}
    b_account_obs: dict[str, str] = {}
    b_account_rev: dict[str, int] = {}
    b_revision_floor: dict[str, Any] = {}
    binding_account_by_day: dict[str, dict[str, dict[str, Any]]] = {}
    account_reads: dict[tuple[str, str], list[tuple[float, float]]] = {}
    account_obs_by_day: dict[tuple[str, str], Any] = {}
    close_reads: dict[tuple[str, str], set[tuple[float, float]]] = {}  # adopted by the ledger's order
    stale_closes: dict[tuple[str, str], set[tuple[float, float]]] = {}  # written by the legacy writer only
    close_event_days: set[tuple[str, str]] = set()
    account_order_by_day: dict[tuple[str, str], list[Any]] = {}  # ledger order of the day's adopted reading
    b_lfc: dict[str, int] = {}
    # Reads refused for their counters: no amount they carry is proven, and none is adopted.
    b_unbounded: dict[str, bool] = {}
    account_read_ids: dict[tuple[str, str], set[int]] = {}
    unbounded_by_day: dict[str, dict[str, bool]] = {}
    unbounded_pairs: dict[str, set[tuple[float, float]]] = {}
    first_unbounded_day: dict[str, str] = {}
    refused_reads: set[int] = set()  # id() of events whose read the ledger's order refused
    sim_active_bid: Optional[str] = None
    sim_retired_bids: set[str] = set()

    def _latest_resolved_before(bid: str, day_iso: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        days_map = binding_resolved_days.get(bid)
        if not days_map:
            return None, None
        prior = [d for d in days_map if d < day_iso]
        if not prior:
            return None, None
        pol, obs_at = days_map[max(prior)]
        return dict(pol), obs_at

    def _effective_policy_for_day(bid: str, day_iso: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        st = day_state.get((bid, day_iso))
        if st is not None:
            if st["resolved"] is not None:
                eff = dict(st["resolved"])
                if st["unavail"] is not None and (
                    st["resolved_at"] is None
                    or _ts_compare(st["unavail"].get("observed_at"), st["resolved_at"]) == 1
                ):
                    eff["_unavailable"] = dict(st["unavail"])
                return eff, _bounded_ladder_text(st["resolved_at"], _MAX_POLICY_OBSERVED_AT_BYTES)
            if st["unavail"] is not None:
                return (
                    {"unavailable_reason": st["unavail"]["reason"]},
                    _bounded_ladder_text(st["unavail"].get("observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES),
                )
        return _latest_resolved_before(bid, day_iso)

    for ev in sorted_events:
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        bid = str(
            ev.get("binding_id")
            or ev.get("runtime_binding_id")
            or meta.get("binding_id")
            or meta.get("runtime_binding_id")
            or ""
        ).strip()
        created_at = ev.get("created_at")
        obs_dt = _parse(created_at)
        obs_day = _taipei_date(created_at)
        obs_iso = obs_day.isoformat() if obs_day is not None else None
        ev_type = str(ev.get("event_type") or "")
        if not bid or obs_iso is None:
            continue
        closes_own_day = _taipei_day_after_close(created_at) == obs_day
        if closes_own_day and ev_type in ("runtime_state_snapshot", "heartbeat"):
            close_event_days.add((bid, obs_iso))
        if sim_active_bid is None:
            sim_active_bid = bid
        elif bid != sim_active_bid:
            if bid in sim_retired_bids:
                continue
            sim_retired_bids.add(sim_active_bid)
            sim_active_bid = bid
        ev_eff_dt = _event_binding_effective_at(ev, meta)
        if ev_eff_dt is not None:
            if bid not in parsed_eff_ats or ev_eff_dt < parsed_eff_ats[bid]:
                parsed_eff_ats[bid] = ev_eff_dt
            _set_effective_day(
                bid, ev_eff_dt.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date().isoformat()
            )
        if obs_dt is not None and (bid not in binding_first_dt or obs_dt < binding_first_dt[bid]):
            binding_first_dt[bid] = obs_dt
        if bid not in binding_first_day or obs_iso < binding_first_day[bid]:
            binding_first_day[bid] = obs_iso
        if bid not in binding_last_day or obs_iso > binding_last_day[bid]:
            binding_last_day[bid] = obs_iso
        if bid not in binding_order_seen:
            binding_order_seen.append(bid)

        bounded_bid = _bounded_ladder_text(bid, _MAX_LADDER_BINDING_ID_BYTES) or bid
        if ev_type == "pnl_snapshot":
            obs = _pnl_snapshot_observation(ev, meta)
            if obs is None:
                continue
            new_holidays, _ = holidays_from_marks(obs.get("mark_refs") or [])
            if new_holidays:
                sim_holidays |= new_holidays
                hol_days = [obs_iso]
                val_dt = _parse(obs.get("as_of"))
                if val_dt is not None:
                    hol_days.append(val_dt.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date().isoformat())
                cand_hday = min(hol_days)
                if first_holiday_day is None or cand_hday < first_holiday_day:
                    first_holiday_day = cand_hday
            b_has_idle_val[bid] = True
            b_known_val[bid] = dict(obs)
            val_obs_fc = obs.get("fill_count")
            if isinstance(val_obs_fc, int) and not isinstance(val_obs_fc, bool) and val_obs_fc >= 0:
                b_lfc[bid] = max(b_lfc.get(bid, -1), val_obs_fc)
            basis_name = "last_valuation_event"
        elif ev_type == "runtime_state_snapshot":
            raw_meta_lfc = meta.get("ledger_fill_count")
            if isinstance(raw_meta_lfc, int) and not isinstance(raw_meta_lfc, bool) and raw_meta_lfc >= 0:
                b_lfc[bid] = max(b_lfc.get(bid, -1), raw_meta_lfc)
            raw_acc = meta.get("account_facts")
            if isinstance(raw_acc, Mapping):
                if raw_acc.get("unavailable_reason"):
                    b_flat[bid] = False
                elif isinstance(raw_acc.get("positions"), list):
                    b_flat[bid] = not any(
                        (_finite(p.get("quantity")) or 0.0) != 0.0
                        for p in raw_acc["positions"]
                        if isinstance(p, Mapping)
                    )
                init_cash = _finite(raw_acc.get("initial_cash"))
                cash = _finite(raw_acc.get("cash"))
                raw_fc = raw_acc.get("fill_count")
                if _unbounded_counters(raw_acc):
                    raw_fc = None
                    b_unbounded[bid] = True
                    first_unbounded_day.setdefault(bid, obs_iso)
                    pair = _account_pair(raw_acc)
                    if pair is not None:
                        unbounded_pairs.setdefault(bid, set()).add(pair)
                if isinstance(raw_fc, int) and not isinstance(raw_fc, bool) and raw_fc >= 0:
                    b_lfc[bid] = max(b_lfc.get(bid, -1), raw_fc)
                    if raw_fc == 0:
                        b_saw_fc_zero[bid] = True
                    else:
                        b_saw_fc_pos[bid] = True
                if (
                    init_cash is not None and init_cash > 0
                    and cash is not None and not _cash_is_not_equity(raw_acc)
                    and isinstance(raw_fc, int) and not isinstance(raw_fc, bool) and raw_fc >= 0
                ):
                    b_has_idle_val[bid] = True
                    raw_rev = raw_acc.get("ledger_revision")
                    inc_rev = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None
                    prev_obs = b_account_obs.get(bid)
                    prev_order = [(b_account.get(bid) or {}).get("fill_count"), b_account_rev.get(bid)]
                    below_floor = _below_revision_floor(b_revision_floor.get(bid), raw_fc, inc_rev, created_at)
                    b_revision_floor[bid] = _raised_revision_floor(
                        b_revision_floor.get(bid), raw_fc, inc_rev, created_at
                    )
                    new_acc, new_obs, new_rev, accepted = _merge_account_facts_state(
                        b_account.get(bid),
                        b_account_obs.get(bid),
                        b_account_rev.get(bid),
                        init_cash=init_cash,
                        cash=cash,
                        fc=raw_fc,
                        event_day_iso=obs_iso,
                        event_created_at=created_at,
                        incoming_rev=inc_rev,
                        below_floor=below_floor,
                    )
                    b_account[bid] = new_acc
                    if new_obs is not None:
                        b_account_obs[bid] = new_obs
                    b_account_rev[bid] = new_rev  # an adopted read without a revision never borrows one
                    binding_account_by_day.setdefault(bid, {})[obs_iso] = dict(new_acc)
                    account_reads.setdefault((bid, obs_iso), []).append((init_cash, cash))
                    account_read_ids.setdefault((bid, obs_iso), set()).add(id(ev))
                    # A read behind the ledger's order was still written by the legacy writer, but it
                    # neither closes a day nor dates its reading.
                    adopted = accepted and new_obs == _bounded_ladder_text(created_at, _MAX_POLICY_OBSERVED_AT_BYTES)
                    if adopted:
                        b_unbounded[bid] = False
                    elif below_floor or (
                        _ts_compare(created_at, prev_obs) == 1 and _ledger_order_older([raw_fc, inc_rev], prev_order)
                    ):
                        refused_reads.add(id(ev))
                    if closes_own_day:
                        (close_reads if adopted else stale_closes).setdefault((bid, obs_iso), set()).add(
                            (init_cash, cash)
                        )
                    prior_at = account_obs_by_day.get((bid, obs_iso))
                    if adopted and (prior_at is None or _ts_compare(created_at, prior_at) == 1):
                        account_obs_by_day[(bid, obs_iso)] = created_at
                    if adopted:
                        account_order_by_day[(bid, obs_iso)] = [raw_fc, inc_rev]
                elif _cash_is_not_equity(raw_acc) and _ledger_count(raw_fc) is not None:
                    # It measures no day, but the ledger's order still accepts or refuses it.
                    account_read_ids.setdefault((bid, obs_iso), set()).add(id(ev))
                    held_order = [(b_account.get(bid) or {}).get("fill_count"), b_account_rev.get(bid)]
                    rev = _ledger_count(raw_acc.get("ledger_revision"))
                    if _below_revision_floor(b_revision_floor.get(bid), raw_fc, rev, created_at) or (
                        _ts_compare(created_at, b_account_obs.get(bid)) == 1
                        and _ledger_order_older([raw_fc, rev], held_order)
                    ):
                        refused_reads.add(id(ev))
            basis_name = "runtime_state_snapshot"
        elif ev_type == "heartbeat":
            raw_meta_lfc = meta.get("ledger_fill_count")
            if isinstance(raw_meta_lfc, int) and not isinstance(raw_meta_lfc, bool) and raw_meta_lfc >= 0:
                b_lfc[bid] = max(b_lfc.get(bid, -1), raw_meta_lfc)
            raw_acc = meta.get("account_facts")
            if isinstance(raw_acc, Mapping):
                if raw_acc.get("unavailable_reason"):
                    b_flat[bid] = False
                elif isinstance(raw_acc.get("positions"), list):
                    b_flat[bid] = not any(
                        (_finite(p.get("quantity")) or 0.0) != 0.0
                        for p in raw_acc["positions"]
                        if isinstance(p, Mapping)
                    )
                init_cash = _finite(raw_acc.get("initial_cash"))
                cash = _finite(raw_acc.get("cash"))
                raw_fc = raw_acc.get("fill_count")
                if _unbounded_counters(raw_acc):
                    raw_fc = None
                    b_unbounded[bid] = True
                    first_unbounded_day.setdefault(bid, obs_iso)
                    pair = _account_pair(raw_acc)
                    if pair is not None:
                        unbounded_pairs.setdefault(bid, set()).add(pair)
                if isinstance(raw_fc, int) and not isinstance(raw_fc, bool) and raw_fc >= 0:
                    b_lfc[bid] = max(b_lfc.get(bid, -1), raw_fc)
                    if raw_fc == 0:
                        b_saw_fc_zero[bid] = True
                    else:
                        b_saw_fc_pos[bid] = True
                if (
                    init_cash is not None and init_cash > 0
                    and cash is not None and not _cash_is_not_equity(raw_acc)
                    and isinstance(raw_fc, int) and not isinstance(raw_fc, bool) and raw_fc >= 0
                ):
                    b_has_idle_val[bid] = True
                    raw_rev = raw_acc.get("ledger_revision")
                    inc_rev = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None
                    prev_obs = b_account_obs.get(bid)
                    prev_order = [(b_account.get(bid) or {}).get("fill_count"), b_account_rev.get(bid)]
                    below_floor = _below_revision_floor(b_revision_floor.get(bid), raw_fc, inc_rev, created_at)
                    b_revision_floor[bid] = _raised_revision_floor(
                        b_revision_floor.get(bid), raw_fc, inc_rev, created_at
                    )
                    new_acc, new_obs, new_rev, accepted = _merge_account_facts_state(
                        b_account.get(bid),
                        b_account_obs.get(bid),
                        b_account_rev.get(bid),
                        init_cash=init_cash,
                        cash=cash,
                        fc=raw_fc,
                        event_day_iso=obs_iso,
                        event_created_at=created_at,
                        incoming_rev=inc_rev,
                        below_floor=below_floor,
                    )
                    b_account[bid] = new_acc
                    if new_obs is not None:
                        b_account_obs[bid] = new_obs
                    b_account_rev[bid] = new_rev  # an adopted read without a revision never borrows one
                    binding_account_by_day.setdefault(bid, {})[obs_iso] = dict(new_acc)
                    account_reads.setdefault((bid, obs_iso), []).append((init_cash, cash))
                    account_read_ids.setdefault((bid, obs_iso), set()).add(id(ev))
                    # A read behind the ledger's order was still written by the legacy writer, but it
                    # neither closes a day nor dates its reading.
                    adopted = accepted and new_obs == _bounded_ladder_text(created_at, _MAX_POLICY_OBSERVED_AT_BYTES)
                    if adopted:
                        b_unbounded[bid] = False
                    elif below_floor or (
                        _ts_compare(created_at, prev_obs) == 1 and _ledger_order_older([raw_fc, inc_rev], prev_order)
                    ):
                        refused_reads.add(id(ev))
                    if closes_own_day:
                        (close_reads if adopted else stale_closes).setdefault((bid, obs_iso), set()).add(
                            (init_cash, cash)
                        )
                    prior_at = account_obs_by_day.get((bid, obs_iso))
                    if adopted and (prior_at is None or _ts_compare(created_at, prior_at) == 1):
                        account_obs_by_day[(bid, obs_iso)] = created_at
                    if adopted:
                        account_order_by_day[(bid, obs_iso)] = [raw_fc, inc_rev]
                elif _cash_is_not_equity(raw_acc) and _ledger_count(raw_fc) is not None:
                    # It measures no day, but the ledger's order still accepts or refuses it.
                    account_read_ids.setdefault((bid, obs_iso), set()).add(id(ev))
                    held_order = [(b_account.get(bid) or {}).get("fill_count"), b_account_rev.get(bid)]
                    rev = _ledger_count(raw_acc.get("ledger_revision"))
                    if _below_revision_floor(b_revision_floor.get(bid), raw_fc, rev, created_at) or (
                        _ts_compare(created_at, b_account_obs.get(bid)) == 1
                        and _ledger_order_older([raw_fc, rev], held_order)
                    ):
                        refused_reads.add(id(ev))
            basis_name = "last_valuation_event"
        else:
            continue

        unbounded_by_day.setdefault(bid, {})[obs_iso] = b_unbounded.get(bid, False)
        st = day_state.setdefault(
            (bid, obs_iso),
            {
                "saw_event": False,
                "resolved": None,
                "resolved_at": None,
                "unavail": None,
                "unavail_basis": None,
            },
        )
        st["saw_event"] = True

        raw_pol = meta.get("risk_policy_facts")
        has_pol = isinstance(raw_pol, Mapping) and (
            bool(raw_pol.get("risk_policy_digest")) or bool(raw_pol.get("unavailable_reason"))
        )
        if has_pol:
            b_lat = binding_latest_policy.setdefault(
                bid,
                {"resolved": None, "basis": None, "obs_iso": None, "obs_at": None, "unavail": None},
            )
            if raw_pol.get("unavailable_reason") and not raw_pol.get("risk_policy_digest"):
                u_obj = {"reason": raw_pol["unavailable_reason"], "observed_at": created_at}
                prev_u = st["unavail"]
                if prev_u is None or _ts_compare(created_at, prev_u.get("observed_at")) != -1:
                    st["unavail"], st["unavail_basis"] = u_obj, basis_name
                if b_lat["unavail"] is None or _ts_compare(created_at, b_lat["unavail"].get("observed_at")) != -1:
                    b_lat["unavail"], b_lat["unavail_basis"] = u_obj, basis_name
            else:
                clean_pol = {**{k: raw_pol[k] for k in _POLICY_FACT_KEYS if k in raw_pol}, "_basis": basis_name}
                if st["resolved"] is None or _ts_compare(created_at, st["resolved_at"]) != -1:
                    st["resolved"] = clean_pol
                    st["resolved_at"] = created_at
                    if st["unavail"] is not None and _ts_compare(st["unavail"].get("observed_at"), created_at) != 1:
                        st["unavail"] = None
                binding_resolved_days.setdefault(bid, {})[obs_iso] = (
                    clean_pol,
                    _bounded_ladder_text(st["resolved_at"], _MAX_POLICY_OBSERVED_AT_BYTES),
                )
                if b_lat["resolved"] is None or _ts_compare(created_at, b_lat["obs_at"]) != -1:
                    b_lat["resolved"] = clean_pol
                    b_lat["basis"] = basis_name
                    b_lat["obs_iso"] = obs_iso
                    b_lat["obs_at"] = created_at.strip() if isinstance(created_at, str) and created_at.strip() else None
                    if b_lat["unavail"] is not None and _ts_compare(b_lat["unavail"].get("observed_at"), created_at) != 1:
                        b_lat["unavail"] = None

        if ev_type == "pnl_snapshot":
            base, _ = build_base(
                valuation=obs,
                metadata=meta,
                pool_id=pool_str,
                binding=ev.get("persona_capital_binding_id") or current.get("persona_capital_binding_id"),
                event_created_at=created_at,
            )
            if base is not None:
                base["_runtime_binding_id"] = bounded_bid
                pol_obs = _bounded_ladder_text(created_at, _MAX_POLICY_OBSERVED_AT_BYTES)
                if has_pol and pol_obs is not None:
                    base["_policy_observed_at"] = pol_obs
                sim_rows, _ = upsert(
                    sim_rows,
                    base,
                    rank=2,
                    observed_at=created_at,
                    retired_bindings=sim_retired_bids,
                )

        after_close_day = _taipei_day_after_close(created_at)
        if after_close_day is not None and is_trading_day(after_close_day, sim_holidays):
            has_rank2 = any(
                r.get("as_of") == after_close_day.isoformat()
                and r.get("pool_id") == pool_str
                and int(r.get("_rank", 0)) >= 2
                for r in sim_rows
            )
            if (
                (not has_rank2 or ev_type in ("runtime_state_snapshot", "heartbeat"))
                and b_flat.get(bid, False)
                and b_has_idle_val.get(bid, False)
            ):
                idle_pol, idle_pol_obs = _effective_policy_for_day(bid, obs_iso)
                idle_unavail_at: Any = None
                if st["unavail"] is not None:
                    idle_unavail_at = st["unavail"].get("observed_at")
                elif idle_pol is None:
                    b_lat = binding_latest_policy.get(bid)
                    if b_lat and b_lat["resolved"] is None and b_lat["unavail"] is not None:
                        idle_pol = {"unavailable_reason": b_lat["unavail"]["reason"]}
                        idle_unavail_at = b_lat["unavail"].get("observed_at")
                        idle_pol_obs = _bounded_ladder_text(idle_unavail_at, _MAX_POLICY_OBSERVED_AT_BYTES)
                idle_meta = {"risk_policy_facts": idle_pol} if idle_pol is not None else {}
                sim_acc = b_account.get(bid)
                sim_val = b_known_val.get(bid)
                sim_eff_lfc = b_lfc.get(bid)
                sim_never_filled = (
                    sim_eff_lfc == 0 or (sim_eff_lfc is None and sim_val is not None)
                )
                sim_idle_val: Optional[dict[str, Any]] = None
                sim_meas_obs: Any = None
                if sim_never_filled:
                    init_cash = _finite((sim_acc or {}).get("initial_cash"))
                    if init_cash is None or init_cash <= 0:
                        init_cash = _finite((sim_val or {}).get("initial_cash"))
                    if init_cash is not None and init_cash > 0:
                        sim_idle_val = {
                            **(sim_val or {}),
                            "initial_cash": init_cash,
                            "cash": init_cash,
                            "equity": init_cash,
                        }
                        sim_meas_obs = created_at
                else:
                    val_as_of = _parse(sim_val.get("as_of")) if sim_val else None
                    val_day = val_as_of.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date() if val_as_of else None
                    usable_val = sim_val if (sim_val is not None and (val_day is None or val_day <= after_close_day)) else None
                    acc_day = (
                        date.fromisoformat(sim_acc["as_of"])
                        if (sim_acc and isinstance(sim_acc.get("as_of"), str) and sim_acc["as_of"])
                        else None
                    )
                    usable_acc = sim_acc if (sim_acc is not None and (acc_day is None or acc_day <= after_close_day)) else None
                    if usable_val is not None or usable_acc is not None:
                        cand: dict[str, Any] = dict(usable_val or {})
                        if usable_acc is not None:
                            val_fc = usable_val.get("fill_count") if isinstance(usable_val, Mapping) else None
                            if usable_val is None or not isinstance(val_fc, int) or usable_acc["fill_count"] >= val_fc:
                                cand.pop("as_of", None)
                                cand["initial_cash"] = usable_acc["initial_cash"]
                                cand["cash"] = usable_acc["cash"]
                                cand["equity"] = usable_acc["cash"]
                                sim_meas_obs = b_account_obs.get(bid) or created_at
                            elif usable_val is not None:
                                sim_meas_obs = usable_val.get("as_of") or created_at
                        elif usable_val is not None:
                            sim_meas_obs = usable_val.get("as_of") or created_at
                        cand_eq = _finite(cand.get("equity"))
                        if cand_eq is not None and cand_eq > 0:
                            sim_idle_val = cand
                if sim_idle_val is not None:
                    day_cal_basis = (
                        "governed_calendar_evidence"
                        if sim_holidays and (first_holiday_day is None or after_close_day.isoformat() >= first_holiday_day)
                        else "weekday_default_no_evidence"
                    )
                    idle_base, _ = build_idle_base(
                        day=after_close_day,
                        valuation=sim_idle_val,
                        metadata=idle_meta,
                        pool_id=pool_str,
                        binding=ev.get("persona_capital_binding_id") or current.get("persona_capital_binding_id"),
                        holidays=sim_holidays,
                        never_filled=sim_never_filled,
                        calendar_basis=day_cal_basis,
                    )
                    if idle_base is not None:
                        idle_base["_runtime_binding_id"] = bounded_bid
                        idle_base["_sim_measured"] = True
                        sim_mobs_str = _bounded_ladder_text(sim_meas_obs, _MAX_POLICY_OBSERVED_AT_BYTES)
                        if sim_mobs_str is not None:
                            idle_base["_measurement_observed_at"] = sim_mobs_str
                        if idle_pol_obs is not None:
                            idle_base["_policy_observed_at"] = idle_pol_obs
                        sim_rows, _ = upsert(
                            sim_rows,
                            idle_base,
                            rank=1,
                            observed_at=idle_unavail_at or created_at,
                            retired_bindings=sim_retired_bids,
                        )

    # Reconcile later same-day policy changes (e.g. non-flat snapshot or failed read) onto
    # rank=1 simulated rows and borrowed-policy rank=2 rows even when no second flat/idle
    # row was produced. Independent rank=2 valuation policies only reconcile sidecars.
    for sr in sim_rows:
        sr_rank = int(sr.get("_rank", 0))
        sr_bid = str(sr.get("_runtime_binding_id") or "").strip()
        sr_day = _iso_day_str(sr.get("as_of"))
        if not sr_bid or sr_day is None:
            continue
        if sr_rank == 1:
            eff_pol, eff_pobs = _effective_policy_for_day(sr_bid, sr_day)
            if eff_pol is not None:
                _apply_policy_to_row(sr, eff_pol)
                if eff_pobs is not None:
                    sr["_policy_observed_at"] = eff_pobs
                elif _policy_unavailable(sr):
                    sr.pop("_policy_observed_at", None)
        elif sr_rank == 2:
            st = day_state.get((sr_bid, sr_day))
            if not _row_has_own_valuation_policy(sr):
                if st is not None and st["resolved"] is not None:
                    eff_pol = dict(st["resolved"])
                    res_at = st["resolved_at"]
                    cand_u: Optional[dict[str, Any]] = None
                    fail_cands: list[Any] = [
                        st["unavail"],
                        sr.get("policy_unavailable") if isinstance(sr.get("policy_unavailable"), Mapping) else None,
                    ]
                    if _policy_unavailable(sr):
                        fail_cands.append({
                            "reason": sr["policy_ref"]["unavailable_reason"],
                            "observed_at": sr.get("_observed_at") or sr.get("_policy_observed_at") or sr.get("valuation_as_of"),
                        })
                    for fc in fail_cands:
                        if not isinstance(fc, Mapping) or not fc.get("reason"):
                            continue
                        f_obs = fc.get("observed_at")
                        if res_at is not None and f_obs is not None and _ts_compare(f_obs, res_at) != 1:
                            continue
                        cand_u = _newer_unavailable(cand_u, fc)
                    if cand_u is not None:
                        eff_pol["_unavailable"] = cand_u
                    _apply_policy_to_row(sr, eff_pol)
                    bounded_pobs = _bounded_ladder_text(res_at, _MAX_POLICY_OBSERVED_AT_BYTES)
                    if bounded_pobs is not None:
                        sr["_policy_observed_at"] = bounded_pobs
                    sr.pop("_observed_at", None)
            else:
                kept_u = sr.get("policy_unavailable") if isinstance(sr.get("policy_unavailable"), Mapping) else None
                day_u = st["unavail"] if st is not None and isinstance(st.get("unavail"), Mapping) else None
                sr_pobs = sr.get("_policy_observed_at")
                st_res_at = st["resolved_at"] if st is not None and st["resolved"] is not None else None
                eff_pobs = sr_pobs
                if st_res_at is not None and (eff_pobs is None or _ts_compare(st_res_at, eff_pobs) == 1):
                    eff_pobs = st_res_at
                cand_u = _newer_unavailable(kept_u, day_u)
                if (
                    isinstance(cand_u, Mapping)
                    and eff_pobs is not None
                    and cand_u.get("observed_at") is not None
                    and _ts_compare(cand_u.get("observed_at"), eff_pobs) != 1
                ):
                    cand_u = None
                if cand_u is not None:
                    sr["policy_unavailable"] = dict(cand_u)
                else:
                    sr.pop("policy_unavailable", None)

    effective_order = [b.strip() for b in binding_order if isinstance(b, str) and b.strip()]
    for b in binding_order_seen:
        if b not in effective_order:
            effective_order.append(b)
    effective_order_set = set(effective_order)

    b_never_filled = {
        b: (b_saw_fc_zero.get(b, False) and not b_saw_fc_pos.get(b, False) and b_flat.get(b, False))
        for b in effective_order_set
    }

    def _binding_provably_inactive_on_day(b_id: str, day_iso: str, day_end_dt: datetime) -> bool:
        eff_dt_b = parsed_eff_ats.get(b_id)
        eff_day_b = binding_effective_day.get(b_id)
        if eff_dt_b is not None and eff_dt_b >= day_end_dt:
            return True
        if eff_day_b is not None and eff_day_b > day_iso:
            return True
        if (
            b_id == cur_binding
            and cur_first_at is not None
            and cur_first_at >= day_end_dt
            and not b_never_filled.get(b_id, False)
        ):
            return True
        return False

    def _prove_row_binding(row: Mapping[str, Any], day_iso: str) -> Optional[str]:
        explicit = str(row.get("_runtime_binding_id") or "").strip()
        if explicit:
            return explicit if explicit in effective_order_set else None
        if len(effective_order) == 1:
            return effective_order[0]
        if not effective_order:
            return None
        d_obj = date.fromisoformat(day_iso)
        tz = ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])
        close_dt = _market_close(d_obj, _DEFAULT_MARKET)
        day_end_dt = datetime(d_obj.year, d_obj.month, d_obj.day, tzinfo=tz) + timedelta(days=1)
        candidates: list[str] = []
        for idx, b_i in enumerate(effective_order):
            if _binding_provably_inactive_on_day(b_i, day_iso, day_end_dt):
                continue
            last_i = binding_last_day.get(b_i)
            already_retired = False
            if last_i is not None and last_i < day_iso:
                for b_j in effective_order[idx + 1:]:
                    first_j = binding_first_dt.get(b_j)
                    eff_dt_j = parsed_eff_ats.get(b_j)
                    if first_j is not None and close_dt is not None and first_j < close_dt:
                        already_retired = True
                        break
                    if (
                        eff_dt_j is not None
                        and close_dt is not None
                        and eff_dt_j < close_dt
                        and day_state.get((b_j, day_iso)) is None
                        and b_never_filled.get(b_j, False)
                    ):
                        already_retired = True
                        break
            if already_retired:
                continue
            candidates.append(b_i)
        return candidates[0] if len(candidates) == 1 else None

    sim_by_day = {r["as_of"]: r for r in sim_rows if r.get("pool_id") == pool_str}
    raw_rows = current.get(ROWS_KEY)
    row_proven_bindings: dict[str, str] = {}
    if isinstance(raw_rows, list) and raw_rows:
        tz = ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])
        for row in raw_rows:
            if not isinstance(row, Mapping) or str(row.get("pool_id") or "").strip() != pool_str:
                continue
            day_iso = _iso_day_str(row.get("as_of"))
            if day_iso is None:
                continue
            row_rank = int(row.get("_rank", 1))
            sim_row = sim_by_day.get(day_iso)
            explicit = str(row.get("_runtime_binding_id") or "").strip()
            sim_bid = str(sim_row.get("_runtime_binding_id") or "").strip() if sim_row is not None else ""
            d_obj = date.fromisoformat(day_iso)
            day_end_dt = datetime(d_obj.year, d_obj.month, d_obj.day, tzinfo=tz) + timedelta(days=1)
            if row_rank == 2:
                if sim_row is not None and int(sim_row.get("_rank", 0)) == 2:
                    if explicit and (explicit not in effective_order_set or (sim_bid and explicit != sim_bid)):
                        return None
                    if not explicit and sim_bid and _bounded_ladder_text(sim_bid, _MAX_LADDER_BINDING_ID_BYTES) is None:
                        return None
                    if (
                        row.get("valuation_as_of")
                        and sim_row.get("valuation_as_of")
                        and _ts_compare(row.get("valuation_as_of"), sim_row.get("valuation_as_of")) == 1
                    ):
                        return None
                    if sim_bid:
                        row_proven_bindings[day_iso] = sim_bid
                    continue
                if sim_row is not None and int(sim_row.get("_rank", 0)) == 1:
                    proven = _prove_row_binding(row, day_iso)
                    if proven is None or (sim_bid and proven != sim_bid):
                        return None
                    if not explicit and _bounded_ladder_text(proven, _MAX_LADDER_BINDING_ID_BYTES) is None:
                        return None
                    row_proven_bindings[day_iso] = proven
                elif sim_row is None:
                    proven = _prove_row_binding(row, day_iso)
                    if proven is None:
                        return None
                    if not explicit and _bounded_ladder_text(proven, _MAX_LADDER_BINDING_ID_BYTES) is None:
                        return None
                    row_proven_bindings[day_iso] = proven
                continue
            if row_rank != 1:
                continue
            if sim_row is not None and int(sim_row.get("_rank", 0)) == 1:
                if explicit:
                    if explicit not in effective_order_set or (sim_bid and explicit != sim_bid):
                        return None
                elif len(effective_order) > 1:
                    if sim_bid not in effective_order:
                        return None
                    for b_j in effective_order[effective_order.index(sim_bid) + 1:]:
                        if not _binding_provably_inactive_on_day(b_j, day_iso, day_end_dt):
                            return None
                if not explicit and sim_bid and _bounded_ladder_text(sim_bid, _MAX_LADDER_BINDING_ID_BYTES) is None:
                    return None
                if sim_bid:
                    row_proven_bindings[day_iso] = sim_bid
                continue
            proven = _prove_row_binding(row, day_iso)
            if proven is None:
                return None
            if not explicit and _bounded_ladder_text(proven, _MAX_LADDER_BINDING_ID_BYTES) is None:
                return None
            row_proven_bindings[day_iso] = proven

    # A day whose reads the ledger all refused is no new source: it carries the adopted reading before it.
    carried_days: set[tuple[str, str]] = set()
    for bid, acc_days in binding_account_by_day.items():
        held: Optional[tuple[str, str]] = None
        for day_iso in sorted(acc_days):
            key = (bid, day_iso)
            if key in account_order_by_day:
                held = key
            elif held is not None:
                account_order_by_day[key] = account_order_by_day[held]
                account_obs_by_day[key] = account_obs_by_day[held]
                carried_days.add(key)

    return {
        "holidays": existing_holidays | sim_holidays,
        "first_holiday_day": first_holiday_day,
        "sim_by_day": sim_by_day,
        "day_state": day_state,
        "binding_resolved_days": binding_resolved_days,
        "binding_latest_policy": binding_latest_policy,
        "row_proven_bindings": row_proven_bindings,
        "cur_binding": cur_binding,
        "b_account": b_account,
        "b_account_obs": b_account_obs,
        "binding_account_by_day": binding_account_by_day,
        "account_reads": account_reads,
        "account_obs_by_day": account_obs_by_day,
        "close_reads": close_reads,
        "stale_closes": stale_closes,
        "account_order_by_day": account_order_by_day,
        "carried_days": carried_days,
        "b_account_rev": b_account_rev,
        "b_revision_floor": b_revision_floor,
        "refused_only_days": {
            key for key, ids in account_read_ids.items() if ids and ids <= refused_reads
        },
        "unbounded_by_day": unbounded_by_day,
        "unbounded_pairs": unbounded_pairs,
        "first_unbounded_day": first_unbounded_day,
        "refused_reads": refused_reads,
        "close_event_days": close_event_days,
        "legacy_revisions": _legacy_row_revisions(sorted_events),
    }


def _reconcile_row_from_sim_row(row: dict[str, Any], sim_row: Mapping[str, Any]) -> bool:
    """Sync winning rank=2 measurement and policy fields from ``sim_row``.

    Strictly for rank=2 valuation rows (rank=1 ``sim_rows`` carry placeholder equity=1.0).
    Never mutates ``revision`` or ``previous_digest``.
    """
    changed = False
    for key in (
        "equity",
        "initial_cash",
        "gross_notional",
        "net_notional",
        "cash",
        "top_name_notional",
        "equity_basis",
        "calendar_basis",
        "valuation_as_of",
        "gross_limit",
        "drawdown_limit",
        "drawdown_warn_limit",
    ):
        val = sim_row.get(key)
        if row.get(key) != val:
            row[key] = val
            changed = True
    if sim_row.get("persona_capital_binding_id") is not None:
        val = sim_row.get("persona_capital_binding_id")
        if row.get("persona_capital_binding_id") != val:
            row["persona_capital_binding_id"] = val
            changed = True
    new_nulls = dict(sim_row.get("nulls_base") or {})
    if row.get("nulls_base") != new_nulls:
        row["nulls_base"] = new_nulls
        changed = True
    new_ref = dict(sim_row.get("policy_ref") or {})
    if row.get("policy_ref") != new_ref:
        row["policy_ref"] = new_ref
        changed = True
    sim_unavail = sim_row.get("policy_unavailable")
    if isinstance(sim_unavail, Mapping):
        new_unavail = dict(sim_unavail)
        if row.get("policy_unavailable") != new_unavail:
            row["policy_unavailable"] = new_unavail
            changed = True
    elif "policy_unavailable" in row:
        row.pop("policy_unavailable", None)
        changed = True
    sim_bid = _bounded_ladder_text(sim_row.get("_runtime_binding_id"), _MAX_LADDER_BINDING_ID_BYTES)
    if sim_bid is not None and row.get("_runtime_binding_id") != sim_bid:
        row["_runtime_binding_id"] = sim_bid
        changed = True
    sim_pobs = _bounded_ladder_text(sim_row.get("_policy_observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
    if sim_pobs is not None:
        if row.get("_policy_observed_at") != sim_pobs:
            row["_policy_observed_at"] = sim_pobs
            changed = True
    elif _policy_unavailable(sim_row) and "_policy_observed_at" in row:
        row.pop("_policy_observed_at", None)
        changed = True
    if "_observed_at" in sim_row:
        sim_obs_at = sim_row.get("_observed_at")
        if row.get("_observed_at") != sim_obs_at:
            row["_observed_at"] = sim_obs_at
            changed = True
    elif _policy_resolved(sim_row) and "_observed_at" in row:
        row.pop("_observed_at", None)
        changed = True
    return changed


def _ledger_count(value: Any) -> Optional[int]:
    """A ledger fill count or revision short enough to store (a signed 64-bit counter), else None."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_LEDGER_COUNT:
        return value
    return None


def _unbounded_counters(facts: Any) -> bool:
    """True for a read whose ledger counters are too long to store; its amounts cannot be ordered."""
    return isinstance(facts, Mapping) and any(
        isinstance(facts.get(k), int) and abs(facts[k]) > _MAX_LEDGER_COUNT
        for k in ("fill_count", "ledger_revision")
    )


def _cash_is_not_equity(facts: Any) -> bool:
    """True unless the read proves a flat book with positive cash: its cash is not the account's equity."""
    if not isinstance(facts, Mapping):
        return False
    cash, positions = _finite(facts.get("cash")), facts.get("positions")
    if cash is None:
        return False
    return (
        cash <= 0 or bool(facts.get("unavailable_reason")) or not isinstance(positions, list)
        or any(not isinstance(p, Mapping) or _finite(p.get("quantity")) != 0.0 for p in positions)
    )


def _bounded_book(book: Any) -> Optional[Mapping[str, Any]]:
    """The retained ledger book, unless its counters are too long for it to prove any amount."""
    if not isinstance(book, Mapping) or _unbounded_counters(book.get("account_facts")):
        return None
    if _cash_is_not_equity(book.get("account_facts")):
        return None
    revision = book.get("revision")
    return None if isinstance(revision, int) and abs(revision) > _MAX_LEDGER_COUNT else book


def _drop_unbounded_account(current: dict[str, Any]) -> bool:
    """Isolate account state a legacy writer stored with counters no later read could be ordered after."""
    if not _unbounded_counters(current.get(ACCOUNT_KEY)):
        return False
    for key in (ACCOUNT_KEY, ACCOUNT_ORDER_KEY, ACCOUNT_OBSERVED_AT_KEY):
        current.pop(key, None)
    current[ACCOUNT_UNVERIFIED_KEY] = True
    return True


def _unbounded_at(plan: Mapping[str, Any], bid: str, day_iso: str) -> bool:
    """True when the last account read by the end of ``day_iso`` was refused for its counters."""
    days = plan["unbounded_by_day"].get(bid) or {}
    last = max((d for d in days if d <= day_iso), default=None)
    return last is not None and days[last]


def _note_unbounded_read(current: dict[str, Any], created_at: Any) -> None:
    day = _taipei_date(created_at)
    observed = _bounded_ladder_text(created_at, _MAX_POLICY_OBSERVED_AT_BYTES)
    if day is None or observed is None:
        return
    noted = dict(current.get(UNBOUNDED_READS_KEY) or {})
    held = noted.get(day.isoformat())
    if held is None or _ts_compare(observed, held) == 1:
        noted[day.isoformat()] = observed
        current[UNBOUNDED_READS_KEY] = {d: noted[d] for d in sorted(noted)[-_MAX_PRECLOSE_READ_DAYS:]}


def _note_unbounded_events(current: dict[str, Any], events: Sequence[Mapping[str, Any]], binding_id: Any) -> None:
    for ev in events:
        if not isinstance(ev, Mapping) or ev.get("event_type") not in ("runtime_state_snapshot", "heartbeat"):
            continue
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        bid = str(ev.get("binding_id") or meta.get("runtime_binding_id") or "").strip()
        if bid == binding_id and _unbounded_counters(meta.get("account_facts")):
            _note_unbounded_read(current, ev.get("created_at"))


def _unbounded_read_bound(current: Mapping[str, Any], day_iso: str = "9999-12-31") -> Optional[str]:
    """Latest refused read at or before ``day_iso``; only a later reading proves an amount again."""
    bound = None
    for day, observed in (current.get(UNBOUNDED_READS_KEY) or {}).items():
        if day <= day_iso and (bound is None or _ts_compare(observed, bound) == 1):
            bound = observed
    return bound


def _refuse_unbounded_rows(current: Mapping[str, Any], rows: Sequence[dict[str, Any]], pool_str: str) -> bool:
    """Refuse ledger rows measured no later than a refused read; lift it once a later reading replaces them."""
    cur_binding = _current_runtime_binding_id(current)
    changed = False
    for row in rows:
        if (
            str(row.get("pool_id") or "").strip() != pool_str
            or int(row.get("_rank", 0)) != 1
            or row.get("equity_basis") != "flat_cash_ledger"
            or row.get("_runtime_binding_id") not in (None, cur_binding)
        ):
            continue
        bound = _unbounded_read_bound(current, str(row.get("as_of") or ""))
        observed = row.get("_measurement_observed_at")
        held = row.get(_UNBOUNDED_REFUSAL)
        if held and (bound is None or _ts_compare(held, bound) == 1):
            bound = held  # the noted reads are bounded; the row remembers its own
        if bound is None or observed is None:
            continue
        if _ts_compare(observed, bound) != 1:
            if _refuse_row(row, _finite(row.get("equity")) or 0.0) or (held and held != bound):
                row[_UNBOUNDED_REFUSAL] = bound
                changed = True
        elif row.pop(_UNBOUNDED_REFUSAL, None):
            row.pop("measurement_unverified", None)
            row.pop("_peak_equity_candidate", None)
            changed = True
    return changed


def note_unseen_reads(current: dict[str, Any]) -> bool:
    """Before this writer changes a stored summary, keep what an older writer may have read unseen.

    Account-only heartbeats are outside the event inventory and an older writer retains only the last
    heartbeat, none across a rollover. So its heartbeat or retired binding leaves every earlier account
    read unproven: no digest, later heartbeat or inventory shows there was no other. ``UNSEEN_READ_KEY``
    keeps the latest day such a read can belong to; peaks are refused until retention passes it.
    ``HEARTBEAT_SEEN_KEY`` is the last heartbeat this writer folded ("" for none).
    """
    pool_str = str(current.get("capital_pool_id") or "").strip()
    if str(current.get("deployment_stage") or "").lower() != "paper" or not pool_str:
        return False
    seen = current.get(HEARTBEAT_SEEN_KEY)
    beat = _bounded_ladder_text(str(current.get("last_heartbeat_event_id") or ""), _MAX_LADDER_BINDING_ID_BYTES) or ""
    rows = [dict(r) for r in current.get(ROWS_KEY) or [] if isinstance(r, Mapping)]
    pool_rows = [r for r in rows if str(r.get("pool_id") or "").strip() == pool_str]
    gap = bool(current.get("last_heartbeat_at")) and seen != beat
    if seen is None:
        current[HEARTBEAT_SEEN_KEY] = beat
        if named := _summary_named_events(current):  # before this writer's events replace the names
            current[NAMED_EVENTS_KEY] = named
        if bounds := _binding_bounds(current):  # a rollover resets them
            current[NAMED_BOUNDS_KEY] = [*bounds, _bounded_ladder_text(
                current.get("last_event_id"), _MAX_LADDER_BINDING_ID_BYTES), _older_marks(current)]
        if POLICY_KEY in current and not current.get(POLICY_OBSERVED_AT_KEY):
            # The older writer's last arrival, before this one replaces it.
            arrival = _bounded_ladder_text(current.get("last_event_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
            if arrival is not None:
                current[LAST_ARRIVAL_KEY] = arrival
                event_id = _bounded_ladder_text(current.get("last_event_id"), _MAX_LADDER_BINDING_ID_BYTES)
                if event_id is not None:
                    current[LAST_ARRIVAL_ID_KEY] = event_id
                latest = _bounded_ladder_text(_older_writer_latest(current), _MAX_POLICY_OBSERVED_AT_BYTES)
                if _ts_compare(latest, arrival) == 1:
                    current[LAST_SEEN_KEY] = latest
        cur_binding = _current_runtime_binding_id(current)
        gap = gap or any(b != cur_binding for b in _known_summary_bindings(current, pool_str))
    if not gap:
        return seen is None
    current[HEARTBEAT_SEEN_KEY] = beat
    times = [current.get(k) for k in ("last_heartbeat_at", "last_event_at", "_binding_latest_event_at")]
    days = [d.isoformat() for d in map(_taipei_date, times) if d is not None]
    days += [str(r.get("as_of") or "") for r in pool_rows]
    until = max([*days, str(current.get(UNSEEN_READ_KEY) or "")]) or "9999-12-31"
    current[UNSEEN_READ_KEY] = until
    if pool_rows:
        finalize(pool_rows, holidays={date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []},
                 budget_full=_budget_full(), unseen_until=until)
        current[ROWS_KEY] = [r for r in rows if str(r.get("pool_id") or "").strip() != pool_str] + pool_rows
    return True


# Every pool-risk field the writer derives from events; a proven replay replaces them together.
_REPLAY_OWNED_KEYS = (
    HOLIDAYS_KEY, POLICY_KEY, POLICY_RESOLVED_DAY_KEY, POLICY_OBSERVED_AT_KEY, POLICY_HISTORY_KEY,
    POLICY_HISTORY_TRUNCATED_KEY, ACCOUNT_KEY, ACCOUNT_OBSERVED_AT_KEY, ACCOUNT_ORDER_KEY,
    ACCOUNT_REVISION_FLOOR_KEY, ACCOUNT_JOURNAL_KEY, ACCOUNT_UNVERIFIED_KEY, PRECLOSE_READS_KEY,
    PRECLOSE_CONFIRMED_KEY, UNBOUNDED_READS_KEY,
)


def has_unproven_account_reads(summary: Mapping[str, Any]) -> bool:
    """True while something stored is refused for want of an account read, so proof is worth asking for."""
    return bool(summary.get(UNSEEN_READ_KEY) or summary.get(ACCOUNT_UNVERIFIED_KEY)) or any(
        row.get("measurement_unverified") for row in summary.get(ROWS_KEY) or []
    )


def is_unlisted_witness(event: Mapping[str, Any]) -> bool:
    """An event an inventory need not list: not a state snapshot, no policy, no heartbeat account facts.

    The history holds it for when it happened (alive after a close) or the binding it moves.
    """
    kind, meta = event.get("event_type"), event.get("metadata") or {}
    return not (kind in ("runtime_state_snapshot", "pnl_snapshot", "drawdown_snapshot")
                or "risk_policy_facts" in meta or (kind == "heartbeat" and "account_facts" in meta))


def within_coverage(event: Mapping[str, Any], covered_through: Any) -> bool:
    return _ts_compare(event.get("created_at"), covered_through) in (-1, 0)


def _closing_valuations(events: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each day's row facts as formed by the latest valuation that closes it."""
    closes: dict[str, tuple[tuple[datetime, datetime], dict[str, Any]]] = {}
    for ev in events:
        if ev.get("event_type") != "pnl_snapshot":
            continue
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        observed = _pnl_snapshot_observation(ev, meta)
        closing, _ = build_base(valuation=observed, metadata=meta, pool_id="pool", binding=None,
                                event_created_at=ev.get("created_at")) if observed else (None, None)
        if closing is not None:
            key = (_parse(observed.get("as_of")), _parse(ev.get("created_at")))
            if closing["as_of"] not in closes or key >= closes[closing["as_of"]][0]:
                closes[closing["as_of"]] = (key, closing)
    return {day: closing for day, (_, closing) in closes.items()}


# What a closing valuation says about its day, besides the policy.
_CLOSING_FACT_KEYS = ("equity", "initial_cash", "cash", "gross_notional", "net_notional", "top_name_notional")


def _row_claim(row: Mapping[str, Any]) -> Mapping[str, Any]:
    kept = row.get(_PRE_QUARANTINE_KEY)
    return kept if isinstance(kept, Mapping) else row


def _policy_claim(row: Mapping[str, Any]) -> Optional[tuple[Any, ...]]:
    ref = row.get("policy_ref") if isinstance(row.get("policy_ref"), Mapping) else {}
    if not ref.get("risk_policy_id"):
        return None
    return (ref.get("risk_policy_id"), ref.get("risk_policy_version"), ref.get("risk_policy_digest"),
            _finite(row.get("drawdown_limit")), _finite(row.get("drawdown_warn_limit")))


def _flat_row_digests(
    row: Mapping[str, Any], pair: tuple[float, float], fields: Any
) -> set[str]:
    """Digests the older writer could give this flat row had it held ``pair`` and ``fields``."""
    stated = isinstance(fields, tuple)
    limits = [fields[i] if stated else None for i in (4, 5, 6)]
    base = {
        **row, "initial_cash": pair[0], "cash": pair[1], "equity": pair[1],
        "policy_ref": dict(zip(("risk_policy_id", "risk_policy_version", "risk_policy_digest", "basis"), fields))
        if stated else {"unavailable_reason": fields or "risk_policy_facts_missing"},
        "gross_limit": limits[0], "drawdown_limit": limits[1], "drawdown_warn_limit": limits[2],
        "nulls_base": {
            **({"gross_limit": "policy_gross_limit_missing"} if limits[0] is None else {}),
            **({"drawdown_limit": "policy_drawdown_risk_off_missing"} if limits[1] is None else {}),
        },
    }
    return {
        _digest({**base, "equity_basis": equity, "calendar_basis": calendar})
        for equity in ("flat_cash_ledger", "flat_never_filled_initial_cash")
        for calendar in ("weekday_default_no_evidence", "governed_calendar_evidence")
    }


def _replaced_row_digests(row: Mapping[str, Any], replaced: Optional[tuple[Any, ...]]) -> set[Optional[str]]:
    """The ``previous_digest`` the older writer could have kept on ``row`` after replacing ``replaced``."""
    if replaced is None:
        return {None}
    owner = {key: row.get(key) for key in ("pool_id", "persona_capital_binding_id")}
    if replaced[0] == "valued":
        return {_digest({**json.loads(replaced[1]), **owner})}
    flat = _base_row(date.fromisoformat(str(row.get("as_of"))), {"mark_refs": []}, {"position_facts": []},
                     owner["pool_id"], owner["persona_capital_binding_id"], "", "")
    return _flat_row_digests(flat, *replaced)


def _flat_row_writers(
    events: Sequence[Mapping[str, Any]]
) -> Callable[[str], dict[tuple[frozenset, frozenset], int]]:
    """Per day, what each closing event can have written on a flat row: ``{(policies, amounts): events}``.

    A read the event states is the one it writes. Only what it leaves unsaid is whatever its binding held,
    which late delivery can bring from any listed day; a higher fill count also keeps a held amount.
    A binding that read on a day without listing its close may have written it by a close witness, which
    states nothing and is not in the inventory: that holds only what was read by then.
    """
    bindings: dict[str, list[tuple[Any, ...]]] = {}
    for ev in events:
        steps = _legacy_steps(ev)
        if steps:
            # Every listed amount, over-limit reads included: the older writer had no bound on them.
            acc = (ev.get("metadata") or {}).get("account_facts")
            fills = acc.get("fill_count") if isinstance(acc, Mapping) else None
            fills = fills if isinstance(fills, int) else None  # unbounded too: that writer compared it
            bid = str(ev.get("binding_id") or ev.get("runtime_binding_id") or "").strip()
            bindings.setdefault(bid, []).append((steps[0], _account_pair(acc), fills))

    def held_values(held: Sequence[tuple[Any, ...]]) -> tuple[frozenset, frozenset]:
        return (frozenset(value for step, _, _ in held for value in step[2:4] if value is not None) | {None},
                frozenset(pair for _, pair, _ in held if pair is not None))

    listed: dict[date, dict[tuple[str, tuple[frozenset, frozenset]], int]] = {}
    for bid, held in bindings.items():
        policies, amounts = held_values(held)
        failures: dict[date, set[str]] = {}
        for step, _, _ in held:
            if step[3] is not None:
                failures.setdefault(step[0], set()).add(step[3])
        for step, _, _ in held:
            day, closes, policy, _, account = step[:5]
            if not closes:
                continue
            fields = policies if policy is None else frozenset({policy, *failures.get(day, ())})
            pairs = amounts if account is None else frozenset(
                {account[0], *(pair for _, pair, fills in held
                               if pair is not None and fills is not None and fills > account[1])})
            choices = listed.setdefault(day, {})
            choices[(bid, (fields, pairs))] = choices.get((bid, (fields, pairs)), 0) + 1

    def writers(day_iso: str) -> dict[tuple[frozenset, frozenset], int]:
        day = date.fromisoformat(day_iso)
        closed = listed.get(day, {})
        choices: dict[tuple[frozenset, frozenset], int] = {}
        for (_, choice), count in closed.items():
            choices[choice] = choices.get(choice, 0) + count
        reading = {bid for bid, held in bindings.items() if any(step[0] == day for step, _, _ in held)}
        for bid in (reading or set(bindings)) - {bid for bid, _ in closed}:
            choice = held_values([item for item in bindings[bid] if item[0][0] <= day])
            choices[choice] = choices.get(choice, 0) + 1
        return choices

    return writers


def _older_writer_rows(events: Sequence[Mapping[str, Any]]) -> Callable[..., tuple[bool, bool]]:
    """Ask whether the older writer could have left a row, given these events in any arrival order.

    The returned function gives ``(exact, unexplained)`` for an older writer's row: ``exact`` when one order
    ends on its amounts, policy (a missing limit included), revision and both its digests; ``unexplained``
    when no order searched does, except a flat row of a fully searched day that was written once or holds
    amounts the day never leaves, and whose content and replaced row the listed values can both spell.
    """
    end_states = _legacy_row_revisions(events)[2]
    writers = _flat_row_writers(events)

    def spelled(row: Mapping[str, Any], pair: tuple[float, float], written: Any, replaced: Any) -> bool:
        """Whether writes the day's own events can make spell a flat row and, by another of them, the one
        it replaced.

        Deliveries across days are not all searched, but only a closing event of the day writes its row,
        with values its own binding can hold at that moment.
        """
        choices = writers(str(row.get("as_of") or ""))
        current = [c for c in choices if pair in c[1]
                   and any(written in _flat_row_digests(row, pair, fields) for fields in c[0])]
        if replaced is None or not current:
            return bool(current)
        earlier = [c for c in choices if any(
            replaced in _flat_row_digests(row, other, fields) for other in c[1] for fields in c[0])]
        return any(w != e or choices[w] > 1 for w in current for e in earlier)

    def reached(day: str, rank: int) -> tuple[set[tuple[Any, ...]], bool]:
        states, complete = end_states(day)
        ends = set()
        for state, revision, replaced in states:
            row = state[6]
            if row is None or (row[0] == "valued") != (rank == 2):
                continue
            if rank == 2:
                valued = json.loads(row[1])
                ends.add((tuple(valued.get(k) for k in _CLOSING_FACT_KEYS), _policy_claim(valued), revision,
                          row[1], replaced))
            else:
                pair, fields = row
                policy = (*fields[:3], fields[5], fields[6]) if isinstance(fields, tuple) else None
                ends.add((pair, policy, revision, fields, replaced))
        return ends, complete

    memo: dict[tuple[str, int], tuple[set[tuple[Any, ...]], bool]] = {}

    def verdict(row: Mapping[str, Any]) -> tuple[bool, bool]:
        rank, day = int(row.get("_rank", 0)), str(row.get("as_of") or "")
        claim = _row_claim(row)
        # Only the older writer's own rows: this writer's carry their binding.
        if "_runtime_binding_id" in row or rank not in (1, 2) or claim.get("oversize"):
            return False, False
        if (rank, day) == (1, "") or (rank == 1 and row.get("equity_basis") != "flat_cash_ledger"):
            return False, False
        facts = _account_pair(row) if rank == 1 else tuple(row.get(k) for k in _CLOSING_FACT_KEYS)
        if (day, rank) not in memo:
            memo[(day, rank)] = reached(day, rank)
        states, complete = memo[(day, rank)]
        revision = _ledger_count(claim.get("revision")) or 1
        # The quarantine rewrite replaces the digests, so the claim kept before it speaks for them.
        written, replaced = (claim[k] if k in claim else row.get(k) for k in ("digest", "previous_digest"))
        if rank == 2:
            # One order has to explain everything stored: these facts, this write and the row it replaced.
            owner = {key: row.get(key) for key in ("pool_id", "persona_capital_binding_id")}
            exact = any(
                state[:3] == (facts, _policy_claim(claim), revision)
                and written == _digest({**json.loads(state[3]), **owner})
                and replaced in _replaced_row_digests(row, state[4])
                for state in states
            )
            return exact, not exact
        # A flat row, the same way: a matching triple alone, searched out or not, is no proof.
        target = (facts, _policy_claim(claim), revision)
        exact = any(
            state[:3] == target
            and written in _flat_row_digests(row, facts, state[3])
            and (
                (replaced is None if state[4] is None else replaced in _flat_row_digests(row, *state[4]))
                # The same row under the other calendar basis is a rewrite the simulation does not count.
                or replaced in _flat_row_digests(row, facts, state[3]) - {written}
            )
            for state in states
        )
        # Other days' deliveries are not all modelled. They decide what a row first holds, not what the day's own
        # writes replaced: a row written once, or with an amount the day never leaves, is for the callers' checks
        # as long as every value in it, and in the row it replaced, is one the list carries.
        return exact, not exact and (
            not complete or (revision > 1 and any(state[0] == facts for state in states))
            or not spelled(row, facts, written, replaced))

    return verdict


def stored_reads_contradicted(stored: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> bool:
    """True when the summary holds an amount that the events' reads cannot have left there."""
    reads: list[tuple[Any, str, Any, tuple[float, float]]] = []
    bound_reads: list[tuple[str, str, list[Any], tuple[float, float], Any, bool]] = []
    writes: dict[str, int] = {}  # day -> listed events that could each have written its row once
    for ev in events:
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        facts = meta.get("account_facts")
        pair, day = _account_pair(facts), _taipei_date(ev.get("created_at"))
        if pair is not None and day is not None:
            reads.append((ev.get("created_at"), day.isoformat(), facts.get("ledger_revision"), pair))
            bound_reads.append((str(ev.get("binding_id") or ""), day.isoformat(),
                                [_ledger_count(facts.get("fill_count")),
                                 _ledger_count(facts.get("ledger_revision"))], pair,
                                ev.get("created_at"), ev.get("event_type") != "heartbeat"))
        written = _taipei_day_after_close(ev.get("created_at"))
        if written is not None:
            writes[written.isoformat()] = writes.get(written.isoformat(), 0) + 1
    closes = _closing_valuations(events)

    def still_held(amounts: tuple[float, float], through: str, binding: str) -> bool:
        """Whether a read of ``amounts`` can still stand at ``through``: a writer keeps it over a
        different amount only when that one is older by ledger order, or by time within the day.
        Only a row-forming read is certain to have replaced what was stored; a heartbeat may not."""
        seen = [read[1:] for read in bound_reads
                if read[1] <= through and (not binding or read[0] == binding)]

        def keeps(day: str, order: list[Any], at: Any, other: tuple[Any, ...]) -> bool:
            later_day, later_order, later_pair, later_at, forming = other
            if later_pair == amounts or later_day < day or _ledger_order_older(later_order, order):
                return True
            if later_day == day:
                return not forming or not (
                    _ledger_order_older(order, later_order)
                    # Without any revision, the same fills are ordered by time.
                    or (order[1] is None and later_order == order and _ts_compare(later_at, at) == 1))
            # Without a revision an equal fill count orders nothing: arrival decided.
            return later_order[1] is None and later_order[0] == order[0]

        return any(
            pair == amounts and all(keeps(day, order, at, other) for other in seen)
            for day, order, pair, at, _ in seen
        )

    pool_str = str(stored.get("capital_pool_id") or "").strip()
    pool_rows = [r for r in stored.get(ROWS_KEY) or [] if str(r.get("pool_id") or "").strip() == pool_str]
    verdict = _older_writer_rows(events)
    end_states = _legacy_row_revisions(events)[2]

    def left_by_any_order(account: Mapping[str, Any], amounts: tuple[float, float]) -> bool:
        """One arrival order of the day ends on both the stored account and that day's row."""
        day = str(account.get("as_of") or "")
        rows = [r for r in pool_rows if str(r.get("as_of") or "") == day]
        if not all(verdict(r)[0] for r in rows):
            return False
        return any(
            state[0] == amounts and all(
                int(r.get("_rank", 0)) == 2 or (_legacy_flat_row(state) and state[6][0] == _account_pair(r)
                                                and revision == (_ledger_count(_row_claim(r).get("revision")) or 1))
                for r in rows
            )
            for state, revision, _ in end_states(day)[0]
        )

    book = stored.get("ledger_book")
    if isinstance(book, Mapping) and _ledger_count(book.get("revision")) is not None:
        pair = _account_pair(book.get("account_facts"))
        if pair is not None and not any(
            revision == book.get("revision") and amounts == pair
            and _ts_compare(at, book.get("event_time")) == 0
            for at, _, revision, amounts in reads
        ):
            return True
    account = stored.get(ACCOUNT_KEY)
    pair = _account_pair(account)
    if pair is not None and not _unbounded_counters(account) and not still_held(
        pair, str(account.get("as_of") or "9999-12-31"), ""
    ) and not left_by_any_order(account, pair):
        return True
    for row in pool_rows:
        if verdict(row)[0]:
            continue
        day_iso, rank = str(row.get("as_of") or ""), int(row.get("_rank", 0))
        pair = _account_pair(row)
        if (
            pair is not None and rank == 1 and row.get("equity_basis") == "flat_cash_ledger"
            and not still_held(pair, day_iso, str(row.get("_runtime_binding_id") or ""))
        ):
            return True
        # An older writer's row counts its writes; more of them than the day's events means one is unlisted.
        kept = row.get(_PRE_QUARANTINE_KEY)
        claim = kept if isinstance(kept, Mapping) else row
        if (
            rank == 1 and row.get("equity_basis") == "flat_cash_ledger" and "_runtime_binding_id" not in row
            # A row refused without keeping its claim was rewritten here, so its count proves nothing.
            and (claim.get("policy_ref") or {}).get("unavailable_reason") != "pre_upgrade_row_policy_unverified"
            and (_ledger_count(claim.get("revision")) or 1) > max(writes.get(day_iso, 0), 1)
        ):
            return True
        closing = closes.get(day_iso) or {}
        if rank == 2 and _finite(row.get("equity")) is not None and any(
            row.get(key) != closing.get(key) for key in _CLOSING_FACT_KEYS
        ):
            return True
    return False


def _stamped_reads_unlisted(
    stored: Mapping[str, Any], events: Sequence[Mapping[str, Any]], fact: Callable[..., tuple[Any, ...]]
) -> bool:
    """True when a row this writer stamped with a read time names a read the events do not list.

    The stamp outlives ``POLICY_KEY``, so an equal read elsewhere must not stand in for it: a limit,
    a removed limit and a failed read each need the listed read of that instant and binding.
    """
    at_instant: dict[datetime, list[tuple[str, Optional[Mapping[str, Any]], bool]]] = {}
    for ev in (_accepted_in_either_order(events) if _rejected_a_read(stored) else events):
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        at = _parse(ev.get("created_at"))
        if at is None:
            continue
        raw = meta.get("risk_policy_facts")
        binding = str(ev.get("binding_id") or meta.get("runtime_binding_id") or "").strip()
        at_instant.setdefault(at, []).append((
            binding, raw if isinstance(raw, Mapping) else None, _writes_policy(ev),
            _read_basis(ev.get("event_type"))))

    def listed(row: Mapping[str, Any], observed_at: Any, matches: Callable[[Any], bool],
               written: bool = False, basis: Any = None) -> bool:
        at = _parse(observed_at)
        if at is None:
            return True
        binding = str(row.get("_runtime_binding_id") or "").strip()
        own_day = _taipei_date(observed_at)
        own_day = own_day is not None and own_day.isoformat() == str(row.get("as_of") or "")
        return any(
            matches(raw) and (writes or not written) and (not basis or basis == read_basis)
            and not (own_day and binding and read_binding and read_binding != binding)
            for read_binding, raw, writes, read_basis in at_instant.get(at, ())
        )

    def failed(reason: str) -> Callable[[Any], bool]:
        # The read's own outcome: a resolved one failed nothing; one without facts found them missing.
        return lambda raw: str(_extract_policy_fields(raw)[0].get("unavailable_reason")) == reason

    def states(held: tuple[Any, ...]) -> Callable[[Any], bool]:
        def matches(raw: Any) -> bool:
            if raw is None:
                return False
            ref, gross, limit, warn, _, _ = _extract_policy_fields(raw)
            return fact(ref, gross, limit, warn) == held
        return matches

    pool_str = str(stored.get("capital_pool_id") or "").strip()
    for row in stored.get(ROWS_KEY) or []:
        if str(row.get("pool_id") or "").strip() != pool_str or "_runtime_binding_id" not in row:
            continue
        ref = row.get("policy_ref") if isinstance(row.get("policy_ref"), Mapping) else {}
        side = row.get("policy_unavailable")
        if isinstance(side, Mapping) and side.get("reason") not in (None, _QUARANTINE_UNAVAILABLE_REASON):
            if not listed(row, side.get("observed_at"), failed(str(side["reason"]))):
                return True
        reason = ref.get("unavailable_reason")
        if ref.get("risk_policy_id"):
            held = fact(ref, row.get("gross_limit"), row.get("drawdown_limit"), row.get("drawdown_warn_limit"))
            if not listed(row, row.get("_policy_observed_at"), states(held), written=True,
                          basis=ref.get("basis")):
                return True
        elif reason not in (None, _QUARANTINE_UNAVAILABLE_REASON):
            if not listed(row, row.get("_observed_at"), failed(str(reason))):
                return True
    return False


def stored_policy_contradicted(
    stored: Mapping[str, Any], events: Sequence[Mapping[str, Any]], *, reads_covered: bool = False,
    order_anchors: Sequence[Mapping[str, Any]] = (),
) -> bool:
    """True when a stored ladder limit is not explained by the events.

    Such an inventory lost the read, however complete it claims to be. A row must state the policy
    in force on its day: its closing valuation's, else the latest read up to that day. An equal
    limit read earlier proves nothing once another read replaced it. The older writer put a later
    policy on a row in two cases, and its write count must agree: it rewrote a never-filled
    account's past rows, at most once per policy change the events hold; and it created a
    late-delivered day that states no policy.
    """
    def fact(ref: Any, gross: Any, limit: Any, warn: Any) -> tuple[Any, ...]:
        ref = ref if isinstance(ref, Mapping) else {}
        return (ref.get("risk_policy_id"), ref.get("risk_policy_version"), ref.get("risk_policy_digest"),
                _finite(gross), _finite(limit), _finite(warn))

    if _named_event_unproven(stored, events, order_anchors):
        return True
    if stored_evidence_unlisted(stored, events, order_anchors) or _stamped_reads_unlisted(stored, events, fact):
        return True
    pool_str = str(stored.get("capital_pool_id") or "").strip()

    def view(listed: Sequence[Mapping[str, Any]], accept: Callable[..., Any]) -> tuple[Any, ...]:
        reads: list[tuple[datetime, str, tuple[Any, ...]]] = []
        stated_days: set[str] = set()
        accepted = accept(listed)
        witnesses = {id(ev) for ev in accepted}
        for ev in listed:
            meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
            at, day = _parse(ev.get("created_at")), _taipei_date(ev.get("created_at"))
            if at is None or day is None or not isinstance(meta.get("risk_policy_facts"), Mapping):
                continue
            stated_days.add(day.isoformat())
            if id(ev) not in witnesses or not _writes_policy(ev):
                continue
            ref, gross, limit, warn, _, _ = _extract_policy_fields(meta["risk_policy_facts"])
            reads.append((at, day.isoformat(), fact(ref, gross, limit, warn)))
        reads.sort(key=lambda read: read[0])
        silent = {day.isoformat() for day in (
            _taipei_date(ev.get("created_at")) for ev in listed) if day is not None}
        silent -= stated_days
        return reads, silent, _closing_valuations(accepted), _older_writer_rows(listed)

    # An older writer's row answers only to what that writer could have read: a list adds reads it never saw.
    rejected = _rejected_a_read(stored)
    everything = view(events, _accepted_in_either_order if rejected else list)
    until = _older_writer_seen(stored)
    older = view(
        [ev for ev in events if until is None or (at := _parse(ev.get("created_at"))) is None or at <= until],
        _accepted_in_ingest_order if rejected else list)
    # An account-only heartbeat outside an inventory without coverage can add revisions of its own.
    unseen_writes = not reads_covered and bool(
        stored.get("last_heartbeat_at") or stored.get("last_heartbeat_event_id"))
    for row in stored.get(ROWS_KEY) or []:
        if str(row.get("pool_id") or "").strip() != pool_str:
            continue
        claim = _row_claim(row)
        if claim.get("oversize"):
            return True  # the claim was too long to keep, so nothing can ever explain it
        reads, silent, closes, verdict = everything if "_runtime_binding_id" in row else older
        exact, unexplained = verdict(row)
        if unexplained and not unseen_writes:
            return True
        # A stated policy without a limit is a claim too: the read that removed the limit must be listed.
        if exact or (_finite(claim.get("drawdown_limit")) is None and _policy_claim(claim) is None):
            continue
        held = fact(claim.get("policy_ref"), claim.get("gross_limit"), claim.get("drawdown_limit"),
                    claim.get("drawdown_warn_limit"))
        day_iso = str(row.get("as_of") or "")
        closing = closes.get(day_iso) if int(row.get("_rank", 0)) == 2 else None
        if closing and closing["policy_ref"].get("risk_policy_id"):
            in_force = [fact(closing["policy_ref"], closing["gross_limit"], closing["drawdown_limit"],
                             closing["drawdown_warn_limit"])]
        else:
            # Any read of the latest day that states one: which of them the writer folded last is not recorded.
            stated = [(day, key) for _, day, key in reads if day <= day_iso and key[0]]
            in_force = [key for day, key in stated if day == stated[-1][0]]
        if held in in_force:
            continue
        days = [day for _, day, key in reads if key == held]
        since = [key for _, day, key in reads if day >= day_iso]
        changes = sum(before != after for before, after in zip(since, since[1:]))
        if row.get("equity_basis") == "flat_never_filled_initial_cash":
            allowed = 1 + changes
        else:
            allowed = 1 if day_iso in silent else 0
        if not any(day > day_iso for day in days) or (_ledger_count(claim.get("revision")) or 1) > allowed:
            return True
    return False


def refuse_contradicted_reads(current: dict[str, Any]) -> None:
    """Refuse every peak up to the latest thing stored, until a replay accounts for it."""
    pool_str = str(current.get("capital_pool_id") or "").strip()
    rows = [dict(r) for r in current.get(ROWS_KEY) or [] if isinstance(r, Mapping)]
    pool_rows = [r for r in rows if str(r.get("pool_id") or "").strip() == pool_str]
    days = [str(r.get("as_of") or "") for r in pool_rows]
    until = max([*days, str(current.get(UNSEEN_READ_KEY) or "")]) or "9999-12-31"
    current[UNSEEN_READ_KEY] = until
    if pool_rows:
        finalize(pool_rows, holidays={date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []},
                 budget_full=_budget_full(), unseen_until=until)
        current[ROWS_KEY] = [r for r in rows if str(r.get("pool_id") or "").strip() != pool_str] + pool_rows


def replay_proves_account_reads(
    stored: Mapping[str, Any], replayed: Mapping[str, Any], covered_through: Any,
    events: Sequence[Mapping[str, Any]] = (),
) -> bool:
    """True when a replay of the proven inventory accounts for everything the stored summary holds.

    The inventory must reach every time the summary has seen and every event replayed, read every
    stored amount, end on the same binding, and lose no retained day or fill. Anything less leaves the older writer's refusals in place.
    """
    if _parse(covered_through) is None or replayed.get("pool_risk_snapshot_error"):
        return False
    if not all(within_coverage(e, covered_through) for e in events) or stored_reads_contradicted(stored, events):
        return False
    book = stored.get("ledger_book")
    seen = [stored.get(k) for k in ("last_heartbeat_at", "last_event_at", "_binding_latest_event_at")]
    seen.append(book.get("event_time") if isinstance(book, Mapping) else None)
    if any(at is not None and _ts_compare(at, covered_through) not in (-1, 0) for at in seen):
        return False
    pool_str = str(stored.get("capital_pool_id") or "").strip()

    def days(summary: Mapping[str, Any]) -> set[str]:
        return {str(r.get("as_of") or "") for r in summary.get(ROWS_KEY) or []
                if str(r.get("pool_id") or "").strip() == pool_str}

    def fills(summary: Mapping[str, Any]) -> int:
        account = summary.get(ACCOUNT_KEY)
        return (_ledger_count(account.get("fill_count")) or 0) if isinstance(account, Mapping) else 0

    return (
        _current_runtime_binding_id(stored) == _current_runtime_binding_id(replayed)
        and days(stored) <= days(replayed)
        and fills(stored) <= fills(replayed)
    )


def adopt_proven_replay(current: dict[str, Any], replayed: Mapping[str, Any]) -> None:
    """Take the pool-risk state of a proven replay, ending the older writer's refusals.

    Stored rows and marks are not judged again: an earlier unproven startup may have rewritten them.
    """
    pool_str = str(current.get("capital_pool_id") or "").strip()
    others = [r for r in current.get(ROWS_KEY) or [] if str(r.get("pool_id") or "").strip() != pool_str]
    current[ROWS_KEY] = others + [
        dict(r) for r in replayed.get(ROWS_KEY) or [] if str(r.get("pool_id") or "").strip() == pool_str
    ]
    for key in _REPLAY_OWNED_KEYS:
        if key in replayed:
            current[key] = replayed[key]
        else:
            current.pop(key, None)
    current.pop(UNSEEN_READ_KEY, None)
    current[HEARTBEAT_SEEN_KEY] = _bounded_ladder_text(
        str(current.get("last_heartbeat_event_id") or ""), _MAX_LADDER_BINDING_ID_BYTES) or ""


def _account_pair(facts: Any) -> Optional[tuple[float, float]]:
    if not isinstance(facts, Mapping):
        return None
    init_cash, cash = _finite(facts.get("initial_cash")), _finite(facts.get("cash"))
    return None if init_cash is None or cash is None else (init_cash, cash)


def _remember_preclose_read(
    current: dict[str, Any], created_at: Any, facts: Any, holidays: set[date]
) -> bool:
    """Keep the newest account read of a day whose close row it did not write (bounded)."""
    pair = _account_pair(facts)
    day = _taipei_date(created_at)
    observed = _bounded_ladder_text(created_at, _MAX_POLICY_OBSERVED_AT_BYTES)
    if _unbounded_counters(facts):
        return False
    fills = facts.get("fill_count") if pair is not None else None
    revision = _ledger_count(facts.get("ledger_revision")) if pair is not None else None
    order = [fills, revision]
    if (
        pair is None or pair[0] <= 0 or day is None or observed is None
        or not isinstance(fills, int) or isinstance(fills, bool) or fills <= 0
        or (_taipei_day_after_close(created_at) == day and is_trading_day(day, holidays))
    ):
        return False
    reads = dict(current.get(PRECLOSE_READS_KEY) or {})
    held = reads.get(day.isoformat())
    confirmed = dict(current.get(PRECLOSE_CONFIRMED_KEY) or {})
    if held is not None and "cash" in held:
        held_order = [held.get("fill_count"), held.get("ledger_revision")]
        if _compare_readings(order, observed, held_order, _preclose_read_at(current, day.isoformat())) != 1:
            return False
        if (held["initial_cash"], held["cash"]) == pair:
            # A newer read of the same value: only its time moves, so an older read cannot pass it.
            confirmed[day.isoformat()] = observed
            entry = {**held, "fill_count": fills, "ledger_revision": revision}
            if revision is None:
                entry.pop("ledger_revision")
            reads[day.isoformat()] = entry
            current[PRECLOSE_READS_KEY] = reads
            current[PRECLOSE_CONFIRMED_KEY] = {d: confirmed[d] for d in sorted(confirmed)[-_MAX_PRECLOSE_READ_DAYS:]}
            return True
    latest = current.get(ACCOUNT_OBSERVED_AT_KEY)
    if _taipei_date(latest) == day and _compare_readings(order, observed, current.get(ACCOUNT_ORDER_KEY), latest) == -1:
        return False
    reads[day.isoformat()] = {
        **(held or {}),
        "initial_cash": pair[0], "cash": pair[1], "fill_count": fills, "observed_at": observed,
    }
    if revision is None:
        reads[day.isoformat()].pop("ledger_revision", None)
    else:
        reads[day.isoformat()]["ledger_revision"] = revision
    current[PRECLOSE_READS_KEY] = {d: reads[d] for d in sorted(reads)[-_MAX_PRECLOSE_READ_DAYS:]}
    if confirmed.pop(day.isoformat(), None) is not None:
        current[PRECLOSE_CONFIRMED_KEY] = confirmed
    return True


def _preclose_read_at(current: Mapping[str, Any], day_iso: str) -> Any:
    """When the held pre-close value of ``day_iso`` was last read."""
    confirmed = (current.get(PRECLOSE_CONFIRMED_KEY) or {}).get(day_iso)
    return confirmed or ((current.get(PRECLOSE_READS_KEY) or {}).get(day_iso) or {}).get("observed_at")


def _note_close_without_account(current: dict[str, Any], day_iso: str, closed_at: Any) -> None:
    """Remember that a day closed, so a read of that day delivered later still writes its row."""
    observed = _bounded_ladder_text(closed_at, _MAX_POLICY_OBSERVED_AT_BYTES)
    reads = dict(current.get(PRECLOSE_READS_KEY) or {})
    if observed is None or "closed_at" in (reads.get(day_iso) or {}):
        return
    reads[day_iso] = {**(reads.get(day_iso) or {}), "closed_at": observed}
    current[PRECLOSE_READS_KEY] = {d: reads[d] for d in sorted(reads)[-_MAX_PRECLOSE_READ_DAYS:]}


def _refuse_row(row: dict[str, Any], other_cash: float) -> bool:
    if row.get("measurement_unverified"):
        row.pop(_PRECLOSE_REFUSAL, None)  # a second reason refuses it: never dropped with the first
        return False
    row["measurement_unverified"] = MEASUREMENT_UNVERIFIED
    row["_peak_equity_candidate"] = max(_finite(row.get("equity")) or other_cash, other_cash)
    return True


def _preclose_cash(current: Mapping[str, Any], binding_id: Any, day_iso: str) -> Optional[float]:
    """The amount the ledger read on ``day_iso`` before its close, judged against every journaled read.

    A read held when it arrived may be behind a read delivered later; the ledger then never showed it,
    and the latest pre-close read it did accept stands in its place.
    """
    read = (current.get(PRECLOSE_READS_KEY) or {}).get(day_iso) or {}
    if "cash" not in read:
        return None
    bid = str(binding_id or _current_runtime_binding_id(current) or "")
    journal = (current.get(ACCOUNT_JOURNAL_KEY) or {}).get(bid) or []
    at = _preclose_read_at(current, day_iso)
    if _parse(at) is None:
        return read["cash"]
    held = [at, read.get("fill_count"), read.get("ledger_revision"), read["initial_cash"], read["cash"]]
    if _ledger_count(held[1]) is None:
        return read["cash"]
    earlier = [r for r in journal if _ts_compare(r[0], at) == -1]
    if _journal_accepted([*earlier, held])[-1] is held:
        return read["cash"]
    for accepted in reversed(_journal_accepted(_reads_through(journal, day_iso))):
        closed = _taipei_day_after_close(accepted[0])
        if (
            _read_day(accepted) == day_iso and accepted[4] is not None
            and (closed is None or closed.isoformat() != day_iso)
        ):
            return accepted[4]
    return None


def _refuse_preclose_closes(
    current: Mapping[str, Any], rows: Sequence[dict[str, Any]], pool_str: str, holidays: set[date]
) -> bool:
    """Refuse a day that was read before its close and by no read after it, and every row carrying it.

    Account-only heartbeats are outside the event inventory, so such a day's close value cannot be
    proven. The verdict depends only on which reads the day had, never on their arrival order: an
    earlier verdict of this function is dropped and judged again.
    """
    pool_rows = sorted(
        (row for row in rows if str(row.get("pool_id") or "").strip() == pool_str),
        key=lambda r: str(r.get("as_of") or ""),
    )
    before = [dict(row) for row in pool_rows]
    lifted: set[str] = set()
    by_day: dict[str, dict[str, Any]] = {}
    for row in pool_rows:
        if int(row.get("_rank", 0)) != 1 or row.get("equity_basis") != "flat_cash_ledger":
            continue
        day_iso = str(row.get("as_of") or "")
        by_day[day_iso] = row
        observed = row.get("_measurement_observed_at")
        source = _taipei_date(observed)
        source_iso = None if source is None else source.isoformat()
        # A row carrying a lifted day copied its refusal, so it is judged again too.
        carried_refusal = source_iso != day_iso and source_iso in lifted and not row.get(_NON_EQUITY_REFUSAL)
        # Only evidence still held can be judged again; a rollover or the bound drops it and the verdict stays.
        judged_again = row.get(_PRECLOSE_REFUSAL) and any(
            "cash" in (current.get(PRECLOSE_READS_KEY) or {}).get(d, {}) for d in (day_iso, source_iso)
        )
        if judged_again or (row.get("measurement_unverified") and carried_refusal):
            row.pop(_PRECLOSE_REFUSAL, None)
            row.pop("measurement_unverified", None)
            row.pop("_peak_equity_candidate", None)
            lifted.add(day_iso)
        read_day = _taipei_day_after_close(observed)
        if read_day is not None and read_day.isoformat() == day_iso:
            continue
        bid = row.get("_runtime_binding_id")
        cash = _preclose_cash(current, bid, day_iso)
        refuse: Optional[float] = None
        if cash is not None:
            refuse = cash
        elif source_iso is not None and source_iso < day_iso:
            source_row = by_day.get(source_iso)
            if source_row is not None:
                if source_row.get("measurement_unverified"):
                    refuse = _finite(source_row.get("_peak_equity_candidate")) or row["equity"]
            elif read_day != source and is_trading_day(source, holidays):
                refuse = _preclose_cash(current, bid, source_iso)
        if refuse is not None and _refuse_row(row, refuse):
            row[_PRECLOSE_REFUSAL] = True
    return before != pool_rows


def _account_from_rows(
    rows: Sequence[Mapping[str, Any]], pool_str: str, day_iso: str, bid: Optional[str], fill_count: int
) -> tuple[Optional[dict[str, Any]], Any]:
    """Account facts of the newest closing row at or before ``day_iso``, with their observation time."""
    prior = [
        r for r in rows
        if r.get("pool_id") == pool_str
        and r.get("as_of", "") <= day_iso
        and int(r.get("_rank", 0)) >= 1
        and (not bid or r.get("_runtime_binding_id") in (None, bid))
        and _account_pair(r) is not None
    ]
    if not prior:
        return None, None
    row = max(prior, key=lambda r: r["as_of"])
    facts = {"initial_cash": row["initial_cash"], "cash": row["cash"], "fill_count": fill_count}
    if row.get("measurement_unverified"):
        facts["measurement_unverified"] = row["measurement_unverified"]
        facts["_peak_equity_candidate"] = row.get("_peak_equity_candidate")
        if row.get(_UNBOUNDED_REFUSAL):
            facts[_UNBOUNDED_REFUSAL] = row[_UNBOUNDED_REFUSAL]
    if row.get("_measurement_order"):
        facts["_order"] = row["_measurement_order"]
    # A row stored before observation times were kept is dated by its own day.
    return facts, row.get("_measurement_observed_at") or f"{row['as_of']}T00:00:00+08:00"


def _judge_stored_measurement(
    row: Mapping[str, Any], day_iso: str, bid: str, ledger_book: Any, plan: Mapping[str, Any],
    doubted_days: set[tuple[str, str]], *, account_probe: bool = False,
) -> Optional[tuple[tuple[float, float], bool, Any, float]]:
    """Judge a legacy flat ledger reading: ``(pair to show, proven, its observation time, peak bound)``.

    Legacy rows carry no observation time and account-only reads are outside the event inventory.
    What the inventory can prove is that one of its own reads was superseded by a later-timed one,
    in either direction. A value it never read, or a day rewritten more often than the day has
    events, is proven only by the timed ledger book; amount direction chooses nothing.
    ``None`` when the inventory holds no read at or before the row.
    """
    stored = _account_pair(row)
    acc_days = plan["binding_account_by_day"].get(bid) or {}
    source = max((d for d in acc_days if d <= day_iso), default=None)
    if stored is None or source is None:
        return None
    latest = _account_pair(acc_days[source])
    latest_at = plan["account_obs_by_day"].get((bid, source))
    first_unbounded = plan["first_unbounded_day"].get(bid)
    if not account_probe and first_unbounded is not None and day_iso >= first_unbounded:
        if _unbounded_at(plan, bid, day_iso):
            doubted_days.add((bid, day_iso))
            return latest, False, latest_at, latest[1]
        # A legacy writer holding an unbounded fill count rejected every later read, so the day's own
        # adopted close replaces the amount that refused source left behind.
        if (
            source == day_iso
            and latest in (plan["close_reads"].get((bid, day_iso)) or ())
            and (stored == latest or stored in (plan["unbounded_pairs"].get(bid) or ()))
        ):
            return latest, True, latest_at, latest[1]
    ledger_book = _bounded_book(ledger_book)
    if ledger_book is not None and ledger_book.get("binding_id") == bid:
        book = _account_pair(ledger_book.get("account_facts"))
        book_at = ledger_book.get("event_time")
        book_day = _taipei_date(book_at)
        if (
            book in (stored, latest)
            and book_day is not None
            and book_day.isoformat() <= day_iso
            and _ts_compare(book_at, latest_at) in (0, 1)
        ):
            return book, True, book_at, book[1]
    reads = plan["account_reads"]
    # A legacy revision beyond what the inventory's events can produce is a write it does not hold.
    # Equal amounts cannot tell that write's reading from an inventoried one, so nothing replaces it.
    in_order, any_order, _ = plan["legacy_revisions"]
    revision = int(row.get("revision") or 1)
    rewrites_explained = revision <= in_order.get(day_iso, 1) or (
        stored == latest and revision <= any_order(day_iso, stored, revision)
    )
    closing = plan["close_reads"].get((bid, day_iso)) or ()
    # The inventory holds every snapshot but no account-only heartbeat. Where one may have been taken, it can
    # have written any amount the day also read, leaving the same legacy row: only a day with one amount stands.
    if not (bid == plan["cur_binding"] and plan["no_heartbeat"]):
        explained = (bid, source) not in doubted_days if account_probe else (
            rewrites_explained and (source == day_iso or (bid, source) not in doubted_days)
            and all(pair == latest for pair in reads.get((bid, source)) or ())
        )
        superseded = False
    elif account_probe:  # ACCOUNT_KEY is not a row: it has no close and no revision
        explained = (bid, source) not in doubted_days
        superseded = any(stored in pairs for (b, d), pairs in reads.items() if b == bid and d <= source)
    elif source == day_iso and stored == latest:  # nothing to replace; only the revision can raise doubt
        explained = rewrites_explained
        superseded = False
    elif source == day_iso:
        # Replacing the stored value needs a read that could have written this row: one after its
        # close, with no more revisions than those reads and policy changes can account for.
        explained = rewrites_explained
        stale = plan["stale_closes"].get((bid, day_iso)) or ()
        superseded = stored in closing or stored in stale
        # With no adopted read of its own, a day's refused read is only what the legacy writer left.
        # A legacy writer may also have kept a refused read of an earlier day since the adopted one.
        if (bid, day_iso) in plan["carried_days"]:
            since = max((d for d in acc_days if d < day_iso and (bid, d) not in plan["carried_days"]), default=day_iso)
            superseded = superseded or any(
                stored in pairs for (b, d), pairs in reads.items() if b == bid and since <= d <= day_iso
            )
    else:  # carried forward: only a read that could have closed the source day can have been kept
        explained = rewrites_explained and (bid, source) not in doubted_days
        superseded = any(stored in (plan[k].get((bid, source)) or ()) for k in ("close_reads", "stale_closes"))
    if explained and (stored == latest or superseded):
        return latest, True, latest_at, latest[1]
    doubted_days.add((bid, day_iso))
    # An earlier day's value on a day that read something else is the legacy backfill shape: show the
    # day's own read. It stays unproven, since an account-only read could have written the same value.
    own = reads.get((bid, source)) or ()
    backfilled = bool(own) and stored not in own and any(
        stored in pairs for (b, d), pairs in reads.items() if b == bid and d < source
    )
    return (latest if backfilled else stored), False, latest_at, max(stored[1], latest[1])


def _unproven_read_bound(current: Mapping[str, Any], read_at: Any) -> Any:
    """Latest time an account read the inventory cannot date may have been taken.

    Only an event after this is provably newer, so a late one never clears the refusal or the peak.
    """
    book = current.get("ledger_book")
    bound = read_at
    for seen in (
        current.get("_binding_latest_event_at"),
        current.get("last_event_at"),
        book.get("event_time") if isinstance(book, Mapping) else None,
    ):
        if _parse(seen) is not None and (bound is None or _ts_compare(seen, bound) == 1):
            bound = seen
    return bound


def _apply_measurement(row: dict[str, Any], judged: tuple[tuple[float, float], bool, Any, float]) -> bool:
    pair, proven, observed_at, high = judged
    updates: dict[str, Any] = {"initial_cash": pair[0], "cash": pair[1], "equity": pair[1]}
    if _account_pair(row) != pair:
        updates["valuation_as_of"] = None
        row.pop("_measurement_order", None)  # the order belonged to the replaced reading
    if not proven:
        updates["measurement_unverified"] = MEASUREMENT_UNVERIFIED
        updates["_peak_equity_candidate"] = high
    obs = _bounded_ladder_text(observed_at, _MAX_POLICY_OBSERVED_AT_BYTES)
    if obs is not None:
        updates["_measurement_observed_at"] = obs
    changed = False
    if not proven:
        row.pop(_PRECLOSE_REFUSAL, None)  # this refusal stands on its own
    for key, value in updates.items():
        if key not in row or row[key] != value:
            row[key] = value
            changed = True
    if proven:
        row.pop(_PRECLOSE_REFUSAL, None)
        for key in ("measurement_unverified", "_peak_equity_candidate"):
            if row.pop(key, None) is not None:
                changed = True
    return changed


def _measurement_superseded(
    stored: Any,
    replayed: Any,
    bid: str,
    ledger_book: Any,
    row_day: Optional[str] = None,
) -> bool:
    """True only when persisted evidence shows the replayed measurement replaced the stored one.

    The event inventory proves policy history, not measurement order: account-only heartbeats are
    not part of it, so an inventoried value equal to the stored one says nothing about which came
    last. The retained ledger book is the only persisted measurement with an event time. It proves a
    day only when it publishes the replayed value no later than that day. Without that proof the
    stored measurement is kept.
    """
    old, new = _account_pair(stored), _account_pair(replayed)
    if old is None or old == new:
        return True
    ledger_book = _bounded_book(ledger_book)
    if not isinstance(ledger_book, Mapping) or ledger_book.get("binding_id") != bid:
        return False
    if new is None or _account_pair(ledger_book.get("account_facts")) != new:
        return False
    if row_day is None:
        return True
    book_day = _taipei_date(ledger_book.get("event_time"))
    return book_day is not None and book_day.isoformat() <= row_day


def _reconcile_rank1_row_from_sim_row(
    row: dict[str, Any], sim_row: Mapping[str, Any], *, keep_measurement: bool = False
) -> bool:
    """Sync winning rank=1 measurement, calendar_basis, and policy fields from ``sim_row``.

    Measurement fields are only copied when ``sim_row`` carries provable ledger/valuation
    measurements (in-memory ``_sim_measured=True`` with positive finite ``equity``). Never
    persists ``_sim_measured``.
    """
    changed = False
    if "_sim_measured" in row:
        row.pop("_sim_measured", None)
        changed = True
    sim_measured = bool(sim_row.get("_sim_measured"))
    sim_eq = _finite(sim_row.get("equity"))
    if sim_measured and sim_eq is not None and sim_eq > 0 and not keep_measurement:
        for key in (
            "equity",
            "initial_cash",
            "gross_notional",
            "net_notional",
            "cash",
            "top_name_notional",
            "equity_basis",
            "valuation_as_of",
        ):
            val = sim_row.get(key)
            if row.get(key) != val:
                row[key] = val
                changed = True
        if sim_row.get("persona_capital_binding_id") is not None:
            val = sim_row.get("persona_capital_binding_id")
            if row.get("persona_capital_binding_id") != val:
                row["persona_capital_binding_id"] = val
                changed = True
        if changed:
            row.pop("_measurement_order", None)
        sim_mobs = _bounded_ladder_text(sim_row.get("_measurement_observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
        if sim_mobs is not None and row.get("_measurement_observed_at") != sim_mobs:
            row["_measurement_observed_at"] = sim_mobs
            changed = True
    sim_cal = sim_row.get("calendar_basis")
    if sim_cal in ("weekday_default_no_evidence", "governed_calendar_evidence") and row.get("calendar_basis") != sim_cal:
        row["calendar_basis"] = sim_cal
        changed = True
    if _apply_policy_to_row(row, _target_policy_from_row(sim_row)):
        changed = True
    sim_bid = _bounded_ladder_text(sim_row.get("_runtime_binding_id"), _MAX_LADDER_BINDING_ID_BYTES)
    if sim_bid is not None and row.get("_runtime_binding_id") != sim_bid:
        row["_runtime_binding_id"] = sim_bid
        changed = True
    sim_pobs = _bounded_ladder_text(sim_row.get("_policy_observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
    if sim_pobs is not None and row.get("_policy_observed_at") != sim_pobs:
        row["_policy_observed_at"] = sim_pobs
        changed = True
    elif _policy_unavailable(sim_row) and sim_pobs is None and "_policy_observed_at" in row:
        row.pop("_policy_observed_at", None)
        changed = True
    if _policy_unavailable(sim_row) and sim_row.get("_observed_at") is not None:
        if row.get("_observed_at") != sim_row["_observed_at"]:
            row["_observed_at"] = sim_row["_observed_at"]
            changed = True
    elif _policy_resolved(sim_row) and "_observed_at" in row:
        row.pop("_observed_at", None)
        changed = True
    return changed


def _bounded_claim(row: Mapping[str, Any]) -> dict[str, Any]:
    """The older writer's policy claim on ``row`` within the ladder byte caps, else a refusal marker."""
    ref = row.get("policy_ref") if isinstance(row.get("policy_ref"), Mapping) else {}
    kept: dict[str, str] = {}
    for key, cap in (
        ("risk_policy_id", _MAX_LADDER_POLICY_ID_BYTES),
        ("risk_policy_version", _MAX_LADDER_POLICY_VERSION_BYTES),
        ("risk_policy_digest", _MAX_LADDER_POLICY_DIGEST_BYTES),
    ):
        if ref.get(key) is None:
            continue
        text = ref[key]
        # The store escapes non-ASCII and control characters: bound what is written, not the UTF-8 text.
        if not isinstance(text, str) or len(json.dumps(text)) - 2 > cap:
            return {"oversize": True}
        kept[key] = text
    digests = {key: row.get(key) if isinstance(row.get(key), str) else None for key in ("digest", "previous_digest")}
    if any(v is not None and len(json.dumps(v)) - 2 > _MAX_LADDER_POLICY_DIGEST_BYTES for v in digests.values()):
        return {"oversize": True}
    return {
        "policy_ref": kept,
        "gross_limit": _finite(row.get("gross_limit")),
        "drawdown_limit": _finite(row.get("drawdown_limit")),
        "drawdown_warn_limit": _finite(row.get("drawdown_warn_limit")),
        "revision": _ledger_count(row.get("revision")),
        # The rewrite below replaces these, and they say which row the older writer had replaced.
        **digests,
    }


def _reconcile_rows_from_events(
    current: dict[str, Any],
    pool_str: str,
    events: Sequence[Mapping[str, Any]],
    *,
    verified_complete: bool,
    binding_order: Sequence[str] = (),
    binding_effective_days: Optional[Mapping[str, str]] = None,
    binding_effective_ats: Optional[Mapping[str, Any]] = None,
    retired_bindings: Optional[set[str] | frozenset[str]] = None,
    verified_plan: Optional[dict[str, Any]] = None,
) -> bool:
    """Reconcile persisted rows (and current-binding POLICY_KEY) against proven event facts."""
    raw_rows = current.get(ROWS_KEY)
    changed = False

    # Incomplete retained sequences cannot prove any day's final policy (a later same-day read
    # such as 06Z after 04Z or 07Z after 06Z may have been omitted). Only fail closed on
    # unproven pre-upgrade ladder rows and isolate unverified POLICY_KEY; never upgrade or fill rows.
    if not verified_complete:
        if isinstance(raw_rows, list) and raw_rows:
            raw_ev_store = current.get(LADDER_EVIDENCE_KEY)
            pool_ev = raw_ev_store.get(pool_str) if isinstance(raw_ev_store, Mapping) else None
            is_pre_upgrade = isinstance(pool_ev, Mapping) and bool(pool_ev.get("pre_upgrade_unverified"))
            rows = [dict(r) for r in raw_rows]
            rows_changed = False
            for row in rows:
                if str(row.get("pool_id") or "").strip() != pool_str:
                    continue
                if _is_unverified_pre_upgrade_row(row, is_pre_upgrade=is_pre_upgrade):
                    # Keep what the older writer stored, so a later inventory can still be checked against it.
                    row.setdefault(_PRE_QUARANTINE_KEY, _bounded_claim(row))
                    if _apply_policy_to_row(row, {"unavailable_reason": "pre_upgrade_row_policy_unverified"}):
                        rows_changed = True
            if rows_changed:
                holidays = {date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []}
                pool_rows = [r for r in rows if str(r.get("pool_id") or "").strip() == pool_str]
                others = [r for r in rows if str(r.get("pool_id") or "").strip() != pool_str]
                finalize(pool_rows, holidays=holidays, budget_full=_budget_full(),
                         unseen_until=current.get(UNSEEN_READ_KEY))
                current[ROWS_KEY] = others + pool_rows
                changed = True
        cur_binding = _current_runtime_binding_id(current)
        retained_days: list[str] = []
        for ev in events:
            if not isinstance(ev, Mapping):
                continue
            meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
            ev_bid = str(
                ev.get("binding_id")
                or ev.get("runtime_binding_id")
                or meta.get("binding_id")
                or meta.get("runtime_binding_id")
                or ""
            ).strip()
            if cur_binding and ev_bid and ev_bid != cur_binding:
                continue
            ev_day = _taipei_date(ev.get("created_at"))
            if ev_day is not None:
                retained_days.append(ev_day.isoformat())
        max_retained_day = max(retained_days) if retained_days else None
        if _quarantine_pre_upgrade_policy_key(current, pool_str, max_day_iso=max_retained_day):
            changed = True
        return changed

    plan = verified_plan
    if plan is None:
        plan = _build_verified_replay_plan(
            current,
            pool_str,
            events,
            binding_order=binding_order,
            binding_effective_days=binding_effective_days,
            binding_effective_ats=binding_effective_ats,
        )
    if plan is None:
        return _reconcile_rows_from_events(
            current,
            pool_str,
            events,
            verified_complete=False,
            binding_order=binding_order,
            binding_effective_days=binding_effective_days,
            binding_effective_ats=binding_effective_ats,
            retired_bindings=retired_bindings,
        )

    # The legacy writer kept the last heartbeat it accepted until a rollover: none means every account read
    # of the current binding came in a snapshot, so the inventory holds them all.
    plan["no_heartbeat"] = not (current.get("last_heartbeat_at") or current.get("last_heartbeat_event_id"))
    holidays = plan["holidays"]
    first_holiday_day = plan.get("first_holiday_day")
    sim_by_day = plan["sim_by_day"]
    day_state = plan["day_state"]
    binding_resolved_days = plan["binding_resolved_days"]
    binding_latest_policy = plan["binding_latest_policy"]
    row_proven_bindings = plan["row_proven_bindings"]
    cur_binding = plan["cur_binding"]
    b_account = plan.get("b_account") or {}
    b_account_obs = plan.get("b_account_obs") or {}
    ledger_book = current.get("ledger_book")
    binding_account_by_day = plan.get("binding_account_by_day") or {}
    doubted_days: set[tuple[str, str]] = set()  # (binding, day) whose legacy reading is unproven

    def _judge(row: Mapping[str, Any], day_iso: str, bid: str, **kw: Any):
        judged = _judge_stored_measurement(row, day_iso, bid, ledger_book, plan, doubted_days, **kw)
        if judged is None or judged[1]:
            return judged
        return judged[0], False, _unproven_read_bound(current, judged[2]), judged[3]
    def _latest_resolved_before(bid: str, day_iso: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        days_map = binding_resolved_days.get(bid)
        if not days_map:
            return None, None
        prior = [d for d in days_map if d < day_iso]
        if not prior:
            return None, None
        pol, obs_at = days_map[max(prior)]
        return dict(pol), obs_at

    def _effective_policy_for_day(bid: str, day_iso: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        st = day_state.get((bid, day_iso))
        if st is not None:
            if st["resolved"] is not None:
                eff = dict(st["resolved"])
                if st["unavail"] is not None and (
                    st["resolved_at"] is None
                    or _ts_compare(st["unavail"].get("observed_at"), st["resolved_at"]) == 1
                ):
                    eff["_unavailable"] = dict(st["unavail"])
                return eff, _bounded_ladder_text(st["resolved_at"], _MAX_POLICY_OBSERVED_AT_BYTES)
            if st["unavail"] is not None:
                return (
                    {"unavailable_reason": st["unavail"]["reason"]},
                    _bounded_ladder_text(st["unavail"].get("observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES),
                )
        return _latest_resolved_before(bid, day_iso)

    if isinstance(raw_rows, list) and raw_rows:
        rows = [dict(r) for r in raw_rows]
        rows_changed = False
        for row in sorted(rows, key=lambda r: str(r.get("as_of") or "")):
            if str(row.get("pool_id") or "").strip() != pool_str:
                continue
            day_iso = _iso_day_str(row.get("as_of"))
            if day_iso is None:
                continue
            row_rank = int(row.get("_rank", 1))
            sim_row = sim_by_day.get(day_iso)

            if row_rank == 2:
                if sim_row is not None and int(sim_row.get("_rank", 0)) == 2:
                    if _reconcile_row_from_sim_row(row, sim_row):
                        rows_changed = True
                elif sim_row is not None and int(sim_row.get("_rank", 0)) == 1:
                    sim_obs = sim_row.get("_policy_observed_at") or sim_row.get("_observed_at")
                    merged_list, outcome = upsert(
                        [dict(row)],
                        dict(sim_row),
                        rank=1,
                        observed_at=sim_obs,
                        retire_unlabelled=False,
                    )
                    if outcome == "replaced" and merged_list:
                        row.clear()
                        row.update(merged_list[0])
                        rows_changed = True
                    sim_bid = _bounded_ladder_text(sim_row.get("_runtime_binding_id"), _MAX_LADDER_BINDING_ID_BYTES)
                    if sim_bid is not None and row.get("_runtime_binding_id") != sim_bid:
                        row["_runtime_binding_id"] = sim_bid
                        rows_changed = True
                elif sim_row is None:
                    proven_bid = _bounded_ladder_text(
                        row_proven_bindings.get(day_iso), _MAX_LADDER_BINDING_ID_BYTES
                    )
                    if proven_bid is not None and row.get("_runtime_binding_id") != proven_bid:
                        row["_runtime_binding_id"] = proven_bid
                        rows_changed = True
                continue

            if row_rank != 1:
                continue

            if sim_row is not None and int(sim_row.get("_rank", 0)) == 1:
                sim_bid = str(sim_row.get("_runtime_binding_id") or row_proven_bindings.get(day_iso) or "")
                judged = (
                    _judge(row, day_iso, sim_bid)
                    if row.get("equity_basis") == "flat_cash_ledger"
                    else None
                )
                keep = (
                    not (judged[1] and judged[0] == _account_pair(sim_row))
                    if judged is not None
                    else not _measurement_superseded(row, sim_row, sim_bid, ledger_book, day_iso)
                )
                if _reconcile_rank1_row_from_sim_row(row, sim_row, keep_measurement=keep):
                    rows_changed = True
                if judged is not None and _apply_measurement(row, judged):
                    rows_changed = True
                continue

            row_binding = row_proven_bindings.get(day_iso) or ""
            bounded_bid = _bounded_ladder_text(row_binding, _MAX_LADDER_BINDING_ID_BYTES)
            if bounded_bid is not None and row.get("_runtime_binding_id") != bounded_bid:
                row["_runtime_binding_id"] = bounded_bid
                rows_changed = True
            target_pobs: Optional[str] = None
            if not row_binding:
                target_pol: Optional[dict[str, Any]] = None
            else:
                st = day_state.get((row_binding, day_iso))
                if st is not None and st["saw_event"]:
                    target_pol, target_pobs = _effective_policy_for_day(row_binding, day_iso)
                else:
                    target_pol, target_pobs = _latest_resolved_before(row_binding, day_iso)
                    if target_pol is None:
                        prior_err_days = [
                            d_key
                            for (b_key, d_key), st_val in day_state.items()
                            if b_key == row_binding and d_key < day_iso and st_val.get("unavail") is not None
                        ]
                        if prior_err_days:
                            err_st = day_state[(row_binding, max(prior_err_days))]
                            u_obj = err_st["unavail"]
                            target_pol = {"unavailable_reason": u_obj["reason"]}
                            target_pobs = _bounded_ladder_text(
                                u_obj.get("observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES
                            )
                        else:
                            b_lat = binding_latest_policy.get(row_binding)
                            if b_lat and b_lat["resolved"] is None and b_lat["unavail"] is not None:
                                u_at = b_lat["unavail"].get("observed_at")
                                u_day = _taipei_date(u_at)
                                if u_day is None or u_day.isoformat() <= day_iso:
                                    target_pol = {"unavailable_reason": b_lat["unavail"]["reason"]}
                                    target_pobs = _bounded_ladder_text(u_at, _MAX_POLICY_OBSERVED_AT_BYTES)

            if row_binding and row.get("equity_basis") == "flat_cash_ledger":
                judged = _judge(row, day_iso, row_binding)
                if judged is not None and _apply_measurement(row, judged):
                    rows_changed = True

            if _apply_policy_to_row(row, target_pol):
                rows_changed = True
            expected_cal = (
                "governed_calendar_evidence"
                if (first_holiday_day is not None and day_iso >= first_holiday_day)
                or (first_holiday_day is None and bool(holidays))
                else "weekday_default_no_evidence"
            )
            if row.get("calendar_basis") != expected_cal:
                row["calendar_basis"] = expected_cal
                rows_changed = True
            if target_pobs is not None and row.get("_policy_observed_at") != target_pobs:
                row["_policy_observed_at"] = target_pobs
                rows_changed = True

        written = {str(r.get("as_of") or "") for r in rows if str(r.get("pool_id") or "").strip() == pool_str}
        for day_iso, sim_row in sorted(sim_by_day.items()):
            sim_bid = str(sim_row.get("_runtime_binding_id") or "")
            if (
                day_iso in written
                or int(sim_row.get("_rank", 0)) != 1
                or not sim_row.get("_sim_measured")
                or sim_row.get("equity_basis") != "flat_cash_ledger"
                or (sim_bid, day_iso) not in plan["close_event_days"]
            ):
                continue
            restored = {k: v for k, v in sim_row.items() if k not in ("_sim_measured", "previous_digest")}
            restored["revision"] = 1
            read_day = _taipei_day_after_close(restored.get("_measurement_observed_at"))
            # A close the ledger refused leaves the earlier reading standing, as it does live;
            # _refuse_preclose_closes below still refuses it if that earlier reading is unproven.
            if (sim_bid, day_iso) not in plan["refused_only_days"] and (
                read_day is None or read_day.isoformat() != day_iso
            ):
                _refuse_row(restored, _finite(restored.get("equity")) or 0.0)
            rows.append(restored)
            rows_changed = True
        rows = enforce_retention(rows)

        new_hol_list = sorted(d.isoformat() for d in holidays)[-60:]
        holidays_changed = bool(new_hol_list) and new_hol_list != (current.get(HOLIDAYS_KEY) or [])
        if holidays_changed:
            current[HOLIDAYS_KEY] = new_hol_list
            changed = True
        if rows_changed or holidays_changed:
            pool_rows = [r for r in rows if str(r.get("pool_id") or "").strip() == pool_str]
            others = [r for r in rows if str(r.get("pool_id") or "").strip() != pool_str]
            finalize(pool_rows, holidays=holidays, budget_full=_budget_full(),
                     unseen_until=current.get(UNSEEN_READ_KEY))
            current[ROWS_KEY] = others + pool_rows
            changed = True
    else:
        new_hol_list = sorted(d.isoformat() for d in holidays)[-60:]
        if new_hol_list and new_hol_list != (current.get(HOLIDAYS_KEY) or []):
            current[HOLIDAYS_KEY] = new_hol_list
            changed = True

    _note_unbounded_events(current, events, cur_binding)
    if cur_binding and cur_binding in b_account:
        replay_acc = dict(b_account[cur_binding])
        replay_acc_obs = _bounded_ladder_text(b_account_obs.get(cur_binding), _MAX_POLICY_OBSERVED_AT_BYTES)
        cur_acc = current.get(ACCOUNT_KEY) if isinstance(current.get(ACCOUNT_KEY), Mapping) else None
        cur_acc_obs = current.get(ACCOUNT_OBSERVED_AT_KEY)
        cur_fc = cur_acc.get("fill_count") if cur_acc is not None else None
        rep_fc = replay_acc.get("fill_count")
        rep_rev = plan["b_account_rev"].get(cur_binding)
        rep_order = [rep_fc, rep_rev]
        skip_account_sync = (
            cur_acc is not None
            and isinstance(cur_fc, int)
            and not isinstance(cur_fc, bool)
            and isinstance(rep_fc, int)
            and not isinstance(rep_fc, bool)
            and (
                cur_fc > rep_fc
                or (
                    cur_fc == rep_fc
                    and cur_acc_obs is not None
                    and replay_acc_obs is not None
                    and _compare_readings(
                        current.get(ACCOUNT_ORDER_KEY), cur_acc_obs, rep_order, replay_acc_obs
                    ) == 1
                )
            )
        )
        more_fills = isinstance(cur_fc, int) and isinstance(rep_fc, int) and rep_fc > cur_fc
        proven = True
        take = cur_acc is None or more_fills
        if not take and not skip_account_sync and _account_pair(cur_acc) is not None:
            # ACCOUNT_KEY is judged on the day it was read, which need not have a row yet.
            read_day = _taipei_date(cur_acc_obs)
            own_day = max(
                str(cur_acc.get("as_of") or ""),
                # A legacy account keeps the earliest day its value was seen, not the day it was read.
                read_day.isoformat() if read_day is not None
                else max(binding_account_by_day.get(cur_binding) or {}, default=""),
            )
            probe = {k: cur_acc.get(k) for k in ("initial_cash", "cash", "measurement_unverified")}
            judged = _judge(probe, own_day, cur_binding, account_probe=True)
            if judged is not None:
                proven = judged[1] and not probe.get("measurement_unverified")
                take = judged[0] == _account_pair(replay_acc)
        elif not take and not skip_account_sync:
            take = _measurement_superseded(cur_acc, replay_acc, cur_binding, ledger_book)
        if _unbounded_at(plan, cur_binding, "9999-12-31"):
            take, proven = True, True  # the noted read refuses the rows it covers, by their own time
        refused_at = _unbounded_read_bound(current)
        if take and proven and refused_at is not None and _ts_compare(replay_acc_obs, refused_at) == 1:
            if current.pop(ACCOUNT_UNVERIFIED_KEY, None):
                changed = True
        floor = plan["b_revision_floor"].get(cur_binding)
        if take and floor and current.get(ACCOUNT_REVISION_FLOOR_KEY) != [*floor, cur_binding]:
            current[ACCOUNT_REVISION_FLOOR_KEY] = [*floor, cur_binding]
            changed = True
        if take:
            if cur_acc != replay_acc:
                current[ACCOUNT_KEY] = replay_acc
                changed = True
            if replay_acc_obs is not None and current.get(ACCOUNT_OBSERVED_AT_KEY) != replay_acc_obs:
                current[ACCOUNT_OBSERVED_AT_KEY] = replay_acc_obs
                changed = True
            if current.get(ACCOUNT_ORDER_KEY) != rep_order:
                current[ACCOUNT_ORDER_KEY] = rep_order
                changed = True
        if not proven and not current.get(ACCOUNT_UNVERIFIED_KEY):
            current[ACCOUNT_UNVERIFIED_KEY] = True
            bound = _bounded_ladder_text(
                _unproven_read_bound(current, current.get(ACCOUNT_OBSERVED_AT_KEY)), _MAX_POLICY_OBSERVED_AT_BYTES
            )
            if bound is not None:
                current[ACCOUNT_OBSERVED_AT_KEY] = bound
            changed = True
        for ev in events:
            meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
            bid = str(ev.get("binding_id") or meta.get("runtime_binding_id") or "").strip()
            if (
                bid == cur_binding
                and ev.get("event_type") in ("runtime_state_snapshot", "heartbeat")
                and id(ev) not in plan["refused_reads"]
            ):
                facts = meta.get("account_facts")
                if _remember_preclose_read(current, ev.get("created_at"), facts, holidays):
                    changed = True

    # The same verdict as live projection, for retired bindings too (their reads are not kept in state).
    judged_rows = [dict(r) for r in current.get(ROWS_KEY) or []]
    # A row showing an adopted reading keeps that reading's ledger order, so a redelivered read
    # behind it cannot pass as newer on time alone.
    for row in judged_rows:
        bid, day_iso = str(row.get("_runtime_binding_id") or ""), str(row.get("as_of") or "")
        acc_days = binding_account_by_day.get(bid) or {}
        source = max((d for d in acc_days if d <= day_iso), default=None)
        order = plan["account_order_by_day"].get((bid, source))
        if (
            order is not None
            and row.get("_measurement_order") is None
            and str(row.get("pool_id") or "").strip() == pool_str
            and int(row.get("_rank", 0)) == 1
            and row.get("equity_basis") == "flat_cash_ledger"
            and _account_pair(row) == _account_pair(acc_days[source])
        ):
            row["_measurement_order"] = list(order)
            current[ROWS_KEY] = judged_rows
            changed = True
    refused = _refuse_preclose_closes(current, judged_rows, pool_str, holidays)
    for row in judged_rows:
        key = (str(row.get("_runtime_binding_id") or ""), str(row.get("as_of") or ""))
        pairs = plan["account_reads"].get(key)
        if (
            pairs
            and key not in plan["refused_only_days"]  # the ledger refused them: they measured nothing
            and not plan["close_reads"].get(key)
            and key not in plan["carried_days"]
            and str(row.get("pool_id") or "").strip() == pool_str
            and int(row.get("_rank", 0)) == 1
            and row.get("equity_basis") == "flat_cash_ledger"
        ):
            refused = _refuse_row(row, max(cash for _, cash in pairs)) or refused
    refused = _refuse_preclose_closes(current, judged_rows, pool_str, holidays) or refused
    refused = _refuse_unbounded_rows(current, judged_rows, pool_str) or refused
    for row in judged_rows:
        if (
            str(row.get("pool_id") or "").strip() == pool_str
            and int(row.get("_rank", 0)) == 1
            and row.get("equity_basis") == "flat_cash_ledger"
            and _unbounded_at(plan, str(row.get("_runtime_binding_id") or ""), str(row.get("as_of") or ""))
        ):
            refused = _refuse_row(row, _finite(row.get("equity")) or 0.0) or refused
    if refused:
        pool_rows = [r for r in judged_rows if str(r.get("pool_id") or "").strip() == pool_str]
        others = [r for r in judged_rows if str(r.get("pool_id") or "").strip() != pool_str]
        finalize(pool_rows, holidays=holidays, budget_full=_budget_full(),
                 unseen_until=current.get(UNSEEN_READ_KEY))
        current[ROWS_KEY] = others + pool_rows
        changed = True

    if cur_binding and cur_binding in binding_latest_policy:
        lat = binding_latest_policy[cur_binding]
        if lat["resolved"] is not None:
            expected_pol = dict(lat["resolved"])
            if lat["unavail"] is not None:
                expected_pol["_unavailable"] = dict(lat["unavail"])
            if current.get(POLICY_KEY) != expected_pol:
                current[POLICY_KEY] = expected_pol
                changed = True
            if lat["obs_iso"] is not None and current.get(POLICY_RESOLVED_DAY_KEY) != lat["obs_iso"]:
                current[POLICY_RESOLVED_DAY_KEY] = lat["obs_iso"]
                changed = True
            obs_at_str = _bounded_ladder_text(lat["obs_at"], _MAX_POLICY_OBSERVED_AT_BYTES)
            if obs_at_str is not None and current.get(POLICY_OBSERVED_AT_KEY) != obs_at_str:
                current[POLICY_OBSERVED_AT_KEY] = obs_at_str
                changed = True
        elif lat["unavail"] is not None:
            expected_pol = {"unavailable_reason": lat["unavail"]["reason"], "_basis": lat["unavail_basis"]}
            if current.get(POLICY_KEY) != expected_pol:
                current[POLICY_KEY] = expected_pol
                changed = True
            if POLICY_RESOLVED_DAY_KEY in current:
                current.pop(POLICY_RESOLVED_DAY_KEY, None)
                changed = True
            obs_at_str = _bounded_ladder_text(lat["unavail"].get("observed_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
            if obs_at_str is not None and current.get(POLICY_OBSERVED_AT_KEY) != obs_at_str:
                current[POLICY_OBSERVED_AT_KEY] = obs_at_str
                changed = True

    if cur_binding:
        existing_rows_by_day = {
            str(r.get("as_of") or ""): r
            for r in (current.get(ROWS_KEY) or [])
            if isinstance(r, Mapping)
            and str(r.get("pool_id") or "").strip() == pool_str
            and int(r.get("_rank", 0)) >= 1
            and str(r.get("_runtime_binding_id") or "").strip() == cur_binding
        }
        live_pol = current.get(POLICY_KEY)
        live_pol_day = _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
        if live_pol_day is None and isinstance(live_pol, Mapping) and live_pol.get("unavailable_reason"):
            lu_day = _taipei_date(current.get(POLICY_OBSERVED_AT_KEY))
            live_pol_day = lu_day.isoformat() if lu_day is not None else None
        rebuilt_hist: dict[str, dict[str, Any]] = {}
        hist_overflowed = False
        for (bid, d_iso), st in sorted(day_state.items()):
            if bid != cur_binding:
                continue
            cand_entry: Optional[dict[str, Any]] = None
            if st["resolved"] is not None:
                cand_entry, overflow = _sanitize_policy_history_entry(
                    st["resolved"],
                    observed_at=st["resolved_at"],
                    unavailable=st["unavail"],
                )
                if overflow:
                    _mark_policy_history_truncated(current, pool_str, d_iso)
                    hist_overflowed = True
                    changed = True
                    continue
            elif st["unavail"] is not None:
                cand_entry, overflow = _sanitize_policy_history_entry(
                    {"unavailable_reason": st["unavail"]["reason"]},
                    basis=st["unavail_basis"],
                    observed_at=st["unavail"].get("observed_at"),
                )
                if overflow:
                    _mark_policy_history_truncated(current, pool_str, d_iso)
                    hist_overflowed = True
                    changed = True
                    continue
            if cand_entry is None:
                continue
            if live_pol_day is not None and d_iso == live_pol_day:
                continue
            row_exact = existing_rows_by_day.get(d_iso)
            if row_exact is not None and _row_covers_history_entry(row_exact, cand_entry):
                continue
            rebuilt_hist[d_iso] = cand_entry
        if len(rebuilt_hist) > _MAX_POLICY_HISTORY_DAYS:
            all_days = sorted(rebuilt_hist)
            evicted = all_days[:-_MAX_POLICY_HISTORY_DAYS]
            keep_days = all_days[-_MAX_POLICY_HISTORY_DAYS:]
            rebuilt_hist = {d: rebuilt_hist[d] for d in keep_days}
            _mark_policy_history_truncated(current, pool_str, evicted[-1])
            hist_overflowed = True
            changed = True
        if rebuilt_hist:
            if current.get(POLICY_HISTORY_KEY) != rebuilt_hist:
                current[POLICY_HISTORY_KEY] = rebuilt_hist
                changed = True
        elif POLICY_HISTORY_KEY in current:
            current.pop(POLICY_HISTORY_KEY, None)
            changed = True
        if not hist_overflowed and POLICY_HISTORY_TRUNCATED_KEY in current:
            current.pop(POLICY_HISTORY_TRUNCATED_KEY, None)
            changed = True

    return changed


def record_replayed_ladder_events(
    current: dict[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    verified_complete: bool,
    verified_binding_ids: Sequence[str] = (),
    binding_order: Sequence[str] = (),
    binding_effective_days: Optional[Mapping[str, str]] = None,
    binding_effective_ats: Optional[Mapping[str, str]] = None,
    outcome: Optional[dict[str, Any]] = None,
) -> bool:
    """Fold replayed ladder history events into pool-scoped LADDER_EVIDENCE_KEY.

    Also reconciles persisted ROWS_KEY policy fields (and current-binding POLICY_KEY when
    ``verified_complete`` is True) against per-day provable event facts so pre-upgrade
    overwrites cannot survive. When ``verified_complete`` is False (or replay detects a
    binding-generation contradiction), only positive facts are recorded, unproven overwritten
    ladder rows and unverified POLICY_KEY fail closed, no binding is added to
    ``tracked_bindings``, and ``pre_upgrade_unverified`` stays set.
    """
    pool_id = current.get("capital_pool_id")
    if not pool_id:
        return False
    noted = note_unseen_reads(current)
    preserved = preserve_stored_policy_evidence(current, pool_id=pool_id)
    preserved = noted or preserved
    preserved = _drop_unbounded_account(current) or preserved
    pool_str, store, entry, existed = _ladder_evidence_entry(current, pool_id)
    if pool_str is None:
        return preserved
    effective_order = binding_order or verified_binding_ids
    replay_events: Sequence[Mapping[str, Any]] = events
    merged_eff_ats: Optional[Mapping[str, Any]] = binding_effective_ats
    retired_bids: Optional[set[str]] = None
    verified_plan: Optional[dict[str, Any]] = None
    if verified_complete:
        ok, accepted_events, prepared_eff_ats, prepared_retired = _prepare_verified_replay_events(
            current,
            pool_str,
            events,
            binding_order=effective_order,
            binding_effective_ats=binding_effective_ats,
        )
        if not ok:
            verified_complete = False
        else:
            replay_events = accepted_events
            merged_eff_ats = prepared_eff_ats
            retired_bids = prepared_retired
            verified_plan = _build_verified_replay_plan(
                current,
                pool_str,
                replay_events,
                binding_order=effective_order,
                binding_effective_days=binding_effective_days,
                binding_effective_ats=merged_eff_ats,
            )
            if verified_plan is None:
                verified_complete = False
                replay_events = events
    if outcome is not None:
        outcome["verified"] = verified_complete
    before = json.dumps(entry, sort_keys=True, default=str)
    if verified_complete:
        rebuilt: dict[str, Any] = {}
        if entry.get("history_truncated"):
            rebuilt["history_truncated"] = True
        entry = rebuilt
    for ev in replay_events:
        if not isinstance(ev, Mapping):
            continue
        meta = ev.get("metadata")
        raw_policy = meta.get("risk_policy_facts") if isinstance(meta, Mapping) else None
        if not isinstance(raw_policy, Mapping):
            continue
        if not (
            _policy_has_ladder_evidence(raw_policy)
            or raw_policy.get("risk_policy_digest")
            or raw_policy.get("unavailable_reason")
        ):
            continue
        obs_day = _taipei_date(ev.get("created_at"))
        obs_iso = obs_day.isoformat() if obs_day is not None else None
        _record_ladder_evidence_fact(entry, raw_policy, obs_iso, record_unresolved_error=True)
    if verified_complete:
        for bid in verified_binding_ids:
            _track_ladder_binding(entry, bid)
        entry.pop("pre_upgrade_unverified", None)
    else:
        known = _known_summary_bindings(current, pool_str)
        raw_tracked = entry.get("tracked_bindings")
        tracked = (
            {b.strip() for b in raw_tracked if isinstance(b, str) and b.strip()}
            if isinstance(raw_tracked, list)
            else set()
        )
        if not existed or entry.get("pre_upgrade_unverified") or not known.issubset(tracked):
            entry["pre_upgrade_unverified"] = True
    after = json.dumps(entry, sort_keys=True, default=str)
    ev_changed = not existed or after != before
    if ev_changed:
        _save_ladder_evidence(current, store, pool_str, entry)
    reconciled = _reconcile_rows_from_events(
        current,
        pool_str,
        replay_events,
        verified_complete=verified_complete,
        binding_order=effective_order,
        binding_effective_days=binding_effective_days,
        binding_effective_ats=merged_eff_ats,
        retired_bindings=retired_bids,
        verified_plan=verified_plan,
    )
    if verified_complete and _journal_replayed_reads(current, pool_str, replay_events):
        reconciled = True
    return preserved or ev_changed or reconciled


def _journal_replayed_reads(current: dict[str, Any], pool_str: str, events: Sequence[Mapping[str, Any]]) -> bool:
    """Journal the verified inventory's account reads and apply the same verdict as live projection."""
    equity_pairs: set[tuple[float, float]] = set()
    other_pairs: set[tuple[float, float]] = set()
    for ev in events:
        if not isinstance(ev, Mapping) or ev.get("event_type") not in ("runtime_state_snapshot", "heartbeat"):
            continue
        meta = ev.get("metadata") if isinstance(ev.get("metadata"), Mapping) else {}
        facts = meta.get("account_facts")
        if not isinstance(facts, Mapping) or _unbounded_counters(facts):
            continue
        init_cash, cash = _finite(facts.get("initial_cash")), _finite(facts.get("cash"))
        if init_cash is None or init_cash <= 0 or cash is None:
            continue
        (other_pairs if _cash_is_not_equity(facts) else equity_pairs).add((init_cash, cash))
        _journal_account_read(
            current, ev.get("binding_id") or meta.get("runtime_binding_id"), ev.get("created_at"),
            _ledger_count(facts.get("fill_count")), facts.get("ledger_revision"), init_cash,
            None if _cash_is_not_equity(facts) else cash,
        )
    rows = [dict(r) for r in current.get(ROWS_KEY) or []]
    for row in rows:
        # The older writer stored a non-equity read's cash as equity; the journal judges that day again.
        if (
            str(row.get("pool_id") or "").strip() == pool_str and int(row.get("_rank", 0)) == 1
            and row.get("equity_basis") == "flat_cash_ledger"
            and _account_pair(row) in other_pairs - equity_pairs
        ):
            row[_NON_EQUITY_REFUSAL] = True
    account = current.get(ACCOUNT_KEY)
    if not _apply_account_journal(current, rows, pool_str):
        return current.get(ACCOUNT_KEY) != account
    holidays = {date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []}
    _refuse_preclose_closes(current, rows, pool_str, holidays)
    rows, _ = _prune_unvalued(rows, pool_str)
    pool_rows = [r for r in rows if str(r.get("pool_id") or "").strip() == pool_str]
    others = [r for r in rows if str(r.get("pool_id") or "").strip() != pool_str]
    finalize(pool_rows, holidays=holidays, budget_full=_budget_full(),
             unseen_until=current.get(UNSEEN_READ_KEY))
    current[ROWS_KEY] = others + pool_rows
    return True


def needs_ladder_history_backfill(
    current: Mapping[str, Any], *, required_bindings: Sequence[str] = ()
) -> bool:
    """True when a paper summary lacks verified ladder evidence for its binding lineage."""
    if str(current.get("deployment_stage") or "").lower() != "paper":
        return False
    pool_str = str(current.get("capital_pool_id") or "").strip()
    if not pool_str:
        return False
    if _bounded_ladder_text(pool_str, _MAX_LADDER_POOL_ID_BYTES) is None:
        return False
    raw_store = current.get(LADDER_EVIDENCE_KEY)
    pool_ev = raw_store.get(pool_str) if isinstance(raw_store, Mapping) else None
    if pool_ev is None and not _has_pre_upgrade_state(current, pool_str):
        return False
    if not isinstance(pool_ev, Mapping):
        return True
    if pool_ev.get("tracked_bindings_capped") or pool_ev.get("history_truncated"):
        return False
    if pool_ev.get("pre_upgrade_unverified"):
        return True
    if _has_malformed_summary_lineage(current, pool_str):
        return True
    known = _known_summary_bindings(current, pool_str)
    known |= {b.strip() for b in required_bindings if isinstance(b, str) and b.strip()}
    raw_tracked = pool_ev.get("tracked_bindings")
    tracked = (
        {b.strip() for b in raw_tracked if isinstance(b, str) and b.strip()}
        if isinstance(raw_tracked, list)
        else set()
    )
    return not known.issubset(tracked)


def _same_binding_row_for_day(
    current: Mapping[str, Any],
    day_iso: str,
    rows: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    allow_unlabelled: bool = False,
) -> Optional[Mapping[str, Any]]:
    pool_str = str(current.get("capital_pool_id") or "").strip()
    cur_binding = _current_runtime_binding_id(current)
    source = rows if rows is not None else (current.get(ROWS_KEY) or ())
    for r in source:
        if (
            isinstance(r, Mapping)
            and (not pool_str or str(r.get("pool_id") or "").strip() == pool_str)
            and r.get("as_of") == day_iso
            and int(r.get("_rank", 0)) >= 1
            and (
                not cur_binding
                or str(r.get("_runtime_binding_id") or "").strip() == cur_binding
                or (allow_unlabelled and not r.get("_runtime_binding_id"))
            )
        ):
            return r
    return None


def _has_same_binding_row(current: Mapping[str, Any], day_iso: str) -> bool:
    return (
        _same_binding_row_for_day(
            current,
            day_iso,
            allow_unlabelled=not bool(current.get("_retired_binding_ids")),
        )
        is not None
    )


def _would_restore_missing_policy_limit(stored: Mapping[str, Any], raw: Mapping[str, Any]) -> bool:
    for key in ("gross_limit", "drawdown_risk_off", "drawdown_warn"):
        old_val = _finite(stored.get(key))
        new_val = _finite(raw.get(key))
        if (old_val is None or old_val <= 0.0) and (new_val is not None and new_val > 0.0):
            return True
    if not _policy_has_ladder_evidence(stored) and _policy_has_ladder_evidence(raw):
        return True
    return False


def _record_policy_history_entry(
    current: dict[str, Any],
    day_iso: str,
    raw: Mapping[str, Any],
    basis: str,
    observed_at: Any,
    *,
    legacy_block_restore: bool = False,
) -> None:
    d_iso = _iso_day_str(day_iso)
    if d_iso is None:
        return
    raw_hist = current.get(POLICY_HISTORY_KEY)
    hist: dict[str, dict[str, Any]] = {}
    if isinstance(raw_hist, Mapping):
        for k, v in raw_hist.items():
            bk = _iso_day_str(k)
            if bk is None:
                continue
            clean_v, bad = _sanitize_policy_history_entry(v)
            if bad or clean_v is None:
                _mark_policy_history_truncated(current, current.get("capital_pool_id"), bk)
                continue
            hist[bk] = clean_v

    q_row = _same_binding_row_for_day(
        current,
        d_iso,
        allow_unlabelled=not bool(current.get("_retired_binding_ids")),
    )
    if q_row is not None and _is_quarantined_pre_upgrade_row(q_row):
        return
    row_exact = _same_binding_row_for_day(current, d_iso)
    is_unavail = isinstance(raw, Mapping) and bool(raw.get("unavailable_reason")) and not raw.get("risk_policy_digest")
    row_own_resolved = (
        row_exact is not None
        and _policy_resolved(row_exact)
        and not _policy_carried_from_prior_day(row_exact)
    )
    if not is_unavail and row_own_resolved and observed_at is not None:
        row_obs = row_exact.get("_policy_observed_at")
        if row_obs is not None and _ts_compare(observed_at, row_obs) == -1:
            return

    existing = hist.get(d_iso)
    ex_resolved = isinstance(existing, Mapping) and bool(existing.get("risk_policy_digest"))

    if is_unavail:
        if ex_resolved:
            ex_obs = existing.get("_observed_at")
            if ex_obs is not None and observed_at is not None and _ts_compare(observed_at, ex_obs) != 1:
                return
            prev_u = existing.get("_unavailable")
            merged_u = _newer_unavailable(
                prev_u,
                {"reason": raw["unavailable_reason"], "observed_at": observed_at},
            )
            cand_raw = dict(existing)
            cand_unavail = merged_u
            cand_obs = ex_obs
            cand_basis = existing.get("_basis")
        elif row_own_resolved:
            row_obs = row_exact.get("_policy_observed_at")
            if row_obs is not None and observed_at is not None and _ts_compare(observed_at, row_obs) != 1:
                return
            row_pol = _target_policy_from_row(row_exact) or {}
            cand_raw = {k: row_pol[k] for k in _POLICY_FACT_KEYS if k in row_pol}
            cand_obs = row_obs
            cand_basis = str((row_exact.get("policy_ref") or {}).get("basis") or basis)
            cand_unavail = _newer_unavailable(
                row_exact.get("policy_unavailable"),
                {"reason": raw["unavailable_reason"], "observed_at": observed_at},
            )
        else:
            if isinstance(existing, Mapping):
                ex_obs = existing.get("_observed_at")
                if ex_obs is not None and observed_at is not None and _ts_compare(observed_at, ex_obs) == -1:
                    return
            if row_exact is not None and _policy_unavailable(row_exact) and not _is_missing_policy_row(row_exact):
                row_fail_obs = row_exact.get("_observed_at") or row_exact.get("_policy_observed_at")
                if row_fail_obs is not None and observed_at is not None and _ts_compare(observed_at, row_fail_obs) == -1:
                    return
            cand_raw = {"unavailable_reason": raw["unavailable_reason"]}
            cand_unavail = None
            cand_obs = observed_at
            cand_basis = basis
    else:
        if not isinstance(raw, Mapping):
            hist.pop(d_iso, None)
            _mark_policy_history_truncated(current, current.get("capital_pool_id"), d_iso)
            if hist:
                current[POLICY_HISTORY_KEY] = {d: hist[d] for d in sorted(hist)}
            else:
                current.pop(POLICY_HISTORY_KEY, None)
            return
        if ex_resolved:
            ex_obs = existing.get("_observed_at")
            if ex_obs is not None and observed_at is not None and _ts_compare(observed_at, ex_obs) == -1:
                return
            if ex_obs is None and legacy_block_restore and _would_restore_missing_policy_limit(existing, raw):
                return
        cand_raw = {k: raw[k] for k in _POLICY_FACT_KEYS if k in raw}
        cand_obs = observed_at
        cand_basis = basis
        cand_unavail: Optional[dict[str, Any]] = None

        def _consider_unavail(u_obj: Any, *, allow_unknown: bool = False) -> None:
            nonlocal cand_unavail
            if not isinstance(u_obj, Mapping) or not u_obj.get("reason"):
                return
            u_obs = u_obj.get("observed_at")
            if observed_at is None or u_obs is None:
                if not allow_unknown:
                    return
            elif _ts_compare(u_obs, observed_at) != 1:
                return
            cand_unavail = _newer_unavailable(cand_unavail, u_obj)

        if ex_resolved:
            _consider_unavail(existing.get("_unavailable"), allow_unknown=True)
        elif isinstance(existing, Mapping) and existing.get("unavailable_reason"):
            _consider_unavail({"reason": existing["unavailable_reason"], "observed_at": existing.get("_observed_at")})
        if row_exact is not None:
            if _policy_resolved(row_exact):
                _consider_unavail(row_exact.get("policy_unavailable"), allow_unknown=True)
            elif (
                _policy_unavailable(row_exact)
                and not _is_quarantined_pre_upgrade_row(row_exact)
                and not _is_rank1_missing_policy_row(row_exact)
                and int(row_exact.get("_rank", 1)) >= 1
            ):
                _consider_unavail({
                    "reason": row_exact["policy_ref"]["unavailable_reason"],
                    "observed_at": row_exact.get("_observed_at") or row_exact.get("_policy_observed_at"),
                })

    sanitized, overflow = _sanitize_policy_history_entry(
        cand_raw, basis=cand_basis, observed_at=cand_obs, unavailable=cand_unavail
    )
    if overflow or sanitized is None:
        hist.pop(d_iso, None)
        _mark_policy_history_truncated(current, current.get("capital_pool_id"), d_iso)
        if hist:
            current[POLICY_HISTORY_KEY] = {d: hist[d] for d in sorted(hist)}
        else:
            current.pop(POLICY_HISTORY_KEY, None)
        return

    if row_exact is not None and _row_covers_history_entry(row_exact, sanitized):
        hist.pop(d_iso, None)
    else:
        hist[d_iso] = sanitized

    if len(hist) > _MAX_POLICY_HISTORY_DAYS:
        all_days = sorted(hist)
        evicted = all_days[:-_MAX_POLICY_HISTORY_DAYS]
        keep_days = all_days[-_MAX_POLICY_HISTORY_DAYS:]
        hist = {d: hist[d] for d in keep_days}
        _mark_policy_history_truncated(current, current.get("capital_pool_id"), evicted[-1])
    if hist:
        current[POLICY_HISTORY_KEY] = {d: hist[d] for d in sorted(hist)}
    else:
        current.pop(POLICY_HISTORY_KEY, None)


def _prune_policy_history(current: dict[str, Any], pool_rows: Sequence[Mapping[str, Any]]) -> None:
    raw_hist = current.get(POLICY_HISTORY_KEY)
    if not isinstance(raw_hist, Mapping) or not raw_hist:
        current.pop(POLICY_HISTORY_KEY, None)
        return
    cur_binding = _current_runtime_binding_id(current)
    row_by_day = {
        str(r.get("as_of") or ""): r
        for r in pool_rows
        if isinstance(r, Mapping)
        and int(r.get("_rank", 0)) >= 1
        and (not cur_binding or str(r.get("_runtime_binding_id") or "").strip() == cur_binding)
    }
    kept: dict[str, dict[str, Any]] = {}
    for d, v in sorted(raw_hist.items()):
        bd = _iso_day_str(d)
        if bd is None:
            continue
        clean_v, bad = _sanitize_policy_history_entry(v)
        if bad or clean_v is None:
            _mark_policy_history_truncated(current, current.get("capital_pool_id"), bd)
            continue
        row_exact = row_by_day.get(bd)
        if row_exact is not None and _row_covers_history_entry(row_exact, clean_v):
            continue
        kept[bd] = clean_v
    if kept:
        current[POLICY_HISTORY_KEY] = kept
    else:
        current.pop(POLICY_HISTORY_KEY, None)


def _snapshot_outgoing_policy_to_history(current: dict[str, Any]) -> None:
    pool_str = str(current.get("capital_pool_id") or "").strip()
    if _is_policy_key_pre_upgrade_unverified(current, pool_str):
        return
    stored = current.get(POLICY_KEY)
    if not isinstance(stored, Mapping):
        return
    if (
        stored.get("unavailable_reason") == _QUARANTINE_UNAVAILABLE_REASON
        and not stored.get("risk_policy_digest")
    ):
        return
    had_resolved = bool(stored.get("risk_policy_digest"))
    prev_day = _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
    prev_obs = current.get(POLICY_OBSERVED_AT_KEY)
    if had_resolved:
        hist_day = prev_day
    elif stored.get("unavailable_reason"):
        u_day = _taipei_date(prev_obs)
        hist_day = u_day.isoformat() if u_day is not None else None
    else:
        hist_day = None
    if hist_day is None:
        return
    raw_hist = current.get(POLICY_HISTORY_KEY)
    if isinstance(raw_hist, Mapping) and hist_day in raw_hist:
        return
    basis = str(stored.get("_basis") or "last_valuation_event")
    row_exact = _same_binding_row_for_day(current, hist_day)
    if row_exact is not None:
        cand, bad = _sanitize_policy_history_entry(stored, basis=basis, observed_at=prev_obs)
        if not bad and cand is not None and _row_covers_history_entry(row_exact, cand):
            return
    _record_policy_history_entry(current, hist_day, stored, basis, prev_obs)


def _store_policy(current: dict[str, Any], raw: Mapping[str, Any], basis: str, observed_at: Any) -> bool:
    """Keep the last resolved policy facts; preserve historical evidence before any overwrite.

    Returns True when ``POLICY_KEY`` was accepted/updated (or unchanged for the latest read),
    False when an older or legacy-unproven same-day read was refused.
    """
    preserve_stored_policy_evidence(current)
    _record_ladder_evidence(
        current,
        current.get("capital_pool_id"),
        raw,
        observed_at,
        binding_id=_current_runtime_binding_id(current),
    )
    stored = current.get(POLICY_KEY)
    had_resolved = isinstance(stored, Mapping) and bool(stored.get("risk_policy_digest"))
    stored_quarantined = (
        isinstance(stored, Mapping)
        and stored.get("unavailable_reason") == _QUARANTINE_UNAVAILABLE_REASON
        and not stored.get("risk_policy_digest")
    )
    obs_dt = _parse(observed_at)
    obs_day = _taipei_date(observed_at)
    obs_iso = obs_day.isoformat() if obs_day is not None else None
    obs_at_str = _bounded_ladder_text(observed_at, _MAX_POLICY_OBSERVED_AT_BYTES)
    prev_day = _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
    prev_obs = current.get(POLICY_OBSERVED_AT_KEY)
    incoming_has_ladder = _policy_has_ladder_evidence(raw)
    if stored_quarantined and incoming_has_ladder:
        q_day = _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
        if q_day is None:
            pool_str = str(current.get("capital_pool_id") or "").strip()
            q_rows = [
                _iso_day_str(r.get("as_of"))
                for r in (current.get(ROWS_KEY) or [])
                if isinstance(r, Mapping)
                and (not pool_str or str(r.get("pool_id") or "").strip() == pool_str)
                and _is_quarantined_pre_upgrade_row(r)
            ]
            q_rows_valid = [d for d in q_rows if d is not None]
            q_day = max(q_rows_valid) if q_rows_valid else None
        if obs_iso is not None and q_day is not None and obs_iso <= q_day:
            return False
    if obs_iso is not None and incoming_has_ladder:
        same_day_row = _same_binding_row_for_day(
            current,
            obs_iso,
            allow_unlabelled=not bool(current.get("_retired_binding_ids")),
        )
        if same_day_row is not None and _is_quarantined_pre_upgrade_row(same_day_row):
            return False
    if raw.get("unavailable_reason") and not raw.get("risk_policy_digest"):
        prev_u_day = _taipei_date(prev_obs)
        prev_u_iso = prev_u_day.isoformat() if prev_u_day is not None else None
        existing_unavail = stored.get("_unavailable") if had_resolved and isinstance(stored.get("_unavailable"), Mapping) else None
        existing_unavail_day = _taipei_date(existing_unavail.get("observed_at")) if existing_unavail else None
        existing_unavail_iso = existing_unavail_day.isoformat() if existing_unavail_day is not None else None
        same_day_masked_by_other_day_unavail = (
            had_resolved
            and obs_iso is not None
            and obs_iso == prev_day
            and existing_unavail_iso is not None
            and existing_unavail_iso != obs_iso
            and (prev_obs is None or observed_at is None or _ts_compare(observed_at, prev_obs) == 1)
        )
        if obs_iso is not None:
            _, bad_u = _sanitize_policy_history_entry(raw, basis=basis, observed_at=observed_at)
            if bad_u:
                _mark_policy_history_truncated(current, current.get("capital_pool_id"), obs_iso)
            else:
                raw_hist = current.get(POLICY_HISTORY_KEY)
                in_hist = isinstance(raw_hist, Mapping) and obs_iso in raw_hist
                if (had_resolved and obs_iso != prev_day) or (
                    not had_resolved and prev_u_iso is not None and obs_iso != prev_u_iso
                ):
                    _snapshot_outgoing_policy_to_history(current)
                if (
                    (had_resolved and obs_iso != prev_day)
                    or (not had_resolved and prev_u_iso is not None and obs_iso != prev_u_iso)
                    or in_hist
                    or same_day_masked_by_other_day_unavail
                ):
                    _record_policy_history_entry(current, obs_iso, raw, basis, observed_at)
        if had_resolved:
            if obs_iso is not None and prev_day is not None and obs_iso < prev_day:
                return False
            if (
                obs_iso == prev_day
                and prev_obs is not None
                and observed_at is not None
                and _ts_compare(observed_at, prev_obs) != 1
            ):
                return False
            prev = stored.get("_unavailable")
            if isinstance(prev, Mapping) and _ts_compare(observed_at, prev.get("observed_at")) == -1:
                if obs_iso is not None and existing_unavail_iso is not None and obs_iso != existing_unavail_iso:
                    return True
                return False
            current[POLICY_KEY] = {**stored, "_unavailable": {"reason": raw["unavailable_reason"],
                                                              "observed_at": observed_at}}
            return True
        if prev_obs is not None and observed_at is not None and _ts_compare(observed_at, prev_obs) == -1:
            return False
        if prev_u_iso is not None and obs_iso != prev_u_iso:
            _snapshot_outgoing_policy_to_history(current)
        current[POLICY_KEY] = {**{k: raw[k] for k in _POLICY_FACT_KEYS if k in raw}, "_basis": basis}
        current.pop(POLICY_RESOLVED_DAY_KEY, None)
        if obs_at_str is not None:
            current[POLICY_OBSERVED_AT_KEY] = obs_at_str
        else:
            current.pop(POLICY_OBSERVED_AT_KEY, None)
        return True
    if had_resolved:
        if prev_obs is not None and observed_at is not None and _ts_compare(observed_at, prev_obs) == -1:
            if obs_iso is not None and prev_day is not None and obs_iso < prev_day:
                _snapshot_outgoing_policy_to_history(current)
                _record_policy_history_entry(current, obs_iso, raw, basis, observed_at, legacy_block_restore=True)
            return False
        if obs_iso is not None and prev_day is not None and obs_iso < prev_day:
            _snapshot_outgoing_policy_to_history(current)
            _record_policy_history_entry(current, obs_iso, raw, basis, observed_at, legacy_block_restore=True)
            return False
        # Legacy pre-upgrade b9495a9d state had no POLICY_OBSERVED_AT_KEY: refuse pre-close reads
        # once a same-day rank>=1 row exists AND refuse any same-day read that would restore
        # missing policy limits without timestamp proof.
        if (
            prev_obs is None
            and obs_iso is not None
            and prev_day is not None
            and obs_iso == prev_day
        ):
            close_dt = _market_close(obs_day, _DEFAULT_MARKET)
            if obs_dt is not None and close_dt is not None and obs_dt < close_dt and _has_same_binding_row(current, prev_day):
                return False
            if _would_restore_missing_policy_limit(stored, raw):
                return False
    prev_u_day = _taipei_date(prev_obs)
    prev_u_iso = prev_u_day.isoformat() if prev_u_day is not None else None
    if (
        (had_resolved and (prev_day is None or obs_iso != prev_day))
        or (not had_resolved and prev_u_iso is not None and obs_iso != prev_u_iso)
    ):
        _snapshot_outgoing_policy_to_history(current)
    if obs_iso is not None:
        _, bad_r = _sanitize_policy_history_entry(raw, basis=basis, observed_at=observed_at)
        if bad_r:
            _mark_policy_history_truncated(current, current.get("capital_pool_id"), obs_iso)
        elif isinstance(current.get(POLICY_HISTORY_KEY), Mapping) and obs_iso in current[POLICY_HISTORY_KEY]:
            _record_policy_history_entry(current, obs_iso, raw, basis, observed_at, legacy_block_restore=True)
    new_stored: dict[str, Any] = {**{k: raw[k] for k in _POLICY_FACT_KEYS if k in raw}, "_basis": basis}
    if had_resolved and isinstance(stored.get("_unavailable"), Mapping):
        prev_unavail = stored["_unavailable"]
        if _ts_compare(prev_unavail.get("observed_at"), observed_at) == 1:
            new_stored["_unavailable"] = dict(prev_unavail)
    elif (
        not had_resolved
        and isinstance(stored, Mapping)
        and stored.get("unavailable_reason")
        and prev_obs is not None
        and _ts_compare(prev_obs, observed_at) == 1
    ):
        new_stored["_unavailable"] = {"reason": stored["unavailable_reason"], "observed_at": prev_obs}
    current[POLICY_KEY] = new_stored
    if obs_iso is not None:
        current[POLICY_RESOLVED_DAY_KEY] = obs_iso
    elif not had_resolved:
        current.pop(POLICY_RESOLVED_DAY_KEY, None)
    if obs_at_str is not None:
        current[POLICY_OBSERVED_AT_KEY] = obs_at_str
    elif not had_resolved:
        current.pop(POLICY_OBSERVED_AT_KEY, None)
    return True


def _clean_history_policy(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if k != "_observed_at"}


def _pick_day_policy_candidate(
    hist_entry: Optional[Mapping[str, Any]],
    row_entry: Optional[Mapping[str, Any]],
) -> Optional[tuple[dict[str, Any], Optional[Any], Optional[Any]]]:
    """Choose the newer end-of-day policy between ``POLICY_HISTORY_KEY`` and a retained row.

    Returns ``(policy_dict, unavail_observed_at, policy_observed_at)`` or ``None``.
    """
    def _from_hist(h: Mapping[str, Any]) -> Optional[tuple[dict[str, Any], Optional[Any], Optional[Any]]]:
        if h.get("risk_policy_digest"):
            u_map = h.get("_unavailable") if isinstance(h.get("_unavailable"), Mapping) else None
            return _clean_history_policy(h), (u_map.get("observed_at") if u_map else None), h.get("_observed_at")
        if h.get("unavailable_reason"):
            return {"unavailable_reason": h["unavailable_reason"]}, h.get("_observed_at"), h.get("_observed_at")
        return None

    def _from_row(r: Mapping[str, Any]) -> Optional[tuple[dict[str, Any], Optional[Any], Optional[Any]]]:
        if _policy_resolved(r):
            pol = _policy_from_row(r)
            if pol is None:
                return None
            u_map = r.get("policy_unavailable") if isinstance(r.get("policy_unavailable"), Mapping) else None
            if u_map is not None:
                pol["_unavailable"] = dict(u_map)
            return pol, (u_map.get("observed_at") if u_map else None), r.get("_policy_observed_at")
        if _policy_unavailable(r):
            if _is_missing_policy_row(r):
                return None
            obs_u = r.get("_observed_at") or r.get("_policy_observed_at")
            return {"unavailable_reason": r["policy_ref"]["unavailable_reason"]}, obs_u, obs_u
        return None

    def _with_newer_unavail(
        res_cand: tuple[dict[str, Any], Optional[Any], Optional[Any]],
        other_u: Optional[Mapping[str, Any]],
    ) -> tuple[dict[str, Any], Optional[Any], Optional[Any]]:
        res_pol, res_u_at, res_obs = res_cand
        existing_u = res_pol.get("_unavailable") if isinstance(res_pol.get("_unavailable"), Mapping) else None
        if res_obs is not None and isinstance(existing_u, Mapping) and existing_u.get("observed_at") is not None:
            if _ts_compare(existing_u.get("observed_at"), res_obs) != 1:
                existing_u = None
        cand_u = None
        if isinstance(other_u, Mapping) and other_u.get("reason"):
            o_obs = other_u.get("observed_at")
            if res_obs is None or o_obs is None or _ts_compare(o_obs, res_obs) == 1:
                cand_u = other_u
        merged_u = _newer_unavailable(existing_u, cand_u)
        out_pol = {k: v for k, v in res_pol.items() if k != "_unavailable"}
        if merged_u is not None:
            out_pol["_unavailable"] = merged_u
            return out_pol, merged_u.get("observed_at"), res_obs
        return out_pol, None, res_obs

    row_carried = isinstance(row_entry, Mapping) and _policy_carried_from_prior_day(row_entry)
    h_cand = _from_hist(hist_entry) if isinstance(hist_entry, Mapping) else None
    r_cand = _from_row(row_entry) if isinstance(row_entry, Mapping) else None
    if h_cand is not None and row_carried:
        return h_cand
    if h_cand is None:
        return r_cand
    if r_cand is None:
        return h_cand
    h_res = bool(h_cand[0].get("risk_policy_digest"))
    r_res = bool(r_cand[0].get("risk_policy_digest")) and not row_carried
    if h_res and not r_res:
        r_u = {"reason": r_cand[0]["unavailable_reason"], "observed_at": r_cand[1]} if r_cand[0].get("unavailable_reason") else None
        return _with_newer_unavail(h_cand, r_u)
    if r_res and not h_res:
        h_u = {"reason": h_cand[0]["unavailable_reason"], "observed_at": h_cand[1]} if h_cand[0].get("unavailable_reason") else None
        return _with_newer_unavail(r_cand, h_u)
    if h_res and r_res:
        h_obs = h_cand[2]
        r_obs = r_cand[2]
        if h_obs is not None and r_obs is not None and _ts_compare(h_obs, r_obs) == -1:
            h_u = h_cand[0].get("_unavailable") if isinstance(h_cand[0].get("_unavailable"), Mapping) else None
            return _with_newer_unavail(r_cand, h_u)
        r_u = r_cand[0].get("_unavailable") if isinstance(r_cand[0].get("_unavailable"), Mapping) else None
        return _with_newer_unavail(h_cand, r_u)
    h_obs = h_cand[2]
    r_obs = r_cand[2]
    if h_obs is not None and r_obs is not None and _ts_compare(h_obs, r_obs) == -1:
        return r_cand
    return h_cand


def _collect_day_history_and_rows(
    current: Mapping[str, Any],
    source_rows: Sequence[Mapping[str, Any]],
    pool_str: str,
    cur_binding: Optional[str],
    day_iso: str,
    binding_start_iso: Optional[str],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    raw_hist = current.get(POLICY_HISTORY_KEY)
    hist_map: dict[str, Mapping[str, Any]] = {}
    if isinstance(raw_hist, Mapping):
        for k, v in raw_hist.items():
            bk = _iso_day_str(k)
            if bk is None or bk > day_iso or (binding_start_iso is not None and bk < binding_start_iso):
                continue
            clean_v, bad = _sanitize_policy_history_entry(v)
            if not bad and clean_v is not None:
                hist_map[bk] = clean_v
    row_map: dict[str, Mapping[str, Any]] = {}
    for r in source_rows:
        if (
            isinstance(r, Mapping)
            and (not pool_str or str(r.get("pool_id") or "").strip() == pool_str)
            and int(r.get("_rank", 0)) >= 1
            and isinstance(r.get("as_of"), str)
            and r["as_of"] <= day_iso
            and (binding_start_iso is None or r["as_of"] >= binding_start_iso)
            and (not cur_binding or str(r.get("_runtime_binding_id") or "").strip() == cur_binding)
        ):
            row_map[r["as_of"]] = r
    return hist_map, row_map


def _idle_policy_facts(
    current: Mapping[str, Any],
    day: date,
    *,
    event_policy: Optional[Mapping[str, Any]] = None,
    event_type: str = "",
    event_created_at: Any = None,
    rows: Optional[Sequence[Mapping[str, Any]]] = None,
    pool_id: Any = None,
    binding_start_iso: Optional[str] = None,
) -> tuple[Optional[dict[str, Any]], Optional[Any], Optional[Any]]:
    """Policy facts, failure observed_at, and policy observed_at for an idle row on ``day``.

    Never pours a future ``POLICY_KEY`` backward onto an earlier day, never lets an older
    late read overwrite a newer same-day row/history fact, and never extrapolates across a
    truncated ``POLICY_HISTORY_KEY`` boundary.
    """
    day_iso = day.isoformat()
    resolved_day = _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
    truncated_through = _iso_day_str(current.get(POLICY_HISTORY_TRUNCATED_KEY))
    source_rows = rows if rows is not None else (current.get(ROWS_KEY) or ())
    pool_str = str(pool_id if pool_id is not None else (current.get("capital_pool_id") or "")).strip()
    cur_binding = _current_runtime_binding_id(current)

    event_resolved = isinstance(event_policy, Mapping) and bool(event_policy.get("risk_policy_digest"))
    event_failed = (
        isinstance(event_policy, Mapping)
        and bool(event_policy.get("unavailable_reason"))
        and not event_policy.get("risk_policy_digest")
    )
    if event_resolved and resolved_day is not None and day_iso < resolved_day:
        raw_hist = current.get(POLICY_HISTORY_KEY)
        raw_hist_exact = raw_hist.get(day_iso) if isinstance(raw_hist, Mapping) else None
        hist_exact, bad_h = (
            _sanitize_policy_history_entry(raw_hist_exact)
            if raw_hist_exact is not None
            else (None, False)
        )
        if bad_h:
            hist_exact = None
        q_row = _same_binding_row_for_day(
            current,
            day_iso,
            rows=source_rows,
            allow_unlabelled=not bool(current.get("_retired_binding_ids")),
        )
        if q_row is not None and _is_quarantined_pre_upgrade_row(q_row):
            return {"unavailable_reason": _QUARANTINE_UNAVAILABLE_REASON}, None, None
        row_exact = _same_binding_row_for_day(current, day_iso, rows=source_rows)
        if (
            row_exact is not None
            and _policy_resolved(row_exact)
            and not _policy_carried_from_prior_day(row_exact)
            and event_created_at is not None
        ):
            row_obs = row_exact.get("_policy_observed_at")
            if row_obs is not None and _ts_compare(event_created_at, row_obs) == -1:
                picked = _pick_day_policy_candidate(hist_exact, row_exact)
                if picked is not None:
                    return picked
        if isinstance(hist_exact, Mapping) and hist_exact.get("risk_policy_digest"):
            h_obs = hist_exact.get("_observed_at")
            if h_obs is None or event_created_at is None or _ts_compare(event_created_at, h_obs) != 1:
                picked = _pick_day_policy_candidate(hist_exact, row_exact)
                if picked is not None:
                    return picked
        basis_name = "runtime_state_snapshot" if event_type == "runtime_state_snapshot" else "last_valuation_event"
        return (
            {**{k: event_policy[k] for k in _POLICY_FACT_KEYS if k in event_policy}, "_basis": basis_name},
            None,
            event_created_at,
        )

    stored = current.get(POLICY_KEY)
    had_resolved = isinstance(stored, Mapping) and bool(stored.get("risk_policy_digest"))
    if event_failed and resolved_day != day_iso:
        return {"unavailable_reason": event_policy.get("unavailable_reason")}, event_created_at, event_created_at

    if resolved_day is not None and day_iso < resolved_day:
        hist_map, row_map = _collect_day_history_and_rows(
            current, source_rows, pool_str, cur_binding, day_iso, binding_start_iso
        )

        exact_cand = _pick_day_policy_candidate(hist_map.get(day_iso), row_map.get(day_iso))
        if exact_cand is not None:
            return exact_cand

        if truncated_through is not None and day_iso <= truncated_through:
            return None, None, None

        # Gap day: pick the latest resolved end-of-day fact strictly before day_iso across rows and history.
        resolved_candidates: dict[str, tuple[dict[str, Any], Optional[Any], Optional[Any]]] = {}
        for d_iso in set(hist_map) | set(row_map):
            if d_iso >= day_iso:
                continue
            cand = _pick_day_policy_candidate(hist_map.get(d_iso), row_map.get(d_iso))
            if cand is not None and cand[0].get("risk_policy_digest"):
                clean = {k: v for k, v in cand[0].items() if k != "_unavailable"}
                # A carried fact is labelled the same as the live carry-forward of POLICY_KEY.
                clean.setdefault("_basis", "last_valuation_event")
                resolved_candidates[d_iso] = (clean, None, cand[2])
        if resolved_candidates:
            latest_day = max(resolved_candidates)
            if truncated_through is not None and latest_day < truncated_through:
                return None, None, None
            return resolved_candidates[latest_day]
        explicit_fail_candidates: dict[str, tuple[dict[str, Any], Optional[Any], Optional[Any]]] = {}
        for d_iso in set(hist_map) | set(row_map):
            if d_iso >= day_iso:
                continue
            cand = _pick_day_policy_candidate(hist_map.get(d_iso), row_map.get(d_iso))
            if cand is not None:
                u_reason = cand[0].get("unavailable_reason")
                if u_reason and u_reason not in (_QUARANTINE_UNAVAILABLE_REASON, "risk_policy_facts_missing"):
                    explicit_fail_candidates[d_iso] = (cand[0], cand[2], cand[2])
        if explicit_fail_candidates:
            latest_day = max(explicit_fail_candidates)
            if truncated_through is not None and latest_day < truncated_through:
                return None, None, None
            return explicit_fail_candidates[latest_day]
        return None, None, None

    if not isinstance(stored, Mapping):
        return None, None, None
    basis = stored.get("_basis") or "last_valuation_event"
    if _is_policy_key_pre_upgrade_unverified(current, pool_str):
        return {"unavailable_reason": "pre_upgrade_row_policy_unverified", "_basis": basis}, None, None
    prev_obs = current.get(POLICY_OBSERVED_AT_KEY)
    if not had_resolved:
        prev_obs_day = _taipei_date(prev_obs)
        if prev_obs_day is not None and day < prev_obs_day:
            hist_map, row_map = _collect_day_history_and_rows(
                current, source_rows, pool_str, cur_binding, day_iso, binding_start_iso
            )
            exact_cand = _pick_day_policy_candidate(hist_map.get(day_iso), row_map.get(day_iso))
            if exact_cand is not None:
                return exact_cand
            if truncated_through is not None and day_iso <= truncated_through:
                return None, None, None
            explicit_fail_candidates = {}
            for d_iso in set(hist_map) | set(row_map):
                if d_iso >= day_iso:
                    continue
                cand = _pick_day_policy_candidate(hist_map.get(d_iso), row_map.get(d_iso))
                if cand is not None:
                    u_reason = cand[0].get("unavailable_reason")
                    if u_reason and u_reason not in (_QUARANTINE_UNAVAILABLE_REASON, "risk_policy_facts_missing"):
                        explicit_fail_candidates[d_iso] = (cand[0], cand[2], cand[2])
            if explicit_fail_candidates:
                latest_day = max(explicit_fail_candidates)
                if truncated_through is not None and latest_day < truncated_through:
                    return None, None, None
                return explicit_fail_candidates[latest_day]
            return None, None, None
        return {**stored, "_basis": basis}, prev_obs, prev_obs
    unavail = stored.get("_unavailable") if isinstance(stored.get("_unavailable"), Mapping) else None
    unavail_day = _taipei_date(unavail.get("observed_at")) if unavail else None
    clean = {k: v for k, v in stored.items() if k != "_unavailable"}
    clean["_basis"] = basis
    if resolved_day == day_iso:
        best_day_u: Optional[dict[str, Any]] = None

        def _consider_day_u(cand_u: Any) -> None:
            nonlocal best_day_u
            if not isinstance(cand_u, Mapping):
                return
            u_reason = cand_u.get("reason")
            if not u_reason or u_reason in (_QUARANTINE_UNAVAILABLE_REASON, "risk_policy_facts_missing"):
                return
            u_obs = cand_u.get("observed_at")
            if _taipei_date(u_obs) != day:
                return
            if prev_obs is not None and (u_obs is None or _ts_compare(u_obs, prev_obs) != 1):
                return
            best_day_u = _newer_unavailable(best_day_u, {"reason": u_reason, "observed_at": u_obs})

        if unavail is not None:
            _consider_day_u(unavail)
        if event_failed:
            _consider_day_u({"reason": event_policy.get("unavailable_reason"), "observed_at": event_created_at})
        raw_hist = current.get(POLICY_HISTORY_KEY)
        if isinstance(raw_hist, Mapping) and day_iso in raw_hist:
            clean_h, bad_h = _sanitize_policy_history_entry(raw_hist[day_iso])
            if not bad_h and clean_h is not None:
                if clean_h.get("risk_policy_digest"):
                    _consider_day_u(clean_h.get("_unavailable"))
                elif clean_h.get("unavailable_reason"):
                    _consider_day_u({"reason": clean_h["unavailable_reason"], "observed_at": clean_h.get("_observed_at")})
        row_exact = _same_binding_row_for_day(current, day_iso, rows=source_rows)
        if row_exact is not None:
            if _policy_resolved(row_exact):
                _consider_day_u(row_exact.get("policy_unavailable"))
            elif (
                _policy_unavailable(row_exact)
                and not _is_missing_policy_row(row_exact)
                and not _is_quarantined_pre_upgrade_row(row_exact)
            ):
                _consider_day_u({
                    "reason": row_exact["policy_ref"].get("unavailable_reason"),
                    "observed_at": row_exact.get("_observed_at") or row_exact.get("_policy_observed_at"),
                })
        if best_day_u is not None:
            return {**clean, "_unavailable": best_day_u}, best_day_u.get("observed_at"), prev_obs
        return clean, None, prev_obs
    if unavail_day == day:
        return (
            {"unavailable_reason": unavail.get("reason") or "risk_policy_facts_missing"},
            unavail.get("observed_at"),
            unavail.get("observed_at"),
        )
    if event_failed:
        return {"unavailable_reason": event_policy.get("unavailable_reason")}, None, event_created_at
    raw_hist = current.get(POLICY_HISTORY_KEY)
    if isinstance(raw_hist, Mapping) and day_iso in raw_hist:
        clean_h, bad_h = _sanitize_policy_history_entry(raw_hist[day_iso])
        if (
            not bad_h
            and clean_h is not None
            and not clean_h.get("risk_policy_digest")
            and clean_h.get("unavailable_reason")
        ):
            return (
                {"unavailable_reason": clean_h["unavailable_reason"]},
                clean_h.get("_observed_at"),
                clean_h.get("_observed_at"),
            )
    return clean, None, prev_obs


def _recompute_affected_derived_rows(
    current: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    pool_id: Any,
    policy_day_iso: str,
    policy_obs_at: Any,
    retire_unlabelled: bool,
    binding_start_iso: Optional[str] = None,
    policy_accepted: bool = True,
    event_is_unavail: bool = False,
) -> list[tuple[str, str]]:
    """Bounded recomputation of same-binding derived (rank=1) rows affected by a late policy read.

    Recomputes rows in ``[policy_day_iso, next_proven_day)`` in ascending date order,
    stopping before the next day that has its own proven resolved policy. Never touches
    independent valuations (rank=2), placeholders (rank=0), other bindings, quarantined
    pre-upgrade rows, or a day's own failed policy read.
    """
    pool_str = str(pool_id).strip()
    if not pool_str or not _iso_day_str(policy_day_iso):
        return []
    cur_binding = _current_runtime_binding_id(current)
    cur_binding_marker = {"_runtime_binding_id": cur_binding} if cur_binding else {}
    for r in rows:
        if (
            str(r.get("pool_id") or "").strip() == pool_str
            and r.get("as_of") == policy_day_iso
            and int(r.get("_rank", 0)) >= 1
            and _is_quarantined_pre_upgrade_row(r)
            and not _different_bindings(r, cur_binding_marker, retire_unlabelled=retire_unlabelled)
        ):
            return []

    # Separate resolved vs failed ordering: a later failure on policy_day_iso must not
    # block a late resolved read from updating gap days, while a resolved read >= failure
    # blocks a stale failure.
    if policy_obs_at is not None:
        raw_hist = current.get(POLICY_HISTORY_KEY)
        if isinstance(raw_hist, Mapping) and policy_day_iso in raw_hist:
            clean_h, bad_h = _sanitize_policy_history_entry(raw_hist[policy_day_iso])
            if not bad_h and clean_h is not None:
                h_obs = clean_h.get("_observed_at")
                h_is_resolved = bool(clean_h.get("risk_policy_digest"))
                if h_obs is not None:
                    if not event_is_unavail:
                        if h_is_resolved and _ts_compare(policy_obs_at, h_obs) == -1:
                            return []
                    else:
                        if h_is_resolved and _ts_compare(policy_obs_at, h_obs) != 1:
                            return []
                        if not h_is_resolved and _ts_compare(policy_obs_at, h_obs) == -1:
                            return []
        if _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY)) == policy_day_iso:
            pol_obs = current.get(POLICY_OBSERVED_AT_KEY)
            pol_stored = current.get(POLICY_KEY)
            pol_is_resolved = isinstance(pol_stored, Mapping) and bool(pol_stored.get("risk_policy_digest"))
            if pol_obs is not None:
                if not event_is_unavail:
                    if pol_is_resolved and _ts_compare(policy_obs_at, pol_obs) == -1:
                        return []
                else:
                    if pol_is_resolved and _ts_compare(policy_obs_at, pol_obs) != 1:
                        return []
                    if not pol_is_resolved and _ts_compare(policy_obs_at, pol_obs) == -1:
                        return []
        for r in rows:
            if (
                str(r.get("pool_id") or "").strip() == pool_str
                and r.get("as_of") == policy_day_iso
                and int(r.get("_rank", 0)) >= 1
                and not _different_bindings(r, cur_binding_marker, retire_unlabelled=retire_unlabelled)
            ):
                r_own_resolved = _policy_resolved(r) and not _policy_carried_from_prior_day(r)
                r_pobs = r.get("_policy_observed_at") if r_own_resolved else (r.get("_observed_at") or r.get("_policy_observed_at"))
                if r_pobs is not None:
                    if not event_is_unavail:
                        if r_own_resolved and _ts_compare(policy_obs_at, r_pobs) == -1:
                            return []
                    else:
                        if r_own_resolved and _ts_compare(policy_obs_at, r_pobs) != 1:
                            return []
                        if _policy_unavailable(r) and not _is_missing_policy_row(r) and _ts_compare(policy_obs_at, r_pobs) == -1:
                            return []

    # Earliest day strictly after policy_day_iso with its own proven resolved policy.
    next_proven_candidates: list[str] = []
    resolved_day = _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
    if resolved_day is not None and resolved_day > policy_day_iso:
        next_proven_candidates.append(resolved_day)
    raw_hist = current.get(POLICY_HISTORY_KEY)
    if isinstance(raw_hist, Mapping):
        for k, v in raw_hist.items():
            dk = _iso_day_str(k)
            if dk is None or dk <= policy_day_iso:
                continue
            clean_v, bad_v = _sanitize_policy_history_entry(v)
            if not bad_v and clean_v is not None and clean_v.get("risk_policy_digest"):
                next_proven_candidates.append(dk)
    for r in rows:
        if (
            str(r.get("pool_id") or "").strip() != pool_str
            or int(r.get("_rank", 0)) < 1
            or _different_bindings(r, cur_binding_marker, retire_unlabelled=retire_unlabelled)
        ):
            continue
        r_day = _iso_day_str(r.get("as_of"))
        if r_day is not None and r_day > policy_day_iso and _row_has_own_day_proven_policy(r):
            next_proven_candidates.append(r_day)
    next_proven_day = min(next_proven_candidates) if next_proven_candidates else None

    target_indices: list[tuple[str, int]] = []
    for idx, r in enumerate(rows):
        if str(r.get("pool_id") or "").strip() != pool_str:
            continue
        if int(r.get("_rank", 0)) != 1:
            continue
        if _different_bindings(r, cur_binding_marker, retire_unlabelled=retire_unlabelled):
            continue
        r_ref = r.get("policy_ref")
        if isinstance(r_ref, Mapping) and r_ref.get("unavailable_reason") == "pre_upgrade_row_policy_unverified":
            continue
        r_day = _iso_day_str(r.get("as_of"))
        if r_day is None or r_day < policy_day_iso:
            continue
        if next_proven_day is not None and r_day >= next_proven_day:
            continue
        target_indices.append((r_day, idx))
    target_indices.sort(key=lambda item: item[0])

    recomputed_outcomes: list[tuple[str, str]] = []
    for r_day, idx in target_indices:
        row = rows[idx]
        if r_day == policy_day_iso and not policy_accepted and resolved_day == policy_day_iso:
            continue
        # Protect a row's own same-day failed policy read from being overwritten by an earlier day.
        if r_day > policy_day_iso and _policy_unavailable(row):
            u_reason = row["policy_ref"].get("unavailable_reason")
            r_pobs_day = _taipei_date(row.get("_policy_observed_at") or row.get("_observed_at"))
            if (
                u_reason
                and u_reason != "risk_policy_facts_missing"
                and r_pobs_day is not None
                and r_pobs_day.isoformat() == r_day
            ):
                continue
        if r_day == policy_day_iso:
            eval_rows = rows
        else:
            eval_rows = [x for j, x in enumerate(rows) if j != idx]
        target_pol, target_unavail_at, target_pobs = _idle_policy_facts(
            current,
            date.fromisoformat(r_day),
            rows=eval_rows,
            pool_id=pool_str,
            binding_start_iso=binding_start_iso,
        )
        row_changed = _apply_policy_to_row(row, target_pol)
        new_pobs = _bounded_ladder_text(target_pobs, _MAX_POLICY_OBSERVED_AT_BYTES)
        if new_pobs is not None:
            if row.get("_policy_observed_at") != new_pobs:
                row["_policy_observed_at"] = new_pobs
                row_changed = True
        elif "_policy_observed_at" in row and (
            target_pol is None
            or (isinstance(target_pol, Mapping) and target_pol.get("unavailable_reason") and not target_pol.get("risk_policy_digest"))
        ):
            row.pop("_policy_observed_at", None)
            row_changed = True
        if _policy_unavailable(row) and target_unavail_at is not None:
            if row.get("_observed_at") != target_unavail_at:
                row["_observed_at"] = target_unavail_at
                row_changed = True
        if row_changed:
            recomputed_outcomes.append((r_day, "replaced"))
    return recomputed_outcomes


def _reconcile_rank2_policy_for_day(
    current: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    pool_id: Any,
    day_iso: str,
    retire_unlabelled: bool,
) -> list[tuple[str, str]]:
    """Reconcile a same-binding rank>=2 valuation row against same-day policy state only.

    Independent valuation policies keep their own policy_ref/limits/_policy_observed_at and
    only reconcile ``policy_unavailable``. Borrowed-policy valuations adopt newer same-day
    resolved policy changes (including missing thresholds) without ever borrowing prior days.
    """
    pool_str = str(pool_id).strip()
    if not pool_str or not _iso_day_str(day_iso):
        return []
    cur_binding = _current_runtime_binding_id(current)
    cur_binding_marker = {"_runtime_binding_id": cur_binding} if cur_binding else {}
    target_idx: Optional[int] = None
    for idx, r in enumerate(rows):
        if (
            str(r.get("pool_id") or "").strip() == pool_str
            and r.get("as_of") == day_iso
            and int(r.get("_rank", 0)) >= 2
            and not _is_quarantined_pre_upgrade_row(r)
            and not _different_bindings(r, cur_binding_marker, retire_unlabelled=retire_unlabelled)
        ):
            target_idx = idx
            break
    if target_idx is None:
        return []

    same_day_pol: Optional[dict[str, Any]] = None
    same_day_pobs: Optional[str] = None
    same_day_u: Optional[dict[str, Any]] = None

    def _consider_resolved(pol_map: Mapping[str, Any], obs_at: Any) -> None:
        nonlocal same_day_pol, same_day_pobs
        obs_str = _bounded_ladder_text(obs_at, _MAX_POLICY_OBSERVED_AT_BYTES)
        if same_day_pol is None or (
            obs_str is not None and (same_day_pobs is None or _ts_compare(obs_str, same_day_pobs) == 1)
        ):
            same_day_pol = dict(pol_map)
            same_day_pobs = obs_str

    def _consider_unavail(u_obj: Any) -> None:
        nonlocal same_day_u
        if not isinstance(u_obj, Mapping):
            return
        reason = u_obj.get("reason")
        if not reason or reason == _QUARANTINE_UNAVAILABLE_REASON:
            return
        u_obs = u_obj.get("observed_at")
        u_day = _taipei_date(u_obs)
        if u_day is None or u_day.isoformat() != day_iso:
            return
        same_day_u = _newer_unavailable(same_day_u, {"reason": reason, "observed_at": u_obs})

    if not _is_policy_key_pre_upgrade_unverified(current, pool_str):
        stored = current.get(POLICY_KEY)
        if isinstance(stored, Mapping):
            if stored.get("risk_policy_digest"):
                if _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY)) == day_iso:
                    _consider_resolved(
                        {k: v for k, v in stored.items() if k != "_unavailable"},
                        current.get(POLICY_OBSERVED_AT_KEY),
                    )
                _consider_unavail(stored.get("_unavailable"))
            else:
                reason = stored.get("unavailable_reason")
                if reason and reason != _QUARANTINE_UNAVAILABLE_REASON:
                    p_obs = current.get(POLICY_OBSERVED_AT_KEY)
                    _consider_unavail({"reason": reason, "observed_at": p_obs})

    raw_hist = current.get(POLICY_HISTORY_KEY)
    if isinstance(raw_hist, Mapping) and day_iso in raw_hist:
        clean_h, bad_h = _sanitize_policy_history_entry(raw_hist[day_iso])
        if not bad_h and clean_h is not None:
            if clean_h.get("risk_policy_digest"):
                _consider_resolved(_clean_history_policy(clean_h), clean_h.get("_observed_at"))
                _consider_unavail(clean_h.get("_unavailable"))
            elif clean_h.get("unavailable_reason"):
                _consider_unavail({"reason": clean_h["unavailable_reason"], "observed_at": clean_h.get("_observed_at")})

    row = rows[target_idx]
    if _row_has_own_valuation_policy(row):
        row_pobs = row.get("_policy_observed_at")
        eff_pobs = row_pobs
        if same_day_pobs is not None and (eff_pobs is None or _ts_compare(same_day_pobs, eff_pobs) == 1):
            eff_pobs = same_day_pobs
        kept_u = row.get("policy_unavailable") if isinstance(row.get("policy_unavailable"), Mapping) else None
        cand_u = _newer_unavailable(kept_u, same_day_u)
        if (
            isinstance(cand_u, Mapping)
            and eff_pobs is not None
            and cand_u.get("observed_at") is not None
            and _ts_compare(cand_u.get("observed_at"), eff_pobs) != 1
        ):
            cand_u = None
        if cand_u == kept_u:
            return []
        if cand_u is not None:
            row["policy_unavailable"] = dict(cand_u)
        else:
            row.pop("policy_unavailable", None)
        return [(day_iso, "replaced")]

    if same_day_pol is None:
        return []

    final_u: Optional[dict[str, Any]] = None
    fail_cands: list[Any] = [
        same_day_u,
        row.get("policy_unavailable") if isinstance(row.get("policy_unavailable"), Mapping) else None,
    ]
    if _policy_unavailable(row):
        fail_cands.append({
            "reason": row["policy_ref"]["unavailable_reason"],
            "observed_at": row.get("_observed_at") or row.get("_policy_observed_at") or row.get("valuation_as_of"),
        })
    for fc in fail_cands:
        if not isinstance(fc, Mapping) or not fc.get("reason"):
            continue
        f_obs = fc.get("observed_at")
        if same_day_pobs is not None and f_obs is not None and _ts_compare(f_obs, same_day_pobs) != 1:
            continue
        final_u = _newer_unavailable(final_u, fc)

    target_pol = dict(same_day_pol)
    if final_u is not None:
        target_pol["_unavailable"] = final_u
    else:
        target_pol.pop("_unavailable", None)

    row_changed = _apply_policy_to_row(row, target_pol)
    if same_day_pobs is not None and row.get("_policy_observed_at") != same_day_pobs:
        row["_policy_observed_at"] = same_day_pobs
        row_changed = True
    if _policy_resolved(row) and "_observed_at" in row:
        row.pop("_observed_at", None)
        row_changed = True
    return [(day_iso, "replaced")] if row_changed else []


def _earliest_governed_calendar_day(
    current: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    pool_str: str,
) -> Optional[str]:
    cands: list[str] = []
    tz = ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])
    for obs in current.get("quarter_equity_observations") or ():
        if not isinstance(obs, Mapping) or obs.get("status") != "known":
            continue
        obs_hols, _ = holidays_from_marks(obs.get("mark_refs") or [])
        if obs_hols:
            obs_dt = _parse(obs.get("as_of"))
            if obs_dt is not None:
                cands.append(obs_dt.astimezone(tz).date().isoformat())
    for r in rows:
        if (
            isinstance(r, Mapping)
            and str(r.get("pool_id") or "").strip() == pool_str
            and int(r.get("_rank", 0)) >= 1
            and r.get("calendar_basis") == "governed_calendar_evidence"
        ):
            r_day = _iso_day_str(r.get("as_of"))
            if r_day is not None:
                cands.append(r_day)
    return min(cands) if cands else None


def _read_day(read: Sequence[Any]) -> str:
    return _day_text(read[0]) if isinstance(read[0], str) else ""


@functools.lru_cache(maxsize=_TIME_CACHE_SIZE)
def _day_text(at: str) -> str:
    day = _taipei_date(at)
    return day.isoformat() if day is not None else ""


def _reads_through(journal: Sequence[Sequence[Any]], day_iso: str) -> Sequence[Sequence[Any]]:
    """The journal's reads of ``day_iso`` or earlier: a prefix, since journals are kept in time order."""
    return journal[:bisect.bisect_right(journal, day_iso, key=_read_day)]


def _journal_winner(reads: Sequence[Sequence[Any]]) -> Optional[Sequence[Any]]:
    """The reading the ledger shows after ``reads``, taken in observation order.

    A pure function of the set of reads, so delivery order and redelivery cannot change it: a read
    behind the fill count or revision of an earlier one is refused, otherwise the latest one wins.
    """
    accepted = _journal_accepted(reads)
    return accepted[-1] if accepted else None


def _journal_accepted(reads: Sequence[Sequence[Any]]) -> list[Sequence[Any]]:
    """The reads the ledger's order accepts, in observation order."""
    accepted, top = [], None
    for read in sorted(reads, key=lambda r: (_parse(r[0]), r[1], -1 if r[2] is None else r[2])):
        fills, revision = read[1], read[2]
        if top is not None and (
            fills < top[0]
            or (fills == top[0] and revision is not None and top[1] is not None and revision < top[1])
        ):
            continue
        if top is None or fills > top[0]:
            top = [fills, revision]
        elif revision is not None:
            top[1] = revision
        accepted.append(read)
    return accepted


def _journal_account_read(
    current: dict[str, Any], binding_id: Any, at: Any, fill_count: Any, revision: Any,
    init_cash: float, cash: Optional[float],
) -> None:
    """Retain one account read in the bounded per-binding journal (idempotent).

    ``cash`` is None for a read whose cash is not equity: it orders the ledger but measures nothing.
    """
    seen = _bounded_ladder_text(at, _MAX_POLICY_OBSERVED_AT_BYTES)
    if seen is None or _parse(seen) is None or _ledger_count(fill_count) is None:
        return
    bid = _bounded_ladder_text(str(binding_id or ""), _MAX_LADDER_BINDING_ID_BYTES) or ""
    journal = dict(current.get(ACCOUNT_JOURNAL_KEY) or {})
    read = [seen, fill_count, _ledger_count(revision), init_cash, cash]
    # Of identical readings on one day only the first (it raises the floor) and last (it wins) matter.
    same = [r for r in journal.get(bid) or [] if r[1:] == read[1:] and _read_day(r) == _read_day(read)]
    ends = sorted([*same, read], key=lambda r: _parse(r[0]))
    reads = [r for r in journal.get(bid) or [] if r not in same]
    reads.append(ends[0])
    if ends[-1] != ends[0]:
        reads.append(ends[-1])
    reads.sort(key=lambda r: (_parse(r[0]), r[1], -1 if r[2] is None else r[2], r[3], r[4] is None, r[4] or 0.0))
    excess = len(reads) - _MAX_ACCOUNT_JOURNAL_READS
    if excess > 0:
        # Eviction keeps the evicted reads' highest ledger position, so it never lowers the floor.
        floor = max(reads[: excess + 1], key=lambda r: (r[1], -1 if r[2] is None else r[2]))
        reads = [floor, *reads[excess + 1:]]
    journal[bid] = reads
    for other in sorted(journal, key=lambda b: _parse(journal[b][-1][0]))[:-_MAX_ACCOUNT_JOURNAL_BINDINGS]:
        journal.pop(other)
    current[ACCOUNT_JOURNAL_KEY] = journal


def _journal_live_read(
    current: dict[str, Any], binding_id: Any, at: Any, fill_count: int, revision: Any,
    init_cash: float, cash: Optional[float],
) -> None:
    """Journal a live read without rewriting the journal for each repeat of the held reading.

    ``ACCOUNT_OBSERVED_AT_KEY`` already dates the held reading's latest repeat; it is written to the
    journal when a read that differs from it (or falls on another day) arrives.
    """
    reads = (current.get(ACCOUNT_JOURNAL_KEY) or {}).get(str(binding_id or "")) or []
    pair = _account_pair(current.get(ACCOUNT_KEY))
    order, seen = current.get(ACCOUNT_ORDER_KEY), current.get(ACCOUNT_OBSERVED_AT_KEY)
    if (
        pair is not None and isinstance(order, list) and len(order) == 2
        and _parse(seen) is not None and not current.get(ACCOUNT_UNVERIFIED_KEY)
    ):
        key = [order[0], _ledger_count(order[1]), pair[0]]
        # The journal keeps no amount for a reading that was not an equity: only one of the held
        # reading's own day can be it, never another day's.
        matches = [r for r in reads if r[1:4] == key and r[4] in (pair[1], None)]
        journaled = [r for r in matches if _read_day(r) == _read_day([seen])] or [
            r for r in matches if r[4] is not None
        ]
        if journaled:
            held = journaled[-1][1:]
            if held == [fill_count, _ledger_count(revision), init_cash, cash] and any(
                _read_day(r) == _read_day([at]) and _ts_compare(at, r[0]) == 1 for r in journaled
            ) and _journal_winner(reads)[1:] == held:
                return
            _journal_account_read(current, binding_id, seen, *held)
    _journal_account_read(current, binding_id, at, fill_count, revision, init_cash, cash)


def _journal_verdict(
    journal: Sequence[Sequence[Any]], day_iso: str, pair: Optional[tuple[float, float]], at: Any, order: Any,
    winners: Optional[dict[int, Any]] = None,
) -> Optional[Sequence[Any]]:
    """The journal read that replaces the held reading ``(pair, at, order)`` at ``day_iso``, if any.

    ``winners`` shares one verdict per prefix length between calls on the same unchanged ``journal``.
    """
    reads = _reads_through(journal, day_iso)
    winners = {} if winners is None else winners

    def winner_of() -> Optional[Sequence[Any]]:
        if len(reads) not in winners:
            winners[len(reads)] = _journal_winner(reads)
        return winners[len(reads)]

    if reads and pair is not None and _parse(at) is None:
        winner = winner_of()  # an undated reading cannot be shown newer than a non-equity one
        return winner if winner[4] is None else None
    if not reads or pair is None:
        return None
    # Indexed once per journal: scanning it for every row re-parsed each time millions of times.
    listed = winners.get(-1)
    if listed is None:
        listed = winners[-1] = {(_instant(r[0]), r[3], r[4]) for r in journal}
    instant = _instant(at)
    if instant and any((instant, pair[0], cash) in listed for cash in (pair[1], None)):
        return winner_of()
    # A reading the journal never saw (an older writer's) competes with it instead of being dropped.
    if isinstance(order, list) and len(order) == 2 and _ledger_count(order[0]) is not None:
        held = [at, order[0], order[1], *pair]
        winner = _journal_winner([*reads, held])
        return None if winner is held else winner
    winner = winner_of()
    return None if winner is None or _ts_compare(at, winner[0]) == 1 else winner


def _seed_closed_days(current: dict[str, Any], rows: list[dict[str, Any]], pool_str: str) -> list[str]:
    """Give every day with a post-close account read its row, so no path leaves it out of the window.

    A redelivery would otherwise add the row for a read that measured nothing or that the ledger refused.
    """
    holidays = {date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []}
    held = {
        str(r.get("as_of") or "") for r in rows
        if str(r.get("pool_id") or "").strip() == pool_str and int(r.get("_rank", 0)) >= 1
    }
    seeded: list[str] = []
    for bid, reads in sorted((current.get(ACCOUNT_JOURNAL_KEY) or {}).items()):
        closed = {
            day for day, read in ((_taipei_day_after_close(r[0]), r) for r in reads)
            if day is not None and day.isoformat() == _read_day(read) and is_trading_day(day, holidays)
        }
        for day in sorted(closed):
            day_iso = day.isoformat()
            if day_iso in held:
                continue
            accepted = _journal_accepted(_reads_through(reads, day_iso))
            # Before the ledger's first equity there is no window yet for the day to be missing from.
            if all(r[4] is None for r in accepted):
                continue
            if len(held) >= RETENTION_TRADING_DAYS and day_iso < min(held):
                _mark_ladder_history_truncated(current, pool_str)  # beyond the cap, not missing
                continue
            winner = accepted[-1]
            policy, _, observed = _idle_policy_facts(current, day, rows=rows, pool_id=pool_str)
            row, _ = build_idle_base(
                day=day,
                # A day that measured nothing is seeded with a placeholder the journal verdict replaces.
                valuation=dict.fromkeys(("initial_cash", "cash", "equity"), 1.0) if winner[4] is None
                else {"initial_cash": winner[3], "cash": winner[4], "equity": winner[4]},
                metadata={} if policy is None else {"risk_policy_facts": policy},
                pool_id=pool_str, binding=current.get("persona_capital_binding_id"), holidays=holidays,
                never_filled=False,
                calendar_basis="governed_calendar_evidence" if holidays else "weekday_default_no_evidence",
            )
            if row is None:
                continue
            row.update({"_rank": 1, "revision": 1, "_runtime_binding_id": bid})
            if winner[4] is None:
                row[_NON_EQUITY_REFUSAL] = True
            else:
                row.update({"_measurement_observed_at": winner[0], "_measurement_order": [winner[1], winner[2]]})
            if observed is not None:
                row["_policy_observed_at"] = observed
            rows[:] = [
                r for r in rows
                if str(r.get("pool_id") or "").strip() != pool_str or r.get("as_of") != day_iso
            ] + [row]
            held.add(day_iso)
            seeded.append(day_iso)
    return seeded


def _apply_account_journal(current: dict[str, Any], rows: list[dict[str, Any]], pool_str: str) -> list[str]:
    """Show the journal's verdict on every proven ledger row and on ``ACCOUNT_KEY``; return changed days."""
    journal = current.get(ACCOUNT_JOURNAL_KEY) or {}
    cur_binding = str(_current_runtime_binding_id(current) or "")
    changed: list[str] = []
    changed.extend(_seed_closed_days(current, rows, pool_str))
    days = sorted(str(r.get("as_of") or "") for r in rows if str(r.get("pool_id") or "").strip() == pool_str)
    if len(days) > RETENTION_TRADING_DAYS:
        dropped = set(days[:-RETENTION_TRADING_DAYS])
        rows[:] = [
            r for r in rows
            if str(r.get("pool_id") or "").strip() != pool_str or str(r.get("as_of") or "") not in dropped
        ]
        changed = [day for day in changed if day not in dropped]
        _mark_ladder_history_truncated(current, pool_str)
    winners: dict[str, dict[int, Any]] = {}  # the journal does not change during this pass
    for row in rows:
        basis = row.get("equity_basis")
        if (
            str(row.get("pool_id") or "").strip() != pool_str
            or int(row.get("_rank", 0)) != 1
            or basis not in ("flat_cash_ledger", "flat_never_filled_initial_cash")
        ):
            continue
        day_iso = str(row.get("as_of") or "")
        bid = str(row.get("_runtime_binding_id") or cur_binding)
        reads = journal.get(bid) or []
        if basis == "flat_never_filled_initial_cash":
            winner = _journal_winner(_reads_through(reads, day_iso))
            if winner is None or winner[1] <= 0:
                continue
            # The ledger had filled by this day, so the initial cash is not evidence of it.
            row["equity_basis"] = "flat_cash_ledger"
            changed.append(day_iso)
        if row.get(_NON_EQUITY_REFUSAL):
            # The amounts shown were never this day's equity, so they do not compete with the journal.
            read = _journal_winner(_reads_through(reads, day_iso))
            if read is None:
                continue
        else:
            read = _journal_verdict(
                reads, day_iso, _account_pair(row),
                row.get("_measurement_observed_at"), row.get("_measurement_order"),
                winners.setdefault(bid, {}),
            )
        if read is not None and read[4] is None:
            # The ledger's reading of this day is not an equity: nothing measures the day.
            # Show the last equity the ledger had, never the cash of the reading that is not one.
            last = next((
                r for r in reversed(_journal_accepted(_reads_through(reads, day_iso)))
                if r[4] is not None
            ), None)
            amounts = dict.fromkeys(("initial_cash", "cash", "equity"))
            if last is not None:
                amounts = {"initial_cash": last[3], "cash": last[4], "equity": last[4]}
            updates = {
                **amounts, "valuation_as_of": None, "measurement_unverified": MEASUREMENT_UNVERIFIED,
                "_peak_equity_candidate": amounts["equity"], _NON_EQUITY_REFUSAL: True,
            }
            row.pop(_PRECLOSE_REFUSAL, None)
            if any(row.get(k) != v for k, v in updates.items()):
                row.update(updates)
                changed.append(day_iso)
            continue
        if row.pop(_NON_EQUITY_REFUSAL, None):  # a later reading measures the day again
            row.pop("measurement_unverified", None)
            row.pop("_peak_equity_candidate", None)
            changed.append(day_iso)
        if row.get("measurement_unverified") and not row.get(_PRECLOSE_REFUSAL):
            # A day the ledger last read before its close stays refused, and shows that read's amounts
            # in place of another journaled one. An amount the journal never saw stays shown.
            if not any((r[3], r[4]) == _account_pair(row) for r in reads):
                continue
            read = _journal_winner(_reads_through(reads, day_iso))
            closed = None if read is None else _taipei_day_after_close(read[0])
            if (
                read is None or read[4] is None or _read_day(read) != day_iso
                or (closed is not None and closed.isoformat() == day_iso)
            ):
                continue
            high = max(
                value for value in (_finite(row.get("_peak_equity_candidate")), _finite(row.get("equity")), read[4])
                if value is not None
            )
            row["_peak_equity_candidate"] = high
        if read is None:
            continue
        source = {"_measurement_observed_at": read[0], "_measurement_order": [read[1], read[2]]}
        if _account_pair(row) != (read[3], read[4]):
            source.update(initial_cash=read[3], cash=read[4], equity=read[4], valuation_as_of=None)
        if any(row.get(k) != v for k, v in source.items()):
            row.update(source)
            changed.append(day_iso)
    for row in rows:
        high = _finite(row.get("_peak_equity_candidate"))
        if high is None or str(row.get("pool_id") or "").strip() != pool_str or row.get(_REFUSED_PEAK) == high:
            continue
        # A peak bound the journal read may be one the ledger never showed; one it never read is an
        # account-only reading and stands.
        day_iso = str(row.get("as_of") or "")
        reads = journal.get(str(row.get("_runtime_binding_id") or cur_binding)) or []
        if any(r[4] == high for r in _reads_through(reads, day_iso)):
            row[_REFUSED_PEAK] = high
            changed.append(day_iso)
    account = current.get(ACCOUNT_KEY)
    if isinstance(account, Mapping) and not current.get(ACCOUNT_UNVERIFIED_KEY):
        read = _journal_verdict(
            journal.get(cur_binding) or [], "9999-12-31", _account_pair(account),
            current.get(ACCOUNT_OBSERVED_AT_KEY), current.get(ACCOUNT_ORDER_KEY),
        )
        if (
            read is not None and read[4] is not None
            and (_account_pair(account), account.get("fill_count")) != ((read[3], read[4]), read[1])
        ):
            current[ACCOUNT_KEY] = {
                "initial_cash": read[3], "cash": read[4], "fill_count": read[1], "as_of": _read_day(read),
            }
            current[ACCOUNT_OBSERVED_AT_KEY] = read[0]
            current[ACCOUNT_ORDER_KEY] = [read[1], read[2]]
    return changed


def _prune_unvalued(rows: list[dict[str, Any]], pool_str: str) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Drop rows without an equity up to the pool's last valued day; return that day if any was dropped."""
    last_valued = max(
        (r["as_of"] for r in rows if r["pool_id"] == pool_str and r.get("equity") is not None), default=None
    )
    if last_valued is None:
        return rows, None
    kept = [r for r in rows if r["pool_id"] != pool_str or r.get("equity") is not None or r["as_of"] > last_valued]
    return kept, last_valued if len(kept) != len(rows) else None


def apply_event(current: dict[str, Any], event: Mapping[str, Any], *, observation: Optional[Mapping[str, Any]],
                metadata: Mapping[str, Any]) -> None:
    """Fold one event into the summary's snapshot rows. Never raises into the projection path."""
    try:
        _apply_event(current, event, observation=observation, metadata=metadata)
    except Exception as exc:  # noqa: BLE001 - measurement must never break telemetry ingest
        current["pool_risk_snapshot_error"] = type(exc).__name__


def _apply_event(current, event, *, observation, metadata) -> None:
    if str(current.get("deployment_stage") or "").lower() != "paper":
        return
    # Marked before anything asks whose summary this is; an older writer's already carries the mark.
    current.setdefault(HEARTBEAT_SEEN_KEY, "")
    _drop_unbounded_account(current)
    pool_id = current.get("capital_pool_id")
    runtime_binding_id = _current_runtime_binding_id(current)
    bounded_binding_id = (
        _bounded_ladder_text(runtime_binding_id, _MAX_LADDER_BINDING_ID_BYTES)
        if runtime_binding_id
        else None
    )
    had_pool_evidence = False
    if pool_id:
        pool_str = str(pool_id).strip()
        raw_ev_store = current.get(LADDER_EVIDENCE_KEY)
        had_pool_evidence = isinstance(raw_ev_store, Mapping) and pool_str in raw_ev_store
        if not had_pool_evidence and _has_pre_upgrade_state(current, pool_str):
            preserve_stored_policy_evidence(current, pool_id=pool_str)
            raw_ev_store = current.get(LADDER_EVIDENCE_KEY)
            had_pool_evidence = isinstance(raw_ev_store, Mapping) and pool_str in raw_ev_store
        if _is_policy_key_pre_upgrade_unverified(current, pool_str):
            preserve_stored_policy_evidence(current, pool_id=pool_str)
            _quarantine_pre_upgrade_policy_key(current, pool_str, include_latest_event_at=False)
        if not had_pool_evidence and NAMED_EVENTS_KEY in current:
            # The older writer kept no ladder evidence for what it named: the history stays unproven.
            p_str, ev_store, ev_entry, _ = _ladder_evidence_entry(current, pool_id)
            if p_str is not None:
                ev_entry["pre_upgrade_unverified"] = True
                _save_ladder_evidence(current, ev_store, p_str, ev_entry)
                had_pool_evidence = True
        raw_meta_policy = (metadata or {}).get("risk_policy_facts")
        if isinstance(raw_meta_policy, Mapping):
            _record_ladder_evidence(
                current, pool_id, raw_meta_policy, event.get("created_at"), binding_id=runtime_binding_id
            )
            raw_ev_store = current.get(LADDER_EVIDENCE_KEY)
            had_pool_evidence = isinstance(raw_ev_store, Mapping) and pool_str in raw_ev_store
        elif had_pool_evidence:
            p_str, ev_store, ev_entry, ev_existed = _ladder_evidence_entry(current, pool_id)
            if p_str is not None and (_track_ladder_binding(ev_entry, runtime_binding_id) or not ev_existed):
                _save_ladder_evidence(current, ev_store, p_str, ev_entry)
    binding = current.get("persona_capital_binding_id")
    rows: list[dict[str, Any]] = [dict(r) for r in current.get(ROWS_KEY) or []]
    holidays = {date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []}
    holidays_before = set(holidays)
    prior_read_at = {(str(r.get("pool_id") or "").strip(), r.get("as_of")): r.get("_measurement_observed_at") for r in rows}
    outcomes: list[tuple[str, str]] = []
    if pool_id and _is_summary_pre_upgrade_unverified(current, pool_str):
        for r in rows:
            if str(r.get("pool_id") or "").strip() != pool_str:
                continue
            if _is_unverified_pre_upgrade_row(r, is_pre_upgrade=True):
                r.setdefault(_PRE_QUARANTINE_KEY, _bounded_claim(r))
                if _apply_policy_to_row(r, {"unavailable_reason": _QUARANTINE_UNAVAILABLE_REASON}):
                    outcomes.append((r["as_of"], "quarantined"))
        _quarantine_pre_upgrade_policy_key(current, pool_str, include_latest_event_at=False)
    event_type = str(event.get("event_type") or "")
    policy_accepted = True

    out_of_order = account_is_event = not_equity = False
    event_order: list[Any] = []
    event_acc: Optional[dict[str, Any]] = None
    if event_type == "heartbeat":
        current[HEARTBEAT_SEEN_KEY] = _bounded_ladder_text(
            str(event.get("event_id") or ""), _MAX_LADDER_BINDING_ID_BYTES) or ""
    if event_type in ("runtime_state_snapshot", "heartbeat"):
        raw_account = metadata.get("account_facts")
        if isinstance(raw_account, Mapping):
            init_cash = _finite(raw_account.get("initial_cash"))
            cash = _finite(raw_account.get("cash"))
            fc = _ledger_count(raw_account.get("fill_count"))
            if _unbounded_counters(raw_account):
                # Refused, not stored: the account in hand can no longer be shown to be the newest.
                fc = None
                # Rows are refused one by one against its time; an undatable read doubts the account.
                _note_unbounded_read(current, event.get("created_at"))
                if _taipei_date(event.get("created_at")) is None:
                    current[ACCOUNT_UNVERIFIED_KEY] = True
            not_equity = _cash_is_not_equity(raw_account)  # orders the ledger but measures no day
            if init_cash is not None and init_cash > 0 and cash is not None and fc is not None:
                event_day = _taipei_date(event.get("created_at"))
                event_day_iso = event_day.isoformat() if event_day else None
                event_acc = {
                    "initial_cash": init_cash,
                    "cash": cash,
                    "fill_count": fc,
                }
                if event_day_iso:
                    event_acc["as_of"] = event_day_iso
                raw_rev = raw_account.get("ledger_revision")
                inc_rev = raw_rev if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) else None
                prev_acc = current.get(ACCOUNT_KEY) if isinstance(current.get(ACCOUNT_KEY), Mapping) else None
                prev_fc = prev_acc.get("fill_count") if prev_acc is not None else None
                prev_obs_at = current.get(ACCOUNT_OBSERVED_AT_KEY)
                prev_rev: Optional[int] = None
                kept_order = current.get(ACCOUNT_ORDER_KEY)
                kept = isinstance(kept_order, list) and len(kept_order) == 2 and kept_order[0] == prev_fc
                if kept:
                    prev_rev = kept_order[1]
                ledger_book = current.get("ledger_book")
                if prev_rev is None and isinstance(ledger_book, Mapping) and prev_fc is not None:
                    lb_facts = ledger_book.get("account_facts")
                    if isinstance(lb_facts, Mapping) and lb_facts.get("fill_count") == prev_fc:
                        lb_rev = ledger_book.get("revision")
                        # The book may already hold this very event; that says nothing about the previous one.
                        own_book = ledger_book.get("event_time") == event.get("created_at") and lb_rev == inc_rev
                        # A kept order without a revision is the reading's own; the book's is not.
                        if not kept and _ledger_count(lb_rev) is not None and not own_book:
                            prev_rev = lb_rev
                        if prev_obs_at is None:
                            prev_obs_at = ledger_book.get("event_time")
                _journal_live_read(
                    current, bounded_binding_id, event.get("created_at"), fc, inc_rev, init_cash,
                    None if not_equity else cash,
                )
                floor = current.get(ACCOUNT_REVISION_FLOOR_KEY)
                if floor and floor[3] != bounded_binding_id:
                    floor = None  # another binding numbers its own ledger
                # The floor keeps one reading; earlier days' rows still date a redelivery it cannot.
                below_floor = _below_revision_floor(floor, fc, inc_rev, event.get("created_at")) or any(
                    r.get("equity_basis") == "flat_cash_ledger"
                    and r.get("_runtime_binding_id") in (None, bounded_binding_id)
                    and isinstance(r.get("_measurement_order"), list)
                    and _below_revision_floor(
                        [*r["_measurement_order"], r.get("_measurement_observed_at")],
                        fc, inc_rev, event.get("created_at"),
                    )
                    for r in current.get(ROWS_KEY) or []
                )
                raised = _raised_revision_floor(floor, fc, inc_rev, event.get("created_at"))
                if raised:
                    current[ACCOUNT_REVISION_FLOOR_KEY] = [*raised[:3], bounded_binding_id]
                new_acc, new_obs, new_rev, accepted = _merge_account_facts_state(
                    prev_acc,
                    prev_obs_at,
                    prev_rev,
                    init_cash=init_cash,
                    cash=cash,
                    fc=fc,
                    event_day_iso=event_day_iso,
                    event_created_at=event.get("created_at"),
                    incoming_rev=inc_rev,
                    below_floor=below_floor,
                )
                current[ACCOUNT_KEY] = new_acc
                if new_obs is not None:
                    current[ACCOUNT_OBSERVED_AT_KEY] = new_obs
                event_order = [fc, inc_rev]
                event_text = _bounded_ladder_text(event.get("created_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
                account_is_event = accepted and new_obs == event_text
                if accepted:
                    current[ACCOUNT_ORDER_KEY] = [new_acc["fill_count"], new_rev]
                refused_at = _unbounded_read_bound(current)
                if account_is_event and (refused_at is None or _ts_compare(event_text, refused_at) == 1):
                    current.pop(ACCOUNT_UNVERIFIED_KEY, None)
                # Read after the kept reading yet behind it in the ledger's order: the ledger refuses it.
                out_of_order = (
                    not account_is_event
                    and (
                        below_floor
                        or (
                            _ts_compare(event_text, prev_obs_at) == 1
                            and _ledger_order_older(
                                event_order, current.get(ACCOUNT_ORDER_KEY) or [prev_fc, prev_rev]
                            )
                        )
                    )
                )
        raw_policy = metadata.get("risk_policy_facts")
        if isinstance(raw_policy, Mapping) and (
            raw_policy.get("risk_policy_digest") or raw_policy.get("unavailable_reason")
        ):
            basis_name = "runtime_state_snapshot" if event_type == "runtime_state_snapshot" else "last_valuation_event"
            policy_accepted = _store_policy(current, raw_policy, basis_name, event.get("created_at"))

    refused_read = out_of_order
    if event_acc is not None and pool_id and not refused_read:
        # A redelivery arrives after newer state: judge it against the reading its own day already shows.
        shown, shown_at = _account_from_rows(
            rows, str(pool_id), event_acc.get("as_of") or "", bounded_binding_id, event_acc["fill_count"]
        )
        refused_read = bool(
            shown and shown.get("_order")
            and _ts_compare(event.get("created_at"), shown_at) == 1
            and _ledger_order_older(event_order, shown["_order"])
        )
    preclose_read = event_acc is not None and not refused_read and bool(pool_id) and event_acc["fill_count"] > 0 and _remember_preclose_read(
        current, event.get("created_at"), {**event_acc, "ledger_revision": event_order[1]}, holidays
    )

    retire_unlabelled = bool(current.get("_retired_binding_ids"))
    retired_bindings = {
        str(v).strip()
        for v in (current.get("_retired_binding_ids") or ())
        if isinstance(v, str) and v.strip()
    }
    if (event_type == "pnl_snapshot" and observation and observation.get("status") == "known"):
        new_holidays, _ = holidays_from_marks(observation.get("mark_refs") or [])
        if new_holidays and pool_id:
            hol_day_cands: list[str] = []
            ev_day_h = _taipei_date(event.get("created_at"))
            if ev_day_h is not None:
                hol_day_cands.append(ev_day_h.isoformat())
            val_dt_h = _parse(observation.get("as_of"))
            if val_dt_h is not None:
                hol_day_cands.append(val_dt_h.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date().isoformat())
            if hol_day_cands:
                val_day_iso = min(hol_day_cands)
                for r in rows:
                    if (
                        str(r.get("pool_id") or "").strip() == str(pool_id).strip()
                        and int(r.get("_rank", 0)) == 1
                        and isinstance(r.get("as_of"), str)
                        and r["as_of"] >= val_day_iso
                        and r.get("calendar_basis") == "weekday_default_no_evidence"
                    ):
                        r["calendar_basis"] = "governed_calendar_evidence"
                        outcomes.append((r["as_of"], "replaced"))
        holidays |= new_holidays
        facts = metadata.get("risk_policy_facts")
        if isinstance(facts, Mapping) and (facts.get("risk_policy_digest") or facts.get("unavailable_reason")):
            policy_accepted = _store_policy(current, facts, "last_valuation_event", event.get("created_at"))
        base, reason = build_base(valuation=observation, metadata=metadata, pool_id=pool_id,
                                  binding=binding, event_created_at=event.get("created_at"))
        if base is not None:
            if bounded_binding_id is not None:
                base["_runtime_binding_id"] = bounded_binding_id
            pol_obs = _bounded_ladder_text(event.get("created_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
            has_val_pol = isinstance(facts, Mapping) and (
                bool(facts.get("risk_policy_digest")) or bool(facts.get("unavailable_reason"))
            )
            if has_val_pol and pol_obs is not None:
                base["_policy_observed_at"] = pol_obs
            # If a same-binding rank=1 row on this day carries a strictly newer policy change
            # (e.g. reverse arrival: d0 07Z idle missing, then d0 06Z valuation .05), preserve
            # that later policy change in POLICY_HISTORY_KEY before rank=2 replaces the row.
            existing_same_day = _same_binding_row_for_day(
                current,
                base["as_of"],
                rows=rows,
                allow_unlabelled=not retire_unlabelled,
            )
            if (
                existing_same_day is not None
                and (
                    int(existing_same_day.get("_rank", 0)) == 1
                    or (
                        int(existing_same_day.get("_rank", 0)) >= 2
                        and not _row_has_own_valuation_policy(existing_same_day)
                    )
                )
                and not _is_quarantined_pre_upgrade_row(existing_same_day)
                and not _different_bindings(existing_same_day, base, retire_unlabelled=retire_unlabelled)
            ):
                ex_pobs = existing_same_day.get("_policy_observed_at")
                if ex_pobs is not None and (
                    base.get("_policy_observed_at") is None
                    or _ts_compare(ex_pobs, base.get("_policy_observed_at")) == 1
                ):
                    ex_pol = _target_policy_from_row(existing_same_day)
                    if ex_pol is not None:
                        ex_basis = str((existing_same_day.get("policy_ref") or {}).get("basis") or "last_valuation_event")
                        _record_policy_history_entry(
                            current, base["as_of"], ex_pol, ex_basis, ex_pobs
                        )
            skip_refused_same_day = False
            if (
                not policy_accepted
                and base["as_of"] == _iso_day_str(current.get(POLICY_RESOLVED_DAY_KEY))
                and any(
                    r.get("as_of") == base["as_of"]
                    and r.get("pool_id") == base["pool_id"]
                    and int(r.get("_rank", 0)) >= 2
                    and not _different_bindings(r, base, retire_unlabelled=retire_unlabelled)
                    and r.get("valuation_as_of") == base.get("valuation_as_of")
                    and r.get("_policy_observed_at") is None
                    for r in rows
                )
            ):
                skip_refused_same_day = True
            if not skip_refused_same_day:
                rows, outcome = upsert(
                    rows,
                    base,
                    rank=2,
                    observed_at=event.get("created_at"),
                    retire_unlabelled=retire_unlabelled,
                    retired_bindings=retired_bindings,
                )
                if outcome in ("inserted", "replaced"):
                    outcomes.append((base["as_of"], outcome))
                r2_reconciled = _reconcile_rank2_policy_for_day(
                    current,
                    rows,
                    pool_id=pool_id,
                    day_iso=base["as_of"],
                    retire_unlabelled=retire_unlabelled,
                )
                if r2_reconciled:
                    outcomes.extend(r2_reconciled)
        else:
            current["pool_risk_snapshot_last_skip"] = reason

    day = _taipei_day_after_close(event.get("created_at"))
    idle_policy_obs_at: Any = None
    has_rank2 = (
        day is not None
        and bool(pool_id)
        and any(
            r["as_of"] == day.isoformat() and r["pool_id"] == str(pool_id) and r.get("_rank", 0) >= 2
            for r in rows
        )
    )
    if day is not None and pool_id and is_trading_day(day, holidays) and (
        not has_rank2 or event_type in ("runtime_state_snapshot", "heartbeat")
    ):
        known = [o for o in current.get("quarter_equity_observations") or [] if o.get("status") == "known"]
        valuation = known[-1] if known else None
        account = current.get(ACCOUNT_KEY) if isinstance(current.get(ACCOUNT_KEY), Mapping) else None
        own_read_closes = False
        if event_acc is not None and not not_equity:
            reads = (current.get(ACCOUNT_JOURNAL_KEY) or {}).get(str(bounded_binding_id or "")) or []
            if reads and _journal_winner(reads)[4] is None:
                account = None  # the held amount is not an equity; this read still closes its own day
                own_read_closes = True
        raw_event_policy = (metadata or {}).get("risk_policy_facts")
        explicit_start_dt = _parse(
            current.get("_binding_effective_at")
            or (metadata or {}).get("runtime_binding_effective_at")
            or (metadata or {}).get("binding_effective_at")
        )
        explicit_start_iso = (
            explicit_start_dt.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date().isoformat()
            if explicit_start_dt is not None
            else None
        )
        idle_policy, idle_unavail_at, idle_policy_obs_at = _idle_policy_facts(
            current,
            day,
            event_policy=raw_event_policy,
            event_type=event_type,
            event_created_at=event.get("created_at"),
            rows=rows,
            pool_id=pool_id,
            binding_start_iso=explicit_start_iso,
        )
        idle_meta = dict(metadata or {})
        if idle_policy is not None:
            # Heartbeats carry no policy. The limits in force are the last bound policy a valuation or
            # runtime_state_snapshot stamped; the row says so rather than presenting it as stamped at this close.
            idle_meta["risk_policy_facts"] = idle_policy
        elif "risk_policy_facts" in idle_meta and not (
            isinstance(raw_event_policy, Mapping) and raw_event_policy.get("risk_policy_digest")
        ):
            idle_meta.pop("risk_policy_facts", None)
        raw_lfc = current.get("ledger_fill_count")
        acc_fc = account.get("fill_count") if account is not None else None
        fill_counts = [
            c for c in (raw_lfc, acc_fc)
            if isinstance(c, int) and not isinstance(c, bool) and c >= 0
        ]
        effective_lfc = max(fill_counts) if fill_counts else None
        executed_fills = int(current.get("executed_trade_count") or 0)
        never_filled = (
            executed_fills == 0
            and (effective_lfc == 0 or (effective_lfc is None and valuation is not None))
        )
        if current.get("positions_status") == "unavailable":
            flat = False
        elif isinstance(current.get("positions"), list):
            flat = current.get("position_count") == 0 and len(current["positions"]) == 0
        else:
            # No published book and no rows: never decide that the account is flat.
            flat = False

        # The book may already list positions bought after this read; the journal judges the row it writes.
        flat = flat or own_read_closes

        idle_valuation: Optional[dict[str, Any]] = None
        idle_meas_obs_at: Any = None
        idle_unverified: Optional[Mapping[str, Any]] = None
        idle_order: Optional[Sequence[Any]] = None
        acc_order: Optional[Sequence[Any]] = None
        if flat:
            if never_filled:
                init_cash = _finite((account or {}).get("initial_cash"))
                if init_cash is None or init_cash <= 0:
                    init_cash = _finite((valuation or {}).get("initial_cash"))
                if init_cash is not None and init_cash > 0:
                    idle_valuation = {
                        **(valuation or {}),
                        "initial_cash": init_cash,
                        "cash": init_cash,
                        "equity": init_cash,
                    }
                    idle_meas_obs_at = event.get("created_at")
            else:
                val_as_of = _parse(valuation.get("as_of")) if valuation else None
                val_day = val_as_of.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date() if val_as_of else None
                usable_val = valuation if (valuation is not None and (val_day is None or val_day <= day)) else None
                acc_day = (
                    date.fromisoformat(account["as_of"])
                    if (account and isinstance(account.get("as_of"), str) and account["as_of"])
                    else None
                )
                usable_acc = account if (account is not None and (acc_day is None or acc_day <= day)) else None
                acc_meas_obs: Any = None
                # An equal value seen on both sides of this day dates ACCOUNT_KEY back to the earlier
                # one; its observation time still says it was read after this day.
                observed_day = _taipei_date(current.get(ACCOUNT_OBSERVED_AT_KEY))
                if (
                    event_acc is not None
                    and event_acc.get("as_of") == day.isoformat()
                    and observed_day is not None
                    and observed_day > day
                    and account is not None
                    and event_acc["fill_count"] >= account.get("fill_count", 0)
                ):
                    usable_acc = None
                if usable_val is None and usable_acc is None and event_acc is None and account is not None:
                    # The account in hand was read after this day; this day's event still closes on the
                    # newest reading measured at or before it.
                    usable_acc, acc_meas_obs = _account_from_rows(
                        rows, str(pool_id), day.isoformat(), bounded_binding_id, account["fill_count"]
                    )
                if usable_acc is not None and event_acc is None and observed_day is not None and observed_day > day:
                    # Observed after this day: date the value by when it was first seen, and prefer what an
                    # earlier closing row measured over a value only seen before this day.
                    first_seen = usable_acc.get("as_of") or day.isoformat()
                    acc_meas_obs = f"{first_seen}T00:00:00+08:00"
                    if first_seen < day.isoformat():
                        prior_acc, prior_obs = _account_from_rows(
                            rows, str(pool_id), day.isoformat(), bounded_binding_id, usable_acc["fill_count"]
                        )
                        if prior_acc is not None:
                            usable_acc, acc_meas_obs = prior_acc, prior_obs
                if usable_acc is None and event_acc is not None and event_acc.get("as_of") == day.isoformat():
                    usable_acc = event_acc
                    acc_meas_obs = event.get("created_at")
                    acc_order = event_order
                elif usable_acc is not None and acc_meas_obs is None:
                    acc_meas_obs = current.get(ACCOUNT_OBSERVED_AT_KEY) or event.get("created_at")
                if usable_acc is not None and usable_acc is event_acc:
                    # A late or redelivered read never regresses the day's row: the row keeps a reading that
                    # is later in the ledger's order, or, unordered, one observed no earlier than this one.
                    held_row, held_at = _account_from_rows(
                        [r for r in rows if r.get("as_of") == day.isoformat()
                         and r.get("equity_basis") == "flat_cash_ledger"],
                        str(pool_id), day.isoformat(), bounded_binding_id, event_acc["fill_count"],
                    )
                    held_order = (held_row or {}).get("_order")
                    if held_row is not None and not (
                        held_order is not None and _ledger_order_older(held_order, event_order)
                    ) and (
                        (held_order is not None and _ledger_order_older(event_order, held_order))
                        or _ts_compare(event.get("created_at"), held_at) != 1
                    ):
                        usable_acc, acc_meas_obs = held_row, held_at
                        acc_order = held_order
                if usable_acc is not event_acc or event_acc is None or refused_read:
                    # An event that brings no reading (none, or one the ledger refuses) never
                    # re-measures a day, least of all from reads taken after it.
                    held_row, held_at = _account_from_rows(
                        [r for r in rows if r.get("as_of") == day.isoformat()
                         and r.get("equity_basis") == "flat_cash_ledger"],
                        str(pool_id), day.isoformat(), bounded_binding_id,
                        (usable_acc or account or {}).get("fill_count", 0),
                    )
                    if held_row is not None and (
                        refused_read
                        or _ts_compare(current.get(ACCOUNT_OBSERVED_AT_KEY), event.get("created_at")) == 1
                        or _ts_compare(held_at, event.get("created_at")) == 1
                    ):
                        usable_val, usable_acc, acc_meas_obs = None, held_row, held_at
                        acc_order = held_row.get("_order")
                held = current.get(PRECLOSE_READS_KEY) or {}
                held_day = max((d for d in held if d <= day.isoformat() and "cash" in held[d]), default=None)
                if held_day is not None:
                    # A pre-close read newer than the chosen one is this close's reading, even when
                    # a later day's read has since replaced it in ACCOUNT_KEY.
                    read = held[held_day]
                    read_order = [read["fill_count"], read.get("ledger_revision")]
                    chosen_order = (
                        current.get(ACCOUNT_ORDER_KEY) if usable_acc is account
                        else acc_order or (usable_acc or {}).get("_order")
                    )
                    if usable_acc is None or (
                        read["fill_count"] >= usable_acc.get("fill_count", 0)
                        and _compare_readings(
                            read_order, _preclose_read_at(current, held_day), chosen_order, acc_meas_obs
                        ) == 1
                    ):
                        usable_acc = {k: read[k] for k in ("initial_cash", "cash", "fill_count")}
                        acc_order = read_order
                        acc_meas_obs = _preclose_read_at(current, held_day)
                if usable_val is not None or usable_acc is not None:
                    cand: dict[str, Any] = dict(usable_val or {})
                    if usable_acc is not None:
                        val_fc = usable_val.get("fill_count") if isinstance(usable_val, Mapping) else None
                        if usable_val is None or not isinstance(val_fc, int) or usable_acc["fill_count"] >= val_fc:
                            cand.pop("as_of", None)
                            cand["initial_cash"] = usable_acc["initial_cash"]
                            cand["cash"] = usable_acc["cash"]
                            cand["equity"] = usable_acc["cash"]
                            idle_meas_obs_at = acc_meas_obs
                            if usable_acc is account:
                                idle_order = current.get(ACCOUNT_ORDER_KEY)
                            else:
                                idle_order = acc_order or usable_acc.get("_order")
                            if usable_acc.get("measurement_unverified"):
                                idle_unverified = usable_acc
                            elif usable_acc is account and current.get(ACCOUNT_UNVERIFIED_KEY):
                                idle_unverified = {}
                        elif usable_val is not None:
                            idle_meas_obs_at = usable_val.get("as_of") or event.get("created_at")
                    elif usable_val is not None:
                        idle_meas_obs_at = usable_val.get("as_of") or event.get("created_at")
                    if _finite(cand.get("equity")) is not None and _finite(cand.get("equity")) > 0:
                        idle_valuation = cand

        earliest_cal_day = _earliest_governed_calendar_day(current, rows, str(pool_id).strip())

        def _day_cal_basis(d_iso: str) -> str:
            if holidays and (earliest_cal_day is None or d_iso >= earliest_cal_day):
                return "governed_calendar_evidence"
            return "weekday_default_no_evidence"

        if flat and (idle_valuation is not None):
            base, _ = build_idle_base(day=day, valuation=idle_valuation, metadata=idle_meta, pool_id=pool_id,
                                      binding=binding, holidays=holidays, never_filled=never_filled,
                                      calendar_basis=_day_cal_basis(day.isoformat()))
            rank = 1
            if base is not None and never_filled:
                start = _parse(
                    current.get("_binding_effective_at")
                    or current.get("pnl_period_start_at")
                    or current.get("_binding_first_event_at")
                    or (metadata or {}).get("runtime_binding_effective_at")
                    or (metadata or {}).get("binding_effective_at")
                )
                cursor = start.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date() if start else day
                cursor = max(cursor, day - timedelta(days=int(RETENTION_TRADING_DAYS * 2)))
                cursor_start_iso = cursor.isoformat()
                backfill_days: list[date] = []
                while cursor < day:
                    if is_trading_day(cursor, holidays):
                        backfill_days.append(cursor)
                    cursor += timedelta(days=1)
                for b_day in backfill_days[-(RETENTION_TRADING_DAYS - 1):]:
                    if any(
                        r["pool_id"] == str(pool_id)
                        and r["as_of"] == b_day.isoformat()
                        and (r.get("_rank", 0) >= 1 or r.get("equity") is not None)
                        for r in rows
                    ):
                        continue
                    back_policy, back_unavail_at, back_pol_obs = _idle_policy_facts(
                        current,
                        b_day,
                        rows=rows,
                        pool_id=pool_id,
                        binding_start_iso=cursor_start_iso,
                    )
                    back_meta = (
                        {**idle_meta, "risk_policy_facts": back_policy}
                        if back_policy is not None
                        else {k: v for k, v in idle_meta.items() if k != "risk_policy_facts"}
                    )
                    back, _ = build_idle_base(day=b_day, valuation=idle_valuation, metadata=back_meta,
                                              pool_id=pool_id, binding=binding, holidays=holidays,
                                              never_filled=True, calendar_basis=_day_cal_basis(b_day.isoformat()))
                    if back is not None:
                        if back_unavail_at is None:
                            back.pop("policy_unavailable", None)  # today's failed read says nothing about a past day
                        if bounded_binding_id is not None:
                            back["_runtime_binding_id"] = bounded_binding_id
                        back_pobs_str = _bounded_ladder_text(back_pol_obs, _MAX_POLICY_OBSERVED_AT_BYTES)
                        if back_pobs_str is not None:
                            back["_policy_observed_at"] = back_pobs_str
                        rows, outcome = upsert(
                            rows,
                            back,
                            rank=1,
                            observed_at=back_unavail_at or event.get("created_at"),
                            retire_unlabelled=retire_unlabelled,
                            retired_bindings=retired_bindings,
                        )
                        if outcome in ("inserted", "replaced"):
                            outcomes.append((back["as_of"], outcome))
        else:
            acc_day = (
                date.fromisoformat(account["as_of"])
                if (account and isinstance(account.get("as_of"), str) and account["as_of"])
                else None
            )
            has_later_valued = any(
                r["pool_id"] == str(pool_id) and r.get("equity") is not None and r["as_of"] >= day.isoformat()
                for r in rows
            )
            before_account_facts = (not never_filled and acc_day is not None and day < acc_day)
            if has_rank2 or has_later_valued or before_account_facts:
                base = None
                rank = 0
            else:
                base = _base_row(day, {}, {}, pool_id, binding,
                                 _day_cal_basis(day.isoformat()),
                                 "owner_valuation_missing")
                rank = 0
        if event_acc is None and (base is None or rank == 0):
            _note_close_without_account(current, day.isoformat(), event.get("created_at"))
        if base is not None:
            if bounded_binding_id is not None and rank >= 1:
                base["_runtime_binding_id"] = bounded_binding_id
            if rank == 1:
                idle_pobs_str = _bounded_ladder_text(idle_policy_obs_at, _MAX_POLICY_OBSERVED_AT_BYTES)
                if idle_pobs_str is not None:
                    base["_policy_observed_at"] = idle_pobs_str
                idle_mobs_str = _bounded_ladder_text(idle_meas_obs_at, _MAX_POLICY_OBSERVED_AT_BYTES)
                if idle_mobs_str is not None:
                    base["_measurement_observed_at"] = idle_mobs_str
                if idle_order is not None:
                    base["_measurement_order"] = list(idle_order)
                if idle_unverified is not None and base.get("equity_basis") == "flat_cash_ledger":
                    base["measurement_unverified"] = MEASUREMENT_UNVERIFIED
                    high = idle_unverified.get("_peak_equity_candidate")
                    if high is not None:
                        base["_peak_equity_candidate"] = high
                    if idle_unverified.get(_UNBOUNDED_REFUSAL):
                        base[_UNBOUNDED_REFUSAL] = idle_unverified[_UNBOUNDED_REFUSAL]
            idle_obs_at = idle_unavail_at if rank == 1 and idle_unavail_at is not None else event.get("created_at")
            rows, outcome = upsert(
                rows,
                base,
                rank=rank,
                observed_at=idle_obs_at,
                retire_unlabelled=retire_unlabelled,
                retired_bindings=retired_bindings,
            )
            if outcome in ("inserted", "replaced"):
                outcomes.append((base["as_of"], outcome))

    if (
        pool_id
        and event_acc is not None
        and event_acc.get("fill_count", 0) > 0
        and event_acc.get("as_of")
        and not out_of_order
        and not not_equity
    ):
        ev_mobs = _bounded_ladder_text(event.get("created_at"), _MAX_POLICY_OBSERVED_AT_BYTES)
        if ev_mobs is not None:
            cur_binding_marker = {"_runtime_binding_id": runtime_binding_id} if runtime_binding_id else {}
            acc_as_of = event_acc["as_of"]
            closed = _taipei_day_after_close(event.get("created_at"))
            own_close = closed is not None and closed.isoformat() == acc_as_of
            pool_str_acc = str(pool_id).strip()
            for r in rows:
                if (
                    str(r.get("pool_id") or "").strip() != pool_str_acc
                    or int(r.get("_rank", 0)) != 1
                    or r.get("equity_basis") != "flat_cash_ledger"
                    or _different_bindings(r, cur_binding_marker, retire_unlabelled=retire_unlabelled)
                ):
                    continue
                r_day = r.get("as_of")
                r_mobs = r.get("_measurement_observed_at")
                if own_close and r_day == acc_as_of and r.get("measurement_unverified"):
                    # upsert may already have advanced the row's time to this read's own.
                    r_mobs = prior_read_at.get((pool_str_acc, r_day), r_mobs)
                if (
                    isinstance(r_day, str)
                    and (r_day > acc_as_of or ((preclose_read or own_close) and r_day == acc_as_of))
                    and r_mobs is not None
                    and _compare_readings(event_order, ev_mobs, r.get("_measurement_order"), r_mobs) == 1
                    # A reading the ledger has moved past replaces only one it can be ordered after.
                    and (
                        account_is_event
                        or (r.get("_measurement_order") is not None
                            and (
                                _ledger_order_older(r["_measurement_order"], event_order)
                                # Without both revisions nothing shows it came after the row's reading.
                                or (r["_measurement_order"][1] is not None
                                    and not _ledger_order_older(event_order, r["_measurement_order"]))
                            ))
                    )
                ):
                    row_acc_changed = False
                    for mk, mv in (
                        ("initial_cash", event_acc["initial_cash"]),
                        ("cash", event_acc["cash"]),
                        ("equity", event_acc["cash"]),
                        ("valuation_as_of", None),
                        ("_measurement_observed_at", ev_mobs),
                        ("_measurement_order", event_order),
                    ):
                        if r.get(mk) != mv:
                            r[mk] = mv
                            row_acc_changed = True
                    for mk in ("measurement_unverified", "_peak_equity_candidate"):
                        if r.pop(mk, None) is not None:
                            row_acc_changed = True
                    if row_acc_changed:
                        outcomes.append((r_day, "replaced"))

    read_day = _taipei_date(event.get("created_at")) if preclose_read else None
    if (
        read_day is not None
        and "closed_at" in (current.get(PRECLOSE_READS_KEY) or {}).get(read_day.isoformat(), {})
        and current.get("positions_status") != "unavailable"
        and current.get("positions") == []
        and current.get("position_count") == 0
        and not any(
            r["pool_id"] == str(pool_id) and r["as_of"] == read_day.isoformat() and int(r.get("_rank", 0)) >= 1
            for r in rows
        )
    ):
        # This day's close arrived first and had no account to write: this read is that close's.
        policy, unavail_at, pol_obs = _idle_policy_facts(current, read_day, rows=rows, pool_id=pool_id)
        late_meta = {k: v for k, v in metadata.items() if k != "risk_policy_facts"}
        if policy is not None:
            late_meta["risk_policy_facts"] = policy
        late, _ = build_idle_base(
            day=read_day,
            valuation={"initial_cash": event_acc["initial_cash"], "cash": event_acc["cash"],
                       "equity": event_acc["cash"]},
            metadata=late_meta, pool_id=pool_id, binding=binding, holidays=holidays, never_filled=False,
            calendar_basis="governed_calendar_evidence" if holidays else "weekday_default_no_evidence",
        )
        if late is not None:
            if bounded_binding_id is not None:
                late["_runtime_binding_id"] = bounded_binding_id
            for key, value in (("_policy_observed_at", pol_obs), ("_measurement_observed_at", event.get("created_at"))):
                text = _bounded_ladder_text(value, _MAX_POLICY_OBSERVED_AT_BYTES)
                if text is not None:
                    late[key] = text
            rows, outcome = upsert(rows, late, rank=1, observed_at=unavail_at or event.get("created_at"),
                                   retire_unlabelled=retire_unlabelled, retired_bindings=retired_bindings)
            if outcome in ("inserted", "replaced"):
                outcomes.append((late["as_of"], outcome))

    raw_event_pol_any = (metadata or {}).get("risk_policy_facts")
    has_event_pol_any = isinstance(raw_event_pol_any, Mapping) and (
        bool(raw_event_pol_any.get("risk_policy_digest")) or bool(raw_event_pol_any.get("unavailable_reason"))
    )
    if has_event_pol_any and pool_id:
        pol_day = _taipei_date(event.get("created_at"))
        if pol_day is not None:
            start_dt = _parse(
                current.get("_binding_effective_at")
                or current.get("pnl_period_start_at")
                or current.get("_binding_first_event_at")
                or (metadata or {}).get("runtime_binding_effective_at")
                or (metadata or {}).get("binding_effective_at")
            )
            b_start_iso = (
                start_dt.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date().isoformat()
                if start_dt is not None
                else None
            )
            event_is_unavail = bool(
                raw_event_pol_any.get("unavailable_reason")
                and not raw_event_pol_any.get("risk_policy_digest")
            )
            recomputed = _recompute_affected_derived_rows(
                current,
                rows,
                pool_id=pool_id,
                policy_day_iso=pol_day.isoformat(),
                policy_obs_at=event.get("created_at"),
                retire_unlabelled=retire_unlabelled,
                binding_start_iso=b_start_iso,
                policy_accepted=policy_accepted,
                event_is_unavail=event_is_unavail,
            )
            if recomputed:
                outcomes.extend(recomputed)
            r2_reconciled = _reconcile_rank2_policy_for_day(
                current,
                rows,
                pool_id=pool_id,
                day_iso=pol_day.isoformat(),
                retire_unlabelled=retire_unlabelled,
            )
            if r2_reconciled:
                outcomes.extend(r2_reconciled)

    if pool_id:
        outcomes.extend((day_iso, "replaced") for day_iso in _apply_account_journal(current, rows, str(pool_id).strip()))
    if pool_id and _refuse_preclose_closes(current, rows, str(pool_id), holidays):
        outcomes.append((max(r["as_of"] for r in rows), "replaced"))
    if pool_id and _refuse_unbounded_rows(current, rows, str(pool_id).strip()):
        outcomes.append((max(r["as_of"] for r in rows), "replaced"))
    if pool_id:
        rows, pruned_to = _prune_unvalued(rows, str(pool_id))
        if pruned_to is not None and not outcomes:
            outcomes.append((pruned_to, "pruned_placeholder"))

    if holidays != holidays_before:
        current[HOLIDAYS_KEY] = sorted(d.isoformat() for d in holidays)[-60:]

    if not outcomes:
        return
    if pool_id:
        p_str, ev_store, ev_entry, ev_existed = _ladder_evidence_entry(current, pool_id)
        if p_str is not None:
            changed_ev = _track_ladder_binding(ev_entry, runtime_binding_id)
            if changed_ev or not ev_existed:
                _save_ladder_evidence(current, ev_store, p_str, ev_entry)
        if sum(1 for r in rows if r["pool_id"] == str(pool_id)) > RETENTION_TRADING_DAYS:
            _mark_ladder_history_truncated(current, pool_id)
    rows = enforce_retention(rows)
    pool_rows = [r for r in rows if r["pool_id"] == str(pool_id)]
    others = [r for r in rows if r["pool_id"] != str(pool_id)]
    finalize(pool_rows, holidays=holidays, budget_full=_budget_full(),
             unseen_until=current.get(UNSEEN_READ_KEY))
    _emit_ladder_transitions(current, pool_rows, pool_id=str(pool_id))
    current[ROWS_KEY] = others + pool_rows
    _prune_policy_history(current, pool_rows)
    current[HOLIDAYS_KEY] = sorted(d.isoformat() for d in holidays)[-60:]
    current[LAST_WRITE_KEY] = [{"day": d, "outcome": o} for d, o in outcomes[-5:]]
    current.pop("pool_risk_snapshot_error", None)


LADDER_TRANSITION_KEY = "_pool_drawdown_ladder_last_transition"
LADDER_EVENT_NAME = "pool_drawdown_ladder_transition"


def ladder_transitions(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """State changes between consecutive known ladder rows (at most one per pool per trading day)."""
    out: list[dict[str, Any]] = []
    prev: Optional[Mapping[str, Any]] = None
    for row in rows:
        if row.get("ladder_state") is None:
            continue
        if prev is not None and row["ladder_state"] != prev["ladder_state"]:
            out.append({
                "pool_id": row["pool_id"], "from": prev["ladder_state"], "to": row["ladder_state"],
                "drawdown_pct": row.get("drawdown_pct"),
                "thresholds": {"warn": row.get("drawdown_warn_limit"), "risk_off": row.get("drawdown_limit")},
                "peak_equity": row.get("peak_equity"), "as_of": row["as_of"],
            })
        prev = row
    return out


def _emit_ladder_transitions(current: dict[str, Any], pool_rows: Sequence[Mapping[str, Any]], *, pool_id: str) -> None:
    """One telemetry event per ladder state change, once: a replay, duplicate or late correction of a day
    that already emitted does not emit again (emission is keyed on the as_of of the last emitted change)."""
    last = current.get(LADDER_TRANSITION_KEY)
    last_as_of = last.get("as_of") if isinstance(last, Mapping) else None
    for transition in ladder_transitions(pool_rows):
        if last_as_of is not None and transition["as_of"] <= last_as_of:
            continue
        _LOG.info("%s %s", LADDER_EVENT_NAME, json.dumps({"event": LADDER_EVENT_NAME, **transition},
                                                          sort_keys=True, default=str))
        current[LADDER_TRANSITION_KEY] = transition
        last_as_of = transition["as_of"]


def served_rows(summary: Mapping[str, Any]) -> Optional[list[Mapping[str, Any]]]:
    """The one row rule of every served list: the retained rows of the summary's own pool, with the
    heartbeat-derived no-valuation placeholders that a later owner-valued close supersedes removed.

    None when the summary holds no retained rows at all. Used by the 20-row view and the full
    equity history so both apply the same pool filter and placeholder rule.
    """
    rows = summary.get(ROWS_KEY)
    if rows is None:
        return None
    pool = summary.get("capital_pool_id")
    rows = [r for r in rows if not pool or r.get("pool_id") == str(pool)]
    # A no-valuation placeholder is heartbeat-derived: once a later owner-valued close exists it is
    # superseded and not served, so the served view is identical after heartbeat retention and cold rebuild.
    last_valued = max((r["as_of"] for r in rows if r.get("equity") is not None), default=None)
    return [r for r in rows if r.get("equity") is not None or last_valued is None or r["as_of"] > last_valued]


def equity_history(summary: Mapping[str, Any]) -> Optional[list[dict[str, Any]]]:
    """One compact row per retained trading day (as_of, equity, initial_cash), in date order.

    Built from the unclipped summary, never from the served 20 rows. Bounded by RETENTION_TRADING_DAYS.
    """
    rows = served_rows(summary)
    if rows is None:
        return None
    ordered = sorted(rows, key=lambda r: r["as_of"])[-RETENTION_TRADING_DAYS:]
    return [{"as_of": r["as_of"], "equity": r.get("equity"), "initial_cash": r.get("initial_cash")}
            for r in ordered]


def drawdown_ladder_history(
    summary: Mapping[str, Any],
    rows: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """Read-time summary of the full retained drawdown-ladder history for this pool.

    Derived solely from already-retained rows, POLICY_KEY/POLICY_RESOLVED_DAY_KEY, and
    pool-scoped LADDER_EVIDENCE_KEY so acceptance can distinguish a genuine pre-ladder ->
    post-ladder transition from a post-ladder drop or unverified upgrade.
    """
    source = served_rows(summary) if rows is None else list(rows)
    if source is None:
        return None
    ordered = sorted(source, key=lambda r: r["as_of"])
    first_row_day = ordered[0]["as_of"] if ordered else None
    raw_rows = summary.get(ROWS_KEY)
    pool = summary.get("capital_pool_id")
    pool_str = str(pool).strip() if pool else ""
    raw_pool_rows = (
        [r for r in raw_rows if isinstance(r, Mapping) and (not pool_str or r.get("pool_id") == pool_str)]
        if isinstance(raw_rows, list)
        else []
    )
    ladder_days: list[str] = [r["as_of"] for r in ordered if _row_has_ladder_evidence(r)]
    for r in raw_pool_rows:
        if isinstance(r.get("as_of"), str) and _row_has_ladder_evidence(r):
            ladder_days.append(r["as_of"])
    evidence_complete = True
    if POLICY_KEY in summary:
        stored_policy = summary.get(POLICY_KEY)
        if _policy_has_ladder_evidence(stored_policy):
            rday = _iso_day_str(summary.get(POLICY_RESOLVED_DAY_KEY))
            if rday is None:
                evidence_complete = False
            else:
                ladder_days.append(rday)
    pool_ev: Optional[Mapping[str, Any]] = None
    tracked_bindings: set[str] = set()
    raw_ev_store = summary.get(LADDER_EVIDENCE_KEY)
    if raw_ev_store is None:
        evidence_complete = False
    elif not isinstance(raw_ev_store, Mapping):
        evidence_complete = False
    elif pool_str and pool_str in raw_ev_store:
        cand_ev = raw_ev_store[pool_str]
        if not isinstance(cand_ev, Mapping):
            evidence_complete = False
        else:
            pool_ev = cand_ev
    else:
        evidence_complete = False
    if _has_malformed_summary_lineage(summary, pool_str):
        evidence_complete = False
    if pool_ev is not None:
        if (
            pool_ev.get("ladder_without_day")
            or pool_ev.get("history_truncated")
            or pool_ev.get("pre_upgrade_unverified")
            or pool_ev.get("tracked_bindings_capped")
            or pool_ev.get("non_ladder_refs_capped")
        ):
            evidence_complete = False
        if "first_ladder_day" in pool_ev and pool_ev.get("first_ladder_day") is not None:
            ev_first_ladder = _iso_day_str(pool_ev.get("first_ladder_day"))
            if ev_first_ladder is None:
                evidence_complete = False
            else:
                ladder_days.append(ev_first_ladder)
        raw_tracked = pool_ev.get("tracked_bindings")
        if raw_tracked is not None:
            if not isinstance(raw_tracked, list) or not all(isinstance(b, str) and b.strip() for b in raw_tracked):
                evidence_complete = False
            else:
                tracked_bindings = {b.strip() for b in raw_tracked}
    known_bindings = _known_summary_bindings(summary, pool_str)
    if known_bindings and (
        pool_ev is None
        or pool_ev.get("tracked_bindings_capped")
        or not known_bindings.issubset(tracked_bindings)
    ):
        evidence_complete = False
    first_ladder_day = min(ladder_days) if ladder_days else None
    history_complete = (
        len(ordered) < RETENTION_TRADING_DAYS
        and len(raw_pool_rows) < RETENTION_TRADING_DAYS
        and evidence_complete
    )
    pre_refs_seen: list[dict[str, str]] = []
    pre_refs_keys: set[tuple[str, str, str]] = set()
    pre_refs_capped = False
    pre_ladder_policy_errors = False

    def _add_pre_ref(ref_map: Mapping[str, Any]) -> None:
        nonlocal pre_refs_capped, pre_ladder_policy_errors
        pid = ref_map.get("risk_policy_id")
        ver = ref_map.get("risk_policy_version")
        dig = ref_map.get("risk_policy_digest")
        if not all(isinstance(v, str) and v.strip() for v in (pid, ver, dig)):
            pre_ladder_policy_errors = True
            return
        key = (pid.strip(), ver.strip(), dig.strip())
        if key in pre_refs_keys:
            return
        if len(pre_refs_seen) >= _MAX_PRE_LADDER_POLICY_REFS:
            pre_refs_capped = True
            return
        pre_refs_keys.add(key)
        pre_refs_seen.append({
            "risk_policy_id": key[0],
            "risk_policy_version": key[1],
            "risk_policy_digest": key[2],
        })

    if first_ladder_day is not None:
        for r in ordered:
            if r["as_of"] >= first_ladder_day:
                break
            if r.get("policy_unavailable"):
                pre_ladder_policy_errors = True
            ref = r.get("policy_ref")
            if isinstance(ref, Mapping):
                unavail = ref.get("unavailable_reason")
                if unavail:
                    if unavail != "risk_policy_facts_missing":
                        pre_ladder_policy_errors = True
                else:
                    _add_pre_ref(ref)
            else:
                pre_ladder_policy_errors = True
        if POLICY_KEY in summary and isinstance(summary.get(POLICY_KEY), Mapping):
            stored_policy = summary[POLICY_KEY]
            u_map = stored_policy.get("_unavailable")
            if isinstance(u_map, Mapping):
                u_reason = u_map.get("reason")
                if u_reason and u_reason != "risk_policy_facts_missing":
                    u_day = _taipei_date(u_map.get("observed_at"))
                    if u_day is None or u_day.isoformat() < first_ladder_day:
                        pre_ladder_policy_errors = True
            if stored_policy.get("risk_policy_digest"):
                rday = _iso_day_str(summary.get(POLICY_RESOLVED_DAY_KEY))
                if rday is not None and rday < first_ladder_day:
                    if stored_policy.get("unavailable_reason") and stored_policy.get("unavailable_reason") != "risk_policy_facts_missing":
                        pre_ladder_policy_errors = True
                    else:
                        _add_pre_ref(stored_policy)
        if pool_ev is not None:
            if pool_ev.get("error_without_day"):
                pre_ladder_policy_errors = True
            if "first_error_day" in pool_ev and pool_ev.get("first_error_day") is not None:
                ev_err_day = _iso_day_str(pool_ev.get("first_error_day"))
                if ev_err_day is None or ev_err_day < first_ladder_day:
                    pre_ladder_policy_errors = True
            if pool_ev.get("non_ladder_refs_capped"):
                pre_refs_capped = True
            raw_non_ladder = pool_ev.get("non_ladder_refs")
            if raw_non_ladder is not None:
                if not isinstance(raw_non_ladder, list):
                    pre_ladder_policy_errors = True
                else:
                    for item in raw_non_ladder:
                        if not isinstance(item, Mapping):
                            pre_ladder_policy_errors = True
                            continue
                        raw_fday = item.get("first_day")
                        if raw_fday is None:
                            _add_pre_ref(item)
                        else:
                            fday = _iso_day_str(raw_fday)
                            if fday is None:
                                pre_ladder_policy_errors = True
                            elif fday < first_ladder_day:
                                _add_pre_ref(item)

    return {
        "retained_days": len(ordered),
        "history_complete": history_complete,
        "first_row_day": first_row_day,
        "first_ladder_day": first_ladder_day,
        "pre_ladder_policy_refs": None if pre_refs_capped else pre_refs_seen,
        "pre_ladder_policy_errors": pre_ladder_policy_errors,
    }


def _is_summary_pre_upgrade_unverified(summary: Mapping[str, Any], pool_str: str) -> bool:
    if not pool_str:
        return False
    raw_ev_store = summary.get(LADDER_EVIDENCE_KEY)
    if not isinstance(raw_ev_store, Mapping):
        return True
    pool_ev = raw_ev_store.get(pool_str)
    if not isinstance(pool_ev, Mapping):
        return True
    return bool(pool_ev.get("pre_upgrade_unverified"))


def served_view(summary: Mapping[str, Any]) -> dict[str, Any]:
    """The summary as served: the retained rows are replaced by the last OBSERVATION_ROWS only.

    Bounds the response (about 20 rows, never 400) and populates pool_observations.
    Also masks unlabelled pre-upgrade ladder rows when the summary's ladder history is
    unverified so bypassed, over-cap, missing-reader, or failed startup backfills cannot
    serve unproven limits.
    """
    internal = (
        POLICY_RESOLVED_DAY_KEY,
        POLICY_OBSERVED_AT_KEY,
        POLICY_HISTORY_KEY,
        POLICY_HISTORY_TRUNCATED_KEY,
        LADDER_EVIDENCE_KEY,
        ACCOUNT_UNVERIFIED_KEY,
        ACCOUNT_OBSERVED_AT_KEY,
        ACCOUNT_ORDER_KEY,
        ACCOUNT_REVISION_FLOOR_KEY,
        ACCOUNT_JOURNAL_KEY,
        PRECLOSE_READS_KEY,
        PRECLOSE_CONFIRMED_KEY,
        UNBOUNDED_READS_KEY,
        UNSEEN_READ_KEY,
        HEARTBEAT_SEEN_KEY,
        LAST_ARRIVAL_KEY,
        LAST_SEEN_KEY,
        LAST_ARRIVAL_ID_KEY,
        NAMED_EVENTS_KEY,
        NAMED_BOUNDS_KEY,
    )
    rows = served_rows(summary)
    if rows is None:
        if any(k in summary for k in internal):
            return {k: v for k, v in summary.items() if k not in internal}
        return summary
    out = {
        k: v
        for k, v in summary.items()
        if k != ROWS_KEY and k not in internal
    }
    out.pop("pool_drawdown_ladder_history", None)
    # Compute ladder history before read-time masking so first_ladder_day stays preserved.
    ladder_hist = drawdown_ladder_history(summary, rows)
    pool_str = str(summary.get("capital_pool_id") or "").strip()
    display_rows = rows
    if _is_summary_pre_upgrade_unverified(summary, pool_str) and any(
        _is_unverified_pre_upgrade_row(r, is_pre_upgrade=True) for r in rows
    ):
        masked_rows = [dict(r) for r in rows]
        masked_any = False
        for r in masked_rows:
            if _is_unverified_pre_upgrade_row(r, is_pre_upgrade=True):
                if _apply_policy_to_row(r, {"unavailable_reason": "pre_upgrade_row_policy_unverified"}):
                    masked_any = True
        if masked_any:
            holidays = {date.fromisoformat(d) for d in summary.get(HOLIDAYS_KEY) or []}
            finalize(masked_rows, holidays=holidays, budget_full=_budget_full(),
                     unseen_until=summary.get(UNSEEN_READ_KEY))
            display_rows = masked_rows
    tail = list(display_rows)[-OBSERVATION_ROWS:]
    out["pool_risk_snapshots"] = [{k: v for k, v in r.items() if not k.startswith("_")} for r in tail]
    out["pool_observations"] = observations(display_rows)
    out["pool_risk_snapshot_retained_days"] = len(display_rows)
    if ladder_hist is not None and ladder_hist.get("first_ladder_day") is not None:
        out["pool_drawdown_ladder_history"] = ladder_hist
    return out
