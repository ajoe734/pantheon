"""Bounded read-only ``factor_series`` widget adapter (AGORA-VIZ v2.3).

Delegates all calculation to canonical ``services.registry.factor_rule`` under
``evaluator_semantics_version="factor_rule_eval.v2"`` inside an isolated bounded
subprocess worker pool (``factor_executor.py``). Never creates Research Runs or
StrategyArtifacts and never zero-fills nulls.

Security & Correctness Invariants (SD_FREEZE_DATA_FACTOR.md):
- Entitlement re-validation runs BEFORE any cache lookup on every query; revocation
  within TTL immediately purges principal+dataset cache entries and returns
  ``DATASET_NOT_ENTITLED``.
- Result cache keys are bound to the immutable 5-tuple
  ``(dataset_digest, evaluator_semantics_version, pit_policy_id, entitlement_scope_hash, canonical_query)``
  and omitted ``cutoff`` never reuses an earlier cached entry.
- Per-bar PIT visibility, governed availability lag, per-point ``validity_reason``,
  and exact ``warmup_count`` come exclusively from ``factor_rule.evaluate_factor_series_detailed``.

Runtime Budget (in-memory only; 0 B/day persistent growth):
- Result cache: LRU-capped at ``CACHE_MAX_ENTRIES`` (256) AND ``CACHE_MAX_BYTES``
  (16 MiB total, 2 MiB max single entry), TTL ``CACHE_TTL_SECONDS`` (15 s);
  expired entries pruned on read/write and principal entries purged on revocation.
- Rate-limit table: hard-capped at ``HITS_MAX_KEYS`` (4096) with 60 s sliding window
  pruning; fails closed (``RATE_LIMITED``) on saturation.
- Execution subprocess pool & queue: governed by ``FactorExecutionProfile`` in
  ``factor_executor.py``.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from datetime import datetime, timezone
import hashlib
import json
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Tuple

from pydantic import BaseModel, Field, ValidationError

from services.registry import factor_rule as fr

from .adapters import BaseWidgetDataAdapter
from .factor_executor import (
    BoundedFactorExecutor,
    CancellationToken,
    FactorExecutionProfile,
)
from .factor_providers import EntitlementCheck, GovernedFactorDatasetProvider, compute_entitlement_scope_hash
from .models import (
    WidgetDataQueryRequest,
    WidgetDataQueryResponse,
    WidgetDataStatus,
    WidgetLineageRef,
    WidgetUnavailableReason,
)

ALLOWED_FREQUENCIES = ("1d", "1m", "5m", "15m", "30m", "60m")
MAX_POINTS = 5000
MAX_ROLLING_COST = 3_000_000
RATE_LIMIT_PER_MINUTE = 30
CACHE_TTL_SECONDS = 15.0
CACHE_MAX_ENTRIES = 256
CACHE_MAX_BYTES = 16 * 1024 * 1024
CACHE_MAX_ENTRY_BYTES = 2 * 1024 * 1024
HITS_MAX_KEYS = 4096

# Closed cache key tuple (audit §6.2 F2 / SD_FREEZE_DATA_FACTOR.md §2.4):
# (dataset_digest, evaluator_semantics_version, pit_policy_id, entitlement_scope_hash, canonical_query)
CacheKey = Tuple[str, str, str, str, str]

_KNOWN_ERROR_CODES = frozenset({
    "RULE_NOT_FOUND",
    "RULE_DIGEST_MISMATCH",
    "DATASET_NOT_ENTITLED",
    "DATASET_UNAVAILABLE",
    "DATA_MISSING",
    "WINDOW_TOO_LARGE",
    "INVALID_RULE",
    "INVALID_REQUEST",
    "INSUFFICIENT_HISTORY",
    "PIT_VIOLATION",
    "RATE_LIMITED",
    "SOURCE_UNAVAILABLE",
    "LIVE_PROFILE_NO_FIXTURES",
    "EVALUATOR_VERSION_UNSUPPORTED",
    "PIT_METADATA_REQUIRED",
    "INVALID_TIME_AXIS",
    "COMPUTE_BUDGET_EXCEEDED",
    "COMPUTE_BUSY",
    "COMPUTE_DEADLINE_EXCEEDED",
})


def _parse_aware_utc(iso_str: Any) -> Optional[datetime]:
    """Parse an explicit timezone-aware ISO-8601 instant into UTC (rejects naive dates)."""
    if not isinstance(iso_str, str) or not iso_str.strip():
        return None
    text = iso_str.strip()
    if len(text) == 10:
        return None
    try:
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text[-1:] in "Zz" else text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(timezone.utc)


def _to_utc_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_ts_z(ts: str) -> str:
    parsed = _parse_aware_utc(ts)
    if parsed is not None:
        return _to_utc_z(parsed)
    return ts


def _compute_dataset_digest(dataset_ref: str, ds: Mapping[str, Any]) -> str:
    explicit = ds.get("dataset_digest")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    payload = {
        "dataset_ref": dataset_ref,
        "dataset_version": ds.get("dataset_version"),
        "calendar_id": ds.get("calendar_id"),
        "calendar_version": ds.get("calendar_version"),
        "pit_policy_version": ds.get("pit_policy_version") or ds.get("pit_policy_id"),
        "timestamps": ds.get("timestamps"),
        "inputs": ds.get("inputs"),
        "input_timestamps": ds.get("input_timestamps"),
        "available_at": ds.get("available_at"),
        "input_lags": ds.get("input_lags"),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _canonical_query_json(
    *,
    rule_ref: str,
    rule_digest: str,
    rule_version: str,
    rule_inputs: Any,
    evaluator_semantics_version: str,
    dataset_ref: str,
    instrument: str,
    frequency: str,
    start_z: str,
    end_z: str,
    cutoff_z: str,
) -> str:
    return json.dumps(
        {
            "rule_ref": rule_ref,
            "rule_digest": rule_digest,
            "rule_version": rule_version,
            "rule_inputs": rule_inputs,
            "evaluator_semantics_version": evaluator_semantics_version,
            "dataset_ref": dataset_ref,
            "instrument": instrument,
            "frequency": frequency,
            "window": {"start": start_z, "end": end_z},
            "cutoff": cutoff_z,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


class FactorSeriesParams(BaseModel):
    model_config = {"extra": "forbid"}

    rule_ref: str = Field(min_length=1)
    rule_digest: str = Field(min_length=1)
    dataset_ref: str = Field(min_length=1)
    instrument: str = Field(min_length=1)
    frequency: str
    window: Dict[str, str]
    evaluator_semantics_version: str = Field(default=fr.EVALUATOR_SEMANTICS_V2, min_length=1)


class FactorRuleProvider(Protocol):
    def get_rule(self, *, tenant_id: str, user_id: str, rule_ref: str) -> Optional[Dict[str, Any]]:
        """Return ``{rule_version, expression, parameters}`` or None."""


class FactorDatasetProvider(Protocol):
    def get_inputs(
        self,
        *,
        tenant_id: str,
        user_id: str,
        dataset_ref: str,
        instrument: str,
        frequency: str,
        start: str,
        end: str,
        cutoff: str,
        warmup_bars: int,
        limit: int,
        rule_inputs: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return governed dataset payload with ``dataset_version``, ``unit``, ``adjustment``,
        ``calendar_id``, ``calendar_version``, ``pit_policy_version``, ``timestamps``,
        ``available_at``, ``input_lags``, and ``inputs``; None if unavailable; raise
        ``PermissionError`` if not entitled."""


