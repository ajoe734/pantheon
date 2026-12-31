"""HTTP surface of the regime evaluator (design R12, C2).

One mutating route, ``POST /api/registry/regime/evaluate``, uses the registry's existing write
authentication. Every ``GET`` is read-only and serves approved-model records only (candidate
records are stored ``proposed`` and never served). Tenant scoping follows the strategy spec's
owner tenant; the shared market-state measurement is a market fact and is not tenant-scoped.
"""
from __future__ import annotations

import os
import re
from typing import Any, Mapping, Optional

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel

from ..models import ArtifactState, ArtifactType, utc_now_iso
from .evaluator import HORIZONS, MARKET, MODEL_AXES, EvaluationRefused, RegimeEvaluator, select_model_sets
from .store import get_regime_store

router = APIRouter()
STORE_ROOT_ENV = "REGISTRY_REGIME_STORE_ROOT"
# The market data store source-ingest writes (services/source_ingestion/runtime.py); datasets live in
# ``<root>/normalized/<dataset>``.
DEFAULT_STORE_ROOT = "/data/source-ingest/market_data_store"


class EvaluateRequest(BaseModel):
    session: str
    market: str = MARKET
    verify_inputs: bool = False
    # Opt-in: ``session`` is the requested session; evaluate the latest one with a visible index close.
    latest_complete_session: bool = False


# Least-privilege role accepted on POST /regime/evaluate only: absent from the registry write and read
# role sets, so every other registry route refuses it.
REGIME_EVALUATOR_ROLE = "regime-evaluator"
REGIME_EVALUATE_ROLES = ("operator", "registry-writer", "admin", REGIME_EVALUATOR_ROLE)


def _semver(version: str) -> tuple:
    try:
        return tuple(int(p) for p in str(version).split("."))
    except ValueError:
        return (-1,)


def _store_root() -> str:
    return os.environ.get(STORE_ROOT_ENV) or DEFAULT_STORE_ROOT


def _observations_loader(
    decision_time: Any = None,
    datasets: Optional[tuple[str, ...]] = None,
    *,
    digest_time: Any = None,
):
    def load():
        from pathlib import Path

        from services.research.regime.features import (
            REGISTRY_FILE_CACHE, load_governed_observations, missing_input_datasets,
        )

        root = _store_root()
        if not Path(root).is_dir():
            raise EvaluationRefused("governed_store_unavailable", "governed dataset root is not mounted")
        missing = missing_input_datasets(root)
        if missing:
            raise EvaluationRefused("session_data_incomplete", "missing_datasets:" + ",".join(missing))
        return load_governed_observations(
            root, decision_time=decision_time, digest_time=digest_time, datasets=datasets,
            file_cache=REGISTRY_FILE_CACHE,
        )[0]

    return load


_DEFAULT_OBSERVATIONS_LOADER = _observations_loader


def _preflight_observations(body: "EvaluateRequest", now: str) -> tuple[list, str]:
    """Load and check the governed inputs before any registry entry is read.

    Refuses (nothing read from the registry) when the request is invalid, the store is absent, a declared
    input dataset has no normalized directory (each one is listed), or the session close is not visible.
    Returns the observations and the session to evaluate. With ``latest_complete_session`` the
    observations are those available at ``now`` and the session is the latest complete one.
    """
    from .evaluator import SESSION_RE, latest_complete_session, session_complete, visible_at

    if body.market != MARKET:
        raise EvaluationRefused("unsupported_market", body.market)
    if not SESSION_RE.match(body.session):
        raise EvaluationRefused("invalid_session", body.session)
    if _observations_loader is _DEFAULT_OBSERVATIONS_LOADER:
        if body.latest_complete_session:
            from services.research.regime.features import REGIME_INPUT_DATASETS
            from services.source_ingestion.feature_catalogue import parse_time

            index_obs = visible_at(_observations_loader(None, ("tw_index_daily",))(), now)
            evaluated = latest_complete_session(index_obs, body.session, now=now)
            cutoff = min(parse_time(now), parse_time(evaluated, end_of_day=True))
            rest = tuple(d for d in REGIME_INPUT_DATASETS if d != "tw_index_daily")
            other_obs = visible_at(_observations_loader(cutoff, rest, digest_time=now)(), now)
            return index_obs + other_obs, evaluated
        observations = _observations_loader(body.session, digest_time=now)()
    else:
        observations = _observations_loader()()
    if body.latest_complete_session:
        observations = visible_at(observations, now)
        return observations, latest_complete_session(observations, body.session, now=now)
    refusal = session_complete(observations, body.session)
    if refusal:
        raise EvaluationRefused("session_data_incomplete", refusal)
    return observations, body.session


