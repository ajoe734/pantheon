"""Request owner reads and bounded, read-only cockpit snapshot reuse."""
from collections import OrderedDict
import asyncio
import contextlib
from contextvars import ContextVar, copy_context
from functools import wraps
from http.cookies import SimpleCookie
import inspect
import hashlib
import json
import os
import threading
import time
import sys
import weakref
from typing import Any, Optional
import urllib.error
import urllib.request

authorization: ContextVar[Optional[str]] = ContextVar("owner_read_authorization", default=None)
selected_tenant: ContextVar[Optional[str]] = ContextVar("owner_read_selected_tenant", default=None)
request_read_cache: ContextVar[Optional[dict[Any, Any]]] = ContextVar("owner_read_request_cache", default=None)
management_read_deadline: ContextVar[Optional[float]] = ContextVar("management_read_deadline", default=None)


# Set by the cockpit overview rebuild: persona records are read only for the
# personas that the tenant's runtime bindings reference, never as the whole directory.
referenced_personas_only: ContextVar[bool] = ContextVar("referenced_personas_only", default=False)
cockpit_read_reuse: ContextVar[bool] = ContextVar("cockpit_read_reuse", default=False)
fresh_telemetry_reads: ContextVar[bool] = ContextVar("fresh_telemetry_reads", default=False)
_retaining_port_source: ContextVar[bool] = ContextVar("retaining_port_source", default=False)
_narrow_port_unavailable_sink: ContextVar[Optional[list[tuple[str, Optional[Exception]]]]] = ContextVar(
    "owner_read_narrow_port_unavailable_sink", default=None
)


def note_narrow_port_unavailable(key: str, error: Optional[Exception] = None) -> None:
    """Record that a narrow port read in the current call tree was unavailable.

    Enclosing shared request-cache callers use this signal so an unavailable
    narrow port fallback (such as an empty list) is never cached as a valid
    empty result for other sections in the same request.
    """
    sink = _narrow_port_unavailable_sink.get()
    if sink is not None:
        sink.append((key, error))


@contextlib.contextmanager
def capture_narrow_port_unavailable():
    """Collect narrow-port unavailability signals inside the current call tree."""
    sink: list[tuple[str, Optional[Exception]]] = []
    outer = _narrow_port_unavailable_sink.get()
    token = _narrow_port_unavailable_sink.set(sink)
    try:
        yield sink
    finally:
        _narrow_port_unavailable_sink.reset(token)
        if outer is not None and sink:
            outer.extend(sink)


def _is_shorter_deadline(entry_deadline: Optional[float], caller_deadline: Optional[float]) -> bool:
    """True when ``entry_deadline`` is strictly tighter than ``caller_deadline``."""
    if entry_deadline is None:
        return False
    if caller_deadline is None:
        return True
    return entry_deadline < caller_deadline


def _is_unavailable_result(value: Any) -> bool:
    return value == "unavailable" or (isinstance(value, tuple) and bool(value) and value[0] == "unavailable")


def _is_unavailable_or_empty(ok: bool, value: Any) -> bool:
    if not ok or _is_unavailable_result(value):
        return True
    if value is None or value == [] or value == () or value == {}:
        return True
    return False


def _is_unretainable_snapshot(value: Any) -> bool:
    if _is_unavailable_result(value):
        return True
    if isinstance(value, dict):
        scope = value.get("operator_scope")
        if isinstance(scope, dict) and scope.get("status") in {"unavailable", "partial"}:
            return True
        meta = value.get("meta")
        if isinstance(meta, dict) and meta.get("partial"):
            return True
        data = value.get("data")
        if isinstance(data, dict):
            if data.get("incomplete_sections"):
                return True
            tp = data.get("trading_pulse")
            if isinstance(tp, dict):
                tp_inner = tp.get("data") if isinstance(tp.get("data"), dict) else tp
                tp_scope = (tp_inner.get("summary") or {}).get("operator_scope") if isinstance(tp_inner, dict) else None
                if isinstance(tp_scope, dict) and tp_scope.get("status") in {"unavailable", "partial"}:
                    return True
    return False

_COCKPIT_READ_PATHS = frozenset(
    "/bff/management/" + suffix for suffix in (
        "cockpit", "portfolio-book", "persona-league", "persona-league/rankings",
        "quarterly-ranking", "quarterly-ranking/formula", "persona-fleet",
        "trading-pulse", "trading-pulse/rankings", "shell-summary",
    )
)


_snapshot_pools = weakref.WeakSet()
_snapshot_pools_lock = threading.Lock()


def _snapshot_size(value: Any) -> int:
    """Conservatively charge borrowed subtrees without walking them again.

    An existing entry's charge includes its key and the complete value graph,
    so using it for a nested root can overcount, never undercount. The local
    references survive concurrent eviction; no sizing index is retained.
    """
    with _snapshot_pools_lock:
        pools = list(_snapshot_pools)
    roots = {}
    for pool in pools:
        with pool.lock:
            for expires, root, charge in pool.entries.values():
                if expires > pool.clock() and isinstance(root, (dict, list, tuple)):
                    roots[id(root)] = (root, charge)
    size, seen, pending = 0, set(), [value]
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        known = roots.get(id(item))
        if known is not None and known[0] is item:
            size += known[1]
            continue
        size += sys.getsizeof(item)
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif item is not None and not isinstance(item, (str, int, float, bool, bytes, weakref.ReferenceType)):
            raise TypeError("Only read snapshot values can be reused")
    return size


