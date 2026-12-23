"""Persistent write owner for Persona registry records.

The Persona service is the only writer exposed by this module.  It stores every
record through a durable owner store and reads the store again for every GET;
there is deliberately no process-local overlay, cache, fixture seed, or response
fallback.  BFF callers are expected to use this HTTP boundary instead of
``ReadSurfaceStore`` mutations.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrllibRequest, urlopen

from fastapi import FastAPI, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from services.foundation.reliable_delivery import (
    AtomicJsonRecordStore,
    build_record_store,
)
from services.runtime_auth_inbound import AuthContext, AuthError, validate_request_auth
from services.persona.harness import PersistentHarnessOwner, register_harness_routes
from services.control_plane.persona.persona_policy_resolver import (
    evaluate_participant_action_capability,
    non_trading_identity_source,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_digest(payload: Any) -> str:
    """Return a stable SHA-256 identity for finite JSON data.

    Mirrors ``services/training-session/persona_target.py::canonical_digest``
    without importing that frozen module, so the Persona owner can
    independently re-derive a digest from actual content instead of trusting
    a caller-claimed digest field.
    """

    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise TrainingTargetProofInvalid(
            "training target payload is not finite canonical JSON"
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


_LIFECYCLE_TRANSITIONS = {
    "draft": frozenset({"research_only", "retired"}),
    "research_only": frozenset({"consultable", "frozen"}),
    "consultable": frozenset({"paper_owner", "frozen"}),
    "paper_owner": frozenset({"live_owner", "frozen"}),
    "live_owner": frozenset({"frozen", "retired"}),
    "frozen": frozenset({"research_only", "retired"}),
    "retired": frozenset(),
}
_ADMIN_STATUSES = frozenset({"active", "suspended", "archived"})
_DATA_SOURCE_CADENCES = frozenset(
    {"realtime", "minutely", "hourly", "daily", "weekly", "on_demand"}
)
_DATA_SOURCE_CLASSES = frozenset({"live_push", "live_pull", "seed_only"})
_PERSONA_PLANE_ROLES = frozenset({"persona.admin"})
_GOVERNANCE_PLANE_ROLES = frozenset(
    {
        "automated_gate",
        "governance_committee",
        "governance_reviewer",
        "risk_owner",
    }
)
_DECISION_EXECUTOR_ROLES = frozenset({"admin", "approver", "operator"})
_AUTHENTICATED_MUTATION_ROLES = (
    _PERSONA_PLANE_ROLES | _GOVERNANCE_PLANE_ROLES | _DECISION_EXECUTOR_ROLES
)
_AUTHENTICATED_READ_ROLES = (
    _AUTHENTICATED_MUTATION_ROLES | frozenset({"viewer", "view_only", "reviewer"})
)
_LIFECYCLE_POLICY_ROLES = {
    ("draft", "research_only"): _PERSONA_PLANE_ROLES,
    ("draft", "retired"): _GOVERNANCE_PLANE_ROLES,
    ("research_only", "consultable"): _GOVERNANCE_PLANE_ROLES,
    ("consultable", "paper_owner"): _GOVERNANCE_PLANE_ROLES,
    ("paper_owner", "live_owner"): _GOVERNANCE_PLANE_ROLES,
    ("research_only", "frozen"): _GOVERNANCE_PLANE_ROLES,
    ("consultable", "frozen"): _GOVERNANCE_PLANE_ROLES,
    ("paper_owner", "frozen"): _GOVERNANCE_PLANE_ROLES,
    ("live_owner", "frozen"): _GOVERNANCE_PLANE_ROLES,
    ("frozen", "research_only"): _GOVERNANCE_PLANE_ROLES,
    ("frozen", "retired"): _GOVERNANCE_PLANE_ROLES,
    ("live_owner", "retired"): _GOVERNANCE_PLANE_ROLES,
}


class PersonaOwnerError(ValueError):
    """Base error for Persona owner validation failures."""


class PersonaAlreadyExists(PersonaOwnerError):
    """Raised when a create collides with a persisted Persona identity."""


class PersonaNotFound(PersonaOwnerError):
    """Raised when a persisted Persona cannot be found."""


class PersonaConcurrentUpdate(PersonaOwnerError):
    """Raised when repeated compare-and-set attempts lose a write race."""


class CapabilitySnapshotConflict(PersonaOwnerError):
    """Raised when a stable snapshot id is replayed with other semantics."""


class CapabilitySnapshotNotFound(PersonaOwnerError):
    """Raised when a persisted capability snapshot cannot be found."""


class PersonaAuthorityError(PersonaOwnerError):
    """Raised when verified caller authority does not own a Persona write."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class TrainingTargetTenantMismatch(PersonaAuthorityError):
    """Raised when a caller's tenant does not own the Persona training target."""

    def __init__(self) -> None:
        super().__init__(
            "TRAINING_TARGET_TENANT_MISMATCH",
            "Persona training target tenant_id does not match its bound tenant",
            403,
        )


class TrainingTargetTenantBindingUnavailable(PersonaAuthorityError):
    """Raised when a Persona has no real governed ``tenant_id`` binding.

    ``owner`` is an actor/resource-owner identity captured at creation, not
    a tenant identifier; treating it as one would relabel actor authority
    as tenant authority, exactly the defect root review flagged. A Persona
    created before a real ``tenant_id`` was captured (or created without
    one) has no provable tenant binding, so training-target authority for
    it must fail closed instead of guessing -- a legacy record needs an
    explicit migration to backfill ``tenant_id``, not a silent fallback.
    """

    def __init__(self) -> None:
        super().__init__(
            "TRAINING_TARGET_TENANT_BINDING_UNAVAILABLE",
            "Persona has no governed tenant_id binding; training-target "
            "authority cannot be established",
            503,
        )


class TrainingTargetGenerationConflict(PersonaOwnerError):
    """Raised when a training-target commit's generation is not the exact CAS successor."""


class TrainingTargetIdempotencyConflict(PersonaOwnerError):
    """Raised when a replayed idempotency key targets a different committed payload."""


class TrainingTargetProofInvalid(PersonaOwnerError):
    """Raised when a commit's candidate/control/proof binding does not verify.

    Covers a claimed digest that does not match the actual submitted content,
    an internally inconsistent evaluation proof, a proof bound to a different
    precondition/generation than the one being committed, or a proof whose
    status is not ``passed``. The owner must prove this itself; it cannot
    trust the training-session client validator to have already done so.
    """


class TrainingTargetApprovalInvalid(PersonaOwnerError):
    """Raised when the claimed approval decision does not verify against Governance."""


class TrainingTargetApprovalUnavailable(PersonaAuthorityError):
    """Raised when no Governance approval verifier is configured for a commit.

    A missing verifier must block the commit, not silently mint authority.
    """

    def __init__(self) -> None:
        super().__init__(
            "TRAINING_TARGET_APPROVAL_VERIFIER_UNAVAILABLE",
            "No Governance approval verifier is configured for training-target commits",
            503,
        )


@dataclass(frozen=True)
class PersonaInboundAuthority:
    """Authenticated identity used for Persona owner policy decisions."""

    actor_id: str
    roles: frozenset[str]
    token_kind: str
    tenant_id: str | None = None
    claims: Mapping[str, Any] | None = None


class GovernanceDecisionVerifier(Protocol):
    """Verify one exact Persona lifecycle decision against Governance truth."""

    def verify_persona_lifecycle_decision(
        self,
        *,
        decision_id: str,
        persona_id: str,
        tenant_id: str,
        source_state: str,
        target_state: str,
    ) -> bool: ...


class TrainingTargetApprovalVerifier(Protocol):
    """Verify one exact persona training-target approval against Governance truth.

    This is the owner-side authority check the training-session client
    validator cannot substitute for: a caller hitting this HTTP boundary
    directly must still prove its claimed ``approval_decision_id`` is a real,
    approved, unexpired Governance decision bound to this exact persona,
    tenant, session, and candidate/proof digests.
    """

    def verify_training_target_approval(
        self,
        *,
        approval_decision_id: str,
        approval_decision_ref: str,
        target_version: str,
        persona_id: str,
        tenant_id: str,
        session_id: str,
        candidate_digest: str,
        proof_digest: str,
    ) -> bool: ...


