"""Independent raw-ledger facts shared by the two existing release QA paths.

Stdlib only. No Pulse response, requests, files, cache or runtime policy.
Keep this helper outside probes/: release discovery treats every direct,
non-hidden regular file there as a probe declaration.
"""
from __future__ import annotations

import json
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


def served_trade_count(raw):
    """The count readers show: ledger_fill_count, else total_trades when absent or null."""
    count = raw.get("ledger_fill_count")
    return raw.get("total_trades") if count is None else count


def _authorized_lineage(raw, binding_id):
    allowed = {binding_id} if binding_id else set()
    if not binding_id or not isinstance(raw, dict):
        return allowed
    lineage = raw.get("paper_account_lineage_binding_ids")
    if (isinstance(lineage, list) and binding_id in lineage
            and all(isinstance(bid, str) and bid.strip() for bid in lineage)):
        allowed.update(lineage)
    return allowed


def ledger_currency(raw, binding_id):
    """PnL currency from the runtime's own ledger/position facts (#7872 rule).

    Read from the raw telemetry summary, never from the pulse. Returns
    (currency, raw_claim_conflicts): currency is None for mixed or unknown,
    exactly where #7872 keeps pnl_currency null. raw_claim_conflicts is True
    when raw pnl_currency is present but the ledger facts disagree with it.
    """
    return _ledger_currency_facts(raw, binding_id)[:2]


def ledger_currency_mixed(raw, binding_id):
    """True when the runtime's own facts name more than one currency, not merely none."""
    return _ledger_currency_facts(raw, binding_id)[2]


def _ledger_currency_facts(raw, binding_id):
    def codes(record, *keys):
        if not isinstance(record, dict):
            return []
        return [c for k in keys if (c := iso(record.get(k)))]
    allowed = _authorized_lineage(raw, binding_id)
    def own(record):
        bid = record.get("binding_id")
        return not (binding_id and bid and bid not in allowed)
    metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
    account = raw.get("account_facts") if isinstance(raw.get("account_facts"), dict) else {}
    claims = {c for c in (iso(raw.get("pnl_currency")), iso(metrics.get("pnl_currency"))) if c}
    declared = {c for c in (
        iso(raw.get("currency")),
        iso(raw.get("ledger_currency")),
        iso(account.get("currency")),
        iso(account.get("ledger_currency")),
        iso(account.get("pnl_currency")),
    ) if c}
    facts, by_symbol, mixed, unlabelled_position = set(), {}, False, False
    for symbol, value in (raw.get("_currency_by_symbol") or {}).items():
        if iso(value):
            facts.add(iso(value))
            by_symbol[str(symbol).strip()] = iso(value)
    for symbol, mark in (raw.get("_marks_by_symbol") or {}).items():
        if isinstance(mark, dict) and own(mark):
            mark_codes = codes(mark, "quote_currency", "currency")
            if mark_codes:
                facts.update(mark_codes)
                by_symbol.setdefault(str(symbol).strip(), mark_codes[0])
    for position in raw.get("positions") or []:
        if not isinstance(position, dict):
            continue
        quantity = number(position.get("quantity"))
        pos_codes = codes(position, "currency", "pnl_currency", "quote_currency")
        if pos_codes:
            facts.update(pos_codes)
        else:
            mapped = by_symbol.get(
                str(position.get("instrument_id") or position.get("symbol") or "").strip()
            ) or by_symbol.get(str(position.get("symbol") or "").strip())
            if mapped:
                facts.add(mapped)
            elif quantity is None or abs(quantity) > 1e-12:
                unlabelled_position = True
    for group in (raw.get("positions_by_underlying") or {}).values():
        for instrument in (group.get("instruments") or []) if isinstance(group, dict) else []:
            facts.update(codes(instrument, "currency", "quote_currency"))
    for key in ("ledgers", "constituent_ledgers", "member_virtual_books"):
        for ledger in raw.get(key) or []:
            if not isinstance(ledger, dict):
                continue
            mixed = mixed or str(ledger.get("pnl_currency_status") or "").strip().lower() == "mixed"
            facts.update(codes(ledger, "pnl_currency", "currency", "quote_currency"))
    refs, history = list(raw.get("mark_refs") or []), set()
    for observation in raw.get("quarter_equity_observations") or []:
        if not isinstance(observation, dict) or observation.get("status") != "known":
            continue
        # A sample proves a currency only for its own tenant, runtime and authorized binding.
        if (observation.get("runtime_id") != raw.get("runtime_id")
                or observation.get("tenant_id") not in (None, raw.get("tenant_id"))
                or (binding_id and observation.get("binding_id") not in allowed)):
            continue
        if raw.get("pnl_at") and observation.get("as_of") and observation.get("as_of") != raw.get("pnl_at"):
            history.update(codes(observation, "currency", "pnl_currency"))
            for ref in observation.get("mark_refs") or []:
                history.update(codes(ref, "quote_currency", "currency"))
            continue
        facts.update(codes(observation, "currency", "pnl_currency"))
        refs += observation.get("mark_refs") or []
    for ref in refs:
        facts.update(codes(ref, "quote_currency", "currency"))
    if isinstance(raw.get("last_fill"), dict) and iso(raw["last_fill"].get("currency")):
        facts.add(iso(raw["last_fill"].get("currency")))
    facts.update(declared)
    conflict = bool(claims and (mixed or len(claims) > 1 or facts - claims))
    every = facts | claims
    # A summary scalar must not hide a second currency in the same stale ledger's history.
    if history and (_heartbeat_stale(raw) or _telemetry_degraded(raw)):
        mixed = mixed or len(every | history) > 1
        conflict = conflict or bool(claims and history - claims)
    mixed = mixed or len(every) > 1 or str(raw.get("pnl_currency_status") or "").strip().lower() == "mixed"
    if mixed or not every or (unlabelled_position and not (claims or declared)):
        return None, conflict, mixed
    return next(iter(every)), conflict, False


