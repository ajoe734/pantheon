"""Exercise the actual interpreter boundary, stores and worker terminal transitions."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import urllib.request

import pytest

from services.research import template_search_process as process
from services.research.tests.test_research_orchestrator_http_service import _load_service_module
from services.research.tests.test_template_demand_search import BODY, attested_view, entries


def install_child_fixtures():
    """Loaded by Python sitecustomize only in the disposable test interpreter."""
    mode = os.environ["SEARCH_TEST_MODE"]
    root = Path(os.environ["RESEARCH_ORCHESTRATOR_DATA_DIR"])
    if mode == "timeout":
        time.sleep(60)
    if mode == "crash":
        print(os.environ["RESEARCH_PERSONA_SERVICE_TOKEN"], file=sys.stderr, flush=True)
        os._exit(7)
    if mode == "signal":
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "no_result":
        os._exit(0)

    def audit(event, args):
        if event == "open" and isinstance(args[0], str):
            if Path(args[0]).name.startswith(("research_runs.", "research_tasks.")):
                os._exit(77)  # even a read of the service-only stores is unexpected

    sys.addaudithook(audit)
    from services.research import governed_market_dataset, template_demand_search
    from services.research.alpha_replication import admission
    from services.research.candidate_registration import TemplateCandidateRegistrar

    # A pytest worker's size varies with xdist assignment. Require both real
    # RSS reads, but isolate the available capacity from the test host.
    template_demand_search.container_memory_limit_bytes = lambda *_: 8 * 1024**3

    def load(*, strategy_id, as_of, policy):
        assert as_of.isoformat() == "2026-12-03T23:59:59+00:00"
        return attested_view(history_days=120)

    def owner(request, timeout):
        assert request.get_header("X-tenant-id") == "tenant-a"
        assert request.get_header("Authorization") == "Bearer local-fixture"
        if "/api/personas/" in request.full_url:
            persona = request.full_url.split("/")[-1]
            body = {"tenant_id": "foreign" if mode == "foreign" else "tenant-a", "persona_id": persona}
        else:
            assert "/api/registry/alpha-templates" in request.full_url
            body = entries("qlib_alpha158:KMID")
        return io.BytesIO(json.dumps(body).encode())

    governed_market_dataset.load_settled_market_dataset = load
    urllib.request.urlopen = owner
    if mode in ("register", "die_after_receipt"):
        def register(self, *, receipt, artifact, **kwargs):
            assert receipt["status"] == "admitted" and artifact == receipt["artifact"]
            if mode == "die_after_receipt":
                os._exit(8)
            (root / "registered").write_text(str(os.getpid()))
            return {"status": "approved", "registry_id": "registry-test", "approval_decision_id": "approval-test"}

        admission.evaluate_template_candidate = lambda **kwargs: SimpleNamespace(
            admission_status=SimpleNamespace(value="admitted"), passed=True,
            to_dict=lambda: {"passed": True, "gate_run_id": "test-gate"})
        TemplateCandidateRegistrar.register_passed_attempt = register


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("RESEARCH_ORCHESTRATOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path / "alpha"))
    monkeypatch.setenv("RESEARCH_REPLICATION_TRIAL_COUNTER_PATH", str(tmp_path / "trials.json"))
    monkeypatch.setenv("RESEARCH_PERSONA_SERVICE_TOKEN", "local-fixture")
    monkeypatch.delenv("RESEARCH_PERSONA_SERVICE_TOKEN_FILE", raising=False)
    monkeypatch.delenv("RESEARCH_REGISTRY_SERVICE_TOKEN", raising=False)
    token = tmp_path / "owner"
    token.write_text("local-fixture")
    token.chmod(0o600)
    monkeypatch.setenv("RESEARCH_REGISTRY_SERVICE_TOKEN_FILE", str(token))
    monkeypatch.setenv("SEARCH_TEST_MODE", "search")
    (tmp_path / "sitecustomize.py").write_text(
        "try:\n"
        "    from services.research.tests.test_template_search_process import install_child_fixtures\n"
        "    install_child_fixtures()\n"
        "except BaseException:\n"
        "    import os\n"
        "    os._exit(78)\n")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), str(Path(__file__).resolve().parents[3])]))
    return _load_service_module(data_dir=str(tmp_path), real_search_process=True)


def seed(service, number):
    demand = service.research_demand_store.open("tenant-a", {**BODY, "persona_id": f"persona-{number}"})
    params = {key: demand[key] for key in ("tenant_id", "persona_id", "demand_id")}
    params["action_type"] = "template_search"
    rid = f"rrun-{number}"
    service.store.put_task({"task_id": rid, "status": "running", "tenant_id": "tenant-a"})
    service.store.put_run({"run_id": rid, "task_id": rid, "tenant_id": "tenant-a", "status": "queued",
                           "created_at": "2026-12-03T23:59:59Z", "adapter": "template_demand_gate",
                           "parameters": params, "events": []})
    return rid, params


@pytest.fixture
def children(monkeypatch):
    spawned = []
    popen = subprocess.Popen

    def watch(*args, **kwargs):
        assert all(proc.poll() is not None for proc in spawned)
        child = popen(*args, **kwargs)
        spawned.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", watch)
    return spawned


def test_five_simultaneous_runs_are_serial_and_reuse_one_real_gate(service, children, monkeypatch):
    runs = [seed(service, i) for i in range(5)]
    start = threading.Barrier(5)
    real_run = subprocess.run

    def check_protocol(argv, **kwargs):
        assert argv == [sys.executable, "-B", "-m", "services.research.template_search_process"]
        assert set(json.loads(kwargs["input"])) == {
            "run_id", "search_id", "as_of", "tenant_id", "persona_id", "demand_id"}
        assert b"local-fixture" not in kwargs["input"]
        assert kwargs["timeout"] == 1200
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", check_protocol)

    def execute(pair):
        start.wait(timeout=10)
        with pytest.raises(service._RetrainFinished):
            service._execute_template_search(*pair)
        return service.get_run(pair[0])["template_search"]

    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(execute, runs))
    assert len({proc.pid for proc in children}) == 5
    assert all(proc.returncode == 0 for proc in children)
    assert len({r["search_id"] for r in results}) == 5
    assert all(r["reason"] == "search_completed" for r in results)
    assert sum(r["templates_attempted"] for r in results) == 1
    attempts = [next(iter(r["attempts"].values())) for r in results]
    fresh, = [a for a in attempts if "reused_from" not in a]
    assert fresh["status"] == "insufficient_history"
    assert [a["reused_from"]["gate_run_id"] for a in attempts if "reused_from" in a] == [
        fresh["gate"]["gate_run_id"]] * 4


def test_waiting_cancel_starts_no_interpreter(service, children, monkeypatch):
    run = seed(service, 1)
    slot = service._template_search_slot
    entered = threading.Event()

    class ObservedSlot:
        def __enter__(self):
            entered.set()
            slot.acquire()

        def __exit__(self, *exc):
            slot.release()

    monkeypatch.setattr(service, "_template_search_slot", ObservedSlot())
    with ThreadPoolExecutor(1) as pool:
        with slot:
            waiting = pool.submit(service._execute_template_search, *run)
            assert entered.wait(5) and not waiting.done()
            service.cancel_run(run[0])
        assert waiting.result(timeout=10) is None
    assert not children
    assert service.get_run(run[0])["status"] == "canceled"


def test_admission_reaches_registration_in_child(service, monkeypatch, children, tmp_path):
    monkeypatch.setenv("SEARCH_TEST_MODE", "register")
    rid, params = seed(service, 1)
    with pytest.raises(service._RetrainFinished):
        service._execute_template_search(rid, params)
    receipt, = service.get_run(rid)["template_search"]["attempts"].values()
    assert receipt["registration"]["status"] == "approved"
    assert receipt["registry_id"] == "registry-test"
    assert int((tmp_path / "registered").read_text()) == children[0].pid != os.getpid()


@pytest.mark.parametrize("mode,reason", [
    ("crash", "child_exit:7"), ("signal", "child_signal:9"), ("timeout", "child_timeout"),
    ("no_result", "child_result_missing"), ("die_after_receipt", "child_exit:8"),
    ("foreign", "ValueError:template_mandate_owner_mismatch"),
])
def test_terminal_failure_does_not_replay_stale_success(
        service, children, mode, reason, monkeypatch, capfd):
    rid, params = seed(service, 1)
    service.research_demand_store.record_template_search("tenant-a", params["demand_id"], {
        "run_at": "2026-12-02T10:00:00Z", "search_id": "old", "reason": "search_completed",
        "attempts": {"prior": {"template_id": "old", "status": "rejected"}}})
    monkeypatch.setenv("SEARCH_TEST_MODE", mode)
    if mode == "timeout":
        monkeypatch.setattr(process, "TIMEOUT_SECONDS", 0.1)
    service._trigger_retrain_execution(rid, params)
    for worker in threading.enumerate():
        if worker.name == "retrain-executor-" + rid:
            worker.join(40)
            assert not worker.is_alive()
    run = service.get_run(rid)
    assert run["status"] == service.store.get_task(rid)["status"] == "failed"
    result = run["template_search"]
    demand = service._search_demand(params)["discovery"]["template_search"]
    assert result["reason"] == demand["reason"] == run["rejection"]["detail"] == (
        "template_search_unavailable:" + reason)
    assert result["search_id"] != "old" and result["run_at"] != "2026-12-02T10:00:00Z"
    assert "prior" in demand["attempts"]
    if mode == "die_after_receipt":
        assert result["templates_attempted"] == 1
        assert any(a["status"] == "admitted" for a in demand["attempts"].values())
    assert len(children) == 1 and children[0].returncode is not None
    if mode == "timeout":
        assert children[0].returncode == -signal.SIGKILL
    assert "local-fixture" not in capfd.readouterr().err + json.dumps(run)
