"""Persona pool refill acceptance: does an emptied pool get a new running member?

Task PROBE-PERSONA-POOL-REFILL-CHAIN-20261209 (RC2: done means merged, not working).
Run by the release probe ``acceptance/probes/persona-pool-refill``.

Read-only, through the BFF with the viewer credential the acceptance stage already passes
(same login and transport as ``acceptance/discovery_pipeline_day.py``). Reads:

* ``GET /bff/ooda/packets?page_size=200`` once: the personas' daily pool-cycle packets
  (``pool_autonomy``: orient short measures, open demands, candidate_count; decide; act discovery
  and publication);
* ``GET /bff/personas/{id}/strategy-pool/publish-history`` per short persona;
* ``GET /api/v1/runtime-bindings`` once.

That is at most 3 reads per short persona. Global search health is judged by the
``discovery-pipeline`` probe and is not judged again here.

Per short persona (latest pool-cycle packet has short_measures or no live member) one verdict per
stage, in chain order: demand_open, search_attempted, registered, candidate_visible, consultation,
admitted, published, running. A stage is ``passed``, ``pending`` (moving inside its budget, or not
reached because an earlier stage has not passed), or ``failed`` (stalled past its budget, a dead-lettered
or operator state without a queued decision, or unreadable). An unreadable stage that is reached is
failed and never skipped. A stage with no BFF read today is unreadable; evidence.json records
it as a residual finding with its owner service.

Exit 0: no short persona failed. 1: at least one failed (or login failed). 77: variable missing.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional

from acceptance.discovery_pipeline_day import ReadFailed, _request, _dict, _iso, _list, _parse_time

OWNER = "PROBE-PERSONA-POOL-REFILL-CHAIN-20261209"
REQUIRED = ("ACCEPTANCE_BFF_URL", "ACCEPTANCE_VIEWER_CLIENT_ID", "ACCEPTANCE_VIEWER_CLIENT_SECRET")
PACKETS = "/bff/ooda/packets?page_size=200"
BINDINGS = "/api/v1/runtime-bindings"
PUBLISH_HISTORY = "/bff/personas/{persona_id}/strategy-pool/publish-history"

STAGES = ("demand_open", "search_attempted", "registered", "candidate_visible",
          "consultation", "admitted", "published", "running")

# Budgets are weekday pool cycles (the persona cycle runs once per trading day).
# 2: a demand with no search attempt, or a candidate with no consultation, is a missed step in
#    the cycle that owns it; one extra cycle absorbs a late or skipped run.
SEARCH_BUDGET_CYCLES = 2
CONSULTATION_BUDGET_CYCLES = 2
# 3: the same typed search or registration failure (or the same "no match" search outcome with no
#    candidate) is retried every cycle; three identical days means retrying changes nothing.
SAME_OUTCOME_BUDGET_CYCLES = 3

BAD_CONSULTATION = ("consultation_failed", "consultation_dead_lettered", "consultation_rejected", "consultation_expired")
RUNNING_STATUSES = ("running", "active", "live", "paper_running")

# Stages with no BFF read today (residual findings; evidence.json carries the owner service).
NO_BFF_READ = {
    "registered": ("registry entry, approval and baseline of the passed attempt", "research"),
    "operator_decision": ("queued operator decision for a publication or admission consultation", "persona"),
}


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
            by_day[day] = {"day": day, "at": moment, "pool": pool, "ref": f"packet:{packet.get('packet_id')}"}
    return [by_day[d] for d in sorted(by_day)]


def _orient(cycle: Mapping[str, Any]) -> Dict[str, Any]:
    return _dict(cycle["pool"].get("orient"))


def is_short(cycle: Mapping[str, Any]) -> bool:
    return bool(_list(_orient(cycle).get("short_measures")))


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


def _tail_same(values: List[str]) -> int:
    count = 0
    for value in reversed(values):
        if values and value == values[-1]:
            count += 1
        else:
            break
    return count


def judge_persona(persona_id: str, cycles: List[Dict[str, Any]], history: Any, bindings: Any) -> Dict[str, Any]:
    """Judge one short persona. ``history``/``bindings`` are parsed bodies or a ReadFailed."""
    latest = cycles[-1]
    pool = latest["pool"]
    ref = latest["ref"]
    first_day = latest["day"]
    stages: Dict[str, Dict[str, Any]] = {}

    if pool.get("status") != "completed":
        stages["demand_open"] = _stage("demand_open", "failed",
                                       f"pool_cycle_{pool.get('status')}:{str(pool.get('reason'))[:100]}", ref)
        return _finish(persona_id, latest, stages)

    demand, run = _demand_run(cycles)
    decide = _dict(pool.get("decide"))
    if not demand:
        opened = decide.get("kind") == "open_demand"
        stages["demand_open"] = _stage("demand_open", "pending" if opened else "failed",
                                       "demand_opened_this_cycle" if opened else "short_pool_without_open_demand", ref)
        return _finish(persona_id, latest, stages)
    first_day = run[0]["day"]
    age = weekday_cycles(first_day, latest["day"])
    stages["demand_open"] = _stage("demand_open", "passed", "demand_open", ref, demand_id=demand,
                                   age_weekday_cycles=age, since=str(first_day))

    # search_attempted
    searches = _discoveries(run, demand)
    if not searches:
        over = age > SEARCH_BUDGET_CYCLES
        stages["search_attempted"] = _stage("search_attempted", "failed" if over else "pending",
                                            "stalled:no_search_attempt" if over else "no_search_attempt_yet", ref,
                                            demand_id=demand, age_weekday_cycles=age, budget=SEARCH_BUDGET_CYCLES)
    else:
        last = searches[-1]
        stages["search_attempted"] = _stage("search_attempted", "passed", "search_attempted", last["_cycle"]["ref"],
                                            outcome=str(last.get("reason")), matched=last.get("matched"),
                                            attempts=len(searches))

    # registered: passed attempt registered (registry + approval + baseline) or the named failure
    actions = [a for s in searches for a in _list(s.get("actions")) if isinstance(a, dict)]
    failed_actions = [a for a in actions if a.get("status") == "failed"]
    stages["registered"] = _registered(searches, actions, failed_actions, stages["search_attempted"], ref, age,
                                       int(_orient(latest).get("candidate_count") or 0))

    # candidate_visible
    count = _orient(latest).get("candidate_count")
    if not isinstance(count, int) or isinstance(count, bool):
        stages["candidate_visible"] = _stage("candidate_visible", "failed", "unreadable:candidate_count", ref)
    elif count > 0:
        stages["candidate_visible"] = _stage("candidate_visible", "passed", "candidate_visible", ref, candidate_count=count)
    else:
        heads = [_head(s.get("reason")) for s in searches]
        same = _tail_same(heads)
        if searches and same > SAME_OUTCOME_BUDGET_CYCLES:
            stages["candidate_visible"] = _stage("candidate_visible", "failed",
                                                 f"stalled:no_candidate_after_{same}_identical_search_outcomes:{heads[-1]}",
                                                 searches[-1]["_cycle"]["ref"], candidate_count=0, outcome=str(searches[-1].get("reason")),
                                                 budget=SAME_OUTCOME_BUDGET_CYCLES)
        else:
            stages["candidate_visible"] = _stage("candidate_visible", "pending", "candidate_count_0", ref, candidate_count=0)

    # consultation (independent of the candidate: a dead-lettered consultation is evidence in itself)
    stages["consultation"] = _consultation(run, latest, stages["candidate_visible"])

    # admitted
    admits = [c for c in run if _dict(c["pool"].get("decide")).get("kind") == "admit_trial"]
    member = None
    if admits:
        member = _dict(admits[-1]["pool"].get("decide")).get("candidate_ref")
        stages["admitted"] = _stage("admitted", "passed", "admit_trial_decided", admits[-1]["ref"],
                                    candidate_ref=member, pool_version=_dict(admits[-1]["pool"].get("observe")).get("pool_version"))
    elif stages["candidate_visible"]["status"] == "passed":
        stages["admitted"] = _stage("admitted", "pending", "candidate_not_yet_admitted", ref)
    else:
        stages["admitted"] = _stage("admitted", "pending", "not_reached", ref)

    stages["published"] = _published(persona_id, member, history, stages["admitted"])
    stages["running"] = _running(persona_id, member, bindings, stages["published"])
    return _finish(persona_id, latest, stages)


def _registered(searches, actions, failed_actions, search_stage, ref, age, candidates) -> Dict[str, Any]:
    if search_stage["status"] != "passed":
        return _stage("registered", "pending", "not_reached", ref)
    if candidates > 0:
        return _stage("registered", "passed", "candidate_visible_implies_registered", ref, basis="inferred_not_read")
    if failed_actions:
        typed = [_head(a.get("reason")) for s in searches for a in _list(s.get("actions"))
                 if isinstance(a, dict) and a.get("status") == "failed"]
        same = _tail_same(typed)
        last = failed_actions[-1]
        over = same >= SAME_OUTCOME_BUDGET_CYCLES
        return _stage("registered", "failed" if over else "pending",
                      f"stalled:registration_failure_{typed[-1]}_x{same}" if over else f"registration_failed_{typed[-1]}_x{same}",
                      searches[-1]["_cycle"]["ref"], failure=str(last.get("reason"))[:200], action=last.get("action"),
                      budget=SAME_OUTCOME_BUDGET_CYCLES)
    if not actions:
        return _stage("registered", "pending", "nothing_to_register:search_found_no_match", ref)
    # an attempt was handed to the registration owner; no BFF read shows the registry entry
    if age > SAME_OUTCOME_BUDGET_CYCLES:
        what, owner = NO_BFF_READ["registered"]
        return _failed_unreadable("registered", what, owner, ref)
    return _stage("registered", "pending", "registration_requested_inside_budget", ref, budget=SAME_OUTCOME_BUDGET_CYCLES)


def _failed_unreadable(name: str, what: str, owner: str, ref: str) -> Dict[str, Any]:
    return _stage(name, "failed", f"unreadable:no_bff_read:{what}", ref, owner_service=owner)


def _consultation(run, latest, candidate_stage) -> Dict[str, Any]:
    pub = _dict(_dict(latest["pool"].get("act")).get("publication"))
    status = str(pub.get("status") or "")
    ref = latest["ref"]
    if status in BAD_CONSULTATION or (status.startswith("consultation_") and status != "consultation_verified"):
        same = _tail_same([str(_dict(_dict(c["pool"].get("act")).get("publication")).get("status") or "") for c in run])
        return _stage("consultation", "failed", f"stalled:{status}:{str(pub.get('reason'))[:120]}", ref,
                      request_id=pub.get("request_id"), decision_id=pub.get("decision_id"), cycles_unchanged=same)
    if "operator" in status or pub.get("operator_decision_id"):
        what, owner = NO_BFF_READ["operator_decision"]
        return _failed_unreadable("consultation", what, owner, ref)
    if candidate_stage["status"] != "passed":
        return _stage("consultation", "pending", "not_reached", ref)
    seen = [c for c in run if _orient(c).get("candidate_count")]
    waited = weekday_cycles(seen[0]["day"], latest["day"]) if seen else 0
    admitted = any(_dict(c["pool"].get("decide")).get("kind") == "admit_trial" for c in run)
    if not admitted and waited > CONSULTATION_BUDGET_CYCLES:
        return _stage("consultation", "failed", "stalled:candidate_without_consultation", ref,
                      waited_weekday_cycles=waited, budget=CONSULTATION_BUDGET_CYCLES)
    return _stage("consultation", "passed" if admitted else "pending",
                  "consultation_verified_or_not_required" if admitted else "candidate_waiting_inside_budget", ref)


def _rows(body: Any) -> Optional[List[Any]]:
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, list) else None


def _published(persona_id, member, history, admitted) -> Dict[str, Any]:
    ref = f"publish-history:{persona_id}"
    if admitted["status"] != "passed":
        return _stage("published", "pending", "not_reached", ref)
    if isinstance(history, ReadFailed):
        return _stage("published", "failed", f"unreadable:publish_history:{history}", ref)
    entries = _dict(_dict(_dict(history).get("data")).get("published")) if isinstance(history, dict) else {}
    if not entries:
        return _stage("published", "failed", "unreadable:publish_history_payload_invalid_or_empty", ref)
    for version, entry in sorted(entries.items(), key=lambda kv: int(_dict(kv[1]).get("pool_version") or 0), reverse=True):
        entry = _dict(entry)
        if entry.get("status") == "published" and any(
                isinstance(m, dict) and m.get("artifact_ref") == member for m in _list(entry.get("members"))):
            return _stage("published", "passed", "envelope_published", ref, pool_version=entry.get("pool_version"),
                          envelope_artifact_id=entry.get("envelope_artifact_id"))
    return _stage("published", "pending", "admitted_member_not_in_a_published_envelope_yet", ref)


def _running(persona_id, member, bindings, published) -> Dict[str, Any]:
    ref = "runtime-bindings"
    if published["status"] != "passed":
        return _stage("running", "pending", "not_reached", ref)
    if isinstance(bindings, ReadFailed):
        return _stage("running", "failed", f"unreadable:runtime_bindings:{bindings}", ref)
    rows = _rows(bindings)
    if rows is None:
        return _stage("running", "failed", "unreadable:runtime_bindings_payload_invalid", ref)
    for row in rows:
        text = json.dumps(row, sort_keys=True, ensure_ascii=False) if isinstance(row, dict) else ""
        if member and persona_id in text and member in text and str(_dict(row).get("status")).lower() in RUNNING_STATUSES:
            return _stage("running", "passed", "member_running", f"runtime-binding:{_dict(row).get('runtime_id') or _dict(row).get('binding_id')}")
    return _failed_unreadable("running", "runtime binding that names the new member (none of the rows does)",
                              "runtime", ref) if not any(member and member in json.dumps(r, default=str) for r in rows) \
        else _stage("running", "pending", "binding_present_not_running", ref)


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


def judge(packets: Any, fetch_history: Callable[[str], Any], bindings: Any, now: datetime) -> Dict[str, Any]:
    if isinstance(packets, ReadFailed) or not isinstance(packets, dict):
        reason = f"unreadable:ooda_packets:{packets}" if isinstance(packets, ReadFailed) else "ooda_packets_payload_invalid"
        return {"owner": OWNER, "judged_at": _iso(now), "verdict": "failed", "failed_personas": ["*"],
                "reason": reason, "personas": []}
    rows = _list(packets.get("items") or packets.get("data"))
    judged: List[Dict[str, Any]] = []
    out_of_scope: List[str] = []
    for pid in persona_ids(rows):
        cycles = persona_cycles(rows, pid)
        if not cycles:
            continue
        if cycles[-1]["pool"].get("status") == "completed" and not is_short(cycles[-1]):
            out_of_scope.append(pid)
            continue
        if cycles[-1]["pool"].get("status") == "skipped":
            out_of_scope.append(pid)  # no strategy pool: not a pool persona
            continue
        try:
            history: Any = fetch_history(pid)
        except ReadFailed as exc:
            history = exc
        judged.append(judge_persona(pid, cycles, history, bindings))
    failed = [p["persona_id"] for p in judged if p["verdict"] == "failed"]
    verdict = "failed" if failed else ("pending" if any(p["verdict"] == "pending" for p in judged) else "passed")
    return {"owner": OWNER, "judged_at": _iso(now), "verdict": verdict, "failed_personas": failed,
            "out_of_scope": out_of_scope, "personas": judged,
            "global_search_health": "judged by probe discovery-pipeline; not judged here"}


def check(fetch: Callable[[str], Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    moment = now or datetime.now(timezone.utc)
    try:
        packets: Any = fetch(PACKETS)
    except ReadFailed as exc:
        packets = exc
    try:
        bindings: Any = fetch(BINDINGS)
    except ReadFailed as exc:
        bindings = exc

    def history(persona_id: str) -> Any:
        from urllib.parse import quote
        return fetch(PUBLISH_HISTORY.format(persona_id=quote(persona_id, safe="")))

    return judge(packets, history, bindings, moment)


def render(report: Dict[str, Any]) -> str:
    lines = []
    for persona in report.get("personas", []):
        for s in persona["stages"]:
            lines.append(f"{s['status'].upper()} {persona['persona_id']} {s['stage']} reason={s['reason']} ref={s['evidence_ref']}")
        if persona["verdict"] == "failed":
            lines.append(f"STALLED {persona['persona_id']} at {persona['first_stalled_stage']} "
                         f"reason={persona['first_stalled_reason']} ref={persona['evidence_ref']}")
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
    report = check(lambda path: _request(urllib.request.Request(
        base + path, method="GET", headers={"Authorization": "Bearer " + token})), now)
    print(json.dumps(report, sort_keys=True, ensure_ascii=False, default=str))
    print(render(report))
    return 1 if report["failed_personas"] else 0


if __name__ == "__main__":
    sys.exit(main())
