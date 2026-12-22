"""Versioned Persona tool profile revision owner, Governance verification, sync & revocation (P1-B).

Reuses the sole Persona write owner (``PersistentPersonaOwner`` via atomic
``try_metadata_cas``), the existing immutable ``PersistentCapabilitySnapshotOwner``,
the existing ``PersistentToolCapabilityRequestOwner``, Governance canonical readback
(``ApprovalReader`` / ``ApprovalEvidence.require_valid``), and OpenClaw's
``sync_and_verify_persona_tool_profile`` under ``agent_registry_lock``.

No parallel capability database, no new storage table, and no recurring job is introduced.

State invariants:
* ``approved`` (Governance decided) != ``applied`` (CAS-committed pending revision) !=
  ``effective`` (Gateway synced, config read back, and immutable CapabilitySnapshot issued).
* Engineering approvals, worker activation, and data entitlements are distinct decisions
  and NEVER automatically grant tool usage on a Persona profile.
* CAS on ``expected_base_revision`` fails closed (HTTP 409) on stale or concurrent bases;
  stale bases are never silently widened.
* Revocation, expiry, and kill switches take immediate precedence over historical
  snapshots, caches, and software rollbacks via durable ``revoked_decisions`` tombstones
  and live Governance readback.
"""
from __future__ import annotations

import copy
import inspect
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from pydantic import BaseModel, ConfigDict, Field

from integrations.openclaw.persona_agent_sync import (
    NATIVE_TOOL_SEARCH_TOOLS,
    PERSONA_AGENT_TOOL_PROFILE,
    build_governed_persona_tool_profile,
    is_forbidden_persona_tool,
    PERSONA_NATIVE_AGENT_TOOL_PROFILE,
    persona_native_v3_enabled_for_persona,
    persona_native_v3_rollback_active,
    persona_tool_profile_config_digest,
    persona_tool_profile_revision,
    sync_and_verify_persona_tool_profile,
)
from services.control_plane.persona.persona_policy_resolver import non_trading_identity_source
from services.governance import approval_targets
from services.governance.approval_authority import (
    ApprovalEvidence,
    ApprovalInvalid,
    ApprovalReader,
    ApprovalUnavailable,
    configured_approval_reader,
)

PROFILE_STATE_KEY = "tool_profile_state"
PROFILE_STATE_SCHEMA_VERSION = "persona_tool_profile_state.v1"

# Bounded in-record storage caps inside existing persona.personas metadata (0 new tables/jobs).
MAX_PROFILE_REVISIONS_PER_PERSONA = 50
MAX_REVOKED_DECISIONS_PER_PERSONA = 200
MAX_APPLIED_DECISIONS_PER_PERSONA = 200
MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA = 50

_REQUEST_TERMINAL_REASONS = frozenset({
    "request_rejected",
    "request_declined",
    "request_expired",
    "request_revoked",
})
_SYNC_ABORT_REASONS = frozenset({
    "approval_revoked",
    "approval_expired",
    "approval_superseded",
}) | _REQUEST_TERMINAL_REASONS


