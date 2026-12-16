"""TEMPLATE-PASS-GOVERNANCE-WIRING-20261210: a passed template is registered by research-orchestrator-svc.

The registrar runs in the orchestrator, so compose and the dev principal issuer must give that container the
Governance address, ids and the two token files. A failed registration must not stop the search.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from scripts import issue_dev_paper_principals as issuer
from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
from services.research.candidate_registration import CandidateRegistrationError, TemplateCandidateRegistrar
from services.research.template_demand_search import TemplateDemandSearch, compile_template
from services.research.tests.test_candidate_registration import (
    DEFAULT_SCREENED_EVALUATION_TRIALS,
    OwnerEnvironment,
    _governed_passing_evaluation_for_artifact,
    _recorded_dataset,
    _template_entries,
    recorded_screen_contribution,  # noqa: F401  (autouse fixture)
)
from services.research.tests.test_persona_demand_routes_auth import TENANT

ROOT = Path(__file__).resolve().parents[3]
ORCHESTRATOR = "research-orchestrator-svc"
GOVERNANCE_VARIABLES = (
    "PANTHEON_GOVERNANCE_URL", "GOVERNANCE_API_URL", "GOVERNANCE_URL",
    "RESEARCH_GOVERNANCE_PROPOSER_ID", "AUTO_CONSUMER_PROPOSER_ID",
    "RESEARCH_GOVERNANCE_GATE_ID", "AUTO_CONSUMER_GATE_ID",
    "RESEARCH_GOVERNANCE_PROPOSER_TOKEN", "RESEARCH_GOVERNANCE_GATE_TOKEN", "RESEARCH_GOVERNANCE_SERVICE_TOKEN",
    "AUTO_CONSUMER_PROPOSER_TOKEN", "AUTO_CONSUMER_GATE_TOKEN",
)


def _clear_governance_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in GOVERNANCE_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name + "_FILE", raising=False)


def _registrar(tmp_path: Path, **kwargs: Any) -> TemplateCandidateRegistrar:
    return TemplateCandidateRegistrar(data_dir=tmp_path, owner_call=lambda **kw: {}, **kwargs)


_PASSED = {"status": "admitted", "gate": {"passed": True, "admission_status": "admitted"}}


def _register_with_minimal_artifact(registrar: TemplateCandidateRegistrar) -> None:
    registrar.register_passed_attempt(demand={}, template={}, artifact={}, receipt=dict(_PASSED))


def test_missing_wiring_raises_one_reason_naming_variables_without_values(tmp_path, monkeypatch):
    _clear_governance_env(monkeypatch)
    monkeypatch.setenv("RESEARCH_GOVERNANCE_GATE_TOKEN", "secret-gate-value")
    with pytest.raises(CandidateRegistrationError) as raised:
        _register_with_minimal_artifact(_registrar(tmp_path))
    reason = str(raised.value)
    assert reason == (
        "governance_wiring_missing:PANTHEON_GOVERNANCE_URL,RESEARCH_GOVERNANCE_PROPOSER_ID,"
        "RESEARCH_GOVERNANCE_GATE_ID,RESEARCH_GOVERNANCE_PROPOSER_TOKEN"
    )
    assert "secret-gate-value" not in reason


def test_no_default_governance_address_or_ids(tmp_path, monkeypatch):
    _clear_governance_env(monkeypatch)
    registrar = _registrar(tmp_path)
    assert registrar.governance_url == "" and registrar.proposer_id == "" and registrar.gate_id == ""
    assert "8006" not in Path(ROOT / "services/research/candidate_registration.py").read_text(encoding="utf-8")


def test_token_file_names_are_accepted_as_configured(tmp_path, monkeypatch):
    _clear_governance_env(monkeypatch)
    monkeypatch.setenv("PANTHEON_GOVERNANCE_URL", "http://governance:8082")
    monkeypatch.setenv("RESEARCH_GOVERNANCE_PROPOSER_ID", "p")
    monkeypatch.setenv("RESEARCH_GOVERNANCE_GATE_ID", "g")
    monkeypatch.setenv("RESEARCH_GOVERNANCE_PROPOSER_TOKEN_FILE", "/nonexistent/p")
    monkeypatch.setenv("RESEARCH_GOVERNANCE_GATE_TOKEN_FILE", "/nonexistent/g")
    _registrar(tmp_path).require_governance_wiring()


# --- a failed registration does not stop the search --------------------------------------------------------

class _StubResponse:
    def __init__(self, passed: bool) -> None:
        self.passed = passed
        self.admission_status = SimpleNamespace(value="admitted" if passed else "rejected")

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "admission_status": self.admission_status.value, "results": []}


class _World:
    """Three distinct-family templates: KMID passes the (recorded) gate; ROC5 and STD5 fail the gate."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.env = OwnerEnvironment(tmp_path, monkeypatch)
        self.dataset = _recorded_dataset()
        self.views = _template_entries("qlib_alpha158:KMID", "qlib_alpha158:ROC5", "qlib_alpha158:STD5")
        self.kmid = next(v for v in self.views if v["entry"]["metadata"]["alpha_template"]["template_id"] == "qlib_alpha158:KMID")
        self.template = self.kmid["entry"]["metadata"]["alpha_template"]
        self.demand = self.env.research.research_demand_store.open(TENANT, {
            "persona_id": "persona-alpha", "mandate": "TW equity", "missing_datasets": [], "tried_families": [],
            "short_measure": "effective_bets", "pool_version": 0})
        self.artifact = compile_template(self.template, universe=["2330"], demand=self.demand,
                                         source_ref="registry:" + self.kmid["entry"]["registry_id"], dataset=self.dataset)
        self.passing_eval = _governed_passing_evaluation_for_artifact(self.artifact, self.dataset)
        self.bt_store = SharedBacktestRunStore(self.env.data_dir / "backtest_runs.json")
        self.raw_gate = SharedReplicationGate(trial_counter_path=tmp_path / "trials.json", backtest_run_store=self.bt_store)
        self.evaluated: list[str] = []
        self.events: list[tuple[str, str]] = []
        self.fail_registration_reason: str | None = "governance_unreachable_run_1"
        world = self

        class Gate:
            backtest_run_store = world.bt_store

            def get_family_trial_count(self, family): return world.raw_gate.get_family_trial_count(family)
            def get_family_total_trial_count(self, family): return world.raw_gate.get_family_total_trial_count(family)
            def record_family_trial(self, family): return world.raw_gate.record_family_trial(family)

            def evaluate_candidate(self, request):
                world.evaluated.append(request.candidate_id)
                world.events.append(("evaluate", request.candidate_id))
                if request.candidate_id != world.artifact["artifact_id"]:
                    return _StubResponse(False)
                world.bt_store.record(world.passing_eval)
                request.backtest_evaluation = copy.deepcopy(world.passing_eval)
                return world.raw_gate.evaluate_candidate(request)

        def owner_call(**kwargs: Any) -> Any:
            if kwargs.get("service") == "governance":
                world.events.append(("governance", str(kwargs.get("step") or "")))
                if world.fail_registration_reason:
                    raise RuntimeError(world.fail_registration_reason)
            return world.env.owner_call(**kwargs)

        self.registrar = TemplateCandidateRegistrar(
            data_dir=self.env.data_dir, owner_call=owner_call,
            admission_store=self.env.research.alpha_replication_admission_store,
            queue_store=self.env.research.alpha_replication_queue, backtest_run_store=self.bt_store)
        self.search = TemplateDemandSearch(
            store=self.env.research.research_demand_store, gate=Gate(),
            context_loader=lambda _d: {"dataset": self.dataset, "universe": ["2330"], "templates": self.views},
            lock_path=self.env.data_dir / "template_search.lock", registrar=self.registrar,
            family_budget=1, run_budget=2)

    def attempts(self, demand: dict[str, Any]) -> dict[str, Any]:
        return demand["discovery"]["template_search"]["attempts"]


