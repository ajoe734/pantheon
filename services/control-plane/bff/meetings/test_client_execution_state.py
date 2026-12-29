"""Execution-state + topic_summary shaping (recorded hosted shapes 2026-11-20)."""
from __future__ import annotations

from services.control_plane.bff.meetings import client as mc
from services.control_plane.bff.meetings.client import (
    MeetingsOwnerClient,
    parse_topic_summary,
    shape_meeting_detail,
    shape_meeting_list,
)

_ES = {
    "status": "dead_letter", "attempt_count": 3, "max_attempts": 3,
    "last_error": "provider timeout", "updated_at": "2026-11-19T01:00:00+00:00",
}


def _raw(mid, topic, mtype="MT-1"):
    return {
        "meeting_id": mid, "meeting_type": mtype, "topic": topic, "status": "convened",
        "round": 0, "participants": [], "execution_state": dict(_ES),
        "effective_status": "execution_failed", "created_at": "2026-11-19T00:00:00Z",
    }


def test_topic_templates_parse_structured():
    a = parse_topic_summary("Pool evolution review for persona-alpha-1 (2026-W47)")
    assert a == {"kind": "pool_evolution_review", "subject_persona_id": "persona-alpha-1",
                 "period": "2026-W47", "lesson_count": None, "has_note": False}
    b = parse_topic_summary("Optimisation review for persona-beta: lessons:4")
    assert b == {"kind": "optimisation_review", "subject_persona_id": "persona-beta",
                 "period": None, "lesson_count": 4, "has_note": False}
    assert parse_topic_summary("Quarterly strategy chat") is None
    assert parse_topic_summary(None) is None


def test_list_passes_execution_state_and_dead_letter_count():
    payload = {
        "items": [
            _raw("m-1", "Pool evolution review for persona-alpha (2026-W47)"),
            _raw("m-2", "Optimisation review for persona-beta: lessons:4", "MT-2"),
        ],
        "next_cursor": None,
        "summary": {"dead_letter_count": 2},
    }
    out = shape_meeting_list(payload, is_operator=True, caller_user_id="u", snapshot_at="t")
    it = out["items"][0]
    assert it["topic"].startswith("Pool evolution review")  # unchanged
    assert it["topic_summary"]["subject_persona_id"] == "persona-alpha"
    assert it["effective_status"] == "execution_failed" and it["status"] == "convened"
    assert it["execution_state"]["attempt_count"] == 3
    assert out["data"]["summary"]["dead_letter_count"] == 2
    assert out["data"]["summary"]["open_count"] == 0


def test_detail_passes_execution_state_and_topic_summary():
    d = shape_meeting_detail(
        _raw("m-2", "Optimisation review for persona-beta: lessons:4", "MT-2"),
        is_operator=True, caller_user_id="u", snapshot_at="t",
    )
    assert d["effective_status"] == "execution_failed"
    assert d["execution_state"]["last_error"] == "provider timeout"
    assert d["topic_summary"]["lesson_count"] == 4
    assert d["data"]["topic_summary"]["kind"] == "optimisation_review"


def test_client_forwards_include_failed_and_summary(monkeypatch):
    calls = []

    def fake_call(self, method, path, **kw):
        calls.append(path)
        return {"items": [_raw("m-1", "x")], "next_cursor": None, "summary": {"dead_letter_count": 1}}

    monkeypatch.setattr(MeetingsOwnerClient, "_call", fake_call)
    monkeypatch.setattr(MeetingsOwnerClient, "__init__", lambda self, *a, **k: setattr(self, "tenant_id", None))
    out = MeetingsOwnerClient("t", "a").list_meetings(status="upcoming", include_failed=True)
    assert "include_failed=true" in calls[0]
    assert out["summary"] == {"dead_letter_count": 1}
    MeetingsOwnerClient("t", "a").list_meetings(status="upcoming")
    assert "include_failed" not in calls[1]


