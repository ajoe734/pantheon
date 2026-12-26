"""Two consecutive daily cycles through the real persona schedule entry.

Real: PersonaCycleController.consume_run, CycleOwners.risk, PoolAutonomyCycle,
HttpPoolCyclePorts, PersonaStrategyPoolStore (policy + recorded-TWSE admission
replay) and ResearchDemandStore. Faked: only the owner HTTP transport, which
dispatches to those real owners, plus the OpenClaw turn.
"""
from __future__ import annotations

import copy
import importlib
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.foundation.reliable_delivery import AtomicJsonRecordStore
from services.persona.persona_cycle_controller import CycleOwners, PersonaCycleController, read_packets
from services.persona.pool_autonomy_cycle import HttpPoolCyclePorts, PoolAutonomyCycle, governed_dataset_loader
from services.research.research_demand import ResearchDemandStore
from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset

TENANT, PID = "tenant-a", "persona-pool-cycle"
JOINED = "2026-10-05T00:00:00+00:00"


class FakeConsultationOwner:
    """The consultation owner's HTTP boundary (fixture). Opening records the request exactly as the real
    client posts it; the *provider* answers (transcripts, memo, publication) are driven by the test."""

    def __init__(self):
        self.requests, self.memos, self.transcripts, self.opened_by = {}, {}, [], []

    def factory(self, tenant_id=None, service_actor=None, **_):
        owner = self
        class Client:
            def list_requests(self, *, target_type=None, target_id=None, status=None, tenant_id=None):
                return [dict(r) for r in owner.requests.values()
                        if (not target_type or r["target_type"] == target_type) and (not target_id or r["target_id"] == target_id)]
            def get_request(self, request_id, *, tenant_id=None):
                return dict(owner.requests[request_id]) if request_id in owner.requests else None
            def list_memos(self, *, request_id=None, status=None):
                return [dict(m) for m in owner.memos.values()
                        if (not request_id or m["request_id"] == request_id) and (not status or m["status"] == status)]
            def get_memo(self, memo_id):
                return dict(owner.memos[memo_id]) if memo_id in owner.memos else None
            def list_transcripts(self):
                return [dict(t) for t in owner.transcripts]
            def open_persona_panel(self, requirement, *, persona_id, trace_id, task=None, evidence_refs=None,
                                   request_id=None, tenant_id=None):
                assert requirement.initiator_persona_id == persona_id and service_actor == f"persona:{persona_id}"
                assert request_id not in owner.requests, "duplicate consultation opened"
                owner.opened_by.append(service_actor)
                owner.requests[request_id] = {
                    "request_id": request_id, "tenant_id": tenant_id, "status": "submitted", "from_persona_id": persona_id,
                    "target_type": requirement.decision_type, "target_id": requirement.decision_id,
                    "metadata": {"panel": requirement.to_panel_metadata()}, "trace_id": trace_id}
                return {"request_id": request_id}
        return Client()

    def publish(self, recommendations):
        """Providers answered: one contribution per panel participant, then the memo is published."""
        (request,) = self.requests.values()
        self.transcripts.append({"request_id": request["request_id"], "events": [
            {"actor": {"actor_type": "persona", "actor_id": p["persona_id"]}, "event_type": "persona_contribution",
             "content": {"recommendation": recommendations[p["persona_id"]]}, "evidence_refs": ["review:" + p["persona_id"]]}
            for p in request["metadata"]["panel"]["participants"] if p["persona_id"] in recommendations]})
        request["status"] = "published"
        risk = recommendations.get("persona-risk-officer")
        self.memos["memo-" + request["request_id"]] = {
            "memo_id": "memo-" + request["request_id"], "request_id": request["request_id"], "status": "published",
            "target_type": request["target_type"], "target_id": request["target_id"],
            "recommendation": "approve" if risk == "approve" else "reject"}


class StubOwners(CycleOwners):
    """Real risk owner; Observe reads the real pool store with owner-supplied books."""

    def __init__(self, pool, books, observations):
        super().__init__(None, pool)
        self.books, self.observations = books, observations

    def observe(self, persona, *, since=None):
        pool = self.pool_store.current(PID, TENANT)
        # Like telemetry's member_virtual_books: only bound (admitted, live) members have a book.
        live = {m["artifact_ref"] for m in pool["members"] if m["stage"] != "removed"}
        books = {ref: b for ref, b in self.books.items() if ref in live}
        return {"pool": pool, "pool_health": self.pool_store.health(PID, TENANT, books, self.observations),
                "books": books, "observations": self.observations, "unavailable": [],
                "telemetry_refs": [], "incident_refs": [], "human_feedback_refs": [], "harness_version": 1}


