"""Read fresh Alpha owner evidence through Research, the board and the export check."""
import json
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from scripts.verify_research_alpha_owner_reads import Check
from services.control_plane.bff.console_gap.alpha_factory import create_alpha_factory_router
from services.registry.service import _strategy_spec_checksum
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

    def transport(method, path, body):
        response = env.research_client.request(method, path, json=body)
        response.raise_for_status()
        return response.json()

    authority = ResearchAuthorityHttpClient("http://research", actor_id="alpha-revalidation-worker",
                                            transport=transport)
    queue, worker = _worker(env.data_dir, authority)
    payload = _queue_payload()
    spec = _strategy_spec()
    dataset = _recorded_dataset()
    spec["market_scope"].update(symbols=["2330"], venues=["TWSE"])
    spec["data_dependencies"][0]["ref"] = dataset["dataset_id"]
    spec["strategy_artifact"] = vectorbt_adapter.build_canonical_tw_strategy_artifact(
        strategy_id=spec["strategy_id"], symbols=["2330"])
    spec["backtest_dataset"] = dataset
    payload["checksum"] = _strategy_spec_checksum(spec)
    entry = _registry_entry(payload, spec)
    monkeypatch.setattr(worker, "_fetch_strategy_spec_entry", lambda _: entry)
    monkeypatch.setattr(env.research, "_retrain_call", lambda **kw: {"entry": entry})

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
    row, = check_alpha(env.research_client, env.registry_headers(TENANT), passes=int(not reject))
    assert row["queue_status"] == ("rejected" if reject else "completed")