class ReadSnapshots:
    """Bounded single-flight snapshots. Consumers borrow read-only values.

    TTL starts before computation, never extends on a hit. No failures are
    retained. In-flight slots are bounded as well as retained entries/bytes.
    Oversized or saturated reads compute normally without retention.
    """
    def __init__(self, *, entries=128, bytes_limit=64 * 1024 * 1024, ttl=10.0, clock=None,
                 ttl_limit=30.0):
        self.limit, self.bytes_limit, self.ttl = entries, bytes_limit, min(ttl, ttl_limit)
        self.clock = clock or (lambda: time.monotonic())
        self.lock = threading.Lock()
        self.entries = OrderedDict()
        self._entry_deadlines: dict[Any, Optional[float]] = {}
        self.inflight = {}
        self.retired = OrderedDict()
        self.bytes = 0
        with _snapshot_pools_lock:
            _snapshot_pools.add(self)

    def clear(self):
        with self.lock:
            self.entries.clear()
            self._entry_deadlines.clear()
            self.retired.clear()
            self.bytes = 0

    def _prune(self, now):
        # Caller holds the pool lock. Expiration never depends on access order.
        for key, (expires, _, size) in list(self.entries.items()):
            if now >= expires:
                del self.entries[key]
                self._entry_deadlines.pop(key, None)
                self.bytes -= size
        for mark, (expires, _, _) in list(self.retired.items()):
            if now >= expires:
                del self.retired[mark]

    def retire(self, mark, version, strip):
        """Apply a confirmed write: ``strip(key, value)`` drops what it superseded.

        Retained entries are rewritten in place (same TTL, order and charge,
        which can only overcount). The bounded mark applies the same strip to
        reads that started before the write and are remembered after it.
        """
        with self.lock:
            now = self.clock()
            self._prune(now)
            old = self.retired.pop(mark, None)
            if old is not None and old[1] > version:
                _, version, strip = old
            self.retired[mark] = (now + self.ttl, version, strip)
            while len(self.retired) > self.limit:
                self.retired.popitem(last=False)
            for key, (expires, value, size) in list(self.entries.items()):
                self.entries[key] = (expires, strip(key, value), size)

    def lookup(self, key):
        """Last-good lookup without joining in-flight reads or extending TTL/FIFO."""
        with self.lock:
            self._prune(self.clock())
            entry = self.entries.get(key)
            return entry[1] if entry is not None else None

    def discard(self, key):
        with self.lock:
            old = self.entries.pop(key, None)
            self._entry_deadlines.pop(key, None)
            if old is not None:
                self.bytes -= old[2]

    def remember(self, key, value, *, started_at=None):
        """Retain an explicitly successful read without suppressing fresh reads.

        This opt-in path uses oldest-write eviction. Existing single-flight
        consumers keep their current TTL ceiling and LRU behavior in read().
        started_at can include projection/copy time in the retention window.
        """
        now = self.clock() if started_at is None else started_at
        try:
            size = _snapshot_size((key, value))
        except TypeError:
            size = self.bytes_limit + 1
        with self.lock:
            self._prune(self.clock())
            old = self.entries.pop(key, None)
            self._entry_deadlines.pop(key, None)
            if old is not None:
                self.bytes -= old[2]
            if size > self.bytes_limit or self.clock() >= now + self.ttl:
                return
            for _, _, strip in self.retired.values():
                value = strip(key, value)
            while self.entries and (len(self.entries) >= self.limit or self.bytes + size > self.bytes_limit):
                old_key, (_, _, old_size) = self.entries.popitem(last=False)
                self._entry_deadlines.pop(old_key, None)
                self.bytes -= old_size
            self.entries[key] = (now + self.ttl, value, size)
            self._entry_deadlines[key] = None
            self.bytes += size

    def read(self, key, compute):
        while True:
            now = self.clock()
            caller_deadline = management_read_deadline.get()
            with self.lock:
                self._prune(now)
                entry = self.entries.get(key)
                if entry is not None:
                    entry_deadline = self._entry_deadlines.get(key)
                    if not (
                        _is_unavailable_or_empty(True, entry[1])
                        and _is_shorter_deadline(entry_deadline, caller_deadline)
                    ):
                        self.entries.move_to_end(key)
                        return entry[1]
                flight = self.inflight.get(key)
                leader = flight is None
                if leader and len(self.inflight) < self.limit:
                    flight = {"event": threading.Event(), "deadline": caller_deadline}
                    self.inflight[key] = flight
            if flight is None:
                return compute()
            if not leader:
                remaining = remaining_management_read_budget(30.0)
                if not flight["event"].wait(max(0.0, remaining)):
                    raise TimeoutError("snapshot read timed out waiting for in-flight read")
                if "value" in flight:
                    value = flight["value"]
                    unusable = bool(flight.get("narrow_unavailable")) or _is_unavailable_or_empty(True, value)
                    if unusable and _is_shorter_deadline(flight.get("deadline"), caller_deadline):
                        rem_after = remaining_management_read_budget()
                        if rem_after is None or rem_after > 0.0:
                            continue
                    if flight.get("narrow_unavailable"):
                        outer_sink = _narrow_port_unavailable_sink.get()
                        if outer_sink is not None:
                            outer_sink.extend(flight["narrow_unavailable"])
                    return value
                if _is_shorter_deadline(flight.get("deadline"), caller_deadline):
                    rem_after = remaining_management_read_budget()
                    if rem_after is None or rem_after > 0.0:
                        continue
                # A failed read is shared only with its current waiters, never
                # retained for the next request or turned into healthy empty data.
                raise flight["error"]
            try:
                with capture_narrow_port_unavailable() as sink:
                    value = compute()
                flight["value"] = value
                if sink:
                    flight["narrow_unavailable"] = list(sink)
                try:
                    size = _snapshot_size((key, value))
                    if sink or _is_unretainable_snapshot(value):
                        size = self.bytes_limit + 1
                except TypeError:
                    size = self.bytes_limit + 1
                with self.lock:
                    now_after = self.clock()
                    self._prune(now_after)
                    old = self.entries.pop(key, None)
                    self._entry_deadlines.pop(key, None)
                    if old is not None:
                        self.bytes -= old[2]
                    if size <= self.bytes_limit and now_after < now + self.ttl:
                        while self.entries and (len(self.entries) >= self.limit or self.bytes + size > self.bytes_limit):
                            old_key, (_, _, old_size) = self.entries.popitem(last=False)
                            self._entry_deadlines.pop(old_key, None)
                            self.bytes -= old_size
                        self.entries[key] = (now + self.ttl, value, size)
                        self._entry_deadlines[key] = caller_deadline
                        self.bytes += size
                return value
            except BaseException as exc:
                flight["error"] = exc
                raise
            finally:
                with self.lock:
                    self.inflight.pop(key, None)
                flight["event"].set()


