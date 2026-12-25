#!/usr/bin/env python3
"""Offline read-only harness measuring active-universe schedule phases.

Intended to run either in a repository checkout or piped via stdin into the
currently deployed ``source-ingest`` container (no network, no writes, bounded
memory):

    docker compose exec -T source-ingest python -B - --run-date 2026-12-23 \\
        < scripts/measure_active_universe_schedule.py

Reads ``ingest_schedule_store.jsonl`` directly with ``open(..., "rb")`` instead
of constructing ``JsonlIngestScheduleStore`` (which creates/locks ``.lock``),
and never instantiates ``DailyBarsStore`` (which may invoke write-side repairs).
Compatible with both the deployed ``active_universe.py`` (without
``phase_timing``) and updated builds (with ``phase_timing``).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import resource
import sys
import time
from typing import Any, Mapping, Sequence

# Stdin-safe repo root setup: only touch sys.path when invoked from a real file.
if "__file__" in globals():
    _SCRIPT_PATH = Path(__file__)
    if _SCRIPT_PATH.is_file():
        _REPO_ROOT = str(_SCRIPT_PATH.resolve().parents[1])
        if _REPO_ROOT not in sys.path:
            sys.path.insert(0, _REPO_ROOT)

SCHEMA_VERSION = "active_universe_schedule_measurement.v1"
DEFAULT_ACTIVE_SYMBOLS = "2330.TW,2330.TWSE,2317.TWSE,0050.TWSE"
FUNDAMENTALS_PROFILES: tuple[tuple[str, str], ...] = (
    ("tw-finmind-monthly-revenue", "tw_monthly_revenue"),
    ("tw-finmind-quarterly-statements", "tw_financial_statement"),
    ("tw-finmind-valuation", "tw_valuation_bwibbu"),
)


def _cgroup_memory_snapshot(cgroup_dir: Path = Path("/sys/fs/cgroup")) -> dict[str, float | None]:
    def _read_mb(name: str) -> float | None:
        try:
            raw = (cgroup_dir / name).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not raw or raw == "max" or not raw.isdigit():
            return None
        return round(int(raw) / (1024.0 * 1024.0), 2)

    current_mb = _read_mb("memory.current")
    max_mb = _read_mb("memory.max")
    peak_mb = _read_mb("memory.peak")
    headroom_mb = (
        round(max_mb - current_mb, 2)
        if current_mb is not None and max_mb is not None
        else None
    )
    return {
        "cgroup_memory_current_mb": current_mb,
        "cgroup_memory_max_mb": max_mb,
        "cgroup_memory_peak_mb": peak_mb,
        "cgroup_memory_headroom_mb": headroom_mb,
    }


def _memory_snapshot() -> dict[str, float | None]:
    ru_maxrss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_rss_mb = round(float(ru_maxrss_kb) / 1024.0, 2) if sys.platform != "darwin" else round(float(ru_maxrss_kb) / (1024.0 * 1024.0), 2)
    vm_rss_mb: float | None = None
    vm_hwm_mb: float | None = None
    status_path = Path("/proc/self/status")
    try:
        text = status_path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                vm_rss_mb = round(int(parts[1]) / 1024.0, 2)
        elif line.startswith("VmHWM:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                vm_hwm_mb = round(int(parts[1]) / 1024.0, 2)
    return {
        "peak_rss_mb": peak_rss_mb,
        "vm_rss_mb": vm_rss_mb,
        "vm_hwm_mb": vm_hwm_mb,
        **_cgroup_memory_snapshot(),
    }


def _stat_file_metadata(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError as exc:
        return {"path": str(path), "exists": False, "size_bytes": None, "error": type(exc).__name__}
    return {"path": str(path), "exists": True, "size_bytes": int(st.st_size)}


def _scan_watermarks_readonly(
    schedule_store_path: Path,
    target_connectors: Sequence[str],
) -> tuple[dict[str, str | None], dict[str, Any]]:
    wanted = tuple(target_connectors)
    wanted_set = set(wanted)
    raw_values: dict[str, str | None] = {cid: None for cid in wanted}
    updated_at: dict[str, str | None] = {cid: None for cid in wanted}
    present: dict[str, bool] = {cid: False for cid in wanted}
    started = time.monotonic()
    size_bytes: int | None = None
    line_count = 0
    watermark_rows_seen = 0
    truncated_tail = False
    exists = False
    error: str | None = None
    try:
        st = schedule_store_path.stat()
        size_bytes = int(st.st_size)
        exists = True
        with schedule_store_path.open("rb") as handle:
            while line := handle.readline():
                if not line.endswith(b"\n"):
                    truncated_tail = True
                    break
                line_count += 1
                if b'"source_watermark"' not in line:
                    continue
                watermark_rows_seen += 1
                try:
                    entry = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if entry.get("record_type") != "source_watermark":
                    continue
                payload = entry.get("payload")
                if not isinstance(payload, Mapping):
                    continue
                cid = str(payload.get("connector_id") or "")
                if cid not in wanted_set:
                    continue
                present[cid] = True
                value = payload.get("value")
                raw_values[cid] = value if isinstance(value, str) else None
                raw_updated = payload.get("updated_at")
                updated_at[cid] = str(raw_updated) if raw_updated not in (None, "") else None
    except FileNotFoundError:
        exists = False
    except OSError as exc:
        error = type(exc).__name__
    scan_ms = round((time.monotonic() - started) * 1000.0, 3)
    connectors_meta = {
        cid: {
            "present": present[cid],
            "value_bytes": len(raw_values[cid].encode("utf-8")) if raw_values[cid] is not None else 0,
            "updated_at": updated_at[cid],
        }
        for cid in wanted
    }
    meta: dict[str, Any] = {
        "path": str(schedule_store_path),
        "exists": exists,
        "size_bytes": size_bytes,
        "line_count": line_count,
        "watermark_rows_seen": watermark_rows_seen,
        "truncated_tail": truncated_tail,
        "scan_ms": scan_ms,
        "connectors": connectors_meta,
    }
    if error is not None:
        meta["error"] = error
    return raw_values, meta


def _summarize_gate_coverage(fanout: Mapping[str, Any], connector_id: str, dataset: str) -> dict[str, Any] | None:
    for job in fanout.get("jobs") or ():
        if not isinstance(job, Mapping):
            continue
        if job.get("connector_id") == connector_id and job.get("dataset") == dataset:
            gc = job.get("gate_coverage")
            if not isinstance(gc, Mapping):
                return None
            return {
                "status": gc.get("status"),
                "mode": gc.get("mode"),
                "reason": gc.get("reason"),
                "page_count": len(gc.get("page_symbols") or ()),
                "remaining_count": gc.get("remaining_count"),
                "worst_case_rows": gc.get("worst_case_rows"),
                "max_records": gc.get("max_records"),
            }
    return None


def _build_members(active_symbols: Sequence[str]) -> list[dict[str, Any]]:
    return [
        {
            "symbol": sym,
            "tier": "core_universe",
            "market": "TW",
            "reason": "paper_active",
            "metadata": {"mode": "paper", "status": "active"},
        }
        for sym in active_symbols
    ]


def measure_active_universe_schedule(
    *,
    data_dir: Path,
    market_data_root: Path,
    schedule_store_path: Path,
    run_date: str,
    active_symbols: Sequence[str],
    ranking_timeout_seconds: float | None = None,
    skip_all_rules: bool = False,
) -> dict[str, Any]:
    from services.source_ingestion import active_universe as au

    members = _build_members(active_symbols)
    start_mem = _memory_snapshot()

    store_files = {
        "connector_configs": _stat_file_metadata(data_dir / "connector_configs.jsonl"),
        "connector_schedules": _stat_file_metadata(data_dir / "connector_schedules.jsonl"),
        "security_listing": _stat_file_metadata(market_data_root.parent / "security-listing.jsonl"),
    }

    watermarks, watermark_meta = _scan_watermarks_readonly(
        schedule_store_path,
        tuple(au.FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.keys()),
    )
    after_wm_mem = _memory_snapshot()

    fp_started = time.monotonic()
    fp_error: str | None = None
    manifest_count: int | None = None
    latest_trade_date: str | None = None
    listing_fp_present = False
    try:
        fp = au._finmind_gate_store_fingerprint(market_data_root)
        listing_fp_present = fp[0] is not None
        if fp[1] is not None:
            manifest_count = int(fp[1][0])
            latest_trade_date = str(fp[1][1]) if fp[1][1] else None
    except Exception as exc:  # noqa: BLE001 - diagnostic harness reports errors cleanly
        fp_error = f"{type(exc).__name__}: {exc}"
    store_fingerprint_meta: dict[str, Any] = {
        "elapsed_ms": round((time.monotonic() - fp_started) * 1000.0, 3),
        "listing_present": listing_fp_present,
        "manifest_count": manifest_count,
        "latest_trade_date": latest_trade_date,
        "memory": _memory_snapshot(),
    }
    if fp_error is not None:
        store_fingerprint_meta["error"] = fp_error

    orig_timeout = au.FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS
    au.clear_finmind_gate_universe_cache()
    profile_calls: list[dict[str, Any]] = []
    all_rules_fanout: dict[str, Any] | None = None
    try:
        if ranking_timeout_seconds is not None:
            au.FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS = float(ranking_timeout_seconds)

        for connector_id, dataset in FUNDAMENTALS_PROFILES:
            rule = next(
                (
                    r
                    for r in au.DEFAULT_SOURCE_UPDATE_RULES
                    if r.connector_id == connector_id and r.dataset == dataset
                ),
                None,
            )
            if rule is None:
                profile_calls.append(
                    {
                        "connector_id": connector_id,
                        "dataset": dataset,
                        "error": "rule_not_found",
                    }
                )
                continue
            call_started = time.monotonic()
            fanout = au.build_active_universe_job_fanout(
                members,
                rules=[rule],
                run_date=run_date,
                market_data_storage_root=market_data_root,
                connector_watermarks=watermarks,
            )
            total_ms = round((time.monotonic() - call_started) * 1000.0, 3)
            entry: dict[str, Any] = {
                "connector_id": connector_id,
                "dataset": dataset,
                "total_ms": total_ms,
                "job_count": len(fanout.get("jobs") or ()),
                "skipped_count": len(fanout.get("skipped") or ()),
                "gate_coverage": _summarize_gate_coverage(fanout, connector_id, dataset),
                "phase_timing": fanout.get("phase_timing"),
                "memory": _memory_snapshot(),
            }
            profile_calls.append(entry)

        if not skip_all_rules:
            all_started = time.monotonic()
            combined = au.build_active_universe_job_fanout(
                members,
                rules=au.DEFAULT_SOURCE_UPDATE_RULES,
                run_date=run_date,
                market_data_storage_root=market_data_root,
                connector_watermarks=watermarks,
            )
            all_total_ms = round((time.monotonic() - all_started) * 1000.0, 3)
            combined_timing = combined.get("phase_timing")
            per_rule_ms: list[dict[str, Any]]
            per_rule_source: str
            if isinstance(combined_timing, Mapping) and isinstance(combined_timing.get("fanout_rules_ms"), list):
                per_rule_ms = list(combined_timing["fanout_rules_ms"])
                per_rule_source = "fanout_phase_timing"
            else:
                per_rule_ms = []
                per_rule_source = "individual_rule_calls"
                for rule in sorted(
                    au.DEFAULT_SOURCE_UPDATE_RULES,
                    key=lambda item: (item.priority, item.connector_id, item.dataset),
                ):
                    rule_started = time.monotonic()
                    single = au.build_active_universe_job_fanout(
                        members,
                        rules=[rule],
                        run_date=run_date,
                        market_data_storage_root=market_data_root,
                        connector_watermarks=watermarks,
                    )
                    per_rule_ms.append(
                        {
                            "connector_id": rule.connector_id,
                            "dataset": rule.dataset,
                            "elapsed_ms": round((time.monotonic() - rule_started) * 1000.0, 3),
                            "job_count": len(single.get("jobs") or ()),
                        }
                    )
            all_rules_fanout = {
                "total_ms": all_total_ms,
                "rule_count": len(au.DEFAULT_SOURCE_UPDATE_RULES),
                "job_count": len(combined.get("jobs") or ()),
                "skipped_count": len(combined.get("skipped") or ()),
                "phase_timing": combined_timing,
                "per_rule_source": per_rule_source,
                "per_rule_ms": per_rule_ms,
                "memory": _memory_snapshot(),
            }
    finally:
        au.FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS = orig_timeout
        au.clear_finmind_gate_universe_cache(wait_seconds=0.0)

    return {
        "schema_version": SCHEMA_VERSION,
        "measured_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "read_only": True,
        "network_used": False,
        "run_date": run_date,
        "active_symbols": list(active_symbols),
        "data_dir": str(data_dir),
        "market_data_root": str(market_data_root),
        "ranking_timeout_seconds": (
            float(ranking_timeout_seconds) if ranking_timeout_seconds is not None else float(orig_timeout)
        ),
        "has_builtin_phase_timing": any(
            isinstance(item.get("phase_timing"), Mapping) for item in profile_calls
        ),
        "memory_start": start_mem,
        "store_files": store_files,
        "watermarks": watermark_meta,
        "memory_after_watermarks": after_wm_mem,
        "store_fingerprint": store_fingerprint_meta,
        "profile_calls": profile_calls,
        "all_rules_fanout": all_rules_fanout,
        "memory_end": _memory_snapshot(),
    }


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    default_data_dir = os.environ.get("SOURCE_INGEST_DATA_DIR") or "/data/source-ingest"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=default_data_dir)
    parser.add_argument(
        "--market-data-root",
        default=os.environ.get("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT") or None,
    )
    parser.add_argument("--schedule-store-path", default=None)
    parser.add_argument("--run-date", default=datetime.now(timezone.utc).date().isoformat())
    parser.add_argument("--active-symbols", default=DEFAULT_ACTIVE_SYMBOLS)
    parser.add_argument("--ranking-timeout-seconds", type=float, default=None)
    parser.add_argument("--skip-all-rules", action="store_true")
    parser.add_argument("--compact", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    data_dir = Path(args.data_dir)
    market_data_root = Path(args.market_data_root) if args.market_data_root else data_dir / "market_data_store"
    schedule_store_path = (
        Path(args.schedule_store_path)
        if args.schedule_store_path
        else data_dir / "ingest_schedule_store.jsonl"
    )
    active_symbols = [sym.strip() for sym in str(args.active_symbols).split(",") if sym.strip()]
    report = measure_active_universe_schedule(
        data_dir=data_dir,
        market_data_root=market_data_root,
        schedule_store_path=schedule_store_path,
        run_date=str(args.run_date)[:10],
        active_symbols=active_symbols,
        ranking_timeout_seconds=args.ranking_timeout_seconds,
        skip_all_rules=bool(args.skip_all_rules),
    )
    if args.compact:
        print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
