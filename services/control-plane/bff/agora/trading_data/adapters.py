"""Authoritative widget data query adapters and allowlist registry."""
from __future__ import annotations

import abc
import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    WidgetDataQueryRequest,
    WidgetDataQueryResponse,
    WidgetDataStatus,
    WidgetLineageRef,
    WidgetUnavailableReason,
)


def _compute_query_hash(source_name: str, tenant_id: str, user_id: str, cutoff: str) -> str:
    raw = f"{source_name}:{tenant_id}:{user_id}:{cutoff}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _parse_iso(iso_str: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _read_scoped_plans(store: Any, user_id: str, tenant_id: str, strategy_id: Optional[str]) -> List[Dict[str, Any]]:
    """Tenant+user scoped research-plan read over the live research store.

    Uses a store-provided ``list_research_plans`` when available; otherwise reads the
    plan aggregate of the Memory (``_plans``) / Postgres (``_list('plan')``) stores.
    Raises AttributeError when the store exposes no plan read path (caller reports
    SOURCE_UNAVAILABLE rather than an empty ok payload).
    """
    reader = getattr(store, "list_research_plans", None)
    if callable(reader):
        return list(reader(user_id=user_id, tenant_id=tenant_id, strategy_id=strategy_id))
    if hasattr(store, "_plans") and hasattr(store, "_lock"):
        with store._lock:
            raw = [dict(p) for p in store._plans.values()]
    else:
        raw = list(store._list("plan"))
    out = []
    for p in raw:
        if p.get("user_id") != user_id or p.get("tenant_id") != tenant_id:
            continue
        if strategy_id:
            meta = p.get("metadata") or {}
            if strategy_id not in (p.get("strategy_id"), meta.get("strategy_id")):
                continue
        out.append(p)
    return out


class BaseWidgetDataAdapter(abc.ABC):
    """Abstract base class for all authoritative Agora widget query adapters."""

    @property
    @abc.abstractmethod
    def widget_type(self) -> str:
        pass

    @property
    @abc.abstractmethod
    def source_name(self) -> str:
        pass

    # Adapters that accept ``cancel_token`` in ``query`` (bounded executor owners) set this.
    supports_cancel = False

    @property
    def supported_sources(self) -> Tuple[str, ...]:
        """Exact Registry data_source_ids this adapter owns (v2 dispatch)."""
        return (self.source_name,)

    def _unavailable(
        self,
        request: WidgetDataQueryRequest,
        now_str: str,
        cutoff_str: str,
        reason: WidgetUnavailableReason,
        source: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.UNAVAILABLE.value,
            source=source or self.source_name,
            as_of=now_str,
            cutoff=cutoff_str,
            lineage=[],
            data={},
            unavailable_reason=reason.value,
        )

    @abc.abstractmethod
    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        pass


class StrategyPerformanceWidgetAdapter(BaseWidgetDataAdapter):
    """Adapter for strategy_performance widget type."""

    def __init__(self, data_provider: Optional[Any] = None) -> None:
        self._data_provider = data_provider

    @property
    def widget_type(self) -> str:
        return "strategy_performance"

    @property
    def source_name(self) -> str:
        return "agora.trading_data.strategy_performance"

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str

        if self._data_provider is None:
            if is_live_profile:
                return WidgetDataQueryResponse(
                    widget_type=self.widget_type,
                    status=WidgetDataStatus.UNAVAILABLE.value,
                    source=self.source_name,
                    as_of=now_str,
                    cutoff=cutoff_str,
                    lineage=[],
                    data={},
                    unavailable_reason=WidgetUnavailableReason.LIVE_PROFILE_NO_FIXTURES.value,
                )
            return WidgetDataQueryResponse(
                widget_type=self.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source=self.source_name,
                as_of=now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=WidgetUnavailableReason.SOURCE_UNAVAILABLE.value,
            )

        # Query backing data provider with tenant/user predicate
        records, data_as_of, is_stale = self._data_provider.get_strategy_performance(
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            strategy_id=request.params.get("strategy_id"),
        )

        if not records and is_live_profile:
            return WidgetDataQueryResponse(
                widget_type=self.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source=self.source_name,
                as_of=now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=WidgetUnavailableReason.DATA_MISSING.value,
            )

        if is_stale:
            return WidgetDataQueryResponse(
                widget_type=self.widget_type,
                status=WidgetDataStatus.DEGRADED.value,
                source=self.source_name,
                as_of=data_as_of or now_str,
                cutoff=cutoff_str,
                lineage=[
                    WidgetLineageRef(
                        source_name=self.source_name,
                        record_count=len(records),
                        point_in_time=cutoff_str,
                        query_hash=_compute_query_hash(
                            self.source_name, request.tenant_id, request.user_id, cutoff_str
                        ),
                    )
                ],
                data={"records": records},
                unavailable_reason=WidgetUnavailableReason.STALE_DATA.value,
            )

        # Apply point-in-time cutoff filtering
        cutoff_dt = _parse_iso(cutoff_str)
        filtered_records = []
        if cutoff_dt:
            for rec in records:
                ts_dt = _parse_iso(rec.get("timestamp", ""))
                if ts_dt is None or ts_dt <= cutoff_dt:
                    filtered_records.append(rec)
        else:
            filtered_records = records

        lineage_ref = WidgetLineageRef(
            source_name=self.source_name,
            record_count=len(filtered_records),
            point_in_time=cutoff_str,
            query_hash=_compute_query_hash(
                self.source_name, request.tenant_id, request.user_id, cutoff_str
            ),
        )

        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=self.source_name,
            as_of=data_as_of or now_str,
            cutoff=cutoff_str,
            lineage=[lineage_ref],
            data={"records": filtered_records, "summary": {"total_count": len(filtered_records)}},
            unavailable_reason=None,
        )


