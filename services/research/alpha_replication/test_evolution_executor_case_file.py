"""Production dispatch -> research executor -> real case composer over owner HTTP.

Owner data, gate verdicts and pool admission are controlled ports. This proves
orchestration and refusal, not profitable mutations or hosted deployment.
"""
import copy
import time
import urllib.request
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from services.knowledge.test_case_file_integration import _Fixture
from services.research.alpha_replication import evolution_executor as executor
from services.research.tests.test_evolution_gate_executor import research, world  # noqa: F401

TENANT = "tenant-dev"
LESSON = "lessons:memory_institutional:prior-failure"
OWNER_URLOPEN = urllib.request.urlopen


@contextmanager
def case_owner_server(monkeypatch, parent, persona_id="persona-1"):
    family = parent["strategy_id"]
    routes = {
        "/api/registry/entries/": {"strategy_id": family, "artifact_state": "approved"},
        "/api/registry/strategies/": [],
        f"/api/personas/{persona_id}/strategy-pool/versions": {"versions": [], "refusals": []},
        f"/api/personas/{persona_id}/strategy-pool": {"pool_version": 1, "members": []},
        "/api/memory/retrieve": {"retrieval_mode": "hybrid", "hits": [{
            "type": "institutional", "relevance_score": .9,
            "entry": {"entry_id": "prior-failure", "knowledge_type": "research_finding",
                      "content": {"headline": "Prior child failed after costs in a weak revenue regime",
                                  "tags": [f"family:{family}", "underlying:2330", "negative_memory"]}},
        }]},
        "/api/search/v2/query": {"retrieval_mode": "hybrid", "results": []},
    }
    server = _Fixture(routes)
    for owner in ("REGISTRY", "PERSONA", "MEMORY", "SEARCH"):
        monkeypatch.setenv(f"PANTHEON_{owner}_API_URL", server.endpoint.base_url)
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ID", "research-service")
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ROLES", "researcher")
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def owners(monkeypatch, world):
    with case_owner_server(monkeypatch, world.parent) as server:
        yield server


def dispatch(research, world, monkeypatch, declaration=None, *, action="mutate", decision="evd-case", attempt="first"):
    admitted = []
    monkeypatch.setattr(research, "_admit_evolution_child", lambda _params, child: admitted.append(child))
    client = TestClient(research.app)
    task = client.post("/api/research-orchestrator/tasks", json={
        "title": decision, "objective": f"approved {action}", "constraints": {"tenant_id": TENANT},
        "actor_id": "evolution-dispatch-worker", "idempotency_key": f"task-{decision}-{attempt}"}).json()
    member = {"persona_id": "persona-1", "artifact_ref": world.parent["artifact_id"],
              "checksum": "owner-checksum", "joined_at": "2026-10-01T00:00:00Z"}
    if declaration is not None:
        # The existing evolution receipt adapter forwards the pool_member
        # envelope intact, including an explicit proposal's declaration.
        member["addresses_lessons"] = declaration
    response = client.post(f"/api/research-orchestrator/tasks/{task['task_id']}/runs", json={
        "parameters": {"tenant_id": TENANT, "decision_id": decision, "action_type": action,
                       "target_artifact_id": world.parent["artifact_id"], "target_version": world.parent["version"],
                       "pool_member": member, "work_item_id": task["task_id"]},
        "actor_id": "evolution-dispatch-worker", "idempotency_key": f"run-{decision}-{attempt}"})
    assert response.status_code in {200, 201}, response.text
    run = response.json()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        run = client.get(
            f"/api/research-orchestrator/runs/{run['run_id']}",
            headers={"Authorization": "Bearer case-reader:viewer", "X-Tenant-Id": TENANT},
        ).json()
        if run["status"] in {"completed", "failed"}:
            return run, admitted
        time.sleep(.02)
    pytest.fail("bounded dispatch did not reach a terminal receipt")


