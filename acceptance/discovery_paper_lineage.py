"""Offline W3 lineage check: one discovery strategy, from its origin to a running paper binding.

Original card: DISCOVERY-W3-HOSTED-ACCEPTANCE-20261110 (keeps hosted and real-browser acceptance).

Reads one directory of unmodified owner GET readbacks for a single pool member. No network,
store construction, worker tick or write. GET sources (tenant scoped, read principals):

* member.json    registry  GET /api/registry/entries/{artifact_ref}
* origin.json    the one origin the member artifact cites in ``provenance_refs``:
                 ``registry:<id>`` -> registry GET /api/registry/entries/<id> (alpha template);
                 ``source:<id>``   -> source ingest GET /api/source-ingest/source-records/<id>
* pool.json      persona   GET /api/personas/{persona_id}/strategy-pool/versions/{pool_version}
* history.json   BFF       GET /bff/personas/{persona_id}/strategy-pool/publish-history
* envelope.json  registry  GET /api/registry/entries/{envelope_artifact_id}
* bindings.json  BFF       GET /api/v1/runtime-bindings

``pool_version`` and ``envelope_artifact_id`` are those of the envelope the persona's paper
binding currently runs. Every segment is judged against the same member artifact, so evidence
of two strategies cannot be combined. Exit 0 only when every segment passes; otherwise 1.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path

from jsonschema import Draft7Validator

from acceptance.discovery_evolution import (
    Pending, baseline, identifier, instant, match, number, publication, read, require)
from acceptance.persona_pool_refill_day import RUNNING_STATUS, _rows, _surface_problem
from services.control_plane.bff.persona_provisioning_coordinator import (
    TERMINAL_RUNTIME_BINDING_STATUSES, deterministic_provisioning_ids)
from services.control_plane.bff.persona_provisioning import ProvisioningRecord
from services.control_plane.persona.persona_strategy_pool import PoolMember
from services.control_plane.persona.pool_policy import load_policy, trial_publication
from services.deployment.runtime_manager_dispatch_adapter import (
    validate_authoritative_readback, verify_forward_replace_parent)
from services.governance.approval_authority import ApprovalEvidence, ApprovalInvalid
from services.governance.paper_approval_scope import (
    DEV_PAPER_ENVIRONMENT, ApprovalUsageContext, AuthorizationScopeError, UsageContextViolation,
    enforce_authorization_scope)
from services.registry.alpha_template import (
    ALPHA_TEMPLATE_METADATA_KEY, alpha_template_definition_checksum, validate_alpha_template)
from services.registry.models import BUILTIN_TENANT, ArtifactType, Lineage, StorageBackend
from services.registry.portfolio_envelope import is_portfolio
from services.registry.promotion.gate import real_backtest_verdict_digest
from services.registry.strategy_artifact import strategy_artifact_checksum, validate_strategy_artifact
from services.research.replication.gate import DAILY_BAR_FREQUENCY, ReplicationGate
from services.research.replication.gate_config import GateConfig
from services.research.replication.mechanism_tests import MECHANISM_TESTED, MECHANISM_UNTESTED
from services.research.template_demand_search import _digest as _template_digest
from services.research.vectorbt.adapter.vectorbt_adapter import (
    TAIWAN_BROKER_COMMISSION_RATE, TAIWAN_EQUITY_TRANSACTION_TAX_RATE, TAIWAN_ETF_TRANSACTION_TAX_RATE)
from services.runtime_manager.runtime_binding import RuntimeBinding, validate_binding
from services.source_ingestion.connectors.base import SourceRecord

SEGMENTS = ("factor_rule", "origin", "oos_admission", "pool_publication", "paper_runtime")


# The stored record contract; SourceRecord.from_dict alone defaults or stringifies what it rejects.
SOURCE_RECORD_SCHEMA = Path(__file__).resolve().parents[1] / "services/source_ingestion/source_record.schema.json"
_SOURCE_RECORD_VALIDATOR = Draft7Validator(json.loads(SOURCE_RECORD_SCHEMA.read_text(encoding="utf-8")))
# Registry deployment stages deploy_authority.py admits for a paper RuntimeBinding.
PAPER_REGISTRY_STAGES = ("none", "paper")
# DeploymentPlan statuses runtime-manager admits for a forward replace without rollback_parent.
FORWARD_PLAN_STATUSES = ("approved", "executing")


def approval_decision_digest(evidence):
    """Canonical approval digest matching deploy_authority.py:636 (omits only null authorization_scope)."""
    dumped = (evidence if isinstance(evidence, ApprovalEvidence)
              else ApprovalEvidence.model_validate(evidence)).model_dump()
    encoded = json.dumps(
        {key: value for key, value in dumped.items() if key != "authorization_scope" or value is not None},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def template_strategy_id(tenant_id, template_id):
    """Canonical template strategy_id matching compile_template (template_demand_search.py:911)."""
    return "template-" + _template_digest([tenant_id, template_id])[:20]


def card_artifact_id(artifact):
    """Canonical card-rule artifact_id matching build_card_strategy_artifact (strategy_spec/conversion.py:341-346)."""
    parameters = artifact["parameters"]
    require(isinstance(parameters, dict), "card_registration_mismatch")
    data_source = identifier(parameters.get("data_source"))
    identity = hashlib.sha256(
        json.dumps(
            [identifier(artifact.get("strategy_id")), artifact["strategy_logic"], parameters, data_source],
            sort_keys=True, default=str,
        ).encode("utf-8")
    ).hexdigest()[:24]
    return f"card-rule-{identity}"


def paper_view(root, name):
    """The entry of a RegistryEntryView GET, whose derived and recorded stages are both paper-compatible."""
    body = read(root, name)
    require(body.get("deployment_stage") in PAPER_REGISTRY_STAGES, "not_paper_deployment_stage")
    summary = body["entry"].get("deployment_summary") or {}
    require(summary.get("current_stage") in (None, *PAPER_REGISTRY_STAGES), "not_paper_deployment_stage")
    return body["entry"]


def own_binding(row, tenant, persona):
    """No tenant or persona a binding states may be another one."""
    for stated in (row, row.get("metadata") or {}):
        require(stated.get("tenant_id") in (None, tenant), "foreign_binding")
        require(all(stated.get(key) in (None, persona) for key in ("persona_id", "sponsor_persona_id")),
                "foreign_binding")


def exact_instant(value):
    """Zone-aware non-future UTC timestamp keeping sub-second precision (for loader expiry checks)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.utcoffset() is not None and parsed <= datetime.now(timezone.utc), "invalid_time")
    return parsed.astimezone(timezone.utc)


