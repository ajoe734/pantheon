"""One-time and resumable FinMind broker-branch backfill (TaiwanStockTradingDailyReport).

Walks governed sessions (weekdays outside calendar coverage) over a two-year window (or a bounded date sub-window), fetches each date's
SponsorPro storage-object parquet body through the bulk parquet adapter, aggregates per
(date, symbol, branch) inside pyarrow, ranks the top-20 buy and top-20 sell branches by net
quantity for every symbol, and writes compact records into the governed ``keyed/tw_broker_top``
dataset (SOURCE-BROKER-TWO-YEAR-BACKFILL-HOSTED-20261127).

* Resumable: ``backfill_state.json`` records completed dates and session counts; completed
  dates whose keyed partition exists (or confirmed empty holiday dates) are never refetched.
* Throttled: default 1 request per 1.5s (<=2400/h) vs. the 6000/h SponsorYear cap, with optional
  per-dispatch ``--max-requests`` and ``--max-wall-seconds`` bounds so no run holds the dev
  environment lease longer than the stated limit.
* Cap-enforced: stops immediately with ``status="cap_exceeded"`` if the per-session byte/row cap
  (6 MB / 120,000 rows) or two-year total byte/row cap (3.0 GB / 60,000,000 rows) or plan hourly
  request cap (6,000/h) would be exceeded.
* No token -> records a ``credential_unavailable`` reason and fetches nothing.
* FinMind data is licence ``vendor_research`` and not redistributable. Nothing
  here writes to ``normalized/tw_price_daily`` or a side directory.

Daily whole-market run: ``run_whole_market_session`` defaults to resumable per-symbol requests on the
current plan. SponsorPro storage_objects is opt-in via FINMIND_BROKER_STORAGE_OBJECTS_ENABLED=true.
Both modes write the same compact keyed rows. The two-year bulk backfill remains a separate disabled lane.

Usage::

    python -m services.source_ingestion.finmind_broker_backfill --output-dir ROOT
    python -m services.source_ingestion.finmind_broker_backfill daily --market-data-root ROOT --trade-date D
    python -m services.source_ingestion.finmind_broker_backfill verify --market-data-root ROOT
"""

from __future__ import annotations

import argparse
import builtins
import gzip
import json
import os
import re
import shutil
import sys
import time
import traceback
import zlib
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .chip_publication_schedule import governed_chip_session_day
from .connectors.finmind_taiwan import (
    latest_published_broker_session,
    FINMIND_BROKER_REPORT_DATASET,
    FinMindCredentialError,
    FinMindFetchError,
    FinMindLiveFetcher,
    FinMindQuotaError,
    FinMindTransientError,
    broker_stored_row_error,
    sanitize_finmind_message,
    _broker_absent,
    _broker_symbol,
    parse_strict_finmind_broker_date,
    _broker_wrapper_clean,
    broker_envelope_conflicts,
    broker_stated_date_conflicts,
    broker_payload_rows,
    validate_broker_row_identity,
    _quota_pause_until,
    FinMindTaiwanBrokerDailyReportAdapter,
)

BACKFILL_YEARS = 2
DEFAULT_MIN_INTERVAL_SECONDS = 1.5
STATE_SCHEMA = "finmind_broker_backfill_state.v2"
FINMIND_PLAN_HOURLY_CAP = 6000
BACKFILL_HOURLY_SELF_LIMIT = 2400
BACKFILL_MAX_SESSION_BYTES = 6_000_000
BACKFILL_MAX_SESSION_ROWS = 120_000
BACKFILL_MAX_TOTAL_BYTES = 3_000_000_000
BACKFILL_MAX_TOTAL_ROWS = 60_000_000
BACKFILL_DEFAULT_MAX_REQUESTS = 180
BACKFILL_DEFAULT_MAX_WALL_SECONDS = 2100.0
BACKFILL_MIN_COVERAGE_SESSIONS = 480
BACKFILL_COVERAGE_SCHEMA = "finmind_broker_two_year_coverage_proof.v1"

PARQUET_MAGIC = b"PAR1"
PYARROW_REQUIREMENTS = "services/source_ingestion/requirements.txt"


class ParquetDependencyError(RuntimeError):
    pass


def require_pyarrow() -> Any:
    """Import pyarrow.parquet or raise with install instructions (before any fetch)."""
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ParquetDependencyError(
            f"pyarrow is required for FinMind parquet decoding; "
            f"pip install -r {PYARROW_REQUIREMENTS}"
        ) from exc
    return pq


def decode_parquet_bytes(raw: bytes) -> list[dict[str, Any]]:
    import io

    return require_pyarrow().read_table(io.BytesIO(raw)).to_pylist()


def weekdays(start: date, end: date) -> Iterable[date]:
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


def session_days(start: date, end: date) -> Iterable[date]:
    """Governed sessions: calendar closures skipped, makeup Saturdays kept; weekdays outside coverage."""
    day = start
    while day <= end:
        if governed_chip_session_day(day):
            yield day
        day += timedelta(days=1)


_GUARD_CODE_CACHE: dict[str, Any] = {}


def _load_bounded_runtime_market_open_guard_code() -> Any:
    """Compile the single bounded_runtime_market_open_guard GUARD_PY block from deploy_nonprod_vm.sh."""
    raw_func = os.environ.get("PANTHEON_MARKET_OPEN_GUARD_FUNC", "").strip()
    if not raw_func:
        script_path = Path(__file__).resolve().parents[2] / "scripts" / "deploy_nonprod_vm.sh"
        raw_func = script_path.read_text(encoding="utf-8")
    cached = _GUARD_CODE_CACHE.get(raw_func)
    if cached is not None:
        return cached
    marker_start = "bounded_runtime_market_open_guard"
    idx = raw_func.find(marker_start)
    search_text = raw_func[idx:] if idx >= 0 else raw_func
    m = re.search(r"<<'GUARD_PY'\n(.*?)\nGUARD_PY", search_text, re.DOTALL)
    if not m:
        raise RuntimeError("bounded_runtime_market_open_guard GUARD_PY block not found")
    code = compile(m.group(1), "<deploy_nonprod_vm.sh:bounded_runtime_market_open_guard>", "exec")
    _GUARD_CODE_CACHE[raw_func] = code
    return code


def invoke_bounded_runtime_market_open_guard(
    *,
    elapsed_seconds: float = 0.0,
    lookahead_seconds: float = 0.0,
    initial_refresh_now: str = "",
) -> str | None:
    """Reuse bounded_runtime_market_open_guard (no second time rule)."""
    code = _load_bounded_runtime_market_open_guard_code()
    current_raw = os.environ.get("PANTHEON_REFRESH_NOW", "").strip()
    restore_raw: str | None = None
    unset_on_restore = False
    offset = (elapsed_seconds + lookahead_seconds) if (current_raw and current_raw == initial_refresh_now) else lookahead_seconds
    if offset > 0:
        base_dt = datetime.fromisoformat(current_raw.replace("Z", "+00:00")).astimezone(timezone.utc) if current_raw else datetime.now(timezone.utc)
        restore_raw = current_raw if current_raw else None
        unset_on_restore = not bool(current_raw)
        os.environ["PANTHEON_REFRESH_NOW"] = (base_dt + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")
    printed: list[str] = []

    def _capture_print(*args: Any, **_kwargs: Any) -> None:
        printed.append(" ".join(str(a) for a in args))

    ns: dict[str, Any] = {
        "__builtins__": {**builtins.__dict__, "print": _capture_print},
        "__name__": "__main__",
    }
    exit_code = 1
    try:
        exec(code, ns, ns)
    except SystemExit as exc:
        exit_code = 0 if exc.code in (0, None) else int(exc.code)
    finally:
        if restore_raw is not None:
            os.environ["PANTHEON_REFRESH_NOW"] = restore_raw
        elif unset_on_restore:
            os.environ.pop("PANTHEON_REFRESH_NOW", None)
    if exit_code == 0:
        return printed[-1].strip() if printed else "market_open_0055z"
    return None


@dataclass
class BackfillResult:
    status: str = "ok"  # ok | not_run | credential_unavailable | dependency_unavailable | quota_exhausted | partial | cap_exceeded | failed
    reason: str | None = None
    completed: list[str] = field(default_factory=list)
    skipped_completed: list[str] = field(default_factory=list)
    empty_dates: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    requests_made: int = 0
    top_records: int = 0
    detail_records: int = 0
    bytes_written: int = 0
    total_stored_sessions: int = 0
    total_stored_rows: int = 0
    total_stored_bytes: int = 0
    max_total_bytes: int = BACKFILL_MAX_TOTAL_BYTES
    max_total_rows: int = BACKFILL_MAX_TOTAL_ROWS
    max_session_bytes: int = BACKFILL_MAX_SESSION_BYTES
    max_session_rows: int = BACKFILL_MAX_SESSION_ROWS
    plan_hourly_cap: int = FINMIND_PLAN_HOURLY_CAP
    remaining_dates_count: int = 0
    stopped_reason: str | None = None
    session_symbol_counts: dict[str, int] = field(default_factory=dict)
    window_start: str = ""
    window_end: str = ""
    branch_detail_written: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "completed_count": len(self.completed),
            "skipped_completed_count": len(self.skipped_completed),
            "empty_dates": self.empty_dates,
            "failed": self.failed,
            "requests_made": self.requests_made,
            "plan_hourly_cap": self.plan_hourly_cap,
            "top_records": self.top_records,
            "detail_records": self.detail_records,
            "branch_detail_written": self.branch_detail_written,
            "bytes_written": self.bytes_written,
            "total_stored_sessions": self.total_stored_sessions,
            "total_stored_rows": self.total_stored_rows,
            "total_stored_bytes": self.total_stored_bytes,
            "max_total_bytes": self.max_total_bytes,
            "max_total_rows": self.max_total_rows,
            "max_session_bytes": self.max_session_bytes,
            "max_session_rows": self.max_session_rows,
            "remaining_dates_count": self.remaining_dates_count,
            "stopped_reason": self.stopped_reason,
            "session_symbol_counts": self.session_symbol_counts,
        }


