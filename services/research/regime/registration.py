"""Register fitted regime models as registry ``model_artifact`` entries (design R6, R9).

Lifecycle: a model is created as ``draft`` and moved to ``candidate``, where it stays.
Registry approves only against a verifiable Governance decision, and no authorized flow issues
one for a model artifact, so research never asks for approval. A paper model that passed
validation with enough training history is reported as pending that decision.

A later run over unchanged training data reuses the entry it already registered. The create
request names the run that made it, so sending it again would be a divergent replay.

``model_version`` is ``<method>@<library version>/<artifact id>`` (design R6), where the
artifact id is derived from the model's content so the same fit always maps to the same id.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping, Protocol, Sequence

if TYPE_CHECKING:
    from services.research.regime.features import RegimeConfig
    from services.research.regime.models import JumpAxisModel, VolatilityModel
    from services.research.regime.validation import ValidationReport

SCOPE = "paper"
PENDING_APPROVAL = "pending_governance_approval"


class RegistryClient(Protocol):
    """The registry owner calls the research service needs; implemented over HTTP in ``main``."""

    def create_entry(self, payload: Mapping[str, Any], *, idempotency_key: str) -> Mapping[str, Any]: ...

    def advance(self, registry_id: str, body: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def list_entries(self, strategy_id: str) -> Sequence[Mapping[str, Any]]:
        """This tenant's entries of one strategy family."""
        ...


@dataclass
class RegisteredModel:
    axis: str
    horizon: str
    model_version: str
    artifact_id: str
    registry_id: str | None
    artifact_state: str
    reason: str


def library_version(model: VolatilityModel | JumpAxisModel) -> str:
    return model.library.split(" ", 1)[1] if " " in model.library else model.library


def artifact_id_for(model: VolatilityModel | JumpAxisModel, market: str = "TW") -> str:
    axis = getattr(model, "axis", "volatility")
    return f"regime-{market.lower()}-{axis}-{model.horizon}-{model.fingerprint()[:16]}"


def model_version_for(model: VolatilityModel | JumpAxisModel, market: str = "TW") -> str:
    """``<method>@<library version>/<artifact id>``, e.g. ``jumpmodels-cjm@0.1.1/regime-tw-trend-short-…``."""
    return f"{model.method}@{library_version(model)}/{artifact_id_for(model, market)}"


def strategy_family_for(model: VolatilityModel | JumpAxisModel, market: str = "TW") -> str:
    axis = getattr(model, "axis", "volatility")
    return f"regime-{market.lower()}-{axis}-{model.horizon}"


def _semver(model_fingerprint: str) -> str:
    # One registry (strategy_id, version) per fit; a 3-part number built from the content hash keeps
    # distinct fits distinct and the same fit idempotent.
    n = int(model_fingerprint[:12], 16)
    return f"1.{n % 100000}.{(n // 100000) % 100000}"


