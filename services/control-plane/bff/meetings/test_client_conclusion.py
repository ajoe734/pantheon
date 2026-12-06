"""Conclusion projection using the W49 shapes recorded in the task brief.

These are the recorded fields, not downloaded hosted evidence. Additional
edge cases below are explicitly derived mutations of those shapes.
"""
from __future__ import annotations

import copy
import json
import sys

import pytest

from services.control_plane.bff.meetings.client import (
    MeetingsOwnerClient,
    parse_topic_summary,
    shape_meeting_detail,
    shape_meeting_list,
)

RECORDED_TOPIC = (
    "Optimisation review for persona-2448c7053e33ea48da47: lessons:4 "
    "(operator re-run after #8096 re-ask fix; prior mtg-4aa14e1dff8715bf dead-lettered)"
)
RECORDED_ROWS = [
    {
        "meeting_id": "mtg-b6daec0bc86b1651", "topic": RECORDED_TOPIC,
        "convened_by": {"id": "pantheon-dev-admin-test", "kind": "operator"},
        "outcome": "completed_no_proposal",
        "synthesis": {
            "proposals": [], "actions": [],
            "rejected_actions": [{"index": 0, "reason": "stable_series_unavailable"}],
            "dissent_memo_id": "mem-886f4bff7c8ea0257c1c",
        },
    },
    {
        "meeting_id": "mtg-c7bc36c4e4522551", "outcome": "REVIEW",
        "synthesis": {
            "proposals": [], "actions": [],
            "rejected_actions": [{
                "action_id": "rt-action-ac71eba28b4007b1941a4c4adceab910",
                "reason": "invalid_review_criterion_or_evidence",
            }],
            "dissent_memo_id": "mem-1be2bb410d49c8a82126",
        },
    },
]


def project(raw):
    listed = shape_meeting_list(
        {"items": [raw]}, is_operator=True, caller_user_id="operator", snapshot_at="t",
    )
    detail = shape_meeting_detail(
        raw, is_operator=True, caller_user_id="operator", snapshot_at="t",
    )
    return [listed["items"][0], listed["data"]["items"][0], detail, detail["data"]]


@pytest.mark.parametrize("raw", RECORDED_ROWS, ids=lambda row: row["meeting_id"])
def test_recorded_w49_list_and_detail_conclusions(raw):
    original = copy.deepcopy(raw)
    expected = {
        "proposal_count": 0, "adopted_action_count": 0, "rejected_action_count": 1,
        "has_dissent_memo": True,
        "convened_by_kind": raw.get("convened_by", {}).get("kind"),
    }
    for row in project(raw):
        assert row["conclusion"] == expected
        assert row["outcome"] == raw["outcome"]
    assert raw == original


def test_recorded_noted_topic_parses_without_changing_topic():
    expected = {
        "kind": "optimisation_review", "subject_persona_id": "persona-2448c7053e33ea48da47",
        "period": None, "lesson_count": 4, "has_note": True,
    }
    assert parse_topic_summary(RECORDED_TOPIC) == expected
    for row in project(RECORDED_ROWS[0]):
        assert row["topic_summary"] == expected
        assert row["topic"] == RECORDED_TOPIC


@pytest.mark.parametrize("topic,kind,period,lessons", [
    ("Pool evolution review for persona-2448c7053e33ea48da47 (2026-W48) (operator note)",
     "pool_evolution_review", "2026-W48", None),
    ("Optimisation review for persona-2448c7053e33ea48da47: lessons:42\noperator note",
     "optimisation_review", None, 42),
])
def test_known_prefix_with_note(topic, kind, period, lessons):
    summary = parse_topic_summary(topic)
    assert summary == {
        "kind": kind, "subject_persona_id": "persona-2448c7053e33ea48da47",
        "period": period, "lesson_count": lessons, "has_note": True,
    }


@pytest.mark.parametrize("topic", [
    "Operator re-run after #8096", "Prefix " + RECORDED_TOPIC,
    "Optimisation review for persona-2448c7053e33ea48da47: lessons:4invalid",
])
def test_non_template_topics_still_have_no_summary(topic):
    assert parse_topic_summary(topic) is None


@pytest.mark.parametrize("synthesis", [None, [], "unreadable"])
def test_absent_or_invalid_synthesis_has_null_conclusion(synthesis):
    raw = copy.deepcopy(RECORDED_ROWS[0])
    raw["synthesis"] = synthesis
    assert all(row["conclusion"] is None for row in project(raw))
    raw.pop("synthesis")
    assert all(row["conclusion"] is None for row in project(raw))


