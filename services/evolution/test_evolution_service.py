"""
Tests for the Evolution Service API.

Exercises the full EvolutionDecision lifecycle via FastAPI TestClient:
  proposed -> reviewed -> approved -> executed

Also verifies:
  - cooldown and observation-window metadata is set on execute
  - actor-role enforcement (wrong role rejected)
  - single-active-rule enforcement
  - evidence linkage requirement
  - threshold evaluator endpoint
  - list/filter query path
  - boundary query endpoint

Run:
    python3 -m pytest services/evolution/test_evolution_service.py -v
"""
from __future__ import annotations

from services.evolution import dispatch_outbox as approval_gate

import os
import sys
import tempfile
import uuid
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

# ---- Isolate storage BEFORE importing main ----
_tmp = tempfile.mkdtemp(prefix="evo_test_")
os.environ["EVOLUTION_DATA_DIR"] = _tmp
os.environ["INCIDENT_DATA_DIR"] = _tmp

# ---- Make platform objects importable ----
_CP_GOV = Path(__file__).resolve().parent.parent / "control-plane" / "governance"
if str(_CP_GOV) not in sys.path:
    sys.path.insert(0, str(_CP_GOV))

from fastapi.testclient import TestClient  # noqa: E402

from services.foundation import (  # noqa: E402
    EnvironmentName,
    EnvironmentScope,
    EventEnvelope,
    TraceContext,
)
from services.evolution import main as evo_main  # noqa: E402
from services.evolution.testing_receipts import (  # noqa: E402
    ALL_PLANES,
    install_scripted_adapter,
    receipt_body,
)
from services.evolution import scheduler_worker  # noqa: E402
from services.evolution.main import app  # noqa: E402

# ---- Incident domain objects (for seeding postmortems in tests) ----
_INC_SVC = Path(__file__).resolve().parent.parent / "incident"
if str(_INC_SVC) not in sys.path:
    sys.path.insert(0, str(_INC_SVC))

from incident import IncidentCase, Postmortem  # noqa: E402
from services.incidents.consumer import ThresholdTelemetryIncidentConsumer  # noqa: E402

client = TestClient(app)
_SWEEP_FIXTURE_PATH = Path(__file__).with_name("fixtures") / "threshold_breach_daily_sweep.json"


def uid() -> str:
    return f"ev-t-{uuid.uuid4().hex[:8]}"


def sweep_fixture(extra: dict | None = None) -> dict:
    payload = json.loads(_SWEEP_FIXTURE_PATH.read_text(encoding="utf-8"))
    if extra:
        payload.update(extra)
    return payload


def _reset_sweep_state():
    evo_main._sweep_state.update({
        "last_success_at": None,
        "last_success_proposal_count": None,
        "last_failure_at": None,
        "last_failure_reason": None,
        "total_sweeps_run": 0,
        "total_proposals_created": 0,
    })


@pytest.fixture(autouse=True)
def reset_store(monkeypatch):
    # Lifecycle regressions use an external-HTTP-only Capital fake. Tests of
    # missing readers explicitly remove these settings.
    monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_URL", "http://capital.test")
    monkeypatch.setenv("AUTO_CONSUMER_CAPITAL_TOKEN", "synthetic-capital-reader")
    monkeypatch.delenv("AUTO_CONSUMER_CAPITAL_TOKEN_FILE", raising=False)

    def capital_get(method, url, headers, body):
        from urllib.parse import unquote
        assert method == "GET" and body is None
        key = unquote(url.rsplit("/", 1)[1])
        incident = next((i for i in evo_main.incident_store.list_incidents()
                         if i.persona_capital_binding_id == key), None)
        if incident is None:
            return 404, {}
        return 200, {"binding_id": key, "tenant_id": headers["X-Tenant-Id"],
                     "capital_pool_id": incident.capital_pool_id,
                     "persona_id": "persona-test-owner", "status": "active"}

    monkeypatch.setattr(evo_main, "_binding_owner_transport", capital_get)
    evo_main.store._decisions.clear()
    if evo_main.store._storage_path and evo_main.store._storage_path.exists():
        evo_main.store._storage_path.unlink()
    evo_main.proposal_inbox.clear()
    evo_main.incident_store._incidents.clear()
    evo_main.incident_store._postmortems.clear()
    if evo_main.incident_store._path and evo_main.incident_store._path.exists():
        evo_main.incident_store._path.unlink()
    _reset_sweep_state()
    yield
    evo_main.store._decisions.clear()
    if evo_main.store._storage_path and evo_main.store._storage_path.exists():
        evo_main.store._storage_path.unlink()
    evo_main.proposal_inbox.clear()
    evo_main.incident_store._incidents.clear()
    evo_main.incident_store._postmortems.clear()
    if evo_main.incident_store._path and evo_main.incident_store._path.exists():
        evo_main.incident_store._path.unlink()
    _reset_sweep_state()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

LOW_RISK_BODY = dict(
    target_type="strategy_spec",
    target_id="strat-001",
    target_version="v1",
    action_type="retrain",
    rationale="Sharpe < 50% of baseline over last 20 days.",
    created_by_id="evolution-controller",
    threshold_snapshots=[
        {
            "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md §7.1",
            "signal_type": "performance_degradation",
            "metric_name": "sharpe_pct_of_baseline",
            "comparator": "lt",
            "observed_value": 0.42,
            "threshold_value": 0.50,
            "window": "20d",
        }
    ],
)

MEDIUM_RISK_BODY = dict(
    target_type="candidate_artifact",
    target_id="artifact-002",
    target_version="v1",
    action_type="freeze",
    rationale="PSI exceeded 0.30 for paper artifact.",
    created_by_id="evolution-controller",
    target_stage="paper",
    threshold_snapshots=[
        {
            "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md §7.3",
            "signal_type": "feature_drift",
            "metric_name": "population_stability_index",
            "comparator": "gt",
            "observed_value": 0.31,
            "threshold_value": 0.30,
        }
    ],
)

HIGH_RISK_BODY = dict(
    target_type="persona",
    target_id="persona-live-003",
    target_version="v2",
    action_type="freeze",
    rationale="Severity-1 incident.",
    created_by_id="evolution-controller",
    target_stage="live",
    linked_incident_id="inc-sev1-2026-001",
    threshold_snapshots=[
        {
            "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md §7.5",
            "signal_type": "governance_incident",
            "metric_name": "severity1_incident_count",
            "comparator": "gte",
            "observed_value": 1,
            "threshold_value": 1,
        }
    ],
)


def postmortem_delivery_request(
    *,
    proposal: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    payload_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    proposal_payload = dict(
        proposal
        or {
            "decision_id": uid(),
            "target_type": "candidate_artifact",
            "target_id": "artifact-published-postmortem",
            "target_version": "v7",
            "action_type": "flag_for_review",
            "rationale": "Published postmortem requires a governed follow-up review.",
            "created_by_id": "postmortem-bridge",
            "linked_incident_id": "inc-delivery-001",
            "linked_postmortem_id": "pm-delivery-001",
            "metadata": {"source": "postmortem.published"},
        }
    )
    postmortem_id = str(proposal_payload["linked_postmortem_id"])
    incident_id = str(proposal_payload["linked_incident_id"])
    event_payload: dict[str, Any] = {
        "postmortem_id": postmortem_id,
        "incident_id": incident_id,
        "decision_id": proposal_payload["decision_id"],
        "proposal": proposal_payload,
        "postmortem": {
            "postmortem_id": postmortem_id,
            "incident_id": incident_id,
            "status": "published",
            "published_at": "2026-07-14T12:00:00Z",
        },
        "incident": {
            "incident_id": incident_id,
            "severity": "medium",
        },
    }
    if payload_extra:
        event_payload.update(payload_extra)
    trace = TraceContext.new(
        environment=EnvironmentScope(name=EnvironmentName.SANDBOX),
        source_system="postmortem-svc",
        idempotency_key=idempotency_key,
    )
    event = EventEnvelope.new(
        event_type="postmortem.published",
        aggregate_type="postmortem",
        aggregate_id=postmortem_id,
        sequence_no=1,
        trace=trace,
        payload=event_payload,
        producer_service="postmortem-svc",
        idempotency_key=idempotency_key,
    )
    event_dict = event.to_dict()
    event_dict["payload"]["postmortem"]["published_event_id"] = event.event_id
    return {**proposal_payload, "delivery_event": event_dict}


def propose(extra: dict | None = None) -> dict:
    body = {**LOW_RISK_BODY, "decision_id": uid()}
    if extra:
        body.update(extra)
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def advance_to_reviewed(decision_id: str, apv_id: str = "apv-001") -> dict:
    r = client.post(f"/api/evolution/proposals/{decision_id}/review", json={
        "actor_role": "reviewer_on_duty",
        "actor_id": "reviewer-001",
        "approval_decision_id": apv_id,
    })
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture(autouse=True)
def scripted_receipts(execution_approvals):
    """Give /execute a downstream it can really read back.

    An EvolutionDecision now only reaches ``executed`` on a terminal receipt the
    service re-reads from the plane that did the work.  These tests are about
    lifecycle, cooldown, and reporting invariants rather than about the receipt
    gate itself, so they install a scripted downstream that reports terminal
    success; the gate's own behaviour is covered in
    ``test_l12_evo_001_dispatch_outbox.py``.
    """
    original = dict(evo_main.receipt_registry)
    adapter = install_scripted_adapter(
        evo_main.receipt_registry, *ALL_PLANES, always_succeeds=True
    )
    try:
        yield adapter
    finally:
        evo_main.receipt_registry.clear()
        evo_main.receipt_registry.update(original)


def advance_to_approved(decision_id: str, actor_role: str = "reviewer_on_duty") -> dict:
    r = client.post(f"/api/evolution/proposals/{decision_id}/approve", json={
        "actor_role": actor_role,
        "actor_id": "approver-001",
    })
    assert r.status_code == 200, r.text
    return r.json()


def advance_to_executed(decision_id: str) -> dict:
    r = client.post(f"/api/evolution/proposals/{decision_id}/execute", json={
        "execution_receipt": receipt_body(decision_id),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    })
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# Evolution input coverage
# ---------------------------------------------------------------------------

def test_input_coverage_api_fails_closed_when_no_valid_thresholds(monkeypatch):
    observed_at = datetime.now(timezone.utc).replace(microsecond=0)
    summary = {
        "runtime_id": "runtime-no-threshold-policy",
        "binding_id": "binding-no-threshold-policy",
        "deployment_stage": "paper",
        "deployment_plan_id": "plan-no-threshold-policy",
        "capital_pool_id": "pool-no-threshold-policy",
        "persona_capital_binding_id": "pcb-no-threshold-policy",
        "artifact_id": "artifact-no-threshold-policy",
        "artifact_version": "1.0.0",
        "last_heartbeat_at": observed_at.isoformat().replace("+00:00", "Z"),
    }
    monkeypatch.setattr(evo_main, "load_thresholds", lambda: [])
    monkeypatch.setattr(evo_main, "load_baselines", lambda: {})
    monkeypatch.setattr(
        evo_main,
        "default_fetch_summaries",
        lambda *_args, **_kwargs: [summary],
    )

    response = client.get("/api/evolution/input-coverage")

    assert response.status_code == 200
    coverage = response.json()
    assert coverage["thresholds_loaded"] == 0
    assert coverage["thresholds_considered"] == []
    assert coverage["monitored_artifacts"] == 1
    assert coverage["complete_artifacts"] == 0
    assert coverage["incomplete_artifacts"] == 1
    assert coverage["coverage_complete"] is False
    assert coverage["artifacts"][0]["complete"] is False
    assert any("no valid enabled thresholds" in item for item in coverage["diagnostics"])
    assert any(
        "no valid enabled thresholds" in gap
        for gap in coverage["artifacts"][0]["gaps"]
    )


# ---------------------------------------------------------------------------
# Propose — success paths
# ---------------------------------------------------------------------------

def test_propose_low_risk_returns_proposed():
    body = {**LOW_RISK_BODY, "decision_id": uid()}
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 201
    d = r.json()
    assert d["decision_state"] == "proposed"
    assert d["risk_level"] == "low"
    assert d["action_type"] == "retrain"
    assert d["is_active"] is True
    assert d["cooldown_ends_at"] is None  # not yet executed


def test_propose_medium_risk_freeze_paper():
    body = {**MEDIUM_RISK_BODY, "decision_id": uid()}
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 201
    d = r.json()
    assert d["decision_state"] == "proposed"
    assert d["risk_level"] == "medium"
    assert d["target_stage"] == "paper"


def test_propose_high_risk_freeze_live():
    body = {**HIGH_RISK_BODY, "decision_id": uid()}
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 201
    d = r.json()
    assert d["decision_state"] == "proposed"
    assert d["risk_level"] == "high"
    assert d["linked_incident_id"] == "inc-sev1-2026-001"


# ---------------------------------------------------------------------------
# Propose — error paths
# ---------------------------------------------------------------------------

def test_propose_missing_evidence_link_rejected():
    body = {
        "decision_id": uid(),
        "target_type": "strategy_spec",
        "target_id": "strat-no-evidence",
        "target_version": "v1",
        "action_type": "retrain",
        "rationale": "Missing evidence.",
        "created_by_id": "evolution-controller",
        # no evidence_refs, threshold_snapshots, linked_incident_id, linked_postmortem_id
    }
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 422
    assert "evidence" in r.json()["detail"].lower()


def test_propose_invalid_proposer_role_rejected():
    body = {
        **LOW_RISK_BODY,
        "decision_id": uid(),
        "created_by_role": "reviewer_on_duty",  # not a valid proposer role
    }
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 422


def test_propose_freeze_without_target_stage_rejected():
    body = {
        "decision_id": uid(),
        "target_type": "strategy_spec",
        "target_id": "strat-no-stage",
        "target_version": "v1",
        "action_type": "freeze",
        "rationale": "Missing target_stage.",
        "created_by_id": "evolution-controller",
        "linked_incident_id": "inc-001",
    }
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Full lifecycle: proposed -> reviewed -> approved -> executed
# ---------------------------------------------------------------------------

def test_full_lifecycle_low_risk():
    # Step 1: propose
    did = uid()
    body = {**LOW_RISK_BODY, "decision_id": did}
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 201
    assert r.json()["decision_state"] == "proposed"

    # Step 2: review
    r = client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "reviewer_on_duty",
        "actor_id": "rev-001",
        "approval_decision_id": "apv-low-001",
    })
    assert r.status_code == 200
    assert r.json()["decision_state"] == "reviewed"
    chain = r.json()["review_chain"]
    assert any(s["step_type"] == "reviewed" for s in chain)

    # Step 3: approve
    r = client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "reviewer_on_duty",
        "actor_id": "approver-001",
    })
    assert r.status_code == 200
    assert r.json()["decision_state"] == "approved"

    # Step 4: execute
    r = client.post(f"/api/evolution/proposals/{did}/execute", json={
        "execution_receipt": receipt_body(did),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    })
    assert r.status_code == 200
    d = r.json()
    assert d["decision_state"] == "executed"

    # Cooldown and observation windows must be present after execution
    assert d["cooldown_started_at"] is not None
    assert d["cooldown_ends_at"] is not None
    assert d["observation_window_started_at"] is not None
    assert d["observation_window_ends_at"] is not None

    # Low-risk retrain: 3-day cooldown, 7-day observation
    from datetime import datetime, timezone
    cd_start = datetime.fromisoformat(d["cooldown_started_at"].replace("Z", "+00:00"))
    cd_end = datetime.fromisoformat(d["cooldown_ends_at"].replace("Z", "+00:00"))
    assert (cd_end - cd_start).days == 3

    obs_start = datetime.fromisoformat(d["observation_window_started_at"].replace("Z", "+00:00"))
    obs_end = datetime.fromisoformat(d["observation_window_ends_at"].replace("Z", "+00:00"))
    assert (obs_end - obs_start).days == 7

    # Review chain must contain reviewed, approved, executed steps
    step_types = {s["step_type"] for s in d["review_chain"]}
    assert {"reviewed", "approved", "executed"}.issubset(step_types)

    # is_active is True while inside cooldown / observation window
    assert d["is_active"] is True


def test_full_lifecycle_medium_risk_freeze_paper():
    did = uid()
    body = {**MEDIUM_RISK_BODY, "decision_id": did}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "reviewer",
        "actor_id": "rev-002",
        "approval_decision_id": "apv-med-002",
    }).raise_for_status()

    client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "risk_owner",
        "actor_id": "risk-002",
    }).raise_for_status()

    r = client.post(f"/api/evolution/proposals/{did}/execute", json={
        "execution_receipt": receipt_body(did),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    })
    assert r.status_code == 200
    d = r.json()
    assert d["decision_state"] == "executed"

    # Medium-risk freeze paper: 7-day cooldown
    from datetime import datetime
    cd_start = datetime.fromisoformat(d["cooldown_started_at"].replace("Z", "+00:00"))
    cd_end = datetime.fromisoformat(d["cooldown_ends_at"].replace("Z", "+00:00"))
    assert (cd_end - cd_start).days == 7


def test_full_lifecycle_high_risk_freeze_live():
    did = uid()
    body = {**HIGH_RISK_BODY, "decision_id": did}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-003",
        "approval_decision_id": "apv-high-003",
    }).raise_for_status()

    client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-003",
    }).raise_for_status()

    r = client.post(f"/api/evolution/proposals/{did}/execute", json={
        "execution_receipt": receipt_body(did),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    })
    assert r.status_code == 200
    d = r.json()
    assert d["decision_state"] == "executed"

    # High-risk freeze live: 14-day cooldown
    from datetime import datetime
    cd_start = datetime.fromisoformat(d["cooldown_started_at"].replace("Z", "+00:00"))
    cd_end = datetime.fromisoformat(d["cooldown_ends_at"].replace("Z", "+00:00"))
    assert (cd_end - cd_start).days == 14


# ---------------------------------------------------------------------------
# Actor-role enforcement
# ---------------------------------------------------------------------------

def test_review_wrong_role_rejected():
    """Low-risk decision requires reviewer_on_duty or automated_gate; reviewer is not allowed."""
    d = propose()
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/review", json={
        "actor_role": "governance_committee",  # too high for low-risk path
        "actor_id": "actor-001",
        "approval_decision_id": "apv-xxx",
    })
    assert r.status_code == 422


def test_approve_wrong_role_rejected():
    d = propose()
    advance_to_reviewed(d["decision_id"])
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/approve", json={
        "actor_role": "governance_committee",  # not in low-risk approval matrix
        "actor_id": "actor-002",
    })
    assert r.status_code == 422


