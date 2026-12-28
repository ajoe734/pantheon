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
    policy = (metadata or {}).get("risk_policy_facts")
    policy = policy if isinstance(policy, Mapping) else {}
    ref = {k: policy.get(k) for k in ("risk_policy_id", "risk_policy_version", "risk_policy_digest")}
    if not all(ref.values()):
        ref = {"unavailable_reason": policy.get("unavailable_reason") or "risk_policy_facts_missing"}
    elif policy.get("_basis"):
        ref["basis"] = policy["_basis"]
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
    cash = _finite((valuation or {}).get("cash"))
    if cash is None:
        cash = _finite((metadata or {}).get("ledger_cash"))
    if cash is None:
        nulls["cash"] = "cash_missing"
    seen_unavailable = policy.get("_unavailable") if "risk_policy_id" in ref else None
    extra = {"policy_unavailable": dict(seen_unavailable)} if isinstance(seen_unavailable, Mapping) else {}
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


_POLICY_ROW_FIELDS = ("policy_ref", "gross_limit", "drawdown_limit", "drawdown_warn_limit")
_POLICY_NULL_KEYS = ("gross_limit", "drawdown_limit")


def _policy_resolved(row: Mapping[str, Any]) -> bool:
    ref = row.get("policy_ref")
    return isinstance(ref, Mapping) and bool(ref.get("risk_policy_id")) and not ref.get("unavailable_reason")


def _policy_unavailable(row: Mapping[str, Any]) -> bool:
    ref = row.get("policy_ref")
    return isinstance(ref, Mapping) and bool(ref.get("unavailable_reason"))


def _newer_unavailable(existing: Any, incoming: Any) -> Optional[dict[str, Any]]:
    ex_ok = isinstance(existing, Mapping)
    in_ok = isinstance(incoming, Mapping)
    if ex_ok and in_ok:
        if str(incoming.get("observed_at") or "") > str(existing.get("observed_at") or ""):
            return dict(incoming)
        return dict(existing)
    if ex_ok:
        return dict(existing)
    if in_ok:
        return dict(incoming)
    return None


def _merge_policy(measured: Mapping[str, Any], policy_src: Mapping[str, Any],
                  unavailable: Mapping[str, Any]) -> dict[str, Any]:
    """Keep measured facts from ``measured`` and resolved policy fields from ``policy_src``."""
    merged = {k: v for k, v in measured.items()
              if k not in ("policy_unavailable", "previous_digest", "revision", "digest", "_observed_at")}
    for k in _POLICY_ROW_FIELDS:
        merged[k] = policy_src.get(k)
    nulls = {k: v for k, v in (measured.get("nulls_base") or {}).items() if k not in _POLICY_NULL_KEYS}
    nulls.update({k: v for k, v in (policy_src.get("nulls_base") or {}).items() if k in _POLICY_NULL_KEYS})
    merged["nulls_base"] = nulls
    merged["policy_unavailable"] = dict(unavailable)
    return merged


