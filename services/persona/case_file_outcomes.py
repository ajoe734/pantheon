"""Persona-owned outcome review of cited case-file lessons, paper only.

Reconciles the existing persisted cycle packets, with no model or second
scheduler. Paired utility is the sum of net-of-costs daily returns under the
frozen before/after pool weights. This measures the decision, not causal credit
for an individual lesson. Unsupported/staged decisions remain confounded.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import date, datetime, timedelta, timezone
from heapq import nsmallest
from typing import Callable
from urllib.parse import quote

from services.knowledge import case_file as case_files
from services.persona.persona_cycle_controller import (
    CASE_FILE_DECISION_TYPE, PersonaCycleController, _shown_tool_experience_refs, read_packets,
)

STATE_KEY = "case_file_outcomes"
OBSERVATION_TRADING_DAYS = 10
MISSING_OUTCOME_DEADLINE_DAYS = 30
CRITERION = "frozen_pool_net_of_costs_daily_return_sum"
ACTOR = "persona-svc"
DELIVERY_LIMIT = 5
BINDING_INVALID = "case_file_binding_invalid"


def _time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("outcome_timestamp_requires_utc")
    return parsed


def _id(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _is_memory_entry(item):
    # Knowledge._memory_item also supplies institutional negative history.
    # The controller's candidate facts have the same owner, but no entry.
    return (item.get("source_owner") == "memory" and bool(item.get("source_id"))
            and (item.get("group") == "lessons"
                 or (item.get("group") == "similar_history" and item.get("memory_layer") == "negative_memory")))


def _experience_citations_bound(packet, index, case, row, extra):
    """Only the final proposal at this index can use this packet's shown prefix."""
    def conflicts(source):
        return any(source.get(key, row[key]) != row[key] for key in ("persona_id", "tenant_id"))

    cycle = packet["persona_cycle"]
    decision = cycle["decisions"][index]
    observe = cycle.get("observe_bundle")
    output = cycle.get("output")
    proposals = output.get("proposals") if isinstance(output, dict) else None
    if (packet.get("packet_id") != row["packet_id"] or not isinstance(observe, dict)
            or observe.get("persona_id") != row["persona_id"] or observe.get("tenant_id") != row["tenant_id"]
            or not isinstance(proposals, list) or index >= len(proposals)):
        return False
    proposal = proposals[index]
    if (not isinstance(proposal, dict) or not isinstance(decision.get("kind"), str) or not decision["kind"]
            or proposal.get("kind") != decision["kind"]
            or proposal.get("case_file_item_ids") != decision["cited_case_file_item_ids"]
            or proposal.get("none_applicable_reason") or decision.get("none_applicable_reason")
            or conflicts(decision) or conflicts(proposal)):
        return False
    # A revision can retain draft citations. Cut metadata alone never proves a turn.
    experiences = observe.get("tool_experiences")
    if not isinstance(experiences, list) or not experiences:
        return False
    removed = len(experiences)
    prefixes = ("", "revision_") if "revision_turn" in cycle else ("",)
    for prefix in prefixes:
        turn = cycle.get(prefix + "turn")
        cuts = cycle.get(prefix + "advisory_cuts", {})
        if (not isinstance(turn, dict) or turn.get("status") != "completed"
                or turn.get("persona_id") != row["persona_id"] or not isinstance(cuts, dict)
                or turn.get("tenant_id", row["tenant_id"]) != row["tenant_id"]):
            return False
        cut = cuts.get("tool_experiences", {"removed": 0})
        count = cut.get("removed") if isinstance(cut, dict) else None
        if type(count) is not int or not 0 <= count <= len(experiences):
            return False
        removed = min(removed, count)
    if not extra <= _shown_tool_experience_refs(observe, removed):
        return False
    for item in experiences[:len(experiences) - removed]:
        if (isinstance(item, dict) and isinstance(item.get("canonical_ref"), str)
                and item["canonical_ref"] in extra and conflicts(item)):
            return False
    # The legacy row retained the content-addressed id, not a separate digest.
    digest = case_files._digest({k: v for k, v in case.items() if k not in {"case_file_id", "digest"}})
    expected_type = CASE_FILE_DECISION_TYPE.get(decision["kind"])
    scope = "proposal" if expected_type else "cycle"
    return (case.get("digest") == digest
            and case.get("case_file_id") == row["case_file_id"] == "casefile-" + digest[:24]
            and decision.get("case_file_scope", scope) == scope
            and decision.get("case_file_decision_type", expected_type) == expected_type
            and (not expected_type or case["subject"].get("decision_type") == expected_type))


