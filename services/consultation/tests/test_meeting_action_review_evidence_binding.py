"""Chair review evidence binding and recovery, based on the real W49 衡岳 MT-1 incident.

On 2026-12-01 the qualified chair of tenant-dev / mtg-10c3352ec89c3bfd explicitly
accepted original ticket rt-action-16f4b51de06f6629684a6ab4402dbc5a (submitted
revision 3) citing its note by id plus the contextual meeting_action item.
Consultation compared that citation shape to Research's whole trusted envelope
and dropped the review. These tests replay that exact chair output against the
real read model, validator, review dispatcher and recovery path; Research is a
scripted boundary that mirrors the owner's CAS/idempotency/accept semantics.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
import threading
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from services.consultation import meetings as meetings_mod
from services.consultation import meeting_outputs as outputs
from services.consultation.store import ConsultationStore

_ADAPTER_DIR = Path(__file__).resolve().parents[2] / "openclaw-gateway-adapter"
if str(_ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(_ADAPTER_DIR))
from consultation_provider import _meeting_event_content_schema  # noqa: E402

TENANT = "tenant-dev"
W48 = "mtg-34ee6bcfe9cf8d22"
W49 = "mtg-10c3352ec89c3bfd"
TICKET = "rt-action-16f4b51de06f6629684a6ab4402dbc5a"
NOTE = "note-action-035ada7c5703b7e094ccde58d46069f2"
DIGEST = "80cde747e5b5beafaf37d76089ce3688e18130462385d7276e9686e07648e083"
CHAIR = "persona-ee7112a829d38b9135ac"
SERIES = {"meeting_type": "MT-1", "subject_ref": f"persona:{CHAIR}"}
CRITERION = (
    "Provide a paper-only note that records the exact telemetry baseline key, the owner records checked, "
    "and either the verified match or why it remains unresolved. Specify the required health window and "
    "expected observation cadence, compare them with timestamped paper observations, and document gaps. "
    "If baseline and coverage suffice, include reproducible high-water and drawdown calculations with "
    "source references and method; otherwise mark each unsupported metric unavailable without imputation. "
    "For any cited performance run, show the artifact and configuration match or exclude it from the "
    "performance assessment. No trading-state changes.")
ENVELOPE = {"artifact_id": NOTE, "checksum": DIGEST, "kind": "research_note", "tenant_id": TENANT}
# Exactly what the qualified chair emitted (hengyue-actual-chair-review-20261201.json).
CHAIR_REFS = [{"artifact_id": NOTE}, {"item_id": f"meeting_action:{TICKET}"}]
CHAIR_REASON = ("The submitted research-note content records the exact telemetry baseline_key, lists the owner "
                "records checked, specifies the 20-day health window ... excludes performance runs because no "
                "backtest_run matches the baseline_key. Evidence is available and read (not truncated/unavailable).")
NO_ACTION = ("The single prior action is submitted and its content satisfies its acceptance criterion; "
             "it stays on its own ticket for owner review and must not be replaced.")


def chair_review(**change):
    return {"action_id": TICKET, "decision": "accept", "reason": CHAIR_REASON,
            "acceptance_criterion": CRITERION, "evidence_refs": copy.deepcopy(CHAIR_REFS), **change}


class ResearchOwner:
    """Scripted Research boundary mirroring write_owner meeting-ticket semantics."""

    def __init__(self):
        self.notes = {NOTE: {"note_id": NOTE, "title": "Telemetry baseline review", "body": "baseline_key sha256:ac95...",
                             "source_refs": ["registry_entry"], "_meeting_digest": DIGEST,
                             "_meeting_binding": {"tenant_id": TENANT, "ticket_id": TICKET}}}
        self.tickets = {TICKET: {
            "ticket_id": TICKET, "tenant_id": TENANT, "owner": CHAIR, "action_state": "submitted", "revision": 3,
            "status": "in_progress", "required_actor": "consultation-svc", "updated_at": "2026-11-30T10:00:00Z",
            "evidence_refs": [dict(ENVELOPE)], "review_decision": None, "lifecycle_history": [],
            "meeting_action": {"meeting_id": W48, "source_action_id": "chair-1", **SERIES, "assignee_kind": "persona",
                               "deliverable": "Paper-only telemetry baseline note", "acceptance_criterion": CRITERION,
                               "next_review": "W49 MT-1", "reviewer_id": "consultation-svc", "source_refs": []}}}
        self.patches = []
        self.lock = threading.Lock()

    def __call__(self, method, url, headers, body):
        path = urllib.parse.urlsplit(url).path
        tenant = headers["X-Tenant-Id"]
        with self.lock:
            if path.startswith("/api/research/notes/"):
                saved = self.notes.get(path.rsplit("/", 1)[-1])
                return (200, copy.deepcopy(saved)) if saved and tenant == TENANT else (404, {})
            if path == "/api/research/tickets":
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                rows = [copy.deepcopy(t) for t in self.tickets.values() if t["tenant_id"] == tenant
                        and t["action_state"] in q["action_state"][0].split(",")]
                return 200, {"data": rows, "page_info": {"next_page_token": None}}
            ticket = self.tickets.get(urllib.parse.unquote(path.rsplit("/", 1)[-1]))
            if ticket is None or ticket["tenant_id"] != tenant:
                return 404, {}
            if method == "PATCH":
                return self._patch(ticket, body["patch"])
            return 200, copy.deepcopy(ticket)

    def _patch(self, ticket, patch):
        assert set(patch) <= {"action", "expected_revision", "idempotency_key", "reason", "review_source"}
        digest = hashlib.sha256(json.dumps(["consultation-svc", patch], sort_keys=True).encode()).hexdigest()
        for event in ticket["lifecycle_history"]:
            if event["idempotency_key"] == patch["idempotency_key"]:
                return (409, {}) if event["command_digest"] != digest else (200, copy.deepcopy(ticket))
        if patch["expected_revision"] != ticket["revision"] or ticket["action_state"] != "submitted":
            return 409, {}
        if patch["action"] == "accept" and [self.notes.get(e["artifact_id"], {}).get("_meeting_digest")
                                          for e in ticket["evidence_refs"]] != [e["checksum"] for e in ticket["evidence_refs"]]:
            return 409, {}
        self.patches.append(copy.deepcopy(patch))
        decision = {"decision": patch["action"], "reason": patch["reason"], "review_source": patch["review_source"],
                    "reviewed_by": "consultation-svc", "reviewed_at": "2026-12-02T00:00:00Z",
                    "submission_revision": ticket["revision"]}
        ticket.update(action_state="accepted" if patch["action"] == "accept" else "returned",
                      revision=ticket["revision"] + 1, review_decision=decision, reviewed_at=decision["reviewed_at"])
        ticket["lifecycle_history"].append({"idempotency_key": patch["idempotency_key"], "command_digest": digest,
                                            "revision": ticket["revision"], "review_decision": decision,
                                            "evidence_refs": copy.deepcopy(ticket["evidence_refs"])})
        return 200, copy.deepcopy(ticket)


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", "test-action-secret-with-enough-length")
    return ResearchOwner()


def read_w49(owner):
    """The real owner read model the W49 chair saw: snapshot + verified evidence."""
    meeting = {"tenant_id": TENANT, "meeting_id": W49, "meeting_series": dict(SERIES)}
    read = outputs.read_meeting_actions(meeting, transport=owner)
    assert read["status"] == "ok" and [i["action_id"] for i in read["items"]] == [TICKET]
    return read


def closed_w49(owner, store, *, rejected=True):
    """The hosted W49 record as frozen by the old validator."""
    read = read_w49(owner)
    meeting = {"tenant_id": TENANT, "meeting_id": W49, "meeting_series": dict(SERIES), "status": "closed",
               "chair_persona_id": CHAIR, "meeting_type": "MT-1", "action_decision_frozen": True,
               "prior_actions": read["items"], "prior_action_evidence": read["evidence"],
               "synthesis": {"summary": "W49 review", "outcome": "completed_no_proposal", "proposals": [],
                             "actions": [], "action_reviews": [], "no_action_reason": NO_ACTION,
                             "rejected_actions": ([{"action_id": TICKET, "reason": "invalid_review_criterion_or_evidence"}]
                                                  if rejected else [])}}
    store.put_meeting(meeting)
    return meeting


def chair_contribution(*, review=None, chair=CHAIR, meeting_id=W49, tenant=TENANT):
    synth = {"summary": "W49 review", "outcome": "completed_no_proposal", "proposals": [], "actions": [],
             "no_action_reason": NO_ACTION, "action_reviews": [review or chair_review()]}
    event = {"claims": [{"claim": "Submitted note meets its criterion", "evidence_refs": [f"meeting_action:{TICKET}"]}],
             "summary_evidence_refs": [f"meeting_action:{TICKET}"], "synthesis": synth}
    return SimpleNamespace(tenant_id=tenant, request_id=meeting_id, participant_type="persona",
                           participant_ref=chair, event_content=event, summary="W49 review")


SOURCE = {"kind": "consultation_provider_replay", "idempotency_key": "consultation-provider:test",
          "participant_scope": f"{CHAIR}:synthesis", "response_sha256": "a" * 64}


def recover(store, owner, tmp_path, *, apply, contribution=None, revision=3, checksums=(DIGEST,)):
    return meetings_mod.recover_filtered_chair_review(
        store=store, tenant_id=TENANT, meeting_id=W49, ticket_id=TICKET, chair_persona_id=CHAIR,
        expected_revision=revision, expected_checksums=list(checksums),
        contribution=contribution or chair_contribution(), source=SOURCE, apply=apply,
        transport=owner, store_path=tmp_path / "dispatch.json")


# --- AC1/AC2: the normal validator binds the real chair citation -------------------------------


def test_real_incident_chair_accept_binds_to_trusted_submitted_evidence(owner):
    read = read_w49(owner)
    snapshot = read["items"][0]
    # Reproduce the defect: the model's citation shape never equals Research's envelope.
    assert CHAIR_REFS != snapshot["evidence_refs"] == [ENVELOPE]
    meeting = {"tenant_id": TENANT, "prior_actions": read["items"], "prior_action_evidence": read["evidence"]}
    _, reviews, rejected = meetings_mod._validate_adopted_actions({"action_reviews": [chair_review()]}, meeting, set())
    assert rejected == []
    assert reviews == [{"action_id": TICKET, "decision": "accept", "reason": CHAIR_REASON,
                        "acceptance_criterion": CRITERION, "evidence_refs": [ENVELOPE], "submitted_revision": 3}]


def test_real_chair_output_satisfies_provider_contract_and_alien_shapes_do_not():
    schema = _meeting_event_content_schema({"round": "synthesis"})
    jsonschema.validate(chair_contribution().event_content, schema)
    for refs in ([ENVELOPE], [{"artifact_id": NOTE, "kind": "research_note"}]):
        jsonschema.validate(chair_contribution(review=chair_review(evidence_refs=refs)).event_content, schema)
    for bad in ([{"artifact_id": NOTE, "body": "pasted"}], [{"note": NOTE}], [{"item_id": "facts:x"}], []):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(chair_contribution(review=chair_review(evidence_refs=bad)).event_content, schema)


@pytest.mark.parametrize("refs", [
    [dict(ENVELOPE)],                                                     # original full-envelope caller
    [dict(ENVELOPE), {"item_id": f"meeting_action:{TICKET}"}],
    [{"artifact_id": NOTE, "checksum": DIGEST}],
    [{"item_id": f"meeting_action:{TICKET}"}, {"artifact_id": NOTE, "kind": "research_note", "tenant_id": TENANT}],
])
def test_supported_citation_forms_bind_the_same_trusted_envelopes(owner, refs):
    read = read_w49(owner)
    meeting = {"tenant_id": TENANT, "prior_actions": read["items"], "prior_action_evidence": read["evidence"]}
    for decision in ("accept", "return"):
        _, reviews, rejected = meetings_mod._validate_adopted_actions(
            {"action_reviews": [chair_review(evidence_refs=refs, decision=decision)]}, meeting, set())
        assert not rejected and reviews[0]["evidence_refs"] == [ENVELOPE] and reviews[0]["decision"] == decision


OTHER = {"artifact_id": "note-action-other", "checksum": "b" * 64, "kind": "research_note", "tenant_id": TENANT}


@pytest.mark.parametrize("change, detail", [
    ({"evidence_refs": [{"item_id": f"meeting_action:{TICKET}"}]}, "incomplete_evidence_set"),
    ({"evidence_refs": []}, "evidence_refs_missing_or_unbounded"),
    ({"evidence_refs": None}, "evidence_refs_missing_or_unbounded"),
    ({"evidence_refs": [{"artifact_id": NOTE}] * 9}, "evidence_refs_missing_or_unbounded"),
    ({"evidence_refs": [{"artifact_id": "note-action-alien"}]}, "alien_evidence_ref"),
    ({"evidence_refs": [{"artifact_id": NOTE}, {"artifact_id": "note-action-extra"}]}, "alien_evidence_ref"),
    ({"evidence_refs": [{"artifact_id": NOTE}, {"artifact_id": NOTE}]}, "duplicate_evidence_ref"),
    ({"evidence_refs": [{"artifact_id": NOTE}, dict(ENVELOPE)]}, "duplicate_evidence_ref"),
    ({"evidence_refs": [{"artifact_id": NOTE}, {"item_id": f"meeting_action:{TICKET}"},
                        {"item_id": f"meeting_action:{TICKET}"}]}, "duplicate_evidence_ref"),
    ({"evidence_refs": [{"artifact_id": NOTE}, {"item_id": "meeting_action:rt-action-other"}]}, "alien_context_ref"),
    ({"evidence_refs": [{"artifact_id": NOTE, "kind": "research_artifact"}]}, "evidence_ref_field_mismatch"),
    ({"evidence_refs": [{"artifact_id": NOTE, "checksum": "c" * 64}]}, "evidence_ref_field_mismatch"),
    ({"evidence_refs": [{"artifact_id": NOTE, "tenant_id": "tenant-other"}]}, "evidence_ref_field_mismatch"),
    ({"evidence_refs": [{"artifact_id": NOTE, "revision": 3}]}, "unsupported_evidence_ref_shape"),
    ({"evidence_refs": [NOTE]}, "evidence_ref_not_object"),
    ({"decision": None}, "missing_chair_disposition"),
    ({"decision": "approve"}, "missing_chair_disposition"),
    ({"reason": " "}, "missing_or_unbounded_reason"),
    ({"acceptance_criterion": CRITERION + " Also compare costs."}, "criterion_changed"),
    ({"submitted_revision": 2}, "not_the_submitted_revision"),
])
def test_rejected_review_bindings_name_the_cause(owner, change, detail):
    read = read_w49(owner)
    meeting = {"tenant_id": TENANT, "prior_actions": read["items"], "prior_action_evidence": read["evidence"]}
    _, reviews, rejected = meetings_mod._validate_adopted_actions({"action_reviews": [chair_review(**change)]}, meeting, set())
    assert reviews == []
    assert rejected == [{"action_id": TICKET, "reason": "invalid_review_criterion_or_evidence", "detail": detail}]


@pytest.mark.parametrize("mutate, detail", [
    (lambda m: m["prior_action_evidence"][0].update(status="unavailable"), "evidence_not_verified"),
    (lambda m: m["prior_action_evidence"][0].update(checksum="d" * 64), "evidence_not_verified"),
    (lambda m: m.update(prior_action_evidence=[]), "evidence_not_verified"),
    (lambda m: m["prior_actions"][0].update(evidence_omitted=True), "evidence_not_read"),
    (lambda m: m["prior_actions"][0].update(evidence_available=False), "evidence_not_read"),
    (lambda m: m["prior_actions"][0].update(state="accepted"), "not_the_submitted_revision"),
    (lambda m: m["prior_actions"][0].pop("revision"), "not_the_submitted_revision"),
    (lambda m: m["prior_actions"][0]["evidence_refs"].append(dict(OTHER)), "incomplete_evidence_set"),
    (lambda m: m["prior_actions"][0]["evidence_refs"].append(dict(ENVELOPE)), "ambiguous_or_malformed_submitted_evidence"),
    (lambda m: m["prior_actions"][0]["evidence_refs"][0].update(tenant_id="tenant-other"), "alien_tenant_evidence"),
    (lambda m: m.update(tenant_id="tenant-other"), "alien_tenant_evidence"),
])
def test_untrusted_or_unread_snapshot_never_binds(owner, mutate, detail):
    read = read_w49(owner)
    meeting = {"tenant_id": TENANT, "prior_actions": read["items"], "prior_action_evidence": read["evidence"]}
    mutate(meeting)
    _, reviews, rejected = meetings_mod._validate_adopted_actions({"action_reviews": [chair_review()]}, meeting, set())
    assert reviews == [] and rejected[0]["detail"] == detail


@pytest.mark.parametrize("decisions", [("accept", "return"), ("return", "accept"), ("accept", "accept")])
def test_duplicate_or_contradictory_reviews_of_one_ticket_reject_all_in_any_order(owner, tmp_path, decisions):
    read = read_w49(owner)
    meeting = {"tenant_id": TENANT, "meeting_id": W49, "prior_actions": read["items"], "prior_action_evidence": read["evidence"]}
    _, reviews, rejected = meetings_mod._validate_adopted_actions(
        {"action_reviews": [chair_review(decision=d) for d in decisions]}, meeting, set())
    assert reviews == []
    assert rejected == [{"action_id": TICKET, "reason": "invalid_review_criterion_or_evidence",
                         "detail": "duplicate_review"}] * 2
    meeting["synthesis"] = {"action_reviews": reviews}
    assert outputs.review_meeting_actions(meeting, transport=owner, store_path=tmp_path / "d.json") == []
    assert owner.patches == []
    assert read_w49(owner)["items"][0]["state"] == "submitted"


def test_bound_review_dispatches_once_with_research_receipt(owner, tmp_path):
    read = read_w49(owner)
    meeting = {"tenant_id": TENANT, "meeting_id": W49, "prior_actions": read["items"], "prior_action_evidence": read["evidence"]}
    _, reviews, _ = meetings_mod._validate_adopted_actions({"action_reviews": [chair_review()]}, meeting, set())
    meeting["synthesis"] = {"action_reviews": reviews}
    first = outputs.review_meeting_actions(meeting, transport=owner, store_path=tmp_path / "d.json")
    again = outputs.review_meeting_actions(meeting, transport=owner, store_path=tmp_path / "d.json")
    assert first == again and first[0]["status"] == "recorded"
    receipt = first[0]["owner_receipt"]
    assert receipt["state"] == "accepted" and receipt["review_decision"]["submission_revision"] == 3
    assert receipt["review_decision"]["review_source"] == W49 and receipt["evidence_refs"] == [ENVELOPE]
    assert len(owner.patches) == 1 and owner.patches[0]["expected_revision"] == 3


def test_research_receipt_for_a_different_revision_is_not_recorded(owner, tmp_path):
    read = read_w49(owner)
    meeting = {"tenant_id": TENANT, "meeting_id": W49, "prior_actions": read["items"], "prior_action_evidence": read["evidence"]}
    _, reviews, _ = meetings_mod._validate_adopted_actions({"action_reviews": [chair_review()]}, meeting, set())
    meeting["synthesis"] = {"action_reviews": reviews}
    real = owner._patch
    def wrong_revision(ticket, patch):
        code, body = real(ticket, patch)
        body["review_decision"]["submission_revision"] = 2
        return code, body
    owner._patch = wrong_revision
    result = outputs.review_meeting_actions(meeting, transport=owner, store_path=tmp_path / "d.json")
    assert result[0]["status"] == "retry_pending" and result[0]["error"] == "research_owner_missing_review_receipt"


def test_archived_full_envelope_review_without_revision_field_still_dispatches(owner, tmp_path):
    read = read_w49(owner)
    archived = {"action_id": TICKET, "decision": "accept", "reason": CHAIR_REASON,
                "acceptance_criterion": CRITERION, "evidence_refs": [dict(ENVELOPE)]}
    meeting = {"tenant_id": TENANT, "meeting_id": "mtg-archived", "prior_actions": read["items"],
               "synthesis": {"action_reviews": [archived]}}
    result = outputs.review_meeting_actions(meeting, transport=owner, store_path=tmp_path / "d.json")
    assert result[0]["status"] == "recorded" and "submitted_revision" not in result[0]


# --- AC3: recovery of the closed original --------------------------------------------------------


def test_preview_is_read_only_and_apply_records_original_with_history(owner, store, tmp_path):
    before = closed_w49(owner, store)
    preview = recover(store, owner, tmp_path, apply=False)
    assert preview["mode"] == "preview" and preview["decision"] == "accept"
    assert preview["submitted_revision"] == 3 and preview["evidence_refs"] == [ENVELOPE]
    assert preview["historical_rejection"] == before["synthesis"]["rejected_actions"]
    assert store.get_meeting(W49) == before and owner.patches == [] and not (tmp_path / "dispatch.json").exists()

    applied = recover(store, owner, tmp_path, apply=True)
    assert applied["dispatch"]["status"] == "recorded"
    ticket = owner.tickets[TICKET]
    assert ticket["action_state"] == "accepted" and ticket["revision"] == 4
    assert ticket["review_decision"]["review_source"] == W49
    assert ticket["review_decision"]["submission_revision"] == 3
    assert ticket["lifecycle_history"][-1]["evidence_refs"] == [ENVELOPE]
    saved = store.get_meeting(W49)
    assert saved["synthesis"]["rejected_actions"] == before["synthesis"]["rejected_actions"]  # history kept
    assert saved["synthesis"]["action_reviews"][0]["submitted_revision"] == 3
    (recovery,) = saved["action_review_recoveries"]
    assert recovery["source"] == SOURCE and recovery["evidence_checksums"] == [DIGEST]
    assert saved["action_review_dispatches"][0]["owner_receipt"]["state"] == "accepted"

    # Retry after success: same key, no second Research event, no second recovery entry.
    again = recover(store, owner, tmp_path, apply=True)
    assert again["already_recovered"] and again["dispatch"]["status"] == "recorded"
    assert len(owner.patches) == 1 and len(owner.tickets[TICKET]["lifecycle_history"]) == 1
    assert len(store.get_meeting(W49)["action_review_recoveries"]) == 1


def test_apply_retry_after_lost_research_reply_reuses_same_idempotent_command(owner, store, tmp_path):
    closed_w49(owner, store)
    real = owner.__call__
    lost = {"once": True}
    def flaky(method, url, headers, body):
        code, reply = real(method, url, headers, body)
        if method == "PATCH" and lost.pop("once", False):
            return 502, {}
        return code, reply
    first = meetings_mod.recover_filtered_chair_review(
        store=store, tenant_id=TENANT, meeting_id=W49, ticket_id=TICKET, chair_persona_id=CHAIR,
        expected_revision=3, expected_checksums=[DIGEST], contribution=chair_contribution(), source=SOURCE,
        apply=True, transport=flaky, store_path=tmp_path / "dispatch.json")
    assert first["dispatch"]["status"] == "retry_pending"
    # The owner applied it; the retry sees the accepted ticket from this same source and replays.
    second = recover(store, owner, tmp_path, apply=True)
    assert second["dispatch"]["status"] == "recorded" and len(owner.tickets[TICKET]["lifecycle_history"]) == 1


def test_concurrent_apply_records_one_owner_event(owner, store, tmp_path):
    closed_w49(owner, store)
    results, errors = [], []
    def run():
        try:
            results.append(recover(store, owner, tmp_path, apply=True))
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(owner.tickets[TICKET]["lifecycle_history"]) == 1 and len(owner.patches) == 1
    assert owner.tickets[TICKET]["review_decision"]["submission_revision"] == 3
    assert all(r["dispatch"]["status"] in {"recorded", "retry_pending"} for r in results) and len(results) + len(errors) == 4
    assert recover(store, owner, tmp_path, apply=True)["dispatch"]["status"] == "recorded"


@pytest.mark.parametrize("setup, refusal", [
    (lambda o, s: o.tickets[TICKET].update(revision=4), "research_ticket_changed"),
    (lambda o, s: o.tickets[TICKET]["evidence_refs"][0].update(checksum="e" * 64), "research_ticket_changed"),
    (lambda o, s: o.tickets[TICKET].update(action_state="accepted", revision=4, review_decision={
        "decision": "accept", "review_source": "mtg-other", "submission_revision": 3}),
     "conflicting_prior_disposition_or_later_edit"),
    (lambda o, s: o.tickets[TICKET].update(action_state="returned", revision=4, review_decision={
        "decision": "return", "review_source": W49, "submission_revision": 3}),
     "conflicting_prior_disposition_or_later_edit"),
    (lambda o, s: o.tickets[TICKET].update(action_state="in_progress", revision=5), "conflicting_prior_disposition_or_later_edit"),
    (lambda o, s: o.tickets.pop(TICKET), "research_ticket_unavailable:research_owner_http_404"),
])
def test_later_edit_or_conflicting_disposition_never_mutates(owner, store, tmp_path, setup, refusal):
    closed_w49(owner, store)
    before = store.get_meeting(W49)
    setup(owner, store)
    for apply in (False, True):
        with pytest.raises(meetings_mod.ReviewRecoveryRefused, match=refusal):
            recover(store, owner, tmp_path, apply=apply)
    assert store.get_meeting(W49) == before and owner.patches == []


@pytest.mark.parametrize("kwargs, refusal", [
    ({"contribution": chair_contribution(chair="persona-other")}, "contribution_participant_ref_mismatch"),
    ({"contribution": chair_contribution(meeting_id="mtg-other")}, "contribution_request_id_mismatch"),
    ({"contribution": chair_contribution(tenant="tenant-other")}, "contribution_tenant_id_mismatch"),
    ({"contribution": chair_contribution(review=chair_review(evidence_refs=[{"item_id": f"meeting_action:{TICKET}"}]))},
     "chair_review_fails_binding:incomplete_evidence_set"),
    ({"contribution": chair_contribution(review=chair_review(decision="maybe"))},
     "chair_review_fails_binding:missing_chair_disposition"),
    ({"contribution": chair_contribution(review=chair_review(acceptance_criterion="Changed"))},
     "chair_review_fails_binding:criterion_changed"),
    ({"contribution": chair_contribution(review=chair_review(action_id="rt-action-other"))},
     "no_unique_explicit_chair_review_for_ticket"),
    ({"revision": 2}, "submitted_revision_mismatch"),
    ({"checksums": ("f" * 64,)}, "evidence_digest_mismatch"),
])
def test_unverified_source_or_expectation_mismatch_never_mutates(owner, store, tmp_path, kwargs, refusal):
    closed_w49(owner, store)
    before = store.get_meeting(W49)
    with pytest.raises(meetings_mod.ReviewRecoveryRefused, match=refusal):
        recover(store, owner, tmp_path, apply=True, **kwargs)
    assert store.get_meeting(W49) == before and owner.patches == []


def test_contribution_with_different_outcome_is_not_this_meetings_decision(owner, store, tmp_path):
    closed_w49(owner, store)
    contribution = chair_contribution()
    contribution.event_content["synthesis"]["outcome"] = "proposals_issued"
    with pytest.raises(meetings_mod.ReviewRecoveryRefused, match="contribution_does_not_match_frozen_synthesis"):
        recover(store, owner, tmp_path, apply=True, contribution=contribution)


def test_meeting_without_a_filtered_review_is_not_recoverable(owner, store, tmp_path):
    closed_w49(owner, store, rejected=False)
    with pytest.raises(meetings_mod.ReviewRecoveryRefused, match="no_historical_filtered_review"):
        recover(store, owner, tmp_path, apply=True)
    meeting = store.get_meeting(W49)
    meeting.update(status="convened")
    store.put_meeting(meeting)
    with pytest.raises(meetings_mod.ReviewRecoveryRefused, match="meeting_not_a_closed_frozen_decision"):
        recover(store, owner, tmp_path, apply=False)


def test_cli_preview_apply_probe_use_injected_owner_boundaries(owner, store, tmp_path):
    from scripts import recover_meeting_action_review as cli
    closed_w49(owner, store)
    class Provider:
        def read_completed(self, *, tenant_id, request_id, participant_scope):
            assert (tenant_id, request_id, participant_scope) == (TENANT, W49, f"{CHAIR}:synthesis")
            return chair_contribution(), SOURCE
    argv = ["--tenant", TENANT, "--meeting", W49, "--ticket", TICKET, "--chair", CHAIR,
            "--expected-revision", "3", "--evidence-checksum", DIGEST]
    kw = dict(store=store, provider=Provider(), transport=owner, store_path=tmp_path / "dispatch.json")
    assert cli.run(["probe", *argv], **kw)[0] == 1
    code, preview = cli.run(["preview", *argv], **kw)
    assert code == 0 and preview["mode"] == "preview" and owner.patches == []
    code, applied = cli.run(["apply", *argv], **kw)
    assert code == 0 and applied["dispatch"]["status"] == "recorded"
    code, probe = cli.run(["probe", *argv], **kw)
    assert code == 0 and probe["ok"], probe
    assert probe["review_decision"]["submission_revision"] == 3 and probe["evidence_checksums"] == [DIGEST]
    code, refused = cli.run(["apply", *argv[:-1], "f" * 64], **kw)
    assert code == 3 and refused["refused"] == "evidence_digest_mismatch"


@pytest.fixture
def store(tmp_path):
    return ConsultationStore(str(tmp_path / "consultation"))
