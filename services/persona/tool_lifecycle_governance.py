"""Governed Persona tool lifecycle management: retain, deprioritise, disable/revoke, replace & new-connector intake (P3-C).

Reuses the sole Persona write owner (``PersistentPersonaOwner`` via atomic ``try_metadata_cas``),
P1-A ``PersistentToolCapabilityRequestOwner``, P1-B ``PersistentToolProfileRevisionOwner``,
P3-A ``PersistentToolMeasurementOwner``, P3-B ``run_authorized_tool_canary_comparison``,
and existing Governance canonical readback.

Zero new storage tables, files, queues, dispatchers, schedulers, catalogs, or recurring jobs
are created. All recommendation records stay strictly bounded inside ``metadata.tool_profile_state``
under ``MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA = 50``.
"""
from __future__ import annotations

import argparse
import copy
import functools
import hashlib
import json
import os
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrllibRequest, urlopen

from pydantic import BaseModel, ConfigDict, Field

if __name__ == "__main__":
    _repo_root = str(Path(__file__).resolve().parents[2])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from integrations.openclaw.persona_agent_sync import (
    PERSONA_AGENT_TOOL_PROFILE,
    is_forbidden_persona_tool,
)
from services.persona.tool_capability_requests import TERMINAL_REQUEST_STATES
from services.persona.tool_experience import (
    MAX_CANARY_REPEATS,
    ToolExperienceError,
    _SIMULATION_PRODUCER_TOKENS,
    _is_simulated_receipt,
    run_authorized_tool_canary_comparison,
)
from services.persona.tool_profile_revisions import (
    MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA,
    PROFILE_STATE_KEY,
    PersistentToolProfileRevisionOwner,
    ToolProfileRevisionError,
    _active_non_revoked_grants,
    _extract_tool_pins_from_grant_scope,
    _find_revision,
    _is_evictable_recommendation,
    _is_revision_gateway_verified,
    _parse_iso_aware,
    _prune_bounded_state,
    _revision_was_effective,
)
from services.persona.tool_usage_measurements import (
    FAILURE_OUTCOME_CATEGORIES,
    TOOL_MEASUREMENTS_METADATA_KEY,
    _OUTCOME_PRECEDENCE,
    _recompute_work_summary,
)

TOOL_LIFECYCLE_RECOMMENDATION_SCHEMA_VERSION = "persona_tool_lifecycle_recommendation.v1"
TOOL_REPLACEMENT_CANARY_SCHEMA_VERSION = "persona_tool_replacement_canary.v1"
TOOL_LIFECYCLE_PROBE_SCHEMA_VERSION = "p3c_tool_lifecycle_probe.v1"

LIFECYCLE_ACTIONS = frozenset({
    "retain",
    "deprioritise",
    "disable",
    "revoke",
    "replace",
    "propose_new_tool",
})
_ACTION_ALIASES = {
    "de-prioritise": "deprioritise",
    "de-prioritize": "deprioritise",
    "deprioritize": "deprioritise",
    "propose_new_connector": "propose_new_tool",
    "propose-new-tool": "propose_new_tool",
}
_FORBIDDEN_EVIDENCE_REF_PREFIXES = ("shell:", "exec:", "secret:", "order:", "capital:", "runtime_binding:")
_TYPED_EVIDENCE_REF_PREFIXES: tuple[tuple[str, str], ...] = (
    ("work_ref", "work_ref:"),
    ("source_event_id", "source_event_id:"),
    ("attempt_id", "attempt_id:"),
    ("persona_memory", "persona_memory:"),
)


def _parse_evidence_ref(ref: str) -> tuple[str | None, str]:
    """Parse at most one known typed evidence prefix, keeping raw and typed refs separated."""
    for ref_kind, prefix in _TYPED_EVIDENCE_REF_PREFIXES:
        if ref.startswith(prefix):
            return ref_kind, ref[len(prefix):]
    return None, ref
MAX_EVIDENCE_REFS = 16
MAX_ALTERNATIVES = 10
MAX_AFFECTED_WORKFLOWS = 10
MAX_CANARY_REASON_ITEMS = 16
MAX_CANARY_REASON_LENGTH = 120
MAX_CANARY_SUMMARY_BYTES = 4096
MAX_IDEMPOTENCY_KEY_LENGTH = 200
MAX_DECISION_RATIONALE_LENGTH = 1000
MIN_WORKS_FOR_LIFECYCLE_RECOMMENDATION = 2
DISABLE_FAILURE_RATE_THRESHOLD = 0.75
DEPRIORITISE_FAILURE_RATE_THRESHOLD = 0.34
MAX_AUTO_RECOMMENDATIONS_PER_EVAL = 10
_TERMINAL_RECOMMENDATION_STATUSES = frozenset({
    "executed",
    "replaced",
    "revoked",
    "rejected",
    "expired",
    "retained",
    "deprioritised",
})
_PRODUCER_NONBLOCKING_REASONS = frozenset({
    "persona_not_found",
    "persona_not_active",
    "consultation_or_non_trading_persona_forbidden",
    "research_readonly_persona_forbidden",
    "persona_not_enrolled_for_daily_execution",
    "tool_lifecycle_apply_disabled",
    "measurement_owner_unconfigured",
    "stale_profile_revision",
    "concurrent_lifecycle_update",
    "lifecycle_recommendation_capacity_exhausted",
})


def _is_unknown_tool_version(version: Any) -> bool:
    clean = str(version or "").strip()
    return not clean or clean.lower() == "unknown"


def _normalize_tool_version_sentinel(version: Any) -> str:
    clean = str(version or "").strip()
    if not clean or clean.lower() == "unknown":
        return "unknown"
    return clean


