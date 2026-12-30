"""Tests for Human Inbox meeting-derived items (BFF-MEETINGS-VIEWS-R2-20261116 AC4 & AC5).

Verifies that ManagementService.get_human_inbox includes:
1. Meetings ending in REVIEW (`outcome == "REVIEW"` or `status == "REVIEW"`).
2. Due meetings refused for too few participants (`reason == "insufficient_participants"`).
3. Proposals waiting for an operator (`downstream.status` in pending/operator-waiting states).
"""
from __future__ import annotations

import io
import threading
from copy import deepcopy
import json
import statistics
import time
from typing import Any, Dict, List
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from services.control_plane.bff.auth.policy import bff_error, extract_identity, require_read_role
from services.control_plane.bff.core.app_factory import build_bff_app
from services.control_plane.bff.core.owner_reads import (
    OwnerReadContextMiddleware, authorization, management_read_deadline,
    remaining_management_read_budget, selected_tenant,
)
from services.control_plane.bff.governance.service import human_inbox_surface_timeout_seconds
from services.control_plane.bff.management_read_models import create_management_router
from services.control_plane.bff.management_read_models.service import ManagementService, _snapshot_meta
from services.control_plane.bff.models import utc_now
from services.control_plane.bff.meetings import client as meetings_client
from services.control_plane.bff.personas.routes.common import run_management_read
from services.runtime_auth_inbound import encode_jwt_hs256

SECRET = "meetings-human-inbox-r2-test-secret"
SERVICE_TOKEN = "test-only-consultation-inbox-token"

# Existing incident-shaped regression row; retained unchanged for budget tests.
INCIDENT_MEETING = {
    "meeting_id": "mtg-2c016da5651a0dc4",
    "meeting_type": "MT-1",
    "status": "closed",
    "outcome": "REVIEW",
    "chair_persona_id": "persona-2448c7053e33ea48da47",
    "participants": [{"persona_id": "persona-2448c7053e33ea48da47", "role": "chair", "origin": "institutional"}],
    "case_file_items": [
        {"item_id": "facts:pool:persona-2448c7053e33ea48da47:v1"},
        {"item_id": "secret-private-inbox-item", "scope": "private"},
    ],
    "rounds": [
        {
            "round": 1,
            "positions": [
                {
                    "persona_id": "persona-2448c7053e33ea48da47",
                    "is_private": True,
                    "citations": ["secret-private-inbox-pos-ref"],
                }
            ],
        }
    ],
    "synthesis": {
        "proposals": [],
        "outcome": "REVIEW",
        "unreadable_reason": None,
        "summary": "Synthesis empty or unreadable; recorded as REVIEW with no proposal.",
    },
    "operator_review": None,
    "round": 2,
    "created_at": "2026-11-20T17:38:10Z",
    "closed_at": "2026-11-20T17:40:52Z",
}


class _StubReadSurface:
    def list_approval_queue_items(self, **_kwargs: Any) -> List[Dict[str, Any]]:
        return []

    def list_governance_review_queue_items(self, **_kwargs: Any) -> List[Dict[str, Any]]:
        return []

    def list_incidents(self, **_kwargs: Any) -> List[Dict[str, Any]]:
        return []

    def dataset_source(self, _name: str) -> str:
        return "read_store"


def _auth_headers(tenant: str = "tenant-a", *, role: str = "operator") -> Dict[str, str]:
    token = encode_jwt_hs256(
        {"sub": "op-inbox", "roles": [role], "tenant_id": tenant, "exp": 4102444800},
        secret=SECRET,
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant}


@pytest.fixture
def inbox_meetings_stack(monkeypatch: pytest.MonkeyPatch):
    # Each application fixture starts with the empty process memory of a new
    # BFF instance; tests must not inherit a previous caller's successful read.
    if hasattr(meetings_client, "_INBOX_MEETING_SNAPSHOTS"):
        monkeypatch.setattr(meetings_client, "_INBOX_MEETING_SNAPSHOTS", meetings_client.ReadSnapshots(
            entries=64, bytes_limit=8 * 1024 * 1024, ttl=600.0, ttl_limit=600.0,
        ))
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_BFF_JWT_SECRET", SECRET)
    monkeypatch.setenv("PANTHEON_BFF_JWT_ISSUER", "")
    monkeypatch.setenv("PANTHEON_BFF_JWT_AUDIENCE", "")
    monkeypatch.delenv("PANTHEON_BFF_AUTH_STUB", raising=False)
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_CONSULTATION_API_URL", "http://consultation.test")

    state: Dict[str, Any] = {
        "offline": False,
        "owner_calls": [],
        "meetings": [
            {
                "meeting_id": "mtg-review-01",
                "meeting_type": "MT-1",
                "status": "closed",
                "outcome": "REVIEW",
                "chair_persona_id": "persona-alpha",
                "participants": [{"persona_id": "persona-alpha", "role": "chair", "origin": "institutional"}],
                "round": 2,
                "created_at": "2026-11-16T08:00:00Z",
                "closed_at": "2026-11-16T08:10:00Z",
            },
            {
                "meeting_id": "mtg-normal-02",
                "meeting_type": "MT-2",
                "status": "closed",
                "outcome": "PROPOSALS_ISSUED",
                "chair_persona_id": "persona-alpha",
                "participants": [{"persona_id": "persona-alpha", "role": "chair", "origin": "institutional"}],
                "round": 2,
                "created_at": "2026-11-16T07:00:00Z",
                "closed_at": "2026-11-16T07:10:00Z",
            },
        ],
        "proposals": [
            {
                "proposal_id": "prop-wait-01",
                "meeting_id": "mtg-normal-02",
                "kind": "governance_approval",
                "sponsor_persona_id": "persona-alpha",
                "downstream": {
                    "target": "governance_approval",
                    "id": "apv-901",
                    "status": "pending_operator",
                },
            },
            {
                "proposal_id": "prop-done-02",
                "meeting_id": "mtg-normal-02",
                "kind": "research_demand",
                "sponsor_persona_id": "persona-alpha",
                "downstream": {
                    "target": "research_demand",
                    "id": "rd-902",
                    "status": "completed",
                },
            },
        ],
        "catalogue": {
            "types": [
                {
                    "meeting_type": "MT-3",
                    "enabled": True,
                    "cadence": "weekly",
                    "roster_rule": "all_enrolled_trading_personas_plus_red_team",
                    "budget": {"max_participants": 5, "max_rounds": 2, "weekly_limit": 3},
                }
            ],
            "schedule": [
                {
                    "persona_id": "persona-alpha",
                    "meeting_type": "MT-3",
                    "last_run_at": "2026-11-09T09:00:00Z",
                    "next_due_at": "2026-11-16T09:00:00Z",
                }
            ],
            "refusals": [
                {
                    "persona_id": "persona-alpha",
                    "meeting_type": "MT-3",
                    "reason": "insufficient_participants",
                    "at": "2026-11-16T09:00:00Z",
                },
                {
                    "persona_id": "persona-alpha",
                    "meeting_type": "MT-2",
                    "reason": "budget_exhausted",
                    "at": "2026-11-16T09:30:00Z",
                },
            ],
        },
    }

    def transport(req, timeout=5):
        u = urlsplit(req.full_url)
        assert u.hostname == "consultation.test", f"Unexpected host: {req.full_url}"
        state["owner_calls"].append((u.path, parse_qs(u.query)))
        if state["offline"]:
            raise URLError("simulated consultation outage")
        if u.path == "/api/consult/meetings":
            res = io.BytesIO(json.dumps({"items": state["meetings"], "next_cursor": None}).encode("utf-8"))
            res.status = 200
            return res
        if u.path == "/api/consult/meetings/proposals":
            res = io.BytesIO(json.dumps({"items": state["proposals"]}).encode("utf-8"))
            res.status = 200
            return res
        if u.path == "/api/consult/meetings/catalogue":
            res = io.BytesIO(json.dumps(state["catalogue"]).encode("utf-8"))
            res.status = 200
            return res
        raise AssertionError(f"Unexpected path {u.path}")

    monkeypatch.setattr("urllib.request.urlopen", transport)

    store = _StubReadSurface()
    service = ManagementService(get_read_store=lambda: store)
    app = build_bff_app()
    app.include_router(
        create_management_router(
            read_surface=store,
            get_read_store=lambda: store,
            service=service,
            extract_identity=extract_identity,
            require_read_role=require_read_role,
            snapshot_meta=_snapshot_meta,
            utc_now=utc_now,
            bff_error=bff_error,
            run_management_read=run_management_read,
        )
    )
    return TestClient(app), service, state