def test_execute_uses_governance_authority_not_body_role():
    d = propose()
    advance_to_reviewed(d["decision_id"])
    advance_to_approved(d["decision_id"])
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/execute", json={
        "execution_receipt": receipt_body(d['decision_id']),
        "actor_role": "reviewer_on_duty",  # not a valid execution role
        "actor_id": "actor-003",
    })
    assert r.status_code == 200, r.text
    assert r.json()["review_chain"][-1]["actor_role"] == "evolution_controller"


def test_medium_risk_operator_cannot_approve_without_risk_owner():
    """
    Regression: EVOLUTION_REVIEW_AND_THRESHOLDS.md §6.2 — medium-risk approved
    owner is Risk Owner only. Operator must not be accepted as a standalone
    approver (would bypass Risk Owner sign-off).
    """
    did = uid()
    body = {**MEDIUM_RISK_BODY, "decision_id": did, "target_id": f"artifact-op-{did}"}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    # Review with a valid reviewer role
    client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "reviewer",
        "actor_id": "rev-medium",
        "approval_decision_id": "apv-medium-op",
    }).raise_for_status()

    # Attempt to approve as operator — must be rejected
    r = client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "operator",
        "actor_id": "op-medium",
    })
    assert r.status_code == 422, (
        f"operator must not be able to approve a medium-risk decision alone; "
        f"got {r.status_code}: {r.text}"
    )


def test_boundary_medium_risk_does_not_surface_operator_as_approved_owner():
    """
    The governance read path (boundary_for) must not expose operator as an
    approved_owner_role for medium-risk decisions.
    """
    did = uid()
    body = {**MEDIUM_RISK_BODY, "decision_id": did, "target_id": f"artifact-bnd-{did}"}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    r = client.get(f"/api/evolution/proposals/{did}/boundary")
    assert r.status_code == 200
    b = r.json()
    assert "operator" not in b["approved_owner_roles"], (
        f"operator must not appear as approved_owner_role for medium-risk; "
        f"got: {b['approved_owner_roles']}"
    )
    assert "risk_owner" in b["approved_owner_roles"]


# ---------------------------------------------------------------------------
# State-machine transitions
# ---------------------------------------------------------------------------

def test_cannot_review_from_approved():
    d = propose()
    advance_to_reviewed(d["decision_id"])
    advance_to_approved(d["decision_id"])
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/review", json={
        "actor_role": "reviewer_on_duty",
        "actor_id": "rev-late",
        "approval_decision_id": "apv-late",
    })
    assert r.status_code == 422


def test_cannot_approve_from_proposed():
    d = propose()
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/approve", json={
        "actor_role": "reviewer_on_duty",
        "actor_id": "approver-too-early",
    })
    assert r.status_code == 422


def test_cannot_execute_from_proposed():
    d = propose()
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/execute", json={
        "execution_receipt": receipt_body(d['decision_id']),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    })
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Reject and cancel paths
# ---------------------------------------------------------------------------

def test_reject_from_reviewed():
    d = propose()
    advance_to_reviewed(d["decision_id"])
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/reject", json={
        "actor_role": "reviewer_on_duty",
        "actor_id": "rev-reject",
        "note": "Not actionable at this time.",
    })
    assert r.status_code == 200
    assert r.json()["decision_state"] == "rejected"


def test_cancel_from_proposed():
    d = propose()
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/cancel", json={
        "actor_role": "operator",
        "actor_id": "op-cancel",
        "note": "Stale proposal — manually cancelled.",
    })
    assert r.status_code == 200
    assert r.json()["decision_state"] == "canceled"


@pytest.fixture
def pool_publication_authority(monkeypatch, tmp_path):
    """Real strict BFF authentication and history route behind the owner HTTP seam."""
    import base64
    import hashlib
    import hmac
    import io
    import time
    import urllib.request
    from types import SimpleNamespace
    from urllib.error import HTTPError
    from fastapi import FastAPI
    from services.control_plane.bff.auth.policy import extract_identity
    from services.control_plane.bff.tests import test_persona_pool_publish_route as routes
    from services.persona.pool_publish_port import membership_digest

    secret = "test-publication-authority-secret-32-characters"
    for key, value in {"PANTHEON_BFF_AUTH_MODE": "strict", "PANTHEON_BFF_AUTH_STUB": "false",
                       "PANTHEON_BFF_JWT_SECRET": secret, "PANTHEON_BFF_JWT_ISSUER": "test-issuer",
                       "PANTHEON_BFF_JWT_AUDIENCE": "test-audience", "EVOLUTION_AUTH_MODE": "token",
                       "EVOLUTION_AUTH_TOKEN": "test-evolution-shared", "EVOLUTION_AUTH_ALLOWED_TENANTS": "default",
                       "PANTHEON_BFF_URL": "http://publication-owner.test"}.items():
        monkeypatch.setenv(key, value)

    def token(**overrides):
        now = int(time.time())
        claims = {"sub": "persona-pool-cycle", "roles": ["persona_pool_publisher"],
                  "tenant_id": "default", "allowed_tenants": ["default"],
                  "iss": "test-issuer", "aud": "test-audience", "iat": now, "nbf": now,
                  "exp": now + 300, **overrides}
        encode = lambda value: base64.urlsafe_b64encode(value).rstrip(b"=")
        signed = encode(b'{"alg":"HS256","typ":"JWT"}') + b"." + encode(json.dumps(claims).encode())
        return (signed + b"." + encode(hmac.new(secret.encode(), signed, hashlib.sha256).digest())).decode()

    members = [{"artifact_ref": "artifact-a", "checksum": "sha256:" + "a" * 64,
                "stage": "active", "risk_weight": 1.0}]
    history = {"published": {"2": {"pool_version": 2, "status": "published", "members": members,
                "approval_decision_id": "apv-persona-pool-test-v2", "envelope_artifact_id": "artifact-v2",
                "envelope_version": "1.2.0"}},
               "current_envelope": {"pool_version": 2, "artifact_id": "artifact-v2", "version": "1.2.0"}}
    read_store = routes.create_in_memory_read_surface_ports()
    command_store = routes.CommandStore(str(tmp_path / "commands.jsonl"))
    service = routes.PersonaService(write_owner=read_store, read_store=read_store,
                                   ranking_write_owner=read_store, command_store=command_store)
    bff = FastAPI()
    bff.include_router(routes.create_personas_router(service=service, get_read_store=lambda: read_store,
                       get_command_store=lambda: command_store, extract_identity_fn=extract_identity))
    monkeypatch.setattr(routes.personas_lifecycle, "_pool_publisher", lambda auth: SimpleNamespace(history=lambda *a: history))
    monkeypatch.setattr(routes.personas_lifecycle, "_ensure_persona_exists", lambda *a: None)
    bff_client = TestClient(bff)
    original_urlopen = urllib.request.urlopen
    reads = []

    def owner_http(request, timeout):
        if not request.full_url.startswith("http://publication-owner.test/"):
            return original_urlopen(request, timeout=timeout)
        reads.append(request.full_url)
        response = bff_client.get(request.full_url.replace("http://publication-owner.test", ""),
                                  headers=dict(request.header_items()))
        if response.status_code != 200:
            raise HTTPError(request.full_url, response.status_code, "owner refused", {}, None)
        return io.StringIO(response.text)

    monkeypatch.setattr(urllib.request, "urlopen", owner_http)
    headers = dict(client.headers)
    client.headers.update({"Authorization": "Bearer test-evolution-shared", "X-Tenant-Id": "default",
                          "X-Pool-Publication-Authorization": "Bearer " + token()})
    yield SimpleNamespace(history=history, token=token, reads=reads, digest=membership_digest({"members": members}))
    client.headers.clear()
    client.headers.update(headers)


def _pool_test_membership_digest():
    from services.persona.pool_publish_port import membership_digest
    return membership_digest({"members": [{"artifact_ref": "artifact-a", "checksum": "sha256:" + "a" * 64,
                                           "stage": "active"}]})


def _pending_pool_publication():
    return propose({"target_type": "persona", "target_id": "persona-pool-test", "persona_id": "persona-pool-test",
                    "action_type": "flag_for_review", "created_by_id": "persona-svc", "risk_level": "low",
                    "metadata": {"decision_kind": "pool_envelope_publication", "paper_only": True,
                                 "membership_digest": _pool_test_membership_digest()}})


def _withdrawal_body():
    return {"tenant_id": "default", "persona_id": "persona-pool-test",
            "actor_role": "evolution_controller", "actor_id": "persona-svc",
            "membership_digest": _pool_test_membership_digest(), "superseded_by": "apv-persona-pool-test-v2",
            "note": "publication_membership_already_confirmed"}


def test_pool_publication_superseded_is_not_pending_and_replay_preserves_record(pool_publication_authority):
    d = _pending_pool_publication()
    body = {**_withdrawal_body(), "tenant_id": d["tenant_id"]}
    path = f"/api/evolution/proposals/{d['decision_id']}/supersede"
    first = client.post(path, json=body)
    assert first.status_code == 200, first.text
    assert first.json()["decision_state"] == "superseded"
    assert first.json()["metadata"]["superseded_reason"] == body["note"]
    assert client.post(path, json=body).json() == first.json()
    pending = client.get("/api/evolution/proposals", params={"target_id": d["target_id"], "decision_state": "proposed,reviewed"})
    assert pending.status_code == 200 and pending.json() == []


@pytest.mark.parametrize("field,value", [("tenant_id", "foreign"), ("actor_id", "operator"),
    ("persona_id", "foreign"), ("membership_digest", "other"), ("actor_role", "operator"),
    ("superseded_by", "unverified"), ("note", "other")])
def test_pool_publication_withdrawal_rejects_wrong_binding(field, value, pool_publication_authority):
    d = _pending_pool_publication()
    body = {**_withdrawal_body(), "tenant_id": d["tenant_id"], field: value}
    out = client.post(f"/api/evolution/proposals/{d['decision_id']}/supersede", json=body)
    assert out.status_code == 403
    assert client.get(f"/api/evolution/proposals/{d['decision_id']}").json()["decision_state"] == "proposed"


def test_pool_publication_withdrawal_cannot_override_an_operator_decision(pool_publication_authority):
    d = _pending_pool_publication()
    advance_to_reviewed(d["decision_id"])
    advance_to_approved(d["decision_id"])
    body = {**_withdrawal_body(), "tenant_id": d["tenant_id"]}
    out = client.post(f"/api/evolution/proposals/{d['decision_id']}/supersede", json=body)
    assert out.status_code == 409
    assert client.get(f"/api/evolution/proposals/{d['decision_id']}").json()["decision_state"] == "approved"


def test_pool_publication_withdrawal_cannot_supersede_other_proposal_kinds(pool_publication_authority):
    d = propose()
    out = client.post(f"/api/evolution/proposals/{d['decision_id']}/supersede",
                      json={**_withdrawal_body(), "tenant_id": d["tenant_id"]})
    assert out.status_code == 403
    assert client.get(f"/api/evolution/proposals/{d['decision_id']}").json()["decision_state"] == "proposed"


def test_pool_publication_withdrawal_cas_preserves_concurrent_operator_approval(monkeypatch, pool_publication_authority):
    d = _pending_pool_publication()
    advance_to_reviewed(d["decision_id"])
    put = evo_main.store.put
    def operator_wins(decision):
        if decision.decision_state == "superseded":
            monkeypatch.setattr(evo_main.store, "put", put)
            advance_to_approved(d["decision_id"])
        return put(decision)
    monkeypatch.setattr(evo_main.store, "put", operator_wins)
    out = client.post(f"/api/evolution/proposals/{d['decision_id']}/supersede",
                      json={**_withdrawal_body(), "tenant_id": d["tenant_id"]})
    assert out.status_code == 422
    assert client.get(f"/api/evolution/proposals/{d['decision_id']}").json()["decision_state"] == "approved"


@pytest.mark.parametrize("credential", ["missing", "forged", "wrong_subject", "wrong_role", "wrong_tenant",
                                         "expired", "wrong_issuer", "wrong_audience"])
def test_pool_publication_actor_fields_cannot_replace_authenticated_service(credential, pool_publication_authority):
    authority = pool_publication_authority
    d = _pending_pool_publication()
    claims = {"wrong_subject": {"sub": "other-service"}, "wrong_role": {"roles": ["operator"]},
              "wrong_tenant": {"tenant_id": "foreign", "allowed_tenants": ["foreign"]},
              "expired": {"exp": 1}, "wrong_issuer": {"iss": "foreign"},
              "wrong_audience": {"aud": "foreign"}}
    if credential == "missing":
        del client.headers["X-Pool-Publication-Authorization"]
    else:
        value = "forged.actor.claims" if credential == "forged" else authority.token(**claims[credential])
        client.headers["X-Pool-Publication-Authorization"] = "Bearer " + value
    response = client.post(f"/api/evolution/proposals/{d['decision_id']}/supersede", json=_withdrawal_body())
    assert response.status_code == 403, response.text
    assert client.get(f"/api/evolution/proposals/{d['decision_id']}").json()["decision_state"] == "proposed"


@pytest.mark.parametrize("mode", ["permissive", "stub"])
def test_pool_publication_authority_requires_strict_owner_auth(mode, pool_publication_authority, monkeypatch):
    d = _pending_pool_publication()
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    if mode == "stub":
        monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    response = client.post(f"/api/evolution/proposals/{d['decision_id']}/supersede", json=_withdrawal_body())
    assert response.status_code == 403
    assert client.get(f"/api/evolution/proposals/{d['decision_id']}").json()["decision_state"] == "proposed"


@pytest.mark.parametrize("mismatch", ["membership", "approval", "dispatched", "pointer", "newer_dispatch"])
def test_pool_publication_withdrawal_requires_confirmed_owner_pins(mismatch, pool_publication_authority):
    d = _pending_pool_publication()
    history = pool_publication_authority.history
    receipt = history["published"]["2"]
    if mismatch == "membership":
        receipt["members"][0]["stage"] = "trial"
    elif mismatch == "approval":
        receipt["approval_decision_id"] = "apv-persona-pool-other-v2"
    elif mismatch == "dispatched":
        receipt["status"] = "dispatched"
    elif mismatch == "pointer":
        history["current_envelope"]["artifact_id"] = "other"
    else:
        history["published"]["3"] = {**receipt, "pool_version": 3, "status": "dispatched"}
    response = client.post(f"/api/evolution/proposals/{d['decision_id']}/supersede", json=_withdrawal_body())
    assert response.status_code == 403
    assert client.get(f"/api/evolution/proposals/{d['decision_id']}").json()["decision_state"] == "proposed"


def test_pool_publication_withdrawal_owner_unavailable_preserves_pending(pool_publication_authority, monkeypatch):
    import urllib.request
    from urllib.error import URLError
    d = _pending_pool_publication()
    def unavailable(*args, **kwargs):
        raise URLError("owner unavailable")
    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    response = client.post(f"/api/evolution/proposals/{d['decision_id']}/supersede", json=_withdrawal_body())
    assert response.status_code == 503
    assert client.get(f"/api/evolution/proposals/{d['decision_id']}").json()["decision_state"] == "proposed"


def test_cancel_from_approved():
    d = propose()
    advance_to_reviewed(d["decision_id"])
    advance_to_approved(d["decision_id"])
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/cancel", json={
        "actor_role": "risk_owner",
        "actor_id": "risk-cancel",
        "note": "Situation changed; decision no longer needed.",
    })
    assert r.status_code == 200
    assert r.json()["decision_state"] == "canceled"


# ---------------------------------------------------------------------------
# Single-active-rule
# ---------------------------------------------------------------------------

def test_single_active_rule_blocks_duplicate_target():
    target_id = f"strat-single-{uuid.uuid4().hex[:6]}"
    # First proposal — should succeed
    body1 = {**LOW_RISK_BODY, "decision_id": uid(), "target_id": target_id}
    r1 = client.post("/api/evolution/proposals", json=body1)
    assert r1.status_code == 201

    # Second proposal for the same target — should be blocked
    body2 = {**LOW_RISK_BODY, "decision_id": uid(), "target_id": target_id}
    r2 = client.post("/api/evolution/proposals", json=body2)
    assert r2.status_code == 422
    assert "single-active-rule" in r2.json()["detail"]


# ---------------------------------------------------------------------------
# List / filter
# ---------------------------------------------------------------------------

def test_list_returns_all():
    r = client.get("/api/evolution/proposals")
    assert r.status_code == 200
    assert isinstance(r.json(), list)


def test_list_filter_by_state():
    # Create a fresh proposed decision
    did = uid()
    body = {**LOW_RISK_BODY, "decision_id": did, "target_id": f"strat-filter-{did}"}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    r = client.get("/api/evolution/proposals", params={"decision_state": "proposed"})
    assert r.status_code == 200
    states = {d["decision_state"] for d in r.json()}
    assert states == {"proposed"}


def test_list_filter_by_decidable_states_filters_before_serializing(monkeypatch):
    prop_id = uid()
    rev_id = uid()
    app_id = uid()
    for did, tid in ((prop_id, f"strat-p-{prop_id}"), (rev_id, f"strat-r-{rev_id}"), (app_id, f"strat-a-{app_id}")):
        client.post("/api/evolution/proposals", json={**LOW_RISK_BODY, "decision_id": did, "target_id": tid}).raise_for_status()
    advance_to_reviewed(rev_id, apv_id=f"apv-{rev_id}")
    advance_to_reviewed(app_id, apv_id=f"apv-{app_id}")
    advance_to_approved(app_id)

    serialized_ids = []
    orig_to_resp = evo_main._decision_to_response

    def _spy_to_resp(decision):
        serialized_ids.append(decision.decision_id)
        return orig_to_resp(decision)

    copied_ids = []
    orig_copy = evo_main.store._copy_for_caller

    def _spy_copy(decision):
        copied_ids.append(decision.decision_id)
        return orig_copy(decision)

    monkeypatch.setattr(evo_main, "_decision_to_response", _spy_to_resp)
    monkeypatch.setattr(evo_main.store, "_copy_for_caller", _spy_copy)

    r = client.get("/api/evolution/proposals", params={"decision_state": "reviewed,under_review,in_review"})
    assert r.status_code == 200
    assert [d["decision_id"] for d in r.json()] == [rev_id]
    assert serialized_ids == [rev_id]
    assert copied_ids == [rev_id]


def test_list_filter_by_target_id():
    target_id = f"strat-list-{uuid.uuid4().hex[:6]}"
    did = uid()
    body = {**LOW_RISK_BODY, "decision_id": did, "target_id": target_id}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    r = client.get("/api/evolution/proposals", params={"target_id": target_id})
    assert r.status_code == 200
    items = r.json()
    assert len(items) == 1
    assert items[0]["target_id"] == target_id


def test_list_active_only():
    r = client.get("/api/evolution/proposals", params={"active_only": "true"})
    assert r.status_code == 200
    for item in r.json():
        assert item["is_active"] is True


# ---------------------------------------------------------------------------
# Get single
# ---------------------------------------------------------------------------

