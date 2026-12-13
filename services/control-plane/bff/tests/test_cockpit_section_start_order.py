"""Event proofs for cockpit scheduling; guard timeouts only detect hangs.

COCKPIT_EXPECT_SERIAL_START=1 records the unmodified dev scheduling baseline.
The default asserts the independent-start contract using the same recorder.
"""
from concurrent.futures import Future, ThreadPoolExecutor
import os
import threading
from types import SimpleNamespace

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models import service as management
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.tests.test_cockpit_hosted_scale_routes import (
    _clear_all_caches, hosted_scale_client, hosted_scale_dataset, source, stable,
)


def test_section_start_and_finish_order(monkeypatch):
    dataset = hosted_scale_dataset()
    names = ("runtime_health", "operator_home", "trading_pulse", "today",
             "attention", "human_inbox", "alerts", "anomalies")
    started = {name: threading.Event() for name in names}
    health_release = threading.Event()
    trace, lock = [], threading.Lock()
    health = {"groups": [{"group_id": "runtime", "status": "ok",
                          "details": {"bindings": dataset["runtime_bindings"]}}]}
    pulse = {"runtime_rows": dataset["runtime_bindings"]}
    values = {"runtime_health": health, "trading_pulse": pulse,
              "operator_home": {"cards": []}, "today": {"items": dataset["sessions"]},
              "attention": {"items": dataset["incidents"]},
              "human_inbox": {"data": {"items": dataset["incidents"]}},
              "alerts": {"alerts": dataset["incidents"]},
              "anomalies": {"items": dataset["incidents"]}}
    svc = ManagementService()

    def read(name, **kwargs):
        with lock:
            trace.append((name, "start"))
        started[name].set()
        if name == "runtime_health":
            assert health_release.wait(15), "test must release health"
        if name == "operator_home":
            assert kwargs["health_payload"] is health
        if name in {"today", "attention"}:
            assert kwargs["trading_pulse"] is pulse
        if name == "attention":
            assert kwargs["runtime_health"] is health
        with lock:
            trace.append((name, "finish"))
        return values[name]

    methods = dict(zip(names, (
        "get_operator_health_status", "get_operator_home", "get_trading_pulse",
        "_build_cockpit_today_section", "_build_cockpit_attention_section",
        "get_human_inbox", "get_operator_alerts", "get_management_anomalies")))
    for name, method in methods.items():
        monkeypatch.setattr(svc, method, lambda name=name, **kw: read(name, **kw))
    baseline = os.getenv("COCKPIT_EXPECT_SERIAL_START") == "1"
    with ThreadPoolExecutor(max_workers=1) as caller:
        future = caller.submit(svc.get_management_cockpit, snapshot_at="2026-12-02T20:39:00Z")
        try:
            assert started["runtime_health"].wait(15)
            if not baseline:
                for name in ("trading_pulse", "human_inbox", "alerts", "anomalies", "today"):
                    assert started[name].wait(15), (name, trace)
                assert not started["operator_home"].is_set()
                assert not started["attention"].is_set()
        finally:
            health_release.set()
        body = future.result(timeout=15)
    print("section_trace", trace)
    assert not body["data"]["incomplete_sections"]
    assert trace.index(("runtime_health", "finish")) < trace.index(("operator_home", "start"))
    assert trace.index(("trading_pulse", "finish")) < trace.index(("today", "start"))
    for dependency in ("runtime_health", "trading_pulse"):
        assert trace.index((dependency, "finish")) < trace.index(("attention", "start"))
    for name in ("trading_pulse", "human_inbox", "alerts", "anomalies"):
        if baseline:
            assert trace.index(("operator_home", "finish")) < trace.index((name, "start"))
        else:
            assert trace.index((name, "start")) < trace.index(("runtime_health", "finish"))


