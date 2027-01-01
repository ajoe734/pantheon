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
import json
import logging
import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from services.capital.risk_policy import drawdown_ladder_step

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
    value = float(value)
    return value if math.isfinite(value) else None


def _parse(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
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


def is_trading_day(day: date, holidays: set[date]) -> bool:
    from services.execution.lean_runtime.instrument_candidates import is_trading_day as governed
    return bool(governed(day, holidays))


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
                    pool_id: Any, binding: Any, holidays: set[date], never_filled: bool) -> tuple[Optional[dict[str, Any]], Optional[str]]:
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
    row = _base_row(day, base_valuation, {**(metadata or {}), "position_facts": []}, pool_id, binding,
                    "weekday_default_no_evidence" if not holidays else "governed_calendar_evidence", basis)
    return row, None


def _returns(rows: Sequence[Mapping[str, Any]], holidays: set[date]) -> list[tuple[float, float]]:
    """(return, pnl) between consecutive trading days that both have equity; gaps break the series."""
    out = []
    for prev, cur in zip(rows, rows[1:]):
        if prev.get("equity") is None or cur.get("equity") is None:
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
             budget_full: Optional[float] = None) -> list[dict[str, Any]]:
    """Recompute every history dependent field from the retained series (deterministic)."""
    holidays = holidays or set()
    rows.sort(key=lambda r: r["as_of"])
    returns = _returns(rows, holidays)
    ladder: Optional[dict[str, Any]] = None
    peak = None
    for index, row in enumerate(rows):
        nulls = dict(row.get("nulls_base") or {})
        equity = row.get("equity")
        ladder_known = False
        if equity is not None:
            ref = row.get("policy_ref") if isinstance(row.get("policy_ref"), Mapping) else {}
            policy_key = (f"{ref.get('risk_policy_id')}@{ref.get('risk_policy_version')}"
                          if ref.get("risk_policy_id") else "")
            warn, risk_off = row.get("drawdown_warn_limit"), row.get("drawdown_limit")
            thresholds = (warn, risk_off) if (warn and risk_off and 0.0 < warn < risk_off < 1.0) else None
            seed = row.get("initial_cash") if row.get("initial_cash") else None
            ladder, _ = drawdown_ladder_step(ladder, equity=equity, thresholds=thresholds, policy_key=policy_key,
                                             as_of=row["as_of"], seed_peak=seed)
            ladder_known = thresholds is not None
            peak = ladder["peak"]
        row["peak_equity"] = peak if equity is not None else None
        if equity is None or peak is None:
            row["drawdown_pct"] = None
            nulls["drawdown_pct"] = nulls.get("equity", "equity_missing")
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
            nulls["ladder_state"] = (nulls.get("equity") or "policy_drawdown_ladder_missing")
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


_UNSET = object()
_PROV_DIRECT = "direct"
_PROV_LEGACY_UNKNOWN = "legacy_unknown"
_PROV_CARRIED = "carried"
_PROV_FAILED = "failed"
_PROV_ABSENT = "absent"
_POLICY_ROW_FIELDS = ("policy_ref", "gross_limit", "drawdown_limit", "drawdown_warn_limit")
_POLICY_NULL_KEYS = ("gross_limit", "drawdown_limit")
_INTERNAL_TRANSIENT_KEYS = (
    "policy_unavailable", "previous_digest", "revision", "digest",
    "_observed_at", "_backfilled", "_policy_observed_at", "_policy_direct", "_policy_absent",
    "_policy_failed_at", "_runtime_binding_id", "_account_fill_count",
)


def _policy_resolved(row: Mapping[str, Any]) -> bool:
    ref = row.get("policy_ref")
    return isinstance(ref, Mapping) and bool(ref.get("risk_policy_id")) and not ref.get("unavailable_reason")


def _policy_unavailable(row: Mapping[str, Any]) -> bool:
    ref = row.get("policy_ref")
    return isinstance(ref, Mapping) and bool(ref.get("unavailable_reason"))


def _ts_is_older(incoming: Any, existing: Any) -> bool:
    """True when ``incoming`` is strictly older than ``existing``; missing/empty values return False."""
    if not incoming or not existing:
        return False
    in_dt = _parse(incoming)
    ex_dt = _parse(existing)
    if in_dt is not None and ex_dt is not None:
        return in_dt < ex_dt
    return str(incoming) < str(existing)


def _ts_replaces(candidate_at: Any, existing_at: Any) -> bool:
    """True when ``candidate_at`` should replace ``existing_at`` (never lets None overwrite a timestamp)."""
    if existing_at is None:
        return True
    if candidate_at is None:
        return False
    return not _ts_is_older(candidate_at, existing_at)


def _prov_direct_flag(prov: str) -> Optional[bool]:
    if prov == _PROV_DIRECT:
        return True
    if prov == _PROV_LEGACY_UNKNOWN:
        return None
    return False


def _write_policy_meta(
    target: dict[str, Any],
    *,
    policy_observed_at: Any,
    policy_direct: Optional[bool],
    policy_absent: bool,
    policy_failed_at: Any = None,
) -> None:
    target.pop("_policy_observed_at", None)
    target.pop("_policy_direct", None)
    target.pop("_policy_absent", None)
    target.pop("_policy_failed_at", None)
    if _policy_resolved(target):
        if policy_observed_at is not None:
            target["_policy_observed_at"] = policy_observed_at
        elif policy_direct is None and target.get("_observed_at") is not None:
            target["_policy_observed_at"] = None
        if policy_direct is not None:
            target["_policy_direct"] = bool(policy_direct)
    elif policy_absent:
        target["_policy_absent"] = True
    elif _policy_unavailable(target):
        if policy_failed_at is not None:
            target["_policy_failed_at"] = policy_failed_at
        elif target.get("_observed_at") is not None or target.get("valuation_as_of") is not None:
            target["_policy_failed_at"] = None


def _newer_unavailable(existing: Any, incoming: Any) -> Optional[dict[str, Any]]:
    ex_ok = isinstance(existing, Mapping)
    in_ok = isinstance(incoming, Mapping)
    if ex_ok and in_ok:
        if _ts_is_older(existing.get("observed_at"), incoming.get("observed_at")):
            return dict(incoming)
        return dict(existing)
    if ex_ok:
        return dict(existing)
    if in_ok:
        return dict(incoming)
    return None


def _newer_ts(existing: Any, incoming: Any) -> Any:
    if existing and incoming:
        return incoming if _ts_is_older(existing, incoming) else existing
    return incoming if incoming is not None else existing


