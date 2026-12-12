"""Trading data service orchestrating widget queries, registry, and predicate security checks."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .adapters import (
    AccountPositionsWidgetAdapter,
    CandidateFunnelWidgetAdapter,
    CandidateRankingWidgetAdapter,
    EvidenceTraceWidgetAdapter,
    RiskMetricsWidgetAdapter,
    SignalDecisionQueueWidgetAdapter,
    StrategyPerformanceWidgetAdapter,
    WidgetAdapterRegistry,
)
from .adapters import validate_ordinary_query
from .factor_series import FactorSeriesWidgetAdapter
from .models import (
    FactorSeriesQueryV2,
    WidgetDataQueryRequest,
    WidgetDataQueryRequestV2,
    WidgetDataQueryResponse,
    WidgetDataStatus,
    WidgetUnavailableReason,
)


def _propagate_request_context(executor: Any) -> None:
    """Run provider I/O under the caller's contextvars so governed owner reads keep the
    request principal (the executor's pool threads would otherwise start with an empty context)."""
    import contextvars

    inner = executor.run_provider_call

    def run_provider_call(fn, **kw):
        ctx = contextvars.copy_context()
        return inner(lambda: ctx.run(fn), **kw)

    executor.run_provider_call = run_provider_call


from .adapters import _parse_iso as wr_parse


class DataV2RequestError(Exception):
    """Canonical Data V2 command rejected before any data read (maps to HTTP 422)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _mark_denied(resp: WidgetDataQueryResponse) -> WidgetDataQueryResponse:
    if resp.unavailable_reason == WidgetUnavailableReason.DATASET_NOT_ENTITLED.value:
        return resp.model_copy(update={"status": WidgetDataStatus.DENIED.value})
    return resp


class TradingDataService:
    """Core domain service for Agora live widget query resolution."""

    def __init__(
        self,
        registry: Optional[WidgetAdapterRegistry] = None,
        is_live_profile: Optional[bool] = None,
        trading_room_store: Optional[Any] = None,
        research_store: Optional[Any] = None,
        factor_rule_provider: Optional[Any] = None,
        factor_dataset_provider: Optional[Any] = None,
    ) -> None:
        if registry is None:
            registry = WidgetAdapterRegistry()
            # Register default allowlisted adapters
            registry.register(StrategyPerformanceWidgetAdapter())
            registry.register(AccountPositionsWidgetAdapter())
            registry.register(RiskMetricsWidgetAdapter())
            registry.register(SignalDecisionQueueWidgetAdapter(trading_room_store=trading_room_store))
            registry.register(CandidateFunnelWidgetAdapter(research_store=research_store))
            registry.register(CandidateRankingWidgetAdapter(research_store=research_store))
            registry.register(EvidenceTraceWidgetAdapter(research_store=research_store))
            factor_adapter = FactorSeriesWidgetAdapter(factor_rule_provider, factor_dataset_provider)
            _propagate_request_context(factor_adapter.executor)
            registry.register(factor_adapter)
        self.registry = registry

        if is_live_profile is None:
            env = os.environ.get("PANTHEON_ENV", "").lower()
            prof = os.environ.get("PROFILE", "").lower()
            is_live_profile = env in ("prod", "production", "live") or prof in ("prod", "production", "live")
        self.is_live_profile = is_live_profile

    def query_widget_data(
        self,
        request: WidgetDataQueryRequest,
        scope_tenant_id: str,
        scope_user_id: str,
        utc_now: Optional[str] = None,
        cancel_token: Optional[Any] = None,
    ) -> WidgetDataQueryResponse:
        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        cutoff_str = request.cutoff or now_str

        # Strict Tenant Predicate Check
        if request.tenant_id != scope_tenant_id or request.user_id != scope_user_id:
            return WidgetDataQueryResponse(
                widget_type=request.widget_type,
                status=WidgetDataStatus.UNAVAILABLE.value,
                source="security_guard",
                as_of=now_str,
                cutoff=cutoff_str,
                lineage=[],
                data={},
                unavailable_reason=WidgetUnavailableReason.TENANT_MISMATCH.value,
            )

        # Legacy (unversioned) reader: the source is always the widget's own adapter source.
        # A body-supplied data_source_id is never honoured here (v2 only).
        request = request.model_copy(update={"data_source_id": None})
        if request.widget_type != "factor_series":
            err = validate_ordinary_query(request.params or {}, allow_filter=True)
            if err is not None:
                return WidgetDataQueryResponse(
                    widget_type=request.widget_type,
                    status=WidgetDataStatus.UNAVAILABLE.value,
                    source="request_validation",
                    as_of=now_str,
                    cutoff=cutoff_str,
                    lineage=[],
                    data={"detail": err},
                    unavailable_reason=WidgetUnavailableReason.INVALID_REQUEST.value,
                )

        return _mark_denied(self.registry.query(
            request,
            is_live_profile=self.is_live_profile,
            utc_now=now_str,
            cancel_token=cancel_token,
        ))

    def query_widget_data_v2(
        self,
        request: WidgetDataQueryRequestV2,
        scope_tenant_id: str,
        scope_user_id: str,
        utc_now: Optional[str] = None,
        cancel_token: Optional[Any] = None,
    ) -> WidgetDataQueryResponse:
        """Dispatch a canonical Data V2 command by ``data_source_id`` + typed ``query``.

        Tenant/user come only from authenticated scope. Registry pins, widget capability
        and source membership are verified before any owner read.
        """
        from .. import widget_registry as wr

        now_str = utc_now or datetime.now(timezone.utc).isoformat()
        try:
            entries, _checksum = wr.resolve_registry_pin(request.registry_version, request.registry_checksum)
        except wr.RegistryPinError as exc:
            raise DataV2RequestError(exc.code, str(exc))
        entry = entries.get(request.widget_type)
        if entry is None:
            raise DataV2RequestError("WIDGET_TYPE_NOT_IN_REGISTRY", f"{request.widget_type} not in {request.registry_version}")
        if request.data_source_id not in (entry.get("allowed_data_sources") or []):
            raise DataV2RequestError(
                "DATA_SOURCE_NOT_ALLOWED",
                f"{request.data_source_id} is not an allowed source of {request.widget_type}",
            )
        cutoff_str = request.cutoff or now_str
        if request.cutoff is not None and wr_parse(request.cutoff) is None:
            raise DataV2RequestError("INVALID_REQUEST", "cutoff must be an ISO-8601 instant")

        if request.data_source_id == "agora.factor.series":
            try:
                fq = FactorSeriesQueryV2(**request.query)
            except Exception as exc:
                raise DataV2RequestError("INVALID_REQUEST", f"invalid FactorSeriesQueryV2: {exc}")
            params = fq.model_dump(exclude={"evaluator_semantics_version"})
        else:
            err = validate_ordinary_query(request.query, allow_filter=False)
            if err is not None:
                raise DataV2RequestError("INVALID_REQUEST", err)
            params = dict(request.query)

        internal = WidgetDataQueryRequest(
            tenant_id=scope_tenant_id,
            user_id=scope_user_id,
            widget_type=request.widget_type,
            # Preserve an omitted cutoff: the factor adapter treats None as a new effective
            # server time and bypasses the result cache (SD §2.4).
            cutoff=request.cutoff,
            params=params,
            data_source_id=request.data_source_id,
        )
        return _mark_denied(self.registry.query(
            internal, is_live_profile=self.is_live_profile, utc_now=now_str,
            cancel_token=cancel_token,
        ))

    def list_allowlist(self) -> List[Dict[str, str]]:
        return self.registry.list_allowlist()
