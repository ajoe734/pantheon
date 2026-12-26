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
ACCOUNT_KEY = "_pool_risk_account_facts"       # last account facts (initial_cash, cash, fill_count)
ACCOUNT_OBSERVED_AT_KEY = "_pool_risk_account_observed_at"  # timestamp of the latest account facts in ACCOUNT_KEY
ACCOUNT_REVISION_KEY = "_pool_risk_account_revision"  # ledger revision of the facts in ACCOUNT_KEY, when published
ACCOUNT_DAY_KEY = "_pool_risk_account_day_publication"  # {day, at, revision} proving ACCOUNT_KEY on its as_of day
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
        if row.get("_backfilled"):
            return _PROV_CARRIED
        as_of = row.get("as_of")
        read_day = _row_policy_read_day(row)
        if isinstance(as_of, str) and as_of and read_day is not None and read_day != as_of:
            return _PROV_CARRIED
        if "_policy_direct" in row:
            return _PROV_DIRECT if bool(row["_policy_direct"]) else _PROV_CARRIED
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


def _reset_stale_policy_meta_if_cleared(current: dict[str, Any]) -> None:
    if POLICY_KEY not in current:
        current.pop(POLICY_RESOLVED_DAY_KEY, None)
        current.pop(POLICY_RESOLVED_AT_KEY, None)
        current.pop(POLICY_HISTORY_KEY, None)
    if ACCOUNT_KEY not in current:
        current.pop(ACCOUNT_OBSERVED_AT_KEY, None)
        current.pop(ACCOUNT_REVISION_KEY, None)
        current.pop(ACCOUNT_DAY_KEY, None)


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


def _cached_account_observed_at(current: Mapping[str, Any], day: date) -> Any:
    obs_at = current.get(ACCOUNT_OBSERVED_AT_KEY)
    if not obs_at:
        return None
    obs_day = _taipei_date(obs_at)
    if obs_day is not None and obs_day > day:
        return None
    return obs_at


def _day_publication(current: Mapping[str, Any]) -> Optional[tuple[Any, Optional[int]]]:
    """(at, revision) of the newest publication of the cached values on their ``as_of`` day, when provable."""
    account = current.get(ACCOUNT_KEY)
    if not isinstance(account, Mapping) or not account.get("as_of"):
        return None
    stored = current.get(ACCOUNT_DAY_KEY)
    if isinstance(stored, Mapping) and stored.get("day") == account["as_of"]:
        return stored.get("at"), _nonneg_int(stored.get("revision"))
    at = current.get(ACCOUNT_OBSERVED_AT_KEY)
    day = _taipei_date(at)
    if day is None or day.isoformat() != account["as_of"]:
        return None
    return at, _nonneg_int(current.get(ACCOUNT_REVISION_KEY))


def _store_day_publication(current: dict[str, Any], publications: Sequence[Optional[tuple[Any, Optional[int]]]]) -> None:
    """Keep the newest of ``publications`` measured on the cached ``as_of`` day, once the cache moved past it.

    Call after ACCOUNT_OBSERVED_AT_KEY is set: while it is on ``as_of``, it and the revision are the proof.
    """
    as_of = (current.get(ACCOUNT_KEY) or {}).get("as_of")
    observed_day = _taipei_date(current.get(ACCOUNT_OBSERVED_AT_KEY))
    if observed_day is not None and observed_day.isoformat() == as_of:
        current.pop(ACCOUNT_DAY_KEY, None)
        return
    best: Optional[tuple[Any, Optional[int]]] = None
    for pub in publications:
        day = _taipei_date(pub[0]) if pub is not None else None
        if day is None or day.isoformat() != as_of:
            continue
        order = 1 if best is None else _account_order(pub[1], None, best[1], None)
        if order > 0 or (order == 0 and _ts_replaces(pub[0], best[0])):
            best = pub
    if best is None:
        current.pop(ACCOUNT_DAY_KEY, None)
    else:
        current[ACCOUNT_DAY_KEY] = {"day": as_of, "at": best[0], "revision": best[1]}