def _merge_policy(measured: Mapping[str, Any], policy_src: Mapping[str, Any],
                  unavailable: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Keep measured facts from ``measured`` and resolved policy fields from ``policy_src``."""
    merged = {k: v for k, v in measured.items() if k not in _INTERNAL_TRANSIENT_KEYS}
    for k in _POLICY_ROW_FIELDS:
        merged[k] = policy_src.get(k)
    nulls = {k: v for k, v in (measured.get("nulls_base") or {}).items() if k not in _POLICY_NULL_KEYS}
    nulls.update({k: v for k, v in (policy_src.get("nulls_base") or {}).items() if k in _POLICY_NULL_KEYS})
    merged["nulls_base"] = nulls
    if isinstance(unavailable, Mapping) and _policy_resolved(merged):
        merged["policy_unavailable"] = dict(unavailable)
    return merged


def _has_retired_bindings(retired_binding_ids: Any) -> bool:
    return (
        isinstance(retired_binding_ids, Sequence)
        and not isinstance(retired_binding_ids, (str, bytes))
        and any(str(v).strip() for v in retired_binding_ids)
    )


def _rows_share_binding(
    existing: Mapping[str, Any],
    incoming: Mapping[str, Any],
    *,
    retired_binding_ids: Optional[Sequence[Any]] = None,
) -> bool:
    """True when ``existing`` and ``incoming`` are eligible to share binding/policy state."""
    old_rb = str(existing.get("_runtime_binding_id") or "").strip() or None
    new_rb = str(incoming.get("_runtime_binding_id") or "").strip() or None
    retired_set = (
        {str(v).strip() for v in retired_binding_ids if str(v).strip()}
        if _has_retired_bindings(retired_binding_ids)
        else set()
    )
    if new_rb is not None:
        if old_rb is not None:
            if old_rb != new_rb:
                return False
        elif retired_set:
            return False
    elif old_rb is not None and old_rb in retired_set:
        return False
    old_pcb = existing.get("persona_capital_binding_id")
    new_pcb = incoming.get("persona_capital_binding_id")
    if old_pcb and new_pcb and old_pcb != new_pcb:
        return False
    return True


def upsert(
    rows: list[dict[str, Any]],
    base: dict[str, Any],
    *,
    rank: int,
    observed_at: Any = None,
    account_fill_count: Optional[int] = None,
    account_revision: Optional[int] = None,
    backfilled: bool = False,
    policy_observed_at: Any = _UNSET,
    policy_direct: Optional[bool] = None,
    policy_absent: bool = False,
    policy_failed_at: Any = _UNSET,
    existing_policy_resolved_day: Optional[str] = None,
    runtime_binding_id: Optional[str] = None,
    retired_binding_ids: Optional[Sequence[Any]] = None,
) -> tuple[list[dict[str, Any]], str]:
    """Insert or replace the one row of (pool, day). Returns (rows, outcome).

    Outcomes: inserted, unchanged (duplicate/replay), replaced (late correction, previous digest kept),
    ignored_stale (an older or weaker observation of a day that already has a better one).
    ``rank``: 2 owner valuation, 1 flat/idle derivation. A better-ranked, direct (non-backfilled),
    or later valuation wins regardless of arrival order.

    Policy facts are tracked independently of measurement and failure timestamps:
    - ``_observed_at`` tracks the winning measurement observation.
    - ``_policy_observed_at`` tracks when the row's resolved policy was actually read.
    - ``_policy_direct`` is True when the resolved policy came from this day directly.
    - ``_policy_absent`` marks an unresolved row with no policy evidence (e.g. a heartbeat)
      as distinct from an explicit policy read failure.
    - ``_runtime_binding_id`` records which runtime binding produced the row so policy facts
      are never merged across bindings.

    For the same pool, day, and binding a row whose policy is unavailable never replaces resolved
    policy facts; the resolved facts stay and ``policy_unavailable`` (reason, observed_at) is kept
    beside them. An explicit failure on a heartbeat-only row never fabricates ``policy_unavailable``.
    """
    base_stored = {**base, "_rank": rank}
    if observed_at is not None:
        base_stored["_observed_at"] = observed_at
    if isinstance(account_fill_count, int) and not isinstance(account_fill_count, bool) and account_fill_count >= 0:
        base_stored["_account_fill_count"] = account_fill_count
    if _nonneg_int(account_revision) is not None:
        base_stored["_account_revision"] = account_revision
    if runtime_binding_id:
        base_stored["_runtime_binding_id"] = runtime_binding_id
    elif base.get("_runtime_binding_id"):
        base_stored["_runtime_binding_id"] = base["_runtime_binding_id"]
    if backfilled:
        base_stored["_backfilled"] = True
    else:
        base_stored.pop("_backfilled", None)

    new_resolved = _policy_resolved(base_stored)
    if policy_absent and not new_resolved:
        eff_policy_at: Any = None
        eff_policy_direct: Optional[bool] = False
        eff_policy_absent = True
    elif new_resolved:
        eff_policy_absent = False
        if backfilled:
            eff_policy_at = None if policy_observed_at is _UNSET else policy_observed_at
            eff_policy_direct = bool(policy_direct) if policy_direct is not None else False
            eff_p_day = _taipei_date(eff_policy_at)
            if (
                eff_p_day is not None
                and isinstance(base_stored.get("as_of"), str)
                and eff_p_day.isoformat() != base_stored["as_of"]
            ):
                eff_policy_direct = False
        else:
            if policy_direct is not None:
                eff_policy_direct = bool(policy_direct)
            elif "_policy_direct" in base_stored:
                eff_policy_direct = bool(base_stored["_policy_direct"])
            else:
                eff_policy_direct = None
            if policy_observed_at is not _UNSET:
                eff_policy_at = policy_observed_at
            elif "_policy_observed_at" in base_stored:
                eff_policy_at = base_stored.get("_policy_observed_at")
            elif (
                eff_policy_direct is True
                and observed_at is not None
                and not isinstance(base_stored.get("policy_unavailable"), Mapping)
            ):
                eff_policy_at = observed_at
            else:
                eff_policy_at = None
            eff_p_day = _taipei_date(eff_policy_at)
            if (
                eff_p_day is not None
                and isinstance(base_stored.get("as_of"), str)
                and eff_p_day.isoformat() != base_stored["as_of"]
            ):
                eff_policy_direct = False
    else:
        eff_policy_at = None
        eff_policy_direct = False
        eff_policy_absent = False

    if not new_resolved and not policy_absent and _policy_unavailable(base_stored):
        if policy_failed_at is not _UNSET:
            eff_policy_failed_at: Any = policy_failed_at
        elif "_policy_failed_at" in base_stored:
            eff_policy_failed_at = base_stored.get("_policy_failed_at")
        else:
            eff_policy_failed_at = observed_at or base_stored.get("valuation_as_of")
    else:
        eff_policy_failed_at = None

    _write_policy_meta(
        base_stored,
        policy_observed_at=eff_policy_at,
        policy_direct=eff_policy_direct,
        policy_absent=eff_policy_absent,
        policy_failed_at=eff_policy_failed_at,
    )

    new_digest = _digest(base_stored)
    for index, row in enumerate(rows):
        if row["as_of"] != base_stored["as_of"] or row["pool_id"] != base_stored["pool_id"]:
            continue
        old_rank = row.get("_rank", 1)
        old_backfilled = bool(row.get("_backfilled"))
        new_backfilled = bool(base_stored.get("_backfilled"))
        old_digest = row.get("digest") or _digest(row)
        old_rb = str(row.get("_runtime_binding_id") or "").strip() or None
        new_rb = str(base_stored.get("_runtime_binding_id") or "").strip() or None
        retired_set = (
            {str(v).strip() for v in retired_binding_ids if str(v).strip()}
            if _has_retired_bindings(retired_binding_ids)
            else set()
        )
        cross_binding = not _rows_share_binding(
            row, base_stored, retired_binding_ids=retired_binding_ids
        )
        old_is_retired = bool(
            (old_rb is not None and old_rb in retired_set)
            or (old_rb is None and bool(retired_set))
        )
        new_is_retired = bool(new_rb is not None and new_rb in retired_set)

        if new_backfilled and not old_backfilled and old_rank >= rank:
            return rows, "ignored_stale"
        if old_rank == 0 and rank > 0:
            rows[index] = {**base_stored, "revision": 1}
            return rows, "replaced"
        if rank == 0 and old_rank > 0:
            return rows, "ignored_stale"
        if (
            old_backfilled
            and not new_backfilled
            and rank >= old_rank
            and not (cross_binding and new_is_retired and not old_is_retired)
        ):
            if old_digest == new_digest and not cross_binding:
                updated = dict(row)
                updated.pop("_backfilled", None)
                updated["_rank"] = rank
                if observed_at is not None:
                    updated["_observed_at"] = observed_at
                else:
                    updated.pop("_observed_at", None)
                if "_account_fill_count" in base_stored:
                    updated["_account_fill_count"] = base_stored["_account_fill_count"]
                else:
                    updated.pop("_account_fill_count", None)
                if "_account_revision" in base_stored:
                    updated["_account_revision"] = base_stored["_account_revision"]
                else:
                    updated.pop("_account_revision", None)
                if base_stored.get("_runtime_binding_id"):
                    updated["_runtime_binding_id"] = base_stored["_runtime_binding_id"]
                if base_stored.get("valuation_as_of") is not None:
                    updated["valuation_as_of"] = base_stored["valuation_as_of"]
                _write_policy_meta(
                    updated,
                    policy_observed_at=eff_policy_at,
                    policy_direct=eff_policy_direct,
                    policy_absent=eff_policy_absent,
                    policy_failed_at=eff_policy_failed_at,
                )
                newer = base_stored.get("policy_unavailable")
                kept = updated.get("policy_unavailable")
                if isinstance(newer, Mapping) and _policy_resolved(updated) and (
                    not isinstance(kept, Mapping)
                    or _ts_is_older(kept.get("observed_at"), newer.get("observed_at"))
                ):
                    updated["policy_unavailable"] = dict(newer)
                    rows[index] = updated
                    return rows, "replaced"
                if updated != row:
                    rows[index] = updated
                return rows, "unchanged"
            rows[index] = {**base_stored, "previous_digest": row.get("digest"),
                           "revision": int(row.get("revision") or 1) + 1}
            return rows, "replaced"

        old_key = (old_rank, 0 if old_backfilled else 1, row.get("valuation_as_of") or "")
        new_key = (rank, 0 if new_backfilled else 1, base_stored.get("valuation_as_of") or "")
        acc_order = 0
        if rank == 1 and old_rank == 1:
            # Revisions are comparable within one binding only.
            acc_order = _account_order(
                None if cross_binding else base_stored.get("_account_revision"),
                base_stored.get("_account_fill_count"),
                None if cross_binding else row.get("_account_revision"),
                row.get("_account_fill_count"),
            )
        if cross_binding and old_is_retired and not new_is_retired and not new_backfilled:
            incoming_meas_older = False
        elif cross_binding and new_is_retired and not old_is_retired:
            incoming_meas_older = True
        elif new_key != old_key:
            incoming_meas_older = new_key < old_key
        elif acc_order:
            incoming_meas_older = acc_order < 0
        else:
            incoming_meas_older = not _ts_replaces(base_stored.get("_observed_at"), row.get("_observed_at"))
        meas_src = row if incoming_meas_older else base_stored
        win_rank = old_rank if incoming_meas_older else rank
        if new_key == old_key and not cross_binding and not acc_order:
            win_observed_at = _newer_ts(row.get("_observed_at"), base_stored.get("_observed_at"))
        else:
            win_observed_at = meas_src.get("_observed_at")
        win_account_fc = meas_src.get("_account_fill_count")
        win_account_revision = meas_src.get("_account_revision")

        old_prov = _row_policy_provenance(row, resolved_day=existing_policy_resolved_day)
        new_prov = _row_policy_provenance(base_stored, resolved_day=existing_policy_resolved_day)
        old_p_at = _row_policy_observed_at(row)
        new_p_at = eff_policy_at
        old_fail_at = _row_policy_failed_at(row)
        new_fail_at = eff_policy_failed_at

        policy_src: Mapping[str, Any]
        win_policy_at: Any = None
        win_policy_direct: Optional[bool] = False
        win_policy_absent = False
        win_policy_failed_at: Any = None
        merged_unavail: Optional[dict[str, Any]] = None

        if cross_binding:
            policy_src = meas_src
            win_prov = old_prov if meas_src is row else new_prov
            win_policy_direct = _prov_direct_flag(win_prov)
            win_policy_at = old_p_at if meas_src is row else new_p_at
            win_policy_absent = win_prov == _PROV_ABSENT
            win_policy_failed_at = (
                (old_fail_at if old_prov == _PROV_FAILED else None)
                if meas_src is row
                else (new_fail_at if new_prov == _PROV_FAILED else None)
            )
            kept_unavail = meas_src.get("policy_unavailable")
            merged_unavail = dict(kept_unavail) if isinstance(kept_unavail, Mapping) else None
        elif old_prov == _PROV_DIRECT and new_prov == _PROV_DIRECT:
            incoming_policy_wins = _ts_is_older(old_p_at, new_p_at) or (
                old_p_at is None and new_p_at is not None
            )
            if incoming_policy_wins:
                policy_src = base_stored
                win_policy_at = new_p_at
            else:
                policy_src = row
                win_policy_at = old_p_at
            win_policy_direct = True
            merged_unavail = _newer_unavailable(
                row.get("policy_unavailable"), base_stored.get("policy_unavailable")
            )
            if (
                merged_unavail is not None
                and win_policy_at is not None
                and not _ts_is_older(win_policy_at, merged_unavail.get("observed_at"))
            ):
                merged_unavail = None
        elif old_prov == _PROV_DIRECT:
            policy_src = row
            win_policy_at = old_p_at
            win_policy_direct = True
            if new_prov == _PROV_FAILED:
                if win_policy_at is None or _ts_is_older(win_policy_at, new_fail_at):
                    merged_unavail = _newer_unavailable(
                        row.get("policy_unavailable"),
                        {"reason": base_stored["policy_ref"]["unavailable_reason"],
                         "observed_at": new_fail_at},
                    )
                else:
                    kept = row.get("policy_unavailable")
                    merged_unavail = dict(kept) if isinstance(kept, Mapping) else None
            else:
                merged_unavail = _newer_unavailable(
                    row.get("policy_unavailable"), base_stored.get("policy_unavailable")
                )
                if (
                    merged_unavail is not None
                    and win_policy_at is not None
                    and not _ts_is_older(win_policy_at, merged_unavail.get("observed_at"))
                ):
                    merged_unavail = None
        elif new_prov == _PROV_DIRECT:
            policy_src = base_stored
            win_policy_at = new_p_at
            win_policy_direct = True
            if old_prov == _PROV_FAILED:
                if new_p_at is None or _ts_is_older(new_p_at, old_fail_at):
                    merged_unavail = _newer_unavailable(
                        {"reason": row["policy_ref"]["unavailable_reason"],
                         "observed_at": old_fail_at},
                        base_stored.get("policy_unavailable"),
                    )
                else:
                    inc_unavail = base_stored.get("policy_unavailable")
                    merged_unavail = dict(inc_unavail) if isinstance(inc_unavail, Mapping) else None
            else:
                merged_unavail = _newer_unavailable(
                    row.get("policy_unavailable"), base_stored.get("policy_unavailable")
                )
                if (
                    merged_unavail is not None
                    and win_policy_at is not None
                    and not _ts_is_older(win_policy_at, merged_unavail.get("observed_at"))
                ):
                    merged_unavail = None
        elif old_prov == _PROV_FAILED and new_prov == _PROV_FAILED:
            incoming_fail_wins = _ts_is_older(old_fail_at, new_fail_at) or (
                old_fail_at is None and new_fail_at is not None
            )
            policy_src = base_stored if incoming_fail_wins else row
            win_policy_failed_at = new_fail_at if incoming_fail_wins else old_fail_at
            win_policy_absent = False
        elif old_prov == _PROV_FAILED:
            policy_src = row
            win_policy_failed_at = old_fail_at
            win_policy_absent = False
        elif new_prov == _PROV_FAILED:
            policy_src = base_stored
            win_policy_failed_at = new_fail_at
            win_policy_absent = False
        elif old_prov == _PROV_LEGACY_UNKNOWN:
            if new_prov == _PROV_ABSENT and old_rank < 2 and win_rank >= 2:
                policy_src = base_stored
                win_policy_at = None
                win_policy_direct = False
                win_policy_absent = True
                merged_unavail = None
            else:
                policy_src = row
                win_policy_at = old_p_at
                win_policy_direct = None
                kept = row.get("policy_unavailable")
                merged_unavail = dict(kept) if isinstance(kept, Mapping) else None
        elif new_prov == _PROV_LEGACY_UNKNOWN:
            if old_prov == _PROV_ABSENT and rank < 2 and win_rank >= 2:
                policy_src = row
                win_policy_at = None
                win_policy_direct = False
                win_policy_absent = True
                merged_unavail = None
            else:
                policy_src = base_stored
                win_policy_at = new_p_at
                win_policy_direct = None
                kept = base_stored.get("policy_unavailable")
                merged_unavail = dict(kept) if isinstance(kept, Mapping) else None
        elif old_prov == _PROV_CARRIED and new_prov == _PROV_CARRIED:
            old_p_day = _taipei_date(old_p_at)
            new_p_day = _taipei_date(new_p_at)
            old_is_future = old_p_day is not None and old_p_day.isoformat() > row["as_of"]
            new_is_future = new_p_day is not None and new_p_day.isoformat() > row["as_of"]
            if new_is_future != old_is_future:
                incoming_policy_wins = not new_is_future
            elif new_backfilled != old_backfilled:
                incoming_policy_wins = not new_backfilled
            elif _ts_is_older(old_p_at, new_p_at):
                incoming_policy_wins = True
            elif old_p_at is None and new_p_at is not None:
                incoming_policy_wins = True
            else:
                incoming_policy_wins = False
            policy_src = base_stored if incoming_policy_wins else row
            win_policy_at = new_p_at if incoming_policy_wins else old_p_at
            win_policy_direct = False
            merged_unavail = _newer_unavailable(
                row.get("policy_unavailable"), base_stored.get("policy_unavailable")
            )
            if (
                merged_unavail is not None
                and win_policy_at is not None
                and not _ts_is_older(win_policy_at, merged_unavail.get("observed_at"))
            ):
                merged_unavail = None
        elif old_prov == _PROV_CARRIED and new_prov == _PROV_ABSENT:
            if win_rank >= 2:
                policy_src = base_stored
                win_policy_at = None
                win_policy_direct = False
                win_policy_absent = True
                merged_unavail = None
            else:
                policy_src = row
                win_policy_at = old_p_at
                win_policy_direct = False
                kept = row.get("policy_unavailable")
                merged_unavail = dict(kept) if isinstance(kept, Mapping) else None
        elif old_prov == _PROV_ABSENT and new_prov == _PROV_CARRIED:
            if win_rank >= 2:
                policy_src = row
                win_policy_at = None
                win_policy_direct = False
                win_policy_absent = True
                merged_unavail = None
            else:
                policy_src = base_stored
                win_policy_at = new_p_at
                win_policy_direct = False
                kept = base_stored.get("policy_unavailable")
                merged_unavail = dict(kept) if isinstance(kept, Mapping) else None
        else:
            policy_src = meas_src
            win_policy_absent = True

        merged = _merge_policy(meas_src, policy_src, merged_unavail)
        merged["_rank"] = win_rank
        if win_observed_at is not None:
            merged["_observed_at"] = win_observed_at
        if isinstance(win_account_fc, int) and not isinstance(win_account_fc, bool) and win_account_fc >= 0:
            merged["_account_fill_count"] = win_account_fc
        if win_account_revision is not None:
            merged["_account_revision"] = win_account_revision
        win_rb = (
            meas_src.get("_runtime_binding_id")
            if cross_binding
            else (meas_src.get("_runtime_binding_id") or row.get("_runtime_binding_id"))
        )
        if win_rb:
            merged["_runtime_binding_id"] = win_rb
        if old_backfilled and new_backfilled:
            merged["_backfilled"] = True
        _write_policy_meta(
            merged,
            policy_observed_at=win_policy_at,
            policy_direct=win_policy_direct,
            policy_absent=win_policy_absent,
            policy_failed_at=win_policy_failed_at,
        )

        merged_digest = _digest(merged)
        if merged_digest == old_digest:
            updated = dict(row)
            updated["_rank"] = merged["_rank"]
            for key in (
                "_observed_at", "_backfilled", "_policy_observed_at",
                "_policy_direct", "_policy_absent", "_policy_failed_at",
                "_runtime_binding_id", "_account_fill_count", "_account_revision",
            ):
                if key in merged:
                    updated[key] = merged[key]
                else:
                    updated.pop(key, None)
            if merged.get("valuation_as_of") is not None:
                updated["valuation_as_of"] = merged["valuation_as_of"]
            elif "valuation_as_of" in merged:
                updated["valuation_as_of"] = None
            if updated.get("policy_unavailable") != merged.get("policy_unavailable"):
                if "policy_unavailable" in merged:
                    updated["policy_unavailable"] = merged["policy_unavailable"]
                else:
                    updated.pop("policy_unavailable", None)
                rows[index] = updated
                return rows, "replaced"
            if updated != row:
                rows[index] = updated
                return rows, "unchanged"
            if incoming_meas_older and policy_src is row and new_digest != old_digest:
                return rows, "ignored_stale"
            return rows, "unchanged"

        rows[index] = {**merged, "previous_digest": row.get("digest"),
                       "revision": int(row.get("revision") or 1) + 1}
        return rows, "replaced"
    rows.append({**base_stored, "revision": 1})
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
POLICY_RESOLVED_AT_KEY = "_pool_risk_policy_resolved_at"    # timestamp of the latest resolved read in POLICY_KEY
POLICY_HISTORY_KEY = "_pool_risk_policy_history"            # bounded per-day direct policy & failure provenance
LADDER_EVIDENCE_KEY = "_pool_risk_ladder_evidence"          # bounded pool-scoped monotonic ladder/pre-ladder evidence
_MAX_LADDER_EVIDENCE_POOLS = 8
_MAX_TRACKED_BINDINGS = 64
_MAX_PRE_LADDER_POLICY_REFS = 16
ACCOUNT_KEY = "_pool_risk_account_facts"       # last account facts (initial_cash, cash, fill_count)
ACCOUNT_OBSERVED_AT_KEY = "_pool_risk_account_observed_at"  # timestamp of the latest account facts in ACCOUNT_KEY
ACCOUNT_REVISION_KEY = "_pool_risk_account_revision"  # ledger revision of the facts in ACCOUNT_KEY, when published
ACCOUNT_DAYS_KEY = "_pool_risk_account_days"  # {binding, days: {Taipei day: newest book publication of that day}}
LAST_WRITE_KEY = "_pool_risk_snapshot_last_write"
_POLICY_FACT_KEYS = (
    "risk_policy_id", "risk_policy_version", "risk_policy_digest",
    "gross_limit", "max_leverage", "drawdown_risk_off", "drawdown_warn",
    "unavailable_reason",
)


def _taipei_date(created_at: Any) -> Optional[date]:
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


def _policy_content_key(policy: Mapping[str, Any]) -> str:
    payload = json.dumps(policy, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _current_runtime_binding_id(current: Mapping[str, Any]) -> Optional[str]:
    return str(current.get("runtime_binding_id") or current.get("binding_id") or "").strip() or None


def _current_resolved_day(current: Mapping[str, Any]) -> Optional[str]:
    stored = current.get(POLICY_KEY)
    rday = current.get(POLICY_RESOLVED_DAY_KEY)
    if isinstance(stored, Mapping) and stored.get("risk_policy_digest") and isinstance(rday, str) and rday:
        return rday
    return None


def _row_matches_current_binding(row: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    return _rows_share_binding(
        row,
        {
            "_runtime_binding_id": _current_runtime_binding_id(current),
            "persona_capital_binding_id": current.get("persona_capital_binding_id"),
        },
        retired_binding_ids=current.get("_retired_binding_ids"),
    )


def _row_policy_read_day(row: Mapping[str, Any]) -> Optional[str]:
    p_day = _taipei_date(_row_policy_observed_at(row))
    return p_day.isoformat() if p_day is not None else None


def _row_policy_provenance(row: Mapping[str, Any], *, resolved_day: Optional[str] = None) -> str:
    if _policy_resolved(row):
        as_of = row.get("as_of")
        read_day = _row_policy_read_day(row)
        if isinstance(as_of, str) and as_of and read_day is not None and read_day != as_of:
            return _PROV_CARRIED
        if "_policy_direct" in row:
            return _PROV_DIRECT if bool(row["_policy_direct"]) else _PROV_CARRIED
        if row.get("_backfilled"):
            return _PROV_CARRIED
        if isinstance(resolved_day, str) and bool(resolved_day) and as_of == resolved_day:
            return _PROV_DIRECT
        return _PROV_LEGACY_UNKNOWN
    if _policy_unavailable(row) and not row.get("_policy_absent"):
        return _PROV_FAILED
    return _PROV_ABSENT


def _row_policy_is_direct(row: Mapping[str, Any], *, resolved_day: Optional[str] = None) -> bool:
    return _row_policy_provenance(row, resolved_day=resolved_day) == _PROV_DIRECT


def _row_policy_observed_at(row: Mapping[str, Any]) -> Any:
    if "_policy_observed_at" in row:
        return row.get("_policy_observed_at")
    if "_policy_direct" in row:
        return None
    if isinstance(row.get("policy_unavailable"), Mapping):
        return None
    return row.get("_observed_at")


def _row_policy_failed_at(row: Mapping[str, Any]) -> Any:
    if "_policy_failed_at" in row:
        return row.get("_policy_failed_at")
    return row.get("_observed_at") or row.get("valuation_as_of")


def _iso_day_str(value: Any) -> Optional[str]:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _ladder_evidence_entry(
    current: Mapping[str, Any], pool_id: Any
) -> tuple[Optional[str], dict[str, dict[str, Any]], dict[str, Any], bool]:
    pool_str = str(pool_id).strip() if pool_id else ""
    if not pool_str:
        return None, {}, {}, False
    raw_store = current.get(LADDER_EVIDENCE_KEY)
    store: dict[str, dict[str, Any]] = {}
    if isinstance(raw_store, Mapping):
        for key, value in raw_store.items():
            if isinstance(key, str) and key.strip() and isinstance(value, Mapping):
                store[key.strip()] = dict(value)
    existed = pool_str in store
    entry = dict(store.get(pool_str) or {})
    return pool_str, store, entry, existed


def _save_ladder_evidence(
    current: dict[str, Any],
    store: dict[str, dict[str, Any]],
    pool_str: str,
    entry: dict[str, Any],
) -> None:
    store[pool_str] = entry
    if len(store) > _MAX_LADDER_EVIDENCE_POOLS:
        referenced = {
            str(r.get("pool_id")).strip()
            for r in (current.get(ROWS_KEY) or [])
            if isinstance(r, Mapping) and str(r.get("pool_id") or "").strip()
        }
        keep = [pool_str]
        for key in sorted(referenced):
            if key != pool_str and key in store and len(keep) < _MAX_LADDER_EVIDENCE_POOLS:
                keep.append(key)
        for key in sorted(store):
            if key not in keep and len(keep) < _MAX_LADDER_EVIDENCE_POOLS:
                keep.append(key)
        store = {k: store[k] for k in sorted(keep)}
    current[LADDER_EVIDENCE_KEY] = store


def _track_ladder_binding(entry: dict[str, Any], binding_id: Any) -> bool:
    bid = str(binding_id).strip() if binding_id else ""
    if not bid:
        return False
    raw_list = entry.get("tracked_bindings")
    tracked = [b.strip() for b in raw_list if isinstance(b, str) and b.strip()] if isinstance(raw_list, list) else []
    if bid in tracked:
        return False
    if len(tracked) >= _MAX_TRACKED_BINDINGS:
        if not entry.get("tracked_bindings_capped"):
            entry["tracked_bindings_capped"] = True
            return True
        return False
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
    record_unresolved_error: bool = False,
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
        if record_unresolved_error and unavail != "risk_policy_facts_missing":
            changed = _record_ladder_error_day(entry, obs_iso) or changed
        return changed
    if not raw.get("risk_policy_digest"):
        return changed
    pid = raw.get("risk_policy_id")
    ver = raw.get("risk_policy_version")
    dig = raw.get("risk_policy_digest")
    if (
        (unavail and unavail != "risk_policy_facts_missing")
        or not all(isinstance(v, str) and v.strip() for v in (pid, ver, dig))
    ):
        return _record_ladder_error_day(entry, obs_iso) or changed
    key = (pid.strip(), ver.strip(), dig.strip())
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


def _record_ladder_evidence(
    current: dict[str, Any],
    pool_id: Any,
    raw: Any,
    observed_at: Any,
    *,
    binding_id: Any = None,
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
    obs_day = _taipei_date(observed_at)
    obs_iso = obs_day.isoformat() if obs_day is not None else None
    changed = _track_ladder_binding(entry, binding_id)
    changed = _record_ladder_evidence_fact(entry, raw, obs_iso, record_unresolved_error=False) or changed
    if changed or not existed:
        _save_ladder_evidence(current, store, pool_str, entry)


def _mark_ladder_history_truncated(current: dict[str, Any], pool_id: Any) -> None:
    pool_str, store, entry, existed = _ladder_evidence_entry(current, pool_id)
    if pool_str is None:
        return
    if not entry.get("history_truncated") or not existed:
        entry["history_truncated"] = True
        _save_ladder_evidence(current, store, pool_str, entry)


def _harvest_policy_history_to_ladder_evidence(current: dict[str, Any]) -> None:
    """Preserve unresolved failures, ladder reads, and pre-ladder refs before clearing POLICY_HISTORY_KEY."""
    pool_id = current.get("capital_pool_id")
    history = current.get(POLICY_HISTORY_KEY)
    if not pool_id or not isinstance(history, Mapping):
        return
    days = history.get("days")
    if not isinstance(days, Mapping) or not days:
        return
    policies = history.get("policies") if isinstance(history.get("policies"), Mapping) else {}
    pool_str, store, entry, existed = _ladder_evidence_entry(current, pool_id)
    if pool_str is None:
        return
    changed = False
    if len(days) >= RETENTION_TRADING_DAYS and not entry.get("history_truncated"):
        entry["history_truncated"] = True
        changed = True
    for raw_day, day_entry in days.items():
        d_iso = _iso_day_str(raw_day)
        if not isinstance(day_entry, Mapping):
            changed = _record_ladder_error_day(entry, d_iso) or changed
            continue
        unavail = day_entry.get("u")
        if isinstance(unavail, Mapping) and unavail.get("reason") != "risk_policy_facts_missing":
            changed = _record_ladder_error_day(entry, d_iso) or changed
        pkey = day_entry.get("p")
        if pkey is not None:
            pol = policies.get(pkey) if isinstance(pkey, str) else None
            if not isinstance(pol, Mapping):
                changed = _record_ladder_error_day(entry, d_iso) or changed
            else:
                changed = _record_ladder_evidence_fact(
                    entry, pol, d_iso, record_unresolved_error=True
                ) or changed
    if changed or not existed:
        _save_ladder_evidence(current, store, pool_str, entry)


def _reset_stale_policy_meta_if_cleared(current: dict[str, Any]) -> None:
    if POLICY_KEY not in current:
        _harvest_policy_history_to_ladder_evidence(current)
        current.pop(POLICY_RESOLVED_DAY_KEY, None)
        current.pop(POLICY_RESOLVED_AT_KEY, None)
        current.pop(POLICY_HISTORY_KEY, None)
    if ACCOUNT_KEY not in current:
        current.pop(ACCOUNT_OBSERVED_AT_KEY, None)
        current.pop(ACCOUNT_REVISION_KEY, None)


def _nonneg_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _account_order(rev: Any, fills: Any, other_rev: Any, other_fills: Any) -> int:
    """Order two account facts of one binding: 1 newer, -1 older, 0 undecided (measurement time decides).

    The ledger revision orders publications, as ``runtime_summary._book_is_newer`` does for the official
    book; the fill count decides only when either side carries no revision or the revisions are equal.
    """
    for mine, theirs in ((_nonneg_int(rev), _nonneg_int(other_rev)), (_nonneg_int(fills), _nonneg_int(other_fills))):
        if mine is not None and theirs is not None and mine != theirs:
            return 1 if mine > theirs else -1
    return 0


def _account_record(facts: Any, at: Any) -> Optional[dict[str, Any]]:
    """One published book: its account values, ledger revision and whether it lists no position.

    ``flat`` is None when the publication does not say (unreadable book, no position list).
    """
    day = _taipei_date(at)
    if not isinstance(facts, Mapping) or day is None:
        return None
    initial_cash, cash = _finite(facts.get("initial_cash")), _finite(facts.get("cash"))
    fills, revision = _nonneg_int(facts.get("fill_count")), _nonneg_int(facts.get("ledger_revision"))
    reason = facts.get("unavailable_reason")
    if reason and revision is None:  # a refusal has no book version, so it can never rank against one
        return {"day": day.isoformat(), "at": at, "refused": True}
    readable = initial_cash is not None and initial_cash > 0 and cash is not None and fills is not None
    if not readable and revision is None and not reason:
        return None
    positions = facts.get("positions")
    return {
        "day": day.isoformat(), "at": at, "revision": revision, "fill_count": fills,
        "initial_cash": initial_cash if readable else None, "cash": cash if readable else None,
        "flat": len(positions) == 0 if readable and not reason and isinstance(positions, list) else None,
    }


def _record_replaces(record: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    order = _account_order(record["revision"], record["fill_count"], other["revision"], other["fill_count"])
    return order > 0 if order else _ts_replaces(record["at"], other["at"])


def _account_store(current: Mapping[str, Any]) -> dict[str, Any]:
    """The current runtime binding's ``days`` (newest version), ``refused`` (newest unversioned refusal
    time) and ``closed`` (a post-close event was projected), each keyed by Taipei day."""
    binding = _current_runtime_binding_id(current)
    stored = current.get(ACCOUNT_DAYS_KEY)
    if not isinstance(stored, Mapping) or stored.get("binding") != binding:
        return {"binding": binding, "days": {}}
    return dict(stored)


def _save_account_entry(current: dict[str, Any], section: str, day: str, value: Any) -> dict[str, Any]:
    store = _account_store(current)
    entries = {**(store.get(section) or {}), day: value}
    entries = {d: entries[d] for d in sorted(entries)[-RETENTION_TRADING_DAYS:]}
    current[ACCOUNT_DAYS_KEY] = {**store, section: entries}
    return entries


def _account_days(current: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The retained publications of the current runtime binding; another binding's are never read.

    A republication of the newest facts only advances ACCOUNT_OBSERVED_AT_KEY; it is read back here and
    saved to its day once another day's publication is recorded.
    """
    days = dict(_account_store(current).get("days") or {})
    at = current.get(ACCOUNT_OBSERVED_AT_KEY)
    observed_day = _taipei_date(at)
    record = days.get(observed_day.isoformat()) if observed_day is not None else None
    cached = current.get(ACCOUNT_KEY) or {}
    if (record is not None and _ts_is_older(record["at"], at)
            and record["revision"] == current.get(ACCOUNT_REVISION_KEY)
            and all(record[k] == cached.get(k) for k in ("initial_cash", "cash", "fill_count"))):
        days[record["day"]] = {**record, "at": at}
    return days