def _two_days(tmp_path, monkeypatch, *, registry, dataset, spec_id="spec-reviewed-001", replay_books=False,
              answers="approve", final_day=True):
    """Daily cycles through the real schedule entry; ``registry`` holds 'current' and 'candidate'.

    Day 1 opens the demand, day 2 opens the risk consultation (no admission), the providers then answer
    (``answers``: 'approve', 'oppose' or None = unanswered) and day 3 acts on the published memo.
    """
    from datetime import date
    monkeypatch.syspath_prepend(str(importlib.import_module("pathlib").Path(__file__).parents[2] / "control-plane" / "persona"))
    from services.control_plane.persona.persona_strategy_pool import (
        AppendPoolVersionRequest, PersonaStrategyPoolStore, PoolMember)

    current = registry["current"]
    artifact = registry["candidate"]["metadata"]["strategy_artifact"]
    def read_decision(tenant, pid, did, consult_id, candidate):
        from services.persona.pool_publish_port import operator_decision_from_record
        record = transport("GET", "evolution", "/api/evolution/proposals/" + did, tenant)
        return operator_decision_from_record(record, decision_id=did, tenant_id=tenant, persona_id=pid,
                                             consultation_decision_id=consult_id, candidate=candidate)

    pool = PersonaStrategyPoolStore(AtomicJsonRecordStore(tmp_path / "pools.json"),
        operator_decision_reader=read_decision,
        registry_reader=lambda rid, tenant: registry[rid], owner_lister=lambda pid, tenant: [],
        # POOL-ADMISSION-GOVERNED-UNIVERSE-20261125: paper admission reads the governed boundary (MarketBoundary row shape)
        market_boundary_provider=lambda: __import__("types").SimpleNamespace(
            snapshot_id="gmd-2026-11-24-0123456789abcdef", as_of="2026-11-25T00:00:00+00:00",
            symbols=("2330.TW", "2883.TW", "0050.TW")))
    pool.append(PID, TENANT, AppendPoolVersionRequest(expected_version=0, change_reason="seed", members=[PoolMember(
        artifact_ref="current", checksum=current["checksum"], stage="active", risk_weight=.7,
        baseline_ref=current["approval_decision_id"], joined_at=JOINED if replay_books else "2026-01-01T00:00:00+00:00")]), actor_id="fixture")
    dates = [(date(2026, 9, 1) + timedelta(days=i)).isoformat() for i in range(30)]
    books = {ref: {"checksum": e["checksum"], "source_ref": "test:virtual-book-owner", "since_inception": True,
                   "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional", "dates": dates,
                   "returns": ([.002, -.0005] if ref == "candidate" else [.0002, -.0004]) * 15} for ref, e in registry.items()}
    if replay_books:  # owner-supplied books are the real replay of each artifact on the recorded prices
        from services.control_plane.persona.pool_policy import load_policy
        from services.persona.pool_autonomy_cycle import candidate_virtual_book
        books = {ref: candidate_virtual_book(dataset=dataset, artifact=e["metadata"]["strategy_artifact"],
                                             checksum=e["checksum"], policy=load_policy()) for ref, e in registry.items()}
        # The current member joined 2026-10-05: its own telemetry book covers only the days since joining.
        cur = books["current"]
        keep = [i for i, d in enumerate(cur["dates"]) if d >= JOINED[:10]]
        books["current"] = {**cur, "dates": [cur["dates"][i] for i in keep], "returns": [cur["returns"][i] for i in keep]}
        dates = books["current"]["dates"]
    observations = [{"date": d, "source_ref": "test:risk-owner", "gross_notional": 20, "gross_limit": 100,
                     "drawdown": .01, "drawdown_limit": .1} for d in dates[-20:]]

    clock = [datetime.now(timezone.utc) - timedelta(days=1)]
    demands = ResearchDemandStore(tmp_path / "demands.json", now=lambda: clock[0])
    memory, supply, http, proposals = [], [], [], []

    def transport(method, service, path, tenant, body=None):
        http.append((method, service, path))
        assert tenant == TENANT
        if service == "research" and path.endswith("/persona-demands"):
            return demands.open(tenant, body)
        if service == "research" and path.endswith("/persona-demands/reconcile"):
            return {"demands": demands.reconcile(tenant, body["persona_id"], body["members"])}
        if service == "research" and "alpha-replication" in path:
            return list(supply)
        if service == "registry" and path.endswith("/entries") and "/strategies/" in path:
            return [{"entry": e, "deployment_stage": None} for e in registry.values()
                    if e["metadata"]["strategy_artifact"]["strategy_id"] == path.split("/")[4]]
        if service == "registry":
            return {"entry": registry[path.rsplit("/", 1)[1]]}
        if service == "evolution" and method == "POST" and path == "/api/evolution/proposals":
            if any(b["decision_id"] == body["decision_id"] for b in proposals):
                raise type("HTTPError", (Exception,), {"code": 409})()
            monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "control-plane" / "governance"))
            from evolution_decision import EvolutionDecision
            decision = EvolutionDecision.from_dict({**body, "decision_state": "proposed", "risk_level": "low",
                                                    "created_at": clock[0].isoformat()})
            decision.apply_paper_operator_policy(actor_tenant_id=tenant)
            assert decision.validate() == []
            proposals.append(decision.to_dict())
            return proposals[-1]
        if service == "evolution" and method == "GET" and path.startswith("/api/evolution/proposals/"):
            decision_id = path.rsplit("/", 1)[1]
            for b in proposals:
                if b["decision_id"] == decision_id:
                    return b
            raise type("HTTPError", (Exception,), {"code": 404})()
        if service == "memory" and method == "POST":
            memory.append(body)
            return {"created": True}
        if service == "memory":
            return {"entries": [{"content": {"tags": m["tags"]}} for m in memory]}
        raise AssertionError((method, service, path))

    # Real scheduled construction: in-process persona owner plus the governed dataset loader reading the
    # configured authority paths. Only the authority snapshot reader serves the governed dataset.
    monkeypatch.syspath_prepend(str(importlib.import_module("pathlib").Path(__file__).parents[2] / "training-session"))
    authority = importlib.import_module("evaluation_authority")
    monkeypatch.setattr(authority, "load_evaluation_authority", lambda *a, **k: SimpleNamespace(vectorbt_dataset=dataset))
    env = {"PERSONA_POOL_CANONICAL_DATASET_PATH": "/governed/dataset.json",
           "PERSONA_POOL_THRESHOLD_POLICY_PATH": "/governed/policy.json"}
    consult = FakeConsultationOwner()
    import services.consultation.client as consultation_client
    monkeypatch.setattr(consultation_client, "ConsultationServiceClient", consult.factory)  # owner HTTP boundary only
    ports = HttpPoolCyclePorts(transport, pool_store=pool, dataset_loader=governed_dataset_loader(env), env=env)
    controller = PersonaCycleController(None, StubOwners(pool, books, observations), store_path=tmp_path / "packets.jsonl",
        turn_runner=lambda *a: SimpleNamespace(status="error", persona_id=PID, decision="", to_dict=lambda: {}),
        pool_cycle=PoolAutonomyCycle(ports))
    persona = {"persona_id": PID, "tenant_id": TENANT, "lifecycle_state": "paper_owner", "name": "Pool", "mandate": "Taiwan momentum",
               "required_data_sources": ["tw-margin-balance"]}

    def day(number):
        return controller.consume_run(persona, "job-1", {"runId": f"run-{number}", "runAtMs": 1794477600000 + number * 86400000,
                                                          "jobId": "job-1", "status": "ok"})

    cycle1 = day(1)["pool_autonomy"]
    assert cycle1["status"] == "completed" and cycle1["decide"]["kind"] == "open_demand"
    open_rows = demands.list(TENANT, PID, "open")
    assert len(open_rows) == 1 and open_rows[0]["short_measure"] == "gross_utilisation"
    assert open_rows[0]["mandate"] == "Taiwan momentum" and open_rows[0]["missing_datasets"] == ["tw-margin-balance"]
    tried = current["metadata"]["strategy_artifact"]["strategy_id"].lower()
    assert open_rows[0]["tried_families"] == [tried]
    assert cycle1["act"]["receipts"][0]["demand_id"] == open_rows[0]["demand_id"]

    # Research completes a reviewed-spec admission (real research-owner response shape, a StrategySpec identity);
    # the persona resolves it to the approved execution bundle and the next day decides on it.
    from services.research.tests.test_research_orchestrator_http_service import _load_service_module
    admission = {"tenant_id": TENANT, "strategy_spec_id": spec_id, "strategy_id": artifact["strategy_id"],
                 "spec_version": "1.0.0", "checksum": "sha256:" + "a" * 64, "status": "admitted"}
    supply.append(_load_service_module()._build_alpha_replication_entry(admission, {**admission, "status": "completed"}))
    clock[0] = datetime.now(timezone.utc) - timedelta(seconds=5)
    cycle2 = day(2)["pool_autonomy"]
    assert cycle2["decide"]["kind"] == "admit_trial", (cycle2["decide"], cycle2["orient"])
    assert cycle2["decide"]["candidate_ref"] == "candidate"  # resolved to the approved execution bundle, not the spec id
    # Day 2 only opens the risk consultation (as persona:<id>); nothing is admitted and nothing is learned as refused.
    opened = cycle2["act"]["receipts"][0]
    assert opened["route"] == "consultation:trial_admission" and opened["status"] == "consultation_opened", opened
    assert consult.opened_by == ["persona:" + PID] and len(consult.requests) == 1
    assert not any(m["artifact_ref"] == "candidate" for m in pool.current(PID, TENANT)["members"])
    assert cycle2["learn"]["memory_entries"] == ["admission_pending"] and cycle2["learn"]["tried_families"] == []
    assert not any(t.startswith("tried_family") for m in memory for t in m["tags"] if "admission_pending" in m["tags"])
    assert [d["status"] for d in demands.list(TENANT, PID)] == ["open"] and len(demands.list(TENANT, PID)) == 1
    if not final_day:
        return SimpleNamespace(cycle2=cycle2, pool=pool, memory=memory, artifact=artifact, consult=consult, day=day,
                               proposals=proposals, demands=demands, http=http)
    # Day 3 while the consultation is still unanswered: pending again, no second consultation, no admission.
    pending = day(3)["pool_autonomy"]
    assert pending["act"]["receipts"][0]["status"] == "consultation_pending" and len(consult.requests) == 1
    assert pending["learn"]["memory_entries"] == ["admission_pending"]
    if answers is not None:
        persona_ids = [p["persona_id"] for p in next(iter(consult.requests.values()))["metadata"]["panel"]["participants"]]
        consult.publish({pid_: ("approve" if answers == "approve" or pid_ != "persona-risk-officer" else "reject")
                         for pid_ in persona_ids})
    cycle2 = day(4)["pool_autonomy"]
    assert len(read_packets(controller.path)) == 4
    assert all(p["pool_autonomy"]["act"]["paper_only"] and not p["act"]["live_capital_side_effects"]
               for p in read_packets(controller.path).values())
    assert not any(service in ("capital", "provisioning") for _, service, _ in http)
    return SimpleNamespace(cycle2=cycle2, pool=pool, memory=memory, artifact=artifact, consult=consult, day=day,
                           proposals=proposals, demands=demands, http=http)


