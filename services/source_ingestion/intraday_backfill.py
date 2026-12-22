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
from decimal import Decimal, DecimalException
import math
from pathlib import Path, PurePosixPath
import re
import stat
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
    PRICE_FIELDS as _RECONCILE_PRICE_FIELDS,
    QUARANTINE_OUTCOMES,
    OfficialDaily,
    OfficialDailyUnavailableError,
    OfficialRow as _ReconcileOfficialRow,
    ReconcileError,
    _OfficialSelection,
    _bare as _reconcile_bare_symbol,
    _collect_market_claims as _reconcile_collect_market_claims,
    _dec as _reconcile_dec,
    _discover_daily_bars_case_variants as _reconcile_discover_daily_bars_case_variants,
    _parse_official_ts as _reconcile_parse_official_ts,
    _parse_ts as _reconcile_parse_ts,
    _read_daily_bars_range as _reconcile_read_daily_bars_range,
    _read_resolution_entries as _reconcile_read_resolution_entries,
    _resolve_official_row as _reconcile_resolve_official_row,
    is_rejudgement_eligible as _reconcile_is_rejudgement_eligible,
    load_config as load_reconcile_config,
    pass_rate_summary,
    reconcile_day,
    record_path,
    rejudge_quarantined_symbol_day,
    volume_basis as _reconcile_volume_basis,
)
from .security_listing import bare_symbol as _listing_bare_symbol
from .intraday_store import (
    COMPLETE_STATUSES,
    DATASET as _STORE_DATASET,
    DEFAULT_MAX_VERIFIED_MANIFEST_BYTES,
    DEFAULT_MAX_VERIFIED_SHARD_COMPRESSED_BYTES,
    DEFAULT_MAX_VERIFIED_SHARD_DECOMPRESSED_BYTES,
    DiskBudgetExhausted,
    IntradayStore,
    IntradayStoreError,
    MANIFEST_SCHEMA as _STORE_MANIFEST_SCHEMA,
    QUARANTINE_DIR as _STORE_QUARANTINE_DIR,
    STATUS_ACCEPTED,
    STATUS_NON_TRADING_DAY,
    STATUS_PROVIDER_EMPTY,
    STATUS_QUARANTINED,
    _canonical as _store_canonical,
    _safe_date as _store_safe_date,
    _safe_symbol as _store_safe_symbol,
    _sha256 as _store_sha256,
)
from .market_data_storage import daily_price_reader_mode

DEFAULT_UNIVERSE_SIZE = 200
DEFAULT_HISTORY_DAYS = 730  # two years, rolling
DEFAULT_PENDING_RECHECK_TRADING_DAYS = 5
MAX_PENDING_RECHECK_TRADING_DAYS = 10
DEFAULT_PENDING_RECHECK_MAX_SYMBOL_DAYS = DEFAULT_UNIVERSE_SIZE  # 200
MAX_PENDING_RECHECK_SYMBOL_DAYS = DEFAULT_UNIVERSE_SIZE  # 200
MAX_CONSECUTIVE_FETCH_ERRORS = 5
_HEX_SHA256_CHARS = frozenset("0123456789abcdef")
_MAX_PENDING_MANIFEST_BYTES = DEFAULT_MAX_VERIFIED_MANIFEST_BYTES
_MAX_PENDING_SHARD_COMPRESSED_BYTES = DEFAULT_MAX_VERIFIED_SHARD_COMPRESSED_BYTES
_MAX_PENDING_SHARD_DECOMPRESSED_BYTES = DEFAULT_MAX_VERIFIED_SHARD_DECOMPRESSED_BYTES
_MAX_PRIOR_DAILY_BARS_FILES = 256
_MAX_PRIOR_DAILY_BARS_ROW_GROUPS = 2048
_PRIOR_DAILY_BARS_V1_RECONCILE_COLUMNS = (
    "market",
    "symbol",
    "trade_date",
    *_RECONCILE_PRICE_FIELDS,
    "volume",
    "content_hash",
)
_PRIOR_DAILY_BARS_V2_RECONCILE_COLUMNS = (
    *_PRIOR_DAILY_BARS_V1_RECONCILE_COLUMNS,
    "available_time",
)
_PRIOR_DAILY_BARS_STRING_COLUMNS = frozenset({"market", "symbol", "trade_date", "content_hash"})
_PRIOR_DAILY_BARS_NUMERIC_COLUMNS = frozenset({*_RECONCILE_PRICE_FIELDS, "volume"})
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