cockpit_snapshots = ReadSnapshots()


def _seed_request_sources(caller: bytes) -> None:
    """Hydrate request keys used by ports' batch-aware detail lookups.

    A projection hit can skip the collection read that originally primed
    these keys. Replaying only completed source tuples prevents a page's
    allowed-actions enrichment from falling back to N single-persona reads.
    """
    cache = request_read_cache.get()
    if cache is None:
        return
    tenant = selected_tenant.get()
    caller_deadline = management_read_deadline.get()
    now = cockpit_snapshots.clock()
    to_seed: list[tuple[Any, Any, Optional[float]]] = []
    with cockpit_snapshots.lock:
        for key, (expires, value, _) in cockpit_snapshots.entries.items():
            if (expires > now and key[:2] == (caller, tenant)
                    and isinstance(key[2], tuple) and key[2]
                    and key[2][0] in {"pcr_personas", "pcr_bindings", "pcr_runtime_bindings", "pcr_pools", "pcr_plans"}):
                entry_deadline = cockpit_snapshots._entry_deadlines.get(key)
                if _is_unavailable_or_empty(True, value) and _is_shorter_deadline(entry_deadline, caller_deadline):
                    continue
                to_seed.append((key[2], value, entry_deadline))
    if to_seed:
        with _CACHE_LOCK:
            deadlines = _key_deadlines_map(cache)
            for req_key, value, entry_deadline in to_seed:
                if req_key not in cache:
                    cache[req_key] = (True, value)
                    deadlines[req_key] = entry_deadline


def reusable_read_snapshot(key: Any, compute: Any) -> Any:
    """Explicit opt-in borrowed snapshot, partitioned by caller and tenant.

    Only the listed GET routes enable reuse. Command, background, and direct
    service callers retain the ordinary request-scoped semantics.
    """
    if not cockpit_read_reuse.get() or not authorization.get():
        return compute()
    caller = hashlib.sha256(authorization.get().encode()).digest()
    def load():
        # The port owns the retained collection and its failure semantics.
        # Its nested transport read stays request-local; retaining both
        # snapshots walks and charges the same large JSON graph twice.
        token = _retaining_port_source.set(
            isinstance(key, tuple) and bool(key) and str(key[0]).startswith("pcr_")
        )
        try:
            return compute()
        finally:
            _retaining_port_source.reset(token)
    value = cockpit_snapshots.read((caller, selected_tenant.get(), key), load)
    _seed_request_sources(caller)
    return value


def read_model_snapshot(fn):
    """Reuse a read-only service DTO after its HTTP route authenticated the caller.

    Snapshot time is the time of computation, preserved on hits. Identity is
    partitioned by the authenticated caller, not by a freshly-created identity
    object's address. Request progress dictionaries are never retained.
    """
    def freeze(value):
        if isinstance(value, dict):
            return tuple(sorted((k, freeze(v)) for k, v in value.items()))
        if isinstance(value, (tuple, list)):
            return tuple(freeze(v) for v in value)
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return weakref.ref(value)

    @wraps(fn)
    def shared(*args, **kwargs):
        if not cockpit_read_reuse.get() or not authorization.get():
            return fn(*args, **kwargs)
        try:
            key = ("read_model", weakref.ref(fn), freeze(args), freeze({
                k: v for k, v in kwargs.items()
                if k not in {"snapshot_at", "identity", "completed_sections"}
            }))
            hash(key)
        except TypeError:
            return fn(*args, **kwargs)
        return reusable_read_snapshot(key, lambda: fn(*args, **kwargs))
    return shared


def json_read_response(fn):
    """Encode already-JSON read DTOs once, skipping recursive DTO conversion."""
    from starlette.responses import JSONResponse, Response

    def encode(value):
        return value if isinstance(value, Response) else JSONResponse(value)

    if inspect.iscoroutinefunction(fn):
        @wraps(fn)
        async def async_response(*args, **kwargs):
            value = await fn(*args, **kwargs)
            return await asyncio.to_thread(encode, value)
        return async_response
    @wraps(fn)
    def sync_response(*args, **kwargs):
        return encode(fn(*args, **kwargs))
    return sync_response


def remaining_management_read_budget(
    default: Optional[float] = None,
    *,
    reserve_seconds: float = 0.0,
) -> Optional[float]:
    """Return remaining seconds before the active management_read_deadline, if any."""
    deadline = management_read_deadline.get()
    if deadline is None:
        return default
    remaining = max(0.0, deadline - time.monotonic() - max(0.0, reserve_seconds))
    if default is None:
        return remaining
    return min(float(default), remaining)