def raw_binding_matches(raw, binding_id):
    """True only when raw supplies at least one matching binding claim and no conflicting claim."""
    if not isinstance(raw, dict) or not isinstance(binding_id, str) or not binding_id.strip():
        return False
    if raw.get("binding_id") in (None, "") and raw.get("runtime_binding_id") in (None, ""):
        return False
    return all(raw.get(k) in (None, "", binding_id)
               for k in ("binding_id", "runtime_binding_id", "pnl_binding_id"))


def _binding_claims_match(binding, binding_id):
    if not isinstance(binding, dict) or not isinstance(binding_id, str) or not binding_id.strip():
        return False
    if _binding_id(binding) != binding_id:
        return False
    # Beside an explicit runtime_binding_id, a binding_id equal to the record's own
    # persona_capital_binding_id names the capital authority, not this runtime binding.
    capital = binding.get("persona_capital_binding_id")
    generic = ((None, "", binding_id, capital) if binding.get("runtime_binding_id") == binding_id
               else (None, "", binding_id))
    return binding.get("runtime_binding_id") in (None, "", binding_id) and binding.get("binding_id") in generic


def pnl_definition(raw):
    if raw.get("pnl_definition"):
        return raw["pnl_definition"]
    b1, b2 = raw.get("binding_id"), raw.get("runtime_binding_id")
    if b1 and b2 and b1 != b2:
        return None
    bid = b1 or b2
    allowed = _authorized_lineage(raw, bid)
    for observation in raw.get("quarter_equity_observations") or []:
        if (isinstance(observation, dict) and observation.get("status") == "known"
                and observation.get("binding_id") in allowed
                and observation.get("as_of") == raw.get("pnl_at")):
            return observation.get("valuation_method")
    return None


def _time(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def _source_bound(value):
    """This source time when it has happened; a future or unreadable one bounds nothing."""
    at = _time(value)
    return at if at is not None and at <= datetime.now(timezone.utc) else None


def _report_value(raw):
    """The time this report is attributed to, as supplied.

    collected_at, else last_event_at, else the heartbeat. The owner writes
    staleness.last_known_at only once last_heartbeat_at expires, and a rebind
    clears that heartbeat. So an expired or degraded report needs both, naming
    one instant; a fresh one has only the heartbeat. The owner's
    event watermark is not one: it can raise a valuation bound but does not say
    when this report was made.
    """
    primary = next((raw[key] for key in ("collected_at", "last_event_at") if raw.get(key) is not None), None)
    if primary is not None:
        return primary
    stale = raw.get("staleness")
    known = stale.get("last_known_at") if isinstance(stale, dict) else None
    beat = raw.get("last_heartbeat_at")
    if known is None:
        return None if _heartbeat_stale(raw) or _telemetry_degraded(raw) else beat
    return known if _same_instant(known, beat) else None


def _same_instant(left, right):
    """True when two readable zoned times name one instant, however each is spelled."""
    at = _time(left)
    return at is not None and at == _time(right)


def _valuation_bound(raw):
    """The latest time this report's book and valuations may claim; None refuses them.

    The report's time is collected_at, else last_event_at. A heartbeat delivered
    late rewinds both to its own time, while the owner's same-binding event
    watermark keeps the newer event it had already accepted.
    """
    collected = raw.get("collected_at")
    bound = _source_bound(raw.get("last_event_at") if collected is None else collected)
    if bound is None or collected is None or not _same_instant(collected, raw.get("last_event_at")):
        return bound
    latest = _source_bound(raw.get("_binding_latest_event_at"))
    return latest if latest is not None and latest > bound else bound


def _heartbeat_stale(raw):
    if not isinstance(raw, dict):
        return False
    if raw.get("stale") is True or raw.get("is_stale") is True:
        return True
    stale = raw.get("staleness")
    if stale is None:
        return False
    if not isinstance(stale, dict):
        return True
    # The owner writes this block only on expiry, truncating the age (90.5s is 90),
    # so only an age below the threshold shows that a present block is fresh.
    age, threshold = number(stale.get("age_seconds")), number(stale.get("threshold_seconds"))
    return bool(
        stale.get("is_stale")
        or str(stale.get("status") or "").strip().lower() == "stale"
        or stale.get("last_known_at")
        or age is None or threshold is None or age >= threshold
    )


def _telemetry_degraded(raw):
    return isinstance(raw, dict) and (raw.get("health_summary") or {}).get("telemetry") == "degraded"


_STAGE_ALIASES = {"paper_running": "paper", "canary_running": "canary", "live_running": "live"}


def _stage_claims(record):
    if not isinstance(record, dict):
        return set()
    claims = set()
    for key in ("deployment_stage", "deployment_mode", "deploymentStage"):
        val = record.get(key)
        if val in (None, ""):
            continue
        if not isinstance(val, str) or not val.strip():
            return None
        normalized = val.strip().lower()
        claims.add(_STAGE_ALIASES.get(normalized, normalized))
    return claims


def _binding_stage(binding):
    claims = _stage_claims(binding)
    if claims is None or len(claims) != 1:
        return ""
    stage = next(iter(claims))
    return "" if stage in {"none", "unknown"} else stage


def _binding_id(binding):
    for key in ("runtime_binding_id", "binding_id", "id"):
        val = binding.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _binding_tenant_claims(binding):
    metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
    return {
        str(value)
        for value in (binding.get("tenant_id"), metadata.get("tenant_id"))
        if value not in (None, "")
    }


def _is_market_input_stale_paper_pause(binding, *, raw=None, binding_id=None, allow_pending=False):
    if not isinstance(binding, dict):
        return False
    if _binding_stage(binding) != "paper":
        return False
    status = str(binding.get("status") or "").strip().lower()
    allowed_statuses = {"paused", "pending_pause"} if allow_pending else {"paused"}
    if status not in allowed_statuses or binding.get("retired_at") not in (None, ""):
        return False
    meta = binding.get("metadata")
    admission = meta.get("session_admission") if isinstance(meta, dict) else None
    if not isinstance(admission, dict):
        return False
    if str(admission.get("reason_code") or "").strip() != "market_input_stale":
        return False
    if admission.get("resumed_at") not in (None, ""):
        return False
    if binding_id is not None and not _binding_claims_match(binding, str(binding_id)):
        return False
    if isinstance(raw, dict):
        tenant = raw.get("tenant_id")
        if not tenant or _binding_tenant_claims(binding) != {str(tenant)}:
            return False
        rid = raw.get("runtime_id")
        if not rid or (binding.get("runtime_id") is not None and str(binding["runtime_id"]) != str(rid)):
            return False
    return True


def ambiguous_registry_identity(people, bindings):
    """True when tenant personas or in-scope bindings do not name each runtime once.

    Telemetry is read and summed per runtime, so a repeated persona, runtime or
    binding, or one record naming two bindings, cannot be attributed. Callers
    refuse before reading telemetry.
    """
    def repeated(values):
        named = [str(v).strip() for v in values if v not in (None, "")]
        return len(named) != len(set(named))

    return (repeated(p.get("persona_id") or p.get("id") for p in people)
            or repeated(b.get("runtime_id") for b in bindings)
            or repeated(_binding_id(b) for b in bindings)
            or any(not _binding_claims_match(b, _binding_id(b)) for b in bindings if _binding_id(b)))


def _same_json(before, after):
    """Equality that keeps JSON types apart: == reads true as 1, the probe rule does not."""
    return json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)


