"""Prepared BFF core composition for the 30-route core assignment.

This module intentionally does not import or mutate ``main.py``.  The later
main-assembly task will inject the existing domain handlers and replace the
legacy decorators with these named routers.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, get_args, get_origin, get_type_hints

from fastapi import APIRouter, Body, FastAPI, Header, HTTPException, Request
from fastapi.params import Body as BodyParam
from fastapi.params import Header as HeaderParam
from fastapi.params import Path as PathParam
from fastapi.params import Query as QueryParam
from fastapi.routing import APIRoute


RouteHandler = Callable[[Request], Any]
IdentityExtractor = Callable[..., Any]
RoleGuard = Callable[..., None]

ROUTE_ASSIGNMENTS: tuple[tuple[str, str, str], ...] = (
    ("POST", "/bff/auth/dev-login", "bff_auth_dev_login"),
    ("GET", "/bff/me", "bff_me"),
    ("GET", "/bff/auth/readiness", "bff_auth_readiness"),
    ("POST", "/bff/auth/refresh", "bff_auth_refresh"),
    ("POST", "/bff/logout", "bff_logout"),
    ("POST", "/bff/switch-tenant", "bff_switch_tenant"),
    ("PATCH", "/bff/me/locale", "bff_update_locale"),
    ("GET", "/health", "health"),
    ("GET", "/api/v1/settings", "get_settings"),
    ("POST", "/api/v1/settings", "update_settings"),
    ("GET", "/api/v1/settings/export", "export_settings"),
    ("POST", "/api/v1/settings/import", "import_settings"),
    ("POST", "/bff/management/nl/ask", "bff_management_nl_ask"),
    ("POST", "/bff/management/nl/ask/stream", "bff_management_nl_ask_stream"),
    ("GET", "/bff/management/ai/audit", "bff_management_ai_audit"),
    ("GET", "/bff/assistant/providers/usage-summary", "bff_assistant_provider_usage_summary"),
    ("GET", "/bff/management/ai/conversations", "bff_management_ai_conversations"),
    ("GET", "/bff/management/ai/conversations/{session_id}", "bff_management_ai_conversation"),
    ("GET", "/bff/management/ai/attachments/{attachment_id}", "bff_management_ai_attachment"),
    ("GET", "/bff/management/readiness/ep5", "bff_management_readiness_ep5"),
    ("GET", "/bff/management/readiness/broker-live", "bff_management_readiness_broker_live"),
    ("GET", "/bff/management/readiness/capital-binding-live", "bff_management_readiness_capital_binding_live"),
    ("GET", "/bff/management/readiness/bff-ha", "bff_management_readiness_bff_ha"),
    ("GET", "/bff/management/readiness/strict-publish", "bff_management_readiness_strict_publish"),
    ("GET", "/bff/types", "bff_types_compat"),
    ("GET", "/bff/version", "sem_bff_version"),
    ("GET", "/bff/healthz", "sem_bff_health_alias"),
    ("GET", "/bff/readyz", "sem_bff_readiness_alias"),
    ("GET", "/bff/capabilities", "sem_bff_capabilities"),
    ("GET", "/bff/feature-flags", "sem_bff_capabilities"),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def bff_feature_flags() -> dict[str, bool]:
    ooda = os.getenv("PANTHEON_OODA_PACKET_ENABLED")
    ooda_enabled = True if ooda is None else ooda.strip().lower() not in {"0", "false", "no", "off", "disabled"}
    synthesis = os.getenv("PANTHEON_SYNTHESIS_CONFLICT_LOG_VIEW_ENABLED")
    synthesis_enabled = True if synthesis is None else synthesis.strip().lower() not in {"0", "false", "no", "off", "disabled"}
    return {
        "executePlansBff": True,
        "sessionAuthMe": True,
        "oodaPackets": ooda_enabled,
        "synthesisConflictLogs": synthesis_enabled,
    }


def create_capabilities_handler(
    *,
    extract_identity: Optional[IdentityExtractor] = None,
    require_read_role: Optional[RoleGuard] = None,
    utc_now: Optional[Callable[[], str]] = None,
) -> Callable[..., Any]:
    effective_extract = extract_identity
    effective_require = require_read_role
    now_fn = utc_now or _utc_now

    async def sem_bff_capabilities(authorization: Optional[str] = Header(default=None)):
        nonlocal effective_extract, effective_require
        if effective_extract is None or effective_require is None:
            from ..auth import policy as auth_policy
            if effective_extract is None:
                effective_extract = auth_policy.extract_identity
            if effective_require is None:
                effective_require = auth_policy.require_read_role
        effective_require(effective_extract(authorization))
        return {
            "data": {
                "feature_flags": bff_feature_flags(),
            },
            "meta": {"snapshot_at": now_fn()},
        }

    return sem_bff_capabilities


sem_bff_capabilities_default = create_capabilities_handler()
sem_bff_capabilities = sem_bff_capabilities_default


def _active_registry_release() -> dict[str, Optional[str]]:
    """Latest active Registry release from the exact-byte release manifest (never a guess; null when unreadable)."""
    try:
        from ..agora.widget_registry import _RELEASE_MANIFEST_PATH, registry_file_checksum

        with open(_RELEASE_MANIFEST_PATH, encoding="utf-8") as fh:
            releases = [r for r in json.load(fh).get("releases") or [] if r.get("state") == "active"]
        latest = max(releases, key=lambda r: int(str(r["registry_version"]).rsplit(".v", 1)[1]))
        version = str(latest["registry_version"])
        # The manifest digest is only reported when it still equals the released bytes.
        if registry_file_checksum(version) != latest.get("sha256"):
            return {"registry_release": None, "registry_release_sha256": None}
        return {"registry_release": version, "registry_release_sha256": str(latest["sha256"])}
    except Exception:  # fail closed: identity parity treats a missing release as a failure
        return {"registry_release": None, "registry_release_sha256": None}


def create_version_handler(
    *,
    source_commit_fn: Optional[Callable[[], str]] = None,
    auth_stub_fn: Optional[Callable[[], bool]] = None,
    auth_mode_fn: Optional[Callable[[], str]] = None,
    dev_login_fn: Optional[Callable[[], bool]] = None,
    image_digest: Optional[str] = None,
    build_time: Optional[str] = None,
    environment: Optional[str] = None,
) -> Callable[[], Any]:
    """Create a version handler for GET /bff/version.

    Extracted from main.py (BFF-MAIN-DI-SEAM-AND-SCAN-INTEGRITY-001).
    Allows exercising /bff/version without importing main.py.
    """
    async def sem_bff_version():
        from ..auth import policy as auth_policy
        commit = source_commit_fn() if source_commit_fn is not None else auth_policy.bff_source_commit()
        img_digest = image_digest or os.getenv("BFF_IMAGE_DIGEST") or os.getenv("IMAGE_DIGEST") or "unknown"
        b_time = build_time or os.getenv("BFF_BUILD_TIME") or os.getenv("BUILD_TIME") or "unknown"
        env = environment or os.getenv("PANTHEON_ENV") or os.getenv("ENVIRONMENT") or "unknown"

        auth_stub = auth_stub_fn() if auth_stub_fn is not None else auth_policy.bff_auth_stub_enabled()
        auth_mode = auth_mode_fn() if auth_mode_fn is not None else auth_policy.bff_auth_mode()
        dev_login = dev_login_fn() if dev_login_fn is not None else auth_policy.dev_login_enabled()

        config_posture = {
            "auth_stub": auth_stub,
            "auth_mode": auth_mode,
            "dev_login_enabled": dev_login,
            "mfa_required": auth_policy.bool_from_env("PANTHEON_BFF_MFA_REQUIRED", default=False),
            "assistant_kernel_enabled": auth_policy.bool_from_env("PANTHEON_ASSISTANT_KERNEL_ENABLED", default=False),
            "trade_journey_reader_backend": os.getenv(
                "PANTHEON_BFF_TRADE_JOURNEY_READER_BACKEND", "postgres"
            ).strip().lower(),
            "trade_journey_projection_schema": os.getenv(
                "PANTHEON_BFF_TRADE_JOURNEY_PROJECTION_SCHEMA",
                "trade_journey_projection",
            ).strip(),
        }

        return {
            "service": "operator-bff",
            "version": "0.2.0",
            "source_commit_sha": commit,
            "commit": commit,
            "source_commit_known": bool(re.fullmatch(r"[0-9a-fA-F]{40}", commit)),
            "image_digest": img_digest,
            "build_time": b_time,
            "environment": env,
            "config_posture": config_posture,
            **_active_registry_release(),
        }

    return sem_bff_version


sem_bff_version_default = create_version_handler()
sem_bff_version = sem_bff_version_default


def _missing_handler(name: str) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "error": {
                "code": "DEPENDENCY_UNAVAILABLE",
                "message": f"Core handler {name!r} is not assembled",
            }
        },
    )


_MISSING = object()


def _coerce_request_value(value: Any, annotation: Any) -> Any:
    """Apply the small set of scalar conversions FastAPI normally performs.

    The assembled legacy handlers retain their FastAPI ``Header``/``Query``/
    ``Body`` defaults.  Core-router wrappers receive a ``Request`` instead, so
    this bridge resolves those defaults explicitly before invoking the handler.
    """
    if value is None or annotation is inspect.Parameter.empty:
        return value
    origin = get_origin(annotation)
    if origin is not None:
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if args:
            return _coerce_request_value(value, args[0])
        return value
    try:
        if annotation is bool and isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        if annotation is int and not isinstance(value, int):
            return int(value)
        if annotation is float and not isinstance(value, float):
            return float(value)
    except (TypeError, ValueError):
        return value
    return value


async def _dispatch(
    handlers: Mapping[str, RouteHandler],
    name: str,
    request: Request,
    **path_params: Any,
) -> Any:
    handler = handlers.get(name)
    if handler is None:
        raise _missing_handler(name)

    # The core router is intentionally a thin compatibility layer around the
    # existing handlers in ``main.py``.  Those handlers were originally
    # FastAPI endpoints, so their arguments are declared with dependency
    # markers (Header/Query/Body) rather than a Request parameter.  Calling
    # them positionally with the wrapper Request silently turns the Request
    # into the JSON payload (and made zero-argument handlers raise TypeError).
    # Resolve the declared inputs here so both old and newly assembled handlers
    # receive the same values they would get from FastAPI's injector.
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        value = handler(request)
    else:
        try:
            type_hints = get_type_hints(handler)
        except (NameError, TypeError, ValueError):
            type_hints = {}
        body: Any = _MISSING
        kwargs: dict[str, Any] = {}
        for parameter in signature.parameters.values():
            name_ = parameter.name
            annotation = type_hints.get(name_, parameter.annotation)
            default = parameter.default

            if name_ in path_params:
                kwargs[name_] = _coerce_request_value(path_params[name_], annotation)
                continue
            if name_ == "request" or annotation is Request:
                kwargs[name_] = request
                continue

            if isinstance(default, BodyParam):
                if body is _MISSING:
                    try:
                        body = await request.json()
                    except Exception:
                        body = _MISSING
                if body is not _MISSING:
                    kwargs[name_] = body
                elif getattr(default, "default_factory", None) is not None:
                    kwargs[name_] = default.default_factory()
                elif getattr(default, "default", _MISSING) is not _MISSING:
                    kwargs[name_] = default.default
                continue

            if isinstance(default, HeaderParam):
                alias = getattr(default, "alias", None) or name_.replace("_", "-")
                raw = request.headers.get(alias)
                if raw is None:
                    raw = getattr(default, "default", None)
                kwargs[name_] = _coerce_request_value(raw, annotation)
                continue

            if isinstance(default, (QueryParam, PathParam)):
                alias = getattr(default, "alias", None) or name_
                raw = request.query_params.get(alias)
                if raw is not None:
                    kwargs[name_] = _coerce_request_value(raw, annotation)
                elif getattr(default, "default", _MISSING) is not _MISSING:
                    kwargs[name_] = default.default
                continue

            # Plain optional arguments on the legacy endpoints are query
            # parameters.  Leave absent values to the function default.
            raw = request.query_params.get(name_)
            if raw is not None:
                kwargs[name_] = _coerce_request_value(raw, annotation)

        if name == "bff_assistant_provider_usage_summary" and not inspect.iscoroutinefunction(handler):
            value = await asyncio.to_thread(handler, **kwargs)
        else:
            value = handler(**kwargs)
    if inspect.isawaitable(value):
        return await value
    return value


def create_settings_router(
    *,
    settings_store: Any,
    extract_identity: IdentityExtractor,
    require_admin_mfa: RoleGuard,
    redact_evidence_refs: Optional[Callable[..., Any]] = None,
    capabilities_for_identity: Optional[Callable[[Any], Any]] = None,
) -> APIRouter:
    """Create settings routes with no provider-readiness dependency."""
    router = APIRouter(tags=["settings"])

    from ..models import (
        redact_settings_bundle,
        redact_evidence_refs as _default_redact_evidence_refs,
    )

    _redact = redact_evidence_refs or _default_redact_evidence_refs
    _capabilities = capabilities_for_identity or (lambda identity: [])

    def _redact_settings_bundle(identity: Any, bundle: dict[str, Any]) -> tuple[dict[str, Any], int]:
        return redact_settings_bundle(
            identity, bundle, redact_fn=_redact, capabilities_fn=_capabilities
        )

    @router.get("/api/v1/settings")
    def get_settings(authorization: Optional[str] = Header(default=None)):
        identity = extract_identity(authorization)
        bundle, redacted_count = _redact_settings_bundle(identity, settings_store.get())
        bundle["meta"] = {"redacted_evidence_count": redacted_count}
        return bundle

    @router.post("/api/v1/settings")
    def update_settings(
        body: dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        x_mfa_token: Optional[str] = Header(default=None, alias="X-MFA-Token"),
    ):
        identity = extract_identity(authorization, mfa_token=x_mfa_token)
        require_admin_mfa(identity, "update_settings")
        try:
            settings = settings_store.update(body.get("settings", body))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"settings": settings}

    @router.get("/api/v1/settings/export")
    def export_settings(authorization: Optional[str] = Header(default=None)):
        identity = extract_identity(authorization)
        exported = json.loads(settings_store.export_json())
        redacted_bundle, redacted_count = _redact_settings_bundle(identity, exported)
        return {
            "jsonData": json.dumps(redacted_bundle, indent=2, ensure_ascii=False),
            "meta": {"redacted_evidence_count": redacted_count},
        }

    @router.post("/api/v1/settings/import")
    def import_settings(
        body: dict[str, Any] = Body(...),
        authorization: Optional[str] = Header(default=None),
        x_mfa_token: Optional[str] = Header(default=None, alias="X-MFA-Token"),
    ):
        identity = extract_identity(authorization, mfa_token=x_mfa_token)
        require_admin_mfa(identity, "import_settings")
        json_data = body.get("jsonData")
        if not isinstance(json_data, str):
            raise HTTPException(status_code=400, detail="jsonData must be a string")
        try:
            settings = settings_store.import_json(json_data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"settings": settings}

    return router


def create_assistant_management_router(handlers: Mapping[str, RouteHandler]) -> APIRouter:
    router = APIRouter(tags=["assistant-management"])

    @router.post("/bff/management/nl/ask")
    async def bff_management_nl_ask(request: Request):
        return await _dispatch(handlers, "bff_management_nl_ask", request)

    @router.post("/bff/management/nl/ask/stream")
    async def bff_management_nl_ask_stream(request: Request):
        return await _dispatch(handlers, "bff_management_nl_ask_stream", request)

    @router.get("/bff/management/ai/audit")
    async def bff_management_ai_audit(request: Request):
        return await _dispatch(handlers, "bff_management_ai_audit", request)

    @router.get("/bff/assistant/providers/usage-summary")
    async def bff_assistant_provider_usage_summary(request: Request):
        return await _dispatch(handlers, "bff_assistant_provider_usage_summary", request)

    @router.get("/bff/management/ai/conversations")
    async def bff_management_ai_conversations(request: Request):
        return await _dispatch(handlers, "bff_management_ai_conversations", request)

    @router.get("/bff/management/ai/conversations/{session_id}")
    async def bff_management_ai_conversation(session_id: str, request: Request):
        return await _dispatch(handlers, "bff_management_ai_conversation", request, session_id=session_id)

    @router.get("/bff/management/ai/attachments/{attachment_id}")
    async def bff_management_ai_attachment(attachment_id: str, request: Request):
        return await _dispatch(handlers, "bff_management_ai_attachment", request, attachment_id=attachment_id)

    return router


def create_core_router(handlers: Mapping[str, RouteHandler]) -> APIRouter:
    router = APIRouter(tags=["core"])

    @router.get("/health")
    async def health(request: Request):
        handler = handlers.get("health")
        if handler is not None:
            return await _dispatch(handlers, "health", request)
        return {"status": "ok", "service": "operator-bff", "version": "0.2.0", "timestamp": _utc_now()}

    @router.get("/bff/management/readiness/ep5")
    async def bff_management_readiness_ep5(request: Request):
        return await _dispatch(handlers, "bff_management_readiness_ep5", request)

    @router.get("/bff/management/readiness/broker-live")
    async def bff_management_readiness_broker_live(request: Request):
        return await _dispatch(handlers, "bff_management_readiness_broker_live", request)

    @router.get("/bff/management/readiness/capital-binding-live")
    async def bff_management_readiness_capital_binding_live(request: Request):
        return await _dispatch(handlers, "bff_management_readiness_capital_binding_live", request)

    @router.get("/bff/management/readiness/bff-ha")
    async def bff_management_readiness_bff_ha(request: Request):
        return await _dispatch(handlers, "bff_management_readiness_bff_ha", request)

    @router.get("/bff/management/readiness/strict-publish")
    async def bff_management_readiness_strict_publish(request: Request):
        return await _dispatch(handlers, "bff_management_readiness_strict_publish", request)

    @router.get("/bff/types")
    async def bff_types_compat(request: Request):
        return await _dispatch(handlers, "bff_types_compat", request)

    @router.get("/bff/version")
    async def sem_bff_version(request: Request):
        return await _dispatch(handlers, "sem_bff_version", request)

    @router.get("/bff/healthz")
    async def sem_bff_health_alias(request: Request):
        return await _dispatch(handlers, "sem_bff_health_alias", request)

    @router.get("/bff/readyz")
    async def sem_bff_readiness_alias(request: Request):
        return await _dispatch(handlers, "sem_bff_readiness_alias", request)

    @router.get("/bff/capabilities")
    @router.get("/bff/feature-flags")
    async def sem_bff_capabilities(request: Request):
        if "sem_bff_capabilities" in handlers:
            return await _dispatch(handlers, "sem_bff_capabilities", request)
        return await _dispatch({"sem_bff_capabilities": sem_bff_capabilities_default}, "sem_bff_capabilities", request)

    return router


def _assert_route_assignment(app: FastAPI) -> None:
    actual: set[tuple[str, str]] = set()
    pending = list(app.routes)
    while pending:
        route = pending.pop()
        included_router = getattr(route, "original_router", None)
        if included_router is not None:
            pending.extend(included_router.routes)
            continue
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods or set():
            if method != "HEAD":
                actual.add((method, route.path))
    expected = {(method, path) for method, path, _ in ROUTE_ASSIGNMENTS}
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise RuntimeError(f"core route assignment mismatch: missing={missing}, extra={extra}")


def build_bff_app(
    *,
    lifespan: Optional[Any] = None,
    dev_login_enabled: Optional[Callable[[], bool]] = None,
    origin_allowed: Optional[Callable[[Optional[str]], bool]] = None,
    validate_session: Optional[Callable[[str], Any]] = None,
    title: str = "Pantheon Operator BFF",
    version: str = "0.2.0",
) -> FastAPI:
    """Build and configure the single Operator BFF FastAPI application.

    Wires browser session middleware, CORS preflight and allowed origins,
    pure-ASGI security headers, and Pack D exception handlers.
    """
    from ..auth.browser_session import DevBrowserSessionMiddleware
    from .http_security import (
        _CORS_ALLOW_HEADERS,
        _CORS_EXPOSE_HEADERS,
        _LOVABLE_PREVIEW_ORIGIN_REGEX,
        _PantheonCORSMiddleware,
        _SecurityHeadersMiddleware,
        _cors_origin_allowed,
        _cors_origins_from_env,
        _is_production_strict_mode,
    )
    from .errors import register_error_handlers

    effective_origin_allowed = origin_allowed or _cors_origin_allowed
    cors_origins = _cors_origins_from_env()
    strict = _is_production_strict_mode()
    preview_regex = None if strict else _LOVABLE_PREVIEW_ORIGIN_REGEX

    app_kwargs: dict[str, Any] = {"title": title, "version": version}
    if lifespan is not None:
        app_kwargs["lifespan"] = lifespan

    built_app = FastAPI(**app_kwargs)

    if dev_login_enabled is not None and validate_session is not None:
        built_app.add_middleware(
            DevBrowserSessionMiddleware,
            enabled=dev_login_enabled,
            origin_allowed=effective_origin_allowed,
            validate_session=validate_session,
        )

    if cors_origins or preview_regex:
        middleware_kwargs: dict[str, Any] = dict(
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=_CORS_ALLOW_HEADERS,
            expose_headers=_CORS_EXPOSE_HEADERS,
        )
        if preview_regex:
            middleware_kwargs["allow_origin_regex"] = preview_regex
        built_app.add_middleware(_PantheonCORSMiddleware, **middleware_kwargs)

    built_app.add_middleware(_SecurityHeadersMiddleware)
    register_error_handlers(built_app, origin_allowed_fn=effective_origin_allowed)

    return built_app


_SSE_CHANNEL_CATALOG_FALLBACK: tuple[str, ...] = (
    "approval",
    "ask",
    "artifact",
    "runtime",
    "mcp",
    "skill",
    "channel",
    "tool",
    "ranking",
    "rebalance",
    "evolution",
    "research",
    "signal",
    "inbox",
    "journal",
    "postmortem",
    "loop",
    "audit",
    "system",
)


class UnresolvedBffDependency(RuntimeError):
    """Composition named a dependency that no explicit port or real owner supplies."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"BFF composition dependency {name!r} resolves to no explicit dependency "
            "and no production implementation; refusing to compose a stand-in."
        )
        self.dependency_name = name


