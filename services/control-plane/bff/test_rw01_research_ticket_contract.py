from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from services.control_plane.bff.ports.research_knowledge_source import DefaultResearchKnowledgeSourcePort
from services.control_plane.bff.research.router import create_research_router

OPERATOR_AUTH = "Bearer test-operator:operator"


_SEEDED_TICKETS = {
    "rt-20260419-007": {
        "ticket_id": "rt-20260419-007",
        "title": "Evaluate momentum factor decay in high-volatility regime",
        "description": "Assess momentum decay during sustained volatility spikes.",
        "status": "in_progress",
        "priority": "high",
        "owner": "persona-risk-chief",
        "created_at": "2026-04-19T17:10:00Z",
        "updated_at": "2026-04-19T18:30:00Z",
    },
    "rt-20260415-001": {
        "ticket_id": "rt-20260415-001",
        "title": "Validate signal quality on macro event windows",
        "description": "Validate macro-event exclusion windows.",
        "status": "closed",
        "priority": "normal",
        "owner": "persona-risk-chief",
        "created_at": "2026-04-15T09:00:00Z",
        "updated_at": "2026-04-18T12:00:00Z",
        "closed_at": "2026-04-18T12:00:00Z",
    },
    "tkt-7a8b9c0d-1234-5678-abcd-ef0123456789": {
        "ticket_id": "tkt-7a8b9c0d-1234-5678-abcd-ef0123456789",
        "title": "RW-Ticket: MOM-v3 slippage investigation (Apr 14)",
        "description": "Ticket aligned with the RW-01 example payload.",
        "status": "closed",
        "priority": "high",
        "owner": "op-001",
        "created_at": "2026-04-14T10:30:00Z",
        "updated_at": "2026-04-16T14:22:00Z",
        "closed_at": "2026-04-16T13:55:00Z",
    },
    "rt-20260418-003": {
        "ticket_id": "rt-20260418-003",
        "title": "Active ticket cannot be archived",
        "description": "Exercises the lifecycle transition guard.",
        "status": "open",
        "priority": "normal",
        "owner": "persona-alpha",
        "created_at": "2026-04-18T08:00:00Z",
        "updated_at": "2026-04-18T08:00:00Z",
    },
}


class _TicketPortDouble(DefaultResearchKnowledgeSourcePort):
    """Typed RW-01 double with explicit source and optional JSON persistence."""

    def __init__(
        self,
        records: dict[str, dict],
        *,
        source: str,
        persistence_path: Path | None = None,
    ) -> None:
        super().__init__(
            research_tickets_store=records,
            research_write_owner=build_json_file_research_write_owner(
                tickets=records,
                tickets_path=persistence_path,
            ),
        )
        self._source = source

    def dataset_source(self, dataset: str, **_: object) -> str:
        if dataset == "research_tickets":
            return self._source
        return super().dataset_source(dataset)

    def get_research_ticket(
        self,
        ticket_id: str,
        *,
        include_snapshot_fallback: bool = True,
        include_local_fallback: bool = True,
        **kwargs: Any,
    ) -> dict | None:
        if self._source == "local_snapshot" and not (
            include_snapshot_fallback and include_local_fallback
        ):
            return None
        return super().get_research_ticket(ticket_id)


from services.control_plane.bff.tests.knowledge_read_port_fixtures import (
    build_json_file_research_write_owner,
    create_research_test_app,
)


def _create_test_app(port: _TicketPortDouble) -> FastAPI:
    return create_research_test_app(
        port,
        utc_now=lambda: "2026-04-20T05:30:00Z",
        page_slice=lambda items, token=None, size=20: (list(items[:size]), None),
        snapshot_meta=lambda stamp, **kw: {"snapshot_at": stamp, **kw},
        submit_experiment_action=lambda *a, **kw: {},
    )


@contextmanager
def _seeded_client():
    port = _TicketPortDouble(
        _SEEDED_TICKETS,
        source="local_snapshot",
    )
    app = _create_test_app(port)
    client = TestClient(app)
    yield client