def _record_account(current: dict[str, Any], record: Optional[dict[str, Any]]) -> Optional[str]:
    """Keep ``record`` if it is the newest publication of its day. Returns the day when that changed."""
    if record is None:
        return None
    day = record["day"]
    if record.get("refused"):
        previous = (_account_store(current).get("refused") or {}).get(day)
        if previous is not None and not _ts_is_older(previous, record["at"]):
            return None
        _save_account_entry(current, "refused", day, record["at"])
        return day
    days = _account_days(current)
    if day in days:
        if days[day] == record or not _record_replaces(record, days[day]):
            return None
        republished = all(record[k] == days[day][k] for k in record if k != "at")
        if republished and _taipei_date(current.get(ACCOUNT_OBSERVED_AT_KEY)) == date.fromisoformat(day) \
                and days[day]["cash"] is not None:
            current[ACCOUNT_OBSERVED_AT_KEY] = record["at"]
            return day
    # The cache is about to move on: keep the republished time of the day it was holding.
    observed_day = _taipei_date(current.get(ACCOUNT_OBSERVED_AT_KEY))
    held = observed_day.isoformat() if observed_day is not None else None
    if held in days and held != day:
        _save_account_entry(current, "days", held, days[held])
    _publish_latest_account(current, _save_account_entry(current, "days", day, record))
    return day


