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
  cycle packets show ``search_only``, traced no-search, an Act-created
  demand, or multiple open demands, to read the viewer-authenticated,
  tenant-scoped ``meta.surfaces.open_demands``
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
import math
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
_EXPECTED_REPLICATION_STATUS = {
    "rejected": "failed",
    "admitted": "passed",
    "insufficient_history": "insufficient_history",
}
_VALID_TERMINAL_ATTEMPT_STATUSES = frozenset(_EXPECTED_REPLICATION_STATUS.keys())
_VALID_REUSED_ATTEMPT_STATUSES = frozenset({"rejected", "insufficient_history"})
REQUIRED_GATE_CRITERIA = frozenset({
    "schema_validity",
    "lineage_complete",
    "governance_context",
    "no_live_bypass",
    "real_backtest_validation",
    "mechanism_stage",
})
OPTIONAL_GATE_CRITERIA = frozenset({
    "confidence_score",
    "replication_notes_present",
    "evaluation_hypotheses",
    "implementation_ready",
})
_IDENTITY_CORRUPT_REASONS = frozenset({
    "unreadable:registration_identity_mismatch",
    "unreadable:open_demands_attempt_scope_mismatch",
    "unreadable:open_demands_scope_mismatch",
    "unreadable:open_demands_identity_mismatch",
})
_REFUSAL_ERROR_REASONS = frozenset({
    "governance_approval_not_decided_approved",
    "registry_entry_not_approved",
    "approved_baseline_unavailable",
})


def _is_registration_refusal_error(error: Any) -> bool:
    """Match CandidateRegistrationError refusal codes emitted by pool_autonomy_cycle.py:219-225."""
    if not isinstance(error, str):
        return False
    kind, _, detail = error.partition(":")
    return kind == "CandidateRegistrationError" and detail.partition(":")[0] in _REFUSAL_ERROR_REASONS

TICKET_ACTIONS = ("create_research_ticket", "promote_seed_candidate", "run_rapid_eval", "request_data_backfill")
# Exact numerical check names emitted by services/research/replication/gate.py:1830-1853.
NUMERICAL_BACKTEST_CHECKS = frozenset({
    "sharpe_values_finite",
    "oos_sharpe_positive_after_costs",
    "oos_sharpe_exceeds_deflated_threshold",
    "oos_sharpe_beats_buy_and_hold",
    "oos_max_drawdown_within_mandate",
    "oos_minimum_round_trips_met",
    "walk_forward_consistent_across_folds",
})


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


