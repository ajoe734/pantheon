"""Retention sweeper (SOURCE-RETENTION-SWEEPER-20261118-R2).

Design of record: SD_MARKET_DATA_ONE_WRITE_PER_DAY_2026-11-16 section 4.3 (expiry table, warrant rules), section 7
step 8, section 9 row T5.

What it deletes, per run, and what it never deletes:

* partitions past the ``retention_days`` declared for their dataset (daily bars 2555 days, keyed datasets as declared
  in ``KEYED_DATASETS``; a dataset with ``retention_days=None`` never expires);
* expired warrants (decision B, final 2026-11-17): at the first run after a warrant leaves the exchange listing its
  daily bars, its current snapshot record and its lineage are deleted; nothing is archived. Expiry comes only from the
  listing (``ListingState.expired_warrants``); the snapshot record goes through ``delete_symbols``;
* never: bars of a delisted ordinary share (the survivorship gate needs them), a date or run pinned by a gate proof or
  paper evidence (``PinSource``), any symbol the warrant step cannot prove is a warrant (a four digit code is never
  one).

Fail closed (a readable reason in the report and the health payload, nothing deleted):

* the pin source is unreadable or not configured -> nothing is deleted at all (a pin cannot be ruled out);
* the listing is unreadable or older than the last trading day -> no daily bars are deleted (neither warrants nor
  retention: the delisted-share rule needs a current listing), no snapshot record is deleted.

Dry run is the default and reports status ``dry_run``. Set ``SOURCE_INGEST_RETENTION_SWEEP_MODE=enforce`` to apply the plan
(the earlier ``delete`` spelling still works). A real run refuses to delete
more than ``MAX_DELETE_SHARE`` (20 %) of a store in one run unless ``SOURCE_INGEST_RETENTION_ALLOW_LARGE_DELETE=1``.
It runs at most once per trading day (the report file records the day) and raises ``alarm`` in the health payload when
no run happened for ``ALARM_AFTER_TRADING_DAYS`` (2) trading days.

The only thing it persists is ONE report file, replaced each run (temp file then rename), at most
``REPORT_MAX_BYTES`` bytes: one compact JSON line, so the storage manifest registers it by name.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import stat
import threading
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping, Sequence

from .connectors import collector_bundle as components_store
from .daily_bars_store import KEYED_DATASETS, DailyBarsStore, KeyedDatasetStore
from .pin_source import PinSource, PinSourceUnavailable
from .security_listing import ListingState, bare_symbol

SCHEMA_VERSION = "retention_report.v1"
MODE_ENV = "SOURCE_INGEST_RETENTION_SWEEP_MODE"
ALLOW_LARGE_ENV = "SOURCE_INGEST_RETENTION_ALLOW_LARGE_DELETE"  # explicit override of MAX_DELETE_SHARE
APPLY_MODES = ("enforce", "delete")
MODES = ("dry_run", *APPLY_MODES)
MAX_DELETE_SHARE = 0.20  # one real run never deletes more than 20 % of a store without the override
ALARM_AFTER_TRADING_DAYS = 2
REPORT_FILENAME = "retention-last-run.jsonl"
REPORT_MAX_BYTES = 64 * 1024  # one replaced file; asserted on write
SWEEP_YIELD_SECONDS = 0.005  # pause after each rewritten date so a reader thread of the same process is not starved
SNAPSHOT_BATCH = 20  # symbols per snapshot delete transaction: a short writer lock, never the whole sweep
SAMPLE_LIMIT = 10
DAILY_BARS_RETENTION_DAYS = 2555  # prices (design section 4.3)
ORDINARY_CODE_RE = re.compile(r"^\d{4}$")

STORES = ("daily_bars", "lineage", "snapshot_current", "keyed", "volume_components")

# Volume components (intraday reconciliation inputs) are kept as long as the 1-minute bars they judge
# (intraday_store.RETENTION_DAYS). Their layout and caps belong to the connector that writes them.
VOLUME_COMPONENTS_RETENTION_DAYS = 730
_COMPONENT_DAY_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _taipei_today() -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _weekday_between(start: date, end: date) -> int:
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def sweep_mode(environ: Mapping[str, str] | None = None) -> tuple[str, str | None]:
    """(mode, problem). Unset is ``dry_run``; an unknown value is ``dry_run`` plus a reported problem, never ``delete``."""
    raw = str((environ if environ is not None else os.environ).get(MODE_ENV, "") or "").strip().lower()
    if not raw:
        return "dry_run", None
    if raw in MODES:
        return raw, None
    return "dry_run", f"{MODE_ENV}={raw!r} is not one of {list(MODES)}; using dry_run"


def _flag(environ: Mapping[str, str] | None, name: str) -> bool:
    return str((environ if environ is not None else os.environ).get(name, "") or "").strip().lower() in ("1", "true", "yes")


def _is_expired_warrant_candidate(symbol: str, registry: Mapping[str, Any]) -> bool:
    """The warrant step's own guard on top of the listing: never a four digit code, never a known ordinary share."""
    bare = bare_symbol(symbol)
    return not ORDINARY_CODE_RE.match(bare) and bare not in registry


