"""CPU evidence and deterministic work budgets for the second cockpit repair.

All network owners are the #8058 loopback fixture. Profiling is diagnostic;
timings are never CI thresholds. Set COCKPIT_IDLE_PROFILE_OUTPUT to save facts.
"""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import asyncio
from contextlib import contextmanager
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
import time
import sys
from types import SimpleNamespace


DEFAULT_HOSTED_CONTROL_ROOM_ROUTES = (
    "cockpit",
    "portfolio-book",
    "quarterly-ranking",
    "quarterly-ranking/formula",
    "data-sources/summary?page_size=200",
    "shell-summary",
)


def hosted_acceptance(argv=None):
    """Stdlib-only read-only probe, runnable inside the BFF container.

    python tests/test_cockpit_idle_and_routes_cpu.py --pid 1 --base-url http://127.0.0.1:8000
    COCKPIT_AUTHORIZATION contains the existing read-only session header.
    Before deployment run the same command with --idle-only. Output is stdout.
    """
    import argparse
    import statistics
    import urllib.error
    import urllib.request
    parser = argparse.ArgumentParser(description=hosted_acceptance.__doc__)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--idle-only", action="store_true")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--interval-seconds", type=float, default=20.0)
    parser.add_argument("--idle-seconds", type=float, default=60.0)
    parser.add_argument("--routes", default=",".join(DEFAULT_HOSTED_CONTROL_ROOM_ROUTES))
    args = parser.parse_args(argv)
    hz = os.sysconf("SC_CLK_TCK")

    def stat(path):
        text = path.read_text()
        fields = text.rsplit(")", 1)[1].split()
        return {"cpu": (int(fields[11]) + int(fields[12])) / hz,
                "start_ticks": int(fields[19]), "name": text.split("(", 1)[1].rsplit(")", 1)[0]}

    def sample():
        root = Path(f"/proc/{args.pid}")
        result = {"process": stat(root / "stat"), "threads": {}}
        for path in (root / "task").glob("*/stat"):
            try:
                result["threads"][path.parent.name] = stat(path)
            except FileNotFoundError:
                pass  # A request worker exited while sampling.
        return result

    def delta(before, after):
        threads = {}
        for tid, row in after["threads"].items():
            old = before["threads"].get(tid, {})
            threads[tid] = {"name": row["name"], "cpu_seconds": row["cpu"] - (
                old.get("cpu", 0) if old.get("start_ticks") == row["start_ticks"] else 0)}
        return {"cpu_seconds": after["process"]["cpu"] - before["process"]["cpu"],
                "threads": threads, "before": before, "after": after}

    def extract_cockpit_surfaces(body):
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return None, ["cockpit_invalid_json"]
        surfaces = ((payload.get("meta") or {}).get("surfaces")) if isinstance(payload, dict) else None
        if not isinstance(surfaces, dict):
            return None, ["cockpit_missing_surfaces"]
        summary = {}
        read_timeouts = []
        for surface_name, info in sorted(surfaces.items()):
            if isinstance(info, dict):
                status = info.get("status")
                reason = info.get("reason")
            else:
                status = None
                reason = None
            summary[str(surface_name)] = {"status": status, "reason": reason}
            if reason == "read_timeout":
                read_timeouts.append(str(surface_name))
        return summary, read_timeouts

    before = sample()
    if args.idle_seconds > 0:
        time.sleep(args.idle_seconds)
    result = {"idle_60_seconds": delta(before, sample()), "rounds": []}
    if not args.idle_only:
        authorization = os.environ["COCKPIT_AUTHORIZATION"]
        routes = [r.strip().lstrip("/") for r in str(args.routes).split(",") if r.strip()]
        result["routes"] = routes

        def get(route):
            started = time.monotonic()
            request = urllib.request.Request(args.base_url.rstrip("/") + "/bff/management/" + route,
                                             headers={"Authorization": authorization}, method="GET")
            try:
                response = urllib.request.urlopen(request, timeout=30)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                body = response.read()
                row = {"route": route, "status": response.status, "bytes": len(body),
                       "wall_seconds": time.monotonic() - started}
                if route.split("?", 1)[0] == "cockpit":
                    surfaces, timeouts = extract_cockpit_surfaces(body)
                    row["cockpit_surfaces"] = surfaces
                    row["cockpit_read_timeouts"] = timeouts
                return row
        for index in range(args.rounds):
            started, before = time.monotonic(), sample()
            with ThreadPoolExecutor(max_workers=max(1, len(routes))) as pool:
                responses = list(pool.map(get, routes))
            round_entry = {"reads": responses, **delta(before, sample())}
            round_entry["body_bytes"] = {r["route"]: r["bytes"] for r in responses}
            cockpit_row = next((r for r in responses if r["route"].split("?", 1)[0] == "cockpit"), None)
            if cockpit_row is not None:
                round_entry["cockpit_surfaces"] = cockpit_row.get("cockpit_surfaces")
                round_entry["cockpit_read_timeouts"] = cockpit_row.get("cockpit_read_timeouts", [])
            else:
                round_entry["cockpit_surfaces"] = None
                round_entry["cockpit_read_timeouts"] = []
            result["rounds"].append(round_entry)
            if index < args.rounds - 1 and args.interval_seconds > 0:
                time.sleep(max(0.0, args.interval_seconds - (time.monotonic() - started)))
        result["median_slowest_seconds"] = statistics.median(
            max(row["wall_seconds"] for row in r["reads"]) for r in result["rounds"])
        result["median_cpu_seconds"] = statistics.median(r["cpu_seconds"] for r in result["rounds"])
        result["any_cockpit_read_timeout"] = any(
            bool(r.get("cockpit_read_timeouts"))
            or (
                any(row["route"].split("?", 1)[0] == "cockpit" for row in r["reads"])
                and r.get("cockpit_surfaces") is None
            )
            for r in result["rounds"]
        )
        result["bounds_pass"] = (
            all(row["status"] == 200 for r in result["rounds"] for row in r["reads"])
            and not result["any_cockpit_read_timeout"]
            and result["median_slowest_seconds"] < 4
            and result["median_cpu_seconds"] < 3.5
        )
    print(json.dumps(result, indent=2))
    return 0 if args.idle_only or result["bounds_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(hosted_acceptance())

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.tests.test_cockpit_fanout_cpu import (
    hosted_client, ROUTES, stable, source,
)
from services.control_plane.bff import downstream_health_monitor as health
from services.control_plane.bff.personas import service as ps

_profile_route = ContextVar("cpu_evidence_route", default=None)


@pytest.fixture
def production_profile_client(hosted_client, monkeypatch, _saved_evaluator_result_stub):
    """Seed evaluator-owned saved results before measuring reader-only work.

    The global test fixture wraps attach with a writer-side snapshot_record,
    deep-freeze and thaw. Those operations are not run by the production GET.
    Keep its saved results, but measure the original production attachment.
    No existing behavior test or assertion is changed.
    """
    import inspect
    client, server = hosted_client
    wrapper = ps._pm12_attach_ranking_snapshot
    original = inspect.getclosurevars(wrapper).nonlocals["attach"]
    for route in ROUTES[:7]:
        assert client.get(route, headers={"Authorization": source._make_auth_header()}).status_code == 200
    monkeypatch.setattr(ps, "_pm12_attach_ranking_snapshot", original)
    reads.cockpit_snapshots.clear()
    ps._pm12_league_rows_cache_clear()
    ps._persona_fleet_shared_cache_clear()
    server.reset_counts()
    server.ledger.calls = 0
    return client, server


def test_profile_cold_concurrent_routes(production_profile_client):
    client, server = production_profile_client
    auth = {"Authorization": source._make_auth_header()}
    local = threading.local()
    rows = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))
    sizing_nodes = Counter()

    def trace(frame, event, arg):
        if event == "c_call" and arg is sys.getsizeof and frame.f_code.co_name == "_snapshot_size":
            sizing_nodes[_profile_route.get()] += 1
        if event not in ("call", "return"):
            return
        stack = getattr(local, "stack", None)
        if stack is None:
            stack = local.stack = []
        if event == "call":
            stack.append([frame.f_code, time.thread_time(), 0.0, _profile_route.get()])
        elif stack and stack[-1][0] is frame.f_code:
            code, started, children, route = stack.pop()
            elapsed = time.thread_time() - started
            if stack:
                stack[-1][2] += elapsed
            if route and ("/services/" in code.co_filename and "/tests/" not in code.co_filename
                          or "/json/encoder.py" in code.co_filename
                          or code.co_filename.endswith("/copy.py")):
                key = f"{code.co_filename.split('/bff/')[-1]}:{code.co_firstlineno}:{code.co_name}"
                item = rows[route][key]
                item[0] += 1
                item[1] += max(0.0, elapsed - children)

    def get(route):
        token = _profile_route.set(route)
        try:
            started = time.perf_counter()
            response = client.get(route, headers=auth)
            assert response.status_code == 200, response.text
            return route, {"wall_seconds": time.perf_counter() - started,
                           "response_bytes": len(response.content),
                           "payload": stable(response.json())}
        finally:
            _profile_route.reset(token)

    threading.setprofile_all_threads(trace)
    started = time.process_time()
    try:
        with ThreadPoolExecutor(max_workers=7) as pool:
            results = dict(pool.map(get, ROUTES[:7]))
    finally:
        threading.setprofile_all_threads(None)
    cpu = time.process_time() - started
    for route, counts in rows.items():
        results[route]["sizing_nodes"] = sizing_nodes[route]
        results[route]["attributed_self_cpu_seconds"] = sum(v[1] for v in counts.values())
        results[route]["functions"] = sorted(
            ({"function": k, "calls": v[0], "self_cpu_seconds": v[1]} for k, v in counts.items()),
            key=lambda r: r["self_cpu_seconds"], reverse=True,
        )[:25]
    output = os.getenv("COCKPIT_IDLE_PROFILE_OUTPUT")
    if output:
        Path(output).write_text(json.dumps({"routes": results, "process_cpu_seconds": cpu,
                                            "owner_calls": server.snapshot_counts()}, indent=2))
    reference = os.getenv("COCKPIT_IDLE_BASELINE")
    if reference:
        before = json.loads(Path(reference).read_text())
        assert {r: d["payload"] for r, d in results.items()} == {
            r: d["payload"] for r, d in before["routes"].items()
        }