def _utc(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _parse_utc_time(value: Any) -> Optional[datetime]:
    moment = _parse_time(value)
    return _utc(moment) if moment is not None else None


def _packet_time(packet: Mapping[str, Any]) -> Optional[datetime]:
    ms = _dict(packet.get("producer")).get("cron_run_at_ms")
    if isinstance(ms, (int, float)) and not isinstance(ms, bool):
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    for key in ("updated_at", "created_at"):
        moment = _parse_utc_time(packet.get(key))
        if moment:
            return moment
    return None


def _cycles_scope_mismatch(persona_id: str, cycles: List[Dict[str, Any]]) -> bool:
    """Return True if contributing cycles have missing, contradictory, or mixed tenant/persona identity."""
    if not cycles:
        return False
    tenants = set()
    for c in cycles:
        if c.get("scope_mismatch"):
            return True
        tid = c.get("tenant_id")
        if not isinstance(tid, str) or not tid.strip():
            return True
        tenants.add(tid.strip())
        if c.get("persona_id") not in (None, persona_id):
            return True
        pool = c.get("pool")
        if isinstance(pool, Mapping):
            if "persona_id" in pool and pool.get("persona_id") != persona_id:
                return True
            if "tenant_id" in pool and pool.get("tenant_id") != tid:
                return True
    return len(tenants) != 1


def persona_cycles(packets: List[Any], persona_id: str) -> List[Dict[str, Any]]:
    """One entry per day (the newest packet that day), oldest first, only packets carrying pool_autonomy."""
    contributing: List[tuple[datetime, Dict[str, Any], Dict[str, Any]]] = []
    for packet in packets:
        if not isinstance(packet, dict) or persona_id not in _list(packet.get("persona_ids")):
            continue
        pool = packet.get("pool_autonomy")
        moment = _packet_time(packet)
        if not isinstance(pool, dict) or moment is None:
            continue
        contributing.append((moment, packet, pool))
    tenants = set()
    scope_mismatch = False
    for _moment, packet, pool in contributing:
        tid = packet.get("tenant_id")
        if not isinstance(tid, str) or not tid.strip():
            scope_mismatch = True
        else:
            tenants.add(tid.strip())
        if "persona_id" in pool and pool.get("persona_id") != persona_id:
            scope_mismatch = True
        if "tenant_id" in pool and pool.get("tenant_id") != tid:
            scope_mismatch = True
    if len(tenants) > 1:
        scope_mismatch = True
    by_day: Dict[date, Dict[str, Any]] = {}
    for moment, packet, pool in contributing:
        day = moment.date()
        if day not in by_day or moment > by_day[day]["at"]:
            by_day[day] = {"day": day, "at": moment, "pool": pool, "tenant_id": packet.get("tenant_id"),
                           "persona_id": persona_id, "ref": f"packet:{packet.get('packet_id')}",
                           "scope_mismatch": scope_mismatch}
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


def _demand_run_for(cycles: List[Dict[str, Any]], demand: str) -> List[Dict[str, Any]]:
    """Cycles since ``demand`` first appeared in an unbroken run to the latest cycle."""
    run: List[Dict[str, Any]] = []
    for cycle in reversed(cycles):
        if demand in [str(d) for d in _list(_orient(cycle).get("open_demands"))]:
            run.append(cycle)
        else:
            break
    return list(reversed(run))


def _demand_run(cycles: List[Dict[str, Any]]):
    """(demand_id, cycles since that demand first appeared in an unbroken run to the latest cycle)."""
    latest_ids = [str(d) for d in _list(_orient(cycles[-1]).get("open_demands"))]
    if not latest_ids:
        return None, []
    demand = latest_ids[0]
    return demand, _demand_run_for(cycles, demand)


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
    """Unbroken trailing run of short, completed cycles sharing the latest cycle's tenant and persona."""
    if not cycles:
        return []
    latest_tenant = cycles[-1].get("tenant_id")
    latest_persona = cycles[-1].get("persona_id")
    if not isinstance(latest_tenant, str) or not latest_tenant.strip():
        return []
    run: List[Dict[str, Any]] = []
    for cycle in reversed(cycles):
        if (not cycle.get("scope_mismatch")
                and cycle.get("tenant_id") == latest_tenant
                and cycle.get("persona_id") == latest_persona
                and cycle["pool"].get("status") == "completed" and is_short(cycle)):
            run.append(cycle)
        else:
            break
    return list(reversed(run))


def _search_attempted(did: str, d_searches: List[Dict[str, Any]], d_age: int, *,
                      ref: str, cycle_stale: bool, stale_days: int) -> Dict[str, Any]:
    if not d_searches:
        over = _stalled(d_age, SEARCH_BUDGET_CYCLES)
        if over:
            s_status, s_reason, s_span = "failed", "stalled:no_search_attempt", d_age
        elif cycle_stale:
            s_status, s_reason, s_span = "failed", "stalled:stale_cycle", stale_days
        else:
            s_status, s_reason, s_span = "pending", "no_search_attempt_yet", d_age
        return _stage("search_attempted", s_status, s_reason, ref,
                      demand_id=did, age_weekday_cycles=d_age,
                      weekday_cycles=s_span, budget=SEARCH_BUDGET_CYCLES)
    last = d_searches[-1]
    return _stage("search_attempted", "passed", "search_attempted", last["_cycle"]["ref"],
                  outcome=str(last.get("reason")), matched=last.get("matched"),
                  attempts=len(d_searches), demand_id=did)


def _merge_search_stages(demand: str, ordered_demands: List[str],
                         search_stages: Mapping[str, Dict[str, Any]]) -> Dict[str, Any]:
    if len(ordered_demands) <= 1:
        return search_stages[demand]
    failed = [search_stages[sid] for sid in ordered_demands if search_stages[sid]["status"] == "failed"]
    if failed:
        no_search = next((st for st in failed if st["reason"] == "stalled:no_search_attempt"), None)
        return no_search if no_search is not None else failed[0]
    if search_stages[demand]["status"] == "pending":
        return search_stages[demand]
    pending = next((search_stages[sid] for sid in ordered_demands if search_stages[sid]["status"] == "pending"), None)
    return pending if pending is not None else search_stages[demand]


def _budget_for_reason(reason: str) -> int:
    return SEARCH_BUDGET_CYCLES if "no_search_attempt" in reason else SAME_OUTCOME_BUDGET_CYCLES


def _persona_preflight(persona_id: str, cycles: List[Dict[str, Any]],
                       now: Optional[datetime]) -> Optional[Dict[str, Any]]:
    """Compute demand/trace/search state and detail-fetch decision shared by judge() and judge_persona()."""
    if _cycles_scope_mismatch(persona_id, cycles):
        return None
    latest = cycles[-1]
    pool = latest["pool"]
    if pool.get("status") != "completed":
        return None
    ref = latest["ref"]
    episode = _episode(cycles)
    cycle_stale = now is not None and (
        latest["day"] > now.date() or weekday_cycles(latest["day"], now.date()) > SEARCH_BUDGET_CYCLES
    )
    stale_days = weekday_cycles(latest["day"], now.date()) if (now is not None and latest["day"] <= now.date()) else 0
    demand, run = _demand_run(cycles)
    act_first_demands: set[str] = set()
    act_created_order: List[str] = _act_created_demand_ids(latest)
    act_created_siblings: List[str] = []
    if not demand:
        if any(
            ("persona_id" in c["pool"] and c["pool"].get("persona_id") != persona_id)
            or ("tenant_id" in c["pool"] and c["pool"].get("tenant_id") != c.get("tenant_id"))
            for c in cycles
        ):
            return None
        if not act_created_order:
            return None
        demand = act_created_order[0]
        act_first_demands = set(act_created_order)
        run = [latest]
        age = 0
    else:
        age = weekday_cycles(run[0]["day"], latest["day"])

    latest_open_demands: List[str] = []
    for raw_d in (act_created_order if act_first_demands else _list(_orient(latest).get("open_demands"))):
        sd = str(raw_d)
        if sd not in latest_open_demands:
            latest_open_demands.append(sd)
    if not act_first_demands:
        act_created_siblings = [did for did in act_created_order if did not in latest_open_demands]
    demand_runs: Dict[str, List[Dict[str, Any]]] = {}
    demand_searches: Dict[str, List[Dict[str, Any]]] = {}
    demand_ages: Dict[str, int] = {}
    demand_search_stages: Dict[str, Dict[str, Any]] = {}
    demand_bases: Dict[str, Dict[str, Any]] = {}
    for did in latest_open_demands:
        if did in act_first_demands:
            d_run = [latest]
            d_searches = _discoveries(d_run, did)
            d_age = 0
            trace_obj = _orient(latest).get("registration_trace")
            if trace_obj is not None and (
                not isinstance(trace_obj, dict) or trace_obj.get("error")
                or not latest.get("tenant_id") or latest["tenant_id"] != trace_obj.get("tenant_id")
                or latest["pool"].get("persona_id") != persona_id
            ):
                base_st = _stage("registered", "failed", "unreadable:registration_identity_mismatch",
                                 ref, demand_id=did, attempts=[])
            elif d_searches:
                base_st = _stage("registered", "pending", "search_only", ref,
                                 demand_id=did, attempts=[], weekday_cycles=0,
                                 budget=SAME_OUTCOME_BUDGET_CYCLES)
            else:
                base_st = _stage("registered", "pending", "not_reached", ref,
                                 demand_id=did, attempts=[])
        else:
            d_run = run if did == demand else _demand_run_for(cycles, did)
            d_searches = _discoveries(d_run, did)
            d_age = age if did == demand else weekday_cycles(d_run[0]["day"], latest["day"])
            base_st = _registered(d_run, did, d_searches, d_age)
        demand_runs[did] = d_run
        demand_searches[did] = d_searches
        demand_ages[did] = d_age
        demand_search_stages[did] = _search_attempted(
            did, d_searches, d_age, ref=ref, cycle_stale=cycle_stale, stale_days=stale_days)
        demand_bases[did] = base_st
    corrupt_trace = next(
        (st for st in demand_bases.values()
         if st["status"] == "failed" and st["reason"].startswith("unreadable:")
         and st["reason"] != "unreadable:registration_readback"),
        None,
    )
    if corrupt_trace is None and _trace_has_cross_demand_conflict(cycles):
        corrupt_trace = _stage(
            "registered", "failed", "unreadable:registration_identity_mismatch",
            ref, demand_id=demand, attempts=[],
        )
    prior_open_demands = {str(d) for c in cycles for d in _list(_orient(c).get("open_demands"))}
    all_visible_refs: List[str] = []
    if corrupt_trace is None:
        for did in latest_open_demands:
            for vref in demand_bases[did]["values"].get("visible_refs", []):
                if vref not in all_visible_refs:
                    all_visible_refs.append(vref)
    registration = demand_bases[demand]
    has_registration_trace = _orient(latest).get("registration_trace") is not None
    base_code, base_over = _base_reg_info(registration)
    need_detail = corrupt_trace is None and (
        bool(act_first_demands)
        or bool(act_created_siblings)
        or (base_code == "search_only" and (has_registration_trace or base_over))
        or (base_code == "not_reached" and has_registration_trace)
        or len(latest_open_demands) > 1
    )
    return {
        "latest": latest,
        "ref": ref,
        "episode": episode,
        "cycle_stale": cycle_stale,
        "stale_days": stale_days,
        "demand": demand,
        "run": run,
        "age": age,
        "act_first_demands": act_first_demands,
        "act_created_siblings": act_created_siblings,
        "latest_open_demands": latest_open_demands,
        "demand_runs": demand_runs,
        "demand_searches": demand_searches,
        "demand_ages": demand_ages,
        "demand_search_stages": demand_search_stages,
        "demand_bases": demand_bases,
        "corrupt_trace": corrupt_trace,
        "prior_open_demands": prior_open_demands,
        "all_visible_refs": all_visible_refs,
        "need_detail": need_detail,
    }


def judge_persona(persona_id: str, cycles: List[Dict[str, Any]], history: Any, bindings: Any,
                  fetch_decision: Optional[Callable[[str], Any]] = None,
                  fetch_detail: Optional[Callable[[str], Any]] = None,
                  now: Optional[datetime] = None,
                  prefetched_detail: Optional[tuple[str, Optional[Dict[str, Dict[str, Any]]], Optional[datetime]]] = None,
                  prefetched_deduped: Optional[Dict[str, Dict[str, Any]]] = None,
                  preflight: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Judge one short persona. ``history``/``bindings`` are parsed bodies or a ReadFailed."""
    now = _utc(now) if now is not None else None
    if _cycles_scope_mismatch(persona_id, cycles):
        safe_ref = f"persona:{persona_id}"
        has_open = any(bool(_list(_orient(c).get("open_demands"))) for c in cycles)
        stage_name = "registered" if has_open else "demand_open"
        stages: Dict[str, Dict[str, Any]] = {
            stage_name: _stage(stage_name, "failed", "unreadable:registration_identity_mismatch", safe_ref)
        }
        result = _finish(persona_id, {"ref": safe_ref, "pool": {}}, stages)
        result["publication"] = {"status": None, "reason": None,
                                 "operator_decision_id": None, "decision_mode": None}
        return result
    latest = cycles[-1]
    pool = latest["pool"]
    ref = latest["ref"]
    stages = {}

    if pool.get("status") != "completed":
        stages["demand_open"] = _stage("demand_open", "failed",
                                       f"pool_cycle_{pool.get('status')}:{str(pool.get('reason'))[:100]}", ref)
        return _finish(persona_id, latest, stages)

    pf = preflight if preflight is not None else _persona_preflight(persona_id, cycles, now)
    if pf is None:
        episode = _episode(cycles)
        cycle_stale = now is not None and (
            latest["day"] > now.date() or weekday_cycles(latest["day"], now.date()) > SEARCH_BUDGET_CYCLES
        )
        stale_days = weekday_cycles(latest["day"], now.date()) if (now is not None and latest["day"] <= now.date()) else 0
        if any(
            ("persona_id" in c["pool"] and c["pool"].get("persona_id") != persona_id)
            or ("tenant_id" in c["pool"] and c["pool"].get("tenant_id") != c.get("tenant_id"))
            for c in cycles
        ):
            stages["demand_open"] = _stage("demand_open", "failed", "unreadable:registration_identity_mismatch", ref)
            return _finish(persona_id, latest, stages)
        opened = _dict(pool.get("decide")).get("kind") == "open_demand"
        if opened and cycle_stale:
            stages["demand_open"] = _stage(
                "demand_open", "failed", "stalled:stale_cycle", ref,
                weekday_cycles=stale_days, budget=SEARCH_BUDGET_CYCLES)
        else:
            stages["demand_open"] = _stage("demand_open", "pending" if opened else "failed",
                                           "demand_opened_this_cycle" if opened else "short_pool_without_open_demand", ref)
        stages["consultation"] = _consultation(
            episode, latest, _stage("candidate_visible", "pending", "not_reached", ref))
        stages["operator_decision"] = _operator(latest, stages["consultation"], fetch_decision)
        result = _finish(persona_id, latest, stages)
        pub = _dict(_dict(pool.get("act")).get("publication"))
        result["publication"] = {
            "status": pub.get("status"), "reason": pub.get("reason") or pub.get("consultation_reason"),
            "operator_decision_id": pub.get("operator_decision_id"), "decision_mode": pub.get("decision_mode"),
        }
        return result

    episode = pf["episode"]
    cycle_stale = pf["cycle_stale"]
    stale_days = pf["stale_days"]
    demand = pf["demand"]
    run = pf["run"]
    age = pf["age"]
    act_first_demands = pf["act_first_demands"]
    act_created_siblings = pf["act_created_siblings"]
    latest_open_demands = pf["latest_open_demands"]
    demand_runs = pf["demand_runs"]
    demand_searches = pf["demand_searches"]
    demand_ages = pf["demand_ages"]
    demand_search_stages = pf["demand_search_stages"]
    demand_bases = pf["demand_bases"]
    corrupt_trace = pf["corrupt_trace"]
    prior_open_demands = pf["prior_open_demands"]
    all_visible_refs = pf["all_visible_refs"]

    if act_first_demands:
        if cycle_stale:
            stages["demand_open"] = _stage(
                "demand_open", "failed", "stalled:stale_cycle", ref,
                demand_id=demand, weekday_cycles=stale_days, budget=SEARCH_BUDGET_CYCLES)
        else:
            stages["demand_open"] = _stage(
                "demand_open", "pending", "demand_opened_this_cycle", ref, demand_id=demand)
    else:
        stages["demand_open"] = _stage("demand_open", "passed", "demand_open", ref, demand_id=demand,
                                       age_weekday_cycles=age, since=str(run[0]["day"]))

    count = _orient(latest).get("candidate_count")
    registration = demand_bases[demand]
    need_detail = pf["need_detail"] and (prefetched_detail is not None or fetch_detail is not None)
    merged_search = _merge_search_stages(demand, latest_open_demands, demand_search_stages)
    demand_base_stages: Dict[str, Dict[str, Any]] = demand_bases
    demand_reg_stages: Dict[str, Dict[str, Any]] = demand_bases
    demand_summaries: Dict[str, Dict[str, Any]] = {}
    ordered_demands: List[str] = latest_open_demands
    if corrupt_trace is not None:
        registration = corrupt_trace
    elif need_detail:
        if prefetched_detail is not None:
            status, open_demands, snapshot_at = prefetched_detail
        else:
            assert fetch_detail is not None
            try:
                raw_detail: Any = fetch_detail(persona_id)
            except ReadFailed as exc:
                raw_detail = exc
            status, open_demands, snapshot_at = _parse_open_demands(
                raw_detail, tenant_id=latest.get("tenant_id"), persona_id=persona_id, latest=latest, now=now)
        if status != "ok":
            keep = {k: registration["values"][k] for k in ("demand_id", "attempts", "action")
                    if k in registration["values"]}
            registration = _stage("registered", "failed", status, f"persona-detail:{persona_id}", **keep)
        else:
            (
                registration, merged_search, demand_base_stages,
                demand_reg_stages, demand_summaries, ordered_demands,
            ) = _apply_owner_evidence(
                open_demands, latest_open_demands, demand=demand, demand_bases=demand_bases,
                demand_searches=demand_searches, demand_ages=demand_ages,
                demand_search_stages=demand_search_stages,
                all_visible_refs=all_visible_refs, tenant_id=latest["tenant_id"],
                persona_id=persona_id, latest=latest, now=now, snapshot_at=snapshot_at,
                cycle_stale=cycle_stale, stale_days=stale_days,
                prior_open_demands=prior_open_demands,
                act_first_demands=act_first_demands,
                act_created_siblings=act_created_siblings,
                prefetched_deduped=prefetched_deduped,
            )
    else:
        registration = _merge_base_demands(demand, latest_open_demands, demand_bases, all_visible_refs)
    stages["search_attempted"] = merged_search
    if cycle_stale and stages["search_attempted"]["status"] != "failed" and registration["status"] == "pending":
        stale_values = {k: v for k, v in registration["values"].items()
                        if k not in ("weekday_cycles", "budget")}
        registration = _stage(
            "registered", "failed", "stalled:stale_cycle", registration["evidence_ref"],
            weekday_cycles=stale_days, budget=SEARCH_BUDGET_CYCLES, **stale_values,
        )
    stages["registered"] = registration
    identity_corrupt = (
        corrupt_trace is not None
        or registration["reason"] in _IDENTITY_CORRUPT_REASONS
    )
    visible = [] if identity_corrupt else registration["values"].get("visible_refs", [])
    if identity_corrupt:
        stages["candidate_visible"] = _stage("candidate_visible", "pending", "not_reached", ref)
    elif type(count) is not int or count < len(visible):
        stages["candidate_visible"] = _stage("candidate_visible", "failed", "unreadable:candidate_count", ref)
    elif visible:
        unseen_approved = [
            sid for sid in ordered_demands
            if not identity_corrupt
            and isinstance(demand_base_stages.get(sid), Mapping)
            and not demand_base_stages[sid]["values"].get("visible_refs")
            and (
                demand_base_stages[sid]["status"] == "passed"
                or any(isinstance(r, dict) and r.get("status") == "approved"
                       for r in _list(demand_base_stages[sid]["values"].get("attempts")))
            )
        ]
        if unseen_approved:
            vis_by_demand = {
                sid: _candidate_visible_for_demand(
                    sid, count=count, ref=ref,
                    d_run=demand_runs.get(sid, [latest]),
                    d_searches=demand_searches.get(sid, []),
                    base_stage=demand_base_stages.get(sid),
                    reg_stage=demand_reg_stages.get(sid),
                    d_summary=demand_summaries.get(sid),
                    corrupt_trace=False,
                )
                for sid in unseen_approved
            }
            merged_vis = _merge_candidate_visible(unseen_approved[0], unseen_approved, vis_by_demand)
            stages["candidate_visible"] = _stage(
                "candidate_visible", merged_vis["status"], merged_vis["reason"],
                merged_vis["evidence_ref"],
                **{**merged_vis["values"], "visible_refs": visible},
            )
        else:
            stages["candidate_visible"] = _stage("candidate_visible", "passed", "candidate_visible", ref,
                                                 candidate_count=count, visible_refs=visible)
    else:
        vis_by_demand = {
            sid: _candidate_visible_for_demand(
                sid, count=count, ref=ref,
                d_run=demand_runs.get(sid, [latest]),
                d_searches=demand_searches.get(sid, []),
                base_stage=demand_base_stages.get(sid),
                reg_stage=demand_reg_stages.get(sid),
                d_summary=demand_summaries.get(sid),
                corrupt_trace=identity_corrupt,
            )
            for sid in ordered_demands
        }
        stages["candidate_visible"] = _merge_candidate_visible(demand, ordered_demands, vis_by_demand)

    if not identity_corrupt:
        stages["consultation"] = _consultation(episode, latest, stages["candidate_visible"])
        stages["operator_decision"] = _operator(latest, stages["consultation"], fetch_decision)
        stages["admitted"] = _admitted(episode, stages["candidate_visible"], stages["operator_decision"], ref)
        member = stages["admitted"]["values"].get("candidate_ref")
        stages["published"] = _published(persona_id, member, history, stages["admitted"])
        stages["running"] = _running(member, bindings, stages["published"])
    if cycle_stale and not any(s["status"] == "failed" for s in stages.values()):
        first_pending = next((stages[n] for n in STAGES if n in stages and stages[n]["status"] == "pending"), None)
        if first_pending is not None:
            stale_values = {k: v for k, v in first_pending["values"].items()
                            if k not in ("weekday_cycles", "budget")}
            stages[first_pending["stage"]] = _stage(
                first_pending["stage"], "failed", "stalled:stale_cycle", first_pending["evidence_ref"],
                weekday_cycles=stale_days, budget=SEARCH_BUDGET_CYCLES, **stale_values,
            )
    result = _finish(persona_id, latest, stages)
    pub = _dict(_dict(pool.get("act")).get("publication"))
    result["publication"] = {"status": pub.get("status"), "reason": pub.get("reason") or pub.get("consultation_reason"),
                             "operator_decision_id": pub.get("operator_decision_id"), "decision_mode": pub.get("decision_mode")}
    return result


def _trace_has_cross_demand_conflict(cycles: List[Dict[str, Any]]) -> bool:
    """Return True if two distinct demands claim the same registration attempt or approval identity."""
    owners: Dict[tuple[str, str], str] = {}
    fields = ("attempt_id", "registry_id", "candidate_ref", "approval_decision_id", "baseline_ref")
    for cycle in cycles:
        trace = _orient(cycle).get("registration_trace")
        if not isinstance(trace, dict) or trace.get("error"):
            continue
        demands = trace.get("demands")
        if not isinstance(demands, dict):
            continue
        for did, rows in demands.items():
            if not isinstance(did, str) or not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                for field in fields:
                    val = row.get(field)
                    if not isinstance(val, str) or not val:
                        continue
                    key = (field, val)
                    prior = owners.get(key)
                    if prior is not None and prior != did:
                        return True
                    owners[key] = did
    return False


def _act_created_demand_ids(latest: Mapping[str, Any]) -> List[str]:
    """Return distinct valid demand IDs newly created by ``latest`` cycle's Act phase."""
    if _dict(latest["pool"].get("decide")).get("kind") != "open_demand":
        return []
    found: List[str] = []
    for receipt in _receipts(latest):
        if receipt.get("route") == "research:persona-demands" and receipt.get("created") is True:
            did = receipt.get("demand_id")
            if isinstance(did, str) and ID_RE.fullmatch(did) and did not in found:
                found.append(did)
    return found


def _registration_result(cycle, demand):
    """Validate the scoped Research projection before using any IDs in the report."""
    invalid = ("unreadable:registration_identity_mismatch", [])
    if "persona_id" in cycle["pool"] and cycle["pool"].get("persona_id") != cycle["persona_id"]:
        return invalid
    if "tenant_id" in cycle["pool"] and cycle["pool"].get("tenant_id") != cycle.get("tenant_id"):
        return invalid
    trace = _orient(cycle).get("registration_trace")
    if trace is None:
        return "legacy", []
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
    results = [_registration_result(c, demand) for c in run]
    mismatch = next((r[0] for r in results if r[0] == "unreadable:registration_identity_mismatch"), None)
    if mismatch:
        return _stage("registered", "failed", mismatch, ref, demand_id=demand, attempts=[])
    code, attempts = results[-1]
    if not searches and code in ("search_only", "legacy"):
        return _stage("registered", "pending", "not_reached", ref)
    evidence = {"demand_id": demand, "attempts": attempts}
    if code.startswith("unreadable:"):
        return _stage("registered", "failed", code, ref, **evidence)
    if code == "approved":
        visible = [r["candidate_ref"] for r in attempts if r["status"] == "approved" and r["candidate_ref"]]
        if any(r["status"] == "missing_readback" for r in attempts):
            over = _stalled(age, SAME_OUTCOME_BUDGET_CYCLES)
            return _stage("registered", "failed" if over else "pending",
                          "unreadable:registration_readback", ref,
                          visible_refs=visible, weekday_cycles=age,
                          budget=SAME_OUTCOME_BUDGET_CYCLES, **evidence)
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
                        now: Optional[datetime]) -> tuple[str, Optional[Dict[str, Dict[str, Any]]], Optional[datetime]]:
    """Validate viewer-authenticated persona detail envelope and open_demands owner scope."""
    now = _utc(now) if now is not None else None
    if isinstance(detail, ReadFailed):
        return f"unreadable:persona_detail:{detail}", None, None
    if not isinstance(detail, dict):
        return "unreadable:persona_detail_payload_invalid", None, None
    problem = _surface_problem(detail, "open_demands")
    if problem:
        return f"unreadable:{problem}", None, None
    meta = _dict(detail.get("meta"))
    surface = _dict(_dict(meta.get("surfaces")).get("open_demands"))
    if surface.get("source") != "research_owner":
        return "unreadable:open_demands_source_unverified", None, None
    snapshot_raw = surface.get("snapshot_at") or meta.get("snapshot_at")
    if not snapshot_raw:
        return "unreadable:open_demands_snapshot_missing", None, None
    snapshot_at = _parse_utc_time(snapshot_raw)
    if snapshot_at is None:
        return "unreadable:open_demands_snapshot_invalid", None, None
    if now is not None:
        if snapshot_at > now + CLOCK_SKEW:
            return "unreadable:open_demands_snapshot_future", None, None
        if (now - snapshot_at) > SNAPSHOT_MAX_AGE:
            return "unreadable:open_demands_snapshot_stale", None, None
    if snapshot_at < _utc(latest["at"]) - CLOCK_SKEW:
        return "unreadable:open_demands_snapshot_stale", None, None
    data = detail.get("data")
    if not isinstance(data, dict) or not isinstance(tenant_id, str) or not tenant_id:
        return "unreadable:open_demands_identity_mismatch", None, None
    pid_values = [data.get(k) for k in ("id", "persona_id") if data.get(k) is not None]
    if not pid_values or any(v != persona_id for v in pid_values):
        return "unreadable:open_demands_identity_mismatch", None, None
    tid_values = [data.get(k) for k in ("tenantId", "tenant_id") if data.get(k) is not None]
    if any(v != tenant_id for v in tid_values):
        return "unreadable:open_demands_identity_mismatch", None, None
    rows = _dict(data.get("strategyPool")).get("openDemands")
    if not isinstance(rows, list):
        return "unreadable:open_demands_payload_invalid", None, None
    parsed: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            return "unreadable:open_demands_payload_invalid", None, None
        did = row.get("demand_id")
        if not isinstance(did, str) or not ID_RE.fullmatch(did) or did in parsed:
            return "unreadable:open_demands_scope_mismatch", None, None
        if (row.get("tenant_id") != tenant_id or row.get("persona_id") != persona_id
                or row.get("status") != "open"):
            return "unreadable:open_demands_scope_mismatch", None, None
        if _parse_utc_time(row.get("created_at")) is None or _parse_utc_time(row.get("expires_at")) is None:
            return "unreadable:open_demand_dates_invalid", None, None
        parsed[did] = row
    return "ok", parsed, snapshot_at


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


def _artifact_ref_matches_run_id(artifact_ref: Any, run_id: str) -> bool:
    valid_uris = (f"vectorbt://backtest-runs/{run_id}", f"backtest://{run_id}")
    if isinstance(artifact_ref, str):
        return artifact_ref in valid_uris
    if isinstance(artifact_ref, dict) and artifact_ref:
        if "run_id" not in artifact_ref and "uri" not in artifact_ref:
            return False
        if "artifact_type" in artifact_ref and artifact_ref.get("artifact_type") != "backtest_run":
            return False
        if "run_id" in artifact_ref and artifact_ref.get("run_id") != run_id:
            return False
        if "uri" in artifact_ref and artifact_ref.get("uri") not in valid_uris:
            return False
        return True
    return False


def _index_gate_results(results: Any) -> tuple[bool, Dict[str, Dict[str, Any]]]:
    """Validate and index gate results by unique criterion_id, independent of order."""
    if not isinstance(results, list) or not results:
        return False, {}
    indexed: Dict[str, Dict[str, Any]] = {}
    for row in results:
        if not isinstance(row, dict):
            return False, {}
        cid = row.get("criterion_id")
        passed = row.get("passed")
        if not isinstance(cid, str) or not cid.strip() or not isinstance(passed, bool):
            return False, {}
        key = cid.strip()
        if key in indexed:
            return False, {}
        indexed[key] = row
    return True, indexed


def _admitted_gate_results_valid(att: Mapping[str, Any], gate: Mapping[str, Any]) -> bool:
    """Validate that an admitted attempt's gate results contain no duplicate, conflicting, or failing required rows."""
    ok, indexed = _index_gate_results(gate.get("results"))
    if not ok:
        return False
    for cid, row in indexed.items():
        # A receipt cannot downgrade a criterion required by the replication gate.
        is_optional = cid not in REQUIRED_GATE_CRITERIA and (
            (cid in OPTIONAL_GATE_CRITERIA and row.get("required") is not True)
            or row.get("required") is False
        )
        if not is_optional and row["passed"] is not True:
            return False
    rbv = indexed.get("real_backtest_validation")
    raw_details: Any = None
    attempt_family = str(att.get("family_id") or "").strip()
    run_id_clean = ""
    if rbv is not None:
        raw_details = rbv.get("details")
        if "details" in rbv and raw_details is not None:
            if not isinstance(raw_details, dict):
                return False
            if "status" in raw_details and raw_details.get("status") not in (None, "passed"):
                return False
            if "failed_checks" in raw_details and raw_details.get("failed_checks") is not None:
                fc = raw_details.get("failed_checks")
                if not isinstance(fc, list) or len(fc) > 0:
                    return False
            if "checks" in raw_details and raw_details.get("checks") is not None:
                checks = raw_details.get("checks")
                if not isinstance(checks, dict) or not all(v is True for v in checks.values()):
                    return False
            sc = raw_details.get("screen_contribution")
            if isinstance(sc, dict) and sc.get("status") == "screen_dropped":
                return False
            if (attempt_family and "family_id" in raw_details
                    and raw_details.get("family_id") is not None
                    and raw_details.get("family_id") != attempt_family):
                return False
            if "backtest_run_id" in raw_details and raw_details.get("backtest_run_id") is not None:
                rid = raw_details.get("backtest_run_id")
                if not isinstance(rid, str) or not rid.strip():
                    return False
                run_id_clean = rid.strip()
            if (run_id_clean and "artifact_ref" in raw_details
                    and raw_details.get("artifact_ref") is not None
                    and not _artifact_ref_matches_run_id(raw_details["artifact_ref"], run_id_clean)):
                return False
    gmeta = gate.get("metadata")
    if isinstance(gmeta, dict):
        if gmeta.get("mechanism_status") == "mechanism_contradicted":
            return False
        if "backtest_summary" in gmeta and gmeta.get("backtest_summary") is not None:
            bt_summary = gmeta.get("backtest_summary")
            if not isinstance(bt_summary, dict):
                return False
            if "status" in bt_summary and bt_summary.get("status") not in (None, "passed"):
                return False
            if "failed_checks" in bt_summary and bt_summary.get("failed_checks") is not None:
                bs_fc = bt_summary.get("failed_checks")
                if not isinstance(bs_fc, list) or len(bs_fc) > 0:
                    return False
            if "checks" in bt_summary and bt_summary.get("checks") is not None:
                bs_checks = bt_summary.get("checks")
                if not isinstance(bs_checks, dict) or not all(v is True for v in bs_checks.values()):
                    return False
            if (isinstance(raw_details, dict)
                    and "checks" in raw_details and raw_details.get("checks") is not None
                    and "checks" in bt_summary and bt_summary.get("checks") is not None
                    and bt_summary["checks"] != raw_details["checks"]):
                return False
            if (attempt_family and "family_id" in bt_summary
                    and bt_summary.get("family_id") is not None
                    and bt_summary.get("family_id") != attempt_family):
                return False
            if (isinstance(raw_details, dict)
                    and "backtest_run_id" in raw_details and "backtest_run_id" in bt_summary
                    and bt_summary.get("backtest_run_id") != raw_details.get("backtest_run_id")):
                return False
            bs_rid = bt_summary.get("backtest_run_id")
            eff_run_id = run_id_clean or (bs_rid.strip() if isinstance(bs_rid, str) else "")
            if (eff_run_id and "artifact_ref" in bt_summary
                    and bt_summary.get("artifact_ref") is not None):
                if not _artifact_ref_matches_run_id(bt_summary["artifact_ref"], eff_run_id):
                    return False
                if (isinstance(raw_details, dict) and raw_details.get("artifact_ref") is not None
                        and bt_summary["artifact_ref"] != raw_details["artifact_ref"]):
                    return False
            bs_sc = bt_summary.get("screen_contribution")
            if isinstance(bs_sc, dict) and bs_sc.get("status") == "screen_dropped":
                return False
    return True


def _normalize_attempt_date(
    attempt: Mapping[str, Any], *, created_at: datetime, ref_day: date,
    now: Optional[datetime], snapshot_at: Optional[datetime],
) -> Dict[str, Any]:
    """Parse and validate attempt_day and gate.timestamp in UTC with conservative claim-date fallback."""
    raw_gate = attempt.get("gate")
    has_attempt_day = "attempt_day" in attempt and attempt["attempt_day"] is not None
    attempt_day = _parse_day(attempt["attempt_day"]) if has_attempt_day else None
    has_gate_ts = isinstance(raw_gate, dict) and "timestamp" in raw_gate and raw_gate["timestamp"] is not None
    gate_ts = _parse_utc_time(raw_gate["timestamp"]) if has_gate_ts else None

    def _day_in_window(d: date) -> bool:
        if d < created_at.date() or d > ref_day:
            return False
        if now is not None and d > now.date():
            return False
        if snapshot_at is not None and d > (snapshot_at + CLOCK_SKEW).date():
            return False
        return True

    def _ts_in_window(ts: datetime) -> bool:
        if ts < created_at - CLOCK_SKEW or ts.date() < created_at.date() or ts.date() > ref_day:
            return False
        if now is not None and (ts.date() > now.date() or ts > now + CLOCK_SKEW):
            return False
        if snapshot_at is not None and ts > snapshot_at + CLOCK_SKEW:
            return False
        return True

    fresh_dates_ok = False
    eval_day: Optional[date] = None
    used_legacy_date = False
    if gate_ts is not None and _ts_in_window(gate_ts):
        if has_attempt_day:
            if (attempt_day is not None and 0 <= (gate_ts.date() - attempt_day).days <= 1
                    and _day_in_window(attempt_day)):
                eval_day = min(attempt_day, gate_ts.date())
                if _day_in_window(eval_day):
                    fresh_dates_ok = True
        else:
            eval_day = gate_ts.date()
            used_legacy_date = True
            if _day_in_window(eval_day):
                fresh_dates_ok = True

    claim_dates_consistent = (
        (not has_attempt_day or (attempt_day is not None and _day_in_window(attempt_day)))
        and (not has_gate_ts or (gate_ts is not None and _ts_in_window(gate_ts)))
        and (attempt_day is None or gate_ts is None or 0 <= (gate_ts.date() - attempt_day).days <= 1)
    )
    if claim_dates_consistent and (attempt_day is not None or gate_ts is not None):
        candidates = [d for d in (attempt_day, gate_ts.date() if gate_ts is not None else None) if d is not None]
        conservative_claim_day = min(candidates)
    elif (attempt_day is not None and _day_in_window(attempt_day)
          and gate_ts is not None and _ts_in_window(gate_ts)):
        conservative_claim_day = min(attempt_day, gate_ts.date())
    else:
        conservative_claim_day = created_at.date()

    return {
        "attempt_day": attempt_day,
        "gate_ts": gate_ts,
        "has_attempt_day": has_attempt_day,
        "has_gate_ts": has_gate_ts,
        "fresh_dates_ok": fresh_dates_ok,
        "eval_day": eval_day,
        "used_legacy_date": used_legacy_date,
        "claim_dates_consistent": claim_dates_consistent,
        "claim_date_invalid": not claim_dates_consistent,
        "conservative_claim_day": conservative_claim_day,
    }


def _rbv_backtest_run_id(gate: Mapping[str, Any]) -> Optional[str]:
    ok, indexed = _index_gate_results(gate.get("results"))
    if not ok:
        return None
    rbv = indexed.get("real_backtest_validation")
    run_id = _dict(rbv.get("details")).get("backtest_run_id") if isinstance(rbv, dict) else None
    return run_id.strip() if isinstance(run_id, str) and run_id.strip() else None


def _finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def _valid_screen_dropped(details: Mapping[str, Any], bt_summary: Mapping[str, Any], run_id: str) -> bool:
    """Validate substantiated numerical screen_dropped evidence per gate.py:1352-1427,1717."""
    if "status" in bt_summary and bt_summary.get("status") != "screen_dropped":
        return False
    sc = details.get("screen_contribution")
    if not isinstance(sc, dict):
        return False
    if "screen_contribution" in bt_summary:
        bs_sc = bt_summary.get("screen_contribution")
        if not isinstance(bs_sc, dict) or bs_sc != sc:
            return False
    if sc.get("status") != "screen_dropped":
        return False
    if sc.get("screened_backtest_run_id") != run_id:
        return False
    ctrl_id = sc.get("control_backtest_run_id")
    if not isinstance(ctrl_id, str) or not ctrl_id.strip() or ctrl_id.strip() == run_id:
        return False
    if "boundary_symbols" in sc:
        symbols = sc.get("boundary_symbols")
        if not isinstance(symbols, list) or not symbols or not all(isinstance(s, str) and s.strip() for s in symbols):
            return False
    if "re_registration" in sc:
        re_reg = sc.get("re_registration")
        if not isinstance(re_reg, dict) or re_reg.get("screen_dropped") is not True:
            return False
        if "backtest_run_id" in re_reg and re_reg.get("backtest_run_id") != ctrl_id:
            return False
    improvement = _finite_number(sc.get("oos_improvement"))
    if improvement is None:
        return False
    metric = sc.get("comparison_metric")
    if metric == "oos_sharpe":
        screened_v = _finite_number(sc.get("screened_oos_sharpe"))
        control_v = _finite_number(sc.get("control_oos_sharpe"))
        required = _finite_number(sc.get("required_sharpe_improvement"))
        if screened_v is None or control_v is None or required is None:
            return False
        if abs((screened_v - control_v) - improvement) > 1e-6:
            return False
        if "oos_sharpe_improvement" in sc:
            sh_imp = _finite_number(sc.get("oos_sharpe_improvement"))
            if sh_imp is None or abs(sh_imp - improvement) > 1e-6:
                return False
        return improvement <= required + 1e-9
    if metric == "oos_total_return":
        screened_v = _finite_number(sc.get("screened_oos_total_return"))
        control_v = _finite_number(sc.get("control_oos_total_return"))
        if screened_v is None or control_v is None:
            return False
        if abs((screened_v - control_v) - improvement) > 1e-6:
            return False
        if "oos_sharpe_improvement" in sc and sc.get("oos_sharpe_improvement") is not None:
            return False
        return improvement <= 1e-9
    return False


def _classify_gate_rejection(attempt: Mapping[str, Any], gate: Mapping[str, Any]) -> tuple[str, bool, List[str]]:
    """Return ``(reason_code, is_numerical_backtest_rejection, failed_checks)``."""
    results = gate.get("results")
    if not isinstance(results, list) or not results:
        return "gate_results_missing", False, []
    ok, indexed = _index_gate_results(results)
    if not ok:
        return "real_backtest_validation:unverified", False, []
    rbv = indexed.get("real_backtest_validation")
    if attempt.get("status") == "rejected" and rbv is not None and rbv.get("passed") is False:
        details = _dict(rbv.get("details"))
        run_id = details.get("backtest_run_id")
        run_id_clean = run_id.strip() if isinstance(run_id, str) else ""
        has_run_id = bool(run_id_clean)
        attempt_family = str(attempt.get("family_id") or "").strip()
        raw_meta = gate.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        if meta.get("passed_all_required") is True:
            return "real_backtest_validation:unverified", False, []
        raw_bt_summary = meta.get("backtest_summary")
        if raw_bt_summary is not None and not isinstance(raw_bt_summary, dict):
            return "real_backtest_validation:unverified", False, []
        bt_summary = raw_bt_summary if isinstance(raw_bt_summary, dict) else {}
        if "backtest_run_id" in bt_summary and bt_summary.get("backtest_run_id") != run_id:
            return "real_backtest_validation:unverified", False, []
        if has_run_id:
            det_art_ref = details.get("artifact_ref") if "artifact_ref" in details else None
            if det_art_ref is not None and not _artifact_ref_matches_run_id(det_art_ref, run_id_clean):
                return "real_backtest_validation:unverified", False, []
            sum_art_ref = bt_summary.get("artifact_ref") if "artifact_ref" in bt_summary else None
            if sum_art_ref is not None:
                if not _artifact_ref_matches_run_id(sum_art_ref, run_id_clean):
                    return "real_backtest_validation:unverified", False, []
                if det_art_ref is not None and sum_art_ref != det_art_ref:
                    return "real_backtest_validation:unverified", False, []
        if "family_id" in details and details.get("family_id") != attempt_family:
            return "real_backtest_validation:unverified", False, []
        if "family_id" in bt_summary and bt_summary.get("family_id") != attempt_family:
            return "real_backtest_validation:unverified", False, []
        if details.get("status") == "passed" or bt_summary.get("status") == "passed":
            return "real_backtest_validation:unverified", False, []
        if ("status" in bt_summary and details.get("status") is not None
                and bt_summary.get("status") != details.get("status")):
            return "real_backtest_validation:unverified", False, []
        if ("reason" in bt_summary and "reason" in details
                and bt_summary.get("reason") != details.get("reason")):
            return "real_backtest_validation:unverified", False, []
        if details.get("status") == "screen_dropped":
            if has_run_id and _valid_screen_dropped(details, bt_summary, run_id_clean):
                return "real_backtest_validation:screen_dropped", True, ["screen_dropped"]
            return "real_backtest_validation:unverified", False, []
        raw_failed = details.get("failed_checks")
        all_failed = (
            [c.strip() for c in raw_failed if isinstance(c, str) and c.strip()]
            if isinstance(raw_failed, list) else []
        )
        checks = details.get("checks")
        checks_ok = (
            isinstance(raw_failed, list)
            and bool(all_failed)
            and len(all_failed) == len(raw_failed)
            and len(set(all_failed)) == len(all_failed)
            and isinstance(checks, dict)
            and bool(checks)
            and all(isinstance(k, str) and k in NUMERICAL_BACKTEST_CHECKS and isinstance(v, bool)
                    for k, v in checks.items())
            and set(all_failed) == {k for k, v in checks.items() if v is False}
        )
        if details.get("status") in (None, "failed") and has_run_id and checks_ok:
            if "status" in bt_summary and bt_summary.get("status") not in (None, "failed"):
                return "real_backtest_validation:unverified", False, []
            if "checks" in bt_summary:
                bs_checks = bt_summary.get("checks")
                if (not isinstance(bs_checks, dict) or not bs_checks
                        or not all(isinstance(v, bool) for v in bs_checks.values())
                        or bs_checks != checks):
                    return "real_backtest_validation:unverified", False, []
            if "failed_checks" in bt_summary:
                bs_failed = bt_summary.get("failed_checks")
                bs_all_failed = (
                    [c.strip() for c in bs_failed if isinstance(c, str) and c.strip()]
                    if isinstance(bs_failed, list) else None
                )
                if bs_all_failed is None or len(bs_all_failed) != len(bs_failed) or bs_all_failed != all_failed:
                    return "real_backtest_validation:unverified", False, []
            return "real_backtest_validation", True, all_failed[:6]
        if details.get("reason"):
            return f"real_backtest_validation:{_head(details.get('reason'))}", False, []
        if details.get("status") and details.get("status") != "failed":
            return f"real_backtest_validation:{_head(details.get('status'))}", False, []
        return "real_backtest_validation:unverified", False, []
    if attempt.get("status") == "insufficient_history" or gate.get("replication_status") == "insufficient_history":
        return "insufficient_history", False, []
    for cid in sorted(indexed):
        if indexed[cid]["passed"] is False:
            return _head(cid), False, []
    return _head(attempt.get("status") or gate.get("summary") or "gate_rejected"), False, []


def _top_reason(counts: Mapping[str, int]) -> str:
    if not counts:
        return "unspecified"
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _reused_gate_consistent(attempt: Mapping[str, Any], source: Mapping[str, Any]) -> bool:
    """A compact reuse normally omits the gate. Any supplied gate must describe the source rejection."""
    gate = attempt.get("gate")
    if gate is None:
        return True
    if not isinstance(gate, dict):
        return False
    status = attempt["status"]
    expected = _EXPECTED_REPLICATION_STATUS[status]
    if (gate.get("gate_run_id") != source["gate_run_id"]
            or gate.get("candidate_id", source["attempt_id"]) != source["attempt_id"]
            or gate.get("admission_status", status) != status
            or gate.get("replication_status", expected) != expected
            or gate.get("passed", False) is not False
            or gate.get("paper_only", True) is not True):
        return False
    meta = gate.get("metadata", {})
    if (not isinstance(meta, dict) or meta.get("paper_only", True) is not True
            or meta.get("passed_all_required", False) is not False
            or meta.get("candidate_id", source["attempt_id"]) != source["attempt_id"]
            or meta.get("family_id", attempt["family_id"]) != attempt["family_id"]
            or any(meta.get(k, source["demand_id"]) != source["demand_id"]
                   for k in ("source_task_id", "demand_ref"))):
        return False
    if "results" in gate:
        ok, results = _index_gate_results(gate["results"])
        if not ok or all(row["passed"] for row in results.values()):
            return False
    return True


def _extract_demand_attempts(row: Mapping[str, Any], *, tenant_id: str, persona_id: str,
                             latest_day: date, ref_day: date,
                             now: Optional[datetime],
                             snapshot_at: Optional[datetime]) -> tuple[Optional[str], Dict[str, Any]]:
    """Validate and extract scoped attempt receipts for one open demand without cross-scope leaks."""
    did = row["demand_id"]
    created_at = _parse_utc_time(row["created_at"])
    assert created_at is not None
    ts = _dict(row.get("discovery")).get("template_search")
    if ts is not None and not isinstance(ts, dict):
        return "unreadable:open_demands_payload_invalid", {}
    ts_dict = ts if isinstance(ts, dict) else {}
    ts_paper_only_invalid = "paper_only" in ts_dict and ts_dict.get("paper_only") is not True
    attempts_raw = ts_dict.get("attempts")
    if attempts_raw is not None and not isinstance(attempts_raw, dict):
        return "unreadable:open_demands_payload_invalid", {}
    attempts = attempts_raw if isinstance(attempts_raw, dict) else {}

    # Fail closed before processing any attempt if cross-scope data appears anywhere in attempts.
    for attempt in attempts.values():
        if not isinstance(attempt, dict):
            continue
        if attempt.get("tenant_id") not in (None, tenant_id) or attempt.get("persona_id") not in (None, persona_id):
            return "unreadable:open_demands_attempt_scope_mismatch", {}
        gate_obj = attempt.get("gate")
        gmeta = gate_obj.get("metadata") if isinstance(gate_obj, dict) else None
        if isinstance(gmeta, dict):
            if gmeta.get("tenant_id") not in (None, tenant_id) or gmeta.get("persona_id") not in (None, persona_id):
                return "unreadable:open_demands_attempt_scope_mismatch", {}
        reg_obj = attempt.get("registration")
        if isinstance(reg_obj, dict):
            if reg_obj.get("tenant_id") not in (None, tenant_id) or reg_obj.get("persona_id") not in (None, persona_id):
                return "unreadable:open_demands_attempt_scope_mismatch", {}
        art_obj = attempt.get("artifact")
        if isinstance(art_obj, dict):
            if art_obj.get("tenant_id") not in (None, tenant_id) or art_obj.get("persona_id") not in (None, persona_id):
                return "unreadable:open_demands_attempt_scope_mismatch", {}

    # Fail closed on contradictory rejection/registration or conflicting admitted registration metadata
    # (services/persona/pool_autonomy_cycle.py:268-280).
    for aid, attempt in attempts.items():
        if not isinstance(attempt, dict):
            continue
        reg_obj = attempt.get("registration")
        if reg_obj is not None and not isinstance(reg_obj, dict):
            return "unreadable:registration_identity_mismatch", {}
        if attempt.get("status") != "admitted":
            if (attempt.get("registration") or attempt.get("registration_error")
                    or attempt.get("registry_id") or attempt.get("baseline_ref")):
                return "unreadable:registration_identity_mismatch", {}
        else:
            if "reused_from" in attempt:
                return "unreadable:registration_identity_mismatch", {}
            if "demand_ref" in attempt and attempt.get("demand_ref") != did:
                return "unreadable:registration_identity_mismatch", {}
            if "paper_only" in attempt and attempt.get("paper_only") is not True:
                return "unreadable:registration_identity_mismatch", {}
            if isinstance(reg_obj, dict):
                if reg_obj.get("status") != "approved":
                    return "unreadable:registration_identity_mismatch", {}
                if attempt.get("registration_error"):
                    return "unreadable:registration_identity_mismatch", {}
                if "demand_ref" in reg_obj and reg_obj.get("demand_ref") != did:
                    return "unreadable:registration_identity_mismatch", {}
                if "paper_only" in reg_obj and reg_obj.get("paper_only") is not True:
                    return "unreadable:registration_identity_mismatch", {}
                if "registry_id" in reg_obj and reg_obj.get("registry_id") != aid:
                    return "unreadable:registration_identity_mismatch", {}
                if "source_strategy_spec_id" in reg_obj and reg_obj.get("source_strategy_spec_id") != aid:
                    return "unreadable:registration_identity_mismatch", {}
                if ("approval_decision_id" in reg_obj and "baseline_ref" in reg_obj
                        and reg_obj.get("approval_decision_id") != reg_obj.get("baseline_ref")):
                    return "unreadable:registration_identity_mismatch", {}
                if ("registry_id" in attempt and attempt.get("registry_id") is not None
                        and attempt.get("registry_id") != aid):
                    return "unreadable:registration_identity_mismatch", {}
                if ("baseline_ref" in attempt and attempt.get("baseline_ref") is not None
                        and "approval_decision_id" in reg_obj
                        and attempt.get("baseline_ref") != reg_obj.get("approval_decision_id")):
                    return "unreadable:registration_identity_mismatch", {}

    reused_total = 0
    reused_latest = 0
    verified_reused_total = 0
    unverified_attempts = 0
    verified_fresh: List[tuple[date, datetime, str, Dict[str, Any], Dict[str, Any], bool]] = []
    owner_admitted_claims: List[tuple[date, str, Dict[str, Any], bool]] = []

    for aid, attempt in attempts.items():
        if not isinstance(attempt, dict):
            unverified_attempts += 1
            continue
        if attempt.get("status") == "admitted":
            date_info = _normalize_attempt_date(
                attempt, created_at=created_at, ref_day=ref_day, now=now, snapshot_at=snapshot_at,
            )
            owner_admitted_claims.append(
                (date_info["conservative_claim_day"], str(aid), attempt, date_info["claim_date_invalid"])
            )
        if "reused_from" in attempt:
            reused_total += 1
            dates = _normalize_attempt_date(
                attempt, created_at=created_at, ref_day=ref_day, now=now, snapshot_at=snapshot_at,
            )
            rday = dates["attempt_day"]
            if rday == latest_day:
                reused_latest += 1
            rf = attempt.get("reused_from")
            rf_demand_id = rf.get("demand_id") if isinstance(rf, dict) else None
            rf_attempt_id = rf.get("attempt_id") if isinstance(rf, dict) else None
            rf_gate_run_id = rf.get("gate_run_id") if isinstance(rf, dict) else None
            rf_ok = (
                isinstance(rf, dict)
                and isinstance(rf_demand_id, str) and bool(ID_RE.fullmatch(rf_demand_id)) and rf_demand_id != did
                and isinstance(rf_attempt_id, str) and bool(ID_RE.fullmatch(rf_attempt_id))
                and rf_attempt_id != aid and rf_attempt_id not in attempts
                and isinstance(rf_gate_run_id, str) and bool(rf_gate_run_id.strip())
            )
            reused_status = attempt.get("status")
            template_id = attempt.get("template_id")
            family_id = attempt.get("family_id")
            dataset_id = attempt.get("dataset_id")
            reused_meta_ok = (
                isinstance(reused_status, str) and reused_status in _VALID_REUSED_ATTEMPT_STATUSES
                and isinstance(template_id, str) and bool(template_id.strip())
                and isinstance(family_id, str) and bool(family_id.strip())
                and isinstance(dataset_id, str) and bool(dataset_id.strip())
                and ("artifact" not in attempt or attempt.get("artifact") is None)
            )
            if (not ts_paper_only_invalid
                    and isinstance(aid, str) and ID_RE.fullmatch(aid)
                    and attempt.get("tenant_id") == tenant_id
                    and attempt.get("persona_id") == persona_id
                    and attempt.get("demand_ref") == did
                    and attempt.get("paper_only", True) is True
                    and rf_ok
                    and reused_meta_ok
                    and _reused_gate_consistent(attempt, rf)
                    and rday is not None
                    and dates["claim_dates_consistent"]):
                verified_reused_total += 1
            else:
                unverified_attempts += 1
            continue
        if ts_paper_only_invalid:
            unverified_attempts += 1
            continue
        if not isinstance(aid, str) or not ID_RE.fullmatch(aid):
            unverified_attempts += 1
            continue
        status = attempt.get("status")
        if not isinstance(status, str) or status not in _VALID_TERMINAL_ATTEMPT_STATUSES:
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
        results_ok, indexed_results = _index_gate_results(results)
        if (not isinstance(gate_run_id, str) or not gate_run_id.strip()
                or gate.get("candidate_id") != aid
                or gate.get("admission_status") != status
                or not results_ok):
            unverified_attempts += 1
            continue
        expected_rep = _EXPECTED_REPLICATION_STATUS[status]
        if "replication_status" in gate and gate.get("replication_status") != expected_rep:
            unverified_attempts += 1
            continue
        expected_passed = status == "admitted"
        if "passed" in gate and gate.get("passed") is not expected_passed:
            unverified_attempts += 1
            continue
        if "paper_only" in gate and gate.get("paper_only") is not True:
            unverified_attempts += 1
            continue
        raw_meta = gate.get("metadata")
        if raw_meta is not None:
            if not isinstance(raw_meta, dict):
                unverified_attempts += 1
                continue
            if "paper_only" in raw_meta and raw_meta.get("paper_only") is not True:
                unverified_attempts += 1
                continue
            if "passed_all_required" in raw_meta and raw_meta.get("passed_all_required") is not expected_passed:
                unverified_attempts += 1
                continue
            if "source_task_id" in raw_meta and raw_meta.get("source_task_id") != did:
                unverified_attempts += 1
                continue
            if "demand_ref" in raw_meta and raw_meta.get("demand_ref") != did:
                unverified_attempts += 1
                continue
            if "candidate_id" in raw_meta and raw_meta.get("candidate_id") != aid:
                unverified_attempts += 1
                continue
            if "family_id" in raw_meta and raw_meta.get("family_id") != family_id.strip():
                unverified_attempts += 1
                continue
        if status == "admitted" and not _admitted_gate_results_valid(attempt, gate):
            unverified_attempts += 1
            continue
        if status != "admitted" and all(row["passed"] for row in indexed_results.values()):
            unverified_attempts += 1
            continue
        if (status == "insufficient_history"
                and "real_backtest_validation" in indexed_results
                and indexed_results["real_backtest_validation"]["passed"] is True):
            unverified_attempts += 1
            continue
        date_info = _normalize_attempt_date(
            attempt, created_at=created_at, ref_day=ref_day, now=now, snapshot_at=snapshot_at,
        )
        if not date_info["fresh_dates_ok"]:
            unverified_attempts += 1
            continue
        eval_day = date_info["eval_day"]
        gate_ts = date_info["gate_ts"]
        assert eval_day is not None and gate_ts is not None
        verified_fresh.append((eval_day, gate_ts, aid, attempt, gate, date_info["used_legacy_date"]))

    return None, {
        "reused_total": reused_total,
        "reused_latest": reused_latest,
        "verified_reused_total": verified_reused_total,
        "unverified_attempts": unverified_attempts,
        "verified_fresh": verified_fresh,
        "owner_admitted_claims": owner_admitted_claims,
    }


def _deduplicate_owner_attempts(extracted_by_scope: Mapping[Any, Dict[str, Any]]) -> Dict[Any, Dict[str, Any]]:
    """Enforce distinct attempt_id, gate_run_id, and backtest_run_id across tenant scopes, order-independently."""
    resolved: Dict[Any, Dict[str, Any]] = {
        skey: {
            "accepted_admitted": [],
            "accepted_rejected": [],
            "owner_admitted_claims": list(data.get("owner_admitted_claims", [])),
            "duplicate_attempts": 0,
            "unverified_attempts": data["unverified_attempts"],
            "reused_total": data["reused_total"],
            "reused_latest": data["reused_latest"],
            "verified_reused_total": data.get("verified_reused_total", 0),
        }
        for skey, data in extracted_by_scope.items()
    }
    global_entries: List[tuple[date, datetime, Any, str, Dict[str, Any], Dict[str, Any], bool]] = []
    for skey, data in extracted_by_scope.items():
        for eval_day, gate_ts, aid, attempt, gate, used_legacy_date in data["verified_fresh"]:
            global_entries.append((eval_day, gate_ts, skey, aid, attempt, gate, used_legacy_date))
    global_entries.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    seen_templates: Dict[Any, set[str]] = {skey: set() for skey in extracted_by_scope}
    seen_attempt_ids: set[str] = set()
    seen_gate_runs: set[str] = set()
    seen_backtest_runs: set[str] = set()

    for eval_day, gate_ts, skey, aid, attempt, gate, used_legacy_date in global_entries:
        aid_clean = aid.strip()
        tid = attempt["template_id"].strip()
        gid = gate["gate_run_id"].strip()
        if tid in seen_templates[skey] or aid_clean in seen_attempt_ids or gid in seen_gate_runs:
            resolved[skey]["duplicate_attempts"] += 1
            continue
        bt_run_id = _rbv_backtest_run_id(gate)
        if attempt.get("status") == "admitted":
            if bt_run_id and bt_run_id in seen_backtest_runs:
                resolved[skey]["duplicate_attempts"] += 1
                continue
            seen_templates[skey].add(tid)
            seen_attempt_ids.add(aid_clean)
            seen_gate_runs.add(gid)
            if bt_run_id:
                seen_backtest_runs.add(bt_run_id)
            resolved[skey]["accepted_admitted"].append((eval_day, aid, attempt))
            continue
        reason_code, is_numerical, failed_checks = _classify_gate_rejection(attempt, gate)
        if reason_code in ("real_backtest_validation:unverified", "gate_results_missing"):
            resolved[skey]["unverified_attempts"] += 1
            continue
        if is_numerical and bt_run_id and bt_run_id in seen_backtest_runs:
            resolved[skey]["duplicate_attempts"] += 1
            continue
        seen_templates[skey].add(tid)
        seen_attempt_ids.add(aid_clean)
        seen_gate_runs.add(gid)
        if bt_run_id:
            seen_backtest_runs.add(bt_run_id)
        resolved[skey]["accepted_rejected"].append(
            (eval_day, gate_ts, aid, attempt, gate, used_legacy_date, reason_code, is_numerical, failed_checks)
        )
    return resolved


def _summarize_demand(row: Mapping[str, Any], *, tenant_id: str, persona_id: str,
                      latest_day: date, ref_day: date, ref_time: datetime,
                      now: Optional[datetime], primary: bool, base_span: int,
                      trace_approved: bool = False,
                      approved_trace_ids: Optional[set[str]] = None,
                      refused_trace_ids: Optional[set[str]] = None,
                      has_packet_search: bool = True,
                      packet_age: int = 0,
                      snapshot_at: Optional[datetime] = None,
                      resolved: Optional[Dict[str, Any]] = None) -> tuple[Optional[str], Dict[str, Any]]:
    """Summarize verified paper gate receipts for one open demand without copying foreign fields."""
    ref_time = _utc(ref_time)
    now = _utc(now) if now is not None else None
    snapshot_at = _utc(snapshot_at) if snapshot_at is not None else None
    did = row["demand_id"]
    created_at = _parse_utc_time(row["created_at"])
    expires_at = _parse_utc_time(row["expires_at"])
    assert created_at is not None and expires_at is not None
    is_expired = expires_at <= ref_time
    ts_raw = _dict(row.get("discovery")).get("template_search")
    ts_is_dict = isinstance(ts_raw, dict)
    ts = ts_raw if ts_is_dict else {}
    ts_paper_only_invalid = ts_is_dict and "paper_only" in ts and ts.get("paper_only") is not True
    run_at_dt = _parse_utc_time(ts.get("run_at")) if ts_is_dict else None
    run_at_valid = (
        run_at_dt is not None
        and run_at_dt >= created_at - CLOCK_SKEW
        and run_at_dt.date() >= created_at.date()
        and run_at_dt.date() <= ref_day
        and (now is None or (run_at_dt <= now + CLOCK_SKEW and run_at_dt.date() <= now.date()))
        and (snapshot_at is None or (run_at_dt <= snapshot_at + CLOCK_SKEW
                                     and run_at_dt.date() <= (snapshot_at + CLOCK_SKEW).date()))
    )
    excluded_by_reason = {
        str(k): v for k, v in _dict(ts.get("excluded_by_reason")).items()
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }
    if resolved is None:
        err, extracted = _extract_demand_attempts(
            row, tenant_id=tenant_id, persona_id=persona_id,
            latest_day=latest_day, ref_day=ref_day, now=now, snapshot_at=snapshot_at,
        )
        if err:
            return err, {}
        resolved = _deduplicate_owner_attempts({did: extracted})[did]

    reused_total = resolved["reused_total"]
    reused_latest = resolved["reused_latest"]
    unverified_attempts = resolved["unverified_attempts"]
    duplicate_attempts = resolved["duplicate_attempts"]
    fresh_total = 0
    fresh_latest = 0
    fresh_window = 0
    legacy_undated_attempt_day = 0
    non_numerical_total = 0
    admitted_unregistered = 0
    admitted_approved_missing_trace = False
    admitted_date_conflict = False
    first_admitted_day: Optional[date] = None
    registration_error: Optional[str] = None
    rejected_by_reason: Dict[str, int] = {}
    qualifying_days: List[date] = []
    non_numerical_days: List[date] = []
    last_qualifying_evidence: Optional[Dict[str, Any]] = None
    last_non_numerical_evidence: Optional[Dict[str, Any]] = None

    for claim_day, aid, attempt, claim_date_invalid in resolved.get("owner_admitted_claims", []):
        if _dict(attempt.get("registration")).get("status") == "approved":
            in_trace = (aid in approved_trace_ids) if approved_trace_ids is not None else trace_approved
            if not in_trace:
                admitted_approved_missing_trace = True
        else:
            # Legitimate traced refusal on an approved demand is already accounted for in trace.
            if trace_approved and refused_trace_ids and aid in refused_trace_ids:
                continue
            admitted_unregistered += 1
            if claim_date_invalid:
                admitted_date_conflict = True
            if first_admitted_day is None or claim_day < first_admitted_day:
                first_admitted_day = claim_day
            if attempt.get("registration_error"):
                registration_error = _head(attempt.get("registration_error"))

    for (attempt_day, _gate_ts, aid, attempt, gate, used_legacy_date,
         reason_code, is_numerical, failed_checks) in resolved["accepted_rejected"]:
        tid = attempt["template_id"].strip()
        gid = gate["gate_run_id"].strip()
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

    raw_reason = ts.get("reason")
    has_reason = isinstance(raw_reason, str) and bool(raw_reason.strip())
    has_excluded = any(v > 0 for v in excluded_by_reason.values())
    has_scoped_attempts = (
        fresh_total > 0
        or non_numerical_total > 0
        or resolved.get("verified_reused_total", 0) > 0
        or bool(resolved.get("accepted_admitted"))
    )
    has_valid_owner_search = (
        ts_is_dict
        and not ts_paper_only_invalid
        and (has_scoped_attempts or (run_at_valid and (has_reason or has_excluded)))
    )
    search_reason = _typed_search_reason(
        ts.get("reason"),
        has_search=(has_valid_owner_search or (has_packet_search and ts_is_dict)),
    )
    first_qualifying_day = min(qualifying_days) if qualifying_days else None
    last_qualifying_day = max(qualifying_days) if qualifying_days else None
    eval_outcome_span = weekday_cycles(first_qualifying_day, ref_day) if first_qualifying_day else None
    since_last_eval = weekday_cycles(last_qualifying_day, ref_day) if last_qualifying_day else None
    admit_span = weekday_cycles(first_admitted_day, ref_day) if first_admitted_day is not None else None
    demand_age = weekday_cycles(created_at.date(), ref_day)
    span_for_demand = max(base_span, demand_age)
    no_search_span = max(packet_age, demand_age)
    has_any_search = has_packet_search or has_valid_owner_search
    exhausted = (search_reason == "search_completed" and not admitted_unregistered and not trace_approved)

    if admitted_approved_missing_trace:
        state = "unreadable_readback"
    elif is_expired:
        state = "stalled_expired"
    elif admitted_unregistered > 0:
        assert admit_span is not None
        if _stalled(admit_span, SAME_OUTCOME_BUDGET_CYCLES):
            state = "stalled_admitted_unregistered"
        elif admitted_date_conflict:
            state = "unreadable_readback"
        else:
            state = "admitted_unregistered"
    elif trace_approved:
        state = "registered"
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
    elif not has_any_search:
        state = "stalled_no_search_attempt" if _stalled(no_search_span, SEARCH_BUDGET_CYCLES) else "no_search_attempt"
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
        "admitted_unregistered_span": admit_span,
        "has_valid_owner_search": has_valid_owner_search,
        "last_qualifying_evidence": last_qualifying_evidence,
        "last_evidence": last_qualifying_evidence or last_non_numerical_evidence,
        "span_weekday_cycles": span_for_demand,
        "no_search_weekday_cycles": no_search_span,
        "search_run_at": str(ts.get("run_at")) if ts.get("run_at") else None,
    }
    return None, summary