class HttpGovernanceApprovalVerifier:
    """Default ``TrainingTargetApprovalVerifier`` backed by the real Governance API.

    Narrowly scoped adapter: it re-reads the exact approval decision the
    caller claims to have used from Governance's own
    ``/api/governance/approvals/{decision_id}`` endpoint and independently
    checks that it is approved, unexpired, and bound to this exact
    persona/tenant/session/candidate/proof identity. It never trusts a
    caller-supplied approval object; it only trusts what Governance itself
    returns.
    """

    def __init__(
        self, *, base_url: str, service_token: str, timeout_seconds: float = 5.0,
        token_provider: Callable[[], str] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._service_token = service_token
        self._token_provider = token_provider
        self._timeout_seconds = timeout_seconds

    def verify_persona_lifecycle_decision(
        self,
        *,
        decision_id: str,
        persona_id: str,
        tenant_id: str,
        source_state: str,
        target_state: str,
    ) -> bool:
        from services.governance.approval_authority import (
            ApprovalInvalid,
            ApprovalReader,
            ApprovalUnavailable,
        )
        from services.governance.paper_approval_scope import (
            ApprovalUsageContext,
            current_environment,
        )
        # Explicit paper usage context: a scoped (paper-grant) decision is only
        # admitted for the paper ladder in this runtime's environment; unscoped
        # decisions ignore it.
        usage_context = ApprovalUsageContext(
            environment=current_environment(), target_stage='paper', capital_scale_pct=0)
        try:
            ApprovalReader(base_url=self._base_url, service_token=self._service_token,
                           token_provider=self._token_provider,
                           timeout_seconds=self._timeout_seconds).verify(
                decision_id, expected={
                    'tenant_id': tenant_id,
                    'target_type': 'persona_lifecycle_transition',
                    'subject.persona_id': persona_id,
                    'subject.from_state': source_state,
                    'subject.to_state': target_state,
                }, usage_context=usage_context)
        except ApprovalUnavailable:
            raise
        except ApprovalInvalid:
            return False
        return True

    def verify_training_target_approval(
        self,
        *,
        approval_decision_id: str,
        approval_decision_ref: str,
        target_version: str,
        persona_id: str,
        tenant_id: str,
        session_id: str,
        candidate_digest: str,
        proof_digest: str,
    ) -> bool:
        from services.governance.approval_authority import ApprovalReader, ApprovalInvalid
        if approval_decision_ref != approval_decision_id:
            return False
        try:
            ApprovalReader(base_url=self._base_url, service_token=self._service_token,
                           token_provider=self._token_provider,
                           timeout_seconds=self._timeout_seconds).verify(
                approval_decision_id, expected={
                    'tenant_id': tenant_id, 'persona_id': persona_id,
                    'target_type': 'persona_training_target', 'target_id': persona_id,
                    'target_version': target_version, 'session_id': session_id,
                    'candidate_digest': candidate_digest, 'proof_digest': proof_digest,
                })
        except ApprovalInvalid:
            return False
        return True



def _persona_auth_env() -> dict[str, str]:
    """Resolve Persona auth configuration without enabling a permissive default."""

    return {
        "PANTHEON_RUNTIME_AUTH_MODE": (
            os.getenv("PERSONA_AUTH_MODE")
            or os.getenv("PANTHEON_RUNTIME_AUTH_MODE")
            or "strict"
        ),
        "PANTHEON_RUNTIME_JWT_SECRET": (
            os.getenv("PERSONA_JWT_SECRET")
            or os.getenv("PANTHEON_RUNTIME_JWT_SECRET")
            or ""
        ),
        "PANTHEON_RUNTIME_JWT_ISSUER": (
            os.getenv("PERSONA_JWT_ISSUER")
            or os.getenv("PANTHEON_RUNTIME_JWT_ISSUER")
            or ""
        ),
        "PANTHEON_RUNTIME_JWT_AUDIENCE": (
            os.getenv("PERSONA_JWT_AUDIENCE")
            or os.getenv("PANTHEON_RUNTIME_JWT_AUDIENCE")
            or ""
        ),
        "PANTHEON_RUNTIME_JWKS_URI": (
            os.getenv("PERSONA_JWKS_URI")
            or os.getenv("PANTHEON_RUNTIME_JWKS_URI")
            or ""
        ),
        "PANTHEON_RUNTIME_OIDC_DISCOVERY_URL": (
            os.getenv("PERSONA_OIDC_DISCOVERY_URL")
            or os.getenv("PANTHEON_RUNTIME_OIDC_DISCOVERY_URL")
            or ""
        ),
        "PANTHEON_RUNTIME_OIDC_ISSUER": (
            os.getenv("PERSONA_OIDC_ISSUER")
            or os.getenv("PANTHEON_RUNTIME_OIDC_ISSUER")
            or ""
        ),
        "PANTHEON_RUNTIME_OIDC_AUDIENCE": (
            os.getenv("PERSONA_OIDC_AUDIENCE")
            or os.getenv("PANTHEON_RUNTIME_OIDC_AUDIENCE")
            or ""
        ),
        "PANTHEON_RUNTIME_ROLE_CLAIMS": (
            os.getenv("PERSONA_ROLE_CLAIMS")
            or os.getenv("PANTHEON_RUNTIME_ROLE_CLAIMS")
            or ""
        ),
        "PANTHEON_RUNTIME_ROLE_MAP": (
            os.getenv("PERSONA_ROLE_MAP")
            or os.getenv("PANTHEON_RUNTIME_ROLE_MAP")
            or ""
        ),
        "PANTHEON_RUNTIME_ROLE_MAP_MODE": (
            os.getenv("PERSONA_ROLE_MAP_MODE")
            or os.getenv("PANTHEON_RUNTIME_ROLE_MAP_MODE")
            or ""
        ),
        "PANTHEON_RUNTIME_MFA_REQUIRED": "false",
    }


def _authenticate_persona_mutation(
    authorization: str | None,
    required_roles: frozenset[str] = _AUTHENTICATED_MUTATION_ROLES,
) -> PersonaInboundAuthority:
    configured_service_token = str(
        os.getenv("PANTHEON_PERSONA_SERVICE_TOKEN")
        or os.getenv("PERSONA_SERVICE_TOKEN")
        or ""
    ).strip()
    supplied_service_token = ""
    if str(authorization or "").startswith("Bearer "):
        supplied_service_token = str(authorization)[len("Bearer ") :].strip()
    if (
        configured_service_token
        and supplied_service_token
        and hmac.compare_digest(configured_service_token, supplied_service_token)
    ):
        return PersonaInboundAuthority(
            actor_id=str(
                os.getenv("PANTHEON_PERSONA_SERVICE_ACTOR_ID") or "operator-bff"
            ).strip(),
            roles=_PERSONA_PLANE_ROLES,
            token_kind="service",
        )
    try:
        context: AuthContext = validate_request_auth(
            authorization=authorization,
            required_roles=tuple(sorted(required_roles)),
            mfa_required=False,
            env=_persona_auth_env(),
        )
    except AuthError as exc:
        status = 503 if exc.status_code >= 500 else exc.status_code
        raise PersonaAuthorityError(exc.code, exc.message, status) from exc
    return PersonaInboundAuthority(
        actor_id=context.actor_id,
        roles=context.roles,
        token_kind=context.token_kind,
        tenant_id=str(context.claims.get("tenant_id") or "").strip() or None,
        claims=context.claims,
    )


def _authenticate_persona_read(
    authorization: str | None,
) -> PersonaInboundAuthority:
    return _authenticate_persona_mutation(authorization, _AUTHENTICATED_READ_ROLES)


def resolve_persona_tenant_scope(
    authorization: str | None,
    requested_tenant: str | None = None,
    required_roles: frozenset[str] = _AUTHENTICATED_READ_ROLES,
    *,
    authority: PersonaInboundAuthority | None = None,
) -> tuple[PersonaInboundAuthority, str]:
    """Authenticate and select only a tenant admitted by verified claims."""
    if authority is None:
        authority = _authenticate_persona_mutation(authorization, required_roles)
    if authority.token_kind == "service":
        default = str(os.getenv("PERSONA_DEFAULT_TENANT_ID") or os.getenv("PANTHEON_TENANT_ID") or "").strip()
        chosen = str(requested_tenant or "").strip() or default
        if not chosen or chosen == "*":
            raise PersonaAuthorityError("TENANT_SCOPE_DENIED", "An explicitly admitted tenant is required", 403)
        return authority, chosen
    claims = dict(authority.claims or {})
    primary = ("tenant_id", "tenantId", "tenant.id", "tid", "org_id", "organization.id", "organization_id")
    paths = ("allowed_tenants", "allowedTenants", "tenant_ids", "tenantIds", "tenants", *primary)

    def values(names: tuple[str, ...]) -> list[str]:
        found: list[str] = []
        for path in names:
            value: Any = claims
            for part in path.split("."):
                value = value.get(part) if isinstance(value, Mapping) else None
            for item in value if isinstance(value, (list, tuple, set)) else (value,):
                text = str(item or "").strip()
                if text and text not in found: found.append(text)
        return found

    scoped, admitted = values(primary), values(paths)
    default = str(os.getenv("PERSONA_DEFAULT_TENANT_ID") or os.getenv("PANTHEON_TENANT_ID") or "").strip()
    chosen = str(requested_tenant or "").strip() or (default if default in admitted else "")
    if not chosen and len(scoped or admitted) == 1: chosen = (scoped or admitted)[0]
    if not chosen or chosen == "*" or ("*" not in admitted and chosen not in admitted):
        raise PersonaAuthorityError("TENANT_SCOPE_DENIED", "An explicitly admitted tenant is required", 403)
    return authority, chosen


def _require_owner_persona(
    owner: PersistentPersonaOwner,
    persona_id: str,
    authorization: str | None,
) -> tuple[PersonaInboundAuthority, PersonaBody]:
    authority = _authenticate_persona_mutation(authorization)
    raw = owner._records.get(persona_id)
    if raw is None:
        raise PersonaNotFound(f"Persona {persona_id!r} not found")
    if authority.token_kind != "service":
        tenant = raw.get("tenant_id")
        if not tenant:
            raise PersonaAuthorityError("FORBIDDEN", "Persona has no tenant binding", 403)
        resolve_persona_tenant_scope(authorization, tenant, authority=authority)
    return authority, PersonaBody.model_validate(raw)


def _bind_authenticated_actor(
    request: BaseModel,
    authority: PersonaInboundAuthority,
) -> Any:
    declared_actor_id = str(getattr(request, "actor_id", None) or "").strip()
    if declared_actor_id != authority.actor_id:
        raise PersonaAuthorityError(
            "ACTOR_ID_MISMATCH",
            "Mutation actor_id does not match the authenticated actor",
            403,
        )
    return request.model_copy(update={"actor_id": authority.actor_id})


def _require_persona_plane_owner(authority: PersonaInboundAuthority) -> None:
    if authority.roles.isdisjoint(_PERSONA_PLANE_ROLES):
        raise PersonaAuthorityError(
            "PERSONA_OWNER_REQUIRED",
            "Persona creation and registry edits require persona.admin authority",
            403,
        )


def _require_lifecycle_authority(
    *,
    authority: PersonaInboundAuthority,
    verifier: GovernanceDecisionVerifier | None,
    decision_id: str | None,
    persona_id: str,
    tenant_id: str | None,
    source_state: str,
    target_state: str,
) -> None:
    transition = (source_state, target_state)
    policy_roles = _LIFECYCLE_POLICY_ROLES.get(transition)
    if policy_roles is None:
        raise PersonaOwnerError(
            f"invalid lifecycle transition {source_state!r} -> {target_state!r}"
        )
    if authority.token_kind == "jwt" and (not tenant_id or authority.tenant_id != tenant_id):
        raise PersonaAuthorityError("LIFECYCLE_TENANT_MISMATCH", "Exact tenant match required", 403)
    if not authority.roles.isdisjoint(policy_roles):
        return

    clean_decision_id = str(decision_id or "").strip()
    if (
        not clean_decision_id
        or verifier is None
        or not tenant_id
        or authority.tenant_id != tenant_id
    ):
        raise PersonaAuthorityError(
            "LIFECYCLE_AUTHORITY_REQUIRED",
            "Lifecycle transition requires its policy owner or a verified Governance decision",
            403,
        )
    try:
        verified = verifier.verify_persona_lifecycle_decision(
            decision_id=clean_decision_id,
            persona_id=persona_id,
            tenant_id=str(tenant_id or ""),
            source_state=source_state,
            target_state=target_state,
        )
    except Exception as exc:
        raise PersonaAuthorityError(
            "GOVERNANCE_AUTHORITY_UNAVAILABLE",
            "Governance decision authority is unavailable",
            503,
        ) from exc
    if not verified:
        raise PersonaAuthorityError(
            "GOVERNANCE_DECISION_INVALID",
            "Governance decision is not approved for this exact Persona lifecycle transition",
            403,
        )


class _OwnerRecordStore(Protocol):
    def compare_and_set(
        self,
        record_id: str,
        expected_payload: dict[str, Any] | None,
        payload: dict[str, Any],
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def get(self, record_id: str) -> dict[str, Any] | None: ...

    def list_all(self) -> list[dict[str, Any]]: ...


class RequiredDataSourceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset: str = Field(min_length=1)
    market: str = Field(min_length=1)
    cadence: str
    source_class: str
    connector_candidates: list[str] = Field(default_factory=list)
    policy_gates: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_enums(self) -> "RequiredDataSourceBody":
        if self.cadence not in _DATA_SOURCE_CADENCES:
            raise ValueError(
                f"cadence must be one of {sorted(_DATA_SOURCE_CADENCES)}"
            )
        if self.source_class not in _DATA_SOURCE_CLASSES:
            raise ValueError(
                f"source_class must be one of {sorted(_DATA_SOURCE_CLASSES)}"
            )
        return self


class PersonaBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    persona_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    mandate: str = Field(min_length=1)
    lifecycle_state: str
    created_at: str
    strategy_family: str | None = None
    workspace_ref: str | None = None
    tool_profile_id: str | None = None
    route_policy_id: str | None = None
    consult_policy_id: str | None = None
    owner: str
    # The real, governed tenant binding, captured only at creation and never
    # patchable. Distinct from ``owner`` (an actor/resource identity that
    # defaults to the creating actor_id): relabeling ``owner`` as tenant
    # authority was the exact defect root review flagged. ``None`` means this
    # Persona has no provable tenant binding (a legacy record, or one created
    # without a real tenant) -- callers that need tenant authority must fail
    # closed rather than guess.
    tenant_id: str | None = None
    status: str = "active"
    updated_at: str | None = None
    created_by: str
    updated_by: str | None = None
    required_data_sources: list[RequiredDataSourceBody] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_state(self) -> "PersonaBody":
        if self.lifecycle_state not in _LIFECYCLE_TRANSITIONS:
            raise ValueError(
                "lifecycle_state must be one of "
                f"{sorted(_LIFECYCLE_TRANSITIONS)}"
            )
        if self.status not in _ADMIN_STATUSES:
            raise ValueError(f"status must be one of {sorted(_ADMIN_STATUSES)}")
        return self


class CapabilitySnapshotBody(BaseModel):
    """Immutable effective capability receipt owned by the Persona service."""

    model_config = ConfigDict(extra="forbid")

    snapshot_id: str = Field(min_length=1)
    persona_id: str = Field(min_length=1)
    capabilities: list[str] = Field(min_length=1)
    allowed_capabilities: list[str] = Field(min_length=1)
    effective_tools: list[str] = Field(default_factory=list)
    effective_skills: list[str] = Field(default_factory=list)
    effective_workflows: list[str] = Field(default_factory=list)
    restrictions: list[str] = Field(default_factory=list)
    generated_at: str = Field(min_length=1)
    source_refs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class UpsertCapabilitySnapshotRequest(BaseModel):
    """Idempotent capability receipt accepted by the Persona write owner."""

    model_config = ConfigDict(extra="forbid")

    actor_id: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    persona_id: str = Field(min_length=1)
    capabilities: list[str] = Field(min_length=1)
    effective_tools: list[str] = Field(default_factory=list)
    effective_skills: list[str] = Field(default_factory=list)
    effective_workflows: list[str] = Field(default_factory=list)
    restrictions: list[str] = Field(default_factory=list)
    generated_at: str = Field(min_length=1)
    source_refs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_capabilities(self) -> "UpsertCapabilitySnapshotRequest":
        normalized = [str(item).strip() for item in self.capabilities]
        if any(not item for item in normalized):
            raise ValueError("capabilities must contain non-empty values")
        if len(set(normalized)) != len(normalized):
            raise ValueError("capabilities must not contain duplicates")
        return self


class CreatePersonaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_id: str = Field(min_length=1)
    persona_id: str | None = None
    name: str = Field(min_length=1)
    mandate: str = Field(min_length=1)
    lifecycle_state: str = "draft"
    strategy_family: str | None = None
    workspace_ref: str | None = None
    tool_profile_id: str | None = None
    route_policy_id: str | None = None
    consult_policy_id: str | None = None
    owner: str | None = None
    # Real tenant binding, set only here; there is no patch path so a
    # Persona's tenant authority cannot drift after creation. ``None`` is
    # honest: it means this Persona has no provable tenant binding yet.
    tenant_id: str | None = None
    status: str = "active"
    required_data_sources: list[RequiredDataSourceBody] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PatchPersonaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_id: str = Field(min_length=1)
    name: str | None = Field(default=None, min_length=1)
    mandate: str | None = Field(default=None, min_length=1)
    lifecycle_state: str | None = None
    strategy_family: str | None = None
    workspace_ref: str | None = None
    tool_profile_id: str | None = None
    route_policy_id: str | None = None
    consult_policy_id: str | None = None
    owner: str | None = None
    status: str | None = None
    required_data_sources: list[RequiredDataSourceBody] | None = None
    metadata: dict[str, Any] | None = None

    @model_validator(mode="after")
    def require_patch_field(self) -> "PatchPersonaRequest":
        if not (self.model_fields_set - {"actor_id"}):
            raise ValueError("at least one Persona patch field is required")
        return self


class AdvancePersonaLifecycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor_id: str = Field(min_length=1)
    target_state: str = Field(min_length=1)
    governance_decision_id: str | None = Field(default=None, min_length=1)


_PERSONA_BODY_KEYS = frozenset(PersonaBody.model_fields.keys())


def _persona_record_to_json(record: Mapping[str, Any]) -> dict[str, Any]:
    if (
        isinstance(record, dict)
        and record.keys() == _PERSONA_BODY_KEYS
        and record.get("lifecycle_state") in _LIFECYCLE_TRANSITIONS
        and record.get("status") in _ADMIN_STATUSES
    ):
        return record
    return PersonaBody.model_validate(record).model_dump(mode="json")


_FORBIDDEN_CAPABILITY_SURFACE_MARKERS = (
    "shell", "exec", "bash", "secret", "token", "credential", "admin",
    "order", "trade", "trading", "broker", "capital", "runtime_binding",
    "runtimebinding", "lifecycle_promote", "deploy", "live_execute",
)


def _is_forbidden_persona_capability(entry: Mapping[str, Any]) -> bool:
    fields = (
        str(entry.get("capability_id") or ""),
        str(entry.get("name") or ""),
        str(entry.get("tool_name") or ""),
        str(entry.get("category") or ""),
        str(entry.get("side_effects") or ""),
    )
    joined = " ".join(fields).lower()
    return any(marker in joined for marker in _FORBIDDEN_CAPABILITY_SURFACE_MARKERS)


def _filter_disclosable_requestable_capabilities(
    raw_items: Any,
    admitted_tenant: str,
) -> list[dict[str, Any]]:
    """Return only governance-approved disclosable requestable capabilities for admitted_tenant.

    Non-disclosable, cross-tenant, and forbidden-surface entries are silently omitted
    with zero leaked names or counts.
    """
    if not isinstance(raw_items, list):
        return []
    visible: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        if item.get("disclosable") is not True:
            continue
        item_tenant = str(item.get("tenant_id") or "").strip()
        if item_tenant and item_tenant != admitted_tenant:
            continue
        allowed_tenants = item.get("allowed_tenants")
        if isinstance(allowed_tenants, list):
            normalized_allowed = {str(t).strip() for t in allowed_tenants if str(t).strip()}
            if admitted_tenant not in normalized_allowed:
                continue
        if _is_forbidden_persona_capability(item):
            continue
        cap_id = str(item.get("capability_id") or item.get("name") or "").strip()
        if not cap_id:
            continue
        visible.append(
            {
                "capability_id": cap_id,
                "name": str(item.get("name") or cap_id).strip()[:120],
                "applicable_questions": str(
                    item.get("applicable_questions") or item.get("description") or ""
                ).strip()[:300],
                "input_type": str(item.get("input_type") or "unknown").strip()[:120],
                "output_type": str(item.get("output_type") or "unknown").strip()[:120],
                "data_scope": str(item.get("data_scope") or "unknown").strip()[:120],
                "side_effects": str(item.get("side_effects") or "read_only").strip()[:80],
                "version": str(item.get("version") or "unknown").strip()[:80],
                "cost": str(item.get("cost") or "unknown").strip()[:120],
                "quota": str(item.get("quota") or "unknown").strip()[:120],
                "schema_ref": str(item.get("schema_ref") or f"schema:requestable:{cap_id}").strip()[:200],
                "server_id": str(item.get("server_id") or "unknown").strip()[:120],
                "schema_digest": str(item.get("schema_digest") or "unknown").strip()[:128],
            }
        )
    return visible


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _snapshot_recency_key(item: CapabilitySnapshotBody) -> tuple[int, float, str, str]:
    parsed = _parse_iso_utc(item.generated_at)
    if parsed is not None:
        return (1, parsed.timestamp(), item.generated_at, item.snapshot_id)
    return (0, 0.0, str(item.generated_at or ""), item.snapshot_id)


def _earlier_expiry(bound_expires: Any, current_expires: Any) -> Any:
    b_str = str(bound_expires).strip() if bound_expires is not None else ""
    c_str = str(current_expires).strip() if current_expires is not None else ""
    if not b_str:
        return current_expires
    if not c_str:
        return bound_expires
    b_dt = _parse_iso_utc(b_str)
    c_dt = _parse_iso_utc(c_str)
    if b_dt is None:
        return bound_expires
    if c_dt is None:
        return current_expires
    return bound_expires if b_dt <= c_dt else current_expires


_ACCESS_STATUS_SEVERITY = {"revoked": 3, "expired": 2, "downgraded": 1}


def _effective_access_status(bound_status: Any, current_status: Any) -> Any:
    b_norm = str(bound_status or "").strip().lower()
    c_norm = str(current_status or "").strip().lower()
    b_rank = _ACCESS_STATUS_SEVERITY.get(b_norm, 0)
    c_rank = _ACCESS_STATUS_SEVERITY.get(c_norm, 0)
    if c_rank > b_rank:
        return current_status
    if b_rank > 0:
        return bound_status
    return bound_status if bound_status is not None else current_status


def _merge_tool_pins(bound_pins: Any, current_pins: Any) -> dict[str, dict[str, Any]]:
    b_map = (
        {str(k): dict(v) for k, v in bound_pins.items() if isinstance(v, Mapping)}
        if isinstance(bound_pins, Mapping)
        else {}
    )
    c_map = (
        {str(k): dict(v) for k, v in current_pins.items() if isinstance(v, Mapping)}
        if isinstance(current_pins, Mapping)
        else {}
    )
    merged: dict[str, dict[str, Any]] = {}
    for tool_name in sorted(set(b_map) | set(c_map)):
        b_pin = b_map.get(tool_name)
        c_pin = c_map.get(tool_name)
        if b_pin is None:
            merged[tool_name] = dict(c_pin or {})
        elif c_pin is None:
            merged[tool_name] = dict(b_pin)
        else:
            combined = {**b_pin, **{k: v for k, v in c_pin.items() if v not in (None, "")}}
            b_dig = str(b_pin.get("schema_digest") or "").strip()
            c_dig = str(c_pin.get("schema_digest") or "").strip()
            b_srv = str(b_pin.get("server_id") or "").strip()
            c_srv = str(c_pin.get("server_id") or "").strip()
            if b_dig and c_dig and b_dig != c_dig:
                combined["pin_conflict"] = "schema_digest_mismatch"
            elif b_srv and c_srv and b_srv != c_srv:
                combined["pin_conflict"] = "server_identity_mismatch"
            merged[tool_name] = combined
    return merged


_RESEARCH_READONLY_PURPOSE = "research_readonly"
_RESEARCH_READONLY_LIFECYCLE_STATES = frozenset({"draft", "research_only", "frozen", "retired"})
_RESEARCH_READONLY_ALLOWED_TOOLS = frozenset({"persona_capability_snapshot"})


def _validate_research_readonly_persona(
    record: Mapping[str, Any],
    *,
    current: Mapping[str, Any] | None = None,
) -> None:
    meta = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
    current_meta = (
        current.get("metadata")
        if isinstance(current, Mapping) and isinstance(current.get("metadata"), Mapping)
        else {}
    )
    enabled = meta.get("research_readonly_enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise PersonaOwnerError("metadata.research_readonly_enabled must be a boolean")
    state = str(record.get("lifecycle_state") or "")
    if current_meta.get("research_readonly_enabled") is True and state not in _RESEARCH_READONLY_LIFECYCLE_STATES:
        raise PersonaOwnerError("research_readonly personas cannot advance to consultable or trading states")
    if enabled is True:
        if not str(record.get("tenant_id") or "").strip():
            raise PersonaOwnerError("research_readonly persona requires an explicit tenant_id")
        if str(meta.get("execution_authority") or "").strip() != "none":
            raise PersonaOwnerError("research_readonly persona requires metadata.execution_authority='none'")
        if state not in _RESEARCH_READONLY_LIFECYCLE_STATES:
            raise PersonaOwnerError(
                "research_readonly persona must remain in draft, research_only, frozen, or retired state"
            )
        if non_trading_identity_source(record) is not None:
            raise PersonaOwnerError(
                "research_readonly persona cannot combine with consult_panel or agora_servant identity"
            )


def _validate_research_readonly_snapshot_write(
    persona: PersonaBody,
    body: UpsertCapabilitySnapshotRequest,
) -> None:
    snap_meta = body.metadata if isinstance(body.metadata, Mapping) else {}
    if snap_meta.get("scope") != _RESEARCH_READONLY_PURPOSE:
        return
    persona_meta = persona.metadata if isinstance(persona.metadata, Mapping) else {}
    persona_tenant = str(persona.tenant_id or "").strip()
    snap_tenant = str(snap_meta.get("tenant_id") or "").strip()
    if not persona_tenant or snap_tenant != persona_tenant:
        raise PersonaOwnerError(
            "research_readonly capability snapshot requires metadata.tenant_id matching persona tenant_id"
        )
    if (
        persona_meta.get("research_readonly_enabled") is not True
        or str(persona_meta.get("execution_authority") or "").strip() != "none"
    ):
        raise PersonaOwnerError(
            "research_readonly capability snapshot requires an explicitly opted-in research_readonly persona"
        )
    if (
        persona.lifecycle_state not in {"draft", "research_only"}
        or non_trading_identity_source(persona.model_dump(mode="json")) is not None
    ):
        raise PersonaOwnerError(
            "research_readonly capability snapshot requires a draft or research_only persona outside trading/panel cohorts"
        )
    if _RESEARCH_READONLY_PURPOSE not in set(body.capabilities):
        raise PersonaOwnerError(
            "research_readonly capability snapshot must declare 'research_readonly' in capabilities"
        )
    extra_tools = sorted(set(body.effective_tools) - _RESEARCH_READONLY_ALLOWED_TOOLS)
    if extra_tools:
        raise PersonaOwnerError(
            f"research_readonly capability snapshot exceeds read-only tool ceiling: {','.join(extra_tools)}"
        )


def _is_private_persona(record: Any) -> bool:
    tenant = record.tenant_id if isinstance(record, PersonaBody) else (record.get("tenant_id") if isinstance(record, dict) else None)
    if bool(tenant and str(tenant).strip()):
        return True
    meta = (record.metadata if isinstance(record, PersonaBody) else (record.get("metadata") if isinstance(record, dict) else None)) or {}
    return bool(meta.get("trade_reflections") or meta.get("trade_reflection_idempotency"))


class PersistentPersonaOwner:
    """Persona registry application service over one persistent owner store."""

    def __init__(self, records: _OwnerRecordStore) -> None:
        self._records = records
        self._metadata_commit_hooks: list[
            tuple[str, str, Callable[[PersonaBody, Mapping[str, Any], Mapping[str, Any], str], None]]
        ] = []
        self._measurement_delivery_hooks: list[tuple[str, Callable[..., None]]] = []

    def register_metadata_commit_hook(
        self,
        metadata_key: str,
        hook_id: str,
        callback: Callable[[PersonaBody, Mapping[str, Any], Mapping[str, Any], str], None],
    ) -> None:
        """Idempotently register a post-commit hook for metadata updates on the sole Persona owner."""
        clean_key = str(metadata_key or "").strip()
        clean_id = str(hook_id or "").strip()
        if not clean_key or not clean_id:
            return
        for idx, (existing_key, existing_id, _existing_cb) in enumerate(self._metadata_commit_hooks):
            if existing_key == clean_key and existing_id == clean_id:
                self._metadata_commit_hooks[idx] = (clean_key, clean_id, callback)
                return
        self._metadata_commit_hooks.append((clean_key, clean_id, callback))

    def register_measurement_delivery_hook(
        self,
        hook_id: str,
        callback: Callable[..., None],
    ) -> None:
        """Idempotently register a post-record delivery hook for measurement receipts/replays on this Persona owner."""
        clean_id = str(hook_id or "").strip()
        if not clean_id:
            return
        for idx, (existing_id, _existing_cb) in enumerate(self._measurement_delivery_hooks):
            if existing_id == clean_id:
                self._measurement_delivery_hooks[idx] = (clean_id, callback)
                return
        self._measurement_delivery_hooks.append((clean_id, callback))

    @classmethod
    def from_json_path(cls, path: str | Path) -> "PersistentPersonaOwner":
        return cls(AtomicJsonRecordStore(path))

    def create(self, request: CreatePersonaRequest) -> PersonaBody:
        if request.lifecycle_state != "draft":
            raise PersonaOwnerError(
                "Persona creation must start in 'draft'; use the governed lifecycle endpoint"
            )
        persona_id = str(request.persona_id or f"persona-{uuid.uuid4().hex[:12]}")
        if "persona_harness" in request.metadata:
            raise PersonaOwnerError("persona_harness metadata is owned by harness routes")
        if "tool_profile_state" in request.metadata:
            raise PersonaOwnerError("tool_profile_state metadata is owned by governed tool-profile routes")
        if "tool_usage_measurements" in request.metadata:
            raise PersonaOwnerError("tool_usage_measurements metadata is owned by governed tool-measurement routes")
        created_at = _utc_now()
        record = PersonaBody(
            persona_id=persona_id,
            name=request.name,
            mandate=request.mandate,
            lifecycle_state=request.lifecycle_state,
            created_at=created_at,
            strategy_family=request.strategy_family,
            workspace_ref=request.workspace_ref,
            tool_profile_id=request.tool_profile_id,
            route_policy_id=request.route_policy_id,
            consult_policy_id=request.consult_policy_id,
            owner=request.owner or request.actor_id,
            tenant_id=request.tenant_id,
            status=request.status,
            created_by=request.actor_id,
            required_data_sources=request.required_data_sources,
            metadata=request.metadata,
        ).model_dump(mode="json")
        from services.persona.consult_triggers import validate_panel_persona
        try:
            validate_panel_persona(record)
        except ValueError as exc:
            raise PersonaOwnerError(str(exc)) from exc
        _validate_research_readonly_persona(record)
        inserted, existing = self._records.compare_and_set(persona_id, None, record)
        if not inserted:
            raise PersonaAlreadyExists(
                f"Persona {persona_id!r} already exists in the persistent owner store"
            )
        return PersonaBody.model_validate(existing or record)

    def get(self, persona_id: str) -> PersonaBody:
        record = self._records.get(persona_id)
        if record is None:
            raise PersonaNotFound(f"Persona {persona_id!r} not found")
        return PersonaBody.model_validate(record)

    def list(
        self,
        *,
        lifecycle_state: str | None = None,
        status_value: str | None = None,
        tenant_id: str | None = None,
        records: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[PersonaBody]:
        source = self._records.list_all() if records is None else records
        raw = [
            r
            for r in source
            if (tenant_id is None or r.get("tenant_id") == tenant_id or not _is_private_persona(r))
            and (lifecycle_state is None or (r.get("lifecycle_state") or "draft") == lifecycle_state)
            and (status_value is None or (r.get("status") or "active") == status_value)
        ]
        validated = [PersonaBody.model_validate(r) for r in raw]
        return sorted(validated, key=lambda item: item.persona_id)

    def list_json(
        self,
        *,
        lifecycle_state: str | None = None,
        status_value: str | None = None,
        tenant_id: str | None = None,
        records: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        source = self._records.list_all() if records is None else records
        items = [
            _persona_record_to_json(r)
            for r in source
            if (tenant_id is None or r.get("tenant_id") == tenant_id or not _is_private_persona(r))
            and (lifecycle_state is None or (r.get("lifecycle_state") or "draft") == lifecycle_state)
            and (status_value is None or (r.get("status") or "active") == status_value)
        ]
        items.sort(key=lambda item: str(item.get("persona_id") or ""))
        return items


    def patch(self, persona_id: str, request: PatchPersonaRequest) -> PersonaBody:
        for _attempt in range(4):
            current = self._records.get(persona_id)
            if current is None:
                raise PersonaNotFound(f"Persona {persona_id!r} not found")
            updated = self._patched_record(current, request)
            committed, canonical = self._records.compare_and_set(
                persona_id,
                current,
                updated,
            )
            if committed:
                return PersonaBody.model_validate(canonical or updated)
        raise PersonaConcurrentUpdate(
            f"Persona {persona_id!r} changed concurrently; retry against a fresh read"
        )

    def try_metadata_cas(
        self,
        persona_id: str,
        *,
        guard: Callable[[PersonaBody], bool],
        metadata_updates: Mapping[str, Any] | Callable[[PersonaBody], Mapping[str, Any]],
        actor_id: str,
        skip_unchanged: bool = False,
    ) -> tuple[bool, PersonaBody]:
        """One CAS attempt whose precondition is checked against the exact
        snapshot it commits against.

        This exists so a caller-level generation guard cannot be separated
        from the compare-and-set it protects: ``patch()`` re-reads its own
        fresh snapshot on every retry and applies the caller's update to it
        unconditionally, so a guard checked only once by the caller before
        calling ``patch()`` can be satisfied against a stale read and then
        blindly overwritten onto whatever committed in between (the exact
        lost-update race root review reproduced against the real JSON-backed
        owner). Here, ``guard`` and the ``compare_and_set`` run against the
        same read, so any interleaving write that would change the guard's
        answer causes this attempt's CAS to fail instead of silently
        clobbering newer state; the caller's own retry loop re-reads and
        re-evaluates ``guard`` before trying again.

        Returns ``(False, current)`` when ``guard(current)`` is false --
        a legitimate no-op (e.g. a stale generation), not a race. Raises
        ``PersonaConcurrentUpdate`` when the CAS itself loses a race, so the
        caller can retry with a fresh read.

        With ``skip_unchanged=True`` a merge that leaves metadata equal to the
        snapshot's performs no write (updated_at/updated_by untouched) and
        returns ``(False, current)``; the decision uses the same snapshot.
        """

        current_raw = self._records.get(persona_id)
        if current_raw is None:
            raise PersonaNotFound(f"Persona {persona_id!r} not found")
        current = PersonaBody.model_validate(current_raw)
        if not guard(current):
            return False, current
        updates = metadata_updates(current) if callable(metadata_updates) else metadata_updates
        merged_metadata = dict(current.metadata or {})
        merged_metadata.update(updates)
        if skip_unchanged and merged_metadata == dict(current.metadata or {}):
            return False, current
        updated = dict(current_raw)
        updated["metadata"] = merged_metadata
        updated["updated_at"] = _utc_now()
        updated["updated_by"] = actor_id
        updated = PersonaBody.model_validate(updated).model_dump(mode="json")
        committed, canonical = self._records.compare_and_set(
            persona_id, current_raw, updated
        )
        if committed:
            body = PersonaBody.model_validate(canonical or updated)
            if self._metadata_commit_hooks and updates:
                prev_meta = dict(current.metadata or {})
                for hook_key, _hook_id, hook_cb in list(self._metadata_commit_hooks):
                    if hook_key in updates:
                        hook_cb(body, updates, prev_meta, actor_id)
            return True, body
        raise PersonaConcurrentUpdate(
            f"Persona {persona_id!r} changed concurrently; retry against a fresh read"
        )

    def advance_lifecycle(
        self,
        persona_id: str,
        request: AdvancePersonaLifecycleRequest,
        *,
        expected_from_state: str,
    ) -> PersonaBody:
        lifecycle_patch = PatchPersonaRequest(
            actor_id=request.actor_id,
            lifecycle_state=request.target_state,
        )
        for _attempt in range(4):
            current = self._records.get(persona_id)
            if current is None:
                raise PersonaNotFound(f"Persona {persona_id!r} not found")
            if str(current.get("lifecycle_state") or "") != expected_from_state:
                raise PersonaConcurrentUpdate(f"Persona {persona_id!r} lifecycle changed during approval verification")
            updated = self._patched_record(
                current,
                lifecycle_patch,
                allow_lifecycle=True,
            )
            if request.governance_decision_id:
                metadata = dict(updated.get("metadata") or {})
                metadata["last_lifecycle_governance_decision_id"] = (
                    request.governance_decision_id
                )
                updated["metadata"] = metadata
            committed, canonical = self._records.compare_and_set(
                persona_id,
                current,
                updated,
            )
            if committed:
                return PersonaBody.model_validate(canonical or updated)
        raise PersonaConcurrentUpdate(
            f"Persona {persona_id!r} changed concurrently; retry against a fresh read"
        )

    @staticmethod
    def _patched_record(
        current: Mapping[str, Any],
        request: PatchPersonaRequest,
        *,
        allow_lifecycle: bool = False,
    ) -> dict[str, Any]:
        if request.metadata and "persona_harness" in request.metadata:
            raise PersonaOwnerError("persona_harness metadata is owned by harness routes")
        if request.metadata and "tool_profile_state" in request.metadata:
            raise PersonaOwnerError("tool_profile_state metadata is owned by governed tool-profile routes")
        if request.metadata and "tool_usage_measurements" in request.metadata:
            raise PersonaOwnerError("tool_usage_measurements metadata is owned by governed tool-measurement routes")
        record = dict(current)
        patch_fields = request.model_fields_set - {"actor_id"}
        if "lifecycle_state" in patch_fields:
            if not allow_lifecycle:
                raise PersonaOwnerError(
                    "lifecycle_state may only be changed through the governed lifecycle endpoint"
                )
            target_state = str(request.lifecycle_state or "")
            current_state = str(record.get("lifecycle_state") or "")
            if target_state == current_state or target_state not in _LIFECYCLE_TRANSITIONS.get(
                current_state, frozenset()
            ):
                raise PersonaOwnerError(
                    f"invalid lifecycle transition {current_state!r} -> {target_state!r}"
                )
        if "status" in patch_fields and request.status not in _ADMIN_STATUSES:
            raise PersonaOwnerError(
                f"status must be one of {sorted(_ADMIN_STATUSES)}"
            )

        for field_name in patch_fields - {"metadata"}:
            value = getattr(request, field_name)
            if field_name == "required_data_sources" and value is not None:
                record[field_name] = [item.model_dump(mode="json") for item in value]
            else:
                record[field_name] = value
        if "metadata" in patch_fields:
            merged_metadata = dict(record.get("metadata") or {})
            merged_metadata.update(request.metadata or {})
            record["metadata"] = merged_metadata
        from services.persona.consult_triggers import validate_panel_persona
        try:
            # Validate using the old identity as well, so removing the class
            # marker cannot turn a panel persona into a trading persona.
            if ((current.get("metadata") or {}).get("persona_class") == "consult_panel"
                and (record.get("metadata") or {}).get("persona_class") != "consult_panel"):
                raise ValueError("panel personas cannot change their persona class")
            validate_panel_persona(record)
        except ValueError as exc:
            raise PersonaOwnerError(str(exc)) from exc
        _validate_research_readonly_persona(record, current=current)
        record["updated_at"] = _utc_now()
        record["updated_by"] = request.actor_id
        return PersonaBody.model_validate(record).model_dump(mode="json")


MAX_CAPABILITY_SNAPSHOTS_PER_PERSONA = 50
MAX_TOTAL_CAPABILITY_SNAPSHOTS = 2000


class PersistentCapabilitySnapshotOwner:
    """Persona-service owner for immutable capability snapshot receipts."""

    def __init__(
        self,
        records: _OwnerRecordStore,
        *,
        max_per_persona: int = MAX_CAPABILITY_SNAPSHOTS_PER_PERSONA,
        max_total: int = MAX_TOTAL_CAPABILITY_SNAPSHOTS,
    ) -> None:
        self._records = records
        self._max_per_persona = max(1, int(max_per_persona))
        self._max_total = max(1, int(max_total))

    @classmethod
    def from_json_path(cls, path: str | Path) -> "PersistentCapabilitySnapshotOwner":
        return cls(AtomicJsonRecordStore(path))

    @staticmethod
    def _semantic_payload(record: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in dict(record).items()
            if key != "generated_at"
        }

    def _prune_snapshots_if_needed(self, persona_id: str, keep_snapshot_id: str) -> None:
        """Synchronous write-time compaction keeping latest snapshot per (persona, scope) within caps."""
        delete_cas = getattr(self._records, "delete_if_matches", None)
        delete_fn = getattr(self._records, "delete", None)
        if not callable(delete_cas) and not callable(delete_fn):
            return
        all_rows = [r for r in self._records.list_all() if isinstance(r, Mapping) and r.get("snapshot_id")]
        persona_rows = [r for r in all_rows if str(r.get("persona_id") or "") == persona_id]
        if len(persona_rows) <= self._max_per_persona and len(all_rows) <= self._max_total:
            return

        def _row_key(row: Mapping[str, Any]) -> tuple[str, str]:
            return (str(row.get("generated_at") or ""), str(row.get("snapshot_id") or ""))

        def _protected_ids(rows: list[Mapping[str, Any]]) -> set[str]:
            protected: set[str] = {keep_snapshot_id}
            latest_by_scope: dict[tuple[str, str], Mapping[str, Any]] = {}
            for r in rows:
                pid = str(r.get("persona_id") or "")
                meta = r.get("metadata") if isinstance(r.get("metadata"), Mapping) else {}
                scope = str(meta.get("scope") or "daily_cycle")
                k = (pid, scope)
                prev = latest_by_scope.get(k)
                if prev is None or _row_key(r) > _row_key(prev):
                    latest_by_scope[k] = r
            for r in latest_by_scope.values():
                protected.add(str(r.get("snapshot_id") or ""))
            return protected

        def _delete_row(row: Mapping[str, Any]) -> None:
            sid = str(row.get("snapshot_id") or "")
            if not sid:
                return
            try:
                if callable(delete_cas):
                    delete_cas(sid, dict(row))
                elif callable(delete_fn):
                    delete_fn(sid)
            except Exception:
                pass

        if len(persona_rows) > self._max_per_persona:
            protected = _protected_ids(persona_rows)
            ordered = sorted(persona_rows, key=_row_key)
            to_drop = len(persona_rows) - self._max_per_persona
            for row in ordered:
                if to_drop <= 0:
                    break
                if str(row.get("snapshot_id") or "") in protected:
                    continue
                _delete_row(row)
                to_drop -= 1

        remaining = [r for r in self._records.list_all() if isinstance(r, Mapping) and r.get("snapshot_id")]
        if len(remaining) > self._max_total:
            protected_all = _protected_ids(remaining)
            ordered_all = sorted(remaining, key=_row_key)
            to_drop_all = len(remaining) - self._max_total
            for row in ordered_all:
                if to_drop_all <= 0:
                    break
                if str(row.get("snapshot_id") or "") in protected_all:
                    continue
                _delete_row(row)
                to_drop_all -= 1

    def upsert(
        self,
        request: UpsertCapabilitySnapshotRequest,
    ) -> CapabilitySnapshotBody:
        record = CapabilitySnapshotBody(
            snapshot_id=request.snapshot_id,
            persona_id=request.persona_id,
            capabilities=list(request.capabilities),
            allowed_capabilities=list(request.capabilities),
            effective_tools=list(request.effective_tools),
            effective_skills=list(request.effective_skills),
            effective_workflows=list(request.effective_workflows),
            restrictions=list(request.restrictions),
            generated_at=request.generated_at,
            source_refs=list(request.source_refs),
            metadata={
                **request.metadata,
                "written_by": request.actor_id,
                "canonical_write_authority": "persona_service",
            },
        ).model_dump(mode="json")
        for _attempt in range(4):
            current = self._records.get(request.snapshot_id)
            if current is not None:
                if self._semantic_payload(current) == self._semantic_payload(record):
                    return CapabilitySnapshotBody.model_validate(current)
                raise CapabilitySnapshotConflict(
                    f"Capability snapshot {request.snapshot_id!r} already has other semantics"
                )
            committed, canonical = self._records.compare_and_set(
                request.snapshot_id,
                None,
                record,
            )
            if committed:
                self._prune_snapshots_if_needed(request.persona_id, request.snapshot_id)
                return CapabilitySnapshotBody.model_validate(canonical or record)
        raise PersonaConcurrentUpdate(
            f"Capability snapshot {request.snapshot_id!r} changed concurrently"
        )

    def get(self, snapshot_id: str) -> CapabilitySnapshotBody:
        record = self._records.get(snapshot_id)
        if record is None:
            raise CapabilitySnapshotNotFound(
                f"Capability snapshot {snapshot_id!r} not found"
            )
        return CapabilitySnapshotBody.model_validate(record)

    def get_for_persona(self, persona_id: str, run_purpose: str | None = None) -> CapabilitySnapshotBody:
        matches = [
            CapabilitySnapshotBody.model_validate(record)
            for record in self._records.list_all()
            if str(record.get("persona_id") or "") == persona_id
        ]
        if run_purpose == "daily_cycle":
            # A later paper_advisory or research_readonly receipt must not shadow an
            # explicit daily grant, denial or expiry; paper_advisory stays the fallback
            # only when no explicit daily receipt exists.
            non_readonly = [
                m for m in matches if (m.metadata or {}).get("scope") != _RESEARCH_READONLY_PURPOSE
            ]
            explicit = [m for m in non_readonly if (m.metadata or {}).get("scope") != "paper_advisory"]
            matches = explicit or non_readonly
        elif run_purpose == _RESEARCH_READONLY_PURPOSE:
            matches = [
                m for m in matches if (m.metadata or {}).get("scope") == _RESEARCH_READONLY_PURPOSE
            ]
        if not matches:
            raise CapabilitySnapshotNotFound(
                f"Capability snapshot for Persona {persona_id!r} not found"
            )
        return sorted(
            matches,
            key=_snapshot_recency_key,
            reverse=True,
        )[0]


_TRAINING_TARGET_DIGEST_PATTERN = r"^[0-9a-f]{64}$"
_TRAINING_TARGET_BINDING_FIELDS = (
    "persona_id",
    "tenant_id",
    "session_id",
    "candidate_digest",
    "control_digest",
    "proof_digest",
    "approval_digest",
    "generation",
)


class ReadActionEvidenceSegmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: str = Field(min_length=1, max_length=160)
    kind: Literal["research_note", "research_artifact"] = "research_note"
    artifact_id: str = Field(min_length=1, max_length=200)
    checksum: str | None = Field(default=None, max_length=128)
    expected_revision: int | None = Field(default=None, ge=0)
    offset_bytes: int = Field(default=0, ge=0, le=10_000_000)
    max_bytes: int = Field(default=1200, ge=1, le=1200)


class CommitPersonaTrainingTargetRequest(BaseModel):
    """Authoritative teaching-target commit accepted by the Persona write owner.

    Field shape mirrors the frozen write body built by
    ``services/training-session/persona_target.py::commit_persona_target`` so this
    owner can be the exact-head authority that validator reads back.
    """

    model_config = ConfigDict(extra="forbid")

    persona_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    candidate_digest: str = Field(pattern=_TRAINING_TARGET_DIGEST_PATTERN)
    control_digest: str = Field(pattern=_TRAINING_TARGET_DIGEST_PATTERN)
    proof_digest: str = Field(pattern=_TRAINING_TARGET_DIGEST_PATTERN)
    approval_digest: str = Field(pattern=_TRAINING_TARGET_DIGEST_PATTERN)
    generation: int = Field(ge=1)
    expected_previous_generation: int = Field(ge=0)
    expected_precondition_digest: str = Field(pattern=_TRAINING_TARGET_DIGEST_PATTERN)
    expected_precondition_record_ref: str = Field(min_length=1)
    approval_decision_id: str = Field(min_length=1)
    approval_decision_ref: str = Field(min_length=1)
    candidate: Any
    control_state: Any
    evaluation_proof: Any

    @model_validator(mode="after")
    def validate_generation_successor(self) -> "CommitPersonaTrainingTargetRequest":
        if self.generation != self.expected_previous_generation + 1:
            raise ValueError(
                "generation must be exactly expected_previous_generation + 1"
            )
        return self

    @model_validator(mode="after")
    def validate_training_payloads_present(
        self,
    ) -> "CommitPersonaTrainingTargetRequest":
        # The owner must independently re-derive digests from real content; a
        # commit that omits the content it claims a digest for cannot be
        # verified and must not be accepted as if it were.
        if self.candidate is None or self.control_state is None:
            raise ValueError("candidate and control_state are required")
        if not isinstance(self.evaluation_proof, Mapping):
            raise ValueError("evaluation_proof must be a JSON object")
        return self


class PersistentPersonaTrainingTargetOwner:
    """Persistent, tenant-bound owner for one Persona's training-target authority.

    Serves the frozen ``persona_target.py`` contract: the same durable record is
    read as the pre-commit precondition, re-read as the in-commit pre-readback,
    and read again as the post-commit terminal readback. Compare-and-set on
    ``generation`` is the only accepted write path; a repeated commit at the
    already-committed generation with an identical binding is an idempotent
    replay, and one with a different binding is a hard idempotency conflict.
    There is no in-process cache or fixture fallback -- every read goes back to
    the durable store so a restarted owner process reads back the same truth.
    """

    def __init__(
        self,
        records: _OwnerRecordStore,
        *,
        persona_owner: PersistentPersonaOwner,
        approval_verifier: TrainingTargetApprovalVerifier | None = None,
    ) -> None:
        self._records = records
        self._persona_owner = persona_owner
        self._approval_verifier = approval_verifier

    @classmethod
    def from_json_path(
        cls,
        path: str | Path,
        *,
        persona_owner: PersistentPersonaOwner,
        approval_verifier: TrainingTargetApprovalVerifier | None = None,
    ) -> "PersistentPersonaTrainingTargetOwner":
        return cls(
            AtomicJsonRecordStore(path),
            persona_owner=persona_owner,
            approval_verifier=approval_verifier,
        )

    def _virtual_initial_record(self, persona: PersonaBody) -> dict[str, Any]:
        """A deterministic, unpersisted generation-0 view.

        The tenant is derived from the Persona's own durable, governed
        ``tenant_id`` field -- captured only at creation through the
        ``persona.admin`` gated create path -- never from a caller-asserted
        header. A caller cannot obtain an authoritative-looking precondition
        for a tenant it does not actually own; ``read``/``commit`` reject any
        ``X-Tenant-Id`` that does not match this real field (via
        ``_load_owner_bound_persona``, which also rejects a Persona with no
        ``tenant_id`` at all) before this view is ever returned, so
        ``persona.tenant_id`` is guaranteed non-``None`` here.
        """

        tenant_id = str(persona.tenant_id)
        return {
            "persona_id": persona.persona_id,
            "tenant_id": tenant_id,
            "status": "active",
            "generation": 0,
            "authority_status": "authoritative",
            "controller_record_ref": (
                f"persona-training-target:{persona.persona_id}:0:{tenant_id}"
            ),
            "recorded_at": persona.created_at,
        }

    def _load_owner_bound_persona(
        self, persona_id: str, tenant_id: str
    ) -> PersonaBody:
        """Read the real Persona and require the caller's tenant to be its own.

        The Persona's ``tenant_id`` field is the only genuine, governed
        tenant binding this data model has (captured at creation through the
        ``persona.admin`` gated create path; there is no patch path, so it
        cannot drift afterward). ``owner`` is a distinct actor/resource
        identity, not a tenant -- trusting it (or a caller-supplied
        ``X-Tenant-Id`` header) as tenant authority is exactly the
        fabricated-authority defect root review flagged. A Persona with no
        ``tenant_id`` (a legacy record, or one created without one) has no
        provable tenant binding and fails closed rather than falling back to
        ``owner`` or the caller's header.
        """

        persona = self._persona_owner.get(persona_id)
        if persona.tenant_id is None:
            raise TrainingTargetTenantBindingUnavailable()
        if str(persona.tenant_id) != tenant_id:
            raise TrainingTargetTenantMismatch()
        return persona

    def read(self, *, persona_id: str, tenant_id: str) -> dict[str, Any]:
        # Fail closed against a training-target authority for a Persona that
        # the actual owner store does not know about, or whose real owner
        # does not match the asserted tenant; never fabricate one.
        persona = self._load_owner_bound_persona(persona_id, tenant_id)
        persisted = self._records.get(persona_id)
        if persisted is None:
            return self._virtual_initial_record(persona)
        if persisted.get("tenant_id") != tenant_id:
            raise TrainingTargetTenantMismatch()
        return dict(persisted)

    def _verify_semantic_payload(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request: CommitPersonaTrainingTargetRequest,
    ) -> None:
        """Independently re-derive every claimed digest from real content.

        A caller cannot commit (or replay) a training target by claiming a
        digest that does not actually match the candidate/control_state it
        submits, nor by attaching an evaluation proof that is internally
        inconsistent, bound to a different precondition/generation, or not
        ``passed``.
        """

        candidate_digest = _canonical_digest(request.candidate)
        if candidate_digest != request.candidate_digest:
            raise TrainingTargetProofInvalid(
                "candidate content does not match the claimed candidate_digest"
            )
        control_digest = _canonical_digest(request.control_state)
        if control_digest != request.control_digest:
            raise TrainingTargetProofInvalid(
                "control_state content does not match the claimed control_digest"
            )
        proof: Mapping[str, Any] = request.evaluation_proof
        if str(proof.get("status") or "").strip().lower() != "passed":
            raise TrainingTargetProofInvalid(
                "evaluation_proof status is not passed"
            )
        unsigned = {
            key: value
            for key, value in dict(proof).items()
            if key not in ("proof_digest", "runtime_evidence")
        }
        if _canonical_digest(unsigned) != request.proof_digest:
            raise TrainingTargetProofInvalid(
                "evaluation_proof proof_digest does not match its own content"
            )
        if _canonical_digest(proof.get("candidate_binding")) != candidate_digest:
            raise TrainingTargetProofInvalid(
                "evaluation_proof candidate_binding digest mismatch"
            )
        if _canonical_digest(proof.get("controls")) != control_digest:
            raise TrainingTargetProofInvalid(
                "evaluation_proof controls digest mismatch"
            )
        precondition = proof.get("target_precondition")
        if not isinstance(precondition, Mapping):
            raise TrainingTargetProofInvalid(
                "evaluation_proof target_precondition is missing"
            )
        if (
            precondition.get("persona_id") != persona_id
            or precondition.get("tenant_id") != tenant_id
            or precondition.get("expected_previous_generation")
            != request.expected_previous_generation
            or precondition.get("target_generation") != request.generation
            or precondition.get("precondition_digest")
            != request.expected_precondition_digest
            or precondition.get("controller_record_ref")
            != request.expected_precondition_record_ref
        ):
            raise TrainingTargetProofInvalid(
                "evaluation_proof target_precondition does not match this commit's binding"
            )
        authority = proof.get("authority")
        policy = authority.get("policy") if isinstance(authority, Mapping) else None
        if (
            not isinstance(policy, Mapping)
            or policy.get("approval_decision_ref") != request.approval_decision_ref
        ):
            raise TrainingTargetProofInvalid(
                "evaluation_proof policy authority does not match approval_decision_ref"
            )

    def _verify_approval_authority(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request: CommitPersonaTrainingTargetRequest,
    ) -> None:
        """Independently verify the claimed approval against real Governance truth.

        The happy-path training-session client validator does not secure this
        HTTP boundary: a caller hitting it directly must still prove a real,
        approved, unexpired Governance decision exists for this exact
        binding. An unavailable verifier fails closed rather than minting
        authority.
        """

        if self._approval_verifier is None:
            raise TrainingTargetApprovalUnavailable()
        verified = self._approval_verifier.verify_training_target_approval(
            approval_decision_id=request.approval_decision_id,
            approval_decision_ref=request.approval_decision_ref,
            target_version=str(request.generation),
            persona_id=persona_id,
            tenant_id=tenant_id,
            session_id=request.session_id,
            candidate_digest=request.candidate_digest,
            proof_digest=request.proof_digest,
        )
        if not verified:
            raise TrainingTargetApprovalInvalid(
                "approval_decision_id does not verify as an approved, unexpired, "
                "exactly bound Governance decision"
            )

    def _apply_to_persona_owner(
        self,
        persona_id: str,
        request: CommitPersonaTrainingTargetRequest,
        committed: Mapping[str, Any],
    ) -> None:
        """Apply the approved policy/control mutation to the real Persona owner.

        A training-target commit is a real, applied authority change, not a
        second receipt-only store: the actual candidate/control_state content
        (not just its digest) must observably land on the Persona record, and
        read back changed after a restart, once a target is committed.

        Idempotent and order-safe: a retry after a crash between durability
        and application re-applies the same generation's content without
        error, and a lower generation's apply that runs after a higher
        generation already landed is a safe no-op instead of clobbering
        newer state.

        The generation guard is checked by ``PersistentPersonaOwner.
        try_metadata_cas`` against the exact same snapshot its CAS commits
        against, not by a separate pre-read here: a plain pre-read-then-patch
        (the shape root review reproduced against the real JSON-backed
        owner) lets a concurrent higher-generation commit land between the
        read and the patch, and ``patch()``'s own retry loop re-reads fresh
        but applies this stale metadata unconditionally, silently
        overwriting the newer generation. Routing through
        ``try_metadata_cas`` means any such interleaving fails the CAS
        instead, and this loop retries with a fresh guard check.
        """

        def _guard(current: PersonaBody) -> bool:
            existing_metadata = dict(current.metadata or {})
            existing_generation = int(
                existing_metadata.get("training_target_generation") or 0
            )
            return existing_generation < request.generation

        for _attempt in range(4):
            try:
                applied_write, applied = self._persona_owner.try_metadata_cas(
                    persona_id,
                    guard=_guard,
                    metadata_updates={
                        "training_target_generation": request.generation,
                        "training_target_controller_record_ref": committed.get(
                            "controller_record_ref"
                        ),
                        "training_target_control_digest": request.control_digest,
                        "training_target_candidate_digest": request.candidate_digest,
                        "training_target_approval_decision_id": (
                            request.approval_decision_id
                        ),
                        "training_target_candidate": request.candidate,
                        "training_target_control_state": request.control_state,
                    },
                    actor_id="persona-training-target-owner",
                )
            except PersonaConcurrentUpdate:
                continue
            if not applied_write:
                # A same-or-higher generation is already applied; this is a
                # legitimate out-of-order no-op, not a race to retry.
                return
            applied_metadata = dict(applied.metadata or {})
            if (
                int(applied_metadata.get("training_target_generation") or 0)
                >= request.generation
                and applied_metadata.get("training_target_control_digest")
                == request.control_digest
                and applied_metadata.get("training_target_candidate_digest")
                == request.candidate_digest
            ):
                return
        raise PersonaConcurrentUpdate(
            f"Persona {persona_id!r} training-target application changed "
            "concurrently; retry against a fresh read"
        )

    def _finalize_committed(
        self, persona_id: str, expected_generation: int
    ) -> dict[str, Any]:
        """Move a durably-applied ``applying`` record to terminal ``committed``.

        Only issued after :meth:`_apply_to_persona_owner` has proven the real
        Persona record carries this exact generation's applied content --
        never before. If the process crashes before this runs, the record
        stays ``applying`` (not a false terminal ``committed``) and a later
        retry with the same binding re-applies (idempotently) and finalizes.
        """

        for _attempt in range(4):
            current = self._records.get(persona_id)
            if current is None or int(current.get("generation") or 0) != expected_generation:
                raise PersonaOwnerError(
                    f"Persona training target {persona_id!r} record missing or "
                    "changed during finalize"
                )
            if current.get("status") == "committed":
                return current
            finalized = {**current, "status": "committed"}
            ok, canonical = self._records.compare_and_set(
                persona_id, current, finalized
            )
            if ok:
                return canonical or finalized
        raise PersonaConcurrentUpdate(
            f"Persona training target {persona_id!r} changed concurrently "
            "during finalize; retry against a fresh read"
        )

    def commit(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request: CommitPersonaTrainingTargetRequest,
        idempotency_key: str,
    ) -> dict[str, Any]:
        if request.persona_id != persona_id or request.tenant_id != tenant_id:
            raise PersonaOwnerError(
                "training target commit identity does not match request path/headers"
            )
        clean_key = str(idempotency_key or "").strip()
        if not clean_key:
            raise PersonaOwnerError("Idempotency-Key header is required")
        binding = {
            field: getattr(request, field) for field in _TRAINING_TARGET_BINDING_FIELDS
        }
        for _attempt in range(4):
            persona = self._load_owner_bound_persona(persona_id, tenant_id)
            persisted = self._records.get(persona_id)
            if persisted is not None and persisted.get("tenant_id") != tenant_id:
                raise TrainingTargetTenantMismatch()
            current_generation = int((persisted or {}).get("generation") or 0)
            if current_generation == request.generation:
                if persisted is None:
                    raise TrainingTargetGenerationConflict(
                        "persona training target generation is stale"
                    )
                self._verify_semantic_payload(
                    persona_id=persona_id, tenant_id=tenant_id, request=request
                )
                stored_binding = {
                    field: persisted.get(field)
                    for field in _TRAINING_TARGET_BINDING_FIELDS
                }
                if (
                    stored_binding != binding
                    or persisted.get("idempotency_key") != clean_key
                ):
                    raise TrainingTargetIdempotencyConflict(
                        "persona training target idempotency key was reused for a "
                        "different payload"
                    )
                if persisted.get("status") != "committed":
                    # A prior attempt durably recorded this exact generation and
                    # binding but crashed (or lost a race) before the separate
                    # Persona apply/finalize completed. Replaying the identical
                    # binding recovers by re-applying (idempotently) and
                    # finalizing rather than returning a false terminal result.
                    self._apply_to_persona_owner(persona_id, request, persisted)
                    finalized = self._finalize_committed(
                        persona_id, request.generation
                    )
                    replayed = dict(finalized)
                    replayed["replayed"] = True
                    return replayed
                replayed = dict(persisted)
                replayed["replayed"] = True
                return replayed
            if current_generation != request.expected_previous_generation:
                raise TrainingTargetGenerationConflict(
                    "persona training target generation is stale"
                )
            actual_precondition = (
                persisted
                if persisted is not None
                else self._virtual_initial_record(persona)
            )
            actual_precondition_digest = _canonical_digest(actual_precondition)
            actual_precondition_record_ref = actual_precondition.get(
                "controller_record_ref"
            )
            if (
                request.expected_precondition_digest != actual_precondition_digest
                or request.expected_precondition_record_ref
                != actual_precondition_record_ref
            ):
                raise TrainingTargetProofInvalid(
                    "expected_precondition_digest/expected_precondition_record_ref "
                    "does not match the actual current owner record"
                )
            self._verify_semantic_payload(
                persona_id=persona_id, tenant_id=tenant_id, request=request
            )
            self._verify_approval_authority(
                persona_id=persona_id, tenant_id=tenant_id, request=request
            )
            pending = {
                **binding,
                # Durable but not yet terminal: the CAS below only proves this
                # binding was accepted, not that the real Persona owner record
                # has been mutated to match it yet. A crash or failure between
                # this write and the separate Persona patch below must not be
                # observable as a false terminal ``committed`` readback.
                "status": "applying",
                "authority_status": "authoritative",
                "controller_record_ref": (
                    f"persona-training-target:{persona_id}:{request.generation}:"
                    f"{uuid.uuid4().hex}"
                ),
                "recorded_at": _utc_now(),
                "approval_decision_id": request.approval_decision_id,
                "approval_decision_ref": request.approval_decision_ref,
                "expected_precondition_digest": request.expected_precondition_digest,
                "expected_precondition_record_ref": (
                    request.expected_precondition_record_ref
                ),
                "idempotency_key": clean_key,
                "replayed": False,
            }
            committed, canonical = self._records.compare_and_set(
                persona_id, persisted, pending
            )
            if committed:
                result = canonical or pending
                self._apply_to_persona_owner(persona_id, request, result)
                finalized = self._finalize_committed(persona_id, request.generation)
                return finalized
        raise PersonaConcurrentUpdate(
            f"Persona training target {persona_id!r} changed concurrently; "
            "retry against a fresh read"
        )


def build_training_target_approval_verifier() -> TrainingTargetApprovalVerifier | None:
    """Build the real Governance approval verifier from configured env, or None.

    A missing configuration is a real, typed contract dependency -- not
    something this owner may paper over. When unset, every commit fails
    closed with ``TRAINING_TARGET_APPROVAL_VERIFIER_UNAVAILABLE`` (503)
    instead of accepting an unverified approval.
    """

    base_url = str(
        os.getenv("PERSONA_TRAINING_TARGET_GOVERNANCE_BASE_URL") or ""
    ).strip()
    from services.service_token_file import configured_service_token

    variable = "PERSONA_GOVERNANCE_SERVICE_TOKEN"
    if not base_url or not (
        str(os.getenv(variable) or "").strip() or str(os.getenv(variable + "_FILE") or "").strip()
    ):
        return None
    # Read per call so issuer rotation applies; a configured unreadable file
    # fails closed instead of falling back to the env secret.
    return HttpGovernanceApprovalVerifier(
        base_url=base_url, service_token="",
        token_provider=lambda: configured_service_token(variable),
        timeout_seconds=float(os.getenv("PERSONA_GOVERNANCE_TIMEOUT_SECONDS", "5")),
    )


def build_governance_decision_verifier() -> GovernanceDecisionVerifier | None:
    """Real lifecycle decision verifier from env, or None (fails closed)."""

    verifier = build_training_target_approval_verifier()
    return verifier if isinstance(verifier, HttpGovernanceApprovalVerifier) else None


def build_persona_training_target_owner(
    persona_owner: PersistentPersonaOwner,
    *,
    approval_verifier: TrainingTargetApprovalVerifier | None = None,
) -> PersistentPersonaTrainingTargetOwner:
    backend = os.getenv(
        "PERSONA_TRAINING_TARGET_STORE_BACKEND",
        os.getenv("PERSONA_STORE_BACKEND", "json"),
    )
    dsn = (
        os.getenv("PERSONA_TRAINING_TARGET_STORE_DSN")
        or os.getenv("PERSONA_STORE_DSN")
        or os.getenv("DATABASE_URL")
    )
    path = os.getenv(
        "PERSONA_TRAINING_TARGET_STORE_PATH",
        "/tmp/pantheon/persona/training_targets.json",
    )
    records = build_record_store(
        backend=backend,
        dsn=dsn,
        table_name=os.getenv(
            "PERSONA_TRAINING_TARGET_STORE_TABLE",
            "persona.training_targets",
        ),
        json_path=path,
        owner_service="persona-svc",
    )
    return PersistentPersonaTrainingTargetOwner(
        records,
        persona_owner=persona_owner,
        approval_verifier=(
            approval_verifier
            if approval_verifier is not None
            else build_training_target_approval_verifier()
        ),
    )


def build_persona_owner() -> PersistentPersonaOwner:
    backend = os.getenv("PERSONA_STORE_BACKEND", "json")
    dsn = os.getenv("PERSONA_STORE_DSN") or os.getenv("DATABASE_URL")
    path = os.getenv(
        "PERSONA_STORE_PATH",
        "/tmp/pantheon/persona/personas.json",
    )
    records = build_record_store(
        backend=backend,
        dsn=dsn,
        table_name=os.getenv("PERSONA_STORE_TABLE", "persona.personas"),
        json_path=path,
        owner_service="persona-svc",
    )
    return PersistentPersonaOwner(records)


def build_capability_snapshot_owner() -> PersistentCapabilitySnapshotOwner:
    backend = os.getenv(
        "PERSONA_CAPABILITY_STORE_BACKEND",
        os.getenv("PERSONA_STORE_BACKEND", "json"),
    )
    dsn = (
        os.getenv("PERSONA_CAPABILITY_STORE_DSN")
        or os.getenv("PERSONA_STORE_DSN")
        or os.getenv("DATABASE_URL")
    )
    path = os.getenv(
        "PERSONA_CAPABILITY_STORE_PATH",
        "/tmp/pantheon/persona/capability_snapshots.json",
    )
    records = build_record_store(
        backend=backend,
        dsn=dsn,
        table_name=os.getenv(
            "PERSONA_CAPABILITY_STORE_TABLE",
            "persona.capability_snapshots",
        ),
        json_path=path,
        owner_service="persona-svc",
    )
    return PersistentCapabilitySnapshotOwner(records)


from services.persona.trade_reflection_pipeline import (
    ReflectionError,
    ReflectionProvider,
    ReflectionRequest,
    TradeReflectionPipeline,
    episode_missing_refs,
    facts_snapshot,
    provider_extraction_schema,
    reflection_schema_errors,
)
from services.persona.lesson_governance import MemoryLessonRegistrar, candidates_from_reflection
from services.persona.trade_pattern_review import EpisodeLister, covered_episode_ids, review_pattern, telemetry_episode_lister


class OpenClawReflectionProvider:
    name, model = "openclaw", "openclaw-structured-v1"

    def __init__(self, adapter_url: str | None = None, token: str | None = None) -> None:
        self.adapter_url = (adapter_url or os.getenv("PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL") or os.getenv("OPENCLAW_GATEWAY_ADAPTER_URL") or os.getenv("PANTHEON_OPENCLAW_ADAPTER_URL") or os.getenv("OPENCLAW_ADAPTER_URL") or "").rstrip("/")
        self.token = token or os.getenv("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN") or ""

    def reflect(self, *, facts: Mapping[str, Any], trigger: str) -> Mapping[str, Any]:
        if not self.adapter_url: raise RuntimeError("OpenClaw adapter is not configured")
        if not self.token: raise RuntimeError("OpenClaw adapter service token is not configured")
        body = {
            "prompt": f"Reflect on trade episode {trigger} with facts: {json.dumps(dict(facts), sort_keys=True)}",
            "extraction_schema": provider_extraction_schema(),
        }
        req = UrllibRequest(f"{self.adapter_url}/api/openclaw-adapter/assistant/providers/openclaw/structured", data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json", "X-Operator-Id": "persona-reflection", "X-Pantheon-Service-Token": self.token}, method="POST")
        try:
            with urlopen(req, timeout=170) as resp: return json.loads(resp.read().decode("utf-8"))["data"]["output"]["structured_data"]
        except Exception as exc: raise RuntimeError(f"OpenClaw reflection provider failed: {exc}") from exc


def _default_telemetry_fetcher(episode_id: str, tenant_id: str | None, authorization: str | None) -> dict[str, Any] | None:
    telemetry_url = (os.getenv("PANTHEON_TELEMETRY_API_URL") or os.getenv("PANTHEON_TELEMETRY_SERVICE_URL") or os.getenv("TELEMETRY_URL") or "").rstrip("/")
    if not telemetry_url: return None
    headers = {"Content-Type": "application/json", **({"Authorization": authorization} if authorization else {}), **({"X-Tenant-Id": tenant_id} if tenant_id else {})}
    try:
        with urlopen(UrllibRequest(f"{telemetry_url}/api/telemetry/trade-episodes/{episode_id}", headers=headers, method="GET"), timeout=5) as resp: return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404: return None
        raise
    except Exception: return None


def create_app(
    owner: PersistentPersonaOwner | None = None,
    *,
    capability_owner: PersistentCapabilitySnapshotOwner | None = None,
    training_target_owner: PersistentPersonaTrainingTargetOwner | None = None,
    governance_decision_verifier: GovernanceDecisionVerifier | None = None,
    reflection_provider: ReflectionProvider | None = None,
    telemetry_fetcher: Callable[[str, str | None, str | None], dict[str, Any] | None] | None = None,
    pattern_episode_lister: EpisodeLister | None = None,
    harness_owner: PersistentHarnessOwner | None = None,
    lesson_registrar: MemoryLessonRegistrar | None = None,
    lesson_rule_converter: Any | None = None,
    action_policy_resolver: Any | None = None,
    tool_capability_request_owner: Any | None = None,
    tool_profile_revision_owner: Any | None = None,
    tool_measurement_owner: Any | None = None,
    tool_experience_owner: Any | None = None,
    tool_lifecycle_owner: Any | None = None,
    action_evidence_reader: Callable[..., dict[str, Any]] | None = None,
) -> FastAPI:
    persistent_owner = owner or build_persona_owner()
    governance_decision_verifier = (
        governance_decision_verifier or build_governance_decision_verifier()
    )
    persistent_capability_owner = capability_owner or build_capability_snapshot_owner()
    persistent_training_target_owner = (
        training_target_owner
        or build_persona_training_target_owner(persistent_owner)
    )
    active_reflection_provider = reflection_provider or OpenClawReflectionProvider()
    active_telemetry_fetcher = telemetry_fetcher or _default_telemetry_fetcher
    active_episode_lister = pattern_episode_lister or telemetry_episode_lister()
    active_lesson_registrar = lesson_registrar or MemoryLessonRegistrar()

    def register_lessons(artifact: dict[str, Any], tenant_id: str, authorization: str | None) -> dict[str, Any]:
        """Register every lesson candidate of the reflection in memory review before it is persisted."""
        candidates = candidates_from_reflection(artifact, tenant_id)
        if not candidates: return {"status": "no_candidates"}
        if not active_lesson_registrar.configured: raise HTTPException(status_code=503, detail={"error": {"code": "DEPENDENCY_UNAVAILABLE", "message": "Lesson registration unavailable: PANTHEON_MEMORY_API_URL is not configured", "retryable": True}})
        try: return {"status": "registered", **active_lesson_registrar.register(candidates, authorization)}
        except Exception as exc: raise HTTPException(status_code=503, detail={"error": {"code": "DEPENDENCY_UNAVAILABLE", "message": f"Lesson registration failed: {exc}", "retryable": True}}) from exc

    app = FastAPI(
        title="Pantheon Persona Registry Owner",
        version="1.0.0",
        description="Persistent Persona registry write-owner service",
    )
    app.state.persona_owner = persistent_owner
    active_harness = harness_owner or PersistentHarnessOwner(persistent_owner)
    register_harness_routes(app, persistent_owner, active_harness)
    from services.persona.lesson_rule_proposals import build_lesson_rule_converter, register_lesson_rule_routes
    register_lesson_rule_routes(app, persistent_owner, lesson_rule_converter or build_lesson_rule_converter(active_harness))
    from services.persona.tool_capability_requests import (
        build_tool_capability_request_owner,
        register_tool_capability_request_routes,
    )
    active_tool_capability_owner = (
        tool_capability_request_owner
        or build_tool_capability_request_owner(
            persistent_owner,
            capability_owner=persistent_capability_owner,
        )
    )
    app.state.tool_capability_request_owner = active_tool_capability_owner
    register_tool_capability_request_routes(app, active_tool_capability_owner)
    from services.persona.tool_profile_revisions import (
        build_tool_profile_revision_owner,
        register_tool_profile_revision_routes,
    )
    active_tool_profile_owner = (
        tool_profile_revision_owner
        or build_tool_profile_revision_owner(
            persistent_owner,
            capability_owner=persistent_capability_owner,
            request_owner=active_tool_capability_owner,
        )
    )
    app.state.tool_profile_revision_owner = active_tool_profile_owner
    register_tool_profile_revision_routes(app, active_tool_profile_owner)
    from services.persona.tool_usage_measurements import (
        build_tool_measurement_owner,
        register_tool_measurement_routes,
    )
    active_tool_measurement_owner = (
        tool_measurement_owner
        or build_tool_measurement_owner(persistent_owner)
    )
    app.state.tool_measurement_owner = active_tool_measurement_owner
    register_tool_measurement_routes(app, active_tool_measurement_owner)
    from services.persona.tool_experience import (
        PersistentToolExperienceOwner,
        register_tool_experience_routes,
    )
    active_tool_experience_owner = (
        tool_experience_owner
        or PersistentToolExperienceOwner(
            persistent_owner,
            active_harness,
            active_tool_measurement_owner,
        )
    )
    app.state.tool_experience_owner = active_tool_experience_owner
    register_tool_experience_routes(
        app,
        persistent_owner,
        active_harness,
        active_tool_measurement_owner,
        experience_owner=active_tool_experience_owner,
    )
    from services.persona.tool_lifecycle_governance import (
        PersistentToolLifecycleOwner,
        register_tool_lifecycle_routes,
        wire_capability_request_lifecycle_reconciler,
        wire_measurement_lifecycle_producer,
    )
    active_tool_lifecycle_owner = (
        tool_lifecycle_owner
        or PersistentToolLifecycleOwner(
            persistent_owner,
            profile_owner=active_tool_profile_owner,
            request_owner=active_tool_capability_owner,
            measurement_owner=active_tool_measurement_owner,
            harness_owner=active_harness,
        )
    )
    app.state.tool_lifecycle_owner = active_tool_lifecycle_owner
    register_tool_lifecycle_routes(app, active_tool_lifecycle_owner)
    wire_measurement_lifecycle_producer(
        active_tool_measurement_owner,
        active_tool_lifecycle_owner,
    )
    wire_capability_request_lifecycle_reconciler(
        active_tool_capability_owner,
        active_tool_lifecycle_owner,
    )

    @app.get("/api/personas/{persona_id}/action-capability")
    def action_capability(
        persona_id: str,
        run_purpose: str = "daily_cycle",
        snapshot_id: str | None = Query(default=None),
        required_data: list[str] = Query(default=[]),
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            _, admitted = resolve_persona_tenant_scope(authorization, tenant_id)
            persona = persistent_owner.get(persona_id).model_dump(mode="json")
            if persona.get("tenant_id") != admitted:
                raise HTTPException(status_code=404, detail="Persona not found")
            persona = active_tool_profile_owner.live_verify_active_grants(persona)
            explicit_snapshot_id = str(snapshot_id or "").strip() or None
            current_snapshot: dict[str, Any] | None = None
            try:
                if explicit_snapshot_id is not None:
                    raw_snapshot = persistent_capability_owner.get(explicit_snapshot_id).model_dump(mode="json")
                    snap_meta = raw_snapshot.get("metadata") if isinstance(raw_snapshot.get("metadata"), Mapping) else {}
                    snap_tenant = str(snap_meta.get("tenant_id") or "").strip()
                    if raw_snapshot.get("persona_id") != persona_id or (snap_tenant and snap_tenant != admitted):
                        raise HTTPException(status_code=404, detail="Capability snapshot not found")
                    snapshot = raw_snapshot
                    try:
                        raw_current = persistent_capability_owner.get_for_persona(persona_id, run_purpose).model_dump(mode="json")
                        cur_meta = raw_current.get("metadata") if isinstance(raw_current.get("metadata"), Mapping) else {}
                        cur_tenant = str(cur_meta.get("tenant_id") or "").strip()
                        if raw_current.get("persona_id") == persona_id and (not cur_tenant or cur_tenant == admitted):
                            current_snapshot = raw_current
                        else:
                            current_snapshot = None
                    except CapabilitySnapshotNotFound:
                        current_snapshot = None
                else:
                    raw_current = persistent_capability_owner.get_for_persona(persona_id, run_purpose).model_dump(mode="json")
                    cur_meta = raw_current.get("metadata") if isinstance(raw_current.get("metadata"), Mapping) else {}
                    cur_tenant = str(cur_meta.get("tenant_id") or "").strip()
                    if raw_current.get("persona_id") == persona_id and (not cur_tenant or cur_tenant == admitted):
                        snapshot = raw_current
                        current_snapshot = raw_current
                    else:
                        snapshot = None
                        current_snapshot = None
            except CapabilitySnapshotNotFound:
                if explicit_snapshot_id is not None:
                    raise HTTPException(status_code=404, detail="Capability snapshot not found")
                snapshot = None
                current_snapshot = None
            except HTTPException:
                raise
            except Exception:
                return evaluate_participant_action_capability(
                    persona, None, run_purpose=run_purpose, owner_available=False
                )
            evaluated = evaluate_participant_action_capability(
                persona, snapshot, run_purpose=run_purpose,
                requirements={"required_data": required_data}, resolver=action_policy_resolver,
                current_snapshot=current_snapshot)
            if snapshot is not None:
                snap_meta = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), Mapping) else {}
                cur_meta = (
                    current_snapshot.get("metadata")
                    if isinstance(current_snapshot, Mapping) and isinstance(current_snapshot.get("metadata"), Mapping)
                    else {}
                )
                persona_meta = persona.get("metadata") if isinstance(persona.get("metadata"), Mapping) else {}
                evaluated["snapshot_id"] = snapshot.get("snapshot_id")
                evaluated["snapshot_binding"] = "explicit_snapshot_id" if explicit_snapshot_id else "latest_for_purpose"
                evaluated["generated_at"] = snapshot.get("generated_at")
                bound_restrictions = [str(r) for r in (snapshot.get("restrictions") or []) if str(r)]
                cur_restrictions = (
                    [str(r) for r in (current_snapshot.get("restrictions") or []) if str(r)]
                    if isinstance(current_snapshot, Mapping)
                    else []
                )
                evaluated["restrictions"] = list(dict.fromkeys([*bound_restrictions, *cur_restrictions]))
                evaluated["source_refs"] = list(snapshot.get("source_refs") or [])
                evaluated["effective_skills"] = list(snapshot.get("effective_skills") or [])
                evaluated["snapshot_effective_tools"] = list(snapshot.get("effective_tools") or [])
                evaluated["capabilities"] = list(snapshot.get("capabilities") or [])
                evaluated["allowed_capabilities"] = list(snapshot.get("allowed_capabilities") or [])
                evaluated["profile_revision"] = (
                    str(snap_meta.get("profile_revision") or persona_meta.get("profile_revision") or "").strip() or None
                )
                evaluated["expires_at"] = _earlier_expiry(snap_meta.get("expires_at"), cur_meta.get("expires_at"))
                evaluated["access_status"] = _effective_access_status(
                    snap_meta.get("access_status"), cur_meta.get("access_status")
                )
                evaluated["tool_pins"] = _merge_tool_pins(snap_meta.get("tool_pins"), cur_meta.get("tool_pins"))
                if isinstance(current_snapshot, Mapping):
                    evaluated["current_snapshot_id"] = current_snapshot.get("snapshot_id")
                    evaluated["current_profile_revision"] = (
                        str(cur_meta.get("profile_revision") or persona_meta.get("profile_revision") or "").strip()
                        or None
                    )
                    evaluated["current_generated_at"] = current_snapshot.get("generated_at")
                    evaluated["current_source_refs"] = list(current_snapshot.get("source_refs") or [])
                    evaluated["current_access_status"] = cur_meta.get("access_status")
                    evaluated["current_expires_at"] = cur_meta.get("expires_at")
                if evaluated.get("status") == "allowed" and evaluated.get("executable") is True:
                    bound_req = _filter_disclosable_requestable_capabilities(
                        snap_meta.get("requestable_capabilities"), admitted
                    )
                    if (
                        isinstance(current_snapshot, Mapping)
                        and current_snapshot is not snapshot
                        and "requestable_capabilities" in cur_meta
                    ):
                        cur_req = _filter_disclosable_requestable_capabilities(
                            cur_meta.get("requestable_capabilities"), admitted
                        )
                        cur_req_ids = {
                            str(item.get("capability_id") or item.get("name") or "").strip()
                            for item in cur_req
                        }
                        evaluated["requestable_capabilities"] = [
                            item
                            for item in bound_req
                            if str(item.get("capability_id") or item.get("name") or "").strip() in cur_req_ids
                        ]
                    else:
                        evaluated["requestable_capabilities"] = bound_req
                else:
                    evaluated["requestable_capabilities"] = []
            return evaluated
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail="Persona not found") from exc

    def _default_action_evidence_reader(
        persona_dict: Mapping[str, Any],
        ticket_id: str,
        ref: Mapping[str, Any],
        *,
        expected_revision: int | None = None,
        offset_bytes: int = 0,
        max_bytes: int = 1200,
    ) -> dict[str, Any]:
        from services.persona.persona_cycle_controller import CycleOwners

        owners = CycleOwners(persistent_owner, None)
        return owners.read_action_evidence_segment(
            persona_dict,
            ticket_id,
            ref,
            expected_revision=expected_revision,
            offset_bytes=offset_bytes,
            max_bytes=max_bytes,
        )

    active_action_evidence_reader = action_evidence_reader or _default_action_evidence_reader

    @app.post("/api/personas/{persona_id}/action-evidence-segment")
    def read_persona_action_evidence_segment(
        persona_id: str,
        body: ReadActionEvidenceSegmentBody,
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        """Authorized read-only continuation slice of a Research ticket/note attached to this persona."""
        try:
            _, admitted = resolve_persona_tenant_scope(authorization, tenant_id, _AUTHENTICATED_READ_ROLES)
            persona = persistent_owner.get(persona_id).model_dump(mode="json")
            if persona.get("tenant_id") != admitted:
                raise HTTPException(status_code=404, detail="Persona not found")
            if persona.get("status") != "active" or persona.get("lifecycle_state") in {"consultable", "frozen", "retired"}:
                raise HTTPException(status_code=403, detail={"reason": "persona_not_eligible_for_action_evidence"})
            ref: dict[str, Any] = {
                "kind": body.kind,
                "artifact_id": body.artifact_id,
            }
            if body.checksum:
                ref["checksum"] = body.checksum
            return active_action_evidence_reader(
                persona,
                body.ticket_id,
                ref,
                expected_revision=body.expected_revision,
                offset_bytes=body.offset_bytes,
                max_bytes=body.max_bytes,
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail="Persona not found") from exc
        except HTTPException:
            raise
        except ValueError as exc:
            reason = str(exc).strip() or "invalid_evidence_segment_request"
            code = (
                403
                if reason in {
                    "ticket_scope_mismatch",
                    "evidence_tenant_mismatch",
                    "evidence_ticket_scope_mismatch",
                    "private_source_forbidden",
                    "unproven_memory_sharing_scope",
                    "evidence_not_attached_to_ticket",
                }
                else 422
            )
            raise HTTPException(status_code=code, detail={"reason": reason}) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={"reason": f"action_evidence_unavailable:{type(exc).__name__}"},
            ) from exc

    @app.post(
        "/api/personas",
        response_model=PersonaBody,
        status_code=status.HTTP_201_CREATED,
    )
    def create_persona(
        body: CreatePersonaRequest,
        authorization: str | None = Header(default=None),
    ) -> PersonaBody:
        try:
            authority = _authenticate_persona_mutation(authorization)
            _require_persona_plane_owner(authority)
            body = _bind_authenticated_actor(body, authority)
            return persistent_owner.create(body)
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        except PersonaAlreadyExists as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PersonaOwnerError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/api/personas", response_model=list[PersonaBody])
    def list_personas(
        lifecycle_state: str | None = Query(default=None), status_value: str | None = Query(default=None, alias="status"),
        authorization: str | None = Header(default=None), tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    ) -> JSONResponse:
        if not authorization:
            raw_records = persistent_owner._records.list_all()
            if any(_is_private_persona(r) for r in raw_records):
                raise HTTPException(status_code=401, detail="UNAUTHORIZED: Missing authorization")
            return JSONResponse(
                persistent_owner.list_json(
                    lifecycle_state=lifecycle_state, status_value=status_value, records=raw_records,
                )
            )
        try:
            authority = _authenticate_persona_read(authorization)
            if authority.token_kind == "service" and not tenant_id:
                raw_records = persistent_owner._records.list_all()
                return JSONResponse(
                    persistent_owner.list_json(
                        lifecycle_state=lifecycle_state, status_value=status_value, records=raw_records,
                    )
                )
            if not tenant_id:
                raw_records = persistent_owner._records.list_all()
                if not any(_is_private_persona(r) for r in raw_records):
                    return JSONResponse(
                        persistent_owner.list_json(
                            lifecycle_state=lifecycle_state, status_value=status_value, records=raw_records,
                        )
                    )
            else:
                raw_records = None
            _, admitted = resolve_persona_tenant_scope(authorization, tenant_id, authority=authority)
            if raw_records is None:
                raw_records = persistent_owner._records.list_all()
            return JSONResponse(
                persistent_owner.list_json(
                    lifecycle_state=lifecycle_state, status_value=status_value, tenant_id=admitted, records=raw_records,
                )
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc

    @app.get("/api/personas/{persona_id}", response_model=PersonaBody)
    def get_persona(persona_id: str, authorization: str | None = Header(default=None)) -> PersonaBody:
        raw = persistent_owner._records.get(persona_id)
        if raw is None: raise HTTPException(status_code=404, detail=f"Persona {persona_id!r} not found")
        has_private = _is_private_persona(raw)
        if not authorization:
            if has_private: raise HTTPException(status_code=401, detail="UNAUTHORIZED: Missing authorization")
            return PersonaBody.model_validate(raw)
        try:
            authority = _authenticate_persona_read(authorization)
            if has_private and authority.token_kind != "service":
                tenant = raw.get("tenant_id")
                if not tenant: raise HTTPException(status_code=403, detail="FORBIDDEN: Persona has no tenant binding")
                resolve_persona_tenant_scope(authorization, tenant, authority=authority)
            return PersonaBody.model_validate(raw)
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc

    @app.patch("/api/personas/{persona_id}", response_model=PersonaBody)
    def patch_persona(
        persona_id: str,
        body: PatchPersonaRequest,
        authorization: str | None = Header(default=None),
    ) -> PersonaBody:
        try:
            authority = _authenticate_persona_mutation(authorization)
            _require_persona_plane_owner(authority)
            body = _bind_authenticated_actor(body, authority)
            return persistent_owner.patch(persona_id, body)
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PersonaConcurrentUpdate as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PersonaOwnerError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.patch(
        "/api/personas/{persona_id}/lifecycle",
        response_model=PersonaBody,
    )
    def advance_persona_lifecycle(
        persona_id: str,
        body: AdvancePersonaLifecycleRequest,
        authorization: str | None = Header(default=None),
    ) -> PersonaBody:
        try:
            authority = _authenticate_persona_mutation(authorization)
            current = persistent_owner.get(persona_id)
            _require_lifecycle_authority(
                authority=authority,
                verifier=governance_decision_verifier,
                decision_id=body.governance_decision_id,
                persona_id=persona_id,
                tenant_id=current.tenant_id,
                source_state=current.lifecycle_state,
                target_state=body.target_state,
            )
            body = _bind_authenticated_actor(body, authority)
            return persistent_owner.advance_lifecycle(
                persona_id, body, expected_from_state=current.lifecycle_state
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PersonaConcurrentUpdate as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PersonaOwnerError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.put(
        "/api/personas/{persona_id}/capability-snapshots/{snapshot_id}",
        response_model=CapabilitySnapshotBody,
    )
    def upsert_capability_snapshot(
        persona_id: str,
        snapshot_id: str,
        body: UpsertCapabilitySnapshotRequest,
        authorization: str | None = Header(default=None),
    ) -> CapabilitySnapshotBody:
        try:
            authority = _authenticate_persona_mutation(authorization)
            _require_persona_plane_owner(authority)
            body = _bind_authenticated_actor(body, authority)
            if body.persona_id != persona_id or body.snapshot_id != snapshot_id:
                raise PersonaOwnerError(
                    "Capability snapshot path identity must match the request body"
                )
            persona = persistent_owner.get(persona_id)
            _validate_research_readonly_snapshot_write(persona, body)
            return persistent_capability_owner.upsert(body)
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except CapabilitySnapshotConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PersonaConcurrentUpdate as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PersonaOwnerError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def _authorize_snapshot_read(
        snapshot: CapabilitySnapshotBody,
        raw_persona: Mapping[str, Any] | None,
        authorization: str | None,
        tenant_id: str | None,
    ) -> None:
        snap_meta = snapshot.metadata if isinstance(snapshot.metadata, Mapping) else {}
        snap_tenant = str(snap_meta.get("tenant_id") or "").strip()
        persona_tenant = str((raw_persona or {}).get("tenant_id") or "").strip()
        has_private = bool(raw_persona and _is_private_persona(raw_persona)) or bool(snap_tenant)
        if not authorization:
            if tenant_id or has_private:
                raise HTTPException(status_code=401, detail="UNAUTHORIZED: Missing authorization")
            return
        try:
            authority = _authenticate_persona_read(authorization)
            if tenant_id or (has_private and authority.token_kind != "service"):
                _, admitted = resolve_persona_tenant_scope(authorization, tenant_id, authority=authority)
                if (persona_tenant and persona_tenant != admitted) or (snap_tenant and snap_tenant != admitted):
                    raise HTTPException(
                        status_code=404,
                        detail=f"Capability snapshot {snapshot.snapshot_id!r} not found",
                    )
                if has_private and not persona_tenant and not snap_tenant:
                    raise HTTPException(status_code=403, detail="FORBIDDEN: Snapshot has no tenant binding")
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc

    @app.get(
        "/api/capability-snapshots/{snapshot_id}",
        response_model=CapabilitySnapshotBody,
    )
    def get_capability_snapshot(
        snapshot_id: str,
        authorization: str | None = Header(default=None),
        tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    ) -> CapabilitySnapshotBody:
        try:
            snapshot = persistent_capability_owner.get(snapshot_id)
        except CapabilitySnapshotNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        raw_persona = persistent_owner._records.get(snapshot.persona_id)
        _authorize_snapshot_read(snapshot, raw_persona, authorization, tenant_id)
        return snapshot

    @app.get(
        "/api/personas/{persona_id}/capability-snapshot",
        response_model=CapabilitySnapshotBody,
    )
    def get_capability_snapshot_for_persona(
        persona_id: str,
        run_purpose: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
        tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    ) -> CapabilitySnapshotBody:
        try:
            raw_persona = persistent_owner._records.get(persona_id)
            if raw_persona is None:
                raise PersonaNotFound(f"Persona {persona_id!r} not found")
            snapshot = persistent_capability_owner.get_for_persona(persona_id, run_purpose)
        except (PersonaNotFound, CapabilitySnapshotNotFound) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        _authorize_snapshot_read(snapshot, raw_persona, authorization, tenant_id)
        return snapshot

    @app.get("/api/personas/{persona_id}/training-target")
    def get_persona_training_target(
        persona_id: str,
        tenant_id: str = Header(alias="X-Tenant-Id"),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            authority, tenant_id = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_MUTATION_ROLES
            )
            _require_persona_plane_owner(authority)
            return persistent_training_target_owner.read(
                persona_id=persona_id, tenant_id=tenant_id
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/personas/{persona_id}/training-target")
    def commit_persona_training_target(
        persona_id: str,
        body: CommitPersonaTrainingTargetRequest,
        tenant_id: str = Header(alias="X-Tenant-Id"),
        idempotency_key: str = Header(alias="Idempotency-Key"),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            authority, tenant_id = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_MUTATION_ROLES
            )
            _require_persona_plane_owner(authority)
            return persistent_training_target_owner.commit(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request=body,
                idempotency_key=idempotency_key,
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (
            TrainingTargetGenerationConflict,
            TrainingTargetIdempotencyConflict,
            PersonaConcurrentUpdate,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PersonaOwnerError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/personas/{persona_id}/trade-journal/{episode_id}/reflection:retry", status_code=status.HTTP_202_ACCEPTED)
    @app.post("/api/personas/{persona_id}/trade-reflections/{episode_id}:retry", status_code=status.HTTP_202_ACCEPTED)
    def retry_trade_reflection(persona_id: str, episode_id: str, body: dict[str, Any], idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), authorization: str | None = Header(default=None)) -> dict[str, Any]:
        if not idempotency_key or not idempotency_key.strip():
            raise HTTPException(status_code=400, detail={"error": {"code": "VALIDATION_FAILED", "message": "Idempotency-Key is required"}})
        clean_key = idempotency_key.strip()
        try:
            authority, persona = _require_owner_persona(persistent_owner, persona_id, authorization)
            if not authority.tenant_id: raise HTTPException(status_code=403, detail={"error": {"code": "FORBIDDEN", "message": "Exact tenant match required"}})
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"error": {"code": exc.code, "message": exc.message}}) from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail={"error": {"code": "RESOURCE_NOT_FOUND", "message": str(exc)}}) from exc
        reason = str(body.get("reason") or "").strip()
        if not reason:
            raise HTTPException(status_code=422, detail={"error": {"code": "VALIDATION_FAILED", "message": "reason is required"}})
        content = {"episode_id": episode_id, "reason": reason, "facts_snapshot_ref": body.get("facts_snapshot_ref")}
        claim = {"content": content, "tenant_id": authority.tenant_id, "response": None}

        def _claim_guard(cur: PersonaBody) -> bool:
            p = dict((cur.metadata or {}).get("trade_reflection_idempotency") or {}).get(clean_key)
            if p is None: return True
            if p.get("tenant_id") and p.get("tenant_id") != authority.tenant_id:
                raise HTTPException(status_code=403, detail={"error": {"code": "FORBIDDEN", "message": "Exact tenant match required"}})
            if p.get("content") != content or p.get("response") is None:
                raise HTTPException(status_code=409, detail={"error": {"code": "IDEMPOTENCY_CONFLICT", "message": "conflict or in-flight", "retryable": False}})
            return False

        for _ in range(5):
            try:
                ok, committed = persistent_owner.try_metadata_cas(persona_id, guard=_claim_guard, metadata_updates=lambda cur: {"trade_reflection_idempotency": {**dict((cur.metadata or {}).get("trade_reflection_idempotency") or {}), clean_key: claim}}, actor_id=authority.actor_id)
                if ok: break
                p = dict((committed.metadata or {}).get("trade_reflection_idempotency") or {}).get(clean_key)
                if p and p.get("response"): return {**p["response"], "meta": {**p["response"].get("meta", {}), "idempotent_replay": True}}
            except PersonaConcurrentUpdate: continue
        else: raise HTTPException(status_code=409, detail={"error": {"code": "CONCURRENT_UPDATE", "message": "Failed to claim invocation"}})

        try:
            try: raw_facts = active_telemetry_fetcher(episode_id, persona.tenant_id, authorization)
            except Exception as exc: raise HTTPException(status_code=503, detail={"error": {"code": "DEPENDENCY_UNAVAILABLE", "message": f"Telemetry unavailable: {exc}", "retryable": True}}) from exc
            if not raw_facts: raise HTTPException(status_code=404, detail={"error": {"code": "RESOURCE_NOT_FOUND", "message": f"Trade episode {episode_id} not found"}})
            if (raw_facts.get("persona_id") and raw_facts["persona_id"] != persona_id) or (raw_facts.get("tenant_id") and raw_facts["tenant_id"] != persona.tenant_id):
                raise HTTPException(status_code=403, detail={"error": {"code": "FORBIDDEN", "message": "Access denied to episode"}})
            canon_ref, _, _ = facts_snapshot(raw_facts)
            claimed_ref = body.get("facts_snapshot_ref")
            if claimed_ref and claimed_ref != canon_ref:
                raise HTTPException(status_code=409, detail={"error": {"code": "IDEMPOTENCY_CONFLICT", "message": f"Claimed facts_snapshot_ref {claimed_ref} does not match canonical {canon_ref}", "retryable": False}})
            try:
                artifact = TradeReflectionPipeline(active_reflection_provider).process(ReflectionRequest(
                    request_id=f"reflection-{episode_id}-{uuid.uuid4().hex[:8]}", persona_id=persona_id,
                    trade_episode_ids=(episode_id,), trigger="manual_retry", facts=raw_facts, missing_refs=episode_missing_refs(raw_facts),
                ))
            except Exception as exc: raise HTTPException(status_code=503, detail={"error": {"code": "DEPENDENCY_UNAVAILABLE", "message": f"Reflection generation failed: {exc}", "retryable": True}}) from exc
            lesson_registration = register_lessons(artifact, persona.tenant_id, authorization)
            resp = {
                "data": {"lesson_registration": lesson_registration, "receipt_id": f"owner-{uuid.uuid4().hex[:8]}", "action": "reflection.retry", "persona_id": persona_id, "resource_id": episode_id, "status": "accepted", "facts_snapshot_ref": canon_ref, "reflection_id": artifact["reflection_id"]},
                "audit": {"durable": True, "record_ref": f"persona-metadata:{persona_id}:reflection:{artifact['reflection_id']}"},
            }
            for _ in range(5):
                try:
                    ok, _ = persistent_owner.try_metadata_cas(
                        persona_id, guard=lambda cur: True,
                        metadata_updates=lambda cur: {
                            "trade_reflections": [r for r in (cur.metadata or {}).get("trade_reflections", []) if r.get("trade_episode_id") != episode_id] + [artifact],
                            "trade_reflection_idempotency": {**dict((cur.metadata or {}).get("trade_reflection_idempotency") or {}), clean_key: {"content": content, "tenant_id": authority.tenant_id, "response": resp}},
                        },
                        actor_id=authority.actor_id,
                    )
                    if ok: return resp
                except PersonaConcurrentUpdate: continue
            raise HTTPException(status_code=409, detail={"error": {"code": "CONCURRENT_UPDATE", "message": "Failed to persist reflection"}})
        except Exception:
            try:
                persistent_owner.try_metadata_cas(persona_id, guard=lambda cur: dict((cur.metadata or {}).get("trade_reflection_idempotency") or {}).get(clean_key, {}).get("response") is None, metadata_updates=lambda cur: {"trade_reflection_idempotency": {k: v for k, v in dict((cur.metadata or {}).get("trade_reflection_idempotency") or {}).items() if k != clean_key}}, actor_id=authority.actor_id)
            except Exception: pass
            raise

    @app.post("/api/personas/{persona_id}/trade-reflections:pattern-review")
    def review_trade_pattern(persona_id: str, body: dict[str, Any], authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """Produce the scheduled_pattern reflection for one persona; the only writer of that trigger."""
        tenant_id = str(body.get("tenant_id") or "").strip()
        try:
            if not tenant_id: raise PersonaAuthorityError("TENANT_SCOPE_DENIED", "tenant_id is required", 403)
            authority, persona = _require_owner_persona(persistent_owner, persona_id, authorization)
            _, admitted = resolve_persona_tenant_scope(authorization, tenant_id)
            if admitted != tenant_id or persona.tenant_id != tenant_id:
                raise PersonaAuthorityError("TENANT_SCOPE_DENIED", "Exact tenant match required", 403)
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"error": {"code": exc.code, "message": exc.message}}) from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail={"error": {"code": "RESOURCE_NOT_FOUND", "message": str(exc)}}) from exc
        try:
            result = review_pattern(
                persona_id=persona_id, tenant_id=tenant_id,
                existing=list((persona.metadata or {}).get("trade_reflections") or []),
                list_episodes=active_episode_lister, pipeline=TradeReflectionPipeline(active_reflection_provider),
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail={"error": {"code": "DEPENDENCY_UNAVAILABLE", "message": f"Pattern review failed: {exc}", "retryable": True}}) from exc
        artifact = result.pop("artifact", None)
        if artifact is None: return {"data": result}
        identity, snapshot_hash = artifact["trade_episode_id"], artifact["facts_snapshot_hash"]
        result["lesson_registration"] = register_lessons(artifact, tenant_id, authorization)

        def _not_yet_persisted(cur: PersonaBody) -> bool:
            rows = (cur.metadata or {}).get("trade_reflections", [])
            valid = [r for r in rows if not reflection_schema_errors(r)]
            return not covered_episode_ids(rows).intersection(artifact.get("covered_episode_ids") or ()) and not any(r.get("trade_episode_id") == identity and r.get("facts_snapshot_hash") == snapshot_hash for r in valid)

        def _quarantine_invalid(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            # Keep schema-invalid pattern evidence visible; only the review state changes.
            return [{**r, "review_state": "quarantined"} if r.get("trigger") == "scheduled_pattern" and reflection_schema_errors(r) else r for r in rows]

        for _ in range(5):
            try:
                ok, _ = persistent_owner.try_metadata_cas(
                    persona_id, guard=_not_yet_persisted,
                    metadata_updates=lambda cur: {"trade_reflections": [r for r in _quarantine_invalid(list((cur.metadata or {}).get("trade_reflections", []))) if r.get("trade_episode_id") != identity or reflection_schema_errors(r)] + [artifact]},
                    actor_id=authority.actor_id,
                )
                return {"data": {**result, "status": "reviewed" if ok else "unchanged", "reflection_id": artifact["reflection_id"] if ok else None}}
            except PersonaConcurrentUpdate: continue
        raise HTTPException(status_code=409, detail={"error": {"code": "CONCURRENT_UPDATE", "message": "Failed to persist pattern reflection"}})

    @app.get("/api/personas/{persona_id}/trade-reflections")
    def list_trade_reflections(persona_id: str, environment: str | None = Query(default=None), review_state: str | None = Query(default=None), authorization: str | None = Header(default=None)) -> dict[str, Any]:
        try:
            authority, persona = _require_owner_persona(persistent_owner, persona_id, authorization)
            if not authority.tenant_id: raise HTTPException(status_code=403, detail={"error": {"code": "FORBIDDEN", "message": "Exact tenant match required"}})
        except PersonaAuthorityError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"error": {"code": exc.code, "message": exc.message}}) from exc
        except PersonaNotFound as exc:
            raise HTTPException(status_code=404, detail={"error": {"code": "RESOURCE_NOT_FOUND", "message": str(exc)}}) from exc
        rows = [r for r in list((persona.metadata or {}).get("trade_reflections") or []) if (not environment or r.get("environment") == environment) and (not review_state or r.get("review_state") == review_state)]
        return {"data": rows, "meta": {"source": "persona_reflection", "count": len(rows), "tenant_id": authority.tenant_id}}

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "persona-svc",
            "persistent_record_count": len(persistent_owner.list()),
        }

    return app


app = create_app()


__all__ = [
    "AdvancePersonaLifecycleRequest",
    "CapabilitySnapshotBody",
    "CapabilitySnapshotConflict",
    "CapabilitySnapshotNotFound",
    "CommitPersonaTrainingTargetRequest",
    "CreatePersonaRequest",
    "HttpGovernanceApprovalVerifier",
    "PatchPersonaRequest",
    "PersistentCapabilitySnapshotOwner",
    "PersistentPersonaOwner",
    "PersistentPersonaTrainingTargetOwner",
    "PersonaAlreadyExists",
    "PersonaAuthorityError",
    "PersonaBody",
    "PersonaConcurrentUpdate",
    "PersonaInboundAuthority",
    "PersonaNotFound",
    "PersonaOwnerError",
    "GovernanceDecisionVerifier",
    "RequiredDataSourceBody",
    "TrainingTargetApprovalInvalid",
    "TrainingTargetApprovalUnavailable",
    "TrainingTargetApprovalVerifier",
    "TrainingTargetGenerationConflict",
    "TrainingTargetIdempotencyConflict",
    "TrainingTargetProofInvalid",
    "TrainingTargetTenantBindingUnavailable",
    "TrainingTargetTenantMismatch",
    "UpsertCapabilitySnapshotRequest",
    "app",
    "build_capability_snapshot_owner",
    "build_persona_owner",
    "build_persona_training_target_owner",
    "build_training_target_approval_verifier",
    "OpenClawReflectionProvider",
    "create_app",
]
