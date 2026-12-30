"""HTTP facade for the canonical memory stores."""
from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import inspect
import os
import uuid
import json
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Mapping, Optional, Sequence

from fastapi import FastAPI, HTTPException, Query, Response, Header
from pydantic import BaseModel, ConfigDict

from services.foundation.health import register_fastapi_health_routes
from services.foundation.persistence_posture import require_persistence_posture

from .institutional_memory_store import (
    InstitutionalMemoryEntry,
    InstitutionalMemoryError,
    InstitutionalMemoryStore,
    build_institutional_memory_store,
)
from . import hindsight_index as hs
from . import mental_models
from .usefulness import apply_usefulness

from .learn_feedback_writeback import (
    LearnFeedbackUnauthorizedError,
    ATTRIBUTION_CONFLICT_CODE,
    LearnFeedbackAttributionConflictError,
    LearnFeedbackWritebackError,
    write_learn_feedback,
)
from .persona_memory_store import (
    PersonaMemoryEntry,
    PersonaMemoryError,
    PersonaMemoryStore,
    PersonaRelevanceScope,
    build_persona_memory_store,
)
from services.persona.lesson_governance import (
    FORBIDDEN_APPROVAL_PLACEHOLDERS,
    TRADE_LESSON_APPROVAL_TARGET_TYPE,
    TRADE_LESSON_ENDORSEMENT_PURPOSE,
    TradeLessonCandidateStore,
    LessonGovernanceService,
    TradeLessonCandidateError,
    classify_governance_decision,
    deployment_plan_errors,
    extract_deployment_plan_ref,
    is_expired,
    matches_candidate_governance_decision,
    requires_governance_approval,
    select_candidate_governance_decision,
    RiskReviewStore,
)


from services.runtime_auth_inbound import (
    AuthContext,
    AuthError,
    _DEFAULT_ROLE_CLAIMS,
    _claim_path_exists,
    _claim_path_value,
    _claim_values,
    _split_csv,
    validate_request_auth,
)


def _split_csv_values(values: Optional[List[str]]) -> List[str]:
    normalized: List[str] = []
    for value in values or []:
        normalized.extend(part.strip() for part in str(value).split(",") if part.strip())
    return normalized


_POLICY_READ_ONLY_ROLES = ("reviewer", "auditor")
_MEMORY_READ_ROLES = ("researcher", "operator", "admin", "system", "analyst", "consultation_session", "persona_memory_reader", "persona_session")
# Persona owner reads a single tenant-bound lesson to convert it into a rule proposal.
_PERSONA_LIST_BROAD_ROLES = frozenset({"operator", "admin", "system", "researcher", "analyst", "persona_memory_reader"})
_MEMORY_LESSON_GET_ROLES = _MEMORY_READ_ROLES + ("persona.admin", "persona-svc")
# The persona service lists its own tenant's candidates for the paper endorsement step (persona.admin stays get-only).
_MEMORY_LESSON_LIST_ROLES = _MEMORY_READ_ROLES + ("persona-svc",)
_MEMORY_WRITE_ROLES = (
    "operator",
    "admin",
    "system",
    "researcher",
    "memory-writer",
    "persona.admin",
    "incident-svc",
    "telemetry-svc",
    "evolution-svc",
    "trainer-svc",
    "consultation-svc",
    "research-svc",
    "persona-svc",
)
_REQUIRED_JWT_CLAIMS = ("sub", "exp")
_TENANT_CLAIM_NAMES = ("tenant", "tenant_id")


def _memory_auth_env() -> dict[str, str]:
    return {
        "PANTHEON_RUNTIME_AUTH_MODE": (
            os.getenv("PANTHEON_MEMORY_AUTH_MODE")
            or os.getenv("PANTHEON_RUNTIME_AUTH_MODE")
            or "permissive"
        ),
        "PANTHEON_RUNTIME_JWT_SECRET": (
            os.getenv("PANTHEON_MEMORY_JWT_SECRET")
            or os.getenv("PANTHEON_RUNTIME_JWT_SECRET", "")
        ),
        "PANTHEON_RUNTIME_JWT_ISSUER": (
            os.getenv("PANTHEON_MEMORY_JWT_ISSUER")
            or os.getenv("PANTHEON_RUNTIME_JWT_ISSUER", "")
        ),
        "PANTHEON_RUNTIME_JWT_AUDIENCE": (
            os.getenv("PANTHEON_MEMORY_JWT_AUDIENCE")
            or os.getenv("PANTHEON_RUNTIME_JWT_AUDIENCE", "")
        ),
        "PANTHEON_RUNTIME_DEFAULT_ROLE": (
            os.getenv("PANTHEON_MEMORY_DEFAULT_ROLE")
            or os.getenv("PANTHEON_RUNTIME_DEFAULT_ROLE", "operator")
        ),
        "PANTHEON_RUNTIME_MFA_REQUIRED": (
            os.getenv("PANTHEON_MEMORY_MFA_REQUIRED")
            or os.getenv("PANTHEON_RUNTIME_MFA_REQUIRED", "false")
        ),
        "PANTHEON_RUNTIME_ROLE_CLAIMS": (
            os.getenv("PANTHEON_MEMORY_ROLE_CLAIMS")
            or os.getenv("PANTHEON_RUNTIME_ROLE_CLAIMS")
            or os.getenv("PANTHEON_BFF_ROLE_CLAIMS", "")
        ),
        "PANTHEON_RUNTIME_MFA_CLAIMS": (
            os.getenv("PANTHEON_MEMORY_MFA_CLAIMS")
            or os.getenv("PANTHEON_RUNTIME_MFA_CLAIMS", "")
        ),
        "PANTHEON_RUNTIME_MFA_VALUES": (
            os.getenv("PANTHEON_MEMORY_MFA_VALUES")
            or os.getenv("PANTHEON_RUNTIME_MFA_VALUES", "")
        ),
        "PANTHEON_RUNTIME_JWKS_URI": (
            os.getenv("PANTHEON_MEMORY_JWKS_URI")
            or os.getenv("PANTHEON_RUNTIME_JWKS_URI")
            or os.getenv("PANTHEON_BFF_JWKS_URI", "")
        ),
        "PANTHEON_RUNTIME_OIDC_DISCOVERY_URL": (
            os.getenv("PANTHEON_MEMORY_OIDC_DISCOVERY_URL")
            or os.getenv("PANTHEON_RUNTIME_OIDC_DISCOVERY_URL")
            or os.getenv("PANTHEON_BFF_OIDC_DISCOVERY_URL", "")
        ),
        "PANTHEON_RUNTIME_OIDC_ISSUER": (
            os.getenv("PANTHEON_MEMORY_OIDC_ISSUER")
            or os.getenv("PANTHEON_RUNTIME_OIDC_ISSUER")
            or os.getenv("PANTHEON_BFF_OIDC_ISSUER", "")
        ),
        "PANTHEON_RUNTIME_OIDC_AUDIENCE": (
            os.getenv("PANTHEON_MEMORY_OIDC_AUDIENCE")
            or os.getenv("PANTHEON_RUNTIME_OIDC_AUDIENCE")
            or os.getenv("PANTHEON_BFF_OIDC_AUDIENCE", "")
        ),
        "PANTHEON_RUNTIME_ROLE_MAP": (
            os.getenv("PANTHEON_MEMORY_ROLE_MAP")
            or os.getenv("PANTHEON_RUNTIME_ROLE_MAP")
            or os.getenv("PANTHEON_BFF_ROLE_MAP", "")
        ),
        "PANTHEON_RUNTIME_ROLE_MAP_MODE": (
            os.getenv("PANTHEON_MEMORY_ROLE_MAP_MODE")
            or os.getenv("PANTHEON_RUNTIME_ROLE_MAP_MODE")
            or os.getenv("PANTHEON_BFF_ROLE_MAP_MODE", "")
        ),
        "PANTHEON_RUNTIME_REQUIRE_EMAIL_VERIFIED": (
            os.getenv("PANTHEON_MEMORY_REQUIRE_EMAIL_VERIFIED")
            or os.getenv("PANTHEON_RUNTIME_REQUIRE_EMAIL_VERIFIED")
            or os.getenv("PANTHEON_BFF_REQUIRE_EMAIL_VERIFIED", "")
        ),
    }


def _has_verified_role_claim(
    ctx: AuthContext, env: Optional[dict[str, str]] = None
) -> bool:
    resolved_env = env if env is not None else _memory_auth_env()
    role_claims = _split_csv(str(resolved_env.get("PANTHEON_RUNTIME_ROLE_CLAIMS", "")))
    if not role_claims:
        role_claims = list(_DEFAULT_ROLE_CLAIMS)
    for claim_path in role_claims:
        if _claim_path_exists(ctx.claims, claim_path) and _claim_values(
            _claim_path_value(ctx.claims, claim_path)
        ):
            return True
    return False


def _require_verified_identity(
    ctx: AuthContext, *, env: Optional[dict[str, str]] = None
) -> None:
    if ctx.token_kind != "jwt":
        return
    missing = [claim for claim in _REQUIRED_JWT_CLAIMS if not ctx.claims.get(claim)]
    if not any(str(ctx.claims.get(name) or "").strip() for name in _TENANT_CLAIM_NAMES):
        missing.append("tenant")
    if not _has_verified_role_claim(ctx, env) or not ctx.roles:
        missing.append("role")
    if missing:
        raise HTTPException(
            status_code=403,
            detail=f"Verified JWT is missing required identity claims: {sorted(set(missing))}",
        )


def _reject_malformed_identity_claims(ctx: AuthContext) -> None:
    if ctx.token_kind != "jwt":
        return
    sub = ctx.claims.get("sub")
    if sub is not None and not str(sub).strip():
        raise HTTPException(
            status_code=403,
            detail="Verified JWT 'sub' claim is present but blank/whitespace-only.",
        )
    for name in _TENANT_CLAIM_NAMES:
        tenant = ctx.claims.get(name)
        if tenant is not None and not str(tenant).strip():
            raise HTTPException(
                status_code=403,
                detail=f"Verified JWT {name!r} claim is present but blank/whitespace-only.",
            )


