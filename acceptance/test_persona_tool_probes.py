"""PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC3/AC4: the five persona tool probes fail closed.

Each probe is exercised on a valid state (passes) and on the regression it exists to catch (fails), and on
"nothing to verify" (not applicable -> exit 77, never a pass).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import threading
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

from acceptance import persona_mcp_registration_check as mcp_check
from acceptance import persona_research_authority_check as p2c_check
from acceptance import persona_tool_probe_support as support
from acceptance.persona_tool_gap_intake_check import verify_tool_gap_intake_http
from acceptance.persona_tool_profile_revision_check import verify_profile_revision_readback

from integrations.openclaw.persona_agent_sync import (
    GOVERNED_MCP_SERVERS,
    MCP_BROKER_REFS,
    build_governed_mcp_server_entry,
    governed_mcp_activation,
)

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
MARKET_SERVER = "pantheon-market-data-mcp"
WORKER_SERVER = "pantheon-research-worker-gateway-mcp"
AUTHORITY_SERVER = "pantheon-research-authority-mcp"


def _registration():
    env = {"PANTHEON_PERSONA_MCP_REGISTRATION_ENABLED": "true"}
    for spec in GOVERNED_MCP_SERVERS.values():
        env.update(dict.fromkeys((*spec["activation_envs"], spec["owner_approval_env"]), "true"))
    return {
        "desired_active": governed_mcp_activation(env),
        "registered": {sid: build_governed_mcp_server_entry(sid, env) for sid in GOVERNED_MCP_SERVERS},
        "deny_all_violations": [],
    }


def _devb(body):
    return mcp_check.verify_mcp_registration(lambda _p: body)


def test_devb_requires_live_registration_to_match_owner_activation():
    body = _registration()
    servers = body["registered"]
    assert {sid: entry["args"][1] for sid, entry in servers.items()} == {
        MARKET_SERVER: "--stdio", WORKER_SERVER: "--worker-stdio", AUTHORITY_SERVER: "--stdio"}
    ok = _devb(body)
    assert ok["passed"] and ok["registered"] == sorted(servers)
    assert "PERSONA_TOOL_BROKER" not in json.dumps(ok)
    body["desired_active"][WORKER_SERVER] = False
    assert f"{WORKER_SERVER}:registered_but_not_owner_active" in _devb(body)["failures"]
    del servers[WORKER_SERVER]
    del servers[AUTHORITY_SERVER]["env"]["PERSONA_QUANTLIB_PRICING_ENABLED"]
    assert _devb(body)["passed"]  # backtest alone activates authority
    del servers[MARKET_SERVER]
    assert f"{MARKET_SERVER}:active_but_not_registered_with_gateway" in _devb(body)["failures"]


def test_devb_nothing_activated_is_not_applicable_and_empty_env_skips():
    body = {"desired_active": governed_mcp_activation({}), "registered": {}, "deny_all_violations": []}
    report = _devb(body)
    assert report.get("not_applicable") is True and report["passed"] is False
    body["deny_all_violations"] = ["private-agent"]
    report = _devb(body)
    assert report["failures"] == ["deny_all_agent_policy_violation"] and not report.get("not_applicable")
    assert "private-agent" not in json.dumps(report)
    assert _load("persona-tool-mcp-registration-readback").main() == 77


@pytest.mark.parametrize("field", ["desired_active", "registered", "deny_all_violations"])
def test_devb_missing_readback_field(field):
    body = _registration()
    del body[field]
    assert not _devb(body)["passed"]


def test_devb_rejects_unknown_or_incomplete_server_sets_and_non_boolean_activation():
    body = _registration()
    del body["desired_active"][WORKER_SERVER]
    assert _devb(body)["failures"] == ["registration_readback_malformed"]
    body["desired_active"][WORKER_SERVER] = "private-value"
    assert "private-value" not in json.dumps(_devb(body))
    assert not _devb(body)["passed"]
    body["desired_active"][WORKER_SERVER] = True
    body["registered"]["private-key"] = {}
    assert not _devb(body)["passed"] and "private-key" not in json.dumps(_devb(body))
    assert not _devb(None)["passed"]


@pytest.mark.parametrize("sid", GOVERNED_MCP_SERVERS)
def test_devb_rejects_wrong_mode_path_command_and_extra_fields(sid):
    body = _registration()
    entry = body["registered"][sid]
    path, mode = entry["args"]
    for args in ([path, "--stdio" if mode == "--worker-stdio" else "--worker-stdio"],
                 ["/other/" + path.split("/")[-1], mode], [path, mode, "private-value"], None):
        body["registered"][sid] = dict(entry, args=args)
        assert _devb(body)["failures"] == [f"{sid}:args_not_governed_stdio_entrypoint"]
    for patch in ({"command": "private-value"}, {"private-key": "true"}, {"env": None}, {"env": []}):
        body["registered"][sid] = {**entry, **patch}
        report = _devb(body)
        assert not report["passed"] and "private" not in json.dumps(report)
    for field in ("command", "args", "env"):
        body["registered"][sid] = {k: v for k, v in entry.items() if k != field}
        assert not _devb(body)["passed"]


@pytest.mark.parametrize("sid", GOVERNED_MCP_SERVERS)
@pytest.mark.parametrize("key,field_code", [
    ("PERSONA_TOOL_BROKER_URL_SECRET", "broker_url"),
    ("PERSONA_TOOL_BROKER_TOKEN", "broker_token"),
])
@pytest.mark.parametrize("bad,state", [
    (None, "missing"),
    ("http://expanded.invalid", "mismatch"),
    ("__OPENCLAW_REDACTED__", "redacted"),
    ("literal-secret", "mismatch"),
    ("${OTHER_REFERENCE}", "mismatch"),
    ("true", "mismatch"),
])
def test_devb_only_accepts_exact_broker_references(sid, key, field_code, bad, state):
    body = _registration()
    env = body["registered"][sid]["env"]
    if bad is None:
        del env[key]
    else:
        env[key] = bad
    report = _devb(body)
    assert report["failures"] == [f"{sid}:invalid_broker_refs:{field_code}={state}"]
    assert "env" not in json.dumps(report) and key not in json.dumps(report)
    assert bad in (None, "true") or bad not in json.dumps(report)


def test_devb_requires_server_specific_activation_and_approval():
    body = _registration()
    entry = body["registered"][MARKET_SERVER]
    valid = entry["env"]
    for key in valid.keys() - MCP_BROKER_REFS.keys():
        entry["env"] = {k: v for k, v in valid.items() if k != key}
        assert not _devb(body)["passed"]
        entry["env"] = {**valid, key: "false"}
        assert not _devb(body)["passed"]
    entry["env"] = {**valid, "PERSONA_PRIVATE": "true"}
    report = _devb(body)
    assert not report["passed"] and "PERSONA_PRIVATE" not in json.dumps(report)


@pytest.mark.parametrize("code,reason,expected", [
    ("GOVERNED_MCP_READBACK_FAILED", "invalid_governed_mcp_server",
     ":GOVERNED_MCP_READBACK_FAILED:invalid_governed_mcp_server"),
    ("GOVERNED_MCP_READBACK_FAILED", "private.token", ":GOVERNED_MCP_READBACK_FAILED"),
    ("GOVERNED_MCP_READBACK_FAILED", "private text", ":GOVERNED_MCP_READBACK_FAILED"),
    ("GOVERNED_MCP_READBACK_FAILED", ["private"], ":GOVERNED_MCP_READBACK_FAILED"),
    ("AGENT_SERVICE_AUTH_MISCONFIGURED", "private", ":AGENT_SERVICE_AUTH_MISCONFIGURED"),
    ("PRIVATE_CODE", "invalid_governed_mcp_server", ""),
    ("PRIVATE_CODE", "private", ""),
])
def test_devb_503_only_reports_known_code_and_reason(code, reason, expected):
    raw = json.dumps({"error_code": code, "reason": reason, "message": "private", "env": "private"}).encode()
    error = HTTPError("http://private.invalid", 503, "private", {}, io.BytesIO(raw))
    report = mcp_check.verify_mcp_registration(_routes({"/api/openclaw-adapter/agents/mcp/governed-servers": error}))
    assert not report["passed"] and "private" not in json.dumps(report).lower()
    assert report["failures"] == ["gateway_registration_read_failed:HTTPError:503" + expected]


@pytest.mark.parametrize("reason,server_id,shape,suffix", [
    ("invalid_governed_mcp_server", WORKER_SERVER, "broker_refs", f":{WORKER_SERVER}:broker_refs"),
    ("invalid_governed_mcp_server", MARKET_SERVER, "args", f":{MARKET_SERVER}:args"),
    ("invalid_governed_mcp_server", "private", "args", ""),
    ("invalid_governed_mcp_server", MARKET_SERVER, "private", ""),
    ("invalid_governed_mcp_server", [MARKET_SERVER], "args", ""),
    ("invalid_governed_mcp_server", MARKET_SERVER, {"private": 1}, ""),
    ("invalid_governed_mcp_server", MARKET_SERVER, None, ""),
    ("readback_unavailable", MARKET_SERVER, "args", ""),
])
def test_devb_503_shape_labels_come_only_from_fixed_sets(reason, server_id, shape, suffix):
    raw = json.dumps({"error_code": "GOVERNED_MCP_READBACK_FAILED", "reason": reason,
                      "server_id": server_id, "shape": shape, "private": "private"}).encode()
    error = HTTPError("http://private.invalid", 503, "private", {}, io.BytesIO(raw))
    report = mcp_check.verify_mcp_registration(_routes({"/api/openclaw-adapter/agents/mcp/governed-servers": error}))
    assert not report["passed"] and not report.get("not_applicable")
    assert report["desired_active"] is None and report["registered"] is None
    assert report["failures"] == [
        f"gateway_registration_read_failed:HTTPError:503:GOVERNED_MCP_READBACK_FAILED:{reason}{suffix}"
    ]
    assert "private" not in json.dumps(report)


@pytest.mark.parametrize("sid", GOVERNED_MCP_SERVERS)
@pytest.mark.parametrize("issues,suffix", [
    ({"broker_url": "missing"}, ":broker_url=missing"),
    ({"broker_token": "redacted"}, ":broker_token=redacted"),
    ({"broker_url": "mismatch", "broker_token": "missing"}, ":broker_url=mismatch,broker_token=missing"),
    ({"broker_url": "redacted", "broker_token": "redacted"}, ":broker_url=redacted,broker_token=redacted"),
    ({}, ""),
    (None, ""),
    (["broker_url=missing"], ""),
    ("broker_url=missing", ""),
    ({"private_key": "missing"}, ""),
    ({"broker_url": "private_state"}, ""),
    ({"broker_url": "redacted", "private_key": "missing"}, ""),
    ({"broker_url": 123}, ""),
])
def test_devb_503_broker_ref_issues_whitelist(sid, issues, suffix):
    payload = {
        "error_code": "GOVERNED_MCP_READBACK_FAILED",
        "reason": "invalid_governed_mcp_server",
        "server_id": sid,
        "shape": "broker_refs",
    }
    if issues is not None:
        payload["broker_ref_issues"] = issues
    error = HTTPError("http://private.invalid", 503, "private", {}, io.BytesIO(json.dumps(payload).encode()))
    report = mcp_check.verify_mcp_registration(_routes({"/api/openclaw-adapter/agents/mcp/governed-servers": error}))
    assert not report["passed"] and not report.get("not_applicable")
    assert report["failures"] == [
        f"gateway_registration_read_failed:HTTPError:503:GOVERNED_MCP_READBACK_FAILED:invalid_governed_mcp_server:{sid}:broker_refs{suffix}"
    ]
    assert "private" not in json.dumps(report)


def test_devb_503_ignores_broker_ref_issues_for_other_shapes():
    payload = {
        "error_code": "GOVERNED_MCP_READBACK_FAILED",
        "reason": "invalid_governed_mcp_server",
        "server_id": MARKET_SERVER,
        "shape": "args",
        "broker_ref_issues": {"broker_url": "missing"},
    }
    error = HTTPError("http://private.invalid", 503, "private", {}, io.BytesIO(json.dumps(payload).encode()))
    report = mcp_check.verify_mcp_registration(_routes({"/api/openclaw-adapter/agents/mcp/governed-servers": error}))
    assert report["failures"] == [
        f"gateway_registration_read_failed:HTTPError:503:GOVERNED_MCP_READBACK_FAILED:invalid_governed_mcp_server:{MARKET_SERVER}:args"
    ]


def test_devb_untrusted_errors_and_oversized_diagnostics():
    for error, suffix in [
        (type("PrivateName", (Exception,), {})("private"), ""),
        (HTTPError("", 401, "private", {}, io.BytesIO()), ":HTTPError:401"),
        (HTTPError("", 599, "private", {}, io.BytesIO()), ":HTTPError"),
        (HTTPError("", 503, "private", {}, io.BytesIO(b"private")), ":HTTPError:503"),
        (HTTPError("", 503, "private", {}, io.BytesIO(
            b'{"error_code":"GOVERNED_MCP_READBACK_FAILED"}' + b" " * 4096)), ":HTTPError:503"),
    ]:
        def fail(_):
            raise error
        assert mcp_check.verify_mcp_registration(fail)["failures"] == ["gateway_registration_read_failed" + suffix]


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
    rev["approved_delta"]["tool_pins"] = {MARKET: dict(pin)}
    daily.update(executable=True, active_grants={MARKET: dict(pin)}, tool_pins={
        MARKET: {**identity, "governance_decision_id": D, "expires_at": pin["expires_at"]}})
    return {"pantheon_tool_grants": {MARKET: dict(pin)}, "mcp_contracts": {MARKET: {
        **identity, "schema_digest": CURRENT, "required_any_scope": ["market_daily", "tw_price_daily", "official_reference"],
        "prohibited_scopes": ["revoked"], "connector_enabled": True}}}


@pytest.mark.parametrize("inherited", [False, True])
@pytest.mark.parametrize("digest,scope,expected", [
    (STALE, "governed_market_bars", ["schema_digest_mismatch", "data_entitlement_denied"]),
    (CURRENT, "governed_market_bars", ["data_entitlement_denied"]),
    (STALE, "market_daily", ["schema_digest_mismatch"]),
    (CURRENT, "market_daily", []),
])
def test_profile_success_does_not_certify_invocation(digest, scope, expected, inherited):
    rev = {"state": "effective", "revision_id": "r2", "allowed_tools": [MARKET],
           "grant_binding": {"decision_id": D}, "approved_delta": {"added_tools": [MARKET]}}
    daily = {"tenant_id": T, "persona_id": P, "snapshot_id": "snap", "active_profile_revision": "r2",
             "effective_tools": [MARKET]}
    gov = {"decision_id": D, "tenant_id": T, "persona_id": P, "target_type": "tool_capability_request",
           "decision_state": "decided", "decision": "approved"}
    profile = {"tenant_id": T, "agent_id": P, "profile_revision": "r2", "tools": {"allow": [MARKET]},
               **_market_contract_fixture(rev, daily, gov, digest, scope)}
    delta = rev["approved_delta"]
    revisions = [rev]
    if inherited:
        # A later decision supersedes the revision but carries forward this grant.
        revisions.insert(0, {**deepcopy(rev), "revision_id": "r1", "state": "superseded"})
        delta = revisions[0]["approved_delta"]
        rev.update(grant_binding={"decision_id": "later"}, approved_delta={"tool_pins": {}})

    def verify():
        return verify_profile_revision_readback(tenant_id=T, persona_id=P,
            decision_id=D if inherited else None,
            persona_get=_routes({
                f"/api/personas/{P}/tool-profile": {"tenant_id": T, "persona_id": P, "active_revision": "r2",
                                                    "revisions": revisions},
                f"/api/personas/{P}/action-capability": daily}),
            governance_get=lambda _: gov, gateway_get=lambda _: {"profile": profile})

    report = verify()
    assert report["profile_readback_passed"] and report["passed"] == (not expected)
    check = report["mcp_tools"][MARKET]
    assert check["invocable"] is (False if expected else None)
    assert check["contract_matches"] == (not expected)
    assert check["invocation_status"] == ("unavailable" if expected else "session_unverified")
    pins = {
        "governance": gov["metadata"]["grant_scope"],
        "revision": rev["active_grants"][MARKET],
        "daily": daily["active_grants"][MARKET],
        "gateway": profile["pantheon_tool_grants"][MARKET],
        "snapshot": daily["tool_pins"][MARKET],
        "approved_delta": delta["tool_pins"][MARKET],
    }
    # The bound snapshot has identity and expiry only. Scope lives on the daily grant.
    assert set(check["reasons"]) == {
        f"{layer}:{reason}" for layer in pins for reason in expected
        if layer != "snapshot" or reason != "data_entitlement_denied"
    }
    if expected:
        return
    for layer, pin in pins.items():
        pin["schema_digest"] = STALE
        assert verify()["failures"] == [f"{MARKET}:{layer}:schema_digest_mismatch"]
        pin["schema_digest"] = CURRENT
    for layer, source in (("snapshot", daily), ("approved_delta", delta)):
        saved = source.pop("tool_pins")
        assert verify()["failures"] == [f"{MARKET}:{layer}:grant_missing"]
        source["tool_pins"] = saved
    for source, failure in ((daily, "action_capability_scope_mismatch"), (profile, "gateway_profile_scope_mismatch"),
                            (gov, "governance_tenant_mismatch")):
        source["tenant_id"] = "other-tenant"
        denied = verify()
        assert not denied["passed"] and denied["failures"] == [failure] and not denied["mcp_tools"]
        source["tenant_id"] = T
    if inherited:
        # A later grant for the same name no longer belongs to the selected decision.
        for layer in ("revision", "daily", "gateway", "snapshot"):
            pins[layer]["governance_decision_id"] = "later"
        assert MARKET not in verify()["mcp_tools"]
        for layer in ("revision", "daily", "gateway", "snapshot"):
            pins[layer]["governance_decision_id"] = D
    del profile["mcp_contracts"]
    assert "broker_contract_unavailable" in verify()["mcp_tools"][MARKET]["reasons"]


def _extract_tail_summary(tail: str) -> dict:
    marker = ',"summary":'
    pos = tail.rfind(marker)
    assert pos != -1, f"missing summary marker in tail: {tail[:120]}"
    assert tail.endswith("}"), tail[-40:]
    raw_summary = tail[pos + len(marker):-1]
    return json.loads(raw_summary)


def _expand_mcp_layers(summary: dict, persona_row: dict) -> dict[str, list[str]]:
    legend = summary["layers"]
    expanded: dict[str, list[str]] = {}
    for code, letters in (persona_row.get("mcp") or {}).items():
        for ch in letters:
            expanded.setdefault(legend[ch], []).append(code)
    return {layer: sorted(codes) for layer, codes in expanded.items()}


def test_p1b_cli_three_persona_clipped_tail_preserves_summary_and_strips_private(monkeypatch, capsys):
    from acceptance import persona_tool_profile_revision_check as p1b_check
    from scripts import dev_acceptance_stage as stage

    probe = _load("persona-tool-profile-revision-readback")
    tenant = "tenant-fictional"
    p0, p1, p2 = "persona-alpha-001", "persona-beta-002", "persona-gamma-003"
    dec, req = "toolcap-fictional-001", "tcr-fictional-001"
    rev_id = "persona-tool-profile-v3:long-revision-label-" + "a" * 30
    snap_id = "snap-" + p0 + "-" + "b" * 30
    identity = {"server_id": "pantheon-market-data-mcp", "tool_version": "1.0.0", "schema_digest": STALE}
    grant = {**identity, "data_classes": ["governed_market_bars"], "read_write_behavior": "read_only"}
    pin = {**grant, "governance_decision_id": dec, "expires_at": "2099-01-01T00:00:00Z"}
    rev0 = {
        "state": "effective",
        "revision_id": rev_id,
        "allowed_tools": [MARKET],
        "grant_binding": {"decision_id": dec, "request_id": req, "content_digest": DIGEST},
        "approved_delta": {"added_tools": [MARKET], "tool_pins": {MARKET: dict(pin)}},
        "active_grants": {MARKET: dict(pin)},
    }
    daily0 = {
        "tenant_id": tenant, "persona_id": p0, "snapshot_id": snap_id,
        "active_profile_revision": rev_id, "effective_tools": [MARKET], "executable": True,
        "active_grants": {MARKET: dict(pin)},
        "tool_pins": {MARKET: {**identity, "governance_decision_id": dec, "expires_at": pin["expires_at"]}},
    }
    gov0 = {
        "decision_id": dec, "tenant_id": tenant, "persona_id": p0,
        "target_type": "tool_capability_request", "target_id": req,
        "proposal_content_digest": DIGEST, "decision_state": "decided", "decision": "approved",
        "metadata": {"grant_scope": {**grant, "granted_tools": [MARKET]}},
    }
    gw0 = {
        "profile": {
            "tenant_id": tenant, "agent_id": p0,
            "profile_revision": "persona-tool-profile-v3:stale-gateway-label-" + "c" * 30,
            "tools": {"allow": [MARKET]},
            "pantheon_tool_grants": {MARKET: dict(pin)},
            "mcp_contracts": {MARKET: {
                **identity, "schema_digest": CURRENT,
                "required_any_scope": ["market_daily", "tw_price_daily"],
                "prohibited_scopes": ["revoked"], "connector_enabled": True,
            }},
        }
    }

    class PrivateRequestError(RuntimeError):
        pass

    def persona_get(path):
        base = path.split("?")[0]
        if base == f"/api/personas/{p0}/tool-profile":
            return {"tenant_id": tenant, "persona_id": p0, "active_revision": rev_id, "revisions": [rev0]}
        if base == f"/api/personas/{p0}/action-capability":
            return daily0
        if base == f"/api/personas/{p0}/tool-capability-requests/{req}":
            raise PrivateRequestError("private-upstream-detail")
        for p in (p1, p2):
            if base == f"/api/personas/{p}/tool-profile":
                return {"tenant_id": tenant, "persona_id": p, "active_revision": "persona-tool-profile-v3:skip",
                        "revisions": [{"revision_id": "persona-tool-profile-v3:skip", "state": "effective"}]}
            if base == f"/api/personas/{p}/action-capability":
                return {"tenant_id": tenant, "persona_id": p, "snapshot_id": "cap-advisory-" + p,
                        "active_profile_revision": "persona-tool-profile-v3:skip", "effective_tools": []}
        raise KeyError(path)

    env = {
        "PANTHEON_PERSONA_READ_TOKEN": "tok-persona-secret",
        "PANTHEON_GOVERNANCE_READ_TOKEN": "tok-gov-secret",
        "PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL": "http://adapter.invalid",
        "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN": "tok-adapter-secret",
        "PANTHEON_PROBE_TENANT_ID": tenant,
        "PANTHEON_PROBE_PERSONA_ID": f"{p0},{p1},{p2}",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(probe, "persona_getter", lambda _cfg: persona_get)
    monkeypatch.setattr(probe, "governance_getter", lambda _cfg: (lambda _p: gov0))
    monkeypatch.setattr(probe, "adapter_getter", lambda _cfg: (
        lambda path: gw0 if p0 in path else {"profile": {"tenant_id": tenant, "agent_id": p1 if p1 in path else p2,
                                                          "profile_revision": "persona-tool-profile-v3:skip",
                                                          "tools": {"allow": []}}}
    ))
    assert probe.main() == 1
    raw = capsys.readouterr().out.strip()
    assert len(raw) > stage.DETAIL_LIMIT == p1b_check.PROFILE_REVISION_DETAIL_LIMIT
    parsed = json.loads(raw)
    assert len(parsed["reports"]) == 3
    tail = stage._clip(stage.redact(raw, env))
    assert len(tail) <= stage.DETAIL_LIMIT
    tail_summary = _extract_tail_summary(tail)
    assert tail_summary == parsed["summary"]
    assert tail_summary["cohort"] == 3
    assert tail_summary["applicable"] == 1
    assert tail_summary["passed"] == 0
    assert tail_summary["failed"] == 1
    assert tail_summary["skipped"] == 2
    assert tail_summary["profile_failed"] == 1
    assert tail_summary["mcp_failed"] == 1
    assert tail_summary["status"] == "failed"
    assert tail_summary["incomplete"] is False
    assert tail_summary["detail_truncated"] is True
    assert tail_summary["layers"] == {
        "a": "approved_delta", "d": "daily", "g": "governance",
        "r": "revision", "s": "snapshot", "w": "gateway",
    }
    assert tail_summary["personas"][0] == {
        "i": 0,
        "status": "failed",
        "profile_readback_passed": False,
        "profile": ["gateway_profile_revision_mismatch", "request_readback_failed"],
        "mcp": {
            "data_entitlement_denied": "grdwa",
            "schema_digest_mismatch": "grdwsa",
        },
    }
    assert _expand_mcp_layers(tail_summary, tail_summary["personas"][0]) == {
        "governance": ["data_entitlement_denied", "schema_digest_mismatch"],
        "revision": ["data_entitlement_denied", "schema_digest_mismatch"],
        "daily": ["data_entitlement_denied", "schema_digest_mismatch"],
        "gateway": ["data_entitlement_denied", "schema_digest_mismatch"],
        "snapshot": ["schema_digest_mismatch"],
        "approved_delta": ["data_entitlement_denied", "schema_digest_mismatch"],
    }
    assert tail_summary["personas"][1] == {"i": 1, "status": "skipped", "skip_reason": "no_grant_bound_revision"}
    assert tail_summary["personas"][2] == {"i": 2, "status": "skipped", "skip_reason": "no_grant_bound_revision"}
    summary_text = json.dumps(tail_summary)
    for forbidden in (p0, p1, p2, tenant, dec, req, snap_id, rev_id, "PrivateRequestError", "private", "tok-"):
        assert forbidden not in summary_text


def test_p1b_cli_missing_env_and_all_skipped_and_all_passed(monkeypatch, capsys):
    from scripts import dev_acceptance_stage as stage

    probe = _load("persona-tool-profile-revision-readback")
    for key in ("PANTHEON_PERSONA_READ_TOKEN", "PANTHEON_GOVERNANCE_READ_TOKEN", "PANTHEON_PROBE_TENANT_ID",
                "PERSONA_SERVICE_TOKEN", "PANTHEON_PERSONA_SERVICE_TOKEN", "PERSONA_GOVERNANCE_SERVICE_TOKEN",
                "PERSONA_DEFAULT_TENANT_ID", "PANTHEON_TENANT_ID"):
        monkeypatch.delenv(key, raising=False)
    assert probe.main() == support.SKIP_EXIT
    missing_out = capsys.readouterr().out.strip()
    missing_parsed = json.loads(missing_out)
    assert missing_parsed["status"] == "skipped"
    assert missing_parsed["summary"]["skip_reason"] == "probe_env_incomplete"
    assert missing_parsed["summary"]["cohort"] == 0
    assert missing_parsed["summary"]["detail_truncated"] is False

    monkeypatch.setenv("PANTHEON_PERSONA_READ_TOKEN", "tok-p")
    monkeypatch.setenv("PANTHEON_GOVERNANCE_READ_TOKEN", "tok-g")
    monkeypatch.setenv("PANTHEON_PROBE_TENANT_ID", T)
    monkeypatch.setenv("PANTHEON_PROBE_PERSONA_ID", "p-a,p-b,p-c")
    monkeypatch.setattr(probe, "persona_getter", lambda _cfg: _routes({
        f"/api/personas/{pid}/tool-profile": {"tenant_id": T, "persona_id": pid, "active_revision": "r1",
                                              "revisions": [{"revision_id": "r1", "state": "effective"}]}
        for pid in ("p-a", "p-b", "p-c")
    }))
    monkeypatch.setattr(probe, "governance_getter", lambda _cfg: (lambda _p: {}))
    monkeypatch.setattr(probe, "adapter_getter", lambda _cfg: None)
    assert probe.main() == support.SKIP_EXIT
    skipped_parsed = json.loads(capsys.readouterr().out.strip())
    assert skipped_parsed["summary"]["cohort"] == 3
    assert skipped_parsed["summary"]["applicable"] == 0
    assert skipped_parsed["summary"]["skipped"] == 3
    assert skipped_parsed["summary"]["skip_reason"] == "no_applicable_persona_evidence"
    assert skipped_parsed["summary"]["personas"] == [
        {"i": 0, "status": "skipped", "skip_reason": "no_grant_bound_revision"},
        {"i": 1, "status": "skipped", "skip_reason": "no_grant_bound_revision"},
        {"i": 2, "status": "skipped", "skip_reason": "no_grant_bound_revision"},
    ]

    from acceptance.persona_tool_profile_revision_check import format_profile_revision_output
    ok_code, ok_report = support.run_per_persona(
        "persona-tool-profile-revision-readback",
        {"persona_ids": ["p-a", "p-b", "p-c"]},
        lambda pid: {
            "probe": "persona-tool-profile-revision-readback", "passed": True, "tenant_id": T, "persona_id": pid,
            "failures": [], "profile_readback_passed": True, "mcp_tools": {},
        },
    )
    assert ok_code == 0
    ok_out = format_profile_revision_output(ok_report)
    ok_tail = _extract_tail_summary(stage._clip(ok_out))
    assert ok_tail == {
        "cohort": 3, "applicable": 3, "passed": 3, "failed": 0, "skipped": 0,
        "profile_failed": 0, "mcp_failed": 0, "status": "passed",
        "incomplete": False, "detail_truncated": False,
        "personas": [{"i": 0, "status": "passed"}, {"i": 1, "status": "passed"}, {"i": 2, "status": "passed"}],
    }


def test_p1b_summary_distinguishes_unknowns_cross_tenant_v3_and_overflow_bounds():
    from acceptance import persona_tool_profile_revision_check as p1b_check
    from scripts import dev_acceptance_stage as stage

    mixed = {
        "probe": "persona-tool-profile-revision-readback",
        "passed": False,
        "reports": [
            {
                "passed": False,
                "profile_readback_passed": False,
                "failures": [
                    "tool_profile_scope_mismatch",
                    "active_revision_missing_v3_tools:tool_call,tool_search",
                    "totally_unknown_failure:secret-value",
                    "market_data_get_snapshot:private_layer:secret-token",
                ],
                "mcp_tools": {
                    "market_data_get_snapshot": {
                        "reasons": [
                            "private_layer:secret-token",
                            "snapshot:grant_missing",
                            "approved_delta:private_reason",
                        ]
                    }
                },
            },
            {
                "passed": False,
                "not_applicable": True,
                "reason": "private_skip_reason",
            },
            {
                "passed": False,
                "profile_readback_passed": True,
                "failures": ["market_data_get_snapshot:revision:capability_expired"],
                "mcp_tools": {"market_data_get_snapshot": {"reasons": ["revision:capability_expired"]}},
            },
        ],
    }
    summary = p1b_check.build_profile_revision_summary(mixed)
    assert summary["cohort"] == 3 and summary["applicable"] == 2 and summary["failed"] == 2 and summary["skipped"] == 1
    assert summary["profile_failed"] == 1 and summary["mcp_failed"] == 2
    assert summary["personas"][0]["profile"] == [
        "active_revision_missing_v3_tools",
        "tool_profile_scope_mismatch",
        "unknown_profile_failure",
    ]
    assert summary["personas"][0]["mcp"] == {
        "grant_missing": "s",
        "unknown_mcp_reason": "a",
    }
    assert summary["personas"][0]["mcp_general"] == ["unknown_mcp_reason"]
    assert _expand_mcp_layers(summary, summary["personas"][0]) == {
        "snapshot": ["grant_missing"],
        "approved_delta": ["unknown_mcp_reason"],
    }
    assert summary["personas"][1] == {"i": 1, "status": "skipped", "skip_reason": "unknown_skip_reason"}
    assert summary["personas"][2] == {
        "i": 2,
        "status": "failed",
        "profile_readback_passed": True,
        "mcp": {"capability_expired": "r"},
    }
    assert "secret" not in json.dumps(summary)
    assert "private" not in json.dumps(summary)

    # Overflow: 6 failing personas with all profile and MCP reasons remain bounded, fair, and layer-preserving.
    all_profile = sorted(p1b_check.PROFILE_FAILURE_EXACT_CODES)
    all_mcp_reasons = [
        *(f"{layer}:{code}" for layer in p1b_check.MCP_REASON_LAYERS for code in sorted(p1b_check.MCP_LAYER_REASON_CODES))
    ]
    huge = {
        "probe": "persona-tool-profile-revision-readback",
        "passed": False,
        "reports": [
            {
                "passed": False,
                "persona_id": f"persona-overflow-{i}",
                "profile_readback_passed": False,
                "failures": [*all_profile, *(f"{MARKET}:{r}" for r in all_mcp_reasons)],
                "mcp_tools": {MARKET: {"reasons": list(all_mcp_reasons)}},
            }
            for i in range(6)
        ],
    }
    out = p1b_check.format_profile_revision_output(huge)
    tail = stage._clip(out)
    assert len(tail) <= stage.DETAIL_LIMIT
    tail_summary = _extract_tail_summary(tail)
    encoded_summary = json.dumps({"summary": tail_summary}, sort_keys=True, separators=(",", ":"))
    assert len(encoded_summary) <= p1b_check.PROFILE_REVISION_SUMMARY_BUDGET
    assert tail_summary["cohort"] == 6 and tail_summary["applicable"] == 6 and tail_summary["failed"] == 6
    assert tail_summary["incomplete"] is True and tail_summary["detail_truncated"] is True
    assert tail_summary["omitted_personas"] == 0
    assert tail_summary.get("omitted_reasons", 0) > 0
    assert [row["i"] for row in tail_summary["personas"]] == list(range(6))
    profile_counts = [len(row["profile"]) for row in tail_summary["personas"]]
    assert min(profile_counts) >= 1 and max(profile_counts) - min(profile_counts) <= 1
    for row in tail_summary["personas"]:
        assert set("".join(row["mcp"].values())) == set("grdwsa")
    assert "persona-overflow" not in json.dumps(tail_summary)


@pytest.mark.parametrize("with_data_classes_mismatch", [False, True])
@pytest.mark.parametrize("distinct_labels", [False, True])
def test_p1b_cli_three_persona_all_fail_multi_reason_preserves_all_personas_and_layers(
    monkeypatch, capsys, with_data_classes_mismatch, distinct_labels,
):
    from acceptance import persona_tool_profile_revision_check as p1b_check
    from scripts import dev_acceptance_stage as stage

    probe = _load("persona-tool-profile-revision-readback")
    tenant = "tenant-fictional"
    pids = ("persona-alpha-001", "persona-beta-002", "persona-gamma-003")
    dec_by_p = {p: f"toolcap-fictional-{idx}" for idx, p in enumerate(pids)}
    req_by_p = {p: f"tcr-fictional-{idx}" for idx, p in enumerate(pids)}
    identity = {"server_id": "pantheon-market-data-mcp", "tool_version": "1.0.0", "schema_digest": STALE}

    class PrivateRequestError(RuntimeError):
        pass

    def _fixtures(idx: int, pid: str):
        label_suffix = f"-cohort-{idx}" if distinct_labels else "-shared"
        rev_id = f"persona-tool-profile-v3:long-rev{label_suffix}-" + "a" * 20
        snap_id = f"snap-fictional{label_suffix}-" + "b" * 20
        dec, req = dec_by_p[pid], req_by_p[pid]
        base_grant = {**identity, "data_classes": ["governed_market_bars"], "read_write_behavior": "read_only"}
        alt_grant = {**identity, "data_classes": ["other_denied_scope"], "read_write_behavior": "read_only"}
        layer_grant = alt_grant if with_data_classes_mismatch else base_grant
        expired_pin = {**layer_grant, "governance_decision_id": dec, "expires_at": "2020-01-01T00:00:00Z"}
        approved_pin = {**base_grant, "governance_decision_id": dec, "expires_at": "2020-01-01T00:00:00Z"}
        rev = {
            "state": "effective",
            "revision_id": rev_id,
            "allowed_tools": [MARKET],
            "grant_binding": {"decision_id": dec, "request_id": req, "content_digest": DIGEST},
            "approved_delta": {"added_tools": [MARKET], "tool_pins": {MARKET: dict(approved_pin)}},
            "active_grants": {MARKET: dict(expired_pin)},
        }
        daily = {
            "tenant_id": tenant, "persona_id": pid, "snapshot_id": snap_id,
            "active_profile_revision": rev_id, "effective_tools": [MARKET], "executable": True,
            "active_grants": {MARKET: dict(expired_pin)},
            "tool_pins": {MARKET: {**identity, "governance_decision_id": dec, "expires_at": "2020-01-01T00:00:00Z"}},
        }
        gov = {
            "decision_id": dec, "tenant_id": tenant, "persona_id": pid,
            "target_type": "tool_capability_request", "target_id": req,
            "proposal_content_digest": DIGEST, "decision_state": "decided", "decision": "approved",
            "metadata": {"grant_scope": {**base_grant, "granted_tools": [MARKET]}},
        }
        gw = {
            "profile": {
                "tenant_id": tenant, "agent_id": pid,
                "profile_revision": f"persona-tool-profile-v3:stale-gw{label_suffix}-" + "c" * 20,
                "tools": {"allow": [MARKET]},
                "pantheon_tool_grants": {MARKET: dict(expired_pin)},
                "mcp_contracts": {MARKET: {
                    **identity, "schema_digest": CURRENT,
                    "required_any_scope": ["market_daily", "tw_price_daily"],
                    "prohibited_scopes": ["revoked"], "connector_enabled": True,
                }},
            }
        }
        return rev, daily, gov, gw, rev_id, snap_id

    data = {pid: _fixtures(idx, pid) for idx, pid in enumerate(pids)}

    def persona_get(path):
        base = path.split("?")[0]
        for pid in pids:
            rev, daily, _gov, _gw, rev_id, _snap_id = data[pid]
            if base == f"/api/personas/{pid}/tool-profile":
                return {"tenant_id": tenant, "persona_id": pid, "active_revision": rev_id, "revisions": [rev]}
            if base == f"/api/personas/{pid}/action-capability":
                return daily
            if base == f"/api/personas/{pid}/tool-capability-requests/{req_by_p[pid]}":
                raise PrivateRequestError("private-upstream-detail")
        raise KeyError(path)

    def gov_get(path):
        for pid in pids:
            if path.endswith(dec_by_p[pid]):
                return data[pid][2]
        raise KeyError(path)

    def gw_get(path):
        for pid in pids:
            if f"/persona/{pid}/" in path:
                return data[pid][3]
        raise KeyError(path)

    env = {
        "PANTHEON_PERSONA_READ_TOKEN": "tok-persona-secret",
        "PANTHEON_GOVERNANCE_READ_TOKEN": "tok-gov-secret",
        "PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL": "http://adapter.invalid",
        "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN": "tok-adapter-secret",
        "PANTHEON_PROBE_TENANT_ID": tenant,
        "PANTHEON_PROBE_PERSONA_ID": ",".join(pids),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(probe, "persona_getter", lambda _cfg: persona_get)
    monkeypatch.setattr(probe, "governance_getter", lambda _cfg: gov_get)
    monkeypatch.setattr(probe, "adapter_getter", lambda _cfg: gw_get)

    assert probe.main() == 1
    raw = capsys.readouterr().out.strip()
    assert len(raw) > stage.DETAIL_LIMIT == p1b_check.PROFILE_REVISION_DETAIL_LIMIT
    parsed = json.loads(raw)
    tail = stage._clip(stage.redact(raw, env))
    assert len(tail) <= stage.DETAIL_LIMIT
    tail_summary = _extract_tail_summary(tail)
    assert tail_summary == parsed["summary"]
    assert tail_summary["cohort"] == 3
    assert tail_summary["applicable"] == 3
    assert tail_summary["passed"] == 0
    assert tail_summary["failed"] == 3
    assert tail_summary["skipped"] == 0
    assert tail_summary["profile_failed"] == 3
    assert tail_summary["mcp_failed"] == 3
    assert tail_summary["status"] == "failed"
    assert tail_summary["incomplete"] is False
    assert tail_summary["detail_truncated"] is True
    assert "omitted_personas" not in tail_summary
    assert "omitted_reasons" not in tail_summary

    expected_layers = {
        "governance": ["data_entitlement_denied", "schema_digest_mismatch"],
        "revision": sorted(
            ["capability_expired", "data_entitlement_denied", "schema_digest_mismatch"]
            + (["data_classes_mismatch"] if with_data_classes_mismatch else [])
        ),
        "daily": sorted(
            ["capability_expired", "data_entitlement_denied", "schema_digest_mismatch"]
            + (["data_classes_mismatch"] if with_data_classes_mismatch else [])
        ),
        "gateway": sorted(
            ["capability_expired", "data_entitlement_denied", "schema_digest_mismatch"]
            + (["data_classes_mismatch"] if with_data_classes_mismatch else [])
        ),
        "snapshot": ["capability_expired", "schema_digest_mismatch"],
        "approved_delta": ["capability_expired", "data_entitlement_denied", "schema_digest_mismatch"],
    }
    for idx in range(3):
        row = tail_summary["personas"][idx]
        assert row["i"] == idx
        assert row["status"] == "failed"
        assert row["profile_readback_passed"] is False
        assert row["profile"] == ["gateway_profile_revision_mismatch", "request_readback_failed"]
        assert _expand_mcp_layers(tail_summary, row) == expected_layers

    summary_text = json.dumps(tail_summary)
    for forbidden in (*pids, tenant, *dec_by_p.values(), *req_by_p.values(), "PrivateRequestError", "private", "tok-"):
        assert forbidden not in summary_text
    for _rev, _daily, _gov, _gw, rev_id, snap_id in data.values():
        assert rev_id not in summary_text and snap_id not in summary_text


def test_p1b_summary_twenty_five_persona_overflow_stays_bounded_with_reasons():
    from acceptance import persona_tool_profile_revision_check as p1b_check
    from scripts import dev_acceptance_stage as stage

    all_profile = sorted(p1b_check.PROFILE_FAILURE_EXACT_CODES)[:6]
    mcp_reasons = [
        f"{layer}:{code}"
        for layer in p1b_check.MCP_REASON_LAYERS
        for code in ("schema_digest_mismatch", "data_entitlement_denied", "capability_expired")
    ]
    huge = {
        "probe": "persona-tool-profile-revision-readback",
        "passed": False,
        "reports": [
            {
                "passed": False,
                "persona_id": f"persona-many-{i}",
                "profile_readback_passed": False,
                "failures": [*all_profile, *(f"{MARKET}:{r}" for r in mcp_reasons)],
                "mcp_tools": {MARKET: {"reasons": list(mcp_reasons)}},
            }
            for i in range(25)
        ],
    }
    out = p1b_check.format_profile_revision_output(huge)
    tail = stage._clip(out)
    assert len(tail) <= stage.DETAIL_LIMIT
    tail_summary = _extract_tail_summary(tail)
    encoded = json.dumps({"summary": tail_summary}, sort_keys=True, separators=(",", ":"))
    assert len(encoded) <= p1b_check.PROFILE_REVISION_SUMMARY_BUDGET
    assert tail_summary["cohort"] == 25 and tail_summary["failed"] == 25
    assert tail_summary["incomplete"] is True and tail_summary["detail_truncated"] is True
    assert tail_summary["omitted_personas"] > 0
    assert tail_summary["omitted_reasons"] > 0
    assert tail_summary["personas"]
    for row in tail_summary["personas"]:
        assert row.get("profile") and row.get("mcp")
    assert "persona-many" not in json.dumps(tail_summary)


def test_p1b_summary_protects_profile_reasons_over_mcp_under_tight_budget():
    from acceptance import persona_tool_profile_revision_check as p1b_check

    # Equal length (2 profile codes vs 2 redundant MCP codes covering 'g' and 'r'):
    # Phase 1 trims redundant MCP first and keeps both pre-MCP profile codes intact.
    equal_working = [
        {
            "i": 0,
            "status": "failed",
            "profile_readback_passed": False,
            "profile": ["gateway_profile_revision_mismatch", "request_readback_failed"],
            "mcp": {
                "data_entitlement_denied": "gr",
                "schema_digest_mismatch": "gr",
            },
        }
    ]
    trimmed_by_i = {0: 0}
    assert p1b_check._trim_fair_step(equal_working, trimmed_by_i) is True
    row = equal_working[0]
    assert row["profile"] == ["gateway_profile_revision_mismatch", "request_readback_failed"]
    assert len(row["mcp"]) == 1
    assert set("".join(row["mcp"].values())) == {"g", "r"}
    assert trimmed_by_i[0] == 2

    # 1 profile code vs 2 non-redundant MCP codes on distinct layers + mcp_general: MCP trims before profile.
    distinct_report = {
        "probe": "persona-tool-profile-revision-readback",
        "passed": False,
        "reports": [
            {
                "passed": False,
                "profile_readback_passed": False,
                "failures": [
                    "request_readback_failed:HTTPError",
                    f"{MARKET}:governance:schema_digest_mismatch",
                    f"{MARKET}:revision:capability_expired",
                ],
                "mcp_tools": {
                    MARKET: {
                        "reasons": [
                            "governance:schema_digest_mismatch",
                            "revision:capability_expired",
                            "broker_contract_unavailable",
                        ]
                    }
                },
            }
        ],
    }
    d_full = p1b_check.build_profile_revision_summary(distinct_report)
    d_full_len = len(json.dumps({"summary": d_full}, sort_keys=True, separators=(",", ":")))
    d_tight = p1b_check.build_profile_revision_summary(distinct_report, max_chars=d_full_len - 1)
    assert d_tight["incomplete"] is True
    assert d_tight["personas"][0]["profile"] == ["request_readback_failed"]

    # Ultra-tight single-persona budget: mcp_general and mcp are emptied BEFORE profile.
    bare_profile = p1b_check.build_profile_revision_summary(distinct_report, max_chars=320)
    b_row = bare_profile["personas"][0]
    assert b_row["profile"] == ["request_readback_failed"]
    assert "mcp" not in b_row and "mcp_general" not in b_row
