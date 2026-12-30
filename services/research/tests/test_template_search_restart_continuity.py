"""Disk-backed replay of the 2026-12-30 Research / Persona startup gap."""
from datetime import datetime, timedelta, timezone
import io
import socket
import threading
from types import SimpleNamespace
import urllib.error

import pytest

from services.research.alpha_replication import admission
from services.research.research_demand import ResearchDemandStore
from services.research.tests.test_research_orchestrator_http_service import _load_service_module
from services.research.tests.test_template_demand_search import BODY, _PassGate, entries, setup_search

pytestmark = pytest.mark.usefixtures("isolated_search_memory")


def at(clock):
    return datetime.fromisoformat("2026-12-30T" + clock + "+00:00")


def snapshot(row):
    return row["discovery"]["template_search"]


class Restart(BaseException):
    pass


@pytest.fixture
def replay(tmp_path, monkeypatch):
    now = [at("10:26:16")]
    monkeypatch.setattr("services.research.alpha_replication.revalidation_worker.release_free_memory", lambda: None)
    search, store, first, context = setup_search(
        tmp_path, now=lambda: now[0], templates=entries()[:35], run_budget=6, gate=_PassGate(False))
    target = store.open("tenant-a", {**BODY, "persona_id": "other"})
    calls = []

    def reject(**kwargs):
        if len(calls) == 13 and now[0] < at("10:33:20"):
            raise Restart()
        if 6 <= len(calls) < 13 and now[0] < at("10:33:20"):
            now[0] = (at("10:27:16.894182") + timedelta(seconds=60 * (len(calls) - 6))
                      if len(calls) < 12 else at("10:33:19.124634"))
        calls.append(kwargs["artifact"]["artifact_id"])
        gate = {"gate_run_id": f"gate-{len(calls)}", "summary": "rejected: held evidence",
                "timestamp": now[0].isoformat(), "passed": False}
        return SimpleNamespace(passed=False, admission_status=SimpleNamespace(value="rejected"),
                               to_dict=lambda: gate)

    monkeypatch.setattr(admission, "evaluate_template_candidate", reject)
    search.run(first)
    search.run_budget = 10
    monkeypatch.setattr("services.research.alpha_replication.shared_stores.SharedReplicationGate",
                        lambda **_: search.gate)
    monkeypatch.setenv("ALPHA_REPLICATION_DATA_DIR", str(tmp_path / "alpha"))
    monkeypatch.setenv("RESEARCH_REPLICATION_TRIAL_COUNTER_PATH", str(tmp_path / "trials.json"))
    service = _load_service_module(data_dir=str(tmp_path / "service"))
    service.research_demand_store = ResearchDemandStore(store.path, now=lambda: now[0])
    monkeypatch.setattr(service, "utc_now", lambda: now[0].isoformat())
    def load(_):
        if now[0] < at("10:35:57"):
            raise service._RetrainFailure("template_mandate", "persona request failed: URLError DNS")
        return context

    monkeypatch.setattr(service, "_template_search_context", load)
    params = {key: target[key] for key in ("tenant_id", "persona_id", "demand_id")}
    params["action_type"] = "template_search"
    rid = "rrun-20261230-131"
    service.store.put_task({"task_id": rid, "status": "running", "tenant_id": "tenant-a"})
    service.store.put_run({"run_id": rid, "root_run_id": rid, "task_id": rid, "tenant_id": "tenant-a",
                           "status": "running", "created_at": at("10:08:33").isoformat(),
                           "adapter": "template_demand_gate", "parameters": params, "events": []})

    def interrupt():
        with pytest.raises(Restart):
            search.run(target)
        held = snapshot(service._search_demand(params))
        assert len(held["run_attempt_ids"]) == 13 and held["templates_attempted"] == 7
        return held

    probes = []

    def ready(url, timeout):
        assert url.endswith("/readyz") and 0 < timeout <= 2
        probes.append(now[0])
        if now[0] < at("10:35:57"):
            raise urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"))
        return io.BytesIO(b'{"ready":true}')

    monkeypatch.setattr(service.urllib.request, "urlopen", ready)
    service.time = SimpleNamespace(monotonic=lambda: now[0].timestamp(),
                                   sleep=lambda seconds: now.__setitem__(0, now[0] + timedelta(seconds=seconds)))
    return SimpleNamespace(**locals())


def join(rid):
    for thread in threading.enumerate():
        if thread.name == "retrain-executor-" + rid:
            thread.join(20)
            assert not thread.is_alive()


@pytest.mark.parametrize("partial", [True, False])
def test_startup_gap(replay, partial):
    r = replay
    original = r.interrupt()["attempts"] if partial else {}
    started = at("10:35:14")
    r.now[0] = started + timedelta(seconds=13 if partial else 22)
    if not partial:
        r.service.store.put_run({**r.service.get_run(r.rid), "status": "queued"})
    r.service.resume_retrain_runs()
    join(r.rid)
    run = r.service.get_run(r.rid)
    assert "template_search" in run, run.get("rejection")
    result = run["template_search"]
    assert run["status"] == "completed", result["reason"]
    assert r.probes and r.probes[-1] >= started + timedelta(seconds=43)
    assert run["status"] == "completed" and result["templates_attempted"] == 10
    assert len(result["run_attempt_ids"]) == len(result["attempts"]) == 16
    assert {aid: result["attempts"][aid] for aid in original} == original
    assert len(r.calls) == len(set(r.calls)) == 16
    assert result["run_at"] == (at("10:26:16") if partial else at("10:35:36")).isoformat()
    r.service.resume_retrain_runs()
    join(r.rid)
    assert len(r.calls) == 16


def test_legacy_retry_after_last_possible_deadline(replay):
    r = replay
    original = r.interrupt()["attempts"]
    r.now[0] = at("10:35:27.023613")
    failure = {"run_at": r.now[0].isoformat(), "attempts": {}, "templates_attempted": 0,
               "run_attempt_ids": [], "reason": "template_search_unavailable:_RetrainFailure:template_mandate"}
    r.store.record_template_search("tenant-a", r.target["demand_id"], failure)
    r.now[0] = at("10:35:33")
    r.service.store.put_run({**r.service.get_run(r.rid), "template_search": failure})
    r.service._finish_run(r.rid, "failed", failure["reason"], "research-orchestrator")
    r.now[0] = at("10:37:16.894182")
    actor = r.service._authenticated_run_retry_actor("Bearer operator-1:operator", "tenant-a")
    child = r.service.retry_run(r.rid, r.service.RetryRunBody(reason="recovered"), verified_actor=actor)
    join(child["run_id"])
    result = r.service.get_run(child["run_id"])["template_search"]
    assert result["attempts"] == original and result["templates_attempted"] == 7
    assert result["reason"] == "run_time_budget_exhausted" and not r.probes
    assert len(r.calls) == 13