def test_measure_production_cold_fanout(production_profile_client):
    client, server = production_profile_client
    samples = []
    for _ in range(5):
        reads.cockpit_snapshots.clear()
        ps._pm12_league_rows_cache_clear()
        ps._persona_fleet_shared_cache_clear()
        server.reset_counts()
        server.ledger.calls = 0
        def get(route):
            start = time.perf_counter()
            response = client.get(route, headers={"Authorization": source._make_auth_header()})
            assert response.status_code == 200, response.text
            return route, {"wall_seconds": time.perf_counter() - start, "bytes": len(response.content)}
        cpu = time.process_time()
        with ThreadPoolExecutor(max_workers=7) as pool:
            routes = dict(pool.map(get, ROUTES[:7]))
        samples.append({"process_cpu_seconds": time.process_time() - cpu, "routes": routes,
                        "retained_bytes": reads.cockpit_snapshots.bytes,
                        "retained_entries": len(reads.cockpit_snapshots.entries)})
        assert server.snapshot_counts()["personas_collection"] == 1
        assert server.ledger.calls == 1
    output = os.getenv("COCKPIT_COLD_SAMPLES_OUTPUT")
    if output:
        Path(output).write_text(json.dumps(samples, indent=2))


def test_directory_wrapper_is_sized_only_at_its_owner_source(hosted_client, monkeypatch):
    client, server = hosted_client
    sized = Counter()
    transport_paths = set()
    original = reads._snapshot_size

    def count(value):
        key = value[0]
        if isinstance(key, tuple) and len(key) == 3 and isinstance(key[2], tuple):
            sized[key[2][0]] += 1
            if key[2][0] == "http_records":
                transport_paths.add(key[2][1].split("?", 1)[0])
        return original(value)

    monkeypatch.setattr(reads, "_snapshot_size", count)
    auth = {"Authorization": source._make_auth_header()}
    with ThreadPoolExecutor(max_workers=7) as pool:
        results = list(pool.map(lambda route: client.get(route, headers=auth), ROUTES[:7]))
    assert [r.status_code for r in results] == [200] * 7
    assert sized["persona_directory_list_shared"] == 0
    assert sized["pcr_personas"] == 1
    assert sized["persona_records_merged"] == 1
    assert not transport_paths.intersection({
        "/api/bindings", "/api/capital-pools", "/api/runtime-bindings", "/api/deployment/plans",
    })
    assert server.snapshot_counts()["personas_collection"] == 1
    assert server.ledger.calls == 1


