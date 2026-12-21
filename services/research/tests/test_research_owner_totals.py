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


@pytest.mark.parametrize("change", ["omit", "replace", "reparent", "stamp"])
def test_legacy_run_projection_cannot_lose_or_reassign_a_source_record(owner, change):
    module, client = owner
    project = module._source_rows

    def altered(records):
        rows = project(records)
        if change == "omit":
            return rows[1:]
        if change == "replace":
            return [rows[1], *rows[1:]]
        if change == "reparent":
            return [dict(rows[0], task_id="other"), dict(rows[1], task_id="mine"), rows[2]]
        return [dict(rows[0], tenant_id="t1"), *rows[1:]]

    with patch.object(module, "_source_rows", altered):
        response = client.get(BASE + "runs")
    assert response.status_code == 503
    assert response.json() == {"detail": "Incomplete research source read"}


def test_same_size_collector_projection_cannot_change_tenant(owner):
    module, client = owner
    with patch.object(module, "_list_collector_query_plan_tasks",
                      lambda plans: [dict(plans[0], tenant_id="t2")]):
        assert client.get(BASE + "tasks").status_code == 503


@pytest.mark.parametrize("section", ["tasks", "runs"])
def test_concurrent_replacement_only_changes_next_read(owner, section):
    module, client = owner
    path = getattr(module.store, section + "_path")
    project = module._source_rows

    def after_read(records):
        replacement = path.with_suffix(".new")
        replacement.write_text("{}")
        replacement.replace(path)
        return project(records)

    with patch.object(module, "_source_rows", after_read), patch.object(
        module.store, "_load_map", wraps=module.store._load_map
    ) as load:
        response = client.get(BASE + section)
        load.assert_called_once_with(path)
    assert response.status_code == 200
    assert len(response.json()) == (4 if section == "tasks" else 3)
    assert len(client.get(BASE + section).json()) == (1 if section == "tasks" else 0)
