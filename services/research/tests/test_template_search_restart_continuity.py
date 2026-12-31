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
    return SimpleNamespace(service=service, search=search, store=store, params=params, target=target,
                           rid=rid, interrupt=interrupt, probes=probes, calls=calls, now=now)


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
        r.service.store.put_run({**r.service.store.get_run(r.rid), "status": "queued"})
    r.service.resume_retrain_runs()
    join(r.rid)
    run = r.service.store.get_run(r.rid)
    assert "template_search" in run, run.get("rejection")
    result = run["template_search"]
    assert run["status"] == "completed", result["reason"]
    assert r.probes and r.probes[-1] >= started + timedelta(seconds=43)
    assert result["templates_attempted"] == 10
    assert len(result["run_attempt_ids"]) == len(result["attempts"]) == 16
    assert {aid: result["attempts"][aid] for aid in original} == original
    assert len(r.calls) == len(set(r.calls)) == 16
    assert result["run_at"] == (at("10:26:16") if partial else at("10:35:36")).isoformat()
    r.service.resume_retrain_runs()
    join(r.rid)
    assert len(r.calls) == 16


@pytest.mark.parametrize("when,reason", [
    ("10:36:00", "template_search_unavailable:original_start_unknown"),
    ("10:37:16.894182", "run_time_budget_exhausted"),
])
def test_legacy_retry_with_only_a_deadline_upper_bound(replay, when, reason):
    r = replay
    original = r.interrupt()["attempts"]
    r.now[0] = at("10:35:27.023613")
    failure = {"run_at": r.now[0].isoformat(), "attempts": {}, "templates_attempted": 0,
               "run_attempt_ids": [], "reason": "template_search_unavailable:_RetrainFailure:template_mandate"}
    r.store.record_template_search("tenant-a", r.target["demand_id"], failure)
    r.now[0] = at("10:35:33")
    r.service.store.put_run({**r.service.store.get_run(r.rid), "template_search": failure})
    r.service._finish_run(r.rid, "failed", failure["reason"], "research-orchestrator")
    r.now[0] = at(when)
    actor = r.service._authenticated_run_retry_actor("Bearer operator-1:operator", "tenant-a")
    child = r.service.retry_run(r.rid, r.service.RetryRunBody(reason="recovered"), verified_actor=actor)
    join(child["run_id"])
    result = r.service.store.get_run(child["run_id"])["template_search"]
    assert result["attempts"] == original and result["templates_attempted"] == 7
    assert result["start_upper_bound"] and result["reason"] == reason and not r.probes
    assert len(r.calls) == 13


@pytest.mark.parametrize("fault,count", [("dns", 13), ("denial", 1), ("malformed", 1)])
def test_failed_startup_keeps_partial_and_does_not_retry_permanent(replay, monkeypatch, fault, count):
    r = replay
    held = r.interrupt()
    r.now[0] = at("10:34:00")

    def fail(url, timeout):
        r.probes.append(r.now[0])
        if fault == "denial":
            raise urllib.error.HTTPError(url, 403, "denied", {}, io.BytesIO())
        if fault == "malformed":
            return io.BytesIO(b"invalid")
        raise urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "DNS"))

    monkeypatch.setattr(r.service.urllib.request, "urlopen", fail)
    r.service.resume_retrain_runs()
    join(r.rid)
    failed = r.service.store.get_run(r.rid)
    result = failed["template_search"]
    assert failed["status"] == "failed" and len(r.probes) == count
    assert result["reason"].startswith("template_search_unavailable:persona_startup:")
    assert result["reason"] == failed["rejection"]["detail"]
    for key in ("run_at", "run_attempt_ids", "templates_attempted", "attempts"):
        assert result[key] == held[key]
    assert len(r.calls) == 13 and r.now[0] <= at("10:34:50")


