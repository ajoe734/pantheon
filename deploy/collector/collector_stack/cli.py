"""CLI entrypoint for the third-location collector stack (SD §6)."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Sequence

from .backfill import (
    BACKFILL_SOURCES,
    MONTHLY_SOURCE,
    TW_EXCHANGE_HOLIDAYS,
    estimate,
    load_extra_holidays,
    resolve_dates,
    resolve_months,
    run_backfill,
    recollection_dates,
    STATUS_SOURCES,
    two_year_range,
)
from .bundle import pack_bundles, prune_bundles, utc_iso
from .config import DEFAULT_POLICY_PATH, CollectorConfig, CollectorConfigError, load_collector_config
from .privacy import AuthorHasher
from .runner import (
    VOLUME_COMPONENTS_RUN_PREFIX,
    VOLUME_COMPONENTS_SOURCE,
    CollectorRunner,
    parse_volume_component_symbols,
    validate_volume_component_run_id,
)
from .spiders import TWSE_VOLUME_COMPONENT_REPORTS


CLOSE_CAPTURE_LOCK = Path("state") / "close-capture.lock"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@contextmanager
def _close_capture_running(root_dir: Path | str) -> Iterator[None]:
    """Mark a close capture as running so pack-bundles stands aside. Never a reason to skip the capture."""
    handle = None
    try:
        path = Path(root_dir) / CLOSE_CAPTURE_LOCK
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a")
        # Shared, and the packer only probes it for an instant, so this never waits on a pack run.
        fcntl.flock(handle, fcntl.LOCK_SH)
    except OSError as exc:
        logging.getLogger("collector_stack.cli").warning("close capture marker unavailable: %s", exc)
    try:
        yield
    finally:
        if handle is not None:
            handle.close()


def _close_capture_reason(root_dir: Path | str) -> str | None:
    """Why packing must not run now: the weekday close window (Taipei), or a capture still holding its marker."""
    from .runner import FINAL_TICK_GRACE_END, TAIPEI, WINDOW_START

    local = _utcnow().astimezone(TAIPEI)
    if local.weekday() < 5 and WINDOW_START <= local.time() < FINAL_TICK_GRACE_END:
        return "close_capture_window"
    try:
        with (Path(root_dir) / CLOSE_CAPTURE_LOCK).open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return None
    except BlockingIOError:
        return "close_capture_running"
    return None


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _add_range_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--start-month", default=None, help="First TAIEX month YYYY-MM (2012-01 or later)")
    p.add_argument("--end-month", default=None, help="Last TAIEX month YYYY-MM (defaults to current UTC month)")
    p.add_argument("--start-date", default=None, help="First trade date YYYY-MM-DD")
    p.add_argument("--end-date", default=None, help="Last trade date (default: newest published trading day)")
    p.add_argument("--trading-days", type=int, default=None, help="Last N trading days instead of a start date")


def _run_volume_components(parser: argparse.ArgumentParser, args: argparse.Namespace,
                           config: CollectorConfig) -> int:
    if args.source != VOLUME_COMPONENTS_SOURCE:
        parser.error(f"--volume-components is only supported for {VOLUME_COMPONENTS_SOURCE}")
    symbols, problem = parse_volume_component_symbols(
        [s.strip() for s in (args.symbols or "").split(",") if s.strip()]
    )
    if problem == "invalid_symbol_list":
        parser.error("--volume-components received invalid --symbols; no request was made")
    if not symbols:
        parser.error("--volume-components requires --symbols; the whole market is never collected")
    if args.start_month or args.end_month or not (args.start_date or args.trading_days):
        parser.error("--volume-components requires --start-date or --trading-days")
    try:
        dates = resolve_dates(start_date=args.start_date, end_date=args.end_date,
                              trading_days=args.trading_days, now_iso=utc_iso())
    except ValueError as exc:
        parser.error(str(exc))
    if not dates:
        parser.error("no trading date in the requested range")
    cap = config.get_source(args.source).max_requests_per_run
    requests = len(dates) * len(TWSE_VOLUME_COMPONENT_REPORTS)
    if requests > cap:
        parser.error(f"{requests} report requests exceed max_requests_per_run={cap}; no request was made")
    run_id = args.run_id or _utcnow().strftime(f"{VOLUME_COMPONENTS_RUN_PREFIX}%Y%m%dT%H%M%SZ")
    try:
        validate_volume_component_run_id(run_id)
    except CollectorConfigError as exc:
        parser.error(str(exc))
    runner = CollectorRunner(config, root_dir=args.root_dir, hasher=AuthorHasher.from_file(args.salt_file))
    outcome = runner.run_volume_components(run_id=run_id, dates=dates, symbols_filter=symbols)
    rows = [json.loads(line) for line in outcome.bundle.items_path.read_text(encoding="utf-8").splitlines()]
    print(json.dumps({
        "source_id": outcome.source_id,
        "run_id": outcome.run_id,
        "status": outcome.status,
        "dates": dates,
        "bundle_dates": sorted({str(row["trade_date"]) for row in rows if row.get("trade_date")}),
        "items": len(rows),
        "missing_symbols": sorted(set(symbols) - {row["symbol"] for row in rows}),
        "bundle_dir": str(outcome.bundle.bundle_dir),
        "bundle_sha256": outcome.bundle.manifest["bundle_sha256"],
    }, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="collector_stack",
        description="Third-location collector stack for Pantheon strategy discovery (SD §6)",
    )
    parser.add_argument(
        "--policy-file",
        default=str(DEFAULT_POLICY_PATH),
        help="Path to fetch-policy.json",
    )
    parser.add_argument(
        "--root-dir",
        default="/data",
        help="Collector data directory containing bundles/, state/, and library/",
    )
    parser.add_argument(
        "--salt-file",
        default=None,
        help="Path to host-local HMAC salt file (defaults to /run/secrets/author_hmac_salt)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate-config", help="Validate fetch-policy.json and startup safety rules")

    run_p = sub.add_parser("run", help="Run one collector source and write a bundle")
    run_p.add_argument("--source", required=True, help="Source ID from fetch-policy.json")
    run_p.add_argument("--run-id", default=None, help="Explicit run ID (defaults to UTC timestamp)")
    run_p.add_argument(
        "--volume-components", action="store_true",
        help="One-off run of the TWSE odd-lot, fixed-price and block volume reports (needs --symbols and dates)",
    )
    run_p.add_argument("--symbols", default=None, help="Comma-separated minute-bar symbols for --volume-components")

    _add_range_args(run_p)
    bf = sub.add_parser(
        "backfill",
        help="Resumable exchange backfill (one request per day or TAIEX month, >= 5s apart)",
    )
    bf.add_argument("--source", required=True, help="TWSE/TPEx history, index/breadth, TAIEX or T86 source ID")
    bf.add_argument("--two-years", action="store_true", help="Backfill the last two years")
    _add_range_args(bf)
    bf.add_argument("--holidays-file", default=None, help="JSON list of extra closure dates (YYYY-MM-DD)")
    bf.add_argument("--dry-run", action="store_true", help="Print request count and wall-clock only")

    rc = sub.add_parser("recollect-status", help="Opt-in bounded historical status-only recollection")
    rc.add_argument("--source", required=True, choices=sorted(STATUS_SOURCES))
    rc.add_argument("--inventory-file", required=True, type=Path)
    rc.add_argument("--max-dates", type=int, default=10, help="At most 10 dates per foreground batch (cap 50)")
    rc.add_argument("--dry-run", action="store_true")

    cc_p = sub.add_parser(
        "capture-close",
        help="Capture today's TWSE+TPEx all-stock close (14:40-23:00 Taipei window; timer retries)",
    )
    cc_p.add_argument(
        "--now",
        default=None,
        help="Explicit ISO-8601 timestamp override for close-window evaluation",
    )

    rl_p = sub.add_parser(
        "refresh-listing",
        help="Refresh the security listing for a trading day and publish bundles/security-listing.jsonl",
    )
    rl_p.add_argument("--date", default=None, help="Trading day YYYY-MM-DD (default: today, Asia/Taipei)")

    prune_p = sub.add_parser("prune", help="Prune bundles older than raw_retention_days (90 days)")
    prune_p.add_argument("--max-age-days", type=int, default=None)

    pack_p = sub.add_parser(
        "pack-bundles",
        help="Pack raw files of archive_sources bundles older than archive_after_days (no-op without archive_sources)",
    )
    pack_p.add_argument("--max-bundles", type=_positive_int, default=200, help="Bundles packed per run")
    pack_p.add_argument("--max-seconds", type=_positive_int, default=3600, help="Wall-clock cap of the run")

    serve_p = sub.add_parser(
        "serve-bundles",
        help="Read-only HTTP reader for status.json and bundles/, including packed raw files (internal network only)",
    )
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8081)

    sub.add_parser("status", help="Print current collector status.json")

    args = parser.parse_args(argv)
    config = load_collector_config(args.policy_file)

    if args.command == "validate-config":
        print(
            json.dumps(
                {
                    "status": "valid",
                    "schema_version": config.schema_version,
                    "collector_version": config.collector_version,
                    "source_count": len(config.sources),
                    "enabled_sources": sorted(
                        sid for sid, p in config.sources.items() if p.enabled
                    ),
                    "disabled_sources": sorted(
                        sid for sid, p in config.sources.items() if not p.enabled
                    ),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.command == "prune":
        max_days = args.max_age_days or config.raw_retention_days
        pruned = prune_bundles(
            args.root_dir, max_age_days=max_days, archive_sources=config.archive_sources,
            archive_retention_days=config.archive_retention_days,
        )
        report = {
            "status": "pruned",
            "max_age_days": max_days,
            "removed_count": len(pruned.removed),
            "removed_paths": [str(p) for p in pruned.removed],
        }
        if config.archive_sources:
            report.update(
                archive_retention_days=config.archive_retention_days,
                unpacked_retained_count=len(pruned.unpacked_retained),
                unpacked_retained_paths=[str(p) for p in pruned.unpacked_retained[:50]],
            )
        if pruned.damaged:
            report.update(status="damaged_evidence_kept", damaged_paths=[str(p) for p in pruned.damaged[:50]])
        print(json.dumps(report, indent=2))
        return 2 if pruned.damaged else 0

    if args.command == "pack-bundles":
        packed = pack_bundles(
            args.root_dir, sources=config.archive_sources, min_age_days=config.archive_after_days,
            max_bundles=args.max_bundles, max_seconds=args.max_seconds, now=_utcnow(),
            stop_reason=lambda: _close_capture_reason(args.root_dir),
        )
        print(json.dumps(packed.to_dict(), indent=2, sort_keys=True))
        return 2 if packed.failed_count else 0

    if args.command == "serve-bundles":
        from .bundle_server import ReadOnlyBundleServer, make_http_server

        try:
            reader = ReadOnlyBundleServer(args.root_dir, bearer_token=os.environ.get("COLLECTOR_BUNDLE_TOKEN", ""))
        except ValueError as exc:
            parser.error(f"COLLECTOR_BUNDLE_TOKEN: {exc}")
        with make_http_server(reader, host=args.host, port=args.port) as httpd:
            httpd.serve_forever()
        return 0

    if args.command == "status":
        status_path = Path(args.root_dir) / "status.json"
        if status_path.is_file():
            print(status_path.read_text(encoding="utf-8"))
        else:
            print(json.dumps({"updated_at": utc_iso(), "sources": {}}, indent=2))
        return 0

    if args.command == "recollect-status":
        try:
            dates = recollection_dates(json.loads(args.inventory_file.read_text()), args.source)
            if not 1 <= args.max_dates <= 50:
                raise ValueError("max-dates must be 1..50")
        except (ValueError, KeyError, TypeError) as exc:
            parser.error(str(exc))
        from .backfill import BackfillLedger
        from .state import recollection_lock

        ledger_path = Path(args.root_dir) / "state" / "status-recollect" / f"{args.source}.json"
        ledger = BackfillLedger(ledger_path)
        pending = [d for d in dates if not ledger.is_done(d)]
        plan = {"source_id": args.source, "dates": pending, "batch_dates": pending[:args.max_dates],
                **estimate(pending, min_interval_seconds=max(5, config.get_source(args.source).min_interval_seconds))}
        if args.dry_run:
            print(json.dumps(plan, indent=2, sort_keys=True))
            return 0
        # No timer, startup hook or deployment invokes this command. Operator
        # authorization for the hosted run remains a separate release step.
        with recollection_lock(ledger_path.parent):
            ledger = BackfillLedger(ledger_path)
            batch = [d for d in dates if not ledger.is_done(d)][:args.max_dates]
            runner = CollectorRunner(config, root_dir=args.root_dir, hasher=AuthorHasher.from_file(args.salt_file))
            result = run_backfill(runner, args.source, batch, status_only=True, ledger_path=ledger_path)
        print(json.dumps({"plan": plan, "result": result.to_dict()}, indent=2, sort_keys=True))
        return 0 if result.complete else 2

    if args.command == "refresh-listing":
        from datetime import timedelta

        now_dt = datetime.now(timezone.utc)
        day = args.date or (now_dt + timedelta(hours=8)).date().isoformat()
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError as exc:
            parser.error(str(exc))
        runner = CollectorRunner(config, root_dir=args.root_dir, hasher=AuthorHasher.from_file(args.salt_file))
        result = runner.refresh_listing_for_day(day, now=now_dt)
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
        return 0 if result.get("ok") else 2

    if args.command == "capture-close":
        from .runner import capture_post_close_suspension, capture_same_day_close, capture_volume_components

        try:
            now_dt = (
                datetime.fromisoformat(args.now.replace("Z", "+00:00"))
                if args.now
                else datetime.now(timezone.utc)
            )
        except ValueError as exc:
            parser.error(str(exc))
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        tick_start = time.monotonic()  # ``now_dt`` names this moment
        runner = CollectorRunner(config, root_dir=args.root_dir, hasher=AuthorHasher.from_file(args.salt_file))
        runner.tick_clock_start = tick_start  # a price refusal is dated from when it arrived
        with _close_capture_running(args.root_dir):
            result = capture_same_day_close(runner, now=now_dt)
            # SOURCE-TW-SUSPENSION-SAME-DAY-COVERAGE: same tick, same process, after the price close.
            try:
                suspension = capture_post_close_suspension(
                    runner, now=now_dt,
                    after_requests=any(v == "captured" or v.startswith(("retry:", "failed:")) for v in result.sources.values()),
                )
                suspension_payload = suspension.to_dict()
                suspension_retry = suspension.retry_needed
            except Exception as exc:  # noqa: BLE001 - never suppress an already-captured price-close result
                suspension_payload = {
                    "trade_date": result.trade_date,
                    "state": f"failed:{type(exc).__name__}",
                    "sources": {},
                }
                suspension_retry = True
            try:
                components = capture_volume_components(runner, now=now_dt, clock_start=tick_start)
                components_payload = components.to_dict()
                components_retry = components.retry_needed
            except Exception as exc:  # noqa: BLE001 - same rule as above
                components_payload = {"trade_date": result.trade_date, "state": f"failed:{type(exc).__name__}",
                                      "sources": {}}
                components_retry = True
        payload = result.to_dict()
        payload["post_close_suspension"] = suspension_payload
        if components_payload["state"] not in {"outside_window", "not_trading_day"}:
            payload["volume_components"] = components_payload
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 2 if result.retry_needed or suspension_retry or components_retry else 0

    if args.command == "backfill":
        now_iso = utc_iso()
        holidays = TW_EXCHANGE_HOLIDAYS | load_extra_holidays(args.holidays_file)
        try:
            if args.source == MONTHLY_SOURCE:
                if args.two_years or args.start_date or args.end_date or args.trading_days is not None:
                    raise ValueError("TAIEX monthly backfill uses --start-month / --end-month only")
                if not args.start_month:
                    raise ValueError("TAIEX monthly backfill requires --start-month")
                dates = resolve_months(args.start_month, args.end_month or now_iso[:7])
            elif args.start_month or args.end_month:
                raise ValueError("month options require the TAIEX history source")
            elif args.two_years:
                start, end = two_year_range(now_iso)
                dates = resolve_dates(start_date=start, end_date=args.end_date or end,
                                      trading_days=None, now_iso=now_iso, holidays=holidays)
            else:
                dates = resolve_dates(start_date=args.start_date, end_date=args.end_date,
                                      trading_days=args.trading_days, now_iso=now_iso, holidays=holidays)
        except ValueError as exc:
            parser.error(str(exc))
        if args.source not in BACKFILL_SOURCES:
            parser.error(f"backfill supports only {sorted(BACKFILL_SOURCES)}")
        policy = config.get_source(args.source)
        plan = {"source_id": args.source, "first_date": dates[0] if dates else None,
                "last_date": dates[-1] if dates else None,
                **estimate(dates, min_interval_seconds=policy.min_interval_seconds)}
        if args.dry_run:
            print(json.dumps(plan, indent=2, sort_keys=True))
            return 0
        runner = CollectorRunner(config, root_dir=args.root_dir, hasher=AuthorHasher.from_file(args.salt_file))
        result = run_backfill(runner, args.source, dates)
        print(json.dumps({"plan": plan, "result": result.to_dict()}, indent=2, sort_keys=True))
        return 0 if result.complete else 2

    if args.command == "run" and args.volume_components:
        return _run_volume_components(parser, args, config)
    if args.command == "run" and args.symbols is not None:
        parser.error("--symbols is only used with --volume-components")

    if args.command == "run":
        hasher = AuthorHasher.from_file(args.salt_file)
        runner = CollectorRunner(
            config,
            root_dir=args.root_dir,
            hasher=hasher,
        )
        run_id = args.run_id or datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%SZ")
        collect_kwargs = None
        if args.start_date or args.end_date or args.trading_days or args.start_month or args.end_month:
            if args.source not in BACKFILL_SOURCES:
                parser.error(f"date range options are only supported for {sorted(BACKFILL_SOURCES)}")
            try:
                if args.source == MONTHLY_SOURCE:
                    if args.start_date or args.end_date or args.trading_days is not None or not args.start_month:
                        raise ValueError("TAIEX ranges require --start-month / --end-month only")
                    run_dates = resolve_months(args.start_month, args.end_month or utc_iso()[:7])
                elif args.start_month or args.end_month:
                    raise ValueError("month options require the TAIEX history source")
                else:
                    run_dates = resolve_dates(
                        start_date=args.start_date, end_date=args.end_date,
                        trading_days=args.trading_days, now_iso=utc_iso(),
                    )
            except ValueError as exc:
                parser.error(str(exc))
            cap = config.get_source(args.source).max_requests_per_run
            if len(run_dates) > cap:
                parser.error(
                    f"{len(run_dates)} trading dates exceed max_requests_per_run={cap} for a single run; "
                    "no request was made. Use the resumable `backfill` command (per-date bundles, "
                    "ledger-based resume) for large ranges."
                )
            collect_kwargs = {"dates": run_dates}
        outcome = runner.run_source(args.source, run_id=run_id, collect_kwargs=collect_kwargs)
        print(
            json.dumps(
                {
                    "source_id": outcome.source_id,
                    "run_id": outcome.run_id,
                    "status": outcome.status,
                    "skipped_items": outcome.skipped_count,
                    "reason": outcome.bundle.manifest.get("reason"),
                    "bundle_dir": str(outcome.bundle.bundle_dir),
                    "bundle_sha256": outcome.bundle.manifest["bundle_sha256"],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
