from __future__ import annotations

from dataclasses import dataclass

import pytest

from scripts import retire_dev_paper_release_cases as retire


@dataclass
class Rec:
    idempotency_key: str
    created_at: str
    state: str = "succeeded"
    tenant_id: str = "tenant-dev"
    persona_id: str = ""


class Store:
    def __init__(self, records):
        self.records = records

    def list_all(self):
        return list(self.records)


class Coordinator:
    """Fake retire_case entrypoint: retires like the real coordinator."""

    def __init__(self, pending=(), boom=()):
        self.calls = []
        self.reasons = {}
        self.pending = set(pending)
        self.boom = set(boom)

    def __call__(self, tenant_id, persona_id, *, reason):
        self.calls.append(persona_id)
        self.reasons[persona_id] = reason
        if persona_id in self.boom:
            raise RuntimeError("coordinator down")
        if persona_id in self.pending:
            return {"persona_id": persona_id, "state": "provisioning",
                    "retirement": {"status": "pending", "pending_step": "saga"}}
        return {"persona_id": persona_id, "state": "retired",
                "retirement": {"status": "retired"}}


KEYS = [f"dev-paper-release-{n}-1" for n in (1, 2, 3, 4)]


def _store(states=None):
    states = states or {}
    return Store([
        Rec(k, f"2026-10-{i + 1:02d}", state=states.get(k, "succeeded"),
            persona_id=f"p-{i + 1}")
        for i, k in enumerate(KEYS)
    ])


def _run(store, coord, **kw):
    kw.setdefault("dry_run", False)
    return retire.execute(
        store=store, retire_case=coord, run_id="9", timeout_seconds=120, **kw
    )


def test_accepted_retires_every_case_but_this_runs():
    coord = Coordinator()
    out = _run(_store(), coord, outcome="accepted", new_case_key=KEYS[3])
    assert sorted(coord.calls) == ["p-1", "p-2", "p-3"]
    assert out["status"] == "retired"


def test_accepted_is_independent_of_recency():
    coord = Coordinator()
    _run(_store(), coord, outcome="accepted", new_case_key=KEYS[0])
    assert sorted(coord.calls) == ["p-2", "p-3", "p-4"]


@pytest.mark.parametrize("state", ["reserved", "provisioning", "succeeded", "failed", "compensated"])
def test_every_retirable_case_state_is_selected(state):
    coord = Coordinator()
    out = _run(_store({KEYS[0]: state}), coord, outcome="accepted", new_case_key=KEYS[3])
    assert "p-1" in coord.calls
    assert out["case_states"][KEYS[0]] == state


def test_retired_case_is_reported_not_called_again():
    coord = Coordinator()
    out = _run(_store({KEYS[0]: "retired"}), coord, outcome="accepted", new_case_key=KEYS[3])
    assert "p-1" not in coord.calls
    assert out["already_retired"] == [KEYS[0]]


def test_compensated_retires_only_this_runs_case():
    coord = Coordinator()
    out = _run(_store(), coord, outcome="compensated", new_case_key=KEYS[3])
    assert coord.calls == ["p-4"] and out["status"] == "retired"


def test_compensated_with_unprovisioned_or_missing_key_touches_nothing():
    for key in ("dev-paper-release-9-1", ""):
        coord = Coordinator()
        out = _run(_store(), coord, outcome="compensated", new_case_key=key)
        assert coord.calls == [] and out["retire"] == []


def test_replay_reason_is_stable_and_run_independent():
    coord = Coordinator()
    _run(_store(), coord, outcome="accepted", new_case_key=KEYS[3])
    assert coord.reasons["p-1"] == f"retire dev paper release case {KEYS[0]}"


def test_unconverged_case_is_partial_evidence():
    coord = Coordinator(pending={"p-2"})
    out = _run(_store(), coord, outcome="accepted", new_case_key=KEYS[3])
    assert out["status"] == "partial"
    assert out["results"][KEYS[1]] == "pending"
    assert out["results"][KEYS[0]] == "retired"


def test_coordinator_error_is_recorded_and_others_continue():
    coord = Coordinator(boom={"p-1"})
    out = _run(_store(), coord, outcome="accepted", new_case_key=KEYS[3])
    assert KEYS[0] in out["errors"] and out["status"] == "partial"
    assert "p-2" in coord.calls and "p-3" in coord.calls


def test_dry_run_is_read_only():
    coord = Coordinator()
    out = _run(_store(), coord, outcome="accepted", new_case_key="", dry_run=True)
    assert coord.calls == [] and out["status"] == "dry_run"
    assert sorted(out["retire"]) == sorted(KEYS)
    assert out["executable"] is False and out["refusal"]


