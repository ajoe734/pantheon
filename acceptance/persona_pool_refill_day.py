"""Persona pool refill acceptance: does an emptied pool get a new running member?

Task PROBE-PERSONA-POOL-REFILL-CHAIN-20261209 (RC2: done means merged, not working).
Run by the release probe ``acceptance/probes/persona-pool-refill``.

Read-only, through the BFF with the viewer credential the acceptance stage already passes
(same login and transport as ``acceptance/discovery_pipeline_day.py``). Reads:

* ``GET /bff/ooda/packets?page_size=20`` up to ten times within one request budget:
  the first 200 packets in BFF order, including the personas' daily pool-cycle packets
  (``pool_autonomy``: orient short measures, open demands, candidate_count and scoped registration receipts; decide; act discovery
  and publication);
* ``GET /bff/personas/{id}/strategy-pool/publish-history`` per short persona;
* ``GET /api/v1/runtime-bindings`` once;
* ``GET /api/v1/evolution-decisions/{decision_id}`` once per queued operator decision.

Besides the shared reads, at most 3 reads per short persona cover publication history
and both admission and publication decisions. Global search health is judged by the
``discovery-pipeline`` probe and is not judged again here.

Per short persona (latest pool-cycle packet has short_measures or no live member) one verdict per
stage, in chain order: demand_open, search_attempted, registered, candidate_visible, consultation,
admitted, published, running. A stage is ``passed``, ``pending`` (moving inside its budget, or not
reached because an earlier stage has not passed), or ``failed`` (stalled past its budget, a dead-lettered
or operator state without a queued decision, or unreadable). An unreadable stage that is reached is
failed and never skipped. Discovery ticket actions alone cannot prove template registration or visibility.

Exit 0: no short persona failed. 1: at least one failed (or login failed). 77: variable missing.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from typing import Any, Callable, Dict, List, Mapping, Optional

from acceptance.discovery_pipeline_day import (
    MAX_RESPONSE_BYTES, REQUEST_TIMEOUT_SECONDS, ReadFailed, _request, _dict, _iso, _list, _parse_time,
)

OWNER = "PROBE-PERSONA-POOL-REFILL-CHAIN-20261209"
REQUIRED = ("ACCEPTANCE_BFF_URL", "ACCEPTANCE_VIEWER_CLIENT_ID", "ACCEPTANCE_VIEWER_CLIENT_SECRET")
PACKET_WINDOW = 200
PACKET_PAGE_SIZE = 20
PACKETS = f"/bff/ooda/packets?page_size={PACKET_PAGE_SIZE}"
BINDINGS = "/api/v1/runtime-bindings"
PUBLISH_HISTORY = "/bff/personas/{persona_id}/strategy-pool/publish-history"
DECISION = "/api/v1/evolution-decisions/{decision_id}"

STAGES = ("demand_open", "search_attempted", "registered", "candidate_visible",
          "consultation", "operator_decision", "admitted", "published", "running")

# Budgets are weekday pool cycles (the persona cycle runs once per trading day).
# One rule for every budget: a state is stalled when it has stayed unchanged for MORE than the
# budget in weekday cycles (elapsed from the first cycle that showed it to the latest cycle).
# 2: a demand with no search attempt, or a candidate with no consultation, is a missed step in
#    the cycle that owns it; one extra cycle absorbs a late or skipped run.
SEARCH_BUDGET_CYCLES = 2
CONSULTATION_BUDGET_CYCLES = 2
# 3: the same typed search or registration failure (or the same "no match" search outcome with no
#    candidate) is retried every cycle; three identical days means retrying changes nothing.
SAME_OUTCOME_BUDGET_CYCLES = 3

BAD_CONSULTATION = ("consultation_failed", "consultation_dead_lettered", "consultation_rejected", "consultation_expired")
ADMIT_ROUTE = "persona:strategy-pool/decisions"
CONSULT_ROUTE = "consultation:trial_admission"
# A runtime binding runs the envelope only when active (services/control-plane/bff/persona_pool_publisher.py
# _publication_binding_ready); a paused binding is not running.
RUNNING_STATUS = "active"
OPERATOR_OPEN = ("queued", "pending", "awaiting_operator", "open", "proposed", "awaiting_decision")
OPERATOR_APPROVED = ("approved", "executed")

TICKET_ACTIONS = ("create_research_ticket", "promote_seed_candidate", "run_rapid_eval", "request_data_backfill")


def _stage(name: str, status: str, reason: str, ref: str = "", **values: Any) -> Dict[str, Any]:
    return {"stage": name, "status": status, "reason": reason, "evidence_ref": ref, "values": values}


def _head(reason: Any) -> str:
    """Typed outcome without per-run numbers: 'partial_seed_read:5000_seeds_seen...' -> 'partial_seed_read'."""
    text = str(reason or "").strip()
    return re.sub(r"\d+", "N", text.split(":", 1)[0])[:80] or "reason_not_recorded"


def weekday_cycles(first: date, last: date) -> int:
    """Weekdays after ``first`` up to and including ``last`` (0 when same day)."""
    days, cur = 0, first
    while cur < last:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            days += 1
    return days


def _packet_time(packet: Mapping[str, Any]) -> Optional[datetime]:
    ms = _dict(packet.get("producer")).get("cron_run_at_ms")
    if isinstance(ms, (int, float)) and not isinstance(ms, bool):
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    for key in ("updated_at", "created_at"):
        moment = _parse_time(packet.get(key))
        if moment:
            return moment
    return None


def persona_cycles(packets: List[Any], persona_id: str) -> List[Dict[str, Any]]:
    """One entry per day (the newest packet that day), oldest first, only packets carrying pool_autonomy."""
    by_day: Dict[date, Dict[str, Any]] = {}
    for packet in packets:
        if not isinstance(packet, dict) or persona_id not in _list(packet.get("persona_ids")):
            continue
        pool = packet.get("pool_autonomy")
        moment = _packet_time(packet)
        if not isinstance(pool, dict) or moment is None:
            continue
        day = moment.date()
        if day not in by_day or moment > by_day[day]["at"]:
            by_day[day] = {"day": day, "at": moment, "pool": pool, "tenant_id": packet.get("tenant_id"),
                           "persona_id": persona_id, "ref": f"packet:{packet.get('packet_id')}"}
    return [by_day[d] for d in sorted(by_day)]


def _orient(cycle: Mapping[str, Any]) -> Dict[str, Any]:
    return _dict(cycle["pool"].get("orient"))


def is_short(cycle: Mapping[str, Any]) -> bool:
    """short_measures non-empty, or (when the packet carries none) observe.members == 0: no live member."""
    orient = _orient(cycle)
    if "short_measures" in orient:
        return bool(_list(orient.get("short_measures")))
    members = _dict(cycle["pool"].get("observe")).get("members")
    return isinstance(members, int) and not isinstance(members, bool) and members == 0


def persona_ids(packets: List[Any]) -> List[str]:
    seen: List[str] = []
    for packet in packets:
        if isinstance(packet, dict) and isinstance(packet.get("pool_autonomy"), dict):
            for pid in _list(packet.get("persona_ids")):
                if isinstance(pid, str) and pid not in seen:
                    seen.append(pid)
    return sorted(seen)


def _demand_run(cycles: List[Dict[str, Any]]):
    """(demand_id, cycles since that demand first appeared in an unbroken run to the latest cycle)."""
    latest_ids = [str(d) for d in _list(_orient(cycles[-1]).get("open_demands"))]
    if not latest_ids:
        return None, []
    demand = latest_ids[0]
    run: List[Dict[str, Any]] = []
    for cycle in reversed(cycles):
        if demand in [str(d) for d in _list(_orient(cycle).get("open_demands"))]:
            run.append(cycle)
        else:
            break
    return demand, list(reversed(run))


def _discoveries(run: List[Dict[str, Any]], demand: str) -> List[Dict[str, Any]]:
    found = []
    for cycle in run:
        for entry in _list(_dict(cycle["pool"].get("act")).get("discovery")):
            if isinstance(entry, dict) and str(entry.get("demand_id")) == demand:
                found.append({**entry, "_cycle": cycle})
    return found


def _span(cycles: List[Dict[str, Any]], keys: List[Any]) -> int:
    """Weekday cycles the newest value in ``keys`` (parallel to ``cycles``) has been unchanged."""
    if not keys:
        return 0
    start = len(keys) - 1
    while start > 0 and keys[start - 1] == keys[-1]:
        start -= 1
    return weekday_cycles(cycles[start]["day"], cycles[-1]["day"])


def _stalled(span: int, budget: int) -> bool:
    return span > budget


def _receipts(cycle: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [r for r in _list(_dict(cycle["pool"].get("act")).get("receipts")) if isinstance(r, dict)]


def _route(cycle: Mapping[str, Any], route: str) -> Optional[Dict[str, Any]]:
    found = [r for r in _receipts(cycle) if r.get("route") == route]
    return found[-1] if found else None


def _episode(cycles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Unbroken trailing run of short, completed cycles."""
    run: List[Dict[str, Any]] = []
    for cycle in reversed(cycles):
        if cycle["pool"].get("status") == "completed" and is_short(cycle):
            run.append(cycle)
        else:
            break
    return list(reversed(run))


