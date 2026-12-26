from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from services.incident.incident import IncidentCase, IncidentStore


def _incident(index: int) -> IncidentCase:
    return IncidentCase(
        incident_id=f"inc-concurrent-{index}",
        title=f"Concurrent incident {index}",
        status="open",
        severity="high",
        created_at="2026-07-14T00:00:00Z",
        binding_id=f"binding-{index}",
        deployment_stage="paper",
        deployment_plan_id=f"plan-{index}",
        capital_pool_id="pool-1",
        persona_capital_binding_id=f"pcb-{index}",
        artifact_id=f"artifact-{index}",
        artifact_version="1.0.0",
        runtime_id=f"runtime-{index}",
        trace_id=f"trace-{index}",
    )


def test_json_incident_store_serializes_cross_instance_writes(tmp_path):
    path = tmp_path / "incidents.json"

    def create(index: int) -> None:
        IncidentStore(path=path).create_incident(_incident(index))

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(create, range(30)))

    reloaded = IncidentStore(path=path)
    assert {item.incident_id for item in reloaded.list_incidents()} == {
        f"inc-concurrent-{index}" for index in range(30)
    }


def test_json_incident_store_locks_initial_load_against_second_writer(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    path = tmp_path / "incidents.json"
    IncidentStore(path=path).create_incident(_incident(0))
    os.utime(path, (1, 1))  # Make the next write distinct even on coarse clocks.
    second = IncidentStore(path=path)

    # Try the real lock without blocking the constructor that must release it.
    flock = fcntl.flock

    def try_lock(fd, operation):
        if operation == fcntl.LOCK_EX:
            operation |= fcntl.LOCK_NB
        return flock(fd, operation)

    load = IncidentStore._load
    blocked = False

    def load_then_write(store, source):
        nonlocal blocked
        load(store, source)
        # An unlocked constructor would now stamp the old data with the
        # second writer's mtime and overwrite its incident on the next save.
        try:
            second.create_incident(_incident(1))
        except BlockingIOError:
            blocked = True

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", try_lock)
        patch.setattr(IncidentStore, "_load", load_then_write)
        first = IncidentStore(path=path)

    if blocked:
        second.create_incident(_incident(1))
    first.create_incident(_incident(2))

    assert {item.incident_id for item in IncidentStore(path=path).list_incidents()} == {
        "inc-concurrent-0", "inc-concurrent-1", "inc-concurrent-2"
    }
    assert blocked
