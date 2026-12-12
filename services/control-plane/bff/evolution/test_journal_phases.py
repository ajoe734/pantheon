"""Phase attribution (Server-Timing) and overlap of independent owner reads."""
import re
import threading

from services.control_plane.bff.evolution import router as journal
from services.control_plane.bff.evolution.test_journal_owner_reads import (
    PATH, Owner, client_for, read,
)

PHASES = ["owner_lists", "incident_classes", "pool_versions", "surfaces", "page_projection", "compose"]


def _timings(response):
    header = response.headers["Server-Timing"]
    return {m.group(1): float(m.group(2)) for m in re.finditer(r"([a-z_]+);dur=([0-9.]+)", header)}, header


class OverlapOwner(Owner):
    """Owner double that proves concurrent overlap via barriers instead of sleeps."""

    def __init__(self, *args, enforce_barriers: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.surface_forbidden = False
        self._enforce = enforce_barriers
        self._lock = threading.Lock()
        self._owner_lists_barrier = threading.Barrier(5, timeout=5.0)
        self._pool_versions_barrier = threading.Barrier(4, timeout=5.0)
        self._surfaces_barrier = threading.Barrier(8, timeout=5.0)
        self._surfaces_entered = 0
        self._projection_barrier = threading.Barrier(5, timeout=5.0)
        self._projection_entered = 0
        self.barriers_passed: list[str] = []

    def _wait_barrier(self, name: str, barrier: threading.Barrier) -> None:
        if not self._enforce:
            return
        idx = barrier.wait()
        if idx == 0:
            with self._lock:
                self.barriers_passed.append(name)

    def list_evolution_decisions(self):
        self._wait_barrier("owner_lists", self._owner_lists_barrier)
        return super().list_evolution_decisions()

    def list_postmortems(self, **kwargs):
        self._wait_barrier("owner_lists", self._owner_lists_barrier)
        return super().list_postmortems(**kwargs)

    def list_freeze_orders(self, **kwargs):
        self._wait_barrier("owner_lists", self._owner_lists_barrier)
        return []

    def list_all_rollbacks(self, **kwargs):
        self._wait_barrier("owner_lists", self._owner_lists_barrier)
        return []

    def list_personas(self, **kwargs):
        self._wait_barrier("owner_lists", self._owner_lists_barrier)
        return [
            {"persona_id": f"persona-{i}", "tenant_id": "tenant", "lifecycle_state": "paper_owner"}
            for i in range(4)
        ]

    def read_persona_pool_versions(self, persona_id, tenant_id):
        self._wait_barrier("pool_versions", self._pool_versions_barrier)
        return []

    def get_approval_decision(self, approval_id):
        if self._enforce:
            with self._lock:
                self._projection_entered += 1
                enter = self._projection_entered <= 5
            if enter:
                self._wait_barrier("page_projection", self._projection_barrier)
        return super().get_approval_decision(approval_id)

    get_approval_decision_by_id = get_approval_decision

    def get_persona(self, persona_id):
        return super().get_persona(persona_id)

    def get_postmortem(self, postmortem_id):
        return super().get_postmortem(postmortem_id)

    def dataset_source(self, dataset):
        if self._enforce:
            with self._lock:
                self._surfaces_entered += 1
                enter = self._surfaces_entered <= 8
            if enter:
                self._wait_barrier("surfaces", self._surfaces_barrier)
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
    owner = OverlapOwner(8, enforce_barriers=True)
    owner.incidents.clear()  # no cold class reads; this test verifies overlap of the other phases
    with client_for(owner) as client:
        response = client.get(PATH, params={"view": "history", "page_size": 8})
    assert response.status_code == 200
    timings, _ = _timings(response)
    assert sorted(timings) == sorted(PHASES)
    assert sorted(owner.barriers_passed) == sorted(
        ["owner_lists", "pool_versions", "surfaces", "page_projection"]
    )


def test_body_identical_with_and_without_overlap():
    plain = Owner()
    with client_for(plain) as client:
        baseline = read(client, view="history", page_size=20)
    with client_for(OverlapOwner()) as client:
        overlapped = read(client, view="history", page_size=20)
    # OverlapOwner adds a paper_owner persona list (pool surface) only; rows are the same.
    assert overlapped["data"]["items"] == baseline["data"]["items"]


def test_forbidden_surface_read_keeps_unavailable_result():
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.control_plane.bff.evolution.router import _default_dataset_surface_status

    class Forbidden(Exception):
        status_code = 403

    calls = []
    lock = threading.Lock()
    entered = 0
    surface_barrier = threading.Barrier(8, timeout=5.0)
    barrier_passed = False

    def surface_status(dataset, *, snapshot_at, **kwargs):
        nonlocal entered, barrier_passed
        with lock:
            entered += 1
            should_wait = entered <= 8
        if should_wait:
            if surface_barrier.wait() == 0:
                barrier_passed = True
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
    # 9 datasets overlapped concurrently on the 8-worker executor.
    assert barrier_passed is True
    assert len(calls) >= 9


def test_pool_version_failure_is_reported_per_persona():
    owner = OverlapOwner()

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