# Synthetic W48-shaped record: no hosted identities or user credentials.
def anonymous_reference_meeting():
    actor = 'persona-synthetic-chair'
    review = f'Next MT-1 pool evolution review for {actor}.'
    action = {
        'action_id': 'rt-action-synthetic', 'ticket_id': 'rt-action-synthetic',
        'assignee': actor, 'assignee_kind': 'persona', 'state': 'open', 'revision': 0,
        'deliverable': 'research_note', 'acceptance_criterion': 'Compare pool v7 baseline and artifact-paper-synthetic.',
        'next_review': review,
        'source_refs': [f'pool:{actor}:v7', 'artifact-paper-synthetic', 'pool:persona-unrelated:v3',
                        f'pool:{actor}-extended:v2'],
        'evidence_refs': [
            {'id': 'evidence-safe', 'href': '/management/evidence/evidence-safe', 'tenant_id': 'tenant-a'},
            {'id': f'pool:{actor}:v7', 'href': f'/management/personas/{actor}'},
            {'id': 'evidence-safe-2', 'href': f'/management/evidence/evidence-safe-2?actor={actor}',
             'technical_details': {'summary': f'Checked by {actor}', 'digest': 'digest-synthetic'}},
            {'href': f'/management/personas/{actor}'},
            {'id': 'foreign', 'tenant_id': 'tenant-b'},
            {'id': 'private', 'memory_layer': 'private'},
        ],
        'live_owner_status': {'status': 'ok', 'ticket': {
            'ticket_id': 'rt-action-synthetic', 'state': 'open', 'revision': 0,
            'assignee': actor, 'assignee_kind': 'persona', 'required_actor': actor,
            'next_review': review, 'downstream': {'id': 'rt-action-synthetic',
                'href': '/api/v1/research/tickets/rt-action-synthetic'},
        }},
    }
    return {
        'meeting_id': 'mtg-synthetic-w48', 'tenant_id': 'tenant-a', 'status': 'closed',
        'participants': [
            {'persona_id': actor, 'role': 'chair', 'style': 'analytical'},
            {'persona_id': 'persona-synthetic-risk', 'role': 'risk_reviewer', 'style': 'cautious'},
        ],
        'rounds': [{'round': 1, 'positions': [{'persona_id': actor, 'label': 'A',
            'summary': 'Check the baseline', 'stance': 'hold', 'citations': ['evidence-safe']}]}],
        'participant_action_capabilities': [
            {'persona_id': actor, 'can_receive_persona_action': True, 'allowed_deliverables': ['research_note']},
            {'persona_id': 'persona-synthetic-risk', 'can_receive_persona_action': False,
             'allowed_deliverables': [], 'restrictions': ['advisory_only']},
        ],
        'synthesis': {'actions': [action]},
    }


def test_anonymous_reference_projection_handles_nested_snapshot_without_root_actor():
    raw = anonymous_reference_meeting()
    action = raw['synthesis']['actions'][0]
    # An archived/projection record may retain identity only in its owner snapshot.
    action.pop('assignee')
    raw['participants'] = []
    result = shape_meeting_detail(raw, is_operator=False, caller_user_id='viewer', snapshot_at='t')
    shaped = result['actions'][0]
    assert shaped['next_review'] == 'Next MT-1 pool evolution review for #?.'
    assert shaped['source_refs'] == ['artifact-paper-synthetic', 'pool:persona-unrelated:v3',
                                     'pool:persona-synthetic-chair-extended:v2']
    assert shaped['live_owner_status']['ticket']['next_review'] == shaped['next_review']


