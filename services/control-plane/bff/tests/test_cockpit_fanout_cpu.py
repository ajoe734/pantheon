"""Hosted-shape CPU and payload evidence for BFF-COCKPIT-FANOUT-CPU-20261128.

Run with COCKPIT_PROFILE_OUTPUT=/tmp/profile.json to collect CPU samples.
The owner HTTP fixture is local; no hosted credentials or writes are used.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from services.control_plane.bff.core.app_factory import compose_bff_app
from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.personas import service as ps
from services.control_plane.bff.tests import test_pm12_request_scoped_reads as source

ROUTES = (
    "/bff/management/cockpit",
    "/bff/management/portfolio-book",
    "/bff/management/persona-league/rankings?criteria=overall&limit=200",
    "/bff/management/persona-league",
    "/bff/management/quarterly-ranking",
    "/bff/management/quarterly-ranking/formula",
    "/bff/management/persona-fleet",
    "/bff/management/trading-pulse",
    "/bff/management/trading-pulse/rankings",
)
# Only time/snapshot identity fields are exempt from field-by-field comparison.
VOLATILE = {"snapshot_at", "generated_at", "request_id", "as_of", "observed_time",
            "last_known_at", "correlation_id", "ranking_snapshot_id", "updated_at",
            "last_confirmed_at", "last_mutation_at", "lastMutationAt"}


def stable(value):
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


def hosted_dataset(retired=165):
    data = source._build_fixture_dataset(total_personas=retired + 5, active_personas=5)
    for key in ("runtime_bindings", "paper_sessions", "sessions", "telemetry_summaries"):
        data[key] = data[key][:3]
    data["personas"][4].update(lifecycle_state="provisioning", state="provisioning")
    # Model the slim directory's remaining owner metadata rather than toy rows:
    # provisioning readback, retirement receipt and recorded research traits.
    for row in data["personas"]:
        meta = row["metadata"]
        meta["provisioning_status"] = "retired" if row["state"] == "retired" else "succeeded"
        if row["state"] == "provisioning":
            meta["provisioning_status"] = "provisioning"
        meta["traits"] = {"research_summary": "Recorded research and risk constraints. " * 170}
        meta["provisioning_authoritative_readback"] = {
            "persona_id": row["id"], "tenant_id": "tenant-dev",
            "runtime_binding_id": meta.get("runtime_binding_id"),
            "first_evaluation_schedule": {"status": "registered", "cadence": "daily"},
        }
    assert len(data["runtime_bindings"]) == 3
    return data


@pytest.fixture
def hosted_client(monkeypatch):
    source._setup_env.__wrapped__(monkeypatch)
    server = source.CountingOwnerServer(hosted_dataset())
    server.start()
    original = source.compose_bff_app

    def compose(**kwargs):
        def resolve(name, deps):
            if name == "_build_management_cockpit_payload":
                return ManagementService(read_store=deps.read_surface).get_management_cockpit
            return source.resolve_with_stand_ins(name, deps)
        return original(dependency_resolver=resolve)

    monkeypatch.setattr(source, "compose_bff_app", compose)
    client = source._build_client(server, monkeypatch)
    ps._pm12_league_rows_cache_clear()
    ps._persona_fleet_shared_cache_clear()
    reads.cockpit_snapshots.clear()
    yield client, server
    server.stop()
    ps._pm12_league_rows_cache_clear()
    ps._persona_fleet_shared_cache_clear()
    reads.cockpit_snapshots.clear()


class CpuProfiler:
    """Equivalent CPU profiler using thread CPU, including worker and encoding.

    Records self CPU (child CPU is subtracted) and call counts in every new
    request/owner worker thread. HTTP owner fixture frames are excluded.
    """
    def __init__(self):
        self.local = threading.local()
        self.rows = defaultdict(lambda: [0, 0.0])

    def trace(self, frame, event, arg):
        if event not in ("call", "return"):
            return
        stack = getattr(self.local, "stack", None)
        if stack is None:
            stack = self.local.stack = []
        if event == "call":
            stack.append([frame.f_code, time.thread_time(), 0.0])
        elif stack and stack[-1][0] is frame.f_code:
            code, started, children = stack.pop()
            elapsed = time.thread_time() - started
            if stack:
                stack[-1][2] += elapsed
            filename = code.co_filename
            if ("/bff/" in filename and "/tests/" not in filename or
                    filename.endswith(("/copy.py", "/json/encoder.py")) or
                    "/fastapi/" in filename):
                key = f"{filename.split('site-packages/')[-1]}:{code.co_firstlineno}:{code.co_name}"
                item = self.rows[key]
                item[0] += 1
                item[1] += max(0.0, elapsed - children)


def test_profile_hosted_shape(hosted_client):
    client, server = hosted_client
    auth = {"Authorization": source._make_auth_header()}
    profiles, payloads = {}, {}
    # Install before TestClient/owner workers start. The same callback remains
    # installed across reads, but only its current rows map is collected.
    profiler = CpuProfiler()
    threading.setprofile(profiler.trace)
    try:
        for route in ROUTES:
            profiler.rows.clear()
            server.reset_counts()
            ps._persona_fleet_shared_cache_clear()
            start = time.process_time()
            response = client.get(route, headers=auth)
            cpu = time.process_time() - start
            assert response.status_code == 200, (route, response.text)
            payloads[route] = stable(response.json())
            profiles[route] = {
                "process_cpu_seconds": cpu, "response_bytes": len(response.content),
                "owner_calls": server.snapshot_counts(),
                "functions": sorted(
                    ({"function": k, "calls": v[0], "self_cpu_seconds": v[1]}
                     for k, v in list(profiler.rows.items())),
                    key=lambda r: r["self_cpu_seconds"], reverse=True)[:35],
            }
    finally:
        threading.setprofile(None)
    output = os.getenv("COCKPIT_PROFILE_OUTPUT")
    if output:
        Path(output).write_text(json.dumps({"profiles": profiles, "payloads": payloads}, indent=2))
    reference = os.getenv("COCKPIT_BASELINE_PAYLOADS")
    if reference:
        assert payloads == stable(json.loads(Path(reference).read_text())["payloads"])


def test_seven_concurrent_reads(hosted_client, monkeypatch):
    client, server = hosted_client
    auth = {"Authorization": source._make_auth_header()}
    calls = Counter()
    for name in ("_pm12_persona_league_rows", "_pm12_persona_league_ranking_item",
                 "_pm12_attach_ranking_snapshot", "_list_persona_records"):
        original = getattr(ps, name)

        def counted(*a, _fn=original, _name=name, **kw):
            calls[_name] += 1
            return _fn(*a, **kw)
        monkeypatch.setattr(ps, name, counted)
    with ThreadPoolExecutor(max_workers=7) as pool:
        responses = list(pool.map(lambda route: client.get(route, headers=auth), ROUTES[:7]))
    assert [r.status_code for r in responses] == [200] * 7
    assert responses[0].json()["data"]["id"] == "management-cockpit"
    print("FANOUT_COUNTS", dict(calls), server.snapshot_counts())
    assert calls["_pm12_persona_league_rows"] == 1
    assert calls["_pm12_attach_ranking_snapshot"] == 2  # rolling + quarterly
    # One rolling and one quarterly projection of each row.
    assert calls["_pm12_persona_league_ranking_item"] == 170 * 2