def test_counts_come_from_stored_synthesis_and_remain_content_free():
    raw = copy.deepcopy(RECORDED_ROWS[0])
    # Derived positive case: do not infer adoption from outcome or top-level arrays.
    raw["proposals"] = []
    raw["actions"] = []
    raw["synthesis"]["proposals"] = [{"proposal_id": "sensitive-proposal"}]
    raw["synthesis"]["actions"] = [
        {"action_id": "sensitive-action", "private_text": "private contents"},
        {"action_id": "second-action"},
    ]
    raw["convened_by"]["kind"] = "private contents" * 1000
    expected = {
        "proposal_count": 1, "adopted_action_count": 2, "rejected_action_count": 1,
        "has_dissent_memo": True, "convened_by_kind": None,
    }
    for row in project(raw):
        assert row["conclusion"] == expected
        encoded = json.dumps(row["conclusion"], separators=(",", ":"))
        assert "sensitive" not in encoded and "private" not in encoded and "mem-" not in encoded
    # Maximum decimal width of len(list) on this interpreter; enum length is bounded.
    largest = dict(expected, proposal_count=sys.maxsize, adopted_action_count=sys.maxsize,
                   rejected_action_count=sys.maxsize, convened_by_kind="agora_user",
                   has_dissent_memo=False)
    assert len(json.dumps(largest, separators=(",", ":")).encode()) <= 200


@pytest.mark.parametrize("memo", [None, "", "  ", {"private_text": "hidden"}])
def test_empty_synthesis_and_malformed_fields(memo):
    raw = copy.deepcopy(RECORDED_ROWS[0])
    raw["synthesis"] = {
        "proposals": None, "actions": {}, "rejected_actions": "not a list", "dissent_memo_id": memo,
    }
    expected = {
        "proposal_count": 0, "adopted_action_count": 0, "rejected_action_count": 0,
        "has_dissent_memo": False, "convened_by_kind": "operator",
    }
    assert all(row["conclusion"] == expected for row in project(raw))
    raw["synthesis"] = {}
    assert all(row["conclusion"] == expected for row in project(raw))


def test_list_and_detail_need_only_their_existing_owner_request(monkeypatch):
    calls = []

    def call(self, method, path, **kwargs):
        calls.append((method, path))
        return {"items": copy.deepcopy(RECORDED_ROWS)} if path == "/api/consult/meetings" else copy.deepcopy(RECORDED_ROWS[0])

    monkeypatch.setattr(MeetingsOwnerClient, "_call", call)
    monkeypatch.setattr(MeetingsOwnerClient, "__init__", lambda self, *a, **k: setattr(self, "tenant_id", None))
    client = MeetingsOwnerClient("tenant", "operator")
    listed = shape_meeting_list(client.list_meetings(), is_operator=True, caller_user_id="operator", snapshot_at="t")
    detail = shape_meeting_detail(client.get_meeting(RECORDED_ROWS[0]["meeting_id"]),
                                 is_operator=True, caller_user_id="operator", snapshot_at="t")
    assert len(listed["items"]) == 2 and detail["conclusion"] == listed["items"][0]["conclusion"]
    assert calls == [("GET", "/api/consult/meetings"), ("GET", "/api/consult/meetings/mtg-b6daec0bc86b1651")]