def _publish_latest_account(current: dict[str, Any], days: Mapping[str, Mapping[str, Any]]) -> None:
    """ACCOUNT_KEY is the newest readable publication; ``as_of`` the day its values were first published."""
    latest: Optional[Mapping[str, Any]] = None
    for day in sorted(days):
        if days[day]["cash"] is not None and (latest is None or _record_replaces(days[day], latest)):
            latest = days[day]
    if latest is None:
        return
    values = {k: latest[k] for k in ("initial_cash", "cash", "fill_count")}
    as_of = latest["day"]
    for day in sorted((d for d in days if d < as_of), reverse=True):
        if any(days[day][k] != v for k, v in values.items()):
            break
        as_of = day
    current[ACCOUNT_KEY] = {**values, "as_of": as_of}
    current[ACCOUNT_OBSERVED_AT_KEY] = latest["at"]
    if latest["revision"] is not None:
        current[ACCOUNT_REVISION_KEY] = latest["revision"]
    else:
        current.pop(ACCOUNT_REVISION_KEY, None)


def _record_stored_book(current: dict[str, Any], book: Any) -> list[Optional[str]]:
    """Record the same binding's official ledger book and its standing refusal, and give a summary stored
    without day records its cache.

    The cached values are kept only when they are the book's own, which says what positions they had. The
    book's revision belongs to its latest publication, so the cache's earlier ``as_of`` day carries none.
    """
    if not isinstance(book, Mapping) or not book.get("binding_id") or book["binding_id"] != current.get("binding_id"):
        return []
    facts = {**(book.get("account_facts") or {}), "ledger_revision": book.get("revision")}
    record = _account_record(facts, book.get("event_time"))
    changed = []
    cached = current.get(ACCOUNT_KEY)
    if record is not None and not _account_days(current) and isinstance(cached, Mapping) and cached.get("as_of") \
            and all(cached.get(k) == record.get(k) for k in ("initial_cash", "cash", "fill_count")):
        at = current.get(ACCOUNT_OBSERVED_AT_KEY)
        day = _taipei_date(at)
        if day is None or day.isoformat() != cached["as_of"]:
            at = None
        _record_account(current, {**record, "day": cached["as_of"], "at": at, "revision": None})
    changed.append(_record_account(current, record))
    refusal = book.get("refusal")
    if isinstance(refusal, Mapping):
        refused = {"unavailable_reason": refusal.get("code")}
        changed.append(_record_account(current, _account_record(refused, refusal.get("at"))))
    return changed


def _select_account(current: Mapping[str, Any], day: date) -> Optional[dict[str, Any]]:
    """The one account fact selection for ``day``: the newest publication measured on or before it.

    Cash, position state, measurement time, revision and fill count all come from that one publication,
    so neither a later state nor an older republished one can vouch for ``day``.

    A refusal stays in force until that publication was measured after it (an older version never is
    selected, so it cannot lift it); until then the book is returned as not provably flat.
    """
    days = _account_days(current)
    chosen: Optional[dict[str, Any]] = None
    for key in sorted(days):
        if key <= day.isoformat() and (chosen is None or _record_replaces(days[key], chosen)):
            chosen = days[key]
    refused_at: Any = None
    for key, at in (_account_store(current).get("refused") or {}).items():
        if key <= day.isoformat() and (refused_at is None or _ts_is_older(refused_at, at)):
            refused_at = at
    if refused_at is None or (chosen is not None and _ts_is_older(refused_at, chosen["at"])):
        return chosen
    empty = {"day": day.isoformat(), "at": refused_at, "revision": None, "fill_count": None,
             "initial_cash": None, "cash": None}
    return {**(chosen or empty), "flat": None, "refused": True}


def _is_flat(record: Optional[Mapping[str, Any]]) -> bool:
    return record is not None and record["flat"] is True and record["cash"] is not None


def _reconcile_account_rows(
    current: Mapping[str, Any], rows: list[dict[str, Any]], *, pool_id: Any, from_day: str,
) -> list[tuple[str, str]]:
    """Re-select the account facts of existing rank-1 rows after the publications of ``from_day`` changed.

    Never creates a day and never touches an owner valuation (rank 2). A day whose selected publication
    does not prove a flat book goes back to the no-valuation placeholder.
    """
    changed: list[tuple[str, str]] = []
    for index, row in enumerate(rows):
        if (row.get("pool_id") != str(pool_id) or row.get("as_of", "") < from_day
                or row.get("_rank") != 1 or not _row_matches_current_binding(row, current)):
            continue
        day = date.fromisoformat(row["as_of"])
        record = _select_account(current, day)
        row_at = row.get("_observed_at")
        if record is None:
            continue
        # A backfilled row carries a later day's book, so it never outranks the selection for its own day.
        if not record.get("refused") and not row.get("_backfilled"):
            # A row stored without its measurement time is only corrected by a publication of its own day.
            if row_at is None and record["day"] != row["as_of"]:
                continue
            order = _account_order(record["revision"], record["fill_count"],
                                   row.get("_account_revision"), row.get("_account_fill_count"))
            if order < 0 or (order == 0 and row_at is not None and not _ts_is_older(row_at, record["at"])):
                continue
        history = {"previous_digest": row.get("digest"), "revision": int(row.get("revision") or 1) + 1}
        if not _is_flat(record) or (record["cash"] <= 0):
            placeholder = _base_row(day, {}, {}, row["pool_id"], row.get("persona_capital_binding_id"),
                                    row["calendar_basis"], "owner_valuation_missing")
            rows[index] = {**placeholder, **history, "_rank": 0,
                           **{k: row[k] for k in ("_runtime_binding_id",) if k in row}}
            changed.append((row["as_of"], "replaced"))
            continue
        cash, initial_cash = record["cash"], record["initial_cash"]
        updated = {**row, "_account_fill_count": record["fill_count"]}
        if record["at"] is not None:
            updated["_observed_at"] = record["at"]
        if record["revision"] is not None:
            updated["_account_revision"] = record["revision"]
        if "_policy_direct" not in row:  # the row's policy was read when it was measured, not at this correction
            updated["_policy_observed_at"] = _row_policy_observed_at(row)
        if (row.get("equity"), row.get("cash"), row.get("initial_cash")) == (cash, cash, initial_cash):
            rows[index] = updated
            continue
        updated.update(
            equity=cash, cash=cash, initial_cash=initial_cash, gross_notional=0.0, net_notional=0.0,
            top_name_notional=0.0, equity_basis="flat_cash_ledger", **history,
            nulls_base={k: v for k, v in (row.get("nulls_base") or {}).items()
                        if k not in ("equity", "cash", "gross_notional", "net_notional", "top_name_notional")},
        )
        rows[index] = updated
        changed.append((row["as_of"], "replaced"))
    return changed


