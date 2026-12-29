"""Tenant cockpit overview read model (BFF-COCKPIT-TENANT-READ-MODEL-20261209).

One stored overview per (verified tenant id, exact sorted role set, view) lives
in this process's memory. A read returns the stored copy; it never composes
sections on the request path. A copy older than the refresh interval is
returned at once while one background rebuild runs with a copy of the reading
caller's context (credential and tenant); nobody reading means no rebuild.
A copy at least the max serve age old is not returned at once: the read waits
up to the stale wait for that rebuild and falls back to the stored copy, marked
``rebuild_wait_exhausted`` (BFF-COCKPIT-READ-MODEL-MAX-AGE-20261212).

Bounds: in-process memory only, at most ``MAX_KEYS`` keys with
least-recently-read eviction, at most one rebuild per key and ``MAX_REBUILDS``
process-wide. No file, table, queue or timer thread: rebuilds run on the
existing cockpit section executor that the caller passes in.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextvars import copy_context
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

log = logging.getLogger(__name__)

REFRESH_ENV = "PANTHEON_BFF_COCKPIT_READ_MODEL_REFRESH_SECONDS"
COLD_WAIT_ENV = "PANTHEON_BFF_COCKPIT_READ_MODEL_COLD_WAIT_SECONDS"
REFRESH_DEFAULT_SECONDS = 30.0
REFRESH_MIN_SECONDS = 10.0
REFRESH_MAX_SECONDS = 300.0
COLD_WAIT_DEFAULT_SECONDS = 20.0
COLD_WAIT_MAX_SECONDS = 60.0
MAX_SERVE_AGE_ENV = "PANTHEON_BFF_COCKPIT_READ_MODEL_MAX_SERVE_AGE_SECONDS"
STALE_WAIT_ENV = "PANTHEON_BFF_COCKPIT_READ_MODEL_STALE_WAIT_SECONDS"
MAX_SERVE_AGE_DEFAULT_SECONDS = 300.0
DEV_MAX_SERVE_AGE_SECONDS = 60.0
MAX_SERVE_AGE_MAX_SECONDS = 3600.0
STALE_WAIT_DEFAULT_SECONDS = 8.0
BUILD_DEADLINE_SECONDS = 30.0
MAX_KEYS = 32
MAX_REBUILDS = 2

# Overview section -> surface key carried in that section's meta.surfaces.
SECTION_SURFACES: Dict[str, str] = {
    "runtime_health": "health_status",
    "trading_pulse": "management_trading_pulse",
    "today": "today",
    "attention": "attention",
    "capital_snapshot": "capital_snapshot",
}
_FAILED_SOURCES = frozenset({"incomplete_read", "management_read_timeout", "error"})

CockpitKey = Tuple[str, Tuple[str, ...], str]


def _env_seconds(name: str, default: float, low: float, high: float) -> float:
    raw = os.getenv(name)
    try:
        value = float(raw) if raw is not None and raw.strip() else default
    except (TypeError, ValueError):
        value = default
    if value != value:  # NaN
        value = default
    return max(low, min(value, high))


def refresh_seconds() -> float:
    return _env_seconds(REFRESH_ENV, REFRESH_DEFAULT_SECONDS, REFRESH_MIN_SECONDS, REFRESH_MAX_SECONDS)


def cold_wait_seconds() -> float:
    return _env_seconds(COLD_WAIT_ENV, COLD_WAIT_DEFAULT_SECONDS, 0.0, COLD_WAIT_MAX_SECONDS)


def max_serve_age_seconds(*, failed_attempt: bool = False) -> float:
    """Only healthy dev copies get a shorter default. Explicit tuning covers both paths."""
    default = MAX_SERVE_AGE_DEFAULT_SECONDS
    if not failed_attempt and os.getenv("PANTHEON_ENV", "").strip().lower() == "dev":
        default = DEV_MAX_SERVE_AGE_SECONDS
    return _env_seconds(MAX_SERVE_AGE_ENV, default, refresh_seconds(), MAX_SERVE_AGE_MAX_SECONDS)


def stale_wait_seconds(cold_wait: float) -> float:
    """The wait for an over-age copy; never longer than the cold wait."""
    return _env_seconds(STALE_WAIT_ENV, STALE_WAIT_DEFAULT_SECONDS, 0.0, cold_wait)


def utc_iso(moment: Optional[datetime] = None) -> str:
    return (moment or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")


def _parse_utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def cockpit_key(tenant_id: Optional[str], roles: Any, view: str = "overview") -> CockpitKey:
    """The only partition of the stored overview: tenant, exact sorted role set, view."""
    names = sorted({str(role).strip().lower() for role in (roles or ()) if str(role).strip()})
    return (str(tenant_id or ""), tuple(names), view)


def unavailable_section(name: str, reason: str, *, snapshot_at: str, source: str = "incomplete_read") -> Dict[str, Any]:
    return {"meta": {"surfaces": {SECTION_SURFACES[name]: {
        "status": "unavailable", "source": source, "reason": reason, "snapshot_at": snapshot_at,
    }}}}


def section_failure(name: str, value: Any) -> Optional[str]:
    """The reason a built section value is not a usable value, or None when it is usable."""
    if not isinstance(value, dict):
        return "section_error"
    surfaces = (value.get("meta") or {}).get("surfaces") or {}
    surface = surfaces.get(SECTION_SURFACES[name])
    if surface is None and name == "trading_pulse":
        surface = surfaces.get("trading_pulse")
    if not isinstance(surface, dict):
        return "section_error"
    if surface.get("status") == "unavailable" or surface.get("source") in _FAILED_SOURCES:
        return str(surface.get("reason") or "section_error")
    if name == "trading_pulse":
        inner = value.get("data") if isinstance(value.get("data"), dict) else value
        scope = (inner.get("summary") or {}).get("operator_scope") if isinstance(inner, dict) else None
        if not isinstance(scope, dict) and isinstance(value.get("operator_scope"), dict):
            scope = value["operator_scope"]
        if isinstance(scope, dict) and scope.get("status") in {"unavailable", "partial"}:
            return str(scope.get("reason") or "operator_scope_" + str(scope.get("status")))
        roster = surfaces.get("runtime_roster")
        if isinstance(roster, dict) and roster.get("status") == "unavailable":
            return str(roster.get("reason") or "runtime_roster_unavailable")
    if name == "runtime_health":
        health = surfaces.get("health_status")
        if isinstance(health, dict) and health.get("status") == "unavailable":
            return str(health.get("reason") or "section_error")
    return None


def stamp_section(
    name: str, value: Dict[str, Any], *, built_at: Optional[str], error: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Copy of ``value`` whose surface carries built_at (and last_refresh_error).

    Copy-on-write along meta.surfaces.<surface>: owner reads may hand out
    borrowed read-only snapshots that must never be mutated.
    """
    key = SECTION_SURFACES[name]
    meta = dict(value.get("meta") or {})
    surfaces = dict(meta.get("surfaces") or {})
    if key not in surfaces and name == "trading_pulse" and "trading_pulse" in surfaces:
        key = "trading_pulse"
    surface = dict(surfaces.get(key) or {"status": "ok", "source": "store"})
    surface["built_at"] = built_at
    if error is not None:
        surface["last_refresh_error"] = dict(error)
    else:
        surface.pop("last_refresh_error", None)
    surfaces[key] = surface
    meta["surfaces"] = surfaces
    return {**value, "meta": meta}


