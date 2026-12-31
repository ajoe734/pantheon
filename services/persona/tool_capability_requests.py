"""Controlled Persona ToolCapabilityRequest owner, validation, and Governance submission (P1-A).

Routes typed capability-gap requests from ordinary Persona daily OODA cycles through the
existing Persona write owner and submits a stable, propose-only Governance approval record.

Security and ownership invariants:
* Only ``daily_cycle`` runs of ordinary (non-consultation) Personas may submit requests.
* Persona callers never supply trusted subject/tenant/session/run/approval identities.
* Shell/install commands, raw secrets/credentials, arbitrary URLs/endpoints, trading/order/
  capital/RuntimeBinding capabilities, and profile patches are rejected fail-closed (422).
* Submitting a ToolCapabilityRequest NEVER mutates the Persona's effective tools,
  tool_profile_id, capability_snapshot, profile_revision, or persona_harness.
* Persistence is bounded (per-persona and global caps + terminal retention cleanup) and
  idempotent by ``(tenant_id, persona_id, Idempotency-Key)`` with immutable ``content_digest``.
* Governance submission uses a deterministic ``decision_id``, GET-first readback, and
  propose-only authority; Governance remains the sole decision authority.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal, Mapping, Protocol
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from services.governance.approval_targets import TOOL_CAPABILITY_GAP_TYPES

CAPABILITY_GAP_TYPES: tuple[str, ...] = (
    "existing_tool_permission",
    "worker_activation",
    "missing_mcp_facade",
    "adapter_gap",
    "source_or_entitlement_gap",
    "underlying_oss_gap",
    "one_off_research_compute",
)
CapabilityGapType = Literal[
    "existing_tool_permission",
    "worker_activation",
    "missing_mcp_facade",
    "adapter_gap",
    "source_or_entitlement_gap",
    "underlying_oss_gap",
    "one_off_research_compute",
]
ReadWriteBehavior = Literal["read_only", "staged_artifact_write"]

ALLOWED_RUN_PURPOSES = frozenset({"daily_cycle"})
TERMINAL_REQUEST_STATES = frozenset({"declined", "expired", "revoked", "rejected"})
ENGINEERING_SYNC_STATUSES = frozenset({"approved", "expired", "revoked"})
TOOL_CAPABILITY_GOVERNANCE_TARGET = "tool_capability_request"

# Enforced bounded storage limits (registered in docs/operations/storage-manifest.json).
MAX_REQUESTS_PER_PERSONA = 200
MAX_REQUESTS_PER_TENANT = 1000
MAX_TOTAL_REQUESTS = 2000
MAX_REQUESTS_PER_RUN = 2
MAX_OWNER_REQUESTS_PER_RUN = 20
MAX_REQUEST_BYTES = 16384
DEFAULT_REQUEST_EXPIRY_DAYS = 30
TERMINAL_RETENTION_DAYS = 90
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200
OPEN_DEDUP_REQUEST_STATES = frozenset({"submitted", "under_review", "approved", "applied"})

# Keys that a model/persona must NEVER supply inside proposal parameters (host binds these).
UNTRUSTED_IDENTITY_KEYS = frozenset({
    "tenant_id",
    "persona_id",
    "session_id",
    "session_key",
    "run_id",
    "run_ref",
    "actor_id",
    "actor_role",
    "approval_id",
    "decision_id",
    "governance_decision_id",
    "profile_revision",
    "owner_user_id",
    "write_authority",
})

# Keys that are forbidden at any nesting depth inside a ToolCapabilityRequest payload.
FORBIDDEN_NESTED_KEYS = frozenset({
    "profile_patch",
    "allowed_tools",
    "tool_profile",
    "tool_allow",
    "allowlist",
    "deny",
    "sandbox",
    "credential",
    "credentials",
    "secret",
    "secrets",
    "api_key",
    "private_key",
    "password",
    "token",
    "auth_token",
    "bearer",
    "endpoint",
    "server_url",
    "webhook",
    "install_command",
    "shell_command",
    "command",
    "governance_decision",
    "approval_override",
    "runtime_binding",
    "order",
    "orders",
    "capital_limit",
    "risk_limit",
    "live_execute",
})

# Patterns forbidden anywhere in text fields (shell/install, secrets, arbitrary endpoints/URLs, profile patch).
_FORBIDDEN_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("arbitrary_url_or_endpoint", re.compile(r"\b(?:https?|wss?|ftp)://|169\.254\.169\.254|metadata\.google\.internal", re.I)),
    ("shell_or_install_command", re.compile(
        r"\b(?:pip\s+install|pip3\s+install|npm\s+install|apt-get|yum\s+install|brew\s+install|"
        r"curl\s+-|wget\s+|bash\s+-c|sh\s+-c|docker\s+run|chmod\s+|sudo\s+|powershell\b|rm\s+-rf)\b|\$\(|`[^`]+`",
        re.I,
    )),
    ("raw_credential_or_secret", re.compile(
        r"\b(?:bearer\s+[A-Za-z0-9._-]{8,}|api_key\s*=|secret\s*=|password\s*=|token\s*=|ghp_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{10,})|-----BEGIN\s+[A-Z ]*PRIVATE\s+KEY-----",
        re.I,
    )),
    ("profile_patch_or_privilege_mutation", re.compile(
        r"\b(?:profile_patch|allowed_tools|runtime_binding|runtimebinding|kill_switch|live_execute|bypass_governance)\b",
        re.I,
    )),
)

# Structured action & privilege-surface filter for capability identifiers.
# Allows legitimate read-only market/research terms (order_book, order_flow, broker_branch,
# capital_flows, limit_order_book, order_imbalance) while refusing shell/exec/secret/admin/
# OpenClaw-admin tools and order/trade/capital execution or mutation actions (submit_trade,
# place_order, execute_order, cancel_order, broker_order, capital_pool_rebalance, etc.).
_ALWAYS_FORBIDDEN_CAPABILITY_TOKENS = frozenset({
    "shell", "exec", "bash", "sh", "powershell", "subprocess",
    "secret", "secrets", "token", "credential", "credentials",
    "admin", "administrator", "sudo", "chmod",
    "gateway", "nodes", "canvas",
    "deploy", "runtimebinding",
})
_ALWAYS_FORBIDDEN_CAPABILITY_COMPOUNDS = frozenset({
    "sessions_send", "kill_switch", "sandbox_escape", "profile_patch",
    "runtime_binding", "lifecycle_promote", "live_execute",
    "capital_pool", "capital_binding", "capital_limit", "risk_limit",
    "live_trade", "live_trading", "live_order", "live_orders",
    "broker_order", "broker_orders", "broker_trade", "broker_trading", "broker_execution",
    "order_execution", "order_routing", "order_submission", "order_entry",
    "order_placement", "order_cancellation", "order_submit", "order_place", "order_cancel",
    "trade_execution", "trade_submission", "trade_entry", "trade_execute", "trade_submit",
    "submit_trade", "place_trade", "execute_trade", "send_trade", "route_trade", "cancel_trade",
    "submit_order", "place_order", "execute_order", "send_order", "route_order", "cancel_order",
    "modify_order", "amend_order",
})
_EXECUTION_ACTION_VERBS = frozenset({
    "submit", "place", "execute", "exec", "send", "cancel", "modify", "amend",
    "route", "fill", "liquidate", "rebalance", "allocate", "transfer", "withdraw",
    "deposit", "mutate", "write", "update", "override", "bypass", "promote",
    "activate", "bind", "unbind", "dispatch",
})
_EXECUTION_TARGET_NOUNS = frozenset({
    "order", "orders", "trade", "trades", "trading", "execution",
    "broker", "capital", "position", "positions", "portfolio", "pool",
    "binding", "bindings", "account", "margin", "leverage", "fill", "fills",
})
_LIVE_EXECUTION_MODIFIERS = frozenset({
    "live", "real", "production", "prod", "direct", "auto", "autonomous",
})
_SAFE_ORDER_RESEARCH_COMPOUNDS = frozenset({
    "order_book", "order_books", "order_flow", "order_flows",
    "order_imbalance", "order_depth", "limit_order",
})
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")

# Bounded Governance HTTP delivery timeouts (aligned strictly below controller's 20s timeout).
GOVERNANCE_DELIVERY_STEP_TIMEOUT_SECONDS = 4.0
GOVERNANCE_DELIVERY_TOTAL_TIMEOUT_SECONDS = 12.0

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _utc_now(now_fn: Callable[[], datetime] | None = None) -> str:
    dt = (now_fn or (lambda: datetime.now(timezone.utc)))()
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _parse_iso_aware(raw: str) -> datetime:
    text = str(raw or "").strip()
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(timezone.utc)


def capability_request_dedup_key(
    tenant_id: str,
    persona_id: str,
    req_dict: Mapping[str, Any],
) -> str:
    """Deterministic cross-cycle deduplication key for an unresolved Persona capability gap."""
    norm_op = re.sub(r"\s+", " ", str(req_dict.get("requested_operation") or "").strip().lower())
    return _canonical_digest([
        str(tenant_id or "").strip(),
        str(persona_id or "").strip(),
        str(req_dict.get("capability_gap_type") or "").strip().lower(),
        norm_op,
        str(req_dict.get("candidate_capability_ref") or "").strip().lower(),
        str(req_dict.get("underlying_oss_candidate") or "").strip().lower(),
        str(req_dict.get("existing_adapter_ref") or "").strip().lower(),
    ])


def intake_enabled() -> bool:
    """Rollback switch: disabling stops new intake while preserving reads and retries."""
    raw = os.getenv("PANTHEON_TOOL_CAPABILITY_REQUEST_INTAKE_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class ToolCapabilityRequestError(ValueError):
    """Fail-closed domain error with an explicit HTTP status and machine reason."""

    def __init__(self, reason: str, status_code: int = 422, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.status_code = status_code
        self.detail = detail or reason


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CapabilityBudget(_Strict):
    max_calls_per_run: int = Field(default=4, ge=1, le=100)
    max_latency_seconds: int = Field(default=60, ge=1, le=600)
    cost_cap_note: str = Field(min_length=1, max_length=200, pattern=r"\S")


def scan_forbidden_capability_payload(
    value: Any,
    *,
    reject_identity_keys: bool = False,
    path: str = "",
) -> list[str]:
    """Recursively reject forbidden nested keys, shell/install commands, secrets, URLs, and profile patches."""
    errors: list[str] = []
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key).strip()
            lowered = key.lower()
            loc = f"{path}.{key}" if path else key
            if reject_identity_keys and lowered in UNTRUSTED_IDENTITY_KEYS:
                errors.append(f"untrusted_identity_field:{loc}")
            if lowered in FORBIDDEN_NESTED_KEYS:
                errors.append(f"forbidden_field:{loc}")
            errors.extend(
                scan_forbidden_capability_payload(
                    nested, reject_identity_keys=reject_identity_keys, path=loc
                )
            )
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            errors.extend(
                scan_forbidden_capability_payload(
                    item, reject_identity_keys=reject_identity_keys, path=f"{path}[{idx}]"
                )
            )
    elif isinstance(value, str):
        if _CONTROL_CHARS_RE.search(value):
            errors.append(f"control_characters_forbidden:{path or 'value'}")
        for label, pattern in _FORBIDDEN_VALUE_PATTERNS:
            if pattern.search(value):
                errors.append(f"{label}:{path or 'value'}")
    return errors


def _tokenize_capability_text(text: str) -> list[str]:
    decamel = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", str(text or "").strip())
    return [tok for tok in _TOKEN_SPLIT_RE.split(decamel.lower()) if tok]


def is_forbidden_capability_identifier(text: str) -> bool:
    """Structured action filter: allows research nouns like order_book/order_flow/broker_branch/capital_flows
    while blocking OpenClaw admin/group tools, shell/secrets, and trade/order/capital execution actions."""
    raw = str(text or "").strip()
    if not raw:
        return False
    lowered = raw.lower()
    if "group:" in lowered or lowered == "message":
        return True
    tokens = _tokenize_capability_text(raw)
    if not tokens:
        return False
    token_set = set(tokens)
    if token_set & _ALWAYS_FORBIDDEN_CAPABILITY_TOKENS:
        return True
    # Check adjacent bigram compounds (e.g. submit_trade, place_order, capital_pool, runtime_binding).
    bigrams = {f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1)}
    if bigrams & _ALWAYS_FORBIDDEN_CAPABILITY_COMPOUNDS:
        return True
    # Structured action check: execution/mutation verb + trading/order/broker/capital noun anywhere in identifier.
    if (token_set & _EXECUTION_ACTION_VERBS) and (token_set & _EXECUTION_TARGET_NOUNS):
        return True
    # Trading actions with live/execution modifiers or bare trade/trading identifier.
    if token_set & {"trade", "trades", "trading"}:
        if len(tokens) == 1 or (token_set & (_EXECUTION_ACTION_VERBS | _LIVE_EXECUTION_MODIFIERS | {"execution", "broker"})):
            return True
    # Bare 'order'/'orders' or order combined with execution/live/broker modifiers unless purely safe market-microstructure compound.
    if token_set & {"order", "orders"}:
        has_safe_order_compound = bool(bigrams & _SAFE_ORDER_RESEARCH_COMPOUNDS)
        if not has_safe_order_compound and (
            len(tokens) == 1
            or bool(token_set & (_EXECUTION_ACTION_VERBS | _LIVE_EXECUTION_MODIFIERS | {"broker", "execution", "routing", "entry", "placement", "submission", "cancellation"}))
        ):
            return True
    return False


def _check_capability_identifier_surface(field_name: str, text: str) -> list[str]:
    if is_forbidden_capability_identifier(text):
        return [f"forbidden_capability_surface:{field_name}"]
    return []


class ToolCapabilityProposalParameters(_Strict):
    """Persona-fillable typed ToolCapabilityRequest fields (v2 seven-category intake)."""

    capability_gap_type: CapabilityGapType
    research_question: str = Field(min_length=1, max_length=1000, pattern=r"\S")
    requested_operation: str = Field(min_length=1, max_length=400, pattern=r"\S")
    capability_tags: list[str] = Field(min_length=1, max_length=20)
    why_existing_insufficient: str = Field(min_length=1, max_length=1500, pattern=r"\S")
    expected_input: str = Field(min_length=1, max_length=800, pattern=r"\S")
    expected_output: str = Field(min_length=1, max_length=800, pattern=r"\S")
    expected_artifact: str = Field(default="research_evidence_ref", min_length=1, max_length=400, pattern=r"\S")
    data_classes: list[str] = Field(min_length=1, max_length=20)
    min_data_scope: str = Field(min_length=1, max_length=800, pattern=r"\S")
    read_write_behavior: ReadWriteBehavior = "read_only"
    budget: CapabilityBudget
    acceptance_cases: list[str] = Field(min_length=1, max_length=10)
    candidate_capability_ref: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")
    underlying_oss_candidate: str | None = Field(default=None, min_length=1, max_length=160, pattern=r"\S")
    existing_adapter_ref: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")
    alternatives: list[str] = Field(default_factory=list, max_length=10)
    expiry: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"\S")
    snapshot_id: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")

    @field_validator("capability_tags", "data_classes", "acceptance_cases", "alternatives")
    @classmethod
    def _non_blank_strings(cls, items: list[str], info: Any) -> list[str]:
        cleaned: list[str] = []
        max_len = 600 if info.field_name in {"acceptance_cases", "alternatives"} else 80
        for item in items:
            if not isinstance(item, str) or not item.strip() or len(item) > max_len:
                raise ValueError(f"{info.field_name} entries must be non-blank strings <= {max_len} chars")
            cleaned.append(item.strip())
        return cleaned

    @field_validator("expiry")
    @classmethod
    def _validate_expiry(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _parse_iso_aware(value)
        return value.strip()

    @model_validator(mode="after")
    def _validate_safety_surface(self) -> "ToolCapabilityProposalParameters":
        if self.capability_gap_type not in TOOL_CAPABILITY_GAP_TYPES:
            raise ValueError("capability_gap_type is not one of the seven governed categories")
        dumped = self.model_dump(mode="json")
        errors = scan_forbidden_capability_payload(dumped, reject_identity_keys=False)
        for field_name in (
            "requested_operation",
            "candidate_capability_ref",
            "underlying_oss_candidate",
            "existing_adapter_ref",
        ):
            val = getattr(self, field_name)
            if isinstance(val, str) and val.strip():
                errors.extend(_check_capability_identifier_surface(field_name, val))
        for tag in self.capability_tags:
            errors.extend(_check_capability_identifier_surface("capability_tags", tag))
        for dc in self.data_classes:
            errors.extend(_check_capability_identifier_surface("data_classes", dc))
        existing_adapter_ref = str(self.existing_adapter_ref or "").strip()
        underlying_oss = str(self.underlying_oss_candidate or "").strip()
        if self.capability_gap_type == "missing_mcp_facade":
            if not existing_adapter_ref and not underlying_oss:
                errors.append("missing_mcp_facade_requires_existing_oss_or_adapter_ref")
        elif self.capability_gap_type == "adapter_gap":
            if not existing_adapter_ref and not underlying_oss:
                errors.append("adapter_gap_requires_existing_adapter_or_oss_ref")
        elif self.capability_gap_type == "underlying_oss_gap":
            if not self.alternatives:
                errors.append("underlying_oss_gap_requires_evaluated_alternatives")
            if len(self.acceptance_cases) < 2:
                errors.append("underlying_oss_gap_requires_positive_and_negative_acceptance_cases")
        if errors:
            raise ValueError("; ".join(sorted(set(errors))))
        return self


def validate_tool_capability_proposal_parameters(raw_params: Any) -> ToolCapabilityProposalParameters:
    """Validate raw proposal parameters from persona_proposal_submit (rejects identity spoofing too)."""
    if not isinstance(raw_params, Mapping):
        raise ValueError("tool_capability_request parameters must be an object")
    pre_errors = scan_forbidden_capability_payload(raw_params, reject_identity_keys=True)
    if pre_errors:
        raise ValueError("; ".join(sorted(set(pre_errors))))
    try:
        return ToolCapabilityProposalParameters.model_validate(dict(raw_params))
    except ValidationError as exc:
        msg = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())[:400]
        raise ValueError(msg) from exc


class CreateToolCapabilityRequestBody(_Strict):
    """Controller-submitted body for POST /api/personas/{persona_id}/tool-capability-requests.

    tenant_id and persona_id are intentionally excluded: the owner binds persona_id from the
    URL path and tenant_id from the verified authentication token + X-Tenant-Id header.
    """

    run_purpose: str = Field(min_length=1, max_length=80, pattern=r"\S")
    session_ref: str = Field(min_length=1, max_length=200, pattern=r"\S")
    run_ref: str = Field(min_length=1, max_length=200, pattern=r"\S")
    packet_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    case_file_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    proposal_index: int = Field(ge=0, le=100)
    snapshot_id: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")
    profile_revision: str | None = Field(default=None, min_length=1, max_length=200, pattern=r"\S")
    evidence_refs: list[str] = Field(min_length=1, max_length=100)
    cited_case_file_item_ids: list[str] = Field(default_factory=list, max_length=100)
    reason: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    request: ToolCapabilityProposalParameters

    @field_validator("evidence_refs", "cited_case_file_item_ids")
    @classmethod
    def _clean_refs(cls, refs: list[str], info: Any) -> list[str]:
        out: list[str] = []
        for item in refs:
            if not isinstance(item, str) or not item.strip() or len(item) > 300:
                raise ValueError(f"{info.field_name} entries must be non-blank strings <= 300 chars")
            out.append(item.strip())
        return out

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> "CreateToolCapabilityRequestBody":
        errors = scan_forbidden_capability_payload(
            {"reason": self.reason, "evidence_refs": self.evidence_refs},
            reject_identity_keys=False,
        )
        if self.request.snapshot_id and self.snapshot_id and self.request.snapshot_id != self.snapshot_id:
            errors.append("snapshot_id_mismatch_between_run_and_request")
        if errors:
            raise ValueError("; ".join(sorted(set(errors))))
        return self


class GovernanceProposalSender(Protocol):
    def __call__(self, payload: dict[str, Any]) -> dict[str, Any]: ...


def http_tool_capability_governance_sender(
    payload: dict[str, Any],
    *,
    urlopen_fn: Callable[..., Any] = urlopen,
    step_timeout_seconds: float = GOVERNANCE_DELIVERY_STEP_TIMEOUT_SECONDS,
    total_timeout_seconds: float = GOVERNANCE_DELIVERY_TOTAL_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """GET-first + idempotent POST to existing Governance approvals API (propose-only principal)."""
    from services.service_token_file import configured_service_token

    base = (
        os.getenv("PANTHEON_GOVERNANCE_API_URL")
        or os.getenv("PANTHEON_GOVERNANCE_SERVICE_URL")
        or ""
    ).rstrip("/")
    token = ""
    for env_key in (
        "TOOL_CAPABILITY_PROPOSER_TOKEN",
        "LESSON_RULE_PROPOSER_TOKEN",
        "GOVERNANCE_PROPOSER_TOKEN",
    ):
        try:
            candidate = configured_service_token(env_key)
        except RuntimeError:
            candidate = ""
        if candidate:
            token = candidate
            break
    if not base or not token:
        raise ToolCapabilityRequestError("governance_unavailable", 503)

    decision_id = str(payload["decision_id"])
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "Idempotency-Key": decision_id,
    }
    base_url = f"{base}/api/governance/approvals"
    get_url = f"{base_url}/{quote(decision_id, safe='')}"
    deadline = time.monotonic() + max(0.5, float(total_timeout_seconds))

    def _next_timeout() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ToolCapabilityRequestError("governance_unavailable", 503, "governance delivery timeout budget exceeded")
        return min(max(0.5, float(step_timeout_seconds)), remaining)

    # 1. GET-first readback by stable decision_id so restarts/timeouts never duplicate proposals.
    try:
        with urlopen_fn(Request(get_url, headers=headers, method="GET"), timeout=_next_timeout()) as resp:
            return json.load(resp)
    except ToolCapabilityRequestError:
        raise
    except HTTPError as exc:
        if exc.code != 404:
            raise ToolCapabilityRequestError("governance_unavailable", 503) from exc
    except Exception as exc:
        raise ToolCapabilityRequestError("governance_unavailable", 503) from exc

    # 2. Idempotent POST; on 409 conflict, read back the exact decision_id.
    try:
        try:
            with urlopen_fn(
                Request(base_url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"),
                timeout=_next_timeout(),
            ) as resp:
                return json.load(resp)
        except HTTPError as exc:
            if exc.code != 409:
                raise
            with urlopen_fn(Request(get_url, headers=headers, method="GET"), timeout=_next_timeout()) as resp:
                return json.load(resp)
    except ToolCapabilityRequestError:
        raise
    except Exception as exc:
        raise ToolCapabilityRequestError("governance_unavailable", 503) from exc


class PersistentToolCapabilityRequestOwner:
    """Durable Persona-owned store and Governance submitter for ToolCapabilityRequest."""

    def __init__(
        self,
        records: Any,
        persona_owner: Any,
        *,
        capability_owner: Any | None = None,
        governance_sender: GovernanceProposalSender | None = None,
        proposer_id: str | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        max_per_persona: int = MAX_REQUESTS_PER_PERSONA,
        max_per_tenant: int = MAX_REQUESTS_PER_TENANT,
        max_total: int = MAX_TOTAL_REQUESTS,
        max_per_run: int = MAX_OWNER_REQUESTS_PER_RUN,
    ) -> None:
        self.records = records
        self.personas = persona_owner
        self.capability_owner = capability_owner
        self.send_governance = governance_sender or http_tool_capability_governance_sender
        self.proposer_id = (
            proposer_id
            or os.getenv("PANTHEON_TOOL_CAPABILITY_PROPOSER_ID")
            or os.getenv("PANTHEON_LESSON_RULE_PROPOSER_ID")
            or "persona-svc"
        )
        self.now = now
        self.max_per_persona = max(1, int(max_per_persona))
        self.max_per_tenant = max(1, int(max_per_tenant))
        self.max_total = max(1, int(max_total))
        self.max_per_run = max(1, int(max_per_run))

    @staticmethod
    def _request_id(tenant_id: str, persona_id: str, idempotency_key: str) -> str:
        digest = _canonical_digest([tenant_id, persona_id, idempotency_key])
        return "tcr-" + digest[:24]

    @staticmethod
    def _decision_id(
        tenant_id: str,
        persona_id: str,
        request_id: str,
        version: int,
        content_digest: str,
    ) -> str:
        digest = _canonical_digest([tenant_id, persona_id, request_id, version, content_digest])
        return "toolcap-" + digest[:24]

    def _is_row_overdue(self, row: Mapping[str, Any], now_dt: datetime) -> bool:
        if row.get("status") not in {"submitted", "under_review"}:
            return False
        req_obj = row.get("request") if isinstance(row.get("request"), Mapping) else {}
        explicit_exp = req_obj.get("expiry")
        if isinstance(explicit_exp, str) and explicit_exp.strip():
            try:
                if _parse_iso_aware(explicit_exp) <= now_dt:
                    return True
            except Exception:
                pass
        created_raw = row.get("created_at")
        if isinstance(created_raw, str) and created_raw.strip():
            try:
                if _parse_iso_aware(created_raw) + timedelta(days=DEFAULT_REQUEST_EXPIRY_DAYS) <= now_dt:
                    return True
            except Exception:
                pass
        return False

    def expire_overdue_requests(
        self,
        *,
        persona_id: str | None = None,
        tenant_id: str | None = None,
        actor_id: str = "system:expiry",
    ) -> list[str]:
        """Transition overdue unapproved requests to terminal 'expired' state via CAS."""
        now_dt = self.now()
        expired_ids: list[str] = []
        for row in self.records.list_all():
            if not isinstance(row, Mapping):
                continue
            if tenant_id and row.get("tenant_id") != tenant_id:
                continue
            if persona_id and row.get("persona_id") != persona_id:
                continue
            if not self._is_row_overdue(row, now_dt):
                continue
            rid = str(row.get("request_id") or "")
            if not rid:
                continue
            updated = self.record_apply_transition(
                request_id=rid,
                status="expired",
                actor_id=actor_id,
                profile_changed=False,
                governance_decision_state="expired",
                persona_summary="Capability gap request expired before approval; effective tools unchanged.",
            )
            if updated is not None and updated.get("status") == "expired":
                expired_ids.append(rid)
        return expired_ids

    def transition_terminal_status(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str,
        status: Literal["declined", "rejected", "expired", "revoked"],
        actor_id: str,
        reason: str | None = None,
        governance_decision_state: str | None = None,
        governance_rationale: str | None = None,
    ) -> dict[str, Any]:
        """Explicitly transition a ToolCapabilityRequest to a terminal status (declined/rejected/expired/revoked)."""
        if status not in TERMINAL_REQUEST_STATES:
            raise ToolCapabilityRequestError("invalid_terminal_status", 422)
        current = self.get(persona_id=persona_id, tenant_id=tenant_id, request_id=request_id)
        if current.get("status") == status:
            return current
        summary_map = {
            "declined": "Capability gap request declined; effective tools unchanged.",
            "rejected": "Capability gap request rejected by Governance; effective tools unchanged.",
            "expired": "Capability gap request expired; effective tools unchanged.",
            "revoked": "Capability gap request revoked; effective tools unchanged.",
        }
        updated = self.record_apply_transition(
            request_id=request_id,
            status=status,
            actor_id=actor_id,
            profile_changed=False,
            apply_last_error=reason,
            governance_decision_state=governance_decision_state or status,
            governance_rationale=governance_rationale,
            persona_summary=summary_map[status],
        )
        if updated is None:
            raise ToolCapabilityRequestError("request_not_found", 404)
        return updated

    def record_engineering_sync(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str,
        status: str,
        content_digest: str,
        actor_id: str,
        persona_summary: str | None = None,
    ) -> dict[str, Any]:
        """Write back a restricted DEV-A engineering receipt summary (never mutates the tool profile).

        Digest-bound to the stored request; a terminal request is never regressed to an active
        engineering state, and ``profile_changed`` is always forced to ``False``.
        """
        if status not in ENGINEERING_SYNC_STATUSES:
            raise ToolCapabilityRequestError("invalid_engineering_sync_status", 422)
        current = self.get(persona_id=persona_id, tenant_id=tenant_id, request_id=request_id)
        if str(current.get("content_digest") or "") != str(content_digest or ""):
            raise ToolCapabilityRequestError("content_digest_mismatch", 409)
        # A terminal request (declined/rejected/expired/revoked) is final: an engineering receipt can neither
        # reactivate it nor relabel one terminal outcome as another (declined/rejected must never become revoked).
        if current.get("status") in TERMINAL_REQUEST_STATES and status != current.get("status"):
            return current
        summary = str(persona_summary)[:400] if persona_summary else None
        if current.get("status") == status and (summary or "") == (current.get("persona_summary") or ""):
            return current
        updated = self.record_apply_transition(
            request_id=request_id,
            status=status,
            actor_id=actor_id,
            profile_changed=False,
            persona_summary=summary,
        )
        if updated is None:
            raise ToolCapabilityRequestError("request_not_found", 404)
        return updated

    def reconcile_terminal_statuses(
        self,
        *,
        persona_id: str | None = None,
        tenant_id: str | None = None,
        governance_reader: Callable[[str], Mapping[str, Any] | None] | None = None,
        actor_id: str = "persona-svc",
    ) -> dict[str, Any]:
        """Transition overdue requests to expired and sync Governance terminal outcomes (rejected/declined/revoked/expired)."""
        expired_ids = self.expire_overdue_requests(
            persona_id=persona_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
        )
        transitioned: dict[str, str] = {rid: "expired" for rid in expired_ids}
        if callable(governance_reader):
            gov_state_map = {
                "rejected": "rejected",
                "declined": "declined",
                "withdrawn": "declined",
                "cancelled": "declined",
                "revoked": "revoked",
                "expired": "expired",
            }
            for row in self.records.list_all():
                if not isinstance(row, Mapping):
                    continue
                if tenant_id and row.get("tenant_id") != tenant_id:
                    continue
                if persona_id and row.get("persona_id") != persona_id:
                    continue
                if row.get("status") in TERMINAL_REQUEST_STATES:
                    continue
                did = str(row.get("governance_decision_id") or "").strip()
                rid = str(row.get("request_id") or "").strip()
                if not did or not rid:
                    continue
                try:
                    gov = governance_reader(did)
                except Exception:
                    continue
                if not isinstance(gov, Mapping):
                    continue
                g_state = str(gov.get("decision_state") or gov.get("status") or "").strip().lower()
                mapped = gov_state_map.get(g_state)
                if mapped:
                    updated = self.record_apply_transition(
                        request_id=rid,
                        status=mapped,
                        actor_id=actor_id,
                        profile_changed=False,
                        governance_decision_state=g_state,
                        governance_rationale=str(gov.get("rationale") or "")[:400] or None,
                        persona_summary=f"Governance decision {mapped}; effective tools unchanged.",
                    )
                    if updated is not None:
                        transitioned[rid] = mapped
        return {"transitioned_count": len(transitioned), "transitioned": transitioned}

    def _prune_terminal_if_needed(self, persona_id: str, tenant_id: str = "") -> None:
        """Bounded storage enforcement: expire overdue rows and prune terminal records beyond retention window."""
        self.expire_overdue_requests(persona_id=persona_id, tenant_id=tenant_id or None)
        rows = [r for r in self.records.list_all() if isinstance(r, Mapping)]
        tenant_count = sum(1 for r in rows if tenant_id and r.get("tenant_id") == tenant_id)
        persona_count = sum(1 for r in rows if r.get("persona_id") == persona_id)
        if len(rows) < self.max_total and persona_count < self.max_per_persona and tenant_count < self.max_per_tenant:
            return
        cutoff = self.now() - timedelta(days=TERMINAL_RETENTION_DAYS)
        delete_cas = getattr(self.records, "delete_if_matches", None)
        delete_fn = getattr(self.records, "delete", None)
        if not callable(delete_cas) and not callable(delete_fn):
            return
        for row in rows:
            if row.get("status") not in TERMINAL_REQUEST_STATES:
                continue
            ts_raw = row.get("updated_at") or row.get("created_at")
            try:
                ts = _parse_iso_aware(str(ts_raw))
            except Exception:
                continue
            if ts <= cutoff and row.get("request_id"):
                try:
                    if callable(delete_cas):
                        delete_cas(row["request_id"], dict(row))
                    elif callable(delete_fn):
                        delete_fn(row["request_id"])
                except Exception:
                    pass

    def _enforce_cap(self, persona_id: str, tenant_id: str = "", run_ref: str = "") -> None:
        self._prune_terminal_if_needed(persona_id, tenant_id)
        rows = [r for r in self.records.list_all() if isinstance(r, Mapping)]
        if tenant_id and sum(1 for r in rows if r.get("tenant_id") == tenant_id) >= self.max_per_tenant:
            raise ToolCapabilityRequestError("tool_capability_request_tenant_cap_reached", 429)
        if sum(1 for r in rows if r.get("persona_id") == persona_id) >= self.max_per_persona:
            raise ToolCapabilityRequestError("tool_capability_request_persona_cap_reached", 429)
        if len(rows) >= self.max_total:
            raise ToolCapabilityRequestError("tool_capability_request_cap_reached", 429)
        if run_ref:
            active_in_run = sum(
                1
                for r in rows
                if r.get("tenant_id") == tenant_id
                and r.get("persona_id") == persona_id
                and str(r.get("run_ref") or "") == run_ref
                and r.get("status") not in TERMINAL_REQUEST_STATES
            )
            if active_in_run >= self.max_per_run:
                raise ToolCapabilityRequestError("tool_capability_request_run_cap_reached", 429)

    def _verify_snapshot_binding(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        snapshot_id: str | None,
        candidate_ref: str | None,
    ) -> None:
        if not snapshot_id or self.capability_owner is None:
            return
        try:
            snap = self.capability_owner.get(snapshot_id).model_dump(mode="json")
        except Exception as exc:
            raise ToolCapabilityRequestError("capability_snapshot_not_found", 422) from exc
        snap_meta = snap.get("metadata") if isinstance(snap.get("metadata"), Mapping) else {}
        snap_tenant = str(snap_meta.get("tenant_id") or "").strip()
        if snap.get("persona_id") != persona_id or (snap_tenant and snap_tenant != tenant_id):
            raise ToolCapabilityRequestError("capability_snapshot_scope_mismatch", 422)
        if candidate_ref:
            req_list = snap_meta.get("requestable_capabilities")
            if isinstance(req_list, list) and req_list:
                # If the snapshot exposes explicit requestable catalog metadata with tenant scope,
                # verify the candidate is not explicitly bound to another tenant.
                for item in req_list:
                    if not isinstance(item, Mapping):
                        continue
                    cid = str(item.get("capability_id") or item.get("name") or "").strip()
                    if cid == candidate_ref:
                        item_tenant = str(item.get("tenant_id") or "").strip()
                        if item_tenant and item_tenant != tenant_id:
                            raise ToolCapabilityRequestError("candidate_capability_tenant_mismatch", 403)

    def _build_governance_payload(self, record: Mapping[str, Any]) -> dict[str, Any]:
        req = record["request"]
        return {
            "decision_id": record["governance_decision_id"],
            "expected_version": 0,
            "tenant_id": record["tenant_id"],
            "owner_user_id": self.proposer_id,
            "target_type": TOOL_CAPABILITY_GOVERNANCE_TARGET,
            "target_id": record["request_id"],
            "target_version": str(record["version"]),
            "risk_level": "high",
            "persona_id": record["persona_id"],
            "proposal_id": record["request_id"],
            "proposal_revision": int(record["version"]),
            "proposal_content_digest": record["content_digest"],
            "subject": {
                "request_id": record["request_id"],
                "persona_id": record["persona_id"],
                "capability_gap_type": req["capability_gap_type"],
                "requested_operation": req["requested_operation"],
                "content_digest": record["content_digest"],
                "run_purpose": record["run_purpose"],
                "session_ref": record["session_ref"],
                "run_ref": record["run_ref"],
                "packet_id": record["packet_id"],
                "case_file_id": record["case_file_id"],
                "snapshot_id": record.get("snapshot_id"),
                "candidate_capability_ref": req.get("candidate_capability_ref"),
                "underlying_oss_candidate": req.get("underlying_oss_candidate"),
                "existing_adapter_ref": req.get("existing_adapter_ref"),
                "read_write_behavior": req["read_write_behavior"],
                "data_classes": list(req["data_classes"]),
                "min_data_scope": req["min_data_scope"],
                "budget": copy.deepcopy(req["budget"]),
                "evidence_refs": list(record["evidence_refs"]),
                "profile_revision_at_submit": record.get("profile_revision_at_submit"),
            },
        }

    def _deliver_to_governance(self, record: dict[str, Any], actor_id: str) -> dict[str, Any]:
        payload = self._build_governance_payload(record)
        try:
            receipt = self.send_governance(payload)
        except ToolCapabilityRequestError as exc:
            self._save_cas(
                record,
                governance_delivery_status="pending",
                governance_last_error=exc.reason,
                updated_at=_utc_now(self.now),
            )
            raise
        except Exception as exc:
            self._save_cas(
                record,
                governance_delivery_status="pending",
                governance_last_error="governance_unavailable",
                updated_at=_utc_now(self.now),
            )
            raise ToolCapabilityRequestError("governance_unavailable", 503) from exc

        if not isinstance(receipt, Mapping):
            self._save_cas(
                record,
                governance_delivery_status="pending",
                governance_last_error="governance_receipt_invalid",
                updated_at=_utc_now(self.now),
            )
            raise ToolCapabilityRequestError("governance_receipt_binding_mismatch", 502)

        if (
            receipt.get("decision_id") != payload["decision_id"]
            or receipt.get("tenant_id") != record["tenant_id"]
            or receipt.get("target_type") != TOOL_CAPABILITY_GOVERNANCE_TARGET
            or receipt.get("target_id") != record["request_id"]
            or str(receipt.get("target_version") or "") != str(record["version"])
            or receipt.get("persona_id") != record["persona_id"]
            or receipt.get("proposal_content_digest") != record["content_digest"]
        ):
            self._save_cas(
                record,
                governance_delivery_status="pending",
                governance_last_error="governance_receipt_binding_mismatch",
                updated_at=_utc_now(self.now),
            )
            raise ToolCapabilityRequestError("governance_receipt_binding_mismatch", 502)

        now_iso = _utc_now(self.now)
        decision_state = str(receipt.get("decision_state") or "proposed")
        audit = list(record.get("audit") or [])
        audit.append({
            "action": "governance_proposed",
            "actor_id": actor_id,
            "at": now_iso,
            "decision_id": payload["decision_id"],
            "decision_state": decision_state,
        })
        return self._save_cas(
            record,
            status="under_review",
            governance_delivery_status="submitted",
            governance_decision_state=decision_state,
            governance_last_error=None,
            updated_at=now_iso,
            audit=audit,
        )

    def _save_cas(self, current: dict[str, Any], **changes: Any) -> dict[str, Any]:
        updated = {**current, **changes}
        committed, latest = self.records.compare_and_set(current["request_id"], current, updated)
        return copy.deepcopy(updated if committed else (latest or self.records.get(current["request_id"])))

    def record_apply_transition(
        self,
        *,
        request_id: str,
        status: str,
        actor_id: str,
        applied_revision_id: str | None = None,
        effective_snapshot_id: str | None = None,
        profile_changed: bool | None = None,
        apply_last_error: str | None = None,
        governance_decision_state: str | None = None,
        governance_rationale: str | None = None,
        persona_summary: str | None = None,
    ) -> dict[str, Any] | None:
        """CAS-update request lifecycle status during P1-B apply, sync/effective, apply_failed, or revoke."""
        for _ in range(5):
            current = self.records.get(request_id)
            if not isinstance(current, Mapping):
                return None
            cur_dict = dict(current)
            now_iso = _utc_now(self.now)
            audit = list(cur_dict.get("audit") or [])
            audit.append({
                "action": f"profile_{status}",
                "actor_id": actor_id,
                "at": now_iso,
                **({"applied_revision_id": applied_revision_id} if applied_revision_id else {}),
                **({"effective_snapshot_id": effective_snapshot_id} if effective_snapshot_id else {}),
                **({"apply_last_error": apply_last_error} if apply_last_error else {}),
            })
            changes: dict[str, Any] = {
                "status": status,
                "updated_at": now_iso,
                "audit": audit[-50:],
            }
            if applied_revision_id is not None:
                changes["applied_revision_id"] = applied_revision_id
            if effective_snapshot_id is not None:
                changes["effective_snapshot_id"] = effective_snapshot_id
            if profile_changed is not None:
                changes["profile_changed"] = bool(profile_changed)
            changes["apply_last_error"] = apply_last_error
            if governance_decision_state is not None:
                changes["governance_decision_state"] = governance_decision_state
            if governance_rationale is not None:
                changes["governance_rationale"] = governance_rationale
            if persona_summary is not None:
                changes["persona_summary"] = persona_summary
            updated = {**cur_dict, **changes}
            committed, latest = self.records.compare_and_set(request_id, cur_dict, updated)
            if committed:
                return copy.deepcopy(updated)
            if latest is None:
                return None
        return None

    def submit(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        body: CreateToolCapabilityRequestBody,
        idempotency_key: str,
        actor_id: str,
    ) -> tuple[dict[str, Any], bool]:
        """Persist and route one ToolCapabilityRequest. Returns (record, created_bool)."""
        clean_key = str(idempotency_key or "").strip()
        if not clean_key or len(clean_key) > 200:
            raise ToolCapabilityRequestError("idempotency_key_required", 422)
        if body.run_purpose not in ALLOWED_RUN_PURPOSES:
            raise ToolCapabilityRequestError("purpose_not_allowed", 403)

        from services.persona.write_owner import PersonaNotFound

        try:
            persona = self.personas.get(persona_id)
        except PersonaNotFound as exc:
            raise ToolCapabilityRequestError("persona_not_found", 404) from exc
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            # Hide cross-tenant persona existence per owner policy.
            raise ToolCapabilityRequestError("persona_not_found", 404)
        if persona.lifecycle_state == "consultable" or persona.status != "active":
            raise ToolCapabilityRequestError("purpose_not_allowed", 403)

        effective_snapshot_id = body.snapshot_id or body.request.snapshot_id
        self._verify_snapshot_binding(
            persona_id=persona_id,
            tenant_id=tenant_id,
            snapshot_id=effective_snapshot_id,
            candidate_ref=body.request.candidate_capability_ref,
        )

        persona_meta = persona.metadata if isinstance(persona.metadata, Mapping) else {}
        profile_rev = (
            body.profile_revision
            or str(persona_meta.get("profile_revision") or "").strip()
            or None
        )

        req_dict = body.request.model_dump(mode="json")
        immutable_content = {
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "run_purpose": body.run_purpose,
            "session_ref": body.session_ref,
            "run_ref": body.run_ref,
            "packet_id": body.packet_id,
            "case_file_id": body.case_file_id,
            "proposal_index": body.proposal_index,
            "snapshot_id": effective_snapshot_id,
            "profile_revision": profile_rev,
            "evidence_refs": list(body.evidence_refs),
            "cited_case_file_item_ids": list(body.cited_case_file_item_ids),
            "reason": body.reason,
            "request": req_dict,
        }
        serialized_bytes = len(_canonical_json(immutable_content).encode("utf-8"))
        if serialized_bytes > MAX_REQUEST_BYTES:
            raise ToolCapabilityRequestError("request_payload_too_large", 422)

        content_digest = _canonical_digest(immutable_content)
        request_id = self._request_id(tenant_id, persona_id, clean_key)

        existing = self.records.get(request_id)
        if existing is not None:
            if existing.get("tenant_id") != tenant_id or existing.get("persona_id") != persona_id:
                raise ToolCapabilityRequestError("request_not_found", 404)
            if existing.get("content_digest") != content_digest:
                raise ToolCapabilityRequestError("idempotency_key_conflict", 409)
            if existing.get("governance_delivery_status") != "submitted":
                updated = self._deliver_to_governance(dict(existing), actor_id)
                return {**updated, "idempotent_replay": True}, False
            return {**copy.deepcopy(existing), "idempotent_replay": True}, False

        if not intake_enabled():
            raise ToolCapabilityRequestError("capability_request_intake_disabled", 503)

        dedup_key = capability_request_dedup_key(tenant_id, persona_id, req_dict)
        self.expire_overdue_requests(persona_id=persona_id, tenant_id=tenant_id)
        # Cross-cycle deduplication: if a prior cycle already opened the same unresolved capability gap
        # for this (tenant, persona), return the existing open record without creating duplicate rows or
        # duplicate Governance proposals.
        for row in self.records.list_all():
            if not isinstance(row, Mapping):
                continue
            if (
                row.get("tenant_id") != tenant_id
                or row.get("persona_id") != persona_id
                or row.get("status") not in OPEN_DEDUP_REQUEST_STATES
            ):
                continue
            if str(row.get("packet_id") or "") == body.packet_id and str(row.get("run_ref") or "") == body.run_ref:
                continue
            row_key = str(row.get("capability_dedup_key") or "").strip()
            if not row_key and isinstance(row.get("request"), Mapping):
                row_key = capability_request_dedup_key(tenant_id, persona_id, row["request"])
            if row_key == dedup_key:
                if row.get("governance_delivery_status") != "submitted":
                    updated = self._deliver_to_governance(dict(row), actor_id)
                    return {**updated, "idempotent_replay": True, "deduplicated_existing": True}, False
                return {**copy.deepcopy(dict(row)), "idempotent_replay": True, "deduplicated_existing": True}, False

        self._enforce_cap(persona_id, tenant_id=tenant_id, run_ref=body.run_ref)

        version = 1
        decision_id = self._decision_id(tenant_id, persona_id, request_id, version, content_digest)
        now_iso = _utc_now(self.now)
        initial_record: dict[str, Any] = {
            "schema_version": "persona_tool_capability_request.v1",
            "request_id": request_id,
            "version": version,
            "tenant_id": tenant_id,
            "persona_id": persona_id,
            "idempotency_key": clean_key,
            "content_digest": content_digest,
            "capability_dedup_key": dedup_key,
            "status": "submitted",
            "run_purpose": body.run_purpose,
            "session_ref": body.session_ref,
            "run_ref": body.run_ref,
            "packet_id": body.packet_id,
            "case_file_id": body.case_file_id,
            "proposal_index": body.proposal_index,
            "snapshot_id": effective_snapshot_id,
            "profile_revision_at_submit": profile_rev,
            "profile_changed": False,
            "evidence_refs": list(body.evidence_refs),
            "cited_case_file_item_ids": list(body.cited_case_file_item_ids),
            "reason": body.reason,
            "request": req_dict,
            "governance_decision_id": decision_id,
            "governance_decision_state": None,
            "governance_delivery_status": "pending",
            "governance_last_error": None,
            # Separate governance rationale vs. safe persona-facing summary (no procurement/secret leakage).
            "governance_rationale": None,
            "persona_summary": "Capability gap request recorded for Governance review; effective tools unchanged.",
            "created_by": actor_id,
            "created_at": now_iso,
            "updated_at": now_iso,
            "audit": [
                {
                    "action": "submitted",
                    "actor_id": actor_id,
                    "at": now_iso,
                    "content_digest": content_digest,
                    "capability_gap_type": req_dict["capability_gap_type"],
                }
            ],
        }
        committed, race_winner = self.records.compare_and_set(request_id, None, initial_record)
        if not committed:
            current = race_winner or self.records.get(request_id)
            if current is None:
                raise ToolCapabilityRequestError("concurrent_request_write", 409)
            if current.get("tenant_id") != tenant_id or current.get("persona_id") != persona_id:
                raise ToolCapabilityRequestError("request_not_found", 404)
            if current.get("content_digest") != content_digest:
                raise ToolCapabilityRequestError("idempotency_key_conflict", 409)
            if current.get("governance_delivery_status") != "submitted":
                updated = self._deliver_to_governance(dict(current), actor_id)
                return {**updated, "idempotent_replay": True}, False
            return {**copy.deepcopy(current), "idempotent_replay": True}, False

        delivered = self._deliver_to_governance(initial_record, actor_id)
        return {**delivered, "idempotent_replay": False}, True

    def get(self, *, persona_id: str, tenant_id: str, request_id: str) -> dict[str, Any]:
        from services.persona.write_owner import PersonaNotFound

        try:
            persona = self.personas.get(persona_id)
        except PersonaNotFound as exc:
            raise ToolCapabilityRequestError("request_not_found", 404) from exc
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            raise ToolCapabilityRequestError("request_not_found", 404)
        record = self.records.get(request_id)
        if (
            not isinstance(record, Mapping)
            or record.get("tenant_id") != tenant_id
            or record.get("persona_id") != persona_id
        ):
            raise ToolCapabilityRequestError("request_not_found", 404)
        return copy.deepcopy(dict(record))

    def list_for_persona(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[dict[str, Any]]:
        from services.persona.write_owner import PersonaNotFound

        try:
            persona = self.personas.get(persona_id)
        except PersonaNotFound as exc:
            raise ToolCapabilityRequestError("persona_not_found", 404) from exc
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            raise ToolCapabilityRequestError("persona_not_found", 404)
        bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
        matches = [
            copy.deepcopy(dict(row))
            for row in self.records.list_all()
            if isinstance(row, Mapping)
            and row.get("tenant_id") == tenant_id
            and row.get("persona_id") == persona_id
        ]
        matches.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return matches[:bounded]

    def retry_pending_governance_deliveries(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Bounded idempotent retry for stranded pending Governance deliveries (0 new tables or jobs)."""
        from services.persona.write_owner import PersonaNotFound

        try:
            persona = self.personas.get(persona_id)
        except PersonaNotFound as exc:
            raise ToolCapabilityRequestError("persona_not_found", 404) from exc
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            raise ToolCapabilityRequestError("persona_not_found", 404)
        bounded = max(1, min(int(limit), 50))
        pending = [
            copy.deepcopy(dict(row))
            for row in self.records.list_all()
            if isinstance(row, Mapping)
            and row.get("tenant_id") == tenant_id
            and row.get("persona_id") == persona_id
            and row.get("governance_delivery_status") != "submitted"
            and row.get("status") not in TERMINAL_REQUEST_STATES
        ]
        pending.sort(key=lambda r: str(r.get("created_at") or ""))
        attempted = 0
        delivered_ids: list[str] = []
        still_pending_ids: list[str] = []
        errors: list[dict[str, str]] = []
        for row in pending[:bounded]:
            attempted += 1
            rid = str(row.get("request_id") or "")
            try:
                updated = self._deliver_to_governance(row, actor_id)
                if updated.get("governance_delivery_status") == "submitted":
                    delivered_ids.append(rid)
                else:
                    still_pending_ids.append(rid)
            except ToolCapabilityRequestError as exc:
                still_pending_ids.append(rid)
                errors.append({"request_id": rid, "reason": exc.reason})
            except Exception as exc:
                still_pending_ids.append(rid)
                errors.append({"request_id": rid, "reason": type(exc).__name__})
        return {
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "attempted": attempted,
            "delivered": len(delivered_ids),
            "still_pending": len(still_pending_ids),
            "delivered_request_ids": delivered_ids,
            "pending_request_ids": still_pending_ids,
            "errors": errors,
        }