def _owner_state_verdict(summary: Mapping[str, Any]) -> tuple[str, str, int]:
    state = summary["state"]
    top = summary.get("top_rejection_reason") or "unspecified"
    span = summary["span_weekday_cycles"]
    if state == "registered":
        return "passed", "registration_approved", 0
    if state == "unreadable_readback":
        return "failed", "unreadable:registration_readback", span
    if state == "stalled_expired":
        return "failed", "stalled:demand_expired", span
    if state == "stalled_admitted_unregistered":
        return "failed", "stalled:admitted_without_registration", _int_value(summary.get("admitted_unregistered_span"), span)
    if state == "admitted_unregistered":
        return "pending", "admitted_without_registration", _int_value(summary.get("admitted_unregistered_span"), span)
    if state == "stalled_exhausted":
        return "failed", "stalled:template_search_exhausted", span
    if state == "stalled_no_new_evaluations":
        return "failed", "stalled:no_new_evaluations", summary["since_last_eval"]
    if state == "stalled_evaluation_rejected":
        return "failed", f"stalled:evaluation_rejected:{top}", summary["eval_outcome_span"]
    if state == "active_evaluation":
        return "pending", f"evaluation_rejected:{top}", summary["eval_outcome_span"]
    if state == "stalled_no_search_attempt":
        return "failed", "stalled:no_search_attempt", summary["no_search_weekday_cycles"]
    if state == "no_search_attempt":
        return "pending", "no_search_attempt_yet", summary["no_search_weekday_cycles"]
    if state == "stalled_search_unavailable":
        return "failed", f"stalled:{summary['search_reason']}", span
    if state == "search_unavailable":
        return "pending", summary["search_reason"], span
    if state == "stalled_gate_rejected":
        return "failed", f"stalled:gate_rejected:{top}", span
    if state == "gate_rejected":
        return "pending", f"gate_rejected:{top}", span
    if state == "stalled_search_only":
        return "failed", "stalled:search_only", span
    return "pending", "search_only", span