def test_human_inbox_includes_review_meetings_refused_due_meetings_and_operator_proposals(
    inbox_meetings_stack,
):
    client, _service, _state = inbox_meetings_stack

    resp = client.get("/bff/management/human-inbox", headers=_auth_headers())
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    items = payload["data"]["items"]

    kinds_by_id = {item["id"]: item["kind"] for item in items}
    assert kinds_by_id == {
        "meeting_review:mtg-review-01": "meeting_review",
        "meeting_refusal:refusal-persona-alpha-MT-3-0": "meeting_refusal",
        "meeting_proposal:prop-wait-01": "meeting_proposal",
    }

    review_item = next(i for i in items if i["kind"] == "meeting_review")
    assert review_item["meeting_id"] == "mtg-review-01"
    assert review_item["outcome"] == "REVIEW"
    assert review_item["href"] == "/management/meetings/mtg-review-01"

    refusal_item = next(i for i in items if i["kind"] == "meeting_refusal")
    assert refusal_item["meeting_type"] == "MT-3"
    assert refusal_item["reason"] == "insufficient_participants"
    assert refusal_item["href"] == "/management/meetings?tab=budget"

    proposal_item = next(i for i in items if i["kind"] == "meeting_proposal")
    assert proposal_item["proposal_id"] == "prop-wait-01"
    assert proposal_item["meeting_id"] == "mtg-normal-02"
    assert proposal_item["href"] == "/management/meetings/mtg-normal-02"

    assert payload["data"]["summary"]["meeting_count"] == 3
    assert payload["meta"]["surfaces"]["meetings"]["status"] == "degraded"
    assert payload["meta"]["surfaces"]["meetings"]["surfaces"]["consultation"]["status"] == "ok"
    assert payload["meta"]["surfaces"]["meetings"]["surfaces"]["research"]["reason"] == "research_owner_unconfigured"

    # Filtering by source_type=meeting or specific kind works
    only_review = client.get(
        "/bff/management/human-inbox?source_type=meeting_review",
        headers=_auth_headers(),
    )
    assert only_review.status_code == 200
    assert [i["id"] for i in only_review.json()["data"]["items"]] == ["meeting_review:mtg-review-01"]


def test_human_inbox_degrades_only_meetings_surface_when_consultation_owner_fails(
    inbox_meetings_stack,
):
    client, _service, state = inbox_meetings_stack
    state["offline"] = True

    resp = client.get("/bff/management/human-inbox", headers=_auth_headers())
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["meta"]["partial"] is True
    assert "meetings" in payload["meta"]["degradation"]["contributors"]
    assert payload["meta"]["surfaces"]["meetings"]["status"] == "unavailable"
    assert payload["meta"]["surfaces"]["approval_queue"]["status"] == "ok"


def test_human_inbox_200_meetings_within_budget(inbox_meetings_stack, record_property):
    client, _service, state = inbox_meetings_stack
    state["meetings"] = [
        {
            "meeting_id": f"mtg-{i:03d}",
            "meeting_type": "MT-1",
            "status": "closed",
            "outcome": "REVIEW" if i <= 10 else "PROPOSALS_ISSUED",
            "chair_persona_id": "persona-alpha",
            "participants": [{"persona_id": "persona-alpha", "role": "chair", "origin": "institutional"}],
            "round": 2,
            "created_at": "2026-11-16T08:00:00Z",
            "closed_at": "2026-11-16T08:10:00Z",
        }
        for i in range(1, 201)
    ]

    budget = human_inbox_surface_timeout_seconds()
    t0 = time.perf_counter()
    resp = client.get("/bff/management/human-inbox?page_size=50", headers=_auth_headers())
    elapsed = time.perf_counter() - t0
    assert resp.status_code == 200, resp.text
    # Work stays bounded to one page per collection even with 200 owner rows.
    assert sorted(state["owner_calls"]) == [
        ("/api/consult/meetings", {"limit": ["100"]}),
        ("/api/consult/meetings/catalogue", {}),
        ("/api/consult/meetings/proposals", {}),
    ]
    record_property("human_inbox_200_meetings_seconds", elapsed)
    record_property("human_inbox_surface_budget_seconds", budget)
    assert resp.json()["data"]["summary"]["meeting_count"] == 12


def test_human_inbox_review_meeting_exposes_cause_and_evidence_and_leaves_pending_when_reviewed(
    inbox_meetings_stack,
):
    client, _service, state = inbox_meetings_stack
    state["meetings"] = [
        deepcopy(INCIDENT_MEETING),
        {
            "meeting_id": "mtg-review-specific-02",
            "meeting_type": "MT-2",
            "status": "closed",
            "outcome": "REVIEW",
            "synthesis_unreadable_reason": "model_output_missing",
            "chair_persona_id": "persona-alpha",
            "participants": [{"persona_id": "persona-alpha", "role": "chair", "origin": "institutional"}],
            "evidence_refs": ["facts:lessons:alpha:1"],
            "operator_review": None,
            "round": 2,
            "created_at": "2026-11-21T08:00:00Z",
            "closed_at": "2026-11-21T08:05:00Z",
        },
    ]

    # Before operator review: both REVIEW meetings are pending in Human Inbox with cause & evidence_refs
    before = client.get("/bff/management/human-inbox?source_type=meeting_review", headers=_auth_headers())
    assert before.status_code == 200, before.text
    items_before = {i["meeting_id"]: i for i in before.json()["data"]["items"]}
    assert set(items_before) == {"mtg-2c016da5651a0dc4", "mtg-review-specific-02"}
    assert items_before["mtg-2c016da5651a0dc4"]["unreadable_reason"] == "unknown"
    assert items_before["mtg-2c016da5651a0dc4"]["evidence_refs"] == ["facts:pool:persona-2448c7053e33ea48da47:v1"]
    assert items_before["mtg-review-specific-02"]["unreadable_reason"] == "model_output_missing"
    assert items_before["mtg-review-specific-02"]["evidence_refs"] == ["facts:lessons:alpha:1"]

    # After operator reviews mtg-review-specific-02: it leaves the pending Human Inbox while original REVIEW outcome stays
    state["meetings"][1]["operator_review"] = {
        "status": "reviewed",
        "disposition": "closed_no_proposal",
        "note": "Participants requested more research; closed review without proposal.",
        "reviewed_by": "op-inbox",
        "reviewed_at": "2026-11-21T12:10:00Z",
        "cause": "model_output_missing",
    }

    after = client.get("/bff/management/human-inbox?source_type=meeting_review", headers=_auth_headers())
    assert after.status_code == 200, after.text
    items_after = after.json()["data"]["items"]
    assert [i["meeting_id"] for i in items_after] == ["mtg-2c016da5651a0dc4"]