def test_snapshot_sizing_skips_retained_subtree_and_charges_after_eviction(monkeypatch):
    import weakref
    monkeypatch.setattr(reads, "_snapshot_pools", weakref.WeakSet())
    now = [100.0]
    source_cache = reads.ReadSnapshots(clock=lambda: now[0])
    dto_cache = reads.ReadSnapshots(clock=lambda: now[0])
    child = [{"id": n, "values": list(range(100))} for n in range(100)]
    dto = {"items": child, "status": "ok"}
    exact = reads._snapshot_size(("dto", dto))
    source_cache.read("source", lambda: child)
    visited = Counter()
    getsizeof = reads.sys.getsizeof
    def count(value):
        visited[id(value)] += 1
        return getsizeof(value)
    monkeypatch.setattr(reads.sys, "getsizeof", count)
    assert dto_cache.read("dto", lambda: dto) is dto
    assert not any(visited[id(row)] or visited[id(row["values"])] for row in child)
    assert dto_cache.bytes >= exact  # charge remains safe if the source disappears
    source_cache.clear()
    assert dto_cache.bytes >= exact
    dto_cache.clear()
    visited.clear()
    dto_cache.read("dto", lambda: dto)
    assert all(visited[id(row)] == 1 for row in child)
    assert dto_cache.bytes == exact
    # Expired roots also cannot suppress validation or traversal.
    dto_cache.clear()
    source_cache.read("source", lambda: child)
    now[0] += 11
    visited.clear()
    dto_cache.read("dto", lambda: dto)
    assert all(visited[id(row)] == 1 for row in child)


