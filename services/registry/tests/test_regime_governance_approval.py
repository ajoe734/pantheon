"""Offline tests for Governance-backed regime candidate -> approved promotion path.

Task: REGIME-CANDIDATE-GOVERNANCE-APPROVAL-PATH-20261230
Verifies:
1. Validated paper regime model candidates (e.g. volatility/medium 1.86590.84745,
   3,660-day validation passed) transition cleanly candidate -> approved through the
   canonical Registry advance route backed by an authoritative unscoped Governance
   ApprovalDecision read via the real HTTP ApprovalReader.
2. Fail-closed refusals for missing, rejected, conditional, revoked, superseded,
   expired, malformed, incomplete-provenance, mismatched-tenant, mismatched-target,
   retired caller-supplied approver, unauthenticated/unauthorized callers, stale CAS,
   and failed-gate candidates.
3. Paper auto-approval boundary is NOT widened (pantheon-dev-paper-provisioner with
   or without DEV_PAPER_AUTHORIZATION_SCOPE is refused for model_artifact).
4. Post-promotion RegimeStore/routes isolation: pre-existing candidate/proposed rows
   do not block approved market_state and active RegimeState generation or serving on
   the same session and model_set_version.

No dependency on numpy, pandas, scipy, or statsmodels.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from acceptance import regime_hosted
from services.governance.approval_authority import ApprovalReader, ApprovalUnavailable
from services.governance.paper_approval_scope import (
    DEV_PAPER_AUTHORIZATION_SCOPE,
    DEV_PAPER_PROVISIONER_SUBJECT,
)
from services.governance.test_approval_authority import SnapshotApprovalReader, approval_snapshot
from services.registry import main as registry_main
from services.registry import service as registry_service
from services.registry.models import ArtifactState, ArtifactType, Lineage, RegistryEntryCreate, StorageBackend, StorageRef
from services.registry.regime import evaluator as regime_evaluator
from services.registry.regime import routes as regime_routes
from services.registry.regime.routes import promote_regime_candidate, validate_regime_candidate_for_approval
from services.registry.regime.store import RegimeStore, get_regime_store, market_state_id, reset_regime_store
from services.registry.split_api import RegistryConflictError, RegistryError, RegistryService
from services.registry.storage import RegistryStore, reset_store
from services.runtime_auth_inbound import encode_jwt_hs256

SECRET = "regime-governance-approval-test-secret"
ISSUER = "https://auth.pantheon.test"
AUDIENCE = "pantheon-registry"
GOV_TOKEN = "isolated-registry-governance-service-token"
TENANT = "tenant-dev"
OTHER_TENANT = "tenant-other"
APPROVED_AT = "2026-12-30T06:30:00Z"
INPUT_REF = "feature://tw_index_daily/close"
HOSTED_CANDIDATE_ID = "reg-regime-tw-volatility-medium-1.86590.84745-5b241172"
HOSTED_CANDIDATE_VERSION = "1.86590.84745"


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    monkeypatch.setenv("PANTHEON_REGISTRY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_SECRET", SECRET)
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_ISSUER", ISSUER)
    monkeypatch.setenv("PANTHEON_REGISTRY_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.delenv("PANTHEON_ENV", raising=False)
    reset_store()
    reset_regime_store()
    yield
    reset_store()
    reset_regime_store()


@pytest.fixture
def client():
    return TestClient(registry_main.app)


def _jwt(tenant: str = TENANT, roles: tuple[str, ...] = ("operator",), sub: str = "op-dev") -> dict[str, str]:
    token = encode_jwt_hs256(
        {"sub": sub, "tenant": tenant, "roles": list(roles), "iss": ISSUER, "aud": AUDIENCE, "exp": time.time() + 3600},
        secret=SECRET,
    )
    return {"Authorization": f"Bearer {token}"}


def _model_blob(axis: str = "volatility", horizon: str = "medium") -> dict[str, Any]:
    return {
        "method": "markov_switching" if axis == "volatility" else "jumpmodels-cjm",
        "axis": axis,
        "horizon": horizon,
        "params": [0.1, 0.2, 0.3],
    }


def _canonical_sha256_hex(blob: dict[str, Any]) -> str:
    encoded = json.dumps(blob, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validation_report(
    *,
    axis: str = "volatility",
    horizon: str = "medium",
    status: str = "validated",
    passed: bool = True,
    reason: str = "validation_passed",
    sessions: int = 732,
    cadence: int = 5,
) -> dict[str, Any]:
    total = sessions * cadence
    gates = {
        "history": {"value": total, "threshold": 2450, "passed": passed},
        "refits": {"value": 3, "threshold": 3, "passed": passed},
        "switches_per_year": {"value": 4 if passed else 9, "threshold": 6, "passed": passed},
        "label_stability": {"value": 0.96, "threshold": 0.8, "passed": passed},
        "expected_duration_sessions": {"value": 12, "threshold": 5, "passed": passed},
    }
    return {
        "axis": axis,
        "horizon": horizon,
        "status": status,
        "passed": passed,
        "reason": reason,
        "method": "markov_switching" if axis == "volatility" else "jumpmodels-cjm",
        "sessions": sessions,
        "gates": gates,
        "folds": [
            {"train_sessions": 2450, "test_sessions": 400},
            {"train_sessions": 2850, "test_sessions": 400},
            {"train_sessions": 3250, "test_sessions": max(1, total - 3250)},
        ],
        "protocol": {"cadence_sessions": cadence, "window": "expanding", "inference": "filtered_online_only"},
    }


def _regime_candidate_payload(
    *,
    axis: str = "volatility",
    horizon: str = "medium",
    version: str | None = None,
    scope: str = "paper",
    validation_status: str = "validated",
    passed: bool = True,
    reason: str = "validation_passed",
    lineage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    family = f"regime-tw-{axis}-{horizon}"
    blob = _model_blob(axis, horizon)
    checksum = _canonical_sha256_hex(blob)
    artifact_id = f"{family}-{checksum[:16]}"
    method = "markov_switching" if axis == "volatility" else "jumpmodels-cjm"
    library = "statsmodels 0.15.0" if axis == "volatility" else "jumpmodels 0.1.1"
    model_version = f"{method}@{library.split(' ', 1)[1]}/{artifact_id}"
    cadence = 5 if (axis == "volatility" and horizon == "medium") else 1
    sessions = 732 if cadence == 5 else 3660
    report = _validation_report(
        axis=axis,
        horizon=horizon,
        status=validation_status,
        passed=passed,
        reason=reason,
        sessions=sessions,
        cadence=cadence,
    )
    resolved_version = version if version is not None else regime_hosted.registry_version(checksum)
    return {
        "artifact_type": "model_artifact",
        "strategy_id": family,
        "version": resolved_version,
        "storage_ref": {"backend": "inline", "path": f"inline:{artifact_id}"},
        "checksum": checksum,
        "lineage": lineage if lineage is not None else {"source_dataset_refs": [INPUT_REF]},
        "evaluation_summary": {"model_version": model_version, "validation": report},
        "metadata": {
            "regime_classifier": True,
            "model_family": method,
            "model_version": model_version,
            "model_artifact_id": artifact_id,
            "axis": axis,
            "horizon": horizon,
            "market": "TW",
            "library": library,
            "training_start": "2011-01-03",
            "training_end": "2026-12-23",
            "training_sessions": sessions * cadence,
            "validation_status": validation_status,
            "scope": scope,
            "model": blob,
            "no_language_model": True,
            "input_refs": [INPUT_REF],
        },
    }


def _register_candidate_http(client: TestClient, headers: dict[str, str], **kwargs) -> dict[str, Any]:
    payload = _regime_candidate_payload(**kwargs)
    created = client.post("/api/registry/entries", headers=headers, json=payload)
    assert created.status_code == 200, created.text
    entry = created.json()["entry"]
    advanced = client.post(
        f"/api/registry/entries/{entry['registry_id']}/advance",
        headers=headers,
        json={
            "target_state": "candidate",
            "expected_artifact_state": "draft",
            "expected_version": entry["version"],
            "expected_updated_at": entry["updated_at"],
            "command_key": f"{entry['registry_id']}:candidate",
        },
    )
    assert advanced.status_code == 200, advanced.text
    cand = advanced.json()["entry"]
    assert cand["artifact_state"] == "candidate"
    return cand


def _decision_for(entry: dict[str, Any], **overrides) -> dict[str, Any]:
    snap = approval_snapshot(
        decision_id=overrides.pop("decision_id", f"apv-{uuid.uuid4().hex[:10]}"),
        tenant_id=entry["owner_tenant"],
        target_type="registry_entry",
        target_id=entry["registry_id"],
        target_version=entry["version"],
        candidate_digest=entry["checksum"],
        actor_id="gov-reviewer-1",
        actor_role="governance_reviewer",
        risk_level="medium",
        decided_at="2026-12-30T06:25:00Z",
        recorded_at="2026-12-30T06:25:00Z",
        expires_at="2027-06-30T00:00:00Z",
        authority_status="authoritative",
        controller_record_ref="governance-controller://regime-approval",
        conditions=[],
    )
    snap.update(overrides)
    return snap


@contextmanager
def _loopback_governance_server(
    decisions: dict[str, dict[str, Any]],
    *,
    required_token: str = GOV_TOKEN,
    override_status: int | None = None,
) -> Iterator[tuple[str, list[str]]]:
    seen_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_paths.append(self.path)
            if self.headers.get("Authorization") != f"Bearer {required_token}":
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"detail":"unauthorized"}')
                return
            if override_status is not None:
                self.send_response(override_status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"detail":"forced"}')
                return
            prefix = "/api/governance/approvals/"
            if not self.path.startswith(prefix):
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"detail":"not found"}')
                return
            decision_id = self.path[len(prefix):]
            payload = decisions.get(decision_id)
            if payload is None:
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"detail":"decision not found"}')
                return
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen_paths
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _configure_gov_reader(monkeypatch, base_url: str, token: str = GOV_TOKEN) -> None:
    monkeypatch.setenv("REGISTRY_GOVERNANCE_BASE_URL", base_url)
    monkeypatch.setenv("REGISTRY_GOVERNANCE_SERVICE_TOKEN", token)
    monkeypatch.setenv("REGISTRY_GOVERNANCE_TIMEOUT_SECONDS", "5")


def _assert_still_candidate(client: TestClient, headers: dict[str, str], registry_id: str) -> None:
    resp = client.get(f"/api/registry/entries/{registry_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    entry = resp.json()["entry"]
    assert entry["artifact_state"] == "candidate"
    assert entry["approval_decision_id"] is None
    assert entry["approver"] is None
    assert entry["approved_at"] is None
    assert entry["approval_evidence"] is None


def _build_service_with_candidate(*, registry_id: str = HOSTED_CANDIDATE_ID, version: str = HOSTED_CANDIDATE_VERSION, **kwargs):
    svc = RegistryService(RegistryStore())
    actor = {"id": "op-dev", "tenant": TENANT}
    payload = _regime_candidate_payload(version=version, **kwargs)
    svc.register(
        RegistryEntryCreate(
            artifact_type=ArtifactType.MODEL_ARTIFACT,
            strategy_id=payload["strategy_id"],
            version=payload["version"],
            artifact_state=ArtifactState.DRAFT,
            lineage=Lineage.from_dict(payload["lineage"]),
            storage_ref=StorageRef(backend=StorageBackend.INLINE, path=payload["storage_ref"]["path"]),
            checksum=payload["checksum"],
            evaluation_summary=payload["evaluation_summary"],
            metadata=payload["metadata"],
        ),
        registry_id,
        actor=actor,
    )
    cand = svc.advance_artifact_state(registry_id, ArtifactState.CANDIDATE, command_key="to-cand", actor=actor).entry
    return svc, cand, actor


# -- Positive tests -------------------------------------------------------------------------

def test_http_promote_regime_candidate_via_real_governance_reader_and_passes_acceptance_probe(
    client, monkeypatch
):
    headers = _jwt()
    cand = _register_candidate_http(client, headers)
    decision = _decision_for(cand, decision_id="apv-regime-vol-med-001")
    with _loopback_governance_server({decision["decision_id"]: decision}) as (base_url, seen):
        _configure_gov_reader(monkeypatch, base_url)
        monkeypatch.setattr("services.registry.split_api.utc_now_iso", lambda: APPROVED_AT)
        resp = client.post(
            f"/api/registry/entries/{cand['registry_id']}/advance",
            headers=headers,
            json={
                "target_state": "approved",
                "approval_decision_id": decision["decision_id"],
                "expected_artifact_state": "candidate",
                "expected_version": cand["version"],
                "expected_updated_at": cand["updated_at"],
                "command_key": "approve-vol-med-001",
            },
        )
        assert resp.status_code == 200, resp.text
        approved = resp.json()["entry"]
        assert approved["artifact_state"] == "approved"
        assert approved["approval_decision_id"] == decision["decision_id"]
        assert approved["approver"] == "gov-reviewer-1"
        assert approved["approved_at"] == APPROVED_AT
        assert approved["approval_evidence"]["authority_status"] == "authoritative"
        assert approved["approval_evidence"]["authorization_scope"] is None
        assert seen == [f"/api/governance/approvals/{decision['decision_id']}"]

        # Exact-key idempotent replay returns the committed approved entry.
        replay = client.post(
            f"/api/registry/entries/{cand['registry_id']}/advance",
            headers=headers,
            json={
                "target_state": "approved",
                "approval_decision_id": decision["decision_id"],
                "expected_artifact_state": "candidate",
                "expected_version": cand["version"],
                "expected_updated_at": cand["updated_at"],
                "command_key": "approve-vol-med-001",
            },
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["entry"] == approved

    # Exported entry passes the offline REGIME-ENGINE-HOSTED-ACCEPTANCE-20261115 check_models probe.
    chosen = regime_hosted.check_models([approved], TENANT, "2026-12-30")
    assert chosen == {("volatility", "medium"): approved}


def test_promote_regime_candidate_helper_for_1_86590_84745_and_replay():
    svc, cand, actor = _build_service_with_candidate(
        registry_id=HOSTED_CANDIDATE_ID, version=HOSTED_CANDIDATE_VERSION
    )
    decision = _decision_for(cand.to_dict(), decision_id="apv-1-86590-84745")
    svc.approval_reader = SnapshotApprovalReader(decision)

    result = promote_regime_candidate(
        svc,
        cand.registry_id,
        approval_decision_id=decision["decision_id"],
        command_key="cmd-approve-1-86590-84745",
        actor=actor,
        expected_version=cand.version,
        expected_updated_at=cand.updated_at,
    )
    assert result.entry.artifact_state == ArtifactState.APPROVED
    assert result.entry.approval_decision_id == decision["decision_id"]
    assert result.entry.approver == "gov-reviewer-1"
    assert result.entry.version == HOSTED_CANDIDATE_VERSION
    assert result.entry.approval_evidence["authorization_scope"] is None

    # Idempotent replay succeeds even though durable state is now APPROVED.
    replay = promote_regime_candidate(
        svc,
        cand.registry_id,
        approval_decision_id=decision["decision_id"],
        command_key="cmd-approve-1-86590-84745",
        actor=actor,
        expected_version=cand.version,
        expected_updated_at=cand.updated_at,
    )
    assert replay.entry.to_dict() == result.entry.to_dict()

    # Divergent replay with same command_key and different decision_id fails closed with 409 conflict.
    with pytest.raises(RegistryConflictError):
        promote_regime_candidate(
            svc,
            cand.registry_id,
            approval_decision_id="apv-other",
            command_key="cmd-approve-1-86590-84745",
            actor=actor,
            expected_version=cand.version,
            expected_updated_at=cand.updated_at,
        )


# -- Fail-closed negative tests -------------------------------------------------------------

def test_missing_approval_decision_id_and_retired_approver_refused(client, monkeypatch):
    headers = _jwt()
    cand = _register_candidate_http(client, headers, version=HOSTED_CANDIDATE_VERSION)

    # Missing approval_decision_id.
    missing = client.post(
        f"/api/registry/entries/{cand['registry_id']}/advance",
        headers=headers,
        json={
            "target_state": "approved",
            "expected_artifact_state": "candidate",
            "expected_version": cand["version"],
            "expected_updated_at": cand["updated_at"],
            "command_key": "cmd-missing-decision",
        },
    )
    assert missing.status_code == 400
    _assert_still_candidate(client, headers, cand["registry_id"])

    # Retired caller-supplied approver (regime-validation-gate).
    retired = client.post(
        f"/api/registry/entries/{cand['registry_id']}/advance",
        headers=headers,
        json={
            "target_state": "approved",
            "approver": "regime-validation-gate",
            "approval_decision_id": "regime-validation:fake",
            "expected_artifact_state": "candidate",
            "expected_version": cand["version"],
            "expected_updated_at": cand["updated_at"],
            "command_key": "cmd-retired-approver",
        },
    )
    assert retired.status_code == 400
    assert "retired" in retired.text.lower()
    _assert_still_candidate(client, headers, cand["registry_id"])


@pytest.mark.parametrize("status_code", [404, 401, 403, 503])
def test_governance_http_denials_and_unavailable_fail_closed(client, monkeypatch, status_code):
    headers = _jwt()
    cand = _register_candidate_http(client, headers, version=HOSTED_CANDIDATE_VERSION)
    with _loopback_governance_server({}, override_status=status_code) as (base_url, _):
        _configure_gov_reader(monkeypatch, base_url)
        if status_code == 503:
            with pytest.raises(ApprovalUnavailable):
                ApprovalReader(base_url=base_url, service_token=GOV_TOKEN).get("apv-unavailable")
        resp = client.post(
            f"/api/registry/entries/{cand['registry_id']}/advance",
            headers=headers,
            json={
                "target_state": "approved",
                "approval_decision_id": "apv-denied",
                "expected_artifact_state": "candidate",
                "expected_version": cand["version"],
                "expected_updated_at": cand["updated_at"],
                "command_key": f"cmd-gov-{status_code}",
            },
        )
        assert resp.status_code == 400
    _assert_still_candidate(client, headers, cand["registry_id"])


def test_governance_missing_decision_and_bad_token_fail_closed(client, monkeypatch):
    headers = _jwt()
    cand = _register_candidate_http(client, headers, version=HOSTED_CANDIDATE_VERSION)
    with _loopback_governance_server({}) as (base_url, _):
        _configure_gov_reader(monkeypatch, base_url, token="wrong-service-token")
        bad_tok = client.post(
            f"/api/registry/entries/{cand['registry_id']}/advance",
            headers=headers,
            json={
                "target_state": "approved",
                "approval_decision_id": "apv-any",
                "expected_artifact_state": "candidate",
                "expected_version": cand["version"],
                "expected_updated_at": cand["updated_at"],
                "command_key": "cmd-bad-token",
            },
        )
        assert bad_tok.status_code == 400
        _configure_gov_reader(monkeypatch, base_url, token=GOV_TOKEN)
        missing = client.post(
            f"/api/registry/entries/{cand['registry_id']}/advance",
            headers=headers,
            json={
                "target_state": "approved",
                "approval_decision_id": "apv-does-not-exist",
                "expected_artifact_state": "candidate",
                "expected_version": cand["version"],
                "expected_updated_at": cand["updated_at"],
                "command_key": "cmd-not-found",
            },
        )
        assert missing.status_code == 400
    _assert_still_candidate(client, headers, cand["registry_id"])


@pytest.mark.parametrize(
    "override",
    [
        {"decision_state": "proposed"},
        {"decision_state": "under_review"},
        {"decision": "rejected"},
        {"decision": "approved_with_conditions"},
        {"revoked_at": "2026-12-30T06:26:00Z"},
        {"superseded_by": "apv-newer"},
        {"conditions": ["recheck in 30 days"]},
        {"expires_at": None},
        {"expires_at": "not-a-timestamp"},
        {"expires_at": "2027-01-01T00:00:00"},
        {"expires_at": "2020-01-01T00:00:00Z"},
        {"controller_record_ref": None},
        {"authority_status": "provisional"},
        {"authority_status": None},
        {"recorded_at": None},
        {"decided_at": None},
        {"actor_id": None},
        {"actor_role": "automated_gate", "risk_level": "medium"},
        {"tenant_id": OTHER_TENANT},
        {"target_type": "model_artifact"},
        {"target_id": "reg-other"},
        {"target_version": "1.0.0"},
        {"candidate_digest": "b" * 64},
    ],
)
def test_invalid_governance_decision_is_refused_and_leaves_candidate(client, monkeypatch, override):
    headers = _jwt()
    cand = _register_candidate_http(client, headers, version=HOSTED_CANDIDATE_VERSION)
    bad = _decision_for(cand, decision_id="apv-bad", **override)
    reader = SnapshotApprovalReader(bad)
    monkeypatch.setattr("services.governance.approval_authority.configured_approval_reader", lambda _domain: reader)

    resp = client.post(
        f"/api/registry/entries/{cand['registry_id']}/advance",
        headers=headers,
        json={
            "target_state": "approved",
            "approval_decision_id": "apv-bad",
            "expected_artifact_state": "candidate",
            "expected_version": cand["version"],
            "expected_updated_at": cand["updated_at"],
            "command_key": f"cmd-bad-{uuid.uuid4().hex[:8]}",
        },
    )
    assert resp.status_code == 400, f"expected 400 for {override}, got {resp.status_code}: {resp.text}"
    _assert_still_candidate(client, headers, cand["registry_id"])


@pytest.mark.parametrize(
    "caller_headers,expected_status",
    [
        ({}, 401),
        ("reader", 403),
        ("evaluator", 403),
        ("other_tenant", 403),
    ],
)
def test_registry_advance_auth_and_tenant_scoping_fail_closed(client, monkeypatch, caller_headers, expected_status):
    owner_headers = _jwt()
    cand = _register_candidate_http(client, owner_headers, version=HOSTED_CANDIDATE_VERSION)
    good = _decision_for(cand, decision_id="apv-valid")
    reader = SnapshotApprovalReader(good)
    monkeypatch.setattr("services.governance.approval_authority.configured_approval_reader", lambda _domain: reader)

    if caller_headers == "reader":
        req_headers = _jwt(roles=("registry-reader",), sub="reader-1")
    elif caller_headers == "evaluator":
        req_headers = _jwt(roles=("regime-evaluator",), sub="eval-1")
    elif caller_headers == "other_tenant":
        req_headers = _jwt(tenant=OTHER_TENANT, roles=("operator",), sub="op-other")
    else:
        req_headers = {}

    resp = client.post(
        f"/api/registry/entries/{cand['registry_id']}/advance",
        headers=req_headers,
        json={
            "target_state": "approved",
            "approval_decision_id": good["decision_id"],
            "expected_artifact_state": "candidate",
            "expected_version": cand["version"],
            "expected_updated_at": cand["updated_at"],
            "command_key": "cmd-auth-check",
        },
    )
    assert resp.status_code == expected_status, resp.text
    _assert_still_candidate(client, owner_headers, cand["registry_id"])


@pytest.mark.parametrize("with_scope", [True, False])
def test_paper_auto_approval_not_widened_for_regime_model_artifact(client, monkeypatch, with_scope):
    """Dedicated paper automated gate must remain unable to approve model_artifact entries."""
    monkeypatch.setenv("PANTHEON_ENV", "dev")
    headers = _jwt()
    cand = _register_candidate_http(client, headers, version=HOSTED_CANDIDATE_VERSION)
    overrides: dict[str, Any] = {
        "actor_id": DEV_PAPER_PROVISIONER_SUBJECT,
        "owner_user_id": DEV_PAPER_PROVISIONER_SUBJECT,
        "actor_role": "automated_gate",
        "risk_level": "low",
        "persona_id": "persona-paper-1",
        "capital_pool_id": "pool-paper-1",
    }
    if with_scope:
        overrides["authorization_scope"] = copy.deepcopy(DEV_PAPER_AUTHORIZATION_SCOPE)
    paper_decision = _decision_for(cand, decision_id="apv-paper-auto", **overrides)
    reader = SnapshotApprovalReader(paper_decision)
    monkeypatch.setattr("services.governance.approval_authority.configured_approval_reader", lambda _domain: reader)

    resp = client.post(
        f"/api/registry/entries/{cand['registry_id']}/advance",
        headers=headers,
        json={
            "target_state": "approved",
            "approval_decision_id": paper_decision["decision_id"],
            "expected_artifact_state": "candidate",
            "expected_version": cand["version"],
            "expected_updated_at": cand["updated_at"],
            "command_key": f"cmd-paper-auto-{with_scope}",
        },
    )
    assert resp.status_code == 400, resp.text
    _assert_still_candidate(client, headers, cand["registry_id"])


@pytest.mark.parametrize(
    "cas_override",
    [
        {"expected_artifact_state": "draft"},
        {"expected_version": "1.0.0"},
        {"expected_updated_at": "2020-01-01T00:00:00Z"},
    ],
)
def test_stale_cas_base_returns_409_and_leaves_candidate(client, monkeypatch, cas_override):
    headers = _jwt()
    cand = _register_candidate_http(client, headers, version=HOSTED_CANDIDATE_VERSION)
    good = _decision_for(cand, decision_id="apv-cas")
    reader = SnapshotApprovalReader(good)
    monkeypatch.setattr("services.governance.approval_authority.configured_approval_reader", lambda _domain: reader)

    body = {
        "target_state": "approved",
        "approval_decision_id": good["decision_id"],
        "expected_artifact_state": "candidate",
        "expected_version": cand["version"],
        "expected_updated_at": cand["updated_at"],
        "command_key": f"cmd-cas-{uuid.uuid4().hex[:8]}",
    }
    body.update(cas_override)
    resp = client.post(f"/api/registry/entries/{cand['registry_id']}/advance", headers=headers, json=body)
    assert resp.status_code == 409, resp.text
    _assert_still_candidate(client, headers, cand["registry_id"])


@pytest.mark.parametrize(
    "bad_kwargs,match",
    [
        ({"passed": False, "validation_status": "gates_failed", "reason": "gates_failed:switches_per_year"}, "validation"),
        ({"scope": "live"}, "scope"),
        ({"lineage": {}}, "lineage"),
    ],
)
def test_validate_and_promote_refuse_ineligible_regime_candidate(bad_kwargs, match):
    svc, cand, actor = _build_service_with_candidate(**bad_kwargs)
    svc.approval_reader = SnapshotApprovalReader(_decision_for(cand.to_dict(), decision_id="apv-ineligible"))
    with pytest.raises(RegistryError, match=match):
        validate_regime_candidate_for_approval(cand)
    with pytest.raises(RegistryError, match=match):
        promote_regime_candidate(
            svc,
            cand.registry_id,
            approval_decision_id="apv-ineligible",
            command_key="cmd-ineligible",
            actor=actor,
            expected_version=cand.version,
            expected_updated_at=cand.updated_at,
        )
    assert svc.get(cand.registry_id).entry.artifact_state == ArtifactState.CANDIDATE


# -- RegimeStore isolation & post-promotion evaluation tests --------------------------------

def test_store_isolates_candidate_and_approved_and_migrates_legacy_candidate_row():
    store = RegimeStore()
    session, version = "2026-12-23", "set-deadbeef123456"
    ms_id = market_state_id("TW", session, version, 1)
    rid = f"regime:TW:strat-a:{session}:{version[4:12]}:r1"

    cand_ms = {"market": "TW", "session": session, "model_set_version": version, "model_status": "candidate",
               "revision": 1, "state": "current", "input_digest": "d1", "axes": {}}
    cand_row = {"record": {"regime_id": rid, "strategy_id": "strat-a", "state": "proposed", "metadata": {}},
                "market": "TW", "session": session, "revision": 1, "model_set_version": version,
                "model_status": "candidate", "owner_tenant": TENANT}
    appr_ms = {**cand_ms, "model_status": "approved"}
    appr_row = {**copy.deepcopy(cand_row), "model_status": "approved"}
    appr_row["record"]["state"] = "validated"

    # Simulate legacy unprefixed candidate rows stored before this fix.
    store._market.put(ms_id, cand_ms)
    store._regimes.put(rid, cand_row)
    assert store.list_market_states("TW", session, served_only=True) == []
    assert store.list_regimes(strategy_id="strat-a", served_only=True) == []

    # Scoped candidate lookup sees legacy row; scoped approved lookup sees nothing.
    assert store.for_model_status("candidate").get_market_state("TW", session, version) is not None
    assert store.for_model_status("approved").get_market_state("TW", session, version) is None
    assert store.for_model_status("approved").get_regime(rid) is None

    # Candidate invalidation never serves an invalidated candidate row and leaves approved untouched.
    store.for_model_status("candidate").evaluator_invalidate("TW", session, version, 1, "revised_inputs")
    assert store.list_regimes(strategy_id="strat-a", served_only=True) == []
    # Re-seed legacy proposed row to verify migration/archive on approved commit.
    store._market.put(ms_id, cand_ms)
    store._regimes.put(rid, cand_row)

    out = store.evaluator_commit(appr_ms, [appr_row])
    assert out["market_state_stored"] is True
    assert out["regime_ids"] == [rid]
    assert len(store.list_market_states("TW", session, served_only=True)) == 1
    assert [r["record"]["state"] for r in store.list_regimes(strategy_id="strat-a", served_only=True)] == ["active"]
    # Legacy candidate row is preserved under the candidate namespace.
    assert store._market.get(f"candidate:{ms_id}")["model_status"] == "candidate"
    assert store._regimes.get(f"candidate:{rid}")["record"]["state"] == "proposed"

    # Invalidating candidate now must NOT affect the approved market_state or active regime row.
    store.for_model_status("candidate").evaluator_invalidate("TW", session, version, 1, "cand_only")
    assert store.list_market_states("TW", session, served_only=True)[0]["state"] == "current"
    assert store.list_regimes(strategy_id="strat-a", served_only=True)[0]["record"]["state"] == "active"


def test_store_approved_commit_archives_invalidated_legacy_candidate_rows_and_activates():
    store = RegimeStore()
    session, version = "2026-12-23", "set-deadbeef123456"
    ms_id = market_state_id("TW", session, version, 1)
    rid = f"regime:TW:strat-a:{session}:{version[4:12]}:r1"

    cand_ms = {"market": "TW", "session": session, "model_set_version": version, "model_status": "candidate",
               "revision": 1, "state": "current", "input_digest": "d1", "axes": {}}
    cand_row = {"record": {"regime_id": rid, "strategy_id": "strat-a", "state": "proposed", "metadata": {}},
                "market": "TW", "session": session, "revision": 1, "model_set_version": version,
                "model_status": "candidate", "owner_tenant": TENANT}
    appr_ms = {**cand_ms, "model_status": "approved"}
    appr_row = {**copy.deepcopy(cand_row), "model_status": "approved"}
    appr_row["record"]["state"] = "validated"

    # Seed legacy unprefixed candidate rows and invalidate them via the pre-change verify_inputs path.
    store._market.put(ms_id, cand_ms)
    store._regimes.put(rid, cand_row)
    store.for_model_status("candidate").evaluator_invalidate("TW", session, version, 1, "revised_inputs")
    assert store._market.get(ms_id)["state"] == "invalidated"
    assert store._regimes.get(rid)["record"]["state"] == "invalidated"
    assert store.list_market_states("TW", session, served_only=True) == []
    assert store.list_regimes(strategy_id="strat-a", served_only=True) == []

    # Without re-seeding proposed rows, approved commit must archive invalidated legacy rows and activate.
    out = store.for_model_status("approved").evaluator_commit(appr_ms, [appr_row])
    assert out["market_state_stored"] is True
    assert out["regime_ids"] == [rid]

    served_ms = store.list_market_states("TW", session, served_only=True)
    assert len(served_ms) == 1 and served_ms[0]["model_status"] == "approved" and served_ms[0]["state"] == "current"
    served_regimes = store.list_regimes(strategy_id="strat-a", served_only=True)
    assert len(served_regimes) == 1 and served_regimes[0]["record"]["state"] == "active"

    archived_ms = store._market.get(f"candidate:{ms_id}")
    assert archived_ms is not None and archived_ms["model_status"] == "candidate" and archived_ms["state"] == "invalidated"
    archived_r = store._regimes.get(f"candidate:{rid}")
    assert archived_r is not None and archived_r["model_status"] == "candidate" and archived_r["record"]["state"] == "invalidated"

    assert store.for_model_status("candidate").get_market_state("TW", session, version)["state"] == "invalidated"
    assert store.for_model_status("candidate").get_regime(rid)["record"]["state"] == "invalidated"
    assert store.for_model_status("approved").get_market_state("TW", session, version)["state"] == "current"
    assert store.for_model_status("approved").get_regime(rid)["record"]["state"] == "active"

    # Retrying approved commit is idempotent and keeps serving the active approved row.
    retry = store.for_model_status("approved").evaluator_commit(appr_ms, [appr_row])
    assert retry["market_state_stored"] is False
    assert retry["regime_ids"] == []
    assert [r["record"]["state"] for r in store.list_regimes(strategy_id="strat-a", served_only=True)] == ["active"]


def test_http_evaluate_before_and_after_governance_promotion_serves_approved_state(client, monkeypatch):
    headers = _jwt()
    cand = _register_candidate_http(client, headers, version=HOSTED_CANDIDATE_VERSION)
    spec = {
        "spec_version": "1.0", "strategy_id": "strat-vol", "title": "Vol strategy",
        "hypothesis": "Deterministic hypothesis for post-promotion evaluate test.", "objective": "Test.",
        "market_scope": {"symbols": ["2330"], "frequency": "1d"}, "data_dependencies": [{"ref": "fx", "kind": "note"}],
        "execution_profile": {"signal_schema_version": "1.0", "quantity_type": "SHARES"},
        "evaluation_plan": {"metrics": ["sharpe"]}, "governance": {"approval_required": True},
        "provenance": {"source_kind": "manual", "created_at": "2026-01-01T00:00:00Z"},
        "metadata": {"regime": {"primary_axis": "volatility", "horizon": "medium"}},
    }
    spec_resp = client.post(
        "/api/registry/strategy-specs",
        headers=headers,
        json={"strategy_id": "strat-vol", "version": "1.0.0", "lineage": {"source_run_ids": ["r1"]}, "strategy_spec": spec},
    )
    assert spec_resp.status_code == 200, spec_resp.text

    session = "2026-12-23"
    obs = [{"dataset": "tw_index_daily", "field": "close", "entity": "TAIEX", "event_time": f"{session}T00:00:00Z",
            "available_time": f"{session}T06:00:00Z", "ingest_time": f"{session}T06:00:00Z", "value": 23000.0}]

    def fake_axis_detail(axis, horizon, entry, _observations, sess, _config):
        meta = entry["metadata"]
        base = {"horizon": horizon, "model": meta["model_version"], "model_family": "markov_switching",
                "model_artifact_id": meta["model_artifact_id"], "model_registry_id": entry.get("registry_id")}
        if axis == "volatility" and horizon == "medium":
            return {**base, "available": True, "state": "low", "probabilities": {"low": 0.85, "high": 0.15},
                    "transition_matrix": [[0.95, 0.05], [0.1, 0.9]], "expected_durations": {"low": 20.0, "high": 10.0},
                    "sessions_in_state": 12, "last_switch_session": "2026-12-01", "as_of_session": sess,
                    "window_start": "2026-01-01", "feature_values": {"ret": 0.01}, "input_refs": [INPUT_REF]}
        return {**base, "available": False, "reason": "not_fitted", "input_refs": []}

    monkeypatch.setattr(regime_routes, "_observations_loader", lambda: (lambda: obs))
    monkeypatch.setattr(regime_evaluator, "session_complete", lambda _o, _s: None)
    monkeypatch.setattr(regime_evaluator, "input_digest", lambda _o, _s, _n: "a" * 64)
    monkeypatch.setattr(regime_evaluator, "_axis_detail", fake_axis_detail)
    monkeypatch.setattr(regime_evaluator, "_macro_detail", lambda _o, _s, _c: {
        "horizon": "monthly", "model": regime_evaluator.MACRO_MODEL, "model_family": "rule_based",
        "available": False, "reason": "absent", "input_refs": []})
    monkeypatch.setattr(regime_evaluator, "compute_market_state", lambda observations, sess, models, *, model_status, revision, now, config=None, digest="": {
        "market": "TW", "session": sess, "model_set_version": regime_evaluator.model_set_version(models),
        "model_status": model_status, "revision": revision, "state": "current", "input_digest": digest,
        "evaluated_at": now, "input_refs": [INPUT_REF],
        "models": {f"{a}/{h}": {"model_version": e["metadata"]["model_version"], "registry_id": e.get("registry_id")}
                   for (a, h), e in sorted(models.items())},
        "axes": {
            "volatility": {
                "short": {"horizon": "short", "available": False, "reason": "missing"},
                "medium": fake_axis_detail("volatility", "medium", models[("volatility", "medium")], observations, sess, config),
            },
            "trend": {"short": {"horizon": "short", "available": False, "reason": "missing"},
                      "medium": {"horizon": "medium", "available": False, "reason": "missing"}},
            "risk_appetite": {"short": {"horizon": "short", "available": False, "reason": "missing"},
                              "medium": {"horizon": "medium", "available": False, "reason": "missing"}},
            "macro": {"horizon": "monthly", "model": regime_evaluator.MACRO_MODEL, "model_family": "rule_based",
                      "available": False, "reason": "absent", "input_refs": []},
        },
    })

    # 1. Before approval: candidate model stores proposed and GET serves nothing.
    eval_cand = client.post("/api/registry/regime/evaluate", headers=headers, json={"session": session})
    assert eval_cand.status_code == 200, eval_cand.text
    assert eval_cand.json()["sets"][0]["model_status"] == "candidate"
    assert eval_cand.json()["sets"][0]["computed"] is True
    assert client.get(f"/api/registry/regime/market-state/TW/{session}", headers=headers).status_code == 404
    assert client.get("/api/registry/regime/states", headers=headers).json() == {"regime_states": []}
    assert client.get("/api/registry/regime/strategies/strat-vol/active", headers=headers).status_code == 404

    # 2. Promote candidate -> approved through authoritative Governance decision.
    decision = _decision_for(cand, decision_id="apv-post-eval-promote")
    with _loopback_governance_server({decision["decision_id"]: decision}) as (base_url, _):
        _configure_gov_reader(monkeypatch, base_url)
        adv = client.post(
            f"/api/registry/entries/{cand['registry_id']}/advance",
            headers=headers,
            json={
                "target_state": "approved",
                "approval_decision_id": decision["decision_id"],
                "expected_artifact_state": "candidate",
                "expected_version": cand["version"],
                "expected_updated_at": cand["updated_at"],
                "command_key": "approve-post-eval",
            },
        )
        assert adv.status_code == 200, adv.text
        assert adv.json()["entry"]["artifact_state"] == "approved"

    # 3. Re-evaluating the EXACT same session now computes & serves approved/active records.
    eval_appr = client.post("/api/registry/regime/evaluate", headers=headers, json={"session": session})
    assert eval_appr.status_code == 200, eval_appr.text
    appr_set = eval_appr.json()["sets"][0]
    assert appr_set["model_status"] == "approved"
    assert appr_set["computed"] is True
    assert len(appr_set["new_regime_ids"]) == 1
    assert client.get(f"/api/registry/regime/market-state/TW/{session}", headers=headers).status_code == 200
    states = client.get("/api/registry/regime/states", headers=headers).json()["regime_states"]
    assert len(states) == 1 and states[0]["state"] == "active"
    active = client.get("/api/registry/regime/strategies/strat-vol/active", headers=headers)
    assert active.status_code == 200 and active.json()["regime_id"] == states[0]["regime_id"]

    # 4. Subsequent evaluate on same session is idempotent readback.
    eval_again = client.post("/api/registry/regime/evaluate", headers=headers, json={"session": session})
    assert eval_again.status_code == 200, eval_again.text
    assert eval_again.json()["sets"][0]["computed"] is False
    assert eval_again.json()["sets"][0]["new_regime_ids"] == []