def _same_records(before, after, identity, view=lambda record: record):
    """True when two reads hold the same records, whatever their list order.

    A list without one unique, non-blank text identity per object is compared exactly.
    """
    if _same_json(before, after):
        return True
    keyed = []
    for records in (before, after):
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            return False
        by_id = {}
        for record in records:
            key = identity(record)
            # Unique as ambiguous_registry_identity reads it: without surrounding space.
            if not isinstance(key, str) or not key.strip() or key.strip() in by_id:
                return False
            by_id[key.strip()] = view(record)
        keyed.append(by_id)
    return _same_json(keyed[0], keyed[1])


def _without_retired_update_time(binding):
    retired = str(binding.get("status") or "").strip().lower() == "retired" or binding.get("retired_at")
    return {**binding, "updated_at": None} if retired and "updated_at" in binding else binding


def same_personas(before, after):
    """Both witnesses join personas by identity, never by position."""
    return _same_records(before, after, lambda p: p.get("persona_id") or p.get("id"))


def same_runtime_bindings(before, after):
    """Both witnesses join bindings by identity and exclude retired ones.

    So list order and a retired binding's updated_at value carry nothing; every
    other field must be equal.
    """
    def identity(binding):
        claimed = _binding_id(binding)
        return claimed if _binding_claims_match(binding, claimed) else None

    return _same_records(before, after, identity, _without_retired_update_time)


def market_input_pause_withholds_rank(binding):
    """Unresumed market-input pause, other than the after-close one, per the registry.

    Mirrors the product ranking rule: a fresh heartbeat is not a resume. It does
    not affect source staleness or ledger subtotal comparability.
    """
    if not isinstance(binding, dict):
        return False
    meta = binding.get("metadata")
    admission = meta.get("session_admission") if isinstance(meta, dict) else None
    if not isinstance(admission, dict) or admission.get("resumed_at"):
        return False
    reason = str(admission.get("reason_code") or "").strip()
    return (str(binding.get("status") or "").strip().lower() in {"paused", "pending_pause"}
            and reason.startswith("market_input_") and reason != "market_input_session_closed")


def _known_valued_sample_at_pnl_at(raw, binding_id=None):
    """True when raw holds a reconciled known quarter_equity sample at raw['pnl_at']."""
    pnl = number(raw.get("pnl"))
    pnl_time = _time(raw.get("pnl_at"))
    bid = binding_id or raw.get("binding_id") or raw.get("runtime_binding_id")
    if pnl is None or pnl_time is None or not bid:
        return False
    for k in ("binding_id", "runtime_binding_id", "pnl_binding_id"):
        val = raw.get(k)
        if val not in (None, "", bid):
            return False
    rid = raw.get("runtime_id")
    period_start = _time(raw.get("pnl_period_start_at"))
    raw_def = raw.get("pnl_definition")
    matched = False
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
        equity = number(obs.get("equity"))
        observed_pnl = number(obs.get("pnl"))
        if not (capital is not None and capital > 0 and equity is not None and observed_pnl is not None
                and math.isclose(observed_pnl, pnl, rel_tol=1e-9, abs_tol=1e-6)
                and math.isclose(equity, capital + pnl, rel_tol=1e-9, abs_tol=1e-6)):
            return False
        matched = True
    return matched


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


def source_stale(raw, binding_id=None, *, binding=None, degraded_is_stale=False):
    if _heartbeat_stale(raw):
        return True
    effective_bid = binding_id or (_binding_id(binding) if isinstance(binding, dict) else None)
    if ((degraded_is_stale or _is_market_input_stale_paper_pause(
            binding, raw=raw, binding_id=effective_bid, allow_pending=True))
            and _telemetry_degraded(raw)):
        return True
    failure = raw.get("_valuation_failure")
    if not failure:
        return False
    return not last_valued_sample_after_failure(raw, binding_id=effective_bid)


def _claims_equal(record, keys, expected):
    """True when each of these values the record supplies is the expected amount."""
    if not isinstance(record, dict):
        return True
    return all((actual := number(record[key])) is not None
               and math.isclose(actual, expected, rel_tol=0, abs_tol=1e-5)
               for key in keys if record.get(key) is not None)


