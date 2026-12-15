"""Offline W4 receipt check. See the task evidence manifest for the GET and JSONL sources.

Each directory holds one decision and its unmodified owner readbacks. No network,
worker ticks, store construction or writes. A rejected child can prove OOS judgement.
Exit 0 requires both independent witnesses. Missing or ambiguous proof exits 1.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, timezone
from pathlib import Path

from services.control_plane.persona.persona_strategy_pool import SCHEMA_VERSION, canonical_digest
from services.evolution import auto_consumer as auto
from services.evolution.approved_baselines import resolve_member_baseline
from services.evolution.decay_monitor import MAX_WINDOWS
from services.evolution.dispatch_outbox import immutable_decision_fingerprint
from services.evolution.pool_evolution_scheduler import VARIANTS, proposal

WORKER = "evolution-dispatch-worker"


class Pending(ValueError):
    """Only fixed diagnostic labels are returned, never input contents."""


def require(condition, reason):
    if not condition:
        raise Pending(reason)


def identifier(value):
    require(isinstance(value, str) and value.strip() and value == value.strip(), "missing_identifier")
    return value


def number(value):
    require(type(value) in (float, int) and math.isfinite(value), "invalid_metric")
    return value


def instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.utcoffset() is not None and parsed <= datetime.now(timezone.utc), "invalid_time")
    # Evolution and Research store seconds. The scheduler and Persona also emit fractions.
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def pairs(items):
    obj = dict(items)
    require(len(items) == len(obj), "duplicate_key")
    return obj


def read(root, name):
    path = root / name
    require(path.is_file(), "missing_" + name)
    raw = path.read_text(encoding="utf-8")
    if name.endswith(".jsonl"):
        require(raw.endswith("\n"), "incomplete_" + name)
        return [json.loads(line, object_pairs_hook=pairs) for line in raw.splitlines()]
    result = json.loads(raw, object_pairs_hook=pairs)
    require(isinstance(result, dict) and not result.get("truncated"), "incomplete_" + name)
    return result


def match(row, **expected):
    for key, value in expected.items():
        require(key in row and type(row[key]) is type(value) and row[key] == value, "mismatch_" + key)


def members(pool):
    rows = pool["members"]
    require(isinstance(rows, list) and rows, "empty_pool")
    indexed = {identifier(m["artifact_ref"]): m for m in rows}
    require(len(indexed) == len(rows), "duplicate_member")
    return indexed


def publication(pool, history, tenant, persona, version):
    match(pool, schema_version=SCHEMA_VERSION, tenant_id=tenant, persona_id=persona, pool_version=version)
    require(type(version) is int and version > 0, "invalid_pool_version")
    match(pool, digest=canonical_digest({k: v for k, v in pool.items() if k != "digest"}))
    match(history, tenant_id=tenant, persona_id=persona)
    published = history["published"][str(version)]
    match(published, status="published", pool_version=version, pool_digest=canonical_digest(pool))
    identifier(published["envelope_artifact_id"])
    identifier(published["envelope_version"])
    require(instant(pool["created_at"]) <= instant(published["published_at"]), "pool_publication_time")
    live = {ref: m for ref, m in members(pool).items() if m["stage"] != "removed"}
    pins = published["members"]
    require(isinstance(pins, list) and len(pins) == len(live)
            and {p["artifact_ref"] for p in pins} == set(live), "incomplete_publication")
    for pin in pins:
        m = live[pin["artifact_ref"]]
        match(pin, checksum=m["checksum"], joined_at=m["joined_at"], stage=m["stage"])
    return published


def baseline(entry, tenant, persona, ref, checksum):
    match(entry, owner_tenant=tenant, registry_id=ref, checksum=checksum, artifact_state="approved")
    match(entry["metadata"], persona_id=persona)
    artifact = entry["metadata"]["strategy_artifact"]
    match(artifact, version=identifier(entry["version"]))
    result = resolve_member_baseline(tenant_id=tenant, persona_id=persona, artifact_ref=ref,
                                     checksum=checksum, entry=entry)
    require(result["status"] == "approved", "unverified_registry_baseline")
    return result


class Snapshot:
    """Replay the pure auto gate against the exact pre-action owner snapshot."""

    def __init__(self, root, tenant, persona, retirement):
        self.root = root
        self.decision = d = read(root, "decision.json")
        self.pool = pool = read(root, "pool.json")
        self.history = read(root, "history.json")["data"]
        self.entry = entry = read(root, "parent.json")["entry"]
        self.events = read(root, "events.jsonl")
        self.ref = ref = identifier(d["target_id"])
        self.did = identifier(d["decision_id"])
        self.version = d["metadata"]["pool_member"]["pool_version"]
        self.before = publication(pool, self.history, tenant, persona, self.version)
        self.member = member = members(pool)[ref]
        match(member, stage="active", baseline_ref=identifier(entry["approval_decision_id"]))
        self.base = baseline(entry, tenant, persona, ref, identifier(member["checksum"]))
        meta = entry["metadata"]
        self.artifact = meta["strategy_artifact"]
        self.family = identifier(self.artifact["strategy_id"])
        demand = identifier(meta["demand_ref"])
        match(meta, tenant_id=tenant, execution_context="paper")
        match(entry["evaluation_summary"], demand_ref=demand, persona_id=persona,
              template_id=identifier(meta["template_id"]), family_id=identifier(meta["family_id"]))
        if member.get("demand_ref") is not None:
            match(member, demand_ref=demand)
        lineage = self.artifact["lineage"]
        identifier(lineage["source_strategy_spec_id"])
        require(isinstance(lineage["source_run_ids"], list) and demand in lineage["source_run_ids"],
                "unbound_discovery_demand")
        pin = next(p for p in self.before["members"] if p["artifact_ref"] == ref)
        match(pin, version=entry["version"], virtual_only=False)
        require(instant(member["joined_at"]) <= instant(pool["created_at"])
                and instant(self.before["published_at"]) <= instant(d["created_at"]), "proposal_time")
        self.kind = self.artifact["strategy_logic"]["kind"]
        self.action = "retire" if retirement else ("mutate" if self.kind == auto.FACTOR_RULE_KIND else "retrain")
        self.check_proposal(retirement)
        self.check_gate(retirement)

    def resolve(self, decision):
        return dict(tenant_id=self.pool["tenant_id"], persona_id=self.pool["persona_id"],
                    artifact_id=self.ref, strategy_kind=self.kind, stage="paper",
                    pool_member=self.member, pool_version=self.version)

    def check_proposal(self, retirement):
        d = self.decision
        period = "decay"
        if not retirement:
            period = d["rationale"].split()[-1]
            year, week = period.removeprefix("week:").split("-")
            monday = date.fromisocalendar(int(year), int(week), 1)
            require(period == f"week:{int(year)}-{int(week)}" and monday <= instant(d["created_at"]).date()
                    and monday.toordinal() + 6 > instant(self.member["joined_at"]).date(), "invalid_week")
        body = proposal(self.pool, self.member, self.entry, self.action, period)
        if retirement:
            body["metadata"].update(self.decay())
        # Scheduler emits this only after proposal creation succeeds. Evolution
        # expands EvidenceRef with storage_ref/note in its GET representation.
        require(len(self.events) == (3 if retirement else 2), "incomplete_consumer_events")
        match(self.events[0], event="pool_evolution_proposed", proposal=body)
        refs = body.pop("evidence_refs")
        match(d, **body)
        require(len(d["evidence_refs"]) == 1, "proposal_evidence")
        match(d["evidence_refs"][0], **refs[0])

    def check_gate(self, retirement):
        d = self.decision
        self.approval = auto.expected_binding_id(d)
        match(d, approval_decision_id=self.approval, decision_state="approved" if retirement else "executed")
        chain = d["review_chain"]
        require(len(chain) == (2 if retirement else 3), "incomplete_review_chain")
        previous = instant(d["created_at"])
        for i, step_type in enumerate(("reviewed", "approved")):
            step = chain[i]
            match(step, step_type=step_type, actor_role=auto.AUTOMATED_GATE_ROLE,
                  actor_id=auto.AUTOMATED_GATE_ACTOR_ID)
            require(not step.get("decision_mode"), "manual_decision")
            note = json.loads(step["note"], object_pairs_hook=pairs)
            # One tick can write both steps with the proposed-state note.
            state = "reviewed" if i and step["note"] != chain[0]["note"] else "proposed"
            gate = auto.evaluate_gate(dict(d, decision_state=state), self, state=state)
            require(gate.eligible, "outside_auto_gate")
            expected = dict(gate.evidence(), decision_digest=auto.decision_digest(d),
                            approval_decision_id=self.approval, at=note["at"])
            require(canonical_digest(expected) == canonical_digest(note), "gate_note_mismatch")
            if not i:
                match(self.events[1], event="auto_gate_approved", **expected)
            stamp = instant(step["timestamp"])
            require(previous <= stamp and instant(d["created_at"]) <= instant(note["at"]) <= stamp, "gate_time")
            previous = stamp
        self.approved = previous

    def decay(self):
        rows = read(self.root, "windows.jsonl")
        require(0 < len(rows) <= MAX_WINDOWS, "window_count")
        prior = instant(self.member["joined_at"]).date()
        for row in rows:
            match(row, tenant_id=self.pool["tenant_id"], persona_id=self.pool["persona_id"], artifact_id=self.ref)
            day = date.fromisoformat(row["as_of"])
            require(prior < day <= instant(self.decision["created_at"]).date(), "window_order")
            prior = day
            number(row["sharpe_ratio"])
            number(row["max_drawdown"])
        verdict = auto.evaluate_paper_decay(baseline_sharpe=self.base["oos_sharpe"],
                                            baseline_max_drawdown=self.base["oos_max_drawdown"], paper_windows=rows)
        require(verdict.decayed, "decay_unproven")
        return {"decay": verdict.observed, "decay_reasons": verdict.reasons}

    def retirement(self):
        pool = read(self.root, "removed.json")
        after = publication(pool, self.history, self.pool["tenant_id"], self.pool["persona_id"], self.version + 1)
        reason = "evolution:" + self.did
        match(pool, previous_digest=self.pool["digest"], change_reason=reason)
        old, new = members(self.pool), members(pool)
        removed = new.pop(self.ref)
        old.pop(self.ref)
        require(old == new, "other_pool_changes")
        match(removed, **dict(self.member, stage="removed", risk_weight=removed["risk_weight"],
                             removed_at=removed["removed_at"], removal_reason=reason))
        require(number(removed["risk_weight"]) == 0, "removed_weight")
        event = self.events[2]
        match(event, event="pool_member_removed", decision_id=self.did, tenant_id=self.pool["tenant_id"],
              governance_decision_id=self.approval)
        match(event["receipt"], removed=self.ref, already_removed=False, persona_id=self.pool["persona_id"],
              **{k: after[k] for k in ("pool_version", "pool_digest", "envelope_artifact_id",
                                        "envelope_version", "status", "members")})
        match(after["previous"], artifact_id=self.before["envelope_artifact_id"], version=self.before["envelope_version"])
        require(self.approved <= instant(removed["removed_at"]) <= instant(pool["created_at"])
                and instant(after["published_at"]) <= instant(event["at"]), "removal_time")
        return dict(removed=self.ref, published_version=self.version + 1)