def _resolve_default_dependency(name: str, app_deps: Any) -> Any:
    # 1. Auth policy
    if name == "_extract_identity":
        from ..auth.policy import extract_identity
        return extract_identity
    if name == "_require_read_role":
        from ..auth.policy import require_read_role
        return require_read_role
    if name == "_require_operator_role":
        from ..auth.policy import require_operator_role
        return require_operator_role
    if name == "_require_admin_mfa":
        from ..auth.policy import require_admin_mfa
        return require_admin_mfa
    if name == "_bff_error":
        from ..auth.policy import bff_error
        return bff_error
    if name == "_WRITE_ROLES":
        from ..auth.policy import _WRITE_ROLES
        return _WRITE_ROLES
    if name in {"_bff_auth_mode", "bff_auth_mode"}:
        from ..auth.policy import bff_auth_mode
        return bff_auth_mode
    if name in {"_bff_auth_stub_enabled", "bff_auth_stub_enabled"}:
        from ..auth.policy import bff_auth_stub_enabled
        return bff_auth_stub_enabled
    if name in {"_bff_source_commit", "bff_source_commit"}:
        from ..auth.policy import bff_source_commit
        return bff_source_commit
    if name in {"_bff_me_tenant_payload", "bff_me_tenant_payload"}:
        from ..auth.policy import bff_me_tenant_payload
        return bff_me_tenant_payload
    if name in {"_dev_login_forbidden_environment", "dev_login_forbidden_environment"}:
        from ..auth.policy import dev_login_forbidden_environment
        return dev_login_forbidden_environment
    if name in {"_dev_login_identity_registry", "dev_login_identity_registry"}:
        from ..auth.policy import dev_login_identity_registry
        return dev_login_identity_registry
    if name in {"_capabilities_for_identity", "capabilities_for_identity"}:
        from ..auth.policy import capabilities_for_identity
        return capabilities_for_identity

    # 2. HTTP Security
    if name == "_cors_origin_allowed":
        from .http_security import _cors_origin_allowed
        return _cors_origin_allowed

    # 3. Models
    if name == "utc_now":
        from ..models import utc_now
        return utc_now
    if name == "redact_evidence_refs":
        from ..models import redact_evidence_refs
        return redact_evidence_refs
    if name == "ObjectType":
        from ..models import ObjectType
        return ObjectType
    if name == "CommandType":
        from ..models import CommandType
        return CommandType

    # 4. Assistant & Management NL
    if name == "bff_management_nl_ask":
        from ..assistant.management_service import bff_management_nl_ask
        return bff_management_nl_ask
    if name == "bff_management_nl_ask_stream":
        from ..assistant.management_service import bff_management_nl_ask_stream
        return bff_management_nl_ask_stream
    if name == "bff_management_ai_audit":
        from ..assistant.management_service import bff_management_ai_audit
        return bff_management_ai_audit
    if name == "bff_assistant_provider_usage_summary":
        from ..assistant.management_service import bff_assistant_provider_usage_summary
        return bff_assistant_provider_usage_summary
    if name == "bff_management_ai_conversations":
        from ..assistant.management_service import bff_management_ai_conversations
        return bff_management_ai_conversations
    if name == "bff_management_ai_conversation":
        from ..assistant.management_service import bff_management_ai_conversation
        return bff_management_ai_conversation
    if name == "bff_management_ai_attachment":
        from ..assistant.management_service import bff_management_ai_attachment
        return bff_management_ai_attachment

    # 5. Shared bounded read
    if name in {"run_management_read", "_run_management_read"}:
        from ..personas.routes.common import run_management_read
        return run_management_read

    # 6. Preconditions & execution
    if name == "_mutation_review_projection":
        from ..command_adapters.preconditions import _mutation_review_projection
        return _mutation_review_projection
    if name == "create_capital_binding":
        from ..command_executor import create_capital_binding
        return create_capital_binding
    if name == "_pm12_performance_attribution_response":
        from ..pm12.service import _pm12_performance_attribution_response
        return _pm12_performance_attribution_response
    if name == "_surface_degradation_reason":
        from ..shared.cross_domain_utils import _surface_degradation_reason
        return _surface_degradation_reason

    # 7. Personas and strategies
    if name == "_strategy_persona_idempotency_check":
        from ..personas.service import _strategy_persona_idempotency_check
        return _strategy_persona_idempotency_check
    if name in {
        "_STRATEGY_PERSONA_BFF_IDEMPOTENCY",
        "_STRATEGY_SEED_REPLICATION_BFF_IDEMPOTENCY",
        "_STRATEGY_SEED_REVIEW_BFF_IDEMPOTENCY",
    }:
        from ..personas import service as persona_service
        return getattr(persona_service, name)
    if name == "_list_strategy_summaries":
        from ..strategies.service import list_strategy_summaries
        return lambda: list_strategy_summaries(app_deps.read_surface)
    if name == "_normalize_lifecycle_state":
        from ..personas.service import _normalize_lifecycle_state
        return _normalize_lifecycle_state
    if name == "_normalize_risk_level":
        from ..personas.service import _normalize_risk_level
        return _normalize_risk_level
    if name == "_get_persona_directory_snapshot":
        from ..personas.service import _get_persona_directory_snapshot
        return _get_persona_directory_snapshot
    if name == "_persona_record_projected_state":
        from ..personas.service import _persona_record_projected_state
        return _persona_record_projected_state
    if name == "_PERSONA_OPERATIONAL_LIFECYCLE_STATES":
        from ..personas.service import _PERSONA_OPERATIONAL_LIFECYCLE_STATES
        return _PERSONA_OPERATIONAL_LIFECYCLE_STATES
    if name == "_persona_record_tenant_id":
        from ..personas.service import _persona_record_tenant_id
        return _persona_record_tenant_id

    # 8. Constants & configuration
    if name == "SSE_CHANNELS":
        return set(_SSE_CHANNEL_CATALOG_FALLBACK)
    if name == "_GOVERNANCE_APPROVAL_QUEUE_ROUTE":
        return "/api/v1/operator/governance/approvals"
    if name == "_PM12_ATTRIBUTION_DIMENSIONS":
        return ("strategy_id", "persona_id", "model_id", "asset_class", "time_horizon")

    # 9. Owner-backed stores and helpers
    if name == "settings_store":
        return app_deps.settings_store
    if name == "session_lifecycle_store":
        from ..session_lifecycle_store import SessionLifecycleStore
        return SessionLifecycleStore(os.path.join(os.getenv("BFF_DATA_DIR", "/tmp/pantheon/bff"), "session_lifecycle.json"))
    if name in {
        "_list_persona_records",
        "_meta_staleness",
        "_surface_status",
        "_dataset_source_after_read",
        "_raise_if_read_surface_unavailable",
        "_composed_surface_status",
        "_decode_page_token",
        "_page_slice",
        "_dataset_surface_status",
        "_composed_dataset_surface_status",
        "_read_surface_meta",
        "_list_governance_audit_events",
        "_sem_command_response",
    }:
        from ..personas import service as persona_service
        return getattr(persona_service, name)
    if name in {"page_slice_fn", "page_slice"}:
        from ..research.routes.common import _default_page_slice
        return _default_page_slice
    if name in {"_snapshot_meta", "snapshot_meta", "snapshot_meta_fn"}:
        from ..models import utc_now
        return lambda *a, **kw: {"snapshot_at": utc_now()}
    if name in {"dataset_surface_status", "dataset_surface_status_fn"}:
        from ..research.routes.common import format_dataset_surface_status
        def owner_surface(dataset, **kwargs):
            kwargs.setdefault("source", app_deps.read_surface.dataset_source(dataset))
            return format_dataset_surface_status(dataset, **kwargs)
        return owner_surface
    if name in {"_split_csv_query", "split_csv_query"}:
        return lambda v: [x.strip() for x in (v or "").split(",") if x.strip()]
    if name == "_read_surface_state":
        from ..personas.service import _read_surface_state
        return _read_surface_state

    # 10. Capital owner boundary (POST /api/v1/bindings)
    if name == "_stable_capital_resource_id":
        from ..capital.router import stable_capital_resource_id
        return stable_capital_resource_id
    if name == "_capital_owner_role":
        from ..capital.router import capital_owner_role
        return capital_owner_role
    if name == "_raise_capital_owner_error":
        from ..capital.router import raise_capital_owner_error
        return raise_capital_owner_error

    raise UnresolvedBffDependency(name)