def upsert(rows: list[dict[str, Any]], base: dict[str, Any], *, rank: int,
           observed_at: Any = None) -> tuple[list[dict[str, Any]], str]:
    """Insert or replace the one row of (pool, day). Returns (rows, outcome).

    Outcomes: inserted, unchanged (duplicate/replay), replaced (late correction, previous digest kept),
    ignored_stale (an older or weaker observation of a day that already has a better one).
    ``rank``: 2 owner valuation, 1 flat/idle derivation. A better-ranked or later valuation wins
    regardless of arrival order.

    Policy facts: for the same pool and day a row whose policy is unavailable never replaces
    resolved policy facts; the resolved facts stay and ``policy_unavailable`` (reason, observed_at)
    is kept beside them. A newer or equal-key resolved observation replaces an unavailable row;
    an older resolved observation contributes only its policy fields to a newer unavailable row so
    both arrival orders converge.
    """
    base = {**base, "_rank": rank}
    if _policy_unavailable(base) and observed_at is not None:
        base["_observed_at"] = observed_at
    new_digest = _digest(base)
    for index, row in enumerate(rows):
        if row["as_of"] != base["as_of"] or row["pool_id"] != base["pool_id"]:
            continue
        if row.get("digest") == new_digest or _digest(row) == new_digest:
            # policy_unavailable sits outside the digest: a newer failed read of a resolved row is still recorded.
            newer = base.get("policy_unavailable")
            kept = row.get("policy_unavailable")
            if isinstance(newer, Mapping) and _policy_resolved(row) and (
                not isinstance(kept, Mapping)
                or str(newer.get("observed_at") or "") > str(kept.get("observed_at") or "")
            ):
                rows[index] = {**row, "policy_unavailable": dict(newer)}
                return rows, "replaced"
            return rows, "unchanged"
        old_key = (row.get("_rank", 1), row.get("valuation_as_of") or "")
        new_key = (rank, base.get("valuation_as_of") or "")
        if _policy_unavailable(base) and _policy_resolved(row):
            seen = _newer_unavailable(
                row.get("policy_unavailable"),
                {"reason": base["policy_ref"]["unavailable_reason"],
                 "observed_at": observed_at or base.get("valuation_as_of")},
            )
            if new_key >= old_key and row.get("_rank", 1) != 0:
                merged = _merge_policy(base, row, seen)
            else:
                merged = _merge_policy(row, row, seen)
                merged["_rank"] = row.get("_rank", 1)
            if _digest(merged) == _digest(row) and row.get("policy_unavailable") == seen:
                return rows, "unchanged"
            if _digest(merged) == _digest(row):
                rows[index] = {**row, "policy_unavailable": seen}
                return rows, "replaced"
            rows[index] = {**merged, "previous_digest": row.get("digest"),
                           "revision": int(row.get("revision") or 1) + 1}
            return rows, "replaced"
        if _policy_resolved(base) and _policy_unavailable(row) and new_key < old_key:
            seen = _newer_unavailable(
                {"reason": row["policy_ref"]["unavailable_reason"],
                 "observed_at": row.get("_observed_at") or row.get("valuation_as_of")},
                base.get("policy_unavailable"),
            )
            merged = _merge_policy(row, base, seen)
            merged["_rank"] = row.get("_rank", 1)
            rows[index] = {**merged, "previous_digest": row.get("digest"),
                           "revision": int(row.get("revision") or 1) + 1}
            return rows, "replaced"
        if new_key < old_key:
            return rows, "ignored_stale"
        if isinstance(row.get("policy_unavailable"), Mapping) and _policy_resolved(base):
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
LADDER_EVIDENCE_KEY = "_pool_risk_ladder_evidence"          # bounded pool-scoped monotonic ladder/pre-ladder evidence
_MAX_LADDER_EVIDENCE_POOLS = 8
_MAX_TRACKED_BINDINGS = 64
_MAX_PRE_LADDER_POLICY_REFS = 16
ACCOUNT_KEY = "_pool_risk_account_facts"       # last account facts (initial_cash, cash, fill_count)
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


def _iso_day_str(value: Any) -> Optional[str]:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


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


def _known_summary_bindings(current: Mapping[str, Any], pool_str: str) -> set[str]:
    bindings: set[str] = set()
    cur_binding = _current_runtime_binding_id(current)
    if cur_binding:
        bindings.add(cur_binding)
    raw_retired = current.get("_retired_binding_ids")
    if isinstance(raw_retired, (list, tuple, set)):
        for bid in raw_retired:
            if isinstance(bid, str) and bid.strip():
                bindings.add(bid.strip())
    raw_rows = current.get(ROWS_KEY)
    if isinstance(raw_rows, list):
        for row in raw_rows:
            if not isinstance(row, Mapping):
                continue
            if pool_str and str(row.get("pool_id") or "").strip() != pool_str:
                continue
            rb = row.get("_runtime_binding_id")
            if isinstance(rb, str) and rb.strip():
                bindings.add(rb.strip())
    return bindings


