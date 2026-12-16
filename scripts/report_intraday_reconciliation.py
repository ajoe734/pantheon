#!/usr/bin/env python3
"""Read-only intraday (tw_price_1m) vs official daily reconciliation report.

Evaluates every stored symbol-day with ``write=False``: nothing in the minute store,
the reconciliation sidecar or ``tw_price_daily`` is created, changed or deleted.
Reports per-outcome counts and the pass rate over the first N trading days of real
data (default 10 = two weeks). A rate below the threshold is reported to the operator;
tolerances are never widened.

``official_read_diagnostics`` explains absent official rows (counts only) and changes no outcome:
``lines`` covers every run file line of the snapshot; ``target_missing_rows`` covers the symbol
universe over the window days. Neither is measured under the ``daily_bars`` reader.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.source_ingestion.intraday_reconcile import (  # noqa: E402
    OfficialDaily,
    load_config,
    pass_rate_summary,
    reconcile_day,
)
from services.source_ingestion.intraday_store import IntradayStore, NORMALIZED_DIR  # noqa: E402

MISSING_EXAMPLE_LIMIT = 100


def _manifest_symbols(store: IntradayStore, day: str) -> set[str]:
    manifest = store.read_manifest(day) or {}
    return set((manifest.get("symbols") or {}))


def _official_diagnostics(official: OfficialDaily, universe: list[str], window: list[str]) -> dict:
    measured = official.line_counts is not None
    by_cause: dict[str, int] = {}
    examples: list[dict[str, str]] = []
    for day in window:
        for symbol in universe:
            if official.rows_for(symbol, day):
                continue
            if not measured:
                cause = "not_measured"
            elif day not in official.dates_present:
                # no readable line carries this date; a skipped line may still name the symbol-day
                cause = official.skip_cause(symbol, day) or "official_date_absent"
            else:
                cause = official.skip_cause(symbol, day) or "no_source_line"
            by_cause[cause] = by_cause.get(cause, 0) + 1
            if len(examples) < MISSING_EXAMPLE_LIMIT:
                examples.append({"symbol": symbol, "session_date": day, "cause": cause})
    total = sum(by_cause.values())
    return {
        "measured": measured,
        "lines": dict(official.line_counts) if measured else None,
        "unattributed_skipped_lines": official.unattributed_skips if measured else None,
        "target_missing_rows": {
            "count": total,
            "by_cause": dict(sorted(by_cause.items())),
            "examples": examples,
            "examples_truncated": total > len(examples),
        },
    }


def build_report(store_root: Path, official_root: Path, config: Path | None, days: int | None,
                 symbols: list[str] | None = None) -> dict:
    cfg = load_config(config)
    store = IntradayStore(store_root)
    day_root = store.root / NORMALIZED_DIR
    all_days = sorted(p.name for p in day_root.iterdir() if (p / "manifest.json").exists()) if day_root.is_dir() else []
    # Intended universe: explicit --symbols, else every symbol the minute store has an entry for
    # on any day. Intended dates: stored dates plus official trading dates from the first stored
    # day on, so absent symbol entries and wholly absent day manifests surface as minute_missing
    # instead of silently dropping out. Official symbols outside the universe are not pulled in.
    universe = sorted({s.upper() for s in symbols} if symbols else
                      set().union(*(_manifest_symbols(store, d) for d in all_days)) if all_days else set())
    official = OfficialDaily.from_snapshot(
        official_root,
        diagnose_symbols=universe,
        diagnose_since=all_days[0] if all_days else None,
    )
    # Empty minute store: an explicit intended universe still owes minute_missing for every
    # official day, so the window starts at the earliest official date; with no explicit
    # universe there is nothing intended to report.
    if all_days:
        first = all_days[0]
    else:
        first = min(official.dates_present, default=None) if universe else None
    all_dates = sorted(set(all_days) | {d for d in official.dates_present if first and d >= first})
    window = all_dates[: days if days is not None else cfg.pass_rate_window_days]
    results, per_day = [], {}
    for day in window:
        day_results = reconcile_day(store, official, day, cfg, symbols=universe, write=False)
        results.extend(day_results)
        per_day[day] = pass_rate_summary(day_results, cfg)["outcome_counts"]
    failing = [r.to_dict() for r in results if r.outcome not in ("pass", "pending_official", "minute_missing", "not_applicable")]
    return {
        "read_only": True,
        "config_hash": cfg.config_hash,
        "tolerances": cfg.tolerances(),
        "window_trading_days": window,
        "days_available": len(all_dates),
        "stored_days": len(all_days),
        "symbol_universe": universe,
        "summary": pass_rate_summary(results, cfg),
        "per_day_outcomes": per_day,
        "non_pass": failing,
        "official_read_diagnostics": _official_diagnostics(official, universe, window),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--store-root", required=True, type=Path)
    ap.add_argument("--official-root", required=True, type=Path)
    ap.add_argument("--config", type=Path)
    ap.add_argument("--symbols", nargs="+", help="explicit intended symbol universe (default: all stored symbols)")
    ap.add_argument("--days", type=int, help="first N trading days with data (default: config window)")
    ap.add_argument("--output", type=Path, help="write report JSON here instead of stdout")
    args = ap.parse_args(argv)
    report = build_report(args.store_root, args.official_root, args.config, args.days, args.symbols)
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
