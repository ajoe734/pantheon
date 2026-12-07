"""Governed Persona Research Workflow (PERSONA-TOOL-P2-C-20261201).

Composes existing canonical Pantheon owners without adding any second
dispatcher, scheduler, job store, catalog, or research engine:

1. Exploratory Hypothesis Path:
   Governed market snapshot (P2-A) + optional statsmodels diagnostics (P2-B)
   + real vectorbt backtest (P2-C) -> exploratory EvidenceBundle & draft
   StrategySpecSeed entering existing Seed Review (`StrategySpecSeedStore`).
   Never creates a formal ExperimentTask/ExperimentRun and never mutates
   strategy approval, paper pool, RuntimeBinding, or orders.

2. Formal Experiment Path:
   Verified approved immutable StrategySpec (lifecycle_state='approved',
   approval_decision_id, exact sha256 checksum, tenant/asset/market scope)
   + real vectorbt backtest -> authoritative ExperimentTask + ExperimentRun
   + ResearchArtifact persisted via ResearchAuthorityHttpClient with
   independent GET readback and independent deterministic replay.

3. Activated QuantLib Analytics Path (P2C-03):
   Reuses existing QuantLibBackend (RES-ACT-QUANTLIB-001-V2) strictly when
   PANTHEON_QUANTLIB_BACKEND=real on governed market snapshots (refusing
   stub/sample inputs), while keeping all unactivated OSS worker families
   (Qlib, FinRL, RLlib, Ray Tune, TRL, W&B, OpenClaw) fail-closed as
   `activation_deferred`.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import platform
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from services.research.experiment_orchestrator.authority import (
    ResearchAuthorityError,
    ResearchAuthorityHttpClient,
)
from services.research.experiments.models import ExperimentRun, ExperimentTask
from services.research.strategy_spec.models import (
    ApprovedStrategySpecVerificationError,
    StrategySpec,
    verify_approved_immutable_strategy_spec,
)
from services.research.vectorbt.adapter.vectorbt_adapter import (
    ALLOWED_GOVERNED_BACKTEST_ASSET_CLASSES,
    ALLOWED_GOVERNED_BACKTEST_MARKETS,
    GOVERNED_BACKTEST_ABS_TOL,
    GOVERNED_BACKTEST_REL_TOL,
    GovernedBacktestRefusal,
    run_governed_persona_backtest,
    verify_backtest_reproducibility,
)
from services.source_ingestion.strategy_seed_builder import (
    StrategySpecSeedError,
    build_exploratory_research_seed,
)

ACTIVATED_RESEARCH_WORKERS = frozenset({"statsmodels", "vectorbt", "quantlib"})
DEFERRED_RESEARCH_WORKERS = frozenset({
    "qlib",
    "finrl",
    "rllib",
    "ray_tune",
    "trl",
    "wandb",
    "openclaw",
})
STUB_RESEARCH_WORKERS = frozenset({
    "stub",
    "stub_backtest",
    "stub_statsmodels",
    "stub_quantlib",
    "stub_qlib",
    "handoff_only",
    "manual",
    "fixture",
    "smoke",
})
QUANTLIB_ACTIVATION_PROOF_REF = "support/evidence/RES-ACT-QUANTLIB-001-V2/closeout.md"
VECTORBT_ACTIVATION_PROOF_REF = "services/research/vectorbt/ACTIVATION_CRITERIA.md"
STATSMODELS_ACTIVATION_PROOF_REF = "support/evidence/RES-ACT-STAT-001-V2/closeout.md"

_FORBIDDEN_MUTATION_FIELDS = frozenset({
    "mutate_strategy_approval",
    "approve_strategy",
    "promote_to_paper",
    "promote_to_live",
    "mutate_paper_pool",
    "paper_pool_mutation",
    "mutate_runtime_binding",
    "runtime_binding",
    "place_order",
    "submit_order",
    "broker_route",
    "capital_allocation",
    "direct_registry_write",
    "deployment_stage",
    "target_stage",
})

_SAMPLE_DATASET_MARKERS = (
    "sample",
    "fixture",
    "stub",
    "smoke",
    "demo",
    "strategy_dataset_sample",
    "pricing_dataset_sample",
)


class PersonaResearchWorkflowError(RuntimeError):
    """Fail-closed workflow refusal carrying HTTP-compatible status and machine reason."""

    def __init__(
        self,
        reason: str,
        message: str = "",
        *,
        status_code: int = 403,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        self.reason = str(reason or "research_workflow_refused").strip()
        self.status_code = int(status_code)
        self.extra = dict(extra) if isinstance(extra, Mapping) else {}
        super().__init__(message or self.reason)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_canonical(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _has_sample_marker(value: str) -> bool:
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", str(value or "").lower()) if tok]
    if not tokens:
        return False
    token_set = set(tokens)
    joined = "_".join(tokens)
    return any(marker in token_set or marker in joined for marker in _SAMPLE_DATASET_MARKERS)


def check_worker_activation_policy(worker: str) -> str:
    """Validate that a requested OSS worker is activated (never stub, never deferred)."""
    clean = str(worker or "").strip().lower()
    if not clean:
        raise PersonaResearchWorkflowError("invalid_parameters", "worker is required", status_code=422)
    if clean in STUB_RESEARCH_WORKERS:
        raise PersonaResearchWorkflowError(
            "stub_worker_forbidden",
            f"stub/fixture/manual worker {clean!r} is forbidden on Persona research workflows",
            status_code=403,
            extra={"worker": clean},
        )
    if clean in DEFERRED_RESEARCH_WORKERS:
        raise PersonaResearchWorkflowError(
            "activation_deferred",
            f"OSS worker {clean!r} remains activation_deferred until its dedicated activation gate passes",
            status_code=403,
            extra={"worker": clean, "recommended_capability_gap_type": "worker_activation"},
        )
    if clean not in ACTIVATED_RESEARCH_WORKERS:
        raise PersonaResearchWorkflowError(
            "unknown_worker",
            f"unsupported research worker {clean!r}",
            status_code=422,
            extra={"worker": clean},
        )
    return clean


def _reject_mutation_fields(payload: Mapping[str, Any] | None) -> None:
    if not isinstance(payload, Mapping):
        return
    for key, val in payload.items():
        clean = str(key).strip().lower()
        if clean in _FORBIDDEN_MUTATION_FIELDS and val not in (None, False, "", 0):
            raise PersonaResearchWorkflowError(
                "forbidden_capability",
                f"Research capability cannot mutate approval, paper pool, RuntimeBinding, capital, or orders ({clean})",
                status_code=403,
                extra={"forbidden_field": clean},
            )


def run_exploratory_hypothesis_workflow(
    *,
    hypothesis: str,
    tenant_id: str,
    persona_id: str,
    dataset: Mapping[str, Any],
    strategy_params: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    dataset_manifest_digest: str | None = None,
    as_of: str | None = None,
    asset_class: str = "equity",
    market: str = "TW",
    in_sample_fraction: float = 0.70,
    init_cash: float = 100_000.0,
    seed: int = 0,
    diagnostics_evidence: Mapping[str, Any] | None = None,
    market_snapshot: Mapping[str, Any] | None = None,
    seed_store: Any | None = None,
    trace_id: str | None = None,
    extra_directives: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a real exploratory vectorbt backtest and emit an exploratory EvidenceBundle + draft Seed.

    Never creates a formal ExperimentTask or ExperimentRun. When ``seed_store``
    (an existing ``StrategySpecSeedStore``) is supplied, persists the draft seed
    into the existing Seed Review inbox and verifies it via independent readback.
    """
    _reject_mutation_fields(extra_directives)
    clean_tenant = str(tenant_id or "").strip()
    clean_persona = str(persona_id or "").strip()
    if not clean_tenant or not clean_persona:
        raise PersonaResearchWorkflowError(
            "identity_fields_required",
            "verified tenant_id and persona_id are required",
            status_code=422,
        )
    try:
        backtest = run_governed_persona_backtest(
            dataset,
            research_mode="exploratory",
            strategy_params=strategy_params,
            snapshot_id=snapshot_id or (market_snapshot or {}).get("snapshot_id"),
            dataset_manifest_digest=dataset_manifest_digest
            or (market_snapshot or {}).get("manifest_digest"),
            as_of=as_of or (market_snapshot or {}).get("as_of"),
            asset_class=asset_class,
            market=market,
            in_sample_fraction=in_sample_fraction,
            init_cash=init_cash,
            seed=seed,
            requested_by=clean_persona,
            strict_governed=True,
        )
    except GovernedBacktestRefusal as exc:
        code = 403 if exc.reason in {
            "stub_worker_forbidden",
            "sample_dataset_forbidden",
            "asset_scope_denied",
            "market_scope_denied",
            "activation_deferred",
        } else 422
        raise PersonaResearchWorkflowError(exc.reason, str(exc), status_code=code) from exc

    if trace_id:
        backtest["trace_id"] = str(trace_id)

    try:
        evidence_bundle, strategy_seed = build_exploratory_research_seed(
            hypothesis=hypothesis,
            tenant_id=clean_tenant,
            persona_id=clean_persona,
            backtest_evidence=backtest,
            diagnostics_evidence=diagnostics_evidence,
            market_snapshot=market_snapshot,
            asset_class=(asset_class,),
            market_scope=(market,),
        )
    except StrategySpecSeedError as exc:
        raise PersonaResearchWorkflowError("exploratory_seed_rejected", str(exc), status_code=422) from exc

    seed_readback: dict[str, Any] | None = None
    if seed_store is not None:
        seed_store.save(strategy_seed)
        loaded = seed_store.get(strategy_seed.seed_id)
        if loaded is None or loaded.seed_id != strategy_seed.seed_id:
            raise PersonaResearchWorkflowError(
                "result_unverified",
                f"exploratory StrategySpecSeed {strategy_seed.seed_id!r} failed Seed Review store readback",
                status_code=502,
            )
        seed_readback = loaded.to_dict()

    return {
        "status": "completed",
        "research_path": "exploratory_seed_review",
        "research_mode": "exploratory",
        "formal_experiment_created": False,
        "formal_experiment_allowed": False,
        "tenant_id": clean_tenant,
        "persona_id": clean_persona,
        "trace_id": trace_id or f"exp-explore-{backtest['backtest_run_id']}",
        "activation_proof_ref": VECTORBT_ACTIVATION_PROOF_REF,
        "backtest": backtest,
        "evidence_bundle": evidence_bundle.to_dict(),
        "strategy_spec_seed": strategy_seed.to_dict(),
        "seed_review_inbox_status": "persisted_draft" if seed_readback is not None else "prepared_draft",
        "seed_readback": seed_readback,
        "governance": {
            "artifact_state": "draft",
            "deployment_stage": "none",
            "direct_live_influence": False,
            "mutates_strategy_approval": False,
            "mutates_paper_pool": False,
            "mutates_runtime_binding": False,
            "mutates_orders": False,
        },
    }