def _authenticate_memory_request(
    authorization: Optional[str],
    *,
    required_roles: Optional[Sequence[str]] = None,
    require_jwt: bool = False,
) -> Optional[AuthContext]:
    env = _memory_auth_env()
    mode = env.get("PANTHEON_RUNTIME_AUTH_MODE", "permissive").strip().lower()
    if require_jwt:
        mode = "strict"
    if not authorization or not authorization.strip():
        if mode == "strict":
            raise HTTPException(status_code=401, detail="Unauthorized: missing Bearer token")
        return None
    try:
        ctx = validate_request_auth(
            authorization=authorization,
            required_roles=required_roles,
            env=env,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    _reject_malformed_identity_claims(ctx)
    _require_verified_identity(ctx, env=env)
    if require_jwt and ctx.token_kind != "jwt":
        raise HTTPException(status_code=401, detail="Unauthorized: a verified operator JWT is required")
    return ctx

def startup_hindsight_catch_up(*, background: bool = False) -> Dict[str, Any]:
    """Non-destructive startup catch-up when Hindsight is configured (never deletes banks)."""
    client = hs.get_hindsight_client()
    if client is None:
        return {
            "status": "skipped",
            "reason": "hindsight_unconfigured",
            "scheduled": 0,
            "deferred": 0,
            "already_mirrored": 0,
            "inactive_skipped": 0,
            "pending_resync_count": hs.pending_resync_count(),
        }
    if background:
        store_fn = _store
        persona_store_fn = _persona_store
        inst_path = _store_path()
        persona_path = _persona_store_path()

        def _lazy_store() -> Any:
            if store_fn is _default_store:
                inst_path.parent.mkdir(parents=True, exist_ok=True)
                return build_institutional_memory_store(inst_path)
            return store_fn()

        def _lazy_persona_store() -> Any:
            if persona_store_fn is _default_persona_store:
                persona_path.parent.mkdir(parents=True, exist_ok=True)
                return build_persona_memory_store(persona_path)
            return persona_store_fn()

        return hs.schedule_catch_up_mirrors(_lazy_store, _lazy_persona_store, client=client)
    return hs.catch_up_mirrors(_store(), _persona_store(), client=client)


@asynccontextmanager
async def memory_lifespan(_: FastAPI):
    startup_hindsight_catch_up(background=True)
    try:
        yield
    finally:
        hs.stop_resync_timer()


app = FastAPI(title="Pantheon Memory Service", version="0.1.0", lifespan=memory_lifespan)
STORE_BACKEND = os.getenv("PANTHEON_MEMORY_STORE_BACKEND", "json").strip().lower() or "json"
PERSISTENCE_POSTURE = require_persistence_posture("memory")
register_fastapi_health_routes(
    app,
    "memory",
    dependencies=lambda: {"persistence": PERSISTENCE_POSTURE.to_dict()},
    details=lambda: {
        "institutional_store_path": str(_store_path()),
        "persona_store_path": str(_persona_store_path()),
        "store_backend": STORE_BACKEND,
        "persistence_posture": PERSISTENCE_POSTURE.to_dict(),
        "pending_resync_count": hs.pending_resync_count(),
        "mirror": hs.DIAGNOSTICS.snapshot(),
    },
)


def _store_path() -> Path:
    explicit = os.getenv("PANTHEON_MEMORY_STORE", "").strip()
    if explicit:
        return Path(explicit)
    data_dir = Path(os.getenv("PANTHEON_MEMORY_DATA_DIR", "/tmp/pantheon/memory"))
    return data_dir / "institutional_memory_entries.json"


def _persona_store_path() -> Path:
    explicit = os.getenv("PANTHEON_PERSONA_MEMORY_STORE", "").strip()
    if explicit:
        return Path(explicit)
    data_dir = Path(os.getenv("PANTHEON_MEMORY_DATA_DIR", "/tmp/pantheon/memory"))
    return data_dir / "persona_memory_entries.json"


def _store() -> InstitutionalMemoryStore:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return build_institutional_memory_store(path)


_default_store = _store


def _persona_store() -> PersonaMemoryStore:
    path = _persona_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return build_persona_memory_store(path)


_default_persona_store = _persona_store


def _candidate_store_path() -> Path:
    explicit = os.getenv("PANTHEON_TRADE_LESSON_CANDIDATE_STORE", "").strip()
    if explicit:
        return Path(explicit)
    data_dir = Path(os.getenv("PANTHEON_MEMORY_DATA_DIR", "/tmp/pantheon/memory"))
    return data_dir / "trade_lesson_candidates.json"


def _candidate_store() -> TradeLessonCandidateStore:
    path = _candidate_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return TradeLessonCandidateStore(path)


def _governance_service() -> LessonGovernanceService:
    return LessonGovernanceService(_candidate_store(), _risk_review_store())


def _governance_base_url() -> str:
    base = (
        os.getenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL")
        or os.getenv("PANTHEON_GOVERNANCE_API_URL")
        or os.getenv("PANTHEON_GOVERNANCE_SERVICE_URL")
        or os.getenv("PANTHEON_GOVERNANCE_AUTHZ_URL")
        or ""
    ).strip().rstrip("/")
    if base.endswith("/api/governance/authz/check"):
        base = base[: -len("/api/governance/authz/check")].rstrip("/")
    return base


def _governance_bearer_token(authorization: Optional[str]) -> str:
    raw = str(authorization or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if raw:
        return raw
    return os.getenv("PANTHEON_GOVERNANCE_AUTH_TOKEN", "").strip()


def _governance_timeout() -> float:
    return float(os.getenv("PANTHEON_MEMORY_GOVERNANCE_TIMEOUT", "5"))


def _local_governance_decisions() -> List[Dict[str, Any]]:
    gov_dir = os.getenv("PANTHEON_GOVERNANCE_DATA_DIR") or "/tmp/pantheon/governance"
    store_path = Path(gov_dir) / "approval_decisions.json"
    if not store_path.exists():
        workspace_path = Path(__file__).resolve().parents[2] / "services" / "governance" / "data" / "approval_decisions.json"
        if workspace_path.exists():
            store_path = workspace_path
    if not store_path.exists():
        return []
    try:
        parsed = json.loads(store_path.read_text(encoding="utf-8"))
        return [d for d in parsed if isinstance(d, dict)] if isinstance(parsed, list) else []
    except Exception:
        return []


def _fetch_governance_approval(
    decision_id: str, *, authorization: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    base = _governance_base_url()
    if not base:
        if os.getenv("PANTHEON_MEMORY_AUTHZ_MODE", "").strip().lower() == "local":
            for d in _local_governance_decisions():
                if d.get("decision_id") == decision_id:
                    return d
            return None
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unconfigured",
                "message": "Governance approval owner is not configured.",
                "retryable": True,
            },
        )

    from services.governance.approval_authority import (
        ApprovalInvalid,
        ApprovalReader,
        ApprovalUnavailable,
    )

    token = _governance_bearer_token(authorization)
    if not token:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "governance_authorization_denied",
                "message": "Authenticated bearer token is required to read Governance approval decisions.",
            },
        )
    try:
        reader = ApprovalReader(base_url=base, service_token=token, timeout_seconds=_governance_timeout())
        evidence = reader.get(decision_id)
        return evidence.model_dump()
    except ApprovalUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unavailable",
                "message": "Governance approval owner is unavailable.",
                "retryable": True,
            },
        ) from exc
    except ApprovalInvalid as exc:
        cause = exc.__cause__
        if isinstance(cause, urllib.error.HTTPError):
            if cause.code == 404:
                return None
            if cause.code in {401, 403}:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "governance_authorization_denied",
                        "message": f"Governance denied reading approval decision {decision_id} (HTTP {cause.code}).",
                    },
                ) from exc
        raise HTTPException(
            status_code=403,
            detail={
                "error": "governance_approval_invalid",
                "message": f"Governance decision {decision_id} is malformed or invalid: {exc}",
            },
        ) from exc