@contextmanager
def _service_backed_client():
    tracked_env = {
        "PANTHEON_BFF_RESEARCH_TICKET_STORE": os.environ.get("PANTHEON_BFF_RESEARCH_TICKET_STORE"),
    }
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ticket_store = root / "research_tickets.json"
        ticket_store.write_text(
            json.dumps(
                {
                    "rt-service-001": {
                        "ticket_id": "rt-service-001",
                        "title": "Service-backed ticket wins over local fallback",
                        "description": "Used to verify RW-01 reads the service store first.",
                        "status": "in_progress",
                        "priority": "high",
                        "owner": "persona-alpha",
                        "created_at": "2026-04-20T03:00:00Z",
                        "updated_at": "2026-04-20T05:30:00Z",
                        "closed_at": None,
                        "archived_at": None,
                        "lifecycle_history": [
                            {
                                "from_status": None,
                                "to_status": "open",
                                "transitioned_at": "2026-04-20T03:00:00Z",
                                "transitioned_by": "persona-alpha",
                            },
                            {
                                "from_status": "open",
                                "to_status": "in_progress",
                                "transitioned_at": "2026-04-20T05:30:00Z",
                                "transitioned_by": "test-operator",
                            }
                        ],
                        "linked_experiments": ["exp-service-001"],
                        "linked_artifacts": ["artifact-service-001"],
                    }
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        os.environ["PANTHEON_BFF_RESEARCH_TICKET_STORE"] = str(ticket_store)

        port = _TicketPortDouble(
            json.loads(ticket_store.read_text(encoding="utf-8")),
            source="service_client",
            persistence_path=ticket_store,
        )
        app = _create_test_app(port)
        client = TestClient(app)
        try:
            yield client, ticket_store
        finally:
            for key, value in tracked_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


@contextmanager
def _unavailable_client():
    port = _TicketPortDouble({}, source="missing")
    app = _create_test_app(port)
    client = TestClient(app)
    yield client


def test_rw01_list_contract_returns_ticket_projection() -> None:
    with _seeded_client() as client:
        response = client.get(
            "/api/v1/research/tickets?status=in_progress,closed",
            headers={"Authorization": OPERATOR_AUTH},
        )
        assert response.status_code == 200, response.text

        payload = response.json()
        assert payload["page_info"]["total"] == 3
        assert payload["meta"]["surfaces"]["ticket_list"] == "degraded"
        assert [item["ticket_id"] for item in payload["data"]] == [
            "rt-20260419-007",
            "rt-20260415-001",
            "tkt-7a8b9c0d-1234-5678-abcd-ef0123456789",
        ]
        assert payload["data"][0]["allowedActions"] == {
            "canEdit": True,
            "canClose": True,
            "canArchive": False,
        }
        assert payload["data"][1]["allowedActions"] == {
            "canEdit": False,
            "canClose": False,
            "canArchive": True,
        }
        assert payload["data"][2]["allowedActions"] == {
            "canEdit": False,
            "canClose": False,
            "canArchive": True,
        }


def test_rw01_detail_contract_returns_lifecycle_and_links() -> None:
    with _service_backed_client() as (client, _ticket_store):
        response = client.get(
            "/api/v1/research/tickets/rt-service-001",
            headers={"Authorization": OPERATOR_AUTH},
        )
        assert response.status_code == 200, response.text

        payload = response.json()
        assert payload["ticket_id"] == "rt-service-001"
        assert payload["linked_experiments"] == ["exp-service-001"]
        assert payload["linked_artifacts"] == ["artifact-service-001"]
        assert payload["links"] == {
            "self": "/api/v1/research/tickets/rt-service-001",
            "workbench_detail": "/research/tickets/rt-service-001",
        }
        assert payload["lifecycle_history"][1]["to_status"] == "in_progress"
        assert payload["meta"]["surfaces"]["ticket_detail"] == "fresh"


def test_rw01_detail_does_not_fall_back_to_local_snapshot() -> None:
    with _seeded_client() as client:
        response = client.get(
            "/api/v1/research/tickets/rt-20260419-007",
            headers={"Authorization": OPERATOR_AUTH},
        )
        assert response.status_code == 404, response.text


def test_rw01_create_and_patch_contract_follow_lifecycle() -> None:
    with _seeded_client() as client:
        create_response = client.post(
            "/api/v1/research/tickets",
            headers={"Authorization": OPERATOR_AUTH},
            json={
                "title": "Test cross-asset stress behavior",
                "description": "Validate whether stress propagation changes execution timing assumptions.",
                "priority": "critical",
                "owner": "persona-risk-chief",
            },
        )
        assert create_response.status_code == 200, create_response.text

        created = create_response.json()
        assert created["ticket_id"].startswith("rt-")
        assert created["status"] == "open"
        assert created["allowedActions"] == {
            "canEdit": True,
            "canClose": True,
            "canArchive": False,
        }

        patch_response = client.patch(
            f"/api/v1/research/tickets/{created['ticket_id']}",
            headers={"Authorization": OPERATOR_AUTH},
            json={
                "status": "closed",
            },
        )
        assert patch_response.status_code == 200, patch_response.text

        patched = patch_response.json()
        assert patched["status"] == "closed"
        assert patched["allowedActions"] == {
            "canEdit": False,
            "canClose": False,
            "canArchive": True,
        }


def test_rw01_patch_rejects_invalid_transition() -> None:
    with _seeded_client() as client:
        response = client.patch(
            "/api/v1/research/tickets/rt-20260418-003",
            headers={"Authorization": OPERATOR_AUTH},
            json={
                "status": "archived",
            },
        )
        assert response.status_code == 409, response.text
        payload = response.json()
        assert payload["error"]["code"] == "OPERATION_NOT_ALLOWED"
        assert payload["error"]["details"]["precondition_failed"] in {
            "allowedActions.canArchive",
            "status_transition",
        }


def test_rw01_service_backed_reads_override_seeded_snapshot() -> None:
    with _service_backed_client() as (client, _ticket_store):
        list_response = client.get(
            "/api/v1/research/tickets",
            headers={"Authorization": OPERATOR_AUTH},
        )
        assert list_response.status_code == 200, list_response.text

        payload = list_response.json()
        assert [item["ticket_id"] for item in payload["data"]] == ["rt-service-001"]
        assert payload["meta"]["surfaces"]["ticket_list"] == "fresh"

        detail_response = client.get(
            "/api/v1/research/tickets/rt-service-001",
            headers={"Authorization": OPERATOR_AUTH},
        )
        assert detail_response.status_code == 200, detail_response.text
        detail = detail_response.json()
        assert detail["linked_artifacts"] == ["artifact-service-001"]
        assert detail["meta"]["surfaces"]["ticket_detail"] == "fresh"


def test_rw01_list_reports_unavailable_without_service_or_snapshot_fallback() -> None:
    with _unavailable_client() as client:
        response = client.get(
            "/api/v1/research/tickets",
            headers={"Authorization": OPERATOR_AUTH},
        )
        assert response.status_code == 200, response.text

        payload = response.json()
        assert payload["data"] == []
        assert payload["page_info"] == {
            "next_page_token": None,
            "total": 0,
        }
        assert payload["meta"]["surfaces"]["ticket_list"] == "unavailable"


def test_rw01_create_and_patch_persist_to_service_store() -> None:
    with _service_backed_client() as (client, ticket_store):
        create_response = client.post(
            "/api/v1/research/tickets",
            headers={"Authorization": OPERATOR_AUTH},
            json={
                "title": "Persist to service store",
                "description": "RW-01 writes should land in the service-owned dataset.",
                "priority": "high",
                "owner": "persona-beta",
            },
        )
        assert create_response.status_code == 200, create_response.text
        created = create_response.json()

        patch_response = client.patch(
            f"/api/v1/research/tickets/{created['ticket_id']}",
            headers={"Authorization": OPERATOR_AUTH},
            json={"status": "closed"},
        )
        assert patch_response.status_code == 200, patch_response.text

        persisted = json.loads(ticket_store.read_text(encoding="utf-8"))
        assert "rt-20260419-007" not in persisted
        assert persisted[created["ticket_id"]]["status"] == "closed"
        assert persisted[created["ticket_id"]]["owner"] == "persona-beta"
        assert persisted[created["ticket_id"]]["lifecycle_history"][-1]["to_status"] == "closed"


def test_rw01_read_surface_ports_composition_contract() -> None:
    from services.control_plane.bff.ports import create_in_memory_read_surface_ports

    ports = create_in_memory_read_surface_ports(
        research_knowledge_source_kwargs={
            "research_tickets_store": {
                "rt-existing-001": {
                    "ticket_id": "rt-existing-001",
                    "title": "Existing ticket",
                    "status": "open",
                    "created_at": "2026-05-23T00:00:00Z",
                    "updated_at": "2026-05-23T00:00:00Z",
                    "owner": "persona-alpha",
                }
            }
        }
    )
    app = create_research_test_app(ports)
    client = TestClient(app)

    missing_response = client.get(
        "/api/v1/research/tickets/missing-ticket",
        headers={"Authorization": OPERATOR_AUTH},
    )
    assert missing_response.status_code == 404, missing_response.text
    assert missing_response.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    read_response = client.get(
        "/api/v1/research/tickets/rt-existing-001",
        headers={"Authorization": OPERATOR_AUTH},
    )
    assert read_response.status_code == 200, read_response.text
    assert read_response.json()["ticket_id"] == "rt-existing-001"

    double = _TicketPortDouble(_SEEDED_TICKETS, source="local_snapshot")
    wrapped = create_in_memory_read_surface_ports()
    wrapped.research_knowledge_source = double
    wrapped_client = TestClient(create_research_test_app(wrapped))
    snapshot_response = wrapped_client.get(
        "/api/v1/research/tickets/rt-20260419-007",
        headers={"Authorization": OPERATOR_AUTH},
    )
    assert snapshot_response.status_code == 404, snapshot_response.text


# --- CONSULT-ORIGINAL-CHAIR-REVIEW-READBACK-20261204 ---

_CC_PERSONA = "persona-6507750312870d03a241"
_CC_ORIGIN = "mtg-9857b34f04dac356"
_CC_REVIEW = "mtg-59471efd53feb455"
_CC_TICKET = "rt-action-2062525f1f69efb40a3dee02571203bc"
_CC_FOLLOWUP = "rt-action-2bebc64659c5aa1913b5e06bea047e92"
_CC_MT2_TICKET = "rt-action-ac71eba28b4007b1941a4c4adceab910"
_OTHER_SUBMITTED = "rt-action-c8c0934c075a98f5d94f4bf7f44faacd"
_QH_RETURNED = "rt-action-978778a2e816de5292558b64c31fb79e"
_HY_ACCEPTED = "rt-action-16f4b51de06f6629684a6ab4402dbc5a"


def _make_meeting_ticket(
    *,
    ticket_id: str,
    meeting_id: str,
    meeting_type: str,
    subject_ref: str,
    owner: str,
    action_state: str,
    revision: int,
    review_decision: Optional[dict] = None,
    tenant_id: str = "tenant-dev",
) -> dict[str, Any]:
    return {
        "ticket_id": ticket_id,
        "action_id": ticket_id,
        "tenant_id": tenant_id,
        "title": f"Original meeting work {ticket_id}",
        "status": "closed" if action_state == "accepted" else "in_progress",
        "action_state": action_state,
        "revision": revision,
        "owner": owner,
        "assignee": owner,
        "assignee_kind": "persona",
        "reviewer_id": "consultation-svc",
        "required_actor": "consultation-svc" if action_state == "submitted" else owner,
        "review_decision": review_decision,
        "evidence_refs": [],
        "meeting_action": {
            "meeting_id": meeting_id,
            "source_action_id": f"src-{ticket_id[-8:]}",
            "meeting_type": meeting_type,
            "subject_ref": subject_ref,
            "assignee_kind": "persona",
            "deliverable": "research_note",
            "acceptance_criterion": "Original criterion",
            "reviewer_id": "consultation-svc",
            "next_review": "Next same-series meeting",
        },
        "created_at": "2026-11-25T10:05:00Z",
        "updated_at": "2026-12-03T10:08:00Z",
    }


def _real_seven_ticket_set() -> list[dict[str, Any]]:
    return [
        _make_meeting_ticket(
            ticket_id=_CC_TICKET,
            meeting_id=_CC_ORIGIN,
            meeting_type="MT-1",
            subject_ref=f"pool:{_CC_PERSONA}",
            owner=_CC_PERSONA,
            action_state="submitted",
            revision=1,
        ),
        _make_meeting_ticket(
            ticket_id=_CC_FOLLOWUP,
            meeting_id=_CC_REVIEW,
            meeting_type="MT-1",
            subject_ref=f"pool:{_CC_PERSONA}",
            owner=_CC_PERSONA,
            action_state="submitted",
            revision=1,
        ),
        _make_meeting_ticket(
            ticket_id=_CC_MT2_TICKET,
            meeting_id="mtg-e585f6a827ede4d4",
            meeting_type="MT-2",
            subject_ref=f"persona:{_CC_PERSONA}",
            owner=_CC_PERSONA,
            action_state="submitted",
            revision=1,
        ),
        _make_meeting_ticket(
            ticket_id=_OTHER_SUBMITTED,
            meeting_id="mtg-other-origin",
            meeting_type="MT-1",
            subject_ref="pool:persona-other",
            owner="persona-other",
            action_state="submitted",
            revision=1,
        ),
        _make_meeting_ticket(
            ticket_id=_QH_RETURNED,
            meeting_id="mtg-dab680d691cfab61",
            meeting_type="MT-1",
            subject_ref="pool:persona-2448c7053e33ea48da47",
            owner="persona-2448c7053e33ea48da47",
            action_state="returned",
            revision=2,
            review_decision={
                "decision": "return",
                "reason": "Need verified baseline",
                "review_source": "mtg-1c19d48e07b2e695",
                "submission_revision": 1,
            },
        ),
        _make_meeting_ticket(
            ticket_id=_HY_ACCEPTED,
            meeting_id="mtg-34ee6bcfe9cf8d22",
            meeting_type="MT-1",
            subject_ref="pool:persona-ee7112a829d38b9135ac",
            owner="persona-ee7112a829d38b9135ac",
            action_state="accepted",
            revision=4,
            review_decision={
                "decision": "accept",
                "reason": "Meets criterion",
                "review_source": "mtg-10c3352ec89c3bfd",
                "submission_revision": 3,
            },
        ),
    ]


def test_meeting_linked_research_list_and_single_ticket_failed_chair_review_readback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import copy
    from services.consultation import main as consultation_main
    from services.consultation import meeting_outputs
    from services.consultation.store import ConsultationStore
    from services.control_plane.bff.meetings.client import (
        MeetingsOwnerClient,
        MeetingsOwnerUnavailableError,
    )
    from services.control_plane.bff.meetings.router import create_meetings_router
    from services.control_plane.bff.research.service import ResearchRouterService

    # 1. Seed a real ConsultationStore (JSONL) with Chengchuan's issuing & reviewing meetings,
    #    replayed from disk to prove zero migration / zero new writer.
    consult_dir = tmp_path / "consultation"
    writer_store = ConsultationStore(str(consult_dir))
    writer_store.put_meeting(
        {
            "meeting_id": _CC_ORIGIN,
            "tenant_id": "tenant-dev",
            "meeting_type": "MT-1",
            "meeting_series": {"meeting_type": "MT-1", "subject_ref": f"pool:{_CC_PERSONA}"},
            "status": "closed",
            "outcome": "actions_adopted",
            "chair_persona_id": _CC_PERSONA,
            "convened_by": {"kind": "persona", "id": _CC_PERSONA},
            "participants": [{"persona_id": _CC_PERSONA, "role": "chair"}],
            "created_at": "2026-11-25T10:00:00Z",
            "closed_at": "2026-11-25T10:05:00Z",
            "prior_actions": [],
            "synthesis": {
                "outcome": "actions_adopted",
                "proposals": [],
                "actions": [{"action_id": _CC_TICKET, "ticket_id": _CC_TICKET, "state": "open"}],
                "action_reviews": [],
                "rejected_actions": [],
            },
        }
    )
    writer_store.put_meeting(
        {
            "meeting_id": _CC_REVIEW,
            "tenant_id": "tenant-dev",
            "meeting_type": "MT-1",
            "meeting_series": {"meeting_type": "MT-1", "subject_ref": f"pool:{_CC_PERSONA}"},
            "status": "closed",
            "outcome": "actions_adopted",
            "chair_persona_id": _CC_PERSONA,
            "convened_by": {"kind": "persona", "id": _CC_PERSONA},
            "participants": [{"persona_id": _CC_PERSONA, "role": "chair"}],
            "created_at": "2026-12-03T10:00:00Z",
            "closed_at": "2026-12-03T10:08:00Z",
            "prior_actions": [
                {
                    "action_id": _CC_TICKET,
                    "ticket_id": _CC_TICKET,
                    "meeting_id": _CC_ORIGIN,
                    "state": "submitted",
                    "revision": 1,
                }
            ],
            "synthesis": {
                "outcome": "actions_adopted",
                "proposals": [],
                "actions": [{"action_id": _CC_FOLLOWUP, "ticket_id": _CC_FOLLOWUP, "state": "open"}],
                "action_reviews": [],
                "rejected_actions": [
                    {
                        "action_id": _CC_TICKET,
                        "reason": "invalid_review_criterion_or_evidence",
                        "detail": "criterion_changed",
                    }
                ],
                "dissent_memo_id": "mem-5947-dissent",
            },
        }
    )
    replayed_store = ConsultationStore(str(consult_dir))
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", "consult-svc-token")
    monkeypatch.setattr(consultation_main, "store", replayed_store)
    consult_tc = TestClient(consultation_main.app)

    tickets_by_id = {t["ticket_id"]: t for t in _real_seven_ticket_set()}
    monkeypatch.setattr(
        meeting_outputs,
        "read_action_status",
        lambda tenant, tid, **kw: (
            {
                "status": "ok",
                "ticket": {
                    "action_id": tickets_by_id[tid]["ticket_id"],
                    "ticket_id": tickets_by_id[tid]["ticket_id"],
                    "meeting_id": tickets_by_id[tid]["meeting_action"]["meeting_id"],
                    "state": tickets_by_id[tid]["action_state"],
                    "revision": tickets_by_id[tid]["revision"],
                    "review_decision": tickets_by_id[tid]["review_decision"],
                },
            }
            if tid in tickets_by_id
            else {"status": "unavailable", "reason": "not_found"}
        ),
    )

    lookup_calls: list[tuple[str, list[dict[str, Any]]]] = []
    outage_mode = {"fail": False}

    def _real_consult_batch_lookup(tenant_id: str, keys: list[dict[str, Any]]) -> dict[str, Any]:
        lookup_calls.append((tenant_id, copy.deepcopy(keys)))
        if outage_mode["fail"]:
            raise MeetingsOwnerUnavailableError("consultation_owner_unavailable")
        resp = consult_tc.post(
            "/api/consult/meetings/action-review-failures/lookup",
            json={"items": keys},
            headers={
                "Authorization": "Bearer consult-svc-token",
                "X-Pantheon-Tenant-Id": tenant_id,
                "X-Pantheon-Service-Actor": "bff:research-tickets",
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    page_rows = {"items": list(tickets_by_id.values())}

    class _LinkedPort(_TicketPortDouble):
        def list_research_ticket_page(self, **_kw):
            return {
                "data": copy.deepcopy(page_rows["items"]),
                "page_info": {"next_page_token": None, "total": len(page_rows["items"])},
            }

        def get_research_ticket(self, ticket_id: str, **_kw):
            row = tickets_by_id.get(ticket_id)
            return copy.deepcopy(row) if row is not None else None

    port = _LinkedPort({}, source="service_client")
    service = ResearchRouterService(
        port_getter=lambda: port,
        utc_now=lambda: "2026-12-04T17:15:00Z",
        snapshot_meta=lambda stamp, **kw: {"snapshot_at": stamp, **kw},
        page_slice=lambda items, token=None, size=20: (list(items[:size]), None),
        failed_chair_review_reader=_real_consult_batch_lookup,
    )
    app = create_research_test_app(port, service=service)
    research_tc = TestClient(app)

    expected_ref = {
        "action_id": _CC_TICKET,
        "origin_meeting_id": _CC_ORIGIN,
        "reviewing_meeting_id": _CC_REVIEW,
        "reviewing_meeting_href": f"/management/meetings/{_CC_REVIEW}?action={_CC_TICKET}",
        "submitted_revision": 1,
        "reason": "invalid_review_criterion_or_evidence",
        "detail": "criterion_changed",
        "reviewed_at": "2026-12-03T10:08:00Z",
    }

    # 2. Linked Research list: exactly 1 bounded batch lookup with ONLY the 4 visible submitted keys.
    list_resp = research_tc.get(
        "/api/v1/research/tickets?meeting_linked=true&page_size=20",
        headers={"Authorization": OPERATOR_AUTH},
    )
    assert list_resp.status_code == 200, list_resp.text
    list_body = list_resp.json()
    assert len(lookup_calls) == 1
    assert lookup_calls[0][0] == "tenant-dev"
    assert {k["action_id"] for k in lookup_calls[0][1]} == {
        _CC_TICKET,
        _CC_FOLLOWUP,
        _CC_MT2_TICKET,
        _OTHER_SUBMITTED,
    }
    by_tid = {row["ticket_id"]: row for row in list_body["data"]}
    assert by_tid[_CC_TICKET]["last_failed_chair_review"] == expected_ref
    assert by_tid[_CC_TICKET]["action_state"] == "submitted"
    assert by_tid[_CC_TICKET]["review_decision"] is None
    for other_tid in (_CC_FOLLOWUP, _CC_MT2_TICKET, _OTHER_SUBMITTED, _QH_RETURNED, _HY_ACCEPTED):
        assert "last_failed_chair_review" not in by_tid[other_tid]
    assert list_body["meta"]["surfaces"]["chair_review_readback"]["status"] == "ok"

    # 3. Single original ticket returns the exact same reference.
    lookup_calls.clear()
    single_resp = research_tc.get(
        f"/api/v1/research/tickets/{_CC_TICKET}",
        headers={"Authorization": OPERATOR_AUTH},
    )
    assert single_resp.status_code == 200, single_resp.text
    single_body = single_resp.json()
    assert single_body["last_failed_chair_review"] == expected_ref
    assert single_body["action_state"] == "submitted"
    assert len(lookup_calls) == 1

    # 4. Cross-check original meeting and reviewing meeting via real Consultation + BFF meetings router:
    #    all 4 caller paths return the byte-identical last_failed_chair_review object!
    class _ConsultBridgeClient:
        def __init__(self, tenant_id: str, actor_id: str):
            self.tenant_id = tenant_id
            self.actor_id = actor_id

        def get_meeting(self, meeting_id: str):
            r = consult_tc.get(
                f"/api/consult/meetings/{meeting_id}",
                headers={
                    "Authorization": "Bearer consult-svc-token",
                    "X-Pantheon-Tenant-Id": self.tenant_id,
                    "X-Pantheon-Service-Actor": f"bff:{self.actor_id}",
                },
            )
            assert r.status_code == 200, r.text
            return r.json()

    meetings_app = FastAPI()
    meetings_app.include_router(
        create_meetings_router(
            extract_identity=lambda _auth, **_kw: SimpleNamespace(
                operator_id="op-dev",
                roles=["operator"],
                tenant_id="tenant-dev",
                claims={"sub": "op-dev", "tenant_id": "tenant-dev"},
            ),
            require_read_role=lambda _id: None,
            utc_now=lambda: "2026-12-04T17:15:00Z",
            client_factory=lambda tenant_id, actor_id: _ConsultBridgeClient(tenant_id, actor_id),
        )
    )
    meetings_tc = TestClient(meetings_app)
    origin_ref = meetings_tc.get(f"/bff/management/meetings/{_CC_ORIGIN}").json()["actions"][0]["last_failed_chair_review"]
    review_ref = meetings_tc.get(f"/bff/management/meetings/{_CC_REVIEW}").json()["prior_actions"][0]["last_failed_chair_review"]
    assert by_tid[_CC_TICKET]["last_failed_chair_review"] == single_body["last_failed_chair_review"] == origin_ref == review_ref == expected_ref

    # 5. Empty or ineligible pages (returned/accepted only) make ZERO Consultation lookups.
    lookup_calls.clear()
    page_rows["items"] = []
    assert research_tc.get(
        "/api/v1/research/tickets?meeting_linked=true", headers={"Authorization": OPERATOR_AUTH}
    ).status_code == 200
    assert lookup_calls == []

    page_rows["items"] = [tickets_by_id[_QH_RETURNED], tickets_by_id[_HY_ACCEPTED]]
    inelig = research_tc.get(
        "/api/v1/research/tickets?meeting_linked=true", headers={"Authorization": OPERATOR_AUTH}
    )
    assert inelig.status_code == 200
    assert lookup_calls == []
    assert "chair_review_readback" not in inelig.json()["meta"]["surfaces"]

    # Single ineligible ticket (returned / accepted) makes ZERO Consultation lookups.
    assert research_tc.get(
        f"/api/v1/research/tickets/{_QH_RETURNED}", headers={"Authorization": OPERATOR_AUTH}
    ).status_code == 200
    assert lookup_calls == []

    # 6. Older failure followed by new submitted revision (rev 2) -> no failed-review ref attached.
    tickets_by_id[_CC_TICKET]["revision"] = 2
    page_rows["items"] = [tickets_by_id[_CC_TICKET]]
    rev2_list = research_tc.get(
        "/api/v1/research/tickets?meeting_linked=true", headers={"Authorization": OPERATOR_AUTH}
    ).json()
    assert "last_failed_chair_review" not in rev2_list["data"][0]
    rev2_single = research_tc.get(
        f"/api/v1/research/tickets/{_CC_TICKET}", headers={"Authorization": OPERATOR_AUTH}
    ).json()
    assert "last_failed_chair_review" not in rev2_single
    tickets_by_id[_CC_TICKET]["revision"] = 1

    # 7. Consultation outage leaves tickets usable (HTTP 200) and reports unavailable surface (never claims none).
    outage_mode["fail"] = True
    out_list = research_tc.get(
        "/api/v1/research/tickets?meeting_linked=true", headers={"Authorization": OPERATOR_AUTH}
    )
    assert out_list.status_code == 200, out_list.text
    out_list_body = out_list.json()
    assert out_list_body["data"][0]["ticket_id"] == _CC_TICKET
    assert out_list_body["data"][0]["action_state"] == "submitted"
    assert "last_failed_chair_review" not in out_list_body["data"][0]
    assert out_list_body["meta"]["surfaces"]["chair_review_readback"]["status"] == "unavailable"

    out_single = research_tc.get(
        f"/api/v1/research/tickets/{_CC_TICKET}", headers={"Authorization": OPERATOR_AUTH}
    )
    assert out_single.status_code == 200, out_single.text
    out_single_body = out_single.json()
    assert out_single_body["ticket_id"] == _CC_TICKET
    assert "last_failed_chair_review" not in out_single_body
    assert out_single_body["meta"]["surfaces"]["chair_review_readback"]["status"] == "unavailable"

    # 8. Default MeetingsOwnerClient path is used when failed_chair_review_reader is omitted and fails open if unconfigured.
    monkeypatch.delenv("PANTHEON_CONSULTATION_API_URL", raising=False)
    monkeypatch.delenv("PANTHEON_CONSULTATION_SERVICE_URL", raising=False)
    default_service = ResearchRouterService(
        port_getter=lambda: port,
        utc_now=lambda: "2026-12-04T17:15:00Z",
        snapshot_meta=lambda stamp, **kw: {"snapshot_at": stamp, **kw},
        page_slice=lambda items, token=None, size=20: (list(items[:size]), None),
    )
    default_tc = TestClient(create_research_test_app(port, service=default_service))
    unconf = default_tc.get(
        f"/api/v1/research/tickets/{_CC_TICKET}", headers={"Authorization": OPERATOR_AUTH}
    )
    assert unconf.status_code == 200, unconf.text
    assert unconf.json()["meta"]["surfaces"]["chair_review_readback"]["reason"] == "consultation_owner_unconfigured"

    # 9. Ambiguous/missing binding or spoofed last_failed_chair_review on a ticket never supplies a ref or calls Consultation.
    outage_mode["fail"] = False
    lookup_calls.clear()
    ambig_ticket = copy.deepcopy(tickets_by_id[_CC_TICKET])
    ambig_ticket["meeting_action"].pop("subject_ref", None)
    ambig_ticket["last_failed_chair_review"] = dict(expected_ref)
    page_rows["items"] = [ambig_ticket]
    ambig_resp = research_tc.get(
        "/api/v1/research/tickets?meeting_linked=true", headers={"Authorization": OPERATOR_AUTH}
    )
    assert ambig_resp.status_code == 200, ambig_resp.text
    assert ambig_resp.json()["data"][0]["ticket_id"] == _CC_TICKET
    assert "last_failed_chair_review" not in ambig_resp.json()["data"][0]
    assert lookup_calls == []

    # 10. Viewer access: authorized viewer receives readback only for tickets Research returned;
    #     Research 403/404 makes zero Consultation lookups.
    viewer_auth = "Bearer test-viewer:viewer"
    page_rows["items"] = [tickets_by_id[_CC_TICKET]]
    v_list = research_tc.get(
        "/api/v1/research/tickets?meeting_linked=true", headers={"Authorization": viewer_auth}
    )
    assert v_list.status_code == 200, v_list.text
    assert v_list.json()["data"][0]["last_failed_chair_review"] == expected_ref
    assert len(lookup_calls) == 1

    lookup_calls.clear()
    assert research_tc.get(
        "/api/v1/research/tickets/rt-action-not-visible", headers={"Authorization": viewer_auth}
    ).status_code == 404
    assert lookup_calls == []

