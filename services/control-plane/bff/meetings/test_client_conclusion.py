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
