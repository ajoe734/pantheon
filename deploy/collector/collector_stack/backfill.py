"""One-time, resumable price-history backfill over per-date all-stock exchange pages."""

from __future__ import annotations

import json
import os
import tempfile
import time
from uuid import uuid4
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .fetchers import FetchAccessBlockedError, FetchBackendUnavailableError
from .runner import CollectorRunner, SourcePausedError
from .spiders import EXCHANGE_TRADING_DAYS_PER_YEAR, TW_EXCHANGE_HOLIDAYS, latest_published_trading_date

BACKFILL_SOURCES = frozenset(
    {
        "collector-tw-twse-price-history",
        "collector-tw-tpex-price-history",
        "collector-tw-tpex-institutional-flow",
        "collector-tw-twse-t86",
        "collector-tw-twse-index-breadth",
        "collector-tw-twse-taiex-history",
    }
)
TWO_YEARS_DAYS = 731
MONTHLY_SOURCE = "collector-tw-twse-taiex-history"
STATUS_SOURCES = {"collector-tw-twse-price-history": "TWSE", "collector-tw-tpex-price-history": "TPEx"}
STATUS_MAX_DATES = 600  # finite recovery ledger, never a new recurring history writer
CORPORATE_ACTION_MAX_WINDOW_DAYS = 92


def corporate_action_history_windows(
    start_date: str,
    end_date: str,
    *,
    max_window_days: int = CORPORATE_ACTION_MAX_WINDOW_DAYS,
) -> list[tuple[str, str]]:
    """Split an inclusive history range into consecutive windows of at most 92 calendar days."""
    if not 1 <= int(max_window_days) <= CORPORATE_ACTION_MAX_WINDOW_DAYS:
        raise ValueError(f"max_window_days must be 1..{CORPORATE_ACTION_MAX_WINDOW_DAYS}")
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last:
        raise ValueError(f"start date {start_date} is after end date {end_date}")
    windows: list[tuple[str, str]] = []
    step = timedelta(days=int(max_window_days) - 1)
    cur = first
    while cur <= last:
        w_end = min(last, cur + step)
        windows.append((cur.isoformat(), w_end.isoformat()))
        cur = w_end + timedelta(days=1)
    return windows


def run_corporate_action_backfill(
    runner: CollectorRunner, *, end_date: str, start_date: str = "2024-11-11",
    allow_disabled: bool = False, now: datetime | None = None,
    max_window_days: int = CORPORATE_ACTION_MAX_WINDOW_DAYS,
) -> dict[str, Any]:
    """Operator-only bounded official capital-event history run in <=92-day windows, no retry.

    Runs consecutive windows of at most 92 calendar days (one run id and bundle
    per window) using the same source's 1024-request / 64-MiB / 400-archive-page
    caps and venue gate. Stops at the first incomplete window and reports its
    range in the output. No new ledger or temporary tree.
    The worker must not execute this against the collector or hosted.
    """
    from .spiders import TwCorporateActionSpider

    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    today = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=8))).date()
    if not TwCorporateActionSpider.HISTORY_START <= start_date <= end_date <= today.isoformat() or (last - first).days > 800:
        raise ValueError("capital-event history must be within 2024-11-11..today and <=800 days")
    planned = corporate_action_history_windows(start_date, end_date, max_window_days=max_window_days)
    source_id = TwCorporateActionSpider.source_id
    completed_windows: list[dict[str, Any]] = []
    for w_start, w_end in planned:
        run_id = f"capital-history-{w_start}-{w_end}"
        # Preserve every earlier observation, including a failed window from
        # another day. A retry uses a fresh bundle, never overwrites evidence.
        root_dir = getattr(runner, "root_dir", None)
        if root_dir is not None and any(
            (Path(root_dir) / "bundles" / source_id).glob(f"*/{run_id}")
        ):
            run_id += f"-resume-{uuid4().hex}"
        try:
            outcome = runner.run_source(
                source_id,
                run_id=run_id,
                started_at=now,
                finished_at=now,
                allow_disabled=allow_disabled,
                collect_kwargs={"start_date": w_start, "end_date": w_end},
            )
        except (SourcePausedError, FetchAccessBlockedError, FetchBackendUnavailableError) as exc:
            return {
                "source_id": source_id,
                "start_date": start_date,
                "end_date": end_date,
                "max_window_days": int(max_window_days),
                "windows_planned": len(planned),
                "windows_completed": len(completed_windows),
                "windows": completed_windows,
                "complete": False,
                "status": "stopped",
                "run_id": run_id,
                "stopped_reason": str(exc),
                "stopped_window": {"start_date": w_start, "end_date": w_end, "run_id": run_id},
            }
        reason = outcome.bundle.manifest.get("reason")
        window_entry = {
            "start_date": w_start,
            "end_date": w_end,
            "run_id": outcome.run_id,
            "status": outcome.status,
            "reason": reason,
        }
        if outcome.status != "complete":
            return {
                "source_id": source_id,
                "start_date": start_date,
                "end_date": end_date,
                "max_window_days": int(max_window_days),
                "windows_planned": len(planned),
                "windows_completed": len(completed_windows),
                "windows": [*completed_windows, window_entry],
                "complete": False,
                "status": outcome.status,
                "run_id": outcome.run_id,
                "stopped_reason": reason or outcome.status,
                "stopped_window": {"start_date": w_start, "end_date": w_end, "run_id": outcome.run_id},
            }
        completed_windows.append(window_entry)
    return {
        "source_id": source_id,
        "start_date": start_date,
        "end_date": end_date,
        "max_window_days": int(max_window_days),
        "windows_planned": len(planned),
        "windows_completed": len(completed_windows),
        "windows": completed_windows,
        "complete": True,
        "status": "complete",
        "run_id": completed_windows[-1]["run_id"],
        "stopped_reason": None,
        "stopped_window": None,
    }