_CACHE_LOCK = threading.Lock()
_KEY_LOCKS_SENTINEL = object()
_KEY_DEADLINES_SENTINEL = object()


class _RequestReadCache(dict):
    def __init__(self) -> None:
        super().__init__()
        self._key_locks: dict[Any, threading.RLock] = {}
        self._key_deadlines: dict[Any, Optional[float]] = {}


def _key_deadlines_map(cache: dict[Any, Any]) -> dict[Any, Optional[float]]:
    """Return the per-key deadline map for ``cache``. Caller holds ``_CACHE_LOCK``."""
    deadlines = getattr(cache, "_key_deadlines", None)
    if not isinstance(deadlines, dict):
        deadlines = cache.get(_KEY_DEADLINES_SENTINEL)
        if not isinstance(deadlines, dict):
            deadlines = {}
            try:
                setattr(cache, "_key_deadlines", deadlines)
            except AttributeError:
                cache[_KEY_DEADLINES_SENTINEL] = deadlines
    return deadlines


def _get_reusable_cached_entry(
    cache: dict[Any, Any], key: Any, caller_deadline: Optional[float]
) -> Optional[tuple[bool, Any]]:
    with _CACHE_LOCK:
        if key not in cache:
            return None
        entry = cache[key]
        entry_deadline = _key_deadlines_map(cache).get(key)
    ok, val = entry
    if _is_unavailable_or_empty(ok, val) and _is_shorter_deadline(entry_deadline, caller_deadline):
        return None
    return entry


def _store_cached_entry(
    cache: dict[Any, Any], key: Any, ok: bool, val: Any, caller_deadline: Optional[float]
) -> None:
    with _CACHE_LOCK:
        cache[key] = (ok, val)
        _key_deadlines_map(cache)[key] = caller_deadline


def _key_lock(cache: dict[Any, Any], key: Any) -> threading.RLock:
    with _CACHE_LOCK:
        locks = getattr(cache, "_key_locks", None)
        if not isinstance(locks, dict):
            locks = cache.get(_KEY_LOCKS_SENTINEL)
            if not isinstance(locks, dict):
                locks = {}
                try:
                    setattr(cache, "_key_locks", locks)
                except AttributeError:
                    cache[_KEY_LOCKS_SENTINEL] = locks
        lock = locks.get(key)
        if lock is None:
            lock = threading.RLock()
            locks[key] = lock
        return lock


class request_read_scope:
    def __enter__(self):
        self._tok = request_read_cache.set(_RequestReadCache()) if request_read_cache.get() is None else None
        return self

    def __exit__(self, *exc):
        if self._tok is not None:
            request_read_cache.reset(self._tok)

    def __call__(self, fn):
        if inspect.iscoroutinefunction(fn):
            @wraps(fn)
            async def _aw(*a, **kw):
                with request_read_scope():
                    return await fn(*a, **kw)
            return _aw
        @wraps(fn)
        def _w(*a, **kw):
            with request_read_scope():
                return fn(*a, **kw)
        return _w


def cached_owner_call(key: Any, fn: Any) -> Any:
    cache = request_read_cache.get()
    if cache is None:
        return fn()
    caller_deadline = management_read_deadline.get()
    cached = _get_reusable_cached_entry(cache, key, caller_deadline)
    if cached is not None:
        ok, val = cached
        if not ok:
            raise val
        return val
    lock = _key_lock(cache, key)
    remaining = remaining_management_read_budget()
    if remaining is not None:
        if remaining <= 0.0:
            raise TimeoutError("owner read budget exhausted")
        if not lock.acquire(timeout=remaining):
            raise TimeoutError("owner read timed out waiting for in-flight read")
    else:
        lock.acquire()
    try:
        cached = _get_reusable_cached_entry(cache, key, caller_deadline)
        if cached is not None:
            ok, val = cached
            if not ok:
                raise val
            return val
        rem_inner = remaining_management_read_budget()
        if rem_inner is not None and rem_inner <= 0.0:
            raise TimeoutError("owner read budget exhausted")
        try:
            # These are source collections whose ports copy or only
            # inspect borrowed rows. Do not extend reuse to arbitrary
            # request keys (which may hold mutable command state).
            reusable = isinstance(key, tuple) and key and key[0] in {
                "http_records", "pcr_personas", "pcr_bindings", "pcr_runtime_bindings",
                "pcr_pools", "pcr_plans", "approval_records", "evo_records", "incidents_list",
                "rsp_sessions", "rsp_cap_snaps", "rsp_paper_monitoring",
                "rsp_strategy_persona_binding_counts", "persona_records_merged",
            }
            # The directory wrapper borrows the pcr_personas source
            # already retained above. Keep its request-local single
            # flight, without retaining and sizing a second copy of
            # the complete directory for the same reuse window.
            if reusable and key[0] == "http_records" and _retaining_port_source.get():
                reusable = False
            # Pulse DTOs are rebuilt from the current owner summaries.
            # Other cockpit routes retain their existing source reuse.
            if (reusable and fresh_telemetry_reads.get() and key[0] == "http_records"
                    and key[1].split("?", 1)[0] in {
                        "/api/telemetry/runtime-summaries", "/api/telemetry/summaries",
                    }):
                reusable = False
            with capture_narrow_port_unavailable() as sink:
                val = reusable_read_snapshot(key, fn) if reusable else fn()
        except Exception as exc:
            _store_cached_entry(cache, key, False, exc, caller_deadline)
            raise
        if sink and not _is_unavailable_result(val):
            # A narrow port read inside fn() was unavailable and returned a
            # fallback value (such as []). Never cache that fallback for other
            # sections in the same request.
            return val
        _store_cached_entry(cache, key, True, val, caller_deadline)
        return val
    finally:
        lock.release()


