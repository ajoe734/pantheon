"""Persona-day acceptance: did each active trading persona complete its day on hosted?

Read-only. ``evaluate_persona_day`` is a pure function shared with the BFF
Management cycle view (services/control-plane/bff/personas/cycle_views.py), so the
probe and the page cannot disagree. ``main`` is the acceptance-stage probe
(contract: acceptance/README.md): exit 0 passed, 1 failed, 77 only when the BFF URL is unset.
Output lists per persona and per precondition passed/failed with an evidence
reference. It never prints tokens, case files, prompts or memory content.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional


def _controller_eligible_states() -> frozenset:
    """The controller's own ELIGIBLE_STATES literal, read from its source (the probe runs under ``python3 -I``)."""
    import ast
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "services" / "persona" / "persona_cycle_controller.py"
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "ELIGIBLE_STATES" for t in node.targets):
            return frozenset(ast.literal_eval(node.value))
    raise RuntimeError("ELIGIBLE_STATES not found in persona_cycle_controller.py")


DAILY_CYCLE_STATES = _controller_eligible_states() - {"consultable"}


def _owner_identity_rule():
    """Load the stdlib-only owner rule from its trusted repo path under python -I."""
    from pathlib import Path
    from runpy import run_path
    path = Path(__file__).resolve().parent.parent / "services" / "control-plane" / "persona" / "persona_policy_resolver.py"
    return run_path(str(path))["non_trading_identity_source"]


non_trading_identity_source = _owner_identity_rule()


_NOT_ACTIVE_PROJECTED_STATES = frozenset({"archived", "suspended", "retired"})
_TEST_SCOPES = frozenset({"test", "acceptance", "fixture", "synthetic"})
_TEST_FLAGS = ("is_test", "test_data", "acceptance_run", "is_acceptance", "is_probe", "release_probe", "acceptance_probe")


def _first(p: Mapping[str, Any], *keys: str) -> Any:
    for k in keys:
        if p.get(k) is not None:
            return p[k]
    return None


def is_probe_or_test_row(p: Mapping[str, Any]) -> bool:
    """Release probe, test and acceptance personas are never judged (rows carry no metadata, so only declared fields)."""
    meta = p.get("metadata") if isinstance(p.get("metadata"), Mapping) else {}
    for src in (p, meta):
        if str(_first(src, "data_scope", "dataScope") or "").lower() in _TEST_SCOPES:
            return True
        if any(src.get(k) is True or str(src.get(k) or "").lower() in {"true", "1", "yes"} for k in _TEST_FLAGS):
            return True
    text = " ".join(str(p.get(k) or "") for k in ("persona_id", "id", "name", "mandate")).lower()
    return "probe" in text and any(w in text for w in ("release", "acceptance"))


def _left_out_reason(p: Mapping[str, Any]) -> Optional[str]:
    """None when the controller would register a daily cycle for this row, else the first failing controller condition.

    The controller's is_daily_cycle_persona reads the OWNER ``lifecycle_state`` and ``status`` and its registrar
    additionally requires ``tenant_id``. The BFF row ``state`` is a projection (provisioning flow) that can read
    paper_running while the owner lifecycle_state is not; the owner value is the row's ``ownerLifecycleState`` (owner_lifecycle_state), returned verbatim by the BFF."""
    if is_probe_or_test_row(p):
        return "probe_or_test_persona"
    if (non_trading_identity_source(p)
            or _first(p, "persona_purpose", "personaPurpose") == "advisory_assistant"):
        return "persona_not_enrolled_for_daily_execution"
    owner_state = _first(p, "owner_lifecycle_state", "ownerLifecycleState")
    if owner_state not in DAILY_CYCLE_STATES:
        return f"owner_lifecycle_state_not_daily_cycle:{owner_state}"
    if p.get("status") is not None and p["status"] != "active":
        return f"status_not_active:{p['status']}"
    if str(p.get("state") or "").lower() in _NOT_ACTIVE_PROJECTED_STATES:  # BFF projects archived/suspended into state
        return f"status_not_active:{p['state']}"
    if not str(_first(p, "tenant_id", "tenantId") or "").strip():
        return "no_tenant_id"
    return None


def partition_personas(personas: Iterable[Mapping[str, Any]]) -> tuple:
    """(judged rows, left-out [{persona_id, reason}])."""
    judged, left_out = [], []
    for p in personas:
        reason = _left_out_reason(p)
        if reason is None:
            judged.append(p)
        else:
            left_out.append({"persona_id": p.get("persona_id") or p.get("id"), "reason": reason})
    return judged, left_out


def daily_cycle_personas(personas: Iterable[Mapping[str, Any]]) -> list:
    return partition_personas(personas)[0]


# acceptance-owner: PERSONA-DAY-ACCEPTANCE-PROBE-20261117 / PERSONA-DAY-ACCEPTANCE-PROBE-TRUTHFUL-20261118