def _spec_linked(entry, spec_id="spec-reviewed-001"):
    return {**entry, "lineage": {**entry["lineage"], "source_strategy_spec_id": spec_id}}


FIXTURE = Path(__file__).with_name("fixtures") / "persona_cycle_twse_daily_recorded.json"


def twse_recorded_dataset(symbols=("2330", "2883")):
    """Recorded TWSE MI_INDEX daily bars (2024-11-11..2026-11-12, 487 trading days) for ``symbols``."""
    payload = json.loads(FIXTURE.read_text())
    number = lambda value: float(value.replace(",", ""))
    records = [{"instrument": sym + ".TWSE", "date": day["date"], "open": number(r[0]), "high": number(r[1]),
                "low": number(r[2]), "close": number(r[3]), "volume": number(r[4])}
               for day in payload["days"]
               if all(sym in day["rows"] and "--" not in day["rows"][sym][:4] for sym in symbols)
               for sym, r in day["rows"].items() if sym in symbols]
    return {"dataset_id": "recorded:twse:mi_index:20241111-20261112", "strategy_id": "pool-admission",
            "data_frequency": "daily", "source_dataset_refs": [d["source_url"] for d in payload["days"]], "records": records}


def twse_admittable_registry():
    """Registry responses (owner fixtures) for the recorded-TWSE candidate that passes the real admission policy.

    Returns ``(registry, dataset, new_artifact, checksum)``; asserts the candidate is not passed off as gate-approved.
    """
    from services.registry.strategy_artifact import strategy_artifact_checksum
    from services.research.replication.gate import ReplicationGate
    from services.research.replication.test_gate import TestReplicationGate
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        build_canonical_tw_strategy_artifact, run_replication_backtest_protocol)

    dataset = twse_recorded_dataset()  # 2330 + 2883
    entries, one, _ = entries_and_members()
    shell = entries[one["artifact_ref"]]  # genuine registry response shell (gate-proof fields etc.)
    symbols = ["2330.TW", "2883.TW"]
    # Re-selected on the recorded prices under the daily next-open fill convention (the earlier lb10/0.01
    # incumbent was selected under close fills): the candidate improves the combined OOS Sharpe and clears
    # the persona trial threshold with the unmodified admission policy.
    base = build_canonical_tw_strategy_artifact(strategy_id="strat-tw-2330-2883-lb5", symbols=symbols, lookback_bars=5,
                                                momentum_threshold=0.0)
    new = build_canonical_tw_strategy_artifact(strategy_id="strat-tw-2883-lb20", symbols=["2883.TW"], lookback_bars=20,
                                               momentum_threshold=0.01, source_strategy_spec_id="spec-reviewed-001")
    checksum = strategy_artifact_checksum(new)

    def owner_entry(name, artifact):
        """Owner HTTP fixture (recorded-data scope): a registry response whose gate proof is the owner's to give.

        Identity, checksum, run id and OOS metrics are the artifact's own computed values and its real backtest on
        the recorded prices; the persisted proof/binding is rewritten coherently around them (explicitly a fixture:
        the real ReplicationGate refuses this artifact, asserted below). The local baseline validator is untouched.
        """
        evaluation = run_replication_backtest_protocol(strategy_artifact=artifact, dataset=dataset, run_id="bt-" + name)
        oos = evaluation["out_of_sample"]
        run_id, cs = "bt-" + name, strategy_artifact_checksum(artifact)
        summary = {**shell["evaluation_summary"], "backtest_run_id": run_id,
                   "out_of_sample_sharpe_ratio": oos["sharpe_ratio"], "max_drawdown": oos["max_drawdown"]}
        proof = copy.deepcopy(shell["replication_proof"])
        proof["backtest_run_id"], proof["evaluation_summary"] = run_id, copy.deepcopy(summary)
        for result in proof["replication_results"]:
            if result.get("criterion_id") == "real_backtest_validation":
                result["details"].update({"backtest_run_id": run_id, "out_of_sample_sharpe_ratio": oos["sharpe_ratio"],
                                          "out_of_sample_max_drawdown": oos["max_drawdown"]})
        proof["owner_verified_binding"].update({"backtest_run_id": run_id, "artifact_checksum": cs,
            "out_of_sample_sharpe_ratio": oos["sharpe_ratio"], "out_of_sample_max_drawdown": oos["max_drawdown"]})
        return _spec_linked({**copy.deepcopy(shell), "registry_id": name, "checksum": cs,
            "approval_decision_id": "dec-fixture-" + name, "producer_run_id": run_id, "artifact_type": "execution_bundle",
            "evaluation_summary": summary, "replication_proof": proof,
            "lineage": {**shell["lineage"], "source_run_ids": [run_id]}, "metadata": {"strategy_artifact": artifact}})

    current, candidate = owner_entry("current", base), owner_entry("candidate", new)
    current["lineage"].pop("source_strategy_spec_id", None)
    registry = {"current": current, "candidate": candidate}
    # Real gate on the same artifact and recorded data: refused (not a genuinely gate-approved artifact).
    gate_dataset = twse_recorded_dataset(("2330", "2883", "0050"))  # + 0050 for the gate's benchmark requirement
    evaluation = run_replication_backtest_protocol(strategy_artifact=new, dataset=gate_dataset, run_id="bt-candidate-gate")
    request = TestReplicationGate("test_audit_log")._build_request()
    request.backtest_evaluation = evaluation
    request.metadata = {"strategy_artifact_checksum": checksum, "dataset_version_id": evaluation["dataset_id"]}
    gate = ReplicationGate()
    gate.backtest_run_store.record(evaluation)
    gate_failed = [r.criterion_id for r in gate.evaluate_candidate(request).results if not r.passed]
    assert gate_failed, "the candidate must not be passed off as gate-approved"
    return registry, dataset, new, checksum


