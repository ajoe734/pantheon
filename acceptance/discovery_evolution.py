"""Offline W4 receipt check. See the task evidence manifest for the GET and JSONL sources.

Each directory holds one decision and its unmodified owner readbacks. No network,
worker ticks, store construction or writes. A rejected child can prove OOS judgement.
Exit 0 requires both independent witnesses. Missing or ambiguous proof exits 1.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from services.control_plane.persona.persona_strategy_pool import SCHEMA_VERSION, canonical_digest
from services.evolution import auto_consumer as auto
from services.evolution.approved_baselines import resolve_member_baseline
from services.evolution.decay_monitor import MAX_WINDOWS
from services.evolution.dispatch_outbox import immutable_decision_fingerprint
from services.evolution.pool_evolution_scheduler import VARIANTS, proposal

WORKER = "evolution-dispatch-worker"
# Matches evolution_search.run_mutation_decision default max_version_retries used by execute_mutate.
VERSION_CONFLICT_RETRIES = 3


class Pending(ValueError):
    """Only fixed diagnostic labels are returned, never input contents."""


def require(condition, reason):
    if not condition:
        raise Pending(reason)


def identifier(value):
    require(isinstance(value, str) and value.strip() and value == value.strip(), "missing_identifier")
    return value


def semver(value, reason="invalid_child_version"):
    text = identifier(value)
    parts = text.split(".")
    require(len(parts) == 3 and all(p.isascii() and p.isdigit() and (p == "0" or not p.startswith("0")) for p in parts),
            reason)
    return tuple(int(p) for p in parts)


def number(value):
    require(type(value) in (float, int) and math.isfinite(value), "invalid_metric")
    return value


def instant(value, *, expiry=False):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.utcoffset() is not None and (expiry or parsed <= datetime.now(timezone.utc)), "invalid_time")
    # Evolution and Research store seconds. The scheduler and Persona also emit fractions.
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def pairs(items):
    obj = dict(items)
    require(len(items) == len(obj), "duplicate_key")
    require(not obj.get("truncated") and not obj.get("has_more"), "truncated_receipt")
    return obj


def read(root, name):
    path = root / name
    require(path.is_file(), "missing_" + name)
    raw = path.read_text(encoding="utf-8")
    if name.endswith(".jsonl"):
        require(raw.endswith("\n"), "incomplete_" + name)
        return [json.loads(line, object_pairs_hook=pairs) for line in raw.splitlines()]
    result = json.loads(raw, object_pairs_hook=pairs)
    require(isinstance(result, dict), "incomplete_" + name)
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
        require(number(pin["risk_weight"]) == number(member["risk_weight"]), "publication_weight")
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
                    and monday + timedelta(days=6) > instant(self.member["joined_at"]).date(), "invalid_week")
        body = proposal(self.pool, self.member, self.entry, self.action, period)
        if retirement:
            body["metadata"].update(self.decay())
        # Scheduler emits this only after proposal creation succeeds. Evolution
        # expands EvidenceRef with storage_ref/note in its GET representation.
        require(len(self.events) >= 3 if retirement else len(self.events) == 2, "incomplete_consumer_events")
        match(self.events[0], event="pool_evolution_proposed")
        require(canonical_digest(self.events[0]["proposal"]) == canonical_digest(body), "wrong_proposal")
        refs = body.pop("evidence_refs")
        match(d, **body)
        require(canonical_digest(d["metadata"]) == canonical_digest(body["metadata"]), "proposal_metadata")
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

    def retirement(self, pool_writer):
        pool = read(self.root, "removed.json")
        after = publication(pool, self.history, self.pool["tenant_id"], self.pool["persona_id"], self.version + 1)
        reason = "evolution:" + self.did
        require(pool_writer, "missing_automatic_pool_writer_identity")
        match(pool, previous_digest=self.pool["digest"], change_reason=reason,
              created_by=identifier(pool_writer), decision=None)
        require(after["envelope_artifact_id"] != self.before["envelope_artifact_id"], "unchanged_envelope")
        old, new = members(self.pool), members(pool)
        removed = new.pop(self.ref)
        old.pop(self.ref)
        require(old == new, "other_pool_changes")
        match(removed, **dict(self.member, stage="removed", risk_weight=removed["risk_weight"],
                             removed_at=removed["removed_at"], removal_reason=reason))
        require(number(removed["risk_weight"]) == 0, "removed_weight")
        match(after["previous"], artifact_id=self.before["envelope_artifact_id"], version=self.before["envelope_version"])
        require(self.approved <= instant(removed["removed_at"]) <= instant(pool["created_at"]), "removal_time")
        # The first recorded removal must prove v+1. Later approved ticks can
        # only corroborate it, never replace an invalid or missing link.
        previous = instant(after["published_at"])
        for index, event in enumerate(self.events[2:]):
            match(event, event="pool_member_removed", decision_id=self.did, tenant_id=self.pool["tenant_id"],
                  governance_decision_id=self.approval)
            receipt = event["receipt"]
            self.check_removal_receipt(receipt, after)
            require(not index or receipt["already_removed"], "repeated_removal")
            stamp = instant(event["at"])
            require(previous <= stamp, "removal_time")
            previous = stamp
        return dict(removed=self.ref, published_version=self.version + 1)

    def check_removal_receipt(self, receipt, after):
        require(type(receipt["already_removed"]) is bool and type(receipt["idempotent_replay"]) is bool,
                "invalid_publication_flags")
        match(receipt, removed=self.ref, deployment_plan_id=identifier(after["deployment_plan_id"]),
              approval_decision_id=identifier(after["approval_decision_id"]),
              **{k: after[k] for k in ("pool_version", "pool_digest", "envelope_artifact_id",
                                        "envelope_version", "status", "members")})
        if "previous" in receipt or "published_at" in receipt:
            # _confirm_dispatched returns the published history entry itself.
            # Only a retry can use its nested previous instead of the flat IDs.
            require("persona_id" not in receipt and "previous_envelope_id" not in receipt, "mixed_publication_receipt")
            match(receipt, already_removed=True, idempotent_replay=True,
                  previous=after["previous"], published_at=after["published_at"])
        else:
            match(receipt, persona_id=self.pool["persona_id"], previous_envelope_id=self.before["envelope_artifact_id"])

    def research_run(self):
        d = self.decision
        tenant = self.pool["tenant_id"]
        grant = read(self.root, "approval.json")
        match(grant, tenant_id=tenant, decision_id=self.approval, target_type="evolution_execute",
              target_id=self.did, target_version=d["target_version"], decision_state="decided",
              actor_role=auto.AUTOMATED_GATE_ROLE, risk_level="low", decision="approved")
        identifier(grant["actor_id"])
        match(grant["metadata"]["subject"], proposal_id=self.did,
              proposal_content_digest=immutable_decision_fingerprint(d))
        votes = grant["metadata"]["approvals"]
        require(isinstance(votes, list) and len(votes) == 1, "ambiguous_approval")
        match(votes[0], actor_role=auto.AUTOMATED_GATE_ROLE, actor_id=grant["actor_id"])
        require(not grant.get("revoked_at") and not grant.get("superseded_by")
                and instant(d["created_at"]) <= instant(grant["decided_at"]) <= instant(d["review_chain"][0]["timestamp"]),
                "invalid_execution_approval")
        run = read(self.root, "run.json")
        rid = identifier(run["run_id"])
        execution = d["execution_result"]
        match(execution, plane="research", status="succeeded", execution_ref_id=rid)
        match(d["review_chain"][2], step_type="executed", actor_id=WORKER, actor_role="evolution_controller",
              timestamp=execution["executed_at"])
        match(run, tenant_id=tenant, status="completed", created_by=WORKER, parent_run_id=None,
              adapter="evolution_oos_gate" if self.action == "mutate" else "training_session_evaluation",
              input_refs=[{"type": "strategy_artifact", "id": self.ref}])
        match(run["parameters"], tenant_id=tenant, decision_id=self.did, action_type=self.action,
              work_item_id=identifier(run["task_id"]), target_artifact_id=self.ref,
              target_version=d["target_version"], pool_member=d["metadata"]["pool_member"])
        events = run["events"]
        require(len(events) >= 2 and not run.get("cancellation_fence"), "incomplete_run")
        for i, event in enumerate(events, 1):
            match(event, run_id=rid, sequence_number=i)
            require(event["actor"] in (WORKER, "research-orchestrator"), "manual_run_event")
        match(events[0], event_type="run_queued", actor=WORKER, run_id=rid, emitted_at=run["created_at"])
        match(events[-1], event_type="run_completed", actor="research-orchestrator", run_id=rid,
              emitted_at=run["completed_at"], sequence_number=len(events))
        require(self.approved <= instant(run["created_at"]) <= instant(run["completed_at"])
                <= instant(execution["executed_at"]), "execution_time")
        require(instant(run["created_at"]) < instant(grant["expires_at"], expiry=True), "expired_at_dispatch")
        return run

    def verdicts(self, run):
        if self.action == "retrain":
            return [(run["out_of_sample_gate"], None)]
        match(run, parent_artifact_checksum=self.member["checksum"])
        result = run["evolution_result"]
        match(result, decision_id=self.did, family_id=self.family)
        children = result["children"]
        # A short batch cannot stand in for a complete 50-variant search.
        require(isinstance(children, list) and len(children) == VARIANTS, "incomplete_mutation_search")
        built, versions = [], set()
        previous = semver(self.entry["version"], "invalid_parent_version")
        for i, child in enumerate(children):
            require(isinstance(child, dict), "malformed_child_entry")
            match(child, index=i)
            require("built" in child and type(child["built"]) is bool, "mismatch_built")
            if child["built"] is False:
                error = identifier(child["error"])
                require(set(child) == {"index", "built", "error"}, "contradictory_unbuilt_child")
                if error == "family_tried":
                    require(i == len(children) - 1, "family_tried_not_terminal")
                elif error == "version_allocation_conflict":
                    previous = (previous[0], previous[1] + VERSION_CONFLICT_RETRIES, 0)
                continue
            require("error" not in child, "contradictory_built_child")
            if "mutation" in child:
                require(isinstance(child["mutation"], dict) and child["mutation"].get("kind") == "mutate",
                        "invalid_mutation_descriptor")
            verdict = child["verdict"]
            require(isinstance(verdict, dict) and type(verdict["passed"]) is bool, "missing_verdict")
            match(child, registered=verdict["passed"])
            version = identifier(child["version"])
            parsed = semver(version)
            require(version != self.entry["version"] and version not in versions, "duplicate_child_version")
            require(parsed[2] == 0 and parsed[1] >= 1 and parsed[:2] > previous[:2], "invalid_child_version")
            versions.add(version)
            previous = parsed
            built.append((verdict, version))
        require(built, "no_child_built")
        match(result, passed=[v["child_artifact_id"] for v, _ in built if v["passed"]])
        return built

    def registered(self, index, verdict, version, binding):
        entry = read(self.root, f"child-{index}.json")["entry"]
        child = verdict["child_artifact_id"]
        proof = baseline(entry, self.pool["tenant_id"], self.pool["persona_id"], child, identifier(entry["checksum"]))
        artifact = entry["metadata"]["strategy_artifact"]
        match(artifact, artifact_id=child, strategy_id=self.family)
        match(artifact["lineage"], parent_registry_ids=[self.ref])
        runs = artifact["lineage"]["source_run_ids"]
        require(isinstance(runs, list) and self.did in runs and entry["version"] != self.entry["version"],
                "wrong_child_lineage")
        if version is not None:
            match(entry, version=version)
        summary = entry["evaluation_summary"]
        match(summary, decision_id=self.did)
        match(summary["out_of_sample_gate"], **verdict)
        match(proof, backtest_run_id=verdict["backtest_run_id"])
        verified = entry["replication_proof"]["owner_verified_binding"]
        match(binding, artifact_checksum=entry["checksum"], evaluation_digest=verified["evaluation_digest"],
              gate_verdict=verified["gate_verdict"])
        match(binding["gate_verdict"], admission_status="admitted", family_id=self.family)
        require(proof["oos_sharpe"] == verdict["out_of_sample_sharpe_ratio"], "registry_oos_mismatch")

    def child(self):
        run = self.research_run()
        verdicts = self.verdicts(run)
        children, backtests, passed = [], set(), []
        for index, (v, version) in enumerate(verdicts):
            match(v, window="out_of_sample", parent_registry_ids=[self.ref], family_id=self.family)
            child = identifier(v["child_artifact_id"])
            bt = identifier(v["backtest_run_id"])
            binding = read(self.root, f"backtest-{index}.json")
            match(binding, tenant_id=self.pool["tenant_id"], decision_id=self.did, backtest_run_id=bt,
                  status="completed")
            identifier(binding["evaluation_digest"])
            require(identifier(binding["artifact_checksum"]) != self.member["checksum"], "parent_backtest")
            require(child not in (self.ref, self.artifact["artifact_id"]) and child not in children
                    and bt != self.base["backtest_run_id"] and bt not in backtests, "reused_child_or_backtest")
            children.append(child)
            backtests.add(bt)
            before, after = v["trial_count_before"], v["trial_count_after"]
            require(type(before) is int and type(after) is int and 0 <= before < after, "missing_trial")
            score = number(v["out_of_sample_sharpe_ratio"])
            threshold = number(v["deflated_sharpe_threshold"])
            failures = v["failed_checks"]
            require(type(v["passed"]) is bool and isinstance(failures, list), "missing_verdict")
            if v["passed"]:
                require(not failures and score > max(0, threshold), "contradictory_pass")
                self.registered(len(passed), v, version, binding)
                passed.append(child)
            else:
                require(binding.get("gate_verdict") is None, "contradictory_rejection")
                require(failures and all(identifier(f) for f in failures), "missing_rejection_checks")
        match(run, outcome="candidate_created" if passed else "no_candidate")
        writes = run["registry_writebacks"]
        require([w["registry_id"] for w in writes] == passed and all(w["artifact_state"] == "candidate" for w in writes)
                and run.get("candidate_artifact_id") == (passed[-1] if passed else None), "inconsistent_registration")
        return dict(run_id=run["run_id"], judged=len(children), gate_passed=len(passed),
                    child_artifact_ids=children, backtest_run_ids=sorted(backtests))


def evaluate(root, tenant, persona, retirement, *, pool_writer=None):
    if root is None:
        return dict(status="pending", reason="no_sample")
    try:
        sample = Snapshot(root, identifier(tenant), identifier(persona), retirement)
        proof = sample.retirement(pool_writer) if retirement else sample.child()
        return dict(status="passed", decision_id=sample.did, pool_version=sample.version,
                    parent=sample.ref, approval_id=sample.approval, **proof)
    except Pending as exc:
        return dict(status="pending", reason=str(exc))
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError):
        return dict(status="pending", reason="missing_or_malformed_receipt")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--persona", required=True)
    parser.add_argument("--child", type=Path, help="directory of mutate or retrain receipts")
    parser.add_argument("--retirement", type=Path, help="directory of retire receipts")
    parser.add_argument("--pool-writer", help="expected automatic Persona writer subject from deployment configuration")
    args = parser.parse_args(argv)
    child = evaluate(args.child, args.tenant, args.persona, False)
    retirement = evaluate(args.retirement, args.tenant, args.persona, True, pool_writer=args.pool_writer)
    print(json.dumps(dict(tenant=args.tenant, persona=args.persona, child_oos=child, retirement=retirement)))
    return 0 if child["status"] == retirement["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
