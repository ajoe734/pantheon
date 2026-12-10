"""Tests for persona_strategy_pool.v1: store rules and the real persona app routes.

Run: python3 -m pytest services/control-plane/persona/test_persona_strategy_pool.py -v
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.foundation.reliable_delivery import AtomicJsonRecordStore
from services.persona.write_owner import CreatePersonaRequest
from services.runtime_auth_inbound import encode_jwt_hs256

_DIR = Path(__file__).resolve().parent
_SECRET = "pool-test-secret"
CHECKSUM = "sha256:" + "a" * 64


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _DIR / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    sys.path.insert(0, str(_DIR))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


def _auth(roles, tenant="tenant-a", actor="op-1"):
    claims = {"sub": actor, "roles": roles, "exp": 4102444800, "tenant_id": tenant, "allowed_tenants": [tenant]}
    return {"Authorization": "Bearer " + encode_jwt_hs256(claims, secret=_SECRET), "X-Tenant-Id": tenant}


WRITE = ["persona.admin"]
READ = ["viewer"]


class FakeRegistry:
    """Stands in for the registry owner HTTP boundary (entries keyed by id)."""

    def __init__(self):
        self.entries = {}

    def add(self, rid, *, state="approved", checksum=CHECKSUM, persona=None, baseline="baseline-1"):
        self.entries[rid] = {
            "registry_id": rid, "artifact_state": state, "checksum": checksum,
            "approval_decision_id": baseline, "rollback_target": "rollback-no-trade", "approved_at": "2026-11-01T00:00:00+00:00",
            "owner_tenant": "tenant-a",
            "metadata": {"persona_id": persona, "execution_context": "paper",
                         "persona_capital_binding_id": "pcb-1"} if persona else {},
        }

    def read(self, rid, tenant):
        return self.entries.get(rid, {})

    def lister(self, persona_id, tenant):
        return [e for e in self.entries.values()
                if e["metadata"].get("persona_id") == persona_id and e["artifact_state"] == "approved"]


class FakeBoundary:
    """Row shape of services.research.governed_market_dataset.MarketBoundary (the fields admission reads)."""

    def __init__(self, symbols=("2330.TW", "2317.TW", "0050.TW", "2412.TW"), snapshot_id="gmd-2026-11-24-0123456789abcdef", as_of="2026-11-25T00:00:00+00:00"):
        self.symbols, self.snapshot_id, self.as_of = tuple(symbols), snapshot_id, as_of


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k, v in {
        "PERSONA_AUTH_MODE": "strict", "PERSONA_JWT_SECRET": _SECRET, "PANTHEON_BFF_JWT_SECRET": _SECRET,
        "PERSONA_STORE_PATH": str(tmp_path / "personas.json"),
        "PERSONA_CAPABILITY_STORE_PATH": str(tmp_path / "caps.json"),
        "PERSONA_POOL_STORE_PATH": str(tmp_path / "pools.json"),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("PANTHEON_PERSONA_SERVICE_TOKEN", raising=False)
    module = _load("persona_main_pool_test_module")
    registry = FakeRegistry()
    from persona_strategy_pool import PersonaStrategyPoolStore
    module.POOL_STORE = PersonaStrategyPoolStore(
        AtomicJsonRecordStore(tmp_path / "pools.json"),
        registry_reader=registry.read, owner_lister=registry.lister,
        market_boundary_provider=FakeBoundary,
    )
    owner = module.PERSONA_OWNER_API.state.persona_owner
    for pid, tenant in (("persona-1", "tenant-a"), ("persona-2", "tenant-b")):
        owner.create(CreatePersonaRequest(
            actor_id="op", persona_id=pid, name=pid, mandate="m", tenant_id=tenant,
        ))
    return TestClient(module.app), registry, owner


def _member(ref, **kw):
    base = {"artifact_ref": ref, "checksum": CHECKSUM, "stage": "active", "risk_weight": 0.5,
            "baseline_ref": "b-1", "joined_at": "2026-11-12T00:00:00+00:00"}
    base.update(kw)
    return base


def _post(client, members, expected, pid="persona-1", tenant="tenant-a"):
    return client.post(
        f"/api/personas/{pid}/strategy-pool/versions",
        json={"expected_version": expected, "members": members, "change_reason": "test"},
        headers=_auth(WRITE, tenant),
    )


def _decision(client, version, action="reweight", **kw):
    return client.post("/api/personas/persona-1/strategy-pool/decisions",
        json={"expected_version": version, "execution_context": "paper", "action": action, **kw},
        headers=_auth(WRITE))


def _observed_book(checksum, better=False):
    # Test-only book input at the authenticated owner boundary. Production
    # has no fallback books or prices; the OOS replay below uses recorded TWSE.
    from datetime import date, timedelta
    return {"checksum": checksum, "source_ref": "test:virtual-book-owner", "since_inception": True,
            "basis": "underlying_exposure_fraction_net_taiwan_costs_equal_notional",
            "dates": [(date(2026, 9, 1) + timedelta(days=i)).isoformat() for i in range(30)],
            "returns": ([.002, -.0005] if better else [.001, -.0005]) * 15}


def _risk_observations(books, notional=20):
    return [{"date": day, "source_ref": "test:risk-owner", "gross_notional": notional,
             "gross_limit": 100, "drawdown": .01, "drawdown_limit": .1}
            for day in next(iter(books.values()))["dates"][-20:]]


def test_decision_routes_admit_reweight_replace_refuse_and_read_version_history(env, monkeypatch):
    """Real HTTP -> store -> policy -> recorded-data replay, no patched evaluator.

    Registry is the existing FakeRegistry boundary. Its test-only constant-long
    approval proof is not represented as a real gate approval or hosted proof.
    """
    import copy
    from services.registry.strategy_artifact import strategy_artifact_checksum
    from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset

    client, reg, owner = env
    entries, one, two = entries_and_members()
    current = entries[two["artifact_ref"]]
    candidate = copy.deepcopy(entries[one["artifact_ref"]])
    artifact = candidate["metadata"]["strategy_artifact"]
    artifact["strategy_logic"].update(positive_action="BUY", non_positive_action="BUY")
    artifact["parameters"]["zero_momentum_action"] = "BUY"
    candidate["checksum"] = strategy_artifact_checksum(artifact)
    candidate["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = candidate["checksum"]
    reg.entries = {"current": {**current, "registry_id": "current"},
                   "candidate": {**candidate, "registry_id": "candidate"},
                   "stronger": {**candidate, "registry_id": "stronger"},
                   "weak": {**entries[one["artifact_ref"]], "registry_id": "weak"}}
    assert _post(client, [_member("current", checksum=current["checksum"], risk_weight=.7)], 0).status_code == 201
    lifecycle = owner.get("persona-1").lifecycle_state
    books = {ref: _observed_book(entry["checksum"], better=ref in {"candidate", "stronger"})
             for ref, entry in reg.entries.items()}
    common = {"books": books, "dataset": recorded_dataset(), "observations": _risk_observations(books)}
    admitted = _decision(client, 1, "admit", candidate={"artifact_ref": "candidate", "checksum": candidate["checksum"]}, **common)
    assert admitted.status_code == 201, admitted.text
    assert admitted.json()["decision"]["status"] == "applied", admitted.text
    trial = admitted.json()["members"][-1]
    assert trial["stage"] == "trial" and trial["risk_weight"] <= .1
    import pool_policy
    real_policy = pool_policy.load_policy()
    # Keep the 30 day trial a trial (promotion needs 40 days) while its cap is lifted after 20 days.
    monkeypatch.setattr(pool_policy, "load_policy", lambda path=None: real_policy.model_copy(update={"trial_promotion_min_days": 40}))
    weighted = _decision(client, 2, **common)
    monkeypatch.setattr(pool_policy, "load_policy", lambda path=None: real_policy)
    assert weighted.status_code == 201 and weighted.json()["decision"]["status"] == "applied", weighted.text
    assert sum(m["risk_weight"] for m in weighted.json()["members"]) == pytest.approx(1)
    assert weighted.json()["members"][-1]["stage"] == "trial"
    assert weighted.json()["decision"]["trial_promotions"][0]["reason"] == "trial_history_30_of_40_days"
    replaced = _decision(client, 3, "admit", candidate={"artifact_ref": "stronger", "checksum": candidate["checksum"]}, **common)
    assert replaced.status_code == 201 and replaced.json()["decision"]["status"] == "applied", replaced.text
    assert replaced.json()["decision"]["replaced_artifact_ref"] == "current"
    assert replaced.json()["members"][0]["stage"] == "removed"
    refused = _decision(client, 4, "admit", candidate={"artifact_ref": "weak", "checksum": reg.entries["weak"]["checksum"]}, **common)
    assert refused.status_code == 201 and refused.json()["decision"]["status"] == "refused", refused.text
    assert refused.json()["members"] == replaced.json()["members"]
    assert refused.json()["decision"]["persona_trial_count"] == 3
    history = client.get("/api/personas/persona-1/strategy-pool/versions", headers=_auth(READ)).json()["versions"]
    assert [v["pool_version"] for v in history] == [1, 2, 3, 4, 5]
    assert all(b["previous_digest"] == a["digest"] for a, b in zip(history, history[1:]))
    assert owner.get("persona-1").lifecycle_state == lifecycle
    assert all(v["decision"]["execution_status"] == "requires_approved_envelope" for v in history[1:])


def test_missing_books_record_refusal_and_read_health_unknown(env):
    client, reg, _ = env
    reg.add("current")
    _post(client, [_member("current")], 0)
    response = _decision(client, 1)
    assert response.status_code == 201
    decision = response.json()["decision"]
    assert decision["status"] == "refused" and decision["reasons"] == ["virtual_book_source_missing"]
    assert response.json()["members"][0]["risk_weight"] == .5
    result = client.post("/api/personas/persona-1/strategy-pool/health", json={}, headers=_auth(READ))
    assert result.status_code == 200 and result.json()["gross_utilisation"]["status"] == "unknown"
    assert _decision(client, 1).status_code == 409


def test_decisions_fail_auth_tenant_and_paper_scope(env):
    client, _, _ = env
    url = "/api/personas/persona-1/strategy-pool/decisions"
    body = {"expected_version": 1, "execution_context": "paper", "action": "reweight"}
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, json=body, headers=_auth(READ)).status_code == 403
    assert client.post(url.replace("persona-1", "persona-2"), json=body, headers=_auth(WRITE)).status_code == 403
    assert client.post(url, json={**body, "execution_context": "live"}, headers=_auth(WRITE)).status_code == 422
    assert client.post(url, json={**body, "persona_trial_count": 0}, headers=_auth(WRITE)).status_code == 422


def test_safety_ceiling_enforced_by_existing_record_route(env):
    client, reg, _ = env
    for i in range(21):
        reg.add(str(i))
    response = _post(client, [_member(str(i), risk_weight=.01) for i in range(21)], 0)
    assert response.status_code == 422 and "safety ceiling" in response.text


def test_reweight_haircut_is_persisted_and_idempotent(env):
    client, reg, _ = env
    reg.add("current")
    _post(client, [_member("current")], 0)
    book = _observed_book(CHECKSUM)
    book.update(returns=[.01, .02, -.05], dates=book["dates"][:3])
    first = _decision(client, 1, books={"current": book})
    second = _decision(client, 2, books={"current": book})
    assert first.status_code == second.status_code == 201
    assert first.json()["members"][0]["risk_weight"] == second.json()["members"][0]["risk_weight"] == .25


def test_idle_budget_never_loosens_gate_and_persona_trials_survive_refusals(env):
    from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset
    client, reg, _ = env
    entries, one, two = entries_and_members()
    reg.entries = entries
    _post(client, [_member(two["artifact_ref"], checksum=two["checksum"], risk_weight=.3)], 0)
    books = {ref: _observed_book(entry["checksum"]) for ref, entry in entries.items()}
    # Same candidate and recorded bars, first with idle capital, then higher
    # measured utilisation. Neither changes the policy or correlation cut-off.
    outcomes = []
    for version, notional in ((1, 0), (2, 70)):
        rows = _risk_observations(books, notional)
        response = _decision(client, version, "admit", candidate={"artifact_ref": one["artifact_ref"], "checksum": one["checksum"]},
                             books=books, observations=rows, dataset=recorded_dataset())
        assert response.status_code == 201
        outcomes.append(response.json())
    assert all(result["decision"]["status"] == "refused" and result["members"][0]["risk_weight"] == .3 for result in outcomes)
    assert outcomes[0]["decision"]["backtest"]["correlations"] == outcomes[1]["decision"]["backtest"]["correlations"]
    assert outcomes[0]["decision"]["policy_digest"] == outcomes[1]["decision"]["policy_digest"]
    assert [result["decision"]["persona_trial_count"] for result in outcomes] == [1, 2]
    assert outcomes[1]["decision"]["backtest"]["required_candidate_sharpe"] > outcomes[0]["decision"]["backtest"]["required_candidate_sharpe"]


@pytest.mark.parametrize("failure", ["missing_proof", "checksum", "tenant", "not_passed"])
def test_admission_requires_candidates_own_owner_verified_gate_proof(env, failure):
    from services.research.tests.test_pool_admission import entries_and_members
    client, reg, _ = env
    entries, one, two = entries_and_members()
    reg.entries = entries
    _post(client, [_member(two["artifact_ref"], checksum=two["checksum"], risk_weight=.5)], 0)
    candidate = entries[one["artifact_ref"]]
    if failure == "missing_proof":
        candidate.pop("replication_proof")
    elif failure == "checksum":
        candidate["checksum"] = "wrong"
    elif failure == "tenant":
        candidate["owner_tenant"] = "other"
    else:
        candidate["replication_success"] = False
    response = _decision(client, 1, "admit", candidate={"artifact_ref": one["artifact_ref"], "checksum": one["checksum"]})
    assert response.status_code == 201 and response.json()["decision"]["status"] == "refused"
    assert response.json()["decision"]["reasons"] and len(response.json()["members"]) == 1


def test_full_budget_rejects_candidate_that_is_not_stronger_and_ceiling_is_tunable(env, monkeypatch):
    from services.research.tests.test_pool_admission import entries_and_members
    import pool_policy
    client, reg, _ = env
    entries, one, two = entries_and_members()
    reg.entries = entries
    _post(client, [_member(two["artifact_ref"], checksum=two["checksum"], risk_weight=1)], 0)
    books = {ref: _observed_book(entry["checksum"]) for ref, entry in entries.items()}
    candidate = {"artifact_ref": one["artifact_ref"], "checksum": one["checksum"]}
    response = _decision(client, 1, "admit", candidate=candidate, books=books, observations=_risk_observations(books))
    assert response.json()["decision"]["reasons"] == ["full_budget_candidate_not_stronger_than_weakest"]
    # Direct risk reductions remain possible; additions/increases must use policy.
    assert _post(client, [_member(two["artifact_ref"], checksum=two["checksum"], risk_weight=.5)], 2).status_code == 201
    # Even with allocation below 100%, actual full utilisation requires replacement.
    response = _decision(client, 3, "admit", candidate=candidate, books=books, observations=_risk_observations(books, 100))
    assert response.json()["decision"]["reasons"] == ["full_budget_candidate_not_stronger_than_weakest"]
    policy = pool_policy.load_policy().model_copy(update={"member_ceiling": 1})
    monkeypatch.setattr(pool_policy, "load_policy", lambda: policy)
    response = _decision(client, 4, "admit", candidate=candidate, books=books, observations=_risk_observations(books))
    assert response.json()["decision"]["reasons"] == ["pool_member_safety_ceiling"]


def test_admission_missing_budget_data_does_not_assume_spare_capacity(env):
    from services.research.tests.test_pool_admission import entries_and_members
    client, reg, _ = env
    entries, one, two = entries_and_members()
    reg.entries = entries
    _post(client, [_member(two["artifact_ref"], checksum=two["checksum"], risk_weight=.5)], 0)
    books = {ref: _observed_book(entry["checksum"]) for ref, entry in entries.items()}
    response = _decision(client, 1, "admit", candidate={"artifact_ref": one["artifact_ref"], "checksum": one["checksum"]}, books=books)
    assert response.status_code == 201
    assert response.json()["decision"]["reasons"] == ["risk_budget_observations_missing"]


def test_registry_outage_is_not_an_admission_verdict(env):
    import sys
    from persona_strategy_pool import RegistryUnavailable
    client, reg, _ = env
    reg.add("current")
    _post(client, [_member("current")], 0)
    def unavailable(ref, tenant):
        raise RegistryUnavailable("registry unavailable")
    sys.modules["persona_main_pool_test_module"].POOL_STORE._reader = unavailable
    response = _decision(client, 1, "admit", candidate={"artifact_ref": "new", "checksum": CHECKSUM})
    assert response.status_code == 503
    history = client.get("/api/personas/persona-1/strategy-pool/versions", headers=_auth(READ)).json()
    assert len(history["versions"]) == 1


def test_no_candidate_records_idle_budget_without_inventing_trials(env):
    client, reg, _ = env
    reg.add("current")
    _post(client, [_member("current", risk_weight=.2)], 0)
    response = _decision(client, 1, "admit")
    assert response.status_code == 201
    result = response.json()
    assert result["members"][0]["risk_weight"] == .2
    assert result["decision"]["reasons"] == ["no_qualifying_candidate_budget_left_unused"]
    assert result["decision"]["persona_trial_count"] == 0


def test_create_append_read_through_real_routes(env):
    client, reg, owner = env
    reg.add("art-1"); reg.add("art-2")
    assert _post(client, [_member("art-1")], 0).status_code == 201
    assert _post(client, [_member("art-1"), _member("art-2", stage="trial", risk_weight=0.1, baseline_ref=None)], 1).status_code == 422
    r = _post(client, [_member("art-1", risk_weight=.4)], 1)
    assert r.status_code == 201 and r.json()["pool_version"] == 2
    cur = client.get("/api/personas/persona-1/strategy-pool", headers=_auth(READ)).json()
    assert cur["pool_version"] == 2 and cur["schema_version"] == "persona_strategy_pool.v1"
    hist = client.get("/api/personas/persona-1/strategy-pool/versions", headers=_auth(READ)).json()
    assert [v["pool_version"] for v in hist["versions"]] == [1, 2]
    assert hist["versions"][1]["previous_digest"] == hist["versions"][0]["digest"]
    v1 = client.get("/api/personas/persona-1/strategy-pool/versions/1", headers=_auth(READ)).json()
    assert len(v1["members"]) == 1


def test_removal_keeps_history_and_persona_lifecycle(env):
    client, reg, owner = env
    reg.add("art-1")
    before = owner.get("persona-1").lifecycle_state
    _post(client, [_member("art-1")], 0)
    removed = _member("art-1", stage="removed", risk_weight=0.0, removal_reason="decayed")
    assert _post(client, [removed], 1).status_code == 201
    assert owner.get("persona-1").lifecycle_state == before
    hist = client.get("/api/personas/persona-1/strategy-pool/versions", headers=_auth(READ)).json()
    assert hist["versions"][0]["members"][0]["stage"] == "active"
    assert hist["versions"][1]["members"][0]["stage"] == "removed"
    # dropping a member outright is refused
    assert _post(client, [], 2).status_code == 422


def test_unapproved_or_mismatched_artifact_refused_with_recorded_reason(env):
    client, reg, _ = env
    reg.add("cand", state="candidate"); reg.add("bad-sum", checksum="sha256:" + "b" * 64)
    for ref, text in (("cand", "not approved"), ("bad-sum", "checksum"), ("ghost", "not a registry entry")):
        r = _post(client, [_member(ref)], 0)
        assert r.status_code == 422 and text in r.json()["detail"]
    assert client.get("/api/personas/persona-1/strategy-pool", headers=_auth(READ)).status_code == 404
    # a refused create leaves no current pool, but every refusal is recorded and readable
    body = client.get("/api/personas/persona-1/strategy-pool/versions", headers=_auth(READ)).json()
    assert body["versions"] == [] and [r["artifact_ref"] for r in body["refusals"]] == ["cand", "bad-sum", "ghost"]


def test_refusal_recorded_on_existing_pool(env):
    client, reg, _ = env
    reg.add("art-1"); reg.add("cand", state="candidate")
    _post(client, [_member("art-1")], 0)
    assert _post(client, [_member("art-1"), _member("cand", risk_weight=0.1)], 1).status_code == 422
    body = client.get("/api/personas/persona-1/strategy-pool/versions", headers=_auth(READ)).json()
    assert len(body["versions"]) == 1
    assert body["refusals"][0]["artifact_ref"] == "cand" and "not approved" in body["refusals"][0]["reason"]


def test_cross_tenant_write_refused_and_read_hidden(env):
    client, reg, _ = env
    reg.add("art-1")
    assert _post(client, [_member("art-1")], 0, pid="persona-2", tenant="tenant-a").status_code == 403
    _post(client, [_member("art-1")], 0, pid="persona-2", tenant="tenant-b")
    assert client.get("/api/personas/persona-2/strategy-pool", headers=_auth(READ, "tenant-a")).status_code == 404
    assert client.post("/api/personas/persona-1/strategy-pool/versions",
                       json={"expected_version": 0, "members": [_member("art-1")], "change_reason": "x"}).status_code in (401, 403)
    # viewers cannot write
    r = client.post("/api/personas/persona-1/strategy-pool/versions",
                    json={"expected_version": 0, "members": [_member("art-1")], "change_reason": "x"},
                    headers=_auth(READ))
    assert r.status_code in (401, 403)


def test_stale_expected_version_conflicts(env):
    client, reg, _ = env
    reg.add("art-1")
    _post(client, [_member("art-1")], 0)
    assert _post(client, [_member("art-1")], 0).status_code == 409


def test_first_member_derived_from_owner_records(env):
    client, reg, _ = env
    reg.add("any-id-xyz", persona="persona-1", baseline="base-9")
    r = client.post("/api/personas/persona-1/strategy-pool/seed", headers=_auth(WRITE))
    assert r.status_code == 201
    m = r.json()["members"][0]
    assert (m["artifact_ref"], m["stage"], m["baseline_ref"], m["checksum"]) == ("any-id-xyz", "active", "base-9", CHECKSUM)
    assert client.post("/api/personas/persona-1/strategy-pool/seed", headers=_auth(WRITE)).status_code == 409


def test_seed_fails_closed_without_or_with_ambiguous_owner_records(env):
    client, reg, _ = env
    assert client.post("/api/personas/persona-1/strategy-pool/seed", headers=_auth(WRITE)).status_code == 422
    reg.add("a", persona="persona-1"); reg.add("b", persona="persona-1")
    assert client.post("/api/personas/persona-1/strategy-pool/seed", headers=_auth(WRITE)).status_code == 422
    reg.entries.pop("b"); reg.entries["a"]["approval_decision_id"] = None
    assert client.post("/api/personas/persona-1/strategy-pool/seed", headers=_auth(WRITE)).status_code == 422


def test_registry_unavailable_fails_closed_without_write(env, monkeypatch):
    client, reg, _ = env
    from persona_strategy_pool import PersonaStrategyPoolStore, RegistryUnavailable
    import sys as _s
    mod = _s.modules["persona_main_pool_test_module"]
    def boom(rid, tenant): raise RegistryUnavailable("down")
    mod.POOL_STORE._reader = boom
    assert _post(client, [_member("art-1")], 0).status_code == 503
    assert client.get("/api/personas/persona-1/strategy-pool", headers=_auth(READ)).status_code == 404


def test_seed_baseline_is_gate_decision_not_rollback_target(env):
    client, reg, _ = env
    reg.add("run-1", persona="persona-1", baseline="governance-gate-verdict")
    r = client.post("/api/personas/persona-1/strategy-pool/seed", headers=_auth(WRITE))
    assert r.status_code == 201
    assert r.json()["members"][0]["baseline_ref"] == "governance-gate-verdict"


def _lineage_for(entries, persona):
    return {"has_more": False, "edges": [
        {"from": k, "to": persona, "label": "persona"} for k in entries]}


def _provisioning_entries(persona="persona-1"):
    meta = {"persona_id": persona, "execution_context": "paper", "persona_capital_binding_id": "pcb-1"}
    base = {"registry_id": "baseline-0", "artifact_state": "approved", "checksum": CHECKSUM,
            "owner_tenant": "tenant-a", "rollback_target": None,
            "metadata": dict(meta, fail_closed_baseline=True)}
    run = {"registry_id": "run-1", "artifact_state": "approved", "checksum": CHECKSUM,
           "owner_tenant": "tenant-a", "rollback_target": "baseline-0", "approval_decision_id": "gate-1",
           "approved_at": "2026-11-01T00:00:00+00:00",
           "metadata": dict(meta, fail_closed_baseline=False, rollback_target_registry_id="baseline-0")}
    return base, run


def test_real_http_lister_excludes_rollback_baseline_and_superseded(env, monkeypatch):
    import persona_strategy_pool as psp
    base, run = _provisioning_entries()
    old = dict(run, registry_id="run-0", rollback_target="baseline-0", superseded_by="run-1")
    entries = {e["registry_id"]: e for e in (base, run, old)}

    def fake_http(path, tenant):
        if "/lineage?" in path:
            return _lineage_for(entries, "persona-1")
        return {"entry": entries[path.rsplit("/", 1)[1]]}

    monkeypatch.setattr(psp, "_http_json", fake_http)
    found = psp.http_owner_artifact_lister("persona-1", "tenant-a")
    assert [e["registry_id"] for e in found] == ["run-1"]


def test_seed_through_real_lister_with_provisioning_shape(env, monkeypatch):
    import persona_strategy_pool as psp
    client, reg, _ = env
    base, run = _provisioning_entries()
    entries = {e["registry_id"]: e for e in (base, run)}
    monkeypatch.setattr(psp, "_http_json", lambda path, t: (
        _lineage_for(entries, "persona-1")
        if "/lineage?" in path else {"entry": entries[path.rsplit("/", 1)[1]]}))
    import sys as _s
    mod = _s.modules["persona_main_pool_test_module"]
    mod.POOL_STORE._lister = psp.http_owner_artifact_lister
    mod.POOL_STORE._reader = lambda rid, t: entries.get(rid, {})
    r = client.post("/api/personas/persona-1/strategy-pool/seed", headers=_auth(WRITE))
    assert r.status_code == 201, r.text
    m = r.json()["members"][0]
    assert (m["artifact_ref"], m["baseline_ref"]) == ("run-1", "gate-1")


def test_unchanged_stage_is_revalidated_on_append(env):
    client, reg, _ = env
    reg.add("art-1")
    assert _post(client, [_member("art-1")], 0).status_code == 201
    reg.entries["art-1"]["artifact_state"] = "retired"
    r = _post(client, [_member("art-1", risk_weight=0.8)], 1)
    assert r.status_code == 422
    # historical removal of a now-retired member stays allowed
    removed = _member("art-1", stage="removed", removal_reason="retired")
    assert _post(client, [removed], 1).status_code == 201
    reg.add("art-2"); 
    reg.entries["art-2"]["checksum"] = "sha256:" + "b" * 64
    assert _post(client, [removed, _member("art-2")], 2).status_code == 422


def test_concurrent_refusals_are_all_recorded(env):
    import threading
    client, reg, _ = env
    import sys as _s
    store = _s.modules["persona_main_pool_test_module"].POOL_STORE
    from persona_strategy_pool import AppendPoolVersionRequest, PoolMember, PoolMemberRefused
    barrier = threading.Barrier(2)
    orig = store._reader

    def slow(rid, t):
        barrier.wait(timeout=5)
        return orig(rid, t)
    store._reader = slow
    results = []

    def go(ref):
        req = AppendPoolVersionRequest(expected_version=0, change_reason="c", members=[PoolMember(**_member(ref))])
        try:
            store.append("persona-1", "tenant-a", req, actor_id="op")
        except PoolMemberRefused:
            results.append(ref)
    ts = [threading.Thread(target=go, args=(r,)) for r in ("x-1", "x-2")]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(results) == ["x-1", "x-2"]
    assert sorted(r["artifact_ref"] for r in store.refusals("persona-1", "tenant-a")) == ["x-1", "x-2"]


def test_member_baselines_resolve_each_member_from_its_own_gate_proof(env, tmp_path):
    client, reg, owner = env
    from persona_strategy_pool import PersonaStrategyPoolStore
    from services.evolution.test_approved_baselines import genuine_entry

    proof = genuine_entry(tenant="tenant-a")  # real gate on recorded Taiwan backtest output
    reg.entries[proof["registry_id"]] = proof
    reg.add("art-2")
    assert _post(client, [
        _member(proof["registry_id"], checksum=proof["checksum"], risk_weight=0.5),
        _member("art-2", stage="trial", risk_weight=0.1, baseline_ref=None, parent_ref=proof["registry_id"]),
    ], 0).status_code == 201
    store = PersonaStrategyPoolStore(AtomicJsonRecordStore(tmp_path / "pools.json"), registry_reader=reg.read)
    rows = store.member_baselines("persona-1", "tenant-a")
    by_ref = {r["baseline"]["baseline_key"].split("/")[2]: r for r in rows}
    assert by_ref[proof["registry_id"]]["baseline"]["status"] == "approved"
    assert by_ref[proof["registry_id"]]["baseline"]["checksum"] == proof["checksum"]
    # the trial child has no pass of its own: it never inherits the parent's proof
    assert by_ref["art-2"]["baseline"]["reason"] == "strategy_artifact_missing"
    assert by_ref["art-2"]["stage"] == "trial" and by_ref["art-2"]["pool_version"] == 1


def _admission_fixture(env):
    import copy
    from services.registry.strategy_artifact import strategy_artifact_checksum
    from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset

    client, reg, owner = env
    entries, one, two = entries_and_members()
    current = entries[two["artifact_ref"]]
    candidate = copy.deepcopy(entries[one["artifact_ref"]])
    artifact = candidate["metadata"]["strategy_artifact"]
    artifact["strategy_logic"].update(positive_action="BUY", non_positive_action="BUY")
    artifact["parameters"]["zero_momentum_action"] = "BUY"
    candidate["checksum"] = strategy_artifact_checksum(artifact)
    candidate["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = candidate["checksum"]
    reg.entries = {"current": {**current, "registry_id": "current"}, "candidate": {**candidate, "registry_id": "candidate"}}
    assert _post(client, [_member("current", checksum=current["checksum"], risk_weight=.7)], 0).status_code == 201
    books = {ref: _observed_book(e["checksum"], better=ref == "candidate") for ref, e in reg.entries.items()}
    return client, {"books": books, "dataset": recorded_dataset(), "observations": _risk_observations(books),
                    "candidate": {"artifact_ref": "candidate", "checksum": candidate["checksum"]}}


def test_persona_initiated_admission_needs_verified_consultation_memo_and_links_it(env, monkeypatch):
    """AC5: a persona-initiated paper admission is refused without a verified memo; an applied one links the memo id."""
    import persona_strategy_pool as pool_module
    from services.persona.consult_triggers import MemoCheck
    client, body = _admission_fixture(env)
    store = sys.modules["persona_main_pool_test_module"].POOL_STORE
    verified = []
    store._verify_memo = lambda tenant, persona, candidate, version, memo: verified.append((tenant, persona, candidate.artifact_ref, version, memo)) or MemoCheck(True)

    missing = _decision(client, 1, "admit", initiated_by="persona", **body)
    assert missing.json()["decision"]["status"] == "refused" and missing.json()["decision"]["reasons"] == ["consultation_memo_required"]
    assert len(missing.json()["members"]) == 1 and verified == []

    store._verify_memo = lambda *a: pool_module.MemoCheck(False, "risk_persona_requires_operator") if hasattr(pool_module, "MemoCheck") else MemoCheck(False, "risk_persona_requires_operator")
    opposed = _decision(client, 2, "admit", initiated_by="persona", consultation_memo_id="memo-x", **body)
    assert opposed.json()["decision"]["status"] == "refused"
    assert opposed.json()["decision"]["reasons"] == ["consultation_memo_not_verified:risk_persona_requires_operator"]
    assert "evidence_refs" not in opposed.json()["decision"]

    def unavailable(*a):
        raise RuntimeError("consultation down")
    store._verify_memo = unavailable
    down = _decision(client, 3, "admit", initiated_by="persona", consultation_memo_id="memo-x", **body)
    assert down.json()["decision"]["reasons"] == ["consultation_unavailable:RuntimeError"] and len(down.json()["members"]) == 1

    store._verify_memo = lambda tenant, persona, candidate, version, memo: verified.append((tenant, persona, candidate.artifact_ref, version, memo)) or MemoCheck(True)
    # the refusals above appended versions; the consultation was opened at version 1 with the same live membership
    applied = _decision(client, 4, "admit", initiated_by="persona", consultation_memo_id="memo-ok",
                        consultation_pool_version=1, **body)
    decision = applied.json()["decision"]
    assert decision["status"] == "applied", decision
    assert decision["consultation_memo_id"] == "memo-ok"
    assert decision["evidence_refs"] == [{"ref_type": "consultation_memo", "ref_id": "memo-ok"}]
    assert verified == [("tenant-a", "persona-1", "candidate", 1, "memo-ok")]  # bound to the pool version of the consultation


def test_persona_cycle_actor_cannot_skip_the_memo_and_operator_admission_keeps_its_path(env):
    """The cycle's own actor is persona-initiated even without the flag; an operator admission needs no memo."""
    client, body = _admission_fixture(env)
    store = sys.modules["persona_main_pool_test_module"].POOL_STORE
    from persona_strategy_pool import PoolDecisionRequest
    request = PoolDecisionRequest.model_validate({"expected_version": 1, "execution_context": "paper", "action": "admit", **body})
    store._verify_memo = lambda *a: (_ for _ in ()).throw(AssertionError("operator path must not consult"))
    refused = store.decide("persona-1", "tenant-a", request, actor_id="persona-pool-cycle")
    assert refused["decision"]["reasons"] == ["consultation_memo_required"]
    operator = _decision(client, 2, "admit", **body)
    assert operator.json()["decision"]["status"] == "applied" and "consultation_memo_id" not in operator.json()["decision"]
    # A consultation opened before the live membership changed no longer covers this pool.
    store._verify_memo = lambda *a: (_ for _ in ()).throw(AssertionError("stale memo must not be verified"))
    stale = _decision(client, 3, "admit", initiated_by="persona", consultation_memo_id="memo-old", consultation_pool_version=1, **body)
    assert stale.json()["decision"]["reasons"] == ["consultation_stale_pool_membership_changed"]