def test_reference_projection_never_synthesizes_a_target_or_changes_relative_timing():
    import copy

    raw = anonymous_reference_meeting()
    action = raw['synthesis']['actions'][0]
    actor = action.pop('assignee')
    action['owner'] = {'kind': 'persona', 'id': actor}
    action['next_review'] = f'Next MT-1 pool evolution review for {actor} after the 2026-W48 review.'
    action['source_refs'].extend([f'/management/personas/{actor.replace("p", "%70", 1)}',
                                 'artifact-persona-paper-synthetic'])
    raw['series_subject_ref'] = f'pool:{actor}'
    original = copy.deepcopy(raw)
    result = shape_meeting_detail(raw, is_operator=False, caller_user_id='reader', snapshot_at='t')
    assert result['actions'][0]['next_review'] == 'Next MT-1 pool evolution review for #? after the 2026-W48 review.'
    assert result['series_subject_ref'] is None
    assert result['actions'][0]['source_refs'] == ['artifact-paper-synthetic', 'pool:persona-unrelated:v3',
        'pool:persona-synthetic-chair-extended:v2', 'artifact-persona-paper-synthetic']
    assert raw == original


def test_parked_wait_open_count_uses_effective_failure():
    failed = dict(_raw("parked", "x"), status="waiting_for_evidence", round=2,
                  execution_state={**_ES, "attempt_count": 1920, "blocked_count": 3, "replay_count": 0})
    active = dict(failed, meeting_id="live", effective_status="waiting_for_evidence",
                  execution_state={"status": "pending", "blocked_count": 0})
    opts = dict(is_operator=True, caller_user_id="u", snapshot_at="t")
    visible = shape_meeting_list({"items": [failed, active]}, **opts)
    assert visible["data"]["summary"]["open_count"] == 1
    assert visible["items"][0]["execution_state"]["blocked_count"] == 3
    assert shape_meeting_detail(failed, **opts)["effective_status"] == "execution_failed"
    hidden = shape_meeting_list({"items": [active], "summary": {"dead_letter_count": 1}}, **opts)
    assert hidden["data"]["summary"]["dead_letter_count"] == 1
    assert hidden["data"]["summary"]["open_count"] == 1


def _parked_wait_raw(mid: str = "mtg-wait-1", *, tenant_id: str = "tenant-a", question: str = "Need breakdown") -> dict:
    return {
        "meeting_id": mid,
        "tenant_id": tenant_id,
        "meeting_type": "MT-1",
        "topic": f"Wait {mid}",
        "status": "waiting_for_evidence",
        "effective_status": "waiting_for_evidence",
        "round": 2,
        "rounds": [
            {"round": 1, "positions": [{"persona_id": "persona-a", "label": "A", "summary": "r1"}]},
            {"round": 2, "positions": [{"persona_id": "persona-b", "label": "B", "summary": "r2"}]},
        ],
        "participants": [],
        "execution_state": {"status": "pending", "blocked_count": 0},
        "created_at": "2026-12-29T00:00:00Z",
        "wait_state": {
            "status": "waiting",
            "meeting_id": mid,
            "ticket_id": "rt-wait-001",
            "assignee": "persona-beta",
            "question": question,
            "deadline_at": "2026-12-30T00:00:00Z",
            "completed_rounds": [1, 2],
            "resumed_once": False,
            "calls_made": 4,
            "budget_used": {"calls_made": 4, "max_calls": 12},
            "reason": "INTERNAL_REASON_MUST_NOT_PASS",
            "waiting_for": "INTERNAL_WAITING_FOR",
            "private_text": "PRIVATE_WAIT_SECRET",
        },
    }