def _repair_targets(state):
    # Original packets can expire. Their persisted citation ids retain the
    # group and kind even if a candidate and a real entry shared a source id.
    def without_statuses(ids):
        return [i for i in ids if not i.startswith("facts:lesson_candidate_status:")]

    outbox = state["outbox"]
    for identity, row in state["decisions"].items():
        if row["status"] == "observed" and outbox.get(identity, {}).get("status") != "pending":
            continue
        for lesson in row["lessons"]:
            lesson["item_ids"] = without_statuses(lesson["item_ids"])
        row["lessons"] = [lesson for lesson in row["lessons"] if lesson["item_ids"]]
    for identity, intent in list(outbox.items()):
        if intent["status"] == "delivered":
            continue  # retain the exact payload and receipt
        payload = intent["payload"]
        for mark in payload["marks"]:
            detail = mark["mark"]
            detail["cited_item_ids"] = without_statuses(detail["cited_item_ids"])
        payload["marks"] = [m for m in payload["marks"] if m["mark"]["cited_item_ids"]]
        if not payload["marks"]:
            del outbox[identity]


class CaseFileOutcomes:
    def __init__(self, persona_owner, pool_store, *, now: Callable = lambda: datetime.now(timezone.utc), sender=None):
        self.personas, self.pool, self.now = persona_owner, pool_store, now
        self.sender = sender or self._send

    def _mutate(self, persona_id, reduce):
        from services.persona.write_owner import PersonaConcurrentUpdate
        for _ in range(4):
            result = {}
            def update(persona):
                if persona.lifecycle_state != "paper_owner" or persona.status != "active" or not persona.tenant_id:
                    raise ValueError("active_paper_owner_required")
                stored = persona.metadata.get(STATE_KEY)
                state = copy.deepcopy(stored or {"decisions": {}, "outbox": {}})
                result.update(reduce(persona, state))
                if stored is None and not state["decisions"] and not state["outbox"]:
                    return {}  # never create an empty state row
                return {STATE_KEY: state}
            try:
                self.personas.try_metadata_cas(persona_id, guard=lambda p: True,
                                              metadata_updates=update, actor_id=ACTOR,
                                              skip_unchanged=True)
                return result
            except PersonaConcurrentUpdate:
                continue
        raise ValueError("concurrent_case_file_outcome_update")

    @staticmethod
    def _owned(packet, persona):
        return (packet.get("tenant_id") == persona.tenant_id and packet.get("persona_ids") == [persona.persona_id]
                and packet.get("environment") == "paper"
                and packet.get("persona_cycle", {}).get("phase") == "terminal")

    def reconcile(self, persona_id: str, packets: dict) -> dict:
        """Capture cited ids before evaluation; freeze one result and retry its delivery."""
        def reduce(persona, state):
            _repair_targets(state)
            owned = {pid: p for pid, p in packets.items() if self._owned(p, persona)}
            for pid, packet in owned.items():
                cycle = packet["persona_cycle"]
                for index, decision in enumerate(cycle.get("decisions") or []):
                    cited = list(dict.fromkeys(decision.get("cited_case_file_item_ids") or []))
                    if not cited:
                        continue
                    identity = "case-decision-" + _id([persona.tenant_id, persona_id, pid, index])
                    prior = state["decisions"].get(identity)
                    if prior is not None and (prior["status"] != "pending" or BINDING_INVALID not in prior["checks"]
                                              or identity in state["outbox"]):
                        continue
                    case = (cycle.get("case_files") or {}).get(decision.get("case_file_id")) or {}
                    items = {i["item_id"]: i for g in case.get("groups", {}).values() for i in g["items"]}
                    lessons = {}
                    for item_id in cited:
                        item = items.get(item_id) or {}
                        if _is_memory_entry(item):
                            layer = "institutional" if item.get("memory_layer") in {"institutional", "negative_memory"} else "persona"
                            target = lessons.setdefault((layer, item["source_id"]), [])
                            target.append(item_id)
                    row = {"decision_id": identity, "packet_id": pid, "case_file_id": decision.get("case_file_id"),
                           "persona_id": persona_id, "tenant_id": persona.tenant_id,
                           "cited_item_ids": cited, "lessons": [{"layer": k[0], "entry_id": k[1], "item_ids": v}
                                                                for k, v in lessons.items()],
                           "decided_at": packet["created_at"], "criterion": CRITERION,
                           "window_trading_days": OBSERVATION_TRADING_DAYS, "status": "pending",
                           "harness_version": cycle.get("harness_version"), "checks": []}
                    subject = case.get("subject") or {}
                    extra = set(cited) - items.keys()
                    if (not case.get("digest") or case["digest"] != decision.get("case_file_digest")
                            or subject.get("tenant_id") != persona.tenant_id or subject.get("persona_id") != persona_id
                            or (extra and not _experience_citations_bound(packet, index, case, row, extra))):
                        row["checks"].append(BINDING_INVALID)
                    if prior is not None and (not extra or row["checks"]):
                        continue
                    before = (cycle.get("observe_bundle") or {}).get("pool") or {}
                    receipt = (cycle.get("risk_result") or {}).get("receipt_ref", "")
                    row["owner_receipt"] = receipt
                    if prior is None and receipt and any(r.get("owner_receipt") == receipt for r in state["decisions"].values()):
                        # Several agent proposals may cite the same risk action.
                        # They are not independent measured decision outcomes.
                        row["checks"].append("owner_decision_already_attributed")
                    # Bind to the exact owner version, never whatever pool happens to be current.
                    prefix = f"/api/personas/{quote(persona_id, safe='')}/strategy-pool/versions/"
                    try:
                        if not receipt.startswith(prefix):
                            raise ValueError("risk_receipt_missing")
                        after = self.pool.version(persona_id, persona.tenant_id, int(receipt[len(prefix):]))
                        canonical_before = self.pool.version(persona_id, persona.tenant_id, before["pool_version"])
                        if (before != canonical_before or after["pool_version"] != before["pool_version"] + 1
                                or after.get("decision", {}).get("status") != "applied"
                                or decision.get("status") != "deterministic_risk_only"
                                or decision.get("kind") not in {"remove", "reweight"}):
                            raise ValueError("decision_not_applied_by_owner")
                        row.update(before=canonical_before, after=after)
                    except (ValueError, KeyError, TypeError):
                        row["checks"].append("applied_pool_decision_unavailable")
                    if prior is not None:
                        # Compare all frozen fields, including lessons and pool versions.
                        # Never replace the snapshot or discard an independent check.
                        if ({**row, "checks": prior["checks"]} == prior
                                and all(check in prior["checks"] for check in row["checks"])):
                            prior["checks"].remove(BINDING_INVALID)
                        continue
                    state["decisions"][identity] = row
            for identity, row in state["decisions"].items():
                if row["status"] == "observed":
                    continue
                result = self._evaluate(row, owned)
                if result is None:
                    continue
                row.update(status="observed", **result)
                marks = [{"entry_id": lesson["entry_id"], "layer": lesson["layer"], "mark": {
                    "decision_id": identity, "case_file_id": row["case_file_id"],
                    "cited_item_ids": lesson["item_ids"], "outcome": result["outcome"],
                    "reason": result["reason"], "evidence_refs": result["evidence_refs"],
                    "window_end": result["window_end"]}} for lesson in row["lessons"]]
                if marks:
                    state["outbox"][identity] = {"status": "pending", "attempts": 0, "payload": {
                        "source_event_type": "case_file_usefulness", "source_event_id": identity,
                        "write_authority": ACTOR, "tenant_id": persona.tenant_id,
                        "sponsor_persona_id": persona_id, "marks": marks}}
            return {"decisions": copy.deepcopy(state["decisions"])}
        result = self._mutate(persona_id, reduce)
        result["delivery"] = self.deliver(persona_id)
        return result

    def _evaluate(self, row, packets):
        decided = _time(row["decided_at"])
        future = sorted((p for p in packets.values() if decided < _time(p["created_at"]) <= self.now()),
                        key=lambda p: (p["created_at"], p["packet_id"]))
        # Calendar comes from owner-reported trading dates, never inferred weekdays.
        calendar = set()
        for packet in future:
            for observation in packet["persona_cycle"].get("observe_bundle", {}).get("observations", []):
                try:
                    day = date.fromisoformat(observation["date"])
                    if observation.get("source_ref") and decided.date() < day <= _time(packet["created_at"]).date():
                        calendar.add(day.isoformat())
                except (KeyError, TypeError, ValueError):
                    continue
        dates = sorted(calendar)
        if len(dates) < row["window_trading_days"] and self.now() < decided + timedelta(days=MISSING_OUTCOME_DEADLINE_DAYS):
            return None
        days = dates[:row["window_trading_days"]]
        reasons = list(row["checks"])
        refs = [row["packet_id"]]
        if len(days) < row["window_trading_days"]:
            reasons.append("outcome_window_missing")
        # Freeze the earliest packet that reports the end of the first window.
        snapshot = next((p for p in future if days and any(o.get("date") == days[-1] and o.get("source_ref")
                        for o in p["persona_cycle"].get("observe_bundle", {}).get("observations", []))), None)
        delta = None
        if snapshot is None:
            reasons.append("paired_outcome_missing")
        else:
            refs.append(snapshot["packet_id"])
            bundle = snapshot["persona_cycle"].get("observe_bundle", {})
            window_packets = [p for p in future if p["created_at"] <= snapshot["created_at"]]
            if (bundle.get("persona_id") != row["persona_id"]
                    or bundle.get("unavailable") or bundle.get("incident_refs")
                    or bundle.get("incidents", {}).get("status") != "observed"
                    or snapshot["persona_cycle"].get("harness_version") != row["harness_version"]
                    or bundle.get("confounders")):
                reasons.append("outcome_confounded_or_unresolved")
            if any(p["persona_cycle"].get("harness_version") != row["harness_version"]
                   or p["persona_cycle"].get("observe_bundle", {}).get("incident_refs")
                   or p["persona_cycle"].get("observe_bundle", {}).get("confounders")
                   for p in window_packets):
                reasons.append("intervening_window_confounder")
            if not reasons:
                try:
                    from services.control_plane.persona.pool_policy import dated_series
                    before, after = row["before"]["members"], row["after"]["members"]
                    members = {m["artifact_ref"]: m for m in before + after if m["stage"] != "removed" and m["risk_weight"] > 0}
                    series = {ref: dated_series(bundle.get("books", {}).get(ref), member["checksum"])
                              for ref, member in members.items()}
                    refs += sorted({bundle["books"][ref]["source_ref"] for ref in members})
                    def utility(pool):
                        return sum(m["risk_weight"] * series[m["artifact_ref"]][day] for m in pool
                                   if m["stage"] != "removed" and m["risk_weight"] > 0 for day in days)
                    delta = utility(after) - utility(before)
                    if not math.isfinite(delta):
                        raise ValueError("paired_utility_not_finite")
                except (ValueError, KeyError, TypeError):
                    reasons.append("paired_virtual_book_missing_or_invalid")
        outcome = "confounded" if reasons else "helped" if delta > 0 else "hurt" if delta < 0 else "no_effect"
        return {"outcome": outcome, "delta": None if reasons else delta,
                "reason": ";".join(sorted(set(reasons))) if reasons else CRITERION,
                "evidence_refs": refs, "window_end": days[-1] if days else self.now().date().isoformat()}

    def deliver(self, persona_id, *, limit=DELIVERY_LIMIT):
        state = self.personas.get(persona_id).metadata.get(STATE_KEY, {})
        report = []
        # Reach past four first-time refusals and rotate subsequent retries
        # using the persisted attempt count, independent of JSON key order.
        pending = ((key, value) for key, value in state.get("outbox", {}).items() if value["status"] != "delivered")
        for identity, intent in nsmallest(limit, pending, key=lambda pair: pair[1]["attempts"]):
            try:
                receipt = self.sender(copy.deepcopy(intent["payload"]))
                expected = [(m["entry_id"], m["layer"], m["mark"]["decision_id"], m["mark"]["outcome"])
                            for m in intent["payload"]["marks"]]
                actual = [(m["entry_id"], m["layer"], m["decision_id"], m["outcome"]) for m in receipt.get("marks", [])]
                if (actual != expected or receipt.get("source_event_id") != identity
                        or receipt.get("sponsor_persona_id") != persona_id
                        or receipt.get("source_event_type") != "case_file_usefulness"):
                    raise ValueError("usefulness_receipt_binding_mismatch")
                error = None
            except Exception as exc:
                receipt, error = None, type(exc).__name__
            def update(persona, current):
                stored = current["outbox"][identity]
                if stored["status"] != "delivered":
                    stored.update(status="pending" if error else "delivered", error=error,
                                  receipt=receipt, attempts=stored["attempts"] + 1)
                return {"status": stored["status"], "decision_id": identity}
            report.append(self._mutate(persona_id, update))
        return report

    @staticmethod
    def _send(payload):
        # Uses existing configured Persona -> Memory credentials; never mints one.
        from services.persona.harness_adoption import HarnessAdoption
        return HarnessAdoption._send("memory", payload)


class OutcomeTrackingController(PersonaCycleController):
    """Same cron reconciliation entry point, followed by bounded owner review."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes = CaseFileOutcomes(self.owners.persona_owner, self.owners.pool_store)

    def reconcile_once(self):
        report = super().reconcile_once()
        packets = read_packets(self.path)
        for persona in self.owners.personas():
            if persona.get("lifecycle_state") == "paper_owner" and persona.get("status", "active") == "active":
                try:
                    result = self.outcomes.reconcile(persona["persona_id"], packets)
                    if any(d["status"] == "pending" for d in result["delivery"]):
                        raise ValueError("memory_usefulness_delivery_pending")
                except Exception as exc:
                    report["failures"].append({"persona_id": persona["persona_id"],
                                               "reason": "case_file_outcome:" + type(exc).__name__})
        return report