def _record_policy_history(current: dict[str, Any], raw: Mapping[str, Any], basis: str, observed_at: Any) -> None:
    """Record per-Taipei-day direct policy reads and explicit failures within RETENTION_TRADING_DAYS."""
    obs_day = _taipei_date(observed_at)
    if obs_day is None:
        return
    obs_iso = obs_day.isoformat()
    existing = current.get(POLICY_HISTORY_KEY)
    policies: dict[str, dict[str, Any]] = (
        {k: dict(v) for k, v in existing["policies"].items() if isinstance(v, Mapping)}
        if isinstance(existing, Mapping) and isinstance(existing.get("policies"), Mapping)
        else {}
    )
    days: dict[str, dict[str, Any]] = (
        {k: dict(v) for k, v in existing["days"].items() if isinstance(v, Mapping)}
        if isinstance(existing, Mapping) and isinstance(existing.get("days"), Mapping)
        else {}
    )
    entry = dict(days.get(obs_iso) or {})
    if raw.get("unavailable_reason") and not raw.get("risk_policy_digest"):
        if "p" in entry and _ts_is_older(observed_at, entry.get("at")):
            return
        entry["u"] = _newer_unavailable(
            entry.get("u"), {"reason": raw["unavailable_reason"], "observed_at": observed_at}
        )
    elif raw.get("risk_policy_digest"):
        clean = {k: raw[k] for k in _POLICY_FACT_KEYS if k in raw and k != "unavailable_reason"}
        pkey = _policy_content_key(clean)
        if "p" not in entry or not _ts_is_older(observed_at, entry.get("at")):
            policies[pkey] = clean
            entry["p"] = pkey
            entry["b"] = basis
            entry["at"] = observed_at
        if isinstance(entry.get("u"), Mapping) and not _ts_is_older(entry.get("at"), entry["u"].get("observed_at")):
            entry.pop("u", None)
    else:
        return
    days[obs_iso] = entry
    if len(days) > RETENTION_TRADING_DAYS:
        _mark_ladder_history_truncated(current, current.get("capital_pool_id"))
        days = {d: days[d] for d in sorted(days)[-RETENTION_TRADING_DAYS:]}
    referenced = {e["p"] for e in days.values() if isinstance(e.get("p"), str)}
    policies = {k: v for k, v in policies.items() if k in referenced}
    current[POLICY_HISTORY_KEY] = {"policies": policies, "days": days}


def _policy_dict_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    ref = row.get("policy_ref") or {}
    policy_dict: dict[str, Any] = {
        "risk_policy_id": ref.get("risk_policy_id"),
        "risk_policy_version": ref.get("risk_policy_version"),
        "risk_policy_digest": ref.get("risk_policy_digest"),
        "_basis": ref.get("basis") or "last_valuation_event",
    }
    if row.get("gross_limit") is not None:
        policy_dict["gross_limit"] = row["gross_limit"]
    if row.get("drawdown_limit") is not None:
        policy_dict["drawdown_risk_off"] = row["drawdown_limit"]
    if row.get("drawdown_warn_limit") is not None:
        policy_dict["drawdown_warn"] = row["drawdown_warn_limit"]
    return policy_dict


def _collect_direct_policy_days(
    current: Mapping[str, Any],
    rows: Optional[Sequence[Mapping[str, Any]]],
    pool_id: Any,
    *,
    legacy_resolved_day: Optional[str] = None,
) -> dict[str, tuple[dict[str, Any], Any]]:
    """Map Taipei day ISO -> (policy_dict, observed_at) from rows, POLICY_KEY, and POLICY_HISTORY_KEY."""
    if POLICY_KEY not in current:
        return {}
    eff_resolved_day = legacy_resolved_day if legacy_resolved_day is not None else _current_resolved_day(current)
    out: dict[str, tuple[dict[str, Any], Any]] = {}
    if rows is not None and pool_id:
        pool_str = str(pool_id)
        for row in rows:
            if row.get("pool_id") != pool_str:
                continue
            if not _row_matches_current_binding(row, current):
                continue
            if _row_policy_provenance(row, resolved_day=eff_resolved_day) != _PROV_DIRECT:
                continue
            as_of = row.get("as_of")
            read_day = _row_policy_read_day(row)
            if isinstance(as_of, str) and as_of and (read_day is None or read_day == as_of):
                p_at = _row_policy_observed_at(row)
                if as_of not in out or _ts_replaces(p_at, out[as_of][1]):
                    out[as_of] = (_policy_dict_from_row(row), p_at)
    stored = current.get(POLICY_KEY)
    rday = current.get(POLICY_RESOLVED_DAY_KEY)
    rat = current.get(POLICY_RESOLVED_AT_KEY)
    if isinstance(stored, Mapping) and stored.get("risk_policy_digest") and isinstance(rday, str) and rday:
        clean = {k: v for k, v in stored.items() if k != "_unavailable"}
        clean["_basis"] = stored.get("_basis") or "last_valuation_event"
        if rday not in out or _ts_replaces(rat, out[rday][1]):
            out[rday] = (clean, rat)
    history = current.get(POLICY_HISTORY_KEY)
    if isinstance(history, Mapping):
        policies = history.get("policies") if isinstance(history.get("policies"), Mapping) else {}
        days = history.get("days") if isinstance(history.get("days"), Mapping) else {}
        for d_iso, entry in days.items():
            if not isinstance(entry, Mapping):
                continue
            pkey = entry.get("p")
            pol = policies.get(pkey) if isinstance(pkey, str) else None
            if not isinstance(pol, Mapping) or not pol.get("risk_policy_digest"):
                continue
            at = entry.get("at")
            if d_iso not in out or _ts_replaces(at, out[d_iso][1]):
                clean = dict(pol)
                clean["_basis"] = entry.get("b") or "last_valuation_event"
                out[d_iso] = (clean, at)
    return out


def _day_failure_from_history(
    current: Mapping[str, Any],
    rows: Optional[Sequence[Mapping[str, Any]]],
    pool_id: Any,
    day_iso: str,
) -> Optional[dict[str, Any]]:
    """Return the newest explicit failure recorded for ``day_iso``, if any."""
    found: Optional[dict[str, Any]] = None
    history = current.get(POLICY_HISTORY_KEY)
    if isinstance(history, Mapping) and isinstance(history.get("days"), Mapping):
        entry = history["days"].get(day_iso)
        if isinstance(entry, Mapping) and isinstance(entry.get("u"), Mapping):
            found = _newer_unavailable(found, entry["u"])
    stored = current.get(POLICY_KEY)
    if isinstance(stored, Mapping) and isinstance(stored.get("_unavailable"), Mapping):
        unavail = stored["_unavailable"]
        unavail_day = _taipei_date(unavail.get("observed_at"))
        if unavail_day is not None and unavail_day.isoformat() == day_iso:
            found = _newer_unavailable(found, unavail)
    if rows is not None and pool_id:
        pool_str = str(pool_id)
        for row in rows:
            if row.get("pool_id") != pool_str or row.get("as_of") != day_iso:
                continue
            if not _row_matches_current_binding(row, current):
                continue
            if isinstance(row.get("policy_unavailable"), Mapping):
                found = _newer_unavailable(found, row["policy_unavailable"])
            elif _policy_unavailable(row) and not row.get("_policy_absent"):
                found = _newer_unavailable(
                    found,
                    {
                        "reason": row["policy_ref"]["unavailable_reason"],
                        "observed_at": _row_policy_failed_at(row),
                    },
                )
    return found


def _store_policy(current: dict[str, Any], raw: Mapping[str, Any], basis: str, observed_at: Any) -> None:
    """Keep the last resolved policy facts; record per-day history without regressing POLICY_KEY."""
    _reset_stale_policy_meta_if_cleared(current)
    _record_policy_history(current, raw, basis, observed_at)
    _record_ladder_evidence(current, current.get("capital_pool_id"), raw, observed_at)
    stored = current.get(POLICY_KEY)
    had_resolved = isinstance(stored, Mapping) and bool(stored.get("risk_policy_digest"))
    if raw.get("unavailable_reason") and not raw.get("risk_policy_digest"):
        if had_resolved:
            prev_rat = current.get(POLICY_RESOLVED_AT_KEY)
            if _ts_is_older(observed_at, prev_rat):
                return
            if prev_rat is None and isinstance(current.get(POLICY_RESOLVED_DAY_KEY), str):
                obs_day = _taipei_date(observed_at)
                if obs_day is not None and obs_day.isoformat() < current[POLICY_RESOLVED_DAY_KEY]:
                    return
            prev = stored.get("_unavailable")
            if isinstance(prev, Mapping) and _ts_is_older(observed_at, prev.get("observed_at")):
                return
            current[POLICY_KEY] = {**stored, "_unavailable": {"reason": raw["unavailable_reason"],
                                                              "observed_at": observed_at}}
            return
        prev = stored.get("_unavailable") if isinstance(stored, Mapping) else None
        if isinstance(prev, Mapping) and _ts_is_older(observed_at, prev.get("observed_at")):
            return
        unavail_entry: dict[str, Any] = {**{k: raw[k] for k in _POLICY_FACT_KEYS if k in raw}, "_basis": basis}
        if observed_at:
            unavail_entry["_unavailable"] = {"reason": raw["unavailable_reason"], "observed_at": observed_at}
        current[POLICY_KEY] = unavail_entry
        current.pop(POLICY_RESOLVED_DAY_KEY, None)
        current.pop(POLICY_RESOLVED_AT_KEY, None)
        return
    obs_day = _taipei_date(observed_at)
    obs_iso = obs_day.isoformat() if obs_day is not None else None
    if had_resolved:
        prev_day = current.get(POLICY_RESOLVED_DAY_KEY)
        prev_at = current.get(POLICY_RESOLVED_AT_KEY)
        if obs_iso is not None and isinstance(prev_day, str):
            if prev_day > obs_iso:
                return
            if prev_day == obs_iso and _ts_is_older(observed_at, prev_at):
                return
        elif _ts_is_older(observed_at, prev_at):
            return
    new_stored: dict[str, Any] = {**{k: raw[k] for k in _POLICY_FACT_KEYS if k in raw}, "_basis": basis}
    if isinstance(stored, Mapping) and isinstance(stored.get("_unavailable"), Mapping):
        prev_unavail = stored["_unavailable"]
        if _ts_is_older(observed_at, prev_unavail.get("observed_at")):
            new_stored["_unavailable"] = dict(prev_unavail)
    current[POLICY_KEY] = new_stored
    if obs_iso is not None:
        current[POLICY_RESOLVED_DAY_KEY] = obs_iso
    elif not had_resolved:
        current.pop(POLICY_RESOLVED_DAY_KEY, None)
    if observed_at:
        current[POLICY_RESOLVED_AT_KEY] = observed_at
    elif not had_resolved:
        current.pop(POLICY_RESOLVED_AT_KEY, None)


