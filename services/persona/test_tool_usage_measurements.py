"""Unit, contract, service-integration, and live HTTP E2E tests for PERSONA-TOOL-P3-A-20261201.

Verifies:
1. Zero-with-source cost semantics vs unknown cost & owner-billing vs model-estimate separation.
2. Failure taxonomy (refused, rate_limited, timeout, upstream_error, no_data, validation_failed,
   pending, success) strictly separated from strategy_alpha_status (strategy_no_alpha != tool failure).
3. Reproducibility states (pending, verified, diverged, unavailable) and independent replay linkage
   without double-counting execution attempts or costs.
4. Owner-only 4-dimension evidence quality (Persona self-assessment rejected 403; missing checks
   explicitly listed).
5. Privacy, natural-language rejection, direct PATCH/HarnessPatch protection, and cross-tenant
   isolation (403/404 with zero leakage).
6. Replay deduplication vs real retry, concurrent/out-of-order CAS convergence (timeout-then-success),
   restart persistence, legacy pre-P3-A record readback, bounded compaction caps, and rollback switch.
7. Real multi-producer HTTP E2E reconciliation (Gateway Broker SQLite + real HTTP Research Authority
   uvicorn + real vectorbt backtest & replay + Persona owner FastAPI uvicorn) for 1 real success,
   1 real failure/timeout, and 1 controlled retry, plus executable read-only CLI --probe.
"""

from __future__ import annotations

import copy
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.foundation.reliable_delivery import AtomicJsonRecordStore
from services.persona.harness import HarnessSurface, PersistentHarnessOwner
from services.persona.tool_experience import consolidate_tool_measurements_for_experience
from services.persona.tool_usage_measurements import (
    MAX_RECEIPT_RECORDS_PER_PERSONA,
    MAX_WORK_SUMMARIES_PER_PERSONA,
    PersistentToolMeasurementOwner,
    validate_and_normalize_replay_receipt,
    TOOL_MEASUREMENTS_METADATA_KEY,
    _recompute_work_summary,
    ToolMeasurementError,
    classify_tool_outcome,
    normalize_cost_measurement,
    normalize_evidence_quality,
    normalize_reproducibility,
    probe_p3a_tool_measurements,
    reconcile_tool_measurements,
    validate_and_normalize_receipt,
)
from services.persona.write_owner import (
    CreatePersonaRequest,
    PersistentPersonaOwner,
    create_app,
)
from services.runtime_auth_inbound import encode_jwt_hs256

_ADAPTER_DIR = str(Path(__file__).resolve().parents[1] / "openclaw-gateway-adapter")
if _ADAPTER_DIR not in sys.path:
    sys.path.insert(0, _ADAPTER_DIR)
from persona_tool_broker import (  # noqa: E402
    DEFAULT_RUN_LIMITS,
    PERSONA_AGENT_TOOL_PROFILE,
    PERSONA_MARKET_DATA_SNAPSHOT_TOOL,
    PERSONA_QUANT_DIAGNOSTICS_TOOL,
    PERSONA_RESEARCH_BACKTEST_TOOL,
    PURPOSE_DAILY_CYCLE,
    QUANT_DIAGNOSTICS_MCP_SERVER_ID,
    QUANT_DIAGNOSTICS_SCHEMA_DIGEST,
    QUANT_DIAGNOSTICS_TOOL_VERSION,
    RESEARCH_BACKTEST_MCP_SERVER_ID,
    RESEARCH_BACKTEST_SCHEMA_DIGEST,
    RESEARCH_BACKTEST_TOOL_VERSION,
    BrokerConfig,
    BrokerRefusal,
    PersonaToolBroker,
    ResearchWorkerCallError,
)


JWT_SECRET = "test-p3a-jwt-secret-0123456789abcdef"


def _mint_jwt(*, sub: str, roles: list[str], tenant_id: str, token_kind: str = "operator") -> str:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    return encode_jwt_hs256(
        {
            "sub": sub,
            "roles": roles,
            "tenant_id": tenant_id,
            "token_kind": token_kind,
            "iss": "pantheon-test-iss",
            "aud": "pantheon-test-aud",
            "iat": now_ts - 10,
            "exp": now_ts + 3600,
        },
        secret=JWT_SECRET,
    )


def _configure_auth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_ISSUER", "pantheon-test-iss")
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_AUDIENCE", "pantheon-test-aud")
    monkeypatch.setenv("PANTHEON_AUTH_REQUIRED", "true")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_receipt(
    *,
    source_event_id: str,
    attempt_id: str,
    work_ref: str,
    tenant_id: str = "tenant-alpha",
    persona_id: str = "persona-alpha",
    producer: str = "research-experiment-authority",
    producer_revision: str = "vectorbt:1.1.1",
    source_kind: str = "research_owner_receipt",
    effective_tool: str = "research_run_backtest",
    tool_version: str = "1.0.0",
    outcome_category: str = "success",
    reason: str = "",
    strategy_alpha_status: str = "strategy_no_alpha",
    cost: dict[str, Any] | None = None,
    duration_ms: int | str = 42,
    evidence_quality: dict[str, Any] | None = None,
    reproducibility: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "source_event_id": source_event_id,
        "attempt_id": attempt_id,
        "work_ref": work_ref,
        "run_ref": "ptr-run-1",
        "run_id": "run-host-1",
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "producer": producer,
        "producer_revision": producer_revision,
        "source_kind": source_kind,
        "effective_tool": effective_tool,
        "tool_version": tool_version,
        "profile_revision": "rev-1",
        "outcome": outcome_category,
        "outcome_category": outcome_category,
        "reason": reason,
        "strategy_alpha_status": strategy_alpha_status,
        "cost": (
            cost
            if cost is not None
            else {
                "unit": "compute_run",
                "quantity": 1,
                "amount": 0.0,
                "currency": "USD",
                "source": "pantheon_research_local_compute_zero_marginal",
                "billing_kind": "owner_metered",
                "is_estimated": False,
            }
        ),
        "timing": {
            "queued_at": "2026-12-07T10:00:00Z",
            "started_at": "2026-12-07T10:00:01Z",
            "completed_at": None if outcome_category == "pending" else "2026-12-07T10:00:02Z",
            "monotonic_duration_ms": duration_ms,
            "owner_duration_ms": duration_ms,
        },
        "reproducibility": (
            reproducibility
            if reproducibility is not None
            else {
                "status": "pending",
                "input_digest": "sha256:" + "a" * 64,
                "result_digest": "sha256:" + "b" * 64,
                "code_digest": "sha256:" + "c" * 64,
                "env_digest": "sha256:" + "d" * 64,
                "tolerance": {"abs_tol": 1e-9, "rel_tol": 1e-7},
            }
        ),
        "evidence_quality": (
            evidence_quality
            if evidence_quality is not None
            else {
                "assessed_by": "owner:research-experiment-authority",
                "persona_self_assessment_allowed": False,
                "checks": {
                    "provenance_traceable": {"status": "pass", "reason": "real_owner_receipt", "evidence_refs": ["run:1"]},
                    "pit_and_entitlement_complete": {"status": "pass", "reason": "pit_verified", "evidence_refs": ["snap:1"]},
                    "independent_readback": {"status": "pass", "reason": "get_readback_ok", "evidence_refs": ["art:1"]},
                    "sample_and_method_fit": {"status": "pass", "reason": "prespecified_oos", "evidence_refs": ["run:1"]},
                },
            }
        ),
        "artifact_refs": ["authority_run:run-1", "result_digest:sha256:" + "b" * 64],
    }


def _make_persona_owner(tmp_path: Path, *, tenant_id: str = "tenant-alpha", persona_id: str = "persona-alpha") -> tuple[PersistentPersonaOwner, Any]:
    store_path = tmp_path / "personas.json"
    owner = PersistentPersonaOwner.from_json_path(store_path)
    owner.create(
        CreatePersonaRequest(
            persona_id=persona_id,
            name="Alpha Quant",
            mandate="Taiwan equity research",
            tenant_id=tenant_id,
            actor_id="owner-admin",
            lifecycle_state="draft",
            strategy_family="momentum",
            workspace_ref=f"/workspaces/{persona_id}",
            tool_profile_id="tp-1",
            route_policy_id="rp-1",
            consult_policy_id="cp-1",
        )
    )
    return owner, store_path


def test_cost_zero_with_source_vs_unknown_and_model_estimate_separation():
    # Free (0) with explicit owner-metered source stays numeric 0.0.
    zero_valid = normalize_cost_measurement({
        "unit": "compute_run",
        "quantity": 1,
        "amount": 0.0,
        "currency": "USD",
        "source": "pantheon_research_local_compute_zero_marginal",
        "billing_kind": "owner_metered",
        "is_estimated": False,
    })
    assert zero_valid["amount"] == 0.0
    assert zero_valid["is_estimated"] is False
    assert zero_valid["source"] == "pantheon_research_local_compute_zero_marginal"

    # Zero WITHOUT explicit source or without owner_metered billing_kind is coerced to "unknown".
    zero_no_source = normalize_cost_measurement({
        "unit": "call",
        "quantity": 1,
        "amount": 0.0,
        "currency": "USD",
        "source": "",
        "billing_kind": "owner_metered",
    })
    assert zero_no_source["amount"] == "unknown"
    assert zero_no_source["is_estimated"] is True

    zero_model_est = normalize_cost_measurement({
        "unit": "call",
        "quantity": 1,
        "amount": 0.0,
        "currency": "USD",
        "source": "model_estimate",
        "billing_kind": "model_estimate",
    })
    assert zero_model_est["amount"] == "unknown"
    assert zero_model_est["is_estimated"] is True

    # Absent cost -> explicit unknown + is_estimated=True.
    absent = normalize_cost_measurement(None)
    assert absent["amount"] == "unknown"
    assert absent["unit"] == "unknown"
    assert absent["currency"] == "unknown"
    assert absent["is_estimated"] is True