def recollection_dates(inventory: dict[str, Any], source_id: str) -> list[str]:
    """Plan from a read-only hosted inventory, including every unexplained weekday.

    ``closed_days`` contains ONLY both-venue schedule evidence; never the
    collector's built-in holiday guesses. No fetch or writer during planning.
    """
    venue = STATUS_SOURCES[source_id]
    sessions = inventory["sessions"]
    if not isinstance(sessions, list) or not 1 <= len(sessions) <= 800 or sessions != sorted(set(sessions)):
        raise ValueError("inventory sessions must be sorted unique, 1..800")
    first, last = (date.fromisoformat(sessions[i]) for i in (0, -1))
    if (last - first).days > 1600 or last >= datetime.now(timezone(timedelta(hours=8))).date():
        raise ValueError("recollection requires a past window of at most 1600 days")
    known = set(inventory["status_known"][venue])
    closed = set(inventory["closed_days"])
    if not known <= set(sessions) or closed & set(sessions):
        raise ValueError("inventory status-known/closed dates contradict sessions")
    planned = trading_dates(first.isoformat(), last.isoformat(), holidays=known | closed)
    if len(planned) > STATUS_MAX_DATES:
        raise ValueError("status recollection is limited to 600 dates per venue")
    return planned


def resolve_months(start_month: str, end_month: str) -> list[str]:
    """Inclusive calendar months, one page each, with no holiday filtering."""
    for value in (start_month, end_month):
        if len(value) != 7 or datetime.strptime(value, "%Y-%m").strftime("%Y-%m") != value:
            raise ValueError("months must use YYYY-MM")
    if start_month < "2012-01" or start_month > end_month:
        raise ValueError("month range must start at or after 2012-01 and end after start")
    year, month = map(int, start_month.split("-"))
    months = []
    while f"{year:04d}-{month:02d}" <= end_month:
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months

def load_extra_holidays(path: str | Path | None) -> frozenset[str]:
    """Extra closure dates from a JSON list file (typhoon days, newly announced holidays)."""
    if not path:
        return frozenset()
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return frozenset(date.fromisoformat(str(v)).isoformat() for v in raw)


