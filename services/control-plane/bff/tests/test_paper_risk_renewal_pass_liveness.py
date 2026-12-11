"""PAPER-RISK-RENEWAL-PASS-LIVENESS-20261210: renewal is isolated from the provisioning/enrollment pass."""
from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest

from services.control_plane.bff.personas import service as ps


@pytest.fixture(autouse=True)
def _reset():
    ps._reset_paper_risk_renewal_state_for_tests()
    ps._PAPER_RISK_RENEWAL_THREADS.clear()
    yield
    ps._PAPER_RISK_RENEWAL_THREADS.clear()


def _stub_renewal(monkeypatch, calls):
    def once():
        calls.append(1)
        ps._record_paper_risk_renewal_check("p1")
        ps._record_paper_risk_renewal_pass_completed()
        return 1

    monkeypatch.setattr(ps, "_reconcile_paper_risk_policy_renewal_once", once)


def test_enrollment_raising_every_pass_still_renews(monkeypatch):
    calls: list[int] = []
    _stub_renewal(monkeypatch, calls)
    monkeypatch.setattr(ps, "_reconcile_persona_provisioning_once", lambda: 0)

    def boom():
        raise RuntimeError("enrollment down")

    monkeypatch.setattr(ps, "_reconcile_paper_enrollment_once", boom)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            ps._reconcile_persona_provisioning_pass()
        assert asyncio.run(ps._run_paper_risk_renewal_pass_bounded(5)) is True
    assert len(calls) == 3
    assert ps.paper_risk_renewal_status()["stale"] is False


def test_blocked_provisioning_step_does_not_stop_renewal(monkeypatch):
    calls: list[int] = []
    _stub_renewal(monkeypatch, calls)
    release = threading.Event()
    monkeypatch.setattr(ps, "_reconcile_persona_provisioning_once", lambda: release.wait(30))
    monkeypatch.setattr(ps, "_reconcile_paper_enrollment_once", lambda: 0)

    async def scenario():
        blocked = asyncio.create_task(asyncio.to_thread(ps._reconcile_persona_provisioning_pass))
        await asyncio.sleep(0.05)
        ok = await ps._run_paper_risk_renewal_pass_bounded(5)
        release.set()
        await blocked
        return ok

    assert asyncio.run(scenario()) is True
    assert calls == [1]


def test_hung_renewal_pass_is_abandoned_and_next_pass_runs(monkeypatch):
    release = threading.Event()
    state = {"n": 0}

    def once():
        state["n"] += 1
        if state["n"] == 1:
            release.wait(30)
            return 0
        ps._record_paper_risk_renewal_pass_completed()
        return 1

    monkeypatch.setattr(ps, "_reconcile_paper_risk_policy_renewal_once", once)

    async def scenario():
        first = await ps._run_paper_risk_renewal_pass_bounded(0.2)
        second = await ps._run_paper_risk_renewal_pass_bounded(5)
        release.set()
        return first, second

    assert asyncio.run(scenario()) == (False, True)
    assert ps.paper_risk_renewal_status()["abandoned_passes"] == 1


def test_stale_indicator_turns_on_without_completed_check():
    now = datetime.now(timezone.utc)
    assert ps.paper_risk_renewal_status(now)["stale"] is False
    assert ps.paper_risk_renewal_status(now + timedelta(minutes=31))["stale"] is True
    ps._record_paper_risk_renewal_check("p1")
    ps._record_paper_risk_renewal_pass_completed()
    status = ps.paper_risk_renewal_status(now + timedelta(minutes=29))
    assert status["stale"] is False and status["pools"]["p1"]["stale"] is False
    status = ps.paper_risk_renewal_status(now + timedelta(minutes=31))
    assert status["stale"] is True and status["pools"]["p1"]["stale"] is True