def _utc_now(now_fn: Callable[[], datetime] | None = None) -> str:
    dt = (now_fn or (lambda: datetime.now(timezone.utc)))()
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_aware(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return None
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def apply_grants_enabled() -> bool:
    """Emergency rollback switch: disabling freezes new grant applications while keeping reads/revokes."""
    raw = os.getenv("PANTHEON_TOOL_PROFILE_GRANT_APPLY_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def grant_kill_switch_active() -> bool:
    """Immediate kill switch stripping dynamically granted tools across all sessions."""
    raw = os.getenv("PANTHEON_PERSONA_TOOL_GRANTS_KILL_SWITCH", "false").strip().lower()
    return raw in {"1", "true", "yes", "on"}


class ToolProfileRevisionError(ValueError):
    """Fail-closed domain error with explicit HTTP status and machine reason."""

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


class _StaleActiveRevisionSnapshotError(RuntimeError):
    """Raised when an effective revision snapshot write is superseded by a newer active revision."""

    def __init__(self, expected_revision: str, active_revision: str) -> None:
        super().__init__(
            f"stale_active_revision_snapshot:expected={expected_revision},active={active_revision}"
        )
        self.expected_revision = expected_revision
        self.active_revision = active_revision


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ApplyToolProfileDecisionRequest(_Strict):
    request_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    decision_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    expected_base_revision: str = Field(min_length=1, max_length=200, pattern=r"\S")


class SyncToolProfileRevisionRequest(_Strict):
    revision_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    decision_id: str = Field(min_length=1, max_length=200, pattern=r"\S")


class ReconcileRevocationRequest(_Strict):
    decision_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    reason: str = Field(default="", max_length=500)
    emergency_revoke: bool = False
    policy_sla_seconds: float = Field(default=60.0, ge=1.0, le=86400.0)
    last_allowed_at: str | None = Field(default=None, max_length=80)
    first_denied_at: str | None = Field(default=None, max_length=80)


class RollbackToolProfileRequest(_Strict):
    target_revision_id: str = Field(min_length=1, max_length=200, pattern=r"\S")
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")
    freeze_new_grants: bool = True


class SetGrantFreezeRequest(_Strict):
    frozen_new_grants: bool
    kill_switch_active: bool | None = None
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")


GovernanceDecisionReader = Callable[[str], ApprovalEvidence]
GatewayProfileSyncer = Callable[..., dict[str, Any]]


def default_governance_decision_reader() -> GovernanceDecisionReader | None:
    """Build the canonical Governance HTTP reader from configured environment if present."""
    base_url = (
        os.getenv("PERSONA_GOVERNANCE_BASE_URL")
        or os.getenv("PANTHEON_GOVERNANCE_API_URL")
        or os.getenv("PANTHEON_GOVERNANCE_SERVICE_URL")
        or ""
    ).strip()
    if not base_url:
        return None
    try:
        reader = configured_approval_reader("PERSONA", base_url=base_url)
        return reader.get
    except ApprovalUnavailable:
        token = (
            os.getenv("PERSONA_GOVERNANCE_SERVICE_TOKEN")
            or os.getenv("PANTHEON_GOVERNANCE_SERVICE_TOKEN")
            or ""
        ).strip()
        if not token:
            return None
        try:
            return ApprovalReader(base_url=base_url, service_token=token).get
        except ApprovalUnavailable:
            return None


def _native_v3_enabled_for_revision(
    revision: Optional[Mapping[str, Any]],
    persona_id: str,
    persona: Optional[Mapping[str, Any]] = None,
) -> bool:
    """True when a derived profile must keep the P0-C v3 native tools (grant/revoke/rollback transitions).

    Honors the single rollback switch; otherwise v3 survives when the persona is enrolled or the
    source revision already carried the full native tool set.
    """
    if persona_native_v3_rollback_active():
        return False
    if persona_native_v3_enabled_for_persona(persona_id, persona):
        return True
    if persona and (persona.get("metadata") or {}).get("native_tool_profile_v3_enabled") is False:
        return False
    if not isinstance(revision, Mapping):
        return False
    allowed = {str(t) for t in (revision.get("allowed_tools") or [])}
    return set(PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"]) <= allowed


def _build_initial_profile_state(
    persona: Mapping[str, Any],
    *,
    now_iso: str,
) -> dict[str, Any]:
    """Construct the baseline r1 profile revision from the persona's governed baseline profile."""
    persona_id = str(persona.get("persona_id") or "")
    tenant_id = str(persona.get("tenant_id") or "")
    v3_enabled = persona_native_v3_enabled_for_persona(persona_id, persona)
    base_profile = build_governed_persona_tool_profile(enable_native_search_and_subagent=v3_enabled)
    base_digest = persona_tool_profile_config_digest(base_profile)
    existing_rev = str((persona.get("metadata") or {}).get("profile_revision") or "").strip()
    rev_id = existing_rev or persona_tool_profile_revision(base_profile)
    baseline_rev: dict[str, Any] = {
        "revision_id": rev_id,
        "revision_number": 1,
        "base_revision_id": None,
        "state": "effective",
        "allowed_tools": list(base_profile["allow"]),
        "denied_tools": list(base_profile["deny"]),
        "exec_policy": dict(base_profile["exec"]),
        "tool_search": dict(base_profile["toolSearch"]) if isinstance(base_profile.get("toolSearch"), Mapping) else None,
        "config_digest": base_digest,
        "approved_delta": {
            "added_tools": [],
            "removed_tools": [],
            "tool_pins": {},
        },
        "active_grants": {},
        "grant_binding": None,
        "snapshot_id": None,
        "gateway_sync": None,
        "applied_by": "system:baseline",
        "applied_at": str(persona.get("created_at") or now_iso),
        "effective_at": str(persona.get("created_at") or now_iso),
        "revoked_at": None,
        "revoked_by": None,
        "revocation_reason": None,
    }
    return {
        "schema_version": PROFILE_STATE_SCHEMA_VERSION,
        "persona_id": persona_id,
        "tenant_id": tenant_id,
        "active_revision": rev_id,
        "active_revision_number": 1,
        "pending_revision": None,
        "frozen_new_grants": False,
        "kill_switch_active": False,
        "revisions": [baseline_rev],
        "revoked_decisions": {},
        "applied_decisions": {},
    }


def _find_revision(state: Mapping[str, Any], revision_id: str | None) -> dict[str, Any] | None:
    if not revision_id:
        return None
    for item in state.get("revisions") or []:
        if isinstance(item, Mapping) and str(item.get("revision_id") or "") == revision_id:
            return dict(item)
    return None


def _is_revision_gateway_verified(rev: Mapping[str, Any] | None) -> bool:
    if not isinstance(rev, Mapping):
        return False
    gs = rev.get("gateway_sync")
    if not isinstance(gs, Mapping):
        return False
    if (
        gs.get("verified") is False
        or gs.get("pending_retry") is True
        or gs.get("snapshot_pending") is True
    ):
        return False
    return (
        str(gs.get("verified_revision") or "") == str(rev.get("revision_id") or "")
        and str(gs.get("config_digest") or "") == str(rev.get("config_digest") or "")
    )


_EVICTABLE_RECOMMENDATION_STATUSES = frozenset({
    "retained",
    "deprioritised",
    "executed",
    "revoked",
    "replaced",
    "rejected",
    "expired",
    "blocked",
    "risk_clue_recorded",
})
_PROTECTED_PENDING_SYNC_RECOMMENDATION_STATUSES = frozenset({
    "applied_pending_sync",
    "revoked_pending_sync",
})


def _is_protected_pending_sync_recommendation(item: Mapping[str, Any], state: Mapping[str, Any]) -> bool:
    status = str(item.get("status") or "").strip()
    if status in _PROTECTED_PENDING_SYNC_RECOMMENDATION_STATUSES:
        return True
    facts = item.get("facts") if isinstance(item.get("facts"), Mapping) else {}
    rev_fact = (
        facts.get("profile_revision_submitted")
        if isinstance(facts.get("profile_revision_submitted"), Mapping)
        else {}
    )
    rt_fact = (
        facts.get("runtime_readback_verified")
        if isinstance(facts.get("runtime_readback_verified"), Mapping)
        else {}
    )
    applied_rev_id = str(rev_fact.get("applied_revision_id") or "").strip()
    pending_rev_id = str(state.get("pending_revision") or "").strip()
    if pending_rev_id and applied_rev_id and applied_rev_id == pending_rev_id:
        return True
    if (
        rev_fact.get("submitted") is True
        and rt_fact.get("verified") is not True
        and status not in _EVICTABLE_RECOMMENDATION_STATUSES
    ):
        return True
    return False


def _is_evictable_recommendation(item: Any, state: Mapping[str, Any]) -> bool:
    return (
        isinstance(item, Mapping)
        and str(item.get("status") or "").strip() in _EVICTABLE_RECOMMENDATION_STATUSES
        and not _is_protected_pending_sync_recommendation(item, state)
    )


def _prune_bounded_state(state: dict[str, Any]) -> None:
    """Enforce hard in-record caps without ever dropping active, pending, or baseline r1 revisions."""
    revs = list(state.get("revisions") or [])
    if len(revs) > MAX_PROFILE_REVISIONS_PER_PERSONA:
        protected = {
            str(state.get("active_revision") or ""),
            str(state.get("pending_revision") or ""),
        }
        baseline_id = next(
            (
                str(r.get("revision_id") or "")
                for r in revs
                if isinstance(r, Mapping) and int(r.get("revision_number") or 0) == 1 and r.get("revision_id")
            ),
            str(revs[0].get("revision_id") or "") if revs and isinstance(revs[0], Mapping) else "",
        )
        if baseline_id:
            protected.add(baseline_id)
        terminal_rev_states = {
            "superseded",
            "revoked",
            "rolled_back",
            "invalidated",
            "replaced",
            "apply_failed",
            "failed",
            "expired",
        }
        pruned: list[dict[str, Any]] = []
        to_drop = len(revs) - MAX_PROFILE_REVISIONS_PER_PERSONA
        # Pass 1: drop oldest non-protected terminal/historical revisions first.
        for rev in revs:
            rid = str(rev.get("revision_id") or "") if isinstance(rev, Mapping) else ""
            rstate = str(rev.get("state") or "").strip().lower() if isinstance(rev, Mapping) else ""
            if to_drop > 0 and rid not in protected and rstate in terminal_rev_states:
                to_drop -= 1
                continue
            pruned.append(rev)
        # Pass 2: if still over hard cap (e.g. non-terminal historical revisions), drop oldest non-protected.
        if len(pruned) > MAX_PROFILE_REVISIONS_PER_PERSONA:
            to_drop2 = len(pruned) - MAX_PROFILE_REVISIONS_PER_PERSONA
            strict_pruned: list[dict[str, Any]] = []
            for rev in pruned:
                rid = str(rev.get("revision_id") or "") if isinstance(rev, Mapping) else ""
                if to_drop2 > 0 and rid not in protected:
                    to_drop2 -= 1
                    continue
                strict_pruned.append(rev)
            pruned = strict_pruned
        state["revisions"] = pruned

    # Protect decision IDs referenced by active or pending revisions when trimming decision maps.
    referenced_decisions: set[str] = set()
    for rev in state.get("revisions") or []:
        if not isinstance(rev, Mapping):
            continue
        rid = str(rev.get("revision_id") or "")
        if rid not in {str(state.get("active_revision") or ""), str(state.get("pending_revision") or "")}:
            continue
        grants = rev.get("active_grants")
        if isinstance(grants, Mapping):
            for pin in grants.values():
                if isinstance(pin, Mapping) and pin.get("governance_decision_id"):
                    referenced_decisions.add(str(pin["governance_decision_id"]).strip())
        gb = rev.get("grant_binding")
        if isinstance(gb, Mapping) and gb.get("decision_id"):
            referenced_decisions.add(str(gb["decision_id"]).strip())

    for key, cap in (
        ("revoked_decisions", MAX_REVOKED_DECISIONS_PER_PERSONA),
        ("applied_decisions", MAX_APPLIED_DECISIONS_PER_PERSONA),
    ):
        mapping = dict(state.get(key) or {})
        if len(mapping) > cap:
            to_drop = len(mapping) - cap
            for old_key in list(mapping.keys()):
                if to_drop <= 0:
                    break
                if old_key in referenced_decisions:
                    continue
                mapping.pop(old_key, None)
                to_drop -= 1
            if len(mapping) > cap:
                for old_key in list(mapping.keys())[: len(mapping) - cap]:
                    mapping.pop(old_key, None)
            state[key] = mapping

    recs = state.get("lifecycle_recommendations")
    if isinstance(recs, list) and len(recs) > MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA:
        to_drop = len(recs) - MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
        kept: list[dict[str, Any]] = []
        for item in recs:
            if to_drop > 0 and _is_evictable_recommendation(item, state):
                to_drop -= 1
                continue
            kept.append(item)
        if len(kept) > MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA:
            to_drop = len(kept) - MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA
            protected_kept: list[dict[str, Any]] = []
            for item in kept:
                if (
                    to_drop > 0
                    and not (isinstance(item, Mapping) and _is_protected_pending_sync_recommendation(item, state))
                ):
                    to_drop -= 1
                    continue
                protected_kept.append(item)
            kept = protected_kept
        if len(kept) > MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA:
            kept = kept[-MAX_LIFECYCLE_RECOMMENDATIONS_PER_PERSONA:]
        state["lifecycle_recommendations"] = kept


def _active_non_revoked_grants(
    rev: Mapping[str, Any],
    *,
    revoked_decisions: set[str],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    raw = rev.get("active_grants")
    if not isinstance(raw, Mapping):
        return {}
    live: dict[str, dict[str, Any]] = {}
    for tool_name, pin in raw.items():
        clean = str(tool_name).strip()
        if (
            not clean
            or not approval_targets.is_allowed_grant_tool(clean)
            or is_forbidden_persona_tool(clean)
            or not isinstance(pin, Mapping)
        ):
            continue
        dec_id = str(pin.get("governance_decision_id") or "").strip()
        exp = _parse_iso_aware(pin.get("expires_at"))
        if not dec_id or dec_id in revoked_decisions or exp is None or exp <= now:
            continue
        live[clean] = copy.deepcopy(dict(pin))
    return live


def _extract_grant_decision_ids(grants: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(grants, Mapping):
        return set()
    ids: set[str] = set()
    for pin in grants.values():
        if isinstance(pin, Mapping):
            dec_id = str(pin.get("governance_decision_id") or "").strip()
            if dec_id:
                ids.add(dec_id)
    return ids


def _revision_was_effective(rev: Mapping[str, Any] | None) -> bool:
    return isinstance(rev, Mapping) and bool(str(rev.get("effective_at") or "").strip())


def _check_applied_decision_for_reapply(
    st: Mapping[str, Any],
    *,
    decision_id: str,
    request_id: str,
    content_digest: str,
) -> dict[str, Any] | None:
    """Validate whether a decision can be replayed, re-applied (only if never effective), or rejected."""
    applied_map = st.get("applied_decisions") or {}
    if decision_id in applied_map:
        existing_rev_id = str(applied_map[decision_id])
        existing_rev = _find_revision(st, existing_rev_id)
        if existing_rev is None:
            raise ToolProfileRevisionError("decision_replay_conflict", 409)
        existing_binding = existing_rev.get("grant_binding") or {}
        if (
            existing_binding.get("request_id") != request_id
            or existing_binding.get("content_digest") != content_digest
        ):
            raise ToolProfileRevisionError("decision_replay_conflict", 409)
        existing_state = str(existing_rev.get("state") or "")
        if existing_state in {"applied", "effective"}:
            return {
                **existing_rev,
                "active_revision": st["active_revision"],
                "pending_revision": st.get("pending_revision"),
                "effective": existing_state == "effective",
                "idempotent_replay": True,
            }
        if existing_state == "superseded" and not _revision_was_effective(existing_rev):
            # If the previous pending revision was superseded before ever becoming effective
            # (for example after an upstream inherited grant was revoked), allow clean re-application.
            return None
        if existing_state in {"revoked", "rolled_back", "replaced"}:
            raise ToolProfileRevisionError(
                "approval_revoked",
                409,
                f"Governance decision {decision_id!r} was previously {existing_state} and cannot be re-applied",
            )
        raise ToolProfileRevisionError(
            "decision_already_consumed",
            409,
            f"Governance decision {decision_id!r} was already effective on revision {existing_rev_id!r} ({existing_state}) and cannot be re-applied",
        )

    # Defense-in-depth scan over revision history even if applied_decisions was popped or pruned.
    for hist_rev in st.get("revisions") or []:
        if not isinstance(hist_rev, Mapping):
            continue
        hist_binding = hist_rev.get("grant_binding") if isinstance(hist_rev.get("grant_binding"), Mapping) else {}
        if str(hist_binding.get("decision_id") or "").strip() != decision_id:
            continue
        hist_state = str(hist_rev.get("state") or "")
        if hist_state in {"revoked", "rolled_back", "replaced"}:
            raise ToolProfileRevisionError(
                "approval_revoked",
                409,
                f"Governance decision {decision_id!r} was previously {hist_state} and cannot be re-applied",
            )
        if _revision_was_effective(hist_rev) and hist_state != "effective":
            raise ToolProfileRevisionError(
                "decision_already_consumed",
                409,
                f"Governance decision {decision_id!r} was already effective on revision {hist_rev.get('revision_id')!r} ({hist_state}) and cannot be re-applied",
            )
    return None


def _extract_tool_pins_from_grant_scope(
    grant_scope: Mapping[str, Any],
    *,
    decision_id: str,
    expires_at: str,
) -> dict[str, dict[str, Any]]:
    raw_tools = [str(t).strip() for t in (grant_scope.get("granted_tools") or []) if str(t).strip()]
    explicit_pins = grant_scope.get("tool_pins") if isinstance(grant_scope.get("tool_pins"), Mapping) else {}
    pins: dict[str, dict[str, Any]] = {}
    for tool_name in raw_tools:
        specific = explicit_pins.get(tool_name) if isinstance(explicit_pins.get(tool_name), Mapping) else {}
        pins[tool_name] = {
            "tool_version": str(specific.get("tool_version") or grant_scope.get("tool_version") or "").strip(),
            "schema_digest": str(specific.get("schema_digest") or grant_scope.get("schema_digest") or "").strip(),
            "server_id": str(specific.get("server_id") or grant_scope.get("server_id") or "").strip(),
            "data_classes": list(grant_scope.get("data_classes") or []),
            "read_write_behavior": str(grant_scope.get("read_write_behavior") or "read_only").strip(),
            "governance_decision_id": decision_id,
            "expires_at": expires_at,
        }
    return pins


class PersistentToolProfileRevisionOwner:
    """Sole Persona profile revision owner wired into Persona service write_owner."""

    def __init__(
        self,
        persona_owner: Any,
        *,
        capability_owner: Any,
        request_owner: Any,
        governance_reader: GovernanceDecisionReader | None = None,
        gateway_syncer: GatewayProfileSyncer | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.personas = persona_owner
        self.capabilities = capability_owner
        self.requests = request_owner
        self._governance_reader = governance_reader
        self._gateway_syncer = gateway_syncer
        self.now = now

    def _get_governance_reader(self) -> GovernanceDecisionReader:
        reader = self._governance_reader or default_governance_decision_reader()
        if reader is None:
            raise ToolProfileRevisionError(
                "governance_reader_unconfigured",
                503,
                "Canonical Governance decision reader is not configured",
            )
        return reader

    def _read_governance_decision(self, decision_id: str) -> ApprovalEvidence:
        reader = self._get_governance_reader()
        try:
            raw = reader(decision_id)
        except ApprovalUnavailable as exc:
            raise ToolProfileRevisionError("governance_unavailable", 503, str(exc)) from exc
        except ApprovalInvalid as exc:
            raise ToolProfileRevisionError("governance_decision_not_found_or_denied", 404, str(exc)) from exc
        except ToolProfileRevisionError:
            raise
        except Exception as exc:
            raise ToolProfileRevisionError("governance_unavailable", 503, type(exc).__name__) from exc
        if isinstance(raw, ApprovalEvidence):
            return raw
        if isinstance(raw, Mapping):
            try:
                return ApprovalEvidence.model_validate(dict(raw))
            except ValueError as exc:
                raise ToolProfileRevisionError("governance_decision_malformed", 502, str(exc)) from exc
        raise ToolProfileRevisionError("governance_decision_malformed", 502)

    def _require_ordinary_active_persona(self, persona_id: str, tenant_id: str) -> Any:
        from services.persona.write_owner import PersonaNotFound

        try:
            persona = self.personas.get(persona_id)
        except PersonaNotFound as exc:
            raise ToolProfileRevisionError("persona_not_found", 404) from exc
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            # Hide cross-tenant existence per owner policy.
            raise ToolProfileRevisionError("persona_not_found", 404)
        persona_dict = persona.model_dump(mode="json")
        if persona.status != "active" or persona.lifecycle_state in {"frozen", "retired"}:
            raise ToolProfileRevisionError("persona_not_active", 403)
        if persona.lifecycle_state == "consultable" or non_trading_identity_source(persona_dict) is not None:
            raise ToolProfileRevisionError("consultation_or_non_trading_persona_forbidden", 403)
        if (persona.metadata or {}).get("research_readonly_enabled") is True:
            raise ToolProfileRevisionError("research_readonly_persona_forbidden", 403)
        if persona.lifecycle_state not in {"paper_owner", "paper_running"}:
            raise ToolProfileRevisionError("persona_not_enrolled_for_daily_execution", 403)
        return persona

    def _ensure_state_dict(self, persona: Any) -> dict[str, Any]:
        meta = persona.metadata if isinstance(persona.metadata, Mapping) else {}
        existing = meta.get(PROFILE_STATE_KEY)
        if isinstance(existing, Mapping) and existing.get("schema_version") == PROFILE_STATE_SCHEMA_VERSION:
            return copy.deepcopy(dict(existing))
        return _build_initial_profile_state(persona.model_dump(mode="json"), now_iso=_utc_now(self.now))

    def get_profile_state(self, *, persona_id: str, tenant_id: str) -> dict[str, Any]:
        from services.persona.write_owner import PersonaNotFound

        try:
            persona = self.personas.get(persona_id)
        except PersonaNotFound as exc:
            raise ToolProfileRevisionError("persona_not_found", 404) from exc
        if not persona.tenant_id or persona.tenant_id != tenant_id:
            raise ToolProfileRevisionError("persona_not_found", 404)
        state = self._ensure_state_dict(persona)
        now_dt = self.now()
        revoked_set = set((state.get("revoked_decisions") or {}).keys())
        active_rev = _find_revision(state, state.get("active_revision"))
        live_grants = (
            _active_non_revoked_grants(active_rev, revoked_decisions=revoked_set, now=now_dt)
            if active_rev is not None
            else {}
        )
        kill_on = grant_kill_switch_active() or bool(state.get("kill_switch_active"))
        return {
            **state,
            "kill_switch_active": kill_on,
            "active_grants": {} if kill_on else live_grants,
        }

    def verify_decision_for_request(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str,
        decision_id: str,
        allowed_decision_kinds: frozenset[str] = frozenset({"tool_use_grant"}),
    ) -> tuple[Any, dict[str, Any], ApprovalEvidence, dict[str, Any]]:
        """Step 2: Canonical Governance readback + exact subject/version/digest/scope/expiry checks."""
        from services.persona.tool_capability_requests import (
            TERMINAL_REQUEST_STATES,
            ToolCapabilityRequestError,
        )

        persona = self._require_ordinary_active_persona(persona_id, tenant_id)
        try:
            req_record = self.requests.get(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=request_id,
            )
        except ToolCapabilityRequestError as exc:
            raise ToolProfileRevisionError(exc.reason, exc.status_code, exc.detail) from exc

        if str(req_record.get("governance_decision_id") or "") != decision_id:
            raise ToolProfileRevisionError(
                "decision_request_binding_mismatch",
                422,
                "decision_id does not match the ToolCapabilityRequest's canonical governance_decision_id",
            )

        req_status = str(req_record.get("status") or "").strip().lower()
        if req_status in TERMINAL_REQUEST_STATES:
            raise ToolProfileRevisionError(
                f"request_{req_status}",
                409,
                f"ToolCapabilityRequest {request_id!r} is in terminal status {req_status!r} and cannot be applied or activated",
                extra={"request_status": req_status},
            )

        evidence = self._read_governance_decision(decision_id)
        now_dt = self.now()

        # Classify explicit lifecycle rejections before generic ApprovalEvidence.require_valid.
        if evidence.decision_state in {"proposed", "under_review"}:
            raise ToolProfileRevisionError("approval_not_decided", 409, f"decision_state is {evidence.decision_state}")
        if evidence.decision_state == "revoked" or evidence.revoked_at:
            raise ToolProfileRevisionError("approval_revoked", 409, "Governance decision has been revoked")
        if evidence.decision_state == "superseded" or evidence.superseded_by:
            raise ToolProfileRevisionError("approval_superseded", 409, "Governance decision has been superseded")
        if evidence.decision == "rejected":
            raise ToolProfileRevisionError("approval_rejected", 422, "Governance decision was rejected")
        if evidence.conditions or evidence.decision == "approved_with_conditions":
            raise ToolProfileRevisionError(
                "approval_conditions_unsatisfied",
                422,
                "Approval carries unsatisfied conditions and cannot be applied automatically",
            )
        ev_meta_pre = getattr(evidence, "metadata", None)
        pre_scope = approval_targets.grant_scope_of(ev_meta_pre if isinstance(ev_meta_pre, Mapping) else None)
        pre_kind = str((pre_scope or {}).get("decision_kind") or "").strip()
        exp_dt = _parse_iso_aware(evidence.expires_at)
        if pre_kind != "tool_revoke" and (exp_dt is None or exp_dt <= now_dt):
            raise ToolProfileRevisionError("approval_expired", 409, "Governance decision is missing expiry or expired")

        req_params = req_record.get("request") if isinstance(req_record.get("request"), Mapping) else {}
        expected: dict[str, Any] = {
            "tenant_id": tenant_id,
            "target_type": "tool_capability_request",
            "target_id": request_id,
            "target_version": str(req_record.get("version") or ""),
            "persona_id": persona_id,
            "proposal_content_digest": str(req_record.get("content_digest") or ""),
            "subject.request_id": request_id,
            "subject.persona_id": persona_id,
            "subject.content_digest": str(req_record.get("content_digest") or ""),
            "subject.run_purpose": "daily_cycle",
            "subject.capability_gap_type": str(req_params.get("capability_gap_type") or ""),
            "subject.requested_operation": str(req_params.get("requested_operation") or ""),
        }
        try:
            evidence.require_valid(expected=expected, now=now_dt)
        except ApprovalInvalid as exc:
            raise ToolProfileRevisionError("approval_verification_failed", 422, str(exc)) from exc

        ev_meta = getattr(evidence, "metadata", None)
        grant_scope = approval_targets.grant_scope_of(ev_meta if isinstance(ev_meta, Mapping) else None)
        if grant_scope is None:
            raise ToolProfileRevisionError(
                "grant_scope_missing",
                422,
                "Governance approval is missing locked grant_scope binding",
            )
        decision_kind = str(grant_scope.get("decision_kind") or "").strip()
        if decision_kind not in allowed_decision_kinds:
            raise ToolProfileRevisionError(
                "decision_not_tool_use_grant",
                422,
                f"Governance decision_kind={decision_kind!r} is not permitted for this profile action",
            )
        if decision_kind in {"tool_use_grant", "tool_replace"} and str(req_params.get("capability_gap_type") or "") != "existing_tool_permission":
            raise ToolProfileRevisionError(
                "decision_not_tool_use_grant",
                422,
                "Only existing_tool_permission requests with a tool_use_grant or tool_replace decision can modify a Persona profile",
            )
        scope_errs = approval_targets.grant_scope_errors(
            grant_scope,
            subject=approval_targets.subject_of(ev_meta if isinstance(ev_meta, Mapping) else None),
            tenant_id=tenant_id,
            persona_id=persona_id,
            target_id=request_id,
            target_version=str(req_record.get("version") or ""),
            content_digest=str(req_record.get("content_digest") or ""),
        )
        if scope_errs:
            raise ToolProfileRevisionError("grant_scope_invalid", 422, "; ".join(scope_errs))
        return persona, req_record, evidence, copy.deepcopy(dict(grant_scope))

    def _read_request_terminal_status(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str | None,
    ) -> str | None:
        if not request_id:
            return None
        from services.persona.tool_capability_requests import TERMINAL_REQUEST_STATES

        try:
            cur_req = self.requests.get(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=request_id,
            )
        except Exception:
            return None
        if isinstance(cur_req, Mapping):
            req_st = str(cur_req.get("status") or "").strip().lower()
            if req_st in TERMINAL_REQUEST_STATES:
                return req_st
        return None

    def _record_request_apply_transition_guarded(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str | None,
        status: str,
        actor_id: str,
        applied_revision_id: str | None = None,
        effective_snapshot_id: str | None = None,
        profile_changed: bool | None = None,
        apply_last_error: str | None = None,
        governance_decision_state: str | None = None,
        governance_rationale: str | None = None,
        persona_summary: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Atomically CAS-update P1 request status unless it is already terminal.

        Returns ``(committed_record, observed_terminal_status)``. On CAS conflict
        where the winning record is terminal, stops immediately without retrying
        and returns ``(None, winning_terminal_status)``.
        """
        if not request_id:
            return None, None
        from services.persona.tool_capability_requests import TERMINAL_REQUEST_STATES

        records = getattr(self.requests, "records", None)
        if (
            records is not None
            and callable(getattr(records, "get", None))
            and callable(getattr(records, "compare_and_set", None))
        ):
            now_fn = getattr(self.requests, "now", None) or self.now
            for _ in range(5):
                current = records.get(request_id)
                if not isinstance(current, Mapping):
                    return None, None
                cur_dict = dict(current)
                cur_status = str(cur_dict.get("status") or "").strip().lower()
                if cur_status in TERMINAL_REQUEST_STATES:
                    return None, cur_status
                now_iso = _utc_now(now_fn)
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
                committed, latest = records.compare_and_set(request_id, cur_dict, updated)
                if committed:
                    return copy.deepcopy(updated), None
                if latest is None:
                    return None, None
                if isinstance(latest, Mapping):
                    latest_status = str(latest.get("status") or "").strip().lower()
                    if latest_status in TERMINAL_REQUEST_STATES:
                        return None, latest_status
            term_st = self._read_request_terminal_status(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=request_id,
            )
            return None, term_st

        term_st = self._read_request_terminal_status(
            persona_id=persona_id,
            tenant_id=tenant_id,
            request_id=request_id,
        )
        if term_st is not None:
            return None, term_st
        res = self.requests.record_apply_transition(
            request_id=request_id,
            status=status,
            actor_id=actor_id,
            applied_revision_id=applied_revision_id,
            effective_snapshot_id=effective_snapshot_id,
            profile_changed=profile_changed,
            apply_last_error=apply_last_error,
            governance_decision_state=governance_decision_state,
            governance_rationale=governance_rationale,
            persona_summary=persona_summary,
        )
        return res, None

    def _record_request_apply_transition_if_non_terminal(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str | None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        committed, _ = self._record_request_apply_transition_guarded(
            persona_id=persona_id,
            tenant_id=tenant_id,
            request_id=request_id,
            **kwargs,
        )
        return committed

    def _issue_capability_snapshot(
        self,
        *,
        persona: Any,
        tenant_id: str,
        revision: Mapping[str, Any],
        revoked_decisions: set[str],
        actor_id: str,
    ) -> dict[str, Any]:
        return self._issue_capability_snapshot_impl(
            persona=persona,
            tenant_id=tenant_id,
            revision=revision,
            revoked_decisions=revoked_decisions,
            actor_id=actor_id,
        )

    def _issue_capability_snapshot_impl(
        self,
        *,
        persona: Any,
        tenant_id: str,
        revision: Mapping[str, Any],
        revoked_decisions: set[str],
        actor_id: str,
        snapshot_id_override: str | None = None,
        generated_at_override: str | None = None,
    ) -> dict[str, Any]:
        from services.persona.write_owner import (
            CapabilitySnapshotNotFound,
            UpsertCapabilitySnapshotRequest,
        )

        persona_id = persona.persona_id
        rev_id = str(revision["revision_id"])
        rev_state = str(revision.get("state") or "")
        fresh_st_for_snap: Mapping[str, Any] | None = None
        if rev_state == "effective":
            fresh_persona_for_snap = self.personas.get(persona_id)
            fresh_st_for_snap = self._ensure_state_dict(fresh_persona_for_snap)
            cur_active_id = str(fresh_st_for_snap.get("active_revision") or "").strip()
            if cur_active_id and cur_active_id != rev_id:
                raise _StaleActiveRevisionSnapshotError(rev_id, cur_active_id)
        now_dt = _parse_iso_aware(generated_at_override) if generated_at_override else None
        if now_dt is None:
            now_dt = self.now().astimezone(timezone.utc)
        prev_snap: Mapping[str, Any] = {}
        try:
            prev_snap = self.capabilities.get_for_persona(persona_id, "daily_cycle").model_dump(mode="json")
        except CapabilitySnapshotNotFound:
            prev_snap = {}
        prev_meta = prev_snap.get("metadata") if isinstance(prev_snap.get("metadata"), Mapping) else {}
        if rev_state == "effective" and fresh_st_for_snap is not None:
            prev_rev_id = str(prev_meta.get("profile_revision") or "").strip()
            if prev_rev_id and prev_rev_id != rev_id:
                prev_rev_row = _find_revision(fresh_st_for_snap, prev_rev_id)
                if prev_rev_row is not None and int(prev_rev_row.get("revision_number") or 0) > int(
                    revision.get("revision_number") or 0
                ):
                    recheck_st_for_snap = self._ensure_state_dict(self.personas.get(persona_id))
                    recheck_active_id = str(recheck_st_for_snap.get("active_revision") or "").strip()
                    if (
                        (recheck_active_id and recheck_active_id != rev_id)
                        or str(prev_rev_row.get("state") or "") == "effective"
                    ):
                        raise _StaleActiveRevisionSnapshotError(rev_id, recheck_active_id or prev_rev_id)
        prev_dt = _parse_iso_aware(prev_snap.get("generated_at"))
        if prev_dt is not None and now_dt <= prev_dt:
            now_dt = prev_dt + timedelta(microseconds=1)
        now_iso = now_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        prev_caps = list(prev_snap.get("capabilities") or ["research_note"])
        if "research_note" not in prev_caps:
            prev_caps.append("research_note")
        prev_workflows = list(prev_snap.get("effective_workflows") or ["persona_daily_cycle"])
        if "persona_daily_cycle" not in prev_workflows:
            prev_workflows.append("persona_daily_cycle")
        prev_skills = list(prev_snap.get("effective_skills") or [])
        prev_pins = copy.deepcopy(dict(prev_meta.get("tool_pins") or {})) if isinstance(prev_meta.get("tool_pins"), Mapping) else {}

        active_grants = copy.deepcopy(dict(revision.get("active_grants") or {}))
        merged_pins = {**prev_pins}
        for tool_name, pin in active_grants.items():
            merged_pins[tool_name] = {
                "version": pin.get("tool_version"),
                "tool_version": pin.get("tool_version"),
                "schema_digest": pin.get("schema_digest"),
                "server_id": pin.get("server_id"),
                "governance_decision_id": pin.get("governance_decision_id"),
                "expires_at": pin.get("expires_at"),
            }
        # Strip pins for tools no longer in allowed_tools so revoked tools cannot linger.
        allowed_set = set(revision.get("allowed_tools") or [])
        merged_pins = {k: v for k, v in merged_pins.items() if k in allowed_set}

        binding = revision.get("grant_binding") if isinstance(revision.get("grant_binding"), Mapping) else {}
        source_refs = [f"tool_profile_revision:{rev_id}"]
        if binding.get("decision_id"):
            source_refs.append(f"governance_decision:{binding['decision_id']}")
        if binding.get("request_id"):
            source_refs.append(f"tool_capability_request:{binding['request_id']}")

        snap_meta: dict[str, Any] = {
            **{
                k: v
                for k, v in prev_meta.items()
                if k not in {
                    "written_by",
                    "canonical_write_authority",
                    "access_status",
                    "granted_tools",
                    "tool_pins",
                    "governance_decision_id",
                    "tool_capability_request_id",
                    "profile_revision",
                    "base_profile_revision",
                }
            },
            "tenant_id": tenant_id,
            "scope": "daily_cycle",
            "profile_revision": rev_id,
            "base_profile_revision": revision.get("base_revision_id"),
            "granted_tools": active_grants,
            "tool_pins": merged_pins,
            "revoked_decisions": sorted(revoked_decisions),
        }
        if binding.get("decision_id"):
            snap_meta["governance_decision_id"] = binding["decision_id"]
        if binding.get("request_id"):
            snap_meta["tool_capability_request_id"] = binding["request_id"]

        snapshot_id = snapshot_id_override or f"snap-{persona_id}-{rev_id}"
        req = UpsertCapabilitySnapshotRequest(
            actor_id=actor_id,
            snapshot_id=snapshot_id,
            persona_id=persona_id,
            capabilities=list(dict.fromkeys(prev_caps)),
            effective_tools=list(revision["allowed_tools"]),
            effective_skills=prev_skills,
            effective_workflows=list(dict.fromkeys(prev_workflows)),
            restrictions=list(prev_snap.get("restrictions") or []),
            generated_at=now_iso,
            source_refs=source_refs,
            metadata=snap_meta,
        )
        saved = self.capabilities.upsert(req)
        return saved.model_dump(mode="json")

    def apply_approved_decision(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str,
        decision_id: str,
        expected_base_revision: str,
        actor_id: str,
    ) -> tuple[dict[str, Any], bool]:
        """Step 3: Verify canonical Governance decision and CAS-commit an 'applied' (pending sync) revision."""
        from services.persona.write_owner import PersonaConcurrentUpdate

        if not apply_grants_enabled():
            raise ToolProfileRevisionError(
                "tool_profile_grants_frozen",
                503,
                "New tool profile grant applications are currently frozen by rollback switch",
            )

        persona, req_record, evidence, grant_scope = self.verify_decision_for_request(
            persona_id=persona_id,
            tenant_id=tenant_id,
            request_id=request_id,
            decision_id=decision_id,
        )
        now_dt = self.now()
        now_iso = _utc_now(self.now)
        new_pins = _extract_tool_pins_from_grant_scope(
            grant_scope,
            decision_id=decision_id,
            expires_at=str(evidence.expires_at),
        )
        granted_tools = list(new_pins.keys())

        result_holder: dict[str, Any] = {}

        for _attempt in range(5):
            def _guard(cur: Any) -> bool:
                result_holder.clear()
                st = self._ensure_state_dict(cur)
                if st.get("frozen_new_grants") is True:
                    raise ToolProfileRevisionError(
                        "tool_profile_grants_frozen",
                        503,
                        "Persona tool profile new grants are frozen",
                    )
                if decision_id in (st.get("revoked_decisions") or {}):
                    raise ToolProfileRevisionError(
                        "approval_revoked",
                        409,
                        "Governance decision is already recorded as revoked for this Persona",
                    )
                replay_doc = _check_applied_decision_for_reapply(
                    st,
                    decision_id=decision_id,
                    request_id=request_id,
                    content_digest=str(req_record["content_digest"]),
                )
                if replay_doc is not None:
                    result_holder["replay"] = replay_doc
                    return False

                current_head = str(st.get("pending_revision") or st.get("active_revision") or "")
                if expected_base_revision != current_head:
                    raise ToolProfileRevisionError(
                        "base_revision_conflict",
                        409,
                        f"expected_base_revision={expected_base_revision!r} does not match current head={current_head!r}; reread current profile and reverify",
                        extra={
                            "expected_base_revision": expected_base_revision,
                            "current_active_revision": st.get("active_revision"),
                            "current_pending_revision": st.get("pending_revision"),
                            "repair_action": "reread_current_profile_and_reverify_or_resubmit",
                        },
                    )
                base_rev = _find_revision(st, current_head)
                if base_rev is None:
                    raise ToolProfileRevisionError("base_revision_not_found", 409)
                inv = self._find_invalid_inherited_grant(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    state=st,
                    revision=base_rev,
                    own_decision_id=decision_id,
                    now_dt=now_dt,
                    check_governance=False,
                    ignore_expired_only=(base_rev.get("state") == "effective"),
                )
                if inv is not None:
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked",
                        409,
                        inv["detail"],
                        extra={"_inherited_invalid": inv},
                    )
                return True

            def _updates(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                revoked_set = set((st.get("revoked_decisions") or {}).keys())
                head_id = str(st.get("pending_revision") or st.get("active_revision") or "")
                base_rev = _find_revision(st, head_id)
                if base_rev is None:
                    raise ToolProfileRevisionError("base_revision_not_found", 409)
                inherited_grants = _active_non_revoked_grants(base_rev, revoked_decisions=revoked_set, now=now_dt)
                merged_grants = {**inherited_grants, **new_pins}
                base_allow = list(base_rev.get("allowed_tools") or PERSONA_AGENT_TOOL_PROFILE["allow"])
                baseline_allow = set(PERSONA_AGENT_TOOL_PROFILE["allow"])
                extra_tools = sorted(t for t in merged_grants.keys() if t not in baseline_allow)
                try:
                    new_profile = build_governed_persona_tool_profile(
                        extra_granted_tools=extra_tools,
                        enable_native_search_and_subagent=_native_v3_enabled_for_revision(
                            base_rev, persona_id, cur.model_dump(mode="json"),
                        ),
                    )
                except ValueError as exc:
                    raise ToolProfileRevisionError("profile_validation_failed", 422, str(exc)) from exc

                next_num = max(
                    [int(r.get("revision_number") or 0) for r in (st.get("revisions") or []) if isinstance(r, Mapping)],
                    default=1,
                ) + 1
                cfg_digest = persona_tool_profile_config_digest(new_profile)
                rev_id = f"ptp-{persona_id}-r{next_num}:{cfg_digest[:12]}"
                added_tools = [t for t in new_profile["allow"] if t not in set(base_allow)]
                removed_tools = [t for t in base_allow if t not in set(new_profile["allow"])]
                new_rev: dict[str, Any] = {
                    "revision_id": rev_id,
                    "revision_number": next_num,
                    "base_revision_id": head_id,
                    "state": "applied",  # Applied in owner store; NOT yet effective until Gateway sync + readback!
                    "allowed_tools": list(new_profile["allow"]),
                    "denied_tools": list(new_profile["deny"]),
                    "exec_policy": dict(new_profile["exec"]),
                    "tool_search": dict(new_profile["toolSearch"]) if isinstance(new_profile.get("toolSearch"), Mapping) else None,
                    "config_digest": cfg_digest,
                    "approved_delta": {
                        "added_tools": added_tools,
                        "removed_tools": removed_tools,
                        "tool_pins": new_pins,
                    },
                    "active_grants": merged_grants,
                    "grant_binding": {
                        "decision_id": decision_id,
                        "decision_version": int(evidence.version),
                        "decision_event_id": str(evidence.event_id),
                        "decision_kind": str(grant_scope["decision_kind"]),
                        "request_id": request_id,
                        "request_version": str(req_record["version"]),
                        "content_digest": str(req_record["content_digest"]),
                        "tenant_id": tenant_id,
                        "persona_id": persona_id,
                        "run_purpose": "daily_cycle",
                        "actor_id": str(evidence.actor_id or ""),
                        "actor_role": str(evidence.actor_role or ""),
                        "decided_at": str(evidence.decided_at or ""),
                        "expires_at": str(evidence.expires_at or ""),
                    },
                    "snapshot_id": None,
                    "gateway_sync": None,
                    "applied_by": actor_id,
                    "applied_at": now_iso,
                    "effective_at": None,
                    "revoked_at": None,
                    "revoked_by": None,
                    "revocation_reason": None,
                }
                st["revisions"] = [*list(st.get("revisions") or []), new_rev]
                st["pending_revision"] = rev_id
                st["applied_decisions"] = {**(st.get("applied_decisions") or {}), decision_id: rev_id}
                _prune_bounded_state(st)
                result_holder["created"] = {
                    **new_rev,
                    "active_revision": st["active_revision"],
                    "pending_revision": rev_id,
                    "effective": False,
                    "idempotent_replay": False,
                }
                return {PROFILE_STATE_KEY: st}

            try:
                committed, _ = self.personas.try_metadata_cas(
                    persona_id,
                    guard=_guard,
                    metadata_updates=_updates,
                    actor_id=actor_id,
                )
            except ToolProfileRevisionError as exc:
                inv = exc.extra.get("_inherited_invalid")
                if isinstance(inv, Mapping):
                    cur_state = self._ensure_state_dict(self.personas.get(persona_id))
                    cur_base = _find_revision(cur_state, expected_base_revision)
                    base_binding = (
                        cur_base.get("grant_binding")
                        if isinstance(cur_base, Mapping) and isinstance(cur_base.get("grant_binding"), Mapping)
                        else {}
                    )
                    self._abort_for_invalid_inherited_grant(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=cur_state,
                        revision_id=expected_base_revision,
                        decision_id=str(base_binding.get("decision_id") or decision_id),
                        inv=inv,
                        actor_id=actor_id,
                        is_active_effective=False,
                        gateway_touched=False,
                    )
                    pub_extra: dict[str, Any] = {
                        "inherited_decision_id": inv.get("decision_id"),
                        "inherited_tool": inv.get("tool"),
                        "repair_action": "reread_current_profile_and_reapply",
                    }
                    if inv.get("request_status"):
                        pub_extra["inherited_request_status"] = inv["request_status"]
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked",
                        409,
                        str(inv.get("detail") or exc.detail),
                        extra=pub_extra,
                    ) from exc
                if exc.reason == "base_revision_conflict":
                    self._record_request_apply_transition_if_non_terminal(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=request_id,
                        status="apply_failed",
                        actor_id=actor_id,
                        apply_last_error="base_revision_conflict",
                        governance_decision_state="decided",
                    )
                raise
            except PersonaConcurrentUpdate:
                continue

            if not committed and "replay" in result_holder:
                return result_holder["replay"], False
            if committed and "created" in result_holder:
                created_rec = result_holder["created"]
                _, term_st = self._record_request_apply_transition_guarded(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                    status="applied",
                    actor_id=actor_id,
                    applied_revision_id=created_rec["revision_id"],
                    profile_changed=False,
                    apply_last_error=None,
                    governance_decision_state="decided",
                    governance_rationale=getattr(evidence, "rationale", None),
                    persona_summary="Capability grant applied to pending profile revision; awaiting Gateway sync and readback.",
                )
                if term_st is not None:
                    self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason=f"request_{term_st}",
                        governance_state=term_st,
                    )
                    raise ToolProfileRevisionError(
                        f"request_{term_st}",
                        409,
                        f"ToolCapabilityRequest {request_id!r} became terminal ({term_st!r}) during apply; pending revision invalidated",
                        extra={"request_status": term_st},
                    )
                return created_rec, True

        raise ToolProfileRevisionError("concurrent_profile_update", 409, "Concurrent profile update lost CAS retries")

    def _invoke_gateway_syncer(
        self,
        persona_dict: dict[str, Any],
        *,
        tool_profile: dict[str, Any],
        expected_revision: str,
        tenant_id: str,
        tool_grants: dict[str, Any],
        must_exclude_tools: list[str] | None = None,
    ) -> dict[str, Any]:
        assert self._gateway_syncer is not None
        kwargs: dict[str, Any] = {
            "tool_profile": tool_profile,
            "expected_revision": expected_revision,
            "tenant_id": tenant_id,
            "tool_grants": tool_grants,
        }
        if must_exclude_tools:
            try:
                sig = inspect.signature(self._gateway_syncer)
                if "must_exclude_tools" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    kwargs["must_exclude_tools"] = list(must_exclude_tools)
            except (TypeError, ValueError):
                pass
        return self._gateway_syncer(persona_dict, **kwargs)

    def apply_replacement_decision(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        request_id: str,
        decision_id: str,
        expected_base_revision: str,
        actor_id: str,
    ) -> tuple[dict[str, Any], bool]:
        """P3-C: Apply a Governance-approved tool_replace decision via CAS (swaps old tool/decision for pinned candidate)."""
        from services.persona.write_owner import PersonaConcurrentUpdate

        if not apply_grants_enabled():
            raise ToolProfileRevisionError(
                "tool_profile_grants_frozen",
                503,
                "New tool profile grant applications are currently frozen by rollback switch",
            )

        persona, req_record, evidence, grant_scope = self.verify_decision_for_request(
            persona_id=persona_id,
            tenant_id=tenant_id,
            request_id=request_id,
            decision_id=decision_id,
            allowed_decision_kinds=frozenset({"tool_replace"}),
        )
        replaces_tool = str(grant_scope.get("replaces_tool") or "").strip()
        replaces_version = str(grant_scope.get("replaces_version") or "").strip()
        replaces_decision_id = str(grant_scope.get("replaces_decision_id") or "").strip()
        baseline_allow = set(PERSONA_AGENT_TOOL_PROFILE["allow"])
        if replaces_tool in baseline_allow:
            raise ToolProfileRevisionError(
                "cannot_replace_baseline_tool",
                422,
                f"Baseline tool {replaces_tool!r} cannot be removed by tool_replace",
            )
        now_dt = self.now()
        now_iso = _utc_now(self.now)
        new_pins = _extract_tool_pins_from_grant_scope(
            grant_scope,
            decision_id=decision_id,
            expires_at=str(evidence.expires_at),
        )
        result_holder: dict[str, Any] = {}

        for _attempt in range(5):
            def _guard(cur: Any) -> bool:
                result_holder.clear()
                st = self._ensure_state_dict(cur)
                if st.get("frozen_new_grants") is True:
                    raise ToolProfileRevisionError("tool_profile_grants_frozen", 503, "Persona tool profile new grants are frozen")
                if decision_id in (st.get("revoked_decisions") or {}):
                    raise ToolProfileRevisionError("approval_revoked", 409, "Governance decision is already revoked")
                replay_doc = _check_applied_decision_for_reapply(
                    st,
                    decision_id=decision_id,
                    request_id=request_id,
                    content_digest=str(req_record["content_digest"]),
                )
                if replay_doc is not None:
                    result_holder["replay"] = replay_doc
                    return False
                current_head = str(st.get("pending_revision") or st.get("active_revision") or "")
                if expected_base_revision != current_head:
                    raise ToolProfileRevisionError(
                        "base_revision_conflict",
                        409,
                        f"expected_base_revision={expected_base_revision!r} does not match current head={current_head!r}",
                        extra={
                            "expected_base_revision": expected_base_revision,
                            "current_active_revision": st.get("active_revision"),
                            "current_pending_revision": st.get("pending_revision"),
                        },
                    )
                base_rev = _find_revision(st, current_head)
                if base_rev is None:
                    raise ToolProfileRevisionError("base_revision_not_found", 409)
                revoked_set = set((st.get("revoked_decisions") or {}).keys())
                inherited_grants = _active_non_revoked_grants(base_rev, revoked_decisions=revoked_set, now=now_dt)
                replaced_pin = inherited_grants.get(replaces_tool)
                if not isinstance(replaced_pin, Mapping):
                    raise ToolProfileRevisionError(
                        "replacement_target_pin_mismatch",
                        422,
                        f"Active grant pin for replaced tool {replaces_tool!r} not found on base revision",
                    )
                if replaces_version and str(replaced_pin.get("tool_version") or "").strip() != replaces_version:
                    raise ToolProfileRevisionError(
                        "replacement_target_pin_mismatch",
                        422,
                        f"Active grant version {replaced_pin.get('tool_version')!r} for {replaces_tool!r} does not match replaces_version {replaces_version!r}",
                    )
                if replaces_decision_id and str(replaced_pin.get("governance_decision_id") or "").strip() != replaces_decision_id:
                    raise ToolProfileRevisionError(
                        "replacement_target_pin_mismatch",
                        422,
                        f"Active grant decision {replaced_pin.get('governance_decision_id')!r} for {replaces_tool!r} does not match replaces_decision_id {replaces_decision_id!r}",
                    )
                inv = self._find_invalid_inherited_grant(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    state=st,
                    revision=base_rev,
                    own_decision_id=decision_id,
                    now_dt=now_dt,
                    check_governance=False,
                    exclude_tools={replaces_tool} if replaces_tool else None,
                    exclude_decisions={replaces_decision_id} if replaces_decision_id else None,
                    ignore_expired_only=(base_rev.get("state") == "effective"),
                )
                if inv is not None:
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked",
                        409,
                        inv["detail"],
                        extra={"_inherited_invalid": inv},
                    )
                return True

            def _updates(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                revoked_set = set((st.get("revoked_decisions") or {}).keys())
                head_id = str(st.get("pending_revision") or st.get("active_revision") or "")
                base_rev = _find_revision(st, head_id)
                if base_rev is None:
                    raise ToolProfileRevisionError("base_revision_not_found", 409)
                inherited_grants = _active_non_revoked_grants(base_rev, revoked_decisions=revoked_set, now=now_dt)
                # Strip the replaced tool and any grant bound to replaces_decision_id before adding candidate pin(s).
                filtered_grants = {
                    t: pin
                    for t, pin in inherited_grants.items()
                    if t != replaces_tool and str(pin.get("governance_decision_id") or "") != replaces_decision_id
                }
                merged_grants = {**filtered_grants, **new_pins}
                base_allow = list(base_rev.get("allowed_tools") or PERSONA_AGENT_TOOL_PROFILE["allow"])
                extra_tools = sorted(t for t in merged_grants.keys() if t not in baseline_allow)
                try:
                    new_profile = build_governed_persona_tool_profile(
                        extra_granted_tools=extra_tools,
                        enable_native_search_and_subagent=_native_v3_enabled_for_revision(
                            base_rev, persona_id, cur.model_dump(mode="json"),
                        ),
                    )
                except ValueError as exc:
                    raise ToolProfileRevisionError("profile_validation_failed", 422, str(exc)) from exc
                next_num = max(
                    [int(r.get("revision_number") or 0) for r in (st.get("revisions") or []) if isinstance(r, Mapping)],
                    default=1,
                ) + 1
                cfg_digest = persona_tool_profile_config_digest(new_profile)
                rev_id = f"ptp-{persona_id}-r{next_num}:{cfg_digest[:12]}"
                added_tools = [t for t in new_profile["allow"] if t not in set(base_allow)]
                removed_tools = [t for t in base_allow if t not in set(new_profile["allow"])]
                new_rev: dict[str, Any] = {
                    "revision_id": rev_id,
                    "revision_number": next_num,
                    "base_revision_id": head_id,
                    "state": "applied",
                    "allowed_tools": list(new_profile["allow"]),
                    "denied_tools": list(new_profile["deny"]),
                    "exec_policy": dict(new_profile["exec"]),
                    "tool_search": dict(new_profile["toolSearch"]) if isinstance(new_profile.get("toolSearch"), Mapping) else None,
                    "config_digest": cfg_digest,
                    "approved_delta": {
                        "added_tools": added_tools,
                        "removed_tools": removed_tools,
                        "tool_pins": new_pins,
                    },
                    "active_grants": merged_grants,
                    "grant_binding": {
                        "decision_id": decision_id,
                        "decision_version": int(evidence.version),
                        "decision_event_id": str(evidence.event_id),
                        "decision_kind": "tool_replace",
                        "request_id": request_id,
                        "request_version": str(req_record["version"]),
                        "content_digest": str(req_record["content_digest"]),
                        "tenant_id": tenant_id,
                        "persona_id": persona_id,
                        "run_purpose": "daily_cycle",
                        "actor_id": str(evidence.actor_id or ""),
                        "actor_role": str(evidence.actor_role or ""),
                        "decided_at": str(evidence.decided_at or ""),
                        "expires_at": str(evidence.expires_at or ""),
                    },
                    "replacement_binding": {
                        "replaces_tool": replaces_tool,
                        "replaces_version": replaces_version,
                        "replaces_decision_id": replaces_decision_id,
                        "candidate_tools": sorted(new_pins.keys()),
                        "canary_comparison_ref": str(grant_scope.get("canary_comparison_ref") or "").strip() or None,
                    },
                    "snapshot_id": None,
                    "gateway_sync": None,
                    "applied_by": actor_id,
                    "applied_at": now_iso,
                    "effective_at": None,
                    "revoked_at": None,
                    "revoked_by": None,
                    "revocation_reason": None,
                }
                st["revisions"] = [*list(st.get("revisions") or []), new_rev]
                st["pending_revision"] = rev_id
                st["applied_decisions"] = {**(st.get("applied_decisions") or {}), decision_id: rev_id}
                _prune_bounded_state(st)
                result_holder["created"] = {
                    **new_rev,
                    "active_revision": st["active_revision"],
                    "pending_revision": rev_id,
                    "effective": False,
                    "idempotent_replay": False,
                }
                return {PROFILE_STATE_KEY: st}

            try:
                committed, _ = self.personas.try_metadata_cas(
                    persona_id,
                    guard=_guard,
                    metadata_updates=_updates,
                    actor_id=actor_id,
                )
            except ToolProfileRevisionError as exc:
                inv = exc.extra.get("_inherited_invalid")
                if isinstance(inv, Mapping):
                    cur_state = self._ensure_state_dict(self.personas.get(persona_id))
                    cur_base = _find_revision(cur_state, expected_base_revision)
                    base_binding = (
                        cur_base.get("grant_binding")
                        if isinstance(cur_base, Mapping) and isinstance(cur_base.get("grant_binding"), Mapping)
                        else {}
                    )
                    self._abort_for_invalid_inherited_grant(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=cur_state,
                        revision_id=expected_base_revision,
                        decision_id=str(base_binding.get("decision_id") or decision_id),
                        inv=inv,
                        actor_id=actor_id,
                        is_active_effective=False,
                        gateway_touched=False,
                    )
                    pub_extra: dict[str, Any] = {
                        "inherited_decision_id": inv.get("decision_id"),
                        "inherited_tool": inv.get("tool"),
                        "repair_action": "reread_current_profile_and_reapply",
                    }
                    if inv.get("request_status"):
                        pub_extra["inherited_request_status"] = inv["request_status"]
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked",
                        409,
                        str(inv.get("detail") or exc.detail),
                        extra=pub_extra,
                    ) from exc
                raise
            except PersonaConcurrentUpdate:
                continue
            if not committed and "replay" in result_holder:
                return result_holder["replay"], False
            if committed and "created" in result_holder:
                created_rec = result_holder["created"]
                _, term_st = self._record_request_apply_transition_guarded(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                    status="applied",
                    actor_id=actor_id,
                    applied_revision_id=created_rec["revision_id"],
                    profile_changed=False,
                    apply_last_error=None,
                    governance_decision_state="decided",
                    governance_rationale=getattr(evidence, "rationale", None),
                    persona_summary="Tool replacement applied to pending profile revision; awaiting Gateway sync and readback.",
                )
                if term_st is not None:
                    self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason=f"request_{term_st}",
                        governance_state=term_st,
                    )
                    raise ToolProfileRevisionError(
                        f"request_{term_st}",
                        409,
                        f"ToolCapabilityRequest {request_id!r} became terminal ({term_st!r}) during apply; pending revision invalidated",
                        extra={"request_status": term_st},
                    )
                return created_rec, True

        raise ToolProfileRevisionError("concurrent_profile_update", 409, "Concurrent profile update lost CAS retries")

    def _capability_snapshot_matches_revision(
        self,
        *,
        persona_id: str,
        revision: Mapping[str, Any],
    ) -> bool:
        """Verify that the latest daily_cycle capability snapshot actually matches revision."""
        from services.persona.write_owner import CapabilitySnapshotNotFound

        rev_id = str(revision.get("revision_id") or "").strip()
        if not rev_id:
            return False
        rev_num = int(revision.get("revision_number") or 0)
        rev_reason = str(revision.get("revocation_reason") or "")
        expected_snap_id = str(revision.get("snapshot_id") or "").strip()
        gs = revision.get("gateway_sync") if isinstance(revision.get("gateway_sync"), Mapping) else None
        requires_snap = bool(
            expected_snap_id
            or rev_num > 1
            or rev_reason.startswith(("revoked_decision:", "rollback:"))
            or (gs is not None and gs.get("snapshot_pending") is True)
        )
        try:
            latest_snap = self.capabilities.get_for_persona(persona_id, "daily_cycle")
        except CapabilitySnapshotNotFound:
            return not requires_snap
        except Exception:
            return False

        snap_id = str(getattr(latest_snap, "snapshot_id", "") or "").strip()
        snap_meta = getattr(latest_snap, "metadata", None)
        snap_meta_map = snap_meta if isinstance(snap_meta, Mapping) else {}
        snap_rev_id = str(snap_meta_map.get("profile_revision") or "").strip()
        allowed_list = [str(t).strip() for t in (revision.get("allowed_tools") or []) if str(t).strip()]
        allowed_set = set(allowed_list)
        active_grants = revision.get("active_grants") if isinstance(revision.get("active_grants"), Mapping) else {}
        snap_grants = (
            snap_meta_map.get("granted_tools") if isinstance(snap_meta_map.get("granted_tools"), Mapping) else {}
        )
        snap_pins = snap_meta_map.get("tool_pins") if isinstance(snap_meta_map.get("tool_pins"), Mapping) else {}

        if not requires_snap:
            if set(snap_grants.keys()) != set(active_grants.keys()):
                return False
            if snap_rev_id and ":" in snap_rev_id and snap_rev_id != rev_id:
                return False
            if any(str(t).strip() not in allowed_set for t in snap_pins.keys()):
                return False
            return True

        snap_tools_set = {
            str(t).strip() for t in (getattr(latest_snap, "effective_tools", None) or []) if str(t).strip()
        }
        if snap_tools_set != allowed_set:
            return False
        if set(snap_grants.keys()) != set(active_grants.keys()):
            return False
        for tool_name, expected_pin in active_grants.items():
            actual_pin = snap_grants.get(tool_name)
            if not isinstance(expected_pin, Mapping) or not isinstance(actual_pin, Mapping):
                return False
            if str(actual_pin.get("governance_decision_id") or "").strip() != str(
                expected_pin.get("governance_decision_id") or ""
            ).strip():
                return False
            if str(actual_pin.get("tool_version") or "").strip() != str(
                expected_pin.get("tool_version") or ""
            ).strip():
                return False

        if any(str(t).strip() not in allowed_set for t in snap_pins.keys()):
            return False

        if snap_rev_id != rev_id:
            return False
        if expected_snap_id and snap_id != expected_snap_id:
            return False
        return True

    def _allocate_reconcile_snapshot_id(
        self,
        *,
        persona_id: str,
        revision_id: str,
        existing_snapshot_id: str | None = None,
    ) -> str:
        from services.persona.write_owner import CapabilitySnapshotNotFound

        canonical_snap_id = f"snap-{persona_id}-{revision_id}"
        if existing_snapshot_id and str(existing_snapshot_id).strip() == canonical_snap_id:
            return f"{canonical_snap_id}-reconcile-{uuid.uuid4().hex[:8]}"
        try:
            self.capabilities.get(canonical_snap_id)
        except CapabilitySnapshotNotFound:
            return canonical_snap_id
        except Exception:
            return f"{canonical_snap_id}-reconcile-{uuid.uuid4().hex[:8]}"
        return f"{canonical_snap_id}-reconcile-{uuid.uuid4().hex[:8]}"

    def _mark_current_active_pending_retry_cas(
        self,
        *,
        persona_id: str,
        actor_id: str,
        last_error: str,
        snapshot_pending: bool = False,
        extra_exclude_tools: Sequence[str] | None = None,
    ) -> bool:
        """Durably mark whichever revision is currently active as pending_retry via CAS."""
        from services.persona.write_owner import PersonaConcurrentUpdate

        now_iso = _utc_now(self.now)
        for _ in range(8):
            def _upd(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                active_id = str(st.get("active_revision") or "")
                for row in st.get("revisions") or []:
                    if isinstance(row, dict) and str(row.get("revision_id") or "") == active_id:
                        prev_gs = row.get("gateway_sync") if isinstance(row.get("gateway_sync"), Mapping) else {}
                        allowed_set = {
                            str(t).strip() for t in (row.get("allowed_tools") or []) if str(t).strip()
                        }
                        merged_exclude: set[str] = set()
                        for src in (
                            prev_gs.get("must_exclude_tools") or (),
                            (row.get("approved_delta") or {}).get("removed_tools") or (),
                            extra_exclude_tools or (),
                        ):
                            for item in src:
                                clean_t = str(item).strip()
                                if clean_t and clean_t not in allowed_set:
                                    merged_exclude.add(clean_t)
                        row["gateway_sync"] = {
                            **dict(prev_gs),
                            "attempted_at": now_iso,
                            "verified": False,
                            "pending_retry": True,
                            "snapshot_pending": bool(snapshot_pending or prev_gs.get("snapshot_pending") is True),
                            "last_error": str(last_error or "pending_retry")[:180],
                            "must_exclude_tools": sorted(merged_exclude),
                        }
                return {PROFILE_STATE_KEY: st}

            try:
                ok, _ = self.personas.try_metadata_cas(
                    persona_id, guard=lambda _c: True, metadata_updates=_upd, actor_id=actor_id
                )
                if ok:
                    return True
            except PersonaConcurrentUpdate:
                continue
        return False

    def _clear_snapshot_pending_cas(
        self,
        *,
        persona_id: str,
        revision_id: str,
        actor_id: str,
    ) -> bool:
        from services.persona.write_owner import PersonaConcurrentUpdate

        for _ in range(5):
            def _guard(cur: Any) -> bool:
                st = self._ensure_state_dict(cur)
                return str(st.get("active_revision") or "") == revision_id

            def _upd(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                for row in st.get("revisions") or []:
                    if isinstance(row, dict) and str(row.get("revision_id") or "") == revision_id:
                        gs = row.get("gateway_sync")
                        if isinstance(gs, Mapping):
                            updated_gs = dict(gs)
                            updated_gs["snapshot_pending"] = False
                            row["gateway_sync"] = updated_gs
                return {PROFILE_STATE_KEY: st}

            try:
                ok, _ = self.personas.try_metadata_cas(
                    persona_id, guard=_guard, metadata_updates=_upd, actor_id=actor_id
                )
                if ok:
                    return True
                cur = self.personas.get(persona_id)
                if str(self._ensure_state_dict(cur).get("active_revision") or "") != revision_id:
                    return False
            except PersonaConcurrentUpdate:
                continue
        return False

    def _reconcile_capability_snapshot_to_owner_active(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        extra_exclude_tools: Sequence[str] | None = None,
    ) -> tuple[bool, str | None, str]:
        """Ensure the latest daily_cycle capability snapshot matches the Persona owner's active revision."""
        for _ in range(4):
            cur_persona = self.personas.get(persona_id)
            cur_st = self._ensure_state_dict(cur_persona)
            cur_active = _find_revision(cur_st, cur_st.get("active_revision"))
            if cur_active is None:
                return True, None, ""
            cur_rev_id = str(cur_active["revision_id"])
            cur_gs = cur_active.get("gateway_sync") if isinstance(cur_active.get("gateway_sync"), Mapping) else {}
            if self._capability_snapshot_matches_revision(persona_id=persona_id, revision=cur_active):
                if cur_gs.get("snapshot_pending") is True:
                    cleared = self._clear_snapshot_pending_cas(
                        persona_id=persona_id,
                        revision_id=cur_rev_id,
                        actor_id=actor_id,
                    )
                    if not cleared:
                        continue
                return True, cur_active.get("snapshot_id"), ""

            snap_override = self._allocate_reconcile_snapshot_id(
                persona_id=persona_id,
                revision_id=cur_rev_id,
                existing_snapshot_id=cur_active.get("snapshot_id"),
            )
            try:
                snapshot = self._issue_capability_snapshot_impl(
                    persona=cur_persona,
                    tenant_id=tenant_id,
                    revision=cur_active,
                    revoked_decisions=set((cur_st.get("revoked_decisions") or {}).keys()),
                    actor_id=actor_id,
                    snapshot_id_override=snap_override,
                )
            except _StaleActiveRevisionSnapshotError:
                continue
            except Exception as exc:
                err_msg = f"{type(exc).__name__}:{exc}"
                self._mark_current_active_pending_retry_cas(
                    persona_id=persona_id,
                    actor_id=actor_id,
                    last_error=f"snapshot_reconcile_failed:{err_msg}",
                    snapshot_pending=True,
                    extra_exclude_tools=extra_exclude_tools,
                )
                return False, None, err_msg

            repaired_snap_id = str(snapshot["snapshot_id"])
            attached = self._attach_revision_sync_cas(
                persona_id,
                cur_rev_id,
                snapshot_id=repaired_snap_id,
                actor_id=actor_id,
                require_active=True,
            )
            if not attached:
                continue
            recheck_persona = self.personas.get(persona_id)
            recheck_st = self._ensure_state_dict(recheck_persona)
            recheck_active = _find_revision(recheck_st, recheck_st.get("active_revision"))
            if (
                recheck_active is not None
                and str(recheck_active.get("revision_id") or "") == cur_rev_id
                and self._capability_snapshot_matches_revision(persona_id=persona_id, revision=recheck_active)
            ):
                return True, repaired_snap_id, ""

        self._mark_current_active_pending_retry_cas(
            persona_id=persona_id,
            actor_id=actor_id,
            last_error="snapshot_reconcile_exhausted",
            snapshot_pending=True,
            extra_exclude_tools=extra_exclude_tools,
        )
        return False, None, "snapshot_reconcile_exhausted"

    def _sync_quarantined_verified_subset_to_gateway(
        self,
        *,
        persona: Any,
        tenant_id: str,
        active_revision: Mapping[str, Any],
        verified_grants: Mapping[str, Any],
        unverifiable_decisions: Sequence[str],
        rev_removed: Sequence[str],
        extra_exclude_tools: Sequence[str] | None = None,
    ) -> tuple[bool, str | None, list[str], str]:
        """Push strictly live-verified grants to Gateway while quarantining unverifiable/removed tools."""
        if self._gateway_syncer is None:
            return False, None, [], "gateway_syncer_unconfigured"
        persona_id = str(getattr(persona, "persona_id", "") or "").strip()
        cur_rev_id = str(active_revision.get("revision_id") or "").strip()
        unv_set = {str(d).strip() for d in (unverifiable_decisions or ()) if str(d).strip()}
        safe_grants: dict[str, dict[str, Any]] = {}
        for tool_name, pin in (verified_grants or {}).items():
            clean_tool = str(tool_name).strip()
            if not clean_tool or not isinstance(pin, Mapping):
                continue
            pin_dec = str(pin.get("governance_decision_id") or "").strip()
            if not pin_dec or pin_dec in unv_set:
                continue
            safe_grants[clean_tool] = copy.deepcopy(dict(pin))
        fallback_profile = build_governed_persona_tool_profile(
            extra_granted_tools=sorted(safe_grants.keys()),
            enable_native_search_and_subagent=_native_v3_enabled_for_revision(
                active_revision, persona_id, persona.model_dump(mode="json"),
            ),
        )
        fallback_digest = persona_tool_profile_config_digest(fallback_profile)
        fallback_rev_id = f"{cur_rev_id}:quarantine:{fallback_digest[:12]}"
        fallback_allowed_set = {
            str(t).strip() for t in (fallback_profile.get("allow") or []) if str(t).strip()
        }
        active_grant_tools = (
            active_revision.get("active_grants")
            if isinstance(active_revision.get("active_grants"), Mapping)
            else {}
        )
        raw_quarantine_excl: set[str] = set()
        for src in (
            rev_removed or (),
            extra_exclude_tools or (),
            active_grant_tools.keys(),
        ):
            for item in src:
                clean_t = str(item).strip()
                if clean_t and clean_t not in fallback_allowed_set:
                    raw_quarantine_excl.add(clean_t)
        quarantine_excluded = sorted(raw_quarantine_excl)
        err_msg = ""
        sync_receipt: Any = None
        try:
            sync_receipt = self._invoke_gateway_syncer(
                persona.model_dump(mode="json"),
                tool_profile=fallback_profile,
                expected_revision=fallback_rev_id,
                tenant_id=tenant_id,
                tool_grants=dict(safe_grants),
                must_exclude_tools=quarantine_excluded or None,
            )
        except Exception as exc:
            err_msg = f"{type(exc).__name__}:{exc}"
        readback_ok = False
        if not err_msg:
            if (
                isinstance(sync_receipt, Mapping)
                and sync_receipt.get("verified") is True
                and str(sync_receipt.get("profile_revision") or "") == fallback_rev_id
                and str(sync_receipt.get("config_digest") or "") == fallback_digest
            ):
                readback_ok = True
                receipt_tools = sync_receipt.get("allowed_tools")
                if isinstance(receipt_tools, list):
                    readback_ok = readback_ok and (
                        set(receipt_tools) == fallback_allowed_set
                        and not any(t in receipt_tools for t in quarantine_excluded)
                    )
                receipt_grants = sync_receipt.get("pantheon_tool_grants")
                if isinstance(receipt_grants, Mapping):
                    readback_ok = readback_ok and (
                        set(receipt_grants.keys()) == set(safe_grants.keys())
                        and not any(t in receipt_grants for t in quarantine_excluded)
                    )
            if not readback_ok:
                err_msg = "gateway_quarantine_readback_mismatch"
        return readback_ok, (fallback_rev_id if readback_ok else None), quarantine_excluded, err_msg

    def _reconcile_gateway_to_owner_active(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        fallback_persona: Any | None = None,
        fallback_state: Mapping[str, Any] | None = None,
        actor_id: str = "system:gateway-reconcile",
        extra_exclude_tools: Sequence[str] | None = None,
        _allow_converge: bool = True,
    ) -> str:
        """Reconcile Gateway agent config back to the Persona owner's current active_revision."""
        if self._gateway_syncer is None:
            return "unconfigured_owner_already_revoked"
        accum_exclude: set[str] = {
            str(t).strip() for t in (extra_exclude_tools or ()) if str(t).strip()
        }
        last_err = ""
        for _ in range(4):
            target_persona = None
            try:
                target_persona = self.personas.get(persona_id)
            except Exception:
                target_persona = fallback_persona
            if target_persona is None:
                target_persona = fallback_persona
            if target_persona is None:
                return "not_needed"
            cur_state = self._ensure_state_dict(target_persona) if fallback_state is None else dict(fallback_state)
            try:
                fresh_state = self._ensure_state_dict(target_persona)
                if fresh_state.get("active_revision"):
                    cur_state = fresh_state
            except Exception:
                pass
            fallback_persona = None
            fallback_state = None
            cur_active = _find_revision(cur_state, cur_state.get("active_revision"))
            if cur_active is None:
                return "not_needed"
            cur_rev_id = str(cur_active["revision_id"])
            target_grants = (
                cur_active.get("active_grants")
                if isinstance(cur_active.get("active_grants"), Mapping)
                else {}
            )
            cur_gs = cur_active.get("gateway_sync") if isinstance(cur_active.get("gateway_sync"), Mapping) else {}
            allowed_set = {str(t).strip() for t in (cur_active.get("allowed_tools") or []) if str(t).strip()}
            raw_removed: set[str] = set()
            for src in (
                (cur_active.get("approved_delta") or {}).get("removed_tools") or (),
                cur_gs.get("must_exclude_tools") or (),
                accum_exclude,
            ):
                for item in src:
                    clean_t = str(item).strip()
                    if clean_t and clean_t not in allowed_set:
                        raw_removed.add(clean_t)
            rev_removed = sorted(raw_removed)
            cur_active_stale_local = self._active_revision_has_invalid_grants_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=cur_state,
                revision=cur_active,
                now_dt=self.now(),
                check_governance=False,
            )
            if target_grants:
                verified_live_grants, live_nrev, live_excl, live_unv = self._verify_surviving_grants_live(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    grants=target_grants,
                    revoked_decisions=set((cur_state.get("revoked_decisions") or {}).keys()),
                    now_dt=self.now(),
                    now_iso=_utc_now(self.now),
                    actor_id=actor_id,
                    state=cur_state,
                )
            else:
                verified_live_grants, live_nrev, live_excl, live_unv = {}, {}, set(), []
            if cur_active_stale_local or live_nrev or live_excl:
                if _allow_converge:
                    res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=None,
                        request_id=None,
                        actor_id=actor_id,
                        reason="reconcile_safe_active_revision",
                        governance_state="reconciled",
                        force_gateway_reconcile=True,
                        extra_exclude_tools=sorted(accum_exclude) or None,
                    )
                    return str(res.get("gateway_sync_status") or "deferred_owner_already_revoked")
                q_ok, q_rev, q_excluded, q_err = self._sync_quarantined_verified_subset_to_gateway(
                    persona=target_persona,
                    tenant_id=tenant_id,
                    active_revision=cur_active,
                    verified_grants=verified_live_grants,
                    unverifiable_decisions=live_unv,
                    rev_removed=rev_removed,
                    extra_exclude_tools=sorted(accum_exclude),
                )
                attached_stale = self._attach_revision_sync_cas(
                    persona_id,
                    cur_rev_id,
                    gateway_sync={
                        "attempted_at": _utc_now(self.now),
                        "verified": False,
                        "pending_retry": True,
                        "quarantine_synced": q_ok,
                        "quarantine_revision": q_rev,
                        "quarantine_excluded_tools": q_excluded,
                        "unverifiable_decisions": sorted(live_unv),
                        "last_error": (
                            "active_revision_has_invalid_grants"
                            if q_ok
                            else f"active_revision_has_invalid_grants;quarantine:{q_err}"
                        )[:180],
                        "must_exclude_tools": rev_removed,
                    },
                    actor_id=actor_id,
                    require_active=True,
                    allow_downgrade_verified=True,
                )
                if attached_stale:
                    return "deferred_owner_already_revoked"
                accum_exclude.update(
                    str(t).strip()
                    for t in target_grants.keys()
                    if str(t).strip()
                )
                last_err = "active_revision_has_invalid_grants"
                continue
            if live_unv:
                q_ok, q_rev, q_excluded, q_err = self._sync_quarantined_verified_subset_to_gateway(
                    persona=target_persona,
                    tenant_id=tenant_id,
                    active_revision=cur_active,
                    verified_grants=verified_live_grants,
                    unverifiable_decisions=live_unv,
                    rev_removed=rev_removed,
                    extra_exclude_tools=sorted(accum_exclude),
                )
                snap_pending_flag = bool(
                    cur_gs.get("snapshot_pending") is True
                    or not self._capability_snapshot_matches_revision(persona_id=persona_id, revision=cur_active)
                )
                attached_unv = self._attach_revision_sync_cas(
                    persona_id,
                    cur_rev_id,
                    gateway_sync={
                        "attempted_at": _utc_now(self.now),
                        "verified": False,
                        "pending_retry": True,
                        "snapshot_pending": snap_pending_flag,
                        "quarantine_synced": q_ok,
                        "quarantine_revision": q_rev,
                        "quarantine_excluded_tools": q_excluded,
                        "unverifiable_decisions": sorted(live_unv),
                        "last_error": (
                            "surviving_grant_governance_verification_unavailable"
                            if q_ok
                            else f"surviving_grant_governance_verification_unavailable;quarantine:{q_err}"
                        )[:180],
                        "must_exclude_tools": rev_removed,
                    },
                    actor_id=actor_id,
                    require_active=True,
                    allow_downgrade_verified=True,
                )
                if attached_unv:
                    return "deferred_owner_already_revoked"
                accum_exclude.update(
                    str(t).strip()
                    for t in target_grants.keys()
                    if str(t).strip()
                )
                last_err = "surviving_grant_governance_verification_unavailable"
                continue
            cur_profile = {
                "allow": list(cur_active["allowed_tools"]),
                "deny": list(cur_active["denied_tools"]),
                "exec": dict(cur_active["exec_policy"]),
                **(
                    {"toolSearch": dict(cur_active["tool_search"])}
                    if isinstance(cur_active.get("tool_search"), Mapping)
                    else {}
                ),
            }
            err_msg = ""
            sync_receipt: Any = None
            try:
                sync_receipt = self._invoke_gateway_syncer(
                    target_persona.model_dump(mode="json"),
                    tool_profile=cur_profile,
                    expected_revision=cur_rev_id,
                    tenant_id=tenant_id,
                    tool_grants=dict(target_grants),
                    must_exclude_tools=rev_removed or None,
                )
            except Exception as exc:
                err_msg = f"{type(exc).__name__}:{exc}"

            readback_ok = False
            if not err_msg:
                if (
                    isinstance(sync_receipt, Mapping)
                    and sync_receipt.get("verified") is True
                    and str(sync_receipt.get("profile_revision") or "") == cur_rev_id
                    and str(sync_receipt.get("config_digest") or "") == str(cur_active.get("config_digest") or "")
                ):
                    readback_ok = True
                    receipt_tools = sync_receipt.get("allowed_tools")
                    if isinstance(receipt_tools, list):
                        readback_ok = readback_ok and (
                            set(receipt_tools) == set(cur_active["allowed_tools"])
                            and not any(t in receipt_tools for t in rev_removed)
                        )
                    receipt_grants = sync_receipt.get("pantheon_tool_grants")
                    if isinstance(receipt_grants, Mapping):
                        readback_ok = readback_ok and (
                            set(receipt_grants.keys()) == set(target_grants.keys())
                            and not any(t in receipt_grants for t in rev_removed)
                        )
                if not readback_ok:
                    err_msg = "gateway_readback_mismatch"

            if readback_ok:
                if target_grants:
                    post_p = self.personas.get(persona_id)
                    post_st = self._ensure_state_dict(post_p)
                    post_verified, post_nrev, post_excl, post_unv = self._verify_surviving_grants_live(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        grants=target_grants,
                        revoked_decisions=set((post_st.get("revoked_decisions") or {}).keys()),
                        now_dt=self.now(),
                        now_iso=_utc_now(self.now),
                        actor_id=actor_id,
                        state=post_st,
                    )
                    if post_nrev or post_excl:
                        if _allow_converge:
                            res = self._mark_decision_revoked_local(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                decision_id=None,
                                request_id=None,
                                actor_id=actor_id,
                                reason="reconcile_post_sync_invalid_grants",
                                governance_state="reconciled",
                                force_gateway_reconcile=True,
                                extra_exclude_tools=sorted(accum_exclude | set(target_grants.keys())),
                            )
                            return str(res.get("gateway_sync_status") or "deferred_owner_already_revoked")
                        q_ok, q_rev, q_excluded, q_err = self._sync_quarantined_verified_subset_to_gateway(
                            persona=post_p,
                            tenant_id=tenant_id,
                            active_revision=cur_active,
                            verified_grants=post_verified,
                            unverifiable_decisions=post_unv,
                            rev_removed=rev_removed,
                            extra_exclude_tools=sorted(accum_exclude),
                        )
                        attached_post_inv = self._attach_revision_sync_cas(
                            persona_id,
                            cur_rev_id,
                            gateway_sync={
                                "attempted_at": _utc_now(self.now),
                                "verified": False,
                                "pending_retry": True,
                                "quarantine_synced": q_ok,
                                "quarantine_revision": q_rev,
                                "quarantine_excluded_tools": q_excluded,
                                "unverifiable_decisions": sorted(post_unv),
                                "last_error": (
                                    "post_sync_invalid_grants"
                                    if q_ok
                                    else f"post_sync_invalid_grants;quarantine:{q_err}"
                                )[:180],
                                "must_exclude_tools": rev_removed,
                            },
                            actor_id=actor_id,
                            require_active=True,
                            allow_downgrade_verified=True,
                        )
                        if attached_post_inv:
                            return "deferred_owner_already_revoked"
                        accum_exclude.update(str(t).strip() for t in target_grants.keys() if str(t).strip())
                        last_err = "post_sync_invalid_grants"
                        continue
                    if post_unv:
                        q_ok, q_rev, q_excluded, q_err = self._sync_quarantined_verified_subset_to_gateway(
                            persona=post_p,
                            tenant_id=tenant_id,
                            active_revision=cur_active,
                            verified_grants=post_verified,
                            unverifiable_decisions=post_unv,
                            rev_removed=rev_removed,
                            extra_exclude_tools=sorted(accum_exclude),
                        )
                        snap_pending_flag = bool(
                            cur_gs.get("snapshot_pending") is True
                            or not self._capability_snapshot_matches_revision(
                                persona_id=persona_id, revision=cur_active
                            )
                        )
                        attached_post_unv = self._attach_revision_sync_cas(
                            persona_id,
                            cur_rev_id,
                            gateway_sync={
                                "attempted_at": _utc_now(self.now),
                                "verified": False,
                                "pending_retry": True,
                                "snapshot_pending": snap_pending_flag,
                                "quarantine_synced": q_ok,
                                "quarantine_revision": q_rev,
                                "quarantine_excluded_tools": q_excluded,
                                "unverifiable_decisions": sorted(post_unv),
                                "last_error": (
                                    "post_sync_governance_verification_unavailable"
                                    if q_ok
                                    else f"post_sync_governance_verification_unavailable;quarantine:{q_err}"
                                )[:180],
                                "must_exclude_tools": rev_removed,
                            },
                            actor_id=actor_id,
                            require_active=True,
                            allow_downgrade_verified=True,
                        )
                        if attached_post_unv:
                            return "deferred_owner_already_revoked"
                        accum_exclude.update(str(t).strip() for t in target_grants.keys() if str(t).strip())
                        last_err = "post_sync_governance_verification_unavailable"
                        continue
                snap_ok = self._capability_snapshot_matches_revision(
                    persona_id=persona_id,
                    revision=cur_active,
                )
                snap_err_msg = ""
                if not snap_ok:
                    snap_ok, _, snap_err_msg = self._reconcile_capability_snapshot_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                        extra_exclude_tools=rev_removed,
                    )
                    recheck_p = self.personas.get(persona_id)
                    recheck_st = self._ensure_state_dict(recheck_p)
                    if str(recheck_st.get("active_revision") or "") != cur_rev_id:
                        accum_exclude.update(
                            str(t).strip() for t in target_grants.keys() if str(t).strip()
                        )
                        continue
                if not snap_ok:
                    attached_snap_err = self._attach_revision_sync_cas(
                        persona_id,
                        cur_rev_id,
                        gateway_sync={
                            "attempted_at": _utc_now(self.now),
                            "verified": False,
                            "pending_retry": True,
                            "snapshot_pending": True,
                            "gateway_applied": True,
                            "last_error": f"snapshot_upsert_failed:{snap_err_msg}"[:180],
                            "must_exclude_tools": rev_removed,
                        },
                        actor_id=actor_id,
                        require_active=True,
                        allow_downgrade_verified=True,
                    )
                    if attached_snap_err:
                        return "deferred_owner_already_revoked"
                    accum_exclude.update(
                        str(t).strip() for t in target_grants.keys() if str(t).strip()
                    )
                    last_err = f"snapshot_upsert_failed:{snap_err_msg}"
                    continue
                attached = self._attach_revision_sync_cas(
                    persona_id,
                    cur_rev_id,
                    gateway_sync={
                        "synced_at": _utc_now(self.now),
                        "verified": True,
                        "pending_retry": False,
                        "snapshot_pending": False,
                        "config_digest": str(sync_receipt["config_digest"]),
                        "verified_revision": str(sync_receipt["profile_revision"]),
                        "verified_tools": list(sync_receipt.get("allowed_tools") or cur_active["allowed_tools"]),
                        "excluded_tools_verified": list(sync_receipt.get("excluded_tools_verified") or rev_removed),
                    },
                    actor_id=actor_id,
                    require_active=True,
                    allow_downgrade_verified=True,
                )
                if attached:
                    return "synced"
                accum_exclude.update(
                    str(t).strip() for t in target_grants.keys() if str(t).strip()
                )
                last_err = "gateway_reconcile_active_revision_changed"
                continue

            snap_pending_flag = bool(
                cur_gs.get("snapshot_pending") is True
                or not self._capability_snapshot_matches_revision(persona_id=persona_id, revision=cur_active)
            )
            attached_err = self._attach_revision_sync_cas(
                persona_id,
                cur_rev_id,
                gateway_sync={
                    "attempted_at": _utc_now(self.now),
                    "verified": False,
                    "pending_retry": True,
                    "snapshot_pending": snap_pending_flag,
                    "last_error": err_msg[:180],
                    "must_exclude_tools": rev_removed,
                },
                actor_id=actor_id,
                require_active=True,
                allow_downgrade_verified=True,
            )
            if attached_err:
                return "deferred_owner_already_revoked"
            accum_exclude.update(
                str(t).strip() for t in target_grants.keys() if str(t).strip()
            )
            last_err = err_msg

        self._mark_current_active_pending_retry_cas(
            persona_id=persona_id,
            actor_id=actor_id,
            last_error=last_err or "gateway_reconcile_concurrent_active_revision",
            extra_exclude_tools=sorted(accum_exclude),
        )
        return "deferred_owner_already_revoked"

    def _reconcile_revoked_p1_requests(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        state: Mapping[str, Any],
        actor_id: str,
        newly_revoked_map: Mapping[str, Mapping[str, Any]] | None = None,
        skip_request_id: str | None = None,
    ) -> list[str]:
        """Ensure every revoked/expired decision in local state is converged to terminal status in P1."""
        combined: dict[str, Mapping[str, Any]] = {}
        revoked_map = state.get("revoked_decisions") if isinstance(state.get("revoked_decisions"), Mapping) else {}
        for dec_id, entry in revoked_map.items():
            clean_dec = str(dec_id or "").strip()
            if clean_dec and isinstance(entry, Mapping):
                combined[clean_dec] = entry
        for dec_id, entry in (newly_revoked_map or {}).items():
            clean_dec = str(dec_id or "").strip()
            if clean_dec and isinstance(entry, Mapping):
                combined[clean_dec] = entry

        failed_request_ids: list[str] = []
        for dec_id, entry in combined.items():
            gov_st = str(entry.get("governance_state") or "revoked").strip().lower()
            if gov_st == "rolled_back":
                continue
            req_id = self._resolve_request_id_for_decision(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=state,
                decision_id=dec_id,
            )
            if not req_id or req_id == skip_request_id:
                continue
            try:
                if (
                    self._read_request_terminal_status(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=req_id,
                    )
                    is not None
                ):
                    continue
                target_status = "expired" if gov_st in {"expired", "approval_expired"} else "revoked"
                summary = (
                    "Capability grant approval expired before activation; removed from active Persona profile."
                    if target_status == "expired"
                    else "Capability grant revoked in Governance; removed from active Persona profile."
                )
                self._record_request_apply_transition_if_non_terminal(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=req_id,
                    status=target_status,
                    actor_id=actor_id,
                    profile_changed=False,
                    governance_decision_state=gov_st or target_status,
                    persona_summary=summary,
                )
            except Exception:
                failed_request_ids.append(req_id)
        return failed_request_ids

    def _active_revision_needs_sync_repair(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        state: Mapping[str, Any],
        revision: Mapping[str, Any] | None,
    ) -> bool:
        """Return True when active revision has pending snapshot/Gateway sync or non-terminal revoked P1 requests."""
        if not isinstance(revision, Mapping):
            return False
        gs = revision.get("gateway_sync") if isinstance(revision.get("gateway_sync"), Mapping) else None
        if gs is not None and (gs.get("pending_retry") is True or gs.get("snapshot_pending") is True):
            return True
        if not str(revision.get("snapshot_id") or "").strip():
            rev_num = int(revision.get("revision_number") or 0)
            rev_reason = str(revision.get("revocation_reason") or "")
            if rev_num > 1 or rev_reason.startswith(("revoked_decision:", "rollback:")):
                return True
        if not self._capability_snapshot_matches_revision(persona_id=persona_id, revision=revision):
            return True
        revoked_map = state.get("revoked_decisions") if isinstance(state.get("revoked_decisions"), Mapping) else {}
        for dec_id, entry in revoked_map.items():
            clean_dec = str(dec_id or "").strip()
            if not clean_dec:
                continue
            gov_st = str((entry or {}).get("governance_state") or "").strip().lower() if isinstance(entry, Mapping) else ""
            if gov_st == "rolled_back":
                continue
            req_id = self._resolve_request_id_for_decision(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=state,
                decision_id=clean_dec,
            )
            if not req_id:
                continue
            try:
                if (
                    self._read_request_terminal_status(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=req_id,
                    )
                    is None
                ):
                    return True
            except Exception:
                return True
        return False

    def reconcile_pending_active_gateway_sync(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        force: bool = False,
        extra_exclude_tools: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Retry and verify snapshot, Gateway rollback/sync, and revoked P1 requests for an active revision."""
        persona = self._require_ordinary_active_persona(persona_id, tenant_id)
        state = self._ensure_state_dict(persona)
        cur_active = _find_revision(state, state.get("active_revision"))
        if cur_active is None:
            return {"gateway_sync_status": "not_needed", "active_revision": state.get("active_revision")}
        needs_repair = self._active_revision_needs_sync_repair(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=state,
            revision=cur_active,
        )
        # A verified Gateway receipt and matching snapshot can both describe
        # the old v2 profile. Rebuild through the same live grant checks and CAS.
        if not force and not needs_repair and not self._active_revision_has_invalid_grants_local(
            persona_id=persona_id, tenant_id=tenant_id, state=state, revision=cur_active, now_dt=self.now(),
        ):
            return {
                "gateway_sync_status": "synced" if _is_revision_gateway_verified(cur_active) else "not_needed",
                "active_revision": cur_active["revision_id"],
            }
        return self._mark_decision_revoked_local(
            persona_id=persona_id,
            tenant_id=tenant_id,
            decision_id=None,
            request_id=None,
            actor_id=actor_id,
            reason="pending_gateway_reconcile",
            governance_state="reconciled",
            force_gateway_reconcile=True,
            extra_exclude_tools=extra_exclude_tools,
        )

    def _resolve_request_id_for_decision(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        state: Mapping[str, Any] | None,
        decision_id: str,
        evidence: ApprovalEvidence | None = None,
    ) -> str | None:
        clean_dec = str(decision_id or "").strip()
        if not clean_dec:
            return None
        if isinstance(state, Mapping):
            for row in reversed(list(state.get("revisions") or [])):
                if not isinstance(row, Mapping):
                    continue
                binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
                if str(binding.get("decision_id") or "").strip() == clean_dec:
                    req_id = str(binding.get("request_id") or "").strip()
                    if req_id:
                        return req_id
        if evidence is not None:
            target_id = str(getattr(evidence, "target_id", "") or "").strip()
            if target_id:
                return target_id
            ev_meta = getattr(evidence, "metadata", None)
            if isinstance(ev_meta, Mapping):
                subj = approval_targets.subject_of(ev_meta)
                subj_req = str(subj.get("request_id") or "").strip() if isinstance(subj, Mapping) else ""
                if subj_req:
                    return subj_req
                gs = approval_targets.grant_scope_of(ev_meta)
                gs_req = str(gs.get("request_id") or "").strip() if isinstance(gs, Mapping) else ""
                if gs_req:
                    return gs_req
        records = getattr(self.requests, "records", None)
        list_all = getattr(records, "list_all", None) if records is not None else None
        if callable(list_all):
            try:
                for rec in list_all():
                    if (
                        isinstance(rec, Mapping)
                        and rec.get("tenant_id") == tenant_id
                        and rec.get("persona_id") == persona_id
                        and str(rec.get("governance_decision_id") or "").strip() == clean_dec
                    ):
                        req_id = str(rec.get("request_id") or "").strip()
                        if req_id:
                            return req_id
            except Exception:
                pass
        return None

    def _is_own_revision_expired(
        self,
        revision: Mapping[str, Any],
        *,
        own_decision_id: str,
        now_dt: datetime,
    ) -> bool:
        binding = revision.get("grant_binding") if isinstance(revision.get("grant_binding"), Mapping) else {}
        if binding.get("expires_at") is not None:
            b_exp = _parse_iso_aware(binding.get("expires_at"))
            if b_exp is None or b_exp <= now_dt:
                return True
        rev_grants = revision.get("active_grants") if isinstance(revision.get("active_grants"), Mapping) else {}
        for pin in rev_grants.values():
            if not isinstance(pin, Mapping):
                continue
            pin_dec = str(pin.get("governance_decision_id") or "").strip()
            if pin_dec == own_decision_id:
                p_exp = _parse_iso_aware(pin.get("expires_at"))
                if p_exp is None or p_exp <= now_dt:
                    return True
        return False

    def _find_locally_expired_pending_revision(
        self,
        state: Mapping[str, Any],
        *,
        decision_id: str | None = None,
        request_id: str | None = None,
        submitted_rev_id: str | None = None,
        now_dt: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Return an applied (pending) revision whose own grant pin/binding is locally expired."""
        now_val = now_dt if now_dt is not None else self.now()
        clean_dec = str(decision_id or "").strip()
        clean_req = str(request_id or "").strip()
        clean_sub = str(submitted_rev_id or "").strip()
        for row in state.get("revisions") or []:
            if not isinstance(row, Mapping) or row.get("state") != "applied":
                continue
            binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
            row_dec = str(binding.get("decision_id") or "").strip()
            row_req = str(binding.get("request_id") or "").strip()
            row_rid = str(row.get("revision_id") or "").strip()
            if not row_dec:
                continue
            if clean_req and clean_dec:
                matches = (row_req == clean_req) and (row_dec == clean_dec)
            elif clean_dec:
                matches = row_dec == clean_dec
            elif clean_req:
                matches = bool(row_req) and (row_req == clean_req)
            elif clean_sub:
                matches = row_rid == clean_sub
            else:
                matches = True
            if matches and self._is_own_revision_expired(row, own_decision_id=row_dec, now_dt=now_val):
                return dict(row)
        return None

    def has_locally_expired_pending_revisions(
        self,
        *,
        state: Mapping[str, Any],
        now_dt: datetime | None = None,
    ) -> bool:
        """Return True when any pending revision is locally determinable as expired."""
        return self._find_locally_expired_pending_revision(state, now_dt=now_dt) is not None

    def reconcile_expired_pending_revisions_local(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        actor_id: str,
        now_dt: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Revoke locally expired pending revisions and clean Gateway without requiring live Governance."""
        now_val = now_dt if now_dt is not None else self.now()
        cleaned: list[dict[str, Any]] = []
        for _ in range(16):
            st = self.get_profile_state(persona_id=persona_id, tenant_id=tenant_id)
            exp_row = self._find_locally_expired_pending_revision(st, now_dt=now_val)
            if exp_row is None:
                break
            binding = exp_row.get("grant_binding") if isinstance(exp_row.get("grant_binding"), Mapping) else {}
            row_dec = str(binding.get("decision_id") or "").strip()
            row_req = str(binding.get("request_id") or "").strip()
            row_rid = str(exp_row.get("revision_id") or "").strip()
            added_tools = [
                str(t).strip()
                for t in ((exp_row.get("approved_delta") or {}).get("added_tools") or [])
                if str(t).strip()
            ]
            active_grants = exp_row.get("active_grants") if isinstance(exp_row.get("active_grants"), Mapping) else {}
            row_exclude = sorted(
                {
                    *added_tools,
                    *(str(t).strip() for t in active_grants.keys() if str(t).strip()),
                }
            )
            rev_res = self._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=row_dec,
                request_id=row_req or None,
                actor_id=actor_id,
                reason="approval_expired",
                governance_state="approval_expired",
                force_gateway_reconcile=bool(exp_row.get("gateway_sync") is not None),
                extra_exclude_tools=row_exclude or None,
            )
            cleaned.append(
                {
                    "revision_id": row_rid,
                    "decision_id": row_dec,
                    "request_id": row_req or None,
                    "gateway_sync_status": rev_res.get("gateway_sync_status"),
                    "active_revision": rev_res.get("active_revision"),
                }
            )
        return cleaned

    def _active_revision_has_invalid_grants_local(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        state: Mapping[str, Any],
        revision: Mapping[str, Any],
        now_dt: datetime,
        check_governance: bool = False,
    ) -> bool:
        revoked_map = state.get("revoked_decisions") if isinstance(state.get("revoked_decisions"), Mapping) else {}
        grants = revision.get("active_grants") if isinstance(revision.get("active_grants"), Mapping) else {}
        for tool_name, pin in grants.items():
            clean_tool = str(tool_name).strip()
            if (
                not clean_tool
                or not approval_targets.is_allowed_grant_tool(clean_tool)
                or is_forbidden_persona_tool(clean_tool)
                or not isinstance(pin, Mapping)
            ):
                return True
            pin_dec = str(pin.get("governance_decision_id") or "").strip()
            pin_exp = _parse_iso_aware(pin.get("expires_at"))
            if not pin_dec or pin_dec in revoked_map or pin_exp is None or pin_exp <= now_dt:
                return True
            pin_req = self._resolve_request_id_for_decision(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=state,
                decision_id=pin_dec,
            )
            if (
                self._read_request_terminal_status(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=pin_req,
                )
                is not None
            ):
                return True
        expected_profile = build_governed_persona_tool_profile(
            extra_granted_tools=sorted(grants.keys()),
            enable_native_search_and_subagent=_native_v3_enabled_for_revision(
                revision, persona_id, self.personas.get(persona_id).model_dump(mode="json"),
            ),
        )
        if (set(revision.get("allowed_tools") or []) != set(expected_profile["allow"])
                or revision.get("tool_search") != expected_profile.get("toolSearch")):
            return True
        if check_governance and grants:
            _, newly_revoked_map, extra_excluded_decisions, _ = self._verify_surviving_grants_live(
                persona_id=persona_id,
                tenant_id=tenant_id,
                grants=grants,
                revoked_decisions=set(revoked_map.keys()),
                now_dt=now_dt,
                now_iso=_utc_now(self.now),
                actor_id="system:active-grant-reconcile-check",
                state=state,
            )
            if newly_revoked_map or extra_excluded_decisions:
                return True
        return False

    def _find_invalid_inherited_grant(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        state: Mapping[str, Any],
        revision: Mapping[str, Any],
        own_decision_id: str,
        now_dt: datetime,
        check_governance: bool = True,
        include_own_local_check: bool = False,
        exclude_tools: set[str] | None = None,
        exclude_decisions: set[str] | None = None,
        ignore_expired_only: bool = False,
    ) -> dict[str, Any] | None:
        revoked_map = state.get("revoked_decisions") if isinstance(state.get("revoked_decisions"), Mapping) else {}
        rev_grants = revision.get("active_grants") if isinstance(revision.get("active_grants"), Mapping) else {}
        ex_tools = exclude_tools or set()
        ex_decs = exclude_decisions or set()

        for tool_name, pin in rev_grants.items():
            clean_tool = str(tool_name).strip()
            if not approval_targets.is_allowed_grant_tool(clean_tool) or is_forbidden_persona_tool(clean_tool):
                raise ToolProfileRevisionError(
                    "grant_scope_invalid",
                    422,
                    f"Revision carries disallowed tool outside strict brokered allowlist: {clean_tool}",
                )
            if not isinstance(pin, Mapping):
                raise ToolProfileRevisionError("grant_scope_invalid", 422, f"Malformed grant pin for {clean_tool}")
            pin_dec = str(pin.get("governance_decision_id") or "").strip()
            if clean_tool in ex_tools or (pin_dec and pin_dec in ex_decs):
                continue
            pin_exp = _parse_iso_aware(pin.get("expires_at"))
            if not pin_dec or pin_dec in revoked_map:
                if pin_dec != own_decision_id or include_own_local_check:
                    resolved_req = (
                        self._resolve_request_id_for_decision(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            state=state,
                            decision_id=pin_dec,
                        )
                        if pin_dec
                        else None
                    )
                    return {
                        "tool": clean_tool,
                        "decision_id": pin_dec,
                        "request_id": resolved_req,
                        "request_status": None,
                        "reason": f"inherited_grant_invalid:{pin_dec or clean_tool}",
                        "governance_state": "revoked" if (pin_dec and pin_dec in revoked_map) else "expired",
                        "needs_local_revoke": False,
                        "detail": (
                            f"Revision inherits revoked or expired grant for tool {clean_tool!r} "
                            f"(decision={pin_dec!r}); reapply onto current active revision"
                        ),
                    }
                continue
            if (pin_exp is None or pin_exp <= now_dt) and not ignore_expired_only:
                if pin_dec != own_decision_id or include_own_local_check:
                    resolved_req = self._resolve_request_id_for_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=state,
                        decision_id=pin_dec,
                    )
                    return {
                        "tool": clean_tool,
                        "decision_id": pin_dec,
                        "request_id": resolved_req,
                        "request_status": None,
                        "reason": f"inherited_grant_invalid:{pin_dec or clean_tool}",
                        "governance_state": "expired",
                        "needs_local_revoke": False,
                        "detail": (
                            f"Revision inherits revoked or expired grant for tool {clean_tool!r} "
                            f"(decision={pin_dec!r}); reapply onto current active revision"
                        ),
                    }
                continue
            if pin_dec == own_decision_id:
                continue

            pin_req_id = self._resolve_request_id_for_decision(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=state,
                decision_id=pin_dec,
            )
            term_st = self._read_request_terminal_status(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=pin_req_id,
            )
            if term_st is not None:
                return {
                    "tool": clean_tool,
                    "decision_id": pin_dec,
                    "request_id": pin_req_id,
                    "request_status": term_st,
                    "reason": f"inherited_request_{term_st}",
                    "governance_state": term_st,
                    "needs_local_revoke": True,
                    "detail": (
                        f"Inherited grant for tool {clean_tool!r} (decision={pin_dec!r}, "
                        f"request={pin_req_id!r}) is in terminal request status {term_st!r}; "
                        "reapply onto current active revision"
                    ),
                }

            if check_governance:
                inherited_ev = self._read_governance_decision(pin_dec)
                if pin_req_id is None:
                    pin_req_id = self._resolve_request_id_for_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=state,
                        decision_id=pin_dec,
                        evidence=inherited_ev,
                    )
                    term_st = self._read_request_terminal_status(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=pin_req_id,
                    )
                    if term_st is not None:
                        return {
                            "tool": clean_tool,
                            "decision_id": pin_dec,
                            "request_id": pin_req_id,
                            "request_status": term_st,
                            "reason": f"inherited_request_{term_st}",
                            "governance_state": term_st,
                            "needs_local_revoke": True,
                            "detail": (
                                f"Inherited grant for tool {clean_tool!r} (decision={pin_dec!r}, "
                                f"request={pin_req_id!r}) is in terminal request status {term_st!r}; "
                                "reapply onto current active revision"
                            ),
                        }
                try:
                    inherited_ev.require_valid(
                        expected={
                            "tenant_id": tenant_id,
                            "persona_id": persona_id,
                            "target_type": "tool_capability_request",
                        },
                        now=now_dt,
                    )
                except ApprovalInvalid as exc:
                    ev_exp_dt = _parse_iso_aware(inherited_ev.expires_at)
                    expired_only = bool(
                        inherited_ev.decision == "approved"
                        and inherited_ev.decision_state == "decided"
                        and not inherited_ev.revoked_at
                        and not inherited_ev.superseded_by
                        and ev_exp_dt is not None
                        and ev_exp_dt <= now_dt
                    )
                    if expired_only:
                        gov_st = "expired"
                    elif inherited_ev.decision == "rejected":
                        gov_st = "rejected"
                    elif inherited_ev.decision_state == "superseded" or inherited_ev.superseded_by:
                        gov_st = "superseded"
                    elif inherited_ev.decision_state == "revoked" or inherited_ev.revoked_at:
                        gov_st = "revoked"
                    else:
                        gov_st = "invalid"
                    return {
                        "tool": clean_tool,
                        "decision_id": pin_dec,
                        "request_id": pin_req_id,
                        "request_status": None,
                        "reason": f"inherited_grant_revoked:{pin_dec}",
                        "governance_state": gov_st,
                        "needs_local_revoke": not expired_only,
                        "detail": (
                            f"Inherited Governance decision {pin_dec!r} is no longer valid: {exc}"
                        ),
                    }

        # Check pending ancestor chain so non-tool-carrying or replacement ancestors cannot slip through.
        visited: set[str] = set()
        cur_anc_id = str(revision.get("base_revision_id") or "").strip()
        while cur_anc_id and cur_anc_id not in visited:
            visited.add(cur_anc_id)
            anc = _find_revision(state, cur_anc_id)
            if anc is None or anc.get("state") != "applied":
                break
            anc_binding = anc.get("grant_binding") if isinstance(anc.get("grant_binding"), Mapping) else {}
            anc_dec = str(anc_binding.get("decision_id") or "").strip()
            anc_req = str(anc_binding.get("request_id") or "").strip() or None
            if anc_dec and anc_dec != own_decision_id and anc_dec not in ex_decs:
                if anc_dec in revoked_map:
                    return {
                        "tool": "",
                        "decision_id": anc_dec,
                        "request_id": anc_req,
                        "request_status": None,
                        "reason": f"inherited_grant_revoked:{anc_dec}",
                        "governance_state": "revoked",
                        "needs_local_revoke": False,
                        "detail": (
                            f"Pending ancestor revision {cur_anc_id!r} (decision={anc_dec!r}) "
                            "is revoked; reapply onto current active revision"
                        ),
                    }
                if anc_req is None:
                    anc_req = self._resolve_request_id_for_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=state,
                        decision_id=anc_dec,
                    )
                term_st = self._read_request_terminal_status(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=anc_req,
                )
                if term_st is not None:
                    return {
                        "tool": "",
                        "decision_id": anc_dec,
                        "request_id": anc_req,
                        "request_status": term_st,
                        "reason": f"inherited_request_{term_st}",
                        "governance_state": term_st,
                        "needs_local_revoke": True,
                        "detail": (
                            f"Pending ancestor revision {cur_anc_id!r} (decision={anc_dec!r}, "
                            f"request={anc_req!r}) is in terminal request status {term_st!r}; "
                            "reapply onto current active revision"
                        ),
                    }
                if check_governance:
                    anc_ev = self._read_governance_decision(anc_dec)
                    try:
                        anc_ev.require_valid(
                            expected={
                                "tenant_id": tenant_id,
                                "persona_id": persona_id,
                                "target_type": "tool_capability_request",
                            },
                            now=now_dt,
                        )
                    except ApprovalInvalid as exc:
                        ev_exp_dt = _parse_iso_aware(anc_ev.expires_at)
                        expired_only = bool(
                            anc_ev.decision == "approved"
                            and anc_ev.decision_state == "decided"
                            and not anc_ev.revoked_at
                            and not anc_ev.superseded_by
                            and ev_exp_dt is not None
                            and ev_exp_dt <= now_dt
                        )
                        if expired_only:
                            gov_st = "expired"
                        elif anc_ev.decision == "rejected":
                            gov_st = "rejected"
                        elif anc_ev.decision_state == "superseded" or anc_ev.superseded_by:
                            gov_st = "superseded"
                        elif anc_ev.decision_state == "revoked" or anc_ev.revoked_at:
                            gov_st = "revoked"
                        else:
                            gov_st = "invalid"
                        return {
                            "tool": "",
                            "decision_id": anc_dec,
                            "request_id": anc_req,
                            "request_status": None,
                            "reason": f"inherited_grant_revoked:{anc_dec}",
                            "governance_state": gov_st,
                            "needs_local_revoke": not expired_only,
                            "detail": (
                                f"Pending ancestor Governance decision {anc_dec!r} is no longer valid: {exc}"
                            ),
                        }
            cur_anc_id = str(anc.get("base_revision_id") or "").strip()

        return None

    def _heal_pending_active_gateway_if_needed(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        state: Mapping[str, Any],
        actor_id: str,
    ) -> str | None:
        cur_active_rev = _find_revision(state, state.get("active_revision"))
        cur_active_gs = (
            cur_active_rev.get("gateway_sync")
            if isinstance(cur_active_rev, Mapping) and isinstance(cur_active_rev.get("gateway_sync"), Mapping)
            else None
        )
        needs_converge = cur_active_rev is not None and self._active_revision_has_invalid_grants_local(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=state,
            revision=cur_active_rev,
            now_dt=self.now(),
        )
        if (cur_active_gs is not None and cur_active_gs.get("pending_retry") is True) or needs_converge:
            res = self.reconcile_pending_active_gateway_sync(
                persona_id=persona_id,
                tenant_id=tenant_id,
                actor_id=actor_id,
                force=needs_converge,
            )
            return str(res.get("gateway_sync_status") or "")
        return None

    def _abort_for_invalid_inherited_grant(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        state: Mapping[str, Any],
        revision_id: str,
        decision_id: str,
        inv: Mapping[str, Any],
        actor_id: str,
        is_active_effective: bool,
        gateway_touched: bool,
        extra_exclude_tools: Sequence[str] | None = None,
    ) -> str:
        inv_dec = str(inv.get("decision_id") or "").strip()
        inv_reason = str(inv.get("reason") or "inherited_grant_revoked")
        inv_gov_state = str(inv.get("governance_state") or "revoked")
        inv_req = str(inv.get("request_id") or "").strip() or None
        if inv.get("needs_local_revoke") and inv_dec:
            rev_res = self._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=inv_dec,
                request_id=inv_req,
                actor_id=actor_id,
                reason=inv_reason,
                governance_state=inv_gov_state,
                force_gateway_reconcile=bool(gateway_touched or is_active_effective),
                extra_exclude_tools=extra_exclude_tools if gateway_touched else None,
            )
            if not is_active_effective:
                self._invalidate_tainted_pending_revision(
                    persona_id=persona_id,
                    revision_id=revision_id,
                    decision_id=decision_id,
                    reason=inv_reason,
                    actor_id=actor_id,
                )
            return str(rev_res.get("gateway_sync_status") or "not_needed")
        if is_active_effective:
            rev_res = self._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=None,
                request_id=None,
                actor_id=actor_id,
                reason=inv_reason,
                governance_state=inv_gov_state,
                force_gateway_reconcile=True,
                extra_exclude_tools=extra_exclude_tools,
            )
            return str(rev_res.get("gateway_sync_status") or "not_needed")
        self._invalidate_tainted_pending_revision(
            persona_id=persona_id,
            revision_id=revision_id,
            decision_id=decision_id,
            reason=inv_reason,
            actor_id=actor_id,
        )
        fresh_persona = self.personas.get(persona_id)
        fresh_state = self._ensure_state_dict(fresh_persona)
        fresh_active = _find_revision(fresh_state, fresh_state.get("active_revision"))
        active_stale = fresh_active is not None and self._active_revision_has_invalid_grants_local(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=fresh_state,
            revision=fresh_active,
            now_dt=self.now(),
        )
        if active_stale or (gateway_touched and fresh_active is not None):
            rev_res = self._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=None,
                request_id=None,
                actor_id=actor_id,
                reason=inv_reason,
                governance_state=inv_gov_state,
                force_gateway_reconcile=True,
                extra_exclude_tools=extra_exclude_tools if gateway_touched else None,
            )
            return str(rev_res.get("gateway_sync_status") or "not_needed")
        self._heal_pending_active_gateway_if_needed(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=fresh_state,
            actor_id=actor_id,
        )
        return "not_needed"

    def _restore_safe_capability_snapshot_if_tainted(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        aborted_snapshot_id: str,
        actor_id: str,
    ) -> None:
        from services.persona.write_owner import CapabilitySnapshotNotFound

        if not aborted_snapshot_id:
            return
        try:
            current_snap = self.capabilities.get_for_persona(persona_id, "daily_cycle")
        except CapabilitySnapshotNotFound:
            return
        except Exception:
            return
        if str(getattr(current_snap, "snapshot_id", "") or "") != aborted_snapshot_id:
            return
        try:
            fresh_persona = self.personas.get(persona_id)
            fresh_st = self._ensure_state_dict(fresh_persona)
            cur_active = _find_revision(fresh_st, fresh_st.get("active_revision"))
            if cur_active is None:
                return
            aborted_dt = _parse_iso_aware(getattr(current_snap, "generated_at", None))
            restore_dt = self.now().astimezone(timezone.utc)
            if aborted_dt is not None and restore_dt <= aborted_dt:
                restore_dt = aborted_dt + timedelta(microseconds=1)
            restore_iso = restore_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            restore_snapshot_id = f"snap-{persona_id}-{cur_active['revision_id']}-restore-{uuid.uuid4().hex[:8]}"
            self._issue_capability_snapshot_impl(
                persona=fresh_persona,
                tenant_id=tenant_id,
                revision=cur_active,
                revoked_decisions=set((fresh_st.get("revoked_decisions") or {}).keys()),
                actor_id=actor_id,
                snapshot_id_override=restore_snapshot_id,
                generated_at_override=restore_iso,
            )
        except _StaleActiveRevisionSnapshotError:
            self._reconcile_capability_snapshot_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                actor_id=actor_id,
            )
        except Exception as exc:
            self._mark_current_active_pending_retry_cas(
                persona_id=persona_id,
                actor_id=actor_id,
                last_error=f"snapshot_restore_failed:{type(exc).__name__}:{exc}",
                snapshot_pending=True,
            )

    def _invalidate_tainted_pending_revision(
        self,
        *,
        persona_id: str,
        revision_id: str,
        decision_id: str,
        reason: str,
        actor_id: str,
    ) -> None:
        """Supersede a pending revision (and any pending descendants) tainted by an inherited revocation and free decisions for clean re-apply."""
        from services.persona.write_owner import PersonaConcurrentUpdate

        now_iso = _utc_now(self.now)
        for _ in range(5):
            def _upd(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                applied_map = dict(st.get("applied_decisions") or {})
                updated_revs = [copy.deepcopy(dict(item)) for item in (st.get("revisions") or [])]
                invalidated_ids: set[str] = {revision_id}
                changed = True
                while changed:
                    changed = False
                    for row in updated_revs:
                        rid = str(row.get("revision_id") or "")
                        if row.get("state") == "applied" and rid not in invalidated_ids:
                            if str(row.get("base_revision_id") or "") in invalidated_ids:
                                invalidated_ids.add(rid)
                                changed = True
                for row in updated_revs:
                    rid = str(row.get("revision_id") or "")
                    if rid in invalidated_ids and row.get("state") == "applied":
                        row_binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
                        row_dec = str(row_binding.get("decision_id") or "").strip()
                        row["state"] = "superseded"
                        row["revoked_at"] = now_iso
                        row["revoked_by"] = actor_id
                        row["revocation_reason"] = reason
                        if st.get("pending_revision") == rid:
                            st["pending_revision"] = None
                        if row_dec and applied_map.get(row_dec) == rid:
                            applied_map.pop(row_dec, None)
                        elif rid == revision_id and applied_map.get(decision_id) == rid:
                            applied_map.pop(decision_id, None)
                st["revisions"] = updated_revs
                st["applied_decisions"] = applied_map
                return {PROFILE_STATE_KEY: st}

            try:
                ok, _ = self.personas.try_metadata_cas(
                    persona_id, guard=lambda _c: True, metadata_updates=_upd, actor_id=actor_id
                )
                if ok:
                    return
            except PersonaConcurrentUpdate:
                continue

    def sync_and_activate_revision(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        revision_id: str,
        decision_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        """Step 4: Sync an applied revision to Gateway, verify readback, re-check Governance, and mark effective."""
        from services.persona.write_owner import PersonaConcurrentUpdate

        persona = self._require_ordinary_active_persona(persona_id, tenant_id)
        state = self._ensure_state_dict(persona)
        rev = _find_revision(state, revision_id)
        if rev is None:
            raise ToolProfileRevisionError("profile_revision_not_found", 404)
        binding = rev.get("grant_binding") if isinstance(rev.get("grant_binding"), Mapping) else {}
        if str(binding.get("decision_id") or "") != decision_id:
            raise ToolProfileRevisionError("revision_decision_mismatch", 422)
        request_id = str(binding.get("request_id") or "")

        if rev.get("state") == "revoked" or decision_id in (state.get("revoked_decisions") or {}):
            self._heal_pending_active_gateway_if_needed(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=state,
                actor_id=actor_id,
            )
            rev_entry = (state.get("revoked_decisions") or {}).get(decision_id)
            if (
                isinstance(rev_entry, Mapping)
                and str(rev_entry.get("governance_state") or "").strip().lower() in {"expired", "approval_expired"}
            ):
                raise ToolProfileRevisionError("approval_expired", 409, "Revision decision has expired")
            raise ToolProfileRevisionError("approval_revoked", 409, "Revision decision has been revoked")

        is_active_effective = (
            rev.get("state") == "effective"
            and state.get("active_revision") == revision_id
            and bool(rev.get("snapshot_id"))
        )
        if not is_active_effective:
            if rev.get("state") != "applied":
                self._heal_pending_active_gateway_if_needed(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    state=state,
                    actor_id=actor_id,
                )
                raise ToolProfileRevisionError(
                    "revision_not_activatable",
                    409,
                    f"Revision {revision_id!r} in state {rev.get('state')!r} cannot be synced or reactivated",
                )
            if int(rev.get("revision_number") or 0) <= int(state.get("active_revision_number") or 0):
                raise ToolProfileRevisionError(
                    "revision_downgrade_rejected",
                    409,
                    f"Revision {revision_id!r} cannot downgrade active revision {state.get('active_revision')!r}",
                )

        removed_tools = [
            str(t).strip()
            for t in ((rev.get("approved_delta") or {}).get("removed_tools") or [])
            if str(t).strip()
        ]
        added_tools = [
            str(t).strip()
            for t in ((rev.get("approved_delta") or {}).get("added_tools") or [])
            if str(t).strip()
        ]
        rev_grants = rev.get("active_grants") if isinstance(rev.get("active_grants"), Mapping) else {}
        rev_exclude_on_abort = sorted(
            {
                *added_tools,
                *(str(t).strip() for t in rev_grants.keys() if str(t).strip()),
            }
        )

        # Local terminal P1 request and own-pin expiry checks run BEFORE remote Governance readback
        # so locally-expired or terminalized pending revisions are revoked and cleaned even when Governance is offline.
        if request_id:
            from services.persona.tool_capability_requests import TERMINAL_REQUEST_STATES

            pre_req: Any = None
            try:
                pre_req = self.requests.get(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                )
            except Exception:
                pre_req = None
            if isinstance(pre_req, Mapping):
                pre_req_dec = str(pre_req.get("governance_decision_id") or "").strip()
                pre_req_st = str(pre_req.get("status") or "").strip().lower()
                if pre_req_dec == decision_id and pre_req_st in TERMINAL_REQUEST_STATES:
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason=f"request_{pre_req_st}",
                        governance_state=pre_req_st,
                        force_gateway_reconcile=bool(rev.get("gateway_sync") is not None),
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    gw_st = str(rev_res.get("gateway_sync_status") or "")
                    pre_req_extra: dict[str, Any] = {"request_status": pre_req_st}
                    if gw_st and gw_st != "not_needed":
                        pre_req_extra["gateway_sync_status"] = gw_st
                        pre_req_extra["gateway_verified"] = gw_st == "synced"
                    raise ToolProfileRevisionError(
                        f"request_{pre_req_st}",
                        409,
                        f"ToolCapabilityRequest {request_id!r} is in terminal status {pre_req_st!r} and cannot be applied or activated",
                        extra=pre_req_extra,
                    )

        now_dt = self.now()
        if self._is_own_revision_expired(rev, own_decision_id=decision_id, now_dt=now_dt):
            rev_res = self._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=decision_id,
                request_id=request_id,
                actor_id=actor_id,
                reason="approval_expired",
                governance_state="approval_expired",
                force_gateway_reconcile=bool(rev.get("gateway_sync") is not None),
                extra_exclude_tools=rev_exclude_on_abort,
            )
            gw_st = str(rev_res.get("gateway_sync_status") or "")
            exp_extra: dict[str, Any] = {}
            if gw_st and gw_st != "not_needed":
                exp_extra["gateway_sync_status"] = gw_st
                exp_extra["gateway_verified"] = gw_st == "synced"
            raise ToolProfileRevisionError(
                "approval_expired",
                409,
                "Governance decision is missing expiry or expired",
                extra=exp_extra or None,
            )

        # Pre-sync live Governance verification (catches revocations/expiries before touching Gateway).
        allowed_kinds = (
            frozenset({"tool_replace"})
            if str(binding.get("decision_kind") or "") == "tool_replace"
            else frozenset({"tool_use_grant"})
        )
        try:
            self.verify_decision_for_request(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=request_id,
                decision_id=decision_id,
                allowed_decision_kinds=allowed_kinds,
            )
        except ToolProfileRevisionError as exc:
            if exc.reason in _SYNC_ABORT_REASONS:
                rev_res = self._mark_decision_revoked_local(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    request_id=request_id,
                    actor_id=actor_id,
                    reason=exc.reason,
                    governance_state=exc.reason,
                    force_gateway_reconcile=bool(rev.get("gateway_sync") is not None),
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                gw_st = str(rev_res.get("gateway_sync_status") or "")
                if gw_st and gw_st != "not_needed":
                    exc.extra = {
                        **exc.extra,
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    }
            raise

        # Pre-sync check on own pin expiry and ALL active_grants carried by this revision and pending ancestor chain
        # (strict allowlist + no inherited revoked/expired/terminal-P1 grants).
        now_dt = self.now()
        if self._is_own_revision_expired(rev, own_decision_id=decision_id, now_dt=now_dt):
            rev_res = self._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=decision_id,
                request_id=request_id,
                actor_id=actor_id,
                reason="approval_expired",
                governance_state="approval_expired",
                force_gateway_reconcile=bool(rev.get("gateway_sync") is not None),
                extra_exclude_tools=rev_exclude_on_abort,
            )
            gw_st = str(rev_res.get("gateway_sync_status") or "")
            exp_extra_post: dict[str, Any] = {}
            if gw_st and gw_st != "not_needed":
                exp_extra_post["gateway_sync_status"] = gw_st
                exp_extra_post["gateway_verified"] = gw_st == "synced"
            raise ToolProfileRevisionError(
                "approval_expired",
                409,
                "Governance decision is missing expiry or expired",
                extra=exp_extra_post or None,
            )
        inv_pre = self._find_invalid_inherited_grant(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=state,
            revision=rev,
            own_decision_id=decision_id,
            now_dt=now_dt,
            check_governance=True,
            include_own_local_check=True,
        )
        if inv_pre is not None:
            gw_st = self._abort_for_invalid_inherited_grant(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=state,
                revision_id=revision_id,
                decision_id=decision_id,
                inv=inv_pre,
                actor_id=actor_id,
                is_active_effective=is_active_effective,
                gateway_touched=False,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            pre_extra: dict[str, Any] = {
                "inherited_decision_id": inv_pre["decision_id"],
                "inherited_tool": inv_pre["tool"],
                "repair_action": "reread_current_profile_and_reapply",
                "gateway_sync_status": gw_st,
                "gateway_verified": gw_st == "synced",
            }
            if inv_pre.get("request_status"):
                pre_extra["inherited_request_status"] = inv_pre["request_status"]
            raise ToolProfileRevisionError(
                "inherited_grant_revoked",
                409,
                inv_pre["detail"],
                extra=pre_extra,
            )

        # Already synced and effective -> idempotent readback.
        if is_active_effective:
            return {
                **rev,
                "active_revision": state["active_revision"],
                "pending_revision": state.get("pending_revision"),
                "effective": True,
                "idempotent_replay": True,
            }

        if self._gateway_syncer is None:
            raise ToolProfileRevisionError(
                "gateway_sync_unconfigured",
                503,
                "Gateway profile syncer is not configured; revision remains applied, not effective",
            )

        tool_profile = {
            "allow": list(rev["allowed_tools"]),
            "deny": list(rev["denied_tools"]),
            "exec": dict(rev["exec_policy"]),
            **({"toolSearch": dict(rev["tool_search"])} if isinstance(rev.get("tool_search"), Mapping) else {}),
        }
        try:
            sync_receipt = self._invoke_gateway_syncer(
                persona.model_dump(mode="json"),
                tool_profile=tool_profile,
                expected_revision=revision_id,
                tenant_id=tenant_id,
                tool_grants=rev.get("active_grants") or {},
                must_exclude_tools=removed_tools or None,
            )
        except Exception as exc:
            term_req_status = self._read_request_terminal_status(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=request_id,
            )
            if term_req_status is not None:
                rev_res = self._mark_decision_revoked_local(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    request_id=request_id,
                    actor_id=actor_id,
                    reason=f"request_{term_req_status}_during_sync",
                    governance_state=term_req_status,
                    force_gateway_reconcile=True,
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                gw_st = rev_res.get("gateway_sync_status")
                raise ToolProfileRevisionError(
                    f"request_{term_req_status}_during_sync",
                    409,
                    f"ToolCapabilityRequest {request_id!r} became terminal ({term_req_status!r}) during Gateway sync; pending revision invalidated",
                    extra={
                        "request_status": term_req_status,
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    },
                ) from exc
            try:
                self.verify_decision_for_request(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                    decision_id=decision_id,
                    allowed_decision_kinds=allowed_kinds,
                )
            except ToolProfileRevisionError as v_exc:
                if v_exc.reason in _SYNC_ABORT_REASONS:
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason=f"{v_exc.reason}_during_sync",
                        governance_state=v_exc.reason,
                        force_gateway_reconcile=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    gw_st = rev_res.get("gateway_sync_status")
                    raise ToolProfileRevisionError(
                        f"{v_exc.reason}_during_sync",
                        409,
                        f"Governance decision or request became invalid ({v_exc.reason}) during Gateway sync; pending revision invalidated",
                        extra={
                            **v_exc.extra,
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                        },
                    ) from v_exc
            except Exception:
                pass
            cur_persona = None
            cur_st: dict[str, Any] | None = None
            cur_rev: dict[str, Any] | None = None
            try:
                cur_persona = self.personas.get(persona_id)
                cur_st = self._ensure_state_dict(cur_persona)
                cur_rev = _find_revision(cur_st, revision_id)
                if decision_id in (cur_st.get("revoked_decisions") or {}) or (
                    cur_rev is not None and cur_rev.get("state") == "revoked"
                ):
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason="approval_revoked_during_sync",
                        governance_state="revoked",
                        force_gateway_reconcile=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    gw_st = rev_res.get("gateway_sync_status")
                    raise ToolProfileRevisionError(
                        "approval_revoked_during_sync",
                        409,
                        "Pending revision was revoked during Gateway sync",
                        extra={
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                        },
                    ) from exc
                if cur_rev is None or cur_rev.get("state") != "applied":
                    gw_st = self._reconcile_gateway_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        fallback_persona=cur_persona,
                        fallback_state=cur_st,
                        actor_id=actor_id,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked_during_sync",
                        409,
                        f"Pending revision {revision_id!r} was invalidated during Gateway sync; rolled back to safe revision",
                        extra={
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                            "repair_action": "reread_current_profile_and_reapply",
                        },
                    ) from exc
            except ToolProfileRevisionError:
                raise
            except Exception:
                pass
            if cur_st is not None:
                if self._is_own_revision_expired(rev, own_decision_id=decision_id, now_dt=self.now()):
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason="approval_expired_during_sync",
                        governance_state="approval_expired",
                        force_gateway_reconcile=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    gw_st = rev_res.get("gateway_sync_status")
                    raise ToolProfileRevisionError(
                        "approval_expired_during_sync",
                        409,
                        f"Governance decision {decision_id!r} expired during Gateway sync; pending revision invalidated",
                        extra={
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                        },
                    ) from exc
                inv_exc_chk: dict[str, Any] | None = None
                try:
                    inv_exc_chk = self._find_invalid_inherited_grant(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=cur_st,
                        revision=rev,
                        own_decision_id=decision_id,
                        now_dt=self.now(),
                        check_governance=True,
                    )
                except ToolProfileRevisionError as inv_err:
                    if inv_err.reason == "grant_scope_invalid":
                        raise
                except Exception:
                    inv_exc_chk = None
                if inv_exc_chk is not None:
                    gw_st = self._abort_for_invalid_inherited_grant(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=cur_st,
                        revision_id=revision_id,
                        decision_id=decision_id,
                        inv=inv_exc_chk,
                        actor_id=actor_id,
                        is_active_effective=False,
                        gateway_touched=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    exc_extra: dict[str, Any] = {
                        "inherited_decision_id": inv_exc_chk["decision_id"],
                        "inherited_tool": inv_exc_chk["tool"],
                        "repair_action": "reread_current_profile_and_reapply",
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    }
                    if inv_exc_chk.get("request_status"):
                        exc_extra["inherited_request_status"] = inv_exc_chk["request_status"]
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked_during_sync",
                        409,
                        inv_exc_chk["detail"],
                        extra=exc_extra,
                    ) from exc
            self._attach_revision_sync_cas(
                persona_id,
                revision_id,
                gateway_sync={
                    "attempted_at": _utc_now(self.now),
                    "verified": False,
                    "pending_retry": True,
                    "last_error": f"gateway_sync_unavailable:{str(exc)[:180]}",
                },
                actor_id=actor_id,
            )
            _, term_st = self._record_request_apply_transition_guarded(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=request_id,
                status="applied",
                actor_id=actor_id,
                applied_revision_id=revision_id,
                profile_changed=False,
                apply_last_error=f"gateway_sync_unavailable:{str(exc)[:180]}",
            )
            if term_st is not None:
                rev_res = self._mark_decision_revoked_local(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    request_id=request_id,
                    actor_id=actor_id,
                    reason=f"request_{term_st}_during_sync",
                    governance_state=term_st,
                    force_gateway_reconcile=True,
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                gw_st = rev_res.get("gateway_sync_status")
                raise ToolProfileRevisionError(
                    f"request_{term_st}_during_sync",
                    409,
                    f"ToolCapabilityRequest {request_id!r} became terminal ({term_st!r}) during Gateway sync; pending revision invalidated",
                    extra={
                        "request_status": term_st,
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    },
                ) from exc
            gw_rb_st = self._reconcile_gateway_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                fallback_persona=cur_persona or persona,
                fallback_state=cur_st or state,
                actor_id=actor_id,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            raise ToolProfileRevisionError(
                "gateway_sync_unavailable",
                503,
                f"Gateway sync/readback failed; revision remains applied (not effective): {exc}",
                extra={"gateway_rollback_status": gw_rb_st},
            ) from exc

        if (
            not isinstance(sync_receipt, Mapping)
            or sync_receipt.get("verified") is not True
            or str(sync_receipt.get("profile_revision") or "") != revision_id
            or str(sync_receipt.get("config_digest") or "") != str(rev.get("config_digest") or "")
        ):
            term_req_status = self._read_request_terminal_status(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=request_id,
            )
            if term_req_status is not None:
                rev_res = self._mark_decision_revoked_local(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    request_id=request_id,
                    actor_id=actor_id,
                    reason=f"request_{term_req_status}_during_sync",
                    governance_state=term_req_status,
                    force_gateway_reconcile=True,
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                gw_st = rev_res.get("gateway_sync_status")
                raise ToolProfileRevisionError(
                    f"request_{term_req_status}_during_sync",
                    409,
                    f"ToolCapabilityRequest {request_id!r} became terminal ({term_req_status!r}) during Gateway sync; pending revision invalidated",
                    extra={
                        "request_status": term_req_status,
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    },
                )
            rb_persona = self.personas.get(persona_id)
            rb_st = self._ensure_state_dict(rb_persona)
            rb_rev = _find_revision(rb_st, revision_id)
            if rb_rev is None or rb_rev.get("state") != "applied":
                gw_st = self._reconcile_gateway_to_owner_active(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    fallback_persona=rb_persona,
                    fallback_state=rb_st,
                    actor_id=actor_id,
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                raise ToolProfileRevisionError(
                    "inherited_grant_revoked_during_sync",
                    409,
                    f"Pending revision {revision_id!r} was invalidated during Gateway sync; rolled back to safe revision",
                    extra={
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                        "repair_action": "reread_current_profile_and_reapply",
                    },
                )
            if self._is_own_revision_expired(rb_rev, own_decision_id=decision_id, now_dt=self.now()):
                rev_res = self._mark_decision_revoked_local(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    request_id=request_id,
                    actor_id=actor_id,
                    reason="approval_expired_during_sync",
                    governance_state="approval_expired",
                    force_gateway_reconcile=True,
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                gw_st = rev_res.get("gateway_sync_status")
                raise ToolProfileRevisionError(
                    "approval_expired_during_sync",
                    409,
                    f"Governance decision {decision_id!r} expired during Gateway sync; pending revision invalidated",
                    extra={
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    },
                )
            inv_rb: dict[str, Any] | None = None
            try:
                inv_rb = self._find_invalid_inherited_grant(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    state=rb_st,
                    revision=rb_rev,
                    own_decision_id=decision_id,
                    now_dt=self.now(),
                    check_governance=True,
                )
            except ToolProfileRevisionError as inv_err:
                if inv_err.reason == "grant_scope_invalid":
                    raise
            except Exception:
                inv_rb = None
            if inv_rb is not None:
                gw_st = self._abort_for_invalid_inherited_grant(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    state=rb_st,
                    revision_id=revision_id,
                    decision_id=decision_id,
                    inv=inv_rb,
                    actor_id=actor_id,
                    is_active_effective=False,
                    gateway_touched=True,
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                rb_extra: dict[str, Any] = {
                    "inherited_decision_id": inv_rb["decision_id"],
                    "inherited_tool": inv_rb["tool"],
                    "repair_action": "reread_current_profile_and_reapply",
                    "gateway_sync_status": gw_st,
                    "gateway_verified": gw_st == "synced",
                }
                if inv_rb.get("request_status"):
                    rb_extra["inherited_request_status"] = inv_rb["request_status"]
                raise ToolProfileRevisionError(
                    "inherited_grant_revoked_during_sync",
                    409,
                    inv_rb["detail"],
                    extra=rb_extra,
                )
            self._reconcile_gateway_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                fallback_persona=persona,
                fallback_state=state,
                actor_id=actor_id,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            raise ToolProfileRevisionError(
                "gateway_readback_mismatch",
                502,
                "Gateway sync readback did not verify exact profile_revision and config_digest",
            )

        # Post-sync Governance re-check closes the revoke-during-sync race window and
        # reconciles Gateway back to owner active_revision on ANY post-sync verification failure!
        try:
            self.verify_decision_for_request(
                persona_id=persona_id,
                tenant_id=tenant_id,
                request_id=request_id,
                decision_id=decision_id,
                allowed_decision_kinds=allowed_kinds,
            )
        except ToolProfileRevisionError as exc:
            if exc.reason in _SYNC_ABORT_REASONS:
                rev_res = self._mark_decision_revoked_local(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    request_id=request_id,
                    actor_id=actor_id,
                    reason=f"{exc.reason}_during_sync",
                    governance_state=exc.reason,
                    force_gateway_reconcile=True,
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                gw_st = rev_res.get("gateway_sync_status")
                raise ToolProfileRevisionError(
                    f"{exc.reason}_during_sync",
                    409,
                    "Governance decision became invalid during Gateway sync; rolled back to safe revision",
                    extra={
                        **exc.extra,
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    },
                ) from exc
            self._reconcile_gateway_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                fallback_persona=persona,
                fallback_state=state,
                actor_id=actor_id,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            raise
        except Exception:
            self._reconcile_gateway_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                fallback_persona=persona,
                fallback_state=state,
                actor_id=actor_id,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            raise

        # Post-sync re-check of fresh local state AND ALL inherited grants before issuing snapshot.
        fresh_persona = self.personas.get(persona_id)
        fresh_st = self._ensure_state_dict(fresh_persona)
        fresh_rev = _find_revision(fresh_st, revision_id)
        if decision_id in (fresh_st.get("revoked_decisions") or {}) or (
            fresh_rev is not None and fresh_rev.get("state") == "revoked"
        ):
            rev_res = self._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=decision_id,
                request_id=request_id,
                actor_id=actor_id,
                reason="approval_revoked_during_sync",
                governance_state="revoked",
                force_gateway_reconcile=True,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            gw_st = rev_res.get("gateway_sync_status")
            raise ToolProfileRevisionError(
                "approval_revoked_during_sync",
                409,
                "Pending revision was revoked during Gateway sync; rolled back to safe revision",
                extra={
                    "gateway_sync_status": gw_st,
                    "gateway_verified": gw_st == "synced",
                },
            )
        if fresh_rev is None or fresh_rev.get("state") != "applied":
            gw_st = self._reconcile_gateway_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                fallback_persona=fresh_persona,
                fallback_state=fresh_st,
                actor_id=actor_id,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            raise ToolProfileRevisionError(
                "inherited_grant_revoked_during_sync",
                409,
                f"Pending revision {revision_id!r} was invalidated during Gateway sync; rolled back to safe revision",
                extra={
                    "gateway_sync_status": gw_st,
                    "gateway_verified": gw_st == "synced",
                    "repair_action": "reread_current_profile_and_reapply",
                },
            )
        if self._is_own_revision_expired(fresh_rev, own_decision_id=decision_id, now_dt=self.now()):
            rev_res = self._mark_decision_revoked_local(
                persona_id=persona_id,
                tenant_id=tenant_id,
                decision_id=decision_id,
                request_id=request_id,
                actor_id=actor_id,
                reason="approval_expired_during_sync",
                governance_state="approval_expired",
                force_gateway_reconcile=True,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            gw_st = rev_res.get("gateway_sync_status")
            raise ToolProfileRevisionError(
                "approval_expired_during_sync",
                409,
                f"Governance decision {decision_id!r} expired during Gateway sync; pending revision invalidated",
                extra={
                    "gateway_sync_status": gw_st,
                    "gateway_verified": gw_st == "synced",
                },
            )
        try:
            inv_post = self._find_invalid_inherited_grant(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=fresh_st,
                revision=fresh_rev,
                own_decision_id=decision_id,
                now_dt=self.now(),
                check_governance=True,
            )
        except Exception:
            self._reconcile_gateway_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                fallback_persona=fresh_persona,
                fallback_state=fresh_st,
                actor_id=actor_id,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            raise
        if inv_post is not None:
            gw_st = self._abort_for_invalid_inherited_grant(
                persona_id=persona_id,
                tenant_id=tenant_id,
                state=fresh_st,
                revision_id=revision_id,
                decision_id=decision_id,
                inv=inv_post,
                actor_id=actor_id,
                is_active_effective=False,
                gateway_touched=True,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            post_extra: dict[str, Any] = {
                "inherited_decision_id": inv_post["decision_id"],
                "inherited_tool": inv_post["tool"],
                "repair_action": "reread_current_profile_and_reapply",
                "gateway_sync_status": gw_st,
                "gateway_verified": gw_st == "synced",
            }
            if inv_post.get("request_status"):
                post_extra["inherited_request_status"] = inv_post["request_status"]
            raise ToolProfileRevisionError(
                "inherited_grant_revoked_during_sync",
                409,
                inv_post["detail"],
                extra=post_extra,
            )

        now_iso = _utc_now(self.now)
        revoked_set = set((fresh_st.get("revoked_decisions") or {}).keys())
        rep_binding = fresh_rev.get("replacement_binding") if isinstance(fresh_rev.get("replacement_binding"), Mapping) else {}
        replaces_dec_id = str(rep_binding.get("replaces_decision_id") or "").strip()
        if replaces_dec_id:
            revoked_set.add(replaces_dec_id)
        try:
            snapshot = self._issue_capability_snapshot(
                persona=fresh_persona,
                tenant_id=tenant_id,
                revision=fresh_rev,
                revoked_decisions=revoked_set,
                actor_id=actor_id,
            )
        except Exception:
            self._reconcile_gateway_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                fallback_persona=fresh_persona,
                fallback_state=fresh_st,
                actor_id=actor_id,
                extra_exclude_tools=rev_exclude_on_abort,
            )
            raise
        snapshot_id = str(snapshot["snapshot_id"])

        activated_holder: dict[str, Any] = {}
        for _attempt in range(5):
            def _activate_guard(cur: Any) -> bool:
                st = self._ensure_state_dict(cur)
                if decision_id in (st.get("revoked_decisions") or {}):
                    raise ToolProfileRevisionError("approval_revoked", 409)
                target = _find_revision(st, revision_id)
                if target is None:
                    raise ToolProfileRevisionError("profile_revision_not_found", 404)
                if target.get("state") == "revoked":
                    raise ToolProfileRevisionError("approval_revoked", 409)
                term_req_status = self._read_request_terminal_status(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                )
                if term_req_status is not None:
                    raise ToolProfileRevisionError(
                        f"request_{term_req_status}_during_sync",
                        409,
                        f"ToolCapabilityRequest {request_id!r} became terminal ({term_req_status!r}) before activation; pending revision invalidated",
                        extra={"request_status": term_req_status},
                    )
                now_act = self.now()
                if self._is_own_revision_expired(target, own_decision_id=decision_id, now_dt=now_act):
                    raise ToolProfileRevisionError(
                        "approval_expired_during_sync",
                        409,
                        f"Governance decision {decision_id!r} expired before activation; pending revision invalidated",
                        extra={"_own_expired": True},
                    )
                try:
                    self.verify_decision_for_request(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=request_id,
                        decision_id=decision_id,
                        allowed_decision_kinds=allowed_kinds,
                    )
                except ToolProfileRevisionError as v_exc:
                    if v_exc.reason in _SYNC_ABORT_REASONS:
                        raise ToolProfileRevisionError(
                            f"{v_exc.reason}_during_sync",
                            409,
                            v_exc.detail,
                            extra={**v_exc.extra, "_own_sync_abort_reason": v_exc.reason},
                        ) from v_exc
                    raise
                inv_act = self._find_invalid_inherited_grant(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    state=st,
                    revision=target,
                    own_decision_id=decision_id,
                    now_dt=now_act,
                    check_governance=True,
                    include_own_local_check=True,
                )
                if inv_act is not None:
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked_during_sync",
                        409,
                        inv_act["detail"],
                        extra={"_inherited_invalid": inv_act},
                    )
                if (
                    target.get("state") == "effective"
                    and st.get("active_revision") == revision_id
                    and target.get("snapshot_id")
                ):
                    activated_holder["replay"] = {
                        **target,
                        "active_revision": st["active_revision"],
                        "pending_revision": st.get("pending_revision"),
                        "effective": True,
                        "idempotent_replay": True,
                    }
                    return False
                if target.get("state") != "applied":
                    raise ToolProfileRevisionError(
                        "revision_not_activatable",
                        409,
                        f"Revision {revision_id!r} in state {target.get('state')!r} cannot be activated",
                    )
                if int(target.get("revision_number") or 0) <= int(st.get("active_revision_number") or 0):
                    raise ToolProfileRevisionError(
                        "revision_downgrade_rejected",
                        409,
                        f"Revision {revision_id!r} cannot downgrade active revision {st.get('active_revision')!r}",
                    )
                return True

            def _activate_updates(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                prev_active_id = str(st.get("active_revision") or "")
                revoked_map = copy.deepcopy(dict(st.get("revoked_decisions") or {}))
                if replaces_dec_id:
                    revoked_map[replaces_dec_id] = {
                        "revoked_at": now_iso,
                        "revoked_by": actor_id,
                        "reason": f"replaced_by_decision:{decision_id}",
                        "governance_state": "replaced",
                        "replaced_by_revision": revision_id,
                    }
                updated_revs: list[dict[str, Any]] = []
                activated_rev: dict[str, Any] | None = None
                for item in st.get("revisions") or []:
                    row = copy.deepcopy(dict(item))
                    rid = str(row.get("revision_id") or "")
                    row_binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
                    if rid == revision_id:
                        row["state"] = "effective"
                        row["effective_at"] = now_iso
                        row["snapshot_id"] = snapshot_id
                        row["gateway_sync"] = {
                            "synced_at": now_iso,
                            "verified": True,
                            "pending_retry": False,
                            "config_digest": sync_receipt["config_digest"],
                            "verified_revision": sync_receipt["profile_revision"],
                            "verified_tools": list(sync_receipt.get("allowed_tools") or rev["allowed_tools"]),
                            "excluded_tools_verified": list(sync_receipt.get("excluded_tools_verified") or removed_tools),
                        }
                        activated_rev = row
                    elif replaces_dec_id and str(row_binding.get("decision_id") or "") == replaces_dec_id:
                        row["state"] = "replaced"
                        row["revoked_at"] = now_iso
                        row["revoked_by"] = actor_id
                        row["revocation_reason"] = f"replaced_by_decision:{decision_id}"
                    elif rid == prev_active_id and rid != revision_id and row.get("state") == "effective":
                        row["state"] = "superseded"
                    updated_revs.append(row)
                if activated_rev is None:
                    raise ToolProfileRevisionError("profile_revision_not_found", 404)
                st["revisions"] = updated_revs
                st["revoked_decisions"] = revoked_map
                st["active_revision"] = revision_id
                st["active_revision_number"] = int(activated_rev["revision_number"])
                if st.get("pending_revision") == revision_id:
                    st["pending_revision"] = None
                _prune_bounded_state(st)
                activated_holder["rev"] = {
                    **activated_rev,
                    "active_revision": revision_id,
                    "pending_revision": st.get("pending_revision"),
                    "effective": True,
                    "idempotent_replay": False,
                    "snapshot": snapshot,
                    "revoked_decisions": sorted(revoked_map.keys()),
                }
                return {
                    PROFILE_STATE_KEY: st,
                    "profile_revision": revision_id,
                }

            try:
                committed, _ = self.personas.try_metadata_cas(
                    persona_id,
                    guard=_activate_guard,
                    metadata_updates=_activate_updates,
                    actor_id=actor_id,
                )
            except ToolProfileRevisionError as act_exc:
                if act_exc.extra.get("_own_expired") is True:
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason="approval_expired_during_sync",
                        governance_state="approval_expired",
                        force_gateway_reconcile=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    self._restore_safe_capability_snapshot_if_tainted(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        aborted_snapshot_id=snapshot_id,
                        actor_id=actor_id,
                    )
                    gw_st = rev_res.get("gateway_sync_status")
                    raise ToolProfileRevisionError(
                        "approval_expired_during_sync",
                        409,
                        act_exc.detail,
                        extra={
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                        },
                    ) from act_exc
                inv_act_err = act_exc.extra.get("_inherited_invalid")
                if isinstance(inv_act_err, Mapping):
                    cur_state = self._ensure_state_dict(self.personas.get(persona_id))
                    gw_st = self._abort_for_invalid_inherited_grant(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=cur_state,
                        revision_id=revision_id,
                        decision_id=decision_id,
                        inv=inv_act_err,
                        actor_id=actor_id,
                        is_active_effective=False,
                        gateway_touched=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    self._restore_safe_capability_snapshot_if_tainted(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        aborted_snapshot_id=snapshot_id,
                        actor_id=actor_id,
                    )
                    act_extra: dict[str, Any] = {
                        "inherited_decision_id": inv_act_err.get("decision_id"),
                        "inherited_tool": inv_act_err.get("tool"),
                        "repair_action": "reread_current_profile_and_reapply",
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    }
                    if inv_act_err.get("request_status"):
                        act_extra["inherited_request_status"] = inv_act_err["request_status"]
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked_during_sync",
                        409,
                        str(inv_act_err.get("detail") or act_exc.detail),
                        extra=act_extra,
                    ) from act_exc
                own_abort_reason = str(act_exc.extra.get("_own_sync_abort_reason") or "").strip()
                if own_abort_reason:
                    pub_extra = {
                        k: v for k, v in act_exc.extra.items() if k != "_own_sync_abort_reason"
                    }
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason=f"{own_abort_reason}_during_sync",
                        governance_state=own_abort_reason,
                        force_gateway_reconcile=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    self._restore_safe_capability_snapshot_if_tainted(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        aborted_snapshot_id=snapshot_id,
                        actor_id=actor_id,
                    )
                    gw_st = rev_res.get("gateway_sync_status")
                    raise ToolProfileRevisionError(
                        f"{own_abort_reason}_during_sync",
                        409,
                        "Governance decision became invalid before activation; rolled back to safe revision",
                        extra={
                            **pub_extra,
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                        },
                    ) from act_exc
                act_req_st = str(act_exc.extra.get("request_status") or "").strip().lower()
                if act_req_st:
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason=f"request_{act_req_st}_during_sync",
                        governance_state=act_req_st,
                        force_gateway_reconcile=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    self._restore_safe_capability_snapshot_if_tainted(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        aborted_snapshot_id=snapshot_id,
                        actor_id=actor_id,
                    )
                    gw_st = rev_res.get("gateway_sync_status")
                    raise ToolProfileRevisionError(
                        act_exc.reason,
                        act_exc.status_code,
                        act_exc.detail,
                        extra={
                            **act_exc.extra,
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                        },
                    ) from act_exc
                else:
                    self._reconcile_gateway_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        fallback_persona=fresh_persona,
                        fallback_state=fresh_st,
                        actor_id=actor_id,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                self._restore_safe_capability_snapshot_if_tainted(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    aborted_snapshot_id=snapshot_id,
                    actor_id=actor_id,
                )
                raise
            except PersonaConcurrentUpdate:
                continue
            except Exception:
                self._reconcile_gateway_to_owner_active(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    fallback_persona=fresh_persona,
                    fallback_state=fresh_st,
                    actor_id=actor_id,
                    extra_exclude_tools=rev_exclude_on_abort,
                )
                self._restore_safe_capability_snapshot_if_tainted(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    aborted_snapshot_id=snapshot_id,
                    actor_id=actor_id,
                )
                raise
            if not committed and "replay" in activated_holder:
                return activated_holder["replay"]
            if committed and "rev" in activated_holder:
                _, term_st = self._record_request_apply_transition_guarded(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                    status="effective",
                    actor_id=actor_id,
                    applied_revision_id=revision_id,
                    effective_snapshot_id=snapshot_id,
                    profile_changed=True,
                    apply_last_error=None,
                    governance_decision_state="decided",
                    persona_summary="Capability grant applied, synced to Gateway, and verified effective for new sessions.",
                )
                if term_st is not None:
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason=f"request_{term_st}_during_sync",
                        governance_state=term_st,
                        force_gateway_reconcile=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    self._restore_safe_capability_snapshot_if_tainted(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        aborted_snapshot_id=snapshot_id,
                        actor_id=actor_id,
                    )
                    gw_st = rev_res.get("gateway_sync_status")
                    raise ToolProfileRevisionError(
                        f"request_{term_st}_during_sync",
                        409,
                        f"ToolCapabilityRequest {request_id!r} became terminal ({term_st!r}) during Gateway sync; activated revision revoked",
                        extra={
                            "request_status": term_st,
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                        },
                    )
                post_st = self._ensure_state_dict(self.personas.get(persona_id))
                now_fin = self.now()
                if self._is_own_revision_expired(
                    activated_holder["rev"], own_decision_id=decision_id, now_dt=now_fin
                ):
                    rev_res = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=decision_id,
                        request_id=request_id,
                        actor_id=actor_id,
                        reason="approval_expired_during_sync",
                        governance_state="approval_expired",
                        force_gateway_reconcile=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    self._restore_safe_capability_snapshot_if_tainted(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        aborted_snapshot_id=snapshot_id,
                        actor_id=actor_id,
                    )
                    gw_st = rev_res.get("gateway_sync_status")
                    raise ToolProfileRevisionError(
                        "approval_expired_during_sync",
                        409,
                        f"Governance decision {decision_id!r} expired during activation; activated revision revoked",
                        extra={
                            "gateway_sync_status": gw_st,
                            "gateway_verified": gw_st == "synced",
                        },
                    )
                try:
                    self.verify_decision_for_request(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=request_id,
                        decision_id=decision_id,
                        allowed_decision_kinds=allowed_kinds,
                    )
                except ToolProfileRevisionError as fin_exc:
                    if fin_exc.reason in _SYNC_ABORT_REASONS:
                        rev_res = self._mark_decision_revoked_local(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            decision_id=decision_id,
                            request_id=request_id,
                            actor_id=actor_id,
                            reason=f"{fin_exc.reason}_during_sync",
                            governance_state=fin_exc.reason,
                            force_gateway_reconcile=True,
                            extra_exclude_tools=rev_exclude_on_abort,
                        )
                        self._restore_safe_capability_snapshot_if_tainted(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            aborted_snapshot_id=snapshot_id,
                            actor_id=actor_id,
                        )
                        gw_st = rev_res.get("gateway_sync_status")
                        raise ToolProfileRevisionError(
                            f"{fin_exc.reason}_during_sync",
                            409,
                            "Governance decision became invalid during activation; activated revision revoked",
                            extra={
                                **fin_exc.extra,
                                "gateway_sync_status": gw_st,
                                "gateway_verified": gw_st == "synced",
                            },
                        ) from fin_exc
                    if fin_exc.reason in {
                        "approval_rejected",
                        "approval_verification_failed",
                        "approval_conditions_unsatisfied",
                    }:
                        self._mark_decision_revoked_local(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            decision_id=decision_id,
                            request_id=request_id,
                            actor_id=actor_id,
                            reason=f"{fin_exc.reason}_during_sync",
                            governance_state=fin_exc.reason,
                            force_gateway_reconcile=True,
                            extra_exclude_tools=rev_exclude_on_abort,
                        )
                        self._restore_safe_capability_snapshot_if_tainted(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            aborted_snapshot_id=snapshot_id,
                            actor_id=actor_id,
                        )
                    raise
                inv_final = self._find_invalid_inherited_grant(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    state=post_st,
                    revision=activated_holder["rev"],
                    own_decision_id=decision_id,
                    now_dt=now_fin,
                    check_governance=True,
                    include_own_local_check=True,
                )
                if inv_final is not None:
                    gw_st = self._abort_for_invalid_inherited_grant(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=post_st,
                        revision_id=revision_id,
                        decision_id=decision_id,
                        inv=inv_final,
                        actor_id=actor_id,
                        is_active_effective=True,
                        gateway_touched=True,
                        extra_exclude_tools=rev_exclude_on_abort,
                    )
                    self._restore_safe_capability_snapshot_if_tainted(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        aborted_snapshot_id=snapshot_id,
                        actor_id=actor_id,
                    )
                    fin_extra: dict[str, Any] = {
                        "inherited_decision_id": inv_final["decision_id"],
                        "inherited_tool": inv_final["tool"],
                        "repair_action": "reread_current_profile_and_reapply",
                        "gateway_sync_status": gw_st,
                        "gateway_verified": gw_st == "synced",
                    }
                    if inv_final.get("request_status"):
                        fin_extra["inherited_request_status"] = inv_final["request_status"]
                    raise ToolProfileRevisionError(
                        "inherited_grant_revoked_during_sync",
                        409,
                        inv_final["detail"],
                        extra=fin_extra,
                    )
                return activated_holder["rev"]

        self._reconcile_gateway_to_owner_active(
            persona_id=persona_id,
            tenant_id=tenant_id,
            fallback_persona=fresh_persona,
            fallback_state=fresh_st,
            actor_id=actor_id,
            extra_exclude_tools=rev_exclude_on_abort,
        )
        self._restore_safe_capability_snapshot_if_tainted(
            persona_id=persona_id,
            tenant_id=tenant_id,
            aborted_snapshot_id=snapshot_id,
            actor_id=actor_id,
        )
        raise ToolProfileRevisionError("concurrent_profile_update", 409)

    def _verify_surviving_grants_live(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        grants: Mapping[str, Any],
        revoked_decisions: set[str],
        now_dt: datetime,
        now_iso: str,
        actor_id: str,
        state: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], set[str], list[str]]:
        """Re-verify surviving dynamic grants locally and against live Governance before revocation resync."""
        reader = self._governance_reader or default_governance_decision_reader()
        verified_grants: dict[str, dict[str, Any]] = {}
        newly_revoked_map: dict[str, dict[str, Any]] = {}
        extra_excluded_decisions: set[str] = set()
        unverifiable_decisions: list[str] = []
        decision_status: dict[str, str] = {}

        for tool_name, pin in (grants or {}).items():
            clean_tool = str(tool_name).strip()
            if not clean_tool or not isinstance(pin, Mapping):
                continue
            if not approval_targets.is_allowed_grant_tool(clean_tool) or is_forbidden_persona_tool(clean_tool):
                continue
            dec_id = str(pin.get("governance_decision_id") or "").strip()
            exp = _parse_iso_aware(pin.get("expires_at"))
            if not dec_id or dec_id in revoked_decisions or exp is None or exp <= now_dt:
                if dec_id:
                    extra_excluded_decisions.add(dec_id)
                continue

            status = decision_status.get(dec_id)
            if status is None:
                pin_req_id = self._resolve_request_id_for_decision(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    state=state,
                    decision_id=dec_id,
                )
                term_st = self._read_request_terminal_status(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=pin_req_id,
                )
                if term_st is not None:
                    newly_revoked_map[dec_id] = {
                        "revoked_at": now_iso,
                        "revoked_by": actor_id,
                        "reason": f"surviving_grant_request_{term_st}_on_resync",
                        "governance_state": term_st,
                    }
                    extra_excluded_decisions.add(dec_id)
                    status = "excluded"
                elif reader is None:
                    status = "unverifiable"
                else:
                    try:
                        raw = reader(dec_id)
                        ev = raw if isinstance(raw, ApprovalEvidence) else ApprovalEvidence.model_validate(dict(raw))
                        if pin_req_id is None:
                            pin_req_id = self._resolve_request_id_for_decision(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                state=state,
                                decision_id=dec_id,
                                evidence=ev,
                            )
                            term_st = self._read_request_terminal_status(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                request_id=pin_req_id,
                            )
                        if term_st is not None:
                            newly_revoked_map[dec_id] = {
                                "revoked_at": now_iso,
                                "revoked_by": actor_id,
                                "reason": f"surviving_grant_request_{term_st}_on_resync",
                                "governance_state": term_st,
                            }
                            extra_excluded_decisions.add(dec_id)
                            status = "excluded"
                        elif (
                            ev.decision_state in {"revoked", "superseded"}
                            or ev.revoked_at
                            or ev.superseded_by
                            or ev.decision == "rejected"
                        ):
                            gov_st = (
                                "rejected"
                                if ev.decision == "rejected"
                                else (
                                    "superseded"
                                    if (ev.decision_state == "superseded" or ev.superseded_by)
                                    else "revoked"
                                )
                            )
                            newly_revoked_map[dec_id] = {
                                "revoked_at": now_iso,
                                "revoked_by": actor_id,
                                "reason": "surviving_grant_revoked_on_resync",
                                "governance_state": gov_st,
                            }
                            extra_excluded_decisions.add(dec_id)
                            status = "excluded"
                        else:
                            ev.require_valid(
                                expected={
                                    "tenant_id": tenant_id,
                                    "persona_id": persona_id,
                                    "target_type": "tool_capability_request",
                                },
                                now=now_dt,
                            )
                            status = "valid"
                    except ApprovalUnavailable:
                        status = "unverifiable"
                    except ApprovalInvalid:
                        # Do not mislabel an expired grant as revoked; exclude it from surviving_grants.
                        ev_exp_only = False
                        try:
                            raw_check = reader(dec_id)
                            ev_check = (
                                raw_check
                                if isinstance(raw_check, ApprovalEvidence)
                                else ApprovalEvidence.model_validate(dict(raw_check))
                            )
                            ev_exp_dt = _parse_iso_aware(ev_check.expires_at)
                            if (
                                ev_check.decision == "approved"
                                and ev_check.decision_state == "decided"
                                and not ev_check.revoked_at
                                and not ev_check.superseded_by
                                and ev_exp_dt is not None
                                and ev_exp_dt <= now_dt
                            ):
                                ev_exp_only = True
                        except Exception:
                            ev_exp_only = False
                        if not ev_exp_only:
                            newly_revoked_map[dec_id] = {
                                "revoked_at": now_iso,
                                "revoked_by": actor_id,
                                "reason": "surviving_grant_invalid_on_resync",
                                "governance_state": "invalid",
                            }
                        extra_excluded_decisions.add(dec_id)
                        status = "excluded"
                    except Exception:
                        status = "unverifiable"
                decision_status[dec_id] = status

            if status == "excluded":
                continue
            if status == "unverifiable":
                if dec_id not in unverifiable_decisions:
                    unverifiable_decisions.append(dec_id)
                continue
            verified_grants[clean_tool] = copy.deepcopy(dict(pin))

        return verified_grants, newly_revoked_map, extra_excluded_decisions, unverifiable_decisions

    def _mark_decision_revoked_local(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        decision_id: str | None,
        request_id: str | None,
        actor_id: str,
        reason: str,
        governance_state: str,
        force_gateway_reconcile: bool = False,
        extra_exclude_tools: Sequence[str] | None = None,
        _reverify_depth: int = 0,
    ) -> dict[str, Any]:
        from services.persona.write_owner import PersonaConcurrentUpdate

        clean_dec = str(decision_id or "").strip()
        now_dt = self.now()
        now_iso = _utc_now(self.now)
        persona = self.personas.get(persona_id)
        initial_state = self._ensure_state_dict(persona)
        initial_active = _find_revision(initial_state, initial_state.get("active_revision"))
        initial_grants = (
            initial_active.get("active_grants")
            if isinstance(initial_active, Mapping) and isinstance(initial_active.get("active_grants"), Mapping)
            else {}
        )
        initial_revoked_set = set((initial_state.get("revoked_decisions") or {}).keys())
        if clean_dec:
            initial_revoked_set.add(clean_dec)
        initial_verified_grants, newly_revoked_map, extra_excluded_decisions, unverifiable_decisions = (
            self._verify_surviving_grants_live(
                persona_id=persona_id,
                tenant_id=tenant_id,
                grants=initial_grants,
                revoked_decisions=initial_revoked_set,
                now_dt=now_dt,
                now_iso=now_iso,
                actor_id=actor_id,
                state=initial_state,
            )
        )
        live_verified_decs: set[str] = {
            str(pin.get("governance_decision_id") or "").strip()
            for pin in initial_verified_grants.values()
            if isinstance(pin, Mapping) and str(pin.get("governance_decision_id") or "").strip()
        }
        all_unverifiable_decs: set[str] = set(unverifiable_decisions)
        all_excluded_decs: set[str] = set(newly_revoked_map.keys()) | set(extra_excluded_decisions)
        live_verified_decs -= (all_unverifiable_decs | all_excluded_decs)
        checked_decisions: set[str] = {
            str(pin.get("governance_decision_id") or "").strip()
            for pin in initial_grants.values()
            if isinstance(pin, Mapping) and str(pin.get("governance_decision_id") or "").strip()
        } | initial_revoked_set

        out_holder: dict[str, Any] = {}
        did_commit = False
        for _converge_round in range(3):
            did_commit = False
            for _attempt in range(5):
                def _revoke_updates(cur: Any) -> dict[str, Any]:
                    st = self._ensure_state_dict(cur)
                    revoked_map = copy.deepcopy(dict(st.get("revoked_decisions") or {}))
                    if clean_dec and clean_dec not in revoked_map:
                        revoked_map[clean_dec] = {
                            "revoked_at": now_iso,
                            "revoked_by": actor_id,
                            "reason": reason or governance_state,
                            "governance_state": governance_state,
                        }
                    for nrev_id, nrev_entry in newly_revoked_map.items():
                        if nrev_id not in revoked_map:
                            revoked_map[nrev_id] = copy.deepcopy(nrev_entry)
                    revoked_set = set(revoked_map.keys())
                    effective_excluded_set = revoked_set | extra_excluded_decisions
                    applied_map = dict(st.get("applied_decisions") or {})

                    updated_revs = [copy.deepcopy(dict(item)) for item in (st.get("revisions") or [])]
                    active_affected = False
                    prev_active_rev: dict[str, Any] | None = None
                    revoked_rev_ids: set[str] = set()
                    revoked_had_sync_attempt = False
                    revoked_added_tools: set[str] = set()
                    for row in updated_revs:
                        rid = str(row.get("revision_id") or "")
                        binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
                        row_dec = str(binding.get("decision_id") or "").strip()
                        is_target_dec = bool(clean_dec and row_dec == clean_dec)
                        if is_target_dec or (row_dec and row_dec in newly_revoked_map):
                            if row.get("state") != "revoked" and row.get("gateway_sync") is not None:
                                revoked_had_sync_attempt = True
                            for added_t in ((row.get("approved_delta") or {}).get("added_tools") or []):
                                clean_added = str(added_t).strip()
                                if clean_added:
                                    revoked_added_tools.add(clean_added)
                            grants = row.get("active_grants") if isinstance(row.get("active_grants"), Mapping) else {}
                            for grant_t in grants.keys():
                                clean_gt = str(grant_t).strip()
                                if clean_gt:
                                    revoked_added_tools.add(clean_gt)
                            row["state"] = "revoked"
                            row["revoked_at"] = now_iso
                            row["revoked_by"] = actor_id
                            row["revocation_reason"] = (
                                (reason or governance_state)
                                if is_target_dec
                                else str(newly_revoked_map[row_dec].get("reason") or governance_state)
                            )
                            revoked_rev_ids.add(rid)
                            if rid == st.get("pending_revision"):
                                st["pending_revision"] = None
                            if rid == st.get("active_revision"):
                                active_affected = True

                    # Fixed-point transitive invalidation of all pending revisions inheriting a revoked/excluded
                    # decision or descended from an invalidated revision (independent of list order).
                    prop_changed = True
                    while prop_changed:
                        prop_changed = False
                        for row in updated_revs:
                            if row.get("state") != "applied":
                                continue
                            rid = str(row.get("revision_id") or "")
                            binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
                            row_dec = str(binding.get("decision_id") or "").strip()
                            grants = row.get("active_grants") if isinstance(row.get("active_grants"), Mapping) else {}
                            inherits_revoked = any(
                                isinstance(p, Mapping)
                                and str(p.get("governance_decision_id") or "").strip() in effective_excluded_set
                                for p in grants.values()
                            )
                            if inherits_revoked or str(row.get("base_revision_id") or "") in revoked_rev_ids:
                                if row.get("gateway_sync") is not None:
                                    revoked_had_sync_attempt = True
                                for added_t in ((row.get("approved_delta") or {}).get("added_tools") or []):
                                    clean_added = str(added_t).strip()
                                    if clean_added:
                                        revoked_added_tools.add(clean_added)
                                for grant_t in grants.keys():
                                    clean_gt = str(grant_t).strip()
                                    if clean_gt:
                                        revoked_added_tools.add(clean_gt)
                                row["state"] = "superseded"
                                row["revoked_at"] = now_iso
                                row["revoked_by"] = actor_id
                                row["revocation_reason"] = f"inherited_revoked_decision:{clean_dec or 'reconcile'}"
                                revoked_rev_ids.add(rid)
                                if rid == st.get("pending_revision"):
                                    st["pending_revision"] = None
                                if row_dec and applied_map.get(row_dec) == rid:
                                    applied_map.pop(row_dec, None)
                                prop_changed = True

                    for row in updated_revs:
                        rid = str(row.get("revision_id") or "")
                        if rid == st.get("active_revision"):
                            prev_active_rev = row
                            grants = row.get("active_grants") if isinstance(row.get("active_grants"), Mapping) else {}
                            if any(
                                isinstance(p, Mapping)
                                and str(p.get("governance_decision_id") or "").strip() in effective_excluded_set
                                for p in grants.values()
                            ):
                                active_affected = True

                    new_safe_rev: dict[str, Any] | None = None
                    if prev_active_rev is not None:
                        surviving_grants = _active_non_revoked_grants(
                            prev_active_rev,
                            revoked_decisions=effective_excluded_set,
                            now=now_dt,
                        )
                        safe_profile = build_governed_persona_tool_profile(
                            extra_granted_tools=sorted(surviving_grants.keys()),
                            enable_native_search_and_subagent=_native_v3_enabled_for_revision(
                                prev_active_rev, persona_id, cur.model_dump(mode="json"),
                            ),
                        )
                        raw_prev_grants = (
                            dict(prev_active_rev.get("active_grants") or {})
                            if isinstance(prev_active_rev.get("active_grants"), Mapping)
                            else {}
                        )
                        prev_allowed = list(prev_active_rev.get("allowed_tools") or [])
                        prev_rev_stale = (
                            surviving_grants != raw_prev_grants
                            or set(prev_allowed) != set(safe_profile["allow"])
                            or prev_active_rev.get("tool_search") != safe_profile.get("toolSearch")
                        )
                        if active_affected or prev_rev_stale:
                            if prev_rev_stale and prev_active_rev.get("state") == "effective":
                                prev_active_rev["state"] = "superseded"
                                prev_active_rev["revoked_at"] = now_iso
                                prev_active_rev["revoked_by"] = actor_id
                                prev_active_rev["revocation_reason"] = f"superseded_stale_grants_on_resync:{clean_dec or 'reconcile'}"
                            cfg_digest = persona_tool_profile_config_digest(safe_profile)
                            next_num = max(
                                [int(r.get("revision_number") or 0) for r in updated_revs],
                                default=1,
                            ) + 1
                            new_rev_id = f"ptp-{persona_id}-r{next_num}:{cfg_digest[:12]}"
                            prev_removed = {
                                str(t).strip()
                                for t in ((prev_active_rev.get("approved_delta") or {}).get("removed_tools") or [])
                                if str(t).strip()
                            }
                            prev_gs = (
                                prev_active_rev.get("gateway_sync")
                                if isinstance(prev_active_rev.get("gateway_sync"), Mapping)
                                else None
                            )
                            if prev_gs is not None and prev_gs.get("pending_retry") is True:
                                prev_removed.update(
                                    str(t).strip()
                                    for t in (prev_gs.get("must_exclude_tools") or ())
                                    if str(t).strip()
                                )
                            removed = sorted((set(prev_allowed) | prev_removed) - set(safe_profile["allow"]))
                            new_safe_rev = {
                                "revision_id": new_rev_id,
                                "revision_number": next_num,
                                "base_revision_id": prev_active_rev["revision_id"],
                                "state": "effective",
                                "allowed_tools": list(safe_profile["allow"]),
                                "denied_tools": list(safe_profile["deny"]),
                                "exec_policy": dict(safe_profile["exec"]),
                                "tool_search": dict(safe_profile["toolSearch"]) if isinstance(safe_profile.get("toolSearch"), Mapping) else None,
                                "config_digest": cfg_digest,
                                "approved_delta": {
                                    "added_tools": [],
                                    "removed_tools": removed,
                                    "tool_pins": {},
                                },
                                "active_grants": surviving_grants,
                                "grant_binding": None,
                                "snapshot_id": None,
                                "gateway_sync": {
                                    "attempted_at": now_iso,
                                    "verified": False,
                                    "pending_retry": True,
                                    "snapshot_pending": True,
                                    "last_error": "pending_snapshot_and_gateway_sync",
                                    "must_exclude_tools": removed,
                                },
                                "applied_by": actor_id,
                                "applied_at": now_iso,
                                "effective_at": now_iso,
                                "revoked_at": None,
                                "revoked_by": None,
                                "revocation_reason": f"revoked_decision:{clean_dec or 'reconcile'}",
                            }
                            # Supersede any remaining pending revision whose revision_number <= next_num so it
                            # cannot become permanently wedged by revision_downgrade_rejected.
                            for row in updated_revs:
                                if row.get("state") == "applied" and int(row.get("revision_number") or 0) <= next_num:
                                    row_rid = str(row.get("revision_id") or "")
                                    row_b = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
                                    row_dec = str(row_b.get("decision_id") or "").strip()
                                    row["state"] = "superseded"
                                    row["revoked_at"] = now_iso
                                    row["revoked_by"] = actor_id
                                    row["revocation_reason"] = f"superseded_by_safe_rev:{new_rev_id}"
                                    if st.get("pending_revision") == row_rid:
                                        st["pending_revision"] = None
                                    if row_dec and applied_map.get(row_dec) == row_rid:
                                        applied_map.pop(row_dec, None)
                            updated_revs.append(new_safe_rev)
                            st["active_revision"] = new_rev_id
                            st["active_revision_number"] = next_num

                    st["revisions"] = updated_revs
                    st["revoked_decisions"] = revoked_map
                    st["applied_decisions"] = applied_map
                    _prune_bounded_state(st)
                    out_holder["state"] = copy.deepcopy(st)
                    out_holder["new_safe_rev"] = copy.deepcopy(new_safe_rev)
                    out_holder["active_rev"] = copy.deepcopy(_find_revision(st, st.get("active_revision")))
                    out_holder["revoked_had_sync_attempt"] = bool(
                        out_holder.get("revoked_had_sync_attempt") or revoked_had_sync_attempt
                    )
                    out_holder["revoked_added_tools"] = sorted(
                        set(out_holder.get("revoked_added_tools") or ()) | revoked_added_tools
                    )
                    return {
                        PROFILE_STATE_KEY: st,
                        "profile_revision": st["active_revision"],
                    }

                try:
                    committed, _ = self.personas.try_metadata_cas(
                        persona_id,
                        guard=lambda _cur: True,
                        metadata_updates=_revoke_updates,
                        actor_id=actor_id,
                    )
                except PersonaConcurrentUpdate:
                    continue
                if committed:
                    did_commit = True
                    break

            if not did_commit:
                raise ToolProfileRevisionError(
                    "concurrent_profile_update",
                    409,
                    "Revocation failed to commit CAS update to Persona owner",
                )

            cur_active_check = out_holder.get("active_rev") or {}
            cur_grants_check = (
                cur_active_check.get("active_grants")
                if isinstance(cur_active_check, Mapping) and isinstance(cur_active_check.get("active_grants"), Mapping)
                else {}
            )
            unchecked_grants = {
                t: p
                for t, p in cur_grants_check.items()
                if isinstance(p, Mapping)
                and str(p.get("governance_decision_id") or "").strip()
                and str(p.get("governance_decision_id") or "").strip() not in checked_decisions
            }
            if not unchecked_grants:
                break
            cur_rev_set = set((out_holder.get("state") or {}).get("revoked_decisions") or {})
            if clean_dec:
                cur_rev_set.add(clean_dec)
            more_verified, more_revoked, more_excluded, more_unverifiable = self._verify_surviving_grants_live(
                persona_id=persona_id,
                tenant_id=tenant_id,
                grants=unchecked_grants,
                revoked_decisions=cur_rev_set,
                now_dt=now_dt,
                now_iso=now_iso,
                actor_id=actor_id,
                state=out_holder.get("state"),
            )
            checked_decisions.update(
                str(p.get("governance_decision_id") or "").strip()
                for p in unchecked_grants.values()
                if isinstance(p, Mapping) and str(p.get("governance_decision_id") or "").strip()
            )
            newly_revoked_map.update(more_revoked)
            for udec in more_unverifiable:
                if udec not in unverifiable_decisions:
                    unverifiable_decisions.append(udec)
            live_verified_decs.update(
                str(p.get("governance_decision_id") or "").strip()
                for p in more_verified.values()
                if isinstance(p, Mapping) and str(p.get("governance_decision_id") or "").strip()
            )
            all_unverifiable_decs.update(more_unverifiable)
            all_excluded_decs.update(more_revoked.keys())
            all_excluded_decs.update(more_excluded)
            live_verified_decs -= (all_unverifiable_decs | all_excluded_decs)
            if not more_revoked and not (more_excluded - extra_excluded_decisions):
                break
            extra_excluded_decisions.update(more_excluded)

        latest_persona = self.personas.get(persona_id)
        latest_st = self._ensure_state_dict(latest_persona)
        st = out_holder.get("state") or latest_st
        new_safe_rev = out_holder.get("new_safe_rev")
        cur_active_rev = out_holder.get("active_rev") or _find_revision(st, st.get("active_revision"))
        snapshot_id_out: str | None = None
        snapshot_err = ""
        snap_attempted = False
        snap_stale_active = False
        gateway_status = "not_needed"
        sync_target_rev: dict[str, Any] | None = None

        needs_force_sync = bool(force_gateway_reconcile or out_holder.get("revoked_had_sync_attempt"))
        cur_gs: Mapping[str, Any] | None = None
        if new_safe_rev is not None:
            snap_attempted = True
            try:
                snapshot = self._issue_capability_snapshot_impl(
                    persona=latest_persona,
                    tenant_id=tenant_id,
                    revision=new_safe_rev,
                    revoked_decisions=set((st.get("revoked_decisions") or {}).keys()),
                    actor_id=actor_id,
                )
                snapshot_id_out = str(snapshot["snapshot_id"])
                snap_attached = self._attach_revision_sync_cas(
                    persona_id,
                    new_safe_rev["revision_id"],
                    snapshot_id=snapshot_id_out,
                    actor_id=actor_id,
                    require_active=True,
                )
                if not snap_attached:
                    snap_stale_active = True
                    snapshot_id_out = None
            except _StaleActiveRevisionSnapshotError:
                snap_stale_active = True
                snapshot_id_out = None
            except Exception as exc:
                snapshot_err = f"{type(exc).__name__}:{exc}"
                snapshot_id_out = None
            sync_target_rev = new_safe_rev
        else:
            cur_gs = (
                cur_active_rev.get("gateway_sync")
                if isinstance(cur_active_rev, Mapping) and isinstance(cur_active_rev.get("gateway_sync"), Mapping)
                else None
            )
            cur_snap_missing = bool(
                cur_active_rev is not None
                and not str(cur_active_rev.get("snapshot_id") or "").strip()
                and (
                    int(cur_active_rev.get("revision_number") or 0) > 1
                    or str(cur_active_rev.get("revocation_reason") or "").startswith(("revoked_decision:", "rollback:"))
                    or (cur_gs is not None and cur_gs.get("snapshot_pending") is True)
                )
            )
            cur_snap_drifted = bool(
                cur_active_rev is not None
                and not self._capability_snapshot_matches_revision(
                    persona_id=persona_id,
                    revision=cur_active_rev,
                )
            )
            cur_snap_needs_issue = bool(
                cur_active_rev is not None
                and (
                    cur_snap_missing
                    or cur_snap_drifted
                    or (cur_gs is not None and cur_gs.get("snapshot_pending") is True)
                )
            )
            if (
                cur_active_rev is not None
                and not needs_force_sync
                and not cur_snap_needs_issue
                and _is_revision_gateway_verified(cur_active_rev)
            ):
                snapshot_id_out = cur_active_rev.get("snapshot_id")
                gateway_status = "synced"
            elif cur_active_rev is not None and (
                needs_force_sync
                or cur_snap_needs_issue
                or (cur_gs is not None and (cur_gs.get("pending_retry") is True or cur_gs.get("snapshot_pending") is True))
                or str(cur_active_rev.get("revocation_reason") or "").startswith(("revoked_decision:", "rollback:"))
            ):
                existing_snap = str(cur_active_rev.get("snapshot_id") or "").strip()
                if existing_snap and not cur_snap_drifted and not (cur_gs is not None and cur_gs.get("snapshot_pending") is True):
                    snapshot_id_out = existing_snap
                elif cur_snap_needs_issue:
                    snap_attempted = True
                    snap_override = self._allocate_reconcile_snapshot_id(
                        persona_id=persona_id,
                        revision_id=str(cur_active_rev["revision_id"]),
                        existing_snapshot_id=existing_snap or None,
                    )
                    try:
                        snapshot = self._issue_capability_snapshot_impl(
                            persona=latest_persona,
                            tenant_id=tenant_id,
                            revision=cur_active_rev,
                            revoked_decisions=set((st.get("revoked_decisions") or {}).keys()),
                            actor_id=actor_id,
                            snapshot_id_override=snap_override,
                        )
                        snapshot_id_out = str(snapshot["snapshot_id"])
                        snap_attached = self._attach_revision_sync_cas(
                            persona_id,
                            cur_active_rev["revision_id"],
                            snapshot_id=snapshot_id_out,
                            actor_id=actor_id,
                            require_active=True,
                        )
                        if not snap_attached:
                            snap_stale_active = True
                            snapshot_id_out = None
                    except _StaleActiveRevisionSnapshotError:
                        snap_stale_active = True
                        snapshot_id_out = None
                    except Exception as exc:
                        snapshot_err = f"{type(exc).__name__}:{exc}"
                        snapshot_id_out = None
                else:
                    snapshot_id_out = None
                sync_target_rev = dict(cur_active_rev)
            else:
                snapshot_id_out = cur_active_rev.get("snapshot_id") if isinstance(cur_active_rev, Mapping) else None
                gateway_status = "not_needed"

        if sync_target_rev is not None:
            fresh_persona = self.personas.get(persona_id)
            fresh_st = self._ensure_state_dict(fresh_persona)
            target_grants = (
                sync_target_rev.get("active_grants")
                if isinstance(sync_target_rev.get("active_grants"), Mapping)
                else {}
            )
            target_gs = (
                sync_target_rev.get("gateway_sync")
                if isinstance(sync_target_rev.get("gateway_sync"), Mapping)
                else {}
            )
            target_allowed_set = {
                str(t).strip() for t in (sync_target_rev.get("allowed_tools") or []) if str(t).strip()
            }
            raw_rev_removed: set[str] = set()
            for src in (
                (sync_target_rev.get("approved_delta") or {}).get("removed_tools") or (),
                target_gs.get("must_exclude_tools") or (),
                extra_exclude_tools or (),
                out_holder.get("revoked_added_tools") or (),
            ):
                for item in src:
                    clean_t = str(item).strip()
                    if clean_t and clean_t not in target_allowed_set:
                        raw_rev_removed.add(clean_t)
            rev_removed = sorted(raw_rev_removed)
            stale_exclude_tools = sorted(
                set(rev_removed) | {str(t).strip() for t in target_grants.keys() if str(t).strip()}
            )
            allow_downgrade = bool(
                needs_force_sync
                or bool(snapshot_err)
                or (
                    isinstance(cur_gs, Mapping)
                    and (cur_gs.get("pending_retry") is True or cur_gs.get("snapshot_pending") is True)
                )
            )
            target_has_unverifiable = any(
                isinstance(pin, Mapping)
                and str(pin.get("governance_decision_id") or "").strip() in set(unverifiable_decisions)
                for pin in target_grants.values()
            )
            pre_reverify_revoked = False
            if (
                str(fresh_st.get("active_revision") or "") == str(sync_target_rev["revision_id"])
                and not target_has_unverifiable
                and target_grants
            ):
                pre_verified, pre_nrev, pre_excl, pre_unv = self._verify_surviving_grants_live(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    grants=target_grants,
                    revoked_decisions=set((fresh_st.get("revoked_decisions") or {}).keys()),
                    now_dt=self.now(),
                    now_iso=_utc_now(self.now),
                    actor_id=actor_id,
                    state=fresh_st,
                )
                live_verified_decs.update(
                    str(p.get("governance_decision_id") or "").strip()
                    for p in pre_verified.values()
                    if isinstance(p, Mapping) and str(p.get("governance_decision_id") or "").strip()
                )
                all_unverifiable_decs.update(pre_unv)
                all_excluded_decs.update(pre_nrev.keys())
                all_excluded_decs.update(pre_excl)
                live_verified_decs -= (all_unverifiable_decs | all_excluded_decs)
                if pre_nrev or pre_excl:
                    pre_reverify_revoked = True
                    if _reverify_depth < 2:
                        return self._mark_decision_revoked_local(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            decision_id=decision_id,
                            request_id=request_id,
                            actor_id=actor_id,
                            reason=reason or governance_state,
                            governance_state=governance_state,
                            force_gateway_reconcile=True,
                            extra_exclude_tools=stale_exclude_tools,
                            _reverify_depth=_reverify_depth + 1,
                        )
                    target_has_unverifiable = True
                elif pre_unv:
                    target_has_unverifiable = True

            if str(fresh_st.get("active_revision") or "") != str(sync_target_rev["revision_id"]):
                if snap_attempted:
                    self._reconcile_capability_snapshot_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                        extra_exclude_tools=stale_exclude_tools,
                    )
                st = self._ensure_state_dict(self.personas.get(persona_id))
                latest_act = _find_revision(st, st.get("active_revision"))
                snapshot_id_out = latest_act.get("snapshot_id") if isinstance(latest_act, Mapping) else None
                gateway_status = "deferred_owner_already_revoked"
            else:
                if snap_stale_active and not snapshot_err:
                    snapshot_err = "snapshot_attach_cas_failed"
                    snapshot_id_out = None
                if pre_reverify_revoked or target_has_unverifiable:
                    q_ok, q_rev, q_excluded, q_err = False, None, [], ""
                    if self._gateway_syncer is not None:
                        quarantine_verified_grants = {
                            t: p
                            for t, p in target_grants.items()
                            if isinstance(p, Mapping)
                            and str(p.get("governance_decision_id") or "").strip() in live_verified_decs
                            and str(p.get("governance_decision_id") or "").strip()
                            not in (all_unverifiable_decs | all_excluded_decs)
                        }
                        q_ok, q_rev, q_excluded, q_err = self._sync_quarantined_verified_subset_to_gateway(
                            persona=fresh_persona,
                            tenant_id=tenant_id,
                            active_revision=sync_target_rev,
                            verified_grants=quarantine_verified_grants,
                            unverifiable_decisions=sorted(all_unverifiable_decs),
                            rev_removed=rev_removed,
                            extra_exclude_tools=extra_exclude_tools,
                        )
                    base_err = (
                        "surviving_grant_revoked_during_reverify"
                        if pre_reverify_revoked
                        else "surviving_grant_governance_verification_unavailable"
                    )
                    attached_unv = self._attach_revision_sync_cas(
                        persona_id,
                        sync_target_rev["revision_id"],
                        gateway_sync={
                            "attempted_at": _utc_now(self.now),
                            "verified": False,
                            "pending_retry": True,
                            "snapshot_pending": bool(snapshot_err),
                            "quarantine_synced": q_ok,
                            "quarantine_revision": q_rev,
                            "quarantine_excluded_tools": q_excluded,
                            "unverifiable_decisions": sorted(all_unverifiable_decs),
                            "last_error": (
                                base_err
                                if (q_ok or self._gateway_syncer is None)
                                else f"{base_err};quarantine:{q_err}"
                            )[:180],
                            "must_exclude_tools": rev_removed,
                        },
                        actor_id=actor_id,
                        require_active=True,
                        allow_downgrade_verified=True,
                    )
                    if not attached_unv:
                        self._reconcile_capability_snapshot_to_owner_active(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            actor_id=actor_id,
                            extra_exclude_tools=stale_exclude_tools,
                        )
                        st = self._ensure_state_dict(self.personas.get(persona_id))
                        latest_act = _find_revision(st, st.get("active_revision"))
                        snapshot_id_out = latest_act.get("snapshot_id") if isinstance(latest_act, Mapping) else None
                    gateway_status = "deferred_owner_already_revoked"
                elif self._gateway_syncer is not None:
                    safe_profile = {
                        "allow": list(sync_target_rev["allowed_tools"]),
                        "deny": list(sync_target_rev["denied_tools"]),
                        "exec": dict(sync_target_rev["exec_policy"]),
                        **(
                            {"toolSearch": dict(sync_target_rev["tool_search"])}
                            if isinstance(sync_target_rev.get("tool_search"), Mapping)
                            else {}
                        ),
                    }
                    err_msg = ""
                    sync_receipt: Any = None
                    try:
                        sync_receipt = self._invoke_gateway_syncer(
                            fresh_persona.model_dump(mode="json"),
                            tool_profile=safe_profile,
                            expected_revision=sync_target_rev["revision_id"],
                            tenant_id=tenant_id,
                            tool_grants=target_grants,
                            must_exclude_tools=rev_removed or None,
                        )
                    except Exception as exc:
                        err_msg = f"{type(exc).__name__}:{exc}"

                    readback_ok = False
                    if not err_msg:
                        if (
                            isinstance(sync_receipt, Mapping)
                            and sync_receipt.get("verified") is True
                            and str(sync_receipt.get("profile_revision") or "") == str(sync_target_rev["revision_id"])
                            and str(sync_receipt.get("config_digest") or "") == str(sync_target_rev.get("config_digest") or "")
                        ):
                            readback_ok = True
                            receipt_tools = sync_receipt.get("allowed_tools")
                            if isinstance(receipt_tools, list):
                                readback_ok = readback_ok and (
                                    set(receipt_tools) == set(sync_target_rev["allowed_tools"])
                                    and not any(t in receipt_tools for t in rev_removed)
                                )
                            receipt_grants = sync_receipt.get("pantheon_tool_grants")
                            if isinstance(receipt_grants, Mapping):
                                readback_ok = readback_ok and (
                                    set(receipt_grants.keys()) == set(target_grants.keys())
                                    and not any(t in receipt_grants for t in rev_removed)
                                )
                        if not readback_ok:
                            err_msg = "gateway_readback_mismatch"

                    attached = False
                    if readback_ok:
                        post_reverify_unv = False
                        post_verified: dict[str, dict[str, Any]] = {}
                        post_persona = fresh_persona
                        if target_grants:
                            post_persona = self.personas.get(persona_id)
                            post_st = self._ensure_state_dict(post_persona)
                            post_verified, post_nrev, post_excl, post_unv = self._verify_surviving_grants_live(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                grants=target_grants,
                                revoked_decisions=set((post_st.get("revoked_decisions") or {}).keys()),
                                now_dt=self.now(),
                                now_iso=_utc_now(self.now),
                                actor_id=actor_id,
                                state=post_st,
                            )
                            live_verified_decs.update(
                                str(p.get("governance_decision_id") or "").strip()
                                for p in post_verified.values()
                                if isinstance(p, Mapping) and str(p.get("governance_decision_id") or "").strip()
                            )
                            all_unverifiable_decs.update(post_unv)
                            all_excluded_decs.update(post_nrev.keys())
                            all_excluded_decs.update(post_excl)
                            live_verified_decs -= (all_unverifiable_decs | all_excluded_decs)
                            if post_nrev or post_excl:
                                if _reverify_depth < 2:
                                    return self._mark_decision_revoked_local(
                                        persona_id=persona_id,
                                        tenant_id=tenant_id,
                                        decision_id=decision_id,
                                        request_id=request_id,
                                        actor_id=actor_id,
                                        reason=reason or governance_state,
                                        governance_state=governance_state,
                                        force_gateway_reconcile=True,
                                        extra_exclude_tools=stale_exclude_tools,
                                        _reverify_depth=_reverify_depth + 1,
                                    )
                                post_reverify_unv = True
                            elif post_unv:
                                post_reverify_unv = True

                        if post_reverify_unv:
                            quarantine_post_grants = {
                                t: p
                                for t, p in post_verified.items()
                                if isinstance(p, Mapping)
                                and str(p.get("governance_decision_id") or "").strip() in live_verified_decs
                                and str(p.get("governance_decision_id") or "").strip()
                                not in (all_unverifiable_decs | all_excluded_decs)
                            }
                            q_ok, q_rev, q_excluded, q_err = self._sync_quarantined_verified_subset_to_gateway(
                                persona=post_persona,
                                tenant_id=tenant_id,
                                active_revision=sync_target_rev,
                                verified_grants=quarantine_post_grants,
                                unverifiable_decisions=sorted(all_unverifiable_decs),
                                rev_removed=rev_removed,
                                extra_exclude_tools=extra_exclude_tools,
                            )
                            attached = self._attach_revision_sync_cas(
                                persona_id,
                                sync_target_rev["revision_id"],
                                gateway_sync={
                                    "attempted_at": _utc_now(self.now),
                                    "verified": False,
                                    "pending_retry": True,
                                    "snapshot_pending": bool(snapshot_err),
                                    "quarantine_synced": q_ok,
                                    "quarantine_revision": q_rev,
                                    "quarantine_excluded_tools": q_excluded,
                                    "unverifiable_decisions": sorted(all_unverifiable_decs),
                                    "last_error": (
                                        "post_sync_governance_verification_unavailable"
                                        if q_ok
                                        else f"post_sync_governance_verification_unavailable;quarantine:{q_err}"
                                    )[:180],
                                    "must_exclude_tools": rev_removed,
                                },
                                actor_id=actor_id,
                                require_active=True,
                                allow_downgrade_verified=True,
                            )
                            gateway_status = "deferred_owner_already_revoked"
                        elif snapshot_err:
                            attached = self._attach_revision_sync_cas(
                                persona_id,
                                sync_target_rev["revision_id"],
                                gateway_sync={
                                    "attempted_at": _utc_now(self.now),
                                    "verified": False,
                                    "pending_retry": True,
                                    "snapshot_pending": True,
                                    "gateway_applied": True,
                                    "last_error": f"snapshot_upsert_failed:{snapshot_err}"[:180],
                                    "must_exclude_tools": rev_removed,
                                },
                                actor_id=actor_id,
                                require_active=True,
                                allow_downgrade_verified=True,
                            )
                            gateway_status = "deferred_owner_already_revoked"
                        else:
                            cur_check_p = self.personas.get(persona_id)
                            cur_check_st = self._ensure_state_dict(cur_check_p)
                            cur_check_rev = _find_revision(cur_check_st, sync_target_rev["revision_id"]) or sync_target_rev
                            snap_ok = (
                                str(cur_check_st.get("active_revision") or "") == str(sync_target_rev["revision_id"])
                                and self._capability_snapshot_matches_revision(
                                    persona_id=persona_id,
                                    revision=cur_check_rev,
                                )
                            )
                            snap_reconcile_err = ""
                            if not snap_ok and str(cur_check_st.get("active_revision") or "") == str(sync_target_rev["revision_id"]):
                                snap_ok, repaired_sid, snap_reconcile_err = self._reconcile_capability_snapshot_to_owner_active(
                                    persona_id=persona_id,
                                    tenant_id=tenant_id,
                                    actor_id=actor_id,
                                    extra_exclude_tools=stale_exclude_tools,
                                )
                                if snap_ok and repaired_sid:
                                    snapshot_id_out = repaired_sid
                            if not snap_ok and str(cur_check_st.get("active_revision") or "") == str(sync_target_rev["revision_id"]):
                                attached = self._attach_revision_sync_cas(
                                    persona_id,
                                    sync_target_rev["revision_id"],
                                    gateway_sync={
                                        "attempted_at": _utc_now(self.now),
                                        "verified": False,
                                        "pending_retry": True,
                                        "snapshot_pending": True,
                                        "gateway_applied": True,
                                        "last_error": f"snapshot_upsert_failed:{snap_reconcile_err or 'snapshot_mismatch'}"[:180],
                                        "must_exclude_tools": rev_removed,
                                    },
                                    actor_id=actor_id,
                                    require_active=True,
                                    allow_downgrade_verified=True,
                                )
                                gateway_status = "deferred_owner_already_revoked"
                            else:
                                attached = self._attach_revision_sync_cas(
                                    persona_id,
                                    sync_target_rev["revision_id"],
                                    gateway_sync={
                                        "synced_at": _utc_now(self.now),
                                        "verified": True,
                                        "pending_retry": False,
                                        "snapshot_pending": False,
                                        "config_digest": str(sync_receipt["config_digest"]),
                                        "verified_revision": str(sync_receipt["profile_revision"]),
                                        "verified_tools": list(sync_receipt.get("allowed_tools") or sync_target_rev["allowed_tools"]),
                                        "excluded_tools_verified": list(sync_receipt.get("excluded_tools_verified") or rev_removed),
                                    },
                                    actor_id=actor_id,
                                    require_active=True,
                                    allow_downgrade_verified=True,
                                )
                                if attached:
                                    gateway_status = "synced"
                    else:
                        attached = self._attach_revision_sync_cas(
                            persona_id,
                            sync_target_rev["revision_id"],
                            gateway_sync={
                                "attempted_at": _utc_now(self.now),
                                "verified": False,
                                "pending_retry": True,
                                "snapshot_pending": bool(snapshot_err),
                                "last_error": (
                                    f"snapshot_upsert_failed:{snapshot_err};gateway:{err_msg}"
                                    if snapshot_err
                                    else err_msg
                                )[:180],
                                "must_exclude_tools": rev_removed,
                            },
                            actor_id=actor_id,
                            require_active=True,
                            allow_downgrade_verified=True,
                        )
                        gateway_status = "deferred_owner_already_revoked"

                    if not attached:
                        self._reconcile_capability_snapshot_to_owner_active(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            actor_id=actor_id,
                            extra_exclude_tools=stale_exclude_tools,
                        )
                        self._reconcile_gateway_to_owner_active(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            fallback_persona=None,
                            fallback_state=None,
                            actor_id=actor_id,
                            extra_exclude_tools=stale_exclude_tools,
                            _allow_converge=False,
                        )
                        st = self._ensure_state_dict(self.personas.get(persona_id))
                        latest_act = _find_revision(st, st.get("active_revision"))
                        snapshot_id_out = latest_act.get("snapshot_id") if isinstance(latest_act, Mapping) else None
                        gateway_status = "deferred_owner_already_revoked"
                else:
                    if snapshot_err:
                        attached_no_gw = self._attach_revision_sync_cas(
                            persona_id,
                            sync_target_rev["revision_id"],
                            gateway_sync={
                                "attempted_at": _utc_now(self.now),
                                "verified": False,
                                "pending_retry": True,
                                "snapshot_pending": True,
                                "last_error": f"snapshot_upsert_failed:{snapshot_err}"[:180],
                                "must_exclude_tools": rev_removed,
                            },
                            actor_id=actor_id,
                            require_active=True,
                            allow_downgrade_verified=True,
                        )
                        gateway_status = "deferred_owner_already_revoked"
                    else:
                        attached_no_gw = self._attach_revision_sync_cas(
                            persona_id,
                            sync_target_rev["revision_id"],
                            gateway_sync={
                                "attempted_at": _utc_now(self.now),
                                "verified": False,
                                "pending_retry": False,
                                "snapshot_pending": False,
                                "last_error": "gateway_syncer_unconfigured",
                                "must_exclude_tools": rev_removed,
                            },
                            actor_id=actor_id,
                            require_active=True,
                            allow_downgrade_verified=True,
                        )
                        gateway_status = "unconfigured_owner_already_revoked"
                    if not attached_no_gw:
                        self._reconcile_capability_snapshot_to_owner_active(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            actor_id=actor_id,
                            extra_exclude_tools=stale_exclude_tools,
                        )
                        st = self._ensure_state_dict(self.personas.get(persona_id))
                        latest_act = _find_revision(st, st.get("active_revision"))
                        snapshot_id_out = latest_act.get("snapshot_id") if isinstance(latest_act, Mapping) else None
                        gateway_status = "deferred_owner_already_revoked"

        if request_id:
            req_target_status = (
                "expired"
                if str(governance_state or "").strip().lower() in {"expired", "approval_expired"}
                else "revoked"
            )
            req_summary = (
                "Capability grant approval expired before activation; removed from active Persona profile."
                if req_target_status == "expired"
                else "Capability grant revoked; removed from active Persona profile."
            )
            try:
                self._record_request_apply_transition_if_non_terminal(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    request_id=request_id,
                    status=req_target_status,
                    actor_id=actor_id,
                    profile_changed=False,
                    governance_decision_state=governance_state,
                    persona_summary=req_summary,
                )
            except Exception:
                pass
        self._reconcile_revoked_p1_requests(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=st,
            actor_id=actor_id,
            newly_revoked_map=newly_revoked_map,
            skip_request_id=request_id,
        )

        return {
            "status": "revoked",
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "decision_id": decision_id,
            "governance_state": governance_state,
            "active_revision": st["active_revision"],
            "pending_revision": st.get("pending_revision"),
            "snapshot_id": snapshot_id_out,
            "snapshot_sync_status": "synced" if snapshot_id_out else ("pending_retry" if snapshot_err else "not_needed"),
            "snapshot_error": snapshot_err[:180] or None,
            "gateway_sync_status": gateway_status,
            "revoked_decisions": sorted((st.get("revoked_decisions") or {}).keys()),
        }

    def _attach_revision_sync_cas(
        self,
        persona_id: str,
        revision_id: str,
        *,
        snapshot_id: str | None = None,
        gateway_sync: Mapping[str, Any] | None = None,
        actor_id: str,
        require_active: bool = False,
        allow_downgrade_verified: bool = False,
    ) -> bool:
        from services.persona.write_owner import PersonaConcurrentUpdate

        for _ in range(5):
            def _guard(cur: Any) -> bool:
                if not require_active:
                    return True
                st = self._ensure_state_dict(cur)
                return str(st.get("active_revision") or "") == revision_id

            def _upd(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                for row in st.get("revisions") or []:
                    if isinstance(row, dict) and row.get("revision_id") == revision_id:
                        if snapshot_id is not None:
                            row["snapshot_id"] = snapshot_id
                        if gateway_sync is not None:
                            incoming_verified = (
                                gateway_sync.get("verified") is True
                                and gateway_sync.get("pending_retry") is not True
                            )
                            if incoming_verified or allow_downgrade_verified or not _is_revision_gateway_verified(row):
                                row["gateway_sync"] = dict(gateway_sync)
                return {PROFILE_STATE_KEY: st}

            try:
                ok, _ = self.personas.try_metadata_cas(
                    persona_id, guard=_guard, metadata_updates=_upd, actor_id=actor_id
                )
                if ok:
                    return True
                if require_active:
                    cur = self.personas.get(persona_id)
                    if str(self._ensure_state_dict(cur).get("active_revision") or "") != revision_id:
                        return False
            except PersonaConcurrentUpdate:
                continue
        return False

    def _attach_snapshot_id_cas(self, persona_id: str, revision_id: str, snapshot_id: str, actor_id: str) -> None:
        self._attach_revision_sync_cas(persona_id, revision_id, snapshot_id=snapshot_id, actor_id=actor_id)

    def reconcile_revocation(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        decision_id: str,
        actor_id: str,
        reason: str = "",
        emergency_revoke: bool = False,
        policy_sla_seconds: float = 60.0,
        last_allowed_at: str | None = None,
        first_denied_at: str | None = None,
    ) -> dict[str, Any]:
        """Step 5: Read Governance canonical revocation/expiry and enforce immediate owner+snapshot+gateway revoke."""
        from services.governance.write_authority import is_authorized_to_decide

        persona = self._require_ordinary_active_persona(persona_id, tenant_id)
        state = self._ensure_state_dict(persona)
        target_decision_id = decision_id
        revoke_decision_id: str | None = None

        governance_state = "emergency_revoked"
        governance_revoked_at: str | None = None
        if not emergency_revoke:
            evidence = self._read_governance_decision(decision_id)
            if evidence.tenant_id != tenant_id or evidence.persona_id != persona_id:
                raise ToolProfileRevisionError("decision_scope_mismatch", 404)
            if evidence.decision_state in {"proposed", "under_review"}:
                raise ToolProfileRevisionError(
                    "approval_not_decided",
                    409,
                    f"Governance decision {decision_id!r} is in state {evidence.decision_state}",
                )
            if evidence.decision == "rejected":
                raise ToolProfileRevisionError(
                    "approval_rejected",
                    422,
                    f"Governance decision {decision_id!r} was rejected",
                )
            now_dt = self.now()
            exp_dt = _parse_iso_aware(evidence.expires_at)
            ev_meta = getattr(evidence, "metadata", None)
            grant_scope = approval_targets.grant_scope_of(ev_meta if isinstance(ev_meta, Mapping) else None)
            if (
                grant_scope is not None
                and str(grant_scope.get("decision_kind") or "").strip() == "tool_revoke"
                and evidence.decision == "approved"
                and evidence.decision_state == "decided"
                and not evidence.revoked_at
                and not evidence.superseded_by
            ):
                if evidence.conditions:
                    raise ToolProfileRevisionError(
                        "approval_conditions_unsatisfied",
                        422,
                        "Governance tool_revoke decision carries unsatisfied conditions",
                    )
                if (
                    not evidence.actor_id
                    or not evidence.actor_role
                    or not evidence.decided_at
                    or not evidence.recorded_at
                    or evidence.authority_status != "authoritative"
                    or not evidence.controller_record_ref
                    or not is_authorized_to_decide(evidence.actor_role, getattr(evidence, "risk_level", ""))
                ):
                    raise ToolProfileRevisionError(
                        "approval_verification_failed",
                        422,
                        "Governance tool_revoke decision lacks authoritative decider provenance",
                    )
                if evidence.expires_at is not None and (exp_dt is None or exp_dt <= now_dt):
                    raise ToolProfileRevisionError(
                        "approval_expired",
                        409,
                        "Governance tool_revoke decision is expired or has malformed expiry",
                    )
                scope_errs = approval_targets.grant_scope_errors(
                    grant_scope,
                    subject=approval_targets.subject_of(ev_meta if isinstance(ev_meta, Mapping) else None),
                    tenant_id=tenant_id,
                    persona_id=persona_id,
                )
                ev_errs = approval_targets.evidence_errors(
                    evidence.target_type,
                    ev_meta,
                    getattr(evidence, "owner_user_id", None),
                    getattr(evidence, "risk_level", None),
                    evidence.expires_at,
                    now_dt,
                )
                if scope_errs or ev_errs:
                    raise ToolProfileRevisionError(
                        "approval_verification_failed",
                        422,
                        "; ".join([*scope_errs, *ev_errs]),
                    )
                resolved_target = str(grant_scope.get("target_decision_id") or "").strip()
                if not resolved_target:
                    raise ToolProfileRevisionError(
                        "grant_scope_invalid",
                        422,
                        "grant_scope.target_decision_id is required for tool_revoke",
                    )
                target_decision_id = resolved_target
                revoke_decision_id = decision_id
                governance_state = "tool_revoke_approved"
                governance_revoked_at = str(evidence.decided_at or "") or None
            elif evidence.decision_state == "revoked" or evidence.revoked_at:
                governance_state = "revoked"
                governance_revoked_at = str(evidence.revoked_at or "") or None
            elif evidence.decision_state == "superseded" or evidence.superseded_by:
                governance_state = "superseded"
            elif exp_dt is None or exp_dt <= now_dt:
                governance_state = "expired"
            else:
                raise ToolProfileRevisionError(
                    "decision_still_active_in_governance",
                    409,
                    "Governance decision is still active; revoke in Governance first or pass emergency_revoke=true",
                )

        request_id: str | None = None
        for rev in state.get("revisions") or []:
            if isinstance(rev, Mapping):
                binding = rev.get("grant_binding") if isinstance(rev.get("grant_binding"), Mapping) else {}
                if str(binding.get("decision_id") or "") == target_decision_id:
                    request_id = str(binding.get("request_id") or "") or None
                    break

        res = self._mark_decision_revoked_local(
            persona_id=persona_id,
            tenant_id=tenant_id,
            decision_id=target_decision_id,
            request_id=request_id,
            actor_id=actor_id,
            reason=reason or governance_state,
            governance_state=governance_state,
        )
        if revoke_decision_id is not None:
            res["revoke_decision_id"] = revoke_decision_id
        effective_dt = self.now()
        effective_iso = effective_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        revoked_origin_iso = governance_revoked_at or effective_iso
        revoked_origin_dt = _parse_iso_aware(revoked_origin_iso) or effective_dt
        first_denied_dt = _parse_iso_aware(first_denied_at) if first_denied_at else None
        end_dt = first_denied_dt if (first_denied_dt is not None and first_denied_dt >= revoked_origin_dt) else effective_dt
        propagation_latency_ms = max(0, int(round((end_dt - revoked_origin_dt).total_seconds() * 1000.0)))
        sla_sec = max(1.0, float(policy_sla_seconds))
        sla_breached = propagation_latency_ms > int(round(sla_sec * 1000.0))
        sla_alert = (
            {
                "alert_code": "tool_revocation_sla_breached",
                "severity": "high",
                "persona_id": persona_id,
                "tenant_id": tenant_id,
                "decision_id": decision_id,
                "propagation_latency_ms": propagation_latency_ms,
                "policy_sla_seconds": sla_sec,
            }
            if sla_breached
            else None
        )
        res["revocation_timing"] = {
            "revoked_at": revoked_origin_iso,
            "effective_at": effective_iso,
            "last_allowed_at": last_allowed_at,
            "first_denied_at": first_denied_at,
            "propagation_latency_ms": propagation_latency_ms,
            "policy_sla_seconds": sla_sec,
            "sla_breached": sla_breached,
            "sla_alert": sla_alert,
        }
        return res

    def rollback_to_safe_revision(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        target_revision_id: str,
        reason: str,
        actor_id: str,
        freeze_new_grants: bool = True,
    ) -> dict[str, Any]:
        """Rollback to a safe earlier revision, freeze new grants, and never resurrect revoked grants."""
        from services.persona.write_owner import PersonaConcurrentUpdate

        persona = self._require_ordinary_active_persona(persona_id, tenant_id)
        now_dt = self.now()
        now_iso = _utc_now(self.now)
        initial_state = self._ensure_state_dict(persona)
        initial_target = _find_revision(initial_state, target_revision_id)
        if initial_target is None:
            raise ToolProfileRevisionError("target_revision_not_found", 404)
        if initial_target.get("state") == "applied" or not str(initial_target.get("effective_at") or "").strip():
            raise ToolProfileRevisionError(
                "rollback_target_never_effective",
                409,
                f"Revision {target_revision_id} was never effective and cannot be promoted via rollback",
            )
        initial_target_num = int(initial_target.get("revision_number") or 0)
        initial_target_grants = (
            initial_target.get("active_grants")
            if isinstance(initial_target.get("active_grants"), Mapping)
            else {}
        )
        initial_target_grant_decisions = _extract_grant_decision_ids(initial_target_grants)
        rollback_excluded_set = set((initial_state.get("revoked_decisions") or {}).keys())
        for row in initial_state.get("revisions") or []:
            if not isinstance(row, Mapping):
                continue
            rnum = int(row.get("revision_number") or 0)
            rstate = str(row.get("state") or "")
            if rnum > initial_target_num and (
                rstate in {"applied", "effective"}
                or (rstate == "superseded" and _revision_was_effective(row))
            ):
                binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
                bid = str(binding.get("decision_id") or "").strip()
                if bid and bid not in initial_target_grant_decisions:
                    rollback_excluded_set.add(bid)
                rollback_excluded_set.update(
                    _extract_grant_decision_ids(row.get("active_grants")) - initial_target_grant_decisions
                )
        initial_active_rev = _find_revision(initial_state, initial_state.get("active_revision"))
        if initial_active_rev is not None:
            rollback_excluded_set.update(
                _extract_grant_decision_ids(initial_active_rev.get("active_grants")) - initial_target_grant_decisions
            )
        _, newly_revoked_map, extra_excluded_decisions, unverifiable_decisions = (
            self._verify_surviving_grants_live(
                persona_id=persona_id,
                tenant_id=tenant_id,
                grants=initial_target_grants,
                revoked_decisions=rollback_excluded_set,
                now_dt=now_dt,
                now_iso=now_iso,
                actor_id=actor_id,
                state=initial_state,
            )
        )
        if unverifiable_decisions:
            raise ToolProfileRevisionError(
                "approval_unavailable",
                503,
                f"Cannot verify target revision grants against Governance during rollback: {', '.join(unverifiable_decisions)}",
            )

        out_holder: dict[str, Any] = {}

        did_commit = False
        for _attempt in range(5):
            def _rb_guard(cur: Any) -> bool:
                st = self._ensure_state_dict(cur)
                target = _find_revision(st, target_revision_id)
                if target is None:
                    raise ToolProfileRevisionError("target_revision_not_found", 404)
                if target.get("state") == "applied" or not str(target.get("effective_at") or "").strip():
                    raise ToolProfileRevisionError(
                        "rollback_target_never_effective",
                        409,
                        f"Revision {target_revision_id} was never effective and cannot be promoted via rollback",
                    )
                return True

            def _rb_updates(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                target = _find_revision(st, target_revision_id)
                assert target is not None
                revoked_map = copy.deepcopy(dict(st.get("revoked_decisions") or {}))
                for nrev_id, nrev_entry in newly_revoked_map.items():
                    if nrev_id not in revoked_map:
                        revoked_map[nrev_id] = copy.deepcopy(nrev_entry)
                applied_map = dict(st.get("applied_decisions") or {})
                target_num = int(target.get("revision_number") or 0)
                prev_active_rev = _find_revision(st, st.get("active_revision"))
                target_grants = target.get("active_grants") if isinstance(target.get("active_grants"), Mapping) else {}
                target_grant_decisions = _extract_grant_decision_ids(target_grants)
                rollback_removed_decisions: set[str] = set()
                rolled_back_grant_tools: set[str] = set()

                updated_revs: list[dict[str, Any]] = []
                for item in st.get("revisions") or []:
                    row = copy.deepcopy(dict(item))
                    rid = str(row.get("revision_id") or "")
                    rnum = int(row.get("revision_number") or 0)
                    rstate = str(row.get("state") or "")
                    binding = row.get("grant_binding") if isinstance(row.get("grant_binding"), Mapping) else {}
                    bid = str(binding.get("decision_id") or "").strip()
                    is_rolled_back_row = rnum > target_num and (
                        rstate in {"applied", "effective"}
                        or (rstate == "superseded" and _revision_was_effective(row))
                    )
                    if is_rolled_back_row:
                        row["state"] = "rolled_back"
                        row["revoked_at"] = now_iso
                        row["revoked_by"] = actor_id
                        row["revocation_reason"] = reason
                        if bid and bid not in target_grant_decisions:
                            rollback_removed_decisions.add(bid)
                        row_grants = row.get("active_grants") if isinstance(row.get("active_grants"), Mapping) else {}
                        rollback_removed_decisions.update(
                            _extract_grant_decision_ids(row_grants) - target_grant_decisions
                        )
                        for grant_t in row_grants.keys():
                            clean_gt = str(grant_t).strip()
                            if clean_gt:
                                rolled_back_grant_tools.add(clean_gt)
                        for added_t in ((row.get("approved_delta") or {}).get("added_tools") or []):
                            clean_added = str(added_t).strip()
                            if clean_added:
                                rolled_back_grant_tools.add(clean_added)
                        if bid and bid not in target_grant_decisions and applied_map.get(bid) == rid:
                            applied_map.pop(bid, None)
                    elif bid and bid in newly_revoked_map and row.get("state") in {"applied", "effective"}:
                        row["state"] = "revoked"
                        row["revoked_at"] = now_iso
                        row["revoked_by"] = actor_id
                        row["revocation_reason"] = str(
                            newly_revoked_map[bid].get("reason") or "rollback_excluded_live_governance"
                        )
                        if applied_map.get(bid) == rid:
                            applied_map.pop(bid, None)
                    elif row.get("state") == "applied":
                        row["state"] = "superseded"
                        row["revoked_at"] = now_iso
                        row["revoked_by"] = actor_id
                        row["revocation_reason"] = f"superseded_by_rollback:{reason}"
                        if bid and applied_map.get(bid) == rid:
                            applied_map.pop(bid, None)
                    elif rid == st.get("active_revision") and row.get("state") == "effective":
                        row["state"] = "superseded"
                        row["revoked_at"] = now_iso
                        row["revoked_by"] = actor_id
                        row["revocation_reason"] = f"superseded_by_rollback:{reason}"
                    updated_revs.append(row)

                # Also seal inherited grants carried by the previous active revision even if
                # their introducing revision was compacted out of st["revisions"].
                rollback_removed_decisions.update(
                    _extract_grant_decision_ids((prev_active_rev or {}).get("active_grants")) - target_grant_decisions
                )
                for rm_dec in sorted(rollback_removed_decisions):
                    if rm_dec not in revoked_map:
                        revoked_map[rm_dec] = {
                            "revoked_at": now_iso,
                            "revoked_by": actor_id,
                            "reason": f"rolled_back:{reason}",
                            "governance_state": "rolled_back",
                        }
                    applied_map.pop(rm_dec, None)

                # Never resurrect revoked, expired, or terminal-P1 grants even if present on target_revision_id!
                for _t_name, t_pin in target_grants.items():
                    if not isinstance(t_pin, Mapping):
                        continue
                    t_dec = str(t_pin.get("governance_decision_id") or "").strip()
                    if not t_dec or t_dec in revoked_map:
                        continue
                    t_req = self._resolve_request_id_for_decision(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        state=st,
                        decision_id=t_dec,
                    )
                    t_term = self._read_request_terminal_status(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        request_id=t_req,
                    )
                    if t_term is not None:
                        revoked_map[t_dec] = {
                            "revoked_at": now_iso,
                            "revoked_by": actor_id,
                            "reason": f"rollback_excluded_request_{t_term}",
                            "governance_state": t_term,
                        }
                effective_excluded_set = set(revoked_map.keys()) | extra_excluded_decisions
                surviving_grants = _active_non_revoked_grants(
                    target,
                    revoked_decisions=effective_excluded_set,
                    now=now_dt,
                )
                safe_profile = build_governed_persona_tool_profile(
                    extra_granted_tools=sorted(surviving_grants.keys()),
                    enable_native_search_and_subagent=_native_v3_enabled_for_revision(
                        target, persona_id, cur.model_dump(mode="json"),
                    ),
                )
                prev_allowed = list((prev_active_rev or {}).get("allowed_tools") or [])
                prev_gs = (
                    (prev_active_rev or {}).get("gateway_sync")
                    if isinstance((prev_active_rev or {}).get("gateway_sync"), Mapping)
                    else None
                )
                prev_must_exclude = (
                    list(prev_gs.get("must_exclude_tools") or [])
                    if prev_gs is not None and prev_gs.get("pending_retry") is True
                    else []
                )
                removed_tools = sorted(
                    (
                        set(prev_allowed)
                        | {str(t).strip() for t in prev_must_exclude if str(t).strip()}
                        | {str(t).strip() for t in target_grants.keys() if str(t).strip()}
                        | rolled_back_grant_tools
                    )
                    - set(safe_profile["allow"])
                )
                cfg_digest = persona_tool_profile_config_digest(safe_profile)
                next_num = max([int(r.get("revision_number") or 0) for r in updated_revs], default=1) + 1
                new_rev_id = f"ptp-{persona_id}-r{next_num}:{cfg_digest[:12]}"
                rollback_rev: dict[str, Any] = {
                    "revision_id": new_rev_id,
                    "revision_number": next_num,
                    "base_revision_id": st.get("active_revision"),
                    "rolled_back_to_revision_id": target_revision_id,
                    "state": "effective",
                    "allowed_tools": list(safe_profile["allow"]),
                    "denied_tools": list(safe_profile["deny"]),
                    "exec_policy": dict(safe_profile["exec"]),
                    "tool_search": dict(safe_profile["toolSearch"]) if isinstance(safe_profile.get("toolSearch"), Mapping) else None,
                    "config_digest": cfg_digest,
                    "approved_delta": {
                        "added_tools": [],
                        "removed_tools": removed_tools,
                        "tool_pins": {},
                    },
                    "active_grants": surviving_grants,
                    "grant_binding": None,
                    "snapshot_id": None,
                    "gateway_sync": {
                        "attempted_at": now_iso,
                        "verified": False,
                        "pending_retry": True,
                        "snapshot_pending": True,
                        "last_error": "pending_snapshot_and_gateway_sync",
                        "must_exclude_tools": removed_tools,
                    },
                    "applied_by": actor_id,
                    "applied_at": now_iso,
                    "effective_at": now_iso,
                    "revoked_at": None,
                    "revoked_by": None,
                    "revocation_reason": f"rollback:{reason}",
                }
                updated_revs.append(rollback_rev)
                st["revisions"] = updated_revs
                st["active_revision"] = new_rev_id
                st["active_revision_number"] = next_num
                st["pending_revision"] = None
                st["frozen_new_grants"] = bool(freeze_new_grants)
                st["revoked_decisions"] = revoked_map
                st["applied_decisions"] = applied_map
                _prune_bounded_state(st)
                out_holder["state"] = copy.deepcopy(st)
                out_holder["rev"] = copy.deepcopy(rollback_rev)
                out_holder["removed_tools"] = list(removed_tools)
                return {
                    PROFILE_STATE_KEY: st,
                    "profile_revision": new_rev_id,
                }

            try:
                committed, _ = self.personas.try_metadata_cas(
                    persona_id,
                    guard=_rb_guard,
                    metadata_updates=_rb_updates,
                    actor_id=actor_id,
                )
            except PersonaConcurrentUpdate:
                continue
            if committed:
                did_commit = True
                break

        if not did_commit or "rev" not in out_holder:
            raise ToolProfileRevisionError(
                "concurrent_profile_update",
                409,
                "Rollback failed to commit CAS update to Persona owner",
            )

        rev = out_holder["rev"]
        st = out_holder["state"]
        removed_tools = list(out_holder.get("removed_tools") or [])
        self._reconcile_revoked_p1_requests(
            persona_id=persona_id,
            tenant_id=tenant_id,
            state=st,
            actor_id=actor_id,
            newly_revoked_map=newly_revoked_map,
        )

        fresh_persona = self.personas.get(persona_id)
        snapshot_id_out: str | None = None
        snapshot_err = ""
        snap_stale_active = False
        try:
            snapshot = self._issue_capability_snapshot_impl(
                persona=fresh_persona,
                tenant_id=tenant_id,
                revision=rev,
                revoked_decisions=set((st.get("revoked_decisions") or {}).keys()),
                actor_id=actor_id,
            )
            snapshot_id_out = str(snapshot["snapshot_id"])
            snap_attached = self._attach_revision_sync_cas(
                persona_id,
                rev["revision_id"],
                snapshot_id=snapshot_id_out,
                actor_id=actor_id,
                require_active=True,
            )
            if not snap_attached:
                snap_stale_active = True
                snapshot_id_out = None
        except _StaleActiveRevisionSnapshotError:
            snap_stale_active = True
            snapshot_id_out = None
        except Exception as exc:
            snapshot_err = f"{type(exc).__name__}:{exc}"
            snapshot_id_out = None

        target_grants = rev.get("active_grants") if isinstance(rev.get("active_grants"), Mapping) else {}
        stale_exclude_tools = sorted(
            set(removed_tools) | {str(t).strip() for t in target_grants.keys() if str(t).strip()}
        )
        recheck_persona = self.personas.get(persona_id)
        recheck_st = self._ensure_state_dict(recheck_persona)
        if str(recheck_st.get("active_revision") or "") != str(rev["revision_id"]):
            self._reconcile_capability_snapshot_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                actor_id=actor_id,
                extra_exclude_tools=stale_exclude_tools,
            )
            self._reconcile_gateway_to_owner_active(
                persona_id=persona_id,
                tenant_id=tenant_id,
                fallback_persona=recheck_persona,
                fallback_state=recheck_st,
                actor_id=actor_id,
                extra_exclude_tools=stale_exclude_tools,
                _allow_converge=False,
            )
            recheck_persona = self.personas.get(persona_id)
            st = self._ensure_state_dict(recheck_persona)
            rev = _find_revision(st, st["active_revision"]) or rev
            snapshot_id_out = rev.get("snapshot_id")
            gateway_status = "deferred_owner_rolled_back"
        else:
            if snap_stale_active and not snapshot_err:
                snapshot_err = "snapshot_attach_cas_failed"
                snapshot_id_out = None
            pre_reverify_unv = False
            if target_grants:
                _, re_nrev, re_excl, re_unv = self._verify_surviving_grants_live(
                    persona_id=persona_id,
                    tenant_id=tenant_id,
                    grants=target_grants,
                    revoked_decisions=set((recheck_st.get("revoked_decisions") or {}).keys()),
                    now_dt=self.now(),
                    now_iso=_utc_now(self.now),
                    actor_id=actor_id,
                    state=recheck_st,
                )
                if re_nrev or re_excl:
                    converged = self._mark_decision_revoked_local(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        decision_id=None,
                        request_id=None,
                        actor_id=actor_id,
                        reason=f"rollback_live_governance_recheck:{reason}",
                        governance_state="revoked",
                        force_gateway_reconcile=True,
                        extra_exclude_tools=stale_exclude_tools,
                    )
                    latest_persona = self.personas.get(persona_id)
                    st = self._ensure_state_dict(latest_persona)
                    rev = _find_revision(st, st["active_revision"]) or rev
                    snapshot_id_out = converged.get("snapshot_id")
                    gateway_status = str(converged.get("gateway_sync_status") or "deferred_owner_already_revoked")
                    return {
                        "status": "rolled_back",
                        "persona_id": persona_id,
                        "tenant_id": tenant_id,
                        "target_revision_id": target_revision_id,
                        "active_revision": rev["revision_id"],
                        "allowed_tools": rev["allowed_tools"],
                        "frozen_new_grants": st["frozen_new_grants"],
                        "snapshot_id": snapshot_id_out,
                        "gateway_sync_status": gateway_status,
                        "revoked_decisions": sorted((st.get("revoked_decisions") or {}).keys()),
                    }
                if re_unv:
                    pre_reverify_unv = True

            gateway_status = "unconfigured"
            if pre_reverify_unv:
                attached_unv = self._attach_revision_sync_cas(
                    persona_id,
                    rev["revision_id"],
                    gateway_sync={
                        "attempted_at": _utc_now(self.now),
                        "verified": False,
                        "pending_retry": True,
                        "snapshot_pending": snapshot_id_out is None,
                        "last_error": "rollback_grant_governance_verification_unavailable",
                        "must_exclude_tools": removed_tools,
                    },
                    actor_id=actor_id,
                    require_active=True,
                    allow_downgrade_verified=True,
                )
                if not attached_unv:
                    self._reconcile_capability_snapshot_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                        extra_exclude_tools=stale_exclude_tools,
                    )
                    self._reconcile_gateway_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        fallback_persona=None,
                        fallback_state=None,
                        actor_id=actor_id,
                        extra_exclude_tools=stale_exclude_tools,
                        _allow_converge=False,
                    )
                    st = self._ensure_state_dict(self.personas.get(persona_id))
                    rev = _find_revision(st, st["active_revision"]) or rev
                    snapshot_id_out = rev.get("snapshot_id")
                gateway_status = "deferred_owner_rolled_back"
            elif self._gateway_syncer is not None:
                safe_profile = {
                    "allow": list(rev["allowed_tools"]),
                    "deny": list(rev["denied_tools"]),
                    "exec": dict(rev["exec_policy"]),
                    **({"toolSearch": dict(rev["tool_search"])} if isinstance(rev.get("tool_search"), Mapping) else {}),
                }
                err_msg = ""
                sync_receipt: Any = None
                try:
                    sync_receipt = self._invoke_gateway_syncer(
                        recheck_persona.model_dump(mode="json"),
                        tool_profile=safe_profile,
                        expected_revision=rev["revision_id"],
                        tenant_id=tenant_id,
                        tool_grants=target_grants,
                        must_exclude_tools=removed_tools or None,
                    )
                except Exception as exc:
                    err_msg = f"{type(exc).__name__}:{exc}"

                readback_ok = False
                if not err_msg:
                    if (
                        isinstance(sync_receipt, Mapping)
                        and sync_receipt.get("verified") is True
                        and str(sync_receipt.get("profile_revision") or "") == str(rev["revision_id"])
                        and str(sync_receipt.get("config_digest") or "") == str(rev.get("config_digest") or "")
                    ):
                        readback_ok = True
                        receipt_tools = sync_receipt.get("allowed_tools")
                        if isinstance(receipt_tools, list):
                            readback_ok = readback_ok and (
                                set(receipt_tools) == set(rev["allowed_tools"])
                                and not any(t in receipt_tools for t in removed_tools)
                            )
                        receipt_grants = sync_receipt.get("pantheon_tool_grants")
                        if isinstance(receipt_grants, Mapping):
                            readback_ok = readback_ok and (
                                set(receipt_grants.keys()) == set(target_grants.keys())
                                and not any(t in receipt_grants for t in removed_tools)
                            )
                    if not readback_ok:
                        err_msg = "gateway_readback_mismatch"

                attached = False
                if readback_ok:
                    post_reverify_unv = False
                    if target_grants:
                        post_persona = self.personas.get(persona_id)
                        post_st = self._ensure_state_dict(post_persona)
                        _, post_nrev, post_excl, post_unv = self._verify_surviving_grants_live(
                            persona_id=persona_id,
                            tenant_id=tenant_id,
                            grants=target_grants,
                            revoked_decisions=set((post_st.get("revoked_decisions") or {}).keys()),
                            now_dt=self.now(),
                            now_iso=_utc_now(self.now),
                            actor_id=actor_id,
                            state=post_st,
                        )
                        if post_nrev or post_excl:
                            converged = self._mark_decision_revoked_local(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                decision_id=None,
                                request_id=None,
                                actor_id=actor_id,
                                reason=f"rollback_post_sync_governance_recheck:{reason}",
                                governance_state="revoked",
                                force_gateway_reconcile=True,
                                extra_exclude_tools=stale_exclude_tools,
                            )
                            latest_persona = self.personas.get(persona_id)
                            st = self._ensure_state_dict(latest_persona)
                            rev = _find_revision(st, st["active_revision"]) or rev
                            snapshot_id_out = converged.get("snapshot_id")
                            gateway_status = str(converged.get("gateway_sync_status") or "deferred_owner_already_revoked")
                            return {
                                "status": "rolled_back",
                                "persona_id": persona_id,
                                "tenant_id": tenant_id,
                                "target_revision_id": target_revision_id,
                                "active_revision": rev["revision_id"],
                                "allowed_tools": rev["allowed_tools"],
                                "frozen_new_grants": st["frozen_new_grants"],
                                "snapshot_id": snapshot_id_out,
                                "gateway_sync_status": gateway_status,
                                "revoked_decisions": sorted((st.get("revoked_decisions") or {}).keys()),
                            }
                        if post_unv:
                            post_reverify_unv = True

                    if post_reverify_unv:
                        attached = self._attach_revision_sync_cas(
                            persona_id,
                            rev["revision_id"],
                            gateway_sync={
                                "attempted_at": _utc_now(self.now),
                                "verified": False,
                                "pending_retry": True,
                                "snapshot_pending": snapshot_id_out is None,
                                "last_error": "rollback_post_sync_governance_verification_unavailable",
                                "must_exclude_tools": removed_tools,
                            },
                            actor_id=actor_id,
                            require_active=True,
                            allow_downgrade_verified=True,
                        )
                        gateway_status = "deferred_owner_rolled_back"
                    elif snapshot_err:
                        attached = self._attach_revision_sync_cas(
                            persona_id,
                            rev["revision_id"],
                            gateway_sync={
                                "attempted_at": _utc_now(self.now),
                                "verified": False,
                                "pending_retry": True,
                                "snapshot_pending": True,
                                "gateway_applied": True,
                                "last_error": f"snapshot_upsert_failed:{snapshot_err}"[:180],
                                "must_exclude_tools": removed_tools,
                            },
                            actor_id=actor_id,
                            require_active=True,
                            allow_downgrade_verified=True,
                        )
                        gateway_status = "deferred_owner_rolled_back"
                    else:
                        cur_check_p = self.personas.get(persona_id)
                        cur_check_st = self._ensure_state_dict(cur_check_p)
                        cur_check_rev = _find_revision(cur_check_st, rev["revision_id"]) or rev
                        snap_ok = (
                            str(cur_check_st.get("active_revision") or "") == str(rev["revision_id"])
                            and self._capability_snapshot_matches_revision(
                                persona_id=persona_id,
                                revision=cur_check_rev,
                            )
                        )
                        snap_reconcile_err = ""
                        if not snap_ok and str(cur_check_st.get("active_revision") or "") == str(rev["revision_id"]):
                            snap_ok, repaired_sid, snap_reconcile_err = self._reconcile_capability_snapshot_to_owner_active(
                                persona_id=persona_id,
                                tenant_id=tenant_id,
                                actor_id=actor_id,
                                extra_exclude_tools=stale_exclude_tools,
                            )
                            if snap_ok and repaired_sid:
                                snapshot_id_out = repaired_sid
                        if not snap_ok and str(cur_check_st.get("active_revision") or "") == str(rev["revision_id"]):
                            attached = self._attach_revision_sync_cas(
                                persona_id,
                                rev["revision_id"],
                                gateway_sync={
                                    "attempted_at": _utc_now(self.now),
                                    "verified": False,
                                    "pending_retry": True,
                                    "snapshot_pending": True,
                                    "gateway_applied": True,
                                    "last_error": f"snapshot_upsert_failed:{snap_reconcile_err or 'snapshot_mismatch'}"[:180],
                                    "must_exclude_tools": removed_tools,
                                },
                                actor_id=actor_id,
                                require_active=True,
                                allow_downgrade_verified=True,
                            )
                            gateway_status = "deferred_owner_rolled_back"
                        else:
                            attached = self._attach_revision_sync_cas(
                                persona_id,
                                rev["revision_id"],
                                gateway_sync={
                                    "synced_at": _utc_now(self.now),
                                    "verified": True,
                                    "pending_retry": False,
                                    "snapshot_pending": False,
                                    "config_digest": str(sync_receipt["config_digest"]),
                                    "verified_revision": str(sync_receipt["profile_revision"]),
                                    "verified_tools": list(sync_receipt.get("allowed_tools") or rev["allowed_tools"]),
                                    "excluded_tools_verified": list(sync_receipt.get("excluded_tools_verified") or removed_tools),
                                },
                                actor_id=actor_id,
                                require_active=True,
                                allow_downgrade_verified=True,
                            )
                            if attached:
                                gateway_status = "synced"
                else:
                    attached = self._attach_revision_sync_cas(
                        persona_id,
                        rev["revision_id"],
                        gateway_sync={
                            "attempted_at": _utc_now(self.now),
                            "verified": False,
                            "pending_retry": True,
                            "snapshot_pending": bool(snapshot_err),
                            "last_error": (
                                f"snapshot_upsert_failed:{snapshot_err};gateway:{err_msg}"
                                if snapshot_err
                                else err_msg
                            )[:180],
                            "must_exclude_tools": removed_tools,
                        },
                        actor_id=actor_id,
                        require_active=True,
                        allow_downgrade_verified=True,
                    )
                    gateway_status = "deferred_owner_rolled_back"

                if not attached:
                    self._reconcile_capability_snapshot_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                        extra_exclude_tools=stale_exclude_tools,
                    )
                    self._reconcile_gateway_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        fallback_persona=None,
                        fallback_state=None,
                        actor_id=actor_id,
                        extra_exclude_tools=stale_exclude_tools,
                        _allow_converge=False,
                    )
                    st = self._ensure_state_dict(self.personas.get(persona_id))
                    rev = _find_revision(st, st["active_revision"]) or rev
                    snapshot_id_out = rev.get("snapshot_id")
                    gateway_status = "deferred_owner_rolled_back"
            elif snapshot_err:
                attached_no_gw = self._attach_revision_sync_cas(
                    persona_id,
                    rev["revision_id"],
                    gateway_sync={
                        "attempted_at": _utc_now(self.now),
                        "verified": False,
                        "pending_retry": True,
                        "snapshot_pending": True,
                        "last_error": f"snapshot_upsert_failed:{snapshot_err}"[:180],
                        "must_exclude_tools": removed_tools,
                    },
                    actor_id=actor_id,
                    require_active=True,
                    allow_downgrade_verified=True,
                )
                if not attached_no_gw:
                    self._reconcile_capability_snapshot_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                        extra_exclude_tools=stale_exclude_tools,
                    )
                    st = self._ensure_state_dict(self.personas.get(persona_id))
                    rev = _find_revision(st, st["active_revision"]) or rev
                    snapshot_id_out = rev.get("snapshot_id")
                gateway_status = "deferred_owner_rolled_back"
            else:
                attached_no_gw = self._attach_revision_sync_cas(
                    persona_id,
                    rev["revision_id"],
                    gateway_sync={
                        "attempted_at": _utc_now(self.now),
                        "verified": False,
                        "pending_retry": False,
                        "snapshot_pending": False,
                        "last_error": "gateway_syncer_unconfigured",
                        "must_exclude_tools": removed_tools,
                    },
                    actor_id=actor_id,
                    require_active=True,
                    allow_downgrade_verified=True,
                )
                if not attached_no_gw:
                    self._reconcile_capability_snapshot_to_owner_active(
                        persona_id=persona_id,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                        extra_exclude_tools=stale_exclude_tools,
                    )
                    st = self._ensure_state_dict(self.personas.get(persona_id))
                    rev = _find_revision(st, st["active_revision"]) or rev
                    snapshot_id_out = rev.get("snapshot_id")
                    gateway_status = "deferred_owner_rolled_back"
                else:
                    gateway_status = "unconfigured"

        return {
            "status": "rolled_back",
            "persona_id": persona_id,
            "tenant_id": tenant_id,
            "target_revision_id": target_revision_id,
            "active_revision": rev["revision_id"],
            "allowed_tools": rev["allowed_tools"],
            "frozen_new_grants": st["frozen_new_grants"],
            "snapshot_id": snapshot_id_out,
            "gateway_sync_status": gateway_status,
            "revoked_decisions": sorted((st.get("revoked_decisions") or {}).keys()),
        }

    def set_grant_controls(
        self,
        *,
        persona_id: str,
        tenant_id: str,
        frozen_new_grants: bool,
        kill_switch_active_flag: bool | None,
        actor_id: str,
    ) -> dict[str, Any]:
        from services.persona.write_owner import PersonaConcurrentUpdate

        self._require_ordinary_active_persona(persona_id, tenant_id)
        for _ in range(5):
            def _upd(cur: Any) -> dict[str, Any]:
                st = self._ensure_state_dict(cur)
                st["frozen_new_grants"] = bool(frozen_new_grants)
                if kill_switch_active_flag is not None:
                    st["kill_switch_active"] = bool(kill_switch_active_flag)
                return {PROFILE_STATE_KEY: st}

            try:
                ok, committed = self.personas.try_metadata_cas(
                    persona_id, guard=lambda _c: True, metadata_updates=_upd, actor_id=actor_id
                )
                if ok:
                    st = self._ensure_state_dict(committed)
                    return {
                        "persona_id": persona_id,
                        "tenant_id": tenant_id,
                        "frozen_new_grants": st["frozen_new_grants"],
                        "kill_switch_active": grant_kill_switch_active() or bool(st.get("kill_switch_active")),
                        "active_revision": st["active_revision"],
                    }
            except PersonaConcurrentUpdate:
                continue
        raise ToolProfileRevisionError("concurrent_profile_update", 409)

    def live_verify_active_grants(
        self,
        persona_dict: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Live Governance verification for action-capability reads.

        When the Persona carries active dynamic tool grants, re-verifies each grant's
        Governance decision live (failing closed if the Governance reader is unconfigured
        or if any decision is revoked/expired/superseded/unreachable) so a Governance
        revoke or outage blocks old, child, and new sessions immediately.
        """
        meta = persona_dict.get("metadata") if isinstance(persona_dict.get("metadata"), Mapping) else {}
        state = meta.get(PROFILE_STATE_KEY)
        if not isinstance(state, Mapping):
            return copy.deepcopy(dict(persona_dict))
        active_rev = _find_revision(state, state.get("active_revision"))
        if active_rev is None or active_rev.get("state") != "effective":
            return copy.deepcopy(dict(persona_dict))
        grants = active_rev.get("active_grants") if isinstance(active_rev.get("active_grants"), Mapping) else {}
        if not grants:
            return copy.deepcopy(dict(persona_dict))
        reader = self._governance_reader or default_governance_decision_reader()

        now_dt = self.now()
        newly_revoked: set[str] = set()
        revoke_reason = "live_governance_revoked_or_invalid"
        if reader is None:
            # Fail closed: dynamic grants cannot be honored when no Governance reader is configured.
            revoke_reason = "governance_reader_unconfigured"
            for pin in grants.values():
                if isinstance(pin, Mapping):
                    dec_id = str(pin.get("governance_decision_id") or "").strip()
                    if dec_id:
                        newly_revoked.add(dec_id)
        else:
            checked: dict[str, bool] = {}
            for pin in grants.values():
                if not isinstance(pin, Mapping):
                    continue
                dec_id = str(pin.get("governance_decision_id") or "").strip()
                if not dec_id or dec_id in checked:
                    continue
                try:
                    raw = reader(dec_id)
                    ev = raw if isinstance(raw, ApprovalEvidence) else ApprovalEvidence.model_validate(dict(raw))
                    ev.require_valid(
                        expected={
                            "tenant_id": str(persona_dict.get("tenant_id") or ""),
                            "persona_id": str(persona_dict.get("persona_id") or ""),
                            "target_type": "tool_capability_request",
                        },
                        now=now_dt,
                    )
                    pin_req_id = self._resolve_request_id_for_decision(
                        persona_id=str(persona_dict.get("persona_id") or ""),
                        tenant_id=str(persona_dict.get("tenant_id") or ""),
                        state=state,
                        decision_id=dec_id,
                        evidence=ev,
                    )
                    term_st = self._read_request_terminal_status(
                        persona_id=str(persona_dict.get("persona_id") or ""),
                        tenant_id=str(persona_dict.get("tenant_id") or ""),
                        request_id=pin_req_id,
                    )
                    if term_st is not None:
                        checked[dec_id] = False
                        newly_revoked.add(dec_id)
                        continue
                    checked[dec_id] = True
                except Exception:
                    # Fail closed: revoked, expired, superseded, or unreachable Governance denies the granted tool.
                    checked[dec_id] = False
                    newly_revoked.add(dec_id)

        if not newly_revoked:
            return copy.deepcopy(dict(persona_dict))

        patched = copy.deepcopy(dict(persona_dict))
        p_state = patched.setdefault("metadata", {}).setdefault(PROFILE_STATE_KEY, {})
        rev_map = dict(p_state.get("revoked_decisions") or {})
        now_iso = _utc_now(self.now)
        for dec_id in newly_revoked:
            rev_map.setdefault(dec_id, {"revoked_at": now_iso, "reason": revoke_reason})
        p_state["revoked_decisions"] = rev_map
        return patched


def http_gateway_tool_profile_syncer(
    adapter_url: str,
    service_token: str,
    *,
    timeout_seconds: float = 90.0,
    transport: Callable[[Request, float], Mapping[str, Any]] | None = None,
) -> GatewayProfileSyncer:
    """Hosted Gateway profile syncer over authenticated HTTP to openclaw-gateway-adapter (no local CLI)."""
    clean_base = str(adapter_url or "").strip().rstrip("/")
    clean_token = str(service_token or "").strip()
    if not clean_base or not clean_token:
        raise ValueError("adapter_url and service_token are required for HTTP Gateway profile syncer")

    def _sync(
        persona: Mapping[str, Any],
        *,
        tool_profile: Mapping[str, Any],
        expected_revision: str,
        tenant_id: str,
        tool_grants: Mapping[str, Any] | None = None,
        must_exclude_tools: list[str] | None = None,
    ) -> dict[str, Any]:
        pid = str(persona.get("persona_id") or persona.get("id") or "").strip()
        expected_digest = persona_tool_profile_config_digest(tool_profile)
        payload = {
            "persona": dict(persona),
            "tool_profile": dict(tool_profile),
            "expected_revision": str(expected_revision),
            "tenant_id": str(tenant_id),
            "tool_grants": dict(tool_grants or {}),
            "must_exclude_tools": [str(t) for t in (must_exclude_tools or []) if str(t).strip()],
        }
        url = f"{clean_base}/api/openclaw-adapter/agents/persona/tool-profile/sync"
        req = Request(
            url,
            data=json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Pantheon-Service-Token": clean_token,
            },
            method="POST",
        )
        try:
            if transport is not None:
                body = dict(transport(req, timeout_seconds))
            else:
                with urlopen(req, timeout=timeout_seconds) as resp:
                    body = json.loads(resp.read().decode("utf-8") or "{}")
        except HTTPError as exc:
            detail_msg = f"gateway_http_sync_{exc.code}"
            try:
                err_json = json.loads(exc.read().decode("utf-8") or "{}")
                if isinstance(err_json, Mapping):
                    detail_msg = str(err_json.get("message") or err_json.get("error_code") or detail_msg)[:240]
            except Exception:
                pass
            raise RuntimeError(f"gateway_http_sync_failed:{detail_msg}") from exc
        except Exception as exc:
            raise RuntimeError(f"gateway_http_sync_unavailable:{type(exc).__name__}") from exc

        receipt = body.get("receipt") if isinstance(body, Mapping) else None
        if (
            not isinstance(body, Mapping)
            or body.get("status") != "ok"
            or not isinstance(receipt, Mapping)
            or receipt.get("verified") is not True
            or str(receipt.get("agent_id") or "") != pid
            or str(receipt.get("tenant_id") or "") != str(tenant_id)
            or str(receipt.get("profile_revision") or "") != str(expected_revision)
            or str(receipt.get("config_digest") or "") != expected_digest
        ):
            raise RuntimeError("gateway_http_sync_readback_mismatch")
        return dict(receipt)

    return _sync


def default_http_gateway_tool_profile_syncer(
    env: Mapping[str, str] | None = None,
) -> GatewayProfileSyncer | None:
    """Resolve authenticated HTTP Gateway profile syncer from Persona service environment."""
    from services.service_token_file import configured_service_token

    source = env if env is not None else os.environ
    if str(source.get("PANTHEON_PERSONA_GATEWAY_SYNC_HTTP_ENABLED", "true")).strip().lower() in {
        "0", "false", "no", "off",
    }:
        return None
    adapter_url = (
        str(source.get("PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL") or "").strip()
        or str(source.get("OPENCLAW_GATEWAY_ADAPTER_URL") or "").strip()
    )
    if not adapter_url:
        return None
    try:
        token = configured_service_token("PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN", source)
    except RuntimeError:
        token = ""
    if not token:
        return None
    return http_gateway_tool_profile_syncer(adapter_url, token)


def build_tool_profile_revision_owner(
    persona_owner: Any,
    *,
    capability_owner: Any,
    request_owner: Any,
    governance_reader: GovernanceDecisionReader | None = None,
    gateway_syncer: GatewayProfileSyncer | None = None,
) -> PersistentToolProfileRevisionOwner:
    """Production wiring inside the Persona owner service (prefers authenticated HTTP sync over local CLI)."""
    active_syncer = gateway_syncer
    if active_syncer is None:
        active_syncer = default_http_gateway_tool_profile_syncer()
    if active_syncer is None and os.getenv("PANTHEON_PERSONA_GATEWAY_SYNC_CLI_ENABLED", "").strip().lower() in {
        "1", "true", "yes", "on"
    }:
        active_syncer = sync_and_verify_persona_tool_profile
    return PersistentToolProfileRevisionOwner(
        persona_owner,
        capability_owner=capability_owner,
        request_owner=request_owner,
        governance_reader=governance_reader,
        gateway_syncer=active_syncer,
    )


def register_tool_profile_revision_routes(
    app: Any,
    profile_owner: PersistentToolProfileRevisionOwner,
) -> None:
    """Mount governed tool profile revision routes on the existing Persona owner FastAPI app."""
    from fastapi import Header, HTTPException
    from fastapi.responses import JSONResponse
    from services.persona.write_owner import (
        PersonaAuthorityError,
        _AUTHENTICATED_MUTATION_ROLES,
        _AUTHENTICATED_READ_ROLES,
        _require_persona_plane_owner,
        resolve_persona_tenant_scope,
    )

    @app.get("/api/personas/{persona_id}/tool-profile")
    def get_persona_tool_profile(
        persona_id: str,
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
            return profile_owner.get_profile_state(persona_id=persona_id, tenant_id=admitted_tenant)
        except ToolProfileRevisionError as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc

    @app.post("/api/personas/{persona_id}/tool-profile/apply", status_code=201)
    def apply_persona_tool_profile_decision(
        persona_id: str,
        body: ApplyToolProfileDecisionRequest,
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
            record, created = profile_owner.apply_approved_decision(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                request_id=body.request_id,
                decision_id=body.decision_id,
                expected_base_revision=body.expected_base_revision,
                actor_id=authority.actor_id,
            )
        except ToolProfileRevisionError as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc
        return JSONResponse(status_code=201 if created else 200, content=record)

    @app.post("/api/personas/{persona_id}/tool-profile/sync")
    def sync_persona_tool_profile_revision(
        persona_id: str,
        body: SyncToolProfileRevisionRequest,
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
            return profile_owner.sync_and_activate_revision(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                revision_id=body.revision_id,
                decision_id=body.decision_id,
                actor_id=authority.actor_id,
            )
        except ToolProfileRevisionError as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc

    @app.post("/api/personas/{persona_id}/tool-profile/reconcile-revocation")
    def reconcile_persona_tool_profile_revocation(
        persona_id: str,
        body: ReconcileRevocationRequest,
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
            return profile_owner.reconcile_revocation(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                decision_id=body.decision_id,
                actor_id=authority.actor_id,
                reason=body.reason,
                emergency_revoke=body.emergency_revoke,
                policy_sla_seconds=body.policy_sla_seconds,
                last_allowed_at=body.last_allowed_at,
                first_denied_at=body.first_denied_at,
            )
        except ToolProfileRevisionError as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc

    @app.post("/api/personas/{persona_id}/tool-profile/rollback")
    def rollback_persona_tool_profile(
        persona_id: str,
        body: RollbackToolProfileRequest,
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
            return profile_owner.rollback_to_safe_revision(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                target_revision_id=body.target_revision_id,
                reason=body.reason,
                actor_id=authority.actor_id,
                freeze_new_grants=body.freeze_new_grants,
            )
        except ToolProfileRevisionError as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc

    @app.post("/api/personas/{persona_id}/tool-profile/controls")
    def set_persona_tool_profile_controls(
        persona_id: str,
        body: SetGrantFreezeRequest,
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
            return profile_owner.set_grant_controls(
                persona_id=persona_id,
                tenant_id=admitted_tenant,
                frozen_new_grants=body.frozen_new_grants,
                kill_switch_active_flag=body.kill_switch_active,
                actor_id=authority.actor_id,
            )
        except ToolProfileRevisionError as exc:
            raise HTTPException(
                exc.status_code, detail={"reason": exc.reason, "message": exc.detail, **exc.extra}
            ) from exc
