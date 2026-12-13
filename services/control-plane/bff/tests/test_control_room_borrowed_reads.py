"""Round 7: borrowed GET values, bounded retention and exact owner filtering.

No BFF main imports. CPU measurement is opt-in; required checks assert facts.
"""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import threading
import time

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.ports import lifecycle_telemetry_governance as ltg
from services.control_plane.bff.ports import persona_capital_runtime as pcr
from services.control_plane.bff.ports import job_read, ooda_management
from services.control_plane.bff import persona_provisioning as pp
from services.control_plane.bff.tests import test_cockpit_hosted_scale_routes as hs
from services.control_plane.bff.tests import test_pm12_request_scoped_reads as source
from services.control_plane.bff.tests import test_control_room_cpu_inventory as inventory

@pytest.fixture
def calibrated_control_room_client(request, monkeypatch, tmp_path, _saved_evaluator_result_stub):
    history = getattr(request, "param", False)
    if history:
        from services.control_plane.bff.tests.test_shell_summary_jobs_read import _historical_jobs
        original = hs.calibrated_control_room_dataset
        def dataset():
            result = original()
            for name in ("research_worker_gateway", "research_orchestrator", "training_session", "policy_learning"):
                result["jobs_by_source"][name] = _historical_jobs(name)
            return result
        monkeypatch.setattr(hs, "calibrated_control_room_dataset", dataset)
    for client, server in hs.calibrated_control_room_client.__wrapped__(monkeypatch, tmp_path, _saved_evaluator_result_stub):
        server.job_history = history
        yield client, server

BASE = "850424663"
VOLATILE = {"snapshot_at", "observed_time", "last_known_at", "last_confirmed_at", "checked_at", "computed_at"}
SHARED_COUNTS = ("governance_approvals_collection", "evolution_decisions_collection", "incidents_collection", "deployment_plans_collection")


def stable(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=vars).encode()).hexdigest()


class MutationAudit:
    def __init__(self):
        self.values = {}
        self.lock = threading.Lock()

    def remember(self, value):
        with self.lock:
            if id(value) not in self.values:
                self.values[id(value)] = (value, stable(value))
        return value

    def check(self):
        with self.lock:
            for value, digest in self.values.values():
                assert stable(value) == digest, "borrowed owner value mutated"