def referenced_persona_records(owner: Any, bindings: Any, tenant: Optional[str] = None) -> list:
    """Persona records for the personas the tenant's runtime bindings reference.

    One ``get_persona`` read per distinct persona id (request-scoped single
    flight), sorted by id; a binding that claims another tenant is skipped.
    A missing persona is left out; an owner failure propagates exactly as the
    directory read's failure does.
    """
    tenant = tenant or selected_tenant.get()
    ids = set()
    for binding in bindings or []:
        if not isinstance(binding, dict):
            continue
        pid = str(binding.get("persona_id") or "").strip()
        if not pid:
            continue
        metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
        claims = {v for v in (binding.get("tenant_id"), metadata.get("tenant_id")) if v not in (None, "")}
        if claims and tenant and tenant not in claims:
            continue
        ids.add(pid)
    records = []
    for pid in sorted(ids):
        record = cached_owner_call(
            ("persona_referenced_record", id(owner), tenant, pid), lambda pid=pid: owner.get_persona(pid),
        )
        if isinstance(record, dict):
            records.append(record)
    return records


def shared_persona_directory_list(owner: Any, read_persona_list: Any, bindings: Any = None) -> Any:
    """One persona-directory read per request for read-only callers.

    ``list_personas`` deep-copies the whole directory on every call. Read-only
    fleet callers within one request reuse a single result (value or failure);
    they must not mutate nested values. Without a request cache this is one
    ordinary read, so default owner APIs keep independent mutable outputs.
    ``owner`` is the stable store the list is read from; the key includes its
    identity so a different explicit store in the same request never receives
    another owner's snapshot.
    """
    if bindings is not None and referenced_personas_only.get():
        return referenced_persona_records(owner, bindings)
    return cached_owner_call(
        ("persona_directory_list_shared", id(owner), selected_tenant.get()),
        read_persona_list,
    )


def submit_owner_read(executor: Any, fn: Any, *, warm_key: Optional[str] = None) -> Any:
    """Submit one owner read in a copy of the request context.

    A read that starts after its request's management_read_deadline has passed
    is skipped, so abandoned requests (e.g. a reloaded page) stop occupying the
    shared worker pool. With ``warm_key``, a prefetch already submitted in this
    request is not submitted again (returns None); the request cache dedupes the
    read itself, but a duplicate task would still hold a worker while blocked on
    the in-flight key lock. No state outlives the request's cache.
    """
    if warm_key is not None:
        cache = request_read_cache.get()
        if cache is not None:
            marker = ("owner_warm_submitted", warm_key)
            with _CACHE_LOCK:
                if marker in cache:
                    return None
                cache[marker] = (True, None)

    def _run() -> Any:
        remaining = remaining_management_read_budget()
        if remaining is not None and remaining <= 0.0:
            raise TimeoutError("owner read skipped: request read budget exhausted")
        return fn()

    return executor.submit(copy_context().run, _run)


def evict_request_read_keys(*prefixes: str) -> None:
    cache = request_read_cache.get()
    if cache is None:
        return
    with _CACHE_LOCK:
        deadlines = _key_deadlines_map(cache)
        for k in [k for k in tuple(cache) if isinstance(k, tuple) and k and any(str(k[0]).startswith(p) or p in str(k[:2]) for p in prefixes)]:
            cache.pop(k, None)
            deadlines.pop(k, None)

from ..command_adapters.base import (
    ActionUnavailableError,
    bound_tenant,
    capital_url,
    deployment_url,
    evolution_owner_request,
    evolution_url,
    get_base_url,
    http_request_json,
    record_downstream_outcome,
)
from ..governance import approval_owner


class OwnerReadContextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            # lifespan tasks inherit this context for the process lifetime;
            # they must never share one request cache.
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        caller_auth = headers.get(b"authorization", b"").decode().strip()
        if not caller_auth:
            cookie = SimpleCookie()
            try:
                cookie.load(headers.get(b"cookie", b"").decode())
                session = cookie.get("pantheon_session")
                if session and session.value:
                    caller_auth = f"Bearer {session.value}"
            except (UnicodeDecodeError, ValueError):
                caller_auth = ""
        token = authorization.set(caller_auth or None)
        tenant_token = selected_tenant.set(headers.get(b"x-tenant-id", b"").decode().strip() or None)
        cache_token = request_read_cache.set(_RequestReadCache())
        reuse_token = cockpit_read_reuse.set(
            scope.get("method") == "GET" and scope.get("path") in _COCKPIT_READ_PATHS
        )
        telemetry_token = fresh_telemetry_reads.set(
            scope.get("method") == "GET" and scope.get("path") in {
                "/bff/management/trading-pulse", "/bff/management/trading-pulse/rankings",
            }
        )
        try:
            await self.app(scope, receive, send)
        finally:
            fresh_telemetry_reads.reset(telemetry_token)
            cockpit_read_reuse.reset(reuse_token)
            request_read_cache.reset(cache_token)
            selected_tenant.reset(tenant_token)
            authorization.reset(token)


def verified_caller_tenant(payload: Any = None, tenant_id: Optional[str] = None) -> str:
    auth = authorization.get()
    caller_token = auth.removeprefix("Bearer ").strip() if auth else None
    tid = tenant_id or selected_tenant.get()
    return bound_tenant(payload or {}, tenant_id=tid, auth_token=caller_token)