def test_prior_failure_is_cited_by_real_mutate_dispatch(research, world, owners, monkeypatch):
    run, admitted = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]})
    assert run["status"] == "completed" and run["outcome"] == "candidate_created", run
    case = run["evolution_case_file"]
    assert case["subject"]["strategy_family"] == world.parent["strategy_id"]
    assert case["subject"]["underlyings"] == world.parent["parameters"]["symbols"]
    assert case["subject"]["member_artifact_refs"] == [world.parent["artifact_id"]]
    assert case["subject"]["persona_id"] == "persona-1" and case["subject"]["tenant_id"] == TENANT
    assert "failed after costs" in case["groups"]["lessons"]["items"][0]["excerpt"]
    assert case["execution_may_read"] is False
    assert all(c[2] == TENANT for c in owners.calls)
    queries = [c[1] for c in owners.calls if c[1].startswith("/api/memory/retrieve")]
    assert queries and all("family%3A" in q and "underlying%3A" in q for q in queries)
    assert len(admitted) == len(world.registered) == 50
    for child in run["evolution_result"]["children"]:
        assert child["addresses_lessons"] == {"lesson_ids": [LESSON]}
        assert child["case_file_id"] == case["case_file_id"]
        assert child["case_file_digest"] == case["digest"]
    for posted in world.registered.values():
        assert posted["metadata"]["case_file_digest"] == case["digest"]
        assert posted["metadata"]["addresses_lessons"] == {"lesson_ids": [LESSON]}
        assert "case_file_id" not in posted["strategy_artifact"]


@pytest.mark.parametrize("declaration,reason", [
    (None, "addresses_lessons_missing"),
    ({"lesson_ids": ["invented-id"]}, "addresses_lessons_unknown_citation"),
    ({"none_applicable": True}, "addresses_lessons_none_applicable_requires_reason"),
    ({"lesson_ids": []}, "addresses_lessons_invalid"),
    ({"lesson_ids": [LESSON, LESSON]}, "addresses_lessons_invalid"),
])
def test_dispatch_refuses_invalid_declarations_with_a_recorded_reason(
    research, world, owners, monkeypatch, declaration, reason,
):
    run, admitted = dispatch(research, world, monkeypatch, declaration)
    assert run["status"] == "completed" and run["outcome"] == "no_candidate", run
    assert run["outcome_reason"] == reason
    assert run["evolution_case_file_refusal"]["reason"] == reason
    assert run["evolution_case_file"]["case_file_id"]
    assert world.registered == {} and admitted == []
    assert not any(method == "POST" for method, _url in world.calls)


def test_explicit_none_applicable_is_preserved(research, world, owners, monkeypatch):
    declaration = {"none_applicable": True, "reason": "This structural control does not change the cost mechanism."}
    run, _ = dispatch(research, world, monkeypatch, declaration)
    assert run["outcome"] == "candidate_created", run
    assert run["evolution_child_context"]["addresses_lessons"] == declaration


def test_unavailable_memory_is_not_no_applicable_lessons(research, world, owners, monkeypatch):
    owners.routes.pop("/api/memory/retrieve")
    run, _ = dispatch(research, world, monkeypatch, {"none_applicable": True, "reason": "No lessons"})
    assert run["outcome"] == "no_candidate", run
    assert run["outcome_reason"].startswith("case_file_unavailable:")
    assert run["evolution_case_file"]["groups"]["lessons"]["status"] == "unavailable"
    assert not world.registered


def test_missing_caller_configuration_fails_closed(research, world, owners, monkeypatch):
    monkeypatch.delenv("RESEARCH_CASE_FILE_ACTOR_ROLES")
    run, _ = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]})
    assert run["outcome_reason"] == "case_file_caller_context_missing"
    assert run["evolution_case_file_refusal"]["reason"] == run["outcome_reason"]
    assert not world.registered


def test_retrain_without_declaration_is_refused_before_training(research, world, owners, monkeypatch):
    run, _ = dispatch(research, world, monkeypatch, action="retrain")
    assert run["outcome_reason"] == "addresses_lessons_missing", run
    assert run["evolution_case_file"]["digest"]
    assert not any(method == "POST" for method, _url in world.calls)