def tool_lifecycle_apply_enabled() -> bool:
    """Emergency rollback switch: disabling stops applying new lifecycle recommendations while preserving reads/revokes."""
    raw = os.getenv("PANTHEON_TOOL_LIFECYCLE_APPLY_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _utc_now(now_fn: Callable[[], datetime] | None = None) -> str:
    dt = (now_fn or (lambda: datetime.now(timezone.utc)))()
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_digest(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def normalize_lifecycle_action(raw: str) -> str:
    clean = str(raw or "").strip().lower()
    clean = _ACTION_ALIASES.get(clean, clean)
    if clean not in LIFECYCLE_ACTIONS:
        raise ToolLifecycleError(
            "invalid_lifecycle_action",
            422,
            f"action must be one of {sorted(LIFECYCLE_ACTIONS)}",
        )
    return clean


class ToolLifecycleError(ValueError):
    """Fail-closed domain error with HTTP status and machine-readable reason."""

    def __init__(
        self,
        reason: str,
        status_code: int = 422,
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.status_code = status_code
        self.detail = detail or reason
        self.extra = dict(extra or {})


# ---------------------------------------------------------------------------
# Replacement Comparison, Bounded Approved Connector Canary & Fallback Selector
# ---------------------------------------------------------------------------

def compare_tool_versions_for_replacement(
    *,
    current_pin: Mapping[str, Any],
    candidate_pin: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare pinned current vs candidate tool identity, schema, data scope, side effects, and egress.

    Any change to permissions, data classes, egress endpoints, or read/write side effects
    forces ``requires_p1_re_review=True`` so replacement cannot bypass P1 Governance review.
    """
    cur_tool = str(current_pin.get("tool_id") or "").strip()
    cur_ver = str(current_pin.get("tool_version") or "").strip()
    cur_schema = str(current_pin.get("schema_digest") or "").strip()
    cur_server = str(current_pin.get("server_id") or "").strip()

    cand_tool = str(candidate_pin.get("tool_id") or "").strip()
    cand_ver = str(candidate_pin.get("tool_version") or "").strip()
    cand_schema = str(candidate_pin.get("schema_digest") or "").strip()
    cand_server = str(candidate_pin.get("server_id") or "").strip()

    if not cur_tool or not cand_tool:
        raise ToolLifecycleError("tool_identity_required", 422, "current and candidate tool_id are required")
    if is_forbidden_persona_tool(cand_tool) or is_forbidden_persona_tool(cur_tool):
        raise ToolLifecycleError("forbidden_capability_surface", 422, "forbidden tool cannot participate in replacement")
    for label, val in (
        ("current.tool_version", cur_ver),
        ("current.schema_digest", cur_schema),
        ("current.server_id", cur_server),
        ("candidate.tool_version", cand_ver),
        ("candidate.schema_digest", cand_schema),
        ("candidate.server_id", cand_server),
    ):
        if not val or val.lower() == "unknown":
            raise ToolLifecycleError("pin_identity_unknown", 422, f"{label} is required and cannot be unknown")
    if cur_tool == cand_tool and cur_ver == cand_ver and cur_schema == cand_schema:
        raise ToolLifecycleError("replacement_identical_to_current", 422, "candidate must differ from current version")

    cur_data = {str(d).strip() for d in (current_pin.get("data_classes") or []) if str(d).strip()}
    cand_data = {str(d).strip() for d in (candidate_pin.get("data_classes") or []) if str(d).strip()}
    cur_rw = str(current_pin.get("read_write_behavior") or "read_only").strip()
    cand_rw = str(candidate_pin.get("read_write_behavior") or "read_only").strip()
    cur_egress = {str(e).strip() for e in (current_pin.get("egress_endpoints") or []) if str(e).strip()}
    cand_egress = {str(e).strip() for e in (candidate_pin.get("egress_endpoints") or []) if str(e).strip()}
    cur_perms = {str(p).strip() for p in (current_pin.get("required_permissions") or []) if str(p).strip()}
    cand_perms = {str(p).strip() for p in (candidate_pin.get("required_permissions") or []) if str(p).strip()}

    schema_changed = cur_schema != cand_schema
    data_classes_widened = bool(cand_data - cur_data)
    side_effects_changed = cand_rw != cur_rw
    egress_changed = bool(cand_egress - cur_egress)
    permissions_changed = bool(cand_perms - cur_perms)

    re_review_reasons: list[str] = []
    if permissions_changed:
        re_review_reasons.append("permissions_changed")
    if data_classes_widened:
        re_review_reasons.append("data_classes_widened")
    if egress_changed:
        re_review_reasons.append("egress_endpoints_changed")
    if side_effects_changed:
        re_review_reasons.append("side_effects_changed")

    return {
        "current": {
            "tool_id": cur_tool,
            "tool_version": cur_ver,
            "schema_digest": cur_schema,
            "server_id": cur_server,
            "data_classes": sorted(cur_data),
            "read_write_behavior": cur_rw,
            "egress_endpoints": sorted(cur_egress),
        },
        "candidate": {
            "tool_id": cand_tool,
            "tool_version": cand_ver,
            "schema_digest": cand_schema,
            "server_id": cand_server,
            "data_classes": sorted(cand_data),
            "read_write_behavior": cand_rw,
            "egress_endpoints": sorted(cand_egress),
        },
        "schema_changed": schema_changed,
        "permissions_changed": permissions_changed,
        "data_classes_widened": data_classes_widened,
        "egress_changed": egress_changed,
        "side_effects_changed": side_effects_changed,
        "requires_p1_re_review": bool(re_review_reasons),
        "re_review_reasons": re_review_reasons,
    }


def run_replacement_canary_comparison(
    *,
    persona_id: str,
    tenant_id: str,
    capability_snapshot: Mapping[str, Any] | None,
    current_pin: Mapping[str, Any],
    candidate_pin: Mapping[str, Any],
    frozen_input: Mapping[str, Any],
    invoke_current: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
    invoke_candidate: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
    repeats: int = 3,
    deny_all_mode: bool = False,
    p1_re_review_approved_decision_id: str | None = None,
) -> dict[str, Any]:
    """Run bounded side-by-side approved connector canary comparing current vs candidate on identical frozen input.

    Reuses P3-B ``run_authorized_tool_canary_comparison`` for latency/owner-metered cost measurement,
    verifies replay determinism, and marks failing candidates ``blocked`` or widening candidates ``pending_p1_review``.
    """
    if deny_all_mode:
        raise ToolLifecycleError("deny_all_replay_cannot_invoke_tools", 403, "Deny-all mode must never call tools")
    diff = compare_tool_versions_for_replacement(current_pin=current_pin, candidate_pin=candidate_pin)
    cur_tool = diff["current"]["tool_id"]
    cand_tool = diff["candidate"]["tool_id"]

    # Capture output digests to verify replay consistency across bounded repeats.
    cur_output_digests: list[str] = []
    cand_output_digests: list[str] = []
    cur_missing_receipt = 0
    cand_missing_receipt = 0

    def _wrapped_current(tool_id: str, inp: Mapping[str, Any]) -> Mapping[str, Any]:
        nonlocal cur_missing_receipt
        res = invoke_current(tool_id, inp)
        if isinstance(res, Mapping):
            if not (res.get("receipt_ref") or res.get("work_ref") or res.get("artifact_id")):
                cur_missing_receipt += 1
            replay_val = res.get("replay_digest") or res.get("output_digest")
            if replay_val:
                cur_output_digests.append(str(replay_val))
        return res

    def _wrapped_candidate(tool_id: str, inp: Mapping[str, Any]) -> Mapping[str, Any]:
        nonlocal cand_missing_receipt
        res = invoke_candidate(tool_id, inp)
        if isinstance(res, Mapping):
            if not (res.get("receipt_ref") or res.get("work_ref") or res.get("artifact_id")):
                cand_missing_receipt += 1
            replay_val = res.get("replay_digest") or res.get("output_digest")
            if replay_val:
                cand_output_digests.append(str(replay_val))
        return res

    n_runs = max(2, min(int(repeats), MAX_CANARY_REPEATS))
    try:
        current_arm = run_authorized_tool_canary_comparison(
            persona_id=persona_id,
            tenant_id=tenant_id,
            capability_snapshot=capability_snapshot,
            tool_id=cur_tool,
            frozen_input=frozen_input,
            invoke_tool=_wrapped_current,
            repeats=n_runs,
            deny_all_mode=False,
        )
        candidate_arm = run_authorized_tool_canary_comparison(
            persona_id=persona_id,
            tenant_id=tenant_id,
            capability_snapshot=capability_snapshot,
            tool_id=cand_tool,
            frozen_input=frozen_input,
            invoke_tool=_wrapped_candidate,
            repeats=n_runs,
            deny_all_mode=False,
        )
    except ToolExperienceError as exc:
        raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail) from exc

    cand_replay_consistent = len(set(cand_output_digests)) <= 1 if cand_output_digests else True
    cur_replay_consistent = len(set(cur_output_digests)) <= 1 if cur_output_digests else True

    block_reasons: list[str] = []
    if candidate_arm["failure_count"] > 0:
        block_reasons.append("candidate_canary_failures")
    if not cand_replay_consistent:
        block_reasons.append("candidate_replay_nondeterministic")
    if cand_missing_receipt > 0:
        block_reasons.append("candidate_missing_owner_receipt")

    if block_reasons:
        verdict_status = "blocked"
        eligible_for_cutover = False
    elif diff["requires_p1_re_review"] and not str(p1_re_review_approved_decision_id or "").strip():
        verdict_status = "pending_p1_review"
        eligible_for_cutover = False
    else:
        verdict_status = "canary_passed"
        eligible_for_cutover = True

    result: dict[str, Any] = {
        "schema_version": TOOL_REPLACEMENT_CANARY_SCHEMA_VERSION,
        "persona_id": persona_id,
        "tenant_id": tenant_id,
        "input_digest": current_arm["input_digest"],
        "repeats": n_runs,
        "diff": diff,
        "current_arm": current_arm,
        "candidate_arm": candidate_arm,
        "replay_consistency": {
            "current_consistent": cur_replay_consistent,
            "candidate_consistent": cand_replay_consistent,
            "current_digest": cur_output_digests[0] if cur_output_digests else None,
            "candidate_digest": cand_output_digests[0] if cand_output_digests else None,
        },
        "status": verdict_status,
        "eligible_for_cutover": eligible_for_cutover,
        "block_reasons": block_reasons,
        "requires_p1_re_review": diff["requires_p1_re_review"],
        "re_review_reasons": diff["re_review_reasons"],
    }
    result["canary_digest"] = "sha256:" + _canonical_digest({
        "input_digest": result["input_digest"],
        "current": diff["current"],
        "candidate": diff["candidate"],
        "status": verdict_status,
        "candidate_failures": candidate_arm["failure_count"],
        "candidate_replay_consistent": cand_replay_consistent,
    })
    return result


def select_approved_fallback_tool(
    *,
    candidates: Sequence[str],
    capability_snapshot: Mapping[str, Any] | None,
    revoked_tools: Sequence[str] = (),
    blocked_tools: Sequence[str] = (),
    run_purpose: str = "daily_cycle",
    required_data_classes: Sequence[str] = (),
) -> dict[str, Any]:
    """Automatic fallback selector: ONLY picks a still-approved, non-revoked, non-blocked tool applicable to current work."""
    if not isinstance(capability_snapshot, Mapping):
        return {"fallback_tool": None, "reason": "capability_snapshot_missing", "rejected_candidates": []}
    if capability_snapshot.get("kill_switch_active") is True:
        return {"fallback_tool": None, "reason": "capability_grant_kill_switch", "rejected_candidates": []}
    eff_tools = {str(t).strip() for t in (capability_snapshot.get("effective_tools") or []) if str(t).strip()}
    snap_revoked = {str(t).strip() for t in (capability_snapshot.get("revoked_tools") or []) if str(t).strip()}
    revoked_set = snap_revoked | {str(t).strip() for t in revoked_tools if str(t).strip()}
    blocked_set = {str(t).strip() for t in blocked_tools if str(t).strip()}
    active_grants = (
        capability_snapshot.get("active_grants")
        if isinstance(capability_snapshot.get("active_grants"), Mapping)
        else {}
    )
    req_dc = {str(d).strip() for d in required_data_classes if str(d).strip()}
    rejected: list[dict[str, str]] = []

    for raw in candidates:
        tool = str(raw or "").strip()
        if not tool:
            continue
        if is_forbidden_persona_tool(tool):
            rejected.append({"tool_id": tool, "reason": "forbidden_capability_surface"})
            continue
        if tool in revoked_set:
            rejected.append({"tool_id": tool, "reason": "tool_revoked"})
            continue
        if tool in blocked_set:
            rejected.append({"tool_id": tool, "reason": "candidate_blocked"})
            continue
        if tool not in eff_tools:
            rejected.append({"tool_id": tool, "reason": "not_in_effective_tools"})
            continue
        pin = active_grants.get(tool)
        if isinstance(pin, Mapping) and req_dc:
            pin_dc = {str(d).strip() for d in (pin.get("data_classes") or []) if str(d).strip()}
            if pin_dc and not req_dc <= pin_dc:
                rejected.append({"tool_id": tool, "reason": "data_class_not_applicable"})
                continue
        if run_purpose != "daily_cycle" and tool not in set(PERSONA_AGENT_TOOL_PROFILE["allow"]):
            rejected.append({"tool_id": tool, "reason": "purpose_not_applicable"})
            continue
        return {
            "fallback_tool": tool,
            "reason": "approved_applicable_fallback_selected",
            "rejected_candidates": rejected,
        }

    return {
        "fallback_tool": None,
        "reason": "no_approved_applicable_fallback",
        "rejected_candidates": rejected,
    }


def validate_deprioritise_harness_preference(
    *,
    allowed_tools: Sequence[str],
    preferred_tools: Sequence[str],
    deprioritised_tools: Sequence[str],
) -> dict[str, Any]:
    """Validate that a deprioritise preference ONLY reorders already-authorized tools with zero permission amplification."""
    allowed_set = {str(t).strip() for t in allowed_tools if str(t).strip()}
    pref_clean = [str(t).strip() for t in preferred_tools if str(t).strip()]
    depr_clean = [str(t).strip() for t in deprioritised_tools if str(t).strip()]
    for tool in [*pref_clean, *depr_clean]:
        if is_forbidden_persona_tool(tool):
            raise ToolLifecycleError(
                "permission_amplification_forbidden",
                422,
                f"Forbidden capability {tool!r} cannot appear in Harness preference",
            )
        if tool not in allowed_set:
            raise ToolLifecycleError(
                "permission_amplification_forbidden",
                422,
                f"Tool {tool!r} is outside current allowed_tools; preference cannot amplify permissions",
            )
    return {
        "valid": True,
        "grant_mutated": False,
        "preferred_tools": list(dict.fromkeys(pref_clean)),
        "deprioritised_tools": list(dict.fromkeys(depr_clean)),
    }


# ---------------------------------------------------------------------------
# Strict Pydantic Request Schemas
# ---------------------------------------------------------------------------

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LifecycleScopeModel(_Strict):
    tenant_id: str = Field(min_length=1, max_length=120)
    persona_id: str = Field(min_length=1, max_length=120)
    run_purpose: str = Field(default="daily_cycle", min_length=1, max_length=60)
    tool_version: str | None = Field(default=None, max_length=120)


class SubmitLifecycleRecommendationRequest(_Strict):
    action: str = Field(min_length=1, max_length=40)
    current_capability: str = Field(min_length=1, max_length=120)
    current_version: str = Field(min_length=1, max_length=120)
    candidate_ref: str | None = Field(default=None, max_length=200)
    scope: LifecycleScopeModel
    evidence_refs: list[Annotated[str, Field(max_length=256)]] = Field(min_length=1, max_length=MAX_EVIDENCE_REFS)
    alternatives: list[Annotated[str, Field(max_length=120)]] = Field(default_factory=list, max_length=MAX_ALTERNATIVES)
    affected_workflows: list[Annotated[str, Field(max_length=120)]] = Field(default_factory=list, max_length=MAX_AFFECTED_WORKFLOWS)
    expected_effect: str = Field(min_length=1, max_length=500)
    expected_profile_revision: str = Field(min_length=1, max_length=200)
    request_id: str | None = Field(default=None, max_length=200)
    governance_decision_id: str | None = Field(default=None, max_length=200)
    emergency: bool = False
    observed_work_count: int | None = Field(default=None, ge=0, le=10000)


class RecordCanaryResultRequest(_Strict):
    canary_result: dict[str, Any]


class ExecuteLifecycleDecisionRequest(_Strict):
    decision_id: str = Field(min_length=1, max_length=200)
    request_id: str | None = Field(default=None, max_length=200)
    expected_profile_revision: str | None = Field(default=None, max_length=200)
    reason: str = Field(default="", max_length=500)
    emergency_revoke: bool = False
    sync_now: bool = True
    policy_sla_seconds: float = Field(default=60.0, ge=1.0, le=86400.0)
    last_allowed_at: str | None = Field(default=None, max_length=80)
    first_denied_at: str | None = Field(default=None, max_length=80)


class ReconcileLifecycleDecisionsRequest(_Strict):
    recommendation_id: str | None = Field(default=None, max_length=200)
    sync_now: bool = True
    policy_sla_seconds: float = Field(default=60.0, ge=1.0, le=86400.0)


BrokerWorkReconciler = Callable[..., dict[str, Any]]


def _is_tool_failure_work(work: Mapping[str, Any]) -> bool:
    """Classify tool execution failure strictly separate from strategy alpha."""
    if str(work.get("work_outcome") or "") in FAILURE_OUTCOME_CATEGORIES:
        return True
    if str(work.get("reproducibility_status") or "") == "diverged":
        return True
    if str(work.get("evidence_quality_status") or "") == "failed":
        return True
    return False


def _is_severe_failure_work(work: Mapping[str, Any]) -> bool:
    return (
        str(work.get("work_outcome") or "") == "refused"
        or str(work.get("reproducibility_status") or "") == "diverged"
    )


def _is_simulated_replay_receipt(replay: Mapping[str, Any]) -> bool:
    if _is_simulated_receipt(replay):
        return True
    verifier = str(replay.get("verifier") or "").strip().lower()
    if verifier:
        tokens = [t for t in re.split(r"[-_:/.\s]+", verifier) if t]
        if any(tok in tokens for tok in _SIMULATION_PRODUCER_TOKENS):
            return True
    return False


def _replay_ref_keys(replay: Mapping[str, Any]) -> set[str]:
    """Return canonical lookup keys for a replay receipt reference or ID."""
    keys: set[str] = set()
    rp_ref = str(replay.get("replay_receipt_ref") or "").strip()
    rp_id = str(replay.get("replay_receipt_id") or "").strip()
    if rp_ref:
        keys.add(rp_ref)
    if rp_id:
        keys.add(rp_id)
        keys.add(f"replay_receipt:{rp_id}")
    return keys


def _index_replays_by_ref(replays: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """Index replay receipts by all canonical reference keys."""
    index: dict[str, list[Mapping[str, Any]]] = {}
    for rp in replays:
        if not isinstance(rp, Mapping):
            continue
        for key in _replay_ref_keys(rp):
            index.setdefault(key, []).append(rp)
    return index


def _collect_simulated_receipt_keys(
    receipts: Sequence[Mapping[str, Any]],
    *,
    tenant_id: str,
    persona_id: str,
) -> tuple[set[tuple[str, str, str, str]], set[tuple[str, str, str, str, str]]]:
    """Collect (tenant, persona, work_ref, attempt_id[, source_event_id]) keys for simulated receipts."""
    clean_tid = str(tenant_id or "").strip()
    clean_pid = str(persona_id or "").strip()
    sim_attempt_keys: set[tuple[str, str, str, str]] = set()
    sim_event_keys: set[tuple[str, str, str, str, str]] = set()
    if not clean_tid or not clean_pid:
        return sim_attempt_keys, sim_event_keys
    for rec in receipts:
        if not isinstance(rec, Mapping) or not _is_simulated_receipt(rec):
            continue
        if str(rec.get("tenant_id") or "").strip() != clean_tid:
            continue
        if str(rec.get("persona_id") or "").strip() != clean_pid:
            continue
        wref = str(rec.get("work_ref") or "").strip()
        att = str(rec.get("attempt_id") or "").strip()
        ev = str(rec.get("source_event_id") or "").strip()
        if wref and att:
            sim_attempt_keys.add((clean_tid, clean_pid, wref, att))
            if ev:
                sim_event_keys.add((clean_tid, clean_pid, wref, att, ev))
    return sim_attempt_keys, sim_event_keys


def _replay_matches_real_receipt(
    replay: Mapping[str, Any],
    receipt: Mapping[str, Any],
    *,
    tenant_id: str,
    persona_id: str,
    expected_work_ref: str | None = None,
    sim_attempt_keys: set[tuple[str, str, str, str]] | None = None,
    sim_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> bool:
    """Strictly verify a non-simulated replay attributes to a specific non-simulated receipt."""
    if not isinstance(replay, Mapping) or not isinstance(receipt, Mapping):
        return False
    if _is_simulated_replay_receipt(replay) or _is_simulated_receipt(receipt):
        return False
    clean_tid = str(tenant_id or "").strip()
    clean_pid = str(persona_id or "").strip()
    if not clean_tid or not clean_pid:
        return False
    if (
        str(replay.get("tenant_id") or "").strip() != clean_tid
        or str(replay.get("persona_id") or "").strip() != clean_pid
        or str(receipt.get("tenant_id") or "").strip() != clean_tid
        or str(receipt.get("persona_id") or "").strip() != clean_pid
    ):
        return False
    rp_wref = str(replay.get("work_ref") or "").strip()
    rec_wref = str(receipt.get("work_ref") or "").strip()
    if not rp_wref or rp_wref != rec_wref:
        return False
    if expected_work_ref is not None:
        clean_ew = str(expected_work_ref or "").strip()
        if not clean_ew or rp_wref != clean_ew:
            return False
    rp_att = str(replay.get("original_attempt_id") or "").strip()
    rec_att = str(receipt.get("attempt_id") or "").strip()
    if not rp_att or rp_att != rec_att:
        return False
    rp_ev = str(replay.get("original_source_event_id") or "").strip()
    if rp_ev:
        rec_ev = str(receipt.get("source_event_id") or "").strip()
        if not rec_ev or rp_ev != rec_ev:
            return False
        if sim_event_keys and (clean_tid, clean_pid, rp_wref, rp_att, rp_ev) in sim_event_keys:
            return False
    else:
        if sim_attempt_keys and (clean_tid, clean_pid, rp_wref, rp_att) in sim_attempt_keys:
            return False
    return True


def _receipt_tool_and_version(receipt: Mapping[str, Any]) -> tuple[str, str]:
    """Return normalized (tool_id, tool_version) for a measurement receipt."""
    tool = str(receipt.get("effective_tool") or receipt.get("tool") or receipt.get("tool_id") or "").strip()
    version = _normalize_tool_version_sentinel(receipt.get("tool_version"))
    return (tool, version)


def _receipt_identity_tuple(receipt: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Return canonical P3-A identity tuple for comparing receipt copies."""
    return (
        str(receipt.get("source_event_id") or "").strip(),
        str(receipt.get("attempt_id") or "").strip(),
        str(receipt.get("producer") or "").strip(),
        str(receipt.get("producer_revision") or "unknown").strip() or "unknown",
    )


def _replay_matches_work_deciding_scope(
    replay: Mapping[str, Any],
    *,
    deciding_attempt: Mapping[str, Any],
    work_real_receipts: Sequence[Mapping[str, Any]],
    tenant_id: str,
    persona_id: str,
    expected_work_ref: str,
    sim_attempt_keys: set[tuple[str, str, str, str]] | None = None,
    sim_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> bool:
    """Verify a replay attributes unambiguously to the work's deciding receipt tool and version."""
    deciding_tool, deciding_version = _receipt_tool_and_version(deciding_attempt)
    if not deciding_tool:
        return False
    matched_receipts = [
        rec
        for rec in work_real_receipts
        if _replay_matches_real_receipt(
            replay,
            rec,
            tenant_id=tenant_id,
            persona_id=persona_id,
            expected_work_ref=expected_work_ref,
            sim_attempt_keys=sim_attempt_keys,
            sim_event_keys=sim_event_keys,
        )
    ]
    if not matched_receipts:
        return False
    for rec in matched_receipts:
        rec_tool, rec_version = _receipt_tool_and_version(rec)
        if not rec_tool or rec_tool != deciding_tool or rec_version != deciding_version:
            return False
    if _is_unknown_tool_version(deciding_version):
        deciding_id = _receipt_identity_tuple(deciding_attempt)
        if not all(_receipt_identity_tuple(rec) == deciding_id for rec in matched_receipts):
            return False
    return True


def _replay_unambiguously_matches_receipt(
    replay: Mapping[str, Any],
    receipt: Mapping[str, Any],
    *,
    work_real_receipts: Sequence[Mapping[str, Any]] | None = None,
    deciding_attempt: Mapping[str, Any] | None = None,
    tenant_id: str,
    persona_id: str,
    expected_work_ref: str | None = None,
    sim_attempt_keys: set[tuple[str, str, str, str]] | None = None,
    sim_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> bool:
    """Verify a replay matches a specific receipt without cross-tool/version ambiguity."""
    if not _replay_matches_real_receipt(
        replay,
        receipt,
        tenant_id=tenant_id,
        persona_id=persona_id,
        expected_work_ref=expected_work_ref,
        sim_attempt_keys=sim_attempt_keys,
        sim_event_keys=sim_event_keys,
    ):
        return False
    rec_tool, rec_version = _receipt_tool_and_version(receipt)
    if not rec_tool:
        return False
    rec_id = _receipt_identity_tuple(receipt)
    if deciding_attempt is not None:
        dec_tool, dec_version = _receipt_tool_and_version(deciding_attempt)
        if not dec_tool or rec_tool != dec_tool or rec_version != dec_version:
            return False
        if _is_unknown_tool_version(dec_version) and rec_id != _receipt_identity_tuple(deciding_attempt):
            return False
    if work_real_receipts is not None:
        for other in work_real_receipts:
            if not _replay_matches_real_receipt(
                replay,
                other,
                tenant_id=tenant_id,
                persona_id=persona_id,
                expected_work_ref=expected_work_ref,
                sim_attempt_keys=sim_attempt_keys,
                sim_event_keys=sim_event_keys,
            ):
                continue
            other_tool, other_version = _receipt_tool_and_version(other)
            if not other_tool or other_tool != rec_tool or other_version != rec_version:
                return False
            if _is_unknown_tool_version(rec_version) and _receipt_identity_tuple(other) != rec_id:
                return False
    return True


def _sanitize_receipt_embedded_reproducibility(
    receipt: Mapping[str, Any],
    *,
    replays: Sequence[Mapping[str, Any]] = (),
    replays_by_ref: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    work_real_receipts: Sequence[Mapping[str, Any]] | None = None,
    deciding_attempt: Mapping[str, Any] | None = None,
    tenant_id: str | None = None,
    persona_id: str | None = None,
    expected_work_ref: str | None = None,
    sim_attempt_keys: set[tuple[str, str, str, str]] | None = None,
    sim_event_keys: set[tuple[str, str, str, str, str]] | None = None,
) -> dict[str, Any]:
    """Strip simulated, misplaced, or unattributable replay verdicts backfilled onto receipt.reproducibility."""
    r_copy = dict(receipt)
    repro = r_copy.get("reproducibility")
    if not isinstance(repro, Mapping):
        return r_copy
    repro_ref = str(repro.get("replay_receipt_ref") or "").strip()
    repro_verifier = str(repro.get("verifier") or "").strip()
    repro_replayed_at = str(repro.get("replayed_at") or "").strip()
    repro_orig_attempt = str(repro.get("original_attempt_id") or "").strip()
    repro_status = str(repro.get("status") or "").strip().lower()
    eff_tid = str(tenant_id if tenant_id is not None else receipt.get("tenant_id") or "").strip()
    eff_pid = str(persona_id if persona_id is not None else receipt.get("persona_id") or "").strip()
    eff_wref = str(expected_work_ref if expected_work_ref is not None else receipt.get("work_ref") or "").strip()

    should_strip = False
    if _is_simulated_replay_receipt(repro):
        should_strip = True
    elif repro_ref:
        rec_att = str(receipt.get("attempt_id") or "").strip()
        if repro_orig_attempt and repro_orig_attempt != rec_att:
            should_strip = True
        else:
            ref_index = replays_by_ref if replays_by_ref is not None else _index_replays_by_ref(replays)
            candidates = ref_index.get(repro_ref, ())
            matched = any(
                _replay_unambiguously_matches_receipt(
                    rp,
                    receipt,
                    work_real_receipts=work_real_receipts,
                    deciding_attempt=deciding_attempt,
                    tenant_id=eff_tid,
                    persona_id=eff_pid,
                    expected_work_ref=eff_wref,
                    sim_attempt_keys=sim_attempt_keys,
                    sim_event_keys=sim_event_keys,
                )
                and (
                    repro_status not in {"diverged", "verified"}
                    or str(rp.get("status") or "").strip().lower() == repro_status
                )
                for rp in candidates
            )
            if not matched:
                should_strip = True
    elif (
        repro_orig_attempt
        or repro_replayed_at
        or (repro_verifier and repro_verifier.lower() != "unknown")
        or repro_status in {"diverged", "verified"}
    ):
        rec_att = str(receipt.get("attempt_id") or "").strip()
        if repro_orig_attempt and repro_orig_attempt != rec_att:
            should_strip = True
        else:
            matched = any(
                _replay_unambiguously_matches_receipt(
                    rp,
                    receipt,
                    work_real_receipts=work_real_receipts,
                    deciding_attempt=deciding_attempt,
                    tenant_id=eff_tid,
                    persona_id=eff_pid,
                    expected_work_ref=eff_wref,
                    sim_attempt_keys=sim_attempt_keys,
                    sim_event_keys=sim_event_keys,
                )
                and (
                    not repro_verifier
                    or repro_verifier.lower() == "unknown"
                    or str(rp.get("verifier") or "").strip() == repro_verifier
                )
                and (not repro_replayed_at or str(rp.get("replayed_at") or "").strip() == repro_replayed_at)
                and (
                    repro_status not in {"diverged", "verified"}
                    or str(rp.get("status") or "").strip().lower() == repro_status
                )
                for rp in replays
            )
            if not matched:
                should_strip = True

    if should_strip:
        has_any_digest = any(
            str(repro.get(k) or "").strip().lower() not in {"", "unknown", "none"}
            for k in ("input_digest", "result_digest", "code_digest", "env_digest")
        )
        sanitized_repro = dict(repro)
        sanitized_repro["status"] = "pending" if has_any_digest else "unavailable"
        sanitized_repro["verifier"] = "unknown"
        sanitized_repro["replayed_at"] = None
        sanitized_repro["replay_receipt_ref"] = None
        sanitized_repro["original_attempt_id"] = None
        r_copy["reproducibility"] = sanitized_repro
    return r_copy


def _select_deciding_attempt(receipts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Select the exact deciding attempt matching tool_usage_measurements._recompute_work_summary."""
    sorted_receipts = sorted(
        receipts,
        key=lambda r: (
            str((r.get("timing") or {}).get("started_at") or r.get("recorded_at") or ""),
            str(r.get("attempt_id") or ""),
            str(r.get("source_event_id") or ""),
        ),
    )
    distinct_attempts: dict[str, dict[str, Any]] = {}
    for rec in sorted_receipts:
        aid = str(rec.get("attempt_id") or "")
        prev = distinct_attempts.get(aid)
        if prev is None:
            distinct_attempts[aid] = dict(rec)
        else:
            prev_p = _OUTCOME_PRECEDENCE.get(str(prev.get("outcome_category") or "pending"), 0)
            curr_p = _OUTCOME_PRECEDENCE.get(str(rec.get("outcome_category") or "pending"), 0)
            if curr_p >= prev_p:
                distinct_attempts[aid] = dict(rec)
    ordered_attempts = list(distinct_attempts.values())
    return max(
        ordered_attempts,
        key=lambda r: (
            _OUTCOME_PRECEDENCE.get(str(r.get("outcome_category") or "pending"), 0),
            str((r.get("timing") or {}).get("completed_at") or r.get("recorded_at") or ""),
            str(r.get("attempt_id") or ""),
        ),
    )


def _derive_real_work_summary(
    work_ref: str,
    receipts: Sequence[Mapping[str, Any]],
    replays: Sequence[Mapping[str, Any]],
    *,
    tenant_id: str,
    persona_id: str,
) -> dict[str, Any] | None:
    """Recompute a P3-A work summary strictly from real (non-simulated) tenant/persona receipts and replays."""
    clean_wref = str(work_ref or "").strip()
    clean_tid = str(tenant_id or "").strip()
    clean_pid = str(persona_id or "").strip()
    if not clean_wref or not clean_tid or not clean_pid:
        return None
    real_receipts = [
        r
        for r in receipts
        if isinstance(r, Mapping)
        and str(r.get("tenant_id") or "").strip() == clean_tid
        and str(r.get("persona_id") or "").strip() == clean_pid
        and str(r.get("work_ref") or "").strip() == clean_wref
        and not _is_simulated_receipt(r)
    ]
    if not real_receipts:
        return None
    sim_attempt_keys, sim_event_keys = _collect_simulated_receipt_keys(
        receipts,
        tenant_id=clean_tid,
        persona_id=clean_pid,
    )
    replays_by_ref = _index_replays_by_ref(replays)
    deciding_attempt = _select_deciding_attempt(real_receipts)
    sanitized_real_receipts = [
        _sanitize_receipt_embedded_reproducibility(
            r,
            replays=replays,
            replays_by_ref=replays_by_ref,
            work_real_receipts=real_receipts,
            deciding_attempt=deciding_attempt,
            tenant_id=clean_tid,
            persona_id=clean_pid,
            expected_work_ref=clean_wref,
            sim_attempt_keys=sim_attempt_keys,
            sim_event_keys=sim_event_keys,
        )
        for r in real_receipts
    ]
    linked_real_replays = [
        rp
        for rp in replays
        if isinstance(rp, Mapping)
        and _replay_matches_work_deciding_scope(
            rp,
            deciding_attempt=deciding_attempt,
            work_real_receipts=real_receipts,
            tenant_id=clean_tid,
            persona_id=clean_pid,
            expected_work_ref=clean_wref,
            sim_attempt_keys=sim_attempt_keys,
            sim_event_keys=sim_event_keys,
        )
    ]
    summary = _recompute_work_summary(clean_wref, sanitized_real_receipts, linked_real_replays)
    deciding_version = _normalize_tool_version_sentinel(deciding_attempt.get("tool_version"))
    summary["effective_tool_version"] = deciding_version
    summary["effective_tool_versions"] = (
        [deciding_version] if not _is_unknown_tool_version(deciding_version) else []
    )
    return summary


def _recommendation_terminal_status_for_request(req_status: str) -> str:
    clean = str(req_status or "").strip().lower()
    if clean in {"rejected", "declined"}:
        return "rejected"
    if clean == "expired":
        return "expired"
    if clean == "revoked":
        return "revoked"
    return "rejected"


def _inspect_local_decision_consumption(
    state: Mapping[str, Any],
    *,
    decision_id: str,
    submitted_rev_id: str,
    now_dt: datetime,
) -> tuple[str, dict[str, Any] | None]:
    """Inspect whether a Governance decision was revoked, rolled back, consumed, or still active locally."""
    clean_dec = str(decision_id or "").strip()
    if not clean_dec:
        return ("eligible", None)
    revoked_map = state.get("revoked_decisions") if isinstance(state.get("revoked_decisions"), Mapping) else {}
    if clean_dec in revoked_map and isinstance(revoked_map[clean_dec], Mapping):
        return ("revoked_local", dict(revoked_map[clean_dec]))

    candidate_revs: list[Mapping[str, Any]] = []
    seen_ids: set[str] = set()
    for row in state.get("revisions") or []:
        if not isinstance(row, Mapping):
            continue
        binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
        if str(binding.get("decision_id") or "").strip() == clean_dec:
            rid = str(row.get("revision_id") or "")
            if rid:
                seen_ids.add(rid)
            candidate_revs.append(row)
    applied_map = state.get("applied_decisions") if isinstance(state.get("applied_decisions"), Mapping) else {}
    for extra_rid in (submitted_rev_id, str(applied_map.get(clean_dec) or "")):
        clean_rid = str(extra_rid or "").strip()
        if not clean_rid or clean_rid in seen_ids:
            continue
        found = _find_revision(state, clean_rid)
        if isinstance(found, Mapping):
            binding = found.get("grant_binding") if isinstance(found.get("grant_binding"), Mapping) else {}
            if str(binding.get("decision_id") or "").strip() == clean_dec:
                seen_ids.add(clean_rid)
                candidate_revs.append(found)

    for row in candidate_revs:
        if str(row.get("state") or "") in {"revoked", "rolled_back", "replaced"}:
            return ("revoked_revision", dict(row))

    for row in candidate_revs:
        if _revision_was_effective(row) and str(row.get("state") or "") == "superseded":
            active_rev = _find_revision(state, state.get("active_revision"))
            active_grants = (
                _active_non_revoked_grants(
                    active_rev,
                    revoked_decisions=set(revoked_map.keys()),
                    now=now_dt,
                )
                if active_rev is not None
                else {}
            )
            active_dec_ids = {
                str(pin.get("governance_decision_id") or "").strip()
                for pin in active_grants.values()
                if isinstance(pin, Mapping)
            }
            if clean_dec in active_dec_ids and active_rev is not None:
                return ("already_active_on_current", dict(active_rev))
            return ("consumed_not_active", dict(row))

    return ("eligible", None)


def _should_enforce_rec_expected_revision(
    rec: Mapping[str, Any],
    state: Mapping[str, Any],
    submitted_rev_id: str,
) -> bool:
    """Return True when automatic/implicit apply or replace must still match rec.expected_profile_revision."""
    rec_expected_rev = str(rec.get("expected_profile_revision") or "").strip()
    if not rec_expected_rev:
        return False
    rev_fact = (rec.get("facts") or {}).get("profile_revision_submitted") or {}
    already_submitted = bool(rev_fact.get("submitted") is True and submitted_rev_id)
    if not already_submitted:
        return True
    submitted_rev_obj = _find_revision(state, submitted_rev_id)
    if submitted_rev_obj is not None and str(submitted_rev_obj.get("revocation_reason") or "").startswith(
        "superseded_by_rollback:"
    ):
        return True
    return False


def _parse_candidate_ref(candidate_ref: str | None) -> tuple[str, str]:
    raw = str(candidate_ref or "").strip()
    tool_id, sep, ver = raw.partition("@")
    return tool_id.strip(), (ver.strip() if sep else "")


def _tombstone_pending_revision_for_request_or_decision(
    profiles: PersistentToolProfileRevisionOwner,
    *,
    persona_id: str,
    tenant_id: str,
    request_id: str | None,
    decision_id: str | None,
    actor_id: str,
    reason: str,
    governance_state: str,
    result_out: dict[str, Any] | None = None,
) -> bool:
    clean_dec = str(decision_id or "").strip()
    clean_req = str(request_id or "").strip()
    if not clean_dec and not clean_req:
        return False

    cur_state = profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
    revisions = cur_state.get("revisions") or []

    # First pass: scan ALL applied revisions (not only the latest pending_revision)
    # so terminalizing an ancestor pending revision revokes it and supersedes descendants.
    for row in revisions:
        if not isinstance(row, Mapping) or row.get("state") != "applied":
            continue
        binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
        row_dec = str(binding.get("decision_id") or "").strip()
        row_req = str(binding.get("request_id") or "").strip()
        if clean_req and clean_dec:
            matches = (row_req == clean_req) and (row_dec == clean_dec)
        elif clean_req:
            matches = bool(row_req) and (row_req == clean_req)
        else:
            matches = bool(row_dec) and (row_dec == clean_dec)
        if matches and row_dec:
            added_tools = [
                str(t).strip()
                for t in ((row.get("approved_delta") or {}).get("added_tools") or [])
                if str(t).strip()
            ]
            active_grants = row.get("active_grants") if isinstance(row.get("active_grants"), Mapping) else {}
            row_exclude = sorted(
                {
                    *added_tools,
                    *(str(t).strip() for t in active_grants.keys() if str(t).strip()),
                }
            )
            rev_res = profiles._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=row_dec,
                request_id=row_req or None,
                actor_id=actor_id,
                reason=reason,
                governance_state=governance_state,
                force_gateway_reconcile=bool(row.get("gateway_sync") is not None),
                extra_exclude_tools=row_exclude or None,
            )
            if result_out is not None and isinstance(rev_res, Mapping):
                result_out.update(rev_res)
            return True

    # Fallback pass: covers pruned ancestors or an already-effective ancestor
    # inherited by an applied descendant. Fail closed on mismatched (req, dec).
    target_dec = clean_dec
    if clean_req:
        try:
            req_record = profiles.requests.get(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=clean_req,
            )
        except Exception:
            return False
        if not isinstance(req_record, Mapping):
            return False
        canonical_dec = str(req_record.get("governance_decision_id") or "").strip()
        if target_dec:
            if canonical_dec != target_dec:
                return False
        else:
            target_dec = canonical_dec
    if not target_dec:
        return False

    for row in revisions:
        if not isinstance(row, Mapping):
            continue
        rstate = row.get("state")
        if rstate == "applied":
            grants = row.get("active_grants") if isinstance(row.get("active_grants"), Mapping) else {}
            if any(
                isinstance(pin, Mapping) and str(pin.get("governance_decision_id") or "").strip() == target_dec
                for pin in grants.values()
            ):
                added_tools = [
                    str(t).strip()
                    for t in ((row.get("approved_delta") or {}).get("added_tools") or [])
                    if str(t).strip()
                ]
                row_exclude = sorted(
                    {
                        *added_tools,
                        *(str(t).strip() for t in grants.keys() if str(t).strip()),
                    }
                )
                rev_res = profiles._mark_decision_revoked_local(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    decision_id=target_dec,
                    request_id=clean_req or None,
                    actor_id=actor_id,
                    reason=reason,
                    governance_state=governance_state,
                    force_gateway_reconcile=bool(row.get("gateway_sync") is not None),
                    extra_exclude_tools=row_exclude or None,
                )
                if result_out is not None and isinstance(rev_res, Mapping):
                    result_out.update(rev_res)
                return True
        elif rstate == "effective":
            binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
            row_dec = str(binding.get("decision_id") or "").strip()
            row_req = str(binding.get("request_id") or "").strip()
            if clean_req and clean_dec:
                eff_matches = (row_req == clean_req) and (row_dec == clean_dec)
            elif clean_req:
                eff_matches = bool(row_req) and (row_req == clean_req) and (row_dec == target_dec)
            else:
                eff_matches = bool(row_dec) and (row_dec == target_dec)
            grants = row.get("active_grants") if isinstance(row.get("active_grants"), Mapping) else {}
            inherits_target = any(
                isinstance(pin, Mapping)
                and str(pin.get("governance_decision_id") or "").strip() == target_dec
                for pin in grants.values()
            )
            if eff_matches or inherits_target:
                req_for_revoke = (row_req if eff_matches else None) or clean_req or None
                rev_res = profiles._mark_decision_revoked_local(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    decision_id=target_dec,
                    request_id=req_for_revoke,
                    actor_id=actor_id,
                    reason=reason,
                    governance_state=governance_state,
                    force_gateway_reconcile=True,
                )
                if result_out is not None and isinstance(rev_res, Mapping):
                    result_out.update(rev_res)
                return True

    return False


_CANARY_PIN_KEYS = frozenset({
    "tool_id",
    "tool_version",
    "schema_digest",
    "server_id",
    "data_classes",
    "read_write_behavior",
    "egress_endpoints",
})
_CANARY_REPLAY_KEYS = frozenset({
    "current_consistent",
    "candidate_consistent",
    "current_digest",
    "candidate_digest",
})


def _sanitize_canary_reason_list(raw: Any, *, label: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ToolLifecycleError("invalid_canary_payload", 422, f"{label} must be a list of strings")
    if len(raw) > MAX_CANARY_REASON_ITEMS:
        raise ToolLifecycleError(
            "canary_payload_too_large",
            422,
            f"{label} exceeds maximum of {MAX_CANARY_REASON_ITEMS} items",
        )
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ToolLifecycleError("invalid_canary_payload", 422, f"{label} entries must be strings")
        if len(item) > MAX_CANARY_REASON_LENGTH:
            raise ToolLifecycleError(
                "canary_payload_too_large",
                422,
                f"{label} entry exceeds maximum length {MAX_CANARY_REASON_LENGTH}",
            )
        out.append(item)
    return out


def _sanitize_canary_pin(raw_pin: Any, *, label: str) -> dict[str, Any] | None:
    if raw_pin is None:
        return None
    if not isinstance(raw_pin, Mapping):
        raise ToolLifecycleError("invalid_canary_payload", 422, f"{label} must be a mapping")
    extra_keys = set(raw_pin.keys()) - _CANARY_PIN_KEYS
    if extra_keys:
        raise ToolLifecycleError(
            "invalid_canary_payload",
            422,
            f"{label} contains unsupported keys: {sorted(extra_keys)}",
        )
    clean: dict[str, Any] = {}
    for key in ("tool_id", "tool_version", "schema_digest", "server_id", "read_write_behavior"):
        if key in raw_pin:
            val = raw_pin[key]
            if not isinstance(val, str):
                raise ToolLifecycleError("invalid_canary_payload", 422, f"{label}.{key} must be a string")
            if len(val) > 200:
                raise ToolLifecycleError("canary_payload_too_large", 422, f"{label}.{key} exceeds maximum length 200")
            clean[key] = val
    for key, max_item_len in (("data_classes", 120), ("egress_endpoints", 256)):
        if key in raw_pin:
            val = raw_pin[key]
            if not isinstance(val, list):
                raise ToolLifecycleError("invalid_canary_payload", 422, f"{label}.{key} must be a list of strings")
            if len(val) > 16:
                raise ToolLifecycleError("canary_payload_too_large", 422, f"{label}.{key} exceeds maximum of 16 items")
            items: list[str] = []
            for entry in val:
                if not isinstance(entry, str):
                    raise ToolLifecycleError("invalid_canary_payload", 422, f"{label}.{key} entries must be strings")
                if len(entry) > max_item_len:
                    raise ToolLifecycleError(
                        "canary_payload_too_large",
                        422,
                        f"{label}.{key} entry exceeds maximum length {max_item_len}",
                    )
                items.append(entry)
            clean[key] = items
    return clean


def _build_bounded_canary_summary(
    canary_result: Mapping[str, Any],
    *,
    c_status: str,
    actor_id: str,
    now_iso: str,
) -> dict[str, Any]:
    for field in ("canary_digest", "input_digest"):
        raw_val = canary_result.get(field)
        if raw_val is not None and not isinstance(raw_val, str):
            raise ToolLifecycleError("invalid_canary_payload", 422, f"{field} must be a string")
        if isinstance(raw_val, str) and len(raw_val) > 128:
            raise ToolLifecycleError("canary_payload_too_large", 422, f"{field} exceeds maximum length 128")

    diff_raw = canary_result.get("diff")
    if diff_raw is not None and not isinstance(diff_raw, Mapping):
        raise ToolLifecycleError("invalid_canary_payload", 422, "diff must be a mapping")
    diff_map = diff_raw if isinstance(diff_raw, Mapping) else {}
    cur_pin = _sanitize_canary_pin(diff_map.get("current"), label="diff.current")
    cand_pin = _sanitize_canary_pin(diff_map.get("candidate"), label="diff.candidate")

    replay_raw = canary_result.get("replay_consistency")
    replay_clean: dict[str, Any] | None = None
    if replay_raw is not None:
        if not isinstance(replay_raw, Mapping):
            raise ToolLifecycleError("invalid_canary_payload", 422, "replay_consistency must be a mapping")
        extra_replay = set(replay_raw.keys()) - _CANARY_REPLAY_KEYS
        if extra_replay:
            raise ToolLifecycleError(
                "invalid_canary_payload",
                422,
                f"replay_consistency contains unsupported keys: {sorted(extra_replay)}",
            )
        replay_clean = {}
        for bk in ("current_consistent", "candidate_consistent"):
            if bk in replay_raw:
                if not isinstance(replay_raw[bk], bool):
                    raise ToolLifecycleError("invalid_canary_payload", 422, f"replay_consistency.{bk} must be boolean")
                replay_clean[bk] = replay_raw[bk]
        for dk in ("current_digest", "candidate_digest"):
            if dk in replay_raw:
                dval = replay_raw[dk]
                if dval is not None and not isinstance(dval, str):
                    raise ToolLifecycleError("invalid_canary_payload", 422, f"replay_consistency.{dk} must be string or null")
                if isinstance(dval, str) and len(dval) > 128:
                    raise ToolLifecycleError(
                        "canary_payload_too_large",
                        422,
                        f"replay_consistency.{dk} exceeds maximum length 128",
                    )
                replay_clean[dk] = dval

    summary = {
        "canary_digest": str(canary_result.get("canary_digest") or ""),
        "input_digest": str(canary_result.get("input_digest") or ""),
        "status": c_status,
        "eligible_for_cutover": bool(canary_result.get("eligible_for_cutover") is True and c_status == "canary_passed"),
        "requires_p1_re_review": bool(canary_result.get("requires_p1_re_review") is True),
        "re_review_reasons": _sanitize_canary_reason_list(canary_result.get("re_review_reasons"), label="re_review_reasons"),
        "block_reasons": _sanitize_canary_reason_list(canary_result.get("block_reasons"), label="block_reasons"),
        "current_tool": cur_pin,
        "candidate_tool": cand_pin,
        "candidate_failure_count": int((canary_result.get("candidate_arm") or {}).get("failure_count") or 0),
        "replay_consistency": replay_clean,
        "recorded_by": actor_id,
        "recorded_at": now_iso,
    }
    encoded_size = len(json.dumps(summary, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    if encoded_size > MAX_CANARY_SUMMARY_BYTES:
        raise ToolLifecycleError(
            "canary_payload_too_large",
            422,
            f"Compact ASCII canary summary ({encoded_size} bytes) exceeds maximum of {MAX_CANARY_SUMMARY_BYTES} bytes",
        )
    return summary


def _validate_canary_matches_recommendation(
    rec: Mapping[str, Any],
    canary_cur: Any,
    canary_cand: Any,
) -> None:
    if not isinstance(canary_cur, Mapping) or not isinstance(canary_cand, Mapping):
        raise ToolLifecycleError(
            "canary_recommendation_mismatch",
            422,
            "Replacement canary must include current_tool and candidate_tool pin objects",
        )
    rec_cur_tool = str(rec.get("current_capability") or "").strip()
    rec_cur_ver = str(rec.get("current_version") or "").strip()
    rec_cand_tool, rec_cand_ver = _parse_candidate_ref(rec.get("candidate_ref"))

    c_cur_tool = str(canary_cur.get("tool_id") or "").strip()
    c_cur_ver = str(canary_cur.get("tool_version") or "").strip()
    c_cand_tool = str(canary_cand.get("tool_id") or "").strip()
    c_cand_ver = str(canary_cand.get("tool_version") or "").strip()

    if c_cur_tool != rec_cur_tool:
        raise ToolLifecycleError(
            "canary_recommendation_mismatch",
            422,
            f"Canary current tool {c_cur_tool!r} does not match recommendation current_capability {rec_cur_tool!r}",
        )
    if not c_cur_ver or c_cur_ver.lower() == "unknown":
        raise ToolLifecycleError(
            "canary_recommendation_mismatch",
            422,
            "Canary current tool_version is required and cannot be unknown",
        )
    if rec_cur_ver and rec_cur_ver.lower() != "unknown" and c_cur_ver != rec_cur_ver:
        raise ToolLifecycleError(
            "canary_recommendation_mismatch",
            422,
            f"Canary current version {c_cur_ver!r} does not match recommendation current_version {rec_cur_ver!r}",
        )
    if c_cand_tool != rec_cand_tool:
        raise ToolLifecycleError(
            "canary_recommendation_mismatch",
            422,
            f"Canary candidate tool {c_cand_tool!r} does not match recommendation candidate_ref tool {rec_cand_tool!r}",
        )
    if not c_cand_ver or c_cand_ver.lower() == "unknown":
        raise ToolLifecycleError(
            "canary_recommendation_mismatch",
            422,
            "Canary candidate tool_version is required and cannot be unknown",
        )
    if rec_cand_ver and c_cand_ver != rec_cand_ver:
        raise ToolLifecycleError(
            "canary_recommendation_mismatch",
            422,
            f"Canary candidate version {c_cand_ver!r} does not match recommendation candidate_ref version {rec_cand_ver!r}",
        )


def _validate_replace_alignment(
    *,
    rec: Mapping[str, Any],
    canary: Mapping[str, Any],
    grant_scope: Mapping[str, Any],
    decision_id: str,
    expires_at: str,
    active_grants: Mapping[str, Any],
) -> None:
    rec_cur_tool = str(rec.get("current_capability") or "").strip()
    rec_cur_ver = str(rec.get("current_version") or "").strip()
    rec_cand_tool, rec_cand_ver = _parse_candidate_ref(rec.get("candidate_ref"))

    canary_cur = canary.get("current_tool")
    canary_cand = canary.get("candidate_tool")
    if not isinstance(canary_cur, Mapping) or not isinstance(canary_cand, Mapping):
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            "Replacement canary is missing current_tool or candidate_tool identity",
        )
    c_cur_tool = str(canary_cur.get("tool_id") or "").strip()
    c_cur_ver = str(canary_cur.get("tool_version") or "").strip()
    c_cand_tool = str(canary_cand.get("tool_id") or "").strip()
    c_cand_ver = str(canary_cand.get("tool_version") or "").strip()

    if c_cur_tool != rec_cur_tool or (rec_cur_ver and rec_cur_ver.lower() != "unknown" and c_cur_ver != rec_cur_ver):
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Canary current tool {c_cur_tool}@{c_cur_ver} does not match recommendation {rec_cur_tool}@{rec_cur_ver}",
        )
    if c_cand_tool != rec_cand_tool or (rec_cand_ver and c_cand_ver != rec_cand_ver):
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Canary candidate tool {c_cand_tool}@{c_cand_ver} does not match recommendation candidate_ref {rec.get('candidate_ref')!r}",
        )

    replaces_tool = str(grant_scope.get("replaces_tool") or "").strip()
    replaces_version = str(grant_scope.get("replaces_version") or "").strip()
    replaces_decision_id = str(grant_scope.get("replaces_decision_id") or "").strip()
    if replaces_tool != rec_cur_tool or replaces_tool != c_cur_tool:
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Governance replaces_tool {replaces_tool!r} does not match recommendation/canary current tool {rec_cur_tool!r}",
        )
    if not replaces_version or replaces_version != c_cur_ver or (rec_cur_ver and rec_cur_ver.lower() != "unknown" and replaces_version != rec_cur_ver):
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Governance replaces_version {replaces_version!r} does not match recommendation/canary current version {c_cur_ver!r}",
        )

    approved_pins = _extract_tool_pins_from_grant_scope(
        grant_scope,
        decision_id=decision_id,
        expires_at=expires_at,
    )
    if set(approved_pins.keys()) != {rec_cand_tool}:
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Governance approved granted_tools {sorted(approved_pins.keys())!r} does not match candidate tool {rec_cand_tool!r}",
        )
    cand_approved = approved_pins[rec_cand_tool]
    approved_ver = str(cand_approved.get("tool_version") or "").strip()
    if approved_ver != c_cand_ver or (rec_cand_ver and approved_ver != rec_cand_ver):
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Governance approved version {approved_ver!r} for {rec_cand_tool!r} does not match canary/recommendation version {c_cand_ver!r}",
        )
    for field in ("schema_digest", "server_id"):
        c_val = str(canary_cand.get(field) or "").strip()
        a_val = str(cand_approved.get(field) or "").strip()
        if c_val and a_val and c_val != a_val:
            raise ToolLifecycleError(
                "replacement_identity_mismatch",
                422,
                f"Governance approved candidate {field} {a_val!r} does not match canary {field} {c_val!r}",
            )

    replaced_pin = active_grants.get(replaces_tool)
    if not isinstance(replaced_pin, Mapping):
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Replaced tool {replaces_tool!r} is not present in active grants",
        )
    pin_ver = str(replaced_pin.get("tool_version") or "").strip()
    pin_dec = str(replaced_pin.get("governance_decision_id") or "").strip()
    if not pin_ver or pin_ver != c_cur_ver or (replaces_version and pin_ver != replaces_version):
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Active replaced pin version {pin_ver!r} does not match canary/grant version {c_cur_ver!r}",
        )
    if replaces_decision_id and pin_dec != replaces_decision_id:
        raise ToolLifecycleError(
            "replacement_identity_mismatch",
            422,
            f"Active replaced pin decision {pin_dec!r} does not match replaces_decision_id {replaces_decision_id!r}",
        )
    for field in ("schema_digest", "server_id"):
        c_val = str(canary_cur.get(field) or "").strip()
        p_val = str(replaced_pin.get(field) or "").strip()
        if c_val and p_val and c_val != p_val:
            raise ToolLifecycleError(
                "replacement_identity_mismatch",
                422,
                f"Active replaced pin {field} {p_val!r} does not match canary {field} {c_val!r}",
            )


def _select_bounded_evidence_works(
    group_works: Sequence[Mapping[str, Any]],
    *,
    action: str,
    max_refs: int = MAX_EVIDENCE_REFS,
) -> list[Mapping[str, Any]]:
    """Select bounded traceable evidence works while retaining triggering failures."""
    if len(group_works) <= max_refs:
        return sorted(group_works, key=lambda w: str(w.get("work_ref") or ""))

    def _recency_key(w: Mapping[str, Any]) -> tuple[str, str]:
        return (str(w.get("updated_at") or ""), str(w.get("work_ref") or ""))

    if action in {"revoke", "disable", "deprioritise"}:
        severe = sorted(
            (w for w in group_works if _is_severe_failure_work(w)),
            key=_recency_key,
            reverse=True,
        )
        other_fail = sorted(
            (w for w in group_works if _is_tool_failure_work(w) and not _is_severe_failure_work(w)),
            key=_recency_key,
            reverse=True,
        )
        healthy = sorted(
            (w for w in group_works if not _is_tool_failure_work(w)),
            key=_recency_key,
            reverse=True,
        )
        chosen = [*severe, *other_fail, *healthy][:max_refs]
    else:
        chosen = sorted(group_works, key=_recency_key, reverse=True)[:max_refs]
    return sorted(chosen, key=lambda w: str(w.get("work_ref") or ""))


def _build_bounded_auto_idempotency_key(
    *,
    tenant_id: str,
    persona_id: str,
    active_rev_id: str,
    tool_id: str,
    tool_version: str,
    action: str,
    eval_digest: str,
) -> str:
    scope_digest = _canonical_digest({
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "active_revision": active_rev_id,
        "tool_id": tool_id,
        "tool_version": tool_version,
        "action": action,
        "eval_digest": eval_digest,
    })
    key = (
        f"auto-meas:{persona_id[:24]}:{tool_id[:24]}:{action[:16]}:"
        f"{scope_digest[:32]}:{eval_digest[:24]}"
    )
    if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        key = f"auto-meas:{scope_digest[:64]}"
    return key


def _build_canonical_recommendation_payload(
    body: SubmitLifecycleRecommendationRequest,
    *,
    evidence_refs: Sequence[str] | None = None,
) -> dict[str, Any]:
    action = normalize_lifecycle_action(body.action)
    cur_tool = body.current_capability.strip()
    cur_ver = _normalize_tool_version_sentinel(body.current_version)
    cand_ref = str(body.candidate_ref or "").strip() or None
    scope_dict = body.scope.model_dump(mode="json")
    if scope_dict.get("tool_version") is not None:
        scope_dict["tool_version"] = _normalize_tool_version_sentinel(scope_dict.get("tool_version"))
    if evidence_refs is not None:
        clean_refs = list(evidence_refs)
    else:
        clean_refs = []
        for raw in body.evidence_refs:
            ref = str(raw or "").strip()
            if ref and ref not in clean_refs:
                clean_refs.append(ref)
    return {
        "action": action,
        "current_capability": cur_tool,
        "current_version": cur_ver,
        "candidate_ref": cand_ref,
        "scope": scope_dict,
        "evidence_refs": clean_refs,
        "alternatives": [str(a).strip() for a in body.alternatives if str(a).strip()],
        "affected_workflows": [str(w).strip() for w in body.affected_workflows if str(w).strip()],
        "expected_effect": body.expected_effect.strip(),
        "expected_profile_revision": body.expected_profile_revision.strip(),
        "request_id": body.request_id,
        "governance_decision_id": body.governance_decision_id,
        "emergency": bool(body.emergency),
    }


def _recommendation_content_digest(
    body: SubmitLifecycleRecommendationRequest,
    *,
    evidence_refs: Sequence[str] | None = None,
) -> str:
    return _canonical_digest(
        _build_canonical_recommendation_payload(body, evidence_refs=evidence_refs)
    )


def evaluate_measurement_recommendations(
    *,
    persona_id: str,
    tenant_id: str,
    measurement_view: Mapping[str, Any],
    profile_state: Mapping[str, Any],
    target_tools: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Deterministically derive bounded lifecycle recommendation candidates from P3-A measurements.

    Strictly read-only and never mutates grants, profiles, or Governance decisions.
    """
    active_rev_id = str(profile_state.get("active_revision") or "").strip()
    if not active_rev_id:
        return []
    active_rev = _find_revision(profile_state, active_rev_id) or {}
    allowed_tools = [
        str(t).strip()
        for t in (active_rev.get("allowed_tools") or PERSONA_AGENT_TOOL_PROFILE["allow"])
        if str(t).strip()
    ]
    allowed_set = set(allowed_tools)
    active_grants = (
        profile_state.get("active_grants")
        if isinstance(profile_state.get("active_grants"), Mapping)
        else {}
    )
    target_filter = (
        {str(t).strip() for t in target_tools if str(t).strip()}
        if target_tools is not None
        else None
    )

    receipts_by_work: dict[str, list[Mapping[str, Any]]] = {}
    for raw_r in measurement_view.get("receipts") or []:
        if not isinstance(raw_r, Mapping):
            continue
        wref = str(raw_r.get("work_ref") or "").strip()
        if wref:
            receipts_by_work.setdefault(wref, []).append(raw_r)

    all_replays = [
        raw_rp
        for raw_rp in (measurement_view.get("replay_receipts") or [])
        if isinstance(raw_rp, Mapping)
    ]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for wref in sorted(receipts_by_work.keys()):
        real_work = _derive_real_work_summary(
            wref,
            receipts_by_work[wref],
            all_replays,
            tenant_id=tenant_id,
            persona_id=persona_id,
        )
        if real_work is None or real_work.get("terminal") is not True:
            continue
        tool_id = str(real_work.get("effective_tool") or "").strip()
        if not tool_id or is_forbidden_persona_tool(tool_id) or tool_id not in allowed_set:
            continue
        if target_filter is not None and tool_id not in target_filter:
            continue

        deciding_ver = _normalize_tool_version_sentinel(real_work.get("effective_tool_version"))
        pin = active_grants.get(tool_id) if isinstance(active_grants.get(tool_id), Mapping) else {}
        pin_version = _normalize_tool_version_sentinel(pin.get("tool_version"))
        if not _is_unknown_tool_version(deciding_ver):
            tool_version = deciding_ver
        elif not _is_unknown_tool_version(pin_version):
            tool_version = pin_version
        else:
            tool_version = "unknown"

        grouped.setdefault((tool_id, tool_version), []).append({**dict(real_work), "work_ref": wref})

    existing_idem_keys = {
        str(rec.get("idempotency_key") or "").strip()
        for rec in (profile_state.get("lifecycle_recommendations") or [])
        if isinstance(rec, Mapping) and str(rec.get("idempotency_key") or "").strip()
    }
    existing_content_digests = {
        str(rec.get("content_digest") or "").strip()
        for rec in (profile_state.get("lifecycle_recommendations") or [])
        if isinstance(rec, Mapping) and str(rec.get("content_digest") or "").strip()
    }
    ranked_candidates: list[tuple[tuple[int, int, int, str, str], dict[str, Any]]] = []
    for tool_id, tool_version in sorted(grouped.keys()):
        group_works = sorted(grouped[(tool_id, tool_version)], key=lambda w: str(w.get("work_ref") or ""))
        work_count = len(group_works)
        failure_count = sum(1 for w in group_works if _is_tool_failure_work(w))
        severe_count = sum(1 for w in group_works if _is_severe_failure_work(w))
        pin = active_grants.get(tool_id) if isinstance(active_grants.get(tool_id), Mapping) else {}
        is_dynamic_grant = bool(pin)
        pin_version = _normalize_tool_version_sentinel(pin.get("tool_version"))
        version_matches_pin = bool(
            is_dynamic_grant
            and (
                _is_unknown_tool_version(pin_version)
                or tool_version == pin_version
            )
        )
        linked_grant_decision_id = (
            (str(pin.get("governance_decision_id") or "").strip() or None)
            if version_matches_pin
            else None
        )

        if work_count == 1 and failure_count == 1 and is_dynamic_grant:
            action = "disable"
            gov_dec_id = linked_grant_decision_id
            expected_effect = f"Record single-failure risk clue for {tool_id}@{tool_version}; no automatic disable."
        elif work_count < MIN_WORKS_FOR_LIFECYCLE_RECOMMENDATION:
            continue
        elif is_dynamic_grant and severe_count >= 2:
            action = "revoke"
            gov_dec_id = linked_grant_decision_id
            expected_effect = (
                f"Recommend Governance revocation of {tool_id}@{tool_version} after "
                f"{severe_count}/{work_count} severe failures (refused/diverged)."
            )
        elif is_dynamic_grant and (failure_count / work_count) >= DISABLE_FAILURE_RATE_THRESHOLD:
            action = "disable"
            gov_dec_id = linked_grant_decision_id
            expected_effect = (
                f"Recommend Governance disable of {tool_id}@{tool_version} after "
                f"{failure_count}/{work_count} tool failures."
            )
        elif (failure_count / work_count) >= DEPRIORITISE_FAILURE_RATE_THRESHOLD:
            action = "deprioritise"
            gov_dec_id = None
            expected_effect = (
                f"Deprioritise {tool_id}@{tool_version} in OODA preference after "
                f"{failure_count}/{work_count} tool failures; grants unchanged."
            )
        else:
            action = "retain"
            gov_dec_id = None
            expected_effect = (
                f"Retain {tool_id}@{tool_version} after {work_count - failure_count}/{work_count} "
                f"healthy real works; grants unchanged."
            )

        selected_works = _select_bounded_evidence_works(
            group_works,
            action=action,
            max_refs=MAX_EVIDENCE_REFS,
        )
        evidence_refs = [f"work_ref:{w['work_ref']}" for w in selected_works]
        alternatives = [
            t for t in sorted(allowed_set - {tool_id}) if not is_forbidden_persona_tool(t)
        ][:MAX_ALTERNATIVES]
        req_body = SubmitLifecycleRecommendationRequest(
            action=action,
            current_capability=tool_id,
            current_version=tool_version,
            scope=LifecycleScopeModel(
                tenant_id=tenant_id,
                persona_id=persona_id,
                run_purpose="daily_cycle",
                tool_version=tool_version,
            ),
            evidence_refs=evidence_refs,
            alternatives=alternatives,
            affected_workflows=["persona_daily_cycle"],
            expected_effect=expected_effect[:500],
            expected_profile_revision=active_rev_id,
            governance_decision_id=gov_dec_id,
            emergency=False,
            observed_work_count=work_count,
        )
        eval_digest = _canonical_digest({
            "evaluated_works": [
                {
                    "work_ref": str(w.get("work_ref") or ""),
                    "work_outcome": str(w.get("work_outcome") or ""),
                    "reproducibility_status": str(w.get("reproducibility_status") or ""),
                    "evidence_quality_status": str(w.get("evidence_quality_status") or ""),
                }
                for w in group_works
            ],
            "request": req_body.model_dump(mode="json"),
        })
        idempotency_key = _build_bounded_auto_idempotency_key(
            tenant_id=tenant_id,
            persona_id=persona_id,
            active_rev_id=active_rev_id,
            tool_id=tool_id,
            tool_version=tool_version,
            action=action,
            eval_digest=eval_digest,
        )
        content_digest = _recommendation_content_digest(req_body)
        is_processed = (
            1
            if (idempotency_key in existing_idem_keys or content_digest in existing_content_digests)
            else 0
        )
        is_risk = action in {"revoke", "disable", "deprioritise"}
        if action == "revoke":
            action_rank = 0
        elif action == "disable" and work_count >= MIN_WORKS_FOR_LIFECYCLE_RECOMMENDATION:
            action_rank = 1
        elif action == "disable":
            action_rank = 2
        elif action == "deprioritise":
            action_rank = 3
        else:
            action_rank = 4
        if is_risk and version_matches_pin:
            risk_tier = 0
        elif is_risk:
            risk_tier = 1
        elif version_matches_pin:
            risk_tier = 2
        else:
            risk_tier = 3
        sort_key = (is_processed, risk_tier, action_rank, tool_id, tool_version)
        ranked_candidates.append((
            sort_key,
            {
                "idempotency_key": idempotency_key,
                "request": req_body,
            },
        ))
    ranked_candidates.sort(key=lambda item: item[0])
    return [cand for _, cand in ranked_candidates[:MAX_AUTO_RECOMMENDATIONS_PER_EVAL]]


# ---------------------------------------------------------------------------
# Sole Persistent Lifecycle Governance Owner (reuses PersistentPersonaOwner)
# ---------------------------------------------------------------------------

class PersistentToolLifecycleOwner:
    """Sole owner for P3-C tool lifecycle recommendations & execution, reusing P1-B profile revisions."""

    def __init__(
        self,
        persona_owner: Any,
        *,
        profile_owner: PersistentToolProfileRevisionOwner,
        request_owner: Any,
        measurement_owner: Any = None,
        harness_owner: Any = None,
        broker_reconciler: BrokerWorkReconciler | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.personas = persona_owner
        self.profiles = profile_owner
        self.requests = request_owner
        self.measurements = measurement_owner
        self.harness = harness_owner
        self._broker_reconciler = broker_reconciler
        self.now = now

    def _verify_evidence_refs_belong_to_scope(
        self,
        *,
        persona: Any,
        tenant_id: str,
        persona_id: str,
        current_capability: str,
        current_version: str,
        evidence_refs: Sequence[str],
    ) -> dict[str, Any]:
        """Server-side check that cited P3-A/B evidence refs belong to this exact tenant, persona, tool & version."""
        clean_refs: list[str] = []
        for raw in evidence_refs:
            ref = str(raw or "").strip()
            if not ref:
                raise ToolLifecycleError("invalid_evidence_ref", 422, "evidence_refs must contain non-blank strings")
            if any(ref.lower().startswith(p) for p in _FORBIDDEN_EVIDENCE_REF_PREFIXES):
                raise ToolLifecycleError("forbidden_evidence_ref", 422, f"Forbidden evidence_ref: {ref}")
            if ref not in clean_refs:
                clean_refs.append(ref)

        norm_current_ver = _normalize_tool_version_sentinel(current_version)
        # Cross-check against persisted P3-A receipts and work summaries when measurement_owner is present.
        verified_work_refs: set[str] = set()
        if self.measurements is not None:
            try:
                meas_view = self.measurements.get_measurements(persona_id=persona_id, tenant_id=tenant_id)
            except Exception:
                meas_view = {}
            all_receipts = list(meas_view.get("receipts") or []) if isinstance(meas_view, Mapping) else []
            all_replays = list(meas_view.get("replay_receipts") or []) if isinstance(meas_view, Mapping) else []
            all_works = meas_view.get("works") if isinstance(meas_view, Mapping) and isinstance(meas_view.get("works"), Mapping) else {}
            receipts_by_work: dict[str, list[Mapping[str, Any]]] = {}
            receipts_by_field: dict[str, dict[str, list[Mapping[str, Any]]]] = {
                "source_event_id": {},
                "receipt_id": {},
                "attempt_id": {},
                "receipt_digest": {},
            }
            for r in all_receipts:
                if not isinstance(r, Mapping):
                    continue
                rw = str(r.get("work_ref") or "").strip()
                if rw:
                    receipts_by_work.setdefault(rw, []).append(r)
                for k in ("source_event_id", "receipt_id", "attempt_id", "receipt_digest"):
                    val = str(r.get(k) or "").strip()
                    if val:
                        receipts_by_field[k].setdefault(val, []).append(r)
            works_by_raw_ref: dict[str, Mapping[str, Any]] = {}
            all_work_keys = sorted(
                set(receipts_by_work.keys())
                | {str(k or "").strip() for k in all_works.keys() if str(k or "").strip()}
            )
            for wref in all_work_keys:
                real_wsum = _derive_real_work_summary(
                    wref,
                    receipts_by_work.get(wref, ()),
                    all_replays,
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                )
                fallback_wsum = all_works.get(wref) if isinstance(all_works.get(wref), Mapping) else None
                effective_wsum = real_wsum if real_wsum is not None else fallback_wsum
                if effective_wsum is not None:
                    works_by_raw_ref[wref] = effective_wsum
            for ref in clean_refs:
                ref_kind, ref_value = _parse_evidence_ref(ref)
                matches: list[tuple[bool, Mapping[str, Any]]] = []
                if ref_kind == "work_ref":
                    if ref_value:
                        matched_work = works_by_raw_ref.get(ref_value)
                        if matched_work is not None:
                            matches.append((True, matched_work))
                elif ref_kind in {"source_event_id", "attempt_id"}:
                    if ref_value:
                        for matched_rec in receipts_by_field[ref_kind].get(ref_value, ()):
                            matches.append((False, matched_rec))
                elif ref_kind is None:
                    matched_work = works_by_raw_ref.get(ref_value)
                    if matched_work is not None:
                        matches.append((True, matched_work))
                    else:
                        seen_rec_ids: set[int] = set()
                        for k in ("source_event_id", "receipt_id", "attempt_id", "receipt_digest"):
                            for matched_rec in receipts_by_field[k].get(ref_value, ()):
                                rec_obj_id = id(matched_rec)
                                if rec_obj_id not in seen_rec_ids:
                                    seen_rec_ids.add(rec_obj_id)
                                    matches.append((False, matched_rec))
                for is_work_match, matched in matches:
                    r_tenant = str(matched.get("tenant_id") or "")
                    r_persona = str(matched.get("persona_id") or "")
                    r_tool = str(matched.get("effective_tool") or matched.get("tool_id") or matched.get("tool") or "")
                    r_ver_raw = str(
                        (matched.get("effective_tool_version") if is_work_match else None)
                        or matched.get("tool_version")
                        or ""
                    ).strip()
                    norm_r_ver = _normalize_tool_version_sentinel(r_ver_raw) if r_ver_raw else ""
                    if r_tenant and r_tenant != tenant_id:
                        raise ToolLifecycleError("evidence_scope_mismatch", 403, f"Evidence {ref} belongs to another tenant")
                    if r_persona and r_persona != persona_id:
                        raise ToolLifecycleError("evidence_scope_mismatch", 403, f"Evidence {ref} belongs to another persona")
                    if r_tool and r_tool != current_capability:
                        raise ToolLifecycleError(
                            "evidence_scope_mismatch",
                            422,
                            f"Evidence {ref} is for tool {r_tool!r}, not {current_capability!r}",
                        )
                    if norm_r_ver and not _is_unknown_tool_version(norm_r_ver):
                        if not _is_unknown_tool_version(norm_current_ver) and norm_r_ver != norm_current_ver:
                            raise ToolLifecycleError(
                                "evidence_scope_mismatch",
                                422,
                                f"Evidence {ref} is for version {norm_r_ver!r}, not {norm_current_ver!r}",
                            )
                    elif not _is_unknown_tool_version(norm_current_ver):
                        ver_source = (
                            matched.get("effective_tool_versions")
                            if is_work_match and "effective_tool_versions" in matched
                            else matched.get("tool_versions")
                        )
                        non_unknown_vers = [
                            str(v).strip()
                            for v in (ver_source or [])
                            if not _is_unknown_tool_version(v)
                        ]
                        if non_unknown_vers and norm_current_ver not in non_unknown_vers:
                            raise ToolLifecycleError(
                                "evidence_scope_mismatch",
                                422,
                                f"Evidence {ref} is for versions {non_unknown_vers!r}, not {norm_current_ver!r}",
                            )
                    verified_work_refs.add(str(matched.get("work_ref") or ref_value or ref))

        # Cross-check against persisted P3-B harness outbox experiences on this persona.
        meta = persona.metadata if isinstance(persona.metadata, Mapping) else {}
        harness_state = meta.get("persona_harness") if isinstance(meta.get("persona_harness"), Mapping) else {}
        outbox = harness_state.get("outbox") if isinstance(harness_state.get("outbox"), Mapping) else {}
        exp_by_memory_id: dict[str, list[Mapping[str, Any]]] = {}
        exp_by_source_event_id: dict[str, list[Mapping[str, Any]]] = {}
        for outbox_key in sorted(outbox.keys(), key=lambda k: str(k)):
            entry = outbox.get(outbox_key)
            if not isinstance(entry, Mapping):
                continue
            payload = entry.get("payload") if isinstance(entry.get("payload"), Mapping) else {}
            te = payload.get("tool_experience") if isinstance(payload.get("tool_experience"), Mapping) else {}
            if not te:
                continue
            receipt = entry.get("receipt") if isinstance(entry.get("receipt"), Mapping) else {}
            for mid in (receipt.get("persona_memory_ids") or []):
                clean_mid = str(mid or "").strip()
                if clean_mid:
                    exp_by_memory_id.setdefault(clean_mid, []).append(te)
            ev_id = str(payload.get("source_event_id") or "").strip()
            if ev_id:
                exp_by_source_event_id.setdefault(ev_id, []).append(te)

        verified_exp_works = 0
        for ref in clean_refs:
            ref_kind, ref_value = _parse_evidence_ref(ref)
            te_matches: list[Mapping[str, Any]] = []
            seen_te_ids: set[int] = set()
            if ref_kind == "persona_memory":
                if ref_value:
                    for te in exp_by_memory_id.get(ref_value, ()):
                        te_obj_id = id(te)
                        if te_obj_id not in seen_te_ids:
                            seen_te_ids.add(te_obj_id)
                            te_matches.append(te)
            elif ref_kind == "source_event_id":
                if ref_value:
                    for te in exp_by_source_event_id.get(ref_value, ()):
                        te_obj_id = id(te)
                        if te_obj_id not in seen_te_ids:
                            seen_te_ids.add(te_obj_id)
                            te_matches.append(te)
            elif ref_kind is None:
                for te in (
                    *exp_by_memory_id.get(ref_value, ()),
                    *exp_by_source_event_id.get(ref_value, ()),
                ):
                    te_obj_id = id(te)
                    if te_obj_id not in seen_te_ids:
                        seen_te_ids.add(te_obj_id)
                        te_matches.append(te)
            for te in te_matches:
                if str(te.get("tenant_id") or "") not in {"", tenant_id}:
                    raise ToolLifecycleError("evidence_scope_mismatch", 403, f"Experience {ref} belongs to another tenant")
                if str(te.get("persona_id") or "") not in {"", persona_id}:
                    raise ToolLifecycleError("evidence_scope_mismatch", 403, f"Experience {ref} belongs to another persona")
                if str(te.get("tool_id") or "") not in {"", current_capability}:
                    raise ToolLifecycleError(
                        "evidence_scope_mismatch",
                        422,
                        f"Experience {ref} is for tool {te.get('tool_id')!r}, not {current_capability!r}",
                    )
                te_ver = _normalize_tool_version_sentinel(te.get("tool_version"))
                if (
                    not _is_unknown_tool_version(te_ver)
                    and not _is_unknown_tool_version(norm_current_ver)
                    and te_ver != norm_current_ver
                ):
                    raise ToolLifecycleError(
                        "evidence_scope_mismatch",
                        422,
                        f"Experience {ref} is for version {te_ver!r}, not {norm_current_ver!r}",
                    )
                verified_exp_works += int(te.get("work_count") or 0)

        return {
            "evidence_refs": clean_refs,
            "verified_work_count": max(len(verified_work_refs), verified_exp_works),
        }

    def submit_recommendation(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        body: SubmitLifecycleRecommendationRequest,
        actor_id: str,
        idempotency_key: str,
    ) -> tuple[dict[str, Any], bool]:
        """Submit or idempotently replay a P3-C tool lifecycle recommendation with CAS revision & evidence checks."""
        from services.persona.write_owner import PersonaConcurrentUpdate

        action = normalize_lifecycle_action(body.action)
        if not tool_lifecycle_apply_enabled() and not (body.emergency and action in {"disable", "revoke"}):
            raise ToolLifecycleError(
                "tool_lifecycle_apply_disabled",
                503,
                "Tool lifecycle recommendation intake is paused by rollback switch",
            )
        persona = self.profiles._require_ordinary_active_persona(persona_id, tenant_id)
        if body.scope.tenant_id != tenant_id or body.scope.persona_id != persona_id:
            raise ToolLifecycleError("scope_mismatch", 403, "scope tenant_id and persona_id must match verified principal")
        if body.scope.run_purpose != "daily_cycle":
            raise ToolLifecycleError("invalid_run_purpose", 422, "scope.run_purpose must be daily_cycle")

        cur_tool = body.current_capability.strip()
        cur_ver = _normalize_tool_version_sentinel(body.current_version)
        cand_ref = str(body.candidate_ref or "").strip() or None
        if is_forbidden_persona_tool(cur_tool):
            raise ToolLifecycleError("forbidden_capability_surface", 422, f"Forbidden capability: {cur_tool}")
        if cand_ref:
            cand_tool_id, _, cand_ver_suffix = cand_ref.partition("@")
            if is_forbidden_persona_tool(cand_tool_id.strip()) or (
                cand_ver_suffix and not re.fullmatch(r"[0-9A-Za-z._-]+", cand_ver_suffix.strip())
            ):
                raise ToolLifecycleError("forbidden_capability_surface", 422, f"Forbidden candidate: {cand_ref}")
        for alt in body.alternatives:
            if is_forbidden_persona_tool(alt):
                raise ToolLifecycleError("forbidden_capability_surface", 422, f"Forbidden alternative: {alt}")
        if action in {"replace", "propose_new_tool"} and not cand_ref:
            raise ToolLifecycleError("candidate_ref_required", 422, f"candidate_ref is required for action={action}")

        ev_check = self._verify_evidence_refs_belong_to_scope(
            persona=persona,
            tenant_id=tenant_id,
            persona_id=persona_id,
            current_capability=cur_tool,
            current_version=cur_ver,
            evidence_refs=body.evidence_refs,
        )

        # If linked to a P1 ToolCapabilityRequest, verify it belongs to this exact persona + tenant
        # and that governance_decision_id (when supplied) matches the canonical P1 binding.
        if body.request_id:
            try:
                linked_req = self.requests.get(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=body.request_id,
                )
            except Exception as exc:
                raise ToolLifecycleError("linked_request_not_found", 404, f"Linked request {body.request_id!r} not found") from exc
            if (
                not isinstance(linked_req, Mapping)
                or str(linked_req.get("tenant_id") or "") != tenant_id
                or str(linked_req.get("persona_id") or "") != persona_id
            ):
                raise ToolLifecycleError("linked_request_not_found", 404, f"Linked request {body.request_id!r} not found")
            if body.governance_decision_id:
                canonical_req_dec = str(linked_req.get("governance_decision_id") or "").strip()
                clean_body_dec = str(body.governance_decision_id).strip()
                if canonical_req_dec != clean_body_dec:
                    allow_revoke_dec = False
                    if action in {"disable", "revoke"} and canonical_req_dec:
                        from services.governance import approval_targets

                        try:
                            dec_ev = self.profiles._read_governance_decision(clean_body_dec)
                            if dec_ev.tenant_id == tenant_id and dec_ev.persona_id == persona_id:
                                dec_meta = getattr(dec_ev, "metadata", None)
                                dec_scope = approval_targets.grant_scope_of(
                                    dec_meta if isinstance(dec_meta, Mapping) else None
                                )
                                allow_revoke_dec = bool(
                                    isinstance(dec_scope, Mapping)
                                    and str(dec_scope.get("decision_kind") or "").strip() == "tool_revoke"
                                    and str(dec_scope.get("target_decision_id") or "").strip() == canonical_req_dec
                                )
                        except ToolProfileRevisionError:
                            allow_revoke_dec = False
                    if not allow_revoke_dec:
                        raise ToolLifecycleError(
                            "decision_request_binding_mismatch",
                            422,
                            f"governance_decision_id={clean_body_dec!r} does not match ToolCapabilityRequest "
                            f"{body.request_id!r} canonical governance_decision_id={canonical_req_dec!r}",
                        )

        effective_work_count = (
            body.observed_work_count
            if body.observed_work_count is not None
            else (ev_check["verified_work_count"] if ev_check["verified_work_count"] > 0 else len(ev_check["evidence_refs"]))
        )
        single_failure_clue = (
            action in {"disable", "revoke", "replace"}
            and not body.emergency
            and effective_work_count < 2
        )

        canonical_payload = _build_canonical_recommendation_payload(
            body,
            evidence_refs=ev_check["evidence_refs"],
        )
        content_digest = _canonical_digest(canonical_payload)
        clean_idem = idempotency_key.strip()
        if not clean_idem or len(clean_idem) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise ToolLifecycleError(
                "invalid_idempotency_key",
                422,
                f"Idempotency-Key must be 1..{MAX_IDEMPOTENCY_KEY_LENGTH} characters",
            )
        now_iso = _utc_now(self.now)
        holder: dict[str, Any] = {}

        for _ in range(5):
            def _guard(cur: Any) -> bool:
                holder.clear()
                st = self.profiles._ensure_state_dict(cur)
                recs = list(st.get("lifecycle_recommendations") or [])
                for existing in recs:
                    if not isinstance(existing, Mapping):
                        continue
                    if existing.get("idempotency_key") == clean_idem:
                        if existing.get("content_digest") != content_digest:
                            raise ToolLifecycleError(
                                "idempotency_conflict",
                                409,
                                "Idempotency-Key already used for a different lifecycle recommendation",
                            )
                        holder["replay"] = {**dict(existing), "idempotent_replay": True}
                        return False
                    if existing.get("content_digest") == content_digest:
                        holder["replay"] = {**dict(existing), "idempotent_replay": True}
                        return False

                active_rev_id = str(st.get("active_revision") or "")
                if body.expected_profile_revision.strip() != active_rev_id:
                    raise ToolLifecycleError(
                        "stale_profile_revision",
                        409,
                        f"expected_profile_revision={body.expected_profile_revision!r} does not match current active_revision={active_rev_id!r}; re-read current profile before deciding",
                        extra={
                            "expected_profile_revision": body.expected_profile_revision.strip(),
                            "current_active_revision": active_rev_id,
                        },
                    )

                active_rev = _find_revision(st, active_rev_id) or {}
                allowed_tools = list(active_rev.get("allowed_tools") or PERSONA_AGENT_TOOL_PROFILE["allow"])
                if action == "retain" and cur_tool not in set(allowed_tools):
                    raise ToolLifecycleError(
                        "tool_not_currently_authorized",
                        422,
                        f"Cannot retain unauthorized or revoked tool {cur_tool!r}",
                    )
                if action == "deprioritise":
                    validate_deprioritise_harness_preference(
                        allowed_tools=allowed_tools,
                        preferred_tools=canonical_payload["alternatives"],
                        deprioritised_tools=[cur_tool],
                    )
                if len(recs) >= MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA:
                    non_evictable_count = sum(
                        1 for item in recs if not _is_evictable_recommendation(item, st)
                    )
                    if non_evictable_count >= MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA:
                        raise ToolLifecycleError(
                            "lifecycle_recommendation_capacity_exhausted",
                            409,
                            (
                                f"Lifecycle recommendation queue is at capacity "
                                f"({MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA}) with no evictable "
                                "terminal recommendations; resolve or complete existing pending "
                                "recommendations before submitting new ones"
                            ),
                            extra={
                                "capacity_limit": MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA,
                                "current_count": len(recs),
                                "non_terminal_count": non_evictable_count,
                                "grant_mutated": False,
                            },
                        )
                return True

            def _updates(cur: Any) -> dict[str, Any]:
                st = self.profiles._ensure_state_dict(cur)
                rec_id = f"tlr-{persona_id}-{content_digest[:12]}"
                if single_failure_clue:
                    initial_status = "risk_clue_recorded"
                elif action == "retain":
                    initial_status = "retained"
                elif action == "deprioritise":
                    initial_status = "deprioritised"
                elif action == "propose_new_tool":
                    initial_status = "pending_governance_decision" if body.request_id else "pending_p1_request"
                else:
                    initial_status = "submitted"

                rec: dict[str, Any] = {
                    "schema_version": TOOL_LIFECYCLE_RECOMMENDATION_SCHEMA_VERSION,
                    "recommendation_id": rec_id,
                    "idempotency_key": clean_idem,
                    "content_digest": content_digest,
                    "persona_id": persona_id,
                    "tenant_id": tenant_id,
                    "action": action,
                    "current_capability": cur_tool,
                    "current_version": cur_ver,
                    "candidate_ref": cand_ref,
                    "scope": canonical_payload["scope"],
                    "evidence_refs": ev_check["evidence_refs"],
                    "alternatives": canonical_payload["alternatives"],
                    "affected_workflows": canonical_payload["affected_workflows"],
                    "expected_effect": canonical_payload["expected_effect"],
                    "expected_profile_revision": canonical_payload["expected_profile_revision"],
                    "request_id": body.request_id,
                    "governance_decision_id": body.governance_decision_id,
                    "emergency": bool(body.emergency),
                    "observed_work_count": effective_work_count,
                    "risk_clue_only": single_failure_clue,
                    "grant_mutated": False,
                    "status": initial_status,
                    "canary": None,
                    "facts": {
                        "decision_recorded": {
                            "recorded": False,
                            "governance_decision_id": body.governance_decision_id,
                            "decision_state": None,
                            "decided_at": None,
                            "decider_id": None,
                        },
                        "profile_revision_submitted": {
                            "submitted": False,
                            "applied_revision_id": None,
                            "applied_at": None,
                        },
                        "runtime_readback_verified": {
                            "verified": False,
                            "effective_revision_id": None,
                            "effective_at": None,
                            "snapshot_id": None,
                            "gateway_verified": False,
                        },
                    },
                    "revocation_timing": None,
                    "work_reconciliation": None,
                    "created_by": actor_id,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                existing_recs = list(st.get("lifecycle_recommendations") or [])
                if len(existing_recs) >= MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA:
                    to_evict = len(existing_recs) - (MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA - 1)
                    compacted: list[Any] = []
                    for item in existing_recs:
                        if to_evict > 0 and _is_evictable_recommendation(item, st):
                            to_evict -= 1
                            continue
                        compacted.append(item)
                    existing_recs = compacted
                recs = [*existing_recs, rec]
                st["lifecycle_recommendations"] = recs
                _prune_bounded_state(st)
                holder["created"] = {**rec, "idempotent_replay": False}
                return {PROFILE_STATE_KEY: st}

            try:
                committed, _ = self.personas.try_metadata_cas(
                    persona_id,
                    guard=_guard,
                    metadata_updates=_updates,
                    actor_id=actor_id,
                )
            except PersonaConcurrentUpdate:
                continue
            if not committed and "replay" in holder:
                return holder["replay"], False
            if committed and "created" in holder:
                return holder["created"], True

        raise ToolLifecycleError("concurrent_lifecycle_update", 409)

    def record_canary_result(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        recommendation_id: str,
        canary_result: Mapping[str, Any],
        actor_id: str,
    ) -> dict[str, Any]:
        """Attach verified replacement canary comparison onto a replace recommendation."""
        from services.persona.write_owner import PersonaConcurrentUpdate

        self.profiles._require_ordinary_active_persona(persona_id, tenant_id)
        if canary_result.get("schema_version") != TOOL_REPLACEMENT_CANARY_SCHEMA_VERSION:
            raise ToolLifecycleError("invalid_canary_schema", 422, "Unrecognized replacement canary schema")
        if str(canary_result.get("persona_id") or "") != persona_id or str(canary_result.get("tenant_id") or "") != tenant_id:
            raise ToolLifecycleError("canary_scope_mismatch", 403, "Canary result belongs to another persona or tenant")
        c_status = str(canary_result.get("status") or "").strip()
        if c_status not in {"canary_passed", "pending_p1_review", "blocked"}:
            raise ToolLifecycleError("invalid_canary_status", 422, f"Unsupported canary status: {c_status!r}")

        now_iso = _utc_now(self.now)
        summary = _build_bounded_canary_summary(
            canary_result,
            c_status=c_status,
            actor_id=actor_id,
            now_iso=now_iso,
        )
        holder: dict[str, Any] = {}

        for _ in range(5):
            def _guard(cur: Any) -> bool:
                st = self.profiles._ensure_state_dict(cur)
                target = next(
                    (r for r in (st.get("lifecycle_recommendations") or [])
                     if isinstance(r, Mapping) and r.get("recommendation_id") == recommendation_id),
                    None,
                )
                if target is None:
                    raise ToolLifecycleError("recommendation_not_found", 404)
                if target.get("action") != "replace":
                    raise ToolLifecycleError("canary_only_for_replace", 422, "Canary applies only to replace recommendations")
                cur_status = str(target.get("status") or "").strip()
                if cur_status in _TERMINAL_RECOMMENDATION_STATUSES or cur_status == "applied_pending_sync":
                    raise ToolLifecycleError(
                        f"recommendation_already_{cur_status}",
                        409,
                        f"Recommendation {recommendation_id!r} is already {cur_status} and cannot accept canary updates",
                    )
                _validate_canary_matches_recommendation(
                    target,
                    summary.get("current_tool"),
                    summary.get("candidate_tool"),
                )
                return True

            def _updates(cur: Any) -> dict[str, Any]:
                st = self.profiles._ensure_state_dict(cur)
                updated: list[dict[str, Any]] = []
                for item in st.get("lifecycle_recommendations") or []:
                    row = copy.deepcopy(dict(item))
                    if row.get("recommendation_id") == recommendation_id:
                        row["canary"] = summary
                        row["status"] = c_status
                        row["updated_at"] = now_iso
                        holder["rec"] = copy.deepcopy(row)
                    updated.append(row)
                st["lifecycle_recommendations"] = updated
                return {PROFILE_STATE_KEY: st}

            try:
                ok, _ = self.personas.try_metadata_cas(
                    persona_id, guard=_guard, metadata_updates=_updates, actor_id=actor_id
                )
            except PersonaConcurrentUpdate:
                continue
            if ok and "rec" in holder:
                return holder["rec"]
        raise ToolLifecycleError("concurrent_lifecycle_update", 409)

    def produce_recommendations_from_measurements(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        target_tools: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Production producer: read P3-A measurements and submit bounded recommendations without self-approval."""
        if not tool_lifecycle_apply_enabled():
            return {
                "status": "skipped",
                "reason": "tool_lifecycle_apply_disabled",
                "persona_id": persona_id,
                "tenant_id": tenant_id,
                "grant_mutated": False,
                "self_approved": False,
                "produced_count": 0,
                "replayed_count": 0,
                "skipped_capacity_count": 0,
                "produced": [],
                "replayed": [],
                "skipped_capacity": [],
            }
        if self.measurements is None:
            raise ToolLifecycleError(
                "measurement_owner_unconfigured",
                503,
                "Measurement owner is required to produce lifecycle recommendations",
            )
        self.profiles._require_ordinary_active_persona(persona_id, tenant_id)
        measurement_view = self.measurements.get_measurements(persona_id=persona_id, tenant_id=tenant_id)
        profile_state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
        candidates = evaluate_measurement_recommendations(
            persona_id=persona_id,
            tenant_id=tenant_id,
            measurement_view=measurement_view,
            profile_state=profile_state,
            target_tools=target_tools,
        )
        produced: list[dict[str, Any]] = []
        replayed: list[dict[str, Any]] = []
        skipped_capacity: list[dict[str, Any]] = []
        for cand in candidates:
            try:
                rec, created = self.submit_recommendation(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    body=cand["request"],
                    actor_id=actor_id,
                    idempotency_key=cand["idempotency_key"],
                )
            except ToolLifecycleError as exc:
                if exc.reason == "lifecycle_recommendation_capacity_exhausted":
                    req_body = cand["request"]
                    skipped_capacity.append({
                        "action": req_body.action,
                        "current_capability": req_body.current_capability,
                        "current_version": req_body.current_version,
                        "idempotency_key": cand["idempotency_key"],
                        "reason": exc.reason,
                        "capacity_limit": MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA,
                    })
                    continue
                raise
            if created:
                produced.append(rec)
            else:
                replayed.append(rec)
        result: dict[str, Any] = {
            "status": "capacity_exhausted" if skipped_capacity else "ok",
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "active_profile_revision": str(profile_state.get("active_revision") or ""),
            "grant_mutated": False,
            "self_approved": False,
            "produced_count": len(produced),
            "replayed_count": len(replayed),
            "skipped_capacity_count": len(skipped_capacity),
            "produced": produced,
            "replayed": replayed,
            "skipped_capacity": skipped_capacity,
        }
        if skipped_capacity:
            result["reason"] = "lifecycle_recommendation_capacity_exhausted"
            result["capacity_limit"] = MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
        return result

    def _persist_recommendation_update(
        self,
        *,
        persona_id: str,
        recommendation_id: str,
        decision_id: str,
        request_id: str | None,
        status: str,
        grant_mutated: bool,
        decision_fact: dict[str, Any],
        rev_fact: dict[str, Any],
        rt_fact: dict[str, Any],
        actor_id: str,
        revocation_timing: dict[str, Any] | None = None,
        work_reconciliation: dict[str, Any] | None = None,
        allowed_target_decision_id: str | None = None,
    ) -> dict[str, Any]:
        from services.persona.write_owner import PersonaConcurrentUpdate

        holder: dict[str, Any] = {}
        for _ in range(5):
            def _guard(cur: Any) -> bool:
                cur_st = self.profiles._ensure_state_dict(cur)
                target = next(
                    (
                        r for r in (cur_st.get("lifecycle_recommendations") or [])
                        if isinstance(r, Mapping) and r.get("recommendation_id") == recommendation_id
                    ),
                    None,
                )
                if target is None:
                    raise ToolLifecycleError("recommendation_not_found", 404)
                cur_status = str(target.get("status") or "").strip()
                if cur_status in _TERMINAL_RECOMMENDATION_STATUSES:
                    raise ToolLifecycleError(
                        f"recommendation_already_{cur_status}",
                        409,
                        f"Recommendation {recommendation_id!r} is already terminal ({cur_status}) and cannot be overwritten",
                    )
                bound_req = str(target.get("request_id") or "").strip()
                new_req = str(request_id or "").strip()
                if bound_req and new_req and new_req != bound_req:
                    raise ToolLifecycleError(
                        "recommendation_request_binding_mismatch",
                        409,
                        f"Recommendation {recommendation_id!r} is bound to request_id={bound_req!r}, not {new_req!r}",
                    )
                bound_dec = str(target.get("governance_decision_id") or "").strip()
                recorded_fact = (target.get("facts") or {}).get("decision_recorded") or {}
                recorded_dec = (
                    str(recorded_fact.get("governance_decision_id") or "").strip()
                    if recorded_fact.get("recorded") is True
                    else ""
                )
                clean_dec = str(decision_id or "").strip()
                if recorded_dec and clean_dec and clean_dec != recorded_dec:
                    raise ToolLifecycleError(
                        "recommendation_decision_binding_mismatch",
                        409,
                        f"Recommendation {recommendation_id!r} already recorded decision {recorded_dec!r}, not {clean_dec!r}",
                    )
                if bound_dec and clean_dec and clean_dec != bound_dec:
                    allow_tool_revoke_target = (
                        target.get("action") in {"disable", "revoke"}
                        and allowed_target_decision_id == bound_dec
                    )
                    if not allow_tool_revoke_target:
                        raise ToolLifecycleError(
                            "recommendation_decision_binding_mismatch",
                            409,
                            f"Recommendation {recommendation_id!r} is bound to governance_decision_id={bound_dec!r}, not {clean_dec!r}",
                        )
                return True

            def _upd(cur: Any) -> dict[str, Any]:
                cur_st = self.profiles._ensure_state_dict(cur)
                updated_recs: list[dict[str, Any]] = []
                for item in cur_st.get("lifecycle_recommendations") or []:
                    row = copy.deepcopy(dict(item))
                    if row.get("recommendation_id") == recommendation_id:
                        row["governance_decision_id"] = decision_id
                        if request_id:
                            row["request_id"] = request_id
                        row["status"] = status
                        row["grant_mutated"] = grant_mutated
                        row["facts"] = {
                            "decision_recorded": decision_fact,
                            "profile_revision_submitted": rev_fact,
                            "runtime_readback_verified": rt_fact,
                        }
                        if revocation_timing is not None:
                            row["revocation_timing"] = revocation_timing
                        if work_reconciliation is not None:
                            row["work_reconciliation"] = work_reconciliation
                        row["updated_at"] = _utc_now(self.now)
                        holder["rec"] = copy.deepcopy(row)
                    updated_recs.append(row)
                cur_st["lifecycle_recommendations"] = updated_recs
                _prune_bounded_state(cur_st)
                return {PROFILE_STATE_KEY: cur_st}

            try:
                ok, _ = self.personas.try_metadata_cas(
                    persona_id, guard=_guard, metadata_updates=_upd, actor_id=actor_id
                )
            except PersonaConcurrentUpdate:
                continue
            if ok and "rec" in holder:
                return holder["rec"]
        raise ToolLifecycleError("concurrent_lifecycle_update", 409)

    def _mark_recommendation_terminal_non_mutating(
        self,
        *,
        persona_id: str,
        recommendation_id: str,
        decision_id: str,
        request_id: str | None,
        status: str,
        decision_fact: dict[str, Any],
        actor_id: str,
    ) -> dict[str, Any]:
        return self._persist_recommendation_update(
            persona_id=persona_id,
            recommendation_id=recommendation_id,
            decision_id=decision_id,
            request_id=request_id,
            status=status,
            grant_mutated=False,
            decision_fact=decision_fact,
            rev_fact={"submitted": False, "applied_revision_id": None, "applied_at": None},
            rt_fact={
                "verified": False,
                "effective_revision_id": None,
                "effective_at": None,
                "snapshot_id": None,
                "gateway_verified": False,
            },
            actor_id=actor_id,
        )

    def _try_reconcile_locally_expired_pending_recommendation(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        rec: Mapping[str, Any],
        decision_id: str,
        request_id: str | None,
        actor_id: str,
        now_dt: datetime,
        now_iso: str,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Handle locally determinable expired/consumed pending state when live Governance is unavailable."""
        rid = str(rec.get("recommendation_id") or "")
        cur_state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
        submitted_rev_id = str(
            ((rec.get("facts") or {}).get("profile_revision_submitted") or {}).get("applied_revision_id")
            or ""
        ).strip()
        exp_pending = self.profiles._find_locally_expired_pending_revision(
            cur_state,
            decision_id=decision_id,
            request_id=request_id,
            submitted_rev_id=submitted_rev_id or None,
            now_dt=now_dt,
        )
        if exp_pending is not None:
            exp_binding = (
                exp_pending.get("grant_binding")
                if isinstance(exp_pending.get("grant_binding"), Mapping)
                else {}
            )
            exp_req_id = str(exp_binding.get("request_id") or "").strip() or request_id
            added_tools = [
                str(t).strip()
                for t in ((exp_pending.get("approved_delta") or {}).get("added_tools") or [])
                if str(t).strip()
            ]
            active_grants = (
                exp_pending.get("active_grants")
                if isinstance(exp_pending.get("active_grants"), Mapping)
                else {}
            )
            exp_exclude = sorted(
                {
                    *added_tools,
                    *(str(t).strip() for t in active_grants.keys() if str(t).strip()),
                }
            )
            rev_res = self.profiles._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=decision_id,
                request_id=exp_req_id,
                actor_id=actor_id,
                reason="approval_expired",
                governance_state="approval_expired",
                force_gateway_reconcile=bool(exp_pending.get("gateway_sync") is not None),
                extra_exclude_tools=exp_exclude or None,
            )
            self._mark_recommendation_terminal_non_mutating(
                persona_id=persona_id,
                recommendation_id=rid,
                decision_id=decision_id,
                request_id=exp_req_id,
                status="expired",
                decision_fact={
                    "recorded": True,
                    "governance_decision_id": decision_id,
                    "decision_state": "expired",
                    "decided_at": str(exp_binding.get("decided_at") or now_iso),
                    "decider_id": str(exp_binding.get("actor_id") or actor_id),
                    "rationale": "approval_expired",
                },
                actor_id=actor_id,
            )
            return ("expired", dict(rev_res) if isinstance(rev_res, Mapping) else {})

        cons_kind, cons_info = _inspect_local_decision_consumption(
            cur_state,
            decision_id=decision_id,
            submitted_rev_id=submitted_rev_id,
            now_dt=now_dt,
        )
        if cons_kind in {"revoked_local", "revoked_revision", "consumed_not_active"}:
            return ("consumed", {"cons_kind": cons_kind, "cons_info": cons_info})
        return (None, None)

    def _reject_locally_consumed_decision(
        self,
        *,
        persona_id: str,
        recommendation_id: str,
        decision_id: str,
        request_id: str | None,
        cons_kind: str,
        cons_info: Mapping[str, Any] | None,
        ev: Any,
        now_iso: str,
        actor_id: str,
    ) -> None:
        info = cons_info or {}
        if cons_kind == "revoked_local":
            local_gov_st = str(info.get("governance_state") or "revoked").strip().lower()
        elif cons_kind == "revoked_revision":
            local_gov_st = str(info.get("state") or "revoked").strip().lower()
        else:
            local_gov_st = "superseded"
        term_status = "expired" if local_gov_st in {"expired", "approval_expired"} else "revoked"
        err_reason = (
            "approval_expired"
            if term_status == "expired"
            else ("decision_already_consumed" if cons_kind == "consumed_not_active" else "approval_revoked")
        )
        try:
            self._mark_recommendation_terminal_non_mutating(
                persona_id=persona_id,
                recommendation_id=recommendation_id,
                decision_id=decision_id,
                request_id=request_id,
                status=term_status,
                decision_fact={
                    "recorded": True,
                    "governance_decision_id": decision_id,
                    "decision_state": local_gov_st or term_status,
                    "decided_at": str(info.get("revoked_at") or getattr(ev, "decided_at", "") or now_iso),
                    "decider_id": str(info.get("revoked_by") or getattr(ev, "actor_id", "") or actor_id),
                    "rationale": str(info.get("reason") or info.get("revocation_reason") or "")[
                        :MAX_DECISION_RATIONALE_LENGTH
                    ],
                },
                actor_id=actor_id,
            )
        except ToolLifecycleError:
            pass
        raise ToolLifecycleError(
            err_reason,
            409,
            f"Governance decision {decision_id!r} cannot be re-applied ({local_gov_st or term_status})",
            extra={
                "status": term_status,
                "grant_mutated": False,
                "governance_state": local_gov_st or term_status,
            },
        )

    def _complete_already_active_decision(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        recommendation_id: str,
        action: str,
        rec: Mapping[str, Any],
        decision_id: str,
        request_id: str | None,
        ev: Any,
        st: Mapping[str, Any],
        active_rev_cur: Mapping[str, Any],
        decision_fact: dict[str, Any],
        rev_fact: dict[str, Any],
        rt_fact: dict[str, Any],
        sync_now: bool,
        reason: str | None,
        now_iso: str,
        actor_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str, bool, dict[str, Any] | None]:
        allowed_kinds = frozenset({"tool_replace"}) if action == "replace" else frozenset({"tool_use_grant"})
        if request_id:
            try:
                self.profiles.verify_decision_for_request(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                    decision_id=decision_id,
                    allowed_decision_kinds=allowed_kinds,
                )
            except ToolProfileRevisionError as exc:
                raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc
        cur_dec_fact = (
            dict(decision_fact)
            if decision_fact.get("recorded") is True
            else {
                "recorded": True,
                "governance_decision_id": decision_id,
                "decision_state": "decided",
                "decided_at": str(getattr(ev, "decided_at", "") or now_iso),
                "decider_id": str(getattr(ev, "actor_id", "") or actor_id),
            }
        )
        cur_rev_fact = (
            dict(rev_fact)
            if rev_fact.get("applied_revision_id")
            else {
                "submitted": True,
                "applied_revision_id": str(active_rev_cur.get("revision_id") or ""),
                "applied_at": str(active_rev_cur.get("applied_at") or now_iso),
            }
        )
        cur_rt_fact = dict(rt_fact)
        final_status = "applied_pending_sync"
        work_reconciliation: dict[str, Any] | None = None
        if sync_now:
            fresh_st = st
            fresh_active: Mapping[str, Any] | None = active_rev_cur
            if self.profiles._active_revision_needs_sync_repair(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=fresh_st,
                revision=fresh_active,
            ):
                try:
                    self.profiles.reconcile_pending_active_gateway_sync(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                    )
                except Exception:
                    pass
                fresh_st = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
                fresh_active = _find_revision(fresh_st, fresh_st.get("active_revision"))
            fresh_revoked = (
                fresh_st.get("revoked_decisions")
                if isinstance(fresh_st.get("revoked_decisions"), Mapping)
                else {}
            )
            fresh_grants = (
                _active_non_revoked_grants(
                    fresh_active,
                    revoked_decisions=set(fresh_revoked.keys()),
                    now=self.now(),
                )
                if fresh_active is not None
                else {}
            )
            fresh_active_decs = {
                str(pin.get("governance_decision_id") or "").strip()
                for pin in fresh_grants.values()
                if isinstance(pin, Mapping)
            }
            if fresh_active is None or decision_id in fresh_revoked or decision_id not in fresh_active_decs:
                self._reject_locally_consumed_decision(
                    persona_id=persona_id,
                    recommendation_id=recommendation_id,
                    decision_id=decision_id,
                    request_id=request_id,
                    cons_kind="revoked_local" if decision_id in fresh_revoked else "consumed_not_active",
                    cons_info=(
                        fresh_revoked.get(decision_id)
                        if isinstance(fresh_revoked.get(decision_id), Mapping)
                        else fresh_active
                    ),
                    ev=ev,
                    now_iso=now_iso,
                    actor_id=actor_id,
                )
            assert fresh_active is not None
            if not _is_revision_gateway_verified(fresh_active) or not bool(fresh_active.get("snapshot_id")):
                self._persist_recommendation_update(
                    persona_id=persona_id,
                    recommendation_id=recommendation_id,
                    decision_id=decision_id,
                    request_id=request_id,
                    status="applied_pending_sync",
                    grant_mutated=True,
                    decision_fact=cur_dec_fact,
                    rev_fact=cur_rev_fact,
                    rt_fact=cur_rt_fact,
                    actor_id=actor_id,
                )
                raise ToolLifecycleError(
                    "gateway_sync_unavailable",
                    503,
                    "Active revision containing decision is not yet Gateway-verified; retry to complete sync",
                    extra={
                        "status": "applied_pending_sync",
                        "grant_mutated": True,
                        "gateway_verified": False,
                    },
                )
            cur_rt_fact = {
                "verified": True,
                "effective_revision_id": fresh_active.get("revision_id"),
                "effective_at": str(fresh_active.get("effective_at") or now_iso),
                "snapshot_id": fresh_active.get("snapshot_id"),
                "gateway_verified": True,
            }
            if action == "replace":
                if self._broker_reconciler is not None:
                    work_reconciliation = self._broker_reconciler(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        tool_name=str(rec.get("current_capability") or ""),
                        decision_id=decision_id,
                        reason=reason or "replaced",
                    )
                final_status = "replaced"
            else:
                final_status = "executed"
        return cur_dec_fact, cur_rev_fact, cur_rt_fact, final_status, True, work_reconciliation

    def execute_governance_decision(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        recommendation_id: str,
        body: ExecuteLifecycleDecisionRequest,
        actor_id: str,
    ) -> dict[str, Any]:
        """Execute an owner-confirmed Governance decision for disable/revoke/replace/propose_new_tool."""
        persona = self.profiles._require_ordinary_active_persona(persona_id, tenant_id)
        st = self.profiles._ensure_state_dict(persona)
        rec = next(
            (dict(r) for r in (st.get("lifecycle_recommendations") or [])
             if isinstance(r, Mapping) and r.get("recommendation_id") == recommendation_id),
            None,
        )
        if rec is None:
            raise ToolLifecycleError("recommendation_not_found", 404)

        action = str(rec.get("action") or "")
        if action in {"retain", "deprioritise"}:
            raise ToolLifecycleError(
                "no_governance_execution_for_preference",
                422,
                f"Action {action!r} cannot mutate Governance grants or profile revisions",
            )
        if not tool_lifecycle_apply_enabled() and not (body.emergency_revoke and action in {"disable", "revoke"}):
            raise ToolLifecycleError(
                "tool_lifecycle_apply_disabled",
                503,
                "Tool lifecycle execution is paused by rollback switch",
            )
        if rec.get("risk_clue_only") and not body.emergency_revoke:
            raise ToolLifecycleError(
                "single_failure_risk_clue_only",
                422,
                "Single-failure recommendation is a risk clue only; gather >= 2 real works or issue explicit emergency_revoke",
            )

        cur_status = str(rec.get("status") or "")
        bound_req_id = str(rec.get("request_id") or "").strip()
        bound_dec_id = str(rec.get("governance_decision_id") or "").strip()
        recorded_fact = (rec.get("facts") or {}).get("decision_recorded") or {}
        recorded_dec_id = str(recorded_fact.get("governance_decision_id") or "").strip()
        existing_dec_id = recorded_dec_id or bound_dec_id
        body_req_id = str(body.request_id or "").strip()
        if cur_status == "expired":
            raise ToolLifecycleError(
                "approval_expired",
                409,
                "Governance decision expired; recommendation cannot be executed",
            )
        if cur_status in {"revoked", "replaced", "executed", "rejected"}:
            if existing_dec_id == body.decision_id and (
                not body_req_id or not bound_req_id or body_req_id == bound_req_id
            ):
                return {**rec, "idempotent_replay": True}
            raise ToolLifecycleError(
                f"recommendation_already_{cur_status}",
                409,
                f"Recommendation {recommendation_id!r} is already terminal ({cur_status}) for decision {existing_dec_id!r}",
            )

        if bound_req_id and body_req_id and body_req_id != bound_req_id:
            raise ToolLifecycleError(
                "recommendation_request_binding_mismatch",
                409,
                f"Recommendation {recommendation_id!r} is bound to request_id={bound_req_id!r}, not {body_req_id!r}",
            )
        if recorded_fact.get("recorded") is True and recorded_dec_id and body.decision_id != recorded_dec_id:
            raise ToolLifecycleError(
                "recommendation_decision_binding_mismatch",
                409,
                f"Recommendation {recommendation_id!r} already recorded decision {recorded_dec_id!r}, not {body.decision_id!r}",
            )
        if action in {"replace", "propose_new_tool"} and bound_dec_id and body.decision_id != bound_dec_id:
            raise ToolLifecycleError(
                "recommendation_decision_binding_mismatch",
                409,
                f"Recommendation {recommendation_id!r} is bound to governance_decision_id={bound_dec_id!r}, not {body.decision_id!r}",
            )
        allowed_target_dec_id: str | None = None
        effective_req_id: str | None = body.request_id or (bound_req_id or None)
        if action in {"disable", "revoke"} and bound_dec_id and body.decision_id != bound_dec_id:
            if body.emergency_revoke:
                raise ToolLifecycleError(
                    "recommendation_decision_binding_mismatch",
                    409,
                    f"Recommendation {recommendation_id!r} is bound to governance_decision_id={bound_dec_id!r}, not {body.decision_id!r}",
                )
            from services.governance import approval_targets
            try:
                bind_ev = self.profiles._read_governance_decision(body.decision_id)
            except ToolProfileRevisionError as exc:
                raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc
            if bind_ev.tenant_id != tenant_id or bind_ev.persona_id != persona_id:
                raise ToolLifecycleError("decision_scope_mismatch", 404)
            bind_meta = getattr(bind_ev, "metadata", None)
            bind_scope = approval_targets.grant_scope_of(bind_meta if isinstance(bind_meta, Mapping) else None)
            if (
                bind_scope is not None
                and str(bind_scope.get("decision_kind") or "").strip() == "tool_revoke"
                and str(bind_scope.get("target_decision_id") or "").strip() == bound_dec_id
            ):
                allowed_target_dec_id = bound_dec_id
            else:
                raise ToolLifecycleError(
                    "recommendation_decision_binding_mismatch",
                    409,
                    f"Recommendation {recommendation_id!r} is bound to governance_decision_id={bound_dec_id!r}, not {body.decision_id!r}",
                )

        active_rev_now = str(st.get("active_revision") or "").strip()
        expected_rev = str(body.expected_profile_revision or active_rev_now).strip()
        if body.expected_profile_revision and expected_rev != active_rev_now:
            raise ToolLifecycleError(
                "stale_profile_revision",
                409,
                f"expected_profile_revision={expected_rev!r} does not match current active_revision={active_rev_now!r}; re-read current profile and reconfirm before applying",
                extra={
                    "expected_profile_revision": expected_rev,
                    "current_active_revision": active_rev_now,
                    "repair_action": "reread_current_profile_and_reconfirm",
                    "grant_mutated": False,
                },
            )

        now_iso = _utc_now(self.now)
        decision_fact = copy.deepcopy((rec.get("facts") or {}).get("decision_recorded") or {})
        rev_fact = copy.deepcopy((rec.get("facts") or {}).get("profile_revision_submitted") or {})
        rt_fact = copy.deepcopy((rec.get("facts") or {}).get("runtime_readback_verified") or {})
        revocation_timing: dict[str, Any] | None = None
        work_reconciliation: dict[str, Any] | None = None
        final_status = str(rec.get("status") or "submitted")
        grant_mutated = False

        if action in {"disable", "revoke"}:
            rejected_ev = None
            if not body.emergency_revoke:
                try:
                    ev = self.profiles._read_governance_decision(body.decision_id)
                except ToolProfileRevisionError as exc:
                    raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc
                if ev.tenant_id != tenant_id or ev.persona_id != persona_id:
                    raise ToolLifecycleError("decision_scope_mismatch", 404)
                if ev.decision == "rejected":
                    rejected_ev = ev
            if rejected_ev is not None:
                decision_fact = {
                    "recorded": True,
                    "governance_decision_id": body.decision_id,
                    "decision_state": "rejected",
                    "decided_at": str(rejected_ev.decided_at or now_iso),
                    "decider_id": str(rejected_ev.actor_id or ""),
                    "rationale": str(rejected_ev.rationale or "")[:MAX_DECISION_RATIONALE_LENGTH],
                }
                final_status = "rejected"
                grant_mutated = False
            else:
                if not body.emergency_revoke:
                    from services.governance import approval_targets

                    cur_tool = str(rec.get("current_capability") or "").strip()
                    cur_ver = str(rec.get("current_version") or "").strip()
                    ev_meta = getattr(ev, "metadata", None)
                    ev_scope = approval_targets.grant_scope_of(ev_meta if isinstance(ev_meta, Mapping) else None)
                    if isinstance(ev_scope, Mapping):
                        dec_kind = str(ev_scope.get("decision_kind") or "").strip()
                        if dec_kind in {"tool_use_grant", "tool_replace"}:
                            scope_pins = _extract_tool_pins_from_grant_scope(
                                ev_scope,
                                decision_id=body.decision_id,
                                expires_at=str(ev.expires_at or ""),
                            )
                            if cur_tool not in scope_pins:
                                raise ToolLifecycleError(
                                    "decision_version_mismatch",
                                    422,
                                    f"Decision {body.decision_id!r} covers tools {sorted(scope_pins.keys())!r}, not {cur_tool!r}",
                                )
                            pin_ver = str(scope_pins[cur_tool].get("tool_version") or "").strip()
                            if (
                                cur_ver
                                and cur_ver.lower() != "unknown"
                                and pin_ver
                                and pin_ver.lower() != "unknown"
                                and pin_ver != cur_ver
                            ):
                                raise ToolLifecycleError(
                                    "decision_version_mismatch",
                                    422,
                                    f"Decision {body.decision_id!r} binds {cur_tool}@{pin_ver}, not {cur_tool}@{cur_ver}",
                                )
                        elif dec_kind == "tool_revoke":
                            rev_tools = [str(t).strip() for t in (ev_scope.get("revoked_tools") or []) if str(t).strip()]
                            if rev_tools and cur_tool not in rev_tools:
                                raise ToolLifecycleError(
                                    "decision_version_mismatch",
                                    422,
                                    f"tool_revoke decision {body.decision_id!r} targets {rev_tools!r}, not {cur_tool!r}",
                                )
                            tgt_dec_id = str(ev_scope.get("target_decision_id") or "").strip()
                            if tgt_dec_id and cur_ver and cur_ver.lower() != "unknown":
                                tgt_ver = ""
                                try:
                                    tgt_ev = self.profiles._read_governance_decision(tgt_dec_id)
                                    tgt_meta = getattr(tgt_ev, "metadata", None)
                                    tgt_scope = approval_targets.grant_scope_of(
                                        tgt_meta if isinstance(tgt_meta, Mapping) else None
                                    )
                                    if isinstance(tgt_scope, Mapping):
                                        tgt_pins = _extract_tool_pins_from_grant_scope(
                                            tgt_scope,
                                            decision_id=tgt_dec_id,
                                            expires_at=str(tgt_ev.expires_at or ""),
                                        )
                                        if cur_tool in tgt_pins:
                                            tgt_ver = str(tgt_pins[cur_tool].get("tool_version") or "").strip()
                                except ToolProfileRevisionError:
                                    tgt_ver = ""
                                if not tgt_ver:
                                    cur_active = _find_revision(st, st.get("active_revision"))
                                    cur_pin = (cur_active or {}).get("active_grants", {}).get(cur_tool)
                                    if isinstance(cur_pin, Mapping) and str(cur_pin.get("governance_decision_id") or "").strip() == tgt_dec_id:
                                        tgt_ver = str(cur_pin.get("tool_version") or "").strip()
                                if tgt_ver and tgt_ver.lower() != "unknown" and tgt_ver != cur_ver:
                                    raise ToolLifecycleError(
                                        "decision_version_mismatch",
                                        422,
                                        f"tool_revoke target decision {tgt_dec_id!r} binds {cur_tool}@{tgt_ver}, not {cur_tool}@{cur_ver}",
                                    )
                try:
                    rev_res = self.profiles.reconcile_revocation(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=body.decision_id,
                        actor_id=actor_id,
                        reason=body.reason or f"lifecycle_{action}:{recommendation_id}",
                        emergency_revoke=body.emergency_revoke,
                        policy_sla_seconds=body.policy_sla_seconds,
                        last_allowed_at=body.last_allowed_at,
                        first_denied_at=body.first_denied_at,
                    )
                except ToolProfileRevisionError as exc:
                    raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc

                gw_sync_status = str(rev_res.get("gateway_sync_status") or "")
                rt_verified = gw_sync_status in {"synced", "not_needed"}
                gw_verified = gw_sync_status == "synced"
                revocation_timing = rev_res.get("revocation_timing")
                decision_fact = {
                    "recorded": True,
                    "governance_decision_id": body.decision_id,
                    "decision_state": rev_res.get("governance_state"),
                    "decided_at": (revocation_timing or {}).get("revoked_at") or now_iso,
                    "decider_id": actor_id,
                }
                rev_fact = {
                    "submitted": True,
                    "applied_revision_id": rev_res.get("active_revision"),
                    "applied_at": now_iso,
                }
                rt_fact = {
                    "verified": rt_verified,
                    "effective_revision_id": rev_res.get("active_revision"),
                    "effective_at": (revocation_timing or {}).get("effective_at") or now_iso,
                    "snapshot_id": rev_res.get("snapshot_id"),
                    "gateway_verified": gw_verified,
                    "gateway_sync_status": gw_sync_status,
                }
                if self._broker_reconciler is not None:
                    work_reconciliation = self._broker_reconciler(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        tool_name=str(rec.get("current_capability") or ""),
                        decision_id=rev_res.get("decision_id") or body.decision_id,
                        reason=body.reason or action,
                    )
                if not rt_verified:
                    self._persist_recommendation_update(
                        persona_id=persona_id,
                        recommendation_id=recommendation_id,
                        decision_id=body.decision_id,
                        request_id=effective_req_id,
                        status="revoked_pending_sync",
                        grant_mutated=True,
                        decision_fact=decision_fact,
                        rev_fact=rev_fact,
                        rt_fact=rt_fact,
                        actor_id=actor_id,
                        revocation_timing=revocation_timing,
                        work_reconciliation=work_reconciliation,
                        allowed_target_decision_id=allowed_target_dec_id,
                    )
                    raise ToolLifecycleError(
                        "gateway_sync_unavailable",
                        503,
                        "Local revocation committed, but Gateway sync/readback is not yet verified; retry to complete sync",
                        extra={
                            "status": "revoked_pending_sync",
                            "grant_mutated": True,
                            "active_revision": rev_res.get("active_revision"),
                            "gateway_verified": False,
                            "gateway_sync_status": gw_sync_status,
                        },
                    )
                final_status = "revoked"
                grant_mutated = True

        elif action == "replace":
            req_id = str(body.request_id or rec.get("request_id") or "").strip()
            req_record: Mapping[str, Any] | None = None
            if req_id:
                try:
                    req_record = self.requests.get(persona_id=persona_id, tenant_id=tenant_id, request_id=req_id)
                except Exception as exc:
                    raise ToolLifecycleError("request_not_found", 404, f"Linked request {req_id!r} not found") from exc
                if (
                    not isinstance(req_record, Mapping)
                    or str(req_record.get("tenant_id") or "") != tenant_id
                    or str(req_record.get("persona_id") or "") != persona_id
                ):
                    raise ToolLifecycleError("request_not_found", 404, f"Linked request {req_id!r} not found")
                canonical_req_dec = str(req_record.get("governance_decision_id") or "").strip()
                if canonical_req_dec != body.decision_id:
                    raise ToolLifecycleError(
                        "decision_request_binding_mismatch",
                        422,
                        f"decision_id={body.decision_id!r} does not match ToolCapabilityRequest "
                        f"{req_id!r} canonical governance_decision_id={canonical_req_dec!r}",
                    )
            rejected_ev = None
            try:
                ev = self.profiles._read_governance_decision(body.decision_id)
            except ToolProfileRevisionError as exc:
                if exc.reason in {"approval_unavailable", "governance_unavailable"}:
                    local_kind, local_data = self._try_reconcile_locally_expired_pending_recommendation(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        rec=rec,
                        decision_id=body.decision_id,
                        request_id=req_id or None,
                        actor_id=actor_id,
                        now_dt=self.now(),
                        now_iso=now_iso,
                    )
                    if local_kind == "expired":
                        exp_extra: dict[str, Any] = {"status": "expired", "grant_mutated": False}
                        gw_st = str((local_data or {}).get("gateway_sync_status") or "")
                        if gw_st and gw_st != "not_needed":
                            exp_extra["gateway_sync_status"] = gw_st
                            exp_extra["gateway_verified"] = gw_st == "synced"
                        raise ToolLifecycleError(
                            "approval_expired",
                            409,
                            "Governance approval expired; pending revision revoked",
                            exp_extra,
                        ) from exc
                    if local_kind == "consumed" and isinstance(local_data, Mapping):
                        self._reject_locally_consumed_decision(
                            persona_id=persona_id,
                            recommendation_id=recommendation_id,
                            decision_id=body.decision_id,
                            request_id=req_id or None,
                            cons_kind=str(local_data.get("cons_kind") or "revoked_local"),
                            cons_info=local_data.get("cons_info") if isinstance(local_data.get("cons_info"), Mapping) else None,
                            ev=None,
                            now_iso=now_iso,
                            actor_id=actor_id,
                        )
                raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc
            if ev.tenant_id != tenant_id or ev.persona_id != persona_id:
                raise ToolLifecycleError("decision_scope_mismatch", 404)
            if ev.decision == "rejected":
                rejected_ev = ev
            if rejected_ev is not None:
                decision_fact = {
                    "recorded": True,
                    "governance_decision_id": body.decision_id,
                    "decision_state": "rejected",
                    "decided_at": str(rejected_ev.decided_at or now_iso),
                    "decider_id": str(rejected_ev.actor_id or ""),
                    "rationale": str(rejected_ev.rationale or "")[:MAX_DECISION_RATIONALE_LENGTH],
                }
                final_status = "rejected"
                grant_mutated = False
            else:
                canary = rec.get("canary") if isinstance(rec.get("canary"), Mapping) else None
                if canary is None:
                    raise ToolLifecycleError(
                        "canary_verification_required",
                        422,
                        "Replacement requires a passing bounded approved connector canary before cutover",
                    )
                if canary.get("status") == "blocked":
                    raise ToolLifecycleError(
                        "candidate_canary_blocked",
                        422,
                        "Blocked replacement candidate cannot be cut over",
                    )
                if canary.get("status") != "canary_passed" or canary.get("eligible_for_cutover") is not True:
                    raise ToolLifecycleError(
                        "candidate_canary_not_passed",
                        422,
                        f"Replacement candidate canary is in state {canary.get('status')!r}, not canary_passed",
                    )
                if not req_id:
                    raise ToolLifecycleError("request_id_required", 422, "Linked P1 request_id is required for tool replacement")
                assert req_record is not None
                req_status = str(req_record.get("status") or "").strip().lower()
                if req_status in TERMINAL_REQUEST_STATES:
                    _tombstone_pending_revision_for_request_or_decision(
                        self.profiles,
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=req_id,
                        decision_id=body.decision_id,
                        actor_id=actor_id,
                        reason=f"request_{req_status}",
                        governance_state=req_status,
                    )
                    term_status = _recommendation_terminal_status_for_request(req_status)
                    self._mark_recommendation_terminal_non_mutating(
                        persona_id=persona_id,
                        recommendation_id=recommendation_id,
                        decision_id=body.decision_id,
                        request_id=req_id,
                        status=term_status,
                        decision_fact={
                            "recorded": True,
                            "governance_decision_id": body.decision_id,
                            "decision_state": req_status,
                            "request_status": req_status,
                            "decided_at": str(req_record.get("updated_at") or ev.decided_at or now_iso),
                            "decider_id": str(ev.actor_id or ""),
                            "rationale": str(req_record.get("governance_rationale") or ev.rationale or "")[:MAX_DECISION_RATIONALE_LENGTH],
                        },
                        actor_id=actor_id,
                    )
                    raise ToolLifecycleError(
                        f"request_{req_status}",
                        409,
                        f"ToolCapabilityRequest {req_id!r} is in terminal status {req_status!r} and cannot be executed",
                        extra={"request_status": req_status, "status": term_status, "grant_mutated": False},
                    )
                from services.governance import approval_targets

                ev_meta = getattr(ev, "metadata", None)
                grant_scope = approval_targets.grant_scope_of(ev_meta if isinstance(ev_meta, Mapping) else None)
                if not isinstance(grant_scope, Mapping):
                    raise ToolLifecycleError(
                        "grant_scope_missing",
                        422,
                        "Governance approval is missing locked grant_scope binding",
                    )
                submitted_rev_id = str(rev_fact.get("applied_revision_id") or "").strip()
                cons_kind, cons_info = _inspect_local_decision_consumption(
                    st,
                    decision_id=body.decision_id,
                    submitted_rev_id=submitted_rev_id,
                    now_dt=self.now(),
                )
                if cons_kind in {"revoked_local", "revoked_revision", "consumed_not_active"}:
                    self._reject_locally_consumed_decision(
                        persona_id=persona_id,
                        recommendation_id=recommendation_id,
                        decision_id=body.decision_id,
                        request_id=req_id,
                        cons_kind=cons_kind,
                        cons_info=cons_info,
                        ev=ev,
                        now_iso=now_iso,
                        actor_id=actor_id,
                    )
                if cons_kind == "already_active_on_current" and cons_info is not None:
                    (
                        decision_fact,
                        rev_fact,
                        rt_fact,
                        final_status,
                        grant_mutated,
                        work_reconciliation,
                    ) = self._complete_already_active_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        recommendation_id=recommendation_id,
                        action=action,
                        rec=rec,
                        decision_id=body.decision_id,
                        request_id=req_id,
                        ev=ev,
                        st=st,
                        active_rev_cur=cons_info,
                        decision_fact=decision_fact,
                        rev_fact=rev_fact,
                        rt_fact=rt_fact,
                        sync_now=body.sync_now,
                        reason=body.reason,
                        now_iso=now_iso,
                        actor_id=actor_id,
                    )
                else:
                    if not body.expected_profile_revision and _should_enforce_rec_expected_revision(
                        rec, st, submitted_rev_id
                    ):
                        rec_expected_rev = str(rec.get("expected_profile_revision") or "").strip()
                        if rec_expected_rev and rec_expected_rev != active_rev_now:
                            raise ToolLifecycleError(
                                "stale_profile_revision",
                                409,
                                f"Recommendation {recommendation_id!r} expected_profile_revision={rec_expected_rev!r} "
                                f"does not match current active_revision={active_rev_now!r}; re-read current profile and reconfirm before applying",
                                extra={
                                    "expected_profile_revision": rec_expected_rev,
                                    "current_active_revision": active_rev_now,
                                    "repair_action": "reread_current_profile_and_reconfirm",
                                    "grant_mutated": False,
                                },
                            )
                        if rec_expected_rev:
                            expected_rev = rec_expected_rev
                    active_rev_obj = _find_revision(st, st.get("active_revision"))
                    active_grants_now = (
                        _active_non_revoked_grants(
                            active_rev_obj,
                            revoked_decisions=set((st.get("revoked_decisions") or {}).keys()),
                            now=self.now(),
                        )
                        if active_rev_obj is not None
                        else {}
                    )
                    _validate_replace_alignment(
                        rec=rec,
                        canary=canary,
                        grant_scope=grant_scope,
                        decision_id=body.decision_id,
                        expires_at=str(ev.expires_at or ""),
                        active_grants=active_grants_now,
                    )
                    try:
                        applied_rev, _ = self.profiles.apply_replacement_decision(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            request_id=req_id,
                            decision_id=body.decision_id,
                            expected_base_revision=expected_rev,
                            actor_id=actor_id,
                        )
                    except ToolProfileRevisionError as exc:
                        raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc

                    binding = applied_rev.get("grant_binding") if isinstance(applied_rev.get("grant_binding"), Mapping) else {}
                    decision_fact = {
                        "recorded": True,
                        "governance_decision_id": body.decision_id,
                        "decision_state": "decided",
                        "decided_at": str(binding.get("decided_at") or now_iso),
                        "decider_id": str(binding.get("actor_id") or actor_id),
                    }
                    rev_fact = {
                        "submitted": True,
                        "applied_revision_id": applied_rev["revision_id"],
                        "applied_at": str(applied_rev.get("applied_at") or now_iso),
                    }
                    final_status = "applied_pending_sync"
                    grant_mutated = True

                    if body.sync_now:
                        try:
                            synced_rev = self.profiles.sync_and_activate_revision(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                revision_id=applied_rev["revision_id"],
                                decision_id=body.decision_id,
                                actor_id=actor_id,
                            )
                        except ToolProfileRevisionError as exc:
                            sync_req_st = str(exc.extra.get("request_status") or "").strip().lower()
                            if sync_req_st in TERMINAL_REQUEST_STATES:
                                term_status = _recommendation_terminal_status_for_request(sync_req_st)
                                try:
                                    self._mark_recommendation_terminal_non_mutating(
                                        persona_id=persona_id,
                                        recommendation_id=recommendation_id,
                                        decision_id=body.decision_id,
                                        request_id=req_id,
                                        status=term_status,
                                        decision_fact={
                                            "recorded": True,
                                            "governance_decision_id": body.decision_id,
                                            "decision_state": sync_req_st,
                                            "request_status": sync_req_st,
                                            "decided_at": now_iso,
                                            "decider_id": actor_id,
                                        },
                                        actor_id=actor_id,
                                    )
                                except ToolLifecycleError:
                                    pass
                                raise ToolLifecycleError(
                                    exc.reason,
                                    409,
                                    exc.detail,
                                    {
                                        **exc.extra,
                                        "request_status": sync_req_st,
                                        "status": term_status,
                                        "grant_mutated": False,
                                    },
                                ) from exc
                            if exc.reason in {
                                "approval_revoked_during_sync",
                                "approval_expired_during_sync",
                                "approval_superseded_during_sync",
                            }:
                                term_status = (
                                    "expired"
                                    if exc.reason == "approval_expired_during_sync"
                                    else "revoked"
                                )
                                try:
                                    self._mark_recommendation_terminal_non_mutating(
                                        persona_id=persona_id,
                                        recommendation_id=recommendation_id,
                                        decision_id=body.decision_id,
                                        request_id=req_id,
                                        status=term_status,
                                        decision_fact={
                                            "recorded": True,
                                            "governance_decision_id": body.decision_id,
                                            "decision_state": term_status,
                                            "decided_at": now_iso,
                                            "decider_id": actor_id,
                                        },
                                        actor_id=actor_id,
                                    )
                                except ToolLifecycleError:
                                    pass
                                raise ToolLifecycleError(
                                    exc.reason,
                                    409,
                                    exc.detail,
                                    {
                                        **exc.extra,
                                        "status": term_status,
                                        "grant_mutated": False,
                                    },
                                ) from exc
                            if exc.reason == "gateway_sync_unavailable":
                                self._persist_recommendation_update(
                                    persona_id=persona_id,
                                    recommendation_id=recommendation_id,
                                    decision_id=body.decision_id,
                                    request_id=req_id,
                                    status="applied_pending_sync",
                                    grant_mutated=True,
                                    decision_fact=decision_fact,
                                    rev_fact=rev_fact,
                                    rt_fact=rt_fact,
                                    actor_id=actor_id,
                                )
                                raise ToolLifecycleError(
                                    exc.reason,
                                    exc.status_code,
                                    exc.detail,
                                    {
                                        **exc.extra,
                                        "status": "applied_pending_sync",
                                        "grant_mutated": True,
                                        "gateway_verified": False,
                                    },
                                ) from exc
                            raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc
                        rt_fact = {
                            "verified": bool(synced_rev.get("effective") is True),
                            "effective_revision_id": synced_rev.get("active_revision"),
                            "effective_at": str(synced_rev.get("effective_at") or now_iso),
                            "snapshot_id": synced_rev.get("snapshot_id"),
                            "gateway_verified": True,
                        }
                        if self._broker_reconciler is not None:
                            work_reconciliation = self._broker_reconciler(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                tool_name=str(rec.get("current_capability") or ""),
                                decision_id=body.decision_id,
                                reason=body.reason or "replaced",
                            )
                        final_status = "replaced"

        elif action == "propose_new_tool":
            req_id = str(body.request_id or rec.get("request_id") or "").strip()
            req_record: Mapping[str, Any] | None = None
            if req_id:
                try:
                    req_record = self.requests.get(persona_id=persona_id, tenant_id=tenant_id, request_id=req_id)
                except Exception as exc:
                    raise ToolLifecycleError("request_not_found", 404, f"Linked request {req_id!r} not found") from exc
                if (
                    not isinstance(req_record, Mapping)
                    or str(req_record.get("tenant_id") or "") != tenant_id
                    or str(req_record.get("persona_id") or "") != persona_id
                ):
                    raise ToolLifecycleError("request_not_found", 404, f"Linked request {req_id!r} not found")
                canonical_req_dec = str(req_record.get("governance_decision_id") or "").strip()
                if canonical_req_dec != body.decision_id:
                    raise ToolLifecycleError(
                        "decision_request_binding_mismatch",
                        422,
                        f"decision_id={body.decision_id!r} does not match ToolCapabilityRequest "
                        f"{req_id!r} canonical governance_decision_id={canonical_req_dec!r}",
                    )
            # Check Governance decision first so a rejected recommendation lacking request_id records clean rejection.
            try:
                ev = self.profiles._read_governance_decision(body.decision_id)
            except ToolProfileRevisionError as exc:
                if exc.reason in {"approval_unavailable", "governance_unavailable"}:
                    local_kind, local_data = self._try_reconcile_locally_expired_pending_recommendation(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        rec=rec,
                        decision_id=body.decision_id,
                        request_id=req_id or None,
                        actor_id=actor_id,
                        now_dt=self.now(),
                        now_iso=now_iso,
                    )
                    if local_kind == "expired":
                        exp_extra: dict[str, Any] = {"status": "expired", "grant_mutated": False}
                        gw_st = str((local_data or {}).get("gateway_sync_status") or "")
                        if gw_st and gw_st != "not_needed":
                            exp_extra["gateway_sync_status"] = gw_st
                            exp_extra["gateway_verified"] = gw_st == "synced"
                        raise ToolLifecycleError(
                            "approval_expired",
                            409,
                            "Governance approval expired; pending revision revoked",
                            exp_extra,
                        ) from exc
                    if local_kind == "consumed" and isinstance(local_data, Mapping):
                        self._reject_locally_consumed_decision(
                            persona_id=persona_id,
                            recommendation_id=recommendation_id,
                            decision_id=body.decision_id,
                            request_id=req_id or None,
                            cons_kind=str(local_data.get("cons_kind") or "revoked_local"),
                            cons_info=local_data.get("cons_info") if isinstance(local_data.get("cons_info"), Mapping) else None,
                            ev=None,
                            now_iso=now_iso,
                            actor_id=actor_id,
                        )
                raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc
            if ev.tenant_id != tenant_id or ev.persona_id != persona_id:
                raise ToolLifecycleError("decision_scope_mismatch", 404)
            if ev.decision == "rejected":
                decision_fact = {
                    "recorded": True,
                    "governance_decision_id": body.decision_id,
                    "decision_state": "rejected",
                    "decided_at": str(ev.decided_at or now_iso),
                    "decider_id": str(ev.actor_id or ""),
                    "rationale": str(ev.rationale or "")[:MAX_DECISION_RATIONALE_LENGTH],
                }
                final_status = "rejected"
                grant_mutated = False
            else:
                if not req_id:
                    raise ToolLifecycleError("request_id_required", 422, "Linked P1 request_id is required for propose_new_tool")
                assert req_record is not None
                req_status = str(req_record.get("status") or "").strip().lower()
                if req_status in TERMINAL_REQUEST_STATES:
                    _tombstone_pending_revision_for_request_or_decision(
                        self.profiles,
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=req_id,
                        decision_id=body.decision_id,
                        actor_id=actor_id,
                        reason=f"request_{req_status}",
                        governance_state=req_status,
                    )
                    term_status = _recommendation_terminal_status_for_request(req_status)
                    self._mark_recommendation_terminal_non_mutating(
                        persona_id=persona_id,
                        recommendation_id=recommendation_id,
                        decision_id=body.decision_id,
                        request_id=req_id,
                        status=term_status,
                        decision_fact={
                            "recorded": True,
                            "governance_decision_id": body.decision_id,
                            "decision_state": req_status,
                            "request_status": req_status,
                            "decided_at": str(req_record.get("updated_at") or ev.decided_at or now_iso),
                            "decider_id": str(ev.actor_id or ""),
                            "rationale": str(req_record.get("governance_rationale") or ev.rationale or "")[:MAX_DECISION_RATIONALE_LENGTH],
                        },
                        actor_id=actor_id,
                    )
                    raise ToolLifecycleError(
                        f"request_{req_status}",
                        409,
                        f"ToolCapabilityRequest {req_id!r} is in terminal status {req_status!r} and cannot be executed",
                        extra={"request_status": req_status, "status": term_status, "grant_mutated": False},
                    )
                from services.governance import approval_targets

                ev_meta = getattr(ev, "metadata", None)
                grant_scope = approval_targets.grant_scope_of(ev_meta if isinstance(ev_meta, Mapping) else None)
                if isinstance(grant_scope, Mapping):
                    rec_cand_tool, rec_cand_ver = _parse_candidate_ref(rec.get("candidate_ref"))
                    approved_pins = _extract_tool_pins_from_grant_scope(
                        grant_scope,
                        decision_id=body.decision_id,
                        expires_at=str(ev.expires_at or ""),
                    )
                    if set(approved_pins.keys()) != {rec_cand_tool}:
                        raise ToolLifecycleError(
                            "candidate_grant_scope_mismatch",
                            422,
                            f"Governance approved granted_tools {sorted(approved_pins.keys())!r} does not match candidate tool {rec_cand_tool!r}",
                        )
                    if rec_cand_ver and str(approved_pins[rec_cand_tool].get("tool_version") or "").strip() != rec_cand_ver:
                        raise ToolLifecycleError(
                            "candidate_grant_scope_mismatch",
                            422,
                            f"Governance approved version {approved_pins[rec_cand_tool].get('tool_version')!r} does not match candidate_ref version {rec_cand_ver!r}",
                        )
                submitted_rev_id = str(rev_fact.get("applied_revision_id") or "").strip()
                cons_kind, cons_info = _inspect_local_decision_consumption(
                    st,
                    decision_id=body.decision_id,
                    submitted_rev_id=submitted_rev_id,
                    now_dt=self.now(),
                )
                if cons_kind in {"revoked_local", "revoked_revision", "consumed_not_active"}:
                    self._reject_locally_consumed_decision(
                        persona_id=persona_id,
                        recommendation_id=recommendation_id,
                        decision_id=body.decision_id,
                        request_id=req_id,
                        cons_kind=cons_kind,
                        cons_info=cons_info,
                        ev=ev,
                        now_iso=now_iso,
                        actor_id=actor_id,
                    )
                if cons_kind == "already_active_on_current" and cons_info is not None:
                    (
                        decision_fact,
                        rev_fact,
                        rt_fact,
                        final_status,
                        grant_mutated,
                        work_reconciliation,
                    ) = self._complete_already_active_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        recommendation_id=recommendation_id,
                        action=action,
                        rec=rec,
                        decision_id=body.decision_id,
                        request_id=req_id,
                        ev=ev,
                        st=st,
                        active_rev_cur=cons_info,
                        decision_fact=decision_fact,
                        rev_fact=rev_fact,
                        rt_fact=rt_fact,
                        sync_now=body.sync_now,
                        reason=body.reason,
                        now_iso=now_iso,
                        actor_id=actor_id,
                    )
                else:
                    if not body.expected_profile_revision and _should_enforce_rec_expected_revision(
                        rec, st, submitted_rev_id
                    ):
                        rec_expected_rev = str(rec.get("expected_profile_revision") or "").strip()
                        if rec_expected_rev and rec_expected_rev != active_rev_now:
                            raise ToolLifecycleError(
                                "stale_profile_revision",
                                409,
                                f"Recommendation {recommendation_id!r} expected_profile_revision={rec_expected_rev!r} "
                                f"does not match current active_revision={active_rev_now!r}; re-read current profile and reconfirm before applying",
                                extra={
                                    "expected_profile_revision": rec_expected_rev,
                                    "current_active_revision": active_rev_now,
                                    "repair_action": "reread_current_profile_and_reconfirm",
                                    "grant_mutated": False,
                                },
                            )
                        if rec_expected_rev:
                            expected_rev = rec_expected_rev
                    try:
                        applied_rev, _ = self.profiles.apply_approved_decision(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            request_id=req_id,
                            decision_id=body.decision_id,
                            expected_base_revision=expected_rev,
                            actor_id=actor_id,
                        )
                    except ToolProfileRevisionError as exc:
                        raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc
                    binding = applied_rev.get("grant_binding") if isinstance(applied_rev.get("grant_binding"), Mapping) else {}
                    decision_fact = {
                        "recorded": True,
                        "governance_decision_id": body.decision_id,
                        "decision_state": "decided",
                        "decided_at": str(binding.get("decided_at") or now_iso),
                        "decider_id": str(binding.get("actor_id") or actor_id),
                    }
                    rev_fact = {
                        "submitted": True,
                        "applied_revision_id": applied_rev["revision_id"],
                        "applied_at": str(applied_rev.get("applied_at") or now_iso),
                    }
                    final_status = "applied_pending_sync"
                    grant_mutated = True
                    if body.sync_now:
                        try:
                            synced_rev = self.profiles.sync_and_activate_revision(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                revision_id=applied_rev["revision_id"],
                                decision_id=body.decision_id,
                                actor_id=actor_id,
                            )
                        except ToolProfileRevisionError as exc:
                            sync_req_st = str(exc.extra.get("request_status") or "").strip().lower()
                            if sync_req_st in TERMINAL_REQUEST_STATES:
                                term_status = _recommendation_terminal_status_for_request(sync_req_st)
                                try:
                                    self._mark_recommendation_terminal_non_mutating(
                                        persona_id=persona_id,
                                        recommendation_id=recommendation_id,
                                        decision_id=body.decision_id,
                                        request_id=req_id,
                                        status=term_status,
                                        decision_fact={
                                            "recorded": True,
                                            "governance_decision_id": body.decision_id,
                                            "decision_state": sync_req_st,
                                            "request_status": sync_req_st,
                                            "decided_at": now_iso,
                                            "decider_id": actor_id,
                                        },
                                        actor_id=actor_id,
                                    )
                                except ToolLifecycleError:
                                    pass
                                raise ToolLifecycleError(
                                    exc.reason,
                                    409,
                                    exc.detail,
                                    {
                                        **exc.extra,
                                        "request_status": sync_req_st,
                                        "status": term_status,
                                        "grant_mutated": False,
                                    },
                                ) from exc
                            if exc.reason in {
                                "approval_revoked_during_sync",
                                "approval_expired_during_sync",
                                "approval_superseded_during_sync",
                            }:
                                term_status = (
                                    "expired"
                                    if exc.reason == "approval_expired_during_sync"
                                    else "revoked"
                                )
                                try:
                                    self._mark_recommendation_terminal_non_mutating(
                                        persona_id=persona_id,
                                        recommendation_id=recommendation_id,
                                        decision_id=body.decision_id,
                                        request_id=req_id,
                                        status=term_status,
                                        decision_fact={
                                            "recorded": True,
                                            "governance_decision_id": body.decision_id,
                                            "decision_state": term_status,
                                            "decided_at": now_iso,
                                            "decider_id": actor_id,
                                        },
                                        actor_id=actor_id,
                                    )
                                except ToolLifecycleError:
                                    pass
                                raise ToolLifecycleError(
                                    exc.reason,
                                    409,
                                    exc.detail,
                                    {
                                        **exc.extra,
                                        "status": term_status,
                                        "grant_mutated": False,
                                    },
                                ) from exc
                            if exc.reason == "gateway_sync_unavailable":
                                self._persist_recommendation_update(
                                    persona_id=persona_id,
                                    recommendation_id=recommendation_id,
                                    decision_id=body.decision_id,
                                    request_id=req_id,
                                    status="applied_pending_sync",
                                    grant_mutated=True,
                                    decision_fact=decision_fact,
                                    rev_fact=rev_fact,
                                    rt_fact=rt_fact,
                                    actor_id=actor_id,
                                )
                                raise ToolLifecycleError(
                                    exc.reason,
                                    exc.status_code,
                                    exc.detail,
                                    {
                                        **exc.extra,
                                        "status": "applied_pending_sync",
                                        "grant_mutated": True,
                                        "gateway_verified": False,
                                    },
                                ) from exc
                            raise ToolLifecycleError(exc.reason, exc.status_code, exc.detail, exc.extra) from exc
                        rt_fact = {
                            "verified": bool(synced_rev.get("effective") is True),
                            "effective_revision_id": synced_rev.get("active_revision"),
                            "effective_at": str(synced_rev.get("effective_at") or now_iso),
                            "snapshot_id": synced_rev.get("snapshot_id"),
                            "gateway_verified": True,
                        }
                        final_status = "executed"

        updated_rec = self._persist_recommendation_update(
            persona_id=persona_id,
            recommendation_id=recommendation_id,
            decision_id=body.decision_id,
            request_id=effective_req_id,
            status=final_status,
            grant_mutated=grant_mutated,
            decision_fact=decision_fact,
            rev_fact=rev_fact,
            rt_fact=rt_fact,
            actor_id=actor_id,
            revocation_timing=revocation_timing,
            work_reconciliation=work_reconciliation,
            allowed_target_decision_id=allowed_target_dec_id,
        )
        return {**updated_rec, "idempotent_replay": False}

    def reconcile_governance_decisions(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        recommendation_id: str | None = None,
        sync_now: bool = True,
        policy_sla_seconds: float = 60.0,
        _skip_measurement_producer: bool = False,
    ) -> dict[str, Any]:
        """Governance decision consumer: reconcile actionable recommendations back to tool_profile_revisions."""
        from services.governance import approval_targets

        self.profiles._require_ordinary_active_persona(persona_id, tenant_id)
        if not tool_lifecycle_apply_enabled():
            raise ToolLifecycleError(
                "tool_lifecycle_apply_disabled",
                503,
                "Tool lifecycle execution is paused by rollback switch",
            )
        if (
            not _skip_measurement_producer
            and recommendation_id is None
            and self.measurements is not None
            and (id(self), str(persona_id)) not in getattr(_MEASUREMENT_PRODUCER_GUARD, "active_keys", set())
        ):
            try:
                self.produce_recommendations_from_measurements(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                )
            except (ToolLifecycleError, ToolProfileRevisionError) as exc:
                if exc.reason not in _PRODUCER_NONBLOCKING_REASONS:
                    raise
        state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
        all_recs = [dict(r) for r in (state.get("lifecycle_recommendations") or []) if isinstance(r, Mapping)]
        if recommendation_id:
            target = next((r for r in all_recs if r.get("recommendation_id") == recommendation_id), None)
            if target is None:
                raise ToolLifecycleError("recommendation_not_found", 404)
            targets = [target]
        else:
            targets = all_recs

        now_dt = self.now()
        now_iso = _utc_now(self.now)
        results: list[dict[str, Any]] = []

        for rec in targets:
            rid = str(rec.get("recommendation_id") or "")
            action = str(rec.get("action") or "")
            status = str(rec.get("status") or "")
            dec_id = str(rec.get("governance_decision_id") or "").strip()
            req_id = str(rec.get("request_id") or "").strip() or None

            if status in _TERMINAL_RECOMMENDATION_STATUSES or action in {"retain", "deprioritise"}:
                results.append({"recommendation_id": rid, "outcome": "already_terminal", "status": status, "grant_mutated": False})
                continue
            if rec.get("risk_clue_only"):
                results.append({"recommendation_id": rid, "outcome": "skipped_risk_clue_only", "status": status, "grant_mutated": False})
                continue

            try:
                if action in {"propose_new_tool", "replace"} and req_id:
                    try:
                        req_record = self.requests.get(persona_id=persona_id, tenant_id=tenant_id, request_id=req_id)
                    except Exception:
                        req_record = None
                    if (
                        isinstance(req_record, Mapping)
                        and str(req_record.get("tenant_id") or "") == tenant_id
                        and str(req_record.get("persona_id") or "") == persona_id
                    ):
                        canonical_req_dec = str(req_record.get("governance_decision_id") or "").strip()
                        if dec_id and canonical_req_dec != dec_id:
                            results.append({
                                "recommendation_id": rid,
                                "outcome": "decision_request_binding_mismatch",
                                "reason": "decision_request_binding_mismatch",
                                "status": status,
                                "grant_mutated": False,
                            })
                            continue
                        if not dec_id and canonical_req_dec:
                            dec_id = canonical_req_dec
                        req_status = str(req_record.get("status") or "").strip().lower()
                        if req_status in TERMINAL_REQUEST_STATES:
                            eff_dec_id = canonical_req_dec
                            _tombstone_pending_revision_for_request_or_decision(
                                self.profiles,
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                request_id=req_id,
                                decision_id=eff_dec_id or None,
                                actor_id=actor_id,
                                reason=f"request_{req_status}",
                                governance_state=req_status,
                            )
                            rationale = str(req_record.get("governance_rationale") or "")
                            decided_at = str(req_record.get("updated_at") or now_iso)
                            decider_id = ""
                            if not rationale and eff_dec_id:
                                try:
                                    ev_opt = self.profiles._read_governance_decision(eff_dec_id)
                                    if ev_opt.tenant_id == tenant_id and ev_opt.persona_id == persona_id:
                                        rationale = str(ev_opt.rationale or "")
                                        decided_at = str(req_record.get("updated_at") or ev_opt.decided_at or now_iso)
                                        decider_id = str(ev_opt.actor_id or "")
                                except ToolProfileRevisionError:
                                    pass
                            term_status = _recommendation_terminal_status_for_request(req_status)
                            self._mark_recommendation_terminal_non_mutating(
                                persona_id=persona_id,
                                recommendation_id=rid,
                                decision_id=eff_dec_id,
                                request_id=req_id,
                                status=term_status,
                                decision_fact={
                                    "recorded": True,
                                    "governance_decision_id": eff_dec_id,
                                    "decision_state": req_status,
                                    "request_status": req_status,
                                    "decided_at": decided_at,
                                    "decider_id": decider_id,
                                    "rationale": rationale[:MAX_DECISION_RATIONALE_LENGTH],
                                },
                                actor_id=actor_id,
                            )
                            results.append({
                                "recommendation_id": rid,
                                "outcome": f"request_{req_status}",
                                "status": term_status,
                                "grant_mutated": False,
                            })
                            continue

                if not dec_id:
                    results.append({"recommendation_id": rid, "outcome": "awaiting_governance_decision_id", "status": status, "grant_mutated": False})
                    continue

                try:
                    ev = self.profiles._read_governance_decision(dec_id)
                except ToolProfileRevisionError as read_exc:
                    if read_exc.reason in {"approval_unavailable", "governance_unavailable"} and action in {"propose_new_tool", "replace"}:
                        local_kind, local_data = self._try_reconcile_locally_expired_pending_recommendation(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            rec=rec,
                            decision_id=dec_id,
                            request_id=req_id,
                            actor_id=actor_id,
                            now_dt=now_dt,
                            now_iso=now_iso,
                        )
                        if local_kind == "expired":
                            gw_st = str((local_data or {}).get("gateway_sync_status") or "")
                            exp_row: dict[str, Any] = {
                                "recommendation_id": rid,
                                "outcome": "expired",
                                "reason": "approval_expired",
                                "status": "expired",
                                "grant_mutated": False,
                            }
                            if gw_st and gw_st != "not_needed":
                                exp_row["gateway_sync_status"] = gw_st
                                exp_row["gateway_verified"] = gw_st == "synced"
                            results.append(exp_row)
                            continue
                        if local_kind == "consumed" and isinstance(local_data, Mapping):
                            cons_kind = str(local_data.get("cons_kind") or "revoked_local")
                            info = (
                                local_data.get("cons_info")
                                if isinstance(local_data.get("cons_info"), Mapping)
                                else {}
                            )
                            if cons_kind == "revoked_local":
                                local_gov_st = str(info.get("governance_state") or "revoked").strip().lower()
                            elif cons_kind == "revoked_revision":
                                local_gov_st = str(info.get("state") or "revoked").strip().lower()
                            else:
                                local_gov_st = "superseded"
                            term_status = "expired" if local_gov_st in {"expired", "approval_expired"} else "revoked"
                            term_reason = (
                                "approval_expired"
                                if term_status == "expired"
                                else ("decision_already_consumed" if cons_kind == "consumed_not_active" else "approval_revoked")
                            )
                            term_outcome = (
                                "expired"
                                if term_status == "expired"
                                else ("rolled_back" if local_gov_st == "rolled_back" else "decision_revoked")
                            )
                            self._mark_recommendation_terminal_non_mutating(
                                persona_id=persona_id,
                                recommendation_id=rid,
                                decision_id=dec_id,
                                request_id=req_id,
                                status=term_status,
                                decision_fact={
                                    "recorded": True,
                                    "governance_decision_id": dec_id,
                                    "decision_state": local_gov_st or term_status,
                                    "decided_at": str(info.get("revoked_at") or now_iso),
                                    "decider_id": str(info.get("revoked_by") or actor_id),
                                    "rationale": str(info.get("reason") or info.get("revocation_reason") or "")[
                                        :MAX_DECISION_RATIONALE_LENGTH
                                    ],
                                },
                                actor_id=actor_id,
                            )
                            results.append({
                                "recommendation_id": rid,
                                "outcome": term_outcome,
                                "reason": term_reason,
                                "status": term_status,
                                "grant_mutated": False,
                            })
                            continue
                    raise
                if ev.tenant_id != tenant_id or ev.persona_id != persona_id:
                    results.append({"recommendation_id": rid, "outcome": "decision_scope_mismatch", "status": status, "grant_mutated": False})
                    continue
                if ev.decision_state in {"proposed", "under_review"}:
                    results.append({"recommendation_id": rid, "outcome": "pending_governance_decision", "status": status, "grant_mutated": False})
                    continue

                if ev.decision == "rejected":
                    exec_res = self.execute_governance_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        recommendation_id=rid,
                        body=ExecuteLifecycleDecisionRequest(
                            decision_id=dec_id,
                            request_id=req_id,
                            sync_now=sync_now,
                            policy_sla_seconds=policy_sla_seconds,
                        ),
                        actor_id=actor_id,
                    )
                    results.append({
                        "recommendation_id": rid,
                        "outcome": "rejected",
                        "status": exec_res.get("status"),
                        "grant_mutated": bool(exec_res.get("grant_mutated")),
                    })
                    continue

                exp_dt = _parse_iso_aware(ev.expires_at)
                if action in {"propose_new_tool", "replace"}:
                    is_revoked_or_sup = ev.decision_state in {"revoked", "superseded"} or bool(ev.revoked_at) or bool(ev.superseded_by)
                    is_expired = exp_dt is None or exp_dt <= now_dt
                    if is_revoked_or_sup or is_expired:
                        tomb_res: dict[str, Any] = {}
                        _tombstone_pending_revision_for_request_or_decision(
                            self.profiles,
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            request_id=req_id,
                            decision_id=dec_id,
                            actor_id=actor_id,
                            reason="approval_revoked" if is_revoked_or_sup else "approval_expired",
                            governance_state="revoked" if is_revoked_or_sup else "approval_expired",
                            result_out=tomb_res,
                        )
                        term_status = "revoked" if is_revoked_or_sup else "expired"
                        self._mark_recommendation_terminal_non_mutating(
                            persona_id=persona_id,
                            recommendation_id=rid,
                            decision_id=dec_id,
                            request_id=req_id,
                            status=term_status,
                            decision_fact={
                                "recorded": True,
                                "governance_decision_id": dec_id,
                                "decision_state": "revoked" if is_revoked_or_sup else "expired",
                                "decided_at": str(ev.revoked_at or ev.decided_at or now_iso),
                                "decider_id": str(ev.actor_id or ""),
                            },
                            actor_id=actor_id,
                        )
                        term_row_online: dict[str, Any] = {
                            "recommendation_id": rid,
                            "outcome": "decision_revoked" if is_revoked_or_sup else "expired",
                            "status": term_status,
                            "grant_mutated": False,
                        }
                        tomb_gw_st = str(tomb_res.get("gateway_sync_status") or "")
                        if tomb_gw_st and tomb_gw_st != "not_needed":
                            term_row_online["gateway_sync_status"] = tomb_gw_st
                            term_row_online["gateway_verified"] = tomb_gw_st == "synced"
                        results.append(term_row_online)
                        continue

                    cur_state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
                    submitted_rev_id = str(
                        ((rec.get("facts") or {}).get("profile_revision_submitted") or {}).get("applied_revision_id")
                        or ""
                    ).strip()
                    cons_kind, cons_info = _inspect_local_decision_consumption(
                        cur_state,
                        decision_id=dec_id,
                        submitted_rev_id=submitted_rev_id,
                        now_dt=now_dt,
                    )
                    if cons_kind in {"revoked_local", "revoked_revision", "consumed_not_active"}:
                        info = cons_info or {}
                        if cons_kind == "revoked_local":
                            local_gov_st = str(info.get("governance_state") or "revoked").strip().lower()
                        elif cons_kind == "revoked_revision":
                            local_gov_st = str(info.get("state") or "revoked").strip().lower()
                        else:
                            local_gov_st = "superseded"
                        term_status = "expired" if local_gov_st in {"expired", "approval_expired"} else "revoked"
                        term_reason = (
                            "approval_expired"
                            if term_status == "expired"
                            else ("decision_already_consumed" if cons_kind == "consumed_not_active" else "approval_revoked")
                        )
                        term_outcome = (
                            "expired"
                            if term_status == "expired"
                            else ("rolled_back" if local_gov_st == "rolled_back" else "decision_revoked")
                        )
                        self._mark_recommendation_terminal_non_mutating(
                            persona_id=persona_id,
                            recommendation_id=rid,
                            decision_id=dec_id,
                            request_id=req_id,
                            status=term_status,
                            decision_fact={
                                "recorded": True,
                                "governance_decision_id": dec_id,
                                "decision_state": local_gov_st or term_status,
                                "decided_at": str(info.get("revoked_at") or ev.decided_at or now_iso),
                                "decider_id": str(info.get("revoked_by") or ev.actor_id or actor_id),
                                "rationale": str(info.get("reason") or info.get("revocation_reason") or "")[
                                    :MAX_DECISION_RATIONALE_LENGTH
                                ],
                            },
                            actor_id=actor_id,
                        )
                        results.append({
                            "recommendation_id": rid,
                            "outcome": term_outcome,
                            "reason": term_reason,
                            "status": term_status,
                            "grant_mutated": False,
                        })
                        continue

                    if action == "replace":
                        canary = rec.get("canary") if isinstance(rec.get("canary"), Mapping) else None
                        if canary is None or canary.get("status") != "canary_passed" or canary.get("eligible_for_cutover") is not True:
                            results.append({
                                "recommendation_id": rid,
                                "outcome": "blocked_canary",
                                "status": status,
                                "grant_mutated": False,
                            })
                            continue

                    enforce_rec_rev = (
                        bool(req_id)
                        and cons_kind != "already_active_on_current"
                        and _should_enforce_rec_expected_revision(rec, cur_state, submitted_rev_id)
                    )
                    exec_expected_rev = (
                        str(rec.get("expected_profile_revision") or "").strip() or None
                        if enforce_rec_rev
                        else None
                    )
                    exec_res = self.execute_governance_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        recommendation_id=rid,
                        body=ExecuteLifecycleDecisionRequest(
                            decision_id=dec_id,
                            request_id=req_id,
                            expected_profile_revision=exec_expected_rev,
                            sync_now=sync_now,
                            policy_sla_seconds=policy_sla_seconds,
                        ),
                        actor_id=actor_id,
                    )
                    results.append({
                        "recommendation_id": rid,
                        "outcome": str(exec_res.get("status") or "executed"),
                        "status": exec_res.get("status"),
                        "grant_mutated": bool(exec_res.get("grant_mutated")),
                    })
                    continue

                if action in {"disable", "revoke"}:
                    ev_meta = getattr(ev, "metadata", None)
                    grant_scope = approval_targets.grant_scope_of(ev_meta if isinstance(ev_meta, Mapping) else None)
                    is_approved_revoke = (
                        grant_scope is not None
                        and str(grant_scope.get("decision_kind") or "").strip() == "tool_revoke"
                        and ev.decision == "approved"
                        and ev.decision_state == "decided"
                        and not ev.revoked_at
                        and not ev.superseded_by
                    )
                    is_inactive = (
                        ev.decision_state in {"revoked", "superseded"}
                        or bool(ev.revoked_at)
                        or bool(ev.superseded_by)
                        or exp_dt is None
                        or exp_dt <= now_dt
                    )
                    if not is_approved_revoke and not is_inactive:
                        results.append({
                            "recommendation_id": rid,
                            "outcome": "pending_governance_revocation",
                            "status": status,
                            "grant_mutated": False,
                        })
                        continue
                    exec_res = self.execute_governance_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        recommendation_id=rid,
                        body=ExecuteLifecycleDecisionRequest(
                            decision_id=dec_id,
                            request_id=req_id,
                            sync_now=sync_now,
                            policy_sla_seconds=policy_sla_seconds,
                        ),
                        actor_id=actor_id,
                    )
                    results.append({
                        "recommendation_id": rid,
                        "outcome": str(exec_res.get("status") or "revoked"),
                        "status": exec_res.get("status"),
                        "grant_mutated": bool(exec_res.get("grant_mutated")),
                    })
            except (ToolLifecycleError, ToolProfileRevisionError) as exc:
                err_req_st = str(exc.extra.get("request_status") or "").strip().lower()
                if err_req_st in TERMINAL_REQUEST_STATES:
                    req_row: dict[str, Any] = {
                        "recommendation_id": rid,
                        "outcome": f"request_{err_req_st}",
                        "status": str(
                            exc.extra.get("status")
                            or _recommendation_terminal_status_for_request(err_req_st)
                        ),
                        "grant_mutated": False,
                    }
                    if "gateway_verified" in exc.extra:
                        req_row["gateway_verified"] = bool(exc.extra["gateway_verified"])
                    results.append(req_row)
                    continue
                if exc.reason in {
                    "approval_revoked_during_sync",
                    "approval_expired_during_sync",
                    "approval_superseded_during_sync",
                    "approval_revoked",
                    "approval_expired",
                    "decision_already_consumed",
                }:
                    is_exp = exc.reason in {"approval_expired_during_sync", "approval_expired"}
                    term_outcome = (
                        "expired"
                        if is_exp
                        else (
                            "rolled_back"
                            if str(exc.extra.get("governance_state") or "").strip().lower() == "rolled_back"
                            else "decision_revoked"
                        )
                    )
                    term_status = "expired" if is_exp else "revoked"
                    term_row: dict[str, Any] = {
                        "recommendation_id": rid,
                        "outcome": term_outcome,
                        "reason": exc.reason,
                        "status": str(exc.extra.get("status") or term_status),
                        "grant_mutated": False,
                    }
                    if "gateway_verified" in exc.extra:
                        term_row["gateway_verified"] = bool(exc.extra["gateway_verified"])
                    results.append(term_row)
                    continue
                if exc.reason == "stale_profile_revision":
                    results.append({
                        "recommendation_id": rid,
                        "outcome": "stale_profile_revision",
                        "reason": "stale_profile_revision",
                        "status": status,
                        "grant_mutated": False,
                        "expected_profile_revision": exc.extra.get("expected_profile_revision"),
                        "current_active_revision": exc.extra.get("current_active_revision"),
                        "repair_action": str(
                            exc.extra.get("repair_action") or "reread_current_profile_and_reconfirm"
                        ),
                    })
                    continue
                err_row: dict[str, Any] = {
                    "recommendation_id": rid,
                    "outcome": "retryable_error",
                    "reason": exc.reason,
                    "status": str(exc.extra.get("status") or status),
                    "grant_mutated": bool(exc.extra.get("grant_mutated", False)),
                }
                if "gateway_verified" in exc.extra:
                    err_row["gateway_verified"] = bool(exc.extra["gateway_verified"])
                results.append(err_row)

        latest_state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
        exp_pending_reconciled: list[dict[str, Any]] = []
        attempted_failed_sync = any(r.get("gateway_verified") is False for r in results)
        if recommendation_id is None and self.profiles.has_locally_expired_pending_revisions(
            state=latest_state,
            now_dt=self.profiles.now(),
        ):
            exp_pending_reconciled = self.profiles.reconcile_expired_pending_revisions_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                actor_id=actor_id,
                now_dt=self.profiles.now(),
            )
            if any(
                item.get("gateway_sync_status") == "deferred_owner_already_revoked"
                for item in exp_pending_reconciled
            ):
                attempted_failed_sync = True
            latest_state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
        active_rev_id = str(latest_state.get("active_revision") or "")
        active_rev_obj = _find_revision(latest_state, active_rev_id)
        active_needs_repair = self.profiles._active_revision_needs_sync_repair(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=latest_state,
            revision=active_rev_obj,
        )
        active_needs_converge = (
            active_rev_obj is not None
            and self.profiles._active_revision_has_invalid_grants_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=latest_state,
                revision=active_rev_obj,
                now_dt=self.profiles.now(),
                check_governance=True,
            )
        )
        active_revision_reconcile: dict[str, Any] | None = None
        if (not attempted_failed_sync and active_needs_repair) or active_needs_converge:
            try:
                rec_out = self.profiles.reconcile_pending_active_gateway_sync(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    force=active_needs_converge,
                )
                latest_state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
                post_active_obj = _find_revision(latest_state, str(latest_state.get("active_revision") or ""))
                post_gs = (
                    post_active_obj.get("gateway_sync")
                    if isinstance(post_active_obj, Mapping) and isinstance(post_active_obj.get("gateway_sync"), Mapping)
                    else {}
                )
                active_revision_reconcile = {
                    "status": "pending_retry" if post_gs.get("pending_retry") is True else "ok",
                    "active_revision": str(latest_state.get("active_revision") or ""),
                    "snapshot_id": (post_active_obj or {}).get("snapshot_id"),
                    "gateway_sync_status": rec_out.get("gateway_sync_status") if isinstance(rec_out, Mapping) else None,
                    "snapshot_sync_status": rec_out.get("snapshot_sync_status") if isinstance(rec_out, Mapping) else None,
                    "pending_retry": bool(post_gs.get("pending_retry") is True),
                    "error": (rec_out.get("snapshot_error") if isinstance(rec_out, Mapping) else None) or post_gs.get("last_error"),
                }
            except Exception as exc:
                latest_state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
                post_active_obj = _find_revision(latest_state, str(latest_state.get("active_revision") or ""))
                post_gs = (
                    post_active_obj.get("gateway_sync")
                    if isinstance(post_active_obj, Mapping) and isinstance(post_active_obj.get("gateway_sync"), Mapping)
                    else {}
                )
                active_revision_reconcile = {
                    "status": "pending_retry",
                    "active_revision": str(latest_state.get("active_revision") or ""),
                    "snapshot_id": (post_active_obj or {}).get("snapshot_id"),
                    "gateway_sync_status": "deferred_owner_already_revoked",
                    "snapshot_sync_status": "pending_retry" if not (post_active_obj or {}).get("snapshot_id") else "synced",
                    "pending_retry": bool(post_gs.get("pending_retry", True)),
                    "error": f"{type(exc).__name__}:{exc}"[:180],
                }
        payload: dict[str, Any] = {
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "active_profile_revision": str(latest_state.get("active_revision") or ""),
            "processed_count": len(results),
            "results": results,
        }
        if active_revision_reconcile is not None:
            payload["active_revision_reconcile"] = active_revision_reconcile
        if exp_pending_reconciled:
            payload["expired_pending_reconciled"] = exp_pending_reconciled
        return payload

    def list_recommendations(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        action: str | None = None,
        decision_id: str | None = None,
        revision_id: str | None = None,
    ) -> list[dict[str, Any]]:
        state = self.profiles.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
        rows = [dict(r) for r in (state.get("lifecycle_recommendations") or []) if isinstance(r, Mapping)]
        if action:
            norm = normalize_lifecycle_action(action)
            rows = [r for r in rows if r.get("action") == norm]
        if decision_id:
            clean_dec = decision_id.strip()
            rows = [
                r for r in rows
                if str(r.get("governance_decision_id") or "") == clean_dec
                or str(((r.get("facts") or {}).get("decision_recorded") or {}).get("governance_decision_id") or "") == clean_dec
            ]
        if revision_id:
            clean_rev = revision_id.strip()
            rows = [
                r for r in rows
                if str(r.get("expected_profile_revision") or "") == clean_rev
                or str(((r.get("facts") or {}).get("profile_revision_submitted") or {}).get("applied_revision_id") or "") == clean_rev
                or str(((r.get("facts") or {}).get("runtime_readback_verified") or {}).get("effective_revision_id") or "") == clean_rev
            ]
        return rows

    def get_recommendation(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        recommendation_id: str,
    ) -> dict[str, Any]:
        rows = self.list_recommendations(persona_id=persona_id, tenant_id=tenant_id)
        for row in rows:
            if row.get("recommendation_id") == recommendation_id:
                return row
        raise ToolLifecycleError("recommendation_not_found", 404)


# ---------------------------------------------------------------------------
# FastAPI Routes Mounted on Existing Persona Owner Service
# ---------------------------------------------------------------------------

def register_tool_lifecycle_routes(
    app: Any,
    lifecycle_owner: PersistentToolLifecycleOwner,
) -> None:
    """Mount P3-C tool lifecycle governance routes on the existing Persona owner FastAPI app."""
    from fastapi import Header, HTTPException, Query
    from fastapi.responses import JSONResponse
    from services.persona.write_owner import (
        PersonaAuthorityError,
        _AUTHENTICATED_MUTATION_ROLES,
        _AUTHENTICATED_READ_ROLES,
        _require_persona_plane_owner,
        resolve_persona_tenant_scope,
    )

    @app.post("/api/personas/{persona_id}/tool-lifecycle/recommendations", status_code=201)
    def submit_tool_lifecycle_recommendation(
        persona_id: str,
        body: SubmitLifecycleRecommendationRequest,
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
            rec, created = lifecycle_owner.submit_recommendation(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                body=body,
                actor_id=authority.actor_id,
                idempotency_key=idempotency_key,
            )
        except (ToolLifecycleError, ToolProfileRevisionError) as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc
        return JSONResponse(status_code=201 if created else 200, content=rec)

    @app.get("/api/personas/{persona_id}/tool-lifecycle/recommendations")
    def list_tool_lifecycle_recommendations(
        persona_id: str,
        action: str | None = Query(default=None),
        decision_id: str | None = Query(default=None),
        revision_id: str | None = Query(default=None),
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
            items = lifecycle_owner.list_recommendations(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                action=action,
                decision_id=decision_id,
                revision_id=revision_id,
            )
        except (ToolLifecycleError, ToolProfileRevisionError) as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc
        return {"persona_id": persona_id, "tenant_id": admitted_tenant, "count": len(items), "items": items}

    @app.post("/api/personas/{persona_id}/tool-lifecycle/recommendations/reconcile")
    def reconcile_tool_lifecycle_recommendations(
        persona_id: str,
        body: ReconcileLifecycleDecisionsRequest,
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
            return lifecycle_owner.reconcile_governance_decisions(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                actor_id=authority.actor_id,
                recommendation_id=body.recommendation_id,
                sync_now=body.sync_now,
                policy_sla_seconds=body.policy_sla_seconds,
            )
        except (ToolLifecycleError, ToolProfileRevisionError) as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc

    @app.get("/api/personas/{persona_id}/tool-lifecycle/recommendations/{recommendation_id}")
    def get_tool_lifecycle_recommendation(
        persona_id: str,
        recommendation_id: str,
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
            return lifecycle_owner.get_recommendation(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                recommendation_id=recommendation_id,
            )
        except (ToolLifecycleError, ToolProfileRevisionError) as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc

    @app.post("/api/personas/{persona_id}/tool-lifecycle/recommendations/{recommendation_id}/canary")
    def record_tool_lifecycle_canary(
        persona_id: str,
        recommendation_id: str,
        body: RecordCanaryResultRequest,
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
            return lifecycle_owner.record_canary_result(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                recommendation_id=recommendation_id,
                canary_result=body.canary_result,
                actor_id=authority.actor_id,
            )
        except (ToolLifecycleError, ToolProfileRevisionError) as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc

    @app.post("/api/personas/{persona_id}/tool-lifecycle/recommendations/{recommendation_id}/execute")
    def execute_tool_lifecycle_recommendation(
        persona_id: str,
        recommendation_id: str,
        body: ExecuteLifecycleDecisionRequest,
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
            return lifecycle_owner.execute_governance_decision(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                recommendation_id=recommendation_id,
                body=body,
                actor_id=authority.actor_id,
            )
        except (ToolLifecycleError, ToolProfileRevisionError) as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc


_OWNER_RECONCILE_GUARD = threading.local()
_MEASUREMENT_PRODUCER_GUARD = threading.local()


def _derive_real_effective_tools_for_work_refs(
    *,
    work_refs: Sequence[str],
    measurement_state: Mapping[str, Any],
    tenant_id: str,
    persona_id: str,
) -> set[str]:
    """Derive deciding real (non-simulated) effective tools for the given work_refs."""
    target_wrefs = {str(w or "").strip() for w in work_refs if str(w or "").strip()}
    if not target_wrefs or not tenant_id or not persona_id:
        return set()
    receipts_by_work: dict[str, list[Mapping[str, Any]]] = {}
    for raw_r in measurement_state.get("receipts") or []:
        if not isinstance(raw_r, Mapping):
            continue
        wref = str(raw_r.get("work_ref") or "").strip()
        if wref in target_wrefs:
            receipts_by_work.setdefault(wref, []).append(raw_r)
    all_replays = [
        raw_rp
        for raw_rp in (measurement_state.get("replay_receipts") or [])
        if isinstance(raw_rp, Mapping)
    ]
    tools: set[str] = set()
    for wref in sorted(target_wrefs):
        work_receipts = receipts_by_work.get(wref)
        if not work_receipts:
            continue
        real_work = _derive_real_work_summary(
            wref,
            work_receipts,
            all_replays,
            tenant_id=tenant_id,
            persona_id=persona_id,
        )
        if real_work is None:
            continue
        tool_name = str(real_work.get("effective_tool") or "").strip()
        if tool_name:
            tools.add(tool_name)
    return tools


def _derive_real_effective_tools_for_replay(
    *,
    replay_receipt: Mapping[str, Any],
    measurement_state: Mapping[str, Any],
    tenant_id: str,
    persona_id: str,
) -> set[str]:
    """Derive deciding real effective tools strictly matched to a replay receipt using persisted measurements."""
    if not isinstance(replay_receipt, Mapping) or _is_simulated_replay_receipt(replay_receipt):
        return set()
    clean_tid = str(tenant_id or "").strip()
    clean_pid = str(persona_id or "").strip()
    rp_wref = str(replay_receipt.get("work_ref") or "").strip()
    if not clean_tid or not clean_pid or not rp_wref:
        return set()
    all_receipts = [
        rec
        for rec in (measurement_state.get("receipts") or [])
        if isinstance(rec, Mapping)
    ]
    sim_attempt_keys, sim_event_keys = _collect_simulated_receipt_keys(
        all_receipts,
        tenant_id=clean_tid,
        persona_id=clean_pid,
    )
    work_real_receipts = [
        rec
        for rec in all_receipts
        if str(rec.get("tenant_id") or "").strip() == clean_tid
        and str(rec.get("persona_id") or "").strip() == clean_pid
        and str(rec.get("work_ref") or "").strip() == rp_wref
        and not _is_simulated_receipt(rec)
    ]
    if not work_real_receipts:
        return set()
    deciding_attempt = _select_deciding_attempt(work_real_receipts)
    if not _replay_matches_work_deciding_scope(
        replay_receipt,
        deciding_attempt=deciding_attempt,
        work_real_receipts=work_real_receipts,
        tenant_id=clean_tid,
        persona_id=clean_pid,
        expected_work_ref=rp_wref,
        sim_attempt_keys=sim_attempt_keys,
        sim_event_keys=sim_event_keys,
    ):
        return set()
    deciding_tool, _ = _receipt_tool_and_version(deciding_attempt)
    return {deciding_tool} if deciding_tool else set()


def _load_persisted_measurement_state(
    lifecycle_owner: PersistentToolLifecycleOwner,
    *,
    persona_id: str,
    tenant_id: str,
) -> Mapping[str, Any] | None:
    """Read-only lookup of persisted P3-A measurement state for scoped tool-target derivation."""
    if lifecycle_owner.measurements is not None:
        try:
            view = lifecycle_owner.measurements.get_measurements(
                persona_id=persona_id,
                tenant_id=tenant_id,
            )
            if isinstance(view, Mapping):
                return view
        except Exception:
            pass
    try:
        persona = lifecycle_owner.personas.get(persona_id)
        if str(getattr(persona, "tenant_id", "") or "").strip() != tenant_id:
            return None
        meta = getattr(persona, "metadata", None)
        if isinstance(meta, Mapping):
            raw = meta.get(TOOL_MEASUREMENTS_METADATA_KEY)
            if isinstance(raw, Mapping):
                return raw
    except Exception:
        return None
    return None


def _extract_affected_tools_from_measurement_commit(
    prev_meta: Mapping[str, Any],
    updates: Mapping[str, Any],
    *,
    tenant_id: str | None = None,
    persona_id: str | None = None,
) -> list[str]:
    """Identify real tools touched by a committed tool_usage_measurements metadata update."""
    new_m = updates.get(TOOL_MEASUREMENTS_METADATA_KEY)
    if not isinstance(new_m, Mapping):
        return []
    old_m = prev_meta.get(TOOL_MEASUREMENTS_METADATA_KEY) if isinstance(prev_meta, Mapping) else None
    def _rec_dedup_key(rec: Mapping[str, Any]) -> tuple[str, str, str, str]:
        return (
            str(rec.get("source_event_id") or ""),
            str(rec.get("attempt_id") or ""),
            str(rec.get("producer") or ""),
            str(rec.get("producer_revision") or "unknown"),
        )

    old_receipts = (
        {
            _rec_dedup_key(r): str(r.get("receipt_digest") or "")
            for r in (old_m.get("receipts") or [])
            if isinstance(r, Mapping) and str(r.get("source_event_id") or "")
        }
        if isinstance(old_m, Mapping)
        else {}
    )
    old_replays = (
        {
            str(r.get("replay_receipt_id") or "")
            for r in (old_m.get("replay_receipts") or [])
            if isinstance(r, Mapping) and str(r.get("replay_receipt_id") or "")
        }
        if isinstance(old_m, Mapping)
        else set()
    )
    affected: set[str] = set()
    touched_receipt_wrefs: set[str] = set()
    for rec in new_m.get("receipts") or []:
        if not isinstance(rec, Mapping) or _is_simulated_receipt(rec):
            continue
        if tenant_id is not None:
            rec_tid = str(rec.get("tenant_id") or "").strip()
            if rec_tid and rec_tid != tenant_id:
                continue
        if persona_id is not None:
            rec_pid = str(rec.get("persona_id") or "").strip()
            if rec_pid and rec_pid != persona_id:
                continue
        ev_id = str(rec.get("source_event_id") or "")
        digest = str(rec.get("receipt_digest") or "")
        if ev_id and old_receipts.get(_rec_dedup_key(rec)) == digest:
            continue
        tool_name = str(rec.get("effective_tool") or rec.get("tool") or "").strip()
        if tool_name:
            affected.add(tool_name)
        rec_wref = str(rec.get("work_ref") or "").strip()
        if rec_wref:
            touched_receipt_wrefs.add(rec_wref)
    if touched_receipt_wrefs and tenant_id is not None and persona_id is not None:
        affected.update(
            _derive_real_effective_tools_for_work_refs(
                work_refs=sorted(touched_receipt_wrefs),
                measurement_state=new_m,
                tenant_id=tenant_id,
                persona_id=persona_id,
            )
        )
    for rep in new_m.get("replay_receipts") or []:
        if not isinstance(rep, Mapping) or _is_simulated_replay_receipt(rep):
            continue
        rep_id = str(rep.get("replay_receipt_id") or "")
        if rep_id and rep_id in old_replays:
            continue
        eff_tid = tenant_id if tenant_id is not None else str(rep.get("tenant_id") or "").strip()
        eff_pid = persona_id if persona_id is not None else str(rep.get("persona_id") or "").strip()
        derived_tools = _derive_real_effective_tools_for_replay(
            replay_receipt=rep,
            measurement_state=new_m,
            tenant_id=eff_tid,
            persona_id=eff_pid,
        )
        if derived_tools:
            affected.update(derived_tools)
    return sorted(affected)


def _run_measurement_producer_and_reconcile(
    lifecycle_owner: PersistentToolLifecycleOwner,
    *,
    persona_id: str,
    tenant_id: str,
    actor_id: str,
    target_tools: Sequence[str] | None,
) -> None:
    """Reentrancy-safe producer evaluation + owner reconciliation after measurement commits."""
    active_keys: set[tuple[int, str]] = getattr(_MEASUREMENT_PRODUCER_GUARD, "active_keys", set())
    guard_key = (id(lifecycle_owner), str(persona_id))
    if guard_key in active_keys:
        return
    active_keys = set(active_keys)
    active_keys.add(guard_key)
    _MEASUREMENT_PRODUCER_GUARD.active_keys = active_keys
    try:
        if target_tools is None or len(target_tools) > 0:
            try:
                lifecycle_owner.produce_recommendations_from_measurements(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    target_tools=list(target_tools) if target_tools is not None else None,
                )
            except (ToolLifecycleError, ToolProfileRevisionError) as exc:
                # Keep P3-A measurement ingestion intact for consultable/non-enrolled personas or paused intake.
                if exc.reason not in _PRODUCER_NONBLOCKING_REASONS:
                    raise
        _trigger_owner_reconcile(
            lifecycle_owner,
            persona_id=persona_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
        )
    finally:
        cur_keys = set(getattr(_MEASUREMENT_PRODUCER_GUARD, "active_keys", set()))
        cur_keys.discard(guard_key)
        _MEASUREMENT_PRODUCER_GUARD.active_keys = cur_keys


def _trigger_owner_reconcile(
    lifecycle_owner: PersistentToolLifecycleOwner,
    *,
    persona_id: str,
    tenant_id: str,
    actor_id: str,
) -> dict[str, Any] | None:
    """Bounded, reentrancy-safe owner trigger for reconciling actionable Governance decisions."""
    if not tool_lifecycle_apply_enabled():
        return None
    active_keys: set[tuple[int, str]] = getattr(_OWNER_RECONCILE_GUARD, "active_keys", set())
    guard_key = (id(lifecycle_owner), str(persona_id))
    if guard_key in active_keys:
        return None
    active_keys = set(active_keys)
    active_keys.add(guard_key)
    _OWNER_RECONCILE_GUARD.active_keys = active_keys
    meas_guard_added = False
    producer_ran = False
    try:
        meas_active_keys: set[tuple[int, str]] = getattr(_MEASUREMENT_PRODUCER_GUARD, "active_keys", set())
        if lifecycle_owner.measurements is not None and guard_key not in meas_active_keys:
            updated_meas_keys = set(meas_active_keys)
            updated_meas_keys.add(guard_key)
            _MEASUREMENT_PRODUCER_GUARD.active_keys = updated_meas_keys
            meas_guard_added = True
            try:
                lifecycle_owner.produce_recommendations_from_measurements(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                )
                producer_ran = True
            except (ToolLifecycleError, ToolProfileRevisionError) as exc:
                producer_ran = True
                if exc.reason not in _PRODUCER_NONBLOCKING_REASONS:
                    return None
        try:
            profile_state = lifecycle_owner.profiles.get_profile_state(
                persona_id=persona_id,
                tenant_id=tenant_id,
            )
        except (ToolLifecycleError, ToolProfileRevisionError) as exc:
            if exc.reason in _PRODUCER_NONBLOCKING_REASONS:
                return None
            raise
        has_actionable = any(
            isinstance(rec, Mapping)
            and str(rec.get("status") or "") not in _TERMINAL_RECOMMENDATION_STATUSES
            and str(rec.get("action") or "") not in {"retain", "deprioritise"}
            and not rec.get("risk_clue_only")
            and (
                bool(str(rec.get("governance_decision_id") or "").strip())
                or bool(str(rec.get("request_id") or "").strip())
            )
            for rec in (profile_state.get("lifecycle_recommendations") or [])
        )
        active_rev_id = str(profile_state.get("active_revision") or "")
        active_rev_obj = _find_revision(profile_state, active_rev_id)
        active_needs_repair = lifecycle_owner.profiles._active_revision_needs_sync_repair(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=profile_state,
            revision=active_rev_obj,
        )
        active_needs_converge = (
            active_rev_obj is not None
            and lifecycle_owner.profiles._active_revision_has_invalid_grants_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=profile_state,
                revision=active_rev_obj,
                now_dt=lifecycle_owner.profiles.now(),
                check_governance=True,
            )
        )
        pending_has_expired = lifecycle_owner.profiles.has_locally_expired_pending_revisions(
            state=profile_state,
            now_dt=lifecycle_owner.profiles.now(),
        )
        if not has_actionable and not pending_has_expired:
            if active_needs_repair or active_needs_converge:
                try:
                    return lifecycle_owner.profiles.reconcile_pending_active_gateway_sync(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                        force=active_needs_converge,
                    )
                except (ToolLifecycleError, ToolProfileRevisionError):
                    return None
            return None
        try:
            return lifecycle_owner.reconcile_governance_decisions(
                persona_id=persona_id,
                tenant_id=tenant_id,
                actor_id=actor_id,
                sync_now=True,
                _skip_measurement_producer=producer_ran,
            )
        except (ToolLifecycleError, ToolProfileRevisionError):
            return None
    finally:
        if meas_guard_added:
            cur_meas_keys = set(getattr(_MEASUREMENT_PRODUCER_GUARD, "active_keys", set()))
            cur_meas_keys.discard(guard_key)
            _MEASUREMENT_PRODUCER_GUARD.active_keys = cur_meas_keys
        cur_keys = set(getattr(_OWNER_RECONCILE_GUARD, "active_keys", set()))
        cur_keys.discard(guard_key)
        _OWNER_RECONCILE_GUARD.active_keys = cur_keys


def _extract_affected_tools_from_receipts_result(
    res: Mapping[str, Any],
    receipts: Sequence[Mapping[str, Any]],
    *,
    work_summaries: Mapping[str, Any] | None = None,
    measurement_state: Mapping[str, Any] | None = None,
    tenant_id: str | None = None,
    persona_id: str | None = None,
) -> list[str]:
    if isinstance(measurement_state, Mapping) and tenant_id is not None and persona_id is not None:
        affected_tools: set[str] = set()
        touched_wrefs: set[str] = set()
        for r in receipts:
            if not isinstance(r, Mapping) or _is_simulated_receipt(r):
                continue
            r_tid = str(r.get("tenant_id") or "").strip()
            r_pid = str(r.get("persona_id") or "").strip()
            if (r_tid and r_tid != tenant_id) or (r_pid and r_pid != persona_id):
                continue
            tool_name = str(r.get("effective_tool") or r.get("tool") or r.get("tool_id") or "").strip()
            if tool_name:
                affected_tools.add(tool_name)
            wref = str(r.get("work_ref") or "").strip()
            if wref:
                touched_wrefs.add(wref)
        if touched_wrefs:
            affected_tools.update(
                _derive_real_effective_tools_for_work_refs(
                    work_refs=sorted(touched_wrefs),
                    measurement_state=measurement_state,
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                )
            )
        return sorted(affected_tools)
    affected_tools = {
        str(w.get("effective_tool") or "").strip()
        for w in (res.get("affected_works") or {}).values()
        if isinstance(w, Mapping) and str(w.get("effective_tool") or "").strip()
    }
    ws_map = work_summaries if isinstance(work_summaries, Mapping) else {}
    for r in receipts:
        if isinstance(r, Mapping) and not _is_simulated_receipt(r):
            tool_name = str(r.get("effective_tool") or r.get("tool") or r.get("tool_id") or "").strip()
            if tool_name:
                affected_tools.add(tool_name)
            wref = str(r.get("work_ref") or "").strip()
            if wref and wref in ws_map and isinstance(ws_map[wref], Mapping):
                ws_tool = str(ws_map[wref].get("effective_tool") or "").strip()
                if ws_tool:
                    affected_tools.add(ws_tool)
    return sorted(affected_tools)


def _push_measurement_delivery_frame(
    owner_ids: Sequence[int],
    persona_id: str,
) -> dict[str, Any]:
    frame: dict[str, Any] = {"deferred_by_hook": {}}
    frames_map: dict[tuple[int, str], list[dict[str, Any]]] = dict(
        getattr(_MEASUREMENT_PRODUCER_GUARD, "active_delivery_frames", {})
    )
    pid = str(persona_id)
    for oid in owner_ids:
        key = (oid, pid)
        stack = list(frames_map.get(key) or ())
        stack.append(frame)
        frames_map[key] = stack
    _MEASUREMENT_PRODUCER_GUARD.active_delivery_frames = frames_map
    return frame


def _pop_measurement_delivery_frame(
    owner_ids: Sequence[int],
    persona_id: str,
    frame: Mapping[str, Any],
) -> None:
    frames_map: dict[tuple[int, str], list[dict[str, Any]]] = dict(
        getattr(_MEASUREMENT_PRODUCER_GUARD, "active_delivery_frames", {})
    )
    pid = str(persona_id)
    for oid in owner_ids:
        key = (oid, pid)
        stack = list(frames_map.get(key) or ())
        if stack and stack[-1] is frame:
            stack.pop()
        elif frame in stack:
            stack.remove(frame)  # type: ignore[arg-type]
        if stack:
            frames_map[key] = stack
        else:
            frames_map.pop(key, None)
    _MEASUREMENT_PRODUCER_GUARD.active_delivery_frames = frames_map


def _ensure_measurement_owner_class_wired() -> Any:
    """Wrap PersistentToolMeasurementOwner record methods once so separate instances notify delivery hooks."""
    from services.persona.tool_usage_measurements import PersistentToolMeasurementOwner

    if getattr(PersistentToolMeasurementOwner, "_pantheon_lifecycle_producer_class_wrapped", False):
        return PersistentToolMeasurementOwner

    orig_cls_record_receipts = PersistentToolMeasurementOwner.record_receipts
    orig_cls_record_replay = PersistentToolMeasurementOwner.record_replay_receipt

    @functools.wraps(orig_cls_record_receipts)
    def _cls_record_receipts_with_hooks(
        self: Any,
        *,
        persona_id: str,
        tenant_id: str,
        receipts: Sequence[Mapping[str, Any]],
        actor_id: str,
    ) -> dict[str, Any]:
        persona_owner = getattr(self, "_persona_owner", None)
        hooks = (
            list(getattr(persona_owner, "_measurement_delivery_hooks", ()))
            if persona_owner is not None
            else []
        )
        owner_ids = [id(persona_owner)] if (hooks and persona_owner is not None) else []
        delivery_frame = (
            _push_measurement_delivery_frame(owner_ids, persona_id) if owner_ids else None
        )
        try:
            res = orig_cls_record_receipts(
                self,
                persona_id=persona_id,
                tenant_id=tenant_id,
                receipts=receipts,
                actor_id=actor_id,
            )
        finally:
            if delivery_frame is not None:
                _pop_measurement_delivery_frame(owner_ids, persona_id, delivery_frame)
        for _hid, hook_cb in hooks:
            hook_cb(
                kind="receipts",
                persona_id=persona_id,
                tenant_id=tenant_id,
                actor_id=actor_id,
                result=res,
                payload=receipts,
                delivery_frame=delivery_frame,
            )
        return res

    @functools.wraps(orig_cls_record_replay)
    def _cls_record_replay_with_hooks(
        self: Any,
        *,
        persona_id: str,
        tenant_id: str,
        replay_receipt: Mapping[str, Any],
        actor_id: str,
    ) -> dict[str, Any]:
        persona_owner = getattr(self, "_persona_owner", None)
        hooks = (
            list(getattr(persona_owner, "_measurement_delivery_hooks", ()))
            if persona_owner is not None
            else []
        )
        owner_ids = [id(persona_owner)] if (hooks and persona_owner is not None) else []
        delivery_frame = (
            _push_measurement_delivery_frame(owner_ids, persona_id) if owner_ids else None
        )
        try:
            res = orig_cls_record_replay(
                self,
                persona_id=persona_id,
                tenant_id=tenant_id,
                replay_receipt=replay_receipt,
                actor_id=actor_id,
            )
        finally:
            if delivery_frame is not None:
                _pop_measurement_delivery_frame(owner_ids, persona_id, delivery_frame)
        for _hid, hook_cb in hooks:
            hook_cb(
                kind="replay",
                persona_id=persona_id,
                tenant_id=tenant_id,
                actor_id=actor_id,
                result=res,
                payload=replay_receipt,
                delivery_frame=delivery_frame,
            )
        return res

    PersistentToolMeasurementOwner.record_receipts = _cls_record_receipts_with_hooks  # type: ignore[method-assign]
    PersistentToolMeasurementOwner.record_replay_receipt = _cls_record_replay_with_hooks  # type: ignore[method-assign]
    PersistentToolMeasurementOwner._pantheon_lifecycle_producer_class_wrapped = True
    return PersistentToolMeasurementOwner


def wire_measurement_lifecycle_producer(
    measurement_owner: Any,
    lifecycle_owner: PersistentToolLifecycleOwner,
) -> None:
    """Idempotently wire P3-A measurement commits and pure-dedup deliveries into the P3-C producer and reconciler.

    Registers both post-commit and post-record delivery hooks on the sole ``PersistentPersonaOwner`` and
    wraps ``PersistentToolMeasurementOwner`` once at class level so separate instances (e.g. ``CycleOwners``
    in ``persona_cycle_controller``) defer commit-hook tool lists into the delivery hook and invoke the
    producer once over the union of newly-added and deduplicated tools (preserving MAX_AUTO_RECOMMENDATIONS_PER_EVAL).
    """
    hook_id = f"tool_lifecycle_producer:{id(lifecycle_owner)}"

    def _make_commit_hook(owner_id: int) -> Callable[[Any, Mapping[str, Any], Mapping[str, Any], str], None]:
        def _on_measurement_metadata_committed(
            persona_body: Any,
            metadata_updates: Mapping[str, Any],
            prev_metadata: Mapping[str, Any],
            actor_id: str,
        ) -> None:
            pid = str(getattr(persona_body, "persona_id", "") or "")
            tid = str(getattr(persona_body, "tenant_id", "") or "")
            if not pid or not tid:
                return
            affected = _extract_affected_tools_from_measurement_commit(
                prev_metadata,
                metadata_updates,
                tenant_id=tid,
                persona_id=pid,
            )
            frames_map: dict[tuple[int, str], list[dict[str, Any]]] = getattr(
                _MEASUREMENT_PRODUCER_GUARD, "active_delivery_frames", {}
            )
            stack = frames_map.get((owner_id, pid))
            if stack:
                active_frame = stack[-1]
                deferred_map = active_frame.setdefault("deferred_by_hook", {})
                entry = deferred_map.setdefault(hook_id, {"tools": set(), "work_summaries": {}})
                entry["tools"].update(affected)
                new_m = metadata_updates.get(TOOL_MEASUREMENTS_METADATA_KEY)
                if isinstance(new_m, Mapping):
                    entry["measurement_state"] = new_m
                    if isinstance(new_m.get("work_summaries"), Mapping):
                        entry["work_summaries"].update(new_m["work_summaries"])
                return
            _run_measurement_producer_and_reconcile(
                lifecycle_owner,
                persona_id=pid,
                tenant_id=tid,
                actor_id=actor_id,
                target_tools=affected,
            )

        return _on_measurement_metadata_committed

    def _on_measurement_delivery(
        *,
        kind: str,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        result: Mapping[str, Any],
        payload: Any,
        delivery_frame: Mapping[str, Any] | None = None,
    ) -> None:
        deferred = (
            delivery_frame.get("deferred_by_hook", {}).get(hook_id)
            if isinstance(delivery_frame, Mapping)
            else None
        )
        deferred_tools = set(deferred.get("tools") or ()) if isinstance(deferred, Mapping) else set()
        commit_ws = deferred.get("work_summaries") if isinstance(deferred, Mapping) else None
        commit_meas = deferred.get("measurement_state") if isinstance(deferred, Mapping) else None
        meas_state = (
            commit_meas
            if isinstance(commit_meas, Mapping)
            else _load_persisted_measurement_state(
                lifecycle_owner,
                persona_id=persona_id,
                tenant_id=tenant_id,
            )
        )
        if kind == "receipts":
            if (
                int(result.get("added") or 0) > 0
                or int(result.get("deduplicated") or 0) > 0
                or deferred is not None
            ):
                delivery_tools = _extract_affected_tools_from_receipts_result(
                    result,
                    payload,
                    work_summaries=commit_ws,
                    measurement_state=meas_state,
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                )
                combined_tools = sorted(deferred_tools | set(delivery_tools))
                _run_measurement_producer_and_reconcile(
                    lifecycle_owner,
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    target_tools=combined_tools if isinstance(meas_state, Mapping) else (combined_tools or None),
                )
        elif kind == "replay":
            replay_obj = (
                result.get("replay_receipt")
                if isinstance(result.get("replay_receipt"), Mapping)
                else (payload if isinstance(payload, Mapping) else {})
            )
            if isinstance(meas_state, Mapping):
                replay_tools = _derive_real_effective_tools_for_replay(
                    replay_receipt=replay_obj,
                    measurement_state=meas_state,
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                )
                combined_tools = sorted(deferred_tools | replay_tools)
                target_tools: list[str] | None = combined_tools
            elif _is_simulated_replay_receipt(replay_obj):
                target_tools = []
            else:
                ws = result.get("work_summary") if isinstance(result.get("work_summary"), Mapping) else {}
                rp_tid = str(replay_obj.get("tenant_id") or "").strip()
                rp_pid = str(replay_obj.get("persona_id") or "").strip()
                rp_att = str(replay_obj.get("original_attempt_id") or "").strip()
                rp_wref = str(replay_obj.get("work_ref") or "").strip()
                ws_wref = str(ws.get("work_ref") or "").strip()
                eff_tool = str(ws.get("effective_tool") or "").strip()
                attempt_ids = [str(a).strip() for a in (ws.get("attempt_ids") or ()) if str(a).strip()]
                tool_versions = [str(v).strip() for v in (ws.get("tool_versions") or ()) if str(v).strip()]
                attempt_count = int(ws.get("attempt_count") or 0)
                if (
                    eff_tool
                    and rp_tid == str(tenant_id or "").strip()
                    and rp_pid == str(persona_id or "").strip()
                    and rp_att
                    and rp_wref
                    and rp_wref == ws_wref
                    and attempt_count <= 1
                    and len(attempt_ids) <= 1
                    and (not attempt_ids or rp_att in attempt_ids)
                    and len(tool_versions) <= 1
                ):
                    target_tools = sorted(deferred_tools | {eff_tool})
                else:
                    target_tools = sorted(deferred_tools)
            _run_measurement_producer_and_reconcile(
                lifecycle_owner,
                persona_id=persona_id,
                tenant_id=tenant_id,
                actor_id=actor_id,
                target_tools=target_tools,
            )

    seen_owners: set[int] = set()
    for candidate_owner in (lifecycle_owner.personas, getattr(measurement_owner, "_persona_owner", None)):
        if candidate_owner is None or id(candidate_owner) in seen_owners:
            continue
        owner_id = id(candidate_owner)
        seen_owners.add(owner_id)
        reg_fn = getattr(candidate_owner, "register_metadata_commit_hook", None)
        if callable(reg_fn):
            reg_fn(TOOL_MEASUREMENTS_METADATA_KEY, hook_id, _make_commit_hook(owner_id))
        deliv_fn = getattr(candidate_owner, "register_measurement_delivery_hook", None)
        if callable(deliv_fn):
            deliv_fn(hook_id, _on_measurement_delivery)

    meas_cls = _ensure_measurement_owner_class_wired()

    meas_persona_owner = getattr(measurement_owner, "_persona_owner", None)
    if (
        isinstance(measurement_owner, meas_cls)
        and callable(getattr(meas_persona_owner, "register_measurement_delivery_hook", None))
    ):
        measurement_owner._lifecycle_producer_wired_id = id(lifecycle_owner)
        return

    if getattr(measurement_owner, "_lifecycle_producer_wired_id", None) == id(lifecycle_owner):
        return

    orig_record_receipts = measurement_owner.record_receipts
    orig_record_replay = measurement_owner.record_replay_receipt
    fallback_owner_ids = sorted(seen_owners)

    def _record_receipts_with_producer(
        *,
        persona_id: str,
        tenant_id: str,
        receipts: Sequence[Mapping[str, Any]],
        actor_id: str,
    ) -> dict[str, Any]:
        delivery_frame = (
            _push_measurement_delivery_frame(fallback_owner_ids, persona_id)
            if fallback_owner_ids
            else None
        )
        try:
            res = orig_record_receipts(
                persona_id=persona_id,
                tenant_id=tenant_id,
                receipts=receipts,
                actor_id=actor_id,
            )
        finally:
            if delivery_frame is not None:
                _pop_measurement_delivery_frame(fallback_owner_ids, persona_id, delivery_frame)
        _on_measurement_delivery(
            kind="receipts",
            persona_id=persona_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
            result=res,
            payload=receipts,
            delivery_frame=delivery_frame,
        )
        return res

    def _record_replay_with_producer(
        *,
        persona_id: str,
        tenant_id: str,
        replay_receipt: Mapping[str, Any],
        actor_id: str,
    ) -> dict[str, Any]:
        delivery_frame = (
            _push_measurement_delivery_frame(fallback_owner_ids, persona_id)
            if fallback_owner_ids
            else None
        )
        try:
            res = orig_record_replay(
                persona_id=persona_id,
                tenant_id=tenant_id,
                replay_receipt=replay_receipt,
                actor_id=actor_id,
            )
        finally:
            if delivery_frame is not None:
                _pop_measurement_delivery_frame(fallback_owner_ids, persona_id, delivery_frame)
        _on_measurement_delivery(
            kind="replay",
            persona_id=persona_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
            result=res,
            payload=replay_receipt,
            delivery_frame=delivery_frame,
        )
        return res

    measurement_owner.record_receipts = _record_receipts_with_producer
    measurement_owner.record_replay_receipt = _record_replay_with_producer
    measurement_owner._lifecycle_producer_wired_id = id(lifecycle_owner)


def wire_capability_request_lifecycle_reconciler(
    request_owner: Any,
    lifecycle_owner: PersistentToolLifecycleOwner,
) -> None:
    """Idempotently wire existing ToolCapabilityRequest owner paths into P3-C Governance decision reconciliation."""
    if getattr(request_owner, "_lifecycle_reconciler_wired_id", None) == id(lifecycle_owner):
        return

    orig_retry_pending = request_owner.retry_pending_governance_deliveries
    orig_transition_terminal = request_owner.transition_terminal_status

    def _retry_pending_with_reconcile(
        *,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        res = orig_retry_pending(
            persona_id=persona_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
            limit=limit,
        )
        _trigger_owner_reconcile(
            lifecycle_owner,
            persona_id=persona_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
        )
        return res

    def _transition_terminal_with_reconcile(
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str,
        status: Any,
        actor_id: str,
        reason: str | None = None,
        governance_decision_state: str | None = None,
        governance_rationale: str | None = None,
    ) -> dict[str, Any]:
        res = orig_transition_terminal(
            persona_id=persona_id,
            tenant_id=tenant_id,
            request_id=request_id,
            status=status,
            actor_id=actor_id,
            reason=reason,
            governance_decision_state=governance_decision_state,
            governance_rationale=governance_rationale,
        )
        term_st = str(res.get("status") or status or "").strip().lower()
        if term_st in TERMINAL_REQUEST_STATES:
            try:
                _tombstone_pending_revision_for_request_or_decision(
                    lifecycle_owner.profiles,
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                    decision_id=str(res.get("governance_decision_id") or "").strip() or None,
                    actor_id=actor_id,
                    reason=f"request_{term_st}",
                    governance_state=term_st,
                )
            except (ToolLifecycleError, ToolProfileRevisionError):
                pass
        _trigger_owner_reconcile(
            lifecycle_owner,
            persona_id=persona_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
        )
        return res

    request_owner.retry_pending_governance_deliveries = _retry_pending_with_reconcile
    request_owner.transition_terminal_status = _transition_terminal_with_reconcile
    request_owner._lifecycle_reconciler_wired_id = id(lifecycle_owner)


# ---------------------------------------------------------------------------
# Strictly Read-Only Executable Acceptance Probe (P3-C)
# ---------------------------------------------------------------------------

def _http_get_json(url: str, *, headers: Mapping[str, str], timeout: float = 10.0) -> tuple[int, Any]:
    req = UrllibRequest(url, headers=dict(headers), method="GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw[:300]}
        return int(exc.code), parsed
    except URLError as exc:
        return 0, {"error": "unreachable", "detail": str(exc.reason)}


def probe_p3c_tool_lifecycle(
    *,
    persona_url: str,
    persona_id: str,
    tenant_id: str,
    persona_auth_token: str,
    governance_url: str | None = None,
    governance_auth_token: str | None = None,
    decision_id: str | None = None,
    expected_revoked_tool: str | None = None,
    expected_active_tool: str | None = None,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Strictly read-only probe verifying P3-C lifecycle recommendations, profile revision & action-capability readback."""
    base = persona_url.rstrip("/")
    headers = {
        "Authorization": f"Bearer {persona_auth_token}",
        "X-Tenant-Id": tenant_id,
        "Accept": "application/json",
    }
    st_prof, prof = _http_get_json(f"{base}/api/personas/{persona_id}/tool-profile", headers=headers, timeout=timeout_seconds)
    st_recs, recs = _http_get_json(
        f"{base}/api/personas/{persona_id}/tool-lifecycle/recommendations",
        headers=headers,
        timeout=timeout_seconds,
    )
    st_cap, cap = _http_get_json(
        f"{base}/api/personas/{persona_id}/action-capability?run_purpose=daily_cycle",
        headers=headers,
        timeout=timeout_seconds,
    )

    failures: list[str] = []
    if st_prof != 200 or not isinstance(prof, dict):
        failures.append(f"tool_profile_read_failed:http_{st_prof}")
    if st_recs != 200 or not isinstance(recs, dict):
        failures.append(f"lifecycle_recommendations_read_failed:http_{st_recs}")
    if st_cap != 200 or not isinstance(cap, dict):
        failures.append(f"action_capability_read_failed:http_{st_cap}")

    eff_tools = set(cap.get("effective_tools") or []) if isinstance(cap, dict) else set()
    active_rev = str((prof or {}).get("active_revision") or "") if isinstance(prof, dict) else ""
    cap_rev = str((cap or {}).get("active_profile_revision") or (cap or {}).get("profile_revision") or "") if isinstance(cap, dict) else ""
    if active_rev and cap_rev and active_rev != cap_rev:
        failures.append(f"profile_revision_mismatch:{active_rev}!={cap_rev}")
    if expected_revoked_tool and expected_revoked_tool in eff_tools:
        failures.append(f"revoked_tool_still_effective:{expected_revoked_tool}")
    if expected_active_tool and expected_active_tool not in eff_tools:
        failures.append(f"expected_active_tool_missing:{expected_active_tool}")

    gov_check: dict[str, Any] | None = None
    if governance_url and governance_auth_token and decision_id:
        g_headers = {
            "Authorization": f"Bearer {governance_auth_token}",
            "Accept": "application/json",
        }
        st_gov, gov_body = _http_get_json(
            f"{governance_url.rstrip('/')}/api/governance/approvals/{decision_id}",
            headers=g_headers,
            timeout=timeout_seconds,
        )
        gov_check = {
            "http_status": st_gov,
            "decision_id": decision_id,
            "decision_state": gov_body.get("decision_state") if isinstance(gov_body, dict) else None,
        }
        if st_gov != 200:
            failures.append(f"governance_decision_read_failed:http_{st_gov}")

    return {
        "schema_version": TOOL_LIFECYCLE_PROBE_SCHEMA_VERSION,
        "readonly": True,
        "passed": len(failures) == 0,
        "persona_id": persona_id,
        "tenant_id": tenant_id,
        "active_profile_revision": active_rev,
        "action_capability_revision": cap_rev,
        "effective_tools": sorted(eff_tools),
        "revoked_decisions": sorted((prof or {}).get("revoked_decisions", {}).keys()) if isinstance(prof, dict) else [],
        "recommendation_count": int((recs or {}).get("count") or 0) if isinstance(recs, dict) else 0,
        "governance_readback": gov_check,
        "failures": failures,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Strictly read-only P3-C tool lifecycle governance acceptance probe")
    parser.add_argument("--probe", action="store_true", help="Run read-only probe")
    parser.add_argument("--persona-url", default=os.getenv("PANTHEON_PERSONA_API_URL", ""))
    parser.add_argument("--persona-id", default=os.getenv("PANTHEON_PROBE_PERSONA_ID", ""))
    parser.add_argument("--tenant-id", default=os.getenv("PANTHEON_PROBE_TENANT_ID", ""))
    parser.add_argument("--persona-auth-token", default=os.getenv("PANTHEON_PROBE_PERSONA_TOKEN", ""))
    parser.add_argument("--governance-url", default=os.getenv("PANTHEON_GOVERNANCE_API_URL", ""))
    parser.add_argument("--governance-auth-token", default=os.getenv("PANTHEON_PROBE_GOVERNANCE_TOKEN", ""))
    parser.add_argument("--decision-id", default=os.getenv("PANTHEON_PROBE_DECISION_ID", ""))
    parser.add_argument("--expected-revoked-tool", default=os.getenv("PANTHEON_PROBE_REVOKED_TOOL", ""))
    parser.add_argument("--expected-active-tool", default=os.getenv("PANTHEON_PROBE_ACTIVE_TOOL", ""))
    args = parser.parse_args(argv)

    missing = [
        name
        for name, val in (
            ("PANTHEON_PERSONA_API_URL", args.persona_url),
            ("PANTHEON_PROBE_PERSONA_ID", args.persona_id),
            ("PANTHEON_PROBE_TENANT_ID", args.tenant_id),
            ("PANTHEON_PROBE_PERSONA_TOKEN", args.persona_auth_token),
        )
        if not str(val or "").strip()
    ]
    if missing:
        print(json.dumps({"schema_version": TOOL_LIFECYCLE_PROBE_SCHEMA_VERSION, "status": "skipped", "missing_env": missing}))
        return 77

    report = probe_p3c_tool_lifecycle(
        persona_url=args.persona_url,
        persona_id=args.persona_id,
        tenant_id=args.tenant_id,
        persona_auth_token=args.persona_auth_token,
        governance_url=args.governance_url or None,
        governance_auth_token=args.governance_auth_token or None,
        decision_id=args.decision_id or None,
        expected_revoked_tool=args.expected_revoked_tool or None,
        expected_active_tool=args.expected_active_tool or None,
    )
    print(json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