def judge_persona(persona_id: str, cycles: List[Dict[str, Any]], history: Any, bindings: Any,
                  fetch_decision: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    """Judge one short persona. ``history``/``bindings`` are parsed bodies or a ReadFailed."""
    latest = cycles[-1]
    pool = latest["pool"]
    ref = latest["ref"]
    stages: Dict[str, Dict[str, Any]] = {}

    if pool.get("status") != "completed":
        stages["demand_open"] = _stage("demand_open", "failed",
                                       f"pool_cycle_{pool.get('status')}:{str(pool.get('reason'))[:100]}", ref)
        return _finish(persona_id, latest, stages)

    episode = _episode(cycles)
    demand, run = _demand_run(cycles)
    decide = _dict(pool.get("decide"))
    if not demand:
        opened = decide.get("kind") == "open_demand"
        stages["demand_open"] = _stage("demand_open", "pending" if opened else "failed",
                                       "demand_opened_this_cycle" if opened else "short_pool_without_open_demand", ref)
        return _finish(persona_id, latest, stages)
    age = weekday_cycles(run[0]["day"], latest["day"])
    stages["demand_open"] = _stage("demand_open", "passed", "demand_open", ref, demand_id=demand,
                                   age_weekday_cycles=age, since=str(run[0]["day"]))

    # search_attempted
    searches = _discoveries(run, demand)
    if not searches:
        over = _stalled(age, SEARCH_BUDGET_CYCLES)
        stages["search_attempted"] = _stage("search_attempted", "failed" if over else "pending",
                                            "stalled:no_search_attempt" if over else "no_search_attempt_yet", ref,
                                            demand_id=demand, age_weekday_cycles=age, budget=SEARCH_BUDGET_CYCLES)
    else:
        last = searches[-1]
        stages["search_attempted"] = _stage("search_attempted", "passed", "search_attempted", last["_cycle"]["ref"],
                                            outcome=str(last.get("reason")), matched=last.get("matched"),
                                            attempts=len(searches))

    count = _orient(latest).get("candidate_count")
    registration = _registered(run, demand, searches, age)
    stages["registered"] = registration
    visible = registration["values"].get("visible_refs", [])
    if type(count) is not int or count < len(visible):
        stages["candidate_visible"] = _stage("candidate_visible", "failed", "unreadable:candidate_count", ref)
    elif visible:
        stages["candidate_visible"] = _stage("candidate_visible", "passed", "candidate_visible", ref,
                                             candidate_count=count, visible_refs=visible)
    else:
        keys = [_head(e.get("reason")) for e in searches]
        span = _span([e["_cycle"] for e in searches], keys)
        over = _stalled(span, SAME_OUTCOME_BUDGET_CYCLES)
        if registration["status"] == "passed":
            reason = "registered_not_visible"
        elif count:
            reason = "candidate_not_linked"
        else:
            reason = "no_candidate" if over else "candidate_count_0"
        stages["candidate_visible"] = _stage(
            "candidate_visible", "failed" if over else "pending", "stalled:" + reason if over else reason, ref,
            candidate_count=count, outcome=keys[-1] if keys else None, weekday_cycles=span,
            budget=SAME_OUTCOME_BUDGET_CYCLES)

    stages["consultation"] = _consultation(episode, latest, stages["candidate_visible"])
    stages["operator_decision"] = _operator(latest, stages["consultation"], fetch_decision)
    stages["admitted"] = _admitted(episode, stages["candidate_visible"], stages["operator_decision"], ref)
    member = stages["admitted"]["values"].get("candidate_ref")
    stages["published"] = _published(persona_id, member, history, stages["admitted"])
    stages["running"] = _running(member, bindings, stages["published"])
    result = _finish(persona_id, latest, stages)
    pub = _dict(_dict(pool.get("act")).get("publication"))
    result["publication"] = {"status": pub.get("status"), "reason": pub.get("reason") or pub.get("consultation_reason"),
                             "operator_decision_id": pub.get("operator_decision_id"), "decision_mode": pub.get("decision_mode")}
    return result


def _registration_result(cycle, demand):
    """Validate the scoped Research projection before using any IDs in the report."""
    trace = _orient(cycle).get("registration_trace")
    if trace is None:
        return "legacy", []
    invalid = ("unreadable:registration_identity_mismatch", [])
    if not isinstance(trace, dict) or trace.get("error"):
        if _dict(trace).get("error") == "registration_trace_limit":
            return "unreadable:registration_trace_limit", []
        return invalid
    rows = _dict(trace.get("demands")).get(demand)
    if (not cycle.get("tenant_id") or cycle["tenant_id"] != trace.get("tenant_id")
            or cycle["pool"].get("persona_id") != cycle["persona_id"] or not isinstance(rows, list)):
        return invalid
    seen = set()
    for row in rows:
        aid = _dict(row).get("attempt_id")
        if not isinstance(aid, str) or not re.fullmatch(r"[\w.-]{1,128}", aid) or aid in seen:
            return invalid
        seen.add(aid)
        if row.get("status") == "approved":
            approval = row.get("approval_decision_id")
            if (set(row) != {"attempt_id", "status", "approval_decision_id", "registry_id",
                             "baseline_ref", "candidate_ref"}
                    or not isinstance(approval, str) or not re.fullmatch(r"[\w.-]{1,128}", approval)
                    or row.get("registry_id") != aid or row.get("baseline_ref") != approval
                    or row["candidate_ref"] not in (None, aid)):
                return invalid
        elif (set(row) != {"attempt_id", "status"}
              or row.get("status") not in ("registration_refused", "registration_failed", "missing_readback")):
            return invalid
    # All attempts remain diagnosable even when a sibling supplied a valid candidate.
    for status in ("approved", "missing_readback", "registration_refused", "registration_failed"):
        if any(row["status"] == status for row in rows):
            return status, rows
    return "search_only", []


def _registered(run, demand, searches, age) -> Dict[str, Any]:
    ref = run[-1]["ref"]
    if not searches:
        return _stage("registered", "pending", "not_reached", ref)
    results = [_registration_result(c, demand) for c in run]
    code, attempts = results[-1]
    evidence = {"demand_id": demand, "attempts": attempts}
    if code.startswith("unreadable:"):
        return _stage("registered", "failed", code, ref, **evidence)
    if code == "approved":
        visible = [r["candidate_ref"] for r in attempts if r["status"] == "approved" and r["candidate_ref"]]
        return _stage("registered", "passed", "registration_approved", ref, visible_refs=visible, **evidence)

    span = _span(run, [result[0] for result in results])
    if code in ("search_only", "legacy"):
        # A review/evaluation/backfill ticket is never a registrar receipt.
        # Keep typed failed requests on their original retry budget.
        groups = [[a for a in _list(e.get("actions")) if isinstance(a, dict)] for e in searches]
        last = next((group for group in reversed(groups) if group), [])
        if last:
            evidence["action"] = {k: last[0].get(k) for k in ("action", "match_id", "status")}
        failed = [sorted({a["action"] for a in group if a.get("status") in ("failed", "refused")
                          and a.get("action") in (*TICKET_ACTIONS, "register_candidate")}) for group in groups]
        if failed[-1]:
            span = _span([e["_cycle"] for e in searches], failed)
            code = ("registration_failed:register_candidate" if "register_candidate" in failed[-1]
                    else "ticket_request_failed")
            evidence["reason_readable"] = False
        elif (any(a.get("action") not in TICKET_ACTIONS for group in groups for a in group)
              or (code == "legacy" and not last and _orient(run[-1]).get("candidate_count"))):
            code = "missing_readback"
        else:
            code = "search_only"
            span = _span([e["_cycle"] for e in searches], [_head(e.get("reason")) for e in searches])
    if code == "missing_readback":
        span = age
        code = "unreadable:registration_readback"
    over = _stalled(span, SAME_OUTCOME_BUDGET_CYCLES)
    return _stage("registered", "failed" if over else "pending",
                  "stalled:" + code if over and not code.startswith("unreadable:") else code, ref,
                  weekday_cycles=span, budget=SAME_OUTCOME_BUDGET_CYCLES, **evidence)


def _consultation(episode, latest, candidate_stage) -> Dict[str, Any]:
    """Trial-admission consultation (receipt route consultation:trial_admission) and the envelope
    publication consultation (act.publication)."""
    ref = latest["ref"]
    pub = _dict(_dict(latest["pool"].get("act")).get("publication"))
    pub_status = str(pub.get("status") or "")
    if pub_status in BAD_CONSULTATION:
        span = _span(episode, [str(_dict(_dict(c["pool"].get("act")).get("publication")).get("status") or "") for c in episode])
        return _stage("consultation", "failed", f"stalled:publication_{pub_status}:{str(pub.get('reason'))[:120]}", ref,
                      request_id=pub.get("request_id"), decision_id=pub.get("decision_id"), weekday_cycles_unchanged=span)
    receipt = _route(latest, CONSULT_ROUTE)
    if receipt is None:
        if candidate_stage["status"] != "passed":
            return _stage("consultation", "pending", "not_reached", ref)
        seen = [c for c in episode if _orient(c).get("candidate_count")]
        waited = weekday_cycles(seen[0]["day"], latest["day"]) if seen else 0
        if _dict(latest["pool"].get("decide")).get("kind") == "admit_trial":
            return _stage("consultation", "passed", "consultation_verified_admission_attempted", ref)
        if _stalled(waited, CONSULTATION_BUDGET_CYCLES):
            return _stage("consultation", "failed", "stalled:candidate_without_consultation", ref,
                          waited_weekday_cycles=waited, budget=CONSULTATION_BUDGET_CYCLES)
        return _stage("consultation", "pending", "candidate_waiting_inside_budget", ref, waited_weekday_cycles=waited)
    status = str(receipt.get("status"))
    values = {"request_id": receipt.get("request_id"), "decision_id": receipt.get("decision_id"), "receipt_status": status}
    if status == "operator_decision_required":
        return _stage("consultation", "passed", "consultation_escalated_to_operator", ref, **values)
    keys = [str((_route(c, CONSULT_ROUTE) or {}).get("status") or "") for c in episode]
    span = _span(episode, keys)
    if status in ("consultation_opened", "consultation_pending"):
        if _stalled(span, CONSULTATION_BUDGET_CYCLES):
            return _stage("consultation", "failed", f"stalled:{status}_for_{span}_weekday_cycles", ref,
                          budget=CONSULTATION_BUDGET_CYCLES, **values)
        return _stage("consultation", "pending", status, ref, **values)
    # not_attempted: consultation_unavailable / consultation_state_unknown (the owner could not be read)
    reason = _head(receipt.get("reason"))
    if _stalled(span, SAME_OUTCOME_BUDGET_CYCLES):
        return _stage("consultation", "failed", f"stalled:{reason}_for_{span}_weekday_cycles", ref,
                      budget=SAME_OUTCOME_BUDGET_CYCLES, **values)
    return _stage("consultation", "pending", reason, ref, **values)


def _operator(latest, consultation, fetch_decision) -> Dict[str, Any]:
    ref = latest["ref"]
    receipt = _route(latest, CONSULT_ROUTE)
    admission = _route(latest, ADMIT_ROUTE) or {}
    pub = _dict(_dict(latest["pool"].get("act")).get("publication"))
    decisions = []
    if receipt and receipt.get("status") == "operator_decision_required":
        queued = _dict(receipt.get("operator_decision"))
        decisions.append(_decision_stage(queued, queued.get("decision_id"), ref, fetch_decision,
                                         queue_error=receipt.get("queue_error")))
    elif admission.get("operator_decision_id") or admission.get("decision_mode") == "paper_auto_policy":
        decisions.append(_decision_stage(admission, admission.get("operator_decision_id"), ref, fetch_decision))
    if pub.get("operator_decision_id") or pub.get("decision_mode") == "paper_auto_policy":
        decisions.append(_decision_stage(pub, pub.get("operator_decision_id"), ref, fetch_decision))
    elif pub.get("status") in ("consultation_operator", "operator_pending"):
        queued = _dict(pub.get("operator_decision"))
        error = queued.get("error") if queued.get("status") in ("queue_failed", "read_failed") else None
        decisions.append(_decision_stage(queued, queued.get("decision_id"), ref, fetch_decision, queue_error=error))
    if not decisions:
        passed = consultation["status"] == "passed"
        return _stage("operator_decision", "passed" if passed else "pending",
                      "not_required" if passed else "not_reached", ref)
    if len(decisions) == 1:
        return decisions[0]
    worst = max(decisions, key=lambda d: ("passed", "pending", "failed").index(d["status"]))
    return _stage("operator_decision", worst["status"], worst["reason"], worst["evidence_ref"], decisions=decisions)


def _decision_stage(queued, decision_id, ref, fetch_decision, queue_error=None) -> Dict[str, Any]:
    """The operator state needs a queued decision; its state is read through the evolution-decision detail."""
    if queue_error or not decision_id:
        return _stage("operator_decision", "failed", "stalled:operator_state_without_queued_decision", ref,
                      queue_error=queue_error, queued=queued or None)
    try:
        body = fetch_decision(str(decision_id)) if fetch_decision else ReadFailed("no_decision_reader")
    except ReadFailed as exc:
        body = exc
    if isinstance(body, ReadFailed) or not isinstance(body, dict):
        return _stage("operator_decision", "failed", f"unreadable:operator_decision:{body}", f"decision:{decision_id}")
    data = _dict(body.get("data")) or body
    state = str(data.get("decision_state") or data.get("status") or data.get("state") or "").lower()
    ev = f"decision:{decision_id}"
    if queued.get("decision_mode") == "paper_auto_policy":
        chain = _list(data.get("review_chain"))
        step = _dict(chain[0]) if len(chain) == 1 else {}
        evidence = {key: queued.get(key) for key in
                    ("consultation_reason", "consultation_request_id", "consultation_memo_id")}
        if (data.get("decision_id") != decision_id or state != "approved"
                or step.get("decision_mode") != "paper_auto_policy" or step.get("step_type") != "approved"
                or step.get("actor_id") != "paper-pool-operator-policy-2026-12-12"
                or step.get("actor_role") != "evolution_controller"
                or not evidence["consultation_reason"] or not evidence["consultation_request_id"]
                or any(f"{key}={value}" not in str(step.get("note") or "").split()
                       for key, value in (("reason", evidence["consultation_reason"]),
                                          ("consultation_request_id", evidence["consultation_request_id"]),
                                          ("consultation_memo_id", evidence["consultation_memo_id"])) if value)):
            return _stage("operator_decision", "failed", "paper_policy_evidence_mismatch", ev, decision_state=state)
        return _stage("operator_decision", "passed", "paper_auto_policy", ev, decision_state=state,
                      actor_id=step["actor_id"], **evidence)
    if state in OPERATOR_APPROVED:
        return _stage("operator_decision", "passed", "operator_approved", ev, decision_state=state)
    if state in OPERATOR_OPEN:
        return _stage("operator_decision", "pending", "awaiting_operator", ev, decision_state=state)
    if not state:
        return _stage("operator_decision", "failed", "unreadable:operator_decision_state_missing", ev)
    return _stage("operator_decision", "failed", f"stalled:operator_decision_{state}", ev, decision_state=state)


def _admit_key(receipt: Optional[Mapping[str, Any]]) -> str:
    receipt = receipt or {}
    why = receipt.get("reason") or ",".join(str(r) for r in _list(receipt.get("reasons"))[:2])
    return f"{receipt.get('status') or ''}:{_head(why)}"


def _admitted(episode, candidate_stage, operator_stage, ref) -> Dict[str, Any]:
    """Only a persona:strategy-pool/decisions receipt with action admit and status applied is an admission."""
    applied = None
    for cycle in episode:
        receipt = _route(cycle, ADMIT_ROUTE)
        if receipt and receipt.get("action") == "admit" and receipt.get("status") == "applied":
            applied = (cycle, receipt)
    if applied:
        cycle, receipt = applied
        cand = _dict(_dict(cycle["pool"].get("decide")).get("candidate"))
        member = cand.get("artifact_ref") or _dict(cycle["pool"].get("decide")).get("candidate_ref")
        if candidate_stage["status"] == "passed" and member not in candidate_stage["values"]["visible_refs"]:
            return _stage("admitted", "failed", "admission_candidate_mismatch", cycle["ref"])
        return _stage("admitted", "passed", "admission_applied", cycle["ref"], candidate_ref=member,
                      pool_version=receipt.get("pool_version"), consultation_memo_id=receipt.get("consultation_memo_id"))
    latest = episode[-1]
    receipt = _route(latest, ADMIT_ROUTE)
    if receipt and receipt.get("action") == "admit":
        keys = [_admit_key(_route(c, ADMIT_ROUTE)) for c in episode]
        span = _span(episode, keys)
        what = _admit_key(receipt)
        if _stalled(span, SAME_OUTCOME_BUDGET_CYCLES):
            return _stage("admitted", "failed", f"stalled:admission_{what}_for_{span}_weekday_cycles", latest["ref"],
                          budget=SAME_OUTCOME_BUDGET_CYCLES, reasons=_list(receipt.get("reasons")))
        return _stage("admitted", "pending", f"admission_{what}", latest["ref"], reasons=_list(receipt.get("reasons")))
    if operator_stage["status"] != "passed" or candidate_stage["status"] != "passed":
        return _stage("admitted", "pending", "not_reached", ref)
    return _stage("admitted", "pending", "candidate_not_yet_admitted", ref)


def _rows(body: Any) -> Optional[List[Any]]:
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, list) else None