def configure_retrain(research, monkeypatch, updates=None):
    original_call = research._retrain_call

    def call(**kw):
        if kw["service"] == "training":
            if kw["url"].endswith("/sessions"):
                return {"session_id": "training-1"}
            if "/controls/" in kw["url"]:
                return {"controls": [{"parameter_key": "entry_z", "current_value": .8}]}
            if kw["url"].endswith("/controls"):
                return {"status": "accepted"}
            pytest.fail(f"unexpected training call: {kw['url']}")
        return original_call(**kw)

    def evaluate(*, kind, **_):
        return {"job_id": f"job-{kind}", "eval_id": f"eval-{kind}", "preview": {"evaluation_proof": {
            "status": "passed", "governance_gate_state": "passed", "proof_ref": f"proof-{kind}",
            "metrics": {"sharpe_ratio": .5 if kind == "baseline" else 1.5}, "validation_errors": []}}}

    monkeypatch.setattr(research, "_retrain_call", call)
    monkeypatch.setattr(research, "_retrain_search_update", lambda *_: updates if updates is not None else {"entry_z": 1.0})
    monkeypatch.setattr(research, "_retrain_evaluate", evaluate)


def configure_pool_proof(research, monkeypatch):
    """Keep the controlled gate verdict, but exercise Research's producer and owner stores."""
    from services.registry.models import RegistryEntry
    from services.registry.strategy_artifact import build_strategy_artifact_registry_payload, strategy_artifact_checksum
    from services.research.alpha_replication import shared_stores
    from services.research.replication.gate import BacktestRunStore

    evaluations = []

    def request_factory(*, decision_id, family_id, record_backtest, dataset, **_):
        def request(child):
            evaluation = {
                "backtest_run_id": f"bt-{decision_id}-{child['artifact_id']}"[:120],
                "status": "completed", "dataset_id": dataset["dataset_id"],
                "strategy_artifact": {"checksum": strategy_artifact_checksum(child)},
            }
            evaluations.append(record_backtest(evaluation))
            return {"family": family_id, "backtest_run_id": evaluation["backtest_run_id"]}
        return request

    class ProofGate(shared_stores.SharedReplicationGate):
        def evaluate_candidate(self, request):
            response = super().evaluate_candidate(request)
            result = response.results[0]
            result.details.update(backtest_run_id=request["backtest_run_id"], family_id=request["family"],
                                  out_of_sample_max_drawdown=.02, out_of_sample_round_trips=30,
                                  trial_count=self.get_family_trial_count(request["family"]), mandate_max_drawdown=.1)
            response.to_dict = lambda: {
                "admission_status": "admitted",
                "results": [{"criterion_id": result.criterion_id, "passed": response.passed, "details": result.details}],
            }
            return response

    original_call = research._retrain_call
    entries = {}

    def call(**kw):
        view = original_call(**kw)
        if kw["service"] != "registry":
            return view
        if kw["method"] == "POST":
            posted = kw["body"]
            registry_id, entry = build_strategy_artifact_registry_payload(posted)
            # Model Registry's readback only after matching the persisted producer to this POST.
            owner = research._owned_backtest_binding(entry.producer_run_id, kw["tenant_id"])
            assert owner["artifact_checksum"] == entry.checksum
            assert owner["decision_id"] == entry.evaluation_summary["decision_id"]
            assert owner["evaluation_digest"] == BacktestRunStore.evaluation_digest(posted["backtest_evaluation"])
            assert owner["gate_verdict"]["admission_status"] == "admitted"
            assert posted["replication_proof"]["backtest_run_id"] == entry.producer_run_id
            entry.replication_success = True
            entry.replication_proof = {**posted["replication_proof"], "owner_verified_binding": {
                **owner, "producer_verified": True,
            }}
            entries[registry_id] = RegistryEntry(registry_id=registry_id, owner_tenant=kw["tenant_id"],
                                                 **vars(entry)).to_dict()
        if isinstance(view, dict) and (child_id := view["entry"]["registry_id"]) in entries:
            return {"entry": copy.deepcopy(entries[child_id])}
        return view

    monkeypatch.setattr(executor, "build_gate_request_factory", request_factory)
    monkeypatch.setattr(shared_stores, "SharedReplicationGate", ProofGate)
    monkeypatch.setattr(research, "_retrain_call", call)
    return evaluations


