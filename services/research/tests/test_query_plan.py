from __future__ import annotations

import copy
import importlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from services.research import query_plan as qp
from services.research.query_plan import QueryPlanError, QueryPlanStore, build_proposal, project_query_plan_task
from services.research.research_demand import ResearchDemandStore
from services.research.tests.test_research_demand import BODY
from services.research.tests.test_research_orchestrator_http_service import _load_service_module

NOW = datetime(2026, 11, 13, tzinfo=timezone.utc)


def demand(**extra):
    return dict(tenant_id="t1", demand_id="d1", status="open", mandate="Taiwan momentum", missing_datasets=["tw-margin-balance"],
                expires_at=(NOW + timedelta(days=20)).isoformat(), **extra)


def test_proposal_uses_only_open_tenant_demand_fields_and_the_fixed_vocabulary():
    row = demand()
    row.update(fetched_text="quality volatility liquidity", model_output="monthly revenue", tried_families=["value"])
    excluded = [dict(row, tenant_id="other"), dict(row, status="satisfied"), dict(row, expires_at=NOW.isoformat())]
    p = build_proposal("t1", [row, *excluded], now=NOW)
    assert set(p["matched_terms"]) == {"Taiwan", "momentum", "margin balance"}
    assert p["demand_ids"] == ["d1"] and p["paper_only"]
    assert all(set(change["after"]) <= set(json.loads(qp.QUERY_VOCABULARY_PATH.read_text())["terms"]) for change in p["changes"].values())
    assert build_proposal("t1", excluded, now=NOW) is None
    unknown = dict(row, mandate="devalue-untrusted", missing_datasets=[])
    assert build_proposal("t1", [unknown], now=NOW)["status"] == "no_change"


def test_exact_diff_applies_only_query_terms_and_never_modifies_source_policy(tmp_path):
    original = qp.FETCH_POLICY_PATH.read_bytes()
    p = build_proposal("t1", [demand()], now=NOW)
    policy = json.loads(original)
    candidate = copy.deepcopy(policy)
    for op in p["json_patch"]:
        _, _, sid, field = op["path"].split("/")
        assert sid in qp.QUERY_SOURCE_IDS and field == "query_terms"
        if op["op"] == "test":
            assert candidate["sources"][sid][field] == op["value"]
        else:
            candidate["sources"][sid][field] = op["value"]
    target = tmp_path / "deploy/collector/fetch-policy.json"
    target.parent.mkdir(parents=True)
    target.write_bytes(original)
    applied = subprocess.run(["git", "apply", "--unsafe-paths", "-"], input=p["fetch_policy_diff"], text=True, cwd=tmp_path,
                             capture_output=True, timeout=10)
    assert applied.returncode == 0, applied.stderr
    assert json.loads(target.read_bytes()) == candidate
    assert qp.FETCH_POLICY_PATH.read_bytes() == original
    for sid in policy["sources"]:
        if sid not in qp.QUERY_SOURCE_IDS:
            assert policy["sources"][sid] == candidate["sources"][sid]


def test_weekly_revision_is_idempotent_tenant_scoped_and_survives_restart(tmp_path):
    clock = [NOW]
    path = tmp_path / "plans.json"
    s = QueryPlanStore(path, now=lambda: clock[0])
    a = s.refresh("t1", [demand()])
    assert QueryPlanStore(path, now=lambda: clock[0]).refresh("t1", [demand()]) == a
    b = s.refresh("t1", [dict(demand(), mandate="Taiwan value")])
    assert b["task_id"] == a["task_id"] and b["query_plan"]["revision"] == 2
    clock[0] += timedelta(days=7)
    c = s.refresh("t1", [demand()])
    assert c["task_id"] != a["task_id"] and c["query_plan"]["revision"] == 1
    assert s.refresh("other", [demand()]) is None
    assert len(s.list_tasks()) == 2