def mount_bff_routers(
    app: FastAPI,
    app_deps: Optional[Any] = None,
    dependency_resolver: Optional[Callable[[str, Any], Any]] = None,
    **dependencies: Any,
) -> None:
    """Mount all domain routers onto the given FastAPI application.

    This function implements the production BFF router composition seam (AC3).
    When called from ``main.py``, dependencies resolve from the active
    ``main.py`` module scope unless explicitly passed. When called standalone
    without importing ``main.py``, canonical default services and ports are used.
    A dependency that none of those supply raises ``UnresolvedBffDependency`` at
    composition time. ``dependency_resolver`` is the explicit seam through which a
    caller (tests) supplies stand-ins; production never passes one.
    """
    import sys

    if app_deps is None:
        from ..bootstrap.dependencies import AppDependencies
        app_deps = AppDependencies.create_default()

    # Production always imports this module under its fully-qualified name
    # (see the Dockerfile's `uvicorn services.control_plane.bff.main:app`),
    # so that key is checked first. A long-standing, repo-wide test
    # convention (dozens of test_*.py files under services/control-plane/bff)
    # instead does `sys.path.insert(0, os.path.dirname(__file__)); import
    # main as bff_main`, which registers the identical module object under
    # the bare name "main" in sys.modules. Falling back to that name keeps
    # such tests resolving dependencies from the real, already-imported
    # main.py module scope (its actual production functions) instead of
    # silently degrading to the standalone safe-default stubs below.
    main_mod = sys.modules.get("services.control_plane.bff.main") or sys.modules.get("main")

    def _resolve(name: str) -> Any:
        return (dependency_resolver or _resolve_default_dependency)(name, app_deps)

    def _dep(name: str, fallback_factory: Optional[Callable[[], Any]] = None) -> Any:
        if name in dependencies and dependencies[name] is not None:
            return dependencies[name]
        if main_mod is not None and hasattr(main_mod, name):
            val = getattr(main_mod, name)
            if val is not None:
                return val
        if fallback_factory is not None:
            return fallback_factory()
        return _resolve(name)

    # 1-4: Governance subrules
    from ..console_gap.permissions import create_permissions_router
    from ..console_gap.memory_governance import create_memory_governance_router
    from ..console_gap.consult_rules import create_consult_rules_router
    from ..console_gap.route_policies import create_route_policies_router
    _gov_kw = dict(
        read_surface=app_deps.read_surface,
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
    )
    app.include_router(create_permissions_router(**_gov_kw))
    app.include_router(create_memory_governance_router(**_gov_kw))
    app.include_router(create_consult_rules_router(**_gov_kw))
    app.include_router(create_route_policies_router(**_gov_kw))

    # 5: Assistant routes
    from ..assistant.control_mode import ControlModeStore
    from ..assistant.routes import create_assistant_router
    from ..assistant.transcript_store import (
        ManagementAiAssistantSessionStore,
        ManagementAiAssistantTranscriptStore,
    )
    conv_store = _dep("_management_ai_conversation_store", lambda: lambda: None)
    asst_session_store = _dep(
        "_ASSISTANT_SESSION_STORE",
        lambda: ManagementAiAssistantSessionStore(store_factory=conv_store),
    )
    asst_transcript_store = _dep(
        "_ASSISTANT_TRANSCRIPT_STORE",
        lambda: ManagementAiAssistantTranscriptStore(store_factory=conv_store),
    )
    from ..assistant.management_service import get_assistant_control_mode_store
    asst_control_mode_store = _dep(
        "_ASSISTANT_CONTROL_MODE_STORE",
        lambda: get_assistant_control_mode_store() or ControlModeStore(),
    )
    from ..assistant.management_service import (
        _assistant_provider_readiness,
        _assistant_provider_list,
        _assistant_provider_register,
        _assistant_provider_reauth,
        _assistant_provider_reauth_status,
        _assistant_provider_reauth_code,
        _assistant_provider_usage_summary,
    )
    from ..command_adapters.service import CommandAdapterService
    command_adapter_service = _dep(
        "_command_adapter_service",
        lambda: CommandAdapterService(
            command_store=app_deps.command_store,
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_operator_role=_dep("_require_operator_role"),
            require_read_role=_dep("_require_read_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
        ),
    )
    for helper in ("_gov_bff_action_command", "_capital_bff_action_command", "_evol_exp_bff_action_command"):
        dependencies.setdefault(helper, command_adapter_service.submit_resource_action)
    dependencies.setdefault("_sem_command_response", command_adapter_service.sem_command_response)
    app.include_router(
        create_assistant_router(
            build_context_pack=_dep("_assistant_build_context_pack"),
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            bff_error=_dep("_bff_error"),
            session_store=asst_session_store,
            transcript_store=asst_transcript_store,
            control_mode_store=asst_control_mode_store,
            provider_readiness=_dep("_assistant_provider_readiness", lambda: _assistant_provider_readiness),
            provider_list=_dep("_assistant_provider_list", lambda: _assistant_provider_list),
            provider_register=_dep("_assistant_provider_register", lambda: _assistant_provider_register),
            provider_reauth=_dep("_assistant_provider_reauth", lambda: _assistant_provider_reauth),
            provider_reauth_status=_dep("_assistant_provider_reauth_status", lambda: _assistant_provider_reauth_status),
            provider_reauth_code=_dep("_assistant_provider_reauth_code", lambda: _assistant_provider_reauth_code),
            submit_command_admission=command_adapter_service.submit_command_admission,
        )
    )

    # 6: Workflows hooks
    from ..console_gap.workflows_hooks import create_workflows_hooks_router
    app.include_router(
        create_workflows_hooks_router(
            workflow_hook_port=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            snapshot_now=_dep("utc_now"),
        )
    )

    # 7: Datasources
    from ..source_management_client import SourceManagementClient
    from ..console_gap.datasources import create_datasources_router
    src_mgmt_client = _dep("source_management_client", lambda: SourceManagementClient())
    app.include_router(
        create_datasources_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            snapshot_meta=_dep("_snapshot_meta"),
            utc_now=_dep("utc_now"),
            read_source_connector_registry=_dep("_read_management_source_connector_registry"),
            get_source_management_client=lambda: _dep("source_management_client", lambda: src_mgmt_client),
            require_operator_role=_dep("_require_operator_role"),
            bff_error=_dep("_bff_error"),
        )
    )

    # 8, 9: Management read models & router
    from ..management_read_models import (
        create_management_read_models_router,
        create_management_router,
    )

    def _postmortems_reader_for_management() -> tuple[bool, list[dict[str, Any]]]:
        import sys
        main_mod = sys.modules.get("services.control_plane.bff.main") or sys.modules.get("main")
        surface = getattr(main_mod, "read_store", None) if main_mod is not None else None
        if surface is None:
            surface = app_deps.read_surface
        if hasattr(surface, "_service") and hasattr(surface._service, "list_records"):
            return surface._service.list_records("postmortems", include_snapshot_fallback=False)
        if hasattr(surface, "list_records"):
            return surface.list_records("postmortems")
        rows = list(surface.list_postmortems() or []) if hasattr(surface, "list_postmortems") else []
        ds_fn = getattr(surface, "dataset_source", None)
        src = ds_fn("postmortems") if callable(ds_fn) else "store"
        return (src not in ("missing", "unavailable"), rows)

    app.include_router(
        create_management_read_models_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            snapshot_meta=_dep("_snapshot_meta"),
            utc_now=_dep("utc_now"),
            postmortems_reader=_postmortems_reader_for_management,
        )
    )

    def _resolve_command_store_for_management_router() -> Any:
        # This module intentionally does not statically import main.py
        # (see module docstring). main.py aliases its own module-level
        # `command_store` global from `app_deps.command_store` once at
        # import time (`command_store = app_deps.command_store`); a test
        # that swaps `main.command_store` afterwards (to inject a test
        # double against the real composed app, mirroring how
        # `main.read_store` is already swapped elsewhere) only reassigns
        # that module attribute, not `app_deps.command_store`. Resolve
        # through the live `main` module when it is already present in
        # sys.modules (true for every real request, since main.py is the
        # sole entrypoint that calls this composition function) so such a
        # swap is observed; fall back to `app_deps.command_store` for any
        # caller that composes this app without going through main.py.
        import sys
        main_mod = sys.modules.get("services.control_plane.bff.main")
        if main_mod is not None and hasattr(main_mod, "command_store"):
            return main_mod.command_store
        return app_deps.command_store

    app.include_router(
        create_management_router(
            read_surface=app_deps.read_surface,
            get_command_store=_resolve_command_store_for_management_router,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            snapshot_meta=_dep("_snapshot_meta"),
            utc_now=_dep("utc_now"),
            bff_error=_dep("_bff_error"),
            raise_if_session_logged_out=_dep("_raise_if_session_logged_out"),
            tenant_payload_fn=_dep("_bff_me_tenant_payload"),
            run_management_read=_dep("run_management_read"),
            build_evidence_payload=_dep("_build_management_evidence_payload"),
            build_cockpit_payload=_dep("_build_management_cockpit_payload"),
        )
    )

    # 10, 11: Trade journal & journeys
    from ..trade_journal import create_trade_journal_router
    app.include_router(
        create_trade_journal_router(
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
        )
    )
    from ..trade_journeys import create_trade_journeys_router
    app.include_router(
        create_trade_journeys_router(
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            get_projection_reader=app_deps.read_surface.trade_journey_projection_reader,
            list_personas=app_deps.read_surface.list_personas,
            list_incidents=app_deps.read_surface.list_incidents,
        )
    )

    # 12, 13: Lineage & Alpha factory
    from ..console_gap.lineage import create_lineage_router
    app.include_router(
        create_lineage_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            snapshot_meta=_dep("_snapshot_meta"),
            utc_now=_dep("utc_now"),
        )
    )
    from ..console_gap.alpha_factory import create_alpha_factory_router
    # The alpha factory reads strategy state through StrategiesService, the same
    # registry strategy reader GET /bff/strategies/{id} uses, over the same read
    # surface (no second registry client).
    from ..strategies.service import StrategiesService as _AlphaStrategiesService
    _alpha_strategies_service = _AlphaStrategiesService(
        read_surface=app_deps.read_surface,
        bff_error=_dep("_bff_error"),
        utc_now=_dep("utc_now"),
        normalize_lifecycle_state=_dep("_normalize_lifecycle_state"),
    )
    # Persona display names: the same persona directory read the research task list uses.
    from ..research.routes.tasks import _default_persona_directory_snapshot as _alpha_persona_snapshot
    from ..strategies.routes.common import read_persona_state_lookup as _alpha_persona_lookup

    def _alpha_persona_names(tenant_id: str, snapshot_at: str):
        lookup = _alpha_persona_lookup(
            directory_snapshot=_alpha_persona_snapshot,
            projected_state=lambda _record: "unknown",
            operational_states=(),
            tenant_id=tenant_id,
            snapshot_at=snapshot_at,
        )
        return dict(lookup.display_names_by_id) if lookup.available else None

    app.include_router(
        create_alpha_factory_router(
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            utc_now=_dep("utc_now"),
            read_strategy_state=lambda strategy_id: _alpha_strategies_service.get_strategy_registry_state(strategy_id),
            read_persona_names=_alpha_persona_names,
        )
    )

    # 14: Jobs
    from ..jobs.router import create_jobs_router
    from ..models import CommandType, ObjectType
    app.include_router(
        create_jobs_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            page_slice=_dep("_page_slice"),
            read_surface_meta=_dep("_read_surface_meta"),
            dataset_surface_status=_dep("_dataset_surface_status"),
            raise_if_read_surface_unavailable=_dep("_raise_if_read_surface_unavailable"),
            reject_body_idempotency_key=_dep("_reject_body_idempotency_key"),
            resolve_final_idempotency_key=_dep("_resolve_final_idempotency_key"),
            submit_job_action=lambda job_id, action_id, resolved_key, identity, payload, **context: command_adapter_service.submit_resource_action(
                entity_type=ObjectType.JOB,
                entity_id=job_id,
                action_id=action_id,
                resolved_key=resolved_key,
                identity=identity,
                payload=payload,
                command_type=CommandType.JOB_ACTION,
                **context,
            ),
        )
    )

    # 15: Events
    from ..events.router import create_events_router
    sse_buffers = _dep("_sse_buffers")
    sse_subscribers = _dep("_sse_subscribers")
    events_router = create_events_router(
        read_surface=app_deps.read_surface,
        command_store=app_deps.command_store,
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        bff_error=_dep("_bff_error"),
        utc_now=_dep("utc_now"),
        snapshot_meta=_dep("_snapshot_meta"),
        sse_buffers=sse_buffers,
        sse_subscribers=sse_subscribers,
        sse_channels=_dep("SSE_CHANNELS"),
        handle_sse_stream=_dep("_handle_sse_stream"),
        include_domain_sse_aliases=False,
    )
    app.include_router(events_router)

    # 16: Evolution
    from ..evolution.router import create_evolution_router
    from ..ports.evolution_program_commands import EvolutionServiceProgramCommandPort
    evolution_program_commands = _dep(
        "_evolution_program_commands",
        lambda: EvolutionServiceProgramCommandPort(),
    )
    app.include_router(
        create_evolution_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            page_slice=_dep("_page_slice"),
            snapshot_meta=_dep("_snapshot_meta"),
            dataset_surface_status=_dep("_dataset_surface_status"),
            read_surface_meta=_dep("_read_surface_meta"),
            raise_if_read_surface_unavailable=_dep("_raise_if_read_surface_unavailable"),
            meta_staleness=_dep("_meta_staleness"),
            mutation_review_projection=_dep("_mutation_review_projection"),
            program_commands=lambda: _dep("_evolution_program_commands", lambda: evolution_program_commands),
            submit_program_action=lambda entity_type, entity_id, action_id, resolved_key, identity, payload, **context: command_adapter_service.submit_resource_action(
                ObjectType.EVOLUTION_PROGRAM,
                entity_id,
                action_id,
                _dep("_resolve_final_idempotency_key")(resolved_key),
                identity,
                payload or {},
                CommandType.EVOLUTION_PROGRAM_ACTION,
                **context,
            ),
        )
    )

    from ..personas.service import PersonaService
    persona_service = _dep(
        "persona_service",
        lambda: PersonaService(
            write_owner=app_deps.persona_write_owner,
            read_store=app_deps.read_surface,
            ranking_write_owner=app_deps.ranking_write_owner,
            command_store=app_deps.command_store,
        ),
    )
    from ..personas import service as _persona_service_module
    _persona_service_module._composed_persona_service = persona_service
    _persona_service_module._composed_command_adapter_service = command_adapter_service

    # 17: Research
    from ..research.router import create_research_router
    from ..research.service import ResearchRouterService
    research_service = ResearchRouterService(
        port_getter=(lambda: app_deps.read_surface() if callable(app_deps.read_surface) else app_deps.read_surface),
        utc_now=_dep("utc_now"),
        snapshot_meta=_dep("_snapshot_meta"),
        page_slice=_dep("_page_slice"),
        bff_error=_dep("_bff_error"),
        dataset_surface_status=_dep("_dataset_surface_status"),
        persona_directory_snapshot=_dep("_get_persona_directory_snapshot"),
    )
    app.include_router(
        create_research_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            page_slice=_dep("_page_slice"),
            snapshot_meta=_dep("_snapshot_meta"),
            dataset_surface_status=_dep("_dataset_surface_status"),
            submit_experiment_action=lambda entity_type, entity_id, action_id, resolved_key, identity, payload, **context: command_adapter_service.submit_resource_action(
                ObjectType.EXPERIMENT,
                entity_id,
                action_id,
                _dep("_resolve_final_idempotency_key")(resolved_key),
                identity,
                payload or {},
                CommandType.EXPERIMENT_ACTION,
                **context,
            ),
            include_prepared_subrouters=True,
            service=research_service,
        )
    )

    # 18: Training
    from ..training.router import create_training_router
    app.include_router(
        create_training_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            page_slice=_dep("_page_slice"),
            dataset_surface_status=_dep("_dataset_surface_status"),
        )
    )

    # 19: Runtime router
    from ..runtime.router import create_runtime_router
    runtime_router = create_runtime_router(
        read_surface=app_deps.read_surface,
        dependencies={
            name: _dep(
                name,
                lambda n=name: getattr(persona_service, "build_persona_health_items")
                if n == "_build_persona_health_items"
                else _resolve(n),
            )
            for name in (
                "_GOVERNANCE_APPROVAL_QUEUE_ROUTE",
                "_aggregate_group_surface",
                "_alert_target_ref",
                "_bff_error",
                "_build_persona_health_items",
                "_capital_owner_role",
                "_composed_dataset_surface_status",
                "_composed_surface_status",
                "_dataset_surface_status",
                "_deployment_review_href",
                "_dry_run_success_response",
                "_extract_identity",
                "_gov_bff_action_command",
                "_handle_sse_stream",
                "_incident_detail_href",
                "_meta_staleness",
                "_ooda_packet_list_payload",
                "_page_slice",
                "_project_operator_runtime_state_row",
                "_publish_event",
                "_raise_capital_owner_error",
                "_raise_if_read_surface_unavailable",
                "_read_surface_meta",
                "_reject_body_idempotency_key",
                "_request_dry_run_requested",
                "_require_ooda_packet_routes_enabled",
                "_require_operator_role",
                "_require_read_role",
                "_resolve_final_idempotency_key",
                "_snapshot_meta",
                "_split_csv_query",
                "_sse_buffers",
                "_sse_subscribers",
                "_stable_capital_resource_id",
                "_stable_json_hash",
                "create_capital_binding",
                "utc_now",
            )
        },
    )
    app.routes.extend(runtime_router.routes)

    # 20: Deployment
    from ..deployment.router import create_deployment_router
    deployment_router = create_deployment_router(
        queries=app_deps.deployment_queries,
        commands=app_deps.deployment_commands,
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        require_operator_role=_dep("_require_operator_role"),
        bff_error=_dep("_bff_error"),
        utc_now=_dep("utc_now"),
        page_slice=_dep("_page_slice"),
        snapshot_meta=_dep("_snapshot_meta"),
        dataset_surface_status=_dep("_dataset_surface_status"),
        composed_surface_status=_dep("_composed_surface_status"),
        read_surface_meta=_dep("_read_surface_meta"),
        raise_if_read_surface_unavailable=_dep("_raise_if_read_surface_unavailable"),
        aggregate_group_surface=_dep("_aggregate_group_surface"),
        split_csv_query=_dep("_split_csv_query"),
        meta_staleness=_dep("_meta_staleness"),
        stable_json_hash=_dep("_stable_json_hash"),
        resolve_final_idempotency_key=_dep("_resolve_final_idempotency_key"),
        reject_body_idempotency_key=_dep("_reject_body_idempotency_key"),
        request_dry_run_requested=_dep("_request_dry_run_requested"),
        publish_event=_dep("_publish_event"),
        sse_buffers=sse_buffers,
        sse_subscribers=sse_subscribers,
        gov_bff_action_command=_dep("_gov_bff_action_command"),
        sem_command_response=command_adapter_service.sem_command_response,
        stream_generic_events=_dep("stream_generic_events"),
        surface_degradation_reason=_dep("_surface_degradation_reason"),
    )
    app.include_router(deployment_router)

    # 21: Command adapters
    from ..command_adapters.router import create_command_adapters_router
    app.include_router(create_command_adapters_router(service=command_adapter_service))

    # 22-24: Rankings
    from ..management_read_models.ranking_router import (
        create_ranking_formulas_router,
        create_rankings_long_tail_router,
        create_performance_attribution_router,
    )
    app.include_router(
        create_ranking_formulas_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            snapshot_meta=_dep("_snapshot_meta"),
        )
    )
    app.include_router(
        create_rankings_long_tail_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            page_slice=_dep("_page_slice"),
            read_surface_meta=_dep("_read_surface_meta"),
            reject_body_idempotency_key=_dep("_reject_body_idempotency_key"),
            resolve_final_idempotency_key=_dep("_resolve_final_idempotency_key"),
            capital_bff_action_command=_dep("_capital_bff_action_command"),
            object_type=ObjectType,
            command_type=CommandType,
        )
    )
    app.include_router(
        create_performance_attribution_router(
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            bff_me_tenant_payload=_dep("_bff_me_tenant_payload"),
            pm12_performance_attribution_response=_dep("_pm12_performance_attribution_response"),
            attribution_dimensions=_dep("_PM12_ATTRIBUTION_DIMENSIONS"),
        )
    )

    # 25: Strategies
    from ..strategies.router import create_strategies_router
    app.include_router(
        create_strategies_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            page_slice=_dep("_page_slice"),
            read_surface_meta=_dep("_read_surface_meta"),
            reject_body_idempotency_key=_dep("_reject_body_idempotency_key"),
            resolve_final_idempotency_key=_dep("_resolve_final_idempotency_key"),
            stable_json_hash=_dep("_stable_json_hash"),
            request_dry_run_requested=_dep("_request_dry_run_requested"),
            dry_run_success_response=_dep("_dry_run_success_response"),
            normalize_lifecycle_state=_dep("_normalize_lifecycle_state"),
            normalize_risk_level=_dep("_normalize_risk_level"),
            strategy_persona_idempotency_check=_dep("_strategy_persona_idempotency_check"),
            strategy_persona_idempotency_store=_dep("_STRATEGY_PERSONA_BFF_IDEMPOTENCY"),
            strategy_seed_replication_idempotency_store=_dep("_STRATEGY_SEED_REPLICATION_BFF_IDEMPOTENCY"),
            strategy_seed_review_idempotency_store=_dep("_STRATEGY_SEED_REVIEW_BFF_IDEMPOTENCY"),
            list_governance_audit_events=_dep("_list_governance_audit_events"),
            ooda_packet_list_payload=_dep("_ooda_packet_list_payload"),
            require_ooda_packet_routes_enabled=_dep("_require_ooda_packet_routes_enabled"),
            bff_me_tenant_payload=_dep("_bff_me_tenant_payload"),
            list_persona_records=_dep("_list_persona_records"),
            persona_directory_snapshot=_dep("_get_persona_directory_snapshot"),
            persona_record_projected_state=_dep("_persona_record_projected_state"),
            persona_operational_states=_dep("_PERSONA_OPERATIONAL_LIFECYCLE_STATES"),
            list_strategy_summaries=_dep("_list_strategy_summaries"),
            strategy_write_owner=lambda: _dep("strategy_write_owner"),
        )
    )

    # 26: Incidents
    from ..incidents.router import create_incident_router
    app.include_router(
        create_incident_router(
            read_surface=app_deps.read_surface,
            command_store=app_deps.command_store,
            durable_writer=getattr(app_deps.read_surface, "lifecycle_telemetry_governance", None),
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            page_slice=_dep("_page_slice"),
            snapshot_meta=_dep("_snapshot_meta"),
            dataset_surface_status=_dep("_dataset_surface_status"),
            meta_staleness=_dep("_meta_staleness"),
            surface_degradation_reason=_dep("_surface_degradation_reason"),
            read_surface_meta=_dep("_read_surface_meta"),
            raise_if_read_surface_unavailable=_dep("_raise_if_read_surface_unavailable"),
            resolve_final_idempotency_key=_dep("_resolve_final_idempotency_key"),
            reject_body_idempotency_key=_dep("_reject_body_idempotency_key"),
            submit_action_command=_dep("_gov_bff_action_command"),
            submit_sem_command=command_adapter_service.sem_command_response,
            handle_sse_stream=_dep("_handle_sse_stream"),
            run_management_read=_dep("run_management_read"),
            request_dry_run_requested=_dep("_request_dry_run_requested"),
            dry_run_success_response=_dep("_dry_run_success_response"),
            build_operator_alerts_payload=lambda s, **kwargs: _dep("_build_operator_alerts_payload")(s, **kwargs),
            list_governance_audit_events=_dep("_list_governance_audit_events"),
            incident_events=_dep("_incident_events"),
            incident_subscribers=_dep("_incident_subscribers"),
        )
    )

    # 27: Auth
    from ..auth.router import create_auth_router
    from ..auth.service import AuthFacadeService, ProviderReadinessCache
    from ..auth.handlers import create_auth_dependencies, create_auth_handlers

    auth_deps = _dep(
        "auth_deps",
        lambda: create_auth_dependencies(
            bff_error=_dep("_bff_error"),
            dev_login_forbidden_environment=_dep("_dev_login_forbidden_environment"),
            dev_login_identity_registry=_dep("_dev_login_identity_registry"),
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            raise_if_session_logged_out=_dep("_raise_if_session_logged_out"),
            session_lifecycle_store=_dep("session_lifecycle_store"),
            bff_me_tenant_payload=_dep("_bff_me_tenant_payload"),
            capabilities_for_identity=_dep("_capabilities_for_identity"),
            bff_auth_stub_enabled=_dep("_bff_auth_stub_enabled"),
            bff_auth_mode=_dep("_bff_auth_mode"),
            bff_source_commit=_dep("_bff_source_commit"),
            write_roles=frozenset(_dep("_WRITE_ROLES")),
            utc_now=_dep("utc_now"),
        ),
    )
    auth_handlers = _dep(
        "auth_handlers",
        lambda: create_auth_handlers(dependencies=auth_deps),
    )
    auth_facade_service = _dep(
        "auth_facade_service",
        lambda: AuthFacadeService(
            local_readiness=auth_handlers["bff_auth_readiness"],
            handlers=auth_handlers,
            provider_readiness_cache=_dep("provider_readiness_cache"),
        ),
    )
    app.include_router(
        create_auth_router(
            service=auth_facade_service,
            browser_origin_allowed=_dep("_cors_origin_allowed"),
        )
    )

    # 28-30: Settings, Assistant management, Core
    app.include_router(
        create_settings_router(
            settings_store=_dep("settings_store"),
            extract_identity=_dep("_extract_identity"),
            require_admin_mfa=_dep("_require_admin_mfa"),
            redact_evidence_refs=_dep("redact_evidence_refs"),
            capabilities_for_identity=_dep("_capabilities_for_identity"),
        )
    )
    core_handlers = _dep(
        "_core_handlers",
        lambda: {
            "bff_management_nl_ask": _dep("bff_management_nl_ask"),
            "bff_management_nl_ask_stream": _dep("bff_management_nl_ask_stream"),
            "bff_management_ai_audit": _dep("bff_management_ai_audit"),
            "bff_assistant_provider_usage_summary": _dep("bff_assistant_provider_usage_summary", lambda: _assistant_provider_usage_summary),
            "bff_management_ai_conversations": _dep("bff_management_ai_conversations"),
            "bff_management_ai_conversation": _dep("bff_management_ai_conversation"),
            "bff_management_ai_attachment": _dep("bff_management_ai_attachment"),
            "bff_management_readiness_ep5": _dep("bff_management_readiness_ep5"),
            "bff_management_readiness_broker_live": _dep("bff_management_readiness_broker_live"),
            "bff_management_readiness_capital_binding_live": _dep("bff_management_readiness_capital_binding_live"),
            "bff_management_readiness_bff_ha": _dep("bff_management_readiness_bff_ha"),
            "bff_management_readiness_strict_publish": _dep("bff_management_readiness_strict_publish"),
            "bff_types_compat": _dep("bff_types_compat"),
            "sem_bff_version": _dep("sem_bff_version", lambda: sem_bff_version),
            "sem_bff_health_alias": _dep("sem_bff_health_alias"),
            "sem_bff_readiness_alias": _dep("sem_bff_readiness_alias"),
            "sem_bff_capabilities": _dep("sem_bff_capabilities", lambda: sem_bff_capabilities),
        },
    )
    app.include_router(create_assistant_management_router(core_handlers))
    app.include_router(create_core_router(core_handlers))

    # 31: Personas
    from ..personas.router import create_personas_router
    app.include_router(
        create_personas_router(
            service=persona_service,
            extract_identity_fn=_dep("_extract_identity"),
            require_read_role_fn=_dep("_require_read_role"),
            require_operator_role_fn=_dep("_require_operator_role"),
            bff_error_fn=_dep("_bff_error"),
            utc_now_fn=_dep("utc_now"),
            page_slice_fn=_dep("_page_slice"),
            snapshot_meta_fn=_dep("_snapshot_meta"),
            dataset_surface_status_fn=_dep("_dataset_surface_status"),
            raise_if_read_surface_unavailable_fn=_dep("_raise_if_read_surface_unavailable"),
            reject_body_idempotency_key_fn=_dep("_reject_body_idempotency_key"),
            resolve_final_idempotency_key_fn=_dep("_resolve_final_idempotency_key"),
        )
    )

    # 32: Capital
    from ..capital.router import create_capital_router
    from ..command_adapters.capital_adapter import CapitalOwnerWriter
    capital_owner_writer = CapitalOwnerWriter()
    app.include_router(
        create_capital_router(
            read_surface=app_deps.read_surface,
            get_capital_authority=lambda: capital_owner_writer,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            utc_now=_dep("utc_now"),
            page_slice=_dep("_page_slice"),
            snapshot_meta=_dep("_snapshot_meta"),
            dataset_surface_status=_dep("_dataset_surface_status"),
            bff_error=_dep("_bff_error"),
        )
    )

    # 33: Governance
    from ..governance.router import create_governance_router
    app.include_router(
        create_governance_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            bff_error=_dep("_bff_error"),
            utc_now=_dep("utc_now"),
            page_slice_fn=_dep("_page_slice"),
            snapshot_meta=_dep("_snapshot_meta"),
            dataset_surface_status=_dep("_dataset_surface_status"),
            read_surface_meta=_dep("_read_surface_meta"),
            meta_staleness=_dep("_meta_staleness"),
            redact_evidence_refs=_dep("redact_evidence_refs"),
            capabilities_for_identity=_dep("_capabilities_for_identity"),
            read_surface_state=_dep("_read_surface_state"),
            submit_action=getattr(command_adapter_service, "submit_governance_action", _dep("_submit_final_command_admission")),
            publish_event=lambda event_type, data: _dep("_publish_event")(
                sse_buffers.get("audit") if isinstance(sse_buffers, dict) else [],
                sse_subscribers.get("audit") if isinstance(sse_subscribers, dict) else set(),
                event_type,
                data,
            ),
            reject_body_idempotency_key=_dep("_reject_body_idempotency_key"),
        )
    )

    # 34: Postmortems
    from ..postmortems.router import create_postmortem_router
    app.include_router(
        create_postmortem_router(
            read_surface=app_deps.read_surface,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            bff_error=_dep("_bff_error"),
            meta_staleness=_dep("_meta_staleness"),
        )
    )

    # 35: Control loops
    from ..control_loops.router import create_control_loops_router
    control_loops_router = create_control_loops_router(
        read_surface=app_deps.read_surface,
        loop_truth_adapter=_dep("loop_truth"),
        downstream_health_monitor=_dep("downstream_health_monitor"),
        submit_sem_command=command_adapter_service.sem_command_response,
        reject_body_idempotency_key=_dep("_reject_body_idempotency_key"),
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        require_operator_role=_dep("_require_operator_role"),
        bff_error=_dep("_bff_error"),
        utc_now_fn=_dep("utc_now"),
        redact_evidence_refs=_dep("redact_evidence_refs"),
        capabilities_for_identity=_dep("_capabilities_for_identity"),
    )
    app.include_router(control_loops_router)

    # 36: Tools integrations
    from ..tools_integrations.router import create_integrations_router
    from ..openclaw_ops_client import OpenClawOpsClient
    openclaw_client = _dep("openclaw_client", lambda: OpenClawOpsClient())
    app.include_router(
        create_integrations_router(
            read_surface=app_deps.read_surface,
            openclaw_client=openclaw_client,
            extract_identity=_dep("_extract_identity"),
            require_read_role=_dep("_require_read_role"),
            require_operator_role=_dep("_require_operator_role"),
            require_mcp_tool_write_role=_dep("_require_operator_role"),
            require_openclaw_command_role=_dep("_require_operator_role"),
            bff_error=_dep("_bff_error"),
            utc_now_fn=_dep("utc_now"),
            page_slice_fn=_dep("_page_slice"),
            snapshot_meta=_dep("_snapshot_meta"),
            read_surface_meta=_dep("_read_surface_meta"),
            submit_command=_dep("_submit_final_command_admission"),
            dry_run_resolver=_dep("_truthy_header"),
            dry_run_context=_dep("_REQUEST_DRY_RUN_CONTEXT"),
        )
    )

    # 37: Agora. Select once at composition; never silently build a different
    # local writer if the configured authority is absent or unreachable.
    from ..agora.router import (
        _UNSET_DECISION_LOCK_OWNER,
        _UNSET_PLUGIN_RECORD_STORE,
        create_agora_router,
    )
    from ..models import ErrorCode
    journal_owner = app_deps.decision_journal_write_owner
    if "decision_lock_owner" in dependencies:
        _agora_owner_dep = dependencies["decision_lock_owner"]
    elif "agora_owner" in dependencies:
        _agora_owner_dep = dependencies["agora_owner"]
    else:
        _agora_owner_dep = _UNSET_DECISION_LOCK_OWNER
    _agora_plugin_record_store_dep = (
        dependencies["plugin_record_store"]
        if "plugin_record_store" in dependencies
        else _UNSET_PLUGIN_RECORD_STORE
    )
    _agora_trading_room_store_dep = dependencies.get("trading_room_store")

    def get_journal_write_owner() -> Any:
        if journal_owner is None or not journal_owner.is_storage_healthy:
            raise _dep("_bff_error")(
                503, ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Decision Journal storage is unavailable",
                "The configured durable journal authority is not ready",
                precondition_failed="decision_journal_storage",
            )
        return journal_owner

    from ..agora.trading_room.library_entitlement import make_governed_library_entitlement_provider

    def _library_known_sources() -> Any:
        from ..agora.widget_registry import REGISTRY_RELEASE_FILES, load_registry
        sources: set = set()
        for version in REGISTRY_RELEASE_FILES:
            entries, _checksum = load_registry(version)
            sources.update(s for e in entries.values() for s in (e.get("allowed_data_sources") or []))
        return sources

    def _factor_owner(name: str) -> Any:
        # Governed Factor owners are injected explicitly (dependencies or main module);
        # never resolved through the default/fallback chain, so absence fails closed
        # (adapter reports unavailable) and no synthetic data is ever substituted.
        val = dependencies.get(name)
        if val is None and main_mod is not None:
            val = getattr(main_mod, name, None)
        return val if callable(val) else None

    _default_ent_check, _default_ent_scope = make_default_factor_entitlement()
    # Explicit injection (tests/overrides) wins; otherwise real governed owner callbacks
    # that fail closed. No synthetic fallback anywhere.
    _factor_rule_lookup = _factor_owner("factor_rule_lookup") or make_default_factor_rule_lookup()
    _factor_dataset_reader = _factor_owner("factor_dataset_reader") or make_default_factor_dataset_reader()
    _factor_ent_check = _factor_owner("factor_entitlement_check") or _default_ent_check
    _factor_ent_scope = _factor_owner("factor_entitlement_scope") or _default_ent_scope

    agora_router = create_agora_router(
        factor_rule_lookup=_factor_rule_lookup,
        factor_dataset_reader=_factor_dataset_reader,
        factor_entitlement_check=_factor_ent_check,
        factor_entitlement_scope=_factor_ent_scope,
        factor_dataset_metadata=_factor_owner("factor_dataset_metadata"),
        library_entitlement_provider=make_governed_library_entitlement_provider(_library_known_sources),
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        require_write_role=_dep("_require_operator_role"),
        require_operator_role=_dep("_require_operator_role"),
        require_journal_write_role=_dep("_require_journal_write_role"),
        bff_error=_dep("_bff_error"),
        utc_now=_dep("utc_now"),
        read_surface=app_deps.read_surface,
        get_audit_store=lambda: _dep("agora_audit_store"),
        command_store=app_deps.command_store,
        persona_write_owner=app_deps.persona_write_owner,
        get_trade_journey_store=app_deps.read_surface.trade_journey_projection_reader,
        sync_servant_agent=lambda p: _dep("_ensure_agora_servant_openclaw_agent", lambda: lambda p_: {})(dict(p)),
        canonical_context_ref_resolver=_dep("_resolve_agora_interaction_context_ref"),
        decision_lock_owner=_agora_owner_dep,
        trading_room_store=_agora_trading_room_store_dep,
        plugin_record_store=_agora_plugin_record_store_dep,
        idempotency_store=_dep("_AGORA_CORE_BFF_IDEMPOTENCY"),
        sse_buffers=sse_buffers,
        sse_subscribers=sse_subscribers,
        assistant_ask_enabled=_dep("_assistant_ask_enabled"),
        assistant_build_context_pack=_dep("_assistant_build_context_pack"),
        get_assistant_session_store=lambda: asst_session_store,
        get_assistant_transcript_store=lambda: asst_transcript_store,
        openclaw_ops_client_factory=lambda: _dep("OpenClawOpsClient", lambda: OpenClawOpsClient)(),
        handle_sse_stream=_dep("_handle_sse_stream"),
        publish_event_fn=_dep("_publish_event"),
        get_journal_write_owner=get_journal_write_owner,
    )
    app.include_router(agora_router)
    mount_agora_review_routers(
        app, extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        require_write_role=_dep("_require_operator_role"), utc_now=_dep("utc_now"),
    )

    from ..agora.persona_lab.router import create_persona_lab_router
    app.include_router(create_persona_lab_router(
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        require_write_role=_dep("_require_operator_role"),
        bff_error=_dep("_bff_error"),
        utc_now=_dep("utc_now"),
    ))

    # 38: Meetings
    from ..meetings.router import create_meetings_router
    meetings_router = create_meetings_router(
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        require_operator_role=_dep("_require_operator_role"),
        bff_error=_dep("_bff_error"),
        utc_now=_dep("utc_now"),
    )
    app.include_router(meetings_router)

    # 39: Attribution (outliers, records, shadow comparisons; forward-only)
    from ..attribution.router import create_attribution_router

    def _resolve_agora_decision_lock_owner() -> Any:
        return getattr(agora_router, "decision_lock_owner", None)

    def _read_agora_lock(decision_id, tenant_id, user_id, roles):
        owner = _resolve_agora_decision_lock_owner()
        if owner is None or not hasattr(owner, "get_decision_lock_for_event"):
            raise RuntimeError("agora_owner_unconfigured")
        return owner.get_decision_lock_for_event(
            decision_id, tenant_id=tenant_id, user_id=user_id, actor_roles=roles
        )

    attribution_router = create_attribution_router(
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        require_operator_role=_dep("_require_operator_role"),
        bff_error=_dep("_bff_error"),
        utc_now=_dep("utc_now"),
        lock_reader=_read_agora_lock,
    )
    app.include_router(attribution_router)

    # Attach shared instances onto app.state
    app.state.events_router = events_router
    app.state.deployment_router = deployment_router
    app.state.agora_router = agora_router
    app.state.decision_journal_write_owner = journal_owner
    app.state.runtime_router = runtime_router
    app.state.interaction_lifecycle = agora_router.interaction_lifecycle
    app.state.workshop_store = agora_router.workshop_store
    app.state.proposal_store = agora_router.proposal_store
    app.state.trading_room_store = getattr(agora_router, "trading_room_store", None)
    app.state.plugin_record_store = getattr(agora_router, "plugin_record_store", None)
    app.state.decision_lock_owner = getattr(agora_router, "decision_lock_owner", None)
    app.state.research_store = getattr(agora_router, "research_store", None)
    app.state.dataset_store = getattr(agora_router, "dataset_store", None)
    from ..agora.evidence.router import create_human_evidence_router
    from ..agora.evidence.worker import install_evidence_worker
    app.include_router(create_human_evidence_router(
        dataset_store=app.state.dataset_store,
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        require_write_role=_dep("_require_operator_role"),
        utc_now=_dep("utc_now"),
    ))
    install_evidence_worker(app, app.state.dataset_store)
    from ..agora.platform_source_router import create_platform_source_router
    platform_source_router = create_platform_source_router(
        agora_owner=_resolve_agora_decision_lock_owner,
        dataset_store=app.state.dataset_store,
        journal_write_owner=journal_owner,
        extract_identity=_dep("_extract_identity"),
        require_read_role=_dep("_require_read_role"),
        bff_error=_dep("_bff_error"),
        utc_now=_dep("utc_now"),
    )
    app.include_router(platform_source_router)
    app.state.agora_platform_source_router = platform_source_router
    app.state.assistant_session_store = asst_session_store
    app.state.assistant_transcript_store = asst_transcript_store
    app.state.assistant_control_mode_store = asst_control_mode_store
    app.state.control_loops_router = control_loops_router
    app.state.control_loops_service = getattr(control_loops_router, "control_loops_service", None)
    from ..assistant.management_service import (
        set_assistant_control_mode_store,
        set_control_loops_service,
    )
    set_assistant_control_mode_store(asst_control_mode_store)
    set_control_loops_service(app.state.control_loops_service)
    app.state.source_management_client = src_mgmt_client
    app.state.persona_service = persona_service
    app.state.command_adapter_service = command_adapter_service
    app.state.command_store = app_deps.command_store
    from ..command_adapters.service import process_command as _process_cmd_fn
    app.state.process_command = _dep("process_command", lambda: _process_cmd_fn)
    app.state.auth_deps = auth_deps
    app.state.auth_handlers = auth_handlers
    app.state.auth_facade_service = auth_facade_service
    app.state.core_handlers = core_handlers