def test_real_consultation_list_view_through_bff_matches_detail_for_recorded_w49():
    from services.consultation.meetings import get_meeting_detail_view, list_meetings_view

    class _Store:
        def __init__(self, rows):
            self._rows = rows

        def list_meetings(self):
            return list(self._rows)

        def get_meeting(self, meeting_id):
            return next((r for r in self._rows if r["meeting_id"] == meeting_id), None)

    b6da = copy.deepcopy(RECORDED_ROWS[0])
    b6da.update({
        "meeting_type": "MT-2", "tenant_id": "default", "status": "closed",
        "chair_persona_id": "persona-2448c7053e33ea48da47", "participants": [],
        "round": 2, "created_at": "2026-12-01T07:00:00Z", "closed_at": "2026-12-01T07:10:00Z",
    })
    c7bc = copy.deepcopy(RECORDED_ROWS[1])
    c7bc.update({
        "meeting_type": "MT-2", "tenant_id": "default", "status": "closed",
        "topic": "Optimisation review for persona-6507750312870d03a241: lessons:4",
        "chair_persona_id": "persona-6507750312870d03a241",
        "convened_by": {"id": "persona-6507750312870d03a241", "kind": "persona"},
        "participants": [], "round": 2,
        "created_at": "2026-12-01T07:15:00Z", "closed_at": "2026-12-01T07:25:00Z",
    })
    open_row = {
        "meeting_id": "mtg-derived-open-no-synthesis", "meeting_type": "MT-2",
        "tenant_id": "default", "status": "in_round", "outcome": None,
        "topic": "Optimisation review for persona-2448c7053e33ea48da47: lessons:4",
        "chair_persona_id": "persona-2448c7053e33ea48da47",
        "convened_by": {"id": "persona-2448c7053e33ea48da47", "kind": "persona"},
        "participants": [], "round": 1, "created_at": "2026-12-01T07:30:00Z", "closed_at": None,
    }
    store = _Store([b6da, c7bc, open_row])

    consult_list = list_meetings_view(store, tenant_id="default")
    consult_list_before = copy.deepcopy(consult_list)
    assert all("synthesis" not in item for item in consult_list["items"])

    listed = shape_meeting_list(
        consult_list, is_operator=True, caller_user_id="operator", snapshot_at="t",
    )
    assert consult_list == consult_list_before

    listed_items = {row["meeting_id"]: row for row in listed["items"]}
    listed_data_items = {row["meeting_id"]: row for row in listed["data"]["items"]}

    for raw_row, expected_kind in (
        (b6da, "operator"),
        (c7bc, "persona"),
    ):
        mid = raw_row["meeting_id"]
        consult_detail = get_meeting_detail_view(store, tenant_id="default", meeting_id=mid)
        detail = shape_meeting_detail(
            consult_detail, is_operator=True, caller_user_id="operator", snapshot_at="t",
        )
        expected = {
            "proposal_count": 0, "adopted_action_count": 0, "rejected_action_count": 1,
            "has_dissent_memo": True, "convened_by_kind": expected_kind,
        }
        assert listed_items[mid]["conclusion"] == expected
        assert listed_data_items[mid]["conclusion"] == expected
        assert detail["conclusion"] == expected
        assert detail["data"]["conclusion"] == expected
        assert "conclusion_counts" not in listed_items[mid]
        assert "conclusion_counts" not in listed_data_items[mid]

    assert listed_items["mtg-derived-open-no-synthesis"]["conclusion"] is None
    assert listed_data_items["mtg-derived-open-no-synthesis"]["conclusion"] is None


def test_list_conclusion_counts_validation_and_detail_path_unchanged():
    raw_list_item = {
        "meeting_id": "mtg-derived-counts",
        "convened_by": {"id": "op-1", "kind": "operator"},
        "conclusion_counts": {
            "proposal_count": -3,
            "adopted_action_count": True,
            "rejected_action_count": "2",
            "has_dissent_memo": "mem-should-not-count-as-true",
        },
    }
    listed = shape_meeting_list(
        {"items": [raw_list_item]}, is_operator=True, caller_user_id="operator", snapshot_at="t",
    )
    assert listed["items"][0]["conclusion"] == {
        "proposal_count": 0, "adopted_action_count": 0, "rejected_action_count": 0,
        "has_dissent_memo": False, "convened_by_kind": "operator",
    }
    assert "conclusion_counts" not in listed["items"][0]

    # Detail path stays as merged: it reads stored synthesis only, not conclusion_counts.
    detail = shape_meeting_detail(
        raw_list_item, is_operator=True, caller_user_id="operator", snapshot_at="t",
    )
    assert detail["conclusion"] is None

    # Explicit invalid synthesis still yields null even if conclusion_counts is present.
    invalid_synth = dict(raw_list_item, synthesis="unreadable", conclusion_counts={
        "proposal_count": 1, "adopted_action_count": 1, "rejected_action_count": 1,
        "has_dissent_memo": True,
    })
    listed_invalid = shape_meeting_list(
        {"items": [invalid_synth]}, is_operator=True, caller_user_id="operator", snapshot_at="t",
    )
    assert listed_invalid["items"][0]["conclusion"] is None


# --- CONSULT-ORIGINAL-CHAIR-REVIEW-READBACK-20261204 ---

_CHENGCHUAN_PERSONA = "persona-6507750312870d03a241"
_CHENGCHUAN_ORIGIN = "mtg-9857b34f04dac356"
_CHENGCHUAN_REVIEW = "mtg-59471efd53feb455"
_CHENGCHUAN_TICKET = "rt-action-2062525f1f69efb40a3dee02571203bc"
_CHENGCHUAN_FOLLOWUP = "rt-action-2bebc64659c5aa1913b5e06bea047e92"
_CHENGCHUAN_SERIES = {"meeting_type": "MT-1", "subject_ref": f"pool:{_CHENGCHUAN_PERSONA}"}
_EXPECTED_CHENGCHUAN_REF = {
    "action_id": _CHENGCHUAN_TICKET,
    "origin_meeting_id": _CHENGCHUAN_ORIGIN,
    "reviewing_meeting_id": _CHENGCHUAN_REVIEW,
    "reviewing_meeting_href": f"/management/meetings/{_CHENGCHUAN_REVIEW}?action={_CHENGCHUAN_TICKET}",
    "submitted_revision": 1,
    "reason": "invalid_review_criterion_or_evidence",
    "detail": "criterion_changed",
    "reviewed_at": "2026-12-03T10:08:00Z",
}