def normalize(value):
    if isinstance(value, dict):
        return {k: "<TS>" if k in VOLATILE and isinstance(v, str) else normalize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    return value


def round_reads(client, server):
    hs._clear_all_caches(server)
    auth = {"Authorization": source._make_auth_header()}
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = dict(pool.map(lambda r: (r, client.get(r, headers=auth)), hs.CONTROL_ROOM_SIX_ROUTES))
    assert all(r.status_code == 200 for r in responses.values())
    return {route: normalize(resp.json()) for route, resp in responses.items()}


def test_borrowed_sources_unchanged_after_six_reads_and_other_consumers(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    audit = MutationAudit()
    original_copy = pcr._deep_copy
    original_json_copy = ltg.DomainTelemetryPort._copy_json_value
    original_directory = pp.PostgresPersonaProvisioningStore.list_for_directory

    def row(value):
        if reads.cockpit_read_reuse.get():
            audit.remember(value)
        return original_copy(value)

    def telemetry(value):
        if reads.cockpit_read_reuse.get():
            audit.remember(value)
        return original_json_copy(value)

    def directory(self, *args, **kwargs):
        result = original_directory(self, *args, **kwargs)
        for record in result:
            audit.remember(record)
        return result

    monkeypatch.setattr(pcr, "_deep_copy", row)
    monkeypatch.setattr(ltg.DomainTelemetryPort, "_copy_json_value", staticmethod(telemetry))
    monkeypatch.setattr(pp.PostgresPersonaProvisioningStore, "list_for_directory", directory)
    for _ in range(5):
        round_reads(client, server)
        audit.check()
        assert all(server.snapshot_counts()[name] == 1 for name in SHARED_COUNTS)
    # Every GET allowed to borrow plus standalone consumers from the inventory.
    # Non-opted-in routes still receive detached copies (command compatibility).
    auth = {"Authorization": source._make_auth_header()}
    routes = sorted(reads._COCKPIT_READ_PATHS | set(inventory.SOLO_SECTION_ROUTES))
    for route in routes:
        response = client.get(route, headers=auth)
        assert response.status_code == 200, (route, response.text[:200])
        audit.check()
    assert len(audit.values) > 170
    # The detector must catch a real nested mutation, not merely an outer-row edit.
    nested = next(v for v, _ in audit.values.values() if isinstance(v, dict) and isinstance(v.get("positions"), list) and v["positions"])
    nested["positions"][0]["mutation_probe"] = True
    with pytest.raises(AssertionError, match="borrowed owner value mutated"):
        audit.check()
    del nested["positions"][0]["mutation_probe"]
    audit.check()



def test_shared_collections_partition_caller_tenant_scope_and_never_retain_failures():
    reads.cockpit_snapshots.clear()
    calls = []
    raw = {"decision_id": "apv-isolation", "decision_state": "under_review", "evidence_refs": ["ev:one"]}
    borrow = reads.cockpit_read_reuse.set(True)
    auth = reads.authorization.set("Bearer operator-a")
    tenant = reads.selected_tenant.set("tenant-a")
    def get(scope):
        with reads.request_read_scope():
            return reads.cached_owner_call(("approval_records", scope), lambda: (calls.append(1), [dict(raw)])[1])
    try:
        first = get("all")
        assert get("all") is first
        assert get("pending") is not first
        reads.selected_tenant.set("tenant-b")
        assert get("all") is not first
        reads.selected_tenant.set("tenant-a")
        reads.authorization.set("Bearer operator-b")
        assert get("all") is not first
        assert len(calls) == 4
        def fail():
            calls.append(1)
            raise RuntimeError("owner failed")
        for _ in range(2):
            with reads.request_read_scope(), pytest.raises(RuntimeError, match="owner failed"):
                reads.cached_owner_call(("approval_records", "failed"), fail)
        assert len(calls) == 6
    finally:
        reads.selected_tenant.reset(tenant)
        reads.authorization.reset(auth)
        reads.cockpit_read_reuse.reset(borrow)
        reads.cockpit_snapshots.clear()


def test_snapshot_size_once_on_hits_and_real_caps(calibrated_control_room_client, monkeypatch):
    _, server = calibrated_control_room_client
    samples = []
    size = reads._snapshot_size
    monkeypatch.setattr(reads, "_snapshot_size", lambda v: (samples.append(id(v)), size(v))[1])
    pool = reads.ReadSnapshots(entries=2, bytes_limit=4096, ttl=10)
    value = {"items": [{"name": "small"}]}
    assert pool.read("a", lambda: value) is value
    for _ in range(5):
        assert pool.read("a", lambda: pytest.fail("hit recomputed")) is value
    assert len(samples) == 1
    # Same byte cap as the pre-change pool; real hosted telemetry is oversized.
    large = server.dataset["telemetry_summaries"]
    assert pool.read("large", lambda: large) is large
    assert "large" not in pool.entries and pool.bytes <= pool.bytes_limit
    store = server.provisioning_store
    hs._clear_all_caches(server)
    directory_sizes = []
    size_directory = store._directory_size
    monkeypatch.setattr(store, "_directory_size", lambda v: (directory_sizes.append(1), size_directory(v))[1])
    token = reads.cockpit_read_reuse.set(True)
    try:
        a = store.list_for_directory("tenant-dev")
        b = store.list_for_directory("tenant-dev")
        assert a[0] is b[0]
        assert len(directory_sizes) == 1
        hs._clear_all_caches(server)
        monkeypatch.setattr(store, "_DIRECTORY_MAX_ENTRY_BYTES", 4096)
        store.list_for_directory("tenant-dev")
        store.list_for_directory("tenant-dev")
        assert store._directory_cache["tenant-dev"][1] is None
        assert store._directory_cache_bytes == 0
        assert len(directory_sizes) == 2  # negative entry avoids repeated sizing
    finally:
        reads.cockpit_read_reuse.reset(token)


@pytest.mark.parametrize("state", ["proposed", "under_review", "reviewed", "pending", "in_review", "approved", "rejected", "cancelled", "expired", "decided", "superseded", "revoked", "", None])
def test_pending_borrow_filter_matches_owner_query(state, monkeypatch):
    from services.control_plane.bff.governance import approval_owner
    raw = [{"decision_id": "apv-state", "decision_state": state, "tenant_id": "tenant-dev", "evidence_refs": ["evidence:1"]}]
    def owner_call(method, path, authorization, **kwargs):
        states = (kwargs.get("query") or {}).get("decision_state")
        return [r for r in raw if not states or str(r["decision_state"] or "").lower() in states.split(",")]
    monkeypatch.setattr(approval_owner, "call_owner", owner_call)
    auth = reads.authorization.set("Bearer filter-test")
    borrow = reads.cockpit_read_reuse.set(False)
    try:
        expected = reads.pending_approval_records()
        reads.cockpit_read_reuse.set(True)
        assert reads.pending_approval_records() == expected
    finally:
        reads.cockpit_read_reuse.reset(borrow)
        reads.authorization.reset(auth)


@contextmanager
def baseline(monkeypatch, server):
    """Restore exact pre-task functions, never the inventory's unsafe patches.

    Only the opt-in paired measurement needs git history; CI never runs it.
    Fixture owner status/limit behavior is identical on both sides.
    """
    targets = [
        (reads, "core/owner_reads.py", None, ["cached_owner_call", "pending_approval_records", "approval_records_by_ids", "read_evolution_records"]),
        (pcr, "ports/persona_capital_runtime.py", None, ["_deep_copy"]),
        (ltg, "ports/lifecycle_telemetry_governance.py", "DomainTelemetryPort", ["_copy_json_value"]),
        (pp, "persona_provisioning.py", "PostgresPersonaProvisioningStore", ["list_for_directory"]),
        (job_read, "ports/job_read.py", "JobReadPort", ["_fetch_source_records"]),
        (ooda_management, "ports/ooda_management.py", "ManagementReviewQueuePort", ["approval_decisions_dataset_source"]),
    ]
    with monkeypatch.context() as mp:
        mp.setattr(reads, "_COCKPIT_READ_PATHS", reads._COCKPIT_READ_PATHS - {"/bff/management/shell-summary"})
        for module, path, cls, names in targets:
            text = subprocess.run(["git", "show", f"{BASE}:services/control-plane/bff/{path}"], check=True, capture_output=True, text=True).stdout
            tree = ast.parse(text)
            nodes = tree.body if cls is None else next(n.body for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls)
            for node in nodes:
                if isinstance(node, ast.FunctionDef) and node.name in names:
                    node.decorator_list = []
                    namespace = dict(vars(module))
                    exec(compile(ast.Module(body=[node], type_ignores=[]), f"before/{path}", "exec"), namespace)
                    owner = getattr(module, cls) if cls else module
                    fn = namespace[node.name]
                    mp.setattr(owner, node.name, staticmethod(fn) if node.name == "_copy_json_value" else fn)
        # The composed singleton captured these readers before the patch.
        # Rebind them too; otherwise the before side still uses the new filter.
        queue = server.cockpit_service._resolve_store().ooda_management.review_queue
        mp.setattr(queue, "_pending_approval_decisions_reader", queue._wrap_request_scoped_reader(
            "pending_approval_decisions", reads.pending_approval_records))
        mp.setattr(queue, "_approval_decisions_by_id_reader", reads.approval_records_by_ids)
        yield


@pytest.mark.skipif(not os.getenv("CONTROL_ROOM_READ_CPU_OUTPUT"), reason="opt-in paired CPU measurement")
@pytest.mark.parametrize("calibrated_control_room_client", [False, True], indirect=True)
def test_opt_in_paired_before_after(calibrated_control_room_client, monkeypatch):
    client, server = calibrated_control_room_client
    samples = []
    for _ in range(5):
        pair = {}
        for mode in ("before", "after"):
            with monkeypatch.context() as mp:
                context = baseline(mp, server) if mode == "before" else nullcontext()
                with context:
                    start = time.process_time()
                    owner_start = server.server_cpu_seconds
                    body = round_reads(client, server)
                    cpu = max(0, time.process_time() - start - (server.server_cpu_seconds - owner_start))
                    charges = {}
                    with reads.cockpit_snapshots.lock:
                        for key, (_, _, charge) in reads.cockpit_snapshots.entries.items():
                            tag = str(key[2][0])
                            summary = charges.setdefault(tag, {"entries": 0, "charged_bytes": 0})
                            summary["entries"] += 1
                            summary["charged_bytes"] += charge
                    pair[mode] = {"cpu": cpu, "snapshot_charges": charges,
                                  "directory_retained_bytes": server.provisioning_store._directory_cache_bytes,
                                  "bodies": body, "owner_calls": server.snapshot_counts()}
        differences = []
        if server.job_history:
            route = "/bff/management/shell-summary"
            old = pair["before"]["bodies"][route]["data"]["counts"]["running_jobs"]
            new = pair["after"]["bodies"][route]["data"]["counts"]["running_jobs"]
            assert (old, new) == (10, 13)
            differences.append({"route": route, "path": "data.counts.running_jobs", "before": old, "after": new,
                                "cause": "training owner oldest-50 default hid three active jobs"})
            pair["before"]["bodies"][route]["data"]["counts"]["running_jobs"] = new
        assert pair["before"]["bodies"] == pair["after"]["bodies"]
        assert all(pair["after"]["owner_calls"][n] == 1 for n in SHARED_COUNTS)
        sample = {mode: {k: v for k, v in result.items() if k != "bodies"} for mode, result in pair.items()}
        sample["semantic_differences"] = differences
        samples.append(sample)
    output = Path(os.environ["CONTROL_ROOM_READ_CPU_OUTPUT"])
    if server.job_history:
        output = output.with_suffix(".history.json")
    output.write_text(json.dumps({"base": BASE, "terminal_rows_per_source": 5000 if server.job_history else "calibrated original", "rounds": samples,
        "medians": {mode: statistics.median(p[mode]["cpu"] for p in samples) for mode in ("before", "after")},
        "semantics": "six routes equal in every paired round except the listed training count correction; only six documented timestamp keys normalized"}, indent=2) + "\n")