def trading_dates(
    start: str,
    end: str,
    *,
    holidays: Iterable[str] = TW_EXCHANGE_HOLIDAYS,
) -> list[str]:
    """Oldest-first weekdays in [start, end] that are not known exchange holidays."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    skip = set(holidays)
    out: list[str] = []
    day = first
    while day <= last:
        iso = day.isoformat()
        if day.weekday() < 5 and iso not in skip:
            out.append(iso)
        day += timedelta(days=1)
    return out


def last_n_trading_dates(end: str, count: int, *, holidays: Iterable[str] = TW_EXCHANGE_HOLIDAYS) -> list[str]:
    if count <= 0:
        raise ValueError("trading day count must be > 0")
    skip = set(holidays)
    out: list[str] = []
    day = date.fromisoformat(end)
    while len(out) < count:
        if day.weekday() < 5 and day.isoformat() not in skip:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(out)


def resolve_dates(
    *,
    start_date: str | None,
    end_date: str | None,
    trading_days: int | None,
    now_iso: str,
    holidays: Iterable[str] = TW_EXCHANGE_HOLIDAYS,
) -> list[str]:
    """Expand CLI options into the per-date request list (one request per trading day)."""
    end = end_date or latest_published_trading_date(now_iso)
    if trading_days is not None:
        if start_date:
            raise ValueError("use either --trading-days or --start-date, not both")
        return last_n_trading_dates(end, trading_days, holidays=holidays)
    if not start_date:
        raise ValueError("a date range needs --start-date (or --trading-days)")
    if start_date > end:
        raise ValueError(f"start date {start_date} is after end date {end}")
    return trading_dates(start_date, end, holidays=holidays)


def two_year_range(now_iso: str) -> tuple[str, str]:
    end = latest_published_trading_date(now_iso)
    start = (date.fromisoformat(end) - timedelta(days=TWO_YEARS_DAYS - 1)).isoformat()
    return start, end


def estimate(dates: Sequence[str], *, min_interval_seconds: float = 5.0) -> dict[str, Any]:
    return {
        "requests": len(dates),
        "min_interval_seconds": min_interval_seconds,
        "estimated_wall_seconds": len(dates) * min_interval_seconds,
        "estimated_wall_minutes": round(len(dates) * min_interval_seconds / 60, 1),
    }


class BackfillLedger:
    """Per-source record of completed dates so an interrupted backfill never refetches them."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.done: dict[str, dict[str, Any]] = {}
        if self.path.is_file():
            self.done = dict(json.loads(self.path.read_text(encoding="utf-8")).get("completed", {}))

    def is_done(self, trade_date: str) -> bool:
        return trade_date in self.done

    def mark(self, trade_date: str, *, outcome: str, run_id: str) -> None:
        self.done[trade_date] = {"outcome": outcome, "run_id": run_id}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"completed": self.done}, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


@dataclass
class BackfillResult:
    source_id: str
    requested: int = 0
    fetched: list[str] = field(default_factory=list)
    holidays_confirmed: list[str] = field(default_factory=list)
    skipped_already_done: list[str] = field(default_factory=list)
    stopped_reason: str | None = None
    stopped_at: str | None = None

    @property
    def complete(self) -> bool:
        return self.stopped_reason is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "dates_requested": self.requested,
            "fetched": len(self.fetched),
            "holidays_confirmed": self.holidays_confirmed,
            "skipped_already_done": len(self.skipped_already_done),
            "complete": self.complete,
            "stopped_reason": self.stopped_reason,
            "stopped_at": self.stopped_at,
        }