def _surface_problem(body: Any, key: str) -> Optional[str]:
    surface = _dict(_dict(_dict(body).get("meta")).get("surfaces")).get(key)
    if not isinstance(surface, dict):
        return f"surface_missing:{key}"
    if surface.get("status") != "ok":
        return f"{key}_{surface.get('status')}:{surface.get('reason') or 'unavailable'}"
    return None


def _published(persona_id, member, history, admitted) -> Dict[str, Any]:
    ref = f"publish-history:{persona_id}"
    if admitted["status"] != "passed":
        return _stage("published", "pending", "not_reached", ref)
    if isinstance(history, ReadFailed):
        return _stage("published", "failed", f"unreadable:publish_history:{history}", ref)
    entries = _dict(_dict(_dict(history).get("data")).get("published")) if isinstance(history, dict) else {}
    if not entries:
        return _stage("published", "failed", "unreadable:publish_history_payload_invalid_or_empty", ref)
    for _, entry in sorted(entries.items(), key=lambda kv: int(_dict(kv[1]).get("pool_version") or 0), reverse=True):
        entry = _dict(entry)
        if entry.get("status") == "published" and any(
                isinstance(m, dict) and m.get("artifact_ref") == member for m in _list(entry.get("members"))):
            return _stage("published", "passed", "envelope_published", ref, pool_version=entry.get("pool_version"),
                          envelope_artifact_id=entry.get("envelope_artifact_id"),
                          envelope_version=entry.get("envelope_version"), runtime_id=entry.get("runtime_id"))
    return _stage("published", "pending", "admitted_member_not_in_a_published_envelope_yet", ref)


