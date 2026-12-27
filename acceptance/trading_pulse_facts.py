"""Independent raw-ledger facts shared by the two existing release QA paths.

Stdlib only. No Pulse response, requests, files, cache or runtime policy.
Keep this helper outside probes/: release discovery treats every direct,
non-hidden regular file there as a probe declaration.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


_NOT_A_CURRENCY = {"NULL", "NONE", "UNKNOWN", "MIXED", "NA", "N/A", "UNAVAILABLE", "UNSET"}


def iso(value):
    code = value.strip().upper() if isinstance(value, str) else ""
    return code if code.isalpha() and 3 <= len(code) <= 5 and code not in _NOT_A_CURRENCY else None


def ledger_currency(raw, binding_id):
    """PnL currency from the runtime's own ledger/position facts (#7872 rule).

    Read from the raw telemetry summary, never from the pulse. Returns
    (currency, raw_claim_conflicts): currency is None for mixed or unknown,
    exactly where #7872 keeps pnl_currency null. raw_claim_conflicts is True
    when raw pnl_currency is present but the ledger facts disagree with it.
    """
    def first(*values):
        return next((v for v in values if v), None)
    def own(record):
        bid = str(record.get("binding_id") or "").strip()
        return not (binding_id and bid and bid != str(binding_id))
    metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
    account = raw.get("account_facts") if isinstance(raw.get("account_facts"), dict) else {}
    claim = iso(first(raw.get("pnl_currency"), metrics.get("pnl_currency")))
    declared = iso(first(raw.get("currency"), raw.get("ledger_currency"), account.get("currency")))
    facts, by_symbol, mixed, unlabelled_position = set(), {}, False, False
    for symbol, value in (raw.get("_currency_by_symbol") or {}).items():
        if iso(value):
            facts.add(iso(value))
            by_symbol[str(symbol).strip()] = iso(value)
    for symbol, mark in (raw.get("_marks_by_symbol") or {}).items():
        if isinstance(mark, dict) and own(mark) and iso(first(mark.get("quote_currency"), mark.get("currency"))):
            facts.add(iso(first(mark.get("quote_currency"), mark.get("currency"))))
            by_symbol.setdefault(str(symbol).strip(), iso(first(mark.get("quote_currency"), mark.get("currency"))))
    for position in raw.get("positions") or []:
        if not isinstance(position, dict):
            continue
        quantity = number(position.get("quantity"))
        code = iso(first(position.get("currency"), position.get("pnl_currency"), position.get("quote_currency"))) or by_symbol.get(
            str(first(position.get("instrument_id"), position.get("symbol")) or "").strip()) or by_symbol.get(str(position.get("symbol") or "").strip())
        if code:
            facts.add(code)
        elif quantity is None or abs(quantity) > 1e-12:
            unlabelled_position = True
    for group in (raw.get("positions_by_underlying") or {}).values():
        for instrument in (group.get("instruments") or []) if isinstance(group, dict) else []:
            if isinstance(instrument, dict) and iso(first(instrument.get("currency"), instrument.get("quote_currency"))):
                facts.add(iso(first(instrument.get("currency"), instrument.get("quote_currency"))))
    for key in ("ledgers", "constituent_ledgers", "member_virtual_books"):
        for ledger in raw.get(key) or []:
            if not isinstance(ledger, dict):
                continue
            mixed = mixed or str(ledger.get("pnl_currency_status") or "").strip().lower() == "mixed"
            if iso(first(ledger.get("pnl_currency"), ledger.get("currency"), ledger.get("quote_currency"))):
                facts.add(iso(first(ledger.get("pnl_currency"), ledger.get("currency"), ledger.get("quote_currency"))))
    refs = list(raw.get("mark_refs") or [])
    for observation in raw.get("quarter_equity_observations") or []:
        if not isinstance(observation, dict) or observation.get("status") != "known" or not own(observation):
            continue
        if raw.get("pnl_at") and observation.get("as_of") and observation.get("as_of") != raw.get("pnl_at"):
            continue
        if iso(first(observation.get("currency"), observation.get("pnl_currency"))):
            facts.add(iso(first(observation.get("currency"), observation.get("pnl_currency"))))
        refs += observation.get("mark_refs") or []
    for ref in refs:
        if isinstance(ref, dict) and iso(first(ref.get("quote_currency"), ref.get("currency"))):
            facts.add(iso(first(ref.get("quote_currency"), ref.get("currency"))))
    if isinstance(raw.get("last_fill"), dict) and iso(raw["last_fill"].get("currency")):
        facts.add(iso(raw["last_fill"].get("currency")))
    if declared:
        facts.add(declared)
    conflict = bool(claim and (mixed or facts - {claim}))
    every = facts | ({claim} if claim else set())
    if mixed or len(every) != 1 or str(raw.get("pnl_currency_status") or "").strip().lower() == "mixed":
        return None, conflict
    if unlabelled_position and not (claim or declared):
        return None, conflict
    return next(iter(every)), conflict


def pnl_definition(raw):
    if raw.get("pnl_definition"):
        return raw["pnl_definition"]
    for observation in raw.get("quarter_equity_observations") or []:
        if (isinstance(observation, dict) and observation.get("status") == "known"
                and observation.get("binding_id") == (raw.get("binding_id") or raw.get("runtime_binding_id"))
                and observation.get("as_of") == raw.get("pnl_at")):
            return observation.get("valuation_method")
    return None


def _time(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def _heartbeat_stale(raw):
    stale = raw.get("staleness")
    if not isinstance(stale, dict):
        return False
    age, threshold = number(stale.get("age_seconds")), number(stale.get("threshold_seconds"))
    return bool(
        stale.get("is_stale")
        or str(stale.get("status") or "").strip().lower() == "stale"
        or (age is not None and threshold is not None and age > threshold)
    )


def _known_valued_sample_at_pnl_at(raw, binding_id=None):
    """True when raw holds a reconciled known quarter_equity sample at raw['pnl_at']."""
    pnl = number(raw.get("pnl"))
    pnl_time = _time(raw.get("pnl_at"))
    bid = binding_id or raw.get("binding_id") or raw.get("runtime_binding_id")
    if pnl is None or pnl_time is None or not bid:
        return False
    pnl_bid = raw.get("pnl_binding_id")
    if pnl_bid and pnl_bid != bid:
        return False
    rid = raw.get("runtime_id")
    period_start = _time(raw.get("pnl_period_start_at"))
    raw_def = raw.get("pnl_definition")
    for obs in raw.get("quarter_equity_observations") or []:
        if not isinstance(obs, dict):
            continue
        method = obs.get("valuation_method")
        if (obs.get("status") != "known"
                or obs.get("binding_id") != bid
                or (rid and obs.get("runtime_id", rid) != rid)
                or _time(obs.get("as_of")) != pnl_time
                or method != "fill_cash_ledger_mark_to_market"
                or (raw_def and raw_def != method)):
            continue
        obs_start = obs.get("period_start_at")
        if period_start is not None and obs_start is not None and _time(obs_start) != period_start:
            continue
        capital = number(obs.get("initial_cash"))
        equity = number(obs.get("equity") if obs.get("equity") is not None else obs.get("portfolio_value"))
        observed_pnl = number(obs.get("pnl"))
        if (capital is not None and capital > 0 and equity is not None and observed_pnl is not None
                and math.isclose(observed_pnl, pnl, rel_tol=1e-9, abs_tol=1e-6)
                and math.isclose(equity, capital + pnl, rel_tol=1e-9, abs_tol=1e-6)):
            return True
    return False


def last_valued_sample_after_failure(raw, binding_id=None):
    """True when _valuation_failure is strictly after pnl_at and a known sample exists at pnl_at."""
    failure = raw.get("_valuation_failure")
    if not isinstance(failure, dict) or not failure:
        return False
    pnl_time = _time(raw.get("pnl_at"))
    failure_time = _time(failure.get("at"))
    if pnl_time is None or failure_time is None or failure_time <= pnl_time:
        return False
    return _known_valued_sample_at_pnl_at(raw, binding_id=binding_id)


def source_stale(raw, binding_id=None):
    if _heartbeat_stale(raw):
        return True
    failure = raw.get("_valuation_failure")
    if not failure:
        return False
    return not last_valued_sample_after_failure(raw, binding_id=binding_id)


def ledger_pnl_facts(raw, binding_id):
    """Recover an absent scalar from independently authorized ledger evidence.

    A carried paper account can retain valuations under a predecessor binding.
    Only the owner's explicit lineage authorizes that identity; numeric agreement
    and ledger-book lineage alone do not. Keep the input intact for provenance.
    Existing top-level PnL (including zero) retains its existing interpretation.
    This narrow fallback requires an unambiguous latest reconciled valuation,
    with no later unknown/invalid observation or explicit valuation failure.
    Collection time is never the economic end, nor an age limit on that end.
    """
    if raw.get("pnl") is not None or _heartbeat_stale(raw) or raw.get("_valuation_failure"):
        return raw
    runtime = raw.get("runtime_id")
    if (not runtime or not raw.get("tenant_id") or not binding_id
            or (raw.get("binding_id") or raw.get("runtime_binding_id")) != binding_id
            or raw.get("pnl_binding_id") not in (None, "", binding_id)):
        return raw
    allowed = {binding_id}
    lineage = raw.get("paper_account_lineage_binding_ids")
    if (isinstance(lineage, list) and binding_id in lineage
            and all(isinstance(bid, str) and bid for bid in lineage)):
        allowed.update(lineage)
    observations = [o for o in raw.get("quarter_equity_observations") or []
                    if isinstance(o, dict) and o.get("runtime_id") == runtime
                    and o.get("binding_id") in allowed]
    # An undated owned record cannot safely be ordered before the chosen sample.
    if not observations or any(_time(o.get("as_of")) is None for o in observations):
        return raw
    end = max(_time(o["as_of"]) for o in observations)
    latest = [o for o in observations if _time(o["as_of"]) == end]
    currency, conflict = ledger_currency(raw, binding_id)
    if currency is None or conflict:
        return raw
    collected = _time(raw.get("collected_at"))
    if raw.get("collected_at") is not None and (collected is None or end > collected):
        return raw
    values = []
    for obs in latest:
        capital, equity, pnl = number(obs.get("initial_cash")), number(obs.get("equity")), number(obs.get("pnl"))
        start = _time(obs.get("period_start_at"))
        method = obs.get("valuation_method")
        if (obs.get("status") != "known" or obs.get("reason")
                or obs.get("tenant_id") not in (None, raw["tenant_id"])
                or method != "fill_cash_ledger_mark_to_market" or start is None or start > end
                or capital is None or capital <= 0 or equity is None or pnl is None
                or not math.isclose(equity, capital + pnl, rel_tol=1e-9, abs_tol=1e-6)):
            return raw
        claim = obs.get("currency") or obs.get("pnl_currency")
        if claim is not None and iso(claim) != currency:
            return raw
        if any(raw.get(k) is not None and _time(raw[k]) != t
               for k, t in (("pnl_at", end), ("pnl_period_start_at", start))):
            return raw
        if raw.get("pnl_definition") not in (None, method):
            return raw
        if raw.get("initial_cash") is not None and (
                number(raw["initial_cash"]) is None
                or not math.isclose(number(raw["initial_cash"]), capital, rel_tol=1e-9, abs_tol=1e-6)):
            return raw
        fills = raw.get("ledger_fill_count", raw.get("total_trades"))
        if fills is not None and (number(fills) is None or number(obs.get("fill_count")) != number(fills)):
            return raw
        book = raw.get("ledger_book")
        if isinstance(book, dict):
            account = book.get("account_facts") or {}
            identity = book.get("paper_account") or {}
            if (book.get("binding_id") not in (None, binding_id)
                    or identity.get("runtime_id") not in (None, runtime)
                    or identity.get("tenant_id") not in (None, raw["tenant_id"])
                    or account.get("unavailable_reason")):
                return raw
            checks = [(account.get("initial_cash"), capital), (account.get("fill_count"), obs.get("fill_count"))]
            if account.get("positions") == []:
                checks.append((account.get("cash"), equity))
                realized, costs = number(account.get("realized_pnl")), number(account.get("total_costs"))
                if realized is not None and costs is not None:
                    checks.append((realized - costs, pnl))
            if any(actual is not None and (number(actual) is None or number(expected) is None
                   or not math.isclose(number(actual), number(expected), rel_tol=1e-9, abs_tol=1e-6))
                   for actual, expected in checks):
                return raw
        values.append((start, capital, equity, pnl, method))
    # Conflicting simultaneous samples stay unverified, regardless of list order.
    if any(value != values[0] for value in values[1:]):
        return raw
    obs = latest[0]
    # The existing ledger-performance wire represents recovered cash PnL to
    # six decimals. Apply that representation to the independently reconciled
    # amount, retaining full-precision observations and the raw digest.
    return {**raw, "pnl": round(values[0][3], 6), "initial_cash": values[0][1],
            "pnl_currency": currency, "pnl_definition": values[0][4],
            "pnl_period_start_at": obs["period_start_at"], "pnl_at": obs["as_of"]}


def pnl_scope(raw, stage, binding_id):
    currency, conflict = ledger_currency(raw, binding_id)
    start, end = raw.get("pnl_period_start_at"), raw.get("pnl_at")
    definition = pnl_definition(raw)
    first, last = _time(start), _time(end)
    if (conflict or source_stale(raw, binding_id=binding_id) or not all((stage, currency, definition))
            or first is None or last is None or last < first):
        return None
    return stage, currency, start, end, definition


def capital_return(raw, stage, binding_id):
    """Independent PnL / initial cash for the exact raw ledger sample.

    Never accept a return scalar or capital copied from a Pulse DTO. An
    observation can supply capital only for the same runtime, binding, period,
    currency, definition and valuation instant, reconciled against equity.
    """
    scope = pnl_scope(raw, stage, binding_id)
    pnl = number(raw.get("pnl"))
    if scope is None or scope[4] != "fill_cash_ledger_mark_to_market" or pnl is None:
        return None
    capitals = []
    initial = number(raw.get("initial_cash"))
    if initial is not None and initial > 0:
        capitals.append(initial)
    for obs in raw.get("quarter_equity_observations") or []:
        if not isinstance(obs, dict):
            continue
        if (obs.get("status") != "known" or obs.get("binding_id") != binding_id
                or obs.get("runtime_id", raw.get("runtime_id")) != raw.get("runtime_id")
                or obs.get("as_of") != scope[3] or obs.get("period_start_at") != scope[2]
                or obs.get("valuation_method") != scope[4]
                or iso(obs.get("currency") or obs.get("pnl_currency")) != scope[1]):
            continue
        capital, equity, observed_pnl = number(obs.get("initial_cash")), number(obs.get("equity")), number(obs.get("pnl"))
        if (capital is not None and capital > 0 and equity is not None and observed_pnl is not None
                and math.isclose(observed_pnl, pnl, rel_tol=1e-9, abs_tol=1e-6)
                and math.isclose(equity, capital + pnl, rel_tol=1e-9, abs_tol=1e-6)):
            capitals.append(capital)
    if not capitals or any(not math.isclose(c, capitals[0], rel_tol=1e-9, abs_tol=1e-6) for c in capitals):
        return None
    return pnl / capitals[0]


_LEDGER_DEFINITION = "fill_cash_ledger_mark_to_market"
_TAIPEI = timezone(timedelta(hours=8))  # Taiwan has no daylight saving time


def _flat_book(raw, binding_id):
    """True only when raw ledger facts at pnl_at show NAV equal to cash."""
    def first(*values):
        return next((n for n in map(number, values) if n is not None), None)

    lineage = raw.get("paper_account_lineage_binding_ids")
    owned = {binding_id, *(lineage if isinstance(lineage, list) and binding_id in lineage else [])}
    end, pnl = _time(raw.get("pnl_at")), number(raw.get("pnl"))
    obs = {}
    for sample in raw.get("quarter_equity_observations") or []:
        if not (isinstance(sample, dict) and sample.get("status") == "known" and sample.get("binding_id") in owned
                and sample.get("runtime_id", raw.get("runtime_id")) == raw.get("runtime_id")
                and sample.get("valuation_method") == _LEDGER_DEFINITION and _time(sample.get("as_of")) == end):
            continue
        capital, observed = number(sample.get("initial_cash")), number(sample.get("pnl"))
        equity = first(sample.get("equity"), sample.get("portfolio_value"))
        if (None not in (pnl, capital, observed, equity) and capital > 0
                and math.isclose(observed, pnl, rel_tol=1e-9, abs_tol=1e-6)
                and math.isclose(equity, capital + pnl, rel_tol=1e-9, abs_tol=1e-6)):
            obs = sample  # a later sample at the same instant wins, as in the owner read
    initial = first(obs.get("initial_cash"), raw.get("initial_cash"))
    equity = first(obs.get("equity"), obs.get("portfolio_value"), raw.get("portfolio_value"), raw.get("equity"),
                   initial + pnl if initial is not None and pnl is not None else None)
    cash = number(obs.get("cash"))
    if cash is None and number(raw.get("ledger_cash")) is not None:
        marked, fills = number(raw.get("ledger_cash_fill_count")), number(raw.get("ledger_fill_count"))
        if marked is not None and fills is not None and marked < fills:
            return False
        cash = number(raw["ledger_cash"])
    if cash is None:
        account = raw.get("account_facts") if isinstance(raw.get("account_facts"), dict) else {}
        metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
        cash = first(raw.get("cash"), account.get("cash"), metrics.get("cash"))
    if cash is None and raw.get("positions") == [] and raw.get("position_count") == 0:
        fills = first(raw.get("ledger_fill_count"), obs.get("fill_count"))
        if fills == 0 or (equity is not None and initial is not None
                          and math.isclose(equity, initial, rel_tol=0, abs_tol=1e-6)):
            cash = equity
    return equity is not None and cash is not None and abs(equity - cash) < 1e-6


def pnl_groups(facts, *, include_members=False):
    """Comparable economic scope; coverage denominator is every operator in the stage.

    facts is independently read registry identity + raw telemetry, never Pulse.
    Cumulative ledger PnL is inception-to-date: start and mark times differ per
    persona without making totals incomparable. Open books must share a Taipei
    mark day; a flat book's total no longer moves and joins the latest open day.
    Other definitions require the exact same interval.
    When include_members is True, ledger cohorts also emit sorted unique
    member_runtime_ids across all scoped cohort members (including eligible
    members with missing PnL); non-ledger groups and default callers stay unchanged.
    Historical row PnL stays numeric even when its source is no longer current.
    """
    scoped = []
    for fact in facts:
        scope = pnl_scope(fact["raw"], fact["stage"], fact["binding_id"])
        if scope is None:
            continue
        day = None
        if scope[4] == _LEDGER_DEFINITION and not _flat_book(fact["raw"], fact["binding_id"]):
            day = _time(scope[3]).astimezone(_TAIPEI).date().isoformat()
        scoped.append((fact, scope, day))
    latest_open_day = {}
    for _, scope, day in scoped:
        if day:
            cohort = (scope[0], scope[1])
            latest_open_day[cohort] = max(day, latest_open_day.get(cohort, day))

    groups = {}
    for fact, scope, day in scoped:
        stage, currency, start, end, definition = scope
        key = scope
        if definition == _LEDGER_DEFINITION:
            key = (stage, currency, definition, day or latest_open_day.get((stage, currency)))
        group = groups.setdefault(key, {"stage": stage, "currency": currency, "start": start, "end": end,
                                        "definition": definition, "value": None, "covered": set(),
                                        "members": set()})
        if _time(start) < _time(group["start"]):
            group["start"] = start
        if _time(end) > _time(group["end"]):
            group["end"] = end
        rid = fact.get("runtime_id")
        if not (isinstance(rid, str) and rid.strip()):
            rid = fact["raw"].get("runtime_id")
        if isinstance(rid, str) and rid.strip():
            group["members"].add(rid.strip())
        value = number(fact["raw"].get("pnl"))
        if value is not None:
            group["value"] = (group["value"] or 0) + value
            group["covered"].add(fact["persona_id"])
    return [{"stage": g["stage"], "currency": g["currency"], "period": g["start"], "period_start_at": g["start"],
             "period_end_at": g["end"], "as_of": g["end"], "pnl_definition": g["definition"], "value": g["value"],
             "covered_persona_count": len(g["covered"]),
             "eligible_persona_count": len({f["persona_id"] for f in facts if f["stage"] == g["stage"]}),
             **({"member_runtime_ids": sorted(g["members"])}
                if include_members and g["definition"] == _LEDGER_DEFINITION else {})}
            for g in sorted(groups.values(), key=lambda g: (
                g["stage"], g["currency"], g["start"], g["end"], g["definition"]))]


def _quantity_unit(unit, symbol):
    if not isinstance(unit, str):
        return unit
    code = unit.strip().lower()
    labels = {
        "shares": {"zh-TW": "股", "en-US": "shares"},
        "lots": {"zh-TW": "張", "en-US": "lots"},
        "contracts": {"zh-TW": "口", "en-US": "contracts"},
    }
    aliases = {"share": "shares", "股": "shares", "lot": "lots", "張": "lots",
               "contract": "contracts", "口": "contracts"}
    if code in {"absolute_order_quantity", "order_quantity", "quantity"}:
        # Same established unit semantics as the page. Symbol is from the
        # independent strategy-spec owner read, never a Pulse label.
        return labels["shares"] if re.fullmatch(r"[A-Za-z0-9]+\.(TWSE|TPEX)", symbol, re.I) else {
            "zh-TW": "單位", "en-US": "units"}
    return labels.get(aliases.get(code, code), unit)


def fill_rate_facts(raw, symbol=""):
    """Availability of source quantity evidence, preserving its values and window.

    An absent status retains the old known-ratio interpretation only when both
    quantities are established. Unit localization needs a source unit; a generic
    quantity becomes shares only for independently verified TW equity symbols.
    """
    details = raw.get("fill_rate_details")
    details = details if isinstance(details, dict) else {}
    numerator, denominator = number(details.get("numerator")), number(details.get("denominator"))
    status = raw.get("fill_rate_status") or details.get("status")
    reason = raw.get("fill_rate_unavailable_reason") or raw.get("fill_rate_reason") or details.get("reason")
    if status == "unavailable" or reason in {"source_unavailable", "telemetry_unavailable"}:
        state = "unavailable"
    elif source_stale(raw) or status == "stale" or reason in {"stale", "telemetry_stale"}:
        state = "stale"
    elif (reason == "no_submitted_orders" or status == "no_orders"
          or (status == "known" and denominator == 0 and numerator in (None, 0))):
        state = "no_orders"
    elif (status in (None, "known") and numerator is not None and numerator >= 0
          and denominator is not None and denominator > 0 and numerator <= denominator):
        state = "known"
    else:
        state = "unknown"
    unit = raw.get("quantity_unit") or details.get("quantity_unit") or details.get("unit")
    return {"filled_quantity": numerator, "requested_quantity": denominator,
            "fill_rate_state": state, "fill_rate_window": details.get("window"),
            **({"quantity_unit": _quantity_unit(unit, symbol)} if unit else {})}