def test_get_single():
    d = propose()
    r = client.get(f"/api/evolution/proposals/{d['decision_id']}")
    assert r.status_code == 200
    assert r.json()["decision_id"] == d["decision_id"]


def test_get_missing_returns_404():
    r = client.get("/api/evolution/proposals/does-not-exist")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Boundary query
# ---------------------------------------------------------------------------

def test_boundary_low_risk():
    d = propose()
    r = client.get(f"/api/evolution/proposals/{d['decision_id']}/boundary")
    assert r.status_code == 200
    b = r.json()
    assert b["default_cooldown_days"] == 3
    assert b["default_observation_days"] == 7
    assert "reviewer_on_duty" in b["reviewed_owner_roles"]


def test_boundary_high_risk_live_with_active_runtime():
    did = uid()
    body = {**HIGH_RISK_BODY, "decision_id": did, "target_id": f"persona-br-{did}"}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    r = client.get(
        f"/api/evolution/proposals/{did}/boundary",
        params={"has_active_runtime": "true"},
    )
    assert r.status_code == 200
    b = r.json()
    assert b["boundary_key"] == "freeze_live_active_runtime"
    assert b["default_cooldown_days"] == 14
    assert "deployment.freeze_stage" in b["followthrough"]


# ---------------------------------------------------------------------------
# Threshold evaluator
# ---------------------------------------------------------------------------

def test_threshold_eval_retrain_signal():
    r = client.post("/api/evolution/threshold-evaluate", json={
        "snapshot": {
            "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md §7.1",
            "signal_type": "performance_degradation",
            "metric_name": "sharpe_pct_of_baseline",
            "comparator": "lt",
            "observed_value": 0.40,
            "threshold_value": 0.50,
        }
    })
    assert r.status_code == 200
    assert r.json()["proposed_action"] == "retrain"


def test_threshold_eval_freeze_governance_incident():
    r = client.post("/api/evolution/threshold-evaluate", json={
        "snapshot": {
            "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md §7.5",
            "signal_type": "governance_incident",
            "metric_name": "severity1_incident_count",
            "comparator": "gte",
            "observed_value": 1,
            "threshold_value": 1,
        },
        "context": {"has_active_runtime": True},
    })
    assert r.status_code == 200
    ev = r.json()
    assert ev["proposed_action"] == "freeze"
    assert ev["requires_runtime_followthrough"] is True


def test_threshold_eval_observe_psi_warning():
    r = client.post("/api/evolution/threshold-evaluate", json={
        "snapshot": {
            "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md §7.3",
            "signal_type": "feature_drift",
            "metric_name": "population_stability_index",
            "comparator": "gt",
            "observed_value": 0.22,
            "threshold_value": 0.20,
        }
    })
    assert r.status_code == 200
    assert r.json()["proposed_action"] == "observe"


def test_threshold_eval_unknown_metric_rejected():
    r = client.post("/api/evolution/threshold-evaluate", json={
        "snapshot": {
            "policy_source": "somewhere",
            "signal_type": "feature_drift",
            "metric_name": "unknown_metric_xyz",
            "comparator": "gt",
            "observed_value": 99,
            "threshold_value": 1,
        }
    })
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Evidence linkage in list response
# ---------------------------------------------------------------------------

def test_propose_with_evidence_refs_round_trips():
    did = uid()
    body = {
        "decision_id": did,
        "target_type": "strategy_spec",
        "target_id": f"strat-ev-{did}",
        "target_version": "v1",
        "action_type": "retrain",
        "rationale": "Test evidence ref round-trip.",
        "created_by_id": "evolution-controller",
        "evidence_refs": [
            {
                "ref_type": "telemetry_summary",
                "ref_id": "tel-sum-998",
                "storage_ref": {"backend": "object_store", "path": "/telemetry/sum/998"},
                "note": "Sharpe collapse summary bundle.",
            }
        ],
    }
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 201
    d = r.json()
    assert len(d["evidence_refs"]) == 1
    assert d["evidence_refs"][0]["ref_id"] == "tel-sum-998"
    assert d["evidence_refs"][0]["note"] == "Sharpe collapse summary bundle."

    # Also verify via GET
    r2 = client.get(f"/api/evolution/proposals/{did}")
    assert r2.status_code == 200
    assert r2.json()["evidence_refs"][0]["ref_id"] == "tel-sum-998"
    assert r2.json()["evidence_refs"][0]["note"] == "Sharpe collapse summary bundle."


# ---------------------------------------------------------------------------
# HTTP boundary validation — invalid enum inputs must return 4xx not 500
# ---------------------------------------------------------------------------

def test_propose_invalid_evidence_ref_type_returns_400():
    """Invalid EvidenceRefType value must return 400, not an uncaught ValueError/500."""
    did = uid()
    body = {
        "decision_id": did,
        "target_type": "strategy_spec",
        "target_id": f"strat-bad-ref-{did}",
        "target_version": "v1",
        "action_type": "retrain",
        "rationale": "Testing invalid ref_type.",
        "created_by_id": "evolution-controller",
        "evidence_refs": [
            {
                "ref_type": "not_a_valid_ref_type",
                "ref_id": "ref-999",
            }
        ],
    }
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 400
    assert "ref_type" in r.json()["detail"].lower()


def test_execute_invalid_freeze_mode_returns_400():
    """Invalid FreezeFollowthroughMode value must return 400, not an uncaught ValueError/500."""
    d = propose()
    advance_to_reviewed(d["decision_id"])
    advance_to_approved(d["decision_id"])
    r = client.post(f"/api/evolution/proposals/{d['decision_id']}/execute", json={
        "execution_receipt": receipt_body(d['decision_id']),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
        "freeze_mode": "not_a_valid_freeze_mode",
    })
    assert r.status_code == 400
    assert "freeze_mode" in r.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Evolution → incident store back-link
# ---------------------------------------------------------------------------

def _seed_incident_and_postmortem(
    postmortem_id: str,
    *,
    incident_id: str | None = None,
    incident_overrides: dict[str, Any] | None = None,
    postmortem_overrides: dict[str, Any] | None = None,
) -> str:
    """Seed a minimal IncidentCase + Postmortem into the incident store."""
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    inc_id = incident_id or f"inc-seed-{postmortem_id}"
    incident_payload = {
        "incident_id": inc_id,
        "title": "Seed incident for evolution link test",
        "status": "open",
        "severity": "medium",
        "created_at": now,
        "binding_id": "bind-seed-001",
        "deployment_stage": "paper",
        "deployment_plan_id": "plan-seed-001",
        "capital_pool_id": "pool-seed-001",
        "persona_capital_binding_id": "pcb-seed-001",
        "artifact_id": "artifact-seed-001",
        "artifact_version": "v1",
        "runtime_id": "runtime-seed-001",
        "trace_id": "trace-seed-001",
    }
    incident_payload.update(incident_overrides or {})
    inc = IncidentCase(
        **incident_payload,
    )
    evo_main.incident_store.create_incident(inc)
    postmortem_payload = dict(
        postmortem_id=postmortem_id,
        title="Seed postmortem for evolution link test",
        status="draft",
        created_at=now,
        incident_id=inc_id,
        binding_id=inc.binding_id,
        deployment_stage=inc.deployment_stage,
        deployment_plan_id=inc.deployment_plan_id,
        capital_pool_id=inc.capital_pool_id,
        persona_capital_binding_id=inc.persona_capital_binding_id,
        artifact_id=inc.artifact_id,
        artifact_version=inc.artifact_version,
        runtime_id=inc.runtime_id,
        trace_id=inc.trace_id,
        root_cause="Seed root cause for test.",
    )
    postmortem_payload.update(postmortem_overrides or {})
    pm = Postmortem(**postmortem_payload)
    evo_main.incident_store.create_postmortem(pm)
    return inc_id


def test_propose_with_linked_postmortem_populates_back_link():
    """Proposing with linked_postmortem_id must write linked_evolution_decision_id to the Postmortem."""
    pm_id = f"pm-link-{uuid.uuid4().hex[:8]}"
    _seed_incident_and_postmortem(pm_id)

    did = uid()
    body = {
        "decision_id": did,
        "target_type": "strategy_spec",
        "target_id": f"strat-pm-link-{did}",
        "target_version": "v1",
        "action_type": "retrain",
        "rationale": "Post-incident retrain triggered by postmortem findings.",
        "created_by_id": "evolution-controller",
        "linked_postmortem_id": pm_id,
        "threshold_snapshots": [
            {
                "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md §7.1",
                "signal_type": "performance_degradation",
                "metric_name": "sharpe_pct_of_baseline",
                "comparator": "lt",
                "observed_value": 0.45,
                "threshold_value": 0.50,
            }
        ],
    }
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 201
    d = r.json()
    assert d["linked_postmortem_id"] == pm_id

    # Verify the back-link was written to the incident store
    pm = evo_main.incident_store.get_postmortem(pm_id)
    assert pm is not None
    assert pm.linked_evolution_decision_id == did


def test_propose_with_unknown_postmortem_returns_422():
    """Proposing with a linked_postmortem_id that does not exist must return 422."""
    body = {
        "decision_id": uid(),
        "target_type": "strategy_spec",
        "target_id": f"strat-bad-pm-{uuid.uuid4().hex[:6]}",
        "target_version": "v1",
        "action_type": "retrain",
        "rationale": "References a non-existent postmortem.",
        "created_by_id": "evolution-controller",
        "linked_postmortem_id": "pm-does-not-exist",
        "threshold_snapshots": [
            {
                "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md §7.1",
                "signal_type": "performance_degradation",
                "metric_name": "sharpe_pct_of_baseline",
                "comparator": "lt",
                "observed_value": 0.45,
                "threshold_value": 0.50,
            }
        ],
    }
    r = client.post("/api/evolution/proposals", json=body)
    assert r.status_code == 422
    assert "postmortem" in r.json()["detail"].lower()


# ---------------------------------------------------------------------------
# EVOCHAIN-003: durable postmortem.published delivery to generic proposals
# ---------------------------------------------------------------------------

def test_generic_proposal_accepts_self_contained_postmortem_delivery():
    body = postmortem_delivery_request()
    postmortem_id = body["linked_postmortem_id"]
    assert evo_main.incident_store.get_postmortem(postmortem_id) is None

    response = client.post("/api/evolution/proposals", json=body)

    assert response.status_code == 201, response.text
    decision = response.json()
    assert decision["decision_state"] == "proposed"
    assert decision["linked_postmortem_id"] == postmortem_id
    assert decision["linked_incident_id"] == body["linked_incident_id"]
    inbox_records = json.loads(evo_main.proposal_inbox.path.read_text(encoding="utf-8"))
    assert list(inbox_records) == [body["delivery_event"]["event_id"]]
    receipt = next(iter(inbox_records.values()))["receipt"]
    assert receipt["status"] == "applied"
    assert receipt["audit_action_ref"] == body["decision_id"]


def test_exact_delivery_replay_returns_200_without_resetting_review_state():
    body = postmortem_delivery_request()
    decision_id = body["decision_id"]
    created = client.post("/api/evolution/proposals", json=body)
    assert created.status_code == 201, created.text
    advance_to_reviewed(decision_id)

    replay = client.post("/api/evolution/proposals", json=body)

    assert replay.status_code == 200, replay.text
    assert replay.json()["decision_state"] == "reviewed"
    assert len(evo_main.store.list_all()) == 1
    inbox_records = json.loads(evo_main.proposal_inbox.path.read_text(encoding="utf-8"))
    assert len(inbox_records) == 1


def test_ordinary_proposal_cannot_bypass_delivery_binding_or_reset_review_state():
    body = postmortem_delivery_request()
    decision_id = body["decision_id"]
    created = client.post("/api/evolution/proposals", json=body)
    assert created.status_code == 201, created.text
    advance_to_reviewed(decision_id)

    no_envelope = dict(body["delivery_event"]["payload"]["proposal"])
    bypass = client.post("/api/evolution/proposals", json=no_envelope)

    assert bypass.status_code == 409, bypass.text
    assert "durable delivery event" in bypass.json()["detail"]
    assert evo_main.store.get(decision_id).decision_state == "reviewed"
    assert len(evo_main.store.list_all()) == 1


def test_same_idempotency_delivery_with_new_commit_event_is_conflict():
    first = postmortem_delivery_request()
    proposal = dict(first["delivery_event"]["payload"]["proposal"])
    idempotency_key = first["delivery_event"]["idempotency_key"]
    regenerated = postmortem_delivery_request(
        proposal=proposal,
        idempotency_key=idempotency_key,
    )
    assert regenerated["delivery_event"]["event_id"] != first["delivery_event"]["event_id"]

    created = client.post("/api/evolution/proposals", json=first)
    replay = client.post("/api/evolution/proposals", json=regenerated)

    assert created.status_code == 201, created.text
    assert replay.status_code == 409, replay.text
    assert "divergent semantics" in replay.json()["detail"]
    assert len(evo_main.store.list_all()) == 1


def test_delivery_event_identity_rejects_divergent_envelope():
    body = postmortem_delivery_request()
    created = client.post("/api/evolution/proposals", json=body)
    assert created.status_code == 201, created.text
    divergent = json.loads(json.dumps(body))
    divergent["delivery_event"]["payload"]["incident"]["severity"] = "critical"

    conflict = client.post("/api/evolution/proposals", json=divergent)

    assert conflict.status_code == 409
    assert "divergent" in conflict.json()["detail"]


def test_delivery_event_rejects_outer_proposal_divergence():
    body = postmortem_delivery_request()
    body["rationale"] = "A different proposal was placed outside the signed snapshot."

    conflict = client.post("/api/evolution/proposals", json=body)

    assert conflict.status_code == 409
    assert "snapshot diverges" in conflict.json()["detail"]
    assert evo_main.store.get(body["decision_id"]) is None


def test_delivery_recovers_matching_decision_without_receipt_or_overwrite():
    body = postmortem_delivery_request()
    request = evo_main.ProposeRequest(**body)
    existing = evo_main._build_proposed_decision(
        request,
        require_local_postmortem=False,
    )
    evo_main.store.put(existing)
    advance_to_reviewed(body["decision_id"])
    assert not evo_main.proposal_inbox.path.exists()

    recovered = client.post("/api/evolution/proposals", json=body)

    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["decision_state"] == "reviewed"
    assert evo_main.proposal_inbox.path.exists()
    assert len(evo_main.store.list_all()) == 1


def test_delivery_rejects_preexisting_divergent_decision_without_receipt():
    body = postmortem_delivery_request()
    request = evo_main.ProposeRequest(**body)
    existing = evo_main._build_proposed_decision(
        request,
        require_local_postmortem=False,
    )
    existing.rationale = "A different proposal already owns this decision ID."
    evo_main.store.put(existing)

    conflict = client.post("/api/evolution/proposals", json=body)

    assert conflict.status_code == 409
    assert "occupied" in conflict.json()["detail"]
    assert evo_main.store.get(body["decision_id"]).rationale == existing.rationale
    assert not evo_main.proposal_inbox.path.exists()


def test_delivery_requires_published_postmortem_snapshot():
    body = postmortem_delivery_request()
    body["delivery_event"]["payload"]["postmortem"]["status"] = "draft"

    response = client.post("/api/evolution/proposals", json=body)

    assert response.status_code == 422
    assert "must be published" in response.json()["detail"]
    assert evo_main.store.get(body["decision_id"]) is None


def test_delivery_rejects_non_postmortem_producer():
    body = postmortem_delivery_request()
    body["delivery_event"]["producer_service"] = "untrusted-producer"

    response = client.post("/api/evolution/proposals", json=body)

    assert response.status_code == 422
    assert "producer_service" in response.json()["detail"]
    assert evo_main.store.get(body["decision_id"]) is None


def test_delivery_rejects_mismatched_publication_commit_marker():
    body = postmortem_delivery_request()
    body["delivery_event"]["payload"]["postmortem"]["published_event_id"] = "evt-other"

    response = client.post("/api/evolution/proposals", json=body)

    assert response.status_code == 409
    assert "published_event_id" in response.json()["detail"]
    assert evo_main.store.get(body["decision_id"]) is None


@pytest.mark.parametrize("snapshot_name", ["postmortem", "incident"])
def test_delivery_requires_complete_owner_snapshots(snapshot_name: str):
    body = postmortem_delivery_request()
    body["delivery_event"]["payload"].pop(snapshot_name)

    response = client.post("/api/evolution/proposals", json=body)

    assert response.status_code == 422
    assert f"{snapshot_name} snapshot is required" in response.json()["detail"]
    assert evo_main.store.get(body["decision_id"]) is None


def test_proposal_inbox_two_instances_preserve_concurrent_records(tmp_path):
    path = tmp_path / "proposal-inbox.json"
    first_inbox = evo_main._EvolutionProposalInbox(path)
    second_inbox = evo_main._EvolutionProposalInbox(path)
    bodies = [postmortem_delivery_request() for _ in range(24)]

    def record(index: int) -> None:
        body = bodies[index]
        event = EventEnvelope.from_dict(body["delivery_event"])
        selected = first_inbox if index % 2 == 0 else second_inbox
        proposal = body["delivery_event"]["payload"]["proposal"]
        with selected.locked():
            selected.record_applied_unlocked(
                event=event,
                decision_id=body["decision_id"],
                event_fingerprint=evo_main.sha256_checksum(event.to_dict()),
                semantic_event_fingerprint=evo_main.sha256_checksum(event.to_dict()),
                proposal_fingerprint=evo_main.sha256_checksum(proposal),
                decision_fingerprint=f"decision-{index}",
                notes="concurrent inbox test",
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(record, range(len(bodies))))

    restarted = evo_main._EvolutionProposalInbox(path)
    with restarted.locked():
        records = restarted._read_unlocked()
    assert len(records) == len(bodies)
    assert set(records) == {
        body["delivery_event"]["event_id"] for body in bodies
    }