def test_research_and_collector_read_exactly_one_shared_vocabulary(monkeypatch):
    monkeypatch.syspath_prepend(str(qp.COLLECTOR_DIR))
    config = importlib.import_module("collector_stack.config")
    assert config.QUERY_VOCABULARY_PATH.resolve() == qp.QUERY_VOCABULARY_PATH.resolve()
    reads = []
    original_open = Path.open
    def tracked(path, *args, **kwargs):
        if path.name == "query_vocabulary.json":
            reads.append(path.resolve())
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", tracked)
    collector_terms = config.load_query_vocabulary()
    plan_terms = qp._read_inputs()[0]
    assert collector_terms == plan_terms
    assert reads == [qp.QUERY_VOCABULARY_PATH.resolve()] * 2
    monkeypatch.setattr(qp, "QUERY_VOCABULARY_PATH", qp.COLLECTOR_DIR / "missing-vocabulary.json")
    with pytest.raises(QueryPlanError):
        build_proposal("t1", [demand()], now=NOW)


def test_persona_cycle_real_research_http_entry_produces_read_only_weekly_task(tmp_path, monkeypatch):
    # Real PoolAutonomyCycle and HttpPoolCyclePorts demand calls enter the actual
    # research HTTP handlers. Pool/registry/memory owner reads are fixtures only.
    from services.persona.pool_autonomy_cycle import PoolAutonomyCycle
    from services.persona.test_pool_autonomy_cycle import Ports, pool, LOW
    from services.research.tests.test_persona_demand_routes_auth import _cycle_headers, SECRET, TENANT
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", SECRET)
    module = _load_service_module(data_dir=str(tmp_path))
    module.research_demand_store = ResearchDemandStore(tmp_path / "demands.json", now=lambda: NOW)
    module.query_plan_store = QueryPlanStore(tmp_path / "plans.json", now=lambda: NOW)
    client = TestClient(module.app)
    headers = _cycle_headers()
    calls = []
    class OwnerPorts(Ports):
        def reconcile_demands(self, persona, members):
            calls.append("reconcile")
            response = client.post("/api/research/persona-demands/reconcile", headers=headers,
                                   json={"persona_id": persona["persona_id"], "members": members})
            assert response.status_code == 200, response.text
            return response.json()["demands"]
        def open_demand(self, persona, body):
            calls.append("open")
            response = client.post("/api/research/persona-demands", headers=headers, json=body)
            assert response.status_code == 201, response.text
            return response.json()
    persona = {"persona_id": "p1", "tenant_id": TENANT, "mandate": "Taiwan momentum", "required_data_sources": ["tw-margin-balance"]}
    cycle = PoolAutonomyCycle(OwnerPorts(), now=lambda: NOW.isoformat())
    result = cycle.run(persona, {"pool": pool(), "pool_health": LOW, "unavailable": []}, "cycle-1")
    assert result["status"] == "completed", repr(result)
    assert "open" in calls and "reconcile" in calls
    items = client.get("/api/research-orchestrator/tasks").json()
    assert len(items) == 1 and items[0]["query_plan"]["matched_terms"]
    task_id = items[0]["task_id"]
    assert client.get(f"/api/research-orchestrator/tasks/{task_id}").json() == items[0]
    assert client.post(f"/api/research-orchestrator/tasks/{task_id}/runs", json={"adapter": "stub"}).status_code == 404
    assert client.post("/api/research/persona-demands/reconcile").status_code in (401, 403)
    # Same-week daily run is idempotent; next week's cycle emits a new proposal.
    cycle.run(persona, {"pool": pool(), "pool_health": LOW, "unavailable": []}, "cycle-2")
    assert client.get("/api/research-orchestrator/tasks").json() == items
    module.query_plan_store._now = lambda: NOW + timedelta(days=7)
    cycle.run(persona, {"pool": pool(), "pool_health": LOW, "unavailable": []}, "cycle-3")
    assert len(client.get("/api/research-orchestrator/tasks").json()) == 2


