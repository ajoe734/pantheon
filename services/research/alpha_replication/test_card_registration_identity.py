"""Card registration must bind the artifact identity to the registered StrategySpec.

The scenarios reuse (read-only) the formal end-to-end construction of
``test_hypothesis_card_gate_candidate``: the real approved Registry entry, gate run
metadata, registrar, demand and governance.

1. ``test_forged_cards_with_gate_evaluations_rejected_and_old_entry_approves`` mutates the
   distilled card payload *before* the first ``POST /api/registry/strategy-specs`` (recomputing
   ``strategy_artifact_checksum`` and ``strategy_spec_payload_checksum``) so the formal test
   gate produces a genuine matching passing evaluation for the forged artifact. The real
   ``register_card_pass`` rejects before calling ``registrar.register_passed_attempt`` with zero
   side effects (counts remain ``(1, 1, 1, 1)``), while disabling
   ``verify_card_artifact_identity`` lets the real registrar approve and increment all four
   stores from ``1`` to ``2``.
2. ``test_forged_matrix_rejected_before_registrar_and_legit_registers_with_retry`` probes a
   broad forged-card matrix against ``register_card_pass`` before legitimate registration and
   idempotent retry.
"""
from __future__ import annotations

import copy
from typing import Any
import urllib.request

import pytest

from services.registry.storage import get_store, reset_store
from services.registry.strategy_artifact import strategy_artifact_checksum, strategy_spec_payload_checksum
from services.research.alpha_replication import admission as adm
from services.research.alpha_replication.admission import CardAdmissionError, register_card_pass
from services.research.strategy_spec.conversion import (
    build_card_strategy_artifact,
    card_rule_artifact_id,
    card_rule_identity,
)
from services.research.tests import test_hypothesis_card_gate_candidate as formal


@pytest.fixture(autouse=True)
def _restore_process_globals(monkeypatch):
    """Keep the in-process owner wiring and memory Registry isolated across parametrized runs."""
    monkeypatch.setenv("REGISTRY_STORE_BACKEND", "memory")
    opener = urllib.request._opener
    reset_store()
    yield
    urllib.request._opener = opener
    reset_store()


def _counts(env: Any) -> tuple[int, int, int, int]:
    return (
        len(env.governance.decisions),
        len(env.research.alpha_replication_queue.list_all()),
        len(env.research.alpha_replication_admission_store.list_admissions()),
        len(get_store().list_all_entries()),
    )


class _CountingRegistrar:
    """Delegate to the real registrar while counting ``register_passed_attempt`` calls."""

    def __init__(self, registrar: Any) -> None:
        self._registrar = registrar
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._registrar, name)

    def register_passed_attempt(self, **kw: Any) -> dict[str, Any]:
        self.calls += 1
        return self._registrar.register_passed_attempt(**kw)


def _sid_swap(spec, art): art["strategy_id"] = "someone-else"
def _sid_missing_in_spec(spec, art): spec.pop("strategy_id")
def _sid_null_in_spec(spec, art): spec["strategy_id"] = None
def _sid_mismatch_in_spec(spec, art): spec["strategy_id"] = "someone-else"
def _artifact_id_swap(spec, art): art["artifact_id"] = "card-rule-" + "0" * 24
def _source_swap(spec, art): art["lineage"]["source_strategy_spec_id"] = "someone-else"
def _source_removed(spec, art): art["lineage"].pop("source_strategy_spec_id")
def _lineage_removed(spec, art): art.pop("lineage")
def _params_tamper(spec, art): art["parameters"]["tampered"] = 5


def _order_quantity_float(spec, art):
    """Finding 1: 10 -> 10.0 keeps Python dict equality, changes JSON card-rule id."""
    assert type(art["parameters"]["order_quantity"]) is int
    orig_id = art["artifact_id"]
    art["parameters"]["order_quantity"] = float(art["parameters"]["order_quantity"])
    recomputed = card_rule_artifact_id(
        card_rule_identity(
            art["strategy_id"], art["strategy_logic"], art["parameters"], art["parameters"]["data_source"]
        )
    )
    assert recomputed != orig_id


def _binding_symbols_removed_shrunk(spec, art):
    """Finding 2: drop governed backtest_dataset.symbols and shrink artifact symbols."""
    binding = spec["metadata"]["backtest_dataset"]
    assert "market_boundary" in binding
    assert len(binding["symbols"]) >= 2
    binding.pop("symbols")
    art["parameters"]["symbols"] = art["parameters"]["symbols"][:1]
    art["artifact_id"] = card_rule_artifact_id(
        card_rule_identity(
            art["strategy_id"], art["strategy_logic"], art["parameters"], art["parameters"]["data_source"]
        )
    )