def _chengchuan_origin_detail(*, live_state: str = "submitted", live_rev: int = 1, live_status: str = "ok",
                              review_decision=None, include_consultation_readback: bool = True):
    live_owner = (
        {
            "status": "ok",
            "ticket": {
                "action_id": _CHENGCHUAN_TICKET,
                "ticket_id": _CHENGCHUAN_TICKET,
                "meeting_id": _CHENGCHUAN_ORIGIN,
                "state": live_state,
                "revision": live_rev,
                "review_decision": review_decision,
            },
        }
        if live_status == "ok"
        else {"status": live_status, "reason": "research_owner_unavailable"}
    )
    action = {
        "action_id": _CHENGCHUAN_TICKET,
        "ticket_id": _CHENGCHUAN_TICKET,
        "assignee": _CHENGCHUAN_PERSONA,
        "assignee_kind": "persona",
        "deliverable": "research_note",
        "state": "open",
        "live_owner_status": live_owner,
    }
    if include_consultation_readback and live_status == "ok" and live_state == "submitted" and live_rev == 1:
        action["last_failed_chair_review"] = dict(_EXPECTED_CHENGCHUAN_REF)
    detail = {
        "meeting_id": _CHENGCHUAN_ORIGIN,
        "tenant_id": "tenant-dev",
        "meeting_type": "MT-1",
        "meeting_series": dict(_CHENGCHUAN_SERIES),
        "status": "closed",
        "outcome": "actions_adopted",
        "chair_persona_id": _CHENGCHUAN_PERSONA,
        "convened_by": {"id": _CHENGCHUAN_PERSONA, "kind": "persona"},
        "participants": [{"persona_id": _CHENGCHUAN_PERSONA, "role": "chair"}],
        "actions": [copy.deepcopy(action)],
        "prior_actions": [],
        "synthesis": {
            "outcome": "actions_adopted",
            "proposals": [],
            "actions": [copy.deepcopy(action)],
            "action_reviews": [],
            "rejected_actions": [],
        },
        "created_at": "2026-11-25T10:00:00Z",
        "closed_at": "2026-11-25T10:05:00Z",
    }
    if include_consultation_readback:
        detail["chair_review_readback"] = {"status": "ok", "source": "consultation"}
    return detail


def _chengchuan_review_detail(*, live_state: str = "submitted", live_rev: int = 1, live_status: str = "ok",
                              review_decision=None, extra_prior_action=None, extra_rejected=None,
                              include_consultation_readback: bool = True,
                              include_current_failed_ref: bool = True,
                              extra_owner_failures=None):
    live_owner = (
        {
            "status": "ok",
            "ticket": {
                "action_id": _CHENGCHUAN_TICKET,
                "ticket_id": _CHENGCHUAN_TICKET,
                "meeting_id": _CHENGCHUAN_ORIGIN,
                "state": live_state,
                "revision": live_rev,
                "review_decision": review_decision,
            },
        }
        if live_status == "ok"
        else {"status": live_status, "reason": "research_owner_unavailable"}
    )
    prior_action = {
        "action_id": _CHENGCHUAN_TICKET,
        "ticket_id": _CHENGCHUAN_TICKET,
        "meeting_id": _CHENGCHUAN_ORIGIN,
        "state": "submitted",
        "revision": 1,
        "owner": _CHENGCHUAN_PERSONA,
        "assignee_kind": "persona",
        "live_owner_status": live_owner,
    }
    if (
        include_consultation_readback
        and include_current_failed_ref
        and live_status == "ok"
        and live_state == "submitted"
        and live_rev == 1
        and review_decision is None
    ):
        prior_action["last_failed_chair_review"] = dict(_EXPECTED_CHENGCHUAN_REF)
    prior_actions = [prior_action]
    if extra_prior_action is not None:
        prior_actions.append(extra_prior_action)
    rejected_actions = [
        {
            "action_id": _CHENGCHUAN_TICKET,
            "reason": "invalid_review_criterion_or_evidence",
            "detail": "criterion_changed",
        }
    ]
    if extra_rejected is not None:
        rejected_actions.append(extra_rejected)
    followup = {
        "action_id": _CHENGCHUAN_FOLLOWUP,
        "ticket_id": _CHENGCHUAN_FOLLOWUP,
        "assignee": _CHENGCHUAN_PERSONA,
        "assignee_kind": "persona",
        "state": "open",
        "live_owner_status": {
            "status": "ok",
            "ticket": {
                "action_id": _CHENGCHUAN_FOLLOWUP,
                "ticket_id": _CHENGCHUAN_FOLLOWUP,
                "meeting_id": _CHENGCHUAN_REVIEW,
                "state": "submitted",
                "revision": 1,
                "review_decision": None,
            },
        },
    }
    detail = {
        "meeting_id": _CHENGCHUAN_REVIEW,
        "tenant_id": "tenant-dev",
        "meeting_type": "MT-1",
        "meeting_series": dict(_CHENGCHUAN_SERIES),
        "status": "closed",
        "outcome": "actions_adopted",
        "chair_persona_id": _CHENGCHUAN_PERSONA,
        "convened_by": {"id": _CHENGCHUAN_PERSONA, "kind": "persona"},
        "participants": [{"persona_id": _CHENGCHUAN_PERSONA, "role": "chair"}],
        "actions": [copy.deepcopy(followup)],
        "prior_actions": prior_actions,
        "synthesis": {
            "outcome": "actions_adopted",
            "proposals": [],
            "actions": [copy.deepcopy(followup)],
            "action_reviews": [],
            "rejected_actions": rejected_actions,
            "dissent_memo_id": "mem-5947-dissent",
        },
        "created_at": "2026-12-03T10:00:00Z",
        "closed_at": "2026-12-03T10:08:00Z",
    }
    if include_consultation_readback:
        owner_failures = [dict(_EXPECTED_CHENGCHUAN_REF)]
        if extra_owner_failures:
            owner_failures.extend(copy.deepcopy(extra_owner_failures))
        detail["prior_action_review_failures"] = owner_failures
        detail["chair_review_readback"] = {"status": "ok", "source": "consultation"}
    return detail


