"""Event proofs for cockpit scheduling; guard timeouts only detect hangs.

COCKPIT_EXPECT_SERIAL_START=1 records the unmodified dev scheduling baseline.
The default asserts the independent-start contract using the same recorder.
"""
from concurrent.futures import ThreadPoolExecutor
import os
import threading

from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.tests.test_cockpit_hosted_scale_routes import hosted_scale_dataset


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