def test_final_demand_satisfied_or_expired_withdraws_proposal_and_keeps_history(tmp_path):
    clock = [NOW]
    path = tmp_path / "plans.json"
    s = QueryPlanStore(path, now=lambda: clock[0])
    other = s.refresh("other", [dict(demand(), tenant_id="other", demand_id="o1")])
    a = s.refresh("t1", [demand()])
    assert a["status"] == "proposed" and a["query_plan"]["fetch_policy_diff"]
    for rows in ([], [dict(demand(), status="satisfied")], [dict(demand(), expires_at=NOW.isoformat())]):
        s2 = QueryPlanStore(path, now=lambda: clock[0])
        w = s2.refresh("t1", rows)
        assert w["task_id"] == a["task_id"] and w["status"] == "no_change"
        plan = w["query_plan"]
        assert plan["demand_ids"] == [] and plan["json_patch"] == [] and plan["fetch_policy_diff"] == "" and plan["changes"] == {}
        assert w["source_refs"] == [] and plan["revision"] == 2
        assert w["history"][0]["demand_ids"] == ["d1"] and w["history"][0]["fetch_policy_diff"]
        # idempotent across restart
        assert QueryPlanStore(path, now=lambda: clock[0]).refresh("t1", rows) == w
    assert s.get_task(other["task_id"]) == other  # tenant isolation
    # a new demand re-proposes in the same week
    c = s.refresh("t1", [demand()])
    assert c["status"] == "proposed" and c["query_plan"]["revision"] == 3


@pytest.mark.parametrize("how", ["satisfied", "expired"])
def test_http_final_demand_closure_withdraws_task_readback(tmp_path, monkeypatch, how):
    from services.research.tests.test_research_demand import BODY
    from services.research.tests.test_persona_demand_routes_auth import _cycle_headers, SECRET
    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", SECRET)
    module = _load_service_module(data_dir=str(tmp_path))
    clock = [NOW]
    module.research_demand_store = ResearchDemandStore(tmp_path / "demands.json", now=lambda: clock[0])
    module.query_plan_store = QueryPlanStore(tmp_path / "plans.json", now=lambda: clock[0])
    client = TestClient(module.app)
    headers = _cycle_headers()
    body = dict(BODY, mandate="Taiwan momentum", missing_datasets=["tw-margin-balance"])
    created = client.post("/api/research/persona-demands", headers=headers, json=body)
    assert created.status_code == 201, created.text
    task = client.get("/api/research-orchestrator/tasks").json()[0]
    assert task["status"] == "proposed" and task["query_plan"]["fetch_policy_diff"]
    if how == "satisfied":
        clock[0] = NOW + timedelta(days=1)
        r = client.post("/api/research/persona-demands/reconcile", headers=headers, json={
            "persona_id": "p1", "members": [{"artifact_ref": "a1", "joined_at": (NOW + timedelta(hours=1)).isoformat()}]})
        assert r.status_code == 200, r.text
    else:
        clock[0] = NOW + timedelta(days=60)  # no write event: read-time expiry
    for _ in range(2):  # idempotent
        got = client.get(f"/api/research-orchestrator/tasks/{task['task_id']}").json()
        assert got["status"] == "no_change" and got["query_plan"]["demand_ids"] == []
        assert got["query_plan"]["fetch_policy_diff"] == "" and got["query_plan"]["json_patch"] == []
        assert got["history"][0]["demand_ids"] == task["query_plan"]["demand_ids"]
        assert got["query_plan"]["revision"] == 2
    assert len(client.get("/api/research-orchestrator/tasks").json()) == 1


def _install_write_spy(monkeypatch, calls: list[str]) -> None:
    for cls, name in (
        (ResearchDemandStore, "_locked"),
        (ResearchDemandStore, "_save"),
        (QueryPlanStore, "refresh"),
        (QueryPlanStore, "_withdraw"),
        (QueryPlanStore, "_write"),
    ):
        orig = getattr(cls, name)

        def _spy(self, *args, _orig=orig, _label=f"{cls.__name__}.{name}", **kwargs):
            calls.append(_label)
            return _orig(self, *args, **kwargs)

        monkeypatch.setattr(cls, name, _spy)


def _snapshot_files(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}


def _remove_locks(directory: Path) -> None:
    for lock_path in directory.glob("*.lock"):
        lock_path.unlink()