def test_port_copies_only_recurse_into_containers_and_keep_isolation(monkeypatch):
    from services.control_plane.bff.ports import persona_capital_runtime as ports
    raw = {"scalars": list(range(1000)), "metadata": {"flags": (True, None, "ok")}}
    calls = []
    original = ports._deep_copy
    def count(value):
        calls.append(type(value))
        return original(value)
    monkeypatch.setattr(ports, "_deep_copy", count)
    copied = ports._deep_copy(raw)
    assert calls == [dict, list, dict, tuple]
    assert copied == {"scalars": list(range(1000)), "metadata": {"flags": [True, None, "ok"]}}
    copied["scalars"].clear()
    copied["metadata"]["flags"].append("changed")
    assert raw["scalars"] == list(range(1000))
    assert raw["metadata"]["flags"] == (True, None, "ok")


def test_fleet_http_encodes_borrowed_payload_without_clone(hosted_client, monkeypatch):
    client, _ = hosted_client
    clones = []
    original = ps._clone_json_value
    def count(value):
        if isinstance(value, dict) and isinstance(value.get("data"), dict) and "items" in value["data"]:
            clones.append(1)
        return original(value)
    monkeypatch.setattr(ps, "_clone_json_value", count)
    auth = {"Authorization": source._make_auth_header()}
    first = client.get("/bff/management/persona-fleet", headers=auth)
    second = client.get("/bff/management/persona-fleet", headers=auth)
    assert first.status_code == second.status_code == 200
    assert stable(first.json()) == stable(second.json())
    assert clones == []