@pytest.mark.parametrize("expire", [False, True], ids=["full", "deadline"])
def test_eight_requests_never_wait_inside_the_leaf_executor(monkeypatch, expire):
    """Saturate leaf reads while all 40 composite sections have started.

    Advance a logical deadline only after the event barrier, never by sleeping.
    Fake owners observe that deadline just as the bounded transports do.
    """
    dataset = hosted_scale_dataset()
    clock = [0.0]
    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    release = threading.Event()
    all_sections = threading.Event()
    all_leaf_workers = threading.Event()
    all_finished = threading.Event()
    lock = threading.Lock()
    starts, finishes, active_owners, violations, owner_starts = [], [], set(), [], []
    before_threads = len(threading.enumerate())
    original_result, original_wait = Future.result, management._futures_wait

    def guard():
        if threading.current_thread().name.startswith("test-cockpit-leaf"):
            violations.append("leaf worker attempted to wait on its own executor")
            raise AssertionError(violations[-1])

    def guarded_result(future, *args, **kwargs):
        guard()
        return original_result(future, *args, **kwargs)

    def guarded_wait(*args, **kwargs):
        guard()
        return original_wait(*args, **kwargs)

    monkeypatch.setattr(Future, "result", guarded_result)
    monkeypatch.setattr(management, "_futures_wait", guarded_wait)

    def owner(value):
        # These contexts must reach nested owner submissions, including the
        # shared per-request cache, rather than leaking across eight callers.
        caller = reads.authorization.get()
        assert reads.selected_tenant.get() == caller
        assert reads.request_read_cache.get() is not None
        assert reads.management_read_deadline.get() == 100.0
        assert reads.remaining_management_read_budget() > 0
        with lock:
            active_owners.add(threading.get_ident())
            owner_starts.append((caller, threading.get_ident()))
            if len(active_owners) == 16:
                all_leaf_workers.set()
        try:
            assert release.wait(15), "test must release fake owners"
            if reads.remaining_management_read_budget() <= 0:
                raise TimeoutError("fake owner deadline")
            return value
        finally:
            with lock:
                active_owners.remove(threading.get_ident())

    def finish(name):
        with lock:
            finishes.append((reads.authorization.get(), name))
            if len(finishes) == 40:
                all_finished.set()

    def enter(name):
        with lock:
            starts.append((reads.authorization.get(), name))
            if len(starts) == 40:
                all_sections.set()

    class SlowOwners:
        def list_runtime_bindings(self):
            return owner(dataset["runtime_bindings"])

        def list_telemetry_summaries(self):
            return owner(dataset["telemetry_summaries"])

        def list_incidents(self):
            return owner(dataset["incidents"])

        def get_kill_switch_status(self):
            return owner({"status": "armed", "active": False})

    class SlowSections(ManagementService):
        def get_operator_health_status(self, **kwargs):
            enter("runtime_health")
            try:
                # Exercise the actual group fanout and wait.
                return super().get_operator_health_status(**kwargs)
            finally:
                finish("runtime_health")

        def get_trading_pulse(self, **kwargs):
            enter("trading_pulse")
            try:
                # Exercise the actual pulse batch submit/join mechanism and
                # telemetry submission in the same composite section.
                telemetry = reads.submit_owner_read(management._HEALTH_OWNER_READ_EXECUTOR,
                                                     self._resolve_store().list_telemetry_summaries)
                try:
                    batch = management._pulse_read_batch({
                        "bindings": self._resolve_store().list_runtime_bindings,
                    })
                finally:
                    telemetry.result()
                return {"data": {"runtime_rows": batch["bindings"][1]}, "meta": {}}
            finally:
                finish("trading_pulse")

        def tail(self, name, key):
            enter(name)
            try:
                value = reads.submit_owner_read(management._HEALTH_OWNER_READ_EXECUTOR,
                                               lambda: owner(dataset["incidents"])).result()
                return {key: value}
            finally:
                finish(name)

        def get_human_inbox(self, **kwargs):
            return self.tail("human_inbox", "items")

        def get_operator_alerts(self, **kwargs):
            return self.tail("alerts", "alerts")

        def get_management_anomalies(self, **kwargs):
            return self.tail("anomalies", "items")

        def _build_cockpit_today_section(self, **kwargs):
            assert reads.remaining_management_read_budget() > 0
            return {"items": dataset["sessions"]}

        def _build_cockpit_attention_section(self, **kwargs):
            assert reads.remaining_management_read_budget() > 0
            return {"items": dataset["incidents"]}

    def request(index):
        caller = f"caller-{index}"
        reads.authorization.set(caller)
        reads.selected_tenant.set(caller)
        reads.management_read_deadline.set(100.0)
        svc = SlowSections(read_store=SlowOwners())
        completed = {}
        try:
            return svc.get_management_cockpit(completed_sections=completed)
        except TimeoutError:
            return svc.get_management_cockpit_degraded_payload(
                completed_sections=dict(completed), reason="read_timeout")

    with ThreadPoolExecutor(max_workers=16, thread_name_prefix="test-cockpit-leaf") as leaf:
        monkeypatch.setattr(management, "_HEALTH_OWNER_READ_EXECUTOR", leaf)
        with ThreadPoolExecutor(max_workers=8) as callers:
            futures = [callers.submit(request, i) for i in range(8)]
            try:
                assert all_sections.wait(15), starts
                assert all_leaf_workers.wait(15)
                if expire:
                    clock[0] = 100.0
            finally:
                release.set()
            bodies = [future.result(timeout=15) for future in futures]
        assert all_finished.wait(15), (starts, finishes)
    assert not violations
    assert not active_owners
    assert sorted(starts) == sorted(finishes)
    if expire:
        assert len(owner_starts) == 16, "queued owner reads must skip after the logical deadline"
    for body in bodies:
        assert body["data"]["id"] == "management-cockpit"
        if expire:
            assert body["meta"]["surfaces"]["management_cockpit"]["reason"] == "read_timeout"
        else:
            assert not body["data"]["incomplete_sections"]
            assert body["data"]["runtime_health"]["groups"]
            assert body["data"]["operator_home"]["cards"]
            assert body["data"]["trading_pulse"]["runtime_rows"] == dataset["runtime_bindings"]
            assert len(body["data"]["alerts"]["items"]) == 4
            assert len(body["data"]["anomalies"]["items"]) == 4
    print("local_idle_threads", {"before": before_threads, "after": len(threading.enumerate()),
                                  "section_cap": 40, "leaf_cap": 16})