@pytest.mark.parametrize("mode", ["list", "detail", "alternating"])
def test_http_task_list_and_detail_get_have_no_write_or_lock_side_effects_on_expiry(tmp_path, monkeypatch, mode):
    from services.research.tests.test_persona_demand_routes_auth import SECRET, _cycle_headers

    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", SECRET)
    module = _load_service_module(data_dir=str(tmp_path))
    clock = [NOW]
    module.research_demand_store = ResearchDemandStore(tmp_path / "demands.json", now=lambda: clock[0])
    module.query_plan_store = QueryPlanStore(tmp_path / "plans.json", now=lambda: clock[0])
    client = TestClient(module.app)
    headers = _cycle_headers()

    # Empty store reads also emit zero files or locks.
    assert client.get("/api/research-orchestrator/tasks").json() == []
    assert client.get("/api/research-orchestrator/tasks/missing").status_code == 404
    assert _snapshot_files(tmp_path) == {}

    created = client.post(
        "/api/research/persona-demands",
        headers=headers,
        json=dict(BODY, mandate="Taiwan momentum", missing_datasets=["tw-margin-balance"]),
    )
    assert created.status_code == 201, created.text
    task = client.get("/api/research-orchestrator/tasks").json()[0]
    assert task["status"] == "proposed" and task["query_plan"]["fetch_policy_diff"]

    _remove_locks(tmp_path)
    before = _snapshot_files(tmp_path)
    assert set(before) >= {"demands.json", "plans.json"}
    assert json.loads(before["demands.json"].decode())[0]["status"] == "open"
    assert json.loads(before["plans.json"].decode())[task["task_id"]]["status"] == "proposed"

    calls: list[str] = []
    _install_write_spy(monkeypatch, calls)

    clock[0] = NOW + timedelta(days=60)
    results = []
    for step in range(3):
        clock[0] = NOW + timedelta(days=60, seconds=step * 5)
        if mode == "list" or (mode == "alternating" and step % 2 == 0):
            listed = client.get("/api/research-orchestrator/tasks")
            assert listed.status_code == 200 and len(listed.json()) == 1
            results.append(listed.json()[0])
        else:
            detail = client.get(f"/api/research-orchestrator/tasks/{task['task_id']}")
            assert detail.status_code == 200
            results.append(detail.json())

    assert client.get("/api/research-orchestrator/tasks", params={"status": "no_change"}).json() == [results[0]]
    assert client.get("/api/research-orchestrator/tasks", params={"status": "proposed"}).json() == []

    assert calls == []
    assert _snapshot_files(tmp_path) == before
    for got in results:
        assert got == results[0]
        assert got["status"] == "no_change"
        assert got["source_refs"] == []
        plan = got["query_plan"]
        assert plan["demand_ids"] == []
        assert plan["matched_terms"] == {}
        assert plan["changes"] == {}
        assert plan["json_patch"] == []
        assert plan["fetch_policy_diff"] == ""
        assert plan["revision"] == 2
        assert got["history"][0]["revision"] == 1
        assert got["history"][0]["demand_ids"] == task["query_plan"]["demand_ids"]
        assert got["history"][0]["fetch_policy_diff"] == task["query_plan"]["fetch_policy_diff"]