class AccountPositionsWidgetAdapter(BaseWidgetDataAdapter):
    """Adapter for account_positions widget type."""

    def __init__(self, data_provider: Optional[Any] = None) -> None:
        self._data_provider = data_provider

    @property
    def widget_type(self) -> str:
        return "account_positions"

    @property
    def source_name(self) -> str:
        return "agora.trading_data.account_positions"

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str

        if self._data_provider is None:
            return WidgetDataQueryResponse(
                widget_type=self.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source=self.source_name,
                as_of=now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=(
                    WidgetUnavailableReason.LIVE_PROFILE_NO_FIXTURES.value
                    if is_live_profile
                    else WidgetUnavailableReason.SOURCE_UNAVAILABLE.value
                ),
            )

        positions, data_as_of, is_stale = self._data_provider.get_account_positions(
            tenant_id=request.tenant_id,
            user_id=request.user_id,
        )

        if is_stale:
            return WidgetDataQueryResponse(
                widget_type=self.widget_type,
                status=WidgetDataStatus.DEGRADED.value,
                source=self.source_name,
                as_of=data_as_of or now_str,
                cutoff=cutoff_str,
                lineage=[
                    WidgetLineageRef(
                        source_name=self.source_name,
                        record_count=len(positions),
                        point_in_time=cutoff_str,
                        query_hash=_compute_query_hash(
                            self.source_name, request.tenant_id, request.user_id, cutoff_str
                        ),
                    )
                ],
                data={"positions": positions},
                unavailable_reason=WidgetUnavailableReason.STALE_DATA.value,
            )

        cutoff_dt = _parse_iso(cutoff_str)
        filtered = []
        if cutoff_dt:
            for p in positions:
                ts_dt = _parse_iso(p.get("as_of", ""))
                if ts_dt is None or ts_dt <= cutoff_dt:
                    filtered.append(p)
        else:
            filtered = positions

        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=self.source_name,
            as_of=data_as_of or now_str,
            cutoff=cutoff_str,
            lineage=[
                WidgetLineageRef(
                    source_name=self.source_name,
                    record_count=len(filtered),
                    point_in_time=cutoff_str,
                    query_hash=_compute_query_hash(
                        self.source_name, request.tenant_id, request.user_id, cutoff_str
                    ),
                )
            ],
            data={"positions": filtered, "position_count": len(filtered)},
            unavailable_reason=None,
        )