def mount_agora_review_routers(app: FastAPI, *, extract_identity, require_read_role, require_write_role, utc_now):
    """Production mounting entry point shared by assembly and owner HTTP tests."""
    from ..agora.committee.router import create_committee_router
    from ..agora.memory_review.router import create_memory_review_router

    for router_factory in (create_committee_router, create_memory_review_router):
        app.include_router(router_factory(
            extract_identity=extract_identity, require_read_role=require_read_role,
            require_write_role=require_write_role, utc_now=utc_now,
        ))


def compose_bff_app(
    app: Optional[FastAPI] = None,
    *,
    app_deps: Optional[Any] = None,
    lifespan: Optional[Any] = None,
    dev_login_enabled: Optional[Callable[[], bool]] = None,
    origin_allowed: Optional[Callable[[Optional[str]], bool]] = None,
    validate_session: Optional[Callable[[str], Any]] = None,
    title: str = "Pantheon Operator BFF",
    version: str = "0.2.0",
    dependency_resolver: Optional[Callable[[str, Any], Any]] = None,
    **dependencies: Any,
) -> FastAPI:
    """Compose and return the fully assembled Operator BFF FastAPI application.

    This composer makes full application composition callable without importing
    ``main.py`` (AC3). If ``app`` is not provided, an application is constructed
    via ``build_bff_app``, core routes and health routes are registered, and all
    37 domain routers are mounted.
    """
    if lifespan is None:
        from .lifespan import create_lifespan
        provider_readiness_cache = dependencies.get("provider_readiness_cache")
        if provider_readiness_cache is None:
            from ..auth.service import ProviderReadinessCache
            provider_readiness_cache = ProviderReadinessCache()
        lifespan = create_lifespan(provider_readiness_cache)

    if app is None:
        app = build_bff_app(
            lifespan=lifespan,
            dev_login_enabled=dev_login_enabled,
            origin_allowed=origin_allowed,
            validate_session=validate_session,
            title=title,
            version=version,
        )

    if not any(getattr(r, "path", None) == "/livez" for r in app.routes):
        try:
            from services.foundation.health import register_fastapi_health_routes
            register_fastapi_health_routes(
                app,
                "operator-bff",
                dependencies=dependencies.get("bff_readiness_dependencies"),
                details=lambda: {"version": version, "data_dir": os.getenv("BFF_DATA_DIR", "/tmp/pantheon/bff")},
            )
        except Exception:
            pass

    if app_deps is None:
        from ..bootstrap.dependencies import AppDependencies
        app_deps = AppDependencies.create_default()

    from .owner_reads import OwnerReadContextMiddleware
    from starlette.middleware import Middleware
    # Read the bearer header after the browser-session middleware validates cookies.
    app.user_middleware.append(Middleware(OwnerReadContextMiddleware))
    mount_bff_routers(app, app_deps=app_deps, dependency_resolver=dependency_resolver, **dependencies)

    try:
        _ = app.openapi()
    except Exception:
        pass

    return app