def run_backfill(
    runner: CollectorRunner,
    source_id: str,
    dates: Sequence[str],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime] | None = None,
    ledger_path: Path | str | None = None,
    status_only: bool = False,
) -> BackfillResult:
    """Fetch each date once (one request, one bundle), oldest first, resuming from the ledger."""
    if source_id not in BACKFILL_SOURCES:
        raise ValueError(f"{source_id!r} does not support backfill; use one of {sorted(BACKFILL_SOURCES)}")
    if status_only and source_id not in STATUS_SOURCES:
        raise ValueError("status recollection requires a TWSE/TPEx all-market price source")
    policy = runner.config.get_source(source_id)
    max_span = policy.raw_config.get("backfill_max_span_days")
    if max_span and dates:
        span = (date.fromisoformat(max(dates)) - date.fromisoformat(min(dates))).days + 1
        if span > int(max_span):
            raise ValueError(f"{source_id} backfill spans {span} days, more than backfill_max_span_days={max_span}")
    interval = max(5.0, float(policy.min_interval_seconds)) if status_only else float(policy.min_interval_seconds)
    ledger = BackfillLedger(ledger_path or runner.root_dir / "state" / ("status-recollect" if status_only else "backfill") / f"{source_id}.json")
    if status_only and len(set(dates) | set(ledger.done)) > STATUS_MAX_DATES:
        raise ValueError("status recollection ledger is capped at 600 dates per venue")
    if source_id == MONTHLY_SOURCE:
        dates = sorted(set(d[:7] for d in dates))
        for month in dates:
            resolve_months(month, month)
    result = BackfillResult(source_id=source_id, requested=len(dates))
    requested_any = False
    for trade_date in dates:
        if ledger.is_done(trade_date):
            result.skipped_already_done.append(trade_date)
            continue
        if status_only:
            # Recover a crash between durable bundle publication and ledger
            # acknowledgement without requesting the exchange again.
            from .bundle import verify_bundle_directory

            published = False
            for path in (runner.root_dir / "bundles" / source_id).glob(f"*/status-recollect-{trade_date}"):
                manifest = verify_bundle_directory(path)
                rows = [json.loads(line) for line in (path / "items.jsonl").read_text().splitlines()]
                if (manifest.get("status") == "complete" and len(rows) == 1
                        and rows[0].get("schema_version") == "tw_market_status_capture.v1"
                        and rows[0].get("trade_date") == trade_date):
                    ledger.mark(trade_date, outcome="fetched", run_id=f"status-recollect-{trade_date}")
                    result.skipped_already_done.append(trade_date)
                    published = True
                    break
            if published:
                continue
        if (requested_any or status_only) and interval > 0:
            sleep_fn(interval)  # one connection, >= min_interval between requests across per-date runs
        requested_any = True
        run_id = f"{'status-recollect' if status_only else 'backfill'}-{trade_date}"
        stamp = now_fn() if now_fn else None
        try:
            outcome = runner.run_source(
                source_id, run_id=run_id, started_at=stamp, finished_at=stamp,
                collect_kwargs={"dates": [trade_date], **({"status_only": True, "symbols_filter": None} if status_only else {})},
            )
        except (SourcePausedError, FetchAccessBlockedError, FetchBackendUnavailableError) as exc:
            result.stopped_reason, result.stopped_at = f"{type(exc).__name__}: {exc}", trade_date
            break
        reason = outcome.bundle.manifest.get("reason")
        if outcome.status == "complete":
            # The current month is still growing: refresh it on the next invocation.
            current_month = (stamp or datetime.now(timezone.utc)).strftime("%Y-%m")
            if source_id != MONTHLY_SOURCE or trade_date < current_month:
                ledger.mark(trade_date, outcome="fetched", run_id=run_id)
            result.fetched.append(trade_date)
        elif outcome.status == "partial" and reason == "no_data_for_date":
            ledger.mark(trade_date, outcome="no_data", run_id=run_id)
            result.holidays_confirmed.append(trade_date)
        else:
            result.stopped_reason = f"{outcome.status}:{reason}"
            result.stopped_at = trade_date
            break
    return result


def corporate_action_main(argv: Sequence[str] | None = None) -> int:
    """Explicit operator invocation on the installed collector; disabled policy refuses."""
    import argparse
    from .config import load_collector_config
    from .privacy import AuthorHasher

    parser = argparse.ArgumentParser(description="Bounded official Taiwan corporate-action backfill")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--salt-file", type=Path, required=True)
    parser.add_argument("--start-date", default="2024-11-11")
    parser.add_argument("--end-date", required=True)
    parser.add_argument(
        "--window-days",
        type=int,
        default=CORPORATE_ACTION_MAX_WINDOW_DAYS,
        help=f"Maximum calendar days per consecutive window (1..{CORPORATE_ACTION_MAX_WINDOW_DAYS}, default {CORPORATE_ACTION_MAX_WINDOW_DAYS})",
    )
    args = parser.parse_args(argv)
    runner = CollectorRunner(load_collector_config(args.policy), root_dir=args.root,
                             hasher=AuthorHasher.from_file(args.salt_file))
    result = run_corporate_action_backfill(
        runner,
        start_date=args.start_date,
        end_date=args.end_date,
        max_window_days=args.window_days,
    )
    print(json.dumps(result, sort_keys=True))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(corporate_action_main())
