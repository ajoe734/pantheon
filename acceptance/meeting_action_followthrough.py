"""GET-only meeting execution observations. Missing natural events never pass.

Minutes omit tenant_id and prior_action_evidence. Bind tenant through /bff/me
and expected scope; join recorded Research history, prior_actions/action_read
and Persona cycle receipts. Never output bodies, prompts or private notes.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Callable
from urllib.parse import quote

LEGACY_W47_MEETING_ID = "mtg-0f7fa4993625ca47"
MEETING_PATH = "/bff/management/meetings/{}"
TICKET_PATH = "/api/v1/research/tickets/{}"
PACKET_PATH = "/bff/ooda/packets/{}"
MAX_ACTIONS, MAX_PACKETS = 24, 12
EVIDENCE_STATES = {"submitted", "accepted", "returned"}
OPEN_STATES = {"open", "in_progress", "waiting_for_input", "returned"}
Fetch = Callable[[str], Any]


def _data(body):
    if not isinstance(body, dict):
        return {}
    return body["data"] if isinstance(body.get("data"), dict) else body


def _rows(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _time(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except ValueError:
        return None


def read(fetch, path):
    """Never echo exception text, URLs or response bodies."""
    try:
        body = fetch(path)
        return (_data(body), None) if isinstance(body, dict) else ({}, "malformed_response")
    except Exception as exc:
        code = str(exc)
        return {}, code if code in {f"http_{n}" for n in (401, 403, 404, 429, 500, 502, 503, 504)} else "read_unavailable"


def _series(meeting):
    # subject_ref identifies the participant; series_subject_ref identifies the pool series.
    return meeting.get("meeting_type"), meeting.get("series_subject_ref")


def _event(ticket, action):
    return next((e for e in reversed(_rows(ticket.get("lifecycle_history"))) if e.get("action") == action), {})


def _refs(refs):
    return {(r.get("kind"), r.get("artifact_id"), r.get("checksum")) for r in _rows(refs)}


def _evidence(ticket, refs, actor, fails, unavailable, fetch):
    aid, tenant = ticket["ticket_id"], ticket.get("tenant_id")
    if not refs or not actor:
        fails.append(f"evidence_or_actor_missing:{aid}")
    notes = {n.get("note_id"): n for n in _rows(ticket.get("evidence_notes"))}
    for ref in _rows(refs):
        rid, kind = ref.get("artifact_id"), ref.get("kind")
        if not rid or kind not in {"research_note", "research_artifact"} or ref.get("tenant_id") != tenant:
            fails.append(f"evidence_not_owner_artifact:{aid}")
            continue
        if kind == "research_note":
            note = notes.get(rid)
            if not note:
                unavailable.append(f"Research:evidence_notes:{aid}:{rid}")
                continue
            bound = {"tenant_id": tenant, "ticket_id": aid, "actor_id": actor}
            payload = {"note_id": rid, "id": rid, "title": note.get("title"), "body": note.get("body"),
                       "source_refs": note.get("source_refs"), "_meeting_binding": bound}
            if (any(note.get(k) != v for k, v in bound.items()) or not note.get("body")
                    or not ref.get("checksum") or _digest(payload) != ref["checksum"]
                    or note.get("checksum") != ref["checksum"]):
                fails.append(f"evidence_unresolved:{aid}:{rid}")
        else:
            artifact, err = read(fetch, "/api/v1/research/artifacts/" + quote(str(rid), safe=""))
            if err:
                unavailable.append(f"Research:artifact:{aid}:{rid}:{err}")
            elif (artifact.get("artifact_id") != rid or artifact.get("tenant_id") != tenant
                  or not ref.get("checksum") or artifact.get("checksum") != ref["checksum"]
                  or not any(artifact.get(k) for k in ("summary", "result", "metrics"))):
                fails.append(f"evidence_unresolved:{aid}:{rid}")


def check_ticket(action, t, meeting, scope, fetch, unavailable):
    """Join adoption, deterministic ticket identity, owner, series and citations."""
    aid, mid = action.get("action_id"), meeting.get("meeting_id")
    fails = []
    origin = t.get("meeting_action") or {}
    if not aid or t.get("ticket_id") != aid or t.get("action_id") != aid or action.get("ticket_id") != aid:
        return {}, ["ticket_not_canonical"]
    if t.get("tenant_id") != scope[0]:
        fails.append(f"ticket_wrong_tenant:{aid}")
    if origin.get("meeting_id") != mid:
        fails.append(f"ticket_wrong_meeting:{aid}")
    if (origin.get("meeting_type"), origin.get("subject_ref")) != scope[1:]:
        fails.append(f"ticket_wrong_series:{aid}")
    source = origin.get("source_action_id")
    if (not source or source != action.get("source_action_id")
            or aid != "rt-action-" + _digest([scope[0], mid, source])[:32]):
        fails.append(f"ticket_origin_identity_mismatch:{aid}")
    if (not t.get("owner") or t["owner"] != t.get("assignee") or t["owner"] != action.get("assignee")
            or origin.get("assignee_kind") != action.get("assignee_kind")):
        fails.append(f"ticket_owner_mismatch:{aid}")
    for key in ("deliverable", "acceptance_criterion"):
        if not origin.get(key) or origin[key] != action.get(key):
            fails.append(f"ticket_{key}_mismatch:{aid}")
    if not (origin.get("due_at") or origin.get("next_review")):
        fails.append(f"ticket_due_or_review_missing:{aid}")
    cited = {i.get("item_id") for i in _rows(meeting.get("case_file_items")) if i.get("excerpt")}
    sources = origin.get("source_refs")
    if (not isinstance(sources, list) or not sources or sources != action.get("source_refs")
            or any(not isinstance(s, str) or s not in cited for s in sources)):
        fails.append(f"recorded_source_unresolved:{aid}")
    state = t.get("action_state")
    if state not in OPEN_STATES | EVIDENCE_STATES:
        fails.append(f"ticket_state_invalid:{aid}")
    summary = {"ticket_id": aid, "state": state, "owner": t.get("owner"),
               "assignee_kind": origin.get("assignee_kind"), "revision": t.get("revision"),
               "submitted": bool(_event(t, "submit")), "accepted": state == "accepted"}
    if state in EVIDENCE_STATES:
        submit = _event(t, "submit")
        actor = submit.get("transitioned_by")
        summary["submitter"] = actor
        if not actor or submit.get("accountable_owner") != t.get("owner"):
            fails.append(f"submitter_missing_or_unbound:{aid}")
        if _refs(submit.get("evidence_refs")) != _refs(t.get("evidence_refs")):
            fails.append(f"submission_evidence_mismatch:{aid}")
        _evidence(t, t.get("evidence_refs"), actor, fails, unavailable, fetch)
        if state in {"accepted", "returned"}:
            review = _event(t, "accept" if state == "accepted" else "return")
            decision = t.get("review_decision") or {}
            verifier = review.get("transitioned_by")
            summary["verifier"] = verifier
            if not verifier or verifier != decision.get("reviewed_by"):
                fails.append(f"verifier_missing:{aid}")
            elif verifier == actor:
                fails.append(f"submitter_is_verifier:{aid}")
            if (not decision.get("reason") or not decision.get("review_source")
                    or review.get("review_decision") != decision
                    or decision.get("submission_revision") != submit.get("revision")):
                fails.append(f"review_receipt_unbound:{aid}")
    return summary, fails


def check_next_meeting(tickets, m1, m2, unavailable, fetch):
    """Use frozen owner snapshots; today's acceptance never excuses an omission."""
    fails = []
    mid, m2id = m1["meeting_id"], m2["meeting_id"]
    prior = {p.get("action_id"): p for p in _rows(m2.get("prior_actions"))}
    reviews = {p.get("action_id"): p for p in _rows(m2.get("prior_action_reviews"))}
    citations = set()
    for rnd in _rows(m2.get("rounds")):
        for pos in _rows(rnd.get("positions")):
            for c in pos.get("citations") or []:
                cid = c.get("item_id") or c.get("source_id") if isinstance(c, dict) else c
                if isinstance(cid, str):
                    citations.add(cid.removeprefix("meeting_action:"))
    receipt = m2.get("action_read") or {}
    pages = receipt.get("pages") or {}
    if receipt.get("status") != "ok" or set(pages) != {"outstanding", "submitted", "reviewed"}:
        unavailable.append("Consultation:action_read.pages")
    elif any(p.get("status") != "ok" or p.get("has_more") or p.get("next_page_token") for p in pages.values()):
        unavailable.append("Consultation:action_read.pages:incomplete")
    if (receipt.get("scan") or {}).get("evidence_failed"):
        unavailable.append("Consultation:action_read.scan.evidence_failed")
    presented, answered = [], []
    for t in tickets:
        aid = t["ticket_id"]
        snap = prior.get(aid)
        if not snap:
            fails.append(f"missing_opportunity:{aid}")
            continue
        if (snap.get("meeting_id") != mid or snap.get("owner") != t.get("owner")
                or (snap.get("meeting_type"), snap.get("subject_ref")) != _series(m1)):
            fails.append(f"prior_action_wrong_origin:{aid}")
        presented.append(aid)
        if snap.get("state") in EVIDENCE_STATES:
            history = [e for e in _rows(t.get("lifecycle_history")) if e.get("action") == "submit"
                       and _refs(e.get("evidence_refs")) == _refs(snap.get("evidence_refs"))
                       and isinstance(e.get("revision"), int) and e["revision"] <= snap.get("revision", -1)]
            if not history or not snap.get("evidence_available") or not snap.get("evidence_refs"):
                fails.append(f"submitted_evidence_not_presented:{aid}")
            else:
                _evidence(t, snap["evidence_refs"], history[-1].get("transitioned_by"), fails, unavailable, fetch)
            review = reviews.get(aid)
            if review:
                if not review.get("reason") or review.get("decision") not in {"accept", "return"}:
                    fails.append(f"m2_review_invalid:{aid}")
                if not any((e.get("review_decision") or {}).get("review_source") == m2id
                           and (e.get("review_decision") or {}).get("decision") == review.get("decision")
                           and (e.get("review_decision") or {}).get("submission_revision") == snap.get("revision")
                           for e in _rows(t.get("lifecycle_history"))):
                    fails.append(f"m2_review_not_recorded:{aid}")
            if not review and aid not in citations:
                fails.append(f"decision_neither_reviews_nor_cites:{aid}")
            else:
                answered.append(aid)
    if any(p.get("meeting_id") == m2id for p in prior.values()):
        fails.append("prior_actions_include_current_meeting")
    return {"presented": presented, "decision_answered": answered}, fails