def _scoped(ctx, row: dict) -> bool:
    from .. import service as svc
    from ..models import BUILTIN_TENANT

    if "admin" in ctx.roles:
        return True
    return row.get("owner_tenant") in (BUILTIN_TENANT, svc._caller_tenant(ctx))


_CHECKSUM_HEX_RE = re.compile(r"^[a-f0-9]{64}$")
_LINEAGE_REF_KEYS = (
    "parent_registry_ids",
    "source_run_ids",
    "source_dataset_refs",
    "source_strategy_spec_id",
)


def validate_regime_candidate_for_approval(entry: Any) -> dict[str, Any]:
    """Fail-closed check that a Registry entry is a validated paper regime model candidate.

    This is a non-HTTP programmatic/operator helper with no production caller on
    ``POST /api/registry/entries/{registry_id}/advance``; its regime-metadata and
    validation-report checks apply only when invoked programmatically or manually
    (see runbook Step 1). Canonical approval on ``POST /advance`` enforces authoritative
    unscoped Governance ``ApprovalDecision``, tenant, CAS, and retired-approver checks
    without widening paper auto-approval or bypassing auth.
    """
    from ..split_api import RegistryError

    data = entry.to_dict() if hasattr(entry, "to_dict") else (dict(entry) if isinstance(entry, Mapping) else None)
    if not isinstance(data, Mapping):
        raise RegistryError("Regime candidate entry must be a mapping or RegistryEntry")

    art_type = data.get("artifact_type")
    art_type_val = art_type.value if hasattr(art_type, "value") else art_type
    if art_type_val != ArtifactType.MODEL_ARTIFACT.value:
        raise RegistryError(f"Regime candidate must be a model_artifact, got {art_type_val!r}")

    art_state = data.get("artifact_state")
    art_state_val = art_state.value if hasattr(art_state, "value") else art_state
    if art_state_val != ArtifactState.CANDIDATE.value:
        raise RegistryError(f"Regime candidate must be in candidate state, got {art_state_val!r}")

    checksum = data.get("checksum")
    if not isinstance(checksum, str) or not _CHECKSUM_HEX_RE.fullmatch(checksum):
        raise RegistryError("Regime candidate checksum must be a 64-character lowercase SHA-256 hex digest")

    lineage = data.get("lineage")
    if not isinstance(lineage, Mapping) or not any(lineage.get(k) for k in _LINEAGE_REF_KEYS):
        raise RegistryError("Regime candidate must carry non-empty lineage references")

    metadata = data.get("metadata")
    if not isinstance(metadata, Mapping):
        raise RegistryError("Regime candidate metadata is required")
    if metadata.get("regime_classifier") is not True:
        raise RegistryError("Regime candidate metadata.regime_classifier must be true")
    if metadata.get("scope") != "paper":
        raise RegistryError("Regime candidate metadata.scope must be 'paper'")
    if metadata.get("market") != MARKET:
        raise RegistryError(f"Regime candidate metadata.market must be {MARKET!r}")
    axis = metadata.get("axis")
    horizon = metadata.get("horizon")
    if axis not in MODEL_AXES:
        raise RegistryError(f"Regime candidate metadata.axis is invalid: {axis!r}")
    if horizon not in HORIZONS:
        raise RegistryError(f"Regime candidate metadata.horizon is invalid: {horizon!r}")
    if not isinstance(metadata.get("model"), dict):
        raise RegistryError("Regime candidate metadata.model must be an object")
    if metadata.get("validation_status") != "validated":
        raise RegistryError(f"Regime candidate metadata.validation_status must be 'validated', got {metadata.get('validation_status')!r}")

    eval_summary = data.get("evaluation_summary")
    validation = eval_summary.get("validation") if isinstance(eval_summary, Mapping) else None
    if not isinstance(validation, Mapping):
        raise RegistryError("Regime candidate evaluation_summary.validation is required")
    if (
        validation.get("status") != "validated"
        or validation.get("passed") is not True
        or validation.get("reason") != "validation_passed"
    ):
        raise RegistryError("Regime candidate validation report did not pass")
    if validation.get("axis") is not None and validation.get("axis") != axis:
        raise RegistryError("Regime candidate validation.axis does not match metadata.axis")
    if validation.get("horizon") is not None and validation.get("horizon") != horizon:
        raise RegistryError("Regime candidate validation.horizon does not match metadata.horizon")

    return {
        "registry_id": data.get("registry_id"),
        "version": data.get("version"),
        "axis": axis,
        "horizon": horizon,
        "market": metadata["market"],
        "scope": metadata["scope"],
        "checksum": checksum,
    }