def test_proposal_inbox_write_failure_keeps_previous_json_restartable(
    tmp_path,
    monkeypatch,
):
    path = tmp_path / "proposal-inbox.json"
    inbox = evo_main._EvolutionProposalInbox(path)
    first = postmortem_delivery_request()
    second = postmortem_delivery_request()

    def append(body: dict[str, Any]) -> None:
        event = EventEnvelope.from_dict(body["delivery_event"])
        proposal = body["delivery_event"]["payload"]["proposal"]
        with inbox.locked():
            inbox.record_applied_unlocked(
                event=event,
                decision_id=body["decision_id"],
                event_fingerprint=evo_main.sha256_checksum(event.to_dict()),
                semantic_event_fingerprint=evo_main.sha256_checksum(event.to_dict()),
                proposal_fingerprint=evo_main.sha256_checksum(proposal),
                decision_fingerprint=body["decision_id"],
                notes="write failure test",
            )

    append(first)
    original_replace = evo_main.os.replace

    def fail_replace(*_args, **_kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(evo_main.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk unavailable"):
        append(second)
    monkeypatch.setattr(evo_main.os, "replace", original_replace)

    restarted = evo_main._EvolutionProposalInbox(path)
    with restarted.locked():
        records = restarted._read_unlocked()
    assert list(records) == [first["delivery_event"]["event_id"]]


# ---------------------------------------------------------------------------
# MGMT-EVO-002: proposal creation from incident / postmortem
# ---------------------------------------------------------------------------

def test_propose_from_incident_postmortem_derives_review_gated_freeze():
    """
    MGMT-EVO-002: critical IncidentCase + Postmortem evidence creates only a
    proposed EvolutionDecision with incident/postmortem links and no execution.
    """
    pm_id = f"pm-derive-{uuid.uuid4().hex[:8]}"
    inc_id = _seed_incident_and_postmortem(
        pm_id,
        incident_overrides={
            "severity": "critical",
            "deployment_stage": "live",
            "artifact_id": "artifact-live-critical",
            "artifact_version": "v9",
            "runtime_id": "runtime-live-critical",
            "trace_id": "trace-live-critical",
        },
        postmortem_overrides={
            "root_cause": "Live runtime accepted a stale artifact binding.",
        },
    )

    did = uid()
    r = client.post("/api/evolution/proposals/from-incident", json={
        "decision_id": did,
        "incident_id": inc_id,
        "postmortem_id": pm_id,
        "has_active_runtime": True,
    })

    assert r.status_code == 201, r.text
    d = r.json()
    assert d["decision_id"] == did
    assert d["decision_state"] == "proposed"
    assert d["action_type"] == "freeze"
    assert d["risk_level"] == "high"
    assert d["target_type"] == "candidate_artifact"
    assert d["target_id"] == "artifact-live-critical"
    assert d["target_version"] == "v9"
    assert d["target_stage"] == "live"
    assert d["linked_incident_id"] == inc_id
    assert d["linked_postmortem_id"] == pm_id
    assert d["capital_pool_id"] == "pool-seed-001"
    assert d["review_chain"] == []
    assert d["execution_result"] is None
    assert d["cooldown_ends_at"] is None
    assert {ref["ref_id"] for ref in d["evidence_refs"]} == {inc_id, pm_id}
    assert d["threshold_snapshots"][0]["metric_name"] == "severity1_incident_count"
    assert d["metadata"]["task_id"] == "MGMT-EVO-002"
    assert d["metadata"]["source"] == "incident_postmortem"
    assert d["metadata"]["source_trace_id"] == "trace-live-critical"
    assert d["metadata"]["proposal_only"] is True
    assert d["metadata"]["runtime_binding_mutation_allowed"] is False
    assert d["metadata"]["broker_order_allowed"] is False
    assert d["metadata"]["capital_binding_mutation_allowed"] is False

    pm = evo_main.incident_store.get_postmortem(pm_id)
    assert pm is not None
    assert pm.linked_evolution_decision_id == did


def test_propose_from_incident_uses_existing_postmortem_when_not_explicit():
    """When no postmortem_id is supplied, the incident's postmortem is linked if present."""
    pm_id = f"pm-auto-{uuid.uuid4().hex[:8]}"
    inc_id = _seed_incident_and_postmortem(pm_id)

    r = client.post("/api/evolution/proposals/from-incident", json={
        "decision_id": uid(),
        "incident_id": inc_id,
        "action_type": "revalidate",
    })

    assert r.status_code == 201, r.text
    d = r.json()
    assert d["action_type"] == "revalidate"
    assert d["risk_level"] == "low"
    assert d["linked_incident_id"] == inc_id
    assert d["linked_postmortem_id"] == pm_id
    assert d["metadata"]["proposal_only"] is True


def test_propose_from_incident_missing_incident_returns_404():
    r = client.post("/api/evolution/proposals/from-incident", json={
        "decision_id": uid(),
        "incident_id": "inc-does-not-exist",
    })

    assert r.status_code == 404
    assert "incidentcase" in r.json()["detail"].lower()


def test_propose_from_incident_rejects_postmortem_for_different_incident():
    pm_a = f"pm-mismatch-a-{uuid.uuid4().hex[:8]}"
    pm_b = f"pm-mismatch-b-{uuid.uuid4().hex[:8]}"
    inc_a = _seed_incident_and_postmortem(pm_a, incident_id=f"inc-a-{uuid.uuid4().hex[:8]}")
    _seed_incident_and_postmortem(pm_b, incident_id=f"inc-b-{uuid.uuid4().hex[:8]}")

    r = client.post("/api/evolution/proposals/from-incident", json={
        "decision_id": uid(),
        "incident_id": inc_a,
        "postmortem_id": pm_b,
    })

    assert r.status_code == 422
    assert "belongs to incident" in r.json()["detail"]


# ---------------------------------------------------------------------------
# LOOP-AUTO-EVO-002: published postmortem bridge
# ---------------------------------------------------------------------------

def test_propose_from_postmortem_published_creates_review_gated_decision():
    pm_id = f"pm-published-{uuid.uuid4().hex[:8]}"
    inc_id = _seed_incident_and_postmortem(
        pm_id,
        incident_overrides={
            "severity": "high",
            "artifact_id": "artifact-postmortem-bridge",
            "artifact_version": "v3",
            "incident_cluster_id": "cluster-postmortem-bridge",
            "telemetry_event_ids": ["tel-pm-bridge-001"],
            "reconciliation_ids": ["recon-pm-bridge-001"],
        },
        postmortem_overrides={
            "status": "published",
            "published_at": "2026-06-27T15:30:00Z",
            "incident_cluster_id": "cluster-postmortem-bridge",
            "telemetry_event_ids": ["tel-pm-bridge-001"],
            "reconciliation_ids": ["recon-pm-bridge-001"],
            "root_cause": "Postmortem published after a clustered threshold breach.",
        },
    )

    r = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": pm_id, "publish_event_id": "evt-publish-001"},
    )

    assert r.status_code == 201, r.text
    d = r.json()
    assert d["decision_state"] == "proposed"
    assert d["action_type"] == "flag_for_review"
    assert d["target_type"] == "candidate_artifact"
    assert d["target_id"] == "artifact-postmortem-bridge"
    assert d["target_version"] == "v3"
    assert d["linked_incident_id"] == inc_id
    assert d["linked_postmortem_id"] == pm_id
    assert d["review_chain"] == []
    assert d["execution_result"] is None
    assert d["metadata"]["source"] == "postmortem_published_bridge"
    assert d["metadata"]["review_gate_state"] == "awaiting_review"
    assert d["metadata"]["proposal_only"] is True
    assert d["metadata"]["runtime_binding_mutation_allowed"] is False
    assert d["metadata"]["broker_order_allowed"] is False
    assert d["metadata"]["capital_binding_mutation_allowed"] is False
    assert d["metadata"]["bridge_legacy_proposed_action"] == "rollback"
    assert d["metadata"]["rollback_is_followthrough"] is True
    assert d["metadata"]["publish_event_id"] == "evt-publish-001"
    assert {ref["ref_id"] for ref in d["evidence_refs"]} >= {
        pm_id,
        inc_id,
        "tel-pm-bridge-001",
        "recon-pm-bridge-001",
    }

    pm = evo_main.incident_store.get_postmortem(pm_id)
    assert pm is not None
    assert pm.linked_evolution_decision_id == d["decision_id"]


def test_propose_from_postmortem_published_duplicate_event_is_idempotent():
    pm_id = f"pm-dup-{uuid.uuid4().hex[:8]}"
    _seed_incident_and_postmortem(
        pm_id,
        incident_overrides={
            "severity": "medium",
            "artifact_id": "artifact-duplicate-postmortem",
            "incident_cluster_id": "cluster-duplicate-postmortem",
        },
        postmortem_overrides={
            "status": "published",
            "published_at": "2026-06-27T15:30:00Z",
            "incident_cluster_id": "cluster-duplicate-postmortem",
        },
    )

    first = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": pm_id, "publish_event_id": "evt-publish-dup-a"},
    )
    second = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": pm_id, "publish_event_id": "evt-publish-dup-b"},
    )

    assert first.status_code == 201, first.text
    assert second.status_code == 200, second.text
    assert second.json()["decision_id"] == first.json()["decision_id"]
    assert len(evo_main.store.list_all()) == 1


def test_propose_from_postmortem_published_unrelated_decision_not_deduped():
    pm_id = f"pm-unrel-{uuid.uuid4().hex[:8]}"
    _seed_incident_and_postmortem(
        pm_id,
        incident_overrides={
            "severity": "medium",
            "artifact_id": "artifact-unrelated-postmortem",
            "incident_cluster_id": "cluster-unrelated-postmortem",
        },
        postmortem_overrides={
            "status": "published",
            "published_at": "2026-06-27T15:30:00Z",
            "incident_cluster_id": "cluster-unrelated-postmortem",
        },
    )

    # 1. First proposal succeeds
    r1 = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": pm_id, "publish_event_id": "evt-publish-unrel-a"},
    )
    assert r1.status_code == 201, r1.text
    dec_id = r1.json()["decision_id"]

    # 2. Simulate an authorized update that makes the stored record unrelated.
    # A newly constructed object with the same ID is intentionally rejected by
    # the store's blind-overwrite guard, so mutate the versioned snapshot that
    # was actually read from storage.
    unrelated_dec = evo_main.store.get(dec_id)
    unrelated_dec.target_id = "different-artifact"
    unrelated_dec.target_version = "v99"
    unrelated_dec.rationale = "decision no longer belongs to this postmortem"
    unrelated_dec.linked_postmortem_id = "different-pm-id"
    unrelated_dec.linked_incident_id = "different-inc-id"
    evo_main.store.put(unrelated_dec)

    # 3. Requesting it again with the same pm_id should conflict with 409
    r2 = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": pm_id, "publish_event_id": "evt-publish-unrel-b"},
    )
    assert r2.status_code == 409
    assert "already occupied by an unrelated decision" in r2.json()["detail"]


def test_propose_from_postmortem_published_replay_retains_reviewed_state():
    pm_id = f"pm-replay-{uuid.uuid4().hex[:8]}"
    _seed_incident_and_postmortem(
        pm_id,
        incident_overrides={
            "severity": "medium",
            "artifact_id": "artifact-replay-postmortem",
            "incident_cluster_id": "cluster-replay-postmortem",
        },
        postmortem_overrides={
            "status": "published",
            "published_at": "2026-06-27T15:30:00Z",
            "incident_cluster_id": "cluster-replay-postmortem",
        },
    )

    # 1. Propose from published postmortem (201 Created)
    first = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": pm_id},
    )
    assert first.status_code == 201, first.text
    dec_id = first.json()["decision_id"]
    assert first.json()["decision_state"] == "proposed"

    # 2. Mark the proposal as reviewed
    review_resp = advance_to_reviewed(dec_id)
    assert review_resp["decision_state"] == "reviewed"

    # 3. Replay the postmortem published event
    replay_resp = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": pm_id},
    )
    assert replay_resp.status_code == 200, replay_resp.text
    assert replay_resp.json()["decision_id"] == dec_id
    assert replay_resp.json()["decision_state"] == "reviewed", "State was incorrectly reset to proposed!"


def test_propose_from_postmortem_published_is_once_per_target_and_cluster():
    cluster_id = f"cluster-target-{uuid.uuid4().hex[:8]}"
    target_id = f"artifact-target-cluster-{uuid.uuid4().hex[:8]}"
    first_pm = f"pm-cluster-a-{uuid.uuid4().hex[:8]}"
    second_pm = f"pm-cluster-b-{uuid.uuid4().hex[:8]}"
    _seed_incident_and_postmortem(
        first_pm,
        incident_id=f"inc-cluster-a-{uuid.uuid4().hex[:8]}",
        incident_overrides={
            "severity": "high",
            "artifact_id": target_id,
            "incident_cluster_id": cluster_id,
        },
        postmortem_overrides={
            "status": "published",
            "published_at": "2026-06-27T15:30:00Z",
            "incident_cluster_id": cluster_id,
        },
    )
    _seed_incident_and_postmortem(
        second_pm,
        incident_id=f"inc-cluster-b-{uuid.uuid4().hex[:8]}",
        incident_overrides={
            "severity": "high",
            "artifact_id": target_id,
            "incident_cluster_id": cluster_id,
        },
        postmortem_overrides={
            "status": "published",
            "published_at": "2026-06-27T15:35:00Z",
            "incident_cluster_id": cluster_id,
        },
    )

    first = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": first_pm},
    )
    second = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": second_pm},
    )

    assert first.status_code == 201, first.text
    assert second.status_code == 200, second.text
    assert second.json()["decision_id"] == first.json()["decision_id"]
    assert len(evo_main.store.list_all()) == 1
    linked_second = evo_main.incident_store.get_postmortem(second_pm)
    assert linked_second is not None
    assert linked_second.linked_evolution_decision_id == first.json()["decision_id"]


def test_propose_from_postmortem_published_rejects_unpublished_postmortem():
    pm_id = f"pm-unpublished-{uuid.uuid4().hex[:8]}"
    _seed_incident_and_postmortem(pm_id)

    r = client.post(
        "/api/evolution/proposals/from-postmortem-published",
        json={"postmortem_id": pm_id},
    )

    assert r.status_code == 422
    assert "must be published" in r.json()["detail"]


# ---------------------------------------------------------------------------
# EVO-004: Cooldown enforcement — repeated triggers blocked
# ---------------------------------------------------------------------------

def test_cooldown_blocks_new_proposal_after_execute():
    """
    EVO-004 acceptance criterion: cooldown enforcement has tests (repeated trigger rejected).

    After an EvolutionDecision is executed, the target enters cooldown.
    single-active-rule: a new proposal for the same target must be rejected
    while the executed decision is_active() (i.e. within cooldown / observation window).
    """
    target_id = f"strat-cooldown-{uuid.uuid4().hex[:6]}"

    # Step 1: full lifecycle for first decision
    did = uid()
    body = {**LOW_RISK_BODY, "decision_id": did, "target_id": target_id}
    client.post("/api/evolution/proposals", json=body).raise_for_status()
    advance_to_reviewed(did)
    advance_to_approved(did)
    r_exec = advance_to_executed(did)
    assert r_exec["decision_state"] == "executed"
    assert r_exec["cooldown_ends_at"] is not None

    # Step 2: try to propose a second decision on the same target
    # The executed decision has a 3-day cooldown (low-risk retrain), so is_active() is True
    body2 = {**LOW_RISK_BODY, "decision_id": uid(), "target_id": target_id}
    r2 = client.post("/api/evolution/proposals", json=body2)
    assert r2.status_code == 422, (
        f"Expected 422 because first decision is still within cooldown; got {r2.status_code}: {r2.text}"
    )
    assert "single-active-rule" in r2.json()["detail"]


def test_cooldown_blocks_high_risk_freeze_live_repeated_trigger():
    """
    EVO-004: High-risk freeze on live target has a 14-day cooldown.
    A second freeze proposal on the same persona during that window is rejected.
    """
    target_id = f"persona-cooldown-{uuid.uuid4().hex[:6]}"

    did = uid()
    body = {**HIGH_RISK_BODY, "decision_id": did, "target_id": target_id}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-cd",
        "approval_decision_id": "apv-cd-001",
    }).raise_for_status()

    client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-cd",
    }).raise_for_status()

    r_exec = advance_to_executed(did)
    assert r_exec["decision_state"] == "executed"
    assert r_exec["cooldown_ends_at"] is not None

    # Second freeze proposal on the same persona — must be blocked
    body2 = {**HIGH_RISK_BODY, "decision_id": uid(), "target_id": target_id}
    r2 = client.post("/api/evolution/proposals", json=body2)
    assert r2.status_code == 422
    assert "single-active-rule" in r2.json()["detail"]


# ---------------------------------------------------------------------------
# DEVLOOP-EVOLUTION: daily sweep + threshold-trigger fixture
# ---------------------------------------------------------------------------

def test_daily_sweep_threshold_fixture_creates_evolution_decision():
    payload = sweep_fixture()
    ThresholdTelemetryIncidentConsumer(incident_store=evo_main.incident_store).consume(payload)

    r = client.post(
        "/api/evolution/daily-sweep",
        json={"incident_ids": [payload["incident_id"]], "sweep_id": "fixture-sweep"},
    )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scanned_incidents"] == 1
    assert body["created_decisions"] == 1
    assert body["cooldown_blocked"] == 0
    assert body["scheduler_attach"]["worker_module"] == "services.evolution.scheduler_worker"
    item = body["items"][0]
    assert item["status"] == "created"
    assert item["action_type"] == "retrain"

    decision = client.get(f"/api/evolution/proposals/{item['decision_id']}").json()
    assert decision["decision_state"] == "proposed"
    assert decision["linked_incident_id"] == payload["incident_id"]
    assert decision["target_id"] == payload["telemetry_event"]["artifact_id"]
    assert decision["target_stage"] == "paper"
    assert decision["metadata"]["source"] == "evolution_daily_sweep"
    assert decision["metadata"]["proposal_only"] is True
    assert decision["metadata"]["runtime_binding_mutation_allowed"] is False
    assert decision["threshold_snapshots"][0]["metric_name"] == "rolling_drawdown_multiple"
    assert decision["threshold_snapshots"][0]["observed_value"] == 1.42


def test_daily_sweep_respects_cooldown_for_same_target_after_execute():
    first_payload = sweep_fixture()
    ThresholdTelemetryIncidentConsumer(incident_store=evo_main.incident_store).consume(first_payload)

    first = client.post(
        "/api/evolution/daily-sweep",
        json={"incident_ids": [first_payload["incident_id"]], "sweep_id": "cooldown-first"},
    ).json()["items"][0]
    decision_id = first["decision_id"]
    advance_to_reviewed(decision_id, apv_id="apv-daily-sweep-cooldown")
    advance_to_approved(decision_id)
    executed = advance_to_executed(decision_id)
    assert executed["cooldown_ends_at"] is not None

    second_payload = sweep_fixture(
        {
            "incident_id": "inc-evolution-sweep-fixture-002",
            "title": "Paper runtime drawdown threshold breached again",
        }
    )
    second_payload["telemetry_event"]["event_id"] = "tel-evolution-sweep-fixture-002"
    ThresholdTelemetryIncidentConsumer(incident_store=evo_main.incident_store).consume(second_payload)

    r = client.post(
        "/api/evolution/daily-sweep",
        json={"incident_ids": [second_payload["incident_id"]], "sweep_id": "cooldown-second"},
    )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scanned_incidents"] == 1
    assert body["created_decisions"] == 0
    assert body["cooldown_blocked"] == 1
    item = body["items"][0]
    assert item["status"] == "cooldown_blocked"
    assert item["active_decision_id"] == decision_id
    assert "cooldown/observation" in item["reason"]