def _combine_demand_verdict(base_stage: Mapping[str, Any], summary: Dict[str, Any]) -> tuple[str, str, int]:
    b_status = base_stage["status"]
    b_reason = str(base_stage.get("reason") or "")
    b_code, _ = _base_reg_info(base_stage)
    b_span = base_stage["values"].get("weekday_cycles", summary["span_weekday_cycles"])
    if not isinstance(b_span, int) or isinstance(b_span, bool):
        b_span = summary["span_weekday_cycles"]
    if b_status == "failed" and b_reason.startswith("unreadable:"):
        if b_reason == "unreadable:registration_readback":
            summary["state"] = "unreadable_readback"
        return "failed", b_reason, b_span
    if summary["state"] == "unreadable_readback":
        return "failed", "unreadable:registration_readback", b_span
    if b_reason == "unreadable:registration_readback":
        rb_span = max(b_span, summary["demand_age_weekday_cycles"])
        if _stalled(rb_span, SAME_OUTCOME_BUDGET_CYCLES):
            summary["state"] = "unreadable_readback"
            return "failed", "unreadable:registration_readback", rb_span
    if summary["state"] in ("stalled_expired", "stalled_admitted_unregistered"):
        return _owner_state_verdict(summary)
    if b_code == "approved":
        if summary["state"] == "admitted_unregistered":
            return _owner_state_verdict(summary)
        return "passed", "registration_approved", 0
    if b_code == "search_only" or b_reason == "not_reached":
        return _owner_state_verdict(summary)
    if b_status == "failed":
        return "failed", b_reason, b_span
    if summary["state"].startswith("stalled_"):
        return _owner_state_verdict(summary)
    return "pending", b_reason, b_span