def test_post_expiry_reconcile_open_and_restart_preserve_history_without_duplicate_revisions(tmp_path, monkeypatch):
    from services.research.tests.test_persona_demand_routes_auth import SECRET, _cycle_headers

    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", SECRET)

    # Path A: read-time expiry followed by repeated reconcile + service restart.
    dir_a = tmp_path / "reconcile"
    module_a = _load_service_module(data_dir=str(dir_a))
    clock_a = [NOW]
    module_a.research_demand_store = ResearchDemandStore(dir_a / "demands.json", now=lambda: clock_a[0])
    module_a.query_plan_store = QueryPlanStore(dir_a / "plans.json", now=lambda: clock_a[0])
    client_a = TestClient(module_a.app)
    headers = _cycle_headers()
    created = client_a.post(
        "/api/research/persona-demands",
        headers=headers,
        json=dict(BODY, mandate="Taiwan momentum", missing_datasets=["tw-margin-balance"]),
    )
    assert created.status_code == 201
    task_id = client_a.get("/api/research-orchestrator/tasks").json()[0]["task_id"]

    clock_a[0] = NOW + timedelta(days=60)
    projected = client_a.get(f"/api/research-orchestrator/tasks/{task_id}").json()
    assert projected["status"] == "no_change" and projected["query_plan"]["revision"] == 2
    assert json.loads((dir_a / "plans.json").read_text())[task_id]["query_plan"]["revision"] == 1

    rec1 = client_a.post("/api/research/persona-demands/reconcile", headers=headers, json={"persona_id": "p1", "members": []})
    assert rec1.status_code == 200
    assert rec1.json()["demands"][0]["status"] == "expired"
    persisted_after_1 = json.loads((dir_a / "plans.json").read_text())[task_id]
    assert persisted_after_1["status"] == "no_change" and persisted_after_1["query_plan"]["revision"] == 2
    assert len(persisted_after_1["history"]) == 1

    rec2 = client_a.post("/api/research/persona-demands/reconcile", headers=headers, json={"persona_id": "p1", "members": []})
    assert rec2.status_code == 200
    persisted_after_2 = json.loads((dir_a / "plans.json").read_text())[task_id]
    assert persisted_after_2 == persisted_after_1

    restarted_a = _load_service_module(data_dir=str(dir_a))
    restarted_a.research_demand_store = ResearchDemandStore(dir_a / "demands.json", now=lambda: clock_a[0])
    restarted_a.query_plan_store = QueryPlanStore(dir_a / "plans.json", now=lambda: clock_a[0])
    read_restarted = TestClient(restarted_a.app).get(f"/api/research-orchestrator/tasks/{task_id}").json()
    assert read_restarted == persisted_after_1

    # Path B: read-time expiry followed by opening a new demand in a later ISO week without prior reconcile.
    dir_b = tmp_path / "new_week_open"
    module_b = _load_service_module(data_dir=str(dir_b))
    clock_b = [NOW]
    module_b.research_demand_store = ResearchDemandStore(dir_b / "demands.json", now=lambda: clock_b[0])
    module_b.query_plan_store = QueryPlanStore(dir_b / "plans.json", now=lambda: clock_b[0])
    client_b = TestClient(module_b.app)
    assert client_b.post(
        "/api/research/persona-demands",
        headers=headers,
        json=dict(BODY, mandate="Taiwan momentum", missing_datasets=["tw-margin-balance"]),
    ).status_code == 201
    old_task = client_b.get("/api/research-orchestrator/tasks").json()[0]

    clock_b[0] = NOW + timedelta(days=60)
    assert client_b.get("/api/research-orchestrator/tasks").json()[0]["status"] == "no_change"
    open_new = client_b.post(
        "/api/research/persona-demands",
        headers=headers,
        json=dict(BODY, mandate="Taiwan value", missing_datasets=["tw-margin-balance"]),
    )
    assert open_new.status_code == 201 and open_new.json()["created"] is True

    # Repeat reconcile must not bump old_task or new_task revisions.
    assert client_b.post("/api/research/persona-demands/reconcile", headers=headers, json={"persona_id": "p1", "members": []}).status_code == 200
    assert client_b.post("/api/research/persona-demands/reconcile", headers=headers, json={"persona_id": "p1", "members": []}).status_code == 200

    tasks_b = {t["task_id"]: t for t in client_b.get("/api/research-orchestrator/tasks").json()}
    assert len(tasks_b) == 2
    assert tasks_b[old_task["task_id"]]["status"] == "no_change"
    assert tasks_b[old_task["task_id"]]["query_plan"]["revision"] == 2
    assert len(tasks_b[old_task["task_id"]]["history"]) == 1
    new_task = next(t for tid, t in tasks_b.items() if tid != old_task["task_id"])
    assert new_task["status"] == "proposed" and new_task["query_plan"]["revision"] == 1
    assert json.loads((dir_b / "plans.json").read_text()) == tasks_b

    restarted_b = _load_service_module(data_dir=str(dir_b))
    restarted_b.research_demand_store = ResearchDemandStore(dir_b / "demands.json", now=lambda: clock_b[0])
    restarted_b.query_plan_store = QueryPlanStore(dir_b / "plans.json", now=lambda: clock_b[0])
    assert {t["task_id"]: t for t in TestClient(restarted_b.app).get("/api/research-orchestrator/tasks").json()} == tasks_b