def test_background_ledger_decodes_only_candidate_states_each_tick(hosted_client, monkeypatch):
    from services.control_plane.bff.persona_provisioning import PostgresPersonaProvisioningStore
    _, server = hosted_client
    records = server.ledger.records
    queries, decoded, candidates = [], [], Counter()
    fail = [False]
    class Cursor:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def execute(self, sql, params):
            assert "WHERE state = ANY(%s) ORDER BY created_at ASC, persona_id ASC" in sql
            queries.append(params[0])
            self.states = params[0]
        def fetchall(self):
            rows = [r for r in records if r.state in self.states]
            decoded.append(len(rows))
            return [tuple(getattr(r, k) for k in PostgresPersonaProvisioningStore._RECORD_FIELDS) for r in rows]
    class Connection(Cursor):
        def cursor(self):
            return Cursor()
    def connect(_):
        if fail[0]:
            raise RuntimeError("owner unavailable")
        return Connection()
    store = object.__new__(PostgresPersonaProvisioningStore)
    store.dsn, store.schema, store._connect = "fixture", "bff", connect
    monkeypatch.setattr(ps, "_persona_provisioning_store", lambda: store)
    monkeypatch.setattr(ps, "_get_active_write_owner", lambda: object())
    monkeypatch.setattr(ps, "_persona_owner_supports_paper_enrollment", lambda _: True)
    def enrollment(record, *a, **k):
        candidates["enrollment"] += 1
        return False
    def renewal(record):
        candidates["renewal"] += 1
        return True  # existing trader-book exclusion prevents any write
    monkeypatch.setattr(ps, "_is_paper_enrollment_record_actionable", enrollment)
    monkeypatch.setattr(ps, "_is_trader_paper_book_ledger_row", renewal)
    for _ in range(4):  # unchanged inputs across four simulated 5 s ticks
        assert ps._reconcile_paper_enrollment_once() == 0
        assert ps._reconcile_paper_risk_policy_renewal_once() == 0
    assert decoded == [5, 4] * 4  # formerly 170 + 170 decoded on each tick
    assert candidates == {"enrollment": 20, "renewal": 16}
    fail[0] = True
    assert ps._reconcile_paper_enrollment_once() == 0
    assert ps._reconcile_paper_risk_policy_renewal_once() == 0
    assert len(queries) == 8
    fail[0] = False
    records[-1].state = "succeeded"  # another replica's transition: next tick sees it
    assert ps._reconcile_paper_enrollment_once() == 0
    assert ps._reconcile_paper_risk_policy_renewal_once() == 0
    assert decoded[-2:] == [6, 5]


def test_unchanged_health_registry_is_resolved_per_pass_not_per_target(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PANTHEON_BFF_HEALTH_TARGETS_JSON", json.dumps({
        f"owner-{n}": f"http://owner-{n}.invalid" for n in range(32)
    }))
    monitor = health.DownstreamHealthMonitor(state_path=str(tmp_path / "health.sqlite3"))
    registry_calls, probes = [], []
    tick = [datetime.now(timezone.utc)]
    monkeypatch.setattr(health, "_utc_now_rfc3339", lambda: tick[0].isoformat())
    original = monitor._configured_target_json

    def registry():
        registry_calls.append(1)
        return original()

    def probe(url, timeout):
        probes.append(url)
        return True, 200, ""

    monkeypatch.setattr(monitor, "_configured_target_json", registry)
    monkeypatch.setattr(health, "_probe_http", probe)
    monkeypatch.setattr(health, "_probe_file_health", lambda *a, **k: (True, 200, ""))
    # Exercise the real probe, result handling, SQLite store and heartbeat
    # composition across four simulated 30-second ticks. No HTTP writer.
    monkeypatch.setattr(health, "_post_json", lambda *a, **k: (True, 200))

    async def run():
        for _ in range(4):
            await monitor._probe_all()
            tick[0] += timedelta(seconds=30)
    asyncio.run(run())
    assert len(registry_calls) == 4  # one parse per pass, including event/heartbeat composition
    assert len(probes) == 32 * 4