def test_scheduler_worker_posts_daily_sweep_tick(monkeypatch):
    seen: dict[str, Any] = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"created_decisions": 0, "cooldown_blocked": 0}'

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["timeout"] = timeout
        seen["payload"] = json.loads(request.data.decode("utf-8"))
        return _Response()

    monkeypatch.setattr(scheduler_worker.urllib.request, "urlopen", fake_urlopen)

    result = scheduler_worker.run_tick(
        api_url="http://evolution:8093",
        max_incidents=7,
        timeout_seconds=4.0,
    )

    assert seen["url"] == "http://evolution:8093/api/evolution/daily-sweep"
    assert seen["timeout"] == 4.0
    assert seen["payload"] == {"sweep_id": "scheduled-daily", "max_incidents": 7}
    assert result["created_decisions"] == 0


# ---------------------------------------------------------------------------
# MGMT-EVO-006: Observation window report
# ---------------------------------------------------------------------------

def test_observation_window_report_open_window_contains_evidence_refs():
    """
    MGMT-EVO-006: the service exposes a post-execution observation-window
    report with window state, active blocking, execution refs, and evidence refs.
    """
    from datetime import datetime, timedelta

    did = uid()
    body = {**LOW_RISK_BODY, "decision_id": did, "target_id": f"strat-obs-{did}"}
    client.post("/api/evolution/proposals", json=body).raise_for_status()
    advance_to_reviewed(did)
    advance_to_approved(did)
    executed = advance_to_executed(did)

    obs_start = datetime.fromisoformat(executed["observation_window_started_at"].replace("Z", "+00:00"))
    as_of = (obs_start + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    r = client.get(f"/api/evolution/proposals/{did}/observation-report?as_of={as_of}")

    assert r.status_code == 200, r.text
    report = r.json()
    assert report["decision_id"] == did
    assert report["decision_state"] == "executed"
    assert report["observation_state"] == "open"
    assert report["cooldown_state"] == "open"
    assert report["active_blocking"] is True
    assert report["convergence_status"] == "collecting_observation_evidence"
    assert report["active_until"] == executed["observation_window_ends_at"]
    assert report["seconds_since_observation_start"] == 86400
    assert report["seconds_until_observation_end"] > 0
    # execution_ref_id now cites the downstream record the terminal receipt was
    # read back from, not a locally minted dispatch command id.
    assert report["execution"]["execution_ref_id"] == receipt_body(did)["downstream_ref_id"]
    assert report["followthrough_refs"][0]["ref_type"] == "dispatch_command"
    assert report["threshold_snapshots"][0]["metric_name"] == "sharpe_pct_of_baseline"
    assert "EVOLUTION_COOLDOWN_AND_CONVERGENCE_POLICY.md §5.2-§5.4" in report["policy_refs"]


def test_observation_window_report_after_active_window_allows_next_decision():
    """Once observation and cooldown windows have elapsed, the report marks the target unblocked."""
    from datetime import datetime, timedelta

    did = uid()
    body = {**LOW_RISK_BODY, "decision_id": did, "target_id": f"strat-obs-elapsed-{did}"}
    client.post("/api/evolution/proposals", json=body).raise_for_status()
    advance_to_reviewed(did)
    advance_to_approved(did)
    executed = advance_to_executed(did)

    obs_end = datetime.fromisoformat(executed["observation_window_ends_at"].replace("Z", "+00:00"))
    as_of = (obs_end + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    r = client.get(f"/api/evolution/proposals/{did}/observation-report?as_of={as_of}")

    assert r.status_code == 200, r.text
    report = r.json()
    assert report["observation_state"] == "elapsed"
    assert report["cooldown_state"] == "elapsed"
    assert report["active_blocking"] is False
    assert report["seconds_until_observation_end"] == 0
    assert report["seconds_until_cooldown_end"] == 0
    assert report["convergence_status"] == "eligible_for_next_decision"


def test_observation_window_report_rejected_before_execute():
    """Observation reports are only valid after the EvolutionDecision is executed."""
    d = propose({"target_id": f"strat-obs-pre-{uuid.uuid4().hex[:6]}"})
    r = client.get(f"/api/evolution/proposals/{d['decision_id']}/observation-report")

    assert r.status_code == 422
    assert "executed" in r.json()["detail"].lower()


# ---------------------------------------------------------------------------
# EVO-004: Action-paths routing matrix endpoint
# ---------------------------------------------------------------------------

def test_action_paths_returns_all_four_families():
    """
    GET /api/evolution/action-paths must return entries covering all four
    EVO-004 action families: freeze, rollback, retrain, redeploy.
    """
    r = client.get("/api/evolution/action-paths")
    assert r.status_code == 200
    data = r.json()
    assert data["policy_document"] == "EVOLUTION_REVIEW_AND_THRESHOLDS.md §11.1"
    families = {p["action_family"] for p in data["paths"]}
    assert {"freeze", "rollback", "retrain", "redeploy"}.issubset(families)


def test_action_paths_each_has_owner_and_cooldown():
    """Every action-path entry must expose reviewed_owner, approved_owner, and cooldown_days."""
    r = client.get("/api/evolution/action-paths")
    assert r.status_code == 200
    for entry in r.json()["paths"]:
        assert entry["reviewed_owner"], f"missing reviewed_owner in {entry['path_key']}"
        assert entry["approved_owner"], f"missing approved_owner in {entry['path_key']}"
        assert "cooldown_days" in entry, f"missing cooldown_days in {entry['path_key']}"
        assert entry["execution_plane"], f"missing execution_plane in {entry['path_key']}"


# ---------------------------------------------------------------------------
# EVO-004: Redeploy follow-through endpoint
# ---------------------------------------------------------------------------

def test_redeploy_followthrough_returns_dispatch_command():
    """
    POST /api/evolution/proposals/{id}/redeploy-followthrough must return a
    DispatchCommand within the parent observation window.
    """
    from datetime import datetime, timezone, timedelta

    # Step 1: full lifecycle to executed
    did = uid()
    target_id = f"strat-redeploy-{uuid.uuid4().hex[:6]}"
    body = {**LOW_RISK_BODY, "decision_id": did, "target_id": target_id}
    client.post("/api/evolution/proposals", json=body).raise_for_status()
    advance_to_reviewed(did)
    advance_to_approved(did)
    r_exec = advance_to_executed(did)
    assert r_exec["decision_state"] == "executed"

    obs_start = r_exec["observation_window_started_at"]
    obs_end = r_exec["observation_window_ends_at"]

    # Pick a requested_at inside the observation window
    start_dt = datetime.fromisoformat(obs_start.replace("Z", "+00:00"))
    requested_at = (start_dt + timedelta(days=1)).isoformat().replace("+00:00", "Z")

    # Step 2: request redeploy followthrough
    r = client.post(f"/api/evolution/proposals/{did}/redeploy-followthrough", json={
        "artifact_id": f"artifact-new-{uuid.uuid4().hex[:6]}",
        "artifact_version": "v2",
        "approval_decision_id": "apv-redeploy-001",
        "target_stage": "paper",
        "requested_at": requested_at,
    })
    assert r.status_code == 200, r.text
    cmd = r.json()
    assert cmd["action_type"] == "redeploy_followthrough"
    assert cmd["execution_plane"] == "deployment"
    assert cmd["cooldown_ends_at"] is not None
    assert "reviewed_owner_roles" in cmd["metadata"]
    assert "requires_new_deployment_plan" in cmd["metadata"]


def test_redeploy_followthrough_rejected_before_execute():
    """Redeploy follow-through on a non-executed decision must return 422."""
    did = uid()
    body = {**LOW_RISK_BODY, "decision_id": did, "target_id": f"strat-rd-pre-{did}"}
    client.post("/api/evolution/proposals", json=body).raise_for_status()
    # Still in proposed state — redeploy followthrough must fail

    r = client.post(f"/api/evolution/proposals/{did}/redeploy-followthrough", json={
        "artifact_id": "artifact-early",
        "artifact_version": "v1",
        "approval_decision_id": "apv-early",
        "target_stage": "paper",
    })
    assert r.status_code == 422


def test_rollback_followthrough_endpoint_requires_approved_freeze():
    """
    POST .../rollback-followthrough must return 422 when called on a decision
    that is not yet in approved state.
    """
    did = uid()
    body = {**HIGH_RISK_BODY, "decision_id": did, "target_id": f"persona-rb-{did}"}
    client.post("/api/evolution/proposals", json=body).raise_for_status()
    # Still proposed — rollback followthrough must be rejected
    r = client.post(f"/api/evolution/proposals/{did}/rollback-followthrough", json={
        "execution_receipt": receipt_body(did),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    })
    assert r.status_code == 422


def test_rollback_followthrough_executes_approved_freeze():
    """
    POST .../rollback-followthrough on an approved high-risk freeze decision
    should move it to executed state with a rollback command emitted.
    """
    did = uid()
    target_id = f"persona-rb-live-{uuid.uuid4().hex[:6]}"
    body = {**HIGH_RISK_BODY, "decision_id": did, "target_id": target_id}
    client.post("/api/evolution/proposals", json=body).raise_for_status()

    client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-rb",
        "approval_decision_id": "apv-rb-001",
    }).raise_for_status()

    client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-rb",
    }).raise_for_status()

    r = client.post(f"/api/evolution/proposals/{did}/rollback-followthrough", json={
        "execution_receipt": receipt_body(did),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
        "active_binding_id": "binding-rb-live-001",
        "rollback_action_type": "pause_then_replace",
    })
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["decision_state"] == "executed"
    assert d["cooldown_ends_at"] is not None


def test_redeploy_followthrough_rejected_for_executed_freeze():
    """
    Issue 1 regression: redeploy-followthrough must return 422 when the parent
    decision is a freeze action.  Per EVOLUTION_REVIEW_AND_THRESHOLDS.md §11.1
    only retrain/revalidate/revive/observe follow-through can trigger a redeploy.
    """
    did = uid()
    target_id = f"persona-rd-freeze-{uuid.uuid4().hex[:6]}"
    body = {**HIGH_RISK_BODY, "decision_id": did, "target_id": target_id}
    client.post("/api/evolution/proposals", json=body).raise_for_status()
    client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-rd",
        "approval_decision_id": f"apv-rd-{did}",
    }).raise_for_status()
    client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-rd",
    }).raise_for_status()
    client.post(f"/api/evolution/proposals/{did}/execute", json={
        "execution_receipt": receipt_body(did),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    }).raise_for_status()
    r = client.post(f"/api/evolution/proposals/{did}/redeploy-followthrough", json={
        "artifact_id": f"artifact-freeze-{did}",
        "artifact_version": "v2",
        "approval_decision_id": f"apv-rd2-{did}",
        "target_stage": "paper",
    })
    assert r.status_code == 422
    assert "freeze" in r.json()["detail"].lower()


def test_rollback_followthrough_requires_active_binding_id():
    """
    Issue 2 regression: rollback-followthrough must return 422 when called
    without active_binding_id.  Per ROLLBACK_AND_POSITION_SEMANTICS.md §10
    a rollback path requires a binding identity; freeze decisions without an
    active runtime must use the governance-only path instead.
    """
    did = uid()
    target_id = f"persona-rb-nobind-{uuid.uuid4().hex[:6]}"
    body = {**HIGH_RISK_BODY, "decision_id": did, "target_id": target_id}
    client.post("/api/evolution/proposals", json=body).raise_for_status()
    client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-nb",
        "approval_decision_id": f"apv-nb-{did}",
    }).raise_for_status()
    client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "governance_committee",
        "actor_id": "committee-nb",
    }).raise_for_status()
    r = client.post(f"/api/evolution/proposals/{did}/rollback-followthrough", json={
        "execution_receipt": receipt_body(did),
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    })
    assert r.status_code == 422
    assert "active_binding_id" in r.json()["detail"]


def test_action_paths_keys_match_boundary_for():
    """
    Issue 3 regression: path_key values in GET /api/evolution/action-paths must
    use the same naming convention as boundary_for() in EvolutionController so
    consumers can map boundary endpoint output back to the routing matrix.
    """
    r = client.get("/api/evolution/action-paths")
    assert r.status_code == 200
    keys = {p["path_key"] for p in r.json()["paths"]}
    # Keys that match boundary_for() output
    assert "freeze_non_live" in keys, "freeze_non_live (was freeze_paper_canary) must be present"
    assert "freeze_live_no_active_runtime" in keys, "freeze_live_no_active_runtime (was freeze_live_no_runtime) must be present"
    assert "research_retrain" in keys, "research_retrain (was retrain_revalidate) must be present"
    assert "research_revalidate" in keys, "research_revalidate must be present as a distinct entry"
    # Old mismatched keys must be absent
    assert "freeze_paper_canary" not in keys
    assert "freeze_live_no_runtime" not in keys


# ---------------------------------------------------------------------------
# LOOP-AUTO-EVO-003: sweep-status endpoint and sweep state tracking
# ---------------------------------------------------------------------------