def _call_fetch_governance_approval(
    decision_id: str, *, authorization: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Invoke _fetch_governance_approval, tolerating 1-arg test hooks cleanly."""
    fn = _fetch_governance_approval
    try:
        sig = inspect.signature(fn)
        if "authorization" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            return fn(decision_id, authorization=authorization)
    except (TypeError, ValueError):
        pass
    return fn(decision_id)


def _list_governance_approvals_for_candidate(
    candidate_id: str, *, authorization: Optional[str] = None
) -> List[Dict[str, Any]]:
    base = _governance_base_url()
    if not base:
        if os.getenv("PANTHEON_MEMORY_AUTHZ_MODE", "").strip().lower() == "local":
            return [
                d for d in _local_governance_decisions()
                if d.get("target_type") == TRADE_LESSON_APPROVAL_TARGET_TYPE
                and d.get("target_id") == candidate_id
            ]
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unconfigured",
                "message": "Governance approval owner is not configured.",
                "retryable": True,
            },
        )

    from services.governance.approval_authority import (
        ApprovalInvalid,
        ApprovalReader,
        ApprovalUnavailable,
    )

    token = _governance_bearer_token(authorization)
    if not token:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "governance_authorization_denied",
                "message": "Authenticated bearer token is required to query Governance approval decisions.",
            },
        )
    try:
        reader = ApprovalReader(base_url=base, service_token=token, timeout_seconds=_governance_timeout())
        items = reader.list_for_target(
            target_type=TRADE_LESSON_APPROVAL_TARGET_TYPE,
            target_id=candidate_id,
            decision_state=None,
            history=True,
        )
        return [item.model_dump() for item in items]
    except ApprovalUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unavailable",
                "message": "Governance approval owner is unavailable.",
                "retryable": True,
            },
        ) from exc
    except ApprovalInvalid as exc:
        cause = exc.__cause__
        if isinstance(cause, urllib.error.HTTPError):
            if cause.code == 404:
                return []
            if cause.code in {401, 403}:
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "governance_authorization_denied",
                        "message": f"Governance denied querying approvals for {candidate_id} (HTTP {cause.code}).",
                    },
                ) from exc
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unavailable",
                "message": f"Governance approval list response was invalid: {exc}",
                "retryable": True,
            },
        ) from exc


def _propose_governance_approval(
    candidate: Dict[str, Any],
    *,
    ctx: AuthContext,
    tenant_id: str,
    authorization: Optional[str],
    reason: str,
    attempt: int,
) -> tuple[Dict[str, Any], bool]:
    from services.governance.approval_authority import ApprovalEvidence, NoOwnerRedirect

    base = _governance_base_url()
    token = _governance_bearer_token(authorization)
    if not base:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unconfigured",
                "message": "Governance approval owner is not configured.",
                "retryable": True,
            },
        )
    if not token:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "governance_authorization_denied",
                "message": "Authenticated bearer token is required to propose a Governance approval.",
            },
        )

    target_env = str(candidate.get("target_env") or "paper").strip().lower()
    risk_level = "high" if target_env in {"canary", "live"} else "medium"
    seed = json.dumps(
        [
            TRADE_LESSON_APPROVAL_TARGET_TYPE,
            tenant_id,
            candidate["persona_id"],
            candidate["lesson_candidate_id"],
            candidate["reflection_version"],
            int(attempt),
        ],
        separators=(",", ":"),
    )
    decision_id = "apv-tlc-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
    gov_idempotency_key = (
        f"trade-lesson-review:{tenant_id}:{candidate['persona_id']}:"
        f"{candidate['lesson_candidate_id']}:{candidate['reflection_version']}:{int(attempt)}"
    )
    subject: Dict[str, Any] = {
        "purpose": TRADE_LESSON_ENDORSEMENT_PURPOSE,
        "lesson_candidate_id": candidate["lesson_candidate_id"],
        "reflection_id": candidate["reflection_id"],
        "reflection_version": candidate["reflection_version"],
        "persona_id": candidate["persona_id"],
        "scope": candidate["scope"],
        "target_env": target_env,
    }
    if reason:
        subject["submit_reason"] = reason
    proposal_body = {
        "decision_id": decision_id,
        "expected_version": 0,
        "target_type": TRADE_LESSON_APPROVAL_TARGET_TYPE,
        "target_id": candidate["lesson_candidate_id"],
        "target_version": candidate["reflection_version"],
        "risk_level": risk_level,
        "persona_id": candidate["persona_id"],
        "tenant_id": tenant_id,
        "owner_user_id": ctx.actor_id,
        "expires_at": candidate["expiry"],
        "subject": subject,
    }
    opener = urllib.request.build_opener(NoOwnerRedirect())
    req = urllib.request.Request(
        f"{base}/api/governance/approvals",
        data=json.dumps(proposal_body).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": gov_idempotency_key,
        },
        method="POST",
    )
    try:
        with opener.open(req, timeout=_governance_timeout()) as response:
            if response.status not in {200, 201} or response.headers.get_content_type() != "application/json":
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "governance_owner_unavailable",
                        "message": "Governance did not return a valid JSON proposal response.",
                        "retryable": True,
                    },
                )
            body = json.loads(response.read().decode("utf-8"))
        evidence = ApprovalEvidence.model_validate(body)
        return evidence.model_dump(), False
    except urllib.error.HTTPError as exc:
        raw_err = ""
        try:
            raw_err = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        if exc.code == 409:
            # Concurrent submit-review already created this deterministic decision; recover it.
            existing = _call_fetch_governance_approval(decision_id, authorization=authorization)
            if existing is not None:
                return existing, True
            listed = _list_governance_approvals_for_candidate(
                candidate["lesson_candidate_id"], authorization=authorization
            )
            _, recovered, _ = select_candidate_governance_decision(candidate, listed)
            if recovered is not None:
                return recovered, True
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "governance_proposal_conflict",
                    "message": "Competing Governance approval proposal conflict; retry to read back current decision.",
                    "retryable": True,
                },
            ) from exc
        if exc.code in {401, 403}:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_authorization_denied",
                    "message": f"Caller is not authorized to propose a Governance approval (HTTP {exc.code}).",
                },
            ) from exc
        if exc.code in {400, 422}:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "governance_proposal_rejected",
                    "message": f"Governance rejected the lesson endorsement proposal: {raw_err[:240]}",
                },
            ) from exc
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unavailable",
                "message": f"Governance approval owner returned HTTP {exc.code}.",
                "retryable": True,
            },
        ) from exc
    except HTTPException:
        raise
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unavailable",
                "message": "Governance approval owner is unavailable.",
                "retryable": True,
            },
        ) from exc


def _ensure_lesson_governance_proposal(
    candidate: Dict[str, Any],
    *,
    ctx: AuthContext,
    tenant_id: str,
    authorization: Optional[str],
    reason: str,
) -> Dict[str, Any]:
    if is_expired(candidate):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "candidate_expired",
                "message": f"Cannot submit review for expired candidate {candidate['lesson_candidate_id']}.",
            },
        )
    if not _governance_base_url():
        if os.getenv("PANTHEON_MEMORY_AUTHZ_MODE", "").strip().lower() == "local":
            return {
                "required": True,
                "status": "unconfigured",
                "source": "governance_approvals",
                "decision_id": None,
                "decision_state": None,
                "decision": None,
                "target_type": TRADE_LESSON_APPROVAL_TARGET_TYPE,
                "target_id": candidate["lesson_candidate_id"],
                "target_version": candidate.get("reflection_version"),
                "risk_level": None,
                "actor_id": None,
                "actor_role": None,
                "created_at": None,
                "decided_at": None,
                "expires_at": None,
                "version": None,
                "endorsement_ready": False,
                "reused": False,
                "reason": "governance_owner_unconfigured",
            }
        raise HTTPException(
            status_code=503,
            detail={
                "error": "governance_owner_unconfigured",
                "message": "Governance approval owner is not configured.",
                "retryable": True,
            },
        )
    existing = _list_governance_approvals_for_candidate(
        candidate["lesson_candidate_id"], authorization=authorization
    )
    summary, _raw, match_count = select_candidate_governance_decision(candidate, existing)
    if summary["status"] in {"approved", "pending", "rejected", "conditional"}:
        return {**summary, "reused": True}
    created, recovered = _propose_governance_approval(
        candidate,
        ctx=ctx,
        tenant_id=tenant_id,
        authorization=authorization,
        reason=reason,
        attempt=match_count,
    )
    classified = classify_governance_decision(candidate, created)
    return {**classified, "reused": recovered}


def _raise_governance_denial(
    summary: Mapping[str, Any], *, candidate: Mapping[str, Any], phase: str
) -> None:
    suffix = " at merge" if phase == "merge" else ""
    did = summary.get("decision_id")
    status = summary.get("status")
    state = summary.get("decision_state")
    if status == "not_requested":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "governance_approval_missing",
                "message": (
                    f"No Governance approval decision exists for candidate {candidate['lesson_candidate_id']} "
                    f"({candidate.get('reflection_version')}){suffix}. Submit the candidate for Governance review first."
                ),
            },
        )
    if status == "pending":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "governance_approval_pending",
                "message": f"Governance decision {did} is still pending human review ({state}){suffix}.",
            },
        )
    if status in {"rejected", "revoked", "superseded", "conditional"}:
        reason_text = {
            "rejected": "was rejected",
            "revoked": "was revoked",
            "superseded": "was superseded",
            "conditional": "is conditional (approved_with_conditions) and cannot authorize unconditional endorsement",
        }[status]
        raise HTTPException(
            status_code=403,
            detail={
                "error": "governance_approval_refused",
                "message": f"Governance decision {did} {reason_text}{suffix}.",
            },
        )
    if status == "expired":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "governance_approval_expired",
                "message": f"Governance decision {did} is expired or lacks a valid future expiry{suffix}.",
            },
        )
    if status == "unauthorized_actor":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "governance_approval_human_required",
                "message": f"Governance decision {did} requires an authorized human governance role{suffix}.",
            },
        )
    raise HTTPException(
        status_code=403,
        detail={
            "error": "governance_approval_invalid",
            "message": f"Governance decision {did} is not valid approval authority ({summary.get('reason')}){suffix}.",
        },
    )


def _verify_lesson_governance_approval(
    candidate: Dict[str, Any],
    *,
    tenant_id: str,
    requested_decision_id: Optional[str],
    authorization: Optional[str],
    phase: str,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    suffix = " at merge" if phase == "merge" else ""
    clean_id = str(requested_decision_id or "").strip() or None
    if clean_id and clean_id.lower() in FORBIDDEN_APPROVAL_PLACEHOLDERS:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "governance_approval_invalid",
                "message": (
                    f"Placeholder '{clean_id}' is not a Governance approval decision{suffix}. "
                    "Submit the candidate for Governance review and obtain a genuine human approval decision."
                ),
            },
        )
    if clean_id is not None:
        decision = _call_fetch_governance_approval(clean_id, authorization=authorization)
        if not decision:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_missing",
                    "message": f"Governance decision {clean_id} not found{suffix}.",
                },
            )
        if decision.get("decision_id") != clean_id:
            raise HTTPException(status_code=403, detail={
                "error": "governance_approval_mismatch", "message": f"Governance decision id mismatch{suffix}."})
        if str(decision.get("tenant_id") or "").strip() != tenant_id:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_mismatch",
                    "message": f"Governance decision tenant mismatch{suffix}.",
                },
            )
        target_type = str(decision.get("target_type") or "").strip()
        if target_type != TRADE_LESSON_APPROVAL_TARGET_TYPE:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_mismatch",
                    "message": (
                        f"Governance decision target_type mismatch{suffix}. "
                        f"Expected {TRADE_LESSON_APPROVAL_TARGET_TYPE}, got {target_type or '<missing>'}."
                    ),
                },
            )
        if decision.get("persona_id") != candidate["persona_id"]:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_mismatch",
                    "message": (
                        f"Governance decision persona mismatch{suffix}. "
                        f"Candidate: {candidate['persona_id']}, Decision: {decision.get('persona_id')}."
                    ),
                },
            )
        target_id = decision.get("target_id")
        if not target_id or not str(target_id).strip():
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_mismatch",
                    "message": f"Governance decision target_id is missing or empty{suffix}.",
                },
            )
        if str(target_id).strip() != candidate["lesson_candidate_id"]:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_mismatch",
                    "message": (
                        f"Governance decision target_id mismatch{suffix}. "
                        f"Candidate: {candidate['lesson_candidate_id']}, Decision: {target_id}."
                    ),
                },
            )
        target_version = decision.get("target_version")
        if not target_version or not str(target_version).strip():
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_mismatch",
                    "message": f"Governance decision target_version is missing or empty{suffix}.",
                },
            )
        if str(target_version).strip() != candidate.get("reflection_version"):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_mismatch",
                    "message": (
                        f"Governance decision target_version mismatch{suffix}. "
                        f"Candidate: {candidate.get('reflection_version')}, Decision: {target_version}."
                    ),
                },
            )
        if not matches_candidate_governance_decision(candidate, decision):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_mismatch",
                    "message": f"Governance decision subject metadata mismatch{suffix}.",
                },
            )
        summary = classify_governance_decision(candidate, decision)
        if summary["status"] != "approved":
            _raise_governance_denial(summary, candidate=candidate, phase=phase)
        return dict(decision), summary

    # No explicit decision ID supplied: discover via scoped exact-target read from Governance.
    existing = _list_governance_approvals_for_candidate(
        candidate["lesson_candidate_id"], authorization=authorization
    )
    summary, raw, _ = select_candidate_governance_decision(candidate, existing)
    if summary["status"] != "approved" or raw is None:
        _raise_governance_denial(summary, candidate=candidate, phase=phase)
    return dict(raw), summary


_DEPLOYMENT_PLAN_MAX_BYTES = 262_144
_DEPLOYMENT_URL_ENV_ALIASES = (
    "PANTHEON_DEPLOYMENT_API_URL",
    "PANTHEON_DEPLOYMENT_SERVICE_URL",
    "DEPLOYMENT_API_URL",
    "DEPLOYMENT_URL",
)
_COMPOSE_GOVERNANCE_ORIGINS = frozenset({"http://governance:8082"})
_COMPOSE_DEPLOYMENT_ORIGIN = "http://deployment:8095"


def _deployment_base_url() -> str:
    any_declared = False
    for env_name in _DEPLOYMENT_URL_ENV_ALIASES:
        if env_name in os.environ:
            any_declared = True
            value = os.environ[env_name].strip().rstrip("/")
            if value:
                return value
    if any_declared:
        # An explicit empty Deployment URL alias disables fallback (fail closed).
        return ""
    # Established Pantheon Compose service-family contract (docker-compose.yml /
    # services/control-plane/governance/service_family_contract.md): when Memory is
    # configured with the canonical internal compose Governance sibling
    # (http://governance:8082) on the shared default network and no Deployment URL
    # alias is explicitly declared, resolve the trusted sibling Deployment owner origin.
    if _governance_base_url() in _COMPOSE_GOVERNANCE_ORIGINS:
        return _COMPOSE_DEPLOYMENT_ORIGIN
    return ""


def _deployment_timeout() -> float:
    return float(os.getenv("PANTHEON_MEMORY_DEPLOYMENT_TIMEOUT", "5"))


def _fetch_deployment_plan(
    plan_id: str, *, tenant_id: str, authorization: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Fetch one canonical DeploymentPlan from the Deployment owner using caller authority."""
    from services.governance.approval_authority import NoOwnerRedirect

    clean_plan_id = str(plan_id or "").strip()
    if not clean_plan_id:
        return None
    base = _deployment_base_url()
    if not base:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "deployment_owner_unconfigured",
                "message": "Deployment plan owner is not configured.",
                "retryable": True,
            },
        )
    parsed = urllib.parse.urlsplit(base)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise HTTPException(
            status_code=503,
            detail={
                "error": "deployment_owner_unavailable",
                "message": "Deployment plan owner URL is malformed.",
                "retryable": True,
            },
        )
    token = _governance_bearer_token(authorization)
    if not token:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "deployment_authorization_denied",
                "message": "Authenticated bearer token is required to read DeploymentPlan evidence.",
            },
        )
    opener = urllib.request.build_opener(NoOwnerRedirect())
    req = urllib.request.Request(
        f"{base}/api/deployment/plans/{urllib.parse.quote(clean_plan_id, safe='')}",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "X-Tenant-Id": tenant_id,
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=_deployment_timeout()) as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "deployment_owner_unavailable",
                        "message": "Deployment owner did not return a valid JSON DeploymentPlan.",
                        "retryable": True,
                    },
                )
            chunks: List[bytes] = []
            remaining = _DEPLOYMENT_PLAN_MAX_BYTES + 1
            while remaining > 0:
                chunk = response.read(remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw_bytes = b"".join(chunks)
            if len(raw_bytes) > _DEPLOYMENT_PLAN_MAX_BYTES:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "deployment_owner_unavailable",
                        "message": "Deployment owner response exceeded maximum size bound.",
                        "retryable": True,
                    },
                )
            body = json.loads(raw_bytes.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in {401, 403}:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "deployment_authorization_denied",
                    "message": f"Deployment owner denied reading DeploymentPlan '{clean_plan_id}' (HTTP {exc.code}).",
                },
            ) from exc
        raise HTTPException(
            status_code=503,
            detail={
                "error": "deployment_owner_unavailable",
                "message": f"Deployment owner returned HTTP {exc.code}.",
                "retryable": True,
            },
        ) from exc
    except HTTPException:
        raise
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "deployment_owner_unavailable",
                "message": "Deployment owner is unavailable.",
                "retryable": True,
            },
        ) from exc
    if not isinstance(body, dict):
        raise HTTPException(
            status_code=503,
            detail={
                "error": "deployment_owner_unavailable",
                "message": "Deployment owner returned a non-object DeploymentPlan payload.",
                "retryable": True,
            },
        )
    return body