class RetentionSweeper:
    _MINUTE_STORE_SUBDIRS = ("tw_price_1m", "tw_price_1m_quarantine", "tw_price_1m_reconciled")

    def __init__(
        self,
        *,
        daily_bars_store: DailyBarsStore,
        report_path: str | Path,
        listing_state_path: str | Path | None = None,
        listing_provider: Any | None = None,
        snapshot_store: Any | None = None,
        pin_source: PinSource | None = None,
        keyed_root: str | Path | None = None,
        environ: Mapping[str, str] | None = None,
        today: Callable[[], str] | None = None,
        trading_days_between: Callable[[date, date], int] | None = None,
        clock: Callable[[], float] = time.monotonic,
        intraday_root: str | Path | None = None,
    ) -> None:
        self.bars = daily_bars_store
        self.report_path = Path(report_path)
        self.listing_state_path = Path(listing_state_path) if listing_state_path else getattr(listing_provider, "state_path", None)
        self.snapshot_store = snapshot_store
        self.pin_source = pin_source
        self.keyed_root = Path(keyed_root) if keyed_root is not None else daily_bars_store.root
        self._environ = environ
        configured = intraday_root or str((environ if environ is not None else os.environ).get(
            "INTRADAY_STORE_ROOT", "") or "").strip()
        self.intraday_root = Path(configured) if configured else None
        self._today = today or _taipei_today
        self._tdb = trading_days_between or _weekday_between
        self._clock = clock
        self._running = threading.Lock()

    # ----- report file -------------------------------------------------------------------------
    def last_report(self) -> dict[str, Any] | None:
        try:
            if self.report_path.stat().st_size > REPORT_MAX_BYTES:
                return {"unreadable": f"report file is over the {REPORT_MAX_BYTES} byte cap"}
            return json.loads(self.report_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            return {"unreadable": f"{type(exc).__name__}: {exc}"[:200]}

    def _write_report(self, report: dict[str, Any]) -> int:
        data = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        raw = (data + "\n").encode("utf-8")
        if len(raw) > REPORT_MAX_BYTES:
            raise RuntimeError(f"retention report is {len(raw)} bytes, over the {REPORT_MAX_BYTES} byte cap")
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.report_path.with_name(self.report_path.name + ".tmp")
        with open(tmp, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.report_path)
        return len(raw)

    # ----- health --------------------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        mode, problem = sweep_mode(self._environ)
        today = self._today()
        report = self.last_report()
        out: dict[str, Any] = {
            "schema_version": "retention_health.v1", "mode": mode, "mode_problem": problem, "today": today,
            "last_run_date": None, "last_run_at": None, "last_run_status": None, "last_run_reason": None,
            "days_since_last_run": None, "alarm": None, "stores": None,
        }
        if report is None:
            out["alarm"] = "retention_never_ran"
            return out
        if "unreadable" in report:
            out["alarm"] = "retention_report_unreadable"
            out["last_run_reason"] = report["unreadable"]
            return out
        last = report.get("run_date")
        out.update(last_run_date=last, last_run_at=report.get("finished_at"), last_run_status=report.get("status"),
                   last_run_reason=report.get("reason"), last_run_mode=report.get("mode"), stores=report.get("stores"),
                   pins_resolved=(report.get("pins") or {}).get("resolved"),
                   last_run_mode_problem=bool(report.get("mode_problem")),
                   warrant_step=report.get("warrant_step"), duration_seconds=report.get("duration_seconds"))
        try:
            age = self._tdb(date.fromisoformat(last), date.fromisoformat(today))
        except (TypeError, ValueError):
            out["alarm"] = "retention_report_unreadable"
            return out
        out["days_since_last_run"] = age
        if age >= ALARM_AFTER_TRADING_DAYS:
            out["alarm"] = f"retention_not_run_for_{age}_trading_days"
        elif ((report.get("stores") or {}).get("volume_components") or {}).get("capacity_full"):
            out["alarm"] = "volume_components_capacity_full"
        return out

    # ----- one run -------------------------------------------------------------------------------
    def run_if_due(self) -> dict[str, Any]:
        """The controller entry: at most once per trading day (a completed report of today ends the call)."""
        today = self._today()
        if date.fromisoformat(today).weekday() >= 5:
            return {"ran": False, "reason": "not_a_trading_day", "run_date": today}
        report = self.last_report()
        if report and report.get("run_date") == today and "unreadable" not in report:
            return {"ran": False, "reason": "already_ran_today", "run_date": today, "status": report.get("status")}
        return self.run()

    def run(self) -> dict[str, Any]:
        if not self._running.acquire(blocking=False):
            return {"ran": False, "reason": "already_running"}
        try:
            return self._run()
        finally:
            self._running.release()

    def _run(self) -> dict[str, Any]:
        started = self._clock()
        today = self._today()
        mode, mode_problem = sweep_mode(self._environ)
        real = mode in APPLY_MODES
        override = _flag(self._environ, ALLOW_LARGE_ENV)
        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION, "run_date": today, "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "mode": mode, "mode_problem": mode_problem, "status": "completed", "reason": None,
            "max_delete_share": MAX_DELETE_SHARE, "large_delete_override": override,
            "stores": {s: _empty_store() for s in STORES}, "warrant_step": {"status": "not_run", "reason": None},
            "pins": {"resolved": False, "reason": None},
        }
        try:
            self._sweep(report, today=today, real=real, override=override)
            if not real and report["status"] == "completed":
                report["status"] = "dry_run"  # planned only; "completed" means a real run
        except Exception as exc:  # noqa: BLE001 - a failed sweep is reported, never raised into the controller tick
            report["status"] = "failed"
            report["reason"] = f"{type(exc).__name__}: {exc}"[:300]
        report["duration_seconds"] = round(self._clock() - started, 3)
        report["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            report["report_bytes"] = self._write_report(report)
        except Exception as exc:  # noqa: BLE001 - an oversized or unwritable report is refused, never half written
            report["status"] = "failed"
            report["reason"] = f"report_not_written: {type(exc).__name__}: {exc}"[:300]
        return {"ran": True, **report}

    # ----- plan + apply --------------------------------------------------------------------------
    def _sweep(self, report: dict[str, Any], *, today: str, real: bool, override: bool) -> None:
        stores = report["stores"]
        # 1. pins: unresolved -> nothing at all is deleted
        pin_dates: frozenset[str] = frozenset()
        pin_runs: frozenset[str] = frozenset()
        if self.pin_source is None:
            report["pins"] = {"resolved": False, "reason": "pin_source_not_configured"}
        else:
            try:
                scan_started = self._clock()
                pins = self.pin_source.read()
                pin_dates, pin_runs = pins.trade_dates, pins.run_ids
                report["pins"] = {"resolved": True, "pinned_run_ids": len(pin_runs), "pinned_trade_dates": len(pin_dates),
                                  "pinned_datasets": len(pins.dataset_ids), "files_read": pins.files_read,
                                  "scan_seconds": round(self._clock() - scan_started, 3)}
            except PinSourceUnavailable as exc:
                report["pins"] = {"resolved": False, "reason": str(exc)[:300]}
        if not report["pins"]["resolved"]:
            report["status"] = "blocked"
            report["reason"] = "pins_unresolved: " + str(report["pins"]["reason"])
            report["warrant_step"] = {"status": "blocked", "reason": report["reason"]}
            for name in ("daily_bars", "snapshot_current", "keyed", "volume_components"):
                stores[name]["blocked"] = report["reason"]
            lock = components_store.lock_volume_components(self.keyed_root) if real else None
            if lock is not None:
                with lock:
                    self._restore_components()
            return

        # 2. listing: unreadable or older than the last trading day -> no bars, no snapshot records
        state, listing_reason = self._read_listing(today)
        expired: frozenset[str] = frozenset()
        keep_delisted: frozenset[str] = frozenset()
        registry: Mapping[str, Any] = {}
        if state is None:
            report["warrant_step"] = {"status": "blocked", "reason": listing_reason}
            stores["daily_bars"]["blocked"] = stores["snapshot_current"]["blocked"] = listing_reason
        else:
            registry = state.ordinary_share_registry
            expired = frozenset(s for s in state.expired_warrants(today, trading_days_between=self._tdb)
                                if _is_expired_warrant_candidate(s, registry))
            keep_delisted = frozenset(registry) - state.listed_symbols()
            report["warrant_step"] = {"status": "ok", "listing_date": state.last_success_date, "expired_warrants": len(expired)}

        # 3. plan everything first (counts and bytes), so the share limit is checked before any deletion
        bars_plan = self._plan_bars(today, pin_dates, pin_runs, expired, keep_delisted) if state is not None else None
        snap_plan = self._plan_snapshot(expired) if state is not None else None
        keyed_plan = self._plan_keyed(today, pin_dates)
        self._fill_plan_report(stores, bars_plan, snap_plan, keyed_plan)
        # 4. apply (real run only), store by store, each store refused alone when over the share limit
        for name in ("daily_bars", "snapshot_current", "keyed"):
            share = stores[name]["delete_share"]
            if real and not override and share > MAX_DELETE_SHARE:
                self._refuse(report, name)
        try:
            self._sweep_components(report, today=today, real=real, override=override, pin_dates=pin_dates,
                                   pin_runs=pin_runs)
            if not real:
                return
            # The component deletes take time: a pin written meanwhile is not in the plan made above.
            try:
                pins = self.pin_source.read()
            except PinSourceUnavailable as exc:
                raise _PinsLost(str(exc)) from exc
            if (pins.trade_dates, pins.run_ids) != (pin_dates, pin_runs):
                pin_dates, pin_runs = pins.trade_dates, pins.run_ids
                bars_plan = self._plan_bars(today, pin_dates, pin_runs, expired, keep_delisted) if state is not None else None
                keyed_plan = self._plan_keyed(today, pin_dates)
                self._fill_plan_report(stores, bars_plan, snap_plan, keyed_plan)
                for name in ("daily_bars", "keyed"):
                    if not override and stores[name]["delete_share"] > MAX_DELETE_SHARE:
                        self._refuse(report, name)
        except _PinsLost as exc:
            reason = f"pins_unresolved: {exc}"[:300]
            report["status"], report["reason"] = "blocked", reason
            report["pins"] = {"resolved": False, "reason": str(exc)[:300]}
            for name in ("daily_bars", "snapshot_current", "keyed", "volume_components"):
                stores[name]["blocked"] = reason
            return
        if bars_plan is not None and "refused" not in stores["daily_bars"]:
            self._apply_bars(bars_plan, stores, pin_dates, pin_runs, expired, keep_delisted, today)
        if snap_plan is not None and "refused" not in stores["snapshot_current"]:
            self._apply_snapshot(snap_plan, stores)
        if keyed_plan and "refused" not in stores["keyed"]:
            self._apply_keyed(keyed_plan, stores)

    @staticmethod
    def _refuse(report: dict[str, Any], name: str) -> None:
        stores = report["stores"]
        stores[name]["refused"] = (f"would delete {stores[name]['delete_share']:.1%} of the store in one run, over the "
                                   f"stated limit {MAX_DELETE_SHARE:.0%}; set {ALLOW_LARGE_ENV}=1 to override")
        if name == "daily_bars":
            stores["lineage"]["refused"] = stores[name]["refused"]
        report["status"] = "partial" if report["status"] == "completed" else report["status"]

    def _read_listing(self, today: str) -> tuple[ListingState | None, str | None]:
        if self.listing_state_path is None:
            return None, "listing_unavailable: no listing state path"
        try:
            if not Path(self.listing_state_path).exists():
                return None, "listing_unavailable: listing_missing"
            state = ListingState.load(self.listing_state_path)
        except Exception as exc:  # noqa: BLE001
            return None, f"listing_unavailable: listing_unreadable: {type(exc).__name__}: {exc}"[:240]
        if not state.last_success_date:
            return None, "listing_unavailable: listing has no last_success_date"
        age = state.staleness_days(today, trading_days_between=self._tdb)
        if age is None or age > 1:
            return None, (f"listing_unavailable: last listing {state.last_success_date} is {age} trading days old; "
                          "it must be the last trading day's listing")
        return state, None

    # ----- daily bars (+ lineage) ------------------------------------------------------------------
    def _removal_rule(self, trade_date: str, *, past_retention: bool, pin_runs: frozenset[str], expired: frozenset[str],
                      keep_delisted: frozenset[str]) -> Callable[[Mapping[str, Any]], bool]:
        def should_remove(row: Mapping[str, Any]) -> bool:
            if row.get("lineage_ref") in pin_runs:
                return False  # pinned run: its bars stay even past retention or expired
            bare = bare_symbol(row["symbol"])
            if bare in expired:
                return True  # expired warrant (already guarded: never a 4 digit code or ordinary share)
            if past_retention:
                return bare not in keep_delisted  # delisted ordinary shares keep their history
            return False
        return should_remove

    def _plan_bars(self, today: str, pin_dates: frozenset[str], pin_runs: frozenset[str], expired: frozenset[str],
                   keep_delisted: frozenset[str]) -> dict[str, Any]:
        retention = self.bars.declaration.retention_days or DAILY_BARS_RETENTION_DAYS
        cutoff = (date.fromisoformat(today) - timedelta(days=retention)).isoformat()
        plan: dict[str, Any] = {"cutoff": cutoff, "dates": {}, "pinned_dates_kept": [], "total_rows": 0, "total_bytes": 0,
                                "past_retention_partitions": 0, "past_retention_bytes": 0, "retention_rows": 0,
                                "warrant_rows": 0, "warrant_bytes": 0, "lineage_total_bytes": 0, "lineage_days": 0}
        for day in self.bars.dates():
            manifest = self.bars.read_manifest(day) or {}
            plan["total_rows"] += int(manifest.get("row_count", 0))
            plan["total_bytes"] += int(manifest.get("bytes", 0))
        for day in self.bars.lineage_dates():
            plan["lineage_days"] += 1
            plan["lineage_total_bytes"] += self.bars._lineage_size(day)
        for day in self.bars.dates():
            past = day < cutoff
            manifest = self.bars.read_manifest(day) or {}
            if past:
                plan["past_retention_partitions"] += 1
                plan["past_retention_bytes"] += int(manifest.get("bytes", 0))
            if not past and not expired:
                continue
            if day in pin_dates:
                if past or expired:
                    plan["pinned_dates_kept"].append(day)
                continue
            rule = self._removal_rule(day, past_retention=past, pin_runs=pin_runs, expired=expired, keep_delisted=keep_delisted)
            res = self.bars.remove_rows(day, rule, dry_run=True)
            if res["removed"]:
                res["past_retention"] = past
                plan["dates"][day] = res
                # warrant share of the removal (rows that are expired warrants) vs retention
                plan["retention_rows"] += res["removed"] if past else 0
                plan["warrant_rows"] += 0 if past else res["removed"]
                plan["warrant_bytes"] += 0 if past else res["bytes_freed"]
        return plan

    def _apply_bars(self, plan: dict[str, Any], stores: dict[str, Any], pin_dates, pin_runs, expired, keep_delisted, today) -> None:
        bars, lineage = stores["daily_bars"], stores["lineage"]
        for day, planned in sorted(plan["dates"].items()):
            rule = self._removal_rule(day, past_retention=planned["past_retention"], pin_runs=pin_runs, expired=expired,
                                      keep_delisted=keep_delisted)
            res = self.bars.remove_rows(day, rule)
            time.sleep(SWEEP_YIELD_SECONDS)
            bars["deleted_rows"] += res["removed"]
            bars["deleted_bytes"] += res["bytes_freed"]
            lineage["deleted_bytes"] += res["lineage_bytes_freed"]
            if res["deleted_day"]:
                bars["deleted_partitions"] += 1
                lineage["deleted_partitions"] += 1
            else:
                bars["rewritten_partitions"] += 1
        orphan = self.bars.delete_orphan_lineage()
        lineage["deleted_bytes"] += orphan
        self.bars.sweep_interrupted()

    # ----- snapshot --------------------------------------------------------------------------------
    def _plan_snapshot(self, expired: frozenset[str]) -> dict[str, Any] | None:
        store = self.snapshot_store
        if store is None:
            return {"records": 0, "expired_symbols": [], "total_records": 0, "bytes": 0, "total_bytes": 0, "unavailable": "no_snapshot_store"}
        from .requirement_state import _FREQUENCY_SNAPSHOT_DATASETS

        stored: dict[str, int] = {}
        total = 0
        for dataset in sorted(set(_FREQUENCY_SNAPSHOT_DATASETS.values())):
            for symbol in store.live_symbols(dataset):
                total += 1
                if bare_symbol(symbol) in expired:
                    stored[symbol] = stored.get(symbol, 0) + 1
        stats = {}
        try:
            stats = store.snapshot_current_stats()
        except Exception:  # noqa: BLE001
            pass
        live = int(stats.get("live_bytes", 0) or 0)
        per_record = (live / total) if total else 0
        records = sum(stored.values())
        return {"records": records, "expired_symbols": sorted(stored), "total_records": total,
                "bytes": int(records * per_record), "total_bytes": live}

    def _apply_snapshot(self, plan: dict[str, Any], stores: dict[str, Any]) -> None:
        if plan.get("unavailable") or not plan["expired_symbols"]:
            return
        out = stores["snapshot_current"]
        removed: list[str] = []
        symbols = plan["expired_symbols"]
        for start in range(0, len(symbols), SNAPSHOT_BATCH):
            removed += self.snapshot_store.delete_symbols(symbols[start:start + SNAPSHOT_BATCH], reason="expired")
        out["deleted_symbols"] = len(removed)
        out["deleted_rows"] = plan["records"]
        out["deleted_bytes"] = plan["bytes"]

    # ----- keyed datasets ----------------------------------------------------------------------------
    def _plan_keyed(self, today: str, pin_dates: frozenset[str]) -> dict[str, Any]:
        plan: dict[str, Any] = {"datasets": {}, "partitions": 0, "past": 0, "bytes": 0, "total_bytes": 0, "pinned_kept": []}
        for name, decl in KEYED_DATASETS.items():
            store = KeyedDatasetStore(self.keyed_root, decl)
            parts = store.partitions()
            sizes = {p: int((store.read_manifest(p) or {}).get("bytes", 0)) for p in parts}
            plan["partitions"] += len(parts)
            plan["total_bytes"] += sum(sizes.values())
            if decl.retention_days is None:
                continue
            cutoff = (date.fromisoformat(today) - timedelta(days=decl.retention_days)).isoformat()
            doomed = []
            for part in parts:
                if len(part) == 10 and part[4] == "-" and part < cutoff:
                    if part in pin_dates:
                        plan["pinned_kept"].append(f"{name}:{part}")
                        continue
                    doomed.append(part)
            if doomed:
                plan["datasets"][name] = {"partitions": doomed, "bytes": sum(sizes[p] for p in doomed)}
                plan["past"] += len(doomed)
                plan["bytes"] += plan["datasets"][name]["bytes"]
        return plan

    def _apply_keyed(self, plan: dict[str, Any], stores: dict[str, Any]) -> None:
        out = stores["keyed"]
        for name, item in plan["datasets"].items():
            store = KeyedDatasetStore(self.keyed_root, KEYED_DATASETS[name])
            for part in item["partitions"]:
                res = store.delete_partition(part)
                if res["deleted"]:
                    out["deleted_partitions"] += 1
                    out["deleted_bytes"] += res["bytes_freed"]
                    out["deleted_rows"] += res["rows"]

    # ----- volume components -------------------------------------------------------------------------
    def _sweep_components(self, report: dict[str, Any], *, today: str, real: bool, override: bool,
                          pin_dates: frozenset[str], pin_runs: frozenset[str]) -> None:
        """Plan and delete under the lock the writer holds, so no rows are added in between."""
        out = report["stores"]["volume_components"]
        root = self.keyed_root
        try:
            stored = ((root / components_store.VOLUME_COMPONENTS_LOCK).exists()
                      or components_store.volume_component_partitions(root)
                      or components_store.volume_component_bundles(root)
                      or components_store.volume_component_leftovers(root))
        except OSError:
            stored = True  # the plan below reports why it cannot be listed
        if not stored:
            self._plan_components(out, today, pin_dates, pin_runs)  # nothing stored: not even a lock file is written
            return
        if not real and not (root / components_store.VOLUME_COMPONENTS_LOCK).exists():
            # Rows stored before the lock existed: a dry run deletes nothing, so it plans without creating one.
            try:
                self._plan_components(out, today, pin_dates, pin_runs)
            except FileNotFoundError:
                out["blocked"] = "store_busy: rows are being written"
            return
        lock = components_store.lock_volume_components(self.keyed_root)
        if lock is None:
            out["blocked"] = "store_busy: rows are being written"
            return
        with lock:
            doomed = self._plan_components(out, today, pin_dates, pin_runs)
            if not real:
                return
            if not out.get("blocked"):
                if not override and out.get("delete_share", 0.0) > MAX_DELETE_SHARE:
                    out["refused"] = (f"would delete {out['delete_share']:.1%} of the store in one run, over the stated "
                                      f"limit {MAX_DELETE_SHARE:.0%}; set {ALLOW_LARGE_ENV}=1 to override")
                    report["status"] = "partial" if report["status"] == "completed" else report["status"]
                else:
                    self._apply_components(doomed, out)
            self._restore_components()
            if "pins_lost" in out:
                raise _PinsLost(out.pop("pins_lost"))

    def _minute_store_roots(self) -> tuple[Path, ...] | None:
        if self.intraday_root is None:
            return None
        try:
            root_st = self.intraday_root.stat()
            bars_st = (self.intraday_root / "normalized" / "tw_price_1m").stat()
            if not stat.S_ISDIR(root_st.st_mode) or not stat.S_ISDIR(bars_st.st_mode):
                return None
            if self.intraday_root.resolve() == self.keyed_root.resolve():
                return (self.intraday_root,)
            return (self.intraday_root, self.keyed_root)
        except OSError:
            return None

    def _minute_store_problem(self) -> str | None:
        roots = self._minute_store_roots()
        if roots is None:
            return "the 1-minute store (INTRADAY_STORE_ROOT) cannot be read"
        for base_root in roots:
            base = base_root / "normalized"
            try:
                base_st = base.stat()
            except FileNotFoundError:
                if base.is_symlink():
                    return f"minute store path {base} is a broken symlink"
                continue
            except OSError as exc:
                return f"minute store path {base} cannot be read: {exc}"
            if not stat.S_ISDIR(base_st.st_mode):
                return f"minute store path {base} is not a directory"
            for name in self._MINUTE_STORE_SUBDIRS:
                store_dir = base / name
                try:
                    st = store_dir.stat()
                except FileNotFoundError:
                    if store_dir.is_symlink():
                        return f"minute store path {store_dir} is a broken symlink"
                    continue
                except OSError as exc:
                    return f"minute store path {store_dir} cannot be read: {exc}"
                if not stat.S_ISDIR(st.st_mode):
                    return f"minute store path {store_dir} is not a directory"
                try:
                    with os.scandir(store_dir):
                        pass
                except OSError as exc:
                    return f"minute store path {store_dir} cannot be read: {exc}"
        return None

    def _held_by_minute_store(self, day: str) -> bool:
        """A session whose 1-minute bars, quarantine or verdict still exist may still cite its components."""
        roots = self._minute_store_roots()
        if roots is None:
            return True
        for base_root in roots:
            base = base_root / "normalized"
            try:
                base_st = base.stat()
            except FileNotFoundError:
                if base.is_symlink():
                    return True
                continue
            except OSError:
                return True
            if not stat.S_ISDIR(base_st.st_mode):
                return True
            for name in self._MINUTE_STORE_SUBDIRS:
                store_dir = base / name
                try:
                    st = store_dir.stat()
                except FileNotFoundError:
                    if store_dir.is_symlink():
                        return True
                    continue
                except OSError:
                    return True
                if not stat.S_ISDIR(st.st_mode):
                    return True
                try:
                    os.lstat(store_dir / day)
                    return True
                except FileNotFoundError:
                    continue
                except OSError:
                    return True
        return False

    def _cited_caches(self, ignore: Sequence[Path] = ()) -> frozenset[str] | None:
        """Cache directories (relative to the store) that the ``raw_uri`` of a stored row names.

        Run files under ``ignore`` are about to be deleted and cite nothing. None when a run file
        cannot be read: then no cache is proven unreferenced.
        """
        root = self.keyed_root
        cited: set[str] = set()
        try:
            partitions = components_store.volume_component_partitions(root)
            partitions += [p for p in components_store.volume_component_leftovers(root)
                           if p.parent.name == components_store.VOLUME_COMPONENT_DATASET]
            for partition in set(partitions) - set(ignore):
                for file in partition.iterdir():
                    name = file.name
                    damaged = name.endswith(".damaged")  # set aside: only its complete rows can name a cache
                    if not (damaged or name.endswith((".jsonl", ".jsonl.gz"))):
                        continue
                    data = file.read_bytes()
                    if data[:2] == b"\x1f\x8b":
                        try:
                            data = gzip.decompress(data)
                        except (OSError, EOFError, zlib.error):
                            if damaged:
                                continue
                            raise
                    if damaged:
                        data = data[:data.rfind(b"\n") + 1]
                    elif not data.endswith(b"\n"):
                        return None
                    if not data:
                        return None
                    for line in data.splitlines():
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            return None
                        if not isinstance(rec, Mapping):
                            return None
                        meta = rec.get("metadata")
                        if not isinstance(meta, Mapping) or "raw_uri" not in meta:
                            return None
                        resolved = components_store.resolve_component_raw_uri(root, meta["raw_uri"])
                        if resolved is None:
                            return None
                        target, rel = resolved
                        pruning_target = target.parent.with_name(
                            components_store.VOLUME_COMPONENTS_PRUNING_PREFIX + target.parent.name
                        ) / target.name
                        if not (target.is_file() or pruning_target.is_file()):
                            return None
                        cited.add(rel.parent.as_posix())
        except (OSError, EOFError, ValueError, TypeError, AttributeError, zlib.error):
            return None
        return frozenset(cited)

    def _cache_cited(self, path: Path, cited: frozenset[str] | None) -> bool:
        name = path.name.removeprefix(components_store.VOLUME_COMPONENTS_PRUNING_PREFIX)
        if not name.startswith("bundle-"):
            return False
        if cited is None:
            return True
        try:
            rel = path.with_name(name).resolve().relative_to(self.keyed_root.resolve()).as_posix()
        except (OSError, ValueError):
            return True
        return rel in cited

    def _component_protected(self, path: Path, pin_dates: frozenset[str], pin_runs: frozenset[str],
                             *, cutoff: str, interrupted: bool = False) -> bool:
        """True unless this copy is proven unpinned, unreferenced and (before a delete starts) sealed.

        ``interrupted``: a delete that already passed this check was cut off, so the remaining
        files need not be complete; the pins and references are judged again.
        """
        name = path.name.removeprefix(components_store.VOLUME_COMPONENTS_PRUNING_PREFIX)
        try:
            if name.startswith("bundle-"):
                days = _bundle_days(path)
                if days is None or name.removeprefix("bundle-") in pin_runs:
                    return True
                if (not interrupted and not (path / components_store.VOLUME_COMPONENTS_PARTLY_PRUNED).is_file()
                        and not components_store.sealed_component_cache(path)):
                    return True
                days = days or {path.parent.name.removeprefix("date=")}
            else:
                days = {name.removeprefix("date=")}
                for file in path.iterdir():
                    if file.name.endswith(".damaged"):  # set-aside evidence of a cut-off write
                        run = file.name.rsplit(".", 2)[0]
                    elif file.name.endswith(".jsonl.gz"):
                        run = file.name.removesuffix(".jsonl.gz")
                    elif file.name.endswith(".jsonl"):
                        run = file.name.removesuffix(".jsonl")
                    else:
                        run = file.name
                    if run in pin_runs or (not interrupted and not _sealed_run_file(file)):
                        return True
            if not days or any(not _COMPONENT_DAY_RE.fullmatch(d) or d >= cutoff for d in days):
                return True
            return any(d in pin_dates or self._held_by_minute_store(d) for d in days)
        except OSError:
            return True

    def _restore_components(self) -> None:
        """Return the original name to every renamed copy still needed, also by a killed run."""
        cited: list[frozenset[str] | None] = []

        def referenced(copy: Path) -> bool:
            if not cited:
                cited.append(self._cited_caches())
            if self._cache_cited(copy, cited[0]):
                return True
            days = _bundle_days(copy)
            if days is not None and not days:
                days = {copy.parent.name.removeprefix("date=")}
            # Bars, quarantine or a verdict of one of its sessions; unknown sessions are kept too.
            if days is None or any(self._held_by_minute_store(d) for d in days):
                return True
            try:
                pins = self.pin_source.read() if self.pin_source is not None else None
            except PinSourceUnavailable:
                return False
            run = copy.name.removeprefix(components_store.VOLUME_COMPONENTS_PRUNING_PREFIX).removeprefix("bundle-")
            return pins is not None and (run in pins.run_ids or bool(days & pins.trade_dates))

        components_store.restore_component_leftovers(self.keyed_root, referenced)

    def _plan_components(self, out: dict[str, Any], today: str, pin_dates: frozenset[str],
                         pin_runs: frozenset[str]) -> list[Path]:
        """What may be deleted; nothing, and no totals, while any part of the store cannot be listed."""
        try:
            return self._plan_listed_components(out, today, pin_dates, pin_runs)
        except FileNotFoundError:
            raise  # rows moved while being listed
        except OSError as exc:
            out.update(blocked=f"protection_unavailable: the store cannot be listed completely: {exc}"[:300],
                       capacity_full=True, would_delete_partitions=0, would_delete_bytes=0, delete_share=0.0)
            return []

    def _plan_listed_components(self, out: dict[str, Any], today: str, pin_dates: frozenset[str],
                                pin_runs: frozenset[str]) -> list[Path]:
        root = self.keyed_root
        out.update(components_store.volume_components_usage(root),
                   max_bytes=components_store.VOLUME_COMPONENTS_MAX_BYTES)
        cutoff = (date.fromisoformat(today) - timedelta(days=VOLUME_COMPONENTS_RETENTION_DAYS)).isoformat()
        out["cutoff"] = cutoff
        partitions = components_store.volume_component_partitions(root)
        bundles = components_store.volume_component_bundles(root)
        if not (partitions or bundles or components_store.volume_component_leftovers(root)):
            return []  # nothing stored, so nothing needs protection information
        problem = self._minute_store_problem()
        if problem is not None:
            out["blocked"] = f"protection_unavailable: {problem}"
            return []
        newest = components_store.newest_sealed_component_cache(root, bundles)  # proves the consumer's cursor
        old = [p for p in partitions if _COMPONENT_DAY_RE.fullmatch(p.name.removeprefix("date="))
               and p.name.removeprefix("date=") < cutoff]
        old += [b for b in bundles if _COMPONENT_DAY_RE.fullmatch(b.parent.name.removeprefix("date="))
                and b.parent.name.removeprefix("date=") < cutoff]
        leftovers = components_store.volume_component_leftovers(root)
        doomed = [p for p in leftovers
                  if not self._component_protected(p, pin_dates, pin_runs, cutoff=cutoff, interrupted=True)]
        old += leftovers
        doomed += [p for p in old if p != newest and p not in leftovers
                   and not self._component_protected(p, pin_dates, pin_runs, cutoff=cutoff)]
        # Rows that stay keep their cache, whatever pinned or protected them. Partitions go first,
        # so that a cache is judged against the rows that are really left.
        cited = self._cited_caches(ignore=[p for p in doomed if not _is_cache(p)])
        if cited is None:
            out["caches_kept"] = "references_unreadable: a stored run file cannot be read"
        # Raw partitions before normalized ones: a delete stopped between them leaves the readable rows.
        doomed = sorted((p for p in doomed if not self._cache_cited(p, cited)),
                        key=lambda p: (_is_cache(p), p.parent.parent.name == "normalized"))
        items = len(partitions) + len(bundles) + len(leftovers)
        out.update(kept_past_retention=len(old) - len(doomed), would_delete_partitions=len(doomed),
                   would_delete_bytes=sum(components_store.tree_size(p) for p in doomed),
                   delete_share=(len(doomed) / items) if items else 0.0)
        return doomed

    def _apply_components(self, doomed: list[Path], out: dict[str, Any]) -> None:
        root = self.keyed_root
        cutoff = str(out["cutoff"])
        prefix = components_store.VOLUME_COMPONENTS_PRUNING_PREFIX
        cited: list[frozenset[str] | None] = []  # read once, after the last partition; the lock is held
        for path in doomed:
            interrupted = path.name.startswith(prefix)
            target = path if interrupted else path.with_name(prefix + path.name)

            def still_free(copy: Path = target, started: bool = True) -> bool:
                try:  # a part of the store that can no longer be listed may hold the row that names this copy
                    components_store.volume_component_partitions(root)
                    components_store.volume_component_bundles(root)
                    components_store.volume_component_leftovers(root)
                except OSError:
                    return False
                if _is_cache(copy):
                    if not cited:
                        cited.append(self._cited_caches())
                    if self._cache_cited(copy, cited[0]):
                        return False
                pins = self.pin_source.read()  # never a list read earlier: a pin may have just been written
                return not self._component_protected(
                    copy, pins.trade_dates, pins.run_ids, cutoff=cutoff, interrupted=started)

            try:
                size = components_store.tree_size(path)
            except OSError:
                out["kept_at_delete"] = out.get("kept_at_delete", 0) + 1
                continue
            try:  # judged again right before each delete; anything that cannot be confirmed stays
                removed = still_free(path, interrupted)
                if removed:
                    if not interrupted:
                        path.rename(target)
                    removed = _remove_copy(target, still_free)
            except PinSourceUnavailable as exc:
                out["pins_lost"] = str(exc)[:300]
                break
            finally:
                try:
                    if target.exists():
                        out["deleted_bytes"] += max(0, size - components_store.tree_size(target))
                except OSError:
                    pass  # what is left cannot be counted, so no bytes are claimed as freed
            if not removed:
                out["kept_at_delete"] = out.get("kept_at_delete", 0) + 1
                continue
            out["deleted_partitions"] += 1
            out["deleted_bytes"] += size
            if "bundle-" in target.name and not any(target.parent.iterdir()):
                target.parent.rmdir()
        try:
            out.update(components_store.volume_components_usage(root))
        except OSError as exc:
            out["blocked"] = f"protection_unavailable: the store cannot be listed completely: {exc}"[:300]

    # ----- report ------------------------------------------------------------------------------------
    def _fill_plan_report(self, stores: dict[str, Any], bars: dict[str, Any] | None, snap: dict[str, Any] | None,
                          keyed: dict[str, Any]) -> None:
        if bars is not None:
            removed_rows = sum(d["removed"] for d in bars["dates"].values())
            removed_bytes = sum(d["bytes_freed"] for d in bars["dates"].values())
            full_days = sum(1 for d in bars["dates"].values() if d["deleted_day"])
            b = stores["daily_bars"]
            b.update(
                total_rows=bars["total_rows"], total_bytes=bars["total_bytes"], cutoff=bars["cutoff"],
                would_delete_rows=removed_rows, would_delete_bytes=removed_bytes,
                would_delete_partitions=full_days, would_rewrite_partitions=len(bars["dates"]) - full_days,
                past_retention_partitions=bars["past_retention_partitions"], past_retention_bytes=bars["past_retention_bytes"],
                expired_warrant_rows=bars["warrant_rows"], expired_warrant_bytes=bars["warrant_bytes"],
                pinned_dates_kept=len(bars["pinned_dates_kept"]), pinned_dates_kept_sample=bars["pinned_dates_kept"][:SAMPLE_LIMIT],
                delete_share=(removed_rows / bars["total_rows"]) if bars["total_rows"] else 0.0,
                sample_dates=sorted(bars["dates"])[:SAMPLE_LIMIT],
            )
            lin = stores["lineage"]
            lin.update(total_bytes=bars["lineage_total_bytes"], total_partitions=bars["lineage_days"],
                       would_delete_partitions=full_days,
                       would_delete_bytes=sum(d["lineage_bytes_freed"] for d in bars["dates"].values()),
                       delete_share=(full_days / bars["lineage_days"]) if bars["lineage_days"] else 0.0)
        if snap is not None:
            s = stores["snapshot_current"]
            s.update(total_records=snap["total_records"], total_bytes=snap["total_bytes"],
                     expired_warrant_symbols_stored=len(snap["expired_symbols"]),
                     would_delete_rows=snap["records"], would_delete_bytes=snap["bytes"],
                     delete_share=(snap["records"] / snap["total_records"]) if snap["total_records"] else 0.0)
            if snap.get("unavailable"):
                s["note"] = snap["unavailable"]
        k = stores["keyed"]
        k.update(total_partitions=keyed["partitions"], total_bytes=keyed["total_bytes"],
                 would_delete_partitions=keyed["past"], would_delete_bytes=keyed["bytes"],
                 pinned_dates_kept=len(keyed["pinned_kept"]), pinned_dates_kept_sample=keyed["pinned_kept"][:SAMPLE_LIMIT],
                 datasets={n: {"partitions": len(v["partitions"]), "bytes": v["bytes"]} for n, v in keyed["datasets"].items()},
                 delete_share=(keyed["past"] / keyed["partitions"]) if keyed["partitions"] else 0.0)


def _is_cache(path: Path) -> bool:
    """A cached bundle directory (also while it is being removed), not a run file partition."""
    return path.name.removeprefix(components_store.VOLUME_COMPONENTS_PRUNING_PREFIX).startswith("bundle-")


class _PinsLost(Exception):
    """The pins could not be read again during a run: nothing more may be deleted in any store."""


def _sealed_run_file(path: Path) -> bool:
    """A complete run file: a .jsonl[.gz] of JSON objects whose last line ends, or evidence set aside."""
    if path.name.endswith(".damaged"):
        return True
    try:
        if path.name.endswith(".jsonl.gz"):
            with gzip.open(path, "rb") as handle:
                data = handle.read()
        elif path.name.endswith(".jsonl"):
            data = path.read_bytes()
        else:
            return False
        return data.endswith(b"\n") and all(isinstance(json.loads(line), dict) for line in data.splitlines())
    except (OSError, EOFError, ValueError, zlib.error):
        return False


def _remove_copy(path: Path, still_free: Callable[[], bool] = lambda: True) -> bool:
    """Remove a renamed copy, its manifest last so an interrupted removal can still be judged.

    ``still_free`` is asked before every file and before the directory itself, so a pin, a reference or
    lost protection information written after the plan keeps whatever is left, for a later run.
    """
    for child in sorted(path.iterdir()):
        if child.name != "manifest.json" and child.is_file():
            if not still_free():
                return False
            child.unlink()
    if not still_free():
        return False
    shutil.rmtree(path)
    return True


def _bundle_days(bundle: Path) -> set[str] | None:
    """Trade dates of a cached bundle's rows (empty for an empty receipt); None when they cannot be known."""
    try:
        items = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))["items"]
        days = set()
        for item in items:
            found = _COMPONENT_DAY_RE.search(str(item["item_id"]))
            if not found:
                return None
            days.add(found.group(1))
        return days
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _empty_store() -> dict[str, Any]:
    return {"deleted_rows": 0, "deleted_bytes": 0, "deleted_partitions": 0, "rewritten_partitions": 0,
            "would_delete_rows": 0, "would_delete_bytes": 0, "would_delete_partitions": 0, "delete_share": 0.0}


def count_expired_warrant_symbols(state: ListingState, symbols: Iterable[str], today: str,
                                  trading_days_between: Callable[[date, date], int] | None = None) -> int:
    """Stored symbols that are expired warrants by the listing (used by the reproduce step of the evidence)."""
    expired = state.expired_warrants(today, trading_days_between=trading_days_between)
    return sum(1 for s in set(symbols) if bare_symbol(s) in expired and _is_expired_warrant_candidate(s, state.ordinary_share_registry))