def test_full_hosted_shape_body_matches_sequential_reference(hosted_scale_client, monkeypatch):
    """Compare the complete HTTP body, including the inbox, on the 173-persona fixture."""
    client, server = hosted_scale_client
    auth = {"Authorization": source._make_auth_header()}
    _clear_all_caches(server)
    parallel = client.get("/bff/management/cockpit", headers=auth)
    assert parallel.status_code == 200
    assert not parallel.json()["data"]["incomplete_sections"]

    def sequential(svc, snapshot_at=None, completed_sections=None, **kwargs):
        snap = snapshot_at
        with reads.request_read_scope():
            health = svc.get_operator_health_status(snapshot_at=snap)
            home = svc.get_operator_home(snapshot_at=snap, health_payload=health)
            pulse = svc.get_trading_pulse(snapshot_at=snap, include_outcomes=True)
            sections = {
                "runtime_health": health,
                "operator_home": home,
                "trading_pulse": pulse,
                "today": svc._build_cockpit_today_section(trading_pulse=pulse, snapshot_at=snap),
                "attention": svc._build_cockpit_attention_section(
                    runtime_health=health, trading_pulse=pulse, snapshot_at=snap),
                "human_inbox": svc.get_human_inbox(compact=True),
                "alerts": svc.get_operator_alerts(snapshot_at=snap),
                "anomalies": svc.get_management_anomalies(snapshot_at=snap),
            }
            return svc.compose_management_cockpit_sections(sections, snapshot_at=snap)

    _clear_all_caches(server)
    monkeypatch.setattr(server.cockpit_service, "get_management_cockpit",
                        lambda **kwargs: sequential(server.cockpit_service, **kwargs))
    reference = client.get("/bff/management/cockpit", headers=auth)
    assert reference.status_code == 200
    def differences(left, right, path=""):
        if isinstance(left, dict) and isinstance(right, dict):
            return [diff for key in left.keys() | right.keys()
                    for diff in differences(left.get(key), right.get(key), path + "/" + key)]
        if isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
            return [diff for i, (a, b) in enumerate(zip(left, right))
                    for diff in differences(a, b, path + f"/{i}")]
        return [] if left == right else [(path, str(left)[:300], str(right)[:300])]
    diffs = differences(stable(parallel.json()), stable(reference.json()))
    if diffs:
        import json
        print(json.dumps(diffs, indent=2))
    assert not diffs


def test_pulse_joins_cancel_queued_reads_at_the_request_deadline(monkeypatch):
    """An abandoned section must not wait behind other requests in the leaf queue."""
    clock, submitted, joins = [0.0], [], []
    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    deadline = reads.management_read_deadline.set(100.0)

    class QueuedRead(Future):
        def result(self, timeout=None):
            joins.append(timeout)
            clock[0] = 100.0
            raise TimeoutError("still queued at deadline")

    def submit(*args, **kwargs):
        future = QueuedRead()
        submitted.append(future)
        return future

    monkeypatch.setattr(management, "submit_owner_read", submit)
    try:
        result = management._pulse_read_batch({i: lambda: None for i in range(33)})
        assert result == {i: (False, None) for i in range(33)}
        assert len(submitted) == 16, "do not enqueue later batches after expiry"
        assert joins == [100.0] + [0.0] * 15
        assert all(future.cancelled() for future in submitted)

        clock[0] = 0.0
        svc = ManagementService(read_store=SimpleNamespace(list_telemetry_summaries=lambda: []))

        class SourceFailed(Exception):
            pass

        def fail_sources(**kwargs):
            clock[0] = 100.0
            raise SourceFailed()

        monkeypatch.setattr(svc, "_get_trading_pulse_sources", fail_sources)
        with pytest.raises(SourceFailed):
            svc.get_trading_pulse()
        assert joins[-1] == 0.0
        assert submitted[-1].cancelled(), "telemetry cleanup must not await a queued read indefinitely"
    finally:
        reads.management_read_deadline.reset(deadline)
