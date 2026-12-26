"""Offline receipt check for REGIME-ENGINE-HOSTED-ACCEPTANCE-20261115.

Run python -m acceptance.regime_hosted DIR --session YYYY-MM-DD --tenant TENANT.
Supply these JSON originals from one trusted, de-identified capture. Preserve
join keys. Human/Ops separately verifies release identity and capture provenance.

* models.json: approved Registry entry.to_dict() rows used by the market set.
  Model weights may be omitted (metadata.model), retain checksum and validation.
  Keep approval_decision_id, approver, approved_at, owner_tenant and the whole
  approval_evidence: it must have been valid for that entry when approved.
* market.json: GET /api/registry/regime/market-state/TW/{session} response.
* evaluations.json: two chronological {request_id, tenant_id, response} receipts
  for successful evaluate calls. Never issue calls to fill gaps.
* strategies.json: RegimeStore.list_regimes rows for this tenant, TW and session.
  The public states response alone loses owner_tenant.
* roster.json: eligible owner personas and daily registrar jobs (persona -> job)
  under "personas" and "jobs". runs.json maps each job to its full cron.runs
  listing (entries, total, hasMore=false). Include jobs without runs.
* packets.json: all latest Persona packet snapshots for that tenant and Taipei
  day, including those without a reference. Compare to runs before accepting.

No network, model fitting, approval, evaluation, or writes. Only exit 0 passes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from datetime import date, datetime
from pathlib import Path

from jsonschema import Draft7Validator, FormatChecker

from acceptance.persona_day import is_probe_or_test_row
from services.governance.approval_authority import ApprovalEvidence
from services.execution.lean_runtime.instrument_candidates import is_trading_day
from services.persona import persona_cycle_controller as controller
from services.registry.regime.evaluator import HORIZONS, MARKET, MAX_STALE_DAYS, MODEL_AXES, MODEL_FAMILY, model_set_version
from services.registry.regime.store import market_state_id

SERVICES = Path(__file__).resolve().parents[1] / "services"
FILES = ("models", "market", "evaluations", "strategies", "roster", "runs", "packets")

# Pin the paper receipt contract from services/research/regime/{features,registration}.py.
# Reading a capture must not require the model training environment.
VOLATILITY_CADENCE = {"short": 1, "medium": 5}
GATE_LIMITS = {"history": 2450, "refits": 3, "label_stability": 0.8,
               "expected_duration_sessions": 5, "switches_per_year": 6}


def registry_version(checksum):
    """Registry registration._semver uses the first 48 bits of the fingerprint."""
    n = int(checksum[:12], 16)
    return f"1.{n % 100000}.{(n // 100000) % 100000}"


class Unproven(ValueError):
    """Only fixed diagnostic codes are safe to print."""


def need(condition, reason):
    if not condition:
        raise Unproven(reason)


def text(value):
    return isinstance(value, str) and value.strip() == value and bool(value)


def positive(value):
    return type(value) is int and value > 0


def timestamp(value):
    # jsonschema's optional RFC3339 dependency is absent on some workers.
    need(text(value) and "T" in value, "timestamp_invalid")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    need(instant.tzinfo is not None, "timezone_missing")
    return instant


def validator(path):
    schema = json.loads((SERVICES / path).read_text(encoding="utf-8"))
    return Draft7Validator(schema, format_checker=FormatChecker())


REGIME = validator("registry-core/decision-domain/regime_state.schema.json")
OODA = validator("control-plane/ooda/ooda_loop_packet.schema.json")


def unique_object(items):
    obj = dict(items)
    need(len(obj) == len(items), "duplicate_json_key")
    return obj


def finite(value):
    number = float(value)
    need(math.isfinite(number), "nonfinite_number")
    return number


def validation(entry, meta):
    summary = entry.get("evaluation_summary")
    need(isinstance(summary, dict) and isinstance(summary.get("validation"), dict), "validation_report_missing")
    report = summary["validation"]
    need(summary["model_version"] == meta["model_version"]
         and meta["validation_status"] == report["status"] == "validated"
         and report["passed"] is True and report["reason"] == "validation_passed"
         and report["axis"] == meta["axis"] and report["horizon"] == meta["horizon"]
         and report["method"] == meta["model_family"], "validation_mismatch")
    protocol = report["protocol"]
    rows, cadence = report["sessions"], protocol["cadence_sessions"]
    # The report counts frame rows; the model records the market sessions those rows span.
    need(positive(rows) and positive(cadence) and rows * cadence == meta["training_sessions"]
         and protocol["inference"] == "filtered_online_only"
         and protocol["window"] == "expanding", "training_history_invalid")
    expected_cadence = VOLATILITY_CADENCE[meta["horizon"]] if meta["axis"] == "volatility" else 1
    need(cadence == expected_cadence, "training_cadence_mismatch")
    gates = report["gates"]
    need(gates["history"]["value"] == rows * cadence
         and isinstance(report["folds"], list)
         and gates["refits"]["value"] == len(report["folds"]), "history_or_refits_mismatch")
    end = None
    for fold in report["folds"]:
        start, length = fold["train_sessions"], fold["test_sessions"]
        need(positive(start) and positive(length) and start >= GATE_LIMITS["history"]
             and (end is None or start == end), "walk_forward_gap")
        end = start + length
    need(end == rows * cadence, "walk_forward_incomplete")
    for name, limit in GATE_LIMITS.items():
        gate = gates[name]
        value, threshold = gate["value"], gate["threshold"]
        need(gate["passed"] is True and type(value) in (int, float)
             and type(threshold) in (int, float) and value >= 0
             and (value <= threshold <= limit if name == "switches_per_year"
                  else value >= threshold >= limit), "validation_gate_failed")


def check_approval(entry, tenant):
    """The decision Registry stored with the entry, judged as of the moment it approved."""
    decision_id, approver, evidence = (entry.get(k) for k in ("approval_decision_id", "approver", "approval_evidence"))
    need(text(decision_id) and text(approver) and isinstance(evidence, dict)
         and entry.get("approved_at") is not None, "paper_approval_missing")
    approved_at = timestamp(entry["approved_at"])
    try:
        ApprovalEvidence.model_validate(evidence).require_valid(now=approved_at, expected={
            "decision_id": decision_id, "actor_id": approver, "tenant_id": tenant,
            "target_type": "registry_entry", "target_id": entry["registry_id"],
            "target_version": entry["version"], "candidate_digest": entry["checksum"]})
    except ValueError as exc:  # ApprovalInvalid, or a payload that is not decision evidence
        raise Unproven("paper_approval_invalid") from exc


def check_models(entries, tenant, session):
    chosen = {}
    ids = set()
    for entry in entries:
        meta = entry["metadata"]
        key = axis, horizon = meta["axis"], meta["horizon"]
        rid, checksum = entry["registry_id"], entry["checksum"]
        need(text(rid) and rid not in ids and key not in chosen and axis in MODEL_AXES
             and horizon in HORIZONS and meta["market"] == MARKET, "model_identity_invalid")
        family = f"regime-{MARKET.lower()}-{axis}-{horizon}"
        need(re.fullmatch("[a-f0-9]{64}", checksum), "checksum_invalid")
        if "model" in meta:
            encoded = json.dumps(meta["model"], sort_keys=True, separators=(",", ":")).encode()
            need(hashlib.sha256(encoded).hexdigest() == checksum, "checksum_mismatch")
        artifact = f"{family}-{checksum[:16]}"
        method = meta["model_family"]
        library = meta["library"].split(" ", 1)[-1]
        need(entry["strategy_id"] == family and entry["artifact_type"] == "model_artifact"
             and entry["version"] == registry_version(checksum)
             and meta["regime_classifier"] is True and meta["model_artifact_id"] == artifact
             and method == ("markov_switching" if axis == "volatility" else "jumpmodels-cjm") and text(library)
             and meta["model_version"] == f"{method}@{library}/{artifact}", "model_version_invalid")
        need(entry["artifact_state"] == "approved" and meta["scope"] == "paper", "paper_approval_missing")
        need(entry["owner_tenant"] == tenant, "model_tenant_mismatch")
        check_approval(entry, tenant)
        refs = meta["input_refs"]
        need(isinstance(refs, list) and refs and all(r.startswith("feature://") for r in refs)
             and entry["lineage"]["source_dataset_refs"] == refs
             and date.fromisoformat(meta["training_start"]) < date.fromisoformat(meta["training_end"])
             <= date.fromisoformat(session), "training_lineage_invalid")
        validation(entry, meta)
        chosen[key] = entry
        ids.add(rid)
    return chosen


def check_market(body, models, session):
    rows = body["market_states"]
    need(isinstance(rows, list) and len(rows) == 1, "market_state_not_unique")
    market = rows[0]
    version = model_set_version(models)
    need(body["market"] == market["market"] == MARKET and body["session"] == market["session"] == session
         and market["state"] == "current" and market["model_status"] == "approved"
         and positive(market["revision"]) and market["model_set_version"] == version
         and re.fullmatch("[0-9a-f]{64}", market["input_digest"]), "market_state_mismatch")
    need(set(market["models"]) == {f"{a}/{h}" for a, h in models}, "model_set_mismatch")
    for (axis, horizon), entry in models.items():
        meta = entry["metadata"]
        model = market["models"][f"{axis}/{horizon}"]
        detail = market["axes"][axis][horizon]
        need(model["registry_id"] == detail["model_registry_id"] == entry["registry_id"]
             and model["model_version"] == detail["model"] == meta["model_version"]
             and detail["model_artifact_id"] == meta["model_artifact_id"]
             and detail["model_family"] == MODEL_FAMILY[meta["model_family"]]
             and detail["horizon"] == horizon
             and timestamp(entry["approved_at"]) <= timestamp(market["evaluated_at"]), "market_model_mismatch")
    return market, market_state_id(MARKET, session, version, market["revision"])


def check_evaluations(receipts, tenant, market, state_id, records):
    need(len(receipts) == 2 and receipts[0]["request_id"] != receipts[1]["request_id"], "two_evaluations_required")
    for index, receipt in enumerate(receipts):
        response = receipt["response"]
        need(text(receipt["request_id"]) and receipt["tenant_id"] == tenant
             and response["market"] == MARKET and response["session"] == market["session"], "evaluate_scope_mismatch")
        # The evaluator can also report an unserved candidate set.
        sets = response["sets"]
        need(isinstance(sets, list) and all(s["model_status"] in ("approved", "candidate") for s in sets),
             "evaluate_sets_invalid")
        approved = [s for s in sets if s["model_status"] == "approved"]
        need(len(approved) == 1 and len(sets) <= 2, "evaluate_approved_set_not_unique")
        result = approved[0]
        need(result["model_set_version"] == market["model_set_version"]
             and result["market_state_id"] == state_id and positive(result["revision"])
             and result["revision"] == market["revision"] and type(result["computed"]) is bool
             and result["invalidated"] == [], "evaluate_state_conflict")
        new = result["new_regime_ids"]
        need(isinstance(new, list) and len(set(new)) == len(new)
             and set(new) <= records.keys(), "evaluate_unknown_strategy")
        if index:
            need(result["computed"] is False and not new, "second_evaluate_not_readback")
        elif result["computed"]:
            need(set(new) == records.keys(), "first_evaluate_incomplete")


def check_strategies(rows, tenant, market, state_id):
    records, strategies = {}, set()
    session, version, revision = market["session"], market["model_set_version"], market["revision"]
    for row in rows:
        # A bare record, as the public states route returns it, carries no owner or evaluation scope.
        need(isinstance(row, dict) and isinstance(row.get("record"), dict) and row.get("owner_tenant"),
             "outer_row_missing")
        rec = row["record"]
        need(REGIME.is_valid(rec), "registry_schema_invalid")
        rid, sid = rec["regime_id"], rec["strategy_id"]
        need(text(sid) and rid not in records and sid not in strategies
             and rid == f"regime:{MARKET}:{sid}:{session}:{version[4:12]}:r{revision}", "strategy_identity_invalid")
        need(row["owner_tenant"] == tenant and row["session"] == session and row["market"] == MARKET
             and rec.get("owner_tenant", tenant) == rec.get("tenant_id", tenant) == tenant
             and rec.get("session", session) == session and rec.get("model_status", "approved") == "approved"
             and row["model_status"] == "approved" and row["market_state_state"] == "current"
             and positive(row["revision"]) and row["revision"] == revision and row["model_set_version"] == version
             and rec["state"] in ("validated", "active") and rec["metadata"]["market_state_id"] == state_id
             and rec["metadata"]["model_set_version"] == version and rec["version"] == f"1.{revision - 1}.0"
             and rec["market_scope"]["markets"] == [MARKET], "strategy_scope_mismatch")
        need(timestamp(rec["window_start"]) <= timestamp(rec["window_end"])
             and rec["window_end"] == f"{session}T23:59:59Z"
             and timestamp(rec["evaluated_at"]) >= timestamp(market["evaluated_at"])
             and [r["ref_id"] for r in rec["input_refs"] if r["ref_type"] == "market_calendar_session"]
             == [f"{MARKET}:{session}"], "strategy_session_mismatch")
        snapshot = rec["feature_snapshot"]
        axis, horizon = snapshot["profile"]["primary_axis"], snapshot["profile"]["horizon"]
        need(axis in MODEL_AXES and horizon in HORIZONS and f"{axis}/{horizon}" in market["models"],
             "strategy_ungoverned_model")
        detail = market["axes"][axis][horizon]
        primary = snapshot["axes"][axis]
        ref = rec["model_ref"]
        age = (date.fromisoformat(session) - date.fromisoformat(detail["as_of_session"])).days
        need(0 <= age <= MAX_STALE_DAYS[horizon] and primary["as_of_session"] == detail["as_of_session"]
             and rec["window_start"] == detail["window_start"] + "T00:00:00Z"
             and {r["ref_id"] for r in rec["input_refs"] if r["ref_type"] == "dataset_version"}
             == set(market["input_refs"]) and detail["input_refs"]
             and set(detail["input_refs"]) <= set(market["input_refs"]), "strategy_inputs_mismatch")
        need(primary["available"] is True and detail["available"] is True
             and primary["horizon"] == horizon and primary["state"] == detail["state"]
             and primary["probabilities"] == detail["probabilities"]
             and rec["confidence"] == detail["probabilities"][detail["state"]]
             and rec["artifact_id"] == detail["model_artifact_id"]
             and primary["model"] == ref["model_version"] == detail["model"]
             and ref["model_family"] == detail["model_family"]
             and ref["training_dataset_ref"] == "registry:" + detail["model_registry_id"], "strategy_model_mismatch")
        records[rid] = rec
        strategies.add(sid)
    return records


def natural_runs(roster, runs, tenant, session):
    personas, jobs = roster["personas"], roster["jobs"]
    need(isinstance(personas, list) and isinstance(jobs, dict) and jobs
         and len(personas) == len(jobs) == len(set(jobs.values()))
         and set(runs) == set(jobs.values()), "incomplete_roster")
    expected, seen = {}, set()
    for persona in personas:
        pid = persona["persona_id"]
        job = jobs[pid]
        need(text(pid) and text(job) and pid not in seen and persona["tenant_id"] == tenant
             and persona["lifecycle_state"] in controller.ELIGIBLE_STATES
             and persona.get("status", "active") == "active"
             and not controller.non_trading_identity_source(persona)
             and not is_probe_or_test_row(persona), "invalid_enrollment")
        seen.add(pid)
        listing = runs[job]
        entries = listing["entries"]
        need(isinstance(entries, list) and listing["hasMore"] is False
             and not listing.get("truncated") and not listing.get("has_more")
             and listing.get("offset", 0) == 0 and type(listing["total"]) is int
             and listing["total"] == len(entries), "incomplete_cron_listing")
        for run in entries:
            need(run.get("jobId", job) == job and positive(run["runAtMs"])
                 and run["status"] in ("ok", "error", "skipped")
                 and (run.get("runId") is None or text(run["runId"]))
                 and not run.get("fabricated") and not run.get("replay"), "invalid_cron_run")
            if controller.session_for_run(run) != session:
                continue
            packet_id = controller.packet_identity(persona, job, run)
            need(packet_id not in expected, "duplicate_run")
            expected[packet_id] = (persona, job, run)
    return expected


def check_packet(packet, expected, market, records):
    # Only the controller's envelope extensions live outside the closed OODA schema.
    extensions = {"tenant_id", "producer", "persona_cycle", "pool_autonomy"}
    core = {k: v for k, v in packet.items() if k not in extensions}
    need(OODA.is_valid(core), "ooda_schema_invalid")
    need(timestamp(packet["created_at"]) <= timestamp(packet["updated_at"]), "packet_time_invalid")
    if packet.get("closed_at") is not None:
        timestamp(packet["closed_at"])
    need(packet["packet_id"] in expected, "packet_without_run")
    persona, job, run = expected[packet["packet_id"]]
    producer, cycle = packet["producer"], packet["persona_cycle"]
    need(packet["tenant_id"] == persona["tenant_id"] and packet["persona_ids"] == [persona["persona_id"]]
         and packet["loop_type"] == "paper_strategy" and packet["environment"] == "paper"
         and cycle["phase"] == "terminal" and not cycle.get("pruned")
         and producer["channel"] == "openclaw_cron_dispatch" and producer["workflow_id"] == controller.WORKFLOW_ID
         and producer["fabricated"] is False and not producer.get("replay") and not producer.get("is_replay")
         and producer["cron_job_id"] == job and producer["cron_run_id"] == run.get("runId")
         and producer["cron_run_at_ms"] == run["runAtMs"] and producer["cron_run_status"] == run["status"]
         and f"cron-job://{job}" in packet["observe"]["source_refs"]
         and f"cron-run://{job}/{run.get('runId') or run['runAtMs']}" in packet["observe"]["telemetry_refs"],
         "packet_origin_mismatch")
    ref = packet["orient"].get("regime_state_ref")
    observed = cycle.get("regime", {})
    bundle = cycle.get("observe_bundle", {})
    need(observed.get("regime_state_ref") == ref
         and bundle.get("regime", {}).get("regime_state_ref") == ref
         and cycle.get("regime_interpretation", {}).get("regime_state_ref", ref) == ref, "packet_refs_disagree")
    if observed or "regime" in bundle:
        need(observed["session"] == market["session"] and bundle["regime"] == controller.bound_observe(observed),
             "packet_observation_conflict")
        if observed.get("market_state") is not None:
            need(observed["market_state"] == market, "packet_market_conflict")
    if ref is None:
        need(observed.get("status") in (None, "unavailable") and not observed.get("records"), "missing_orient_ref")
        return False
    need(observed["status"] == "observed" and observed["market_state"] == market
         and ref.startswith(controller.REF_PREFIX), "invalid_strategy_ref")
    rid = ref[len(controller.REF_PREFIX):]
    need(rid in records and records[rid]["state"] == "active", "dangling_or_inactive_ref")
    rec = records[rid]
    summaries = observed["records"]
    families = bundle["cycle_subject"]["families"]
    need(isinstance(families, list) and next((s for s in families if s in summaries), None) == rec["strategy_id"]
         and summaries[rec["strategy_id"]]["regime_id"] == rid
         and observed["regime_tag"] == rec["regime_class"]
         and packet.get("strategy_id") in (None, rec["strategy_id"]), "wrong_strategy_ref")
    for sid, summary in summaries.items():
        stored = records.get(summary["regime_id"])
        need(stored and stored["strategy_id"] == sid and stored["state"] == "active"
             and stored.get("persona_id", persona["persona_id"]) == persona["persona_id"]
             and summary == controller._summarize_regime_record(sid, stored), "packet_record_conflict")
    return controller.is_daily_cycle_persona(persona) and run["status"] == "ok"


def evaluate(receipts, *, tenant, session):
    """Never discard a bad sample or expose receipt contents in diagnostics."""
    data, missing, errors, counts = {}, [], [], {}
    for name in FILES:
        path = Path(receipts) / (name + ".json")
        try:
            value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
                               parse_constant=finite, parse_float=finite)
            if name in ("market", "roster", "runs"):
                need(isinstance(value, dict), "object_required")
                need(not any(value.get(k) for k in ("has_more", "hasMore", "truncated")), "truncated")
            else:
                need(isinstance(value, list), "list_required")
                counts[name] = len(value)
                need(value, "empty_sample")
            data[name] = value
        except FileNotFoundError:
            missing.append(path.name)
        except Unproven as exc:
            errors.append(f"{name}.{exc}")
        except (OSError, ValueError, RecursionError):
            errors.append(f"{name}.unreadable")
    if "market" in data and isinstance(data["market"].get("market_states"), list):
        counts["market_states"] = len(data["market"]["market_states"])
    stage = "scope"
    try:
        need(text(tenant) and date.fromisoformat(session).isoformat() == session and is_trading_day(session),
             "invalid_scope")
        if not missing and not errors:
            stage = "models"
            models = check_models(data["models"], tenant, session)
            stage = "market"
            market, state_id = check_market(data["market"], models, session)
            stage = "strategies"
            records = check_strategies(data["strategies"], tenant, market, state_id)
            stage = "evaluations"
            check_evaluations(data["evaluations"], tenant, market, state_id, records)
            stage = "runs"
            expected = natural_runs(data["roster"], data["runs"], tenant, session)
            counts.update(session_runs=len(expected), checked_packets=0, enrolled_references=0)
            stage = "packets"
            seen = set()
            for index, packet in enumerate(data["packets"]):
                stage = f"packets[{index}]"
                need(packet["packet_id"] not in seen, "duplicate_packet")
                seen.add(packet["packet_id"])
                if check_packet(packet, expected, market, records):
                    counts["enrolled_references"] += 1
                counts["checked_packets"] += 1
            stage = "packets"
            need(seen == expected.keys(), "incomplete_packet_set")
            need(counts["enrolled_references"] > 0, "no_enrolled_reference")
    except Unproven as exc:
        errors.append(f"{stage}.{exc}")
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError, OSError, RecursionError):
        errors.append(f"{stage}.missing_or_invalid_field")
    passed = not errors and not missing
    return {"verdict": "passed" if passed else "unproven", "exit_code": 0 if passed else 1,
            "counts": counts, "missing": missing, "reasons": errors}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("receipts")
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--session", required=True)
    args = parser.parse_args(argv)
    report = evaluate(args.receipts, tenant=args.tenant, session=args.session)
    print(json.dumps(report, sort_keys=True))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
