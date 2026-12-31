"""Read fresh Alpha owner evidence through Research, the board and the export check."""
from http.client import HTTPResponse, IncompleteRead
import io
import json
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from scripts.verify_research_alpha_owner_reads import Check
from services.control_plane.bff.console_gap.alpha_factory import create_alpha_factory_router
from services.registry.models import RegistryEntry
from services.registry.service import _strategy_spec_checksum, get_registry_service
from services.research.alpha_replication.test_revalidation_worker import (
    _queue_payload, _registry_entry, _strategy_spec, _worker,
)
from services.research.experiment_orchestrator.authority import ResearchAuthorityHttpClient
from services.research.tests.test_candidate_registration import (
    OwnerEnvironment, _governed_passing_evaluation_for_artifact, _recorded_dataset,
)
from services.research.vectorbt.adapter import vectorbt_adapter

BASE = "/api/research-orchestrator/"
ENTRIES = BASE + "alpha-replication/entries"
NOW = "2026-12-26T12:00:00Z"
TENANT = "tenant-a"


def check_alpha(client, headers, *, passes, documents=0):
    tenant = headers["X-Tenant-Id"]
    entries = client.get(ENTRIES, headers=headers)
    assert entries.status_code == 200
    runs = client.get(BASE + "runs", headers=headers)
    assert runs.status_code == 200

    def owner_get(url, *, auth_header, tenant_id):
        assert tenant_id == tenant and auth_header == headers["Authorization"]
        if urlsplit(url).path in (ENTRIES, BASE + "runs"):
            response = client.get(url, headers=headers)
            return response.status_code, response.json()
        return 404, {}

    app = FastAPI()
    app.include_router(create_alpha_factory_router(
        extract_identity=lambda _: None, require_read_role=lambda _: None,
        utc_now=lambda: NOW, http_get=owner_get, orchestrator_url_resolver=lambda: "http://research",
    ))
    board = TestClient(app)

    def capture(response, **params):
        return {"tenant_id": tenant, "http_status": response.status_code, "request": params,
                "captured_at": NOW, "body": response.json()}

    pages = []
    for page in range(1, 101):
        params = {"page": page, "page_size": 1}
        response = board.get("/bff/alpha-factory", headers=headers, params=params)
        pages.append(capture(response, **params))
        if not response.json()["page_info"]["next_page_token"]:
            break
    check = Check(tenant)
    check.alpha({"entries": dict(capture(entries), total=int(entries.headers["X-Total-Count"])),
                 "alpha_pages": pages}, runs.json())
    data = pages[0]["body"]["data"]
    assert (len(data["replicated"]), len(data["document_checked"])) == (passes, documents)
    assert check.failures == ([] if passes else ["alpha.empty_sample"])
    for entry in entries.json():
        if entry["admission_id"] in {card["id"] for card in data["replicated"]}:
            assert entry["replication_gate"] == {"passed": True}
        else:
            assert "replication_gate" not in entry
    return entries.json()