def test_non_release_and_pending_cases_are_ignored():
    store = _store()
    store.records.append(Rec("dev-paper-bootstrap-x", "2026-10-09"))
    store.records.append(Rec("dev-paper-release-5-1", "2026-10-09", state="weird"))
    out = _run(store, Coordinator(), outcome="accepted", new_case_key=KEYS[3])
    assert out["observed_cases"] == 4


def test_deadline_bounds_work():
    coord = Coordinator()
    out = retire.execute(
        store=_store(), retire_case=coord, run_id="9", dry_run=False,
        outcome="accepted", new_case_key=KEYS[3], timeout_seconds=1,
        monotonic=iter([0, 5, 5, 5, 5, 5]).__next__,
    )
    assert set(out["results"].values()) == {"not_attempted_deadline"}
    assert coord.calls == []


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


def _fake_call(clock, durations):
    """call_with_timeout fake: each call takes durations[i] fake seconds."""
    it = iter(durations)

    def call(fn, timeout):
        if getattr(fn, "__name__", "") == "list_all":
            return True, fn(), None
        took = next(it)
        if took > timeout:
            clock.now += timeout
            return False, None, None
        clock.now += took
        return True, fn(), None

    return call


def _bounded(clock, durations, coord, *, timeout=100, started_at=None, outcome="accepted"):
    return retire.execute(
        store=_store(), retire_case=coord, run_id="9", dry_run=False,
        outcome=outcome, new_case_key=KEYS[3], timeout_seconds=timeout,
        monotonic=clock, started_at=started_at,
        call_with_timeout=_fake_call(clock, durations),
    )


def test_slow_case_overrunning_budget_still_yields_evidence():
    clock, coord = Clock(), Coordinator()
    out = _bounded(clock, [10, 500], coord)
    assert out["results"] == {
        KEYS[0]: "retired", KEYS[1]: "pending", KEYS[2]: "not_attempted_deadline"
    }
    assert out["deadline_reached"] is True and out["status"] == "partial"
    assert clock.now <= 100
    assert out["budget_seconds"] == 100
    assert out["duration_seconds"][KEYS[0]] == 10
    assert out["duration_seconds"][KEYS[1]] == 90


def test_deadline_between_cases_leaves_rest_unattempted():
    clock, coord = Clock(), Coordinator()
    out = _bounded(clock, [85], coord, timeout=100)
    assert out["results"][KEYS[0]] == "retired"
    assert out["results"][KEYS[1]] == "not_attempted_deadline"
    assert out["results"][KEYS[2]] == "not_attempted_deadline"
    assert coord.calls == ["p-1"]


def test_reserve_follows_slowest_observed_case():
    clock, coord = Clock(), Coordinator()
    out = _bounded(clock, [60], coord, timeout=100)
    assert out["results"][KEYS[1]] == "not_attempted_deadline"
    assert out["duration_seconds"] == {KEYS[0]: 60}


def test_budget_counts_from_process_start():
    clock, coord = Clock(95), Coordinator()
    out = _bounded(clock, [1], coord, timeout=100, started_at=0.0)
    assert coord.calls == []
    assert set(out["results"].values()) == {"not_attempted_deadline"}


def test_normal_completion_records_durations():
    clock, coord = Clock(), Coordinator()
    out = _bounded(clock, [2, 3, 4], coord)
    assert out["status"] == "retired" and out["deadline_reached"] is False
    assert out["duration_seconds"] == {KEYS[0]: 2, KEYS[1]: 3, KEYS[2]: 4}


def test_real_thread_overrun_returns_before_case_finishes():
    import time as _t

    finished, _, _ = retire._call_with_timeout(lambda: _t.sleep(5), 0.1)
    assert finished is False
    finished, value, exc = retire._call_with_timeout(lambda: 7, 1)
    assert (finished, value, exc) == (True, 7, None)


def test_main_exits_zero_with_evidence_on_deadline(monkeypatch, capsys):
    # The runtime build blocks, so the stage at the deadline is deterministic.
    import threading

    release = threading.Event()

    def blocked_build():
        release.wait(30)
        return _store(), Coordinator()

    monkeypatch.setattr(retire, "_build_runtime", blocked_build)
    monkeypatch.setattr(retire, "_PROCESS_START", retire.time.monotonic() - 1000)
    try:
        rc = retire.main(["--outcome", "accepted", "--new-case-key", KEYS[3],
                          "--timeout-seconds", "10"])
    finally:
        release.set()
    out = capsys.readouterr().out
    assert rc == 0 and '"deadline_reached": true' in out
    assert '"deadline_stage": "build_runtime"' in out