def _human_observed(t, fails, unavailable, fetch):
    if (t.get("meeting_action") or {}).get("assignee_kind") == "human":
        return bool(_event(t, "submit"))
    events = _rows(t.get("lifecycle_history"))
    for i, request in enumerate(events):
        if request.get("action") != "request_input":
            continue
        req = request.get("input_request") or {}
        human = req.get("human_actor_id")
        if not human or not req.get("reason"):
            fails.append(f"human_request_unbound:{t['ticket_id']}")
            continue
        for j in range(i + 1, len(events)):
            event = events[j]
            if event.get("action") == "request_input":
                break
            if event.get("action") != "provide_input":
                continue
            supplied = event.get("human_input") or {}
            if event.get("transitioned_by") != human or supplied.get("provided_by") != human:
                fails.append(f"human_input_actor_mismatch:{t['ticket_id']}")
                continue
            _evidence(t, supplied.get("evidence_refs"), human, fails, unavailable, fetch)
            if any(e.get("action") == "submit" and e.get("accountable_owner") == t.get("owner")
                   for e in events[j + 1:]):
                return True
    return False


def _cycles(fetch, packet_ids, tickets, scope, fails, unavailable):
    observed, submitted = [], set()
    for pid in packet_ids:
        p, err = read(fetch, PACKET_PATH.format(quote(pid, safe="")))
        if err:
            unavailable.append(f"Persona:packet:{pid}:{err}")
            continue
        cycle = p.get("persona_cycle") or {}
        obs = cycle.get("observe_bundle") or {}
        if p.get("packet_id") != pid or p.get("tenant_id") != scope[0] or obs.get("tenant_id") != scope[0]:
            fails.append(f"cycle_scope_mismatch:{pid}")
            continue
        rows = (obs.get("meeting_actions") or {}).get("runnable") or []
        for t in tickets:
            aid, owner = t["ticket_id"], t.get("owner")
            if obs.get("persona_id") != owner:
                continue
            assigned = next((r for r in _rows(rows) if r.get("ticket_id") == aid), None)
            if not assigned:
                continue
            if (assigned.get("owner") != owner or assigned.get("meeting_id") != t["meeting_action"]["meeting_id"]
                    or (assigned.get("meeting_type"), assigned.get("subject_ref")) != scope[1:]):
                fails.append(f"cycle_assignment_mismatch:{aid}")
                continue
            decisions = [d for d in _rows(cycle.get("decisions")) if d.get("kind") == "meeting_action"
                         and "facts:meeting_action_ticket:" + aid in (d.get("cited_case_file_item_ids") or [])]
            observed.append({"packet_id": pid, "ticket_id": aid,
                             "decision_states": [d.get("status") for d in decisions]})
            for plan in _rows(cycle.get("meeting_action_attempts")):
                if plan.get("ticket_id") != aid:
                    continue
                result, command = plan.get("result") or {}, plan.get("command") or {}
                if (plan.get("tenant_id") != scope[0] or plan.get("persona_id") != owner
                        or plan.get("packet_id") != pid):
                    fails.append(f"cycle_receipt_scope_mismatch:{aid}")
                    continue
                if result.get("status") != "submitted":
                    continue
                event = next((e for e in _rows(t.get("lifecycle_history"))
                              if e.get("action") == "submit" and e.get("idempotency_key") == command.get("idempotency_key")
                              and e.get("transitioned_by") == "persona-pool-cycle"), {})
                if (not any(d.get("status") == "submitted" for d in decisions)
                        or result.get("ticket_id") != aid or result.get("packet_id") != pid
                        or result.get("delivered_by") != owner or not plan.get("run_id")
                        or result.get("run_id") != plan.get("run_id") or not plan.get("run_ref")
                        or result.get("run_ref") != plan.get("run_ref")
                        or not event or _refs(event.get("evidence_refs")) != _refs(result.get("evidence_refs"))):
                    fails.append(f"cycle_submission_unbound:{aid}")
                else:
                    submitted.add(aid)
    return observed, submitted