class RiskMetricsWidgetAdapter(BaseWidgetDataAdapter):
    """Adapter for risk_metrics widget type. Fails closed if risk data is missing or stale."""

    def __init__(self, data_provider: Optional[Any] = None) -> None:
        self._data_provider = data_provider

    @property
    def widget_type(self) -> str:
        return "risk_metrics"

    @property
    def source_name(self) -> str:
        return "agora.trading_data.risk_metrics"

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str

        if self._data_provider is None:
            return WidgetDataQueryResponse(
                widget_type=self.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source=self.source_name,
                as_of=now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=(
                    WidgetUnavailableReason.LIVE_PROFILE_NO_FIXTURES.value
                    if is_live_profile
                    else WidgetUnavailableReason.SOURCE_UNAVAILABLE.value
                ),
            )

        risk_data, data_as_of, is_stale = self._data_provider.get_risk_metrics(
            tenant_id=request.tenant_id,
            user_id=request.user_id,
        )

        if not risk_data:
            return WidgetDataQueryResponse(
                widget_type=self.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source=self.source_name,
                as_of=now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=WidgetUnavailableReason.DATA_MISSING.value,
            )

        if is_stale:
            # Risk metrics fail closed when stale!
            return WidgetDataQueryResponse(
                widget_type=self.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source=self.source_name,
                as_of=data_as_of or now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=WidgetUnavailableReason.STALE_DATA.value,
            )

        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=self.source_name,
            as_of=data_as_of or now_str,
            cutoff=cutoff_str,
            lineage=[
                WidgetLineageRef(
                    source_name=self.source_name,
                    record_count=1,
                    point_in_time=cutoff_str,
                    query_hash=_compute_query_hash(
                        self.source_name, request.tenant_id, request.user_id, cutoff_str
                    ),
                )
            ],
            data=risk_data,
            unavailable_reason=None,
        )


HISTORICAL_TOLERANCE_SECONDS = 60.0

_FILTER_SCALARS = (str, int, float, bool)


def _is_historical(cutoff_str: str, now_str: str) -> bool:
    """True when the requested cutoff is materially earlier than 'now' (as-of read)."""
    c, n = _parse_iso(cutoff_str), _parse_iso(now_str)
    if c is None or n is None:
        return False
    return (n - c).total_seconds() > HISTORICAL_TOLERANCE_SECONDS


def _query_options(request: WidgetDataQueryRequest) -> Dict[str, Any]:
    """Typed view of the closed ordinary-source query (strategy_id / limit / filter)."""
    p = request.params or {}
    return {
        "strategy_id": p.get("strategy_id"),
        "limit": p.get("limit"),
        "filter": p.get("filter") or {},
    }


def validate_ordinary_query(params: Dict[str, Any], *, allow_filter: bool) -> Optional[str]:
    """Return an error string if ``params`` is outside the closed ordinary-source query."""
    allowed = {"strategy_id", "limit"} | ({"filter"} if allow_filter else set())
    extra = set(params) - allowed
    if extra:
        return f"unsupported query keys: {sorted(extra)}"
    sid = params.get("strategy_id")
    if sid is not None and (not isinstance(sid, str) or not sid):
        return "strategy_id must be a nonempty string"
    lim = params.get("limit")
    if lim is not None and (isinstance(lim, bool) or not isinstance(lim, int) or not 1 <= lim <= 10_000):
        return "limit must be an integer in 1..10000"
    flt = params.get("filter")
    if flt is not None:
        if not isinstance(flt, dict) or not all(
            isinstance(k, str) and isinstance(v, _FILTER_SCALARS) for k, v in flt.items()
        ):
            return "filter must be an object of scalar equality predicates"
    return None


def _apply_filter_limit(rows: List[Any], opts: Dict[str, Any]) -> List[Any]:
    flt = opts.get("filter") or {}
    if flt:
        rows = [r for r in rows if isinstance(r, dict) and all(r.get(k) == v for k, v in flt.items())]
    limit = opts.get("limit")
    if isinstance(limit, int):
        rows = rows[:limit]
    return rows


def _lineage(source: str, request: WidgetDataQueryRequest, cutoff_str: str, count: int) -> List[WidgetLineageRef]:
    ident = f"{source}|{request.widget_type}|{sorted((request.params or {}).items(), key=lambda kv: kv[0])!r}"
    return [
        WidgetLineageRef(
            source_name=source,
            record_count=count,
            point_in_time=cutoff_str,
            query_hash=_compute_query_hash(ident, request.tenant_id, request.user_id, cutoff_str),
        )
    ]