def get_canonical_bff_route_set(
    app: Optional[FastAPI] = None,
    dependency_resolver: Optional[Callable[[str, Any], Any]] = None,
) -> set[tuple[str, str]]:
    """Extract canonical (method, path) route set for Operator BFF.

    Enables testing route coverage and parity without importing main.py.
    """
    if app is None:
        app = compose_bff_app(dependency_resolver=dependency_resolver)

    routes: set[tuple[str, str]] = set()
    for r in app.routes:
        if hasattr(r, "methods") and hasattr(r, "path"):
            for m in r.methods:
                if m != "HEAD":
                    routes.add((m, r.path))
        elif hasattr(r, "routes"):
            for sub in r.routes:
                if hasattr(sub, "methods") and hasattr(sub, "path"):
                    for m in sub.methods:
                        if m != "HEAD":
                            routes.add((m, sub.path))
        elif hasattr(r, "original_router"):
            for sub in r.original_router.routes:
                if hasattr(sub, "methods") and hasattr(sub, "path"):
                    for m in sub.methods:
                        if m != "HEAD":
                            routes.add((m, sub.path))
    return routes


def assert_main_reexport_parity(
    symbol_name: str,
    expected_module: str,
    expected_symbol: Optional[str] = None,
) -> None:
    """Verify that main.py re-exports symbol_name from expected_module without importing main.py.

    If main.py is already loaded in sys.modules, verifies runtime identity.
    Otherwise, parses main.py AST to verify that symbol_name is imported from
    expected_module (or assigned from expected_symbol/module).
    """
    import ast
    import sys
    from pathlib import Path

    target_symbol = expected_symbol or symbol_name

    # 1. If main is already loaded, check object identity
    bff_main = sys.modules.get("services.control_plane.bff.main") or sys.modules.get("main")
    if bff_main is not None and hasattr(bff_main, symbol_name):
        main_val = getattr(bff_main, symbol_name)
        exp_mod = sys.modules.get(expected_module)
        if exp_mod is None:
            import importlib
            exp_mod = importlib.import_module(expected_module)
        exp_val = getattr(exp_mod, target_symbol)
        assert main_val is exp_val, (
            f"Symbol {symbol_name} on main does not match {expected_module}.{target_symbol}"
        )
        return

    # 2. Otherwise, verify via static AST parse of main.py
    main_path = Path(__file__).resolve().parent.parent / "main.py"
    if not main_path.exists():
        raise FileNotFoundError(f"Cannot find main.py at {main_path}")

    tree = ast.parse(main_path.read_text(encoding="utf-8"), filename=str(main_path))

    mod_short = expected_module.split("bff.")[-1] if "bff." in expected_module else expected_module
    mod_relative = f".{mod_short}"

    found = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if (
                mod == expected_module
                or mod == mod_short
                or mod == mod_relative
                or (mod.startswith(".") and expected_module.endswith(mod.lstrip(".")))
            ):
                for alias in node.names:
                    bound_name = alias.asname or alias.name
                    if bound_name == symbol_name and alias.name == target_symbol:
                        found = True
                        break
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == symbol_name:
                    found = True
                    break
        if found:
            break

    assert found, (
        f"Symbol {symbol_name!r} not found as re-export from {expected_module!r} in main.py AST"
    )