def test_unknown_outcome_is_rejected():
    with pytest.raises(retire.RetireError):
        retire.plan_retirement([], outcome="bogus", new_case_key="x")


@pytest.mark.parametrize("kind", ["missing", "unknown", "not_succeeded", "retired"])
def test_accepted_refuses_all_writes_without_a_succeeded_served_case(kind):
    key = KEYS[3]
    states = {}
    if kind == "missing":
        key = ""
    elif kind == "unknown":
        key = "dev-paper-release-9-1"
    elif kind == "not_succeeded":
        states = {KEYS[3]: "provisioning"}
    else:
        states = {KEYS[3]: "retired"}
    coord = Coordinator()
    out = _run(_store(states), coord, outcome="accepted", new_case_key=key)
    assert coord.calls == []
    assert out["status"] == "refused" and out["refusal"]


def test_served_case_is_never_retired():
    coord = Coordinator()
    _run(_store(), coord, outcome="accepted", new_case_key=KEYS[3])
    assert "p-4" not in coord.calls


def test_script_never_touches_saga_or_database_itself():
    code = open(retire.__file__, encoding="utf-8").read().split('"""', 2)[2]
    for banned in ("/api/deployment", "/failure", "/api/runtime-bindings",
                   "psycopg", "classify_saga", "transport.post"):
        assert banned not in code


def test_unavailable_retire_case_is_evidence_without_fallback(monkeypatch, capsys):
    def unavailable():
        raise retire.RetireCaseUnavailable("no retire_case")

    monkeypatch.setattr(retire, "_build_runtime", unavailable)
    rc = retire.main(["--outcome", "accepted", "--new-case-key", KEYS[3]])
    out = capsys.readouterr().out
    assert rc == 1 and '"status": "retire_case_unavailable"' in out
    assert '"schema_version": "pantheon.dev-paper-release-case-retire.v2"' in out


def test_build_runtime_reports_unavailable_when_image_lacks_entrypoint(monkeypatch):
    from services.control_plane.bff.personas import service

    monkeypatch.delattr(service, "retire_persona_provisioning_case", raising=False)
    with pytest.raises(retire.RetireCaseUnavailable):
        retire._build_runtime()


def test_build_runtime_composes_persona_service_via_app_factory(monkeypatch):
    from services.control_plane.bff.personas import service

    monkeypatch.setattr(service, "_composed_persona_service", None)
    monkeypatch.setenv("RANKING_STORE_DSN", "postgresql://test:test@localhost:5432/test")
    store, retire_case = retire._build_runtime()
    assert service._composed_persona_service is not None
    assert callable(retire_case) and store is not None
    # the write owner the coordinator needs to archive the final Persona resolves
    assert service._get_active_write_owner() is not None


_PROC = """
import importlib.util, json, sys, threading, time
spec = importlib.util.spec_from_file_location("retire", {path!r})
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
mod.WATCHDOG_MARGIN_SECONDS = 0.3
mode = {mode!r}
class Rec:
    def __init__(s, k, i):
        s.idempotency_key, s.created_at, s.state = k, "2026-10-%02d" % i, "succeeded"
        s.tenant_id, s.persona_id = "t", "p-%d" % i
class Store:
    def list_all(s):
        if mode == "list":
            time.sleep(30)
        return [Rec(k, i + 1) for i, k in enumerate({keys!r})]
def retire_case(t, p, *, reason):
    time.sleep(30)
def build():
    if mode == "build":
        time.sleep(30)
    return Store(), retire_case
mod._build_runtime = build
mod.CASE_RESERVE_FLOOR_SECONDS = 0.0
mod._exit_process(mod.main(["--outcome", "accepted", "--new-case-key", {keys!r}[3],
                            "--timeout-seconds", "0.5"]))
"""


@pytest.mark.parametrize("mode", ["build", "list", "case"])
def test_real_process_prints_evidence_and_exits_zero_within_budget(mode):
    import json
    import subprocess
    import sys

    code = _PROC.format(path=retire.__file__, mode=mode, keys=KEYS)
    # Blocked work sleeps 30s; if the budget were not honoured the subprocess
    # timeout fails the test. Elapsed time is not asserted.
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True,
                          text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["deadline_reached"] is True and out["status"] == "partial"
    if mode == "case":
        assert out["results"][KEYS[0]] == "pending"
        assert out["results"][KEYS[1]] == "not_attempted_deadline"
    else:
        assert out["deadline_stage"] == ("build_runtime" if mode == "build" else "list_cases")