def _upgrade_account_from_book(current: dict[str, Any], event_revision: Optional[int]) -> None:
    """Adopt the same binding's official ledger book when it is newer than the cached account facts.

    A summary stored before the cache kept revisions cannot otherwise order a delayed older publication.
    The event that published the book is left to the normal account path.
    """
    book = current.get("ledger_book")
    if not isinstance(book, Mapping) or not book.get("binding_id") or book["binding_id"] != current.get("binding_id"):
        return
    revision = _nonneg_int(book.get("revision"))
    cached_revision = _nonneg_int(current.get(ACCOUNT_REVISION_KEY))
    if revision is None or revision == event_revision or (cached_revision is not None and revision <= cached_revision):
        return
    facts = book.get("account_facts") or {}
    initial_cash, cash = _finite(facts.get("initial_cash")), _finite(facts.get("cash"))
    fills, at = _nonneg_int(facts.get("fill_count")), book.get("event_time")
    day = _taipei_date(at)
    if initial_cash is None or initial_cash <= 0 or cash is None or fills is None or day is None:
        return
    values = {"initial_cash": initial_cash, "cash": cash, "fill_count": fills}
    cached = current.get(ACCOUNT_KEY)
    if isinstance(cached, Mapping) and all(cached.get(k) == v for k, v in values.items()):
        current.setdefault(ACCOUNT_OBSERVED_AT_KEY, at)
    else:
        current[ACCOUNT_KEY] = {**values, "as_of": day.isoformat()}
        current[ACCOUNT_OBSERVED_AT_KEY] = at
        _store_day_publication(current, [(at, revision)])
    current[ACCOUNT_REVISION_KEY] = revision


def _usable_account(
    current: Mapping[str, Any], day: date, event_account: Optional[Mapping[str, Any]], event_at: Any,
    event_revision: Optional[int] = None,
) -> tuple[Optional[Mapping[str, Any]], Any]:
    """The one account fact selection for ``day``: (facts, measured_at), ledger revision, fills, then time.

    ACCOUNT_KEY already holds the winner of every accepted observation, so an event it rejected is not
    preferred over it, with two exceptions that would otherwise use data from after ``day``: the retained
    facts are dated after ``day``, or they were last measured after ``day`` and the event is newer than what
    was published on their own day (without that proof: carries at least as many fills). A binding rollover
    clears ACCOUNT_KEY.
    """
    event_day = _taipei_date(event_at)
    event_usable = event_account is not None and (event_day is None or event_day <= day)
    account = current.get(ACCOUNT_KEY)
    if isinstance(account, Mapping):
        as_of = account.get("as_of")
        if not (isinstance(as_of, str) and as_of) or date.fromisoformat(as_of) <= day:
            measured_at = _cached_account_observed_at(current, day)
            proven = _day_publication(current) if measured_at is None else None
            if proven is not None and (_taipei_date(proven[0]) or date.max) <= day:
                day_at, day_revision = proven
                if event_usable:
                    order = _account_order(event_revision, event_account["fill_count"],
                                           day_revision, account.get("fill_count"))
                    if order > 0 or (order == 0 and _ts_replaces(event_at, day_at)):
                        return event_account, event_at
                return account, day_at
            retained_fills = account.get("fill_count")
            if not (measured_at is None and event_usable
                    and (not isinstance(retained_fills, int) or event_account["fill_count"] >= retained_fills)):
                return account, measured_at
    return (event_account, event_at) if event_usable else (None, None)


def _chosen_revision(current: Mapping[str, Any], chosen: Any, measured_at: Any,
                     event_account: Optional[Mapping[str, Any]], event_revision: Optional[int]) -> Optional[int]:
    """The ledger revision a row may carry for ``chosen``: none for facts last measured after its day."""
    if chosen is event_account:
        return event_revision
    if measured_at is None:
        return None
    if measured_at == current.get(ACCOUNT_OBSERVED_AT_KEY):
        return current.get(ACCOUNT_REVISION_KEY)
    proven = _day_publication(current)
    return proven[1] if proven is not None else None