def _idle_policy_facts(
    current: Mapping[str, Any],
    day: date,
    *,
    event_policy: Optional[Mapping[str, Any]] = None,
    event_basis: Optional[str] = None,
    event_created_at: Any = None,
    rows: Optional[Sequence[Mapping[str, Any]]] = None,
    pool_id: Any = None,
    legacy_resolved_day: Optional[str] = None,
) -> tuple[Optional[dict[str, Any]], Optional[Any], Optional[Any], Optional[bool], bool]:
    """Policy facts and provenance for an idle row on ``day``.

    Returns ``(policy_facts, unavail_observed_at, policy_observed_at, policy_direct, policy_absent)``.

    Uses actual same-day resolution (from ``event_policy``, rows, ``POLICY_KEY``, or
    ``POLICY_HISTORY_KEY``) ahead of carryover. An explicit same-day failure without an actual
    same-day resolution fails closed. A legacy row with unknown provenance is preserved on
    indirect/absent events without being promoted to a direct read. Backfilled days never borrow
    a future policy and preserve their own same-day failures while excluding other days' errors.
    """
    eff_resolved_day = legacy_resolved_day if legacy_resolved_day is not None else _current_resolved_day(current)
    stored = current.get(POLICY_KEY)
    day_iso = day.isoformat()
    day_u = _day_failure_from_history(current, rows, pool_id, day_iso)
    event_failed = (
        isinstance(event_policy, Mapping)
        and bool(event_policy.get("unavailable_reason"))
        and not event_policy.get("risk_policy_digest")
    )
    if isinstance(event_policy, Mapping) and event_policy.get("risk_policy_digest"):
        basis = (
            event_basis
            or (stored.get("_basis") if isinstance(stored, Mapping) else None)
            or "last_valuation_event"
        )
        event_clean = {k: event_policy[k] for k in _POLICY_FACT_KEYS if k in event_policy}
        event_clean["_basis"] = basis
        if day_u is not None and _ts_is_older(event_created_at, day_u.get("observed_at")):
            event_clean["_unavailable"] = dict(day_u)
            return event_clean, day_u.get("observed_at"), event_created_at, True, False
        return event_clean, None, event_created_at, True, False

    direct_days = _collect_direct_policy_days(current, rows, pool_id, legacy_resolved_day=legacy_resolved_day)
    same_day = direct_days.get(day_iso)

    if event_failed:
        if same_day is not None:
            same_pol, same_at = same_day
            inc_unavail = {
                "reason": event_policy.get("unavailable_reason"),
                "observed_at": event_created_at,
            }
            merged_unavail = _newer_unavailable(day_u, inc_unavail)
            resolved_with_unavail = dict(same_pol)
            if merged_unavail is not None and (
                not event_created_at
                or same_at is None
                or not _ts_is_older(merged_unavail.get("observed_at"), same_at)
            ):
                resolved_with_unavail["_unavailable"] = merged_unavail
                return resolved_with_unavail, merged_unavail.get("observed_at"), same_at, True, False
            return resolved_with_unavail, None, same_at, True, False
        return {"unavailable_reason": event_policy.get("unavailable_reason")}, event_created_at, None, False, False

    if same_day is not None:
        same_pol, same_at = same_day
        pol_copy = dict(same_pol)
        if day_u is not None and (
            same_at is None or _ts_is_older(same_at, day_u.get("observed_at"))
        ):
            pol_copy["_unavailable"] = dict(day_u)
            return pol_copy, day_u.get("observed_at"), same_at, True, False
        return pol_copy, None, same_at, True, False

    if day_u is not None:
        return (
            {"unavailable_reason": day_u.get("reason") or "risk_policy_facts_missing"},
            day_u.get("observed_at"),
            None,
            False,
            False,
        )

    if POLICY_KEY in current and rows is not None and pool_id:
        pool_str = str(pool_id)
        for row in rows:
            if (
                row.get("pool_id") == pool_str
                and row.get("as_of") == day_iso
                and _row_matches_current_binding(row, current)
                and _row_policy_provenance(row, resolved_day=eff_resolved_day) == _PROV_LEGACY_UNKNOWN
            ):
                return _policy_dict_from_row(row), None, _row_policy_observed_at(row), None, False

    prior_days = [d for d in direct_days if d < day_iso]
    legacy_prior_row: Optional[Mapping[str, Any]] = None
    if POLICY_KEY in current and rows is not None and pool_id:
        pool_str = str(pool_id)
        for row in rows:
            as_of = row.get("as_of")
            if (
                row.get("pool_id") != pool_str
                or not isinstance(as_of, str)
                or as_of >= day_iso
                or not _row_matches_current_binding(row, current)
                or _row_policy_provenance(row, resolved_day=eff_resolved_day) != _PROV_LEGACY_UNKNOWN
            ):
                continue
            if legacy_prior_row is None or as_of > legacy_prior_row["as_of"]:
                legacy_prior_row = row
    if legacy_prior_row is not None and (not prior_days or legacy_prior_row["as_of"] > max(prior_days)):
        return _policy_dict_from_row(legacy_prior_row), None, _row_policy_observed_at(legacy_prior_row), False, False
    if prior_days:
        prior_pol, prior_at = direct_days[max(prior_days)]
        return dict(prior_pol), None, prior_at, False, False

    if isinstance(stored, Mapping) and stored.get("risk_policy_digest") and current.get(POLICY_RESOLVED_DAY_KEY) is None:
        clean = {k: v for k, v in stored.items() if k != "_unavailable"}
        clean["_basis"] = stored.get("_basis") or "last_valuation_event"
        return clean, None, current.get(POLICY_RESOLVED_AT_KEY), False, False

    if isinstance(stored, Mapping) and not stored.get("risk_policy_digest"):
        unavail = stored.get("_unavailable") if isinstance(stored.get("_unavailable"), Mapping) else None
        if unavail is None or _taipei_date(unavail.get("observed_at")) is None:
            basis = stored.get("_basis") or "last_valuation_event"
            return {**stored, "_basis": basis}, None, None, False, False
    return None, None, None, False, True


def _apply_policy_to_row(
    row: Mapping[str, Any],
    policy_facts: Optional[Mapping[str, Any]],
    *,
    policy_observed_at: Any,
    policy_direct: Optional[bool],
    policy_absent: bool,
    policy_failed_at: Any = None,
) -> dict[str, Any]:
    ref, gross_limit, dd_limit, dd_warn, policy_nulls, unavail = _extract_policy_fields(policy_facts)
    updated = {
        k: v
        for k, v in row.items()
        if k not in ("policy_unavailable", "previous_digest", "revision", "digest",
                     "_policy_observed_at", "_policy_direct", "_policy_absent", "_policy_failed_at")
    }
    updated["policy_ref"] = ref
    updated["gross_limit"] = gross_limit
    updated["drawdown_limit"] = dd_limit
    updated["drawdown_warn_limit"] = dd_warn
    nulls = {k: v for k, v in (row.get("nulls_base") or {}).items() if k not in _POLICY_NULL_KEYS}
    nulls.update(policy_nulls)
    updated["nulls_base"] = nulls
    resolved = _policy_resolved(updated)
    _write_policy_meta(
        updated,
        policy_observed_at=policy_observed_at,
        policy_direct=policy_direct,
        policy_absent=policy_absent,
        policy_failed_at=(
            policy_failed_at
            if (not resolved and not policy_absent and _policy_unavailable(updated))
            else None
        ),
    )
    if resolved and unavail is not None:
        updated["policy_unavailable"] = unavail
    return updated


def _reconcile_policy_rows(
    current: Mapping[str, Any],
    rows: list[dict[str, Any]],
    *,
    pool_id: Any,
    policy_day: Optional[date],
    has_resolved: bool,
    legacy_resolved_day: Optional[str] = None,
) -> list[tuple[str, str]]:
    """Reconcile affected same-day rank=2 and rank=1 carried/backfilled rows after policy/failure events."""
    reconciled: list[tuple[str, str]] = []
    pool_str = str(pool_id)
    policy_day_iso = policy_day.isoformat() if policy_day is not None else None
    eff_resolved_day = legacy_resolved_day if legacy_resolved_day is not None else _current_resolved_day(current)
    direct_days = _collect_direct_policy_days(current, rows, pool_id, legacy_resolved_day=eff_resolved_day)
    for index, row in enumerate(rows):
        if row.get("pool_id") != pool_str or not _row_matches_current_binding(row, current):
            continue
        row_rank = int(row.get("_rank", 0) or 0)
        row_as_of = row["as_of"]
        is_same_day = policy_day_iso is not None and row_as_of == policy_day_iso
        row_prov = _row_policy_provenance(row, resolved_day=eff_resolved_day)
        if row_rank >= 2:
            if not is_same_day:
                continue
            same_day = direct_days.get(row_as_of)
            day_u = _day_failure_from_history(current, rows, pool_id, row_as_of)
            row_p_at = _row_policy_observed_at(row)
            if same_day is not None:
                same_pol, same_at = same_day
                if (
                    row_prov == _PROV_DIRECT
                    and not _ts_is_older(row_p_at, same_at)
                    and not (row_p_at is None and same_at is not None)
                ):
                    target_unavail = (
                        dict(day_u)
                        if (day_u is not None and (row_p_at is None or _ts_is_older(row_p_at, day_u.get("observed_at"))))
                        else None
                    )
                    if row.get("policy_unavailable") != target_unavail:
                        updated_row = dict(row)
                        if target_unavail is not None:
                            updated_row["policy_unavailable"] = target_unavail
                        else:
                            updated_row.pop("policy_unavailable", None)
                        updated_row["revision"] = int(row.get("revision") or 1)
                        rows[index] = updated_row
                        reconciled.append((row_as_of, "replaced"))
                    continue
                pol_copy = dict(same_pol)
                if day_u is not None and (same_at is None or _ts_is_older(same_at, day_u.get("observed_at"))):
                    pol_copy["_unavailable"] = dict(day_u)
                updated = _apply_policy_to_row(
                    row,
                    pol_copy,
                    policy_observed_at=same_at,
                    policy_direct=True,
                    policy_absent=False,
                )
            elif day_u is not None and row_prov != _PROV_DIRECT:
                updated = _apply_policy_to_row(
                    row,
                    {"unavailable_reason": day_u.get("reason") or "risk_policy_facts_missing"},
                    policy_observed_at=None,
                    policy_direct=False,
                    policy_absent=False,
                    policy_failed_at=day_u.get("observed_at"),
                )
            else:
                continue
        elif row_rank == 1:
            if not is_same_day:
                if not has_resolved or row_prov in (_PROV_DIRECT, _PROV_LEGACY_UNKNOWN, _PROV_FAILED):
                    continue
                if policy_day_iso is not None and row_as_of < policy_day_iso:
                    continue
            row_day = date.fromisoformat(row_as_of)
            t_pol, t_unavail_at, t_at, t_direct, t_absent = _idle_policy_facts(
                current,
                row_day,
                rows=rows,
                pool_id=pool_id,
                legacy_resolved_day=eff_resolved_day,
            )
            if is_same_day and row_prov == _PROV_DIRECT:
                row_p_at = _row_policy_observed_at(row)
                if (
                    t_direct is not True
                    or _ts_is_older(t_at, row_p_at)
                    or (t_at is None and row_p_at is not None)
                ):
                    continue
            if is_same_day and row_prov == _PROV_LEGACY_UNKNOWN:
                t_failed = (
                    isinstance(t_pol, Mapping)
                    and bool(t_pol.get("unavailable_reason"))
                    and not t_pol.get("risk_policy_digest")
                    and not t_absent
                )
                if t_direct is not True and not t_failed:
                    continue
            updated = _apply_policy_to_row(
                row,
                t_pol,
                policy_observed_at=t_at,
                policy_direct=t_direct,
                policy_absent=t_absent,
                policy_failed_at=t_unavail_at if not t_absent else None,
            )
        else:
            continue
        old_digest = row.get("digest") or _digest(row)
        new_digest = _digest(updated)
        if new_digest != old_digest:
            updated["previous_digest"] = row.get("digest")
            updated["revision"] = int(row.get("revision") or 1) + 1
            rows[index] = updated
            reconciled.append((row_as_of, "replaced"))
        elif updated.get("policy_unavailable") != row.get("policy_unavailable"):
            updated["revision"] = int(row.get("revision") or 1)
            if "digest" in row:
                updated["digest"] = row["digest"]
            if "previous_digest" in row:
                updated["previous_digest"] = row["previous_digest"]
            rows[index] = updated
            reconciled.append((row_as_of, "replaced"))
        elif any((k in updated) != (k in row) or updated.get(k) != row.get(k)
                 for k in ("_policy_observed_at", "_policy_direct", "_policy_absent", "_policy_failed_at")):
            for keep_key in ("digest", "previous_digest", "revision"):
                if keep_key in row:
                    updated[keep_key] = row[keep_key]
            rows[index] = updated
    return reconciled