READ_PATHS = {
    "list_meetings": "/api/consult/meetings",
    "list_proposals": "/api/consult/meetings/proposals",
    "get_catalogue": "/api/consult/meetings/catalogue",
}


@pytest.fixture
def budget_stack(inbox_meetings_stack, monkeypatch):
    client, service, state = inbox_meetings_stack
    client.app.add_middleware(OwnerReadContextMiddleware)
    # Use the existing incident row, including REVIEW synthesis, operator_review
    # and private evidence, rather than a minimal id/status-only fake.
    state["meetings"] = [deepcopy(INCIDENT_MEETING)]
    monkeypatch.delenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", raising=False)
    return client, service, state


def _consultation_surface(payload):
    return payload["meta"]["surfaces"]["meetings"]["surfaces"]["consultation"]


def test_three_owner_reads_share_one_allowance_concurrently(budget_stack, monkeypatch, record_property):
    import urllib.request

    client, _service, state = budget_stack
    # Simulate the full 100-row owner page using the incident's full row shape.
    state["meetings"].extend(
        dict(deepcopy(INCIDENT_MEETING), meeting_id=f"mtg-budget-{index}")
        for index in range(99)
    )
    transport = urllib.request.urlopen
    barrier = threading.Barrier(3)
    calls = []
    latencies = {path: [] for path in READ_PATHS.values()}

    def delayed(req, timeout):
        assert req.get_header("X-pantheon-tenant-id") == "tenant-a"
        assert req.get_header("Authorization") == f"Bearer {SERVICE_TOKEN}"
        assert req.get_header("X-pantheon-service-actor") == "bff:human-inbox"
        assert 0 < timeout <= 0.8
        assert 0 < remaining_management_read_budget() <= 0.8
        calls.append(req.full_url)
        started = time.monotonic()
        # All three transports must enter before any can return. The timeout
        # only prevents a broken concurrency implementation from hanging pytest.
        barrier.wait(timeout=10)
        response = transport(req, timeout=timeout)
        latencies[urlsplit(req.full_url).path].append(time.monotonic() - started)
        return response

    monkeypatch.setattr(urllib.request, "urlopen", delayed)
    elapsed_reads = []
    for _ in range(30):
        started = time.monotonic()
        response = client.get("/bff/management/human-inbox?source_type=meeting&page_size=200", headers=_auth_headers())
        elapsed_reads.append(time.monotonic() - started)
        assert response.status_code == 200, response.text
        surface = _consultation_surface(response.json())
        assert surface["status"] == "ok", surface
        items = response.json()["data"]["items"]
        assert any(item["id"] == "meeting_review:mtg-2c016da5651a0dc4" for item in items)
        assert "secret-private-inbox" not in response.text
    assert len(calls) == 90
    assert set(calls) == {
        "http://consultation.test/api/consult/meetings?limit=100",
        "http://consultation.test/api/consult/meetings/proposals",
        "http://consultation.test/api/consult/meetings/catalogue",
    }
    record_property("local_measurements_json", json.dumps({
        "kind": "local simulated transport; not hosted evidence",
        "calls": 30,
        "owner_reads_seconds": {
            name: {"median": statistics.median(latencies[path]), "max": max(latencies[path]),
                   "count": len(latencies[path])}
            for name, path in READ_PATHS.items()
        },
        "inbox_seconds": {"median": statistics.median(elapsed_reads), "max": max(elapsed_reads)},
    }))


@pytest.mark.parametrize("read_name", READ_PATHS)
@pytest.mark.parametrize("failure", ["socket_timeout", "url_timeout", "deadline"])
def test_each_timeout_names_read_and_retains_successful_items(
    budget_stack, monkeypatch, read_name, failure,
):
    import urllib.request

    client, _service, _state = budget_stack
    transport = urllib.request.urlopen
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    def failing(req, timeout):
        if urlsplit(req.full_url).path == READ_PATHS[read_name]:
            try:
                entered.set()
                if failure == "socket_timeout":
                    raise TimeoutError("timed out")
                if failure == "url_timeout":
                    raise URLError(TimeoutError("timed out"))
                # Deliberately ignore the socket timeout to prove collection is
                # bounded independently, even if a transport returns too late.
                assert release.wait(timeout=10), "late read was never released"
                return transport(req, timeout=timeout)
            finally:
                completed.set()
        return transport(req, timeout=timeout)

    monkeypatch.setattr(urllib.request, "urlopen", failing)
    try:
        response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
        if failure == "deadline":
            # The response must arrive while the transport is still blocked;
            # elapsed wall time under CI load cannot establish this ordering.
            assert entered.is_set()
            assert not release.is_set()
            assert not completed.is_set()
    finally:
        # Collect the deliberately late mock even when a request/assertion fails,
        # before monkeypatch teardown can restore its transport and environment.
        release.set()
        assert completed.wait(timeout=10)
    assert response.status_code == 200, response.text
    surface = _consultation_surface(response.json())
    assert surface["status"] == "degraded", surface
    assert surface["reason"] == f"read_timeout:{read_name}"
    assert surface["reads"][read_name]["reason"] == f"read_timeout:{read_name}"
    ids = {item["id"] for item in response.json()["data"]["items"]}
    if read_name == "list_meetings":
        assert "meeting_review:mtg-2c016da5651a0dc4" not in ids
        assert "meeting_proposal:prop-wait-01" in ids
        assert "meeting_refusal:refusal-persona-alpha-MT-3-0" in ids
    else:
        assert "meeting_review:mtg-2c016da5651a0dc4" in ids
    assert "secret-private-inbox" not in response.text


@pytest.mark.parametrize("read_name", ["list_proposals", "get_catalogue"])
def test_secondary_owner_outage_keeps_incident_review(budget_stack, monkeypatch, read_name):
    import urllib.request

    client, _service, _state = budget_stack
    transport = urllib.request.urlopen

    def failing(req, timeout):
        if urlsplit(req.full_url).path == READ_PATHS[read_name]:
            raise URLError("connection refused")
        return transport(req, timeout=timeout)

    monkeypatch.setattr(urllib.request, "urlopen", failing)
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    surface = _consultation_surface(response.json())
    assert surface["status"] == "degraded"
    assert surface["reason"] == f"consultation_owner_unavailable:{read_name}"
    assert any(item["id"] == "meeting_review:mtg-2c016da5651a0dc4"
               for item in response.json()["data"]["items"])