def _owned_by_book(record, runtime, tenant, bindings, account_ids):
    """True when every identity and stage claim a record supplies is this paper book's."""
    if not isinstance(record, dict):
        return False
    for keys, owned in ((("tenant_id",), {tenant}), (("runtime_id",), {runtime}),
                        (("binding_id", "runtime_binding_id", "pnl_binding_id"), bindings),
                        (("capital_pool_id", "paper_account_id"), account_ids)):
        for key in keys:
            value = record.get(key)
            if value not in (None, "") and not (isinstance(value, str) and value in owned):
                return False
    return _stage_claims(record) in (set(), {"paper"})


def _book_currency_evidence(raw, runtime, tenant, bindings, account_ids, end):
    """raw with only the currency evidence attributable to this paper book.

    A record may inherit the summary's identity by omitting a claim, but every
    claim it supplies must be this book's. A held mark must name its binding, as
    the telemetry writer always does; quote refs carry none.
    """
    def mine(record):
        return _owned_by_book(record, runtime, tenant, bindings, account_ids)

    def own(records):
        return [r for r in records or [] if mine(r)]

    def dated(observation):
        start, at = _time(observation.get("period_start_at")), _time(observation.get("as_of"))
        return start is not None and at is not None and start <= at <= end

    scoped = {**raw,
              "_marks_by_symbol": {s: m for s, m in (raw.get("_marks_by_symbol") or {}).items()
                                   if mine(m) and m.get("binding_id") in bindings},
              "mark_refs": own(raw.get("mark_refs")),
              "quarter_equity_observations": [{**o, "mark_refs": own(o.get("mark_refs"))}
                                              for o in own(raw.get("quarter_equity_observations")) if dated(o)],
              # Every dated sample of this book is currency evidence, with or without a summary scalar.
              "pnl_at": None}
    for key in ("ledgers", "constituent_ledgers", "member_virtual_books"):
        scoped[key] = own(raw.get(key))
    for key in ("metrics", "account_facts", "last_fill"):
        if not mine(raw.get(key)):
            scoped.pop(key, None)
    return scoped


# A label holding any of these names a date or a time, not just a display period.
_NAMES_A_TIME = re.compile(r"\d{8}|\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}"
                           r"|\d{4}-?W\d{2}|\d{1,2}:\d{2}")


def _period_claims_agree(raw, start, end):
    """Every time a summary states for its PnL period is the observation's.

    The browser witness reads pnl_period and pnl_period_label before
    pnl_period_start_at. A label naming no time (2026Q4) claims nothing here.
    One that does must be the start date alone (YYYY-MM-DD) or a zoned
    timestamp of the start instant; anything else cannot prove it agrees.
    """
    period = raw.get("pnl_period")
    claims = [(raw.get("pnl_at"), end), (raw.get("pnl_period_end_at"), end), (raw.get("pnl_period_start_at"), start)]
    if isinstance(period, dict):
        claims += [(period.get("start_at"), start), (period.get("as_of"), end), (period.get("end_at"), end)]
    if any(value is not None and _time(value) != moment for value, moment in claims):
        return False
    for label in (period, raw.get("pnl_period_label")):
        if not isinstance(label, str) or not _NAMES_A_TIME.search(label):
            continue
        named = label.strip()
        if named != start.date().isoformat() and _time(named) != start:
            return False
    return True


