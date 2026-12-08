"""Persona Tool-Gap Classification, Authorized Local Engineering Intake, and Scoped Receipt Readback.

TOOL-DEV-A (PERSONA-TOOL-DEV-A-20261202) — local development tooling only.

Architecture & authority invariants:
- Never imported by the product BFF, OpenClaw runner, or Persona runtime.
- Product persists ToolCapabilityRequest records and Governance approval decisions;
  only this authorized local Development Bridge verifies approved engineering gaps,
  signs Ed25519 DevTaskPackets, queues into the existing `.orchestrator/assistant-dev-packets/`
  inbox, and projects sanitized readback receipts for the original Persona.
- Reuses the existing Development Bridge inbox, dispatcher, replay ledger, TaskStore,
  and supervisor drain cycle — zero second queue, zero second job store, zero second
  scheduler, zero parallel capability catalog.
- Classifies all seven documented capability gap types:
    * Non-engineering (stay with existing owners; never create engineering tasks):
      - existing_tool_permission -> Governance / Persona profile owner (P1)
      - worker_activation        -> OSS worker activation owner / gate
      - source_or_entitlement_gap -> Source / Data owner
      - one_off_research_compute -> existing sandbox / OSS adapter
    * Engineering-eligible (only after valid Governance engineering_approval):
      - missing_mcp_facade       -> thin MCP wrapper mapping existing owner API/adapter
      - adapter_gap              -> in-place extension of existing adapter/worker owner
      - underlying_oss_gap       -> approved underlying OSS extension/adoption
- Retries for an identical (request_id, version, content_digest) replay the exact
  first-signed bytes from the existing inbox without regenerating timestamps or signatures.
- Conflicting digests for the same (request_id, version) fail closed without overwriting.
- Pre-admission revocations/expiries stop unadmitted work; post-admission revocations
  preserve shared engineering artifacts and emit an owner stop-procedure receipt.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from .dev_bridge_inbox import (
    _claim_path,
    _ensure_directory,
    _file_lock,
    _fsync_directory,
    _inbox_root,
    _read_json,
    _release_processing_fence,
    _repo_root,
    _retry_path,
    _safe_packet_id,
    _try_acquire_processing_fence,
    _write_json_atomic,
    packet_from_payload,
    queue_task_packet,
)
from .dev_bridge_models import (
    BridgeActor,
    BridgeConstraints,
    BridgeDocument,
    BridgeTask,
    DevTaskPacket,
)
from .dev_bridge_signer import (
    packet_digest,
    sign_packet,
    verify_packet,
)

# ---------------------------------------------------------------------------
# Self-contained Governance / Persona contract constants & validators.
# Local development tooling MUST NOT import `services.*` so the live supervisor
# venv (whose sys.path contains only `.orchestrator`) imports and drains cleanly
# and respects the development-tooling / product-runtime boundary.
# ---------------------------------------------------------------------------

TOOL_CAPABILITY_GAP_TYPES = frozenset({
    "existing_tool_permission",
    "worker_activation",
    "missing_mcp_facade",
    "adapter_gap",
    "source_or_entitlement_gap",
    "underlying_oss_gap",
    "one_off_research_compute",
})
ENGINEERING_CAPABILITY_GAP_TYPES = frozenset({
    "missing_mcp_facade",
    "adapter_gap",
    "underlying_oss_gap",
})
NON_ENGINEERING_CAPABILITY_GAP_TYPES = frozenset({
    "existing_tool_permission",
    "worker_activation",
    "source_or_entitlement_gap",
    "one_off_research_compute",
})

# Enforced DEV-A inbox runtime-budget caps & cleanup (registered in docs/operations/storage-manifest.json).
DEV_BRIDGE_TOOL_GAP_PACKET_PREFIX = "persona-tool-gap-"
DEV_BRIDGE_MAX_PENDING_TOOL_GAP_PACKETS = 50
DEV_BRIDGE_MAX_RETAINED_TERMINAL_PACKETS = 200
DEV_BRIDGE_MAX_RETAINED_RECEIPTS = 200
DEV_BRIDGE_TERMINAL_RETENTION_DAYS = 90
TOOL_CAPABILITY_GAP_ROUTING: dict[str, dict[str, Any]] = {
    "existing_tool_permission": {
        "gap_type": "existing_tool_permission",
        "engineering_eligible": False,
        "target_owner": "governance_persona_profile_owner",
        "route_action": "route_to_p1_tool_use_grant",
        "expected_decision_kind": "tool_use_grant",
        "engineering_mode": None,
    },
    "worker_activation": {
        "gap_type": "worker_activation",
        "engineering_eligible": False,
        "target_owner": "oss_worker_activation_owner",
        "route_action": "route_to_worker_activation_gate",
        "expected_decision_kind": "worker_activation",
        "engineering_mode": None,
    },
    "source_or_entitlement_gap": {
        "gap_type": "source_or_entitlement_gap",
        "engineering_eligible": False,
        "target_owner": "source_data_owner",
        "route_action": "route_to_source_entitlement_owner",
        "expected_decision_kind": "data_entitlement",
        "engineering_mode": None,
    },
    "one_off_research_compute": {
        "gap_type": "one_off_research_compute",
        "engineering_eligible": False,
        "target_owner": "existing_sandbox_oss_adapter",
        "route_action": "route_to_one_off_research_compute",
        "expected_decision_kind": None,
        "engineering_mode": None,
    },
    "missing_mcp_facade": {
        "gap_type": "missing_mcp_facade",
        "engineering_eligible": True,
        "target_owner": "research_worker_gateway_owner",
        "route_action": "admit_thin_mcp_wrapper_engineering_task",
        "expected_decision_kind": "engineering_approval",
        "engineering_mode": "thin_mcp_wrapper",
    },
    "adapter_gap": {
        "gap_type": "adapter_gap",
        "engineering_eligible": True,
        "target_owner": "existing_adapter_owner",
        "route_action": "admit_adapter_extension_engineering_task",
        "expected_decision_kind": "engineering_approval",
        "engineering_mode": "extend_existing_adapter",
    },
    "underlying_oss_gap": {
        "gap_type": "underlying_oss_gap",
        "engineering_eligible": True,
        "target_owner": "research_oss_owner",
        "route_action": "admit_underlying_oss_gap_engineering_task",
        "expected_decision_kind": "engineering_approval",
        "engineering_mode": "underlying_oss_extension_or_adoption",
    },
}
TOOL_CAPABILITY_DECISION_KINDS = frozenset({
    "tool_use_grant",
    "tool_replace",
    "tool_revoke",
    "engineering_approval",
    "worker_activation",
    "data_entitlement",
})
TERMINAL_REQUEST_STATES = frozenset({"declined", "expired", "revoked", "rejected"})
_WRITE_AUTHORITY_MATRIX: dict[str, frozenset[str]] = {
    "low": frozenset({"governance_reviewer", "automated_gate"}),
    "medium": frozenset({"governance_reviewer", "risk_owner"}),
    "high": frozenset({"risk_owner", "governance_committee"}),
    "critical": frozenset({"governance_committee"}),
}
_GRANT_SCOPE_ALLOWED_KEYS = frozenset({
    "decision_kind",
    "tenant_id",
    "persona_id",
    "request_id",
    "request_version",
    "content_digest",
    "run_purpose",
    "granted_tools",
    "tool_version",
    "schema_digest",
    "server_id",
    "data_classes",
    "read_write_behavior",
    "connector_review_ref",
    "tool_pins",
    "target_repo",
    "allowed_scope",
    "prototype_ref",
    "existing_capability_ref",
    "replaces_tool",
    "replaces_version",
    "replaces_decision_id",
    "canary_comparison_ref",
    "revoked_tools",
    "target_decision_id",
    "revocation_scope",
    "revocation_reason",
    "lifecycle_action",
})
_TOOL_CAPABILITY_SUBJECT_FIELDS = (
    "request_id",
    "persona_id",
    "capability_gap_type",
    "requested_operation",
    "content_digest",
    "run_purpose",
)

# Strict explicit allowlist of engineering scope prefixes permitted for DEV-A tasks
# (mirrors services/governance/approval_targets.py::ALLOWED_ENGINEERING_SCOPE_PREFIXES).
# Explicitly blocks scripts/ai_status.py, scripts/human-ops-status.sh, deploy scripts,
# ai-task-archive/, services/persona/, persona_tool_broker.py, docker-compose.yml,
# governance/execution/capital/auth/BFF/.orchestrator, and all other paths.
ALLOWED_ENGINEERING_SCOPE_PREFIXES = (
    "services/research-worker-gateway/",
    "services/research/adapters/",
    "services/research/mcp/",
    "services/source_ingestion/",
    "integrations/openclaw/plugins/pantheon-persona-tools/",
)

_FORBIDDEN_NESTED_KEYS = frozenset({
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
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ALWAYS_FORBIDDEN_OP_TOKENS = frozenset({
    "shell", "exec", "bash", "sh", "powershell", "subprocess",
    "secret", "secrets", "token", "credential", "credentials",
    "admin", "administrator", "sudo", "chmod",
    "gateway", "nodes", "canvas",
    "deploy", "runtimebinding",
})
_ALWAYS_FORBIDDEN_OP_COMPOUNDS = frozenset({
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
_EXEC_ACTION_VERBS = frozenset({
    "submit", "place", "execute", "exec", "send", "cancel", "modify", "amend",
    "route", "fill", "liquidate", "rebalance", "allocate", "transfer", "withdraw",
    "deposit", "mutate", "write", "update", "override", "bypass", "promote",
    "activate", "bind", "unbind", "dispatch",
})
_EXEC_TARGET_NOUNS = frozenset({
    "order", "orders", "trade", "trades", "trading", "execution",
    "broker", "capital", "position", "positions", "portfolio", "pool",
    "binding", "bindings", "account", "margin", "leverage", "fill", "fills",
})
_LIVE_MODIFIERS = frozenset({"live", "real", "production", "prod", "direct", "auto", "autonomous"})
_SAFE_ORDER_COMPOUNDS = frozenset({
    "order_book", "order_books", "order_flow", "order_flows",
    "order_imbalance", "order_depth", "limit_order",
})
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def parse_expiry(value: Any) -> datetime:
    try:
        instant = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if instant.tzinfo is not None:
            return instant
    except (AttributeError, ValueError):
        pass
    raise ValueError("vote expires_at must be a valid timezone-aware timestamp")


def classify_tool_capability_gap(gap_type: Any) -> dict[str, Any]:
    clean = str(gap_type or "").strip()
    if clean not in TOOL_CAPABILITY_GAP_ROUTING:
        raise ValueError("capability_gap_type must be one of the seven governed capability gap categories")
    return dict(TOOL_CAPABILITY_GAP_ROUTING[clean])


def normalize_engineering_scope_path(path: str) -> str | None:
    clean = str(path or "").strip()
    if not clean or clean.startswith("/") or clean.startswith("\\") or "\\" in clean:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        return None
    if any(ch in clean for ch in ("*", "?", "[", "]")):
        return None
    is_dir = clean.endswith("/")
    parts = [part for part in clean.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    return "/".join(parts) + ("/" if is_dir else "")


_ALLOWED_TOOL_GAP_EVIDENCE_RE = re.compile(
    r"^docs/deployment/evidence/persona-tool-gap-[a-z0-9._-]+/evidence\.json$"
)


def is_allowed_engineering_scope_path(path: str) -> bool:
    normalized = normalize_engineering_scope_path(path)
    if normalized is None:
        return False
    lowered = normalized.lower()
    if _ALLOWED_TOOL_GAP_EVIDENCE_RE.fullmatch(lowered):
        return True
    stripped = lowered.rstrip("/")
    for prefix in ALLOWED_ENGINEERING_SCOPE_PREFIXES:
        norm_prefix = prefix.rstrip("/")
        if stripped == norm_prefix or lowered.startswith(norm_prefix + "/"):
            return True
    return False


def is_forbidden_engineering_scope_path(path: str) -> bool:
    return not is_allowed_engineering_scope_path(path)


def is_scope_path_within(candidate: str, allowed_parent: str) -> bool:
    """Return True iff candidate path is equal to or strictly inside allowed_parent."""
    norm_cand = normalize_engineering_scope_path(candidate)
    norm_parent = normalize_engineering_scope_path(allowed_parent)
    if norm_cand is None or norm_parent is None:
        return False
    cand_lower = norm_cand.lower()
    parent_lower = norm_parent.lower()
    if parent_lower.endswith("/"):
        parent_strip = parent_lower.rstrip("/")
        return cand_lower.rstrip("/") == parent_strip or cand_lower.startswith(parent_strip + "/")
    return cand_lower == parent_lower


def scan_forbidden_capability_payload(
    value: Any,
    *,
    reject_identity_keys: bool = False,
    path: str = "",
) -> list[str]:
    del reject_identity_keys
    errors: list[str] = []
    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key).strip()
            lowered = key.lower()
            loc = f"{path}.{key}" if path else key
            if lowered in _FORBIDDEN_NESTED_KEYS:
                errors.append(f"forbidden_field:{loc}")
            errors.extend(scan_forbidden_capability_payload(nested, path=loc))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            errors.extend(scan_forbidden_capability_payload(item, path=f"{path}[{idx}]"))
    elif isinstance(value, str):
        if _CONTROL_CHARS_RE.search(value):
            errors.append(f"control_characters_forbidden:{path or 'value'}")
        for label, pattern in _FORBIDDEN_VALUE_PATTERNS:
            if pattern.search(value):
                errors.append(f"{label}:{path or 'value'}")
    return errors


def is_forbidden_requested_operation(text: str) -> bool:
    """Structured action filter for requested engineering operations."""
    raw = str(text or "").strip()
    if not raw:
        return True
    lowered = raw.lower()
    if "group:" in lowered or lowered == "message":
        return True
    decamel = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", raw)
    tokens = [tok for tok in _TOKEN_SPLIT_RE.split(decamel.lower()) if tok]
    if not tokens:
        return True
    token_set = set(tokens)
    if token_set & _ALWAYS_FORBIDDEN_OP_TOKENS:
        return True
    bigrams = {f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1)}
    if bigrams & _ALWAYS_FORBIDDEN_OP_COMPOUNDS:
        return True
    if (token_set & _EXEC_ACTION_VERBS) and (token_set & _EXEC_TARGET_NOUNS):
        return True
    if token_set & {"trade", "trades", "trading"}:
        if len(tokens) == 1 or (token_set & (_EXEC_ACTION_VERBS | _LIVE_MODIFIERS | {"execution", "broker"})):
            return True
    if token_set & {"order", "orders"}:
        has_safe_order_compound = bool(bigrams & _SAFE_ORDER_COMPOUNDS)
        if not has_safe_order_compound and (
            len(tokens) == 1
            or bool(token_set & (_EXEC_ACTION_VERBS | _LIVE_MODIFIERS | {"broker", "execution", "routing", "entry", "placement", "submission", "cancellation"}))
        ):
            return True
    return False


def _validate_engineering_grant_scope(
    grant_scope: Any,
    *,
    subject: Optional[Mapping[str, Any]] = None,
    tenant_id: Optional[str] = None,
    persona_id: Optional[str] = None,
    target_id: Optional[str] = None,
    target_version: Optional[str] = None,
    content_digest: Optional[str] = None,
) -> list[str]:
    if not isinstance(grant_scope, Mapping):
        return ["grant_scope must be an object"]
    errors: list[str] = []
    extra = sorted(str(k) for k in grant_scope.keys() if str(k) not in _GRANT_SCOPE_ALLOWED_KEYS)
    if extra:
        errors.append("grant_scope contains unsupported keys: " + ",".join(extra))
    decision_kind = str(grant_scope.get("decision_kind") or "").strip()
    if decision_kind not in TOOL_CAPABILITY_DECISION_KINDS:
        errors.append(
            "grant_scope.decision_kind must be one of " + ",".join(sorted(TOOL_CAPABILITY_DECISION_KINDS))
        )
    subj = subject if isinstance(subject, Mapping) else {}
    if tenant_id and str(grant_scope.get("tenant_id") or "").strip() != tenant_id:
        errors.append("grant_scope.tenant_id must match decision tenant_id")
    if persona_id and str(grant_scope.get("persona_id") or "").strip() != persona_id:
        errors.append("grant_scope.persona_id must match decision persona_id")
    if target_id and str(grant_scope.get("request_id") or "").strip() != target_id:
        errors.append("grant_scope.request_id must match target_id")
    if target_version and str(grant_scope.get("request_version") or "").strip() != str(target_version):
        errors.append("grant_scope.request_version must match target_version")
    if content_digest and str(grant_scope.get("content_digest") or "").strip() != content_digest:
        errors.append("grant_scope.content_digest must match proposal_content_digest")
    if subj.get("persona_id") and str(grant_scope.get("persona_id") or "").strip() != str(subj.get("persona_id")):
        errors.append("grant_scope.persona_id must match subject.persona_id")
    if subj.get("request_id") and str(grant_scope.get("request_id") or "").strip() != str(subj.get("request_id")):
        errors.append("grant_scope.request_id must match subject.request_id")
    if subj.get("content_digest") and str(grant_scope.get("content_digest") or "").strip() != str(subj.get("content_digest")):
        errors.append("grant_scope.content_digest must match subject.content_digest")
    if str(grant_scope.get("run_purpose") or "").strip() != "daily_cycle":
        errors.append("grant_scope.run_purpose must be daily_cycle")

    raw_tools = grant_scope.get("granted_tools")
    if decision_kind == "engineering_approval":
        if raw_tools not in (None, []):
            errors.append("grant_scope.granted_tools must be empty for decision_kind=engineering_approval")
        gap_type = str(subj.get("capability_gap_type") or "").strip()
        if gap_type and gap_type not in ENGINEERING_CAPABILITY_GAP_TYPES:
            errors.append(
                "grant_scope.decision_kind=engineering_approval requires subject.capability_gap_type in "
                + ",".join(sorted(ENGINEERING_CAPABILITY_GAP_TYPES))
            )
        if "target_repo" in grant_scope and grant_scope.get("target_repo") is not None:
            repo = str(grant_scope.get("target_repo") or "").strip()
            if not repo or not re.fullmatch(r"[A-Za-z0-9._-]+", repo):
                errors.append("grant_scope.target_repo must be a valid repository name")
        if "allowed_scope" in grant_scope and grant_scope.get("allowed_scope") is not None:
            scope = grant_scope.get("allowed_scope")
            if not isinstance(scope, list) or not scope or len(scope) > 32:
                errors.append("grant_scope.allowed_scope must be a non-empty bounded list of paths")
            else:
                for item in scope:
                    if not isinstance(item, str) or is_forbidden_engineering_scope_path(item):
                        errors.append(f"grant_scope.allowed_scope contains forbidden or invalid path: {item!r}")
        for opt_ref in ("prototype_ref", "existing_capability_ref"):
            if opt_ref in grant_scope and grant_scope.get(opt_ref) is not None:
                val = str(grant_scope.get(opt_ref) or "").strip()
                if not val or len(val) > 300:
                    errors.append(f"grant_scope.{opt_ref} must be a non-blank string <= 300 chars")
    return errors


def _validate_governance_approval_evidence(
    target_type: Any,
    metadata: Optional[Mapping[str, Any]],
    proposer: Any,
    risk_level: Any,
    expires_at: Any,
    now: datetime,
) -> list[str]:
    errors: list[str] = []
    meta = metadata if isinstance(metadata, Mapping) else {}
    subj = meta.get("subject") if isinstance(meta.get("subject"), Mapping) else {}
    target_str = str(getattr(target_type, "value", target_type) or "").strip()
    if target_str == "tool_capability_request":
        for name in _TOOL_CAPABILITY_SUBJECT_FIELDS:
            if not isinstance(subj.get(name), str) or not str(subj.get(name)).strip():
                errors.append(f"subject.{name} is required")
        if subj.get("capability_gap_type") not in TOOL_CAPABILITY_GAP_TYPES:
            errors.append("subject.capability_gap_type must be one of the seven governed capability gap categories")
        if subj.get("run_purpose") != "daily_cycle":
            errors.append("subject.run_purpose must be daily_cycle")
        if not re.fullmatch(r"[0-9a-f]{64}", str(subj.get("content_digest") or "")):
            errors.append("subject.content_digest must be SHA256")
        if "grant_scope" in meta:
            errors.extend(_validate_engineering_grant_scope(meta.get("grant_scope"), subject=subj))
    risk = str(getattr(risk_level, "value", risk_level) or "").strip()
    allowed_roles = _WRITE_AUTHORITY_MATRIX.get(risk, frozenset())
    raw_votes = meta.get("approvals")
    votes = raw_votes if isinstance(raw_votes, list) else []
    bad = [
        v for v in votes
        if not (
            isinstance(v, Mapping)
            and isinstance(v.get("actor_id"), str)
            and v["actor_id"].strip()
            and str(v.get("actor_role") or "").strip() in allowed_roles
        )
    ]
    if bad or not isinstance(meta.get("approvals", []), list):
        errors.append("approvals must be distinct identified deciders with authorized roles")
    ids = [v["actor_id"] for v in votes if v not in bad]
    named = [a.get("actor_id") for a in votes if isinstance(a, Mapping)]
    try:
        conditions = [c for v in votes if isinstance(v, Mapping) for c in (v.get("conditions") or [])]
        expiries = [v["expires_at"] for v in votes if isinstance(v, Mapping) and v.get("expires_at") is not None]
        earliest = min(expiries, key=parse_expiry) if expiries else None
        if conditions or (earliest is not None and not now < parse_expiry(earliest) == parse_expiry(expires_at)):
            errors.append("vote conditions or expiry are inconsistent with the decision or expired")
    except ValueError as exc:
        errors.append(str(exc))
    if not isinstance(proposer, str) or not proposer.strip():
        errors.append("proposer identity is required")
    elif proposer in named:
        errors.append("decider must not be the proposer")
    if len(set(ids)) < 1:
        errors.append("insufficient distinct deciders")
    return errors


PERSONA_TOOL_GAP_INTENT = "persona_tool_gap_intake"
PERSONA_TOOL_GAP_RECEIPT_SCHEMA = "persona_tool_gap_engineering_receipt.v1"

_MODEL_FAMILY_MAP: dict[str, str] = {
    "claude": "claude",
    "claude2": "claude",
    "codex": "codex",
    "codex2": "codex",
    "antigravity": "antigravity",
    "antigravity2": "antigravity",
    "gemini": "gemini",
    "gemini2": "gemini",
    "copilot": "copilot",
}

_TERMINAL_TASK_STATUSES = frozenset({"done", "superseded"})
_LIFECYCLE_PRECEDENCE: dict[str, int] = {
    "pending_engineering_pickup": 10,
    "routed_to_existing_owner": 20,
    "reused_existing_task": 30,
    "admitted_engineering_task": 40,
    "conflict": 50,
    "rejected": 60,
    "stale": 70,
    "expired": 80,
    "revoked": 90,
}

_DEFAULT_SCOPE_BY_GAP: dict[str, list[str]] = {
    "missing_mcp_facade": [
        "services/research-worker-gateway/",
        "services/research/adapters/",
    ],
    "adapter_gap": [
        "services/research/adapters/",
        "services/research-worker-gateway/",
    ],
    "underlying_oss_gap": [
        "services/research/adapters/",
        "services/research-worker-gateway/",
    ],
}


def _utc_now(now_fn: Callable[[], datetime] | None = None) -> str:
    dt = (now_fn or (lambda: datetime.now(timezone.utc)))()
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _now_dt(now_fn: Callable[[], datetime] | None = None) -> datetime:
    dt = (now_fn or (lambda: datetime.now(timezone.utc)))()
    return dt.astimezone(timezone.utc)


def _normalize_token(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).lower()


def model_family_of(agent_name: str) -> str:
    clean = str(agent_name or "").strip().lower()
    return _MODEL_FAMILY_MAP.get(clean, clean)


def validate_independent_owner_reviewer(
    owner: str,
    reviewer: str,
    *,
    capacity_exception_reason: str | None = None,
) -> list[str]:
    errors: list[str] = []
    clean_owner = str(owner or "").strip()
    clean_reviewer = str(reviewer or "").strip()
    if not clean_owner:
        errors.append("engineering_owner_required")
    if not clean_reviewer:
        errors.append("engineering_reviewer_required")
    if clean_owner and clean_reviewer:
        if clean_owner.lower() == clean_reviewer.lower():
            errors.append("owner_and_reviewer_must_be_distinct")
        elif model_family_of(clean_owner) == model_family_of(clean_reviewer):
            if not str(capacity_exception_reason or "").strip():
                errors.append("reviewer_must_be_different_model_family")
    return errors


def classify_persona_tool_gap(gap_type: Any) -> dict[str, Any]:
    """Classify one of the seven documented Persona tool gap types."""
    info = classify_tool_capability_gap(gap_type)
    gap = info["gap_type"]
    summaries = {
        "existing_tool_permission": (
            "Existing tool permission gap stays with Governance and Persona profile owner (P1); "
            "no engineering task created."
        ),
        "worker_activation": (
            "Deferred OSS worker activation stays with the existing OSS activation owner/gate; "
            "no wrapper engineering task created."
        ),
        "source_or_entitlement_gap": (
            "Data source or entitlement gap stays with the Source/Data owner; "
            "no fake wrapper engineering task created."
        ),
        "one_off_research_compute": (
            "One-off research computation stays with the existing sandbox/OSS adapter; "
            "no reusable tool engineering task created."
        ),
        "missing_mcp_facade": (
            "Verified missing MCP facade is eligible for a bounded thin-wrapper engineering task "
            "mapping existing owner API/adapter contracts after Governance engineering approval."
        ),
        "adapter_gap": (
            "Verified adapter gap is eligible for an in-place extension of the existing adapter/worker "
            "owner after Governance engineering approval."
        ),
        "underlying_oss_gap": (
            "Approved underlying OSS gap is eligible for engineering evaluation (extend existing OSS "
            "before adopting new OSS) after Governance engineering approval."
        ),
    }
    return {
        **info,
        "persona_summary": summaries[gap],
    }


def recompute_tool_capability_content_digest(record: Mapping[str, Any]) -> str:
    """Recompute the immutable content_digest exactly as PersistentToolCapabilityRequestOwner does."""
    req = record.get("request")
    if not isinstance(req, Mapping):
        raise ValueError("request payload is missing or not an object")
    immutable_content = {
        "persona_id": record.get("persona_id"),
        "tenant_id": record.get("tenant_id"),
        "run_purpose": record.get("run_purpose"),
        "session_ref": record.get("session_ref"),
        "run_ref": record.get("run_ref"),
        "packet_id": record.get("packet_id"),
        "case_file_id": record.get("case_file_id"),
        "proposal_index": record.get("proposal_index"),
        "snapshot_id": record.get("snapshot_id"),
        "profile_revision": record.get("profile_revision_at_submit"),
        "evidence_refs": list(record.get("evidence_refs") or []),
        "cited_case_file_item_ids": list(record.get("cited_case_file_item_ids") or []),
        "reason": record.get("reason"),
        "request": dict(req),
    }
    return _canonical_digest(immutable_content)


def capability_contract_key(record: Mapping[str, Any]) -> str:
    """Stable contract key for matching overlapping requests/active tasks."""
    req = record.get("request") if isinstance(record.get("request"), Mapping) else {}
    payload = {
        "capability_gap_type": _normalize_token(req.get("capability_gap_type")),
        "requested_operation": _normalize_token(req.get("requested_operation")),
        "existing_adapter_ref": _normalize_token(req.get("existing_adapter_ref")),
        "underlying_oss_candidate": _normalize_token(req.get("underlying_oss_candidate")),
        "data_classes": sorted(
            _normalize_token(item)
            for item in (req.get("data_classes") or [])
            if str(item or "").strip()
        ),
        "read_write_behavior": _normalize_token(req.get("read_write_behavior") or "read_only"),
    }
    return _canonical_digest(payload)[:24]


def deterministic_tool_gap_packet_id(request_id: str, version: int) -> str:
    safe_req = re.sub(r"[^A-Za-z0-9._-]+", "-", str(request_id or "").strip()).strip("-")
    if not safe_req:
        raise ValueError("request_id is required")
    return f"persona-tool-gap-{safe_req}-v{int(version)}"


def deterministic_tool_gap_task_id(request_id: str, version: int) -> str:
    digest = hashlib.sha256(f"{request_id}:v{int(version)}".encode("utf-8")).hexdigest()[:10].upper()
    return f"PERSONA-TOOL-GAP-{digest}-V{int(version)}"


def _normalize_governance_decision(decision: Any) -> dict[str, Any]:
    if decision is None:
        return {}
    if hasattr(decision, "model_dump"):
        return dict(decision.model_dump(mode="json"))
    if hasattr(decision, "to_dict"):
        return dict(decision.to_dict())
    if isinstance(decision, Mapping):
        return dict(decision)
    return {}


def _extract_decision_metadata(gov: Mapping[str, Any]) -> dict[str, Any]:
    meta = gov.get("metadata")
    out = dict(meta) if isinstance(meta, Mapping) else {}
    if "subject" not in out and isinstance(gov.get("subject"), Mapping):
        out["subject"] = dict(gov["subject"])
    if "grant_scope" not in out and isinstance(gov.get("grant_scope"), Mapping):
        out["grant_scope"] = dict(gov["grant_scope"])
    if "approvals" not in out and isinstance(gov.get("approvals"), list):
        out["approvals"] = list(gov["approvals"])
    return out


def _task_store_state(repo_root: Path) -> dict[str, Any]:
    status_path = repo_root / "ai-status.json"
    if not status_path.is_file():
        return {"tasks": []}
    try:
        data = json.loads(status_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"tasks": []}
    except (OSError, json.JSONDecodeError):
        return {"tasks": []}


def _load_archived_tasks(repo_root: Path) -> list[dict[str, Any]]:
    archive_dir = repo_root / "ai-task-archive" / "tasks"
    if not archive_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(archive_dir.glob("*.json")):
        if not path.is_file():
            continue
        try:
            snap = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        task = snap.get("task") if isinstance(snap, Mapping) and isinstance(snap.get("task"), Mapping) else None
        if task is not None:
            items.append(dict(task))
    return items


def _find_inbox_packet_leaf(
    inbox: Path,
    packet_id: str,
) -> tuple[str, Path] | None:
    safe_name = f"{_safe_packet_id(packet_id)}.json"
    for state in ("processed", "processing", "pending", "failed"):
        candidate = inbox / state / safe_name
        if candidate.is_file():
            return state, candidate
    return None


def _intake_binding_from_packet(packet: DevTaskPacket) -> dict[str, Any] | None:
    raw = getattr(packet, "tool_capability_intake", None)
    if raw is None and isinstance(packet.model_extra, Mapping):
        raw = packet.model_extra.get("tool_capability_intake") or packet.model_extra.get("toolCapabilityIntake")
    return dict(raw) if isinstance(raw, Mapping) else None


def find_prior_matching_tasks(
    record: Mapping[str, Any],
    *,
    repo_root: str | Path,
    inbox_dir: str | None = None,
    existing_capability_inventory: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Search active/archived TaskStore, bridge admissions, inbox, and optional inventory before creating a task."""
    root = _repo_root(str(repo_root))
    inbox = _inbox_root(str(root), inbox_dir)
    request_id = str(record.get("request_id") or "").strip()
    version = int(record.get("version") or 1)
    content_digest = str(record.get("content_digest") or "").strip()
    tenant_id = str(record.get("tenant_id") or "").strip()
    req = record.get("request") if isinstance(record.get("request"), Mapping) else {}
    contract_key = capability_contract_key(record)
    req_op = _normalize_token(req.get("requested_operation"))
    req_adapter = _normalize_token(req.get("existing_adapter_ref"))
    req_oss = _normalize_token(req.get("underlying_oss_candidate"))
    req_gap = _normalize_token(req.get("capability_gap_type"))

    state = _task_store_state(root)
    active_tasks = [
        t for t in (state.get("tasks") or [])
        if isinstance(t, Mapping) and str(t.get("status") or "").strip().lower() not in _TERMINAL_TASK_STATUSES
    ]
    archived_tasks = _load_archived_tasks(root)

    # 1. Exact (request_id, version) check across active and archived tasks.
    for source_kind, task_list in (("active", active_tasks), ("archived", archived_tasks)):
        for task in task_list:
            bridge = task.get("dev_bridge") if isinstance(task.get("dev_bridge"), Mapping) else {}
            intake = bridge.get("tool_capability_intake") if isinstance(bridge.get("tool_capability_intake"), Mapping) else {}
            if not intake:
                continue
            if (
                str(intake.get("request_id") or "") == request_id
                and int(intake.get("version") or 0) == version
            ):
                bound_digest = str(intake.get("content_digest") or "")
                bound_tenant = str(intake.get("tenant_id") or "")
                if bound_tenant and bound_tenant != tenant_id:
                    return {
                        "match": "conflict",
                        "reason": "request_tenant_conflict_with_existing_task",
                        "task_id": str(task.get("id") or ""),
                        "source": source_kind,
                    }
                if bound_digest != content_digest:
                    return {
                        "match": "conflict",
                        "reason": "content_digest_conflict_with_existing_task",
                        "task_id": str(task.get("id") or ""),
                        "existing_digest": bound_digest,
                        "source": source_kind,
                    }
                return {
                    "match": "exact_reuse",
                    "reason": "same_request_revision_and_digest_exists",
                    "task_id": str(task.get("id") or ""),
                    "task_status": str(task.get("status") or "todo"),
                    "packet_id": str(bridge.get("packet_id") or ""),
                    "packet_digest": str(bridge.get("packet_digest") or ""),
                    "source": source_kind,
                }

    # 2. Compatible capability contract or active-task overlap check across still-active tasks.
    for task in active_tasks:
        task_id = str(task.get("id") or "").strip()
        bridge = task.get("dev_bridge") if isinstance(task.get("dev_bridge"), Mapping) else {}
        intake = bridge.get("tool_capability_intake") if isinstance(bridge.get("tool_capability_intake"), Mapping) else {}
        if intake:
            if (
                str(intake.get("capability_contract_key") or "") == contract_key
                and str(intake.get("tenant_id") or tenant_id) == tenant_id
            ):
                return {
                    "match": "active_overlap",
                    "reason": "matching_active_tool_gap_task",
                    "task_id": task_id,
                    "task_status": str(task.get("status") or "todo"),
                    "packet_id": str(bridge.get("packet_id") or ""),
                    "packet_digest": str(bridge.get("packet_digest") or ""),
                    "source": "active",
                }
        # Also detect overlap against pre-existing active roadmap/P2/OSS tasks that explicitly
        # cover the requested operation, adapter ref, or OSS capability in their real TaskStore
        # fields (title, brief, summary, summary_zh, acceptance, artifacts) as well as optional
        # structured covered_operations / covered_adapters metadata.
        declared_ops = task.get("covered_operations") if isinstance(task.get("covered_operations"), list) else []
        if req_op and any(_normalize_token(op) == req_op for op in declared_ops):
            return {
                "match": "active_overlap",
                "reason": "overlapping_active_task_covers_operation",
                "task_id": task_id,
                "task_status": str(task.get("status") or "todo"),
                "source": "active",
            }
        declared_adapters = task.get("covered_adapters") if isinstance(task.get("covered_adapters"), list) else []
        if req_adapter and any(_normalize_token(ad) == req_adapter for ad in declared_adapters):
            return {
                "match": "active_overlap",
                "reason": "overlapping_active_task_covers_adapter",
                "task_id": task_id,
                "task_status": str(task.get("status") or "todo"),
                "source": "active",
            }
        # Match against real TaskStore fields (title, brief, summary, summary_zh, acceptance, artifacts).
        task_text_parts = [
            str(task.get("title") or ""),
            str(task.get("brief") or ""),
            str(task.get("summary") or ""),
            str(task.get("summary_zh") or ""),
            *[str(item) for item in (task.get("acceptance") or []) if isinstance(item, str)],
        ]
        task_text_lower = " ".join(task_text_parts).lower()
        task_artifacts = [
            str(a).strip().lower()
            for a in (task.get("artifacts") or [])
            if isinstance(a, str) and str(a).strip()
        ]
        if req_op and len(req_op) >= 4:
            op_variants = {
                req_op,
                req_op.replace(".", "_"),
                req_op.replace("_", "."),
            }
            if any(
                re.search(rf"(?:^|[^a-z0-9_.-]){re.escape(variant)}(?:$|[^a-z0-9_.-])", task_text_lower)
                for variant in op_variants
                if len(variant) >= 4
            ):
                return {
                    "match": "active_overlap",
                    "reason": "overlapping_active_task_covers_operation",
                    "task_id": task_id,
                    "task_status": str(task.get("status") or "todo"),
                    "source": "active",
                }
        if req_adapter:
            norm_adapter = req_adapter.strip().lower().rstrip("/")
            adapter_is_file = "/" in norm_adapter and not req_adapter.strip().endswith("/") and "." in Path(norm_adapter).name
            adapter_basename = Path(norm_adapter).name if "/" in norm_adapter else norm_adapter
            artifact_match = (
                adapter_is_file
                and any(art == norm_adapter or art.endswith("/" + adapter_basename) for art in task_artifacts)
            )
            text_match = (
                len(adapter_basename) >= 6
                and re.search(rf"(?:^|[^a-z0-9_.-]){re.escape(adapter_basename)}(?:$|[^a-z0-9_.-])", task_text_lower) is not None
            )
            if artifact_match or text_match:
                return {
                    "match": "active_overlap",
                    "reason": "overlapping_active_task_covers_adapter",
                    "task_id": task_id,
                    "task_status": str(task.get("status") or "todo"),
                    "source": "active",
                }

    # 3. Optional caller-supplied inventory of existing adapters/MCP wrappers/activation tasks/active PRs.
    for entry in existing_capability_inventory or ():
        if not isinstance(entry, Mapping):
            continue
        entry_op = _normalize_token(entry.get("operation") or entry.get("requested_operation"))
        entry_adapter = _normalize_token(entry.get("adapter_ref") or entry.get("existing_adapter_ref"))
        entry_oss = _normalize_token(entry.get("underlying_oss") or entry.get("underlying_oss_candidate"))
        entry_task_id = str(entry.get("active_task_id") or entry.get("task_id") or "").strip()
        entry_status = _normalize_token(entry.get("status") or "active")
        if entry_status in _TERMINAL_TASK_STATUSES or not entry_task_id:
            continue
        if (
            (req_op and entry_op and entry_op == req_op)
            or (
                req_gap == "missing_mcp_facade"
                and req_adapter
                and entry_adapter
                and entry_adapter == req_adapter
                and (not entry_oss or not req_oss or entry_oss == req_oss)
            )
        ):
            return {
                "match": "active_overlap",
                "reason": "existing_inventory_active_task_overlap",
                "task_id": entry_task_id,
                "task_status": entry_status,
                "source": "inventory",
            }

    # 4. Check existing inbox leaves for the deterministic packet_id.
    packet_id = deterministic_tool_gap_packet_id(request_id, version)
    found_leaf = _find_inbox_packet_leaf(inbox, packet_id)
    if found_leaf is not None:
        queue_state, leaf_path = found_leaf
        return {
            "match": "inbox_leaf",
            "reason": f"existing_inbox_packet_{queue_state}",
            "queue_state": queue_state,
            "leaf_path": str(leaf_path),
            "packet_id": packet_id,
            "source": "inbox",
        }

    return {"match": "none", "reason": "no_prior_matching_task"}