def produce_experiment(tmp_path, monkeypatch, *, reject=False):
    """Use the worker and HTTP authority with isolated Registry and protocol replay."""
    env = OwnerEnvironment(tmp_path, monkeypatch)

    def transport(method, path, body, *, headers=None):
        response = env.research_client.request(method, path, json=body, headers=headers)
        response.raise_for_status()
        return response.json()

    authority = ResearchAuthorityHttpClient(
        "http://research",
        actor_id="alpha-revalidation-worker",
        transport=transport,
        auth_token=env.registry_headers(TENANT)["Authorization"],
        tenant_id=TENANT,
    )
    queue, worker = _worker(env.data_dir, authority)
    payload = _queue_payload()
    spec = _strategy_spec()
    dataset = dict(_recorded_dataset(), strategy_id=spec["strategy_id"])
    spec["market_scope"].update(symbols=["2330"], venues=["TWSE"])
    spec["data_dependencies"][0]["ref"] = dataset["dataset_id"]
    spec["strategy_artifact"] = vectorbt_adapter.build_canonical_tw_strategy_artifact(
        strategy_id=spec["strategy_id"], symbols=["2330"])
    spec["backtest_dataset"] = dataset
    payload["checksum"] = _strategy_spec_checksum(spec)
    entry = dict(_registry_entry(payload, spec), owner_tenant=TENANT,
                 storage_ref={"backend": "inline", "path": "$.entry.metadata.strategy_spec"})
    get_registry_service().store.put(RegistryEntry.from_dict(entry))
    monkeypatch.setattr(worker, "_fetch_strategy_spec_entry", lambda _: entry)

    def protocol(*, strategy_artifact, dataset, run_id):
        evaluation = _governed_passing_evaluation_for_artifact(strategy_artifact, dataset, run_id=run_id)
        evaluation["artifact_ref"] = f"vectorbt://backtest-runs/{run_id}"
        if reject:
            evaluation["out_of_sample"]["sharpe_ratio"] = -1.0
        return evaluation

    monkeypatch.setattr(vectorbt_adapter, "run_replication_backtest_protocol", protocol)
    env.research.alpha_replication_admission_store.create_admission(payload)
    queue.enqueue(payload)
    result = worker.run_once(tenant_id=TENANT)
    assert not result["errors"], result["errors"]
    run, = env.research.store.list_runs()
    gate = run["parameters"]["experiment_run"]["metadata"]["replication_gate"]
    assert "passed" not in gate
    assert gate["replication_status"] == ("failed" if reject else "passed")
    return env


@pytest.mark.parametrize("reject", [False, True])
def test_worker_authority_to_board_and_export(tmp_path, monkeypatch, reject):
    env = produce_experiment(tmp_path, monkeypatch, reject=reject)
    monkeypatch.setattr(env.research, "_retrain_call", env.owner_call)
    row, = check_alpha(env.research_client, env.registry_headers(TENANT), passes=int(not reject))
    assert row["queue_status"] == ("rejected" if reject else "completed")


