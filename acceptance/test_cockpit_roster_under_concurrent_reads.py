"""Probe verdicts and bounded concurrent page reads; no hosted credentials."""
import json
from pathlib import Path
import runpy
import threading

import pytest

PROBE = Path(__file__).parent / "probes/cockpit-roster-under-concurrent-reads"
probe = runpy.run_path(str(PROBE))


def body():
    return {"data": {
        "trading_pulse": {"runtime_rows": [{"persona_id": f"p{i}"} for i in range(3)],
                          "summary": {"operator_scope": {"status": "verified", "persona_count": 3,
                                      "runtime_count": 3, "verified_runtime_count": 3}}},
        "today": {"summary": {"persona_count": 3}, "meta": {"surfaces": {"today": {"status": "ok"}}}},
        "system_health": {"status": "ok", "trading_runtimes_total": 3},
        "runtime_health": {"groups": [{"group_id": "runtime", "status": "ok", "details": {"total_runtimes": 3}}]},
    }}


def test_successful_roster_and_explicit_directory_unavailability():
    assert probe["check"](body())["passed"]
    b = body()["data"]
    b["trading_pulse"] = {"summary": {"operator_scope": {"status": "unavailable", "reason": "persona_directory_unavailable"}}}
    b["today"]["summary"]["persona_count"] = 0
    b["today"]["meta"]["surfaces"]["today"]["status"] = "unavailable"
    b["system_health"].update(status="degraded", trading_runtimes_total=None)
    b["runtime_health"]["groups"][0].update(status="degraded", details={"total_runtimes": None})
    assert probe["check"]({"data": b})["passed"]


@pytest.mark.parametrize("section", ["today", "system_health", "runtime_health"])
@pytest.mark.parametrize("total", [0, 175, None])
def test_each_healthy_section_rejects_false_counts(section, total):
    b = body()
    if section == "today":
        b["data"][section]["summary"]["persona_count"] = total
    elif section == "system_health":
        b["data"][section]["trading_runtimes_total"] = total
    else:
        b["data"][section]["groups"][0]["details"]["total_runtimes"] = total
    assert not probe["check"](b)["passed"]


def test_original_hosted_failure_shape_is_a_defect():
    b = body()
    b["data"]["trading_pulse"] = {"summary": {"operator_scope": {"status": "partial", "verified_runtime_count": 0}}}
    b["data"]["today"]["summary"]["persona_count"] = 0
    b["data"]["system_health"]["trading_runtimes_total"] = 175
    assert not probe["check"](b)["passed"]


def test_verified_zero_cannot_hide_healthy_empty_page():
    b = body()
    b["data"]["trading_pulse"] = {"runtime_rows": [], "summary": {"operator_scope": {
        "status": "verified", "persona_count": 0, "runtime_count": 0, "verified_runtime_count": 0}}}
    assert not probe["check"](b)["passed"]


def test_six_concurrent_gets_five_rounds_twenty_seconds_apart():
    # Each round's six reads must all enter before any can finish. No timing
    # threshold; a broken sequential runner is stopped by the batch watchdog.
    barrier = threading.Barrier(6)
    lock = threading.Lock()
    called, reports, sleeps = [], [], []
    clock = [0.0]

    def fetch(path):
        with lock:
            called.append(path)
        barrier.wait()
        return body() if path.endswith("/cockpit") else {}

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    assert probe["run"](fetch, clock=lambda: clock[0], sleep=sleep, emit=reports.append) == 0
    assert sleeps == [20.0] * 4
    assert len(called) == 30
    for offset in range(0, 30, 6):
        assert set(called[offset:offset+6]) == set(probe["PATHS"])
    assert [json.loads(r)["round"] for r in reports] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("rounds", [0, 6, -1, True])
def test_round_count_is_bounded(rounds):
    with pytest.raises(probe["Unverifiable"]):
        probe["run"](lambda _: {}, rounds=rounds)


def test_transport_unverifiable_does_not_mask_a_cockpit_defect():
    def fetch(path):
        if path.endswith("/cockpit"):
            b = body()
            b["data"]["today"]["summary"]["persona_count"] = 0
            return b
        raise probe["Unverifiable"]("http_503")
    assert probe["run"](fetch, rounds=1, emit=lambda _: None) == 1
    assert probe["run"](lambda _: (_ for _ in ()).throw(OSError()), rounds=1, emit=lambda _: None) == 77


def test_main_uses_stage_viewer_and_only_login_writes(monkeypatch):
    requests = []
    env = {"ACCEPTANCE_BFF_URL": "https://stage.invalid", "ACCEPTANCE_VIEWER_CLIENT_ID": "viewer",
           "ACCEPTANCE_VIEWER_CLIENT_SECRET": "test-only", "ACCEPTANCE_COCKPIT_ROUNDS": "1"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    class Response:
        def __init__(self, data):
            self.data = data
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, limit):
            assert limit == 5 * 1024 * 1024 + 1
            return json.dumps(self.data).encode()

    def urlopen(req, *, timeout):
        requests.append(req)
        assert timeout == 30
        if req.full_url.endswith("/dev-login"):
            assert json.loads(req.data)["client_id"] == "viewer"
            return Response({"access_token": "test-token"})
        assert req.get_header("Authorization") == "Bearer test-token"
        if req.full_url.endswith("/bff/me"):
            return Response({"data": {"tenant_id": "tenant", "allowed_tenants": ["tenant"]}})
        return Response(body() if req.full_url.endswith("/cockpit") else {})
    monkeypatch.setattr(probe["urllib"].request, "urlopen", urlopen)
    assert probe["main"]() == 0
    assert [r.get_method() for r in requests].count("POST") == 1
    assert len(requests) == 8


def test_missing_environment_exits_77(monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_BFF_URL", raising=False)
    assert probe["main"]() == 77