def _idle_measurement(
    current: Mapping[str, Any], day: date,
) -> tuple[bool, Optional[dict[str, Any]], Any, Optional[int], Optional[int]]:
    """``(never_filled, valuation, measured_at, fill_count, revision)`` of ``day``'s flat book.

    ``valuation`` is None unless the book is provably flat on ``day``.
    """
    known = [o for o in current.get("quarter_equity_observations") or [] if o.get("status") == "known"]
    valuation = known[-1] if known else None
    account = current.get(ACCOUNT_KEY) if isinstance(current.get(ACCOUNT_KEY), Mapping) else None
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
    selected = _select_account(current, day)
    book_flat = (current.get("positions_status") != "unavailable" and isinstance(current.get("positions"), list)
                 and current.get("position_count") == 0 and len(current["positions"]) == 0)
    if never_filled:
        # No fill ever: the account held nothing on any day, unless that day's own publication says otherwise.
        flat = book_flat and (selected is None or _is_flat(selected))
    else:
        # The newest publication is the current state, so the projected book must agree it is flat.
        flat = _is_flat(selected) and (book_flat or selected != _select_account(current, date.max))

    idle_valuation: Optional[dict[str, Any]] = None
    idle_meas_at: Any = None
    idle_meas_fc: Optional[int] = None
    idle_meas_rev: Optional[int] = None
    if flat:
        if never_filled:
            init_cash = _finite((account or {}).get("initial_cash"))
            if init_cash is not None and init_cash > 0:
                idle_valuation = {
                    **(valuation or {}),
                    "initial_cash": init_cash,
                    "cash": init_cash,
                    "equity": init_cash,
                }
                measured = selected or {}
                idle_meas_at, idle_meas_rev = measured.get("at"), measured.get("revision")
                idle_meas_fc = measured.get("fill_count", (account or {}).get("fill_count"))
            else:
                init_cash = _finite((valuation or {}).get("initial_cash"))
                if init_cash is not None and init_cash > 0:
                    idle_valuation = {
                        **(valuation or {}),
                        "initial_cash": init_cash,
                        "cash": init_cash,
                        "equity": init_cash,
                    }
                    val_as_of_raw = (valuation or {}).get("as_of")
                    val_as_of_day = _taipei_date(val_as_of_raw)
                    if val_as_of_raw and (val_as_of_day is None or val_as_of_day <= day):
                        idle_meas_at = val_as_of_raw
                    val_raw_fc = (valuation or {}).get("fill_count")
                    if isinstance(val_raw_fc, int) and not isinstance(val_raw_fc, bool) and val_raw_fc >= 0:
                        idle_meas_fc = val_raw_fc
        else:
            val_as_of = _parse(valuation.get("as_of")) if valuation else None
            val_day = val_as_of.astimezone(ZoneInfo(_CLOSES[_DEFAULT_MARKET][0])).date() if val_as_of else None
            usable_val = valuation if (valuation is not None and (val_day is None or val_day <= day)) else None
            usable_acc = selected
            if usable_val is not None or usable_acc is not None:
                cand: dict[str, Any] = dict(usable_val or {})
                used_acc = False
                if usable_acc is not None:
                    val_fc = usable_val.get("fill_count") if isinstance(usable_val, Mapping) else None
                    if usable_val is None or not isinstance(val_fc, int) or usable_acc["fill_count"] >= val_fc:
                        cand["initial_cash"] = usable_acc["initial_cash"]
                        cand["cash"] = usable_acc["cash"]
                        cand["equity"] = usable_acc["cash"]
                        used_acc = True
                if _finite(cand.get("equity")) is not None and _finite(cand.get("equity")) > 0:
                    idle_valuation = cand
                    if used_acc:
                        idle_meas_fc = usable_acc["fill_count"]
                        idle_meas_rev = usable_acc["revision"]
                        idle_meas_at = usable_acc["at"]
                    elif usable_val is not None:
                        idle_meas_at = usable_val.get("as_of")
                        val_raw_fc = usable_val.get("fill_count")
                        if isinstance(val_raw_fc, int) and not isinstance(val_raw_fc, bool) and val_raw_fc >= 0:
                            idle_meas_fc = val_raw_fc
    return never_filled, idle_valuation, idle_meas_at, idle_meas_fc, idle_meas_rev


