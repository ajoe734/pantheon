"""Consultation list_meetings_view conclusion_counts and BFF list/detail parity tests.

Uses the recorded W49 MT-2 stored synthesis shapes from the task brief
(mtg-b6daec0bc86b1651 and mtg-c7bc36c4e4522551). Additional edge cases below
are explicitly labelled derived mutations of those shapes.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
from typing import Any, Dict

from fastapi.testclient import TestClient
import pytest

from services.consultation import main as consultation_main
from services.consultation.meetings import get_meeting_detail_view, list_meetings_view
from services.consultation.store import ConsultationStore
from services.consultation.workflow_state import WorkflowStateStore
from services.control_plane.bff.meetings.client import (
    shape_meeting_detail,
    shape_meeting_list,
)

TENANT = "default"
SERVICE_TOKEN = "list-conclusion-test-token"

RECORDED_TOPIC_B6DA = (
    "Optimisation review for persona-2448c7053e33ea48da47: lessons:4 "
    "(operator re-run after #8096 re-ask fix; prior mtg-4aa14e1dff8715bf dead-lettered)"
)

RECORDED_W49_STORED_MEETINGS: list[Dict[str, Any]] = [
    {
        "meeting_id": "mtg-b6daec0bc86b1651",
        "meeting_type": "MT-2",
        "tenant_id": TENANT,
        "topic": RECORDED_TOPIC_B6DA,
        "status": "closed",
        "outcome": "completed_no_proposal",
        "chair_persona_id": "persona-2448c7053e33ea48da47",
        "convened_by": {"id": "pantheon-dev-admin-test", "kind": "operator"},
        "participants": [],
        "round": 2,
        "created_at": "2026-12-01T07:00:00Z",
        "closed_at": "2026-12-01T07:10:00Z",
        "synthesis": {
            "outcome": "completed_no_proposal",
            "proposals": [],
            "actions": [],
            "rejected_actions": [{"index": 0, "reason": "stable_series_unavailable"}],
            "dissent_memo_id": "mem-886f4bff7c8ea0257c1c",
            "summary": "Recorded synthesis summary must stay out of list items.",
        },
    },
    {
        "meeting_id": "mtg-c7bc36c4e4522551",
        "meeting_type": "MT-2",
        "tenant_id": TENANT,
        "topic": "Optimisation review for persona-6507750312870d03a241: lessons:4",
        "status": "closed",
        "outcome": "REVIEW",
        "chair_persona_id": "persona-6507750312870d03a241",
        "convened_by": {"id": "persona-6507750312870d03a241", "kind": "persona"},
        "participants": [],
        "round": 2,
        "created_at": "2026-12-01T07:15:00Z",
        "closed_at": "2026-12-01T07:25:00Z",
        "synthesis": {
            "outcome": "REVIEW",
            "proposals": [],
            "actions": [],
            "rejected_actions": [
                {
                    "action_id": "rt-action-ac71eba28b4007b1941a4c4adceab910",
                    "reason": "invalid_review_criterion_or_evidence",
                }
            ],
            "dissent_memo_id": "mem-1be2bb410d49c8a82126",
            "summary": "Recorded review summary must stay out of list items.",
        },
    },
]

DERIVED_NO_SYNTHESIS_MEETING: Dict[str, Any] = {
    "meeting_id": "mtg-derived-no-synthesis",
    "meeting_type": "MT-2",
    "tenant_id": TENANT,
    "topic": "Optimisation review for persona-2448c7053e33ea48da47: lessons:4",
    "status": "in_round",
    "outcome": None,
    "chair_persona_id": "persona-2448c7053e33ea48da47",
    "convened_by": {"id": "persona-2448c7053e33ea48da47", "kind": "persona"},
    "participants": [],
    "round": 1,
    "created_at": "2026-12-01T07:30:00Z",
    "closed_at": None,
}


class _InMemoryMeetingStore:
    def __init__(self, rows: list[Dict[str, Any]]) -> None:
        self._rows = rows

    def list_meetings(self) -> list[Dict[str, Any]]:
        return list(self._rows)

    def get_meeting(self, meeting_id: str) -> Dict[str, Any] | None:
        return next((r for r in self._rows if r["meeting_id"] == meeting_id), None)


def test_list_meetings_view_emits_conclusion_counts_and_null_when_no_synthesis(
    tmp_path: Path,
) -> None:
    store = ConsultationStore(str(tmp_path / "consult"))
    for row in RECORDED_W49_STORED_MEETINGS + [DERIVED_NO_SYNTHESIS_MEETING]:
        store.put_meeting(copy.deepcopy(row))

    view = list_meetings_view(store, tenant_id=TENANT)
    by_id = {item["meeting_id"]: item for item in view["items"]}

    expected_counts = {
        "proposal_count": 0,
        "adopted_action_count": 0,
        "rejected_action_count": 1,
        "has_dissent_memo": True,
    }
    for mid in ("mtg-b6daec0bc86b1651", "mtg-c7bc36c4e4522551"):
        item = by_id[mid]
        assert "synthesis" not in item
        assert item["conclusion_counts"] == expected_counts

    assert "synthesis" not in by_id["mtg-derived-no-synthesis"]
    assert by_id["mtg-derived-no-synthesis"]["conclusion_counts"] is None


def test_conclusion_counts_are_content_free_typed_and_bounded() -> None:
    # Derived positive mutation with sensitive proposal, action, rejection, and memo text.
    derived = copy.deepcopy(RECORDED_W49_STORED_MEETINGS[0])
    derived["meeting_id"] = "mtg-derived-sensitive"
    derived["synthesis"] = {
        "proposals": [
            {"proposal_id": "prop-sensitive-1", "private_text": "secret proposal body"}
        ],
        "actions": [
            {"action_id": "act-sensitive-1", "private_text": "secret action body"},
            {"action_id": "act-sensitive-2", "rationale": "secret rationale"},
        ],
        "rejected_actions": [
            {"index": 0, "reason": "secret rejection detail"},
        ],
        "dissent_memo_id": "mem-secret-dissent-id",
        "summary": "secret summary text",
    }
    original = copy.deepcopy(derived)
    view = list_meetings_view(_InMemoryMeetingStore([derived]), tenant_id=TENANT)
    item = view["items"][0]
    counts = item["conclusion_counts"]

    assert counts == {
        "proposal_count": 1,
        "adopted_action_count": 2,
        "rejected_action_count": 1,
        "has_dissent_memo": True,
    }
    assert set(counts.keys()) == {
        "proposal_count",
        "adopted_action_count",
        "rejected_action_count",
        "has_dissent_memo",
    }
    for key in ("proposal_count", "adopted_action_count", "rejected_action_count"):
        assert type(counts[key]) is int
    assert type(counts["has_dissent_memo"]) is bool
    assert "synthesis" not in item

    encoded_counts_text = json.dumps(counts, separators=(",", ":"))
    for forbidden in ("secret", "prop-sensitive", "act-sensitive", "mem-secret"):
        assert forbidden not in encoded_counts_text

    encoded_item = json.dumps(item, separators=(",", ":"))
    for forbidden in (
        "secret proposal body",
        "secret action body",
        "secret rationale",
        "secret rejection detail",
        "secret summary text",
        "prop-sensitive",
        "act-sensitive",
    ):
        assert forbidden not in encoded_item

    encoded_counts = encoded_counts_text.encode("utf-8")
    assert len(encoded_counts) == 95
    largest = {
        "proposal_count": sys.maxsize,
        "adopted_action_count": sys.maxsize,
        "rejected_action_count": sys.maxsize,
        "has_dissent_memo": False,
    }
    assert len(json.dumps(largest, separators=(",", ":")).encode("utf-8")) <= 160
    assert derived == original


@pytest.mark.parametrize("bad_synthesis", [None, [], "unreadable", 42])
def test_absent_or_non_mapping_synthesis_emits_null_counts(bad_synthesis: Any) -> None:
    row = copy.deepcopy(RECORDED_W49_STORED_MEETINGS[0])
    row["synthesis"] = bad_synthesis
    view = list_meetings_view(_InMemoryMeetingStore([row]), tenant_id=TENANT)
    assert view["items"][0]["conclusion_counts"] is None


@pytest.mark.parametrize("memo", [None, "", "   ", {"private_text": "hidden"}])
def test_empty_or_malformed_synthesis_fields_produce_zero_counts(memo: Any) -> None:
    row = copy.deepcopy(RECORDED_W49_STORED_MEETINGS[0])
    row["synthesis"] = {
        "proposals": None,
        "actions": {},
        "rejected_actions": "not-a-list",
        "dissent_memo_id": memo,
    }
    expected = {
        "proposal_count": 0,
        "adopted_action_count": 0,
        "rejected_action_count": 0,
        "has_dissent_memo": False,
    }
    view = list_meetings_view(_InMemoryMeetingStore([row]), tenant_id=TENANT)
    assert view["items"][0]["conclusion_counts"] == expected

    row["synthesis"] = {}
    view_empty = list_meetings_view(_InMemoryMeetingStore([row]), tenant_id=TENANT)
    assert view_empty["items"][0]["conclusion_counts"] == expected


def test_http_route_get_consult_meetings_carries_conclusion_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_TENANT_ID", TENANT)
    store = ConsultationStore(str(tmp_path / "route_store"))
    for row in RECORDED_W49_STORED_MEETINGS + [DERIVED_NO_SYNTHESIS_MEETING]:
        store.put_meeting(copy.deepcopy(row))
    monkeypatch.setattr(consultation_main, "store", store)
    monkeypatch.setattr(
        consultation_main,
        "workflow_state",
        WorkflowStateStore(tmp_path / "wf.sqlite3"),
    )

    client = TestClient(consultation_main.app)
    resp = client.get(
        "/api/consult/meetings",
        headers={
            "Authorization": f"Bearer {SERVICE_TOKEN}",
            "X-Pantheon-Tenant-Id": TENANT,
            "X-Pantheon-Service-Actor": "bff-test",
        },
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    shaped_list = shape_meeting_list(
        payload,
        is_operator=True,
        caller_user_id="operator",
        snapshot_at="2026-12-02T05:40:00Z",
    )
    by_id = {item["meeting_id"]: item for item in shaped_list["items"]}
    assert by_id["mtg-b6daec0bc86b1651"]["conclusion"] == {
        "proposal_count": 0,
        "adopted_action_count": 0,
        "rejected_action_count": 1,
        "has_dissent_memo": True,
        "convened_by_kind": "operator",
    }
    assert by_id["mtg-c7bc36c4e4522551"]["conclusion"] == {
        "proposal_count": 0,
        "adopted_action_count": 0,
        "rejected_action_count": 1,
        "has_dissent_memo": True,
        "convened_by_kind": "persona",
    }
    assert by_id["mtg-derived-no-synthesis"]["conclusion"] is None


def test_real_list_meetings_view_and_detail_view_conclusions_match_through_bff(
    tmp_path: Path,
) -> None:
    store = ConsultationStore(str(tmp_path / "parity_store"))
    for row in RECORDED_W49_STORED_MEETINGS + [DERIVED_NO_SYNTHESIS_MEETING]:
        store.put_meeting(copy.deepcopy(row))

    raw_list = list_meetings_view(store, tenant_id=TENANT)
    raw_list_copy = copy.deepcopy(raw_list)
    shaped_list = shape_meeting_list(
        raw_list,
        is_operator=True,
        caller_user_id="operator",
        snapshot_at="2026-12-02T05:40:00Z",
    )
    assert raw_list == raw_list_copy

    list_by_id = {item["meeting_id"]: item for item in shaped_list["items"]}
    data_list_by_id = {item["meeting_id"]: item for item in shaped_list["data"]["items"]}

    for row in RECORDED_W49_STORED_MEETINGS:
        mid = row["meeting_id"]
        raw_detail = get_meeting_detail_view(store, tenant_id=TENANT, meeting_id=mid)
        assert raw_detail is not None
        shaped_detail = shape_meeting_detail(
            raw_detail,
            is_operator=True,
            caller_user_id="operator",
            snapshot_at="2026-12-02T05:40:00Z",
        )
        assert list_by_id[mid]["conclusion"] == shaped_detail["conclusion"]
        assert data_list_by_id[mid]["conclusion"] == shaped_detail["data"]["conclusion"]
        assert list_by_id[mid]["conclusion"] == {
            "proposal_count": 0,
            "adopted_action_count": 0,
            "rejected_action_count": 1,
            "has_dissent_memo": True,
            "convened_by_kind": row["convened_by"]["kind"],
        }
        assert "conclusion_counts" not in list_by_id[mid]
        assert "conclusion_counts" not in data_list_by_id[mid]

    assert list_by_id["mtg-derived-no-synthesis"]["conclusion"] is None
    assert data_list_by_id["mtg-derived-no-synthesis"]["conclusion"] is None