def _load_state(path: Path) -> tuple[set[str], set[str], dict[str, dict[str, Any]]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return set(), set(), {}
    if not isinstance(data, dict):
        return set(), set(), {}
    completed = {str(d) for d in data.get("completed_dates", []) if d}
    empty = {str(d) for d in data.get("empty_dates", []) if d}
    raw_sessions = data.get("sessions")
    sessions = {
        str(k): dict(v)
        for k, v in (raw_sessions.items() if isinstance(raw_sessions, dict) else ())
        if isinstance(v, Mapping)
    }
    return completed, empty, sessions


def _save_state(
    path: Path,
    completed: set[str],
    empty_dates: set[str] | None = None,
    sessions: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload: dict[str, Any] = {
        "schema": STATE_SCHEMA,
        "dataset": "tw_broker_top",
        "source_dataset": FINMIND_BROKER_REPORT_DATASET,
        "completed_dates": sorted(completed),
        "empty_dates": sorted(empty_dates or ()),
        "sessions": {k: dict(sessions[k]) for k in sorted(sessions or {})},
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _store_partition_totals(store: Any) -> dict[str, tuple[int, int]]:
    totals: dict[str, tuple[int, int]] = {}
    for part in store.partitions():
        try:
            manifest = store.read_manifest(part) or {}
        except Exception:  # noqa: BLE001
            continue
        totals[part] = (int(manifest.get("row_count") or 0), int(manifest.get("bytes") or 0))
    return totals


def run_backfill(
    *,
    output_dir: Path | str | None = None,
    market_data_root: Path | str | None = None,
    start: date,
    end: date,
    fetcher: FinMindLiveFetcher | None = None,
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    max_rank: int = 20,
    max_requests: int | None = None,
    max_wall_seconds: float | None = None,
    max_total_bytes: int = BACKFILL_MAX_TOTAL_BYTES,
    max_total_rows: int = BACKFILL_MAX_TOTAL_ROWS,
    max_session_bytes: int = BACKFILL_MAX_SESSION_BYTES,
    max_session_rows: int = BACKFILL_MAX_SESSION_ROWS,
    run_id: str = "",
    market_open_guard: Callable[[], str | None] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> BackfillResult:
    from .daily_bars_store import DailyBudgetError, KeyedDatasetError

    target_root = Path(market_data_root if market_data_root is not None else (output_dir or "."))
    result = BackfillResult(
        max_total_bytes=max_total_bytes,
        max_total_rows=max_total_rows,
        max_session_bytes=max_session_bytes,
        max_session_rows=max_session_rows,
        window_start=start.isoformat(),
        window_end=end.isoformat(),
    )
    initial_refresh_now = os.environ.get("PANTHEON_REFRESH_NOW", "").strip()

    def _check_market_open(elapsed: float = 0.0, lookahead: float = 0.0) -> str | None:
        if market_open_guard is not None:
            return market_open_guard()
        return invoke_bounded_runtime_market_open_guard(
            elapsed_seconds=elapsed, lookahead_seconds=lookahead, initial_refresh_now=initial_refresh_now
        )

    def _bound_throttle_wait(wait: float, elapsed: float) -> float:
        bounded = min(wait, max(0.0, max_wall_seconds - elapsed)) if max_wall_seconds is not None else wait
        if bounded > 0.0 and market_open_guard is None and _check_market_open(elapsed, bounded):
            lo, hi = 0.0, bounded
            for _ in range(30):
                mid = (lo + hi) / 2.0
                lo, hi = (lo, mid) if _check_market_open(elapsed, mid) else (mid, hi)
            rounded = round(hi, 3)
            bounded = rounded if (0.0 < rounded <= bounded and _check_market_open(elapsed, rounded)) else hi
        return max(0.0, bounded)

    guard_reason = _check_market_open(0.0)
    if guard_reason:
        result.status = "not_run"
        result.reason = guard_reason
        result.stopped_reason = "market_open_0055z"
        return result

    fetcher = fetcher or FinMindLiveFetcher()
    cred = fetcher.credential_status()
    if not cred.get("available"):
        result.status = "credential_unavailable"
        result.reason = f"missing credential at {cred.get('secret_ref_id')}"
        return result
    try:
        require_pyarrow()  # fail before spending any provider quota
    except ParquetDependencyError as exc:
        result.status, result.reason = "dependency_unavailable", str(exc)
        return result

    token_getter = getattr(fetcher, "resolve_token", None)
    token = token_getter() if callable(token_getter) else None

    if max_requests is not None and max_requests > FINMIND_PLAN_HOURLY_CAP:
        result.status = "cap_exceeded"
        result.reason = f"max_requests {max_requests} exceeds plan_hourly_cap {FINMIND_PLAN_HOURLY_CAP}"
        result.stopped_reason = result.reason
        return result
    if min_interval_seconds > 0 and (3600.0 / min_interval_seconds) > FINMIND_PLAN_HOURLY_CAP:
        result.status = "cap_exceeded"
        result.reason = (
            f"request rate {3600.0 / min_interval_seconds:.1f}/h exceeds plan_hourly_cap {FINMIND_PLAN_HOURLY_CAP}"
        )
        result.stopped_reason = result.reason
        return result

    target_root.mkdir(parents=True, exist_ok=True)
    store = _broker_top_store(target_root)
    if store is None:
        result.status = "failed"
        result.reason = "keyed tw_broker_top declaration missing"
        return result

    state_path = target_root / "backfill_state.json"
    completed, empty_set, sessions_state = _load_state(state_path)
    partition_stats = _store_partition_totals(store)
    running_total_rows = sum(r for r, _ in partition_stats.values())
    running_total_bytes = sum(b for _, b in partition_stats.values())

    if running_total_bytes > max_total_bytes or running_total_rows > max_total_rows:
        result.status = "cap_exceeded"
        result.reason = (
            f"existing store exceeds cap before run: bytes={running_total_bytes}/{max_total_bytes} "
            f"rows={running_total_rows}/{max_total_rows}"
        )
        result.stopped_reason = result.reason
        result.total_stored_sessions = len(partition_stats)
        result.total_stored_rows = running_total_rows
        result.total_stored_bytes = running_total_bytes
        return result

    report = FinMindTaiwanBrokerDailyReportAdapter(max_rank=max_rank)
    last_request: float | None = None
    run_started = clock()

    for day in session_days(start, end):
        day_s = day.isoformat()
        if broker_trade_date_error(day_s, now()):
            continue  # not yet published: no request, no record, stays remaining
        store.restore(day_s)
        if day_s in completed:
            # Skipped without refetching only for an empty holiday or a partition that still proves the day.
            if (day_s in empty_set and day_s not in partition_stats) or (
                    day_s in partition_stats and _backfill_partition_problem(store, day_s, sessions_state.get(day_s)) is None):
                result.skipped_completed.append(day_s)
                if day_s in sessions_state:
                    result.session_symbol_counts[day_s] = int(
                        sessions_state[day_s].get("symbols_with_both_sides")
                        or sessions_state[day_s].get("symbols")
                        or 0
                    )
                continue
            completed.discard(day_s)

        if day_s not in completed and day_s in partition_stats:
            prior_receipt = read_whole_market_receipt(target_root, day_s)
            if prior_receipt and prior_receipt.get("status") == "complete":
                readback = _whole_market_readback(store, day_s, None)
                if (
                    readback["coverage"]["partition_verified"]
                    and readback["coverage"]["single_sided_count"] == 0
                    and readback["coverage"]["identity_conflict_count"] == 0
                    and readback["coverage"]["symbols_with_both_sides"] >= MIN_STORED_SYMBOLS
                    and _backfill_partition_problem(store, day_s, sessions_state.get(day_s)) is None
                ):
                    p_rows, p_bytes = partition_stats[day_s]
                    both_cnt = int(readback["coverage"]["symbols_with_both_sides"])
                    sessions_state[day_s] = {
                        "symbols": int(readback["stored_symbol_count"]),
                        "symbols_with_both_sides": both_cnt,
                        "rows": p_rows,
                        "bytes_compressed": p_bytes,
                    }
                    completed.add(day_s)
                    _save_state(state_path, completed, empty_set, sessions_state)
                    result.skipped_completed.append(day_s)
                    result.session_symbol_counts[day_s] = both_cnt
                    continue

        if max_requests is not None and result.requests_made >= max_requests:
            result.stopped_reason = "max_requests_reached"
            break
        elapsed = max(0.0, clock() - run_started)
        if max_wall_seconds is not None and elapsed >= max_wall_seconds:
            result.stopped_reason = "max_wall_seconds_reached"
            break
        guard_reason = _check_market_open(elapsed)
        if guard_reason:
            result.reason = guard_reason
            result.stopped_reason = "market_open_0055z"
            if not result.completed and result.requests_made == 0:
                result.status = "not_run"
            break

        if last_request is not None:
            wait = min_interval_seconds - (clock() - last_request)
            if wait > 0:
                bounded_wait = _bound_throttle_wait(wait, elapsed)
                if bounded_wait > 0:
                    sleep(bounded_wait)
                post_wait_elapsed = max(0.0, clock() - run_started, elapsed + bounded_wait)
                guard_reason = _check_market_open(post_wait_elapsed)
                if guard_reason:
                    result.reason = guard_reason
                    result.stopped_reason = "market_open_0055z"
                    if not result.completed and result.requests_made == 0:
                        result.status = "not_run"
                    break
                if max_wall_seconds is not None and post_wait_elapsed >= max_wall_seconds:
                    result.stopped_reason = "max_wall_seconds_reached"
                    break
        last_request = clock()
        counted = False
        try:
            raw, meta = fetcher.fetch_storage_objects_raw(FINMIND_BROKER_REPORT_DATASET, day_s)
            result.requests_made += 1
            counted = True
            if raw[:4] == PARQUET_MAGIC:
                try:
                    agg = aggregate_branch_rows(raw, expected_trade_date=day_s)
                except Exception as exc:  # corrupt/truncated body: fail this day only
                    raise FinMindFetchError(
                        f"parquet decode failed: {type(exc).__name__}"
                    ) from exc
            else:
                # Non-parquet body: JSON application error/quota/credential raises;
                # an empty-data response is a no-data day; anything else is unexpected.
                payload, _ = fetcher.parse_json_payload(raw, dict(meta))
                if broker_payload_rows(payload) != () or broker_envelope_conflicts(payload, trade_date=day_s):
                    raise FinMindFetchError("unexpected non-parquet storage_objects body")
                agg = []
        except FinMindCredentialError as exc:
            result.requests_made += int(not counted and bool(getattr(exc, "request_sent", False)))
            result.status, result.reason = "credential_unavailable", type(exc).__name__
            break
        except FinMindQuotaError as exc:
            result.requests_made += int(not counted and bool(getattr(exc, "request_sent", False)))
            result.status, result.reason = "quota_exhausted", type(exc).__name__
            break
        except (FinMindFetchError, OSError, ImportError) as exc:
            # A request that left the process is counted even when it failed, so max_requests bounds real calls.
            # A bare OSError (TLS failure while reading) cannot say whether it was sent, so it counts.
            result.requests_made += int(not counted and bool(getattr(exc, "request_sent", isinstance(exc, OSError))))
            result.failed[day_s] = _safe_reason(exc, token)[:200]
            result.status = "partial"
            _emit_safe_traceback(day_s, token)
            continue

        previously_stored = day_s in partition_stats or bool(sessions_state.get(day_s, {}).get("rows"))
        if not agg:
            if previously_stored:
                result.failed[day_s] = "provider returned no rows for a session that was stored before"
                result.status = "partial"
                continue
            # Holiday / no data: mark done so it is not refetched.
            result.empty_dates.append(day_s)
            empty_set.add(day_s)
            completed.add(day_s)
            _save_state(state_path, completed, empty_set, sessions_state)
            continue

        by_symbol: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        invalid_row = False
        for row in agg:
            # Every row must itself prove the requested day; nothing is relabelled.
            ident = validate_broker_row_identity(row, expected_trade_date=day_s)
            if ident is None:
                invalid_row = True
                break
            by_symbol[ident[1]].append(row)
        if invalid_row:
            result.failed[day_s] = "whole-day body row failed identity validation"
            result.status = "partial"
            continue

        available_time = datetime.now(timezone.utc).isoformat()
        day_run_id = run_id or f"broker-backfill-{day_s}"
        compact_records: list[dict[str, Any]] = []
        per_symbol_sides: dict[str, set[str]] = defaultdict(set)
        for sym, sym_rows in sorted(by_symbol.items()):
            top_rows = report.top_rows_from_payload(
                sym_rows, symbol=sym, trade_date=day_s, available_time=available_time
            )
            for rec in report.compact_keyed_records(top_rows, run_id=day_run_id):
                rec["metadata"]["dataset"] = "tw_broker_top"
                rec["metadata"]["event_time"] = day_s
                nrow = rec["metadata"]["normalized_row"]
                per_symbol_sides[nrow["symbol"]].add(nrow["side"])
                compact_records.append(rec)

        old_rows, old_bytes = partition_stats.get(day_s, (0, 0))
        projected_rows = running_total_rows - old_rows + len(compact_records)
        if len(compact_records) > max_session_rows:
            result.status = "cap_exceeded"
            result.reason = f"session_rows_cap_exceeded on {day_s}: {len(compact_records)} > {max_session_rows}"
            result.stopped_reason = result.reason
            break
        if projected_rows > max_total_rows:
            result.status = "cap_exceeded"
            result.reason = f"total_rows_cap_exceeded on {day_s}: {projected_rows} > {max_total_rows}"
            result.stopped_reason = result.reason
            break

        other_rows, other_bytes = running_total_rows - old_rows, running_total_bytes - old_bytes
        declared = store.declaration
        byte_limit = min(x for x in (declared.day_budget_bytes, max_session_bytes, max_total_bytes - other_bytes)
                         if x is not None)
        # The writer refuses before its manifest swap, so a refused write leaves the old generation in place.
        store.row_limit = min(max_session_rows, max_total_rows - other_rows)
        store.declaration = replace(declared, day_budget_bytes=byte_limit)
        try:
            store.write_records(compact_records, ingest_run_id=day_run_id)
        except _BrokerRowsCapExceeded as exc:
            result.status = "cap_exceeded"
            if exc.rows > max_session_rows:
                result.reason = f"session_rows_cap_exceeded on {day_s}: {exc.rows} > {max_session_rows}"
            else:
                result.reason = f"total_rows_cap_exceeded on {day_s}: {other_rows + exc.rows} > {max_total_rows}"
            result.stopped_reason = result.reason
            break
        except DailyBudgetError as exc:
            result.status = "cap_exceeded"
            if exc.size > max_session_bytes:
                result.reason = f"session_bytes_cap_exceeded on {day_s}: {exc.size} > {max_session_bytes}"
            elif other_bytes + exc.size > max_total_bytes:
                result.reason = f"total_bytes_cap_exceeded on {day_s}: {other_bytes + exc.size} > {max_total_bytes}"
            else:
                result.reason = f"day_budget_exceeded on {day_s}: {_safe_reason(exc, token)}"
            result.stopped_reason = result.reason
            break
        except (KeyedDatasetError, OSError) as exc:
            result.failed[day_s] = _safe_reason(exc, token)[:200]
            result.status = "partial"
            _emit_safe_traceback(day_s, token)
            continue
        finally:
            store.row_limit, store.declaration = None, declared

        manifest = store.read_manifest(day_s) or {}
        part_bytes = int(manifest.get("bytes") or 0)
        part_rows = int(manifest.get("row_count") or len(compact_records))
        projected_rows, projected_bytes = other_rows + part_rows, other_bytes + part_bytes

        problem = _backfill_partition_problem(store, day_s, sessions_state.get(day_s))
        if problem:
            result.failed[day_s] = f"stored partition is not complete: {problem}"
            result.status = "partial"
            partition_stats[day_s] = (part_rows, part_bytes)
            running_total_rows, running_total_bytes = projected_rows, projected_bytes
            completed.discard(day_s)
            _save_state(state_path, completed, empty_set, sessions_state)
            continue
        store.release_damaged(day_s)

        partition_stats[day_s] = (part_rows, part_bytes)
        running_total_rows = projected_rows
        running_total_bytes = projected_bytes
        both_sides_count = sum(1 for sides in per_symbol_sides.values() if sides == {"buy", "sell"})
        sessions_state[day_s] = {
            "symbols": len(per_symbol_sides),
            "symbols_with_both_sides": both_sides_count,
            "rows": part_rows,
            "bytes_compressed": part_bytes,
        }
        empty_set.discard(day_s)
        completed.add(day_s)
        _save_state(state_path, completed, empty_set, sessions_state)
        result.completed.append(day_s)
        result.top_records += len(compact_records)
        result.bytes_written += part_bytes
        result.session_symbol_counts[day_s] = both_sides_count or len(per_symbol_sides)

    if result.failed and result.status == "ok":
        result.status = "partial"
    result.remaining_dates_count = sum(1 for d in session_days(start, end) if d.isoformat() not in completed)
    result.total_stored_sessions = len(partition_stats)
    result.total_stored_rows = running_total_rows
    result.total_stored_bytes = running_total_bytes
    return result


# ---------------------------------------------------------------------------------------------
# SOURCE-BROKER-WHOLE-MARKET-DAILY-20261127: the daily whole-market run.
#
# One SponsorPro whole-day parquet request per published session (the same storage_objects call and
# parquet decode as the backfill above), aggregated per (symbol, branch) inside pyarrow, ranked into
# the top 20 buy and top 20 sell branches by net quantity for EVERY symbol in the file, and written
# as compact records into keyed/tw_broker_top. tw_broker_branch_detail is not written by the daily
# run (decision in the task evidence: every branch x symbol is ~10x the top-20 rows with no reader).
# The source evidence store receives nothing per row; the run writes one receipt with counts.
# ---------------------------------------------------------------------------------------------
WHOLE_MARKET_CONNECTOR_ID = "tw-finmind-broker-daily-report"
WHOLE_MARKET_RECEIPT_SCHEMA = "finmind_broker_whole_market_receipt.v1"
WHOLE_MARKET_RECEIPT_DIR = ("receipts", "tw_broker_whole_market")
# Requests per run: one storage_objects call (parquet body). The plan cap is 6,000/h (SponsorYear);
# the shared KBar self-limit already leaves 25 % headroom, so this run's 1 request stays far inside it.
WHOLE_MARKET_REQUESTS_PER_RUN = 1
FINMIND_PLAN_HOURLY_CAP = 6000
# Coverage gate: the expected set is the 4-digit share codes (TWSE and TPEx ordinary shares) that
# traded that session in daily_bars (volume > 0). The run is complete only when at most this share
# of them is missing from the stored partition and at least MIN_STORED_SYMBOLS symbols are stored.
COVERAGE_MAX_MISSING_RATIO = 0.02
MIN_STORED_SYMBOLS = 1000
RECEIPT_MAX_BYTES = 16384
RECEIPT_RETENTION_SESSIONS = 750  # same as keyed tw_broker_top retention; older receipts are pruned
_SHARE_CODE_RE = re.compile(r"^[0-9]{4}$")

# Run statuses. Only "complete" (or "already_complete") is fresh. ``fallback_required`` tells the
# caller to keep the per-symbol path for the active symbols and to tell the coordinator.
REFUSAL_STATUSES = frozenset({"credential_unavailable", "dependency_unavailable", "provider_refused", "no_data"})


def _receipt_dir(root: Path) -> Path:
    return root.joinpath(*WHOLE_MARKET_RECEIPT_DIR)


def _receipt_path(root: Path, trade_date: str) -> Path:
    return _receipt_dir(root) / f"date={trade_date}.json"


def read_whole_market_receipt(root: str | Path, trade_date: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_receipt_path(Path(root), trade_date).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_receipt(root: Path, receipt: Mapping[str, Any]) -> Path:
    path = _receipt_path(root, str(receipt["trade_date"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    raw = json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(raw) > RECEIPT_MAX_BYTES:
        raise ValueError("broker receipt exceeds 16 KiB cap")
    tmp.write_bytes(raw)
    tmp.replace(path)
    # Bounded: one receipt per session, pruned past the keyed retention.
    receipts = sorted(_receipt_dir(root).glob("date=*.json"))
    for stale in receipts[: max(0, len(receipts) - RECEIPT_RETENTION_SESSIONS)]:
        stale.unlink(missing_ok=True)
    return path


def traded_share_symbols(root: str | Path, trade_date: str) -> set[str] | None:
    """Share codes that traded ``trade_date`` according to daily_bars (volume > 0), or None when the
    governed daily bars hold no such day. daily_bars only stores symbols of the governed listing."""
    from .daily_bars_store import STATUS_ONLY_KIND, DailyBarsStore

    store = DailyBarsStore(Path(root))
    manifest = store.read_manifest(trade_date)
    if not manifest:
        return None
    pq = require_pyarrow()
    out: set[str] = set()
    for entry in manifest.get("files", ()):
        if entry.get("kind") == STATUS_ONLY_KIND:
            continue
        table = pq.read_table(store.bars_dir / entry["path"], columns=["symbol", "volume"])
        for sym, vol in zip(table["symbol"].to_pylist(), table["volume"].to_pylist()):
            code = str(sym or "").strip().upper().split(".", 1)[0]
            if vol and float(vol) > 0 and _SHARE_CODE_RE.match(code):
                out.add(code)
    return out


def aggregate_branch_rows(raw: bytes, *, expected_trade_date: str | None = None) -> list[dict[str, Any]]:
    """Decode a whole-day parquet body and sum it per (date, symbol, branch) inside pyarrow, so the
    1-2 M price-level rows of a session never become Python dicts. Each output row keeps the count
    of price levels it summarised."""
    import io

    expected_day: str | None = None
    if expected_trade_date is not None:
        expected_day = parse_strict_finmind_broker_date(expected_trade_date)
        if expected_day is None:
            raise FinMindFetchError(f"whole-day parquet invalid expected_trade_date: {expected_trade_date!r}")
    pq = require_pyarrow()
    if pq is None:
        decoded = decode_parquet_bytes(raw)
        for row in decoded:
            if validate_broker_row_identity(row, expected_trade_date=expected_day) is None:
                raise FinMindFetchError(f"whole-day parquet contains invalid/conflicting/off-date row: {row!r}")
        return decoded
    import pyarrow as pa  # type: ignore[import-not-found]
    import pyarrow.compute as pc  # type: ignore[import-not-found]

    table = pq.read_table(io.BytesIO(raw))
    names = set(table.column_names)

    def pick(*cands: str) -> str | None:
        return next((c for c in cands if c in names), None)

    sym_col = pick("stock_id", "data_id")
    date_col = pick("date")
    broker_col = pick("securities_trader")
    broker_id_col = pick("securities_trader_id")
    buy_col, sell_col = pick("buy"), pick("sell")
    if not sym_col or not date_col or not (broker_col or broker_id_col) or not buy_col or not sell_col:
        raise FinMindFetchError(f"whole-day parquet lacks required columns: {sorted(names)[:12]}")
    if table.num_rows == 0:
        return []
    if "raw_row" in names:  # aggregation drops the column, so its errors and identity are judged first
        for row in table.filter(pc.is_valid(table["raw_row"])).to_pylist():
            if validate_broker_row_identity(row, expected_trade_date=expected_day) is None:
                raise FinMindFetchError(f"whole-day parquet contains invalid/conflicting nested row: {row!r}")
    date_cols = [c for c in ("date", "mdate", "trade_date", "Date") if c in names]
    sym_cols = [c for c in ("stock_id", "data_id", "symbol", "stock_code") if c in names]
    all_parsed_dates: set[str] = set()
    for dc in date_cols:
        col_str = table[dc].cast(pa.string())
        if dc == date_col and col_str.null_count > 0:
            raise FinMindFetchError(f"whole-day parquet has null value in {dc!r}")
        for val in pc.unique(col_str).to_pylist():
            if val is None or not str(val).strip():
                if dc == date_col:
                    raise FinMindFetchError(f"whole-day parquet has blank value in {dc!r}")
                continue
            parsed = parse_strict_finmind_broker_date(val)
            if parsed is None:
                raise FinMindFetchError(f"whole-day parquet invalid date {val!r} in column {dc!r}")
            if expected_day is not None and parsed != expected_day:
                raise FinMindFetchError(
                    f"whole-day parquet date {parsed!r} in column {dc!r} != expected {expected_day!r}"
                )
            all_parsed_dates.add(parsed)
    if len(all_parsed_dates) != 1:
        raise FinMindFetchError(
            f"whole-day parquet has missing or conflicting dates: {sorted(all_parsed_dates)!r}"
        )
    canonical_date = next(iter(all_parsed_dates))
    for name in names - set(date_cols) - {"raw_row"}:  # aggregation drops these; the readback would read them
        column = table[name].drop_null()
        try:
            values = pc.unique(column).to_pylist()
        except pa.ArrowException:
            values = column.to_pylist()
        bad = broker_stated_date_conflicts([{name: value} for value in values], canonical_date)
        if bad:
            raise FinMindFetchError(f"whole-day parquet dates {bad} in {name!r} != {canonical_date!r}")
    for name in ("status", "msg", "error", "errors", "data", "results", "items"):
        if name not in names or table[name].null_count == table.num_rows:
            continue
        try:  # aggregation drops the column; a nested one has no unique() and is never a clean row
            clean = all(_broker_wrapper_clean({name: v}) for v in pc.unique(table[name]).to_pylist())
        except pa.ArrowException:
            clean = False
        if not clean:
            raise FinMindFetchError(f"whole-day parquet rows carry an error or container column {name!r}")
    for name in sym_cols:
        for val in pc.unique(table[name]).to_pylist():
            val = val.decode("utf-8", "replace") if isinstance(val, bytes) else val
            if not _broker_absent(val) and _broker_symbol(val) is None:
                raise FinMindFetchError(f"whole-day parquet has invalid symbol {val!r} in {name!r}")
    primary_sym_str = table[sym_col].cast(pa.string())
    if primary_sym_str.null_count > 0:
        raise FinMindFetchError(f"whole-day parquet has null value in {sym_col!r}")
    for val in pc.unique(primary_sym_str).to_pylist():
        if val is None or _broker_symbol(val) is None:
            raise FinMindFetchError(f"whole-day parquet has blank symbol in {sym_col!r}")
    if len(sym_cols) > 1:
        sym_pairs = pa.table({c: table[c].cast(pa.string()) for c in sym_cols}).group_by(sym_cols).aggregate([])
        pair_cols = [sym_pairs[c].to_pylist() for c in sym_cols]
        for tup in zip(*pair_cols):
            distinct = {_broker_symbol(v) for v in tup if not _broker_absent(v)}
            if len(distinct) != 1 or None in distinct:
                raise FinMindFetchError(
                    f"whole-day parquet has conflicting symbol aliases across {sym_cols!r}: {dict(zip(sym_cols, tup))!r}"
                )
    keys = [c for c in (date_col, sym_col, broker_id_col, broker_col) if c]
    cols = {c: table[c].cast(pa.string()) for c in keys}
    cols["buy"] = table[buy_col].cast(pa.int64())
    cols["sell"] = table[sell_col].cast(pa.int64())
    slim = pa.table(cols)
    grouped = slim.group_by(keys).aggregate([("buy", "sum"), ("sell", "sum"), ("buy", "count")])
    out_cols = {name: grouped[name].to_pylist() for name in grouped.column_names}
    n = grouped.num_rows
    return [
        {
            "date": canonical_date,
            "stock_id": out_cols[sym_col][i],
            "securities_trader_id": out_cols[broker_id_col][i] if broker_id_col else "",
            "securities_trader": out_cols[broker_col][i] if broker_col else out_cols[broker_id_col][i],
            "buy": out_cols["buy_sum"][i] or 0,
            "sell": out_cols["sell_sum"][i] or 0,
            "price_levels": out_cols["buy_count"][i] or 0,
        }
        for i in range(n)
    ]


def _safe_reason(exc: BaseException, token: str | None) -> str:
    return sanitize_finmind_message(f"{type(exc).__name__}: {exc}", token)


def _emit_safe_traceback(day_s: str, token: str | None) -> None:
    tb = traceback.format_exc()
    if token:
        tb = tb.replace(token, "***")
    print(f"[finmind_broker_backfill] session {day_s} failed:\n{tb.rstrip()}", file=sys.stderr, flush=True)


def _broker_record_broken(record: Mapping[str, Any], trade_date: str) -> bool:
    return (record.get("dataset") not in (None, "tw_broker_top")
            or broker_stored_row_error(record, trade_date) is not None)


def _record_symbols(store: Any, record: Mapping[str, Any]) -> set[str]:
    """The bare stock codes of a record's key and id; they differ when either was altered."""
    keyed = store.key_of(record)
    named = str(record.get("source_id") or "").split(":")
    values = ([keyed[0][0]] if keyed is not None else []) + named[1:2]
    return {symbol for symbol in map(_broker_symbol, values) if symbol}


def _identity_conflicts(store: Any, trade_date: str) -> set[str]:
    """Symbols whose persisted rows contradict their own id, connector or dates; they are fetched again."""
    out: set[str] = set()
    for record in store.records(trade_date):
        if _broker_record_broken(record, trade_date):
            out |= _record_symbols(store, record)
    return out


# A partition that no longer reads strictly is kept here until its replacement verifies (one copy per session).
DAMAGED_DIR = "_damaged"


class _BrokerRowsCapExceeded(Exception):
    def __init__(self, rows: int) -> None:
        super().__init__(f"merged partition would hold {rows} rows")
        self.rows = rows


def _broker_store_class() -> type:
    """The keyed ``tw_broker_top`` store of every reader and writer here.

    Reads verify the manifest's own partition and report a corrupt body as unreadable. The keyed writer keeps a
    stored row whose ``normalized_row`` is unchanged, so a broken id, connector or date would survive every
    refetch: while writing, broken rows of the symbols being written are dropped. A partition that no longer
    reads is recovered only when the recovered rows reproduce its content digest; otherwise its files are copied
    aside before a new generation is published in the usual atomic step."""
    from .daily_bars_store import KeyedDatasetError, KeyedDatasetStore, _sha

    class _BrokerStore(KeyedDatasetStore):
        incoming: set[str] | None = None
        incoming_keys: set[tuple[str, ...]] = frozenset()
        row_limit: int | None = None

        def verify_partition(self, partition):
            check = super().verify_partition(partition)
            if check["verified"] and self.read_manifest(partition).get("partition") != partition:
                return {"partition": partition, "verified": False, "reason": "manifest_partition_mismatch",
                        "keys": set()}
            return check

        def _write_partition(self, partition, incoming):
            self.incoming = set().union(*(_record_symbols(self, item) for item in incoming.values()))
            self.incoming_keys = set(incoming)
            try:
                return super()._write_partition(partition, incoming)
            finally:
                self.incoming = None

        def _strict(self, manifest):
            try:
                return super()._read_partition(manifest)
            except (zlib.error, EOFError) as exc:
                raise KeyedDatasetError(f"tw_broker_top partition body is corrupt: {type(exc).__name__}") from exc

        def _recover(self, manifest):
            """The committed rows of a damaged partition, only if they reproduce its content digest."""
            rows: dict = {}
            try:
                for entry in manifest.get("files", ()):
                    with gzip.open(self.base / entry["path"], "rt", encoding="utf-8") as handle:
                        for line in handle:
                            if line.strip():
                                item = json.loads(line)
                                item["_hash"] = self.content_hash(item)
                                rows[self.key_of(item)[0]] = item
            except (OSError, EOFError, ValueError, TypeError, zlib.error):
                return None
            digest = _sha(sorted([list(k), v["_hash"]] for k, v in rows.items()))
            return rows if digest == manifest.get("content_digest") else None

        def _keep_damaged(self, manifest):
            target = self.base / DAMAGED_DIR / f"date={manifest.get('partition')}"
            if target.exists():
                return  # the first damaged generation is the one worth keeping
            for entry in manifest.get("files", ()):
                source = self.base / str(entry.get("path") or "")
                if source.is_file():
                    target.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target / source.name)
                    (target / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")

        def _read_partition(self, manifest):
            if self.incoming is None:
                return self._strict(manifest)
            try:
                held = self._strict(manifest)
            except (KeyedDatasetError, OSError, ValueError):
                held = self._recover(manifest)
                if held is None:
                    self._keep_damaged(manifest)
                    held = {}
                manifest["content_digest"] = None  # always publish a fresh, readable generation
            bad = [key for key, item in held.items()
                   if _broker_record_broken(item, str(manifest.get("partition")))
                   and _record_symbols(self, item) & self.incoming]
            for key in bad:
                del held[key]
            if bad:
                manifest["content_digest"] = None  # the key set and hashes may end up as before
            if self.row_limit is not None and len(set(held) | self.incoming_keys) > self.row_limit:
                raise _BrokerRowsCapExceeded(len(set(held) | self.incoming_keys))
            return held

        def restore(self, partition):
            """Republish a damaged partition whose committed rows are all still recoverable (no request)."""
            try:
                manifest = self.read_manifest(partition)
            except KeyedDatasetError:
                return
            if manifest is None or manifest.get("partition") != partition or self.verify_partition(partition)["verified"]:
                return
            held = self._recover(manifest)
            if held:
                self.write_records([{k: v for k, v in item.items() if k != "_hash"} for item in held.values()],
                                   ingest_run_id="restore")

        def release_damaged(self, partition):
            """Drop the kept copy once its replacement is proven complete."""
            shutil.rmtree(self.base / DAMAGED_DIR / f"date={partition}", ignore_errors=True)

    return _BrokerStore


def _broker_top_store(root: str | Path) -> Any:
    from .daily_bars_store import keyed_dataset_store

    store = keyed_dataset_store(root, "tw_broker_top")
    if store is not None:
        store.__class__ = _broker_store_class()
    return store


def _broker_read_store(root: str | Path) -> Any:
    """Probe-side store: no repair, no directories, no writes."""
    from .daily_bars_store import KEYED_DATASETS

    return _broker_store_class()(root, KEYED_DATASETS["tw_broker_top"])


def _backfill_partition_problem(store: Any, day: str, receipt: Mapping[str, Any] | None = None) -> str | None:
    """The one completeness rule of a backfilled session, shared by resume, completion and the coverage probe.

    ``receipt`` is the session entry of ``backfill_state.json``: a replacement may not hold less than it recorded."""
    try:
        manifest = store.read_manifest(day)
    except Exception as exc:  # noqa: BLE001
        return f"manifest_error: {type(exc).__name__}"
    if not manifest or manifest.get("key_fields") != list(store.declaration.key_fields):
        return "key_fields_mismatch_or_missing_manifest"
    check = store.verify_partition(day)
    if not check.get("verified") or not check.get("row_count"):
        return f"partition_unverified: {check.get('reason')}"
    records = store.records(day)
    if any(_broker_record_broken(record, day) for record in records):
        return "record_identity_conflict"
    sides: dict[str, set[str]] = defaultdict(set)
    for record in records:
        metadata = record.get("metadata") or {}
        if metadata.get("license_scope") != "vendor_research" or metadata.get("redistribution_allowed") is not False:
            return "licence_metadata_invalid"
        key = store.key_of(record)[0]
        sides[key[0]].add(key[2])
    both = sum(1 for values in sides.values() if values == {"buy", "sell"})
    recorded = receipt or {}
    if (len(records) < int(recorded.get("rows") or 0) or len(sides) < int(recorded.get("symbols") or 0)
            or both < int(recorded.get("symbols_with_both_sides") or 0)):
        return "fewer_rows_or_symbols_than_the_session_receipt"
    return None


def _whole_market_readback(store: Any, trade_date: str, expected: set[str] | None) -> dict[str, Any]:
    """Coverage is measured from verified persisted keys, including on a complete receipt's rerun."""
    check = store.verify_partition(trade_date)
    per_symbol: dict[str, set[str]] = defaultdict(set)
    sides = {"buy": 0, "sell": 0}
    conflicting = _identity_conflicts(store, trade_date) if check.get("verified") else set()
    if check.get("verified"):
        for symbol, day, side, rank in check["keys"]:
            if day == trade_date and side in sides and _broker_symbol(symbol) not in conflicting:
                per_symbol[symbol].add(side)
                sides[side] += 1
    both_sides = {symbol for symbol, values in per_symbol.items() if values == {"buy", "sell"}}
    single_sided = sorted(set(per_symbol) - both_sides)
    coverage: dict[str, Any] = {
        "max_missing_ratio": COVERAGE_MAX_MISSING_RATIO, "min_stored_symbols": MIN_STORED_SYMBOLS,
        "expected_basis": "daily_bars volume>0, 4-digit share codes",
        "partition_verified": bool(check.get("verified")),
        "symbols_with_both_sides": len(both_sides),
        "single_sided_count": len(single_sided), "single_sided_sample": single_sided[:20],
        "identity_conflict_count": len(conflicting), "identity_conflict_sample": sorted(conflicting)[:20],
    }
    if expected is None:
        coverage.update(expected_symbols=None, missing_symbols=None)
    else:
        missing = sorted(expected - both_sides)
        ratio = len(missing) / len(expected) if expected else 1.0
        coverage.update(expected_symbols=len(expected), missing_count=len(missing),
                        missing_ratio=round(ratio, 4), missing_sample=missing[:20])
    if not check.get("verified"):
        reason = f"coverage_unverified: persisted partition {check.get('reason')}"
    elif not expected:
        reason = "coverage_unverified: daily_bars has no traded share for the session"
    elif conflicting:
        reason = f"coverage_unverified: {len(conflicting)} stored symbols contradict their own identity"
    elif single_sided:
        reason = f"coverage incomplete: {len(single_sided)} stored symbols lack buy or sell side"
    elif ratio > COVERAGE_MAX_MISSING_RATIO or len(both_sides) < MIN_STORED_SYMBOLS:
        reason = (f"coverage {len(expected) - len(missing)}/{len(expected)} expected symbols, "
                  f"{len(both_sides)} stored with both sides")
    else:
        reason = None
    return {"status": "partial" if reason else "complete", "reason": reason, "coverage": coverage,
            "stored_symbol_count": len(per_symbol), "rows_by_side": sides,
            "partition_row_count": int(check.get("row_count") or 0)}


def _run_whole_market_storage_objects(
    *,
    market_data_root: str | Path,
    trade_date: str,
    fetcher: FinMindLiveFetcher | None = None,
    expected_symbols: set[str] | None = None,
    max_rank: int = 20,
    run_id: str = "",
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict[str, Any]:
    """Store the whole market's top-20 buy/sell branches for one published session.

    Idempotent: a session whose receipt says complete and whose keyed partition still verifies is
    not refetched (0 requests). Never prints or stores the token. Returns the receipt."""
    from .daily_bars_store import DailyBudgetError, KeyedDatasetError

    root = Path(market_data_root)
    started = now()
    receipt: dict[str, Any] = {
        "schema": WHOLE_MARKET_RECEIPT_SCHEMA, "connector_id": WHOLE_MARKET_CONNECTOR_ID,
        "dataset": "tw_broker_top", "source_dataset": FINMIND_BROKER_REPORT_DATASET,
        "trade_date": trade_date, "run_id": run_id, "started_at": started.isoformat(),
        "requests_made": 0, "plan_hourly_cap": FINMIND_PLAN_HOURLY_CAP,
        "license_scope": "vendor_research", "redistribution_allowed": False,
        "branch_detail_written": False, "status": "failed", "reason": None, "fresh": False,
        "fallback_required": False,
    }
    store = _broker_top_store(root)
    if store is not None:
        store.restore(trade_date)
    expected = expected_symbols if expected_symbols is not None else traded_share_symbols(root, trade_date)
    prior = read_whole_market_receipt(root, trade_date)
    if prior and prior.get("status") in ("complete", "already_complete") and store is not None:
        readback = _whole_market_readback(store, trade_date, expected)
        if readback["status"] == "complete":
            if prior.get("trade_date") != trade_date:
                # The receipt names another session: rewrite it from the verified partition, without a request.
                prior = {**receipt, **readback, "status": "complete", "fresh": True,
                         "finished_at": started.isoformat()}
                _write_receipt(root, prior)
            return {**prior, **readback, "status": "already_complete", "fresh": True, "requests_made": 0,
                    "checked_at": started.isoformat()}

    fetcher = fetcher or FinMindLiveFetcher()
    token = fetcher.resolve_token()

    def finish(status: str, reason: str | None = None, **extra: Any) -> dict[str, Any]:
        receipt.update(extra)
        receipt["status"], receipt["reason"] = status, reason
        receipt["fresh"] = status == "complete"
        receipt["fallback_required"] = status in REFUSAL_STATUSES
        receipt["finished_at"] = now().isoformat()
        try:
            _write_receipt(root, receipt)
        except OSError as exc:  # the receipt is evidence, not data: report, do not mask the status
            receipt["receipt_error"] = f"{type(exc).__name__}"
        return dict(receipt)

    if not fetcher.credential_status().get("available"):
        return finish("credential_unavailable", f"missing credential at {fetcher.secret_ref_id}")
    try:
        require_pyarrow()
    except ParquetDependencyError as exc:
        return finish("dependency_unavailable", str(exc))
    if store is None:
        return finish("failed", "keyed tw_broker_top declaration missing")

    try:
        raw, meta = fetcher.fetch_storage_objects_raw(FINMIND_BROKER_REPORT_DATASET, trade_date)
        receipt["requests_made"] = WHOLE_MARKET_REQUESTS_PER_RUN
        receipt["provider_http_status"] = meta.get("http_status")
        for key in ("rate_limit_remaining", "rate_limit_limit", "x-ratelimit-remaining", "x-ratelimit-limit"):
            if key in meta:
                receipt.setdefault("provider_quota", {})[key] = meta[key]
        receipt["download_bytes"] = len(raw)
        if raw[:4] != PARQUET_MAGIC:
            payload, _ = fetcher.parse_json_payload(raw, dict(meta))
            if broker_payload_rows(payload) != () or broker_envelope_conflicts(payload, trade_date=trade_date):
                raise FinMindFetchError("unexpected non-parquet storage_objects body")
            return finish("no_data", "provider returned no whole-day file for the session")
        agg = aggregate_branch_rows(raw, expected_trade_date=trade_date)
    except FinMindCredentialError as exc:
        receipt["requests_made"] = receipt["requests_made"] or int(getattr(exc, "request_sent", True))
        return finish("provider_refused", _safe_reason(exc, token), provider_reason_code="credential_or_plan_rejected",
                      provider_msg=sanitize_finmind_message(getattr(exc, "provider_msg", "") or str(exc), token))
    except FinMindQuotaError as exc:
        receipt["requests_made"] = receipt["requests_made"] or int(getattr(exc, "request_sent", True))
        return finish("provider_refused", _safe_reason(exc, token), provider_reason_code="quota_exhausted")
    except FinMindFetchError as exc:
        receipt["requests_made"] = receipt["requests_made"] or int(getattr(exc, "request_sent", True))
        return finish("provider_refused", _safe_reason(exc, token), provider_reason_code="provider_error")
    except Exception as exc:  # noqa: BLE001 - corrupt body / network: no data was written
        receipt["requests_made"] = max(receipt["requests_made"], WHOLE_MARKET_REQUESTS_PER_RUN)
        return finish("failed", _safe_reason(exc, token))

    by_symbol: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in agg:
        ident = validate_broker_row_identity(row, expected_trade_date=trade_date)
        if ident is None:
            return finish(
                "provider_refused",
                f"whole-day parquet row failed identity validation for {trade_date}",
                provider_reason_code="provider_error",
                source_branch_rows=len(agg),
            )
        _, sym = ident
        by_symbol[sym].append(row)
    if not by_symbol:
        return finish("no_data", "whole-day file holds no rows for the session",
                      source_branch_rows=len(agg))
    report = FinMindTaiwanBrokerDailyReportAdapter(max_rank=max_rank)
    available_time = now().isoformat()
    records: list[dict[str, Any]] = []
    for sym in sorted(by_symbol):
        top = report.top_rows_from_payload(by_symbol[sym], symbol=sym, trade_date=trade_date,
                                           available_time=available_time)
        records.extend(report.compact_keyed_records(top, run_id=run_id))
    uncompressed = sum(len(json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")) + 1
                       for r in records)
    try:
        write = store.write_records(records, ingest_run_id=run_id)
    except DailyBudgetError as exc:
        return finish("failed", str(exc)[:300], rows_built=len(records))
    except (KeyedDatasetError, OSError) as exc:
        return finish("failed", _safe_reason(exc, token), rows_built=len(records))
    manifest = store.read_manifest(trade_date) or {}

    readback = _whole_market_readback(store, trade_date, expected)
    return finish(
        **readback,
        source_branch_rows=len(agg),
        rows=len(records),
        bytes_uncompressed=uncompressed,
        bytes_compressed=int(manifest.get("bytes") or 0),
        partition_written=bool(write.get("partitions_written")),
    )


# SOURCE-BROKER-WHOLE-MARKET-PER-SYMBOL-20261201. These are collection bounds, not a larger runtime
# profile. Dedicated evening windows opt into 2400s; manual/legacy profiles keep 480s.
WHOLE_MARKET_MAX_WALL_SECONDS = 2400.0
WHOLE_MARKET_DEFAULT_WALL_SECONDS = 480.0
WHOLE_MARKET_MAX_SYMBOLS = 3000
WHOLE_MARKET_BATCH_SYMBOLS = 100
# Consecutive transient transport failures that end a window as a provider outage.
# Worst case at the 30 s request timeout: 5 * 30 s + 4 * 1.5 s spacing = 156 s.
WHOLE_MARKET_MAX_CONSECUTIVE_TRANSIENT = 5
CURSOR_RETENTION_SESSIONS = 10
CURSOR_MAX_BYTES = 262144


def broker_completion_due(trade_date: str, is_session_day: Any = None) -> datetime:
    day = date.fromisoformat(trade_date) + timedelta(days=1)
    for _ in range(30):
        weekend_decided = getattr(is_session_day, "authoritative_weekends", False)
        if (weekend_decided or day.weekday() < 5) and (is_session_day is None or is_session_day(day)):
            return datetime.combine(day, datetime.min.time(), timezone.utc).replace(hour=9, minute=45)
        day += timedelta(days=1)
    raise ValueError("no next trading session within 30 days")


def broker_trade_date_error(trade_date: str, now: datetime, is_session_day: Any = None) -> str | None:
    """Why no broker report can exist for ``trade_date`` at ``now``: a closed day or one not yet published."""
    try:
        day = date.fromisoformat(trade_date)
    except (TypeError, ValueError):
        day = None
    if day is None or day.isoformat() != trade_date:
        return f"invalid trade date {trade_date!r}"
    session_day = is_session_day or governed_chip_session_day
    weekend_decided = getattr(session_day, "authoritative_weekends", False)
    if not ((weekend_decided or day.weekday() < 5) and session_day(day)):
        return f"requested trade date {trade_date} is not a trading session"
    latest = latest_published_broker_session(now, is_session_day=session_day)
    if day > latest:
        return f"requested trade date {trade_date} not yet published (latest {latest.isoformat()})"
    return None


def broker_collection_window_open(stamp: datetime, lookahead_seconds: float = 0) -> bool:
    """No collection/lease budget may cross the 23:25Z..00:55Z quiet slot or morning market.

    Restore gets its existing 600s allowance BEFORE the slot begins, on every calendar day.
    The market-open guard additionally excludes 00:55Z..05:30Z on weekdays.
    """
    end = stamp.astimezone(timezone.utc) + timedelta(seconds=lookahead_seconds)
    for point in (stamp.astimezone(timezone.utc), end):
        minute = point.hour * 60 + point.minute
        if minute >= 23 * 60 + 25 or minute < 55 or (point.weekday() < 5 and minute < 330):
            return False
    return stamp.date() == end.date()


def _cursor_path(root: Path, trade_date: str) -> Path:
    date.fromisoformat(trade_date)  # reject unsafe path components
    return root / "progress" / "tw_broker_whole_market" / f"date={trade_date}.json"


def _save_cursor(path: Path, cursor: dict[str, Any]) -> None:
    raw = json.dumps(cursor, sort_keys=True, separators=(",", ":")).encode()
    if len(raw) > CURSOR_MAX_BYTES:
        raise ValueError("broker session cursor exceeds 256 KiB cap")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)
    for stale in sorted(path.parent.glob("date=*.json"))[:-CURSOR_RETENTION_SESSIONS]:
        stale.unlink(missing_ok=True)


def oldest_pending_broker_session(root: Path, latest: str) -> str:
    """Drain an unfinished session before advancing; a delayed session cannot disappear at 10:00Z.

    The file name says which session a cursor belongs to; a body naming another one proves nothing complete.
    """
    for path in sorted((root / "progress" / "tw_broker_whole_market").glob("date=*.json")):
        day = path.stem.removeprefix("date=")
        try:
            session = date.fromisoformat(day)
        except ValueError:
            continue
        if session.isoformat() != day or day > latest or not governed_chip_session_day(session):
            continue
        cursor = json.loads(path.read_text())
        if cursor.get("trade_date") != day or not cursor.get("complete"):
            return day
    return latest


def run_whole_market_session(
    *, market_data_root: str | Path, trade_date: str, fetcher: FinMindLiveFetcher | None = None,
    expected_symbols: set[str] | None = None, active_symbols: Sequence[str] = (), max_rank: int = 20,
    run_id: str = "", now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
    max_requests: int = BACKFILL_HOURLY_SELF_LIMIT, max_wall_seconds: float = WHOLE_MARKET_DEFAULT_WALL_SECONDS,
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS, storage_objects_enabled: bool | None = None,
    is_session_day: Any = None,
) -> dict[str, Any]:
    """Resume one session from verified keyed rows; the current plan NEVER calls storage_objects.

    Each batch of <=100 symbols is committed through the existing keyed writer, then the cursor is
    fsynced. On restart, persisted two-sided symbols win over the cursor, including after a crash between
    partition and cursor commits. Empty/one-sided symbols rotate to the next window for publication retry.
    """
    # Before the per-symbol and whole-market routes split: a date with no report costs no request and writes nothing.
    refused = broker_trade_date_error(trade_date, now(), is_session_day)
    if refused:
        return {"schema": WHOLE_MARKET_RECEIPT_SCHEMA, "connector_id": WHOLE_MARKET_CONNECTOR_ID,
                "dataset": "tw_broker_top", "trade_date": trade_date, "run_id": run_id, "status": "failed",
                "reason": refused, "requests_made": 0, "fresh": False, "fallback_required": False}

    use_bulk = (os.environ.get("FINMIND_BROKER_STORAGE_OBJECTS_ENABLED", "false").lower() == "true"
                if storage_objects_enabled is None else storage_objects_enabled)
    if use_bulk:
        return _run_whole_market_storage_objects(market_data_root=market_data_root, trade_date=trade_date,
            fetcher=fetcher, expected_symbols=expected_symbols, max_rank=max_rank, run_id=run_id, now=now)
    root = Path(market_data_root)
    started, tick = now(), monotonic()
    fetcher = fetcher or FinMindLiveFetcher()
    token = fetcher.resolve_token()
    due = broker_completion_due(trade_date, is_session_day)
    receipt: dict[str, Any] = {
        "schema": WHOLE_MARKET_RECEIPT_SCHEMA, "connector_id": WHOLE_MARKET_CONNECTOR_ID,
        "dataset": "tw_broker_top", "source_dataset": FINMIND_BROKER_REPORT_DATASET,
        "collection_mode": "per_symbol", "trade_date": trade_date, "run_id": run_id,
        "started_at": started.isoformat(), "completion_due_at": due.isoformat(), "requests_made": 0,
        "plan_hourly_cap": FINMIND_PLAN_HOURLY_CAP, "hourly_self_limit": BACKFILL_HOURLY_SELF_LIMIT,
        "min_interval_seconds": max(DEFAULT_MIN_INTERVAL_SECONDS, min_interval_seconds),
        "max_wall_seconds": min(WHOLE_MARKET_MAX_WALL_SECONDS, max_wall_seconds),
        "requests_limit": min(max_requests, BACKFILL_HOURLY_SELF_LIMIT),
        "license_scope": "vendor_research", "redistribution_allowed": False,
        "branch_detail_written": False, "fallback_required": False, "fresh": False,
    }
    path = _cursor_path(root, trade_date)
    try:
        cursor = json.loads(path.read_text())
    except FileNotFoundError:
        cursor = {}
    if cursor.get("trade_date") != trade_date:  # no cursor, or one that describes another session
        cursor = {"schema": "finmind_broker_per_symbol_cursor.v1", "trade_date": trade_date,
                  "attempted_symbols": [], "first_observed_at": None, "last_empty_at": None}
    expected: set[str] = set()
    store = _broker_top_store(root)

    def finish(status: str, reason: str | None = None) -> dict[str, Any]:
        if store is not None:
            receipt.update(_whole_market_readback(store, trade_date, expected or None))
            manifest = store.read_manifest(trade_date) or {}
            receipt.update(rows=receipt.get("partition_row_count", 0), bytes_compressed=int(manifest.get("bytes") or 0))
        cov = receipt.get("coverage", {})
        receipt.update(status=status, reason=reason, finished_at=now().isoformat(),
                       fresh=status in ("complete", "already_complete"),
                       symbols_done=len(expected) - int(cov.get("missing_count", len(expected))),
                       symbols_total=len(expected), first_observed_at=cursor.get("first_observed_at"),
                       last_empty_at=cursor.get("last_empty_at"))
        receipt["elapsed_seconds"] = round(monotonic() - tick, 3)
        receipt["overdue"] = not receipt["fresh"] and now() >= due
        _write_receipt(root, receipt)
        return dict(receipt)

    if store is not None:
        store.restore(trade_date)
    if not fetcher.credential_status().get("available"):
        return finish("credential_unavailable", "missing FinMind credential")
    expected = expected_symbols if expected_symbols is not None else (traded_share_symbols(root, trade_date) or set())
    if not expected or store is None:
        return finish("partial", "coverage_unverified: no traded shares or keyed store")
    if len(expected) > WHOLE_MARKET_MAX_SYMBOLS:
        return finish("failed", "traded share universe exceeds 3000-symbol cap")
    readback = _whole_market_readback(store, trade_date, expected)
    check = store.verify_partition(trade_date)
    sides: dict[str, set[str]] = defaultdict(set)
    if check.get("verified"):
        for symbol, day, side, rank in check["keys"]:
            if day == trade_date:
                sides[symbol].add(side)
    done = {sym for sym, values in sides.items() if values == {"buy", "sell"}}
    done -= _identity_conflicts(store, trade_date) if check.get("verified") else set()
    attempted = set(cursor.get("attempted_symbols", [])) & expected
    # A symbol that once had rows is proven only by the partition, never by an earlier empty answer.
    attempted &= set(sides) | (set(cursor.get("last_empty_unix_by_symbol", {}))
                               - set(cursor.get("first_observed_unix_by_symbol", {})))
    attempted.update(done & expected)
    if readback["status"] == "complete" and attempted >= expected:
        # A cursor rebuilt above must keep the symbols the partition proves, or the probe never passes.
        cursor.update(attempted_symbols=sorted(attempted), complete=True)
        _save_cursor(path, cursor)
        return finish("already_complete", None)
    pending = expected - done
    active = [s.split(".", 1)[0].upper() for s in active_symbols]
    remaining = sorted(pending - set(active))
    after = str(cursor.get("after_symbol") or "")
    remaining = [s for s in remaining if s > after] + [s for s in remaining if s <= after]
    order = list(dict.fromkeys([s for s in active if s in pending] + remaining))
    report = FinMindTaiwanBrokerDailyReportAdapter(max_rank=max_rank)
    batch: list[dict[str, Any]] = []
    batch_symbols = 0
    batch_ranked = 0  # symbols whose ranked rows are in ``batch`` and not yet known to be written
    stopped = "window_exhausted"
    provider_status: str | None = None
    next_request = monotonic()

    def checkpoint() -> None:
        nonlocal batch, batch_symbols, batch_ranked
        if batch:
            written = store.write_records(batch, ingest_run_id=run_id)
            # Counted here, once: a raised write keeps the batch for a retry, a preserved partition takes no rows.
            if not written["partitions_preserved"]:
                outcomes["stored"] += batch_ranked
                outcomes["not_written"] -= batch_ranked
            batch_ranked = 0
        cursor.update(attempted_symbols=sorted(attempted), updated_at=now().isoformat(), complete=False)
        _save_cursor(path, cursor)
        batch, batch_symbols = [], 0

    transient_failures = 0
    consecutive_transient = 0
    skipped: list[str] = []
    receipt.update(transient_failures=0, transient_skipped=0,
                   transient_stop_bound=WHOLE_MARKET_MAX_CONSECUTIVE_TRANSIENT)
    # This window's answered requests, one fixed kind each; no payload or symbol is kept.
    outcomes = dict.fromkeys(
        ("stored", "not_written", "empty", "unreadable", "identity_rejected", "unranked"), 0)
    receipt["response_outcomes"] = outcomes

    def symbol_queue() -> Iterable[tuple[str, bool]]:
        for item in order:
            yield item, False
        # One retry of skipped symbols at the end of the same window, budget permitting.
        for item in list(skipped):
            yield item, True

    try:
        for symbol, is_retry in symbol_queue():
            delay = max(0.0, next_request - monotonic())
            # Budget the entire HTTP timeout plus a bounded batch write before starting a request.
            reserve = delay + fetcher.timeout_seconds + 5
            if (monotonic() - tick + reserve >= receipt["max_wall_seconds"]
                    or receipt["requests_made"] >= min(max_requests, BACKFILL_HOURLY_SELF_LIMIT)):
                break
            if not broker_collection_window_open(now(), reserve + 600):
                stopped = "quiet_or_market_window"
                break
            if delay:
                sleep(delay)
            receipt["requests_made"] += 1
            try:
                payload, meta = fetcher.fetch_broker_report(symbol, trade_date)
            except FinMindTransientError as exc:
                # No provider answer: the symbol is neither attempted nor done; it stays pending.
                next_request = monotonic() + receipt["min_interval_seconds"]
                transient_failures += 1
                consecutive_transient += 1
                if not is_retry:
                    skipped.append(symbol)
                receipt.update(transient_failures=transient_failures, last_transient_error=_safe_reason(exc, token),
                               provider_http_status=getattr(exc, "quota_meta", {}).get("http_status"))
                if consecutive_transient >= WHOLE_MARKET_MAX_CONSECUTIVE_TRANSIENT:
                    stopped = "provider_transient_outage"
                    break
                continue
            consecutive_transient = 0
            if is_retry:
                skipped.remove(symbol)
            receipt["provider_http_status"] = meta.get("http_status")
            receipt["provider_quota"] = {k: v for k, v in meta.items() if k in {
                "ratelimit_remaining", "ratelimit_limit", "ratelimit_reset", "retry_after_seconds",
                "quota_remaining", "quota_limit", "quota_reset"}}
            stamp = now()
            next_request = monotonic() + receipt["min_interval_seconds"]
            pause_until = _quota_pause_until(meta, stamp.timestamp())
            data_rows = broker_payload_rows(payload)  # None: unreadable, so the symbol stays pending
            # Judged before the envelope is dropped; a conflicting one leaves the symbol pending.
            conflicting = broker_envelope_conflicts(payload, symbol=symbol, trade_date=trade_date)
            empty = data_rows == () and not conflicting
            rows = ()
            if data_rows is None:
                outcome = "unreadable"
            elif conflicting or not all(
                validate_broker_row_identity(r, expected_symbol=symbol, expected_trade_date=trade_date) is not None
                for r in data_rows
            ):
                outcome = "identity_rejected"
            elif empty:
                outcome = "empty"
            else:
                rows = report.top_rows_from_payload(
                    data_rows, symbol=symbol, trade_date=trade_date, available_time=stamp.isoformat()
                )
                outcome = "not_written" if rows else "unranked"  # unranked: no broker name or no net side
                batch_ranked += bool(rows)
            outcomes[outcome] += 1
            batch.extend(report.compact_keyed_records(rows, run_id=run_id))
            if empty or rows:
                attempted.add(symbol)
            if not is_retry:
                cursor["after_symbol"] = symbol
            if rows:
                cursor["first_observed_at"] = cursor.get("first_observed_at") or stamp.isoformat()
                cursor.setdefault("first_observed_unix_by_symbol", {}).setdefault(symbol, int(stamp.timestamp()))
            elif empty:  # a refused answer proves nothing about publication; earlier observations stay
                cursor["last_empty_at"] = stamp.isoformat()
                cursor.setdefault("last_empty_unix_by_symbol", {})[symbol] = int(stamp.timestamp())
            batch_symbols += 1
            if batch_symbols >= WHOLE_MARKET_BATCH_SYMBOLS:
                checkpoint()
            if pause_until > stamp.timestamp():
                stopped = "provider_rate_limit_header"
                break
    except FinMindFetchError as exc:
        if not getattr(exc, "request_sent", True):
            receipt["requests_made"] -= 1
        provider_status = "provider_refused"
        stopped = _safe_reason(exc, token)
        receipt["provider_msg"] = sanitize_finmind_message(getattr(exc, "provider_msg", "") or str(exc), token)
        receipt["provider_reason_code"] = ("credential_or_plan_rejected" if isinstance(exc, FinMindCredentialError)
            else "quota_exhausted" if isinstance(exc, FinMindQuotaError) else "provider_error")
        receipt["provider_http_status"] = getattr(exc, "quota_meta", {}).get("http_status")
    except Exception as exc:
        provider_status, stopped = "failed", _safe_reason(exc, token)
    try:
        checkpoint()
    except Exception as exc:
        return finish("failed", _safe_reason(exc, token))
    readback = _whole_market_readback(store, trade_date, expected)
    complete = readback["status"] == "complete" and attempted >= expected
    cursor["complete"] = complete
    _save_cursor(path, cursor)
    if complete:
        store.release_damaged(trade_date)
    receipt["stopped_reason"] = stopped
    receipt.update(transient_skipped=len(skipped), symbols_pending=len(expected - attempted))
    return finish("complete" if complete else provider_status or "partial",
                  None if complete else stopped)


def verify_whole_market_session(
    root: str | Path, trade_date: str, *, expected_symbols: set[str] | None = None,
    now: datetime | None = None, is_session_day: Any = None,
) -> dict[str, Any]:
    """Executable hosted acceptance probe. No provider requests, factory repairs, directories or writes."""
    root = Path(root)
    store = _broker_read_store(root)
    expected = expected_symbols if expected_symbols is not None else traded_share_symbols(root, trade_date)
    before = store.read_manifest(trade_date)
    readback = _whole_market_readback(store, trade_date, expected)
    receipt = read_whole_market_receipt(root, trade_date) or {}
    try:
        cursor = json.loads(_cursor_path(root, trade_date).read_text())
    except (FileNotFoundError, ValueError):
        cursor = {}
    refused = broker_trade_date_error(trade_date, now or datetime.now(timezone.utc), is_session_day)
    passed = bool(not refused and readback["status"] == "complete" and receipt.get("status") in {"complete", "already_complete"}
                  and receipt.get("collection_mode") == "per_symbol" and cursor.get("complete")
                  and receipt.get("trade_date") == cursor.get("trade_date") == trade_date
                  and expected and set(cursor.get("attempted_symbols", [])) >= expected
                  and store.read_manifest(trade_date) == before)
    return {**readback, **({"reason": refused} if refused else {}), "status": "pass" if passed else "fail", "passed": passed, "read_only": True,
            "trade_date": trade_date, "requests_made": 0, "collection_mode": "per_symbol",
            "symbols_done": len(expected or ()) - int(readback["coverage"].get("missing_count", len(expected or ()))),
            "symbols_total": len(expected or ()), "receipt": receipt,
            "first_observed_at": cursor.get("first_observed_at"),
            "bytes_compressed": int((before or {}).get("bytes") or 0),
            "retention_days": store.declaration.retention_days}


def verify_two_year_backfill_coverage(
    market_data_root: str | Path,
    *,
    min_sessions: int = BACKFILL_MIN_COVERAGE_SESSIONS,
    min_symbols_per_session: int = 1,
    years: int = BACKFILL_YEARS,
) -> dict[str, Any]:
    """Read-only hosted acceptance check for the two-year keyed ``tw_broker_top`` dataset.

    Verifies that ``keyed/tw_broker_top`` covers at least ``min_sessions`` trading sessions from two years
    before the latest stored session to the latest session, that every session in the window has both buy
    and sell sides and at least ``min_symbols_per_session`` two-sided symbols, and records per-session
    symbol counts. Never creates directories, never mutates manifests or partitions, and makes 0 requests.
    """
    from .daily_bars_store import KEYED_DATASETS

    root = Path(market_data_root)
    base_dir = root / "keyed" / "tw_broker_top"
    manifest_dir = base_dir / "_manifest"
    decl = KEYED_DATASETS["tw_broker_top"]
    if not manifest_dir.is_dir():
        return {
            "schema": BACKFILL_COVERAGE_SCHEMA,
            "dataset": "tw_broker_top",
            "read_only": True,
            "status": "fail",
            "passed": False,
            "reason": "no_keyed_tw_broker_top_manifests",
            "min_sessions_required": min_sessions,
            "min_symbols_per_session_required": min_symbols_per_session,
            "window_start": None,
            "latest_session": None,
            "sessions_in_window": 0,
            "two_sided_sessions_count": 0,
            "total_rows_in_window": 0,
            "total_bytes_compressed_in_window": 0,
            "per_session_symbol_counts": {},
            "deficient_sessions": [],
        }

    store = _broker_read_store(root)
    sessions = _load_state(root / "backfill_state.json")[2]
    partitions = [p for p in store.partitions() if re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", p)]
    if not partitions:
        return {
            "schema": BACKFILL_COVERAGE_SCHEMA,
            "dataset": "tw_broker_top",
            "read_only": True,
            "status": "fail",
            "passed": False,
            "reason": "no_stored_sessions",
            "min_sessions_required": min_sessions,
            "min_symbols_per_session_required": min_symbols_per_session,
            "window_start": None,
            "latest_session": None,
            "sessions_in_window": 0,
            "two_sided_sessions_count": 0,
            "total_rows_in_window": 0,
            "total_bytes_compressed_in_window": 0,
            "per_session_symbol_counts": {},
            "deficient_sessions": [],
        }

    latest_session = max(partitions)
    window_start = (date.fromisoformat(latest_session) - timedelta(days=365 * years)).isoformat()
    window_sessions = [d for d in partitions if window_start <= d <= latest_session]

    per_session_symbol_counts: dict[str, int] = {}
    two_sided_sessions: list[str] = []
    deficient_sessions: list[dict[str, Any]] = []
    total_rows = 0
    total_bytes = 0

    for day_s in window_sessions:
        try:
            manifest = store.read_manifest(day_s)
        except Exception as exc:  # noqa: BLE001
            deficient_sessions.append({"session": day_s, "reason": f"manifest_error: {type(exc).__name__}"})
            continue
        if not manifest or manifest.get("key_fields") != list(decl.key_fields):
            deficient_sessions.append({"session": day_s, "reason": "key_fields_mismatch_or_missing_manifest"})
            continue

        part_bytes = 0
        part_rows = 0
        sides_by_symbol: dict[str, set[str]] = defaultdict(set)
        side_totals = {"buy": 0, "sell": 0}
        corrupt_reason: str | None = None

        for entry in manifest.get("files", ()):
            path = base_dir / str(entry.get("path") or "")
            expected_bytes = int(entry.get("bytes") or 0)
            if not path.is_file() or path.stat().st_size != expected_bytes:
                corrupt_reason = "missing_or_size_mismatched_part_file"
                break
            part_bytes += expected_bytes
            try:
                with gzip.open(path, "rt", encoding="utf-8") as handle:
                    for line in handle:
                        if not line.strip():
                            continue
                        rec = json.loads(line)
                        keyed = store.key_of(rec)
                        if keyed is None:
                            corrupt_reason = "record_missing_key"
                            break
                        if _broker_record_broken(rec, day_s):
                            corrupt_reason = "record_identity_conflict"
                            break
                        sym, part_day, side, _rank = keyed[0]
                        if part_day != day_s or side not in side_totals:
                            corrupt_reason = "record_partition_or_side_mismatch"
                            break
                        md = rec.get("metadata") if isinstance(rec.get("metadata"), Mapping) else {}
                        if md.get("license_scope") != "vendor_research" or md.get("redistribution_allowed") is not False:
                            corrupt_reason = "licence_metadata_invalid"
                            break
                        sides_by_symbol[sym].add(side)
                        side_totals[side] += 1
                        part_rows += 1
            except Exception as exc:  # noqa: BLE001
                corrupt_reason = f"read_error: {type(exc).__name__}"
                break
            if corrupt_reason:
                break

        if corrupt_reason:
            deficient_sessions.append({"session": day_s, "reason": corrupt_reason})
            continue
        if part_rows != int(manifest.get("row_count") or 0) or part_bytes != int(manifest.get("bytes") or 0):
            deficient_sessions.append({"session": day_s, "reason": "manifest_count_or_bytes_mismatch"})
            continue
        if decl.day_budget_bytes is not None and part_bytes > decl.day_budget_bytes:
            deficient_sessions.append({"session": day_s, "reason": f"over_day_budget:{part_bytes}"})
            continue

        problem = _backfill_partition_problem(store, day_s, sessions.get(day_s))
        if problem:
            deficient_sessions.append({"session": day_s, "reason": problem})
            continue

        both_sides_count = sum(1 for s in sides_by_symbol.values() if s == {"buy", "sell"})
        per_session_symbol_counts[day_s] = both_sides_count
        total_rows += part_rows
        total_bytes += part_bytes

        if side_totals["buy"] == 0 or side_totals["sell"] == 0:
            deficient_sessions.append({"session": day_s, "reason": "missing_buy_or_sell_side"})
        elif both_sides_count < min_symbols_per_session:
            deficient_sessions.append(
                {
                    "session": day_s,
                    "reason": f"two_sided_symbols_{both_sides_count}_below_{min_symbols_per_session}",
                }
            )
        else:
            two_sided_sessions.append(day_s)

    passed = (
        decl.retention_days == 750
        and len(two_sided_sessions) >= min_sessions
        and len(deficient_sessions) == 0
        and total_bytes <= BACKFILL_MAX_TOTAL_BYTES
        and total_rows <= BACKFILL_MAX_TOTAL_ROWS
    )
    reason: str | None = None
    if not passed:
        if decl.retention_days != 750:
            reason = f"keyed_retention_days {decl.retention_days} != 750"
        elif deficient_sessions:
            reason = f"{len(deficient_sessions)} deficient sessions (first: {deficient_sessions[0]})"
        elif total_bytes > BACKFILL_MAX_TOTAL_BYTES:
            reason = f"total_bytes {total_bytes} exceeds cap {BACKFILL_MAX_TOTAL_BYTES}"
        elif total_rows > BACKFILL_MAX_TOTAL_ROWS:
            reason = f"total_rows {total_rows} exceeds cap {BACKFILL_MAX_TOTAL_ROWS}"
        else:
            reason = f"two_sided_sessions {len(two_sided_sessions)} < required {min_sessions}"

    return {
        "schema": BACKFILL_COVERAGE_SCHEMA,
        "dataset": "tw_broker_top",
        "read_only": True,
        "status": "pass" if passed else "fail",
        "passed": passed,
        "reason": reason,
        "window_start": window_start,
        "latest_session": latest_session,
        "min_sessions_required": min_sessions,
        "min_symbols_per_session_required": min_symbols_per_session,
        "sessions_in_window": len(window_sessions),
        "two_sided_sessions_count": len(two_sided_sessions),
        "total_rows_in_window": total_rows,
        "total_bytes_compressed_in_window": total_bytes,
        "max_total_bytes_cap": BACKFILL_MAX_TOTAL_BYTES,
        "max_total_rows_cap": BACKFILL_MAX_TOTAL_ROWS,
        "keyed_retention_days": decl.retention_days,
        "min_session_symbols_with_both_sides": min(per_session_symbol_counts.values(), default=0),
        "max_session_symbols_with_both_sides": max(per_session_symbol_counts.values(), default=0),
        "per_session_symbol_counts": per_session_symbol_counts,
        "deficient_sessions": deficient_sessions[:20],
    }


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "daily":
        return daily_main(argv[1:])
    if argv and argv[0] == "verify":
        return verify_main(argv[1:])
    if argv and argv[0] == "daily-verify":
        parser = argparse.ArgumentParser(description="Read-only per-symbol whole-market acceptance")
        parser.add_argument("--market-data-root", type=Path, required=True)
        parser.add_argument("--trade-date", type=date.fromisoformat, required=True)
        args = parser.parse_args(argv[1:])
        result = verify_whole_market_session(args.market_data_root, args.trade_date.isoformat())
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["passed"] else 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--market-data-root", type=Path, default=None)
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--start", type=date.fromisoformat, default=None)
    parser.add_argument("--min-interval-seconds", type=float, default=DEFAULT_MIN_INTERVAL_SECONDS)
    parser.add_argument("--max-requests", type=int, default=None)
    parser.add_argument("--max-wall-seconds", type=float, default=None)
    parser.add_argument("--max-total-bytes", type=int, default=BACKFILL_MAX_TOTAL_BYTES)
    parser.add_argument("--max-total-rows", type=int, default=BACKFILL_MAX_TOTAL_ROWS)
    parser.add_argument("--run-id", default="")
    args = parser.parse_args(argv)
    target_root = args.market_data_root or args.output_dir
    if target_root is None:
        parser.error("one of --output-dir or --market-data-root is required")
    start = args.start or (args.end - timedelta(days=365 * BACKFILL_YEARS))
    result = run_backfill(
        output_dir=target_root,
        start=start,
        end=args.end,
        min_interval_seconds=args.min_interval_seconds,
        max_requests=args.max_requests,
        max_wall_seconds=args.max_wall_seconds,
        max_total_bytes=args.max_total_bytes,
        max_total_rows=args.max_total_rows,
        run_id=args.run_id,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True))
    return 0 if result.status == "ok" else 1


def daily_main(argv: Sequence[str]) -> int:
    """``python -m services.source_ingestion.finmind_broker_backfill daily --market-data-root R --trade-date D``.
    Prints the run receipt as one JSON line (no token). Exit 0 for complete/already_complete/partial and for a
    provider refusal (the caller reads ``fallback_required``); exit 1 only for a failed write."""
    parser = argparse.ArgumentParser(description="FinMind whole-market daily broker top-20")
    parser.add_argument("--market-data-root", required=True, type=Path)
    parser.add_argument("--trade-date", required=True, type=date.fromisoformat)
    parser.add_argument("--run-id", default="")
    args = parser.parse_args(list(argv))
    receipt = run_whole_market_session(market_data_root=args.market_data_root,
                                       trade_date=args.trade_date.isoformat(), run_id=args.run_id)
    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
    return 1 if receipt.get("status") == "failed" else 0


def verify_main(argv: Sequence[str]) -> int:
    """``python -m services.source_ingestion.finmind_broker_backfill verify --market-data-root R``.
    Read-only two-year coverage check for keyed ``tw_broker_top``."""
    parser = argparse.ArgumentParser(description="Read-only FinMind two-year broker coverage check")
    parser.add_argument("--market-data-root", required=True, type=Path)
    parser.add_argument("--min-sessions", type=int, default=BACKFILL_MIN_COVERAGE_SESSIONS)
    parser.add_argument("--min-symbols-per-session", type=int, default=1)
    parser.add_argument("--years", type=int, default=BACKFILL_YEARS)
    args = parser.parse_args(list(argv))
    report = verify_two_year_backfill_coverage(
        args.market_data_root,
        min_sessions=args.min_sessions,
        min_symbols_per_session=args.min_symbols_per_session,
        years=args.years,
    )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