def _rebuild_closed_days(
    current: Mapping[str, Any], rows: list[dict[str, Any]], *, pool_id: Any, binding: Any, from_day: str,
    metadata: Mapping[str, Any], holidays: set[date], resolved_day: Optional[str],
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """Add the flat row of a day whose close was projected before the publication that proves it flat.

    A day without a post-close event is never created, and a valued row (rank 1 or 2) is left alone.
    """
    outcomes: list[tuple[str, str]] = []
    for day_iso in sorted(d for d in _account_store(current).get("closed") or {} if d >= from_day):
        if any(r["as_of"] == day_iso and r["pool_id"] == str(pool_id) and r.get("_rank", 0) >= 1
               and _row_matches_current_binding(r, current) for r in rows):
            continue
        day = date.fromisoformat(day_iso)
        never_filled, valuation, at, fills, revision = _idle_measurement(current, day)
        if valuation is None:
            continue
        policy, unavail_at, policy_at, policy_direct, policy_absent = _idle_policy_facts(
            current, day, rows=rows, pool_id=pool_id, legacy_resolved_day=resolved_day)
        meta = {k: v for k, v in (metadata or {}).items() if k != "risk_policy_facts"}
        if policy is not None:
            meta["risk_policy_facts"] = policy
        base, _ = build_idle_base(day=day, valuation=valuation, metadata=meta, pool_id=pool_id,
                                  binding=binding, holidays=holidays, never_filled=never_filled)
        if base is None:
            continue
        rows, outcome = upsert(
            rows, base, rank=1, observed_at=at, account_fill_count=fills, account_revision=revision,
            policy_observed_at=policy_at, policy_direct=policy_direct, policy_absent=policy_absent,
            policy_failed_at=unavail_at if _policy_unavailable(base) and not policy_absent else None,
            existing_policy_resolved_day=resolved_day,
            runtime_binding_id=_current_runtime_binding_id(current),
            retired_binding_ids=current.get("_retired_binding_ids"),
        )
        if outcome in ("inserted", "replaced"):
            outcomes.append((day_iso, outcome))
    return rows, outcomes


def apply_event(current: dict[str, Any], event: Mapping[str, Any], *, observation: Optional[Mapping[str, Any]],
                metadata: Mapping[str, Any], prior_book: Any = None) -> None:
    """Fold one event into the summary's snapshot rows. Never raises into the projection path.

    ``prior_book`` is the ledger book the summary held before this event replaced it.
    """
    try:
        _apply_event(current, event, observation=observation, metadata=metadata, prior_book=prior_book)
    except Exception as exc:  # noqa: BLE001 - measurement must never break telemetry ingest
        current["pool_risk_snapshot_error"] = type(exc).__name__


def _apply_event(current, event, *, observation, metadata, prior_book) -> None:
    if str(current.get("deployment_stage") or "").lower() != "paper":
        return
    _reset_stale_policy_meta_if_cleared(current)
    runtime_binding_id = _current_runtime_binding_id(current)
    retired_binding_ids = current.get("_retired_binding_ids")
    prior_resolved_day = _current_resolved_day(current)
    pool_id = current.get("capital_pool_id")
    if pool_id:
        raw_meta_policy = (metadata or {}).get("risk_policy_facts")
        if isinstance(raw_meta_policy, Mapping):
            _record_ladder_evidence(
                current, pool_id, raw_meta_policy, event.get("created_at"), binding_id=runtime_binding_id
            )
        elif (
            isinstance(current.get(LADDER_EVIDENCE_KEY), Mapping)
            and str(pool_id).strip() in current[LADDER_EVIDENCE_KEY]
        ):
            pool_str, ev_store, ev_entry, ev_existed = _ladder_evidence_entry(current, pool_id)
            if pool_str is not None and _track_ladder_binding(ev_entry, runtime_binding_id):
                _save_ladder_evidence(current, ev_store, pool_str, ev_entry)
            elif pool_str is not None and not ev_existed:
                _save_ladder_evidence(current, ev_store, pool_str, ev_entry)
    binding = current.get("persona_capital_binding_id")
    rows: list[dict[str, Any]] = [dict(r) for r in current.get(ROWS_KEY) or []]
    holidays = {date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []}
    outcomes: list[tuple[str, str]] = []
    event_type = str(event.get("event_type") or "")
    policy_event_day: Optional[date] = None
    policy_event_resolved = False
    pnl_row_day: Optional[date] = None

    account_days_changed: list[Optional[str]] = []
    if event_type in ("runtime_state_snapshot", "heartbeat"):
        # The replaced book first: a summary stored without day records holds its version nowhere else.
        for book in (prior_book, current.get("ledger_book")):
            account_days_changed += _record_stored_book(current, book)
        account_days_changed.append(
            _record_account(current, _account_record(metadata.get("account_facts"), event.get("created_at"))))
        raw_policy = metadata.get("risk_policy_facts")
        if isinstance(raw_policy, Mapping) and (
            raw_policy.get("risk_policy_digest") or raw_policy.get("unavailable_reason")
        ):
            basis_name = "runtime_state_snapshot" if event_type == "runtime_state_snapshot" else "last_valuation_event"
            _store_policy(current, raw_policy, basis_name, event.get("created_at"))
            policy_event_day = _taipei_date(event.get("created_at"))
            policy_event_resolved = bool(raw_policy.get("risk_policy_digest"))

    if (event_type == "pnl_snapshot" and observation and observation.get("status") == "known"):
        new_holidays, _ = holidays_from_marks(observation.get("mark_refs") or [])
        holidays |= new_holidays
        facts = metadata.get("risk_policy_facts")
        has_policy_facts = isinstance(facts, Mapping) and bool(
            facts.get("risk_policy_digest") or facts.get("unavailable_reason")
        )
        if has_policy_facts:
            _store_policy(current, facts, "last_valuation_event", event.get("created_at"))
            policy_event_day = _taipei_date(event.get("created_at"))
            policy_event_resolved = bool(facts.get("risk_policy_digest"))
        base, reason = build_base(valuation=observation, metadata=metadata, pool_id=pool_id,
                                  binding=binding, event_created_at=event.get("created_at"))
        if base is not None:
            pnl_row_day = date.fromisoformat(base["as_of"])
            read_day = _taipei_date(event.get("created_at"))
            same_day_policy = has_policy_facts and read_day is not None and read_day == pnl_row_day
            if not same_day_policy:
                base = _apply_policy_to_row(
                    base,
                    None,
                    policy_observed_at=None,
                    policy_direct=False,
                    policy_absent=True,
                )
                resolved_base = False
            else:
                resolved_base = _policy_resolved(base)
            rows, outcome = upsert(
                rows,
                base,
                rank=2,
                observed_at=event.get("created_at"),
                policy_observed_at=event.get("created_at") if resolved_base else None,
                policy_direct=resolved_base,
                policy_absent=not same_day_policy,
                policy_failed_at=event.get("created_at") if (same_day_policy and not resolved_base) else None,
                existing_policy_resolved_day=prior_resolved_day,
                runtime_binding_id=runtime_binding_id,
                retired_binding_ids=retired_binding_ids,
            )
            if outcome in ("inserted", "replaced"):
                outcomes.append((base["as_of"], outcome))
        else:
            current["pool_risk_snapshot_last_skip"] = reason

    day = _taipei_day_after_close(event.get("created_at"))
    closing = day is not None and bool(pool_id) and is_trading_day(day, holidays)
    if closing and day.isoformat() not in (_account_store(current).get("closed") or {}):
        _save_account_entry(current, "closed", day.isoformat(), 1)
    if closing and not any(
            r["as_of"] == day.isoformat() and r["pool_id"] == str(pool_id) and r.get("_rank", 0) >= 2
            and _row_matches_current_binding(r, current) for r in rows):
        account = current.get(ACCOUNT_KEY) if isinstance(current.get(ACCOUNT_KEY), Mapping) else None
        raw_event_policy = (metadata or {}).get("risk_policy_facts")
        idle_policy, idle_unavail_at, idle_policy_at, idle_policy_direct, idle_policy_absent = _idle_policy_facts(
            current,
            day,
            event_policy=raw_event_policy,
            event_basis=(
                "runtime_state_snapshot"
                if event_type == "runtime_state_snapshot"
                else "last_valuation_event"
            ),
            event_created_at=event.get("created_at"),
            rows=rows,
            pool_id=pool_id,
            legacy_resolved_day=prior_resolved_day,
        )
        idle_meta = dict(metadata or {})
        if idle_policy is not None:
            # Heartbeats carry no policy. The limits in force are the last bound policy a valuation or
            # runtime_state_snapshot stamped; the row says so rather than presenting it as stamped at this close.
            idle_meta["risk_policy_facts"] = idle_policy
        else:
            idle_meta.pop("risk_policy_facts", None)
        never_filled, idle_valuation, idle_meas_at, idle_meas_fc, idle_meas_rev = _idle_measurement(current, day)
        if idle_valuation is not None:
            base, _ = build_idle_base(day=day, valuation=idle_valuation, metadata=idle_meta, pool_id=pool_id,
                                      binding=binding, holidays=holidays, never_filled=never_filled)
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
                backfill_days: list[date] = []
                while cursor < day:
                    if is_trading_day(cursor, holidays):
                        backfill_days.append(cursor)
                    cursor += timedelta(days=1)
                for b_day in backfill_days[-(RETENTION_TRADING_DAYS - 1):]:
                    existing_past = next(
                        (r for r in rows if r["as_of"] == b_day.isoformat() and r["pool_id"] == str(pool_id)),
                        None,
                    )
                    if (
                        existing_past is not None
                        and existing_past.get("_rank", 0) >= 1
                        and (not existing_past.get("_backfilled") or _policy_resolved(existing_past))
                    ):
                        continue
                    past_book = _select_account(current, b_day)
                    if past_book is not None and not _is_flat(past_book):
                        continue  # that day's own publication (or refusal) outranks a later flat book
                    back_policy, back_unavail_at, back_policy_at, back_policy_direct, back_policy_absent = _idle_policy_facts(
                        current, b_day, rows=rows, pool_id=pool_id,
                        legacy_resolved_day=prior_resolved_day,
                    )
                    back_meta = dict(idle_meta)
                    if back_policy is not None:
                        back_meta["risk_policy_facts"] = back_policy
                    else:
                        back_meta.pop("risk_policy_facts", None)
                    back, _ = build_idle_base(day=b_day, valuation=idle_valuation, metadata=back_meta,
                                              pool_id=pool_id, binding=binding, holidays=holidays,
                                              never_filled=True)
                    if back is not None:
                        rows, outcome = upsert(
                            rows,
                            back,
                            rank=1,
                            observed_at=idle_meas_at,
                            account_fill_count=idle_meas_fc,
                            account_revision=idle_meas_rev,
                            backfilled=True,
                            policy_observed_at=back_policy_at,
                            policy_direct=back_policy_direct,
                            policy_absent=back_policy_absent,
                            policy_failed_at=(
                                back_unavail_at
                                if (_policy_unavailable(back) and not back_policy_absent)
                                else None
                            ),
                            existing_policy_resolved_day=prior_resolved_day,
                            runtime_binding_id=runtime_binding_id,
                            retired_binding_ids=retired_binding_ids,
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
            if has_later_valued or before_account_facts:
                base = None
                rank = 0
            else:
                base = _base_row(day, {}, {}, pool_id, binding,
                                 "weekday_default_no_evidence" if not holidays else "governed_calendar_evidence",
                                 "owner_valuation_missing")
                rank = 0
        if base is not None:
            rows, outcome = upsert(
                rows,
                base,
                rank=rank,
                observed_at=idle_meas_at if rank == 1 else event.get("created_at"),
                account_fill_count=idle_meas_fc if rank == 1 else None,
                account_revision=idle_meas_rev if rank == 1 else None,
                policy_observed_at=idle_policy_at if rank == 1 else None,
                policy_direct=idle_policy_direct if rank == 1 else False,
                policy_absent=idle_policy_absent if rank == 1 else True,
                policy_failed_at=(
                    idle_unavail_at
                    if (rank == 1 and _policy_unavailable(base) and not idle_policy_absent)
                    else None
                ),
                existing_policy_resolved_day=prior_resolved_day,
                runtime_binding_id=runtime_binding_id,
                retired_binding_ids=retired_binding_ids,
            )
            if outcome in ("inserted", "replaced"):
                outcomes.append((base["as_of"], outcome))

    changed_days = [d for d in account_days_changed if d is not None]
    if pool_id and changed_days:
        outcomes.extend(_reconcile_account_rows(current, rows, pool_id=pool_id, from_day=min(changed_days)))
        rows, rebuilt = _rebuild_closed_days(
            current, rows, pool_id=pool_id, binding=binding, from_day=min(changed_days),
            metadata=metadata, holidays=holidays, resolved_day=prior_resolved_day)
        outcomes.extend(rebuilt)

    if pool_id and policy_event_day is not None:
        outcomes.extend(
            _reconcile_policy_rows(
                current,
                rows,
                pool_id=pool_id,
                policy_day=policy_event_day,
                has_resolved=policy_event_resolved,
                legacy_resolved_day=prior_resolved_day,
            )
        )
    if pool_id and pnl_row_day is not None and pnl_row_day != policy_event_day:
        outcomes.extend(
            _reconcile_policy_rows(
                current,
                rows,
                pool_id=pool_id,
                policy_day=pnl_row_day,
                has_resolved=False,
                legacy_resolved_day=prior_resolved_day,
            )
        )

    if pool_id:
        last_valued = max(
            (r["as_of"] for r in rows if r["pool_id"] == str(pool_id) and r.get("equity") is not None),
            default=None,
        )
        if last_valued is not None:
            filtered = [
                r for r in rows
                if r["pool_id"] != str(pool_id) or r.get("equity") is not None or r["as_of"] > last_valued
            ]
            if len(filtered) != len(rows):
                rows = filtered
                if not outcomes:
                    outcomes.append((last_valued, "pruned_placeholder"))

    if not outcomes:
        if rows != (current.get(ROWS_KEY) or []):
            current[ROWS_KEY] = rows
        return
    rows = enforce_retention(rows)
    pool_rows = [r for r in rows if r["pool_id"] == str(pool_id)]
    others = [r for r in rows if r["pool_id"] != str(pool_id)]
    finalize(pool_rows, holidays=holidays, budget_full=_budget_full())
    _emit_ladder_transitions(current, pool_rows, pool_id=str(pool_id))
    current[ROWS_KEY] = others + pool_rows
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


def drawdown_ladder_history(
    summary: Mapping[str, Any],
    rows: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """Read-time summary of the full retained drawdown-ladder history for this pool.

    Derived solely from already-retained rows and POLICY_HISTORY_KEY/POLICY_KEY so acceptance can
    distinguish a genuine pre-ladder -> post-ladder transition from a post-ladder drop hidden
    behind a later policy version bump. Adds zero persisted state.
    """
    source = served_rows(summary) if rows is None else list(rows)
    if source is None:
        return None
    ordered = sorted(source, key=lambda r: r["as_of"])
    first_row_day = ordered[0]["as_of"] if ordered else None
    raw_rows = summary.get(ROWS_KEY)
    pool = summary.get("capital_pool_id")
    raw_pool_rows = (
        [r for r in raw_rows if isinstance(r, Mapping) and (not pool or r.get("pool_id") == str(pool))]
        if isinstance(raw_rows, list)
        else []
    )
    ladder_days: list[str] = [r["as_of"] for r in ordered if _row_has_ladder_evidence(r)]
    for r in raw_pool_rows:
        if isinstance(r.get("as_of"), str) and _row_has_ladder_evidence(r):
            ladder_days.append(r["as_of"])
    history_days_count = 0
    policies_map: Mapping[str, Any] = {}
    days_map: Mapping[str, Any] = {}
    if POLICY_KEY in summary:
        rday = summary.get(POLICY_RESOLVED_DAY_KEY)
        if isinstance(rday, str) and rday and _policy_has_ladder_evidence(summary.get(POLICY_KEY)):
            ladder_days.append(rday)
        history = summary.get(POLICY_HISTORY_KEY)
        if isinstance(history, Mapping):
            policies_map = history.get("policies") if isinstance(history.get("policies"), Mapping) else {}
            days_map = history.get("days") if isinstance(history.get("days"), Mapping) else {}
            history_days_count = len(days_map)
            for d_iso, entry in days_map.items():
                if (
                    isinstance(entry, Mapping)
                    and isinstance(entry.get("p"), str)
                    and _policy_has_ladder_evidence(policies_map.get(entry["p"]))
                ):
                    ladder_days.append(d_iso)
    pool_str = str(pool).strip() if pool else ""
    evidence_complete = True
    pool_ev: Optional[Mapping[str, Any]] = None
    tracked_bindings: set[str] = set()
    if LADDER_EVIDENCE_KEY in summary:
        raw_ev_store = summary.get(LADDER_EVIDENCE_KEY)
        if not isinstance(raw_ev_store, Mapping):
            evidence_complete = False
        elif pool_str and pool_str in raw_ev_store:
            cand_ev = raw_ev_store[pool_str]
            if not isinstance(cand_ev, Mapping):
                evidence_complete = False
            else:
                pool_ev = cand_ev
    if pool_ev is not None:
        if pool_ev.get("ladder_without_day") or pool_ev.get("history_truncated"):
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
    raw_retired = summary.get("_retired_binding_ids")
    retired_bindings = (
        {str(b).strip() for b in raw_retired if isinstance(b, str) and b.strip()}
        if isinstance(raw_retired, (list, tuple, set))
        else set()
    )
    row_bindings = {
        str(r.get("_runtime_binding_id")).strip()
        for r in raw_pool_rows
        if isinstance(r.get("_runtime_binding_id"), str) and r.get("_runtime_binding_id").strip()
    }
    cur_binding = _current_runtime_binding_id(summary)
    other_bindings = (retired_bindings | row_bindings) - ({cur_binding} if cur_binding else set())
    if other_bindings and (
        pool_ev is None
        or pool_ev.get("tracked_bindings_capped")
        or not other_bindings.issubset(tracked_bindings)
    ):
        evidence_complete = False
    first_ladder_day = min(ladder_days) if ladder_days else None
    history_complete = (
        len(ordered) < RETENTION_TRADING_DAYS
        and len(raw_pool_rows) < RETENTION_TRADING_DAYS
        and history_days_count < RETENTION_TRADING_DAYS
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
        if POLICY_KEY in summary and days_map:
            for d_iso, entry in days_map.items():
                if d_iso < first_ladder_day and isinstance(entry, Mapping):
                    if isinstance(entry.get("u"), Mapping):
                        pre_ladder_policy_errors = True
                    if isinstance(entry.get("p"), str):
                        pol = policies_map.get(entry["p"])
                        if not isinstance(pol, Mapping):
                            pre_ladder_policy_errors = True
                        elif pol.get("unavailable_reason"):
                            if pol.get("unavailable_reason") != "risk_policy_facts_missing":
                                pre_ladder_policy_errors = True
                        else:
                            _add_pre_ref(pol)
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


def served_view(summary: Mapping[str, Any]) -> dict[str, Any]:
    """The summary as served: the retained rows are replaced by the last OBSERVATION_ROWS only.

    Bounds the response (about 20 rows, never 400) and populates pool_observations.
    """
    internal = (POLICY_HISTORY_KEY, POLICY_RESOLVED_DAY_KEY, POLICY_RESOLVED_AT_KEY, LADDER_EVIDENCE_KEY,
                ACCOUNT_OBSERVED_AT_KEY, ACCOUNT_REVISION_KEY, ACCOUNT_DAYS_KEY)
    rows = served_rows(summary)
    if rows is None:
        # Nothing measured: the summary is served as projected, apart from the internal bookkeeping.
        if any(k in summary for k in internal):
            return {k: v for k, v in summary.items() if k not in internal}
        return summary
    out = {k: v for k, v in summary.items() if k != ROWS_KEY and k not in internal}
    tail = list(rows)[-OBSERVATION_ROWS:]
    out["pool_risk_snapshots"] = [{k: v for k, v in r.items() if not k.startswith("_")} for r in tail]
    out["pool_observations"] = observations(rows)
    out["pool_risk_snapshot_retained_days"] = len(rows)
    out.pop("pool_drawdown_ladder_history", None)
    ladder_hist = drawdown_ladder_history(summary, rows)
    if ladder_hist is not None and ladder_hist.get("first_ladder_day") is not None:
        out["pool_drawdown_ladder_history"] = ladder_hist
    return out