class _CacheEntry:
    __slots__ = ("stored_at", "size_bytes", "principal_tag", "response")

    def __init__(
        self,
        *,
        stored_at: float,
        size_bytes: int,
        principal_tag: Tuple[str, str, str],
        response: WidgetDataQueryResponse,
    ) -> None:
        self.stored_at = stored_at
        self.size_bytes = size_bytes
        self.principal_tag = principal_tag
        self.response = response


class FactorSeriesWidgetAdapter(BaseWidgetDataAdapter):
    supports_cancel = True

    def __init__(
        self,
        rule_provider: Optional[FactorRuleProvider] = None,
        dataset_provider: Optional[FactorDatasetProvider] = None,
        max_points: int = MAX_POINTS,
        max_rolling_cost: int = MAX_ROLLING_COST,
        rate_limit_per_minute: int = RATE_LIMIT_PER_MINUTE,
        cache_ttl_seconds: float = CACHE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        *,
        executor: Optional[BoundedFactorExecutor] = None,
        execution_profile: Optional[FactorExecutionProfile] = None,
        entitlement_check: Optional[EntitlementCheck] = None,
        allowed_semantics_versions: frozenset[str] = frozenset({fr.EVALUATOR_SEMANTICS_V2}),
        require_pit_metadata: bool = True,
        cache_max_entries: int = CACHE_MAX_ENTRIES,
        cache_max_bytes: int = CACHE_MAX_BYTES,
    ) -> None:
        self._rules = rule_provider
        self._datasets = dataset_provider
        self._max_points = max_points
        self._max_cost = max_rolling_cost
        self._rate_limit = rate_limit_per_minute
        self._ttl = cache_ttl_seconds
        self._clock = clock
        self._entitlement_check = entitlement_check
        self._allowed_semantics_versions = frozenset(allowed_semantics_versions)
        self._require_pit_metadata = require_pit_metadata
        self._cache_max_entries = cache_max_entries
        self._cache_max_bytes = cache_max_bytes

        if executor is not None:
            self._executor = executor
            self._owns_executor = False
        else:
            if execution_profile is not None:
                profile = execution_profile
            else:
                profile = FactorExecutionProfile(
                    max_weighted_cost=max_rolling_cost,
                    max_total_bars=max(max_points + fr.MAX_FACTOR_WINDOW_BARS, 1),
                )
            self._executor = BoundedFactorExecutor(profile=profile)
            self._owns_executor = True

        self._lock = threading.Lock()
        self._hits: Dict[Tuple[str, str], deque] = {}
        self._cache: "OrderedDict[CacheKey, _CacheEntry]" = OrderedDict()
        self._cache_bytes = 0
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_purges = 0

    @property
    def executor(self) -> BoundedFactorExecutor:
        return self._executor

    def close(self) -> None:
        if self._owns_executor:
            self._executor.shutdown()

    def cache_stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "entries": len(self._cache),
                "bytes": self._cache_bytes,
                "max_entries": self._cache_max_entries,
                "max_bytes": self._cache_max_bytes,
                "ttl_seconds": self._ttl,
                "hits": self._cache_hits,
                "misses": self._cache_misses,
                "purges": self._cache_purges,
                "keys": list(self._cache.keys()),
            }

    def _rate_limited(self, key: Tuple[str, str]) -> bool:
        now = self._clock()
        with self._lock:
            if len(self._hits) >= HITS_MAX_KEYS and key not in self._hits:
                for k in [k for k, d in self._hits.items() if not d or now - d[-1] >= 60.0]:
                    del self._hits[k]
                if len(self._hits) >= HITS_MAX_KEYS:
                    return True  # fail closed when the guard table is saturated
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] >= 60.0:
                q.popleft()
            if len(q) >= self._rate_limit:
                return True
            q.append(now)
            return False

    def _purge_principal_cache(self, tenant_id: str, user_id: str, dataset_ref: str) -> int:
        """Immediately purge cached entries for a principal+dataset on entitlement loss."""
        tag = (tenant_id, user_id, dataset_ref)
        removed = 0
        with self._lock:
            for k in [k for k, entry in self._cache.items() if entry.principal_tag == tag]:
                entry = self._cache.pop(k)
                self._cache_bytes = max(0, self._cache_bytes - entry.size_bytes)
                removed += 1
            if removed:
                self._cache_purges += removed
        return removed

    def _cache_get(self, key: CacheKey) -> Optional[WidgetDataQueryResponse]:
        if self._ttl <= 0:
            return None
        now = self._clock()
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                self._cache_misses += 1
                return None
            if now - entry.stored_at >= self._ttl:
                self._cache.pop(key, None)
                self._cache_bytes = max(0, self._cache_bytes - entry.size_bytes)
                self._cache_misses += 1
                return None
            self._cache.move_to_end(key)
            self._cache_hits += 1
            return entry.response

    def _cache_put(
        self,
        key: CacheKey,
        response: WidgetDataQueryResponse,
        *,
        tenant_id: str,
        user_id: str,
        dataset_ref: str,
        cancel_token: Optional[CancellationToken] = None,
    ) -> None:
        if self._ttl <= 0 or response.status != WidgetDataStatus.OK.value:
            return
        size_bytes = len(response.model_dump_json().encode("utf-8"))
        if size_bytes > CACHE_MAX_ENTRY_BYTES or size_bytes > self._cache_max_bytes:
            return
        now = self._clock()
        tag = (tenant_id, user_id, dataset_ref)
        with self._lock:
            # Sizing and the lock wait can outlast the request; publish only if still live.
            if cancel_token is not None and cancel_token.cancelled:
                return
            # Prune expired entries first
            for k in [k for k, e in self._cache.items() if now - e.stored_at >= self._ttl]:
                old = self._cache.pop(k)
                self._cache_bytes = max(0, self._cache_bytes - old.size_bytes)

            prev = self._cache.pop(key, None)
            if prev is not None:
                self._cache_bytes = max(0, self._cache_bytes - prev.size_bytes)

            while (
                len(self._cache) >= self._cache_max_entries
                or (self._cache and self._cache_bytes + size_bytes > self._cache_max_bytes)
            ):
                _, evicted = self._cache.popitem(last=False)
                self._cache_bytes = max(0, self._cache_bytes - evicted.size_bytes)

            self._cache[key] = _CacheEntry(
                stored_at=now,
                size_bytes=size_bytes,
                principal_tag=tag,
                response=response,
            )
            self._cache_bytes += size_bytes

    @property
    def widget_type(self) -> str:
        return "factor_series"

    @property
    def source_name(self) -> str:
        return "agora.factor.series"

    def _unavailable(
        self,
        now: str,
        cutoff: str,
        reason: Any,
    ) -> WidgetDataQueryResponse:
        code = reason.value if isinstance(reason, WidgetUnavailableReason) else str(reason)
        if code not in _KNOWN_ERROR_CODES:
            code = WidgetUnavailableReason.SOURCE_UNAVAILABLE.value
        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.UNAVAILABLE.value,
            source=self.source_name,
            as_of=now,
            cutoff=cutoff,
            lineage=[],
            data={},
            unavailable_reason=code,
        )

    def _recheck_entitlement(
        self,
        *,
        tenant_id: str,
        user_id: str,
        dataset_ref: str,
        deadline_seconds: float,
        cancel_token: Optional[CancellationToken],
    ) -> Tuple[str, Optional[str], bool]:
        """Re-validate principal entitlement BEFORE any cache lookup.

        Returns ``(status, entitlement_scope_hash, has_standalone_check)`` where ``status`` is
        one of ``"ok"``, ``"denied"``, ``"deadline"``, ``"busy"``, ``"cancelled"``.
        """
        if self._entitlement_check is not None:
            def _call() -> Any:
                return self._entitlement_check(
                    tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref
                )

            st, val = self._executor.run_provider_call(
                _call, deadline_seconds=deadline_seconds, cancel_token=cancel_token
            )
            if st in ("deadline", "busy", "cancelled"):
                return st, None, True
            if st != "ok":
                return "denied", None, True
            if isinstance(val, Mapping):
                if not bool(val.get("entitled")):
                    return "denied", None, True
                scope_detail = val.get("entitlement_scope_hash") or {
                    k: v for k, v in val.items() if k != "entitled"
                }
            else:
                if not bool(val):
                    return "denied", None, True
                scope_detail = "entitled:v1"
            return (
                "ok",
                compute_entitlement_scope_hash(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    dataset_ref=dataset_ref,
                    scope_detail=scope_detail,
                ),
                True,
            )

        checker = getattr(self._datasets, "check_entitlement", None)
        if callable(checker):
            def _call_provider() -> Any:
                return checker(tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref)

            st, val = self._executor.run_provider_call(
                _call_provider, deadline_seconds=deadline_seconds, cancel_token=cancel_token
            )
            if st in ("deadline", "busy", "cancelled"):
                return st, None, True
            if st != "ok":
                return "denied", None, True
            if isinstance(val, bool):
                if not val:
                    return "denied", None, True
                return (
                    "ok",
                    compute_entitlement_scope_hash(
                        tenant_id=tenant_id, user_id=user_id, dataset_ref=dataset_ref
                    ),
                    True,
                )
            if isinstance(val, str) and val.strip():
                return "ok", val.strip(), True
            return "denied", None, True

        # Legacy provider with no standalone check_entitlement: fail closed on pre-fetch cache
        # lookup so get_inputs() MUST run and enforce entitlement before any result is served.
        return (
            "ok",
            compute_entitlement_scope_hash(
                tenant_id=tenant_id,
                user_id=user_id,
                dataset_ref=dataset_ref,
                scope_detail="provider-inline",
            ),
            False,
        )

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
        *,
        cancel_token: Optional[CancellationToken] = None,
    ) -> WidgetDataQueryResponse:
        R = WidgetUnavailableReason
        req_start = self._clock()
        total_deadline = self._executor.profile.total_deadline_seconds
        provider_deadline = self._executor.profile.provider_deadline_seconds

        now = utc_now or _to_utc_z(datetime.now(timezone.utc))
        cutoff = request.cutoff or now
        if cancel_token is not None and cancel_token.cancelled:
            return self._unavailable(now, cutoff, "COMPUTE_BUSY")
        if self._rules is None or self._datasets is None:
            return self._unavailable(
                now,
                cutoff,
                R.LIVE_PROFILE_NO_FIXTURES if is_live_profile else R.SOURCE_UNAVAILABLE,
            )

        try:
            p = FactorSeriesParams(**request.params)
        except ValidationError:
            return self._unavailable(now, cutoff, R.INVALID_REQUEST)

        # Explicit evaluator_semantics_version validation (SD §4.1-4.2, §4.4)
        try:
            semantics_version = fr.validate_evaluator_semantics_version(
                p.evaluator_semantics_version
            )
        except fr.FactorRuleValidationError:
            return self._unavailable(now, cutoff, "EVALUATOR_VERSION_UNSUPPORTED")
        if semantics_version not in self._allowed_semantics_versions:
            return self._unavailable(now, cutoff, "EVALUATOR_VERSION_UNSUPPORTED")

        start = _parse_aware_utc(p.window.get("start", ""))
        end = _parse_aware_utc(p.window.get("end", ""))
        cut = _parse_aware_utc(cutoff)
        if (
            p.frequency not in ALLOWED_FREQUENCIES
            or start is None
            or end is None
            or cut is None
            or set(p.window) != {"start", "end"}
            or start >= end
            or end > cut
        ):
            return self._unavailable(now, cutoff, R.INVALID_REQUEST)

        start_z = _to_utc_z(start)
        end_z = _to_utc_z(end)
        cut_z = _to_utc_z(cut)

        def _remaining_total() -> float:
            return total_deadline - (self._clock() - req_start)

        def _remaining_provider() -> float:
            return min(provider_deadline, _remaining_total())

        # ------------------------------------------------------------------
        # P0 F2 FIX: ALWAYS re-validate current principal entitlement BEFORE
        # checking or serving ANY cached entry.
        # ------------------------------------------------------------------
        ent_status, entitlement_scope_hash, has_standalone_ent = self._recheck_entitlement(
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            dataset_ref=p.dataset_ref,
            deadline_seconds=_remaining_provider(),
            cancel_token=cancel_token,
        )
        if ent_status == "denied":
            self._purge_principal_cache(request.tenant_id, request.user_id, p.dataset_ref)
            return self._unavailable(now, cutoff, R.DATASET_NOT_ENTITLED)
        if ent_status == "deadline":
            return self._unavailable(now, cutoff, "COMPUTE_DEADLINE_EXCEEDED")
        if ent_status in ("busy", "cancelled"):
            return self._unavailable(now, cutoff, "COMPUTE_BUSY")
        assert entitlement_scope_hash is not None
        # Bind both reads to the grant used for the cache key, including
        # across Registry I/O. An independent checker has its own hash format.
        scope_guard = {}
        if self._entitlement_check is None and isinstance(self._datasets, GovernedFactorDatasetProvider):
            scope_guard["expected_scope_hash"] = entitlement_scope_hash

        # Resolve rule + verify digest before cache lookup (revoked/changed rules never hit cache)
        rule_st, rule = self._executor.run_provider_call(
            lambda: self._rules.get_rule(
                tenant_id=request.tenant_id, user_id=request.user_id, rule_ref=p.rule_ref
            ),
            deadline_seconds=_remaining_provider(),
            cancel_token=cancel_token,
        )
        if rule_st == "deadline":
            return self._unavailable(now, cutoff, "COMPUTE_DEADLINE_EXCEEDED")
        if rule_st in ("busy", "cancelled"):
            return self._unavailable(now, cutoff, "COMPUTE_BUSY")
        if rule_st != "ok" or not rule:
            return self._unavailable(now, cutoff, R.RULE_NOT_FOUND)

        rule_version = rule.get("rule_version")
        if not isinstance(rule_version, str) or not rule_version.strip():
            return self._unavailable(now, cutoff, R.RULE_NOT_FOUND)
        expression = rule["expression"]
        params = rule.get("parameters", {})
        digest = fr.factor_rule_digest(expression, params)
        if digest != p.rule_digest:
            return self._unavailable(now, cutoff, R.RULE_DIGEST_MISMATCH)

        try:
            bars = fr.trailing_bars_required(expression, params)
            if bars is None:
                raise fr.FactorRuleValidationError("unbounded history")
            warmup_bars = max(bars - 1, 0)
            if warmup_bars > fr.MAX_FACTOR_WINDOW_BARS:
                return self._unavailable(now, cutoff, R.WINDOW_TOO_LARGE)
        except fr.FactorRuleValidationError:
            return self._unavailable(now, cutoff, R.INVALID_RULE)

        if "inputs" in rule and len(rule["inputs"]) > self._executor.profile.max_features:
            return self._unavailable(now, cutoff, "COMPUTE_BUDGET_EXCEEDED")
        canonical_query = _canonical_query_json(
            rule_ref=p.rule_ref,
            rule_digest=digest,
            rule_version=rule_version,
            rule_inputs=rule.get("inputs"),
            evaluator_semantics_version=semantics_version,
            dataset_ref=p.dataset_ref,
            instrument=p.instrument,
            frequency=p.frequency,
            start_z=start_z,
            end_z=end_z,
            cutoff_z=cut_z,
        )

        # Omitted cutoff means a new effective server time and NEVER reuses an older cache entry.
        explicit_cutoff = request.cutoff is not None
        if explicit_cutoff and self._ttl > 0 and has_standalone_ent:
            meta_fn = getattr(self._datasets, "get_dataset_metadata", None)
            if callable(meta_fn):
                meta_st, meta = self._executor.run_provider_call(
                    lambda: meta_fn(
                        tenant_id=request.tenant_id,
                        user_id=request.user_id,
                        dataset_ref=p.dataset_ref,
                        instrument=p.instrument,
                        frequency=p.frequency,
                        cutoff=cut_z,
                        **scope_guard,
                    ),
                    deadline_seconds=_remaining_provider(),
                    cancel_token=cancel_token,
                )
                if meta_st == "permission_error":
                    self._purge_principal_cache(request.tenant_id, request.user_id, p.dataset_ref)
                    return self._unavailable(now, cutoff, R.DATASET_NOT_ENTITLED)
                if meta_st == "deadline":
                    return self._unavailable(now, cutoff, "COMPUTE_DEADLINE_EXCEEDED")
                if meta_st in ("busy", "cancelled"):
                    return self._unavailable(now, cutoff, "COMPUTE_BUSY")
                if meta_st == "ok" and isinstance(meta, Mapping):
                    m_digest = meta.get("dataset_digest")
                    m_pit = meta.get("pit_policy_id") or meta.get("pit_policy_version")
                    if (
                        isinstance(m_digest, str)
                        and m_digest.strip()
                        and isinstance(m_pit, str)
                        and m_pit.strip()
                    ):
                        fast_key: CacheKey = (
                            m_digest.strip(),
                            semantics_version,
                            m_pit.strip(),
                            entitlement_scope_hash,
                            canonical_query,
                        )
                        hit = self._cache_get(fast_key)
                        if hit is not None:
                            return hit

        if self._rate_limited((request.tenant_id, request.user_id)):
            return self._unavailable(now, cutoff, R.RATE_LIMITED)

        # Fetch bounded dataset inputs under provider deadline.
        ds_st, ds = self._executor.run_provider_call(
            lambda: self._datasets.get_inputs(
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                dataset_ref=p.dataset_ref,
                instrument=p.instrument,
                frequency=p.frequency,
                start=start_z,
                end=end_z,
                cutoff=cut_z,
                warmup_bars=warmup_bars,
                limit=self._max_points + warmup_bars + 1,
                **scope_guard,
                **({"rule_inputs": rule["inputs"]} if "inputs" in rule else {}),
            ),
            deadline_seconds=_remaining_provider(),
            cancel_token=cancel_token,
        )
        if ds_st == "permission_error":
            self._purge_principal_cache(request.tenant_id, request.user_id, p.dataset_ref)
            return self._unavailable(now, cutoff, R.DATASET_NOT_ENTITLED)
        if ds_st == "deadline":
            return self._unavailable(now, cutoff, "COMPUTE_DEADLINE_EXCEEDED")
        if ds_st in ("busy", "cancelled"):
            return self._unavailable(now, cutoff, "COMPUTE_BUSY")
        if ds_st == "ok" and isinstance(ds, Mapping) and ds.get("unavailable_reason"):
            return self._unavailable(now, cutoff, ds["unavailable_reason"])
        if ds_st != "ok" or not isinstance(ds, Mapping) or not ds.get("timestamps"):
            return self._unavailable(now, cutoff, R.DATASET_UNAVAILABLE)

        dataset_version = ds.get("dataset_version")
        unit = ds.get("unit")
        adjustment = ds.get("adjustment")
        if (
            not isinstance(dataset_version, str)
            or not dataset_version.strip()
            or not isinstance(unit, str)
            or not unit.strip()
            or not isinstance(adjustment, str)
            or not adjustment.strip()
        ):
            return self._unavailable(now, cutoff, R.DATASET_UNAVAILABLE)

        stamps: List[str] = list(ds["timestamps"])
        parsed = [_parse_aware_utc(t) for t in stamps]
        if any(t is None for t in parsed) or any(
            a >= b for a, b in zip(parsed, parsed[1:])  # type: ignore[operator]
        ):
            return self._unavailable(now, cutoff, "INVALID_TIME_AXIS")
        if any(t > cut for t in parsed):  # type: ignore[operator]
            return self._unavailable(now, cutoff, R.DATASET_UNAVAILABLE)

        calendar_id = ds.get("calendar_id")
        calendar_version = ds.get("calendar_version")
        pit_policy_version = ds.get("pit_policy_version") or ds.get("pit_policy_id")
        pit_policy_id = ds.get("pit_policy_id") or pit_policy_version

        if self._require_pit_metadata:
            if not isinstance(calendar_id, str) or not calendar_id.strip():
                return self._unavailable(now, cutoff, "INVALID_TIME_AXIS")
            if not isinstance(calendar_version, str) or not calendar_version.strip():
                return self._unavailable(now, cutoff, "INVALID_TIME_AXIS")
            if not isinstance(pit_policy_version, str) or not pit_policy_version.strip():
                return self._unavailable(now, cutoff, "PIT_METADATA_REQUIRED")

        in_window = sum(1 for t in parsed if start <= t < end)  # type: ignore[operator]
        if in_window > self._max_points or len(stamps) > self._max_points + warmup_bars:
            return self._unavailable(now, cutoff, R.WINDOW_TOO_LARGE)
        if len(stamps) < bars:
            return self._unavailable(now, cutoff, R.INSUFFICIENT_HISTORY)

        dataset_digest = _compute_dataset_digest(p.dataset_ref, ds)
        resolved_pit_id = str(pit_policy_id or "unspecified").strip()
        ckey: CacheKey = (
            dataset_digest,
            semantics_version,
            resolved_pit_id,
            entitlement_scope_hash,
            canonical_query,
        )

        # Post-fetch cache hit avoids redundant subprocess evaluation when provider
        # does not expose a separate lightweight metadata lookup.
        if explicit_cutoff and self._ttl > 0:
            hit = self._cache_get(ckey)
            if hit is not None:
                return hit

        exec_res = self._executor.execute(
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            expression=expression,
            inputs=ds.get("inputs") or {},
            parameters=params,
            timestamps=stamps,
            input_timestamps=ds.get("input_timestamps"),
            evaluator_semantics_version=semantics_version,
            available_at=ds.get("available_at"),
            input_lags=ds.get("input_lags"),
            cutoff=cut_z,
            pit_policy_version=pit_policy_version,
            calendar_id=calendar_id,
            calendar_version=calendar_version,
            require_pit_metadata=self._require_pit_metadata,
            cancel_token=cancel_token,
            remaining_total_deadline_seconds=_remaining_total(),
        )
        if not exec_res.ok or exec_res.evaluation is None:
            if exec_res.cancelled:
                return self._unavailable(now, cutoff, "COMPUTE_BUSY")
            return self._unavailable(now, cutoff, exec_res.error_code or R.INVALID_RULE)

        if cancel_token is not None and cancel_token.cancelled:
            return self._unavailable(now, cutoff, "COMPUTE_BUSY")

        eval_res = exec_res.evaluation
        # Warm-up bars before the window are history only; drop them from the output.
        shown_points = [
            pt for pt, dt in zip(eval_res.points, parsed) if start <= dt < end  # type: ignore[operator]
        ]
        if not shown_points:
            return self._unavailable(now, cutoff, R.INSUFFICIENT_HISTORY)

        # Exact warmup_count strictly counting leading insufficient_history points
        # (retiring the legacy leading-null heuristic).
        warmup_count = fr.compute_warmup_count(shown_points)

        execution_digest = fr.factor_execution_digest(
            expression,
            params,
            evaluator_semantics_version=semantics_version,
            dataset_version=dataset_version,
            calendar_id=calendar_id,
            calendar_version=calendar_version,
            pit_policy_version=pit_policy_version,
        )
        lineage_hash = hashlib.sha256(
            json.dumps(
                {
                    "source": self.source_name,
                    "execution_digest": execution_digest,
                    "dataset_digest": dataset_digest,
                    "pit_policy_id": resolved_pit_id,
                    "entitlement_scope_hash": entitlement_scope_hash,
                    "canonical_query": canonical_query,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:16]

        as_of = ds.get("as_of") or now
        resp = WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=self.source_name,
            as_of=as_of,
            cutoff=cutoff,
            lineage=[
                WidgetLineageRef(
                    source_name=self.source_name,
                    record_count=len(shown_points),
                    point_in_time=cutoff,
                    query_hash=lineage_hash,
                )
            ],
            data={
                "rule_ref": p.rule_ref,
                "rule_version": rule_version,
                "rule_digest": digest,
                "evaluator_semantics_version": eval_res.evaluator_semantics_version,
                "dataset_ref": p.dataset_ref,
                "dataset_version": dataset_version,
                "calendar_id": eval_res.calendar_id or calendar_id or "unspecified",
                "calendar_version": eval_res.calendar_version or calendar_version or "unspecified",
                "pit_policy_version": eval_res.pit_policy_version or pit_policy_version or "unspecified",
                "instrument": p.instrument,
                "frequency": p.frequency,
                "unit": unit,
                "adjustment": adjustment,
                "window": {"start": start_z, "end": end_z},
                "points": [
                    {
                        "timestamp": _normalize_ts_z(pt.timestamp),
                        "value": pt.value,
                        "validity_reason": pt.validity_reason,
                    }
                    for pt in shown_points
                ],
                "warmup_count": warmup_count,
                "missing_value_policy": "null",
                "truncated": False,
            },
        )

        if explicit_cutoff:
            self._cache_put(
                ckey,
                resp,
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                dataset_ref=p.dataset_ref,
                cancel_token=cancel_token,
            )
        return resp

    async def query_async(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
        *,
        cancel_token: Optional[CancellationToken] = None,
    ) -> WidgetDataQueryResponse:
        """Execute ``query()`` off the asyncio event loop and cancel the worker on cancellation."""
        token = cancel_token or CancellationToken()
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(
            None,
            lambda: self.query(
                request,
                is_live_profile=is_live_profile,
                utc_now=utc_now,
                cancel_token=token,
            ),
        )
        try:
            return await fut
        except asyncio.CancelledError:
            token.cancel()
            try:
                await asyncio.shield(fut)
            except Exception:
                pass
            raise