def _has_pre_upgrade_state(current: Mapping[str, Any], pool_str: str) -> bool:
    if POLICY_KEY in current:
        return True
    raw_retired = current.get("_retired_binding_ids")
    if isinstance(raw_retired, (list, tuple, set)) and any(
        isinstance(b, str) and b.strip() for b in raw_retired
    ):
        return True
    raw_rows = current.get(ROWS_KEY)
    if isinstance(raw_rows, list) and any(
        isinstance(r, Mapping) and (not pool_str or str(r.get("pool_id") or "").strip() == pool_str)
        for r in raw_rows
    ):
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
    if obs_iso is None and stored.get("unavailable_reason") and not stored.get("risk_policy_digest") and has_unavail_side:
        u_day = _taipei_date(stored["_unavailable"].get("observed_at"))
        obs_iso = u_day.isoformat() if u_day is not None else None
    _record_ladder_evidence_fact(entry, stored, obs_iso, record_unresolved_error=True)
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


def record_replayed_ladder_events(
    current: dict[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    verified_complete: bool,
    verified_binding_ids: Sequence[str] = (),
) -> bool:
    """Fold replayed ladder history events into pool-scoped LADDER_EVIDENCE_KEY.

    When ``verified_complete`` is False, only positive facts (ladder reads, errors,
    non-ladder refs) are recorded; no binding is added to ``tracked_bindings`` and
    ``pre_upgrade_unverified`` stays set.
    """
    pool_id = current.get("capital_pool_id")
    if not pool_id:
        return False
    preserved = preserve_stored_policy_evidence(current, pool_id=pool_id)
    pool_str, store, entry, existed = _ladder_evidence_entry(current, pool_id)
    if pool_str is None:
        return preserved
    before = json.dumps(entry, sort_keys=True, default=str)
    for ev in events:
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
    if not existed or after != before:
        _save_ladder_evidence(current, store, pool_str, entry)
        return True
    return preserved


def needs_ladder_history_backfill(
    current: Mapping[str, Any], *, required_bindings: Sequence[str] = ()
) -> bool:
    """True when a paper summary lacks verified ladder evidence for its binding lineage."""
    if str(current.get("deployment_stage") or "").lower() != "paper":
        return False
    pool_str = str(current.get("capital_pool_id") or "").strip()
    if not pool_str:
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
    known = _known_summary_bindings(current, pool_str)
    known |= {b.strip() for b in required_bindings if isinstance(b, str) and b.strip()}
    raw_tracked = pool_ev.get("tracked_bindings")
    tracked = (
        {b.strip() for b in raw_tracked if isinstance(b, str) and b.strip()}
        if isinstance(raw_tracked, list)
        else set()
    )
    return not known.issubset(tracked)


def _store_policy(current: dict[str, Any], raw: Mapping[str, Any], basis: str, observed_at: Any) -> None:
    """Keep the last resolved policy facts; preserve historical evidence before any overwrite."""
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
    obs_day = _taipei_date(observed_at)
    obs_iso = obs_day.isoformat() if obs_day is not None else None
    prev_day = current.get(POLICY_RESOLVED_DAY_KEY)
    if raw.get("unavailable_reason") and not raw.get("risk_policy_digest"):
        if had_resolved:
            if obs_iso is not None and isinstance(prev_day, str) and obs_iso < prev_day:
                return
            prev = stored.get("_unavailable")
            if isinstance(prev, Mapping) and str(prev.get("observed_at") or "") > str(observed_at or ""):
                return
            current[POLICY_KEY] = {**stored, "_unavailable": {"reason": raw["unavailable_reason"],
                                                              "observed_at": observed_at}}
            return
        current[POLICY_KEY] = {**{k: raw[k] for k in _POLICY_FACT_KEYS if k in raw}, "_basis": basis}
        current.pop(POLICY_RESOLVED_DAY_KEY, None)
        return
    if had_resolved and obs_iso is not None and isinstance(prev_day, str) and prev_day > obs_iso:
        return
    new_stored: dict[str, Any] = {**{k: raw[k] for k in _POLICY_FACT_KEYS if k in raw}, "_basis": basis}
    if had_resolved and isinstance(stored.get("_unavailable"), Mapping):
        prev_unavail = stored["_unavailable"]
        if str(prev_unavail.get("observed_at") or "") > str(observed_at or ""):
            new_stored["_unavailable"] = dict(prev_unavail)
    current[POLICY_KEY] = new_stored
    if obs_iso is not None:
        current[POLICY_RESOLVED_DAY_KEY] = obs_iso
    elif not had_resolved:
        current.pop(POLICY_RESOLVED_DAY_KEY, None)


def _idle_policy_facts(
    current: Mapping[str, Any],
    day: date,
    *,
    event_policy: Optional[Mapping[str, Any]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[Any]]:
    """Policy facts and failure observed_at for an idle row on ``day``.

    If a policy read failed on ``day`` and no resolved policy was seen on ``day``, return fail-closed
    unavailable facts rather than carrying an earlier day's resolved policy over the failed read.
    Heartbeat-only days with no failed read keep carrying the last resolved policy without another
    day's ``_unavailable``.
    """
    stored = current.get(POLICY_KEY)
    if not isinstance(stored, Mapping):
        return None, None
    basis = stored.get("_basis") or "last_valuation_event"
    if not stored.get("risk_policy_digest"):
        return {**stored, "_basis": basis}, None
    unavail = stored.get("_unavailable") if isinstance(stored.get("_unavailable"), Mapping) else None
    unavail_day = _taipei_date(unavail.get("observed_at")) if unavail else None
    event_failed = (
        isinstance(event_policy, Mapping)
        and bool(event_policy.get("unavailable_reason"))
        and not event_policy.get("risk_policy_digest")
    )
    resolved_day = current.get(POLICY_RESOLVED_DAY_KEY)
    day_iso = day.isoformat()
    if unavail_day == day:
        if resolved_day == day_iso:
            return {**stored, "_basis": basis}, unavail.get("observed_at")
        return {"unavailable_reason": unavail.get("reason") or "risk_policy_facts_missing"}, unavail.get("observed_at")
    if event_failed and resolved_day != day_iso:
        return {"unavailable_reason": event_policy.get("unavailable_reason")}, None
    clean = {k: v for k, v in stored.items() if k != "_unavailable"}
    clean["_basis"] = basis
    return clean, None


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
    pool_id = current.get("capital_pool_id")
    runtime_binding_id = _current_runtime_binding_id(current)
    had_pool_evidence = False
    if pool_id:
        pool_str = str(pool_id).strip()
        raw_ev_store = current.get(LADDER_EVIDENCE_KEY)
        had_pool_evidence = isinstance(raw_ev_store, Mapping) and pool_str in raw_ev_store
        if not had_pool_evidence and _has_pre_upgrade_state(current, pool_str):
            preserve_stored_policy_evidence(current, pool_id=pool_str)
            raw_ev_store = current.get(LADDER_EVIDENCE_KEY)
            had_pool_evidence = isinstance(raw_ev_store, Mapping) and pool_str in raw_ev_store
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
    outcomes: list[tuple[str, str]] = []
    event_type = str(event.get("event_type") or "")

    if event_type in ("runtime_state_snapshot", "heartbeat"):
        raw_account = metadata.get("account_facts")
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
                event_day = _taipei_date(event.get("created_at"))
                event_day_iso = event_day.isoformat() if event_day else None
                prev_acc = current.get(ACCOUNT_KEY)
                prev_fc = prev_acc.get("fill_count") if isinstance(prev_acc, Mapping) else None
                if prev_fc is None or fc >= prev_fc:
                    if (
                        isinstance(prev_acc, Mapping)
                        and prev_fc == fc
                        and prev_acc.get("initial_cash") == init_cash
                        and prev_acc.get("cash") == cash
                    ):
                        prev_as_of = prev_acc.get("as_of")
                        candidates = [d for d in (prev_as_of, event_day_iso) if isinstance(d, str) and d]
                        as_of = min(candidates) if candidates else None
                    else:
                        as_of = event_day_iso
                    new_acc: dict[str, Any] = {
                        "initial_cash": init_cash,
                        "cash": cash,
                        "fill_count": fc,
                    }
                    if as_of:
                        new_acc["as_of"] = as_of
                    current[ACCOUNT_KEY] = new_acc
        raw_policy = metadata.get("risk_policy_facts")
        if isinstance(raw_policy, Mapping) and (
            raw_policy.get("risk_policy_digest") or raw_policy.get("unavailable_reason")
        ):
            basis_name = "runtime_state_snapshot" if event_type == "runtime_state_snapshot" else "last_valuation_event"
            _store_policy(current, raw_policy, basis_name, event.get("created_at"))

    if (event_type == "pnl_snapshot" and observation and observation.get("status") == "known"):
        new_holidays, _ = holidays_from_marks(observation.get("mark_refs") or [])
        holidays |= new_holidays
        facts = metadata.get("risk_policy_facts")
        if isinstance(facts, Mapping) and (facts.get("risk_policy_digest") or facts.get("unavailable_reason")):
            _store_policy(current, facts, "last_valuation_event", event.get("created_at"))
        base, reason = build_base(valuation=observation, metadata=metadata, pool_id=pool_id,
                                  binding=binding, event_created_at=event.get("created_at"))
        if base is not None:
            rows, outcome = upsert(rows, base, rank=2, observed_at=event.get("created_at"))
            if outcome in ("inserted", "replaced"):
                outcomes.append((base["as_of"], outcome))
        else:
            current["pool_risk_snapshot_last_skip"] = reason

    day = _taipei_day_after_close(event.get("created_at"))
    if day is not None and pool_id and is_trading_day(day, holidays) and not any(
            r["as_of"] == day.isoformat() and r["pool_id"] == str(pool_id) and r.get("_rank", 0) >= 2 for r in rows):
        known = [o for o in current.get("quarter_equity_observations") or [] if o.get("status") == "known"]
        valuation = known[-1] if known else None
        account = current.get(ACCOUNT_KEY) if isinstance(current.get(ACCOUNT_KEY), Mapping) else None
        raw_event_policy = (metadata or {}).get("risk_policy_facts")
        idle_policy, idle_unavail_at = _idle_policy_facts(current, day, event_policy=raw_event_policy)
        idle_meta = dict(metadata or {})
        if idle_policy is not None:
            # Heartbeats carry no policy. The limits in force are the last bound policy a valuation or
            # runtime_state_snapshot stamped; the row says so rather than presenting it as stamped at this close.
            idle_meta["risk_policy_facts"] = idle_policy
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
                if usable_val is not None or usable_acc is not None:
                    cand: dict[str, Any] = dict(usable_val or {})
                    if usable_acc is not None:
                        val_fc = usable_val.get("fill_count") if isinstance(usable_val, Mapping) else None
                        if usable_val is None or not isinstance(val_fc, int) or usable_acc["fill_count"] >= val_fc:
                            cand["initial_cash"] = usable_acc["initial_cash"]
                            cand["cash"] = usable_acc["cash"]
                            cand["equity"] = usable_acc["cash"]
                    if _finite(cand.get("equity")) is not None and _finite(cand.get("equity")) > 0:
                        idle_valuation = cand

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
                    if any(
                        r["pool_id"] == str(pool_id)
                        and r["as_of"] == b_day.isoformat()
                        and (r.get("_rank", 0) >= 1 or r.get("equity") is not None)
                        for r in rows
                    ):
                        continue
                    back_policy, _ = _idle_policy_facts(current, b_day)
                    back_meta = {**idle_meta, "risk_policy_facts": back_policy} if back_policy is not None else idle_meta
                    back, _ = build_idle_base(day=b_day, valuation=idle_valuation, metadata=back_meta,
                                              pool_id=pool_id, binding=binding, holidays=holidays,
                                              never_filled=True)
                    if back is not None:
                        back.pop("policy_unavailable", None)  # today's failed read says nothing about a past day
                        rows, outcome = upsert(rows, back, rank=1, observed_at=event.get("created_at"))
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
            idle_obs_at = idle_unavail_at if rank == 1 and idle_unavail_at is not None else event.get("created_at")
            rows, outcome = upsert(rows, base, rank=rank, observed_at=idle_obs_at)
            if outcome in ("inserted", "replaced"):
                outcomes.append((base["as_of"], outcome))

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
    if pool_ev is not None:
        if pool_ev.get("ladder_without_day") or pool_ev.get("history_truncated") or pool_ev.get("pre_upgrade_unverified"):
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


def served_view(summary: Mapping[str, Any]) -> dict[str, Any]:
    """The summary as served: the retained rows are replaced by the last OBSERVATION_ROWS only.

    Bounds the response (about 20 rows, never 400) and populates pool_observations.
    """
    internal = (POLICY_RESOLVED_DAY_KEY, LADDER_EVIDENCE_KEY)
    rows = served_rows(summary)
    if rows is None:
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