def test_blocked_list_all_in_execute_is_bounded():
    import threading

    release = threading.Event()

    class Blocked:
        def list_all(self):
            release.wait(timeout=10)  # held until the test releases it; not asserted

    try:
        out = retire.execute(store=Blocked(), retire_case=Coordinator(), outcome="accepted",
                             new_case_key=KEYS[3], run_id="r", dry_run=False,
                             timeout_seconds=0.2)
        # execute() returned while the dependency was still blocked.
        assert not release.is_set()
    finally:
        release.set()
    assert out["deadline_reached"] is True and out["deadline_stage"] == "list_cases"


class Sequenced(Coordinator):
    """Pending for the first ``n`` calls of a persona, then retired."""

    def __init__(self, pending_calls=None, boom=()):
        super().__init__(boom=boom)
        self.pending_calls = dict(pending_calls or {})

    def __call__(self, tenant_id, persona_id, *, reason):
        seen = self.calls.count(persona_id)
        out = super().__call__(tenant_id, persona_id, reason=reason)
        if seen < self.pending_calls.get(persona_id, 0):
            return {"persona_id": persona_id, "state": "provisioning",
                    "retirement": {"status": "pending"}}
        return out


def _replay(clock, durations, coord, *, poll=5.0, timeout=180, store=None):
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.now += seconds

    fake = _fake_call(clock, durations)

    def call(fn, timeout):
        try:
            return fake(fn, timeout)
        except RuntimeError as exc:  # a raising retire_case, as in the real call
            return True, None, exc

    out = retire.execute(
        store=store or _store(), retire_case=coord, run_id="9", dry_run=False,
        outcome="accepted", new_case_key=KEYS[3], timeout_seconds=timeout,
        monotonic=clock, call_with_timeout=call,
        poll_seconds=poll, sleep=sleep,
    )
    return out, sleeps


def test_pending_then_retired_on_second_call_ends_retired():
    clock, coord = Clock(), Sequenced({"p-2": 1})
    out, sleeps = _replay(clock, [2, 20, 2, 3], coord)
    assert out["status"] == "retired" and out["deadline_reached"] is False
    assert coord.calls.count("p-2") == 2
    assert coord.calls.count("p-1") == 1 and coord.calls.count("p-3") == 1
    assert out["attempts"] == {KEYS[0]: 1, KEYS[1]: 2, KEYS[2]: 1}
    assert out["duration_seconds"][KEYS[1]] == 23
    assert sleeps == [5.0]


def test_pending_every_call_stops_when_reserve_forbids():
    clock, coord = Clock(), Sequenced({"p-1": 99})
    out, sleeps = _replay(clock, [30, 1, 1] + [30] * 10, coord, timeout=100)
    assert out["results"][KEYS[0]] == "pending"
    assert out["deadline_reached"] is True and out["status"] == "partial"
    # 30+1+1 | 5 + 30 -> t=67 | 5 -> t=72: 28s left < slowest 30, no new call.
    assert coord.calls.count("p-1") == 2
    assert sleeps == [5.0, 5.0]
    assert clock.now <= 100


def test_case_that_raises_is_not_replayed():
    clock, coord = Clock(), Sequenced({"p-2": 1}, boom={"p-1"})
    out, _ = _replay(clock, [1, 1, 1, 1], coord)
    assert coord.calls.count("p-1") == 1
    assert out["results"][KEYS[0]] == "error"
    assert out["results"][KEYS[1]] == "retired"
    assert out["status"] == "partial"


def test_not_attempted_case_is_never_replayed():
    clock, coord = Clock(), Sequenced({"p-1": 99})
    out, _ = _replay(clock, [60, 1, 1], coord, timeout=100)
    assert out["results"][KEYS[1]] == "not_attempted_deadline"
    assert "p-2" not in coord.calls and "p-3" not in coord.calls


def test_replay_only_touches_pending_cases_in_scope():
    clock, coord = Clock(), Sequenced({"p-2": 1})
    store = _store({KEYS[0]: "retired"})
    out, _ = _replay(clock, [1, 1, 1, 1], coord, store=store)
    assert "p-1" not in coord.calls and "p-4" not in coord.calls
    assert out["status"] == "retired"