def test_cancel_during_wait_and_concurrent_reselection(replay):
    r = replay
    held = r.interrupt()
    r.now[0] = at("10:35:27")
    entered, release = threading.Event(), threading.Event()

    def wait(seconds):
        entered.set()
        assert release.wait(10)

    r.service.time.sleep = wait
    r.service.resume_retrain_runs()
    try:
        assert entered.wait(10)
        r.service.resume_retrain_runs()
        r.service.cancel_run(r.rid)
    finally:
        release.set()
        join(r.rid)
    assert len(r.probes) == 1 and r.service.store.get_run(r.rid)["status"] == "canceled"
    assert snapshot(r.service._search_demand(r.params)) == held and len(r.calls) == 13


@pytest.mark.parametrize("new_day", [False, True])
def test_operator_retry_from_interrupted_run(replay, new_day):
    r = replay
    held = r.interrupt()
    r.now[0] = at("10:35:27")
    r.service._trigger_retrain_execution(r.rid, r.params)
    join(r.rid)
    failed = r.service.store.get_run(r.rid)
    assert failed["status"] == "failed" and not r.probes
    assert failed["template_search"]["attempts"] == held["attempts"]
    r.now[0] = at("10:35:57") + timedelta(days=int(new_day))
    actor = r.service._authenticated_run_retry_actor("Bearer operator-1:operator", "tenant-a")
    body = r.service.RetryRunBody(reason="retry after recovery", idempotency_key="one")
    child = r.service.retry_run(r.rid, body, verified_actor=actor)
    join(child["run_id"])
    assert r.service.retry_run(r.rid, body, verified_actor=actor)["run_id"] == child["run_id"]
    result = r.service.store.get_run(child["run_id"])["template_search"]
    assert result["templates_attempted"] == 10 and result["reason"] == "run_budget_exhausted"
    assert len(r.calls) == len(set(r.calls)) == (23 if new_day else 16)
    assert {item["attempt_day"] for item in result["attempts"].values()} == {r.now[0].date().isoformat()}
    assert len(result["run_attempt_ids"]) == (10 if new_day else 16)
    assert not r.probes and sum(r.search.gate.counts.values()) == len(r.calls)


def test_worker_scope_and_daily_budget_are_distinct_from_logical_counter(replay):
    r = replay
    held = r.interrupt()
    other = {**r.service.store.get_run(r.rid), "status": "queued", "root_run_id": "other", "run_id": "other"}
    r.service.store.put_run(other)
    r.now[0] = at("10:40:00")
    r.service._trigger_retrain_execution("other", r.params)
    join("other")
    result = r.service.store.get_run("other")["template_search"]
    assert result["templates_attempted"] == 3 and len(r.calls) == 16
    assert set(held["attempts"]).isdisjoint(result["run_attempt_ids"])
    assert result["reason"] == "run_budget_exhausted"
    assert snapshot(r.service._search_demand(r.params))["attempts"].items() >= held["attempts"].items()


def test_day_receipt_scope(replay):
    from services.research.template_demand_search import day_receipts

    r = replay
    r.interrupt()
    row = r.service._search_demand(r.params)
    attempts = snapshot(row)["attempts"]
    fresh = next(x for x in attempts.values() if "reused_from" not in x)
    for key in ("demand_ref", "persona_id", "tenant_id", "attempt_day"):
        attempts[key] = {**fresh, key: "wrong"}
    assert len(day_receipts(row, "2026-12-30")) == 13


def test_restart_cannot_reopen_yesterdays_interrupted_clock(replay):
    r = replay
    held = r.interrupt()
    r.now[0] += timedelta(days=1)
    r.service.resume_retrain_runs()
    join(r.rid)
    result = r.service.store.get_run(r.rid)["template_search"]
    assert result["reason"] == "run_time_budget_exhausted"
    assert result["attempts"] == held["attempts"] and result["run_at"] == held["run_at"]
    assert not r.probes and len(r.calls) == 13


