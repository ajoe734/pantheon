"""Source completeness on the existing unfiltered reads, without a new read grant."""
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from services.research.tests.test_query_plan import NOW, QueryPlanStore, demand
from services.research.tests.test_research_orchestrator_http_service import _load_service_module

BASE = "/api/research-orchestrator/"


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path / "alpha"))
    module = _load_service_module(data_dir=str(tmp_path))
    module.query_plan_store = QueryPlanStore(tmp_path / "plans.json", now=lambda: NOW)
    module.query_plan_store.refresh("t1", [demand()])
    module.store.put_task({"task_id": "mine", "constraints": {"tenant_id": "t1"}})
    module.store.put_task({"task_id": "other", "tenant_id": "t2"})
    module.store.put_task({"task_id": "unknown", "constraints": {}})
    module.store.put_run({"run_id": "legacy", "task_id": "mine", "tenant_id": None})
    module.store.put_run({"run_id": "foreign", "task_id": "other"})
    module.store.put_run({"run_id": "stamped", "task_id": "mine", "tenant_id": "t1"})
    return module, TestClient(module.app)


@pytest.mark.parametrize("section", ["tasks", "runs"])
def test_unfiltered_read_cannot_drop_a_non_record_from_the_source_map(owner, section):
    module, client = owner
    path = getattr(module.store, section + "_path")
    path.write_text(json.dumps({**json.loads(path.read_text()), "lost": None}))
    response = client.get(BASE + section)
    assert response.status_code == 503
    assert response.json() == {"detail": "Incomplete research source read"}


def test_missing_collector_projection_fails_even_with_valid_ordinary_tasks(owner):
    module, client = owner
    with patch.object(module, "_list_collector_query_plan_tasks", return_value=[]):
        response = client.get(BASE + "tasks")
    assert response.status_code == 503
    assert response.json() == {"detail": "Incomplete research source read"}


def test_unfiltered_arrays_retain_unscoped_tasks_and_unstamped_runs_without_counts(owner):
    module, client = owner
    headers = {"X-Tenant-Id": "t1"}
    tasks = client.get(BASE + "tasks", headers=headers)
    assert [r["task_id"] for r in tasks.json()] == [
        "mine", "other", "unknown", module.query_plan_store.list_tasks()[0]["task_id"]]
    with patch.object(module.store, "list_tasks", side_effect=AssertionError("additional read")):
        runs = client.get(BASE + "runs", headers=headers)
    assert {r["run_id"]: r.get("tenant_id") for r in runs.json()} == {
        "legacy": None, "foreign": None, "stamped": "t1"}
    for response in (tasks, runs):
        assert "x-total-count" not in response.headers and "x-export-total" not in response.headers