def _correct_close_row_from_delayed_account(
    current: Mapping[str, Any],
    rows: list[dict[str, Any]],
    *,
    pool_id: Any,
    event_account: Mapping[str, Any],
    event_at: Any,
    event_revision: Optional[int] = None,
) -> Optional[str]:
    """Apply a delayed pre-close account measurement to the existing rank-1 close row of its own day.

    Never creates a row and never touches an owner valuation (rank 2). Returns the corrected day.
    """
    day = _taipei_date(event_at)
    if day is None:
        return None
    chosen, _ = _usable_account(current, day, event_account, event_at, event_revision)
    if chosen is None or any(chosen.get(k) != event_account[k] for k in ("initial_cash", "cash", "fill_count")):
        return None
    fills, cash = event_account["fill_count"], event_account["cash"]
    if cash <= 0:
        return None
    for index, row in enumerate(rows):
        if (row.get("pool_id") != str(pool_id) or row.get("as_of") != day.isoformat()
                or row.get("_rank") != 1 or not _row_matches_current_binding(row, current)):
            continue
        row_at = row.get("_observed_at")
        order = _account_order(event_revision, fills, row.get("_account_revision"), row.get("_account_fill_count"))
        if order < 0 or (order == 0 and row_at is not None and not _ts_is_older(row_at, event_at)):
            return None
        updated = {**row, "_observed_at": event_at, "_account_fill_count": fills}
        if event_revision is not None:
            updated["_account_revision"] = event_revision
        if (row.get("equity"), row.get("cash"), row.get("initial_cash")) == (cash, cash, event_account["initial_cash"]):
            rows[index] = updated
            return None
        updated.update(
            equity=cash, cash=cash, initial_cash=event_account["initial_cash"],
            gross_notional=0.0, net_notional=0.0, top_name_notional=0.0, equity_basis="flat_cash_ledger",
            nulls_base={k: v for k, v in (row.get("nulls_base") or {}).items()
                        if k not in ("equity", "cash", "gross_notional", "net_notional", "top_name_notional")},
            previous_digest=row.get("digest"), revision=int(row.get("revision") or 1) + 1,
        )
        rows[index] = updated
        return day.isoformat()
    return None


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
    allow_future_backfill: bool = False,
    legacy_resolved_day: Optional[str] = None,
) -> tuple[Optional[dict[str, Any]], Optional[Any], Optional[Any], Optional[bool], bool]:
    """Policy facts and provenance for an idle row on ``day``.

    Returns ``(policy_facts, unavail_observed_at, policy_observed_at, policy_direct, policy_absent)``.

    Uses actual same-day resolution (from ``event_policy``, rows, ``POLICY_KEY``, or
    ``POLICY_HISTORY_KEY``) ahead of carryover. An explicit same-day failure without an actual
    same-day resolution fails closed. A legacy row with unknown provenance is preserved on
    indirect/absent events without being promoted to a direct read. A heartbeat or backfill
    never applies a future upgrade across an earlier known policy boundary.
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
        if not allow_future_backfill and day_u is not None and (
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

    if not allow_future_backfill and POLICY_KEY in current and rows is not None and pool_id:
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

    if allow_future_backfill:
        if direct_days:
            early_pol, _ = direct_days[min(direct_days)]
            return dict(early_pol), None, None, False, False
        return None, None, None, False, True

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
    strip_unavailable: bool = False,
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
    _write_policy_meta(
        updated,
        policy_observed_at=policy_observed_at,
        policy_direct=policy_direct,
        policy_absent=policy_absent,
        policy_failed_at=policy_failed_at,
    )
    if _policy_resolved(updated) and not strip_unavailable and unavail is not None:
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
            is_backfilled = bool(row.get("_backfilled"))
            if not is_same_day:
                if not has_resolved or row_prov in (_PROV_DIRECT, _PROV_LEGACY_UNKNOWN):
                    continue
                if not is_backfilled:
                    if policy_day_iso is not None and row_as_of < policy_day_iso:
                        continue
                    if row_prov == _PROV_FAILED:
                        continue
            row_day = date.fromisoformat(row_as_of)
            t_pol, t_unavail_at, t_at, t_direct, t_absent = _idle_policy_facts(
                current,
                row_day,
                rows=rows,
                pool_id=pool_id,
                allow_future_backfill=is_backfilled,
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
                strip_unavailable=is_backfilled,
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
    _reset_stale_policy_meta_if_cleared(current)
    runtime_binding_id = _current_runtime_binding_id(current)
    retired_binding_ids = current.get("_retired_binding_ids")
    prior_resolved_day = _current_resolved_day(current)
    pool_id = current.get("capital_pool_id")
    binding = current.get("persona_capital_binding_id")
    rows: list[dict[str, Any]] = [dict(r) for r in current.get(ROWS_KEY) or []]
    holidays = {date.fromisoformat(d) for d in current.get(HOLIDAYS_KEY) or []}
    outcomes: list[tuple[str, str]] = []
    event_type = str(event.get("event_type") or "")
    policy_event_day: Optional[date] = None
    policy_event_resolved = False
    pnl_row_day: Optional[date] = None

    event_account: Optional[dict[str, Any]] = None
    event_revision: Optional[int] = None
    if event_type in ("runtime_state_snapshot", "heartbeat"):
        raw_account = metadata.get("account_facts")
        _upgrade_account_from_book(
            current,
            _nonneg_int(raw_account.get("ledger_revision")) if isinstance(raw_account, Mapping) else None,
        )
        if isinstance(raw_account, Mapping):
            init_cash = _finite(raw_account.get("initial_cash"))
            cash = _finite(raw_account.get("cash"))
            raw_fc = raw_account.get("fill_count")
            fc = (
                int(raw_fc)
                if isinstance(raw_fc, int) and not isinstance(raw_fc, bool) and raw_fc >= 0
                else None
            )
            if init_cash is not None and init_cash > 0 and cash is not None and fc is not None:
                event_at = event.get("created_at")
                event_day = _taipei_date(event_at)
                event_day_iso = event_day.isoformat() if event_day else None
                event_account = {
                    "initial_cash": init_cash,
                    "cash": cash,
                    "fill_count": fc,
                }
                if event_day_iso:
                    event_account["as_of"] = event_day_iso
                event_revision = _nonneg_int(raw_account.get("ledger_revision"))
                prev_acc = current.get(ACCOUNT_KEY)
                prev_fc = prev_acc.get("fill_count") if isinstance(prev_acc, Mapping) else None
                prev_at = current.get(ACCOUNT_OBSERVED_AT_KEY)
                prev_as_of = prev_acc.get("as_of") if isinstance(prev_acc, Mapping) else None
                prev_revision = current.get(ACCOUNT_REVISION_KEY)
                prev_publication = _day_publication(current)
                order = 1 if prev_fc is None else _account_order(event_revision, fc, prev_revision, prev_fc)
                same_values = (
                    isinstance(prev_acc, Mapping)
                    and fc == prev_fc
                    and prev_acc.get("initial_cash") == init_cash
                    and prev_acc.get("cash") == cash
                )
                if order > 0 and not same_values:
                    current[ACCOUNT_KEY] = dict(event_account)
                    if event_revision is not None:
                        current[ACCOUNT_REVISION_KEY] = event_revision
                    else:
                        current.pop(ACCOUNT_REVISION_KEY, None)
                    if event_at:
                        current[ACCOUNT_OBSERVED_AT_KEY] = event_at
                    else:
                        current.pop(ACCOUNT_OBSERVED_AT_KEY, None)
                    _store_day_publication(current, [(event_at, event_revision)])
                elif same_values or order == 0:
                    if same_values:
                        candidates = [d for d in (prev_as_of, event_day_iso) if isinstance(d, str) and d]
                        new_acc: dict[str, Any] = {
                            "initial_cash": init_cash,
                            "cash": cash,
                            "fill_count": fc,
                        }
                        if candidates:
                            new_acc["as_of"] = min(candidates)
                        revisions = [r for r in (prev_revision, event_revision) if _nonneg_int(r) is not None]
                        if revisions:
                            current[ACCOUNT_REVISION_KEY] = max(revisions)
                        current[ACCOUNT_KEY] = new_acc
                        # The measurement time follows the newer publication; only a tie takes the later time.
                        newer_acc_at = (event_at if order > 0 else prev_at if order < 0
                                        else _newer_ts(prev_at, event_at))
                        if newer_acc_at:
                            current[ACCOUNT_OBSERVED_AT_KEY] = newer_acc_at
                        else:
                            current.pop(ACCOUNT_OBSERVED_AT_KEY, None)
                        _store_day_publication(current, [prev_publication, (event_at, event_revision)])
                    else:
                        if prev_at is not None:
                            incoming_acc_newer = _ts_replaces(event_at, prev_at)
                        else:
                            incoming_acc_newer = (
                                event_day_iso is not None
                                and (not isinstance(prev_as_of, str) or not prev_as_of or event_day_iso >= prev_as_of)
                            ) or (event_day_iso is None and not prev_as_of)
                        if incoming_acc_newer:
                            current[ACCOUNT_KEY] = dict(event_account)
                            if event_revision is not None:
                                current[ACCOUNT_REVISION_KEY] = event_revision
                            if event_at:
                                current[ACCOUNT_OBSERVED_AT_KEY] = event_at
                            else:
                                current.pop(ACCOUNT_OBSERVED_AT_KEY, None)
                            _store_day_publication(current, [(event_at, event_revision)])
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
    if day is not None and pool_id and is_trading_day(day, holidays) and not any(
            r["as_of"] == day.isoformat() and r["pool_id"] == str(pool_id) and r.get("_rank", 0) >= 2
            and _row_matches_current_binding(r, current) for r in rows):
        known = [o for o in current.get("quarter_equity_observations") or [] if o.get("status") == "known"]
        valuation = known[-1] if known else None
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
                    chosen, idle_meas_at = _usable_account(
                        current, day, event_account, event.get("created_at"), event_revision)
                    chosen_fc = (chosen or account or {}).get("fill_count")
                    idle_meas_rev = _chosen_revision(
                        current, chosen, idle_meas_at, event_account, event_revision)
                    if isinstance(chosen_fc, int) and not isinstance(chosen_fc, bool) and chosen_fc >= 0:
                        idle_meas_fc = chosen_fc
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
                usable_acc, usable_acc_at = _usable_account(
                        current, day, event_account, event.get("created_at"), event_revision)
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
                            idle_meas_rev = _chosen_revision(
                                current, usable_acc, usable_acc_at, event_account, event_revision)
                            idle_meas_at = usable_acc_at
                        elif usable_val is not None:
                            idle_meas_at = usable_val.get("as_of")
                            val_raw_fc = usable_val.get("fill_count")
                            if isinstance(val_raw_fc, int) and not isinstance(val_raw_fc, bool) and val_raw_fc >= 0:
                                idle_meas_fc = val_raw_fc

        if flat and (idle_valuation is not None):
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
                    back_policy, _, _, _, back_policy_absent = _idle_policy_facts(
                        current, b_day, rows=rows, pool_id=pool_id, allow_future_backfill=True,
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
                        back.pop("policy_unavailable", None)  # today's failed read says nothing about a past day
                        rows, outcome = upsert(
                            rows,
                            back,
                            rank=1,
                            observed_at=idle_meas_at,
                            account_fill_count=idle_meas_fc,
                            account_revision=idle_meas_rev,
                            backfilled=True,
                            policy_observed_at=None,
                            policy_direct=False,
                            policy_absent=back_policy_absent,
                            policy_failed_at=None,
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

    if (pool_id and day is None and event_account is not None):
        raw_positions = metadata["account_facts"].get("positions")
        if not isinstance(raw_positions, list):
            raw_positions = current.get("positions")
        if raw_positions == []:
            corrected = _correct_close_row_from_delayed_account(
                current, rows, pool_id=pool_id, event_account=event_account, event_at=event.get("created_at"),
                event_revision=event_revision)
            if corrected is not None:
                outcomes.append((corrected, "replaced"))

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


def served_view(summary: Mapping[str, Any]) -> dict[str, Any]:
    """The summary as served: the retained rows are replaced by the last OBSERVATION_ROWS only.

    Bounds the response (about 20 rows, never 400) and populates pool_observations.
    """
    internal = (POLICY_HISTORY_KEY, POLICY_RESOLVED_DAY_KEY, POLICY_RESOLVED_AT_KEY, ACCOUNT_OBSERVED_AT_KEY,
                ACCOUNT_REVISION_KEY, ACCOUNT_DAY_KEY)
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
    return out
