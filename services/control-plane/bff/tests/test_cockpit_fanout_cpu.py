"""Hosted-shape CPU and payload evidence for BFF-COCKPIT-FANOUT-CPU-20261128.

Run with COCKPIT_PROFILE_OUTPUT=/tmp/profile.json to collect CPU samples.
The owner HTTP fixture is local; no hosted credentials or writes are used.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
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
from services.control_plane.bff.persona_provisioning import ProvisioningRecord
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
        if row["state"] == "retired":
            data["bindings"].append({
                "id": "retired-binding-" + row["id"], "persona_id": row["id"],
                "tenant_id": "tenant-dev", "status": "retired", "validity": "retired",
            })
            data["runtime_bindings"].append({
                "id": "retired-runtime-" + row["id"], "persona_id": row["id"],
                "tenant_id": "tenant-dev", "status": "retired", "deployment_stage": "paper",
                "runtime_id": "retired-runtime-" + row["id"],
            })
    assert sum(r["status"] == "running" for r in data["runtime_bindings"]) == 3
    return data


class DirectoryLedger:
    """Real ProvisioningRecord directory shapes, without a DB or ledger writer."""
    def __init__(self, personas):
        self.calls = 0
        self.records = []
        for row in personas:
            meta = row["metadata"]
            state = meta["provisioning_status"]
            self.records.append(ProvisioningRecord(
                tenant_id="tenant-dev", persona_id=row["id"],
                idempotency_key="create-" + row["id"], request_hash="hash-" + row["id"],
                normalized_name=row["name"], state=state, current_step=state,
                request_payload={"name": row["name"], "requested_by": "team-alpha",
                                 "archetype": "momentum", "risk_level": "low", "budget": 100000},
                references={"runtime_binding_id": meta.get("runtime_binding_id"),
                            "runtime_id": meta.get("runtime_id"),
                            "authoritative_readback": meta["provisioning_authoritative_readback"]},
                result={"paper_running": state == "succeeded", "status": "paper_running"},
                created_at="2026-10-20T09:00:00Z", updated_at="2026-10-20T10:00:00Z",
            ))

    def list_for_directory(self, tenant_id=None):
        self.calls += 1
        return [r for r in self.records if tenant_id is None or r.tenant_id == tenant_id]


@pytest.fixture
def hosted_client(monkeypatch, request):
    source._setup_env.__wrapped__(monkeypatch)
    from http.server import ThreadingHTTPServer

    class ConcurrentOwners(ThreadingHTTPServer):
        # One fixture socket represents independent hosted owner services.
        # Serial handlers and TCPServer's five-slot backlog inject connection
        # timeouts into the parallel section contract, before an owner reads.
        request_queue_size = 128
        daemon_threads = True

    monkeypatch.setattr(source, "HTTPServer", ConcurrentOwners)
    dataset = hosted_dataset(getattr(request, "param", 165))
    ledger = DirectoryLedger(dataset["personas"])
    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: ledger)
    server = source.CountingOwnerServer(dataset)
    server.ledger = ledger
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
    if hasattr(reads, "cockpit_snapshots"):
        reads.cockpit_snapshots.clear()
    yield client, server
    server.stop()
    ps._pm12_league_rows_cache_clear()
    ps._persona_fleet_shared_cache_clear()
    if hasattr(reads, "cockpit_snapshots"):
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
    threading.setprofile_all_threads(profiler.trace)
    try:
        for route in ROUTES:
            profiler.rows.clear()
            server.reset_counts()
            ps._persona_fleet_shared_cache_clear()
            if hasattr(reads, "cockpit_snapshots"):
                reads.cockpit_snapshots.clear()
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
                "focus_functions": [
                    {"function": k, "calls": v[0], "self_cpu_seconds": v[1]}
                    for k, v in list(profiler.rows.items())
                    if k.rsplit(":", 1)[-1] in {
                        "deepcopy", "_clone_json_value", "_dataset_surface_status", "dataset_source",
                        "get_surface_status", "jsonable_encoder", "iterencode", "_snapshot_size",
                        "_pm12_persona_league_rows", "_pm12_persona_league_ranking_item",
                        "_persona_record_for_provisioning", "_list_persona_records",
                    }
                ],
            }
    finally:
        threading.setprofile_all_threads(None)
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
    assert calls["_pm12_persona_league_rows"] == 1
    assert calls["_pm12_attach_ranking_snapshot"] == 2  # rolling + quarterly
    # One rolling and one quarterly projection per admitted trading persona (3 active runtimes; retired probes excluded per AC 1).
    assert calls["_pm12_persona_league_ranking_item"] == 3 * 2
    assert server.ledger.calls == 1
    for name in ("personas_collection", "bindings_collection", "runtime_bindings_collection",
                 "capital_pools_collection", "deployment_plans_collection", "telemetry_summaries_collection",
                 "sessions_collection", "paper_fleet_sessions_collection", "capability_snapshots_collection",
                 "strategy_specs_collection"):
        assert server.snapshot_counts().get(name, 0) == 1, server.snapshot_counts()


def test_measure_cold_and_warm_fanout(hosted_client):
    client, server = hosted_client
    auth = {"Authorization": source._make_auth_header()}
    results = {}
    for phase in ("cold", "warm"):
        def get(route):
            start = time.perf_counter()
            response = client.get(route, headers=auth)
            assert response.status_code == 200, response.text
            return route, {"wall_seconds": time.perf_counter() - start,
                           "response_bytes": len(response.content)}
        cpu = time.process_time()
        with ThreadPoolExecutor(max_workers=7) as pool:
            timings = dict(pool.map(get, ROUTES[:7]))
        results[phase] = {"routes": timings, "test_process_cpu_seconds": time.process_time() - cpu,
                          "owner_calls_cumulative": server.snapshot_counts(),
                          "ledger_reads_cumulative": server.ledger.calls}
        if hasattr(reads, "cockpit_snapshots"):
            results[phase]["retained_cache"] = {
                name: {"entries": len(cache.entries), "accounted_bytes": cache.bytes,
                       "entry_cap": cache.limit, "byte_cap": cache.bytes_limit}
                for name, cache in (("cockpit", reads.cockpit_snapshots),
                                    ("league", ps._pm12_league_snapshots),
                                    ("fleet", ps._persona_fleet_snapshots))
            }
    output = os.getenv("COCKPIT_FANOUT_OUTPUT")
    if output:
        Path(output).write_text(json.dumps(results, indent=2))


def test_payloads_match_uncached_copying_and_fastapi_encoding(hosted_client, monkeypatch):
    """Independent route responses compare every nonvolatile field recursively.

    The reference recomputes the league, uses independent rows, disables all
    new snapshot reuse and returns dicts through FastAPI's original encoder.
    A separately archived pre-change revision is also profiled in evidence.
    """
    client, server = hosted_client
    auth = {"Authorization": source._make_auth_header()}
    optimized = {r: stable(client.get(r, headers=auth).json()) for r in ROUTES}
    monkeypatch.setattr(reads, "reusable_read_snapshot", lambda key, compute: compute())
    monkeypatch.setattr(ps, "reusable_read_snapshot", lambda key, compute: compute())
    monkeypatch.setattr(ps, "_pm12_borrowed_league_rows", lambda *, tenant_id: ps._pm12_persona_league_rows(
        tenant_id=tenant_id, include_route_policy=False, include_health=False, include_allowed_actions=False,
    ))
    ps._persona_fleet_shared_cache_clear()
    for route in client.app.routes:
        call = getattr(getattr(route, "dependant", None), "call", None)
        if call and getattr(call, "__wrapped__", None) and route.path in {r.split("?")[0] for r in ROUTES}:
            monkeypatch.setattr(route.dependant, "call", call.__wrapped__)
    reference = {}
    for route in ROUTES:
        response = client.get(route, headers=auth)
        assert response.status_code == 200, (route, response.text)
        reference[route] = stable(response.json())
    assert optimized == reference


@pytest.mark.parametrize("hosted_client", [165, 1165], indirect=True)
def test_warm_requests_do_no_history_projection_or_owner_reads(hosted_client, monkeypatch):
    client, server = hosted_client
    auth = {"Authorization": source._make_auth_header()}
    # Deterministic counts within one reuse window, independent of test-host load.
    for cache in (reads.cockpit_snapshots, ps._pm12_league_snapshots, ps._persona_fleet_snapshots):
        monkeypatch.setattr(cache, "clock", lambda: 1000.0)
    for route in ROUTES[:7]:
        assert client.get(route, headers=auth).status_code == 200
    initial_calls = server.snapshot_counts()
    ledger_calls = server.ledger.calls

    def unexpected(*args, **kwargs):
        pytest.fail("warm request recomputed a shared history projection")

    for name in ("_pm12_persona_league_rows", "_pm12_persona_league_ranking_item",
                 "_persona_record_for_provisioning", "_project_persona_fleet_row_impl"):
        monkeypatch.setattr(ps, name, unexpected)
    # No whole-history deepcopy is allowed on any route in the warm fanout.
    deepcopy = copy.deepcopy
    copied = []

    def count_copy(value, *args, **kwargs):
        if isinstance(value, list) and len(value) >= 165:
            copied.append(len(value))
        return deepcopy(value, *args, **kwargs)

    monkeypatch.setattr(copy, "deepcopy", count_copy)
    with ThreadPoolExecutor(max_workers=7) as pool:
        results = list(pool.map(lambda r: client.get(r, headers=auth), ROUTES[:7]))
    assert [r.status_code for r in results] == [200] * 7
    assert not copied
    assert server.snapshot_counts() == initial_calls
    assert server.ledger.calls == ledger_calls
    assert reads.cockpit_snapshots.bytes <= reads.cockpit_snapshots.bytes_limit


def test_snapshot_entry_byte_and_ttl_limits(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(reads.time, "monotonic", lambda: now[0])
    snapshots = reads.ReadSnapshots(entries=2, bytes_limit=2048, ttl=10)
    calls = Counter()

    def read(key, value="value"):
        def compute():
            calls[key] += 1
            return value
        return snapshots.read(key, compute)

    assert read("a") == read("a")
    read("b")
    read("c")
    assert len(snapshots.entries) == 2 and "a" not in snapshots.entries
    assert snapshots.bytes <= 2048
    read("large", "x" * 4096)
    assert "large" not in snapshots.entries
    now[0] += 10.01
    read("b")
    assert calls["b"] == 2
    assert len(snapshots.entries) == 1
    # Oversized values are not retained; failures cannot become success hits.
    for _ in range(2):
        with pytest.raises(ValueError):
            snapshots.read("error", lambda: (_ for _ in ()).throw(ValueError("owner unavailable")))
    assert "error" not in snapshots.entries


@pytest.mark.parametrize("route,cache_name", [
    ("/bff/management/persona-league", "_pm12_league_snapshots"),
    ("/bff/management/persona-fleet", "_persona_fleet_snapshots"),
])
def test_persona_snapshot_keys_retain_only_caller_digest(hosted_client, route, cache_name):
    client, _ = hosted_client
    caller = source._make_auth_header()
    assert client.get(route, headers={"Authorization": caller}).status_code == 200
    keys = list(getattr(ps, cache_name).entries)
    assert keys
    digest = hashlib.sha256(caller.encode()).digest()
    assert all(digest in key for key in keys)
    assert all(caller not in key for key in keys)


def test_snapshot_caller_tenant_and_command_isolation():
    calls = []
    reads.cockpit_snapshots.clear()
    enabled = reads.cockpit_read_reuse.set(True)
    auth = reads.authorization.set("Bearer local-fixture-a")
    tenant = reads.selected_tenant.set("tenant-a")
    try:
        def get():
            return reads.reusable_read_snapshot("scope", lambda: (calls.append(1), len(calls))[1])
        assert get() == get() == 1
        reads.selected_tenant.set("tenant-b")
        assert get() == 2
        reads.authorization.set("Bearer local-fixture-b")
        assert get() == 3
        reads.cockpit_read_reuse.set(False)  # commands and unlisted routes
        assert get() == 4 and get() == 5
    finally:
        reads.selected_tenant.reset(tenant)
        reads.authorization.reset(auth)
        reads.cockpit_read_reuse.reset(enabled)
        reads.cockpit_snapshots.clear()