def validate_persona_tool_gap_intake(
    record: Mapping[str, Any],
    *,
    governance_decision: Any = None,
    allowed_repos: Iterable[str] = ("pantheon",),
    target_repo: str = "pantheon",
    artifact_scope: Iterable[str] | None = None,
    engineering_owner: str = "Claude2",
    engineering_reviewer: str = "Codex2",
    capacity_exception_reason: str | None = None,
    expected_tenant_id: str | None = None,
    expected_persona_id: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Classify and validate a ToolCapabilityRequest before any engineering packet may be signed."""
    now = _now_dt(now_fn)
    req = record.get("request") if isinstance(record.get("request"), Mapping) else {}
    raw_gap = req.get("capability_gap_type")
    try:
        classification = classify_persona_tool_gap(raw_gap)
    except ValueError:
        return {
            "admissible": False,
            "routing_outcome": "rejected",
            "reason": "unknown_capability_gap_type",
            "errors": ["capability_gap_type must be one of the seven governed capability gap categories"],
            "classification": None,
        }

    gap_type = classification["gap_type"]
    request_status = str(record.get("status") or "").strip().lower()
    tenant_id = str(record.get("tenant_id") or "").strip()
    persona_id = str(record.get("persona_id") or "").strip()
    request_id = str(record.get("request_id") or "").strip()
    try:
        version = int(record.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    content_digest = str(record.get("content_digest") or "").strip()

    # Caller tenant/persona scope checks MUST fail closed before any routing or lifecycle transition.
    scope_errors: list[str] = []
    if expected_tenant_id and tenant_id != expected_tenant_id:
        scope_errors.append("tenant_scope_mismatch")
    if expected_persona_id and persona_id != expected_persona_id:
        scope_errors.append("persona_scope_mismatch")
    if scope_errors:
        return {
            "admissible": False,
            "routing_outcome": "rejected",
            "reason": scope_errors[0],
            "errors": scope_errors,
            "classification": classification,
        }

    # Check non-engineering gap types FIRST: they stay with existing non-engineering owners.
    if not classification["engineering_eligible"]:
        if request_status == "revoked":
            return {
                "admissible": False,
                "routing_outcome": "revoked",
                "reason": "request_revoked",
                "errors": [],
                "classification": classification,
            }
        if request_status == "expired":
            return {
                "admissible": False,
                "routing_outcome": "expired",
                "reason": "request_expired",
                "errors": [],
                "classification": classification,
            }
        return {
            "admissible": False,
            "routing_outcome": "routed_to_existing_owner",
            "reason": classification["route_action"],
            "errors": [],
            "classification": classification,
        }

    # Verify immutable content_digest integrity before honoring any request/governance lifecycle state
    # so a tampered payload carrying an old claimed content_digest always fails closed as rejected.
    digest_errors: list[str] = []
    if not re.fullmatch(r"[0-9a-f]{64}", content_digest):
        digest_errors.append("content_digest_invalid")
    else:
        try:
            recomputed = recompute_tool_capability_content_digest(record)
            if recomputed != content_digest:
                digest_errors.append("content_digest_mismatch")
        except Exception:
            digest_errors.append("content_digest_recompute_failed")

    errors: list[str] = list(digest_errors)
    if not tenant_id or not persona_id or not request_id or version < 1:
        errors.append("request_identity_or_revision_missing")
    if str(record.get("run_purpose") or "").strip() != "daily_cycle":
        errors.append("purpose_not_allowed")

    # Lifecycle check on the request record itself (only honored if content_digest is untampered).
    if request_status == "revoked":
        if digest_errors:
            return {
                "admissible": False,
                "routing_outcome": "rejected",
                "reason": digest_errors[0],
                "errors": sorted(dict.fromkeys(errors)),
                "classification": classification,
            }
        return {
            "admissible": False,
            "routing_outcome": "revoked",
            "reason": "request_revoked",
            "errors": ["request status is revoked"],
            "classification": classification,
        }
    if request_status == "expired":
        if digest_errors:
            return {
                "admissible": False,
                "routing_outcome": "rejected",
                "reason": digest_errors[0],
                "errors": sorted(dict.fromkeys(errors)),
                "classification": classification,
            }
        return {
            "admissible": False,
            "routing_outcome": "expired",
            "reason": "request_expired",
            "errors": ["request status is expired"],
            "classification": classification,
        }
    if request_status in {"declined", "rejected"}:
        return {
            "admissible": False,
            "routing_outcome": "rejected",
            "reason": f"request_{request_status}",
            "errors": sorted(dict.fromkeys([*errors, f"request status is terminal ({request_status})"])),
            "classification": classification,
        }

    # Safety surface scan (forbid trading/order/capital/RuntimeBinding/shell/secret/profile_patch).
    safety_errors = scan_forbidden_capability_payload(dict(req), reject_identity_keys=False)
    if safety_errors:
        errors.extend(safety_errors)
    if is_forbidden_requested_operation(str(req.get("requested_operation") or "")):
        errors.append("forbidden_requested_operation")

    # Provenance on the request itself.
    for prov_field in ("session_ref", "run_ref", "packet_id", "case_file_id"):
        if not str(record.get(prov_field) or "").strip():
            errors.append(f"provenance_missing:{prov_field}")
    evidence_refs = [
        str(ref).strip()
        for ref in (record.get("evidence_refs") or [])
        if isinstance(ref, str) and ref.strip()
    ]
    if not evidence_refs:
        errors.append("provenance_missing:evidence_refs")

    # Request-level expiry check (if supplied).
    req_expiry_raw = req.get("expiry")
    if req_expiry_raw is not None:
        try:
            req_expiry = parse_expiry(str(req_expiry_raw))
            if req_expiry <= now:
                if digest_errors:
                    return {
                        "admissible": False,
                        "routing_outcome": "rejected",
                        "reason": digest_errors[0],
                        "errors": sorted(dict.fromkeys(errors)),
                        "classification": classification,
                    }
                return {
                    "admissible": False,
                    "routing_outcome": "expired",
                    "reason": "request_expired",
                    "errors": ["request.expiry has elapsed"],
                    "classification": classification,
                }
        except ValueError:
            errors.append("request_expiry_invalid")

    # Gap-specific intake completeness per TOOL_DEVELOPMENT_INTAKE.md §1-§2.
    existing_adapter_ref = str(req.get("existing_adapter_ref") or "").strip()
    underlying_oss = str(req.get("underlying_oss_candidate") or "").strip()
    acceptance_cases = [
        str(item).strip()
        for item in (req.get("acceptance_cases") or [])
        if isinstance(item, str) and item.strip()
    ]
    alternatives = [
        str(item).strip()
        for item in (req.get("alternatives") or [])
        if isinstance(item, str) and item.strip()
    ]
    if not acceptance_cases:
        errors.append("acceptance_cases_required")
    if not str(req.get("why_existing_insufficient") or "").strip():
        errors.append("why_existing_insufficient_required")
    if not str(req.get("expected_input") or "").strip() or not str(req.get("expected_output") or "").strip():
        errors.append("expected_input_output_schema_required")
    if gap_type == "missing_mcp_facade":
        if not existing_adapter_ref and not underlying_oss:
            errors.append("missing_mcp_facade_requires_existing_oss_or_adapter_ref")
    elif gap_type == "adapter_gap":
        if not existing_adapter_ref and not underlying_oss:
            errors.append("adapter_gap_requires_existing_adapter_or_oss_ref")
    elif gap_type == "underlying_oss_gap":
        if not alternatives:
            errors.append("underlying_oss_gap_requires_evaluated_alternatives")
        if len(acceptance_cases) < 2:
            errors.append("underlying_oss_gap_requires_positive_and_negative_acceptance_cases")

    # Governance canonical decision readback verification.
    gov = _normalize_governance_decision(governance_decision)
    if not gov:
        return {
            "admissible": False,
            "routing_outcome": "rejected",
            "reason": "governance_approval_required",
            "errors": [*errors, "governance_decision_missing"],
            "classification": classification,
        }

    # Verify Governance decision targets this exact request before honoring revoked/superseded/expired.
    gov_binding_errors: list[str] = []
    if str(gov.get("target_type") or "").strip() != "tool_capability_request":
        gov_binding_errors.append("governance_target_type_mismatch")
    if record.get("governance_decision_id") and str(gov.get("decision_id") or "").strip() != str(record.get("governance_decision_id")):
        gov_binding_errors.append("governance_decision_id_mismatch")
    if str(gov.get("tenant_id") or "").strip() != tenant_id:
        gov_binding_errors.append("governance_tenant_mismatch")
    if str(gov.get("persona_id") or "").strip() != persona_id:
        gov_binding_errors.append("governance_persona_mismatch")
    if str(gov.get("target_id") or "").strip() != request_id:
        gov_binding_errors.append("governance_target_id_mismatch")
    if str(gov.get("target_version") or "").strip() != str(version):
        gov_binding_errors.append("governance_revision_mismatch")
    if gov.get("proposal_revision") is not None and int(gov.get("proposal_revision")) != version:
        gov_binding_errors.append("governance_proposal_revision_mismatch")
    if str(gov.get("proposal_content_digest") or "").strip() != content_digest:
        gov_binding_errors.append("governance_content_digest_mismatch")

    decision_state = str(gov.get("decision_state") or "").strip().lower()
    decision_verdict = str(gov.get("decision") or "").strip().lower()
    if (digest_errors or gov_binding_errors) and decision_state in {"revoked", "superseded", "expired"}:
        combined = sorted(dict.fromkeys([*errors, *gov_binding_errors]))
        return {
            "admissible": False,
            "routing_outcome": "rejected",
            "reason": (digest_errors or gov_binding_errors)[0],
            "errors": combined,
            "classification": classification,
        }
    if decision_state == "revoked":
        return {
            "admissible": False,
            "routing_outcome": "revoked",
            "reason": "governance_decision_revoked",
            "errors": ["governance decision is revoked"],
            "classification": classification,
        }
    if decision_state == "superseded":
        return {
            "admissible": False,
            "routing_outcome": "stale",
            "reason": "governance_decision_superseded",
            "errors": ["governance decision is superseded"],
            "classification": classification,
        }
    if decision_state == "expired":
        return {
            "admissible": False,
            "routing_outcome": "expired",
            "reason": "governance_decision_expired",
            "errors": ["governance decision is expired"],
            "classification": classification,
        }
    if decision_state != "decided" or decision_verdict != "approved":
        return {
            "admissible": False,
            "routing_outcome": "rejected",
            "reason": "governance_decision_not_approved",
            "errors": [f"governance decision is not approved (state={decision_state}, decision={decision_verdict})"],
            "classification": classification,
        }

    expires_at_raw = gov.get("expires_at")
    if not expires_at_raw:
        errors.append("governance_expires_at_required")
    else:
        try:
            expires_at = parse_expiry(str(expires_at_raw))
            if expires_at <= now:
                if digest_errors or gov_binding_errors:
                    return {
                        "admissible": False,
                        "routing_outcome": "rejected",
                        "reason": (digest_errors or gov_binding_errors)[0],
                        "errors": sorted(dict.fromkeys([*errors, *gov_binding_errors])),
                        "classification": classification,
                    }
                return {
                    "admissible": False,
                    "routing_outcome": "expired",
                    "reason": "governance_decision_expired",
                    "errors": ["governance decision expires_at has elapsed"],
                    "classification": classification,
                }
        except ValueError:
            errors.append("governance_expires_at_invalid")

    errors.extend(gov_binding_errors)

    meta = _extract_decision_metadata(gov)
    subj = meta.get("subject") if isinstance(meta.get("subject"), Mapping) else {}
    grant_scope = meta.get("grant_scope") if isinstance(meta.get("grant_scope"), Mapping) else None

    # Verify provenance alignment between request and Governance subject.
    for sfield in ("session_ref", "run_ref", "packet_id", "case_file_id"):
        if subj.get(sfield) is not None and str(subj.get(sfield)) != str(record.get(sfield)):
            errors.append(f"governance_subject_mismatch:{sfield}")
    if str(subj.get("capability_gap_type") or "") != gap_type:
        errors.append("governance_subject_gap_type_mismatch")
    if str(subj.get("requested_operation") or "") != str(req.get("requested_operation") or ""):
        errors.append("governance_subject_operation_mismatch")

    # Verify locked grant_scope is engineering_approval (never tool_use_grant) with empty granted_tools.
    if grant_scope is None:
        errors.append("governance_grant_scope_required")
    else:
        if str(grant_scope.get("decision_kind") or "").strip() != "engineering_approval":
            errors.append("governance_decision_kind_must_be_engineering_approval")
        errors.extend(
            _validate_engineering_grant_scope(
                grant_scope,
                subject=subj,
                tenant_id=tenant_id,
                persona_id=persona_id,
                target_id=request_id,
                target_version=str(version),
                content_digest=content_digest,
            )
        )

    # Full Governance ApprovalEvidence validation (decider role, distinct from proposer, conditions, expiry).
    if expires_at_raw:
        errors.extend(
            _validate_governance_approval_evidence(
                gov.get("target_type"),
                meta,
                gov.get("owner_user_id"),
                gov.get("risk_level"),
                expires_at_raw,
                now,
            )
        )

    # Repository and artifact scope checks.
    allowed_repo_set = {str(r).strip() for r in allowed_repos if str(r).strip()}
    grant_repo = str((grant_scope or {}).get("target_repo") or "").strip()
    requested_repo = str(target_repo or "").strip()
    if grant_repo and requested_repo and grant_repo != requested_repo:
        errors.append(f"target_repo_mismatch:requested={requested_repo}:approved={grant_repo}")
    effective_repo = requested_repo or grant_repo or "pantheon"
    if effective_repo not in allowed_repo_set:
        errors.append(f"target_repo_not_allowed:{effective_repo}")

    approved_scope_raw = (grant_scope or {}).get("allowed_scope")
    approved_upper_bound = (
        list(approved_scope_raw)
        if isinstance(approved_scope_raw, list) and approved_scope_raw
        else list(_DEFAULT_SCOPE_BY_GAP[gap_type])
    )
    resolved_scope = list(artifact_scope) if artifact_scope is not None else list(approved_upper_bound)
    if not resolved_scope or len(resolved_scope) > 32:
        errors.append("artifact_scope_invalid")
    else:
        for path in resolved_scope:
            if not isinstance(path, str) or is_forbidden_engineering_scope_path(path):
                errors.append(f"forbidden_engineering_scope_path:{path}")
            elif artifact_scope is not None and not any(
                isinstance(bound, str) and is_scope_path_within(path, bound)
                for bound in approved_upper_bound
            ):
                errors.append(f"artifact_scope_exceeds_approved_allowed_scope:{path}")

    # Review Independence check (owner != reviewer, distinct model families).
    errors.extend(
        validate_independent_owner_reviewer(
            engineering_owner,
            engineering_reviewer,
            capacity_exception_reason=capacity_exception_reason,
        )
    )

    if errors:
        return {
            "admissible": False,
            "routing_outcome": "rejected",
            "reason": errors[0],
            "errors": sorted(dict.fromkeys(errors)),
            "classification": classification,
        }

    return {
        "admissible": True,
        "routing_outcome": "admissible_for_engineering",
        "reason": classification["route_action"],
        "errors": [],
        "classification": classification,
        "target_repo": effective_repo,
        "artifact_scope": resolved_scope,
        "governance_expires_at": str(expires_at_raw),
        "governance_decision_id": str(gov.get("decision_id") or record.get("governance_decision_id") or ""),
    }


def _build_acceptance_for_gap(
    record: Mapping[str, Any],
    classification: Mapping[str, Any],
) -> list[str]:
    req = record.get("request") if isinstance(record.get("request"), Mapping) else {}
    gap_type = classification["gap_type"]
    op = str(req.get("requested_operation") or "")
    adapter_ref = str(req.get("existing_adapter_ref") or "existing_owner_api")
    oss_ref = str(req.get("underlying_oss_candidate") or "existing_oss")
    cases = "; ".join(str(c) for c in (req.get("acceptance_cases") or [])[:4])
    if gap_type == "missing_mcp_facade":
        mode_rule = (
            f"Thin MCP facade only for operation '{op}' mapping existing owner API/adapter "
            f"({adapter_ref} / {oss_ref}); forbid adding any new algorithm, database, job store, or worker."
        )
    elif gap_type == "adapter_gap":
        mode_rule = (
            f"Extend existing adapter/worker owner ({adapter_ref} / {oss_ref}) in place for '{op}'; "
            "forbid parallel adapter implementations."
        )
    else:
        mode_rule = (
            f"Evaluate extending existing OSS ({oss_ref}) before adopting new OSS for '{op}'; "
            "preserve existing consumers and research authority boundaries."
        )
    return [
        mode_rule,
        (
            "Deliver Existing Implementation Inventory, Reuse/Refactor/Replace/Delete matrix, "
            "Legacy Removal Report, real service-bound test, owner readback, tenant/revoke/cost/timeout/rollback checks."
        ),
        (
            f"Original Persona acceptance cases (request={record['request_id']} v{record['version']}, "
            f"work_ref={record.get('case_file_id')}): {cases}"
        ),
    ]


def build_persona_tool_gap_packet(
    record: Mapping[str, Any],
    *,
    validation: Mapping[str, Any],
    engineering_owner: str,
    engineering_reviewer: str,
    bridge_actor_id: str = "persona-tool-gap-bridge",
    emitted_at: str | None = None,
    allowed_repos: Iterable[str] = ("pantheon",),
    now_fn: Callable[[], datetime] | None = None,
) -> DevTaskPacket:
    """Build one unsigned functional DevTaskPacket bound to the approved ToolCapabilityRequest."""
    req = record["request"]
    classification = validation["classification"]
    gap_type = classification["gap_type"]
    request_id = str(record["request_id"])
    version = int(record.get("version") or 1)
    packet_id = deterministic_tool_gap_packet_id(request_id, version)
    task_id = deterministic_tool_gap_task_id(request_id, version)
    target_repo = str(validation["target_repo"])
    scope_paths = list(validation["artifact_scope"])
    evidence_path = f"docs/deployment/evidence/{task_id}/evidence.json"
    if evidence_path not in scope_paths:
        scope_paths.append(evidence_path)

    op_label = str(req.get("requested_operation") or "tool-gap").strip()[:60]
    mode_label = {
        "missing_mcp_facade": "Thin MCP wrapper",
        "adapter_gap": "Adapter extension",
        "underlying_oss_gap": "Underlying OSS gap",
    }[gap_type]
    title = f"{mode_label}: {op_label} ({request_id} v{version})"[:200]
    summary = (
        f"Persona tool-gap intake for {request_id} v{version} ({gap_type}, "
        f"owner={classification['target_owner']}). Work ref: {record.get('case_file_id')}."
    )
    intake_binding = {
        "schema_version": "persona_tool_gap_intake_binding.v1",
        "request_id": request_id,
        "version": version,
        "tenant_id": str(record["tenant_id"]),
        "persona_id": str(record["persona_id"]),
        "work_ref": str(record.get("case_file_id") or record.get("packet_id") or ""),
        "source_packet_id": str(record.get("packet_id") or ""),
        "session_ref": str(record.get("session_ref") or ""),
        "run_ref": str(record.get("run_ref") or ""),
        "content_digest": str(record["content_digest"]),
        "capability_gap_type": gap_type,
        "engineering_mode": classification["engineering_mode"],
        "target_owner": classification["target_owner"],
        "requested_operation": str(req.get("requested_operation") or ""),
        "existing_adapter_ref": req.get("existing_adapter_ref"),
        "underlying_oss_candidate": req.get("underlying_oss_candidate"),
        "capability_contract_key": capability_contract_key(record),
        "governance_decision_id": str(validation["governance_decision_id"]),
        "governance_expires_at": str(validation["governance_expires_at"]),
    }

    task = BridgeTask(
        id=task_id,
        title=title,
        owner=engineering_owner,
        reviewer=engineering_reviewer,
        targetRepo=target_repo,
        phase="Development",
        dependsOn=[],
        artifacts=scope_paths,
        acceptance=_build_acceptance_for_gap(record, classification),
        summary=summary,
    )
    repos = sorted({*allowed_repos, "pantheon", target_repo})
    return DevTaskPacket(
        packetId=packet_id,
        intent=PERSONA_TOOL_GAP_INTENT,
        emittedAt=emitted_at or _utc_now(now_fn),
        actor=BridgeActor(
            id=bridge_actor_id,
            roles=["local_development_bridge"],
            capabilities=["assistant.dev.dispatch"],
        ),
        workClass="functional",
        mode="dev",
        sourceConversationId=str(record.get("case_file_id") or record.get("session_ref") or request_id),
        sourceTurnIds=[str(record.get("run_ref") or request_id)],
        documents=[
            BridgeDocument(
                path="docs/04/pantheon_persona_tool_autonomy_2026-12-01/tasks/TOOL_DEVELOPMENT_INTAKE.md",
                kind="TOOL_DEVELOPMENT_INTAKE",
                sourceRefs=[
                    f"tool_capability_request:{request_id}:v{version}",
                    f"governance_decision:{validation['governance_decision_id']}",
                ],
            )
        ],
        tasks=[task],
        constraints=BridgeConstraints(
            allowedRepos=repos,
            requiresBranchPrMerge=True,
            noDirectShellFromWeb=True,
        ),
        tool_capability_intake=intake_binding,
    )


def project_restricted_engineering_receipt(
    *,
    request_id: str,
    version: int,
    tenant_id: str,
    persona_id: str,
    capability_gap_type: str,
    content_digest: str,
    routing_outcome: str,
    target_owner: str,
    work_ref: str | None = None,
    governance_decision_id: str | None = None,
    engineering_task_id: str | None = None,
    engineering_task_status: str | None = None,
    packet_id: str | None = None,
    packet_digest_value: str | None = None,
    reused_existing_task: bool = False,
    replayed_existing_signed_bytes: bool = False,
    signed_bytes_sha256: str | None = None,
    reason: str | None = None,
    persona_summary: str | None = None,
    shared_artifacts_preserved: bool | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Build a sanitized, Persona-readable receipt containing zero signing/bridge/operator secrets."""
    ts = recorded_at or _utc_now()
    summary = persona_summary
    if not summary:
        if routing_outcome == "admitted_engineering_task":
            summary = f"Approved engineering task {engineering_task_id} admitted by supervisor."
        elif routing_outcome == "pending_engineering_pickup":
            summary = f"Approved engineering request queued for supervisor pickup ({engineering_task_id})."
        elif routing_outcome == "reused_existing_task":
            summary = f"Matched existing engineering task {engineering_task_id}; no duplicate task created."
        elif routing_outcome == "routed_to_existing_owner":
            summary = f"Capability gap stays with existing non-engineering owner ({target_owner})."
        elif routing_outcome == "revoked":
            summary = "Governance approval revoked; unadmitted engineering work stopped and effective tools unchanged."
        elif routing_outcome == "expired":
            summary = "Request or Governance approval expired; no engineering task admitted."
        elif routing_outcome == "conflict":
            summary = "Conflicting request digest for existing revision; rejected fail-closed."
        else:
            summary = f"Engineering intake not admitted ({reason or routing_outcome})."

    receipt: dict[str, Any] = {
        "schema_version": PERSONA_TOOL_GAP_RECEIPT_SCHEMA,
        "request_id": str(request_id),
        "version": int(version),
        "tenant_id": str(tenant_id),
        "persona_id": str(persona_id),
        "work_ref": str(work_ref or ""),
        "capability_gap_type": str(capability_gap_type),
        "content_digest": str(content_digest),
        "governance_decision_id": governance_decision_id,
        "routing_outcome": str(routing_outcome),
        "target_owner": str(target_owner),
        "engineering_task_id": engineering_task_id,
        "engineering_task_status": engineering_task_status,
        "packet_id": packet_id,
        "packet_digest": packet_digest_value,
        "reused_existing_task": bool(reused_existing_task),
        "replayed_existing_signed_bytes": bool(replayed_existing_signed_bytes),
        "signed_bytes_sha256": signed_bytes_sha256,
        "reason": reason,
        "persona_summary": summary[:300],
        "profile_changed": False,
        "recorded_at": ts,
    }
    if shared_artifacts_preserved is not None:
        receipt["shared_artifacts_preserved"] = bool(shared_artifacts_preserved)
    return receipt


def project_receipt_from_drained_packet(
    packet: DevTaskPacket,
    *,
    drain_status: str,
    task_ids: Iterable[str] | None = None,
    replayed: bool = False,
    reason: str | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any] | None:
    """Derive a sanitized personaToolGapReceipt from a drained DevTaskPacket (or None for non-tool-gap packets)."""
    binding = _intake_binding_from_packet(packet)
    if not binding:
        return None
    admitted_ids = [str(tid) for tid in (task_ids or [t.id for t in packet.tasks]) if str(tid).strip()]
    task_id = admitted_ids[0] if admitted_ids else None
    if drain_status == "processed":
        outcome = "admitted_engineering_task"
        task_status = "todo"
    elif drain_status in {"retryable", "dry_run"}:
        outcome = "pending_engineering_pickup"
        task_status = "queued"
    else:
        outcome = "rejected"
        task_status = "failed"
    return project_restricted_engineering_receipt(
        request_id=str(binding.get("request_id") or ""),
        version=int(binding.get("version") or 1),
        tenant_id=str(binding.get("tenant_id") or ""),
        persona_id=str(binding.get("persona_id") or ""),
        work_ref=str(binding.get("work_ref") or ""),
        capability_gap_type=str(binding.get("capability_gap_type") or ""),
        content_digest=str(binding.get("content_digest") or ""),
        governance_decision_id=binding.get("governance_decision_id"),
        routing_outcome=outcome,
        target_owner=str(binding.get("target_owner") or ""),
        engineering_task_id=task_id,
        engineering_task_status=task_status,
        packet_id=packet.packet_id,
        packet_digest_value=packet_digest(packet),
        reused_existing_task=bool(replayed),
        replayed_existing_signed_bytes=bool(replayed),
        reason=reason,
        recorded_at=recorded_at,
    )


def reconcile_persona_tool_gap_revocation(
    record: Mapping[str, Any],
    *,
    repo_root: str | Path,
    inbox_dir: str | None = None,
    key_store: Optional[Dict[str, bytes]] = None,
    reason: str = "governance_decision_revoked",
    lifecycle_outcome: str = "revoked",
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Handle revocation/expiry/stale lifecycle transitions cleanly without deleting shared artifacts after admission."""
    normalized_outcome = str(lifecycle_outcome or "revoked").strip().lower()
    if normalized_outcome not in {"revoked", "expired", "stale"}:
        raise ValueError(f"unsupported lifecycle_outcome: {lifecycle_outcome!r}")

    root = _repo_root(str(repo_root))
    inbox = _inbox_root(str(root), inbox_dir)
    request_id = str(record.get("request_id") or "").strip()
    version = int(record.get("version") or 1)
    tenant_id = str(record.get("tenant_id") or "").strip()
    persona_id = str(record.get("persona_id") or "").strip()
    content_digest = str(record.get("content_digest") or "").strip()
    req = record.get("request") if isinstance(record.get("request"), Mapping) else {}
    gap_type = str(req.get("capability_gap_type") or "")
    target_owner = TOOL_CAPABILITY_GAP_ROUTING.get(gap_type, {}).get("target_owner", "engineering_owner")
    packet_id = deterministic_tool_gap_packet_id(request_id, version)
    safe_name = f"{_safe_packet_id(packet_id)}.json"
    now_iso = _utc_now(now_fn)

    # Check whether the task was already admitted into TaskStore.
    prior = find_prior_matching_tasks(record, repo_root=root, inbox_dir=inbox_dir)
    if prior["match"] == "exact_reuse" and prior.get("task_id"):
        task_id = str(prior["task_id"])
        if normalized_outcome == "revoked":
            post_task_status = "stop_requested_after_admission"
            post_summary = (
                f"Approval revoked after admission of {task_id}; engineering owner notified "
                "via stop procedure and shared artifacts preserved."
            )
            post_return_status = "post_admission_revocation_recorded"
        else:
            post_task_status = normalized_outcome
            post_summary = (
                f"Approval {normalized_outcome} after admission of {task_id}; "
                "shared artifacts preserved."
            )
            post_return_status = normalized_outcome
        receipt = project_restricted_engineering_receipt(
            request_id=request_id,
            version=version,
            tenant_id=tenant_id,
            persona_id=persona_id,
            work_ref=str(record.get("case_file_id") or ""),
            capability_gap_type=gap_type,
            content_digest=content_digest,
            governance_decision_id=record.get("governance_decision_id"),
            routing_outcome=normalized_outcome,
            target_owner=target_owner,
            engineering_task_id=task_id,
            engineering_task_status=post_task_status,
            packet_id=packet_id,
            packet_digest_value=prior.get("packet_digest"),
            reason=reason,
            persona_summary=post_summary,
            shared_artifacts_preserved=True,
            recorded_at=now_iso,
        )
        # Update the inbox receipt metadata if present so post-restart readback reflects lifecycle state
        # while keeping processed/ and TaskStore artifacts intact.
        receipt_path = inbox / "receipts" / safe_name
        with _file_lock(inbox / ".queue.lock"):
            existing_r = _read_json(receipt_path) if receipt_path.is_file() else {"packetId": packet_id, "status": "processed"}
            if normalized_outcome == "revoked":
                existing_r["personaToolGapRevocation"] = {
                    "revokedAt": now_iso,
                    "reason": reason,
                    "engineeringAction": "notify_owner_stop_procedure",
                    "sharedArtifactsPreserved": True,
                    "taskId": task_id,
                }
            else:
                existing_r["personaToolGapLifecycle"] = {
                    "outcome": normalized_outcome,
                    "recordedAt": now_iso,
                    "reason": reason,
                    "sharedArtifactsPreserved": True,
                    "taskId": task_id,
                }
            existing_r["personaToolGapReceipt"] = receipt
            _write_json_atomic(receipt_path, existing_r)
        return {
            "status": post_return_status,
            "engineering_action": "notify_owner_stop_procedure" if normalized_outcome == "revoked" else f"post_admission_{normalized_outcome}_recorded",
            "shared_artifacts_preserved": True,
            "task_id": task_id,
            "receipt": receipt,
        }

    # Pre-admission: stop pending OR processing packet in inbox so supervisor never materializes it.
    # Also persist a durable stop/revocation receipt even when a live drainer holds the processing
    # fence so the drainer sees it before/at finalization (closing the processing/ revocation race).
    with _file_lock(inbox / ".queue.lock"):
        pending_path = inbox / "pending" / safe_name
        processing_path = inbox / "processing" / safe_name
        failed_path = inbox / "failed" / safe_name
        receipt_path = inbox / "receipts" / safe_name
        packet_digest_val: str | None = None
        signed_bytes_sha256: str | None = None
        stopped_pending = False
        processing_in_flight = False
        if pending_path.is_file():
            raw_bytes = pending_path.read_bytes()
            signed_bytes_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            try:
                pkt = packet_from_payload(json.loads(raw_bytes.decode("utf-8")))
                verify_packet(pkt, key_store=key_store)
                packet_digest_val = packet_digest(pkt)
            except Exception:
                packet_digest_val = None
            _ensure_directory(failed_path.parent)
            os.replace(pending_path, failed_path)
            _fsync_directory(pending_path.parent)
            _fsync_directory(failed_path.parent)
            stopped_pending = True
        elif processing_path.is_file():
            raw_bytes = processing_path.read_bytes()
            signed_bytes_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            try:
                pkt = packet_from_payload(json.loads(raw_bytes.decode("utf-8")))
                verify_packet(pkt, key_store=key_store)
                packet_digest_val = packet_digest(pkt)
            except Exception:
                packet_digest_val = None
            fence = _try_acquire_processing_fence(inbox, processing_path)
            if fence is not None:
                try:
                    _ensure_directory(failed_path.parent)
                    os.replace(processing_path, failed_path)
                    _fsync_directory(processing_path.parent)
                    _fsync_directory(failed_path.parent)
                    _claim_path(inbox, processing_path).unlink(missing_ok=True)
                    _retry_path(inbox, processing_path).unlink(missing_ok=True)
                    stopped_pending = True
                finally:
                    _release_processing_fence(fence)
            else:
                processing_in_flight = True

        if normalized_outcome == "revoked":
            pre_task_status = "stopped_before_admission"
            pre_summary = "Approval revoked before supervisor admission; pending engineering packet stopped."
            pre_return_status = "revoked_before_admission"
        elif normalized_outcome == "expired":
            pre_task_status = "expired_before_admission"
            pre_summary = "Request or Governance approval expired before supervisor admission; pending engineering packet stopped."
            pre_return_status = "expired"
        else:
            pre_task_status = "stale_before_admission"
            pre_summary = "Governance approval superseded (stale) before supervisor admission; pending engineering packet stopped."
            pre_return_status = "stale"

        receipt = project_restricted_engineering_receipt(
            request_id=request_id,
            version=version,
            tenant_id=tenant_id,
            persona_id=persona_id,
            work_ref=str(record.get("case_file_id") or ""),
            capability_gap_type=gap_type,
            content_digest=content_digest,
            governance_decision_id=record.get("governance_decision_id"),
            routing_outcome=normalized_outcome,
            target_owner=target_owner,
            engineering_task_id=None,
            engineering_task_status=pre_task_status,
            packet_id=packet_id if (stopped_pending or processing_in_flight) else None,
            packet_digest_value=packet_digest_val,
            signed_bytes_sha256=signed_bytes_sha256,
            reason=reason,
            persona_summary=pre_summary,
            shared_artifacts_preserved=True,
            recorded_at=now_iso,
        )
        if stopped_pending or processing_in_flight or receipt_path.is_file():
            existing_r = _read_json(receipt_path) if receipt_path.is_file() else {}
            update_fields: dict[str, Any] = {
                "packetId": packet_id,
                "status": "failed",
                "stoppedBeforeAdmission": True,
                "stoppedOutcome": normalized_outcome,
                "stoppedAt": now_iso,
                "reason": reason,
                "personaToolGapReceipt": receipt,
            }
            if normalized_outcome == "revoked":
                update_fields["revokedBeforeAdmission"] = True
                update_fields["revokedAt"] = now_iso
            else:
                existing_r.pop("revokedBeforeAdmission", None)
                existing_r.pop("revokedAt", None)
            existing_r.update(update_fields)
            _write_json_atomic(receipt_path, existing_r)

    return {
        "status": pre_return_status,
        "stopped_pending": stopped_pending,
        "shared_artifacts_preserved": True,
        "task_id": None,
        "receipt": receipt,
    }


def _inbox_file_timestamp(path: Path) -> datetime:
    try:
        payload = _read_json(path)
        for key in ("recordedAt", "stoppedAt", "revokedAt", "emittedAt", "updatedAt"):
            raw = payload.get(key)
            if isinstance(raw, str) and raw.strip():
                return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).astimezone(timezone.utc)
        rec = payload.get("personaToolGapReceipt")
        if isinstance(rec, Mapping) and isinstance(rec.get("recorded_at"), str):
            return datetime.fromisoformat(rec["recorded_at"].strip().replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return datetime.now(timezone.utc)


def prune_persona_tool_gap_inbox(
    repo_root: str | Path,
    *,
    inbox_dir: str | None = None,
    max_retained_terminal: int = DEV_BRIDGE_MAX_RETAINED_TERMINAL_PACKETS,
    max_retained_receipts: int = DEV_BRIDGE_MAX_RETAINED_RECEIPTS,
    retention_days: int = DEV_BRIDGE_TERMINAL_RETENTION_DAYS,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Enforce real age- and count-based cleanup caps for persona-tool-gap inbox artifacts.

    Strictly scoped to ``persona-tool-gap-*.json`` leaves; never removes active ``pending/``
    or ``processing/`` packets or unrelated assistant dev packets.
    """
    root = _repo_root(str(repo_root))
    inbox = _inbox_root(str(root), inbox_dir)
    now_dt = (now_fn or (lambda: datetime.now(timezone.utc)))().astimezone(timezone.utc)
    cutoff = now_dt - timedelta(days=max(1, int(retention_days)))
    cap_terminal = max(1, int(max_retained_terminal))
    cap_receipts = max(1, int(max_retained_receipts))
    pattern = f"{DEV_BRIDGE_TOOL_GAP_PACKET_PREFIX}*.json"

    pruned_terminal = 0
    pruned_receipts = 0
    with _file_lock(inbox / ".queue.lock"):
        active_names: set[str] = set()
        pending_count = 0
        for state_dir in ("pending", "processing"):
            d = inbox / state_dir
            if d.is_dir():
                for p in d.glob(pattern):
                    if p.is_file() and not p.is_symlink():
                        active_names.add(p.name)
                        if state_dir == "pending":
                            pending_count += 1

        terminal_files: list[tuple[datetime, Path]] = []
        for state_dir in ("processed", "failed"):
            d = inbox / state_dir
            if d.is_dir():
                for p in d.glob(pattern):
                    if p.is_file() and not p.is_symlink() and p.name not in active_names:
                        terminal_files.append((_inbox_file_timestamp(p), p))
        terminal_files.sort(key=lambda item: (item[0], item[1].name))

        def _unlink_sidecars(name: str) -> int:
            removed_r = 0
            r_path = inbox / "receipts" / name
            if r_path.is_file() and not r_path.is_symlink():
                r_path.unlink(missing_ok=True)
                removed_r = 1
            for side_dir in ("recoveries", "claims", "retries"):
                s_path = inbox / side_dir / name
                if s_path.is_file() and not s_path.is_symlink():
                    s_path.unlink(missing_ok=True)
            return removed_r

        kept_terminal: list[tuple[datetime, Path]] = []
        for ts, leaf in terminal_files:
            if ts <= cutoff:
                leaf.unlink(missing_ok=True)
                pruned_terminal += 1
                pruned_receipts += _unlink_sidecars(leaf.name)
            else:
                kept_terminal.append((ts, leaf))

        if len(kept_terminal) > cap_terminal:
            excess = len(kept_terminal) - cap_terminal
            for _, leaf in kept_terminal[:excess]:
                leaf.unlink(missing_ok=True)
                pruned_terminal += 1
                pruned_receipts += _unlink_sidecars(leaf.name)
            kept_terminal = kept_terminal[excess:]

        receipt_files: list[tuple[datetime, Path]] = []
        r_dir = inbox / "receipts"
        if r_dir.is_dir():
            for p in r_dir.glob(pattern):
                if p.is_file() and not p.is_symlink() and p.name not in active_names:
                    receipt_files.append((_inbox_file_timestamp(p), p))
        receipt_files.sort(key=lambda item: (item[0], item[1].name))
        kept_receipts: list[tuple[datetime, Path]] = []
        for ts, r_path in receipt_files:
            if ts <= cutoff:
                r_path.unlink(missing_ok=True)
                pruned_receipts += 1
            else:
                kept_receipts.append((ts, r_path))
        if len(kept_receipts) > cap_receipts:
            excess_r = len(kept_receipts) - cap_receipts
            for _, r_path in kept_receipts[:excess_r]:
                r_path.unlink(missing_ok=True)
                pruned_receipts += 1
            kept_receipts = kept_receipts[excess_r:]

    return {
        "pruned_terminal_packets": pruned_terminal,
        "pruned_receipts": pruned_receipts,
        "remaining_terminal_packets": len(kept_terminal),
        "remaining_receipts": len(kept_receipts),
        "pending_packets": pending_count,
    }


def submit_persona_tool_gap_to_bridge(
    record: Mapping[str, Any],
    *,
    governance_decision: Any = None,
    repo_root: str | Path,
    inbox_dir: str | None = None,
    key_store: Optional[Dict[str, bytes]] = None,
    key_id: str | None = None,
    allowed_repos: Iterable[str] = ("pantheon",),
    target_repo: str = "pantheon",
    artifact_scope: Iterable[str] | None = None,
    engineering_owner: str = "Claude2",
    engineering_reviewer: str = "Codex2",
    capacity_exception_reason: str | None = None,
    expected_tenant_id: str | None = None,
    expected_persona_id: str | None = None,
    existing_capability_inventory: Iterable[Mapping[str, Any]] | None = None,
    max_pending_packets: int = DEV_BRIDGE_MAX_PENDING_TOOL_GAP_PACKETS,
    max_retained_terminal: int = DEV_BRIDGE_MAX_RETAINED_TERMINAL_PACKETS,
    max_retained_receipts: int = DEV_BRIDGE_MAX_RETAINED_RECEIPTS,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Classify, validate, sign (or replay exact signed bytes), and queue one Persona tool-gap packet."""
    root = _repo_root(str(repo_root))
    inbox = _inbox_root(str(root), inbox_dir)
    now_iso = _utc_now(now_fn)
    request_id = str(record.get("request_id") or "").strip()
    version = int(record.get("version") or 1)
    tenant_id = str(record.get("tenant_id") or "").strip()
    persona_id = str(record.get("persona_id") or "").strip()
    content_digest = str(record.get("content_digest") or "").strip()
    req = record.get("request") if isinstance(record.get("request"), Mapping) else {}
    raw_gap = str(req.get("capability_gap_type") or "")

    # 0. Caller tenant/persona scope check MUST fail closed before probing any existing inbox leaf.
    if (expected_tenant_id and tenant_id != expected_tenant_id) or (
        expected_persona_id and persona_id != expected_persona_id
    ):
        scope_val = validate_persona_tool_gap_intake(
            record,
            governance_decision=governance_decision,
            allowed_repos=allowed_repos,
            target_repo=target_repo,
            artifact_scope=artifact_scope,
            engineering_owner=engineering_owner,
            engineering_reviewer=engineering_reviewer,
            capacity_exception_reason=capacity_exception_reason,
            expected_tenant_id=expected_tenant_id,
            expected_persona_id=expected_persona_id,
            now_fn=now_fn,
        )
        scope_cls = scope_val.get("classification") or {}
        scope_receipt = project_restricted_engineering_receipt(
            request_id=request_id,
            version=version,
            tenant_id=tenant_id,
            persona_id=persona_id,
            work_ref=str(record.get("case_file_id") or ""),
            capability_gap_type=raw_gap,
            content_digest=content_digest,
            governance_decision_id=record.get("governance_decision_id"),
            routing_outcome="rejected",
            target_owner=str(scope_cls.get("target_owner") or "unknown_owner"),
            engineering_task_id=None,
            engineering_task_status=None,
            reason=scope_val.get("reason") or "tenant_scope_mismatch",
            recorded_at=now_iso,
        )
        return {
            "status": "rejected",
            "queued": False,
            "duplicate": False,
            "replayed_existing_signed_bytes": False,
            "errors": list(scope_val.get("errors") or []),
            "packet_id": None,
            "task_id": None,
            "receipt": scope_receipt,
        }

    # 1. Inspect existing inbox packet FIRST to preserve exact first-signed bytes on retries
    #    and fail closed on conflicting digests or rejected validation.
    if request_id and version >= 1:
        packet_id = deterministic_tool_gap_packet_id(request_id, version)
        found_leaf = _find_inbox_packet_leaf(inbox, packet_id)
        if found_leaf is not None:
            queue_state, leaf_path = found_leaf
            raw_bytes = leaf_path.read_bytes()
            signed_bytes_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            existing_packet = packet_from_payload(json.loads(raw_bytes.decode("utf-8")))
            verify_packet(existing_packet, key_store=key_store)
            binding = _intake_binding_from_packet(existing_packet) or {}

            # Detect conflicting digest or tenant/persona mismatch on the same (request_id, version).
            cross_scope = (
                str(binding.get("tenant_id") or "") != tenant_id
                or str(binding.get("persona_id") or "") != persona_id
            )
            if cross_scope or str(binding.get("content_digest") or "") != content_digest:
                conflict_task_id = None if cross_scope else (existing_packet.tasks[0].id if existing_packet.tasks else None)
                conflict_pkt_id = None if cross_scope else packet_id
                conflict_pkt_digest = None if cross_scope else packet_digest(existing_packet)
                conflict_bytes_sha = None if cross_scope else signed_bytes_sha256
                conflict_reason = "conflicting_request_scope" if cross_scope else "conflicting_request_digest"
                conflict_receipt = project_restricted_engineering_receipt(
                    request_id=request_id,
                    version=version,
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                    work_ref=str(record.get("case_file_id") or ""),
                    capability_gap_type=raw_gap,
                    content_digest=content_digest,
                    governance_decision_id=record.get("governance_decision_id"),
                    routing_outcome="conflict",
                    target_owner=str(binding.get("target_owner") or "engineering_owner"),
                    engineering_task_id=conflict_task_id,
                    engineering_task_status="conflict",
                    packet_id=conflict_pkt_id,
                    packet_digest_value=conflict_pkt_digest,
                    replayed_existing_signed_bytes=False,
                    signed_bytes_sha256=conflict_bytes_sha,
                    reason=conflict_reason,
                    recorded_at=now_iso,
                )
                return {
                    "status": "conflict",
                    "queued": False,
                    "duplicate": False,
                    "replayed_existing_signed_bytes": False,
                    "packet_id": conflict_pkt_id,
                    "packet_digest": conflict_pkt_digest,
                    "signed_bytes_sha256": conflict_bytes_sha,
                    "task_id": conflict_task_id,
                    "receipt": conflict_receipt,
                }

            # Re-validate the caller's request + Governance decision fail-closed BEFORE replaying bytes.
            validation = validate_persona_tool_gap_intake(
                record,
                governance_decision=governance_decision,
                allowed_repos=allowed_repos,
                target_repo=target_repo,
                artifact_scope=artifact_scope,
                engineering_owner=engineering_owner,
                engineering_reviewer=engineering_reviewer,
                capacity_exception_reason=capacity_exception_reason,
                expected_tenant_id=expected_tenant_id,
                expected_persona_id=expected_persona_id,
                now_fn=now_fn,
            )

            receipt_file = inbox / "receipts" / leaf_path.name
            existing_inbox_receipt: dict[str, Any] = _read_json(receipt_file) if receipt_file.is_file() else {}
            existing_proj_raw = existing_inbox_receipt.get("personaToolGapReceipt")
            existing_proj: dict[str, Any] = dict(existing_proj_raw) if isinstance(existing_proj_raw, Mapping) else {}
            already_revoked = bool(
                existing_inbox_receipt.get("revokedBeforeAdmission") is True
                or existing_inbox_receipt.get("personaToolGapRevocation")
            )

            if validation["routing_outcome"] == "revoked":
                return reconcile_persona_tool_gap_revocation(
                    record,
                    repo_root=root,
                    inbox_dir=inbox_dir,
                    key_store=key_store,
                    reason=str(validation.get("reason") or "governance_decision_revoked"),
                    lifecycle_outcome="revoked",
                    now_fn=now_fn,
                )

            if validation["routing_outcome"] in {"expired", "stale"}:
                if already_revoked:
                    return {
                        "status": "revoked",
                        "queued": False,
                        "duplicate": True,
                        "replayed_existing_signed_bytes": True,
                        "signed_packet_bytes": raw_bytes,
                        "signed_bytes_sha256": signed_bytes_sha256,
                        "packet_id": packet_id,
                        "packet_digest": packet_digest(existing_packet),
                        "task_id": existing_proj.get("engineering_task_id"),
                        "receipt": existing_proj,
                    }
                if queue_state in {"pending", "processing", "processed"}:
                    reconciled = reconcile_persona_tool_gap_revocation(
                        record,
                        repo_root=root,
                        inbox_dir=inbox_dir,
                        key_store=key_store,
                        reason=str(validation.get("reason") or "approval_expired_or_stale"),
                        lifecycle_outcome=validation["routing_outcome"],
                        now_fn=now_fn,
                    )
                    return {
                        **reconciled,
                        "status": validation["routing_outcome"],
                        "queued": False,
                        "duplicate": True,
                        "replayed_existing_signed_bytes": True,
                        "signed_packet_bytes": raw_bytes,
                        "signed_bytes_sha256": signed_bytes_sha256,
                        "packet_id": packet_id,
                        "packet_digest": packet_digest(existing_packet),
                    }
                if (
                    queue_state == "failed"
                    and existing_inbox_receipt.get("stoppedBeforeAdmission") is True
                    and existing_proj.get("routing_outcome") == validation["routing_outcome"]
                ):
                    return {
                        "status": validation["routing_outcome"],
                        "queued": False,
                        "duplicate": True,
                        "replayed_existing_signed_bytes": True,
                        "signed_packet_bytes": raw_bytes,
                        "signed_bytes_sha256": signed_bytes_sha256,
                        "packet_id": packet_id,
                        "packet_digest": packet_digest(existing_packet),
                        "task_id": None,
                        "receipt": existing_proj,
                    }
                stale_task_id = None if queue_state == "failed" else (existing_packet.tasks[0].id if existing_packet.tasks else None)
                stale_receipt = project_restricted_engineering_receipt(
                    request_id=request_id,
                    version=version,
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                    work_ref=str(record.get("case_file_id") or ""),
                    capability_gap_type=raw_gap,
                    content_digest=content_digest,
                    governance_decision_id=record.get("governance_decision_id"),
                    routing_outcome=validation["routing_outcome"],
                    target_owner=str(binding.get("target_owner") or ""),
                    engineering_task_id=stale_task_id,
                    engineering_task_status=validation["routing_outcome"],
                    packet_id=packet_id,
                    packet_digest_value=packet_digest(existing_packet),
                    replayed_existing_signed_bytes=True,
                    signed_bytes_sha256=signed_bytes_sha256,
                    reason=validation.get("reason"),
                    recorded_at=now_iso,
                )
                return {
                    "status": validation["routing_outcome"],
                    "queued": False,
                    "duplicate": True,
                    "replayed_existing_signed_bytes": True,
                    "signed_packet_bytes": raw_bytes,
                    "signed_bytes_sha256": signed_bytes_sha256,
                    "packet_id": packet_id,
                    "packet_digest": packet_digest(existing_packet),
                    "task_id": stale_task_id,
                    "receipt": stale_receipt,
                }

            # Any other non-admissible validation result (e.g. rejected: tampered payload,
            # missing/invalid governance_decision, forbidden scope, review independence) MUST fail
            # closed WITHOUT leaking signed_packet_bytes or reporting duplicate_pending!
            if not validation["admissible"]:
                val_cls = validation.get("classification") or {}
                rejected_receipt = project_restricted_engineering_receipt(
                    request_id=request_id,
                    version=version,
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                    work_ref=str(record.get("case_file_id") or ""),
                    capability_gap_type=raw_gap,
                    content_digest=content_digest,
                    governance_decision_id=record.get("governance_decision_id"),
                    routing_outcome=validation["routing_outcome"],
                    target_owner=str(val_cls.get("target_owner") or binding.get("target_owner") or "unknown_owner"),
                    engineering_task_id=None,
                    engineering_task_status=None,
                    packet_id=None,
                    packet_digest_value=None,
                    replayed_existing_signed_bytes=False,
                    signed_bytes_sha256=None,
                    reason=validation.get("reason"),
                    persona_summary=val_cls.get("persona_summary")
                    if validation["routing_outcome"] == "routed_to_existing_owner"
                    else None,
                    recorded_at=now_iso,
                )
                return {
                    "status": validation["routing_outcome"],
                    "queued": False,
                    "duplicate": False,
                    "replayed_existing_signed_bytes": False,
                    "errors": list(validation.get("errors") or []),
                    "packet_id": None,
                    "task_id": None,
                    "receipt": rejected_receipt,
                }

            # Check if existing inbox receipt already marked this leaf stopped before admission
            # (revoked, expired, or stale) or revoked after admission.
            if (
                existing_inbox_receipt.get("revokedBeforeAdmission") is True
                or existing_inbox_receipt.get("stoppedBeforeAdmission") is True
            ):
                stopped_outcome = (
                    "revoked"
                    if existing_inbox_receipt.get("revokedBeforeAdmission") is True
                    else str(
                        existing_inbox_receipt.get("stoppedOutcome")
                        or existing_proj.get("routing_outcome")
                        or "revoked"
                    ).strip().lower()
                )
                if stopped_outcome not in {"revoked", "expired", "stale"}:
                    stopped_outcome = "revoked"
                if not existing_proj:
                    existing_proj = project_restricted_engineering_receipt(
                        request_id=request_id,
                        version=version,
                        tenant_id=tenant_id,
                        persona_id=persona_id,
                        work_ref=str(record.get("case_file_id") or ""),
                        capability_gap_type=raw_gap,
                        content_digest=content_digest,
                        governance_decision_id=binding.get("governance_decision_id"),
                        routing_outcome=stopped_outcome,
                        target_owner=str(binding.get("target_owner") or ""),
                        engineering_task_id=None,
                        engineering_task_status=f"{stopped_outcome}_before_admission"
                        if stopped_outcome != "revoked"
                        else "stopped_before_admission",
                        packet_id=packet_id,
                        packet_digest_value=packet_digest(existing_packet),
                        replayed_existing_signed_bytes=True,
                        signed_bytes_sha256=signed_bytes_sha256,
                        reason=str(existing_inbox_receipt.get("reason") or f"stopped_before_admission:{stopped_outcome}"),
                        recorded_at=now_iso,
                    )
                return {
                    "status": stopped_outcome,
                    "queued": False,
                    "duplicate": True,
                    "replayed_existing_signed_bytes": True,
                    "signed_packet_bytes": raw_bytes,
                    "signed_bytes_sha256": signed_bytes_sha256,
                    "packet_id": packet_id,
                    "packet_digest": packet_digest(existing_packet),
                    "task_id": None,
                    "receipt": existing_proj,
                }

            if existing_inbox_receipt.get("personaToolGapRevocation"):
                rev_task_id = existing_packet.tasks[0].id if existing_packet.tasks else None
                return {
                    "status": "revoked",
                    "queued": False,
                    "duplicate": True,
                    "replayed_existing_signed_bytes": True,
                    "signed_packet_bytes": raw_bytes,
                    "signed_bytes_sha256": signed_bytes_sha256,
                    "packet_id": packet_id,
                    "packet_digest": packet_digest(existing_packet),
                    "task_id": rev_task_id,
                    "receipt": existing_proj,
                }

            # Failed inbox leaf without pre-admission stop marker MUST NOT report pending_engineering_pickup!
            task_id = existing_packet.tasks[0].id if existing_packet.tasks else None
            if queue_state == "failed":
                existing_outcome = str(existing_proj.get("routing_outcome") or "").strip().lower()
                if existing_outcome in {"revoked", "expired", "stale"}:
                    return {
                        "status": existing_outcome,
                        "queued": False,
                        "duplicate": True,
                        "replayed_existing_signed_bytes": True,
                        "signed_packet_bytes": raw_bytes,
                        "signed_bytes_sha256": signed_bytes_sha256,
                        "emitted_at": existing_packet.emitted_at,
                        "packet_id": packet_id,
                        "packet_digest": packet_digest(existing_packet),
                        "task_id": None,
                        "receipt": existing_proj,
                    }
                fail_reason = str(
                    existing_proj.get("reason")
                    or existing_inbox_receipt.get("error")
                    or existing_inbox_receipt.get("reason")
                    or "duplicate_replayed_failed_packet"
                )
                failed_receipt = project_restricted_engineering_receipt(
                    request_id=request_id,
                    version=version,
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                    work_ref=str(record.get("case_file_id") or ""),
                    capability_gap_type=raw_gap,
                    content_digest=content_digest,
                    governance_decision_id=binding.get("governance_decision_id"),
                    routing_outcome="rejected",
                    target_owner=str(binding.get("target_owner") or ""),
                    engineering_task_id=task_id,
                    engineering_task_status="failed",
                    packet_id=packet_id,
                    packet_digest_value=packet_digest(existing_packet),
                    reused_existing_task=False,
                    replayed_existing_signed_bytes=True,
                    signed_bytes_sha256=signed_bytes_sha256,
                    reason=fail_reason,
                    recorded_at=now_iso,
                )
                return {
                    "status": "duplicate_failed",
                    "queued": False,
                    "duplicate": True,
                    "replayed_existing_signed_bytes": True,
                    "signed_packet_bytes": raw_bytes,
                    "signed_bytes_sha256": signed_bytes_sha256,
                    "emitted_at": existing_packet.emitted_at,
                    "packet_id": packet_id,
                    "packet_digest": packet_digest(existing_packet),
                    "task_id": task_id,
                    "receipt": failed_receipt,
                }

            # Exact matching retry (processed / processing / pending): replay the EXACT first-signed bytes without re-signing!
            outcome = "admitted_engineering_task" if queue_state == "processed" else "pending_engineering_pickup"
            task_status = "todo" if queue_state == "processed" else queue_state
            replay_receipt = project_restricted_engineering_receipt(
                request_id=request_id,
                version=version,
                tenant_id=tenant_id,
                persona_id=persona_id,
                work_ref=str(record.get("case_file_id") or ""),
                capability_gap_type=raw_gap,
                content_digest=content_digest,
                governance_decision_id=binding.get("governance_decision_id"),
                routing_outcome=outcome,
                target_owner=str(binding.get("target_owner") or ""),
                engineering_task_id=task_id,
                engineering_task_status=task_status,
                packet_id=packet_id,
                packet_digest_value=packet_digest(existing_packet),
                reused_existing_task=True,
                replayed_existing_signed_bytes=True,
                signed_bytes_sha256=signed_bytes_sha256,
                reason=f"duplicate_replayed_existing_signed_bytes:{queue_state}",
                recorded_at=now_iso,
            )
            return {
                "status": f"duplicate_{queue_state}",
                "queued": False,
                "duplicate": True,
                "replayed_existing_signed_bytes": True,
                "signed_packet_bytes": raw_bytes,
                "signed_bytes_sha256": signed_bytes_sha256,
                "emitted_at": existing_packet.emitted_at,
                "packet_id": packet_id,
                "packet_digest": packet_digest(existing_packet),
                "task_id": task_id,
                "receipt": replay_receipt,
            }

    # 2. Full classification and fail-closed validation.
    validation = validate_persona_tool_gap_intake(
        record,
        governance_decision=governance_decision,
        allowed_repos=allowed_repos,
        target_repo=target_repo,
        artifact_scope=artifact_scope,
        engineering_owner=engineering_owner,
        engineering_reviewer=engineering_reviewer,
        capacity_exception_reason=capacity_exception_reason,
        expected_tenant_id=expected_tenant_id,
        expected_persona_id=expected_persona_id,
        now_fn=now_fn,
    )
    classification = validation.get("classification") or {}
    target_owner = str(classification.get("target_owner") or "unknown_owner")
    if not validation["admissible"]:
        if validation["routing_outcome"] == "revoked":
            return reconcile_persona_tool_gap_revocation(
                record,
                repo_root=root,
                inbox_dir=inbox_dir,
                key_store=key_store,
                reason=str(validation.get("reason") or "governance_decision_revoked"),
                now_fn=now_fn,
            )
        receipt = project_restricted_engineering_receipt(
            request_id=request_id,
            version=version,
            tenant_id=tenant_id,
            persona_id=persona_id,
            work_ref=str(record.get("case_file_id") or ""),
            capability_gap_type=raw_gap,
            content_digest=content_digest,
            governance_decision_id=record.get("governance_decision_id"),
            routing_outcome=validation["routing_outcome"],
            target_owner=target_owner,
            engineering_task_id=None,
            engineering_task_status=None,
            reason=validation.get("reason"),
            persona_summary=classification.get("persona_summary")
            if validation["routing_outcome"] == "routed_to_existing_owner"
            else None,
            recorded_at=now_iso,
        )
        return {
            "status": validation["routing_outcome"],
            "queued": False,
            "duplicate": False,
            "replayed_existing_signed_bytes": False,
            "errors": list(validation.get("errors") or []),
            "packet_id": None,
            "task_id": None,
            "receipt": receipt,
        }

    # 3. Prior matching task and active-task overlap search BEFORE creating any task.
    prior = find_prior_matching_tasks(
        record,
        repo_root=root,
        inbox_dir=inbox_dir,
        existing_capability_inventory=existing_capability_inventory,
    )
    if prior["match"] == "conflict":
        conflict_receipt = project_restricted_engineering_receipt(
            request_id=request_id,
            version=version,
            tenant_id=tenant_id,
            persona_id=persona_id,
            work_ref=str(record.get("case_file_id") or ""),
            capability_gap_type=raw_gap,
            content_digest=content_digest,
            governance_decision_id=validation["governance_decision_id"],
            routing_outcome="conflict",
            target_owner=target_owner,
            engineering_task_id=prior.get("task_id"),
            engineering_task_status="conflict",
            reason=prior["reason"],
            recorded_at=now_iso,
        )
        return {
            "status": "conflict",
            "queued": False,
            "duplicate": False,
            "replayed_existing_signed_bytes": False,
            "packet_id": None,
            "task_id": prior.get("task_id"),
            "receipt": conflict_receipt,
        }
    if prior["match"] in {"exact_reuse", "active_overlap"}:
        reused_receipt = project_restricted_engineering_receipt(
            request_id=request_id,
            version=version,
            tenant_id=tenant_id,
            persona_id=persona_id,
            work_ref=str(record.get("case_file_id") or ""),
            capability_gap_type=raw_gap,
            content_digest=content_digest,
            governance_decision_id=validation["governance_decision_id"],
            routing_outcome="reused_existing_task",
            target_owner=target_owner,
            engineering_task_id=prior.get("task_id"),
            engineering_task_status=prior.get("task_status") or "todo",
            packet_id=prior.get("packet_id") or None,
            packet_digest_value=prior.get("packet_digest") or None,
            reused_existing_task=True,
            replayed_existing_signed_bytes=False,
            reason=prior["reason"],
            recorded_at=now_iso,
        )
        return {
            "status": "reused_existing_task",
            "queued": False,
            "duplicate": prior["match"] == "exact_reuse",
            "reused_existing_task": True,
            "replayed_existing_signed_bytes": False,
            "packet_id": prior.get("packet_id") or None,
            "task_id": prior.get("task_id"),
            "receipt": reused_receipt,
        }

    # 3.5 Enforce DEV-A inbox retention/cleanup caps and pending queue cap before queuing.
    prune_stats = prune_persona_tool_gap_inbox(
        root,
        inbox_dir=inbox_dir,
        max_retained_terminal=max_retained_terminal,
        max_retained_receipts=max_retained_receipts,
        now_fn=now_fn,
    )
    if prune_stats["pending_packets"] >= max(1, int(max_pending_packets)):
        cap_receipt = project_restricted_engineering_receipt(
            request_id=request_id,
            version=version,
            tenant_id=tenant_id,
            persona_id=persona_id,
            work_ref=str(record.get("case_file_id") or ""),
            capability_gap_type=raw_gap,
            content_digest=content_digest,
            governance_decision_id=validation["governance_decision_id"],
            routing_outcome="rejected",
            target_owner=target_owner,
            engineering_task_id=None,
            engineering_task_status=None,
            reason="dev_bridge_pending_inbox_cap_reached",
            recorded_at=now_iso,
        )
        return {
            "status": "inbox_cap_reached",
            "queued": False,
            "duplicate": False,
            "replayed_existing_signed_bytes": False,
            "packet_id": None,
            "task_id": None,
            "prune_stats": prune_stats,
            "receipt": cap_receipt,
        }

    # 4. Build, sign with Ed25519, and queue into existing Development Bridge inbox.
    unsigned = build_persona_tool_gap_packet(
        record,
        validation=validation,
        engineering_owner=engineering_owner,
        engineering_reviewer=engineering_reviewer,
        emitted_at=now_iso,
        allowed_repos=allowed_repos,
        now_fn=now_fn,
    )
    signed = sign_packet(unsigned, key_id=key_id, key_store=key_store)
    queue_res = queue_task_packet(
        signed,
        repo_root=str(root),
        inbox_dir=inbox_dir,
        key_store=key_store,
        source="persona_tool_gap_intake",
    )
    queued_path = Path(queue_res["path"]) if queue_res.get("path") else None
    raw_bytes = queued_path.read_bytes() if queued_path and queued_path.is_file() else b""
    signed_bytes_sha256 = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else None
    pkt_digest = packet_digest(signed)
    task_id = signed.tasks[0].id

    receipt = project_restricted_engineering_receipt(
        request_id=request_id,
        version=version,
        tenant_id=tenant_id,
        persona_id=persona_id,
        work_ref=str(record.get("case_file_id") or ""),
        capability_gap_type=raw_gap,
        content_digest=content_digest,
        governance_decision_id=validation["governance_decision_id"],
        routing_outcome="pending_engineering_pickup",
        target_owner=target_owner,
        engineering_task_id=task_id,
        engineering_task_status="queued",
        packet_id=signed.packet_id,
        packet_digest_value=pkt_digest,
        reused_existing_task=False,
        replayed_existing_signed_bytes=False,
        signed_bytes_sha256=signed_bytes_sha256,
        reason="queued_for_supervisor_pickup",
        recorded_at=now_iso,
    )
    return {
        "status": queue_res.get("status", "queued"),
        "queued": bool(queue_res.get("queued")),
        "duplicate": False,
        "replayed_existing_signed_bytes": False,
        "signed_packet_bytes": raw_bytes,
        "signed_bytes_sha256": signed_bytes_sha256,
        "emitted_at": signed.emitted_at,
        "packet_id": signed.packet_id,
        "packet_digest": pkt_digest,
        "task_id": task_id,
        "queue_receipt": queue_res,
        "receipt": receipt,
    }


def read_scoped_persona_tool_gap_receipt(
    *,
    tenant_id: str,
    persona_id: str,
    request_id: str,
    version: int = 1,
    repo_root: str | Path,
    inbox_dir: str | None = None,
) -> dict[str, Any] | None:
    """Read back a requester-scoped, sanitized receipt from durable inbox receipts + TaskStore."""
    clean_tenant = str(tenant_id or "").strip()
    clean_persona = str(persona_id or "").strip()
    clean_req = str(request_id or "").strip()
    if not clean_tenant or not clean_persona or not clean_req:
        return None
    root = _repo_root(str(repo_root))
    inbox = _inbox_root(str(root), inbox_dir)
    packet_id = deterministic_tool_gap_packet_id(clean_req, int(version))
    safe_name = f"{_safe_packet_id(packet_id)}.json"

    receipt_path = inbox / "receipts" / safe_name
    projected: dict[str, Any] | None = None
    if receipt_path.is_file():
        try:
            raw = _read_json(receipt_path)
        except Exception:
            raw = {}
        candidate = raw.get("personaToolGapReceipt")
        if isinstance(candidate, Mapping):
            if (
                str(candidate.get("tenant_id") or "") == clean_tenant
                and str(candidate.get("persona_id") or "") == clean_persona
                and str(candidate.get("request_id") or "") == clean_req
            ):
                projected = dict(candidate)

    # If still queued in pending/ (before supervisor drain) or failed without a receipt file, project from exact leaf.
    if projected is None:
        for state_dir, default_outcome, default_status, default_reason in (
            ("pending", "pending_engineering_pickup", "queued", "pending_supervisor_pickup"),
            ("failed", "rejected", "failed", "inbox_packet_failed"),
        ):
            leaf_path = inbox / state_dir / safe_name
            if not leaf_path.is_file():
                continue
            try:
                raw_bytes = leaf_path.read_bytes()
                pkt = packet_from_payload(json.loads(raw_bytes.decode("utf-8")))
                binding = _intake_binding_from_packet(pkt) or {}
                if (
                    str(binding.get("tenant_id") or "") == clean_tenant
                    and str(binding.get("persona_id") or "") == clean_persona
                    and str(binding.get("request_id") or "") == clean_req
                ):
                    projected = project_restricted_engineering_receipt(
                        request_id=clean_req,
                        version=int(binding.get("version") or version),
                        tenant_id=clean_tenant,
                        persona_id=clean_persona,
                        work_ref=str(binding.get("work_ref") or ""),
                        capability_gap_type=str(binding.get("capability_gap_type") or ""),
                        content_digest=str(binding.get("content_digest") or ""),
                        governance_decision_id=binding.get("governance_decision_id"),
                        routing_outcome=default_outcome,
                        target_owner=str(binding.get("target_owner") or ""),
                        engineering_task_id=pkt.tasks[0].id if pkt.tasks else None,
                        engineering_task_status=default_status,
                        packet_id=pkt.packet_id,
                        packet_digest_value=packet_digest(pkt),
                        signed_bytes_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                        reason=default_reason,
                        recorded_at=pkt.emitted_at,
                    )
                    break
            except Exception:
                return None

    if projected is None:
        return None

    # Enrich engineering_task_status from canonical TaskStore without regressing terminal/rejected states!
    task_id = projected.get("engineering_task_id")
    if task_id and projected.get("routing_outcome") not in {"revoked", "expired", "stale", "conflict", "rejected"}:
        state = _task_store_state(root)
        active = next(
            (t for t in (state.get("tasks") or []) if isinstance(t, Mapping) and str(t.get("id") or "") == task_id),
            None,
        )
        if active is not None:
            projected["engineering_task_status"] = str(active.get("status") or "todo")
        else:
            archived = next(
                (t for t in _load_archived_tasks(root) if str(t.get("id") or "") == task_id),
                None,
            )
            if archived is not None:
                projected["engineering_task_status"] = str(archived.get("status") or "done")

    return projected


def sync_restricted_receipt_to_owner(
    request_owner: Any,
    receipt: Mapping[str, Any],
    *,
    actor_id: str = "supervisor-dev-bridge",
) -> dict[str, Any] | None:
    """Write back a restricted summary/lifecycle update to the existing Persona request owner.

    Never mutates Persona tool profiles (`profile_changed=False`) and never regresses a
    `revoked` or `expired` request back to an active engineering state.
    """
    request_id = str(receipt.get("request_id") or "").strip()
    tenant_id = str(receipt.get("tenant_id") or "").strip()
    persona_id = str(receipt.get("persona_id") or "").strip()
    if not request_id or not tenant_id or not persona_id:
        return None
    try:
        current = request_owner.get(persona_id=persona_id, tenant_id=tenant_id, request_id=request_id)
    except Exception:
        return None
    if str(current.get("content_digest") or "") != str(receipt.get("content_digest") or ""):
        return None

    cur_status = str(current.get("status") or "").strip().lower()
    outcome = str(receipt.get("routing_outcome") or "").strip().lower()
    if cur_status in TERMINAL_REQUEST_STATES and outcome not in {"revoked", "expired"}:
        # Preserve terminal lifecycle states (declined/rejected/revoked/expired) fail-closed!
        return current

    target_status = cur_status
    if outcome == "revoked":
        target_status = "revoked"
    elif outcome == "expired":
        target_status = "expired"
    elif outcome in {"admitted_engineering_task", "reused_existing_task", "pending_engineering_pickup"}:
        target_status = "approved"

    task_ref = receipt.get("engineering_task_id")
    summary_parts = [str(receipt.get("persona_summary") or "")]
    if task_ref and f"task={task_ref}" not in summary_parts[0]:
        summary_parts.append(f"[engineering_outcome={outcome} task={task_ref}]")
    persona_summary = " ".join(p for p in summary_parts if p).strip()[:400]

    return request_owner.record_apply_transition(
        request_id=request_id,
        status=target_status,
        actor_id=actor_id,
        profile_changed=False,
        persona_summary=persona_summary,
    )