def test_two_daily_cycles_demand_then_admitted_trial_member(tmp_path, monkeypatch):
    """Acceptance 7 on recorded TWSE prices with the unmodified pool policy and real gate result recorded.

    Only the owner HTTP responses are fixtures (AC7). See ``twse_admittable_registry`` for the registry fixtures; the pool
    store, admission replay, candidate book and pool policy are real and unmodified. The trial is admitted only after the
    risk consultation opened on one cycle is published and verified on a later one.
    """
    from services.registry.strategy_artifact import strategy_artifact_checksum
    registry, dataset, new, checksum = twse_admittable_registry()
    out = _two_days(tmp_path, monkeypatch, registry=registry, dataset=dataset, replay_books=True)
    receipt = out.cycle2["act"]["receipts"][0]
    assert receipt["status"] != "refused", (receipt, out.pool.current(PID, TENANT).get("decision"), out.pool.current(PID, TENANT))
    members = {m["artifact_ref"]: m for m in out.pool.current(PID, TENANT)["members"]}
    assert members["candidate"]["stage"] == "trial" and members["candidate"]["checksum"] == checksum
    assert checksum == strategy_artifact_checksum(new)  # nothing rewritten
    assert out.cycle2["learn"]["memory_entries"][0] == "admitted", out.cycle2["learn"]
    assert any("admitted" in m["tags"] for m in out.memory)


