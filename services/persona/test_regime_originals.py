"""The controller's saved regime originals, read back by acceptance/regime_capture.py.

Real controller, registrar and Registry routes over HTTP; only OpenClaw is simulated. Not hosted evidence.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import date, timedelta
from io import BytesIO

import pytest

from acceptance import regime_capture, regime_hosted
from services.persona import persona_cycle_controller as controller_module
from services.persona.persona_cycle_controller import RegimeOriginals, observe_regime
from services.persona.test_persona_cycle_controller import (  # noqa: F401 (fixtures)
    _registry_transport, memory_service, run, system,
)

TENANT, PID = "tenant-a", "persona-cycle-test"


@pytest.fixture
def registry_url(monkeypatch):
    """The registry app behind a real socket, so the controller's own http_transport is exercised."""
    import socket
    import uvicorn
    test_transport, _, session, _ = _registry_transport(monkeypatch)
    from services.registry import main as registry_service
    from services.registry.regime.tests import test_routes as route_fixtures
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(registry_service.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    token = route_fixtures._jwt(TENANT)["Authorization"].split(" ", 1)[1]
    try:
        yield f"http://127.0.0.1:{port}", token, session, test_transport
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _with_paging_fields(monkeypatch, controller, **override):
    """The Gateway's cron.runs page carries total and offset; the shared fake omits them."""
    runtime = controller.registrar._get_runtime()
    real, calls = runtime.gateway_call, []

    def gateway_call(method, params=None, **kwargs):
        calls.append(method)
        result = real(method, params, **kwargs)
        if method == "cron.runs":
            result = {**result, "total": len(result["entries"]), "offset": 0, "limit": 100, **override}
        return result

    monkeypatch.setattr(runtime, "gateway_call", gateway_call)
    return calls


def test_two_passes_save_originals_the_capture_and_checker_accept(system, registry_url, monkeypatch, tmp_path):
    from services.registry.regime.store import get_regime_store, market_state_id
    base, token, session, registry = registry_url
    controller, state, _owner, _pool = system
    transport = controller_module.http_transport(base, token, TENANT)
    requests = []
    real_urlopen = controller_module.urlopen

    def recording_urlopen(request, *args, **kwargs):
        if request.full_url.startswith(base):
            requests.append((request.get_method(), request.get_header("X-request-id")))
        return real_urlopen(request, *args, **kwargs)

    monkeypatch.setattr(controller_module, "urlopen", recording_urlopen)
    monkeypatch.setattr(controller_module, "taipei_today", lambda: session)
    controller.owners.regime_transport = transport
    _with_paging_fields(monkeypatch, controller)

    assert controller.reconcile_once()["failures"] == []  # registers the job; no run yet
    state["runs"]["job-1"] = [run(1)]
    assert controller.reconcile_once()["failures"] == []
    state["runs"]["job-1"] = [run(2), run(1)]
    assert controller.reconcile_once()["failures"] == []

    saved = controller.path.parent / "regime_originals" / TENANT / session
    receipts = json.loads((saved / "evaluations.json").read_text())
    sent = [rid for method, rid in requests if method == "POST"]
    assert [r["request_id"] for r in receipts] == sent and len(set(sent)) == 2
    assert [r["response"]["sets"][0]["computed"] for r in receipts] == [True, False]

    bff = lambda path: {"items": [{"id": PID, "tenantId": TENANT, "ownerLifecycleState": "paper_owner"}],  # noqa: E731
                        "page_info": {"next_page_token": None, "total": 1}}
    report = regime_capture.capture(bff=bff, registry=None, tenant=TENANT, session=session,
                                    out=tmp_path / "out", originals=saved)
    for name in ("evaluations", "roster", "runs"):
        assert report["files"][name]["status"] == "captured", report["files"][name]
    runs = json.loads((tmp_path / "out" / "runs.json").read_text())
    assert runs == {"job-1": {"entries": [run(2), run(1)], "total": 2, "offset": 0, "limit": 100, "hasMore": False}}
    assert json.loads((saved / "roster.json").read_text()) == {"jobs": {PID: "job-1"}}

    market = registry("GET", f"/api/registry/regime/market-state/TW/{session}")[1]["market_states"][0]
    records = {row["record"]["regime_id"]: row["record"] for row in get_regime_store().list_regimes(session=session)}
    regime_hosted.check_evaluations(receipts, TENANT, market, market_state_id(
        "TW", session, market["model_set_version"], market["revision"]), records)


@pytest.mark.parametrize("stage,call_count,receipt_count", [
    ("evaluate", 1, 0), ("active", 2, 1), ("market-state", 3, 1),
])
def test_cycle_regime_timeout_keeps_only_the_successful_evaluation(
        system, monkeypatch, stage, call_count, receipt_count):
    controller, state, owner, _pool = system
    day = controller_module.session_for_run(run(1))
    monkeypatch.setattr(controller_module, "taipei_today", lambda: day)
    base = "https://registry.invalid"
    controller.owners.regime_transport = controller_module.http_transport(base, "private-token", TENANT)
    calls = []
    evaluation = {"evaluated_session": day, "sets": [{"computed": True}]}
    real_urlopen = controller_module.urlopen

    def urlopen(request, *args, **kwargs):
        if not request.full_url.startswith(base):
            return real_urlopen(request, *args, **kwargs)
        calls.append(request)
        if len(calls) == call_count:
            raise TimeoutError(f"{request.full_url} {request.headers} {request.data}")
        body = evaluation if request.get_method() == "POST" else {"regime_id": "partial-record", "state": "active"}
        reply = BytesIO(json.dumps(body).encode())
        reply.status = 200
        return reply

    monkeypatch.setattr(controller_module, "urlopen", urlopen)
    controller.consume_run(owner.list_json()[0], "job-1", run(1))
    packet, = controller_module.read_packets(controller.path).values()
    assert [(req.get_method(), req.selector) for req in calls] == [
        ("POST", "/api/registry/regime/evaluate"),
        ("GET", "/api/registry/regime/strategies/momentum/active"),
        ("GET", f"/api/registry/regime/market-state/TW/{day}"),
    ][:call_count]
    request_id = calls[0].get_header("X-request-id")
    assert request_id
    saved = controller.originals.root / TENANT / day / "evaluations.json"
    assert list(controller.originals.root.rglob("evaluations.json")) == [saved] * receipt_count
    if receipt_count:
        assert json.loads(saved.read_text()) == [
            {"tenant_id": TENANT, "request_id": request_id, "response": evaluation}]

    cycle = packet["persona_cycle"]
    assert packet["status"] == "closed" and cycle["failure_reason"] is None
    assert packet["orient"]["regime_state_ref"] is None
    assert cycle["regime_interpretation"]["regime_state_ref"] is None
    assert cycle["regime"]["status"] == "unavailable" and cycle["regime"]["records"] == {}
    assert cycle["regime"]["regime_state_ref"] is None
    assert cycle["observe_bundle"]["regime"] == cycle["regime"]
    reason = f"registry_unavailable:TimeoutError:{stage}"
    assert cycle["regime"]["reason"] == cycle["regime_interpretation"]["regime_unavailable_reason"] == reason
    prompt = state["prompts"][PID]
    assert prompt.count(reason) == 1 and len(prompt.encode()) <= controller_module.TURN_INPUT_BYTES_BUDGET
    for private in (base, "private-token", request_id, "partial-record"):
        assert private not in json.dumps(packet) and private not in prompt


def test_receipt_sink_timeout_is_not_a_registry_timeout(caplog):
    def transport(method, path, body):
        if method == "POST":
            return 200, {"sets": []}
        if path.endswith("/active"):
            return 200, {"regime_id": "stored", "state": "active"}
        return 200, {"market_states": []}

    def save_receipt(request_id, response):
        raise TimeoutError("private sink detail")

    transport.last_request_id = "req-1"
    out = observe_regime(transport, session="2026-12-24", strategy_ids=["momentum"], save_receipt=save_receipt)
    assert out["status"] == "observed" and out["reason"] is None
    assert out["regime_state_ref"] == "regime-state://stored"
    assert "receipt was not saved: TimeoutError" in caplog.text and "private sink detail" not in caplog.text


@pytest.mark.parametrize("status,body,request_id", [
    (409, {"detail": {"code": "session_data_incomplete"}}, "req-1"),
    (500, None, "req-1"),
    (200, {"market": "TW"}, "req-1"),  # not a success receipt: no sets
    (200, {"sets": []}, None),  # no id was sent, so none is made up
])
def test_no_receipt_without_a_successful_identified_evaluation(status, body, request_id):
    saved = []

    def transport(method, path, payload=None):
        return (status, body) if method == "POST" else (404, None)

    transport.last_request_id = request_id
    observe_regime(transport, session="2026-12-24", strategy_ids=[], save_receipt=lambda *a: saved.append(a))
    assert saved == []


@pytest.mark.parametrize("override", [
    {"hasMore": True, "total": 500}, {"total": 9}, {"total": None}, {"offset": 100},
])
def test_an_incomplete_listing_writes_no_runs_and_withdraws_the_earlier_one(system, monkeypatch, override):
    controller, state, _owner, _pool = system
    monkeypatch.setattr(controller_module, "taipei_today", lambda: "2026-12-24")
    runs_file = controller.originals.root / TENANT / "2026-12-24" / "runs.json"
    with monkeypatch.context() as whole:
        _with_paging_fields(whole, controller)
        controller.reconcile_once()
        state["runs"]["job-1"] = [run(1)]
        controller.reconcile_once()
    assert runs_file.exists()
    _with_paging_fields(monkeypatch, controller, **override)
    controller.reconcile_once()
    assert not runs_file.exists()


def test_a_listing_without_total_is_not_completed_by_the_controller(system):
    controller, state, _owner, _pool = system
    controller.reconcile_once()
    state["runs"]["job-1"] = [run(1)]
    controller.reconcile_once()  # the fake's page has no total
    assert not list(controller.originals.root.rglob("runs.json"))


def test_an_idle_job_is_not_read_again_and_keeps_its_listing(system, monkeypatch):
    controller, state, _owner, _pool = system
    calls = _with_paging_fields(monkeypatch, controller)
    controller.reconcile_once()
    state["runs"]["job-1"] = [run(1)]
    state["jobs"][0]["state"] = {"lastRunAtMs": run(1)["runAtMs"], "lastRunStatus": "ok"}
    controller.reconcile_once()
    runs_file, = controller.originals.root.rglob("runs.json")
    before, count = runs_file.read_bytes(), calls.count("cron.runs")
    controller.reconcile_once()
    assert calls.count("cron.runs") == count and runs_file.read_bytes() == before


def test_saving_adds_no_calls_and_its_failure_does_not_touch_the_cycle(system, monkeypatch):
    controller, state, _owner, _pool = system
    calls = _with_paging_fields(monkeypatch, controller)
    registry = []

    def transport(method, path, body=None):
        registry.append(method)
        return (200, {"sets": []}) if method == "POST" else (404, None)

    transport.last_request_id = "req-1"
    controller.owners.regime_transport = transport
    controller.originals.root.write_text("not a directory")  # every save fails
    controller.reconcile_once()
    state["runs"]["job-1"] = [run(1)]
    calls.clear()
    report = controller.reconcile_once()
    assert report["failures"] == [] and report["personas"][PID]["status"] == "completed"
    assert calls.count("cron.runs") == 1 and registry.count("POST") == 1


def test_receipts_size_age_and_total_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(controller_module, "taipei_today", lambda: "2026-12-24")
    originals = RegimeOriginals(tmp_path / "originals")
    day = lambda back: (date(2026, 12, 24) - timedelta(days=back)).isoformat()  # noqa: E731
    for n in range(4):
        originals.evaluation(TENANT, day(0), {"n": n})
    folder = originals.root / TENANT
    assert json.loads((folder / day(0) / "evaluations.json").read_text()) == [{"n": 0}, {"n": 1}]

    for back in (13, 14):
        originals.roster(TENANT, day(back), {PID: "job-1"})
    assert sorted(p.name for p in folder.iterdir()) == [day(13), day(0)]

    monkeypatch.setattr(controller_module, "ORIGINALS_MAX_FILE_BYTES", 100)
    originals.roster(TENANT, day(0), {PID: "j" * 200})
    assert not (folder / day(0) / "roster.json").exists()

    monkeypatch.setattr(controller_module, "ORIGINALS_MAX_TOTAL_BYTES", 60)
    originals.roster(TENANT, day(1), {PID: "job-1"})
    assert day(13) not in [p.name for p in folder.iterdir()]
    assert sum(f.stat().st_size for f in originals.root.rglob("*.json")) <= 60

    originals.roster("../escape", day(0), {PID: "job-1"})
    assert not (tmp_path / "escape").exists()