def _int_value(raw: Any, default: int = 0) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else default


def _candidate_visible_for_demand(
    sid: str, *, count: int, ref: str,
    d_run: List[Dict[str, Any]], d_searches: List[Dict[str, Any]],
    base_stage: Optional[Mapping[str, Any]],
    reg_stage: Optional[Mapping[str, Any]],
    d_summary: Optional[Mapping[str, Any]],
    corrupt_trace: bool,
) -> Dict[str, Any]:
    """Judge ``candidate_visible`` for one demand before any cross-demand presentation selection."""
    d_keys = [_head(e.get("reason")) for e in d_searches]
    d_search_span = _span([e["_cycle"] for e in d_searches], d_keys)
    summary_span = _int_value(d_summary.get("span_weekday_cycles") if isinstance(d_summary, Mapping) else None)
    is_approved = (
        not corrupt_trace
        and base_stage is not None
        and (
            base_stage["status"] == "passed"
            or any(isinstance(r, dict) and r.get("status") == "approved"
                   for r in _list(base_stage["values"].get("attempts")))
        )
    )
    if is_approved:
        approved_results = [_registration_result(c, sid)[0] for c in d_run]
        approved_span = _span(d_run, approved_results) if approved_results and approved_results[-1] == "approved" else 0
        span = max(d_search_span, approved_span, summary_span)
        over = _stalled(span, SAME_OUTCOME_BUDGET_CYCLES)
        return _stage("candidate_visible", "failed" if over else "pending",
                      "stalled:registered_not_visible" if over else "registered_not_visible", ref,
                      demand_id=sid, candidate_count=count, outcome=d_keys[-1] if d_keys else None,
                      weekday_cycles=span, budget=SAME_OUTCOME_BUDGET_CYCLES)
    if count:
        is_active = isinstance(d_summary, Mapping) and d_summary.get("state") == "active_evaluation"
        span = d_search_span if is_active else max(d_search_span, summary_span)
        over = _stalled(span, SAME_OUTCOME_BUDGET_CYCLES)
        return _stage("candidate_visible", "failed" if over else "pending",
                      "stalled:candidate_not_linked" if over else "candidate_not_linked", ref,
                      demand_id=sid, candidate_count=count, outcome=d_keys[-1] if d_keys else None,
                      weekday_cycles=span, budget=SAME_OUTCOME_BUDGET_CYCLES)
    if (reg_stage is not None and reg_stage["status"] == "pending"
            and str(reg_stage.get("reason") or "").startswith("evaluation_rejected:")):
        eval_span = _int_value(
            d_summary.get("eval_outcome_span") if isinstance(d_summary, Mapping) else None,
            default=d_search_span,
        )
        return _stage("candidate_visible", "pending", "candidate_count_0", ref,
                      demand_id=sid, candidate_count=count, outcome=reg_stage["reason"],
                      weekday_cycles=eval_span, budget=SAME_OUTCOME_BUDGET_CYCLES)
    span = max(d_search_span, summary_span)
    over = _stalled(span, SAME_OUTCOME_BUDGET_CYCLES)
    outcome = (reg_stage["reason"] if (d_summary is not None and reg_stage is not None)
               else (d_keys[-1] if d_keys else None))
    return _stage("candidate_visible", "failed" if over else "pending",
                  "stalled:no_candidate" if over else "candidate_count_0", ref,
                  demand_id=sid, candidate_count=count, outcome=outcome,
                  weekday_cycles=span, budget=SAME_OUTCOME_BUDGET_CYCLES)