def test_two_daily_cycles_genuine_fixture_artifact_refusal_recorded(tmp_path, monkeypatch):
    """The unmodified recorded-fixture artifacts are corr ~0.90 with the current member: refusal is recorded."""
    entries, one, two = entries_and_members()
    candidate = _spec_linked(copy.deepcopy(entries[one["artifact_ref"]]))
    registry = {"current": {**entries[two["artifact_ref"]], "registry_id": "current", "artifact_type": "execution_bundle"},
                "candidate": {**candidate, "registry_id": "candidate", "artifact_type": "execution_bundle"}}
    out = _two_days(tmp_path, monkeypatch, registry=registry, dataset=recorded_dataset())
    receipt = out.cycle2["act"]["receipts"][0]
    assert receipt["status"] == "refused", receipt
    assert not any(m["artifact_ref"] == "candidate" for m in out.pool.current(PID, TENANT)["members"])
    assert out.cycle2["learn"]["memory_entries"] == ["admission_refused"], out.cycle2["learn"]
    assert any(f"tried_family:{out.artifact['strategy_id']}" in m["tags"] for m in out.memory)



# --- trial admission via risk persona consultation (moved from services/persona: needs the Research venv's numpy/vectorbt) ---
def test_consultation_opened_then_trial_member_admitted_after_approving_memo(tmp_path, monkeypatch):
    registry, dataset, _, checksum = twse_admittable_registry()
    out = _two_days(tmp_path, monkeypatch, registry=registry, dataset=dataset, replay_books=True, answers="approve")
    pool = out.pool.current(PID, TENANT)
    members = {m["artifact_ref"]: m for m in pool["members"]}
    assert members["candidate"]["stage"] == "trial" and members["candidate"]["checksum"] == checksum
    receipt = out.cycle2["act"]["receipts"][0]
    request = next(iter(out.consult.requests.values()))
    memo_id = "memo-" + request["request_id"]
    assert receipt["status"] == "applied" and receipt["consultation_memo_id"] == memo_id
    # the pool owner linked the memo as evidence on the applied admission, bound to the consultation's pool version
    decision = pool["decision"]
    assert decision["consultation_memo_id"] == memo_id
    assert decision["evidence_refs"] == [{"ref_type": "consultation_memo", "ref_id": memo_id}]
    assert decision["consultation_pool_version"] == int(request["metadata"]["panel"]["gated_decision"]["target_version"])
    gated = request["metadata"]["panel"]["gated_decision"]
    assert gated["type"] == "trial_admission" and gated["candidate_digest"] and len(out.consult.requests) == 1
    assert out.consult.opened_by == ["persona:" + PID] and out.proposals == []
    assert out.cycle2["learn"]["memory_entries"] == ["admitted"]


def test_risk_oppose_is_policy_approved_and_owner_verifies_before_admitting(tmp_path, monkeypatch):
    registry, dataset, _, _ = twse_admittable_registry()
    out = _two_days(tmp_path, monkeypatch, registry=registry, dataset=dataset, replay_books=True, answers="oppose")
    receipt = out.cycle2["act"]["receipts"][0]
    assert receipt["status"] == "applied" and receipt["consultation_reason"] == "risk_persona_requires_operator"
    assert receipt["decision_mode"] == "paper_auto_policy"
    (proposal,) = out.proposals
    assert proposal["metadata"]["operator_required"] is True and proposal["metadata"]["candidate"]["artifact_ref"] == "candidate"
    assert proposal["metadata"]["decision_kind"] == "trial_admission"
    assert receipt["operator_decision_id"] == proposal["decision_id"]
    current = out.pool.current(PID, TENANT)
    assert current["decision"]["operator_decision_id"] == proposal["decision_id"]
    assert "consultation_memo_id" not in current["decision"]
    assert any(m["artifact_ref"] == "candidate" and m["stage"] == "trial" for m in current["members"])
    assert out.http.count(("GET", "evolution", "/api/evolution/proposals/" + proposal["decision_id"])) == 2
    assert out.cycle2["learn"]["memory_entries"] == ["admission_operator_decision", "admitted"]
    assert out.cycle2["learn"]["tried_families"] == []
    assert not any(t.startswith("tried_family:strat-tw-2883") for m in out.memory for t in m["tags"])
    learned, = [m for m in out.memory if "admission_operator_decision" in m["tags"]]
    for key in ("consultation_request_id", "consultation_memo_id"):
        assert receipt[key] == proposal["metadata"][key]
        assert receipt[key] in learned["summary"] and receipt[key] in proposal["review_chain"][0]["note"]
    assert receipt["consultation_reason"] in learned["summary"]
    out.day(5)
    assert len(out.consult.requests) == 1 and len(out.proposals) == 1
    assert sum(m["artifact_ref"] == "candidate" for m in out.pool.current(PID, TENANT)["members"]) == 1