def test_no_poll_seconds_means_single_pass():
    coord = Sequenced({"p-2": 1})
    out = _run(_store(), coord, outcome="accepted", new_case_key=KEYS[3])
    assert out["results"][KEYS[1]] == "pending" and coord.calls.count("p-2") == 1


def test_poll_seconds_help_and_default():
    assert retire.parse_args(["--outcome", "accepted"]).poll_seconds == 5.0
    import inspect

    assert "accepted for compatibility" not in inspect.getsource(retire.parse_args)


def test_watchdog_during_replay_prints_within_budget(monkeypatch, capsys):
    import threading

    release = threading.Event()

    class Slow(Sequenced):
        def __call__(self, tenant_id, persona_id, *, reason):
            if self.calls:
                release.wait(30)
            return super().__call__(tenant_id, persona_id, reason=reason)

    store = Store([Rec(KEYS[0], "2026-10-01", persona_id="p-1"),
                   Rec(KEYS[1], "2026-10-02", persona_id="p-2")])
    monkeypatch.setattr(retire, "_build_runtime",
                        lambda: (store, Slow({"p-1": 99})))
    monkeypatch.setattr(retire, "WATCHDOG_MARGIN_SECONDS", 0.2)
    monkeypatch.setattr(retire, "CASE_RESERVE_FLOOR_SECONDS", 0.0)
    monkeypatch.setattr(retire, "_PROCESS_START", retire.time.monotonic())
    started = retire.time.monotonic()
    try:
        rc = retire.main(["--outcome", "accepted", "--new-case-key", KEYS[1],
                          "--timeout-seconds", "1", "--poll-seconds", "0.01"])
    finally:
        release.set()
    out = capsys.readouterr().out
    assert rc == 0 and '"deadline_reached": true' in out
    assert retire.time.monotonic() - started < 3


def test_pre_restore_retires_only_this_runs_case_and_records_preparation_only():
    store = _store({KEYS[0]: "succeeded", KEYS[1]: "failed", KEYS[2]: "compensated"})
    store.records.append(Rec("operator-case-alpha", "2026-10-05", state="succeeded", persona_id="p-op"))
    store.records.append(Rec("manual-provisioning-1", "2026-10-06", state="provisioning", persona_id="p-manual"))
    coord = Coordinator()
    out = _run(store, coord, outcome="pre_restore", new_case_key=KEYS[3])
    assert coord.calls == ["p-4"]
    assert out["outcome"] == "pre_restore"
    assert out["preparation_only"] is True
    assert out["status"] == "retired"
    assert out["retire"] == [KEYS[3]]
    assert out["results"] == {KEYS[3]: "retired"}
    assert [r.idempotency_key for r in store.records] == [
        *KEYS,
        "operator-case-alpha",
        "manual-provisioning-1",
    ]


def test_pre_restore_no_case_or_already_retired_is_noop_and_accepted_refusal_unchanged():
    coord = Coordinator()
    out_missing = _run(_store(), coord, outcome="pre_restore", new_case_key="dev-paper-release-99-1")
    assert coord.calls == []
    assert out_missing["retire"] == []
    assert out_missing["status"] == "retired"
    assert out_missing["preparation_only"] is True

    out_settled = _run(_store({KEYS[3]: "retired"}), coord, outcome="pre_restore", new_case_key=KEYS[3])
    assert coord.calls == []
    assert out_settled["already_retired"] == [KEYS[3]]
    assert out_settled["status"] == "retired"

    # Accepted cleanup is never broadened and retired is never aliased to succeeded.
    out_accepted = _run(_store({KEYS[3]: "retired"}), coord, outcome="accepted", new_case_key=KEYS[3])
    assert out_accepted["status"] == "refused"
    assert out_accepted["executable"] is False
    assert out_accepted["preparation_only"] is False
    assert coord.calls == []


def test_pre_restore_requires_new_case_key_and_records_truthful_error_evidence(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        retire.parse_args(["--outcome", "pre_restore"])

    monkeypatch.setattr(retire, "_PROCESS_START", retire.time.monotonic())
    monkeypatch.setattr(
        retire,
        "_build_runtime",
        lambda: (_ for _ in ()).throw(retire.RetireCaseUnavailable("missing retire_case")),
    )
    rc = retire.main(["--outcome", "pre_restore", "--new-case-key", KEYS[3], "--run-id", "42-1"])
    out = capsys.readouterr().out
    assert rc == 1
    assert '"outcome": "pre_restore"' in out
    assert '"preparation_only": true' in out
    assert f'"new_case_key": "{KEYS[3]}"' in out
    assert '"status": "retire_case_unavailable"' in out