def test_empty_health_flush_does_no_executor_work_then_flushes_new_samples(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_BFF_HEALTH_TARGETS_JSON", '{"owner":"http://owner.invalid"}')
    monitor = health.DownstreamHealthMonitor(state_path=str(tmp_path / "health.sqlite3"),
                                           telemetry_service_jwt="local-fixture-token")
    calls = []
    original = monitor.flush_outcomes_sync

    def flush():
        calls.append(1)
        return original()

    monkeypatch.setattr(monitor, "flush_outcomes_sync", flush)

    async def run():
        for _ in range(60):
            assert await monitor.flush_outcomes() == []
        assert calls == []
        monitor.record_downstream_outcome(target_name="owner", ok=True, status_code=200)
        await monitor.flush_outcomes()
        assert len(calls) == 1
        assert monitor.pending_outcome_stats()["pending_samples"] == 0
        assert monitor._store.list_probes()["owner"].ok
    asyncio.run(run())


def test_probe_registry_is_released_on_failure_and_not_inherited_by_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "fixture-no-database")
    monitor = health.DownstreamHealthMonitor(state_path=str(tmp_path / "health.sqlite3"))
    async def failed(_targets):
        assert monitor._probe_registry.get() is not None
        raise ValueError("failed probe")
    monkeypatch.setattr(monitor, "_probe_targets", failed)
    async def heartbeat(**kwargs):
        assert monitor._probe_registry.get() is None
    monkeypatch.setattr(monitor, "_loop_12_writer_for", lambda _: SimpleNamespace(record_heartbeat=heartbeat))
    async def run():
        with pytest.raises(ValueError, match="failed probe"):
            await monitor._probe_all()
        assert monitor._probe_registry.get() is None
        token = monitor._probe_registry.set({})
        try:
            monitor.publish_loop_12_controller_truth(state={"targets": {}, "overall_ok": True})
            await monitor._loop_12_truth_task
            assert monitor._probe_registry.get() == {}
            assert monitor._loop_12_truth["status"] == "published"
        finally:
            monitor._probe_registry.reset(token)
    asyncio.run(run())