# ---- Default governed Factor owner callbacks (fail-closed, no synthetic fallback) ----
# rule lookup -> Registry owner /api/registry/entries/{id} (alpha_template metadata) as the caller;
# entitlement -> verified login and current issuer grants; dataset -> dated Source daily bars.
from typing import Any as _Any, Callable as _Callable, Dict as _Dict, Optional as _Optional
from urllib.parse import urlencode as _urlencode


def _owner_reads() -> _Any:
    from . import owner_reads
    return owner_reads


def make_default_factor_rule_lookup(
    read_entry: _Optional[_Callable[[str, str], _Any]] = None,
) -> _Callable[..., _Optional[_Dict[str, _Any]]]:
    def lookup(*, tenant_id: str, user_id: str, rule_ref: str) -> _Optional[_Dict[str, _Any]]:
        if not tenant_id or not user_id or not rule_ref:
            return None
        reader = read_entry or _owner_reads().read_registry_entry
        entry = reader(rule_ref, tenant_id)
        if not isinstance(entry, dict) or not entry:
            return None
        tpl = (entry.get("metadata") or {}).get("alpha_template")
        if (not isinstance(tpl, dict) or "expression" not in tpl
                or not isinstance(tpl.get("inputs"), list) or not tpl["inputs"]):
            return None
        version = entry.get("version")
        if not isinstance(version, str) or not version.strip():
            return None
        return {
            "rule_version": version,
            "expression": tpl["expression"],
            "inputs": tpl["inputs"],
            "parameters": dict(tpl.get("parameters") or {}),
        }

    return lookup


