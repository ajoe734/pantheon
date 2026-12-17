"""Card registration must bind the artifact identity to the registered StrategySpec.

Counterexamples rebuild the artifact checksum after tampering, so digest consistency
alone would accept them; ``register_card_pass`` must reject before any side effect.
"""
from __future__ import annotations

import copy
from typing import Any

import pytest

from services.registry.strategy_artifact import strategy_artifact_checksum
from services.research.alpha_replication.admission import (
    CardAdmissionError,
    register_card_pass,
    verify_card_artifact_identity,
)
from services.research.strategy_spec.conversion import build_card_strategy_artifact
from services.research.strategy_spec.test_conversion import _BINDING, _rule

SID = "strategy-card-1"


class _SpyRegistrar:
    """Any touch of the registrar or its stores is a side effect."""

    def __init__(self) -> None:
        self.touched: list[str] = []
        self.data_dir = "/nonexistent-must-not-be-read"

    def __getattr__(self, name: str) -> Any:
        self.touched.append(name)
        raise AssertionError(f"registrar touched: {name}")


def _entry(artifact: dict[str, Any], strategy_id: str = SID) -> dict[str, Any]:
    return {"strategy_id": strategy_id, "registry_id": "reg-1", "metadata": {"strategy_spec": {
        "strategy_id": strategy_id,
        "metadata": {"strategy_artifact": artifact,
                     "strategy_artifact_checksum": strategy_artifact_checksum(artifact),
                     "backtest_dataset": {"dataset_id": _BINDING["dataset_id"]}}}}}


def _good() -> dict[str, Any]:
    return build_card_strategy_artifact(_rule(), strategy_id=SID, dataset_binding=_BINDING)


def _meta() -> dict[str, Any]:
    return {"replication_gate": {"family_id": "f"}, "backtest_run_id": "run-1"}


def _swap_artifact_id(a): a["artifact_id"] = "card-rule-" + "0" * 24
def _swap_strategy_id(a): a["strategy_id"] = "someone-else"
def _swap_source_spec(a): a["lineage"]["source_strategy_spec_id"] = "someone-else"
def _drop_lineage(a): a.pop("lineage")
def _drop_source_spec(a): a["lineage"].pop("source_strategy_spec_id")
def _tamper_params(a): a["parameters"]["w"] = 5  # id no longer derived from the content


@pytest.mark.parametrize("mutate", [_swap_artifact_id, _swap_strategy_id, _swap_source_spec,
                                    _drop_lineage, _drop_source_spec, _tamper_params])
def test_mismatched_card_rejected_before_any_registration_effect(mutate):
    artifact = _good()
    mutate(artifact)
    entry = _entry(artifact)  # checksum recomputed over the tampered artifact: digest is consistent
    assert entry["metadata"]["strategy_spec"]["metadata"]["strategy_artifact_checksum"] == \
        strategy_artifact_checksum(artifact)
    registrar = _SpyRegistrar()
    with pytest.raises(CardAdmissionError, match="card_identity"):
        register_card_pass(registrar=registrar, entry=entry, demand={"demand_id": "d"}, run_metadata=_meta())
    assert registrar.touched == []


def test_entry_bound_to_other_strategy_rejected():
    artifact = _good()  # genuine artifact of SID presented under another registry strategy
    with pytest.raises(CardAdmissionError, match="card_identity"):
        verify_card_artifact_identity(_entry(artifact, strategy_id="other-strategy"), artifact)


def test_legitimate_compiled_card_passes_identity_and_is_deterministic():
    artifact = _good()
    verify_card_artifact_identity(_entry(artifact), artifact)
    verify_card_artifact_identity(_entry(artifact), copy.deepcopy(_good()))
