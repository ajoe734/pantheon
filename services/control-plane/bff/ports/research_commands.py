"""Typed Research Commands port (ResearchCommandsPort).

Implements the command dispatch seam for the research orchestrator service,
enabling real action execution closure (cancel, retry, and cancellation fencing)
for research orchestrator runs in U10B
(see ``docs/operations/bff-upstream-v2-20260911/decisions/research-jobs.md`` §2–§4).

Mirrors the pattern established in ``ports/job_read.py``:
- standard urllib POST requests with JSON payloads
- base URL resolved from ``PANTHEON_RESEARCH_ORCHESTRATOR_API_URL``
- dependency injection via ``http_post`` callable for test isolation
- distinguished domain error types (Unavailable 503, Conflict 409, NotFound 404)
"""
from __future__ import annotations

import http.client
import logging
import os
import time
import urllib.error
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import quote, urlencode

try:
    from services.control_plane.bff.command_adapters.base import (
        ActionUnavailableError,
        bound_tenant,
    )
    from services.control_plane.bff.core.owner_reads import (
        authorization as owner_authorization,
        management_read_deadline,
        selected_tenant as owner_selected_tenant,
    )
except (ImportError, ValueError):
    from ..command_adapters.base import (
        ActionUnavailableError,
        bound_tenant,
    )
    from ..core.owner_reads import (
        authorization as owner_authorization,
        management_read_deadline,
        selected_tenant as owner_selected_tenant,
    )

log = logging.getLogger(__name__)

_BASE_URL_ENVS: Tuple[str, ...] = (
    "PANTHEON_RESEARCH_ORCHESTRATOR_API_URL",
    "RESEARCH_ORCHESTRATOR_URL",
    "RESEARCH_ORCHESTRATOR_API_URL",
)


class ResearchCommandError(RuntimeError):
    """Base exception for research command failures."""

    def __init__(self, message: str, *, status_code: int = 500, detail: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.detail = detail or message


class ResearchCommandUnavailableError(ResearchCommandError):
    """Raised when research orchestrator service is unconfigured or unreachable (503)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=503)


class ResearchRetryUnconfirmedError(ResearchCommandUnavailableError):
    """The owner may have committed the retry despite a missing reply."""


class ResearchCommandNotFoundError(ResearchCommandError):
    """Raised when the target run or task does not exist (404)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=404)


class ResearchCommandConflictError(ResearchCommandError):
    """Raised when the action conflicts with run lifecycle state (409)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=409)


class ResearchCommandAuthError(ResearchCommandError):
    """Raised when research orchestrator rejects caller authentication or authorization (401/403)."""

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(message, status_code=status_code)


_RETRY_PAGE_LIMIT = 20
_RETRY_READ_DELAYS = (0.0, 0.5, 1.25)
_RETRY_READ_SECONDS = 3.0


def _read_retry_attempt(
    runs_url: str, parent_id: str, headers: Dict[str, str], key: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Confirm one native attempt without resubmitting the mutation."""
    from starlette.exceptions import HTTPException
    from services.control_plane.bff.auth.policy import extract_identity
    from services.control_plane.bff.research.client import default_http_request

    if not isinstance(key, str) or not key.strip():
        return None
    try:
        # The request's on_behalf_of is audit metadata, not the authenticated actor.
        actor = extract_identity(headers["Authorization"]).operator_id
    except HTTPException:
        return None
    tenant = headers["X-Tenant-Id"]
    deadline = time.monotonic() + _RETRY_READ_SECONDS
    outer = management_read_deadline.get()
    if outer is not None:
        deadline = min(deadline, outer)
    if not actor or time.monotonic() >= deadline:
        return None
    token = management_read_deadline.set(deadline)
    try:
        # Detail supplies only the parent lineage. It is not a tenant-filtered
        # endpoint, so require its own tenant stamp before using its task ID.
        status, parent = default_http_request(
            "GET", f"{runs_url}/{quote(parent_id, safe='')}", headers=headers,
        )
        if (
            status != 200 or not isinstance(parent, dict)
            or parent.get("run_id") != parent_id or parent.get("tenant_id") != tenant
        ):
            return None
        task_id = parent.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return None
        root_id = parent.get("root_run_id") or parent_id
        query = urlencode({"task_id": task_id, "limit": _RETRY_PAGE_LIMIT})
        for delay in _RETRY_READ_DELAYS:
            if time.monotonic() + delay >= deadline:
                break
            if delay:
                time.sleep(delay)
            status, page = default_http_request("GET", f"{runs_url}?{query}", headers=headers)
            if status in (502, 503, 504):
                continue
            if (
                time.monotonic() >= deadline or status != 200
                or not isinstance(page, dict) or page.get("tenant_id") != tenant
            ):
                return None
            items = page.get("items")
            if not isinstance(items, list) or len(items) > _RETRY_PAGE_LIMIT:
                return None
            matches = [
                row for row in items if isinstance(row, dict)
                and row.get("tenant_id") == tenant and row.get("task_id") == task_id
                and row.get("parent_run_id") == parent_id and row.get("created_by") == actor
                and row.get("idempotency_key") == key
            ]
            if not matches:
                continue  # The POST may still be committing.
            if len(matches) != 1:
                return None
            child = matches[0]
            retry = child.get("retry")
            attempt = child.get("attempt_number")
            if (
                isinstance(retry, dict) and retry.get("code") == "run_retried"
                and retry.get("actor") == actor and retry.get("parent_run_id") == parent_id
                and child.get("root_run_id") == root_id
                and isinstance(attempt, int) and attempt >= 2
                and child.get("run_id") and child.get("id", child["run_id"]) == child["run_id"]
                and _has_retry_result(child, parent_id)
            ):
                return child
            return None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        management_read_deadline.reset(token)
    return None


