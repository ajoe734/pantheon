"""Bounded read-only ``factor_series`` widget adapter (AGORA-VIZ WP-4).

Delegates all calculation to ``services.registry.factor_rule`` (no second DSL or
evaluator). Never creates Research Runs / StrategyArtifacts and never zero-fills nulls.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol

from pydantic import BaseModel, Field, ValidationError

from services.registry import factor_rule as fr

from .adapters import BaseWidgetDataAdapter, _compute_query_hash, _parse_iso
from .models import (
    WidgetDataQueryRequest,
    WidgetDataQueryResponse,
    WidgetDataStatus,
    WidgetLineageRef,
    WidgetUnavailableReason,
)

ALLOWED_FREQUENCIES = ("1d", "1m", "5m", "15m", "30m", "60m")
MAX_POINTS = 5000
# Bounded CPU cost: rolling operators cost ~ bars * window, capped per request.
MAX_ROLLING_COST = 2_000_000
RATE_LIMIT_PER_MINUTE = 30
CACHE_TTL_SECONDS = 15.0
CACHE_MAX_ENTRIES = 256
# Runtime Budget: caps on in-memory guard state. Rate-limit keys (tenant,user) are pruned
# once their window is empty and the table is hard-capped; the cache is LRU-capped at
# CACHE_MAX_ENTRIES with a CACHE_TTL_SECONDS TTL and is keyed per tenant+user+params+cutoff.
HITS_MAX_KEYS = 4096
# Governed point-in-time lag bound: a bar may become available at most this long after its
# own timestamp (and never before it).
MAX_PIT_LAG_SECONDS = 86400.0


class FactorSeriesParams(BaseModel):
    model_config = {"extra": "forbid"}

    rule_ref: str = Field(min_length=1)
    rule_digest: str = Field(min_length=1)
    dataset_ref: str = Field(min_length=1)
    instrument: str = Field(min_length=1)
    frequency: str
    window: Dict[str, str]


class FactorRuleProvider(Protocol):
    def get_rule(self, *, tenant_id: str, user_id: str, rule_ref: str) -> Optional[Dict[str, Any]]:
        """Return ``{rule_version, expression, parameters}`` or None."""


class FactorDatasetProvider(Protocol):
    def get_inputs(
        self, *, tenant_id: str, user_id: str, dataset_ref: str, instrument: str,
        frequency: str, start: str, end: str, cutoff: str, warmup_bars: int, limit: int,
    ) -> Optional[Dict[str, Any]]:
        """Return PIT-filtered ``{dataset_version, unit, adjustment, as_of, timestamps, inputs}``
        (warm-up bars first), None if unavailable; raise PermissionError if not entitled."""


class FactorSeriesWidgetAdapter(BaseWidgetDataAdapter):
    def __init__(
        self,
        rule_provider: Optional[FactorRuleProvider] = None,
        dataset_provider: Optional[FactorDatasetProvider] = None,
        max_points: int = MAX_POINTS,
        max_rolling_cost: int = MAX_ROLLING_COST,
        rate_limit_per_minute: int = RATE_LIMIT_PER_MINUTE,
        cache_ttl_seconds: float = CACHE_TTL_SECONDS,
        clock: Any = time.monotonic,
        max_pit_lag_seconds: float = MAX_PIT_LAG_SECONDS,
    ) -> None:
        self._max_lag = max_pit_lag_seconds
        self._rules = rule_provider
        self._datasets = dataset_provider
        self._max_points = max_points
        self._max_cost = max_rolling_cost
        self._rate_limit = rate_limit_per_minute
        self._ttl = cache_ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: Dict[tuple, deque] = {}
        self._cache: "OrderedDict[tuple, tuple[float, WidgetDataQueryResponse]]" = OrderedDict()

    def _rate_limited(self, key: tuple) -> bool:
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

    @property
    def widget_type(self) -> str:
        return "factor_series"

    @property
    def source_name(self) -> str:
        return "agora.factor.series"

    def _unavailable(self, now: str, cutoff: str, reason: WidgetUnavailableReason) -> WidgetDataQueryResponse:
        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.UNAVAILABLE.value,
            source=self.source_name,
            as_of=now,
            cutoff=cutoff,
            lineage=[],
            data={},
            unavailable_reason=reason.value,
        )

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        R = WidgetUnavailableReason
        now = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff = request.cutoff or now
        if self._rules is None or self._datasets is None:
            return self._unavailable(
                now, cutoff,
                R.LIVE_PROFILE_NO_FIXTURES if is_live_profile else R.SOURCE_UNAVAILABLE,
            )
        try:
            p = FactorSeriesParams(**request.params)
        except ValidationError:
            return self._unavailable(now, cutoff, R.INVALID_REQUEST)
        start = _parse_iso(p.window.get("start", ""))
        end = _parse_iso(p.window.get("end", ""))
        cut = _parse_iso(cutoff)
        if (
            p.frequency not in ALLOWED_FREQUENCIES or start is None or end is None
            or cut is None or set(p.window) != {"start", "end"} or start >= end or end > cut
        ):
            return self._unavailable(now, cutoff, R.INVALID_REQUEST)

        # Cache is keyed by tenant+user+full params+cutoff, so it never crosses scopes.
        ckey = (
            request.tenant_id, request.user_id, cutoff,
            tuple(sorted((k, repr(v)) for k, v in request.params.items())),
        )
        with self._lock:
            hit = self._cache.get(ckey)
            if hit and self._clock() - hit[0] < self._ttl:
                return hit[1]
        if self._rate_limited((request.tenant_id, request.user_id)):
            return self._unavailable(now, cutoff, R.RATE_LIMITED)

        resp = self._compute(request, p, start, end, cut, now, cutoff)
        if resp.status == WidgetDataStatus.OK.value and self._ttl > 0:
            with self._lock:
                self._cache[ckey] = (self._clock(), resp)
                while len(self._cache) > CACHE_MAX_ENTRIES:
                    self._cache.popitem(last=False)
        return resp

    def _compute(self, request, p, start, end, cut, now, cutoff) -> WidgetDataQueryResponse:
        R = WidgetUnavailableReason
        try:
            rule = self._rules.get_rule(
                tenant_id=request.tenant_id, user_id=request.user_id, rule_ref=p.rule_ref
            )
        except Exception:  # fail closed on any backend error
            return self._unavailable(now, cutoff, R.RULE_NOT_FOUND)
        if not rule:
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

        try:
            ds = self._datasets.get_inputs(
                tenant_id=request.tenant_id, user_id=request.user_id,
                dataset_ref=p.dataset_ref, instrument=p.instrument, frequency=p.frequency,
                start=start.isoformat(), end=end.isoformat(), cutoff=cut.isoformat(),
                warmup_bars=warmup_bars, limit=self._max_points + warmup_bars + 1,
            )
        except PermissionError:
            return self._unavailable(now, cutoff, R.DATASET_NOT_ENTITLED)
        except Exception:  # fail closed on any backend error
            return self._unavailable(now, cutoff, R.DATASET_UNAVAILABLE)
        if not ds or not ds.get("timestamps"):
            return self._unavailable(now, cutoff, R.DATASET_UNAVAILABLE)

        stamps: List[str] = list(ds["timestamps"])
        parsed = [_parse_iso(t) for t in stamps]
        if any(t is None or t > cut for t in parsed) or any(
            a >= b for a, b in zip(parsed, parsed[1:])
        ):
            return self._unavailable(now, cutoff, R.DATASET_UNAVAILABLE)
        # Explicit per-bar PIT assertion: every bar declares when it became available;
        # that must be >= its own timestamp, within the governed lag bound, and <= cutoff.
        avail = ds.get("available_at")
        if not isinstance(avail, list) or len(avail) != len(stamps):
            return self._unavailable(now, cutoff, R.PIT_VIOLATION)
        avail_p = [_parse_iso(a) if isinstance(a, str) else None for a in avail]
        if any(
            a is None or a > cut or a < t or (a - t).total_seconds() > self._max_lag
            for a, t in zip(avail_p, parsed)
        ):
            return self._unavailable(now, cutoff, R.PIT_VIOLATION)
        # A bar not yet available when a later bar is stamped would leak into earlier output.
        for i, a in enumerate(avail_p):
            if i + 1 < len(parsed) and a > parsed[i + 1]:
                return self._unavailable(now, cutoff, R.PIT_VIOLATION)
        try:
            cost = fr.rolling_cost(expression, params, len(stamps))
        except fr.FactorRuleValidationError:
            return self._unavailable(now, cutoff, R.INVALID_RULE)
        if cost > self._max_cost:
            return self._unavailable(now, cutoff, R.COST_CAP_EXCEEDED)
        if len(stamps) < bars:
            return self._unavailable(now, cutoff, R.INSUFFICIENT_HISTORY)
        in_window = sum(1 for t in parsed if start <= t < end)
        if in_window > self._max_points or len(stamps) > self._max_points + warmup_bars:
            return self._unavailable(now, cutoff, R.WINDOW_TOO_LARGE)

        try:
            points, _ = fr.evaluate_factor_series(expression, ds.get("inputs") or {}, params, stamps,
                ds.get("input_timestamps"),
            )
        except fr.FactorRuleValidationError:
            return self._unavailable(now, cutoff, R.INVALID_RULE)

        # Warm-up bars before the window are history only; drop them from the output.
        shown = [(t, v) for (t, v), pt in zip(points, parsed) if start <= pt < end]
        if not shown:
            return self._unavailable(now, cutoff, R.INSUFFICIENT_HISTORY)
        warmup_count = 0
        for _, v in shown:
            if v is not None:
                break
            warmup_count += 1
        as_of = ds.get("as_of") or now
        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=self.source_name,
            as_of=as_of,
            cutoff=cutoff,
            lineage=[
                WidgetLineageRef(
                    source_name=self.source_name,
                    record_count=len(shown),
                    point_in_time=cutoff,
                    query_hash=_compute_query_hash(
                        f"{self.source_name}:{digest}:{ds.get('dataset_version')}:{p.instrument}:"
                        f"{p.frequency}:{start.isoformat()}:{end.isoformat()}",
                        request.tenant_id, request.user_id, cutoff,
                    ),
                )
            ],
            data={
                "rule_ref": p.rule_ref,
                "rule_version": rule.get("rule_version"),
                "rule_digest": digest,
                "dataset_ref": p.dataset_ref,
                "dataset_version": ds.get("dataset_version"),
                "instrument": p.instrument,
                "frequency": p.frequency,
                "unit": ds.get("unit"),
                "adjustment": ds.get("adjustment"),
                "points": [{"timestamp": t, "value": v} for t, v in shown],
                "window": {"start": start.isoformat(), "end": end.isoformat()},
                "warmup_count": warmup_count,
                "missing_value_policy": "null",
                "truncated": False,
            },
        )