# The built-in Registry AlphaTemplates name the daily OHLCV projection
# tw_price_volume. A saved rule must match the requested catalogue id exactly.
_DAILY_FACTOR_DATASETS = ("tw_price_daily", "tw_price_volume")


def make_default_factor_entitlement() -> tuple[_Callable[..., _Any], _Callable[..., _Any]]:
    from ..agora.trading_data.factor_providers import factor_identity
    from ..agora.trading_room.library_entitlement import claimed_data_sources
    from ..auth.policy import dev_login_forbidden_environment, dev_login_identity_registry

    def check(*, tenant_id: str, user_id: str, dataset_ref: str) -> _Any:
        identity = factor_identity.get()
        if (dataset_ref not in _DAILY_FACTOR_DATASETS or not tenant_id or not user_id
                or getattr(identity, "token_kind", None) not in ("jwt", "cookie")):
            return False
        claims = identity.claims
        # A signed token alone cannot tell us whether the issuer has withdrawn
        # the grant. Only dev-login currently exposes its live source grants.
        if (claims.get("token_use") != "pantheon-bff-dev-login" or dev_login_forbidden_environment()
                or not claims.get("jti") or claims.get("sub") != user_id or claims.get("tenant_id") != tenant_id):
            return False
        profile = dev_login_identity_registry().get(claims.get("identity"))
        if (not profile or profile["subject"] != user_id or profile["tenant_id"] != tenant_id
                or profile["client_id"] != claims.get("client_id")):
            return False
        issued = claimed_data_sources(identity)
        current = profile["data_sources"]
        required = {"agora.factor.series", "market.ohlcv"}
        if not required.issubset(issued) or not required.issubset(current):
            return False
        # The existing scope hash versions the actual grant contents, including
        # changes under an already-issued token. Never hash profile credentials.
        return {"entitled": True, "issued": sorted(issued), "current": current,
                "issuer": claims.get("iss"), "client": profile["client_id"], "issuance": claims["jti"]}

    def scope(*, tenant_id: str, user_id: str, dataset_ref: str) -> _Any:
        from services.registry import factor_rule as fr
        return [(d.field, d.min_availability_lag, d.availability_lag_unit)
                for d in fr.list_feature_definitions() if d.dataset == dataset_ref]

    return check, scope


