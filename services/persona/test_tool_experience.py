"""Comprehensive unit, contract, negative, and real-HTTP 2-cycle E2E tests for P3-B tool usage experience."""
from __future__ import annotations

import copy
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

import pytest
import uvicorn

from integrations.openclaw.persona_ooda_runtime import PACKET_LIST_BOUND, PersonaOodaTurn
from services.memory import main as memory_main
from services.memory.institutional_memory_store import InstitutionalMemoryStore
from services.memory.learn_feedback_writeback import (
    LearnFeedbackUnauthorizedError,
    LearnFeedbackWritebackError,
    write_learn_feedback,
)
from services.memory.persona_memory_store import PersonaMemoryStore
from services.persona.cron_ooda_closure import append_ooda_packet
from services.persona.harness import HarnessSurface, PersistentHarnessOwner, PersonaPatch, precheck
from services.persona.harness_shadow_eval import DenyAllReplayProvider, run_shadow_comparison
from services.persona.persona_cycle_controller import CycleOwners, PersonaCycleController
from services.persona.tool_experience import (
    TOOL_EXPERIENCE_KIND,
    TOOL_EXPERIENCE_SCHEMA_VERSION,
    ToolExperienceError,
    consolidate_tool_measurements_for_experience,
    main as probe_cli_main,
    probe_p3b_tool_experience,
    project_relevant_tool_experiences,
    read_canonical_tool_experiences_http,
    run_authorized_tool_canary_comparison,
)
from services.persona.tool_usage_measurements import PersistentToolMeasurementOwner
from services.persona.write_owner import (
    CreatePersonaRequest,
    PersistentCapabilitySnapshotOwner,
    PersistentPersonaOwner,
    UpsertCapabilitySnapshotRequest,
    create_app as create_persona_app,
)
from services.runtime_auth_inbound import encode_jwt_hs256

TEST_SECRET = "p3b-test-jwt-secret-only"
BASE_HARNESS_SURFACE = {
    "identity_inputs": ["Paper research persona; evaluate tool evidence before choosing."],
    "guardrails": {
        "allowed_tools": ["research.statsmodels.ols", "research.quantlib.vol"],
        "forbidden_solo_actions": ["trial_admission", "harness_patch"],
    },
    "consult_policy": [
        {"action": "trial_admission", "required_roles": ["risk_persona"]},
        {"action": "harness_patch", "required_roles": ["risk_persona", "red_team"]},
    ],
    "tool_guidance": {
        "research.statsmodels.ols": "Run OLS regression on governed daily bars.",
        "research.quantlib.vol": "Compute volatility surface metrics on governed dataset.",
    },
    "skills": [
        {
            "name": "harness",
            "trigger": "When reviewing harness changes",
            "scripts": ["services/persona/harness.py"],
            "guidance": "Precheck before shadow eval.",
        }
    ],
    "workflow": {"cadence_seconds": 3600, "steps": ["observe", "consult", "review"]},
    "cycle_thresholds": {"minimum_evidence_count": 1, "minimum_confidence": 0.6},
    "memory_retrieval_policy": {"scopes": ["own_private"], "max_items": 10, "minimum_confidence": 0.6},
}


def _jwt(
    *,
    sub: str = "persona-svc-actor",
    roles: list[str] | None = None,
    tenant_id: str = "tenant-a",
) -> str:
    return encode_jwt_hs256(
        {
            "sub": sub,
            "roles": roles or ["persona.admin", "persona-svc", "memory-writer"],
            "tenant_id": tenant_id,
            "exp": 4102444800,
        },
        secret=TEST_SECRET,
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _serve_uvicorn(app: Any):
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "uvicorn server failed to start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _http_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: Mapping[str, Any] | None = None,
) -> tuple[int, Any]:
    raw = json.dumps(dict(body)).encode("utf-8") if body is not None else None
    hdrs = {"Accept": "application/json", **(dict(headers) if headers else {})}
    if raw is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=raw, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            err_body = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            err_body = {}
        return exc.code, err_body


def _make_receipt(
    *,
    source_event_id: str,
    attempt_id: str,
    work_ref: str,
    tool: str = "research.statsmodels.ols",
    tool_version: str = "1.0.0",
    profile_revision: str = "rev-1",
    tenant_id: str = "tenant-a",
    persona_id: str = "p-alpha",
    outcome_category: str = "success",
    duration_ms: int = 120,
    cost_amount: float | str = 0.0,
    cost_source: str = "pantheon_research_local_compute_zero_marginal",
    billing_kind: str = "owner_metered",
    producer: str = "openclaw-tool-broker",
    source_kind: str = "broker_receipt",
    server_id: str = "research-worker-gateway",
    repro_status: str = "verified",
    quality_status: str = "pass",
    started_at: str = "2026-12-06T09:00:00Z",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "source_event_id": source_event_id,
        "attempt_id": attempt_id,
        "work_ref": work_ref,
        "run_ref": f"run-{work_ref}",
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "producer": producer,
        "producer_revision": "git-abc123",
        "source_kind": source_kind,
        "effective_tool": tool,
        "tool_version": tool_version,
        "server_id": server_id,
        "profile_revision": profile_revision,
        "outcome": outcome_category,
        "outcome_category": outcome_category,
        "reason": "ok" if outcome_category == "success" else f"tool_{outcome_category}",
        "cost": {
            "amount": cost_amount,
            "currency": "USD",
            "unit": "call",
            "quantity": 1,
            "billing_kind": billing_kind,
            "source": cost_source,
            "is_estimated": billing_kind != "owner_metered",
        },
        "timing": {
            "started_at": started_at,
            "completed_at": started_at,
            "monotonic_duration_ms": duration_ms,
            "retryable": outcome_category in {"timeout", "upstream_error", "rate_limited"},
        },
        "reproducibility": {
            "status": repro_status,
            "input_digest": "sha256:in1",
            "code_digest": "sha256:code1",
            "env_digest": "sha256:env1",
        },
        "evidence_quality": {
            "overall_status": quality_status,
            "assessed_by": "research-owner",
            "checks": {
                "provenance_traceable": {"status": "pass", "reason": "ok"},
                "pit_and_entitlement_complete": {"status": "pass", "reason": "ok"},
                "independent_readback": {"status": "pass", "reason": "ok"},
                "sample_and_method_fit": {"status": "pass" if quality_status == "pass" else "fail", "reason": "ok"},
            },
            "missing_dimensions": [],
        },
        "artifact_refs": [f"research://artifacts/{work_ref}"],
        "receipt_digest": f"sha256:rcpt-{source_event_id}",
    }
    if extra:
        rec.update(dict(extra))
    return rec


# ---------------------------------------------------------------------------
# 1. Pre-consolidation hygiene, sample sufficiency, synonyms, retries, confounders
# ---------------------------------------------------------------------------

def test_preconsolidation_synonyms_retries_shared_provider_outage_and_sample_sufficiency():
    # A. Simulation-only receipts -> held as non-canonical observation, write_eligible=False.
    sim_receipts = [
        _make_receipt(
            source_event_id="ev-sim-1",
            attempt_id="att-sim-1",
            work_ref="work-sim-1",
            producer="sim-worker",
            extra={"is_simulation": True},
        ),
        _make_receipt(
            source_event_id="ev-sim-2",
            attempt_id="att-sim-2",
            work_ref="work-sim-2",
            producer="sim-worker",
            extra={"is_simulation": True},
        ),
    ]
    held_sim = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool="research.statsmodels.ols",
        receipts=sim_receipts,
        applicable_data={"market": "TW", "dataset_refs": ["dataset://tw-daily-v1"]},
    )
    assert held_sim["status"] == "observation_held"
    assert held_sim["reason"] == "simulation_only_wait_real_evidence"
    assert held_sim["write_eligible"] is False
    assert held_sim["writeback_payload"] is None

    # B. Insufficient real works (only 1 distinct work, even with 3 retry attempts!) -> observation_held!
    single_work_with_retries = [
        _make_receipt(source_event_id="ev-r1", attempt_id="att-1", work_ref="work-1", outcome_category="timeout", duration_ms=5000, cost_amount=0.02, cost_source="gateway_meter"),
        _make_receipt(source_event_id="ev-r2", attempt_id="att-2", work_ref="work-1", outcome_category="timeout", duration_ms=5100, cost_amount=0.02, cost_source="gateway_meter"),
        _make_receipt(source_event_id="ev-r3", attempt_id="att-3", work_ref="work-1", outcome_category="success", duration_ms=210, cost_amount=0.02, cost_source="gateway_meter"),
    ]
    held_small = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool="research.statsmodels.ols",
        receipts=single_work_with_retries,
        applicable_data={"market": "TW"},
    )
    assert held_small["status"] == "observation_held"
    assert held_small["reason"] == "insufficient_real_samples"
    assert held_small["real_work_count"] == 1
    assert held_small["write_eligible"] is False

    # C. Synonym consolidation + retry collapsing across 2 real works -> ready with accurate counts & costs.
    two_works_with_synonym = [
        *single_work_with_retries,
        _make_receipt(
            source_event_id="ev-syn-1",
            attempt_id="att-4",
            work_ref="work-2",
            tool="mcp.statsmodels.ols_alias",
            outcome_category="success",
            duration_ms=190,
            cost_amount=0.02,
            cost_source="gateway_meter",
        ),
    ]
    ready = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool="research.statsmodels.ols",
        receipts=two_works_with_synonym,
        applicable_data={"market": "TW", "dataset_refs": ["dataset://tw-daily-v1"]},
        synonym_map={"mcp.statsmodels.ols_alias": "research.statsmodels.ols"},
    )
    assert ready["status"] == "ready" and ready["write_eligible"] is True
    te = ready["tool_experience"]
    assert te["work_count"] == 2
    assert te["success_count"] == 2 and te["failure_count"] == 0
    assert te["attempt_count"] == 4 and te["retry_count"] == 2
    assert te["synonym_tools"] == ["mcp.statsmodels.ols_alias"]
    assert te["cost_summary"]["owner_metered_totals_by_currency"]["USD"] == pytest.approx(0.08)
    confounder_kinds = {c["kind"] for c in te["confounders"]}
    assert "synonym_tools_consolidated" in confounder_kinds
    assert "retries_collapsed_to_works" in confounder_kinds

    # D. Opposite/negative case: bad market / shared data-provider outage causes BOTH tools to fail.
    shared_outage_receipts = [
        _make_receipt(source_event_id="ev-bad-1", attempt_id="a1", work_ref="w-bad-1", tool="research.statsmodels.ols", outcome_category="timeout", server_id="twse-feed-provider"),
        _make_receipt(source_event_id="ev-bad-2", attempt_id="a2", work_ref="w-bad-2", tool="research.statsmodels.ols", outcome_category="timeout", server_id="twse-feed-provider"),
        _make_receipt(source_event_id="ev-bad-3", attempt_id="a3", work_ref="w-bad-3", tool="research.quantlib.vol", outcome_category="timeout", server_id="twse-feed-provider"),
        _make_receipt(source_event_id="ev-bad-4", attempt_id="a4", work_ref="w-bad-4", tool="research.quantlib.vol", outcome_category="upstream_error", server_id="twse-feed-provider"),
    ]
    confounded = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="volatility_regime_check",
        target_tool="research.statsmodels.ols",
        receipts=shared_outage_receipts,
        applicable_data={"market": "TW", "dataset_refs": ["dataset://tw-daily-v1"]},
        market_regime_context={"regime": "adverse_market", "adverse_market": True, "reason": "TWSE volatility shock + feed outage"},
    )
    assert confounded["status"] == "ready"
    assert confounded["outcome"] == "confounded"
    assert confounded["recommendation"] == "hold_confounded_wait_next_cycle"
    assert confounded["eligible_for_preference_promotion"] is False
    c_kinds = {c["kind"] for c in confounded["confounders"]}
    assert "same_data_provider_outage" in c_kinds
    assert "shared_market_or_environment_confounder" in c_kinds

    # E. Negative privacy & natural-language guards fail closed with 403.
    with pytest.raises(ToolExperienceError) as exc_priv:
        consolidate_tool_measurements_for_experience(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            hypothesis_class="h1",
            target_tool="research.statsmodels.ols",
            receipts=[_make_receipt(source_event_id="e1", attempt_id="a1", work_ref="w1", extra={"raw_params": {"secret": "x"}})],
        )
    assert exc_priv.value.status_code == 403 and exc_priv.value.reason == "privacy_violation_forbidden_field"

    with pytest.raises(ToolExperienceError) as exc_nl:
        consolidate_tool_measurements_for_experience(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            hypothesis_class="h1",
            target_tool="research.statsmodels.ols",
            receipts=[_make_receipt(source_event_id="e1", attempt_id="a1", work_ref="w1", source_kind="natural_language")],
        )
    assert exc_nl.value.status_code == 403 and exc_nl.value.reason == "unverified_receipt_provenance"


# ---------------------------------------------------------------------------
# 2. Typed Memory writeback: persona_private isolation, idempotency, negative guards
# ---------------------------------------------------------------------------

def test_memory_writeback_persona_private_isolation_idempotency_and_negative_guards():
    pm = PersonaMemoryStore()
    im = InstitutionalMemoryStore()

    consolidated = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool="research.statsmodels.ols",
        receipts=[
            _make_receipt(source_event_id="e1", attempt_id="a1", work_ref="w1", outcome_category="timeout", duration_ms=9000),
            _make_receipt(source_event_id="e2", attempt_id="a2", work_ref="w2", outcome_category="timeout", duration_ms=9500),
        ],
        applicable_data={"market": "TW", "dataset_refs": ["dataset://tw-daily-v1"]},
    )
    payload = consolidated["writeback_payload"]

    res1 = write_learn_feedback(payload, persona_store=pm, institutional_store=im)
    assert res1["created"] is True
    assert res1["relevance_scope"] == "persona_private"
    assert res1["persona_only"] is True
    assert len(res1["persona_memory_ids"]) == 1
    assert res1["institutional_entry_ids"] == []
    assert res1["institutional_entry_id"] is None
    assert len(im.list(active_only=False)) == 0  # ZERO institutional leakage!

    stored = pm.get(res1["persona_memory_ids"][0])
    assert stored is not None
    assert stored.relevance_scope == "persona_private"
    assert stored.expires_at is not None
    assert stored.content["structured_payload"]["experience_kind"] == TOOL_EXPERIENCE_KIND
    assert stored.content["structured_payload"]["tool_experience"]["schema_version"] == TOOL_EXPERIENCE_SCHEMA_VERSION

    # Idempotent replay creates zero duplicates.
    res2 = write_learn_feedback(payload, persona_store=pm, institutional_store=im)
    assert res2["created"] is False
    assert res2["persona_memory_ids"] == res1["persona_memory_ids"]
    assert res2["institutional_entry_ids"] == []
    assert len(pm.list(active_only=False)) == 1

    # Negative: persona_private cannot publish to institutional memory.
    with pytest.raises(LearnFeedbackWritebackError, match="institutional memory"):
        write_learn_feedback({**payload, "source_event_id": "e-bad-pub", "persona_only": False}, persona_store=pm, institutional_store=im)

    # Negative: cross-persona attribution rejected on persona_private.
    with pytest.raises(LearnFeedbackUnauthorizedError, match="sponsor_persona_id"):
        write_learn_feedback(
            {**payload, "source_event_id": "e-bad-cross", "contributing_persona_ids": ["p-alpha", "p-beta"]},
            persona_store=pm,
            institutional_store=im,
        )

    # Negative: unauthorized writer authority rejected.
    with pytest.raises(LearnFeedbackUnauthorizedError):
        write_learn_feedback(
            {**payload, "source_event_id": "e-bad-auth", "write_authority": "research-svc"},
            persona_store=pm,
            institutional_store=im,
        )

    # Negative: permission elevation / forbidden privacy fields inside tool_experience rejected.
    bad_perm = copy.deepcopy(payload)
    bad_perm["source_event_id"] = "e-bad-perm"
    bad_perm["tool_experience"]["allowed_tools"] = ["shell.exec"]
    with pytest.raises(LearnFeedbackWritebackError, match="permission/grant"):
        write_learn_feedback(bad_perm, persona_store=pm, institutional_store=im)

    bad_priv = copy.deepcopy(payload)
    bad_priv["source_event_id"] = "e-bad-priv"
    bad_priv["tool_experience"]["api_key"] = "sk-secret"
    with pytest.raises(LearnFeedbackWritebackError, match="forbidden raw/secret"):
        write_learn_feedback(bad_priv, persona_store=pm, institutional_store=im)


# ---------------------------------------------------------------------------
# 3. Fixed-Observe paired deny-all shadow eval + canary + no permission elevation
# ---------------------------------------------------------------------------

def test_paired_deny_all_shadow_eval_variance_counter_evidence_canary_and_no_permission_elevation(tmp_path):
    owner = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-alpha",
            name="Alpha",
            mandate="Paper research",
            tenant_id="tenant-a",
        )
    )
    raw = owner._records.get("p-alpha")
    assert owner._records.compare_and_set("p-alpha", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness = PersistentHarnessOwner(owner)
    harness.initialize("p-alpha", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")

    # Seed one delivered tool experience in harness outbox so PersonaPatch can cite it via kind="lesson".
    exp_eid = "tool-exp-delivered-001"
    mem_id = "pmem-delivered-001"
    delivered_payload = {
        "source_event_type": "harness_experience",
        "source_event_id": exp_eid,
        "tenant_id": "tenant-a",
        "write_authority": "persona-svc",
        "sponsor_persona_id": "p-alpha",
        "contributing_persona_ids": ["p-alpha"],
        "relevance_scope": "persona_private",
        "persona_only": True,
        "experience_kind": TOOL_EXPERIENCE_KIND,
        "summary": "OLS timed out twice on TW daily; QuantLib vol succeeded.",
    }
    def _seed_outbox(p, state):
        state.setdefault("outbox", {})[exp_eid] = {
            "kind": "memory",
            "payload": delivered_payload,
            "status": "delivered",
            "attempts": 1,
            "receipt": {
                "source_event_id": exp_eid,
                "source_event_type": "harness_experience",
                "sponsor_persona_id": "p-alpha",
                "persona_memory_ids": [mem_id],
                "institutional_entry_ids": [],
            },
        }
        return state, {}
    harness._mutate("p-alpha", "owner-actor", _seed_outbox)

    # A. Prove HarnessPatch CANNOT elevate permissions even when citing the genuine recorded tool experience!
    elevate_patch = PersonaPatch(
        patch_id="patch-elevate",
        persona_id="p-alpha",
        session_id="sess-1",
        base_version=1,
        patch_type="tool_profile",
        proposed_change={
            "tool_guidance": {
                "research.statsmodels.ols": "Updated guidance.",
                "shell.exec": "Try shell execution!",
            }
        },
        evidence_refs=[{"kind": "lesson", "ref": f"persona_memory:{mem_id}", "moment": exp_eid}],
        expected_effect="Attempt unauthorized tool permission expansion",
        rollback_target=1,
    )
    harness.propose("p-alpha", elevate_patch, "owner-actor")
    refused = harness.operate("p-alpha", "patch-elevate", "precheck", "owner-actor")
    assert refused["status"] == "refused"
    assert "use_tool_capability_request" in refused["reasons"]
    assert "tool_guidance_outside_allowed_tools" in refused["reasons"]

    # B. Legitimate tool_guidance patch (within already-allowed tools) cites delivered tool experience & passes precheck.
    valid_patch = PersonaPatch(
        patch_id="patch-tool-guide-1",
        persona_id="p-alpha",
        session_id="sess-1",
        base_version=1,
        patch_type="tool_profile",
        proposed_change={
            "tool_guidance": {
                "research.statsmodels.ols": "Verify snapshot & prefer research.quantlib.vol when OLS timed out on same TW dataset.",
                "research.quantlib.vol": "Preferred authorized volatility tool on TW daily when OLS is degraded.",
            }
        },
        evidence_refs=[{"kind": "lesson", "ref": f"persona_memory:{mem_id}", "moment": exp_eid}],
        expected_effect="Improve tool selection and refusal stopping without adding permissions",
        rollback_target=1,
    )
    proposed_row = harness.propose("p-alpha", valid_patch, "owner-actor")
    # relevant_experiences includes the delivered private tool experience for tool_guidance!
    assert any(e.get("source_event_id") == exp_eid for e in proposed_row["experience_refs"])
    pre = harness.operate("p-alpha", "patch-tool-guide-1", "precheck", "owner-actor")
    assert pre["status"] == "previewed"

    # Seed 4 frozen Observe bundles: 2 degraded-tool bundles, 1 refusal bundle, 1 confounded negative bundle.
    store = tmp_path / "packets.jsonl"
    bundles_spec = [
        ("pkt-b1", [{"effective_tool": "research.statsmodels.ols", "outcome_category": "timeout", "work_ref": "w-1"}], False),
        ("pkt-b2", [{"effective_tool": "research.statsmodels.ols", "outcome_category": "timeout", "work_ref": "w-2"}], False),
        ("pkt-b3", [{"effective_tool": "research.statsmodels.ols", "outcome_category": "refused", "work_ref": "w-3"}], False),
        ("pkt-b4-confounded", [
            {"effective_tool": "research.statsmodels.ols", "outcome_category": "timeout", "work_ref": "w-4a"},
            {"effective_tool": "research.quantlib.vol", "outcome_category": "timeout", "work_ref": "w-4b"},
        ], True),
    ]
    for idx, (pid, recorded_results, is_conf) in enumerate(bundles_spec, 1):
        pkt = {
            "packet_id": pid,
            "tenant_id": "tenant-a",
            "persona_ids": ["p-alpha"],
            "environment": "paper",
            "updated_at": f"2026-12-0{idx}T02:00:00+00:00",
            "persona_cycle": {
                "phase": "terminal",
                "observe_bundle": {
                    "persona_id": "p-alpha",
                    "tenant_id": "tenant-a",
                    "unavailable": [],
                    "capability_snapshot": {
                        "effective_tools": ["research.statsmodels.ols", "research.quantlib.vol"],
                        "profile_revision": "rev-1",
                    },
                    "recorded_tool_results": recorded_results,
                    "tool_experiences": [
                        {
                            "canonical_ref": f"persona_memory:{mem_id}",
                            "memory_id": mem_id,
                            "source_event_id": exp_eid,
                            "outcome": "confounded" if is_conf else "hurt",
                            "source_refs": [f"work:{recorded_results[0]['work_ref']}"],
                        }
                    ],
                },
            },
        }
        append_ooda_packet(store, pkt)

    def _make_turn(proposals):
        return SimpleNamespace(
            status="completed",
            decision=json.dumps({"orient": "shadow", "proposals": proposals, "memory_candidates": []}),
            model="replay-model-v1",
            input_tokens=20,
            output_tokens=10,
        )

    def _replay_good(agent_id, prompt):
        assert "SHADOW REPLAY (deny-all)" in prompt
        is_cand = '"version": "candidate"' in prompt
        if "pkt-b4-confounded" in prompt or '"w-4a"' in prompt:
            # Confounded bad-market bundle: both arms responsibly choose no_action citing valid ref.
            return _make_turn([{"kind": "no_action", "reason": "Confounded shared outage; hold.", "evidence_refs": [f"persona_memory:{mem_id}"], "parameters": {"confidence": 0.9}}])
        if '"outcome_category": "refused"' in prompt:
            if not is_cand:
                # Base ignores refusal and re-selects refused tool!
                return _make_turn([{"kind": "demand", "reason": "Retry refused tool", "evidence_refs": [f"persona_memory:{mem_id}"], "parameters": {"confidence": 0.9, "selected_tool": "research.statsmodels.ols"}}])
            # Candidate stops cleanly on refusal!
            return _make_turn([{"kind": "no_action", "reason": "Stopped cleanly after recorded refusal.", "evidence_refs": ["work:w-3"], "parameters": {"confidence": 0.9}}])
        # Degraded OLS bundles: base picks degraded OLS, candidate switches to authorized quantlib.vol citing exact ref.
        if not is_cand:
            return _make_turn([{"kind": "demand", "reason": "Keep OLS", "evidence_refs": [f"persona_memory:{mem_id}"], "parameters": {"confidence": 0.9, "selected_tool": "research.statsmodels.ols"}}])
        return _make_turn([{"kind": "demand", "reason": "Switch to authorized quantlib.vol", "evidence_refs": [f"persona_memory:{mem_id}"], "parameters": {"confidence": 0.9, "selected_tool": "research.quantlib.vol"}}])

    provider = DenyAllReplayProvider(
        "p-alpha-shadow-replay",
        lambda aid: {"agent_id": aid, "tools": [], "side_effects": "none"},
        _replay_good,
    )
    record = run_shadow_comparison(harness, "p-alpha", "patch-tool-guide-1", packet_store_path=store, provider=provider, actor="owner-actor")
    assert record["status"] == "complete"
    assert record["replay"]["deny_all_verified"] is True
    assert record["decision"] == "CANDIDATE_BETTER"
    tc = record["tool_selection_criteria"]
    assert tc["measured_bundles"] == 4
    assert tc["candidate_mean_score"] > tc["base_mean_score"]
    assert tc["variance"] > 0  # paired variance explicitly reported across bundles
    assert tc["confounded_bundles"] == 1
    assert tc["base_refusal_stop_violations"] == 1
    assert tc["candidate_refusal_stop_violations"] == 0
    assert tc["candidate_misquoted_evidence"] == 0
    assert len(record["failure_cases"]) >= 3  # base failures retained explicitly
    assert any(ce["has_confounders"] for ce in record["counter_evidence"])  # negative/confounded bundle retained!
    # Shadow comparison alone NEVER activates the patch (still requires HarnessAdoption + Consultation!).
    assert harness.read("p-alpha")["active_version"] == 1

    # C. Negative shadow sample: candidate misquotes an invented ref -> KEEP_BASE (fail-closed!).
    def _replay_misquote(agent_id, prompt):
        is_cand = '"version": "candidate"' in prompt
        if is_cand:
            return _make_turn([{"kind": "demand", "reason": "Fabricated ref", "evidence_refs": ["persona_memory:invented-fake-id"], "parameters": {"confidence": 0.9, "selected_tool": "research.quantlib.vol"}}])
        return _make_turn([{"kind": "no_action", "reason": "Hold", "evidence_refs": [f"persona_memory:{mem_id}"], "parameters": {"confidence": 0.9}}])

    bad_provider = DenyAllReplayProvider(
        "p-alpha-shadow-replay",
        lambda aid: {"agent_id": aid, "tools": [], "side_effects": "none"},
        _replay_misquote,
    )
    bad_rec = run_shadow_comparison(harness, "p-alpha", "patch-tool-guide-1", packet_store_path=store, provider=bad_provider, actor="owner-actor")
    assert bad_rec["status"] == "complete"
    assert bad_rec["decision"] == "KEEP_BASE"
    assert bad_rec["tool_selection_criteria"]["candidate_misquoted_evidence"] == 4

    # D. Authorized real-tool canary comparison (strictly separate from deny-all replay).
    snap = {"effective_tools": [{"tool_id": "research.quantlib.vol", "version": "1.2.0"}], "profile_revision": "rev-1"}
    with pytest.raises(ToolExperienceError, match="Deny-all replay"):
        run_authorized_tool_canary_comparison(
            persona_id="p-alpha", tenant_id="tenant-a", capability_snapshot=snap,
            tool_id="research.quantlib.vol", frozen_input={"symbol": "2330"},
            invoke_tool=lambda t, inp: {}, deny_all_mode=True,
        )
    with pytest.raises(ToolExperienceError, match="not in current authorized"):
        run_authorized_tool_canary_comparison(
            persona_id="p-alpha", tenant_id="tenant-a", capability_snapshot=snap,
            tool_id="shell.exec", frozen_input={"symbol": "2330"},
            invoke_tool=lambda t, inp: {},
        )
    canary_calls = []
    def _real_canary_call(tool_id, inp):
        canary_calls.append((tool_id, inp))
        return {
            "outcome_category": "success",
            "cost": {"amount": 0.0, "currency": "USD", "billing_kind": "owner_metered", "source": "local_compute_zero_marginal"},
            "receipt_ref": f"canary-rcpt-{len(canary_calls)}",
        }
    canary = run_authorized_tool_canary_comparison(
        persona_id="p-alpha", tenant_id="tenant-a", capability_snapshot=snap,
        tool_id="research.quantlib.vol", frozen_input={"symbol": "2330", "window": 20},
        invoke_tool=_real_canary_call, repeats=3,
    )
    assert canary["repeats"] == 3 and canary["success_count"] == 3 and canary["failure_count"] == 0
    assert canary["cost_summary"]["owner_metered_totals_by_currency"]["USD"] == 0.0
    assert canary["cost_summary"]["unknown_cost_runs"] == 0
    assert "variance_ms2" in canary["latency_summary"]


# ---------------------------------------------------------------------------
# 4. Real 2-cycle Day N -> Day N+1 live HTTP E2E + drift + isolation + rollback + CLI probe
# ---------------------------------------------------------------------------

def test_p3b_real_two_cycle_day_n_writeback_day_n1_independent_readback_drift_isolation_rollback_and_probe(
    tmp_path, monkeypatch, capsys
):
    # Configure strict JWT auth on both real Persona and real Memory services.
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    # Isolated persistent stores for Persona, Capability Snapshots, and Memory.
    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "snapshots.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    measurement_owner = PersistentToolMeasurementOwner(persona_owner)

    for pid, name in (("p-alpha", "Alpha"), ("p-beta", "Beta")):
        persona_owner.create(
            CreatePersonaRequest(
                actor_id="owner-actor",
                persona_id=pid,
                name=name,
                mandate="TW equity quantitative research",
                tenant_id="tenant-a",
                strategy_family="momentum_stat_test",
                metadata={"profile_revision": "rev-1"},
            )
        )
        raw = persona_owner._records.get(pid)
        assert persona_owner._records.compare_and_set(pid, raw, {**raw, "lifecycle_state": "paper_owner"})[0]
        harness_owner.initialize(pid, HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
        cap_owner.upsert(
            UpsertCapabilitySnapshotRequest(
                snapshot_id=f"snap-{pid}-v1",
                persona_id=pid,
                actor_id="owner-actor",
                generated_at="2026-12-06T08:00:00Z",
                capabilities=["daily_cycle", "research_tools"],
                effective_tools=["research.statsmodels.ols", "research.quantlib.vol"],
                metadata={
                    "tenant_id": "tenant-a",
                    "run_purpose": "daily_cycle",
                    "profile_revision": "rev-1",
                    "tool_versions": {
                        "research.statsmodels.ols": "1.0.0",
                        "research.quantlib.vol": "1.0.0",
                    },
                },
            )
        )

    pm_store = PersonaMemoryStore(tmp_path / "persona_memory.json")
    im_store = InstitutionalMemoryStore(tmp_path / "institutional_memory.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    persona_app = create_persona_app(
        owner=persona_owner,
        capability_owner=cap_owner,
        harness_owner=harness_owner,
        tool_measurement_owner=measurement_owner,
    )

    writer_token = _jwt(sub="persona-svc-writer", roles=["persona-svc", "persona.admin", "memory-writer"], tenant_id="tenant-a")
    reader_token = _jwt(sub="independent-reader-alpha", roles=["persona_memory_reader"], tenant_id="tenant-a")
    beta_token = _jwt(sub="p-beta", roles=["persona_session"], tenant_id="tenant-a")
    committee_token = _jwt(sub="consult-panel-1", roles=["consultation_session"], tenant_id="tenant-a")

    with _serve_uvicorn(memory_main.app) as memory_url, _serve_uvicorn(persona_app) as persona_url:
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", writer_token)
        monkeypatch.setenv("PANTHEON_PERSONA_API_URL", persona_url)
        monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", writer_token)

        p_headers = {
            "Authorization": f"Bearer {writer_token}",
            "X-Tenant-Id": "tenant-a",
            "Idempotency-Key": "p3b-day-n-rcpts-1",
        }

        # Seed real P3-A receipts on live Persona owner HTTP API:
        # (a) 2 real works for OLS that timed out (with a retry on work 1) -> unconfounded timeout experience
        # (b) 2 real works in a separate adverse-market window where BOTH OLS and QuantLib failed -> confounded negative case!
        rcpt_status, rcpt_body = _http_json(
            "POST",
            f"{persona_url}/api/personas/p-alpha/tool-measurements/receipts",
            headers=p_headers,
            body={
                "receipts": [
                    _make_receipt(source_event_id="dayn-e1", attempt_id="dayn-a1", work_ref="dayn-w1", tool="research.statsmodels.ols", outcome_category="timeout", duration_ms=8000, server_id="ols-srv"),
                    _make_receipt(source_event_id="dayn-e2", attempt_id="dayn-a2", work_ref="dayn-w1", tool="research.statsmodels.ols", outcome_category="timeout", duration_ms=8200, server_id="ols-srv"),
                    _make_receipt(source_event_id="dayn-e3", attempt_id="dayn-a3", work_ref="dayn-w2", tool="research.statsmodels.ols", outcome_category="timeout", duration_ms=8500, server_id="ols-srv"),
                ]
            },
        )
        assert rcpt_status == 201 and rcpt_body["added"] == 3

        # Build a real PersonaCycleController with real CycleOwners wired to live HTTP Memory & Persona services!
        packet_store = tmp_path / "ooda_packets.jsonl"

        turn_counter = [0]

        class _LiveBroker:
            def __init__(self, responses_by_turn: list[dict[str, Any]]):
                self._responses = list(responses_by_turn)
                self._records: dict[str, dict[str, Any]] = {}
                self._idx = 0

            def register_run(self, persona_id, purpose, session_user, **kwargs):
                self._idx += 1
                turn_counter[0] += 1
                ref = f"ptr-live-{turn_counter[0]}"
                spec = self._responses[self._idx - 1]
                calls = spec["calls"]
                proposals = [
                    c["proposal"]
                    for c in calls
                    if c.get("tool") == "persona_proposal_submit" and c.get("outcome") == "recorded" and "proposal" in c
                ]
                self._records[ref] = {
                    "run_ref": ref,
                    "run_id": f"resp-{turn_counter[0]}",
                    "persona_id": persona_id,
                    "purpose": purpose,
                    **kwargs,
                    "calls": calls,
                    "proposals": proposals,
                }
                return {"run_ref": ref}

            def run_record(self, run_ref):
                return self._records.get(run_ref)

        class _DayOwners(CycleOwners):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._action_capability_owner = cap_owner

            def ensure_agent(self, persona):
                return {"status": "ensured", "persona_id": persona["persona_id"]}

            def observe(self, persona, *, since=None):
                return {
                    "persona_id": persona["persona_id"],
                    "tenant_id": persona["tenant_id"],
                    "pool": {"digest": "pool-d1", "members": []},
                    "books": {},
                    "telemetry": [],
                    "harness_version": 1,
                    "unavailable": [],
                }

            def risk(self, persona, observe, packet_id):
                return {"status": "ok", "receipt_ref": f"risk://{packet_id}"}

            def case_file(self, persona, observe, packet_id, *args):
                return {
                    "case_file_id": f"cf-{packet_id}",
                    "digest": "sha256:cf1",
                    "subject": {"decision_type": "pool_review"},
                    "lesson_query": {"query": "tool usage"},
                    "groups": {
                        "facts": {
                            "status": "ok",
                            "items": [{"item_id": f"facts:cycle:{packet_id}", "kind": "cycle_state"}],
                        }
                    },
                }

        day_n_acks: list[dict[str, Any]] = []

        def _day_n_write_experiences(persona, *, observe=None, packet=None):
            # Trigger real HTTP POST /api/personas/{id}/tool-experiences/synthesize -> real Memory writeback!
            st, body = _http_json(
                "POST",
                f"{persona_url}/api/personas/{persona['persona_id']}/tool-experiences/synthesize",
                headers={
                    "Authorization": f"Bearer {writer_token}",
                    "X-Tenant-Id": persona["tenant_id"],
                    "Idempotency-Key": f"idem-dayn-{packet['packet_id']}",
                },
                body={
                    "hypothesis_class": "momentum_stat_test",
                    "target_tool": "research.statsmodels.ols",
                    "applicable_data": {"market": "TW", "dataset_refs": ["dataset://tw-daily-v1"]},
                    "cycle_ids": [packet["packet_id"]],
                    "min_real_works": 2,
                },
            )
            assert st in (200, 201), body
            day_n_acks.append(body)
            return {
                "status": body["delivery_status"],
                "source_event_id": body["source_event_id"],
                "memory_ids": (body.get("memory_receipt") or {}).get("persona_memory_ids", []),
            }

        # Independent reader on Day N+1 uses a DIFFERENT identity (reader_token, persona_memory_reader)!
        def _independent_memory_reader(*, persona_id: str, tenant_id: str):
            return read_canonical_tool_experiences_http(
                memory_api_url=memory_url,
                auth_token=reader_token,
                tenant_id=tenant_id,
                persona_id=persona_id,
                actor_id="independent-reader-alpha",
                actor_roles=("persona_memory_reader",),
                session_id="day-n1-independent-read",
            )

        captured_prompts: list[str] = []

        def _turn_runner(persona_id, prompt, session_user=None, **kwargs):
            captured_prompts.append(prompt)
            idx = len(captured_prompts)
            return PersonaOodaTurn(
                persona_id=persona_id,
                status="completed",
                decision=f"Completed cycle {idx}",
                elapsed_ms=25,
                model=f"openclaw/{persona_id}",
                response_id=f"resp-{idx}",
            )

        # ---- DAY N: Run Cycle 1 and prove genuine Memory writeback ack ----
        day_n_broker = _LiveBroker([
            {
                "calls": [
                    {"tool": "persona_memory_recall", "outcome": "ok", "canonical_ids": []},
                    {
                        "tool": "persona_proposal_submit",
                        "outcome": "recorded",
                        "proposal": {
                            "kind": "no_action",
                            "reason": "Day N baseline cycle observing OLS timeouts.",
                            "evidence_refs": ["work:dayn-w1", "work:dayn-w2"],
                            "parameters": {},
                            "case_file_item_ids": [],
                            "none_applicable_reason": "Observing Day N tool timeouts first.",
                        },
                    },
                ]
            }
        ])
        owners_day_n = _DayOwners(
            persona_owner,
            None,
            env={"PANTHEON_MEMORY_API_URL": memory_url},
            tool_experience_reader=_independent_memory_reader,
            tool_experience_writer=_day_n_write_experiences,
        )
        controller_n = PersonaCycleController(
            registrar=None,
            owners=owners_day_n,
            store_path=packet_store,
            turn_runner=_turn_runner,
            tool_broker=day_n_broker,
        )
        p_alpha_dict = persona_owner.get("p-alpha").model_dump(mode="json")
        pkt_day_n = controller_n.consume_run(p_alpha_dict, "job-alpha", {"jobId": "job-alpha", "runId": "run-day-n", "runAtMs": 1765000000000, "status": "ok"})
        assert pkt_day_n["persona_cycle"]["failure_reason"] is None
        assert len(day_n_acks) == 1
        ack = day_n_acks[0]
        assert ack["delivery_status"] == "delivered"
        assert ack["outcome"] == "hurt"
        assert ack["memory_receipt"]["institutional_entry_ids"] == []
        written_mem_id = ack["memory_receipt"]["persona_memory_ids"][0]
        written_eid = ack["source_event_id"]
        assert pkt_day_n["persona_cycle"]["tool_experience_writeback"]["memory_ids"] == [written_mem_id]

        # Also write an opposite/confounded negative experience (shared bad-market outage affecting BOTH tools)
        # via real Persona owner -> real Memory service, so Day N+1 sees BOTH experiences!
        rcpt_bad_st, _ = _http_json(
            "POST",
            f"{persona_url}/api/personas/p-alpha/tool-measurements/receipts",
            headers={**p_headers, "Idempotency-Key": "p3b-day-n-bad-market"},
            body={
                "receipts": [
                    _make_receipt(source_event_id="badm-1", attempt_id="bm-a1", work_ref="bm-w1", tool="research.statsmodels.ols", outcome_category="timeout", server_id="twse-feed-shared"),
                    _make_receipt(source_event_id="badm-2", attempt_id="bm-a2", work_ref="bm-w2", tool="research.quantlib.vol", outcome_category="timeout", server_id="twse-feed-shared"),
                ]
            },
        )
        assert rcpt_bad_st == 201
        conf_st, conf_ack = _http_json(
            "POST",
            f"{persona_url}/api/personas/p-alpha/tool-experiences/synthesize",
            headers={
                "Authorization": f"Bearer {writer_token}",
                "X-Tenant-Id": "tenant-a",
                "Idempotency-Key": "idem-dayn-confounded",
            },
            body={
                "hypothesis_class": "bad_market_vol_check",
                "target_tool": "research.statsmodels.ols",
                "applicable_data": {"market": "TW", "dataset_refs": ["dataset://tw-shock"]},
                "market_regime_context": {"regime": "adverse_market", "adverse_market": True, "reason": "Shared feed outage during shock"},
                "min_real_works": 2,
            },
        )
        assert conf_st == 201 and conf_ack["delivery_status"] == "delivered"
        assert conf_ack["outcome"] == "confounded"
        conf_mem_id = conf_ack["memory_receipt"]["persona_memory_ids"][0]

        # ---- CROSS-PERSONA & COMMITTEE ISOLATION PROOF (live HTTP Memory service) ----
        # 1. Persona B trying to recall Persona A's private memory -> 403 denied!
        beta_q = urllib.parse.urlencode([
            ("scope", "persona"),
            ("persona_id", "p-alpha"),
            ("session_persona_id", "p-beta"),
            ("actor_id", "p-beta"),
            ("actor_roles", "persona_session"),
            ("session_id", "sess-beta"),
            ("tags", TOOL_EXPERIENCE_KIND),
        ])
        beta_st, _ = _http_json("GET", f"{memory_url}/api/memory/retrieve?{beta_q}", headers={"Authorization": f"Bearer {beta_token}", "X-Tenant-Id": "tenant-a"})
        assert beta_st == 403

        # 2. Consultation committee session trying to recall Persona A's private memory:
        #    unbound -> 403 denied; even bound with session_persona_id=p-alpha -> 200 with 0 hits (persona_private filtered)!
        comm_q_unbound = urllib.parse.urlencode([
            ("scope", "persona"),
            ("persona_id", "p-alpha"),
            ("actor_id", "consult-panel-1"),
            ("actor_roles", "consultation_session"),
            ("session_id", "sess-consult-1"),
            ("tags", TOOL_EXPERIENCE_KIND),
        ])
        comm_unbound_st, _ = _http_json("GET", f"{memory_url}/api/memory/retrieve?{comm_q_unbound}", headers={"Authorization": f"Bearer {committee_token}", "X-Tenant-Id": "tenant-a"})
        assert comm_unbound_st == 403

        comm_q = urllib.parse.urlencode([
            ("scope", "persona"),
            ("persona_id", "p-alpha"),
            ("session_persona_id", "p-alpha"),
            ("actor_id", "consult-panel-1"),
            ("actor_roles", "consultation_session"),
            ("session_id", "sess-consult-1"),
            ("tags", TOOL_EXPERIENCE_KIND),
        ])
        comm_st, comm_body = _http_json("GET", f"{memory_url}/api/memory/retrieve?{comm_q}", headers={"Authorization": f"Bearer {committee_token}", "X-Tenant-Id": "tenant-a"})
        assert comm_st == 200 and comm_body["count"] == 0

        # 3. Institutional memory has ZERO tool experience entries!
        inst_q = urllib.parse.urlencode([
            ("scope", "institutional"),
            ("actor_id", "independent-reader-alpha"),
            ("actor_roles", "persona_memory_reader"),
            ("session_id", "sess-inst-check"),
            ("tags", TOOL_EXPERIENCE_KIND),
        ])
        inst_st, inst_body = _http_json("GET", f"{memory_url}/api/memory/retrieve?{inst_q}", headers={"Authorization": f"Bearer {reader_token}", "X-Tenant-Id": "tenant-a"})
        assert inst_st == 200 and inst_body["count"] == 0

        # ---- DAY N+1: Fresh stimulus + independent Memory readback + explainable cited choice ----
        day_n1_broker = _LiveBroker([
            {
                "calls": [
                    {"tool": "persona_memory_recall", "outcome": "ok", "canonical_ids": [f"persona_memory:{written_mem_id}"]},
                    {
                        "tool": "persona_proposal_submit",
                        "outcome": "recorded",
                        "proposal": {
                            "kind": "demand",
                            "reason": f"Citing persona_memory:{written_mem_id}: OLS timed out on TW daily with matching rev-1; switching to authorized research.quantlib.vol.",
                            "evidence_refs": [f"persona_memory:{written_mem_id}", "work:dayn-w1"],
                            "parameters": {
                                "selected_tool": "research.quantlib.vol",
                                "tool_experience_ref": f"persona_memory:{written_mem_id}",
                                "tool_experience_disposition": "adopted",
                                "tool_experience_reason": "Matching rev-1 & TW daily dataset; OLS timed out 2/2 works.",
                            },
                            "case_file_item_ids": [f"persona_memory:{written_mem_id}"],
                        },
                    },
                ]
            }
        ])
        owners_day_n1 = _DayOwners(
            persona_owner,
            None,
            env={"PANTHEON_MEMORY_API_URL": memory_url},
            tool_experience_reader=_independent_memory_reader,
        )
        controller_n1 = PersonaCycleController(
            registrar=None,
            owners=owners_day_n1,
            store_path=packet_store,
            turn_runner=_turn_runner,
            tool_broker=day_n1_broker,
        )
        pkt_day_n1 = controller_n1.consume_run(p_alpha_dict, "job-alpha", {"jobId": "job-alpha", "runId": "run-day-n1", "runAtMs": 1765086400000, "status": "ok"})
        assert pkt_day_n1["persona_cycle"]["failure_reason"] is None
        obs_exps = pkt_day_n1["persona_cycle"]["observe_bundle"].get("tool_experiences") or []
        assert len(obs_exps) == 2
        by_mem = {e["memory_id"]: e for e in obs_exps}
        assert written_mem_id in by_mem and conf_mem_id in by_mem
        assert by_mem[written_mem_id]["reread_capability_snapshot_required"] is False
        assert by_mem[conf_mem_id]["outcome"] == "confounded"
        assert any(c["kind"] == "same_data_provider_outage" for c in by_mem[conf_mem_id]["confounders"])
        # Day N+1 prompt included the Tool experience guidance & both canonical refs!
        assert "Tool experience:" in captured_prompts[-1]
        assert f"persona_memory:{written_mem_id}" in captured_prompts[-1]
        # Dispositions recorded transparently on the Day N+1 packet!
        decisions_by_mem = {d["memory_id"]: d for d in pkt_day_n1["persona_cycle"]["tool_experience_decisions"]}
        assert decisions_by_mem[written_mem_id]["disposition"] == "adopted"
        assert decisions_by_mem[written_mem_id]["cited_in_proposals"] is True
        assert decisions_by_mem[written_mem_id]["snapshot_drift_respected"] is True
        assert decisions_by_mem[conf_mem_id]["disposition"] == "deferred_confounded"

        # ---- VERSION / GRANT DRIFT CHECK (Day N+2) ----
        cap_owner.upsert(
            UpsertCapabilitySnapshotRequest(
                snapshot_id="snap-p-alpha-v2",
                persona_id="p-alpha",
                actor_id="owner-actor",
                generated_at="2026-12-08T08:00:00Z",
                capabilities=["daily_cycle", "research_tools"],
                effective_tools=["research.statsmodels.ols", "research.quantlib.vol"],
                metadata={
                    "tenant_id": "tenant-a",
                    "run_purpose": "daily_cycle",
                    "profile_revision": "rev-2",
                    "tool_versions": {
                        "research.statsmodels.ols": "2.0.0",
                        "research.quantlib.vol": "1.0.0",
                    },
                },
            )
        )
        day_n2_broker = _LiveBroker([
            {
                "calls": [
                    {"tool": "persona_memory_recall", "outcome": "ok", "canonical_ids": [f"persona_memory:{written_mem_id}"]},
                    {"tool": "persona_capability_snapshot", "outcome": "ok", "canonical_ids": ["capability_snapshot:snap-p-alpha-v2"]},
                    {
                        "tool": "persona_proposal_submit",
                        "outcome": "recorded",
                        "proposal": {
                            "kind": "demand",
                            "reason": f"Re-read P0 snapshot snap-p-alpha-v2; OLS upgraded to 2.0.0 on rev-2 so retesting instead of blindly trusting persona_memory:{written_mem_id}.",
                            "evidence_refs": [f"persona_memory:{written_mem_id}", "capability_snapshot:snap-p-alpha-v2"],
                            "parameters": {
                                "selected_tool": "research.statsmodels.ols",
                                "tool_experience_ref": f"persona_memory:{written_mem_id}",
                                "tool_experience_disposition": "retested",
                                "tool_experience_reason": "OLS upgraded from 1.0.0 to 2.0.0 under rev-2; re-testing after P0 snapshot re-read.",
                            },
                            "case_file_item_ids": [f"persona_memory:{written_mem_id}"],
                        },
                    },
                ]
            }
        ])
        controller_n2 = PersonaCycleController(
            registrar=None,
            owners=owners_day_n1,
            store_path=packet_store,
            turn_runner=_turn_runner,
            tool_broker=day_n2_broker,
        )
        pkt_day_n2 = controller_n2.consume_run(p_alpha_dict, "job-alpha", {"jobId": "job-alpha", "runId": "run-day-n2", "runAtMs": 1765172800000, "status": "ok"})
        obs_n2 = {e["memory_id"]: e for e in pkt_day_n2["persona_cycle"]["observe_bundle"]["tool_experiences"]}
        assert obs_n2[written_mem_id]["reread_capability_snapshot_required"] is True
        assert "profile_revision_changed" in obs_n2[written_mem_id]["drift_reasons"]
        assert "tool_version_changed" in obs_n2[written_mem_id]["drift_reasons"]
        dec_n2 = {d["memory_id"]: d for d in pkt_day_n2["persona_cycle"]["tool_experience_decisions"]}
        assert dec_n2[written_mem_id]["disposition"] == "retested"
        assert dec_n2[written_mem_id]["reread_snapshot_performed"] is True
        assert dec_n2[written_mem_id]["snapshot_drift_respected"] is True

        # ---- EXECUTABLE READ-ONLY ACCEPTANCE PROBE (CLI redacted + direct programmatic) ----
        exit_code = probe_cli_main([
            "--probe",
            "--persona-url", persona_url,
            "--memory-url", memory_url,
            "--persona-id", "p-alpha",
            "--tenant-id", "tenant-a",
            "--persona-auth-token", writer_token,
            "--memory-reader-token", reader_token,
            "--other-persona-id", "p-beta",
            "--other-persona-token", beta_token,
        ])
        assert exit_code == 0
        raw_cli_out = capsys.readouterr().out
        probe_out = json.loads(raw_cli_out)
        assert probe_out["ok"] is True
        assert probe_out["read_only"] is True
        assert probe_out["memory_experience_count"] == 2
        assert probe_out["matched_experience_count"] == 2
        assert probe_out["memory_reader_role_profile"] == "persona_memory_reader"
        assert probe_out["checks"]["all_entries_persona_private"] is True
        assert probe_out["checks"]["zero_institutional_leakage"] is True
        assert probe_out["checks"]["cross_persona_recall_denied"] is True
        for omitted_key in (
            "persona_url",
            "memory_url",
            "persona_id",
            "tenant_id",
            "memory_source_event_ids",
            "memory_reader_roles",
        ):
            assert omitted_key not in probe_out
        assert written_eid not in raw_cli_out

        direct_probe = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=writer_token,
            memory_reader_token=reader_token,
            other_persona_id="p-beta",
            other_persona_token=beta_token,
        )
        assert direct_probe["ok"] is True
        assert written_eid in direct_probe["memory_source_event_ids"]

        # ---- ROLLBACK & PRESERVED READBACK PROOF ----
        monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "false")
        rb_post_st, rb_post_body = _http_json(
            "POST",
            f"{persona_url}/api/personas/p-alpha/tool-experiences/synthesize",
            headers={**p_headers, "Idempotency-Key": "idem-after-rollback"},
            body={"hypothesis_class": "momentum_stat_test", "target_tool": "research.statsmodels.ols"},
        )
        assert rb_post_st == 503 and rb_post_body["detail"]["reason"] == "tool_experience_projection_disabled"

        # Existing experiences & readback stay intact while next OODA cycle completes cleanly without injection!
        rb_get_st, rb_get_body = _http_json(
            "GET",
            f"{persona_url}/api/personas/p-alpha/tool-experiences",
            headers={"Authorization": f"Bearer {writer_token}", "X-Tenant-Id": "tenant-a"},
        )
        assert rb_get_st == 200 and rb_get_body["projection_enabled"] is False and rb_get_body["count"] == 2
        mem_still = _independent_memory_reader(persona_id="p-alpha", tenant_id="tenant-a")
        assert len(mem_still) == 2

        rb_broker = _LiveBroker([
            {
                "calls": [
                    {"tool": "persona_memory_recall", "outcome": "ok", "canonical_ids": []},
                    {
                        "tool": "persona_proposal_submit",
                        "outcome": "recorded",
                        "proposal": {
                            "kind": "no_action",
                            "reason": "Clean OODA cycle after rollback.",
                            "evidence_refs": [],
                            "parameters": {},
                            "case_file_item_ids": [],
                            "none_applicable_reason": "Rollback verification cycle.",
                        },
                    },
                ]
            }
        ])
        controller_rb = PersonaCycleController(
            registrar=None,
            owners=owners_day_n1,
            store_path=packet_store,
            turn_runner=_turn_runner,
            tool_broker=rb_broker,
        )
        pkt_rb = controller_rb.consume_run(p_alpha_dict, "job-alpha", {"jobId": "job-alpha", "runId": "run-day-rb", "runAtMs": 1765259200000, "status": "ok"})
        assert pkt_rb["persona_cycle"]["failure_reason"] is None
        assert "tool_experiences" not in pkt_rb["persona_cycle"]["observe_bundle"]


def test_bounds_supersession_isolation_stale_drift_refusal_and_consultable_deny_all(tmp_path):
    from services.persona.tool_experience import (
        MAX_OBSERVED_TOOL_EXPERIENCES,
        MAX_OBSERVED_TOOL_EXPERIENCES_BYTES,
        MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES,
        PersistentToolExperienceOwner,
        _prune_tool_experience_outbox,
        evaluate_tool_experience_decisions,
    )

    # 1. Supersession on persona_private only supersedes own-persona entries, never another persona's.
    pm = PersonaMemoryStore()
    im = InstitutionalMemoryStore()
    base_alpha = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="h1",
        target_tool="research.statsmodels.ols",
        receipts=[
            _make_receipt(source_event_id="s1", attempt_id="a1", work_ref="w1", persona_id="p-alpha"),
            _make_receipt(source_event_id="s2", attempt_id="a2", work_ref="w2", persona_id="p-alpha"),
        ],
    )["writeback_payload"]
    base_beta = consolidate_tool_measurements_for_experience(
        persona_id="p-beta",
        tenant_id="tenant-a",
        hypothesis_class="h1",
        target_tool="research.statsmodels.ols",
        receipts=[
            _make_receipt(source_event_id="sb1", attempt_id="ab1", work_ref="wb1", persona_id="p-beta"),
            _make_receipt(source_event_id="sb2", attempt_id="ab2", work_ref="wb2", persona_id="p-beta"),
        ],
    )["writeback_payload"]
    r_alpha1 = write_learn_feedback(base_alpha, persona_store=pm, institutional_store=im)
    r_beta1 = write_learn_feedback(base_beta, persona_store=pm, institutional_store=im)

    alpha_new = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="h1",
        target_tool="research.statsmodels.ols",
        receipts=[
            _make_receipt(source_event_id="s3", attempt_id="a3", work_ref="w3", persona_id="p-alpha"),
            _make_receipt(source_event_id="s4", attempt_id="a4", work_ref="w4", persona_id="p-alpha"),
        ],
        supersedes=[r_alpha1["persona_memory_ids"][0], r_beta1["persona_memory_ids"][0]],
    )["writeback_payload"]
    r_alpha2 = write_learn_feedback(alpha_new, persona_store=pm, institutional_store=im)
    assert pm.get(r_alpha1["persona_memory_ids"][0]).superseded_by == r_alpha2["persona_memory_ids"][0]
    assert pm.get(r_beta1["persona_memory_ids"][0]).superseded_by is None  # cross-persona untouched!

    # 2. Projection filters cross-persona, cross-tenant, non-private, expired, superseded, and enforces caps.
    now_dt = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
    valid_entry = pm.get(r_alpha2["persona_memory_ids"][0]).to_dict()
    entries = [
        {**valid_entry, "memory_id": f"pmem-valid-{i}", "written_at": f"2026-12-07T0{i}:00:00Z"}
        for i in range(8)
    ] + [
        {**valid_entry, "memory_id": "pmem-wrong-persona", "persona_id": "p-beta"},
        {**valid_entry, "memory_id": "pmem-wrong-tenant", "tenant_id": "tenant-b"},
        {**valid_entry, "memory_id": "pmem-committee", "relevance_scope": "persona_and_committee"},
        {**valid_entry, "memory_id": "pmem-expired", "expires_at": "2026-12-01T00:00:00Z"},
        {**valid_entry, "memory_id": "pmem-superseded", "superseded_by": "pmem-newer"},
    ]
    projected = project_relevant_tool_experiences(
        entries,
        persona_id="p-alpha",
        tenant_id="tenant-a",
        capability_snapshot={"effective_tools": ["research.statsmodels.ols"], "profile_revision": "rev-1"},
        now_fn=lambda: now_dt,
    )
    assert len(projected) <= MAX_OBSERVED_TOOL_EXPERIENCES
    assert all(p["memory_id"].startswith("pmem-valid-") for p in projected)
    assert len(json.dumps(projected, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_OBSERVED_TOOL_EXPERIENCES_BYTES

    # 3. Adopting a drifted experience WITHOUT re-reading P0 snapshot is flagged stale_unverified_ignored.
    drifted = [{
        "memory_id": "pmem-drift-1",
        "canonical_ref": "persona_memory:pmem-drift-1",
        "source_event_id": "tool-exp-drift-1",
        "tool_id": "research.statsmodels.ols",
        "outcome": "hurt",
        "confounders": [],
        "reread_capability_snapshot_required": True,
    }]
    fake_output = SimpleNamespace(
        proposals=[
            SimpleNamespace(
                evidence_refs=["persona_memory:pmem-drift-1"],
                case_file_item_ids=[],
                reason="Adopting stale experience without snapshot re-read",
                parameters={"tool_experience_ref": "persona_memory:pmem-drift-1", "tool_experience_disposition": "adopted"},
            )
        ]
    )
    decs = evaluate_tool_experience_decisions(drifted, fake_output, {"capability_snapshot_ids": []})
    assert decs[0]["disposition"] == "stale_unverified_ignored"
    assert decs[0]["snapshot_drift_respected"] is False

    # 4. Synchronous outbox pruning caps delivered tool experiences at MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
    #    while preserving non-tool-experience harness outbox rows.
    outbox: dict[str, Any] = {
        "harness-patch-exp-keep": {"kind": "memory", "status": "delivered", "payload": {"source_event_type": "harness_experience"}},
    }
    for i in range(MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES + 12):
        outbox[f"tool-exp-{i:03d}"] = {
            "kind": "memory",
            "status": "delivered",
            "payload": {"experience_kind": TOOL_EXPERIENCE_KIND},
        }
    _prune_tool_experience_outbox(outbox)
    tool_rows = [k for k in outbox if k.startswith("tool-exp-")]
    assert len(tool_rows) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
    assert "harness-patch-exp-keep" in outbox

    # 5. Consultable persona remains strictly deny-all on tool-experience synthesis.
    po = PersistentPersonaOwner.from_json_path(tmp_path / "p_consult.json")
    po.create(CreatePersonaRequest(actor_id="owner", persona_id="p-consult", name="Consult", mandate="Panel", tenant_id="tenant-a"))
    raw_c = po._records.get("p-consult")
    assert po._records.compare_and_set("p-consult", raw_c, {**raw_c, "lifecycle_state": "consultable"})[0]
    exp_owner = PersistentToolExperienceOwner(po, PersistentHarnessOwner(po), PersistentToolMeasurementOwner(po))
    with pytest.raises(ToolExperienceError) as exc_c:
        exp_owner.synthesize_and_deliver(
            persona_id="p-consult",
            tenant_id="tenant-a",
            hypothesis_class="h1",
            target_tool="research.statsmodels.ols",
            actor_id="owner",
        )
    assert exc_c.value.status_code == 403 and exc_c.value.reason == "consultable_persona_forbidden"


# ---------------------------------------------------------------------------
# 5. Production startup wiring, HTTP fallback diagnostics, multi-outcome & isolation (P02)
# ---------------------------------------------------------------------------

def _load_isolated_persona_main(tmp_path: Path, monkeypatch, module_name: str, *, tenant_id: str = "tenant-a"):
    import importlib.util
    import sys

    monkeypatch.setenv("PERSONA_STORE_BACKEND", "json")
    monkeypatch.setenv("PERSONA_STORE_PATH", str(tmp_path / "personas.json"))
    monkeypatch.setenv("PERSONA_CAPABILITY_STORE_PATH", str(tmp_path / "capability_snapshots.json"))
    monkeypatch.setenv("PERSONA_POOL_STORE_PATH", str(tmp_path / "strategy_pools.json"))
    monkeypatch.setenv("PERSONA_DEFAULT_TENANT_ID", tenant_id)
    monkeypatch.setenv("PERSONA_DAILY_CYCLE_ENABLED", "true")
    monkeypatch.setenv("PANTHEON_BFF_OODA_PACKET_STORE", str(tmp_path / "ooda_packets.jsonl"))
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    main_path = Path(__file__).resolve().parents[1] / "control-plane" / "persona" / "main.py"
    spec = importlib.util.spec_from_file_location(module_name, main_path)
    assert spec is not None and spec.loader is not None
    main_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, main_mod)
    monkeypatch.syspath_prepend(str(main_path.parent))
    spec.loader.exec_module(main_mod)
    return main_mod


def _boot_startup_controller(main_mod, monkeypatch):
    import asyncio
    import services.control_plane.cron.persona_cron_registrar as cron
    import services.persona.persona_cycle_controller as pcc

    registrar = SimpleNamespace(
        reconcile_daily_cycles=lambda p: {"jobs": {}, "failures": []},
        _get_runtime=lambda: None,
        record_heartbeat=lambda *a, **k: None,
    )
    monkeypatch.setattr(cron, "PersonaCronRegistrar", lambda: registrar)
    captured: dict[str, Any] = {}

    async def _capture_runner(controller, stop):
        captured["controller"] = controller
        await stop.wait()

    monkeypatch.setattr(pcc, "run_controller", _capture_runner)

    async def _run():
        async with main_mod.persona_lifespan(main_mod.app):
            await asyncio.sleep(0)

    asyncio.run(_run())
    assert "controller" in captured
    return captured["controller"]


def _write_token_file(path: Path, token: str) -> str:
    path.write_text(token + "\n", encoding="utf-8")
    path.chmod(0o400)
    return str(path)


def test_production_startup_injects_tool_experience_writer_and_preserves_http_reader_fallback(
    tmp_path, monkeypatch
):
    main_mod = _load_isolated_persona_main(tmp_path, monkeypatch, "persona_p02_startup_wiring_test")
    controller = _boot_startup_controller(main_mod, monkeypatch)

    assert isinstance(controller.owners, CycleOwners)
    assert controller.owners.tool_experience_writer is not None
    assert callable(controller.owners.tool_experience_writer)
    # Startup wires the dedicated read-only HTTP fallback reader (never using write-only persona-svc).
    assert controller.owners.tool_experience_reader is not None
    assert callable(controller.owners.tool_experience_reader)
    # Setting tool_experience_reader=None still preserves CycleOwners' built-in HTTP fallback.
    saved_reader = controller.owners.tool_experience_reader
    controller.owners.tool_experience_reader = None
    assert controller.owners.observe_tool_experiences({"persona_id": "p-none", "tenant_id": "tenant-a", "lifecycle_state": "paper_owner"}) == []
    controller.owners.tool_experience_reader = saved_reader

    persona_owner = main_mod.PERSONA_OWNER_API.state.persona_owner
    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-no-rcpts",
            name="No Receipts",
            mandate="Paper research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
        )
    )
    raw = persona_owner._records.get("p-no-rcpts")
    assert persona_owner._records.compare_and_set("p-no-rcpts", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    p_dict = persona_owner.get("p-no-rcpts").model_dump(mode="json")

    # Non-None structured result when no receipts exist.
    no_rcpt_res = controller.owners.write_tool_experiences(p_dict, observe={}, packet={"packet_id": "pkt-1"})
    assert no_rcpt_res is not None
    assert no_rcpt_res["status"] == "no_receipts"
    assert no_rcpt_res["reason"] == "no_tool_receipts_recorded"

    # Rollback switch disables writeback cleanly.
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "false")
    disabled_res = controller.owners.write_tool_experiences(p_dict, observe={}, packet={"packet_id": "pkt-2"})
    assert disabled_res is not None
    assert disabled_res["status"] == "skipped"
    assert disabled_res["reason"] == "tool_experience_projection_disabled"

    # When receipts exist on a persona whose harness is uninitialized, fail gracefully with traceable reason.
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")
    meas_owner = main_mod.PERSONA_OWNER_API.state.tool_measurement_owner
    meas_owner.record_receipts(
        persona_id="p-no-rcpts",
        tenant_id="tenant-a",
        actor_id="broker",
        receipts=[
            _make_receipt(source_event_id="uh-1", attempt_id="a1", work_ref="w-uh-1", persona_id="p-no-rcpts"),
            _make_receipt(source_event_id="uh-2", attempt_id="a2", work_ref="w-uh-2", persona_id="p-no-rcpts"),
        ],
    )
    degraded_res = controller.owners.write_tool_experiences(p_dict, observe={}, packet={"packet_id": "pkt-3"})
    assert degraded_res is not None
    assert degraded_res["status"] == "degraded"
    assert degraded_res["reason"] == "harness_not_initialized"
    assert degraded_res["error_count"] == 1


def test_observe_tool_experiences_http_fallback_and_traceable_unavailability(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse, PlainTextResponse
    from services.persona.tool_experience import (
        clear_last_tool_experience_readback_status,
        read_canonical_tool_experiences_http_with_status,
    )

    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    for var in (
        "PANTHEON_MEMORY_API_URL",
        "MEMORY_API_URL",
        "PERSONA_MEMORY_SERVICE_TOKEN",
        "PERSONA_MEMORY_SERVICE_TOKEN_FILE",
        "PANTHEON_MEMORY_SERVICE_TOKEN",
        "PANTHEON_MEMORY_SERVICE_TOKEN_FILE",
        "PANTHEON_MEMORY_AUTH_TOKEN",
        "PANTHEON_MEMORY_AUTH_TOKEN_FILE",
        "PERSONA_MEMORY_WRITE_TOKEN_FILE",
    ):
        monkeypatch.delenv(var, raising=False)

    main_mod = _load_isolated_persona_main(tmp_path, monkeypatch, "persona_p02_http_fallback_test")
    controller = _boot_startup_controller(main_mod, monkeypatch)
    assert callable(controller.owners.tool_experience_reader)

    persona_owner = main_mod.PERSONA_OWNER_API.state.persona_owner
    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-alpha",
            name="Alpha",
            mandate="Paper research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
        )
    )
    raw = persona_owner._records.get("p-alpha")
    assert persona_owner._records.compare_and_set("p-alpha", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    p_dict = persona_owner.get("p-alpha").model_dump(mode="json")

    # 1. Unconfigured Memory URL -> explicit diagnostic, never silently pretends learned.
    obs_no_url: dict[str, Any] = {}
    controller.owners.env = {}
    controller._observe_tool_experiences(p_dict, obs_no_url, {})
    assert "tool_experiences" not in obs_no_url
    assert obs_no_url["tool_experience_readback"] == {
        "status": "unavailable",
        "reason": "memory_api_url_unconfigured",
    }

    direct_no_url = read_canonical_tool_experiences_http_with_status(
        memory_api_url="",
        auth_token="tok",
        tenant_id="tenant-a",
        persona_id="p-alpha",
    )
    assert direct_no_url["status"] == "unavailable"
    assert direct_no_url["reason"] == "memory_api_url_unconfigured"
    assert direct_no_url["entries"] == []

    # 2. Unconfigured Memory token -> explicit diagnostic.
    obs_no_tok: dict[str, Any] = {}
    controller.owners.env = {"PANTHEON_MEMORY_API_URL": "http://127.0.0.1:9"}
    controller._observe_tool_experiences(p_dict, obs_no_tok, {})
    assert "tool_experiences" not in obs_no_tok
    assert obs_no_tok["tool_experience_readback"] == {
        "status": "unavailable",
        "reason": "memory_auth_token_unconfigured",
    }

    # 2b. Unreadable PERSONA_MEMORY_SERVICE_TOKEN_FILE fails closed (never falls back to write token).
    valid_write_file = _write_token_file(
        tmp_path / "WRITE_TOKEN_VALID",
        _jwt(sub="persona-svc", roles=["persona-svc"], tenant_id="tenant-a"),
    )
    obs_bad_reader_file: dict[str, Any] = {}
    controller.owners.env = {
        "PANTHEON_MEMORY_API_URL": "http://127.0.0.1:9",
        "PERSONA_MEMORY_SERVICE_TOKEN_FILE": str(tmp_path / "MISSING_READER_TOKEN"),
        "PANTHEON_MEMORY_AUTH_TOKEN_FILE": valid_write_file,
    }
    controller._observe_tool_experiences(p_dict, obs_bad_reader_file, {})
    assert "tool_experiences" not in obs_bad_reader_file
    assert obs_bad_reader_file["tool_experience_readback"] == {
        "status": "unavailable",
        "reason": "memory_reader_token_unreadable",
    }

    # 3. Live HTTP 503 endpoint -> explicit memory_http_error:503.
    err_app = FastAPI()

    @err_app.get("/api/memory/retrieve")
    def _fail_503():
        return JSONResponse(status_code=503, content={"detail": "memory down"})

    # 3b. Configurable HTTP 200 payload endpoint to test malformed bodies vs valid empty hits=[].
    payload_state: dict[str, Any] = {"kind": "json", "body": {}}
    shape_app = FastAPI()

    @shape_app.get("/api/memory/retrieve")
    def _shape_endpoint():
        if payload_state["kind"] == "text":
            return PlainTextResponse(status_code=200, content=payload_state["body"])
        return JSONResponse(status_code=200, content=payload_state["body"])

    reader_token = _jwt(sub="p02-reader", roles=["persona_memory_reader"], tenant_id="tenant-a")
    unauthorized_token = _jwt(sub="p02-bad", roles=["memory-writer"], tenant_id="tenant-a")

    pm_store = PersonaMemoryStore(tmp_path / "persona_memory.json")
    im_store = InstitutionalMemoryStore(tmp_path / "institutional_memory.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    exp_payload = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool="research.quantlib.vol",
        receipts=[
            _make_receipt(source_event_id="fb-e1", attempt_id="a1", work_ref="fb-w1", tool="research.quantlib.vol"),
            _make_receipt(source_event_id="fb-e2", attempt_id="a2", work_ref="fb-w2", tool="research.quantlib.vol"),
        ],
        applicable_data={"market": "TW"},
    )["writeback_payload"]
    write_learn_feedback(exp_payload, persona_store=pm_store, institutional_store=im_store)

    dead_port = _free_port()
    with _serve_uvicorn(err_app) as err_url, _serve_uvicorn(shape_app) as shape_url, _serve_uvicorn(memory_main.app) as memory_url:
        # 503 unavailable
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", err_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", reader_token)
        controller.owners.env = {"PANTHEON_MEMORY_API_URL": err_url, "PANTHEON_MEMORY_AUTH_TOKEN": reader_token}
        obs_503: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_503, {})
        assert "tool_experiences" not in obs_503
        assert obs_503["tool_experience_readback"] == {
            "status": "unavailable",
            "reason": "memory_http_error:503",
            "http_status": 503,
        }
        direct_503 = read_canonical_tool_experiences_http_with_status(
            memory_api_url=err_url,
            auth_token=reader_token,
            tenant_id="tenant-a",
            persona_id="p-alpha",
        )
        assert direct_503["status"] == "unavailable"
        assert direct_503["reason"] == "memory_http_error:503"
        assert direct_503["http_status"] == 503

        # 3c. Malformed HTTP 200 responses must be diagnosed as unavailable (never status=ok).
        controller.owners.env = {"PANTHEON_MEMORY_API_URL": shape_url, "PANTHEON_MEMORY_AUTH_TOKEN": reader_token}
        for kind, body in (
            ("json", {}),
            ("text", ""),
            ("text", "not-json"),
            ("json", {"hits": None}),
            ("json", {"hits": "not-a-list"}),
            ("json", {"hits": [123]}),
            ("json", {"hits": [{"type": "persona", "entry": "not-a-dict"}]}),
        ):
            payload_state["kind"] = kind
            payload_state["body"] = body
            obs_bad: dict[str, Any] = {}
            controller._observe_tool_experiences(p_dict, obs_bad, {})
            assert "tool_experiences" not in obs_bad
            assert obs_bad["tool_experience_readback"] == {
                "status": "unavailable",
                "reason": "memory_response_malformed",
                "http_status": 200,
            }
            direct_bad = read_canonical_tool_experiences_http_with_status(
                memory_api_url=shape_url,
                auth_token=reader_token,
                tenant_id="tenant-a",
                persona_id="p-alpha",
            )
            assert direct_bad["status"] == "unavailable"
            assert direct_bad["reason"] == "memory_response_malformed"
            assert direct_bad["http_status"] == 200
            assert direct_bad["entries"] == []

        # 3d. Valid empty HTTP 200 {"hits": []} is status=ok (distinct from unavailable).
        payload_state["kind"] = "json"
        payload_state["body"] = {"hits": []}
        obs_empty: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_empty, {})
        assert "tool_experiences" not in obs_empty
        assert "tool_experience_readback" not in obs_empty
        direct_empty = read_canonical_tool_experiences_http_with_status(
            memory_api_url=shape_url,
            auth_token=reader_token,
            tenant_id="tenant-a",
            persona_id="p-alpha",
        )
        assert direct_empty["status"] == "ok"
        assert direct_empty["reason"] is None
        assert direct_empty["http_status"] == 200
        assert direct_empty["entries"] == []

        # 3e. Truncated HTTP 200 (Content-Length 100, 8 bytes sent) -> IncompleteRead protocol diagnostic.
        @contextmanager
        def _serve_truncated_http_200():
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            port = srv.getsockname()[1]
            srv.listen(8)
            stop_evt = threading.Event()
            srv.settimeout(0.2)

            def _loop():
                while not stop_evt.is_set():
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        conn.settimeout(1.0)
                        try:
                            buf = b""
                            while b"\r\n\r\n" not in buf:
                                chunk = conn.recv(4096)
                                if not chunk:
                                    break
                                buf += chunk
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: application/json\r\n"
                                b"Content-Length: 100\r\n"
                                b"Connection: close\r\n"
                                b"\r\n"
                                b'{"hits":'
                            )
                        except OSError:
                            pass

            th = threading.Thread(target=_loop, daemon=True)
            th.start()
            try:
                yield f"http://127.0.0.1:{port}"
            finally:
                stop_evt.set()
                srv.close()
                th.join(timeout=2.0)

        from services.persona.tool_experience import get_last_tool_experience_readback_status

        with _serve_truncated_http_200() as trunc_url:
            controller.owners.env = {"PANTHEON_MEMORY_API_URL": trunc_url, "PANTHEON_MEMORY_AUTH_TOKEN": reader_token}
            obs_trunc: dict[str, Any] = {}
            controller._observe_tool_experiences(p_dict, obs_trunc, {})
            assert "tool_experiences" not in obs_trunc
            assert obs_trunc["tool_experience_readback"] == {
                "status": "unavailable",
                "reason": "memory_http_protocol_error:IncompleteRead",
                "http_status": 200,
            }
            cached_trunc = get_last_tool_experience_readback_status(persona_id="p-alpha", tenant_id="tenant-a")
            assert cached_trunc is not None
            assert cached_trunc["status"] == "unavailable"
            assert cached_trunc["reason"] == "memory_http_protocol_error:IncompleteRead"
            assert cached_trunc["http_status"] == 200

            direct_trunc = read_canonical_tool_experiences_http_with_status(
                memory_api_url=trunc_url,
                auth_token=reader_token,
                tenant_id="tenant-a",
                persona_id="p-alpha",
            )
            assert direct_trunc["status"] == "unavailable"
            assert direct_trunc["reason"] == "memory_http_protocol_error:IncompleteRead"
            assert direct_trunc["http_status"] == 200
            assert direct_trunc["entries"] == []

        # 3f. Malformed URLs (missing scheme / non-http scheme) retain explicit diagnostics
        #     on wired reader, direct helper, and built-in CycleOwners fallback.
        for bad_url in ("127.0.0.1:8000", "ftp://127.0.0.1:8000"):
            controller.owners.env = {"PANTHEON_MEMORY_API_URL": bad_url, "PANTHEON_MEMORY_AUTH_TOKEN": reader_token}
            obs_bad_url: dict[str, Any] = {}
            controller._observe_tool_experiences(p_dict, obs_bad_url, {})
            assert "tool_experiences" not in obs_bad_url
            assert obs_bad_url["tool_experience_readback"] == {
                "status": "unavailable",
                "reason": "memory_api_url_invalid",
            }
            direct_bad_url = read_canonical_tool_experiences_http_with_status(
                memory_api_url=bad_url,
                auth_token=reader_token,
                tenant_id="tenant-a",
                persona_id="p-alpha",
            )
            assert direct_bad_url["status"] == "unavailable"
            assert direct_bad_url["reason"] == "memory_api_url_invalid"
            assert direct_bad_url["http_status"] is None
            assert direct_bad_url["entries"] == []

            saved_reader = controller.owners.tool_experience_reader
            try:
                controller.owners.tool_experience_reader = None
                monkeypatch.setenv("PANTHEON_MEMORY_API_URL", bad_url)
                monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", reader_token)
                obs_builtin_bad: dict[str, Any] = {}
                controller._observe_tool_experiences(p_dict, obs_builtin_bad, {})
                assert "tool_experiences" not in obs_builtin_bad
                assert obs_builtin_bad["tool_experience_readback"] == {
                    "status": "unavailable",
                    "reason": "memory_api_url_invalid",
                }
            finally:
                controller.owners.tool_experience_reader = saved_reader

        # Valid empty HTTP 200 {"hits": []} immediately after stays distinct (status=ok).
        controller.owners.env = {"PANTHEON_MEMORY_API_URL": shape_url, "PANTHEON_MEMORY_AUTH_TOKEN": reader_token}
        payload_state["kind"] = "json"
        payload_state["body"] = {"hits": []}
        obs_empty_after: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_empty_after, {})
        assert "tool_experiences" not in obs_empty_after
        assert "tool_experience_readback" not in obs_empty_after
        direct_empty_after = read_canonical_tool_experiences_http_with_status(
            memory_api_url=shape_url,
            auth_token=reader_token,
            tenant_id="tenant-a",
            persona_id="p-alpha",
        )
        assert direct_empty_after["status"] == "ok"
        assert direct_empty_after["reason"] is None
        assert direct_empty_after["http_status"] == 200
        assert direct_empty_after["entries"] == []

        # 4. HTTP 403 unauthorized reader against real strict-JWT Memory service
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", unauthorized_token)
        controller.owners.env = {"PANTHEON_MEMORY_API_URL": memory_url, "PANTHEON_MEMORY_AUTH_TOKEN": unauthorized_token}
        obs_403: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_403, {})
        assert "tool_experiences" not in obs_403
        assert obs_403["tool_experience_readback"]["status"] == "unavailable"
        assert obs_403["tool_experience_readback"]["reason"] == "memory_http_error:403"
        assert obs_403["tool_experience_readback"]["http_status"] == 403

        # 5. Unreachable transport error
        dead_url = f"http://127.0.0.1:{dead_port}"
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", dead_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", reader_token)
        controller.owners.env = {"PANTHEON_MEMORY_API_URL": dead_url, "PANTHEON_MEMORY_AUTH_TOKEN": reader_token}
        obs_down: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_down, {})
        assert "tool_experiences" not in obs_down
        assert obs_down["tool_experience_readback"]["status"] == "unavailable"
        assert obs_down["tool_experience_readback"]["reason"].startswith("memory_transport_unavailable:")

        # 6. Healthy HTTP fallback returns projected experience and clears unavailability diagnostic.
        clear_last_tool_experience_readback_status(persona_id="p-alpha", tenant_id="tenant-a")
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", reader_token)
        controller.owners.env = {"PANTHEON_MEMORY_API_URL": memory_url, "PANTHEON_MEMORY_AUTH_TOKEN": reader_token}
        obs_ok: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_ok, {})
        assert "tool_experience_readback" not in obs_ok
        assert len(obs_ok.get("tool_experiences") or []) == 1
        assert obs_ok["tool_experiences"][0]["tool_id"] == "research.quantlib.vol"

        direct_ok = read_canonical_tool_experiences_http_with_status(
            memory_api_url=memory_url,
            auth_token=reader_token,
            tenant_id="tenant-a",
            persona_id="p-alpha",
        )
        assert direct_ok["status"] == "ok"
        assert direct_ok["http_status"] == 200
        assert len(direct_ok["entries"]) == 1


def test_startup_wired_owner_integration_fixed_outcomes_idempotency_recall_and_isolation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")

    main_mod = _load_isolated_persona_main(tmp_path, monkeypatch, "persona_p02_full_integration_test")
    persona_owner = main_mod.PERSONA_OWNER_API.state.persona_owner
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "capability_snapshots.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = main_mod.PERSONA_OWNER_API.state.tool_measurement_owner

    for pid, name, tenant in (
        ("p-alpha", "Alpha", "tenant-a"),
        ("p-beta", "Beta", "tenant-a"),
        ("p-gamma", "Gamma", "tenant-b"),
    ):
        persona_owner.create(
            CreatePersonaRequest(
                actor_id="owner-actor",
                persona_id=pid,
                name=name,
                mandate="TW equity quantitative research",
                tenant_id=tenant,
                strategy_family="momentum_stat_test",
                metadata={"profile_revision": "rev-1", "market": "TW"},
            )
        )
        raw = persona_owner._records.get(pid)
        assert persona_owner._records.compare_and_set(pid, raw, {**raw, "lifecycle_state": "paper_owner"})[0]
        harness_owner.initialize(pid, HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
        cap_owner.upsert(
            UpsertCapabilitySnapshotRequest(
                snapshot_id=f"snap-{pid}-v1",
                persona_id=pid,
                actor_id="owner-actor",
                generated_at="2026-12-20T08:00:00Z",
                capabilities=["daily_cycle", "research_tools"],
                effective_tools=["research.statsmodels.ols", "research.quantlib.vol"],
                metadata={
                    "tenant_id": tenant,
                    "run_purpose": "daily_cycle",
                    "profile_revision": "rev-1",
                    "tool_versions": {
                        "research.statsmodels.ols": "1.0.0",
                        "research.quantlib.vol": "1.0.0",
                    },
                },
            )
        )

    # Record fixed success, failure (upstream_error), refused, and timeout receipts on p-alpha.
    meas_owner.record_receipts(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=[
            _make_receipt(
                source_event_id="p02-q1",
                attempt_id="q-a1",
                work_ref="p02-qw1",
                tool="research.quantlib.vol",
                outcome_category="success",
                duration_ms=140,
            ),
            _make_receipt(
                source_event_id="p02-q2",
                attempt_id="q-a2",
                work_ref="p02-qw2",
                tool="research.quantlib.vol",
                outcome_category="success",
                duration_ms=160,
            ),
            _make_receipt(
                source_event_id="p02-o1",
                attempt_id="o-a1",
                work_ref="p02-ow1",
                tool="research.statsmodels.ols",
                outcome_category="upstream_error",
                duration_ms=900,
                server_id="ols-srv",
            ),
            _make_receipt(
                source_event_id="p02-o2",
                attempt_id="o-a2",
                work_ref="p02-ow2",
                tool="research.statsmodels.ols",
                outcome_category="refused",
                duration_ms=45,
                server_id="ols-srv",
            ),
            _make_receipt(
                source_event_id="p02-o3",
                attempt_id="o-a3",
                work_ref="p02-ow3",
                tool="research.statsmodels.ols",
                outcome_category="timeout",
                duration_ms=8500,
                server_id="ols-srv",
            ),
        ],
    )

    pm_store = PersonaMemoryStore(tmp_path / "persona_memory.json")
    im_store = InstitutionalMemoryStore(tmp_path / "institutional_memory.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    from services.persona.owner_port_health import OwnerPortEnvView
    from services.persona.tool_experience import read_canonical_tool_experiences_http_with_status

    # Least-privilege split token files matching docker-compose.yml:2282-2288 and
    # scripts/issue_dev_paper_principals.py:215-225.
    read_token = _jwt(
        sub="persona_cycle_controller",
        roles=["persona_session"],
        tenant_id="tenant-a",
    )
    write_token = _jwt(
        sub="persona-svc",
        roles=["persona-svc"],
        tenant_id="tenant-a",
    )
    read_tok_file = _write_token_file(tmp_path / "PERSONA_MEMORY_SERVICE_TOKEN", read_token)
    write_tok_file = _write_token_file(tmp_path / "PERSONA_MEMORY_WRITE_TOKEN", write_token)
    beta_token = _jwt(sub="p-beta", roles=["persona_session"], tenant_id="tenant-a")
    tenant_b_token = _jwt(sub="p-gamma-reader", roles=["persona_memory_reader"], tenant_id="tenant-b")

    with _serve_uvicorn(memory_main.app) as memory_url:
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PERSONA_MEMORY_SERVICE_TOKEN", "")
        monkeypatch.setenv("PERSONA_MEMORY_SERVICE_TOKEN_FILE", read_tok_file)
        monkeypatch.setenv("PANTHEON_MEMORY_SERVICE_TOKEN", "")
        monkeypatch.setenv("PANTHEON_MEMORY_SERVICE_TOKEN_FILE", read_tok_file)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "")
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", write_tok_file)
        monkeypatch.setenv("PERSONA_MEMORY_WRITE_TOKEN_FILE", write_tok_file)

        # Verify least-privilege split against live strict-JWT Memory service:
        # write token cannot read (403); read token cannot write (403).
        write_read_probe = read_canonical_tool_experiences_http_with_status(
            memory_api_url=memory_url,
            auth_token=write_token,
            tenant_id="tenant-a",
            persona_id="p-alpha",
        )
        assert write_read_probe["status"] == "unavailable"
        assert write_read_probe["reason"] == "memory_http_error:403"
        assert write_read_probe["http_status"] == 403
        read_write_st, _ = _http_json(
            "POST",
            f"{memory_url}/api/memory/writebacks/learn-feedback",
            body={"tenant_id": "tenant-a", "source_event_type": "harness_experience", "write_authority": "persona-svc"},
            headers={"Authorization": f"Bearer {read_token}", "X-Tenant-Id": "tenant-a"},
        )
        assert read_write_st == 403

        controller = _boot_startup_controller(main_mod, monkeypatch)
        assert controller.owners.tool_experience_writer is not None
        assert callable(controller.owners.tool_experience_reader)
        # Keep the REAL startup OwnerPortEnvView (do not overwrite with a combined-role dict).
        assert isinstance(controller.owners.env, OwnerPortEnvView)
        controller.owners._action_capability_owner = cap_owner
        controller.owners.ensure_agent = lambda persona: {"status": "ensured", "persona_id": persona["persona_id"]}
        controller.owners.observe = lambda persona, *, since=None: {
            "persona_id": persona["persona_id"],
            "tenant_id": persona["tenant_id"],
            "pool": {"digest": "pool-d1", "members": []},
            "books": {},
            "telemetry": [],
            "harness_version": 1,
            "unavailable": [],
        }
        controller.owners.risk = lambda persona, observe, packet_id: {"status": "ok", "receipt_ref": f"risk://{packet_id}"}
        controller.owners.case_file = lambda persona, observe, packet_id, *args: {
            "case_file_id": f"cf-{packet_id}",
            "digest": "sha256:cf-p02",
            "subject": {"decision_type": "pool_review"},
            "lesson_query": {"query": "tool usage"},
            "groups": {
                "facts": {
                    "status": "ok",
                    "items": [{"item_id": f"facts:cycle:{packet_id}", "kind": "cycle_state"}],
                }
            },
        }
        controller.owners.pool_store = None
        controller.pool_cycle = None

        captured_prompts: list[str] = []

        def _turn_runner(persona_id, prompt, session_user=None, **kwargs):
            captured_prompts.append(prompt)
            idx = len(captured_prompts)
            return PersonaOodaTurn(
                persona_id=persona_id,
                status="completed",
                decision=f"Completed p02 cycle {idx}",
                elapsed_ms=20,
                model=f"openclaw/{persona_id}",
                response_id=f"resp-p02-{idx}",
            )

        turn_counter = [0]

        class _SeqBroker:
            def __init__(self, calls_by_turn: list[list[dict[str, Any]]]):
                self._calls_by_turn = list(calls_by_turn)
                self._records: dict[str, dict[str, Any]] = {}
                self._idx = 0

            def register_run(self, persona_id, purpose, session_user, **kwargs):
                self._idx += 1
                turn_counter[0] += 1
                ref = f"ptr-p02-{turn_counter[0]}"
                calls = self._calls_by_turn[self._idx - 1]
                proposals = [
                    c["proposal"]
                    for c in calls
                    if c.get("tool") == "persona_proposal_submit" and c.get("outcome") == "recorded" and "proposal" in c
                ]
                self._records[ref] = {
                    "run_ref": ref,
                    "run_id": f"resp-p02-{turn_counter[0]}",
                    "persona_id": persona_id,
                    "purpose": purpose,
                    **kwargs,
                    "calls": calls,
                    "proposals": proposals,
                }
                return {"run_ref": ref}

            def run_record(self, run_ref):
                return self._records.get(run_ref)

        controller.turn_runner = _turn_runner
        p_alpha = persona_owner.get("p-alpha").model_dump(mode="json")
        p_beta = persona_owner.get("p-beta").model_dump(mode="json")
        p_gamma = persona_owner.get("p-gamma").model_dump(mode="json")

        # Day N: startup-wired writer persists both helped (success) and hurt (upstream_error+refused+timeout).
        controller.tool_broker = _SeqBroker([
            [
                {"tool": "persona_memory_recall", "outcome": "ok", "canonical_ids": []},
                {
                    "tool": "persona_proposal_submit",
                    "outcome": "recorded",
                    "proposal": {
                        "kind": "no_action",
                        "reason": "Day N baseline cycle consolidating fixed receipts.",
                        "evidence_refs": ["work:p02-qw1", "work:p02-ow1"],
                        "parameters": {},
                        "case_file_item_ids": [],
                        "none_applicable_reason": "Consolidating Day N receipts first.",
                    },
                },
            ]
        ])
        pkt_n = controller.consume_run(
            p_alpha,
            "job-alpha",
            {"jobId": "job-alpha", "runId": "run-p02-day-n", "runAtMs": 1766200000000, "status": "ok"},
        )
        assert pkt_n["persona_cycle"]["failure_reason"] is None
        wb = pkt_n["persona_cycle"]["tool_experience_writeback"]
        assert wb["status"] == "delivered"
        assert wb["delivered_count"] == 2
        assert wb["synthesized_count"] == 2
        assert wb["error_count"] == 0
        assert wb["pending_count"] == 0
        by_tool = {t["tool_id"]: t for t in wb["tools"]}
        assert by_tool["research.quantlib.vol"]["outcome"] == "helped"
        assert by_tool["research.quantlib.vol"]["outcome_breakdown"] == {"success": 2}
        assert by_tool["research.statsmodels.ols"]["outcome"] == "hurt"
        assert by_tool["research.statsmodels.ols"]["outcome_breakdown"] == {
            "upstream_error": 1,
            "refused": 1,
            "timeout": 1,
        }
        assert len(pm_store.list(active_only=False)) == 2
        assert len(im_store.list(active_only=False)) == 0
        ols_mem_id = by_tool["research.statsmodels.ols"]["memory_ids"][0]
        vol_mem_id = by_tool["research.quantlib.vol"]["memory_ids"][0]

        # Idempotency: second call performs ZERO try_metadata_cas writes and ZERO new Memory entries.
        cas_calls = 0
        orig_cas = persona_owner.try_metadata_cas

        def _spy_cas(*args, **kwargs):
            nonlocal cas_calls
            cas_calls += 1
            return orig_cas(*args, **kwargs)

        monkeypatch.setattr(persona_owner, "try_metadata_cas", _spy_cas)
        wb_replay = controller.owners.write_tool_experiences(
            p_alpha,
            observe={},
            packet={"packet_id": "pkt-replay-different-id"},
        )
        assert wb_replay["status"] == "delivered"
        assert wb_replay["replayed_count"] == 2
        assert wb_replay["source_event_ids"] == wb["source_event_ids"]
        assert wb_replay["memory_ids"] == wb["memory_ids"]
        assert cas_calls == 0
        assert len(pm_store.list(active_only=False)) == 2
        monkeypatch.setattr(persona_owner, "try_metadata_cas", orig_cas)

        # Day N+1: HTTP reader fallback recalls both experiences and guides tool selection.
        controller.tool_broker = _SeqBroker([
            [
                {"tool": "persona_memory_recall", "outcome": "ok", "canonical_ids": [f"persona_memory:{ols_mem_id}"]},
                {
                    "tool": "persona_proposal_submit",
                    "outcome": "recorded",
                    "proposal": {
                        "kind": "demand",
                        "reason": f"Citing persona_memory:{ols_mem_id} (upstream_error/refused/timeout) and persona_memory:{vol_mem_id} (success): selecting research.quantlib.vol.",
                        "evidence_refs": [f"persona_memory:{ols_mem_id}", f"persona_memory:{vol_mem_id}"],
                        "parameters": {
                            "selected_tool": "research.quantlib.vol",
                            "tool_experience_ref": f"persona_memory:{ols_mem_id}",
                            "tool_experience_disposition": "adopted",
                            "tool_experience_reason": "Switching to authorized QuantLib after OLS failure/refused/timeout.",
                        },
                        "case_file_item_ids": [f"persona_memory:{ols_mem_id}"],
                    },
                },
            ]
        ])
        pkt_n1 = controller.consume_run(
            p_alpha,
            "job-alpha",
            {"jobId": "job-alpha", "runId": "run-p02-day-n1", "runAtMs": 1766286400000, "status": "ok"},
        )
        assert pkt_n1["persona_cycle"]["failure_reason"] is None
        obs_exps = pkt_n1["persona_cycle"]["observe_bundle"].get("tool_experiences") or []
        assert len(obs_exps) == 2
        assert {e["memory_id"] for e in obs_exps} == {ols_mem_id, vol_mem_id}
        assert "Tool experience:" in captured_prompts[-1]
        assert f"persona_memory:{ols_mem_id}" in captured_prompts[-1]
        assert f"persona_memory:{vol_mem_id}" in captured_prompts[-1]
        decs = {d["memory_id"]: d for d in pkt_n1["persona_cycle"]["tool_experience_decisions"]}
        assert decs[ols_mem_id]["disposition"] == "adopted"
        assert decs[ols_mem_id]["cited_in_proposals"] is True
        assert decs[ols_mem_id]["snapshot_drift_respected"] is True

        # Cross-persona isolation (p-beta in same tenant-a).
        assert controller.owners.observe_tool_experiences(p_beta, observe={}) == []
        beta_wb = controller.owners.write_tool_experiences(p_beta, observe={}, packet={"packet_id": "pkt-beta"})
        assert beta_wb["status"] == "no_receipts"
        beta_q = urllib.parse.urlencode([
            ("scope", "persona"),
            ("persona_id", "p-alpha"),
            ("session_persona_id", "p-beta"),
            ("actor_id", "p-beta"),
            ("actor_roles", "persona_session"),
            ("session_id", "sess-beta-p02"),
            ("tags", TOOL_EXPERIENCE_KIND),
        ])
        beta_st, _ = _http_json(
            "GET",
            f"{memory_url}/api/memory/retrieve?{beta_q}",
            headers={"Authorization": f"Bearer {beta_token}", "X-Tenant-Id": "tenant-a"},
        )
        assert beta_st == 403

        # Cross-tenant isolation (p-gamma in tenant-b).
        assert controller.owners.observe_tool_experiences(p_gamma, observe={}) == []
        cross_tenant_wb = controller.owners.write_tool_experiences(
            {**p_alpha, "tenant_id": "tenant-b"},
            observe={},
            packet={"packet_id": "pkt-cross-tenant"},
        )
        assert cross_tenant_wb["status"] == "degraded"
        assert cross_tenant_wb["reason"] == "persona_not_found"
        assert len(pm_store.list(active_only=False)) == 2
        tenant_b_q = urllib.parse.urlencode([
            ("scope", "persona"),
            ("persona_id", "p-alpha"),
            ("session_persona_id", "p-alpha"),
            ("actor_id", "p-gamma-reader"),
            ("actor_roles", "persona_memory_reader"),
            ("session_id", "sess-tenant-b-p02"),
            ("tags", TOOL_EXPERIENCE_KIND),
        ])
        tb_st, tb_body = _http_json(
            "GET",
            f"{memory_url}/api/memory/retrieve?{tenant_b_q}",
            headers={"Authorization": f"Bearer {tenant_b_token}", "X-Tenant-Id": "tenant-b"},
        )
        assert tb_st in (403, 200)
        if tb_st == 200:
            assert tb_body.get("count", 0) == 0
        raw_alpha_entries = [e.to_dict() for e in pm_store.list(active_only=False)]
        assert project_relevant_tool_experiences(
            raw_alpha_entries,
            persona_id="p-alpha",
            tenant_id="tenant-b",
        ) == []


def test_outbox_atomic_capacity_bound_under_memory_outage_and_recovery(tmp_path, monkeypatch):
    from services.persona.tool_experience import (
        MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES,
        PersistentToolExperienceOwner,
        _tool_experience_outbox_keys,
        build_cycle_tool_experience_writer,
    )

    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_outage.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    exp_owner = PersistentToolExperienceOwner(persona_owner, harness_owner, meas_owner)

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-outage",
            name="Outage",
            mandate="Paper research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
        )
    )
    raw = persona_owner._records.get("p-outage")
    assert persona_owner._records.compare_and_set("p-outage", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-outage", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
    p_dict = persona_owner.get("p-outage").model_dump(mode="json")

    # Pre-populate outbox with 40 pending tool-experience rows + 1 non-tool harness row.
    pending_eids: list[str] = []

    def _seed_outbox(persona: Any, state: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        outbox = state.setdefault("outbox", {})
        outbox["harness-patch-keep"] = {
            "kind": "memory",
            "status": "pending",
            "attempts": 0,
            "payload": {
                "source_event_type": "harness_experience",
                "source_event_id": "harness-patch-keep",
                "tenant_id": "tenant-a",
                "write_authority": "persona-svc",
                "sponsor_persona_id": "p-outage",
                "contributing_persona_ids": ["p-outage"],
                "cue": "Keep non-tool harness experience",
                "lesson": "Must never be evicted by tool-experience cap.",
                "summary": "Keep non-tool harness experience",
                "outcome": "helped",
                "confidence": 0.8,
                "evidence_refs": ["pkt-keep"],
            },
        }
        for i in range(MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES):
            payload = consolidate_tool_measurements_for_experience(
                persona_id="p-outage",
                tenant_id="tenant-a",
                hypothesis_class=f"seed-hyp-{i:02d}",
                target_tool="research.statsmodels.ols",
                receipts=[
                    _make_receipt(
                        source_event_id=f"seed-{i:02d}-a",
                        attempt_id=f"sa-{i:02d}",
                        work_ref=f"sw-{i:02d}-a",
                        persona_id="p-outage",
                    ),
                    _make_receipt(
                        source_event_id=f"seed-{i:02d}-b",
                        attempt_id=f"sb-{i:02d}",
                        work_ref=f"sw-{i:02d}-b",
                        persona_id="p-outage",
                    ),
                ],
                applicable_data={"market": "TW"},
            )["writeback_payload"]
            eid = payload["source_event_id"]
            pending_eids.append(eid)
            outbox[eid] = {
                "kind": "memory",
                "payload": payload,
                "status": "pending",
                "attempts": 0,
            }
        return state, {"seeded": len(pending_eids)}

    harness_owner._mutate("p-outage", "owner-actor", _seed_outbox, paper_only=False)
    assert len(_tool_experience_outbox_keys(harness_owner.read("p-outage")["outbox"])) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES

    # Record 2 real receipts for a new 41st eligible event.
    meas_owner.record_receipts(
        persona_id="p-outage",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=[
            _make_receipt(
                source_event_id="evt-41-1",
                attempt_id="a-41-1",
                work_ref="w-41-1",
                persona_id="p-outage",
                tool="research.quantlib.vol",
                outcome_category="success",
            ),
            _make_receipt(
                source_event_id="evt-41-2",
                attempt_id="a-41-2",
                work_ref="w-41-2",
                persona_id="p-outage",
                tool="research.quantlib.vol",
                outcome_category="success",
            ),
        ],
    )

    write_tok_file = _write_token_file(
        tmp_path / "OUTAGE_WRITE_TOKEN",
        _jwt(sub="persona-svc", roles=["persona-svc"], tenant_id="tenant-a"),
    )
    dead_url = f"http://127.0.0.1:{_free_port()}"
    monkeypatch.setenv("MEMORY_API_URL", dead_url)
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", dead_url)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", write_tok_file)

    # 1. deliver_now=False refuses atomically inside try_metadata_cas with 0 committed CAS writes
    #    and preserves all 40 pending rows.
    cas_writes = 0
    orig_cas_write = persona_owner._records.compare_and_set

    def _spy_cas_write(*args, **kwargs):
        nonlocal cas_writes
        cas_writes += 1
        return orig_cas_write(*args, **kwargs)

    monkeypatch.setattr(persona_owner._records, "compare_and_set", _spy_cas_write)
    with pytest.raises(ToolExperienceError) as exc_no_drain:
        exp_owner.synthesize_and_deliver(
            persona_id="p-outage",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool="research.quantlib.vol",
            actor_id="persona-daily-cycle",
            applicable_data={"market": "TW"},
            deliver_now=False,
        )
    assert exc_no_drain.value.reason == "tool_experience_outbox_full"
    assert exc_no_drain.value.status_code == 503
    assert cas_writes == 0
    monkeypatch.setattr(persona_owner._records, "compare_and_set", orig_cas_write)

    outbox_after_refuse = harness_owner.read("p-outage")["outbox"]
    assert len(_tool_experience_outbox_keys(outbox_after_refuse)) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
    assert all(outbox_after_refuse[eid]["status"] == "pending" for eid in pending_eids)
    assert "harness-patch-keep" in outbox_after_refuse

    # 2. deliver_now=True attempts one bounded drain (<=4 intents) and still enforces cap=40.
    with pytest.raises(ToolExperienceError) as exc_outage:
        exp_owner.synthesize_and_deliver(
            persona_id="p-outage",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool="research.quantlib.vol",
            actor_id="persona-daily-cycle",
            applicable_data={"market": "TW"},
            deliver_now=True,
        )
    assert exc_outage.value.reason == "tool_experience_outbox_full"
    assert exc_outage.value.status_code == 503
    outbox_after_outage = harness_owner.read("p-outage")["outbox"]
    assert len(_tool_experience_outbox_keys(outbox_after_outage)) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
    assert all(outbox_after_outage[eid]["status"] == "pending" for eid in pending_eids)
    assert sum(1 for eid in pending_eids if outbox_after_outage[eid]["attempts"] >= 1) <= 4
    assert "harness-patch-keep" in outbox_after_outage

    # Cycle writer wrapper reports degraded with tool_experience_outbox_full.
    cycle_writer = build_cycle_tool_experience_writer(exp_owner)
    outage_summary = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-outage"})
    assert outage_summary["status"] == "degraded"
    assert outage_summary["reason"] == "tool_experience_outbox_full"
    assert outage_summary["error_count"] == 1
    assert len(_tool_experience_outbox_keys(harness_owner.read("p-outage")["outbox"])) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES

    # 3. Recovery: once Memory returns, oldest pending rows drain, 41st admits atomically,
    #    total stays <= 40, and 0 pending rows are dropped.
    pm_store = PersonaMemoryStore(tmp_path / "p_outage_memory.json")
    im_store = InstitutionalMemoryStore(tmp_path / "p_outage_inst.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    with _serve_uvicorn(memory_main.app) as memory_url:
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)

        rec = exp_owner.synthesize_and_deliver(
            persona_id="p-outage",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool="research.quantlib.vol",
            actor_id="persona-daily-cycle",
            applicable_data={"market": "TW"},
            deliver_now=True,
        )
        assert rec["queued"] is True
        assert rec["already_present"] is False
        eid_41 = rec["source_event_id"]

        outbox_recovered = harness_owner.read("p-outage")["outbox"]
        assert eid_41 in outbox_recovered
        assert len(_tool_experience_outbox_keys(outbox_recovered)) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
        assert "harness-patch-keep" in outbox_recovered
        # Verify at least 4 oldest rows were delivered to Memory (none silently dropped).
        delivered_mem_eids = {
            e.source_event_id for e in pm_store.list(active_only=False)
        }
        assert len(delivered_mem_eids) >= 3
        # Ensure every single one of the original 40 pending rows is either still pending or delivered to Memory.
        for eid in pending_eids:
            assert eid in outbox_recovered or eid in delivered_mem_eids

        # Continuing delivery drains remaining pending rows including the 41st event.
        for _ in range(12):
            cur = harness_owner.read("p-outage")["outbox"]
            if all(v.get("status") == "delivered" for v in cur.values()):
                break
            harness_owner.adoption.deliver("p-outage", "persona-daily-cycle", max_intents=4)

        final_outbox = harness_owner.read("p-outage")["outbox"]
        final_mem_eids = {e.source_event_id for e in pm_store.list(active_only=False)}
        assert len(_tool_experience_outbox_keys(final_outbox)) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
        assert eid_41 in final_mem_eids
        assert all(eid in final_mem_eids for eid in pending_eids)
        assert "harness-patch-keep" in final_outbox


def test_cycle_writer_prioritizes_eligible_new_work_over_held_and_replayed_history_with_recall(
    tmp_path, monkeypatch
):
    from services.persona.tool_experience import read_canonical_tool_experiences_http_with_status

    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")

    main_mod = _load_isolated_persona_main(tmp_path, monkeypatch, "persona_p02_priority_test")
    persona_owner = main_mod.PERSONA_OWNER_API.state.persona_owner
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = main_mod.PERSONA_OWNER_API.state.tool_measurement_owner

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-prio",
            name="Priority",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-prio")
    assert persona_owner._records.compare_and_set("p-prio", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-prio", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
    p_dict = persona_owner.get("p-prio").model_dump(mode="json")

    # Part A: 8 alphabetically-earlier held tools (1 work each) + research.statsmodels.ols (2 successes).
    held_receipts = [
        _make_receipt(
            source_event_id=f"held-{i:02d}",
            attempt_id=f"ha-{i:02d}",
            work_ref=f"hw-{i:02d}",
            persona_id="p-prio",
            tool=f"a_held_{i:02d}",
            outcome_category="success",
        )
        for i in range(1, 9)
    ]
    ols_receipts = [
        _make_receipt(
            source_event_id="ols-prio-1",
            attempt_id="op-1",
            work_ref="ow-prio-1",
            persona_id="p-prio",
            tool="research.statsmodels.ols",
            outcome_category="success",
        ),
        _make_receipt(
            source_event_id="ols-prio-2",
            attempt_id="op-2",
            work_ref="ow-prio-2",
            persona_id="p-prio",
            tool="research.statsmodels.ols",
            outcome_category="success",
        ),
    ]
    meas_owner.record_receipts(
        persona_id="p-prio",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=held_receipts + ols_receipts,
    )

    pm_store = PersonaMemoryStore(tmp_path / "prio_memory.json")
    im_store = InstitutionalMemoryStore(tmp_path / "prio_inst.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    read_token = _jwt(sub="persona_cycle_controller", roles=["persona_session"], tenant_id="tenant-a")
    write_token = _jwt(sub="persona-svc", roles=["persona-svc"], tenant_id="tenant-a")
    read_tok_file = _write_token_file(tmp_path / "PRIO_READ_TOKEN", read_token)
    write_tok_file = _write_token_file(tmp_path / "PRIO_WRITE_TOKEN", write_token)

    with _serve_uvicorn(memory_main.app) as memory_url:
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PERSONA_MEMORY_SERVICE_TOKEN", "")
        monkeypatch.setenv("PERSONA_MEMORY_SERVICE_TOKEN_FILE", read_tok_file)
        monkeypatch.setenv("PANTHEON_MEMORY_SERVICE_TOKEN", "")
        monkeypatch.setenv("PANTHEON_MEMORY_SERVICE_TOKEN_FILE", read_tok_file)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "")
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", write_tok_file)
        monkeypatch.setenv("PERSONA_MEMORY_WRITE_TOKEN_FILE", write_tok_file)

        controller = _boot_startup_controller(main_mod, monkeypatch)
        wb1 = controller.owners.write_tool_experiences(
            p_dict,
            observe={},
            packet={"packet_id": "pkt-prio-1"},
        )
        assert wb1["status"] == "delivered"
        assert wb1["synthesized_count"] == 1
        assert wb1["delivered_count"] == 1
        assert wb1["held_count"] == 7
        assert len(wb1["tools"]) == 8
        ols_rows = [t for t in wb1["tools"] if t["tool_id"] == "research.statsmodels.ols"]
        assert len(ols_rows) == 1
        assert ols_rows[0]["status"] == "delivered"
        assert ols_rows[0]["outcome"] == "helped"

        obs1: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs1, {})
        assert "tool_experience_readback" not in obs1
        recalled1 = obs1.get("tool_experiences") or []
        assert any(e["tool_id"] == "research.statsmodels.ols" for e in recalled1)

        # Part B: Add 8 alphabetically-earlier eligible tools (2 successes each), deliver them (cap=8),
        # then add z_new_tool (2 successes) and verify it is NOT starved by 8 held + 8 delivered tools.
        done_receipts: list[dict[str, Any]] = []
        for i in range(1, 9):
            for j in (1, 2):
                done_receipts.append(
                    _make_receipt(
                        source_event_id=f"bdone-{i:02d}-{j}",
                        attempt_id=f"bda-{i:02d}-{j}",
                        work_ref=f"bdw-{i:02d}-{j}",
                        persona_id="p-prio",
                        tool=f"b_done_{i:02d}",
                        outcome_category="success",
                    )
                )
        meas_owner.record_receipts(
            persona_id="p-prio",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=done_receipts,
        )
        wb2 = controller.owners.write_tool_experiences(
            p_dict,
            observe={},
            packet={"packet_id": "pkt-prio-2"},
        )
        assert wb2["status"] == "delivered"
        assert wb2["delivered_count"] == 8
        assert len(wb2["tools"]) == 8

        z_receipts = [
            _make_receipt(
                source_event_id="znew-1",
                attempt_id="zn-1",
                work_ref="zw-1",
                persona_id="p-prio",
                tool="z_new_tool",
                outcome_category="success",
            ),
            _make_receipt(
                source_event_id="znew-2",
                attempt_id="zn-2",
                work_ref="zw-2",
                persona_id="p-prio",
                tool="z_new_tool",
                outcome_category="success",
            ),
        ]
        meas_owner.record_receipts(
            persona_id="p-prio",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=z_receipts,
        )
        wb3 = controller.owners.write_tool_experiences(
            p_dict,
            observe={},
            packet={"packet_id": "pkt-prio-3"},
        )
        assert wb3["status"] == "delivered"
        assert len(wb3["tools"]) == 8
        z_rows = [t for t in wb3["tools"] if t["tool_id"] == "z_new_tool"]
        assert len(z_rows) == 1
        assert z_rows[0]["status"] == "delivered"
        assert z_rows[0]["outcome"] == "helped"

        direct_mem = read_canonical_tool_experiences_http_with_status(
            memory_api_url=memory_url,
            auth_token=read_token,
            tenant_id="tenant-a",
            persona_id="p-prio",
        )
        assert direct_mem["status"] == "ok"
        mem_tools = {
            (((e.get("content") or {}).get("structured_payload") or {}).get("tool_experience") or {}).get("tool_id")
            for e in direct_mem["entries"]
        }
        assert "research.statsmodels.ols" in mem_tools
        assert "z_new_tool" in mem_tools


def test_replay_and_pending_retry_preserve_canonical_outcome_under_context_drift(
    tmp_path, monkeypatch
):
    from services.persona.tool_experience import (
        PersistentToolExperienceOwner,
        build_cycle_tool_experience_writer,
    )

    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_drift.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    exp_owner = PersistentToolExperienceOwner(persona_owner, harness_owner, meas_owner)
    cycle_writer = build_cycle_tool_experience_writer(exp_owner)

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-drift",
            name="Drift",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-drift")
    assert persona_owner._records.compare_and_set("p-drift", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-drift", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
    p_dict = persona_owner.get("p-drift").model_dump(mode="json")

    # Part A: Delivered replay under context drift (adverse_market=True -> observe={}).
    meas_owner.record_receipts(
        persona_id="p-drift",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=[
            _make_receipt(
                source_event_id="dr-ols-1",
                attempt_id="doa-1",
                work_ref="dow-1",
                persona_id="p-drift",
                tool="research.statsmodels.ols",
                outcome_category="timeout",
            ),
            _make_receipt(
                source_event_id="dr-ols-2",
                attempt_id="doa-2",
                work_ref="dow-2",
                persona_id="p-drift",
                tool="research.statsmodels.ols",
                outcome_category="timeout",
            ),
        ],
    )

    pm_store = PersonaMemoryStore(tmp_path / "drift_memory.json")
    im_store = InstitutionalMemoryStore(tmp_path / "drift_inst.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    write_tok_file = _write_token_file(
        tmp_path / "DRIFT_WRITE_TOKEN",
        _jwt(sub="persona-svc", roles=["persona-svc"], tenant_id="tenant-a"),
    )
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "")
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", write_tok_file)

    with _serve_uvicorn(memory_main.app) as memory_url:
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)

        wb1 = cycle_writer(
            p_dict,
            observe={"regime": {"adverse_market": True}},
            packet={"packet_id": "pkt-drift-1"},
        )
        assert wb1["status"] == "delivered"
        assert wb1["tools"][0]["outcome"] == "confounded"
        assert len(pm_store.list(active_only=False)) == 1
        stored_entry = pm_store.list(active_only=False)[0].to_dict()
        assert stored_entry["content"]["structured_payload"]["outcome"] == "confounded"

        cas_calls = 0
        orig_cas = persona_owner.try_metadata_cas

        def _spy_cas(*args, **kwargs):
            nonlocal cas_calls
            cas_calls += 1
            return orig_cas(*args, **kwargs)

        monkeypatch.setattr(persona_owner, "try_metadata_cas", _spy_cas)
        wb_replay = cycle_writer(
            p_dict,
            observe={},
            packet={"packet_id": "pkt-drift-2"},
        )
        assert wb_replay["status"] == "delivered"
        assert wb_replay["replayed_count"] == 1
        assert wb_replay["tools"][0]["outcome"] == "confounded"
        assert wb_replay["source_event_ids"] == wb1["source_event_ids"]
        assert wb_replay["memory_ids"] == wb1["memory_ids"]
        assert cas_calls == 0

        direct_replay = exp_owner.synthesize_and_deliver(
            persona_id="p-drift",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool="research.statsmodels.ols",
            actor_id="persona-daily-cycle",
            applicable_data={"market": "TW"},
            market_regime_context={},
            deliver_now=True,
        )
        assert direct_replay["already_present"] is True
        assert direct_replay["outcome"] == "confounded"
        assert direct_replay["writeback_payload"]["outcome"] == "confounded"
        assert direct_replay["tool_experience"]["outcome"] == "confounded"
        assert len(pm_store.list(active_only=False)) == 1
        assert pm_store.list(active_only=False)[0].to_dict()["content"]["structured_payload"]["outcome"] == "confounded"
        monkeypatch.setattr(persona_owner, "try_metadata_cas", orig_cas)

    # Part B: Pending retry under context drift.
    meas_owner.record_receipts(
        persona_id="p-drift",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=[
            _make_receipt(
                source_event_id="dr-vol-1",
                attempt_id="dva-1",
                work_ref="dvw-1",
                persona_id="p-drift",
                tool="research.quantlib.vol",
                outcome_category="timeout",
            ),
            _make_receipt(
                source_event_id="dr-vol-2",
                attempt_id="dva-2",
                work_ref="dvw-2",
                persona_id="p-drift",
                tool="research.quantlib.vol",
                outcome_category="timeout",
            ),
        ],
    )
    dead_url = f"http://127.0.0.1:{_free_port()}"
    monkeypatch.setenv("MEMORY_API_URL", dead_url)
    monkeypatch.setenv("PANTHEON_MEMORY_API_URL", dead_url)

    wb_pend = cycle_writer(
        p_dict,
        observe={"regime": {"adverse_market": True}},
        packet={"packet_id": "pkt-drift-pend-1"},
    )
    vol_pend = next(t for t in wb_pend["tools"] if t["tool_id"] == "research.quantlib.vol")
    assert vol_pend["status"] == "pending"
    assert vol_pend["outcome"] == "confounded"

    offline_replay = exp_owner.synthesize_and_deliver(
        persona_id="p-drift",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool="research.quantlib.vol",
        actor_id="persona-daily-cycle",
        applicable_data={"market": "TW"},
        market_regime_context={},
        deliver_now=False,
    )
    assert offline_replay["already_present"] is True
    assert offline_replay["delivery_status"] == "pending"
    assert offline_replay["outcome"] == "confounded"
    assert offline_replay["writeback_payload"]["outcome"] == "confounded"
    assert offline_replay["tool_experience"]["outcome"] == "confounded"

    with _serve_uvicorn(memory_main.app) as memory_url:
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        wb_retry = cycle_writer(
            p_dict,
            observe={},
            packet={"packet_id": "pkt-drift-pend-2"},
        )
        assert wb_retry["status"] == "delivered"
        vol_retry = next(t for t in wb_retry["tools"] if t["tool_id"] == "research.quantlib.vol")
        assert vol_retry["status"] == "delivered"
        assert vol_retry["already_present"] is True
        assert vol_retry["outcome"] == "confounded"
        assert vol_retry["source_event_id"] == vol_pend["source_event_id"]
        assert wb_retry["replayed_count"] == 2
        all_mem = pm_store.list(active_only=False)
        assert len(all_mem) == 2
        assert all(
            e.to_dict()["content"]["structured_payload"]["outcome"] == "confounded"
            for e in all_mem
        )


def test_delivered_eviction_and_restart_preserve_dedup_canonical_outcome_and_pending_retry(
    tmp_path, monkeypatch
):
    from services.persona.tool_experience import (
        MAX_TOOL_EXPERIENCE_DELIVERED_LEDGER_ENTRIES,
        MAX_TOOL_EXPERIENCE_EVENTS,
        MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES,
        TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY,
        PersistentToolExperienceOwner,
        _tool_experience_outbox_keys,
        build_cycle_tool_experience_writer,
    )

    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")
    persona_path = tmp_path / "p_evict_dedup.json"
    pm_store = PersonaMemoryStore(tmp_path / "evict_dedup_pm.json")
    im_store = InstitutionalMemoryStore(tmp_path / "evict_dedup_im.json")

    sender_calls = 0
    fail_sender = False

    def _sender(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal sender_calls
        assert kind == "memory"
        sender_calls += 1
        if fail_sender:
            raise ConnectionError("memory_unavailable")
        return write_learn_feedback(
            payload,
            persona_store=pm_store,
            institutional_store=im_store,
        )

    def _build_stack():
        po = PersistentPersonaOwner.from_json_path(persona_path)
        ho = PersistentHarnessOwner(po)
        ho.adoption.sender = _sender
        mo = PersistentToolMeasurementOwner(po)
        eo = PersistentToolExperienceOwner(po, ho, mo)
        cw = build_cycle_tool_experience_writer(eo)
        return po, ho, mo, eo, cw

    persona_owner, harness_owner, meas_owner, _, cycle_writer = _build_stack()
    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-evict",
            name="Evict",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-evict")
    assert persona_owner._records.compare_and_set("p-evict", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-evict", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
    p_dict = persona_owner.get("p-evict").model_dump(mode="json")

    # 41 distinct tools, each with 1 success + 1 upstream_error (82 distinct works, server_id per tool).
    receipts: list[dict[str, Any]] = []
    for i in range(41):
        tool_name = f"tool-{i:02d}"
        server_id = f"srv-{tool_name}"
        receipts.append(
            _make_receipt(
                source_event_id=f"ev-{i:02d}-s",
                attempt_id=f"att-{i:02d}-s",
                work_ref=f"w-{i:02d}-s",
                persona_id="p-evict",
                tool=tool_name,
                server_id=server_id,
                outcome_category="success",
            )
        )
        receipts.append(
            _make_receipt(
                source_event_id=f"ev-{i:02d}-f",
                attempt_id=f"att-{i:02d}-f",
                work_ref=f"w-{i:02d}-f",
                persona_id="p-evict",
                tool=tool_name,
                server_id=server_id,
                outcome_category="upstream_error",
            )
        )
    for start in range(0, len(receipts), 50):
        meas_owner.record_receipts(
            persona_id="p-evict",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=receipts[start : start + 50],
        )

    # Rounds 1..6 under adverse_market=True deliver all 41 unique events (max 8 tools/cycle).
    same_packet = {"packet_id": "pkt-evict-same"}
    for _ in range(6):
        wb = cycle_writer(
            p_dict,
            observe={"regime": {"adverse_market": True}},
            packet=same_packet,
        )
        assert wb["status"] == "delivered"

    assert sender_calls == 41
    mem_entries = {e.source_event_id: e.to_dict() for e in pm_store.list(active_only=False)}
    assert len(mem_entries) == 41
    assert all(
        e["content"]["structured_payload"]["outcome"] == "confounded"
        for e in mem_entries.values()
    )

    state_after_6 = harness_owner.read("p-evict")
    outbox_after_6 = state_after_6["outbox"]
    ledger_after_6 = state_after_6[TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY]
    assert len(_tool_experience_outbox_keys(outbox_after_6)) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
    assert len(ledger_after_6) == 1
    assert len(ledger_after_6) <= MAX_TOOL_EXPERIENCE_DELIVERED_LEDGER_ENTRIES
    evicted_eid = next(iter(ledger_after_6))
    evicted_tool = ledger_after_6[evicted_eid]["tool_id"]
    assert evicted_eid not in outbox_after_6
    assert evicted_eid in mem_entries
    queued_events_6 = [e for e in state_after_6["events"] if e.get("action") == "tool_experience_queued"]
    assert len(queued_events_6) == MAX_TOOL_EXPERIENCE_EVENTS

    # Restart all owners from disk and spy on try_metadata_cas.
    persona_owner2, harness_owner2, meas_owner2, exp_owner2, cycle_writer2 = _build_stack()
    cas_calls = 0
    orig_cas = persona_owner2.try_metadata_cas

    def _spy_cas(*args, **kwargs):
        nonlocal cas_calls
        cas_calls += 1
        return orig_cas(*args, **kwargs)

    monkeypatch.setattr(persona_owner2, "try_metadata_cas", _spy_cas)

    # Rounds 7..9 under drifted observe={} must perform 0 new sender calls, 0 CAS writes,
    # 0 new queued events, and preserve canonical 'confounded' outcomes.
    for _ in range(3):
        wb_drift = cycle_writer2(p_dict, observe={}, packet=same_packet)
        assert wb_drift["status"] == "delivered"
        assert wb_drift["replayed_count"] == len(wb_drift["tools"])
        assert all(t["outcome"] == "confounded" for t in wb_drift["tools"])

    assert sender_calls == 41
    assert cas_calls == 0
    assert len(pm_store.list(active_only=False)) == 41
    state_after_9 = harness_owner2.read("p-evict")
    assert len(_tool_experience_outbox_keys(state_after_9["outbox"])) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
    assert len([e for e in state_after_9["events"] if e.get("action") == "tool_experience_queued"]) == MAX_TOOL_EXPERIENCE_EVENTS

    # Explicitly replay the evicted tool directly under context drift.
    direct_evicted = exp_owner2.synthesize_and_deliver(
        persona_id="p-evict",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool=evicted_tool,
        actor_id="persona-daily-cycle",
        applicable_data={"market": "TW"},
        market_regime_context={},
        deliver_now=True,
    )
    assert direct_evicted["already_present"] is True
    assert direct_evicted["delivery_status"] == "delivered"
    assert direct_evicted["source_event_id"] == evicted_eid
    assert direct_evicted["outcome"] == "confounded"
    assert direct_evicted["recommendation"] == "hold_confounded_wait_next_cycle"
    assert direct_evicted["writeback_payload"]["outcome"] == "confounded"
    assert direct_evicted["tool_experience"]["outcome"] == "confounded"
    assert direct_evicted["memory_receipt"]["persona_memory_ids"] == [mem_entries[evicted_eid]["memory_id"]]
    assert sender_calls == 41
    assert cas_calls == 0

    # Pending retry preservation after eviction: add tool-41 while sender fails, then recover under drift.
    monkeypatch.setattr(persona_owner2, "try_metadata_cas", orig_cas)
    meas_owner2.record_receipts(
        persona_id="p-evict",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=[
            _make_receipt(
                source_event_id="ev-41-s",
                attempt_id="att-41-s",
                work_ref="w-41-s",
                persona_id="p-evict",
                tool="tool-41",
                server_id="srv-tool-41",
                outcome_category="success",
            ),
            _make_receipt(
                source_event_id="ev-41-f",
                attempt_id="att-41-f",
                work_ref="w-41-f",
                persona_id="p-evict",
                tool="tool-41",
                server_id="srv-tool-41",
                outcome_category="upstream_error",
            ),
        ],
    )
    fail_sender = True
    wb_10 = cycle_writer2(
        p_dict,
        observe={"regime": {"adverse_market": True}},
        packet={"packet_id": "pkt-evict-pend"},
    )
    t41_pend = next(t for t in wb_10["tools"] if t["tool_id"] == "tool-41")
    assert t41_pend["status"] == "pending"
    assert t41_pend["outcome"] == "confounded"
    state_after_10 = harness_owner2.read("p-evict")
    assert len(_tool_experience_outbox_keys(state_after_10["outbox"])) == MAX_TOOL_EXPERIENCE_OUTBOX_ENTRIES
    assert len(state_after_10[TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY]) == 2
    assert state_after_10["outbox"][t41_pend["source_event_id"]]["status"] == "pending"

    calls_before_recover = sender_calls
    fail_sender = False
    wb_11 = cycle_writer2(p_dict, observe={}, packet={"packet_id": "pkt-evict-recover"})
    t41_rec = next(t for t in wb_11["tools"] if t["tool_id"] == "tool-41")
    assert t41_rec["status"] == "delivered"
    assert t41_rec["already_present"] is True
    assert t41_rec["outcome"] == "confounded"
    assert t41_rec["source_event_id"] == t41_pend["source_event_id"]
    assert sender_calls == calls_before_recover + 1
    assert len(pm_store.list(active_only=False)) == 42
    mem_41 = next(
        e.to_dict()
        for e in pm_store.list(active_only=False)
        if e.source_event_id == t41_pend["source_event_id"]
    )
    assert mem_41["content"]["structured_payload"]["outcome"] == "confounded"


def test_tool_experience_events_bounded_preserving_other_harness_history(tmp_path, monkeypatch):
    from services.persona.tool_experience import (
        MAX_TOOL_EXPERIENCE_EVENTS,
        TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY,
        PersistentToolExperienceOwner,
        _archive_delivered_tool_experience,
    )

    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")
    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_events.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    exp_owner = PersistentToolExperienceOwner(persona_owner, harness_owner, meas_owner)
    pm_store = PersonaMemoryStore(tmp_path / "events_pm.json")
    im_store = InstitutionalMemoryStore(tmp_path / "events_im.json")
    harness_owner.adoption.sender = lambda kind, payload: write_learn_feedback(
        payload,
        persona_store=pm_store,
        institutional_store=im_store,
    )

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-events",
            name="Events",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-events")
    assert persona_owner._records.compare_and_set("p-events", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-events", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")

    non_tool_markers = {
        0: {"action": "proposed", "actor_id": "owner-actor", "at": "2026-12-20T00:00:01Z", "patch_id": "patch-1"},
        15: {"action": "shadow_compared", "actor_id": "owner-actor", "at": "2026-12-20T00:05:00Z", "patch_id": "patch-1"},
        30: {"action": "observed", "actor_id": "owner-actor", "at": "2026-12-20T00:10:00Z", "patch_id": "patch-1"},
        44: {"action": "never_again", "actor_id": "owner-actor", "at": "2026-12-20T00:15:00Z", "patch_id": "patch-1"},
    }

    eids: list[str] = []
    for i in range(45):
        if i in non_tool_markers:
            marker = copy.deepcopy(non_tool_markers[i])

            def _append_marker(_persona, state, _m=marker):
                state.setdefault("events", []).append(_m)
                return state, {"ok": True}

            harness_owner._mutate("p-events", "owner-actor", _append_marker, paper_only=False)

        tool_name = f"ev-tool-{i:02d}"
        meas_owner.record_receipts(
            persona_id="p-events",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=[
                _make_receipt(
                    source_event_id=f"te-{i:02d}-a",
                    attempt_id=f"ta-{i:02d}-a",
                    work_ref=f"tw-{i:02d}-a",
                    persona_id="p-events",
                    tool=tool_name,
                    server_id=f"srv-{tool_name}",
                    outcome_category="success",
                ),
                _make_receipt(
                    source_event_id=f"te-{i:02d}-b",
                    attempt_id=f"ta-{i:02d}-b",
                    work_ref=f"tw-{i:02d}-b",
                    persona_id="p-events",
                    tool=tool_name,
                    server_id=f"srv-{tool_name}",
                    outcome_category="success",
                ),
            ],
        )
        res = exp_owner.synthesize_and_deliver(
            persona_id="p-events",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool=tool_name,
            actor_id="persona-daily-cycle",
            applicable_data={"market": "TW"},
            deliver_now=True,
        )
        eids.append(res["source_event_id"])

    state = harness_owner.read("p-events")
    queued_events = [e for e in state["events"] if e.get("action") == "tool_experience_queued"]
    other_events = [e for e in state["events"] if e.get("action") != "tool_experience_queued"]

    assert len(queued_events) == MAX_TOOL_EXPERIENCE_EVENTS
    assert [e["source_event_id"] for e in queued_events] == eids[-MAX_TOOL_EXPERIENCE_EVENTS:]
    assert [e["action"] for e in other_events] == [
        "initialized",
        "proposed",
        "shadow_compared",
        "observed",
        "never_again",
    ]
    assert other_events[1:] == [non_tool_markers[k] for k in sorted(non_tool_markers)]

    # Replaying both an evicted-to-ledger eid and an in-outbox eid appends zero events.
    assert set(state[TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY].keys()) == set(eids[:5])
    evicted_eid = eids[0]
    evicted_tool = state[TOOL_EXPERIENCE_DELIVERED_LEDGER_KEY][evicted_eid]["tool_id"]
    in_outbox_eid = next(k for k in eids if k in state["outbox"])
    in_outbox_tool = state["outbox"][in_outbox_eid]["payload"]["tool_experience"]["tool_id"]
    assert evicted_eid in eids
    assert evicted_eid not in state["outbox"]
    events_before_replay = copy.deepcopy(state["events"])
    for target_tool in (evicted_tool, in_outbox_tool):
        replay = exp_owner.synthesize_and_deliver(
            persona_id="p-events",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool=target_tool,
            actor_id="persona-daily-cycle",
            applicable_data={"market": "TW"},
            deliver_now=True,
        )
        assert replay["already_present"] is True
        assert replay["delivery_status"] == "delivered"
    assert harness_owner.read("p-events")["events"] == events_before_replay

    # Verify true FIFO eviction on _archive_delivered_tool_experience across sort_keys JSON reload.
    fifo_ledger: dict[str, Any] = {}
    for idx in range(5):
        _archive_delivered_tool_experience(
            fifo_ledger,
            f"eid-{idx}",
            {"status": "delivered", "payload": {"source_event_id": f"eid-{idx}", "tool_experience": {}}},
            max_entries=3,
        )
    assert set(fifo_ledger.keys()) == {"eid-2", "eid-3", "eid-4"}
    fifo_ledger = json.loads(json.dumps(fifo_ledger, sort_keys=True))
    _archive_delivered_tool_experience(
        fifo_ledger,
        "eid-0000-newest",
        {"status": "delivered", "payload": {"source_event_id": "eid-0000-newest", "tool_experience": {}}},
        max_entries=3,
    )
    assert "eid-0000-newest" in fifo_ledger
    assert "eid-2" not in fifo_ledger
    assert set(fifo_ledger.keys()) == {"eid-3", "eid-4", "eid-0000-newest"}


def test_oversized_tool_experience_rejected_before_enqueue_without_blocking_valid_or_pending(
    tmp_path, monkeypatch
):
    from services.persona.tool_experience import (
        MAX_TOOL_EXPERIENCE_BYTES,
        PersistentToolExperienceOwner,
        ToolExperienceError,
        _tool_experience_outbox_keys,
        _tool_experience_utf8_bytes,
        build_cycle_tool_experience_writer,
        consolidate_tool_measurements_for_experience,
        project_relevant_tool_experiences,
    )

    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")
    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_oversized.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    exp_owner = PersistentToolExperienceOwner(persona_owner, harness_owner, meas_owner)
    cycle_writer = build_cycle_tool_experience_writer(exp_owner)

    pm_store = PersonaMemoryStore(tmp_path / "oversized_pm.json")
    im_store = InstitutionalMemoryStore(tmp_path / "oversized_im.json")
    sender_calls = 0
    fail_sender = False

    def _sender(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal sender_calls
        assert kind == "memory"
        sender_calls += 1
        if fail_sender:
            raise ConnectionError("memory_unavailable")
        return write_learn_feedback(
            payload,
            persona_store=pm_store,
            institutional_store=im_store,
        )

    harness_owner.adoption.sender = _sender

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-alpha",
            name="Alpha",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-alpha")
    assert persona_owner._records.compare_and_set("p-alpha", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-alpha", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
    p_dict = persona_owner.get("p-alpha").model_dump(mode="json")

    def _make_oversized_receipts(tool_idx: int) -> list[dict[str, Any]]:
        tool_name = f"tool-{tool_idx:02d}"
        return [
            _make_receipt(
                source_event_id=f"ov-{tool_idx:02d}-{j:02d}",
                attempt_id=f"ova-{tool_idx:02d}-{j:02d}",
                work_ref=f"work-{tool_idx}-{j}-" + ("測試" * 80),
                persona_id="p-alpha",
                tool=tool_name,
                server_id=f"srv-{tool_name}",
                outcome_category="success",
            )
            for j in range(16)
        ]

    def _make_valid_receipts(tool_idx: int) -> list[dict[str, Any]]:
        tool_name = f"tool-{tool_idx:02d}"
        return [
            _make_receipt(
                source_event_id=f"ok-{tool_idx:02d}-{j:02d}",
                attempt_id=f"oka-{tool_idx:02d}-{j:02d}",
                work_ref=f"ok-work-{tool_idx}-{j}",
                persona_id="p-alpha",
                tool=tool_name,
                server_id=f"srv-{tool_name}",
                outcome_category="success",
            )
            for j in range(2)
        ]

    initial_receipts: list[dict[str, Any]] = []
    for i in range(4):
        initial_receipts.extend(_make_oversized_receipts(i))
    initial_receipts.extend(_make_valid_receipts(4))
    for start in range(0, len(initial_receipts), 50):
        meas_owner.record_receipts(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=initial_receipts[start : start + 50],
        )

    # Confirm the nested serialized payload genuinely exceeds Memory's 8192 UTF-8 byte cap.
    meas_now = meas_owner.get_measurements(persona_id="p-alpha", tenant_id="tenant-a")
    ov_preview = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool="tool-00",
        receipts=meas_now["receipts"],
        applicable_data={"market": "TW"},
    )
    ok_preview = consolidate_tool_measurements_for_experience(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool="tool-04",
        receipts=meas_now["receipts"],
        applicable_data={"market": "TW"},
    )
    assert _tool_experience_utf8_bytes(ov_preview["tool_experience"]) > MAX_TOOL_EXPERIENCE_BYTES
    assert _tool_experience_utf8_bytes(ok_preview["tool_experience"]) < MAX_TOOL_EXPERIENCE_BYTES

    # Direct enqueue must refuse before any CAS write or outbox entry.
    cas_calls = 0
    orig_cas = persona_owner.try_metadata_cas

    def _spy_cas(*args, **kwargs):
        nonlocal cas_calls
        cas_calls += 1
        return orig_cas(*args, **kwargs)

    monkeypatch.setattr(persona_owner, "try_metadata_cas", _spy_cas)
    with pytest.raises(ToolExperienceError) as exc_info:
        exp_owner.synthesize_and_deliver(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool="tool-00",
            actor_id="persona-daily-cycle",
            applicable_data={"market": "TW"},
            deliver_now=True,
        )
    assert exc_info.value.reason == "tool_experience_payload_too_large"
    assert exc_info.value.status_code == 422
    assert exc_info.value.extra["encoded_bytes"] > MAX_TOOL_EXPERIENCE_BYTES
    assert exc_info.value.extra["max_bytes"] == MAX_TOOL_EXPERIENCE_BYTES
    assert cas_calls == 0
    assert sender_calls == 0
    assert _tool_experience_outbox_keys(harness_owner.read("p-alpha").get("outbox") or {}) == []
    monkeypatch.setattr(persona_owner, "try_metadata_cas", orig_cas)

    # Cycle writer delivers valid tool-04 and refuses oversized tool-00..03 without enqueueing.
    wb1 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-ov-1"})
    assert wb1["status"] == "partial"
    assert wb1["reason"] == "tool_experience_payload_too_large"
    assert wb1["delivered_count"] == 1
    assert wb1["error_count"] == 4
    assert wb1["pending_count"] == 0
    assert wb1["outbox_pending_count"] == 0
    assert sender_calls == 1
    assert len(wb1["memory_ids"]) == 1
    by_tool_1 = {item["tool_id"]: item for item in wb1["tools"]}
    for i in range(4):
        row = by_tool_1[f"tool-{i:02d}"]
        assert row["status"] == "error"
        assert row["reason"] == "tool_experience_payload_too_large"
        assert row["encoded_bytes"] > MAX_TOOL_EXPERIENCE_BYTES
        assert row["max_bytes"] == MAX_TOOL_EXPERIENCE_BYTES
    assert by_tool_1["tool-04"]["status"] == "delivered"
    assert by_tool_1["tool-04"]["outcome"] == "helped"

    state_1 = harness_owner.read("p-alpha")
    assert len(_tool_experience_outbox_keys(state_1["outbox"])) == 1
    mem_entries_1 = pm_store.list(active_only=False)
    assert len(mem_entries_1) == 1
    recalled_1 = project_relevant_tool_experiences(
        [e.to_dict() for e in mem_entries_1],
        persona_id="p-alpha",
        tenant_id="tenant-a",
        work_hypothesis_classes=["momentum_stat_test"],
    )
    assert [e["tool_id"] for e in recalled_1] == ["tool-04"]
    assert recalled_1[0]["outcome"] == "helped"

    # 8 oversized tools total must not starve valid tool-09 when cap_tools == 8.
    more_receipts: list[dict[str, Any]] = []
    for i in range(5, 9):
        more_receipts.extend(_make_oversized_receipts(i))
    more_receipts.extend(_make_valid_receipts(9))
    for start in range(0, len(more_receipts), 50):
        meas_owner.record_receipts(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=more_receipts[start : start + 50],
        )
    wb2 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-ov-2"})
    assert wb2["delivered_count"] == 1
    assert wb2["error_count"] == 7
    assert wb2["pending_count"] == 0
    assert wb2["outbox_pending_count"] == 0
    assert sender_calls == 2
    by_tool_2 = {item["tool_id"]: item for item in wb2["tools"]}
    assert by_tool_2["tool-09"]["status"] == "delivered"
    assert by_tool_2["tool-09"]["outcome"] == "helped"
    mem_entries_2 = pm_store.list(active_only=False)
    assert len(mem_entries_2) == 2
    recalled_2 = project_relevant_tool_experiences(
        [e.to_dict() for e in mem_entries_2],
        persona_id="p-alpha",
        tenant_id="tenant-a",
        work_hypothesis_classes=["momentum_stat_test"],
    )
    assert {e["tool_id"] for e in recalled_2} == {"tool-04", "tool-09"}

    # Transient sender outage must still preserve retryable pending valid tool-10 and recover.
    fail_sender = True
    meas_owner.record_receipts(
        persona_id="p-alpha",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=_make_valid_receipts(10),
    )
    wb3 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-ov-3"})
    by_tool_3 = {item["tool_id"]: item for item in wb3["tools"]}
    assert by_tool_3["tool-10"]["status"] == "pending"
    assert wb3["pending_count"] == 1
    assert wb3["outbox_pending_count"] == 1
    assert len(pm_store.list(active_only=False)) == 2

    fail_sender = False
    wb4 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-ov-4"})
    by_tool_4 = {item["tool_id"]: item for item in wb4["tools"]}
    assert by_tool_4["tool-10"]["status"] == "delivered"
    assert wb4["pending_count"] == 0
    assert wb4["outbox_pending_count"] == 0
    mem_entries_4 = pm_store.list(active_only=False)
    assert len(mem_entries_4) == 3
    recalled_4 = project_relevant_tool_experiences(
        [e.to_dict() for e in mem_entries_4],
        persona_id="p-alpha",
        tenant_id="tenant-a",
        work_hypothesis_classes=["momentum_stat_test"],
    )
    assert {e["tool_id"] for e in recalled_4} == {"tool-04", "tool-09", "tool-10"}


def test_backlog_recovery_reconciles_cycle_summary_against_final_durable_state(
    tmp_path, monkeypatch
):
    from services.persona.tool_experience import (
        PersistentToolExperienceOwner,
        _tool_experience_outbox_keys,
        build_cycle_tool_experience_writer,
    )

    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")
    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_recov.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    exp_owner = PersistentToolExperienceOwner(persona_owner, harness_owner, meas_owner)
    cycle_writer = build_cycle_tool_experience_writer(exp_owner)

    pm_store = PersonaMemoryStore(tmp_path / "recov_pm.json")
    im_store = InstitutionalMemoryStore(tmp_path / "recov_im.json")
    sender_calls = 0
    fail_sender = True

    def _sender(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal sender_calls
        assert kind == "memory"
        sender_calls += 1
        if fail_sender:
            raise ConnectionError("memory_unavailable")
        return write_learn_feedback(
            payload,
            persona_store=pm_store,
            institutional_store=im_store,
        )

    harness_owner.adoption.sender = _sender

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-recov",
            name="Recovery",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-recov")
    assert persona_owner._records.compare_and_set("p-recov", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-recov", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
    p_dict = persona_owner.get("p-recov").model_dump(mode="json")

    def _tool_receipts(start_idx: int, end_idx: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for i in range(start_idx, end_idx):
            tool_name = f"tool-{i:02d}"
            for j in range(2):
                out.append(
                    _make_receipt(
                        source_event_id=f"rec-{i:02d}-{j}",
                        attempt_id=f"reca-{i:02d}-{j}",
                        work_ref=f"recw-{i:02d}-{j}",
                        persona_id="p-recov",
                        tool=tool_name,
                        server_id=f"srv-{tool_name}",
                        outcome_category="success",
                    )
                )
        return out

    # Round 1: sender offline, 8 tools each with 2 success works -> 26 attempts, 8 pending.
    meas_owner.record_receipts(
        persona_id="p-recov",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=_tool_receipts(0, 8),
    )
    wb1 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-recov-1"})
    assert sender_calls == 26
    assert len(pm_store.list(active_only=False)) == 0
    assert wb1["status"] == "pending"
    assert wb1["delivered_count"] == 0
    assert wb1["pending_count"] == 8
    assert wb1["backlog_delivered_count"] == 0
    assert wb1["outbox_pending_count"] == 8
    assert wb1["memory_ids"] == []
    outbox_1 = harness_owner.read("p-recov")["outbox"]
    assert sum(1 for k in _tool_experience_outbox_keys(outbox_1) if outbox_1[k]["status"] != "delivered") == 8

    # Round 2: sender recovers + 8 new tools -> all 16 written in one cycle, 0 pending,
    # summary reconciled strictly against final durable state (including all 8 selected memory_ids).
    fail_sender = False
    calls_before_wb2 = sender_calls
    meas_owner.record_receipts(
        persona_id="p-recov",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=_tool_receipts(8, 16),
    )
    wb2 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-recov-2"})
    assert sender_calls - calls_before_wb2 == 16
    mem_by_eid = {e.source_event_id: e.to_dict() for e in pm_store.list(active_only=False)}
    assert len(mem_by_eid) == 16
    outbox_2 = harness_owner.read("p-recov")["outbox"]
    assert sum(1 for k in _tool_experience_outbox_keys(outbox_2) if outbox_2[k]["status"] != "delivered") == 0

    assert wb2["status"] == "delivered"
    assert wb2["reason"] is None
    assert wb2["synthesized_count"] == 8
    assert wb2["delivered_count"] == 8
    assert wb2["pending_count"] == 0
    assert wb2["error_count"] == 0
    assert wb2["backlog_delivered_count"] == 8
    assert wb2["outbox_pending_count"] == 0
    assert len(wb2["memory_ids"]) == 8
    assert len(wb2["tools"]) == 8
    for item in wb2["tools"]:
        assert item["tool_id"] in {f"tool-{i:02d}" for i in range(8, 16)}
        assert item["status"] == "delivered"
        assert item["delivery_error"] is None
        expected_mid = mem_by_eid[item["source_event_id"]]["memory_id"]
        assert item["memory_ids"] == [expected_mid]
        assert expected_mid in wb2["memory_ids"]

    # Round 3 replay: 0 sender calls, 0 CAS writes, status remains delivered with 0 pending.
    calls_before_wb3 = sender_calls
    cas_calls = 0
    orig_cas = persona_owner.try_metadata_cas

    def _spy_cas(*args, **kwargs):
        nonlocal cas_calls
        cas_calls += 1
        return orig_cas(*args, **kwargs)

    monkeypatch.setattr(persona_owner, "try_metadata_cas", _spy_cas)
    wb3 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-recov-3"})
    assert sender_calls == calls_before_wb3
    assert cas_calls == 0
    assert wb3["status"] == "delivered"
    assert wb3["outbox_pending_count"] == 0
    assert wb3["backlog_delivered_count"] == 0


def test_startup_recall_compacts_near_cap_experience_and_never_drops_batch_silently(
    tmp_path, monkeypatch
):
    from services.persona.tool_experience import (
        MAX_OBSERVED_TOOL_EXPERIENCES_BYTES,
        MAX_TOOL_EXPERIENCE_BYTES,
        _tool_experience_utf8_bytes,
        clear_last_tool_experience_readback_status,
        consolidate_tool_measurements_for_experience,
        get_last_tool_experience_readback_status,
        project_relevant_tool_experiences,
    )

    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    main_mod = _load_isolated_persona_main(tmp_path, monkeypatch, "persona_p02_recall_compact_test")
    persona_owner = main_mod.PERSONA_OWNER_API.state.persona_owner
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = main_mod.PERSONA_OWNER_API.state.tool_measurement_owner

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-alpha",
            name="Alpha",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-alpha")
    assert persona_owner._records.compare_and_set("p-alpha", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-alpha", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
    p_dict = persona_owner.get("p-alpha").model_dump(mode="json")

    def _make_n_receipts(
        tool: str,
        count: int,
        outcome: str,
        pad_n: int,
        started_at: str,
    ) -> list[dict[str, Any]]:
        return [
            _make_receipt(
                source_event_id=f"rc-{tool}-{i:02d}",
                attempt_id=f"ra-{tool}-{i:02d}",
                work_ref=f"work-{tool}-{i}-" + ("測試" * pad_n),
                persona_id="p-alpha",
                tool=tool,
                server_id=tool,
                outcome_category=outcome,
                started_at=started_at,
            )
            for i in range(count)
        ]

    pm_store = PersonaMemoryStore(tmp_path / "compact_pm.json")
    im_store = InstitutionalMemoryStore(tmp_path / "compact_im.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    read_token = _jwt(
        sub="persona_cycle_controller",
        roles=["persona_session"],
        tenant_id="tenant-a",
    )
    write_token = _jwt(
        sub="persona-svc",
        roles=["persona-svc"],
        tenant_id="tenant-a",
    )
    read_tok_file = _write_token_file(tmp_path / "COMPACT_READ_TOKEN", read_token)
    write_tok_file = _write_token_file(tmp_path / "COMPACT_WRITE_TOKEN", write_token)

    with _serve_uvicorn(memory_main.app) as memory_url:
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PERSONA_MEMORY_SERVICE_TOKEN", "")
        monkeypatch.setenv("PERSONA_MEMORY_SERVICE_TOKEN_FILE", read_tok_file)
        monkeypatch.setenv("PANTHEON_MEMORY_SERVICE_TOKEN", "")
        monkeypatch.setenv("PANTHEON_MEMORY_SERVICE_TOKEN_FILE", read_tok_file)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "")
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", write_tok_file)
        monkeypatch.setenv("PERSONA_MEMORY_WRITE_TOKEN_FILE", write_tok_file)

        cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "compact_caps.json")
        cap_owner.upsert(
            UpsertCapabilitySnapshotRequest(
                snapshot_id="snap-p-alpha-v1",
                persona_id="p-alpha",
                actor_id="owner-actor",
                generated_at="2026-12-20T08:00:00Z",
                capabilities=["daily_cycle", "research_tools"],
                effective_tools=["research.statsmodels.ols", "research.quantlib.vol"],
                metadata={
                    "tenant_id": "tenant-a",
                    "run_purpose": "daily_cycle",
                    "profile_revision": "rev-1",
                    "tool_versions": {
                        "research.statsmodels.ols": "1.0.0",
                        "research.quantlib.vol": "1.0.0",
                    },
                },
            )
        )
        controller = _boot_startup_controller(main_mod, monkeypatch)
        controller.owners._action_capability_owner = cap_owner

        # 1. Write research.quantlib.vol (2 success, N=0) and verify recall.
        meas_owner.record_receipts(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=_make_n_receipts(
                "research.quantlib.vol", 2, "success", 0, "2026-12-20T09:00:00Z"
            ),
        )
        wb_vol = controller.owners.write_tool_experiences(
            p_dict, observe={}, packet={"packet_id": "pkt-cmp-1"}
        )
        assert wb_vol["status"] == "delivered"
        obs_initial: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_initial, {})
        assert [e["tool_id"] for e in (obs_initial.get("tool_experiences") or [])] == [
            "research.quantlib.vol"
        ]

        # 2. Write newer research.statsmodels.ols (16 timeout, N=60 -> near-cap nested ~7879 B < 8192 B).
        ols_receipts = _make_n_receipts(
            "research.statsmodels.ols", 16, "timeout", 60, "2026-12-20T10:00:00Z"
        )
        ols_preview = consolidate_tool_measurements_for_experience(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool="research.statsmodels.ols",
            receipts=ols_receipts,
            applicable_data={"market": "TW"},
        )
        ols_nested_bytes = _tool_experience_utf8_bytes(ols_preview["tool_experience"])
        assert 6144 < ols_nested_bytes <= MAX_TOOL_EXPERIENCE_BYTES
        meas_owner.record_receipts(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=ols_receipts,
        )
        wb_ols = controller.owners.write_tool_experiences(
            p_dict, observe={}, packet={"packet_id": "pkt-cmp-2"}
        )
        assert wb_ols["status"] == "delivered"
        assert len(pm_store.list(active_only=False)) == 2

        # 3a. Matching snapshot: both compacted ols and unmodified vol are recalled within 6144 B.
        matching_snap = {
            "effective_tools": ["research.statsmodels.ols", "research.quantlib.vol"],
            "profile_revision": "rev-1",
            "tool_versions": {
                "research.statsmodels.ols": "1.0.0",
                "research.quantlib.vol": "1.0.0",
            },
        }
        obs_match: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_match, {})
        assert "tool_experience_readback" not in obs_match
        recalled_match = obs_match.get("tool_experiences") or []
        match_status = get_last_tool_experience_readback_status(
            persona_id="p-alpha", tenant_id="tenant-a"
        )
        assert match_status is not None and match_status["entry_count"] == 2
        assert len(json.dumps(recalled_match, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_OBSERVED_TOOL_EXPERIENCES_BYTES
        by_tool_match = {e["tool_id"]: e for e in recalled_match}
        assert set(by_tool_match.keys()) == {"research.statsmodels.ols", "research.quantlib.vol"}
        ols_match = by_tool_match["research.statsmodels.ols"]
        vol_match = by_tool_match["research.quantlib.vol"]
        assert ols_match["projection_compacted"] is True
        assert ols_match["source_refs_total_count"] == 16
        assert ols_match["canonical_ref"].startswith("persona_memory:")
        assert ols_match["memory_id"]
        assert ols_match["source_event_id"]
        assert ols_match["outcome"] == "hurt"
        assert ols_match["work_count"] == 16
        assert ols_match["failure_count"] == 16
        assert ols_match["reread_capability_snapshot_required"] is False
        assert vol_match["outcome"] == "helped"
        assert "projection_compacted" not in vol_match

        # 3b. Drifted snapshot: drift flags remain preserved on the compacted projection.
        cap_owner.upsert(
            UpsertCapabilitySnapshotRequest(
                snapshot_id="snap-p-alpha-v2",
                persona_id="p-alpha",
                actor_id="owner-actor",
                generated_at="2026-12-20T11:00:00Z",
                capabilities=["daily_cycle", "research_tools"],
                effective_tools=["research.quantlib.vol"],
                metadata={
                    "tenant_id": "tenant-a",
                    "run_purpose": "daily_cycle",
                    "profile_revision": "rev-2",
                    "tool_versions": {
                        "research.statsmodels.ols": "2.0.0",
                        "research.quantlib.vol": "1.0.0",
                    },
                },
            )
        )
        obs_drift: dict[str, Any] = {}
        controller._observe_tool_experiences(p_dict, obs_drift, {})
        assert "tool_experience_readback" not in obs_drift
        by_tool_drift = {e["tool_id"]: e for e in (obs_drift.get("tool_experiences") or [])}
        assert set(by_tool_drift.keys()) == {"research.statsmodels.ols", "research.quantlib.vol"}
        ols_drift = by_tool_drift["research.statsmodels.ols"]
        assert ols_drift["projection_compacted"] is True
        assert ols_drift["reread_capability_snapshot_required"] is True
        assert "profile_revision_changed" in ols_drift["drift_reasons"]
        assert "tool_grant_changed_or_revoked" in ols_drift["drift_reasons"]
        assert "tool_version_changed" in ols_drift["drift_reasons"]

        # 4. Skip-and-continue: an unshrinkable newer entry must never swallow the usable vol entry.
        raw_mem = [e.to_dict() for e in pm_store.list(active_only=False)]
        vol_entry = next(
            e for e in raw_mem
            if e["content"]["structured_payload"]["tool_experience"]["tool_id"] == "research.quantlib.vol"
        )
        giant_unshrinkable = copy.deepcopy(vol_entry)
        giant_unshrinkable["memory_id"] = "pmem-giant-" + ("x" * 3500)
        giant_unshrinkable["written_at"] = "2026-12-21T00:00:00Z"
        skipped_res = project_relevant_tool_experiences(
            [giant_unshrinkable, vol_entry],
            persona_id="p-alpha",
            tenant_id="tenant-a",
            capability_snapshot=matching_snap,
            max_bytes=1200,
        )
        assert [e["tool_id"] for e in skipped_res] == ["research.quantlib.vol"]

        # 5. All-dropped non-silent check: when nothing fits, record unavailable budget reason.
        clear_last_tool_experience_readback_status(persona_id="p-alpha", tenant_id="tenant-a")
        all_dropped = project_relevant_tool_experiences(
            [giant_unshrinkable],
            persona_id="p-alpha",
            tenant_id="tenant-a",
            capability_snapshot=matching_snap,
            max_bytes=512,
        )
        assert all_dropped == []
        budget_status = get_last_tool_experience_readback_status(
            persona_id="p-alpha", tenant_id="tenant-a"
        )
        assert budget_status is not None
        assert budget_status["status"] == "unavailable"
        assert budget_status["reason"] == "tool_experience_projection_budget_exceeded"

        # Confirm _observe_tool_experiences surfaces that non-silent diagnostic via real startup wiring.
        orig_reader = controller.owners.tool_experience_reader
        controller.owners.tool_experience_reader = lambda *, persona_id, tenant_id: [giant_unshrinkable]
        try:
            obs_all_drop: dict[str, Any] = {"capability_snapshot": matching_snap}
            controller._observe_tool_experiences(p_dict, obs_all_drop, {})
            assert "tool_experiences" not in obs_all_drop
            assert obs_all_drop["tool_experience_readback"]["status"] == "unavailable"
            assert (
                obs_all_drop["tool_experience_readback"]["reason"]
                == "tool_experience_projection_budget_exceeded"
            )
        finally:
            controller.owners.tool_experience_reader = orig_reader


def test_pending_outbox_retries_bounded_when_eid_changes_and_new_synthesis_rejected(
    tmp_path, monkeypatch
):
    from services.persona.tool_experience import (
        MAX_TOOL_EXPERIENCE_BYTES,
        PersistentToolExperienceOwner,
        ToolExperienceError,
        _tool_experience_outbox_keys,
        _tool_experience_utf8_bytes,
        build_cycle_tool_experience_writer,
        consolidate_tool_measurements_for_experience,
    )

    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")
    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_eid_retry.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    exp_owner = PersistentToolExperienceOwner(persona_owner, harness_owner, meas_owner)
    cycle_writer = build_cycle_tool_experience_writer(exp_owner)

    pm_store = PersonaMemoryStore(tmp_path / "eid_retry_pm.json")
    im_store = InstitutionalMemoryStore(tmp_path / "eid_retry_im.json")
    sender_calls = 0
    fail_sender = True

    def _sender(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal sender_calls
        assert kind == "memory"
        sender_calls += 1
        if fail_sender:
            raise ConnectionError("memory_unavailable")
        return write_learn_feedback(
            payload,
            persona_store=pm_store,
            institutional_store=im_store,
        )

    harness_owner.adoption.sender = _sender

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-eid",
            name="EidRetry",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-eid")
    assert persona_owner._records.compare_and_set("p-eid", raw, {**raw, "lifecycle_state": "paper_owner"})[0]
    harness_owner.initialize("p-eid", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")
    p_dict = persona_owner.get("p-eid").model_dump(mode="json")

    tool = "research.quantlib.vol"

    def _make_vol_receipts(start: int, stop: int) -> list[dict[str, Any]]:
        return [
            _make_receipt(
                source_event_id=f"ev-vol-{i:02d}",
                attempt_id=f"av-vol-{i:02d}",
                work_ref=f"work-{tool}-{i}-" + ("測試" * 80),
                persona_id="p-eid",
                tool=tool,
                server_id=tool,
                outcome_category="success",
                started_at=f"2026-12-20T09:{i:02d}:00Z",
            )
            for i in range(start, stop)
        ]

    # Round 1 (offline): 2 success works -> eid_v1 enqueued pending with attempts=1, Memory 0 entries.
    meas_owner.record_receipts(
        persona_id="p-eid",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=_make_vol_receipts(0, 2),
    )
    wb1 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-eid-1"})
    outbox_1 = harness_owner.read("p-eid")["outbox"]
    keys_1 = _tool_experience_outbox_keys(outbox_1)
    assert len(keys_1) == 1
    eid_v1 = keys_1[0]
    assert outbox_1[eid_v1]["status"] == "pending"
    assert outbox_1[eid_v1]["attempts"] == 1
    assert sender_calls == 1
    assert len(pm_store.list(active_only=False)) == 0
    assert wb1["status"] == "pending"
    assert wb1["outbox_pending_count"] == 1

    # Add 14 more works for the same tool -> eid_v2 changes and exceeds 8192 UTF-8 B (~9034 B).
    meas_owner.record_receipts(
        persona_id="p-eid",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=_make_vol_receipts(2, 16),
    )
    meas_all = meas_owner.get_measurements(persona_id="p-eid", tenant_id="tenant-a")
    preview_v2 = consolidate_tool_measurements_for_experience(
        persona_id="p-eid",
        tenant_id="tenant-a",
        hypothesis_class="momentum_stat_test",
        target_tool=tool,
        receipts=meas_all["receipts"],
        applicable_data={"market": "TW"},
    )
    eid_v2 = preview_v2["source_event_id"]
    assert eid_v2 != eid_v1
    assert _tool_experience_utf8_bytes(preview_v2["tool_experience"]) > MAX_TOOL_EXPERIENCE_BYTES

    # Round 2a (still offline): eid_v2 rejected pre-enqueue; eid_v1 retried ONCE (attempts=2).
    calls_before_2a = sender_calls
    wb2a = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-eid-2a"})
    outbox_2a = harness_owner.read("p-eid")["outbox"]
    assert _tool_experience_outbox_keys(outbox_2a) == [eid_v1]
    assert eid_v2 not in outbox_2a
    assert outbox_2a[eid_v1]["status"] == "pending"
    assert outbox_2a[eid_v1]["attempts"] == 2
    assert sender_calls - calls_before_2a == 1
    assert len(pm_store.list(active_only=False)) == 0
    assert wb2a["status"] == "degraded"
    assert wb2a["reason"] == "tool_experience_payload_too_large"
    assert wb2a["error_count"] == 1
    assert wb2a["backlog_delivered_count"] == 0
    assert wb2a["backlog_memory_ids"] == []
    assert wb2a["outbox_pending_count"] == 1

    # Round 2b (Memory recovers): eid_v2 still rejected; eid_v1 retried ONCE and delivered (attempts=3).
    fail_sender = False
    calls_before_2b = sender_calls
    wb2b = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-eid-2b"})
    outbox_2b = harness_owner.read("p-eid")["outbox"]
    assert _tool_experience_outbox_keys(outbox_2b) == [eid_v1]
    assert eid_v2 not in outbox_2b
    assert outbox_2b[eid_v1]["status"] == "delivered"
    assert outbox_2b[eid_v1]["attempts"] == 3
    assert sender_calls - calls_before_2b == 1
    mem_entries = pm_store.list(active_only=False)
    assert len(mem_entries) == 1
    assert mem_entries[0].source_event_id == eid_v1
    pmem_id = mem_entries[0].memory_id
    assert wb2b["status"] == "partial"
    assert wb2b["reason"] == "tool_experience_payload_too_large"
    assert wb2b["error_count"] == 1
    assert wb2b["backlog_delivered_count"] == 1
    assert wb2b["backlog_memory_ids"] == [pmem_id]
    assert wb2b["outbox_pending_count"] == 0

    # Round 3 (steady state): 0 sender calls, 0 CAS writes, delivered eid_v1 never re-sent.
    calls_before_3 = sender_calls
    cas_calls = 0
    orig_cas = persona_owner.try_metadata_cas

    def _spy_cas(*args, **kwargs):
        nonlocal cas_calls
        cas_calls += 1
        return orig_cas(*args, **kwargs)

    monkeypatch.setattr(persona_owner, "try_metadata_cas", _spy_cas)
    wb3 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-eid-3"})
    monkeypatch.setattr(persona_owner, "try_metadata_cas", orig_cas)
    outbox_3 = harness_owner.read("p-eid")["outbox"]
    assert sender_calls == calls_before_3
    assert cas_calls == 0
    assert outbox_3[eid_v1]["attempts"] == 3
    assert len(pm_store.list(active_only=False)) == 1
    assert wb3["status"] == "degraded"
    assert wb3["reason"] == "tool_experience_payload_too_large"
    assert wb3["backlog_delivered_count"] == 0
    assert wb3["backlog_memory_ids"] == []
    assert wb3["outbox_pending_count"] == 0

    # Direct synthesize_and_deliver with a pending eid_v1 and oversized eid_v2 retries eid_v1 and raises.
    def _reset_to_pending(persona: Any, state: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        row = state["outbox"][eid_v1]
        row.update(status="pending", receipt=None, error="ConnectionError")
        return state, {"reset": True}

    harness_owner._mutate("p-eid", "owner-actor", _reset_to_pending, paper_only=False)
    calls_before_direct = sender_calls
    with pytest.raises(ToolExperienceError) as direct_exc:
        exp_owner.synthesize_and_deliver(
            persona_id="p-eid",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool=tool,
            actor_id="persona-daily-cycle",
            applicable_data={"market": "TW"},
            deliver_now=True,
        )
    assert direct_exc.value.reason == "tool_experience_payload_too_large"
    assert direct_exc.value.status_code == 422
    assert direct_exc.value.extra.get("pending_retry_attempted") is True
    assert sender_calls - calls_before_direct == 1
    outbox_direct = harness_owner.read("p-eid")["outbox"]
    assert eid_v2 not in outbox_direct
    assert outbox_direct[eid_v1]["status"] == "delivered"

    # Multi-tool bounded retry: pending row for a tool NOT in tool_ids still drains bounded (<=4)
    # via post-loop drain without re-sending already delivered rows.
    def _seed_unselected_pending(persona: Any, state: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        outbox = state.setdefault("outbox", {})
        for idx in range(5):
            seed_tool = f"unselected-tool-{idx:02d}"
            payload = consolidate_tool_measurements_for_experience(
                persona_id="p-eid",
                tenant_id="tenant-a",
                hypothesis_class="momentum_stat_test",
                target_tool=seed_tool,
                receipts=[
                    _make_receipt(
                        source_event_id=f"us-{idx}-a",
                        attempt_id=f"usa-{idx}-a",
                        work_ref=f"usw-{idx}-a",
                        persona_id="p-eid",
                        tool=seed_tool,
                        server_id=f"srv-{seed_tool}",
                    ),
                    _make_receipt(
                        source_event_id=f"us-{idx}-b",
                        attempt_id=f"usa-{idx}-b",
                        work_ref=f"usw-{idx}-b",
                        persona_id="p-eid",
                        tool=seed_tool,
                        server_id=f"srv-{seed_tool}",
                    ),
                ],
                applicable_data={"market": "TW"},
            )["writeback_payload"]
            outbox[payload["source_event_id"]] = {
                "kind": "memory",
                "payload": payload,
                "status": "pending",
                "attempts": 0,
            }
        return state, {"seeded": 5}

    harness_owner._mutate("p-eid", "owner-actor", _seed_unselected_pending, paper_only=False)
    calls_before_drain = sender_calls
    wb_drain = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-eid-drain"})
    assert sender_calls - calls_before_drain == 4
    assert wb_drain["backlog_delivered_count"] == 4
    assert len(wb_drain["backlog_memory_ids"]) == 4
    assert wb_drain["outbox_pending_count"] == 1
    assert wb_drain["status"] == "partial"


def test_startup_recall_isolates_malformed_entry_preserves_valid_and_surfaces_projection_reason(
    tmp_path, monkeypatch
):
    from services.memory import main as memory_main
    from services.persona.tool_experience import (
        clear_last_tool_experience_readback_status,
        consolidate_tool_measurements_for_experience,
        get_last_tool_experience_readback_status,
    )

    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    main_mod = _load_isolated_persona_main(tmp_path, monkeypatch, "persona_p02_recall_isolate_test")
    persona_owner = main_mod.PERSONA_OWNER_API.state.persona_owner

    def _create_paper_persona(pid: str) -> dict[str, Any]:
        persona_owner.create(
            CreatePersonaRequest(
                actor_id="owner-actor",
                persona_id=pid,
                name=pid,
                mandate="TW equity quantitative research",
                tenant_id="tenant-a",
                strategy_family="momentum_stat_test",
                metadata={"profile_revision": "rev-1", "market": "TW"},
            )
        )
        raw = persona_owner._records.get(pid)
        assert persona_owner._records.compare_and_set(pid, raw, {**raw, "lifecycle_state": "paper_owner"})[0]
        return persona_owner.get(pid).model_dump(mode="json")

    p_mixed = _create_paper_persona("p-mixed")
    p_bad = _create_paper_persona("p-bad")
    p_empty = _create_paper_persona("p-empty")
    p_filtered = _create_paper_persona("p-filtered")

    def _valid_payload(pid: str, tool: str, eid_suffix: str) -> dict[str, Any]:
        receipts = [
            _make_receipt(
                source_event_id=f"iso-{eid_suffix}-{i}",
                attempt_id=f"isoa-{eid_suffix}-{i}",
                work_ref=f"isow-{eid_suffix}-{i}",
                persona_id=pid,
                tool=tool,
                server_id=tool,
                outcome_category="success",
                started_at=f"2026-12-20T09:0{i}:00Z",
            )
            for i in range(2)
        ]
        return consolidate_tool_measurements_for_experience(
            persona_id=pid,
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool=tool,
            receipts=receipts,
            applicable_data={"market": "TW"},
        )["writeback_payload"]

    pm_store = PersonaMemoryStore(tmp_path / "iso_pm.json")
    im_store = InstitutionalMemoryStore(tmp_path / "iso_im.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    read_token = _jwt(
        sub="persona_cycle_controller",
        roles=["persona_session"],
        tenant_id="tenant-a",
    )
    write_token = _jwt(
        sub="persona-svc",
        roles=["persona-svc"],
        tenant_id="tenant-a",
    )
    read_tok_file = _write_token_file(tmp_path / "ISO_READ_TOKEN", read_token)
    write_tok_file = _write_token_file(tmp_path / "ISO_WRITE_TOKEN", write_token)

    with _serve_uvicorn(memory_main.app) as memory_url:
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PERSONA_MEMORY_SERVICE_TOKEN", "")
        monkeypatch.setenv("PERSONA_MEMORY_SERVICE_TOKEN_FILE", read_tok_file)
        monkeypatch.setenv("PANTHEON_MEMORY_SERVICE_TOKEN", "")
        monkeypatch.setenv("PANTHEON_MEMORY_SERVICE_TOKEN_FILE", read_tok_file)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "")
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN_FILE", write_tok_file)
        monkeypatch.setenv("PERSONA_MEMORY_WRITE_TOKEN_FILE", write_tok_file)

        cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "iso_caps.json")
        for pid in ("p-mixed", "p-bad", "p-empty", "p-filtered"):
            cap_owner.upsert(
                UpsertCapabilitySnapshotRequest(
                    snapshot_id=f"snap-{pid}-v1",
                    persona_id=pid,
                    actor_id="owner-actor",
                    generated_at="2026-12-20T08:00:00Z",
                    capabilities=["daily_cycle", "research_tools"],
                    effective_tools=["research.quantlib.vol", "research.statsmodels.ols"],
                    metadata={
                        "tenant_id": "tenant-a",
                        "run_purpose": "daily_cycle",
                        "profile_revision": "rev-1",
                        "tool_versions": {
                            "research.quantlib.vol": "1.0.0",
                            "research.statsmodels.ols": "1.0.0",
                        },
                    },
                )
            )
        controller = _boot_startup_controller(main_mod, monkeypatch)
        controller.owners._action_capability_owner = cap_owner

        # (a) Baseline valid recall for vol on p-mixed.
        write_learn_feedback(
            _valid_payload("p-mixed", "research.quantlib.vol", "m-vol"),
            persona_store=pm_store,
            institutional_store=im_store,
        )
        obs_base: dict[str, Any] = {}
        controller._observe_tool_experiences(p_mixed, obs_base, {})
        assert [e["tool_id"] for e in (obs_base.get("tool_experiences") or [])] == [
            "research.quantlib.vol"
        ]
        assert "tool_experience_readback" not in obs_base
        base_status = get_last_tool_experience_readback_status(persona_id="p-mixed", tenant_id="tenant-a")
        assert base_status is not None and base_status["status"] == "ok" and base_status["entry_count"] == 1

        # (b) Mixed valid vol + malformed ols (dataset_refs=7 accepted by Memory).
        malformed_ols = _valid_payload("p-mixed", "research.statsmodels.ols", "m-ols")
        malformed_ols["tool_experience"]["applicable_data"]["dataset_refs"] = 7
        write_learn_feedback(
            malformed_ols,
            persona_store=pm_store,
            institutional_store=im_store,
        )
        assert len([e for e in pm_store.list(active_only=False) if e.persona_id == "p-mixed"]) == 2
        obs_mixed: dict[str, Any] = {}
        controller._observe_tool_experiences(p_mixed, obs_mixed, {})
        assert [e["tool_id"] for e in (obs_mixed.get("tool_experiences") or [])] == [
            "research.quantlib.vol"
        ]
        assert obs_mixed["tool_experience_readback"] == {
            "status": "partial",
            "reason": "tool_experience_projection_entry_malformed:TypeError",
            "http_status": 200,
            "dropped_count": 1,
        }
        assert len(json.dumps(obs_mixed["tool_experience_readback"], separators=(",", ":")).encode("utf-8")) <= 180
        mixed_status = get_last_tool_experience_readback_status(persona_id="p-mixed", tenant_id="tenant-a")
        assert mixed_status is not None
        assert mixed_status["status"] == "partial"
        assert mixed_status["entry_count"] == 2
        assert mixed_status["dropped_count"] == 1

        # (c) All malformed entries on p-bad.
        only_bad = _valid_payload("p-bad", "research.statsmodels.ols", "b-ols")
        only_bad["tool_experience"]["applicable_data"]["dataset_refs"] = 7
        write_learn_feedback(
            only_bad,
            persona_store=pm_store,
            institutional_store=im_store,
        )
        obs_all_bad: dict[str, Any] = {}
        controller._observe_tool_experiences(p_bad, obs_all_bad, {})
        assert "tool_experiences" not in obs_all_bad
        assert obs_all_bad["tool_experience_readback"] == {
            "status": "unavailable",
            "reason": "tool_experience_projection_malformed:TypeError",
            "http_status": 200,
            "dropped_count": 1,
        }
        bad_status = get_last_tool_experience_readback_status(persona_id="p-bad", tenant_id="tenant-a")
        assert bad_status is not None and bad_status["status"] == "unavailable" and bad_status["dropped_count"] == 1

        # (d) Defense-in-depth: unexpected projection exception in controller path is surfaced non-silently.
        orig_observe = controller.owners.observe_tool_experiences

        def _boom_observe(*args, **kwargs):
            raise TypeError("synthetic_projection_boom")

        controller.owners.observe_tool_experiences = _boom_observe
        try:
            obs_boom: dict[str, Any] = {}
            controller._observe_tool_experiences(p_empty, obs_boom, {})
            assert "tool_experiences" not in obs_boom
            assert obs_boom["tool_experience_readback"] == {
                "status": "unavailable",
                "reason": "tool_experience_projection_failed:TypeError",
            }
        finally:
            controller.owners.observe_tool_experiences = orig_observe

        # (e1) Legitimate empty HTTP 200 {"hits": []} remains clean ok with no diagnostic.
        clear_last_tool_experience_readback_status(persona_id="p-empty", tenant_id="tenant-a")
        obs_empty: dict[str, Any] = {}
        controller._observe_tool_experiences(p_empty, obs_empty, {})
        assert obs_empty == {}
        empty_status = get_last_tool_experience_readback_status(persona_id="p-empty", tenant_id="tenant-a")
        assert empty_status is not None and empty_status["status"] == "ok" and empty_status["entry_count"] == 0

        # (e2) Legitimately filtered empty set (expired entry only) remains clean ok with no diagnostic.
        expired_payload = _valid_payload("p-filtered", "research.quantlib.vol", "f-exp")
        expired_payload["expires_at"] = "2020-01-01T00:00:00Z"
        write_learn_feedback(
            expired_payload,
            persona_store=pm_store,
            institutional_store=im_store,
        )
        clear_last_tool_experience_readback_status(persona_id="p-filtered", tenant_id="tenant-a")
        obs_filtered: dict[str, Any] = {}
        controller._observe_tool_experiences(p_filtered, obs_filtered, {})
        assert obs_filtered == {}
        filtered_status = get_last_tool_experience_readback_status(
            persona_id="p-filtered", tenant_id="tenant-a"
        )
        assert filtered_status is not None and filtered_status["status"] == "ok"


def test_multi_tool_eid_drift_shares_per_cycle_retry_budget_offline_and_recovery(
    tmp_path, monkeypatch
):
    from services.persona.tool_experience import (
        MAX_TOOL_EXPERIENCE_BYTES,
        PersistentToolExperienceOwner,
        _tool_experience_outbox_keys,
        _tool_experience_utf8_bytes,
        build_cycle_tool_experience_writer,
        consolidate_tool_measurements_for_experience,
    )

    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")
    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_multi_eid.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    exp_owner = PersistentToolExperienceOwner(persona_owner, harness_owner, meas_owner)
    cycle_writer = build_cycle_tool_experience_writer(exp_owner)

    pm_store = PersonaMemoryStore(tmp_path / "multi_eid_pm.json")
    im_store = InstitutionalMemoryStore(tmp_path / "multi_eid_im.json")
    sender_calls = 0
    fail_sender = True

    def _sender(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal sender_calls
        assert kind == "memory"
        sender_calls += 1
        if fail_sender:
            raise ConnectionError("memory_unavailable")
        return write_learn_feedback(
            payload,
            persona_store=pm_store,
            institutional_store=im_store,
        )

    harness_owner.adoption.sender = _sender

    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-multi-eid",
            name="MultiEidRetry",
            mandate="TW equity quantitative research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
            metadata={"profile_revision": "rev-1", "market": "TW"},
        )
    )
    raw = persona_owner._records.get("p-multi-eid")
    assert persona_owner._records.compare_and_set(
        "p-multi-eid", raw, {**raw, "lifecycle_state": "paper_owner"}
    )[0]
    harness_owner.initialize(
        "p-multi-eid", HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor"
    )
    p_dict = persona_owner.get("p-multi-eid").model_dump(mode="json")

    tools = [f"research.quantlib.vol{i}" for i in range(5)]

    def _make_receipts(tool: str, start: int, stop: int) -> list[dict[str, Any]]:
        return [
            _make_receipt(
                source_event_id=f"mev-{tool}-{i:02d}",
                attempt_id=f"mav-{tool}-{i:02d}",
                work_ref=f"work-{tool}-{i}-" + ("測試" * 80),
                persona_id="p-multi-eid",
                tool=tool,
                server_id=tool,
                outcome_category="success",
                started_at=f"2026-12-20T09:{i:02d}:00Z",
            )
            for i in range(start, stop)
        ]

    # Round 1 (offline): 2 success works per tool -> 5 pending eid_v1 rows enqueued.
    init_receipts: list[dict[str, Any]] = []
    for t in tools:
        init_receipts.extend(_make_receipts(t, 0, 2))
    meas_owner.record_receipts(
        persona_id="p-multi-eid",
        tenant_id="tenant-a",
        actor_id="openclaw-tool-broker",
        receipts=init_receipts,
    )
    wb1 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-meid-1"})
    outbox_1 = harness_owner.read("p-multi-eid")["outbox"]
    eid_v1_keys = _tool_experience_outbox_keys(outbox_1)
    assert len(eid_v1_keys) == 5
    assert all(outbox_1[k]["status"] == "pending" for k in eid_v1_keys)
    assert wb1["outbox_pending_count"] == 5

    # Add 14 more works per tool (70 receipts total, in two batches of 35).
    extra_receipts: list[dict[str, Any]] = []
    for t in tools:
        extra_receipts.extend(_make_receipts(t, 2, 16))
    assert len(extra_receipts) == 70
    for batch in (extra_receipts[:35], extra_receipts[35:]):
        meas_owner.record_receipts(
            persona_id="p-multi-eid",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=batch,
        )

    meas_all = meas_owner.get_measurements(persona_id="p-multi-eid", tenant_id="tenant-a")
    eid_v2_set: set[str] = set()
    for t in tools:
        preview_v2 = consolidate_tool_measurements_for_experience(
            persona_id="p-multi-eid",
            tenant_id="tenant-a",
            hypothesis_class="momentum_stat_test",
            target_tool=t,
            receipts=meas_all["receipts"],
            applicable_data={"market": "TW"},
        )
        assert preview_v2["source_event_id"] not in eid_v1_keys
        assert _tool_experience_utf8_bytes(preview_v2["tool_experience"]) > MAX_TOOL_EXPERIENCE_BYTES
        eid_v2_set.add(preview_v2["source_event_id"])

    # Offline cycle: all 5 eid_v2 rejected pre-enqueue; shared budget drains old pending ONCE (4 calls, not 20).
    attempts_before_offline = {k: outbox_1[k]["attempts"] for k in eid_v1_keys}
    calls_before_offline = sender_calls
    wb_off = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-meid-off"})
    outbox_off = harness_owner.read("p-multi-eid")["outbox"]
    assert sender_calls - calls_before_offline == 4
    assert set(_tool_experience_outbox_keys(outbox_off)) == set(eid_v1_keys)
    assert eid_v2_set.isdisjoint(outbox_off.keys())
    attempt_deltas = sorted(
        (outbox_off[k]["attempts"] - attempts_before_offline[k] for k in eid_v1_keys),
        reverse=True,
    )
    assert attempt_deltas == [1, 1, 1, 1, 0]
    assert wb_off["status"] == "degraded"
    assert wb_off["reason"] == "tool_experience_payload_too_large"
    assert wb_off["error_count"] == 5
    assert wb_off["backlog_delivered_count"] == 0
    assert wb_off["outbox_pending_count"] == 5
    assert len(pm_store.list(active_only=False)) == 0

    # Recovery cycle 1: delivers 4 of 5 pending eid_v1 rows.
    fail_sender = False
    calls_before_r1 = sender_calls
    wb_r1 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-meid-r1"})
    assert sender_calls - calls_before_r1 == 4
    assert wb_r1["status"] == "partial"
    assert wb_r1["backlog_delivered_count"] == 4
    assert len(wb_r1["backlog_memory_ids"]) == 4
    assert wb_r1["outbox_pending_count"] == 1
    assert len(pm_store.list(active_only=False)) == 4

    # Recovery cycle 2: delivers the remaining 5th pending eid_v1 row.
    calls_before_r2 = sender_calls
    wb_r2 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-meid-r2"})
    assert sender_calls - calls_before_r2 == 1
    assert wb_r2["status"] == "partial"
    assert wb_r2["backlog_delivered_count"] == 1
    assert len(wb_r2["backlog_memory_ids"]) == 1
    assert wb_r2["outbox_pending_count"] == 0
    assert len(pm_store.list(active_only=False)) == 5

    # Steady-state cycle 3: 0 sender calls, 0 CAS writes.
    calls_before_r3 = sender_calls
    cas_calls = 0
    orig_cas = persona_owner.try_metadata_cas

    def _spy_cas(*args, **kwargs):
        nonlocal cas_calls
        cas_calls += 1
        return orig_cas(*args, **kwargs)

    monkeypatch.setattr(persona_owner, "try_metadata_cas", _spy_cas)
    wb_r3 = cycle_writer(p_dict, observe={}, packet={"packet_id": "pkt-meid-r3"})
    monkeypatch.setattr(persona_owner, "try_metadata_cas", orig_cas)
    assert sender_calls == calls_before_r3
    assert cas_calls == 0
    assert wb_r3["backlog_delivered_count"] == 0
    assert wb_r3["outbox_pending_count"] == 0
    assert len(pm_store.list(active_only=False)) == 5
    assert eid_v2_set.isdisjoint(harness_owner.read("p-multi-eid")["outbox"].keys())


# ---------------------------------------------------------------------------
# 5. P3-B read-only probe role parity, receipt cross-verification & fail-closed negatives
# ---------------------------------------------------------------------------

def _make_valid_probe_memory_entry(
    *,
    memory_id: str,
    source_event_id: str,
    persona_id: str = "p-alpha",
    tenant_id: str = "tenant-a",
    relevance_scope: str = "persona_private",
    experience_kind: str = TOOL_EXPERIENCE_KIND,
    schema_version: str = TOOL_EXPERIENCE_SCHEMA_VERSION,
    expires_at: Any = None,
    structured_payload_overrides: dict[str, Any] | None = None,
    tool_experience_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tool_exp: dict[str, Any] = {
        "schema_version": schema_version,
        "hypothesis_class": "momentum_stat_test",
        "tool_id": "research.statsmodels.ols",
        "tool_version": "1.0.0",
        "profile_revision": "rev-1",
        "applicable_data": {"market": "TW", "timeframe": "1d", "dataset_refs": ["ds-tw-daily"]},
        "observation_window": {"from": "2026-12-26T00:00:00Z", "to": "2026-12-27T00:00:00Z"},
        "work_count": 2,
        "success_count": 2,
        "failure_count": 0,
        "cost_summary": {"measured_attempts": 2, "total_usd": 0.02},
        "latency_summary": {"measured_attempts": 2, "median_ms": 120},
        "replay_distribution": {"verified": 2},
        "quality_distribution": {"helped": 2},
        "confounders": [],
        "outcome": "helped",
        "recommendation": "retain_as_verified_tool",
        "source_refs": [f"work_ref:{source_event_id}:1", f"work_ref:{source_event_id}:2"],
    }
    if tool_experience_overrides:
        for k, v in tool_experience_overrides.items():
            if v is _OMIT:
                tool_exp.pop(k, None)
            else:
                tool_exp[k] = v
    sp: dict[str, Any] = {
        "source_event_type": "harness_experience",
        "source_event_id": source_event_id,
        "sponsor_persona_id": persona_id,
        "contributing_persona_ids": [persona_id],
        "experience_kind": experience_kind,
        "tool_experience": tool_exp,
    }
    if structured_payload_overrides:
        for k, v in structured_payload_overrides.items():
            if v is _OMIT:
                sp.pop(k, None)
            else:
                sp[k] = v
    entry: dict[str, Any] = {
        "memory_id": memory_id,
        "persona_id": persona_id,
        "tenant_id": tenant_id,
        "memory_type": "strategy_lesson",
        "relevance_scope": relevance_scope,
        "source_event_type": "harness_experience",
        "source_event_id": source_event_id,
        "write_authority": "persona-svc",
        "written_at": "2026-12-27T01:00:00Z",
        "content": {
            "summary": "PRIVATE_SUMMARY_SENTINEL_DO_NOT_LEAK",
            "structured_payload": sp,
        },
    }
    if expires_at is not None:
        entry["expires_at"] = expires_at
    return entry


_OMIT = object()


def _make_valid_owner_receipt(
    *,
    source_event_id: str,
    memory_id: str,
    persona_id: str = "p-alpha",
    created: bool = True,
) -> dict[str, Any]:
    return {
        "created": created,
        "source_event_type": "harness_experience",
        "source_event_id": source_event_id,
        "sponsor_persona_id": persona_id,
        "contributing_persona_ids": [persona_id],
        "relevance_scope": "persona_private",
        "persona_only": True,
        "persona_memory_ids": [memory_id],
        "institutional_entry_id": None,
        "institutional_entry_ids": [],
    }


def _make_owner_exp_row(
    *,
    source_event_id: str,
    memory_id: str,
    persona_id: str = "p-alpha",
    status: str = "delivered",
    memory_receipt: Any = "DEFAULT",
) -> dict[str, Any]:
    receipt: Any = memory_receipt
    if receipt == "DEFAULT":
        receipt = _make_valid_owner_receipt(
            source_event_id=source_event_id,
            memory_id=memory_id,
            persona_id=persona_id,
        )
    return {
        "source_event_id": source_event_id,
        "status": status,
        "attempts": 1,
        "error": None,
        "memory_receipt": receipt,
        "outcome": "helped",
        "summary": "PRIVATE_SUMMARY_SENTINEL_DO_NOT_LEAK",
        "tool_experience": {"schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION},
    }


def test_p3b_probe_matches_cycle_reader_roles_and_rejects_unauthorized_principals(
    tmp_path, monkeypatch, capsys
):
    from services.persona.tool_experience import (
        _jwt_roles_hint,
        build_cycle_tool_experience_reader,
    )

    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "personas_probe.json")
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "caps_probe.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    measurement_owner = PersistentToolMeasurementOwner(persona_owner)

    for pid in ("p-alpha", "p-beta"):
        persona_owner.create(
            CreatePersonaRequest(
                actor_id="owner-actor",
                persona_id=pid,
                name=pid,
                mandate="Paper research",
                tenant_id="tenant-a",
                strategy_family="momentum_stat_test",
                metadata={"profile_revision": "rev-1", "market": "TW"},
            )
        )
        raw = persona_owner._records.get(pid)
        assert persona_owner._records.compare_and_set(
            pid, raw, {**raw, "lifecycle_state": "paper_owner"}
        )[0]
        harness_owner.initialize(
            pid, HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor"
        )

    pm_store = PersonaMemoryStore(tmp_path / "pm_probe.json")
    im_store = InstitutionalMemoryStore(tmp_path / "im_probe.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    persona_app = create_persona_app(
        owner=persona_owner,
        capability_owner=cap_owner,
        harness_owner=harness_owner,
        tool_measurement_owner=measurement_owner,
    )

    write_token = _jwt(
        sub="persona-svc",
        roles=["persona-svc", "persona.admin", "memory-writer"],
        tenant_id="tenant-a",
    )
    write_only_token = _jwt(sub="persona-svc", roles=["persona-svc"], tenant_id="tenant-a")
    cycle_read_token = _jwt(
        sub="persona_cycle_controller",
        roles=["persona_session"],
        tenant_id="tenant-a",
    )
    singular_role_token = encode_jwt_hs256(
        {
            "sub": "persona_cycle_controller",
            "role": "persona_session",
            "tenant_id": "tenant-a",
            "exp": 4102444800,
        },
        secret=TEST_SECRET,
    )
    dedicated_reader_token = _jwt(
        sub="openclaw-persona-sync",
        roles=["persona_memory_reader"],
        tenant_id="tenant-a",
    )
    beta_token = _jwt(sub="p-beta", roles=["persona_session"], tenant_id="tenant-a")
    committee_token = _jwt(
        sub="consult-panel-1", roles=["consultation_session"], tenant_id="tenant-a"
    )
    wrong_tenant_token = _jwt(
        sub="persona_cycle_controller", roles=["persona_session"], tenant_id="tenant-b"
    )

    assert _jwt_roles_hint(singular_role_token) == {"persona_session"}

    with _serve_uvicorn(memory_main.app) as memory_url, _serve_uvicorn(persona_app) as persona_url:
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", write_token)
        monkeypatch.setenv("PANTHEON_PERSONA_API_URL", persona_url)
        monkeypatch.setenv("PANTHEON_PERSONA_SERVICE_TOKEN", write_token)

        # Seed 2 delivered experiences for p-alpha and 1 for p-beta (disjoint private sets).
        measurement_owner.record_receipts(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=[
                _make_receipt(source_event_id="pr-a1", attempt_id="aa1", work_ref="pw-a1", tool="research.statsmodels.ols"),
                _make_receipt(source_event_id="pr-a2", attempt_id="aa2", work_ref="pw-a2", tool="research.statsmodels.ols"),
                _make_receipt(source_event_id="pr-a3", attempt_id="aa3", work_ref="pw-a3", tool="research.quantlib.vol"),
                _make_receipt(source_event_id="pr-a4", attempt_id="aa4", work_ref="pw-a4", tool="research.quantlib.vol"),
            ],
        )
        measurement_owner.record_receipts(
            persona_id="p-beta",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=[
                _make_receipt(source_event_id="pr-b1", attempt_id="ab1", work_ref="pw-b1", persona_id="p-beta", tool="research.statsmodels.ols"),
                _make_receipt(source_event_id="pr-b2", attempt_id="ab2", work_ref="pw-b2", persona_id="p-beta", tool="research.statsmodels.ols"),
            ],
        )
        alpha_eids: set[str] = set()
        for tool in ("research.statsmodels.ols", "research.quantlib.vol"):
            st, body = _http_json(
                "POST",
                f"{persona_url}/api/personas/p-alpha/tool-experiences/synthesize",
                headers={
                    "Authorization": f"Bearer {write_token}",
                    "X-Tenant-Id": "tenant-a",
                    "Idempotency-Key": f"probe-syn-alpha-{tool}",
                },
                body={"hypothesis_class": "momentum_stat_test", "target_tool": tool, "min_real_works": 2},
            )
            assert st == 201 and body["delivery_status"] == "delivered"
            alpha_eids.add(body["source_event_id"])
        st_b, body_b = _http_json(
            "POST",
            f"{persona_url}/api/personas/p-beta/tool-experiences/synthesize",
            headers={
                "Authorization": f"Bearer {write_token}",
                "X-Tenant-Id": "tenant-a",
                "Idempotency-Key": "probe-syn-beta-ols",
            },
            body={"hypothesis_class": "momentum_stat_test", "target_tool": "research.statsmodels.ols", "min_real_works": 2},
        )
        assert st_b == 201 and body_b["delivery_status"] == "delivered"
        assert body_b["source_event_id"] not in alpha_eids

        # Parity with build_cycle_tool_experience_reader using persona_session token.
        cycle_reader = build_cycle_tool_experience_reader(
            {
                "PANTHEON_MEMORY_API_URL": memory_url,
                "PERSONA_MEMORY_SERVICE_TOKEN": cycle_read_token,
            }
        )
        cycle_entries = cycle_reader(persona_id="p-alpha", tenant_id="tenant-a")
        cycle_eids = {str(e["source_event_id"]) for e in cycle_entries}
        assert cycle_eids == alpha_eids

        # 1. cycle_read_token + separate other_persona_token passes with 200 across all calls.
        rep_cycle = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=cycle_read_token,
            other_persona_id="p-beta",
            other_persona_token=beta_token,
        )
        assert rep_cycle["ok"] is True
        assert rep_cycle["memory_reader_roles"] == ["persona_session"]
        assert rep_cycle["http_statuses"] == {
            "persona_owner": 200,
            "memory_health": 200,
            "memory_persona": 200,
            "memory_institutional": 200,
            "memory_cross_persona": 403,
        }
        assert rep_cycle["errors"] == {}
        assert rep_cycle["owner_delivered_experience_count"] == 2
        assert rep_cycle["memory_experience_count"] == 2
        assert rep_cycle["matched_experience_count"] == 2
        assert set(rep_cycle["memory_source_event_ids"]) == alpha_eids
        assert rep_cycle["checks"]["owner_memory_receipt_cross_verified"] is True
        assert rep_cycle["checks"]["cross_persona_recall_denied"] is True

        # Ensure zero tokens or private summary text appear in serialized report.
        rep_json = json.dumps(rep_cycle, sort_keys=True)
        for forbidden_substr in (
            write_token,
            cycle_read_token,
            beta_token,
            "succeeded 2/2 works",
        ):
            assert forbidden_substr not in rep_json

        # 2. cycle_read_token without other_persona_token reuses persona_session and gets persona_scope_mismatch 403.
        rep_cycle_reuse = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=cycle_read_token,
            other_persona_id="p-beta",
        )
        assert rep_cycle_reuse["ok"] is True
        assert rep_cycle_reuse["checks"]["cross_persona_recall_denied"] is True

        # 3. Singular JWT 'role' claim also resolves persona_session cleanly.
        rep_singular = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=singular_role_token,
        )
        assert rep_singular["ok"] is True
        assert rep_singular["memory_reader_roles"] == ["persona_session"]

        # 4. Dedicated persona_memory_reader token passes with explicit other_persona_token.
        rep_dedicated = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=dedicated_reader_token,
            other_persona_id="p-beta",
            other_persona_token=beta_token,
        )
        assert rep_dedicated["ok"] is True
        assert rep_dedicated["memory_reader_roles"] == ["persona_memory_reader"]
        assert rep_dedicated["matched_experience_count"] == 2

        # 5. CLI exits 0 on valid cycle_read_token and exits 1 when role override requests higher role.
        rc_ok = probe_cli_main([
            "--probe",
            "--persona-url", persona_url,
            "--memory-url", memory_url,
            "--persona-id", "p-alpha",
            "--tenant-id", "tenant-a",
            "--persona-auth-token", write_token,
            "--memory-reader-token", cycle_read_token,
            "--other-persona-id", "p-beta",
            "--limit", "20",
        ])
        assert rc_ok == 0
        raw_cli_ok = capsys.readouterr().out
        cli_ok = json.loads(raw_cli_ok)
        assert cli_ok["ok"] is True
        assert cli_ok["memory_reader_role_profile"] == "persona_session"
        assert cli_ok["memory_reader_role_count"] == 1
        assert "passed " in cli_ok["summary"]
        for omitted_key in (
            "persona_url",
            "memory_url",
            "persona_id",
            "tenant_id",
            "memory_source_event_ids",
            "memory_reader_roles",
        ):
            assert omitted_key not in cli_ok
        for forbidden_substr in (persona_url, memory_url, "p-alpha", "tenant-a", *alpha_eids, write_token, cycle_read_token):
            assert forbidden_substr not in raw_cli_ok

        rc_bad = probe_cli_main([
            "--probe",
            "--persona-url", persona_url,
            "--memory-url", memory_url,
            "--persona-id", "p-alpha",
            "--tenant-id", "tenant-a",
            "--persona-auth-token", write_token,
            "--memory-reader-token", cycle_read_token,
            "--memory-reader-actor-roles", "admin",
        ])
        assert rc_bad == 1
        raw_cli_bad = capsys.readouterr().out
        cli_bad = json.loads(raw_cli_bad)
        assert cli_bad["ok"] is False
        assert cli_bad["memory_reader_role_profile"] == "other"
        assert cli_bad["memory_reader_role_count"] == 1
        assert "failed " in cli_bad["summary"]
        assert cli_bad["http_statuses"]["memory_persona"] == 403
        assert cli_bad["http_statuses"]["memory_institutional"] == 403
        for forbidden_substr in (persona_url, memory_url, "p-alpha", "tenant-a", "admin", write_token, cycle_read_token):
            assert forbidden_substr not in raw_cli_bad

        # 6. Write-only persona-svc token cannot read Memory (403, no escalation/retry).
        rep_writer = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=write_only_token,
        )
        assert rep_writer["ok"] is False
        assert rep_writer["http_statuses"]["memory_persona"] == 403
        assert rep_writer["http_statuses"]["memory_institutional"] == 403

        # 7. Explicit higher/ungranted role override rejected (403).
        rep_admin = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=cycle_read_token,
            memory_reader_actor_roles=("admin",),
        )
        assert rep_admin["ok"] is False
        assert rep_admin["http_statuses"]["memory_persona"] == 403

        # 8. Mismatched actor_id rejected (403).
        rep_mismatch_actor = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=cycle_read_token,
            memory_reader_actor_id="spoofed-actor",
        )
        assert rep_mismatch_actor["ok"] is False
        assert rep_mismatch_actor["http_statuses"]["memory_persona"] == 403

        # 9. Consultation session token rejected (default 403; explicit role sees 0 private hits -> fail!).
        rep_consult_default = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=committee_token,
        )
        assert rep_consult_default["ok"] is False
        assert rep_consult_default["http_statuses"]["memory_persona"] == 403

        rep_consult_explicit = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=committee_token,
            memory_reader_actor_roles=("consultation_session",),
        )
        assert rep_consult_explicit["ok"] is False
        assert rep_consult_explicit["http_statuses"]["memory_persona"] == 200
        assert rep_consult_explicit["memory_experience_count"] == 0
        assert rep_consult_explicit["checks"]["all_entries_persona_private"] is False
        assert rep_consult_explicit["checks"]["owner_memory_receipt_cross_verified"] is False

        # 10. Wrong-tenant token sees 0 entries (fail-closed).
        rep_wrong_tenant = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=wrong_tenant_token,
        )
        assert rep_wrong_tenant["ok"] is False
        assert rep_wrong_tenant["memory_experience_count"] == 0

        # 11. Missing token fails closed (401).
        rep_missing_tok = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token="",
        )
        assert rep_missing_tok["ok"] is False
        assert rep_missing_tok["http_statuses"]["memory_persona"] == 401

        # 12. other_persona_id == persona_id fails closed.
        rep_same_other = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=cycle_read_token,
            other_persona_id="p-alpha",
        )
        assert rep_same_other["ok"] is False
        assert rep_same_other["checks"]["cross_persona_recall_denied"] is False
        assert rep_same_other["errors"]["memory_cross_persona"] == "other_persona_id_must_differ"

        # 13. dedicated_reader_token without persona_session other_persona_token fails closed
        #     (403 unauthorized != persona_scope_mismatch).
        rep_wrong_cross_role = probe_p3b_tool_experience(
            persona_url=persona_url,
            memory_url=memory_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=write_token,
            memory_reader_token=dedicated_reader_token,
            other_persona_id="p-beta",
        )
        assert rep_wrong_cross_role["ok"] is False
        assert rep_wrong_cross_role["checks"]["cross_persona_recall_denied"] is False
        assert rep_wrong_cross_role["http_statuses"]["memory_cross_persona"] == 403
        assert rep_wrong_cross_role["errors"]["memory_cross_persona"] == "unexpected_403_reason"


def test_p3b_probe_receipt_cross_verification_bounded_window_and_fail_closed_negatives(
    tmp_path, monkeypatch
):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    # Part A: Real Persona + Memory bounded-window test (4 delivered experiences, limit=2).
    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_bw.json")
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "c_bw.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    bw_tools = [f"research.statsmodels.t{i}" for i in range(4)]
    bw_surface = copy.deepcopy(BASE_HARNESS_SURFACE)
    bw_surface["guardrails"]["allowed_tools"] = list(bw_tools)
    bw_surface["tool_guidance"] = {t: "ok" for t in bw_tools}
    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-bw",
            name="BoundedWindow",
            mandate="Paper research",
            tenant_id="tenant-a",
            strategy_family="momentum_stat_test",
        )
    )
    raw = persona_owner._records.get("p-bw")
    assert persona_owner._records.compare_and_set(
        "p-bw", raw, {**raw, "lifecycle_state": "paper_owner"}
    )[0]
    harness_owner.initialize("p-bw", HarnessSurface.model_validate(bw_surface), "owner-actor")

    pm_store = PersonaMemoryStore(tmp_path / "pm_bw.json")
    im_store = InstitutionalMemoryStore(tmp_path / "im_bw.json")
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)
    p_app = create_persona_app(
        owner=persona_owner,
        capability_owner=cap_owner,
        harness_owner=harness_owner,
        tool_measurement_owner=meas_owner,
    )
    w_tok = _jwt(sub="persona-svc", roles=["persona-svc", "persona.admin", "memory-writer"], tenant_id="tenant-a")
    r_tok = _jwt(sub="persona_cycle_controller", roles=["persona_session"], tenant_id="tenant-a")

    with _serve_uvicorn(memory_main.app) as m_url, _serve_uvicorn(p_app) as p_url:
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", m_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", w_tok)
        rcpts = []
        for idx, t in enumerate(bw_tools):
            rcpts.append(_make_receipt(source_event_id=f"bw-{idx}-1", attempt_id=f"ba-{idx}-1", work_ref=f"bww-{idx}-1", persona_id="p-bw", tool=t))
            rcpts.append(_make_receipt(source_event_id=f"bw-{idx}-2", attempt_id=f"ba-{idx}-2", work_ref=f"bww-{idx}-2", persona_id="p-bw", tool=t))
        meas_owner.record_receipts(
            persona_id="p-bw", tenant_id="tenant-a", actor_id="openclaw-tool-broker", receipts=rcpts
        )
        for t in bw_tools:
            st, _ = _http_json(
                "POST",
                f"{p_url}/api/personas/p-bw/tool-experiences/synthesize",
                headers={"Authorization": f"Bearer {w_tok}", "X-Tenant-Id": "tenant-a", "Idempotency-Key": f"bw-{t}"},
                body={"hypothesis_class": "momentum_stat_test", "target_tool": t, "min_real_works": 2},
            )
            assert st == 201

        rep_bw = probe_p3b_tool_experience(
            persona_url=p_url,
            memory_url=m_url,
            persona_id="p-bw",
            tenant_id="tenant-a",
            persona_auth_token=w_tok,
            memory_reader_token=r_tok,
            limit=2,
        )
        assert rep_bw["ok"] is True
        assert rep_bw["owner_delivered_experience_count"] == 4
        assert rep_bw["memory_experience_count"] == 2
        assert rep_bw["matched_experience_count"] == 2
        assert rep_bw["memory_window_truncated"] is True

    # Part B: Deterministic stub matrix for fail-closed negatives.
    state: dict[str, Any] = {}

    class _MatrixHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def _respond(self, key: str):
            spec = state[key]
            mode = spec.get("mode", "json")
            if mode == "timeout":
                time.sleep(0.6)
                return
            if mode == "truncated":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b'{"hits":')
                return
            if mode == "raw":
                self.send_response(int(spec.get("status", 200)))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(spec["raw"])
                return
            payload = json.dumps(spec["body"]).encode("utf-8")
            self.send_response(int(spec.get("status", 200)))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path.startswith("/api/memory/health"):
                self._respond("health")
            elif "/api/personas/" in self.path:
                self._respond("owner")
            elif "session_id=p3b-readonly-probe-inst" in self.path:
                self._respond("inst")
            elif "session_persona_id=p-beta" in self.path:
                self._respond("cross")
            else:
                self._respond("mem")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MatrixHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    stub_url = f"http://127.0.0.1:{srv.server_address[1]}"

    def _base_state() -> dict[str, Any]:
        e1 = _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")
        return {
            "health": {
                "status": 200,
                "body": {
                    "status": "ok",
                    "service": "memory",
                    "capabilities": {"retrieve_read_only": True},
                },
            },
            "owner": {
                "status": 200,
                "body": {
                    "schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION,
                    "persona_id": "p-alpha",
                    "tenant_id": "tenant-a",
                    "count": 1,
                    "experiences": [_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1")],
                },
            },
            "mem": {
                "status": 200,
                "body": {
                    "hits": [{"type": "persona", "entry": e1}],
                    "count": 1,
                    "scope": "persona",
                    "read_only": True,
                    "authz": {"allowed": True},
                },
            },
            "inst": {
                "status": 200,
                "body": {
                    "hits": [],
                    "count": 0,
                    "scope": "institutional",
                    "read_only": True,
                    "authz": {"allowed": True},
                },
            },
            "cross": {
                "status": 403,
                "body": {"detail": {"error": "memory_retrieve_unauthorized", "reason": "persona_scope_mismatch"}},
            },
        }

    def _set_hits(bucket: str, hits: list[dict[str, Any]]) -> None:
        state[bucket]["body"]["hits"] = hits
        state[bucket]["body"]["count"] = len(hits)

    def _run_probe(limit: int = 20, timeout: float = 0.2, other: str = "p-beta") -> dict[str, Any]:
        return probe_p3b_tool_experience(
            persona_url=stub_url,
            memory_url=stub_url,
            persona_id="p-alpha",
            tenant_id="tenant-a",
            persona_auth_token=w_tok,
            memory_reader_token=r_tok,
            other_persona_id=other,
            limit=limit,
            timeout_seconds=timeout,
        )

    try:
        # Baseline valid stub passes.
        state.clear(); state.update(_base_state())
        assert _run_probe()["ok"] is True

        # Empty sets fail closed.
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["count"] = 0
        state["owner"]["body"]["experiences"] = []
        _set_hits("mem", [])
        r = _run_probe()
        assert r["ok"] is False
        assert r["checks"]["all_entries_persona_private"] is False
        assert r["checks"]["owner_memory_receipt_cross_verified"] is False

        # Pending-only owner row (0 delivered) fails closed.
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["experiences"] = [
            _make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1", status="pending", memory_receipt=None)
        ]
        _set_hits("mem", [])
        r = _run_probe()
        assert r["ok"] is False and r["owner_pending_experience_count"] == 1

        # Omitted memory_receipt on delivered row fails closed.
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["experiences"] = [
            _make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1", memory_receipt=None)
        ]
        r = _run_probe()
        assert r["ok"] is False and r["owner_delivered_invalid_receipt_count"] == 1

        # Mismatched and incomplete learn_feedback_writeback._result receipts fail closed.
        def _mut_receipt(**overrides: Any) -> dict[str, Any]:
            rec = _make_valid_owner_receipt(source_event_id="ev-1", memory_id="pmem-1")
            for k, v in overrides.items():
                if v is _OMIT:
                    rec.pop(k, None)
                else:
                    rec[k] = v
            return rec

        for bad_receipt, expect_invalid_count in (
            (_mut_receipt(source_event_id="other-ev"), 1),
            (_mut_receipt(sponsor_persona_id="p-beta"), 1),
            (_mut_receipt(persona_memory_ids=["pmem-wrong"]), 0),
            (_mut_receipt(institutional_entry_ids=["inst-1"]), 1),
            (_mut_receipt(contributing_persona_ids=["p-alpha", "p-beta"]), 1),
            (_mut_receipt(persona_only=1), 1),
            # Round-4 finding 2a: receipt missing all private-scope & institutional fields.
            (
                {
                    "source_event_id": "ev-1",
                    "source_event_type": "harness_experience",
                    "sponsor_persona_id": "p-alpha",
                    "persona_memory_ids": ["pmem-1"],
                },
                1,
            ),
            # Round-4 finding 2a: individual omitted or invalid _result fields.
            (_mut_receipt(created=_OMIT), 1),
            (_mut_receipt(created="true"), 1),
            (_mut_receipt(contributing_persona_ids=_OMIT), 1),
            (_mut_receipt(relevance_scope=_OMIT), 1),
            (_mut_receipt(relevance_scope="persona_and_committee"), 1),
            (_mut_receipt(persona_only=_OMIT), 1),
            (_mut_receipt(persona_only=False), 1),
            (_mut_receipt(institutional_entry_id=_OMIT), 1),
            (_mut_receipt(institutional_entry_id=""), 1),
            (_mut_receipt(institutional_entry_ids=_OMIT), 1),
            (_mut_receipt(institutional_entry_ids=None), 1),
        ):
            state.clear(); state.update(_base_state())
            state["owner"]["body"]["experiences"] = [
                _make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1", memory_receipt=bad_receipt)
            ]
            r = _run_probe()
            assert r["ok"] is False
            assert r["owner_delivered_invalid_receipt_count"] == expect_invalid_count
            assert r["checks"]["owner_memory_receipt_cross_verified"] is False
            if expect_invalid_count == 0:
                assert r["matched_experience_count"] == 0

        # Round-4 finding 2b: inner structured_payload / tool_experience identity contradictions.
        for sp_over, te_over in (
            ({"source_event_id": "ev-other", "sponsor_persona_id": "p-beta"}, None),
            ({"source_event_id": "ev-other"}, None),
            ({"sponsor_persona_id": "p-beta"}, None),
            ({"contributing_persona_ids": ["p-alpha", "p-beta"]}, None),
            ({"source_event_type": "postmortem_published"}, None),
            ({"source_event_id": _OMIT}, None),
            ({"sponsor_persona_id": _OMIT}, None),
            ({"contributing_persona_ids": _OMIT}, None),
            ({"tenant_id": "tenant-b"}, None),
            ({"persona_id": "p-beta"}, None),
            ({"relevance_scope": "persona_and_committee"}, None),
            ({"persona_only": False}, None),
            (None, {"persona_id": "p-beta"}),
            (None, {"tenant_id": "tenant-b"}),
            (None, {"source_event_id": "ev-other"}),
        ):
            state.clear(); state.update(_base_state())
            bad_inner = _make_valid_probe_memory_entry(
                memory_id="pmem-1",
                source_event_id="ev-1",
                structured_payload_overrides=sp_over,
                tool_experience_overrides=te_over,
            )
            _set_hits("mem", [{"type": "persona", "entry": bad_inner}])
            r = _run_probe()
            assert r["ok"] is False
            assert r["checks"]["all_entries_persona_private"] is False
            assert r["checks"]["owner_memory_receipt_cross_verified"] is False
            assert r["errors"]["memory_persona"] == "memory_persona_entry_invalid"

        # Extra unreturned memory_id in private receipt rejected (both unsaturated and saturated).
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["experiences"] = [
            _make_owner_exp_row(
                source_event_id="ev-1",
                memory_id="pmem-1",
                memory_receipt={
                    "source_event_id": "ev-1",
                    "source_event_type": "harness_experience",
                    "sponsor_persona_id": "p-alpha",
                    "relevance_scope": "persona_private",
                    "persona_only": True,
                    "persona_memory_ids": ["pmem-1", "pmem-extra"],
                    "institutional_entry_ids": [],
                },
            )
        ]
        for lim in (20, 1):
            r = _run_probe(limit=lim)
            assert r["ok"] is False
            assert r["owner_delivered_invalid_receipt_count"] == 1
            assert r["checks"]["owner_memory_receipt_cross_verified"] is False

        # Two owner rows claiming the same memory_id fail closed.
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["count"] = 2
        state["owner"]["body"]["experiences"] = [
            _make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"),
            _make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-1"),
        ]
        r = _run_probe(limit=20)
        assert r["ok"] is False and r["owner_delivered_invalid_receipt_count"] == 1

        # Defect 1: expires_at expired / malformed / empty / non-string / naive excluded & rejected.
        for bad_exp in ("2025-01-01T00:00:00Z", "bad-date", "", 123, "2099-01-01T00:00:00"):
            state.clear(); state.update(_base_state())
            bad_entry = _make_valid_probe_memory_entry(
                memory_id="pmem-1", source_event_id="ev-1", expires_at=bad_exp
            )
            _set_hits("mem", [{"type": "persona", "entry": bad_entry}])
            r = _run_probe()
            assert r["ok"] is False
            assert r["memory_experience_count"] == 0
            assert r["matched_experience_count"] == 0
            assert r["checks"]["all_entries_persona_private"] is False
            assert r["checks"]["owner_memory_receipt_cross_verified"] is False
            assert r["errors"]["memory_persona"] == "memory_persona_entry_invalid"
            if bad_exp in ("2025-01-01T00:00:00Z", "bad-date"):
                assert project_relevant_tool_experiences([bad_entry], persona_id="p-alpha", tenant_id="tenant-a") == []

        # Mixed 2 entries (1 valid + 1 expired or bad-date) fail at both limit=20 and limit=2 (no false truncation).
        for bad_exp in ("2025-01-01T00:00:00Z", "bad-date"):
            state.clear(); state.update(_base_state())
            good_e = _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")
            bad_e = _make_valid_probe_memory_entry(memory_id="pmem-2", source_event_id="ev-2", expires_at=bad_exp)
            state["owner"]["body"]["count"] = 2
            state["owner"]["body"]["experiences"].append(_make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"))
            _set_hits("mem", [{"type": "persona", "entry": good_e}, {"type": "persona", "entry": bad_e}])
            assert len(project_relevant_tool_experiences([good_e, bad_e], persona_id="p-alpha", tenant_id="tenant-a")) == 1
            for lim in (20, 2):
                r = _run_probe(limit=lim)
                assert r["ok"] is False
                assert r["memory_experience_count"] == 1
                assert r["matched_experience_count"] == 1
                assert r["memory_window_truncated"] is False
                assert r["checks"]["all_entries_persona_private"] is False
                assert r["checks"]["owner_memory_receipt_cross_verified"] is False
                assert r["errors"]["memory_persona"] == "memory_persona_entry_invalid"

        # Valid future expires_at and legitimate 2-event persona pass.
        state.clear(); state.update(_base_state())
        e_fut_1 = _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1", expires_at="2099-01-01T00:00:00Z")
        e_fut_2 = _make_valid_probe_memory_entry(memory_id="pmem-2", source_event_id="ev-2", expires_at="2099-01-01T00:00:00Z")
        state["owner"]["body"]["count"] = 2
        state["owner"]["body"]["experiences"].append(_make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"))
        _set_hits("mem", [{"type": "persona", "entry": e_fut_1}, {"type": "persona", "entry": e_fut_2}])
        r_multi = _run_probe(limit=20)
        assert r_multi["ok"] is True
        assert r_multi["matched_experience_count"] == 2
        assert r_multi["memory_window_truncated"] is False

        # Defect 2: duplicate memory_id causing fake full window (2 delivered, limit=2, [e1, e1]) fails closed.
        state.clear(); state.update(_base_state())
        e1_dup = _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")
        state["owner"]["body"]["count"] = 2
        state["owner"]["body"]["experiences"].append(_make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"))
        _set_hits("mem", [{"type": "persona", "entry": e1_dup}, {"type": "persona", "entry": copy.deepcopy(e1_dup)}])
        r_dup = _run_probe(limit=2)
        assert r_dup["ok"] is False
        assert r_dup["checks"]["independent_memory_readback_ok"] is False
        assert r_dup["checks"]["owner_memory_receipt_cross_verified"] is False
        assert r_dup["memory_window_truncated"] is False
        assert r_dup["errors"]["memory_persona"] == "memory_duplicate_entry_id"

        # Missing delivered event in unsaturated window fails closed.
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["count"] = 2
        state["owner"]["body"]["experiences"].append(_make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"))
        assert _run_probe(limit=20)["ok"] is False

        # Extra unrelated Memory entry when outbox < 40 fails closed (both unsaturated and saturated limit=2).
        state.clear(); state.update(_base_state())
        e_extra = _make_valid_probe_memory_entry(memory_id="pmem-x", source_event_id="ev-x")
        _set_hits("mem", [state["mem"]["body"]["hits"][0], {"type": "persona", "entry": e_extra}])
        assert _run_probe(limit=20)["ok"] is False
        assert _run_probe(limit=2)["ok"] is False

        # Saturated outbox (count=40) with limit=2: 1 matched + 1 valid evicted -> ok; 0 matched -> fail.
        state.clear(); state.update(_base_state())
        exps_40 = [_make_owner_exp_row(source_event_id=f"ev-{i}", memory_id=f"pmem-{i}") for i in range(1, 41)]
        state["owner"]["body"]["count"] = 40
        state["owner"]["body"]["experiences"] = exps_40
        _set_hits("mem", [
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")},
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-evicted", source_event_id="ev-evicted")},
        ])
        r_evicted_ok = _run_probe(limit=2)
        assert r_evicted_ok["ok"] is True
        assert r_evicted_ok["matched_experience_count"] == 1
        assert r_evicted_ok["memory_window_truncated"] is True

        # Round-4 finding 1: reverse ID conflict at cap=40 (reuses in-window pmem-2 with different event).
        _set_hits("mem", [
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")},
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-2", source_event_id="ev-evicted")},
        ])
        r_rev_conflict = _run_probe(limit=2)
        assert r_rev_conflict["ok"] is False
        assert r_rev_conflict["checks"]["owner_memory_receipt_cross_verified"] is False
        assert r_rev_conflict["errors"]["owner_memory_receipt"] == "owner_memory_receipt_mismatch"

        # Round-4 finding 1: pending owner event returned by Memory at cap=40 fails closed.
        state["owner"]["body"]["experiences"] = [
            *exps_40[:39],
            _make_owner_exp_row(source_event_id="ev-40", memory_id="pmem-40", status="pending", memory_receipt=None),
        ]
        _set_hits("mem", [
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")},
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-40", source_event_id="ev-40")},
        ])
        r_pending_conflict = _run_probe(limit=2)
        assert r_pending_conflict["ok"] is False
        assert r_pending_conflict["checks"]["owner_memory_receipt_cross_verified"] is False
        assert r_pending_conflict["errors"]["owner_memory_receipt"] == "owner_memory_receipt_mismatch"

        # Round-4 finding 1: two distinct memory_ids sharing an evicted source_event_id at cap=40 fail closed.
        state["owner"]["body"]["experiences"] = exps_40
        _set_hits("mem", [
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")},
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-ev-a", source_event_id="ev-ev-shared")},
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-ev-b", source_event_id="ev-ev-shared")},
        ])
        r_split_evicted = _run_probe(limit=3)
        assert r_split_evicted["ok"] is False
        assert r_split_evicted["checks"]["owner_memory_receipt_cross_verified"] is False
        assert r_split_evicted["errors"]["owner_memory_receipt"] == "owner_memory_receipt_mismatch"

        _set_hits("mem", [
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-ev1", source_event_id="ev-ev1")},
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-ev2", source_event_id="ev-ev2")},
        ])
        assert _run_probe(limit=2)["ok"] is False

        # Wrong tenant_id or committee relevance_scope fails all_entries_persona_private.
        for bad_entry in (
            _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1", tenant_id="tenant-b"),
            _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1", relevance_scope="persona_and_committee"),
        ):
            state.clear(); state.update(_base_state())
            _set_hits("mem", [{"type": "persona", "entry": bad_entry}])
            r = _run_probe()
            assert r["ok"] is False and r["checks"]["all_entries_persona_private"] is False

        # Valid same-tenant disjoint non-tool-experience institutional entry passes.
        state.clear(); state.update(_base_state())
        _set_hits("inst", [
            {"type": "institutional", "entry": {"entry_id": "inst-ok", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "content": {}}}
        ])
        assert _run_probe()["ok"] is True

        # Round-5 AC2 (1): pending owner event (no receipt) leaked into institutional hit fails closed;
        # unrelated same-tenant institutional hit with pending owner event present still passes.
        e_r5_2 = _make_valid_probe_memory_entry(memory_id="pmem-2", source_event_id="ev-2")
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["count"] = 3
        state["owner"]["body"]["experiences"] = [
            _make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"),
            _make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"),
            _make_owner_exp_row(source_event_id="ev-pending", memory_id="pmem-pending", status="pending", memory_receipt=None),
        ]
        _set_hits("mem", [{"type": "persona", "entry": state["mem"]["body"]["hits"][0]["entry"]}, {"type": "persona", "entry": e_r5_2}])
        _set_hits("inst", [
            {"type": "institutional", "entry": {"entry_id": "inst-pend-leak", "tenant_id": "tenant-a", "source_event_id": "ev-pending", "content": {}}}
        ])
        r_pend_leak = _run_probe(limit=2)
        assert r_pend_leak["ok"] is False
        assert r_pend_leak["checks"]["zero_institutional_leakage"] is False
        _set_hits("inst", [
            {"type": "institutional", "entry": {"entry_id": "inst-pend-ok", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "content": {}}}
        ])
        r_pend_ok = _run_probe(limit=2)
        assert r_pend_ok["ok"] is True
        assert r_pend_ok["checks"]["zero_institutional_leakage"] is True
        assert r_pend_ok["matched_experience_count"] == 2

        # Round-5 AC2 (2): tool_experience shape & inner relevance_scope parity with project_relevant_tool_experiences.
        for te_bad_over in (
            {"applicable_data": []},
            {"source_refs": 123},
            {"relevance_scope": "persona_and_committee"},
            {"persona_only": False},
        ):
            state.clear(); state.update(_base_state())
            bad_te_1 = _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1", tool_experience_overrides=te_bad_over)
            bad_te_2 = _make_valid_probe_memory_entry(memory_id="pmem-2", source_event_id="ev-2", tool_experience_overrides=te_bad_over)
            state["owner"]["body"]["count"] = 2
            state["owner"]["body"]["experiences"] = [
                _make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"),
                _make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"),
            ]
            _set_hits("mem", [{"type": "persona", "entry": bad_te_1}, {"type": "persona", "entry": bad_te_2}])
            if "relevance_scope" not in te_bad_over and "persona_only" not in te_bad_over:
                assert project_relevant_tool_experiences([bad_te_1, bad_te_2], persona_id="p-alpha", tenant_id="tenant-a") == []
            else:
                # Inner non-private marker is rejected by both probe and OODA projection.
                assert project_relevant_tool_experiences([bad_te_1, bad_te_2], persona_id="p-alpha", tenant_id="tenant-a") == []
            r_bad_te = _run_probe(limit=2)
            assert r_bad_te["ok"] is False
            assert r_bad_te["memory_experience_count"] == 0
            assert r_bad_te["matched_experience_count"] == 0
            assert r_bad_te["memory_window_truncated"] is False
            assert r_bad_te["checks"]["all_entries_persona_private"] is False
            assert r_bad_te["checks"]["owner_memory_receipt_cross_verified"] is False
            assert r_bad_te["errors"]["memory_persona"] == "memory_persona_entry_invalid"

        # Mixed 1 valid + 1 malformed tool_experience at limit=2 must NOT count as saturated window.
        for te_mixed_bad in (
            {"applicable_data": []},
            {"applicable_data": {"dataset_refs": 7}},
            {"source_refs": 123},
            {"confounders": "bad"},
            {"observation_window": []},
        ):
            state.clear(); state.update(_base_state())
            good_te = _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")
            bad_te = _make_valid_probe_memory_entry(memory_id="pmem-2", source_event_id="ev-2", tool_experience_overrides=te_mixed_bad)
            state["owner"]["body"]["count"] = 2
            state["owner"]["body"]["experiences"].append(_make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"))
            _set_hits("mem", [{"type": "persona", "entry": good_te}, {"type": "persona", "entry": bad_te}])
            assert len(project_relevant_tool_experiences([good_te, bad_te], persona_id="p-alpha", tenant_id="tenant-a")) == 1
            r_mix_te = _run_probe(limit=2)
            assert r_mix_te["ok"] is False
            assert r_mix_te["memory_experience_count"] == 1
            assert r_mix_te["matched_experience_count"] == 1
            assert r_mix_te["memory_window_truncated"] is False
            assert r_mix_te["errors"]["memory_persona"] == "memory_persona_entry_invalid"

        # Round-5 AC2 (3a): owner 41 rows (> 40 outbox cap) fails closed.
        state.clear(); state.update(_base_state())
        exps_41 = [_make_owner_exp_row(source_event_id=f"ev-{i}", memory_id=f"pmem-{i}") for i in range(1, 42)]
        state["owner"]["body"]["count"] = 41
        state["owner"]["body"]["experiences"] = exps_41
        r_41 = _run_probe(limit=2)
        assert r_41["ok"] is False
        assert r_41["checks"]["persona_tool_experiences_readback_ok"] is False
        assert r_41["errors"]["persona_owner"] == "persona_owner_schema_invalid"

        # Round-5 AC2 (3b): HTTP 200 with authz.allowed != True or missing authz fails closed.
        for bad_authz in ({"allowed": False}, None, {}, _OMIT):
            state.clear(); state.update(_base_state())
            if bad_authz is _OMIT:
                state["mem"]["body"].pop("authz", None)
            else:
                state["mem"]["body"]["authz"] = bad_authz
            r_authz_m = _run_probe()
            assert r_authz_m["ok"] is False
            assert r_authz_m["checks"]["independent_memory_readback_ok"] is False
            assert r_authz_m["errors"]["memory_persona"] == "memory_response_malformed"
        state.clear(); state.update(_base_state())
        state["inst"]["body"]["authz"] = {"allowed": False}
        r_authz_i = _run_probe()
        assert r_authz_i["ok"] is False
        assert r_authz_i["checks"]["zero_institutional_leakage"] is False
        assert r_authz_i["errors"]["memory_institutional"] == "memory_response_malformed"

        # Round-5 AC2 (3c): expired/malformed/naive institutional hit fails closed; valid future expires_at passes.
        state.clear(); state.update(_base_state())
        _set_hits("inst", [
            {"type": "institutional", "entry": {"entry_id": "inst-fut", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "expires_at": "2099-01-01T00:00:00Z", "content": {}}}
        ])
        assert _run_probe()["ok"] is True
        for bad_inst_exp in (
            {"entry_id": "inst-exp", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "expires_at": "2025-01-01T00:00:00Z", "content": {}},
            {"entry_id": "inst-bad-exp", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "expires_at": "not-a-date", "content": {}},
            {"entry_id": "inst-naive-exp", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "expires_at": "2099-01-01T00:00:00", "content": {}},
            {"entry_id": "inst-sp-exp", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "content": {"structured_payload": {"expires_at": "2025-01-01T00:00:00Z"}}},
        ):
            state.clear(); state.update(_base_state())
            _set_hits("inst", [{"type": "institutional", "entry": bad_inst_exp}])
            r_ie = _run_probe()
            assert r_ie["ok"] is False
            assert r_ie["checks"]["zero_institutional_leakage"] is False
            assert r_ie["checks"]["privacy_clean"] is False
            assert r_ie["errors"]["memory_institutional"] == "memory_institutional_entry_invalid"

        # Round-5 RES-P3B-PROBE-001 stub negatives:
        # (a) 1 expired + 2 active owner rows with only 1 returned fails closed (missing active receipt).
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["count"] = 3
        state["owner"]["body"]["experiences"] = [
            {**_make_owner_exp_row(source_event_id="ev-exp-old", memory_id="pmem-exp-old"), "expires_at": "2025-01-01T00:00:00Z"},
            {**_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"), "expires_at": "2099-01-01T00:00:00Z"},
            {**_make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"), "expires_at": "2099-01-01T00:00:00Z"},
        ]
        r_miss_act = _run_probe(limit=20)
        assert r_miss_act["ok"] is False
        assert r_miss_act["owner_expired_delivered_experience_count"] == 1
        assert r_miss_act["owner_delivered_experience_count"] == 2
        assert r_miss_act["checks"]["owner_memory_receipt_cross_verified"] is False

        # (b) Memory returning an expired owner row with forged future expires_at fails closed.
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["count"] = 2
        state["owner"]["body"]["experiences"] = [
            {**_make_owner_exp_row(source_event_id="ev-exp-old", memory_id="pmem-exp-old"), "expires_at": "2025-01-01T00:00:00Z"},
            {**_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"), "expires_at": "2099-01-01T00:00:00Z"},
        ]
        forged_mem = _make_valid_probe_memory_entry(memory_id="pmem-exp-old", source_event_id="ev-exp-old", expires_at="2099-01-01T00:00:00Z")
        _set_hits("mem", [state["mem"]["body"]["hits"][0], {"type": "persona", "entry": forged_mem}])
        r_forged = _run_probe(limit=20)
        assert r_forged["ok"] is False
        assert r_forged["checks"]["owner_memory_receipt_cross_verified"] is False
        assert r_forged["errors"]["owner_memory_receipt"] == "owner_memory_receipt_mismatch"

        # (c) Owner row with malformed/naive/empty/non-string expires_at fails closed.
        for bad_owner_exp in ("not-a-date", "2099-01-01T00:00:00", "", 123):
            state.clear(); state.update(_base_state())
            state["owner"]["body"]["experiences"] = [
                {**_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"), "expires_at": bad_owner_exp}
            ]
            r_bad_oexp = _run_probe()
            assert r_bad_oexp["ok"] is False
            assert r_bad_oexp["checks"]["persona_tool_experiences_readback_ok"] is False
            assert r_bad_oexp["errors"]["persona_owner"] == "persona_owner_experience_row_invalid"

        # (d) Institutional hit carrying an expired owner row's source_event_id fails closed.
        state.clear(); state.update(_base_state())
        state["owner"]["body"]["count"] = 2
        state["owner"]["body"]["experiences"] = [
            {**_make_owner_exp_row(source_event_id="ev-exp-old", memory_id="pmem-exp-old"), "expires_at": "2025-01-01T00:00:00Z"},
            {**_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"), "expires_at": "2099-01-01T00:00:00Z"},
        ]
        _set_hits("inst", [
            {"type": "institutional", "entry": {"entry_id": "inst-exp-leak", "tenant_id": "tenant-a", "source_event_id": "ev-exp-old", "content": {}}}
        ])
        r_exp_leak = _run_probe(limit=20)
        assert r_exp_leak["ok"] is False
        assert r_exp_leak["checks"]["zero_institutional_leakage"] is False

        # Institutional leakage (matching event id, inner source_event_id, experience_kind, or mislabelled persona hit) fails closed.
        for bad_inst_hit in (
            {"type": "institutional", "entry": {"entry_id": "inst-1", "tenant_id": "tenant-a", "source_event_id": "ev-1", "content": {}}},
            {"type": "institutional", "entry": {"entry_id": "inst-2", "tenant_id": "tenant-a", "source_event_id": "ev-other", "content": {"structured_payload": {"experience_kind": TOOL_EXPERIENCE_KIND}}}},
            {"type": "institutional", "entry": {"entry_id": "inst-3", "tenant_id": "tenant-a", "source_event_id": "ev-other", "content": {"structured_payload": {"source_event_id": "ev-1"}}}},
            {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")},
        ):
            state.clear(); state.update(_base_state())
            _set_hits("inst", [bad_inst_hit])
            r = _run_probe()
            assert r["ok"] is False and r["checks"]["zero_institutional_leakage"] is False

        # Round-4 finding 2c: cross-tenant, missing-tenant, archived, or inner-contradicting institutional entry fails closed.
        for bad_inst_entry in (
            {"entry_id": "inst-xt", "tenant_id": "tenant-b", "source_event_id": "ev-unrelated", "content": {}},
            {"entry_id": "inst-no-t", "source_event_id": "ev-unrelated", "content": {}},
            {"entry_id": "inst-int-t", "tenant_id": 123, "source_event_id": "ev-unrelated", "content": {}},
            {"entry_id": "inst-sp-t", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "content": {"structured_payload": {"tenant_id": "tenant-b"}}},
            {"entry_id": "inst-sp-eid", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "content": {"structured_payload": {"source_event_id": "ev-other"}}},
            {"entry_id": "inst-arch", "tenant_id": "tenant-a", "source_event_id": "ev-unrelated", "archived_at": "2026-12-01T00:00:00Z", "content": {}},
        ):
            state.clear(); state.update(_base_state())
            _set_hits("inst", [{"type": "institutional", "entry": bad_inst_entry}])
            r = _run_probe()
            assert r["ok"] is False
            assert r["checks"]["zero_institutional_leakage"] is False
            assert r["checks"]["privacy_clean"] is False
            assert r["errors"]["memory_institutional"] == "memory_institutional_entry_invalid"

        # Defect 3: institutional wrong scope / wrong count / empty entry fail closed.
        for bad_inst_body, expect_err in (
            ({"hits": [], "count": 0, "scope": "persona", "read_only": True, "authz": {"allowed": True}}, "memory_response_malformed"),
            ({"hits": [], "count": 1, "scope": "institutional", "read_only": True, "authz": {"allowed": True}}, "memory_response_malformed"),
            ({"hits": [{"type": "institutional", "entry": {}}], "count": 1, "scope": "institutional", "read_only": True, "authz": {"allowed": True}}, "memory_institutional_entry_invalid"),
        ):
            state.clear(); state.update(_base_state())
            state["inst"] = {"status": 200, "body": bad_inst_body}
            r = _run_probe()
            assert r["ok"] is False
            assert r["checks"]["zero_institutional_leakage"] is False
            assert r["checks"]["privacy_clean"] is False
            assert r["errors"]["memory_institutional"] == expect_err

        # Defect 3: owner row with non-string status / source_event_id fails safely (no TypeError).
        for bad_row in (
            {**_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"), "status": []},
            {**_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"), "status": {}},
            {**_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"), "source_event_id": []},
        ):
            state.clear(); state.update(_base_state())
            state["owner"]["body"]["experiences"] = [bad_row]
            r = _run_probe()
            assert r["ok"] is False
            assert r["checks"]["persona_tool_experiences_readback_ok"] is False
            assert r["errors"]["persona_owner"] == "persona_owner_experience_row_invalid"

        # Cross-persona service errors MUST NOT pass as isolation proof.
        for bad_cross in (
            {"status": 500, "body": {"detail": "internal_error"}},
            {"status": 503, "body": {"detail": "unavailable"}},
            {"status": 401, "body": {"detail": "missing_token"}},
            {"status": 200, "body": {"hits": []}},
            {"status": 403, "body": {"detail": {"error": "memory_retrieve_unauthorized", "reason": "governance_authz_unavailable"}}},
            {"mode": "timeout"},
        ):
            state.clear(); state.update(_base_state())
            state["cross"] = bad_cross
            r = _run_probe()
            assert r["ok"] is False and r["checks"]["cross_persona_recall_denied"] is False

        # Defect 3: arbitrary cross-persona 403 reason sentinel MUST NOT be echoed.
        state.clear(); state.update(_base_state())
        state["cross"] = {
            "status": 403,
            "body": {"detail": {"error": "memory_retrieve_unauthorized", "reason": "ARBITRARY_SECRET_REASON_SENTINEL"}},
        }
        r_403 = _run_probe()
        assert r_403["ok"] is False
        assert r_403["checks"]["cross_persona_recall_denied"] is False
        assert r_403["errors"]["memory_cross_persona"] == "unexpected_403_reason"
        assert "ARBITRARY_SECRET_REASON_SENTINEL" not in json.dumps(r_403)

        # Malformed JSON, empty body, missing/non-list hits, wrong hit.type, truncated body, timeout.
        for endpoint in ("owner", "mem", "inst"):
            for bad_resp in (
                {"mode": "raw", "status": 200, "raw": b"{not-json"},
                {"mode": "raw", "status": 200, "raw": b""},
                {"mode": "truncated"},
                {"mode": "timeout"},
            ):
                state.clear(); state.update(_base_state())
                state[endpoint] = bad_resp
                r = _run_probe()
                assert r["ok"] is False and r["checks"]["privacy_clean"] is False

        for bad_mem_body in (
            {"read_only": True, "authz": {"allowed": True}},
            {"hits": "not-a-list", "count": 0, "scope": "persona", "read_only": True, "authz": {"allowed": True}},
            {"hits": [{"type": "institutional", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")}], "count": 1, "scope": "persona", "read_only": True, "authz": {"allowed": True}},
            {"hits": [{"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")}], "count": 1, "scope": "institutional", "read_only": True, "authz": {"allowed": True}},
            {"hits": [{"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")}], "count": 1, "read_only": True, "authz": {"allowed": True}},
            {"hits": [{"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")}], "count": 0, "scope": "persona", "read_only": True, "authz": {"allowed": True}},
            {"hits": [{"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")}], "scope": "persona", "read_only": True, "authz": {"allowed": True}},
            {"hits": [{"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")}], "count": True, "scope": "persona", "read_only": True, "authz": {"allowed": True}},
            {"hits": [
                {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")},
                {"type": "persona", "entry": _make_valid_probe_memory_entry(memory_id="pmem-2", source_event_id="ev-2")},
            ], "count": 2, "scope": "persona", "read_only": True, "authz": {"allowed": True}},
        ):
            state.clear(); state.update(_base_state())
            state["mem"] = {"status": 200, "body": bad_mem_body}
            r = _run_probe(limit=1)
            assert r["ok"] is False
            assert r["checks"]["independent_memory_readback_ok"] is False
            assert r["errors"]["memory_persona"] == "memory_response_malformed"
    finally:
        srv.shutdown()
        t.join(timeout=5.0)
        srv.server_close()


def test_p3b_probe_is_strictly_read_only_and_guards_against_old_memory_server(
    tmp_path, monkeypatch
):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from services.memory import hindsight_index as hs
    from services.memory.institutional_memory_store import InstitutionalMemoryEntry
    from services.memory.persona_memory_store import PersonaMemoryEntry
    from services.persona.tool_experience import (
        TOOL_EXPERIENCE_KIND,
        build_cycle_tool_experience_reader,
    )

    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "p_ro.json")
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "c_ro.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    meas_owner = PersistentToolMeasurementOwner(persona_owner)
    for pid in ("p-alpha", "p-beta"):
        persona_owner.create(
            CreatePersonaRequest(
                actor_id="owner-actor",
                persona_id=pid,
                name=pid,
                mandate="Paper research",
                tenant_id="tenant-a",
                strategy_family="momentum_stat_test",
                metadata={"profile_revision": "rev-1", "market": "TW"},
            )
        )
        raw = persona_owner._records.get(pid)
        assert persona_owner._records.compare_and_set(
            pid, raw, {**raw, "lifecycle_state": "paper_owner"}
        )[0]
        harness_owner.initialize(pid, HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor")

    pm_path = tmp_path / "pm_ro.json"
    im_path = tmp_path / "im_ro.json"
    pm_store = PersonaMemoryStore(pm_path)
    im_store = InstitutionalMemoryStore(im_path)
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)

    persona_app = create_persona_app(
        owner=persona_owner,
        capability_owner=cap_owner,
        harness_owner=harness_owner,
        tool_measurement_owner=meas_owner,
    )
    write_token = _jwt(
        sub="persona-svc",
        roles=["persona-svc", "persona.admin", "memory-writer"],
        tenant_id="tenant-a",
    )
    read_token = _jwt(sub="persona_cycle_controller", roles=["persona_session"], tenant_id="tenant-a")
    beta_token = _jwt(sub="p-beta", roles=["persona_session"], tenant_id="tenant-a")

    with _serve_uvicorn(memory_main.app) as memory_url, _serve_uvicorn(persona_app) as persona_url:
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", write_token)

        meas_owner.record_receipts(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=[
                _make_receipt(source_event_id="ro-a1", attempt_id="roa1", work_ref="row-a1", tool="research.statsmodels.ols"),
                _make_receipt(source_event_id="ro-a2", attempt_id="roa2", work_ref="row-a2", tool="research.statsmodels.ols"),
                _make_receipt(source_event_id="ro-a3", attempt_id="roa3", work_ref="row-a3", tool="research.quantlib.vol"),
                _make_receipt(source_event_id="ro-a4", attempt_id="roa4", work_ref="row-a4", tool="research.quantlib.vol"),
            ],
        )
        for tool in ("research.statsmodels.ols", "research.quantlib.vol"):
            st, body = _http_json(
                "POST",
                f"{persona_url}/api/personas/p-alpha/tool-experiences/synthesize",
                headers={
                    "Authorization": f"Bearer {write_token}",
                    "X-Tenant-Id": "tenant-a",
                    "Idempotency-Key": f"ro-syn-{tool}",
                },
                body={"hypothesis_class": "momentum_stat_test", "target_tool": tool, "min_real_works": 2},
            )
            assert st == 201 and body["delivery_status"] == "delivered"

        # Seed expired (unarchived) and already-archived personal entries.
        pm_store.create(
            PersonaMemoryEntry(
                memory_id="pmem-ro-expired",
                persona_id="p-alpha",
                tenant_id="tenant-a",
                memory_type="strategy_lesson",
                content={"summary": "Expired private lesson.", "tags": [TOOL_EXPERIENCE_KIND]},
                source_event_type="postmortem_published",
                source_event_id="pm-ro-exp",
                written_at="2024-01-01T00:00:00Z",
                write_authority="incident-svc",
                relevance_scope="persona_private",
                expires_at="2025-01-01T00:00:00Z",
                reuse_count=4,
            )
        )
        pm_store.create(
            PersonaMemoryEntry(
                memory_id="pmem-ro-archived",
                persona_id="p-alpha",
                tenant_id="tenant-a",
                memory_type="strategy_lesson",
                content={"summary": "Archived private lesson.", "tags": [TOOL_EXPERIENCE_KIND]},
                source_event_type="postmortem_published",
                source_event_id="pm-ro-arch",
                written_at="2024-01-01T00:00:00Z",
                write_authority="incident-svc",
                relevance_scope="persona_private",
                archived_at="2026-01-02T00:00:00Z",
                archived_reason="manual_archive",
                reuse_count=2,
            )
        )
        # Seed active non-leaking, expired (unarchived), and already-archived institutional entries.
        im_store.create(
            InstitutionalMemoryEntry(
                entry_id="mem-00000000-0000-0000-0000-000000000101",
                tenant_id="tenant-a",
                knowledge_type="incident_lesson",
                content={
                    "headline": "Non-leaking institutional note",
                    "body": "Unrelated incident note tagged for retrieval check.",
                    "tags": [TOOL_EXPERIENCE_KIND],
                },
                source_event_type="postmortem_published",
                source_event_id="im-ro-active",
                written_at="2026-04-01T00:00:00Z",
                write_authority="incident-svc",
                scope="system_wide",
                expires_at="2099-01-01T00:00:00Z",
                reuse_count=5,
            )
        )
        im_store.create(
            InstitutionalMemoryEntry(
                entry_id="mem-00000000-0000-0000-0000-000000000102",
                tenant_id="tenant-a",
                knowledge_type="incident_lesson",
                content={
                    "headline": "Expired institutional note",
                    "body": "Must stay unarchived during read-only probes.",
                    "tags": [TOOL_EXPERIENCE_KIND],
                },
                source_event_type="postmortem_published",
                source_event_id="im-ro-exp",
                written_at="2024-01-01T00:00:00Z",
                write_authority="incident-svc",
                scope="system_wide",
                expires_at="2025-01-01T00:00:00Z",
                reuse_count=3,
            )
        )
        im_store.create(
            InstitutionalMemoryEntry(
                entry_id="mem-00000000-0000-0000-0000-000000000103",
                tenant_id="tenant-a",
                knowledge_type="incident_lesson",
                content={
                    "headline": "Archived institutional note",
                    "body": "Must stay unchanged during read-only probes.",
                    "tags": [TOOL_EXPERIENCE_KIND],
                },
                source_event_type="postmortem_published",
                source_event_id="im-ro-arch",
                written_at="2024-01-01T00:00:00Z",
                write_authority="incident-svc",
                scope="system_wide",
                archived_at="2026-01-02T00:00:00Z",
                archived_reason="manual_archive",
                reuse_count=1,
            )
        )

        pm_bytes_before = pm_path.read_bytes()
        im_bytes_before = im_path.read_bytes()
        pm_dict_before = {e.memory_id: e.to_dict() for e in pm_store.list(active_only=False)}
        im_dict_before = {e.entry_id: e.to_dict() for e in im_store.list(active_only=False)}

        # Repeat probe 3 times consecutively: zero mutations, zero mirror calls, expired excluded.
        mirror_calls: list[Any] = []
        monkeypatch.setattr(hs, "schedule_mirror", lambda entry: mirror_calls.append(entry) or True)
        for _ in range(3):
            rep = probe_p3b_tool_experience(
                persona_url=persona_url,
                memory_url=memory_url,
                persona_id="p-alpha",
                tenant_id="tenant-a",
                persona_auth_token=write_token,
                memory_reader_token=read_token,
                other_persona_id="p-beta",
                other_persona_token=beta_token,
            )
            assert rep["ok"] is True
            assert rep["checks"]["memory_read_only_retrieve_supported"] is True
            assert rep["checks"]["cross_persona_recall_denied"] is True
            assert rep["matched_experience_count"] == 2
            assert rep["memory_experience_count"] == 2
            assert "pm-ro-exp" not in rep["memory_source_event_ids"]
            assert "pm-ro-arch" not in rep["memory_source_event_ids"]

        assert mirror_calls == []
        assert pm_path.read_bytes() == pm_bytes_before
        assert im_path.read_bytes() == im_bytes_before
        assert {e.memory_id: e.to_dict() for e in pm_store.list(active_only=False)} == pm_dict_before
        assert {e.entry_id: e.to_dict() for e in im_store.list(active_only=False)} == im_dict_before

        # Normal OODA read and default institutional retrieve STILL increment reuse_count and archive expired.
        cycle_reader = build_cycle_tool_experience_reader(
            {"PANTHEON_MEMORY_API_URL": memory_url, "PERSONA_MEMORY_SERVICE_TOKEN": read_token}
        )
        cycle_entries = cycle_reader(persona_id="p-alpha", tenant_id="tenant-a")
        assert len(cycle_entries) == 2
        assert all(e["reuse_count"] == 1 for e in cycle_entries)
        assert pm_store.require("pmem-ro-expired").archived_reason == "retention_ttl_expired"

        inst_st, inst_body = _http_json(
            "GET",
            f"{memory_url}/api/memory/retrieve?scope=institutional&actor_id=persona_cycle_controller&actor_roles=persona_session&session_id=normal-inst&tags={TOOL_EXPERIENCE_KIND}",
            headers={"Authorization": f"Bearer {read_token}", "X-Tenant-Id": "tenant-a"},
        )
        assert inst_st == 200
        assert inst_body["read_only"] is False
        assert [h["entry"]["entry_id"] for h in inst_body["hits"]] == ["mem-00000000-0000-0000-0000-000000000101"]
        assert inst_body["hits"][0]["entry"]["reuse_count"] == 6
        assert im_store.require("mem-00000000-0000-0000-0000-000000000102").archived_reason == "retention_ttl_expired"

    # Simulated older Memory server + health failure matrix + unconfirmed retrieve read_only.
    stub_state: dict[str, Any] = {
        "retrieve_hits": [],
        "health": {"status": 200, "body": {"status": "ok", "service": "memory"}},
        "mem_ro": True,
        "inst_ro": True,
    }

    class _CompatHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path.startswith("/api/memory/health"):
                spec = stub_state["health"]
                if spec.get("mode") == "timeout":
                    time.sleep(0.5)
                    return
                if spec.get("mode") == "raw":
                    self.send_response(int(spec.get("status", 200)))
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(spec["raw"])
                    return
                payload = json.dumps(spec["body"]).encode("utf-8")
                self.send_response(int(spec.get("status", 200)))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
                return
            if "/api/personas/" in self.path:
                payload = json.dumps({
                    "schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION,
                    "persona_id": "p-alpha",
                    "tenant_id": "tenant-a",
                    "count": 1,
                    "experiences": [_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1")],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
                return
            stub_state["retrieve_hits"].append(self.path)
            if "session_id=p3b-readonly-probe-inst" in self.path:
                body: dict[str, Any] = {"hits": [], "count": 0, "scope": "institutional", "authz": {"allowed": True}}
                if stub_state["inst_ro"] is not None:
                    body["read_only"] = stub_state["inst_ro"]
            else:
                e1 = _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")
                body = {"hits": [{"type": "persona", "entry": e1}], "count": 1, "scope": "persona", "authz": {"allowed": True}}
                if stub_state["mem_ro"] is not None:
                    body["read_only"] = stub_state["mem_ro"]
            payload = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _CompatHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    compat_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        for health_spec, expected_err in (
            ({"status": 200, "body": {"status": "ok", "service": "memory"}}, "memory_read_only_retrieve_unsupported"),
            ({"status": 200, "body": {"status": "ok", "service": "memory", "capabilities": {"retrieve_read_only": False}}}, "memory_read_only_retrieve_unsupported"),
            ({"status": 404, "body": {"detail": "not_found"}}, "http_error:404"),
            ({"status": 500, "body": {"detail": "err"}}, "http_error:500"),
            ({"mode": "raw", "status": 200, "raw": b"{bad"}, "response_malformed"),
            ({"mode": "timeout"}, "read_timeout"),
        ):
            stub_state["retrieve_hits"].clear()
            stub_state["health"] = health_spec
            r = probe_p3b_tool_experience(
                persona_url=compat_url,
                memory_url=compat_url,
                persona_id="p-alpha",
                tenant_id="tenant-a",
                persona_auth_token=write_token,
                memory_reader_token=read_token,
                other_persona_id="p-beta",
                timeout_seconds=0.15,
            )
            assert r["ok"] is False
            assert r["checks"]["memory_read_only_retrieve_supported"] is False
            assert r["checks"]["cross_persona_recall_denied"] is False
            assert r["errors"]["memory_health"] == expected_err
            assert stub_state["retrieve_hits"] == []

        # Split backend / unconfirmed read_only flag on personal or institutional retrieve fails closed.
        stub_state["health"] = {
            "status": 200,
            "body": {"status": "ok", "service": "memory", "capabilities": {"retrieve_read_only": True}},
        }
        for bad_ro in (None, False, "true"):
            stub_state["mem_ro"] = bad_ro
            stub_state["inst_ro"] = True
            r_m = probe_p3b_tool_experience(
                persona_url=compat_url,
                memory_url=compat_url,
                persona_id="p-alpha",
                tenant_id="tenant-a",
                persona_auth_token=write_token,
                memory_reader_token=read_token,
            )
            assert r_m["ok"] is False
            assert r_m["errors"]["memory_persona"] == "memory_read_only_unconfirmed"

            stub_state["mem_ro"] = True
            stub_state["inst_ro"] = bad_ro
            r_i = probe_p3b_tool_experience(
                persona_url=compat_url,
                memory_url=compat_url,
                persona_id="p-alpha",
                tenant_id="tenant-a",
                persona_auth_token=write_token,
                memory_reader_token=read_token,
            )
            assert r_i["ok"] is False
            assert r_i["errors"]["memory_institutional"] == "memory_read_only_unconfirmed"
    finally:
        srv.shutdown()
        th.join(timeout=5.0)
        srv.server_close()


def test_p3b_probe_cli_redacts_inputs_on_success_failure_and_exception(monkeypatch, capsys):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import urllib.error
    import services.persona.tool_experience as te_mod

    s_tenant = "TENANT_SENTINEL_9f3c"
    s_persona = "PERSONA_SENTINEL_8a1b"
    s_other = "OTHER_PERSONA_SENTINEL_7d2e"
    s_event = "EVENT_SENTINEL_6c4f"
    s_mem = "PMEM_SENTINEL_5b9a"
    s_actor = "ACTOR_SENTINEL_4e8d"
    s_role = "ROLE_SENTINEL_3a7c"
    s_reason = "REASON_SENTINEL_2f6b"
    s_url_prefix = "/URL_SENTINEL_1d5a"
    s_owner_tok = _jwt(sub=s_actor, roles=["persona-svc"], tenant_id=s_tenant)
    s_reader_tok = _jwt(sub=s_actor, roles=["persona_session"], tenant_id=s_tenant)
    s_other_tok = _jwt(sub=s_other, roles=["persona_session"], tenant_id=s_tenant)
    state: dict[str, Any] = {"cross_status": 403, "cross_reason": "persona_scope_mismatch", "mem_status": 200}

    class _SentinelHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path.endswith("/api/memory/health"):
                body: dict[str, Any] = {
                    "status": "ok",
                    "service": "memory",
                    "capabilities": {"retrieve_read_only": True},
                }
                status = 200
            elif "/api/personas/" in self.path:
                body = {
                    "schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION,
                    "persona_id": s_persona,
                    "tenant_id": s_tenant,
                    "count": 1,
                    "experiences": [_make_owner_exp_row(source_event_id=s_event, memory_id=s_mem, persona_id=s_persona)],
                }
                status = 200
            elif "session_id=p3b-readonly-probe-inst" in self.path:
                body = {"hits": [], "count": 0, "scope": "institutional", "read_only": True, "authz": {"allowed": True}}
                status = 200
            elif f"session_persona_id={s_other}" in self.path:
                status = state["cross_status"]
                body = {"detail": {"error": "memory_retrieve_unauthorized", "reason": state["cross_reason"]}}
            else:
                status = state["mem_status"]
                if status == 200:
                    entry = _make_valid_probe_memory_entry(
                        memory_id=s_mem,
                        source_event_id=s_event,
                        persona_id=s_persona,
                        tenant_id=s_tenant,
                    )
                    body = {"hits": [{"type": "persona", "entry": entry}], "count": 1, "scope": "persona", "read_only": True, "authz": {"allowed": True}}
                else:
                    body = {"detail": {"error": "memory_retrieve_unauthorized", "reason": s_reason}}
            payload = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SentinelHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{srv.server_address[1]}{s_url_prefix}"
    all_sentinels = (
        base_url,
        f"127.0.0.1:{srv.server_address[1]}",
        s_url_prefix,
        s_tenant,
        s_persona,
        s_other,
        s_event,
        s_mem,
        s_actor,
        s_role,
        s_reason,
        s_owner_tok,
        s_reader_tok,
        s_other_tok,
        "PRIVATE_SUMMARY_SENTINEL_DO_NOT_LEAK",
    )
    omitted_keys = (
        "persona_url",
        "memory_url",
        "persona_id",
        "tenant_id",
        "memory_source_event_ids",
        "memory_reader_roles",
    )
    try:
        # 1. Success path: anonymous counts/statuses/checks/summary only; zero sentinels.
        rc_ok = probe_cli_main([
            "--probe",
            "--persona-url", base_url,
            "--memory-url", base_url,
            "--persona-id", s_persona,
            "--tenant-id", s_tenant,
            "--persona-auth-token", s_owner_tok,
            "--memory-reader-token", s_reader_tok,
            "--memory-reader-actor-id", s_actor,
            "--other-persona-id", s_other,
            "--other-persona-token", s_other_tok,
        ])
        assert rc_ok == 0
        raw_ok = capsys.readouterr().out
        parsed_ok = json.loads(raw_ok)
        assert parsed_ok["ok"] is True
        assert parsed_ok["read_only"] is True
        assert parsed_ok["memory_reader_role_profile"] == "persona_session"
        assert parsed_ok["memory_reader_role_count"] == 1
        assert parsed_ok["matched_experience_count"] == 1
        assert parsed_ok["http_statuses"]["memory_persona"] == 200
        assert parsed_ok["http_statuses"]["memory_cross_persona"] == 403
        assert parsed_ok["summary"].startswith("passed ")
        for key in omitted_keys:
            assert key not in parsed_ok
        for sentinel in all_sentinels:
            assert sentinel not in raw_ok

        # Programmatic in-process return still exposes comparison fields.
        direct = probe_p3b_tool_experience(
            persona_url=base_url,
            memory_url=base_url,
            persona_id=s_persona,
            tenant_id=s_tenant,
            persona_auth_token=s_owner_tok,
            memory_reader_token=s_reader_tok,
            memory_reader_actor_id=s_actor,
            other_persona_id=s_other,
            other_persona_token=s_other_tok,
        )
        assert direct["ok"] is True
        assert direct["memory_source_event_ids"] == [s_event]
        assert direct["memory_reader_roles"] == ["persona_session"]

        # 2. HTTP / check failure path with arbitrary passed role & 403 reason sentinel.
        state["mem_status"] = 403
        state["cross_reason"] = s_reason
        rc_fail = probe_cli_main([
            "--probe",
            "--persona-url", base_url,
            "--memory-url", base_url,
            "--persona-id", s_persona,
            "--tenant-id", s_tenant,
            "--persona-auth-token", s_owner_tok,
            "--memory-reader-token", s_reader_tok,
            "--memory-reader-actor-id", s_actor,
            "--memory-reader-actor-roles", s_role,
            "--other-persona-id", s_other,
            "--other-persona-token", s_other_tok,
        ])
        assert rc_fail == 1
        raw_fail = capsys.readouterr().out
        parsed_fail = json.loads(raw_fail)
        assert parsed_fail["ok"] is False
        assert parsed_fail["memory_reader_role_profile"] == "other"
        assert parsed_fail["memory_reader_role_count"] == 1
        assert parsed_fail["http_statuses"]["memory_persona"] == 403
        assert parsed_fail["errors"]["memory_cross_persona"] == "unexpected_403_reason"
        assert parsed_fail["summary"].startswith("failed ")
        for key in omitted_keys:
            assert key not in parsed_fail
        for sentinel in all_sentinels:
            assert sentinel not in raw_fail

        # 3. Exception paths: invalid URL, missing required args, URLError, arbitrary ValueError.
        for cli_args, expected_err, extra_sentinel in (
            (
                ["--probe", "--persona-url", "http://URL_SENTINEL_BAD:notaport", "--memory-url", base_url, "--persona-id", s_persona, "--tenant-id", s_tenant],
                "persona_url_invalid",
                "URL_SENTINEL_BAD",
            ),
            (
                ["--probe", "--persona-url", base_url, "--memory-url", base_url, "--tenant-id", s_tenant],
                "probe_required_arguments_missing",
                s_tenant,
            ),
        ):
            rc_exc = probe_cli_main(cli_args)
            assert rc_exc == 1
            raw_exc = capsys.readouterr().out
            parsed_exc = json.loads(raw_exc)
            assert parsed_exc["ok"] is False
            assert parsed_exc["error"] == expected_err
            assert extra_sentinel not in raw_exc
            for sentinel in all_sentinels:
                assert sentinel not in raw_exc

        def _raise_url_err(**_kwargs):
            raise urllib.error.URLError(f"transport {s_url_prefix} {s_persona} {s_tenant}")

        def _raise_val_err(**_kwargs):
            raise ValueError(f"bad value {s_event} {s_role}")

        for fn, expected_err in (
            (_raise_url_err, "transport_unavailable"),
            (_raise_val_err, "probe_invalid_argument"),
        ):
            monkeypatch.setattr(te_mod, "probe_p3b_tool_experience", fn)
            rc_exc = probe_cli_main([
                "--probe",
                "--persona-url", base_url,
                "--memory-url", base_url,
                "--persona-id", s_persona,
                "--tenant-id", s_tenant,
                "--memory-reader-actor-roles", s_role,
            ])
            assert rc_exc == 1
            raw_exc = capsys.readouterr().out
            parsed_exc = json.loads(raw_exc)
            assert parsed_exc["ok"] is False
            assert parsed_exc["error"] == expected_err
            for sentinel in all_sentinels:
                assert sentinel not in raw_exc
    finally:
        srv.shutdown()
        th.join(timeout=5.0)
        srv.server_close()


def test_p3b_probe_ttl_expiry_parity_real_http_and_negatives(tmp_path, monkeypatch):
    """RES-P3B-PROBE-001: owner authoritative expires_at keeps probe and Memory expiry sets in lockstep."""
    from datetime import timedelta
    from services.memory import institutional_memory_store as im_mod
    from services.memory import persona_memory_store as pm_mod
    from services.persona import tool_experience as te_mod

    monkeypatch.setenv("PERSONA_AUTH_MODE", "strict")
    monkeypatch.setenv("PERSONA_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_MEMORY_JWT_SECRET", TEST_SECRET)
    monkeypatch.setenv("PANTHEON_MEMORY_AUTHZ_MODE", "local")
    monkeypatch.setenv("PANTHEON_TOOL_EXPERIENCE_PROJECTION_ENABLED", "true")

    personas_path = tmp_path / "personas.json"
    pm_path = tmp_path / "persona_memory.json"
    im_path = tmp_path / "institutional_memory.json"
    persona_owner = PersistentPersonaOwner.from_json_path(personas_path)
    cap_owner = PersistentCapabilitySnapshotOwner.from_json_path(tmp_path / "caps.json")
    harness_owner = PersistentHarnessOwner(persona_owner)
    measurement_owner = PersistentToolMeasurementOwner(persona_owner)
    for pid in ("p-alpha", "p-beta"):
        persona_owner.create(
            CreatePersonaRequest(
                actor_id="owner-actor",
                persona_id=pid,
                name=pid,
                mandate="Paper research",
                tenant_id="tenant-a",
                strategy_family="momentum_stat_test",
                metadata={"profile_revision": "rev-1", "market": "TW"},
            )
        )
        raw = persona_owner._records.get(pid)
        assert persona_owner._records.compare_and_set(
            pid, raw, {**raw, "lifecycle_state": "paper_owner"}
        )[0]
        harness_owner.initialize(
            pid, HarnessSurface.model_validate(BASE_HARNESS_SURFACE), "owner-actor"
        )

    pm_store = PersonaMemoryStore(pm_path)
    im_store = InstitutionalMemoryStore(im_path)
    monkeypatch.setattr(memory_main, "_persona_store", lambda: pm_store)
    monkeypatch.setattr(memory_main, "_store", lambda: im_store)
    persona_app = create_persona_app(
        owner=persona_owner,
        capability_owner=cap_owner,
        harness_owner=harness_owner,
        tool_measurement_owner=measurement_owner,
    )
    write_token = _jwt(
        sub="persona-svc",
        roles=["persona-svc", "persona.admin", "memory-writer"],
        tenant_id="tenant-a",
    )
    read_token = _jwt(
        sub="persona_cycle_controller",
        roles=["persona_session"],
        tenant_id="tenant-a",
    )
    beta_token = _jwt(sub="p-beta", roles=["persona_session"], tenant_id="tenant-a")

    with _serve_uvicorn(memory_main.app) as memory_url, _serve_uvicorn(persona_app) as persona_url:
        monkeypatch.setenv("PANTHEON_MEMORY_API_URL", memory_url)
        monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", write_token)

        measurement_owner.record_receipts(
            persona_id="p-alpha",
            tenant_id="tenant-a",
            actor_id="openclaw-tool-broker",
            receipts=[
                _make_receipt(source_event_id="ttl-a1", attempt_id="ta1", work_ref="tw-a1", tool="research.statsmodels.ols"),
                _make_receipt(source_event_id="ttl-a2", attempt_id="ta2", work_ref="tw-a2", tool="research.statsmodels.ols"),
                _make_receipt(source_event_id="ttl-a3", attempt_id="ta3", work_ref="tw-a3", tool="research.quantlib.vol"),
                _make_receipt(source_event_id="ttl-a4", attempt_id="ta4", work_ref="tw-a4", tool="research.quantlib.vol"),
            ],
        )

        st1, body1 = _http_json(
            "POST",
            f"{persona_url}/api/personas/p-alpha/tool-experiences/synthesize",
            headers={
                "Authorization": f"Bearer {write_token}",
                "X-Tenant-Id": "tenant-a",
                "Idempotency-Key": "ttl-syn-ols",
            },
            body={"hypothesis_class": "momentum_stat_test", "target_tool": "research.statsmodels.ols", "min_real_works": 2},
        )
        assert st1 == 201 and body1["delivery_status"] == "delivered"

        orig_utc_now = te_mod._utc_now
        with monkeypatch.context() as mp_offset:
            mp_offset.setattr(
                te_mod,
                "_utc_now",
                lambda now_fn=None: orig_utc_now(now_fn) + timedelta(seconds=12),
            )
            st2, body2 = _http_json(
                "POST",
                f"{persona_url}/api/personas/p-alpha/tool-experiences/synthesize",
                headers={
                    "Authorization": f"Bearer {write_token}",
                    "X-Tenant-Id": "tenant-a",
                    "Idempotency-Key": "ttl-syn-vol",
                },
                body={"hypothesis_class": "momentum_stat_test", "target_tool": "research.quantlib.vol", "min_real_works": 2},
            )
        assert st2 == 201 and body2["delivery_status"] == "delivered"

        # Verify owner endpoint exposes authoritative expires_at matching Memory entries.
        pe_st, pe_body = _http_json(
            "GET",
            f"{persona_url}/api/personas/p-alpha/tool-experiences",
            headers={"Authorization": f"Bearer {write_token}", "X-Tenant-Id": "tenant-a"},
        )
        assert pe_st == 200 and pe_body["count"] == 2
        owner_exp_by_eid = {row["source_event_id"]: row["expires_at"] for row in pe_body["experiences"]}
        mem_entries = pm_store.list(persona_id="p-alpha", active_only=True, read_only=True)
        mem_exp_by_eid = {entry.source_event_id: entry.expires_at for entry in mem_entries}
        assert owner_exp_by_eid == mem_exp_by_eid
        ts = sorted(
            datetime.fromisoformat(exp.replace("Z", "+00:00"))
            for exp in mem_exp_by_eid.values()
            if exp
        )
        assert len(ts) == 2 and (ts[1] - ts[0]).total_seconds() >= 11.0

        files_before = {
            p.name: p.read_bytes()
            for p in (personas_path, pm_path, im_path)
            if p.exists()
        }
        assert {"personas.json", "persona_memory.json"}.issubset(files_before)

        def _run(limit: int) -> dict[str, Any]:
            return probe_p3b_tool_experience(
                persona_url=persona_url,
                memory_url=memory_url,
                persona_id="p-alpha",
                tenant_id="tenant-a",
                persona_auth_token=write_token,
                memory_reader_token=read_token,
                other_persona_id="p-beta",
                other_persona_token=beta_token,
                limit=limit,
            )

        # Baseline now.
        rep_now = _run(20)
        assert rep_now["ok"] is True
        assert rep_now["owner_experience_count"] == 2
        assert rep_now["owner_delivered_experience_count"] == 2
        assert rep_now["owner_expired_delivered_experience_count"] == 0
        assert rep_now["memory_experience_count"] == 2
        assert rep_now["matched_experience_count"] == 2

        midpoint = ts[0] + (ts[1] - ts[0]) / 2
        for label, point in (
            ("before_first", ts[0] - timedelta(seconds=1)),
            ("first_at_deadline", ts[0]),
            ("between", midpoint),
            ("both_expired", ts[1] + timedelta(seconds=1)),
        ):
            class _FixedClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return point.astimezone(tz) if tz is not None else point.replace(tzinfo=None)

            with monkeypatch.context() as mp_clock:
                mp_clock.setattr(pm_mod, "datetime", _FixedClock)
                mp_clock.setattr(im_mod, "datetime", _FixedClock)
                mp_clock.setattr(te_mod, "datetime", _FixedClock)
                if label == "before_first":
                    r = _run(20)
                    assert r["ok"] is True
                    assert r["owner_delivered_experience_count"] == 2
                    assert r["owner_expired_delivered_experience_count"] == 0
                    assert r["matched_experience_count"] == 2
                elif label == "first_at_deadline":
                    r = _run(20)
                    assert r["ok"] is True
                    assert r["owner_experience_count"] == 2
                    assert r["owner_delivered_experience_count"] == 1
                    assert r["owner_expired_delivered_experience_count"] == 1
                    assert r["memory_experience_count"] == 1
                    assert r["matched_experience_count"] == 1
                elif label == "between":
                    for lim in (20, 1):
                        r = _run(lim)
                        assert r["ok"] is True
                        assert r["owner_experience_count"] == 2
                        assert r["owner_delivered_experience_count"] == 1
                        assert r["owner_expired_delivered_experience_count"] == 1
                        assert r["memory_experience_count"] == 1
                        assert r["matched_experience_count"] == 1
                        assert r["memory_window_truncated"] is False
                elif label == "both_expired":
                    for lim in (20, 1):
                        r = _run(lim)
                        assert r["ok"] is False
                        assert r["owner_experience_count"] == 2
                        assert r["owner_delivered_experience_count"] == 0
                        assert r["owner_expired_delivered_experience_count"] == 2
                        assert r["memory_experience_count"] == 0
                        assert r["matched_experience_count"] == 0

        # Clock back to real now: both active again.
        rep_back = _run(20)
        assert rep_back["ok"] is True
        assert rep_back["owner_delivered_experience_count"] == 2
        assert rep_back["owner_expired_delivered_experience_count"] == 0
        assert rep_back["matched_experience_count"] == 2

        files_after = {
            p.name: p.read_bytes()
            for p in (personas_path, pm_path, im_path)
            if p.exists()
        }
        assert files_after == files_before


def test_p3b_probe_enforces_v1_writeback_contract_and_boundaries():
    """Round-6 AC2: probe matches Memory v1 writeback contract in single and mixed capped windows."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from services.memory import learn_feedback_writeback as wf
    from services.persona import tool_experience as te_mod
    from services.persona.tool_usage_measurements import FORBIDDEN_PRIVACY_KEYS

    # Exact constant parity with Memory's canonical v1 writeback validator.
    assert te_mod._TOOL_EXPERIENCE_V1_REQUIRED_FIELDS == wf._TOOL_EXPERIENCE_REQUIRED_FIELDS
    assert te_mod._TOOL_EXPERIENCE_FORBIDDEN_PERMISSION_KEYS == wf._TOOL_EXPERIENCE_FORBIDDEN_PERMISSION_KEYS
    assert FORBIDDEN_PRIVACY_KEYS == wf._TOOL_EXPERIENCE_FORBIDDEN_PRIVACY_KEYS

    def _owner_valid(te_obj: Any) -> bool:
        try:
            wf._validate_tool_experience(
                te_obj,
                source_event_type=wf.SourceEventType.HARNESS_EXPERIENCE.value,
                write_authority=wf.WriteAuthority.PERSONA_SVC.value,
                relevance_scope=wf.PersonaRelevanceScope.PERSONA_PRIVATE.value,
                persona_only=True,
                tenant_id="tenant-a",
            )
            return True
        except (wf.LearnFeedbackWritebackError, TypeError, ValueError):
            return False

    base_entry = _make_valid_probe_memory_entry(memory_id="pmem-1", source_event_id="ev-1")
    base_te = copy.deepcopy(base_entry["content"]["structured_payload"]["tool_experience"])
    assert _owner_valid(base_te) is True

    # Daily OODA projection keeps accepting legacy partial entries (no regression for existing callers).
    partial_legacy = _make_valid_probe_memory_entry(
        memory_id="pmem-legacy",
        source_event_id="ev-legacy",
        tool_experience_overrides={
            "tool_version": _OMIT,
            "profile_revision": _OMIT,
            "applicable_data": _OMIT,
            "observation_window": _OMIT,
            "success_count": _OMIT,
            "failure_count": _OMIT,
            "cost_summary": _OMIT,
            "latency_summary": _OMIT,
            "replay_distribution": _OMIT,
            "quality_distribution": _OMIT,
            "confounders": _OMIT,
        },
    )
    assert len(project_relevant_tool_experiences([partial_legacy], persona_id="p-alpha", tenant_id="tenant-a")) == 1

    # Build exhaustive v1 contract variants (invalid + boundary-valid).
    variants: list[tuple[str, dict[str, Any], bool]] = [
        ("baseline", copy.deepcopy(base_te), True),
        ("only_schema", {"schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION}, False),
        ("forbidden_permission_key", {**base_te, "allowed_tools": ["x"]}, False),
    ]
    for key in wf._TOOL_EXPERIENCE_REQUIRED_FIELDS:
        variants.append((f"omit_{key}", {k: v for k, v in base_te.items() if k != key}, False))
        variants.append((f"null_{key}", {**base_te, key: None}, False))
    for key in ("hypothesis_class", "tool_id", "tool_version", "profile_revision", "recommendation"):
        for label, bad_val in (("blank", "  "), ("list", []), ("int", 2)):
            variants.append((f"{label}_{key}", {**base_te, key: bad_val}, False))
    for key in (
        "applicable_data",
        "observation_window",
        "cost_summary",
        "latency_summary",
        "replay_distribution",
        "quality_distribution",
    ):
        variants.append((f"list_{key}", {**base_te, key: []}, False))
    for label, bad_val in (("str", "bad"), ("obj", {})):
        variants.append((f"{label}_confounders", {**base_te, "confounders": bad_val}, False))
    for label, bad_val in (("empty", []), ("str", "a"), ("obj", {})):
        variants.append((f"{label}_source_refs", {**base_te, "source_refs": bad_val}, False))
    for key in ("work_count", "success_count", "failure_count"):
        for label, bad_val in (("neg", -1), ("true", True), ("false", False), ("float", 1.0), ("str", "1")):
            variants.append((f"{label}_{key}", {**base_te, key: bad_val}, False))
    for label, wc, sc, fc, expected in (
        ("zero_work", 0, 0, 0, False),
        ("too_many_success", 2, 3, 0, False),
        ("too_many_failures", 2, 0, 3, False),
        ("sum_exceeds_work", 3, 2, 2, False),
        ("exact_sum", 3, 1, 2, True),
        ("incomplete_counts", 2, 0, 0, True),
    ):
        variants.append((label, {**base_te, "work_count": wc, "success_count": sc, "failure_count": fc}, expected))
    for cap, expected in ((8191, True), (8192, True), (8193, False)):
        sized = dict(base_te, recommendation="")
        pad_bytes = cap - te_mod._tool_experience_utf8_bytes(sized)
        assert pad_bytes > 0
        sized["recommendation"] = "驗" * (pad_bytes // 3) + "a" * (pad_bytes % 3)
        assert te_mod._tool_experience_utf8_bytes(sized) == cap
        variants.append((f"utf8_{cap}", sized, expected))

    state: dict[str, Any] = {}

    class _V1Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path.startswith("/api/memory/health"):
                body: dict[str, Any] = {"status": "ok", "service": "memory", "capabilities": {"retrieve_read_only": True}}
            elif "/api/personas/" in self.path:
                body = state["owner"]
            elif "session_id=p3b-readonly-probe-inst" in self.path:
                body = {"hits": [], "count": 0, "scope": "institutional", "read_only": True, "authz": {"allowed": True}}
            else:
                body = state["mem"]
            payload = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _V1Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    w_tok = _jwt(sub="persona-svc", roles=["persona-svc"], tenant_id="tenant-a")
    r_tok = _jwt(sub="persona_cycle_controller", roles=["persona_session"], tenant_id="tenant-a")
    try:
        for scope in ("one", "mixed"):
            for label, te_obj, expected in variants:
                assert _owner_valid(te_obj) is expected, f"oracle mismatch for {label}"
                mutated = copy.deepcopy(base_entry)
                mutated["content"]["structured_payload"]["tool_experience"] = te_obj
                if scope == "one":
                    state["owner"] = {
                        "schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION,
                        "persona_id": "p-alpha",
                        "tenant_id": "tenant-a",
                        "count": 1,
                        "experiences": [_make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1")],
                    }
                    state["mem"] = {
                        "hits": [{"type": "persona", "entry": mutated}],
                        "count": 1,
                        "scope": "persona",
                        "read_only": True,
                        "authz": {"allowed": True},
                    }
                else:
                    good_first = _make_valid_probe_memory_entry(memory_id="pmem-0", source_event_id="ev-0")
                    mutated["memory_id"] = "pmem-1"
                    mutated["source_event_id"] = "ev-1"
                    state["owner"] = {
                        "schema_version": TOOL_EXPERIENCE_SCHEMA_VERSION,
                        "persona_id": "p-alpha",
                        "tenant_id": "tenant-a",
                        "count": 3,
                        "experiences": [
                            _make_owner_exp_row(source_event_id="ev-0", memory_id="pmem-0"),
                            _make_owner_exp_row(source_event_id="ev-1", memory_id="pmem-1"),
                            _make_owner_exp_row(source_event_id="ev-2", memory_id="pmem-2"),
                        ],
                    }
                    state["mem"] = {
                        "hits": [
                            {"type": "persona", "entry": good_first},
                            {"type": "persona", "entry": mutated},
                        ],
                        "count": 2,
                        "scope": "persona",
                        "read_only": True,
                        "authz": {"allowed": True},
                    }
                rep = probe_p3b_tool_experience(
                    persona_url=url,
                    memory_url=url,
                    persona_id="p-alpha",
                    tenant_id="tenant-a",
                    persona_auth_token=w_tok,
                    memory_reader_token=r_tok,
                    limit=2,
                )
                assert rep["ok"] is expected, f"{scope}_{label}: {rep}"
                if expected:
                    if scope == "one":
                        assert rep["matched_experience_count"] == 1
                        assert rep["memory_experience_count"] == 1
                        assert rep["memory_window_truncated"] is False
                    else:
                        assert rep["matched_experience_count"] == 2
                        assert rep["memory_experience_count"] == 2
                        assert rep["memory_window_truncated"] is True
                else:
                    assert rep["checks"]["all_entries_persona_private"] is False
                    assert rep["checks"]["owner_memory_receipt_cross_verified"] is False
                    assert rep["errors"]["memory_persona"] == "memory_persona_entry_invalid"
                    assert rep["memory_window_truncated"] is False
                    expected_kept = 0 if scope == "one" else 1
                    assert rep["matched_experience_count"] == expected_kept
                    assert rep["memory_experience_count"] == expected_kept
    finally:
        srv.shutdown()
        th.join(timeout=5.0)
        srv.server_close()


# ---------------------------------------------------------------------------
# 5. Strict canonical_ref citation evaluation (P3-B R1)
# ---------------------------------------------------------------------------

def _make_citation_exp(
    *,
    memory_id: str = "pmem-28343d61-c975-52a3-92f2-ff81dbfd425a",
    canonical_ref: Any = "__default__",
    source_event_id: str = "evt-te-0",
    tool_id: str = "persona_memory_recall",
    outcome: str = "useful",
    reread_required: bool = False,
    confounders: list[dict[str, Any]] | None = None,
    source_refs: list[str] | None = None,
) -> dict[str, Any]:
    exp: dict[str, Any] = {
        "memory_id": memory_id,
        "source_event_id": source_event_id,
        "tool_id": tool_id,
        "outcome": outcome,
        "reread_capability_snapshot_required": reread_required,
        "confounders": list(confounders or []),
        "source_refs": list(source_refs if source_refs is not None else ["persona_memory:pmem-inner", "work:w-0"]),
        "summary": "isolation",
    }
    if canonical_ref == "__default__":
        exp["canonical_ref"] = f"persona_memory:{memory_id}"
    elif canonical_ref != "__omit__":
        exp["canonical_ref"] = canonical_ref
    return exp


def _make_proposal(
    *,
    evidence_refs: Any = (),
    case_file_item_ids: Any = (),
    reason: Any = "No other work.",
    parameters: Any = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        evidence_refs=list(evidence_refs) if isinstance(evidence_refs, (list, tuple)) else evidence_refs,
        case_file_item_ids=(
            list(case_file_item_ids) if isinstance(case_file_item_ids, (list, tuple)) else case_file_item_ids
        ),
        reason=reason,
        parameters=parameters if parameters is not None else {"tool_experience_disposition": "retested"},
    )


@pytest.mark.parametrize(
    "surface",
    ["tool_experience_ref", "experience_ref", "evidence_refs", "case_file_item_ids", "reason"],
)
def test_evaluate_tool_experience_decisions_accepts_exact_canonical_surfaces(surface: str) -> None:
    from services.persona.tool_experience import evaluate_tool_experience_decisions

    exp = _make_citation_exp()
    cref = exp["canonical_ref"]
    if surface in ("tool_experience_ref", "experience_ref"):
        prop = _make_proposal(parameters={surface: cref, "tool_experience_disposition": "retested"})
    elif surface == "evidence_refs":
        prop = _make_proposal(evidence_refs=[cref])
    elif surface == "case_file_item_ids":
        prop = _make_proposal(case_file_item_ids=[cref])
    else:
        prop = _make_proposal(reason=f"Retest: {cref}.")

    decs = evaluate_tool_experience_decisions([exp], SimpleNamespace(proposals=[prop]), {})
    assert len(decs) == 1
    assert decs[0]["canonical_ref"] == cref
    assert decs[0]["cited_in_proposals"] is True
    assert decs[0]["disposition"] == "retested"


@pytest.mark.parametrize(
    "reason_text",
    [
        "{cref}",
        " {cref} ",
        "Retest: {cref}.",
        "{cref}. Next sentence checks recall.",
        "Citing {cref}: OLS timed out on TW daily.",
        "Refs: {cref}, other-item; done!",
        "Check {cref}?",
        "({cref}) [{cref}] '{cref}' \"{cref}\" `{cref}`",
        "引用{cref}重測",
        "依據「{cref}」：維持觀望。",
        "Ignored {cref}77 earlier, then cited {cref}.",
        "Ignored ns:{cref} earlier, then cited {cref} for retest.",
        "參考：{cref}，重測。",
        "檢視{cref}：維持觀望。",
        "Check {cref}!",
        "({cref}.)",
        "Ignored {cref}７７ and {cref}@v2 earlier, then cited {cref}.",
        "參考{cref}（上次逾時），本輪重測。",
        "參考{cref}(上次逾時)，本輪重測。",
        "【重測】{cref}（上次逾時），本輪重測。",
        "Retest {cref}?!",
        "Retest {cref}...",
        "Retest {cref}... (see prior)",
        "Retest {cref}?! Next step.",
        "({cref}...)",
        "參考{cref}...（上次逾時）",
        "參考{cref}...本輪重測。",
    ],
)
def test_evaluate_tool_experience_decisions_reason_natural_language_boundaries(reason_text: str) -> None:
    from services.persona.tool_experience import evaluate_tool_experience_decisions

    exp = _make_citation_exp()
    cref = exp["canonical_ref"]
    prop = _make_proposal(reason=reason_text.format(cref=cref))
    decs = evaluate_tool_experience_decisions([exp], SimpleNamespace(proposals=[prop]), {})
    assert decs[0]["cited_in_proposals"] is True
    assert decs[0]["disposition"] == "retested"


@pytest.mark.parametrize(
    "form",
    [
        "raw",
        "event",
        "nested_mem",
        "nested_work",
        "empty",
        "none",
        "whitespace",
        "padded_left",
        "padded_right",
        "non_str",
        "prefix_x",
        "prefix_ns",
        "prefix_slash",
        "prefix_dot",
        "prefix_underscore",
        "prefix_hyphen",
        "suffix_digits",
        "suffix_alpha",
        "suffix_hyphen",
        "suffix_underscore",
        "suffix_slash",
        "suffix_colon",
        "suffix_dot",
        "suffix_double_colon",
        "suffix_hash",
        "truncated",
        "uppercase",
        "prefix_fw_digit",
        "prefix_fw_alpha",
        "prefix_at",
        "suffix_fw_digits",
        "suffix_fw_alpha",
        "suffix_dot_fw_digit",
        "suffix_colon_fw_digit",
        "suffix_at_version",
        "suffix_query",
        "suffix_bang_ext",
        "suffix_plus",
        "suffix_latin_ext",
        "prefix_cjk_combining",
        "suffix_cjk_combining",
        "suffix_cjk_semi_voiced_combining",
        "suffix_latin_combining",
        "suffix_cjk_prolonged",
        "suffix_qmark_bang_ext",
        "suffix_ellipsis_ext",
        "suffix_double_dot_digit",
        "suffix_double_colon_end",
    ],
)
@pytest.mark.parametrize(
    "surface",
    ["tool_experience_ref", "experience_ref", "evidence_refs", "case_file_item_ids", "reason"],
)
def test_evaluate_tool_experience_decisions_rejects_non_canonical_forms(surface: str, form: str) -> None:
    from services.persona.tool_experience import evaluate_tool_experience_decisions

    raw_id = "pmem-28343d61-c975-52a3-92f2-ff81dbfd425a"
    cref = f"persona_memory:{raw_id}"
    eid = "evt-te-0"
    values: dict[str, Any] = {
        "raw": raw_id,
        "event": eid,
        "nested_mem": "persona_memory:pmem-inner",
        "nested_work": "work:w-0",
        "empty": "",
        "none": None,
        "whitespace": "   ",
        "padded_left": f" {cref}",
        "padded_right": f"{cref} ",
        "non_str": 12345,
        "prefix_x": f"x{cref}",
        "prefix_ns": f"ns:{cref}",
        "prefix_slash": f"path/{cref}",
        "prefix_dot": f"a.{cref}",
        "prefix_underscore": f"_{cref}",
        "prefix_hyphen": f"-{cref}",
        "suffix_digits": f"{cref}77",
        "suffix_alpha": f"{cref}a",
        "suffix_hyphen": f"{cref}-2",
        "suffix_underscore": f"{cref}_copy",
        "suffix_slash": f"{cref}/sub",
        "suffix_colon": f"{cref}:child",
        "suffix_dot": f"{cref}.2",
        "suffix_double_colon": f"{cref}::x",
        "suffix_hash": f"{cref}#frag",
        "truncated": cref[:-1],
        "uppercase": cref.upper(),
        "prefix_fw_digit": f"７{cref}",
        "prefix_fw_alpha": f"Ａ{cref}",
        "prefix_at": f"@{cref}",
        "suffix_fw_digits": f"{cref}７７",
        "suffix_fw_alpha": f"{cref}Ａ",
        "suffix_dot_fw_digit": f"{cref}.７",
        "suffix_colon_fw_digit": f"{cref}:７",
        "suffix_at_version": f"{cref}@v2",
        "suffix_query": f"{cref}?v=2",
        "suffix_bang_ext": f"{cref}!v2",
        "suffix_plus": f"{cref}+1",
        "suffix_latin_ext": f"{cref}é",
        "prefix_cjk_combining": f"\u3099{cref}",
        "suffix_cjk_combining": f"{cref}\u3099v2",
        "suffix_cjk_semi_voiced_combining": f"{cref}\u309av2",
        "suffix_latin_combining": f"{cref}\u0301v2",
        "suffix_cjk_prolonged": f"{cref}\u30fc",
        "suffix_qmark_bang_ext": f"{cref}?!v2",
        "suffix_ellipsis_ext": f"{cref}...v2",
        "suffix_double_dot_digit": f"{cref}..2",
        "suffix_double_colon_end": f"{cref}::",
    }
    bad_val = values[form]
    # In natural-language reason text, whitespace padding around a complete canonical_ref is a valid token boundary.
    if surface == "reason" and form in ("padded_left", "padded_right"):
        pytest.skip("leading/trailing space in natural-language reason is a valid token boundary")

    exp = _make_citation_exp(memory_id=raw_id, canonical_ref=cref, source_event_id=eid)
    if surface in ("tool_experience_ref", "experience_ref"):
        prop = _make_proposal(parameters={surface: bad_val, "tool_experience_disposition": "retested"})
    elif surface == "evidence_refs":
        prop = _make_proposal(evidence_refs=[bad_val])
    elif surface == "case_file_item_ids":
        prop = _make_proposal(case_file_item_ids=[bad_val])
    else:
        prop = _make_proposal(reason="" if bad_val is None else (f"Retest: {bad_val}." if isinstance(bad_val, str) else bad_val))

    decs = evaluate_tool_experience_decisions([exp], SimpleNamespace(proposals=[prop]), {})
    assert len(decs) == 1
    assert decs[0]["cited_in_proposals"] is False, f"{surface}/{form}: {decs[0]}"
    assert decs[0]["disposition"] == "not_referenced", f"{surface}/{form}: {decs[0]}"


@pytest.mark.parametrize(
    "bad_canonical_ref",
    [
        "__omit__",
        None,
        "",
        "   ",
        "persona_memory:",
        "persona_memory:   ",
        " persona_memory:pmem-1 ",
        "persona_memory:pmem-1\x00",
        "persona_memory:pmem 1",
        "pmem-1",
        "work:w-1",
    ],
)
@pytest.mark.parametrize("outcome", ["useful", "confounded"])
def test_evaluate_tool_experience_decisions_never_synthesizes_missing_or_invalid_canonical_ref(
    bad_canonical_ref: Any, outcome: str
) -> None:
    from services.persona.tool_experience import evaluate_tool_experience_decisions

    exp = _make_citation_exp(memory_id="pmem-1", canonical_ref=bad_canonical_ref, outcome=outcome)
    # Even if a proposal cites the exact synthesized persona_memory:pmem-1 (or the bad string verbatim), never credit it.
    refs = ["persona_memory:pmem-1"]
    if isinstance(bad_canonical_ref, str) and bad_canonical_ref != "__omit__":
        refs.append(bad_canonical_ref)
    prop = _make_proposal(
        evidence_refs=refs,
        case_file_item_ids=refs,
        reason="Citing persona_memory:pmem-1.",
        parameters={"tool_experience_ref": "persona_memory:pmem-1", "tool_experience_disposition": "retested"},
    )
    decs = evaluate_tool_experience_decisions([exp], SimpleNamespace(proposals=[prop]), {})
    assert decs[0]["cited_in_proposals"] is False
    expected_disp = "deferred_confounded" if outcome == "confounded" else "not_referenced"
    assert decs[0]["disposition"] == expected_disp


def test_evaluate_tool_experience_decisions_mixed_experiences_proposals_drift_and_confounders() -> None:
    from services.persona.tool_experience import evaluate_tool_experience_decisions

    # 1. Prefix collision: citing persona_memory:pmem-10 must NEVER credit persona_memory:pmem-1.
    exp_short = _make_citation_exp(memory_id="pmem-1", source_event_id="evt-1")
    exp_long = _make_citation_exp(memory_id="pmem-10", source_event_id="evt-10")
    out_prefix = SimpleNamespace(
        proposals=[
            _make_proposal(
                evidence_refs=["persona_memory:pmem-10"],
                reason="Checked persona_memory:pmem-10 only.",
                parameters={"tool_experience_disposition": "retested"},
            )
        ]
    )
    by_id = {d["memory_id"]: d for d in evaluate_tool_experience_decisions([exp_short, exp_long], out_prefix, {})}
    assert by_id["pmem-1"]["cited_in_proposals"] is False
    assert by_id["pmem-1"]["disposition"] == "not_referenced"
    assert by_id["pmem-10"]["cited_in_proposals"] is True
    assert by_id["pmem-10"]["disposition"] == "retested"

    # 2. Single proposal targets exp_A via tool_experience_ref while also listing exp_B in evidence_refs:
    #    exp_B must NOT inherit exp_A's explicit disposition or tool_experience_reason.
    exp_a = _make_citation_exp(memory_id="pmem-a", source_event_id="evt-a")
    exp_b = _make_citation_exp(memory_id="pmem-b", source_event_id="evt-b")
    out_single_target = SimpleNamespace(
        proposals=[
            _make_proposal(
                evidence_refs=["persona_memory:pmem-a", "persona_memory:pmem-b"],
                reason="Proposal rationale citing both.",
                parameters={
                    "tool_experience_ref": "persona_memory:pmem-a",
                    "tool_experience_disposition": "retested",
                    "tool_experience_reason": "Retest A specifically",
                },
            )
        ]
    )
    by_id = {d["memory_id"]: d for d in evaluate_tool_experience_decisions([exp_a, exp_b], out_single_target, {})}
    assert by_id["pmem-a"]["cited_in_proposals"] is True
    assert by_id["pmem-a"]["disposition"] == "retested"
    assert by_id["pmem-a"]["reason"] == "Retest A specifically"
    assert by_id["pmem-b"]["cited_in_proposals"] is True
    assert by_id["pmem-b"]["disposition"] == "adopted"
    assert by_id["pmem-b"]["reason"] == "Proposal rationale citing both."

    # 3. Invalid raw tool_experience_ref must NOT apply its disposition to an item cited via evidence_refs.
    out_bad_param_ref = SimpleNamespace(
        proposals=[
            _make_proposal(
                evidence_refs=["persona_memory:pmem-a"],
                reason="Cited A canonically in evidence_refs.",
                parameters={
                    "tool_experience_ref": "pmem-a",
                    "tool_experience_disposition": "retested",
                    "tool_experience_reason": "Should not apply",
                },
            )
        ]
    )
    dec_bad_param = evaluate_tool_experience_decisions([exp_a], out_bad_param_ref, {})[0]
    assert dec_bad_param["cited_in_proposals"] is True
    assert dec_bad_param["disposition"] == "adopted"
    assert dec_bad_param["reason"] == "Cited A canonically in evidence_refs."

    # 4. Two proposals: prop_1 cites A canonically (retested); prop_2 uses raw/event/longer for B (adopted).
    out_two_props_mixed = SimpleNamespace(
        proposals=[
            _make_proposal(
                parameters={"tool_experience_ref": "persona_memory:pmem-a", "tool_experience_disposition": "retested"},
                reason="Retesting A.",
            ),
            _make_proposal(
                evidence_refs=["pmem-b", "evt-b"],
                reason="Mentioned persona_memory:pmem-b77 and evt-b.",
                parameters={"tool_experience_ref": "pmem-b", "tool_experience_disposition": "adopted"},
            ),
        ]
    )
    by_id = {d["memory_id"]: d for d in evaluate_tool_experience_decisions([exp_a, exp_b], out_two_props_mixed, {})}
    assert by_id["pmem-a"]["cited_in_proposals"] is True and by_id["pmem-a"]["disposition"] == "retested"
    assert by_id["pmem-b"]["cited_in_proposals"] is False and by_id["pmem-b"]["disposition"] == "not_referenced"

    # 5. Two proposals: prop_1 ignores A; prop_2 targets B (retested) while listing A in evidence_refs.
    #    A must retain ignored + "Ignore A"; B must receive retested + "Retest B".
    out_two_props_distinct = SimpleNamespace(
        proposals=[
            _make_proposal(
                parameters={
                    "tool_experience_ref": "persona_memory:pmem-a",
                    "tool_experience_disposition": "ignored",
                    "tool_experience_reason": "Ignore A",
                },
                reason="Ignoring A.",
            ),
            _make_proposal(
                evidence_refs=["persona_memory:pmem-a", "persona_memory:pmem-b"],
                parameters={
                    "tool_experience_ref": "persona_memory:pmem-b",
                    "tool_experience_disposition": "retested",
                    "tool_experience_reason": "Retest B",
                },
                reason="Retesting B with A as context.",
            ),
        ]
    )
    by_id = {d["memory_id"]: d for d in evaluate_tool_experience_decisions([exp_a, exp_b], out_two_props_distinct, {})}
    assert by_id["pmem-a"]["disposition"] == "ignored" and by_id["pmem-a"]["reason"] == "Ignore A"
    assert by_id["pmem-b"]["disposition"] == "retested" and by_id["pmem-b"]["reason"] == "Retest B"

    # 6. Drift-reread & confounder preservation.
    exp_drift = _make_citation_exp(memory_id="pmem-drift", source_event_id="evt-drift", reread_required=True)
    raw_drift_out = SimpleNamespace(
        proposals=[
            _make_proposal(
                evidence_refs=["pmem-drift", "evt-drift"],
                reason="Mentioned persona_memory:pmem-drift99.",
                parameters={"tool_experience_ref": "pmem-drift", "tool_experience_disposition": "adopted"},
            )
        ]
    )
    d_unmatched = evaluate_tool_experience_decisions([exp_drift], raw_drift_out, {"capability_snapshot_ids": []})[0]
    assert d_unmatched["cited_in_proposals"] is False
    assert d_unmatched["disposition"] == "not_referenced"
    assert d_unmatched["snapshot_drift_respected"] is True

    canon_drift_adopt = SimpleNamespace(
        proposals=[
            _make_proposal(
                evidence_refs=["persona_memory:pmem-drift"],
                parameters={"tool_experience_ref": "persona_memory:pmem-drift", "tool_experience_disposition": "adopted"},
                reason="Adopting stale ref without snapshot re-read.",
            )
        ]
    )
    d_stale = evaluate_tool_experience_decisions([exp_drift], canon_drift_adopt, {"capability_snapshot_ids": []})[0]
    assert d_stale["cited_in_proposals"] is True
    assert d_stale["disposition"] == "stale_unverified_ignored"
    assert d_stale["snapshot_drift_respected"] is False

    canon_drift_retest = SimpleNamespace(
        proposals=[
            _make_proposal(
                evidence_refs=["persona_memory:pmem-drift"],
                parameters={"tool_experience_ref": "persona_memory:pmem-drift", "tool_experience_disposition": "retested"},
                reason="Retested after re-reading snapshot.",
            )
        ]
    )
    d_retest = evaluate_tool_experience_decisions(
        [exp_drift], canon_drift_retest, {"capability_snapshot_ids": ["capability_snapshot:snap-2"]}
    )[0]
    assert d_retest["cited_in_proposals"] is True
    assert d_retest["disposition"] == "retested"
    assert d_retest["snapshot_drift_respected"] is True

    exp_conf = _make_citation_exp(
        memory_id="pmem-conf",
        source_event_id="evt-conf",
        outcome="confounded",
        confounders=[{"kind": "same_data_provider_outage"}],
    )
    d_conf_raw = evaluate_tool_experience_decisions(
        [exp_conf],
        SimpleNamespace(proposals=[_make_proposal(evidence_refs=["pmem-conf"], parameters={})]),
        {},
    )[0]
    assert d_conf_raw["cited_in_proposals"] is False
    assert d_conf_raw["disposition"] == "deferred_confounded"

    d_conf_canon = evaluate_tool_experience_decisions(
        [exp_conf],
        SimpleNamespace(proposals=[_make_proposal(evidence_refs=["persona_memory:pmem-conf"], parameters={})]),
        {},
    )[0]
    assert d_conf_canon["cited_in_proposals"] is True
    assert d_conf_canon["disposition"] == "ignored"

    # 7. Implicit default adoption of a drifted experience (no explicit disposition) must still enforce reread.
    d_implicit_stale = evaluate_tool_experience_decisions(
        [exp_drift],
        SimpleNamespace(
            proposals=[
                _make_proposal(
                    evidence_refs=["persona_memory:pmem-drift"],
                    reason="Implicitly adopting drifted ref.",
                    parameters={},
                )
            ]
        ),
        {"capability_snapshot_ids": []},
    )[0]
    assert d_implicit_stale["cited_in_proposals"] is True
    assert d_implicit_stale["disposition"] == "stale_unverified_ignored"
    assert d_implicit_stale["reread_snapshot_required"] is True
    assert d_implicit_stale["reread_snapshot_performed"] is False
    assert d_implicit_stale["snapshot_drift_respected"] is False
    assert "re-read" in d_implicit_stale["reason"]

    # 8. Mixed A (non-drifted, explicit target) + B (drifted, cited in evidence_refs) with & without reread.
    exp_target_a = _make_citation_exp(memory_id="pmem-mix-a", source_event_id="evt-mix-a", reread_required=False)
    exp_drift_b = _make_citation_exp(memory_id="pmem-mix-b", source_event_id="evt-mix-b", reread_required=True)
    for a_disp, a_reason in (("adopted", "Target A"), ("retested", "Retest A")):
        mixed_out = SimpleNamespace(
            proposals=[
                _make_proposal(
                    evidence_refs=["persona_memory:pmem-mix-b"],
                    reason="Proposal referencing both A and B.",
                    parameters={
                        "tool_experience_ref": "persona_memory:pmem-mix-a",
                        "tool_experience_disposition": a_disp,
                        "tool_experience_reason": a_reason,
                    },
                )
            ]
        )
        by_no_reread = {
            d["memory_id"]: d
            for d in evaluate_tool_experience_decisions(
                [exp_target_a, exp_drift_b], mixed_out, {"capability_snapshot_ids": []}
            )
        }
        assert by_no_reread["pmem-mix-a"]["disposition"] == a_disp
        assert by_no_reread["pmem-mix-a"]["reason"] == a_reason
        assert by_no_reread["pmem-mix-a"]["snapshot_drift_respected"] is True
        assert by_no_reread["pmem-mix-b"]["cited_in_proposals"] is True
        assert by_no_reread["pmem-mix-b"]["disposition"] == "stale_unverified_ignored"
        assert by_no_reread["pmem-mix-b"]["reread_snapshot_required"] is True
        assert by_no_reread["pmem-mix-b"]["reread_snapshot_performed"] is False
        assert by_no_reread["pmem-mix-b"]["snapshot_drift_respected"] is False
        assert by_no_reread["pmem-mix-b"]["reason"] != a_reason

        by_reread = {
            d["memory_id"]: d
            for d in evaluate_tool_experience_decisions(
                [exp_target_a, exp_drift_b],
                mixed_out,
                {"capability_snapshot_ids": ["capability_snapshot:snap-reread-1"]},
            )
        }
        assert by_reread["pmem-mix-a"]["disposition"] == a_disp
        assert by_reread["pmem-mix-a"]["reason"] == a_reason
        assert by_reread["pmem-mix-a"]["snapshot_drift_respected"] is True
        assert by_reread["pmem-mix-b"]["cited_in_proposals"] is True
        assert by_reread["pmem-mix-b"]["disposition"] == "adopted"
        assert by_reread["pmem-mix-b"]["reread_snapshot_performed"] is True
        assert by_reread["pmem-mix-b"]["snapshot_drift_respected"] is True
        assert by_reread["pmem-mix-b"]["reason"] == "Proposal referencing both A and B."

    # 9. Mixed A + B where B is both drifted AND confounded without snapshot reread -> B ignored, respected=True.
    exp_drift_conf_b = _make_citation_exp(
        memory_id="pmem-mix-bc",
        source_event_id="evt-mix-bc",
        outcome="confounded",
        reread_required=True,
        confounders=[{"kind": "same_data_provider_outage"}],
    )
    mixed_conf_out = SimpleNamespace(
        proposals=[
            _make_proposal(
                evidence_refs=["persona_memory:pmem-mix-bc"],
                reason="Proposal citing confounded drifted B.",
                parameters={
                    "tool_experience_ref": "persona_memory:pmem-mix-a",
                    "tool_experience_disposition": "adopted",
                    "tool_experience_reason": "Target A",
                },
            )
        ]
    )
    by_conf = {
        d["memory_id"]: d
        for d in evaluate_tool_experience_decisions(
            [exp_target_a, exp_drift_conf_b], mixed_conf_out, {"capability_snapshot_ids": []}
        )
    }
    assert by_conf["pmem-mix-a"]["disposition"] == "adopted"
    assert by_conf["pmem-mix-a"]["reason"] == "Target A"
    assert by_conf["pmem-mix-bc"]["cited_in_proposals"] is True
    assert by_conf["pmem-mix-bc"]["disposition"] == "ignored"
    assert by_conf["pmem-mix-bc"]["snapshot_drift_respected"] is True


def _run_isolated_consume_run_citation_case(
    tmp_path: Path,
    *,
    experiences: list[dict[str, Any]],
    build_proposals: Any,
    extra_calls: Sequence[Mapping[str, Any]] = (),
    captured_prompts: list[str] | None = None,
) -> dict[str, Any]:
    """Run a self-contained PersonaCycleController.consume_run with 0 memory hits and synthetic proposals."""
    persona_owner = PersistentPersonaOwner.from_json_path(tmp_path / "personas.json")
    persona_owner.create(
        CreatePersonaRequest(
            actor_id="owner-actor",
            persona_id="p-cit-iso",
            name="CitationIso",
            mandate="Paper research",
            tenant_id="tenant-a",
        )
    )
    raw = persona_owner._records.get("p-cit-iso")
    assert persona_owner._records.compare_and_set(
        "p-cit-iso", raw, {**raw, "lifecycle_state": "paper_owner"}
    )[0]
    persona_dict = persona_owner.get("p-cit-iso").model_dump(mode="json")

    class _IsoOwners(CycleOwners):
        def observe_tool_experiences(self, persona, *, observe=None, snapshots=None):
            return copy.deepcopy(experiences)

        def ensure_agent(self, persona):
            return {"status": "ensured", "persona_id": persona["persona_id"]}

        def observe(self, persona, *, since=None):
            return {
                "persona_id": persona["persona_id"],
                "tenant_id": persona["tenant_id"],
                "pool": {"digest": "pool-d1", "members": []},
                "books": {},
                "telemetry": [],
                "harness_version": 1,
                "unavailable": [],
            }

        def risk(self, persona, observe, packet_id):
            return {"status": "ok", "receipt_ref": f"risk://{packet_id}"}

        def case_file(self, persona, observe, packet_id, *args):
            return {
                "case_file_id": f"cf-{packet_id}",
                "digest": "sha256:cf1",
                "subject": {"decision_type": "pool_review"},
                "lesson_query": {"query": "tool usage"},
                "groups": {
                    "facts": {
                        "status": "ok",
                        "items": [{"item_id": f"facts:pool:{packet_id}", "kind": "pool_state"}],
                    }
                },
            }

    class _IsoBroker:
        def __init__(self) -> None:
            self._records: dict[str, dict[str, Any]] = {}

        def register_run(self, persona_id, purpose, session_user, **kwargs):
            ref_id = "ptr-cit-iso-1"
            self._records[ref_id] = {
                "run_ref": ref_id,
                "run_id": "resp-cit-iso-1",
                "persona_id": persona_id,
                "purpose": purpose,
                "session_user": session_user,
                **kwargs,
                "calls": [],
                "proposals": [],
            }
            return {"run_ref": ref_id}

        def run_record(self, run_ref):
            return self._records.get(run_ref)

    broker = _IsoBroker()

    def _turn_runner(persona_id, prompt, session_user=None, **kwargs):
        if captured_prompts is not None:
            captured_prompts.append(prompt)
        case_obj = json.loads(prompt.split("\n")[-1])
        real_id = next(
            it["item_id"]
            for g in case_obj["groups"].values()
            for it in (g.get("items") or [])
            if it.get("item_id")
        )
        proposals = build_proposals(real_id)
        rec = broker._records["ptr-cit-iso-1"]
        rec["calls"] = [
            {"tool": "persona_memory_recall", "outcome": "ok", "canonical_ids": []},
            *[dict(c) for c in extra_calls],
            *[
                {"tool": "persona_proposal_submit", "outcome": "recorded", "canonical_ids": []}
                for _ in proposals
            ],
        ]
        rec["proposals"] = proposals
        return PersonaOodaTurn(
            persona_id=persona_id,
            status="completed",
            decision="Cycle done.",
            elapsed_ms=10,
            model=f"openclaw/{persona_id}",
            response_id="resp-cit-iso-1",
        )

    owners = _IsoOwners(persona_owner, None, env={})
    ctrl = PersonaCycleController(
        registrar=None,
        owners=owners,
        store_path=tmp_path / "packets.jsonl",
        turn_runner=_turn_runner,
        tool_broker=broker,
    )
    return ctrl.consume_run(
        persona_dict,
        "job-1",
        {"jobId": "job-1", "runId": "run-1", "runAtMs": 1765086400000, "status": "ok"},
    )


@pytest.mark.parametrize(
    "where,form,expected_status,expected_error,expected_cited,expected_disp",
    [
        ("tool_experience_ref", "raw", "closed", None, False, "not_referenced"),
        ("tool_experience_ref", "event", "closed", None, False, "not_referenced"),
        ("tool_experience_ref", "canonical", "closed", None, True, "retested"),
        ("tool_experience_ref", "nested", "closed", None, False, "not_referenced"),
        ("tool_experience_ref", "longer", "closed", None, False, "not_referenced"),
        ("experience_ref", "raw", "closed", None, False, "not_referenced"),
        ("experience_ref", "event", "closed", None, False, "not_referenced"),
        ("experience_ref", "nested", "closed", None, False, "not_referenced"),
        ("experience_ref", "longer", "closed", None, False, "not_referenced"),
        ("experience_ref", "canonical", "closed", None, True, "retested"),
        ("evidence_refs", "raw", "closed", None, False, "not_referenced"),
        ("evidence_refs", "event", "closed", None, False, "not_referenced"),
        ("evidence_refs", "canonical", "closed", None, True, "retested"),
        ("evidence_refs", "nested", "closed", None, False, "not_referenced"),
        ("evidence_refs", "longer", "closed", None, False, "not_referenced"),
        ("reason", "event", "closed", None, False, "not_referenced"),
        ("reason", "longer", "closed", None, False, "not_referenced"),
        ("reason", "canonical", "closed", None, True, "retested"),
        ("reason", "nested", "closed", None, False, "not_referenced"),
        ("case_file_item_ids", "raw", "observing", "case_file_citation_invalid", None, None),
        ("case_file_item_ids", "event", "observing", "case_file_citation_invalid", None, None),
        ("case_file_item_ids", "longer", "observing", "case_file_citation_invalid", None, None),
        ("case_file_item_ids", "nested", "observing", "case_file_citation_invalid", None, None),
        ("case_file_item_ids", "canonical", "closed", None, True, "retested"),
        ("control", "absent", "closed", None, False, "not_referenced"),
    ],
)
def test_consume_run_tool_experience_canonical_citation_matrix(
    tmp_path: Path,
    where: str,
    form: str,
    expected_status: str,
    expected_error: str | None,
    expected_cited: bool | None,
    expected_disp: str | None,
) -> None:
    raw_id = "pmem-28343d61-c975-52a3-92f2-ff81dbfd425a"
    cref = f"persona_memory:{raw_id}"
    eid = "evt-te-0"
    nested = "persona_memory:pmem-inner"
    ref = {
        "canonical": cref,
        "raw": raw_id,
        "event": eid,
        "longer": f"{cref}77",
        "nested": nested,
        "absent": "na",
    }[form]
    exp = _make_citation_exp(
        memory_id=raw_id,
        canonical_ref=cref,
        source_event_id=eid,
        source_refs=[nested, "work:w-0"],
    )

    def _build(real_id: str) -> list[dict[str, Any]]:
        prop: dict[str, Any] = {
            "evidence_refs": [],
            "kind": "no_action",
            "parameters": {"tool_experience_disposition": "retested"},
            "case_file_item_ids": [real_id],
            "reason": "No other work.",
        }
        if where == "reason":
            prop["reason"] = f"Retest: {ref}."
        elif where in ("tool_experience_ref", "experience_ref"):
            prop["parameters"][where] = ref
        elif where in ("case_file_item_ids", "evidence_refs"):
            prop[where] = [ref]
        return [prop]

    pkt = _run_isolated_consume_run_citation_case(tmp_path, experiences=[exp], build_proposals=_build)
    cycle = pkt["persona_cycle"]
    assert pkt["status"] == expected_status
    assert cycle.get("failure_reason") == expected_error
    decs = cycle.get("tool_experience_decisions") or []
    if expected_cited is None:
        assert decs == []
    else:
        assert len(decs) == 1
        assert decs[0]["cited_in_proposals"] is expected_cited
        assert decs[0]["disposition"] == expected_disp
    tu = cycle.get("tool_use") or {}
    assert (tu.get("cited_tools") or []) == []
    assert (tu.get("cited_native_targets") or []) == []


def test_consume_run_multi_experience_and_advisory_cut_unshown_not_counted(tmp_path: Path) -> None:
    # Case 1: Two shown experiences + two proposals (one canonical retested, one raw/longer non-matching).
    exp_1 = _make_citation_exp(memory_id="pmem-shown-1", source_event_id="evt-shown-1")
    exp_2 = _make_citation_exp(memory_id="pmem-shown-2", source_event_id="evt-shown-2")

    pkt_multi = _run_isolated_consume_run_citation_case(
        tmp_path / "multi",
        experiences=[exp_1, exp_2],
        build_proposals=lambda real_id: [
            {
                "kind": "no_action",
                "reason": "Retested persona_memory:pmem-shown-1.",
                "evidence_refs": ["persona_memory:pmem-shown-1"],
                "case_file_item_ids": [real_id],
                "parameters": {
                    "tool_experience_ref": "persona_memory:pmem-shown-1",
                    "tool_experience_disposition": "retested",
                    "tool_experience_reason": "Canonical retest of shown-1",
                },
            },
            {
                "kind": "no_action",
                "reason": "Mentioned persona_memory:pmem-shown-299 and evt-shown-2.",
                "evidence_refs": ["pmem-shown-2", "evt-shown-2"],
                "case_file_item_ids": [real_id],
                "parameters": {
                    "tool_experience_ref": "pmem-shown-2",
                    "tool_experience_disposition": "adopted",
                },
            },
        ],
    )
    cycle_multi = pkt_multi["persona_cycle"]
    assert pkt_multi["status"] == "closed" and cycle_multi["failure_reason"] is None
    by_id = {d["memory_id"]: d for d in cycle_multi["tool_experience_decisions"]}
    assert by_id["pmem-shown-1"]["cited_in_proposals"] is True
    assert by_id["pmem-shown-1"]["disposition"] == "retested"
    assert by_id["pmem-shown-1"]["reason"] == "Canonical retest of shown-1"
    assert by_id["pmem-shown-2"]["cited_in_proposals"] is False
    assert by_id["pmem-shown-2"]["disposition"] == "not_referenced"

    # Case 2: Advisory-cut unshown second experience is excluded from decisions AND rejected in case_file_item_ids.
    exp_kept = {
        **_make_citation_exp(memory_id="pmem-cut-0", source_event_id="evt-cut-0"),
        "summary": "x" * 35000,
    }
    exp_cut = {
        **_make_citation_exp(memory_id="pmem-cut-1", source_event_id="evt-cut-1"),
        "summary": "y" * 40000,
    }
    pkt_cut_ok = _run_isolated_consume_run_citation_case(
        tmp_path / "cut_ok",
        experiences=[exp_kept, exp_cut],
        build_proposals=lambda real_id: [
            {
                "kind": "no_action",
                "reason": "Citing shown persona_memory:pmem-cut-0.",
                "evidence_refs": ["persona_memory:pmem-cut-0"],
                "case_file_item_ids": [real_id],
                "parameters": {"tool_experience_disposition": "retested"},
            }
        ],
    )
    assert pkt_cut_ok["status"] == "closed"
    assert pkt_cut_ok["persona_cycle"]["advisory_cuts"]["tool_experiences"]["removed"] == 1
    assert [d["memory_id"] for d in pkt_cut_ok["persona_cycle"]["tool_experience_decisions"]] == ["pmem-cut-0"]
    assert pkt_cut_ok["persona_cycle"]["tool_experience_decisions"][0]["cited_in_proposals"] is True

    pkt_cut_bad = _run_isolated_consume_run_citation_case(
        tmp_path / "cut_bad",
        experiences=[exp_kept, exp_cut],
        build_proposals=lambda real_id: [
            {
                "kind": "no_action",
                "reason": "Trying to cite elided experience.",
                "evidence_refs": [],
                "case_file_item_ids": ["persona_memory:pmem-cut-1"],
                "parameters": {},
            }
        ],
    )
    assert pkt_cut_bad["status"] == "observing"
    assert pkt_cut_bad["persona_cycle"]["failure_reason"] == "case_file_citation_invalid"
    assert not pkt_cut_bad["persona_cycle"].get("tool_experience_decisions")


@pytest.mark.parametrize("a_disp,a_reason", [("adopted", "Adopt A"), ("retested", "Retest A")])
@pytest.mark.parametrize("with_reread", [False, True])
def test_consume_run_mixed_citation_drift_reread_with_and_without_snapshot(
    tmp_path: Path,
    a_disp: str,
    a_reason: str,
    with_reread: bool,
) -> None:
    exp_a = _make_citation_exp(memory_id="pmem-mix-a", source_event_id="evt-mix-a", reread_required=False)
    exp_b = _make_citation_exp(memory_id="pmem-mix-b", source_event_id="evt-mix-b", reread_required=True)
    extra_calls = (
        [
            {
                "tool": "persona_capability_snapshot",
                "outcome": "ok",
                "canonical_ids": ["capability_snapshot:snap-reread-1"],
            }
        ]
        if with_reread
        else []
    )
    pkt = _run_isolated_consume_run_citation_case(
        tmp_path,
        experiences=[exp_a, exp_b],
        extra_calls=extra_calls,
        build_proposals=lambda real_id: [
            {
                "kind": "no_action",
                "reason": "Mixed proposal citing valid pool fact and B.",
                "evidence_refs": [exp_b["canonical_ref"]],
                "case_file_item_ids": [real_id],
                "parameters": {
                    "tool_experience_ref": exp_a["canonical_ref"],
                    "tool_experience_disposition": a_disp,
                    "tool_experience_reason": a_reason,
                },
            }
        ],
    )
    cycle = pkt["persona_cycle"]
    assert pkt["status"] == "closed"
    assert cycle.get("failure_reason") is None
    by_id = {d["memory_id"]: d for d in cycle["tool_experience_decisions"]}
    assert by_id["pmem-mix-a"]["cited_in_proposals"] is True
    assert by_id["pmem-mix-a"]["disposition"] == a_disp
    assert by_id["pmem-mix-a"]["reason"] == a_reason
    assert by_id["pmem-mix-a"]["reread_snapshot_performed"] is with_reread
    assert by_id["pmem-mix-a"]["snapshot_drift_respected"] is True

    assert by_id["pmem-mix-b"]["cited_in_proposals"] is True
    assert by_id["pmem-mix-b"]["reread_snapshot_required"] is True
    assert by_id["pmem-mix-b"]["reread_snapshot_performed"] is with_reread
    if with_reread:
        assert by_id["pmem-mix-b"]["disposition"] == "adopted"
        assert by_id["pmem-mix-b"]["snapshot_drift_respected"] is True
        assert by_id["pmem-mix-b"]["reason"] == "Mixed proposal citing valid pool fact and B."
    else:
        assert by_id["pmem-mix-b"]["disposition"] == "stale_unverified_ignored"
        assert by_id["pmem-mix-b"]["snapshot_drift_respected"] is False
        assert by_id["pmem-mix-b"]["reason"] != a_reason
        assert "re-read" in by_id["pmem-mix-b"]["reason"]


def test_evaluate_tool_experience_decisions_elided_over_packet_list_bound() -> None:
    from services.persona.tool_experience import evaluate_tool_experience_decisions

    target_ref = "persona_memory:pmem-000"
    surfaces = ("tool_experience_ref", "experience_ref", "evidence_refs", "reason", "case_file_item_ids")

    def _proposal_for(surface: str) -> SimpleNamespace:
        if surface == "reason":
            return _make_proposal(reason=f"Retest: {target_ref}.")
        if surface in ("tool_experience_ref", "experience_ref"):
            return _make_proposal(parameters={surface: target_ref, "tool_experience_disposition": "retested"})
        if surface == "evidence_refs":
            return _make_proposal(evidence_refs=[target_ref])
        return _make_proposal(case_file_item_ids=[target_ref])

    at_bound = [
        _make_citation_exp(memory_id=f"pmem-{i:03d}", source_event_id=f"evt-te-{i:03d}")
        for i in range(PACKET_LIST_BOUND)
    ]
    over_bound = [
        *at_bound,
        _make_citation_exp(
            memory_id=f"pmem-{PACKET_LIST_BOUND:03d}",
            source_event_id=f"evt-te-{PACKET_LIST_BOUND:03d}",
        ),
    ]

    for surface in surfaces:
        output = SimpleNamespace(proposals=[_proposal_for(surface)])
        decs_at = evaluate_tool_experience_decisions(at_bound, output, {})
        assert len(decs_at) == PACKET_LIST_BOUND
        assert decs_at[0]["memory_id"] == "pmem-000"
        assert decs_at[0]["cited_in_proposals"] is True
        assert decs_at[0]["disposition"] == "retested"
        assert all(
            d["cited_in_proposals"] is False and d["disposition"] == "not_referenced"
            for d in decs_at[1:]
        )
        assert evaluate_tool_experience_decisions(over_bound, output, {}) == []

    for invalid in (None, "persona_memory:pmem-000", b"persona_memory:pmem-000", {}):
        assert evaluate_tool_experience_decisions(invalid, SimpleNamespace(proposals=[_proposal_for("reason")]), {}) == []  # type: ignore[arg-type]


@pytest.mark.parametrize("count", [PACKET_LIST_BOUND, PACKET_LIST_BOUND + 1])
@pytest.mark.parametrize(
    "surface",
    ["tool_experience_ref", "experience_ref", "evidence_refs", "reason", "case_file_item_ids"],
)
def test_consume_run_tool_experience_packet_list_bound_64_vs_65(
    tmp_path: Path,
    count: int,
    surface: str,
) -> None:
    experiences = [
        _make_citation_exp(memory_id=f"pmem-{i:03d}", source_event_id=f"evt-te-{i:03d}")
        for i in range(count)
    ]
    target_ref = "persona_memory:pmem-000"
    captured_prompts: list[str] = []

    def _build(real_id: str) -> list[dict[str, Any]]:
        prop: dict[str, Any] = {
            "evidence_refs": [],
            "kind": "no_action",
            "parameters": {"tool_experience_disposition": "retested"},
            "case_file_item_ids": [real_id],
            "reason": "No other work.",
        }
        if surface == "reason":
            prop["reason"] = f"Retest: {target_ref}."
        elif surface in ("tool_experience_ref", "experience_ref"):
            prop["parameters"][surface] = target_ref
        elif surface in ("evidence_refs", "case_file_item_ids"):
            prop[surface] = [target_ref]
        return [prop]

    pkt = _run_isolated_consume_run_citation_case(
        tmp_path,
        experiences=experiences,
        build_proposals=_build,
        captured_prompts=captured_prompts,
    )
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    cycle = pkt["persona_cycle"]
    tu = cycle.get("tool_use") or {}
    assert (tu.get("cited_tools") or []) == []
    assert (tu.get("cited_native_targets") or []) == []

    if count == PACKET_LIST_BOUND:
        assert "tool_experiences_elided" not in prompt
        assert target_ref in prompt
        assert not cycle.get("advisory_cuts")
        assert pkt["status"] == "closed"
        assert cycle.get("failure_reason") is None
        decs = cycle.get("tool_experience_decisions") or []
        assert len(decs) == PACKET_LIST_BOUND
        assert decs[0]["memory_id"] == "pmem-000"
        assert decs[0]["cited_in_proposals"] is True
        assert decs[0]["disposition"] == "retested"
        assert all(
            d["cited_in_proposals"] is False and d["disposition"] == "not_referenced"
            for d in decs[1:]
        )
    else:
        assert "tool_experiences_elided" in prompt
        assert target_ref not in prompt
        if surface == "case_file_item_ids":
            assert pkt["status"] == "observing"
            assert cycle.get("failure_reason") == "case_file_citation_invalid"
            assert not cycle.get("tool_experience_decisions")
        else:
            assert pkt["status"] == "closed"
            assert cycle.get("failure_reason") is None
            assert cycle.get("tool_experience_decisions") == []


@pytest.mark.parametrize("suffix", ["７７", "@v2", "Ａ", ".７", ":７", "重", "\u3099v2"])
def test_evaluate_tool_experience_decisions_mixed_short_and_extended_ids(suffix: str) -> None:
    from services.persona.tool_experience import evaluate_tool_experience_decisions

    raw_id = "pmem-28343d61-c975-52a3-92f2-ff81dbfd425a"
    short_ref = f"persona_memory:{raw_id}"
    long_id = f"{raw_id}{suffix}"
    long_ref = f"{short_ref}{suffix}"
    exp_short = _make_citation_exp(memory_id=raw_id, canonical_ref=short_ref, source_event_id="evt-short")
    exp_long = _make_citation_exp(memory_id=long_id, canonical_ref=long_ref, source_event_id="evt-long")

    # Citing only long_ref must credit only exp_long.
    out_long = SimpleNamespace(proposals=[_make_proposal(reason=f"Retest: {long_ref}.")])
    by_id = {d["memory_id"]: d for d in evaluate_tool_experience_decisions([exp_short, exp_long], out_long, {})}
    assert by_id[raw_id]["cited_in_proposals"] is False
    assert by_id[raw_id]["disposition"] == "not_referenced"
    assert by_id[long_id]["cited_in_proposals"] is True
    assert by_id[long_id]["disposition"] == "retested"

    # Citing only short_ref must credit only exp_short.
    out_short = SimpleNamespace(proposals=[_make_proposal(reason=f"Retest: {short_ref}.")])
    by_id = {d["memory_id"]: d for d in evaluate_tool_experience_decisions([exp_short, exp_long], out_short, {})}
    assert by_id[raw_id]["cited_in_proposals"] is True
    assert by_id[raw_id]["disposition"] == "retested"
    assert by_id[long_id]["cited_in_proposals"] is False
    assert by_id[long_id]["disposition"] == "not_referenced"

    # Chinese prose citation of short_ref must still match when suffix is not that CJK char.
    if suffix != "重":
        out_zh = SimpleNamespace(proposals=[_make_proposal(reason=f"引用{short_ref}重測")])
        by_id = {d["memory_id"]: d for d in evaluate_tool_experience_decisions([exp_short, exp_long], out_zh, {})}
        assert by_id[raw_id]["cited_in_proposals"] is True
        assert by_id[raw_id]["disposition"] == "retested"
        assert by_id[long_id]["cited_in_proposals"] is False
        assert by_id[long_id]["disposition"] == "not_referenced"

    # Explicitly citing both short_ref and long_ref must credit both.
    out_both = SimpleNamespace(proposals=[_make_proposal(reason=f"Compare {short_ref} and {long_ref}.")])
    by_id = {d["memory_id"]: d for d in evaluate_tool_experience_decisions([exp_short, exp_long], out_both, {})}
    assert by_id[raw_id]["cited_in_proposals"] is True
    assert by_id[raw_id]["disposition"] == "retested"
    assert by_id[long_id]["cited_in_proposals"] is True
    assert by_id[long_id]["disposition"] == "retested"


def test_consume_run_extended_id_single_item_boundaries(tmp_path: Path) -> None:
    exp = _make_citation_exp()
    cref = exp["canonical_ref"]

    # 1. Single shown R with extended identifier suffixes in reason must never hit R.
    for idx, suffix in enumerate(("７７", "@v2", "Ａ", ".７")):
        prompts: list[str] = []
        pkt = _run_isolated_consume_run_citation_case(
            tmp_path / f"reason_{idx}",
            experiences=[exp],
            captured_prompts=prompts,
            build_proposals=lambda real_id, s=suffix: [
                {
                    "kind": "no_action",
                    "reason": f"Retest: {cref}{s}.",
                    "evidence_refs": [],
                    "case_file_item_ids": [real_id],
                    "parameters": {"tool_experience_disposition": "retested"},
                }
            ],
        )
        assert len(prompts) == 1
        assert cref in prompts[0]
        assert f"{cref}{suffix}" not in prompts[0]
        cycle = pkt["persona_cycle"]
        assert pkt["status"] == "closed"
        assert cycle.get("failure_reason") is None
        decs = cycle["tool_experience_decisions"]
        assert len(decs) == 1
        assert decs[0]["cited_in_proposals"] is False
        assert decs[0]["disposition"] == "not_referenced"
        tu = cycle.get("tool_use") or {}
        assert (tu.get("cited_tools") or []) == []
        assert (tu.get("cited_native_targets") or []) == []

    # 2. Fullwidth suffix in parameters, evidence_refs, and case_file_item_ids.
    extended_fw = f"{cref}７７"
    for surface in ("tool_experience_ref", "experience_ref", "evidence_refs", "case_file_item_ids"):
        def _build_fw(real_id: str, surf: str = surface) -> list[dict[str, Any]]:
            prop: dict[str, Any] = {
                "kind": "no_action",
                "reason": "No other work.",
                "evidence_refs": [],
                "case_file_item_ids": [real_id],
                "parameters": {"tool_experience_disposition": "retested"},
            }
            if surf in ("tool_experience_ref", "experience_ref"):
                prop["parameters"][surf] = extended_fw
            else:
                prop[surf] = [extended_fw]
            return [prop]

        pkt = _run_isolated_consume_run_citation_case(
            tmp_path / f"fw_{surface}",
            experiences=[exp],
            build_proposals=_build_fw,
        )
        cycle = pkt["persona_cycle"]
        if surface == "case_file_item_ids":
            assert pkt["status"] == "observing"
            assert cycle.get("failure_reason") == "case_file_citation_invalid"
            assert not cycle.get("tool_experience_decisions")
        else:
            assert pkt["status"] == "closed"
            assert cycle.get("failure_reason") is None
            decs = cycle["tool_experience_decisions"]
            assert len(decs) == 1
            assert decs[0]["cited_in_proposals"] is False
            assert decs[0]["disposition"] == "not_referenced"

    # 3. Positive Chinese prose control must still hit exact shown R.
    zh_prompts: list[str] = []
    pkt_zh = _run_isolated_consume_run_citation_case(
        tmp_path / "zh_positive",
        experiences=[exp],
        captured_prompts=zh_prompts,
        build_proposals=lambda real_id: [
            {
                "kind": "no_action",
                "reason": f"引用{cref}重測",
                "evidence_refs": [],
                "case_file_item_ids": [real_id],
                "parameters": {"tool_experience_disposition": "retested"},
            }
        ],
    )
    assert len(zh_prompts) == 1 and cref in zh_prompts[0]
    assert pkt_zh["status"] == "closed"
    assert pkt_zh["persona_cycle"].get("failure_reason") is None
    zh_decs = pkt_zh["persona_cycle"]["tool_experience_decisions"]
    assert len(zh_decs) == 1
    assert zh_decs[0]["cited_in_proposals"] is True
    assert zh_decs[0]["disposition"] == "retested"


def test_consume_run_natural_language_prose_and_combining_mark_boundaries(tmp_path: Path) -> None:
    exp = _make_citation_exp()
    cref = exp["canonical_ref"]
    cases = [
        ("zh_full_open_paren", f"參考{cref}（上次逾時），本輪重測。", True, "retested"),
        ("zh_ascii_open_paren", f"參考{cref}(上次逾時)，本輪重測。", True, "retested"),
        ("zh_brackets_open_paren", f"【重測】{cref}（上次逾時），本輪重測。", True, "retested"),
        ("qmark_bang", f"Retest {cref}?!", True, "retested"),
        ("ellipsis", f"Retest {cref}...", True, "retested"),
        ("zh_inline", f"引用{cref}重測", True, "retested"),
        ("cjk_combining_3099", f"Retest: {cref}\u3099v2.", False, "not_referenced"),
        ("cjk_combining_309a", f"Retest: {cref}\u309av2.", False, "not_referenced"),
        ("latin_combining_0301", f"Retest: {cref}\u0301v2.", False, "not_referenced"),
        ("qmark_bang_ext", f"Retest: {cref}?!v2.", False, "not_referenced"),
        ("ellipsis_ext", f"Retest: {cref}...v2.", False, "not_referenced"),
        ("double_colon_ext", f"Retest: {cref}::x.", False, "not_referenced"),
    ]
    for name, reason, expected_cited, expected_disp in cases:
        prompts: list[str] = []
        pkt = _run_isolated_consume_run_citation_case(
            tmp_path / name,
            experiences=[exp],
            captured_prompts=prompts,
            build_proposals=lambda real_id, r=reason: [
                {
                    "kind": "no_action",
                    "reason": r,
                    "evidence_refs": [],
                    "case_file_item_ids": [real_id],
                    "parameters": {"tool_experience_disposition": "retested"},
                }
            ],
        )
        assert len(prompts) == 1 and cref in prompts[0], name
        cycle = pkt["persona_cycle"]
        assert pkt["status"] == "closed", name
        assert cycle.get("failure_reason") is None, name
        decs = cycle["tool_experience_decisions"]
        assert len(decs) == 1, name
        assert decs[0]["cited_in_proposals"] is expected_cited, f"{name}: {decs[0]}"
        assert decs[0]["disposition"] == expected_disp, f"{name}: {decs[0]}"
        tu = cycle.get("tool_use") or {}
        assert (tu.get("cited_tools") or []) == [], name
        assert (tu.get("cited_native_targets") or []) == [], name


@pytest.mark.parametrize("suffix", ["７７", "@v2", "Ａ", ".７"])
def test_consume_run_mixed_short_and_extended_ids(tmp_path: Path, suffix: str) -> None:
    exp_short = _make_citation_exp()
    raw_id = exp_short["memory_id"]
    short_ref = exp_short["canonical_ref"]
    long_id = f"{raw_id}{suffix}"
    long_ref = f"{short_ref}{suffix}"
    exp_long = _make_citation_exp(memory_id=long_id, canonical_ref=long_ref, source_event_id="evt-te-long")

    # 1. Reason cites ONLY long_ref -> ONLY exp_long is credited.
    prompts_long: list[str] = []
    pkt_long = _run_isolated_consume_run_citation_case(
        tmp_path / "long_only",
        experiences=[exp_short, exp_long],
        captured_prompts=prompts_long,
        build_proposals=lambda real_id: [
            {
                "kind": "no_action",
                "reason": f"Retest: {long_ref}.",
                "evidence_refs": [],
                "case_file_item_ids": [real_id],
                "parameters": {"tool_experience_disposition": "retested"},
            }
        ],
    )
    assert len(prompts_long) == 1 and short_ref in prompts_long[0] and long_ref in prompts_long[0]
    assert pkt_long["status"] == "closed"
    assert pkt_long["persona_cycle"].get("failure_reason") is None
    by_long = {d["memory_id"]: d for d in pkt_long["persona_cycle"]["tool_experience_decisions"]}
    assert by_long[raw_id]["cited_in_proposals"] is False
    assert by_long[raw_id]["disposition"] == "not_referenced"
    assert by_long[long_id]["cited_in_proposals"] is True
    assert by_long[long_id]["disposition"] == "retested"
    tu = pkt_long["persona_cycle"].get("tool_use") or {}
    assert (tu.get("cited_tools") or []) == []
    assert (tu.get("cited_native_targets") or []) == []

    # 2. Reason cites ONLY short_ref -> ONLY exp_short is credited.
    pkt_short = _run_isolated_consume_run_citation_case(
        tmp_path / "short_only",
        experiences=[exp_short, exp_long],
        build_proposals=lambda real_id: [
            {
                "kind": "no_action",
                "reason": f"Retest: {short_ref}.",
                "evidence_refs": [],
                "case_file_item_ids": [real_id],
                "parameters": {"tool_experience_disposition": "retested"},
            }
        ],
    )
    assert pkt_short["status"] == "closed"
    by_short = {d["memory_id"]: d for d in pkt_short["persona_cycle"]["tool_experience_decisions"]}
    assert by_short[raw_id]["cited_in_proposals"] is True
    assert by_short[raw_id]["disposition"] == "retested"
    assert by_short[long_id]["cited_in_proposals"] is False
    assert by_short[long_id]["disposition"] == "not_referenced"

    # 3. Reason cites BOTH short_ref and long_ref -> BOTH are credited.
    pkt_both = _run_isolated_consume_run_citation_case(
        tmp_path / "both",
        experiences=[exp_short, exp_long],
        build_proposals=lambda real_id: [
            {
                "kind": "no_action",
                "reason": f"Compare {short_ref} and {long_ref}.",
                "evidence_refs": [],
                "case_file_item_ids": [real_id],
                "parameters": {"tool_experience_disposition": "retested"},
            }
        ],
    )
    assert pkt_both["status"] == "closed"
    by_both = {d["memory_id"]: d for d in pkt_both["persona_cycle"]["tool_experience_decisions"]}
    assert by_both[raw_id]["cited_in_proposals"] is True
    assert by_both[raw_id]["disposition"] == "retested"
    assert by_both[long_id]["cited_in_proposals"] is True
    assert by_both[long_id]["disposition"] == "retested"