def _proven_flat_paper_book(raw, binding_id, *, binding=None):
    """Independently prove a flat paper cash book from raw ledger evidence.

    Returns (obs, capital, equity, pnl, currency) only when every book,
    identity, lineage, fill-coverage, timestamp, currency, and cash/equity
    invariant holds; otherwise returns None.
    """
    if not isinstance(raw, dict) or raw.get("_valuation_failure"):
        return None
    runtime, tenant = raw.get("runtime_id"), raw.get("tenant_id")
    if not (isinstance(runtime, str) and runtime.strip()
            and isinstance(tenant, str) and tenant.strip()
            and isinstance(binding_id, str) and binding_id.strip()):
        return None
    if not raw_binding_matches(raw, binding_id):
        return None
    if binding is not None:
        if (not isinstance(binding, dict) or _binding_stage(binding) != "paper"
                or not _binding_claims_match(binding, binding_id)
                or _binding_tenant_claims(binding) != {tenant}
                or (binding.get("runtime_id") is not None and str(binding["runtime_id"]) != runtime)):
            return None
    raw_stages = _stage_claims(raw)
    if raw_stages is None or (raw_stages and raw_stages != {"paper"}):
        return None
    # The product joins a summary to its binding on this stage and on its time.
    if (raw.get("deployment_stage") or raw.get("environment")) not in (None, "", "paper"):
        return None
    # Whichever time is adopted must have happened, within this binding.
    reported_at = _source_bound(_report_value(raw))
    if reported_at is None:
        return None
    bound_from = binding and (binding.get("activated_at") or binding.get("created_at"))
    if bound_from and (_time(bound_from) is None or reported_at < _time(bound_from)):
        return None
    if raw.get("positions_source") != "ledger_book":
        return None
    book = raw.get("ledger_book")
    if not isinstance(book, dict) or book.get("refusal") is not None:
        return None
    if book.get("tenant_id") not in (None, "", tenant) or book.get("runtime_id") not in (None, "", runtime):
        return None
    account = book.get("paper_account")
    if account is not None:
        if (not isinstance(account, dict) or account.get("deployment_mode") != "paper"
                or _stage_claims(account) != {"paper"}
                or account.get("runtime_id") not in (None, runtime)
                or account.get("tenant_id") not in (None, tenant)):
            return None
    facts = book.get("account_facts")
    if not isinstance(facts, dict) or facts.get("unavailable_reason") is not None:
        return None
    if facts.get("tenant_id") not in (None, "", tenant) or facts.get("runtime_id") not in (None, "", runtime):
        return None
    account_ids = set()
    binding_meta = binding.get("metadata") if isinstance(binding, dict) and isinstance(binding.get("metadata"), dict) else None
    for container in (binding, binding_meta, raw, book, account, facts):
        if not isinstance(container, dict):
            continue
        for key in ("capital_pool_id", "paper_account_id"):
            val = container.get(key)
            if val in (None, ""):
                continue
            if not isinstance(val, str) or not val.strip():
                return None
            account_ids.add(val)
    if len(account_ids) > 1:
        return None
    if "revision" in book or "ledger_revision" in facts:
        rev, lrev = book.get("revision"), facts.get("ledger_revision")
        if type(rev) is not int or type(lrev) is not int or rev != lrev:
            return None
    allowed = _authorized_lineage(raw, binding_id)
    booked_by = book.get("binding_id")
    if not isinstance(booked_by, str) or not booked_by.strip() or booked_by not in allowed:
        return None
    book_lineage = facts.get("binding_lineage")
    if book_lineage is None:
        if booked_by != binding_id:
            return None
        obs_allowed = {booked_by}
    else:
        if (not isinstance(book_lineage, list)
                or not all(isinstance(x, str) and x.strip() for x in book_lineage)
                or binding_id not in book_lineage or booked_by not in book_lineage):
            return None
        obs_allowed = allowed & set(book_lineage)
    book_positions = facts.get("positions", book.get("positions"))
    if (not isinstance(book_positions, list) or len(book_positions) != 0
            or book.get("positions") not in (None, [])
            or raw.get("positions") not in (None, [])
            # The owner drops all three when its book is current and flat.
            or raw.get("positions_by_underlying") not in (None, {})
            or raw.get("positions_status") not in (None, "")
            or raw.get("positions_unavailable_reason") not in (None, "")
            or type(raw.get("position_count")) is not int or raw.get("position_count") != 0):
        return None

    def _nonneg_int(v):
        return type(v) is int and v >= 0

    covered = facts.get("fill_count")
    ahead = raw.get("_counted_fill_ahead")
    since = raw.get("_fills_since_book")
    counts = [raw[k] for k in ("_counted_fill_through", "_counted_fill_total", "executed_trade_count",
                               "ledger_fill_count") if raw.get(k) is not None]
    if ahead is not None and (not isinstance(ahead, str) or not re.fullmatch(r"[0-9a-f]+", ahead)):
        return None
    if since is not None and (not isinstance(since, list) or not all(
            isinstance(fill, list) and len(fill) == 3 and _nonneg_int(fill[0]) for fill in since)):
        return None
    if not _nonneg_int(covered) or not all(_nonneg_int(c) for c in counts):
        return None
    sequence = (raw.get("_counted_fill_through") or 0) + int(ahead or "0", 16).bit_length()
    if max([sequence, *counts, *(fill[0] for fill in since or [])]) > covered:
        return None
    # The owner never serves a fill count below the fills its book holds; without
    # ledger_fill_count, readers show total_trades.
    served = [raw.get("executed_trade_count"), raw.get("ledger_fill_count")]
    if raw.get("ledger_fill_count") is None:
        metrics = raw.get("metrics")
        served += [raw.get("total_trades"), metrics.get("total_trades") if isinstance(metrics, dict) else None]
    if any(value is not None and (type(value) is not int or value != covered) for value in served):
        return None
    # The identity list may be absent or truncated, but cannot name more fills than the book.
    counted_ids = raw.get("_counted_fill_ids")
    if counted_ids is not None and (
            not isinstance(counted_ids, list)
            or not all(isinstance(i, str) and i.strip() for i in counted_ids)
            or len(set(counted_ids)) > covered):
        return None

    booked_at = _time(book.get("event_time"))
    if booked_at is None:
        return None
    collected = _time(raw.get("collected_at"))
    last_event = _time(raw.get("last_event_at"))
    if raw.get("collected_at") is not None and collected is None:
        return None
    if raw.get("last_event_at") is not None and last_event is None:
        return None
    source_bound = reported_at if collected is None and last_event is None else _valuation_bound(raw)
    if source_bound is None:
        return None
    if booked_at > source_bound:
        return None
    if raw.get("ledger_cash_as_of") is not None:
        # When this cash was first seen: never later than the book, nor than the
        # report carrying it.
        cash_seen_at = _time(raw["ledger_cash_as_of"])
        if cash_seen_at is None or cash_seen_at > booked_at or cash_seen_at > reported_at:
            return None
    filled_at = None
    if raw.get("last_fill") is not None:
        if not isinstance(raw["last_fill"], dict):
            return None
        filled_at = _time(raw["last_fill"].get("at"))
        if filled_at is None or filled_at >= booked_at:
            return None

    raw_observations = raw.get("quarter_equity_observations")
    if not isinstance(raw_observations, list) or not raw_observations:
        return None
    if any(not isinstance(o, dict) or _time(o.get("as_of")) is None for o in raw_observations):
        return None
    end = max(_time(o["as_of"]) for o in raw_observations)
    if end > source_bound:
        return None
    if filled_at is not None and filled_at > end:
        return None
    # Judged as a stale book: any authorized sample naming another currency refuses it.
    currency, conflict = ledger_currency({**raw, "stale": True}, binding_id)
    if currency is None or conflict:
        return None
    # A sample counting more fills than the book holds means the book does not cover them.
    if any(o.get("status") == "known" and o.get("runtime_id") == runtime and o.get("binding_id") in obs_allowed
           and o.get("tenant_id") in (None, tenant)
           and (type(o.get("fill_count")) is not int or not 0 <= o["fill_count"] <= covered)
           for o in raw_observations):
        return None
    latest = [o for o in raw_observations if _time(o["as_of"]) == end]
    # Every layer of this book; a currency or cash claim on any of them must agree.
    layers = [record for record in (raw, raw.get("metrics"), raw.get("account_facts"), book, facts, *latest)
              if isinstance(record, dict)]
    if any(record[key] not in (None, "") and iso(record[key]) != currency
           for record in (*layers, account or {})
           for key in ("currency", "ledger_currency", "pnl_currency", "base_currency") if key in record):
        return None
    # Row currency reads no sample ledger_currency, so an earlier sample's claim is judged here.
    if any(o.get("runtime_id") == runtime and o.get("binding_id") in obs_allowed
           and o.get("ledger_currency") not in (None, "") and iso(o["ledger_currency"]) != currency
           for o in raw_observations):
        return None

    values = []
    for obs in latest:
        obs_stages = _stage_claims(obs)
        if obs_stages is None or (obs_stages and obs_stages != {"paper"}):
            return None
        for key in ("capital_pool_id", "paper_account_id"):
            val = obs.get(key)
            if val in (None, ""):
                continue
            if not isinstance(val, str) or not val.strip():
                return None
            account_ids.add(val)
        if len(account_ids) > 1:
            return None
        capital = number(obs.get("initial_cash"))
        equity = number(obs.get("equity"))
        pnl = number(obs.get("pnl"))
        start = _time(obs.get("period_start_at"))
        method = obs.get("valuation_method")
        # The period starts with the ledger: no fill of this book precedes it, and
        # a book holding fills cannot have been written before it.
        if start is not None and ((filled_at is not None and filled_at < start)
                                  or (covered and booked_at < start)):
            return None
        if (obs.get("status") != "known" or obs.get("reason")
                or obs.get("runtime_id") != runtime
                or obs.get("binding_id") not in obs_allowed
                or obs.get("tenant_id") not in (None, tenant)
                or method != _LEDGER_DEFINITION or start is None or start > end
                or obs.get("mark_refs") != []
                or type(obs.get("fill_count")) is not int or obs.get("fill_count") != covered
                or capital is None or capital <= 0 or equity is None or pnl is None
                or not math.isclose(equity, capital + pnl, rel_tol=0, abs_tol=1e-5)):
            return None
        if not _claims_equal(obs, ("portfolio_value",), equity):
            return None
        if not _period_claims_agree(raw, start, end):
            return None
        if raw.get("pnl_definition") not in (None, method):
            return None
        scalar_checks = (
            ("pnl", pnl, 1e-5),
            ("initial_cash", capital, 1e-6),
            ("portfolio_value", equity, 1e-5),
            ("equity", equity, 1e-5),
        )
        for key, expected_val, tol in scalar_checks:
            if raw.get(key) is not None:
                actual_val = number(raw[key])
                if actual_val is None or not math.isclose(actual_val, expected_val, rel_tol=0, abs_tol=tol):
                    return None
        values.append((start, capital, equity, pnl, method))
    if any(value != values[0] for value in values[1:]):
        return None
    # An explicit foreign identity or other stage on a proving record contradicts the book.
    if not all(_owned_by_book(record, runtime, tenant, obs_allowed, account_ids)
               for record in (book, account, facts, raw.get("metrics"), raw.get("account_facts"),
                              raw.get("last_fill"), *latest)
               if isinstance(record, dict)):
        return None
    # Claims above can contradict the currency; only this book's evidence can prove it.
    evidence = _book_currency_evidence(raw, runtime, tenant, obs_allowed, account_ids, end)
    if ledger_currency(evidence, binding_id) != (currency, False):
        return None

    _, capital, equity, pnl, _ = values[0]
    book_cash, book_initial = number(facts.get("cash")), number(facts.get("initial_cash"))
    if (book_cash is None or book_initial is None
            or not math.isclose(book_initial, capital, rel_tol=0, abs_tol=1e-5)
            or not math.isclose(book_cash, equity, rel_tol=0, abs_tol=1e-5)):
        return None
    realized, costs = number(facts.get("realized_pnl")), number(facts.get("total_costs"))
    if any(facts.get(key) is not None and number(facts[key]) is None for key in ("realized_pnl", "total_costs")):
        return None
    if realized is not None and costs is not None and not math.isclose(
            realized - costs, pnl, rel_tol=0, abs_tol=1e-5):
        return None
    # A book with no fills has traded nothing: no last fill, gain or cost.
    if covered == 0 and (filled_at is not None
                         or any(not math.isclose(v, 0, abs_tol=1e-5) for v in (pnl, realized, costs)
                                if v is not None)):
        return None
    # Every supplied cash claim, on any layer, is this flat book's cash and capital.
    if not all(_claims_equal(record, ("cash", "ledger_cash"), book_cash)
               and _claims_equal(record, ("initial_cash",), capital) for record in layers):
        return None
    # Telemetry publishes cash and its fill count together, copied from this book.
    cash, cash_fills = raw.get("ledger_cash"), raw.get("ledger_cash_fill_count")
    if (cash, cash_fills) != (None, None) and (cash is None or type(cash_fills) is not int or cash_fills != covered):
        return None
    return latest[0], capital, equity, pnl, currency