def _uncorrelated_candidate(reg, entries, one, two):
    import copy
    from services.registry.strategy_artifact import strategy_artifact_checksum
    candidate = copy.deepcopy(entries[one["artifact_ref"]])
    artifact = candidate["metadata"]["strategy_artifact"]
    artifact["strategy_logic"].update(positive_action="BUY", non_positive_action="BUY")
    artifact["parameters"]["zero_momentum_action"] = "BUY"
    candidate["checksum"] = strategy_artifact_checksum(artifact)
    candidate["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = candidate["checksum"]
    reg.entries = {"current": {**entries[two["artifact_ref"]], "registry_id": "current"},
                   "candidate": {**candidate, "registry_id": "candidate"}}


def test_trial_is_promoted_at_first_reweight_after_its_own_history_and_baseline_resolves(env):
    """Reproduces the gap: before this change a matured trial stayed a trial forever (weight lifted, stage never)."""
    import copy
    from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset

    client, reg, _ = env
    entries, one, two = entries_and_members()
    _uncorrelated_candidate(reg, entries, one, two)
    assert _post(client, [_member("current", checksum=reg.entries["current"]["checksum"], risk_weight=.7)], 0).status_code == 201
    books = {ref: _observed_book(entry["checksum"], better=ref == "candidate") for ref, entry in reg.entries.items()}
    common = {"books": books, "dataset": recorded_dataset(), "observations": _risk_observations(books)}
    admitted = _decision(client, 1, "admit", candidate={"artifact_ref": "candidate", "checksum": reg.entries["candidate"]["checksum"]}, **common)
    assert admitted.json()["decision"]["status"] == "applied", admitted.json()["decision"]["reasons"]
    assert admitted.json()["members"][-1]["stage"] == "trial"
    reweighted = _decision(client, 2, **common)
    body = reweighted.json()
    assert body["decision"]["status"] == "applied", reweighted.text
    promoted = next(m for m in body["members"] if m["artifact_ref"] == "candidate")
    assert promoted["stage"] == "active" and promoted["risk_weight"] > .1
    assert body["decision"]["trial_promotions"] == [
        {"artifact_ref": "candidate", "promoted": True, "reason": "trial_history_and_drawdown_met",
         "days": len(books["candidate"]["dates"]), "drawdown": pytest.approx(0, abs=.05)}]
    assert reweighted.json()["decision"]["policy"]["coordinator_proposals"]


def test_trial_stays_trial_when_baseline_no_longer_resolves(env, monkeypatch):
    from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset

    client, reg, _ = env
    entries, one, two = entries_and_members()
    _uncorrelated_candidate(reg, entries, one, two)
    assert _post(client, [_member("current", checksum=reg.entries["current"]["checksum"], risk_weight=.7)], 0).status_code == 201
    books = {ref: _observed_book(entry["checksum"], better=ref == "candidate") for ref, entry in reg.entries.items()}
    common = {"books": books, "dataset": recorded_dataset(), "observations": _risk_observations(books)}
    assert _decision(client, 1, "admit", candidate={"artifact_ref": "candidate", "checksum": reg.entries["candidate"]["checksum"]}, **common).status_code == 201
    import services.evolution.approved_baselines as baselines
    real = baselines.resolve_member_baseline
    monkeypatch.setattr(baselines, "resolve_member_baseline",
        lambda **kw: {"status": "missing", "reason": "approval_withdrawn"} if kw["artifact_ref"] == "candidate" else real(**kw))
    body = _decision(client, 2, **common).json()
    assert next(m for m in body["members"] if m["artifact_ref"] == "candidate")["stage"] == "trial"
    assert body["decision"]["trial_promotions"][0]["reason"] == "baseline_not_resolved:approval_withdrawn"


def _variant(entry, *, symbols=None, buy=True):
    """A gate-minted registry entry changed in logic or symbols, its checksum and owner binding recomputed."""
    import copy
    from services.registry.strategy_artifact import strategy_artifact_checksum
    changed = copy.deepcopy(entry)
    artifact = changed["metadata"]["strategy_artifact"]
    if buy:
        artifact["strategy_logic"].update(positive_action="BUY", non_positive_action="BUY")
        artifact["parameters"]["zero_momentum_action"] = "BUY"
    if symbols:
        artifact["parameters"]["symbols"] = symbols
    changed["checksum"] = strategy_artifact_checksum(artifact)
    changed["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = changed["checksum"]
    return changed


def test_empty_pool_keeps_its_last_approved_universe_and_every_other_criterion(env):
    """No live member: the universe is the last live version's, never wider; no other criterion is waived."""
    from services.execution.lean_runtime.member_virtual_book import idle_pool_observations
    from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset

    client, reg, _ = env
    entries, one, two = entries_and_members()
    member = entries[two["artifact_ref"]]  # approved on 2330 and 2317
    inside = _variant(entries[one["artifact_ref"]])  # always long on 2330: clears the bar by itself
    weak = entries[one["artifact_ref"]]  # the recorded momentum rule: fails the bar by itself
    outside = _variant(entries[one["artifact_ref"]], symbols=["2454.TW"])
    reg.entries = {"member": {**member, "registry_id": "member"}, "inside": {**inside, "registry_id": "inside"},
                   "weak": {**weak, "registry_id": "weak"}, "outside": {**outside, "registry_id": "outside"}}
    assert _post(client, [_member("member", checksum=member["checksum"], risk_weight=.7)], 0).status_code == 201
    removed = _member("member", checksum=member["checksum"], stage="removed", risk_weight=0,
                      removed_at="2026-11-16T00:00:00Z", removal_reason="baseline_not_revalidated")
    assert _post(client, [removed], 1).status_code == 201
    books = {ref: _observed_book(e["checksum"], better=ref == "inside") for ref, e in reg.entries.items()}
    dates = books["inside"]["dates"][-20:]
    common = {"books": books, "dataset": recorded_dataset(),
              "observations": idle_pool_observations(dates, source_ref="test:risk-owner", gross_limit=100, drawdown_limit=.1)}

    health = client.post("/api/personas/persona-1/strategy-pool/health",
                         json={"books": {}, "observations": common["observations"]}, headers=_auth(READ))
    assert health.status_code == 200 and health.json()["effective_bets"]["reason"] == "no_live_members"
    assert health.json()["gross_utilisation"]["value"] == 0.0

    def admit(ref, version, **extra):
        return _decision(client, version, "admit",
                         candidate={"artifact_ref": ref, "checksum": reg.entries[ref]["checksum"]}, **common, **extra)

    out = admit("outside", 2)
    # POOL-ADMISSION-GOVERNED-UNIVERSE-20261125: paper's symbol limit is the governed market boundary (2454 is outside it)
    assert out.json()["decision"]["reasons"][0].startswith("candidate_outside_governed_market_boundary: 2454")
    memo = admit("inside", 3, initiated_by="persona")  # the consultation memo rule is unchanged
    assert memo.json()["decision"]["reasons"] == ["consultation_memo_required"]
    refused = admit("weak", 4)  # nothing is waived because the pool is idle
    decision = refused.json()["decision"]
    assert decision["status"] == "refused" and decision["backtest"]["pool_idle"] is True
    assert "candidate_oos_sharpe_below_persona_trial_threshold" in decision["reasons"][0]
    assert "combined_oos_sharpe_did_not_improve" in decision["reasons"][0]
    applied = admit("inside", 5)
    assert applied.json()["decision"]["status"] == "applied", applied.text
    rule = applied.json()["decision"]["universe_rule"]  # the widening is recorded; the symbol list is not copied
    assert rule["rule"] == "paper_governed_taiwan_market_boundary" and rule["approved_by"] == "operator"
    assert rule["previous_member_symbols"] == ["2317", "2330"] and rule["boundary_symbol_count"] == 4
    assert rule["boundary_snapshot_id"] == "gmd-2026-11-24-0123456789abcdef"
    assert "approved_universe" not in applied.json()["decision"]
    live = [m for m in applied.json()["members"] if m["stage"] != "removed"]
    assert [(m["artifact_ref"], m["stage"]) for m in live] == [("inside", "trial")]


def test_legacy_close_fill_member_blocks_ordinary_admission_and_replaces_in_one_version_with_nothing_waived(env):
    """AC1 & AC3: live legacy close-fill member blocks ordinary admission; parent_ref replacement removes legacy and evaluates all criteria against pool without legacy."""
    import copy
    from services.execution.lean_runtime.member_virtual_book import idle_pool_observations
    from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset

    client, reg, _ = env
    entries, one, two = entries_and_members()
    legacy = copy.deepcopy(entries[two["artifact_ref"]])
    legacy["registry_id"] = "legacy-close"
    del legacy["evaluation_summary"]["fill_convention"]
    del legacy["replication_proof"]["evaluation_summary"]["fill_convention"]

    passing = _variant(entries[one["artifact_ref"]])
    passing["registry_id"] = "requalified-pass"
    passing["lineage"] = {**dict(passing.get("lineage") or {}), "parent_registry_ids": ["legacy-close"]}
    passing["metadata"]["strategy_artifact"]["lineage"] = {
        **dict(passing["metadata"]["strategy_artifact"].get("lineage") or {}),
        "parent_registry_ids": ["legacy-close"],
    }
    from services.registry.strategy_artifact import strategy_artifact_checksum
    passing["checksum"] = strategy_artifact_checksum(passing["metadata"]["strategy_artifact"])
    passing["replication_proof"]["owner_verified_binding"]["artifact_checksum"] = passing["checksum"]

    weak = copy.deepcopy(entries[one["artifact_ref"]])
    weak["registry_id"] = "requalified-weak"
    weak["lineage"] = {**dict(weak.get("lineage") or {}), "parent_registry_ids": ["legacy-close"]}

    unlinked = _variant(entries[one["artifact_ref"]])
    unlinked["registry_id"] = "requalified-unlinked"

    reg.entries = {
        "legacy-close": legacy,
        "requalified-pass": passing,
        "requalified-weak": weak,
        "requalified-unlinked": unlinked,
    }
    assert _post(client, [_member("legacy-close", checksum=legacy["checksum"], risk_weight=.7)], 0).status_code == 201
    books = {ref: _observed_book(e["checksum"], better=(ref == "requalified-pass")) for ref, e in reg.entries.items()}
    dates = books["requalified-pass"]["dates"][-20:]
    common = {
        "books": books,
        "dataset": recorded_dataset(),
        "observations": idle_pool_observations(dates, source_ref="test:risk-owner", gross_limit=100, drawdown_limit=.1),
    }

    # 1. Ordinary admission (no parent_ref) is blocked while legacy close-fill member is live.
    blocked = _decision(client, 1, "admit", candidate={"artifact_ref": "requalified-pass", "checksum": passing["checksum"]}, **common)
    assert blocked.json()["decision"]["status"] == "refused"
    assert blocked.json()["decision"]["reasons"] == ["legacy-close: baseline_computed_under_decision_close_fill"]

    # 2. Missing lineage to legacy member is refused.
    no_lin = _decision(
        client, 2, "admit",
        candidate={"artifact_ref": "requalified-unlinked", "checksum": unlinked["checksum"], "parent_ref": "legacy-close"},
        **common,
    )
    assert no_lin.json()["decision"]["status"] == "refused"
    assert no_lin.json()["decision"]["reasons"] == ["requalification_candidate_lineage_mismatch"]

    # 3. Weak replacement candidate is refused by the admission backtest (nothing is waived).
    refused_weak = _decision(
        client, 3, "admit",
        candidate={"artifact_ref": "requalified-weak", "checksum": weak["checksum"], "parent_ref": "legacy-close"},
        **common,
    )
    assert refused_weak.json()["decision"]["status"] == "refused"
    assert "combined_oos_sharpe_did_not_improve" in refused_weak.json()["decision"]["reasons"][0]
    assert refused_weak.json()["members"][0]["stage"] == "active"

    # 4. Passing replacement removes legacy-close (reason replaced_by_requalified_entry) and admits requalified-pass in one pool version.
    applied = _decision(
        client, 4, "admit",
        candidate={"artifact_ref": "requalified-pass", "checksum": passing["checksum"], "parent_ref": "legacy-close"},
        **common,
    ).json()
    assert applied["decision"]["status"] == "applied", applied["decision"]
    assert applied["decision"]["replaced_artifact_ref"] == "legacy-close"
    assert applied["decision"]["backtest"]["pool_idle"] is True
    by_ref = {m["artifact_ref"]: m for m in applied["members"]}
    assert by_ref["legacy-close"]["stage"] == "removed"
    assert by_ref["legacy-close"]["removal_reason"] == "replaced_by_requalified_entry"
    assert by_ref["legacy-close"]["risk_weight"] == 0
    assert by_ref["requalified-pass"]["stage"] == "trial"
    assert by_ref["requalified-pass"]["parent_ref"] == "legacy-close"



# --- POOL-ADMISSION-GOVERNED-UNIVERSE-20261125: paper admission uses the governed Taiwan boundary -------------------

_WHOLE = ["2330.TW", "2317.TW"]  # the governed boundary of these tests is exactly the recorded dataset's symbols


def _whole_market_world(env, *, buy=True, members_weight=.7, symbols=_WHOLE, member_symbols=None):
    """A pool whose only member trades one symbol and a candidate whose universe is the WHOLE boundary."""
    from services.research.tests.test_pool_admission import entries_and_members, recorded_dataset
    import persona_strategy_pool

    client, reg, _ = env
    entries, one, two = entries_and_members()
    member = entries[one["artifact_ref"]]  # approved on 2330 only
    if member_symbols:
        member = _variant(member, symbols=member_symbols, buy=False)
    whole = _variant(entries[one["artifact_ref"]], symbols=symbols, buy=buy)
    reg.entries = {"current": {**member, "registry_id": "current"}, "whole": {**whole, "registry_id": "whole"}}
    assert _post(client, [_member("current", checksum=member["checksum"], risk_weight=members_weight)], 0).status_code == 201
    books = {ref: _observed_book(e["checksum"], better=ref == "whole") for ref, e in reg.entries.items()}
    common = {"books": books, "dataset": recorded_dataset(), "observations": _risk_observations(books),
              "candidate": {"artifact_ref": "whole", "checksum": whole["checksum"]}}
    return client, reg, common


def test_paper_admission_widens_to_the_governed_boundary_and_records_the_rule_not_the_symbol_list(env):
    import json
    from services.execution.lean_runtime.member_virtual_book import idle_pool_observations
    from services.research.tests.test_pool_admission import entries_and_members
    # candidate: always long 2330; the pool's only member traded 2317, not the candidate's 2330
    client, reg, common = _whole_market_world(env, symbols=["2330.TW"], member_symbols=["2317.TW"])
    member = reg.entries["current"]
    removed = _member("current", checksum=member["checksum"], stage="removed", risk_weight=0,
                      removed_at="2026-11-16T00:00:00Z", removal_reason="baseline_not_revalidated")
    assert _post(client, [removed], 1).status_code == 201  # empty pool: the previous member symbols are the last live ones
    common["observations"] = idle_pool_observations(common["books"]["whole"]["dates"][-20:], source_ref="test:risk-owner",
                                                    gross_limit=100, drawdown_limit=.1)
    store = sys_store()
    store._market_boundary = lambda: FakeBoundary(symbols=[f"{c:04d}.TW" for c in range(1000, 1900)] + _WHOLE)
    body = _decision(client, 2, "admit", **common).json()
    assert body["decision"]["status"] == "applied", body["decision"]["reasons"]
    rule = body["decision"]["universe_rule"]
    assert rule["previous_member_symbols"] == ["2317"] and rule["candidate_symbols"] == ["2330"]
    assert rule["boundary_symbol_count"] == 902 and rule["boundary_snapshot_id"].startswith("gmd-")
    assert rule["approved_by"] == "operator" and rule["approved_on"] == "2026-11-25"
    assert "approved_universe" not in body["decision"]
    # bytes per version: the old shape copied the boundary's symbols into every version, the rule copies none
    old_shape = len(json.dumps(sorted(f"{c:04d}" for c in range(1000, 1900)) + ["2317", "2330"]))
    assert len(json.dumps(rule)) < old_shape / 10 and "1500" not in json.dumps(rule)


def sys_store():
    import sys
    return sys.modules["persona_main_pool_test_module"].POOL_STORE


def test_paper_candidate_outside_the_boundary_is_refused_with_a_readable_reason_on_demand_and_version(env):
    client, reg, common = _whole_market_world(env)
    sys_store()._market_boundary = lambda: FakeBoundary(symbols=["2330.TW", "0050.TW"])
    body = _decision(client, 1, "admit", **common).json()
    assert body["decision"]["status"] == "refused"
    assert body["decision"]["reasons"][0].startswith("candidate_outside_governed_market_boundary: 2317")
    assert "gmd-2026-11-24-0123456789abcdef" in body["decision"]["reasons"][0]
    assert "candidate_outside_governed_market_boundary" in body["change_reason"]  # visible on the pool version
    assert [m["artifact_ref"] for m in body["members"]] == ["current"]


@pytest.mark.parametrize("failure", ["raises", "empty", "no_snapshot"])
def test_unreadable_or_stale_boundary_refuses_and_never_falls_back_to_a_wider_set(env, failure):
    from services.research.governed_market_dataset import GovernedMarketDatasetError
    client, reg, common = _whole_market_world(env)

    def provider():
        if failure == "raises":
            raise GovernedMarketDatasetError("daily_bars_store_stale", "newest stored day 2026-11-01 is 24 days before 2026-11-25 (limit 7)")
        return FakeBoundary(symbols=[] if failure == "empty" else _WHOLE, snapshot_id="" if failure == "no_snapshot" else "gmd-x")
    sys_store()._market_boundary = provider
    body = _decision(client, 1, "admit", **common).json()
    assert body["decision"]["status"] == "refused"
    assert body["decision"]["reasons"][0].startswith("governed_market_boundary_unavailable")
    if failure == "raises":
        assert "daily_bars_store_stale" in body["decision"]["reasons"][0]
    assert [m["artifact_ref"] for m in body["members"]] == ["current"]


def test_default_boundary_provider_is_the_governed_dataset_builder_and_a_missing_store_refuses(env, tmp_path, monkeypatch):
    import persona_strategy_pool
    client, reg, common = _whole_market_world(env)
    sys_store()._market_boundary = persona_strategy_pool.governed_market_boundary
    monkeypatch.setenv("GOVERNED_MARKET_STORE_ROOT", str(tmp_path / "no-such-store"))
    body = _decision(client, 1, "admit", **common).json()
    assert body["decision"]["status"] == "refused"
    assert body["decision"]["reasons"][0].startswith("governed_market_boundary_unavailable")


def _fresh_world(env, **kw):
    client, reg, common = _whole_market_world(env, **kw)
    sys_store()._market_boundary = lambda: FakeBoundary(symbols=_WHOLE)
    return client, reg, common


def _reasons(client, common, version=1, **extra):
    return _decision(client, version, "admit", **{**common, **extra}).json()["decision"]["reasons"]


def test_whole_market_live_member_without_approved_baseline_still_refuses(env):
    import copy
    client, reg, common = _fresh_world(env)
    legacy = copy.deepcopy(reg.entries["current"])
    del legacy["evaluation_summary"]["fill_convention"]
    del legacy["replication_proof"]["evaluation_summary"]["fill_convention"]
    reg.entries["current"] = legacy
    assert _reasons(client, common)[0].startswith("current: baseline_computed_under_decision_close_fill")


def test_whole_market_persona_initiated_without_memo_still_refuses(env):
    client, reg, common = _fresh_world(env)
    assert _reasons(client, common, initiated_by="persona") == ["consultation_memo_required"]


def test_whole_market_candidate_without_approved_baseline_still_refuses(env, monkeypatch):
    import services.evolution.approved_baselines as baselines
    client, reg, common = _fresh_world(env)
    real = baselines.resolve_member_baseline
    monkeypatch.setattr(baselines, "resolve_member_baseline",
        lambda **kw: {"status": "missing", "reason": "approval_withdrawn"} if kw["artifact_ref"] == "whole" else real(**kw))
    assert _reasons(client, common) == ["whole: approval_withdrawn"]


def test_whole_market_candidate_missing_gate_baseline_reference_still_refuses(env):
    client, reg, common = _fresh_world(env)
    reg.entries["whole"] = {**reg.entries["whole"], "approval_decision_id": None}
    out = _reasons(client, common)
    assert out and ("candidate_gate_baseline_reference_missing" in out[0] or out[0].startswith("whole:")), out


def test_whole_market_candidate_with_virtual_book_drawdown_still_refuses(env):
    client, reg, common = _fresh_world(env)
    common["books"]["whole"] = {**common["books"]["whole"], "returns": [-.05, .001] * 15}
    assert _reasons(client, common) == ["candidate_virtual_book_drawdown_exceeds_removal_policy"]


def test_whole_market_candidate_without_risk_budget_observations_still_refuses(env):
    client, reg, common = _fresh_world(env)
    assert _reasons(client, common, observations=[]) == ["risk_budget_observations_missing"]


def test_whole_market_candidate_beyond_the_member_safety_ceiling_still_refuses(env, monkeypatch):
    import pool_policy
    client, reg, common = _fresh_world(env, members_weight=.3)
    real = pool_policy.load_policy
    monkeypatch.setattr(pool_policy, "load_policy", lambda *a, **k: real(*a, **k).model_copy(update={"member_ceiling": 1}))
    assert _reasons(client, common) == ["pool_member_safety_ceiling"]


def test_whole_market_candidate_failing_the_admission_backtest_and_deflated_threshold_still_refuses(env):
    client, reg, common = _fresh_world(env, buy=False)  # the recorded momentum rule does not clear the bar
    out = _reasons(client, common)
    assert "candidate_oos_sharpe_below_persona_trial_threshold" in out[0]


def test_envelope_republish_appends_one_identical_version_and_is_never_a_reweight(env):
    # POOL-MEMBER-JOINED-AT-CARRY-20261126: the cycle's only owner write for carrying joined_at.
    from persona_strategy_pool import PoolVersionConflict
    client, reg, _ = env
    reg.add("art-1")
    reg.add("art-2")
    _post(client, [_member("art-1", risk_weight=.6), _member("art-2", stage="trial", risk_weight=0)], 0)
    store = sys.modules["persona_main_pool_test_module"].POOL_STORE
    before = store.current("persona-1", "tenant-a")
    after = store.append_envelope_republish("persona-1", "tenant-a", expected_version=1,
                                            reasons=["envelope_member_admission_missing:art-1"], actor_id="persona-pool-cycle")
    assert after["pool_version"] == 2 and after["members"] == before["members"]
    assert after["decision"]["action"] == "envelope_republish" and after["decision"]["status"] == "republished"
    assert "envelope republish" in after["change_reason"] and "reweight" not in after["change_reason"]
    assert "persona_trial_count" not in after["decision"]  # trial budget untouched
    with pytest.raises(PoolVersionConflict):  # a stale read never appends a second version
        store.append_envelope_republish("persona-1", "tenant-a", expected_version=1, reasons=[], actor_id="persona-pool-cycle")
    assert len(store.versions("persona-1", "tenant-a")) == 2
    read = client.get("/api/personas/persona-1/strategy-pool", headers=_auth(READ))
    assert read.status_code == 200


def test_persona_admission_follows_the_operator_decision_the_owner_reads_itself(env):
    """An escalated admission carries the operator decision id; the owner reads and binds the record, never the claim."""
    from services.persona.consult_triggers import trial_admission_requirement
    from services.persona.pool_publish_port import operator_decision_from_record, trial_admission_operator_decision_id
    client, body = _admission_fixture(env)
    store = sys.modules["persona_main_pool_test_module"].POOL_STORE
    ref, checksum = body["candidate"]["artifact_ref"], body["candidate"]["checksum"]
    consult = trial_admission_requirement("tenant-a", "persona-1", ref, checksum, 1).decision_id
    op_id = trial_admission_operator_decision_id(consult)
    state = {"decision_state": "approved", "candidate": {"artifact_ref": ref, "checksum": checksum},
             "consultation_decision_id": consult, "tenant_id": "tenant-a", "persona_id": "persona-1"}
    reads = []

    def reader(tenant, persona, decision_id, consultation_decision_id, candidate):
        reads.append(decision_id)
        if state.get("missing"):
            return None
        record = {"decision_id": decision_id, "tenant_id": state["tenant_id"], "persona_id": state["persona_id"],
                  "decision_state": state["decision_state"], "review_chain": [{"actor_id": "op-1"}],
                  "metadata": {"consultation_decision_id": state["consultation_decision_id"],
                               "candidate": state["candidate"]}}
        return operator_decision_from_record(record, decision_id=decision_id, tenant_id=tenant, persona_id=persona,
                                             consultation_decision_id=consultation_decision_id, candidate=candidate)
    store._read_operator_decision = reader
    store._verify_memo = lambda *a: (_ for _ in ()).throw(AssertionError("no memo on the operator path"))

    def attempt(version, **extra):
        return _decision(client, version, "admit", initiated_by="persona", consultation_pool_version=1,
                         **{**body, **({"operator_decision_id": op_id} | extra)}).json()

    version = 1

    def refused(reason_prefix, **extra):
        nonlocal version
        out = attempt(version, **extra)
        version += 1
        assert out["decision"]["status"] == "refused" and out["decision"]["reasons"][0].startswith(reason_prefix), out["decision"]
        assert "operator_decision_id" not in out["decision"] and len(out["members"]) == 1
        return out

    refused("operator_decision_not_approved:operator_decision_not_for_this_candidate", operator_decision_id="trial-admission-op-forged")  # claim alone
    state["missing"] = True
    refused("operator_decision_not_approved:operator_decision_not_found")
    state["missing"] = False
    for field, value in (("decision_state", "proposed"), ("decision_state", "rejected")):
        state[field] = value
        refused("operator_decision_not_approved:operator_decision_" + value)
    state["decision_state"] = "approved"
    for field, value in (("tenant_id", "tenant-b"), ("persona_id", "persona-2"), ("consultation_decision_id", "other"),
                         ("candidate", {"artifact_ref": ref, "checksum": "sha256:other"}),
                         ("candidate", {"artifact_ref": "other", "checksum": checksum})):
        saved = state[field]
        state[field] = value
        refused("operator_decision_binding_mismatch")
        state[field] = saved
    store._read_operator_decision = lambda *a: (_ for _ in ()).throw(RuntimeError("evolution down"))
    refused("consultation_unavailable:RuntimeError")
    store._read_operator_decision = reader
    applied = attempt(version)
    decision = applied["decision"]
    assert decision["status"] == "applied", decision
    assert decision["operator_decision_id"] == op_id and "consultation_memo_id" not in decision
    assert decision["evidence_refs"] == [{"ref_type": "operator_decision", "ref_id": op_id}]
    assert reads.count(op_id) == len(reads) and len(reads) == 9  # the forged id is never read; every other attempt reads once


def test_operator_decision_does_not_cover_a_pool_whose_membership_changed(env):
    client, body = _admission_fixture(env)
    store = sys.modules["persona_main_pool_test_module"].POOL_STORE
    store._read_operator_decision = lambda *a: (_ for _ in ()).throw(AssertionError("stale: must not be read"))
    assert _decision(client, 1, "admit", **body).json()["decision"]["status"] == "applied"  # membership changes
    out = _decision(client, 2, "admit", initiated_by="persona", consultation_pool_version=1,
                    operator_decision_id="trial-admission-op-x", **body).json()
    assert out["decision"]["reasons"] == ["consultation_stale_pool_membership_changed"]


def test_instruments_route_is_narrow_scoped_and_leaves_full_record_closed(env):
    client, _reg, owner = env
    rec = dict(owner._records.get("persona-1"))
    rec["metadata"] = {"traits": {"instruments": ["2330.TWSE", " "]}, "secret": "x"}
    owner._records.put("persona-1", rec)
    ok = client.get("/api/personas/persona-1/instruments", headers=_auth(["persona_pool_reader"]))
    assert ok.status_code == 200
    assert ok.json() == {"persona_id": "persona-1", "instruments": ["2330.TWSE"]}
    # a persona with no traits reads as an empty list, not an error
    assert client.get("/api/personas/persona-2/instruments",
                      headers=_auth(["persona_pool_reader"], tenant="tenant-b")).json()["instruments"] == []
    # other tenant: hidden; no credential: refused
    assert client.get("/api/personas/persona-1/instruments",
                      headers=_auth(["persona_pool_reader"], tenant="tenant-b")).status_code == 404
    assert client.get("/api/personas/persona-1/instruments").status_code in (401, 403)
    # the full persona record route still refuses the pool-reader role
    assert client.get("/api/personas/persona-1", headers=_auth(["persona_pool_reader"])).status_code in (401, 403)