PRECONDITIONS = (
    "lifecycle_paper_owner",
    "daily_cycle_cron_job",
    "terminal_packet_today",
    "memory_read_via_broker",
    "proposal_recorded_with_citations",
    "pool_cycle_ok",
    "cycle_health_completed",
)
UTC = timezone.utc
# The persona daily cycle fires at 10:00 UTC (18:00 Taipei) every day; hosted last packets were
# observed at 10:01Z and the deploy hold window ends 10:45Z. The BFF has no cron reader, so the
# due time is this constant, stated in every report (cycle_due_at_utc) rather than assumed.
CYCLE_DUE_UTC = (10, 0)
CYCLE_SETTLE_MINUTES = 45  # the cycle window is over by 10:45Z; before that the day is not judged
CONSULT_WINDOW_DAYS = 7


def cycle_day(now: datetime) -> str:
    """UTC date of the cycle being judged: today once its window ended (10:45Z), else yesterday."""
    utc = now.astimezone(UTC)
    ready = utc.replace(hour=CYCLE_DUE_UTC[0], minute=CYCLE_DUE_UTC[1], second=0, microsecond=0) \
        + timedelta(minutes=CYCLE_SETTLE_MINUTES)
    return (utc.date() if utc >= ready else utc.date() - timedelta(days=1)).isoformat()


def cycle_due_at(day: str) -> str:
    return datetime.fromisoformat(day).replace(hour=CYCLE_DUE_UTC[0], minute=CYCLE_DUE_UTC[1],
                                               tzinfo=UTC).isoformat()


trading_day = cycle_day  # kept name for callers


def _packet_day(packet: Mapping[str, Any]) -> Optional[str]:
    ms = (packet.get("producer") or {}).get("cron_run_at_ms")
    if type(ms) is not int:
        return None
    return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat()