def _binding_symbols_mismatch_boundary(spec, art):
    binding = spec["metadata"]["backtest_dataset"]
    assert "market_boundary" in binding
    assert len(binding["symbols"]) >= 2
    binding["symbols"] = binding["symbols"][:1]
    art["parameters"]["symbols"] = list(binding["symbols"])
    art["artifact_id"] = card_rule_artifact_id(
        card_rule_identity(
            art["strategy_id"], art["strategy_logic"], art["parameters"], art["parameters"]["data_source"]
        )
    )


def _lineage_dataset_refs_tamper(spec, art):
    """Finding 3: replace lineage.source_dataset_refs while keeping everything else intact."""
    art["lineage"]["source_dataset_refs"] = ["different-dataset"]


def _binding_source_dataset_refs_removed(spec, art):
    spec["metadata"]["backtest_dataset"].pop("source_dataset_refs")


def _bar_frequency_tamper(spec, art):
    art["parameters"]["bar_frequency"] = "1h"
    art["artifact_id"] = card_rule_artifact_id(
        card_rule_identity(
            art["strategy_id"], art["strategy_logic"], art["parameters"], art["parameters"]["data_source"]
        )
    )


def _provenance_refs_tamper(spec, art):
    art["provenance_refs"] = ["source:tampered"]


def _rule_param_w(spec, art):
    """Reviewer counterexample: keep the source rule, change w, recompute a self-consistent card-rule id."""
    art["parameters"]["w"] = art["parameters"]["w"] + 1
    for c in art["mutation_surface"].get("controls") or []:
        if c.get("parameter_key") == "w":
            c["current_value"] = art["parameters"]["w"]
    art["artifact_id"] = card_rule_artifact_id(
        card_rule_identity(
            art["strategy_id"], art["strategy_logic"], art["parameters"], art["parameters"]["data_source"]
        )
    )


def _rule_removed(spec, art): spec["metadata"].pop("factor_rule_v1")
def _binding_removed(spec, art): spec["metadata"].pop("backtest_dataset")
def _binding_other_dataset(spec, art): spec["metadata"]["backtest_dataset"]["dataset_id"] = "other-dataset"


SCENARIOS = [
    _order_quantity_float,
    _binding_symbols_removed_shrunk,
    _binding_symbols_mismatch_boundary,
    _lineage_dataset_refs_tamper,
    _binding_source_dataset_refs_removed,
    _bar_frequency_tamper,
    _provenance_refs_tamper,
    _rule_param_w,
    _rule_removed,
    _binding_removed,
    _binding_other_dataset,
    _sid_swap,
    _sid_missing_in_spec,
    _sid_null_in_spec,
    _sid_mismatch_in_spec,
    _artifact_id_swap,
    _source_swap,
    _source_removed,
    _lineage_removed,
    _params_tamper,
]


def _tampered(entry: dict[str, Any], mutate) -> dict[str, Any]:
    forged = copy.deepcopy(entry)
    spec = forged["metadata"]["strategy_spec"]
    mutate(spec, spec["metadata"]["strategy_artifact"])
    spec["metadata"]["strategy_artifact_checksum"] = strategy_artifact_checksum(spec["metadata"]["strategy_artifact"])
    forged["checksum"] = strategy_spec_payload_checksum(spec)
    return forged