def test_reviewing_meeting_preserves_conclusion_counts_and_exposes_only_actual_review_failures():
    from services.control_plane.bff.meetings import client as meetings_client

    # BFF must not keep a duplicate historical derivation or secondary detail lookup helper.
    assert not hasattr(meetings_client, "extract_embedded_failed_chair_reviews")
    assert not hasattr(meetings_client, "extract_meeting_detail_submitted_action_lookup_keys")

    # Reviewing meeting: conclusion keeps rejected_action_count=1 and exposes 1 actual review failure.
    review_shaped = shape_meeting_detail(
        _chengchuan_review_detail(),
        is_operator=True,
        caller_user_id="op-1",
        snapshot_at="2026-12-04T17:00:00Z",
        tenant_id="tenant-dev",
    )
    assert review_shaped["conclusion"] == {
        "proposal_count": 0,
        "adopted_action_count": 1,
        "rejected_action_count": 1,
        "has_dissent_memo": True,
        "convened_by_kind": "persona",
    }
    assert review_shaped["prior_action_review_failures"] == [_EXPECTED_CHENGCHUAN_REF]
    assert review_shaped["prior_actions"][0]["last_failed_chair_review"] == _EXPECTED_CHENGCHUAN_REF
    assert "last_failed_chair_review" not in review_shaped["actions"][0]

    # When Consultation cleared current last_failed_chair_review (e.g. later effective chair decision
    # awaiting Research receipt), BFF must NOT re-derive it from older rejected_actions.
    cleared_while_submitted = shape_meeting_detail(
        _chengchuan_review_detail(include_current_failed_ref=False),
        is_operator=True,
        caller_user_id="op-1",
        snapshot_at="2026-12-04T17:00:00Z",
        tenant_id="tenant-dev",
    )
    assert "last_failed_chair_review" not in cleared_while_submitted["prior_actions"][0]
    assert cleared_while_submitted["prior_action_review_failures"] == [_EXPECTED_CHENGCHUAN_REF]
    assert cleared_while_submitted["meta"]["surfaces"]["chair_review_readback"]["status"] == "ok"

    # Legacy Consultation payload lacking chair_review_readback / prior_action_review_failures:
    # BFF must NOT infer from rejected_actions; keeps original submitted state and marks readback unavailable.
    legacy_review = shape_meeting_detail(
        _chengchuan_review_detail(include_consultation_readback=False),
        is_operator=True,
        caller_user_id="op-1",
        snapshot_at="2026-12-04T17:00:00Z",
        tenant_id="tenant-dev",
    )
    assert legacy_review["conclusion"]["rejected_action_count"] == 1
    assert legacy_review["prior_action_review_failures"] == []
    assert "last_failed_chair_review" not in legacy_review["prior_actions"][0]
    assert legacy_review["meta"]["surfaces"]["chair_review_readback"] == {
        "status": "unavailable",
        "source": "consultation",
        "reason": "chair_review_readback_not_provided",
        "snapshot_at": "2026-12-04T17:00:00Z",
    }

    # Index-only proposal rejection keeps conclusion.rejected_action_count=1 but 0 review failures.
    b6da_raw = copy.deepcopy(RECORDED_ROWS[0])
    b6da_raw.update(status="closed", meeting_series={"meeting_type": "MT-2", "subject_ref": "persona:p1"})
    b6da_shaped = shape_meeting_detail(
        b6da_raw, is_operator=True, caller_user_id="op-1", snapshot_at="t", tenant_id="tenant-dev",
    )
    assert b6da_shaped["conclusion"]["rejected_action_count"] == 1
    assert b6da_shaped["prior_action_review_failures"] == []

    # Current authoritative revision/disposition wins over older failed attempt.
    for live_kwargs in (
        {"live_state": "submitted", "live_rev": 2},
        {"live_state": "returned", "live_rev": 2, "review_decision": {"decision": "return", "submission_revision": 1}},
        {"live_state": "accepted", "live_rev": 2, "review_decision": {"decision": "accept", "submission_revision": 1}},
    ):
        superseded = shape_meeting_detail(
            _chengchuan_review_detail(**live_kwargs),
            is_operator=True,
            caller_user_id="op-1",
            snapshot_at="t",
            tenant_id="tenant-dev",
        )
        assert "last_failed_chair_review" not in superseded["prior_actions"][0]
        assert superseded["prior_action_review_failures"] == [_EXPECTED_CHENGCHUAN_REF]

    # Research outage on reviewing meeting keeps card usable and reports unavailable readback surface.
    outage = shape_meeting_detail(
        _chengchuan_review_detail(live_status="unavailable"),
        is_operator=True,
        caller_user_id="op-1",
        snapshot_at="t",
        tenant_id="tenant-dev",
    )
    assert outage["prior_actions"][0]["ticket_id"] == _CHENGCHUAN_TICKET
    assert "last_failed_chair_review" not in outage["prior_actions"][0]
    assert outage["meta"]["surfaces"]["chair_review_readback"]["status"] == "unavailable"