def test_retrain_child_keeps_context_in_registry_and_across_retry(research, world, owners, monkeypatch):
    from services.registry.strategy_artifact import mutate_strategy_artifact

    configure_retrain(research, monkeypatch)
    evaluations = configure_pool_proof(research, monkeypatch)
    run, admitted = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]}, action="retrain")
    assert run["status"] == "completed" and run["outcome"] == "candidate_created", run
    assert len(world.registered) == 1
    posted = next(iter(world.registered.values()))
    # Full registration carries the same validated child and direct-parent/run
    # lineage as the parameter-only Registry mutation endpoint would construct.
    expected = mutate_strategy_artifact(
        world.parent, new_artifact_id=posted["registry_id"],
        new_version=posted["strategy_artifact"]["version"],
        parameter_updates={"entry_z": 1.0},
        source_run_ids=["evd-case", "training-1", "proof-candidate"],
        parent_registry_id=world.parent["artifact_id"],
    )
    assert posted["strategy_artifact"] == expected
    assert posted["artifact_state"] == "candidate"
    assert posted["producer_run_id"] == run["out_of_sample_gate"]["backtest_run_id"]
    assert admitted == [posted["registry_id"]]
    assert posted["evaluation_summary"]["out_of_sample_gate"] == run["out_of_sample_gate"]
    assert posted["metadata"]["persona_id"] == "persona-1"
    assert posted["metadata"]["case_file_id"] == run["evolution_case_file"]["case_file_id"]
    assert posted["metadata"]["addresses_lessons"] == {"lesson_ids": [LESSON]}
    assert run["evolution_children"][posted["registry_id"]] == run["evolution_child_context"]
    assert "addresses_lessons" not in posted["strategy_artifact"]
    retry, readmitted = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]}, action="retrain", attempt="retry")
    assert retry["outcome"] == "candidate_created", retry
    assert retry["evolution_case_file"] == run["evolution_case_file"]
    assert retry["evolution_children"] == run["evolution_children"]
    assert retry["candidate_artifact_id"] == posted["registry_id"]
    assert readmitted == admitted
    assert evaluations == [posted["producer_run_id"]]
    assert sum(method == "POST" for method, _ in world.calls) == 1
    assert len(world.registered) == 1


@pytest.mark.parametrize("updates", [{"symbols": ["2317"]}, {"entry_z": 1000000}])
def test_pool_retrain_full_registration_cannot_bypass_mutation_controls(
    research, world, owners, monkeypatch, updates,
):
    configure_retrain(research, monkeypatch, updates)
    run, admitted = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]}, action="retrain")
    assert run["status"] == "completed" and run["outcome"] == "no_candidate", run
    assert run["outcome_reason"].startswith("retrain_child_invalid:")
    assert not world.registered and not admitted
    assert "out_of_sample_gate" not in run


@pytest.mark.parametrize("action", ["mutate", "retrain"])
def test_pool_child_with_valid_lesson_still_requires_passing_oos_gate(
    research, world, owners, monkeypatch, action,
):
    if action == "retrain":
        configure_retrain(research, monkeypatch)
    world.passes = False
    run, admitted = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]}, action=action)
    assert run["status"] == "completed" and run["outcome"] == "no_candidate", run
    assert run["outcome_reason"] == "children_failed_out_of_sample_gate"
    assert run["evolution_child_context"]["addresses_lessons"] == {"lesson_ids": [LESSON]}
    assert not world.registered and not admitted


def test_service_case_file_excludes_private_and_foreign_persona_memory(research, world, owners, monkeypatch):
    response = owners.routes["/api/memory/retrieve"]
    for persona in ("persona-1", "another-persona"):
        response["hits"].append({"type": "persona", "relevance_score": 1,
            "entry": {"memory_id": f"secret-{persona}", "persona_id": persona,
                      "relevance_scope": "persona_private", "content": {"summary": "private-secret"}}})
    run, _ = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]})
    assert run["outcome"] == "candidate_created", run
    case = run["evolution_case_file"]
    assert case["caller"]["is_subject_persona"] is False
    assert all("secret" not in item["item_id"] for g in case["groups"].values() for item in g["items"])