def test_failed_registration_keeps_attempt_admitted_and_search_continues_then_retry_succeeds(tmp_path, monkeypatch):
    w = _World(tmp_path, monkeypatch)
    aid = w.artifact["artifact_id"]
    family = f"template:{w.template['origin']['library']}:{w.template['family']}"

    first = w.search.run(w.demand)
    search = first["discovery"]["template_search"]
    assert search["reason"] == "run_budget_exhausted", search["reason"]
    receipt = search["attempts"][aid]
    assert receipt["status"] == "admitted" and "registration" not in receipt
    assert "governance_unreachable_run_1" in receipt["registration_error"]
    # the same run went on to the second template (ROC5) with its remaining budget
    assert search["templates_attempted"] == 2 and len(search["attempts"]) == 2
    assert w.evaluated.count(aid) == 1
    assert w.raw_gate.get_family_total_trial_count(family) == DEFAULT_SCREENED_EVALUATION_TRIALS

    # next run: the retry happens FIRST, fails again with a new error, the error is updated,
    # and the search still continues to evaluate the third template (STD5) without re-running KMID's gate.
    w.events.clear()
    w.fail_registration_reason = "governance_unreachable_run_2"
    second = w.search.run(w.demand)
    retried = w.attempts(second)[aid]
    assert retried["status"] == "admitted" and "registration" not in retried
    assert "governance_unreachable_run_2" in retried["registration_error"]
    assert "governance_unreachable_run_1" not in retried["registration_error"]
    assert second["discovery"]["template_search"]["reason"] == "search_completed"
    assert len(w.attempts(second)) == 3  # STD5 evaluated after failed retry
    assert w.events[0][0] == "governance"  # retry ran before evaluating STD5
    assert any(ev[0] == "evaluate" and ev[1] != aid for ev in w.events[1:])
    assert w.evaluated.count(aid) == 1  # the gate is not run again for KMID, no extra trial spent
    assert w.raw_gate.get_family_total_trial_count(family) == DEFAULT_SCREENED_EVALUATION_TRIALS
    evaluated_before_third = len(w.evaluated)

    # later retry succeeds: registration recorded, error cleared, still no gate run or trial
    w.fail_registration_reason = None
    third = w.search.run(w.demand)
    done = w.attempts(third)[aid]
    assert done["registration"]["status"] == "approved" and done["registry_id"] == aid
    assert "registration_error" not in done
    assert len(w.evaluated) == evaluated_before_third
    assert w.evaluated.count(aid) == 1
    assert w.raw_gate.get_family_total_trial_count(family) == DEFAULT_SCREENED_EVALUATION_TRIALS
    entry = w.env.registry_client.get(f"/api/registry/strategy-artifacts/{aid}", headers=w.env.registry_headers(TENANT))
    assert entry.json()["entry"]["artifact_state"] == "approved"