def check_chain(fetch: Fetch, m1_id: str | None, m2_id: str | None, *, expected_scope: tuple | None = None,
                packet_ids: list[str] | None = None) -> dict:
    report = {"passed": False, "pending": False, "failed": [], "unavailable": [],
              "pending_observations": [], "tickets": [], "m1": m1_id, "m2": m2_id}
    fails, unavailable, pending = (report[k] for k in ("failed", "unavailable", "pending_observations"))

    def finish():
        report["pending"] = bool(pending) and not fails and not unavailable
        report["passed"] = not (fails or unavailable or pending)
        report["verdict"] = "violation" if fails else "unavailable" if unavailable else "pending" if pending else "passed"
        return report

    if not m1_id:
        pending.append("m1_not_yet_observed")
        return finish()
    if m1_id == m2_id:
        fails.append("same_meeting_twice")
    if LEGACY_W47_MEETING_ID in (m1_id, m2_id):
        fails.append("legacy_w47_is_historical_context_not_proof")
    if fails:
        return finish()
    if not expected_scope or len(expected_scope) != 3 or not all(expected_scope):
        unavailable.append("Operator:expected_tenant_type_series_required")
        return finish()
    me, err = read(fetch, "/bff/me")
    if err:
        unavailable.append(f"BFF:authenticated_actor:{err}")
        return finish()
    actor = me.get("operator_id")
    if not actor or "operator" not in (me.get("roles") or []) or me.get("tenant_id") != expected_scope[0]:
        fails.append("authenticated_operator_or_tenant_mismatch")
        return finish()
    report["reader"] = {"actor_id": actor, "role": "operator", "tenant_id": me["tenant_id"]}
    m1, err = read(fetch, MEETING_PATH.format(quote(m1_id, safe="")))
    if err:
        unavailable.append(f"Consultation:M1:{err}")
        return finish()
    if (m1.get("meeting_id") != m1_id or _series(m1) != expected_scope[1:]
            or m1.get("tenant_id", expected_scope[0]) != expected_scope[0]):
        fails.append("m1_series_or_identity_mismatch")
    if m1.get("status") != "closed":
        pending.append("m1_not_closed")
    actions = _rows(m1.get("actions"))
    if not actions:
        fails.append("m1_has_no_adopted_actions")
    if len(actions) > MAX_ACTIONS or len({a.get("action_id") for a in actions}) != len(actions):
        fails.append("m1_duplicate_or_excess_actions")
        return finish()
    tickets = []
    for action in actions:
        aid = str(action.get("action_id") or "")
        t, err = read(fetch, TICKET_PATH.format(quote(aid, safe="")))
        if err:
            unavailable.append(f"Research:ticket:{aid}:{err}")
            continue
        summary, errors = check_ticket(action, t, m1, expected_scope, fetch, unavailable)
        fails.extend(errors)
        if summary:
            report["tickets"].append(summary)
            tickets.append(t)
            if not summary["submitted"]:
                pending.append(f"owner_submission:{aid}")
            if not summary["accepted"]:
                pending.append(f"independent_acceptance:{aid}")
    human = [_human_observed(t, fails, unavailable, fetch) for t in tickets]
    if not any(human):
        pending.append("human_assignment_submission_or_request_input_resume_same_ticket")
    packet_ids = packet_ids or []
    if len(packet_ids) > MAX_PACKETS or len(set(packet_ids)) != len(packet_ids):
        fails.append("duplicate_or_excess_packets")
        return finish()
    report["cycles"], submitted = _cycles(fetch, packet_ids, tickets, expected_scope, fails, unavailable)
    persona = [t for t in tickets if t["meeting_action"].get("assignee_kind") == "persona"]
    if not persona:
        pending.append("persona_assignment_and_cycle_submission")
    for t in persona:
        if t["ticket_id"] not in submitted:
            pending.append(f"persona_cycle_submission_receipt_and_citations:{t['ticket_id']}")
    report["m1_valid"] = not fails and not unavailable and m1.get("status") == "closed"
    if not m2_id:
        pending.append("m2_same_series_natural_review")
        return finish()
    m2, err = read(fetch, MEETING_PATH.format(quote(m2_id, safe="")))
    if err:
        unavailable.append(f"Consultation:M2:{err}")
        return finish()
    if (m2.get("meeting_id") != m2_id or _series(m2) != expected_scope[1:]
            or m2.get("tenant_id", expected_scope[0]) != expected_scope[0]):
        fails.append("m2_series_or_identity_mismatch")
    if m2.get("status") != "closed":
        pending.append("m2_not_closed")
    t1, t2 = _time(m1.get("closed_at")), _time(m2.get("created_at"))
    if not t1 or not t2 or t2 <= t1:
        fails.append("m2_not_after_m1")
    report["next_meeting"], errors = check_next_meeting(tickets, m1, m2, unavailable, fetch)
    fails.extend(errors)
    return finish()