def test_real_executor_checks_each_child_before_gate_or_registration(world, owners):
    case = executor.compose_member_case_file(world.parent, params={"pool_member": {"persona_id": "persona-1"}},
        tenant_id=TENANT, decision_id="direct", parent_registry_ref=world.parent["artifact_id"])

    class Gate:
        def get_family_total_trial_count(self, _): return 0
        def get_family_trial_count(self, _): return 0
        def evaluate_candidate(self, _): pytest.fail("invalid child reached the gate")

    original = copy.deepcopy(case)

    def tamper(_child, supplied_case):
        supplied_case["groups"]["lessons"]["items"].append({"item_id": "forged"})
        return {"lesson_ids": ["forged"]}

    for proposal, reason in ((None, "addresses_lessons_missing"), (tamper, "addresses_lessons_unknown_citation")):
        with pytest.raises(executor.ExecutorRefusal, match=reason):
            executor.execute_mutate(world.parent, decision_id="direct", family_id=world.parent["strategy_id"],
                gate=Gate(), request_factory=lambda _: pytest.fail("invalid child backtested"),
                register_child=lambda *_: pytest.fail("invalid child registered"), case_file=case,
                declare_lessons=proposal)
    assert case == original


# ---- RC2: the same issued read-only identity drives the evolution executor ---------------------------------

@pytest.fixture()
def issued_identity(monkeypatch, tmp_path, owners):
    import os
    from scripts.issue_dev_paper_principals import issue_environment
    from services.knowledge import case_file as cf
    from services.runtime_auth_inbound import _verify_jwt_hs256

    secret, issuer, audience = "evolution-case-file-secret-0123456789abcdef", "evo-issuer", "evo-audience"
    issued = issue_environment({
        "PANTHEON_ENV": "dev", "PANTHEON_DEV_BFF_TENANT_ID": TENANT, "PANTHEON_DEV_PAPER_PRINCIPALS_AUTHORIZED": "true",
        "PANTHEON_DEV_BFF_JWT_SECRET": secret, "PANTHEON_DEV_BFF_JWT_ISSUER": issuer, "PANTHEON_DEV_BFF_JWT_AUDIENCE": audience})
    files = {"REGISTRY": "RESEARCH_CASE_FILE_REGISTRY_READ_TOKEN", "PERSONA": "RESEARCH_CASE_FILE_PERSONA_POOL_READ_TOKEN",
             "MEMORY": "RESEARCH_CASE_FILE_MEMORY_READ_TOKEN"}
    # RD-CASE-FILE-SEARCH-GRANT-20261208: the research demand Search reader is now issued, but it is mounted to the
    # research demand composition only; the evolution executor keeps no default Search credential.
    assert "RESEARCH_CASE_FILE_SEARCH_READ_TOKEN" in issued
    monkeypatch.delenv("PANTHEON_SEARCH_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("PANTHEON_SEARCH_SERVICE_TOKEN_FILE", raising=False)
    for owner, variable in files.items():
        path = tmp_path / variable
        path.write_text(issued[variable])
        os.chmod(path, 0o600)
        monkeypatch.setenv(f"PANTHEON_{owner}_SERVICE_TOKEN_FILE", str(path))
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ID", issued["RESEARCH_CASE_FILE_ACTOR_ID"])
    monkeypatch.setenv("RESEARCH_CASE_FILE_ACTOR_ROLES", issued["RESEARCH_CASE_FILE_ACTOR_ROLES"])
    seen, original = [], cf.http_json

    def verifying(endpoint, path, *, tenant_id, **kwargs):
        token = (endpoint.token if endpoint else "") or ""
        if not token:
            raise cf.OwnerUnavailable("http_401:credential_missing")
        claims = _verify_jwt_hs256(token, secret=secret, issuer=issuer, audience=audience)
        if tenant_id not in claims["allowed_tenants"]:
            raise cf.OwnerUnavailable("http_403:tenant_denied")
        seen.append((path.split("/")[2], claims["sub"], tuple(claims["roles"]), claims["scope"]))
        return original(endpoint, path, tenant_id=tenant_id, **kwargs)

    monkeypatch.setattr(cf, "http_json", verifying)
    return issued, tmp_path, seen


def test_evolution_executor_composes_with_the_issued_read_only_identity(research, world, issued_identity, monkeypatch):
    issued, _, seen = issued_identity
    run, _ = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]})
    # No write-free search role exists, so no search credential is issued: the evidence group is unavailable and the
    # executor keeps its existing refusal shape instead of fabricating evidence.
    assert run["outcome"] == "no_candidate", run
    assert run["outcome_reason"].startswith("case_file_unavailable:evidence:search_gateway:"), run["outcome_reason"]
    assert run["evolution_case_file"]["caller"]["actor_id"] == issued["RESEARCH_CASE_FILE_ACTOR_ID"]
    assert {owner for owner, *_ in seen} >= {"registry", "personas", "memory"}
    assert "search" not in {owner for owner, *_ in seen}
    for _, subject, roles, scope in seen:
        assert subject.startswith("pantheon-dev-research-case-file-") and scope == "pantheon:dev-owner-read"
        assert not {"service", "operator", "admin", "registry-writer", "consultation-svc"} & set(roles)