def test_outcome_taxonomy_strategy_alpha_separation_and_privacy_guards():
    assert classify_tool_outcome(outcome="ok") == ("success", False)
    assert classify_tool_outcome(outcome="refused", reason="tenant_mismatch", status_code=403) == ("refused", False)
    assert classify_tool_outcome(outcome="refused", reason="run_call_limit_exceeded", status_code=429) == ("rate_limited", True)
    assert classify_tool_outcome(outcome="unavailable", reason="research_worker_gateway_timeout", status_code=504) == ("timeout", True)
    assert classify_tool_outcome(outcome="unavailable", reason="research_worker_gateway_unreachable", status_code=503) == ("upstream_error", True)
    assert classify_tool_outcome(outcome="refused", reason="dataset_records_missing", status_code=422) == ("no_data", False)
    assert classify_tool_outcome(outcome="refused", reason="invalid_parameters", status_code=422) == ("validation_failed", False)
    assert classify_tool_outcome(outcome="delegated") == ("pending", False)

    # Tool success + strategy_no_alpha stays separated (tool succeeded, strategy had no alpha).
    rec_no_alpha = validate_and_normalize_receipt(
        _make_receipt(
            source_event_id="ev-no-alpha",
            attempt_id="att-no-alpha",
            work_ref="work-no-alpha",
            outcome_category="success",
            strategy_alpha_status="strategy_no_alpha",
        ),
        expected_tenant_id="tenant-alpha",
        expected_persona_id="persona-alpha",
    )
    assert rec_no_alpha["outcome_category"] == "success"
    assert rec_no_alpha["strategy_alpha_status"] == "strategy_no_alpha"

    # Tool timeout must NOT report strategy_no_alpha.
    rec_timeout = validate_and_normalize_receipt(
        _make_receipt(
            source_event_id="ev-timeout",
            attempt_id="att-timeout",
            work_ref="work-timeout",
            outcome_category="timeout",
            strategy_alpha_status="strategy_no_alpha",
        ),
        expected_tenant_id="tenant-alpha",
        expected_persona_id="persona-alpha",
    )
    assert rec_timeout["outcome_category"] == "timeout"
    assert rec_timeout["strategy_alpha_status"] == "unknown"

    # Natural language / model self-report provenance rejected fail-closed.
    for bad_kind in ("natural_language", "llm_text", "model_claim", "persona_self_report"):
        with pytest.raises(ToolMeasurementError) as exc_info:
            validate_and_normalize_receipt(
                _make_receipt(
                    source_event_id="ev-nl",
                    attempt_id="att-nl",
                    work_ref="work-nl",
                    source_kind=bad_kind,
                ),
                expected_tenant_id="tenant-alpha",
                expected_persona_id="persona-alpha",
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.reason == "unverified_receipt_provenance"

    # Persona self-assessed evidence quality rejected fail-closed.
    with pytest.raises(ToolMeasurementError) as exc_info:
        normalize_evidence_quality({"assessed_by": "persona:alpha", "checks": {}})
    assert exc_info.value.status_code == 403
    assert exc_info.value.reason == "persona_self_assessment_forbidden"

    with pytest.raises(ToolMeasurementError) as exc_info:
        normalize_evidence_quality({"assessed_by": "owner:research", "persona_self_assessment_allowed": True})
    assert exc_info.value.status_code == 403
    assert exc_info.value.reason == "persona_self_assessment_forbidden"

    # Missing quality dimension explicitly surfaced.
    eq_partial = normalize_evidence_quality({
        "assessed_by": "owner:research",
        "checks": {
            "provenance_traceable": {"status": "pass", "reason": "ok"},
            "pit_and_entitlement_complete": {"status": "pass", "reason": "ok"},
            # independent_readback & sample_and_method_fit intentionally omitted
        },
    })
    assert eq_partial["overall_status"] == "incomplete"
    assert set(eq_partial["missing_dimensions"]) == {"independent_readback", "sample_and_method_fit"}

    # Privacy guard rejects raw parameters, memory text, raw rows, credentials/secrets.
    for forbidden_key in ("raw_params", "params", "rows", "memory_text", "token", "secret", "api_key", "authorization"):
        bad = _make_receipt(source_event_id="ev-priv", attempt_id="att-priv", work_ref="work-priv")
        bad[forbidden_key] = "sensitive-value"
        with pytest.raises(ToolMeasurementError) as exc_info:
            validate_and_normalize_receipt(
                bad, expected_tenant_id="tenant-alpha", expected_persona_id="persona-alpha"
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.reason == "privacy_violation_forbidden_field"

    # Reproducibility states distinguishable: pending / verified / diverged / unavailable.
    assert normalize_reproducibility(None)["status"] == "unavailable"
    assert normalize_reproducibility({"input_digest": "sha256:1234"})["status"] == "pending"
    assert normalize_reproducibility({"status": "verified", "result_digest": "sha256:1234"})["status"] == "verified"
    assert normalize_reproducibility({"status": "diverged", "result_digest": "sha256:1234"})["status"] == "diverged"


def test_http_dedup_retry_concurrency_restart_legacy_isolation_rollback_and_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _configure_auth_env(monkeypatch)
    owner, store_path = _make_persona_owner(tmp_path, tenant_id="tenant-alpha", persona_id="persona-alpha")
    app = create_app(owner=owner)
    client = TestClient(app)

    tok_a_mut = _mint_jwt(sub="ops-a", roles=["persona.admin", "operator"], tenant_id="tenant-alpha")
    tok_a_read = _mint_jwt(sub="reader-a", roles=["operator"], tenant_id="tenant-alpha")
    tok_b_read = _mint_jwt(sub="reader-b", roles=["operator"], tenant_id="tenant-beta")
    hdr_a_mut = {"Authorization": f"Bearer {tok_a_mut}", "X-Tenant-Id": "tenant-alpha", "Idempotency-Key": "idem-1"}
    hdr_a_read = {"Authorization": f"Bearer {tok_a_read}", "X-Tenant-Id": "tenant-alpha"}
    hdr_b_read = {"Authorization": f"Bearer {tok_b_read}", "X-Tenant-Id": "tenant-beta"}

    # 1. Legacy persona with zero tool_usage_measurements metadata reads cleanly.
    r_legacy = client.get("/api/personas/persona-alpha/tool-measurements", headers=hdr_a_read)
    assert r_legacy.status_code == 200, r_legacy.text
    assert r_legacy.json()["legacy_record_without_measurements"] is True
    assert r_legacy.json()["aggregates"]["work_denominator"] == 0
    assert r_legacy.json()["aggregates"]["work_success_rate"] == "unknown"

    # 2. Direct PATCH /api/personas and HarnessPatch cannot forge tool_usage_measurements.
    r_patch = client.patch(
        "/api/personas/persona-alpha",
        headers=hdr_a_mut,
        json={"actor_id": "ops-a", "metadata": {"tool_usage_measurements": {"receipts": []}}},
    )
    assert r_patch.status_code in {400, 422}

    from services.persona.harness import validate_harness_learning_change

    harness_reasons = validate_harness_learning_change(
        "tool_profile",
        {"tool_usage_measurements": {"forged": True}},
    )
    assert harness_reasons and "use_tool_capability_request" in harness_reasons

    # 3. Real success (work-1), real failure/timeout (work-2 attempt 1), controlled retry (work-2 attempt 2),
    #    plus missing-cost attempt (work-3) — with metered costs on work-2 to prove exact billing!
    r_w1 = _make_receipt(
        source_event_id="ev-w1-a1",
        attempt_id="att-w1-1",
        work_ref="work-1",
        outcome_category="success",
        strategy_alpha_status="strategy_signal_observed",
        duration_ms=120,
    )
    r_w2_timeout = _make_receipt(
        source_event_id="ev-w2-a1",
        attempt_id="att-w2-1",
        work_ref="work-2",
        outcome_category="timeout",
        reason="research_worker_gateway_timeout",
        strategy_alpha_status="unknown",
        cost={
            "unit": "compute_second",
            "quantity": 15,
            "amount": 0.15,
            "currency": "USD",
            "source": "rwg_metered_compute",
            "billing_kind": "owner_metered",
            "is_estimated": False,
        },
        duration_ms=15000,
    )
    r_w2_retry_ok = _make_receipt(
        source_event_id="ev-w2-a2",
        attempt_id="att-w2-2",
        work_ref="work-2",
        outcome_category="success",
        strategy_alpha_status="strategy_no_alpha",
        cost={
            "unit": "compute_second",
            "quantity": 4,
            "amount": 0.04,
            "currency": "USD",
            "source": "rwg_metered_compute",
            "billing_kind": "owner_metered",
            "is_estimated": False,
        },
        duration_ms=400,
    )
    # Deliberately omit cost and independent_readback on work-3 -> must surface unknown & incomplete.
    r_w3_missing = _make_receipt(
        source_event_id="ev-w3-a1",
        attempt_id="att-w3-1",
        work_ref="work-3",
        outcome_category="upstream_error",
        reason="upstream_503",
        cost=None,
        duration_ms="unknown",
        evidence_quality={
            "assessed_by": "owner:openclaw-gateway-adapter",
            "persona_self_assessment_allowed": False,
            "checks": {
                "provenance_traceable": {"status": "pass", "reason": "recorded"},
            },
        },
    )
    r_w3_missing["cost"] = None  # Explicitly absent

    # Out-of-order + concurrent delivery across threads: deliver retry_ok BEFORE timeout alongside replays!
    def _post_one(payload: dict[str, Any], idem: str) -> int:
        res = client.post(
            "/api/personas/persona-alpha/tool-measurements/receipts",
            headers={**hdr_a_mut, "Idempotency-Key": idem},
            json={"receipts": [payload]},
        )
        return res.status_code

    batch = [
        (r_w2_retry_ok, "idem-o1"),
        (r_w2_timeout, "idem-o2"),
        (r_w2_retry_ok, "idem-o3-replay"),  # Exact replay of retry_ok!
        (r_w2_timeout, "idem-o4-replay"),   # Exact replay of timeout!
        (r_w1, "idem-o5"),
        (r_w3_missing, "idem-o6"),
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(lambda item: _post_one(item[0], item[1]), batch))
    assert all(c in {200, 201} for c in codes), codes

    # Conflicting payload with same source_event_id -> 409 receipt_conflict.
    r_conflict = copy.deepcopy(r_w1)
    r_conflict["timing"]["monotonic_duration_ms"] = 9999
    res_conflict = client.post(
        "/api/personas/persona-alpha/tool-measurements/receipts",
        headers={**hdr_a_mut, "Idempotency-Key": "idem-conflict"},
        json={"receipts": [r_conflict]},
    )
    assert res_conflict.status_code == 409
    assert res_conflict.json()["detail"]["reason"] == "receipt_conflict"

    # Attach an independent replay receipt for work-1 -> verified without adding attempt or cost!
    res_replay = client.post(
        "/api/personas/persona-alpha/tool-measurements/replays",
        headers={**hdr_a_mut, "Idempotency-Key": "idem-rep-1"},
        json={
            "replay_receipt": {
                "replay_receipt_id": "replay-w1-1",
                "original_attempt_id": "att-w1-1",
                "original_source_event_id": "ev-w1-a1",
                "work_ref": "work-1",
                "tenant_id": "tenant-alpha",
                "persona_id": "persona-alpha",
                "verifier": "verifier:research-experiment-authority-replay",
                "status": "verified",
                "input_digest": "sha256:" + "a" * 64,
                "result_digest": "sha256:" + "b" * 64,
                "tolerance": {"abs_tol": 1e-9, "rel_tol": 1e-7},
            }
        },
    )
    assert res_replay.status_code == 201, res_replay.text
    assert res_replay.json()["work_summary"]["reproducibility_status"] == "verified"
    assert res_replay.json()["work_summary"]["attempt_count"] == 1

    # Readback & independent reconciliation.
    view = client.get("/api/personas/persona-alpha/tool-measurements", headers=hdr_a_read).json()
    agg = view["aggregates"]
    assert agg["work_denominator"] == 3
    assert agg["successful_works"] == 2  # work-1 + work-2 (timeout-then-success converged!)
    assert agg["failed_works"] == 1      # work-3
    assert agg["attempt_denominator"] == 4  # w1(1) + w2(2) + w3(1), replays did NOT double-count!
    assert agg["receipt_count"] == 4
    assert agg["replay_receipt_count"] == 1
    assert agg["attempt_outcome_counts"]["timeout"] == 1
    assert agg["attempt_outcome_counts"]["success"] == 2
    assert agg["attempt_outcome_counts"]["upstream_error"] == 1
    assert agg["owner_metered_cost_by_currency"]["USD"] == pytest.approx(0.19)  # 0.0 + 0.15 + 0.04, no double-count!
    assert agg["zero_with_source_attempts"] == 1
    assert agg["unknown_cost_attempts"] == 1

    w2 = view["works"]["work-2"]
    assert w2["work_outcome"] == "success"
    assert w2["attempt_count"] == 2
    assert w2["retry_count"] == 1
    assert w2["cost_summary"]["owner_metered_totals_by_currency"]["USD"] == pytest.approx(0.19)

    w3 = view["works"]["work-3"]
    assert w3["cost_summary"]["has_unknown_cost"] is True
    assert w3["timing_summary"]["total_monotonic_duration_ms"] == "unknown"
    assert w3["evidence_quality_status"] == "incomplete"
    assert "independent_readback" in w3["evidence_quality_missing_dimensions"]

    # Independent cross-producer reconciliation passes even when producer list contains duplicate replays.
    recon = reconcile_tool_measurements(
        producer_receipts=[r_w1, r_w2_timeout, r_w2_retry_ok, r_w2_retry_ok, r_w3_missing],
        persona_measurement_view=view,
        expected_tenant_id="tenant-alpha",
        expected_persona_id="persona-alpha",
    )
    assert recon["passed"] is True, recon
    assert recon["expected_deduplicated_receipts"] == 4
    assert recon["expected_work_count"] == 3

    # 4. Cross-tenant isolation: tenant-beta cannot read tenant-alpha's summary or work.
    r_x1 = client.get("/api/personas/persona-alpha/tool-measurements", headers=hdr_b_read)
    assert r_x1.status_code == 404
    r_x2 = client.get("/api/personas/persona-alpha/tool-measurements/works/work-2", headers=hdr_b_read)
    assert r_x2.status_code == 404

    # 5. Service restart persistence: new PersistentPersonaOwner + FastAPI app from same store file.
    restarted_owner = PersistentPersonaOwner.from_json_path(store_path)
    restarted_client = TestClient(create_app(owner=restarted_owner))
    restarted_view = restarted_client.get("/api/personas/persona-alpha/tool-measurements", headers=hdr_a_read).json()
    assert restarted_view["aggregates"] == view["aggregates"]
    assert restarted_view["works"]["work-2"]["work_outcome"] == "success"

    # 6. Rollback drill: disabling projection stops new writes (503) while keeping readback intact (zero recompute).
    monkeypatch.setenv("PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED", "false")
    r_disabled_write = restarted_client.post(
        "/api/personas/persona-alpha/tool-measurements/receipts",
        headers={**hdr_a_mut, "Idempotency-Key": "idem-rollback"},
        json={"receipts": [_make_receipt(source_event_id="ev-rb", attempt_id="att-rb", work_ref="work-rb")]},
    )
    assert r_disabled_write.status_code == 503
    assert r_disabled_write.json()["detail"]["reason"] == "measurement_projection_disabled"
    after_rb = restarted_client.get("/api/personas/persona-alpha/tool-measurements", headers=hdr_a_read).json()
    assert after_rb["projection_enabled"] is False
    assert after_rb["aggregates"] == view["aggregates"]
    monkeypatch.setenv("PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED", "true")

    # 7. Bounded compaction cap: ingest > MAX_RECEIPT_RECORDS_PER_PERSONA receipts in batches.
    meas_owner = PersistentToolMeasurementOwner(restarted_owner)
    for start in range(0, MAX_RECEIPT_RECORDS_PER_PERSONA + 30, 50):
        chunk = [
            _make_receipt(
                source_event_id=f"ev-cap-{i}",
                attempt_id=f"att-cap-{i}",
                work_ref=f"work-cap-{i}",
            )
            for i in range(start, min(start + 50, MAX_RECEIPT_RECORDS_PER_PERSONA + 30))
        ]
        meas_owner.record_receipts(
            persona_id="persona-alpha",
            tenant_id="tenant-alpha",
            receipts=chunk,
            actor_id="ops-a",
        )
    capped_view = meas_owner.get_measurements(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert len(capped_view["receipts"]) <= MAX_RECEIPT_RECORDS_PER_PERSONA
    assert len(capped_view["works"]) <= MAX_WORK_SUMMARIES_PER_PERSONA


@pytest.fixture
def receipt_cycle(tmp_path):
    from services.persona.persona_cycle_controller import CycleOwners, PersonaCycleController

    owner, _ = _make_persona_owner(tmp_path)
    persona = owner.list_json()[0]
    run = dict(run_ref="ptr-run-1", purpose="daily_cycle", tenant_id="tenant-alpha",
               persona_id="persona-alpha", profile_revision="rev-1")
    record = dict(run, run_id="run-host-1", calls=[], proposals=[])
    broker = SimpleNamespace(register_run=lambda *a, **kw: run, run_record=lambda ref: record)
    controller = PersonaCycleController(
        None, CycleOwners(owner, None), store_path=tmp_path / "cycle.jsonl", tool_broker=broker,
        turn_runner=lambda pid, *a, **kw: SimpleNamespace(status="completed", persona_id=pid, response_id="run-host-1"),
    )
    return controller, persona, record


def _broker_call(i):
    m = _make_receipt(source_event_id=f"broker:ptr-run-1:{i}", attempt_id=str(i),
                      work_ref=f"work:{i}", source_kind="broker_receipt")
    m["outcome"] = "ok"
    return {"tool": m["effective_tool"], "outcome": "ok", "measurement": m}


def test_receipt_cycle_scope_provenance_and_native_authorization(receipt_cycle):
    from services.persona.persona_cycle_controller import ToolRecordError

    controller, persona, record = receipt_cycle
    valid = _broker_call(0)
    record["calls"] = [valid, {"tool": "tool_search", "outcome": "ok", "reason": "native_authorized"},
                       {"tool": "read", "outcome": "ok"}]
    for i, (key, value) in enumerate([
        ("tenant_id", "tenant-other"), ("persona_id", "persona-other"), ("run_ref", "ptr-other"),
        ("run_id", "other"), ("profile_revision", "rev-other"), ("effective_tool", "other"),
        ("source_kind", "natural_language"), ("producer", "model:self"), ("raw_params", "private"),
        ("source_event_id", ["invalid"]),
    ], 1):
        bad = _broker_call(i)
        bad["measurement"][key] = value
        record["calls"].append(bad)
    # A forged success cannot override the actual broker refusal.
    record["calls"].append(dict(_broker_call(11), outcome="refused"))
    use = {}
    with pytest.raises(ToolRecordError, match="no_proposal_submitted"):
        controller._brokered_turn(persona, "private", use)
    assert use["measurement_delivery"] == {
        "run_ref": "ptr-run-1", "added": 1, "replayed": 0, "rejected": 11, "pending": 0, "native_unmeasured": 1,
    }
    assert use["tool_measurements_summary"]["outcome_counts"] == {"success": 1}
    assert "private" not in json.dumps(use)
    owner = controller.owners.tool_measurement_owner
    with pytest.raises(ToolMeasurementError, match="Persona not found"):
        owner.get_measurements(persona_id="persona-alpha", tenant_id="tenant-other")

    # Even an internally consistent foreign envelope must fail owner registration checks.
    foreign = _broker_call(12)
    foreign["measurement"]["tenant_id"] = record["tenant_id"] = "tenant-other"
    record["calls"] = [foreign]
    with pytest.raises(ToolRecordError, match="no_proposal_submitted"):
        controller._brokered_turn(persona, "revision", use, revision=True)
    assert use["revision_measurement_delivery"]["rejected"] == 1
    assert use["measurement_delivery"]["added"] == 1
    view = owner.get_measurements(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert [r["source_event_id"] for r in view["receipts"]] == [valid["measurement"]["source_event_id"]]


def test_receipt_cycle_timeout_lost_ack_replay_and_rollback(receipt_cycle, monkeypatch):
    from services.persona.persona_cycle_controller import ToolRecordError

    controller, persona, record = receipt_cycle
    record["calls"] = [_broker_call(i) for i in range(51)]
    owner = controller.owners.tool_measurement_owner
    write = owner.record_receipts
    sizes = []

    def lose_first_ack(**kwargs):
        sizes.append(len(kwargs["receipts"]))
        result = write(**kwargs)
        if len(sizes) == 1:
            raise OSError("private storage detail")
        return result

    def timeout(*args, **kwargs):
        raise TimeoutError("private turn detail")

    monkeypatch.setattr(owner, "record_receipts", lose_first_ack)
    controller.turn_runner = timeout
    use = {}
    with pytest.raises(ToolRecordError, match="agent_turn_timeout"):
        controller._brokered_turn(persona, "prompt", use)
    assert sizes == [50, 50, 1]
    assert use["measurement_delivery"]["replayed"] == 50
    assert use["measurement_delivery"]["added"] == 1
    assert "private" not in json.dumps(use)
    scope = dict(persona_id="persona-alpha", tenant_id="tenant-alpha")
    assert owner.get_measurements(**scope)["aggregates"]["attempt_denominator"] == 51

    record["calls"] = [_broker_call(51)]

    def unavailable(**kwargs):
        sizes.append(len(kwargs["receipts"]))
        raise OSError("private storage detail")

    monkeypatch.setattr(owner, "record_receipts", unavailable)
    with pytest.raises(ToolRecordError, match="agent_turn_timeout"):
        controller._brokered_turn(persona, "prompt", use)
    assert sizes == [50, 50, 1, 1, 1]
    assert use["measurement_delivery"]["pending"] == 1
    assert "private" not in json.dumps(use)
    monkeypatch.setenv("PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED", "false")
    with pytest.raises(ToolRecordError, match="agent_turn_timeout"):
        controller._brokered_turn(persona, "prompt", use)
    assert sizes == [50, 50, 1, 1, 1]
    assert owner.get_measurements(**scope)["aggregates"]["receipt_count"] == 51


def test_p3a_real_e2e_three_producers_reconciliation_and_readonly_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Real E2E reconciliation across Broker SQLite + HTTP Research Authority (vectorbt) + HTTP Persona Owner + CLI --probe."""
    pytest.importorskip("vectorbt")
    import importlib.util
    from unittest import mock

    import uvicorn

    from services.research.experiment_orchestrator.authority import ResearchAuthorityHttpClient
    from services.research.experiment_orchestrator.persona_research_workflow import (
        extract_authority_run_measurement,
        probe_p2c_research_workflow,
        verify_formal_experiment_replay,
    )
    from services.research.strategy_spec.models import StrategySpec, strategy_spec_checksum

    _configure_auth_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_VECTORBT_BACKEND", "real")
    monkeypatch.setenv("PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED", "true")
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")
    monkeypatch.setenv("PERSONA_RESEARCH_COMPUTE_SERVICE_TOKEN", "p3a-local-compute")
    monkeypatch.setenv("RESEARCH_AUTHORITY_READ_TOKEN", "p3a-research-reader:service")

    # 1. Start REAL HTTP uvicorn research-orchestrator service.
    repo_root = Path(__file__).resolve().parents[2]
    research_dir = str(repo_root / "services" / "research")
    research_port = _free_port()
    research_url = f"http://127.0.0.1:{research_port}"
    orch_env = {
        "RESEARCH_ORCHESTRATOR_DATA_DIR": str(tmp_path / "research-orch"),
        "RESEARCH_ORCHESTRATOR_MAX_ACTIVE_RUNS": "8",
        "RESEARCH_ORCHESTRATOR_ENABLE_PRODUCTION_ADAPTERS": "false",
        "PANTHEON_OFFLINE_GATE_ENABLED": "false",
    }
    mod_name = f"p3a_research_main_{research_port}"
    with mock.patch.dict(os.environ, orch_env):
        sys.modules.pop("store", None)
        sys.path.insert(0, research_dir)
        try:
            spec_mod = importlib.util.spec_from_file_location(mod_name, repo_root / "services" / "research" / "main.py")
            assert spec_mod and spec_mod.loader
            research_module = importlib.util.module_from_spec(spec_mod)
            sys.modules[mod_name] = research_module
            spec_mod.loader.exec_module(research_module)
        finally:
            sys.modules.pop("store", None)
            try:
                sys.path.remove(research_dir)
            except ValueError:
                pass
    r_server = uvicorn.Server(
        uvicorn.Config(research_module.app, host="127.0.0.1", port=research_port, log_level="warning")
    )
    r_thread = threading.Thread(target=r_server.run, daemon=True)
    r_thread.start()

    # 2. Start REAL HTTP uvicorn Persona owner service.
    persona_owner, _ = _make_persona_owner(tmp_path, tenant_id="tenant-e2e", persona_id="persona-e2e")
    persona_app = create_app(owner=persona_owner)
    persona_port = _free_port()
    persona_url = f"http://127.0.0.1:{persona_port}"
    p_server = uvicorn.Server(
        uvicorn.Config(persona_app, host="127.0.0.1", port=persona_port, log_level="warning")
    )
    p_thread = threading.Thread(target=p_server.run, daemon=True)
    p_thread.start()

    # Wait for both live servers.
    import urllib.request

    for url in (f"{research_url}/health", f"{persona_url}/health"):
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=1.0) as resp:
                    if resp.status == 200:
                        break
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        else:
            pytest.fail(f"uvicorn server did not become ready at {url}")

    try:
        # 3. Real PersonaToolBroker backed by SQLite with real vectorbt+Research Authority + controlled timeout-then-retry RWG.
        rwg_calls = {"count": 0}

        def controlled_rwg_call(**kwargs: Any) -> dict[str, Any]:
            rwg_calls["count"] += 1
            if rwg_calls["count"] == 1:
                raise ResearchWorkerCallError(504, "research_worker_gateway_timeout", "simulated upstream timeout")
            return {
                "job_id": f"job-rwg-{rwg_calls['count']}",
                "readback_path": f"/api/research-worker-gateway/jobs/job-rwg-{rwg_calls['count']}",
                "status": "completed",
                "tenant_id": kwargs["tenant_id"],
                "real_backend": True,
                "stub": False,
                "workspace_cleaned": True,
                "artifact_id": f"art-sm-{rwg_calls['count']}",
                "artifact_family": "regime_report",
                "artifact_state": "draft",
                "deployment_stage": "none",
                "analysis_path": "cointegration",
                "seed": 0,
                "source_dataset_ref": kwargs["arguments"]["source_dataset_ref"],
                "input_digest": "sha256:" + "1" * 64,
                "result_digest": "sha256:" + "2" * 64,
                "code_digest": "sha256:" + "3" * 64,
                "env_digest": "sha256:" + "4" * 64,
                "results_summary": {"cointegrated": True},
                "governance": {"direct_live_influence": False},
                "duration_ms": 85,
                "trace_id": kwargs["trace_id"],
                "cost": {
                    "unit": "compute_run",
                    "quantity": 1,
                    "amount": 0.02,
                    "currency": "USD",
                    "source": "rwg_sandbox_metered",
                    "billing_kind": "owner_metered",
                    "is_estimated": False,
                },
            }

        grants = {
            PERSONA_RESEARCH_BACKTEST_TOOL: {
                "governance_decision_id": "dec-bt-e2e",
                "read_write_behavior": "draft_write",
                "schema_digest": RESEARCH_BACKTEST_SCHEMA_DIGEST,
                "tool_version": RESEARCH_BACKTEST_TOOL_VERSION,
                "server_id": RESEARCH_BACKTEST_MCP_SERVER_ID,
                "data_classes": ["market_daily", "governed_research"],
            },
            PERSONA_QUANT_DIAGNOSTICS_TOOL: {
                "governance_decision_id": "dec-sm-e2e",
                "read_write_behavior": "read_only",
                "schema_digest": QUANT_DIAGNOSTICS_SCHEMA_DIGEST,
                "tool_version": QUANT_DIAGNOSTICS_TOOL_VERSION,
                "server_id": QUANT_DIAGNOSTICS_MCP_SERVER_ID,
                "data_classes": ["market_daily", "governed_research"],
            },
        }
        profile = {
            **PERSONA_AGENT_TOOL_PROFILE,
            "allow": [*PERSONA_AGENT_TOOL_PROFILE["allow"], PERSONA_RESEARCH_BACKTEST_TOOL, PERSONA_QUANT_DIAGNOSTICS_TOOL],
            "deny": list(PERSONA_AGENT_TOOL_PROFILE["deny"]),
        }
        agent_entry = {
            "id": "persona-e2e",
            "tenant_id": "tenant-e2e",
            "profile_revision": "rev-e2e-1",
            "tools": profile,
            "pantheon_tool_grants": grants,
        }

        def cap_get(pid: str, *, tenant_id: str, run_purpose: str, snapshot_id: str | None = None) -> dict[str, Any]:
            return {
                "persona_id": pid,
                "tenant_id": tenant_id,
                "run_purpose": run_purpose,
                "snapshot_id": snapshot_id or "snap-e2e-1",
                "profile_revision": "rev-e2e-1",
                "status": "allowed",
                "executable": True,
                "can_mutate_trading_state": False,
                "effective_tools": list(profile["allow"]),
                "tool_pins": grants,
            }

        broker_db = tmp_path / "broker-e2e.sqlite3"
        broker = PersonaToolBroker(
            BrokerConfig(
                enabled=True,
                token="tok-e2e",
                state_path=str(broker_db),
                limits={**DEFAULT_RUN_LIMITS, PERSONA_RESEARCH_BACKTEST_TOOL: 10, PERSONA_QUANT_DIAGNOSTICS_TOOL: 10},
                research_worker_mcp_enabled=True,
                research_backtest_connector_enabled=True,
                research_orchestrator_url=research_url,
                research_compute_service_url=research_url,
                research_compute_service_token="p3a-local-compute",
            ),
            agent_lookup=lambda aid: agent_entry if aid == "persona-e2e" else None,
            memory_get=lambda *a, **k: {},
            capability_get=cap_get,
            research_worker_call=controlled_rwg_call,
        )
        reg = broker.register_run(
            "persona-e2e",
            PURPOSE_DAILY_CYCLE,
            "u-e2e",
            tenant_id="tenant-e2e",
            snapshot_id="snap-e2e-1",
        )
        skey = "agent:persona-e2e:openai-user:u-e2e"

        def _invoke(tool_name: str, tc_id: str, params: dict[str, Any]):
            a = broker.handle(
                authorization="Bearer tok-e2e",
                authorize_only=True,
                body={
                    "tool": tool_name,
                    "agent_id": "persona-e2e",
                    "session_key": skey,
                    "run_id": "run-e2e-1",
                    "tool_call_id": tc_id,
                    "params": params,
                },
            )
            assert a.status_code == 200, a.body
            return broker.handle(
                authorization="Bearer tok-e2e",
                authorize_only=False,
                body={
                    "tool": tool_name,
                    "agent_id": "persona-e2e",
                    "session_key": skey,
                    "run_id": "run-e2e-1",
                    "tool_call_id": tc_id,
                    "params": params,
                },
            )

        # Build deterministic governed Taiwan equity OHLCV dataset (40 trading days, 2 instruments).
        start_d = date(2026, 9, 1)
        records = []
        price_a = 100.0
        price_b = 50.0
        for i in range(40):
            d = (start_d + timedelta(days=i)).isoformat()
            price_a = round(price_a * (1.008 if (i % 5) != 0 else 0.992), 4)
            price_b = round(price_b * (1.005 if (i % 4) != 0 else 0.995), 4)
            for sym, px in (("2330.TW", price_a), ("2317.TW", price_b)):
                records.append({
                    "date": d,
                    "instrument": sym,
                    "open": round(px * 0.999, 4),
                    "high": round(px * 1.01, 4),
                    "low": round(px * 0.99, 4),
                    "close": px,
                    "volume": 10000 + i * 100,
                    "traded_value": px * (10000 + i * 100),
                })
        dataset = {
            "dataset_id": "dataset:twse-2330-p3a-2026",
            "strategy_id": "tw-2330-p3a-mom",
            "data_frequency": "daily",
            "source_dataset_refs": ["daily_bars:gmd-p3a-e2e-001"],
            "records": records,
        }
        spec_dict = {
            "spec_version": "1.0",
            "strategy_id": "tw-2330-p3a-mom",
            "title": "TW 2330 P3-A Momentum",
            "hypothesis": "Governed TWSE momentum persists net of statutory fill costs.",
            "objective": "Validate net-of-cost OOS Sharpe on governed TWSE daily bars.",
            "lifecycle_state": "approved",
            "market_scope": {
                "symbols": ["2330.TW", "2317.TW"],
                "asset_classes": ["equity"],
                "venues": ["TWSE"],
                "frequency": "1d",
            },
            "data_dependencies": [{"ref": "daily_bars:gmd-p3a-e2e-001", "kind": "dataset"}],
            "execution_profile": {
                "signal_schema_version": "research-signal-v1",
                "quantity_type": "SHARES",
                "rebalance_cadence": "daily",
                "execution_mode_hint": "research",
            },
            "evaluation_plan": {
                "metrics": ["sharpe_ratio", "total_return", "max_drawdown"],
                "candidate_gate": "seed-review-gate",
                "paper_gate": "paper-admission-gate",
                "live_gate": "live-risk-gate",
            },
            "governance": {
                "approval_required": True,
                "policy_id": "research-experiment-authority-v1",
                "risk_profile": "research_only",
            },
            "provenance": {
                "source_kind": "workflow",
                "created_at": "2026-12-01T00:00:00Z",
                "source_refs": ["seed:seed-p3a-001"],
                "created_by": "persona-e2e",
            },
            "metadata": {
                "tenant_id": "tenant-e2e",
                "strategy_spec_id": "spec-p3a-e2e-1",
                "approval_decision_id": "dec-spec-p3a-1",
                "backtest_params": {"short_window": 4, "long_window": 10},
            },
        }
        spec_checksum = strategy_spec_checksum(StrategySpec.from_dict(spec_dict))
        # The current compute endpoint verifies both external owners. Supply
        # fixed Registry and Source responses for this isolated dataset.
        from services.research.experiment_orchestrator import persona_research_workflow as workflow
        from services.research import governed_market_dataset

        monkeypatch.setattr(workflow, "fetch_registry_strategy_spec_entry", lambda sid: {
            "registry_id": "spec-p3a-e2e-1", "artifact_type": "strategy_spec",
            "artifact_state": "approved", "checksum": spec_checksum,
            "approval_decision_id": "dec-spec-p3a-1", "approver": "risk-approver",
            "approved_at": "2026-12-07T08:00:00Z",
            "metadata": {"tenant_id": "tenant-e2e", "strategy_spec": spec_dict},
        })
        monkeypatch.setattr(governed_market_dataset, "snapshot_manifest_digest",
                            lambda sid: "sha256:" + "e" * 64 if sid == "gmd-p3a-e2e-001" else None)

        # A) 1 REAL SUCCESS: formal vectorbt Experiment via Broker -> Research Authority HTTP!
        r_bt = _invoke(
            "backtest.run",
            "tc-bt-success",
            {
                "research_mode": "formal_experiment",
                "purpose": "p3a_reconciliation_success",
                "dataset": dataset,
                "strategy_params": {"short_window": 4, "long_window": 10},
                "strategy_spec": spec_dict,
                "strategy_spec_id": "spec-p3a-e2e-1",
                "strategy_spec_checksum": spec_checksum,
                "approval_decision_id": "dec-spec-p3a-1",
                "approver": "risk-approver",
                "approved_at": "2026-12-07T08:00:00Z",
                "snapshot_id": "gmd-p3a-e2e-001",
                "dataset_manifest_digest": "sha256:" + "e" * 64,
                "as_of": "2026-10-12T00:00:00Z",
                "asset_class": "equity",
                "market": "TWSE",
                "seed": 0,
            },
        )
        assert r_bt.status_code == 200, r_bt.body
        bt_res = r_bt.body["result"]
        authority_run_id = bt_res["authority_run_id"]
        assert bt_res["owner_measurement"]["cost"]["amount"] == 0.0
        assert bt_res["owner_measurement"]["cost"]["source"] == "pantheon_research_local_compute_zero_marginal"

        # Independent GET readback + independent deterministic replay from Research Authority!
        authority_client = ResearchAuthorityHttpClient(research_url, actor_id="p3a-verifier")
        auth_readback = extract_authority_run_measurement(
            authority=authority_client,
            tenant_id="tenant-e2e",
            authority_run_id=authority_run_id,
            persona_id="persona-e2e",
        )
        assert auth_readback["legacy_run_without_measurement"] is False
        replay_res = verify_formal_experiment_replay(
            authority=authority_client,
            tenant_id="tenant-e2e",
            authority_run_id=authority_run_id,
            dataset=dataset,
            strategy_params={"short_window": 4, "long_window": 10},
            asset_class="equity",
            market="TWSE",
            seed=0,
        )
        assert replay_res["verified"] is True
        replay_receipt = replay_res["replay_measurement_receipt"]
        assert replay_receipt["status"] == "verified"

        # B) 1 REAL FAILURE/TIMEOUT + 1 CONTROLLED REAL RETRY on the SAME work (same idempotency_key, distinct tool_call_id)!
        diag_params = {
            "purpose": "p3a_retry_diagnostics",
            "source_dataset_ref": "daily_bars:gmd-p3a-e2e-001",
            "price_series": {"2330.TW": [100.0 + i for i in range(15)], "2317.TW": [50.0 + 0.5 * i for i in range(15)]},
            "factor_series": {"mkt": [0.01 * i for i in range(15)]},
            "idempotency_key": "diag-work-p3a-1",
        }
        r_fail = _invoke("quant_research.run_diagnostics", "tc-sm-timeout-1", diag_params)
        assert r_fail.status_code == 504
        assert r_fail.body["reason"] == "research_worker_gateway_timeout"

        r_retry = _invoke("quant_research.run_diagnostics", "tc-sm-retry-2", diag_params)
        assert r_retry.status_code == 200, r_retry.body

        # C) Extract authorized Broker receipts (cross-tenant denied!).
        with pytest.raises(BrokerRefusal) as exc_info:
            broker.extract_receipt_measurements(reg["run_ref"], tenant_id="tenant-other")
        assert exc_info.value.status_code == 403

        broker_receipts = broker.extract_receipt_measurements(
            reg["run_ref"], tenant_id="tenant-e2e", persona_id="persona-e2e"
        )
        assert len(broker_receipts) == 3

        # Read the persisted MCP run through the production daily caller. There is
        # no proposal on this research-only turn. Its receipts still reach the
        # same Persona store that serves HTTP readback and replay.
        from services.persona.persona_cycle_controller import CycleOwners, PersonaCycleController, ToolRecordError

        controller = PersonaCycleController(
            None, CycleOwners(persona_owner, None), store_path=tmp_path / "cycle.jsonl",
            tool_broker=SimpleNamespace(register_run=lambda *a, **kw: reg, run_record=broker.run_record),
            turn_runner=lambda pid, *a, **kw: SimpleNamespace(
                status="completed", persona_id=pid, response_id="run-e2e-1"),
        )
        use = {}
        with pytest.raises(ToolRecordError, match="no_proposal_submitted"):
            controller._brokered_turn(persona_owner.list_json()[0], "research", use)
        assert use["measurement_delivery"] == {
            "run_ref": reg["run_ref"], "added": 3, "replayed": 0, "rejected": 0, "pending": 0, "native_unmeasured": 0,
        }

        # HTTP redelivery must deduplicate against the controller's writes.
        tok_e2e_mut = _mint_jwt(sub="ops-e2e", roles=["persona.admin", "operator"], tenant_id="tenant-e2e")
        tok_e2e_read = _mint_jwt(sub="reader-e2e", roles=["operator"], tenant_id="tenant-e2e")
        tok_other_read = _mint_jwt(sub="reader-other", roles=["operator"], tenant_id="tenant-other")

        def _http_post(path: str, body: dict[str, Any], idem: str) -> tuple[int, dict[str, Any]]:
            req = urllib.request.Request(
                f"{persona_url}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {tok_e2e_mut}",
                    "X-Tenant-Id": "tenant-e2e",
                    "Idempotency-Key": idem,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        # Replay exact same receipts -> deduplicated=3, added=0, zero double-counting!
        st2, body2 = _http_post(
            "/api/personas/persona-e2e/tool-measurements/receipts",
            {"receipts": broker_receipts},
            "e2e-ingest-replay",
        )
        assert st2 == 200 and body2["added"] == 0 and body2["deduplicated"] == 3

        # Attach independent Research Authority replay receipt!
        bt_broker_receipt = next(r for r in broker_receipts if r["effective_tool"] == PERSONA_RESEARCH_BACKTEST_TOOL)
        replay_receipt["original_attempt_id"] = bt_broker_receipt["attempt_id"]
        replay_receipt["work_ref"] = bt_broker_receipt["work_ref"]
        replay_receipt["original_source_event_id"] = bt_broker_receipt["source_event_id"]
        st_rep, body_rep = _http_post(
            "/api/personas/persona-e2e/tool-measurements/replays",
            {"replay_receipt": replay_receipt},
            "e2e-replay-1",
        )
        assert st_rep == 201
        assert body_rep["work_summary"]["reproducibility_status"] == "verified"

        # Independent GET readback from Persona owner + 3-producer reconciliation!
        req_get = urllib.request.Request(
            f"{persona_url}/api/personas/persona-e2e/tool-measurements",
            headers={"Authorization": f"Bearer {tok_e2e_read}", "X-Tenant-Id": "tenant-e2e"},
            method="GET",
        )
        with urllib.request.urlopen(req_get, timeout=5.0) as resp:
            persona_view = json.loads(resp.read().decode("utf-8"))

        recon = reconcile_tool_measurements(
            producer_receipts=broker_receipts,
            persona_measurement_view=persona_view,
            expected_tenant_id="tenant-e2e",
            expected_persona_id="persona-e2e",
        )
        assert recon["passed"] is True, recon
        assert persona_view["aggregates"]["work_denominator"] == 2  # 1 backtest work + 1 diagnostics work (2 attempts)
        assert persona_view["aggregates"]["attempt_denominator"] == 3
        assert persona_view["aggregates"]["successful_works"] == 2
        assert persona_view["aggregates"]["attempt_outcome_counts"]["timeout"] == 1
        assert persona_view["aggregates"]["attempt_outcome_counts"]["success"] == 2
        assert persona_view["aggregates"]["owner_metered_cost_by_currency"]["USD"] == pytest.approx(0.02)
        assert persona_view["aggregates"]["zero_with_source_attempts"] == 1
        assert persona_view["aggregates"]["unknown_cost_attempts"] == 1  # timeout attempt had unknown upstream cost

        # Verify Research Authority readback tool_version & result_digest match Persona owner readback!
        bt_work = persona_view["works"][bt_broker_receipt["work_ref"]]
        assert bt_work["tool_versions"] == ["1.0.0"]
        assert bt_work["reproducibility_status"] == "verified"
        assert auth_readback["owner_measurement"]["reproducibility"]["result_digest"] == bt_res["result_digest"]

        # D) Execute read-only CLI acceptance probe against BOTH live uvicorn servers + cross-tenant check!
        probe_report = probe_p3a_tool_measurements(
            persona_url=persona_url,
            persona_id="persona-e2e",
            tenant_id="tenant-e2e",
            auth_token=tok_e2e_read,
            other_tenant_id="tenant-other",
            other_tenant_auth_token=tok_other_read,
            research_url=research_url,
        )
        assert probe_report["ok"] is True, probe_report
        assert probe_report["read_only"] is True
        assert probe_report["checks"]["cross_tenant_denied"] is True
        assert probe_report["checks"]["research_health_ok"] is True

        cli_proc = subprocess.run(
            [
                sys.executable,
                "services/persona/tool_usage_measurements.py",
                "--probe",
                "--persona-url",
                persona_url,
                "--persona-id",
                "persona-e2e",
                "--tenant-id",
                "tenant-e2e",
                "--auth-token",
                tok_e2e_read,
                "--other-tenant-id",
                "tenant-other",
                "--other-tenant-auth-token",
                tok_other_read,
                "--research-url",
                research_url,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert cli_proc.returncode == 0, cli_proc.stdout + cli_proc.stderr
        cli_json = json.loads(cli_proc.stdout)
        assert cli_json["ok"] is True and cli_json["read_only"] is True
    finally:
        r_server.should_exit = True
        p_server.should_exit = True
        r_thread.join(timeout=5)
        p_thread.join(timeout=5)


def _replay_body(replay_id: str, *, work_ref: str = "w1", event: str | None = "e1", **overrides: Any) -> dict[str, Any]:
    body = {
        "replay_receipt_id": replay_id,
        "original_attempt_id": "attempt-shared",
        "work_ref": work_ref,
        "tenant_id": "tenant-alpha",
        "persona_id": "persona-alpha",
        "verifier": "verifier:independent-replay",
        "status": "verified",
        **overrides,
    }
    if event is not None:
        body["original_source_event_id"] = event
    return body


def _attribution_owner(tmp_path: Path, receipts: list[dict[str, Any]]):
    persona_owner, store_path = _make_persona_owner(tmp_path)
    owner = PersistentToolMeasurementOwner(persona_owner)
    owner.record_receipts(persona_id="persona-alpha", tenant_id="tenant-alpha", receipts=receipts, actor_id="test")

    def record(body: dict[str, Any]) -> dict[str, Any]:
        return owner.record_replay_receipt(
            persona_id="persona-alpha", tenant_id="tenant-alpha", replay_receipt=body, actor_id="test"
        )

    def reload() -> dict[str, Any]:
        fresh = PersistentToolMeasurementOwner(PersistentPersonaOwner.from_json_path(store_path))
        return fresh.get_measurements(persona_id="persona-alpha", tenant_id="tenant-alpha")

    return record, reload, store_path


def _shared_attempt_receipts() -> list[dict[str, Any]]:
    """Two works on one attempt id; w1 has two source events, one pending and one failed."""
    return [
        _make_receipt(source_event_id=event, attempt_id="attempt-shared", work_ref=work, outcome_category=outcome)
        for event, work, outcome in (
            ("e1", "w1", "success"),
            ("e1-pending", "w1", "pending"),
            ("e2", "w2", "timeout"),
        )
    ]


def test_replay_verifies_only_the_named_receipt_across_reload(tmp_path):
    record, reload, store_path = _attribution_owner(tmp_path, _shared_attempt_receipts())
    before = reload()

    body = _replay_body("rp-1")
    assert record(body)["work_summary"]["reproducibility_status"] == "verified"

    view = reload()
    statuses = {r["source_event_id"]: r["reproducibility"]["status"] for r in view["receipts"]}
    assert statuses == {"e1": "verified", "e1-pending": "pending", "e2": "pending"}
    assert view["works"]["w1"]["replay_count"] == 1
    assert view["works"]["w2"] == before["works"]["w2"]
    assert view["aggregates"]["reproducibility_counts"]["verified"] == 1
    assert view["aggregates"]["reproducibility_counts"]["pending"] == 1
    for key in ("attempt_denominator", "owner_metered_cost_by_currency", "attempt_outcome_counts", "work_outcome_counts"):
        assert view["aggregates"][key] == before["aggregates"][key]

    # A second event within w1 is verified on its own; an omitted source is fine when unique.
    record(_replay_body("rp-2", event="e1-pending", status="diverged"))
    record(_replay_body("rp-3", work_ref="w2", event=None))
    view = reload()
    statuses = {r["source_event_id"]: r["reproducibility"]["status"] for r in view["receipts"]}
    assert statuses == {"e1": "verified", "e1-pending": "diverged", "e2": "verified"}
    assert (view["works"]["w1"]["replay_count"], view["works"]["w2"]["replay_count"]) == (2, 1)

    # Exact retry: deduplicated, no write. Reusing the id for anything else is a conflict.
    stored = store_path.read_bytes()
    retry = record(body)
    assert retry["deduplicated"] is True
    assert retry["work_summary"] == view["works"]["w1"]
    for changed in (
        _replay_body("rp-1", work_ref="w2", event="e2"),
        _replay_body("rp-1", event="e1-pending"),
        _replay_body("rp-1", event=None),
        _replay_body("rp-1", status="diverged"),
        _replay_body("rp-1", replayed_at="2026-01-01T00:00:00Z"),
    ):
        with pytest.raises(ToolMeasurementError) as exc:
            record(changed)
        assert (exc.value.status_code, exc.value.reason) == (409, "replay_receipt_conflict")
    assert store_path.read_bytes() == stored


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"work_ref": "w-unrelated"}, "original_attempt_not_found"),
        ({"original_source_event_id": "e2"}, "original_attempt_not_found"),
        ({"original_source_event_id": "e-missing"}, "original_attempt_not_found"),
        ({"original_attempt_id": "attempt-other"}, "original_attempt_not_found"),
        ({"original_source_event_id": None}, "original_attempt_ambiguous"),
        ({"verifier": "sim-harness"}, "replay_provenance_mismatch"),
        ({"is_simulation": True}, "replay_provenance_mismatch"),
        ({"source_kind": "mock"}, "replay_provenance_mismatch"),
        ({"original_source_event_id": "e-sim", "work_ref": "w3"}, "replay_provenance_mismatch"),
        ({"tenant_id": "tenant-other"}, "tenant_mismatch"),
        ({"persona_id": "persona-other"}, "persona_mismatch"),
    ],
)
def test_replay_rejection_writes_nothing(tmp_path, overrides, reason):
    simulated = _make_receipt(
        source_event_id="e-sim", attempt_id="attempt-shared", work_ref="w3", producer="sim-harness"
    )
    record, reload, store_path = _attribution_owner(tmp_path, [*_shared_attempt_receipts(), simulated])
    stored = store_path.read_bytes()

    with pytest.raises(ToolMeasurementError) as exc:
        record({**_replay_body("rp-rejected"), **overrides})

    assert exc.value.reason == reason
    assert store_path.read_bytes() == stored
    assert reload()["replay_receipts"] == []


def test_simulated_replay_still_attaches_to_its_simulated_receipt(tmp_path):
    simulated = _make_receipt(
        source_event_id="e-sim", attempt_id="attempt-shared", work_ref="w3", producer="sim-harness"
    )
    record, reload, _ = _attribution_owner(tmp_path, [*_shared_attempt_receipts(), simulated])

    record(_replay_body("rp-sim", work_ref="w3", event="e-sim", verifier="sim-harness", status="diverged"))

    view = reload()
    assert view["works"]["w3"]["reproducibility_status"] == "diverged"
    assert {view["works"][w]["replay_count"] for w in ("w1", "w2")} == {0}


@pytest.mark.parametrize(
    "attempts, replay_overrides, verified",
    [
        (("attempt-shared", "attempt-shared"), {}, 1),
        (("attempt-shared", "attempt-w2"), {}, 1),
        (("attempt-shared", "attempt-w2"), {"work_ref": "w2"}, 0),
        (("attempt-shared", "attempt-w2"), {"original_attempt_id": "attempt-w2"}, 0),
    ],
)
def test_experience_consolidation_counts_a_replay_for_its_own_work_only(attempts, replay_overrides, verified):
    """Receipts stay pending (no backfill), so only the work summary link can confer verification."""
    receipts = [
        _make_receipt(source_event_id=f"e{i}", attempt_id=attempt, work_ref=f"w{i}")
        for i, attempt in enumerate(attempts, start=1)
    ]
    result = consolidate_tool_measurements_for_experience(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        hypothesis_class="replay_attribution",
        target_tool="research_run_backtest",
        receipts=receipts,
        replay_receipts=[{**_replay_body("rp-1"), **replay_overrides}],
    )

    distribution = result["tool_experience"]["replay_distribution"]
    assert (distribution["verified"], distribution["pending"]) == (verified, 2 - verified)


def _actual_receipt(**overrides: Any) -> dict[str, Any]:
    markers = {k: overrides.pop(k) for k in ("is_simulation", "simulated") if k in overrides}
    fields = {"source_event_id": "e1", "attempt_id": "attempt-shared", "work_ref": "w1", "producer": "actual-owner"}
    return {**_make_receipt(**{**fields, **overrides}), **markers}


def _ingest(store_path: Path, receipts: list[dict[str, Any]]) -> dict[str, Any]:
    owner = PersistentToolMeasurementOwner(PersistentPersonaOwner.from_json_path(store_path))
    return owner.record_receipts(
        persona_id="persona-alpha", tenant_id="tenant-alpha", receipts=receipts, actor_id="test"
    )


def _assert_conflict(store_path: Path, write, reason: str) -> None:
    stored = store_path.read_bytes()
    with pytest.raises(ToolMeasurementError) as exc:
        write()
    assert (exc.value.status_code, exc.value.reason) == (409, reason)
    assert store_path.read_bytes() == stored


@pytest.mark.parametrize("marker", ["is_simulation", "simulated"])
def test_simulated_original_receipt_keeps_its_class_across_reload(tmp_path, marker):
    flagged = _actual_receipt(**{marker: True})
    record, reload, store_path = _attribution_owner(tmp_path, [flagged])

    assert reload()["receipts"][0]["is_simulation"] is True
    _assert_conflict(store_path, lambda: record(_replay_body("rp-real")), "replay_provenance_mismatch")
    stored = store_path.read_bytes()
    assert _ingest(store_path, [flagged])["deduplicated"] == 1
    assert store_path.read_bytes() == stored
    _assert_conflict(store_path, lambda: _ingest(store_path, [_actual_receipt()]), "receipt_conflict")


@pytest.mark.parametrize("marker", ["is_simulation", "simulated"])
def test_receipt_id_reuse_cannot_turn_real_evidence_simulated(tmp_path, marker):
    _, _, store_path = _attribution_owner(tmp_path, [_actual_receipt()])
    _assert_conflict(store_path, lambda: _ingest(store_path, [_actual_receipt(**{marker: True})]), "receipt_conflict")


@pytest.mark.parametrize("marker", [{"is_simulation": True}, {"simulated": True}, {"source_kind": "mock"}])
@pytest.mark.parametrize("producer", ["actual-owner", "sim-harness"])
def test_replay_id_reuse_cannot_change_simulation_class(tmp_path, producer, marker):
    record, reload, store_path = _attribution_owner(tmp_path, [_actual_receipt(producer=producer)])
    plain = _replay_body("rp")
    flagged = {**plain, **marker}
    first, changed = (plain, flagged) if producer == "actual-owner" else (flagged, plain)

    record(first)
    view = reload()
    assert view["works"]["w1"]["replay_count"] == 1
    assert view["works"]["w1"]["reproducibility_status"] == "verified"
    assert view["replay_receipts"][0].get("is_simulation", False) is (producer == "sim-harness")
    stored = store_path.read_bytes()
    assert record(first)["deduplicated"] is True
    assert store_path.read_bytes() == stored
    _assert_conflict(store_path, lambda: record(changed), "replay_receipt_conflict")


@pytest.mark.parametrize("evict", [False, True])
def test_omitted_source_is_bound_to_the_receipt_it_resolved_to(tmp_path, evict):
    record, reload, store_path = _attribution_owner(tmp_path, [_actual_receipt()])
    omitted = _replay_body("rp", event=None)
    assert record(omitted)["replay_receipt"]["original_source_event_id"] == "e1"

    later = [_actual_receipt(source_event_id="e2", effective_tool="other_tool", outcome_category="pending")]
    if evict:
        # 199 other-work receipts plus e2 push e1 past the 200-record cap.
        for start in range(0, 199, 50):
            _ingest(store_path, [
                _actual_receipt(source_event_id=f"x{i}", attempt_id=f"x{i}", work_ref="w2")
                for i in range(start, min(start + 50, 199))
            ])
    _ingest(store_path, later)

    stored = store_path.read_bytes()
    assert record(omitted)["deduplicated"] is True
    assert store_path.read_bytes() == stored
    _assert_conflict(store_path, lambda: record(_replay_body("rp")), "replay_receipt_conflict")

    view = reload()
    by_event = {r["source_event_id"]: r for r in view["receipts"]}
    assert ("e1" in by_event) is (not evict)
    assert by_event["e2"]["reproducibility"]["status"] == "pending"
    assert view["works"]["w1"]["replay_count"] == (0 if evict else 1)
    assert view["works"]["w1"]["attempt_count"] == 1
    assert view["works"]["w1"]["cost_summary"]["zero_with_source_attempts"] == 1

    owner = PersistentToolMeasurementOwner(PersistentPersonaOwner.from_json_path(store_path))
    scope = {"persona_id": "persona-alpha", "tenant_id": "tenant-alpha"}
    other = owner.get_measurements(**scope, effective_tool="other_tool")["works"]["w1"]
    assert (other["reproducibility_status"], other["replay_count"]) == ("pending", 0)
    experience = consolidate_tool_measurements_for_experience(
        **scope,
        hypothesis_class="replay_attribution",
        target_tool="other_tool",
        receipts=view["receipts"],
        replay_receipts=view["replay_receipts"],
        min_real_works=1,
    )["tool_experience"]["replay_distribution"]
    assert (experience["verified"], experience["pending"]) == (0, 1)


@pytest.mark.parametrize("source", ["e1", None])
def test_retained_replay_is_not_inherited_by_a_different_receipt(tmp_path, source):
    record, reload, store_path = _attribution_owner(tmp_path, [_actual_receipt()])
    replay = _replay_body("rp", event=source)
    record(replay)
    different = _actual_receipt(
        producer="other-owner",
        effective_tool="other_tool",
        outcome_category="pending",
        reproducibility={"input_digest": "sha256:other-input", "result_digest": "sha256:other-result"},
    )

    _assert_conflict(store_path, lambda: _ingest(store_path, [different]), "receipt_conflict")
    for start in range(0, 200, 50):
        _ingest(store_path, [
            _actual_receipt(source_event_id=f"x{i}", attempt_id=f"x{i}", work_ref="w2")
            for i in range(start, start + 50)
        ])
    assert "e1" not in {r["source_event_id"] for r in reload()["receipts"]}
    # A batch carrying the conflict writes none of its other receipts either.
    fresh = _actual_receipt(source_event_id="e-new", attempt_id="e-new", work_ref="w3")
    _assert_conflict(store_path, lambda: _ingest(store_path, [fresh, different]), "receipt_conflict")
    assert record(replay)["deduplicated"] is True

    assert _ingest(store_path, [_actual_receipt()])["added"] == 1
    view = reload()
    assert view["works"]["w1"]["reproducibility_status"] == "verified"
    assert view["works"]["w1"]["replay_count"] == 1
    assert view["works"]["w1"]["attempt_count"] == 1
    _assert_conflict(store_path, lambda: _ingest(store_path, [different]), "receipt_conflict")


def test_stored_replay_without_a_source_confers_nothing(tmp_path):
    """Records written before source binding are not migrated and cannot be attributed."""
    _, reload, _ = _attribution_owner(tmp_path, [_actual_receipt()])
    legacy = _replay_body("rp-legacy", event=None)
    result = consolidate_tool_measurements_for_experience(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        hypothesis_class="replay_attribution",
        target_tool="research_run_backtest",
        receipts=reload()["receipts"],
        replay_receipts=[legacy],
        min_real_works=1,
    )["tool_experience"]["replay_distribution"]
    assert (result["verified"], result["pending"]) == (0, 1)


def _persist_old_writer_state(store_path: Path, replays: list[dict[str, Any]]) -> None:
    """Store replays with summaries linked the way the pre-fix writer linked them: work or attempt."""
    persona_owner = PersistentPersonaOwner.from_json_path(store_path)
    persona = persona_owner.get("persona-alpha").model_dump(mode="json")
    state = persona["metadata"][TOOL_MEASUREMENTS_METADATA_KEY]
    state["replay_receipts"] = replays
    for work_ref, summary in state["work_summaries"].items():
        attempts = set(summary["attempt_ids"])
        linked = [r for r in replays if r["work_ref"] == work_ref or r["original_attempt_id"] in attempts]
        if linked:
            summary.update(reproducibility_status="verified", replay_count=len(linked))
    committed, _ = persona_owner.try_metadata_cas(
        "persona-alpha",
        guard=lambda snap: True,
        metadata_updates={TOOL_MEASUREMENTS_METADATA_KEY: state},
        actor_id="legacy-writer-fixture",
    )
    assert committed


@pytest.mark.parametrize("source", ["e1", None])
@pytest.mark.parametrize("evicted", [False, True])
def test_historical_summaries_are_reconciled_with_retained_evidence(tmp_path, source, evicted):
    _, _, store_path = _attribution_owner(tmp_path, [_actual_receipt()])
    body = _replay_body("rp", event=source)
    replay = validate_and_normalize_replay_receipt(
        body, expected_tenant_id="tenant-alpha", expected_persona_id="persona-alpha"
    )
    if evicted:
        # 199 w2 receipts plus a later pending w1 event push e1 past the 200-record cap.
        for start in range(0, 199, 50):
            _ingest(store_path, [
                _actual_receipt(source_event_id=f"x{i}", attempt_id=f"x{i}", work_ref="w2")
                for i in range(start, min(start + 50, 199))
            ])
        later = _actual_receipt(source_event_id="e2", outcome_category="pending")
    else:
        later = _actual_receipt(source_event_id="e2", work_ref="w2", outcome_category="timeout")
    _ingest(store_path, [later])
    _persist_old_writer_state(store_path, [replay])
    stored = store_path.read_bytes()

    owner = PersistentToolMeasurementOwner(PersistentPersonaOwner.from_json_path(store_path))
    scope = {"persona_id": "persona-alpha", "tenant_id": "tenant-alpha"}
    view = owner.get_measurements(**scope)
    # A retained, explicitly named receipt keeps its replay; nothing else inherits it.
    expected = 1 if source and not evicted else 0
    works = view["works"]
    assert sum(w["replay_count"] for w in works.values()) == expected
    assert view["aggregates"]["reproducibility_counts"]["verified"] == expected
    later_work = later["work_ref"]
    assert (works[later_work]["reproducibility_status"] == "verified") is False
    assert owner.get_work_summary(**scope, work_ref=later_work)["work"] == works[later_work]

    resent = _ingest(store_path, [later])
    assert (resent["deduplicated"], resent["affected_works"]) == (1, {later_work: works[later_work]})
    retry = owner.record_replay_receipt(**scope, replay_receipt=body, actor_id="test")
    assert (retry["deduplicated"], retry["work_summary"]) == (True, works.get("w1"))
    assert store_path.read_bytes() == stored


@pytest.mark.parametrize(
    "field, value",
    [
        ("original_source_event_id", "e" * 160 + "X"),
        ("original_source_event_id", False),
        ("original_source_event_id", []),
        ("original_source_event_id", ""),
        ("original_attempt_id", "a" * 160 + "X"),
        ("original_attempt_id", 7),
        ("work_ref", "w" * 200 + "X"),
        ("work_ref", ["w"]),
        ("replay_receipt_id", "r" * 160 + "X"),
    ],
)
def test_replay_identity_cannot_be_truncated_or_coerced(tmp_path, field, value):
    receipt = _actual_receipt(source_event_id="e" * 160, attempt_id="a" * 160, work_ref="w" * 200)
    record, reload, store_path = _attribution_owner(tmp_path, [receipt])
    body = {
        **_replay_body("r" * 160, work_ref="w" * 200, event="e" * 160),
        "original_attempt_id": "a" * 160,
    }
    stored = store_path.read_bytes()

    with pytest.raises(ToolMeasurementError) as exc:
        record({**body, field: value})
    assert (exc.value.status_code, exc.value.reason) == (422, "invalid_replay_identity")
    assert store_path.read_bytes() == stored

    # Values at the limit, and a null source, still resolve to the unique receipt.
    assert record({**body, "original_source_event_id": None})["replay_receipt"]["original_source_event_id"] == "e" * 160
    assert reload()["aggregates"]["reproducibility_counts"]["verified"] == 1


@pytest.mark.parametrize("field, limit", [("source_event_id", 160), ("attempt_id", 160), ("work_ref", 200)])
def test_receipt_identity_cannot_alias_another_identity(tmp_path, field, limit):
    receipt = _actual_receipt(**{field: "x" * limit})
    _, _, store_path = _attribution_owner(tmp_path, [receipt])
    stored = store_path.read_bytes()

    for value in ("x" * limit + "X", 7, ["x"], "a\u0000b", "x\u001f"):
        with pytest.raises(ToolMeasurementError) as exc:
            _ingest(store_path, [{**receipt, field: value}])
        assert (exc.value.status_code, exc.value.reason) == (422, "invalid_receipt_identity")
        assert store_path.read_bytes() == stored
    assert _ingest(store_path, [receipt])["deduplicated"] == 1


@pytest.mark.parametrize("field", ["tenant_id", "persona_id"])
def test_scope_identity_cannot_be_truncated_into_a_match(field):
    scope = {"tenant_id": "t" * 120, "persona_id": "p" * 120}
    expected = {f"expected_{k}": v for k, v in scope.items()}
    for validate, body, reason in (
        (validate_and_normalize_receipt, _actual_receipt(**scope), "invalid_receipt_identity"),
        (validate_and_normalize_replay_receipt, _replay_body("rp", **scope), "invalid_replay_identity"),
    ):
        assert validate(body, **expected)[field] == scope[field]
        with pytest.raises(ToolMeasurementError) as exc:
            validate({**body, field: scope[field] + "X"}, **expected)
        assert (exc.value.status_code, exc.value.reason) == (422, reason)


def test_replay_control_characters_cannot_stand_in_for_spaces(tmp_path):
    record, _, store_path = _attribution_owner(tmp_path, [_actual_receipt(work_ref="a b")])
    stored = store_path.read_bytes()
    with pytest.raises(ToolMeasurementError) as exc:
        record(_replay_body("rp", work_ref="a\u0000b"))
    assert exc.value.reason == "invalid_replay_identity"
    assert store_path.read_bytes() == stored


def _persist_attempt_wide_backfill(store_path: Path, replay_body: dict[str, Any]) -> None:
    """Store what the pre-fix writer stored: the replay, its verdict on every receipt of the attempt."""
    persona_owner = PersistentPersonaOwner.from_json_path(store_path)
    state = persona_owner.get("persona-alpha").model_dump(mode="json")["metadata"][TOOL_MEASUREMENTS_METADATA_KEY]
    replay = validate_and_normalize_replay_receipt(
        replay_body, expected_tenant_id="tenant-alpha", expected_persona_id="persona-alpha"
    )
    for rec in state["receipts"]:
        rec["reproducibility"].update({
            key: replay[key]
            for key in ("status", "verifier", "replayed_at", "tolerance", "replay_receipt_ref", "original_attempt_id")
        })
    state["replay_receipts"].append(replay)
    committed, _ = persona_owner.try_metadata_cas(
        "persona-alpha",
        guard=lambda snap: True,
        metadata_updates={TOOL_MEASUREMENTS_METADATA_KEY: state},
        actor_id="legacy-writer-fixture",
    )
    assert committed


@pytest.mark.parametrize("status", ["verified", "diverged"])
@pytest.mark.parametrize(
    "other_work, verifier, named",
    [
        ("w2", "verifier:independent-replay", "e1"),
        ("w2", "verifier:independent-replay", "e2"),
        ("w1", "verifier:independent-replay", "e1"),
        ("w2", "sim-harness", "e1"),
    ],
)
def test_unattributed_historical_backfill_confers_nothing(tmp_path, other_work, verifier, named, status):
    works = {"e1": "w1", "e2": other_work}
    tools = {"e1": "tool_a", "e2": "tool_b"}
    receipts = [
        _actual_receipt(source_event_id=e, work_ref=works[e], effective_tool=tools[e])
        for e in works
    ]
    _, _, store_path = _attribution_owner(tmp_path, receipts)
    body = _replay_body("rp", work_ref=works[named], event=named, verifier=verifier, status=status)
    _persist_attempt_wide_backfill(store_path, body)
    stored = store_path.read_bytes()

    owner = PersistentToolMeasurementOwner(PersistentPersonaOwner.from_json_path(store_path))
    scope = {"persona_id": "persona-alpha", "tenant_id": "tenant-alpha"}
    view = owner.get_measurements(**scope)
    # Only the receipt the real replay names keeps the verdict; a simulated replay names none.
    proven = None if verifier == "sim-harness" else named
    for event, tool in tools.items():
        expected = status if event == proven else "pending"
        filtered = owner.get_measurements(**scope, effective_tool=tool)["works"][works[event]]
        assert filtered["reproducibility_status"] == expected
        if works["e1"] != works["e2"]:
            assert view["works"][works[event]]["reproducibility_status"] == expected
            assert owner.get_work_summary(**scope, work_ref=works[event])["work"] == view["works"][works[event]]
        experience = consolidate_tool_measurements_for_experience(
            **scope,
            hypothesis_class="replay_attribution",
            target_tool=tool,
            receipts=view["receipts"],
            replay_receipts=view["replay_receipts"],
            min_real_works=1,
        )["tool_experience"]["replay_distribution"]
        assert experience[expected] == 1
    assert _ingest(store_path, [receipts[1]])["affected_works"] == {other_work: view["works"][other_work]}
    assert store_path.read_bytes() == stored


def test_bound_and_ingested_verdicts_survive_without_a_retained_replay(tmp_path):
    ingested = _actual_receipt(
        source_event_id="e2",
        attempt_id="a2",
        work_ref="w2",
        reproducibility={"status": "diverged", "replay_receipt_ref": "replay_receipt:producer"},
    )
    record, reload, _ = _attribution_owner(tmp_path, [_actual_receipt(), ingested])
    record(_replay_body("rp"))

    for receipt, expected in zip(reload()["receipts"], ("verified", "diverged")):
        summary = _recompute_work_summary(receipt["work_ref"], [receipt], [])
        assert summary["reproducibility_status"] == expected


@pytest.mark.parametrize("replay_order", [("e1", "e2"), ("e2", "e1")])
def test_simulated_replay_cannot_speak_for_a_work_decided_by_real_evidence(tmp_path, replay_order):
    real = _actual_receipt(effective_tool="tool_a")
    simulated = _actual_receipt(
        source_event_id="e2", producer="sim-harness", effective_tool="tool_b", outcome_category="pending"
    )
    record, reload, store_path = _attribution_owner(tmp_path, [real, simulated])
    bodies = {
        "e1": _replay_body("rp-real"),
        "e2": _replay_body("rp-sim", event="e2", verifier="sim-harness", status="diverged"),
    }
    record(bodies[replay_order[0]])
    record(bodies[replay_order[1]])

    view = reload()
    work = view["works"]["w1"]
    assert (work["effective_tool"], work["reproducibility_status"], work["replay_count"]) == ("tool_a", "verified", 1)
    assert work["attempt_count"] == 1
    owner = PersistentToolMeasurementOwner(PersistentPersonaOwner.from_json_path(store_path))
    scope = {"persona_id": "persona-alpha", "tenant_id": "tenant-alpha"}
    filtered = owner.get_measurements(**scope, effective_tool="tool_a")["works"]["w1"]
    assert (filtered["reproducibility_status"], filtered["replay_count"]) == ("verified", 1)
    # The simulated work keeps its own failure evidence.
    own = owner.get_measurements(**scope, effective_tool="tool_b")["works"]["w1"]
    assert (own["reproducibility_status"], own["replay_count"]) == ("diverged", 1)


@pytest.mark.parametrize(
    "overrides",
    [
        {"verifier": ["sim-harness"]},
        {"verifier": "v" * 121},
        {"verifier": "verifier:x\n"},
        {"original_source_event_id": "e1\n"},
        {"work_ref": "w1\r"},
        {"original_attempt_id": "\tattempt-shared"},
        {"status": "verified\n"},
        {"source_kind": ["mock"]},
        {"is_simulation": "true"},
        {"simulated": 1},
        {"replayed_at": "t" * 65},
        {"result_digest": "d" * 129},
        {"input_digest": 7},
        {"replay_receipt_ref": "r" * 201},
        {"replay_receipt_ref": "   "},
        {"tolerance": {"abs_tol": "0.1"}},
        {"tolerance": {"rel_tol": float("nan")}},
        {"tolerance": [0.1]},
        {"artifact_refs": "ref"},
        {"artifact_refs": ["r" * 201]},
        {"artifact_refs": [str(i) for i in range(17)]},
    ],
)
def test_replay_values_that_would_alias_are_rejected_without_a_write(tmp_path, overrides):
    record, _, store_path = _attribution_owner(tmp_path, [_actual_receipt()])
    stored = store_path.read_bytes()
    with pytest.raises(ToolMeasurementError) as exc:
        record({**_replay_body("rp"), **overrides})
    assert (exc.value.status_code, exc.value.reason) == (422, "invalid_replay_identity")
    assert store_path.read_bytes() == stored


def test_replay_values_at_their_limits_are_kept_and_retried_exactly(tmp_path):
    record, _, store_path = _attribution_owner(tmp_path, [_actual_receipt()])
    body = _replay_body(
        "rp",
        verifier="v" * 120,
        replay_receipt_ref="r" * 200,
        result_digest="d" * 128,
        tolerance={"abs_tol": 0.0, "rel_tol": 1},
        artifact_refs=["a" * 200] + [str(i) for i in range(15)],
    )
    stored_replay = record(body)["replay_receipt"]
    for key in ("verifier", "replay_receipt_ref", "result_digest", "artifact_refs"):
        assert stored_replay[key] == body[key]
    stored = store_path.read_bytes()
    assert record(body)["deduplicated"] is True
    for key in ("verifier", "replay_receipt_ref", "result_digest"):
        with pytest.raises(ToolMeasurementError) as exc:
            record({**body, key: body[key] + "X"})
        assert exc.value.reason == "invalid_replay_identity"
    assert store_path.read_bytes() == stored


@pytest.mark.parametrize(
    "overrides",
    [
        {"source_event_id": "e1\n"},
        {"source_event_id": "\te1"},
        {"work_ref": "w1\r"},
        {"is_simulation": "true"},
        {"simulated": 1},
        {"cost": {"source": ["mock"]}},
    ],
)
def test_receipt_values_that_would_alias_are_rejected_without_a_write(tmp_path, overrides):
    _, _, store_path = _attribution_owner(tmp_path, [_actual_receipt()])
    stored = store_path.read_bytes()
    with pytest.raises(ToolMeasurementError) as exc:
        _ingest(store_path, [{**_actual_receipt(), **overrides}])
    assert (exc.value.status_code, exc.value.reason) == (422, "invalid_receipt_identity")
    assert store_path.read_bytes() == stored


@pytest.mark.parametrize("verifier", ["verifier:independent-replay", "sim-harness"])
def test_historical_backfill_with_an_empty_ref_confers_nothing(tmp_path, verifier):
    """The old writer stored a blank replay_receipt_ref as an empty string."""
    receipts = [
        _actual_receipt(effective_tool="tool_1"),
        _actual_receipt(source_event_id="e2", work_ref="w2", effective_tool="tool_2"),
    ]
    _, _, store_path = _attribution_owner(tmp_path, receipts)
    persona_owner = PersistentPersonaOwner.from_json_path(store_path)
    state = persona_owner.get("persona-alpha").model_dump(mode="json")["metadata"][TOOL_MEASUREMENTS_METADATA_KEY]
    replay = validate_and_normalize_replay_receipt(
        _replay_body("rp", verifier=verifier), expected_tenant_id="tenant-alpha", expected_persona_id="persona-alpha"
    )
    replay["replay_receipt_ref"] = ""
    for rec in state["receipts"]:
        rec["reproducibility"].update({
            key: replay[key]
            for key in ("status", "verifier", "replayed_at", "tolerance", "replay_receipt_ref", "original_attempt_id")
        })
    state["replay_receipts"].append(replay)
    committed, _ = persona_owner.try_metadata_cas(
        "persona-alpha",
        guard=lambda snap: True,
        metadata_updates={TOOL_MEASUREMENTS_METADATA_KEY: state},
        actor_id="legacy-writer-fixture",
    )
    assert committed
    stored = store_path.read_bytes()

    owner = PersistentToolMeasurementOwner(PersistentPersonaOwner.from_json_path(store_path))
    scope = {"persona_id": "persona-alpha", "tenant_id": "tenant-alpha"}
    work = owner.get_work_summary(**scope, work_ref="w2")["work"]
    assert (work["reproducibility_status"], work["replay_count"]) == ("pending", 0)
    assert owner.get_measurements(**scope, effective_tool="tool_2")["works"]["w2"] == work
    assert _ingest(store_path, [receipts[1]])["affected_works"] == {"w2": work}
    proven = 0 if verifier == "sim-harness" else 1
    assert owner.get_measurements(**scope)["aggregates"]["reproducibility_counts"]["verified"] == proven
    assert store_path.read_bytes() == stored


@pytest.mark.parametrize("space", ["\u3000", "\u00a0"])
def test_unicode_padded_identity_is_refused_and_never_reads_another_work(tmp_path, space):
    record, _, store_path = _attribution_owner(tmp_path, [_actual_receipt()])
    record(_replay_body("rp"))
    stored = store_path.read_bytes()

    for field in ("source_event_id", "attempt_id", "work_ref", "producer", "producer_revision"):
        for value in (f"w1{space}", f"{space}w1", space):
            with pytest.raises(ToolMeasurementError) as exc:
                _ingest(store_path, [_actual_receipt(**{"source_event_id": "e2", field: value})])
            assert (exc.value.status_code, exc.value.reason) == (422, "invalid_receipt_identity")
    for overrides in (
        {"verifier": space},
        {"work_ref": f"w1{space}"},
        {"original_source_event_id": space},
        {"original_attempt_id": f"attempt-shared{space}"},
        {"replay_receipt_id": f"rp{space}"},
    ):
        with pytest.raises(ToolMeasurementError) as exc:
            record({**_replay_body("rp2"), **overrides})
        assert (exc.value.status_code, exc.value.reason) == (422, "invalid_replay_identity")

    owner = PersistentToolMeasurementOwner(PersistentPersonaOwner.from_json_path(store_path))
    scope = {"persona_id": "persona-alpha", "tenant_id": "tenant-alpha"}
    padded = f"w1{space}"
    view = owner.get_measurements(**scope, work_ref=padded)
    assert (view["works"], view["receipts"], view["replay_receipts"]) == ({}, [], [])
    with pytest.raises(ToolMeasurementError) as exc:
        owner.get_work_summary(**scope, work_ref=padded)
    assert (exc.value.status_code, exc.value.reason) == (404, "work_not_found")
    # ASCII padding is trimmed the same way on write and read.
    assert owner.get_work_summary(**scope, work_ref=" w1 ")["work"]["reproducibility_status"] == "verified"
    assert store_path.read_bytes() == stored


@pytest.mark.parametrize("supplied", [None, "2026-12-07T10:00:03Z"])
def test_replay_time_retries_across_time_and_rejects_blank_or_changed_values(tmp_path, supplied):
    persona_owner, store_path = _make_persona_owner(tmp_path)
    scope = {"persona_id": "persona-alpha", "tenant_id": "tenant-alpha"}
    PersistentToolMeasurementOwner(persona_owner).record_receipts(**scope, receipts=[_actual_receipt()], actor_id="test")

    def record(second: int, **overrides: Any) -> dict[str, Any]:
        owner = PersistentToolMeasurementOwner(
            PersistentPersonaOwner.from_json_path(store_path),
            now_fn=lambda: datetime(2026, 12, 7, 11, 0, second, tzinfo=timezone.utc),
        )
        return owner.record_replay_receipt(
            **scope, replay_receipt={**_replay_body("rp"), **overrides}, actor_id="test"
        )

    stored = store_path.read_bytes()
    for blank in ("", "   ", "\u3000"):
        with pytest.raises(ToolMeasurementError) as exc:
            record(0, replayed_at=blank)
        assert (exc.value.status_code, exc.value.reason) == (422, "invalid_replay_identity")
    assert store_path.read_bytes() == stored

    body = {"replayed_at": supplied} if supplied else {}
    assert record(1, **body)["deduplicated"] is False
    stored = store_path.read_bytes()
    assert record(2, **body)["deduplicated"] is True
    with pytest.raises(ToolMeasurementError) as exc:
        record(3, replayed_at="2026-12-07T10:00:04Z")
    assert (exc.value.status_code, exc.value.reason) == (409, "replay_receipt_conflict")
    assert store_path.read_bytes() == stored


@pytest.mark.parametrize("event", ["e1", None])
@pytest.mark.parametrize("cost", [
    {"cost_source": "simulation", "amount": 0},
    {"cost_source": "mock", "amount": 1},
    {"source": "actual-owner", "cost_source": "fixture", "amount": 0},
])
def test_cost_source_simulation_marker_survives_incomplete_billing(tmp_path, cost, event):
    record, reload, store_path = _attribution_owner(tmp_path, [_actual_receipt(cost=cost)])
    assert reload()["receipts"][0]["is_simulation"] is True

    stored = store_path.read_bytes()
    assert _ingest(store_path, [_actual_receipt(cost=cost)])["deduplicated"] == 1
    assert store_path.read_bytes() == stored
    real = {**cost, "cost_source": "actual-owner"}
    _assert_conflict(store_path, lambda: _ingest(store_path, [_actual_receipt(cost=real)]), "receipt_conflict")
    _assert_conflict(store_path, lambda: record(_replay_body("rp", event=event)), "replay_provenance_mismatch")

    view = reload()
    work = view["works"]["w1"]
    assert (work["reproducibility_status"] == "verified", work["replay_count"]) == (False, 0)
    assert work["cost_summary"]["zero_with_source_attempts"] == 0
    experience = consolidate_tool_measurements_for_experience(
        persona_id="persona-alpha",
        tenant_id="tenant-alpha",
        hypothesis_class="replay_attribution",
        target_tool=view["receipts"][0]["effective_tool"],
        receipts=view["receipts"],
        replay_receipts=view["replay_receipts"],
        min_real_works=1,
    )
    assert (experience.get("tool_experience") or {}).get("replay_distribution", {}).get("verified", 0) == 0