def test_sweep_status_initially_empty():
    """GET /api/evolution/sweep-status returns null timestamps before any sweep."""
    r = client.get("/api/evolution/sweep-status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["last_success_at"] is None
    assert body["last_failure_at"] is None
    assert body["total_sweeps_run"] == 0
    assert body["total_proposals_created"] == 0
    assert body["scheduler_attach"]["worker_module"] == "services.evolution.scheduler_worker"
    assert body["scheduler_attach"]["compose_service"] == "evolution-daily-sweep-scheduler"


def test_sweep_status_updates_after_successful_sweep():
    """After a successful sweep, sweep-status reflects last_success_at and proposal count."""
    payload = sweep_fixture()
    ThresholdTelemetryIncidentConsumer(incident_store=evo_main.incident_store).consume(payload)

    r = client.post(
        "/api/evolution/daily-sweep",
        json={"incident_ids": [payload["incident_id"]], "sweep_id": "status-sweep"},
    )
    assert r.status_code == 200, r.text
    created = r.json()["created_decisions"]

    status = client.get("/api/evolution/sweep-status").json()
    assert status["last_success_at"] is not None
    assert status["last_success_proposal_count"] == created
    assert status["total_sweeps_run"] == 1
    assert status["total_proposals_created"] == created
    assert status["last_failure_at"] is None


def test_sweep_status_accumulates_across_multiple_sweeps():
    """total_proposals_created accumulates across multiple sweep invocations."""
    payload1 = sweep_fixture()
    ThresholdTelemetryIncidentConsumer(incident_store=evo_main.incident_store).consume(payload1)
    client.post(
        "/api/evolution/daily-sweep",
        json={"incident_ids": [payload1["incident_id"]], "sweep_id": "acc-sweep-1"},
    ).raise_for_status()

    payload2 = sweep_fixture({"incident_id": "inc-evolution-acc-002"})
    payload2["telemetry_event"]["event_id"] = "tel-evolution-acc-002"
    payload2["telemetry_event"]["artifact_id"] = "artifact-acc-002"
    ThresholdTelemetryIncidentConsumer(incident_store=evo_main.incident_store).consume(payload2)
    client.post(
        "/api/evolution/daily-sweep",
        json={"incident_ids": [payload2["incident_id"]], "sweep_id": "acc-sweep-2"},
    ).raise_for_status()

    status = client.get("/api/evolution/sweep-status").json()
    assert status["total_sweeps_run"] == 2
    assert status["total_proposals_created"] == 2


def test_health_metrics_include_sweep_fields():
    """The /metrics endpoint exposes sweep_last_success_at and sweep_total_proposals_created."""
    payload = sweep_fixture({"incident_id": "inc-health-metrics-001"})
    payload["telemetry_event"]["event_id"] = "tel-health-metrics-001"
    payload["telemetry_event"]["artifact_id"] = "artifact-health-metrics-001"
    ThresholdTelemetryIncidentConsumer(incident_store=evo_main.incident_store).consume(payload)
    client.post(
        "/api/evolution/daily-sweep",
        json={"incident_ids": [payload["incident_id"]], "sweep_id": "health-metrics-sweep"},
    ).raise_for_status()

    r = client.get("/metrics")
    assert r.status_code == 200, r.text
    metrics = r.json().get("metrics", {})
    assert "sweep_last_success_at" in metrics
    assert metrics["sweep_last_success_at"] is not None
    assert "sweep_total_proposals_created" in metrics
    assert metrics["sweep_total_proposals_created"] >= 1


# ---------------------------------------------------------------------------
# Learn feedback writeback endpoint tests
# ---------------------------------------------------------------------------

def test_learn_feedback_writeback_requires_approved_or_executed():
    """Proposed decision cannot generate learn feedback writeback."""
    d_id = uid()
    r = client.post("/api/evolution/proposals", json=dict(LOW_RISK_BODY, decision_id=d_id))
    assert r.status_code == 201

    fb_resp = client.post(
        f"/api/evolution/proposals/{d_id}/learn-feedback",
        json={"sponsor_persona_id": "persona-a"},
    )
    assert fb_resp.status_code == 422
    assert "requires an approved or executed EvolutionDecision" in fb_resp.json()["detail"]


def test_learn_feedback_writeback_success():
    """Approved or executed decision produces a valid Learn feedback payload."""
    d_id = uid()
    app_id = uid()
    client.post("/api/evolution/proposals", json=dict(LOW_RISK_BODY, decision_id=d_id)).raise_for_status()
    client.post(
        f"/api/evolution/proposals/{d_id}/review",
        json={"actor_role": "reviewer_on_duty", "actor_id": "rev-01", "approval_decision_id": app_id},
    ).raise_for_status()
    client.post(
        f"/api/evolution/proposals/{d_id}/approve",
        json={"actor_role": "reviewer_on_duty", "actor_id": "app-01"},
    ).raise_for_status()

    fb_resp = client.post(
        f"/api/evolution/proposals/{d_id}/learn-feedback",
        json={
            "sponsor_persona_id": "persona-sponsor-01",
            "contributing_persona_ids": ["persona-b", "persona-c"],
            "summary": "Sharpe degraded; retrain requested.",
        },
    )
    assert fb_resp.status_code == 200, fb_resp.text
    data = fb_resp.json()
    assert data["source_event_type"] == "evolution_decision_approved"
    assert data["source_event_id"] == d_id
    assert data["write_authority"] == "evolution-svc"
    assert data["sponsor_persona_id"] == "persona-sponsor-01"
    assert data["contributing_persona_ids"] == ["persona-b", "persona-c"]
    assert data["summary"] == "Sharpe degraded; retrain requested."
    assert any(ref["ref_id"] == d_id for ref in data["evidence_refs"])


@pytest.mark.parametrize("route", ["execute", "rollback-followthrough"])
@pytest.mark.parametrize("invalid", [
    "missing", "wrong_id", "tenant_id", "target_type", "target_id", "risk_level",
    "target_version", "proposal_id", "proposal_content_digest", "changed_proposal",
    "expired", "revoked", "superseded", "conditional", "undecided", "unavailable",
])
def test_execution_rejects_invalid_approval_before_effects(
    monkeypatch, scripted_receipts, route, invalid,
):
    from copy import deepcopy
    from unittest.mock import Mock
    from services.governance.approval_authority import ApprovalInvalid, ApprovalUnavailable
    from services.governance.test_approval_authority import SnapshotApprovalReader

    proposed = propose()
    did = proposed["decision_id"]
    advance_to_reviewed(did)
    advance_to_approved(did)
    decision = evo_main.store.get(did)
    snapshot = approval_gate.configured_approval_reader("evolution").get(
        decision.approval_decision_id
    ).model_dump()
    if invalid == "changed_proposal":
        decision.rationale = "Changed after governance approved the proposal"
        evo_main.store.put(decision)
    elif invalid in {"proposal_id", "proposal_content_digest"}:
        snapshot["metadata"]["subject"][invalid] = "other"
    else:
        changes = {
            "wrong_id": {"decision_id": "other"},
            "expired": {"expires_at": "2000-01-01T00:00:00Z"},
            "revoked": {"revoked_at": "2026-01-02T00:00:00Z"},
            "superseded": {"superseded_by": "other"},
            "conditional": {"conditions": ["must pass review"]},
            "undecided": {"decision_state": "proposed"},
        }
        snapshot.update(changes.get(invalid, {invalid: "other"}))
    reader = SnapshotApprovalReader(snapshot)
    if invalid in {"missing", "unavailable"}:
        error = ApprovalUnavailable if invalid == "unavailable" else ApprovalInvalid
        reader = Mock(get=Mock(side_effect=error("Governance read rejected")))
    monkeypatch.setattr(approval_gate, "configured_approval_reader", lambda domain: reader)
    dispatch = Mock(side_effect=AssertionError("must not dispatch without approval"))
    monkeypatch.setattr(evo_main.controller, "dispatch_approved", dispatch)
    before = deepcopy(evo_main.store.get(did).to_dict())
    response = client.post(f"/api/evolution/proposals/{did}/{route}", json={
        "actor_role": "evolution_controller",  # forged role cannot grant authority
        "actor_id": "forged-controller",
        "active_binding_id": "binding-test",
        "execution_receipt": receipt_body(did),
    })
    assert response.status_code == (503 if invalid == "unavailable" else 403), response.text
    dispatch.assert_not_called()
    assert scripted_receipts.readbacks == []
    assert evo_main.store.get(did).to_dict() == before


@pytest.mark.parametrize("body_role", ["evolution_controller", "operator", "made-up-admin"])
def test_execution_validates_approval_via_real_http_reader(monkeypatch, body_role):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from services.governance.approval_authority import configured_approval_reader

    did = propose()["decision_id"]
    advance_to_reviewed(did, apv_id="approval-http-exact")
    advance_to_approved(did)
    snapshot = approval_gate.configured_approval_reader("evolution").get("approval-http-exact").model_dump()
    reads = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            reads.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(snapshot).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    monkeypatch.setenv("EVOLUTION_GOVERNANCE_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("EVOLUTION_GOVERNANCE_SERVICE_TOKEN", "synthetic-unit-token")
    monkeypatch.delenv("EVOLUTION_GOVERNANCE_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.setattr(approval_gate, "configured_approval_reader", configured_approval_reader)
    try:
        response = client.post(f"/api/evolution/proposals/{did}/execute", json={
            "actor_role": body_role, "actor_id": "caller",
            "execution_receipt": receipt_body(did),
        })
        assert response.status_code == 200, response.text
        assert response.json()["decision_state"] == "executed"
        assert response.json()["review_chain"][-1]["actor_role"] == "evolution_controller"
        assert reads == [("/api/governance/approvals/approval-http-exact", "Bearer synthetic-unit-token")]
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_daily_sweep_reports_existing_for_legacy_linked_id_in_tenant_scope_only():
    from services.evolution.sweep import build_decision_from_incident, run_daily_sweep

    payload = sweep_fixture()
    ThresholdTelemetryIncidentConsumer(incident_store=evo_main.incident_store).consume(payload)
    legacy = build_decision_from_incident(
        evo_main.incident_store.get_incident(payload["incident_id"]),
        sweep_id="legacy",
    )
    legacy.decision_id = "legacy-owner-decision-001"
    evo_main.store.put(legacy)

    result = run_daily_sweep(
        incident_store=evo_main.incident_store,
        decision_store=evo_main.store,
        incident_ids=[payload["incident_id"]],
    )
    assert result.existing_decisions == 1
    assert result.created_decisions == 0
    assert result.items[0].decision_id == "legacy-owner-decision-001"

    other_tenant = run_daily_sweep(
        incident_store=evo_main.incident_store,
        decision_store=evo_main.store,
        incident_ids=[payload["incident_id"]],
        tenant_id="other-tenant",
    )
    assert other_tenant.existing_decisions == 0


def test_daily_sweep_from_reconciliation_drift_drawdown_incident_derives_retrain_at_125x_and_freeze_at_150x():
    """AC4 & AC7: DriftReport built from RuntimeTelemetryEmitter + RuntimeSummaryProjectionStore
    feeds build_incident_from_drift_report and Evolution daily sweep:
    - [1.25x, 1.5x) medium drift incident derives RETRAIN at LOW risk
    - >= 1.5x critical drift incident keeps the existing FREEZE path
    """
    from services.execution.lean_runtime.paper_runtime import (
        RuntimeIdentity,
        RuntimeTelemetryEmitter,
    )
    from services.incidents.consumer import build_incident_from_drift_report
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

    def _make_emitter(runtime_id: str, binding_id: str, plan_id: str, pool_id: str, pcb_id: str, artifact_id: str, trace_id: str):
        identity = RuntimeIdentity.from_env(
            {
                "PANTHEON_RUNTIME_ROLE": "paper",
                "PANTHEON_RUNTIME_MODE": "paper",
                "PANTHEON_RUNTIME_ID": runtime_id,
                "PANTHEON_WORKSPACE_REF": f"workspace-{runtime_id}",
                "PANTHEON_AUTH_PROFILE_REF": f"auth-{runtime_id}",
                "PANTHEON_PERSONA_ID": f"persona-{runtime_id}",
                "PANTHEON_SESSION_ID": f"session-{runtime_id}",
                "PANTHEON_TRACE_ID": trace_id,
                "PANTHEON_REQUEST_ID": f"req-{runtime_id}",
            }
        )

        class _Resolver:
            def resolve(self):
                return {
                    "binding_id": binding_id,
                    "runtime_id": runtime_id,
                    "plan_id": plan_id,
                    "capital_pool_id": pool_id,
                    "persona_capital_binding_id": pcb_id,
                    "artifact_id": artifact_id,
                    "artifact_version": "1.0.0",
                    "deployment_stage": "paper",
                    "deployment_mode": "paper",
                    "effective_at": "2026-11-02T00:00:00Z",
                }

        return RuntimeTelemetryEmitter(identity, _Resolver())

    # 1. 1.25x / 1.3x medium drawdown incident -> RETRAIN at LOW risk
    emitter_medium = _make_emitter(
        "runtime-evo-dd-med-001",
        "binding-evo-dd-med-001",
        "plan-evo-dd-med-001",
        "pool-evo-dd-med-001",
        "pcb-evo-dd-med-001",
        "artifact-tw-session-momentum-v1",
        "trace-evo-dd-med-001",
    )
    store_medium = RuntimeSummaryProjectionStore(path=None)
    store_medium.project_event(
        emitter_medium.build_event(
            "heartbeat",
            {"queue_lag_ms": 2.0, "delivery_lag_ms": 4.0},
            created_at="2026-11-02T09:00:00Z",
        )
    )
    dd_med_evt = emitter_medium.build_event(
        "drawdown_snapshot",
        {"drawdown": 0.052, "drawdown_as_of": "2026-11-02T09:01:00Z"},
        created_at="2026-11-02T09:01:00Z",
    )
    summary_med = store_medium.project_event(dd_med_evt)
    assert summary_med["drawdown_event_id"] == dd_med_evt["event_id"]

    drift_report_med = {
        "drift_report_id": "drift-dd-med-001",
        "recon_run_id": "recon-dd-med-001",
        "incident_cluster_id": "drift:drawdown",
        "drift_type": "pnl",
        "status": "open",
        "severity": "medium",
        "scope_ref": summary_med["binding_id"],
        "binding_id": summary_med["binding_id"],
        "runtime_id": summary_med["runtime_id"],
        "deployment_stage": summary_med["deployment_stage"],
        "deployment_plan_id": summary_med["plan_id"],
        "capital_pool_id": summary_med["capital_pool_id"],
        "persona_capital_binding_id": summary_med["persona_capital_binding_id"],
        "artifact_id": summary_med["artifact_id"],
        "artifact_version": summary_med["artifact_version"],
        "trace_id": dd_med_evt["trace_id"],
        "telemetry_event_ids": [summary_med["drawdown_event_id"]],
        "threshold_metric": "rolling_drawdown_multiple",
        "observed": 1.3,
        "comparator": "gt",
        "threshold_value": 1.25,
        "threshold_window": "paper-daily-sweep",
        "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md#7.1;services/evolution/config/threshold_sweep_thresholds.json",
        "metrics": {
            "worst_metric": "drawdown",
            "breached_metric_ids": ["drawdown"],
            "threshold_metric": "rolling_drawdown_multiple",
            "observed": 1.3,
            "comparator": "gt",
            "threshold_value": 1.25,
            "threshold_window": "paper-daily-sweep",
            "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md#7.1;services/evolution/config/threshold_sweep_thresholds.json",
        },
        "evidence_refs": [
            f"telemetry_event:{summary_med['drawdown_event_id']}",
            "drift_report:drift-dd-med-001",
            "reconciliation_record:recon-dd-med-001",
        ],
        "generated_at": "2026-11-02T09:02:00Z",
    }
    incident_med = build_incident_from_drift_report(drift_report_med)
    evo_main.incident_store.create_incident(incident_med)

    # 2. 1.6x critical drawdown incident -> FREEZE path
    emitter_crit = _make_emitter(
        "runtime-evo-dd-crit-001",
        "binding-evo-dd-crit-001",
        "plan-evo-dd-crit-001",
        "pool-evo-dd-crit-001",
        "pcb-evo-dd-crit-001",
        "artifact-us-intraday-reversion-v1",
        "trace-evo-dd-crit-001",
    )
    store_crit = RuntimeSummaryProjectionStore(path=None)
    dd_crit_evt = emitter_crit.build_event(
        "drawdown_snapshot",
        {"drawdown": 0.08, "drawdown_as_of": "2026-11-02T09:03:00Z"},
        created_at="2026-11-02T09:03:00Z",
    )
    summary_crit = store_crit.project_event(dd_crit_evt)
    assert summary_crit["drawdown_event_id"] == dd_crit_evt["event_id"]

    drift_report_crit = {
        "drift_report_id": "drift-dd-crit-001",
        "recon_run_id": "recon-dd-crit-001",
        "incident_cluster_id": "drift:drawdown",
        "drift_type": "pnl",
        "status": "open",
        "severity": "critical",
        "scope_ref": summary_crit["binding_id"],
        "binding_id": summary_crit["binding_id"],
        "runtime_id": summary_crit["runtime_id"],
        "deployment_stage": summary_crit["deployment_stage"],
        "deployment_plan_id": summary_crit["plan_id"],
        "capital_pool_id": summary_crit["capital_pool_id"],
        "persona_capital_binding_id": summary_crit["persona_capital_binding_id"],
        "artifact_id": summary_crit["artifact_id"],
        "artifact_version": summary_crit["artifact_version"],
        "trace_id": dd_crit_evt["trace_id"],
        "telemetry_event_ids": [summary_crit["drawdown_event_id"]],
        "threshold_metric": "rolling_drawdown_multiple",
        "observed": 1.6,
        "comparator": "gt",
        "threshold_value": 1.25,
        "threshold_window": "paper-daily-sweep",
        "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md#7.1;services/evolution/config/threshold_sweep_thresholds.json",
        "metrics": {
            "worst_metric": "drawdown",
            "breached_metric_ids": ["drawdown"],
            "threshold_metric": "rolling_drawdown_multiple",
            "observed": 1.6,
            "comparator": "gt",
            "threshold_value": 1.25,
            "threshold_window": "paper-daily-sweep",
            "policy_source": "EVOLUTION_REVIEW_AND_THRESHOLDS.md#7.1;services/evolution/config/threshold_sweep_thresholds.json",
        },
        "evidence_refs": [
            f"telemetry_event:{summary_crit['drawdown_event_id']}",
            "drift_report:drift-dd-crit-001",
            "reconciliation_record:recon-dd-crit-001",
        ],
        "generated_at": "2026-11-02T09:04:00Z",
    }
    incident_crit = build_incident_from_drift_report(drift_report_crit)
    evo_main.incident_store.create_incident(incident_crit)

    r = client.post(
        "/api/evolution/daily-sweep",
        json={"incident_ids": [incident_med.incident_id, incident_crit.incident_id]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created_decisions"] == 2
    by_inc = {item["incident_id"]: item for item in body["items"]}

    med_item = by_inc[incident_med.incident_id]
    assert med_item["status"] == "created"
    assert med_item["action_type"] == "retrain"
    med_decision = evo_main.store.get(med_item["decision_id"])
    assert str(getattr(med_decision.action_type, "value", med_decision.action_type)) == "retrain"
    assert str(getattr(med_decision.risk_level, "value", med_decision.risk_level)) == "low"
    assert med_decision.threshold_snapshots[0].metric_name == "rolling_drawdown_multiple"

    crit_item = by_inc[incident_crit.incident_id]
    assert crit_item["action_type"] == "freeze"
    crit_decision = evo_main.store.get(crit_item["decision_id"])
    assert str(getattr(crit_decision.action_type, "value", crit_decision.action_type)) == "freeze"
    assert crit_decision.threshold_snapshots[0].metric_name == "severity1_incident_count"


# ---------------------------------------------------------------------------
# EVOLUTION-TELEMETRY-AUTH-WIRING-20261018: GET /api/evolution/input-coverage
# against real strict Flask Telemetry HTTP authority boundary
# ---------------------------------------------------------------------------


@pytest.fixture
def strict_telemetry_coverage_server(monkeypatch):
    """Host the real Flask services.telemetry.main.app under strict auth over HTTP."""
    import asyncio
    import threading
    from wsgiref.simple_server import WSGIRequestHandler, make_server

    import services.telemetry.main as telemetry_main
    from services.runtime_auth_inbound import AuthContext
    from services.telemetry.ingest_svc import TelemetryIngestService
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

    monkeypatch.setenv("PANTHEON_TELEMETRY_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "telemetry-strict-service-token")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TENANTS", "tenant-dev,tenant-alpha")
    monkeypatch.delenv("TELEMETRY_DB_DSN", raising=False)

    def _pinned_server_service_context(authorization: str):
        if not authorization.startswith("Bearer "):
            return None
        presented = authorization.split(None, 1)[1].strip()
        if presented != "telemetry-strict-service-token":
            return None
        return AuthContext(
            actor_id="telemetry-service",
            roles=frozenset({"service"}),
            claims={"allowed_tenants": ["tenant-dev", "tenant-alpha"]},
            token_kind="service",
        )

    monkeypatch.setattr("services.telemetry.auth._service_context", _pinned_server_service_context)

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(
        target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()),
        daemon=True,
    )
    loop_thread.start()

    summary_store = RuntimeSummaryProjectionStore(
        path=None,
        heartbeat_stale_after_seconds=10_000_000_000,
    )
    ingest_svc = TelemetryIngestService(runtime_summary_store=summary_store)
    asyncio.run_coroutine_threadsafe(ingest_svc.start(), loop).result(timeout=5)

    old_loop = telemetry_main._loop
    old_svc = telemetry_main._svc
    telemetry_main._loop = loop
    telemetry_main._svc = ingest_svc

    requests_seen: list[dict] = []

    def _recording_app(environ, start_response):
        requests_seen.append(
            {
                "method": environ.get("REQUEST_METHOD"),
                "path": environ.get("PATH_INFO"),
                "authorization": environ.get("HTTP_AUTHORIZATION"),
                "tenant_id": environ.get("HTTP_X_TENANT_ID"),
            }
        )
        return telemetry_main.app(environ, start_response)

    class _QuietHandler(WSGIRequestHandler):
        def log_message(self, *args):
            pass

    server = make_server("127.0.0.1", 0, _recording_app, handler_class=_QuietHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        yield {
            "url": f"http://127.0.0.1:{server.server_port}",
            "summary_store": summary_store,
            "requests": requests_seen,
        }
    finally:
        server.shutdown()
        server_thread.join(timeout=5)
        server.server_close()
        asyncio.run_coroutine_threadsafe(ingest_svc.stop(graceful=True), loop).result(timeout=5)
        telemetry_main._loop = old_loop
        telemetry_main._svc = old_svc
        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)


def test_input_coverage_api_preserves_authenticated_request_tenant_over_strict_telemetry_http(
    monkeypatch, strict_telemetry_coverage_server
):
    """GET /api/evolution/input-coverage forwards PANTHEON_TELEMETRY_SERVICE_TOKEN
    and the actual authenticated request tenant (not the process default or the
    Evolution inbound token) to strict Telemetry GET /api/telemetry/runtime-summaries."""
    observed_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    summary_store = strict_telemetry_coverage_server["summary_store"]
    identity = {
        "tenant_id": "tenant-alpha",
        "runtime_id": "runtime-cov-alpha",
        "binding_id": "rb-cov-alpha",
        "deployment_stage": "paper",
        "capital_pool_id": "pool-cov-alpha",
        "artifact_id": "artifact-tw-session-momentum-v1",
        "artifact_version": "1.0.0",
        "plan_id": "plan-cov-alpha",
        "persona_capital_binding_id": "pcb-cov-alpha",
    }
    summary_store.project_event(
        {
            **identity,
            "event_id": "evt-cov-alpha-hb",
            "event_type": "heartbeat",
            "created_at": observed_iso,
            "metadata": {"connectivity_status": "connected"},
            "metrics": {"heartbeat": 1},
        }
    )
    summary_store.project_event(
        {
            **identity,
            "event_id": "evt-cov-alpha-dd",
            "event_type": "drawdown_snapshot",
            "created_at": observed_iso,
            "metrics": {"drawdown_pct": 0.02},
        }
    )

    monkeypatch.setattr(evo_main, "TELEMETRY_API_URL", strict_telemetry_coverage_server["url"])
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "token")
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "evolution-inbound-only-token")
    monkeypatch.setenv("EVOLUTION_AUTH_ALLOWED_TENANTS", "tenant-dev,tenant-alpha")
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "tenant-dev")
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-dev")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "telemetry-strict-service-token")

    response = client.get(
        "/api/evolution/input-coverage",
        headers={
            "Authorization": "Bearer evolution-inbound-only-token",
            "X-Tenant-Id": "tenant-alpha",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["coverage_complete"] is True
    assert payload["monitored_artifacts"] == 1
    assert payload["complete_artifacts"] == 1
    assert payload["incomplete_artifacts"] == 0
    assert strict_telemetry_coverage_server["requests"] == [
        {
            "method": "GET",
            "path": "/api/telemetry/runtime-summaries",
            "authorization": "Bearer telemetry-strict-service-token",
            "tenant_id": "tenant-alpha",
        }
    ]


def test_input_coverage_api_fails_closed_503_on_strict_telemetry_auth_and_tenant_errors(
    monkeypatch, strict_telemetry_coverage_server
):
    """GET /api/evolution/input-coverage returns 503 (never 200 or empty complete
    coverage) when local Telemetry credentials or request tenant are missing, or
    when strict Telemetry rejects omitted/invalid bearer (401) or missing/foreign
    tenant (400/403)."""
    import urllib.request

    monkeypatch.setattr(evo_main, "TELEMETRY_API_URL", strict_telemetry_coverage_server["url"])
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "token")
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "evolution-inbound-only-token")
    monkeypatch.setenv(
        "EVOLUTION_AUTH_ALLOWED_TENANTS",
        "tenant-dev,tenant-alpha,tenant-foreign",
    )
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "tenant-dev")
    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-dev")
    auth_headers = {
        "Authorization": "Bearer evolution-inbound-only-token",
        "X-Tenant-Id": "tenant-dev",
    }

    # 1. Missing local PANTHEON_TELEMETRY_SERVICE_TOKEN -> fails closed without HTTP request.
    monkeypatch.delenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", raising=False)
    strict_telemetry_coverage_server["requests"].clear()
    missing_token = client.get("/api/evolution/input-coverage", headers=auth_headers)
    assert missing_token.status_code == 503
    assert "telemetry runtime summaries are unavailable" in missing_token.json()["detail"]
    assert strict_telemetry_coverage_server["requests"] == []

    # 2. Missing request tenant in disabled mode does not substitute process default.
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "disabled")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "telemetry-strict-service-token")
    strict_telemetry_coverage_server["requests"].clear()
    missing_req_tenant = client.get("/api/evolution/input-coverage")
    assert missing_req_tenant.status_code == 503
    assert "telemetry runtime summaries are unavailable" in missing_req_tenant.json()["detail"]
    assert strict_telemetry_coverage_server["requests"] == []

    # 3. Invalid Telemetry service token (or Evolution inbound token reuse) -> Telemetry 401 -> 503.
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "token")
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "evolution-inbound-only-token")
    strict_telemetry_coverage_server["requests"].clear()
    invalid_token = client.get("/api/evolution/input-coverage", headers=auth_headers)
    assert invalid_token.status_code == 503
    assert "HTTP Error 401: UNAUTHORIZED" in invalid_token.json()["detail"]
    assert len(strict_telemetry_coverage_server["requests"]) == 1

    # 4. Foreign tenant not authorized in PANTHEON_TELEMETRY_SERVICE_TENANTS -> Telemetry 403 -> 503.
    monkeypatch.setenv("PANTHEON_TELEMETRY_SERVICE_TOKEN", "telemetry-strict-service-token")
    strict_telemetry_coverage_server["requests"].clear()
    foreign_tenant = client.get(
        "/api/evolution/input-coverage",
        headers={
            "Authorization": "Bearer evolution-inbound-only-token",
            "X-Tenant-Id": "tenant-foreign",
        },
    )
    assert foreign_tenant.status_code == 503
    assert "HTTP Error 403: FORBIDDEN" in foreign_tenant.json()["detail"]
    assert strict_telemetry_coverage_server["requests"] == [
        {
            "method": "GET",
            "path": "/api/telemetry/runtime-summaries",
            "authorization": "Bearer telemetry-strict-service-token",
            "tenant_id": "tenant-foreign",
        }
    ]

    # 5. Pre-fix bare request (omitted bearer -> 401; omitted X-Tenant-Id -> 400) -> 503.
    real_urlopen = urllib.request.urlopen

    def _strip_auth(req, *args, **kwargs):
        req.headers.pop("Authorization", None)
        req.unredirected_hdrs.pop("Authorization", None)
        return real_urlopen(req, *args, **kwargs)

    monkeypatch.setattr("services.evolution.threshold_sweep_worker.urllib.request.urlopen", _strip_auth)
    omitted_bearer = client.get("/api/evolution/input-coverage", headers=auth_headers)
    assert omitted_bearer.status_code == 503
    assert "HTTP Error 401: UNAUTHORIZED" in omitted_bearer.json()["detail"]

    def _strip_tenant(req, *args, **kwargs):
        req.headers.pop("X-tenant-id", None)
        req.headers.pop("X-Tenant-Id", None)
        return real_urlopen(req, *args, **kwargs)

    monkeypatch.setattr("services.evolution.threshold_sweep_worker.urllib.request.urlopen", _strip_tenant)
    omitted_tenant = client.get("/api/evolution/input-coverage", headers=auth_headers)
    assert omitted_tenant.status_code == 503
    assert "HTTP Error 400: BAD REQUEST" in omitted_tenant.json()["detail"]