def test_exhausted_parent_budget_names_all_three_reads(budget_stack):
    token = management_read_deadline.set(time.monotonic() - 1)
    try:
        with meetings_client._inbox_owner_budget():
            results, surface = meetings_client._read_inbox_consultation("tenant-a")
    finally:
        management_read_deadline.reset(token)
    assert results == {}
    assert surface["status"] == "unavailable"
    assert {row["reason"] for row in surface["reads"].values()} == {
        f"read_timeout:{name}" for name in READ_PATHS
    }


@pytest.mark.parametrize("configured,expected", [("10", 1.0), ("1.1", 1.0), ("0.5", 0.5)])
def test_surface_cap_unchanged_and_parallel_owners_share_former_phases(monkeypatch, configured, expected):
    monkeypatch.setenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", configured)
    assert human_inbox_surface_timeout_seconds() == expected
    with meetings_client._inbox_owner_budget():
        assert 0 < remaining_management_read_budget() <= expected * 0.8


def test_consultation_capacity_is_bounded_and_reported(budget_stack, monkeypatch):
    client, _service, _state = budget_stack
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(meetings_client, "_INBOX_CONSULTATION_SLOTS", slots)
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    surface = _consultation_surface(response.json())
    assert surface["status"] == "unavailable"
    assert {row["reason"] for row in surface["reads"].values()} == {
        f"owner_read_capacity_exhausted:{name}" for name in READ_PATHS
    }


def test_secondary_auth_denial_does_not_publish_partial_consultation_data(budget_stack, monkeypatch):
    import urllib.request

    client, _service, _state = budget_stack
    transport = urllib.request.urlopen

    def denied(req, timeout):
        if urlsplit(req.full_url).path == READ_PATHS["list_proposals"]:
            raise HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b'{}'))
        return transport(req, timeout=timeout)

    monkeypatch.setattr(urllib.request, "urlopen", denied)
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    surface = _consultation_surface(response.json())
    assert surface["status"] == "denied"
    assert surface["reason"] == "consultation_owner_http_403:list_proposals"
    assert response.json()["data"]["items"] == []


def test_owner_pagination_remains_degraded_and_preserves_available_items(budget_stack, monkeypatch):
    client, _service, _state = budget_stack
    original = meetings_client.MeetingsOwnerClient.list_meetings

    def paged(self, **kwargs):
        return dict(original(self, **kwargs), next_cursor="next-owner-page")

    monkeypatch.setattr(meetings_client.MeetingsOwnerClient, "list_meetings", paged)
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    surface = _consultation_surface(response.json())
    assert surface["status"] == "degraded"
    assert surface["reason"] == "owner_page_has_more"
    assert surface["next_cursor"] == "next-owner-page"
    assert any(item["id"] == "meeting_review:mtg-2c016da5651a0dc4"
               for item in response.json()["data"]["items"])


@pytest.fixture
def parallel_owners_stack(budget_stack, monkeypatch):
    import urllib.request
    # Reuse the full owner-contract ticket (meeting_action, input_request,
    # revision and lifecycle fields), alongside the actual incident meeting.
    from services.control_plane.bff.tests.test_meeting_action_human_response import ticket

    client, service, state = budget_stack
    monkeypatch.setenv("PANTHEON_RESEARCH_ORCHESTRATOR_API_URL", "http://research.test")
    transport = urllib.request.urlopen
    controls = {"blocked_owners": set(), "release": {
                    "consultation": threading.Event(), "research": threading.Event()},
                "events": [], "barrier": None, "research_status": 200,
                "research_next_page": None, "budget_starts": [],
                "finish_after_owner": None, "fast_finished": threading.Event()}
    order_lock = threading.Lock()
    order = 0
    fast_finished = 0

    def budget_start():
        started = time.monotonic()
        controls["budget_starts"].append(started)
        return started

    # Observe the clock read that creates the budget without patching the
    # process-wide time module or changing production deadline calculation.
    monkeypatch.setattr(meetings_client, "time", SimpleNamespace(monotonic=budget_start))

    def delayed(req, timeout):
        nonlocal order, fast_finished
        url = urlsplit(req.full_url)
        owner = "research" if url.hostname == "research.test" else "consultation"
        if owner == "research":
            assert url.path == "/api/research/tickets"
            assert parse_qs(url.query) == {"meeting_linked": ["true"],
                                          "human_actionable": ["true"], "page_size": ["100"]}
            assert req.get_header("Authorization") == _auth_headers(role=controls.get("role", "operator"))["Authorization"]
            assert req.get_header("X-tenant-id") == "tenant-a"
        else:
            assert req.get_header("Authorization") == f"Bearer {SERVICE_TOKEN}"
            assert req.get_header("X-pantheon-tenant-id") == "tenant-a"
        event = {"owner": owner, "path": url.path, "start": time.monotonic(),
                 "deadline": management_read_deadline.get(), "timeout": timeout,
                 "finished": threading.Event()}
        with order_lock:
            order += 1
            event["start_order"] = order
            controls["events"].append(event)
        try:
            if controls["barrier"] is not None:
                controls["barrier"].wait(timeout=10)
            if owner in controls["blocked_owners"]:
                assert controls["release"][owner].wait(timeout=10), "late owner was never released"
            if owner == controls["finish_after_owner"]:
                assert controls["fast_finished"].wait(timeout=10)
            if owner == "consultation":
                return transport(req, timeout=timeout)
            if controls["research_status"] != 200:
                raise HTTPError(req.full_url, controls["research_status"], "Owner error", {},
                                io.BytesIO(b'{"detail":"research owner error"}'))
            response = io.BytesIO(json.dumps({"data": [ticket()], "page_info": {
                "next_page_token": controls["research_next_page"]}}).encode())
            response.status = 200
            return response
        finally:
            with order_lock:
                order += 1
                event["end_order"] = order
                if controls["finish_after_owner"] and owner != controls["finish_after_owner"]:
                    fast_finished += 1
                    if fast_finished == (1 if owner == "research" else 3):
                        controls["fast_finished"].set()
            event["end"] = time.monotonic()
            event["finished"].set()

    monkeypatch.setattr(urllib.request, "urlopen", delayed)
    try:
        yield client, service, state, controls
    finally:
        # Release on failure too, then collect before monkeypatch teardown.
        for release in controls["release"].values():
            release.set()
        for event in controls["events"]:
            assert event["finished"].wait(timeout=10)


def _assert_owner_items(response, *, review=True, action=True):
    ids = {item["id"] for item in response.json()["data"]["items"]}
    assert ("meeting_review:mtg-2c016da5651a0dc4" in ids) is review
    assert ("meeting_action:rt-action-" + "a" * 32 in ids) is action
    assert "secret-private-inbox" not in response.text