# --- the deployed orchestrator environment against the real Governance and Registry --------------------------

def _compose_environment(issued: dict[str, str], principals: Path) -> dict[str, str]:
    """The research-orchestrator-svc environment as compose derives it (defaults only; ids from the issuer)."""
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    raw = compose["services"][ORCHESTRATOR]["environment"]
    pattern = re.compile(r"^\$\{([A-Z0-9_]+):-([^${}]*)\}$")
    env: dict[str, str] = {}
    for key, value in raw.items():
        value = "" if value is None else str(value)
        match = pattern.match(value)
        if match:
            name, default = match.groups()
            value = issued.get(name) or default
        if "${" in value:
            continue
        if value.startswith("/run/pantheon-principals/"):
            value = str(principals / ORCHESTRATOR / value.rsplit("/", 1)[-1])
        env[key] = value
    return env


@pytest.fixture
def governance_world(tmp_path, monkeypatch):
    from services.research import template_demand_search as search
    from services.research.tests.test_card_admission_production_integration import World

    dataset = _recorded_dataset()
    # The card worker's World overrides the limit with 1024 MiB. The orchestrator
    # needs OwnerEnvironment's 2 GiB fallback even on the first cold search.
    limit_reader = search.container_memory_limit_bytes
    world = World(tmp_path, monkeypatch, dataset=dataset)
    monkeypatch.setattr(search, "container_memory_limit_bytes", limit_reader)
    return world, dataset


