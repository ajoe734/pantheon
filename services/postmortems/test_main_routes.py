"""
Route tests for services/postmortems — Postmortem Evidence Service (BP5-SVC-011).

Covers:
- POST /api/postmortems — create, duplicate rejection, orphan incident rejection,
      evidence-mismatch rejection
- GET  /api/postmortems — list, filter by incident_id, status
- GET  /api/postmortems/{id} — get, 404 on missing
- POST /api/postmortems/{id}/status — lifecycle, auto published_at
- POST /api/postmortems/{id}/link-evolution-decision — EVO-003 edge
- GET  /api/incidents/{incident_id}/postmortem — convenience route
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from typing import Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient

from services.incident.reference_validation import CanonicalReferenceError, CanonicalReferenceValidator
from services.incident.incident import IncidentCase, IncidentStatus, IncidentStore
from services.postmortems.main import app, store
from services.runtime_auth_inbound import encode_jwt_hs256


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def clean_store(monkeypatch):
    class _AcceptAllValidator:
        def validate_incident(self, incident):
            return None

    monkeypatch.setattr("services.postmortems.main.reference_validator", _AcceptAllValidator())
    monkeypatch.setattr("services.postmortems.main._publish_postmortem_to_evolution_if_needed", lambda postmortem_id: None)
    _reset_store()
    yield
    _reset_store()


def _reset_store():
    store._incidents.clear()
    store._postmortems.clear()
    path = getattr(store, "_path", None)
    if path is not None and path.exists():
        path.unlink()
    store._loaded_mtime_ns = None


client = TestClient(app)

_INC_ID = f"inc-{uuid.uuid4().hex[:8]}"
_PM_ID = f"pm-{uuid.uuid4().hex[:8]}"
_BINDING_ID = "binding-abc"

_INC_EVIDENCE = dict(
    binding_id=_BINDING_ID,
    deployment_stage="live",
    deployment_plan_id="plan-001",
    capital_pool_id="pool-001",
    persona_capital_binding_id="pcb-001",
    artifact_id="artifact-001",
    artifact_version="1.0.0",
    runtime_id="runtime-001",
    trace_id="trace-001",
)


def _seed_incident(incident_id: str = _INC_ID, **overrides) -> None:
    """Seed a minimal IncidentCase directly into the store."""
    from datetime import datetime, timezone
    kwargs = {
        "incident_id": incident_id,
        "title": "Test incident",
        "status": IncidentStatus.OPEN.value,
        "severity": "high",
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        **_INC_EVIDENCE,
    }
    kwargs.update(overrides)
    inc = IncidentCase(**kwargs)
    store._incidents[incident_id] = inc


_PM_PAYLOAD = {
    "postmortem_id": _PM_ID,
    "title": "Postmortem for drawdown breach",
    "status": "draft",
    "incident_id": _INC_ID,
    "root_cause": "Misconfigured drawdown threshold parameter",
    **_INC_EVIDENCE,
}


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

def test_health():
    r = client.get("/__health__")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# POST /api/postmortems — create
# ---------------------------------------------------------------------------

def test_create_postmortem():
    _seed_incident()
    r = client.post("/api/postmortems", json=_PM_PAYLOAD)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["postmortem_id"] == _PM_ID
    assert body["incident_id"] == _INC_ID
    assert body["root_cause"] == "Misconfigured drawdown threshold parameter"
    assert body["binding_id"] == _BINDING_ID
    assert body["telemetry_event_ids"] == []
    assert body["reconciliation_ids"] == []


def test_create_postmortem_auto_id():
    _seed_incident()
    payload = {k: v for k, v in _PM_PAYLOAD.items() if k != "postmortem_id"}
    r = client.post("/api/postmortems", json=payload)
    assert r.status_code == 201
    assert r.json()["postmortem_id"].startswith("pm-")


def test_create_postmortem_duplicate_rejected():
    _seed_incident()
    client.post("/api/postmortems", json=_PM_PAYLOAD)
    r = client.post("/api/postmortems", json=_PM_PAYLOAD)
    assert r.status_code == 409


def test_create_postmortem_orphan_incident_rejected():
    """Postmortem cannot be created without a matching IncidentCase."""
    r = client.post("/api/postmortems", json=_PM_PAYLOAD)
    assert r.status_code == 422
    assert "unknown IncidentCase" in r.text or "IncidentCase" in r.text


def test_create_postmortem_evidence_mismatch_rejected():
    """Propagated evidence fields must match the referenced IncidentCase."""
    _seed_incident()
    wrong_payload = {
        **_PM_PAYLOAD,
        "postmortem_id": f"pm-bad-{uuid.uuid4().hex[:6]}",
        "binding_id": "binding-WRONG",  # mismatch
    }
    r = client.post("/api/postmortems", json=wrong_payload)
    assert r.status_code == 422
    assert "mismatch" in r.text.lower() or "binding_id" in r.text.lower()


def test_create_postmortem_missing_root_cause():
    _seed_incident()
    payload = {k: v for k, v in _PM_PAYLOAD.items() if k != "root_cause"}
    r = client.post("/api/postmortems", json=payload)
    assert r.status_code == 422


def test_create_postmortem_parent_incident_reference_error_rejected(monkeypatch):
    class _RejectingValidator:
        def validate_incident(self, incident):
            raise CanonicalReferenceError(["binding_id 'binding-abc' does not resolve"])

    monkeypatch.setattr("services.postmortems.main.reference_validator", _RejectingValidator())
    _seed_incident()
    r = client.post("/api/postmortems", json=_PM_PAYLOAD)
    assert r.status_code == 422
    assert "reference_errors" in r.text


# ---------------------------------------------------------------------------
# POST /api/postmortems/consume-resolved-incident — draft worker
# ---------------------------------------------------------------------------

def test_consume_resolved_incident_creates_postmortem_draft():
    _seed_incident(
        status=IncidentStatus.RESOLVED.value,
        resolved_at="2026-06-27T15:30:00Z",
        telemetry_event_ids=["evt-drift-001"],
        reconciliation_ids=["drift-report-001", "recon-run-001"],
        incident_cluster_id="drift:rolling_drawdown_multiple",
        evidence_summary="rolling_drawdown_multiple breached paper threshold",
        lineage_ref="artifact-001@1.0.0",
    )

    r = client.post("/api/postmortems/consume-resolved-incident", json={"incident_id": _INC_ID})

    assert r.status_code == 201, r.text
    body = r.json()
    assert body["postmortem_id"] == f"pm-{_INC_ID}"
    assert body["status"] == "draft"
    assert body["incident_id"] == _INC_ID
    assert body["telemetry_event_ids"] == ["evt-drift-001"]
    assert body["reconciliation_ids"] == ["drift-report-001", "recon-run-001"]
    assert body["incident_cluster_id"] == "drift:rolling_drawdown_multiple"
    assert body["incident_evidence_summary"] == "rolling_drawdown_multiple breached paper threshold"
    assert body["lineage_ref"] == "artifact-001@1.0.0"
    assert "root cause pending analysis" in body["root_cause"]
    assert len(store.list_postmortems()) == 1


def test_consume_resolved_incident_duplicate_event_is_idempotent():
    _seed_incident(
        status=IncidentStatus.RESOLVED.value,
        resolved_at="2026-06-27T15:30:00Z",
        telemetry_event_ids=["evt-drift-001"],
        reconciliation_ids=["drift-report-001"],
    )

    first = client.post("/api/postmortems/consume-resolved-incident", json={"incident_id": _INC_ID})
    second = client.post("/api/postmortems/consume-resolved-incident", json={"incident_id": _INC_ID})

    assert first.status_code == 201
    assert second.status_code == 200, second.text
    assert second.json()["postmortem_id"] == first.json()["postmortem_id"]
    assert len(store.list_postmortems()) == 1


def test_consume_resolved_incident_refreshes_existing_draft_evidence():
    _seed_incident(
        status=IncidentStatus.RESOLVED.value,
        resolved_at="2026-06-27T15:30:00Z",
        telemetry_event_ids=["evt-drift-001"],
        reconciliation_ids=["drift-report-001"],
        evidence_summary="initial drift evidence",
    )
    first = client.post("/api/postmortems/consume-resolved-incident", json={"incident_id": _INC_ID})
    assert first.status_code == 201

    current = store.get_incident(_INC_ID)
    assert current is not None
    store._incidents[_INC_ID] = IncidentCase(
        **{
            **current.to_dict(),
            "telemetry_event_ids": ["evt-drift-001", "evt-drift-002"],
            "reconciliation_ids": ["drift-report-001", "recon-run-002"],
            "evidence_summary": "initial drift evidence; second reconciliation evidence",
        }
    )

    second = client.post("/api/postmortems/consume-resolved-incident", json={"incident_id": _INC_ID})

    assert second.status_code == 200, second.text
    body = second.json()
    assert body["postmortem_id"] == first.json()["postmortem_id"]
    assert body["telemetry_event_ids"] == ["evt-drift-001", "evt-drift-002"]
    assert body["reconciliation_ids"] == ["drift-report-001", "recon-run-002"]
    assert body["incident_evidence_summary"] == "initial drift evidence; second reconciliation evidence"
    assert len(store.list_postmortems()) == 1


def test_consume_resolved_incident_rejects_open_incident():
    _seed_incident(status=IncidentStatus.OPEN.value)

    r = client.post("/api/postmortems/consume-resolved-incident", json={"incident_id": _INC_ID})

    assert r.status_code == 422
    assert "not resolved or closed" in r.text
    assert store.list_postmortems() == []


# ---------------------------------------------------------------------------
# GET /api/postmortems
# ---------------------------------------------------------------------------

def test_list_postmortems_empty():
    r = client.get("/api/postmortems")
    assert r.status_code == 200
    assert r.json() == []


def test_list_postmortems_returns_created():
    _seed_incident()
    client.post("/api/postmortems", json=_PM_PAYLOAD)
    r = client.get("/api/postmortems")
    assert r.status_code == 200
    items = r.json()
    assert len(items) == 1
    assert items[0]["postmortem_id"] == _PM_ID


def test_list_filter_by_incident_id():
    _seed_incident(_INC_ID)
    inc2_id = f"inc-{uuid.uuid4().hex[:8]}"
    _seed_incident(inc2_id)
    client.post("/api/postmortems", json=_PM_PAYLOAD)
    pm2_payload = {
        **_PM_PAYLOAD,
        "postmortem_id": f"pm-{uuid.uuid4().hex[:8]}",
        "incident_id": inc2_id,
    }
    client.post("/api/postmortems", json=pm2_payload)

    r = client.get(f"/api/postmortems?incident_id={_INC_ID}")
    assert r.status_code == 200
    items = r.json()
    assert all(i["incident_id"] == _INC_ID for i in items)
    assert len(items) == 1


def test_list_filter_by_status():
    _seed_incident()
    client.post("/api/postmortems", json=_PM_PAYLOAD)
    r = client.get("/api/postmortems?status=draft")
    assert r.status_code == 200
    assert all(i["status"] == "draft" for i in r.json())


# ---------------------------------------------------------------------------
# GET /api/postmortems/{id}
# ---------------------------------------------------------------------------

def test_get_postmortem():
    _seed_incident()
    client.post("/api/postmortems", json=_PM_PAYLOAD)
    r = client.get(f"/api/postmortems/{_PM_ID}")
    assert r.status_code == 200
    assert r.json()["postmortem_id"] == _PM_ID


def test_get_postmortem_not_found():
    r = client.get("/api/postmortems/pm-missing")
    assert r.status_code == 404


def test_get_postmortem_operator_payload():
    _seed_incident()
    client.post("/api/postmortems", json=_PM_PAYLOAD)
    r = client.get(f"/api/postmortems/{_PM_ID}/operator-payload")
    assert r.status_code == 200
    body = r.json()
    assert body["postmortem_id"] == _PM_ID
    assert body["incident_id"] == _INC_ID
    assert body["incident_status"] == "open"
    assert body["incident_severity"] == "high"
    assert body["linked_evolution_decision_id"] is None


# ---------------------------------------------------------------------------
# POST /api/postmortems/{id}/status
# ---------------------------------------------------------------------------

def _create_tenant_pm(tenant: str = "tenant-a") -> None:
    _seed_incident()
    created = client.post("/api/postmortems", json=_PM_PAYLOAD, headers=_tenant_headers(tenant, ("operator",)))
    assert created.status_code == 201, created.text


def _set_status(status: str, roles=("approver",), tenant: str = "tenant-a", headers=None):
    return client.post(
        f"/api/postmortems/{_PM_ID}/status",
        json={"status": status},
        headers=_tenant_headers(tenant, roles) if headers is None else headers,
    )


def test_status_lifecycle_records_each_verified_actor(strict_auth):
    _create_tenant_pm()
    assert _set_status("review", ("operator",)).status_code == 200
    assert _set_status("approved").status_code == 200
    published = _set_status("published")
    assert published.status_code == 200, published.text
    body = published.json()
    assert body["status"] == "published"
    assert body["published_at"] is not None
    assert [e["actor"] for e in body["timeline"]] == ["reader"] * 3
    assert "draft -> review (tenant=tenant-a, roles=operator)" in body["timeline"][0]["description"]
    assert store.get_postmortem(_PM_ID).timeline == body["timeline"]
    # Replay is accepted and leaves no new trace.
    assert _set_status("published").json()["timeline"] == body["timeline"]


def test_status_body_cannot_name_the_actor(strict_auth):
    _create_tenant_pm()
    r = client.post(
        f"/api/postmortems/{_PM_ID}/status",
        json={"status": "review", "actor_id": "someone-else", "tenant_id": "tenant-b"},
        headers=_tenant_headers("tenant-a", ("operator",)),
    )
    assert r.status_code == 200
    assert r.json()["tenant_id"] == "tenant-a"
    assert r.json()["timeline"][0]["actor"] == "reader"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Tenant-Id": "tenant-a"},
        {"Authorization": "Bearer someone:admin", "X-Tenant-Id": "tenant-a"},
        {"Authorization": "Bearer nope.bad.sig", "X-Tenant-Id": "tenant-a"},
    ],
)
def test_status_rejects_unauthenticated(strict_auth, monkeypatch, headers):
    monkeypatch.setenv("POSTMORTEMS_READ_AUTH", "legacy_anonymous")
    _create_tenant_pm()
    assert _set_status("review", headers=headers).status_code == 401
    assert store.get_postmortem(_PM_ID).status == "draft"


def test_status_rejects_unsigned_token_in_permissive_mode(strict_auth, monkeypatch):
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_AUTH_MODE", "permissive")
    _create_tenant_pm()
    headers = {"Authorization": "Bearer someone:admin", "X-Tenant-Id": "tenant-a"}
    assert _set_status("review", headers=headers).status_code == 403
    assert store.get_postmortem(_PM_ID).status == "draft"


@pytest.mark.parametrize(
    "current,target,role",
    [
        ("draft", "review", "viewer"),
        ("draft", "review", "reviewer"),
        ("draft", "review", "runtime_writer"),
        ("review", "approved", "operator"),
        ("review", "approved", "service"),
        ("approved", "published", "operator"),
        ("published", "published", "operator"),
    ],
)
def test_status_rejects_wrong_role(strict_auth, current, target, role):
    _create_tenant_pm()
    store._postmortems[_PM_ID] = replace(store.get_postmortem(_PM_ID), status=current)
    assert _set_status(target, (role,)).status_code == 403
    assert store.get_postmortem(_PM_ID).status == current


def _claim_headers(**claims):
    import time

    now = int(time.time())
    token = encode_jwt_hs256(
        {"tenant_id": "tenant-a", "iat": now, "exp": now + 3600, "iss": "pm-test", "aud": "pm-test", **claims},
        secret=_TENANT_SECRET,
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-a"}


@pytest.mark.parametrize("current,target", [("draft", "review"), ("review", "approved"), ("approved", "published")])
@pytest.mark.parametrize(
    "claims",
    [
        {"roles": ["approver"]},
        {"roles": ["approver"], "sub": ""},
        {"roles": ["approver"], "sub": "   "},
        {"roles": ["approver"], "sub": "   ", "actor_id": "second-name"},
        {"roles": ["approver"], "sub": 7},
        {"roles": ["approver"], "sub": "x" * 257},
        {"sub": "nameless-role"},
        {"sub": "empty-role", "roles": []},
        {"sub": "blank-role", "roles": "  "},
    ],
)
def test_status_never_defaults_identity_or_role(strict_auth, monkeypatch, current, target, claims):
    _create_tenant_pm()
    store._postmortems[_PM_ID] = replace(store.get_postmortem(_PM_ID), status=current)
    before = store.get_postmortem(_PM_ID).to_dict()
    delivery = []
    monkeypatch.setattr(
        "services.postmortems.main._prepare_evolution_delivery", lambda *args: delivery.append(args)
    )

    response = _set_status(target, headers=_claim_headers(**claims))

    assert response.status_code == 403, response.text
    assert store.get_postmortem(_PM_ID).to_dict() == before
    assert delivery == []  # no outbox intent


def test_status_accepts_alternate_identity_and_role_claims(strict_auth):
    _create_tenant_pm()
    response = _set_status("review", headers=_claim_headers(actor_id="named-by-actor-id", role="operator"))
    assert response.status_code == 200, response.text
    assert response.json()["timeline"][0]["actor"] == "named-by-actor-id"


def test_status_rejects_cross_tenant_and_unstamped_records(strict_auth):
    _create_tenant_pm("tenant-a")
    assert _set_status("review", tenant="tenant-b").status_code == 404
    forged = {**_tenant_headers("tenant-b", ("approver",)), "X-Tenant-Id": "tenant-a"}
    assert _set_status("review", headers=forged).status_code == 403
    assert store.get_postmortem(_PM_ID).status == "draft"
    store._postmortems[_PM_ID] = replace(store.get_postmortem(_PM_ID), tenant_id=None)
    assert _set_status("review").status_code == 404


@pytest.mark.parametrize(
    "current,target",
    [
        ("draft", "draft"),
        ("draft", "approved"),
        ("draft", "published"),
        ("review", "published"),
        ("review", "draft"),
        ("approved", "review"),
        ("published", "approved"),
    ],
)
def test_status_rejects_out_of_order_before_preparing_delivery(strict_auth, monkeypatch, current, target):
    _create_tenant_pm()
    store._postmortems[_PM_ID] = replace(store.get_postmortem(_PM_ID), status=current)
    prepared = []
    monkeypatch.setattr(
        "services.postmortems.main._prepare_evolution_delivery",
        lambda *args: prepared.append(args),
    )
    r = _set_status(target)
    assert r.status_code == 409, r.text
    assert store.get_postmortem(_PM_ID).status == current
    assert prepared == []


@pytest.mark.parametrize(
    "current,target", [("draft", "review"), ("review", "approved"), ("approved", "published")]
)
@pytest.mark.parametrize(
    "change", [{"root_cause": "edited concurrently"}, {"tenant_id": "tenant-b"}]
)
def test_status_refuses_record_changed_after_the_tenant_check(
    strict_auth, monkeypatch, tmp_path, current, target, change
):
    from services.foundation.reliable_delivery import ReliableOutboxStore
    from services.postmortems import main

    # Event ids repeat within a second, so another case's intent would hide this one's.
    monkeypatch.setattr(main, "outbox_store", ReliableOutboxStore(
        backend="json", dsn=None, table_name="incident.postmortems_outbox",
        json_path=tmp_path / "outbox.json", owner_service="postmortem-svc",
    ))
    _create_tenant_pm()
    for step in ("review", "approved"):
        if current == "draft":
            break
        assert _set_status(step).status_code == 200
        if step == current:
            break
    lookup = store.get_incident
    concurrent: list = []

    def change_then_lookup(incident_id):
        if not concurrent:
            record = store.get_postmortem(_PM_ID)
            edited = replace(record, **change)
            # Only drafts have a public edit; later states are replaced in place.
            if current == "draft":
                store.update_postmortem_draft(edited)
            else:
                store._postmortems[_PM_ID] = edited
            concurrent.append(edited.to_dict())
        return lookup(incident_id)

    monkeypatch.setattr(store, "get_incident", change_then_lookup)
    outbox_before = [r.to_dict() for r in main.outbox_store.list_all()]

    response = _set_status(target)

    assert response.status_code == 409, response.text
    assert "edited concurrently" not in response.text
    assert store.get_postmortem(_PM_ID).to_dict() == concurrent[0]
    if target == "published":
        # EVO-003 stages the intent before the write and leaves a refused one inert.
        added = [r for r in main.outbox_store.list_all() if r.to_dict() not in outbox_before]
        assert [r.delivery_ready for r in added] == [False]
        main.reconcile_postmortems_outbox()
        assert main.outbox_store.get(added[0].outbox_id).delivery_ready is False
    else:
        assert [r.to_dict() for r in main.outbox_store.list_all()] == outbox_before


def test_status_invalid(strict_auth):
    _create_tenant_pm()
    assert _set_status("invalid").status_code == 400


def test_status_404(strict_auth):
    assert _set_status("review").status_code == 404


# ---------------------------------------------------------------------------
# POST /api/postmortems/{id}/link-evolution-decision
# ---------------------------------------------------------------------------

def test_link_evolution_decision():
    _seed_incident()
    client.post("/api/postmortems", json=_PM_PAYLOAD)
    r = client.post(
        f"/api/postmortems/{_PM_ID}/link-evolution-decision",
        json={"evolution_decision_id": "evo-001"},
    )
    assert r.status_code == 200
    assert r.json()["linked_evolution_decision_id"] == "evo-001"


def test_link_evolution_decision_404():
    r = client.post(
        "/api/postmortems/pm-missing/link-evolution-decision",
        json={"evolution_decision_id": "evo-001"},
    )
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# GET /api/incidents/{incident_id}/postmortem — convenience
# ---------------------------------------------------------------------------

def test_get_postmortem_for_incident_exists():
    _seed_incident()
    client.post("/api/postmortems", json=_PM_PAYLOAD)
    r = client.get(f"/api/incidents/{_INC_ID}/postmortem")
    assert r.status_code == 200
    body = r.json()
    assert body is not None
    assert body["incident_id"] == _INC_ID


def test_get_postmortem_for_incident_none():
    r = client.get("/api/incidents/inc-no-postmortem/postmortem")
    assert r.status_code == 200
    assert r.json() is None


def test_list_postmortems_bounded_paging_status_search_newest_first_and_total():
    from services.incident.incident import Postmortem

    for idx in range(1, 6):
        _seed_incident(f"inc-page-{idx:03d}")

    for idx in range(1, 6):
        inc_id = f"inc-page-{idx:03d}"
        st = "published" if idx in (2, 4) else "draft"
        pub_at = f"2026-11-0{idx}T12:05:00Z" if st == "published" else None
        pm = Postmortem(
            postmortem_id=f"pm-page-{idx:03d}",
            title=f"Postmortem draft: BFF downstream degradation #{idx}",
            status=st,
            created_at=f"2026-11-0{idx}T12:00:00Z",
            incident_id=inc_id,
            binding_id=_BINDING_ID,
            deployment_stage="live",
            deployment_plan_id="plan-001",
            capital_pool_id="pool-001",
            persona_capital_binding_id="pcb-001",
            artifact_id="artifact-001",
            artifact_version="1.0.0",
            runtime_id="runtime-001",
            trace_id="trace-001",
            root_cause=f"Root cause needle-{idx} for downstream degradation",
            contributing_factors=["factor-a", f"factor-{idx}"],
            timeline=[{"ts": f"2026-11-0{idx}T12:00:00Z", "event": "detected"}],
            action_items=[f"action-{idx}"],
            author_ids=["system:postmortem-draft-worker"],
            telemetry_event_ids=[f"evt-{idx}"],
            incident_cluster_id=f"cluster-{idx}",
            incident_evidence_summary=f"summary token-{idx}",
            lineage_ref="artifact-001@1.0.0",
            published_at=pub_at,
        )
        store._postmortems[pm.postmortem_id] = pm

    # First page (size 2) -> newest first (idx 5, 4), total=5
    r1 = client.get("/api/postmortems?page_size=2")
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["total"] == 5
    assert body1["page_info"]["total"] == 5
    assert body1["page_info"]["page_size"] == 2
    assert body1["page_info"]["next_page_token"] == "2"
    assert r1.headers.get("X-Total-Count") == "5"
    assert [item["postmortem_id"] for item in body1["items"]] == [
        "pm-page-005",
        "pm-page-004",
    ]

    # Second page via page_token=2 -> idx 3, 2
    r2 = client.get("/api/postmortems?page_size=2&page_token=2")
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["total"] == 5
    assert body2["page_info"]["next_page_token"] == "4"
    assert [item["postmortem_id"] for item in body2["items"]] == [
        "pm-page-003",
        "pm-page-002",
    ]

    # Status + text search + paging
    r_search = client.get("/api/postmortems?page_size=10&status=draft&q=needle-3")
    assert r_search.status_code == 200
    body_search = r_search.json()
    assert body_search["total"] == 1
    assert body_search["page_info"]["total"] == 1
    assert body_search["page_info"]["next_page_token"] is None
    assert [item["postmortem_id"] for item in body_search["items"]] == ["pm-page-003"]


def test_unpaged_published_caller_learning_feedback_bridge_unchanged(monkeypatch):
    monkeypatch.setenv("PANTHEON_MEMORY_AUTH_TOKEN", "fixture-memory-service-token")
    monkeypatch.setenv("PANTHEON_CAPITAL_AUTH_TOKEN", "fixture-capital-reader-token")
    monkeypatch.delenv("PANTHEON_CAPITAL_AUTH_TOKEN_FILE", raising=False)
    monkeypatch.setenv("EVOLUTION_DEFAULT_TENANT_ID", "tenant-alpha")
    import io
    import json
    import urllib.request
    from services.incident.incident import Postmortem
    from services.persona.learning_feedback_bridge import run_learning_feedback_bridge

    _seed_incident("inc-pub-1")
    _seed_incident("inc-draft-2")
    store._postmortems["pm-pub-1"] = Postmortem(
        postmortem_id="pm-pub-1",
        title="Published postmortem for learning feedback bridge",
        status="published",
        created_at="2026-11-03T10:00:00Z",
        published_at="2026-11-03T11:00:00Z",
        incident_id="inc-pub-1",
        binding_id=_BINDING_ID,
        deployment_stage="live",
        deployment_plan_id="plan-001",
        capital_pool_id="pool-001",
        persona_capital_binding_id="pcb-persona-alpha-paper",
        artifact_id="artifact-001",
        artifact_version="1.0.0",
        runtime_id="runtime-001",
        trace_id="trace-001",
        root_cause="Slippage spike during volatility window",
        contributing_factors=["liquidity drop"],
        timeline=[{"ts": "2026-11-03T10:00:00Z", "event": "breach"}],
        action_items=["tighten threshold"],
        author_ids=["op-1"],
        telemetry_event_ids=["evt-1"],
        incident_cluster_id="cluster-1",
        incident_evidence_summary="evidence-1",
        lineage_ref="artifact-001@1.0.0",
    )
    store._postmortems["pm-draft-2"] = Postmortem(
        postmortem_id="pm-draft-2",
        title="Draft postmortem",
        status="draft",
        created_at="2026-11-03T12:00:00Z",
        incident_id="inc-draft-2",
        binding_id=_BINDING_ID,
        deployment_stage="live",
        deployment_plan_id="plan-001",
        capital_pool_id="pool-001",
        persona_capital_binding_id="pcb-persona-alpha-paper",
        artifact_id="artifact-001",
        artifact_version="1.0.0",
        runtime_id="runtime-001",
        trace_id="trace-002",
        root_cause="Draft root cause",
    )

    class _Resp:
        def __init__(self, status: int, body: bytes):
            self.status = status
            self._buf = io.BytesIO(body)

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    memory_payloads = []

    def _urlopen(req, timeout=5.0):
        full_url = req.full_url if hasattr(req, "full_url") else str(req)
        if "postmortems.local" in full_url:
            path = full_url.split("http://postmortems.local", 1)[-1]
            res = client.get(path)
            return _Resp(res.status_code, json.dumps(res.json()).encode("utf-8"))
        if "capital.local" in full_url:
            assert full_url == "http://capital.local/api/bindings/pcb-persona-alpha-paper"
            assert req.get_header("Authorization") == "Bearer fixture-capital-reader-token"
            assert req.get_header("X-tenant-id") == "tenant-alpha"
            return _Resp(
                200,
                json.dumps(
                    {
                        "binding_id": "pcb-persona-alpha-paper",
                        "tenant_id": "tenant-alpha",
                        "capital_pool_id": "pool-001",
                        "persona_id": "persona-real-owner-001",
                        "status": "active",
                    }
                ).encode("utf-8"),
            )
        if "evolution.local" in full_url:
            return _Resp(200, b"[]")
        if "memory.local" in full_url:
            memory_payloads.append(json.loads(req.data.decode("utf-8")))
            return _Resp(200, json.dumps({"created": True}).encode("utf-8"))
        raise AssertionError(f"Unexpected URL: {full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    report = run_learning_feedback_bridge(
        evolution_api_url="http://evolution.local",
        postmortems_api_url="http://postmortems.local",
        capital_api_url="http://capital.local",
        memory_api_url="http://memory.local",
        skip_openclaw_sync=True,
    )
    assert report["processed_postmortems"] == 1
    assert report["written_postmortems"] == ["pm-pub-1"]
    assert report["errors"] == []
    assert len(memory_payloads) == 1
    assert memory_payloads[0]["sponsor_persona_id"] == "persona-real-owner-001"
    assert memory_payloads[0]["contributing_persona_ids"] == ["persona-real-owner-001"]
    assert memory_payloads[0]["tenant_id"] == "tenant-alpha"



# ---------------------------------------------------------------------------
# POSTMORTEM-SKIP-INFRA-DRAFTS-20261125: infra incidents produce no draft;
# old drafts hidden with a count. Rows use real hosted shapes.
# ---------------------------------------------------------------------------

from services.incident.incident import Postmortem  # noqa: E402
from services.postmortems.consumer import build_postmortem_draft_from_incident  # noqa: E402

_SI_CONSUME = "/api/postmortems/consume-resolved-incident"


def _si_inc(incident_id, **kw) -> IncidentCase:
    base = dict(
        incident_id=incident_id, title="t", status=IncidentStatus.RESOLVED.value,
        severity="high", created_at="2026-11-25T06:00:00Z", resolved_at="2026-11-25T06:30:00Z",
        deployment_stage="paper", capital_pool_id="infra-tenant-tenant-dev",
        artifact_id="a", artifact_version="1", runtime_id="r", trace_id="tr",
    )
    base.update(kw)
    return IncidentCase(**base)


def _si_infra_bff(incident_id="inc-infra-bff"):
    return _si_inc(
        incident_id,
        binding_id="infra-subject-tenant-dev-control-plane-bff-reconciliation-_si_drift",
        deployment_plan_id="infra-plan-control-plane-bff",
        persona_capital_binding_id="infra-authority-control-plane-bff",
        incident_cluster_id="infrastructure:tenant-dev:control-plane-bff:downstream_degradation",
        evidence_summary="non_trading_infrastructure_incident=true downstream degradation",
        title="downstream degradation",
    )


def _si_infra_summary_only(incident_id="inc-infra-sum"):
    # classified only through evidence_summary: proves the stored
    # incident_evidence_summary field name is mapped onto the predicate.
    return _si_inc(
        incident_id,
        binding_id="infra-subject-tenant-dev-x",
        deployment_plan_id="infra-plan-x",
        persona_capital_binding_id="infra-authority-x",
        incident_cluster_id="other",
        evidence_summary="non_trading_infrastructure_incident=true",
    )


def _si_monitor_agent(incident_id="agent-finding-1"):
    return _si_inc(
        incident_id,
        binding_id="infra-binding-monitor-agent",
        deployment_plan_id="infra-plan-monitor-agent",
        persona_capital_binding_id="infra-authority-monitor-agent",
        incident_cluster_id="infra-cluster:monitor-agent:agent-finding-1",
        artifact_id="infra-component-agent-finding-1",
        evidence_summary="component_kind=monitor-agent-finding",
    )


def _si_drift(incident_id="inc-_si_drift-1"):
    return _si_inc(
        incident_id, binding_id="binding-1", deployment_plan_id="plan-1",
        persona_capital_binding_id="pcb-1", capital_pool_id="pool-1",
        incident_cluster_id="_si_drift:rolling_drawdown_multiple",
        evidence_summary="Drift threshold breached",
    )


def _si_seed_pm(inc: IncidentCase, status="draft"):
    store._incidents[inc.incident_id] = inc
    pm = build_postmortem_draft_from_incident(inc)
    d = pm.to_dict(); d["status"] = status
    pm = Postmortem.from_dict(d)
    store._postmortems[pm.postmortem_id] = pm
    return pm


@pytest.mark.parametrize("maker", [_si_infra_bff, _si_infra_summary_only, _si_monitor_agent])
def test_infra_incident_skipped_no_draft_and_redelivery_same(maker):
    inc = maker()
    store._incidents[inc.incident_id] = inc
    for _ in range(2):
        r = client.post(_SI_CONSUME, json={"incident_id": inc.incident_id})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["skipped"] is True and body["reason"] == "infrastructure_incident"
    assert store.list_postmortems() == []


def _si_event(incident_id):
    from services.postmortems.test_evochain_003_delivery import _resolved_incident_event
    return _resolved_incident_event(incident_id)


def test_infra_event_delivery_reserves_no_inbox_row_and_redelivery_same(monkeypatch):
    from services.postmortems import main as m
    inc = _si_infra_bff(); store._incidents[inc.incident_id] = inc
    reserved = []
    real = m.inbox_store.reserve
    monkeypatch.setattr(m.inbox_store, "reserve", lambda *a, **k: reserved.append(1) or real(*a, **k))
    ev = _si_event(inc.incident_id)
    for _ in range(2):
        r = client.post(_SI_CONSUME, json={"incident_id": inc.incident_id, "event": ev.to_dict()})
        assert r.status_code == 200, r.text
        assert r.json()["skipped"] is True
    assert reserved == []
    assert store.list_postmortems() == []


def test_existing_postmortem_of_infra_incident_left_unchanged():
    inc = _si_infra_bff(); pm = _si_seed_pm(inc, status="draft")
    before = store.get_postmortem(pm.postmortem_id).to_dict()
    r = client.post(_SI_CONSUME, json={"incident_id": inc.incident_id})
    assert r.status_code == 200 and r.json()["skipped"] is True
    assert store.get_postmortem(pm.postmortem_id).to_dict() == before


def test_drift_incident_still_creates_draft():
    inc = _si_drift(); store._incidents[inc.incident_id] = inc
    r = client.post(_SI_CONSUME, json={"incident_id": inc.incident_id})
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "draft"


def _si_seed_mixed():
    _si_seed_pm(_si_infra_bff("i1")); _si_seed_pm(_si_infra_summary_only("i2")); _si_seed_pm(_si_monitor_agent("agent-2"))
    _si_seed_pm(_si_infra_bff("i-rev"), status="review")
    _si_seed_pm(_si_infra_bff("i-pub"), status="published")
    _si_seed_pm(_si_drift("d1")); _si_seed_pm(_si_drift("d2"))


def test_list_hides_infra_drafts_with_count_and_paging():
    _si_seed_mixed()
    r = client.get("/api/postmortems", params={"page_size": 2})
    b = r.json()
    assert b["total"] == 4 and b["hidden_infrastructure_count"] == 3
    assert len(b["items"]) == 2 and b["next_page_token"] == "2"
    ids = {p["incident_id"] for p in client.get("/api/postmortems", params={"page_size": 50}).json()["items"]}
    assert ids == {"i-rev", "i-pub", "d1", "d2"}  # reviewed/published infra never hidden


def test_list_include_infrastructure_and_incident_filter_show_all():
    _si_seed_mixed()
    b = client.get("/api/postmortems", params={"page_size": 50, "include_infrastructure": "true"}).json()
    assert b["total"] == 7 and b["hidden_infrastructure_count"] == 0
    b = client.get("/api/postmortems", params={"page_size": 50, "incident_id": "i1"}).json()
    assert b["total"] == 1 and b["hidden_infrastructure_count"] == 0


def test_unpaged_list_hides_and_reports_header():
    _si_seed_mixed()
    r = client.get("/api/postmortems")
    assert len(r.json()) == 4 and r.headers["X-Hidden-Infrastructure-Count"] == "3"



class _FakePmOwner:
    """Row-backed owner table: serves the three reads the page query uses."""

    def __init__(self, payloads, stats):
        self.rows = {p["postmortem_id"]: p for p in payloads}
        self.stats = stats
        self.table = "incident.postmortems"

    def list_all_selected(self, columns_sql, **_):
        from services.incident.pg_store import PostgresIncidentStore as S
        self.stats["index_rows"] = len(self.rows)
        return [
            tuple(
                (p.get(f) if f != "incident_evidence_summary" else p.get(f))
                for f in S._PM_INDEX_FIELDS
            )
            for p in self.rows.values()
        ]

    def get(self, record_id):
        self.stats["payload_loads"] = self.stats.get("payload_loads", 0) + 1
        return dict(self.rows[record_id]) if record_id in self.rows else None

    def select_where(self, where, params=(), *, tail_sql=""):
        self.stats["payload_loads"] = self.stats.get("payload_loads", 0) + len(self.rows)
        if where == "payload ->> 'incident_id' = %s":
            return [dict(p) for p in self.rows.values() if p["incident_id"] == params[0]]
        needle = params[0].strip("%").lower()
        return [dict(p) for p in self.rows.values() if needle in str(p).lower()]


def _six_thousand_payloads():
    out = []
    for n in range(6000):
        inc = _si_infra_bff(f"x{n}") if n % 20 else _si_drift(f"x{n}")
        out.append(build_postmortem_draft_from_incident(inc).to_dict())
    return out


def _pg_page_store(payloads, stats):
    from services.incident.pg_store import PostgresIncidentStore

    pg = PostgresIncidentStore.__new__(PostgresIncidentStore)
    pg._postmortem_records = _FakePmOwner(payloads, stats)
    pg._postmortems = {}
    pg._incidents = {}
    pg._refresh_from_disk = lambda: None
    pg._thread_lock = RLock()
    return pg


@pytest.mark.parametrize("backend", ["json", "postgres_projection"])
def test_draft_pages_do_not_attest_tenant_from_header_or_default(backend, tmp_path, monkeypatch):
    """Characterize the legacy read without an authenticated tenant selection."""
    from services.postmortems import main as m

    monkeypatch.setenv("PANTHEON_TENANT_ID", "alpha")
    bindings = {
        key: dict(
            binding_id=key, deployment_mode="paper", plan_id="plan-1",
            capital_pool_id="pool-1", persona_capital_binding_id="pcb-1",
            artifact_id="a", artifact_version="1", runtime_id="r",
            metadata=metadata,
        )
        for key, metadata in (
            ("k1", {"tenant_id": "alpha"}), ("k2", {"tenant_id": "beta"}), ("k3", {}),
        )
    }
    validator = CanonicalReferenceValidator(binding_lookup=SimpleNamespace(get_binding=bindings.get))
    monkeypatch.setattr(m, "reference_validator", validator)
    path = tmp_path / "incidents.json"
    source = IncidentStore(path=path)
    for n, key in enumerate(("k1", "k2", "k3", "k1")):
        incident = replace(_si_drift(f"case-{n}"), binding_id=key)
        validator.validate_incident(incident)
        source.create_incident(incident)
        source.create_postmortem(build_postmortem_draft_from_incident(
            incident, created_at=f"2026-11-26T01:00:0{n}Z",
        ))
    infra = _si_infra_summary_only()
    source.create_incident(infra)
    source.create_postmortem(build_postmortem_draft_from_incident(infra, created_at="2026-11-26T01:00:04Z"))
    reader = IncidentStore(path=path)
    if backend == "postgres_projection":
        reader = _pg_page_store([p.to_dict() for p in reader.list_postmortems()], {})
    monkeypatch.setattr(m, "store", reader)

    params = {"status": "draft", "page_size": 2}
    for headers in ({}, {"X-Tenant-Id": "alpha"}, {"X-Tenant-Id": "beta"}):
        seen = []
        for token, following in (("0", "2"), ("2", None), ("4", None)):
            response = client.get(
                "/api/postmortems", params={**params, "page_token": token}, headers=headers,
            )
            assert response.status_code == 200
            body = response.json()
            assert body["total"] == body["page_info"]["total"] == 4
            assert body["hidden_infrastructure_count"] == 1
            assert response.headers["X-Total-Count"] == "4"
            assert response.headers["X-Hidden-Infrastructure-Count"] == "1"
            assert body["next_page_token"] == body["page_info"]["next_page_token"] == following
            assert response.headers.get("X-Next-Page-Token") == following
            assert body["items"] == body["data"]
            assert len(body["items"]) == (0 if token == "4" else 2)
            assert "X-Tenant-Id" not in response.headers
            assert "tenant_id" not in body and "tenant_id" not in body["page_info"]
            for row in body["items"]:
                assert "tenant_id" not in row
                owner = bindings[row["binding_id"]]["metadata"].get("tenant_id")
                seen.append((row["incident_id"], owner))
        assert seen == [("case-3", "alpha"), ("case-2", None), ("case-1", "beta"), ("case-0", "alpha")]

    # A known binding is an exact filter, even when its drafts span global pages.
    filtered = client.get("/api/postmortems", params={**params, "binding_id": "k1"}).json()
    assert filtered["total"] == 2 and filtered["next_page_token"] is None
    assert [row["incident_id"] for row in filtered["items"]] == ["case-3", "case-0"]


def test_total_exact_at_6000_rows_postgres_backend_without_loading_all_payloads():
    """Hosted dev/staging/production use the Postgres store backend (see evidence.json)."""
    from services.incident.pg_store import PostgresIncidentStore
    from services.postmortems import main as m
    stats = {}
    pg = _pg_page_store(_six_thousand_payloads(), stats)
    original = m.store
    m.store = pg
    try:
        b = client.get("/api/postmortems", params={"page_size": 200, "include_infrastructure": "true"}).json()
        assert b["total"] == 6000 and len(b["items"]) == 200
        assert b["total"] > PostgresIncidentStore.HISTORY_READ_ROW_CAP
        assert stats["payload_loads"] == 200  # only the page's payloads, never the 6000
        stats.clear()
        b = client.get("/api/postmortems", params={"page_size": 200}).json()
        assert b["total"] == 300 and b["hidden_infrastructure_count"] == 5700
        assert stats["payload_loads"] == 200
        stats.clear()
        b = client.get("/api/postmortems", params={"page_size": 5, "q": "x7"}).json()
        assert b["total"] >= 1
    finally:
        m.store = original


def test_total_exact_at_6000_rows_json_backend():
    """Local/hosted-dev default backend is json (docker-compose.yml POSTMORTEM_STORE_BACKEND default)."""
    for pm in _six_thousand_payloads():
        from services.incident.incident import Postmortem
        store._postmortems[pm["postmortem_id"]] = Postmortem.from_dict(pm)
    b = client.get("/api/postmortems", params={"page_size": 200, "include_infrastructure": "true"}).json()
    assert b["total"] == 6000
    b = client.get("/api/postmortems", params={"page_size": 200}).json()
    assert b["total"] == 300 and b["hidden_infrastructure_count"] == 5700


# ---------------------------------------------------------------------------
# Tenant scope and read authorization
# ---------------------------------------------------------------------------

_TENANT_SECRET = "postmortems-tenant-scope-secret-0123456789"


def _tenant_headers(tenant: str, roles=("viewer",)):
    import time
    from services.runtime_auth_inbound import encode_jwt_hs256

    now = int(time.time())
    token = encode_jwt_hs256(
        {"sub": "reader", "roles": list(roles), "tenant_id": tenant, "iat": now, "exp": now + 3600,
         "iss": "pm-test", "aud": "pm-test"},
        secret=_TENANT_SECRET,
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant}


@pytest.fixture(autouse=True)
def _legacy_anonymous_reads(monkeypatch):
    """Pre-existing route tests read anonymously; tenant tests delete this to exercise the secure default."""
    monkeypatch.setenv("POSTMORTEMS_READ_AUTH", "legacy_anonymous")


@pytest.fixture
def strict_auth(monkeypatch):
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_JWT_SECRET", _TENANT_SECRET)
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_JWT_ISSUER", "pm-test")
    monkeypatch.setenv("PANTHEON_POSTMORTEMS_JWT_AUDIENCE", "pm-test")


def _seed_tenant_postmortems():
    ids = {}
    for tenant, inc_id in (("tenant-a", "inc-ta-1"), ("tenant-a", "inc-ta-2"), ("tenant-b", "inc-tb-1")):
        _seed_incident(inc_id)
        payload = {**_PM_PAYLOAD, "postmortem_id": "pm-" + inc_id, "incident_id": inc_id}
        r = client.post("/api/postmortems", json=payload, headers=_tenant_headers(tenant, ("operator",)))
        assert r.status_code == 201, r.text
        assert r.json()["tenant_id"] == tenant
        ids[inc_id] = payload["postmortem_id"]
    # A legacy, unstamped record belongs to no tenant.
    _seed_incident("inc-legacy")
    assert client.post("/api/postmortems", json={**_PM_PAYLOAD, "postmortem_id": "pm-legacy",
                                                 "incident_id": "inc-legacy"}).status_code == 201
    return ids


@pytest.mark.parametrize("backend", ["memory", "postgres_projection"])
@pytest.mark.parametrize("default", [None, "  ", "  configured-tenant  "])
def test_default_tenant_legacy_reads(strict_auth, monkeypatch, backend, default):
    from services.incident.test_postmortem_default_tenant_paging import DEFAULT, _records
    from services.postmortems import main

    monkeypatch.delenv("POSTMORTEMS_READ_AUTH")
    monkeypatch.setenv("PANTHEON_TENANT_ID", DEFAULT)  # No fallback to an unrelated default.
    if default is None:
        monkeypatch.delenv("POSTMORTEMS_DEFAULT_TENANT_ID", raising=False)
    else:
        monkeypatch.setenv("POSTMORTEMS_DEFAULT_TENANT_ID", default)
    enabled = bool(default and default.strip())
    rows = _records()
    stats = {}
    if backend == "postgres_projection":
        reader = _pg_page_store([row.to_dict() for row in rows], stats)
    else:
        reader = IncidentStore()
        reader._postmortems = {row.postmortem_id: row for row in rows}
    reader._incidents = {row.incident_id: _si_drift(row.incident_id) for row in rows}
    monkeypatch.setattr(main, "store", reader)

    for tenant, keys in ((DEFAULT, ["legacy", "own"] if enabled else ["own"]), ("other", ["foreign"])):
        headers = _tenant_headers(tenant)
        for offset in range(len(keys) + 1):
            before = stats.get("payload_loads", 0)
            page = client.get("/api/postmortems", headers=headers, params={
                "status": "draft", "page_size": 1, "page_token": f"offset:{offset}",
            })
            assert page.status_code == 200, page.text
            body = page.json()
            assert body["tenant_id"] == page.headers["X-Tenant-Id"] == tenant
            assert body["total"] == body["page_info"]["total"] == len(keys)
            assert body["hidden_infrastructure_count"] == len(keys)
            assert page.headers["X-Total-Count"] == page.headers["X-Hidden-Infrastructure-Count"] == str(len(keys))
            assert [p["postmortem_id"] for p in body["items"]] == keys[offset:offset + 1]
            token = str(offset + 1) if offset + 1 < len(keys) else None
            assert body["next_page_token"] == body["page_info"]["next_page_token"] == token
            assert page.headers.get("X-Next-Page-Token") == token
            if backend == "postgres_projection":
                assert stats["payload_loads"] - before == len(body["items"])

        for query, expected in (
            ("binding_id=binding", keys),
            ("status=published", []),
            ("q=LEGACY", ["legacy"] if "legacy" in keys else []),
            ("incident_id=inc-legacy-hidden", ["legacy-hidden"] if "legacy" in keys else []),
            ("include_infrastructure=true", [k + "-hidden" for k in keys] + keys),
        ):
            result = client.get("/api/postmortems?" + query, headers=headers)
            assert result.headers["X-Total-Count"] == str(len(expected))
            assert [p["postmortem_id"] for p in result.json()] == expected

        for key in ("legacy", "own", "foreign", "blank"):
            for route in (f"/api/postmortems/{key}", f"/api/postmortems/{key}/operator-payload",
                          f"/api/incidents/inc-{key}/postmortem"):
                response = client.get(route, headers=headers)
                if key in keys:
                    assert response.status_code == 200
                    assert response.headers["X-Tenant-Id"] == tenant
                    assert response.json()["postmortem_id"] == key
                    assert response.json()["tenant_id"] == (None if key == "legacy" else tenant)
                elif route.startswith("/api/incidents/"):
                    assert response.status_code == 200 and response.json() is None
                else:
                    assert response.status_code == 404

    assert client.get("/api/postmortems/legacy", headers={"X-Tenant-Id": DEFAULT}).status_code == 401
    forged = {**_tenant_headers("other"), "X-Tenant-Id": DEFAULT}
    assert client.get("/api/postmortems/legacy", headers=forged).status_code == 403
    assert client.post("/api/postmortems/legacy/status", json={"status": "review"},
                       headers=_tenant_headers(DEFAULT, ("operator",))).status_code == 404
    assert reader.require_postmortem("legacy").tenant_id is None
    assert reader.require_postmortem("legacy").status == "draft"


def test_legacy_anonymous_mode_never_downgrades_a_bearer(strict_auth, monkeypatch):
    from services.incident.test_postmortem_default_tenant_paging import DEFAULT, _records
    from services.postmortems import main

    monkeypatch.setenv("POSTMORTEMS_READ_AUTH", "legacy_anonymous")
    monkeypatch.setenv("POSTMORTEMS_DEFAULT_TENANT_ID", DEFAULT)
    payloads = {row.postmortem_id: row.to_dict() for row in _records()}
    # Both historical encodings occur in JSON projections.
    assert "tenant_id" not in payloads["legacy"]
    payloads["legacy-hidden"]["tenant_id"] = None
    monkeypatch.setattr(main, "store", _pg_page_store(payloads.values(), {}))
    url = "/api/postmortems?status=draft&page_size=20"
    for tenant, expected in ((DEFAULT, ["legacy", "own"]), ("other", ["foreign"])):
        response = client.get(url, headers=_tenant_headers(tenant))
        assert response.status_code == 200
        page = response.json()
        assert page["tenant_id"] == tenant
        assert [row["postmortem_id"] for row in page["items"]] == expected
        assert page["total"] == page["hidden_infrastructure_count"] == len(expected)

    forged = {**_tenant_headers("other"), "X-Tenant-Id": DEFAULT}
    assert client.get(url, headers=forged).status_code == 403
    assert client.get(url, headers={"Authorization": "Bearer invalid"}).status_code == 401


def test_tenant_reads_are_isolated_and_marked(strict_auth):
    ids = _seed_tenant_postmortems()

    a = client.get("/api/postmortems?page_size=50", headers=_tenant_headers("tenant-a"))
    assert a.status_code == 200
    assert {i["postmortem_id"] for i in a.json()["items"]} == {ids["inc-ta-1"], ids["inc-ta-2"]}
    assert a.json()["total"] == 2 == int(a.headers["X-Total-Count"])
    assert a.json()["tenant_id"] == "tenant-a"
    assert {i["tenant_id"] for i in a.json()["items"]} == {"tenant-a"}

    b = client.get("/api/postmortems", headers=_tenant_headers("tenant-b"))
    assert [p["postmortem_id"] for p in b.json()] == [ids["inc-tb-1"]]
    assert b.headers["X-Total-Count"] == "1"

    # Cross-tenant by id, by incident and via operator payload are not found / empty.
    assert client.get(f"/api/postmortems/{ids['inc-ta-1']}", headers=_tenant_headers("tenant-b")).status_code == 404
    assert client.get(f"/api/postmortems/{ids['inc-ta-1']}/operator-payload",
                      headers=_tenant_headers("tenant-b")).status_code == 404
    assert client.get("/api/incidents/inc-ta-1/postmortem", headers=_tenant_headers("tenant-b")).json() is None
    assert client.get(f"/api/postmortems/{ids['inc-ta-1']}", headers=_tenant_headers("tenant-a")).status_code == 200
    # Unstamped legacy rows are invisible to every tenant.
    assert client.get("/api/postmortems/pm-legacy", headers=_tenant_headers("tenant-a")).status_code == 404

    # X-Tenant-Id cannot override the authenticated tenant claim.
    forged = {**_tenant_headers("tenant-b"), "X-Tenant-Id": "tenant-a"}
    assert client.get("/api/postmortems", headers=forged).status_code == 403
    assert client.get("/api/postmortems", headers={"Authorization": "Bearer x", "X-Tenant-Id": "tenant-a"}).status_code == 401
    assert client.get("/api/postmortems", headers={"Authorization": "Bearer nope.bad.sig",
                                                   "X-Tenant-Id": "tenant-a"}).status_code == 401


def test_read_auth_is_required_by_default_with_an_explicit_legacy_opt_out(strict_auth, monkeypatch):
    _seed_tenant_postmortems()
    monkeypatch.delenv("POSTMORTEMS_READ_AUTH", raising=False)
    # Default path: no anonymous cross-tenant read.
    assert client.get("/api/postmortems").status_code == 401
    assert client.get("/api/postmortems/pm-legacy").status_code == 401
    assert client.get("/api/postmortems", headers={"X-Tenant-Id": "tenant-a"}).status_code == 401
    assert client.get("/api/postmortems", headers=_tenant_headers("tenant-a")).status_code == 200
    # A deployment may opt older in-cluster callers back in, explicitly.
    monkeypatch.setenv("POSTMORTEMS_READ_AUTH", "legacy_anonymous")
    assert client.get("/api/postmortems").status_code == 200
    assert client.get("/api/postmortems/pm-legacy").status_code == 200


def test_read_only_roles_cannot_write_and_never_stamp(strict_auth, monkeypatch):
    monkeypatch.delenv("POSTMORTEMS_READ_AUTH", raising=False)
    _seed_incident("inc-ro")
    payload = {**_PM_PAYLOAD, "postmortem_id": "pm-ro", "incident_id": "inc-ro"}
    for role in ("viewer", "view_only", "reviewer"):
        denied = client.post("/api/postmortems", json=payload, headers=_tenant_headers("tenant-a", (role,)))
        assert denied.status_code == 403, (role, denied.status_code)
        assert client.get("/api/postmortems/pm-ro", headers=_tenant_headers("tenant-a")).status_code == 404
    assert client.post("/api/postmortems", json=payload,
                       headers=_tenant_headers("tenant-a", ("operator",))).status_code == 201
    assert client.get("/api/postmortems/pm-ro", headers=_tenant_headers("tenant-a")).status_code == 200


def test_consumed_resolved_incident_draft_is_stamped_with_the_configured_tenant(strict_auth, monkeypatch):
    monkeypatch.setenv("POSTMORTEMS_DEFAULT_TENANT_ID", "tenant-a")
    _seed_incident("inc-consume", status=IncidentStatus.RESOLVED.value,
                   resolved_at="2026-12-22T00:00:00Z")
    r = client.post("/api/postmortems/consume-resolved-incident", json={"incident_id": "inc-consume"})
    assert r.status_code == 201, r.text
    assert r.json()["tenant_id"] == "tenant-a"
    pm_id = r.json()["postmortem_id"]
    assert client.get(f"/api/postmortems/{pm_id}", headers=_tenant_headers("tenant-a")).status_code == 200
    assert client.get(f"/api/postmortems/{pm_id}", headers=_tenant_headers("tenant-b")).status_code == 404


_SINGLE_READS = ("/api/postmortems/pm-inc-ta-1", "/api/postmortems/pm-inc-ta-1/operator-payload",
                 "/api/incidents/inc-ta-1/postmortem")


@pytest.mark.parametrize("path", _SINGLE_READS)
def test_single_reads_mark_their_tenant_and_refuse_anonymous_or_foreign_callers(strict_auth, monkeypatch, path):
    _seed_tenant_postmortems()
    monkeypatch.delenv("POSTMORTEMS_READ_AUTH", raising=False)
    mine = client.get(path, headers=_tenant_headers("tenant-a"))
    assert mine.status_code == 200
    assert mine.headers["X-Tenant-Id"] == mine.json()["tenant_id"] == "tenant-a"
    assert mine.json()["postmortem_id"] == "pm-inc-ta-1"

    foreign = client.get(path, headers=_tenant_headers("tenant-b"))
    if path.startswith("/api/incidents/"):
        # "No postmortem" is this route's 200/null; it is still an answer for the caller's tenant only.
        assert foreign.status_code == 200 and foreign.json() is None
        assert foreign.headers["X-Tenant-Id"] == "tenant-b"
    else:
        assert foreign.status_code == 404
    assert "tenant-a" not in foreign.text
    for headers in ({}, {"X-Tenant-Id": "tenant-a"}):
        denied = client.get(path, headers=headers)
        assert denied.status_code == 401 and "X-Tenant-Id" not in denied.headers


@pytest.mark.parametrize("path", _SINGLE_READS)
def test_legacy_anonymous_single_reads_keep_the_pre_scoping_shape(strict_auth, path):
    _seed_tenant_postmortems()
    for route in (path, path.replace("pm-inc-ta-1", "pm-legacy").replace("inc-ta-1", "inc-legacy")):
        legacy = client.get(route, headers={"X-Tenant-Id": "tenant-a"})
        assert legacy.status_code == 200 and legacy.json()["postmortem_id"]
        assert "tenant_id" not in legacy.json() and "X-Tenant-Id" not in legacy.headers


def test_legacy_anonymous_incident_without_a_postmortem_is_still_null():
    _seed_incident("inc-none")
    missing = client.get("/api/incidents/inc-none/postmortem")
    assert missing.status_code == 200 and missing.json() is None


def test_a_bearer_without_a_tenant_claim_cannot_choose_its_tenant(strict_auth, monkeypatch):
    _seed_tenant_postmortems()
    # An unconfigured deployment falls back to permissive mode, which accepts an unsigned actor:role bearer.
    for name in ("AUTH_MODE", "JWT_SECRET", "JWT_ISSUER", "JWT_AUDIENCE"):
        for prefix in ("POSTMORTEMS", "BFF", "RUNTIME"):
            monkeypatch.delenv(f"PANTHEON_{prefix}_{name}", raising=False)
    headers = {"Authorization": "Bearer anyone:operator", "X-Tenant-Id": "tenant-a"}
    for path in ("/api/postmortems", *_SINGLE_READS):
        denied = client.get(path, headers=headers)
        assert denied.status_code == 403 and "pm-inc-ta-1" not in denied.text, path
    _seed_incident("inc-forged")
    payload = {**_PM_PAYLOAD, "postmortem_id": "pm-forged", "incident_id": "inc-forged"}
    assert client.post("/api/postmortems", json=payload, headers=headers).status_code == 403


# ---------------------------------------------------------------------------
# Compose delivery of the authorization settings (renders config; starts nothing)
# ---------------------------------------------------------------------------

_REPO = Path(__file__).resolve().parents[2]
_AUTH_NAMES = (
    "POSTMORTEMS_DEFAULT_TENANT_ID",
    "PANTHEON_POSTMORTEMS_AUTH_MODE",
    "PANTHEON_POSTMORTEMS_JWT_SECRET",
    "PANTHEON_POSTMORTEMS_JWT_ISSUER",
    "PANTHEON_POSTMORTEMS_JWT_AUDIENCE",
)
_INTERPOLATED = ("docker-compose.yml", "docker-compose.control.yml")
_ENV_FILE = {
    "deploy/staging/docker-compose.staging.yml": "STAGING_SECRETS_ENV_FILE",
    "deploy/production/docker-compose.prod-control.yml": "PROD_SECRETS_ENV_FILE",
}


def _rendered_environments(compose: str, values: dict, tmp_path: Path) -> dict:
    """``docker compose config`` with only ``values`` configured, delivered the way each file takes them."""
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}
    # Values the other services in these files require before anything renders.
    env.update({
        "PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL": "http://adapter.invalid",
        "PANTHEON_OPENCLAW_ADAPTER_SERVICE_TOKEN": "fixture",
        "PANTHEON_PERSONA_SERVICE_TOKEN": "fixture",
    })
    if compose in _ENV_FILE:
        secrets_file = tmp_path / "secrets.env"
        secrets_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        env[_ENV_FILE[compose]] = str(secrets_file)
        required = re.findall(r"\$\{([A-Z0-9_]+):\?", (_REPO / compose).read_text())
        for name in required:
            env.setdefault(name, "18080" if name.endswith("_PORT") else "/fixture")
    else:
        env.update(values)
    result = subprocess.run(
        ["docker", "compose", "--profile", "*", "--env-file", "/dev/null", "-f", str(_REPO / compose),
         "config", "--format", "json"],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    return {name: services[name]["environment"] for name in ("postmortems", "evolution")}


@pytest.mark.parametrize("compose", [*_INTERPOLATED, *_ENV_FILE])
def test_compose_delivers_authorization_settings(compose, tmp_path):
    values = {name: f"fixture-{name.lower()}" for name in _AUTH_NAMES}
    values["EVOLUTION_READ_AUTH_TOKEN"] = "fixture-read-token"
    rendered = _rendered_environments(compose, values, tmp_path)
    for name in _AUTH_NAMES:
        assert rendered["postmortems"][name] == values[name]
    assert rendered["evolution"]["EVOLUTION_READ_AUTH_TOKEN"] == "fixture-read-token"
    assert rendered["postmortems"]["POSTMORTEMS_READ_AUTH"] == "legacy_anonymous"


@pytest.mark.parametrize("compose", [*_INTERPOLATED, *_ENV_FILE])
def test_compose_without_secrets_opens_nothing(compose, tmp_path, monkeypatch):
    rendered = _rendered_environments(compose, {}, tmp_path)
    container = rendered["postmortems"]
    assert not container.get("PANTHEON_POSTMORTEMS_JWT_SECRET")
    assert not rendered["evolution"].get("EVOLUTION_READ_AUTH_TOKEN")

    for name in list(os.environ):
        if name.startswith(("PANTHEON_", "POSTMORTEMS_")):
            monkeypatch.delenv(name)
    for name, value in container.items():
        if name.startswith(("PANTHEON_", "POSTMORTEMS_")) and value is not None:
            monkeypatch.setenv(name, value)
    signed = encode_jwt_hs256(
        {"sub": "x", "roles": ["admin"], "tenant_id": "tenant-a"}, secret="not-the-service-secret"
    )
    for token in (signed, "someone:admin"):
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-a"}
        response = client.get("/api/postmortems", headers=headers)
        assert response.status_code in (401, 403, 500), response.text