@pytest.mark.parametrize("slow_owner", ["consultation", "research"])
def test_two_owners_start_together_with_identical_deadline(
    parallel_owners_stack, slow_owner, record_property,
):
    client, _, _, controls = parallel_owners_stack
    controls["finish_after_owner"] = slow_owner
    # All three consultation GETs and Research must enter before any returns.
    controls["barrier"] = threading.Barrier(4)
    started = time.monotonic()
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    elapsed = time.monotonic() - started
    assert response.status_code == 200, response.text
    surface = response.json()["meta"]["surfaces"]["meetings"]
    assert surface["status"] == "ok", surface
    _assert_owner_items(response)
    events = controls["events"]
    assert len(events) == 4
    assert len({e["deadline"] for e in events}) == 1
    assert max(e["start_order"] for e in events) < min(e["end_order"] for e in events)
    assert {e["deadline"] for e in events} == {controls["budget_starts"][0] + 0.8}
    fast = [e for e in events if e["owner"] != slow_owner]
    slow = [e for e in events if e["owner"] == slow_owner]
    assert max(e["end_order"] for e in fast) < min(e["end_order"] for e in slow)
    for event in events:
        assert 0 < event["timeout"] <= 0.8
    record_property("parallel_owner_measurements_json", json.dumps({
        "kind": "local simulated HTTP transport; not hosted evidence", "slow_owner": slow_owner,
        "inbox_seconds": elapsed,
        "events": [{k + "_seconds" if k in {"start", "end", "deadline"} else k:
                    v - started if k in {"start", "end", "deadline"} else v
                    for k, v in e.items() if k != "finished"} for e in events],
    }))


@pytest.mark.parametrize("configured", ["0.3", "0.6", "10"])
def test_both_late_owners_finish_contributor_inside_surface_cap(
    parallel_owners_stack, monkeypatch, configured,
):
    client, _, _, controls = parallel_owners_stack
    monkeypatch.setenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", configured)
    cap = human_inbox_surface_timeout_seconds()
    controls["blocked_owners"] = {"consultation", "research"}
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    assert len(controls["events"]) == 4
    assert all(not e["finished"].is_set() for e in controls["events"])
    assert all(not release.is_set() for release in controls["release"].values())
    assert {e["deadline"] for e in controls["events"]} == {
        controls["budget_starts"][0] + cap * 0.8}
    surface = response.json()["meta"]["surfaces"]["meetings"]
    assert surface["surfaces"]["research"]["reason"] == "read_timeout:list_research_ticket_page"
    assert {r["reason"] for r in surface["surfaces"]["consultation"]["reads"].values()} == {
        f"read_timeout:{name}" for name in READ_PATHS}
    assert len({e["deadline"] for e in controls["events"]}) == 1
    _assert_owner_items(response, review=False, action=False)
    # Late completions must not mutate the response snapshot.
    snapshot = response.json()
    for release in controls["release"].values():
        release.set()
    for event in controls["events"]:
        assert event["finished"].wait(timeout=10)
    assert response.json() == snapshot


@pytest.mark.parametrize("slow_owner", ["consultation", "research"])
def test_one_late_owner_retains_other_owner_items(parallel_owners_stack, monkeypatch, slow_owner):
    client, _, _, controls = parallel_owners_stack
    monkeypatch.setenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", "0.4")
    controls["blocked_owners"] = {slow_owner}
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    surface = response.json()["meta"]["surfaces"]["meetings"]
    assert surface["status"] == "degraded", surface
    fast_owner = "research" if slow_owner == "consultation" else "consultation"
    assert surface["surfaces"][fast_owner]["status"] == "ok"
    assert surface["surfaces"][slow_owner]["status"] == "unavailable"
    assert all(not e["finished"].is_set() for e in controls["events"] if e["owner"] == slow_owner)
    _assert_owner_items(response, review=slow_owner != "consultation", action=slow_owner != "research")


@pytest.mark.parametrize("research_status", [401, 403, 503])
def test_research_error_keeps_consultation_review(parallel_owners_stack, research_status):
    client, _, _, controls = parallel_owners_stack
    controls["research_status"] = research_status
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    research = response.json()["meta"]["surfaces"]["meetings"]["surfaces"]["research"]
    assert research["status"] == ("denied" if research_status in {401, 403} else "unavailable")
    assert research["status_code"] == research_status
    assert research["reason"] == "research owner error"
    _assert_owner_items(response, action=False)


def test_research_capacity_is_bounded_without_hiding_consultation(parallel_owners_stack, monkeypatch):
    client, _, _, controls = parallel_owners_stack
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(meetings_client, "_INBOX_RESEARCH_SLOTS", slots)
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    research = response.json()["meta"]["surfaces"]["meetings"]["surfaces"]["research"]
    assert research["reason"] == "owner_read_capacity_exhausted:list_research_ticket_page"
    assert all(e["owner"] == "consultation" for e in controls["events"])
    assert meetings_client._INBOX_RESEARCH_EXECUTOR._max_workers == 4
    _assert_owner_items(response, action=False)


def test_research_pagination_is_preserved(parallel_owners_stack):
    client, _, _, controls = parallel_owners_stack
    controls["research_next_page"] = "opaque-owner-next"
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert response.status_code == 200, response.text
    research = response.json()["meta"]["surfaces"]["meetings"]["surfaces"]["research"]
    assert research["status"] == "degraded"
    assert research["reason"] == "owner_page_has_more"
    assert research["page_info"]["next_page_token"] == "opaque-owner-next"
    _assert_owner_items(response)


@pytest.mark.parametrize("parent_seconds", [-1, 0.15])
def test_common_owner_deadline_never_extends_parent(parallel_owners_stack, parent_seconds):
    _, _, _, controls = parallel_owners_stack
    controls["blocked_owners"] = {"consultation", "research"}
    parent_deadline = time.monotonic() + parent_seconds
    tokens = [
        (authorization, authorization.set(_auth_headers()["Authorization"])),
        (selected_tenant, selected_tenant.set("tenant-a")),
        (management_read_deadline, management_read_deadline.set(parent_deadline)),
    ]
    try:
        items, surface = meetings_client.read_human_inbox_meeting_items(
            "2026-11-28T16:00:00Z", tenant_id="tenant-a",
        )
        assert management_read_deadline.get() == parent_deadline
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)
    assert items == []
    assert surface["surfaces"]["research"]["reason"] == "read_timeout:list_research_ticket_page"
    if parent_seconds < 0:
        assert controls["events"] == []
    else:
        assert len(controls["events"]) == 4
        assert {e["deadline"] for e in controls["events"]} == {parent_deadline}
        assert all(not e["finished"].is_set() for e in controls["events"])
        assert all(not release.is_set() for release in controls["release"].values())


