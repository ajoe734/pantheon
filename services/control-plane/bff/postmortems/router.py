"""Postmortem domain canonical router.

OPGAP-BE-POSTMORTEM-ROUTER-V2-20260830 moves the two postmortem read
decorators behind a dedicated domain factory while preserving the existing
``/api/v1/postmortems`` list/detail contracts.  ``main.py`` assembly is owned
by the later BFF assembly task, so this module has no dependency on main.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from services.control_plane.bff.command_adapters.base import ActionUnavailableError, bound_tenant
from services.control_plane.bff.models import ErrorCode
from services.control_plane.bff.ports.lifecycle_telemetry_governance import (
    PostmortemsUnavailableError,
    PostmortemTransitionRejected,
)

from .service import PostmortemService


class PostmortemStatusBody(BaseModel):
    """Only the target status; actor and tenant always come from the credential."""

    model_config = ConfigDict(extra="forbid")

    status: str


# Who may ask the owner for a status change. It mirrors the owner's submit roles and
# applies to this route only; the owner still decides which step each role may take.
_STATUS_ROLES = frozenset({
    "operator", "service", "approver", "admin",
    "governance_reviewer", "risk_owner", "governance_committee",
})


_REJECTED_CODES = {
    400: ErrorCode.VALIDATION_FAILED,
    401: ErrorCode.AUTH_REQUIRED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.RESOURCE_NOT_FOUND,
    409: ErrorCode.OPERATION_NOT_ALLOWED,
    422: ErrorCode.VALIDATION_FAILED,
}


def _default_extract_identity(authorization: Optional[str] = None) -> Any:
    class Identity:
        roles = {"viewer"}

    return Identity()


def _default_require_read_role(identity: Any) -> None:
    return None


def _default_bff_error(
    status_code: int,
    code: Any,
    message: str,
    reason: str,
    **kwargs: Any,
) -> HTTPException:
    code_value = code.value if hasattr(code, "value") else str(code)
    return HTTPException(
        status_code=status_code,
        detail={
            "code": code_value,
            "message": message,
            "reason": reason,
            **kwargs,
        },
    )


def create_postmortem_router(
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable[[], Any]] = None,
    extract_identity: Optional[Callable[[Optional[str]], Any]] = None,
    require_read_role: Optional[Callable[[Any], None]] = None,
    bff_error: Optional[Callable[..., Exception]] = None,
    meta_staleness: Optional[Callable[[], Any]] = None,
    postmortem_service: Optional[PostmortemService] = None,
) -> APIRouter:
    """Build the canonical Postmortem router: two reads and the status change."""

    router = APIRouter()
    _get_store = (
        (lambda: read_surface() if callable(read_surface) else read_surface)
        if read_surface is not None
        else (get_read_store or (lambda: getattr(postmortem_service, "read_store", None)))
    )
    _extract_identity = extract_identity or _default_extract_identity
    _require_read_role = require_read_role or _default_require_read_role
    _bff_error = bff_error or _default_bff_error
    _meta_staleness = meta_staleness or (lambda: None)

    def _get_service() -> PostmortemService:
        if postmortem_service is not None:
            return postmortem_service
        return PostmortemService(_get_store())

    @router.get("/api/v1/postmortems")
    def list_postmortems(
        time_range: Optional[str] = None,
        status: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        page_token: Optional[str] = Query(default=None),
        include_infrastructure: bool = Query(default=False),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """IN-03: Postmortem List."""

        identity = _extract_identity(authorization)
        _require_read_role(identity)

        svc = _get_service()
        try:
            page = svc.list_postmortems_page(
                time_range=time_range,
                status=status,
                q=q,
                page_size=page_size,
                page_token=page_token,
                include_infrastructure=include_infrastructure,
            )
        except PostmortemsUnavailableError:
            page = {}
            surface = {"status": "unavailable", "source": "unavailable"}
        else:
            surface = svc.get_surface_status()
        if surface.get("status") == "unavailable":
            postmortems = []
            total = 0
            hidden_infrastructure_count = None
            next_page_token = None
        else:
            postmortems = list(page.get("items") or [])
            total = int(page.get("total", len(postmortems)))
            next_page_token = page.get("next_page_token")
            # Absent or malformed means unknown (None), never 0 ("nothing hidden").
            raw_hidden = page.get("hidden_infrastructure_count")
            hidden_infrastructure_count = (
                raw_hidden if isinstance(raw_hidden, int) and not isinstance(raw_hidden, bool) and raw_hidden >= 0 else None
            )

        return {
            "data": postmortems,
            "page_info": {
                "total": total,
                "page_size": page_size,
                "next_page_token": next_page_token,
            },
            "meta": {
                "total": total,
                "hidden_infrastructure_count": hidden_infrastructure_count,
                "staleness": _meta_staleness(),
                "surfaces": {
                    "postmortems": surface,
                },
            },
        }

    @router.get("/api/v1/postmortems/{report_id}")
    def get_postmortem(
        report_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """IN-04: Postmortem Detail."""

        identity = _extract_identity(authorization)
        _require_read_role(identity)

        svc = _get_service()
        try:
            postmortem = svc.get_postmortem(report_id)
        except PostmortemsUnavailableError:
            raise _bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Postmortems source unavailable",
                "The postmortems source could not be read, so whether this report exists is unknown",
            )
        if not postmortem:
            raise _bff_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Postmortem report not found",
                f"Postmortem {report_id} does not exist",
            )

        return {
            "data": postmortem,
            "meta": {
                "staleness": _meta_staleness(),
            },
        }

    @router.post("/api/v1/postmortems/{report_id}/status")
    def update_postmortem_status(
        report_id: str,
        body: PostmortemStatusBody,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """IN-05: Postmortem status change, decided by the owner service."""

        identity = _extract_identity(authorization)
        if not _STATUS_ROLES.intersection(identity.roles):
            raise _bff_error(
                403,
                ErrorCode.FORBIDDEN,
                "Postmortem status change requires a lifecycle role",
                f"Caller holds none of the roles {sorted(_STATUS_ROLES)}",
            )
        token = (authorization or "").removeprefix("Bearer ").strip()
        if not token or not (authorization or "").startswith("Bearer "):
            raise _bff_error(401, ErrorCode.AUTH_REQUIRED, "Authentication required", "Missing Bearer token")
        try:
            tenant_id = bound_tenant({}, tenant_id=x_tenant_id, auth_token=token)
        except ActionUnavailableError:
            raise _bff_error(
                403,
                ErrorCode.FORBIDDEN,
                "Tenant not permitted",
                "The requested tenant is not a verified tenant of the caller",
            )

        try:
            postmortem = _get_service().update_postmortem_status(
                report_id, body.status, auth_token=token, tenant_id=tenant_id
            )
        except PostmortemTransitionRejected as exc:
            raise _bff_error(
                exc.status_code,
                _REJECTED_CODES[exc.status_code],
                "Postmortem status not changed",
                exc.detail,
            )
        except PostmortemsUnavailableError:
            raise _bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Postmortem status change not confirmed",
                "The postmortems owner did not confirm the change; read the report before retrying",
            )

        return {
            "data": postmortem,
            "meta": {
                "staleness": _meta_staleness(),
            },
        }

    return router
