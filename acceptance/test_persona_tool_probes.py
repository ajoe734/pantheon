"""PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC3/AC4: the five persona tool probes fail closed.

Each probe is exercised on a valid state (passes) and on the regression it exists to catch (fails), and on
"nothing to verify" (not applicable -> exit 77, never a pass).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from acceptance import persona_mcp_registration_check as mcp_check
from acceptance import persona_research_authority_check as p2c_check
from acceptance import persona_tool_probe_support as support
from acceptance.persona_tool_gap_intake_check import verify_tool_gap_intake_http
from acceptance.persona_tool_profile_revision_check import verify_profile_revision_readback

ROOT = Path(__file__).resolve().parents[1]
T, P, D, R = "tenant-a", "persona-a", "toolcap-1", "tcr-1"
DIGEST = "a" * 64


def _load(name):
    path = ROOT / "acceptance" / "probes" / name
    loader = importlib.machinery.SourceFileLoader(f"probe_{name.replace('-', '_')}", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _routes(table):
    def get(path):
        base = path.split("?")[0]
        value = table[base]
        if isinstance(value, Exception):
            raise value
        return value
    return get


# ---------------------------------------------------------------- P1-A
def _p1a(approved: bool, *, profile_changed: bool, bound_state: str | None):
    probe = _load("persona-tool-capability-request-readback")
    req = {"request_id": R, "version": 1, "tenant_id": T, "persona_id": P, "run_purpose": "daily_cycle",
           "content_digest": DIGEST, "profile_changed": profile_changed, "governance_decision_id": D,
           "request": {"capability_gap_type": "existing_tool_permission"}}
    gov = {"decision_id": D, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request",
           "target_id": R, "target_version": "1", "proposal_content_digest": DIGEST,
           "decision_state": "decided" if approved else "proposed",
           "decision": "approved" if approved else None}
    revisions = [] if bound_state is None else [{"revision_id": "r2", "state": bound_state,
                                                 "grant_binding": {"request_id": R, "decision_id": D}}]
    persona_get = _routes({f"/api/personas/{P}/tool-capability-requests/{R}": req,
                           f"/api/personas/{P}/tool-profile": {"revisions": revisions}})
    return probe.verify_readback(persona_get=persona_get, governance_get=lambda _p: gov,
                                 tenant_id=T, persona_id=P, request_id=R)


def test_p1a_profile_changed_is_checked_against_independent_revision_lineage():
    assert _p1a(False, profile_changed=False, bound_state=None)["passed"] is True
    assert _p1a(True, profile_changed=True, bound_state="effective")["passed"] is True
    # self-reported flag alone is not trusted:
    assert "profile_changed_without_effective_revision" in _p1a(True, profile_changed=True, bound_state=None)["failures"]
    assert "profile_revision_effective_but_profile_changed_false" in _p1a(True, profile_changed=False, bound_state="effective")["failures"]
    assert "profile_revision_bound_before_approval" in _p1a(False, profile_changed=False, bound_state="effective")["failures"]
    assert "profile_changed_before_approval" in _p1a(False, profile_changed=True, bound_state=None)["failures"]


def test_p1a_previously_approved_then_revoked_is_not_a_false_failure():
    def revoked(bound_state, profile_changed=True):
        probe = _load("persona-tool-capability-request-readback")
        req = {"request_id": R, "version": 1, "tenant_id": T, "persona_id": P, "run_purpose": "daily_cycle",
               "content_digest": DIGEST, "profile_changed": profile_changed, "governance_decision_id": D,
               "status": "revoked", "request": {"capability_gap_type": "existing_tool_permission"}}
        gov = {"decision_id": D, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request",
               "target_id": R, "target_version": "1", "proposal_content_digest": DIGEST,
               "decision_state": "revoked", "decision": "approved"}
        revisions = [{"revision_id": "r2", "state": bound_state, "grant_binding": {"request_id": R, "decision_id": D}}]
        persona_get = _routes({f"/api/personas/{P}/tool-capability-requests/{R}": req,
                               f"/api/personas/{P}/tool-profile": {"revisions": revisions}})
        return probe.verify_readback(persona_get=persona_get, governance_get=lambda _p: gov,
                                     tenant_id=T, persona_id=P, request_id=R)

    assert revoked("superseded")["passed"] is True
    assert "profile_revision_bound_before_approval" not in revoked("revoked")["failures"] if not revoked("revoked")["passed"] else True
    assert "revoked_grant_revision_still_effective" in revoked("effective")["failures"]


def test_p1a_header_and_empty_env_skip():
    probe_path = ROOT / "acceptance" / "probes" / "persona-tool-capability-request-readback"
    assert "# acceptance-compose-service: persona" in probe_path.read_text().splitlines()[:6]
    probe = _load("persona-tool-capability-request-readback")
    assert probe.main() == 77


# ---------------------------------------------------------------- P1-B
def _p1b(*, eff, gw_rev="r2", gw_allow=("tool_search",), gov_state="decided", decision="approved", rev_state="effective",
         gateway=True, grants=True):
    revisions = [{"revision_id": "r1", "state": "superseded" if grants else "effective"}]
    if grants:
        revisions.append({"revision_id": "r2", "state": rev_state, "approved_delta": {"added_tools": ["tool_search"]},
                          "grant_binding": {"request_id": R, "decision_id": D, "content_digest": DIGEST}})
    persona_get = _routes({
        f"/api/personas/{P}/tool-profile": {"tenant_id": T, "persona_id": P, "active_revision": "r2" if grants else "r1",
                                            "revisions": revisions},
        f"/api/personas/{P}/action-capability": {"snapshot_id": "s1", "active_profile_revision": "r2" if grants else "r1",
                                                 "effective_tools": list(eff)},
        f"/api/personas/{P}/tool-capability-requests/{R}": {"governance_decision_id": D, "content_digest": DIGEST},
    })
    gov = {"decision_id": D, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request", "target_id": R,
           "proposal_content_digest": DIGEST, "decision_state": gov_state, "decision": decision}
    gw = _routes({f"/api/openclaw-adapter/agents/persona/{P}/tool-profile": {
        "status": "ok", "profile": {"profile_revision": gw_rev, "tools": {"allow": list(gw_allow)}}}}) if gateway else None
    return verify_profile_revision_readback(persona_get=persona_get, governance_get=lambda _p: gov, tenant_id=T,
                                            persona_id=P, gateway_get=gw)


def test_p1b_passes_only_when_grant_survives_in_owner_snapshot_and_gateway():
    ok = _p1b(eff=["persona_memory_recall", "tool_search"])
    assert ok["passed"] is True and ok["gateway_checked"] is True


@pytest.mark.parametrize("kwargs,failure", [
    (dict(eff=["persona_memory_recall"]), "approved_grant_missing_from_effective_tools"),  # daily ensure dropped it
    (dict(eff=["tool_search"], gw_allow=()), "approved_grant_missing_from_gateway_allow"),
    (dict(eff=["tool_search"], gw_rev="r1"), "gateway_profile_revision_mismatch"),  # Gateway lacks the revision
    (dict(eff=["tool_search"], gov_state="revoked", decision="approved"), "revoked_grant_still_in_effective_tools"),
    (dict(eff=[], gov_state="proposed", decision=None), "effective_revision_without_approved_governance_decision"),
])
def test_p1b_fails_closed_on_each_regression(kwargs, failure):
    report = _p1b(**kwargs)
    assert report["passed"] is False and failure in report["failures"], report["failures"]


def test_p1b_no_grant_bound_revision_is_not_applicable_and_runner_skips():
    report = _p1b(eff=["persona_memory_recall"], grants=False)
    assert report.get("not_applicable") is True and report["passed"] is False
    code, out = support.run_per_persona("p", {"persona_ids": [P]}, lambda _pid: report)
    assert code == support.SKIP_EXIT and out["status"] == "skipped"


def test_p1b_gateway_unreadable_fails():
    persona_get = _routes({f"/api/personas/{P}/tool-profile": {"tenant_id": T, "persona_id": P, "active_revision": "r2",
        "revisions": [{"revision_id": "r2", "state": "effective", "approved_delta": {"added_tools": ["tool_search"]},
                       "grant_binding": {"request_id": R, "decision_id": D}}]},
        f"/api/personas/{P}/action-capability": {"active_profile_revision": "r2", "effective_tools": ["tool_search"]}})
    gov = {"decision_id": D, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request", "target_id": R,
           "decision_state": "decided", "decision": "approved"}
    boom = _routes({f"/api/openclaw-adapter/agents/persona/{P}/tool-profile": OSError("down")})
    report = verify_profile_revision_readback(persona_get=persona_get, governance_get=lambda _p: gov, tenant_id=T,
                                              persona_id=P, gateway_get=boom)
    assert report["passed"] is False and "gateway_profile_read_failed:OSError" in report["failures"]


# ---------------------------------------------------------------- DEV-A
def _deva(*, gap="missing_mcp_facade", state="decided", decision="approved", status="approved", kind="engineering_approval",
          summary="[engineering_outcome=pending_engineering_pickup task=T-1]", revoked_at=None, profile_changed=False):
    req = {"request_id": R, "version": 1, "tenant_id": T, "persona_id": P, "content_digest": DIGEST, "status": status,
           "profile_changed": profile_changed, "governance_decision_id": D, "persona_summary": summary,
           "request": {"capability_gap_type": gap}}
    gov = {"decision_id": D, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request", "target_id": R,
           "target_version": "1", "proposal_content_digest": DIGEST, "decision_state": state, "decision": decision,
           "revoked_at": revoked_at, "metadata": {"grant_scope": {"decision_kind": kind}}}
    return verify_tool_gap_intake_http(
        persona_get=_routes({f"/api/personas/{P}/tool-capability-requests/{R}": req}),
        governance_get=lambda _p: gov, tenant_id=T, persona_id=P, request_id=R)


def test_deva_passes_for_admitted_request_with_owner_readback():
    assert _deva()["passed"] is True


@pytest.mark.parametrize("kwargs,failure", [
    (dict(state="revoked", status="revoked"), "engineering_decision_revoked"),
    (dict(state="decided", revoked_at="2026-12-08T00:00:00Z"), "engineering_decision_revoked"),
    (dict(state="proposed", decision=None), "engineering_gap_not_approved_by_governance"),  # never admitted
    (dict(state="decided", decision="rejected"), "engineering_gap_not_approved_by_governance"),
    (dict(status="expired"), "engineering_request_not_live:expired"),
    (dict(kind="tool_use_grant"), "engineering_gap_requires_engineering_approval_decision_kind"),
    (dict(summary="Capability gap request recorded for Governance review; effective tools unchanged."),
     "engineering_receipt_not_synced_to_owner"),  # DEV-A pump never delivered the receipt
    (dict(profile_changed=True), "engineering_approval_must_not_mutate_persona_profile"),
    (dict(gap="existing_tool_permission", kind="engineering_approval"), "non_engineering_gap_must_not_hold_engineering_approval"),
])
def test_deva_fails_closed(kwargs, failure):
    report = _deva(**kwargs)
    assert report["passed"] is False and failure in report["failures"], report["failures"]


def test_deva_reconciled_governance_rejection_passes():
    report = _deva(decision="rejected", status="rejected", kind="tool_use_grant", summary="Rejected by Governance.")
    assert report["passed"] is True and report["disposition"] == "rejected_reconciled", report
    assert _deva(decision="rejected", status="declined", kind="x", summary="")["passed"] is True


@pytest.mark.parametrize("kwargs,failure", [
    (dict(status="approved", kind="x", summary=""), "rejection_not_reconciled_on_owner:approved"),
    (dict(kind="engineering_approval", summary=""), "rejected_request_leaks_engineering_approval"),
    (dict(kind="x", summary="[engineering_outcome=pending_engineering_pickup task=T-1]"), "rejected_request_leaks_engineering_outcome"),
    (dict(kind="x", summary="", profile_changed=True), "rejected_request_must_not_mutate_persona_profile"),
    (dict(kind="x", summary="", revoked_at="2026-12-08T00:00:00Z"), "engineering_decision_revoked"),
])
def test_deva_rejection_fails_closed_on_mismatch_or_leak(kwargs, failure):
    base = dict(decision="rejected", status="rejected")
    report = _deva(**{**base, **kwargs})
    assert report["passed"] is False and failure in report["failures"], report["failures"]


def _sweep(rows, govs):
    listed = _routes({f"/api/personas/{P}/tool-capability-requests": {"requests": rows}})
    return verify_tool_gap_intake_http(persona_get=listed, governance_get=lambda path: govs[path.rsplit("/", 1)[-1]],
                                       tenant_id=T, persona_id=P)


def _row(rid, did, *, gap="missing_mcp_facade", status="proposed", created="2026-12-01", summary="", profile_changed=False):
    return {"request_id": rid, "version": 1, "tenant_id": T, "persona_id": P, "content_digest": DIGEST, "status": status,
            "profile_changed": profile_changed, "governance_decision_id": did, "persona_summary": summary,
            "created_at": created, "request": {"capability_gap_type": gap}}


def _gov(rid, did, *, state="proposed", decision=None, kind=None, revoked_at=None):
    return {"decision_id": did, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request", "target_id": rid,
            "target_version": "1", "proposal_content_digest": DIGEST, "decision_state": state, "decision": decision,
            "revoked_at": revoked_at, "metadata": {"grant_scope": {"decision_kind": kind}} if kind else {}}


OUT = "[engineering_outcome=pending_engineering_pickup task=T-1]"


def test_deva_sweep_only_pending_requests_is_skipped_pending_disposition():
    report = _sweep([_row("r1", "d1"), _row("r2", "d2", status="under_review")],
                    {"d1": _gov("r1", "d1"), "d2": _gov("r2", "d2")})
    assert report["not_applicable"] is True and report["reason"] == "pending_governance_disposition" and not report["passed"]


def test_deva_sweep_prefers_newest_approved_over_rejected_and_pending():
    rows = [_row("r1", "d1", status="rejected", created="2026-12-03"), _row("r2", "d2", status="approved", created="2026-12-02", summary=OUT),
            _row("r3", "d3", status="approved", created="2026-12-01", summary=OUT), _row("r4", "d4", created="2026-12-04")]
    govs = {"d1": _gov("r1", "d1", state="decided", decision="rejected"), "d4": _gov("r4", "d4"),
            "d2": _gov("r2", "d2", state="decided", decision="approved", kind="engineering_approval"),
            "d3": _gov("r3", "d3", state="decided", decision="approved", kind="engineering_approval")}
    report = _sweep(rows, govs)
    assert report["passed"] is True and report["request_id"] == "r2"


def test_deva_sweep_passes_on_reconciled_rejection_with_pending_sibling():
    rows = [_row("r1", "d1", status="rejected"), _row("r2", "d2")]
    report = _sweep(rows, {"d1": _gov("r1", "d1", state="decided", decision="rejected"), "d2": _gov("r2", "d2")})
    assert report["passed"] is True and report["disposition"] == "rejected_reconciled" and report["request_id"] == "r1"


def test_deva_sweep_fails_closed_on_unreconciled_rejection_and_non_engineering_leak():
    bad = _sweep([_row("r1", "d1", status="proposed")], {"d1": _gov("r1", "d1", state="decided", decision="rejected")})
    assert bad["passed"] is False and not bad.get("not_applicable")
    leak = _sweep([_row("r1", "d1"), _row("r2", "d2", gap="existing_tool_permission", status="approved")],
                  {"d1": _gov("r1", "d1"), "d2": _gov("r2", "d2", state="decided", decision="approved", kind="engineering_approval")})
    assert leak["passed"] is False and any("non_engineering_gap_must_not_hold_engineering_approval" in f for f in leak["failures"])


def test_deva_sweep_superseded_or_empty_state_is_not_pending_skip():
    for st in ("superseded", ""):
        report = _sweep([_row("r1", "d1")], {"d1": _gov("r1", "d1", state=st)})
        assert report["passed"] is False and not report.get("not_applicable"), st


def test_deva_sweep_pending_leaking_engineering_metadata_fails_closed():
    grant = _sweep([_row("r1", "d1")], {"d1": _gov("r1", "d1", kind="engineering_approval")})
    assert grant["passed"] is False and not grant.get("not_applicable")
    outcome = _sweep([_row("r1", "d1", summary=OUT)], {"d1": _gov("r1", "d1")})
    assert outcome["passed"] is False and not outcome.get("not_applicable")


def test_deva_sweep_approved_does_not_mask_bad_rejected_sibling():
    rows = [_row("r1", "d1", status="approved", created="2026-12-05", summary=OUT),
            _row("r2", "d2", status="rejected", created="2026-12-04", summary=OUT, profile_changed=True),
            _row("r3", "d3", status="proposed", created="2026-12-03")]
    govs = {"d1": _gov("r1", "d1", state="decided", decision="approved", kind="engineering_approval"),
            "d2": _gov("r2", "d2", state="decided", decision="rejected", kind="engineering_approval"),
            "d3": _gov("r3", "d3")}
    report = _sweep(rows, govs)
    assert report["passed"] is False
    assert any("rejected_request_must_not_mutate_persona_profile:r2" in f for f in report["failures"])
    assert any("rejected_request_leaks_engineering_outcome:r2" in f for f in report["failures"])


def test_deva_sweep_non_engineering_governance_read_failure_fails_closed():
    rows = [_row("r1", "d1"), _row("r2", "d2", gap="existing_tool_permission")]
    listed = _routes({f"/api/personas/{P}/tool-capability-requests": {"requests": rows}})

    def gov(path):
        if path.endswith("d2"):
            raise RuntimeError("boom")
        return _gov("r1", "d1")
    report = verify_tool_gap_intake_http(persona_get=listed, governance_get=gov, tenant_id=T, persona_id=P)
    assert report["passed"] is False and any("governance_decision_read_failed" in f for f in report["failures"])


def test_deva_explicit_request_id_pending_stays_strict():
    report = _deva(state="proposed", decision=None, status="proposed")
    assert report["passed"] is False and "engineering_gap_not_approved_by_governance" in report["failures"]


def test_deva_no_engineering_request_is_not_applicable():
    listed = _routes({f"/api/personas/{P}/tool-capability-requests": {"requests": [
        {"request_id": R, "request": {"capability_gap_type": "worker_activation"}}]}})
    report = verify_tool_gap_intake_http(persona_get=listed, governance_get=lambda _p: {}, tenant_id=T, persona_id=P)
    assert report.get("not_applicable") is True


def test_deva_supervisor_probe_never_passes_without_receipt_reader():
    import sys
    sys.path.insert(0, str(ROOT / ".orchestrator"))
    from development_bridge import probe_persona_tool_gap_intake as probe

    req = {"request_id": R, "version": 1, "tenant_id": T, "persona_id": P, "run_purpose": "daily_cycle",
           "content_digest": DIGEST, "status": "approved", "profile_changed": False, "governance_decision_id": D,
           "request": {"capability_gap_type": "missing_mcp_facade"}}
    gov = {"decision_id": D, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request", "target_id": R,
           "target_version": "1", "proposal_content_digest": DIGEST, "decision_state": "revoked", "decision": "approved",
           "metadata": {}}
    revoked = probe.verify_tool_gap_intake_readback(
        persona_get=lambda _p: req, governance_get=lambda _p: gov, tenant_id=T, persona_id=P, request_id=R,
        supervisor_receipt_reader=lambda *a: {"tenant_id": T, "persona_id": P, "content_digest": DIGEST, "profile_changed": False,
                                              "engineering_task_id": "T-1", "routing_outcome": "admitted_engineering_task"})
    assert revoked["passed"] is False and "engineering_decision_revoked" in revoked["failures"]
    unverified = probe.verify_tool_gap_intake_readback(
        persona_get=lambda _p: req, governance_get=lambda _p: {**gov, "decision_state": "decided"}, tenant_id=T,
        persona_id=P, request_id=R)
    assert unverified["passed"] is False and "supervisor_receipt_unverified" in unverified["failures"]


# ---------------------------------------------------------------- DEV-B
GOOD = {"command": "node", "args": ["/app/dist/extensions/pantheon-persona-tools/dist/src/market_data_mcp.js", "--stdio"],
        "env": {"PERSONA_MARKET_DATA_MCP_ENABLED": "true"}}


def _devb(body):
    return mcp_check.verify_mcp_registration(lambda _p: body)


def test_devb_requires_live_registration_to_match_owner_activation():
    desired = {
        "pantheon-market-data-mcp": True,
        "pantheon-research-worker-gateway-mcp": False,
        "pantheon-research-authority-mcp": False,
    }
    ok = _devb({"desired_active": desired,
                "registered": {"pantheon-market-data-mcp": GOOD}, "deny_all_violations": []})
    assert ok["passed"] is True
    base = {"desired_active": desired, "deny_all_violations": []}
    miss = _devb({**base, "registered": {}})
    assert miss["passed"] is False and "pantheon-market-data-mcp:active_but_not_registered_with_gateway" in miss["failures"]
    stray = _devb({**base, "registered": {"pantheon-market-data-mcp": GOOD,
                                          "pantheon-research-authority-mcp": {**GOOD, "args": ["/x/research_authority_mcp.js", "--stdio"]}}})
    assert "pantheon-research-authority-mcp:registered_but_not_owner_active" in stray["failures"]
    leaked = _devb({**base, "registered": {"pantheon-market-data-mcp": {**GOOD, "env": {"PERSONA_TOOL_BROKER_TOKEN": "s3"}}}})
    assert any("env_key_not_activation_flag:PERSONA_TOOL_BROKER_TOKEN" in f for f in leaked["failures"])
    bad_cmd = _devb({**base, "registered": {"pantheon-market-data-mcp": {**GOOD, "command": "bash"}}})
    assert "pantheon-market-data-mcp:command_not_node" in bad_cmd["failures"]
    consult = _devb({**base, "registered": {"pantheon-market-data-mcp": GOOD}, "deny_all_violations": ["consult-t1-p1"]})
    assert consult["passed"] is False and any("deny_all_agent_policy_violation" in f for f in consult["failures"])


def test_devb_nothing_activated_is_not_applicable_and_empty_env_skips():
    report = _devb({"desired_active": {"pantheon-market-data-mcp": False,
                                       "pantheon-research-worker-gateway-mcp": False,
                                       "pantheon-research-authority-mcp": False},
                    "registered": {}, "deny_all_violations": []})
    assert report.get("not_applicable") is True and report["passed"] is False
    assert _devb({"desired_active": None})["passed"] is False  # malformed readback is a failure
    probe = _load("persona-tool-mcp-registration-readback")
    assert probe.main() == 77  # empty environment is a skip, never the old pass


def test_devb_accepts_three_governed_servers_and_exact_broker_refs_only():
    import io
    from urllib.error import HTTPError
    from integrations.openclaw.persona_agent_sync import GOVERNED_MCP_SERVERS, MCP_BROKER_REFS

    desired_all = {sid: True for sid in GOVERNED_MCP_SERVERS}
    registered_all = {
        "pantheon-market-data-mcp": {
            "command": "node",
            "args": ["/app/dist/extensions/pantheon-persona-tools/dist/src/market_data_mcp.js", "--stdio"],
            "env": {"PERSONA_MARKET_DATA_MCP_ENABLED": "true", "PERSONA_MARKET_DATA_OWNER_APPROVED": "true",
                    **MCP_BROKER_REFS},
        },
        "pantheon-research-worker-gateway-mcp": {
            "command": "node",
            "args": ["/app/dist/extensions/pantheon-persona-tools/dist/src/research_authority_mcp.js", "--worker-stdio"],
            "env": {"PERSONA_RESEARCH_WORKER_MCP_ENABLED": "true",
                    "PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED": "true", **MCP_BROKER_REFS},
        },
        "pantheon-research-authority-mcp": {
            "command": "node",
            "args": ["/app/dist/extensions/pantheon-persona-tools/dist/src/research_authority_mcp.js", "--stdio"],
            "env": {"PERSONA_RESEARCH_BACKTEST_ENABLED": "true", "PERSONA_QUANTLIB_PRICING_ENABLED": "true",
                    "PERSONA_RESEARCH_AUTHORITY_OWNER_APPROVED": "true", **MCP_BROKER_REFS},
        },
    }
    ok = _devb({"desired_active": desired_all, "registered": registered_all, "deny_all_violations": []})
    assert ok["passed"] is True, ok["failures"]

    # Missing 3rd server in desired_active fails closed.
    two_only = {k: v for k, v in desired_all.items() if k != "pantheon-research-worker-gateway-mcp"}
    malformed = _devb({"desired_active": two_only, "registered": registered_all, "deny_all_violations": []})
    assert malformed["passed"] is False and "registration_readback_malformed" in malformed["failures"]

    # Wrong stdio mode fails closed.
    wrong_worker_mode = {**registered_all, "pantheon-research-worker-gateway-mcp": {
        **registered_all["pantheon-research-worker-gateway-mcp"],
        "args": ["/app/dist/extensions/pantheon-persona-tools/dist/src/research_authority_mcp.js", "--stdio"],
    }}
    assert "pantheon-research-worker-gateway-mcp:args_not_governed_stdio_entrypoint" in _devb(
        {"desired_active": desired_all, "registered": wrong_worker_mode, "deny_all_violations": []}
    )["failures"]
    wrong_market_mode = {**registered_all, "pantheon-market-data-mcp": {
        **registered_all["pantheon-market-data-mcp"],
        "args": ["/app/dist/extensions/pantheon-persona-tools/dist/src/market_data_mcp.js", "--worker-stdio"],
    }}
    assert "pantheon-market-data-mcp:args_not_governed_stdio_entrypoint" in _devb(
        {"desired_active": desired_all, "registered": wrong_market_mode, "deny_all_violations": []}
    )["failures"]

    # Non-object env fails closed.
    bad_env = {**registered_all, "pantheon-market-data-mcp": {
        **registered_all["pantheon-market-data-mcp"], "env": ["bad"],
    }}
    assert "pantheon-market-data-mcp:env_not_object" in _devb(
        {"desired_active": desired_all, "registered": bad_env, "deny_all_violations": []}
    )["failures"]

    # Expanded, literal, or redacted broker refs are rejected.
    for key, bad_val in (
        ("PERSONA_TOOL_BROKER_URL_SECRET", "http://expanded.invalid"),
        ("PERSONA_TOOL_BROKER_URL_SECRET", "__OPENCLAW_REDACTED__"),
        ("PERSONA_TOOL_BROKER_TOKEN", "literal-secret"),
        ("PERSONA_TOOL_BROKER_TOKEN", "__OPENCLAW_REDACTED__"),
    ):
        mutated = {**registered_all, "pantheon-market-data-mcp": {
            **registered_all["pantheon-market-data-mcp"],
            "env": {**registered_all["pantheon-market-data-mcp"]["env"], key: bad_val},
        }}
        res = _devb({"desired_active": desired_all, "registered": mutated, "deny_all_violations": []})
        assert res["passed"] is False and f"pantheon-market-data-mcp:env_key_not_activation_flag:{key}" in res["failures"]

    # Safe HTTPError diagnostics include code + allowlisted tokens without leaking body secrets.
    def raise_safe_http(_path):
        body = json.dumps({
            "error_code": "GOVERNED_MCP_READBACK_FAILED",
            "reason": "invalid_governed_mcp_server",
            "message": "RuntimeError",
            "secret": "never-echo-token",
        }).encode("utf-8")
        raise HTTPError("http://adapter.invalid", 503, "Service Unavailable", {}, io.BytesIO(body))

    err_report = mcp_check.verify_mcp_registration(raise_safe_http)
    assert err_report["passed"] is False
    assert err_report["failures"] == [
        "gateway_registration_read_failed:HTTPError:503:GOVERNED_MCP_READBACK_FAILED:invalid_governed_mcp_server"
    ]
    assert "never-echo-token" not in json.dumps(err_report)

    def raise_unsafe_reason(_path):
        body = json.dumps({
            "error_code": "GOVERNED_MCP_READBACK_FAILED",
            "reason": "secret leaked with spaces",
        }).encode("utf-8")
        raise HTTPError("http://adapter.invalid", 503, "Service Unavailable", {}, io.BytesIO(body))

    unsafe_report = mcp_check.verify_mcp_registration(raise_unsafe_reason)
    assert unsafe_report["failures"] == [
        "gateway_registration_read_failed:HTTPError:503:GOVERNED_MCP_READBACK_FAILED"
    ]
    assert "secret leaked" not in json.dumps(unsafe_report)


# ---------------------------------------------------------------- P2-C
class _Registry(BaseHTTPRequestHandler):
    entry = {"registry_id": "spec-ok", "artifact_type": "strategy_spec", "artifact_state": "approved",
             "checksum": "c" * 64, "approval_decision_id": "dec-1", "approver": "gov", "approved_at": "2026-12-01T00:00:00Z",
             "metadata": {"tenant_id": T, "strategy_spec": {"strategy_id": "s", "version": 1}}}
    mode = "normal"

    def do_GET(self):  # noqa: N802
        if self.mode == "down":
            self.send_response(503)
            self.end_headers()
            return
        if self.path.endswith("/spec-ok"):
            body = json.dumps({"entry": self.entry}).encode()
            self.send_response(200)
        else:
            body, _ = b"{}", None
            self.send_response(404)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        return


@pytest.fixture
def registry(monkeypatch):
    _Registry.mode = "normal"
    server = HTTPServer(("127.0.0.1", 0), _Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("PANTHEON_REGISTRY_URL", f"http://127.0.0.1:{server.server_port}")
    yield _Registry
    server.shutdown()


def _p2c(approved_id=None):
    from services.research.experiment_orchestrator import persona_research_workflow as prw
    return p2c_check.verify_registry_enforcement(
        fetch=prw.fetch_registry_strategy_spec_entry,
        resolve=lambda sid, tenant_id, claimed: prw._registry_approved_spec(sid, tenant_id=tenant_id, registry_fetch=None,
                                                                            claimed=claimed),
        tenant_id=T, approved_spec_id=approved_id)


def test_p2c_real_registry_enforcement_refuses_forged_and_tampered_specs(registry):
    forged_only = _p2c()
    assert forged_only["passed"] is True and forged_only["forged_refused"] is True
    assert forged_only["approved_path"] == "not_exercised"
    full = _p2c("spec-ok")
    assert full["passed"] is True and full["approved_path"] == "exercised", full["failures"]


def test_p2c_fails_when_registry_unreachable_or_enforcement_missing(registry):
    registry.mode = "down"
    down = _p2c()
    assert down["passed"] is False and "registry_unreachable_cannot_prove_enforcement" in down["failures"]
    accepting = p2c_check.verify_registry_enforcement(
        fetch=lambda sid: {"registry_id": sid}, resolve=lambda *a, **k: ({}, {}), tenant_id=T)
    assert accepting["passed"] is False and "forged_strategy_spec_not_refused" in accepting["failures"]
    lax = p2c_check.verify_registry_enforcement(
        fetch=lambda sid: (_ for _ in ()).throw(type("E", (Exception,), {"reason": "strategy_spec_not_approved"})()),
        resolve=lambda sid, tenant_id, claimed: ({"s": 1}, {"checksum": "x"}), tenant_id=T, approved_spec_id="spec-ok")
    assert lax["passed"] is False
    assert {"cross_tenant_resolution_not_refused", "tampered_checksum_not_refused",
            "tampered_strategy_spec_not_refused"} <= set(lax["failures"])

@pytest.mark.parametrize("layer", ["active_revision", "daily_cycle", "gateway"])
@pytest.mark.parametrize("granted", [True, False])
def test_v3_profile_probe_checks_missing_native_before_grant_skip(monkeypatch, layer, granted):
    from integrations.openclaw.persona_agent_sync import PERSONA_NATIVE_AGENT_TOOL_PROFILE

    pid = "persona-2448c7053e33ea48da47"
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", raising=False)
    monkeypatch.delenv("PANTHEON_PERSONA_NATIVE_V3_PERSONA_IDS", raising=False)
    market = "market_data_get_snapshot"
    full = PERSONA_NATIVE_AGENT_TOOL_PROFILE["allow"] + ([market] if granted else [])
    rev = {"state": "effective", "revision_id": "r4", "allowed_tools": list(full), "tool_search": {"mode": "tools"}}
    if granted:
        rev.update(grant_binding={"decision_id": D}, approved_delta={"added_tools": [market]})
    state = {"tenant_id": T, "persona_id": pid, "active_revision": "r4", "revisions": [rev]}
    daily = {"active_profile_revision": "r4", "effective_tools": list(full)}
    gateway = {"allow": list(full), "toolSearch": {"mode": "tools"}}
    gov = {"decision_id": D, "tenant_id": T, "persona_id": pid, "target_type": "tool_capability_request",
           "decision_state": "decided", "decision": "approved"}

    def verify(_pid):
        return verify_profile_revision_readback(
            persona_id=_pid, tenant_id=T, governance_get=lambda _: gov,
            persona_get=_routes({f"/api/personas/{pid}/tool-profile": state,
                                 f"/api/personas/{pid}/action-capability": daily}),
            gateway_get=lambda _: {"profile": {"profile_revision": "r4", "tools": gateway, **profile}},
        )

    profile = _market_contract_fixture(rev, daily, gov) if granted else {}
    cfg = {"persona_ids": [pid]}
    assert support.run_per_persona("p", cfg, verify)[0] == (0 if granted else support.SKIP_EXIT)
    rows = {"active_revision": rev["allowed_tools"], "daily_cycle": daily["effective_tools"], "gateway": gateway["allow"]}
    for tool in ("tool_search", "tool_describe", "tool_call", "sessions_spawn", "sessions_yield", "read_action_evidence_segment"):
        rows[layer].remove(tool)
        code, report = support.run_per_persona("p", cfg, verify)
        assert code == 1
        assert f"{layer}_missing_v3_tools:{tool}" in report["reports"][0]["failures"]
        rows[layer].append(tool)
    daily.setdefault("tool_pins", {})["tool_call"] = {"pin_conflict": "schema_digest_mismatch"}
    assert "daily_cycle_missing_v3_tools:tool_call" in verify(pid)["failures"]
    daily["tool_pins"].pop("tool_call")
    monkeypatch.setenv("PANTHEON_PERSONA_NATIVE_V3_ENABLED", "false")
    rows[layer].remove("tool_call")
    assert support.run_per_persona("p", cfg, verify)[0] == (0 if granted else support.SKIP_EXIT)

MARKET = "market_data_get_snapshot"
CURRENT = "sha256:da5479fc3d5b048dabca0817689b9c8b036fb8e1feb2bfcbe57f145d9f02438c"
STALE = "sha256:ec7ac0d1c62a1ee4374b44e051e85445139402d0f87e4e5c9096f4b3df6039d4"


def _market_contract_fixture(rev, daily, gov, digest=CURRENT, scope="market_daily"):
    identity = {"server_id": "pantheon-market-data-mcp", "tool_version": "1.0.0", "schema_digest": digest}
    grant = {**identity, "data_classes": [scope], "read_write_behavior": "read_only"}
    gov["metadata"] = {"grant_scope": {**grant, "granted_tools": [MARKET]}}
    pin = {**grant, "governance_decision_id": D, "expires_at": "2099-01-01T00:00:00Z"}
    rev["active_grants"] = {MARKET: dict(pin)}
    daily.update(executable=True, active_grants={MARKET: dict(pin)}, tool_pins={
        MARKET: {**identity, "governance_decision_id": D, "expires_at": pin["expires_at"]}})
    return {"pantheon_tool_grants": {MARKET: dict(pin)}, "mcp_contracts": {MARKET: {
        **identity, "schema_digest": CURRENT, "required_any_scope": ["market_daily", "tw_price_daily", "official_reference"],
        "prohibited_scopes": ["revoked"], "connector_enabled": True}}}


@pytest.mark.parametrize("digest,scope,expected", [
    (STALE, "governed_market_bars", ["schema_digest_mismatch", "data_entitlement_denied"]),
    (CURRENT, "governed_market_bars", ["data_entitlement_denied"]),
    (CURRENT, "market_daily", []),
])
def test_profile_success_does_not_certify_invocation(digest, scope, expected):
    rev = {"state": "effective", "revision_id": "r2", "allowed_tools": [MARKET],
           "grant_binding": {"decision_id": D}, "approved_delta": {"added_tools": [MARKET]}}
    daily = {"active_profile_revision": "r2", "effective_tools": [MARKET]}
    gov = {"decision_id": D, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request",
           "decision_state": "decided", "decision": "approved"}
    profile = {"profile_revision": "r2", "tools": {"allow": [MARKET]},
               **_market_contract_fixture(rev, daily, gov, digest, scope)}

    def verify():
        return verify_profile_revision_readback(tenant_id=T, persona_id=P,
            persona_get=_routes({
                f"/api/personas/{P}/tool-profile": {"tenant_id": T, "persona_id": P, "active_revision": "r2",
                                                    "revisions": [rev]},
                f"/api/personas/{P}/action-capability": daily}),
            governance_get=lambda _: gov, gateway_get=lambda _: {"profile": profile})

    report = verify()
    assert report["profile_readback_passed"] and report["passed"] == (not expected)
    check = report["mcp_tools"][MARKET]
    assert check["invocable"] is (False if expected else None)
    assert {r.split(":")[-1] for r in check["reasons"]} == set(expected)
    if not expected:
        assert check["invocation_status"] == "session_unverified"
        for pin in (daily["active_grants"][MARKET], profile["pantheon_tool_grants"][MARKET],
                    rev["active_grants"][MARKET], gov["metadata"]["grant_scope"]):
            pin["schema_digest"] = STALE
            assert not verify()["passed"]
            pin["schema_digest"] = CURRENT
        saved = daily.pop("tool_pins")
        assert "snapshot:grant_missing" in verify()["mcp_tools"][MARKET]["reasons"]
        daily["tool_pins"] = saved
        del profile["mcp_contracts"]
        assert "broker_contract_unavailable" in verify()["mcp_tools"][MARKET]["reasons"]