def test_late_research_retains_slot_until_finished_then_reuses_it(parallel_owners_stack, monkeypatch):
    client, _, _, controls = parallel_owners_stack
    monkeypatch.setenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", "0.3")
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(meetings_client, "_INBOX_RESEARCH_SLOTS", slots)
    controls["blocked_owners"] = {"research"}
    first = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert first.status_code == 200, first.text
    assert first.json()["meta"]["surfaces"]["meetings"]["surfaces"]["research"]["reason"] == (
        "read_timeout:list_research_ticket_page")
    assert not slots.acquire(blocking=False)
    second = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert second.status_code == 200, second.text
    assert second.json()["meta"]["surfaces"]["meetings"]["surfaces"]["research"]["reason"] == (
        "owner_read_capacity_exhausted:list_research_ticket_page")
    research_events = [e for e in controls["events"] if e["owner"] == "research"]
    assert len(research_events) == 1
    assert not research_events[0]["finished"].is_set()
    controls["release"]["research"].set()
    assert research_events[0]["finished"].wait(timeout=10)
    # Transport completion precedes the future callback by a few instructions.
    assert slots.acquire(timeout=10)
    slots.release()
    controls["blocked_owners"] = set()
    third = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    assert third.status_code == 200, third.text
    assert third.json()["meta"]["surfaces"]["meetings"]["surfaces"]["research"]["status"] == "ok"
    _assert_owner_items(third)


def _meeting_surface(response):
    assert response.status_code == 200, response.text
    return response.json()["meta"]["surfaces"]["meetings"]


def _force_contributor_timeout(service, monkeypatch):
    def readers(*args, **kwargs):
        def timed_out():
            raise TimeoutError("meetings contributor timed out")
        return {"meetings": timed_out}
    monkeypatch.setattr(service, "_human_inbox_contributor_readers", readers)


@pytest.mark.parametrize("prewarm", [False, True])
@pytest.mark.parametrize("role", ["operator", "viewer"])
def test_action_detail_skips_consultation_even_when_projection_stalls(
    parallel_owners_stack, monkeypatch, prewarm, role,
):
    client, _, _, controls = parallel_owners_stack
    controls["role"] = role
    headers = _auth_headers(role=role)
    path = "/bff/management/human-inbox"
    if prewarm:
        listing = client.get(path + "?source_type=meeting_action", headers=headers)
        assert _meeting_surface(listing)["status"] == "ok"
        assert sum(e["owner"] == "consultation" for e in controls["events"]) == 3
        controls["events"].clear()

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def stalled(**kwargs):
        entered.set()
        try:
            assert release.wait(timeout=5)
            return []
        finally:
            finished.set()

    def detail(suffix):
        response = client.get(path + "/meeting_action%3Art-action-" + suffix * 32, headers=headers)
        research, = controls["events"]
        assert research["owner"] == "research" and research["end"] < research["deadline"]
        assert not entered.is_set()
        controls["events"].clear()
        return response

    monkeypatch.setattr(meetings_client, "project_human_inbox_meeting_items", stalled)
    try:
        assert detail("b").status_code == 404
        response = detail("a")
        surface = _meeting_surface(response)
        item = response.json()["data"]
        assert item["id"] == "meeting_action:rt-action-" + "a" * 32
        assert item["can_respond"] is (role == "operator")
        assert item["response_action"] == "provide_input" and item["revision"] == 3
        assert surface["status"] == "ok" and set(surface["surfaces"]) == {"research"}
        if prewarm:
            assert listing.json()["data"]["items"] == [item]
    finally:
        release.set()
        if entered.is_set():
            assert finished.wait(timeout=5)


@pytest.mark.parametrize("failure", ["denied", "unavailable", "more", "timeout"])
def test_action_detail_incomplete_research_cannot_prove_absence(
    parallel_owners_stack, monkeypatch, failure,
):
    client, service, _, controls = parallel_owners_stack
    path = "/bff/management/human-inbox"
    first = client.get(path + "?source_type=meeting", headers=_auth_headers())
    _assert_owner_items(first)
    controls["events"].clear()
    if failure == "timeout":
        _force_contributor_timeout(service, monkeypatch)
    elif failure == "more":
        controls["research_next_page"] = "more"
    else:
        controls["research_status"] = 403 if failure == "denied" else 503

    def detail(suffix):
        return client.get(path + "/meeting_action:rt-action-" + suffix * 32, headers=_auth_headers())

    missing = detail("b")
    assert missing.status_code == 503
    assert missing.json()["error"]["details"]["precondition_failed"] == "human_inbox_partial_read"
    if failure == "denied":
        # Denial on a miss must also invalidate the earlier authorized hit.
        controls["research_status"] = 503
        denied = detail("a")
        assert denied.status_code == 503 and "Licensed observations" not in denied.text
    else:
        found = detail("a")
        surface = _meeting_surface(found)
        assert found.json()["meta"]["partial"] is True
        assert set(surface["surfaces"]) == {"research"}
        research = surface["surfaces"]["research"]
        if failure == "more":
            assert research["reason"] == "owner_page_has_more" and "staleness" not in research
        else:
            assert research["staleness"]["served_from"] == "cache"
    assert [e["owner"] for e in controls["events"]] == ([] if failure == "timeout" else ["research"] * 2)


def test_last_good_complete_read_then_contributor_timeout(parallel_owners_stack, monkeypatch):
    client, service, _, _ = parallel_owners_stack
    first = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    _assert_owner_items(first)
    first_surface = _meeting_surface(first)
    _force_contributor_timeout(service, monkeypatch)
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    # Real incident REVIEW row plus full owner-contract Research ticket survive.
    _assert_owner_items(response)
    surface = _meeting_surface(response)
    assert surface["status"] == "degraded"
    assert surface["reason"] == "read_timeout"
    assert surface["staleness"]["served_from"] == "cache"
    for owner in ("consultation", "research"):
        assert surface["surfaces"][owner]["staleness"] == {
            "served_from": "cache", "last_known_at": first_surface["surfaces"][owner]["snapshot_at"]}
    assert surface["staleness"]["last_known_at"] == min(
        first_surface["surfaces"][owner]["snapshot_at"] for owner in ("consultation", "research"))
    assert response.json()["meta"]["partial"] is True


def test_last_good_research_timeout_keeps_fresh_consultation(parallel_owners_stack, monkeypatch):
    client, _, state, controls = parallel_owners_stack
    first = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    _assert_owner_items(first)
    first_surface = _meeting_surface(first)
    # A resolved consultation row must disappear on a successful fresh read,
    # while only the slow Research owner borrows its prior complete read.
    state["meetings"][0]["operator_review"] = {
        "status": "reviewed", "note": "Acknowledged", "reviewed_by": "op-inbox",
        "reviewed_at": "2026-12-02T23:00:00Z"}
    controls["blocked_owners"] = {"research"}
    monkeypatch.setenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", "0.3")
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    _assert_owner_items(response, review=False)
    surface = _meeting_surface(response)
    assert surface["status"] == "degraded"
    assert surface["surfaces"]["consultation"]["status"] == "ok"
    assert "staleness" not in surface["surfaces"]["consultation"]
    assert surface["surfaces"]["research"]["reason"] == "read_timeout:list_research_ticket_page"
    assert surface["staleness"] == {
        "served_from": "cache", "last_known_at": first_surface["surfaces"]["research"]["snapshot_at"]}