def binding_metadata(row, *, artifact_id, strategy_id, capital_pool_id, persona_capital_binding_id, runtime_id):
    """Any scope metadata a RuntimeBinding carries must agree with its artifact, paper context and binding."""
    meta = row.get("metadata")
    if meta is None:
        return
    require(isinstance(meta, dict), "invalid_runtime_binding")
    for key, expected in (
        ("strategy_artifact_id", artifact_id),
        ("execution_context", "paper"),
        ("persona_capital_binding_id", persona_capital_binding_id),
        ("strategy_id", strategy_id),
        ("capital_pool_id", capital_pool_id),
        ("deployment_mode", "paper"),
        ("execution_mode", "paper"),
        ("runtime_id", runtime_id),
    ):
        if key in meta:
            match(meta, **{key: expected})


def resolved(node, params):
    """Expression with every declared constant substituted, so rule and template compare by value."""
    if isinstance(node, list):
        return [resolved(item, params) for item in node]
    if not isinstance(node, dict):
        return node
    if "const_param" in node:
        require(node["const_param"] in params, "undeclared_rule_constant")
        return {"const": number(params[node["const_param"]])}
    return {key: resolved(value, params) for key, value in node.items()}


def artifact_view(entry, artifact):
    """The envelope Registry requires of a StrategyArtifact view (_is_strategy_artifact_view)."""
    match(entry, registry_id=artifact["artifact_id"], version=artifact["version"],
          checksum=strategy_artifact_checksum(artifact), artifact_type=ArtifactType.EXECUTION_BUNDLE.value,
          strategy_id=artifact["strategy_id"],
          storage_ref=dict(backend=StorageBackend.INLINE.value, path="$.entry.metadata.strategy_artifact"))
    # The registry read spells unset lineage fields as null; the artifact omits them.
    match(dict(lineage=Lineage.from_dict(entry["lineage"]).to_dict()),
          lineage=Lineage.from_dict(artifact["lineage"]).to_dict())


def approved(entry, *, as_of=None, **scope):
    """The Governance decision Registry recorded on this entry, judged as of ``as_of`` or ``approved_at``.

    ``scope`` is what its proposer bound the decision to (persona, proposal, capital pool).
    """
    recorded = entry["approval_evidence"]
    match(recorded, decision_id=identifier(entry["approval_decision_id"]), tenant_id=entry["owner_tenant"],
          target_type="registry_entry", target_id=entry["registry_id"], target_version=entry["version"],
          candidate_digest=entry["checksum"], **scope)
    approved_at = exact_instant(entry["approved_at"])
    require(instant(recorded["decided_at"]) <= approved_at.replace(microsecond=0), "decided_after_approval")
    checked_at = approved_at if as_of is None else as_of
    require(approved_at.replace(microsecond=0) <= checked_at.replace(microsecond=0), "verified_before_approval")
    try:
        # A scoped approval admits only dev paper at zero capital; an unscoped one ignores the context.
        return ApprovalEvidence.model_validate(recorded).require_valid(
            now=checked_at,
            usage_context=ApprovalUsageContext(DEV_PAPER_ENVIRONMENT, "paper", 0.0))
    except ApprovalInvalid:
        raise Pending("approval_not_valid")


