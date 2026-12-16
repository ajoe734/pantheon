"""Offline receipt check for REGIME-ENGINE-HOSTED-ACCEPTANCE-20261115.

Run python -m acceptance.regime_hosted DIR --session YYYY-MM-DD --tenant TENANT.
Supply these JSON originals from one trusted, de-identified capture. Preserve
join keys. Human/Ops separately verifies release identity and capture provenance.

* models.json: approved Registry entry.to_dict() rows used by the market set.
  Model weights may be omitted (metadata.model), retain checksum and validation.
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
from services.execution.lean_runtime.instrument_candidates import is_trading_day
from services.persona import persona_cycle_controller as controller
from services.registry.regime.evaluator import HORIZONS, MARKET, MODEL_AXES, MODEL_FAMILY, model_set_version
from services.registry.regime.store import market_state_id
from services.research.regime.features import RegimeConfig

SERVICES = Path(__file__).resolve().parents[1] / "services"
FILES = ("models", "market", "evaluations", "strategies", "roster", "runs", "packets")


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
    summary = entry["evaluation_summary"]
    report = summary["validation"]
    need(summary["model_version"] == meta["model_version"]
         and meta["validation_status"] == report["status"] == "validated"
         and report["passed"] is True and report["reason"] == "validation_passed"
         and report["axis"] == meta["axis"] and report["horizon"] == meta["horizon"]
         and report["method"] == meta["model_family"], "validation_mismatch")
    protocol = report["protocol"]
    rows, cadence = report["sessions"], protocol["cadence_sessions"]
    need(positive(rows) and positive(cadence) and rows == meta["training_sessions"]
         and protocol["inference"] == "filtered_online_only"
         and protocol["window"] == "expanding", "training_history_invalid")
    config = RegimeConfig()
    limits = {"history": config.min_training_sessions, "refits": config.min_refits,
              "label_stability": config.min_label_stability,
              "expected_duration_sessions": config.min_expected_duration_sessions,
              "switches_per_year": config.max_switches_per_year}
    gates = report["gates"]
    need(gates["history"]["value"] == rows * cadence
         and isinstance(report["folds"], list)
         and gates["refits"]["value"] == len(report["folds"]), "history_or_refits_mismatch")
    for name, limit in limits.items():
        gate = gates[name]
        value, threshold = gate["value"], gate["threshold"]
        need(gate["passed"] is True and type(value) in (int, float)
             and type(threshold) in (int, float) and value >= 0
             and (value <= threshold <= limit if name == "switches_per_year"
                  else value >= threshold >= limit), "validation_gate_failed")


def check_models(entries, session):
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
             and re.fullmatch(r"\d+\.\d+\.\d+", entry["version"])
             and meta["regime_classifier"] is True and meta["model_artifact_id"] == artifact
             and method in MODEL_FAMILY and text(library)
             and meta["model_version"] == f"{method}@{library}/{artifact}", "model_version_invalid")
        need(entry["artifact_state"] == "approved" and meta["scope"] == "paper"
             and entry["approver"] == "regime-validation-gate"
             and entry["approval_decision_id"] == f"regime-validation:{artifact}", "paper_approval_missing")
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
        need(len(approved) == 1, "evaluate_approved_set_not_unique")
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