class SignalDecisionQueueWidgetAdapter(BaseWidgetDataAdapter):
    """Adapter for signal_decision_queue widget type querying trading decision events."""

    def __init__(self, data_provider: Optional[Any] = None, trading_room_store: Optional[Any] = None) -> None:
        self._data_provider = data_provider
        self._trading_room_store = trading_room_store

    @property
    def widget_type(self) -> str:
        return "signal_decision_queue"

    @property
    def source_name(self) -> str:
        return "agora.trading.events"

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str
        opts = _query_options(request)

        source_failed = False
        events: List[Dict[str, Any]] = []
        data_as_of = None

        if self._data_provider is not None:
            events, data_as_of, _stale = self._data_provider.get_decision_events(
                tenant_id=request.tenant_id,
                user_id=request.user_id,
                strategy_id=opts["strategy_id"],
            )
            events = list(events or [])
        else:
            try:
                tr_store = self._trading_room_store
                if tr_store is None:
                    raise RuntimeError("trading_room_store not wired")
                raw_events = tr_store.list_decision_events(
                    scope={"tenant_id": request.tenant_id, "user_id": request.user_id},
                    strategy_id=opts["strategy_id"],
                    page_size=10_000,
                )
                events = raw_events.get("items", raw_events) if isinstance(raw_events, dict) else raw_events
                data_as_of = now_str
            except Exception:
                events = []
                source_failed = True

        if source_failed or (not events and is_live_profile):
            return self._unavailable(
                request, now_str, cutoff_str,
                WidgetUnavailableReason.SOURCE_UNAVAILABLE if source_failed else WidgetUnavailableReason.DATA_MISSING,
            )

        # Decision events are append-only and carry their own trigger time, so an as-of
        # read is the exact subset triggered <= cutoff. An event without a parseable time
        # cannot be proven to precede the cutoff and is excluded (never stamped as-of).
        cutoff_dt = _parse_iso(cutoff_str)
        filtered = []
        for ev in events:
            ts_dt = _parse_iso(ev.get("triggered_at") or ev.get("created_at") or "")
            if cutoff_dt is None or (ts_dt is not None and ts_dt <= cutoff_dt):
                filtered.append(ev)
        filtered.sort(key=lambda e: e.get("triggered_at") or e.get("created_at") or "", reverse=True)
        filtered = _apply_filter_limit(filtered, opts)
        as_of = data_as_of or now_str
        if _is_historical(cutoff_str, now_str):
            as_of = cutoff_str  # an as-of read is as of the cutoff, not the live read time

        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=self.source_name,
            as_of=as_of,
            cutoff=cutoff_str,
            lineage=_lineage(self.source_name, request, cutoff_str, len(filtered)),
            data={"events": filtered, "event_count": len(filtered)},
            unavailable_reason=None,
        )


def _pool_mutated_after(pool: Dict[str, Any], cutoff_dt: Any, want_scores: bool) -> bool:
    """True if any owner mutation marker on the pool or its candidates is after the cutoff
    (or present but unparseable, which cannot be proven earlier)."""
    meta = pool.get("metadata") if isinstance(pool.get("metadata"), dict) else {}
    stamps: List[Any] = [pool.get("updated_at"), meta.get("last_reviewed_at")]
    if want_scores:
        stamps.append(meta.get("last_score_run_at"))
    for c in pool.get("candidates") or []:
        if isinstance(c, dict):
            stamps.extend([c.get("_updated_at"), c.get("updated_at")])
    for s in stamps:
        if s in (None, ""):
            continue
        dt = _parse_iso(str(s))
        if dt is None or cutoff_dt is None or dt > cutoff_dt:
            return True
    return False