# ---------------------------------------------------------------------------
# Governance paper-freeze owner receipt (manual receipt path)
# ---------------------------------------------------------------------------

class _FreezeOwner:
    """In-memory stand-in for GET /api/governance/freeze-orders/{id}."""

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.reads: list[str] = []

    def __call__(self, method, url, *, payload=None, timeout):
        import urllib.error

        assert method == "GET"
        ref = url.rsplit("/", 1)[-1]
        self.reads.append(ref)
        if ref not in self.orders:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return 200, dict(self.orders[ref])


def _approved_freeze_decision() -> dict:
    did = uid()
    created = client.post("/api/evolution/proposals", json={
        "decision_id": did,
        "tenant_id": "pantheon-default",
        "target_type": "candidate_artifact",
        "target_id": f"artifact-{did}",
        "target_version": "1.0.0",
        "action_type": "freeze",
        "target_stage": "paper",
        "rationale": "Severity-2 incident recurrence on this artifact.",
        "created_by_id": "evolution-controller-01",
        "linked_incident_id": f"inc-{did}",
    })
    assert created.status_code == 201, created.text
    reviewed = client.post(f"/api/evolution/proposals/{did}/review", json={
        "actor_role": "risk_owner", "actor_id": "risk-01",
        "approval_decision_id": f"approval-{did}", "tenant_id": "pantheon-default",
    })
    assert reviewed.status_code == 200, reviewed.text
    approved = client.post(f"/api/evolution/proposals/{did}/approve", json={
        "actor_role": "risk_owner", "actor_id": "risk-01", "tenant_id": "pantheon-default",
    })
    assert approved.status_code == 200, approved.text
    return created.json()


def _owner_order(decision_id: str, **overrides) -> dict:
    stored = evo_main.store.get(decision_id)
    binding = evo_main._receipt_binding(stored)
    order = {
        "freeze_order_id": f"freeze-{decision_id}",
        "status": "active",
        "scope": "artifact",
        "tenant_id": stored.tenant_id,
        "evolution_decision_id": decision_id,
        **binding,
    }
    order.update(overrides)
    return order


@pytest.fixture
def freeze_owner():
    from services.evolution.dispatch_receipts import GovernanceFreezeOrderAdapter

    owner = _FreezeOwner()
    evo_main.receipt_registry["governance"] = GovernanceFreezeOrderAdapter(
        api_url="http://governance.test", http_json=owner
    )
    return owner


def _execute_freeze(decision_id: str, ref: str | None = None, kind: str = "governance_freeze_order"):
    return client.post(f"/api/evolution/proposals/{decision_id}/execute", json={
        "execution_receipt": {
            "downstream_kind": kind,
            "downstream_ref_id": ref or f"freeze-{decision_id}",
        },
        "actor_role": "evolution_controller",
        "actor_id": "evo-ctrl",
    })


def test_unconfigured_governance_freeze_receipt_stays_unsupported():
    from services.evolution.dispatch_receipts import build_adapter_registry

    evo_main.receipt_registry.update(build_adapter_registry(research_api_url="http://r.test"))
    did = _approved_freeze_decision()["decision_id"]
    r = _execute_freeze(did)
    assert r.status_code == 422, r.text
    assert "governance owner" in r.json()["detail"]
    assert evo_main.store.get(did).decision_state == "approved"


def test_active_owner_freeze_order_executes_and_starts_cooldown(freeze_owner):
    did = _approved_freeze_decision()["decision_id"]
    freeze_owner.orders[f"freeze-{did}"] = _owner_order(did)
    r = _execute_freeze(did)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision_state"] == "executed"
    assert body["cooldown_ends_at"] and body["observation_window_ends_at"]
    assert freeze_owner.reads == [f"freeze-{did}"]
    # Durable readback: reloaded from the store, still executed with cooldown.
    reloaded = evo_main.store.get(did)
    assert reloaded.decision_state == "executed"
    assert reloaded.cooldown_ends_at == body["cooldown_ends_at"]
    # Fresh durable store instance (no cached state) reads the same terminal state.
    fresh = evo_main.EvolutionDecisionStore(
        storage_path=os.path.join(evo_main.EVOLUTION_DATA_DIR, "decisions.json"),
        backend=evo_main.EVOLUTION_STORE_BACKEND,
        dsn=evo_main.EVOLUTION_STORE_DSN,
    )
    durable = fresh.get(did)
    assert durable.decision_state == "executed"
    assert durable.cooldown_ends_at == body["cooldown_ends_at"]
    # No duplicate effect on replay.
    assert _execute_freeze(did).status_code == 422
    assert evo_main.store.get(did).cooldown_ends_at == body["cooldown_ends_at"]


@pytest.mark.parametrize("override", [
    {"tenant_id": "other-tenant"},
    {"target_id": "artifact-someone-else"},
    {"target_version": "9.9.9"},
    {"proposal_content_digest": "sha256:forged"},
    {"approval_decision_id": "apv-forged"},
    {"evolution_decision_id": "evo-other"},
    {"freeze_order_id": "freeze-forged"},
    {"status": "released"},
    {"status": "canceled"},
    {"status": "requested"},
    {"status": "bogus"},
    {"scope": "unrelated_scope"},
    {"scope": "persona"},
    {"scope": None},
    {"scope": ""},
])
def test_freeze_receipt_rejects_unbound_or_nonterminal_orders(freeze_owner, override):
    did = _approved_freeze_decision()["decision_id"]
    freeze_owner.orders[f"freeze-{did}"] = _owner_order(did, **override)
    r = _execute_freeze(did)
    assert r.status_code == 422, r.text
    stored = evo_main.store.get(did)
    assert stored.decision_state == "approved"
    assert not stored.cooldown_ends_at


def test_freeze_receipt_missing_order_and_wrong_kind_are_refused(freeze_owner):
    did = _approved_freeze_decision()["decision_id"]
    assert _execute_freeze(did).status_code == 422
    freeze_owner.orders[f"freeze-{did}"] = _owner_order(did)
    assert _execute_freeze(did, kind="test_downstream_record").status_code == 422
    assert evo_main.store.get(did).decision_state == "approved"


def test_rejected_owner_freeze_order_is_visible_failure_not_executed(freeze_owner):
    did = _approved_freeze_decision()["decision_id"]
    freeze_owner.orders[f"freeze-{did}"] = _owner_order(did, status="rejected")
    r = _execute_freeze(did)
    stored = evo_main.store.get(did)
    assert stored.decision_state != "executed"
    assert not stored.cooldown_ends_at
    assert r.status_code >= 400 or r.json()["decision_state"] != "executed"


def test_governance_manual_receipt_is_not_advertised_as_auto_dispatch(freeze_owner):
    from services.evolution.dispatch_receipts import supported_planes

    assert "governance" not in supported_planes(evo_main.receipt_registry)
    result = evo_main.receipt_registry["governance"].submit({"decision_id": "x"})
    assert result.outcome == "unsupported"


@pytest.mark.parametrize("field,value", [
    ("action_type", "reduce_budget"),
    ("action_type", "rollback"),
    ("target_stage", "live"),
    ("target_stage", "canary"),
    ("target_type", "persona"),
])
def test_freeze_adapter_rejects_other_action_type_or_stage(freeze_owner, field, value):
    from services.evolution.dispatch_receipts import GovernanceFreezeOrderAdapter

    did = _approved_freeze_decision()["decision_id"]
    freeze_owner.orders[f"freeze-{did}"] = _owner_order(did)
    binding = {
        **evo_main._receipt_binding(evo_main.store.get(did)),
        "tenant_id": "pantheon-default",
        "decision_id": did,
        field: value,
    }
    adapter = GovernanceFreezeOrderAdapter(api_url="http://governance.test", http_json=freeze_owner)
    receipt = adapter.read_receipt(f"freeze-{did}", expected_intent=binding)
    assert receipt.outcome == "unsupported"
    assert not receipt.is_terminal
    # Control: the genuine paper freeze binding succeeds.
    binding.update(action_type="freeze", target_type="candidate_artifact", target_stage="paper")
    assert adapter.read_receipt(f"freeze-{did}", expected_intent=binding).outcome == "succeeded"


# ---------------------------------------------------------------------------
# Owner-side filing of the Governance evolution_execute request (EVOLUTION-BFF-FREEZE-EXEC-20261105)
# ---------------------------------------------------------------------------

import io
import urllib.error
import urllib.request

_EA_TENANT = "tenant-exec-approval"


@pytest.fixture
def _exec_approval_env(tmp_path, monkeypatch):
    from services.evolution.program_service import ProgramApprovalVerifier, ProgramService
    from services.evolution.program_store import build_program_store

    monkeypatch.setattr(evo_main, "store", evo_main.EvolutionDecisionStore(storage_path=str(tmp_path / "d.json")))
    p_store = build_program_store(tmp_path / "programs.json")
    monkeypatch.setattr(evo_main, "program_store", p_store)
    monkeypatch.setattr(
        evo_main,
        "program_service",
        ProgramService(
            p_store,
            approval_verifier=ProgramApprovalVerifier(evo_main._program_approval_reader),
            decisions=evo_main._EvolutionDecisionGateway(),
        ),
    )
    monkeypatch.setenv("EVOLUTION_GOVERNANCE_BASE_URL", "http://governance.test")


def _propose_ea(decision_id: str, *, stage: str = "paper", target_type: str = "candidate_artifact") -> dict:
    created = client.post("/api/evolution/proposals", json={
        "decision_id": decision_id, "tenant_id": _EA_TENANT, "target_type": target_type,
        "target_id": f"artifact-{decision_id}", "target_version": "v1", "action_type": "freeze",
        "target_stage": stage, "rationale": "drift incident",
        "created_by_id": "evolution-controller", "linked_incident_id": f"inc-{decision_id}"})
    assert created.status_code == 201, created.text
    return created.json()


class _EaOk:
    status = 201

    def __init__(self, payload: bytes = b"{}"):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._payload


def test_body_binds_the_exact_decision_and_digest_under_the_propose_only_principal(_exec_approval_env):
    _propose_ea("evo-ea-1")
    data = evo_main.store.get("evo-ea-1").to_dict()
    digest = approval_gate.immutable_decision_fingerprint(data)
    body = approval_gate.build_execution_approval_body(
        data, content_digest=digest, now=datetime(2026, 11, 5, tzinfo=timezone.utc), ttl_hours=1)
    assert body["target_type"] == "evolution_execute" and body["target_id"] == "evo-ea-1"
    assert body["owner_user_id"] == approval_gate.EXECUTE_PROPOSER_ID and body["tenant_id"] == _EA_TENANT
    assert body["subject"] == {"proposal_id": "evo-ea-1", "proposal_content_digest": digest}
    assert body["decision_id"] == approval_gate.execution_approval_id("evo-ea-1", digest)
    assert body["expires_at"] == "2026-11-05T01:00:00Z"