@pytest.mark.parametrize("expired", [False, True])
def test_last_good_window_and_empty_timeout_metadata(parallel_owners_stack, monkeypatch, expired):
    client, service, _, _ = parallel_owners_stack
    clock = [1000.0]
    pool = meetings_client._INBOX_MEETING_SNAPSHOTS
    monkeypatch.setattr(pool, "clock", lambda: clock[0])
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()))
    clock[0] += 601 if expired else 599
    _force_contributor_timeout(service, monkeypatch)
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    _assert_owner_items(response, review=not expired, action=not expired)
    surface = _meeting_surface(response)
    assert surface["staleness"]["served_from"] == ("unavailable" if expired else "cache")
    if expired:
        assert surface["staleness"]["last_known_at"] is None
        assert len(pool.entries) == 0
    else:
        clock[0] += 2  # A cache hit at age 599 cannot extend the window.
        later = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
        _assert_owner_items(later, review=False, action=False)
        assert _meeting_surface(later)["staleness"]["last_known_at"] is None
        assert len(pool.entries) == 0


@pytest.mark.parametrize("changed", ["tenant", "actor", "roles", "credential"])
def test_last_good_scope_isolation(parallel_owners_stack, monkeypatch, changed):
    client, service, _, _ = parallel_owners_stack
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()))
    _force_contributor_timeout(service, monkeypatch)
    claims = {"sub": "op-inbox", "roles": ["operator"], "tenant_id": "tenant-a", "exp": 4102444800}
    if changed == "tenant":
        claims["tenant_id"] = "tenant-b"
    elif changed == "actor":
        claims["sub"] = "another-operator"
    elif changed == "roles":
        claims["roles"] = ["viewer"]
    else:
        claims["exp"] -= 1
    headers = {"Authorization": "Bearer " + encode_jwt_hs256(claims, secret=SECRET),
               "X-Tenant-Id": claims["tenant_id"]}
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=headers)
    # Consultation is tenant-only; Research is caller/role/credential scoped.
    _assert_owner_items(response, review=changed != "tenant", action=False)


def test_last_good_consultation_failed_collection_reuses_complete_owner(budget_stack, monkeypatch):
    import urllib.request
    client, _, _ = budget_stack
    first = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    stamp = _consultation_surface(first.json())["snapshot_at"]
    transport = urllib.request.urlopen
    def failed(req, timeout):
        if urlsplit(req.full_url).path == READ_PATHS["list_proposals"]:
            raise URLError(TimeoutError("list_proposals"))
        return transport(req, timeout=timeout)
    monkeypatch.setattr(urllib.request, "urlopen", failed)
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    _assert_owner_items(response, action=False)
    surface = _consultation_surface(response.json())
    assert surface["reason"] == "read_timeout:list_proposals"
    assert surface["staleness"] == {"served_from": "cache", "last_known_at": stamp}


def test_last_good_snapshot_fifo_cap_bytes_and_existing_ttl(parallel_owners_stack, record_property):
    client, _, _, _ = parallel_owners_stack
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()))
    pool = meetings_client._INBOX_MEETING_SNAPSHOTS
    samples = {key[1]: deepcopy(value) for key, (_, value, _) in pool.entries.items()}
    one_meeting = samples["consultation"]
    # Measure 100 complete projected rows per owner using real row shapes.
    from services.control_plane.bff.core.owner_reads import _snapshot_size
    samples = {owner: {**value, "items": [dict(deepcopy(value["items"][0]),
        id=f"{owner}:{index}") for index in range(100)]} for owner, value in samples.items()}
    measurements = {owner: {"json_bytes": len(json.dumps(value).encode()),
                           "charged_bytes": _snapshot_size((("tenant-a", owner, None), value))}
                    for owner, value in samples.items()}
    record_property("snapshot_sizes_json", json.dumps(measurements))
    pool.clear()
    for index in range(64):
        pool.remember((f"tenant-{index}", "consultation", None), deepcopy(one_meeting))
    oldest = ("tenant-0", "consultation", None)
    assert len(pool.entries) == 64
    assert pool.lookup(oldest) is not None  # Hit must not change oldest-first eviction.
    pool.remember(("tenant-64", "consultation", None), deepcopy(one_meeting))
    assert pool.lookup(oldest) is None
    assert len(pool.entries) == 64
    assert pool.bytes <= pool.bytes_limit == 8 * 1024 * 1024
    small = meetings_client.ReadSnapshots(entries=64, bytes_limit=1024, ttl=600, ttl_limit=600)
    small.remember(oldest, samples["consultation"])
    assert small.lookup(oldest) is None  # Oversized entry is never retained.
    # At full row size the byte cap may evict before the count cap.
    pool.clear()
    for index in range(65):
        pool.remember((f"tenant-{index}", "consultation", None), deepcopy(samples["consultation"]))
    assert 0 < len(pool.entries) <= 64
    assert pool.bytes <= pool.bytes_limit
    assert meetings_client.ReadSnapshots(ttl=600).ttl == 30
    assert meetings_client.ReadSnapshots().ttl == 10
    clock = [1500.0]
    slow_copy = meetings_client.ReadSnapshots(ttl=600, ttl_limit=600, clock=lambda: clock[0])
    slow_copy.remember(oldest, one_meeting, started_at=1000.0)
    assert slow_copy.lookup(oldest) is not None
    clock[0] = 1601.0
    assert slow_copy.lookup(oldest) is None  # Copy time cannot extend snapshot age.


def test_pending_contributor_uses_cache_without_waiting_for_late_result(parallel_owners_stack, monkeypatch):
    client, service, _, _ = parallel_owners_stack
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()))
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    def readers(*args, **kwargs):
        def pending():
            entered.set()
            try:
                assert release.wait(timeout=10)
                return [], {"status": "ok"}
            finally:
                finished.set()
        return {"meetings": pending}
    monkeypatch.setattr(service, "_human_inbox_contributor_readers", readers)
    monkeypatch.setenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", "0.2")
    try:
        response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
        assert entered.is_set() and not finished.is_set()
        _assert_owner_items(response)
        assert _meeting_surface(response)["reason"] == "read_timeout"
        frozen = response.json()
    finally:
        release.set()
        assert finished.wait(timeout=10)
    assert response.json() == frozen


@pytest.mark.parametrize("status", [401, 403])
def test_research_denial_invalidates_last_good_scope(parallel_owners_stack, monkeypatch, status):
    client, service, _, controls = parallel_owners_stack
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()))
    controls["research_status"] = status
    response = client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers())
    _assert_owner_items(response, action=False)
    assert _meeting_surface(response)["surfaces"]["research"]["status"] == "denied"
    _force_contributor_timeout(service, monkeypatch)
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()), action=False)


def test_successful_empty_owner_read_replaces_old_pending_rows(parallel_owners_stack, monkeypatch):
    client, service, state, _ = parallel_owners_stack
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()))
    state.update(meetings=[], proposals=[], catalogue={"types": [], "schedule": [], "refusals": []})
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()), review=False)
    _force_contributor_timeout(service, monkeypatch)
    _assert_owner_items(client.get("/bff/management/human-inbox?source_type=meeting", headers=_auth_headers()), review=False)