class _CandidateReadMixin:
    """Shared owner read for candidate pool state with true as-of selection.

    Historical cutoff: select the newest pool snapshot whose ``snapshot_at <= cutoff``
    (and not mutated after it). If the owner cannot prove such a state the read fails
    closed with an explicit reason; newer state is never stamped with an older cutoff.
    """

    _data_provider: Optional[Any]
    _research_store: Optional[Any]

    def _read_candidates(
        self, request: WidgetDataQueryRequest, now_str: str, cutoff_str: str, opts: Dict[str, Any],
        want_scores: bool,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[WidgetUnavailableReason]]:
        R = WidgetUnavailableReason
        historical = _is_historical(cutoff_str, now_str)
        cutoff_dt = _parse_iso(cutoff_str)
        candidates: List[Dict[str, Any]] = []
        scores: Dict[str, Dict[str, Any]] = {}
        data_as_of: Optional[str] = None

        if self._data_provider is not None:
            candidates, data_as_of, _ = self._data_provider.get_candidate_members(
                tenant_id=request.tenant_id, user_id=request.user_id, strategy_id=opts["strategy_id"],
            )
            candidates = list(candidates or [])
            if historical:
                as_of_dt = _parse_iso(data_as_of or "")
                if as_of_dt is None or cutoff_dt is None or as_of_dt > cutoff_dt:
                    return None, R.HISTORICAL_CUTOFF_UNSUPPORTED
            return {"candidates": candidates, "scores": scores, "as_of": data_as_of}, None

        res_store = self._research_store
        try:
            if res_store is None:
                raise RuntimeError("research_store not wired")
            pools = res_store.list_candidate_pools(
                user_id=request.user_id, tenant_id=request.tenant_id, strategy_id=opts["strategy_id"],
            )
        except Exception:
            return None, R.SOURCE_UNAVAILABLE
        pool = None
        if pools:
            if not historical:
                pool = pools[0]
            else:
                newer_known = False
                for cand in sorted(pools, key=lambda p: p.get("snapshot_at") or "", reverse=True):
                    snap = _parse_iso(cand.get("snapshot_at") or "")
                    if snap is None or cutoff_dt is None:
                        return None, R.HISTORICAL_CUTOFF_UNSUPPORTED
                    if snap > cutoff_dt:
                        newer_known = True
                        continue
                    if _pool_mutated_after(cand, cutoff_dt, want_scores):
                        # Pool/candidate state changed after the cutoff; prior state not retained.
                        return None, R.HISTORICAL_CUTOFF_UNSUPPORTED
                    pool = cand
                    break
                if pool is None:
                    return None, (R.FILTERED_CUTOFF if newer_known else R.DATA_MISSING)
        pool_id = None
        if pool is not None:
            candidates = list(pool.get("candidates", []))
            data_as_of = pool.get("snapshot_at")
            pool_id = pool.get("pool_id")
        if want_scores and pool_id and hasattr(res_store, "get_candidate_score"):
            for c in candidates:
                aid = c.get("artifact_id") or c.get("candidate_id")
                if not aid:
                    continue
                try:
                    sc = res_store.get_candidate_score(pool_id, aid)
                except Exception:
                    return None, R.SOURCE_UNAVAILABLE
                if sc is None:
                    continue
                if historical:
                    scored = _parse_iso(sc.get("scored_at") or "")
                    if scored is None or cutoff_dt is None or scored > cutoff_dt:
                        # Owner keeps only the latest score run; the as-of score is not retained.
                        return None, R.HISTORICAL_CUTOFF_UNSUPPORTED
                scores[aid] = sc
        return {"candidates": candidates, "scores": scores, "as_of": data_as_of}, None


