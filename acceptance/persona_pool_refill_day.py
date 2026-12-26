"""Persona pool refill acceptance: does an emptied pool get a new running member?

Task PROBE-PERSONA-POOL-REFILL-CHAIN-20261209 (RC2: done means merged, not working).
Run by the release probe ``acceptance/probes/persona-pool-refill``.

Read-only, through the BFF with the viewer credential the acceptance stage already passes
(same login and transport as ``acceptance/discovery_pipeline_day.py``). Reads:

* ``GET /bff/ooda/packets?page_size=20`` up to ten times within one request budget:
  the first 200 packets in BFF order, including the personas' daily pool-cycle packets
  (``pool_autonomy``: orient short measures, open demands, candidate_count and scoped registration receipts; decide; act discovery
  and publication);
* ``GET /bff/personas/{id}`` at most once per relevant short persona when the
  cycle packets show ``search_only`` or multiple open demands, to read the
  viewer-authenticated, tenant-scoped ``meta.surfaces.open_demands``
  (``status == "ok"``, ``source == "research_owner"``) and
  ``data.strategyPool.openDemands[].discovery.template_search`` evidence;
* ``GET /bff/personas/{id}/strategy-pool/publish-history`` per short persona;
* ``GET /api/v1/runtime-bindings`` once;
* ``GET /api/v1/evolution-decisions/{decision_id}`` once per queued operator decision.

Besides the shared reads, at most 4 reads per relevant short persona cover the
persona detail owner read, publication history, and both admission and publication
decisions. Global search health is judged by the ``discovery-pipeline`` probe and
is not judged again here.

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
PERSONA_DETAIL = "/bff/personas/{persona_id}"
PUBLISH_HISTORY = "/bff/personas/{persona_id}/strategy-pool/publish-history"
DECISION = "/api/v1/evolution-decisions/{decision_id}"
SNAPSHOT_MAX_AGE = timedelta(hours=24)
CLOCK_SKEW = timedelta(minutes=5)
ID_RE = re.compile(r"[\w.-]{1,128}")
DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
TAIL_LIMIT = 2000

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
                  fetch_decision: Optional[Callable[[str], Any]] = None,
                  fetch_detail: Optional[Callable[[str], Any]] = None,
                  now: Optional[datetime] = None) -> Dict[str, Any]:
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
    has_registration_trace = _orient(latest).get("registration_trace") is not None
    latest_open_demands = [str(d) for d in _list(_orient(latest).get("open_demands"))]
    base_code, base_over = _base_reg_info(registration)
    need_detail = bool(searches) and fetch_detail is not None and (
        (base_code == "search_only" and (has_registration_trace or base_over or len(latest_open_demands) > 1))
        or (len(latest_open_demands) > 1 and not base_code.startswith("unreadable:"))
    )
    if need_detail:
        try:
            raw_detail: Any = fetch_detail(persona_id)
        except ReadFailed as exc:
            raw_detail = exc
        status, open_demands = _parse_open_demands(
            raw_detail, tenant_id=latest.get("tenant_id"), persona_id=persona_id, latest=latest, now=now)
        if status != "ok":
            keep = {k: registration["values"][k] for k in ("demand_id", "attempts", "action")
                    if k in registration["values"]}
            registration = _stage("registered", "failed", status, f"persona-detail:{persona_id}", **keep)
        else:
            registration = _apply_owner_evidence(
                registration, open_demands, latest_open_demands, demand=demand,
                base_code=base_code, base_over=base_over,
                base_span=registration["values"].get("weekday_cycles", age),
                tenant_id=latest["tenant_id"], persona_id=persona_id, latest=latest, now=now,
            )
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
        owner_ev = _dict(registration["values"].get("owner_evidence"))
        if not count and registration["status"] == "pending" and registration["reason"].startswith("evaluation_rejected:"):
            eval_span = owner_ev.get("eval_outcome_span")
            eval_span = eval_span if isinstance(eval_span, int) and not isinstance(eval_span, bool) else span
            stages["candidate_visible"] = _stage(
                "candidate_visible", "pending", "candidate_count_0", ref,
                candidate_count=count, outcome=registration["reason"], weekday_cycles=eval_span,
                budget=SAME_OUTCOME_BUDGET_CYCLES)
        else:
            if registration["status"] == "passed":
                reason = "registered_not_visible"
                outcome = keys[-1] if keys else None
            elif count:
                reason = "candidate_not_linked"
                outcome = keys[-1] if keys else None
            else:
                reason = "no_candidate" if over else "candidate_count_0"
                outcome = registration["reason"] if owner_ev else (keys[-1] if keys else None)
            stages["candidate_visible"] = _stage(
                "candidate_visible", "failed" if over else "pending", "stalled:" + reason if over else reason, ref,
                candidate_count=count, outcome=outcome, weekday_cycles=span,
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


def _base_reg_info(registration: Mapping[str, Any]) -> tuple[str, bool]:
    reason = str(registration.get("reason") or "")
    if registration.get("status") == "passed":
        return "approved", False
    if reason == "search_only":
        return "search_only", False
    if reason == "stalled:search_only":
        return "search_only", True
    if reason.startswith("unreadable:"):
        return reason, False
    return reason.removeprefix("stalled:"), registration.get("status") == "failed"


def _parse_day(value: Any) -> Optional[date]:
    if not isinstance(value, str) or not DAY_RE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_open_demands(detail: Any, *, tenant_id: Any, persona_id: str, latest: Mapping[str, Any],
                        now: Optional[datetime]) -> tuple[str, Optional[Dict[str, Dict[str, Any]]]]:
    """Validate viewer-authenticated persona detail envelope and open_demands owner scope."""
    if isinstance(detail, ReadFailed):
        return f"unreadable:persona_detail:{detail}", None
    if not isinstance(detail, dict):
        return "unreadable:persona_detail_payload_invalid", None
    problem = _surface_problem(detail, "open_demands")
    if problem:
        return f"unreadable:{problem}", None
    meta = _dict(detail.get("meta"))
    surface = _dict(_dict(meta.get("surfaces")).get("open_demands"))
    if surface.get("source") != "research_owner":
        return "unreadable:open_demands_source_unverified", None
    snapshot_raw = surface.get("snapshot_at") or meta.get("snapshot_at")
    if not snapshot_raw:
        return "unreadable:open_demands_snapshot_missing", None
    snapshot_at = _parse_time(snapshot_raw)
    if snapshot_at is None:
        return "unreadable:open_demands_snapshot_invalid", None
    if now is not None:
        if snapshot_at > now + CLOCK_SKEW:
            return "unreadable:open_demands_snapshot_future", None
        if (now - snapshot_at) > SNAPSHOT_MAX_AGE:
            return "unreadable:open_demands_snapshot_stale", None
    if snapshot_at < latest["at"] - CLOCK_SKEW:
        return "unreadable:open_demands_snapshot_stale", None
    data = detail.get("data")
    if not isinstance(data, dict) or not isinstance(tenant_id, str) or not tenant_id:
        return "unreadable:open_demands_identity_mismatch", None
    pid_values = [data.get(k) for k in ("id", "persona_id") if data.get(k) is not None]
    if not pid_values or any(v != persona_id for v in pid_values):
        return "unreadable:open_demands_identity_mismatch", None
    tid_values = [data.get(k) for k in ("tenantId", "tenant_id") if data.get(k) is not None]
    if any(v != tenant_id for v in tid_values):
        return "unreadable:open_demands_identity_mismatch", None
    rows = _dict(data.get("strategyPool")).get("openDemands")
    if not isinstance(rows, list):
        return "unreadable:open_demands_payload_invalid", None
    parsed: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            return "unreadable:open_demands_payload_invalid", None
        did = row.get("demand_id")
        if not isinstance(did, str) or not ID_RE.fullmatch(did) or did in parsed:
            return "unreadable:open_demands_scope_mismatch", None
        if (row.get("tenant_id") != tenant_id or row.get("persona_id") != persona_id
                or row.get("status") != "open"):
            return "unreadable:open_demands_scope_mismatch", None
        if _parse_time(row.get("created_at")) is None or _parse_time(row.get("expires_at")) is None:
            return "unreadable:open_demand_dates_invalid", None
        parsed[did] = row
    return "ok", parsed


def _typed_search_reason(raw: Any, *, has_search: bool) -> str:
    if not has_search:
        return "no_template_search"
    text = str(raw or "").strip()
    if not text:
        return "reason_not_recorded"
    if text in ("run_time_budget_exhausted", "run_budget_exhausted", "search_completed"):
        return text
    for prefix in ("market_evaluation_over_memory", "market_evaluation_over_limit"):
        if text == prefix or text.startswith(prefix + ":"):
            return prefix
    if text.startswith("template_search_unavailable:"):
        rest = text.split(":", 1)[1].strip()
        for prefix in ("market_evaluation_over_memory", "market_evaluation_over_limit",
                       "survivorship_unattested", "survivorship_read_timeout",
                       "survivorship_slot_busy", "template_integrity_mismatch"):
            if rest == prefix or rest.startswith(prefix + ":"):
                return f"template_search_unavailable:{prefix}"
        low = rest.lower()
        has_timeout = "timeout" in low or "timed out" in low or "http 504" in low or "http 408" in low
        if "registry" in low and has_timeout:
            return "template_search_unavailable:registry_timeout"
        if "registry" in low:
            return "template_search_unavailable:registry_unavailable"
        if has_timeout:
            return "template_search_unavailable:timeout"
        return f"template_search_unavailable:{_head(rest)}"
    return _head(text)


def _classify_gate_rejection(attempt: Mapping[str, Any], gate: Mapping[str, Any]) -> tuple[str, bool, List[str]]:
    """Return ``(reason_code, is_numerical_backtest_rejection, failed_checks)``."""
    results = gate.get("results")
    if not isinstance(results, list) or not results:
        return "gate_results_missing", False, []
    rbv = next((r for r in results if isinstance(r, dict) and r.get("criterion_id") == "real_backtest_validation"), None)
    if attempt.get("status") == "rejected" and rbv is not None and rbv.get("passed") is False:
        details = _dict(rbv.get("details"))
        if details.get("status") == "screen_dropped" and details.get("backtest_run_id"):
            return "real_backtest_validation:screen_dropped", True, ["screen_dropped"]
        failed_checks = [str(c) for c in _list(details.get("failed_checks")) if isinstance(c, str) and c][:6]
        if failed_checks and (details.get("backtest_run_id") or isinstance(details.get("checks"), dict)):
            return "real_backtest_validation", True, failed_checks
        if details.get("reason"):
            return f"real_backtest_validation:{_head(details.get('reason'))}", False, []
        if details.get("status") and details.get("status") != "failed":
            return f"real_backtest_validation:{_head(details.get('status'))}", False, []
        return "real_backtest_validation:unverified", False, []
    for row in results:
        if isinstance(row, dict) and row.get("passed") is False and row.get("criterion_id"):
            return _head(row["criterion_id"]), False, []
    if attempt.get("status") == "insufficient_history" or gate.get("replication_status") == "insufficient_history":
        return "insufficient_history", False, []
    return _head(attempt.get("status") or gate.get("summary") or "gate_rejected"), False, []


def _top_reason(counts: Mapping[str, int]) -> str:
    if not counts:
        return "unspecified"
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _summarize_demand(row: Mapping[str, Any], *, tenant_id: str, persona_id: str,
                      latest_day: date, ref_day: date, ref_time: datetime,
                      now: Optional[datetime], primary: bool, primary_span: int,
                      trace_approved: bool = False) -> tuple[Optional[str], Dict[str, Any]]:
    """Summarize verified paper gate receipts for one open demand without copying foreign fields."""
    did = row["demand_id"]
    created_at = _parse_time(row["created_at"])
    expires_at = _parse_time(row["expires_at"])
    assert created_at is not None and expires_at is not None
    is_expired = expires_at <= ref_time
    ts_raw = _dict(row.get("discovery")).get("template_search")
    has_search = isinstance(ts_raw, dict)
    ts = ts_raw if has_search else {}
    attempts_raw = ts.get("attempts")
    if attempts_raw is not None and not isinstance(attempts_raw, dict):
        return "unreadable:open_demands_payload_invalid", {}
    attempts = attempts_raw if isinstance(attempts_raw, dict) else {}
    search_reason = _typed_search_reason(ts.get("reason"), has_search=has_search)
    excluded_by_reason = {
        str(k): v for k, v in _dict(ts.get("excluded_by_reason")).items()
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }

    # Fail closed before processing any attempt if cross-scope data appears anywhere in attempts.
    for attempt in attempts.values():
        if not isinstance(attempt, dict):
            continue
        if attempt.get("tenant_id") not in (None, tenant_id) or attempt.get("persona_id") not in (None, persona_id):
            return "unreadable:open_demands_attempt_scope_mismatch", {}

    reused_total = 0
    reused_latest = 0
    unverified_attempts = 0
    duplicate_attempts = 0
    verified_fresh: List[tuple[date, datetime, str, Dict[str, Any], Dict[str, Any], bool]] = []

    for aid, attempt in attempts.items():
        if not isinstance(attempt, dict):
            unverified_attempts += 1
            continue
        if "reused_from" in attempt:
            reused_total += 1
            rday = _parse_day(attempt.get("attempt_day"))
            if rday == latest_day:
                reused_latest += 1
            continue
        if not isinstance(aid, str) or not ID_RE.fullmatch(aid):
            unverified_attempts += 1
            continue
        if (attempt.get("tenant_id") != tenant_id or attempt.get("persona_id") != persona_id
                or attempt.get("demand_ref") != did or attempt.get("paper_only") is not True):
            unverified_attempts += 1
            continue
        template_id = attempt.get("template_id")
        family_id = attempt.get("family_id")
        dataset_id = attempt.get("dataset_id")
        if (not isinstance(template_id, str) or not template_id.strip()
                or not isinstance(family_id, str) or not family_id.strip()
                or not isinstance(dataset_id, str) or not dataset_id.strip()):
            unverified_attempts += 1
            continue
        if attempt.get("compacted") is True or not isinstance(attempt.get("gate"), dict):
            unverified_attempts += 1
            continue
        gate = attempt["gate"]
        gate_run_id = gate.get("gate_run_id")
        results = gate.get("results")
        if (not isinstance(gate_run_id, str) or not gate_run_id.strip()
                or gate.get("candidate_id") != aid
                or gate.get("admission_status") != attempt.get("status")
                or not isinstance(results, list) or not results):
            unverified_attempts += 1
            continue
        gate_ts = _parse_time(gate.get("timestamp"))
        if gate_ts is None:
            unverified_attempts += 1
            continue
        if "attempt_day" in attempt and attempt["attempt_day"] is not None:
            attempt_day = _parse_day(attempt["attempt_day"])
            if attempt_day is None or abs((gate_ts.date() - attempt_day).days) > 1:
                unverified_attempts += 1
                continue
            used_legacy_date = False
        else:
            attempt_day = gate_ts.date()
            used_legacy_date = True
        if attempt_day > ref_day or (now is not None and (attempt_day > now.date() or gate_ts > now + CLOCK_SKEW)):
            unverified_attempts += 1
            continue
        if gate_ts < created_at - CLOCK_SKEW or attempt_day < created_at.date():
            unverified_attempts += 1
            continue
        verified_fresh.append((attempt_day, gate_ts, aid, attempt, gate, used_legacy_date))

    verified_fresh.sort(key=lambda item: (item[0], item[1], item[2]))
    seen_templates = set()
    seen_gate_runs = set()
    fresh_total = 0
    fresh_latest = 0
    fresh_window = 0
    legacy_undated_attempt_day = 0
    non_numerical_total = 0
    admitted_unregistered = 0
    admitted_approved_missing_trace = False
    first_admitted_day: Optional[date] = None
    registration_error: Optional[str] = None
    rejected_by_reason: Dict[str, int] = {}
    qualifying_days: List[date] = []
    non_numerical_days: List[date] = []
    last_qualifying_evidence: Optional[Dict[str, Any]] = None
    last_non_numerical_evidence: Optional[Dict[str, Any]] = None

    for attempt_day, _gate_ts, aid, attempt, gate, used_legacy_date in verified_fresh:
        tid = attempt["template_id"].strip()
        gid = gate["gate_run_id"].strip()
        if tid in seen_templates or gid in seen_gate_runs:
            duplicate_attempts += 1
            continue
        seen_templates.add(tid)
        seen_gate_runs.add(gid)
        if attempt.get("status") == "admitted":
            if _dict(attempt.get("registration")).get("status") == "approved":
                if not trace_approved:
                    admitted_approved_missing_trace = True
            else:
                admitted_unregistered += 1
                if first_admitted_day is None or attempt_day < first_admitted_day:
                    first_admitted_day = attempt_day
                if attempt.get("registration_error"):
                    registration_error = _head(attempt.get("registration_error"))
            continue
        reason_code, is_numerical, failed_checks = _classify_gate_rejection(attempt, gate)
        if reason_code in ("real_backtest_validation:unverified", "gate_results_missing"):
            unverified_attempts += 1
            continue
        rejected_by_reason[reason_code] = rejected_by_reason.get(reason_code, 0) + 1
        compact = {
            "attempt_id": aid,
            "template_id": tid,
            "family_id": attempt["family_id"].strip(),
            "dataset_id": attempt["dataset_id"].strip(),
            "gate_run_id": gid,
            "day": str(attempt_day),
            "status": str(attempt.get("status") or ""),
            "reason": reason_code,
            "failed_checks": failed_checks,
        }
        if is_numerical:
            fresh_total += 1
            if attempt_day == latest_day:
                fresh_latest += 1
            if weekday_cycles(attempt_day, ref_day) <= SAME_OUTCOME_BUDGET_CYCLES:
                fresh_window += 1
            if used_legacy_date:
                legacy_undated_attempt_day += 1
            qualifying_days.append(attempt_day)
            last_qualifying_evidence = compact
        else:
            non_numerical_total += 1
            non_numerical_days.append(attempt_day)
            last_non_numerical_evidence = compact

    first_qualifying_day = min(qualifying_days) if qualifying_days else None
    last_qualifying_day = max(qualifying_days) if qualifying_days else None
    eval_outcome_span = weekday_cycles(first_qualifying_day, ref_day) if first_qualifying_day else None
    since_last_eval = weekday_cycles(last_qualifying_day, ref_day) if last_qualifying_day else None
    demand_age = weekday_cycles(created_at.date(), ref_day)
    span_for_demand = primary_span if primary else demand_age
    exhausted = (search_reason == "search_completed" and not admitted_unregistered and not trace_approved
                 and (fresh_total > 0 or non_numerical_total > 0 or reused_total > 0 or bool(excluded_by_reason)))

    if trace_approved:
        state = "registered"
    elif admitted_approved_missing_trace:
        state = "unreadable_readback"
    elif is_expired:
        state = "stalled_expired"
    elif admitted_unregistered > 0:
        admit_span = weekday_cycles(first_admitted_day, ref_day) if first_admitted_day else 0
        state = "stalled_admitted_unregistered" if _stalled(admit_span, SAME_OUTCOME_BUDGET_CYCLES) else "admitted_unregistered"
    elif exhausted:
        state = "stalled_exhausted"
    elif fresh_total > 0:
        assert since_last_eval is not None and eval_outcome_span is not None
        if _stalled(since_last_eval, SAME_OUTCOME_BUDGET_CYCLES):
            state = "stalled_no_new_evaluations"
        elif _stalled(eval_outcome_span, SAME_OUTCOME_BUDGET_CYCLES):
            state = "stalled_evaluation_rejected"
        else:
            state = "active_evaluation"
    elif search_reason.startswith("template_search_unavailable:"):
        state = "stalled_search_unavailable" if _stalled(span_for_demand, SAME_OUTCOME_BUDGET_CYCLES) else "search_unavailable"
    elif non_numerical_total > 0:
        nn_span = max(weekday_cycles(min(non_numerical_days), ref_day), span_for_demand)
        state = "stalled_gate_rejected" if _stalled(nn_span, SAME_OUTCOME_BUDGET_CYCLES) else "gate_rejected"
    else:
        state = "stalled_search_only" if _stalled(span_for_demand, SAME_OUTCOME_BUDGET_CYCLES) else "search_only"

    summary = {
        "demand_id": did,
        "primary": primary,
        "state": state,
        "expired": is_expired,
        "demand_age_weekday_cycles": demand_age,
        "search_reason": search_reason,
        "excluded_by_reason": excluded_by_reason,
        "fresh_total": fresh_total,
        "fresh_latest": fresh_latest,
        "fresh_window": fresh_window,
        "reused_total": reused_total,
        "reused_latest": reused_latest,
        "non_numerical_total": non_numerical_total,
        "admitted_unregistered": admitted_unregistered,
        "unverified_attempts": unverified_attempts,
        "duplicate_attempts": duplicate_attempts,
        "legacy_undated_attempt_day": legacy_undated_attempt_day,
        "registration_error": registration_error,
        "rejected_by_reason": rejected_by_reason,
        "top_rejection_reason": _top_reason(rejected_by_reason) if rejected_by_reason else None,
        "first_qualifying_day": str(first_qualifying_day) if first_qualifying_day else None,
        "last_qualifying_day": str(last_qualifying_day) if last_qualifying_day else None,
        "eval_outcome_span": eval_outcome_span,
        "since_last_eval": since_last_eval,
        "last_qualifying_evidence": last_qualifying_evidence,
        "last_evidence": last_qualifying_evidence or last_non_numerical_evidence,
        "span_weekday_cycles": span_for_demand,
        "search_run_at": str(ts.get("run_at")) if ts.get("run_at") else None,
    }
    return None, summary


def _apply_owner_evidence(registration: Dict[str, Any], open_demands: Dict[str, Dict[str, Any]],
                          latest_open_demands: List[str], *, demand: str, base_code: str, base_over: bool,
                          base_span: int, tenant_id: str, persona_id: str, latest: Mapping[str, Any],
                          now: Optional[datetime]) -> Dict[str, Any]:
    """Refine ``registered`` using scoped Research owner evidence without suppressing stalls."""
    ref = f"persona-detail:{persona_id}"
    latest_day = latest["day"]
    ref_day = latest_day
    ref_time = now if now is not None else latest["at"]
    keep = {k: registration["values"][k] for k in ("demand_id", "attempts", "action", "visible_refs")
            if k in registration["values"]}
    ordered_secondary: List[str] = []
    for sid in latest_open_demands:
        if sid != demand and sid not in ordered_secondary:
            ordered_secondary.append(sid)
    for sid in sorted(open_demands):
        if sid != demand and sid not in ordered_secondary:
            ordered_secondary.append(sid)

    all_summaries: List[Dict[str, Any]] = []
    primary_summary: Optional[Dict[str, Any]] = None
    missing_primary = demand not in open_demands
    missing_secondary = False
    sec_unreadable_reason: Optional[str] = None
    sec_stalled: Optional[Dict[str, Any]] = None

    if not missing_primary:
        err, summary = _summarize_demand(
            open_demands[demand], tenant_id=tenant_id, persona_id=persona_id,
            latest_day=latest_day, ref_day=ref_day, ref_time=ref_time, now=now,
            primary=True, primary_span=base_span, trace_approved=(base_code == "approved"),
        )
        if err:
            return _stage("registered", "failed", err, ref, **keep)
        primary_summary = summary
        all_summaries.append(summary)

    for sid in ordered_secondary:
        if sid not in open_demands:
            missing_secondary = True
            all_summaries.append({
                "demand_id": sid, "primary": False, "state": "open_demand_missing",
                "search_reason": "open_demand_missing", "fresh_latest": 0, "fresh_total": 0,
                "reused_latest": 0, "reused_total": 0, "rejected_by_reason": {}, "last_evidence": None,
            })
            continue
        sec_trace_code, _ = _registration_result(latest, sid)
        err, summary = _summarize_demand(
            open_demands[sid], tenant_id=tenant_id, persona_id=persona_id,
            latest_day=latest_day, ref_day=ref_day, ref_time=ref_time, now=now,
            primary=False, primary_span=0, trace_approved=(sec_trace_code == "approved"),
        )
        if err:
            return _stage("registered", "failed", err, ref, **keep)
        all_summaries.append(summary)
        if sec_trace_code.startswith("unreadable:") and sec_unreadable_reason is None:
            sec_unreadable_reason = sec_trace_code
        elif summary["state"] == "unreadable_readback" and sec_unreadable_reason is None:
            sec_unreadable_reason = "unreadable:registration_readback"
        elif summary["state"].startswith("stalled_") and sec_stalled is None:
            sec_stalled = summary

    extra = {**keep, "open_demands": all_summaries}
    if primary_summary is not None:
        extra["owner_evidence"] = primary_summary

    cycle_stale = now is not None and (
        latest_day > now.date() or weekday_cycles(latest_day, now.date()) > SEARCH_BUDGET_CYCLES
    )
    if cycle_stale:
        return _stage("registered", "failed", "stalled:stale_cycle", ref,
                      weekday_cycles=weekday_cycles(latest_day, now.date()) if now and latest_day <= now.date() else 0,
                      budget=SEARCH_BUDGET_CYCLES, **extra)
    if missing_primary:
        return _stage("registered", "failed", "unreadable:open_demand_missing", ref, **extra)
    assert primary_summary is not None

    if base_code != "search_only":
        # Preserve primary non-search_only verdict unless a secondary demand failed.
        if sec_unreadable_reason:
            return _stage("registered", "failed", sec_unreadable_reason, ref, **extra)
        if missing_secondary:
            return _stage("registered", "failed", "unreadable:open_demand_missing", ref, **extra)
        if sec_stalled is not None and registration["status"] in ("pending", "passed"):
            return _stage(
                "registered", "failed",
                f"stalled:secondary_demand:{sec_stalled['demand_id']}:{sec_stalled['state'].removeprefix('stalled_')}",
                ref, **extra)
        return _stage("registered", registration["status"], registration["reason"],
                      registration["evidence_ref"],
                      **{k: v for k, v in registration["values"].items() if k not in keep}, **extra)

    state = primary_summary["state"]
    top = primary_summary.get("top_rejection_reason") or "unspecified"
    span = primary_summary["span_weekday_cycles"]
    if state == "unreadable_readback":
        status, reason = "failed", "unreadable:registration_readback"
    elif state == "stalled_expired":
        status, reason = "failed", "stalled:demand_expired"
    elif state == "stalled_admitted_unregistered":
        status, reason = "failed", "stalled:admitted_without_registration"
    elif state == "admitted_unregistered":
        status, reason = "pending", "admitted_without_registration"
    elif state == "stalled_exhausted":
        status, reason = "failed", "stalled:template_search_exhausted"
    elif state == "stalled_no_new_evaluations":
        status, reason, span = "failed", "stalled:no_new_evaluations", primary_summary["since_last_eval"]
    elif state == "stalled_evaluation_rejected":
        status, reason, span = "failed", f"stalled:evaluation_rejected:{top}", primary_summary["eval_outcome_span"]
    elif state == "active_evaluation":
        status, reason, span = "pending", f"evaluation_rejected:{top}", primary_summary["eval_outcome_span"]
    elif state == "stalled_search_unavailable":
        status, reason = "failed", f"stalled:{primary_summary['search_reason']}"
    elif state == "search_unavailable":
        status, reason = "pending", primary_summary["search_reason"]
    elif state == "stalled_gate_rejected":
        status, reason = "failed", f"stalled:gate_rejected:{top}"
    elif state == "gate_rejected":
        status, reason = "pending", f"gate_rejected:{top}"
    elif state == "stalled_search_only":
        status, reason = "failed", "stalled:search_only"
    else:
        status, reason = "pending", "search_only"

    if status == "pending":
        if sec_unreadable_reason:
            status, reason = "failed", sec_unreadable_reason
        elif missing_secondary:
            status, reason = "failed", "unreadable:open_demand_missing"
        elif sec_stalled is not None:
            status = "failed"
            reason = f"stalled:secondary_demand:{sec_stalled['demand_id']}:{sec_stalled['state'].removeprefix('stalled_')}"

    return _stage("registered", status, reason, ref,
                  weekday_cycles=span, budget=SAME_OUTCOME_BUDGET_CYCLES, **extra)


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


def _demand_progress_label(stages: Mapping[str, Mapping[str, Any]]) -> str:
    reg = _dict(stages.get("registered"))
    reason = str(reg.get("reason") or "")
    if reg.get("status") == "passed":
        return "registered"
    if reason.startswith("evaluation_rejected:"):
        return "active_evaluation_rejected"
    if reason.startswith("stalled:evaluation_rejected:"):
        return "stalled_evaluation_rejected"
    if reason == "stalled:no_new_evaluations":
        return "stalled_no_new_evaluations"
    if reason == "stalled:template_search_exhausted":
        return "stalled_exhausted"
    if reason == "stalled:demand_expired":
        return "stalled_expired"
    if reason == "stalled:stale_cycle":
        return "stalled_stale_cycle"
    if reason in ("admitted_without_registration", "stalled:admitted_without_registration"):
        return reason
    if reason.startswith("unreadable:"):
        return "unreadable"
    if reason.startswith("stalled:"):
        return reason.removeprefix("stalled:")
    return reason or "unknown"


def _finish(persona_id: str, latest: Mapping[str, Any], stages: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    ordered = [stages.get(n) or _stage(n, "pending", "not_reached", latest["ref"]) for n in STAGES]
    stage_map = {s["stage"]: s for s in ordered}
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
            "short_measures": _list(_orient(latest).get("short_measures")),
            "operational_status": {
                "demand_progress": _demand_progress_label(stage_map),
                "registration": stage_map["registered"]["status"],
                "candidate_visibility": stage_map["candidate_visible"]["status"],
                "final_membership": stage_map["running"]["status"],
            }}


def judge(packets: Any, fetch_history: Callable[[str], Any], bindings: Any, now: datetime,
          fetch_decision: Optional[Callable[[str], Any]] = None,
          fetch_detail: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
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
        judged.append(judge_persona(pid, cycles, history, bindings, fetch_decision,
                                    fetch_detail=fetch_detail, now=now))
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
          fetch_page: Optional[Callable[[str, float], Any]] = None,
          fetch_detail: Optional[Callable[[str], Any]] = None) -> Dict[str, Any]:
    from urllib.parse import quote
    moment = now or datetime.now(timezone.utc)
    detail_cache: Dict[str, Any] = {}

    def history(persona_id: str) -> Any:
        return fetch(PUBLISH_HISTORY.format(persona_id=quote(persona_id, safe="")))

    def decision(decision_id: str) -> Any:
        return fetch(DECISION.format(decision_id=quote(decision_id, safe="")))

    def detail(persona_id: str) -> Any:
        if persona_id not in detail_cache:
            try:
                if fetch_detail is not None:
                    detail_cache[persona_id] = fetch_detail(persona_id)
                else:
                    detail_cache[persona_id] = fetch(PERSONA_DETAIL.format(persona_id=quote(persona_id, safe="")))
            except ReadFailed as exc:
                detail_cache[persona_id] = exc
        return detail_cache[persona_id]

    try:
        packets = _read_packets(fetch_page or (lambda path, timeout: fetch(path)))
    except ReadFailed as exc:
        return judge(exc, history, None, moment, decision, fetch_detail=detail)
    if _surface_problem(packets, "ooda_packets"):
        return judge(packets, history, None, moment, decision, fetch_detail=detail)
    try:
        bindings = fetch(BINDINGS)
    except ReadFailed as exc:
        bindings = exc
    return judge(packets, history, bindings, moment, decision, fetch_detail=detail)


def _render_demand_line(persona_id: str, demand: Mapping[str, Any]) -> str:
    rej_map = _dict(demand.get("rejected_by_reason"))
    rej_items = sorted(rej_map.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))[:2]
    rej_text = ",".join(f"{k}:{v}" for k, v in rej_items) if rej_items else "-"
    last = _dict(demand.get("last_evidence"))
    last_text = f"{last.get('day')}:{last.get('template_id')}" if last.get("day") and last.get("template_id") else "-"
    line = (
        f"DEMAND {persona_id} {demand.get('demand_id')} state={demand.get('state')} "
        f"fresh={demand.get('fresh_latest', 0)}/{demand.get('fresh_total', 0)} "
        f"reused={demand.get('reused_latest', 0)}/{demand.get('reused_total', 0)} "
        f"search={demand.get('search_reason')} rej={rej_text} last={last_text}"
    )
    return line[:260]


def render(report: Dict[str, Any]) -> str:
    lines = []
    for persona in report.get("personas", []):
        for s in persona["stages"]:
            lines.append(f"{s['status'].upper()} {persona['persona_id']} {s['stage']} reason={s['reason']} ref={s['evidence_ref']}")
        pub = persona.get("publication") or {}
        if pub.get("status") not in (None, "", "unchanged"):
            lines.append(f"INFO {persona['persona_id']} publication={pub.get('status')} reason={pub.get('reason')}")
    # State Probes stores only the final 2000 characters. Group all failures
    # and compact open-demand evidence after the verbose stages so one persona
    # cannot displace the others.
    stalled_lines = []
    demand_lines = []
    for persona in report.get("personas", []):
        reg = next(s["values"] for s in persona["stages"] if s["stage"] == "registered")
        if persona["verdict"] == "failed":
            attempts = reg.get("attempts", [])
            detail = ""
            if reg.get("demand_id"):
                detail = f" demand={reg['demand_id']}"
                if attempts:
                    detail += f" attempts={len(attempts)}"
                elif reg.get("action"):
                    detail += f" action={reg['action']['action']} match={reg['action']['match_id']}"
            stalled_lines.append(f"STALLED {persona['persona_id']} at {persona['first_stalled_stage']} "
                                 f"reason={persona['first_stalled_reason'][:120]} ref={persona['evidence_ref']}{detail}")
        for demand in _list(reg.get("open_demands")):
            if isinstance(demand, dict):
                demand_lines.append(_render_demand_line(persona["persona_id"], demand))
    footer_lines = []
    if report.get("reason"):
        footer_lines.append(f"FAILED {report['reason']}")
    footer_lines.append(f"VERDICT {report['verdict']} failed={','.join(report['failed_personas']) or '-'}")
    tail_budget = TAIL_LIMIT - 40
    reserved = sum(len(line) + 1 for line in stalled_lines + footer_lines)
    kept_demands = []
    for line in demand_lines:
        if reserved + len(line) + 1 > tail_budget:
            break
        kept_demands.append(line)
        reserved += len(line) + 1
    lines.extend(stalled_lines)
    lines.extend(kept_demands)
    lines.extend(footer_lines)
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