def ledger_pnl_facts(raw, binding_id, *, binding=None):
    """Recover an absent scalar from independently authorized ledger evidence.

    A carried paper account can retain valuations under a predecessor binding.
    Only the owner's explicit lineage authorizes that identity; numeric agreement
    and ledger-book lineage alone do not. Keep the input intact for provenance.
    Existing top-level PnL (including zero) retains its existing interpretation;
    a proven stale paper book only adds the period and definition it lacks.
    This narrow fallback requires an unambiguous latest reconciled valuation,
    with no later unknown/invalid observation or explicit valuation failure.
    Collection time is never the economic end, nor an age limit on that end.
    When the heartbeat is stale, or an unresumed market_input_stale paper
    pause reports degraded telemetry, only a paused
    flat paper binding whose published ledger_book independently reconciles may
    recover the historical scalar; staleness metadata stays intact.
    """
    if raw.get("_valuation_failure"):
        return raw
    if _heartbeat_stale(raw) or (_telemetry_degraded(raw) and _is_market_input_stale_paper_pause(
            binding, raw=raw, binding_id=binding_id, allow_pending=True)):
        if not _is_market_input_stale_paper_pause(binding, raw=raw, binding_id=binding_id, allow_pending=False):
            return raw
        proven = _proven_flat_paper_book(raw, binding_id, binding=binding)
        if proven is None:
            return raw
        obs, capital, _, pnl, currency = proven
        period = {"pnl_definition": _LEDGER_DEFINITION,
                  "pnl_period_start_at": obs["period_start_at"], "pnl_at": obs["as_of"]}
        if raw.get("pnl") is None:
            return {**raw, "pnl": round(pnl, 6) + 0.0, "initial_cash": capital,
                    "pnl_currency": currency, **period}
        missing = {key: value for key, value in period.items() if raw.get(key) is None}
        return {**raw, **missing} if missing else raw
    if raw.get("pnl") is not None:
        return raw
    runtime = raw.get("runtime_id")
    if not runtime or not raw.get("tenant_id") or not raw_binding_matches(raw, binding_id):
        return raw
    allowed = _authorized_lineage(raw, binding_id)
    raw_observations = raw.get("quarter_equity_observations")
    if not isinstance(raw_observations, list) or not raw_observations:
        return raw
    # An undated or malformed record cannot safely be ordered before the chosen sample.
    if any(not isinstance(o, dict) or _time(o.get("as_of")) is None for o in raw_observations):
        return raw
    end = max(_time(o["as_of"]) for o in raw_observations)
    latest = [o for o in raw_observations if _time(o["as_of"]) == end]
    if isinstance(raw.get("last_fill"), dict) and raw["last_fill"].get("at") is not None:
        filled_at = _time(raw["last_fill"].get("at"))
        if filled_at is None or filled_at > end:
            return raw
    currency, conflict = ledger_currency(raw, binding_id)
    if currency is None or conflict:
        return raw
    collected = _time(raw.get("collected_at"))
    last_event = _time(raw.get("last_event_at"))
    if raw.get("collected_at") is not None and collected is None:
        return raw
    if raw.get("last_event_at") is not None and last_event is None:
        return raw
    if collected is not None or last_event is not None:
        source_bound = _valuation_bound(raw)
        if source_bound is None or end > source_bound:
            return raw
    values = []
    for obs in latest:
        capital, equity, pnl = number(obs.get("initial_cash")), number(obs.get("equity")), number(obs.get("pnl"))
        start = _time(obs.get("period_start_at"))
        method = obs.get("valuation_method")
        if (obs.get("status") != "known" or obs.get("reason")
                or obs.get("runtime_id") != runtime
                or obs.get("binding_id") not in allowed
                or obs.get("tenant_id") not in (None, raw["tenant_id"])
                or method != "fill_cash_ledger_mark_to_market" or start is None or start > end
                or capital is None or capital <= 0 or equity is None or pnl is None
                or not math.isclose(equity, capital + pnl, rel_tol=1e-9, abs_tol=1e-6)):
            return raw
        if any(obs.get(k) not in (None, "") and iso(obs.get(k)) != currency for k in ("currency", "pnl_currency")):
            return raw
        if any(raw.get(k) is not None and _time(raw[k]) != t
               for k, t in (("pnl_at", end), ("pnl_period_start_at", start))):
            return raw
        if raw.get("pnl_definition") not in (None, method):
            return raw
        if not _claims_equal(obs, ("portfolio_value",), equity):
            return raw
        if raw.get("positions") == [] and raw.get("position_count") == 0 and not all(
                _claims_equal(record, ("cash", "ledger_cash"), equity)
                for record in (raw, raw.get("account_facts"), raw.get("metrics"), obs)):
            return raw
        if raw.get("initial_cash") is not None and (
                number(raw["initial_cash"]) is None
                or not math.isclose(number(raw["initial_cash"]), capital, rel_tol=1e-9, abs_tol=1e-6)):
            return raw
        fills = served_trade_count(raw)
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
    return {**raw, "pnl": round(values[0][3], 6) + 0.0, "initial_cash": values[0][1],
            "pnl_currency": currency, "pnl_definition": values[0][4],
            "pnl_period_start_at": obs["period_start_at"], "pnl_at": obs["as_of"]}


