"""FastAPI router for Agora trading data widget queries."""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Body, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from ..identity.scope import AgoraScopeResolutionError, resolve_agora_user_scope
from ..models import AgoraEnvelope, AgoraMeta
from pydantic import ValidationError

from .factor_executor import CancellationToken, FactorExecutionProfile, await_cancellable
from .factor_providers import factor_identity
from .factor_series import FactorSeriesWidgetAdapter
from .models import WidgetDataQueryRequest, WidgetDataQueryRequestV2, WidgetDataQueryResponse
from .service import DataV2RequestError, TradingDataService


async def _run_cancellable(
    request: Request, fn: Callable[[CancellationToken], Any], *, profile: FactorExecutionProfile
) -> Any:
    """Translate ASGI disconnects into the same token used by direct async callers."""
    token = CancellationToken()

    async def _watch() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
        token.cancel()

    watcher = asyncio.ensure_future(_watch())
    try:
        await asyncio.sleep(0)  # an already-queued disconnect cancels before dispatch
        return await await_cancellable(run_in_threadpool(fn, token), token, profile=profile)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def create_trading_data_router(
    *,
    extract_identity: Callable[..., Any],
    require_read_role: Callable[..., None],
    bff_error: Callable[..., HTTPException],
    utc_now: Callable[[], str],
    service: Optional[TradingDataService] = None,
    trading_room_store: Optional[Any] = None,
    research_store: Optional[Any] = None,
    factor_rule_provider: Optional[Any] = None,
    factor_dataset_provider: Optional[Any] = None,
) -> APIRouter:
    router = APIRouter(tags=["agora-trading-data"])
    data_service = service or TradingDataService(
        trading_room_store=trading_room_store, research_store=research_store,
        factor_rule_provider=factor_rule_provider,
        factor_dataset_provider=factor_dataset_provider,
    )

    default_profile = FactorExecutionProfile()

    @router.post("/bff/agora/trading-data/query")
    async def query_trading_data(
        http_request: Request,
        body: Dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
        x_pantheon_tenant: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant"),
    ) -> Dict[str, Any]:
        def _handle(token: CancellationToken) -> Dict[str, Any]:
            identity = extract_identity(authorization)
            require_read_role(identity)
            binding = factor_identity.set(identity)
            try:
                return _query(identity, token)
            finally:
                factor_identity.reset(binding)

        def _query(identity: Any, token: CancellationToken) -> Dict[str, Any]:
            try:
                scope = resolve_agora_user_scope(
                    identity,
                    utc_now=utc_now,
                    requested_tenant_id=x_tenant_id or x_pantheon_tenant,
                )
            except AgoraScopeResolutionError as exc:
                raise bff_error(exc.status_code, "FORBIDDEN", exc.message, exc.reason)

            now_str = utc_now()
            # One route, two readers: canonical Data V2 (request_version) and the bounded
            # legacy reader. V2 failure never falls back to the legacy reader.
            if "request_version" in body:
                try:
                    req_v2 = WidgetDataQueryRequestV2(**body)
                except ValidationError as exc:
                    raise bff_error(422, "VALIDATION_FAILED", "invalid Data V2 request", f"INVALID_REQUEST: {exc.errors()[0].get('loc')}")
                try:
                    res = data_service.query_widget_data_v2(
                        req_v2,
                        scope_tenant_id=scope.tenant_id,
                        scope_user_id=scope.user_id,
                        utc_now=now_str,
                        cancel_token=token,
                    )
                except DataV2RequestError as exc:
                    raise bff_error(422, "VALIDATION_FAILED", exc.message, exc.code)
            else:
                if body.get("data_source_id") is not None:
                    raise bff_error(422, "VALIDATION_FAILED", "data_source_id requires request_version 2.0", "INVALID_REQUEST")
                try:
                    req = WidgetDataQueryRequest(**body)
                except ValidationError as exc:
                    raise bff_error(422, "VALIDATION_FAILED", "invalid trading-data request", f"INVALID_REQUEST: {exc.errors()[0].get('loc')}")
                res = data_service.query_widget_data(
                    req,
                    scope_tenant_id=scope.tenant_id,
                    scope_user_id=scope.user_id,
                    utc_now=now_str,
                    cancel_token=token,
                )

            envelope = AgoraEnvelope(
                data=res.model_dump(),
                meta=AgoraMeta(
                    snapshot_at=now_str,
                    capability="agora.trading.v1",
                    audience=f"tenant:{scope.tenant_id}:user:{scope.user_id}",
                ),
            )
            return envelope.model_dump()

        profile = default_profile
        if body.get("widget_type") == "factor_series":
            adapter = data_service.registry.get("factor_series")
            if isinstance(adapter, FactorSeriesWidgetAdapter):
                profile = adapter.executor.profile
        return await _run_cancellable(http_request, _handle, profile=profile)

    @router.get("/bff/agora/trading-data/allowlist")
    def list_allowlist(
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
        x_pantheon_tenant: Optional[str] = Header(default=None, alias="X-Pantheon-Tenant"),
    ) -> Dict[str, Any]:
        identity = extract_identity(authorization)
        require_read_role(identity)

        try:
            scope = resolve_agora_user_scope(
                identity,
                utc_now=utc_now,
                requested_tenant_id=x_tenant_id or x_pantheon_tenant,
            )
        except AgoraScopeResolutionError as exc:
            raise bff_error(exc.status_code, "FORBIDDEN", exc.message, exc.reason)

        now_str = utc_now()
        allowlist = data_service.list_allowlist()

        envelope = AgoraEnvelope(
            data={"allowlisted_widgets": allowlist, "count": len(allowlist)},
            meta=AgoraMeta(
                snapshot_at=now_str,
                capability="agora.trading.v1",
                audience=f"tenant:{scope.tenant_id}:user:{scope.user_id}",
            ),
        )
        return envelope.model_dump()

    return router
