"""A panel keeps its lease while a persona answers; the executor keeps its health file fresh.

Real WorkflowStateStore on a virtual clock that only advances when the executor renews
(one poll interval per renewal), so a 146 s answer against a 120 s lease takes no real time.
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from services.consultation import workflow_executor as wf
from services.consultation.provider import QualifiedContribution
from services.consultation.workflow_state import StaleWorkflowClaim, WorkflowStateStore

TENANT = "tenant-panel-lease"
LEASE = 120


def _config(tmp_path, **overrides):
    return wf.ExecutorConfig(
        api_url="http://x", tenant_id=TENANT, api_token="t", provider_url="http://p",
        provider_token="t", provider_service_actor="a", handoff_sink_url="", handoff_token="",
        worker_id="w", state_path=str(tmp_path / "s.sqlite3"), lease_seconds=LEASE, **overrides)


@pytest.fixture
def fast_poll(monkeypatch):
    class _Fast:
        def __init__(self, future):
            self._future = future

        def result(self, timeout=None):
            return self._future.result(timeout=0.005 if timeout is not None else None)

        def done(self):
            return self._future.done()

    class _Pool(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            return _Fast(super().submit(*args, **kwargs))

    monkeypatch.setattr(wf, "ThreadPoolExecutor", _Pool)
    return _Fast


def _contribution(request_id, persona):
    return QualifiedContribution.from_payload({
        "contribution_id": f"c-{request_id}-{persona}", "tenant_id": TENANT, "request_id": request_id,
        "participant_type": "persona", "participant_ref": persona, "summary": "s",
        "recommendation": "approve", "confidence": .5,
        "event_content": {"claims": [{"claim": "c", "evidence_refs": ["i1"]}], "summary_evidence_refs": ["i1"]},
        "evidence": [{"id": "i1", "evidence_type": "case_file_item", "link": "casefile://i1"}], "findings": []},
        expected_tenant_id=TENANT, expected_request_id=request_id)


def _setup(tmp_path, clock):
    config = _config(tmp_path)
    state = WorkflowStateStore(config.state_path, now=lambda: clock[0])
    state.ensure_request(tenant_id=TENANT, request_id="req-1")
    claim = state.claim_next(tenant_id=TENANT, lease_owner="w", lease_seconds=LEASE)
    renew = state.renew

    def virtual_renew(c, *, lease_seconds):
        renewed = renew(c, lease_seconds=lease_seconds)
        clock[0] += lease_seconds / 3
        return renewed

    state.renew = virtual_renew
    return config, state, claim


def test_panel_saves_a_contribution_longer_than_the_lease_on_the_first_attempt(tmp_path, fast_poll):
    clock = [1_000_000.0]
    config, state, claim = _setup(tmp_path, clock)
    calls = []

    class SlowProvider:
        def obtain(self, **kwargs):
            calls.append(kwargs["participant_scope"])
            start = clock[0]
            for _ in range(5000):
                if clock[0] - start >= 146:
                    break
                assert state.claim_next(tenant_id=TENANT, lease_owner="rival", lease_seconds=3) is None
                time.sleep(0.001)
            else:
                pytest.fail("the panel did not renew its lease while the persona answered")
            return _contribution("req-1", "persona-a")

    gathered: dict = {}
    got = wf._panel_contribution(
        claim=claim, state=state, config=config, provider=SlowProvider(),
        request={"request_id": "req-1", "case_file": {"case_file_id": "cf"}},
        participant={"persona_id": "persona-a", "role": "risk"}, gathered=gathered)
    assert got.participant_ref == "persona-a" and calls == ["persona-a"]
    row = state.get(tenant_id=TENANT, request_id="req-1")
    assert row["status"] == "leased" and "persona-a" in row["contribution"]["panel_contributions"]


def test_stale_renewal_stops_the_claim_and_saves_nothing(tmp_path, fast_poll):
    clock = [1_000_000.0]
    config, state, claim = _setup(tmp_path, clock)
    saved = []
    state.save_progress = lambda *a, **k: saved.append(k)
    state.renew = lambda *a, **k: (_ for _ in ()).throw(StaleWorkflowClaim("stale"))
    joined = []

    class Provider:
        def obtain(self, **kwargs):
            time.sleep(0.2)
            joined.append(True)
            return _contribution("req-1", "persona-a")

    with pytest.raises(StaleWorkflowClaim):
        wf._panel_contribution(
            claim=claim, state=state, config=config, provider=Provider(),
            request={"request_id": "req-1", "case_file": {}},
            participant={"persona_id": "persona-a", "role": "risk"}, gathered={})
    assert saved == [] and joined == [True]  # call joined, nothing saved


def _tick_setup(tmp_path, monkeypatch, clock, calls_seconds, hang=False):
    config = _config(tmp_path)
    state = WorkflowStateStore(config.state_path, now=lambda: clock[0])
    monkeypatch.setattr(wf, "fetch_pending_requests", lambda c: [{"request_id": "req-1", "tenant_id": TENANT}])
    monkeypatch.setattr(wf, "_monotonic", lambda: clock[0])
    renew = state.renew

    def virtual_renew(c, *, lease_seconds):
        renewed = renew(c, lease_seconds=lease_seconds)
        clock[0] += lease_seconds / 3
        return renewed

    state.renew = virtual_renew
    stamps = []

    def execute_claim(*, config, state, provider, claim):
        for seconds in calls_seconds:
            start = clock[0]

            def slow():
                for _ in range(20000):
                    if clock[0] - start >= seconds:
                        return "ok"
                    time.sleep(0.0005)
                return "late"

            wf._await_with_lease(config, lambda: wf._renew(state, claim, config), slow)
        return {"request_id": claim.request_id, "outcome": "completed", "detail": ""}

    monkeypatch.setattr(wf, "execute_claim", execute_claim)
    return config, state, stamps


def test_tick_with_three_slow_calls_keeps_the_health_file_age_within_90_seconds(tmp_path, monkeypatch, fast_poll):
    clock = [1_000_000.0]
    config, state, stamps = _tick_setup(tmp_path, monkeypatch, clock, [150, 150, 150])
    health = tmp_path / "workflow-health.json"
    base = {"status": "ok", "last_success_at": "old", "functional_health": {"ready": True}}

    def progress():
        stamps.append(clock[0])
        wf._write_health(str(health), {**base, "progress_at": "t", "tick_in_progress": True})

    result = wf.run_tick(config=config, state=state, provider=object(), progress=progress)
    assert result["completed"] == 1
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) >= 9 and max(gaps) <= 90, gaps
    written = json.loads(health.read_text())
    assert written["status"] == "ok" and written["last_success_at"] == "old"  # refresh never advances them


def test_a_call_hanging_past_its_budget_stops_refreshing(tmp_path, monkeypatch, fast_poll):
    clock = [1_000_000.0]
    config, state, stamps = _tick_setup(tmp_path, monkeypatch, clock, [])
    budget = 2 * config.timeout_seconds
    interval = config.lease_seconds / 3
    release = threading.Event()
    poll = fast_poll.result
    polls = 0
    max_polls = 3 * budget / interval
    started = clock[0]

    def result(future, timeout=None):
        nonlocal polls
        if timeout is not None:
            polls += 1
        # Release on the untimed join. Cap polls even if missing renewals freeze the clock.
        if timeout is None or polls > max_polls:
            release.set()
            return poll(future)
        return poll(future, timeout)

    monkeypatch.setattr(fast_poll, "result", result)

    def execute_claim(*, config, state, provider, claim):
        stamps.clear()  # Exclude run_tick's pre-claim progress.
        # Only _tick_setup's real store renewals advance the virtual clock.
        # The wait timeout protects pool shutdown if the executor exits early.
        released = wf._await_with_lease(config, lambda: wf._renew(state, claim, config), release.wait, 5)
        if not released:
            pytest.fail("hung call timed out before the executor joined it")
        return {"request_id": claim.request_id, "outcome": "completed", "detail": ""}

    monkeypatch.setattr(wf, "execute_claim", execute_claim)
    tick = wf.run_tick(config=config, state=state, provider=object(),
                       progress=lambda: release.is_set() or stamps.append(clock[0]))
    elapsed = [stamp - started for stamp in stamps]
    assert tick["completed"] == 1, tick["errors"]
    assert any(0 < t <= budget for t in elapsed), "healthy part of the wait refreshes"
    assert max(elapsed) <= budget + interval, "refreshing stopped after the budget"
    assert polls <= max_polls, "executor never joined the hung call"
    assert clock[0] - started >= budget, "call joined before its budget was exhausted"