def test_unanswered_consultation_stays_pending_and_missing_owner_fails_closed(tmp_path, monkeypatch):
    registry, dataset, _, _ = twse_admittable_registry()
    out = _two_days(tmp_path, monkeypatch, registry=registry, dataset=dataset, replay_books=True, answers=None)
    receipt = out.cycle2["act"]["receipts"][0]
    assert receipt["status"] == "consultation_pending" and len(out.consult.requests) == 1
    assert not any(m["artifact_ref"] == "candidate" for m in out.pool.current(PID, TENANT)["members"])
    # consultation owner becomes unreachable: recorded reason, still no admission
    import services.consultation.client as consultation_client

    def down(*a, **k):
        raise ConnectionError("consultation owner down")
    monkeypatch.setattr(consultation_client, "ConsultationServiceClient", down)
    failed = out.day(5)["pool_autonomy"]["act"]["receipts"][0]
    assert failed["status"] == "not_attempted" and failed["reason"].startswith("consultation_unavailable:ConnectionError")
    assert not any(m["artifact_ref"] == "candidate" for m in out.pool.current(PID, TENANT)["members"])


def test_open_demand_reconcile_template_search_gate_registration_and_pool_cycle_admit_trial(
    tmp_path, monkeypatch
):
    """End-to-end integration: open demand -> reconcile -> template search -> gate -> registration -> pool admit_trial."""
    import threading
    import time
    from services.research.alpha_replication.shared_stores import SharedReplicationGate
    from services.research.tests.test_candidate_registration import (
        AUDIENCE,
        ISSUER,
        SECRET,
        OwnerEnvironment,
        _governed_passing_evaluation_for_artifact,
        _template_entries,
    )
    from services.research.vectorbt.adapter.vectorbt_adapter import (
        build_canonical_tw_strategy_artifact,
    )
    from services.runtime_auth_inbound import encode_jwt_hs256

    monkeypatch.syspath_prepend(
        str(Path(__file__).parents[2] / "control-plane" / "persona")
    )
    from services.control_plane.persona.persona_strategy_pool import (
        AppendPoolVersionRequest,
        PersonaStrategyPoolStore,
        PoolMember,
    )
    from services.control_plane.persona.pool_policy import load_policy
    from services.persona.pool_autonomy_cycle import candidate_virtual_book
    from services.registry.strategy_artifact import strategy_artifact_checksum

    env = OwnerEnvironment(tmp_path, monkeypatch)
    for token_var in (
        "RESEARCH_PERSONA_SERVICE_TOKEN",
        "RESEARCH_REGISTRY_SERVICE_TOKEN",
        "RESEARCH_GOVERNANCE_PROPOSER_TOKEN",
        "RESEARCH_GOVERNANCE_REVIEWER_TOKEN",
        "RESEARCH_GOVERNANCE_APPROVER_TOKEN",
    ):
        monkeypatch.setenv(token_var, "configured-test-token")

    research_tok = encode_jwt_hs256(
        {
            "sub": "persona-pool-cycle",
            "roles": ["viewer"],
            "tenant_id": TENANT,
            "iss": ISSUER,
            "aud": AUDIENCE,
            "exp": int(time.time()) + 900,
        },
        secret=SECRET,
    )
    research_headers = {
        "Authorization": "Bearer " + research_tok,
        "X-Tenant-Id": TENANT,
    }

    dataset = twse_recorded_dataset()
    # The governed dataset the research owner serves presents traded_value and the stored available_time
    # (fixture-store conventions of test_governed_market_dataset: close * volume and 08:00Z); the screen of
    # the compiled template reads both. The persona owner's own copy above is unchanged.
    research_dataset = copy.deepcopy(dataset)
    for record in research_dataset["records"]:
        record["traded_value"] = record["close"] * record["volume"]
        record["available_time"] = record["date"] + "T08:00:00Z"
    # Test-only coverage attestation (the recording attests none; the governed builder supplies none yet).
    from services.research.template_demand_search import market_from_dataset
    pool_market = market_from_dataset(research_dataset)
    pool_market["includes_delisted"] = pool_market["includes_suspended"] = True
    research_dataset["candidate_pool_market"] = pool_market
    # The persona owner prices the screened candidate's virtual book on the same attested market.
    dataset = research_dataset
    entries, one, _ = entries_and_members()
    shell = copy.deepcopy(entries[one["artifact_ref"]])
    base = build_canonical_tw_strategy_artifact(
        strategy_id="strat-tw-2330-2883-lb5",
        symbols=["2330.TW", "2883.TW"],
        lookback_bars=5,
        momentum_threshold=0.0,
    )
    base["parameters"]["data_source"] = str(dataset["dataset_id"])
    current_cs = strategy_artifact_checksum(base)
    current = {
        **shell,
        "registry_id": "current",
        "owner_tenant": TENANT,
        "checksum": current_cs,
        "approval_decision_id": "dec-fixture-current",
        "artifact_type": "execution_bundle",
        "metadata": {"strategy_artifact": base},
    }
    current["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = current_cs

    tpl_views = _template_entries("qlib_alpha158:KLEN")

    def retrain_owner_call(**kw):
        if kw.get("service") == "persona":
            return {
                "tenant_id": TENANT,
                "persona_id": PID,
                "marketScope": {},  # recorded hosted persona shape: identity check only, never a boundary
                "traits": {"instruments": ["2883.TWSE"]},
            }
        if kw.get("service") == "registry" and "/api/registry/alpha-templates" in str(kw.get("url", "")):
            return tpl_views
        return env.owner_call(**kw)

    monkeypatch.setattr(env.research, "_retrain_call", retrain_owner_call)
    monkeypatch.setattr(env.research, "_RETRAIN_DATASET_LOADER", lambda *a, **k: research_dataset)

    orig_eval_cand = SharedReplicationGate.evaluate_candidate

    def evaluate_with_recorded_backtest(self, request):
        artifact = request.research_handoff["strategy_artifact"]
        passing_eval = _governed_passing_evaluation_for_artifact(
            artifact, research_dataset, run_id="bt-" + artifact["artifact_id"][-12:]
        )
        passing_eval["artifact_ref"] = "vectorbt://backtest-runs/" + passing_eval["backtest_run_id"]
        self.backtest_run_store.record(passing_eval)
        request.backtest_evaluation = copy.deepcopy(passing_eval)
        return orig_eval_cand(self, request)

    monkeypatch.setattr(
        SharedReplicationGate, "evaluate_candidate", evaluate_with_recorded_backtest
    )

    def registry_reader(rid: str, tenant: str):
        if rid == "current":
            return current
        resp = env.registry_client.get(
            f"/api/registry/entries/{rid}", headers=env.registry_headers(tenant)
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["entry"]

    pool = PersonaStrategyPoolStore(
        AtomicJsonRecordStore(tmp_path / "pools.json"),
        registry_reader=registry_reader,
        owner_lister=lambda pid, tenant: [],
        # POOL-ADMISSION-GOVERNED-UNIVERSE-20261125: paper admission reads the governed boundary (MarketBoundary row shape)
        market_boundary_provider=lambda: __import__("types").SimpleNamespace(
            snapshot_id="gmd-2026-11-24-0123456789abcdef", as_of="2026-11-25T00:00:00+00:00",
            symbols=("2330.TW", "2317.TW", "0050.TW", "2412.TW", "2883.TW")),
    )
    pool.append(
        PID,
        TENANT,
        AppendPoolVersionRequest(
            expected_version=0,
            change_reason="seed",
            members=[
                PoolMember(
                    artifact_ref="current",
                    checksum=current["checksum"],
                    stage="active",
                    risk_weight=0.1,
                    baseline_ref=current["approval_decision_id"],
                    joined_at=JOINED,
                )
            ],
        ),
        actor_id="fixture",
    )

    policy = load_policy()
    cur_book = candidate_virtual_book(
        dataset=dataset,
        artifact=current["metadata"]["strategy_artifact"],
        checksum=current["checksum"],
        policy=policy,
    )
    keep = [i for i, d in enumerate(cur_book["dates"]) if d >= JOINED[:10]]
    books = {
        "current": {
            **cur_book,
            "dates": [cur_book["dates"][i] for i in keep],
            "returns": [cur_book["returns"][i] for i in keep],
        }
    }
    dates = books["current"]["dates"]
    observations = [
        {
            "date": d,
            "source_ref": "test:risk-owner",
            "gross_notional": 20,
            "gross_limit": 100,
            "drawdown": 0.01,
            "drawdown_limit": 0.1,
        }
        for d in dates[-20:]
    ]

    from urllib.error import HTTPError
    from services.research.tests.test_research_single_owner_routes import _InMemoryStore
    from services.research.write_owner import ResearchWriteOwner

    tickets = ResearchWriteOwner(tickets_store=_InMemoryStore(), experiments_store=_InMemoryStore(),
                                 notes_store=_InMemoryStore())
    monkeypatch.setattr(env.research, "_write_owner", tickets)
    memory, http = [], []

    def transport(method, service, path, tenant, body=None):
        http.append((method, service, path))
        assert tenant == TENANT
        if service == "research":
            resp = env.research_client.request(
                method,
                path,
                json=body,
                headers=research_headers,
            )
            if path.startswith("/api/research/tickets/") and resp.status_code == 404:
                raise HTTPError(path, 404, "ticket not found", {}, None)
            assert resp.status_code in (200, 201), resp.text
            if path.endswith("/persona-demands/reconcile"):
                for t in list(threading.enumerate()):
                    if t.name.startswith("retrain-executor-"):
                        t.join(900)  # a screened template replays the screen per trading day: minutes, not seconds
                        assert not t.is_alive()
            return resp.json()
        if service == "registry":
            if path == "/api/registry/entries/current":
                return {"entry": current}
            resp = env.registry_client.request(
                method, path, json=body, headers=env.registry_headers(tenant)
            )
            assert resp.status_code == 200, resp.text
            return resp.json()
        if service == "memory" and method == "POST":
            memory.append(body)
            return {"created": True}
        if service == "memory":
            return {"entries": [{"content": {"tags": m["tags"]}} for m in memory]}
        raise AssertionError((method, service, path))

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "training-session"))
    authority = importlib.import_module("evaluation_authority")
    monkeypatch.setattr(
        authority,
        "load_evaluation_authority",
        lambda *a, **k: SimpleNamespace(vectorbt_dataset=dataset),
    )
    gov_env = {
        "PERSONA_POOL_CANONICAL_DATASET_PATH": "/governed/dataset.json",
        "PERSONA_POOL_THRESHOLD_POLICY_PATH": "/governed/policy.json",
    }
    consult = FakeConsultationOwner()
    import services.consultation.client as consultation_client

    monkeypatch.setattr(
        consultation_client, "ConsultationServiceClient", consult.factory
    )
    ports = HttpPoolCyclePorts(
        transport,
        pool_store=pool,
        dataset_loader=governed_dataset_loader(gov_env),
        env=gov_env,
    )
    # Hold the external-text match fixed while Research runs its independent template search.
    monkeypatch.setattr(ports, "discover_for_demand", lambda persona, demand: {
        "matches": [{"match_id": "m1", "matched_object_id": "seed-1", "matched_object_type": "seed",
                     "score": 49, "recommended_action": {"type": "create_research_ticket", "reason": "research"}}],
        "excluded": [], "candidates_considered": 1,
    })
    controller = PersonaCycleController(
        None,
        StubOwners(pool, books, observations),
        store_path=tmp_path / "packets.jsonl",
        turn_runner=lambda *a: SimpleNamespace(
            status="error", persona_id=PID, decision="", to_dict=lambda: {}
        ),
        pool_cycle=PoolAutonomyCycle(ports),
    )
    persona = {
        "persona_id": PID,
        "tenant_id": TENANT,
        "lifecycle_state": "paper_owner",
        "name": "Pool",
        "mandate": "Taiwan momentum",
        "required_data_sources": ["tw-margin-balance"],
    }

    def day(number: int):
        return controller.consume_run(
            persona,
            "job-1",
            {
                "runId": f"run-{number}",
                "runAtMs": 1794477600000 + number * 86400000,
                "jobId": "job-1",
                "status": "ok",
            },
        )

    # Day 1: opens the persona research demand.
    cycle1 = day(1)["pool_autonomy"]
    assert cycle1["status"] == "completed" and cycle1["decide"]["kind"] == "open_demand", cycle1
    open_demands = env.research.research_demand_store.list(TENANT, PID, "open")
    assert len(open_demands) == 1
    demand_id = open_demands[0]["demand_id"]
    action, = open_demands[0]["discovery"]["actions"]
    assert (action["action"], action["status"]) == ("create_research_ticket", "created")
    ticket_id = action["ticket_id"]
    tickets.patch_research_ticket(ticket_id, patch={"status": "closed"}, actor_id="fixture")

    # Day 2 reads the registered template despite the already executed ticket action.
    cycle2 = day(2)["pool_autonomy"]
    demand_row = env.research.research_demand_store.list(TENANT, PID)[0]
    attempts = demand_row["discovery"]["template_search"]["attempts"]
    assert len(attempts) == 1
    artifact_id, attempt_receipt = next(iter(attempts.items()))
    assert attempt_receipt["status"] == "admitted"
    assert attempt_receipt["registration"]["status"] == "approved"
    assert attempt_receipt["registration"]["demand_ref"] == demand_id
    from services.research.tests.test_alpha_owner_gate_readback import check_template_provenance
    check_template_provenance(env, research_headers, demand_row, monkeypatch)
    # default-screened template candidate counts as one family trial (#8483), charged once
    assert attempt_receipt["family_trial_count"] == 1

    assert cycle2["act"]["discovery"][0]["actions"] == []
    trace = cycle2["orient"]["registration_trace"]
    assert trace["tenant_id"] == TENANT
    registered, = trace["demands"][demand_id]
    assert ticket_id != artifact_id
    assert registered["attempt_id"] == registered["candidate_ref"] == artifact_id
    assert registered["approval_decision_id"] == attempt_receipt["registration"]["approval_decision_id"]
    assert cycle2["decide"]["kind"] == "admit_trial", (cycle2["decide"], cycle2["orient"])
    assert cycle2["decide"]["candidate_ref"] == artifact_id
    assert cycle2["act"]["receipts"][0]["status"] == "consultation_opened"

    # Day 3 still has to pass the pool policy after an approving consultation memo.
    persona_ids = [
        p["persona_id"]
        for p in next(iter(consult.requests.values()))["metadata"]["panel"]["participants"]
    ]
    consult.publish({pid_: "approve" for pid_ in persona_ids})
    cycle3 = day(3)["pool_autonomy"]
    receipt3 = cycle3["act"]["receipts"][0]
    # The registered template now carries the shared whole_governed_tw_boundary.v1 screen (min_size 3). The
    # recorded TWSE data this fixture owns has only two usable symbols (2330, 2883), so the screened pool is
    # below its minimum, the candidate's book is constant and the unchanged pool policy refuses it. This is the
    # recorded, readable refusal (the pool's own reason), never an admission; the previous end of this test
    # (admitted trial member, demand satisfied) needs a recorded market of at least three symbols.
    assert receipt3["status"] == "refused", receipt3
    decision = pool.current(PID, TENANT)["decision"]
    assert decision["reasons"] == ["insufficient_or_constant_returns"], decision
    assert artifact_id not in {m["artifact_ref"] for m in pool.current(PID, TENANT)["members"]}
    # A refused or partial outcome never satisfies the demand.
    day(4)
    final_demand = env.research.research_demand_store.list(TENANT, PID)[0]
    assert final_demand["status"] == "open" and final_demand.get("satisfied_by") is None
    assert final_demand["discovery"]["actions"] == [action]
    assert http.count(("POST", "research", "/api/research/tickets")) == 1
    assert tickets.get_research_ticket(ticket_id)["status"] == "closed"

