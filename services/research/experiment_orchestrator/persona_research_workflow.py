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
import time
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


def _measurement_projection_enabled() -> bool:
    raw = os.getenv("PANTHEON_TOOL_MEASUREMENT_PROJECTION_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _strategy_alpha_status_from_backtest(backtest: Mapping[str, Any]) -> str:
    """Separate strategy alpha outcome from tool execution success/failure."""
    oos = backtest.get("out_of_sample") if isinstance(backtest.get("out_of_sample"), Mapping) else {}
    total_ret = oos.get("total_return")
    if isinstance(total_ret, bool) or not isinstance(total_ret, (int, float)):
        return "unknown"
    return "strategy_signal_observed" if float(total_ret) > 0.0 else "strategy_no_alpha"


def _build_research_owner_measurement(
    *,
    source_event_id: str,
    attempt_id: str,
    work_ref: str,
    tenant_id: str,
    persona_id: str,
    producer: str,
    producer_revision: str,
    effective_tool: str,
    tool_version: str,
    trace_id: str,
    started_at: str,
    completed_at: str,
    duration_ms: int,
    outcome_category: str = "success",
    reason: str = "",
    strategy_alpha_status: str = "not_applicable",
    input_digest: str = "unknown",
    result_digest: str = "unknown",
    code_digest: str = "unknown",
    env_digest: str = "unknown",
    abs_tol: float | None = None,
    rel_tol: float | None = None,
    provenance_ok: bool = True,
    pit_and_entitlement_ok: bool = True,
    independent_readback_ok: bool = False,
    independent_readback_reason: str = "owner_readback_not_performed",
    sample_and_method_ok: bool = True,
    evidence_refs: Sequence[str] = (),
    assessed_by: str = "owner:research-experiment-authority",
    cost_source: str = "pantheon_research_local_compute_zero_marginal",
) -> dict[str, Any]:
    clean_refs = [str(r).strip()[:200] for r in evidence_refs if str(r).strip()][:16]
    checks = {
        "provenance_traceable": {
            "status": "pass" if provenance_ok else "fail",
            "reason": "real_non_stub_research_owner_receipt" if provenance_ok else "provenance_unverified",
            "evidence_refs": clean_refs[:4],
        },
        "pit_and_entitlement_complete": {
            "status": "pass" if pit_and_entitlement_ok else "missing",
            "reason": "governed_snapshot_tenant_and_scope_verified" if pit_and_entitlement_ok else "pit_or_entitlement_incomplete",
            "evidence_refs": clean_refs[:4],
        },
        "independent_readback": {
            "status": "pass" if independent_readback_ok else "pending",
            "reason": "independent_owner_readback_verified" if independent_readback_ok else independent_readback_reason,
            "evidence_refs": clean_refs[:4],
        },
        "sample_and_method_fit": {
            "status": "pass" if sample_and_method_ok else "fail",
            "reason": "prespecified_non_sample_governed_protocol" if sample_and_method_ok else "sample_or_method_unverified",
            "evidence_refs": clean_refs[:4],
        },
    }
    missing_dims = [k for k, v in checks.items() if v["status"] == "missing"]
    pending_dims = [k for k, v in checks.items() if v["status"] == "pending"]
    failed_dims = [k for k, v in checks.items() if v["status"] == "fail"]
    overall_eq = "failed" if failed_dims else ("incomplete" if missing_dims else ("pending" if pending_dims else "verified"))
    has_digests = any(str(d or "unknown") != "unknown" for d in (input_digest, result_digest, code_digest, env_digest))
    return {
        "schema_version": "persona_tool_receipt_measurement.v1",
        "source_event_id": source_event_id,
        "attempt_id": attempt_id,
        "work_ref": work_ref,
        "tenant_id": tenant_id,
        "persona_id": persona_id,
        "producer": producer,
        "producer_revision": producer_revision or "unknown",
        "source_kind": "research_owner_receipt",
        "effective_tool": effective_tool,
        "tool_version": tool_version,
        "trace_id": trace_id,
        "outcome": "completed" if outcome_category == "success" else outcome_category,
        "outcome_category": outcome_category,
        "reason": reason,
        "strategy_alpha_status": strategy_alpha_status,
        "cost": {
            "unit": "compute_run",
            "quantity": 1,
            "amount": 0.0,
            "currency": "USD",
            "source": cost_source,
            "billing_kind": "owner_metered",
            "is_estimated": False,
            "estimation_basis": "owner_metered",
        },
        "timing": {
            "queued_at": started_at,
            "started_at": started_at,
            "completed_at": completed_at,
            "monotonic_duration_ms": max(0, int(duration_ms)),
            "owner_duration_ms": max(0, int(duration_ms)),
            "queue_wait_ms": 0,
            "retryable": outcome_category in {"timeout", "upstream_error", "rate_limited"},
            "terminal": outcome_category != "pending",
        },
        "reproducibility": {
            "status": "pending" if has_digests else "unavailable",
            "input_digest": input_digest or "unknown",
            "result_digest": result_digest or "unknown",
            "code_digest": code_digest or "unknown",
            "env_digest": env_digest or "unknown",
            "verifier": "unknown",
            "replayed_at": None,
            "tolerance": {"abs_tol": abs_tol, "rel_tol": rel_tol},
            "replay_receipt_ref": None,
            "original_attempt_id": attempt_id,
        },
        "evidence_quality": {
            "assessed_by": assessed_by,
            "persona_self_assessment_allowed": False,
            "checks": checks,
            "missing_dimensions": missing_dims,
            "evidence_refs": clean_refs,
            "overall_status": overall_eq,
        },
        "artifact_refs": clean_refs,
    }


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


def fetch_registry_strategy_spec_entry(strategy_spec_id: str, *, registry_url: str | None = None) -> Mapping[str, Any]:
    """Read the canonical StrategySpec registry entry (the only source of an approval). Raises on any failure."""
    import urllib.parse

    from services.service_token_file import configured_service_token

    canonical_id = str(strategy_spec_id or "").strip()
    if not canonical_id:
        raise PersonaResearchWorkflowError(
            "strategy_spec_id_required", "formal_experiment requires a canonical registry strategy_spec_id", status_code=403
        )
    base = (registry_url or os.getenv("PANTHEON_REGISTRY_URL") or "http://registry:8087").rstrip("/")
    url = f"{base}/api/registry/strategy-specs/{urllib.parse.quote(canonical_id, safe='')}"
    headers: dict[str, str] = {}
    # The alpha-replication worker carries its own registry token; the research orchestrator itself holds the
    # registry-reader principal under PANTHEON_REGISTRY_SERVICE_TOKEN(_FILE). Try the worker token first, then
    # the orchestrator read token, so the strict Registry GET is authenticated on either container.
    try:
        token = configured_service_token("ALPHA_REPLICATION_REGISTRY_SERVICE_TOKEN")
        if not token:
            token = configured_service_token("PANTHEON_REGISTRY_SERVICE_TOKEN")
    except RuntimeError as exc:
        raise PersonaResearchWorkflowError(
            "strategy_spec_registry_unavailable", "registry read credential is unavailable", status_code=503
        ) from exc
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - fixed internal registry URL
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise PersonaResearchWorkflowError(
                "strategy_spec_not_approved", "StrategySpec is not in the canonical registry", status_code=403
            ) from exc
        raise PersonaResearchWorkflowError(
            "strategy_spec_registry_unavailable", f"registry readback failed: HTTP {exc.code}", status_code=503
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise PersonaResearchWorkflowError(
            "strategy_spec_registry_unavailable", "canonical StrategySpec registry is unreachable", status_code=503
        ) from exc
    entry = payload.get("entry") if isinstance(payload, Mapping) else None
    if not isinstance(entry, Mapping):
        raise PersonaResearchWorkflowError(
            "strategy_spec_registry_unavailable", "registry readback did not return an entry", status_code=503
        )
    return dict(entry)


def _registry_approved_spec(
    strategy_spec_id: str,
    *,
    tenant_id: str,
    registry_fetch: Any,
    claimed: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Resolve approval from the canonical registry; persona-supplied claims may only AGREE with it.

    Refusals never echo the registry's (or a computed) checksum back to the caller.
    """
    entry = dict((registry_fetch or fetch_registry_strategy_spec_entry)(strategy_spec_id))
    metadata = entry.get("metadata") if isinstance(entry.get("metadata"), Mapping) else {}
    spec = metadata.get("strategy_spec") if isinstance(metadata.get("strategy_spec"), Mapping) else None
    ok = (
        entry.get("artifact_type") == "strategy_spec"
        and entry.get("artifact_state") == "approved"
        and str(entry.get("registry_id") or strategy_spec_id) == strategy_spec_id
        and spec is not None
        and str(metadata.get("tenant_id") or "").strip() == tenant_id
    )
    if not ok:
        raise PersonaResearchWorkflowError(
            "strategy_spec_not_approved",
            "StrategySpec is not an approved registry entry for this tenant",
            status_code=403,
        )
    approval = {
        "checksum": str(entry.get("checksum") or ""),
        "approval_decision_id": str(entry.get("approval_decision_id") or ""),
        "approver": str(entry.get("approver") or ""),
        "approved_at": str(entry.get("approved_at") or ""),
    }
    for key, value in approval.items():
        claim = str(claimed.get(key) or "").strip()
        if claim and claim != value:
            raise PersonaResearchWorkflowError(
                "strategy_spec_registry_mismatch",
                f"supplied {key} does not match the canonical StrategySpec registry",
                status_code=403,
            )
    claimed_spec = claimed.get("strategy_spec")
    if isinstance(claimed_spec, Mapping) and dict(claimed_spec) != dict(spec):
        raise PersonaResearchWorkflowError(
            "strategy_spec_registry_mismatch",
            "supplied strategy_spec does not match the canonical StrategySpec registry",
            status_code=403,
        )
    return dict(spec), approval


def verify_governed_snapshot_with_owner(
    *,
    snapshot_id: str | None,
    dataset_manifest_digest: str | None,
    as_of: str | None,
    snapshot_verifier: Any = None,
    now: datetime | None = None,
) -> None:
    """Check persona-cited snapshot identity against the canonical Source owner (never trust the label)."""
    clean_snapshot = str(snapshot_id or "").strip()
    clean_digest = str(dataset_manifest_digest or "").strip()
    clean_as_of = str(as_of or "").strip()
    if not (clean_snapshot and clean_digest and clean_as_of):
        raise PersonaResearchWorkflowError(
            "governed_snapshot_required",
            "snapshot_id, dataset_manifest_digest and as_of are all required and are verified with the Source owner",
            status_code=403,
        )
    try:
        parsed = datetime.fromisoformat(clean_as_of.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PersonaResearchWorkflowError("invalid_as_of", "as_of must be an ISO-8601 timestamp", status_code=422) from exc
    if parsed.tzinfo is None:
        raise PersonaResearchWorkflowError("invalid_as_of", "as_of must include a timezone", status_code=422)
    if parsed > (now or datetime.now(timezone.utc)):
        raise PersonaResearchWorkflowError("as_of_in_future", "as_of must not be later than now (look-ahead)", status_code=403)
    parts = clean_snapshot.split("-")
    if len(parts) == 5 and parts[0] == "gmd":
        snapshot_day = "-".join(parts[1:4])
        if parsed.astimezone(timezone.utc).date().isoformat() <= snapshot_day:
            # settled reads only: as_of must fall after the snapshot's end day
            raise PersonaResearchWorkflowError(
                "as_of_precedes_snapshot", "as_of must be after the snapshot's settled end day", status_code=403
            )
    verifier = snapshot_verifier
    if verifier is None:
        def verifier(sid: str) -> str | None:  # type: ignore[misc]
            from services.research.governed_market_dataset import snapshot_manifest_digest

            return snapshot_manifest_digest(sid)
    try:
        owner_digest = verifier(clean_snapshot)
    except Exception as exc:  # noqa: BLE001 - owner unreachable => fail closed
        raise PersonaResearchWorkflowError(
            "governed_snapshot_unverifiable", "Source owner could not verify the snapshot", status_code=503
        ) from exc
    if not owner_digest or owner_digest != clean_digest:
        raise PersonaResearchWorkflowError(
            "governed_snapshot_mismatch",
            "snapshot_id/dataset_manifest_digest do not match the Source owner",
            status_code=403,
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
    snapshot_verifier: Any = None,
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
    started_at = _utc_now()
    started_mono = time.monotonic()
    verify_governed_snapshot_with_owner(
        snapshot_id=snapshot_id or (market_snapshot or {}).get("snapshot_id") or (dataset or {}).get("snapshot_id"),
        dataset_manifest_digest=dataset_manifest_digest
        or (market_snapshot or {}).get("manifest_digest")
        or (dataset or {}).get("dataset_manifest_digest"),
        as_of=as_of or (market_snapshot or {}).get("as_of"),
        snapshot_verifier=snapshot_verifier,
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
        # The replayed backtest has a fresh ephemeral run id but the same result digest, so the seed's
        # bundle/source identity is keyed on the digest + snapshot (idempotent replay), never the run id.
        _seed_identity = hashlib.sha256(
            json.dumps(
                [clean_tenant, clean_persona, backtest.get("result_digest"), (market_snapshot or {}).get('snapshot_id') or backtest.get('snapshot_id'), hypothesis],
                sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:16]
        evidence_bundle, strategy_seed = build_exploratory_research_seed(
            hypothesis=hypothesis,
            tenant_id=clean_tenant,
            persona_id=clean_persona,
            backtest_evidence={**backtest, "backtest_run_id": f"bt-{_seed_identity}"},
            diagnostics_evidence=diagnostics_evidence,
            market_snapshot=market_snapshot,
            asset_class=(asset_class,),
            market_scope=(market,),
            # Seeds go through the same negative-memory screen as every other seed path.
            negative_memory_records=(
                tuple(seed_store.list_negative_memory_records())
                if seed_store is not None and hasattr(seed_store, "list_negative_memory_records")
                else ()
            ),
        )
    except StrategySpecSeedError as exc:
        raise PersonaResearchWorkflowError("exploratory_seed_rejected", str(exc), status_code=422) from exc

    seed_readback: dict[str, Any] | None = None
    if seed_store is not None:
        # Materialize through SeedMaterializationService: idempotent on the deterministic bundle id
        # and screened against store negative memory, like every other seed path.
        from services.source_ingestion.seed_materializer import SeedMaterializationError, SeedMaterializationService
        from services.source_ingestion.strategy_seed_builder import StrategySpecSeedBuilder
        from services.source_ingestion.strategy_seed_builder import StrategySpecSeed, StrategySpecSeedStatus

        class _ExploratoryBuilder(StrategySpecSeedBuilder):
            def build_seed(self, *args: Any, **kwargs: Any) -> Any:  # exploratory lineage, draft status
                seed = super().build_seed(*args, **kwargs)
                lineage = dict(seed.lineage)
                promo = list(lineage.get("promotion_requires") or [])
                if "seed_review_inbox" not in promo:
                    promo.append("seed_review_inbox")
                lineage.update(promotion_requires=promo, research_mode="exploratory", formal_experiment_allowed=False)
                payload = seed.to_dict()
                payload["lineage"] = lineage
                payload["status"] = StrategySpecSeedStatus.DRAFT.value
                return StrategySpecSeed.from_dict(payload)

        bundle_meta = dict(evidence_bundle.metadata or {})
        service = SeedMaterializationService(seed_store, created_by=clean_persona)
        service._builder = _ExploratoryBuilder()
        try:
            materialized = service.materialize(
                evidence_bundle,
                requested_by=clean_persona,
                created_at=evidence_bundle.created_at,
                metadata={
                    "tenant_id": clean_tenant,
                    "persona_id": clean_persona,
                    "research_mode": "exploratory",
                    "formal_experiment_allowed": False,
                    "review_inbox_target": "strategy_seed_review_inbox",
                    "backtest_run_id": bundle_meta.get("backtest_run_id"),
                    "backtest_result_digest": bundle_meta.get("backtest_result_digest"),
                    "snapshot_id": bundle_meta.get("snapshot_id"),
                    "dataset_manifest_digest": bundle_meta.get("dataset_manifest_digest"),
                    "approval_mutated": False,
                    "paper_pool_mutated": False,
                    "runtime_binding_mutated": False,
                    "orders_mutated": False,
                },
            )
        except SeedMaterializationError as exc:
            raise PersonaResearchWorkflowError("exploratory_seed_rejected", str(exc), status_code=422) from exc
        strategy_seed = materialized.seed
        loaded = seed_store.get(strategy_seed.seed_id)
        if loaded is None or loaded.seed_id != strategy_seed.seed_id:
            raise PersonaResearchWorkflowError(
                "result_unverified",
                f"exploratory StrategySpecSeed {strategy_seed.seed_id!r} failed Seed Review store readback",
                status_code=502,
            )
        seed_readback = loaded.to_dict()

    completed_at = _utc_now()
    duration_ms = max(0, int(round((time.monotonic() - started_mono) * 1000.0)))
    eff_trace = trace_id or f"exp-explore-{backtest['backtest_run_id']}"
    eff_refs = [
        f"vectorbt_run:{backtest['backtest_run_id']}",
        f"result_digest:{backtest['result_digest']}",
        f"evidence_bundle:{evidence_bundle.evidence_bundle_id}",
        f"strategy_spec_seed:{strategy_seed.seed_id}",
    ]
    if backtest.get("snapshot_id"):
        eff_refs.append(f"daily_bars:{backtest['snapshot_id']}")
    result_payload: dict[str, Any] = {
        "status": "completed",
        "research_path": "exploratory_seed_review",
        "research_mode": "exploratory",
        "formal_experiment_created": False,
        "formal_experiment_allowed": False,
        "tenant_id": clean_tenant,
        "persona_id": clean_persona,
        "trace_id": eff_trace,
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
    if _measurement_projection_enabled():
        vbt_ver = str((backtest.get("versions") or {}).get("vectorbt") or "unknown")
        result_payload["owner_measurement"] = _build_research_owner_measurement(
            source_event_id=f"research_explore:{backtest['backtest_run_id']}:{eff_trace}",
            attempt_id=str(backtest["backtest_run_id"]),
            work_ref=f"explore:{clean_tenant}:{clean_persona}:{backtest['input_digest'][:24]}",
            tenant_id=clean_tenant,
            persona_id=clean_persona,
            producer="research-vectorbt-owner",
            producer_revision=f"vectorbt:{vbt_ver}",
            effective_tool="research_run_backtest",
            tool_version="1.0.0",
            trace_id=eff_trace,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            outcome_category="success",
            strategy_alpha_status=_strategy_alpha_status_from_backtest(backtest),
            input_digest=str(backtest.get("input_digest") or "unknown"),
            result_digest=str(backtest.get("result_digest") or "unknown"),
            code_digest=str(backtest.get("code_digest") or "unknown"),
            env_digest=str(backtest.get("env_digest") or "unknown"),
            abs_tol=GOVERNED_BACKTEST_ABS_TOL,
            rel_tol=GOVERNED_BACKTEST_REL_TOL,
            provenance_ok=bool(backtest.get("real_backend") is True and backtest.get("stub") is False),
            pit_and_entitlement_ok=bool(backtest.get("snapshot_id") or backtest.get("dataset_manifest_digest")),
            independent_readback_ok=seed_readback is not None,
            independent_readback_reason="seed_store_not_attached" if seed_readback is None else "seed_store_readback_verified",
            sample_and_method_ok=True,
            evidence_refs=eff_refs,
            assessed_by="owner:research-vectorbt-owner",
        )
    return result_payload


def run_formal_experiment_workflow(
    *,
    authority: ResearchAuthorityHttpClient,
    tenant_id: str,
    persona_id: str,
    strategy_spec_id: str | None = None,
    dataset: Mapping[str, Any],
    strategy_spec: StrategySpec | Mapping[str, Any] | None = None,
    expected_checksum: str | None = None,
    approval_decision_id: str | None = None,
    approver: str | None = None,
    approved_at: str | None = None,
    registry_fetch: Any = None,
    snapshot_verifier: Any = None,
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
    - Resolves the approval from the canonical StrategySpec registry (strategy_spec_id); persona-supplied
      spec/checksum/decision/approver/approved_at are claims that may only AGREE with the registry.
    - Verifies the cited governed snapshot / manifest digest / as_of with the Source owner.
    - Derives asset_class/market/instruments (and params when the spec declares them) from the approved spec.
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
    started_at = _utc_now()
    started_mono = time.monotonic()

    clean_spec_id = str(strategy_spec_id or "").strip()
    claimed_spec = strategy_spec.to_dict() if isinstance(strategy_spec, StrategySpec) else strategy_spec
    registry_spec, registry_approval = _registry_approved_spec(
        clean_spec_id,
        tenant_id=clean_tenant,
        registry_fetch=registry_fetch,
        claimed={
            "strategy_spec": claimed_spec,
            "checksum": expected_checksum,
            "approval_decision_id": approval_decision_id,
            "approver": approver,
            "approved_at": approved_at,
        },
    )
    verify_governed_snapshot_with_owner(
        snapshot_id=snapshot_id or (dataset or {}).get("snapshot_id"),
        dataset_manifest_digest=dataset_manifest_digest or (dataset or {}).get("dataset_manifest_digest"),
        as_of=as_of,
        snapshot_verifier=snapshot_verifier,
    )

    try:
        proof = verify_approved_immutable_strategy_spec(
            registry_spec,
            expected_checksum=registry_approval["checksum"],
            approval_decision_id=registry_approval["approval_decision_id"],
            approver=registry_approval["approver"],
            approved_at=registry_approval["approved_at"],
            strategy_spec_id=clean_spec_id,
            expected_tenant_id=clean_tenant,
            allowed_asset_classes=ALLOWED_GOVERNED_BACKTEST_ASSET_CLASSES,
            allowed_venues=ALLOWED_GOVERNED_BACKTEST_MARKETS,
        )
    except ApprovedStrategySpecVerificationError as exc:
        raise PersonaResearchWorkflowError(exc.reason, "approved StrategySpec verification failed", status_code=403) from exc

    # Backtest parameters derive from the approved spec, not from persona text.
    spec_asset = [str(a).strip().lower() for a in proof.strategy_spec.market_scope.asset_classes if str(a).strip()]
    spec_venues = [str(v).strip().upper() for v in proof.strategy_spec.market_scope.venues if str(v).strip()]
    if len(spec_asset) != 1 or len(spec_venues) != 1:
        raise PersonaResearchWorkflowError(
            "strategy_spec_scope_ambiguous",
            "approved StrategySpec must declare exactly one asset class and one venue for a formal backtest",
            status_code=403,
        )
    if str(asset_class or "").strip().lower() != spec_asset[0] or str(market or "").strip().upper() not in {spec_venues[0], "TW"}:
        raise PersonaResearchWorkflowError(
            "strategy_spec_scope_mismatch", "asset_class/market must match the approved StrategySpec", status_code=403
        )
    asset_class = spec_asset[0]  # market already validated against the spec venue above
    try:
        from services.research.vectorbt.adapter.vectorbt_adapter import GovernedVectorbtInputAdapter

        dataset_instruments = GovernedVectorbtInputAdapter().prepare(dataset).instruments
    except Exception as exc:  # noqa: BLE001
        raise PersonaResearchWorkflowError("invalid_dataset", "dataset failed governed input validation", status_code=422) from exc
    try:
        verify_approved_immutable_strategy_spec(
            registry_spec,
            expected_checksum=registry_approval["checksum"],
            approval_decision_id=registry_approval["approval_decision_id"],
            approver=registry_approval["approver"],
            approved_at=registry_approval["approved_at"],
            strategy_spec_id=clean_spec_id,
            expected_tenant_id=clean_tenant,
        )
    except ApprovedStrategySpecVerificationError as exc:
        raise PersonaResearchWorkflowError(exc.reason, "dataset instruments are outside the approved StrategySpec scope", status_code=403) from exc
    # Dataset instruments must be a subset of the approved spec symbols (an extra unapproved symbol is denied).
    from services.research.strategy_spec.models import _normalize_symbol_token

    _ds_syms = {_normalize_symbol_token(s) for s in (dataset_instruments or ()) if str(s).strip()}
    _spec_syms = {_normalize_symbol_token(s) for s in proof.strategy_spec.market_scope.symbols if str(s).strip()}
    if not _ds_syms or not _ds_syms <= _spec_syms:
        raise PersonaResearchWorkflowError(
            "symbol_scope_denied", "dataset instruments are outside the approved StrategySpec scope", status_code=403
        )
    spec_meta = dict(proof.strategy_spec.metadata or {})
    spec_params = spec_meta.get("backtest_params")
    if isinstance(spec_params, Mapping):
        if strategy_params and dict(strategy_params) != dict(spec_params):
            raise PersonaResearchWorkflowError(
                "strategy_params_not_in_approved_spec", "strategy_params differ from the approved StrategySpec", status_code=403
            )
        strategy_params = dict(spec_params)
    elif strategy_params:
        raise PersonaResearchWorkflowError(
            "strategy_params_not_in_approved_spec",
            "the approved StrategySpec declares no backtest_params; persona-supplied parameters are not accepted",
            status_code=403,
        )
    spec_artifact = spec_meta.get("strategy_artifact")
    if strategy_artifact is not None and dict(strategy_artifact) != dict(spec_artifact or {}):
        raise PersonaResearchWorkflowError(
            "strategy_params_not_in_approved_spec", "strategy_artifact differs from the approved StrategySpec", status_code=403
        )
    strategy_artifact = dict(spec_artifact) if isinstance(spec_artifact, Mapping) else None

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
    # Retries must hit the same authority objects: idempotency / trace keys and the task timestamp are
    # derived only from registry-approved facts + the verified input digest, never from caller random
    # trace ids or persona-supplied keys/timestamps.
    eff_idem = f"formal-exp:{clean_tenant}:{proof.strategy_spec_id}:{proof.checksum}:{backtest['input_digest']}"
    task_hash = hashlib.sha256(eff_idem.encode("utf-8")).hexdigest()[:16]
    eff_trace = f"trace-formal-{task_hash}"
    task_created_at = proof.approved_at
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

    pre_persist_duration_ms = max(0, int(round((time.monotonic() - started_mono) * 1000.0)))
    vbt_ver = str((backtest.get("versions") or {}).get("vectorbt") or "unknown")
    formal_work_ref = f"formal_exp:{clean_tenant}:{proof.strategy_spec_id}:{backtest['input_digest'][:24]}"
    run_measurement_preview: dict[str, Any] | None = None
    if _measurement_projection_enabled():
        run_measurement_preview = _build_research_owner_measurement(
            source_event_id=f"research_authority:{domain_task.task_id}:{backtest['backtest_run_id']}:{eff_trace}",
            attempt_id=f"erun-p2c-{task_hash}",
            work_ref=formal_work_ref,
            tenant_id=clean_tenant,
            persona_id=clean_persona,
            producer="research-experiment-authority",
            producer_revision=f"vectorbt:{vbt_ver}",
            effective_tool="research_run_backtest",
            tool_version="1.0.0",
            trace_id=eff_trace,
            started_at=started_at,
            completed_at=now_iso,
            duration_ms=pre_persist_duration_ms,
            outcome_category="success",
            strategy_alpha_status=_strategy_alpha_status_from_backtest(backtest),
            input_digest=str(backtest.get("input_digest") or "unknown"),
            result_digest=str(backtest.get("result_digest") or "unknown"),
            code_digest=str(backtest.get("code_digest") or "unknown"),
            env_digest=str(backtest.get("env_digest") or "unknown"),
            abs_tol=GOVERNED_BACKTEST_ABS_TOL,
            rel_tol=GOVERNED_BACKTEST_REL_TOL,
            provenance_ok=True,
            pit_and_entitlement_ok=bool(proof.approval_decision_id and (backtest.get("snapshot_id") or backtest.get("dataset_manifest_digest"))),
            # P3-A: this preview is persisted BEFORE any readback exists; it must not claim one.
            independent_readback_ok=False,
            independent_readback_reason="pending_independent_readback",
            sample_and_method_ok=True,
            evidence_refs=[
                f"authority_task:{task_receipt.authority_task_id}",
                f"vectorbt_run:{backtest['backtest_run_id']}",
                f"result_digest:{backtest['result_digest']}",
                f"strategy_spec:{proof.strategy_spec_id}",
                f"approval_decision:{proof.approval_decision_id}",
            ],
            assessed_by="owner:research-experiment-authority",
        )

    run_metadata: dict[str, Any] = {
        "idempotency_key": f"run:{eff_idem}",
        "research_mode": "formal_experiment",
        "formal_experiment_allowed": True,
        "real_backend": True,
        "stub": False,
        "approval_decision_id": proof.approval_decision_id,
        "strategy_spec_checksum": proof.checksum,
        "snapshot_id": backtest["snapshot_id"],
        "dataset_manifest_digest": backtest["dataset_manifest_digest"],
        "as_of": backtest.get("as_of"),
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
    }
    if run_measurement_preview is not None:
        run_metadata["owner_measurement"] = copy.deepcopy(run_measurement_preview)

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
        started_at=started_at,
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
        metadata=run_metadata,
    )

    try:
        run_receipt = authority.ensure_run(
            task_receipt.authority_task_id,
            domain_run,
            approval_decision_id=proof.approval_decision_id,
        )
        artifact_metadata: dict[str, Any] = {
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
        }
        if run_measurement_preview is not None:
            artifact_metadata["owner_measurement"] = copy.deepcopy(run_measurement_preview)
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
            metadata=artifact_metadata,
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
    if (
        matched_artifact is None
        or matched_artifact.get("checksum") != backtest["result_digest"]
        or str(independent_task.get("task_id") or "") != str(task_receipt.authority_task_id)
        or str(independent_run.get("run_id") or "") != str(run_receipt.authority_run_id)
        or str(independent_task.get("tenant_id") or clean_tenant) != clean_tenant
        or str(independent_run.get("tenant_id") or clean_tenant) != clean_tenant
    ):
        raise PersonaResearchWorkflowError(
            "result_unverified",
            "independent GET readback failed to verify authoritative task/run/artifact",
            status_code=502,
        )

    completed_at = _utc_now()
    total_duration_ms = max(0, int(round((time.monotonic() - started_mono) * 1000.0)))
    formal_payload: dict[str, Any] = {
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
    if _measurement_projection_enabled():
        formal_refs = [
            f"authority_task:{task_receipt.authority_task_id}",
            f"authority_run:{run_receipt.authority_run_id}",
            f"authority_artifact:{artifact_receipt.authority_artifact_id}",
            f"vectorbt_run:{backtest['backtest_run_id']}",
            f"result_digest:{backtest['result_digest']}",
            f"approval_decision:{proof.approval_decision_id}",
        ]
        formal_payload["owner_measurement"] = _build_research_owner_measurement(
            source_event_id=f"research_authority:{run_receipt.authority_run_id}:{eff_trace}",
            attempt_id=str(run_receipt.authority_run_id),
            work_ref=formal_work_ref,
            tenant_id=clean_tenant,
            persona_id=clean_persona,
            producer="research-experiment-authority",
            producer_revision=f"vectorbt:{vbt_ver}",
            effective_tool="research_run_backtest",
            tool_version="1.0.0",
            trace_id=eff_trace,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=total_duration_ms,
            outcome_category="success",
            strategy_alpha_status=_strategy_alpha_status_from_backtest(backtest),
            input_digest=str(backtest.get("input_digest") or "unknown"),
            result_digest=str(backtest.get("result_digest") or "unknown"),
            code_digest=str(backtest.get("code_digest") or "unknown"),
            env_digest=str(backtest.get("env_digest") or "unknown"),
            abs_tol=GOVERNED_BACKTEST_ABS_TOL,
            rel_tol=GOVERNED_BACKTEST_REL_TOL,
            provenance_ok=True,
            pit_and_entitlement_ok=bool(proof.approval_decision_id and (backtest.get("snapshot_id") or backtest.get("dataset_manifest_digest"))),
            independent_readback_ok=True,
            independent_readback_reason="authority_task_run_artifact_readback_verified",
            sample_and_method_ok=True,
            evidence_refs=formal_refs,
            assessed_by="owner:research-experiment-authority",
        )
    return formal_payload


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
            as_of=as_of or recorded_meta.get("as_of"),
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
    replayed_at = _utc_now()
    orig_meas = recorded_meta.get("owner_measurement") if isinstance(recorded_meta.get("owner_measurement"), Mapping) else {}
    orig_attempt_id = str(orig_meas.get("attempt_id") or authority_run_id)
    orig_work_ref = str(
        orig_meas.get("work_ref")
        or f"formal_exp:{tenant_id}:{exp_run.get('strategy_spec_id') or 'unknown'}:{str(replay['input_digest'])[:24]}"
    )
    orig_persona = str(orig_meas.get("persona_id") or "")
    replay_receipt_id = f"replay:{authority_run_id}:{replay['backtest_run_id']}"
    replay_measurement_receipt = {
        "schema_version": "persona_tool_replay_receipt.v1",
        "replay_receipt_id": replay_receipt_id,
        "original_attempt_id": orig_attempt_id,
        "original_source_event_id": orig_meas.get("source_event_id"),
        "work_ref": orig_work_ref,
        "tenant_id": str(tenant_id or "").strip(),
        "persona_id": orig_persona,
        "verifier": "verifier:research-experiment-authority-replay",
        "status": "verified" if comparison.get("verified") is True else "diverged",
        "replayed_at": replayed_at,
        "input_digest": str(replay.get("input_digest") or "unknown"),
        "result_digest": str(replay.get("result_digest") or "unknown"),
        "code_digest": str(replay.get("code_digest") or "unknown"),
        "env_digest": str(replay.get("env_digest") or "unknown"),
        "tolerance": {"abs_tol": float(abs_tol), "rel_tol": float(rel_tol)},
        "replay_receipt_ref": f"research_replay:{authority_run_id}:{replay['backtest_run_id']}",
        "artifact_refs": [
            f"authority_run:{authority_run_id}",
            f"vectorbt_replay:{replay['backtest_run_id']}",
            f"result_digest:{replay['result_digest']}",
        ],
    }
    return {
        "verified": True,
        "authority_run_id": authority_run_id,
        "artifact_digest_matched": True,
        "comparison": comparison,
        "replay_backtest_run_id": replay["backtest_run_id"],
        "replay_measurement_receipt": replay_measurement_receipt,
    }


def extract_authority_run_measurement(
    *,
    authority: ResearchAuthorityHttpClient,
    tenant_id: str,
    authority_run_id: str,
    persona_id: str = "",
) -> dict[str, Any]:
    """Read back an authoritative ExperimentRun's owner_measurement (backward-compatible with legacy runs)."""
    try:
        run_record = authority.get_run(authority_run_id, tenant_id=tenant_id)
        artifacts = authority.get_run_artifacts(authority_run_id, tenant_id=tenant_id)
    except ResearchAuthorityError as exc:
        raise PersonaResearchWorkflowError(exc.reason, str(exc), status_code=502) from exc

    params = run_record.get("parameters") if isinstance(run_record.get("parameters"), Mapping) else {}
    exp_run = params.get("experiment_run") if isinstance(params.get("experiment_run"), Mapping) else {}
    recorded_meta = exp_run.get("metadata") if isinstance(exp_run.get("metadata"), Mapping) else {}
    stored = recorded_meta.get("owner_measurement")
    if isinstance(stored, Mapping):
        return {
            "legacy_run_without_measurement": False,
            "authority_run_id": authority_run_id,
            "artifact_count": len(artifacts),
            "owner_measurement": copy.deepcopy(dict(stored)),
        }

    # Legacy pre-P3-A run: preserve old record readback with explicit unknown/pending fields.
    eff_persona = str(persona_id or exp_run.get("requested_by") or "").strip()
    eff_work_ref = f"formal_exp:{tenant_id}:{exp_run.get('strategy_spec_id') or 'unknown'}:{authority_run_id}"
    return {
        "legacy_run_without_measurement": True,
        "authority_run_id": authority_run_id,
        "artifact_count": len(artifacts),
        "owner_measurement": {
            "schema_version": "persona_tool_receipt_measurement.v1",
            "source_event_id": f"research_authority_legacy:{authority_run_id}",
            "attempt_id": authority_run_id,
            "work_ref": eff_work_ref,
            "tenant_id": str(tenant_id or "").strip(),
            "persona_id": eff_persona,
            "producer": "research-experiment-authority",
            "producer_revision": str(exp_run.get("code_version") or "unknown"),
            "source_kind": "research_owner_receipt",
            "effective_tool": "research_run_backtest",
            "tool_version": "unknown",
            "outcome": str(run_record.get("status") or "completed"),
            "outcome_category": "success" if str(run_record.get("status") or "").lower() == "completed" else "pending",
            "reason": "",
            "strategy_alpha_status": _strategy_alpha_status_from_backtest(recorded_meta),
            "cost": {
                "unit": "unknown",
                "quantity": "unknown",
                "amount": "unknown",
                "currency": "unknown",
                "source": "unknown",
                "billing_kind": "unknown",
                "is_estimated": True,
                "estimation_basis": "legacy_run_pre_p3a_metering_absent",
            },
            "timing": {
                "queued_at": None,
                "started_at": exp_run.get("started_at"),
                "completed_at": exp_run.get("finished_at"),
                "monotonic_duration_ms": "unknown",
                "owner_duration_ms": "unknown",
                "queue_wait_ms": "unknown",
                "retryable": False,
                "terminal": str(run_record.get("status") or "").lower() == "completed",
            },
            "reproducibility": {
                "status": "pending" if recorded_meta.get("result_digest") else "unavailable",
                "input_digest": str(recorded_meta.get("input_digest") or "unknown"),
                "result_digest": str(recorded_meta.get("result_digest") or "unknown"),
                "code_digest": str(recorded_meta.get("code_digest") or "unknown"),
                "env_digest": str(recorded_meta.get("env_digest") or "unknown"),
                "verifier": "unknown",
                "replayed_at": None,
                "tolerance": {"abs_tol": GOVERNED_BACKTEST_ABS_TOL, "rel_tol": GOVERNED_BACKTEST_REL_TOL},
                "replay_receipt_ref": None,
                "original_attempt_id": authority_run_id,
            },
            "evidence_quality": None,
            "artifact_refs": [f"authority_run:{authority_run_id}"],
        },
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
    started_at = _utc_now()
    started_mono = time.monotonic()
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

    completed_at = _utc_now()
    duration_ms = max(0, int(round((time.monotonic() - started_mono) * 1000.0)))
    input_digest = _sha256_canonical(canonical_input)
    result_digest = _sha256_canonical(deterministic_summary)
    ql_artifact_id = str(result.get("artifact_id") or "")
    ql_payload: dict[str, Any] = {
        "status": "completed",
        "worker": "quantlib",
        "backend": "quantlib_real",
        "real_backend": True,
        "stub": False,
        "activation_proof_ref": QUANTLIB_ACTIVATION_PROOF_REF,
        "artifact_id": ql_artifact_id,
        "artifact_family": str(result.get("artifact_family") or "pricing_report"),
        "artifact_state": "draft",
        "deployment_stage": "none",
        "analysis_path": str(result.get("analysis_path") or ""),
        "dataset_id": clean_ds_id,
        "source_dataset_refs": list(refs),
        "snapshot_id": clean_snapshot or None,
        "dataset_manifest_digest": clean_manifest or None,
        "input_digest": input_digest,
        "result_digest": result_digest,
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
    if _measurement_projection_enabled():
        ql_refs = [f"quantlib_artifact:{ql_artifact_id}", f"result_digest:{result_digest}", *list(refs)[:4]]
        ql_payload["owner_measurement"] = _build_research_owner_measurement(
            source_event_id=f"research_quantlib:{ql_artifact_id}:{input_digest[:16]}",
            attempt_id=ql_artifact_id or f"ql-{input_digest[:16]}",
            work_ref=f"pricing:{str(tenant_id or '').strip()}:{clean_ds_id}:{input_digest[:24]}",
            tenant_id=str(tenant_id or "").strip(),
            persona_id=str(persona_id or "").strip(),
            producer="research-quantlib-owner",
            producer_revision=f"QuantLib:{ql_version}",
            effective_tool="pricing_run_analytics",
            tool_version="1.0.0",
            trace_id=f"ql:{ql_artifact_id}",
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            outcome_category="success",
            strategy_alpha_status="not_applicable",
            input_digest=input_digest,
            result_digest=result_digest,
            code_digest="unknown",
            env_digest=_sha256_canonical({"python": platform.python_version(), "QuantLib": ql_version}),
            abs_tol=GOVERNED_BACKTEST_ABS_TOL,
            rel_tol=GOVERNED_BACKTEST_REL_TOL,
            provenance_ok=True,
            pit_and_entitlement_ok=bool(clean_snapshot or clean_manifest),
            independent_readback_ok=False,
            independent_readback_reason="in_process_quantlib_artifact_not_persisted_to_authority",
            sample_and_method_ok=True,
            evidence_refs=ql_refs,
            assessed_by="owner:research-quantlib-owner",
        )
    return ql_payload


def probe_p2c_research_workflow(
    base_url: str,
    *,
    timeout_seconds: float = 5.0,
    authorization: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Executable read-only acceptance probe for Research Authority P2-C readiness (mutates zero state)."""
    from services.service_token_file import configured_service_token

    root = str(base_url or "").rstrip("/")
    if not root:
        raise ValueError("base_url is required")
    auth_token = str(authorization or "").strip()
    if not auth_token:
        for var in (
            "PANTHEON_RESEARCH_PROBE_TOKEN",
            "RESEARCH_AUTHORITY_READ_TOKEN",
            "PANTHEON_RESEARCH_SERVICE_TOKEN",
            "RESEARCH_SERVICE_TOKEN",
        ):
            try:
                value = configured_service_token(var)
            except RuntimeError as exc:
                raise ValueError(f"configured research probe credential {var} is unavailable") from exc
            if value:
                auth_token = value
                break
    resolved_tenant = (
        str(tenant_id or "").strip()
        or os.getenv("PANTHEON_RESEARCH_PROBE_TENANT", "").strip()
        or os.getenv("PANTHEON_TENANT_ID", "").strip()
        or "tenant-dev"
    )

    def _get(path: str) -> Any:
        req_headers = {
            "Accept": "application/json",
            "X-Tenant-Id": resolved_tenant,
        }
        if auth_token:
            req_headers["Authorization"] = (
                auth_token if auth_token.startswith("Bearer ") else f"Bearer {auth_token}"
            )
        req = urllib.request.Request(f"{root}{path}", headers=req_headers, method="GET")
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
    "extract_authority_run_measurement",
    "probe_p2c_research_workflow",
    "run_exploratory_hypothesis_workflow",
    "run_formal_experiment_workflow",
    "run_governed_quantlib_analytics",
    "verify_formal_experiment_replay",
]


def dispatch_persona_compute_request(
    kind: str,
    body: Mapping[str, Any],
    *,
    authority_base_url: str,
    seed_store_path: str = "",
) -> dict[str, Any]:
    """Run one governed backtest / pricing request inside the dependency-bearing research image.

    The OpenClaw adapter image carries neither vectorbt nor QuantLib, so it forwards the broker-validated
    arguments here over authenticated HTTP. Every refusal is a ``PersonaResearchWorkflowError``.
    """
    from .authority import ResearchAuthorityHttpClient

    arguments = body.get("arguments")
    if not isinstance(arguments, Mapping):
        raise PersonaResearchWorkflowError("invalid_compute_request", "arguments object is required", status_code=422)
    tenant_id = str(body.get("tenant_id") or "").strip()
    persona_id = str(body.get("persona_id") or "").strip()
    trace_id = str(body.get("trace_id") or "").strip() or None
    if not tenant_id or not persona_id:
        raise PersonaResearchWorkflowError(
            "invalid_compute_request", "tenant_id and persona_id are required", status_code=422
        )
    if kind == "pricing":
        return run_governed_quantlib_analytics(
            dataset_id=str(arguments.get("dataset_id") or ""),
            source_dataset_refs=arguments.get("source_dataset_refs") or (),
            valuation_date=str(arguments.get("valuation_date") or ""),
            option_specs=arguments.get("option_specs") or (),
            bond_specs=arguments.get("bond_specs") or (),
            snapshot_id=arguments.get("snapshot_id"),
            dataset_manifest_digest=arguments.get("dataset_manifest_digest"),
            analysis_paths=arguments.get("analysis_paths"),
            tenant_id=tenant_id,
            persona_id=persona_id,
        )
    if kind != "backtest":
        raise PersonaResearchWorkflowError("invalid_compute_request", f"unknown compute kind {kind!r}", status_code=404)
    mode = str(arguments.get("research_mode") or "").strip().lower()
    common = dict(
        tenant_id=tenant_id,
        persona_id=persona_id,
        dataset=arguments.get("dataset") or {},
        strategy_params=arguments.get("strategy_params"),
        snapshot_id=arguments.get("snapshot_id"),
        dataset_manifest_digest=arguments.get("dataset_manifest_digest"),
        as_of=arguments.get("as_of"),
        asset_class=str(arguments.get("asset_class") or "equity"),
        market=str(arguments.get("market") or "TW"),
        in_sample_fraction=float(arguments.get("in_sample_fraction") or 0.70),
        init_cash=float(arguments.get("init_cash") or 100_000.0),
        seed=int(arguments.get("seed") or 0),
        trace_id=trace_id,
    )
    if mode == "exploratory":
        seed_store = None
        if seed_store_path and body.get("durable_write_authorized") is True:
            from services.source_ingestion.strategy_seed_store import StrategySpecSeedStore

            seed_store = StrategySpecSeedStore(path=seed_store_path)
        return run_exploratory_hypothesis_workflow(
            hypothesis=str(arguments.get("hypothesis") or ""),
            diagnostics_evidence=arguments.get("diagnostics_evidence"),
            market_snapshot=arguments.get("market_snapshot"),
            seed_store=seed_store,
            **common,
        )
    if mode == "formal_experiment":
        authority = ResearchAuthorityHttpClient(
            authority_base_url,
            actor_id=f"persona:{persona_id}",
            tenant_id=tenant_id,
        )
        return run_formal_experiment_workflow(
            authority=authority,
            strategy_spec=arguments.get("strategy_spec") or {},
            strategy_spec_id=arguments.get("strategy_spec_id"),
            expected_checksum=str(arguments.get("strategy_spec_checksum") or ""),
            approval_decision_id=str(arguments.get("approval_decision_id") or ""),
            approver=str(arguments.get("approver") or ""),
            approved_at=str(arguments.get("approved_at") or ""),
            strategy_artifact=arguments.get("strategy_artifact"),
            idempotency_key=arguments.get("idempotency_key"),
            **common,
        )
    raise PersonaResearchWorkflowError("invalid_research_mode", f"unsupported research_mode: {mode!r}", status_code=422)