class Member:
    def __init__(self, root, tenant, persona):
        self.root, self.tenant, self.persona = root, tenant, persona
        self.entry = paper_view(root, "member.json")
        self.ref = identifier(self.entry["registry_id"])
        self.meta = self.entry["metadata"]
        match(self.entry, owner_tenant=tenant)
        match(self.meta, tenant_id=tenant, persona_id=persona, execution_context="paper", capital_scale_pct=0.0)
        self.artifact = self.meta["strategy_artifact"]
        self.checksum = strategy_artifact_checksum(self.artifact)
        # One identity everywhere, as the publisher requires before it pins a member.
        artifact_view(self.entry, self.artifact)
        self.ids = deterministic_provisioning_ids(ProvisioningRecord(
            tenant_id=tenant, idempotency_key="pool-publish", request_hash="",
            normalized_name="", persona_id=persona, request_payload={}))

    def factor_rule(self):
        match(self.artifact["strategy_logic"], kind="factor_rule_v1")
        validate_strategy_artifact(self.artifact)
        return dict(artifact_ref=self.ref, version=identifier(self.entry["version"]), checksum=self.checksum)

    def origin(self):
        cited = [r for r in self.artifact["provenance_refs"] if r.startswith(("registry:", "source:"))]
        require(cited, "no_source_or_template_cited")
        body = read(self.root, "origin.json")
        template_id = identifier(self.meta["template_id"])
        demand = identifier(self.meta["demand_ref"])
        if "source_record" in body:
            raw = body["source_record"]
            require(_SOURCE_RECORD_VALIDATOR.is_valid(raw), "source_record_schema_invalid")
            # The schema's date-time format is only an annotation to the validator.
            instant(raw["created_at"])
            record = SourceRecord.from_dict(raw)
            ref = "source:" + record.source_id
            require(ref in cited, "source_record_not_cited")
            require(not record.is_rejected, "source_record_rejected")
            # SourceRecord carries its tenant in metadata, not at the top level.
            match(record.metadata, tenant_id=self.tenant)
            # Card registration names the compiled artifact itself as its template.
            require(template_id == self.artifact["artifact_id"], "card_registration_mismatch")
            # build_card_strategy_artifact derives card-rule-<sha256[:24]> from (strategy_id, logic, parameters, data_source)
            # (strategy_spec/conversion.py:341-346).
            match(self.artifact, artifact_id=card_artifact_id(self.artifact))
            # A card's gate counts trials under its own strategy (ReplicationGate._resolve_family_id).
            match(self.meta, family_id=self.artifact["strategy_id"])
            # build_card_strategy_artifact binds source_strategy_spec_id to strategy_id (strategy_spec/conversion.py:354).
            match(self.artifact["lineage"], source_strategy_spec_id=self.artifact["strategy_id"])
            return dict(kind="source_record", ref=ref)
        template_entry = body["entry"]
        require(body.get("deployment_stage") in (None, *PAPER_REGISTRY_STAGES), "not_paper_deployment_stage")
        ref = "registry:" + identifier(template_entry["registry_id"])
        require(ref in cited, "template_not_cited")
        require(template_entry.get("owner_tenant") in (self.tenant, BUILTIN_TENANT), "foreign_template")
        template = validate_alpha_template(template_entry["metadata"][ALPHA_TEMPLATE_METADATA_KEY])
        match(template, template_id=template_id)
        # compile_template binds strategy_id to (tenant_id, template_id) (template_demand_search.py:911).
        match(self.artifact, strategy_id=template_strategy_id(self.tenant, template_id))
        # compile_template binds source_strategy_spec_id to artifact_id (template_demand_search.py:910,933).
        match(self.artifact["lineage"], source_strategy_spec_id=self.artifact["artifact_id"])
        # Trials are counted per source family (template_demand_search); no other family's count applies.
        match(self.meta, family_id=f"template:{template['origin']['library']}:{template['family']}")
        # build_alpha_template_registry_payload binds outer strategy_id, lineage, storage_ref and evaluation_summary
        # to the validated template definition (services/registry/alpha_template.py:290-312).
        match(template_entry, artifact_type=ArtifactType.ALPHA_TEMPLATE.value, strategy_id=template_id,
              checksum=alpha_template_definition_checksum(template),
              storage_ref=dict(backend=StorageBackend.INLINE.value,
                               path=f"$.entry.metadata.{ALPHA_TEMPLATE_METADATA_KEY}"))
        require(isinstance(template_entry["lineage"], dict), "mismatch_lineage")
        expected_origin_ref = f"{template['origin']['library']}:{template['origin']['ref']}"
        match(dict(lineage=Lineage.from_dict(template_entry["lineage"]).to_dict()),
              lineage=dict(source_dataset_refs=[expected_origin_ref]))
        template_summary = template_entry["evaluation_summary"]
        require(isinstance(template_summary, dict), "mismatch_evaluation_summary")
        match(template_summary, **{key: template[key] for key in (
            "template_id", "family", "scope", "status", "origin", "licence", "evaluation_ref")})
        if "duplicate_of" in template:
            match(template_summary, duplicate_of=template["duplicate_of"])
        elif "duplicate_of" in template_summary:
            require(False, "mismatch_duplicate_of")
        require(template["scope"] == "time_series" and template["status"] not in ("retired", "rejected"),
                "template_ineligible")
        params = self.artifact["parameters"]
        logic = self.artifact["strategy_logic"]
        require(resolved(logic["signal"], params) == resolved(template["expression"], template["parameters"]),
                "rule_differs_from_template")
        # compile_template fixes the positive-signal trading boundary (template_demand_search.py:923-929).
        positive = {"op": "gt", "args": [{"ref": "signal"}, {"const": 0.0}]}
        require(
            resolved(logic["entry"], params) == {"long_when": positive, "short_when": None}
            and resolved(logic["exit"], params) == {"max_holding_bars": None,
                                                    "flat_when": {"op": "not", "args": [positive]}}
            and resolved(logic["strength"], params) == {
                "op": "clip01", "args": [{"op": "abs", "args": [{"ref": "signal"}]}]},
            "rule_differs_from_template",
        )
        require(all(item in logic["inputs"] for item in template["inputs"]), "rule_inputs_differ_from_template")
        require(demand in self.artifact["lineage"]["source_run_ids"]
                and "research-demand:" + demand in self.artifact["provenance_refs"], "unbound_discovery_demand")
        return dict(kind="alpha_template", ref=ref, template_id=template_id)

    def oos_admission(self):
        proof = baseline(self.entry, self.tenant, self.persona, self.ref, self.checksum)
        # Template and card registration propose for the demand's persona, under the demand id.
        approved(self.entry, persona_id=self.persona, proposal_id=identifier(self.meta["demand_ref"]))
        # The registry gate derives these from one evaluation; the shared resolver does not recheck them.
        recorded = self.entry["replication_proof"]
        # A template run's gate names the artifact and the demand. Card registration (the artifact
        # is its own template) runs the gate on the card's StrategySpec, under the revalidation
        # run whose backtest is bt-<run id> (AlphaRevalidationWorker).
        card = self.meta["template_id"] == self.ref
        if self.meta["template_id"] != self.ref:
            match(recorded, candidate_id=self.ref)
            match(recorded["metadata"], source_task_id=self.meta["demand_ref"])
        verdict = recorded["owner_verified_binding"]["gate_verdict"]
        require(re.fullmatch(r"sha256:[0-9a-f]{64}", recorded["owner_verified_binding"]["evaluation_digest"]),
                "invalid_evaluation_digest")
        details = self.gate_details(recorded)
        if card:
            match(details, backtest_run_id="bt-" + identifier(recorded["candidate_id"]))
        self.mechanism_check(recorded)
        match(verdict, admission_status="admitted", verdict_digest=real_backtest_verdict_digest(details),
              **{key: details[key] for key in ("family_id", "trial_count", "mandate_max_drawdown")})
        summary = self.entry["evaluation_summary"]
        match(details, out_of_sample_round_trips=summary["round_trips"], fill_convention=summary["fill_convention"],
              **({"trial_count": summary["trial_count"]} if "trial_count" in summary else {}))
        self.gate_checks(details)
        # The run the gate summarised is the run it judged.
        if "backtest_summary" in (recorded.get("metadata") or {}):
            match(recorded["metadata"], backtest_summary=details)
        match(details, family_id=identifier(self.meta["family_id"]))
        match(self.entry["evaluation_summary"], persona_id=self.persona,
              **{key: identifier(self.meta[key]) for key in ("demand_ref", "template_id", "family_id")})
        return dict(backtest_run_id=proof["backtest_run_id"], oos_sharpe=proof["oos_sharpe"],
                    approval_decision_id=identifier(self.entry["approval_decision_id"]))

    def gate_details(self, proof):
        """The criteria verdict of the registry gate (verify_admitted_replication_proof), on the recorded results."""
        # Older proofs carry only admission_status; a stated replication status must agree with it.
        if "replication_status" in proof:
            match(proof, replication_status="passed")
        config = GateConfig()
        results = proof["replication_results"]
        for criterion in config.get_required_criteria():
            found = [r for r in results if r["criterion_id"] == criterion.criterion_id]
            require(len(found) == 1 and found[0]["passed"] is True, "required_criterion_not_passed")
        optional = {c.criterion_id for c in config.get_optional_criteria()}
        passed = [r["passed"] is True for r in results if r["criterion_id"] in optional]
        require(not passed or sum(passed) / len(passed) >= config.ADMISSION_THRESHOLD_OPTIONAL,
                "optional_criteria_below_threshold")
        # What the gate summarised about these results must be what the results say.
        stated = proof.get("metadata") or {}
        for key, value in (("passed_all_required", True),
                           ("optional_pass_rate", sum(passed) / len(passed) if passed else 1.0)):
            if key in stated:
                match(stated, **{key: value})
        return next(r["details"] for r in results if r["criterion_id"] == "real_backtest_validation")

    def mechanism_check(self, proof):
        """ReplicationGate vetoes a contradicted card mechanism whatever the other criteria say."""
        found = [r for r in proof["replication_results"] if r["criterion_id"] == "mechanism_stage"]
        require(len(found) == 1 and found[0]["passed"] is True, "mechanism_veto")
        status = found[0]["details"]["mechanism_status"]
        require(status in (MECHANISM_TESTED, MECHANISM_UNTESTED), "mechanism_veto")
        # Every other place the proof or entry states the status must say the same.
        for holder in (proof, proof.get("metadata"), self.meta):
            for stated in (holder, (holder or {}).get("mechanism")):
                if "mechanism_status" in (stated or {}):
                    match(stated, mechanism_status=status)

    def gate_checks(self, details):
        """The gate's checks, recomputed from the figures it recorded (PromotionGate, ReplicationGate).

        The full backtest evaluation is not an owner readback, so its protocol and benchmark
        prerequisites rest on the registry's verification at registration.
        """
        config = GateConfig()
        costs = details["transaction_costs"]
        require(all(abs(number(costs[key]) - rate) <= 1e-9 for key, rate in (
                    ("commission_rate", TAIWAN_BROKER_COMMISSION_RATE),
                    ("equity_transaction_tax_rate", TAIWAN_EQUITY_TRANSACTION_TAX_RATE),
                    ("etf_transaction_tax_rate", TAIWAN_ETF_TRANSACTION_TAX_RATE)))
                and costs["applied_on_every_fill"] is True
                and isinstance(costs["citations"], dict) and bool(costs["citations"]),
                "transaction_costs_not_applied")
        history = details["history_check"]
        require(history["sufficient"] is True
                and number(history["calendar_days"]) >= config.min_history_calendar_days
                and number(history["trading_days"]) >= config.min_history_trading_days, "insufficient_history")
        trials = details["trial_count"]
        require(type(trials) is int and trials > 0, "invalid_trial_count")
        deflation = config.compute_deflated_sharpe_threshold(trials)
        # The gate judges against the family lifetime total, and records the threshold it derived from it.
        match(details, family_total_trial_count=trials,
              **{key: float(deflation[key]) for key in (
                  "base_sharpe_threshold", "sharpe_haircut", "deflated_sharpe_threshold")})
        # Only the daily gate is recomputed here; intraday evidence has its own thresholds.
        require("intraday" not in details and all(stated in (None, DAILY_BAR_FREQUENCY) for stated in (
                    self.artifact["parameters"].get("bar_frequency"), details.get("trial_frequency"))),
                "not_daily_backtest")
        # A passed daily run has no undefined Sharpe and no failed check.
        require(details.get("undefined_sharpe") in (None, {}), "undefined_sharpe_recorded")
        # Per-window instrument counts are optional, but a finite Sharpe needs at least one instrument.
        raw_counts = details.get("sharpe_instruments")
        if raw_counts is not None:
            require(isinstance(raw_counts, dict), "no_defined_sharpe_instrument")
            fold_counts = raw_counts.get("walk_forward_folds")
            require(fold_counts is None or isinstance(fold_counts, dict), "no_defined_sharpe_instrument")
            windows = [v for k, v in raw_counts.items() if k != "walk_forward_folds"] + list((fold_counts or {}).values())
            for window in windows:
                require(isinstance(window, dict), "no_defined_sharpe_instrument")
                defined = window.get("defined")
                require(defined is None or (type(defined) is int and defined > 0), "no_defined_sharpe_instrument")
        run = identifier(details["backtest_run_id"])
        self.screen_check(details, run)
        require(details["artifact_ref"] in (
                    f"vectorbt://backtest-runs/{run}",
                    dict(artifact_type="backtest_run", uri=f"backtest://{run}", run_id=run)),
                "backtest_run_ref_mismatch")
        mandate = number(details["mandate_max_drawdown"])
        require(mandate <= config.max_oos_drawdown, "looser_than_gate_policy")
        sharpe, in_sample, hold = (number(details[key]) for key in (
            "out_of_sample_sharpe_ratio", "in_sample_sharpe_ratio", "buy_and_hold_sharpe_ratio"))
        number(details["out_of_sample_total_return"])
        # One frequency's trials are part of the family total, never more than it.
        frequency_trials = details["frequency_trial_count"]
        require(type(frequency_trials) is int and 0 < frequency_trials <= trials, "invalid_trial_count")
        match(details, deflated_sharpe_ratio=sharpe - deflation["sharpe_haircut"])
        number(details["tw_0050_sharpe_ratio"])
        folds = [number(v) for v in details["walk_forward_fold_sharpes"]]
        returns = [number(v) for v in details["walk_forward_fold_returns"]]
        positive = [v for v in returns if v > 0]
        share = max(positive) / sum(positive) if positive else 1.0
        expected = dict(
            sharpe_values_finite=True,
            oos_sharpe_positive_after_costs=sharpe > 0,
            oos_sharpe_exceeds_deflated_threshold=sharpe > deflation["deflated_sharpe_threshold"],
            oos_sharpe_beats_buy_and_hold=sharpe > hold,
            oos_max_drawdown_within_mandate=abs(number(details["out_of_sample_max_drawdown"])) <= mandate,
            oos_minimum_round_trips_met=number(details["out_of_sample_round_trips"]) >= config.min_oos_round_trips,
            walk_forward_consistent_across_folds=(
                len(folds) >= config.walk_forward_folds and all(v > 0 for v in folds)
                # At least two profitable folds, and no single fold holds all the profit.
                and len(positive) >= 2 and share < 1.0))
        failed = [name for name, ok in expected.items() if not ok]
        require(not failed, "gate_threshold_not_met:" + ",".join(failed))
        require(details["checks"] == expected, "gate_checks_incomplete")
        # The gate takes both lists from the same folds.
        require(len(returns) == len(folds), "fold_count_mismatch")
        match(details, max_fold_profit_share=share)

    def screen_check(self, details, run):
        """The recorded screened-versus-whole-boundary comparison is of this run and was won.

        Like the gate, only the default screen and a registered entry-only form need no comparison.
        """
        if "screen_contribution" not in details:
            require("screen" not in self.artifact["strategy_logic"]
                    or ReplicationGate._is_unmodified_default_screen(self.artifact)
                    or ReplicationGate._is_registered_entry_only(self.artifact), "screen_not_compared")
            return
        screen = details["screen_contribution"]
        required = GateConfig().min_screen_oos_sharpe_improvement
        match(screen, status="contributes", screened_backtest_run_id=run,
              control_backtest_run_id=run + "-entry-only", required_sharpe_improvement=required,
              screened_oos_sharpe=details["out_of_sample_sharpe_ratio"],
              screened_oos_total_return=details["out_of_sample_total_return"])
        # The control the gate ran: this artifact's rules over every symbol of a non-empty market.
        boundary = screen["boundary_symbols"]
        require(isinstance(boundary, list) and bool(boundary)
                and boundary == sorted({identifier(s) for s in boundary}), "screen_boundary_invalid")
        control = ReplicationGate._whole_boundary_control_artifact(self.artifact, list(boundary))
        match(screen, control_artifact_checksum=strategy_artifact_checksum(control))
        # An undefined control Sharpe falls back to after-cost total return, as the gate does.
        by_sharpe = screen["control_oos_sharpe"] is not None
        metric = "sharpe" if by_sharpe else "total_return"
        improvement = number(screen["screened_oos_" + metric]) - number(screen["control_oos_" + metric])
        match(screen, comparison_metric="oos_" + metric, oos_improvement=improvement,
              oos_sharpe_improvement=improvement if by_sharpe else None)
        require(improvement > (required if by_sharpe else 0.0), "screen_adds_nothing")

    def published(self):
        pool = read(self.root, "pool.json")
        history = read(self.root, "history.json")["data"]
        entry = publication(pool, history, self.tenant, self.persona, pool.get("pool_version"))
        version = pool["pool_version"]
        label = f"pool-{self.ids.token}-v{version}"
        # The coordinator derives every publication identity from the persona and the pool version.
        match(entry, envelope_artifact_id=f"artifact-persona-{label}", envelope_version=f"1.{version}.0",
              deployment_plan_id=f"plan-persona-{label}", approval_decision_id=f"apv-persona-{label}")
        # The history keeps every version; only the current envelope may be reported as published or running.
        match(history["current_envelope"], pool_version=version, artifact_id=entry["envelope_artifact_id"],
              version=entry["envelope_version"], plan_id=entry["deployment_plan_id"])
        return pool, entry

    def pool_publication(self):
        pool, published = self.published()
        live = [m for m in pool["members"] if m["artifact_ref"] == self.ref and m["stage"] != "removed"]
        require(len(live) == 1, "not_a_live_pool_member")
        member = live[0]
        # The owner contract admits only trial, active and (excluded above) removed members.
        PoolMember.model_validate(member)
        joined_at = identifier(member["joined_at"])
        require(instant(joined_at) <= instant(pool["created_at"]), "joined_after_pool_created")
        # persona_strategy_pool.py:354-364,562 requires the member entry to be approved before entering the pool.
        require(instant(self.entry["approved_at"]) <= instant(pool["created_at"]),
                "member_approved_after_pool_created")
        match(member, checksum=self.checksum, baseline_ref=identifier(self.entry["approval_decision_id"]))
        if member.get("demand_ref") is not None:
            match(member, demand_ref=self.meta.get("demand_ref"))
        pin = next(p for p in published["members"] if p["artifact_ref"] == self.ref)
        weight, virtual = trial_publication(member, float(load_policy().trial_risk_cap))
        match(pin, version=self.entry["version"], virtual_only=virtual, joined_at=joined_at)
        require(number(pin["risk_weight"]) == float(weight), "publication_weight")
        require(not virtual and float(weight) > 0, "no_paper_risk_weight")

        proposal_id = f"persona-pool-publish-pool-{self.ids.token}-v{pool['pool_version']}"
        previous = published["previous"]
        previous_id = identifier(previous["artifact_id"])
        envelope_entry = paper_view(self.root, "envelope.json")
        match(envelope_entry, registry_id=published["envelope_artifact_id"], owner_tenant=self.tenant,
              version=published["envelope_version"], artifact_state="approved",
              strategy_id=self.ids.strategy_id, artifact_type="execution_bundle",
              approval_decision_id=published["approval_decision_id"],
              producer_run_id=proposal_id, rollback_target=previous_id)
        # The coordinator's pool-envelope proposal (publish_pool_envelope).
        approved(envelope_entry, persona_id=self.persona, capital_pool_id=self.ids.capital_pool_id,
                 proposal_id=proposal_id)
        # What the coordinator registers for a pool envelope: paper only, this pool version.
        match(envelope_entry["evaluation_summary"], admission="persona_pool_envelope", execution_context="paper",
              capital_scale_pct=0.0, pool_version=pool["pool_version"])
        # The publication scope the coordinator stamps on the registry entry.
        match(envelope_entry["metadata"], tenant_id=self.tenant, persona_id=self.persona,
              execution_context="paper", capital_scale_pct=0.0, capital_pool_id=self.ids.capital_pool_id,
              persona_capital_binding_id=self.ids.persona_capital_binding_id,
              pool_version=pool["pool_version"], pool_digest=published["pool_digest"],
              previous_envelope_id=previous_id, previous_envelope_version=identifier(previous["version"]),
              rollback_target_registry_id=previous_id)
        envelope = envelope_entry["metadata"]["strategy_artifact"]
        validate_strategy_artifact(envelope)
        require(is_portfolio(envelope), "not_a_portfolio_envelope")
        match(envelope, artifact_id=published["envelope_artifact_id"], version=published["envelope_version"],
              strategy_id=self.ids.strategy_id)
        require(previous_id in envelope["lineage"]["parent_registry_ids"], "previous_envelope_not_in_lineage")
        artifact_view(envelope_entry, envelope)
        match(envelope["parameters"], pool_version=pool["pool_version"], pool_digest=published["pool_digest"])
        pinned = [m for m in envelope["strategy_logic"]["members"] if m["member_id"] == self.ref]
        require(len(pinned) == 1, "member_not_in_envelope")
        # Envelope validation already ties checksum and version to the embedded artifact.
        match(pinned[0], checksum=self.checksum, version=self.entry["version"], virtual_only=virtual,
              joined_at=joined_at)
        require(number(pinned[0]["risk_weight"]) == float(weight), "publication_weight")
        return dict(pool_version=pool["pool_version"], stage=member["stage"],
                    envelope_artifact_id=published["envelope_artifact_id"],
                    envelope_version=published["envelope_version"])

    def paper_runtime(self):
        pool, published = self.published()
        envelope = paper_view(self.root, "envelope.json")
        match(envelope, registry_id=published["envelope_artifact_id"], version=published["envelope_version"],
              owner_tenant=self.tenant, approval_decision_id=published["approval_decision_id"])
        body = read(self.root, "bindings.json")
        rows = _rows(body)
        require(rows is not None and not _surface_problem(body, "runtime_binding_list"),
                "runtime_binding_read_unavailable")
        require(all(isinstance(r, dict) for r in rows), "invalid_runtime_binding")
        ids = self.ids
        live = [r for r in rows if r.get("capital_pool_id") == ids.capital_pool_id
                and r.get("status") not in TERMINAL_RUNTIME_BINDING_STATUSES]
        require(live, "published_but_not_running")
        require(len(live) == 1, "ambiguous_running_binding")
        binding = live[0]
        binding_id = identifier(binding["binding_id"])
        require(sum(1 for r in rows if r.get("binding_id") == binding_id) == 1, "duplicate_binding_id")
        match(binding, status=RUNNING_STATUS, artifact_id=published["envelope_artifact_id"],
              artifact_version=published["envelope_version"], deployment_mode="paper",
              persona_capital_binding_id=ids.persona_capital_binding_id,
              plan_id=published["deployment_plan_id"])
        # Running now: already in effect, and never retired.
        effective_at = instant(binding["effective_at"])
        require(binding.get("retired_at") is None, "binding_retired")
        # A forward replacement carries no rollback lineage (RuntimeManagerService.forward_replace drops both).
        require(all(binding.get(key) is None for key in ("rollback_parent", "rollback_action_type")),
                "rollback_binding")
        # The publication plan's scope, as runtime-manager persisted it on the binding.
        match(binding["metadata"], strategy_id=ids.strategy_id, tenant_id=self.tenant, persona_id=self.persona,
              execution_context="paper", pool_version=pool["pool_version"],
              persona_capital_binding_id=ids.persona_capital_binding_id)
        require(binding.get("execution_mode") in (None, "paper"), "not_paper_execution")
        own_binding(binding, self.tenant, self.persona)
        for stated in (binding, binding.get("metadata") or {}):
            require(stated.get("strategy_id") in (None, ids.strategy_id), "foreign_binding")
        require(not validate_binding(RuntimeBinding.from_dict(binding)), "invalid_runtime_binding")
        runtime_id = identifier(binding["runtime_id"])
        binding_metadata(binding, artifact_id=published["envelope_artifact_id"], strategy_id=ids.strategy_id,
                         capital_pool_id=ids.capital_pool_id,
                         persona_capital_binding_id=ids.persona_capital_binding_id, runtime_id=runtime_id)
        # The load proof of the formal paper publication, which always replaces the running paper binding
        # (publish_pool_envelope): same plan, artifact, approval, persona, binding and replaced binding.
        saga = dict(plan_id=published["deployment_plan_id"], capital_pool_id=ids.capital_pool_id,
                    artifact_id=published["envelope_artifact_id"], artifact_version=published["envelope_version"],
                    current_stage="paper", target_stage="paper", runtime_action="replace_binding",
                    strategy_id=ids.strategy_id, approval_decision_id=published["approval_decision_id"])
        attestation = binding["metadata"].get("authoritative_loader_attestation") or {}
        source_id = attestation.get("deployment_plan_binding_id")
        require(validate_authoritative_readback(
                    saga=saga, binding=binding, expected_binding_id=binding_id,
                    expected_persona_capital_binding_id=ids.persona_capital_binding_id,
                    expected_sponsor_persona_id=self.persona, expected_source_binding_id=source_id) is None,
                "load_attestation_mismatch")
        verified_exact = exact_instant(attestation["verified_at"])
        verified_at = verified_exact.replace(microsecond=0)
        require(instant(pool["created_at"]) <= verified_at, "verified_before_pool_created")
        require(verified_at <= effective_at, "effective_before_verification")
        # The loader admitted this load under the envelope decision's own scope, which must admit dev paper.
        scope = attestation.get("approval_authorization_scope")
        require(scope == envelope["approval_evidence"].get("authorization_scope"), "approval_scope_mismatch")
        try:
            enforce_authorization_scope(scope, ApprovalUsageContext(DEV_PAPER_ENVIRONMENT, "paper", 0.0))
        except (AuthorizationScopeError, UsageContextViolation):
            raise Pending("approval_scope_not_dev_paper")
        # Re-verify the envelope approval as of loader verification time (deploy_authority.py:465,651).
        envelope_approval = approved(
            envelope, as_of=verified_exact, persona_id=self.persona, capital_pool_id=ids.capital_pool_id,
            proposal_id=f"persona-pool-publish-pool-{ids.token}-v{pool['pool_version']}")
        approval_actor = str(envelope_approval.actor_id or "").strip()
        require(bool(approval_actor), "approval_not_valid")
        previous = published["previous"]
        # What deploy_authority.py read from the publication plan and capital owner when it admitted the load.
        match(attestation, tenant_id=self.tenant, deployment_plan_current_stage="paper",
              artifact_checksum=strategy_artifact_checksum(envelope["metadata"]["strategy_artifact"]),
              approval_actor_id=approval_actor,
              approval_decision_sha256=approval_decision_digest(envelope_approval),
              deployment_plan_transition_type="replace", deployment_plan_runtime_action="replace_binding",
              allowed_deployment_scope="paper", persona_capital_binding_status="active",
              single_runtime_enforced=True)
        # Forward replace has no rollback_parent (runtime_manager/service.py:948, deploy_authority.py:199).
        require(attestation.get("plan_status") in FORWARD_PLAN_STATUSES, "invalid_plan_status")
        require(attestation["registry_deployment_stage"] in PAPER_REGISTRY_STAGES, "not_paper_deployment_stage")
        scale = attestation["deployment_plan_scale"]
        match(scale, capital_scale_pct=0.0, gross_scale_pct=100.0)
        require(not scale.get("ramp_schedule"), "capital_ramp_scheduled")
        match(attestation["deployment_plan_rollback"], target_artifact_id=previous["artifact_id"],
              target_version=previous["version"], action_type="pause_then_replace")
        parent_rows = [r for r in rows if r.get("binding_id") == source_id]
        require(len(parent_rows) == 1,
                "duplicate_binding_id" if len(parent_rows) > 1 else "replaced_binding_unverified")
        parent_id, error = verify_forward_replace_parent(
            client={source_id: parent_rows[0]}, saga=saga, binding=binding,
            persona_capital_binding_id=ids.persona_capital_binding_id, require_parent=True)
        require(error is None and parent_id == source_id, "replaced_binding_unverified")
        # RuntimeBindingStore.cutover retires the source it replaces.
        parent = parent_rows[0]
        match(parent, status="retired", artifact_id=previous["artifact_id"], artifact_version=previous["version"])
        parent_retired_at = instant(parent["retired_at"])
        require(instant(parent["effective_at"]) <= parent_retired_at, "retired_before_effective")
        # RuntimeManagerService.forward_replace creates the child before cutover retires its source.
        require(effective_at <= parent_retired_at, "parent_retired_before_replacement")
        require(not validate_binding(RuntimeBinding.from_dict(parent)), "invalid_runtime_binding")
        own_binding(parent, self.tenant, self.persona)
        require(parent.get("strategy_id") in (None, ids.strategy_id), "foreign_binding")
        binding_metadata(parent, artifact_id=previous["artifact_id"], strategy_id=ids.strategy_id,
                         capital_pool_id=ids.capital_pool_id,
                         persona_capital_binding_id=ids.persona_capital_binding_id, runtime_id=runtime_id)
        return dict(runtime_id=runtime_id, capital_pool_id=ids.capital_pool_id)