class _Entry:
    __slots__ = ("sections", "errors", "payload", "built_at", "built_mono", "attempt_mono", "size_bytes")

    def __init__(self) -> None:
        self.sections: Dict[str, Dict[str, Any]] = {}
        self.errors: Dict[str, Dict[str, Any]] = {}
        self.payload: Dict[str, Any] = {}
        self.built_at: Optional[str] = None
        self.built_mono: float = 0.0
        self.attempt_mono: float = 0.0
        self.size_bytes: int = 0

    def needs_wait(self, now: float) -> bool:
        # A section failure publishes errors. A failed store only advances the attempt.
        failed = bool(self.errors) or self.attempt_mono > self.built_mono
        since = now - (self.attempt_mono if failed else self.built_mono)
        return since >= max_serve_age_seconds(failed_attempt=failed)


class CockpitReadModel:
    def __init__(self, *, clock: Optional[Callable[[], float]] = None) -> None:
        self.clock = clock or time.monotonic
        self.cond = threading.Condition(threading.Lock())
        self.entries: "OrderedDict[CockpitKey, _Entry]" = OrderedDict()
        self.inflight: Dict[CockpitKey, Future] = {}
        self.rebuilds_started = 0
        self.generation = 0

    def clear(self) -> None:
        """Drop every stored overview (tests and process reset); in-flight builds finish unobserved."""
        with self.cond:
            self.entries.clear()
            self.generation += 1
            self.inflight.clear()  # old-generation builds are abandoned, not awaited
            self.rebuilds_started = 0
            self.cond.notify_all()

    def stats(self) -> Dict[str, Any]:
        with self.cond:
            return {
                "keys": len(self.entries), "rebuilding": len(self.inflight),
                "rebuilds_started": self.rebuilds_started,
                "bytes": {f"{k[0]}|{','.join(k[1])}|{k[2]}": e.size_bytes for k, e in self.entries.items()},
            }

    # -- read path ---------------------------------------------------------
    def read(
        self, key: CockpitKey, *, executor: Any,
        build: Callable[[str], Dict[str, Any]],
        compose: Callable[[Dict[str, Any], str], Dict[str, Any]],
        cold_wait: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Return the stored overview for ``key``; never composes sections on this thread.

        Without a copy the read waits up to the cold wait; with a copy at least
        the max serve age old it waits up to the stale wait; otherwise it
        returns at once.
        """
        context = copy_context()
        interval = refresh_seconds()
        cold_budget = cold_wait_seconds() if cold_wait is None else cold_wait
        stale_budget = stale_wait_seconds(cold_budget)
        begun = self.clock()
        blocked = False
        stale: Optional[_Entry] = None  # the over-age copy this read is waiting to replace
        waited: Optional[Future] = None

        def answer() -> Dict[str, Any]:
            """Caller holds the lock. The newest copy, else the one held before waiting, else building."""
            entry = self.entries.get(key)
            if entry is None:
                entry = stale
            else:
                self.entries.move_to_end(key)
            waited_seconds = max(0.0, self.clock() - begun) if blocked else None
            if entry is None:
                return self._building(compose, waited_seconds)
            exhausted = entry is stale and entry.needs_wait(self.clock())
            return self._render(key, entry, interval, waited_seconds, exhausted)

        with self.cond:
            while True:
                entry = self.entries.get(key)
                if entry is not None:
                    self.entries.move_to_end(key)  # a read counts for eviction even if it then waits
                    now = self.clock()
                    if not entry.needs_wait(now):
                        since = now - max(entry.built_mono, entry.attempt_mono)
                        if since >= interval and key not in self.inflight and len(self.inflight) < MAX_REBUILDS:
                            self._start(key, context, executor, build, compose)
                        return answer()
                    stale = entry
                waited = self.inflight.get(key)
                if waited is None and len(self.inflight) < MAX_REBUILDS:
                    waited = self._start(key, context, executor, build, compose)
                deadline = begun + (cold_budget if stale is None else stale_budget)
                if waited is not None:
                    break
                remaining = deadline - self.clock()
                if remaining <= 0:
                    return answer()
                blocked = True
                self.cond.wait(remaining)
        remaining = deadline - self.clock()
        if remaining > 0:  # no time left is not a wait; an earlier slot wait stays marked
            blocked = True
            try:
                waited.result(timeout=remaining)
            except Exception:  # timed out, or failed (the build records its own failures)
                pass
        with self.cond:
            return answer()

    def _start(self, key, context, executor, build, compose) -> Future:
        """Caller holds the lock. One rebuild per key; the context copy keeps the caller's credential."""
        future = executor.submit(context.run, self._run_build, key, build, compose, self.generation)
        self.inflight[key] = future
        self.rebuilds_started += 1
        return future

    # -- build path --------------------------------------------------------
    def _run_build(
        self, key: CockpitKey, build: Callable[[str], Dict[str, Any]], compose: Callable, generation: int = 0,
    ) -> None:
        started = utc_iso()
        try:
            try:
                results = build(started)
            except Exception as exc:
                log.warning("bff.cockpit read model build failed: %s", type(exc).__name__)
                results = {}
                failure = type(exc).__name__
            else:
                failure = "section_not_built"
            self._store(key, results, failure, compose, generation)
        except Exception as exc:  # never leave a key permanently in flight
            log.warning("bff.cockpit read model store failed: %s", type(exc).__name__)
            with self.cond:
                entry = self.entries.get(key)
                if entry is not None and generation == self.generation:
                    entry.attempt_mono = self.clock()
        finally:
            with self.cond:
                if generation == self.generation:
                    self.inflight.pop(key, None)
                self.cond.notify_all()

    def _store(
        self, key: CockpitKey, results: Dict[str, Any], default_reason: str, compose: Callable, generation: int = 0,
    ) -> None:
        now = utc_iso()
        with self.cond:
            if generation != self.generation:
                return
            previous = self.entries.get(key)
        sections: Dict[str, Dict[str, Any]] = {}
        errors: Dict[str, Dict[str, Any]] = {}
        refreshed = False
        for name in SECTION_SURFACES:
            value = results.get(name)
            reason = section_failure(name, value) if name in results else default_reason
            if reason is None:
                sections[name] = stamp_section(name, value, built_at=now)
                refreshed = True
                continue
            error = {"at": now, "reason": reason}
            if previous is not None and name in previous.sections:
                old = previous.sections[name]
                built = ((old.get("meta") or {}).get("surfaces") or {}).get(SECTION_SURFACES[name], {}).get("built_at")
                if built is None and name == "trading_pulse":
                    built = ((old.get("meta") or {}).get("surfaces") or {}).get("trading_pulse", {}).get("built_at")
                sections[name] = stamp_section(name, old, built_at=built, error=error)
            else:
                failed = value if isinstance(value, dict) else unavailable_section(name, reason, snapshot_at=now)
                sections[name] = stamp_section(name, failed, built_at=None, error=error)
            errors[name] = error
        entry = _Entry()
        entry.sections, entry.errors = sections, errors
        built_at = now if refreshed or previous is None or previous.built_at is None else previous.built_at
        entry.built_at = built_at
        clock = self.clock()
        entry.built_mono = clock if built_at == now else previous.built_mono
        entry.attempt_mono = clock
        entry.payload = compose(sections, built_at)
        try:
            entry.size_bytes = len(json.dumps(entry.payload, default=str, separators=(",", ":")))
        except (TypeError, ValueError):
            entry.size_bytes = 0
        with self.cond:
            if generation != self.generation:
                return  # cleared while building: finish unobserved
            self.entries[key] = entry
            self.entries.move_to_end(key)
            while len(self.entries) > MAX_KEYS:
                self.entries.popitem(last=False)

    # -- rendering ---------------------------------------------------------
    def _render(
        self, key: CockpitKey, entry: _Entry, interval: float,
        waited_seconds: Optional[float] = None, exhausted: bool = False,
    ) -> Dict[str, Any]:
        """Caller holds the lock. Shares the stored body read-only; only meta.read_model is per read."""
        built = _parse_utc(entry.built_at)
        age = max(0.0, (datetime.now(timezone.utc) - built).total_seconds()) if built else None
        since = self.clock() - max(entry.built_mono, entry.attempt_mono)
        status = "refreshing" if exhausted or key in self.inflight else "current"
        read_model = {
            "built_at": entry.built_at,
            "age_seconds": round(age, 3) if age is not None else None,
            "status": status,
            "refresh_after_seconds": round(max(0.0, interval - since), 3),
            "key": {"tenant_id": key[0], "roles": list(key[1]), "view": key[2]},
        }
        if waited_seconds is not None:
            read_model["waited_seconds"] = round(waited_seconds, 3)
        if exhausted:
            read_model["rebuild_wait_exhausted"] = True
        if entry.errors:
            read_model["section_errors"] = {name: dict(err) for name, err in entry.errors.items()}
        payload = entry.payload
        return {**payload, "meta": {**payload["meta"], "read_model": read_model}}

    def _building(self, compose: Callable, waited_seconds: Optional[float] = None) -> Dict[str, Any]:
        now = utc_iso()
        sections = {
            name: unavailable_section(name, "read_model_building", snapshot_at=now) for name in SECTION_SURFACES
        }
        payload = compose(sections, now)
        read_model = {
            "built_at": None, "age_seconds": None, "status": "building",
            "refresh_after_seconds": 0.0,
        }
        if waited_seconds is not None:
            read_model["waited_seconds"] = round(waited_seconds, 3)
        return {**payload, "meta": {**payload["meta"], "read_model": read_model}}


COCKPIT_READ_MODEL = CockpitReadModel()