def read_records(url_builder, path, key=None):
    auth = authorization.get()
    if not auth:
        raise RuntimeError("Owner reads require the caller's authorization")
    token = auth.removeprefix("Bearer ")
    # No implicit selection: bound_tenant uses the verified primary/sole tenant or fails closed.
    tenant = selected_tenant.get()
    url = url_builder(path)

    def _fetch():
        rem = remaining_management_read_budget()
        body = http_request_json(
            url,
            auth_token=token,
            tenant_id=tenant,
            **({"timeout": rem} if rem is not None else {}),
        )
        records = body.get(key) if key and isinstance(body, dict) else body
        if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
            raise RuntimeError(f"Invalid owner collection for {path}")
        return records

    return cached_owner_call(("http_records", path, url, key, token, tenant), _fetch)


def read_persona_pool_versions(persona_id: str, tenant_id: str) -> Any:
    """Persona owner strategy pool versions as the caller; one bounded owner read."""
    from urllib.parse import quote

    auth = authorization.get()
    if not auth:
        raise RuntimeError("Owner reads require the caller's authorization")
    base = get_base_url("PANTHEON_PERSONA_API_URL", "PANTHEON_PERSONA_SERVICE_URL")
    url = base + f"/api/personas/{quote(persona_id, safe='')}/strategy-pool/versions"
    token = auth.removeprefix("Bearer ")

    def _fetch():
        rem = remaining_management_read_budget(2.0)
        return http_request_json(url, auth_token=token, tenant_id=tenant_id, timeout=rem)

    return cached_owner_call(("persona_pool_versions", url, token, tenant_id), _fetch)


def read_registry_entry(registry_id: str, tenant_id: str) -> Any:
    """Registry owner entry as the caller through PANTHEON_REGISTRY_API_URL; ``{}`` if absent.

    Same owner URL and caller principal the persona pool reads use on hosted; no
    service credential is needed or read here.
    """
    from urllib.parse import quote

    auth = authorization.get()
    if not auth:
        raise RuntimeError("Owner reads require the caller's authorization")
    base = get_base_url("PANTHEON_REGISTRY_API_URL", "PANTHEON_REGISTRY_URL")
    url = base + "/api/registry/entries/" + quote(registry_id, safe="")
    token = auth.removeprefix("Bearer ")

    def _fetch():
        rem = remaining_management_read_budget(2.0)
        try:
            payload = http_request_json(url, auth_token=token, tenant_id=tenant_id, timeout=rem)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {}
            raise
        entry = payload.get("entry") if isinstance(payload, dict) else None
        if not isinstance(entry, dict) or entry.get("registry_id") != registry_id:
            raise RuntimeError("registry returned a malformed or mismatched entry")
        return entry

    return cached_owner_call(("registry_entry", url, token, tenant_id), _fetch)