def _segment(judge):
    try:
        return dict(status="passed", **judge())
    except Pending as exc:
        return dict(status="missing", reason=str(exc))
    except (KeyError, TypeError, ValueError, AttributeError, StopIteration, OSError) as exc:
        # Only the error class: readback contents never reach the report.
        return dict(status="missing", reason="unreadable:" + type(exc).__name__)


def evaluate(root, tenant, persona):
    try:
        member = Member(Path(root), identifier(tenant), identifier(persona))
    except (Pending, KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
        reason = str(exc) if isinstance(exc, Pending) else "unreadable:" + type(exc).__name__
        return dict(passed=False, member=dict(status="missing", reason=reason),
                    segments={name: dict(status="missing", reason="member_unverified") for name in SEGMENTS})
    segments = {name: _segment(getattr(member, name)) for name in SEGMENTS}
    return dict(passed=all(s["status"] == "passed" for s in segments.values()),
                member=dict(status="passed", tenant_id=tenant, persona_id=persona, artifact_ref=member.ref),
                segments=segments)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--snapshot", required=True, help="directory of owner GET readbacks for one member")
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--persona", required=True)
    args = parser.parse_args(argv)
    report = evaluate(args.snapshot, args.tenant, args.persona)
    print(json.dumps(report, sort_keys=True, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