def test_orchestrator_compose_environment_registers_a_passed_template_through_real_owners(
    tmp_path, monkeypatch, governance_world,
):
    world, dataset = governance_world
    env = _compose_environment(world.issued, tmp_path / "principals")

    # Files only: no governance token value is in the compose environment of the orchestrator.
    for name in ("RESEARCH_GOVERNANCE_PROPOSER_TOKEN", "RESEARCH_GOVERNANCE_GATE_TOKEN"):
        assert name not in env and env[name + "_FILE"].endswith(f"/{ORCHESTRATOR}/{name}")
        assert Path(env[name + "_FILE"]).is_file()
    assert env["PANTHEON_GOVERNANCE_URL"] == "http://governance:8082"
    assert env["RESEARCH_GOVERNANCE_PROPOSER_ID"] == issuer.CARD_PROPOSER_SUBJECT
    assert env["RESEARCH_GOVERNANCE_GATE_ID"] == issuer.PAPER_SUBJECT != env["RESEARCH_GOVERNANCE_PROPOSER_ID"]

    _clear_governance_env(monkeypatch)
    for name in ("RESEARCH_REGISTRY_SERVICE_TOKEN",):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    world.transport.apps.update({"governance": world.governance, "registry": world.owners.registry_client})

    # Hosted-proof contract: authenticated GET of a non-existent approval id returns 404 (not 401/403).
    for token_file_var in ("RESEARCH_GOVERNANCE_PROPOSER_TOKEN_FILE", "RESEARCH_GOVERNANCE_GATE_TOKEN_FILE"):
        token = Path(env[token_file_var]).read_text(encoding="utf-8").strip()
        probe = world.governance.get("/api/governance/approvals/does-not-exist-0",
                                     headers={"Authorization": f"Bearer {token}"})
        assert probe.status_code == 404, (token_file_var, probe.status_code, probe.text)

    views = _template_entries("qlib_alpha158:KMID")
    template = views[0]["entry"]["metadata"]["alpha_template"]
    demand = world.open_demand()
    artifact = compile_template(template, universe=["2330"], demand=demand,
                                source_ref="registry:" + views[0]["entry"]["registry_id"], dataset=dataset)
    passing_eval = _governed_passing_evaluation_for_artifact(artifact, dataset)
    bt_store = SharedBacktestRunStore(world.owners.data_dir / "backtest_runs.json")
    raw_gate = SharedReplicationGate(trial_counter_path=tmp_path / "trials.json", backtest_run_store=bt_store)

    class Gate:
        backtest_run_store = bt_store

        def get_family_trial_count(self, family): return raw_gate.get_family_trial_count(family)
        def get_family_total_trial_count(self, family): return raw_gate.get_family_total_trial_count(family)
        def record_family_trial(self, family): return raw_gate.record_family_trial(family)

        def evaluate_candidate(self, request):
            bt_store.record(passing_eval)
            request.backtest_evaluation = copy.deepcopy(passing_eval)
            return raw_gate.evaluate_candidate(request)

    # Use the orchestrator's real production caller (_retrain_call) reading the mounted token files.
    registrar = TemplateCandidateRegistrar(
        data_dir=world.owners.data_dir, owner_call=world.owners.research._retrain_call,
        admission_store=world.owners.research.alpha_replication_admission_store,
        queue_store=world.owners.research.alpha_replication_queue, backtest_run_store=bt_store)
    search = TemplateDemandSearch(
        store=world.owners.research.research_demand_store, gate=Gate(),
        context_loader=lambda _d: {"dataset": dataset, "universe": ["2330"], "templates": views},
        lock_path=world.owners.data_dir / "template_search.lock", registrar=registrar, run_budget=1)
    updated = search.run(demand)
    receipt = updated["discovery"]["template_search"]["attempts"][artifact["artifact_id"]]
    assert "registration_error" not in receipt, receipt.get("registration_error")
    assert receipt["registration"]["status"] == "approved"

    registry_id = artifact["artifact_id"]
    got = world.owners.registry_client.get(f"/api/registry/strategy-artifacts/{registry_id}",
                                           headers=world.owners.registry_headers(TENANT)).json()["entry"]
    assert got["artifact_state"] == "approved"
    decision = world.store.get(got["approval_decision_id"]).to_dict()
    assert decision["decision"] == "approved"
    # Separation of duties: proposed by the research proposer, decided by the different paper gate principal.
    assert decision["owner_user_id"] == issuer.CARD_PROPOSER_SUBJECT != issuer.PAPER_SUBJECT