def _evolution_http_get(url: str, caller_token: str, tenant_id: str) -> Any:
    rem = remaining_management_read_budget()
    try:
        return evolution_owner_request(
            url,
            caller_token=caller_token,
            tenant_id=tenant_id,
            **({"timeout": rem} if rem is not None else {}),
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise ActionUnavailableError(
                f"Evolution owner access forbidden for tenant {tenant_id}",
                downstream_status=403,
            ) from exc
        elif exc.code == 401:
            raise ActionUnavailableError(
                "Evolution owner authentication failed",
                downstream_status=403,
            ) from exc
        raise ActionUnavailableError(
            f"Evolution owner request failed with status {exc.code}",
            downstream_status=exc.code if exc.code in (403, 503) else 503,
        ) from exc
    except ActionUnavailableError:
        raise
    except Exception as exc:
        raise ActionUnavailableError(
            f"Evolution owner unavailable: {exc}",
            downstream_status=503,
        ) from exc


def read_evolution_records(url_builder, path, key=None):
    if cockpit_read_reuse.get() and path == DECIDABLE_EVOLUTION_QUERY_PATH:
        return [r for r in read_evolution_records(url_builder, "/api/evolution/proposals", key)
                if str(r.get("decision_state") or "").lower() in DECIDABLE_EVOLUTION_STATES]
    auth = authorization.get()
    if not auth:
        raise RuntimeError("Owner reads require the caller's authorization")
    caller_token = auth.removeprefix("Bearer ").strip()

    # If the target service URL is unconfigured, fail fast with URL configuration error
    url = url_builder(path)

    tenant = selected_tenant.get()
    caller_tenant = bound_tenant({}, tenant_id=tenant, auth_token=caller_token)

    service_token = os.getenv("EVOLUTION_AUTH_TOKEN", "").strip()
    if not service_token:
        raise ActionUnavailableError(
            "Evolution owner authentication is unconfigured (missing EVOLUTION_AUTH_TOKEN)",
            downstream_status=503,
        )

    def _fetch():
        body = _evolution_http_get(url, caller_token, caller_tenant)
        records = body.get(key) if key and isinstance(body, dict) else body
        if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
            raise RuntimeError(f"Invalid owner collection for {path}")
        return records

    return cached_owner_call(("evo_records", path, url, key, caller_tenant, service_token), _fetch)


def read_evolution_object(url_builder, path, query=None):
    """Read one JSON object from the Evolution owner with the caller's identity."""
    from urllib.parse import urlencode

    auth = authorization.get()
    if not auth:
        raise RuntimeError("Owner reads require the caller's authorization")
    caller_token = auth.removeprefix("Bearer ").strip()
    full_path = path + ("?" + urlencode(sorted((query or {}).items())) if query else "")
    url = url_builder(full_path)
    tenant = selected_tenant.get()
    caller_tenant = bound_tenant({}, tenant_id=tenant, auth_token=caller_token)

    service_token = os.getenv("EVOLUTION_AUTH_TOKEN", "").strip()
    if not service_token:
        raise ActionUnavailableError(
            "Evolution owner authentication is unconfigured (missing EVOLUTION_AUTH_TOKEN)",
            downstream_status=503,
        )

    def _fetch():
        body = _evolution_http_get(url, caller_token, caller_tenant)
        if not isinstance(body, dict):
            raise RuntimeError(f"Invalid owner object for {path}")
        return body

    return cached_owner_call(("evo_object", full_path, url, caller_tenant, service_token), _fetch)


def telemetry_summaries():
    """Read the authenticated Telemetry owner projection in the current request context."""
    from ..command_adapters.base import get_base_url

    return read_records(
        lambda path: get_base_url("PANTHEON_TELEMETRY_API_URL", "PANTHEON_TELEMETRY_URL") + path,
        "/api/telemetry/runtime-summaries",
        "summaries",
    )


class PaperAccountHistoryRefused(RuntimeError):
    """The Telemetry owner answered with a typed refusal (HTTP 503/404) for an account history."""

    def __init__(self, reason: str, status: Optional[int] = None):
        super().__init__(reason)
        self.reason = reason
        self.status = status


def telemetry_paper_account_history(runtime_id: str, binding_id: str):
    """Read every fill of one paper account across its binding lineage, with the caller's identity.

    Returns the owner body only when it says ``complete: true``; a typed refusal
    or any transport failure raises, so a caller can never treat it as "no fills".
    """
    import json as _json
    from urllib.parse import quote, urlencode
    from ..command_adapters.base import get_base_url

    auth = authorization.get()
    if not auth:
        raise RuntimeError("Owner reads require the caller's authorization")
    token = auth.removeprefix("Bearer ")
    tenant = selected_tenant.get()
    path = f"/api/telemetry/paper-accounts/{quote(str(runtime_id), safe='')}/history?" + urlencode(
        {"binding_id": str(binding_id)})
    url = get_base_url("PANTHEON_TELEMETRY_API_URL", "PANTHEON_TELEMETRY_URL") + path

    def _fetch():
        rem = remaining_management_read_budget()
        try:
            body = http_request_json(
                url, auth_token=token, tenant_id=tenant, **({"timeout": rem} if rem is not None else {}))
        except urllib.error.HTTPError as exc:
            reason = None
            try:
                parsed = _json.loads(exc.read().decode("utf-8"))
                reason = parsed.get("reason") if isinstance(parsed, dict) else None
            except Exception:  # noqa: BLE001 - the status alone is still a refusal
                reason = None
            raise PaperAccountHistoryRefused(
                str(reason or f"paper_account_history_http_{exc.code}"), int(exc.code)) from exc
        if not isinstance(body, dict) or body.get("complete") is not True or not isinstance(body.get("events"), list):
            reason = body.get("reason") if isinstance(body, dict) else None
            raise PaperAccountHistoryRefused(str(reason or "paper_account_history_incomplete"))
        return body

    return cached_owner_call(("paper_account_history", url, token, tenant), _fetch)


def telemetry_pool_equity_history(runtime_id: str):
    """One runtime summary with every retained daily equity row (``include=pool_equity_history``).

    The one extra owner read of the strategy paper-results route. Returns the owner body
    only when it carries a ``pool_equity_history`` list; a transport failure raises.
    """
    from urllib.parse import quote
    from ..command_adapters.base import get_base_url

    auth = authorization.get()
    if not auth:
        raise RuntimeError("Owner reads require the caller's authorization")
    token = auth.removeprefix("Bearer ")
    tenant = selected_tenant.get()
    url = (get_base_url("PANTHEON_TELEMETRY_API_URL", "PANTHEON_TELEMETRY_URL")
           + f"/api/telemetry/runtime-summaries/{quote(str(runtime_id), safe='')}?include=pool_equity_history")

    def _fetch():
        rem = remaining_management_read_budget()
        body = http_request_json(
            url, auth_token=token, tenant_id=tenant, **({"timeout": rem} if rem is not None else {}))
        if not isinstance(body, dict):
            raise RuntimeError("pool_equity_history_invalid_body")
        return body

    return cached_owner_call(("pool_equity_history", url, token, tenant), _fetch)


def approval_records():
    if not authorization.get():
        raise RuntimeError("Governance reads require the caller's authorization")
    return cached_owner_call(("approval_records", authorization.get(), selected_tenant.get()), lambda: approval_owner.list_decisions(authorization.get()))


_DEFAULT_APPROVAL_RECORDS = approval_records

DECIDABLE_EVOLUTION_STATES: tuple[str, ...] = ("reviewed", "under_review", "in_review")
DECIDABLE_EVOLUTION_QUERY_PATH = "/api/evolution/proposals?decision_state=reviewed,under_review,in_review"


def pending_approval_records():
    if cockpit_read_reuse.get() and approval_records is _DEFAULT_APPROVAL_RECORDS:
        # Match the owner's decision_state query, then its pending_only filter.
        # Reviewed/in_review/pending aliases are not owner states in that query.
        return [r for r in approval_records()
                if str(r.get("decision_state") or r.get("state") or "").lower()
                in approval_owner.OWNER_PENDING_DECISION_STATES]
    if approval_records is not _DEFAULT_APPROVAL_RECORDS:
        return [
            r
            for r in (approval_records() or [])
            if str(r.get("decision_state") or r.get("state") or r.get("status") or "").strip().lower()
            in {"proposed", "under_review", "reviewed", "pending", "in_review"}
        ]
    if not authorization.get():
        raise RuntimeError("Governance reads require the caller's authorization")
    return cached_owner_call(
        ("pending_approval_records", authorization.get(), selected_tenant.get()),
        lambda: approval_owner.list_decisions(
            authorization.get(),
            pending_only=True,
            owner_decision_states=approval_owner.OWNER_PENDING_DECISION_STATES,
        ),
    )


def approval_records_by_ids(decision_ids):
    clean_ids = tuple(
        dict.fromkeys(
            clean
            for raw in (decision_ids or ())
            for part in str(raw or "").split(",")
            if (clean := part.strip())
        )
    )
    if not clean_ids:
        return []
    if cockpit_read_reuse.get() or approval_records is not _DEFAULT_APPROVAL_RECORDS:
        want = set(clean_ids)
        return [
            r
            for r in (approval_records() or [])
            if str(r.get("decision_id") or r.get("id") or "").strip() in want
        ]
    if not authorization.get():
        raise RuntimeError("Governance reads require the caller's authorization")
    return cached_owner_call(
        ("approval_records_by_ids", tuple(sorted(clean_ids)), authorization.get(), selected_tenant.get()),
        lambda: approval_owner.list_decisions(
            authorization.get(),
            decision_ids=clean_ids,
        ),
    )


def decidable_evolution_records(persona_store=None):
    from ..ports.lifecycle_telemetry_governance import DomainGovernancePort

    if hasattr(persona_store, "list_evolution_decisions") and not os.getenv("PANTHEON_EVOLUTION_API_URL", "").strip():
        raw = persona_store.list_evolution_decisions()
    else:
        raw = read_evolution_records(evolution_url, DECIDABLE_EVOLUTION_QUERY_PATH)
    items = []
    for r in (raw or []):
        d = dict(r)
        meta = d.get("metadata") or {}
        if "program_id" in meta and not d.get("program_id"):
            d["program_id"] = meta["program_id"]
        if "resolved_at" in meta and not d.get("resolved_at"):
            d["resolved_at"] = meta["resolved_at"]
        projected = {**d, **DomainGovernancePort.project_evolution_decision(d)}
        status = str(projected.get("decision_state") or projected.get("status") or "").strip().lower()
        if status in DECIDABLE_EVOLUTION_STATES:
            items.append(projected)
    return items


def latest_ranking_snapshot(ranking_store=None, *, surface: str = "quarterly"):
    from ..ports import rankings as rankings_port

    def _fetch():
        if isinstance(ranking_store, rankings_port.RankingSnapshotReadPort):
            reader = ranking_store
        elif ranking_store is not None:
            reader = rankings_port.RankingSnapshotReadPort(ranking_store)
        elif (
            rankings_port.create_ranking_reader is not rankings_port._DEFAULT_CREATE_RANKING_READER
            or os.getenv("RANKING_STORE_DSN")
            or os.getenv("DATABASE_URL")
        ):
            reader = rankings_port.create_ranking_reader()
        else:
            return None
        return reader.get_latest_ranking_snapshot(surface=surface)

    return cached_owner_call(
        ("latest_ranking_snapshot", id(ranking_store), surface, selected_tenant.get()),
        _fetch,
    )


def create_owner_domain_ports(persona_store=None, ranking_store=None):
    from ..ports.persona_capital_runtime import (
        CapitalPoolPort, DeploymentPlanPort, EvolutionProjectionPort,
        PersonaCapitalRuntimeDomainPort, PersonaFleetPort, RankingProjectionPort, RuntimePort,
    )
    from services.rankings.store import build_rankings_read_store

    def rankings():
        return cached_owner_call(("rankings_store", id(ranking_store), selected_tenant.get()), lambda: [r.to_dict() for r in (ranking_store or build_rankings_read_store()).list_rankings()])

    def ranking_formulas():
        from ..personas.service import _pm12_quarter_formula_payload
        return [_pm12_quarter_formula_payload()]

    return PersonaCapitalRuntimeDomainPort(
        persona_port=PersonaFleetPort(store=persona_store),
        capital_port=CapitalPoolPort(
            pools_provider=lambda: read_records(capital_url, "/api/capital-pools"),
            bindings_provider=lambda: read_records(capital_url, "/api/bindings"),
        ),
        deployment_port=DeploymentPlanPort(
            plans_provider=lambda: read_records(deployment_url, "/api/deployment/plans"),
        ),
        runtime_port=RuntimePort(
            runtime_bindings_provider=lambda: read_records(
                lambda path: get_base_url("PANTHEON_RUNTIME_MANAGER_URL") + path,
                "/api/runtime-bindings", "bindings",
            ),
        ),
        ranking_port=RankingProjectionPort(
            rankings_reader=rankings,
            ranking_formulas_reader=ranking_formulas,
            rebalances_reader=lambda: read_records(capital_url, "/api/rebalances"),
            capital_allocations_reader=lambda: read_records(capital_url, "/api/allocations", "items"),
            containments_reader=lambda: read_records(capital_url, "/api/containments"),
        ),
        evolution_port=EvolutionProjectionPort(
            evolution_programs_reader=lambda: read_evolution_records(evolution_url, "/api/evolution/programs", "items"),
            evolution_qualification_reader=lambda query: read_evolution_object(evolution_url, "/api/evolution/program-qualification", query),
            evolution_decisions_reader=lambda: persona_store.list_evolution_decisions() if hasattr(persona_store, "list_evolution_decisions") and not os.getenv("PANTHEON_EVOLUTION_API_URL", "").strip() else read_evolution_records(evolution_url, "/api/evolution/proposals"),
        ),
    )
