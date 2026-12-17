"""Card registration must bind the artifact identity to the registered StrategySpec.

The scenarios reuse (read-only) the formal end-to-end construction of
``test_hypothesis_card_gate_candidate``: the real approved Registry entry, gate run
metadata, registrar, demand and governance. At the final ``register_card_pass`` call the
approved entry is copied, tampered, its artifact/entry digests recomputed (so digest
consistency holds) and submitted. The old entry point (identity check disabled) reaches
registration; the real one rejects first, with zero Registry/governance/queue growth.
"""
from __future__ import annotations

import copy
from typing import Any

import pytest

from services.registry.strategy_artifact import strategy_artifact_checksum, strategy_spec_payload_checksum
from services.registry.storage import get_store
from services.research.strategy_spec.conversion import card_rule_artifact_id, card_rule_identity
from services.research.alpha_replication import admission as adm
from services.research.alpha_replication.admission import CardAdmissionError, register_card_pass
from services.research.tests import test_hypothesis_card_gate_candidate as formal


class _Reached(Exception):
    pass


def _sid_swap(spec, art): art["strategy_id"] = "someone-else"
def _sid_missing_in_spec(spec, art): spec.pop("strategy_id")
def _sid_null_in_spec(spec, art): spec["strategy_id"] = None
def _sid_mismatch_in_spec(spec, art): spec["strategy_id"] = "someone-else"
def _artifact_id_swap(spec, art): art["artifact_id"] = "card-rule-" + "0" * 24
def _source_swap(spec, art): art["lineage"]["source_strategy_spec_id"] = "someone-else"
def _source_removed(spec, art): art["lineage"].pop("source_strategy_spec_id")
def _lineage_removed(spec, art): art.pop("lineage")
def _params_tamper(spec, art): art["parameters"]["tampered"] = 5

def _rule_param_w(spec, art):
    """Reviewer counterexample: keep the source rule, change w, recompute a self-consistent card-rule id."""
    art["parameters"]["w"] = art["parameters"]["w"] + 1
    for c in art["mutation_surface"].get("controls") or []:
        if c.get("parameter_key") == "w":
            c["current_value"] = art["parameters"]["w"]
    art["artifact_id"] = card_rule_artifact_id(card_rule_identity(
        art["strategy_id"], art["strategy_logic"], art["parameters"], art["parameters"]["data_source"]))
def _rule_removed(spec, art): spec["metadata"].pop("factor_rule_v1")
def _binding_removed(spec, art): spec["metadata"].pop("backtest_dataset")
def _binding_other_dataset(spec, art): spec["metadata"]["backtest_dataset"]["dataset_id"] = "other-dataset"

SCENARIOS = [_rule_param_w, _rule_removed, _binding_removed, _binding_other_dataset, _sid_swap, _sid_missing_in_spec, _sid_null_in_spec, _sid_mismatch_in_spec, _artifact_id_swap,
             _source_swap, _source_removed, _lineage_removed, _params_tamper]


def _tampered(entry: dict[str, Any], mutate) -> dict[str, Any]:
    forged = copy.deepcopy(entry)
    spec = forged["metadata"]["strategy_spec"]
    mutate(spec, spec["metadata"]["strategy_artifact"])
    spec["metadata"]["strategy_artifact_checksum"] = strategy_artifact_checksum(spec["metadata"]["strategy_artifact"])
    forged["checksum"] = strategy_spec_payload_checksum(spec)
    return forged


def test_forged_cards_rejected_before_any_effect_and_old_entry_accepts_them(tmp_path, monkeypatch):
    captured: dict[str, Any] = {}
    real_env = formal.OwnerEnvironment

    def make_env(*a, **kw):
        captured["env"] = real_env(*a, **kw)
        return captured["env"]

    monkeypatch.setattr(formal, "OwnerEnvironment", make_env)
    real_register = register_card_pass
    report: dict[str, Any] = {}

    def probe(*, registrar, entry, demand, run_metadata):
        env = captured["env"]

        def counts():
            return (len(env.governance.decisions), len(env.research.alpha_replication_queue.list_all()),
                    len(env.research.alpha_replication_admission_store.list_admissions()),
                    len(get_store().list_all_entries()))

        class Spy:
            def __init__(self): self.calls = 0
            def __getattr__(self, n): return getattr(registrar, n)
            def register_passed_attempt(self, **kw):
                self.calls += 1
                raise _Reached

        before = counts()
        for mutate in SCENARIOS:
            forged = _tampered(entry, mutate)
            spy = Spy()
            with pytest.raises(CardAdmissionError, match="card_identity"):
                register_card_pass(registrar=spy, entry=forged, demand=demand, run_metadata=run_metadata)
            assert spy.calls == 0, mutate.__name__
            # Old entry point (identity check absent) accepts the same forged card.
            with monkeypatch.context() as m:
                m.setattr(adm, "verify_card_artifact_identity", lambda e, a: None)
                legacy = Spy()
                with pytest.raises(_Reached):
                    register_card_pass(registrar=legacy, entry=forged, demand=demand, run_metadata=run_metadata)
                assert legacy.calls == 1, mutate.__name__
        assert counts() == before
        report["done"] = True
        first = real_register(registrar=registrar, entry=entry, demand=demand, run_metadata=run_metadata)
        retry = real_register(registrar=registrar, entry=entry, demand=demand, run_metadata=run_metadata)
        report["first"], report["retry"] = first, retry
        return first

    monkeypatch.setattr(formal, "register_card_pass", probe)
    formal.test_stored_text_to_registered_candidate_end_to_end(tmp_path, monkeypatch)
    assert report["done"] and report["first"]["status"] == "approved"
    assert report["retry"]["status"] == "approved"