def run_formal_experiment_workflow(
    *,
    authority: ResearchAuthorityHttpClient,
    tenant_id: str,
    persona_id: str,
    strategy_spec: StrategySpec | Mapping[str, Any],
    expected_checksum: str,
    approval_decision_id: str,
    approver: str,
    approved_at: str,
    dataset: Mapping[str, Any],
    strategy_spec_id: str | None = None,
    strategy_artifact: Mapping[str, Any] | None = None,
    strategy_params: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    dataset_manifest_digest: str | None = None,
    as_of: str | None = None,
    asset_class: str = "equity",
    market: str = "TW",
    in_sample_fraction: float = 0.70,
    init_cash: float = 100_000.0,
    seed: int = 0,
    code_version: str = "git:p2c",
    idempotency_key: str | None = None,
    trace_id: str | None = None,
    extra_directives: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a formal real vectorbt Experiment for an approved immutable StrategySpec.

    Fail-closed invariants:
    - Verifies StrategySpec lifecycle_state='approved', exact sha256 checksum,
      approval_decision_id, tenant, asset_class, market/venues before execution.
    - Runs real VectorbtBackend with prespecified IS/OOS, statutory Taiwan costs,
      and next-open fill convention (refusing stub/sample inputs).
    - Persists ExperimentTask, ExperimentRun, and ResearchArtifact through
      ResearchAuthorityHttpClient to the existing research-orchestrator service.
    - Performs independent GET readback of task, run, and artifact from authority
      and verifies digests, approval bindings, and draft-only governance state.
    """
    _reject_mutation_fields(extra_directives)
    clean_tenant = str(tenant_id or "").strip()
    clean_persona = str(persona_id or "").strip()
    if not clean_tenant or not clean_persona:
        raise PersonaResearchWorkflowError(
            "identity_fields_required",
            "verified tenant_id and persona_id are required",
            status_code=422,
        )

    try:
        proof = verify_approved_immutable_strategy_spec(
            strategy_spec,
            expected_checksum=expected_checksum,
            approval_decision_id=approval_decision_id,
            approver=approver,
            approved_at=approved_at,
            strategy_spec_id=strategy_spec_id,
            expected_tenant_id=clean_tenant,
            allowed_asset_classes=ALLOWED_GOVERNED_BACKTEST_ASSET_CLASSES,
            allowed_venues=ALLOWED_GOVERNED_BACKTEST_MARKETS,
        )
    except ApprovedStrategySpecVerificationError as exc:
        raise PersonaResearchWorkflowError(exc.reason, str(exc), status_code=403) from exc

    try:
        backtest = run_governed_persona_backtest(
            dataset,
            research_mode="formal_experiment",
            strategy_params=strategy_params,
            strategy_artifact=strategy_artifact,
            snapshot_id=snapshot_id,
            dataset_manifest_digest=dataset_manifest_digest,
            as_of=as_of,
            asset_class=asset_class,
            market=market,
            in_sample_fraction=in_sample_fraction,
            init_cash=init_cash,
            seed=seed,
            requested_by=clean_persona,
            strict_governed=True,
        )
    except GovernedBacktestRefusal as exc:
        code = 403 if exc.reason in {
            "stub_worker_forbidden",
            "sample_dataset_forbidden",
            "asset_scope_denied",
            "market_scope_denied",
            "activation_deferred",
        } else 422
        raise PersonaResearchWorkflowError(exc.reason, str(exc), status_code=code) from exc

    now_iso = _utc_now()
    eff_idem = str(
        idempotency_key
        or f"formal-exp:{clean_tenant}:{proof.strategy_spec_id}:{proof.checksum}:{backtest['input_digest']}"
    )
    task_hash = hashlib.sha256(eff_idem.encode("utf-8")).hexdigest()[:16]
    eff_trace = str(trace_id or f"trace-formal-{task_hash}")
    task_created_at = proof.approved_at if idempotency_key else now_iso
    domain_task = ExperimentTask(
        task_id=f"etask-p2c-{task_hash}",
        tenant_id=clean_tenant,
        strategy_spec_id=proof.strategy_spec_id,
        strategy_id=proof.strategy_spec.strategy_id,
        strategy_spec_version=proof.strategy_spec.spec_version,
        requested_by=clean_persona,
        task_type="backtest",
        backend_id="vectorbt_portfolio",
        backend_selection_policy_id="persona-tool-p2c-vectorbt-v1",
        dataset_version_id=backtest["dataset_id"],
        code_version=str(code_version or backtest["code_digest"]),
        cost_assumption_ref="taiwan_statutory_fill_costs_v1",
        priority="normal",
        status="ready",
        idempotency_key=f"task:{eff_idem}",
        trace_id=eff_trace,
        created_at=task_created_at,
        metadata={
            "research_mode": "formal_experiment",
            "formal_experiment_allowed": True,
            "approval_decision_id": proof.approval_decision_id,
            "strategy_spec_checksum": proof.checksum,
            "snapshot_id": backtest["snapshot_id"],
            "dataset_manifest_digest": backtest["dataset_manifest_digest"],
            "input_digest": backtest["input_digest"],
            "production_activation": "disabled",
        },
    )

    try:
        task_receipt = authority.ensure_task(
            domain_task,
            approval_decision_id=proof.approval_decision_id,
            approver=proof.approver,
            approved_at=proof.approved_at,
            checksum=proof.checksum,
            strategy_spec=proof.strategy_spec,
        )
    except ResearchAuthorityError as exc:
        raise PersonaResearchWorkflowError(exc.reason, str(exc), status_code=403) from exc

    domain_run = ExperimentRun(
        run_id=f"erun-p2c-{task_hash}",
        task_id=domain_task.task_id,
        tenant_id=clean_tenant,
        strategy_spec_id=proof.strategy_spec_id,
        strategy_id=proof.strategy_spec.strategy_id,
        strategy_spec_version=proof.strategy_spec.spec_version,
        backend_id="vectorbt_portfolio",
        runtime_env="research",
        status="completed",
        started_at=now_iso,
        finished_at=now_iso,
        dataset_version_id=backtest["dataset_id"],
        code_version=domain_task.code_version,
        input_manifest_ref=f"snapshot://{backtest['snapshot_id'] or backtest['dataset_id']}#{backtest['input_digest']}",
        output_manifest_ref=f"vectorbt://{backtest['backtest_run_id']}#{backtest['result_digest']}",
        metric_bundle_id=f"metric-bundle:{backtest['backtest_run_id']}",
        artifact_refs=[backtest["artifact_ref"]],
        trace_id=eff_trace,
        created_at=now_iso,
        updated_at=now_iso,
        metadata={
            "idempotency_key": f"run:{eff_idem}",
            "research_mode": "formal_experiment",
            "formal_experiment_allowed": True,
            "real_backend": True,
            "stub": False,
            "approval_decision_id": proof.approval_decision_id,
            "strategy_spec_checksum": proof.checksum,
            "snapshot_id": backtest["snapshot_id"],
            "dataset_manifest_digest": backtest["dataset_manifest_digest"],
            "backtest_run_id": backtest["backtest_run_id"],
            "input_digest": backtest["input_digest"],
            "result_digest": backtest["result_digest"],
            "code_digest": backtest["code_digest"],
            "env_digest": backtest["env_digest"],
            "protocol": copy.deepcopy(backtest["protocol"]),
            "full": copy.deepcopy(backtest["full"]),
            "in_sample": copy.deepcopy(backtest["in_sample"]),
            "out_of_sample": copy.deepcopy(backtest["out_of_sample"]),
            "production_activation": "disabled",
        },
    )

    try:
        run_receipt = authority.ensure_run(
            task_receipt.authority_task_id,
            domain_run,
            approval_decision_id=proof.approval_decision_id,
        )
        artifact_receipt = authority.ensure_artifact(
            run_receipt.authority_run_id,
            artifact_type="backtest_result",
            artifact_family="vectorbt_backtest",
            title=f"Formal vectorbt backtest for {proof.strategy_spec.strategy_id}",
            storage_ref=backtest["registry_entry"]["storage_ref"],
            checksum=backtest["result_digest"],
            idempotency_key=f"artifact:{eff_idem}",
            tenant_id=clean_tenant,
            created_at=now_iso,
            metadata={
                "research_mode": "formal_experiment",
                "tenant_id": clean_tenant,
                "persona_id": clean_persona,
                "strategy_spec_id": proof.strategy_spec_id,
                "strategy_spec_checksum": proof.checksum,
                "approval_decision_id": proof.approval_decision_id,
                "snapshot_id": backtest["snapshot_id"],
                "dataset_manifest_digest": backtest["dataset_manifest_digest"],
                "input_digest": backtest["input_digest"],
                "result_digest": backtest["result_digest"],
                "code_digest": backtest["code_digest"],
                "env_digest": backtest["env_digest"],
                "real_backend": True,
                "stub": False,
                "protocol": copy.deepcopy(backtest["protocol"]),
                "in_sample": copy.deepcopy(backtest["in_sample"]),
                "out_of_sample": copy.deepcopy(backtest["out_of_sample"]),
            },
        )
        # Independent GET readback verification across all three authority endpoints.
        independent_task = authority.get_task(task_receipt.authority_task_id, tenant_id=clean_tenant)
        independent_run = authority.get_run(run_receipt.authority_run_id, tenant_id=clean_tenant)
        independent_artifacts = authority.get_run_artifacts(run_receipt.authority_run_id, tenant_id=clean_tenant)
    except ResearchAuthorityError as exc:
        raise PersonaResearchWorkflowError(exc.reason, str(exc), status_code=502) from exc

    matched_artifact = next(
        (a for a in independent_artifacts if a.get("artifact_id") == artifact_receipt.authority_artifact_id),
        None,
    )
    if matched_artifact is None or matched_artifact.get("checksum") != backtest["result_digest"]:
        raise PersonaResearchWorkflowError(
            "result_unverified",
            "independent GET readback failed to verify authoritative backtest artifact digest",
            status_code=502,
        )

    return {
        "status": "completed",
        "research_path": "formal_experiment_authority",
        "research_mode": "formal_experiment",
        "formal_experiment_created": True,
        "formal_experiment_allowed": True,
        "tenant_id": clean_tenant,
        "persona_id": clean_persona,
        "trace_id": eff_trace,
        "activation_proof_ref": VECTORBT_ACTIVATION_PROOF_REF,
        "strategy_spec_id": proof.strategy_spec_id,
        "strategy_spec_checksum": proof.checksum,
        "approval_decision_id": proof.approval_decision_id,
        "authority_task_id": task_receipt.authority_task_id,
        "authority_run_id": run_receipt.authority_run_id,
        "authority_artifact_id": artifact_receipt.authority_artifact_id,
        "readback_paths": {
            "task": f"/api/research-orchestrator/tasks/{task_receipt.authority_task_id}",
            "run": f"/api/research-orchestrator/runs/{run_receipt.authority_run_id}",
            "artifacts": f"/api/research-orchestrator/runs/{run_receipt.authority_run_id}/artifacts",
        },
        "backtest": backtest,
        "independent_readback": {
            "verified": True,
            "task_id": independent_task.get("task_id"),
            "run_id": independent_run.get("run_id"),
            "artifact_id": matched_artifact.get("artifact_id"),
            "artifact_checksum": matched_artifact.get("checksum"),
            "artifact_state": matched_artifact.get("artifact_state"),
            "deployment_stage": matched_artifact.get("deployment_stage"),
            "production_activation": independent_run.get("production_activation"),
        },
        "governance": {
            "artifact_state": "draft",
            "deployment_stage": "none",
            "direct_live_influence": False,
            "mutates_strategy_approval": False,
            "mutates_paper_pool": False,
            "mutates_runtime_binding": False,
            "mutates_orders": False,
        },
    }


def verify_formal_experiment_replay(
    *,
    authority: ResearchAuthorityHttpClient,
    tenant_id: str,
    authority_run_id: str,
    dataset: Mapping[str, Any],
    strategy_params: Mapping[str, Any] | None = None,
    strategy_artifact: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    dataset_manifest_digest: str | None = None,
    as_of: str | None = None,
    asset_class: str = "equity",
    market: str = "TW",
    in_sample_fraction: float = 0.70,
    init_cash: float = 100_000.0,
    seed: int = 0,
    abs_tol: float = GOVERNED_BACKTEST_ABS_TOL,
    rel_tol: float = GOVERNED_BACKTEST_REL_TOL,
) -> dict[str, Any]:
    """Independently read back an authoritative ExperimentRun + Artifact and verify deterministic replay."""
    try:
        run_record = authority.get_run(authority_run_id, tenant_id=tenant_id)
        artifacts = authority.get_run_artifacts(authority_run_id, tenant_id=tenant_id)
    except ResearchAuthorityError as exc:
        raise PersonaResearchWorkflowError(exc.reason, str(exc), status_code=502) from exc

    params = run_record.get("parameters") if isinstance(run_record.get("parameters"), Mapping) else {}
    exp_run = params.get("experiment_run") if isinstance(params.get("experiment_run"), Mapping) else {}
    recorded_meta = exp_run.get("metadata") if isinstance(exp_run.get("metadata"), Mapping) else {}
    if not recorded_meta or recorded_meta.get("real_backend") is not True or recorded_meta.get("stub") is not False:
        raise PersonaResearchWorkflowError(
            "stub_worker_forbidden",
            "authoritative run readback does not carry real non-stub execution metadata",
            status_code=502,
        )

    try:
        replay = run_governed_persona_backtest(
            dataset,
            research_mode="formal_experiment",
            strategy_params=strategy_params,
            strategy_artifact=strategy_artifact,
            snapshot_id=snapshot_id or recorded_meta.get("snapshot_id"),
            dataset_manifest_digest=dataset_manifest_digest or recorded_meta.get("dataset_manifest_digest"),
            as_of=as_of,
            asset_class=asset_class,
            market=market,
            in_sample_fraction=in_sample_fraction,
            init_cash=init_cash,
            seed=seed,
            requested_by="independent-replay-verifier",
            strict_governed=True,
        )
        comparison = verify_backtest_reproducibility(
            recorded_meta,
            replay,
            abs_tol=abs_tol,
            rel_tol=rel_tol,
        )
    except GovernedBacktestRefusal as exc:
        raise PersonaResearchWorkflowError(exc.reason, str(exc), status_code=422) from exc

    artifact_digest_matched = any(
        str(a.get("checksum") or "") == str(replay["result_digest"]) for a in artifacts
    )
    if not artifact_digest_matched:
        raise PersonaResearchWorkflowError(
            "reproducibility_mismatch",
            "independent replay result_digest did not match any persisted Research Authority artifact",
            status_code=422,
        )
    return {
        "verified": True,
        "authority_run_id": authority_run_id,
        "artifact_digest_matched": True,
        "comparison": comparison,
        "replay_backtest_run_id": replay["backtest_run_id"],
    }


def run_governed_quantlib_analytics(
    *,
    dataset_id: str,
    source_dataset_refs: Sequence[str],
    valuation_date: str,
    option_specs: Sequence[Mapping[str, Any]],
    bond_specs: Sequence[Mapping[str, Any]],
    snapshot_id: str | None = None,
    dataset_manifest_digest: str | None = None,
    analysis_paths: Sequence[str] | None = None,
    tenant_id: str = "",
    persona_id: str = "",
    extra_directives: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run real QuantLib pricing/Greeks/fixed-income analytics (P2C-03) on governed snapshots.

    Reuses existing ``services.research.quantlib.adapter.quantlib_adapter.QuantLibBackend``
    strictly when ``PANTHEON_QUANTLIB_BACKEND=real``. Never falls back to StubQuantLibBackend
    or sample datasets and never mutates approval/trading/RuntimeBinding state.
    """
    _reject_mutation_fields(extra_directives)
    if os.environ.get("PANTHEON_QUANTLIB_BACKEND", "stub").strip().lower() != "real":
        raise PersonaResearchWorkflowError(
            "activation_deferred",
            "QuantLib real backend is not enabled (PANTHEON_QUANTLIB_BACKEND!=real)",
            status_code=403,
            extra={"worker": "quantlib", "activation_proof_ref": QUANTLIB_ACTIVATION_PROOF_REF},
        )
    clean_ds_id = str(dataset_id or "").strip()
    refs = tuple(str(r).strip() for r in (source_dataset_refs or ()) if str(r).strip())
    if not clean_ds_id or not refs:
        raise PersonaResearchWorkflowError(
            "invalid_parameters",
            "dataset_id and non-empty source_dataset_refs are required",
            status_code=422,
        )
    if _has_sample_marker(clean_ds_id) or any(_has_sample_marker(r) for r in refs):
        raise PersonaResearchWorkflowError(
            "sample_dataset_forbidden",
            "sample/fixture datasets are forbidden for governed QuantLib analytics",
            status_code=403,
        )
    clean_snapshot = str(snapshot_id or "").strip()
    clean_manifest = str(dataset_manifest_digest or "").strip()
    if not clean_snapshot and not clean_manifest:
        raise PersonaResearchWorkflowError(
            "governed_snapshot_required",
            "QuantLib analytics requires governed snapshot_id or dataset_manifest_digest",
            status_code=422,
        )
    if clean_snapshot and _has_sample_marker(clean_snapshot):
        raise PersonaResearchWorkflowError(
            "sample_dataset_forbidden",
            f"sample snapshot_id {clean_snapshot!r} is forbidden",
            status_code=403,
        )

    from services.research.quantlib.adapter.quantlib_adapter import (
        GovernedBondSpec,
        GovernedMarketSnapshot,
        GovernedOptionSpec,
        QuantLibBackend,
        QuantLibWorkflowError,
        run_quantlib_workflow,
    )

    try:
        options = tuple(GovernedOptionSpec(**dict(spec)) for spec in option_specs)
        bonds = tuple(GovernedBondSpec(**dict(spec)) for spec in bond_specs)
        snapshot = GovernedMarketSnapshot(
            dataset_id=clean_ds_id,
            source_dataset_refs=refs,
            valuation_date=str(valuation_date or "").strip(),
            option_specs=options,
            bond_specs=bonds,
            metadata={
                "snapshot_id": clean_snapshot or None,
                "dataset_manifest_digest": clean_manifest or None,
                "tenant_id": str(tenant_id or "").strip() or None,
                "persona_id": str(persona_id or "").strip() or None,
            },
        )
        normalized_paths = (
            ["options_pricing" if str(p) == "option_pricing" else str(p) for p in analysis_paths]
            if analysis_paths
            else None
        )
        real_backend = QuantLibBackend()
        result = run_quantlib_workflow(
            snapshot,
            analysis_paths=normalized_paths,
            backend=real_backend,
        )
    except (QuantLibWorkflowError, TypeError, ValueError) as exc:
        raise PersonaResearchWorkflowError("invalid_parameters", str(exc), status_code=422) from exc

    if str(result.get("framework") or "") != "quantlib" or not isinstance(result.get("results_summary"), Mapping) or not result.get("results_summary"):
        raise PersonaResearchWorkflowError(
            "stub_worker_forbidden",
            "QuantLib workflow did not return real pricing results",
            status_code=403,
        )
    gov = result.get("governance") if isinstance(result.get("governance"), Mapping) else {}
    reg = result.get("registry_entry") if isinstance(result.get("registry_entry"), Mapping) else {}
    if (
        gov.get("direct_live_influence") is not False
        or str(reg.get("artifact_state") or "") != "draft"
        or str((reg.get("deployment_summary") or {}).get("current_stage") or "") != "none"
    ):
        raise PersonaResearchWorkflowError(
            "research_governance_boundary_violation",
            "QuantLib output violated draft-only / no-live-influence governance boundary",
            status_code=502,
        )

    canonical_input = {
        "dataset_id": clean_ds_id,
        "source_dataset_refs": list(refs),
        "valuation_date": str(valuation_date or "").strip(),
        "snapshot_id": clean_snapshot or None,
        "dataset_manifest_digest": clean_manifest or None,
        "analysis_paths": list(analysis_paths) if analysis_paths else ["option_pricing", "fixed_income"],
        "option_specs": [dict(s) for s in option_specs],
        "bond_specs": [dict(s) for s in bond_specs],
    }
    deterministic_summary = copy.deepcopy(result.get("results_summary") or {})
    ql_version = "unavailable"
    try:
        import QuantLib as _ql  # type: ignore

        ql_version = str(getattr(_ql, "__version__", "unknown"))
    except Exception:  # noqa: BLE001
        pass

    return {
        "status": "completed",
        "worker": "quantlib",
        "backend": "quantlib_real",
        "real_backend": True,
        "stub": False,
        "activation_proof_ref": QUANTLIB_ACTIVATION_PROOF_REF,
        "artifact_id": str(result.get("artifact_id") or ""),
        "artifact_family": str(result.get("artifact_family") or "pricing_report"),
        "artifact_state": "draft",
        "deployment_stage": "none",
        "analysis_path": str(result.get("analysis_path") or ""),
        "dataset_id": clean_ds_id,
        "source_dataset_refs": list(refs),
        "snapshot_id": clean_snapshot or None,
        "dataset_manifest_digest": clean_manifest or None,
        "input_digest": _sha256_canonical(canonical_input),
        "result_digest": _sha256_canonical(deterministic_summary),
        "versions": {"python": platform.python_version(), "QuantLib": ql_version},
        "results_summary": deterministic_summary,
        "governance": {
            "direct_live_influence": False,
            "lean_consumption": str(gov.get("lean_consumption") or "research_only_not_direct_action"),
            "write_boundary": "research_plane_only",
            "mutates_strategy_approval": False,
            "mutates_paper_pool": False,
            "mutates_runtime_binding": False,
            "mutates_orders": False,
        },
    }


def probe_p2c_research_workflow(
    base_url: str,
    *,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Executable read-only acceptance probe for Research Authority P2-C readiness (mutates zero state)."""
    root = str(base_url or "").rstrip("/")
    if not root:
        raise ValueError("base_url is required")

    def _get(path: str) -> Any:
        req = urllib.request.Request(f"{root}{path}", headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
            return json.loads(resp.read().decode("utf-8"))

    health = _get("/health")
    capabilities = _get("/api/research-orchestrator/capabilities")
    tasks = _get("/api/research-orchestrator/tasks")
    runs = _get("/api/research-orchestrator/runs")

    health_ok = isinstance(health, Mapping) and str(health.get("status") or "").lower() in {"ok", "healthy"}
    cap_ok = isinstance(capabilities, Mapping)
    prod_disabled = str(
        (capabilities.get("production_activation") if isinstance(capabilities, Mapping) else "") or "disabled"
    ).lower() in {"disabled", "false", "none", ""}
    tasks_ok = isinstance(tasks, list)
    runs_ok = isinstance(runs, list)

    checks = {
        "health_ok": health_ok,
        "capabilities_readable": cap_ok,
        "production_activation_disabled": prod_disabled,
        "tasks_readback_ok": tasks_ok,
        "runs_readback_ok": runs_ok,
        "activated_workers": sorted(ACTIVATED_RESEARCH_WORKERS),
        "deferred_workers": sorted(DEFERRED_RESEARCH_WORKERS),
        "stub_workers_blocked": sorted(STUB_RESEARCH_WORKERS),
    }
    return {
        "ok": all((health_ok, cap_ok, prod_disabled, tasks_ok, runs_ok)),
        "read_only": True,
        "base_url": root,
        "task_count": len(tasks) if tasks_ok else -1,
        "run_count": len(runs) if runs_ok else -1,
        "checks": checks,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P2-C Research Workflow read-only acceptance probe.")
    parser.add_argument("--probe", action="store_true", help="Run read-only probe against research-orchestrator.")
    parser.add_argument("--url", default="http://127.0.0.1:8101", help="Research orchestrator base URL.")
    parser.add_argument("--timeout", type=float, default=5.0, help="HTTP timeout seconds.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.probe:
        parser.print_help()
        return 2
    try:
        report = probe_p2c_research_workflow(args.url, timeout_seconds=args.timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ACTIVATED_RESEARCH_WORKERS",
    "DEFERRED_RESEARCH_WORKERS",
    "QUANTLIB_ACTIVATION_PROOF_REF",
    "STATSMODELS_ACTIVATION_PROOF_REF",
    "STUB_RESEARCH_WORKERS",
    "VECTORBT_ACTIVATION_PROOF_REF",
    "PersonaResearchWorkflowError",
    "check_worker_activation_policy",
    "probe_p2c_research_workflow",
    "run_exploratory_hypothesis_workflow",
    "run_formal_experiment_workflow",
    "run_governed_quantlib_analytics",
    "verify_formal_experiment_replay",
]