@pytest.mark.parametrize("prewarm", [False, True])
def test_ready_research_survives_late_consultation_projection(
    parallel_owners_stack, monkeypatch, prewarm,
):
    client, service, state, controls = parallel_owners_stack
    path = "/bff/management/human-inbox?source_type=meeting&page_size=200"
    if prewarm:
        controls["research_status"] = 503
        first = client.get(path, headers=_auth_headers())
        _assert_owner_items(first, action=False)
        stamp = _consultation_surface(first.json())["snapshot_at"]
        controls["research_status"] = 200
        controls["events"].clear()

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    project = meetings_client.project_human_inbox_meeting_items

    def paused(**kwargs):
        entered.set()
        try:
            assert release.wait(timeout=10)
            return project(**kwargs)
        finally:
            finished.set()

    monkeypatch.setenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", "0.4")
    monkeypatch.setattr(meetings_client, "project_human_inbox_meeting_items", paused)
    try:
        response = client.get(path, headers=_auth_headers())
        assert entered.is_set() and not finished.is_set()
        assert len(controls["events"]) == 4
        research, = [e for e in controls["events"] if e["owner"] == "research"]
        assert research["finished"].is_set() and research["end"] < research["deadline"]
        _assert_owner_items(response, review=prewarm)
        action, = [row for row in response.json()["data"]["items"] if row["kind"] == "meeting_action"]
        assert action["ticket_id"] == action["source_id"] == "rt-action-" + "a" * 32
        assert action["revision"] == 3 and action["can_respond"] is True
        assert action["links"]["ticket"] == "/api/v1/research/tickets/" + action["ticket_id"]
        surface = _meeting_surface(response)
        assert response.json()["meta"]["partial"] is True and surface["status"] == "degraded"
        fresh = surface["surfaces"]["research"]
        assert fresh["status"] == "ok" and "staleness" not in fresh
        slow = surface["surfaces"]["consultation"]
        assert slow["reason"] == "read_timeout:project_human_inbox_meeting_items"
        assert all(row["status"] == "ok" for row in slow["reads"].values())
        if prewarm:
            assert slow["status"] == "degraded"
            assert slow["staleness"] == {"served_from": "cache", "last_known_at": stamp}
        else:
            assert slow["status"] == "unavailable" and "staleness" not in slow

        # Publish a newer empty page before releasing the old pending review.
        monkeypatch.setattr(meetings_client, "project_human_inbox_meeting_items", project)
        state.update(meetings=[], proposals=[], catalogue={"types": [], "schedule": [], "refusals": []})
        newer = client.get(path, headers=_auth_headers())
        _assert_owner_items(newer, review=False)
        new_stamp = _consultation_surface(newer.json())["snapshot_at"]
    finally:
        release.set()
        assert finished.wait(timeout=10)
    _force_contributor_timeout(service, monkeypatch)
    cached = client.get(path, headers=_auth_headers())
    _assert_owner_items(cached, review=False)
    assert _consultation_surface(cached.json())["staleness"]["last_known_at"] == new_stamp


@pytest.mark.parametrize("slow", ["names", "research"])
def test_names_and_research_projection_have_independent_deadlines(
    parallel_owners_stack, monkeypatch, slow,
):
    from services.control_plane.bff.core.display_names import DisplayNameResolver

    client, service, _, controls = parallel_owners_stack
    path = "/bff/management/human-inbox?source_type=meeting"
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    lookups = []
    project = meetings_client._human_input_ticket_items

    def pause():
        entered.set()
        try:
            assert release.wait(timeout=10)
        finally:
            finished.set()

    def personas():
        lookups.append(selected_tenant.get())
        if slow == "names":
            pause()
        return [{"persona_id": "persona-alpha", "display_name": "Alpha Trader"}]

    def tickets(*args, **kwargs):
        if slow == "research":
            pause()
        return project(*args, **kwargs)

    monkeypatch.setattr(meetings_client, "current_resolver", lambda: DisplayNameResolver(persona_loader=personas))
    monkeypatch.setattr(meetings_client, "_human_input_ticket_items", tickets)
    monkeypatch.setenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", "0.5")
    try:
        response = client.get(path, headers=_auth_headers())
        assert entered.is_set() and not finished.is_set()
        assert len(controls["events"]) == 4 and lookups == ["tenant-a"]
        _assert_owner_items(response, review=slow == "research", action=slow == "names")
        owners = _meeting_surface(response)["surfaces"]
        if slow == "research":
            assert owners["research"]["reason"] == "read_timeout:human_input_ticket_items"
            assert owners["consultation"]["status"] == "ok"
            proposal, = [row for row in response.json()["data"]["items"] if row["kind"] == "meeting_proposal"]
            assert proposal["sponsor_persona_display_name"] == "Alpha Trader"
        else:
            assert owners["consultation"]["reason"] == "read_timeout:project_human_inbox_meeting_items"
            assert owners["research"]["status"] == "ok"
    finally:
        release.set()
        assert finished.wait(timeout=10)
    _force_contributor_timeout(service, monkeypatch)
    cached = client.get(path, headers=_auth_headers())
    _assert_owner_items(cached, review=slow == "research", action=slow == "names")


def test_confirmed_write_retires_only_older_rows_of_that_tenant_ticket(monkeypatch):
    clock = [0.0]
    pool = meetings_client.ReadSnapshots(entries=64, bytes_limit=8 * 1024 * 1024, ttl=600.0,
                                         ttl_limit=600.0, clock=lambda: clock[0])
    monkeypatch.setattr(meetings_client, "_INBOX_MEETING_SNAPSHOTS", pool)
    rows = [{"ticket_id": "rt-done", "revision": 3}, {"ticket_id": "rt-open", "revision": 3}]
    keys = [("tenant-a", "research", "alice"), ("tenant-a", "research", "bob"),
            ("tenant-b", "research", "alice"), ("tenant-a", "consultation", None)]
    value = {"items": rows, "last_known_at": "2026-12-30T00:00:00Z"}
    for key in keys:
        pool.remember(key, deepcopy(value))
    order, charged = list(pool.entries), pool.bytes
    clock[0] = 100.0
    receipt = {"tenant_id": "tenant-a", "ticket_id": "rt-done", "revision": 4}
    meetings_client.retire_human_inbox_ticket(receipt)
    meetings_client.retire_human_inbox_ticket({**receipt, "revision": 2})  # Older replay.

    def tickets(key):
        return [row["ticket_id"] for row in pool.lookup(key)["items"]]

    assert [tickets(key) for key in keys] == [["rt-open"], ["rt-open"]] + [["rt-done", "rt-open"]] * 2
    assert list(pool.entries) == order and pool.bytes == charged
    pool.remember(keys[0], deepcopy(value))  # Late pre-write read.
    assert tickets(keys[0]) == ["rt-open"]
    pool.remember(keys[0], {**value, "items": [{"ticket_id": "rt-done", "revision": 5}]})
    assert tickets(keys[0]) == ["rt-done"]
    for index in range(80):
        meetings_client.retire_human_inbox_ticket({**receipt, "ticket_id": f"rt-{index}"})
    assert len(pool.retired) == 64 and pool.bytes <= pool.bytes_limit
    assert pool.lookup(keys[1]) is not None
    clock[0] = 600.0  # Rewriting an entry never extends its age.
    assert pool.lookup(keys[1]) is None
    clock[0] = 701.0
    assert pool.lookup(keys[0]) is None and not pool.retired and pool.bytes == 0