def test_truncated_registry_read_withholds_only_alpha_proof(tmp_path, monkeypatch):
    env = produce_experiment(tmp_path, monkeypatch)
    headers = env.registry_headers(TENANT)
    path = "/api/registry/strategy-specs/" + _queue_payload()["strategy_spec_id"]
    monkeypatch.setenv("PANTHEON_REGISTRY_URL", "http://registry.test")
    monkeypatch.delenv("RESEARCH_REGISTRY_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.setenv("RESEARCH_REGISTRY_SERVICE_TOKEN", headers["Authorization"])

    def registry_response(request, *, timeout):
        assert request.get_method() == "GET" and request.full_url == "http://registry.test" + path
        assert 0 < timeout <= 1
        result = env.registry_client.get(path, headers=dict(request.header_items()))
        assert result.status_code == 200
        body = result.content
        # Let the real HTTPResponse.read detect EOF before the declared length.
        framing = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(framing + (body[:-5] if truncate else body))
        response = HTTPResponse(sock)
        response.begin()
        return response

    truncate = False
    with patch("urllib.request.urlopen", side_effect=registry_response) as opened:
        proven, = check_alpha(env.research_client, headers, passes=1)
        truncate = True
        opened.reset_mock()
        unproven, = check_alpha(env.research_client, headers, passes=0, documents=1)
        assert opened.call_count == 2  # One GET each for the owner capture and board.
        assert unproven == {k: v for k, v in proven.items() if k != "replication_gate"}
        with pytest.raises(IncompleteRead):
            env.research._retrain_call(
                step="family_state", service="registry", method="GET", tenant_id=TENANT,
                token_variable="RESEARCH_REGISTRY_SERVICE_TOKEN", timeout=1,
                url="http://registry.test" + path,
            )


def test_wrong_identity_or_incomplete_proof_cannot_be_replayed(tmp_path, monkeypatch):
    env = produce_experiment(tmp_path, monkeypatch)
    module = env.research
    headers = env.registry_headers(TENANT)
    runs, tasks = module.store.run_snapshot(), module.store.task_snapshot()
    monkeypatch.setattr(module.store, "run_snapshot", lambda: runs)
    monkeypatch.setattr(module.store, "task_snapshot", lambda: tasks)
    queue, = module.alpha_replication_queue.list_all()
    monkeypatch.setattr(module.alpha_replication_queue, "list_all", lambda: [queue])
    run, = runs.values()
    task, = tasks.values()
    constraints = task["constraints"]
    params = run["parameters"]
    inner = params["experiment_run"]
    meta = inner["metadata"]
    gate = meta["replication_gate"]
    details = next(r for r in gate["results"] if r["criterion_id"] == "real_backtest_validation")
    registry = env.registry_client.get(
        "/api/registry/strategy-specs/" + queue["strategy_spec_id"], headers=headers
    ).json()["entry"]
    monkeypatch.setattr(module, "_retrain_call", lambda **kw: {"entry": registry})

    def refused(label):
        response = env.research_client.get(ENTRIES, headers=headers)
        assert response.status_code == 200 and response.headers["X-Total-Count"] == "1"
        assert "replication_gate" not in response.json()[0], label

    for row, key, bad in (
        (queue, "checksum", "different"), (queue, "admission_id", "foreign"),
        (queue, "approval_decision_id", "other"), (queue, "replay_count", 1),
        (queue, "authority_run_ids", [run["run_id"], "stale"]),
        (queue, "experiment_run_ids", [run["run_id"]]),
        (task, "tenantId", "other"), (task, "task_id", "moved"),
        (constraints, "tenant_id", "other"), (constraints, "strategy_spec_checksum", "other"),
        (constraints["experiment_task"], "strategy_spec_id", "other"),
        (constraints["experiment_task"]["metadata"], "approver", "other"),
        (run, "tenant_id", "other"), (run, "created_by", "operator"),
        (run, "task_id", "other"), (run, "run_id", "other"), (run, "status", "failed"),
        (params, "record_type", "Manual"), (params, "producer_backend", "stub"),
        (params, "tenant_id", "other"), (params, "approval_decision_id", "other"),
        (inner, "backend_id", "manual"), (inner, "run_id", "other"),
        (inner, "task_id", "other"), (inner, "tenant_id", "other"),
        (inner, "strategy_spec_id", "other"), (inner, "dataset_version_id", "other"),
        (meta, "strategy_spec_checksum", "other"), (meta, "dispatch_mode", "manual"),
        (meta, "exploratory_only", True), (meta, "synthetic_data", True), (meta, "replay_count", 1),
        (meta, "backtest_run_id", "other"), (meta, "replication_gate", {"passed": True}),
        (gate, "candidate_id", run["run_id"]), (gate["metadata"], "source_task_id", task["task_id"]),
        (gate, "admission_status", "rejected"), (gate, "replication_status", "failed"),
        (gate, "results", gate["results"] + [details]), (details, "passed", 1),
        (details["details"], "failed_checks", ["insufficient_history"]),
        (details["details"], "checks", {"made_up": True}),
        (registry, "registry_id", "sibling"), (registry, "owner_tenant", "other"),
        (registry["metadata"]["strategy_spec"], "skip_backtest", True),
    ):
        with monkeypatch.context() as change:
            change.setitem(row, key, bad)
            refused(key)
    check_alpha(env.research_client, headers, passes=1)
    path = env.data_dir / "backtest_runs.json"
    original = path.read_text()
    for key, bad in (("status", "failed"), ("artifact_checksum", "other"), ("evaluation_digest", ""),
                     ("dataset_id", "other"), ("source_dataset_refs", ["fixture:daily"])):
        records = json.loads(original)
        records[meta["backtest_run_id"]][key] = bad
        path.write_text(json.dumps(records))
        refused(key)
    path.write_text(original)
    (env.data_dir / "alpha_revalidation_loop_records.json").write_text("{}")
    check_alpha(env.research_client, headers, passes=0, documents=1)


def test_legacy_completed_documents_have_no_market_proof(tmp_path, monkeypatch):
    """Four admissions, nine scoped authority records with admitted/passed document checks."""
    env = produce_experiment(tmp_path, monkeypatch)
    module = env.research
    authority, = module.store.list_runs()
    meta = authority["parameters"]["experiment_run"]["metadata"]
    gate = meta["replication_gate"]
    gate["results"] = [r for r in gate["results"] if r["criterion_id"] not in
                       ("mechanism_stage", "real_backtest_validation")]
    assert len(gate["results"]) == 8
    gate["metadata"].pop("backtest_summary")
    for key in ("backtest_run_id", "backtest_summary", "promotion_request", "promotion_gate_entry"):
        meta.pop(key)
    module.store.put_run(authority)
    for i in range(8):
        rid = f"rrun-legacy-{i}"
        module.store.put_run(dict(authority, run_id=rid, id=rid))
    queue, = module.alpha_replication_queue.list_all()
    entries = [queue]
    for i in range(3):
        payload = _queue_payload(strategy_spec_id=f"spec-{i}")
        module.alpha_replication_admission_store.create_admission(payload)
        entries.append(dict(queue, **payload, authority_run_ids=[f"rrun-legacy-{i}"],
                            experiment_run_ids=[f"erun-legacy-{i}"]))
    module.alpha_replication_queue._rewrite_durable(entries)
    monkeypatch.setattr(module, "_retrain_call", lambda **kw: pytest.fail("legacy rows need no Registry read"))
    with patch.object(module.store, "task_snapshot", wraps=module.store.task_snapshot) as tasks, \
            patch.object(module.store, "run_snapshot", wraps=module.store.run_snapshot) as runs:
        response = env.research_client.get(ENTRIES, headers=env.registry_headers(TENANT))
        assert response.status_code == 200 and response.headers["X-Total-Count"] == "4"
        tasks.assert_called_once_with()
        runs.assert_called_once_with()
    check_alpha(env.research_client, env.registry_headers(TENANT), passes=0, documents=4)


def check_template_provenance(env, headers, demand, monkeypatch):
    """Keep the real approval, altering one read at a time, without touching pool decisions."""
    module = env.research
    tenant = headers["X-Tenant-Id"]
    check_alpha(env.research_client, headers, passes=1)
    attempts = demand["discovery"]["template_search"]["attempts"]
    artifact_id, = attempts
    receipt = attempts[artifact_id]
    reg = receipt["registration"]
    view = env.registry_client.get(f"/api/registry/strategy-artifacts/{artifact_id}",
                                   headers=env.registry_headers(tenant)).json()
    entry = view["entry"]
    queue, = module.alpha_replication_queue.list_all()
    with monkeypatch.context() as scoped:
        scoped.setattr(module.research_demand_store, "list", lambda _: [demand])
        scoped.setattr(module.alpha_replication_queue, "list_all", lambda: [queue])
        scoped.setattr(module, "_retrain_call", lambda **kw: view)
        for row, key, value in (
            (reg, "baseline_key", "other"), (reg, "tenant_id", "foreign"),
            (reg, "approval_decision_id", "other"), (reg, "admission_id", "other"),
            (reg, "backtest_run_id", "other"), (reg, "paper_only", 1),
            (receipt, "persona_id", "sibling"), (receipt, "gate", {"passed": True}),
            (receipt["gate"], "candidate_id", "other"),
            (receipt["gate"]["metadata"], "source_task_id", "other"),
            (queue, "experiment_task_id", "other"), (queue, "authority_run_ids", ["other"]),
            (entry, "registry_id", "other"), (entry, "artifact_state", "retired"),
            (entry, "owner_tenant", "other"), (entry, "producer_run_id", "other"),
            (entry["replication_proof"]["owner_verified_binding"], "producer_verified", False),
            (entry["replication_proof"]["owner_verified_binding"], "evaluation_digest", "sha256:other"),
            (entry["evaluation_summary"], "fill_convention", "legacy"),
        ):
            with monkeypatch.context() as change:
                change.setitem(row, key, value)
                response = env.research_client.get(ENTRIES, headers=headers)
                assert response.status_code == 200 and response.headers["X-Total-Count"] == "1"
                assert "replication_gate" not in response.json()[0], key
        scoped.setattr(module.alpha_replication_queue, "list_all", lambda: [])
        row, = check_alpha(env.research_client, headers, passes=0)
        assert row["queue_status"] is None
        scoped.setattr(module.alpha_replication_admission_store, "tenant_snapshot", lambda _: (set(), []))
        check_alpha(env.research_client, headers, passes=0, documents=1)
