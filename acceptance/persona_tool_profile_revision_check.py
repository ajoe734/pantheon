"""P1-B tool-profile revision readback verification (PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC3).

Pure read-only verification over injected GET callables. It FAILS (never passes trivially) when:
  * an approved, unrevoked Governance grant is missing from the persona's effective tools
    (the daily ``ensure`` reset grants to baseline), or from the active profile lineage;
  * the live Gateway agent profile (adapter readback) lacks the active revision or the granted tools;
  * a revoked grant is still effective in either the owner snapshot or the Gateway profile,
  * a granted MCP tool conflicts with the running Broker's identity or licensed scopes.
V3 cohorts must retain the baseline in the revision, daily offer and configured Gateway.
A clean check with no grant-bound revision still skips the P1-B grant verdict.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Callable, Mapping
from urllib.parse import quote

from integrations.openclaw.persona_agent_sync import (
    MCP_TOOL_SERVERS,
    PERSONA_AGENT_TOOL_PROFILE,
    PERSONA_NATIVE_AGENT_TOOL_PROFILE,
    persona_native_v3_enabled_for_persona,
    unpinned_v3_baseline,
)

_V3_TOOLS = set(PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"]) - set(PERSONA_AGENT_TOOL_PROFILE["allow"])
Get = Callable[[str], dict[str, Any]]
APPROVED_OUTCOMES = frozenset({"approved", "approved_with_conditions"})


def _grant_bound(revisions: list[Any]) -> list[Mapping[str, Any]]:
    return [r for r in revisions if isinstance(r, Mapping) and isinstance(r.get("grant_binding"), Mapping)
            and str(r["grant_binding"].get("decision_id") or "").strip()]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _mcp_readback(tool, decision_id, scope, revision, daily, gateway, delta):
    """Compare four independent reads with the running Broker's requirements.

    A GET can disprove callability. A match still needs a session snapshot.
    """
    reasons = []
    contract = _mapping(_mapping(gateway.get("mcp_contracts")).get(tool))
    specific = _mapping(_mapping(scope.get("tool_pins")).get(tool))
    identity = ("server_id", "tool_version", "schema_digest")
    approved = {key: specific.get(key) or scope.get(key) for key in identity}
    approved["data_classes"] = scope.get("data_classes")
    approved["read_write_behavior"] = scope.get("read_write_behavior")
    approved["governance_decision_id"] = decision_id
    if tool not in (scope.get("granted_tools") or []):
        reasons.append("governance_grant_missing")
    if (not contract or not all(contract.get(k) and contract[k] != "unknown" for k in identity)
            or not isinstance(contract.get("required_any_scope"), list)
            or not isinstance(contract.get("prohibited_scopes"), list)):
        reasons.append("broker_contract_unavailable")
    if contract.get("connector_enabled") is not True:
        reasons.append("connector_unavailable")
    if (tool in (daily.get("revoked_tools") or []) or decision_id in (daily.get("revoked_decisions") or [])
            or daily.get("kill_switch_active") or daily.get("executable") is not True):
        reasons.append("owner_not_executable")
    if (tool not in (revision.get("allowed_tools") or []) or tool in (revision.get("denied_tools") or [])
            or tool not in (daily.get("effective_tools") or []) or tool in _mapping(gateway.get("unpublished_mcp"))
            or tool not in (_mapping(gateway.get("tools")).get("allow") or [])
            or {tool, "*"} & set(_mapping(gateway.get("tools")).get("deny") or [])):
        reasons.append("tool_not_offered")

    def scopes(pin):
        raw = pin.get("data_classes")
        return {s.strip().lower() for s in raw if isinstance(s, str)} if isinstance(raw, list) else set()

    layers = {
        "governance": approved,
        "revision": _mapping(_mapping(revision.get("active_grants")).get(tool)),
        "daily": _mapping(_mapping(daily.get("active_grants")).get(tool)),
        "gateway": _mapping(_mapping(gateway.get("pantheon_tool_grants")).get(tool)),
    }
    # Bound pins have an identity and expiry, scopes live in the current grant.
    layers["snapshot"] = _mapping(_mapping(daily.get("tool_pins")).get(tool))
    # Check the selected decision's delta even when a later revision is active.
    layers["approved_delta"] = _mapping(_mapping(delta.get("tool_pins")).get(tool))
    for source, pin in layers.items():
        if not pin:
            reasons.append(f"{source}:grant_missing")
            continue
        if pin.get("pin_conflict") or pin.get("governance_decision_id") != decision_id:
            reasons.append(f"{source}:grant_binding_mismatch")
        for key, reason in zip(identity, ("server_identity_mismatch", "tool_version_mismatch", "schema_digest_mismatch")):
            if not pin.get(key) or pin[key] != contract.get(key):
                reasons.append(f"{source}:{reason}")
        if source != "snapshot" or "data_classes" in pin:
            classes = scopes(pin)
            if (not classes.intersection(contract.get("required_any_scope") or [])
                    or classes.intersection(contract.get("prohibited_scopes") or [])):
                reasons.append(f"{source}:data_entitlement_denied")
            if classes != scopes(approved):
                reasons.append(f"{source}:data_classes_mismatch")
        if source != "snapshot" or "read_write_behavior" in pin:
            allowed = {"read_only", "draft_write"} if tool == "research_run_backtest" else {"read_only"}
            if pin.get("read_write_behavior") not in allowed or pin.get("read_write_behavior") != approved["read_write_behavior"]:
                reasons.append(f"{source}:read_write_behavior_mismatch")
        if source != "governance":
            try:
                expiry = datetime.fromisoformat(str(pin.get("expires_at")))
                if expiry <= datetime.now(timezone.utc):
                    reasons.append(f"{source}:capability_expired")
            except (ValueError, TypeError):
                reasons.append(f"{source}:expiry_unverified")
    return {"approved": {k: approved[k] for k in (*identity, "data_classes")},
            "broker": {k: contract.get(k) for k in (*identity, "required_any_scope")},
            "contract_matches": not reasons, "invocable": False if reasons else None,
            "invocation_status": "unavailable" if reasons else "session_unverified", "reasons": reasons}


def verify_profile_revision_readback(
    *,
    persona_get: Get,
    governance_get: Get,
    tenant_id: str,
    persona_id: str,
    decision_id: str | None = None,
    gateway_get: Get | None = None,
) -> dict[str, Any]:
    failures: list[str] = []
    report: dict[str, Any] = {
        "probe": "persona-tool-profile-revision-readback", "passed": False, "tenant_id": tenant_id,
        "persona_id": persona_id, "active_revision": None, "pending_revision": None,
        "decision_id": decision_id, "request_id": None, "snapshot_id": None,
        "gateway_checked": gateway_get is not None, "failures": failures,
        "profile_readback_passed": False, "mcp_tools": {},
    }
    if not tenant_id or not persona_id:
        failures.append("tenant_and_persona_required")
        return report
    pid = quote(persona_id, safe="")
    try:
        profile_state = persona_get(f"/api/personas/{pid}/tool-profile")
    except Exception as exc:
        failures.append(f"persona_tool_profile_read_failed:{type(exc).__name__}")
        return report
    if profile_state.get("tenant_id") != tenant_id or profile_state.get("persona_id") != persona_id:
        failures.append("tool_profile_scope_mismatch")
        return report
    active_rev_id = str(profile_state.get("active_revision") or "").strip()
    report["active_revision"] = active_rev_id or None
    report["pending_revision"] = profile_state.get("pending_revision")
    revisions = profile_state.get("revisions") if isinstance(profile_state.get("revisions"), list) else []
    active_rev = next((r for r in revisions if isinstance(r, Mapping)
                       and str(r.get("revision_id") or "") == active_rev_id), None)
    if active_rev is None:
        failures.append("active_revision_missing_from_lineage")
        return report
    if active_rev.get("state") != "effective":
        failures.append("active_revision_not_effective")

    v3 = persona_native_v3_enabled_for_persona(persona_id)
    no_grant = not decision_id and not _grant_bound(revisions)
    if no_grant and not v3:
        if not failures:
            report.update({"not_applicable": True, "reason": "no_grant_bound_revision"})
        return report

    def check_v3(layer, allowed, denied=()):
        missing = _V3_TOOLS - (set(allowed) - set(denied))
        if "*" in denied:
            missing = _V3_TOOLS
        if missing:
            failures.append(f"{layer}_missing_v3_tools:{','.join(sorted(missing))}")

    if v3:
        check_v3("active_revision", active_rev.get("allowed_tools") or [], active_rev.get("denied_tools") or [])
        if active_rev.get("tool_search") != {"mode": "tools"}:
            failures.append("active_revision_missing_tool_search_mode")

    try:
        action_cap = persona_get(f"/api/personas/{pid}/action-capability?run_purpose=daily_cycle")
    except Exception as exc:
        failures.append(f"action_capability_read_failed:{type(exc).__name__}")
        return report
    if action_cap.get("tenant_id", tenant_id) != tenant_id or action_cap.get("persona_id", persona_id) != persona_id:
        failures.append("action_capability_scope_mismatch")
        return report
    report["snapshot_id"] = action_cap.get("snapshot_id")
    if str(action_cap.get("active_profile_revision") or "") != active_rev_id:
        failures.append("action_capability_revision_mismatch")
    eff_tools = {str(t) for t in (action_cap.get("effective_tools") or [])}

    if v3:
        pins = action_cap.get("tool_pins")
        conflicts = (
            {name for name, pin in pins.items() if isinstance(pin, Mapping) and pin.get("pin_conflict")}
            if isinstance(pins, Mapping) else set()
        )
        check_v3("daily_cycle", eff_tools, conflicts.union(action_cap.get("revoked_tools") or []))

    gateway_profile: Mapping[str, Any] | None = None
    if gateway_get is not None:
        try:
            body = gateway_get(f"/api/openclaw-adapter/agents/persona/{pid}/tool-profile")
            gateway_profile = body.get("profile") if isinstance(body.get("profile"), Mapping) else None
        except Exception as exc:
            failures.append(f"gateway_profile_read_failed:{type(exc).__name__}")
        else:
            if gateway_profile is None:
                failures.append("gateway_profile_missing")
    gw_allow: set[str] = set()
    if gateway_profile is not None:
        if gateway_profile.get("tenant_id", tenant_id) != tenant_id or gateway_profile.get("agent_id", persona_id) != persona_id:
            failures.append("gateway_profile_scope_mismatch")
            return report
        tools = gateway_profile.get("tools") if isinstance(gateway_profile.get("tools"), Mapping) else {}
        gw_allow = {str(t) for t in (tools.get("allow") or [])}
        if str(gateway_profile.get("profile_revision") or "") != active_rev_id:
            failures.append("gateway_profile_revision_mismatch")
        if v3:
            check_v3("gateway", gw_allow, tools.get("deny") or [])
            if tools.get("toolSearch") != {"mode": "tools"}:
                failures.append("gateway_missing_tool_search_mode")

    if no_grant:
        if not failures:
            report.update({"not_applicable": True, "reason": "no_grant_bound_revision"})
        return report

    target_rev: Mapping[str, Any] | None = active_rev
    if decision_id:
        target_rev = next((r for r in _grant_bound(revisions)
                           if str(r["grant_binding"].get("decision_id") or "") == decision_id), None)
        if target_rev is None:
            failures.append("decision_revision_not_found")
            return report
    else:
        target_rev = active_rev if _grant_bound([active_rev]) else _grant_bound(revisions)[-1]
        decision_id = str(target_rev["grant_binding"].get("decision_id") or "").strip()
        report["decision_id"] = decision_id
    binding = target_rev["grant_binding"]
    request_id = str(binding.get("request_id") or "").strip() or None
    report["request_id"] = request_id
    delta = target_rev.get("approved_delta") if isinstance(target_rev.get("approved_delta"), Mapping) else {}
    added = {str(t) for t in (delta.get("added_tools") or [])}

    if v3:
        added -= unpinned_v3_baseline(target_rev)

    try:
        gov = governance_get(f"/api/governance/approvals/{quote(decision_id, safe='')}")
    except Exception as exc:
        failures.append(f"governance_readback_failed:{type(exc).__name__}")
        return report
    for key, want, label in (("decision_id", decision_id, "governance_decision_id_mismatch"),
                             ("tenant_id", tenant_id, "governance_tenant_mismatch"),
                             ("persona_id", persona_id, "governance_persona_mismatch"),
                             ("target_type", "tool_capability_request", "governance_target_type_mismatch")):
        if gov.get(key) != want:
            failures.append(label)
    if gov.get("tenant_id") != tenant_id or gov.get("persona_id") != persona_id:
        return report
    if request_id and gov.get("target_id") != request_id:
        failures.append("governance_target_id_mismatch")
    if binding.get("content_digest") and gov.get("proposal_content_digest") != binding.get("content_digest"):
        failures.append("governance_digest_mismatch")

    revoked = gov.get("decision_state") == "revoked" or bool(gov.get("revoked_at"))
    approved = (not revoked and gov.get("decision_state") == "decided"
                and str(gov.get("decision") or "").lower() in APPROVED_OUTCOMES)
    if revoked:
        if added & eff_tools:
            failures.append("revoked_grant_still_in_effective_tools")
        if gateway_profile is not None and added & gw_allow:
            failures.append("revoked_grant_still_in_gateway_allow")
    elif approved and target_rev.get("state") == "effective":
        # The daily ensure must not have reset an approved grant back to baseline.
        if added - eff_tools:
            failures.append("approved_grant_missing_from_effective_tools")
        if gateway_profile is not None and added - gw_allow:
            failures.append("approved_grant_missing_from_gateway_allow")
    elif target_rev.get("state") == "effective":
        failures.append("effective_revision_without_approved_governance_decision")

    if request_id:
        try:
            req = persona_get(f"/api/personas/{pid}/tool-capability-requests/{quote(request_id, safe='')}")
            if req.get("governance_decision_id") != decision_id:
                failures.append("request_decision_binding_mismatch")
            if req.get("content_digest") != gov.get("proposal_content_digest"):
                failures.append("request_governance_digest_mismatch")
        except Exception as exc:
            failures.append(f"request_readback_failed:{type(exc).__name__}")

    report["profile_readback_passed"] = not failures
    if approved and target_rev.get("state") in ("effective", "superseded"):
        scope = _mapping(_mapping(gov.get("metadata")).get("grant_scope"))
        # A superseded revision can still supply grants to the active revision.
        # Only check its retained pins, never tools since granted by another decision.
        candidates = {name for name, pin in _mapping(active_rev.get("active_grants")).items()
                      if _mapping(pin).get("governance_decision_id") == decision_id}
        if target_rev.get("state") == "effective":
            # A re-grant can change a pin without adding a new name to the allow list.
            candidates.update(added, _mapping(delta.get("tool_pins")), scope.get("granted_tools") or [])
        for tool in sorted(candidates.intersection(MCP_TOOL_SERVERS)):
            check = _mcp_readback(tool, decision_id, scope, active_rev, action_cap, gateway_profile or {}, delta)
            report["mcp_tools"][tool] = check
            failures.extend(f"{tool}:{reason}" for reason in check["reasons"])
    report["passed"] = not failures
    return report


# Mirrors scripts/dev_acceptance_stage.DETAIL_LIMIT without widening global clipping.
PROFILE_REVISION_DETAIL_LIMIT = 2000
PROFILE_REVISION_SUMMARY_BUDGET = 1900
PROFILE_FAILURE_EXACT_CODES = frozenset({
    "tenant_and_persona_required",
    "tool_profile_scope_mismatch",
    "active_revision_missing_from_lineage",
    "active_revision_not_effective",
    "active_revision_missing_tool_search_mode",
    "action_capability_scope_mismatch",
    "action_capability_revision_mismatch",
    "gateway_profile_missing",
    "gateway_profile_scope_mismatch",
    "gateway_profile_revision_mismatch",
    "gateway_missing_tool_search_mode",
    "decision_revision_not_found",
    "governance_decision_id_mismatch",
    "governance_tenant_mismatch",
    "governance_persona_mismatch",
    "governance_target_type_mismatch",
    "governance_target_id_mismatch",
    "governance_digest_mismatch",
    "revoked_grant_still_in_effective_tools",
    "revoked_grant_still_in_gateway_allow",
    "approved_grant_missing_from_effective_tools",
    "approved_grant_missing_from_gateway_allow",
    "effective_revision_without_approved_governance_decision",
    "request_decision_binding_mismatch",
    "request_governance_digest_mismatch",
})
PROFILE_FAILURE_PREFIX_CODES = frozenset({
    "persona_tool_profile_read_failed",
    "action_capability_read_failed",
    "gateway_profile_read_failed",
    "governance_readback_failed",
    "request_readback_failed",
    "active_revision_missing_v3_tools",
    "daily_cycle_missing_v3_tools",
    "gateway_missing_v3_tools",
})
MCP_GENERAL_REASON_CODES = frozenset({
    "governance_grant_missing",
    "broker_contract_unavailable",
    "connector_unavailable",
    "owner_not_executable",
    "tool_not_offered",
})
MCP_REASON_LAYERS = ("governance", "revision", "daily", "gateway", "snapshot", "approved_delta")
MCP_LAYER_SHORT_CODES: dict[str, str] = {
    "governance": "g",
    "revision": "r",
    "daily": "d",
    "gateway": "w",
    "snapshot": "s",
    "approved_delta": "a",
}
MCP_SHORT_CODE_LAYERS: dict[str, str] = {
    short: layer for layer, short in MCP_LAYER_SHORT_CODES.items()
}
MCP_LAYER_REASON_CODES = frozenset({
    "grant_missing",
    "grant_binding_mismatch",
    "server_identity_mismatch",
    "tool_version_mismatch",
    "schema_digest_mismatch",
    "data_entitlement_denied",
    "data_classes_mismatch",
    "read_write_behavior_mismatch",
    "capability_expired",
    "expiry_unverified",
})
PROFILE_SKIP_REASONS = frozenset({
    "no_grant_bound_revision",
    "no_applicable_persona_evidence",
    "probe_env_incomplete",
})


def _classify_profile_failure(raw: Any) -> str:
    if isinstance(raw, str):
        if raw in PROFILE_FAILURE_EXACT_CODES:
            return raw
        prefix, sep, _ = raw.partition(":")
        if sep and prefix in PROFILE_FAILURE_PREFIX_CODES:
            return prefix
    return "unknown_profile_failure"


def _classify_skip_reason(raw: Any) -> str:
    return raw if isinstance(raw, str) and raw in PROFILE_SKIP_REASONS else "unknown_skip_reason"


def _classify_mcp_reasons(mcp_tools: Any) -> tuple[dict[str, str], list[str]]:
    layer_codes: dict[str, set[str]] = {}
    general_codes: set[str] = set()
    for check in _mapping(mcp_tools).values():
        if not isinstance(check, Mapping):
            continue
        reasons = check.get("reasons")
        if not isinstance(reasons, list):
            continue
        for reason in reasons:
            if not isinstance(reason, str):
                general_codes.add("unknown_mcp_reason")
                continue
            if reason in MCP_GENERAL_REASON_CODES:
                general_codes.add(reason)
                continue
            layer, sep, code = reason.partition(":")
            if sep and layer in MCP_REASON_LAYERS and code in MCP_LAYER_REASON_CODES:
                layer_codes.setdefault(code, set()).add(layer)
            elif sep and layer in MCP_REASON_LAYERS:
                layer_codes.setdefault("unknown_mcp_reason", set()).add(layer)
            else:
                general_codes.add("unknown_mcp_reason")
    compact_mcp = {
        code: "".join(MCP_LAYER_SHORT_CODES[layer] for layer in MCP_REASON_LAYERS if layer in layers)
        for code, layers in sorted(layer_codes.items())
    }
    return compact_mcp, sorted(general_codes)


def _summary_size(summary: Mapping[str, Any]) -> int:
    return len(json.dumps({"summary": summary}, sort_keys=True, separators=(",", ":")))


def _persona_size(row: Mapping[str, Any]) -> int:
    return len(json.dumps(row, sort_keys=True, separators=(",", ":")))


def _count_persona_reasons(row: Mapping[str, Any]) -> int:
    total = len(row["profile"]) if isinstance(row.get("profile"), list) else 0
    total += len(row["mcp_general"]) if isinstance(row.get("mcp_general"), list) else 0
    mcp = row.get("mcp")
    if isinstance(mcp, Mapping):
        total += sum(len(v) for v in mcp.values() if isinstance(v, str))
    return total


def _redundant_mcp_codes(mcp: Mapping[str, str]) -> list[str]:
    if len(mcp) <= 1:
        return []
    layer_counts: dict[str, int] = {}
    for letters in mcp.values():
        for ch in letters:
            layer_counts[ch] = layer_counts.get(ch, 0) + 1
    return [
        code for code, letters in mcp.items()
        if all(layer_counts.get(ch, 0) > 1 for ch in letters)
    ]


def _clone_persona_summary(entry: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(entry)
    if "profile" in out:
        out["profile"] = list(out["profile"])
    if "mcp" in out:
        out["mcp"] = dict(out["mcp"])
    if "mcp_general" in out:
        out["mcp_general"] = list(out["mcp_general"])
    return out


def _build_summary_payload(
    *,
    base: Mapping[str, Any],
    personas: list[dict[str, Any]],
    incomplete: bool,
    omitted_personas: int,
    omitted_reasons: int,
) -> dict[str, Any]:
    out: dict[str, Any] = {**base, "incomplete": incomplete, "personas": personas}
    if any("mcp" in row for row in personas):
        out["layers"] = dict(MCP_SHORT_CODE_LAYERS)
    if incomplete:
        out["omitted_personas"] = omitted_personas
        if omitted_reasons > 0:
            out["omitted_reasons"] = omitted_reasons
    return out


def _trim_fair_step(working: list[dict[str, Any]], trimmed_by_i: dict[int, int]) -> bool:
    """Execute one fair trim step across personas, protecting pre-MCP profile causes."""
    # Phase 1: redundant MCP layer codes (zero layer loss).
    phase1 = [
        row for row in working
        if row.get("status") == "failed" and _redundant_mcp_codes(row.get("mcp") or {})
    ]
    if phase1:
        target = max(phase1, key=lambda r: (len(r["mcp"]), _persona_size(r), r["i"]))
        mcp = target["mcp"]
        code = min(_redundant_mcp_codes(mcp), key=lambda c: (len(mcp[c]), -len(c), c))
        trimmed_by_i[target["i"]] += len(mcp.pop(code))
        return True

    # Phase 2: extra mcp_general codes (keep >= 1).
    phase2 = [
        row for row in working
        if isinstance(row.get("mcp_general"), list) and len(row["mcp_general"]) > 1
    ]
    if phase2:
        target = max(phase2, key=lambda r: (len(r["mcp_general"]), _persona_size(r), r["i"]))
        code = max(target["mcp_general"], key=lambda c: (len(c), c))
        target["mcp_general"].remove(code)
        trimmed_by_i[target["i"]] += 1
        return True

    # Phase 3: extra pre-MCP profile codes (keep >= 1; strictly after Phases 1 & 2).
    phase3 = [
        row for row in working
        if isinstance(row.get("profile"), list) and len(row["profile"]) > 1
    ]
    if phase3:
        target = max(phase3, key=lambda r: (len(r["profile"]), _persona_size(r), r["i"]))
        code = max(target["profile"], key=lambda c: (len(c), c))
        target["profile"].remove(code)
        trimmed_by_i[target["i"]] += 1
        return True

    # Phase 4: drop non-failing personas (passed first, then skipped).
    for status in ("passed", "skipped"):
        candidates = [row for row in working if row.get("status") == status]
        if candidates:
            victim = max(candidates, key=lambda r: r["i"])
            working.remove(victim)
            return True

    # Phase 5a: last-resort non-redundant MCP codes (keep >= 1 MCP code per persona).
    phase5a = [
        row for row in working
        if isinstance(row.get("mcp"), dict) and len(row["mcp"]) > 1
    ]
    if phase5a:
        target = max(phase5a, key=lambda r: (len(r["mcp"]), _persona_size(r), r["i"]))
        mcp = target["mcp"]
        code = min(mcp, key=lambda c: (len(mcp[c]), -len(c), c))
        trimmed_by_i[target["i"]] += len(mcp.pop(code))
        return True

    # Phase 5b: drop excess personas before emptying the last reasons on kept ones.
    if len(working) > 1:
        victim = max(working, key=lambda r: r["i"])
        working.remove(victim)
        if victim.get("status") == "failed":
            trimmed_by_i[victim["i"]] += _count_persona_reasons(victim)
        return True

    # Phase 5c: single remaining persona — empty MCP before profile.
    if working:
        only = working[0]
        if "mcp_general" in only:
            trimmed_by_i[only["i"]] += len(only.pop("mcp_general"))
            return True
        if "mcp" in only:
            trimmed_by_i[only["i"]] += sum(len(v) for v in only.pop("mcp").values())
            return True
        # Phase 5d: empty profile LAST.
        if "profile" in only:
            trimmed_by_i[only["i"]] += len(only.pop("profile"))
            return True
        # Phase 5e: drop final empty persona entry.
        victim = working.pop()
        if victim.get("status") == "failed":
            trimmed_by_i[victim["i"]] += _count_persona_reasons(victim)
        return True
    return False


def build_profile_revision_summary(
    report: Mapping[str, Any],
    *,
    max_chars: int = PROFILE_REVISION_SUMMARY_BUDGET,
) -> dict[str, Any]:
    """Build a bounded, allowlist-only summary safe to keep in the clipped report tail."""
    raw_reports = report.get("reports")
    reports = [r for r in raw_reports if isinstance(r, Mapping)] if isinstance(raw_reports, list) else []
    full_personas: list[dict[str, Any]] = []
    passed = 0
    failed = 0
    skipped = 0
    profile_failed = 0
    mcp_failed = 0
    for idx, item in enumerate(reports):
        if item.get("not_applicable"):
            skipped += 1
            full_personas.append({
                "i": idx,
                "status": "skipped",
                "skip_reason": _classify_skip_reason(item.get("reason")),
            })
            continue
        if item.get("passed") is True:
            passed += 1
            full_personas.append({"i": idx, "status": "passed"})
            continue
        failed += 1
        mcp_tools = _mapping(item.get("mcp_tools"))
        mcp_failure_strings = {
            f"{tool}:{reason}"
            for tool, check in mcp_tools.items()
            if isinstance(check, Mapping)
            for reason in (check.get("reasons") if isinstance(check.get("reasons"), list) else [])
            if isinstance(reason, str)
        }
        raw_failures = item.get("failures") if isinstance(item.get("failures"), list) else []
        profile_codes = sorted({
            _classify_profile_failure(f)
            for f in raw_failures
            if not (isinstance(f, str) and f in mcp_failure_strings)
        })
        mcp_summary, mcp_general = _classify_mcp_reasons(mcp_tools)
        profile_ok = item.get("profile_readback_passed") is True
        if not profile_ok or profile_codes:
            profile_failed += 1
        if mcp_summary or mcp_general:
            mcp_failed += 1
        entry: dict[str, Any] = {
            "i": idx,
            "status": "failed",
            "profile_readback_passed": profile_ok,
        }
        if profile_codes:
            entry["profile"] = profile_codes
        if mcp_summary:
            entry["mcp"] = mcp_summary
        if mcp_general:
            entry["mcp_general"] = mcp_general
        full_personas.append(entry)

    overall_status = (
        "skipped" if report.get("status") == "skipped"
        else ("passed" if report.get("passed") is True else "failed")
    )
    base: dict[str, Any] = {
        "cohort": len(reports),
        "applicable": passed + failed,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "profile_failed": profile_failed,
        "mcp_failed": mcp_failed,
        "status": overall_status,
        "detail_truncated": False,
    }
    if overall_status == "skipped":
        base["skip_reason"] = _classify_skip_reason(report.get("reason"))
    summary = _build_summary_payload(
        base=base,
        personas=full_personas,
        incomplete=False,
        omitted_personas=0,
        omitted_reasons=0,
    )
    if _summary_size(summary) <= max_chars:
        return summary

    working = [_clone_persona_summary(row) for row in full_personas]
    trimmed_by_i: dict[int, int] = {row["i"]: 0 for row in working}
    while True:
        current = _build_summary_payload(
            base=base,
            personas=working,
            incomplete=True,
            omitted_personas=len(full_personas) - len(working),
            omitted_reasons=sum(trimmed_by_i.values()),
        )
        if _summary_size(current) <= max_chars:
            return current
        if not _trim_fair_step(working, trimmed_by_i):
            return current


def format_profile_revision_output(
    report: Mapping[str, Any],
    *,
    detail_limit: int = PROFILE_REVISION_DETAIL_LIMIT,
    summary_budget: int = PROFILE_REVISION_SUMMARY_BUDGET,
) -> str:
    """Serialize one JSON report with a bounded allowlist summary sorted to the tail."""
    effective_budget = min(summary_budget, max(0, detail_limit - 2))
    summary = build_profile_revision_summary(report, max_chars=effective_budget)
    payload = {**report, "summary": summary}
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if len(rendered) > detail_limit:
        summary["detail_truncated"] = True
        rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return rendered
