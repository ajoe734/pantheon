"""CPU evidence and deterministic work budgets for the second cockpit repair.

All network owners are the #8058 loopback fixture. Profiling is diagnostic;
timings are never CI thresholds. Set COCKPIT_IDLE_PROFILE_OUTPUT to save facts.
"""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import json
import os
from pathlib import Path
import threading
import time

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.tests.test_cockpit_fanout_cpu import (
    hosted_client, ROUTES, stable, source,
)

_profile_route = ContextVar("cpu_evidence_route", default=None)


def test_profile_cold_concurrent_routes(hosted_client):
    client, server = hosted_client
    auth = {"Authorization": source._make_auth_header()}
    local = threading.local()
    rows = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))

    def trace(frame, event, arg):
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
            if route and ("/bff/" in code.co_filename and "/tests/" not in code.co_filename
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
