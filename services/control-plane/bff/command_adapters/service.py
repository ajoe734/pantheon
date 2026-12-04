"""Command Adapters domain service and orchestration helpers.

This module encapsulates command admission, validation, confirmation token
lifecycles, action catalog resolution, and domain command dispatch while
remaining completely decoupled from ``bff.main``.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import os
import sys
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple


async def _execute_command_background_task(task_fn: Callable[[str], Any], command_id: str) -> None:
    res = task_fn(command_id)
    if asyncio.iscoroutine(res):
        await res

from fastapi import BackgroundTasks, HTTPException, Response
from fastapi.responses import JSONResponse

try:
    from ..action_catalog import get_action_catalog, get_catalog_entry
    from ..models import (
        ActionCommandStatus,
        BffActionCatalogResponse,
        CommandReceipt,
        CommandReceiptStatus,
        CommandResponse,
        CommandResultMeta,
        CommandStatus,
        CommandStatusResponse,
        CommandType,
        ErrorCode,
        ObjectType,
        OperatorCommand,
        OperatorIdentity,
        StalenessWarning,
        TargetObject,
        utc_now,
    )
except (ImportError, ValueError):
    from action_catalog import get_action_catalog, get_catalog_entry
    from models import (
        ActionCommandStatus,
        BffActionCatalogResponse,
        CommandReceipt,
        CommandReceiptStatus,
        CommandResponse,
        CommandResultMeta,
        CommandStatus,
        CommandStatusResponse,
        CommandType,
        ErrorCode,
        ObjectType,
        OperatorCommand,
        OperatorIdentity,
        StalenessWarning,
        TargetObject,
        utc_now,
    )
from .base import ActionUnavailableError, bound_tenant
from .incident_adapter import IncidentRouteRejected, bind_incident_route_target
from .contracts import (
    _FINAL_COMMAND_ROUTE,
    _HUMAN_GATE_DECISIONS_BY_COMMAND,
    build_foundation_command_context,
    canonicalize_wrapped_payload,
    normalize_operator_command_payload,
    resolve_final_idempotency_key,
    serialize_foundation_context,
    stable_json_hash,
)
_resolve_final_idempotency_key = resolve_final_idempotency_key

_DRAWER_RUNTIME_COMMANDS = {
    CommandType.PAUSE_EXECUTION,
    CommandType.ISSUE_RISK_OFF,
    CommandType.LIQUIDATE_ALL,
    CommandType.HARD_ROLLBACK,
    CommandType.ISSUE_SAFE_MODE,
}


def stored_command_params(
    cmd: OperatorCommand,
    identity: OperatorIdentity,
    raw_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if cmd.command in _DRAWER_RUNTIME_COMMANDS:
        return dict(cmd.params)
    params = dict(cmd.params)
    if cmd.command == CommandType.APPROVED_APPLY:
        params.pop("rebalanceId", None)
        params["rebalance_id"] = cmd.target.id
    elif cmd.command == CommandType.EMERGENCY_CONTAINMENT:
        params.pop("personaId", None)
        params["persona_id"] = cmd.target.id
    elif cmd.command in {CommandType.PAUSE_PAPER_RUNTIME, CommandType.RESUME_PAPER_RUNTIME}:
        target_rt_id = str(cmd.target.id).strip()
        params["runtime_id"] = target_rt_id
        params["entity_id"] = target_rt_id
        params.pop("runtimeId", None)
        params.pop("entityId", None)
        params.pop("verified_binding", None)
        params.pop("verified_binding_id", None)
        params.pop("verified_runtime_binding_id", None)
        if raw_payload and "bounded_duration_minutes" in raw_payload and "bounded_duration_minutes" not in params:
            params["bounded_duration_minutes"] = raw_payload["bounded_duration_minutes"]
        bdm = params.get("bounded_duration_minutes")
        if bdm is not None:
            try:
                bdm_val = int(bdm)
                if bdm_val > 0:
                    params["duration_seconds"] = bdm_val * 60
            except (ValueError, TypeError):
                pass
    canonical_action_id = _HUMAN_GATE_DECISIONS_BY_COMMAND.get(
        cmd.command,
        cmd.action or cmd.params.get("action_id") or cmd.params.get("actionId") or cmd.command.value,
    )
    canonical_paper = cmd.command in {CommandType.PAUSE_PAPER_RUNTIME, CommandType.RESUME_PAPER_RUNTIME}
    if canonical_paper:
        canonical_action_id = cmd.command.value
    is_gov = cmd.command in {CommandType.APPROVE_DECISION, CommandType.REJECT_DECISION, CommandType.REVIEW_ACTION} or (
        cmd.target and cmd.target.type.value in {"ApprovalDecision", "Review"}
    )
    if is_gov:
        actor_role = cmd.params.get("actor_role")
    else:
        actor_role = next(
            (role for role in ("admin", "approver", "reviewer", "operator") if role in identity.roles),
            "operator",
        )
    params.update(
        {
            "entity_type": "Runtime" if canonical_paper else (cmd.params.get("entity_type") or cmd.target.type.value),
            "entity_id": cmd.target.id,
            "action_id": canonical_action_id,
            "actionId": canonical_action_id,
            "actor_id": identity.operator_id,
            "actor_role": actor_role,
        }
    )
    if cmd.command == CommandType.JOB_ACTION:
        params["on_behalf_of"] = identity.operator_id
    return params


_stored_command_params = stored_command_params

from .preconditions import (
    assert_duplicate_confirm_token_matches,
    canonicalize_validated_precondition_evidence,
    ensure_live_broker_scope_allowed,
    reject_body_idempotency_key,
    reject_server_managed_rebalance_evidence_command,
    require_final_command_preconditions,
    retryable_terminal_capital_command,
    validate_audit_context,
    validate_capital_authority_target_binding,
    validate_drawer_runtime_target,
    validate_final_command_target_type,
    validate_paper_runtime_authority_target_binding,
)
from .receipts import (
    command_dual_write_receipts,
    command_response_dry_run_meta,
    command_response_durable_meta,
    command_runtime_auth_context,
    foundation_bff_error,
    foundation_idempotency_conflict_error,
    project_final_command_response,
)
from .registry import dispatch_domain_command

log = logging.getLogger(__name__)

_OPERATOR_WRITE_ROLES = {"operator", "admin"}
_READ_ROLES = {"operator", "reviewer", "approver", "viewer", "admin"}
_CONFIRM_TOKEN_FIELDS = ("confirm_token", "confirmToken", "confirmation_token", "confirmationToken")

_COMMAND_AUTH_CONTEXT: Dict[str, Dict[str, Optional[str]]] = {}


def set_command_auth_context(command_id: str, context: Dict[str, Optional[str]]) -> None:
    _COMMAND_AUTH_CONTEXT[command_id] = dict(context)


def pop_command_auth_context(command_id: str) -> Dict[str, Optional[str]]:
    return _COMMAND_AUTH_CONTEXT.pop(command_id, {})



def _stable_json_hash(payload: Any) -> str:
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        return sha256(encoded).hexdigest()
    except Exception:
        return sha256(str(payload).encode("utf-8")).hexdigest()


def _reject_body_idempotency_key(payload: Optional[Dict[str, Any]]) -> None:
    if not isinstance(payload, dict):
        return
    for bad_key in ("idempotency_key", "idempotencyKey", "Idempotency-Key", "X-Idempotency-Key"):
        if bad_key in payload:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": {
                        "code": ErrorCode.VALIDATION_FAILED.value,
                        "message": "Idempotency key must be provided via header, not body",
                        "details": {
                            "precondition_failed": "body_idempotency_key",
                            "suggestion": "Pass Idempotency-Key as an HTTP header",
                        },
                    }
                },
            )


def _audit_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _truthy_header(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    val = str(value).strip().lower()
    return val in ("1", "true", "yes", "on")


def _check_read_surface_state() -> Optional[StalenessWarning]:
    """In production, query the BFF read surface health endpoint.
    Returns a StalenessWarning when the surface is degraded or unavailable,
    or None when fresh.
    """
    state = os.getenv("BFF_READ_SURFACE_STATE", "fresh")
    if state == "fresh":
        return None
    return StalenessWarning(
        read_surface_state=state,
        message=(
            "Command submitted against stale read surface data. "
            "Verify target state via secondary control path before confirming action."
        ),
    )


# Governance command admission only submits action_kind="review" (POST /bff/reviews and
# POST /bff/reviews/{id}/actions/{id}); approval votes forward to the Governance owner.


class CommandAdapterService:
    """Domain service managing operator commands, action adapters, and confirmation tokens."""

    def __init__(
        self,
        *,
        command_store: Optional[Any] = None,
        read_surface: Optional[Any] = None,
        get_command_store: Optional[Callable[[], Any]] = None,
        get_read_store: Optional[Callable[[], Any]] = None,
        extract_identity: Optional[Callable[..., OperatorIdentity]] = None,
        require_operator_role: Optional[Callable[[OperatorIdentity], None]] = None,
        require_read_role: Optional[Callable[[OperatorIdentity], None]] = None,
        bff_error: Optional[Callable[..., Exception]] = None,
        utc_now_fn: Optional[Callable[[], str]] = None,
        utc_now: Optional[Callable[[], str]] = None,
        submit_command_admission: Optional[Callable[..., Any]] = None,
        dispatch_command_fn: Optional[Callable[..., Any]] = None,
        publish_event: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
        gov_bff_idempotency: Optional[Dict[str, Dict[str, Any]]] = None,
        check_read_surface_state: Optional[Callable[[], Optional[StalenessWarning]]] = None,
        validators: Optional[Dict[Any, Callable[..., None]]] = None,
        process_command_task: Optional[Callable[[str], Any]] = None,
    ) -> None:
        if command_store is not None:
            self._get_command_store = (lambda: command_store() if callable(command_store) else command_store)
        else:
            self._get_command_store = get_command_store
        if read_surface is not None:
            self._get_read_store = (lambda: read_surface() if callable(read_surface) else read_surface)
        else:
            self._get_read_store = get_read_store
        self._extract_identity = extract_identity
        self._require_operator_role = require_operator_role
        self._require_read_role = require_read_role
        self._bff_error = bff_error
        fallback_utc_now = globals()["utc_now"]
        self._utc_now = utc_now or utc_now_fn or fallback_utc_now
        self._dispatch_command = dispatch_command_fn or dispatch_domain_command
        self._publish_event = publish_event
        self._check_read_surface_state = check_read_surface_state
        if validators is not None:
            self._validators = validators
        else:
            try:
                from .preconditions import build_default_validators
                self._validators = build_default_validators(
                    read_surface=self._get_read_store,
                    bff_error_fn=self._bff_error,
                    utc_now_fn=self._utc_now,
                )
            except Exception:
                self._validators = {}
        self._process_command_task = process_command_task or (lambda cmd_id: _process_command_stub(cmd_id, command_store=self.command_store, read_store=self.read_store))
        self._submit_command_admission = submit_command_admission or self.submit_command_admission

    @property
    def command_store(self) -> Any:
        if self._get_command_store is not None:
            return self._get_command_store()
        return None

    @property
    def read_store(self) -> Any:
        if self._get_read_store is not None:
            return self._get_read_store()
        return None

    def check_read_surface_state(self) -> Optional[StalenessWarning]:
        if self._check_read_surface_state is not None:
            return self._check_read_surface_state()
        return _check_read_surface_state()

    def _raise_error(
        self,
        status_code: int,
        code: ErrorCode,
        message: str,
        detail_msg: str,
        *,
        precondition_failed: Optional[str] = None,
        suggestion: Optional[str] = None,
        details_extra: Optional[Dict[str, Any]] = None,
        correlation_id: Optional[str] = None,
    ) -> Exception:
        if self._bff_error is not None:
            return self._bff_error(
                status_code,
                code,
                message,
                detail_msg,
                precondition_failed=precondition_failed,
                suggestion=suggestion,
                details_extra=details_extra,
                correlation_id=correlation_id,
            )
        details: Dict[str, Any] = {"message": detail_msg}
        if precondition_failed:
            details["precondition_failed"] = precondition_failed
        if suggestion:
            details["suggestion"] = suggestion
        if details_extra:
            details.update(details_extra)
        if correlation_id:
            details["correlation_id"] = correlation_id
        return HTTPException(
            status_code=status_code,
            detail={
                "error": {
                    "code": code.value if isinstance(code, ErrorCode) else str(code),
                    "message": message,
                    "details": details,
                }
            },
        )

    def extract_identity(self, authorization: Optional[str], mfa_token: Optional[str] = None) -> OperatorIdentity:
        if self._extract_identity is not None:
            return self._extract_identity(authorization, mfa_token=mfa_token)
        raise self._raise_error(
            401,
            ErrorCode.AUTH_REQUIRED,
            "Identity extraction is not configured",
            "No extract_identity policy was injected into CommandAdapterService; refusing to guess an "
            "identity from the raw token or fall back to an anonymous/viewer identity.",
            precondition_failed="extract_identity_unconfigured",
        )

    def check_operator_role(self, identity: OperatorIdentity) -> None:
        if self._require_operator_role is not None:
            self._require_operator_role(identity)
            return
        if not _OPERATOR_WRITE_ROLES.intersection(identity.roles):
            raise self._raise_error(
                403,
                ErrorCode.FORBIDDEN,
                "Operator role required",
                "Caller does not possess operator authority",
                precondition_failed="role_check",
            )

    def check_read_role(self, identity: OperatorIdentity) -> None:
        if self._require_read_role is not None:
            self._require_read_role(identity)
            return
        if not _READ_ROLES.intersection(identity.roles):
            raise self._raise_error(
                403,
                ErrorCode.FORBIDDEN,
                "Read role required",
                "Caller does not possess read access",
                precondition_failed="role_check",
            )

    def get_action_catalog(self, identity: Optional[OperatorIdentity] = None) -> BffActionCatalogResponse:
        return BffActionCatalogResponse(catalog=get_action_catalog().catalog)

    @staticmethod
    def _trusted_tenant_for_identity(identity: Optional[OperatorIdentity]) -> Optional[str]:
        if identity is None:
            return None
        try:
            from ..auth.policy import bff_me_tenant_payload
            payload = bff_me_tenant_payload(identity)
            tid = str(payload.get("id") or "").strip()
            if tid:
                return tid
        except Exception:
            pass
        direct = getattr(identity, "tenant_id", None)
        if isinstance(direct, str) and direct.strip():
            return direct.strip()
        return None

    def get_command_status(self, command_id: str, identity: Optional[OperatorIdentity] = None) -> CommandStatusResponse:
        clean_id = str(command_id or "").strip()
        if not clean_id:
            raise HTTPException(status_code=404, detail="Command not found")
        if identity is None:
            raise self._raise_error(
                401,
                ErrorCode.AUTH_REQUIRED,
                "Authentication required",
                "Authenticated identity is required to read command status",
            )
        self.check_read_role(identity)
        store = self.command_store
        if store is None:
            raise HTTPException(status_code=404, detail=f"Command {clean_id} not found")
        record = store.get_command(clean_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Command {clean_id} not found")

        tenant_extractor = getattr(store, "_tenant_id_from_command", getattr(store, "tenant_id_from_command", None))
        record_tenant = tenant_extractor(record) if callable(tenant_extractor) else None
        if not record_tenant:
            # Unknown / unscoped legacy records fail closed, including for admins
            raise HTTPException(status_code=404, detail="Command not found")

        from ..auth.policy import (
            TENANT_ALLOWED_CLAIM_PATHS,
            identity_claim_strings,
            bff_auth_mode,
            env_csv,
            first_nonblank,
        )
        claim_allowed = identity_claim_strings(identity, TENANT_ALLOWED_CLAIM_PATHS)
        is_strict = getattr(identity, "token_kind", "") in ("jwt", "structured", "cookie") or bff_auth_mode() == "strict"
        env_default = first_nonblank(os.getenv("PANTHEON_BFF_TENANT_ID"), os.getenv("PANTHEON_BFF_DEFAULT_TENANT_ID"), os.getenv("PANTHEON_TENANT_ID"))
        allowed_tenants = list(claim_allowed) if is_strict else (claim_allowed or env_csv("PANTHEON_BFF_ALLOWED_TENANTS") or [env_default or "pantheon-dev"])

        if record_tenant not in allowed_tenants and "*" not in allowed_tenants:
            # Non-disclosing unknown/invisible status contract
            raise HTTPException(status_code=404, detail="Command not found")

        if record["type"] == CommandType.ADVANCE_LIFECYCLE.value:
            adv_tenant = ((record.get("foundation") or {}).get("command_envelope") or {}).get("payload", {}).get("tenant_id")
            if not adv_tenant or (adv_tenant not in allowed_tenants and "*" not in allowed_tenants):
                raise HTTPException(status_code=404, detail="Command not found")

        return CommandStatusResponse(
            command_id=record["command_id"],
            type=record["type"],
            target=record["target"],
            submitted_at=record["submitted_at"],
            status=record["status"],
            result=record.get("result"),
            error=record.get("error"),
            audit=record.get("audit"),
        )

    def confirm_token_records(self, token_id: str) -> List[Dict[str, Any]]:
        store = self.command_store
        if store is None:
            return []
        commands = getattr(store, "_get_all_commands", lambda: [])()
        return [
            record
            for record in commands
            if isinstance(record.get("target"), dict)
            and record["target"].get("type") == ObjectType.CONFIRM_TOKEN.value
            and str(record["target"].get("id") or "") == token_id
        ]

    def confirm_token_expiry_from_record(self, record: Dict[str, Any]) -> Optional[datetime]:
        params = record.get("params") if isinstance(record.get("params"), dict) else {}
        absolute = params.get("expiresAt") or params.get("expires_at")
        parsed_absolute = _audit_datetime(absolute)
        if parsed_absolute is not None:
            return parsed_absolute

        raw_ttl = params.get("ttlSeconds", params.get("ttl_seconds", params.get("ttl")))
        if raw_ttl in (None, ""):
            return None
        try:
            ttl_seconds = float(raw_ttl)
        except (TypeError, ValueError):
            return None
        submitted_at = _audit_datetime(record.get("submitted_at"))
        if submitted_at is None:
            return None
        return submitted_at + timedelta(seconds=ttl_seconds)

    def _guarded_command_confirm_token_id(self, record: Dict[str, Any]) -> Optional[str]:
        cmd_type = str(record.get("type") or "")
        entry = get_catalog_entry(cmd_type)
        if entry is None or not getattr(entry, "requires_confirm_token", False):
            return None
        audit = record.get("audit") if isinstance(record.get("audit"), dict) else {}
        evidence = (
            audit.get("precondition_evidence")
            if isinstance(audit.get("precondition_evidence"), dict)
            else {}
        )
        params = record.get("params") if isinstance(record.get("params"), dict) else {}
        token_id = str(
            evidence.get("confirm_token_id")
            or params.get("confirm_token_id")
            or ""
        ).strip()
        return token_id or None

    def confirm_token_lifecycle_payload(self, token_id: str) -> Dict[str, Any]:
        status = "available"
        expires_at: Optional[datetime] = None
        latest_record: Optional[Dict[str, Any]] = None
        store = self.command_store
        commands = getattr(store, "_get_all_commands", lambda: [])() if store is not None else []

        for record in commands:
            target = record.get("target") if isinstance(record.get("target"), dict) else {}
            if (
                target.get("type") == ObjectType.CONFIRM_TOKEN.value
                and str(target.get("id") or "") == token_id
            ):
                record_type = record.get("type")
                if record_type == CommandType.CONFIRM_TOKEN_CREATE.value:
                    status = "created"
                    expires_at = self.confirm_token_expiry_from_record(record)
                elif record_type == CommandType.CONFIRM_TOKEN_REDEEM.value:
                    status = "redeemed"
                elif record_type == CommandType.CONFIRM_TOKEN_DELETE.value:
                    status = "deleted"
                latest_record = record
                continue

            if (
                status == "created"
                and self._guarded_command_confirm_token_id(record) == token_id
            ):
                status = "redeemed"
                latest_record = record

        expired = False
        if expires_at is not None and status == "created":
            expired = expires_at <= datetime.now(timezone.utc)
            if expired:
                status = "expired"

        payload: Dict[str, Any] = {
            "id": token_id,
            "tokenId": token_id,
            "status": status,
            "expired": expired,
        }
        if expires_at is not None:
            payload["expiresAt"] = expires_at.isoformat().replace("+00:00", "Z")
            payload["expires_at"] = payload["expiresAt"]
        if latest_record is not None:
            payload["commandId"] = latest_record.get("command_id")
            payload["command_id"] = latest_record.get("command_id")
        return payload

    def raise_if_confirm_token_expired(self, token_id: str) -> None:
        state = self.confirm_token_lifecycle_payload(token_id)
        if state.get("status") != "expired":
            return
        raise self._raise_error(
            410,
            ErrorCode.OPERATION_NOT_ALLOWED,
            "Confirm token expired",
            f"Confirm token {token_id} expired before it could be used",
            precondition_failed="confirm_token_expired",
            suggestion="Issue a fresh confirm token and retry the guarded command",
            details_extra={"tokenId": token_id, "expiresAt": state.get("expiresAt")},
        )

    def latest_command_confirmation_payload(self, token_id: str) -> Dict[str, Any]:
        confirmation: Dict[str, Any] = {}
        for record in self.confirm_token_records(token_id):
            if record.get("type") != CommandType.CONFIRM_TOKEN_REDEEM.value:
                continue
            params = record.get("params") if isinstance(record.get("params"), dict) else {}
            confirmation = {
                "confirmation_id": params.get("confirmation_id"),
                "command_id": params.get("command_id") or record.get("command_id"),
                "confirmed_at": params.get("confirmed_at") or record.get("submitted_at"),
                "confirmed_by": params.get("confirmed_by"),
            }
        return {key: value for key, value in confirmation.items() if value is not None}

    def record_command_confirmation_redeem(
        self,
        *,
        token_id: str,
        command_id: str,
        confirmation_id: str,
        confirmed_at: str,
        identity: OperatorIdentity,
        idempotency_key: str,
        request_hash: str,
    ) -> None:
        store = self.command_store
        if store is None:
            return
        existing_record = store.get_command_by_idempotency_key(
            idempotency_key,
            operator_id=identity.operator_id,
        )
        if existing_record:
            stored_hash = (
                (existing_record.get("foundation") or {})
                .get("idempotency_record", {})
                .get("request_hash")
            )
            if stored_hash and stored_hash != request_hash:
                raise self._raise_error(
                    409,
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    "Idempotency key already used with a different payload",
                    f"Key {idempotency_key!r} is bound to a different confirmation request",
                    precondition_failed="idempotency_conflict",
                    suggestion="Use a new Idempotency-Key or resubmit the original confirmation unchanged",
                )
            return

        foundation_ctx = {
            "idempotency_record": {
                "idempotency_key": idempotency_key,
                "request_hash": request_hash,
                "status": "succeeded",
            }
        }
        store.submit_command(
            command_id=f"cmd-{uuid.uuid4().hex[:16]}",
            command_type=CommandType.CONFIRM_TOKEN_REDEEM,
            target=TargetObject(type=ObjectType.CONFIRM_TOKEN, id=token_id),
            submitted_at=confirmed_at,
            params={
                "confirm_token": token_id,
                "command_id": command_id,
                "confirmation_id": confirmation_id,
                "confirmed_at": confirmed_at,
                "confirmed_by": identity.operator_id,
            },
            audit_context={
                "actor": identity.operator_id,
                "reason": "Command confirmation",
                "command_id": command_id,
                "confirmation_id": confirmation_id,
                "confirmed_at": confirmed_at,
                "confirmed_by": identity.operator_id,
                "foundation": foundation_ctx,
            },
            foundation_context=foundation_ctx,
        )

    def _persist_local_evidence(
        self,
        *,
        command_type: CommandType,
        target_type: ObjectType,
        target_id: str,
        payload: Dict[str, Any],
        identity: OperatorIdentity,
        idempotency_key: Optional[str],
        status_code: int = 202,
        server_generated_target: bool = False,
        terminal_on_persist: bool = False,
        trusted_evidence_producer: Optional[str] = None,
    ) -> JSONResponse:
        payload = dict(payload or {})
        _reject_body_idempotency_key(payload)
        clean_key = resolve_final_idempotency_key(idempotency_key)
        hash_body: Dict[str, Any] = {
            "command": command_type.value,
            "target_type": target_type.value,
            "payload": payload,
        }
        if not server_generated_target:
            hash_body["target_id"] = target_id
        request_hash = _stable_json_hash(hash_body)
        store = self.command_store
        if store is not None:
            existing_record = store.get_command_by_idempotency_key(
                clean_key,
                operator_id=identity.operator_id,
            )
            if existing_record:
                stored_hash = (existing_record.get("foundation") or {}).get("idempotency_record", {}).get("request_hash")
                if stored_hash and stored_hash != request_hash:
                    raise self._raise_error(
                        409,
                        ErrorCode.IDEMPOTENCY_CONFLICT,
                        "Idempotency key was reused with a different command payload",
                        "The idempotency key already belongs to another command payload",
                        precondition_failed="idempotency_key",
                    )
                now = self._utc_now()
                response_data = {
                    "command_id": existing_record.get("command_id"),
                    "status": "accepted",
                    "data": {
                        "command_id": existing_record.get("command_id"),
                        "commandId": existing_record.get("command_id"),
                        "command": command_type.value,
                        "target": {"type": target_type.value, "id": target_id},
                        "receipt": {
                            "receipt_id": f"rcpt-{existing_record.get('command_id', '')}",
                            "status": "accepted",
                            "command": command_type.value,
                            "target": {"type": target_type.value, "id": target_id},
                            "submitted_at": existing_record.get("submitted_at") or now,
                            "accepted_at": now,
                        },
                    },
                    "meta": {
                        "idempotency": {"idempotencyKey": clean_key, "replayed": True},
                        "snapshot_at": now,
                    },
                }
                return JSONResponse(status_code=status_code, content=response_data)

        now = self._utc_now()
        command_id = f"cmd-{uuid.uuid4().hex[:16]}"
        receipt = {
            "receipt_id": f"rcpt-{command_id}",
            "status": "accepted",
            "command": command_type.value,
            "target": {"type": target_type.value, "id": target_id},
            "submitted_at": now,
            "accepted_at": now,
        }
        trusted_tenant = self._trusted_tenant_for_identity(identity)
        foundation_ctx: Dict[str, Any] = {
            "idempotency_record": {
                "idempotency_key": clean_key,
                "request_hash": request_hash,
                "status": "succeeded",
            }
        }
        if trusted_tenant:
            foundation_ctx["trace_context"] = {
                "tenant_ref": {"tenant_id": trusted_tenant},
                "tenant_id": trusted_tenant,
            }
        if trusted_evidence_producer:
            foundation_ctx["trusted_evidence_producer"] = trusted_evidence_producer
        audit_ctx: Dict[str, Any] = {
            "actor": identity.operator_id,
            "operator_id": identity.operator_id,
            "command_id": command_id,
            "reason": str(payload.get("reason") or command_type.value),
            "foundation": foundation_ctx,
        }
        if trusted_tenant:
            audit_ctx["tenant_id"] = trusted_tenant
        if trusted_evidence_producer:
            audit_ctx["trusted_evidence_producer"] = trusted_evidence_producer
        if "live_capital_mutation" in payload:
            audit_ctx["live_capital_side_effects"] = bool(payload.get("live_capital_mutation"))

        if store is None:
            raise self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Command persistence is unavailable",
                "CommandStore is not configured; refusing to accept unpersisted command",
                precondition_failed="command_store_unconfigured",
            )

        target_obj = TargetObject(type=target_type, id=target_id)
        if terminal_on_persist and hasattr(store, "submit_terminal_command_if_no_active_target"):
            audit_ctx["execution_completed_at"] = now
            record, active = store.submit_terminal_command_if_no_active_target(
                command_id=command_id,
                command_type=command_type,
                target=target_obj,
                submitted_at=now,
                params=payload,
                audit_context=audit_ctx,
                foundation_context=foundation_ctx,
            )
        elif hasattr(store, "submit_command_if_no_active_target"):
            record, active = store.submit_command_if_no_active_target(
                command_id=command_id,
                command_type=command_type,
                target=target_obj,
                submitted_at=now,
                params=payload,
                audit_context=audit_ctx,
                foundation_context=foundation_ctx,
            )
        elif terminal_on_persist and hasattr(store, "submit_terminal_command"):
            audit_ctx["execution_completed_at"] = now
            record = store.submit_terminal_command(
                command_id=command_id,
                command_type=command_type,
                target=target_obj,
                submitted_at=now,
                params=payload,
                audit_context=audit_ctx,
                foundation_context=foundation_ctx,
            )
            active = None
        else:
            record = store.submit_command(
                command_id=command_id,
                command_type=command_type,
                target=target_obj,
                submitted_at=now,
                params=payload,
                audit_context=audit_ctx,
                foundation_context=foundation_ctx,
            )
            active = None

        if active:
            raise self._raise_error(
                409,
                ErrorCode.RESOURCE_CONFLICT,
                "A command is already in flight for this target",
                f"Command {active['command_id']} is currently {active['status']}",
                precondition_failed="concurrent_safety",
                suggestion="Wait for the in-flight command to complete or time out before retrying",
            )

        result_content = {
            "command_id": command_id,
            "status": "accepted",
            "data": {
                "command_id": command_id,
                "commandId": command_id,
                "command": command_type.value,
                "target": {"type": target_type.value, "id": target_id},
                "receipt": receipt,
            },
            "meta": {
                "idempotency": {"idempotencyKey": clean_key, "replayed": False},
                "snapshot_at": now,
            },
        }
        return JSONResponse(status_code=status_code, content=result_content)

    def submit_governance_action(
        self, *, action_kind: str, target_id: str, action_id: str,
        payload: Dict[str, Any], identity: OperatorIdentity,
        idempotency_key: str, authorization: Optional[str] = None,
    ) -> JSONResponse:
        payload = {**payload, "decision_id": target_id}
        if action_id in {"reject", "rejected"}:
            payload.setdefault("rejection_reason", payload.get("memo") or payload.get("reason"))
        return self.submit_resource_action(
            ObjectType.REVIEW, target_id, action_id, idempotency_key,
            identity, payload, CommandType.REVIEW_ACTION, authorization=authorization,
        )

    def submit_resource_action(
        self, entity_type: ObjectType, entity_id: str, action_id: str,
        resolved_key: str, identity: OperatorIdentity, payload: Dict[str, Any],
        command_type: CommandType, *, authorization: Optional[str] = None,
        background_tasks: Any = None,
    ) -> JSONResponse:
        return self.sem_command_response(
            command_type=command_type, target_type=entity_type, target_id=entity_id,
            payload=payload, identity=identity, idempotency_key=resolved_key,
            action_id=action_id, authorization=authorization,
        )

    def sem_command_response(
        self, *, command_type: CommandType, target_type: ObjectType,
        target_id: str, payload: Dict[str, Any], identity: OperatorIdentity,
        idempotency_key: Optional[str],
        status_code: int = 202, server_generated_target: bool = False,
        terminal_on_persist: bool = False, trusted_evidence_producer: Optional[str] = None,
        authorization: Optional[str] = None, action_id: Optional[str] = None,
        dry_run: bool = False,
    ) -> JSONResponse:
        """Translate resource routes into the canonical durable admission."""
        from .retired import reject_retired_command
        reject_retired_command(command_type.value)
        if command_type in {
            CommandType.CONFIRM_TOKEN_CREATE, CommandType.CONFIRM_TOKEN_REDEEM,
            CommandType.CONFIRM_TOKEN_DELETE,
        } or (
            command_type == CommandType.V5_INTERVENTION_ACTION
            and terminal_on_persist
            and trusted_evidence_producer == "bff.v5.intervention.two-man-sign"
        ):
            # These routes own durable BFF evidence, rather than downstream work.
            return self._persist_local_evidence(
                command_type=command_type, target_type=target_type, target_id=target_id,
                payload=payload, identity=identity, idempotency_key=idempotency_key,
                status_code=status_code,
                server_generated_target=server_generated_target, terminal_on_persist=True,
                trusted_evidence_producer=trusted_evidence_producer,
            )
        _reject_body_idempotency_key(payload)
        if authorization is None:
            # Legacy resource handlers already authenticate this same request.
            from ..core.owner_reads import authorization as request_authorization
            authorization = request_authorization.get()
        background = BackgroundTasks()
        if server_generated_target:
            # Stable across replay; the owner still allocates its own resource identity.
            key = resolve_final_idempotency_key(idempotency_key)
            target_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{identity.operator_id}:{key}"))
        result = self._submit_command_admission(
            background_tasks=background, authorization=authorization,
            idempotency_key=idempotency_key,
            payload={
                "command": command_type.value, "action": action_id,
                **({"dryRun": True} if dry_run or _truthy_header(payload.get("dryRun") or payload.get("dry_run")) else {}),
                "target": {"type": target_type.value, "id": target_id},
                "params": dict(payload),
                "audit_context": {"reason": str(payload.get("reason") or command_type.value)},
            },
            include_durable_meta=True,
        )
        content = result.model_dump(mode="json") if hasattr(result, "model_dump") else result
        return JSONResponse(status_code=202, content=content, background=background)

    def create_confirm_token(
        self,
        payload: Dict[str, Any],
        identity: OperatorIdentity,
        idempotency_key: Optional[str] = None,
    ) -> JSONResponse:
        self.check_read_role(identity)
        if payload.get("command") in ("PromoteCandidate", "Demote"):
            payload = {**payload, "command": "AdvanceLifecycle"}
        client_provided_id = str(payload.get("tokenId") or payload.get("token_id") or "").strip()
        token_id = client_provided_id or f"ct-{uuid.uuid4().hex[:12]}"
        server_generated = not bool(client_provided_id)
        hash_payload = dict(payload)
        if server_generated:
            hash_payload.pop("tokenId", None)
            hash_payload.pop("token_id", None)
        else:
            hash_payload["tokenId"] = token_id

        response = self.sem_command_response(
            command_type=CommandType.CONFIRM_TOKEN_CREATE,
            target_type=ObjectType.CONFIRM_TOKEN,
            target_id=token_id,
            payload=hash_payload,
            identity=identity,
            idempotency_key=idempotency_key,
            status_code=201,
            server_generated_target=server_generated,
            terminal_on_persist=True,
        )
        content = json.loads(response.body.decode("utf-8"))
        final_token_id = token_id
        if server_generated and content.get("meta", {}).get("idempotency", {}).get("replayed"):
            clean_key = resolve_final_idempotency_key(idempotency_key)
            store = self.command_store
            if store is not None:
                stored = store.get_command_by_idempotency_key(
                    clean_key,
                    operator_id=identity.operator_id,
                )
                if stored:
                    final_token_id = str(stored.get("target", {}).get("id") or token_id)
        content["data"]["tokenId"] = final_token_id
        content["data"]["id"] = final_token_id
        content["data"]["status"] = "created"
        return JSONResponse(status_code=201, content=content)

    def get_confirm_token(self, token_id: str, identity: OperatorIdentity) -> Dict[str, Any]:
        self.check_read_role(identity)
        self.raise_if_confirm_token_expired(token_id)
        return {
            "data": self.confirm_token_lifecycle_payload(token_id),
            "meta": {"contract": "BFF-LUV-SEM-002", "snapshot_at": self._utc_now()},
        }

    def redeem_confirm_token(
        self,
        token_id: str,
        payload: Dict[str, Any],
        identity: OperatorIdentity,
        idempotency_key: Optional[str] = None,
    ) -> JSONResponse:
        self.check_read_role(identity)
        self.raise_if_confirm_token_expired(token_id)
        response = self.sem_command_response(
            command_type=CommandType.CONFIRM_TOKEN_REDEEM,
            target_type=ObjectType.CONFIRM_TOKEN,
            target_id=token_id,
            payload=payload,
            identity=identity,
            idempotency_key=idempotency_key,
            terminal_on_persist=True,
        )
        content = json.loads(response.body.decode("utf-8"))
        data = content.setdefault("data", {})
        data["id"] = token_id
        data["tokenId"] = token_id
        data["status"] = "redeemed"
        data["redeemed"] = True
        return JSONResponse(status_code=202, content=content)

    def delete_confirm_token(
        self,
        token_id: str,
        payload: Dict[str, Any],
        identity: OperatorIdentity,
        idempotency_key: Optional[str] = None,
    ) -> JSONResponse:
        self.check_read_role(identity)
        response = self.sem_command_response(
            command_type=CommandType.CONFIRM_TOKEN_DELETE,
            target_type=ObjectType.CONFIRM_TOKEN,
            target_id=token_id,
            payload=payload,
            identity=identity,
            idempotency_key=idempotency_key,
            terminal_on_persist=True,
        )
        content = json.loads(response.body.decode("utf-8"))
        data = content.setdefault("data", {})
        data["id"] = token_id
        data["tokenId"] = token_id
        data["status"] = "deleted"
        data["deleted"] = True
        return JSONResponse(status_code=202, content=content)

    def _existing_confirmation(self, key, request_hash, identity):
        record = self.command_store.get_command_by_idempotency_key(
            key, operator_id=identity.operator_id,
        )
        if record is None:
            return None
        stored_hash = (record.get("foundation") or {}).get("idempotency_record", {}).get("request_hash")
        if stored_hash != request_hash:
            raise self._raise_error(409, ErrorCode.IDEMPOTENCY_CONFLICT,
                                    "Idempotency key conflict", "Use the original confirmation payload")
        return record["params"]

    def submit_command_confirmation(
        self,
        payload: Dict[str, Any],
        identity: OperatorIdentity,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.check_operator_role(identity)
        resolved_key = resolve_final_idempotency_key(idempotency_key)
        _reject_body_idempotency_key(payload)

        confirm_token = str(
            payload.get("confirm_token")
            or payload.get("confirmToken")
            or payload.get("tokenId")
            or payload.get("token")
            or ""
        ).strip()
        if not confirm_token:
            raise self._raise_error(
                400,
                ErrorCode.CONFIRMATION_REQUIRED,
                "confirm_token is required",
                "Command confirmation requires a non-empty confirm_token in the request body",
                precondition_failed="confirm_token_missing",
                suggestion="Include the confirm_token issued by the original precondition error response",
            )

        original_command_id = str(payload.get("command_id") or "").strip()
        if not original_command_id:
            raise self._raise_error(
                400,
                ErrorCode.VALIDATION_FAILED,
                "command_id is required",
                "Command confirmation requires the original command_id being confirmed",
                precondition_failed="command_id_missing",
                suggestion="Include the command_id from the original command submission",
            )

        req_hash = _stable_json_hash({"command_id": original_command_id, "confirm_token": confirm_token})
        existing = self._existing_confirmation(resolved_key, req_hash, identity)

        if existing is None:
            self.raise_if_confirm_token_expired(confirm_token)
        staleness_warning = self.check_read_surface_state()
        confirmation_id = existing["confirmation_id"] if existing else str(uuid.uuid4())
        confirmed_at = existing["confirmed_at"] if existing else self._utc_now()
        self.record_command_confirmation_redeem(
            token_id=confirm_token,
            command_id=original_command_id,
            confirmation_id=confirmation_id,
            confirmed_at=confirmed_at,
            identity=identity,
            idempotency_key=resolved_key,
            request_hash=req_hash,
        )
        result = {
            "confirmation_id": confirmation_id,
            "command_id": original_command_id,
            "token": confirm_token,
            "tokenId": confirm_token,
            "status": "accepted",
            "lifecycleStatus": "redeemed",
            "redeemed": True,
            "confirmed_at": confirmed_at,
            "confirmed_by": identity.operator_id,
        }
        if staleness_warning is not None:
            result["staleness_warning"] = {
                "read_surface_state": staleness_warning.read_surface_state,
                "message": staleness_warning.message,
            }
        return result

    def get_command_confirmation_status(self, token: str, identity: OperatorIdentity) -> Dict[str, Any]:
        self.check_read_role(identity)
        self.raise_if_confirm_token_expired(token)
        token_state = self.confirm_token_lifecycle_payload(token)
        confirmation = self.latest_command_confirmation_payload(token)
        return {
            "data": {
                **confirmation,
                "token": token,
                "tokenId": token,
                "status": token_state["status"],
                "lifecycleStatus": token_state["status"],
                "redeemed": token_state["status"] == "redeemed",
                "deleted": token_state["status"] == "deleted",
            },
            "meta": {
                "contract": "BFF-B1-009",
                "snapshot_at": self._utc_now(),
            },
        }

    def confirm_command_by_token(
        self,
        token: str,
        payload: Dict[str, Any],
        identity: OperatorIdentity,
        idempotency_key: Optional[str] = None,
        x_correlation_id: Optional[str] = None,
        x_request_id: Optional[str] = None,
        x_dry_run: Optional[str] = None,
        response: Optional[Response] = None,
    ) -> Any:
        self.check_operator_role(identity)
        resolved_key = resolve_final_idempotency_key(idempotency_key)
        correlation_id = str(x_correlation_id or "").strip() or str(uuid.uuid4())
        if response is not None:
            response.headers["X-Correlation-Id"] = correlation_id

        payload = dict(payload or {})
        _reject_body_idempotency_key(payload)

        body_confirm_token = str(
            payload.get("confirm_token") or payload.get("confirmToken") or ""
        ).strip()
        if body_confirm_token and body_confirm_token != token:
            raise self._raise_error(
                412,
                ErrorCode.PRECONDITION_FAILED,
                "confirm_token in body does not match the token in the path",
                f"Body confirm_token {body_confirm_token!r} does not match path token {token!r}",
                precondition_failed="confirm_token_invalid",
                suggestion="Ensure confirm_token in the request body matches the {token} path parameter",
                correlation_id=correlation_id,
            )

        command_id = str(payload.get("command_id") or payload.get("commandId") or "").strip()
        if not command_id:
            raise self._raise_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "command_id is required",
                "Command confirmation requires the original command_id being confirmed",
                precondition_failed="command_id_missing",
                suggestion="Include the command_id from the original command submission",
                correlation_id=correlation_id,
            )

        token_state = self.confirm_token_lifecycle_payload(token)
        if token_state.get("status") == "available":
            raise self._raise_error(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Confirm token not found",
                f"Confirm token {token!r} has not been issued",
                precondition_failed="confirm_token_not_found",
                suggestion="Ensure the token was issued for a guarded command and has not been redeemed",
                correlation_id=correlation_id,
            )

        self.raise_if_confirm_token_expired(token)

        dry_run = _truthy_header(x_dry_run)
        snapshot_at = self._utc_now()
        confirmation_id = str(uuid.uuid4())

        if dry_run:
            return JSONResponse(
                status_code=200,
                content={
                    "data": {
                        "status": "accepted",
                        "commandId": command_id,
                        "confirmed_at": snapshot_at,
                        "tokenId": token,
                    },
                    "meta": {
                        "snapshot_at": snapshot_at,
                        "dryRun": True,
                        "correlationId": correlation_id,
                        "requestId": str(x_request_id or "").strip() or None,
                        "evidenceKind": "command.confirm",
                    },
                },
                headers={"X-Correlation-Id": correlation_id},
            )

        req_hash = _stable_json_hash({"command_id": command_id, "confirm_token": token})
        existing = self._existing_confirmation(resolved_key, req_hash, identity)
        if existing:
            confirmation_id = existing["confirmation_id"]
            snapshot_at = existing["confirmed_at"]

        self.record_command_confirmation_redeem(
            token_id=token,
            command_id=command_id,
            confirmation_id=confirmation_id,
            confirmed_at=snapshot_at,
            identity=identity,
            idempotency_key=resolved_key,
            request_hash=req_hash,
        )

        if self._publish_event is not None:
            self._publish_event(
                "command.confirm",
                {
                    "commandId": command_id,
                    "tokenId": token,
                    "confirmationId": confirmation_id,
                    "confirmed_at": snapshot_at,
                    "actor": identity.operator_id,
                },
            )

        result = {
            "data": {
                "status": "accepted",
                "commandId": command_id,
                "confirmed_at": snapshot_at,
                "tokenId": token,
                "confirmationId": confirmation_id,
            },
            "meta": {
                "snapshot_at": snapshot_at,
                "dryRun": False,
                "correlationId": correlation_id,
                "requestId": str(x_request_id or "").strip() or None,
                "evidenceKind": "command.confirm",
            },
        }
        return result

    @staticmethod
    def _plan_paper_persona_case_retirement(
        cmd: OperatorCommand, identity: OperatorIdentity, trusted_tenant: Optional[str]
    ) -> Dict[str, Any]:
        """Dry run: read the provisioning record only; never call retire_case."""
        from ..personas import service as persona_service
        from .persona_adapter import assert_case_retirable

        claims = getattr(identity, "claims", None) or {}
        tenant_id = str(trusted_tenant or claims.get("tenant_id") or "").strip()
        if not tenant_id:
            raise ActionUnavailableError(
                "Persona case retirement requires the caller's tenant claim",
                action_id="RetirePaperPersonaCase", entity_type="Persona",
                error_code="tenant_required", downstream_status=403,
            )
        plan = persona_service.plan_persona_provisioning_case_retirement(
            tenant_id, cmd.target.id
        )
        assert_case_retirable(plan)
        return plan

    def submit_command_admission(
        self,
        *,
        background_tasks: Any,
        payload: Dict[str, Any],
        authorization: Optional[str],
        x_mfa_token: Optional[str] = None,
        x_trace_id: Optional[str] = None,
        x_correlation_id: Optional[str] = None,
        x_request_id: Optional[str] = None,
        x_confirm_token: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        route: str = _FINAL_COMMAND_ROUTE,
        source_route: Optional[str] = None,
        foundation_raw_payload: Optional[Dict[str, Any]] = None,
        audit_extra: Optional[Dict[str, Any]] = None,
        extra_precondition: Optional[Callable[[OperatorIdentity, OperatorCommand], None]] = None,
        enqueue: bool = True,
        include_durable_meta: bool = False,
        response_deprecation: Optional[Dict[str, Any]] = None,
    ) -> Any:
        identity = self.extract_identity(authorization, mfa_token=x_mfa_token)
        payload = canonicalize_wrapped_payload(payload)
        cmd = normalize_operator_command_payload(payload)
        from .retired import reject_unowned_action
        reject_unowned_action(cmd)
        if cmd.command in {CommandType.INCIDENT_ACTION, CommandType.RISK_ALERT_ACTION, CommandType.ALERT_ACKNOWLEDGE}:
            if getattr(identity, "token_kind", "") == "stub":
                try:
                    bound_tenant({}, None, authorization)
                except ActionUnavailableError as exc:
                    # Owners bind the caller tenant at execution; refuse now rather than admit a command that must fail.
                    raise self._raise_error(
                        403, ErrorCode.FORBIDDEN, "Tenant access denied",
                        "Caller has no verified tenant scope", precondition_failed="tenant_scope",
                    ) from exc
            try:
                cmd.params = bind_incident_route_target(
                    cmd.command.value, cmd.target.type.value, cmd.target.id,
                    str(cmd.action or cmd.params.get("action_id") or cmd.command.value), cmd.params,
                )
            except IncidentRouteRejected as exc:
                raise self._raise_error(
                    422, ErrorCode.OPERATION_NOT_ALLOWED,
                    "Action target mismatch" if exc.precondition == "route_target_mismatch" else "Action unavailable",
                    str(exc), precondition_failed=exc.precondition,
                ) from exc

        candidate_key = str(idempotency_key or "").strip() or None
        foundation_context = build_foundation_command_context(
            cmd=cmd,
            identity=identity,
            raw_payload=(
                foundation_raw_payload
                if foundation_raw_payload is not None
                else payload
            ),
            trace_id=x_trace_id,
            correlation_id=x_correlation_id,
            request_id=x_request_id,
            idempotency_key=candidate_key,
            route=route,
            source_route=source_route,
        )

        try:
            resolved_key = resolve_final_idempotency_key(idempotency_key)
            reject_body_idempotency_key(payload)
            reject_server_managed_rebalance_evidence_command(cmd)
            if extra_precondition is not None:
                extra_precondition(identity, cmd)
            validate_audit_context(cmd)
            trusted_tenant = self._trusted_tenant_for_identity(identity)
            if trusted_tenant:
                nested_payload = cmd.params.get("payload") if isinstance(cmd.params.get("payload"), dict) else {}
                for container in (cmd.params, nested_payload):
                    for tenant_key in ("tenant_id", "tenant", "tenantId"):
                        raw_claimed = container.get(tenant_key)
                        claimed_tenant = str(raw_claimed or "").strip() if raw_claimed is not None else ""
                        if claimed_tenant and claimed_tenant != trusted_tenant:
                            log.warning(
                                "Command tenant mismatch refused: operator_id=%s verified_tenant=%s claimed_tenant=%s command=%s",
                                identity.operator_id,
                                trusted_tenant,
                                claimed_tenant,
                                cmd.command.value,
                            )
                            raise self._raise_error(
                                403,
                                ErrorCode.TENANT_MISMATCH,
                                "Command tenant does not match verified caller tenant",
                                f"Claimed tenant {claimed_tenant!r} does not match verified tenant {trusted_tenant!r}",
                                precondition_failed="tenant_mismatch",
                            )
            validate_capital_authority_target_binding(cmd)
            validate_paper_runtime_authority_target_binding(cmd)
            ensure_live_broker_scope_allowed(cmd, payload)
            validate_drawer_runtime_target(cmd)
            validate_final_command_target_type(cmd)
            validator = self._validators.get(cmd.command)
            if validator:
                validator(cmd.params, identity)
        except HTTPException as exc:
            raise foundation_bff_error(exc, foundation_context=foundation_context) from exc

        store = self.command_store
        if store is None:
            raise self._raise_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Command store is unavailable",
                "CommandStore is not configured",
                precondition_failed="command_store_unconfigured",
            )

        duplicate = store.get_command_by_idempotency_key(
            foundation_context["idempotency_record"].idempotency_key,
            operator_id=identity.operator_id,
        )
        if duplicate:
            duplicate_record = (duplicate.get("foundation") or {}).get("idempotency_record") or {}
            if duplicate_record.get("request_hash") != foundation_context["idempotency_record"].request_hash:
                raise foundation_idempotency_conflict_error(
                    foundation_context=foundation_context,
                    existing_command_id=str(duplicate.get("command_id") or ""),
                )
            assert_duplicate_confirm_token_matches(
                duplicate=duplicate,
                cmd=cmd,
                payload=payload,
                confirm_token=x_confirm_token,
                foundation_context=foundation_context,
            )
            duplicate_status = CommandStatus(
                duplicate.get("status") or CommandStatus.SUBMITTED.value
            )
            if enqueue and retryable_terminal_capital_command(duplicate):
                store.update_status(
                    str(duplicate["command_id"]),
                    CommandStatus.SUBMITTED,
                    audit={"retry_requested_at": self._utc_now()},
                )
                if self._process_command_task and background_tasks and hasattr(background_tasks, "add_task"):
                    background_tasks.add_task(
                        _execute_command_background_task, self._process_command_task, str(duplicate["command_id"])
                    )
                duplicate_status = CommandStatus.SUBMITTED
            if duplicate_status in {CommandStatus.FAILED, CommandStatus.TIMEOUT}:
                # Replay of a command that already reached a terminal failure: return the
                # original command and its recorded failure, not a projection error.
                recorded_error = duplicate.get("error") if isinstance(duplicate.get("error"), dict) else {}
                raise self._raise_error(
                    409,
                    ErrorCode.RESOURCE_CONFLICT,
                    "Command already failed for this Idempotency-Key",
                    str(recorded_error.get("message") or "Command failed"),
                    precondition_failed="idempotent_replay_of_failed_command",
                    suggestion="Submit a new command with a new Idempotency-Key to retry.",
                    details_extra={
                        "command_id": str(duplicate["command_id"]),
                        "status": duplicate_status.value,
                        "failure": recorded_error,
                        "replayed": True,
                    },
                )
            return project_final_command_response(
                command_id=duplicate["command_id"],
                command=cmd.command,
                accepted_at=duplicate.get("submitted_at") or self._utc_now(),
                status=duplicate_status,
                staleness_warning=None,
                meta=command_response_durable_meta(resolved_key, replayed=True)
                if include_durable_meta
                else None,
                deprecation=response_deprecation,
            )

        try:
            precondition_evidence = require_final_command_preconditions(
                cmd=cmd,
                payload=payload,
                confirm_token=x_confirm_token,
                identity=identity,
                correlation_id=foundation_context["trace_context"].correlation_id,
                confirm_token_records_fn=self.confirm_token_records,
                confirm_token_lifecycle_fn=self.confirm_token_lifecycle_payload,
                read_store=self.read_store,
                command_store=store,
            )
        except HTTPException as exc:
            raise foundation_bff_error(exc, foundation_context=foundation_context) from exc

        stored_params = stored_command_params(cmd, identity, payload)
        trusted_tenant = self._trusted_tenant_for_identity(identity)
        if trusted_tenant:
            stored_params["tenant_id"] = trusted_tenant
        stored_params["idempotency_key"] = resolved_key
        stored_params["request_hash"] = foundation_context["idempotency_record"].request_hash
        canonicalize_validated_precondition_evidence(
            stored_params,
            precondition_evidence,
        )

        staleness_warning = self.check_read_surface_state()
        if _truthy_header(payload.get("dryRun") or payload.get("dry_run")) or _truthy_header(os.getenv("BFF_REQUEST_DRY_RUN")):
            command_envelope = foundation_context["command_envelope"]
            dry_run_meta = command_response_dry_run_meta(resolved_key)
            if cmd.command == CommandType.RETIRE_PAPER_PERSONA_CASE:
                dry_run_meta["plan"] = self._plan_paper_persona_case_retirement(
                    cmd, identity, trusted_tenant
                )
            return project_final_command_response(
                command_id=command_envelope.command_id,
                command=cmd.command,
                accepted_at=self._utc_now(),
                status=CommandStatus.SUBMITTED,
                staleness_warning=staleness_warning,
                meta=dry_run_meta,
                deprecation=response_deprecation,
            )

        command_envelope = foundation_context["command_envelope"]
        if trusted_tenant:
            if hasattr(command_envelope, "payload") and isinstance(command_envelope.payload, dict):
                command_envelope.payload["tenant_id"] = trusted_tenant
            elif isinstance(command_envelope, dict) and isinstance(command_envelope.get("payload"), dict):
                command_envelope["payload"]["tenant_id"] = trusted_tenant
        idempotency_record = foundation_context["idempotency_record"]
        idempotency_record = idempotency_record.with_status(
            "succeeded",
            result_ref=f"command:{command_envelope.command_id}",
        )
        foundation_context["idempotency_record"] = idempotency_record
        command_id = command_envelope.command_id
        submitted_at = self._utc_now()
        receipt_dual_write = command_dual_write_receipts(
            command_id=command_id,
            command=cmd.command.value,
            status=ActionCommandStatus.ACCEPTED.value,
            accepted_at=submitted_at,
        )

        auth_context = command_runtime_auth_context(
            command_id=command_id,
            authorization=authorization,
            mfa_token=x_mfa_token,
            identity=identity,
            auth_context_sink=_COMMAND_AUTH_CONTEXT,
        )

        audit_record = {
            "operator_id": identity.operator_id,
            "roles_at_submission": identity.roles,
            "mfa_verified": identity.mfa_verified,
            "reason": cmd.audit_context.reason,
            "incident_id": cmd.audit_context.incident_id,
            "preconditions_checked": [
                "authentication", "authorization", "params_shape", "concurrent_safety"
            ],
            "timestamp": submitted_at,
            "staleness_warning": staleness_warning.model_dump() if staleness_warning else None,
            "auth": auth_context,
            "foundation": serialize_foundation_context(foundation_context),
            "receipt_dual_write": receipt_dual_write,
        }
        if trusted_tenant:
            audit_record["tenant_id"] = trusted_tenant
        if precondition_evidence:
            audit_record["precondition_evidence"] = precondition_evidence
        if audit_extra:
            audit_record.update({key: value for key, value in audit_extra.items() if value is not None})

        serialized_foundation = serialize_foundation_context(foundation_context)
        with store.serialized_transaction():
            duplicate_after_precheck = store.get_command_by_idempotency_key(
                resolved_key,
                operator_id=identity.operator_id,
            )
            if duplicate_after_precheck:
                duplicate_record = (
                    (duplicate_after_precheck.get("foundation") or {})
                    .get("idempotency_record")
                    or {}
                )
                if duplicate_record.get("request_hash") != foundation_context["idempotency_record"].request_hash:
                    raise foundation_idempotency_conflict_error(
                        foundation_context=foundation_context,
                        existing_command_id=str(duplicate_after_precheck.get("command_id") or ""),
                    )
                assert_duplicate_confirm_token_matches(
                    duplicate=duplicate_after_precheck,
                    cmd=cmd,
                    payload=payload,
                    confirm_token=x_confirm_token,
                    foundation_context=foundation_context,
                )
                return project_final_command_response(
                    command_id=duplicate_after_precheck["command_id"],
                    command=cmd.command,
                    accepted_at=duplicate_after_precheck.get("submitted_at") or self._utc_now(),
                    status=CommandStatus(
                        duplicate_after_precheck.get("status")
                        or CommandStatus.SUBMITTED.value
                    ),
                    staleness_warning=None,
                    meta=command_response_durable_meta(resolved_key, replayed=True)
                    if include_durable_meta
                    else None,
                    deprecation=response_deprecation,
                )

            token_id = str(precondition_evidence.get("confirm_token_id") or "").strip()
            if token_id:
                token_state = self.confirm_token_lifecycle_payload(token_id)
                if token_state.get("status") != "created":
                    error = self._raise_error(
                        428,
                        ErrorCode.CONFIRMATION_REQUIRED,
                        "Confirmation token is not valid for this command",
                        "Confirmation token has already been consumed or is invalid",
                        precondition_failed="confirm_token",
                        suggestion="Issue a fresh confirm token bound to this command, target, and operator",
                        details_extra={"confirmToken": token_id, "tokenStatus": token_state.get("status")},
                    )
                    raise foundation_bff_error(error, foundation_context=foundation_context)
                confirmation_id = f"auto-confirm-{command_id}"
                confirmation_request = {
                    "confirm_token": token_id,
                    "command_id": command_id,
                    "confirmation_id": confirmation_id,
                    "confirmed_by": identity.operator_id,
                }
                record, active_after_precheck = store.submit_command_with_confirm_token_redeem_if_no_active_target(
                    command_id=command_id,
                    command_type=cmd.command,
                    target=cmd.target,
                    submitted_at=submitted_at,
                    params=stored_params,
                    audit_context=audit_record,
                    foundation_context=serialized_foundation,
                    confirm_token_id=token_id,
                    confirmation_id=confirmation_id,
                    confirmation_command_id=f"cmd-{uuid.uuid4().hex[:16]}",
                    confirmation_idempotency_key=f"auto-confirm:{command_id}",
                    confirmation_request_hash=stable_json_hash(confirmation_request),
                    operator_id=identity.operator_id,
                )
            else:
                record, active_after_precheck = store.submit_command_if_no_active_target(
                    command_id=command_id,
                    command_type=cmd.command,
                    target=cmd.target,
                    submitted_at=submitted_at,
                    params=stored_params,
                    audit_context=audit_record,
                    foundation_context=serialized_foundation,
                )
        if active_after_precheck:
            error = self._raise_error(
                409, ErrorCode.RESOURCE_CONFLICT,
                "A command is already in flight for this target",
                f"Command {active_after_precheck['command_id']} is currently {active_after_precheck['status']}",
                precondition_failed="concurrent_safety",
                suggestion="Wait for the in-flight command to complete or time out before retrying",
            )
            raise foundation_bff_error(error, foundation_context=foundation_context)
        assert record is not None

        log.info(
            "Accepted final-contract command %s (%s) for %s:%s by operator %s",
            command_id, cmd.command.value, cmd.target.type.value, cmd.target.id, identity.operator_id,
        )

        if enqueue and self._process_command_task and background_tasks and hasattr(background_tasks, "add_task"):
            background_tasks.add_task(_execute_command_background_task, self._process_command_task, command_id)

        return project_final_command_response(
            command_id=command_id,
            command=cmd.command,
            accepted_at=submitted_at,
            status=CommandStatus.SUBMITTED,
            staleness_warning=staleness_warning,
            meta=command_response_durable_meta(resolved_key, replayed=False)
            if include_durable_meta
            else None,
            deprecation=response_deprecation,
        )

    def submit_final_command(
        self,
        background_tasks: Any,
        payload: Dict[str, Any],
        authorization: Optional[str] = None,
        x_mfa_token: Optional[str] = None,
        x_trace_id: Optional[str] = None,
        x_correlation_id: Optional[str] = None,
        x_request_id: Optional[str] = None,
        x_confirm_token: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Any:
        return self._submit_command_admission(
            background_tasks=background_tasks,
            payload=payload,
            authorization=authorization,
            x_mfa_token=x_mfa_token,
            x_trace_id=x_trace_id,
            x_correlation_id=x_correlation_id,
            x_request_id=x_request_id,
            x_confirm_token=x_confirm_token,
            idempotency_key=idempotency_key,
            route="POST /bff/v1/commands",
            include_durable_meta=True,
        )


def _runtime_command_context(
    runtime_id: str,
    incident_id: Optional[str] = None,
    *,
    read_store: Optional[Any] = None,
) -> Dict[str, Optional[str]]:
    effective_store = read_store
    if effective_store is None:
        bff_main = sys.modules.get("services.control_plane.bff.main")
        if bff_main is not None:
            effective_store = getattr(bff_main, "read_store", None)
    runtime_binding = (
        effective_store.get_runtime_binding_by_runtime_id(runtime_id)
        if effective_store and hasattr(effective_store, "get_runtime_binding_by_runtime_id")
        else None
    )
    binding_id = None
    capital_pool_id = None
    artifact_id = None
    artifact_version = None
    plan_id = None

    if runtime_binding:
        binding_id = str(runtime_binding.get("id") or runtime_binding.get("binding_id") or runtime_id)
        capital_pool_id = runtime_binding.get("capital_pool_id")
        artifact_id = runtime_binding.get("artifact_id")
        artifact_version = runtime_binding.get("artifact_version")
        plan_id = runtime_binding.get("plan_id")

    if incident_id and effective_store and hasattr(effective_store, "get_incident"):
        incident = effective_store.get_incident(incident_id)
        if incident and str(incident.get("runtime_id") or "") == runtime_id:
            capital_pool_id = capital_pool_id or incident.get("capital_pool_id")
            artifact_id = artifact_id or incident.get("artifact_id")
            artifact_version = artifact_version or incident.get("artifact_version")

    return {
        "runtime_id": runtime_id,
        "runtime_binding_id": binding_id,
        "capital_pool_id": capital_pool_id,
        "artifact_id": artifact_id,
        "artifact_version": artifact_version,
        "plan_id": plan_id,
    }


def _derive_drawer_execution_params(
    command: CommandType,
    runtime_id: str,
    params: Dict[str, Any],
    *,
    actor_id: Optional[str],
    reason: Optional[str],
    incident_id: Optional[str],
    read_store: Optional[Any] = None,
) -> Dict[str, Any]:
    context = _runtime_command_context(runtime_id, incident_id, read_store=read_store)
    base = {
        "runtime_id": runtime_id,
        "runtime_binding_id": context["runtime_binding_id"],
        "capital_pool_id": context["capital_pool_id"],
        "actor_id": actor_id or "operator-command",
        "reason": reason or "",
        "incident_id": incident_id,
    }

    if command == CommandType.PAUSE_EXECUTION:
        return {
            **base,
            "pause_action": "pause",
            "pause_new_entries": params.get("pause_new_entries"),
            "cancel_open_orders": params.get("cancel_open_orders"),
        }

    if command == CommandType.ISSUE_RISK_OFF:
        if not context["capital_pool_id"]:
            raise ValueError(
                f"Runtime {runtime_id} cannot be routed to a capital pool."
            )
        return {
            **base,
            "scope": "pool",
            "scope_id": context["capital_pool_id"],
            "action_override": "risk_off",
            "trigger_reason": "operator_emergency_stop",
            "reduce_exposure_pct": params.get("reduce_exposure_pct"),
        }

    if command == CommandType.LIQUIDATE_ALL:
        if not context["capital_pool_id"]:
            raise ValueError(
                f"Runtime {runtime_id} cannot be routed to a capital pool."
            )
        return {
            **base,
            "scope": "pool",
            "scope_id": context["capital_pool_id"],
            "action_override": "liquidate",
            "trigger_reason": "operator_emergency_stop",
        }

    if command == CommandType.HARD_ROLLBACK:
        return {
            **base,
            "rollback_target_type": "runtime",
            "target_id": context["runtime_binding_id"],
            "rollback_to_version": params.get("target_artifact_id"),
            "rollback_action_type": "pause_then_replace",
            "target_artifact_id": params.get("target_artifact_id"),
        }

    if not context["capital_pool_id"]:
        raise ValueError(
            f"Runtime {runtime_id} cannot be routed to a capital pool."
        )
    return {
        **base,
        "safe_mode_level": params.get("safe_mode_level"),
        "target_state": "guarded",
    }


def _resolve_execution_params_for_record(
    record: Dict[str, Any],
    *,
    read_store: Optional[Any] = None,
) -> Dict[str, Any]:
    command_type = CommandType(record["type"])
    params = dict(record.get("params") or {})
    if command_type not in _DRAWER_RUNTIME_COMMANDS:
        if command_type in {CommandType.PAUSE_PAPER_RUNTIME, CommandType.RESUME_PAPER_RUNTIME}:
            params.update(entity_type="Runtime", action_id=command_type.value, actionId=command_type.value)
            target = record.get("target") or {}
            rt_id = str(target.get("id") or "").strip()
            params.pop("verified_binding", None)
            params.pop("verified_binding_id", None)
            params.pop("verified_runtime_binding_id", None)
            if rt_id:
                params["runtime_id"] = rt_id
                params["entity_id"] = rt_id
                params.pop("runtimeId", None)
                params.pop("entityId", None)
        elif command_type == CommandType.RETIRE_PAPER_PERSONA_CASE:
            persona_id = str((record.get("target") or {}).get("id") or "").strip()
            audit_reason = str((record.get("audit") or {}).get("reason") or "").strip()
            params.update(
                persona_id=persona_id, entity_type="Persona",
                action_id=command_type.value, actionId=command_type.value,
                reason=audit_reason or params.get("reason"),
            )
        elif command_type == CommandType.ADVANCE_LIFECYCLE:
            evidence = (record.get("audit") or {}).get("precondition_evidence") or {}
            params["confirm_token"] = str(evidence.get("confirm_token_id") or params.get("confirm_token_id") or "")
        elif command_type == CommandType.JOB_ACTION:
            audit = record.get("audit") or {}
            audit_tenant = str(audit.get("tenant_id") or "").strip()
            if audit_tenant:
                params["tenant_id"] = audit_tenant
            audit_operator = str(audit.get("operator_id") or "").strip()
            if audit_operator:
                params["actor_id"] = audit_operator
                params["on_behalf_of"] = audit_operator
            else:
                params.pop("on_behalf_of", None)
            if not str(params.get("reason") or "").strip():
                audit_reason = str(audit.get("reason") or "").strip()
                if audit_reason and audit_reason != command_type.value:
                    params["reason"] = audit_reason
        return params

    target = record.get("target") or {}
    audit = record.get("audit") or {}
    runtime_id = str(target.get("id") or "").strip()
    if not runtime_id:
        raise ValueError(f"{command_type.value} is missing target.id.")

    return _derive_drawer_execution_params(
        command_type,
        runtime_id,
        params,
        actor_id=audit.get("operator_id"),
        reason=audit.get("reason"),
        incident_id=audit.get("incident_id"),
        read_store=read_store,
    )


async def process_command(
    command_id: str,
    *,
    command_store: Optional[Any] = None,
    read_store: Optional[Any] = None,
    resolve_execution_params: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> None:
    """Async command processor that dispatches to the Protected Internal API.
    Records authoritative status, result, and audit data for every execution.
    """
    store = command_store
    if store is None:
        bff_main = sys.modules.get("services.control_plane.bff.main")
        if bff_main is not None:
            store = getattr(bff_main, "command_store", None)
    if store is None:
        log.error("Worker: command store unavailable for command %s", command_id)
        return

    record = store.get_command(command_id)
    if not record:
        log.error("Worker: command %s not found in store", command_id)
        return

    command_type = CommandType(record["type"])
    audit = record.get("audit", {})

    runtime_auth = pop_command_auth_context(command_id)
    auth_token = runtime_auth.get("auth_token") or audit.get("auth_token")
    mfa_token = runtime_auth.get("mfa_token") or audit.get("mfa_token")

    await asyncio.sleep(0.05)
    store.update_status(command_id, CommandStatus.PROCESSING)

    resolver = resolve_execution_params or (lambda rec: _resolve_execution_params_for_record(rec, read_store=read_store))
    try:
        execution_params = resolver(record)
    except Exception as exc:
        failed_at = utc_now()
        error = {
            "code": "TARGET_CONTEXT_UNAVAILABLE",
            "message": f"Unable to route command {command_id}: {exc}",
            "started_at": failed_at,
            "failed_at": failed_at,
            "suggestion": (
                "Refresh Pantheon runtime/incident read surfaces or use the secondary control path "
                "until the runtime target can be resolved."
            ),
        }
        audit["execution_completed_at"] = failed_at
        audit["executor"] = "command_executor"
        audit["failure_reason"] = error["message"]
        audit["failure_suggestion"] = error["suggestion"]
        store.update_status(
            command_id,
            CommandStatus.FAILED,
            error=error,
            audit=audit,
        )
        log.warning("Worker: command %s failed during routing resolution: %s", command_id, exc)
        return

    from ..command_executor import execute_command_with_status
    status, result, error = execute_command_with_status(
        command_id, command_type, execution_params,
        auth_token=auth_token, mfa_token=mfa_token,
    )

    audit["execution_completed_at"] = result.get("execution_completed_at") if result else error.get("failed_at") if error else None
    audit["executor"] = "command_executor"
    if result:
        audit["downstream_verified"] = bool(
            result.get("authoritative_readback")
            or result.get("authoritative_capital_readback")
        )
    if error:
        audit["failure_reason"] = error.get("message", "")
        audit["failure_suggestion"] = error.get("suggestion", "")

    store.update_status(
        command_id,
        status,
        result=result,
        error=error,
        audit=audit,
    )

    log.info(
        "Worker: command %s completed with status=%s",
        command_id, status.value,
    )


_process_command_stub = process_command