def pnl_scope(raw, stage, binding_id, *, binding=None, degraded_is_stale=False):
    currency, conflict = ledger_currency(raw, binding_id)
    start, end = raw.get("pnl_period_start_at"), raw.get("pnl_at")
    definition = pnl_definition(raw)
    first, last = _time(start), _time(end)
    if (conflict or source_stale(raw, binding_id=binding_id, binding=binding, degraded_is_stale=degraded_is_stale)
            or not all((stage, currency, definition))
            or first is None or last is None or last < first):
        return None
    return stage, currency, start, end, definition


def capital_return(raw, stage, binding_id, *, binding=None, degraded_is_stale=False):
    """Independent PnL / initial cash for the exact raw ledger sample.

    Never accept a return scalar or capital copied from a Pulse DTO. An
    observation can supply capital only for the same runtime, binding, period,
    currency, definition and valuation instant, reconciled against equity.
    """
    scope = pnl_scope(raw, stage, binding_id, binding=binding, degraded_is_stale=degraded_is_stale)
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
                or obs.get("valuation_method") != scope[4]):
            continue
        obs_currencies = [iso(obs.get(k)) for k in ("currency", "pnl_currency") if obs.get(k) not in (None, "")]
        if not obs_currencies or any(code != scope[1] for code in obs_currencies):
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
        equity = number(sample.get("equity"))
        if (None not in (pnl, capital, observed, equity) and capital > 0
                and math.isclose(observed, pnl, rel_tol=1e-9, abs_tol=1e-6)
                and math.isclose(equity, capital + pnl, rel_tol=1e-9, abs_tol=1e-6)):
            obs = sample  # a later sample at the same instant wins, as in the owner read
    initial = first(obs.get("initial_cash"), raw.get("initial_cash"))
    equity = first(obs.get("equity"), raw.get("portfolio_value"), raw.get("equity"),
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


def carried_stale_book(fact):
    binding = fact.get("binding")
    raw = fact["raw"]
    bid = fact["binding_id"]
    if fact["stage"] != "paper" or not source_stale(raw, binding_id=bid, binding=binding):
        return None
    if not _is_market_input_stale_paper_pause(binding, raw=raw, binding_id=bid, allow_pending=False):
        return None
    proven = _proven_flat_paper_book(raw, bid, binding=binding)
    if proven is None:
        return None
    obs, capital, equity, pnl, currency = proven
    return {
        "stage": "paper",
        "currency": currency,
        "period_start_at": obs["period_start_at"],
        "as_of": obs["as_of"],
        "pnl_definition": _LEDGER_DEFINITION,
        "initial_cash": capital,
        "equity": equity,
        "cash": equity,
        "pnl": round(pnl, 6) + 0.0,
        "fill_count": obs["fill_count"],
    }


def carried_stale_scope(fact):
    book = carried_stale_book(fact)
    if book is None:
        return None
    return book["stage"], book["currency"], book["period_start_at"], book["as_of"], book["pnl_definition"]


_carried_stale_scope = carried_stale_scope


def carried_stale_cohorts(facts):
    """Return {(stage, currency, definition)} cohorts containing a proven carried stale flat paper book."""
    cohorts = set()
    for fact in facts:
        scope = carried_stale_scope(fact)
        if scope is not None:
            cohorts.add((scope[0], scope[1], scope[4]))
    return cohorts


def pnl_groups(facts, *, include_members=False, include_runtime_counts=False):
    """Comparable economic scope; coverage denominator is every operator in the stage.

    facts is independently read registry identity + raw telemetry, never Pulse.
    Cumulative ledger PnL is inception-to-date: start and mark times differ per
    persona without making totals incomparable. Open books must share a Taipei
    mark day; a flat book's total no longer moves and joins the latest open day.
    Other definitions require the exact same interval.
    When include_members is True, ledger cohorts also emit sorted unique
    member_runtime_ids across all scoped cohort members (including eligible
    members with missing PnL); non-ledger groups and default callers stay unchanged.
    When include_runtime_counts is True, also emit covered_runtime_count and
    eligible_runtime_count for each group.
    Historical row PnL stays numeric even when its source is no longer current.
    Stale flat paper books paused on unresumed market_input_stale with a fully
    proven ledger_book form a carried stale cohort marked source_status="stale"
    and stale_runtime_count.
    """
    carried_cohorts = carried_stale_cohorts(facts)
    scoped = []
    for fact in facts:
        carried_scope = carried_stale_scope(fact)
        if carried_scope is not None:
            scoped.append((fact, carried_scope, None, True))
            continue
        binding = fact.get("binding")
        raw = fact["raw"]
        bid = fact["binding_id"]
        scope = pnl_scope(raw, fact["stage"], bid, binding=binding)
        if scope is None:
            continue
        if _is_market_input_stale_paper_pause(binding, raw=raw, binding_id=bid, allow_pending=True):
            if _proven_flat_paper_book(raw, bid, binding=binding) is None:
                continue
        if (scope[0], scope[1], scope[4]) in carried_cohorts:
            if _telemetry_degraded(raw) or _proven_flat_paper_book(raw, bid, binding=binding) is None:
                continue
        day = None
        if scope[4] == _LEDGER_DEFINITION and not _flat_book(raw, bid):
            day = _time(scope[3]).astimezone(_TAIPEI).date().isoformat()
        scoped.append((fact, scope, day, False))
    latest_open_day = {}
    for _, scope, day, _ in scoped:
        if day:
            cohort = (scope[0], scope[1])
            latest_open_day[cohort] = max(day, latest_open_day.get(cohort, day))

    groups = {}
    for fact, scope, day, carried in scoped:
        stage, currency, start, end, definition = scope
        key = scope
        if definition == _LEDGER_DEFINITION:
            key = (stage, currency, definition, day or latest_open_day.get((stage, currency)))
        group = groups.setdefault(key, {"stage": stage, "currency": currency, "start": start, "end": end,
                                        "definition": definition, "value": None, "covered": set(),
                                        "covered_runtimes": 0, "members": set(), "stale_count": 0})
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
            group["covered_runtimes"] += 1
        if carried:
            group["stale_count"] += 1
    return [{"stage": g["stage"], "currency": g["currency"], "period": g["start"], "period_start_at": g["start"],
             "period_end_at": g["end"], "as_of": g["end"], "pnl_definition": g["definition"], "value": g["value"],
             "covered_persona_count": len(g["covered"]),
             "eligible_persona_count": len({f["persona_id"] for f in facts if f["stage"] == g["stage"]}),
             **({"covered_runtime_count": g["covered_runtimes"],
                 "eligible_runtime_count": sum(1 for f in facts if f["stage"] == g["stage"])}
                if include_runtime_counts else {}),
             **({"source_status": "stale", "stale_runtime_count": g["stale_count"]}
                if g["stale_count"] > 0 else {}),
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


def fill_rate_facts(raw, symbol="", *, binding=None, degraded_is_stale=False):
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
    elif (source_stale(raw, binding=binding, degraded_is_stale=degraded_is_stale)
          or status == "stale" or reason in {"stale", "telemetry_stale"}):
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