def test_profile_background_jobs(hosted_client, tmp_path, monkeypatch):
    """Measure real job bodies with local owners; never infer hosted thread names.

    PostgreSQL/network boundaries are injected. Costs include local SQLite and
    loopback HTTP, not remote owner CPU. Mutation ports only record calls.
    """
    from services.control_plane.bff.auth.service import ProviderReadinessCache
    from services.control_plane.bff.core import lifespan
    from services.control_plane.bff.agora.evidence.worker import run_extraction_batch
    from services.control_plane.bff.events.router import _default_frontend_bff_event_stream

    client, server = hosted_client
    base_url = f"http://127.0.0.1:{server.port}"
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PANTHEON_BFF_HEALTH_TARGETS_JSON", json.dumps({
        f"owner-{n}": f"{base_url}/owner-{n}" for n in range(32)
    }))
    # Remove inherited target URL configuration: only this loopback fixture
    # and local worker heartbeat files may be probed.
    for name in list(os.environ):
        if name.startswith("PANTHEON_") and name.endswith("_URL"):
            monkeypatch.setenv(name, base_url)
    monitor = health.DownstreamHealthMonitor(state_path=str(tmp_path / "health.sqlite3"))
    monkeypatch.setattr(health, "_probe_file_health", lambda *a, **k: (True, 200, ""))
    monkeypatch.setattr(health, "_post_json", lambda *a, **k: (True, 200))

    samples, counts = {}, Counter()

    def measure(name, fn, cadence, iterations=3):
        values = []
        for _ in range(iterations):
            started = time.process_time()
            fn()
            values.append(time.process_time() - started)
        samples[name] = {"cpu_seconds_per_run": values, "cadence_seconds": cadence}

    def provider():
        counts["provider_reads"] += 1
        return reads.http_request_json(base_url + "/provider-status")

    cache = ProviderReadinessCache(probe=provider)
    measure("provider_readiness", lambda: asyncio.run(cache.refresh()), 30)

    # Startup-only JWKS fetch through the actual auth cache, with local bytes.
    monkeypatch.setenv("PANTHEON_BFF_JWKS_URI", base_url + "/jwks")
    measure("jwks_prewarm", lifespan._prewarm_jwks_cache, None, iterations=1)

    tick = [datetime.now(timezone.utc)]
    monkeypatch.setattr(health, "_utc_now_rfc3339", lambda: tick[0].isoformat())
    def run_probe():
        asyncio.run(monitor._probe_all())
        tick[0] += timedelta(seconds=30)
    measure("health_probe_and_loop12_composition", run_probe, 30)
    measure("outcome_flush_empty", lambda: asyncio.run(monitor.flush_outcomes()), 1)
    measure("delivery_poll_empty", monitor._deliver_due_sync, 1)
    measure("storage_maintenance", monitor._maintain_storage_sync, health._STORAGE_MAINTENANCE_INTERVAL_SECONDS)

    writer = monitor._loop_12_writer_for("local-profile-no-database")
    async def record_local(record):
        merged = writer.store._merge_record(None, record, now=datetime.now(timezone.utc))
        writer.store.validate_record(merged)
        counts["loop12_owner_writes"] += 1
    monkeypatch.setattr(writer.store, "upsert_record", record_local)
    measure("loop12_heartbeat_writer", lambda: asyncio.run(writer.record_heartbeat(
        loop_id="bff_health_monitoring", truth_level="reconciled_live_proof",
        desired_state={"present": True, "source": "fixture", "checked_at": "2026-11-30T00:00:00Z"},
        downstream_actual_state={"status": "ready", "source": "fixture", "checked_at": "2026-11-30T00:00:00Z"},
    )), 30)
    measure("startup_replay_empty", lambda: lifespan.replay_submitted_commands(
        SimpleNamespace(_get_all_commands=lambda: []), lambda _: None,
    ), None, iterations=1)

    # Full reconciler scan/projection on the 170 typed ledger records. Keep
    # pending state pending; terminal persistence/owner writes are recording ports.
    def list_all():
        counts["ledger_scans"] += 1
        counts["ledger_rows_materialized"] += len(server.ledger.records)
        return copy.deepcopy(server.ledger.records)
    monkeypatch.setattr(server.ledger, "list_all", list_all, raising=False)
    def list_in_states(states):
        counts["ledger_scans"] += 1
        rows = [r for r in server.ledger.records if r.state in states]
        counts["ledger_rows_materialized"] += len(rows)
        return copy.deepcopy(rows)
    monkeypatch.setattr(server.ledger, "list_in_states", list_in_states, raising=False)
    monkeypatch.setattr(server.ledger, "list_non_terminal", lambda **k: [server.ledger.records[4]], raising=False)
    monkeypatch.setattr(ps, "_persona_readback_snapshot", lambda: ({}, [], []))
    monkeypatch.setattr(ps, "_persist_persona_provisioning_terminal_transition", lambda *a, **k: counts.update(["terminal_writes"]))
    # Already enrolled succeeded records; no invented new provisioning work.
    for record in server.ledger.records:
        if record.state == "succeeded":
            record.references["paper_enrollment"] = {
                "status": "enrolled", "steps": {"publish": {"status": "current"}},
            }
            record.references["paper_risk_policy_renewal"] = {"next_check_at": "2099-01-01T00:00:00Z"}
    token = reads.authorization.set(source._make_auth_header())
    try:
        measure("persona_provisioning_pass", ps._reconcile_persona_provisioning_pass, 5)
    finally:
        reads.authorization.reset(token)

    # The durable discovery SQL executes through an injected empty owner. The
    # row/lease scan belongs to PostgreSQL; it is not charged to BFF Python.
    class EmptyInbox:
        backend = "postgres"
        _inbox_table = "agora.dataset_inbox"

        @contextmanager
        def _connect(self):
            counts["evidence_discovery_reads"] += 1
            yield SimpleNamespace(execute=lambda *a, **k: SimpleNamespace(fetchall=lambda: []))
    measure("agora_evidence_empty", lambda: run_extraction_batch(EmptyInbox(), worker_id="local-profile"), 5)

    # A disconnected SSE generator does no work; connected liveness clients
    # format one heartbeat/15s and queue-backed channels await new events.
    async def sse_tick():
        async def no_wait(seconds):
            counts["sse_waits"] += 1
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "sleep", no_wait)
            stream = _default_frontend_bff_event_stream(("system",))
            await anext(stream)
            await anext(stream)
            await stream.aclose()
    measure("sse_connected_heartbeat", lambda: asyncio.run(sse_tick()), 15)
    output = os.getenv("COCKPIT_BACKGROUND_OUTPUT")
    if output:
        Path(output).write_text(json.dumps({"jobs": samples, "counts": counts,
                                           "owner_calls": server.snapshot_counts()}, indent=2))
    assert counts["provider_reads"] == 3
    assert counts["evidence_discovery_reads"] == 3
    assert counts["sse_waits"] == 3