def _latest(packets: Iterable[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    rows = [p for p in packets if isinstance(p.get("persona_cycle"), Mapping)]
    return max(rows, key=lambda p: ((p.get("producer") or {}).get("cron_run_at_ms") or 0,
                                    p.get("updated_at") or ""), default=None)


def _result(name: str, ok: Optional[bool], ref: str, reason: str = "") -> dict[str, Any]:
    return {"name": name, "status": "passed" if ok else ("failed" if ok is False else "not_observed"),
            "reason": reason, "evidence_ref": ref}


def _citations_ok(output: Any) -> bool:
    proposals = output.get("proposals") if isinstance(output, Mapping) else None
    if not isinstance(proposals, list) or not proposals:
        return False
    for p in proposals:
        if not isinstance(p, Mapping):
            return False
        cited = bool(p.get("case_file_item_ids"))
        reason = bool(str(p.get("none_applicable_reason") or "").strip())
        if cited == reason:  # exactly one of citation / none_applicable_reason
            return False
    return True


_SEARCH = {"tool_search", "tool_describe", "tool_call"}
_SEGMENT = "read_action_evidence_segment"
_RESEARCH_MCP = {"research_run_backtest", "pricing_run_analytics"}
_P2 = _RESEARCH_MCP | {"market_data_get_snapshot", "quant_research_run_diagnostics"}


def _positive(value: Any) -> bool:
    return type(value) is int and value > 0


def _capability(offered: bool, used: bool, effective: bool) -> dict[str, Any]:
    effective = used and effective
    verdict = "not_exercised" if not used else "passed" if offered and effective else "failed"
    return {"offered": offered, "used": used, "effective": effective, "verdict": verdict}


def _tool_capabilities(cycle: Mapping[str, Any]) -> dict[str, Any]:
    """Only controller projections of broker records and owner receipts are evidence."""
    use = cycle.get("tool_use") or {}
    allowed = set(use.get("allowed_tools") or [])
    # Legacy packets lack the run's exact allow list. Never infer a grant from a revision number.
    if "allowed_tools" not in use:
        profile = str(use.get("profile_revision") or "").split(":", 1)[0]
        if profile == "persona-tool-profile-v3":
            allowed.update(_SEARCH | {"sessions_spawn", _SEGMENT, "persona_proposal_submit"})
        elif profile in {"persona-tool-profile-v1", "persona-tool-profile-v2"}:
            allowed.add("persona_proposal_submit")

    targets = {t for t, n in (use.get("tool_call_by_target") or {}).items() if _positive(n)}
    grants = allowed.intersection(use.get("granted_tools") or [])
    executed = {t for t, n in (use.get("granted_tool_calls_ok") or {}).items() if _positive(n)}
    recorded = _positive(use.get("proposals_recorded"))
    cited = set(use.get("cited_tools") or []) if recorded else set()
    native_cited = cited.intersection(use.get("cited_native_targets") or [])
    search_used = bool(targets) or any(_positive(use.get(t)) for t in ("tool_search", "tool_describe"))

    # DEV-A uses the proposal channel, not a standalone gap tool. Require the
    # owner-bound decision for that same recorded proposal, never its narrative.
    gap_used = gap_cited = False
    output = cycle.get("output")
    proposals = (output.get("proposals") or []) if isinstance(output, Mapping) else []
    for proposal, decision in zip(proposals, cycle.get("decisions") or []):
        if (recorded and isinstance(proposal, Mapping) and isinstance(decision, Mapping)
                and proposal.get("kind") == decision.get("kind") == "tool_capability_request"
                and decision.get("status") == "capability_request_recorded"
                and decision.get("engineering_eligible") is True and decision.get("request_id")
                and decision.get("governance_decision_id")):
            gap_used = True
            ids = proposal.get("case_file_item_ids")
            if ids and ids == decision.get("cited_case_file_item_ids"):
                gap_cited = True

    def tool_group(tools: set[str]) -> dict[str, Any]:
        offered = grants & tools
        used = executed & tools
        result = _capability(bool(offered), bool(used), bool(used & offered & cited))
        result["by_tool"] = {t: _capability(t in offered, t in used, t in cited) for t in sorted(tools)}
        return result

    return {
        "v3_tool_search": _capability(_SEARCH <= allowed, search_used, bool(targets & native_cited)),
        "research_child": _capability("sessions_spawn" in allowed, _positive(use.get("child_announce")),
                                      _positive(use.get("child_completion"))
                                      and _positive(use.get("child_artifact_readback_ok"))),
        _SEGMENT: _capability(_SEGMENT in allowed, _positive(use.get("read_action_evidence_segment_ok")),
                              _SEGMENT in cited),
        "p1_b_granted_tools": tool_group(grants | executed),
        "dev_a_gap_intake": _capability("persona_proposal_submit" in allowed, gap_used, gap_cited),
        "dev_b_mcp": tool_group(_RESEARCH_MCP),
        "p2_tools": tool_group(_P2),
    }


def evaluate_persona_day(persona_id: str, *, lifecycle_state: Optional[str], cron_jobs: Optional[int],
                         packets: Iterable[Mapping[str, Any]], now: datetime,
                         consultations: Iterable[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Per-precondition verdict for one persona. ``cron_jobs`` None: not directly observable
    (the BFF has no cron reader); then a consumed cron run for the day is the evidence the job exists."""
    day = trading_day(now)
    mine = [p for p in packets if persona_id in (p.get("persona_ids") or [])]
    day_packets = [p for p in mine if _packet_day(p) == day]
    todays = [p for p in day_packets if (p.get("persona_cycle") or {}).get("phase") == "terminal"]
    packet = _latest(todays)
    cycle = (packet or {}).get("persona_cycle") or {}
    pid_ref = f"persona:{persona_id}"
    pkt_ref = f"packet:{packet['packet_id']}" if packet and packet.get("packet_id") else f"trading_day:{day}"

    checks = []
    checks.append(_result("lifecycle_paper_owner",
                          None if lifecycle_state is None else lifecycle_state in DAILY_CYCLE_STATES,
                          pid_ref + "#lifecycle_state", f"lifecycle_state={lifecycle_state}"))
    if cron_jobs is None:
        inferred = bool(day_packets)
        checks.append(_result("daily_cycle_cron_job", inferred, pid_ref + "#cron",
                              "inferred_from_consumed_cron_run" if inferred else f"no_cron_run_consumed_for_{day}"))
    else:
        checks.append(_result("daily_cycle_cron_job", cron_jobs == 1, pid_ref + "#cron", f"jobs={cron_jobs}"))
    if packet is None:
        failed_today = [p for p in mine if _packet_day(p) == day]
        reason = "cycle_running_or_not_terminal" if failed_today else f"no_terminal_packet_for_{day}"
        checks.append(_result("terminal_packet_today", False, pkt_ref, reason))
    else:
        reason = cycle.get("failure_reason")
        checks.append(_result("terminal_packet_today", not reason, pkt_ref, str(reason or "")[:160]))
    use = cycle.get("tool_use") or {}
    checks.append(_result("memory_read_via_broker", bool(packet) and (use.get("memory_recall_ok") or 0) >= 1,
                          pkt_ref + "#persona_cycle/tool_use",
                          "" if packet else "no_packet"))
    checks.append(_result("proposal_recorded_with_citations",
                          bool(packet) and (use.get("proposals_recorded") or 0) >= 1
                          and _citations_ok(cycle.get("output")),
                          pkt_ref + "#persona_cycle/output", "" if packet else "no_packet"))
    pool = (packet or {}).get("pool_autonomy")
    pool_ok = isinstance(pool, Mapping) and pool.get("status") not in (None, "failed")
    checks.append(_result("pool_cycle_ok", bool(packet) and pool_ok, pkt_ref + "#pool_autonomy",
                          "pool_cycle_not_run" if packet and not isinstance(pool, Mapping)
                          else str((pool or {}).get("reason") or "")[:120]))
    completed = bool(packet) and cycle.get("phase") == "terminal" and not cycle.get("failure_reason")
    checks.append(_result("cycle_health_completed", completed, pkt_ref, "" if completed else "not_completed"))

    # Keep the existing daily health contract independent of capability acceptance.
    controlled = bool(packet and (_is_controlled_or_test_packet(packet)
                                  or (packet.get("producer") or {}).get("channel") == "controlled"))
    capabilities = _tool_capabilities(cycle) if completed and not controlled else {}
    capability_status = "cycle_not_run" if not completed else "controlled" if controlled else "evaluated"
    first = next((c["name"] for c in checks if c["status"] != "passed"), None)
    stamps = []
    for c in consultations:
        try:
            at = datetime.fromisoformat(str(c.get("at")).replace("Z", "+00:00"))
            stamps.append(at if at.tzinfo else at.replace(tzinfo=timezone.utc))
        except (TypeError, ValueError, AttributeError):
            continue
    last = max(stamps, default=None)
    return {"persona_id": persona_id, "trading_day": day, "cycle_day": day, "cycle_due_at_utc": cycle_due_at(day), "passed": first is None,
            "first_failed_precondition": first, "preconditions": checks,
            "capability_status": capability_status, "capabilities": capabilities,
            "capabilities_passed": bool(capabilities) and all(
                v["verdict"] == "passed" and all(t["verdict"] == "passed" for t in v.get("by_tool", {}).values())
                for v in capabilities.values()),
            "last_consultation_at": last.isoformat() if last else None,
            "no_consultation_in_7_days": last is None or last < now - timedelta(days=CONSULT_WINDOW_DAYS)}


_PENDING_LESSON_STATUS = frozenset({
    "skipped", "deferred", "risk_review_unavailable", "risk_review_not_recorded",
    "memory_owner_unavailable", "endorse_refused",
})
_MEETING_TYPE_SLUGS = {
    "pool_evolution_review": "MT-1",
    "optimisation_review": "MT-2",
    "optimization_review": "MT-2",
    "strategy_ideation": "MT-3",
    "performance_attribution_review": "MT-4",
    "regime_interpretation": "MT-5",
    "quarterly_review": "MT-6",
}


def _canonical_meeting_type(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    upper = text.upper()
    if upper in {"MT-1", "MT-2", "MT-3", "MT-4", "MT-5", "MT-6"}:
        return upper
    return _MEETING_TYPE_SLUGS.get(text.lower())


def _is_controlled_or_test_packet(packet: Mapping[str, Any]) -> bool:
    """Controlled/synthetic/test packets must never be counted as new live openings."""
    producer = packet.get("producer") if isinstance(packet.get("producer"), Mapping) else {}
    if producer.get("fabricated") is True:
        return True
    if str(producer.get("channel") or "").lower() in _TEST_SCOPES:
        return True
    return is_probe_or_test_row(packet)


def classify_meeting_origin(meeting: Mapping[str, Any], packets: Iterable[Mapping[str, Any]],
                            registered_persona_ids: Iterable[str]) -> dict[str, Any]:
    """Read-only provenance of one meeting: a registered Persona's own consult_request that opened it and the
    evidence it cited, versus a scheduled trigger, manual/operator or unproven (e.g. replayed) opening.
    Joins only recorded owner facts: the meeting's convened_by and the persona cycle's meeting receipts."""
    mid = meeting.get("meeting_id")
    convened = meeting.get("convened_by") if isinstance(meeting.get("convened_by"), Mapping) else {}
    registered = set(registered_persona_ids)
    out: dict[str, Any] = {"meeting_id": mid, "origin": "unproven", "cites_relevant_evidence": None,
                           "evidence_query": None, "unproven": []}
    if convened.get("kind") != "persona":
        out["origin"] = "manual_or_other"
        out["unproven"].append("no_persona_convener")
        return out
    persona_id = convened.get("id")
    if persona_id not in registered:
        out["unproven"].append("convener_not_a_registered_persona")
        return out
    def norm(value: Any) -> str:
        return " ".join(str(value or "").split())

    items = [i for i in meeting.get("case_file_items") or [] if isinstance(i, Mapping)]
    for packet in packets:
        if persona_id not in (packet.get("persona_ids") or []):
            continue
        cycle = packet.get("persona_cycle") or {}
        meetings = cycle.get("meetings") if isinstance(cycle.get("meetings"), Mapping) else {}
        proposals = (cycle.get("output") or {}).get("proposals") or []
        for req in meetings.get("requests") or []:
            if req.get("meeting_id") != mid or req.get("status") != "meeting_opened":
                continue
            index = req.get("proposal_index")
            proposal = proposals[index] if type(index) is int and 0 <= index < len(proposals) else {}
            if not isinstance(proposal, Mapping) or proposal.get("kind") != "consult_request":
                # A receipt without its matching consult_request proposal is not a model opening.
                out["unproven"].append("no_matching_consult_request_proposal")
                return out
            params = proposal.get("parameters") if isinstance(proposal.get("parameters"), Mapping) else {}
            cited = {*(proposal.get("case_file_item_ids") or []), *(proposal.get("evidence_refs") or [])}
            opened = {str(r.get("item_id") if isinstance(r, Mapping) else r) for r in meeting.get("evidence_refs") or []}
            opened |= {str(i.get("item_id")) for i in items}
            shared = sorted(cited & opened)
            search = meeting.get("evidence_search") if isinstance(meeting.get("evidence_search"), Mapping) else {}
            public_query = norm(search.get("query"))
            queries = sorted({str((i.get("subject_fields") or {}).get("search_query"))
                              for i in items if (i.get("subject_fields") or {}).get("search_query")})
            if public_query and public_query not in queries:
                queries.insert(0, public_query)
            out.update(origin="persona_consult_request", persona_id=persona_id, packet_id=packet.get("packet_id"),
                       citation_delivered=bool(shared), cited_item_ids=shared[:8],
                       evidence_query=queries[0] if queries else None)
            if not shared:
                out["unproven"].append("no_cited_evidence_reached_the_meeting")
            if not queries:
                out["unproven"].append("search_query_not_recorded")
            # Delivery of a citation is not relevance. Relevance stays unproven unless the opening's real
            # question, scope and the cited item's own sourced retrieval all line up; no wording is judged.
            question = norm(params.get("question"))
            req_type = _canonical_meeting_type(params.get("meeting_type"))
            mtg_types = {
                t for t in (
                    meeting.get("meeting_type"),
                    meeting.get("meeting_code"),
                    _canonical_meeting_type(meeting.get("meeting_type")),
                    _canonical_meeting_type(meeting.get("meeting_code")),
                ) if t
            }
            question_checks = {
                "question_recorded_and_asked": bool(question) and norm(meeting.get("topic"))[:len(question)] == question[:500],
                "scope_matches": (not params.get("meeting_type")
                                  or params.get("meeting_type") in mtg_types
                                  or (req_type is not None and req_type in mtg_types))
                                 and (not params.get("subject_ref") or params.get("subject_ref") == meeting.get("subject_ref")),
            }

            # The Persona's own recorded consult_request parameters say which permitted item bears on which
            # question (support/comparator; "unresolved" is not a relevance claim). Each assessed shared item
            # is then judged on its own origin: a search excerpt on its own usable source and the query that
            # retrieved it (an empty/unavailable Search outcome describes Search only), a versioned owner fact
            # on the original owner read. Test-origin material never qualifies. No wording is judged.
            def _same_item_assessed(item_id: Any) -> bool:
                return any(isinstance(a, Mapping) and a.get("item_id") == item_id
                           and a.get("role") in {"support", "comparator"} and bool(norm(a.get("summary")))
                           and (not a.get("question") or norm(a.get("question"))[:200] == question[:200])
                           for a in params.get("evidence_assessments") or [])

            def _item_checks(i: Mapping[str, Any]) -> dict[str, bool]:
                fields = i.get("subject_fields") if isinstance(i.get("subject_fields"), Mapping) else {}
                sourced = bool(i.get("source_owner") and i.get("source_id"))
                tested = "test" in {str(i.get("origin") or "").lower(), str(fields.get("origin") or "").lower()}
                assessed = bool(question) and _same_item_assessed(i.get("item_id"))
                if i.get("kind") == "search_excerpt":
                    used = norm(fields.get("search_query")) or public_query
                    return {"persona_assessed_same_question_and_item": assessed,
                            "cited_item_sourced": sourced and bool(i.get("citations")),
                            "retrieved_with_the_question": bool(question) and question[:200] in used,
                            "not_test_or_unavailable": not tested and search.get("status") in (None, "ok")}
                owner_fact = sourced and i.get("retrieval_mode") in {"owner_read", "owner_link"}
                return {"persona_assessed_same_question_and_item": assessed,
                        "cited_item_sourced": sourced,
                        "retrieved_with_the_question": owner_fact,
                        # An owner row that itself reports unavailable/zero-evidence is not a usable fact.
                        "not_test_or_unavailable": not tested and not fields.get("unavailable_reason")
                        and str(fields.get("status") or "").lower() != "unavailable"}

            candidates = [_item_checks(i) for i in items if i.get("item_id") in shared]
            best = max(candidates, key=lambda c: (all(c.values()), sum(c.values())),
                       default={"persona_assessed_same_question_and_item": False, "cited_item_sourced": False,
                                "retrieved_with_the_question": False, "not_test_or_unavailable": False})
            checks = {**question_checks, **best}
            out["relevance_checks"] = checks
            if all(checks.values()):
                out["cites_relevant_evidence"] = True
            else:
                out["cites_relevant_evidence"] = None
                out["unproven"].append("relevance_unproven:" + ",".join(k for k, v in checks.items() if not v))
            return out
        for entry in meetings.get("convened") or []:
            if entry.get("meeting_id") == mid:
                out.update(origin="scheduled_trigger", persona_id=persona_id, trigger=entry.get("trigger"),
                           packet_id=packet.get("packet_id"))
                out["unproven"].append("not_a_model_proposal")
                return out
    out["unproven"].append("no_matching_persona_cycle_receipt")
    return out


def classify_meeting_initiative(
    persona_id: str,
    packets: Optional[Iterable[Mapping[str, Any]]],
    *,
    meetings: Iterable[Mapping[str, Any]] = (),
    registered_persona_ids: Optional[Iterable[str]] = None,
    baseline_packet_ids: Iterable[str] = (),
    read_error: Optional[str] = None,
) -> dict[str, Any]:
    """Read-only initiative state for one persona:
    - ``genuine_model_receipt``: a live registered Persona consult_request opened a meeting (never a scheduled
      trigger, manual opening, or controlled/test check; historical ``baseline_packet_ids`` preserved separately)
    - ``human_waiting``: no new model meeting opened, and pending ``human_endorsement_required`` lesson candidates
      await operator Trade Journal review
    - ``no_new_occurrence``: cycle/lesson/meeting data is readable and healthy with no new model meeting and no
      human-only lesson wait
    - ``unavailable_data``: required packets, meeting step, or lesson governance data is missing or unreadable
    """
    base_out: dict[str, Any] = {"persona_id": persona_id}
    if read_error or packets is None:
        return {**base_out, "state": "unavailable_data", "reason": str(read_error or "packets_unavailable")[:120]}

    baseline_set = {str(pid) for pid in baseline_packet_ids if pid}
    registered = set(registered_persona_ids) if registered_persona_ids is not None else {persona_id}
    meetings_by_id = {
        str(m.get("meeting_id")): m for m in meetings
        if isinstance(m, Mapping) and m.get("meeting_id")
    }

    mine = [p for p in packets if isinstance(p, Mapping) and persona_id in (p.get("persona_ids") or [])]
    excluded_controlled = sum(1 for p in mine if _is_controlled_or_test_packet(p))
    live = [
        p for p in mine
        if not _is_controlled_or_test_packet(p)
        and (p.get("persona_cycle") or {}).get("phase") == "terminal"
    ]
    preserved_baseline = sum(1 for p in live if str(p.get("packet_id") or "") in baseline_set)
    ordered = sorted(
        live,
        key=lambda p: ((p.get("producer") or {}).get("cron_run_at_ms") or 0,
                       str(p.get("updated_at") or ""),
                       str(p.get("packet_id") or "")),
        reverse=True,
    )
    new_packets = [p for p in ordered if str(p.get("packet_id") or "") not in baseline_set]
    meta = {
        "excluded_controlled_count": excluded_controlled,
        "preserved_baseline_count": preserved_baseline,
        "new_packets_count": len(new_packets),
    }

    if not ordered:
        return {**base_out, "state": "unavailable_data", "reason": "no_terminal_packet", **meta}

    if persona_id in registered:
        for pkt in new_packets:
            cycle = pkt.get("persona_cycle") or {}
            mtgs = cycle.get("meetings") if isinstance(cycle.get("meetings"), Mapping) else {}
            proposals = (cycle.get("output") or {}).get("proposals") or []
            for req in mtgs.get("requests") or []:
                if not isinstance(req, Mapping) or req.get("status") != "meeting_opened" or not req.get("meeting_id"):
                    continue
                idx = req.get("proposal_index")
                prop = proposals[idx] if type(idx) is int and 0 <= idx < len(proposals) else None
                if not isinstance(prop, Mapping) or prop.get("kind") != "consult_request":
                    continue
                mid = str(req["meeting_id"])
                origin_info = None
                if mid in meetings_by_id:
                    origin_info = classify_meeting_origin(meetings_by_id[mid], live, registered)
                    if origin_info.get("origin") != "persona_consult_request":
                        continue
                out: dict[str, Any] = {
                    **base_out,
                    "state": "genuine_model_receipt",
                    "packet_id": pkt.get("packet_id"),
                    "meeting_id": mid,
                    "meeting_type": req.get("meeting_type"),
                    "proposal_index": idx,
                    **meta,
                }
                if req.get("bound_series"):
                    out["bound_series"] = req["bound_series"]
                if origin_info is not None:
                    out["meeting_origin"] = origin_info
                return out

    latest = new_packets[0] if new_packets else ordered[0]
    cycle = latest.get("persona_cycle") or {}
    pkt_id = latest.get("packet_id")
    if cycle.get("failure_reason"):
        return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                "reason": str(cycle["failure_reason"])[:120], **meta}

    mtgs = cycle.get("meetings")
    if not isinstance(mtgs, Mapping):
        return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                "reason": "meetings_record_missing", **meta}
    if mtgs.get("status") in {"unavailable", "not_run"} or mtgs.get("error"):
        return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                "reason": str(mtgs.get("reason") or mtgs.get("error") or mtgs.get("status"))[:120], **meta}
    if not isinstance(mtgs.get("requests"), list) or not isinstance(mtgs.get("convened"), list):
        return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                "reason": "meetings_record_malformed", **meta}

    lg = cycle.get("lesson_governance")
    obs = cycle.get("observe_bundle")
    waiting = obs.get("lesson_endorsement_waiting") if isinstance(obs, Mapping) else None

    human_ids: list[str] = []
    pending_count = 0
    other_pending = 0
    if lg is not None:
        if not isinstance(lg, Mapping):
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": "lesson_governance_malformed", **meta}
        if lg.get("status") != "completed":
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": str(lg.get("reason") or "lesson_governance_unavailable")[:120], **meta}
        results = lg.get("results")
        if not isinstance(results, list) or any(not isinstance(r, Mapping) for r in results):
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": "lesson_governance_results_malformed", **meta}
        pending_rows = [
            r for r in results
            if r.get("status") in _PENDING_LESSON_STATUS and r.get("reason") != "foreign_candidate"
        ]
        pending_count = len(pending_rows)
        human_ids = sorted(
            str(r["lesson_candidate_id"]) for r in pending_rows
            if r.get("reason") == "human_endorsement_required" and r.get("lesson_candidate_id")
        )
        human_count = sum(1 for r in pending_rows if r.get("reason") == "human_endorsement_required")
        other_pending = pending_count - human_count
    else:
        if any(
            isinstance(n, Mapping) and n.get("meeting_type") == "MT-2" and n.get("reason") == "pending_lesson_count_unavailable"
            for n in (mtgs.get("not_fired") or [])
        ):
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": "pending_lesson_count_unavailable", **meta}
        if waiting is None:
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": "lesson_governance_missing", **meta}
        if not isinstance(waiting, Mapping):
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": "lesson_waiting_malformed", **meta}
        if waiting.get("status") == "unavailable":
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": str(waiting.get("reason") or "lesson_governance_unavailable")[:120], **meta}
        raw_human = waiting.get("human_endorsement_required_count")
        raw_pending = waiting.get("pending_count")
        if type(raw_human) is not int or raw_human < 0:
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": "lesson_waiting_malformed", **meta}
        if raw_pending is not None and (type(raw_pending) is not int or raw_pending < 0):
            return {**base_out, "state": "unavailable_data", "packet_id": pkt_id,
                    "reason": "lesson_waiting_malformed", **meta}
        human_count = raw_human
        pending_count = raw_pending if raw_pending is not None else human_count
        other_pending = max(0, pending_count - human_count)
        raw_ids = waiting.get("human_endorsement_candidate_ids") or waiting.get("candidate_ids") or []
        human_ids = [str(cid) for cid in raw_ids if cid][:8] if isinstance(raw_ids, list) else []

    if human_count > 0:
        return {
            **base_out,
            "state": "human_waiting",
            "packet_id": pkt_id,
            "pending_count": pending_count,
            "human_endorsement_required_count": human_count,
            "other_pending_count": other_pending,
            "candidate_ids": human_ids[:8],
            "next_action": "operator_trade_journal_review",
            **meta,
        }

    proposals = (cycle.get("output") or {}).get("proposals") or []
    scheduled = [
        {"meeting_type": c.get("meeting_type"), "trigger": c.get("trigger"), "meeting_id": c.get("meeting_id")}
        for c in (mtgs.get("convened") or [])
        if isinstance(c, Mapping)
    ]
    return {
        **base_out,
        "state": "no_new_occurrence",
        "packet_id": pkt_id,
        "proposal_kinds": [p.get("kind") for p in proposals if isinstance(p, Mapping) and p.get("kind")],
        "scheduled_triggers": scheduled,
        **meta,
    }


def aggregate(results: list[dict[str, Any]], left_out: Optional[list] = None) -> dict[str, Any]:
    ok = bool(results) and all(r["passed"] for r in results)
    days = {r.get("cycle_day") for r in results if r.get("cycle_day")}
    return {"verdict": "passed" if ok else "failed", "personas": results,
            "capabilities_passed": bool(results) and all(r.get("capabilities_passed") is True for r in results),
            "cycle_day": min(days) if days else None,
            "cycle_due_at_utc": cycle_due_at(min(days)) if days else None,
            "reason": None if results else "no_active_trading_persona",
            "left_out_count": len(left_out or []), "left_out": list(left_out or [])}


class ProbeHttpError(Exception):
    """Carries only a safe reason (never a body or header)."""


def _call(request: urllib.request.Request, kind: str) -> Any:
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - operator-supplied BFF URL
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise ProbeHttpError(f"{kind}_failed:{exc.code}") from None
    except Exception as exc:
        raise ProbeHttpError(f"{kind}_failed:{type(exc).__name__}") from None


def _login(base: str, client_id: str, client_secret: str) -> str:
    """Read-only viewer dev-login exchange (same as the other hosted workflows); token stays in memory."""
    body = json.dumps({"grant_type": "client_credentials", "client_id": client_id,
                       "client_secret": client_secret}).encode()
    request = urllib.request.Request(base.rstrip("/") + "/bff/auth/dev-login", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
    token = str((_call(request, "auth") or {}).get("access_token") or "")
    if not token:
        raise ProbeHttpError("auth_failed:no_access_token")
    return token


def _get(base: str, path: str, token: str) -> Any:
    request = urllib.request.Request(base.rstrip("/") + path, method="GET",
                                     headers={"Authorization": "Bearer " + token} if token else {})
    return _call(request, "read")


def meeting_origins(fetch, meeting_ids: Iterable[str], registered: Iterable[str]) -> list[dict[str, Any]]:
    """Read-only: join each named meeting to the registered Personas' own recorded cycle receipts."""
    from urllib.parse import quote
    registered = list(registered)
    rows = []
    packets: Optional[list] = None
    for meeting_id in meeting_ids:
        try:
            meeting = fetch("/bff/management/meetings/" + quote(str(meeting_id), safe=""))
            meeting = meeting.get("data") if isinstance(meeting.get("data"), Mapping) else meeting
            if packets is None:
                listing = fetch("/bff/ooda/packets?page_size=200")
                packets = listing.get("items") or listing.get("data") or []
        except Exception as exc:  # unreadable is reported, never promoted
            rows.append({"meeting_id": meeting_id, "origin": "unproven", "cites_relevant_evidence": None,
                         "unproven": ["read_failed:" + type(exc).__name__]})
            continue
        rows.append(classify_meeting_origin(meeting, packets, registered))
    return rows


def meeting_initiative(
    fetch,
    persona_ids: Iterable[str],
    *,
    registered: Optional[Iterable[str]] = None,
    baseline_packet_ids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Read-only: classify each persona's meeting-initiative state from existing BFF GETs only."""
    from urllib.parse import quote
    pids = [str(p) for p in persona_ids if p]
    reg = list(registered) if registered is not None else pids
    try:
        listing = fetch("/bff/ooda/packets?page_size=200")
        if not isinstance(listing, Mapping):
            raise ValueError("packets_payload_malformed")
        raw_packets = listing.get("items") if "items" in listing else listing.get("data")
        if not isinstance(raw_packets, list):
            raise ValueError("packets_payload_malformed")
        packets = raw_packets
    except Exception as exc:
        return [
            classify_meeting_initiative(pid, None, read_error="read_failed:" + type(exc).__name__)
            for pid in pids
        ]
    rows: list[dict[str, Any]] = []
    for pid in pids:
        row = classify_meeting_initiative(
            pid, packets, registered_persona_ids=reg, baseline_packet_ids=baseline_packet_ids
        )
        if row.get("state") == "genuine_model_receipt" and row.get("meeting_id"):
            try:
                meeting = fetch("/bff/management/meetings/" + quote(str(row["meeting_id"]), safe=""))
                meeting = meeting.get("data") if isinstance(meeting.get("data"), Mapping) else meeting
                row = classify_meeting_initiative(
                    pid, packets, meetings=[meeting], registered_persona_ids=reg,
                    baseline_packet_ids=baseline_packet_ids,
                )
            except Exception as exc:
                row["meeting_detail_unavailable"] = "read_failed:" + type(exc).__name__
        rows.append(row)
    return rows


def run(
    fetch,
    now: Optional[datetime] = None,
    meeting_ids: Iterable[str] = (),
    *,
    include_meeting_initiative: bool = False,
    baseline_packet_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """``fetch(path)`` performs a GET and returns decoded JSON; the probe issues no other verb."""
    now = now or datetime.now(timezone.utc)
    listing = fetch("/bff/personas?page_size=200")
    items = listing.get("items") or listing.get("data") or []
    trading, left_out = partition_personas(items)  # the controller's own conditions, read from its source
    results = []
    for p in trading:
        pid = p.get("persona_id") or p.get("id")
        state = _first(p, "owner_lifecycle_state", "ownerLifecycleState")
        if state not in DAILY_CYCLE_STATES:  # first precondition fails; later ones need no read
            base = evaluate_persona_day(pid, lifecycle_state=state, cron_jobs=None, packets=[], now=now)
            results.append(base)
            continue
        detail = fetch(f"/bff/personas/{pid}")
        day_status = ((detail.get("data") or {}).get("personaCycle") or {}).get("dayStatus")
        results.append(day_status if isinstance(day_status, dict) and "preconditions" in day_status else
                       {"persona_id": pid, "passed": False, "first_failed_precondition": "terminal_packet_today",
                        "preconditions": [], "reason": "day_status_unavailable"})
    report = aggregate(results, left_out)
    all_registered = [p.get("persona_id") or p.get("id") for p in items]
    ids = [m for m in meeting_ids if m]
    if ids:  # a separate, read-only section; unproven origin never changes the daily-cycle verdict
        report["meeting_origins"] = meeting_origins(fetch, ids, all_registered)
    if include_meeting_initiative:
        # Read-only initiative classification: never forces any pilot to open a meeting or alters verdict.
        report["meeting_initiative"] = meeting_initiative(
            fetch,
            [p.get("persona_id") or p.get("id") for p in trading],
            registered=all_registered,
            baseline_packet_ids=baseline_packet_ids,
        )
    return report


def _fail(reason: str) -> int:
    print(json.dumps({"verdict": "failed", "reason": reason}))
    return 1


def main() -> int:
    base = os.environ.get("ACCEPTANCE_BFF_URL", "").strip()
    if not base:
        print("skipped: ACCEPTANCE_BFF_URL not set")
        return 77
    client_id = os.environ.get("ACCEPTANCE_VIEWER_CLIENT_ID", "").strip()
    client_secret = os.environ.get("ACCEPTANCE_VIEWER_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        return _fail("credential_missing:viewer_client")  # never green, never skipped
    try:
        token = _login(base, client_id, client_secret)
        include_init = os.environ.get("ACCEPTANCE_MEETING_INITIATIVE", "").strip().lower() in {"1", "true", "yes"}
        baseline_ids = os.environ.get("ACCEPTANCE_BASELINE_PACKET_IDS", "").replace(",", " ").split()
        report = run(lambda path: _get(base, path, token),
                     meeting_ids=os.environ.get("ACCEPTANCE_MEETING_IDS", "").replace(",", " ").split(),
                     include_meeting_initiative=include_init,
                     baseline_packet_ids=baseline_ids)
    except ProbeHttpError as exc:
        return _fail(str(exc))
    except Exception as exc:  # never echo bodies or headers
        return _fail("read_failed:" + type(exc).__name__)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["verdict"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