def _same_fit(entry: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Whether ``entry`` already holds everything ``payload`` would register, apart from the run."""
    sent = json.loads(json.dumps(payload))  # compare what the owner received
    keys = ("artifact_type", "strategy_id", "version", "checksum", "storage_ref", "evaluation_summary")
    stored = entry.get("metadata") or {}
    return (all(entry.get(k) == sent[k] for k in keys)
            and (entry.get("lineage") or {}).get("source_dataset_refs") == sent["lineage"]["source_dataset_refs"]
            and all(k in stored and stored[k] == v for k, v in sent["metadata"].items()))


def prepare_regime_model_payload(
    model: VolatilityModel | JumpAxisModel, report: ValidationReport, *,
    input_refs: Sequence[str], config: RegimeConfig | None = None, market: str = "TW",
    source_run_id: str | None = None, storage_path: str = "", market_scope: str = SCOPE,
) -> dict[str, Any]:
    """Build the JSON-serializable Registry payload and metadata for one fitted model."""
    if config is None:
        from services.research.regime.features import RegimeConfig as _RegimeConfig

        config = _RegimeConfig()
    artifact_id = artifact_id_for(model, market)
    version = model_version_for(model, market)
    axis = getattr(model, "axis", "volatility")
    payload_json = json.dumps(model.to_dict(), sort_keys=True, separators=(",", ":"))
    checksum = hashlib.sha256(payload_json.encode()).hexdigest()
    lineage: dict[str, Any] = {"source_dataset_refs": sorted(set(input_refs))}
    if source_run_id:
        lineage["source_run_ids"] = [source_run_id]
    payload = {
        "artifact_type": "model_artifact",
        "strategy_id": strategy_family_for(model, market),
        "version": _semver(model.fingerprint()),
        "artifact_state": "draft",
        "lineage": lineage,
        "storage_ref": {"backend": "inline", "path": storage_path or f"inline:{artifact_id}"},
        "checksum": checksum,
        "producer_run_id": source_run_id,
        "evaluation_summary": {"validation": report.to_dict(), "model_version": version},
        "metadata": {
            "regime_classifier": True, "model_family": model.method, "model_version": version,
            "model_artifact_id": artifact_id, "axis": axis,
            "horizon": model.horizon, "market": market, "library": model.library,
            "training_start": model.train_start, "training_end": model.train_end,
            "training_sessions": model.train_sessions, "validation_status": report.status,
            "scope": market_scope, "model": model.to_dict(), "no_language_model": True,
            "input_refs": sorted(set(input_refs)),
        },
    }
    return {
        "axis": axis,
        "horizon": model.horizon,
        "model_version": version,
        "artifact_id": artifact_id,
        "market_scope": market_scope,
        "report_passed": bool(report.passed),
        "report_reason": str(report.reason),
        "train_sessions": int(model.train_sessions),
        "min_training_sessions": int(config.min_training_sessions),
        "payload": payload,
    }


def submit_prepared_regime_model(client: RegistryClient, prepared: Mapping[str, Any]) -> RegisteredModel:
    """Create the entry as draft and move it to candidate; pure stdlib (no training imports)."""
    payload = prepared["payload"]
    artifact_id = str(prepared["artifact_id"])
    version = str(prepared["model_version"])
    market_scope = str(prepared["market_scope"])
    entry = next((e for e in client.list_entries(payload["strategy_id"]) if _same_fit(e, payload)), None)
    if entry is None:
        created = client.create_entry(payload, idempotency_key=f"regime-model:{artifact_id}")
        registry_id = str(created.get("entry", created).get("registry_id") or created.get("registry_id") or "")
        state = "draft"
    else:
        registry_id, state = str(entry.get("registry_id") or ""), str(entry.get("artifact_state") or "")
    if not registry_id:
        raise ValueError("registry_entry_without_id")
    if state == "draft":
        advanced = client.advance(registry_id, {"target_state": "candidate", "expected_artifact_state": "draft",
                                                "command_key": f"{artifact_id}:candidate"})
        state = str((advanced.get("entry", advanced)).get("artifact_state") or "candidate")
    reason = str(prepared["report_reason"])
    train_sessions = int(prepared["train_sessions"])
    min_training_sessions = int(prepared["min_training_sessions"])
    enough_history = train_sessions >= min_training_sessions
    if not enough_history:
        reason = f"insufficient_training_history:{train_sessions}<{min_training_sessions}"
    elif bool(prepared["report_passed"]) and market_scope == SCOPE and state == "candidate":
        reason = PENDING_APPROVAL
    return RegisteredModel(axis=str(prepared["axis"]), horizon=str(prepared["horizon"]), model_version=version,
                           artifact_id=artifact_id, registry_id=registry_id, artifact_state=state, reason=reason)


def register_regime_model(
    client: RegistryClient, model: VolatilityModel | JumpAxisModel, report: ValidationReport, *,
    input_refs: Sequence[str], config: RegimeConfig | None = None, market: str = "TW",
    source_run_id: str | None = None, storage_path: str = "", market_scope: str = SCOPE,
) -> RegisteredModel:
    """Create the entry as draft and move it to candidate; approval is left to Governance.

    An entry already holding the same fit keeps its lineage and state; only a leftover draft is
    moved on. A failed registry call raises; the caller fails the request closed.
    """
    prepared = prepare_regime_model_payload(
        model, report, input_refs=input_refs, config=config, market=market,
        source_run_id=source_run_id, storage_path=storage_path, market_scope=market_scope,
    )
    return submit_prepared_regime_model(client, prepared)


# ---------------------------------------------------------------------------
# Production entry point: fit, validate and register on request
# ---------------------------------------------------------------------------

MODEL_AXES = ("volatility", "trend", "risk_appetite")


def fit_and_prepare_regime_research(
    observations: Sequence[Mapping[str, Any]], *, decision_time: Any,
    config: RegimeConfig | None = None, market: str = "TW", source_run_id: str | None = None,
    axes: Sequence[str] = MODEL_AXES, horizons: Sequence[str] = ("short", "medium"),
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fit and walk-forward validate all regime axes, returning JSON-serializable summary and payloads."""
    from services.research.regime.features import (
        BUILDERS, PROPOSALS, RegimeConfig as _RegimeConfig, build_macro_inputs,
    )
    from services.research.regime.validation import fit_and_validate

    config = config or _RegimeConfig()
    results: list[dict[str, Any]] = []
    prepared: list[dict[str, Any]] = []
    for axis in axes:
        for horizon in horizons:
            inputs = BUILDERS[axis](observations, decision_time=decision_time, horizon=horizon, config=config)
            entry: dict[str, Any] = {"axis": axis, "horizon": horizon, "input_refs": list(inputs.input_refs)}
            if not inputs.available:
                entry.update(status="unavailable", reason=inputs.reason)
                results.append(entry)
                continue
            model, report = fit_and_validate(inputs, config)
            entry.update(status=report.status, reason=report.reason, validation=report.to_dict(), sessions=inputs.sessions)
            if model is not None:
                spec = prepare_regime_model_payload(
                    model, report, input_refs=inputs.input_refs, config=config,
                    market=market, source_run_id=source_run_id,
                )
                prepared.append({"axis_index": len(results), "prepared": spec})
            results.append(entry)
    macro_sessions, macro_inputs = build_macro_inputs(observations, decision_time=decision_time, config=config)
    macro = {"axis": "macro", "method": "rule_based", "input_refs": list(macro_inputs.input_refs)}
    if macro_inputs.available:
        macro.update(status="available", sessions=len(macro_sessions), latest=macro_sessions[-1].__dict__)
    else:
        macro.update(status="unavailable", reason=macro_inputs.reason)
    results.append(macro)
    summary = {
        "market": market,
        "decision_time": str(decision_time),
        "paper_only": True,
        "no_language_model": True,
        "status": "unavailable",
        "axes": results,
        "approved": [],
        "config": config.to_dict(),
        "proposals": list(PROPOSALS),
    }
    return summary, prepared


def complete_regime_research_registrations(
    summary: Mapping[str, Any], prepared: Sequence[Mapping[str, Any]], *, client: RegistryClient | None,
) -> dict[str, Any]:
    """Register prepared model payloads through ``client``; pure stdlib (no training imports)."""
    axes = [dict(entry) for entry in summary["axes"]]
    for item in prepared:
        entry = axes[int(item["axis_index"])]
        if client is None:
            entry["registration"] = {"status": "not_requested"}
        else:
            registered = submit_prepared_regime_model(client, item["prepared"])
            entry["registration"] = {
                "status": registered.artifact_state,
                "registry_id": registered.registry_id,
                "model_version": registered.model_version,
                "reason": registered.reason,
            }
    fitted = [r for r in axes if r.get("registration", {}).get("status") in ("candidate", "approved")]
    return {
        "market": summary["market"],
        "decision_time": summary["decision_time"],
        "paper_only": summary["paper_only"],
        "no_language_model": summary["no_language_model"],
        "status": "completed" if fitted else "unavailable",
        "axes": axes,
        "approved": [r["registration"]["model_version"] for r in fitted if r["registration"]["status"] == "approved"],
        "config": summary["config"],
        "proposals": summary["proposals"],
    }


def run_regime_research(
    observations: Sequence[Mapping[str, Any]], *, decision_time: Any, client: RegistryClient | None,
    config: RegimeConfig | None = None, market: str = "TW", source_run_id: str | None = None,
    axes: Sequence[str] = MODEL_AXES, horizons: Sequence[str] = ("short", "medium"),
) -> dict[str, Any]:
    """Fit, walk-forward validate and register the regime models over governed observations.

    Fail-closed by construction: an axis whose inputs are missing is reported ``unavailable``
    with the reason and fits nothing; with too little history a model may be fitted but is only
    registered as a candidate; every registered model stays a candidate. The macro axis is a
    rule set (no fitted model) and is reported from the NDC series. No language model is used.
    """
    summary, prepared = fit_and_prepare_regime_research(
        observations, decision_time=decision_time, config=config, market=market,
        source_run_id=source_run_id, axes=axes, horizons=horizons,
    )
    return complete_regime_research_registrations(summary, prepared, client=client)