def test_governance_refuses_proposal_decided_by_its_own_proposer(tmp_path, monkeypatch, governance_world):
    """Governance still refuses a proposal reviewed or decided by its own proposer principal."""
    world, dataset = governance_world
    env = _compose_environment(world.issued, tmp_path / "principals")
    _clear_governance_env(monkeypatch)
    for name in ("RESEARCH_REGISTRY_SERVICE_TOKEN",):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    # Misconfigure the gate to reuse the proposer's own identity and token file.
    monkeypatch.setenv("RESEARCH_GOVERNANCE_GATE_ID", env["RESEARCH_GOVERNANCE_PROPOSER_ID"])
    monkeypatch.setenv("RESEARCH_GOVERNANCE_GATE_TOKEN_FILE", env["RESEARCH_GOVERNANCE_PROPOSER_TOKEN_FILE"])
    world.transport.apps.update({"governance": world.governance, "registry": world.owners.registry_client})

    views = _template_entries("qlib_alpha158:KMID")
    template = views[0]["entry"]["metadata"]["alpha_template"]
    demand = world.open_demand()
    artifact = compile_template(template, universe=["2330"], demand=demand,
                                source_ref="registry:" + views[0]["entry"]["registry_id"], dataset=dataset)
    passing_eval = _governed_passing_evaluation_for_artifact(artifact, dataset)
    bt_store = SharedBacktestRunStore(world.owners.data_dir / "backtest_runs.json")
    raw_gate = SharedReplicationGate(trial_counter_path=tmp_path / "trials.json", backtest_run_store=bt_store)

    class Gate:
        backtest_run_store = bt_store

        def get_family_trial_count(self, family): return raw_gate.get_family_trial_count(family)
        def get_family_total_trial_count(self, family): return raw_gate.get_family_total_trial_count(family)
        def record_family_trial(self, family): return raw_gate.record_family_trial(family)

        def evaluate_candidate(self, request):
            bt_store.record(passing_eval)
            request.backtest_evaluation = copy.deepcopy(passing_eval)
            return raw_gate.evaluate_candidate(request)

    registrar = TemplateCandidateRegistrar(
        data_dir=world.owners.data_dir, owner_call=world.owners.research._retrain_call,
        admission_store=world.owners.research.alpha_replication_admission_store,
        queue_store=world.owners.research.alpha_replication_queue, backtest_run_store=bt_store)
    search = TemplateDemandSearch(
        store=world.owners.research.research_demand_store, gate=Gate(),
        context_loader=lambda _d: {"dataset": dataset, "universe": ["2330"], "templates": views},
        lock_path=world.owners.data_dir / "template_search.lock", registrar=registrar, run_budget=1)
    updated = search.run(demand)
    receipt = updated["discovery"]["template_search"]["attempts"][artifact["artifact_id"]]
    # Proposal succeeded, self-review/decide was refused with HTTP 403, and Registry stays candidate.
    assert "403" in receipt.get("registration_error", ""), receipt
    assert "registration" not in receipt
    got = world.owners.registry_client.get(f"/api/registry/strategy-artifacts/{artifact['artifact_id']}",
                                           headers=world.owners.registry_headers(TENANT)).json()["entry"]
    assert got["artifact_state"] == "candidate"

    # Even once the real paper gate moves the proposal to under_review, the proposer still cannot decide it.
    (decision_id,) = list(world.store.rows)
    proposed = world.store.get(decision_id).to_dict()
    proposer_token = Path(env["RESEARCH_GOVERNANCE_PROPOSER_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
    gate_token = Path(env["RESEARCH_GOVERNANCE_GATE_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
    gate_review = world.governance.post(
        f"/api/governance/approvals/{decision_id}/review",
        headers={"Authorization": f"Bearer {gate_token}", "Idempotency-Key": f"gate-review:{decision_id}"},
        json={"actor_role": "automated_gate", "actor_id": issuer.PAPER_SUBJECT, "expected_version": proposed["version"]},
    )
    assert gate_review.status_code == 200, gate_review.text
    self_decide = world.governance.post(
        f"/api/governance/approvals/{decision_id}/decide",
        headers={"Authorization": f"Bearer {proposer_token}", "Idempotency-Key": f"self-decide:{decision_id}"},
        json={
            "actor_role": "automated_gate",
            "actor_id": issuer.CARD_PROPOSER_SUBJECT,
            "expected_version": gate_review.json()["version"],
            "outcome": "approved",
            "candidate_digest": proposed["candidate_digest"],
            "expires_at": proposed["expires_at"],
            "rationale": "proposer must never decide its own proposal",
            "evidence_refs": [{"ref_type": "registry_entry", "ref_id": artifact["artifact_id"]}],
        },
    )
    assert self_decide.status_code == 403, self_decide.text
    assert world.store.get(decision_id).to_dict()["decision_state"] == "under_review"