def _call_fetch_deployment_plan(
    plan_id: str, *, tenant_id: str, authorization: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Invoke _fetch_deployment_plan, tolerating 1-arg or 2-arg test hooks cleanly."""
    fn = _fetch_deployment_plan
    try:
        sig = inspect.signature(fn)
        kwargs: Dict[str, Any] = {}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_var_kw or "tenant_id" in sig.parameters:
            kwargs["tenant_id"] = tenant_id
        if has_var_kw or "authorization" in sig.parameters:
            kwargs["authorization"] = authorization
        return fn(plan_id, **kwargs)
    except (TypeError, ValueError):
        return fn(plan_id)


def _resolve_lesson_deployment_plan(
    candidate: Dict[str, Any],
    *,
    target_env: str,
    tenant_id: str,
    governance_approval: Optional[Dict[str, Any]],
    requested_plan_ref: Optional[str],
    authorization: Optional[str],
    phase: str,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    suffix = " at merge" if phase == "merge" else ""
    plan_id, ref_errors = extract_deployment_plan_ref(governance_approval, requested_plan_ref)
    if ref_errors:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "deployment_plan_invalid",
                "message": f"Invalid deployment plan reference{suffix}: {'; '.join(ref_errors)}",
            },
        )
    if not plan_id:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "deployment_plan_required",
                "message": (
                    f"Promotion to {target_env} requires a verified DeploymentPlan reference "
                    f"(deployment_plan_ref or typed Governance deployment_plan evidence){suffix}."
                ),
            },
        )
    plan = _call_fetch_deployment_plan(plan_id, tenant_id=tenant_id, authorization=authorization)
    if not isinstance(plan, dict):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "deployment_plan_not_found",
                "message": (
                    f"DeploymentPlan '{plan_id}' was not found at the Deployment owner for tenant '{tenant_id}'{suffix}."
                ),
            },
        )
    plan_approval_id = str(plan.get("approval_decision_id") or "").strip()
    if not plan_approval_id or plan_approval_id.lower() in FORBIDDEN_APPROVAL_PLACEHOLDERS:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "deployment_plan_invalid",
                "message": f"DeploymentPlan '{plan_id}' is missing a valid approval_decision_id{suffix}.",
            },
        )
    lesson_gov_id = str((governance_approval or {}).get("decision_id") or "").strip()
    if lesson_gov_id and plan_approval_id == lesson_gov_id:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "deployment_plan_invalid",
                "message": (
                    f"DeploymentPlan '{plan_id}' approval_decision_id '{plan_approval_id}' must reference a "
                    f"distinct registry_entry Governance approval, not trade_lesson_candidate approval "
                    f"'{lesson_gov_id}'{suffix}."
                ),
            },
        )
    deployment_approval = _call_fetch_governance_approval(plan_approval_id, authorization=authorization)
    if not isinstance(deployment_approval, dict):
        raise HTTPException(
            status_code=422,
            detail={
                "error": "deployment_plan_invalid",
                "message": (
                    f"DeploymentPlan '{plan_id}' references Governance approval '{plan_approval_id}' "
                    f"which was not found at the Governance owner{suffix}."
                ),
            },
        )
    errors = deployment_plan_errors(
        candidate,
        plan,
        target_env=target_env,
        governance_approval=governance_approval,
        deployment_approval=deployment_approval,
        expected_plan_id=plan_id,
    )
    if errors:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "deployment_plan_invalid",
                "message": f"DeploymentPlan '{plan_id}' failed verification{suffix}: {errors}",
            },
        )
    return dict(plan), dict(deployment_approval)


def _authorize_lesson_action(
    actor_id: Optional[str],
    actor_roles: Optional[List[str]],
    action: str = "lesson.decide",
) -> None:
    if not actor_id or not actor_id.strip():
        raise HTTPException(
            status_code=403,
            detail={"error": "unauthorized", "message": "Missing actor ID."}
        )

    request_payload = {
        "action": action,
        "actor_id": actor_id,
        "actor_roles": actor_roles or [],
        "resource": {},
        "context": {},
    }

    if os.getenv("PANTHEON_MEMORY_AUTHZ_MODE", "").strip().lower() == "local":
        from services.governance.authz import evaluate_authz_request
        decision = evaluate_authz_request(**request_payload)
    else:
        url = _governance_authz_url()
        if not url:
            raise HTTPException(
                status_code=403,
                detail={"error": "unauthorized", "message": "Governance authz unconfigured."}
            )
        body = json.dumps(request_payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        token = os.getenv("PANTHEON_GOVERNANCE_AUTH_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=float(os.getenv("PANTHEON_MEMORY_AUTHZ_TIMEOUT", "2"))) as response:
                payload = json.loads(response.read().decode("utf-8") or "{}")
            decision = {"allowed": bool(payload.get("allowed")), "reason": str(payload.get("reason") or "unknown")}
        except Exception:
            raise HTTPException(
                status_code=403,
                detail={"error": "unauthorized", "message": "Governance authz service unavailable."}
            )

    if not decision.get("allowed"):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "unauthorized",
                "message": f"Actor roles {actor_roles} not authorized for governance action. Reason: {decision.get('reason')}"
            }
        )


def _governance_authz_url() -> str:
    base = (
        os.getenv("PANTHEON_GOVERNANCE_AUTHZ_URL")
        or os.getenv("PANTHEON_GOVERNANCE_API_URL")
        or os.getenv("PANTHEON_GOVERNANCE_SERVICE_URL")
        or os.getenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL")
        or ""
    ).strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/api/governance/authz/check"):
        return base
    return f"{base}/api/governance/authz/check"


def _authorize_memory_retrieve(
    *,
    actor_id: str,
    actor_roles: List[str],
    resource: Dict[str, Any],
    context: Dict[str, Any],
) -> Dict[str, Any]:
    request_payload = {
        "action": "memory.retrieve",
        "actor_id": actor_id,
        "actor_roles": actor_roles,
        "resource": resource,
        "context": context,
    }
    if os.getenv("PANTHEON_MEMORY_AUTHZ_MODE", "").strip().lower() == "local":
        from services.governance.authz import evaluate_authz_request

        decision = evaluate_authz_request(**request_payload)
        return {"allowed": bool(decision.get("allowed")), "reason": str(decision.get("reason") or "unknown")}

    url = _governance_authz_url()
    if not url:
        return {"allowed": False, "reason": "governance_authz_unconfigured"}

    body = json.dumps(request_payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    token = os.getenv("PANTHEON_GOVERNANCE_AUTH_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=float(os.getenv("PANTHEON_MEMORY_AUTHZ_TIMEOUT", "2"))) as response:
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except (urllib.error.HTTPError, OSError, ValueError, json.JSONDecodeError):
        return {"allowed": False, "reason": "governance_authz_unavailable"}
    return {"allowed": bool(payload.get("allowed")), "reason": str(payload.get("reason") or "unknown")}


@app.get("/__health__")
async def health():
    return {"status": "ok", "service": "memory"}


@app.get("/api/memory/health")
async def memory_health():
    mirror_snap = hs.DIAGNOSTICS.snapshot()
    return {
        "status": "ok",
        "service": "memory",
        "hindsight_configured": hs.get_hindsight_client() is not None,
        "llm_layers": hs.llm_layers(),
        "capabilities": {"retrieve_read_only": True},
        "pending_resync_count": mirror_snap["pending_resync_count"],
        "pending_resync_bytes": mirror_snap["pending_resync_bytes"],
        "counts": mirror_snap["counts"],
        "failures": mirror_snap["failures"],
        "mirror": mirror_snap,
    }


@app.post("/api/memory/entries", status_code=201)
async def store_entry(
    payload: Dict[str, Any],
    authorization: Optional[str] = Header(default=None),
):
    ctx = _authenticate_memory_request(authorization, required_roles=_MEMORY_WRITE_ROLES)
    if ctx is not None:
        token_tenant = ctx.claims.get("tenant_id") or ctx.claims.get("tenant") or "default"
        payload_tenant = payload.get("tenant_id")
        if payload_tenant and token_tenant != "*" and payload_tenant != token_tenant:
            raise HTTPException(
                status_code=403,
                detail={"error": "tenant_forbidden", "message": "Payload tenant does not match verified token tenant"},
            )
        if not payload_tenant and token_tenant != "*":
            payload["tenant_id"] = token_tenant
    try:
        if payload.get("usefulness_marks") or payload.get("memory_review"):
            raise InstitutionalMemoryError("usefulness is written only by the outcome owner")
        entry = InstitutionalMemoryEntry.from_dict(payload)
        saved = _store().create(entry)
    except (InstitutionalMemoryError, TypeError) as exc:
        raise HTTPException(status_code=422, detail={"error": "invalid_entry", "message": str(exc)}) from exc
    return {"entry_id": saved.entry_id}


def _store_persona_payload(payload: Dict[str, Any], auth_ctx: Optional[AuthContext] = None) -> Dict[str, str]:
    if auth_ctx is not None:
        token_tenant = auth_ctx.claims.get("tenant_id") or auth_ctx.claims.get("tenant") or "default"
        payload_tenant = payload.get("tenant_id")
        if payload_tenant and token_tenant != "*" and payload_tenant != token_tenant:
            raise HTTPException(
                status_code=403,
                detail={"error": "tenant_forbidden", "message": "Payload tenant does not match verified token tenant"},
            )
        if not payload_tenant and token_tenant != "*":
            payload["tenant_id"] = token_tenant
    try:
        if payload.get("usefulness_marks") or payload.get("memory_review"):
            raise PersonaMemoryError("usefulness is written only by the outcome owner")
        entry = PersonaMemoryEntry.from_dict(payload)
        saved = _persona_store().create(entry)
    except (PersonaMemoryError, TypeError) as exc:
        raise HTTPException(status_code=422, detail={"error": "invalid_persona_entry", "message": str(exc)}) from exc
    return {"memory_id": saved.memory_id}


@app.post("/api/memory/persona-entries", status_code=201)
async def store_persona_entry(
    payload: Dict[str, Any],
    authorization: Optional[str] = Header(default=None),
):
    ctx = _authenticate_memory_request(authorization, required_roles=_MEMORY_WRITE_ROLES)
    return _store_persona_payload(payload, auth_ctx=ctx)


@app.post("/api/memory/writebacks/persona", status_code=201)
async def writeback_persona_entry(
    payload: Dict[str, Any],
    authorization: Optional[str] = Header(default=None),
):
    ctx = _authenticate_memory_request(authorization, required_roles=_MEMORY_WRITE_ROLES)
    return _store_persona_payload(payload, auth_ctx=ctx)


@app.post("/api/memory/writebacks/learn-feedback", status_code=201)
async def writeback_learn_feedback(
    payload: Dict[str, Any],
    response: Response,
    authorization: Optional[str] = Header(default=None),
):
    ctx = _authenticate_memory_request(authorization, required_roles=_MEMORY_WRITE_ROLES)
    if payload.get("source_event_type") == "case_file_usefulness":
        # Same route and existing writer role; no operator/session can submit marks.
        ctx = _authenticate_memory_request(authorization, required_roles=("persona-svc",), require_jwt=True)
        tenant = ctx.claims.get("tenant_id") or ctx.claims.get("tenant")
        if not tenant or tenant == "*" or tenant != payload.get("tenant_id"):
            raise HTTPException(status_code=403, detail="Usefulness requires one verified tenant")
        try:
            return apply_usefulness(payload, persona_store=_persona_store(), institutional_store=_store())
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if ctx is not None:
        authority = str(payload.get("write_authority") or "")
        if not ({authority, "operator", "admin", "system", "memory-writer"} & set(ctx.roles)):
            raise HTTPException(status_code=403, detail="Verified caller cannot represent this memory writer")
        tenant = ctx.claims.get("tenant_id") or ctx.claims.get("tenant") or "default"
        if tenant != "*":
            if payload.get("tenant_id") and payload["tenant_id"] != tenant:
                raise HTTPException(status_code=403, detail="Memory writeback tenant differs from verified tenant")
            payload["tenant_id"] = tenant
    try:
        result = write_learn_feedback(
            payload,
            persona_store=_persona_store(),
            institutional_store=_store(),
        )
    except LearnFeedbackUnauthorizedError as exc:
        raise HTTPException(
            status_code=403,
            detail={"error": "learn_feedback_writeback_unauthorized", "message": str(exc)},
        ) from exc
    except LearnFeedbackAttributionConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": ATTRIBUTION_CONFLICT_CODE, "message": str(exc)},
        ) from exc
    except (LearnFeedbackWritebackError, InstitutionalMemoryError, PersonaMemoryError, TypeError) as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": "invalid_learn_feedback_writeback", "message": str(exc)},
        ) from exc
    if not result.get("created"):
        response.status_code = 200
    return result


@app.get("/api/memory/entries")
async def list_entries(
    knowledge_type: Optional[str] = Query(default=None),
    scope: Optional[str] = Query(default=None),
    scope_filter: Optional[str] = Query(default=None),
    contributing_persona_id: Optional[str] = Query(default=None),
    active_only: bool = Query(default=True),
    session_persona_id: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
):
    ctx = _authenticate_memory_request(authorization, required_roles=_MEMORY_READ_ROLES)
    if ctx is not None and "persona_session" in ctx.roles and not (ctx.roles & _PERSONA_LIST_BROAD_ROLES):
        # A persona session may list only its own persona's contributions; governance owns the policy.
        if not contributing_persona_id:
            raise HTTPException(status_code=403, detail={"error": "unauthorized", "message": "persona_session requires contributing_persona_id"})
        decision = _authorize_memory_retrieve(
            actor_id=ctx.actor_id, actor_roles=sorted(ctx.roles),
            resource={"scope": "persona", "persona_id": contributing_persona_id},
            context={"session_id": "list-entries:" + ctx.actor_id, "session_persona_id": session_persona_id or ""},
        )
        if not decision["allowed"]:
            raise HTTPException(status_code=403, detail={"error": "unauthorized", "message": decision["reason"]})
    entries = _store().list(
        knowledge_type=knowledge_type,
        scope=scope,
        scope_filter=scope_filter,
        contributing_persona_id=contributing_persona_id,
        active_only=active_only,
    )
    return {"entries": [entry.to_dict() for entry in entries], "count": len(entries)}


@app.get("/api/memory/entries/{entry_id}")
async def get_entry(
    entry_id: str,
    authorization: Optional[str] = Header(default=None),
):
    _authenticate_memory_request(authorization, required_roles=_MEMORY_READ_ROLES)
    entry = _store().get(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail={"error": "entry_not_found", "entry_id": entry_id})
    return entry.to_dict()


def _authorize_memory_read(
    authorization: Optional[str], *, actor_id: str, actor_roles: List[str], session_id: str,
    scope: str, persona_id: Optional[str], session_persona_id: Optional[str],
):
    """Shared identity, tenant and governance check for retrieve and standing-question reads."""
    # Governance (persona/institutional read roles) stays the final decision; reviewer and auditor
    # are admitted here because that policy already allows them to read.
    ctx = _authenticate_memory_request(authorization, required_roles=_MEMORY_READ_ROLES + _POLICY_READ_ONLY_ROLES)
    roles = _split_csv_values(actor_roles)
    effective_actor_id = actor_id
    effective_roles = roles

    if ctx is not None:
        if actor_id and actor_id != ctx.actor_id:
            raise HTTPException(
                status_code=403,
                detail={"error": "unauthorized", "message": "actor_id does not match verified token identity"},
            )
        effective_actor_id = ctx.actor_id
        if roles:
            invalid_roles = set(roles) - ctx.roles
            if invalid_roles:
                raise HTTPException(
                    status_code=403,
                    detail={"error": "unauthorized", "message": f"Requested roles {sorted(invalid_roles)} exceed verified token roles"},
                )
            effective_roles = [r for r in roles if r in ctx.roles]
        else:
            effective_roles = list(ctx.roles)

    resource = {"scope": scope}
    if persona_id:
        resource["persona_id"] = persona_id
    persona_relevance_scope = None
    if "consultation_session" in effective_roles and scope in {"persona", "both"}:
        persona_relevance_scope = PersonaRelevanceScope.PERSONA_AND_COMMITTEE.value
        resource["relevance_scope"] = persona_relevance_scope
    context = {"session_id": session_id}
    if session_persona_id:
        context["session_persona_id"] = session_persona_id

    decision = _authorize_memory_retrieve(
        actor_id=effective_actor_id,
        actor_roles=effective_roles,
        resource=resource,
        context=context,
    )
    if not decision.get("allowed"):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "memory_retrieve_unauthorized",
                "reason": str(decision.get("reason") or "unknown"),
            },
        )
    tenant_id = None
    if ctx is not None:
        tenant_id = str(ctx.claims.get("tenant_id") or ctx.claims.get("tenant") or "default")
        if tenant_id == "*":
            tenant_id = "default"
    return ctx, effective_roles, tenant_id, persona_relevance_scope, decision


@app.get("/api/memory/retrieve")
async def retrieve_memory(
    review_required: bool = Query(default=False),
    actor_id: str = Query(..., min_length=1),
    actor_roles: List[str] = Query(...),
    session_id: str = Query(..., min_length=1),
    persona_id: Optional[str] = Query(default=None),
    session_persona_id: Optional[str] = Query(default=None),
    scope: str = Query(default="both", pattern="^(institutional|persona|both)$"),
    query: str = Query(default=""),
    knowledge_type: Optional[str] = Query(default=None),
    memory_type: Optional[str] = Query(default=None),
    scope_filter: Optional[str] = Query(default=None),
    tags: Optional[List[str]] = Query(default=None),
    subject_anchors: Optional[List[str]] = Query(default=None),
    limit: int = Query(default=10, ge=1, le=100),
    read_only: bool = Query(default=False),
    authorization: Optional[str] = Header(default=None),
):
    effective_read_only = read_only is True
    _ctx, _roles, tenant_id, persona_relevance_scope, decision = _authorize_memory_read(
        authorization, actor_id=actor_id, actor_roles=actor_roles, session_id=session_id,
        scope=scope, persona_id=persona_id, session_persona_id=session_persona_id)
    tag_values = _split_csv_values(tags)
    anchor_values = _split_csv_values(subject_anchors)
    bad_anchors = [a for a in anchor_values if hs.parse_subject_anchor(a) is None]
    if bad_anchors:
        raise HTTPException(status_code=422, detail={"error": "invalid_subject_anchor", "anchors": bad_anchors,
                                                     "allowed_kinds": list(hs.ANCHOR_KINDS)})
    from .search_retrieval import retrieve_institutional, retrieve_persona
    client = hs.get_hindsight_client()
    ranked_hits = []
    retrieval_details = {}

    def _institutional():
        diagnostics = {}
        hits = [
            ("institutional", hit.relevance_score, hit.entry.written_at, hit.entry.entry_id, hit.entry)
            for hit in retrieve_institutional(
                _store(), client=client, query=query, tenant_id=tenant_id, knowledge_type=knowledge_type,
                scope_filter=scope_filter, tags=tag_values, subject_anchors=anchor_values, limit=limit,
                diagnostics=diagnostics, review_required=review_required,
                read_only=effective_read_only,
            )
        ]
        return hits, diagnostics

    def _persona():
        diagnostics = {}
        try:
            if not persona_id:
                raise PersonaMemoryError("persona_id is required for persona memory retrieval")
            hits = [
                ("persona", hit.relevance_score, hit.entry.written_at, hit.entry.memory_id, hit.entry)
                for hit in retrieve_persona(
                    _persona_store(), persona_id, client=client, query=query, tenant_id=tenant_id,
                    memory_type=memory_type, relevance_scope=persona_relevance_scope,
                    tags=tag_values, subject_anchors=anchor_values, limit=limit, diagnostics=diagnostics,
                    review_required=review_required,
                    read_only=effective_read_only,
                )
            ]
        except PersonaMemoryError as exc:
            raise HTTPException(status_code=422, detail={"error": "invalid_persona_retrieve", "message": str(exc)}) from exc
        return hits, diagnostics

    if scope == "both":
        # Both recalls run concurrently: one retrieve costs one recall deadline.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="memory-retrieve") as pool:
            inst_future, persona_future = pool.submit(_institutional), pool.submit(_persona)
            inst_result, persona_result = inst_future.result(), persona_future.result()
        ranked_hits.extend(inst_result[0])
        retrieval_details["institutional"] = inst_result[1]
        ranked_hits.extend(persona_result[0])
        retrieval_details["persona"] = persona_result[1]
    elif scope == "institutional":
        hits, retrieval_details["institutional"] = _institutional()
        ranked_hits.extend(hits)
    else:
        hits, retrieval_details["persona"] = _persona()
        ranked_hits.extend(hits)

    ranked_hits.sort(key=lambda item: (item[1], item[2], item[3]), reverse=True)
    selected_hits = ranked_hits[:limit]
    response_hits = []
    institutional_store = None
    persona_store = None
    for hit_type, relevance_score, _written_at, _entry_id, entry in selected_hits:
        if effective_read_only:
            updated = entry
        elif hit_type == "institutional":
            if institutional_store is None:
                institutional_store = _store()
            updated = institutional_store.mark_reused(entry.entry_id)
        else:
            if persona_store is None:
                persona_store = _persona_store()
            updated = persona_store.mark_reused(entry.memory_id)
        response_hits.append(
            {
                "type": hit_type,
                "relevance_score": relevance_score,
                "entry": updated.to_dict(),
            }
        )

    return {
        "hits": response_hits,
        "count": len(response_hits),
        "scope": scope,
        "read_only": effective_read_only,
        "retrieval_mode": "keyword_fallback" if any(
            d["retrieval_mode"] == "keyword_fallback" for d in retrieval_details.values()) else "hindsight",
        "fallback_reason": ";".join(sorted({d["fallback_reason"] for d in retrieval_details.values() if d.get("fallback_reason")})) or None,
        "llm_layers": hs.llm_layers(),
        "retrieval_details": retrieval_details,
        "authz": {
            "allowed": True,
            "reason": str(decision.get("reason") or "authorized"),
            "policy_version": "governance-authz.v1",
        },
    }


class StandingQuestionsPayload(BaseModel):
    persona_id: str
    questions: List[Dict[str, Any]]


@app.put("/api/memory/persona-standing-questions")
async def declare_standing_questions(payload: StandingQuestionsPayload, authorization: Optional[str] = Header(default=None)):
    """Persona-service owner route: declare one persona's standing questions as an idempotent set by key (H13).

    Keys missing from the set are retired. Only a verified ``persona-svc`` identity bound to one tenant may call it;
    agents hold no path to it and the memory service is the only caller of Hindsight's mental-model API.
    """
    _ctx, tenant_id = _lesson_identity(authorization, read_roles=("persona-svc",))
    persona_id = payload.persona_id.strip()
    if not persona_id:
        raise HTTPException(status_code=422, detail={"error": "invalid_standing_questions", "reason": "persona_id_required"})
    if not hs.llm_layers_enabled():
        raise HTTPException(status_code=503, detail={"error": "standing_questions_unavailable",
                                                     "reason": "llm_layers_disabled", "llm_layers": hs.llm_layers()})
    client = hs.get_hindsight_client()
    if client is None:
        raise HTTPException(status_code=503, detail={"error": "standing_questions_unavailable",
                                                     "reason": "hindsight_unconfigured", "llm_layers": hs.llm_layers()})
    try:
        report = mental_models.declare(client, tenant_id, persona_id, payload.questions)
    except mental_models.StandingQuestionError as exc:
        raise HTTPException(status_code=422, detail={"error": "invalid_standing_questions", "reason": exc.reason}) from exc
    except hs.HindsightError as exc:
        raise HTTPException(status_code=503, detail={"error": "standing_questions_unavailable", "reason": exc.reason,
                                                     "llm_layers": hs.llm_layers()}) from exc
    return {**report, "llm_layers": hs.llm_layers()}


@app.get("/api/memory/persona-standing-questions")
async def read_standing_questions(
    persona_id: str = Query(..., min_length=1),
    actor_id: str = Query(..., min_length=1),
    actor_roles: List[str] = Query(...),
    session_id: str = Query(..., min_length=1),
    session_persona_id: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
):
    """One persona's current standing-question answers; derived, never canonical, never another persona's (H13)."""
    _ctx, roles, tenant_id, relevance_scope, decision = _authorize_memory_read(
        authorization, actor_id=actor_id, actor_roles=actor_roles, session_id=session_id,
        scope="persona", persona_id=persona_id, session_persona_id=session_persona_id)
    if relevance_scope is not None:  # committee sessions see only committee-scoped canonical memory, never derived answers
        raise HTTPException(status_code=403, detail={"error": "standing_questions_private",
                                                     "reason": "committee_scope_has_no_derived_answers"})
    if not hs.llm_layers_enabled():
        raise HTTPException(status_code=503, detail={"error": "standing_questions_unavailable",
                                                     "reason": "llm_layers_disabled", "llm_layers": hs.llm_layers()})
    client = hs.get_hindsight_client()
    if client is None:
        raise HTTPException(status_code=503, detail={"error": "standing_questions_unavailable",
                                                     "reason": "hindsight_unconfigured", "llm_layers": hs.llm_layers()})
    try:
        answers = mental_models.read_answers(client, tenant_id, persona_id.strip(), _persona_store())
    except hs.HindsightError as exc:
        raise HTTPException(status_code=503, detail={"error": "standing_questions_unavailable", "reason": exc.reason,
                                                     "llm_layers": hs.llm_layers()}) from exc
    return {"persona_id": persona_id, "answers": answers, "count": len(answers), "derived": True,
            "llm_layers": hs.llm_layers(),
            "authz": {"allowed": True, "reason": str(decision.get("reason") or "authorized"),
                      "policy_version": "governance-authz.v1"}}


def _lesson_identity(
    authorization: Optional[str], *, write: bool = False, read_roles: tuple = _MEMORY_READ_ROLES
) -> tuple[AuthContext, str]:
    ctx = _authenticate_memory_request(authorization, required_roles=_MEMORY_WRITE_ROLES if write else read_roles, require_jwt=True)
    assert ctx is not None
    tenants = {str(ctx.claims.get(key) or "").strip() for key in _TENANT_CLAIM_NAMES if str(ctx.claims.get(key) or "").strip()}
    if len(tenants) != 1:
        raise HTTPException(status_code=403, detail="Verified identity must bind exactly one tenant")
    return ctx, tenants.pop()


def _owned_lesson(candidate_id: str, tenant_id: str) -> Dict[str, Any]:
    candidate = _candidate_store().get(candidate_id)
    if candidate is None or not candidate.get("tenant_id") or candidate["tenant_id"] != tenant_id:
        raise HTTPException(status_code=404, detail={"error": "candidate_not_found", "candidate_id": candidate_id})
    return candidate


@app.post("/api/memory/trade-lessons", status_code=201)
async def create_trade_lesson(payload: Dict[str, Any], authorization: Optional[str] = Header(None, alias="Authorization")):
    _ctx, tenant_id = _lesson_identity(authorization, write=True)
    payload = dict(payload)
    if payload.get("tenant_id") not in (None, tenant_id):
        raise HTTPException(status_code=403, detail="Candidate tenant does not match verified identity")
    if payload.get("review_state", "proposed") not in ("proposed", "pending_review") or payload.get("receipt") is not None:
        raise HTTPException(status_code=422, detail="New candidates cannot supply a decision or receipt.")
    payload["tenant_id"] = tenant_id
    try:
        saved = _candidate_store().create(payload)
    except TradeLessonCandidateError as exc:
        raise HTTPException(status_code=422, detail={"error": "invalid_candidate", "message": str(exc)}) from exc
    return saved


@app.get("/api/memory/trade-lessons")
async def list_trade_lessons(
    persona_id: Optional[str] = Query(default=None),
    review_state: Optional[str] = Query(default=None),
    scope: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    _ctx, tenant_id = _lesson_identity(authorization, read_roles=_MEMORY_LESSON_LIST_ROLES)
    candidates = _candidate_store().list(
        persona_id=persona_id,
        review_state=review_state,
        scope=scope,
    )
    candidates = [item for item in candidates if item.get("tenant_id") == tenant_id]
    return {"candidates": candidates, "count": len(candidates)}


@app.get("/api/memory/trade-lessons/{candidate_id}")
async def get_trade_lesson(candidate_id: str, authorization: Optional[str] = Header(None, alias="Authorization")):
    _ctx, tenant_id = _lesson_identity(authorization, read_roles=_MEMORY_LESSON_GET_ROLES)
    return _owned_lesson(candidate_id, tenant_id)


class SubmitReviewPayload(BaseModel):
    reason: Optional[str] = None


@app.post("/api/memory/trade-lessons/{candidate_id}/submit-review")
async def submit_trade_lesson_review(candidate_id: str, payload: Optional[SubmitReviewPayload] = None, idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), authorization: Optional[str] = Header(None, alias="Authorization")):
    ctx, tenant_id = _lesson_identity(authorization, write=True)
    candidate = _owned_lesson(candidate_id, tenant_id)
    reason = str(getattr(payload, "reason", None) or "").strip()
    content = {"candidate_id": candidate_id, "action": "submit_review", "tenant_id": tenant_id, "actor_id": ctx.actor_id, "reason": reason}
    service = _governance_service()
    try:
        replayed_resp = service.store.peek_idempotency(idempotency_key, content)
    except TradeLessonCandidateError as exc:
        if "IDEMPOTENCY_CONFLICT" in str(exc):
            raise HTTPException(status_code=409, detail={"error": "IDEMPOTENCY_CONFLICT", "message": "different request", "retryable": False})
        raise HTTPException(status_code=422, detail={"error": "submit_review_failed", "message": str(exc)}) from exc
    if replayed_resp is not None:
        return {**replayed_resp, "meta": {**replayed_resp.get("meta", {}), "idempotent_replay": True}}

    needs_gov = requires_governance_approval(candidate)
    current_state = candidate.get("review_state")
    allowed_states = {"proposed", "pending_review"} if needs_gov else {"proposed"}
    if current_state not in allowed_states:
        expected_msg = "'proposed' or 'pending_review'" if needs_gov else "'proposed'"
        raise HTTPException(
            status_code=422,
            detail={
                "error": "submit_review_failed",
                "message": f"Cannot submit review for candidate in state '{current_state}'. Must be {expected_msg}.",
            },
        )

    gov_summary: Dict[str, Any]
    if needs_gov:
        gov_summary = _ensure_lesson_governance_proposal(
            candidate,
            ctx=ctx,
            tenant_id=tenant_id,
            authorization=authorization,
            reason=reason,
        )
    else:
        gov_summary = {
            "required": False,
            "status": "not_required",
            "source": "governance_approvals",
            "decision_id": None,
            "endorsement_ready": True,
            "reused": False,
            "reason": None,
        }

    try:
        updated, replayed = service.submit_review(
            candidate_id,
            idempotency_key=idempotency_key,
            content=content,
            allow_pending=needs_gov,
            response_extras={"governance_decision": gov_summary},
            return_replayed=True,
        )
        if replayed:
            return {**updated, "meta": {**updated.get("meta", {}), "idempotent_replay": True}}
        return updated
    except TradeLessonCandidateError as exc:
        msg = str(exc)
        if "IDEMPOTENCY_CONFLICT" in msg:
            raise HTTPException(status_code=409, detail={"error": "IDEMPOTENCY_CONFLICT", "message": "different request", "retryable": False})
        raise HTTPException(status_code=422, detail={"error": "submit_review_failed", "message": msg}) from exc


class DecidePayload(BaseModel):
    action: str
    operator_id: str
    reason: str
    audit_receipt_id: Optional[str] = None
    approval_decision_id: Optional[str] = None
    deployment_plan_ref: Optional[str] = None
    episodes: Optional[List[Dict[str, Any]]] = None
    actor_roles: Optional[List[str]] = None
    target_env: Optional[str] = None
    promotion_stage: Optional[str] = None


@app.post("/api/memory/trade-lessons/{candidate_id}/decide")
async def decide_trade_lesson(candidate_id: str, payload: DecidePayload, x_actor_id: Optional[str] = Header(None, alias="X-Actor-ID"), x_actor_roles: Optional[str] = Header(None, alias="X-Actor-Roles"), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"), authorization: Optional[str] = Header(None, alias="Authorization")):
    ctx, tenant_id = _lesson_identity(authorization, write=True)
    if (payload.operator_id != ctx.actor_id) or (payload.actor_roles is not None and set(payload.actor_roles) != set(ctx.roles)) or (x_actor_id is not None and x_actor_id != ctx.actor_id) or (x_actor_roles is not None and set(_split_csv_values([x_actor_roles])) != set(ctx.roles)):
        raise HTTPException(status_code=403, detail="Decision actor does not match verified identity")
    actor_id, actor_roles = ctx.actor_id, sorted(ctx.roles)
    _authorize_lesson_action(actor_id, actor_roles, action="lesson.decide")

    candidate = _owned_lesson(candidate_id, tenant_id)
    requested_decision_id = (
        str(payload.approval_decision_id or "").strip()
        or str(payload.audit_receipt_id or "").strip()
        or None
    )
    content = {
        "candidate_id": candidate_id, "action": "decide", "tenant_id": tenant_id, "actor_id": actor_id,
        "decision": payload.action, "reason": payload.reason, "audit_receipt_id": payload.audit_receipt_id,
        "target_env": payload.target_env, "promotion_stage": payload.promotion_stage, "episodes": payload.episodes,
    }
    if payload.approval_decision_id is not None:
        content["approval_decision_id"] = payload.approval_decision_id
    if payload.deployment_plan_ref is not None:
        content["deployment_plan_ref"] = payload.deployment_plan_ref

    service = _governance_service()
    try:
        replayed_resp = service.store.peek_idempotency(idempotency_key, content)
    except TradeLessonCandidateError as exc:
        if "IDEMPOTENCY_CONFLICT" in str(exc):
            raise HTTPException(status_code=409, detail={"error": "IDEMPOTENCY_CONFLICT", "message": "different request", "retryable": False})
        raise HTTPException(status_code=422, detail={"error": "decision_failed", "message": str(exc)}) from exc
    if replayed_resp is not None:
        return {**replayed_resp, "meta": {**replayed_resp.get("meta", {}), "idempotent_replay": True}}

    gov_decision: Optional[Dict[str, Any]] = None
    gov_summary: Optional[Dict[str, Any]] = None
    verified_deployment_plan: Optional[Dict[str, Any]] = None
    verified_deployment_approval: Optional[Dict[str, Any]] = None
    effective_target_env = str(payload.target_env or candidate.get("target_env") or "paper").strip().lower()
    if payload.action == "endorse" and requires_governance_approval(candidate, payload.target_env):
        gov_decision, gov_summary = _verify_lesson_governance_approval(
            candidate,
            tenant_id=tenant_id,
            requested_decision_id=requested_decision_id,
            authorization=authorization,
            phase="endorse",
        )
        effective_audit_receipt_id = str(gov_decision["decision_id"])
        if effective_target_env in {"canary", "live"}:
            old_env = str(candidate.get("target_env") or "paper").strip().lower()
            old_stage = str(candidate.get("promotion_stage") or "proposed").strip().lower()
            expected_stage = {"canary": "canary_approved", "live": "live_approved"}[effective_target_env]
            if payload.promotion_stage and payload.promotion_stage != expected_stage:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "decision_failed",
                        "message": f"Invalid promotion_stage '{payload.promotion_stage}' for target_env '{effective_target_env}'. Must be '{expected_stage}'.",
                    },
                )
            if effective_target_env == "live" and (old_env != "canary" or old_stage != "canary_approved"):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "decision_failed",
                        "message": f"Promotion to live is blocked: candidate must transition from canary (canary_approved), but current state is {old_env} ({old_stage}).",
                    },
                )
            if effective_target_env == "canary" and (old_env != "paper" or old_stage != "proposed"):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "decision_failed",
                        "message": f"Promotion to canary is blocked: candidate must transition from paper (proposed), but current state is {old_env} ({old_stage}).",
                    },
                )
            verified_deployment_plan, verified_deployment_approval = _resolve_lesson_deployment_plan(
                candidate,
                target_env=effective_target_env,
                tenant_id=tenant_id,
                governance_approval=gov_decision,
                requested_plan_ref=payload.deployment_plan_ref,
                authorization=authorization,
                phase="endorse",
            )
    else:
        raw_receipt_id = str(payload.audit_receipt_id or "").strip()
        if not raw_receipt_id or raw_receipt_id.lower() in FORBIDDEN_APPROVAL_PLACEHOLDERS:
            effective_audit_receipt_id = str(uuid.uuid4())
        else:
            effective_audit_receipt_id = raw_receipt_id

    response_extras = {"governance_decision": gov_summary} if gov_summary is not None else None
    try:
        updated, replayed = service.decide(
            candidate_id,
            action=payload.action,
            operator_id=actor_id,
            reason=payload.reason,
            audit_receipt_id=effective_audit_receipt_id,
            episodes=payload.episodes,
            target_env=payload.target_env,
            promotion_stage=payload.promotion_stage,
            governance_approval=gov_decision,
            deployment_plan_ref=payload.deployment_plan_ref,
            deployment_plan=verified_deployment_plan,
            deployment_approval=verified_deployment_approval,
            idempotency_key=idempotency_key,
            content=content,
            response_extras=response_extras,
            return_replayed=True,
        )
        if replayed:
            return {**updated, "meta": {**updated.get("meta", {}), "idempotent_replay": True}}
        return updated
    except TradeLessonCandidateError as exc:
        msg = str(exc)
        if "IDEMPOTENCY_CONFLICT" in msg:
            raise HTTPException(status_code=409, detail={"error": "IDEMPOTENCY_CONFLICT", "message": "different request", "retryable": False})
        raise HTTPException(status_code=422, detail={"error": "decision_failed", "message": msg}) from exc


def _risk_review_store() -> RiskReviewStore:
    path = _candidate_store_path().with_name("trade_lesson_risk_reviews.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    return RiskReviewStore(path)


class RiskReviewPayload(BaseModel):
    verdict: str


@app.post("/api/memory/trade-lessons/{candidate_id}/risk-review", status_code=201)
async def record_trade_lesson_risk_review(candidate_id: str, payload: RiskReviewPayload, authorization: Optional[str] = Header(None, alias="Authorization")):
    """Record a risk persona review. The reviewer is the verified caller identity and must hold the risk role."""
    ctx, tenant_id = _lesson_identity(authorization, write=True)
    if "risk" not in {str(r).lower() for r in ctx.roles}:
        raise HTTPException(status_code=403, detail="Risk persona review requires a verified risk role")
    candidate = _owned_lesson(candidate_id, tenant_id)
    if ctx.actor_id == candidate["persona_id"]:
        raise HTTPException(status_code=403, detail="A persona cannot review its own lesson")
    verdict = payload.verdict.strip().lower()
    if verdict not in {"approve", "reject"}:
        raise HTTPException(status_code=422, detail="verdict must be approve or reject")
    store = _candidate_store()
    with store.locked():
        if store.get(candidate_id) != candidate:
            raise HTTPException(status_code=409, detail="Lesson changed during risk review.")
        review = _risk_review_store().record(
            review_id=str(uuid.uuid4()), candidate=candidate, reviewer_persona_id=ctx.actor_id, verdict=verdict,
        )
    if verdict == "reject" and candidate.get("review_state") in {"proposed", "pending_review"} and candidate.get("target_env", "paper") == "paper":
        # D5: the risk persona's rejection is the paper-stage terminal decision (never a merge, never a promotion).
        try:
            _governance_service().decide(
                candidate_id, action="reject", operator_id=ctx.actor_id,
                reason=f"paper-scope rejection; risk persona review {review['review_id']} by {ctx.actor_id}: reject",
                audit_receipt_id=review["review_id"],
            )
        except TradeLessonCandidateError as exc:
            raise HTTPException(status_code=422, detail={"error": "paper_reject_failed", "message": str(exc)}) from exc
    return review


class PaperEndorsePayload(BaseModel):
    """Only the review id is accepted. Supporting episodes are never caller-supplied (D5): memory reads them
    from the trade journal owner, so an ``episodes`` field is rejected."""
    model_config = ConfigDict(extra="forbid")
    risk_review: Dict[str, Any]


def _journal_config() -> tuple[str, str]:
    base = (os.getenv("PANTHEON_TELEMETRY_API_URL") or os.getenv("PANTHEON_TELEMETRY_SERVICE_URL") or "").strip().rstrip("/")
    token = os.getenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "").strip()
    return base, token


def _read_journal_episode(episode_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
    """One episode projection from the trade journal owner (telemetry) with the service credential."""
    base, token = _journal_config()
    if not base or not token:
        raise RuntimeError("trade journal owner is not configured (PANTHEON_TELEMETRY_API_URL / PANTHEON_TELEMETRY_SERVICE_TOKEN)")
    request = urllib.request.Request(
        f"{base}/api/telemetry/trade-episodes/{urllib.parse.quote(episode_id, safe='')}",
        headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant_id}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=float(os.getenv("PANTHEON_MEMORY_JOURNAL_TIMEOUT", "5"))) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise RuntimeError(f"trade journal owner returned HTTP {exc.code}") from exc


def _supporting_episodes(candidate: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The candidate's supporting episodes as recorded by the journal owner; fails closed when any is unreadable."""
    ids = list(dict.fromkeys(str(i) for i in candidate.get("trade_episode_ids") or []))
    if not ids:
        raise HTTPException(status_code=422, detail={"error": "supporting_episodes_missing", "message": "Candidate cites no supporting episodes."})
    episodes: List[Dict[str, Any]] = []
    for episode_id in ids:
        try:
            episode = _read_journal_episode(episode_id, candidate["tenant_id"])
        except Exception as exc:
            raise HTTPException(status_code=503, detail={"error": "supporting_episodes_unavailable", "message": str(exc)[:200]}) from exc
        if not isinstance(episode, dict) or episode.get("trade_episode_id") != episode_id:
            raise HTTPException(status_code=422, detail={"error": "supporting_episode_not_found", "message": f"Journal has no episode {episode_id}."})
        if episode.get("tenant_id") != candidate["tenant_id"] or episode.get("persona_id") != candidate["persona_id"]:
            raise HTTPException(status_code=422, detail={"error": "supporting_episode_foreign", "message": f"Episode {episode_id} is not this persona's."})
        episodes.append(episode)
    return episodes


@app.post("/api/memory/trade-lessons/{candidate_id}/paper-endorse")
async def paper_endorse_trade_lesson(candidate_id: str, payload: PaperEndorsePayload, authorization: Optional[str] = Header(None, alias="Authorization")):
    """Paper-scope endorsement: gates over journal-read episodes + recorded risk persona review, then merge.

    The persona service principal (role ``persona-svc``) acts on the recorded risk review; every other caller
    needs the governance lesson roles. Sensitive lessons are refused either way."""
    ctx, tenant_id = _lesson_identity(authorization, write=True)
    if "persona-svc" not in {str(r).lower() for r in ctx.roles}:
        _authorize_lesson_action(ctx.actor_id, sorted(ctx.roles), action="lesson.decide")
        _authorize_lesson_action(ctx.actor_id, sorted(ctx.roles), action="lesson.merge")
    candidate = _owned_lesson(candidate_id, tenant_id)
    episodes = _supporting_episodes(candidate)
    try:
        return _governance_service().paper_endorse_and_merge(
            candidate_id, operator_id=ctx.actor_id, review_id=str(payload.risk_review.get("review_id") or ""),
            episodes=episodes, memory_store=_persona_store,
        )
    except TradeLessonCandidateError as exc:
        raise HTTPException(status_code=422, detail={"error": "paper_endorse_failed", "message": str(exc)}) from exc


@app.post("/api/memory/trade-lessons/{candidate_id}/merge")
async def merge_trade_lesson(
    candidate_id: str,
    actor_id: Optional[str] = Query(None),
    actor_roles: Optional[List[str]] = Query(None),
    deployment_plan_ref: Optional[str] = Query(None),
    x_actor_id: Optional[str] = Header(None, alias="X-Actor-ID"),
    x_actor_roles: Optional[str] = Header(None, alias="X-Actor-Roles"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    ctx, tenant_id = _lesson_identity(authorization, write=True)
    if (actor_id is not None and actor_id != ctx.actor_id) or (x_actor_id is not None and x_actor_id != ctx.actor_id):
        raise HTTPException(status_code=403, detail="Actor does not match verified identity")
    if (actor_roles is not None and set(actor_roles) != set(ctx.roles)) or (x_actor_roles is not None and set(_split_csv_values([x_actor_roles])) != set(ctx.roles)):
        raise HTTPException(status_code=403, detail="Actor roles do not match verified identity")
    effective_id, effective_roles = ctx.actor_id, sorted(ctx.roles)
    # The persona cycle (``persona-svc``) may only finish a paper lesson that is already endorsed; it gets
    # no decide authority. Every other caller, and every non-paper target, needs the governance lesson roles.
    persona_service = "persona-svc" in {str(r).lower() for r in effective_roles}
    if not persona_service:
        _authorize_lesson_action(effective_id, effective_roles, action="lesson.merge")

    candidate = _owned_lesson(candidate_id, tenant_id)
    paper = str(candidate.get("target_env") or "paper").strip().lower() == "paper"
    if persona_service and not paper:
        _authorize_lesson_action(effective_id, effective_roles, action="lesson.merge")

    gov_decision = plan = plan_approval = None
    # Revalidate approved receipt at merge for sensitive changes or canary/live target_env
    if requires_governance_approval(candidate):
        receipt = candidate.get("receipt") or {}
        audit_receipt_id = str(receipt.get("audit_receipt_id") or "").strip()
        if not audit_receipt_id:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "governance_approval_missing",
                    "message": "Missing audit_receipt_id for sensitive change at merge.",
                },
            )
        gov_decision, _ = _verify_lesson_governance_approval(
            candidate,
            tenant_id=tenant_id,
            requested_decision_id=audit_receipt_id,
            authorization=authorization,
            phase="merge",
        )
        cand_env = str(candidate.get("target_env") or "paper").strip().lower()
        if cand_env in {"canary", "live"}:
            plan, plan_approval = _resolve_lesson_deployment_plan(
                candidate,
                target_env=cand_env,
                tenant_id=tenant_id,
                governance_approval=gov_decision,
                requested_plan_ref=deployment_plan_ref,
                authorization=authorization,
                phase="merge",
            )

    # A paper lesson gets the same retrieval tags as the automatic paper path, from the journal owner's own
    # episode records. An unreadable journal leaves it endorsed (503/422); no tag is ever invented.
    episodes = _supporting_episodes(candidate) if paper else []
    try:
        updated = _governance_service().merge_to_memory(
            candidate_id, _persona_store, expected_candidate=candidate, episodes=episodes,
            governance_approval=gov_decision, deployment_plan_ref=deployment_plan_ref,
            deployment_plan=plan, deployment_approval=plan_approval,
        )
    except TradeLessonCandidateError as exc:
        raise HTTPException(status_code=422, detail={"error": "merge_failed", "message": str(exc)}) from exc
    return updated


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8086"))
    uvicorn.run("services.memory.main:app", host="0.0.0.0", port=port, reload=False)
