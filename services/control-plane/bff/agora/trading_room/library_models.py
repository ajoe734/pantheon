"""Library domain errors, contexts and pure helpers (no storage access)."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, Optional

WORKSPACE_NONE_ETAG = '"tr-workspace:none"'


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(value: Any) -> str:
    raw = value if isinstance(value, str) else canonical_json(value)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def json_bytes(value: Any) -> int:
    return len(canonical_json(value).encode("utf-8"))


def request_sha256(*, method: str, path: str, if_match: Optional[str], body: Any) -> str:
    return sha256_hex(
        {"method": method.upper(), "normalized_path": path, "if_match": if_match or "", "body": body}
    )


@dataclass(frozen=True)
class IdempotencyContext:
    operation_id: str
    resource_scope_id: str
    idempotency_key: str
    request_sha256: str


@dataclass(frozen=True)
class AtomicCommitResult:
    replayed: bool
    status_code: int
    etag: Optional[str]
    response_body: Dict[str, Any]
    workspace: Optional[Dict[str, Any]] = None
    version: Optional[Dict[str, Any]] = None
    installation: Optional[Dict[str, Any]] = None
    created_at: Optional[str] = None


class WorkspaceCasConflictError(Exception):
    def __init__(
        self,
        reason: str,
        *,
        current_etag: Optional[str],
        current_version: Optional[int],
        current_workspace_id: Optional[str] = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.current_etag = current_etag
        self.current_version = current_version
        self.current_workspace_id = current_workspace_id


class IdempotencyPayloadMismatchError(Exception):
    def __init__(self, *, operation_id: str, idempotency_key: str) -> None:
        super().__init__("idempotency_payload_mismatch")
        self.operation_id = operation_id
        self.idempotency_key = idempotency_key


class LibraryError(Exception):
    """Doc 06 §9 error; ``status`` / ``error_code`` / ``detail_type`` per SD freeze §3.6."""

    def __init__(
        self,
        status: int,
        error_code: str,
        detail_type: str,
        message: str,
        *,
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.detail_type = detail_type
        self.message = message
        self.retryable = retryable
        self.details = details or {}


def not_found(what: str = "library resource") -> LibraryError:
    return LibraryError(404, "RESOURCE_NOT_FOUND", "library_resource_not_found", f"{what} not found")


def quota_error(detail_type: str, message: str) -> LibraryError:
    return LibraryError(429, "RATE_LIMITED", detail_type, message, retryable=True)


def conflict(detail_type: str, message: str, **details: Any) -> LibraryError:
    return LibraryError(409, "RESOURCE_CONFLICT", detail_type, message, details=details)


def validation(detail_type: str, message: str, **details: Any) -> LibraryError:
    return LibraryError(422, "VALIDATION_FAILED", detail_type, message, details=details)