def _running(member, bindings, published) -> Dict[str, Any]:
    """The runtime binding runs the published *envelope* (artifact_id == envelope_artifact_id), not the member."""
    ref = "runtime-bindings"
    if published["status"] != "passed":
        return _stage("running", "pending", "not_reached", ref)
    if isinstance(bindings, ReadFailed):
        return _stage("running", "failed", f"unreadable:runtime_bindings:{bindings}", ref)
    rows = _rows(bindings)
    if rows is None:
        return _stage("running", "failed", "unreadable:runtime_bindings_payload_invalid", ref)
    problem = _surface_problem(bindings, "runtime_binding_list")
    if problem:
        return _stage("running", "failed", f"unreadable:{problem}", ref)
    envelope = published["values"].get("envelope_artifact_id")
    version = published["values"].get("envelope_version")
    if not envelope:
        return _stage("running", "failed", "unreadable:publish_history_without_envelope_artifact_id", ref)
    mine = [r for r in rows if isinstance(r, dict) and r.get("artifact_id") == envelope
            and (version is None or r.get("artifact_version") == version)]
    for row in mine:
        if str(row.get("status")).lower() == RUNNING_STATUS and row.get("runtime_id"):
            return _stage("running", "passed", "member_running_in_published_envelope",
                          f"runtime-binding:{row.get('runtime_id')}", envelope_artifact_id=envelope, member=member)
    if mine:
        return _stage("running", "pending", f"binding_present_status_{mine[0].get('status')}", ref)
    # publication is confirmed only after its binding moved, so a published envelope with no binding is a break
    return _stage("running", "failed", "stalled:published_envelope_has_no_runtime_binding", ref, envelope_artifact_id=envelope)