def make_default_factor_dataset_reader(
    fetch_json: _Optional[_Callable[[str], _Any]] = None,
) -> _Callable[..., _Optional[_Dict[str, _Any]]]:
    from urllib.error import HTTPError
    from services.registry import factor_rule as fr

    def reader(*, tenant_id: str, user_id: str, dataset_ref: str, instrument: str,
               frequency: str, start: str, end: str, cutoff: str, warmup_bars: int,
               limit: int, rule_inputs: _Any = None) -> _Optional[_Dict[str, _Any]]:
        if (not tenant_id or not user_id or not instrument.strip() or len(instrument) > 64
                or dataset_ref not in _DAILY_FACTOR_DATASETS or frequency != "1d"):
            return None
        # The existing Source window bound includes history. Reject overflow
        # instead of returning a truncated window as a complete result.
        query = {"dataset_ref": dataset_ref, "symbol": instrument, "frequency": frequency,
                 "start": start, "end": end, "cutoff": cutoff, "warmup_bars": warmup_bars,
                 "limit": min(limit, 504)}
        if not 0 <= warmup_bars < query["limit"]:
            return {"unavailable_reason": "WINDOW_TOO_LARGE"}
        if not rule_inputs:
            return {"unavailable_reason": "PIT_METADATA_REQUIRED"}
        policies = {}
        for item in rule_inputs:
            name, field, lag = item["name"], item["field"], item["availability_lag_days"]
            definition = fr.get_feature_definition(dataset_ref, field)
            if (item["dataset"] != dataset_ref or field not in ("open", "high", "low", "close", "volume")
                    or definition is None or name in policies):
                return None
            if type(lag) is not int or lag < definition.min_availability_lag_days:
                return {"unavailable_reason": "PIT_VIOLATION"}
            policies[name] = {"dataset": dataset_ref, "field": field, "availability_lag_days": lag}
        path = "/api/source-ingest/history/daily-bars?" + _urlencode(query)
        try:
            if fetch_json is not None:
                body = fetch_json(path)
            else:
                orr = _owner_reads()
                auth = orr.authorization.get()
                if not auth:
                    return None
                base = orr.get_base_url("PANTHEON_SOURCE_INGEST_API_URL", "PANTHEON_SOURCE_INGEST_URL")
                body = orr.http_request_json(base + path, auth_token=auth.removeprefix("Bearer "),
                                             tenant_id=tenant_id, timeout=2.0)
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise PermissionError(dataset_ref) from exc
            if exc.code == 422:
                return {"unavailable_reason": "WINDOW_TOO_LARGE"}
            raise
        if (not isinstance(body, dict) or body.get("schema_version") != "daily_bars.window.v1"
                or body.get("query") != query):
            return None
        if body.get("reason") == "pit_metadata_required":
            return {"unavailable_reason": "PIT_METADATA_REQUIRED"}
        if body.get("reason") == "history_insufficient":
            return {"unavailable_reason": "INSUFFICIENT_HISTORY"}
        bars = body.get("bars")
        if body.get("reason") or not isinstance(bars, list) or len(bars) > query["limit"]:
            return None
        if not bars:
            return {"unavailable_reason": "DATA_MISSING"}
        keys = ("dataset_version", "calendar_id", "calendar_version", "pit_policy_version", "unit", "adjustment")
        if any(not isinstance(body.get(k), str) or not body[k].strip() for k in keys):
            return None
        return {
            **{k: body[k] for k in keys},
            "timestamps": [bar["event_time"] for bar in bars],
            "available_at": [bar["available_time"] for bar in bars],
            "inputs": {name: [bar[policy["field"]] for bar in bars] for name, policy in policies.items()},
            "input_lags": policies,
            "as_of": cutoff,
        }

    return reader