def test_hosted_acceptance_probe_records_surfaces_and_fails_on_read_timeout(monkeypatch, capsys):
    """AC5: hosted_acceptance() reads the six served control-room routes, records body sizes
    and cockpit meta.surfaces status/reason per round, and fails bounds_pass on any read_timeout.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"round": 0, "inject_timeout": False, "seen_paths": []}
    lock = threading.Lock()

    class StubHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_GET(self):
            with lock:
                state["seen_paths"].append(self.path)
                inject = state["inject_timeout"]
            if self.path == "/bff/management/cockpit":
                surfaces = {
                    "management_cockpit": {"status": "degraded" if inject else "ok", "reason": "read_timeout" if inject else None},
                    "human_inbox": {"status": "unavailable" if inject else "ok", "reason": "read_timeout" if inject else None},
                    "runtime_health": {"status": "ok"},
                }
                body = json.dumps({"data": {"id": "management-cockpit"}, "meta": {"surfaces": surfaces}}).encode("utf-8")
            else:
                body = json.dumps({"data": {"route": self.path}, "meta": {}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("COCKPIT_AUTHORIZATION", "Bearer test-readonly")

        # 1. Clean 2-round run passes bounds_pass and records all six routes + bytes + cockpit surfaces
        rc_ok = hosted_acceptance([
            "--pid", str(os.getpid()),
            "--base-url", base_url,
            "--rounds", "2",
            "--interval-seconds", "0",
            "--idle-seconds", "0",
        ])
        out_ok = json.loads(capsys.readouterr().out)
        assert rc_ok == 0
        assert out_ok["bounds_pass"] is True
        assert out_ok["any_cockpit_read_timeout"] is False
        assert out_ok["routes"] == [
            "cockpit", "portfolio-book", "quarterly-ranking",
            "quarterly-ranking/formula", "data-sources/summary?page_size=200", "shell-summary",
        ]
        assert set(state["seen_paths"]) == {
            "/bff/management/" + route for route in DEFAULT_HOSTED_CONTROL_ROOM_ROUTES
        }
        assert len(out_ok["rounds"]) == 2
        for rnd in out_ok["rounds"]:
            assert set(rnd["body_bytes"].keys()) == set(DEFAULT_HOSTED_CONTROL_ROOM_ROUTES)
            assert all(b > 0 for b in rnd["body_bytes"].values())
            assert rnd["cockpit_surfaces"]["runtime_health"] == {"status": "ok", "reason": None}
            assert rnd["cockpit_read_timeouts"] == []

        # 2. Any cockpit surface with reason == "read_timeout" makes bounds_pass False and exit 1
        state["inject_timeout"] = True
        rc_fail = hosted_acceptance([
            "--pid", str(os.getpid()),
            "--base-url", base_url,
            "--rounds", "2",
            "--interval-seconds", "0",
            "--idle-seconds", "0",
        ])
        out_fail = json.loads(capsys.readouterr().out)
        assert rc_fail == 1
        assert out_fail["bounds_pass"] is False
        assert out_fail["any_cockpit_read_timeout"] is True
        assert out_fail["rounds"][0]["cockpit_surfaces"]["human_inbox"] == {
            "status": "unavailable",
            "reason": "read_timeout",
        }
        assert "human_inbox" in out_fail["rounds"][0]["cockpit_read_timeouts"]
    finally:
        server.shutdown()
        server.server_close()
