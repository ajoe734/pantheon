"""Phase attribution (Server-Timing) and overlap of independent owner reads."""
import re
import time

from services.control_plane.bff.evolution import router as journal
from services.control_plane.bff.evolution.test_journal_owner_reads import (
    PATH, Owner, client_for, read,
)

PHASES = ["owner_lists", "incident_classes", "pool_versions", "surfaces", "page_projection", "compose"]
DELAY = 0.2


def _timings(response):
    header = response.headers["Server-Timing"]
    return {m.group(1): float(m.group(2)) for m in re.finditer(r"([a-z_]+);dur=([0-9.]+)", header)}, header


class SlowOwner(Owner):
    """Every independent read waits 200 ms; reads are otherwise the #8434 row shapes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.surface_forbidden = False

    def _slow(self):
        time.sleep(DELAY)

    def list_evolution_decisions(self):
        self._slow()
        return super().list_evolution_decisions()

    def list_postmortems(self, **kwargs):
        self._slow()
        return super().list_postmortems(**kwargs)

    def list_freeze_orders(self, **kwargs):
        self._slow()
        return []

    list_all_rollbacks = list_freeze_orders

    def list_personas(self, **kwargs):
        self._slow()
        return [
            {"persona_id": f"persona-{i}", "tenant_id": "tenant", "lifecycle_state": "paper_owner"}
            for i in range(4)
        ]

    def read_persona_pool_versions(self, persona_id, tenant_id):
        self._slow()
        return []

    def get_approval_decision(self, approval_id):
        self._slow()
        return super().get_approval_decision(approval_id)

    get_approval_decision_by_id = get_approval_decision

    def get_persona(self, persona_id):
        self._slow()
        return super().get_persona(persona_id)

    def get_postmortem(self, postmortem_id):
        self._slow()
        return super().get_postmortem(postmortem_id)

    def dataset_source(self, dataset):
        self._slow()
        return "owner"


def test_server_timing_lists_each_phase_once():
    with client_for(Owner()) as client:
        response = client.get(PATH, params={"view": "history", "page_size": 20})
    assert response.status_code == 200
    timings, header = _timings(response)
    assert sorted(timings) == sorted(PHASES)
    for name in PHASES:
        assert len(re.findall(rf"(?:^|, ){name};dur=", header)) == 1
        assert timings[name] >= 0.0


def test_independent_owner_phases_overlap():
    owner = SlowOwner(8)
    owner.incidents.clear()  # no cold class reads; this test measures the other phases
    with client_for(owner) as client:
        started = time.perf_counter()
        response = client.get(PATH, params={"view": "history", "page_size": 8})
        wall = time.perf_counter() - started
    assert response.status_code == 200
    timings, _ = _timings(response)
    for name in ("owner_lists", "pool_versions", "surfaces"):
        assert timings[name] < 400.0, (name, timings)
    # 8 rows x (approval, persona, postmortem) each wait 200 ms; serial would take > 4.8 s.
    assert timings["page_projection"] < 1500.0, timings
    assert wall < 4.0


def test_body_identical_with_and_without_overlap():
    plain = Owner()
    with client_for(plain) as client:
        baseline = read(client, view="history", page_size=20)
    with client_for(SlowOwner()) as client:
        slow = read(client, view="history", page_size=20)
    # Slow owner adds a paper_owner persona list (pool surface) only; rows are the same.
    assert slow["data"]["items"] == baseline["data"]["items"]


def test_forbidden_surface_read_keeps_unavailable_result():
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.control_plane.bff.evolution.router import _default_dataset_surface_status

    class Forbidden(Exception):
        status_code = 403

    calls = []

    def surface_status(dataset, *, snapshot_at, **kwargs):
        time.sleep(DELAY)
        calls.append(dataset)
        if dataset == "approval_decisions" and kwargs.get("source") != "missing":
            raise Forbidden("forbidden")
        if dataset == "personas":
            return {"status": "unavailable", "dataset": dataset, "snapshot_at": snapshot_at, "source": "missing"}
        return _default_dataset_surface_status(dataset, snapshot_at=snapshot_at, **kwargs)

    app = FastAPI()
    app.include_router(journal.create_evolution_router(
        read_surface=Owner(), utc_now=lambda: "2026-12-04T00:00:00Z",
        extract_identity=lambda auth: SimpleNamespace(operator_id="viewer", roles={"viewer"}, claims={"tenant_id": "tenant"}),
        require_read_role=lambda identity: None,
        dataset_surface_status=surface_status,
    ))
    with TestClient(app) as client:
        response = client.get(PATH, params={"view": "history", "page_size": 1})
    assert response.status_code == 200
    surfaces = response.json()["meta"]["surfaces"]
    assert surfaces["approval_decisions"]["status"] == "unavailable"
    assert surfaces["personas"]["status"] == "unavailable"
    assert surfaces["postmortems"]["status"] == "available"
    # 9 datasets x 200 ms overlap on <= 8 threads (not 1.8 s serial)
    timings, _ = _timings(response)
    assert timings["surfaces"] < 800.0, timings


def test_pool_version_failure_is_reported_per_persona():
    owner = SlowOwner()

    def versions(persona_id, tenant_id):
        if persona_id == "persona-2":
            raise RuntimeError("down")
        return []

    owner.read_persona_pool_versions = versions
    with client_for(owner) as client:
        body = read(client, view="history", page_size=1)
    pools = body["meta"]["surfaces"]["strategy_pools"]
    assert pools["status"] == "degraded" and "persona-2:RuntimeError" in pools["reason"]
    assert body["meta"]["pool_reads"]["pool_version_reads"] == 4