def _is_valid_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_SHA256_CHARS for ch in value)


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _load_trusted_pending_manifest(
    store: IntradayStore,
    day_iso: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Load and validate a prior-day manifest for identity, shape, integrity, and safe writability.

    Returns ``(manifest, None)`` for a trusted manifest, ``(None, None)`` when no manifest
    file exists for ``day_iso``, or ``(None, reason)`` when the manifest cannot be trusted.
    Checking every sibling entry ensures a later ``IntradayStore.quarantine_symbol_day``
    call cannot write a quarantine file and then crash while recomputing the day manifest.
    """
    if store.day_dir(day_iso).is_symlink():
        return None, "unreadable_manifest"
    manifest_path = store.manifest_path(day_iso)
    try:
        st = manifest_path.lstat()
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "unreadable_manifest"
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _MAX_PENDING_MANIFEST_BYTES:
        return None, "unreadable_manifest"
    try:
        manifest = store.read_manifest(day_iso)
    except IntradayStoreError:
        return None, "unreadable_manifest"
    if not isinstance(manifest, dict):
        return None, "invalid_manifest_type"
    if (
        manifest.get("schema_version") != _STORE_MANIFEST_SCHEMA
        or manifest.get("dataset") != _STORE_DATASET
        or manifest.get("session_date") != day_iso
    ):
        return None, "invalid_manifest_identity"
    symbols_map = manifest.get("symbols")
    if not isinstance(symbols_map, dict):
        return None, "invalid_manifest_symbols"
    if not all(isinstance(k, str) and k for k in symbols_map):
        return None, "invalid_manifest_entry"
    total_rows = 0
    hash_payload: dict[str, list[Any]] = {}
    for sym_key, entry in sorted(symbols_map.items()):
        try:
            if _store_safe_symbol(sym_key) != sym_key:
                return None, "invalid_manifest_entry"
        except IntradayStoreError:
            return None, "invalid_manifest_entry"
        if not isinstance(entry, dict):
            return None, "invalid_manifest_entry"
        status = entry.get("status")
        if not isinstance(status, str) or status not in COMPLETE_STATUSES:
            return None, "invalid_manifest_entry"
        row_count = entry.get("row_count")
        if not _is_non_negative_int(row_count):
            return None, "invalid_manifest_entry"
        entry_ch = entry.get("content_hash")
        if entry_ch is not None and not _is_valid_sha256_hex(entry_ch):
            return None, "invalid_manifest_entry"
        total_rows += row_count
        hash_payload[sym_key] = [status, entry_ch]
    symbol_count = manifest.get("symbol_count")
    manifest_row_count = manifest.get("row_count")
    manifest_hash = manifest.get("content_hash")
    if (
        not _is_non_negative_int(symbol_count)
        or symbol_count != len(symbols_map)
        or not _is_non_negative_int(manifest_row_count)
        or manifest_row_count != total_rows
        or not _is_valid_sha256_hex(manifest_hash)
        or manifest_hash != _store_sha256(_store_canonical(hash_payload))
    ):
        return None, "invalid_manifest_integrity"
    return manifest, None


def _classify_pending_manifest_entry(
    store: IntradayStore,
    symbol: str,
    day_iso: str,
    entry: Any,
) -> str:
    """Classify a manifest entry as ``not_pending``, ``inconsistent``, or ``candidate``."""
    if not isinstance(entry, Mapping):
        return "not_pending"
    if entry.get("status") != STATUS_ACCEPTED:
        return "not_pending"
    try:
        safe_sym = _store_safe_symbol(symbol)
        shard_path = store.shard_path(safe_sym, day_iso)
    except IntradayStoreError:
        return "inconsistent"
    q_path = store.quarantine_path(safe_sym, day_iso)
    if q_path.is_symlink():
        return "inconsistent"
    if q_path.exists():
        return "not_pending"
    r_path = record_path(store, safe_sym, day_iso)
    if r_path.is_symlink():
        return "inconsistent"
    if r_path.exists():
        return "not_pending"
    raw_rc = entry.get("row_count")
    if not isinstance(raw_rc, int) or isinstance(raw_rc, bool) or raw_rc <= 0:
        return "inconsistent"
    if entry.get("shard") != shard_path.name:
        return "inconsistent"
    if not _is_valid_sha256_hex(entry.get("shard_sha256")):
        return "inconsistent"
    if not _is_valid_sha256_hex(entry.get("content_hash")):
        return "inconsistent"
    if shard_path.is_symlink() or not shard_path.is_file():
        return "inconsistent"
    try:
        st = shard_path.stat()
    except OSError:
        return "inconsistent"
    if st.st_size <= 0 or st.st_size > _MAX_PENDING_SHARD_COMPRESSED_BYTES:
        return "inconsistent"
    return "candidate"


_PENDING_BAR_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6}0*)?)?"
    r"(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)",
    re.ASCII,
)


def _parse_taipei_session_minute(value: Any, day_iso: str) -> datetime | None:
    """Parse a strict timezone-aware ISO-8601 timestamp on an exact Taipei minute of ``day_iso``."""
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if _PENDING_BAR_TIMESTAMP.fullmatch(value) is None:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None
        taipei_dt = dt.astimezone(TAIPEI_TZ)
        taipei_dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    if taipei_dt.date().isoformat() != day_iso:
        return None
    if taipei_dt.second != 0 or taipei_dt.microsecond != 0:
        return None
    return taipei_dt


def _verify_pending_shard_consistency(
    store: IntradayStore,
    symbol: str,
    day_iso: str,
    entry: Mapping[str, Any],
) -> bool:
    """Verify shard integrity via IntradayStore and validate reconciliation/projection timestamps."""
    rows = store.read_verified_shard_rows(
        symbol,
        day_iso,
        manifest_entry=entry,
        max_compressed_bytes=_MAX_PENDING_SHARD_COMPRESSED_BYTES,
        max_decompressed_bytes=_MAX_PENDING_SHARD_DECOMPRESSED_BYTES,
    )
    if rows is None:
        return False
    prev_start_utc: datetime | None = None
    has_row_fetched_at = False
    for row in rows:
        bar_start = row.get("bar_start")
        start_taipei = _parse_taipei_session_minute(bar_start, day_iso)
        if start_taipei is None:
            return False
        bar_end = row.get("bar_end")
        end_taipei = _parse_taipei_session_minute(bar_end, day_iso)
        if end_taipei is None:
            return False
        start_utc = start_taipei.astimezone(timezone.utc)
        if end_taipei.astimezone(timezone.utc) - start_utc != timedelta(minutes=1):
            return False
        if prev_start_utc is not None and start_utc <= prev_start_utc:
            return False
        prev_start_utc = start_utc
        try:
            fetched_ts = _reconcile_parse_ts(row.get("fetched_at"))
        except OverflowError:
            return False
        if fetched_ts is not None:
            has_row_fetched_at = True
    if not has_row_fetched_at:
        try:
            _reconcile_parse_ts(entry.get("stored_at"))
        except OverflowError:
            return False
    return True


@dataclass(frozen=True)
class _PendingShardTarget:
    symbol: str
    manifest_fingerprint: tuple[Any, ...]
    shard_stat: tuple[int, int, int, int, int]


def _regular_file_stat_key(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _pending_manifest_fingerprint(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        entry.get("status"),
        entry.get("shard"),
        entry.get("row_count"),
        entry.get("shard_sha256"),
        entry.get("content_hash"),
        entry.get("first_bar_start"),
        entry.get("last_bar_start"),
        entry.get("stored_at"),
        entry.get("raw_response_hash"),
    )


def _is_same_pending_target(
    store: IntradayStore,
    day_iso: str,
    live_manifest: Mapping[str, Any],
    target: _PendingShardTarget,
) -> bool:
    symbols_map = live_manifest.get("symbols")
    if not isinstance(symbols_map, Mapping):
        return False
    live_entry = symbols_map.get(target.symbol)
    if _classify_pending_manifest_entry(store, target.symbol, day_iso, live_entry) != "candidate":
        return False
    if _pending_manifest_fingerprint(live_entry) != target.manifest_fingerprint:
        return False
    try:
        shard_path = store.shard_path(target.symbol, day_iso)
    except IntradayStoreError:
        return False
    return _regular_file_stat_key(shard_path) == target.shard_stat


def _is_official_pending_before_shard_read(
    official: OfficialDaily,
    symbol: str,
    day_iso: str,
    cfg: Any,
    now: datetime,
) -> bool:
    safe_sym = _store_safe_symbol(symbol)
    off_rows = official.rows_for(safe_sym, day_iso)
    if not off_rows:
        return day_iso not in official.dates_present
    resolved = _reconcile_resolve_official_row(safe_sym, off_rows)
    if resolved.row is None:
        return False
    if resolved.row.available_at is None or resolved.row.available_at > now:
        return True
    basis = _reconcile_volume_basis(
        resolved.row,
        official.components_for(safe_sym, day_iso),
        cfg,
        now,
        closing_reports=official.closing_reports_for(safe_sym, day_iso),
        requested_symbol=safe_sym,
    )
    return basis.get("status") == "pending"


def _is_isolated_prior_daily_bars_error(exc: Exception) -> bool:
    if isinstance(exc, (ReconcileError, OSError, ValueError, KeyError, TypeError, AttributeError)):
        return True
    return any(
        cls.__module__.startswith("pyarrow") and cls.__name__ == "ArrowException"
        for cls in type(exc).__mro__
    )


def _collect_pending_recheck_targets(
    store: IntradayStore,
    prior_days: Sequence[date],
    *,
    max_symbol_days: int,
) -> tuple[list[tuple[str, list[_PendingShardTarget]]], int, int, dict[str, str]]:
    """Select oldest-first consistent pending symbol-days within ``max_symbol_days``."""
    budget_limit = max(0, int(max_symbol_days))
    verifications_used = 0
    selected: list[tuple[str, list[_PendingShardTarget]]] = []
    total_candidates = 0
    skipped_inconsistent = 0
    skipped_untrusted_manifests: dict[str, str] = {}
    for day in prior_days:
        day_iso = day.isoformat()
        manifest, untrusted_reason = _load_trusted_pending_manifest(store, day_iso)
        if untrusted_reason is not None:
            skipped_untrusted_manifests[day_iso] = untrusted_reason
            continue
        if manifest is None:
            continue
        symbols_map = manifest["symbols"]
        day_selected: list[_PendingShardTarget] = []
        for sym in sorted(symbols_map):
            entry = symbols_map[sym]
            kind = _classify_pending_manifest_entry(store, sym, day_iso, entry)
            if kind == "not_pending":
                continue
            if kind == "inconsistent":
                skipped_inconsistent += 1
                continue
            if verifications_used < budget_limit:
                verifications_used += 1
                try:
                    shard_path = store.shard_path(sym, day_iso)
                except IntradayStoreError:
                    skipped_inconsistent += 1
                    continue
                stat_before = _regular_file_stat_key(shard_path)
                if stat_before is None or not _verify_pending_shard_consistency(store, sym, day_iso, entry):
                    skipped_inconsistent += 1
                    continue
                stat_after = _regular_file_stat_key(shard_path)
                if stat_after != stat_before:
                    skipped_inconsistent += 1
                    continue
                total_candidates += 1
                day_selected.append(
                    _PendingShardTarget(
                        symbol=sym,
                        manifest_fingerprint=_pending_manifest_fingerprint(entry),
                        shard_stat=stat_after,
                    )
                )
            else:
                total_candidates += 1
        if day_selected:
            selected.append((day_iso, day_selected))
    return selected, total_candidates, skipped_inconsistent, skipped_untrusted_manifests


def _validate_prior_daily_bars_manifest(
    reader_store: Any, safe_day: str, manifest: Any
) -> dict[Path, tuple[int, int, int, int, int]]:
    """Validate identity, aggregate stats, listed files, and Parquet metadata for a prior ``daily_bars`` manifest."""
    from .daily_bars_store import (
        DAILY_BARS,
        DAILY_BARS_SCHEMA_VERSION,
        DAILY_BARS_SCHEMA_VERSIONS,
        STATUS_ONLY_KIND,
        _require_pyarrow,
    )

    pa, pq = _require_pyarrow()
    if not isinstance(manifest, Mapping):
        raise ReconcileError(f"daily bars manifest for {safe_day} is not a mapping")
    schema_version = manifest.get("schema_version")
    if not isinstance(schema_version, str) or schema_version not in DAILY_BARS_SCHEMA_VERSIONS:
        raise ReconcileError(f"daily bars manifest for {safe_day} has invalid schema_version: {schema_version!r}")
    required_reconcile_cols = (
        _PRIOR_DAILY_BARS_V2_RECONCILE_COLUMNS
        if schema_version == DAILY_BARS_SCHEMA_VERSION
        else _PRIOR_DAILY_BARS_V1_RECONCILE_COLUMNS
    )
    if manifest.get("dataset") != DAILY_BARS.dataset:
        raise ReconcileError(f"daily bars manifest for {safe_day} has invalid dataset: {manifest.get('dataset')!r}")
    if manifest.get("trade_date") != safe_day:
        raise ReconcileError(
            f"daily bars manifest for {safe_day} has mismatched trade_date: {manifest.get('trade_date')!r}"
        )
    if manifest.get("key_fields") != list(DAILY_BARS.key_fields):
        raise ReconcileError(
            f"daily bars manifest for {safe_day} has invalid key_fields: {manifest.get('key_fields')!r}"
        )
    if not _is_positive_int(manifest.get("generation")):
        raise ReconcileError(f"daily bars manifest for {safe_day} has invalid generation")
    if not _is_valid_sha256_hex(manifest.get("content_digest")):
        raise ReconcileError(f"daily bars manifest for {safe_day} has invalid content_digest")
    row_count = manifest.get("row_count")
    symbol_count = manifest.get("symbol_count")
    total_bytes = manifest.get("bytes")
    if (
        not _is_positive_int(row_count)
        or not _is_positive_int(symbol_count)
        or not _is_positive_int(total_bytes)
        or symbol_count > row_count
    ):
        raise ReconcileError(f"daily bars manifest for {safe_day} has invalid aggregate counts")
    columns = manifest.get("columns")
    declared_columns: frozenset[str] | None = None
    if schema_version == DAILY_BARS_SCHEMA_VERSION and columns is None:
        raise ReconcileError(f"daily bars manifest for {safe_day} is missing required v2 columns declaration")
    if columns is not None:
        if (
            not isinstance(columns, list)
            or not columns
            or not all(isinstance(col, str) and bool(col) and col == col.strip() for col in columns)
            or len(set(columns)) != len(columns)
        ):
            raise ReconcileError(f"daily bars manifest for {safe_day} has invalid columns")
        declared_columns = frozenset(columns)
        if any(col not in declared_columns for col in required_reconcile_cols):
            raise ReconcileError(f"daily bars manifest for {safe_day} is missing required reconciliation columns")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise ReconcileError(f"daily bars manifest for {safe_day} has empty or invalid files list")
    if len(files) > _MAX_PRIOR_DAILY_BARS_FILES:
        raise ReconcileError(
            f"daily bars manifest for {safe_day} exceeds file limit ({len(files)} > {_MAX_PRIOR_DAILY_BARS_FILES})"
        )
    seen_paths: set[str] = set()
    file_rows_sum = 0
    file_bytes_sum = 0
    max_distinct_symbols = 0
    total_row_groups = 0
    validated_file_stats: dict[Path, tuple[int, int, int, int, int]] = {}
    for entry in files:
        if not isinstance(entry, Mapping):
            raise ReconcileError(f"daily bars manifest for {safe_day} has non-mapping file entry")
        market = entry.get("market")
        if (
            not isinstance(market, str)
            or not market
            or market != market.strip()
            or "/" in market
            or "\\" in market
            or market in (".", "..")
        ):
            raise ReconcileError(f"daily bars manifest for {safe_day} has invalid file market")
        rel_path = entry.get("path")
        if (
            not isinstance(rel_path, str)
            or not rel_path
            or "\\" in rel_path
            or rel_path.startswith("/")
            or rel_path in seen_paths
        ):
            raise ReconcileError(f"daily bars manifest for {safe_day} has invalid or duplicate file path")
        seen_paths.add(rel_path)
        rel = PurePosixPath(rel_path)
        if (
            len(rel.parts) != 3
            or rel.parts[0] != f"market={market}"
            or rel.parts[1] != f"date={safe_day}"
            or rel.parts[2] in ("", ".", "..")
            or not rel.parts[2].endswith(".parquet")
        ):
            raise ReconcileError(f"daily bars manifest for {safe_day} has out-of-partition file path: {rel_path!r}")
        entry_rows = entry.get("rows")
        entry_bytes = entry.get("bytes")
        if not _is_positive_int(entry_rows) or not _is_positive_int(entry_bytes):
            raise ReconcileError(f"daily bars manifest for {safe_day} has invalid file row/byte counts")
        min_sym = entry.get("min_symbol")
        max_sym = entry.get("max_symbol")
        if (
            not isinstance(min_sym, str)
            or not min_sym
            or not isinstance(max_sym, str)
            or not max_sym
            or min_sym > max_sym
        ):
            raise ReconcileError(f"daily bars manifest for {safe_day} has invalid symbol bounds")
        kind = entry.get("kind")
        if kind is not None and kind != STATUS_ONLY_KIND:
            raise ReconcileError(f"daily bars manifest for {safe_day} has invalid file kind: {kind!r}")
        market_dir = reader_store.bars_dir / rel.parts[0]
        date_dir = market_dir / rel.parts[1]
        entry_path = date_dir / rel.parts[2]
        if market_dir.is_symlink() or date_dir.is_symlink() or entry_path.is_symlink():
            raise ReconcileError(f"daily bars manifest for {safe_day} references symlinked path")
        try:
            st = entry_path.lstat()
        except OSError as exc:
            raise ReconcileError(f"daily bars file missing or unreadable for {safe_day}: {rel_path}") from exc
        if not stat.S_ISREG(st.st_mode) or st.st_size != entry_bytes:
            raise ReconcileError(f"daily bars file size mismatch for {safe_day}: {rel_path}")
        st_key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        pf = pq.ParquetFile(entry_path)
        metadata = pf.metadata
        if _regular_file_stat_key(entry_path) != st_key:
            raise ReconcileError(f"daily bars file changed during metadata check for {safe_day}: {rel_path}")
        if metadata is None or metadata.num_rows != entry_rows or metadata.num_row_groups <= 0:
            raise ReconcileError(f"daily bars Parquet metadata mismatch for {safe_day}: {rel_path}")
        total_row_groups += metadata.num_row_groups
        if total_row_groups > _MAX_PRIOR_DAILY_BARS_ROW_GROUPS:
            raise ReconcileError(
                f"daily bars manifest for {safe_day} exceeds row-group limit "
                f"({total_row_groups} > {_MAX_PRIOR_DAILY_BARS_ROW_GROUPS})"
            )
        schema_names = list(metadata.schema.names)
        schema_names_set = frozenset(schema_names)
        if len(schema_names_set) != len(schema_names):
            raise ReconcileError(f"daily bars Parquet has duplicate column names for {safe_day}: {rel_path}")
        if any(col not in schema_names_set for col in required_reconcile_cols):
            raise ReconcileError(f"daily bars Parquet missing required columns for {safe_day}: {rel_path}")
        if declared_columns is not None and schema_names_set != declared_columns:
            raise ReconcileError(f"daily bars Parquet columns disagree with manifest for {safe_day}: {rel_path}")
        arrow_schema = pf.schema_arrow
        if list(arrow_schema.names) != schema_names:
            raise ReconcileError(f"daily bars Parquet schema structure mismatch for {safe_day}: {rel_path}")
        for col in _PRIOR_DAILY_BARS_STRING_COLUMNS:
            col_type = arrow_schema.field(col).type
            if not (pa.types.is_string(col_type) or pa.types.is_large_string(col_type)):
                raise ReconcileError(f"daily bars Parquet column {col!r} has invalid type for {safe_day}: {rel_path}")
        for col in _PRIOR_DAILY_BARS_NUMERIC_COLUMNS:
            col_type = arrow_schema.field(col).type
            if not (pa.types.is_floating(col_type) or pa.types.is_integer(col_type) or pa.types.is_decimal(col_type)):
                raise ReconcileError(f"daily bars Parquet column {col!r} has invalid type for {safe_day}: {rel_path}")
        if "available_time" in schema_names_set:
            avail_type = arrow_schema.field("available_time").type
            if not (
                pa.types.is_timestamp(avail_type)
                or pa.types.is_string(avail_type)
                or pa.types.is_large_string(avail_type)
            ):
                raise ReconcileError(
                    f"daily bars Parquet column 'available_time' has invalid type for {safe_day}: {rel_path}"
                )
        market_idx = schema_names.index("market")
        symbol_idx = schema_names.index("symbol")
        trade_date_idx = schema_names.index("trade_date")
        close_idx = schema_names.index("close")
        rg_rows_sum = 0
        file_min_sym: str | None = None
        file_max_sym: str | None = None
        for rg_idx in range(metadata.num_row_groups):
            rg = metadata.row_group(rg_idx)
            rg_rows = rg.num_rows
            if rg_rows <= 0:
                raise ReconcileError(f"daily bars Parquet has empty row group for {safe_day}: {rel_path}")
            rg_rows_sum += rg_rows
            mkt_stats = rg.column(market_idx).statistics
            if (
                mkt_stats is None
                or not mkt_stats.has_null_count
                or mkt_stats.null_count != 0
                or not mkt_stats.has_min_max
                or mkt_stats.min != market
                or mkt_stats.max != market
            ):
                raise ReconcileError(f"daily bars Parquet market stats mismatch for {safe_day}: {rel_path}")
            date_stats = rg.column(trade_date_idx).statistics
            if (
                date_stats is None
                or not date_stats.has_null_count
                or date_stats.null_count != 0
                or not date_stats.has_min_max
                or date_stats.min != safe_day
                or date_stats.max != safe_day
            ):
                raise ReconcileError(f"daily bars Parquet trade_date stats mismatch for {safe_day}: {rel_path}")
            sym_stats = rg.column(symbol_idx).statistics
            if (
                sym_stats is None
                or not sym_stats.has_null_count
                or sym_stats.null_count != 0
                or not sym_stats.has_min_max
                or not isinstance(sym_stats.min, str)
                or not isinstance(sym_stats.max, str)
                or not sym_stats.min
                or not sym_stats.max
                or sym_stats.min > sym_stats.max
            ):
                raise ReconcileError(f"daily bars Parquet symbol stats invalid for {safe_day}: {rel_path}")
            if file_min_sym is None or sym_stats.min < file_min_sym:
                file_min_sym = sym_stats.min
            if file_max_sym is None or sym_stats.max > file_max_sym:
                file_max_sym = sym_stats.max
            close_stats = rg.column(close_idx).statistics
            if close_stats is None or not close_stats.has_null_count:
                raise ReconcileError(f"daily bars Parquet close stats missing for {safe_day}: {rel_path}")
            if kind == STATUS_ONLY_KIND:
                if close_stats.null_count != rg_rows or close_stats.has_min_max:
                    raise ReconcileError(
                        f"daily bars Parquet status_only close stats mismatch for {safe_day}: {rel_path}"
                    )
            else:
                if (
                    close_stats.null_count != 0
                    or not close_stats.has_min_max
                    or isinstance(close_stats.min, bool)
                    or isinstance(close_stats.max, bool)
                    or not isinstance(close_stats.min, (int, float))
                    or not isinstance(close_stats.max, (int, float))
                    or not math.isfinite(close_stats.min)
                    or not math.isfinite(close_stats.max)
                ):
                    raise ReconcileError(f"daily bars Parquet price close stats mismatch for {safe_day}: {rel_path}")
        if rg_rows_sum != entry_rows:
            raise ReconcileError(f"daily bars Parquet row-group count mismatch for {safe_day}: {rel_path}")
        if file_min_sym != min_sym or file_max_sym != max_sym:
            raise ReconcileError(f"daily bars Parquet symbol bounds mismatch for {safe_day}: {rel_path}")
        validated_file_stats[entry_path] = st_key
        file_rows_sum += entry_rows
        file_bytes_sum += entry_bytes
        max_distinct_symbols += 1 if min_sym == max_sym else entry_rows
    if file_rows_sum != row_count or file_bytes_sum != total_bytes or symbol_count > max_distinct_symbols:
        raise ReconcileError(f"daily bars manifest for {safe_day} disagrees with file aggregates")
    return validated_file_stats


def _load_daily_bars_single_day(
    reader_store: Any,
    day_iso: str,
    req_symbols: Sequence[str],
    available_dates: frozenset[str],
    *,
    symbol_forms_fn: Callable[[str], list[str]],
    max_symbols: int,
    daily_bars_error_cls: type[Exception],
    validate_manifest: bool = False,
    isolate_numeric_errors: bool = False,
    isolate_decode_errors: bool = False,
) -> tuple[list[_ReconcileOfficialRow], bool, int]:
    """Load one day from an already-initialized ``DailyBarsReader`` with ``_from_daily_bars`` semantics."""
    safe_day = _store_safe_date(day_iso)
    if safe_day not in available_dates:
        return [], False, 0
    canonical_forms = {form for sym in req_symbols for form in symbol_forms_fn(sym)}
    bare_targets = frozenset(_reconcile_bare_symbol(s) for s in req_symbols)
    rows: list[_ReconcileOfficialRow] = []
    skipped = 0
    m_path: Path | None = None
    m_stat_key: tuple[int, int, int, int, int] | None = None
    validated_file_stats: dict[Path, tuple[int, int, int, int, int]] = {}
    try:
        if validate_manifest:
            m_path = reader_store.manifest_dir / f"date={safe_day}.json"
            try:
                m_stat = m_path.lstat()
            except OSError as exc:
                raise ReconcileError(f"daily bars manifest unreadable for {safe_day}") from exc
            if (
                not stat.S_ISREG(m_stat.st_mode)
                or m_stat.st_size <= 0
                or m_stat.st_size > _MAX_PENDING_MANIFEST_BYTES
            ):
                raise ReconcileError(f"daily bars manifest invalid file or size for {safe_day}")
            m_stat_key = (m_stat.st_dev, m_stat.st_ino, m_stat.st_size, m_stat.st_mtime_ns, m_stat.st_ctime_ns)
        manifest = reader_store._manifest(safe_day)
        if validate_manifest:
            validated_file_stats = _validate_prior_daily_bars_manifest(reader_store, safe_day, manifest)
        manifests = {safe_day: manifest}
        digest = manifest.get("content_digest")
        if canonical_forms:
            extra_variants = _reconcile_discover_daily_bars_case_variants(
                reader_store, [safe_day], manifests, bare_targets, canonical_forms
            )
            names = sorted(canonical_forms | extra_variants)
        else:
            names = sorted(canonical_forms)
        for i in range(0, len(names), max_symbols):
            try:
                batch_bars = _reconcile_read_daily_bars_range(
                    reader_store, names[i:i + max_symbols], safe_day, safe_day
                )
            except OverflowError as exc:
                if isolate_decode_errors:
                    raise ReconcileError(f"daily bars row decoding overflow for {safe_day}: {exc}") from exc
                raise
            for _sym, bars in batch_bars.items():
                for bar in bars:
                    day = bar["trade_date"]
                    vals = [_reconcile_dec(bar.get(k)) for k in (*_RECONCILE_PRICE_FIELDS, "volume")]
                    if any(v is None for v in vals):
                        skipped += 1
                        continue
                    try:
                        vals = [v.quantize(Decimal(1)) if v == v.to_integral_value() else v for v in vals]
                    except DecimalException as exc:
                        if isolate_numeric_errors:
                            raise ReconcileError(f"daily bars numeric conversion failed for {safe_day}: {exc}") from exc
                        raise
                    if day not in manifests:
                        raise ReconcileError(f"unexpected daily bars date during reconciliation: {day}")
                    ident = f"{bar['market']}|{bar['symbol']}|{day}|{bar.get('content_hash')}"
                    claims = _reconcile_collect_market_claims(
                        symbols=(bar["symbol"],), markets=(bar.get("market"),)
                    )
                    raw_avail = bar.get("available_time")
                    avail = (
                        _reconcile_parse_official_ts(day)
                        if raw_avail is None
                        else _reconcile_parse_official_ts(raw_avail)
                    )
                    rows.append(
                        _ReconcileOfficialRow(
                            _listing_bare_symbol(bar["symbol"]).upper(),
                            day,
                            *vals,
                            avail,
                            {
                                "reader": "daily_bars",
                                "path": f"{reader_store.bars_dir.name}/{reader_store.manifest_dir.name}/date={day}.json",
                                "line": None,
                                "line_sha256": _store_sha256(ident),
                                "content_digest": digest,
                                "source_id": None,
                            },
                            claims[0] if len(claims) == 1 else None,
                            market_claims=claims,
                        )
                    )
        if reader_store._manifest(safe_day) != manifest:
            raise ReconcileError(f"daily bars changed during reconciliation for {safe_day}")
        if validate_manifest:
            if m_path is None or _regular_file_stat_key(m_path) != m_stat_key:
                raise ReconcileError(f"daily bars manifest changed during reconciliation for {safe_day}")
            for file_path, expected_st in validated_file_stats.items():
                if _regular_file_stat_key(file_path) != expected_st:
                    raise ReconcileError(f"daily bars file changed during reconciliation for {safe_day}")
    except daily_bars_error_cls as exc:
        raise ReconcileError(f"daily bars read refused: {exc}") from exc
    return rows, True, skipped


def _open_daily_bars_reader(official_daily_root: str | Path) -> tuple[Path, Any]:
    from .daily_bars_reader import DailyBarsReader
    from .daily_bars_store import DAILY_BARS

    base = Path(official_daily_root)
    if (
        base.name == "tw_price_daily"
        and base.parent.name == "normalized"
        and not (base / DAILY_BARS.dataset).is_dir()
    ):
        base = base.parent.parent
    if not (base / DAILY_BARS.dataset).is_dir():
        raise OfficialDailyUnavailableError(
            f"governed daily bars directory missing: {base / DAILY_BARS.dataset}"
        )
    return base, DailyBarsReader(base)


def _load_official_daily_batch(
    official_daily_root: str | Path,
    *,
    session_date: str,
    session_symbols: Sequence[str],
    pending_targets: Sequence[tuple[str, Sequence[_PendingShardTarget]]],
) -> tuple[OfficialDaily, dict[str, str]]:
    """Load official rows for ``session_date`` and ``pending_targets`` without repeating full scans."""
    if not pending_targets:
        return (
            OfficialDaily.from_snapshot(
                official_daily_root,
                session_date=session_date,
                symbols=session_symbols,
            ),
            {},
        )
    reader = daily_price_reader_mode()
    pending_requests: list[tuple[str, list[str]]] = [
        (req_day, [t.symbol for t in req_targets]) for req_day, req_targets in pending_targets
    ]
    day_requests: list[tuple[str, Sequence[str]]] = [(session_date, session_symbols), *pending_requests]
    union_selection = _OfficialSelection(
        frozenset(_store_safe_date(d) for d, _ in day_requests),
        frozenset(_reconcile_bare_symbol(s) for _, batch in day_requests for s in batch),
    )
    if reader == "run_files":
        return (
            OfficialDaily._read_snapshot(
                official_daily_root,
                reader="run_files",
                selection=union_selection,
            ),
            {},
        )
    if reader == "daily_bars":
        from .daily_bars_reader import MAX_SYMBOLS, symbol_forms
        from .daily_bars_store import DailyBarsError

        snapshot_root, reader_store = _open_daily_bars_reader(official_daily_root)
        try:
            try:
                all_dates = frozenset(reader_store.trade_dates())
            except DailyBarsError as exc:
                raise ReconcileError(f"daily bars read refused: {exc}") from exc
            if not all_dates:
                raise OfficialDailyUnavailableError(f"daily bars hold no trading day under {snapshot_root}")
            cur_rows, cur_present, cur_skipped = _load_daily_bars_single_day(
                reader_store,
                session_date,
                session_symbols,
                all_dates,
                symbol_forms_fn=symbol_forms,
                max_symbols=MAX_SYMBOLS,
                daily_bars_error_cls=DailyBarsError,
            )
            merged_rows: list[_ReconcileOfficialRow] = list(cur_rows)
            merged_dates: set[str] = {_store_safe_date(session_date)} if cur_present else set()
            total_skipped = cur_skipped
            valid_days = {_store_safe_date(session_date)}
            valid_symbols = {_reconcile_bare_symbol(s) for s in session_symbols}
            skipped_official_error_days: dict[str, str] = {}
            for req_day, req_syms in pending_requests:
                try:
                    p_rows, p_present, p_skipped = _load_daily_bars_single_day(
                        reader_store,
                        req_day,
                        req_syms,
                        all_dates,
                        symbol_forms_fn=symbol_forms,
                        max_symbols=MAX_SYMBOLS,
                        daily_bars_error_cls=DailyBarsError,
                        validate_manifest=True,
                        isolate_numeric_errors=True,
                        isolate_decode_errors=True,
                    )
                except OfficialDailyUnavailableError:
                    skipped_official_error_days[req_day] = "official_daily_unavailable"
                    continue
                except Exception as exc:
                    if _is_isolated_prior_daily_bars_error(exc):
                        skipped_official_error_days[req_day] = "official_daily_read_error"
                        continue
                    raise
                merged_rows.extend(p_rows)
                if p_present:
                    merged_dates.add(_store_safe_date(req_day))
                total_skipped += p_skipped
                valid_days.add(_store_safe_date(req_day))
                valid_symbols.update(_reconcile_bare_symbol(s) for s in req_syms)
        finally:
            pool = getattr(reader_store, "_pool", None)
            if pool is not None:
                pool.shutdown(wait=True)
        valid_selection = _OfficialSelection(frozenset(valid_days), frozenset(valid_symbols))
        components = OfficialDaily._load_components(snapshot_root, valid_selection)
        closing_reports = OfficialDaily._load_closing_reports(snapshot_root, valid_selection)
        official = OfficialDaily(merged_rows, merged_dates, components, closing_reports)
        official.skipped_without_volume = total_skipped
        return official, skipped_official_error_days
    return (
        OfficialDaily.from_snapshot(
            official_daily_root,
            reader=reader,
            session_date=session_date,
            symbols=session_symbols,
        ),
        {},
    )


def _collect_rejudgement_targets(
    store: IntradayStore,
    since_date: str,
    up_to_date: str,
    *,
    max_symbol_days: int,
) -> list[tuple[str, str]]:
    """Bounded discovery of eligible unresolved quarantines not yet re-judged."""
    import json

    q_root = store.root / _STORE_QUARANTINE_DIR
    if not q_root.is_dir() or max_symbol_days <= 0:
        return []
    targets: list[tuple[str, str]] = []
    for day_dir in sorted(q_root.iterdir()):
        if not day_dir.is_dir() or day_dir.is_symlink():
            continue
        day_iso = day_dir.name
        try:
            if _store_safe_date(day_iso) != day_iso:
                continue
        except IntradayStoreError:
            continue
        if day_iso < since_date or day_iso > up_to_date:
            continue
        for qfile in sorted(day_dir.glob("*.json")):
            if qfile.is_symlink() or not qfile.is_file():
                continue
            sym = qfile.stem
            try:
                qrec = json.loads(qfile.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            eligible, _ = _reconcile_is_rejudgement_eligible(qrec, effective_from=since_date)
            if not eligible:
                continue
            q_at = qrec.get("quarantined_at")
            if any(e.get("quarantined_at") == q_at for e in _reconcile_read_resolution_entries(store, sym, day_iso)):
                continue
            targets.append((day_iso, sym))
            if len(targets) >= max_symbol_days:
                return targets
    return targets


def _load_official_for_rejudgement(
    official_daily_root: str | Path,
    targets: Sequence[tuple[str, str]],
) -> tuple[OfficialDaily, dict[str, str]]:
    """Bounded read of official + closing-report rows ONLY for ``targets`` ``(day, symbol)``."""
    by_day: dict[str, list[str]] = {}
    for d, s in targets:
        by_day.setdefault(d, []).append(s)
    ordered = sorted(by_day.items())
    first_day, first_syms = ordered[0]
    rest = [(d, [_PendingShardTarget(symbol=s, manifest_fingerprint=(), shard_stat=(0, 0, 0, 0, 0)) for s in syms])
            for d, syms in ordered[1:]]
    return _load_official_daily_batch(
        official_daily_root,
        session_date=first_day,
        session_symbols=first_syms,
        pending_targets=rest,
    )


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
        "skipped_untrusted_manifest_days": {},
        "skipped_official_error_days": {},
        "candidate_symbol_days": 0,
        "rechecked_symbol_days": 0,
        "skipped_inconsistent_symbol_days": 0,
        "skipped_state_changed_symbol_days": 0,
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
    basis_rejudgement: dict[str, Any] = field(default_factory=dict)

    def compact_outcome(self) -> dict[str, Any]:
        """Bounded, secret-free summary for connector fetch state and IngestBatch metadata."""
        rec = self.reconciliation_summary
        proj = self.projection
        pr = self.pending_recheck or {}
        pr_proj = pr.get("projection") or {}
        out: dict[str, Any] = {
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
                "skipped_untrusted_manifest_days": dict(pr.get("skipped_untrusted_manifest_days") or {}),
                "skipped_official_error_days": dict(pr.get("skipped_official_error_days") or {}),
                "rechecked_symbol_days": int(pr.get("rechecked_symbol_days") or 0),
                "skipped_inconsistent_symbol_days": int(pr.get("skipped_inconsistent_symbol_days") or 0),
                "skipped_state_changed_symbol_days": int(pr.get("skipped_state_changed_symbol_days") or 0),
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
        if self.basis_rejudgement:
            out["basis_rejudgement"] = dict(self.basis_rejudgement)
        return out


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

    prior_days = _prior_governed_trading_days(
        session_day,
        lookback_trading_days=effective_pending_lookback_days,
        gate=gate,
    )
    pending_targets, total_pending_candidates, skipped_inconsistent, skipped_untrusted_manifests = (
        _collect_pending_recheck_targets(
            store,
            prior_days,
            max_symbol_days=effective_pending_max_symbol_days,
        )
    )

    cfg = load_reconcile_config(reconcile_config_path)
    official_daily_status = "available"
    official_daily_reason: str | None = None
    skipped_official_error_days: dict[str, str] = {}
    try:
        official, skipped_official_error_days = _load_official_daily_batch(
            official_daily_root,
            session_date=day_iso,
            session_symbols=syms,
            pending_targets=pending_targets,
        )
    except OfficialDailyUnavailableError as exc:
        official = OfficialDaily(rows=(), dates_present=())
        official_daily_status = "unavailable"
        official_daily_reason = str(exc)

    projection_report: dict[str, Any] = {}
    with store.day_reconcile_lock(day_iso):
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

    pending_recheck = _empty_pending_recheck(
        lookback_trading_days=effective_pending_lookback_days,
        max_symbol_days=effective_pending_max_symbol_days,
        scanned_days=[d.isoformat() for d in prior_days],
    )
    pending_recheck["skipped_untrusted_manifest_days"] = dict(skipped_untrusted_manifests)
    pending_recheck["skipped_official_error_days"] = dict(skipped_official_error_days)
    pending_recheck["candidate_symbol_days"] = total_pending_candidates
    pending_recheck["skipped_inconsistent_symbol_days"] = skipped_inconsistent
    selected_symbol_days = sum(len(targets) for _, targets in pending_targets)
    skipped_state_changed = 0
    pr_counts: dict[str, int] = {}
    pr_skipped: dict[str, int] = {}
    pr_proj = pending_recheck["projection"]
    for pending_day_iso, pending_day_targets in pending_targets:
        if pending_day_iso in skipped_official_error_days:
            continue
        manifest_path = store.manifest_path(pending_day_iso)
        manifest_stat: tuple[int, int, int, int, int] | None = None
        live_manifest: dict[str, Any] | None = None
        day_results: list[Any] = []
        for idx, target in enumerate(pending_day_targets):
            symbol_now = active_clock()
            write_recheck = not _is_official_pending_before_shard_read(
                official, target.symbol, pending_day_iso, cfg, symbol_now
            )
            sym_proj: dict[str, Any] = {}
            with store.day_reconcile_lock(pending_day_iso):
                cur_manifest_stat = _regular_file_stat_key(manifest_path)
                if live_manifest is None or cur_manifest_stat != manifest_stat:
                    live_manifest, live_untrusted = _load_trusted_pending_manifest(store, pending_day_iso)
                    manifest_stat = cur_manifest_stat
                    if live_untrusted is not None:
                        pending_recheck["skipped_untrusted_manifest_days"][pending_day_iso] = live_untrusted
                        break
                    if live_manifest is None:
                        skipped_state_changed += len(pending_day_targets) - idx
                        break
                if not _is_same_pending_target(store, pending_day_iso, live_manifest, target):
                    skipped_state_changed += 1
                    continue
                sym_results = reconcile_day(
                    store,
                    official,
                    pending_day_iso,
                    cfg,
                    symbols=[target.symbol],
                    clock=lambda _now=symbol_now: _now,
                    write=write_recheck,
                    snapshot_store=snapshot_store if write_recheck else None,
                    projection_report=sym_proj,
                )
            day_results.extend(sym_results)
            if write_recheck:
                pr_proj["projected_symbol_days"] += int(sym_proj.get("projected_symbol_days") or 0)
                pr_proj["updated_snapshot_count"] += int(sym_proj.get("updated_snapshot_count") or 0)
                pr_proj["withheld_count"] += len(sym_proj.get("withheld") or ())
                pr_proj["withdrawn_count"] += len(sym_proj.get("withdrawn") or ())
                for outcome_key, outcome_count in (sym_proj.get("skipped_outcome_counts") or {}).items():
                    pr_skipped[outcome_key] = pr_skipped.get(outcome_key, 0) + int(outcome_count)
            elif snapshot_store is not None:
                for r in sym_results:
                    if r.outcome != OUTCOME_PASS:
                        pr_skipped[r.outcome] = pr_skipped.get(r.outcome, 0) + 1
        if not day_results:
            continue
        pending_recheck["rechecked_days"].append(pending_day_iso)
        pending_recheck["rechecked_symbol_days"] += len(day_results)
        pending_recheck["outcomes_by_date"][pending_day_iso] = {r.symbol: r.outcome for r in day_results}
        pending_recheck["official_markets_by_date"][pending_day_iso] = {
            r.symbol: r.official_market for r in day_results
        }
        for r in day_results:
            pr_counts[r.outcome] = pr_counts.get(r.outcome, 0) + 1
    pending_recheck["skipped_state_changed_symbol_days"] = skipped_state_changed
    pending_recheck["outcome_counts"] = dict(sorted(pr_counts.items()))
    pr_proj["skipped_outcome_counts"] = dict(sorted(pr_skipped.items()))
    deferred_symbol_days = max(0, total_pending_candidates - selected_symbol_days)
    pending_recheck["deferred_symbol_days"] = deferred_symbol_days
    pending_recheck["cap_reached"] = deferred_symbol_days > 0

    basis_rejudgement: dict[str, Any] = {}
    if cfg.uses_closing_report_basis(day_iso) and effective_pending_max_symbol_days > 0:
        rj_targets = _collect_rejudgement_targets(
            store,
            cfg.volume_basis_effective_from or "2026-12-15",
            day_iso,
            max_symbol_days=effective_pending_max_symbol_days,
        )
        if rj_targets:
            rj_counts: dict[str, int] = {}
            rj_skipped_error_days: dict[str, str] = {}
            try:
                rj_official, rj_skipped_error_days = _load_official_for_rejudgement(
                    official_daily_root, rj_targets
                )
            except OfficialDailyUnavailableError:
                rj_official = OfficialDaily(rows=(), dates_present=())
                rj_skipped_error_days = {d: "official_daily_unavailable" for d, _ in rj_targets}
            rj_rejudged = 0
            for rj_day, rj_sym in rj_targets:
                if rj_day in rj_skipped_error_days:
                    continue
                with store.day_reconcile_lock(rj_day):
                    rj_res = rejudge_quarantined_symbol_day(
                        store,
                        rj_official,
                        rj_sym,
                        rj_day,
                        cfg,
                        clock=active_clock,
                        write=True,
                        snapshot_store=snapshot_store,
                    )
                rj_rejudged += 1
                rj_counts[rj_res.outcome] = rj_counts.get(rj_res.outcome, 0) + 1
            basis_rejudgement = {
                "candidate_symbol_days": len(rj_targets),
                "rejudged_symbol_days": rj_rejudged,
                "outcome_counts": dict(sorted(rj_counts.items())),
                "skipped_official_error_days": dict(rj_skipped_error_days),
            }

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
        basis_rejudgement=basis_rejudgement,
    )