def test_evolution_refusal_reasons_are_unchanged_when_a_credential_is_missing(research, world, issued_identity, monkeypatch):
    _, directory, _ = issued_identity
    (directory / "RESEARCH_CASE_FILE_MEMORY_READ_TOKEN").unlink()
    run, _ = dispatch(research, world, monkeypatch, {"none_applicable": True, "reason": "No lessons"})
    assert run["outcome"] == "no_candidate", run
    assert run["outcome_reason"].startswith("case_file_unavailable:")  # same refusal shape as an unreadable memory owner
    assert run["evolution_case_file"]["groups"]["lessons"]["status"] == "unavailable"
    assert not world.registered


def test_evolution_case_file_search_carries_decision_type_and_owned_decision_id(research, world, owners, monkeypatch):
    """RETRIEVAL-CASE-FILE-QUERY-ATTRIBUTION-20261130: real dispatch -> composer -> Search body over owner HTTP."""
    run, _ = dispatch(research, world, monkeypatch, {"lesson_ids": [LESSON]}, decision="evd-attr-1")
    assert run["status"] == "completed", run
    searches = [c for c in owners.calls if c[0] == "POST" and c[1].startswith("/api/search/v2/query")]
    assert len(searches) == 1 and searches[0][2] == TENANT
    body = searches[0][3]
    assert body["caller_decision_type"] == "evolution_proposal"
    assert body["source_event_id"] == "evd-attr-1"
    assert body["request_id"] == "case-file-evd-attr-1" and body["retrieval_mode"] == "hybrid"


def _cf_groups(evidence):
    empty = {"status": "empty", "items": [], "truncated": False, "unavailable": []}
    return {"groups": {"facts": dict(empty), "similar_history": dict(empty), "lessons": dict(empty),
                       "evidence": evidence}}


def test_no_question_evidence_is_not_a_refusal_but_a_search_failure_still_is():
    no_question = {"status": "empty", "reason": "no_question", "items": [], "truncated": False, "unavailable": [],
                   "question": {"version": "evidence_question.v1", "missing": ["underlying", "mechanism"]}}
    executor.validate_case_file_availability(_cf_groups(no_question))  # does not raise
    failed = {"status": "unavailable", "reason": "search_gateway:timeout", "items": [], "truncated": False,
              "unavailable": [{"owner": "search_gateway", "reason": "timeout"}]}
    with pytest.raises(executor.ExecutorRefusal) as err:
        executor.validate_case_file_availability(_cf_groups(failed))
    assert "case_file_unavailable:evidence:search_gateway:timeout" in str(err.value)