@pytest.mark.parametrize(
    ("case_name", "mutate"),
    [
        ("artifact_id_zero_swap", _artifact_id_swap),
        ("order_quantity_int_to_float", _order_quantity_float),
        ("binding_symbols_removed_and_artifact_shrunk", _binding_symbols_removed_shrunk),
        ("lineage_source_dataset_refs_tampered", _lineage_dataset_refs_tamper),
    ],
)
def test_forged_cards_with_gate_evaluations_rejected_and_old_entry_approves(
    tmp_path, monkeypatch, case_name, mutate
):
    """Gate-matched forged cards fail before registrar (zero side effects), while old entry approves them."""
    captured: dict[str, Any] = {}
    real_env = formal.OwnerEnvironment
    real_distill = formal._distill
    real_register = register_card_pass
    real_admit = adm.CardSpecAdmissionOwner.admit

    def admit_as_before_the_hold(owner, entry, demands):
        """Admission now holds the forged card before any write. Assert that, then admit it the old way so the
        registration boundary is still exercised against a card admitted before the hold existed."""
        env = captured["env"]
        before = _counts(env)
        held = owner.admit_unpatched(entry, demands)
        assert held["status"] == "held" and held["reason"].startswith("card_identity"), (case_name, held)
        assert _counts(env) == before, case_name
        report["held"] = True
        with monkeypatch.context() as m:
            m.setattr(adm, "verify_card_artifact_identity", lambda e, a: None)
            return real_admit(owner, entry, demands)

    def make_env(*a, **kw):
        captured["env"] = real_env(*a, **kw)
        return captured["env"]

    def tampered_distill(*a, **kw):
        payloads = real_distill(*a, **kw)
        assert len(payloads) == 1
        payload = payloads[0]
        spec = payload["strategy_spec"]
        art = spec["metadata"]["strategy_artifact"]
        mutate(spec, art)
        spec["metadata"]["strategy_artifact_checksum"] = strategy_artifact_checksum(art)
        payload["checksum"] = strategy_spec_payload_checksum(spec)
        return payloads

    report: dict[str, Any] = {}

    def probe(*, registrar, entry, demand, run_metadata):
        env = captured["env"]
        before = _counts(env)
        assert before == (1, 1, 1, 1), case_name
        counted = _CountingRegistrar(registrar)
        with pytest.raises(CardAdmissionError, match="card_identity"):
            real_register(registrar=counted, entry=entry, demand=demand, run_metadata=run_metadata)
        assert counted.calls == 0, case_name
        assert _counts(env) == before, case_name

        # Old entry point (identity check disabled) registers the gate-matched forged card via real registrar.
        with monkeypatch.context() as m:
            m.setattr(adm, "verify_card_artifact_identity", lambda e, a: None)
            legacy_reg = real_register(registrar=registrar, entry=entry, demand=demand, run_metadata=run_metadata)
        assert legacy_reg["status"] == "approved", case_name
        assert _counts(env) == (2, 2, 2, 2), case_name
        report["done"] = True
        report["legacy_reg"] = legacy_reg
        return legacy_reg

    monkeypatch.setattr(formal, "OwnerEnvironment", make_env)
    monkeypatch.setattr(formal, "_distill", tampered_distill)
    monkeypatch.setattr(formal, "register_card_pass", probe)
    monkeypatch.setattr(adm.CardSpecAdmissionOwner, "admit_unpatched", real_admit, raising=False)
    monkeypatch.setattr(adm.CardSpecAdmissionOwner, "admit", admit_as_before_the_hold)
    formal.test_stored_text_to_registered_candidate_end_to_end(tmp_path, monkeypatch)
    assert report["held"] and report["done"] and report["legacy_reg"]["status"] == "approved"


def test_forged_matrix_rejected_before_registrar_and_legit_registers_with_retry(tmp_path, monkeypatch):
    """Full forged matrix fails before registrar with zero side effects; legit card + retry succeed."""
    captured: dict[str, Any] = {}
    real_env = formal.OwnerEnvironment
    real_register = register_card_pass

    def make_env(*a, **kw):
        captured["env"] = real_env(*a, **kw)
        return captured["env"]

    report: dict[str, Any] = {}

    def probe(*, registrar, entry, demand, run_metadata):
        env = captured["env"]
        before = _counts(env)
        assert before == (1, 1, 1, 1)
        for mutate in SCENARIOS:
            forged = _tampered(entry, mutate)
            counted = _CountingRegistrar(registrar)
            with pytest.raises(CardAdmissionError, match="card_identity"):
                real_register(registrar=counted, entry=forged, demand=demand, run_metadata=run_metadata)
            assert counted.calls == 0, mutate.__name__
        assert _counts(env) == before
        first = real_register(registrar=registrar, entry=entry, demand=demand, run_metadata=run_metadata)
        retry = real_register(registrar=registrar, entry=entry, demand=demand, run_metadata=run_metadata)
        assert _counts(env) == (2, 2, 2, 2)
        report["done"] = True
        report["first"], report["retry"] = first, retry
        return first

    monkeypatch.setattr(formal, "OwnerEnvironment", make_env)
    monkeypatch.setattr(formal, "register_card_pass", probe)
    formal.test_stored_text_to_registered_candidate_end_to_end(tmp_path, monkeypatch)
    assert report["done"] and report["first"]["status"] == "approved"
    assert report["retry"]["status"] == "approved"


# The two hosted drafts read on 2026-12-31 share this legacy shape: an old pin, a full artifact symbol list and
# a binding of only {dataset_id, source_dataset_refs, binding}.
_HOSTED_LEGACY_DRAFTS = [
    ("reg-strategy-spec-collector:collector-news-rss:news-udn-9912724:93baeb882ddf-382faad49864",
     "gmd-2026-11-30-faf548338afb8462c2ed0b9ecb1c03dd22e7e59d"),
    ("reg-strategy-spec-collector:collector-paper-openalex:openalex-w3124049593:452a60a7ad06-30683ef67ed9",
     "gmd-2026-11-27-6801659829132c51a4dce9e2cd27d47ff3f73115"),
]


