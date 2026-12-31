"""Shared read-only trading-scope, ledger performance, and cockpit overview helpers.

Single source of truth consumed by:
- Trading Pulse (`management_read_models/service.py`)
- Persona League / League Rankings / Quarterly Ranking (`personas/service.py`)
- Portfolio Book (`pm12/service.py`)
- Management Cockpit (`management_read_models/service.py`)

Pure request-scoped functions: no background jobs, no persistent writers, and no
cross-request caches.
"""
from __future__ import annotations

from datetime import date, datetime, time as datetime_time, timedelta, timezone
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from services.control_plane.bff.persona_paper_enrollment import is_probe_or_test_persona
from services.control_plane.persona.persona_policy_resolver import non_trading_identity_source
from services.execution.market_snapshot_admission import TAIPEI_TZ
from services.incident.incident import derive_incident_summary_fields

TRADING_STAGES = frozenset({"paper", "canary", "live", "broker_sandbox"})
TW_SESSION_OPEN_LOCAL = (9, 0)
TW_SESSION_CLOSE_LOCAL = (13, 30)

_ISO_CURRENCY_PLACEHOLDERS = frozenset(
    {"NULL", "NONE", "UNKNOWN", "MIXED", "NA", "N/A", "UNAVAILABLE", "UNSET"}
)
_SEVERITY_RANK = {
    "critical": 4,
    "sev1": 4,
    "high": 3,
    "sev2": 3,
    "medium": 2,
    "sev3": 2,
    "low": 1,
    "normal": 0,
}
_OPEN_INCIDENT_STATUSES = frozenset(
    {"open", "active", "triggered", "elevated", "investigating", "in_progress"}
)
_BINDING_ID_IN_TEXT_RE = re.compile(r"\b(rb-[a-zA-Z0-9_-]+)\b")
_RUNTIME_ID_IN_TEXT_RE = re.compile(r"\b(rt-[a-zA-Z0-9_-]+)\b")


def normalize_zero(value: Optional[float]) -> Optional[float]:
    """Serve negative zero as 0.0 (adding 0.0 maps -0.0 to 0.0)."""
    if value is None:
        return None
    return value + 0.0


def finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def parse_rfc3339(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        normalized = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def iso_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_iso_currency(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    if not code or not code.isalpha() or not (3 <= len(code) <= 5):
        return None
    if code in _ISO_CURRENCY_PLACEHOLDERS:
        return None
    return code


def normalize_trading_stage(record: Mapping[str, Any]) -> str:
    for key in ("deployment_stage", "deployment_mode", "deploymentStage"):
        raw = str(record.get(key) or "").strip().lower()
        if raw and raw not in {"none", "unknown"}:
            return {
                "paper_running": "paper",
                "canary_running": "canary",
                "live_running": "live",
            }.get(raw, raw)
    return ""


def binding_id_of(record: Mapping[str, Any]) -> str:
    for key in ("runtime_binding_id", "binding_id", "id"):
        val = str(record.get(key) or "").strip()
        if val:
            return val
    return ""


def runtime_id_of(record: Mapping[str, Any]) -> str:
    for key in ("runtime_id", "id"):
        val = str(record.get(key) or "").strip()
        if val:
            return val
    return ""


def binding_is_retired(binding: Mapping[str, Any]) -> bool:
    status = str(binding.get("status") or binding.get("state") or "").strip().lower()
    return status == "retired" or binding.get("retired_at") not in (None, "")


def binding_is_retired_or_failed(binding: Mapping[str, Any]) -> bool:
    if binding_is_retired(binding):
        return True
    status = str(binding.get("status") or binding.get("state") or "").strip().lower()
    return status in {"failed", "terminated", "decommissioned", "archived", "deleted"}


def persona_is_retired(person: Mapping[str, Any]) -> bool:
    for key in ("owner_lifecycle_state", "lifecycle_state", "state", "status"):
        val = str(person.get(key) or "").strip().lower()
        if val in {"retired", "archived"}:
            return True
    return False


def persona_display_name(person: Optional[Mapping[str, Any]], fallback: str = "") -> str:
    if not isinstance(person, Mapping):
        return fallback
    for key in ("name", "display_name", "displayName", "persona_name", "personaName"):
        val = str(person.get(key) or "").strip()
        if val:
            return val
    return fallback


def resolve_ledger_pnl_currency(
    raw: Optional[Mapping[str, Any]],
    binding_id: Optional[str] = None,
) -> Tuple[Optional[str], str, Optional[str]]:
    """Resolve unambiguous ISO currency for a single runtime ledger summary.

    Returns (pnl_currency, status, reason) where status is one of
    'single_currency', 'mixed', or 'unknown'.
    """
    if not isinstance(raw, Mapping) or not raw:
        return None, "unknown", "source_unavailable"

    explicit_status = str(raw.get("pnl_currency_status") or "").strip().lower()
    metrics_obj = raw.get("metrics") if isinstance(raw.get("metrics"), Mapping) else {}
    account_facts = raw.get("account_facts") if isinstance(raw.get("account_facts"), Mapping) else {}
    explicit_currency = normalize_iso_currency(
        raw.get("pnl_currency")
        or metrics_obj.get("pnl_currency")
        or raw.get("currency")
        or raw.get("ledger_currency")
        or account_facts.get("currency")
    )

    symbol_currencies: Dict[str, str] = {}
    constituent_currencies: Set[str] = set()

    raw_sym_map = raw.get("_currency_by_symbol")
    if isinstance(raw_sym_map, Mapping):
        for sym_key, sym_curr in raw_sym_map.items():
            norm_curr = normalize_iso_currency(sym_curr)
            if norm_curr:
                constituent_currencies.add(norm_curr)
                if isinstance(sym_key, str) and sym_key.strip():
                    symbol_currencies[sym_key.strip()] = norm_curr

    raw_marks_map = raw.get("_marks_by_symbol")
    if isinstance(raw_marks_map, Mapping):
        for sym_key, mark in raw_marks_map.items():
            if not isinstance(mark, Mapping):
                continue
            mark_bid = str(mark.get("binding_id") or "").strip()
            if binding_id and mark_bid and mark_bid != str(binding_id):
                continue
            norm_curr = normalize_iso_currency(mark.get("quote_currency") or mark.get("currency"))
            if norm_curr:
                constituent_currencies.add(norm_curr)
                if isinstance(sym_key, str) and sym_key.strip():
                    symbol_currencies.setdefault(sym_key.strip(), norm_curr)

    missing_active_position_currency = False
    raw_positions = raw.get("positions")
    has_active_positions = False
    if isinstance(raw_positions, list):
        for pos in raw_positions:
            if not isinstance(pos, Mapping):
                continue
            qty = finite_number(pos.get("quantity"))
            is_active = qty is None or abs(qty) > 1e-12
            if is_active:
                has_active_positions = True
            pos_curr = normalize_iso_currency(
                pos.get("currency") or pos.get("pnl_currency") or pos.get("quote_currency")
            )
            if pos_curr is None:
                pos_sym = str(pos.get("instrument_id") or pos.get("symbol") or "").strip()
                pos_curr = symbol_currencies.get(pos_sym) or symbol_currencies.get(
                    str(pos.get("symbol") or "").strip()
                )
            if pos_curr:
                constituent_currencies.add(pos_curr)
            elif is_active:
                missing_active_position_currency = True

    by_underlying = raw.get("positions_by_underlying")
    if isinstance(by_underlying, Mapping):
        for group in by_underlying.values():
            if not isinstance(group, Mapping):
                continue
            for inst in group.get("instruments") or []:
                if isinstance(inst, Mapping):
                    norm_curr = normalize_iso_currency(
                        inst.get("currency") or inst.get("quote_currency")
                    )
                    if norm_curr:
                        constituent_currencies.add(norm_curr)

    for collection_key in ("ledgers", "constituent_ledgers", "member_virtual_books"):
        items = raw.get(collection_key)
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("pnl_currency_status") or "").strip().lower() == "mixed":
                    return None, "mixed", "mixed_currency_without_fx"
                norm_curr = normalize_iso_currency(
                    item.get("pnl_currency") or item.get("currency") or item.get("quote_currency")
                )
                if norm_curr:
                    constituent_currencies.add(norm_curr)

    for ref in raw.get("mark_refs") or []:
        if isinstance(ref, Mapping):
            norm_curr = normalize_iso_currency(ref.get("quote_currency") or ref.get("currency"))
            if norm_curr:
                constituent_currencies.add(norm_curr)

    lineage = record_lineage_binding_ids(raw)
    for observation in raw.get("quarter_equity_observations") or []:
        if not isinstance(observation, Mapping) or observation.get("status") != "known":
            continue
        obs_bid = str(observation.get("binding_id") or "").strip()
        if binding_id and obs_bid and obs_bid != str(binding_id) and obs_bid not in lineage:
            continue
        if raw.get("pnl_at") and observation.get("as_of") and observation.get("as_of") != raw.get("pnl_at"):
            continue
        obs_curr = normalize_iso_currency(
            observation.get("currency") or observation.get("pnl_currency")
        )
        if obs_curr:
            constituent_currencies.add(obs_curr)
        for ref in observation.get("mark_refs") or []:
            if isinstance(ref, Mapping):
                norm_curr = normalize_iso_currency(ref.get("quote_currency") or ref.get("currency"))
                if norm_curr:
                    constituent_currencies.add(norm_curr)

    last_fill = raw.get("last_fill")
    if isinstance(last_fill, Mapping):
        norm_curr = normalize_iso_currency(last_fill.get("currency"))
        if norm_curr:
            constituent_currencies.add(norm_curr)

    all_currencies = set(constituent_currencies)
    if explicit_currency is not None:
        all_currencies.add(explicit_currency)

    if explicit_status == "mixed" or len(all_currencies) > 1:
        return None, "mixed", "mixed_currency_without_fx"

    if missing_active_position_currency and explicit_currency is None:
        reason = "ambiguous_position_currency" if constituent_currencies else "no_currency_fact"
        return None, "unknown", reason

    if len(all_currencies) == 1:
        return next(iter(all_currencies)), "single_currency", None

    ledger_count = finite_number(raw.get("ledger_fill_count"))
    if ledger_count is None:
        ledger_count = finite_number(raw.get("total_trades"))
    has_pnl = finite_number(raw.get("pnl")) is not None or finite_number(metrics_obj.get("pnl")) is not None
    if (ledger_count == 0 or ledger_count is None) and not has_active_positions and not has_pnl:
        return None, "unknown", "empty_ledger"
    return None, "unknown", "no_currency_fact"


def trading_scope_bindings(bindings: Sequence[Any]) -> List[Mapping[str, Any]]:
    """Bindings that can enter the trading scope (not retired or failed, trading stage).

    The same pre-filter admit_trading_scope applies before it resolves a persona,
    so only these bindings' personas ever need to be read.
    """
    return [
        b for b in bindings
        if isinstance(b, Mapping) and not binding_is_retired_or_failed(b)
        and normalize_trading_stage(b) in TRADING_STAGES
    ]


def admit_trading_scope(
    personas: Sequence[Mapping[str, Any]],
    bindings: Sequence[Mapping[str, Any]],
    *,
    tenant_id: Optional[str] = None,
    require_binding_tenant: bool = True,
) -> Dict[str, Any]:
    """Admit trading-persona runtime bindings using the exact `_pulse_operator_scope` rules.

    Admitted iff:
    - persona is in the tenant directory (when tenant_id is supplied)
    - binding is not retired or failed
    - binding stage is paper, canary, live (or broker_sandbox)
    - binding tenant matches caller tenant (no foreign/conflicting claims)
    - persona is not a probe or test persona
    - persona is not a non-trading identity (e.g. Agora servant / consult panel)
    - persona itself is not retired/archived
    """
    clean_tenant = str(tenant_id or "").strip() or None
    personas_by_id: Dict[str, Dict[str, Any]] = {}
    for person in personas:
        if not isinstance(person, Mapping):
            continue
        p_tenant = str(person.get("tenant_id") or "").strip() or None
        if clean_tenant and p_tenant and p_tenant != clean_tenant:
            continue
        if clean_tenant and require_binding_tenant and p_tenant != clean_tenant:
            continue
        pid = str(person.get("persona_id") or person.get("id") or "").strip()
        if pid:
            personas_by_id[pid] = dict(person)

    admitted: List[Dict[str, Any]] = []
    unresolved = 0
    excluded_non_trading = 0
    excluded_probe = 0
    for binding in bindings:
        if not isinstance(binding, Mapping) or binding_is_retired_or_failed(binding):
            continue
        if normalize_trading_stage(binding) not in TRADING_STAGES:
            continue
        metadata = binding.get("metadata") if isinstance(binding.get("metadata"), Mapping) else {}
        claims = {
            str(value).strip()
            for value in (binding.get("tenant_id"), metadata.get("tenant_id"))
            if value not in (None, "")
        }
        if clean_tenant:
            if claims and clean_tenant not in claims:
                continue
            if require_binding_tenant and claims != {clean_tenant}:
                unresolved += 1
                continue
            if claims and claims != {clean_tenant}:
                unresolved += 1
                continue
        pid = str(binding.get("persona_id") or "").strip()
        person = personas_by_id.get(pid)
        if person is None:
            unresolved += 1
            continue
        if non_trading_identity_source(person):
            excluded_non_trading += 1
            continue
        if is_probe_or_test_persona(person):
            excluded_probe += 1
            continue
        if persona_is_retired(person):
            continue
        row = dict(binding)
        if clean_tenant:
            row["tenant_id"] = clean_tenant
        admitted.append(row)

    admitted_persona_ids = {str(b.get("persona_id") or "").strip() for b in admitted if b.get("persona_id")}
    admitted_runtime_ids = {runtime_id_of(b) for b in admitted if runtime_id_of(b)}
    admitted_binding_ids = {binding_id_of(b) for b in admitted if binding_id_of(b)}
    admitted_pool_ids = {
        str(b.get("capital_pool_id") or b.get("pool_id") or "").strip()
        for b in admitted
        if str(b.get("capital_pool_id") or b.get("pool_id") or "").strip()
    }
    return {
        "admitted_bindings": admitted,
        "personas_by_id": personas_by_id,
        "admitted_persona_ids": admitted_persona_ids,
        "admitted_runtime_ids": admitted_runtime_ids,
        "admitted_binding_ids": admitted_binding_ids,
        "admitted_pool_ids": admitted_pool_ids,
        "unresolved_count": unresolved,
        "excluded_non_trading_count": excluded_non_trading,
        "excluded_probe_count": excluded_probe,
    }


def taiwan_session_state(snapshot_at: Optional[Any] = None) -> Dict[str, Any]:
    """Return whether ``snapshot_at`` falls inside the regular Taiwan cash session (09:00-13:30 Asia/Taipei)."""
    if isinstance(snapshot_at, datetime):
        now_utc = snapshot_at.astimezone(timezone.utc) if snapshot_at.tzinfo else snapshot_at.replace(tzinfo=timezone.utc)
    else:
        now_utc = parse_rfc3339(snapshot_at) or datetime.now(timezone.utc)
    taipei_now = now_utc.astimezone(TAIPEI_TZ)
    local_date = taipei_now.date()
    session_open_local = datetime.combine(
        local_date, datetime_time(TW_SESSION_OPEN_LOCAL[0], TW_SESSION_OPEN_LOCAL[1]), tzinfo=TAIPEI_TZ
    )
    session_close_local = datetime.combine(
        local_date, datetime_time(TW_SESSION_CLOSE_LOCAL[0], TW_SESSION_CLOSE_LOCAL[1]), tzinfo=TAIPEI_TZ
    )
    session_open_utc = session_open_local.astimezone(timezone.utc)
    session_close_utc = session_close_local.astimezone(timezone.utc)

    if local_date.weekday() >= 5:
        return {
            "in_session": False,
            "is_trading_day": False,
            "taipei_date": local_date.isoformat(),
            "taipei_time": taipei_now.strftime("%H:%M:%S"),
            "session_open_utc": iso_z(session_open_utc),
            "session_close_utc": iso_z(session_close_utc),
            "reason": "weekend",
        }

    from services.execution.lean_runtime.instrument_candidates import is_trading_day

    is_holiday = not is_trading_day(local_date)

    if is_holiday:
        return {
            "in_session": False,
            "is_trading_day": False,
            "taipei_date": local_date.isoformat(),
            "taipei_time": taipei_now.strftime("%H:%M:%S"),
            "session_open_utc": iso_z(session_open_utc),
            "session_close_utc": iso_z(session_close_utc),
            "reason": "official_holiday",
        }

    if taipei_now < session_open_local:
        reason = "before_open"
        in_session = False
    elif taipei_now >= session_close_local:
        reason = "after_close"
        in_session = False
    else:
        reason = "in_regular_session"
        in_session = True

    return {
        "in_session": in_session,
        "is_trading_day": True,
        "taipei_date": local_date.isoformat(),
        "taipei_time": taipei_now.strftime("%H:%M:%S"),
        "session_open_utc": iso_z(session_open_utc),
        "session_close_utc": iso_z(session_close_utc),
        "reason": reason,
    }


def _telemetry_is_explicitly_stale(raw: Mapping[str, Any]) -> bool:
    stale = raw.get("staleness")
    if isinstance(stale, Mapping):
        if stale.get("is_stale") is True or str(stale.get("status") or "").strip().lower() == "stale":
            return True
        age = finite_number(stale.get("age_seconds"))
        threshold = finite_number(stale.get("threshold_seconds"))
        if age is not None and threshold is not None and age > threshold:
            return True
    if raw.get("stale") is True or raw.get("is_stale") is True:
        return True
    return False


def record_lineage_binding_ids(record: Mapping[str, Any]) -> Set[str]:
    """Verified paper-account lineage binding ids published on a summary/record.

    Same rule as the quarterly ranking's _pm12_record_lineage_binding_ids (personas/service.py, not changed here): a non-list or any
    malformed (non-string / blank) entry invalidates the whole lineage.
    """
    raw = record.get("paper_account_lineage_binding_ids")
    if not isinstance(raw, list):
        return set()
    ids = [item for item in raw if isinstance(item, str) and item.strip()]
    return set(ids) if len(ids) == len(raw) else set()


def _extract_known_ledger_observations(
    raw: Mapping[str, Any],
    *,
    runtime_id: str,
    binding_id: str,
    snapshot_dt: Optional[datetime],
) -> Tuple[List[Tuple[datetime, Dict[str, Any]]], Optional[str]]:
    """Extract reconciled ``fill_cash_ledger_mark_to_market`` observations for this binding.

    Post-close ``marks_unavailable`` / ``missing_market_marks`` diagnostic entries are
    returned separately so the last known valued session sample remains visible.
    One dated before the served sample of the same book is history, not a current
    failure; an undated or same-instant one cannot be ordered and stays.
    """
    samples_by_at: Dict[datetime, Dict[str, Any]] = {}
    failures: List[Tuple[Optional[datetime], str, str]] = []
    lineage = record_lineage_binding_ids(raw)
    for obs in raw.get("quarter_equity_observations") or []:
        if not isinstance(obs, Mapping):
            continue
        obs_rid = str(obs.get("runtime_id") or runtime_id).strip()
        obs_bid = str(obs.get("binding_id") or "").strip()
        if obs_rid and runtime_id and obs_rid != runtime_id:
            continue
        if binding_id and obs_bid and obs_bid != binding_id and obs_bid not in lineage:
            continue
        if obs.get("status") != "known":
            reason = str(obs.get("reason") or "").strip()
            if reason in {"marks_unavailable", "missing_market_marks"}:
                failed_at = parse_rfc3339(obs.get("as_of"))
                # One dated after the snapshot is not part of it.
                if snapshot_dt is None or failed_at is None or failed_at <= snapshot_dt:
                    failures.append((failed_at, obs_bid, reason))
            continue
        if obs.get("valuation_method") != "fill_cash_ledger_mark_to_market":
            continue
        at = parse_rfc3339(obs.get("as_of"))
        if at is None:
            continue
        if snapshot_dt is not None and at > snapshot_dt:
            continue
        pnl = finite_number(obs.get("pnl"))
        equity = finite_number(obs.get("equity") if obs.get("equity") is not None else obs.get("portfolio_value"))
        initial_cash = finite_number(obs.get("initial_cash"))
        if pnl is None or equity is None or initial_cash is None or initial_cash <= 0:
            continue
        if not math.isclose(equity, initial_cash + pnl, rel_tol=1e-9, abs_tol=1e-6):
            continue
        samples_by_at[at] = {**obs, "as_of": iso_z(at), "pnl": pnl, "equity": equity, "initial_cash": initial_cash}
    ordered = sorted(samples_by_at.items(), key=lambda pair: pair[0])
    valued_at, valued = ordered[-1] if ordered else (None, {})
    valued_bid = str(valued.get("binding_id") or "").strip()

    def _superseded(failed_at: Optional[datetime], failed_bid: str) -> bool:
        same_book = bool(failed_bid and valued_bid) and (
            failed_bid == valued_bid or {failed_bid, valued_bid} <= lineage)
        return same_book and failed_at is not None and valued_at is not None and failed_at < valued_at

    post_close_failure: Optional[str] = None
    for failed_at, failed_bid, reason in failures:
        if not _superseded(failed_at, failed_bid):
            post_close_failure = reason
    return ordered, post_close_failure


def _ledger_book_mismatch(raw: Mapping[str, Any], binding: Mapping[str, Any]) -> Optional[str]:
    """Reject explicit contradictions in a published book before using its net or valuation."""
    book = raw.get("ledger_book")
    if raw.get("positions_source") != "ledger_book" or not isinstance(book, Mapping):
        return None
    bid = binding_id_of(binding)
    book_bid = str(book.get("binding_id") or "").strip()
    if bid and book_bid and book_bid != bid and book_bid not in record_lineage_binding_ids(raw):
        return "binding_mismatch"
    account = book.get("paper_account")
    if isinstance(account, Mapping):
        for key in ("tenant_id", "runtime_id", "capital_pool_id"):
            if account.get(key) and any(row.get(key) and row[key] != account[key] for row in (binding, raw)):
                return "ledger_book_account_mismatch"
    facts = book.get("account_facts")
    if isinstance(facts, Mapping) and ("revision" in book or "ledger_revision" in facts):
        revision = book.get("revision")
        published = facts.get("ledger_revision")
        if type(revision) is not int or type(published) is not int or revision != published:
            return "ledger_book_revision_mismatch"
    return None


def _ledger_valuation_fill_reason(
    raw: Mapping[str, Any], latest_obs: Optional[Mapping[str, Any]],
) -> Optional[str]:
    """Use the published fill count, independent of when the book was last refreshed."""
    book = raw.get("ledger_book")
    if raw.get("positions_source") != "ledger_book" or not isinstance(book, Mapping):
        return None
    facts = book.get("account_facts")
    if not isinstance(facts, Mapping):
        return None
    if latest_obs is None and raw.get("pnl") is None:
        return None
    book_fills = facts.get("fill_count", book.get("fill_count"))
    if "fill_count" not in facts and "fill_count" not in book and "revision" not in book:
        # Compact, unversioned summaries expose only a summary-level count.
        book_fills = raw.get("ledger_fill_count")
    sample_fills = latest_obs.get("fill_count") if latest_obs else None
    if any(type(count) is not int or count < 0 for count in (book_fills, sample_fills)):
        return "ledger_valuation_fill_count_unavailable"
    if book_fills != sample_fills:
        return "ledger_valuation_fill_count_mismatch"
    return None


def _extract_fill_ledger_realized_pnl(raw: Mapping[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    """Trust telemetry's source decision even when an older book is still stored."""
    if raw.get("positions_source") != "ledger_book":
        return None, "ledger_book_unavailable"

    book = raw.get("ledger_book")
    facts = book.get("account_facts") if isinstance(book, Mapping) else None
    gross = finite_number(facts.get("realized_pnl")) if isinstance(facts, Mapping) else None
    costs = finite_number(facts.get("total_costs")) if isinstance(facts, Mapping) else None
    if gross is None or costs is None or not math.isfinite(gross - costs):
        return None, "ledger_book_realized_pnl_unavailable"
    return round(gross - costs, 6), None


def _extract_ledger_cash(
    raw: Mapping[str, Any],
    latest_obs: Optional[Mapping[str, Any]],
    portfolio_value: Optional[float],
    initial_cash: Optional[float],
) -> Tuple[Optional[float], Optional[str]]:
    """Read binding-owned ledger cash without inventing 0."""
    if isinstance(latest_obs, Mapping):
        obs_cash = finite_number(latest_obs.get("cash"))
        if obs_cash is not None:
            return round(obs_cash, 6), None

    ledger_cash = finite_number(raw.get("ledger_cash"))
    if ledger_cash is not None:
        cash_fills = raw.get("ledger_cash_fill_count")
        ledger_fills = raw.get("ledger_fill_count")
        if (
            isinstance(cash_fills, int)
            and not isinstance(cash_fills, bool)
            and isinstance(ledger_fills, int)
            and not isinstance(ledger_fills, bool)
            and cash_fills < ledger_fills
        ):
            return None, "stale_ledger_cash"
        return round(ledger_cash, 6), None

    account_facts = raw.get("account_facts") if isinstance(raw.get("account_facts"), Mapping) else {}
    metrics_obj = raw.get("metrics") if isinstance(raw.get("metrics"), Mapping) else {}
    for candidate in (raw.get("cash"), account_facts.get("cash"), metrics_obj.get("cash")):
        val = finite_number(candidate)
        if val is not None:
            return round(val, 6), None

    # Flat never-filled book with reconciled initial_cash == portfolio_value
    positions = raw.get("positions")
    pos_count = raw.get("position_count")
    fill_count = finite_number(raw.get("ledger_fill_count"))
    if fill_count is None and isinstance(latest_obs, Mapping):
        fill_count = finite_number(latest_obs.get("fill_count"))
    if (
        portfolio_value is not None
        and initial_cash is not None
        and isinstance(positions, list)
        and len(positions) == 0
        and pos_count == 0
        and (fill_count == 0 or math.isclose(portfolio_value, initial_cash, abs_tol=1e-6))
    ):
        return round(portfolio_value, 6), None

    return None, "missing_ledger_cash"


def raw_last_fill_at(raw: Mapping[str, Any]) -> Optional[str]:
    """Time of the ledger's last fill, kept apart from as_of (the valuation time)."""
    last_fill = raw.get("last_fill") if isinstance(raw.get("last_fill"), Mapping) else {}
    return last_fill.get("at") or last_fill.get("occurred_at") or last_fill.get("filled_at") or last_fill.get("created_at")


def _expected_session_gap(session: Mapping[str, Any]) -> Optional[str]:
    """Reason code when no valuation can exist yet: a closed day or a trading day before the open."""
    if not session.get("is_trading_day"):
        return "not_a_trading_day"
    if session.get("reason") == "before_open":
        return "session_not_open"
    return None


_FLAT_BOOK_MAX_EVENT_AGE = timedelta(minutes=30)


def _flat_book_has_no_session_activity(
    raw: Mapping[str, Any],
    latest_obs: Mapping[str, Any],
    *,
    session_open_dt: datetime,
    snapshot_dt: datetime,
    explicit_stale: bool,
) -> bool:
    """True only when a confirmed-current, empty ledger book proves nothing changed since the last valuation.

    An all-cash book is valued only when it trades, so its latest sample stays at the last fill.
    Every condition must hold; any doubt keeps today's PnL unknown rather than guessed as 0.
    """
    if explicit_stale or raw.get("positions_source") != "ledger_book":
        return False
    book = raw.get("ledger_book")
    if not isinstance(book, Mapping) or book.get("refusal") is not None:
        return False
    facts = book.get("account_facts")
    if not isinstance(facts, Mapping) or facts.get("unavailable_reason") is not None:
        return False
    book_positions = facts.get("positions", book.get("positions"))
    if not isinstance(book_positions, list) or book_positions:
        return False
    raw_positions = raw.get("positions")
    if raw_positions is not None and (not isinstance(raw_positions, list) or raw_positions):
        return False
    event_dt = parse_rfc3339(book.get("event_time"))
    if event_dt is None or not (event_dt >= session_open_dt or snapshot_dt - event_dt <= _FLAT_BOOK_MAX_EVENT_AGE):
        return False
    # The caller already matched the counts. A summary counter alone cannot prove inactivity.
    if "fill_count" not in facts and "fill_count" not in book:
        return False
    book_cash = finite_number(facts.get("cash"))
    sample_equity = finite_number(latest_obs.get("equity"))
    return book_cash is not None and sample_equity is not None and abs(book_cash - sample_equity) <= 1e-5


def extract_binding_ledger_performance(
    binding: Mapping[str, Any],
    raw: Optional[Mapping[str, Any]],
    *,
    snapshot_at: str,
    persona: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Single binding-owned ledger valuation projection shared by Pulse, League, Quarterly, and Portfolio Book."""
    runtime_id = runtime_id_of(binding)
    bid = binding_id_of(binding)
    persona_id = str(binding.get("persona_id") or "").strip()
    stage = normalize_trading_stage(binding)
    snapshot_dt = parse_rfc3339(snapshot_at) or datetime.now(timezone.utc)
    reasons: Dict[str, str] = {}

    base: Dict[str, Any] = {
        "persona_id": persona_id,
        "persona_name": persona_display_name(persona, fallback=persona_id),
        "runtime_id": runtime_id,
        "runtime_binding_id": bid,
        "capital_pool_id": str(binding.get("capital_pool_id") or binding.get("pool_id") or "").strip() or None,
        "deployment_stage": stage,
        "status": str(binding.get("status") or binding.get("state") or "unknown").strip().lower(),
        "valuation_method": None,
        "has_valued_sample": False,
        "pnl": None,
        "initial_cash": None,
        "portfolio_value": None,
        "nav": None,
        "cash": None,
        "gross_exposure": None,
        "return": None,
        "return_on_capital": None,
        "pnl_return": None,
        "realized_pnl": None,
        "unrealized_pnl": None,
        "pnl_today": None,
        "fill_count": None,
        "currency": None,
        "pnl_currency": None,
        "currency_status": "unknown",
        "currency_reason": "source_unavailable",
        "as_of": None,
        "last_fill_at": None,
        "period_start_at": None,
        "valuation_status": "unavailable",
        "valuation_failure_reason": None,
        "unavailable_reasons": reasons,
        "known_observations": [],
    }

    if not isinstance(raw, Mapping) or not raw:
        for field in ("pnl", "nav", "cash", "gross_exposure", "return", "realized_pnl", "unrealized_pnl", "pnl_today", "currency"):
            reasons[field] = "telemetry_unavailable"
        return base

    # Check binding ownership on the telemetry summary
    raw_bid = str(raw.get("runtime_binding_id") or raw.get("binding_id") or "").strip()
    pnl_binding = str(raw.get("pnl_binding_id") or "").strip()
    mismatch = _ledger_book_mismatch(raw, binding)
    if bid and any(value and value != bid for value in (raw_bid, pnl_binding)):
        mismatch = "binding_mismatch"
    if mismatch:
        for field in ("pnl", "nav", "cash", "gross_exposure", "return", "realized_pnl", "unrealized_pnl", "pnl_today"):
            reasons[field] = mismatch
        base["valuation_status"] = "binding_mismatch" if mismatch == "binding_mismatch" else "unavailable"
        base["valuation_failure_reason"] = mismatch
        return base

    explicit_stale = _telemetry_is_explicitly_stale(raw)
    valuation_failure = raw.get("_valuation_failure") if isinstance(raw.get("_valuation_failure"), Mapping) else None
    valuation_failure_code = (
        str(valuation_failure.get("code") or valuation_failure.get("status") or "").strip() or None
        if valuation_failure
        else None
    )

    known_obs, obs_post_close_failure = _extract_known_ledger_observations(
        raw, runtime_id=runtime_id, binding_id=bid, snapshot_dt=snapshot_dt
    )
    if not valuation_failure_code and obs_post_close_failure:
        valuation_failure_code = obs_post_close_failure

    latest_at: Optional[datetime] = None
    latest_obs: Optional[Dict[str, Any]] = None
    if known_obs:
        latest_at, latest_obs = known_obs[-1]

    currency, currency_status, currency_reason = resolve_ledger_pnl_currency(raw, binding_id=bid or None)
    if currency is None and latest_obs is not None:
        obs_curr = normalize_iso_currency(latest_obs.get("currency") or latest_obs.get("pnl_currency"))
        if obs_curr and currency_status != "mixed":
            currency, currency_status, currency_reason = obs_curr, "single_currency", None

    # A summary's pnl can echo the same rejected sample. Only a reconciled
    # valuation covering this book can supply its total and derived returns.
    rejected = _ledger_valuation_fill_reason(raw, latest_obs)
    if not rejected and raw.get("positions_source") == "ledger_book" and currency_status == "mixed":
        rejected = currency_reason
    if rejected:
        reasons["pnl"] = rejected
        valuation_failure_code = rejected
        latest_obs = None

    # Prefer reconciled quarter_equity_observations; fall back to top-level binding-owned ledger fields
    pnl = finite_number(latest_obs.get("pnl")) if latest_obs else None
    initial_cash = finite_number(latest_obs.get("initial_cash")) if latest_obs else None
    portfolio_value = finite_number(latest_obs.get("equity")) if latest_obs else None
    as_of = latest_obs.get("as_of") if latest_obs else None
    period_start_at = latest_obs.get("period_start_at") if latest_obs else None
    valuation_method = latest_obs.get("valuation_method") if latest_obs else None

    if pnl is None and not rejected:
        raw_pnl_at = parse_rfc3339(raw.get("pnl_at") or raw.get("pnl_as_of"))
        if raw_pnl_at is None or raw_pnl_at <= snapshot_dt:
            pnl = finite_number(raw.get("pnl"))
            if pnl is not None:
                initial_cash = finite_number(raw.get("initial_cash"))
                portfolio_value = finite_number(raw.get("portfolio_value") or raw.get("equity"))
                if portfolio_value is None and initial_cash is not None and initial_cash > 0:
                    portfolio_value = round(initial_cash + pnl, 6)
                as_of = iso_z(raw_pnl_at) if raw_pnl_at else (raw.get("pnl_at") or raw.get("collected_at"))
                period_start_at = raw.get("pnl_period_start_at")
                valuation_method = raw.get("pnl_definition") or (
                    "fill_cash_ledger_mark_to_market"
                    if initial_cash is not None and initial_cash > 0
                    else None
                )
    if initial_cash is not None and initial_cash <= 0:
        initial_cash = None

    fill_count_num = finite_number(raw.get("ledger_fill_count"))
    if fill_count_num is None and latest_obs is not None:
        fill_count_num = finite_number(latest_obs.get("fill_count"))
    if fill_count_num is None:
        fill_count_num = finite_number(raw.get("executed_trade_count"))
    if fill_count_num is None:
        fill_count_num = finite_number(raw.get("total_trades"))
    fill_count = int(fill_count_num) if fill_count_num is not None and fill_count_num.is_integer() and fill_count_num >= 0 else None

    cash, cash_reason = _extract_ledger_cash(raw, latest_obs, portfolio_value, initial_cash)
    gross_exposure: Optional[float] = None
    if portfolio_value is not None and cash is not None:
        gross_exposure = normalize_zero(round(round(portfolio_value, 6) - cash, 6))
    else:
        reasons["gross_exposure"] = cash_reason if cash is None else "missing_portfolio_value"

    if portfolio_value is None:
        reasons["nav"] = "missing_portfolio_value"
    if cash is None and cash_reason:
        reasons["cash"] = cash_reason
    if currency is None and currency_reason:
        reasons["currency"] = currency_reason

    return_on_capital: Optional[float] = None
    if pnl is not None and initial_cash is not None and initial_cash > 0:
        return_on_capital = pnl / initial_cash
    else:
        reasons["return"] = "missing_initial_cash" if pnl is not None else "missing_pnl"

    realized_pnl, realized_reason = _extract_fill_ledger_realized_pnl(raw)
    if realized_reason:
        reasons["realized_pnl"] = realized_reason
    unrealized_pnl: Optional[float] = None
    if pnl is not None and realized_pnl is not None:
        unrealized_pnl = normalize_zero(round(pnl - realized_pnl, 6))
    else:
        reasons["unrealized_pnl"] = rejected or realized_reason or "missing_pnl"

    # Today's PnL: latest valued sample minus the last valued sample before the current Taipei session.
    pnl_today: Optional[float] = None
    session = taiwan_session_state(snapshot_dt)
    session_open_dt = parse_rfc3339(session["session_open_utc"])
    expected_gap = _expected_session_gap(session)
    if rejected:
        reasons["pnl_today"] = expected_gap or (
            "no_current_session_valuation" if latest_at and session_open_dt and latest_at < session_open_dt else rejected
        )
    elif known_obs and latest_at is not None and latest_obs is not None and session_open_dt is not None:
        if expected_gap:
            reasons["pnl_today"] = expected_gap
        elif latest_at < session_open_dt:
            if _flat_book_has_no_session_activity(
                raw, latest_obs, session_open_dt=session_open_dt, snapshot_dt=snapshot_dt, explicit_stale=explicit_stale,
            ):
                pnl_today = 0.0
            else:
                reasons["pnl_today"] = "no_current_session_valuation"
        else:
            prior_samples = [(at, obs) for at, obs in known_obs if at < session_open_dt]
            if prior_samples:
                prior_pnl = float(prior_samples[-1][1]["pnl"])
                pnl_today = normalize_zero(round(float(latest_obs["pnl"]) - prior_pnl, 6))
            else:
                inception_dt = parse_rfc3339(latest_obs.get("period_start_at"))
                if inception_dt is not None and inception_dt >= session_open_dt:
                    pnl_today = normalize_zero(round(float(latest_obs["pnl"]), 6))
                else:
                    reasons["pnl_today"] = "missing_prior_session_valuation"
    else:
        explicit_daily = finite_number(raw.get("pnl_today") if raw.get("pnl_today") is not None else raw.get("daily_pnl"))
        if explicit_daily is not None:
            pnl_today = normalize_zero(round(explicit_daily, 6))
        elif expected_gap:
            reasons["pnl_today"] = expected_gap
        else:
            reasons["pnl_today"] = "missing_session_valuation_series"

    has_valued_sample = (
        pnl is not None
        and initial_cash is not None
        and initial_cash > 0
        and portfolio_value is not None
        and as_of is not None
    )
    if explicit_stale:
        valuation_status = "stale"
    elif has_valued_sample and valuation_failure_code:
        valuation_status = "last_valued_sample"
    elif has_valued_sample:
        valuation_status = "current"
    else:
        valuation_status = "unavailable"
        if pnl is None:
            reasons.setdefault("pnl", valuation_failure_code or "no_valued_ledger_sample")

    base.update(
        {
            "valuation_method": valuation_method,
            "has_valued_sample": has_valued_sample,
            "pnl": normalize_zero(round(pnl, 6)) if pnl is not None else None,
            "initial_cash": round(initial_cash, 6) if initial_cash is not None else None,
            "portfolio_value": normalize_zero(round(portfolio_value, 6)) if portfolio_value is not None else None,
            "nav": normalize_zero(round(portfolio_value, 6)) if portfolio_value is not None else None,
            "cash": normalize_zero(cash),
            "gross_exposure": gross_exposure,
            "return": round(return_on_capital, 8) if return_on_capital is not None else None,
            "return_on_capital": round(return_on_capital, 8) if return_on_capital is not None else None,
            "pnl_return": round(return_on_capital, 8) if return_on_capital is not None else None,
            "realized_pnl": normalize_zero(realized_pnl),
            "unrealized_pnl": unrealized_pnl,
            "pnl_today": pnl_today,
            "fill_count": fill_count,
            "currency": currency,
            "pnl_currency": currency,
            "currency_status": currency_status,
            "currency_reason": currency_reason,
            "as_of": as_of,
            "last_fill_at": raw_last_fill_at(raw),
            "period_start_at": period_start_at,
            "valuation_status": valuation_status,
            "valuation_failure_reason": valuation_failure_code,
            "unavailable_reasons": reasons,
            "known_observations": [obs for _, obs in known_obs],
        }
    )
    return base


def compute_trading_portfolio_totals(
    perf_rows: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Aggregate trading-scope ledger totals; uncomputable values stay null with reason codes."""
    reasons: Dict[str, str] = {}
    if not perf_rows:
        for field in ("totalNav", "totalCash", "grossExposure", "leverage", "unrealizedPnl", "pnlToday", "total_pnl", "currency"):
            reasons[field] = "no_admitted_trading_runtimes"
        return {
            "totalNav": None,
            "totalCash": None,
            "grossExposure": None,
            "leverage": None,
            "unrealizedPnl": None,
            "pnlToday": None,
            "total_pnl": None,
            "currency": None,
            "currency_status": "unknown",
            "currency_reason": "no_admitted_trading_runtimes",
            "as_of": None,
            "last_fill_at": None,
            "unavailable_reasons": reasons,
            "persona_breakdown": [],
        }

    currencies: Set[str] = set()
    has_mixed = False
    has_missing_currency = False
    for row in perf_rows:
        if row.get("currency_status") == "mixed":
            has_mixed = True
        curr = normalize_iso_currency(row.get("currency") or row.get("pnl_currency"))
        if curr:
            currencies.add(curr)
        else:
            has_missing_currency = True

    if has_mixed or len(currencies) > 1:
        currency, currency_status, currency_reason = None, "mixed", "mixed_currency_without_fx"
    elif has_missing_currency or not currencies:
        currency, currency_status, currency_reason = None, "unknown", "missing_currency"
    else:
        currency, currency_status, currency_reason = next(iter(currencies)), "single_currency", None

    def _sum_field(field_name: str, out_key: str) -> Optional[float]:
        if currency is None:
            reasons[out_key] = currency_reason or "currency_unverified"
            return None
        values: List[float] = []
        missing_reasons: List[str] = []
        for row in perf_rows:
            val = finite_number(row.get(field_name))
            if val is None:
                row_reasons = row.get("unavailable_reasons") if isinstance(row.get("unavailable_reasons"), Mapping) else {}
                missing_reasons.append(str(row_reasons.get(field_name) or row_reasons.get(out_key) or f"missing_{field_name}"))
            else:
                values.append(val)
        if missing_reasons:
            reasons[out_key] = missing_reasons[0]
            return None
        return normalize_zero(round(sum(values), 6))

    total_nav = _sum_field("portfolio_value", "totalNav")
    total_cash = _sum_field("cash", "totalCash")
    gross_exposure = _sum_field("gross_exposure", "grossExposure")
    unrealized_pnl = _sum_field("unrealized_pnl", "unrealizedPnl")
    pnl_today = _sum_field("pnl_today", "pnlToday")
    total_pnl = _sum_field("pnl", "total_pnl")

    leverage: Optional[float] = None
    if gross_exposure is not None and total_nav is not None and total_nav > 0:
        leverage = normalize_zero(round(gross_exposure / total_nav, 6))
    else:
        reasons["leverage"] = (
            reasons.get("grossExposure")
            or reasons.get("totalNav")
            or "nonpositive_total_nav"
        )

    if currency is None and currency_reason:
        reasons["currency"] = currency_reason

    as_of_candidates = [str(row.get("as_of") or "").strip() for row in perf_rows if row.get("as_of")]
    as_of = max(as_of_candidates) if as_of_candidates else None
    fill_candidates = [str(row.get("last_fill_at")).strip() for row in perf_rows if row.get("last_fill_at")]
    last_fill_at = max(fill_candidates) if fill_candidates else None

    breakdown: List[Dict[str, Any]] = []
    for row in perf_rows:
        breakdown.append(
            {
                "persona_id": row.get("persona_id"),
                "persona_name": row.get("persona_name"),
                "runtime_id": row.get("runtime_id"),
                "runtime_binding_id": row.get("runtime_binding_id"),
                "capital_pool_id": row.get("capital_pool_id"),
                "deployment_stage": row.get("deployment_stage"),
                "status": row.get("status"),
                "nav": row.get("portfolio_value"),
                "portfolio_value": row.get("portfolio_value"),
                "cash": row.get("cash"),
                "initial_cash": row.get("initial_cash"),
                "gross_exposure": row.get("gross_exposure"),
                "pnl": row.get("pnl"),
                "return": row.get("return"),
                "return_on_capital": row.get("return_on_capital"),
                "realized_pnl": row.get("realized_pnl"),
                "unrealized_pnl": row.get("unrealized_pnl"),
                "pnl_today": row.get("pnl_today"),
                "fill_count": row.get("fill_count"),
                "currency": row.get("currency"),
                "as_of": row.get("as_of"),
                "valuation_status": row.get("valuation_status"),
                "valuation_failure_reason": row.get("valuation_failure_reason"),
                "unavailable_reasons": dict(row.get("unavailable_reasons") or {}),
            }
        )

    return {
        "totalNav": total_nav,
        "totalCash": total_cash,
        "grossExposure": gross_exposure,
        "leverage": leverage,
        "unrealizedPnl": unrealized_pnl,
        "pnlToday": pnl_today,
        "total_pnl": total_pnl,
        "currency": currency,
        "currency_status": currency_status,
        "currency_reason": currency_reason,
        "as_of": as_of,
        "last_fill_at": last_fill_at,
        "unavailable_reasons": reasons,
        "persona_breakdown": breakdown,
    }


def extract_incident_ids_and_component(incident: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Return (persona_id, binding_id, runtime_id, component) from structured fields or text."""
    metadata = incident.get("metadata") if isinstance(incident.get("metadata"), Mapping) else {}
    persona_id = str(incident.get("persona_id") or metadata.get("persona_id") or "").strip() or None
    binding_id = str(
        incident.get("binding_id")
        or incident.get("runtime_binding_id")
        or incident.get("affected_binding_id")
        or metadata.get("binding_id")
        or metadata.get("runtime_binding_id")
        or ""
    ).strip() or None
    runtime_id = str(
        incident.get("runtime_id")
        or metadata.get("runtime_id")
        or ""
    ).strip() or None
    component = str(
        incident.get("component")
        or incident.get("target_name")
        or incident.get("service_name")
        or metadata.get("target_name")
        or metadata.get("component")
        or metadata.get("service_name")
        or ""
    ).strip() or None

    text_blob = " ".join(
        str(incident.get(k) or "")
        for k in ("title", "summary", "description", "dedup_key", "source_key", "incident_id", "id")
    )
    if not binding_id:
        m = _BINDING_ID_IN_TEXT_RE.search(text_blob)
        if m:
            binding_id = m.group(1)
    if not runtime_id:
        m = _RUNTIME_ID_IN_TEXT_RE.search(text_blob)
        if m:
            runtime_id = m.group(1)
    return persona_id, binding_id, runtime_id, component


def _incident_is_drift(incident: Mapping[str, Any]) -> bool:
    tokens = " ".join(
        str(incident.get(k) or "").lower()
        for k in ("kind", "category", "incident_type", "metric", "title", "summary", "dedup_key")
    )
    return "drift" in tokens


def _incident_is_infrastructure(incident: Mapping[str, Any], component: Optional[str]) -> bool:
    inc_id = str(incident.get("incident_id") or incident.get("id") or "").lower()
    if inc_id.startswith("infra-bff-") or inc_id.startswith("infra-"):
        return True
    kind = str(incident.get("kind") or incident.get("category") or incident.get("incident_type") or "").lower()
    if kind in {"infrastructure", "infra", "downstream_health", "service_health"}:
        return True
    return bool(component and not incident.get("runtime_id") and not incident.get("binding_id"))


def _probe_is_healthy(probe: Any) -> Optional[bool]:
    if probe is None:
        return None
    if isinstance(probe, Mapping):
        ok = probe.get("ok")
        status = str(probe.get("status") or "").strip().lower()
        failures = int(probe.get("consecutive_failures") or 0)
        if ok is True and failures == 0:
            return True
        if status in {"ok", "healthy", "ready"} and failures == 0:
            return True
        if ok is False or status in {"degraded", "unhealthy", "failed", "down"}:
            return False
        return None
    ok_attr = getattr(probe, "ok", None)
    failures_attr = int(getattr(probe, "consecutive_failures", 0) or 0)
    if ok_attr is True and failures_attr == 0:
        return True
    if ok_attr is False:
        return False
    return None


def _resolve_component_from_probes(
    incident: Mapping[str, Any],
    component: Optional[str],
    health_probes: Mapping[str, Any],
) -> Tuple[Optional[str], Optional[bool]]:
    if component and component in health_probes:
        return component, _probe_is_healthy(health_probes[component])
    text_blob = " ".join(
        str(incident.get(k) or "").lower()
        for k in ("title", "summary", "description", "component", "target_name", "service_name")
    )
    for probe_name, probe in health_probes.items():
        if probe_name and probe_name.lower() in text_blob:
            return probe_name, _probe_is_healthy(probe)
    return component, None


def _plain_incident_description(
    incident: Mapping[str, Any],
    *,
    persona_name: Optional[str],
    is_drift: bool,
    is_infra: bool,
    component: Optional[str],
    binding_id: Optional[str],
    runtime_id: Optional[str],
    stale_reason: Optional[str],
) -> str:
    derived = derive_incident_summary_fields(dict(incident), include_timeline=False)
    observed = derived.get("observed") or incident.get("observed")
    metric = derived.get("metric") or incident.get("metric")
    subject = persona_name or runtime_id or binding_id or "Trading runtime"

    if is_drift:
        obs_text = str(observed or "degraded").strip()
        if stale_reason == "binding_not_current_trading_binding":
            return (
                f"{subject} had a runtime state drift ({obs_text}) on superseded binding "
                f"{binding_id or 'unknown'} (no longer the active trading binding)."
            )
        if str(metric or "").lower() in {"", "runtime_state"}:
            return f"{subject}'s trading runtime state drifted to {obs_text}."
        return f"{subject}'s {metric} drifted to {obs_text}."

    if is_infra:
        target = component or "downstream component"
        if stale_reason == "component_currently_healthy":
            return f"Infrastructure component {target} reported an earlier health failure, but currently reads healthy."
        return f"Infrastructure component {target} reported a health failure."

    raw_summary = str(
        incident.get("summary")
        or incident.get("title")
        or derived.get("summary")
        or "Open incident requires operator review"
    ).strip()
    if persona_name and persona_name not in raw_summary:
        return f"{persona_name}: {raw_summary}"
    return raw_summary


def build_cockpit_attention(
    incidents: Sequence[Mapping[str, Any]],
    *,
    all_bindings: Sequence[Mapping[str, Any]],
    admitted_bindings: Sequence[Mapping[str, Any]],
    personas_by_id: Mapping[str, Mapping[str, Any]],
    health_probes: Optional[Mapping[str, Any]] = None,
    runtime_health_group: Optional[Mapping[str, Any]] = None,
    kill_switch_state: Optional[Mapping[str, Any]] = None,
    snapshot_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build one deduplicated, read-only operator attention list."""
    probes = dict(health_probes or {})
    binding_by_id: Dict[str, Mapping[str, Any]] = {}
    binding_by_runtime_id: Dict[str, Mapping[str, Any]] = {}
    for b in all_bindings:
        if not isinstance(b, Mapping):
            continue
        for key in ("runtime_binding_id", "binding_id", "id"):
            val = str(b.get(key) or "").strip()
            if val:
                binding_by_id[val] = b
        rid = runtime_id_of(b)
        if rid:
            # Prefer non-retired bindings when indexing by runtime_id
            existing = binding_by_runtime_id.get(rid)
            if existing is None or (binding_is_retired_or_failed(existing) and not binding_is_retired_or_failed(b)):
                binding_by_runtime_id[rid] = b

    current_trading_binding_ids: Set[str] = set()
    current_binding_ids_by_persona: Dict[str, Set[str]] = {}
    for b in admitted_bindings:
        if not isinstance(b, Mapping):
            continue
        pid = str(b.get("persona_id") or "").strip()
        for key in ("runtime_binding_id", "binding_id", "id"):
            val = str(b.get(key) or "").strip()
            if val:
                current_trading_binding_ids.add(val)
                if pid:
                    current_binding_ids_by_persona.setdefault(pid, set()).add(val)

    seen_incident_ids: Set[str] = set()
    items: List[Dict[str, Any]] = []

    for inc in incidents:
        if not isinstance(inc, Mapping):
            continue
        status = str(inc.get("status") or "").strip().lower()
        if status and status not in _OPEN_INCIDENT_STATUSES:
            continue
        inc_id = str(inc.get("incident_id") or inc.get("id") or "").strip()
        if not inc_id or inc_id in seen_incident_ids:
            continue
        seen_incident_ids.add(inc_id)

        persona_id, binding_id, runtime_id, component = extract_incident_ids_and_component(inc)
        matched_binding = binding_by_id.get(binding_id) if binding_id else None
        if matched_binding is None and runtime_id:
            matched_binding = binding_by_runtime_id.get(runtime_id)
        if matched_binding is not None:
            if not persona_id:
                persona_id = str(matched_binding.get("persona_id") or "").strip() or None
            if not runtime_id:
                runtime_id = runtime_id_of(matched_binding) or None
            if not binding_id:
                binding_id = binding_id_of(matched_binding) or None

        person = personas_by_id.get(persona_id) if persona_id else None
        persona_name = persona_display_name(person) if person else (str(inc.get("persona_name") or "").strip() or None)

        is_drift = _incident_is_drift(inc)
        is_infra = _incident_is_infrastructure(inc, component)
        matched_component, component_healthy = (
            _resolve_component_from_probes(inc, component, probes) if is_infra else (component, None)
        )

        attention_state = "active"
        stale_reason: Optional[str] = None
        stale_detail: Optional[str] = None

        if is_drift and binding_id:
            if binding_id not in current_trading_binding_ids:
                attention_state = "stale"
                stale_reason = "binding_not_current_trading_binding"
                stale_detail = f"Binding {binding_id} is not a current trading binding."
            elif persona_id and persona_id in current_binding_ids_by_persona and binding_id not in current_binding_ids_by_persona[persona_id]:
                attention_state = "stale"
                stale_reason = "binding_not_current_trading_binding"
                stale_detail = f"Binding {binding_id} is not {persona_name or persona_id}'s current trading binding."
        elif is_infra and component_healthy is True:
            attention_state = "stale"
            stale_reason = "component_currently_healthy"
            stale_detail = f"Component {matched_component} currently reads healthy."

        # Preserve the incident record's own severity without inflating medium -> high.
        raw_severity = str(inc.get("severity") or "medium").strip().lower()
        opened_at = inc.get("opened_at") or inc.get("created_at") or inc.get("first_seen_at") or snapshot_at
        updated_at = inc.get("updated_at") or inc.get("last_seen_at")
        plain_summary = _plain_incident_description(
            inc,
            persona_name=persona_name,
            is_drift=is_drift,
            is_infra=is_infra,
            component=matched_component,
            binding_id=binding_id,
            runtime_id=runtime_id,
            stale_reason=stale_reason,
        )

        items.append(
            {
                "id": inc_id,
                "incident_id": inc_id,
                "source_type": "incident",
                "category": "infrastructure" if is_infra else ("drift" if is_drift else "incident"),
                "attention_state": attention_state,
                "stale": attention_state == "stale",
                "stale_reason": stale_reason,
                "stale_detail": stale_detail,
                "severity": raw_severity,
                "status": status or "open",
                "opened_at": opened_at,
                "updated_at": updated_at,
                "persona_id": persona_id,
                "persona_name": persona_name,
                "runtime_id": runtime_id,
                "binding_id": binding_id,
                "component": matched_component,
                "title": inc.get("title") or plain_summary,
                "what_happened": plain_summary,
                "summary": plain_summary,
                "read_only": True,
                "href": f"/management/incidents/{inc_id}",
            }
        )

    # Surface in-session zero-running trading runtimes as an active attention item
    if isinstance(runtime_health_group, Mapping):
        rt_details = runtime_health_group.get("details") if isinstance(runtime_health_group.get("details"), Mapping) else {}
        if rt_details.get("attention_required") is True:
            items.append(
                {
                    "id": "runtime-session-zero-running",
                    "incident_id": None,
                    "source_type": "runtime_session",
                    "category": "runtime",
                    "attention_state": "active",
                    "stale": False,
                    "stale_reason": None,
                    "stale_detail": None,
                    "severity": "high",
                    "status": "open",
                    "opened_at": snapshot_at,
                    "updated_at": snapshot_at,
                    "persona_id": None,
                    "persona_name": None,
                    "runtime_id": None,
                    "binding_id": None,
                    "component": "trading_runtimes",
                    "title": "No trading runtimes running during Taiwan session",
                    "what_happened": str(runtime_health_group.get("summary") or "Zero trading runtimes are running during the Taiwan session."),
                    "summary": str(runtime_health_group.get("summary") or "Zero trading runtimes are running during the Taiwan session."),
                    "read_only": True,
                    "href": "/management/runtimes",
                }
            )

    if isinstance(kill_switch_state, Mapping) and (
        kill_switch_state.get("active") is True
        or str(kill_switch_state.get("status") or "").lower() == "triggered"
        or str(kill_switch_state.get("safe_mode_status") or "").lower() == "hard"
    ):
        items.append(
            {
                "id": "kill-switch-active",
                "incident_id": None,
                "source_type": "kill_switch",
                "category": "kill_switch",
                "attention_state": "active",
                "stale": False,
                "stale_reason": None,
                "stale_detail": None,
                "severity": "critical",
                "status": "active",
                "opened_at": kill_switch_state.get("last_triggered_at") or snapshot_at,
                "updated_at": snapshot_at,
                "persona_id": None,
                "persona_name": None,
                "runtime_id": None,
                "binding_id": None,
                "component": "kill_switch",
                "title": "Kill switch is active",
                "what_happened": "Kill switch or hard safe mode is currently engaged.",
                "summary": "Kill switch or hard safe mode is currently engaged.",
                "read_only": True,
                "href": "/management/risk-controls",
            }
        )

    # Order: active before stale, highest severity first, newest opened_at first, deterministic id tiebreak
    items.sort(
        key=lambda item: (
            0 if item["attention_state"] == "active" else 1,
            -_SEVERITY_RANK.get(str(item.get("severity") or "").lower(), 0),
            str(item.get("opened_at") or ""),
            str(item.get("id") or ""),
        ),
    )

    active_items = [item for item in items if item["attention_state"] == "active"]
    stale_items = [item for item in items if item["attention_state"] == "stale"]
    by_severity: Dict[str, int] = {}
    for item in active_items:
        sev = str(item.get("severity") or "medium").lower()
        by_severity[sev] = by_severity.get(sev, 0) + 1
    highest = "normal"
    for candidate in ("critical", "sev1", "high", "sev2", "medium", "sev3", "low"):
        if by_severity.get(candidate, 0) > 0:
            highest = candidate
            break

    return {
        "items": items,
        "active_items": active_items,
        "stale_items": stale_items,
        "summary": {
            "total_count": len(items),
            "active_count": len(active_items),
            "stale_count": len(stale_items),
            "highest_active_severity": highest,
            "by_severity": by_severity,
            "read_only": True,
        },
    }