def _finish(persona_id: str, latest: Mapping[str, Any], stages: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    ordered = [stages.get(n) or _stage(n, "pending", "not_reached", latest["ref"]) for n in STAGES]
    failed = [s for s in ordered if s["status"] == "failed"]
    if failed:
        verdict = "failed"
    elif all(s["status"] == "passed" for s in ordered):
        verdict = "passed"
    else:
        verdict = "pending"
    first = failed[0] if failed else next((s for s in ordered if s["status"] != "passed"), None)
    return {"persona_id": persona_id, "verdict": verdict, "stages": ordered,
            "first_stalled_stage": first["stage"] if first and verdict == "failed" else None,
            "first_stalled_reason": first["reason"] if first and verdict == "failed" else None,
            "evidence_ref": first["evidence_ref"] if first and verdict == "failed" else latest["ref"],
            "short_measures": _list(_orient(latest).get("short_measures"))}


def judge(packets: Any, fetch_history: Callable[[str], Any], bindings: Any, now: datetime,
          fetch_decision: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    def failed(reason: str) -> Dict[str, Any]:
        return {"owner": OWNER, "judged_at": _iso(now), "verdict": "failed", "failed_personas": ["*"],
                "reason": reason, "personas": []}

    if isinstance(packets, ReadFailed):
        return failed(f"unreadable:ooda_packets:{packets}")
    if not isinstance(packets, dict):
        return failed("unreadable:ooda_packets_payload_invalid")
    problem = _surface_problem(packets, "ooda_packets")
    if problem:
        return failed(f"unreadable:{problem}")
    rows = _list(packets.get("items") or packets.get("data"))
    ids = persona_ids(rows)
    if not ids:
        return failed("unreadable:no_pool_cycle_packets_in_ooda_packets")
    judged: List[Dict[str, Any]] = []
    out_of_scope: List[str] = []
    for pid in ids:
        cycles = persona_cycles(rows, pid)
        if not cycles:
            continue
        status = cycles[-1]["pool"].get("status")
        if status == "skipped" or (status == "completed" and not is_short(cycles[-1])):
            out_of_scope.append(pid)  # skipped: no strategy pool; completed and not short: nothing to refill
            continue
        try:
            history: Any = fetch_history(pid)
        except ReadFailed as exc:
            history = exc
        judged.append(judge_persona(pid, cycles, history, bindings, fetch_decision))
    failed_ids = [p["persona_id"] for p in judged if p["verdict"] == "failed"]
    verdict = "failed" if failed_ids else ("pending" if any(p["verdict"] == "pending" for p in judged) else "passed")
    return {"owner": OWNER, "judged_at": _iso(now), "verdict": verdict, "failed_personas": failed_ids,
            "out_of_scope": out_of_scope, "personas": judged,
            "global_search_health": "judged by probe discovery-pipeline; not judged here"}


def _packet_page(request: urllib.request.Request, timeout: float) -> Any:
    """Same limits and redacted errors as _request, with only the remaining time for this page."""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ReadFailed(f"http_{exc.code}") from None
    except Exception as exc:
        raise ReadFailed(f"request_failed:{type(exc).__name__}") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ReadFailed("response_too_large")
    try:
        return json.loads(raw.decode())
    except ValueError:
        raise ReadFailed("response_not_json") from None


def _read_packets(fetch_page: Callable[[str, float], Any]) -> Dict[str, Any]:
    """Reconstruct the old first page. ControlLoopsService._page uses decimal offsets."""
    deadline = monotonic() + REQUEST_TIMEOUT_SECONDS
    path = PACKETS
    total = None
    seen = set()
    packets = []
    for offset in range(0, PACKET_WINDOW, PACKET_PAGE_SIZE):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ReadFailed("packet_deadline_exceeded")
        page = fetch_page(path, remaining)
        if monotonic() >= deadline:
            raise ReadFailed("packet_deadline_exceeded")
        if not isinstance(page, dict):
            raise ReadFailed("invalid_page")
        if _surface_problem(page, "ooda_packets"):
            return page  # judge reports the exact surface failure, discarding all earlier pages
        info = _dict(page.get("page_info"))
        count = info.get("total")
        if (type(count) is not int or count < 0 or (total is not None and count != total)
                or page["meta"].get("total", count) != count):
            raise ReadFailed("invalid_or_changed_total")
        total = count
        rows = page.get("items", page.get("data"))
        end = min(offset + PACKET_PAGE_SIZE, total)
        if not isinstance(rows, list) or len(rows) != end - offset or page.get("data", rows) != rows:
            raise ReadFailed("incomplete_page")
        token = info.get("next_page_token")
        if "next_page_token" not in info or token != (str(end) if end < total else None):
            raise ReadFailed("invalid_next_page_token")
        for row in rows:
            row = _dict(row)
            packet_id = str(row.get("packet_id") or row.get("id") or "").strip()
            if not packet_id or packet_id in seen:
                raise ReadFailed("missing_or_duplicate_packet_id")
            seen.add(packet_id)
            # Do not accumulate case files or the duplicate data array across pages.
            if isinstance(row.get("pool_autonomy"), dict):
                packets.append({
                    "packet_id": packet_id, "persona_ids": row.get("persona_ids"), "tenant_id": row.get("tenant_id"),
                    "producer": row.get("producer"), "pool_autonomy": row["pool_autonomy"],
                    "updated_at": row.get("updated_at"), "created_at": row.get("created_at"),
                })
        if token is None or end == PACKET_WINDOW:
            break
        path = f"{PACKETS}&page_token={token}"
    return {"items": packets, "meta": page["meta"]}


def check(fetch: Callable[[str], Any], now: Optional[datetime] = None, *,
          fetch_page: Optional[Callable[[str, float], Any]] = None) -> Dict[str, Any]:
    from urllib.parse import quote
    moment = now or datetime.now(timezone.utc)

    def history(persona_id: str) -> Any:
        return fetch(PUBLISH_HISTORY.format(persona_id=quote(persona_id, safe="")))

    def decision(decision_id: str) -> Any:
        return fetch(DECISION.format(decision_id=quote(decision_id, safe="")))

    try:
        packets = _read_packets(fetch_page or (lambda path, timeout: fetch(path)))
    except ReadFailed as exc:
        return judge(exc, history, None, moment, decision)
    if _surface_problem(packets, "ooda_packets"):
        return judge(packets, history, None, moment, decision)
    try:
        bindings = fetch(BINDINGS)
    except ReadFailed as exc:
        bindings = exc
    return judge(packets, history, bindings, moment, decision)


def render(report: Dict[str, Any]) -> str:
    lines = []
    for persona in report.get("personas", []):
        for s in persona["stages"]:
            lines.append(f"{s['status'].upper()} {persona['persona_id']} {s['stage']} reason={s['reason']} ref={s['evidence_ref']}")
        pub = persona.get("publication") or {}
        if pub.get("status") not in (None, "", "unchanged"):
            lines.append(f"INFO {persona['persona_id']} publication={pub.get('status')} reason={pub.get('reason')}")
    # State Probes stores only the final 2000 characters. Group all failures
    # after the verbose stages so one persona cannot displace the others.
    for persona in report.get("personas", []):
        if persona["verdict"] == "failed":
            reg = next(s["values"] for s in persona["stages"] if s["stage"] == "registered")
            attempts = reg.get("attempts", [])
            detail = ""
            if reg.get("demand_id"):
                detail = f" demand={reg['demand_id']}"
                if attempts:
                    detail += f" attempts={len(attempts)}"
                elif reg.get("action"):
                    detail += f" action={reg['action']['action']} match={reg['action']['match_id']}"
            lines.append(f"STALLED {persona['persona_id']} at {persona['first_stalled_stage']} "
                         f"reason={persona['first_stalled_reason'][:120]} ref={persona['evidence_ref']}{detail}")
    if report.get("reason"):
        lines.append(f"FAILED {report['reason']}")
    lines.append(f"VERDICT {report['verdict']} failed={','.join(report['failed_personas']) or '-'}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None, now: Optional[datetime] = None) -> int:
    del argv
    missing = [name for name in REQUIRED if not os.environ.get(name, "").strip()]
    if missing:
        print("skipped: missing " + ", ".join(missing))
        return 77
    base = os.environ["ACCEPTANCE_BFF_URL"].rstrip("/")
    try:
        body = json.dumps({"grant_type": "client_credentials",
                           "client_id": os.environ["ACCEPTANCE_VIEWER_CLIENT_ID"],
                           "client_secret": os.environ["ACCEPTANCE_VIEWER_CLIENT_SECRET"]}).encode()
        login = _request(urllib.request.Request(base + "/bff/auth/dev-login", data=body, method="POST",
                                                headers={"Content-Type": "application/json"}))
        token = str(_dict(login).get("access_token") or "")
        if not token:
            raise ReadFailed("no_access_token")
    except ReadFailed as exc:
        print(f"failed: auth_failed:{exc}")
        return 1

    def request(path: str) -> urllib.request.Request:
        return urllib.request.Request(base + path, method="GET", headers={"Authorization": "Bearer " + token})

    report = check(lambda path: _request(request(path)), now,
                   fetch_page=lambda path, timeout: _packet_page(request(path), timeout))
    print(json.dumps(report, sort_keys=True, ensure_ascii=False, default=str))
    print(render(report))
    return 1 if report["failed_personas"] else 0


if __name__ == "__main__":
    sys.exit(main())