def test_bff_meetings_routes_expose_identical_ref_viewer_visibility_and_outage_fallback():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from services.control_plane.bff.meetings.router import create_meetings_router

    calls: list[tuple[str, Any]] = []
    mode = {"legacy_no_readback": False}

    class _FakeOwnerClient:
        def __init__(self, tenant_id: str, actor_id: str) -> None:
            self.tenant_id = tenant_id
            self.actor_id = actor_id

        def get_meeting(self, meeting_id: str):
            calls.append(("get_meeting", meeting_id))
            if meeting_id == _CHENGCHUAN_ORIGIN:
                return _chengchuan_origin_detail(include_consultation_readback=not mode["legacy_no_readback"])
            if meeting_id == _CHENGCHUAN_REVIEW:
                return _chengchuan_review_detail(include_consultation_readback=not mode["legacy_no_readback"])
            raise AssertionError(f"unexpected meeting {meeting_id}")

        def lookup_failed_chair_reviews(self, items):
            calls.append(("lookup_failed_chair_reviews", list(items)))
            raise AssertionError("meeting detail router must never issue a secondary lookup call")

    def _extract_identity(auth_header, **_kw):
        role = "operator" if "operator" in str(auth_header or "") else "viewer"
        sub = "op-dev" if role == "operator" else "viewer-dev"
        return SimpleNamespace(
            operator_id=sub,
            roles=[role],
            tenant_id="tenant-dev",
            claims={"sub": sub, "tenant_id": "tenant-dev"},
        )

    app = FastAPI()
    app.include_router(
        create_meetings_router(
            extract_identity=_extract_identity,
            require_read_role=lambda _id: None,
            require_operator_role=lambda _id: None,
            utc_now=lambda: "2026-12-04T17:10:00Z",
            client_factory=lambda tenant_id, actor_id: _FakeOwnerClient(tenant_id, actor_id),
        )
    )
    tc = TestClient(app)

    # 1. Both operator and viewer get identical safe ref across original & reviewing routes;
    #    each page makes exactly 1 get_meeting call and 0 extra lookup calls.
    for role_auth in ("Bearer operator-token", "Bearer viewer-token"):
        for path in (
            f"/bff/management/meetings/{_CHENGCHUAN_ORIGIN}",
            f"/bff/meetings/{_CHENGCHUAN_ORIGIN}",
        ):
            calls.clear()
            r = tc.get(path, headers={"Authorization": role_auth})
            assert r.status_code == 200, r.text
            assert calls == [("get_meeting", _CHENGCHUAN_ORIGIN)]
            body = r.json()
            assert body["actions"][0]["last_failed_chair_review"] == _EXPECTED_CHENGCHUAN_REF
            assert body["synthesis"]["actions"][0]["last_failed_chair_review"] == _EXPECTED_CHENGCHUAN_REF
            assert body["data"]["actions"][0]["last_failed_chair_review"] == _EXPECTED_CHENGCHUAN_REF
            assert body["meta"]["surfaces"]["chair_review_readback"]["status"] == "ok"
            if role_auth == "Bearer viewer-token":
                assert _CHENGCHUAN_PERSONA not in json.dumps(body["actions"][0])

        calls.clear()
        r_rev = tc.get(f"/bff/management/meetings/{_CHENGCHUAN_REVIEW}", headers={"Authorization": role_auth})
        assert r_rev.status_code == 200, r_rev.text
        assert calls == [("get_meeting", _CHENGCHUAN_REVIEW)]
        rev_body = r_rev.json()
        assert rev_body["prior_actions"][0]["last_failed_chair_review"] == _EXPECTED_CHENGCHUAN_REF
        assert rev_body["prior_action_review_failures"] == [_EXPECTED_CHENGCHUAN_REF]
        assert "last_failed_chair_review" not in rev_body["actions"][0]
        assert rev_body["meta"]["surfaces"]["chair_review_readback"]["status"] == "ok"

    # 2. Legacy Consultation without chair_review_readback makes ZERO secondary calls,
    #    keeps the original ticket/meeting usable, and flags chair_review_readback unavailable.
    mode["legacy_no_readback"] = True
    for meeting_id, action_key in ((_CHENGCHUAN_ORIGIN, "actions"), (_CHENGCHUAN_REVIEW, "prior_actions")):
        calls.clear()
        r_legacy = tc.get(f"/bff/management/meetings/{meeting_id}", headers={"Authorization": "Bearer operator-token"})
        assert r_legacy.status_code == 200, r_legacy.text
        assert calls == [("get_meeting", meeting_id)]
        legacy_body = r_legacy.json()
        assert legacy_body[action_key][0]["ticket_id"] == _CHENGCHUAN_TICKET
        assert "last_failed_chair_review" not in legacy_body[action_key][0]
        assert legacy_body["prior_action_review_failures"] == []
        assert legacy_body["meta"]["surfaces"]["chair_review_readback"] == {
            "status": "unavailable",
            "source": "consultation",
            "reason": "chair_review_readback_not_provided",
            "snapshot_at": "2026-12-04T17:10:00Z",
        }

    # 3. Private/withheld prior_action for a non-owning viewer must not leak into prior_action_review_failures
    #    or last_failed_chair_review even when Consultation included them.
    trader_ref = {
        "action_id": "rt-trader-private",
        "origin_meeting_id": "mtg-trader-origin",
        "reviewing_meeting_id": _CHENGCHUAN_REVIEW,
        "reviewing_meeting_href": f"/management/meetings/{_CHENGCHUAN_REVIEW}?action=rt-trader-private",
        "submitted_revision": 1,
        "reason": "invalid_review_criterion_or_evidence",
        "detail": "criterion_changed",
        "reviewed_at": "2026-12-03T10:08:00Z",
    }
    trader_prior = {
        "action_id": "rt-trader-private",
        "ticket_id": "rt-trader-private",
        "meeting_id": "mtg-trader-origin",
        "state": "submitted",
        "revision": 1,
        "trader_id": "trader-alice",
        "last_failed_chair_review": dict(trader_ref),
        "live_owner_status": {
            "status": "ok",
            "ticket": {
                "action_id": "rt-trader-private",
                "ticket_id": "rt-trader-private",
                "meeting_id": "mtg-trader-origin",
                "state": "submitted",
                "revision": 1,
            },
        },
    }
    trader_rej = {
        "action_id": "rt-trader-private",
        "reason": "invalid_review_criterion_or_evidence",
        "detail": "criterion_changed",
    }
    viewer_shaped = shape_meeting_detail(
        _chengchuan_review_detail(
            extra_prior_action=trader_prior,
            extra_rejected=trader_rej,
            extra_owner_failures=[trader_ref],
        ),
        is_operator=False,
        caller_user_id="trader-bob",
        snapshot_at="t",
        tenant_id="tenant-dev",
    )
    assert all(f["action_id"] != "rt-trader-private" for f in viewer_shaped["prior_action_review_failures"])
    assert "rt-trader-private" not in json.dumps(viewer_shaped["prior_actions"])
    assert viewer_shaped["prior_action_review_failures"] == [_EXPECTED_CHENGCHUAN_REF]