def test_query_plan_read_projection_cross_tenant_cross_week_partial_unexpired_and_satisfied(tmp_path, monkeypatch):
    from services.research.tests.test_persona_demand_routes_auth import SECRET, _cycle_headers, _headers

    monkeypatch.setenv("PANTHEON_RESEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_RESEARCH_JWT_SECRET", SECRET)
    module = _load_service_module(data_dir=str(tmp_path))
    clock = [NOW]
    module.research_demand_store = ResearchDemandStore(tmp_path / "demands.json", now=lambda: clock[0])
    module.query_plan_store = QueryPlanStore(tmp_path / "plans.json", now=lambda: clock[0])
    client = TestClient(module.app)

    t1_headers = _cycle_headers()
    t2_headers = _headers(actor="persona-pool-cycle", tenant="tenant-other")
    t2_headers["X-Tenant-Id"] = "tenant-other"

    # Cross-week (W46 + W47) and partial expiry setup for tenant-dev, plus unexpired tenant-other.
    d1 = client.post(
        "/api/research/persona-demands",
        headers=t1_headers,
        json=dict(BODY, mandate="Taiwan", missing_datasets=[]),
    ).json()
    clock[0] = NOW + timedelta(days=7)
    d2 = client.post(
        "/api/research/persona-demands",
        headers=t1_headers,
        json=dict(BODY, short_measure="effective_bets", mandate="momentum", missing_datasets=[]),
    ).json()
    clock[0] = NOW + timedelta(days=20)
    d_other = client.post(
        "/api/research/persona-demands",
        headers=t2_headers,
        json=dict(BODY, mandate="Taiwan momentum"),
    ).json()
    assert d_other["status"] == "open"

    # Satisfied-demand closure in another isolated store checks readback after +60d.
    sat_task_store = QueryPlanStore(tmp_path / "sat_plans.json", now=lambda: clock[0])
    sat_demands = [{**demand(), "tenant_id": "tsat", "demand_id": "dsat", "status": "open", "expires_at": (clock[0] + timedelta(days=20)).isoformat()}]
    sat_task = sat_task_store.refresh("tsat", sat_demands)
    sat_demands[0]["status"] = "satisfied"
    sat_demands[0]["satisfied_at"] = (clock[0] + timedelta(days=1)).isoformat()
    sat_withdrawn = sat_task_store.refresh("tsat", [])
    assert sat_withdrawn["task_id"] == sat_task["task_id"] and sat_withdrawn["query_plan"]["revision"] == 2
    assert project_query_plan_task(sat_withdrawn, sat_demands, now=clock[0] + timedelta(days=60)) == sat_withdrawn

    # Unexpired boundary: just before d1 expires (NOW + 29d 23h) -> all stay proposed rev 1 with zero writes.
    _remove_locks(tmp_path)
    before_unexpired = _snapshot_files(tmp_path)
    calls: list[str] = []
    with monkeypatch.context() as spy:
        _install_write_spy(spy, calls)

        clock[0] = NOW + timedelta(days=29, hours=23)
        tasks_unexpired = {t["task_id"]: t for t in client.get("/api/research-orchestrator/tasks").json()}
        assert len(tasks_unexpired) == 3
        assert all(t["status"] == "proposed" and t["query_plan"]["revision"] == 1 for t in tasks_unexpired.values())
        assert calls == [] and _snapshot_files(tmp_path) == before_unexpired

        # Partial expiry (NOW + 31d): d1 (W46) expired, d2 (W47) + d_other still open.
        # W46 task withdraws to no_change rev 2; W47 task updates in place (stays W47) to [d2] rev 2; tenant-other stays rev 1.
        clock[0] = NOW + timedelta(days=31)
        tasks_partial = client.get("/api/research-orchestrator/tasks").json()
        assert len(tasks_partial) == 3
        t1_tasks = sorted((t for t in tasks_partial if t["tenant_id"] == "tenant-dev"), key=lambda t: t["query_plan"]["week"])
        t2_task = next(t for t in tasks_partial if t["tenant_id"] == "tenant-other")
        w46, w47 = t1_tasks
        assert w46["status"] == "no_change" and w46["query_plan"]["demand_ids"] == [] and w46["query_plan"]["revision"] == 2
        assert w47["query_plan"]["week"] == "2026-W47"
        assert w47["status"] == "proposed" and w47["query_plan"]["demand_ids"] == [d2["demand_id"]]
        assert set(w47["query_plan"]["matched_terms"]) == {"momentum"}
        assert w47["query_plan"]["revision"] == 2 and w47["history"][0]["demand_ids"] == [d1["demand_id"], d2["demand_id"]]
        assert t2_task["status"] == "proposed" and t2_task["query_plan"]["revision"] == 1
        assert client.get(f"/api/research-orchestrator/tasks/{w47['task_id']}").json() == w47
        assert calls == [] and _snapshot_files(tmp_path) == before_unexpired

        # Cross-week total expiry for tenant-dev before any write (NOW + 45d): both W46 and W47 withdraw from stored rev 1 -> rev 2.
        clock[0] = NOW + timedelta(days=45)
        tasks_t1_expired = {t["task_id"]: t for t in client.get("/api/research-orchestrator/tasks").json()}
        assert tasks_t1_expired[w46["task_id"]]["status"] == "no_change"
        assert tasks_t1_expired[w46["task_id"]]["query_plan"]["revision"] == 2
        assert tasks_t1_expired[w47["task_id"]]["status"] == "no_change"
        assert tasks_t1_expired[w47["task_id"]]["query_plan"]["revision"] == 2
        assert len(tasks_t1_expired[w47["task_id"]]["history"]) == 1
        assert tasks_t1_expired[t2_task["task_id"]]["status"] == "proposed"
        assert tasks_t1_expired[t2_task["task_id"]]["query_plan"]["revision"] == 1
        assert calls == [] and _snapshot_files(tmp_path) == before_unexpired

    # Reconcile at +31d persists partial expiry cleanly without duplicate revisions.
    clock[0] = NOW + timedelta(days=31)
    assert client.post("/api/research/persona-demands/reconcile", headers=t1_headers, json={"persona_id": "p1", "members": []}).status_code == 200
    assert client.post("/api/research/persona-demands/reconcile", headers=t1_headers, json={"persona_id": "p1", "members": []}).status_code == 200
    persisted_partial = json.loads((tmp_path / "plans.json").read_text())
    assert persisted_partial[w46["task_id"]]["query_plan"]["revision"] == 2
    assert persisted_partial[w47["task_id"]]["query_plan"]["revision"] == 2
    assert persisted_partial[w47["task_id"]]["query_plan"]["demand_ids"] == [d2["demand_id"]]
    assert persisted_partial[t2_task["task_id"]]["query_plan"]["revision"] == 1

    # After +31d partial state is persisted, advancing to +45d projects rev 3 withdrawal with zero writes.
    _remove_locks(tmp_path)
    before_final = _snapshot_files(tmp_path)
    calls_final: list[str] = []
    with monkeypatch.context() as spy:
        _install_write_spy(spy, calls_final)
        clock[0] = NOW + timedelta(days=45)
        after_partial_expired = {t["task_id"]: t for t in client.get("/api/research-orchestrator/tasks").json()}
        assert after_partial_expired[w47["task_id"]]["status"] == "no_change"
        assert after_partial_expired[w47["task_id"]]["query_plan"]["revision"] == 3
        assert len(after_partial_expired[w47["task_id"]]["history"]) == 2
        assert after_partial_expired[t2_task["task_id"]]["status"] == "proposed"
        assert calls_final == [] and _snapshot_files(tmp_path) == before_final