def promote_regime_candidate(
    registry_service: Any,
    registry_id: str,
    *,
    approval_decision_id: str,
    command_key: str,
    actor: dict[str, Any],
    expected_version: str,
    expected_updated_at: str,
    expected_artifact_state: ArtifactState = ArtifactState.CANDIDATE,
):
    """Promote a validated paper regime candidate to ``approved`` via Governance authority.

    This is a non-HTTP programmatic/operator helper with no production caller on
    ``POST /api/registry/entries/{registry_id}/advance``. When called directly it runs
    ``validate_regime_candidate_for_approval`` before delegating Governance decision
    verification, tenant scoping, CAS, and receipt replay to
    ``RegistryService.advance_artifact_state``. Never accepts a caller-supplied approver.
    """
    current = registry_service.get(registry_id).entry
    has_receipt = (
        current.artifact_state == ArtifactState.APPROVED
        and registry_service.get_command_receipt(
            registry_id, command_key, actor=actor, command_type="advance"
        )
        is not None
    )
    if not has_receipt:
        validate_regime_candidate_for_approval(current)
    return registry_service.advance_artifact_state(
        registry_id,
        ArtifactState.APPROVED,
        approver=None,
        approval_decision_id=approval_decision_id,
        command_key=command_key,
        actor=actor,
        expected_artifact_state=expected_artifact_state,
        expected_version=expected_version,
        expected_updated_at=expected_updated_at,
    )


@router.post("/api/registry/regime/evaluate")
def evaluate(body: EvaluateRequest, authorization: Optional[str] = Header(default=None),
             x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
    from .. import service as svc

    svc._authenticate_registry(authorization, required_roles=REGIME_EVALUATE_ROLES)
    try:
        now = utc_now_iso()
        observations, session = _preflight_observations(body, now)
        ctx, header_tenant = svc._strategy_spec_read_scope(authorization, x_tenant_id)
        strategies = svc.list_regime_evaluation_strategies(ctx, header_tenant)
        models = svc.list_regime_evaluation_models()
        selected = select_model_sets(models, body.market)
        if not selected:
            raise EvaluationRefused("no_regime_model", "no approved or candidate regime model artifact")
        store = get_regime_store()
        combined_sets: list[dict[str, Any]] = []
        for status, chosen in selected.items():
            scoped = RegimeEvaluator(
                store.for_model_status(status), lambda: observations, clock=lambda: now
            ).evaluate(
                session=session,
                market=body.market,
                models=list(chosen.values()),
                strategies=strategies,
                verify_inputs=body.verify_inputs,
            )
            combined_sets.extend(scoped["sets"])
        result: dict[str, Any] = {"market": body.market, "session": session, "sets": combined_sets}
        if body.latest_complete_session:
            result = {**result, "requested_session": body.session, "evaluated_session": session}
        return result
    except EvaluationRefused as exc:
        status = 422 if exc.code in ("invalid_session", "unsupported_market") else 409
        raise HTTPException(status_code=status, detail={"code": exc.code, "detail": exc.detail}) from exc


@router.get("/api/registry/regime/market-state/{market}/{session}")
def read_market_state(market: str, session: str, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    from .. import service as svc

    svc._authenticate_registry_read(authorization)
    rows = get_regime_store().list_market_states(market, session)
    if not rows:
        raise HTTPException(status_code=404, detail="no served market state for this market and session")
    return {"market": market, "session": session, "market_states": rows}


@router.get("/api/registry/regime/states")
def read_states(strategy_id: Optional[str] = Query(default=None), session: Optional[str] = Query(default=None),
                market: str = Query(default=MARKET), authorization: Optional[str] = Header(default=None),
                x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
    from .. import service as svc

    ctx, _ = svc._strategy_spec_read_scope(authorization, x_tenant_id)
    rows = [r for r in get_regime_store().list_regimes(strategy_id=strategy_id, session=session, market=market)
            if r["model_status"] == "approved" and _scoped(ctx, r)]
    return {"regime_states": [r["record"] for r in rows]}


@router.get("/api/registry/regime/strategies/{strategy_id}/active")
def read_active(strategy_id: str, authorization: Optional[str] = Header(default=None),
                x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
    from .. import service as svc

    ctx, _ = svc._strategy_spec_read_scope(authorization, x_tenant_id)
    rows = [r for r in get_regime_store().list_regimes(strategy_id=strategy_id, states=("active",))
            if r["model_status"] == "approved" and _scoped(ctx, r)]
    if not rows:
        raise HTTPException(status_code=404, detail="no active regime state for this strategy")
    return rows[-1]["record"]
