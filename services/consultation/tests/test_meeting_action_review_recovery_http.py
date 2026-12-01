"""Recovery through the executor's real authenticated HTTP read (detail) and /sync routes.

The detail route is a display projection; recovery must never write it back.
The Consultation owner merges only the recovered review fields into its
authoritative stored record.
"""

from __future__ import annotations

import threading
from copy import deepcopy
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from services.consultation import main, meeting_outputs, meetings as meetings_mod, workflow_executor as executor
from services.consultation.tests.test_meeting_action_review_evidence_binding import (  # noqa: F401 - fixtures
    CHAIR, SOURCE, TENANT, TICKET, W49, chair_contribution, closed_w49, owner, recover, store,
)
from services.consultation.tests.test_persona_meeting_routes import SERVICE_TOKEN

REVIEW_FIELDS = ("action_review_recoveries", "action_review_dispatches")


@pytest.fixture
def http_proxy(monkeypatch, owner, store):
    monkeypatch.setenv("CONSULTATION_AUTH_REQUIRED", "true")
    monkeypatch.setenv("CONSULTATION_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("PANTHEON_TENANT_ID", TENANT)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "workflow_state", None)
    real_status = meeting_outputs.read_action_status
    monkeypatch.setattr(meeting_outputs, "read_action_status",
                        lambda tenant_id, ticket_id, **kw: real_status(tenant_id, ticket_id, transport=owner))
    with TestClient(main.app) as client:
        def request(url, *, method, headers, timeout_seconds, payload=None):
            response = client.request(method, urlsplit(url).path, headers=headers, json=payload)
            if not response.is_success:
                import io
                import urllib.error
                raise urllib.error.HTTPError(url, response.status_code, "refused", {}, io.BytesIO(response.content))
            return response.json()
        monkeypatch.setattr(executor, "_json_request", request)
        yield lambda: executor._HttpMeetingStoreProxy(executor.ExecutorConfig.from_env(), W49, "trace-test")


def _original(owner, store, *, other_action):
    closed_w49(owner, store)
    original = store.get_meeting(W49)
    original["participants"] = [{"persona_id": CHAIR, "role": "chair", "style": "momentum", "origin": "institutional",
                                 "agora_user_id": None, "trading": True, "can_sponsor": True}]
    original["operator_review"] = {"reviewed_by": "op-1", "note": "kept"}
    if other_action:
        original["synthesis"]["actions"].append({"ticket_id": "rt-other-original", "deliverable": "Separate task"})
    store.put_meeting(original)
    return deepcopy(store.get_meeting(W49))


def _assert_only_review_fields_changed(start, end):
    end = deepcopy(end)
    assert len(end.pop("action_review_recoveries")) == len(end.pop("action_review_dispatches")) == 1
    reviews = end["synthesis"].pop("action_reviews")
    assert reviews[:-1] == start["synthesis"]["action_reviews"] and reviews[-1]["action_id"] == TICKET
    start = {k: v for k, v in deepcopy(start).items() if k not in REVIEW_FIELDS}
    start["synthesis"].pop("action_reviews")
    assert end == start  # raw stored original equal outside the three review fields


@pytest.mark.parametrize("other_action", [False, True])
def test_http_recovery_changes_only_the_three_review_fields(owner, store, tmp_path, http_proxy, other_action):
    start = _original(owner, store, other_action=other_action)
    result = recover(http_proxy(), owner, tmp_path, apply=True)
    assert result["dispatch"]["status"] == "recorded"
    _assert_only_review_fields_changed(start, store.get_meeting(W49))
    # Retry over HTTP: same idempotent Research command, no further meeting change.
    settled = deepcopy(store.get_meeting(W49))
    again = recover(http_proxy(), owner, tmp_path, apply=True)
    assert again["already_recovered"] and again["dispatch"]["status"] == "recorded"
    assert store.get_meeting(W49) == settled and len(owner.patches) == 1


def test_http_concurrent_apply_records_one_owner_event_and_one_merge(owner, store, tmp_path, http_proxy):
    start = _original(owner, store, other_action=True)
    results, errors = [], []

    def run():
        try:
            results.append(recover(http_proxy(), owner, tmp_path, apply=True))
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) + len(errors) == 4 and results
    assert all(isinstance(e, meetings_mod.ReviewRecoveryRefused) for e in errors), errors
    assert len(owner.patches) == 1 and len(owner.tickets[TICKET]["lifecycle_history"]) == 1
    assert recover(http_proxy(), owner, tmp_path, apply=True)["dispatch"]["status"] == "recorded"
    _assert_only_review_fields_changed(start, store.get_meeting(W49))


def test_owner_refuses_a_review_that_does_not_bind_to_its_stored_snapshot(owner, store, tmp_path, http_proxy):
    start = _original(owner, store, other_action=False)
    review = meetings_mod._validate_adopted_actions(
        {"actions": [], "action_reviews": [chair_contribution().event_content["synthesis"]["action_reviews"][0]]},
        start, set())[1][0]
    update = {"action_review": review, "recovery": {"action_id": TICKET, "decision": "accept",
                                                    "submitted_revision": 3, "source": SOURCE}}
    for tampered, reason in (
        ({**update, "action_review": {**review, "decision": "return"}}, "recovery_record_mismatch"),
        ({**update, "action_review": {**review, "submitted_revision": 2}}, "review_does_not_bind"),
        ({**update, "action_review": {**review, "evidence_refs": [{**review["evidence_refs"][0], "checksum": "f" * 64}]}},
         "review_does_not_bind"),
        ({**update, "action_review": {**review, "acceptance_criterion": "Changed"}}, "review_does_not_bind"),
        ({"action_review": review}, "malformed_review_recovery"),
    ):
        with pytest.raises(meetings_mod.ReviewRecoveryRefused, match="owner_refused:" + reason):
            http_proxy().sync_action_review_recovery(tampered)
    assert store.get_meeting(W49) == start and owner.patches == []


def test_owner_never_overwrites_a_different_stored_disposition(owner, store, tmp_path, http_proxy):
    start = _original(owner, store, other_action=False)
    stored = deepcopy(start)
    stored["synthesis"]["action_reviews"] = [{"action_id": TICKET, "decision": "return"}]
    store.put_meeting(stored)
    with pytest.raises(meetings_mod.ReviewRecoveryRefused, match="conflicting_prior_disposition_in_meeting"):
        recover(http_proxy(), owner, tmp_path, apply=True)
    assert store.get_meeting(W49) == stored and owner.patches == []