def _merge_candidate_visible(demand: str, ordered_demands: List[str],
                             vis_by_demand: Mapping[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Select the order-independent worst ``candidate_visible`` stage across open demands."""
    failed = [vis_by_demand[sid] for sid in ordered_demands if vis_by_demand[sid]["status"] == "failed"]
    if failed:
        for reason in ("stalled:registered_not_visible", "stalled:candidate_not_linked"):
            matches = [st for st in failed if st["reason"] == reason]
            if matches:
                return max(matches, key=lambda st: _int_value(st["values"].get("weekday_cycles")))
        if vis_by_demand[demand]["status"] == "failed":
            return vis_by_demand[demand]
        return max(failed, key=lambda st: _int_value(st["values"].get("weekday_cycles")))
    for reason in ("registered_not_visible", "candidate_not_linked"):
        matches = [vis_by_demand[sid] for sid in ordered_demands if vis_by_demand[sid]["reason"] == reason]
        if matches:
            return max(matches, key=lambda st: _int_value(st["values"].get("weekday_cycles")))
    return vis_by_demand[demand]


def _unreadable_priority(reason: str) -> int:
    if reason == "unreadable:registration_readback":
        return 2
    if reason == "unreadable:open_demand_missing":
        return 1
    return 0


def _secondary_failed_suffix(reason: str, summary: Optional[Mapping[str, Any]]) -> str:
    if reason in ("stalled:registration_refused", "stalled:registration_failed",
                  "stalled:registration_failed:register_candidate", "stalled:ticket_request_failed"):
        return reason.removeprefix("stalled:")
    if isinstance(summary, Mapping) and str(summary.get("state") or "").startswith("stalled_"):
        return str(summary["state"]).removeprefix("stalled_")
    return reason.removeprefix("stalled:")


def _merge_demand_registrations(
    demand: str,
    ordered_demands: List[str],
    demand_stages: Mapping[str, Dict[str, Any]],
    *,
    base_values: Mapping[str, Any],
    all_visible_refs: List[str],
    summaries: Optional[Mapping[str, Dict[str, Any]]] = None,
    primary_override: Optional[Dict[str, Any]] = None,
    owner_ref: Optional[str] = None,
) -> Dict[str, Any]:
    """Merge per-demand ``registered`` stages independently of ``open_demands`` ordering."""
    primary = demand_stages[demand]
    merged_vals = {k: v for k, v in base_values.items() if k != "visible_refs"}
    if all_visible_refs:
        merged_vals["visible_refs"] = all_visible_refs
    stripped_vals = {k: v for k, v in merged_vals.items() if k not in ("weekday_cycles", "budget")}

    unreadable = [
        (sid, demand_stages[sid]) for sid in ordered_demands
        if demand_stages[sid]["status"] == "failed" and demand_stages[sid]["reason"].startswith("unreadable:")
    ]
    if unreadable:
        _, st = min(unreadable, key=lambda item: (_unreadable_priority(item[1]["reason"]), item[1]["reason"], item[0]))
        vals = dict(stripped_vals)
        if "weekday_cycles" in st["values"]:
            vals["weekday_cycles"] = st["values"]["weekday_cycles"]
            vals["budget"] = st["values"].get("budget", SAME_OUTCOME_BUDGET_CYCLES)
        elif "budget" in st["values"]:
            vals["budget"] = st["values"]["budget"]
        return _stage("registered", "failed", st["reason"], owner_ref or st["evidence_ref"], **vals)

    def _with_span(vals: Dict[str, Any], st: Mapping[str, Any], reason: str) -> Dict[str, Any]:
        if owner_ref is not None:
            return {**vals, "weekday_cycles": _int_value(st["values"].get("weekday_cycles")),
                    "budget": _budget_for_reason(reason)}
        return vals

    if primary["status"] == "failed":
        return _stage("registered", "failed", primary["reason"], owner_ref or primary["evidence_ref"],
                      **_with_span(stripped_vals if owner_ref is not None else merged_vals, primary, primary["reason"]))

    for sid in ordered_demands[1:]:
        st = demand_stages[sid]
        if st["status"] == "failed":
            suffix = _secondary_failed_suffix(st["reason"], summaries.get(sid) if summaries else None)
            sec_reason = f"stalled:secondary_demand:{sid}:{suffix}"
            return _stage("registered", "failed", sec_reason, owner_ref or st["evidence_ref"],
                          **_with_span(stripped_vals, st, sec_reason))

    if primary["status"] == "pending":
        return _stage("registered", "pending", primary["reason"], owner_ref or primary["evidence_ref"],
                      **_with_span(stripped_vals if owner_ref is not None else merged_vals, primary, primary["reason"]))

    for sid in ordered_demands[1:]:
        st = demand_stages[sid]
        if st["status"] == "pending":
            reason = st["reason"] if st["reason"].startswith("unreadable:") else f"secondary_demand:{sid}:{st['reason']}"
            return _stage("registered", "pending", reason, owner_ref or st["evidence_ref"],
                          **_with_span(stripped_vals, st, reason))

    if primary_override is not None:
        return _stage(
            "registered", "passed", "registration_approved", primary_override["evidence_ref"],
            **{k: v for k, v in primary_override["values"].items() if k not in merged_vals and k != "visible_refs"},
            **merged_vals,
        )
    return _stage("registered", primary["status"], primary["reason"], primary["evidence_ref"], **merged_vals)


def _merge_base_demands(demand: str, latest_open_demands: List[str],
                        demand_bases: Mapping[str, Dict[str, Any]],
                        all_visible_refs: List[str]) -> Dict[str, Any]:
    """Combine per-demand packet/trace stages independently of ``open_demands`` ordering."""
    if len(latest_open_demands) <= 1:
        return demand_bases[demand]
    ordered = [demand] + [sid for sid in latest_open_demands if sid != demand]
    return _merge_demand_registrations(
        demand, ordered, demand_bases,
        base_values=demand_bases[demand]["values"],
        all_visible_refs=all_visible_refs,
    )


def _is_act_created_sibling(sid: str, row: Mapping[str, Any], *, latest: Mapping[str, Any],
                            prior_open_demands: set[str], snapshot_at: Optional[datetime],
                            now: Optional[datetime]) -> bool:
    """Return True only when ``sid`` was newly created by ``latest`` cycle's Act phase."""
    if sid in prior_open_demands:
        return False
    pool = latest["pool"]
    if "persona_id" in pool and pool.get("persona_id") != latest["persona_id"]:
        return False
    if "tenant_id" in pool and pool.get("tenant_id") != latest.get("tenant_id"):
        return False
    trace = _orient(latest).get("registration_trace")
    if trace is not None:
        if (not isinstance(trace, dict) or trace.get("error")
                or not latest.get("tenant_id") or latest["tenant_id"] != trace.get("tenant_id")
                or pool.get("persona_id") != latest["persona_id"]):
            return False
    if _dict(pool.get("decide")).get("kind") != "open_demand":
        return False
    if not any(
        r.get("route") == "research:persona-demands" and r.get("demand_id") == sid and r.get("created") is True
        for r in _receipts(latest)
    ):
        return False
    created_at = _parse_utc_time(row.get("created_at"))
    if created_at is None:
        return False
    cycle_at = _utc(latest["at"])
    if created_at < cycle_at - CLOCK_SKEW or created_at > cycle_at + timedelta(hours=24):
        return False
    if snapshot_at is not None and created_at > snapshot_at + CLOCK_SKEW:
        return False
    if now is not None and created_at > now + CLOCK_SKEW:
        return False
    return True


def _traced_owner_attempt_conflict(
    sid: str, tr: Mapping[str, Any], att: Any, *,
    tenant_id: str, persona_id: str, ts_paper_only_invalid: bool,
) -> Optional[str]:
    """Return an unreadable error reason if an owner attempt conflicts with its trace identity."""
    mismatch = "unreadable:registration_identity_mismatch"
    scope_mismatch = "unreadable:open_demands_attempt_scope_mismatch"
    if not isinstance(att, dict):
        return mismatch
    aid = tr.get("attempt_id")
    if att.get("tenant_id") not in (None, tenant_id) or att.get("persona_id") not in (None, persona_id):
        return scope_mismatch
    reg = att.get("registration")
    if isinstance(reg, dict):
        if reg.get("tenant_id") not in (None, tenant_id) or reg.get("persona_id") not in (None, persona_id):
            return scope_mismatch
    artifact = att.get("artifact")
    if isinstance(artifact, dict):
        if artifact.get("tenant_id") not in (None, tenant_id) or artifact.get("persona_id") not in (None, persona_id):
            return scope_mismatch
    gate = att.get("gate")
    gmeta = gate.get("metadata") if isinstance(gate, dict) else None
    if isinstance(gmeta, dict):
        if gmeta.get("tenant_id") not in (None, tenant_id) or gmeta.get("persona_id") not in (None, persona_id):
            return scope_mismatch
    if ts_paper_only_invalid:
        return mismatch
    if "reused_from" in att or att.get("status") != "admitted":
        return mismatch
    if "demand_ref" in att and att.get("demand_ref") != sid:
        return mismatch
    if "paper_only" in att and att.get("paper_only") is not True:
        return mismatch
    if "registry_id" in att and att.get("registry_id") is not None and att.get("registry_id") != aid:
        return mismatch
    if "artifact" in att and artifact is not None:
        if not isinstance(artifact, dict) or ("artifact_id" in artifact and artifact.get("artifact_id") != aid):
            return mismatch
    if "gate" in att and gate is not None and not isinstance(gate, dict):
        return mismatch
    if isinstance(gate, dict):
        if "metadata" in gate and gate.get("metadata") is not None and not isinstance(gate.get("metadata"), dict):
            return mismatch
        if "candidate_id" in gate and gate.get("candidate_id") != aid:
            return mismatch
        if "admission_status" in gate and gate.get("admission_status") != "admitted":
            return mismatch
        if "passed" in gate and gate.get("passed") is not True:
            return mismatch
        if "paper_only" in gate and gate.get("paper_only") is not True:
            return mismatch
        if "replication_status" in gate and gate.get("replication_status") != "passed":
            return mismatch
        if isinstance(gmeta, dict):
            if "paper_only" in gmeta and gmeta.get("paper_only") is not True:
                return mismatch
            if "passed_all_required" in gmeta and gmeta.get("passed_all_required") is not True:
                return mismatch
            if "source_task_id" in gmeta and gmeta.get("source_task_id") != sid:
                return mismatch
            if "demand_ref" in gmeta and gmeta.get("demand_ref") != sid:
                return mismatch
            if "candidate_id" in gmeta and gmeta.get("candidate_id") != aid:
                return mismatch
            if "family_id" in gmeta and att.get("family_id") and gmeta.get("family_id") != str(att.get("family_id")).strip():
                return mismatch
        if "results" in gate and not _admitted_gate_results_valid(att, gate):
            return mismatch
    has_att_day = "attempt_day" in att and att["attempt_day"] is not None
    parsed_att_day = _parse_day(att["attempt_day"]) if has_att_day else None
    if has_att_day and parsed_att_day is None:
        return mismatch
    has_gate_ts = isinstance(gate, dict) and "timestamp" in gate and gate["timestamp"] is not None
    parsed_gate_ts = _parse_utc_time(gate["timestamp"]) if has_gate_ts else None
    if has_gate_ts and parsed_gate_ts is None:
        return mismatch
    if parsed_att_day is not None and parsed_gate_ts is not None:
        if not (0 <= (parsed_gate_ts.date() - parsed_att_day).days <= 1):
            return mismatch
    if reg is not None and not isinstance(reg, dict):
        return mismatch
    if isinstance(reg, dict):
        if "demand_ref" in reg and reg.get("demand_ref") != sid:
            return mismatch
        if "paper_only" in reg and reg.get("paper_only") is not True:
            return mismatch
        if "registry_id" in reg and reg.get("registry_id") != aid:
            return mismatch
        if "source_strategy_spec_id" in reg and reg.get("source_strategy_spec_id") != aid:
            return mismatch
    if tr.get("status") == "approved":
        approval = tr.get("approval_decision_id")
        if bool(att.get("registration_error")):
            return mismatch
        if "baseline_ref" in att and att.get("baseline_ref") is not None and att.get("baseline_ref") != approval:
            return mismatch
        if not isinstance(reg, dict) or reg.get("status") != "approved":
            return mismatch
        if "approval_decision_id" in reg and reg.get("approval_decision_id") != approval:
            return mismatch
        if "baseline_ref" in reg and reg.get("baseline_ref") != approval:
            return mismatch
    elif reg is not None:
        return mismatch
    elif tr.get("status") == "registration_refused":
        err_text = att.get("registration_error")
        if err_text is not None and not _is_registration_refusal_error(err_text):
            return mismatch
    return None


def _apply_owner_evidence(open_demands: Dict[str, Dict[str, Any]],
                          latest_open_demands: List[str], *, demand: str,
                          demand_bases: Mapping[str, Dict[str, Any]],
                          demand_searches: Mapping[str, List[Dict[str, Any]]],
                          demand_ages: Mapping[str, int],
                          demand_search_stages: Mapping[str, Dict[str, Any]],
                          all_visible_refs: List[str],
                          tenant_id: str, persona_id: str, latest: Mapping[str, Any],
                          now: Optional[datetime],
                          snapshot_at: Optional[datetime] = None,
                          cycle_stale: bool = False,
                          stale_days: int = 0,
                          prior_open_demands: Optional[set[str]] = None,
                          act_first_demands: Optional[set[str]] = None,
                          act_created_siblings: Optional[List[str]] = None,
                          prefetched_deduped: Optional[Mapping[str, Dict[str, Any]]] = None) -> tuple[
                              Dict[str, Any], Dict[str, Any], Dict[str, Dict[str, Any]],
                              Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], List[str]]:
    """Refine ``registered`` and ``search_attempted`` using scoped Research owner evidence without suppressing stalls."""
    ref = f"persona-detail:{persona_id}"
    latest_day = latest["day"]
    ref_day = latest_day
    ref_time = now if now is not None else latest["at"]
    prior_demands = set(latest_open_demands) if prior_open_demands is None else prior_open_demands
    primary_base = demand_bases[demand]
    keep = {k: primary_base["values"][k] for k in ("demand_id", "attempts", "action")
            if k in primary_base["values"]}
    ordered_demands: List[str] = [demand]
    for sid in latest_open_demands:
        if sid != demand and sid not in ordered_demands:
            ordered_demands.append(sid)
    for sid in (act_created_siblings or ()):
        if sid != demand and sid not in ordered_demands:
            ordered_demands.append(sid)
    for sid in sorted(open_demands):
        if sid != demand and sid not in ordered_demands:
            ordered_demands.append(sid)

    # Pre-initialize every open ID and pre-extract valid owner demands before global dedup
    # so a corrupt row never drops sibling reporting or poisons cross-demand dedup.
    effective_search_stages: Dict[str, Dict[str, Any]] = {
        sid: demand_search_stages[sid] if sid in demand_search_stages
        else _search_attempted(sid, [], 0, ref=ref, cycle_stale=cycle_stale, stale_days=stale_days)
        for sid in ordered_demands
    }
    extract_errors: Dict[str, str] = {}
    extracted_by_demand: Dict[str, Dict[str, Any]] = {}
    ts_paper_only_invalid_by_demand: Dict[str, bool] = {}
    for sid in sorted(open_demands):
        ts_obj = _dict(open_demands[sid].get("discovery")).get("template_search")
        ts_paper_only_invalid_by_demand[sid] = (
            isinstance(ts_obj, dict) and "paper_only" in ts_obj and ts_obj.get("paper_only") is not True
        )
        err, extracted = _extract_demand_attempts(
            open_demands[sid], tenant_id=tenant_id, persona_id=persona_id,
            latest_day=latest_day, ref_day=ref_day, now=now, snapshot_at=snapshot_at,
        )
        if err:
            extract_errors[sid] = err
        else:
            extracted_by_demand[sid] = extracted
    deduped_by_demand = (
        dict(prefetched_deduped)
        if prefetched_deduped is not None
        else _deduplicate_owner_attempts(extracted_by_demand)
    )
    owner_attempts_by_demand: Dict[str, Dict[str, Any]] = {}
    owner_attempt_owners: Dict[str, set[str]] = {}
    for sid in sorted(open_demands):
        if sid in extract_errors:
            continue
        raw_atts = _dict(_dict(open_demands[sid].get("discovery")).get("template_search")).get("attempts")
        if isinstance(raw_atts, dict):
            owner_attempts_by_demand[sid] = raw_atts
            for aid in raw_atts:
                if isinstance(aid, str) and aid:
                    owner_attempt_owners.setdefault(aid, set()).add(sid)

    demand_base_stages: Dict[str, Dict[str, Any]] = dict(demand_bases)
    demand_summaries: Dict[str, Dict[str, Any]] = {}
    all_summaries: List[Dict[str, Any]] = []
    verdicts: Dict[str, tuple[str, str, int]] = {}
    merged_visible_refs = list(all_visible_refs)
    primary_summary: Optional[Dict[str, Any]] = None
    trace_owner_conflict = False
    is_act_first_mode = bool(act_first_demands)
    act_sibling_set = set(act_created_siblings or ())

    for sid in ordered_demands:
        is_primary = sid == demand
        if sid not in open_demands:
            if sid in act_sibling_set or is_act_first_mode:
                demand_base_stages.setdefault(
                    sid, _stage("registered", "pending", "not_reached", latest["ref"], demand_id=sid, attempts=[]))
            else:
                demand_base_stages.setdefault(sid, _registered([latest], sid, [], 0))
            verdicts[sid] = ("failed", "unreadable:open_demand_missing", 0)
            all_summaries.append({
                "demand_id": sid, "primary": is_primary, "state": "open_demand_missing",
                "search_reason": "open_demand_missing", "fresh_latest": 0, "fresh_total": 0,
                "reused_latest": 0, "reused_total": 0, "rejected_by_reason": {}, "last_evidence": None,
            })
            continue
        if is_act_first_mode:
            if _is_act_created_sibling(
                sid, open_demands[sid], latest=latest, prior_open_demands=prior_demands,
                snapshot_at=snapshot_at, now=now,
            ):
                act_searches = _discoveries([latest], sid)
                effective_search_stages[sid] = _search_attempted(
                    sid, act_searches, 0, ref=latest["ref"], cycle_stale=cycle_stale, stale_days=stale_days)
                existing_base = demand_bases.get(sid)
                if existing_base is not None and existing_base["reason"].startswith("unreadable:"):
                    base_stage = existing_base
                else:
                    base_stage = _stage(
                        "registered", "pending", "search_only", latest["ref"],
                        demand_id=sid, attempts=[], weekday_cycles=0, budget=SAME_OUTCOME_BUDGET_CYCLES,
                    )
                has_packet_search = bool(act_searches)
            else:
                base_stage = _stage(
                    "registered", "failed", "unreadable:registration_identity_mismatch",
                    latest["ref"], demand_id=sid, attempts=[],
                )
                has_packet_search = bool(demand_searches.get(sid))
        elif sid in demand_bases:
            base_stage = demand_bases[sid]
            has_packet_search = bool(demand_searches.get(sid))
        elif _is_act_created_sibling(
            sid, open_demands[sid], latest=latest, prior_open_demands=prior_demands,
            snapshot_at=snapshot_at, now=now,
        ):
            act_searches = _discoveries([latest], sid)
            effective_search_stages[sid] = _search_attempted(
                sid, act_searches, 0, ref=latest["ref"], cycle_stale=cycle_stale, stale_days=stale_days)
            base_stage = _stage(
                "registered", "pending", "search_only", latest["ref"],
                demand_id=sid, attempts=[], weekday_cycles=0, budget=SAME_OUTCOME_BUDGET_CYCLES,
            )
            has_packet_search = bool(act_searches)
        else:
            base_stage = _registered([latest], sid, [], 0)
            has_packet_search = bool(demand_searches.get(sid))
        demand_base_stages[sid] = base_stage
        if base_stage["reason"] in _IDENTITY_CORRUPT_REASONS:
            trace_owner_conflict = True
        if sid in extract_errors:
            if extract_errors[sid] in _IDENTITY_CORRUPT_REASONS:
                trace_owner_conflict = True
            verdicts[sid] = ("failed", extract_errors[sid], 0)
            continue
        for tr in _list(base_stage["values"].get("attempts")):
            if not isinstance(tr, dict):
                continue
            aid = tr.get("attempt_id")
            if not isinstance(aid, str) or not aid:
                continue
            owners = owner_attempt_owners.get(aid)
            if owners and any(other != sid for other in owners):
                trace_owner_conflict = True
                verdicts[sid] = ("failed", "unreadable:registration_identity_mismatch", 0)
                break
            sid_atts = owner_attempts_by_demand.get(sid, {})
            if aid in sid_atts:
                conflict = _traced_owner_attempt_conflict(
                    sid, tr, sid_atts[aid],
                    tenant_id=tenant_id, persona_id=persona_id,
                    ts_paper_only_invalid=ts_paper_only_invalid_by_demand.get(sid, False),
                )
                if conflict is not None:
                    trace_owner_conflict = True
                    verdicts[sid] = ("failed", conflict, 0)
                    break
        if sid in verdicts:
            continue
        for vref in base_stage["values"].get("visible_refs", []):
            if vref not in merged_visible_refs:
                merged_visible_refs.append(vref)
        b_code, _ = _base_reg_info(base_stage)
        b_span = _int_value(base_stage["values"].get("weekday_cycles"))
        approved_trace_ids = {
            r["attempt_id"] for r in _list(base_stage["values"].get("attempts"))
            if isinstance(r, dict) and r.get("status") == "approved" and isinstance(r.get("attempt_id"), str)
        }
        refused_trace_ids = {
            r["attempt_id"] for r in _list(base_stage["values"].get("attempts"))
            if isinstance(r, dict) and r.get("status") == "registration_refused" and isinstance(r.get("attempt_id"), str)
        }
        err, summary = _summarize_demand(
            open_demands[sid], tenant_id=tenant_id, persona_id=persona_id,
            latest_day=latest_day, ref_day=ref_day, ref_time=ref_time, now=now,
            primary=is_primary, base_span=b_span,
            trace_approved=(b_code == "approved"),
            approved_trace_ids=approved_trace_ids,
            refused_trace_ids=refused_trace_ids,
            has_packet_search=has_packet_search,
            packet_age=demand_ages.get(sid, 0),
            snapshot_at=snapshot_at,
            resolved=deduped_by_demand[sid],
        )
        if err:
            verdicts[sid] = ("failed", err, 0)
            continue
        if summary["state"] == "stalled_no_search_attempt":
            effective_search_stages[sid] = _stage(
                "search_attempted", "failed", "stalled:no_search_attempt", ref,
                demand_id=sid, age_weekday_cycles=summary["no_search_weekday_cycles"],
                weekday_cycles=summary["no_search_weekday_cycles"], budget=SEARCH_BUDGET_CYCLES,
            )
        elif (summary["state"] == "no_search_attempt"
              and effective_search_stages[sid]["status"] == "pending"):
            effective_search_stages[sid] = _stage(
                "search_attempted", "pending", "no_search_attempt_yet", ref,
                demand_id=sid, age_weekday_cycles=summary["no_search_weekday_cycles"],
                weekday_cycles=summary["no_search_weekday_cycles"], budget=SEARCH_BUDGET_CYCLES,
            )
        elif effective_search_stages[sid]["status"] == "pending":
            if summary["has_valid_owner_search"] or b_code == "approved":
                effective_search_stages[sid] = _stage(
                    "search_attempted", "passed", "search_attempted", ref,
                    outcome=summary["search_reason"], attempts=0, demand_id=sid,
                )
            elif _stalled(summary["no_search_weekday_cycles"], SEARCH_BUDGET_CYCLES):
                effective_search_stages[sid] = _stage(
                    "search_attempted", "failed", "stalled:no_search_attempt", ref,
                    demand_id=sid, age_weekday_cycles=summary["no_search_weekday_cycles"],
                    weekday_cycles=summary["no_search_weekday_cycles"], budget=SEARCH_BUDGET_CYCLES,
                )
            else:
                effective_search_stages[sid] = _stage(
                    "search_attempted", "pending", "no_search_attempt_yet", ref,
                    demand_id=sid, age_weekday_cycles=summary["no_search_weekday_cycles"],
                    weekday_cycles=summary["no_search_weekday_cycles"], budget=SEARCH_BUDGET_CYCLES,
                )
        d_status, d_reason, d_span = _combine_demand_verdict(base_stage, summary)
        all_summaries.append(summary)
        demand_summaries[sid] = summary
        verdicts[sid] = (d_status, d_reason, d_span)
        if is_primary:
            primary_summary = summary

    if trace_owner_conflict:
        merged_visible_refs = []
    merged_search = _merge_search_stages(demand, ordered_demands, effective_search_stages)
    demand_reg_stages: Dict[str, Dict[str, Any]] = {
        sid: _stage(
            "registered", verdicts[sid][0], verdicts[sid][1], ref,
            weekday_cycles=verdicts[sid][2],
            budget=(SAME_OUTCOME_BUDGET_CYCLES if verdicts[sid][1].startswith("unreadable:")
                    else _budget_for_reason(verdicts[sid][1])),
        )
        for sid in ordered_demands
    }
    extra: Dict[str, Any] = {**keep, "open_demands": all_summaries}
    if primary_summary is not None:
        extra["owner_evidence"] = primary_summary
    registration = _merge_demand_registrations(
        demand, ordered_demands, demand_reg_stages,
        base_values=extra,
        all_visible_refs=merged_visible_refs,
        summaries=demand_summaries,
        primary_override=None if trace_owner_conflict else primary_base,
        owner_ref=ref,
    )
    return registration, merged_search, demand_base_stages, demand_reg_stages, demand_summaries, ordered_demands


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
        if candidate_stage["status"] != "passed" and not candidate_stage["values"].get("visible_refs"):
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
    if not episode or any(c.get("scope_mismatch") for c in episode):
        return _stage("admitted", "pending", "not_reached", ref)
    latest = episode[-1]
    latest_tenant = latest.get("tenant_id")
    latest_persona = latest.get("persona_id")
    applied = None
    for cycle in episode:
        if cycle.get("tenant_id") != latest_tenant or cycle.get("persona_id") != latest_persona:
            continue
        receipt = _route(cycle, ADMIT_ROUTE)
        if receipt and receipt.get("action") == "admit" and receipt.get("status") == "applied":
            applied = (cycle, receipt)
    if applied:
        cycle, receipt = applied
        cand = _dict(_dict(cycle["pool"].get("decide")).get("candidate"))
        member = cand.get("artifact_ref") or _dict(cycle["pool"].get("decide")).get("candidate_ref")
        visible_refs = candidate_stage["values"].get("visible_refs")
        if visible_refs and member not in visible_refs:
            return _stage("admitted", "failed", "admission_candidate_mismatch", cycle["ref"])
        return _stage("admitted", "passed", "admission_applied", cycle["ref"], candidate_ref=member,
                      pool_version=receipt.get("pool_version"), consultation_memo_id=receipt.get("consultation_memo_id"))
    receipt = _route(latest, ADMIT_ROUTE)
    if receipt and receipt.get("action") == "admit":
        keys = [_admit_key(_route(c, ADMIT_ROUTE)) for c in episode]
        span = _span(episode, keys)
        what = _admit_key(receipt)
        if _stalled(span, SAME_OUTCOME_BUDGET_CYCLES):
            return _stage("admitted", "failed", f"stalled:admission_{what}_for_{span}_weekday_cycles", latest["ref"],
                          budget=SAME_OUTCOME_BUDGET_CYCLES, reasons=_list(receipt.get("reasons")))
        return _stage("admitted", "pending", f"admission_{what}", latest["ref"], reasons=_list(receipt.get("reasons")))
    if operator_stage["status"] != "passed" or (
        candidate_stage["status"] != "passed" and not candidate_stage["values"].get("visible_refs")
    ):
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
    now = _utc(now)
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
    # Pass 1: collect persona preflights and fetch each persona's history/detail at most once,
    # grouping valid extracted receipts by tenant for cross-persona deduplication without extra GETs.
    persona_entries: List[tuple[str, str, List[Dict[str, Any]], Any, Optional[Dict[str, Any]],
                                Optional[tuple[str, Optional[Dict[str, Dict[str, Any]]], Optional[datetime]]]]] = []
    tenant_extracted: Dict[str, Dict[tuple[str, str], Dict[str, Any]]] = {}
    for pid in ids:
        cycles = persona_cycles(rows, pid)
        if not cycles:
            continue
        if _cycles_scope_mismatch(pid, cycles):
            persona_entries.append(("mismatch", pid, cycles, None, None, None))
            continue
        status = cycles[-1]["pool"].get("status")
        if status == "skipped" or (status == "completed" and not is_short(cycles[-1])):
            out_of_scope.append(pid)  # skipped: no strategy pool; completed and not short: nothing to refill
            continue
        try:
            history: Any = fetch_history(pid)
        except ReadFailed as exc:
            history = exc
        pf = _persona_preflight(pid, cycles, now)
        detail_entry: Optional[tuple[str, Optional[Dict[str, Dict[str, Any]]], Optional[datetime]]] = None
        if fetch_detail is not None and pf is not None and pf["need_detail"]:
            try:
                raw_detail: Any = fetch_detail(pid)
            except ReadFailed as exc:
                raw_detail = exc
            d_status, open_demands, snapshot_at = _parse_open_demands(
                raw_detail, tenant_id=pf["latest"].get("tenant_id"),
                persona_id=pid, latest=pf["latest"], now=now,
            )
            detail_entry = (d_status, open_demands, snapshot_at)
            if d_status == "ok" and open_demands is not None:
                tid = pf["latest"]["tenant_id"]
                latest_day = pf["latest"]["day"]
                for sid in sorted(open_demands):
                    err, extracted = _extract_demand_attempts(
                        open_demands[sid], tenant_id=tid, persona_id=pid,
                        latest_day=latest_day, ref_day=latest_day, now=now, snapshot_at=snapshot_at,
                    )
                    if not err:
                        tenant_extracted.setdefault(tid, {})[(pid, sid)] = extracted
        persona_entries.append(("normal", pid, cycles, history, pf, detail_entry))

    # Pass 2: deduplicate strictly within each tenant across all fetched personas/demands,
    # then judge each persona in original sorted order without leaking foreign IDs.
    tenant_deduped = {
        tid: _deduplicate_owner_attempts(scope_map)
        for tid, scope_map in tenant_extracted.items()
    }
    for kind, pid, cycles, history, pf, detail_entry in persona_entries:
        if kind == "mismatch":
            judged.append(judge_persona(pid, cycles, None, bindings, fetch_decision,
                                        fetch_detail=fetch_detail, now=now))
            continue
        p_deduped: Optional[Dict[str, Dict[str, Any]]] = None
        if pf is not None and detail_entry is not None and detail_entry[0] == "ok":
            tid = pf["latest"]["tenant_id"]
            p_deduped = {
                sid: row for (epid, sid), row in tenant_deduped.get(tid, {}).items()
                if epid == pid
            }
        judged.append(judge_persona(
            pid, cycles, history, bindings, fetch_decision,
            fetch_detail=fetch_detail, now=now,
            prefetched_detail=detail_entry,
            prefetched_deduped=p_deduped,
            preflight=pf,
        ))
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
    moment = _utc(now) if now is not None else datetime.now(timezone.utc)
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