def build_tool_capability_request_owner(
    persona_owner: Any,
    *,
    capability_owner: Any | None = None,
    governance_sender: GovernanceProposalSender | None = None,
) -> PersistentToolCapabilityRequestOwner:
    """Production wiring beside the Persona registry store."""
    from services.foundation.reliable_delivery import build_record_store

    backend = os.getenv(
        "PERSONA_TOOL_CAPABILITY_REQUEST_STORE_BACKEND",
        os.getenv("PERSONA_STORE_BACKEND", "json"),
    )
    dsn = (
        os.getenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_DSN")
        or os.getenv("PERSONA_STORE_DSN")
        or os.getenv("DATABASE_URL")
    )
    path = os.getenv(
        "PERSONA_TOOL_CAPABILITY_REQUEST_STORE_PATH",
        "/tmp/pantheon/persona/tool_capability_requests.json",
    )
    records = build_record_store(
        backend=backend,
        dsn=dsn,
        table_name=os.getenv("PERSONA_TOOL_CAPABILITY_REQUEST_STORE_TABLE", "persona.tool_capability_requests"),
        json_path=path,
        owner_service="persona-svc",
    )
    return PersistentToolCapabilityRequestOwner(
        records,
        persona_owner,
        capability_owner=capability_owner,
        governance_sender=governance_sender,
    )


class TransitionTerminalStatusBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["declined", "rejected", "expired", "revoked"]
    reason: str | None = Field(default=None, max_length=400)
    governance_decision_state: str | None = Field(default=None, max_length=80)
    governance_rationale: str | None = Field(default=None, max_length=1000)


class EngineeringReceiptSyncBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["approved", "expired", "revoked"]
    content_digest: str = Field(min_length=64, max_length=64)
    persona_summary: str | None = Field(default=None, max_length=400)


def register_tool_capability_request_routes(
    app: Any,
    request_owner: PersistentToolCapabilityRequestOwner,
) -> None:
    """Mount POST/GET ToolCapabilityRequest routes on the existing Persona owner FastAPI app."""
    from fastapi import Header, HTTPException, Query
    from fastapi.responses import JSONResponse
    from services.persona.write_owner import (
        PersonaAuthorityError,
        _AUTHENTICATED_MUTATION_ROLES,
        _AUTHENTICATED_READ_ROLES,
        _require_persona_plane_owner,
        resolve_persona_tenant_scope,
    )

    @app.post("/api/personas/{persona_id}/tool-capability-requests", status_code=201)
    def create_tool_capability_request(
        persona_id: str,
        body: CreateToolCapabilityRequestBody,
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> JSONResponse:
        try:
            authority, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_MUTATION_ROLES
            )
            _require_persona_plane_owner(authority)
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        if not idempotency_key or not idempotency_key.strip():
            raise HTTPException(422, detail={"reason": "idempotency_key_required"})
        try:
            record, created = request_owner.submit(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                body=body,
                idempotency_key=idempotency_key,
                actor_id=authority.actor_id,
            )
        except ToolCapabilityRequestError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.reason, "message": exc.detail}) from exc
        return JSONResponse(status_code=201 if created else 200, content=record)

    @app.get("/api/personas/{persona_id}/tool-capability-requests/{request_id}")
    def get_tool_capability_request(
        persona_id: str,
        request_id: str,
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            _, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_READ_ROLES
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        try:
            return request_owner.get(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                request_id=request_id,
            )
        except ToolCapabilityRequestError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.reason, "message": exc.detail}) from exc

    @app.get("/api/personas/{persona_id}/tool-capability-requests")
    def list_tool_capability_requests(
        persona_id: str,
        limit: int = Query(default=DEFAULT_LIST_LIMIT, ge=1, le=MAX_LIST_LIMIT),
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            _, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_READ_ROLES
            )
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        try:
            items = request_owner.list_for_persona(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                limit=limit,
            )
        except ToolCapabilityRequestError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.reason, "message": exc.detail}) from exc
        return {"requests": items, "count": len(items)}

    @app.post("/api/personas/{persona_id}/tool-capability-requests/retry-pending")
    def retry_pending_tool_capability_requests(
        persona_id: str,
        limit: int = Query(default=10, ge=1, le=50),
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            authority, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_MUTATION_ROLES
            )
            _require_persona_plane_owner(authority)
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        try:
            return request_owner.retry_pending_governance_deliveries(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                actor_id=authority.actor_id,
                limit=limit,
            )
        except ToolCapabilityRequestError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.reason, "message": exc.detail}) from exc

    @app.post("/api/personas/{persona_id}/tool-capability-requests/{request_id}/engineering-sync")
    def sync_engineering_receipt(
        persona_id: str,
        request_id: str,
        body: EngineeringReceiptSyncBody,
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            authority, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_MUTATION_ROLES
            )
            _require_persona_plane_owner(authority)
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        try:
            return request_owner.record_engineering_sync(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                request_id=request_id,
                status=body.status,
                content_digest=body.content_digest,
                actor_id=authority.actor_id,
                persona_summary=body.persona_summary,
            )
        except ToolCapabilityRequestError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.reason, "message": exc.detail}) from exc

    @app.post("/api/personas/{persona_id}/tool-capability-requests/{request_id}/status")
    def transition_tool_capability_request_status(
        persona_id: str,
        request_id: str,
        body: TransitionTerminalStatusBody,
        authorization: str | None = Header(default=None),
        tenant_id: str = Header(alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        try:
            authority, admitted_tenant = resolve_persona_tenant_scope(
                authorization, tenant_id, _AUTHENTICATED_MUTATION_ROLES
            )
            _require_persona_plane_owner(authority)
        except PersonaAuthorityError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.code, "message": exc.message}) from exc
        try:
            return request_owner.transition_terminal_status(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                request_id=request_id,
                status=body.status,
                actor_id=authority.actor_id,
                reason=body.reason,
                governance_decision_state=body.governance_decision_state,
                governance_rationale=body.governance_rationale,
            )
        except ToolCapabilityRequestError as exc:
            raise HTTPException(exc.status_code, detail={"reason": exc.reason, "message": exc.detail}) from exc
