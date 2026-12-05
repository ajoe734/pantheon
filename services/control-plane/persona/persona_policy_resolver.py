"""
PersonaPolicyResolver — resolves effective policy decisions from persona policy references.

Converts the static policy reference fields on a Persona record
(route_policy_id, consult_policy_id, tool_profile_id) into a concrete,
auditable effective capability set.

Fail-closed rules
-----------------
- Suspended persona → all capabilities denied, return immediately.
- Unknown policy ID → that capability bucket is empty; denial reason added.
- Capital eligibility failure → denial reason added; does not empty other buckets.

Usage
-----
    from persona_policy_resolver import (
        ConsultPolicy,
        PersonaPolicyResolver,
        RoutePolicy,
        ToolProfile,
    )

    resolver = PersonaPolicyResolver(
        tool_profiles={"tp-default": ToolProfile("tp-default", ["web_search", "code_exec"])},
        route_policies={"rp-standard": RoutePolicy("rp-standard", allowed_workflows=["trade"])},
        consult_policies={"cp-standard": ConsultPolicy("cp-standard", allowed_skills=["market-analysis"])},
        binding_store=my_binding_store,   # optional; enables capital eligibility checks
    )

    result = resolver.resolve(persona)
    snapshot = resolver.resolve_to_snapshot(persona, snapshot_id="snap-1", generated_at=utc_now())
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone
from types import SimpleNamespace
from collections.abc import Mapping


def non_trading_identity_source(persona: Mapping[str, Any]) -> Optional[str]:
    """Existing advisory enrollment exclusions, independent of capital and capability.

    Owner records use metadata; BFF fixtures may flatten or camel-case it.
    Explicit advisory identity takes precedence over paper ownership/trading tags.
    Keep this module stdlib-only so isolated acceptance probes can load it.
    """
    metadata = persona.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}

    def values(*keys):
        return {str(source.get(key) or "").strip().lower()
                for source in (metadata, persona) for key in keys}

    if values("persona_class", "personaClass") & {"consult_panel", "agora_servant", "agora_advisor"}:
        return "persona_class"
    if values("origin") & {"private_servant", "agora_advisor"}:
        return "origin"
    if "user_private" in values("owner_scope", "ownerScope"):
        return "owner_scope"
    if "consult-panel.non-trading" in values("consult_policy_id", "consultPolicyId"):
        return "consult_policy_id"
    # Preserve the existing BFF's explicit Agora no-execution rule as well.
    if values("agora_user_id", "agoraUserId") - {""} and "none" in values("execution_authority"):
        return "agora_scope"
    return None


# ---------------------------------------------------------------------------
# Policy catalog entry types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolProfile:
    """A tool profile entry mapping a profile_id to allowed tools."""
    profile_id: str
    allowed_tools: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class RoutePolicy:
    """A route policy entry controlling allowed workflows and optional skills."""
    policy_id: str
    allowed_workflows: List[str] = field(default_factory=list)
    allowed_skills: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ConsultPolicy:
    """A consult policy entry controlling allowed consultation skills."""
    policy_id: str
    allowed_skills: List[str] = field(default_factory=list)
    # Panel personas (risk, red team) are consultable but never trade; a
    # consult policy with ``consultable=False`` keeps a persona off panels.
    consultable: bool = True


# Consult policy recorded on the risk / red team panel personas by the governed
# bootstrap (services.persona.consult_triggers.CONSULT_PANEL_POLICY_ID):
# consultable, no skills; with no tool or route policy they hold no trading
# authority.
BUILTIN_CONSULT_POLICIES: Dict[str, ConsultPolicy] = {
    "consult-panel.non-trading": ConsultPolicy(
        "consult-panel.non-trading", allowed_skills=[], consultable=True
    ),
}


# ---------------------------------------------------------------------------
# Resolution result
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PolicyResolutionResult:
    """
    The outcome of resolving a persona's policy references into effective capabilities.

    Check ``denied`` to see whether any resolution failed closed; examine
    ``denial_reasons`` for the specific causes.
    """
    effective_tools: List[str] = field(default_factory=list)
    effective_skills: List[str] = field(default_factory=list)
    effective_workflows: List[str] = field(default_factory=list)
    source_refs: List[str] = field(default_factory=list)
    denial_reasons: List[str] = field(default_factory=list)
    consultable: bool = False

    @property
    def denied(self) -> bool:
        """True when at least one resolution step was denied."""
        return bool(self.denial_reasons)


# ---------------------------------------------------------------------------
# PersonaPolicyResolver
# ---------------------------------------------------------------------------

class PersonaPolicyResolver:
    """
    Resolves effective policy decisions from persona policy reference fields.

    Constructed with a policy catalog. Call ``resolve()`` for a given Persona
    to get a ``PolicyResolutionResult``, or call ``resolve_to_snapshot()`` to
    produce a ``CapabilitySnapshot`` in one step.

    Parameters
    ----------
    tool_profiles    : mapping of profile_id → ToolProfile
    route_policies   : mapping of policy_id → RoutePolicy
    consult_policies : mapping of policy_id → ConsultPolicy
    binding_store    : optional PersonaCapitalBindingStore; enables capital
                       eligibility checks when resolve() is called with
                       capital_pool_id and target_scope.
    """

    def __init__(
        self,
        tool_profiles: Optional[Dict[str, ToolProfile]] = None,
        route_policies: Optional[Dict[str, RoutePolicy]] = None,
        consult_policies: Optional[Dict[str, ConsultPolicy]] = None,
        binding_store: Any = None,
    ) -> None:
        self._tool_profiles: Dict[str, ToolProfile] = tool_profiles or {}
        self._route_policies: Dict[str, RoutePolicy] = route_policies or {}
        # Built-in panel policy first so a caller catalog can never be
        # required to carry it, and can never weaken it by reusing its id.
        self._consult_policies: Dict[str, ConsultPolicy] = {
            **(consult_policies or {}),
            **BUILTIN_CONSULT_POLICIES,
        }
        self._binding_store = binding_store

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def resolve(
        self,
        persona: Any,
        *,
        capital_pool_id: Optional[str] = None,
        target_scope: Optional[str] = None,
    ) -> PolicyResolutionResult:
        """
        Resolve effective capabilities for the given persona.

        Parameters
        ----------
        persona         : Persona object (must have persona_id, status,
                          tool_profile_id, route_policy_id, consult_policy_id).
        capital_pool_id : When provided together with target_scope, the binding
                          store is consulted to verify capital eligibility.
        target_scope    : Deployment scope for capital eligibility
                          (paper/canary/live).  Ignored when capital_pool_id
                          is absent.

        Returns
        -------
        PolicyResolutionResult
        """
        denial_reasons: List[str] = []
        effective_tools: List[str] = []
        effective_skills: List[str] = []
        effective_workflows: List[str] = []
        source_refs: List[str] = []
        consultable = False

        persona_id: str = str(getattr(persona, "persona_id", "") or "")

        # 1. Suspended persona — fail completely closed; no further checks.
        admin_status = str(getattr(persona, "status", "") or "").lower()
        if admin_status == "suspended":
            return PolicyResolutionResult(
                denial_reasons=[
                    f"persona {persona_id!r} is suspended; all capability access denied"
                ],
            )

        # 2. Resolve tool profile.
        tool_profile_id: Optional[str] = getattr(persona, "tool_profile_id", None)
        if tool_profile_id:
            profile = self._tool_profiles.get(tool_profile_id)
            if profile is None:
                denial_reasons.append(
                    f"tool_profile_id {tool_profile_id!r} is unknown; tool access denied (fail closed)"
                )
            else:
                effective_tools = list(profile.allowed_tools)
                source_refs.append(f"tool_profile:{tool_profile_id}")

        # 3. Resolve route policy.
        route_policy_id: Optional[str] = getattr(persona, "route_policy_id", None)
        if route_policy_id:
            route_policy = self._route_policies.get(route_policy_id)
            if route_policy is None:
                denial_reasons.append(
                    f"route_policy_id {route_policy_id!r} is unknown; workflow/route access denied (fail closed)"
                )
            else:
                effective_workflows = list(route_policy.allowed_workflows)
                for skill in route_policy.allowed_skills:
                    if skill not in effective_skills:
                        effective_skills.append(skill)
                source_refs.append(f"route_policy:{route_policy_id}")

        # 4. Resolve consult policy.
        consult_policy_id: Optional[str] = getattr(persona, "consult_policy_id", None)
        if consult_policy_id:
            consult_policy = self._consult_policies.get(consult_policy_id)
            if consult_policy is None:
                denial_reasons.append(
                    f"consult_policy_id {consult_policy_id!r} is unknown; consult skill access denied (fail closed)"
                )
            else:
                for skill in consult_policy.allowed_skills:
                    if skill not in effective_skills:
                        effective_skills.append(skill)
                source_refs.append(f"consult_policy:{consult_policy_id}")
                consultable = bool(consult_policy.consultable)

        # 5. Capital eligibility — only when both capital_pool_id and target_scope
        #    are provided and a binding_store is configured.
        if capital_pool_id and target_scope and self._binding_store is not None:
            may_deploy: bool = self._binding_store.persona_may_deploy_to(
                persona_id=persona_id,
                capital_pool_id=capital_pool_id,
                target_scope=target_scope,
            )
            if not may_deploy:
                denial_reasons.append(
                    f"capital eligibility denied: persona {persona_id!r} has no active "
                    f"binding for pool {capital_pool_id!r} at scope {target_scope!r}"
                )
            else:
                source_refs.append(f"capital_binding:{capital_pool_id}:{target_scope}")

        return PolicyResolutionResult(
            effective_tools=effective_tools,
            effective_skills=effective_skills,
            effective_workflows=effective_workflows,
            source_refs=source_refs,
            denial_reasons=denial_reasons,
            consultable=consultable,
        )

    def resolve_to_snapshot(
        self,
        persona: Any,
        snapshot_id: str,
        generated_at: str,
        *,
        capital_pool_id: Optional[str] = None,
        target_scope: Optional[str] = None,
    ) -> Any:
        """
        Resolve and produce a ``CapabilitySnapshot`` in one call.

        Imports ``CapabilitySnapshot`` from ``persona_registry`` at call time to
        avoid circular imports at module load.
        """
        from persona_registry import CapabilitySnapshot  # local import; avoids circular dep

        result = self.resolve(
            persona,
            capital_pool_id=capital_pool_id,
            target_scope=target_scope,
        )
        return CapabilitySnapshot(
            snapshot_id=snapshot_id,
            persona_id=str(getattr(persona, "persona_id", "") or ""),
            generated_at=generated_at,
            effective_tools=result.effective_tools,
            effective_skills=result.effective_skills,
            effective_workflows=result.effective_workflows,
            restrictions=[],
            source_refs=result.source_refs,
            denial_reasons=result.denial_reasons,
        )


_RESEARCH_READONLY_PURPOSE = "research_readonly"
_RESEARCH_READONLY_BLOCKING_RESTRICTIONS = frozenset(
    {"advisory_only", "no_execution", "deny_all", "no_tools", "revoked", "suspended"}
)
_NON_LIVE_CAPITAL_PURPOSES = frozenset(
    {"daily_cycle", "consultation", "panel_interpretation", _RESEARCH_READONLY_PURPOSE}
)
_UNSET: Any = object()


def _is_action_capability_admitted(evaluated: Mapping[str, Any], run_purpose: str) -> bool:
    if run_purpose == "consultation":
        return (
            evaluated.get("status") == "advisory_only"
            and evaluated.get("reason") == "consultation_run_is_advisory"
        )
    return evaluated.get("status") == "allowed" and evaluated.get("executable") is True


def _evaluate_single_snapshot_action_capability(
    persona: Mapping[str, Any], snapshot: Mapping[str, Any] | None, *,
    run_purpose: str = "daily_cycle", requirements: Mapping[str, Any] | None = None,
    resolver: PersonaPolicyResolver | None = None, owner_available: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    from integrations.openclaw.persona_agent_sync import (
        PERSONA_AGENT_TOOL_PROFILE,
        PERSONA_CAPABILITY_SNAPSHOT_TOOL,
        PERSONA_RESEARCH_READONLY_TOOL_PROFILE,
        active_harness_version,
    )

    pid = persona.get("persona_id")
    is_research_readonly = run_purpose == _RESEARCH_READONLY_PURPOSE
    out = {"persona_id": pid, "status": "owner_unavailable", "executable": False,
           "can_be_assigned": False, "can_receive_persona_action": False,
           "can_execute_in_current_run": False, "can_mutate_trading_state": False,
           "consultation_can_mutate_trading_state": False, "run_purpose": run_purpose,
           "effective_tools": [], "effective_workflows": [], "accessible_data": [],
           "allowed_deliverables": [], "denial_reasons": []}

    def deny(status, reason):
        out.update(status=status, reason=reason, blocked_reason=reason, denial_reasons=[reason])
        return out

    if not owner_available:
        return deny("owner_unavailable", "capability_owner_unavailable")
    if persona.get("status") != "active" or persona.get("lifecycle_state") in {"frozen", "retired"}:
        return deny("suspended", "persona_not_active")
    persona_tenant = ""
    if is_research_readonly:
        if persona.get("lifecycle_state") != "research_only" or non_trading_identity_source(persona) is not None:
            return deny("advisory_only", "persona_not_enrolled_for_research_readonly")
        persona_meta = persona.get("metadata") if isinstance(persona.get("metadata"), Mapping) else {}
        persona_tenant = str(persona.get("tenant_id") or "").strip()
        if (
            not persona_tenant
            or persona_meta.get("research_readonly_enabled") is not True
            or str(persona_meta.get("execution_authority") or "").strip() != "none"
        ):
            return deny("advisory_only", "research_readonly_not_enabled")
    elif persona.get("lifecycle_state") not in {"paper_owner", "paper_running"} or non_trading_identity_source(persona):
        return deny("advisory_only", "persona_not_enrolled_for_daily_execution")
    if not snapshot or snapshot.get("persona_id") != pid:
        return deny("owner_unavailable", "capability_snapshot_missing")
    meta = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), Mapping) else {}
    if meta.get("canonical_write_authority") != "persona_service":
        return deny("downgraded_access", "unverified_capability_authority")
    if is_research_readonly:
        if meta.get("scope") != _RESEARCH_READONLY_PURPOSE:
            return deny("advisory_only", "snapshot_scope_not_research_readonly")
        if str(meta.get("tenant_id") or "").strip() != persona_tenant:
            return deny("downgraded_access", "snapshot_tenant_binding_mismatch")
    if meta.get("access_status") in {"expired", "downgraded", "revoked"}:
        return deny("expired_access" if meta["access_status"] == "expired" else "downgraded_access",
                    "capability_access_" + str(meta["access_status"]))
    if meta.get("expires_at"):
        try:
            expires = datetime.fromisoformat(str(meta["expires_at"]).replace("Z", "+00:00"))
            if expires <= (now or datetime.now(timezone.utc)):
                return deny("expired_access", "capability_expired")
        except (ValueError, TypeError):
            return deny("expired_access", "capability_expiry_invalid")

    advisory_receipt = False
    workflow: Mapping[str, Any] | None = None
    if is_research_readonly:
        readonly_ceiling = set(PERSONA_RESEARCH_READONLY_TOOL_PROFILE["allow"])
        raw_tools = {str(t).strip() for t in (snapshot.get("effective_tools") or []) if str(t).strip()}
        if raw_tools - readonly_ceiling:
            return deny("downgraded_access", "snapshot_exceeds_research_readonly_ceiling")
        tools = raw_tools & readonly_ceiling
        workflows = {str(w).strip() for w in (snapshot.get("effective_workflows") or []) if str(w).strip()}
    else:
        version, reason = active_harness_version(persona)
        if not version:
            return deny("no_workflow", reason)
        surface = version["surface"]
        # A paper_advisory receipt is the advisory purpose's ceiling only. For the
        # registered daily actor it carries no daily grant either way, so the daily
        # ceiling derives from the broker profile, the active harness and owner
        # policy below. Explicit restrictions/expiry above and below still apply.
        advisory_receipt = meta.get("scope") == "paper_advisory" and run_purpose == "daily_cycle"
        granted_tools = PERSONA_AGENT_TOOL_PROFILE["allow"] if advisory_receipt else snapshot.get("effective_tools")
        tools = set(granted_tools or []) & set(PERSONA_AGENT_TOOL_PROFILE["allow"])
        # 'read' is the established harness permission for brokered decision reads.
        harness_tools = set(surface["guardrails"]["allowed_tools"])
        if "read" not in harness_tools:
            tools &= harness_tools
        workflows = set(snapshot.get("effective_workflows") or [])
        if advisory_receipt:
            workflows.add("persona_daily_cycle")  # only valid with the five-step active harness checked below
        workflow = surface["workflow"]

    if persona.get("tool_profile_id") or persona.get("route_policy_id"):
        resolved = (resolver or PersonaPolicyResolver()).resolve(SimpleNamespace(**persona))
        if persona.get("tool_profile_id"):
            tools &= set(resolved.effective_tools)
        if persona.get("route_policy_id"):
            workflows &= set(resolved.effective_workflows)
        if resolved.denied:
            return deny("no_workflow", "; ".join(resolved.denial_reasons))

    restrictions = {str(r).strip() for r in (snapshot.get("restrictions") or []) if str(r).strip()}
    if is_research_readonly:
        if restrictions & _RESEARCH_READONLY_BLOCKING_RESTRICTIONS:
            return deny("advisory_only", "snapshot_advisory_only")
        if PERSONA_CAPABILITY_SNAPSHOT_TOOL not in tools:
            return deny("downgraded_access", "capability_snapshot_tool_unavailable")
        allowed_caps = {
            str(c).strip()
            for c in (snapshot.get("allowed_capabilities") or snapshot.get("capabilities") or [])
            if str(c).strip()
        }
        if _RESEARCH_READONLY_PURPOSE not in allowed_caps:
            return deny("downgraded_access", "research_readonly_capability_not_granted")
    else:
        if not workflows.intersection({"persona_daily_cycle", "pantheon.persona.daily-cycle"}) or not {
                "observe", "orient", "decide", "act", "learn"} <= set((workflow or {}).get("steps") or []):
            return deny("no_workflow", "effective_daily_workflow_missing")
        if "persona_proposal_submit" not in tools:
            return deny("downgraded_access", "decision_tool_unavailable")
        if restrictions & {"advisory_only", "no_execution", "read_only"}:
            return deny("advisory_only", "snapshot_advisory_only")

    req = dict(requirements or {})
    accessible = {str(d).strip() for d in (meta.get("accessible_data") or []) if str(d).strip()}
    revoked = restrictions | {str(d).strip() for d in (meta.get("revoked_data") or []) if str(d).strip()}
    required = {str(d).strip() for d in (req.get("required_data") or []) if str(d).strip()}
    gated = {r["dataset"]: r for r in (persona.get("required_data_sources") or [])
             if isinstance(r, Mapping) and r.get("dataset") and r.get("policy_gates")}
    if req.get("requires_market_data") or req.get("evidence_scope") == "market_data":
        required |= set(gated)
    unhealthy = set(meta.get("unhealthy_data") or []) | {
        k for k, v in (meta.get("data_health") or {}).items()
        if v in {False, "unhealthy", "degraded", "failed", "unavailable"}
    }
    failed_gates = meta.get("failed_policy_gates") if isinstance(meta.get("failed_policy_gates"), Mapping) else {}
    missing = set(required - accessible) | (required & revoked)
    for ds in required & set(gated):
        src = gated[ds]
        gates = set(src.get("policy_gates") or [])
        if (src.get("source_class") == "seed_only"
                or ("no_live_capital" in gates and run_purpose not in _NON_LIVE_CAPITAL_PURPOSES)
                or ("require_connector_approved" in gates and (not src.get("connector_candidates") or ds in set(meta.get("unapproved_connectors") or [])))
                or ("require_schedule_active" in gates and ds in set(meta.get("inactive_schedules") or []))
                or ("require_source_health_ok" in gates and ds in unhealthy)
                or failed_gates.get(ds)):
            missing.add(ds)
    if missing:
        out["missing_data"] = sorted(missing)
        return deny("restricted_data", "deliverable_data_not_accessible")

    if is_research_readonly:
        if req.get("deliverable_kind"):
            return deny("downgraded_access", "deliverable_not_granted")
        out.update(
            status="allowed",
            reason="owner_research_readonly_verified",
            blocked_reason=None,
            executable=True,
            can_be_assigned=False,
            can_receive_persona_action=False,
            can_execute_in_current_run=True,
            can_mutate_trading_state=False,
            consultation_can_mutate_trading_state=False,
            effective_tools=sorted(tools),
            effective_workflows=sorted(workflows),
            accessible_data=sorted(accessible - revoked),
            allowed_deliverables=[],
            snapshot_id=snapshot.get("snapshot_id"),
            scope=_RESEARCH_READONLY_PURPOSE,
        )
        return out

    deliverable = req.get("deliverable_kind", "research_note")
    granted = advisory_receipt or "research_note" in snapshot.get("allowed_capabilities", [])
    if deliverable != "research_note" or not granted:
        return deny("downgraded_access", "deliverable_not_granted")
    out.update(status="allowed", reason="owner_access_and_daily_workflow_verified",
               blocked_reason=None, effective_tools=sorted(tools), effective_workflows=sorted(workflows),
               accessible_data=sorted(accessible - revoked), allowed_deliverables=["research_note"],
               snapshot_id=snapshot.get("snapshot_id"), can_be_assigned=True, can_receive_persona_action=True)
    if run_purpose != "daily_cycle":
        out.update(status="advisory_only", reason="consultation_run_is_advisory", blocked_reason="consultation_run_is_advisory")
        return out
    out.update(executable=True, can_execute_in_current_run=True)
    return out


def evaluate_participant_action_capability(
    persona: Mapping[str, Any], snapshot: Mapping[str, Any] | None, *,
    run_purpose: str = "daily_cycle", requirements: Mapping[str, Any] | None = None,
    resolver: PersonaPolicyResolver | None = None, owner_available: bool = True,
    now: datetime | None = None, current_snapshot: Any = _UNSET,
) -> dict[str, Any]:
    """Join owner-issued access with the active harness and the broker's ceiling.

    The caller must read both records from their owners. Inline meeting/BFF
    snapshots are never inputs to this function. A label cannot confer access.
    Referenced policies must resolve; absent references use the owner harness.
    Supports both ordinary daily/consultation evaluation and the explicitly
    opted-in, snapshot-only ``research_readonly`` pilot through one shared
    authority.

    When ``current_snapshot`` is supplied (explicit historical session read),
    the bound historical ``snapshot`` stays the frozen identity and upper bound
    (newer widening never expands the old session), while ``current_snapshot``
    governs live executability (revocation, expiry, narrowing, or owner
    unavailability immediately takes effect).
    """
    from integrations.openclaw.persona_agent_sync import PERSONA_CAPABILITY_SNAPSHOT_TOOL

    bound_eval = _evaluate_single_snapshot_action_capability(
        persona,
        snapshot,
        run_purpose=run_purpose,
        requirements=requirements,
        resolver=resolver,
        owner_available=owner_available,
        now=now,
    )
    if current_snapshot is _UNSET:
        return bound_eval

    bound_id = snapshot.get("snapshot_id") if isinstance(snapshot, Mapping) else None
    cur_id = current_snapshot.get("snapshot_id") if isinstance(current_snapshot, Mapping) else None
    same_snapshot = (
        current_snapshot is snapshot
        or (bound_id is not None and cur_id is not None and bound_id == cur_id)
    )
    if same_snapshot:
        out = dict(bound_eval)
        if bound_id is not None:
            out["snapshot_id"] = bound_id
        out["current_snapshot_id"] = cur_id
        out["current_status"] = bound_eval.get("status")
        out["current_reason"] = bound_eval.get("reason")
        out["narrowed_tools"] = []
        return out

    current_eval = _evaluate_single_snapshot_action_capability(
        persona,
        current_snapshot,
        run_purpose=run_purpose,
        requirements=requirements,
        resolver=resolver,
        owner_available=owner_available,
        now=now,
    )
    bound_admitted = _is_action_capability_admitted(bound_eval, run_purpose)
    current_admitted = _is_action_capability_admitted(current_eval, run_purpose)

    if not current_admitted:
        out = dict(current_eval)
        if bound_id is not None:
            out["snapshot_id"] = bound_id
        else:
            out.pop("snapshot_id", None)
        out.update(
            executable=False,
            can_be_assigned=False,
            can_receive_persona_action=False,
            can_execute_in_current_run=False,
            can_mutate_trading_state=False,
            consultation_can_mutate_trading_state=False,
            effective_tools=[],
            effective_workflows=[],
            accessible_data=[],
            allowed_deliverables=[],
            current_snapshot_id=cur_id,
            current_status=current_eval.get("status"),
            current_reason=current_eval.get("reason"),
            narrowed_tools=[],
        )
        return out

    if not bound_admitted:
        out = dict(bound_eval)
        if bound_id is not None:
            out["snapshot_id"] = bound_id
        out.update(
            current_snapshot_id=cur_id,
            current_status=current_eval.get("status"),
            current_reason=current_eval.get("reason"),
            narrowed_tools=[],
        )
        return out

    bound_tools = set(bound_eval.get("effective_tools") or [])
    current_tools = set(current_eval.get("effective_tools") or [])
    tools = sorted(bound_tools & current_tools)
    narrowed_tools = sorted(bound_tools - current_tools)
    workflows = sorted(
        set(bound_eval.get("effective_workflows") or [])
        & set(current_eval.get("effective_workflows") or [])
    )
    accessible_data = sorted(
        set(bound_eval.get("accessible_data") or [])
        & set(current_eval.get("accessible_data") or [])
    )
    allowed_deliverables = sorted(
        set(bound_eval.get("allowed_deliverables") or [])
        & set(current_eval.get("allowed_deliverables") or [])
    )

    def _deny_intersection(status: str, reason: str) -> dict[str, Any]:
        denied = dict(bound_eval)
        if bound_id is not None:
            denied["snapshot_id"] = bound_id
        denied.update(
            status=status,
            reason=reason,
            blocked_reason=reason,
            denial_reasons=[reason],
            executable=False,
            can_be_assigned=False,
            can_receive_persona_action=False,
            can_execute_in_current_run=False,
            can_mutate_trading_state=False,
            consultation_can_mutate_trading_state=False,
            effective_tools=[],
            effective_workflows=[],
            accessible_data=[],
            allowed_deliverables=[],
            current_snapshot_id=cur_id,
            current_status=current_eval.get("status"),
            current_reason=current_eval.get("reason"),
            narrowed_tools=narrowed_tools,
        )
        return denied

    if run_purpose == _RESEARCH_READONLY_PURPOSE:
        if PERSONA_CAPABILITY_SNAPSHOT_TOOL not in tools:
            return _deny_intersection("downgraded_access", "capability_snapshot_tool_unavailable")
    else:
        if not set(workflows).intersection({"persona_daily_cycle", "pantheon.persona.daily-cycle"}):
            return _deny_intersection("no_workflow", "effective_daily_workflow_missing")
        if "persona_proposal_submit" not in tools:
            return _deny_intersection("downgraded_access", "decision_tool_unavailable")
        deliverable = (requirements or {}).get("deliverable_kind", "research_note")
        if deliverable not in allowed_deliverables:
            return _deny_intersection("downgraded_access", "deliverable_not_granted")

    out = dict(bound_eval)
    if bound_id is not None:
        out["snapshot_id"] = bound_id
    out.update(
        executable=bool(bound_eval.get("executable") and current_eval.get("executable")),
        can_be_assigned=bool(bound_eval.get("can_be_assigned") and current_eval.get("can_be_assigned")),
        can_receive_persona_action=bool(
            bound_eval.get("can_receive_persona_action") and current_eval.get("can_receive_persona_action")
        ),
        can_execute_in_current_run=bool(
            bound_eval.get("can_execute_in_current_run") and current_eval.get("can_execute_in_current_run")
        ),
        can_mutate_trading_state=False,
        consultation_can_mutate_trading_state=False,
        effective_tools=tools,
        effective_workflows=workflows,
        accessible_data=accessible_data,
        allowed_deliverables=allowed_deliverables,
        current_snapshot_id=cur_id,
        current_status=current_eval.get("status"),
        current_reason=current_eval.get("reason"),
        narrowed_tools=narrowed_tools,
    )
    return out