def test_wait_state_list_detail_parity_and_no_raw_passthrough():
    import copy

    raw = _parked_wait_raw(question="X" * 600)
    snapshot = copy.deepcopy(raw)
    expected = {
        "ticket_id": "rt-wait-001",
        "assignee": "persona-beta",
        "question": "X" * 500,
        "deadline_at": "2026-12-30T00:00:00Z",
    }
    sl = shape_meeting_list({"items": [raw]}, is_operator=True, caller_user_id="op", snapshot_at="t", tenant_id="tenant-a")
    sd = shape_meeting_detail(raw, is_operator=True, caller_user_id="op", snapshot_at="t", tenant_id="tenant-a")
    assert sl["items"][0]["wait_state"] == expected
    assert sl["data"]["items"][0]["wait_state"] == expected
    assert sd["wait_state"] == expected
    assert sd["data"]["wait_state"] == expected
    assert sl["data"]["summary"]["open_count"] == 1
    assert sl["data"]["summary"]["closed_count"] == 0
    for payload in (sl, sd):
        text = str(payload)
        for forbidden in ("budget_used", "calls_made", "completed_rounds", "resumed_once", "INTERNAL_REASON_MUST_NOT_PASS", "INTERNAL_WAITING_FOR", "PRIVATE_WAIT_SECRET"):
            assert forbidden not in text

    # Non-operator sees no wait_state on either list or detail (raw passthrough removed).
    vl = shape_meeting_list({"items": [raw]}, is_operator=False, caller_user_id="viewer", snapshot_at="t", tenant_id="tenant-a")
    vd = shape_meeting_detail(raw, is_operator=False, caller_user_id="viewer", snapshot_at="t", tenant_id="tenant-a")
    assert "wait_state" not in vl["items"][0]
    assert "wait_state" not in vd and "wait_state" not in vd["data"]
    assert raw == snapshot


def test_wait_state_bff_rejects_inactive_private_cross_tenant_and_malformed():
    import pytest

    cases = [
        lambda r: r.update(effective_status="execution_failed"),
        lambda r: r.update(execution_state={"status": "dead_letter", "blocked_count": 3}),
        lambda r: r.update(status="closed"),
        lambda r: r.update(canceled_at="2026-12-29T01:00:00Z"),
        lambda r: r.update(round=1),
        lambda r: r.update(round=True),
        lambda r: r.update(rounds=[]),
        lambda r: r.update(tenant_id="tenant-b"),
        lambda r: r.update(action_decision_frozen=True),
        lambda r: r.update(evidence_cutoff={"item_ids": []}),
        lambda r: r.update(synthesis={"outcome": "REVIEW"}),
        lambda r: r.update(minutes={"memo_id": "mem-1"}),
        lambda r: r["wait_state"].update(status="resumed"),
        lambda r: r["wait_state"].update(status="timed_out"),
        lambda r: r["wait_state"].update(resumed_once=True),
        lambda r: r["wait_state"].update(resumed_at="2026-12-29T02:00:00Z"),
        lambda r: r["wait_state"].update(meeting_id="mtg-other"),
        lambda r: r["wait_state"].update(completed_rounds=[1]),
        lambda r: r["wait_state"].update(tenant_id="tenant-b"),
        lambda r: r["wait_state"].update(relevance_scope="persona_private"),
        lambda r: r["wait_state"].update(is_private=True),
        lambda r: r["wait_state"].pop("question"),
        lambda r: r["wait_state"].update(deadline_at="2026-12-30"),
    ]
    for idx, mutate in enumerate(cases):
        raw = _parked_wait_raw(mid=f"mtg-neg-{idx}")
        mutate(raw)
        sl = shape_meeting_list({"items": [raw]}, is_operator=True, caller_user_id="op", snapshot_at="t", tenant_id="tenant-a")
        sd = shape_meeting_detail(raw, is_operator=True, caller_user_id="op", snapshot_at="t", tenant_id="tenant-a")
        assert "wait_state" not in sl["items"][0], idx
        assert "wait_state" not in sd and "wait_state" not in sd["data"], idx
    # Summary counts stay faithful for a dead-lettered parked wait.
    dead = _parked_wait_raw(mid="mtg-dead")
    dead.update(effective_status="execution_failed", execution_state={"status": "dead_letter", "blocked_count": 3})
    sl_dead = shape_meeting_list({"items": [dead], "summary": {"dead_letter_count": 1}}, is_operator=True, caller_user_id="op", snapshot_at="t", tenant_id="tenant-a")
    assert sl_dead["data"]["summary"]["open_count"] == 0
    assert sl_dead["data"]["summary"]["dead_letter_count"] == 1
    assert "wait_state" not in sl_dead["items"][0]