def test_filing_posts_with_the_proposer_credential_and_reuses_on_conflict(_exec_approval_env, monkeypatch):
    _propose_ea("evo-ea-2")
    data = evo_main.store.get("evo-ea-2").to_dict()
    digest = approval_gate.immutable_decision_fingerprint(data)
    expected_id = approval_gate.execution_approval_id("evo-ea-2", digest)
    calls = []

    def urlopen(req, timeout=0):
        calls.append(req)
        if len(calls) == 1:
            return _EaOk(
                json.dumps(
                    {
                        "decision_id": expected_id,
                        "decision_state": "proposed",
                        "decision": None,
                        "expires_at": "2026-11-06T00:00:00Z",
                    }
                ).encode("utf-8")
            )
        if len(calls) == 2:
            raise urllib.error.HTTPError(req.full_url, 409, "exists", {}, io.BytesIO(b"{}"))
        if len(calls) == 3:
            return _EaOk(
                json.dumps(
                    {
                        "decision_id": expected_id,
                        "decision_state": "decided",
                        "decision": "rejected",
                        "expires_at": "2026-11-06T00:00:00Z",
                    }
                ).encode("utf-8")
            )
        raise AssertionError(f"unexpected HTTP call: {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    first = approval_gate.file_execution_approval_request(data, content_digest=digest, token_provider=lambda: "tok")
    again = approval_gate.file_execution_approval_request(data, content_digest=digest, token_provider=lambda: "tok")
    assert first["approval_id"] == again["approval_id"] == expected_id
    assert first["created"] is True and again["created"] is False
    assert first["decision_state"] == "proposed" and first["decision"] is None
    assert again["decision_state"] == "decided" and again["decision"] == "rejected"
    assert again["expires_at"] == "2026-11-06T00:00:00Z"
    request = calls[0]
    assert request.full_url == "http://governance.test/api/governance/approvals"
    assert request.get_header("Authorization") == "Bearer tok"
    assert request.get_header("Idempotency-key").startswith(first["approval_id"])
    assert json.loads(request.data)["subject"]["proposal_content_digest"] == digest
    readback_req = calls[2]
    assert readback_req.get_method() == "GET"
    assert readback_req.full_url == f"http://governance.test/api/governance/approvals/{expected_id}"
    assert readback_req.get_header("Authorization") == "Bearer tok"


@pytest.mark.parametrize("code,status", [(503, 503), (403, 502)])
def test_governance_refusal_maps_to_an_owner_error(_exec_approval_env, monkeypatch, code, status):
    _propose_ea("evo-ea-3")
    data = evo_main.store.get("evo-ea-3").to_dict()

    def urlopen(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, code, "no", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(approval_gate.ExecutionApprovalRequestError) as exc:
        approval_gate.file_execution_approval_request(data, content_digest="d" * 64, token_provider=lambda: "tok")
    assert exc.value.status == status


def test_missing_proposer_principal_fails_closed_without_http(_exec_approval_env, monkeypatch):
    _propose_ea("evo-ea-4")
    data = evo_main.store.get("evo-ea-4").to_dict()
    monkeypatch.delenv("EVOLUTION_EXECUTE_PROPOSER_TOKEN", raising=False)
    monkeypatch.delenv("EVOLUTION_EXECUTE_PROPOSER_TOKEN_FILE", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("no HTTP expected"))
    with pytest.raises(approval_gate.ExecutionApprovalRequestError) as exc:
        approval_gate.file_execution_approval_request(data, content_digest="d" * 64)
    assert exc.value.status == 503


def test_endpoint_computes_the_digest_itself_and_only_for_undecided_decisions(_exec_approval_env, monkeypatch):
    _propose_ea("evo-ea-5")
    seen = {}

    def fake_file(data, *, content_digest, **kwargs):
        seen["digest"] = content_digest
        seen["data"] = data
        return {"approval_id": "apv-fake", "created": True}

    monkeypatch.setattr(evo_main, "file_execution_approval_request", fake_file)
    ok = client.post("/api/evolution/proposals/evo-ea-5/execution-approval-request", json={"tenant_id": _EA_TENANT})
    assert ok.status_code == 200, ok.text
    expected = approval_gate.immutable_decision_fingerprint(evo_main.store.get("evo-ea-5").to_dict())
    assert seen["digest"] == expected and ok.json()["proposal_content_digest"] == expected
    assert ok.json()["approval_decision_id"] == "apv-fake" and ok.json()["target_type"] == "evolution_execute"

    # Not available once the decision is no longer awaiting review/approval.
    reject = client.post("/api/evolution/proposals/evo-ea-5/cancel", json={
        "actor_role": "risk_owner", "actor_id": "risk-01", "tenant_id": _EA_TENANT, "note": "no"})
    assert reject.status_code == 200, reject.text
    seen.clear()
    refused = client.post("/api/evolution/proposals/evo-ea-5/execution-approval-request", json={"tenant_id": _EA_TENANT})
    assert refused.status_code == 422 and not seen
    assert client.post("/api/evolution/proposals/missing/execution-approval-request", json={}).status_code == 404


def test_receipt_binding_is_refused_without_a_current_evolution_execute_grant(_exec_approval_env):
    _propose_ea("evo-ea-6")
    # proposed (not approved): the re-run of require_execution_approval refuses; no binding is returned.
    refused = client.get("/api/evolution/proposals/evo-ea-6/receipt-binding")
    assert refused.status_code == 422 and "approved" in refused.text


def test_unsupported_freeze_scope_is_named():
    reason = approval_gate.unsupported_freeze_reason({
        "action_type": "freeze", "target_type": "candidate_artifact", "target_stage": "live"})
    assert reason and reason.startswith("unsupported_freeze_scope")
    assert approval_gate.unsupported_freeze_reason({
        "action_type": "freeze", "target_type": "runtime", "target_stage": "paper"})
    assert approval_gate.unsupported_freeze_reason({
        "action_type": "freeze", "target_type": "candidate_artifact", "target_stage": "paper"}) is None


def test_program_linked_decision_is_refused_by_execution_approval_request_with_409(
    _exec_approval_env, monkeypatch
):
    """P3: A decision listed in a program's source_decision_ids is not a direct EvolutionDecision."""
    _propose_ea("evo-ea-prog-1")
    evo_main.program_service.create_auto_qualified_program(
        tenant_id=_EA_TENANT,
        actor_id="evolution-daily-sweep",
        name="Qualified Program",
        decision_id="evo-ea-prog-1",
        qualification={"policy_version": "v1", "qualified": True},
    )
    monkeypatch.setattr(
        evo_main,
        "file_execution_approval_request",
        lambda *a, **k: pytest.fail("program-linked decision must be refused before filing"),
    )
    refused = client.post(
        "/api/evolution/proposals/evo-ea-prog-1/execution-approval-request",
        json={"tenant_id": _EA_TENANT},
    )
    assert refused.status_code == 409, refused.text
    assert "EvolutionProgram" in refused.json()["detail"]
    assert "direct EvolutionDecision" in refused.json()["detail"]


# -- EVOLUTION-SWEEP-SKIP-INFRA-20261125: infrastructure incidents are not strategy signals --

def _recorded_shape_incident(incident_id: str, **overrides) -> IncidentCase:
    base = dict(
        incident_id=incident_id,
        title="recorded shape",
        status="open",
        severity="medium",
        created_at="2026-11-25T06:00:00Z",
        binding_id="bind-x",
        deployment_stage="paper",
        deployment_plan_id="plan-x",
        capital_pool_id="pool-x",
        persona_capital_binding_id="pcb-x",
        artifact_id="artifact-x",
        artifact_version="v1",
        runtime_id="runtime-x",
        trace_id="trace-x",
    )
    base.update(overrides)
    return IncidentCase(**base)


def _monitor_agent_incident(severity="medium") -> IncidentCase:
    return _recorded_shape_incident(
        "agent-000b205c0ef9-0000",
        severity=severity,
        binding_id="infra-subject-tenant-dev-agent-finding-000b205c0ef9",
        deployment_plan_id="infra-plan-monitor-agent",
        capital_pool_id="infra-tenant-tenant-dev",
        persona_capital_binding_id="infra-authority-monitor-agent",
        artifact_id="infra-component-agent-finding-000b205c0ef9",
        runtime_id="infra-runtime:monitor-agent",
        incident_cluster_id="infra-cluster:monitor-agent:agent-finding-000b205c0ef9",
        evidence_summary="component_kind=monitor-agent-finding",
    )


def _bff_infra_incident(severity="medium") -> IncidentCase:
    return _recorded_shape_incident(
        "infra-bff-0001",
        severity=severity,
        binding_id="infra-subject-tenant-dev-control-plane-bff",
        deployment_plan_id="infra-plan-tenant-dev",
        capital_pool_id="infra-tenant-tenant-dev",
        persona_capital_binding_id="infra-authority-tenant-dev",
        artifact_id="infra-component-control-plane-bff",
        runtime_id="infra-endpoint-control-plane-bff",
        incident_cluster_id="infrastructure:tenant-dev:health:control-plane-bff",
        evidence_summary="non_trading_infrastructure_incident=true; service_name=control-plane-bff",
    )


def _drift_incident() -> IncidentCase:
    return _recorded_shape_incident(
        "inc-drift-0001",
        binding_id="binding-persona-paper-1",
        deployment_plan_id="plan-persona-paper-1",
        capital_pool_id="pool-persona-paper-1",
        artifact_id="artifact-persona-paper-1",
        incident_cluster_id="drift:persona-paper-1",
    )


def test_daily_sweep_skips_infrastructure_incidents_and_keeps_drift_proposal():
    for inc in (_monitor_agent_incident(), _bff_infra_incident(), _drift_incident()):
        evo_main.incident_store.create_incident(inc)

    r = client.post("/api/evolution/daily-sweep", json={"sweep_id": "skip-infra"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scanned_incidents"] == 3
    assert body["created_decisions"] == 1
    assert body["infrastructure_skipped"] == 2
    assert body["skipped_incidents"] == 2
    by_id = {item["incident_id"]: item for item in body["items"]}
    for incident_id in ("agent-000b205c0ef9-0000", "infra-bff-0001"):
        assert by_id[incident_id]["status"] == "skipped"
        assert by_id[incident_id]["reason"] == "infrastructure_incident"
        assert not by_id[incident_id].get("decision_id")
    assert by_id["inc-drift-0001"]["status"] == "created"
    assert len(evo_main.store.list_all()) == 1


def test_daily_sweep_skips_critical_infrastructure_incident_without_freeze():
    evo_main.incident_store.create_incident(_bff_infra_incident(severity="critical"))
    evo_main.incident_store.create_incident(_monitor_agent_incident(severity="critical"))

    body = client.post("/api/evolution/daily-sweep", json={"sweep_id": "skip-crit"}).json()

    assert body["created_decisions"] == 0
    assert body["infrastructure_skipped"] == 2
    assert evo_main.store.list_all() == []


def test_daily_sweep_strategy_incident_keeps_cooldown_rule():
    first = _drift_incident()
    second = _recorded_shape_incident(
        "inc-drift-0002", artifact_id=first.artifact_id, incident_cluster_id="drift:persona-paper-1"
    )
    evo_main.incident_store.create_incident(first)
    evo_main.incident_store.create_incident(second)

    body = client.post("/api/evolution/daily-sweep", json={"sweep_id": "cooldown"}).json()

    assert body["created_decisions"] == 1
    assert body["cooldown_blocked"] == 1
    assert body["infrastructure_skipped"] == 0


@pytest.mark.parametrize("failure", ["absent", "unavailable", "revoked", "wrong_pool", "wrong_tenant"])
def test_bound_sweep_defers_failed_attribution_then_retries_original_incident(monkeypatch, failure):
    incident = _drift_incident()
    evo_main.incident_store.create_incident(incident)
    restored_transport = evo_main._binding_owner_transport
    with monkeypatch.context() as failed:
        if failure == "absent":
            for key in ("AUTO_CONSUMER_CAPITAL_URL", "AUTO_CONSUMER_CAPITAL_TOKEN", "AUTO_CONSUMER_CAPITAL_TOKEN_FILE"):
                failed.delenv(key, raising=False)
        else:
            def rejected(method, url, headers, body):
                status, row = restored_transport(method, url, headers, body)
                if failure == "unavailable":
                    return 503, {}
                field, value = {"revoked": ("status", "revoked"),
                                "wrong_pool": ("capital_pool_id", "another-pool"),
                                "wrong_tenant": ("tenant_id", "foreign-tenant")}[failure]
                return status, {**row, field: value}
            failed.setattr(evo_main, "_binding_owner_transport", rejected)
        deferred = client.post("/api/evolution/daily-sweep", json={
            "sweep_id": "original-sweep", "incident_ids": [incident.incident_id], "max_incidents": 1})
        assert deferred.status_code == 200, deferred.text
        assert deferred.json()["created_decisions"] == 0
        assert deferred.json()["skipped_incidents"] == 1
        assert deferred.json()["items"][0]["reason"]
        assert evo_main.store.list_all() == []

    admitted = client.post("/api/evolution/daily-sweep", json={
        "sweep_id": "original-sweep", "incident_ids": [incident.incident_id], "max_incidents": 1})
    assert admitted.status_code == 200, admitted.text
    assert admitted.json()["created_decisions"] == 1
    decision = evo_main.store.list_all()[0]
    assert decision.persona_id == "persona-test-owner"
    assert decision.linked_incident_id == incident.incident_id
    before = decision.to_dict()
    # Existing decisions retain their original identity and need no reader.
    for key in ("AUTO_CONSUMER_CAPITAL_URL", "AUTO_CONSUMER_CAPITAL_TOKEN", "AUTO_CONSUMER_CAPITAL_TOKEN_FILE"):
        monkeypatch.delenv(key, raising=False)
    replay = client.post("/api/evolution/daily-sweep", json={"incident_ids": [incident.incident_id]})
    assert replay.json()["existing_decisions"] == 1
    assert evo_main.store.get(decision.decision_id).to_dict() == before


def test_unbound_incident_source_proposal_needs_no_capital_reader(monkeypatch):
    for key in ("AUTO_CONSUMER_CAPITAL_URL", "AUTO_CONSUMER_CAPITAL_TOKEN", "AUTO_CONSUMER_CAPITAL_TOKEN_FILE"):
        monkeypatch.delenv(key, raising=False)
    body = {**LOW_RISK_BODY, "decision_id": uid(),
            "metadata": {"source": "incident_postmortem"}}
    response = client.post("/api/evolution/proposals", json=body)
    assert response.status_code == 201, response.text
    assert response.json()["persona_id"] is None


def test_persona_claim_without_binding_is_rejected_422_not_silently_dropped(monkeypatch):
    for key in ("AUTO_CONSUMER_CAPITAL_URL", "AUTO_CONSUMER_CAPITAL_TOKEN", "AUTO_CONSUMER_CAPITAL_TOKEN_FILE"):
        monkeypatch.delenv(key, raising=False)
    decision_id = uid()
    body = {**LOW_RISK_BODY, "decision_id": decision_id,
            "metadata": {"source": "incident_postmortem", "persona_id": "unverified"}}
    response = client.post("/api/evolution/proposals", json=body)
    assert response.status_code == 422, response.text
    assert evo_main.store.get(decision_id) is None


def test_direct_linked_incident_cannot_omit_required_binding_reference(monkeypatch):
    incident_id = _seed_incident_and_postmortem("pm-direct-bound")
    for key in ("AUTO_CONSUMER_CAPITAL_URL", "AUTO_CONSUMER_CAPITAL_TOKEN", "AUTO_CONSUMER_CAPITAL_TOKEN_FILE"):
        monkeypatch.delenv(key, raising=False)
    decision_id = uid()
    response = client.post("/api/evolution/proposals", json={
        **LOW_RISK_BODY, "decision_id": decision_id, "linked_incident_id": incident_id})
    assert response.status_code == 503, response.text
    assert evo_main.store.get(decision_id) is None


def test_legacy_unattributed_decision_is_never_upgraded_by_delivery_replay():
    from services.evolution.models import ProposeRequest
    incident = _drift_incident()
    evo_main.incident_store.create_incident(incident)
    proposal = postmortem_delivery_request()["delivery_event"]["payload"]["proposal"]
    proposal.update(capital_pool_id=incident.capital_pool_id,
                    metadata={"source": "postmortem.published",
                              "persona_capital_binding_id": incident.persona_capital_binding_id})
    body = postmortem_delivery_request(proposal=proposal)
    # Seed a pre-correction, unattributed owner record, without running historical ingress.
    legacy = evo_main._build_proposed_decision(
        ProposeRequest(**body), require_local_postmortem=False, persona_id_override=None)
    evo_main.store.put(legacy)
    before = legacy.to_dict()
    response = client.post("/api/evolution/proposals", json=body)
    assert response.status_code == 409, response.text
    assert evo_main.store.get(legacy.decision_id).to_dict() == before
    assert evo_main.proposal_inbox.for_decision_unlocked(legacy.decision_id) == []


def test_sweep_lookup_count_respects_requested_cap_and_existing_decisions(monkeypatch):
    for index in range(3):
        evo_main.incident_store.create_incident(_recorded_shape_incident(
            f"inc-bounded-{index}", artifact_id=f"artifact-bounded-{index}",
            persona_capital_binding_id=f"pcb-bounded-{index}"))
    calls = []
    transport = evo_main._binding_owner_transport

    def counted(*args):
        calls.append(args)
        return transport(*args)

    monkeypatch.setattr(evo_main, "_binding_owner_transport", counted)
    first = client.post("/api/evolution/daily-sweep", json={"max_incidents": 2})
    assert first.json()["scanned_incidents"] == first.json()["created_decisions"] == 2
    assert len(calls) == 2
    assert all(call[0] == "GET" and call[3] is None for call in calls)
    replay = client.post("/api/evolution/daily-sweep", json={"max_incidents": 2})
    assert replay.json()["existing_decisions"] == 2
    # Linked prefix is skipped without budget; the remaining candidate continues.
    assert replay.json()["created_decisions"] == 1
    assert len(calls) == 3


def test_sweep_linked_prefix_does_not_starve_newer_candidate_across_ticks():
    for index in range(2):
        evo_main.incident_store.create_incident(_recorded_shape_incident(
            f"inc-prefix-{index}", artifact_id=f"artifact-prefix-{index}",
            persona_capital_binding_id=f"pcb-prefix-{index}"))
    first = client.post("/api/evolution/daily-sweep", json={"max_incidents": 1}).json()
    second = client.post("/api/evolution/daily-sweep", json={"max_incidents": 1}).json()
    assert first["created_decisions"] == 1
    assert second["created_decisions"] == 1
    assert second["existing_decisions"] == 1
    assert len(evo_main.store.list_all()) == 2


def test_sweep_default_schedule_bounds_slow_reader_and_defers_rest():
    from services.evolution.sweep import READER_BUDGET_DEFERRED_REASON, run_daily_sweep
    for index in range(3):
        evo_main.incident_store.create_incident(_recorded_shape_incident(
            f"inc-slow-{index}", artifact_id=f"artifact-slow-{index}",
            persona_capital_binding_id=f"pcb-slow-{index}"))
    now = [0.0]
    calls = []

    class SlowOwner:
        def resolve_binding_persona(self, binding_id, **kwargs):
            calls.append(binding_id)
            now[0] += 15.0  # worst-case PoolOwner call
            return {"persona_id": "persona-test-owner"}

    result = run_daily_sweep(
        incident_store=evo_main.incident_store, decision_store=evo_main.store,
        binding_owner=SlowOwner(), clock=lambda: now[0])  # no max_incidents: real schedule
    assert len(calls) == 1
    assert result.created_decisions == 1
    assert [i.reason for i in result.items if i.status == "skipped"] == [READER_BUDGET_DEFERRED_REASON] * 2
    # Resend continues with the deferred candidates.
    now[0] = 0.0
    again = run_daily_sweep(
        incident_store=evo_main.incident_store, decision_store=evo_main.store,
        binding_owner=SlowOwner(), clock=lambda: now[0])
    assert again.existing_decisions == 1 and again.created_decisions == 1


def test_read_only_token_reads_but_cannot_write_and_must_differ_from_the_write_token(monkeypatch):
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "token")
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", "evolution-write-token")
    monkeypatch.setenv("EVOLUTION_READ_AUTH_TOKEN", "evolution-read-token")
    monkeypatch.setenv("EVOLUTION_AUTH_ALLOWED_TENANTS", "tenant-dev")
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "tenant-dev")

    def headers(token, tenant="tenant-dev"):
        return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant}

    path = "/api/evolution/proposals"
    assert client.get(path, headers=headers("evolution-read-token")).status_code == 200
    assert client.get(path, headers=headers("evolution-write-token")).status_code == 200
    # The read credential never reaches a mutating method, whatever the route would answer.
    for method in ("post", "put", "patch", "delete"):
        denied = getattr(client, method)(path + "/dec-x/resolve", headers=headers("evolution-read-token"))
        assert denied.status_code == 403, (method, denied.status_code)
    # Still tenant-bound, and unknown tokens are still refused.
    assert client.get(path, headers=headers("evolution-read-token", "tenant-other")).status_code == 403
    assert client.get(path, headers=headers("nope")).status_code == 401
    # A read token equal to the write token would grant writes: configuration fails closed.
    monkeypatch.setenv("EVOLUTION_READ_AUTH_TOKEN", "evolution-write-token")
    assert client.get(path, headers=headers("evolution-write-token")).status_code == 503