def test_child_final_receipt_survives_parent_crash_without_resubmission(replay):
    r = replay
    r.now[0] = at("10:36:00")
    with pytest.raises(r.service._RetrainFinished):
        r.service._execute_template_search(r.rid, r.params)
    run = r.service.store.get_run(r.rid)
    assert run["status"] == "running"
    prior = run.pop("template_search")
    r.service.store.put_run(run)
    r.service.resume_retrain_runs()
    join(r.rid)
    recovered = r.service.store.get_run(r.rid)
    assert recovered["status"] == "completed" and recovered["template_search"] == prior
    assert not r.probes and len(r.calls) == 16


def test_resumed_first_evaluation_requires_cold_memory(replay, monkeypatch):
    from services.research import template_demand_search as engine

    r = replay
    held = r.interrupt()
    monkeypatch.setattr(engine, "process_rss_bytes", lambda *_: 800 * 1024**2)
    monkeypatch.setattr(engine, "container_memory_limit_bytes", lambda *_: 1536 * 1024**2)
    r.now[0] = at("10:35:57")
    r.service.resume_retrain_runs()
    join(r.rid)
    result = r.service.store.get_run(r.rid)["template_search"]
    assert result["reason"].startswith(f"market_evaluation_over_memory:{800 * 1024**2}+{engine.SEARCH_COLD_BYTES}")
    assert result["attempts"] == held["attempts"] and len(r.calls) == 13


def test_closed_demand_does_not_wait_or_launch(replay):
    r = replay
    r.now[0] += timedelta(days=31)
    r.service.resume_retrain_runs()
    join(r.rid)
    assert r.service.store.get_run(r.rid)["template_search"]["reason"] == "demand_closed"
    assert not r.probes and len(r.calls) == 6


def test_only_one_more_gate_fits_when_recovered_at_second_583(replay, monkeypatch):
    r = replay
    r.interrupt()
    r.now[0] = at("10:35:27")
    reject = admission.evaluate_template_candidate

    def normal_cost(**kwargs):
        r.now[0] += timedelta(seconds=60)
        return reject(**kwargs)

    monkeypatch.setattr(admission, "evaluate_template_candidate", normal_cost)
    r.service.resume_retrain_runs()
    join(r.rid)
    result = r.service.store.get_run(r.rid)["template_search"]
    assert result["reason"] == "run_time_budget_exhausted"
    assert result["templates_attempted"] == 8 and len(r.calls) == 14
    assert r.now[0] == at("10:36:59")


def test_startup_wait_cannot_renew_elapsed_search(replay):
    r = replay
    held = r.interrupt()
    r.now[0] = at("10:35:27")
    # Five seconds left on this search when Research resumes.
    r.service.store.put_run({**r.service.store.get_run(r.rid), "template_search_started_at": at("10:25:32").isoformat()})
    r.service.resume_retrain_runs()
    join(r.rid)
    run = r.service.store.get_run(r.rid)
    assert run["status"] == "failed" and r.now[0] == at("10:35:32")
    assert run["template_search"]["attempts"] == held["attempts"]
    assert "persona_startup:gaierror" in run["rejection"]["detail"]
    assert run["rejection"]["detail"].endswith("run_time_budget_exhausted")


def test_approved_registration_is_never_resent_on_restart(replay, monkeypatch):
    r = replay
    held = r.interrupt()
    fresh = next(receipt for receipt in held["attempts"].values() if "reused_from" not in receipt)
    fresh.update(status="admitted", gate={"passed": True}, artifact={"artifact_id": "already-registered"},
                 registration={"status": "approved", "registry_id": "prior"})
    r.store.record_template_search("tenant-a", r.target["demand_id"], held)
    monkeypatch.setattr("services.research.candidate_registration.TemplateCandidateRegistrar.register_passed_attempt",
                        lambda *a, **kw: pytest.fail("approved registration resubmitted"))
    r.now[0] = at("10:35:14")
    r.service.resume_retrain_runs()
    join(r.rid)
    run = r.service.store.get_run(r.rid)
    assert run["status"] == "completed" and len(r.calls) == 16
    assert fresh in run["template_search"]["attempts"].values()
    assert r.probes[-1] >= at("10:35:57")