def test_subsequent_chair_decision_awaiting_research_receipt_keeps_consultation_and_bff_in_sync(tmp_path, monkeypatch):
    """Regression for reviewer repro: later effective chair decision pending Research receipt."""
    from fastapi.testclient import TestClient
    from services.consultation import main as consult_main, meeting_outputs
    from services.consultation.store import ConsultationStore
    from services.consultation.tests import test_persona_meeting_routes as consult_fixtures
    from services.consultation.workflow_state import WorkflowStateStore

    store = ConsultationStore(str(tmp_path / "consult"))
    wf = WorkflowStateStore(str(tmp_path / "consult_wf.sqlite3"))
    monkeypatch.setattr(consult_main, "store", store)
    monkeypatch.setattr(consult_main, "workflow_state", wf)
    monkeypatch.setenv("CONSULTATION_ALLOW_INSECURE_DEV_AUTH", "1")
    consult_fixtures._seed_chengchuan_incident_meetings(store, tenant=consult_fixtures.TENANT)

    live = {
        "status": "ok",
        "ticket": {
            "ticket_id": _CHENGCHUAN_TICKET,
            "action_id": _CHENGCHUAN_TICKET,
            "meeting_id": _CHENGCHUAN_ORIGIN,
            "state": "submitted",
            "revision": 1,
            "review_decision": None,
        },
    }

    def _current_status(tenant, tid, **kwargs):
        assert tenant == consult_fixtures.TENANT
        return copy.deepcopy(live) if tid == _CHENGCHUAN_TICKET else {"status": "unavailable", "reason": "not_in_test"}

    monkeypatch.setattr(meeting_outputs, "read_action_status", _current_status)
    tc = TestClient(consult_main.app)

    def _read_pair(meeting_id: str, action_field: str):
        resp = tc.get(f"/api/consult/meetings/{meeting_id}", headers=consult_fixtures._headers())
        assert resp.status_code == 200, resp.text
        raw = resp.json()
        shaped = shape_meeting_detail(
            raw,
            is_operator=True,
            caller_user_id="local-operator",
            snapshot_at="2026-12-05T10:00:00Z",
            tenant_id=consult_fixtures.TENANT,
        )

        def _obs(detail):
            row, = [a for a in detail[action_field] if a.get("action_id") == _CHENGCHUAN_TICKET]
            return {
                "current_notice": (row.get("last_failed_chair_review") or {}).get("reviewing_meeting_id"),
                "historical_failed_attempts": len(detail["prior_action_review_failures"]),
                "research_current_state": row["live_owner_status"]["ticket"]["state"],
            }

        return _obs(raw), _obs(shaped)

    # Stage 1: initial failed review (both Consultation and BFF expose reviewing_meeting_id).
    c1, b1 = _read_pair(_CHENGCHUAN_REVIEW, "prior_actions")
    assert c1 == b1 == {
        "current_notice": _CHENGCHUAN_REVIEW,
        "historical_failed_attempts": 1,
        "research_current_state": "submitted",
    }
    co1, bo1 = _read_pair(_CHENGCHUAN_ORIGIN, "actions")
    assert co1 == bo1 == {
        "current_notice": _CHENGCHUAN_REVIEW,
        "historical_failed_attempts": 0,
        "research_current_state": "submitted",
    }

    # Stage 2: later chair meeting records effective accept on rev 1, Research receipt still pending (submitted rev 1).
    later = copy.deepcopy(store.get_meeting(_CHENGCHUAN_REVIEW))
    later_id = "mtg-local-subsequent-recorded-chair"
    later.update(meeting_id=later_id, created_at="2026-12-04T10:00:00Z", closed_at="2026-12-04T10:08:00Z")
    later["synthesis"].update(
        rejected_actions=[],
        actions=[],
        action_reviews=[
            {
                "action_id": _CHENGCHUAN_TICKET,
                "submitted_revision": 1,
                "decision": "accept",
                "reason": "The original note meets its recorded criterion.",
                "acceptance_criterion": "Original criterion",
                "evidence_refs": [
                    {
                        "kind": "research_note",
                        "artifact_id": "note-controlled",
                        "checksum": "a" * 64,
                        "tenant_id": consult_fixtures.TENANT,
                    }
                ],
            }
        ],
    )
    later["action_review_dispatches"] = [{"action_id": _CHENGCHUAN_TICKET, "state": "dispatch_pending"}]
    store.put_meeting(later)

    c2, b2 = _read_pair(_CHENGCHUAN_REVIEW, "prior_actions")
    assert c2 == b2 == {
        "current_notice": None,
        "historical_failed_attempts": 1,
        "research_current_state": "submitted",
    }
    co2, bo2 = _read_pair(_CHENGCHUAN_ORIGIN, "actions")
    assert co2 == bo2 == {
        "current_notice": None,
        "historical_failed_attempts": 0,
        "research_current_state": "submitted",
    }

    # Stage 3: Research receipt arrives (accepted rev 2).
    live["ticket"].update(
        state="accepted",
        revision=2,
        review_decision={"decision": "accept", "review_source": later_id, "submission_revision": 1},
    )
    c3, b3 = _read_pair(_CHENGCHUAN_REVIEW, "prior_actions")
    assert c3 == b3 == {
        "current_notice": None,
        "historical_failed_attempts": 1,
        "research_current_state": "accepted",
    }