@pytest.mark.parametrize(("legacy_id", "old_pin"), _HOSTED_LEGACY_DRAFTS, ids=["news", "paper"])
def test_legacy_draft_is_held_unchanged_and_a_parent_revision_is_admitted(tmp_path, monkeypatch, legacy_id, old_pin):
    env = formal.OwnerEnvironment(tmp_path, monkeypatch)
    (tmp_path / "d").mkdir()
    (payload,) = formal._distill(tmp_path / "d", monkeypatch, predictions=True)
    payload["metadata"]["tenant_id"] = formal.TENANT
    spec = payload["strategy_spec"]
    meta = spec["metadata"]
    source_binding = copy.deepcopy(meta["backtest_dataset"])  # the Source-resolved binding of the recompile
    rule, source_ids = meta["factor_rule_v1"], spec["provenance"]["source_refs"]

    def compile_into(target: dict[str, Any], binding: dict[str, Any]) -> None:
        target_meta = target["metadata"]
        artifact = build_card_strategy_artifact(
            rule, strategy_id=target["strategy_id"], dataset_binding=binding, source_ids=source_ids)
        target_meta["strategy_artifact"] = artifact
        target_meta["strategy_artifact_checksum"] = strategy_artifact_checksum(artifact)
        target["data_dependencies"] = [{"ref": binding["dataset_id"], "kind": "dataset"}] + [
            d for d in target["data_dependencies"] if d["kind"] != "dataset"]

    compile_into(spec, {**source_binding, "dataset_id": old_pin, "source_dataset_refs": [old_pin]})
    meta["backtest_dataset"] = {"dataset_id": old_pin, "source_dataset_refs": [old_pin],
                                "binding": "governed_reference"}
    payload.update(registry_id=legacy_id, checksum=strategy_spec_payload_checksum(spec))

    headers = env.registry_headers(formal.TENANT)
    posted = env.registry_client.post("/api/registry/strategy-specs", json=payload, headers=headers)
    assert posted.status_code in (200, 201), posted.text

    def read(registry_id: str) -> dict[str, Any]:
        return env.registry_client.get(f"/api/registry/strategy-specs/{registry_id}", headers=headers).json()["entry"]

    demand = env.research.research_demand_store.open(formal.TENANT, {
        "persona_id": "persona-alpha", "mandate": "TW equity", "missing_datasets": [],
        "tried_families": [], "short_measure": "effective_bets", "pool_version": 0})
    registrar = formal.TemplateCandidateRegistrar(
        data_dir=env.data_dir, owner_call=env.owner_call,
        proposer_id="research-orchestrator", gate_id="automated-replication-gate",
        admission_store=env.research.alpha_replication_admission_store,
        queue_store=env.research.alpha_replication_queue)
    owner = adm.CardSpecAdmissionOwner(
        registrar=registrar, store=env.research.alpha_replication_admission_store, matcher=lambda e, d: True)

    legacy, before = read(legacy_id), _counts(env)
    for _ in range(2):
        assert owner.admit(legacy, [demand]) == {
            "status": "held", "reason": "card_identity_binding_symbols_missing", "registry_id": legacy_id}
    assert _counts(env) == before and read(legacy_id) == legacy

    # Recovery: the stored rule, the same compiler and an independent Source binding, registered as a child
    # revision through the Registry's existing StrategySpec route.
    revision = copy.deepcopy(payload)
    child = revision["strategy_spec"]
    compile_into(child, source_binding)
    child["metadata"]["backtest_dataset"] = source_binding
    revision.update(
        registry_id=f"{legacy_id}-rebind", version="1.0.1", base_checksum=legacy["checksum"],
        checksum=strategy_spec_payload_checksum(child),
        lineage={**payload["lineage"], "parent_registry_ids": [legacy_id]})
    first = env.registry_client.post("/api/registry/strategy-specs", json=revision, headers=headers)
    replay = env.registry_client.post("/api/registry/strategy-specs", json=revision, headers=headers)
    assert first.status_code in (200, 201) and replay.status_code == 200, (first.text, replay.text)
    assert replay.json()["entry"] == first.json()["entry"]
    assert _counts(env) == (before[0], before[1], before[2], before[3] + 1)

    outcome = owner.admit(read(f"{legacy_id}-rebind"), [demand])
    assert outcome["status"] == "admitted", outcome
    assert read(legacy_id) == legacy
