"""Resumable newest-first two-year ``tw_price_1m`` backfill (SD_INTRADAY_MINUTE_BARS §4).

* One request = one ``(symbol, session_date)`` through the K1 budgeted ``fetch_kbar``
  (default 4,500 requests/hour). HTTP 402 or an exhausted hour stops the run and reports
  ``resume_after_seconds``; credential errors stop immediately. Nothing falls back to
  another source and nothing is retried inside the same hour.
* Order: newest session first, then backwards over the governed trading calendar.
* Resume: a symbol-day already complete in the store manifest is skipped, so a rerun
  continues where the previous one stopped and a finished backfill makes zero requests.
* Records come from K1's ``normalize_kbar_payload`` (complete 271-bar session, governed
  closures). No bar is truncated, fabricated, imputed or volume-adjusted here, and the
  complete raw response is persisted beside the normalized rows.
* The disk guard runs before the first request and before every request and write.
* Nothing here touches ``tw_price_daily`` or the latest daily snapshot store.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .connectors.base import SourceEvidenceError
from .connectors.finmind_taiwan import (
    FINMIND_KBAR_DATASET,
    FINMIND_KBAR_DOCUMENTED_PUBLICATION_LOCAL,
    FINMIND_KBAR_HOURLY_SELF_LIMIT,
    TAIPEI_TZ,
    FinMindCredentialError,
    FinMindFetchError,
    FinMindQuotaError,
    FinMindTaiwanKBarAdapter,
    KBarHourlyBudget,
    fetch_kbar,
    sanitize_finmind_message,
    shared_kbar_budget,
)
from .intraday_reconcile import (
    OUTCOME_ALREADY_QUARANTINED,
    OUTCOME_MINUTE_MISSING,
    OUTCOME_PASS,
    OUTCOME_PENDING,
    QUARANTINE_OUTCOMES,
    OfficialDaily,
    OfficialDailyUnavailableError,
    load_config as load_reconcile_config,
    pass_rate_summary,
    reconcile_day,
    record_path,
)
from .intraday_store import (
    DiskBudgetExhausted,
    IntradayStore,
    STATUS_ACCEPTED,
    STATUS_NON_TRADING_DAY,
    STATUS_PROVIDER_EMPTY,
    STATUS_QUARANTINED,
)

DEFAULT_UNIVERSE_SIZE = 200
DEFAULT_HISTORY_DAYS = 730  # two years, rolling
DEFAULT_PENDING_RECHECK_TRADING_DAYS = 5
MAX_PENDING_RECHECK_TRADING_DAYS = 10
DEFAULT_PENDING_RECHECK_MAX_SYMBOL_DAYS = DEFAULT_UNIVERSE_SIZE  # 200
MAX_PENDING_RECHECK_SYMBOL_DAYS = DEFAULT_UNIVERSE_SIZE  # 200
MAX_CONSECUTIVE_FETCH_ERRORS = 5
_TW_EQUITY_SUFFIXES = (".TWSE", ".TWO", ".TW", ".TPEX")
POST_CLOSE_OUTCOME_SCHEMA = "tw_price_1m_post_close_outcome.v1"

STOP_COMPLETED = "completed"
STOP_BUDGET = "budget_exhausted"
STOP_QUOTA = "quota_402"
STOP_CREDENTIAL = "credential_error"
STOP_DISK = "disk_budget_exhausted"
STOP_MAX_REQUESTS = "max_requests_reached"
STOP_FETCH_ERRORS = "repeated_fetch_errors"

_SAFE_CREDENTIAL_QUOTA_META_KEYS = frozenset(
    {
        "http_status",
        "api_status",
        "ratelimit_limit",
        "ratelimit_remaining",
        "ratelimit_reset",
        "retry_after_seconds",
        "quota_limit",
        "quota_remaining",
        "quota_reset",
    }
)


def _safe_quota_meta(quota_meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """Allowlisted, secret-free rate-limit/status metadata (never retains request_url or tokens)."""
    if not isinstance(quota_meta, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key in sorted(_SAFE_CREDENTIAL_QUOTA_META_KEYS):
        value = quota_meta.get(key)
        if value is not None and isinstance(value, (int, float, str, bool)):
            out[key] = value[:64] if isinstance(value, str) else value
    return out


def _fetcher_token(fetcher: Any) -> str | None:
    resolve = getattr(fetcher, "resolve_token", None)
    if callable(resolve):
        try:
            token = resolve()
        except Exception:
            return None
        return str(token) if token else None
    return None


def _credential_error_detail(
    exc: FinMindCredentialError,
    *,
    symbol: str,
    session_date: str,
    fetcher: Any,
) -> dict[str, Any]:
    token = _fetcher_token(fetcher)
    request_sent = bool(getattr(exc, "request_sent", True))
    safe_msg = sanitize_finmind_message(str(exc), token)
    safe_provider_msg = sanitize_finmind_message(getattr(exc, "provider_msg", "") or "", token)
    safe_meta = _safe_quota_meta(getattr(exc, "quota_meta", None))
    detail: dict[str, Any] = {
        "error": type(exc).__name__,
        "symbol": symbol,
        "session_date": session_date,
        "request_sent": request_sent,
        "message": safe_msg,
        "provider_msg": safe_provider_msg,
        "quota_meta": safe_meta,
    }
    if "http_status" in safe_meta:
        detail["http_status"] = safe_meta["http_status"]
    if "api_status" in safe_meta:
        detail["api_status"] = safe_meta["api_status"]
    return detail


def normalize_kbar_symbol(symbol: str) -> str:
    """Map active-universe TW symbols (2330.TWSE / 2330.TW / 6488.TWO) to FinMind bare code."""
    text = str(symbol or "").strip().upper()
    for suffix in _TW_EQUITY_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def governed_trading_days(start: date, end: date, *, extra_closed: Sequence[str] = ()) -> list[date]:
    """Trading days in ``[start, end]``, newest first, from the governed calendar."""
    from services.execution.lean_runtime.instrument_candidates import is_trading_day

    closed = {str(d) for d in extra_closed}
    out: list[date] = []
    day = end
    while day >= start:
        if is_trading_day(day) and day.isoformat() not in closed:
            out.append(day)
        day -= timedelta(days=1)
    return out


def _governed_gate(day: date) -> bool:
    from services.execution.lean_runtime.instrument_candidates import is_trading_day

    return bool(is_trading_day(day))


@dataclass
class BackfillReport:
    status: str = STOP_COMPLETED
    requests: int = 0
    written: int = 0
    unchanged: int = 0
    quarantined: int = 0
    provider_empty: int = 0
    non_trading_day: int = 0
    skipped_already_complete: int = 0
    fetch_errors: list[dict[str, Any]] = field(default_factory=list)
    resume_after_seconds: int = 0
    detail: dict[str, Any] = field(default_factory=dict)
    budget: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _projected_remaining(store: IntradayStore, symbols: Sequence[str], days: Sequence[date]) -> int:
    remaining = 0
    for day in days:
        manifest = store.read_manifest(day.isoformat()) or {"symbols": {}}
        done = {s for s, e in manifest["symbols"].items() if e.get("status") in {
            STATUS_ACCEPTED, STATUS_QUARANTINED, STATUS_PROVIDER_EMPTY, STATUS_NON_TRADING_DAY}}
        remaining += sum(1 for s in symbols if s not in done)
    return remaining


def run_backfill(
    store: IntradayStore,
    fetcher: Any,
    symbols: Sequence[str],
    *,
    end_date: date,
    history_days: int = DEFAULT_HISTORY_DAYS,
    budget: KBarHourlyBudget | None = None,
    adapter: FinMindTaiwanKBarAdapter | None = None,
    max_symbols: int = DEFAULT_UNIVERSE_SIZE,
    max_requests: int | None = None,
    trading_days: Sequence[date] | None = None,
    is_trading_day: Callable[[date], bool] | None = None,
    max_records_per_symbol_day: int | None = None,
    persist_provider_empty: bool = True,
    clock: Callable[[], datetime] | None = None,
) -> BackfillReport:
    """Run (or resume) the backfill until done, throttled, blocked or out of disk."""
    budget = budget or shared_kbar_budget()
    adapter = adapter or FinMindTaiwanKBarAdapter()
    gate = is_trading_day or _governed_gate
    if max_symbols < 1 or max_symbols > DEFAULT_UNIVERSE_SIZE:
        raise ValueError(f"max_symbols must be between 1 and {DEFAULT_UNIVERSE_SIZE}")
    if max_records_per_symbol_day is not None and int(max_records_per_symbol_day) < 1:
        raise ValueError("max_records_per_symbol_day must be >= 1")
    syms = list(dict.fromkeys(str(s).strip().upper() for s in symbols if str(s).strip()))
    if len(syms) > max_symbols:
        raise ValueError(f"universe of {len(syms)} symbols exceeds max_symbols={max_symbols}")
    days = list(trading_days) if trading_days is not None else governed_trading_days(
        end_date - timedelta(days=history_days), end_date
    )
    days = sorted(days, reverse=True)  # newest first
    report = BackfillReport()

    def finish(status: str, **kw: Any) -> BackfillReport:
        report.status = status
        report.budget = budget.snapshot()
        for key, value in kw.items():
            setattr(report, key, value)
        return report

    remaining = _projected_remaining(store, syms, days)
    try:
        store.check_disk_budget(remaining)
    except DiskBudgetExhausted as exc:
        return finish(STOP_DISK, detail=exc.detail)

    checked_credentials = False
    consecutive_errors = 0
    for day in days:
        day_iso = day.isoformat()
        pending = [s for s in syms if not store.is_symbol_day_complete(s, day_iso)]
        report.skipped_already_complete += len(syms) - len(pending)
        if not pending:
            continue
        try:
            store.check_disk_budget(max(remaining, 0))
        except DiskBudgetExhausted as exc:
            return finish(STOP_DISK, detail=exc.detail)
        for symbol in pending:
            if max_requests is not None and report.requests >= max_requests:
                return finish(STOP_MAX_REQUESTS)
            try:
                store.check_disk_budget(max(remaining, 0))
            except DiskBudgetExhausted as exc:
                return finish(STOP_DISK, detail=exc.detail)
            if not checked_credentials and hasattr(fetcher, "credential_status"):
                checked_credentials = True
                cred = fetcher.credential_status()
                if isinstance(cred, Mapping) and not cred.get("available"):
                    secret_ref = str(
                        cred.get("secret_ref_id")
                        or getattr(fetcher, "secret_ref_id", "env://FINMIND_API_TOKEN")
                    )
                    return finish(
                        STOP_CREDENTIAL,
                        detail={
                            "error": FinMindCredentialError.__name__,
                            "symbol": symbol,
                            "session_date": day_iso,
                            "request_sent": False,
                            "message": f"missing credential at {secret_ref}",
                            "provider_msg": "",
                            "quota_meta": {},
                            "secret_ref_id": secret_ref,
                        },
                    )
            remaining -= 1
            try:
                result = fetch_kbar(fetcher, symbol, day_iso, budget=budget)
            except FinMindCredentialError as exc:
                # Credential error: report and stop; never retry, never substitute data.
                detail = _credential_error_detail(
                    exc, symbol=symbol, session_date=day_iso, fetcher=fetcher
                )
                if detail["request_sent"]:
                    report.requests += 1
                return finish(STOP_CREDENTIAL, detail=detail)
            except FinMindFetchError as exc:
                if bool(getattr(exc, "request_sent", True)):
                    report.requests += 1
                consecutive_errors += 1
                report.fetch_errors.append({"symbol": symbol, "session_date": day_iso,
                                            "error": type(exc).__name__})
                if consecutive_errors >= MAX_CONSECUTIVE_FETCH_ERRORS:
                    return finish(STOP_FETCH_ERRORS)
                continue
            if result.status == "budget_exhausted":
                return finish(STOP_BUDGET, resume_after_seconds=result.resume_after_seconds)
            if result.status == "quota_402":
                report.requests += 1
                return finish(STOP_QUOTA, resume_after_seconds=result.resume_after_seconds)
            report.requests += 1
            consecutive_errors = 0
            try:
                store.check_disk_budget(max(remaining + 1, 0))  # re-check before the write
            except DiskBudgetExhausted as exc:
                return finish(STOP_DISK, detail=exc.detail)
            try:
                _store_result(
                    store,
                    adapter,
                    report,
                    symbol,
                    day,
                    day_iso,
                    result,
                    gate,
                    max_records_per_symbol_day=max_records_per_symbol_day,
                    persist_provider_empty=persist_provider_empty,
                    clock=clock,
                )
            except SourceEvidenceError as exc:
                report.budget = budget.snapshot()
                raise _attach_failure_outcome(
                    exc,
                    session_date=day_iso,
                    symbol_count=len(syms),
                    report=report,
                ) from None
    return finish(STOP_COMPLETED)


def _store_result(
    store: IntradayStore,
    adapter: FinMindTaiwanKBarAdapter,
    report: BackfillReport,
    symbol: str,
    day: date,
    day_iso: str,
    result: Any,
    gate: Callable[[date], bool],
    *,
    max_records_per_symbol_day: int | None = None,
    persist_provider_empty: bool = True,
    clock: Callable[[], datetime] | None = None,
) -> None:
    fetched_at = str((result.quota_meta or {}).get("fetched_at") or "")
    if not fetched_at:
        fetched_at = (clock or _utc_now)().astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    norm = adapter.normalize_kbar_payload(
        result.payload or {}, symbol=symbol, session_date=day_iso, fetched_at=fetched_at,
        quota_meta=result.quota_meta, is_trading_day=gate,
    )
    envelope = {
        "dataset": FINMIND_KBAR_DATASET, "symbol": symbol, "session_date": day_iso,
        "fetched_at": fetched_at, "response_content_hash": norm.response_content_hash,
        "raw_row_count": norm.raw_row_count, "kept_bars": norm.kept_bars,
        "dropped_outside_session": norm.dropped_outside_session,
        "dropped_malformed": norm.dropped_malformed,
        "quota_meta": {k: v for k, v in dict(result.quota_meta or {}).items() if k != "request_url"},
        "raw_rows": [dict(r) for r in norm.raw_rows],
    }
    if norm.rejected_non_trading_day:
        store.mark_non_trading_day(symbol, day_iso, envelope)
        report.non_trading_day += 1
        return
    rows = [dict(r.metadata["normalized_row"]) for r in norm.records]
    if max_records_per_symbol_day is not None and len(rows) > int(max_records_per_symbol_day):
        raise SourceEvidenceError(
            f"FinMind KBar {symbol} {day_iso}: max_records cannot hold the complete symbol-day; "
            f"required={len(rows)} allowed={int(max_records_per_symbol_day)}; no records emitted"
        )
    if norm.conflicting_duplicates or norm.unsupported_session_minutes:
        reason = ("conflicting_duplicate_minute_bars" if norm.conflicting_duplicates
                  else "unsupported_session_shape")
        store.quarantine_symbol_day(
            symbol, day_iso, reason=reason,
            detail={"conflicting_duplicates": list(norm.conflicting_duplicates),
                    "unsupported_session_minutes": list(norm.unsupported_session_minutes)},
            incoming_rows=rows, raw_envelope=envelope,
        )
        report.quarantined += 1
        return
    if not rows:
        fetched_dt = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
        if not persist_provider_empty or _as_taipei(fetched_dt) < kbar_publication_time(day):
            report.provider_empty += 1
            return
    put = store.put_symbol_day(symbol, day_iso, rows, raw_envelope=envelope)
    if put.status in ("written", "added"):
        report.written += 1
    elif put.status == "unchanged":
        report.unchanged += 1
    elif put.status == "quarantined":
        report.quarantined += 1
    elif put.status == STATUS_PROVIDER_EMPTY:
        report.provider_empty += 1


def coverage_report(
    store: IntradayStore,
    symbols: Sequence[str],
    *,
    end_date: date,
    history_days: int = DEFAULT_HISTORY_DAYS,
    trading_days: Sequence[date] | None = None,
) -> dict[str, Any]:
    """Actual per-symbol coverage and gaps against the governed trading calendar."""
    days = sorted(
        trading_days if trading_days is not None
        else governed_trading_days(end_date - timedelta(days=history_days), end_date),
        reverse=True,
    )
    day_isos = [d.isoformat() for d in days]
    manifests = {d: (store.read_manifest(d) or {"symbols": {}})["symbols"] for d in day_isos}
    per_symbol: dict[str, Any] = {}
    for symbol in dict.fromkeys(str(s).strip().upper() for s in symbols):
        covered, quarantined, empty, missing = [], [], [], []
        for d in day_isos:
            entry = manifests[d].get(symbol)
            status = entry.get("status") if entry else None
            if status == STATUS_ACCEPTED:
                covered.append(d)
            elif status == STATUS_QUARANTINED:
                quarantined.append(d)
            elif status == STATUS_PROVIDER_EMPTY:
                empty.append(d)
            elif status != STATUS_NON_TRADING_DAY:
                missing.append(d)
        per_symbol[symbol] = {
            "expected_trading_days": len(day_isos),
            "covered_days": len(covered),
            "newest_covered": covered[0] if covered else None,
            "oldest_covered": covered[-1] if covered else None,
            "quarantined_days": quarantined,
            "provider_empty_days": empty,
            "missing_days": missing,
            "missing_count": len(missing),
            "coverage_ratio": (len(covered) / len(day_isos)) if day_isos else 0.0,
        }
    return {
        "schema_version": "tw_price_1m_coverage.v1",
        "window": {"start": day_isos[-1] if day_isos else None, "end": day_isos[0] if day_isos else None,
                   "trading_days": len(day_isos)},
        "symbols": per_symbol,
    }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_taipei(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TAIPEI_TZ)


def kbar_publication_time(session_day: date) -> datetime:
    """Documented KBar post-close publication timestamp in Asia/Taipei (SD §3, §6.4: 15:50)."""
    hh, mm = (int(part) for part in FINMIND_KBAR_DOCUMENTED_PUBLICATION_LOCAL.split(":", 1))
    return datetime(session_day.year, session_day.month, session_day.day, hh, mm, tzinfo=TAIPEI_TZ)


def _backfill_summary(report: BackfillReport) -> dict[str, Any]:
    return {
        "status": report.status,
        "requests": int(report.requests),
        "written": int(report.written),
        "unchanged": int(report.unchanged),
        "quarantined": int(report.quarantined),
        "provider_empty": int(report.provider_empty),
        "non_trading_day": int(report.non_trading_day),
        "skipped_already_complete": int(report.skipped_already_complete),
        "fetch_error_count": len(report.fetch_errors),
        "resume_after_seconds": int(report.resume_after_seconds),
    }


def _attach_failure_outcome(
    exc: Exception,
    *,
    session_date: str,
    symbol_count: int,
    report: BackfillReport,
) -> Exception:
    outcome: dict[str, Any] = {
        "schema_version": POST_CLOSE_OUTCOME_SCHEMA,
        "status": "failed",
        "session_date": session_date,
        "symbol_count": symbol_count,
        "error_type": type(exc).__name__,
        "reason": str(exc)[:200],
        "backfill": _backfill_summary(report),
        "budget": dict(report.budget or {}),
    }
    if isinstance(exc, FinMindFetchError):
        outcome["request_sent"] = bool(exc.request_sent)
        if exc.provider_msg:
            outcome["provider_msg"] = str(exc.provider_msg)[:200]
        safe_meta = _safe_quota_meta(exc.quota_meta)
        if safe_meta:
            outcome["quota_meta"] = safe_meta
    setattr(exc, "intraday_outcome", outcome)
    return exc


def _trading_day_gate(
    *,
    closed_dates: Sequence[str] = (),
    holidays: Sequence[str] = (),
    is_trading_day: Callable[[date], bool] | None = None,
) -> Callable[[date], bool]:
    """Governed TW trading calendar; caller closures may restrict further but never reopen closures."""
    closed = {str(d)[:10] for d in (*closed_dates, *holidays) if str(d or "").strip()}
    return lambda day: (
        _governed_gate(day)
        and day.isoformat() not in closed
        and (is_trading_day is None or bool(is_trading_day(day)))
    )


def _prior_governed_trading_days(
    session_day: date,
    *,
    lookback_trading_days: int,
    gate: Callable[[date], bool],
) -> list[date]:
    """Return up to ``lookback_trading_days`` prior open sessions, oldest first (no store scan)."""
    if lookback_trading_days <= 0:
        return []
    max_calendar_steps = max(lookback_trading_days * 6, 35)
    found: list[date] = []
    cursor = session_day - timedelta(days=1)
    for _ in range(max_calendar_steps):
        if gate(cursor):
            found.append(cursor)
            if len(found) >= lookback_trading_days:
                break
        cursor -= timedelta(days=1)
    found.reverse()
    return found


def _is_provably_pending_symbol_day(
    store: IntradayStore,
    symbol: str,
    day_iso: str,
    entry: Any,
) -> bool:
    """True only for an accepted, populated, unquarantined, unrecorded minute symbol-day."""
    if not isinstance(entry, Mapping):
        return False
    if entry.get("status") != STATUS_ACCEPTED:
        return False
    try:
        row_count = int(entry.get("row_count") or 0)
    except (TypeError, ValueError):
        return False
    if row_count <= 0:
        return False
    if not store.shard_path(symbol, day_iso).exists():
        return False
    if store.quarantine_path(symbol, day_iso).exists():
        return False
    if record_path(store, symbol, day_iso).exists():
        return False
    return True


def _collect_pending_recheck_targets(
    store: IntradayStore,
    prior_days: Sequence[date],
    *,
    max_symbol_days: int,
) -> tuple[list[tuple[str, list[str]]], int]:
    """Select oldest-first provably pending symbol-days within ``max_symbol_days``."""
    remaining_budget = max(0, int(max_symbol_days))
    selected: list[tuple[str, list[str]]] = []
    total_candidates = 0
    for day in prior_days:
        day_iso = day.isoformat()
        manifest = store.read_manifest(day_iso)
        if not manifest:
            continue
        symbols_map = manifest.get("symbols")
        if not isinstance(symbols_map, Mapping):
            continue
        day_pending = [
            sym
            for sym in sorted(symbols_map)
            if _is_provably_pending_symbol_day(store, sym, day_iso, symbols_map[sym])
        ]
        if not day_pending:
            continue
        total_candidates += len(day_pending)
        if remaining_budget > 0:
            batch = day_pending[:remaining_budget]
            selected.append((day_iso, batch))
            remaining_budget -= len(batch)
    return selected, total_candidates


def _empty_pending_recheck(
    *,
    lookback_trading_days: int,
    max_symbol_days: int,
    scanned_days: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "lookback_trading_days": int(lookback_trading_days),
        "max_symbol_days": int(max_symbol_days),
        "scanned_days": list(scanned_days),
        "rechecked_days": [],
        "candidate_symbol_days": 0,
        "rechecked_symbol_days": 0,
        "deferred_symbol_days": 0,
        "cap_reached": False,
        "outcome_counts": {},
        "outcomes_by_date": {},
        "official_markets_by_date": {},
        "projection": {
            "projected_symbol_days": 0,
            "updated_snapshot_count": 0,
            "withheld_count": 0,
            "withdrawn_count": 0,
            "skipped_outcome_counts": {},
        },
    }


@dataclass(frozen=True)
class PostCloseIntradayResult:
    """Bounded outcome of one scheduled post-close ``tw_price_1m`` session."""

    status: str
    session_date: str
    symbols: tuple[str, ...]
    backfill: BackfillReport
    reconciliation_summary: dict[str, Any]
    reconciliation_outcomes: dict[str, str]
    projection: dict[str, Any]
    official_daily_status: str
    official_daily_reason: str | None = None
    reconcile_config_hash: str | None = None
    store_root: str = ""
    official_root: str = ""
    reconciliation_official_markets: dict[str, str | None] = field(default_factory=dict)
    pending_recheck: dict[str, Any] = field(default_factory=dict)

    def compact_outcome(self) -> dict[str, Any]:
        """Bounded, secret-free summary for connector fetch state and IngestBatch metadata."""
        rec = self.reconciliation_summary
        proj = self.projection
        pr = self.pending_recheck or {}
        pr_proj = pr.get("projection") or {}
        return {
            "schema_version": POST_CLOSE_OUTCOME_SCHEMA,
            "status": self.status,
            "session_date": self.session_date,
            "symbol_count": len(self.symbols),
            "backfill": _backfill_summary(self.backfill),
            "reconciliation": {
                "outcome_counts": dict(rec.get("outcome_counts") or {}),
                "decided_symbol_days": int(rec.get("decided_symbol_days") or 0),
                "pass_rate": rec.get("pass_rate"),
                "operator_review_required": bool(rec.get("operator_review_required", False)),
                "tolerance_widened": False,
                "config_hash": self.reconcile_config_hash,
            },
            "projection": {
                "projected_symbol_days": int(proj.get("projected_symbol_days") or 0),
                "updated_snapshot_count": int(proj.get("updated_snapshot_count") or 0),
                "withheld_count": len(proj.get("withheld") or ()),
                "withdrawn_count": len(proj.get("withdrawn") or ()),
                "skipped_outcome_counts": dict(proj.get("skipped_outcome_counts") or {}),
            },
            "pending_recheck": {
                "lookback_trading_days": int(pr.get("lookback_trading_days") or 0),
                "max_symbol_days": int(pr.get("max_symbol_days") or 0),
                "rechecked_days": list(pr.get("rechecked_days") or ()),
                "rechecked_symbol_days": int(pr.get("rechecked_symbol_days") or 0),
                "deferred_symbol_days": int(pr.get("deferred_symbol_days") or 0),
                "cap_reached": bool(pr.get("cap_reached", False)),
                "outcome_counts": dict(pr.get("outcome_counts") or {}),
                "projected_symbol_days": int(pr_proj.get("projected_symbol_days") or 0),
                "updated_snapshot_count": int(pr_proj.get("updated_snapshot_count") or 0),
            },
            "official_daily_status": self.official_daily_status,
            "official_daily_reason": (
                str(self.official_daily_reason)[:200] if self.official_daily_reason else None
            ),
            "budget": dict(self.backfill.budget or {}),
        }


def run_post_close_session(
    *,
    store: IntradayStore,
    fetcher: Any,
    symbols: Sequence[str],
    session_date: str | date,
    official_daily_root: str | Path,
    snapshot_store: Any | None = None,
    budget: KBarHourlyBudget | None = None,
    adapter: FinMindTaiwanKBarAdapter | None = None,
    reconcile_config_path: str | Path | None = None,
    max_symbols: int = DEFAULT_UNIVERSE_SIZE,
    max_requests: int | None = None,
    max_records_per_symbol_day: int | None = None,
    pending_recheck_trading_days: int = DEFAULT_PENDING_RECHECK_TRADING_DAYS,
    max_pending_recheck_symbol_days: int = DEFAULT_PENDING_RECHECK_MAX_SYMBOL_DAYS,
    closed_dates: Sequence[str] = (),
    holidays: Sequence[str] = (),
    is_trading_day: Callable[[date], bool] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> PostCloseIntradayResult:
    """Execute one bounded post-close ``tw_price_1m`` session through K1 -> K2 -> K3 -> K4.

    * Single trading session provider fetch only (no recurring historical backfill).
    * Reuses ``run_backfill`` (4,500/h shared budget, 20 GB / 10x disk guard, idempotency,
      raw/normalized/manifest/quarantine) and ``reconcile_day`` (versioned official comparison,
      quarantine, reconciled-only ``tw_price_1m`` snapshot projection).
    * After reconciling ``session_date``, performs a bounded oldest-first recheck (zero
      provider calls, no full-store scan) of provably pending ``accepted`` symbol-days from
      up to ``pending_recheck_trading_days`` prior governed trading days (default 5, max 10),
      capped at ``max_pending_recheck_symbol_days`` symbol-days per run (default/max 200).
      Quarantined, waived, readmitted, passed, empty, and ambiguous records are never touched.
    * Respects KBar's documented post-close publication window (15:50 Asia/Taipei): runs
      before publication return ``not_yet_published`` with zero provider calls and zero store
      writes, and same-day empty provider responses are never persisted as terminal
      ``provider_empty`` so a legitimate later run remains eligible.
    * Never writes ``tw_price_daily`` or daily snapshots, never fabricates bars, and preserves
      original hostile failure semantics on credential, quota, disk, cap, or corrupt-official errors.
    """
    active_clock = clock or _utc_now
    if isinstance(session_date, date) and not isinstance(session_date, datetime):
        session_day = session_date
    else:
        raw_day = str(session_date or "").strip()[:10]
        try:
            session_day = date.fromisoformat(raw_day)
        except ValueError as exc:
            raise SourceEvidenceError(f"intraday minute post-close session requires valid run_date: {session_date!r}") from exc
    day_iso = session_day.isoformat()

    effective_max_symbols = min(int(max_symbols), DEFAULT_UNIVERSE_SIZE)
    if effective_max_symbols < 1:
        raise SourceEvidenceError(f"max_symbols must be between 1 and {DEFAULT_UNIVERSE_SIZE}")
    syms = list(dict.fromkeys(normalize_kbar_symbol(s) for s in symbols if str(s or "").strip()))
    if not syms:
        raise SourceEvidenceError("intraday minute post-close session requires at least one symbol")
    if len(syms) > effective_max_symbols:
        raise SourceEvidenceError(f"universe of {len(syms)} symbols exceeds max_symbols={effective_max_symbols}")

    if max_records_per_symbol_day is not None and int(max_records_per_symbol_day) < 1:
        raise SourceEvidenceError("fetch.max_records must be > 0 for provider_owned_adapter")
    effective_max_requests: int | None = None
    if max_requests is not None:
        if int(max_requests) < 1:
            raise SourceEvidenceError("max_requests must be >= 1")
        effective_max_requests = min(int(max_requests), effective_max_symbols)

    effective_pending_lookback_days = int(pending_recheck_trading_days)
    if effective_pending_lookback_days < 0 or effective_pending_lookback_days > MAX_PENDING_RECHECK_TRADING_DAYS:
        raise SourceEvidenceError(
            f"pending_recheck_trading_days must be between 0 and {MAX_PENDING_RECHECK_TRADING_DAYS}"
        )
    effective_pending_max_symbol_days = int(max_pending_recheck_symbol_days)
    if (
        effective_pending_max_symbol_days < 0
        or effective_pending_max_symbol_days > MAX_PENDING_RECHECK_SYMBOL_DAYS
    ):
        raise SourceEvidenceError(
            f"max_pending_recheck_symbol_days must be between 0 and {MAX_PENDING_RECHECK_SYMBOL_DAYS}"
        )

    active_budget = budget or shared_kbar_budget()
    active_adapter = adapter or FinMindTaiwanKBarAdapter()
    gate = _trading_day_gate(closed_dates=closed_dates, holidays=holidays, is_trading_day=is_trading_day)

    if not gate(session_day):
        report = BackfillReport(status=STOP_COMPLETED, non_trading_day=len(syms), budget=active_budget.snapshot())
        return PostCloseIntradayResult(
            status="non_trading_day",
            session_date=day_iso,
            symbols=tuple(syms),
            backfill=report,
            reconciliation_summary={"outcome_counts": {}, "decided_symbol_days": 0, "pass_rate": None,
                                    "operator_review_required": False, "tolerance_widened": False},
            reconciliation_outcomes={},
            projection={},
            official_daily_status="skipped",
            official_daily_reason="non_trading_day",
            store_root=str(store.root),
            official_root=str(official_daily_root),
            pending_recheck=_empty_pending_recheck(
                lookback_trading_days=effective_pending_lookback_days,
                max_symbol_days=effective_pending_max_symbol_days,
            ),
        )

    now_taipei = _as_taipei(active_clock())
    if now_taipei < kbar_publication_time(session_day):
        report = BackfillReport(status=STOP_COMPLETED, budget=active_budget.snapshot())
        return PostCloseIntradayResult(
            status="not_yet_published",
            session_date=day_iso,
            symbols=tuple(syms),
            backfill=report,
            reconciliation_summary={"outcome_counts": {}, "decided_symbol_days": 0, "pass_rate": None,
                                    "operator_review_required": False, "tolerance_widened": False},
            reconciliation_outcomes={},
            projection={},
            official_daily_status="skipped",
            official_daily_reason=(
                f"before_kbar_publication_window:{FINMIND_KBAR_DOCUMENTED_PUBLICATION_LOCAL}_Asia/Taipei"
            ),
            store_root=str(store.root),
            official_root=str(official_daily_root),
            pending_recheck=_empty_pending_recheck(
                lookback_trading_days=effective_pending_lookback_days,
                max_symbol_days=effective_pending_max_symbol_days,
            ),
        )

    pending = [s for s in syms if not store.is_symbol_day_complete(s, day_iso)]
    if pending and hasattr(fetcher, "credential_status"):
        cred = fetcher.credential_status()
        if isinstance(cred, Mapping) and not cred.get("available"):
            secret_ref = str(
                cred.get("secret_ref_id")
                or getattr(fetcher, "secret_ref_id", "env://FINMIND_API_TOKEN")
            )
            msg = f"missing credential at {secret_ref}"
            missing_report = BackfillReport(
                status=STOP_CREDENTIAL,
                budget=active_budget.snapshot(),
                detail={
                    "error": FinMindCredentialError.__name__,
                    "symbol": pending[0],
                    "session_date": day_iso,
                    "request_sent": False,
                    "message": msg,
                    "provider_msg": "",
                    "quota_meta": {},
                    "secret_ref_id": secret_ref,
                },
            )
            raise _attach_failure_outcome(
                FinMindCredentialError(msg, request_sent=False),
                session_date=day_iso,
                symbol_count=len(syms),
                report=missing_report,
            )

    report = run_backfill(
        store,
        fetcher,
        syms,
        end_date=session_day,
        history_days=0,
        budget=active_budget,
        adapter=active_adapter,
        max_symbols=effective_max_symbols,
        max_requests=effective_max_requests,
        trading_days=[session_day],
        is_trading_day=gate,
        max_records_per_symbol_day=max_records_per_symbol_day,
        persist_provider_empty=(now_taipei.date() > session_day),
        clock=active_clock,
    )

    if report.status == STOP_DISK:
        raise _attach_failure_outcome(
            DiskBudgetExhausted(report.detail),
            session_date=day_iso,
            symbol_count=len(syms),
            report=report,
        )
    if report.status == STOP_CREDENTIAL:
        detail = report.detail if isinstance(report.detail, Mapping) else {}
        sym_err = str(detail.get("symbol") or "").strip()
        request_sent = bool(detail.get("request_sent", False))
        token = _fetcher_token(fetcher)
        raw_msg = sanitize_finmind_message(detail.get("message") or "", token) if detail.get("message") else ""
        provider_msg = (
            sanitize_finmind_message(detail.get("provider_msg") or "", token)
            if detail.get("provider_msg")
            else ""
        )
        quota_meta = _safe_quota_meta(detail.get("quota_meta"))
        base_msg = f"FinMind KBar credential error for {sym_err} {day_iso}".strip()
        if raw_msg:
            exc_msg = f"{base_msg}: {raw_msg}"
        elif provider_msg:
            exc_msg = f"{base_msg}: {provider_msg}"
        else:
            exc_msg = base_msg
        raise _attach_failure_outcome(
            FinMindCredentialError(
                exc_msg,
                provider_msg=provider_msg,
                quota_meta=quota_meta,
                request_sent=request_sent,
            ),
            session_date=day_iso,
            symbol_count=len(syms),
            report=report,
        )
    if report.status in (STOP_QUOTA, STOP_BUDGET):
        raise _attach_failure_outcome(
            FinMindQuotaError(
                f"FinMind KBar fetch stopped ({report.status}); resume after {report.resume_after_seconds}s; "
                "no retry in this window",
                request_sent=(report.status == STOP_QUOTA),
            ),
            session_date=day_iso,
            symbol_count=len(syms),
            report=report,
        )
    if report.status == STOP_FETCH_ERRORS or report.fetch_errors:
        raise _attach_failure_outcome(
            FinMindFetchError(
                f"FinMind KBar fetch failed for {len(report.fetch_errors)} symbol(s) on {day_iso}",
                request_sent=(report.requests > 0),
            ),
            session_date=day_iso,
            symbol_count=len(syms),
            report=report,
        )
    if report.status == STOP_MAX_REQUESTS:
        raise _attach_failure_outcome(
            SourceEvidenceError(
                f"FinMind KBar post-close session reached max_requests={effective_max_requests} "
                f"before completing {len(syms)} symbols"
            ),
            session_date=day_iso,
            symbol_count=len(syms),
            report=report,
        )

    cfg = load_reconcile_config(reconcile_config_path)
    official_daily_status = "available"
    official_daily_reason: str | None = None
    try:
        official = OfficialDaily.from_snapshot(official_daily_root, session_date=day_iso, symbols=syms)
    except OfficialDailyUnavailableError as exc:
        official = OfficialDaily(rows=(), dates_present=())
        official_daily_status = "unavailable"
        official_daily_reason = str(exc)

    projection_report: dict[str, Any] = {}
    results = reconcile_day(
        store,
        official,
        day_iso,
        cfg,
        symbols=syms,
        clock=active_clock,
        write=True,
        snapshot_store=snapshot_store,
        projection_report=projection_report,
    )
    summary = pass_rate_summary(results, cfg)
    counts = summary["outcome_counts"]
    if counts.get(OUTCOME_PASS, 0) > 0:
        status = "reconciled"
    elif counts.get(OUTCOME_PENDING, 0) > 0:
        status = "pending_official"
    elif any(counts.get(k, 0) > 0 for k in (*QUARANTINE_OUTCOMES, OUTCOME_ALREADY_QUARANTINED)):
        status = "quarantined"
    elif report.provider_empty > 0 or counts.get(OUTCOME_MINUTE_MISSING, 0) > 0:
        status = "provider_empty"
    else:
        status = "no_reconciled_pass"

    prior_days = _prior_governed_trading_days(
        session_day,
        lookback_trading_days=effective_pending_lookback_days,
        gate=gate,
    )
    pending_targets, total_pending_candidates = _collect_pending_recheck_targets(
        store,
        prior_days,
        max_symbol_days=effective_pending_max_symbol_days,
    )
    pending_recheck = _empty_pending_recheck(
        lookback_trading_days=effective_pending_lookback_days,
        max_symbol_days=effective_pending_max_symbol_days,
        scanned_days=[d.isoformat() for d in prior_days],
    )
    pending_recheck["candidate_symbol_days"] = total_pending_candidates
    pr_counts: dict[str, int] = {}
    pr_skipped: dict[str, int] = {}
    pr_proj = pending_recheck["projection"]
    for pending_day_iso, pending_syms in pending_targets:
        if official_daily_status == "unavailable":
            pending_official = OfficialDaily(rows=(), dates_present=())
        else:
            try:
                pending_official = OfficialDaily.from_snapshot(
                    official_daily_root,
                    session_date=pending_day_iso,
                    symbols=pending_syms,
                )
            except OfficialDailyUnavailableError:
                pending_official = OfficialDaily(rows=(), dates_present=())
        day_proj: dict[str, Any] = {}
        day_results = reconcile_day(
            store,
            pending_official,
            pending_day_iso,
            cfg,
            symbols=pending_syms,
            clock=active_clock,
            write=True,
            snapshot_store=snapshot_store,
            projection_report=day_proj,
        )
        pending_recheck["rechecked_days"].append(pending_day_iso)
        pending_recheck["rechecked_symbol_days"] += len(day_results)
        pending_recheck["outcomes_by_date"][pending_day_iso] = {r.symbol: r.outcome for r in day_results}
        pending_recheck["official_markets_by_date"][pending_day_iso] = {
            r.symbol: r.official_market for r in day_results
        }
        for r in day_results:
            pr_counts[r.outcome] = pr_counts.get(r.outcome, 0) + 1
        pr_proj["projected_symbol_days"] += int(day_proj.get("projected_symbol_days") or 0)
        pr_proj["updated_snapshot_count"] += int(day_proj.get("updated_snapshot_count") or 0)
        pr_proj["withheld_count"] += len(day_proj.get("withheld") or ())
        pr_proj["withdrawn_count"] += len(day_proj.get("withdrawn") or ())
        for outcome_key, outcome_count in (day_proj.get("skipped_outcome_counts") or {}).items():
            pr_skipped[outcome_key] = pr_skipped.get(outcome_key, 0) + int(outcome_count)
    pending_recheck["outcome_counts"] = dict(sorted(pr_counts.items()))
    pr_proj["skipped_outcome_counts"] = dict(sorted(pr_skipped.items()))
    deferred_symbol_days = max(0, total_pending_candidates - pending_recheck["rechecked_symbol_days"])
    pending_recheck["deferred_symbol_days"] = deferred_symbol_days
    pending_recheck["cap_reached"] = deferred_symbol_days > 0

    return PostCloseIntradayResult(
        status=status,
        session_date=day_iso,
        symbols=tuple(syms),
        backfill=report,
        reconciliation_summary=summary,
        reconciliation_outcomes={r.symbol: r.outcome for r in results},
        projection=projection_report,
        official_daily_status=official_daily_status,
        official_daily_reason=official_daily_reason,
        reconcile_config_hash=cfg.config_hash,
        store_root=str(store.root),
        official_root=str(official_daily_root),
        reconciliation_official_markets={r.symbol: r.official_market for r in results},
        pending_recheck=pending_recheck,
    )