def _member_row(c: Dict[str, Any], score: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    row = dict(c)
    cid = c.get("candidate_id") or c.get("artifact_id")
    if cid is not None:
        row["candidate_id"] = cid
    if "instrument" not in row:
        inst = c.get("symbol") or c.get("ticker")
        if inst is not None:
            row["instrument"] = inst
    if score is not None:
        row["rank"] = score.get("rank")
        row["effective_score"] = score.get("effective_score")
        row["band"] = score.get("band")
    return row


def _sort_ranked(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Owner rank ascending (ranked first), then effective_score desc; stable otherwise."""
    def key(r: Dict[str, Any]):
        rank = r.get("rank")
        score = r.get("effective_score")
        return (
            not isinstance(rank, (int, float)),
            rank if isinstance(rank, (int, float)) else 0,
            -(score if isinstance(score, (int, float)) else 0.0),
        )
    return sorted(rows, key=key)


class CandidateFunnelWidgetAdapter(_CandidateReadMixin, BaseWidgetDataAdapter):
    """Adapter for candidate_funnel widget type querying research candidate pools."""

    def __init__(self, data_provider: Optional[Any] = None, research_store: Optional[Any] = None) -> None:
        self._data_provider = data_provider
        self._research_store = research_store

    @property
    def widget_type(self) -> str:
        return "candidate_funnel"

    @property
    def source_name(self) -> str:
        return "agora.candidate.members"

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str
        opts = _query_options(request)
        state, reason = self._read_candidates(request, now_str, cutoff_str, opts, want_scores=False)
        if reason is not None:
            return self._unavailable(request, now_str, cutoff_str, reason)
        candidates = state["candidates"]
        if not candidates and is_live_profile:
            return self._unavailable(request, now_str, cutoff_str, WidgetUnavailableReason.DATA_MISSING)

        # Filter candidates, aggregate true counts, then apply limit to the funnel rows.
        rows = _apply_filter_limit(candidates, {**opts, "limit": None})
        counts: Dict[str, int] = {}
        for c in rows:
            st = str(c.get("lifecycle_state") or "discovered")
            counts[st] = counts.get(st, 0) + 1
        # Registry candidate_funnel required_fields: status, count (not stage/count).
        funnel = [{"status": k, "count": v} for k, v in counts.items()]
        if opts.get("limit") is not None:
            funnel = funnel[: opts["limit"]]
        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=self.source_name,
            as_of=state["as_of"] or now_str,
            cutoff=cutoff_str,
            lineage=_lineage(self.source_name, request, cutoff_str, len(rows)),
            data={"funnel": funnel, "funnel_stages": counts, "total_candidates": len(rows)},
            unavailable_reason=None,
        )


class CandidateRankingWidgetAdapter(_CandidateReadMixin, BaseWidgetDataAdapter):
    """candidate_ranking_table: members (default) and score_components owner operations."""

    MEMBERS = "agora.candidate.members"
    SCORE_COMPONENTS = "agora.candidate.score_components"

    def __init__(self, data_provider: Optional[Any] = None, research_store: Optional[Any] = None) -> None:
        self._data_provider = data_provider
        self._research_store = research_store

    @property
    def widget_type(self) -> str:
        return "candidate_ranking_table"

    @property
    def source_name(self) -> str:
        return self.MEMBERS

    @property
    def supported_sources(self) -> Tuple[str, ...]:
        return (self.MEMBERS, self.SCORE_COMPONENTS)

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str
        opts = _query_options(request)
        source = request.data_source_id or self.MEMBERS
        if source not in self.supported_sources:
            return self._unavailable(
                request, now_str, cutoff_str, WidgetUnavailableReason.SOURCE_NOT_SUPPORTED, source
            )
        state, reason = self._read_candidates(request, now_str, cutoff_str, opts, want_scores=True)
        if reason is not None:
            return self._unavailable(request, now_str, cutoff_str, reason, source)
        candidates = state["candidates"]
        if not candidates and is_live_profile:
            return self._unavailable(request, now_str, cutoff_str, WidgetUnavailableReason.DATA_MISSING, source)
        scores = state["scores"]

        if source == self.SCORE_COMPONENTS:
            # Distinct owner operation: per-candidate score decomposition. Candidates the
            # owner has not scored are omitted (no fabricated components).
            rows: List[Dict[str, Any]] = []
            for c in candidates:
                aid = c.get("artifact_id") or c.get("candidate_id")
                sc = scores.get(aid)
                if sc is None:
                    continue
                rows.append({
                    "candidate_id": aid,
                    "recipe_id": sc.get("recipe_id"),
                    "raw_score": sc.get("raw_score"),
                    "penalty_score": sc.get("penalty_score"),
                    "effective_score": sc.get("effective_score"),
                    "rank": sc.get("rank"),
                    "band": sc.get("band"),
                    "components": sc.get("components", []),
                    "scored_at": sc.get("scored_at"),
                })
            rows = _apply_filter_limit(_sort_ranked(rows), opts)
            data: Dict[str, Any] = {"score_components": rows, "total": len(rows)}
        else:
            rows = [
                _member_row(c, scores.get(c.get("artifact_id") or c.get("candidate_id")))
                for c in candidates
            ]
            rows = _apply_filter_limit(_sort_ranked(rows), opts)
            data = {"candidates": rows, "total": len(rows)}

        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=source,
            as_of=state["as_of"] or now_str,
            cutoff=cutoff_str,
            lineage=_lineage(source, request, cutoff_str, len(rows)),
            data=data,
            unavailable_reason=None,
        )


class EvidenceTraceWidgetAdapter(BaseWidgetDataAdapter):
    """Adapter for evidence_trace widget type."""

    _TS_KEYS = ("recorded_at", "captured_at", "created_at", "as_of", "timestamp")

    def __init__(self, data_provider: Optional[Any] = None, research_store: Optional[Any] = None) -> None:
        self._data_provider = data_provider
        self._research_store = research_store

    @property
    def widget_type(self) -> str:
        return "evidence_trace"

    @property
    def source_name(self) -> str:
        return "agora.research.evidence_refs"

    def _ref_time(self, ref: Any) -> Optional[datetime]:
        if not isinstance(ref, dict):
            return None
        for k in self._TS_KEYS:
            v = ref.get(k)
            if isinstance(v, str):
                dt = _parse_iso(v)
                if dt is not None:
                    return dt
        return None

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str
        opts = _query_options(request)

        source_failed = False
        evidence: List[Any] = []
        data_as_of = None
        if self._data_provider is not None:
            evidence, data_as_of, _ = self._data_provider.get_evidence_traces(
                tenant_id=request.tenant_id, user_id=request.user_id, strategy_id=opts["strategy_id"],
            )
            evidence = list(evidence or [])
        else:
            try:
                res_store = self._research_store
                if res_store is None:
                    raise RuntimeError("research_store not wired")
                plans = _read_scoped_plans(res_store, request.user_id, request.tenant_id, opts["strategy_id"])
                for p in plans:
                    for ref in p.get("evidence_refs", []):
                        evidence.append(ref)
                data_as_of = now_str
            except Exception:
                evidence = []
                source_failed = True

        if source_failed or (not evidence and is_live_profile):
            return self._unavailable(
                request, now_str, cutoff_str,
                WidgetUnavailableReason.SOURCE_UNAVAILABLE if source_failed else WidgetUnavailableReason.DATA_MISSING,
            )

        as_of = data_as_of or now_str
        if _is_historical(cutoff_str, now_str):
            # Plans are mutable aggregates, so only refs carrying their own record time can be
            # proven to pre-date the cutoff. Any untimed ref => fail closed (never relabel).
            cutoff_dt = _parse_iso(cutoff_str)
            times = [self._ref_time(r) for r in evidence]
            if cutoff_dt is None or any(t is None for t in times):
                return self._unavailable(
                    request, now_str, cutoff_str, WidgetUnavailableReason.HISTORICAL_CUTOFF_UNSUPPORTED
                )
            evidence = [r for r, t in zip(evidence, times) if t <= cutoff_dt]
            as_of = cutoff_str

        rows = _apply_filter_limit(evidence, opts)
        return WidgetDataQueryResponse(
            widget_type=self.widget_type,
            status=WidgetDataStatus.OK.value,
            source=self.source_name,
            as_of=as_of,
            cutoff=cutoff_str,
            lineage=_lineage(self.source_name, request, cutoff_str, len(rows)),
            data={"evidence_refs": rows, "total": len(rows)},
            unavailable_reason=None,
        )


class WidgetAdapterRegistry:
    """Registry maintaining allowlisted widget query adapters."""

    def __init__(self) -> None:
        self._adapters: Dict[str, BaseWidgetDataAdapter] = {}

    def register(self, adapter: BaseWidgetDataAdapter) -> None:
        self._adapters[adapter.widget_type] = adapter

    def get(self, widget_type: str) -> Optional[BaseWidgetDataAdapter]:
        return self._adapters.get(widget_type)

    def list_allowlist(self) -> List[Dict[str, str]]:
        return [
            {"widget_type": k, "source_name": v.source_name}
            for k, v in self._adapters.items()
        ]

    def query(
        self,
        request: WidgetDataQueryRequest,
        is_live_profile: bool = False,
        utc_now: Optional[str] = None,
        cancel_token: Optional[Any] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str

        adapter = self._adapters.get(request.widget_type)
        if adapter is None:
            # Unwired widget types remain unavailable and cannot enter the live registry
            return WidgetDataQueryResponse(
                widget_type=request.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source="unwired",
                as_of=now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=WidgetUnavailableReason.UNWIRED_WIDGET_TYPE.value,
            )

        if request.data_source_id and request.data_source_id not in adapter.supported_sources:
            # Never substitute the widget's default source for a different requested one.
            return WidgetDataQueryResponse(
                widget_type=request.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source=request.data_source_id,
                as_of=now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=WidgetUnavailableReason.SOURCE_NOT_SUPPORTED.value,
            )

        if cancel_token is not None and adapter.supports_cancel:
            return adapter.query(
                request, is_live_profile=is_live_profile, utc_now=now_str, cancel_token=cancel_token
            )
        return adapter.query(request, is_live_profile=is_live_profile, utc_now=now_str)