def _has_retry_result(body: Optional[Dict[str, Any]], parent_id: str) -> bool:
    if not isinstance(body, dict):
        return False
    child_id = body.get("run_id") or body.get("id")
    status = body.get("status")
    return bool(
        isinstance(child_id, str) and child_id.strip() and child_id != parent_id
        and isinstance(status, str) and status.strip()
    )


def _resolve_orchestrator_base_url() -> Optional[str]:
    for env_name in _BASE_URL_ENVS:
        raw = os.getenv(env_name, "").strip()
        if raw:
            return raw.rstrip("/")
    return None


def _timeout_seconds() -> float:
    raw = os.getenv("PANTHEON_BFF_SERVICE_TIMEOUT_SECONDS", "3.0").strip()
    try:
        return max(float(raw), 0.1)
    except ValueError:
        return 3.0


HttpPostFn = Callable[[str, Dict[str, Any], Optional[Dict[str, str]]], Tuple[int, Optional[Dict[str, Any]]]]


def _default_http_post(
    url: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """POST JSON using the shared ResearchServiceClient transport."""
    from services.control_plane.bff.research.client import default_http_request

    status, body = default_http_request("POST", url, payload, headers)
    return status, body if isinstance(body, dict) else None


@dataclass
class ResearchCommandsPort:
    """Port for dispatching operational commands to the research orchestrator service."""

    http_post: HttpPostFn = field(default=_default_http_post)
    base_url: Optional[str] = None

    def _get_base_url(self) -> str:
        url = self.base_url or _resolve_orchestrator_base_url()
        if not url:
            raise ResearchCommandUnavailableError(
                "Research orchestrator service is not configured (missing PANTHEON_RESEARCH_ORCHESTRATOR_API_URL)."
            )
        return url

    def cancel_run(
        self,
        run_id: str,
        *,
        reason: Optional[str] = None,
        actor_id: Optional[str] = None,
        canceled_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Cancel an in-flight research orchestrator run and enforce cancellation fence."""
        clean_run_id = str(run_id or "").strip()
        if not clean_run_id:
            raise ValueError("run_id is required for cancel_run")

        base = self._get_base_url()
        url = f"{base}/api/research-orchestrator/runs/{clean_run_id}/cancel"
        payload = {
            "reason": reason or "Canceled via Management Job Action",
            "actor_id": actor_id or "operator",
            "canceled_at": canceled_at,
        }

        status_code, body = self.http_post(url, payload, None)
        if status_code == 404:
            detail = (body or {}).get("detail") or f"Research run '{clean_run_id}' not found."
            raise ResearchCommandNotFoundError(detail)
        if status_code == 409:
            detail = (body or {}).get("detail") or f"Research run '{clean_run_id}' cannot be canceled (state conflict)."
            raise ResearchCommandConflictError(detail)
        if status_code in (502, 503, 504):
            detail = (body or {}).get("detail") or "Research orchestrator service unreachable."
            raise ResearchCommandUnavailableError(detail)
        if status_code not in (200, 201, 202):
            detail = (body or {}).get("detail") or f"Research run cancel failed with HTTP {status_code}."
            raise ResearchCommandError(detail, status_code=status_code)

        return body or {}

    def retry_run(
        self,
        run_id: str,
        *,
        reason: Optional[str] = None,
        actor_id: Optional[str] = None,
        on_behalf_of: Optional[str] = None,
        auth_token: Optional[str] = None,
        tenant_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        requested_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Retry a failed or canceled research orchestrator run under the same parent task."""
        clean_run_id = str(run_id or "").strip()
        if not clean_run_id:
            raise ValueError("run_id is required for retry_run")

        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise ResearchCommandError(
                "Retry reason is required and must be a non-empty string.",
                status_code=422,
            )

        raw_auth = str(
            auth_token if auth_token is not None else (owner_authorization.get() or "")
        ).strip()
        if not raw_auth:
            raise ResearchCommandAuthError(
                "Research run retry requires a verified caller authorization header.",
                status_code=401,
            )
        bearer_header = raw_auth if raw_auth.lower().startswith("bearer ") else f"Bearer {raw_auth}"
        bearer_token = bearer_header.split(" ", 1)[1].strip()
        if not bearer_token:
            raise ResearchCommandAuthError(
                "Research run retry requires a verified caller authorization header.",
                status_code=401,
            )

        resolved_tenant = str(
            tenant_id if tenant_id is not None else (owner_selected_tenant.get() or "")
        ).strip() or None
        try:
            trusted_tenant = bound_tenant({}, tenant_id=resolved_tenant, auth_token=bearer_token)
        except ActionUnavailableError as exc:
            raise ResearchCommandAuthError(exc.message, status_code=exc.downstream_status) from exc

        base = self._get_base_url()
        runs_url = f"{base}/api/research-orchestrator/runs"
        url = f"{runs_url}/{quote(clean_run_id, safe='')}/retry"
        effective_on_behalf_of = str(
            on_behalf_of if on_behalf_of is not None else (actor_id or "")
        ).strip() or None
        payload: Dict[str, Any] = {
            "reason": clean_reason,
            "idempotency_key": idempotency_key,
            "requested_at": requested_at,
        }
        if effective_on_behalf_of:
            payload["on_behalf_of"] = effective_on_behalf_of

        headers = {
            "Authorization": bearer_header,
            "X-Tenant-Id": trusted_tenant,
        }
        try:
            status_code, body = self.http_post(url, payload, headers)
        except urllib.error.HTTPError as exc:
            status_code, body = exc.code, None
        except (OSError, http.client.HTTPException):
            status_code, body = 503, None
        if status_code in (401, 403):
            detail = (body or {}).get("detail") or f"Research run retry rejected with HTTP {status_code}."
            raise ResearchCommandAuthError(detail, status_code=status_code)
        if status_code == 404:
            detail = (body or {}).get("detail") or f"Research run '{clean_run_id}' not found."
            raise ResearchCommandNotFoundError(detail)
        if status_code == 409:
            detail = (body or {}).get("detail") or f"Research run '{clean_run_id}' is not eligible for retry."
            raise ResearchCommandConflictError(detail)
        if status_code in (408, 502, 503, 504) or (
            status_code in (200, 201, 202) and not _has_retry_result(body, clean_run_id)
        ):
            attempt = _read_retry_attempt(runs_url, clean_run_id, headers, idempotency_key)
            if attempt is not None:
                return attempt
            raise ResearchRetryUnconfirmedError("Research retry outcome could not be confirmed.")
        if status_code not in (200, 201, 202):
            detail = (body or {}).get("detail") or f"Research run retry failed with HTTP {status_code}."
            raise ResearchCommandError(detail, status_code=status_code)

        return body or {}


def create_research_commands_port(
    *,
    base_url: Optional[str] = None,
    http_post: Optional[HttpPostFn] = None,
) -> ResearchCommandsPort:
    """Factory creating a configured ResearchCommandsPort."""
    return ResearchCommandsPort(
        http_post=http_post or _default_http_post,
        base_url=base_url,
    )
