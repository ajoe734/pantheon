"""CARD-GATE-EVALUATION-READY-20261210: a hypothesis card is evaluated on current governed data, a gate verdict is
final, data failures cost nothing, and one tick does a bounded amount of work."""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from services.research import governed_market_dataset as gmd
from services.research.alpha_replication import admission as admission_module
from services.research.alpha_replication import card_production_wiring as wiring
from services.research.alpha_replication.admission import (
    CardSpecAdmissionOwner,
    ReplicationAdmissionStore,
    card_run_registered,
    discard_card_evaluation,
    load_card_evaluation,
    persist_card_evaluation,
)
from services.research.alpha_replication.controller_state import ControllerState, ControllerStateStore
from services.research.alpha_replication import replication_controller
from services.research.alpha_replication.queue import AlphaReplicationQueue
from services.research.alpha_replication.replication_controller import (
    ReplicationControllerConfig,
    _admit_card_specs,
    _controller_lease_seconds,
    _evaluation_guard,
    run_controller_tick,
)
from services.research.alpha_replication import revalidation_worker
from services.research.alpha_replication.revalidation_worker import (
    CARD_EVALUATION_LEASE_SECONDS,
    CARD_EVALUATION_MAX_SECONDS,
    MARKET_EVALUATION_LOCK,
    TEMPLATE_BATCH_RUNNING_REASON,
    AlphaRevalidationWorker,
    EvaluationDeferred,
    memory_refusal,
)
from services.research.strategy_spec.conversion import build_card_strategy_artifact
from services.research.alpha_replication.test_revalidation_worker import (
    FakeAuthority,
    FakeGateResponse,
    _queue_payload,
    _registry_entry,
    _strategy_spec,
)

MIB = 1024 * 1024
PIN = "gmd-2026-10-30-aaaaaaaaaaaa"  # the snapshot pinned when the card was compiled
CURRENT = "gmd-2026-12-09-bbbbbbbbbbbb"  # the snapshot read at gate time
AS_OF = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)  # settled end day 2026-12-09


def test_a_deferred_card_does_not_hold_back_the_plain_spec_behind_it(tmp_path):
    """One long-lived worker: a card deferred for memory stays first in the queue, no other card is tried that tick
    (it would meet the same refusal), and the plain spec queued behind it is still claimed and evaluated."""
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority, probe=lambda: (700 * MIB, 1024 * MIB))
    first, first_entry = _card(tmp_path, "one")
    second, second_entry = _card(tmp_path, "two")
    plain = _queue_payload(strategy_spec_id="reg-plain-1.0.0", strategy_id="strat-plain")
    entries = {first["strategy_spec_id"]: first_entry, second["strategy_spec_id"]: second_entry,
               plain["strategy_spec_id"]: _registry_entry(plain, _strategy_spec(strategy_id="strat-plain"))}
    for payload in (first, second, plain):
        queue.enqueue(payload)
    pr = Probe(tmp_path, entries)
    for tick in (1, 2):  # the next tick meets the same queue: the deferred card is claimed first again
        result = pr.run(worker)
        assert [d["strategy_spec_id"] for d in result["deferred"]] == [first["strategy_spec_id"]]
        assert result["card_evaluations"] == 0
        held = queue.get_entry("tenant-a", first["strategy_spec_id"])
        assert held["status"] == "pending" and held["attempt_count"] == 0 and held["deferral_count"] == tick
        untouched = queue.get_entry("tenant-a", second["strategy_spec_id"])
        assert untouched["status"] == "pending" and untouched["attempt_count"] == 0 and not untouched.get("deferral_count")
        assert queue.get_entry("tenant-a", plain["strategy_spec_id"])["attempt_count"] >= 1
    assert len(pr.gate_requests) == 1  # the plain spec is evaluated once and is final; no card reached the gate
    assert MARKET_EVALUATION_LOCK.acquire(blocking=False)
    MARKET_EVALUATION_LOCK.release()


def test_a_non_card_deferral_still_stops_the_tick(tmp_path):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    first = _queue_payload(strategy_spec_id="reg-plain-a-1.0.0", strategy_id="strat-a")
    second = _queue_payload(strategy_spec_id="reg-plain-b-1.0.0", strategy_id="strat-b")
    entries = {p["strategy_spec_id"]: _registry_entry(p, _strategy_spec(strategy_id=p["strategy_id"]))
               for p in (first, second)}
    queue.enqueue(first)
    queue.enqueue(second)
    pr = Probe(tmp_path, entries)
    with mock.patch.object(worker, "_lift_card_inputs", side_effect=EvaluationDeferred("store_unavailable")):
        result = pr.run(worker)
    assert [d["strategy_spec_id"] for d in result["deferred"]] == [first["strategy_spec_id"]]
    assert queue.get_entry("tenant-a", second["strategy_spec_id"])["attempt_count"] == 0


def test_memory_returned_by_an_earlier_read_is_released_before_the_guard_refuses(monkeypatch):
    """Same 90% line and increment: the guard only hands freed heap back to the OS once and re-reads RSS."""
    released = []
    monkeypatch.setattr(revalidation_worker, "release_free_memory", lambda: released.append(1))
    readings = iter([(700 * MIB, 1024 * MIB), (100 * MIB, 1024 * MIB)])
    assert memory_refusal(lambda: next(readings)) is None and released == [1]
    released.clear()
    assert memory_refusal(lambda: (700 * MIB, 1024 * MIB)).startswith("market_evaluation_over_memory:")
    assert released == [1]  # one release, then the refusal stands
    released.clear()
    assert memory_refusal(lambda: (100 * MIB, 1024 * MIB)) is None and released == []  # nothing to hand back
    # the cap is not the thing that moved: at (RSS + 640 MiB) * 10 > limit * 9 the answer is still a refusal
    assert memory_refusal(lambda: (282 * MIB, 1024 * MIB)) is not None and memory_refusal(lambda: (281 * MIB, 1024 * MIB)) is None


def test_release_free_memory_is_safe_without_malloc_trim(monkeypatch):
    monkeypatch.setattr(revalidation_worker.ctypes, "CDLL", mock.Mock(side_effect=OSError("no libc")))
    revalidation_worker.release_free_memory()


# --- fixtures -----------------------------------------------------------------------------------------------

def _card_spec(strategy_id: str, *, screened: bool = True) -> dict[str, Any]:
    from services.research.vectorbt.adapter.vectorbt_adapter import build_canonical_tw_strategy_artifact

    spec = _strategy_spec(strategy_id=strategy_id)
    spec["data_dependencies"] = [{"ref": PIN, "kind": "dataset"}]
    artifact = build_canonical_tw_strategy_artifact(strategy_id=strategy_id, symbols=["2330.TW", "2317.TW"])
    if screened:
        artifact["strategy_logic"]["screen"] = {"version": "candidate_screen.v1"}
    spec["metadata"] = {
        "card_wiring": {"status": "gate_ready"},
        "strategy_artifact": artifact,
        "backtest_dataset": {"dataset_id": PIN, "binding": "governed_reference", "scope": "all_governed_tw"},
    }
    return spec


def _current_dataset(binding: dict[str, Any]) -> dict[str, Any]:
    return {
        "dataset_id": CURRENT, "snapshot_id": CURRENT, "compiled_dataset_ref": binding["dataset_id"],
        "source_dataset_refs": [f"daily_bars:{CURRENT}"], "records": [{"instrument": "2330.TW"}],
        "candidate_pool_market": {"symbols": ["2330.TW"], "source_refs": [f"daily_bars:{CURRENT}"]},
    }


def _card(tmp_path: Path, name: str = "alpha", *, screened: bool = True, tenant: str = "tenant-a"):
    payload = _queue_payload(tenant_id=tenant, strategy_spec_id=f"reg-card-{name}-1.0.0", strategy_id=f"strat-{name}")
    payload["source_kind"] = "card"
    spec = _card_spec(payload["strategy_id"], screened=screened)
    return payload, _registry_entry(payload, spec)


def _worker(tmp_path: Path, authority: FakeAuthority, *, resolver=_current_dataset, probe=lambda: (100 * MIB, 1024 * MIB),
            **kwargs):
    queue = AlphaReplicationQueue(tmp_path)
    worker = AlphaRevalidationWorker(
        queue, tmp_path, authority=authority, registry_url="http://registry.test", lease_seconds=300,
        dataset_resolver=resolver, memory_probe=probe, **kwargs)
    worker._backtest_run_store = mock.Mock()
    return queue, worker


class Probe:
    """The pieces one worker run touches: the fetched registry entry, the backtest protocol and the gate."""

    def __init__(self, tmp_path: Path, entries: dict[str, dict[str, Any]], *, passed: bool = False,
                 trials_per_evaluation: int = 1) -> None:
        self.entries, self.passed, self.trials = entries, passed, trials_per_evaluation
        self.gate_requests: list[Any] = []
        self.protocol_datasets: list[str] = []
        self.family_path = tmp_path / "family_trial_counts.json"

    def family_total(self) -> int:
        from services.research.replication.gate import FamilyTrialCounterStore

        return FamilyTrialCounterStore(self.family_path).family_total("card-family")

    def run(self, worker: AlphaRevalidationWorker, tenant: str = "tenant-a") -> dict[str, Any]:
        def protocol(**kw: Any) -> dict[str, Any]:
            self.protocol_datasets.append(kw["dataset"]["dataset_id"])
            return {"backtest_run_id": kw["run_id"], "status": "completed", "in_sample": {}, "out_of_sample": {}}

        def evaluate(gate: Any, request: Any) -> FakeGateResponse:
            self.gate_requests.append(request)
            for _ in range(self.trials):
                gate._trial_counter_store.increment("card-family")
            return FakeGateResponse(passed=self.passed, summary="replication passed" if self.passed else "rejected: oos sharpe")

        with mock.patch.object(worker, "_fetch_strategy_spec_entry",
                               side_effect=lambda spec_id: self.entries[spec_id]), \
             mock.patch("services.research.vectorbt.adapter.vectorbt_adapter.run_replication_backtest_protocol", protocol), \
             mock.patch("services.research.replication.gate.ReplicationGate.evaluate_candidate", evaluate):
            return worker.run_once(tenant_id=tenant)


# --- 1. the dataset at gate time ----------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _attested_survivorship(request, monkeypatch):
    """The fixture stores carry no owner survivorship evidence; tests that are not about it treat the pool as
    attested (as the template search tests do). ``unattested`` tests keep the real check."""
    if "unattested" not in request.node.name:
        monkeypatch.setattr("services.registry.candidate_pool.market_survivorship_attested", lambda market: True)


def _market_store(root: Path, *, short: bool = False, last: str = "2026-12-09", **kw: Any) -> list[str]:
    from services.research.tests.test_template_demand_search import _settled_market
    from services.research.tests.test_governed_market_dataset import row
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    days = _settled_market(root, last, **kw)
    if short:  # a newly listed, very liquid symbol: only its newest 100 sessions exist
        store = DailyBarsStore(root)
        for day in days[-100:]:
            rows = [row(s, day, 100.0, traded_value=v, available=datetime.fromisoformat(day + "T08:00:00+00:00"))
                    for s, v in (("2330.TW", 9e6), ("2317.TW", 9e6), ("9999.TW", 9e9))]
            store.write_day(day, rows, ingest_run_id="rs-" + day)
    return days


def _env(root: Path) -> dict[str, str]:
    return {gmd.STORE_ROOT_ENV: str(root)}


def test_a_card_whose_pin_no_longer_rederives_is_evaluated_on_the_current_snapshot(tmp_path):
    _market_store(tmp_path / "store")
    resolve = wiring.build_gate_dataset_resolver(_env(tmp_path / "store"), now=lambda: AS_OF)
    binding = {"dataset_id": "gmd-2026-01-02-deadbeefcafe", "binding": "governed_reference",
               "scope": "all_governed_tw", "symbols": ["2330.TW", "2317.TW"]}
    resolved = resolve(binding)  # the pinned id does not exist in the store: it is provenance, never re-derived
    assert resolved["dataset_id"] == resolved["snapshot_id"] and resolved["dataset_id"].startswith("gmd-2026-12-09-")
    assert resolved["compiled_dataset_ref"] == "gmd-2026-01-02-deadbeefcafe"
    assert resolved["source_dataset_refs"] == [f"daily_bars:{resolved['snapshot_id']}"]
    assert resolved["market_boundary"]["end_day"] == "2026-12-09"
    assert resolved["candidate_pool_market"]["source_refs"] == [f"daily_bars:{resolved['snapshot_id']}"]


def test_the_scans_freed_heap_is_handed_back_after_the_market_is_built_and_before_the_gate_reads_it(tmp_path):
    """The whole-market scan leaves ~260 MiB of freed heap in the process (peak cgroup 911 MiB at the 1024 MiB cap);
    the resolver returns it to the OS once the market projection exists, never earlier (the scan still needs it) and
    never after the dataset has been handed to the protocol."""
    from services.research.alpha_replication import revalidation_worker as worker
    from services.research import template_demand_search as tds

    _market_store(tmp_path / "store")
    events: list[str] = []
    real_market = tds.market_from_dataset

    def market(dataset, **kw):
        events.append("market_built")
        return real_market(dataset, **kw)

    resolve = wiring.build_gate_dataset_resolver(_env(tmp_path / "store"), now=lambda: AS_OF)
    with mock.patch.object(tds, "market_from_dataset", market), \
         mock.patch.object(worker, "release_free_memory", lambda: events.append("released")):
        resolved = resolve({"dataset_id": PIN, "binding": "governed_reference", "scope": "all_governed_tw"})
    assert events == ["market_built", "released"]
    assert resolved["candidate_pool_market"]["symbols"]  # the released memory was not the data


def test_a_short_history_symbol_is_not_selected(tmp_path):
    _market_store(tmp_path / "store", short=True)
    resolved = wiring.build_gate_dataset_resolver(_env(tmp_path / "store"), now=lambda: AS_OF)(
        {"dataset_id": PIN, "binding": "governed_reference", "scope": "all_governed_tw"})
    assert {r["instrument"] for r in resolved["records"]} == {"2330.TW", "2317.TW"}
    assert resolved["boundary_exclusions"]["9999.TW"].startswith("too_short_history")
    assert "9999.TW" not in resolved["candidate_pool_market"]["symbols"]


def test_card_gate_and_template_search_read_through_the_one_shared_loader(tmp_path):
    seen: list[dict[str, Any]] = []

    def loader(**kw: Any) -> dict[str, Any]:
        seen.append(kw)
        return {"dataset_id": CURRENT, "records": [{"instrument": "2330.TW", "date": "2026-12-09", "close": 1.0}],
                "market_boundary": {"end_day": "2026-12-09"}}

    with mock.patch.object(gmd, "load_settled_market_dataset", loader), \
         mock.patch("services.research.template_demand_search.market_from_dataset", lambda ds, **_: {"symbols": []}):
        wiring.build_gate_dataset_resolver({gmd.STORE_ROOT_ENV: str(tmp_path)}, now=lambda: AS_OF)(
            {"dataset_id": PIN, "scope": "all_governed_tw"})
    assert [k["as_of"] for k in seen] == [AS_OF]
    policy = gmd.settled_market_policy()
    assert (policy.min_history_days, policy.min_history_calendar_days) == (480, 730)
    import inspect
    from services.research import main as research_main

    assert "load_settled_market_dataset" in inspect.getsource(research_main._load_template_search_governed_dataset)


def test_the_recorded_snapshot_equals_the_one_read_and_the_approved_spec_is_unchanged(tmp_path):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    payload, entry = _card(tmp_path)
    before = json.dumps(entry, sort_keys=True)
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    result = probe.run(worker)

    assert result["errors"] == [] and result["card_evaluations"] == 1
    (task,) = authority.tasks.values()
    (run,) = authority.runs.values()
    assert task.dataset_version_id == run.dataset_version_id == CURRENT  # never the compile-time pin
    assert probe.protocol_datasets == [CURRENT]
    (request,) = probe.gate_requests
    assert request.metadata["dataset_version_id"] == CURRENT
    assert request.research_handoff["backtest_dataset"]["dataset_id"] == CURRENT
    assert run.metadata["dataset_provenance"] == {"evaluated_snapshot_id": CURRENT, "compiled_dataset_ref": PIN}
    assert PIN not in json.dumps({"task": task.dataset_version_id, "run": run.dataset_version_id,
                                  "gate_dataset": request.metadata["dataset_version_id"]})
    # the approved StrategySpec, its artifact and their checksums are untouched
    assert json.dumps(entry, sort_keys=True) == before
    assert queue.get_entry("tenant-a", payload["strategy_spec_id"])["checksum"] == payload["checksum"]
    assert request.metadata["strategy_artifact_checksum"] == __import__(
        "services.registry.strategy_artifact", fromlist=["x"]).strategy_artifact_checksum(
            entry["metadata"]["strategy_spec"]["metadata"]["strategy_artifact"])


def test_a_card_artifact_that_is_not_screened_ends_rejected_without_a_gate_run_or_trial(tmp_path):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    payload, entry = _card(tmp_path, screened=False)
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    result = probe.run(worker)
    stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
    assert stored["status"] == "rejected" and stored["rejection_reason"] == "card_artifact_not_screened"
    assert probe.gate_requests == [] and probe.family_total() == 0 and authority.runs == {}
    assert result["rejected_strategy_spec_ids"] == [payload["strategy_spec_id"]]


# --- 2. data failures cost nothing ----------------------------------------------------------------------------

def _assert_deferred_costs_nothing(queue, authority, probe, payload, reason_part):
    stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
    assert stored["status"] == "pending" and stored["attempt_count"] == 0
    assert reason_part in stored["deferred_reason"] and stored["deferral_count"] >= 1
    assert probe.gate_requests == [] and probe.family_total() == 0
    assert authority.tasks == {} and authority.runs == {}  # no task intent, no run


@pytest.mark.parametrize("failure, reason_part", [
    ("stale", "daily_bars_store_stale"),
    ("null_available_time", "bars_available_time_missing"),
    ("short_history", "market_boundary_empty"),
])
def test_unavailable_governed_data_is_named_on_the_entry_and_nothing_is_spent(tmp_path, failure, reason_part):
    root = tmp_path / "store"
    if failure == "stale":
        _market_store(root, last="2026-11-20")
    elif failure == "null_available_time":
        _market_store(root, null_day="2026-12-04")
    else:
        _market_store(root, count=100)
    authority = FakeAuthority()
    resolver = wiring.build_gate_dataset_resolver(_env(root), now=lambda: AS_OF)
    queue, worker = _worker(tmp_path, authority, resolver=resolver)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    result = probe.run(worker)
    _assert_deferred_costs_nothing(queue, authority, probe, payload, reason_part)
    assert result["errors"] == [] and result["deferred"][0]["reason"].startswith("evaluation_data_unavailable:")
    assert reason_part in result["deferred"][0]["reason"]


def test_a_resolver_that_returns_nothing_defers_and_the_next_tick_evaluates_when_data_returns(tmp_path):
    authority = FakeAuthority()
    state = {"data": False}
    queue, worker = _worker(tmp_path, authority, resolver=lambda b: _current_dataset(b) if state["data"] else None)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    probe.run(worker)
    _assert_deferred_costs_nothing(queue, authority, probe, payload, "no_records")
    state["data"] = True
    result = probe.run(worker)
    stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
    assert result["card_evaluations"] == 1 and stored["status"] == "rejected" and stored["attempt_count"] == 1
    assert "deferred_reason" not in stored  # cleared once it was evaluated


def _compiled_card_draft(registry_id: str) -> dict[str, Any]:
    """A gate_ready draft in the compiler's own shape, bound to a governed symbol list declared here."""
    from services.research.vectorbt.adapter.vectorbt_adapter import build_canonical_tw_strategy_artifact

    symbols = ["2330.TW", "2317.TW"]
    spec = _strategy_spec(strategy_id=f"strat-{registry_id}")
    source = build_canonical_tw_strategy_artifact(strategy_id=spec["strategy_id"], symbols=symbols)
    rule = {key: source[key] for key in ("strategy_logic", "parameters", "mutation_surface")}
    binding = {"dataset_id": PIN, "symbols": symbols, "source_dataset_refs": [f"daily_bars:{PIN}"]}
    spec["metadata"] = {
        "card_wiring": {"status": "gate_ready"},
        "factor_rule_v1": rule,
        "strategy_artifact": build_card_strategy_artifact(
            rule, strategy_id=spec["strategy_id"], dataset_binding=binding,
            source_ids=spec["provenance"]["source_refs"]),
        "backtest_dataset": {**binding, "binding": "governed_reference", "scope": "all_governed_tw"},
    }
    return {"registry_id": registry_id, "strategy_id": spec["strategy_id"], "artifact_type": "strategy_spec",
            "artifact_state": "draft", "checksum": "c", "version": "1",
            "metadata": {"tenant_id": "tenant-a", "strategy_spec": spec}}


def test_the_reason_reaches_the_controller_state_and_the_card_is_not_approved_while_data_is_unavailable(tmp_path):
    state = ControllerState(controller_id="c", controller_name="n", environment="t", tenant_id="tenant-a",
                            deployment={"git_sha": "x"})
    store = ControllerStateStore(tmp_path / "state.json")
    store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test", interval_seconds=10, max_ticks=1,
        state_path=tmp_path / "state.json", data_dir=tmp_path, seed_store_path=tmp_path / "none.jsonl",
        authority=FakeAuthority(), admission_store=ReplicationAdmissionStore(tmp_path))
    registrar = mock.Mock(proposer_id="proposer", gate_id="gate")
    registrar.owner_call.side_effect = AssertionError("Governance must not be proposed while data is unavailable")
    registrar._read_optional.side_effect = AssertionError("Governance must not be read while data is unavailable")
    config.card_registrar, config.card_matcher = registrar, lambda e, d: True
    config.demands_provider = lambda tenant: [{"tenant_id": tenant, "demand_id": "d1", "persona_id": "p1"}]

    def down(binding):
        raise gmd.GovernedMarketDatasetError("daily_bars_store_stale", "newest stored day is 40 days old")

    config.dataset_resolver = down
    config.memory_probe = lambda: (100 * MIB, 1024 * MIB)
    draft = _compiled_card_draft("reg-draft")
    with mock.patch("services.research.alpha_replication.replication_controller._list_card_admission_drafts",
                    return_value=[draft]):
        result = run_controller_tick(config=config, state=state, store=store, writer=None)
    (outcome,) = result["reconcile"]["card_admissions"]
    assert outcome["status"] == "deferred" and "daily_bars_store_stale" in outcome["reason"]
    assert ReplicationAdmissionStore(tmp_path).list_admissions() == []
    assert store.load().reconcile["card_admissions"][0]["status"] == "deferred"  # on the health file


def test_a_readiness_refusal_stops_admission_before_any_owner_call():
    registrar = mock.Mock(proposer_id="a", gate_id="b")
    registrar.owner_call.side_effect = AssertionError("no owner call")
    registrar._read_optional.side_effect = AssertionError("no owner call")
    owner = CardSpecAdmissionOwner(registrar=registrar, store=mock.Mock(get_admission=lambda *a: None),
                                   matcher=lambda e, d: True, readiness=lambda e, d: "evaluation_data_unavailable:x")
    out = owner.admit(_compiled_card_draft("r"), [{"tenant_id": "tenant-a", "demand_id": "d", "persona_id": "p"}])
    assert out == {"status": "deferred", "reason": "evaluation_data_unavailable:x", "registry_id": "r"}


# --- 3. a gate verdict is final ------------------------------------------------------------------------------------

def test_one_rejected_card_gives_one_evaluation_and_one_trial_over_three_ticks(tmp_path):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    results = [probe.run(worker) for _ in range(3)]

    assert [r["card_evaluations"] for r in results] == [1, 0, 0]
    assert all(r["errors"] == [] for r in results)
    assert len(probe.gate_requests) == 1 and probe.family_total() == 1 and len(authority.runs) == 1
    stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
    assert stored["status"] == "rejected" and stored["attempt_count"] == 1
    assert stored["gate_result"]["summary"] == "rejected: oos sharpe" and stored["rejection_reason"]
    (run,) = authority.runs.values()
    assert run.status == "failed" and run.metadata["terminal_verdict"] is True  # the run keeps the schema status
    assert queue.get_metrics()["rejected"] == 1 and queue.get_metrics()["dlq"] == 0
    assert queue.list_pending() == []


def test_a_rejected_entry_is_not_claimed_replayed_or_dead_lettered(tmp_path):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    Probe(tmp_path, {payload["strategy_spec_id"]: entry}).run(worker)
    assert queue.claim_next_pending("tenant-a") is None
    assert queue.replay_dlq("tenant-a", payload["strategy_spec_id"], replay_id="r1", replayed_by="op", reason="x") is False
    assert queue.enqueue(payload) is None  # the same approval is never re-queued


def test_only_process_failures_are_retried(tmp_path):
    authority = FakeAuthority()
    authority.fail_run_write = True  # the research owner is down: a transport failure, retried
    queue, worker = _worker(tmp_path, authority)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    result = probe.run(worker)
    stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
    assert len(result["errors"]) == 1 and stored["status"] == "pending" and stored["attempt_count"] == 1


def test_a_non_card_spec_rejection_is_final_too(tmp_path):
    authority = FakeAuthority()
    queue = AlphaReplicationQueue(tmp_path)
    worker = AlphaRevalidationWorker(queue, tmp_path, authority=authority, registry_url="http://registry.test")
    payload = _queue_payload()
    entry = _registry_entry(payload)
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    for _ in range(3):
        probe.run(worker)
    assert len(probe.gate_requests) == 1 and queue.list_all()[0]["status"] == "rejected"


# --- 4. bounded work per tick ------------------------------------------------------------------------------------------

def test_at_most_one_card_evaluation_per_tick_and_later_cards_wait_untouched(tmp_path):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    entries = {}
    for name in ("a", "b", "c"):
        payload, entry = _card(tmp_path, name)
        queue.enqueue(payload)
        entries[payload["strategy_spec_id"]] = entry
    plain = _queue_payload(strategy_spec_id="reg-plain-1.0.0", strategy_id="strat-plain")
    queue.enqueue(plain)
    entries[plain["strategy_spec_id"]] = _registry_entry(plain)
    probe = Probe(tmp_path, entries)

    first = probe.run(worker)
    assert first["card_evaluations"] == 1 and len(probe.gate_requests) == 2  # one card, plus the non-card spec
    waiting = [e for e in queue.list_all() if e["status"] == "pending"]
    assert len(waiting) == 2 and all(e["source_kind"] == "card" and e["attempt_count"] == 0 and "claim_token" not in e
                                     for e in waiting)
    probe.run(worker)
    probe.run(worker)
    assert [e["status"] for e in queue.list_all()] == ["rejected"] * 4
    assert len(probe.gate_requests) == 4


def test_no_new_admission_while_an_admitted_card_waits_and_at_most_one_per_tick(tmp_path):
    queue = AlphaReplicationQueue(tmp_path)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://registry.test", data_dir=tmp_path,
        state_path=tmp_path / "state.json", seed_store_path=tmp_path / "s.jsonl", authority=FakeAuthority(),
        admission_store=ReplicationAdmissionStore(tmp_path))
    config.card_registrar, config.card_matcher = mock.Mock(proposer_id="a", gate_id="b"), lambda e, d: True
    config.demands_provider = lambda tenant: []
    drafts = [{"registry_id": f"reg-{i}", "metadata": {"tenant_id": "tenant-a"}} for i in range(3)]
    admitted: list[str] = []

    class Owner:
        def __init__(self, **kw: Any) -> None:
            pass

        def admit(self, entry: dict[str, Any], demands: Any) -> dict[str, Any]:
            admitted.append(entry["registry_id"])
            return {"status": "admitted", "registry_id": entry["registry_id"], "newly_admitted": True}

    with mock.patch.object(admission_module, "CardSpecAdmissionOwner", Owner), \
         mock.patch("services.research.alpha_replication.replication_controller._list_card_admission_drafts",
                    return_value=drafts):
        out = _admit_card_specs(config, "tenant-a", queue)
        assert admitted == ["reg-0"] and len(out) == 1  # one approval, then the tick stops
        payload, _ = _card(tmp_path, "waiting")
        queue.enqueue(payload)
        out = _admit_card_specs(config, "tenant-a", queue)
        assert admitted == ["reg-0"] and out[0]["status"] == "waiting"  # nothing new while a card waits


def test_the_claim_lease_outlasts_the_slowest_evaluation_and_a_hung_one_turns_unhealthy(tmp_path):
    assert CARD_EVALUATION_LEASE_SECONDS > CARD_EVALUATION_MAX_SECONDS + 300
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    leases: list[float] = []
    real_evaluate = worker._evaluate

    def spying(*a: Any, **k: Any) -> Any:
        row = queue.get_entry("tenant-a", payload["strategy_spec_id"])
        from services.research.alpha_replication.queue import parse_utc

        # the lease length is the queue's own claimed_at -> lease_expires_at span: no real clock read
        leases.append((parse_utc(row["lease_expires_at"]) - parse_utc(row["claimed_at"])).total_seconds())
        return real_evaluate(*a, **k)

    worker._evaluate = spying
    Probe(tmp_path, {payload["strategy_spec_id"]: entry}).run(worker)
    assert leases and leases[0] > CARD_EVALUATION_MAX_SECONDS  # held through the evaluation incl. the screen control run

    # the controller keeps its state fresh while an evaluation runs, but only up to evaluation_max_seconds
    state = ControllerState(controller_id="c", controller_name="n", environment="t", tenant_id="t", deployment={})
    store = ControllerStateStore(tmp_path / "hb" / "state.json")
    store.save(state)
    config = ReplicationControllerConfig(
        database_url="postgresql://test", registry_url="http://r", data_dir=tmp_path,
        state_path=tmp_path / "hb" / "state.json", seed_store_path=tmp_path / "s", authority=FakeAuthority(),
        admission_store=ReplicationAdmissionStore(tmp_path))
    config.evaluation_heartbeat_seconds, config.evaluation_max_seconds = 0.05, 0.4
    before = store.path.stat().st_mtime_ns
    first_saved = threading.Event()
    heartbeat = None
    save = store.save

    def observe_save(current: ControllerState) -> None:
        nonlocal heartbeat
        save(current)
        if not first_saved.is_set():
            heartbeat = threading.current_thread()
            first_saved.set()

    with mock.patch.object(store, "save", observe_save), _evaluation_guard(config, state, store)():
        # A save started before the deadline can still be flushing when the test thread wakes.
        assert first_saved.wait(timeout=2), "no evaluation heartbeat was saved"
        assert store.path.stat().st_mtime_ns > before
        time.sleep(0.5)  # keep the evaluation open past its 0.4 s deadline
        stopped_at = store.path.stat().st_mtime_ns
        time.sleep(0.3)
        assert store.path.stat().st_mtime_ns == stopped_at  # the health file ages out
    assert heartbeat is not None and not heartbeat.is_alive()
    assert _controller_lease_seconds(config) == config.interval_seconds + 30  # no card path: unchanged
    config.card_registrar, config.evaluation_max_seconds = object(), CARD_EVALUATION_MAX_SECONDS
    assert _controller_lease_seconds(config) == config.interval_seconds + 30 + CARD_EVALUATION_MAX_SECONDS


@pytest.mark.parametrize("probe, expected", [
    (lambda: (700 * MIB, 1024 * MIB), "market_evaluation_over_memory:"),
    (lambda: (None, 1024 * MIB), "market_evaluation_over_memory:unreadable+"),
    (lambda: (100 * MIB, None), ":unreadable"),
])
def test_over_the_memory_limit_names_the_reason_and_spends_nothing(tmp_path, probe, expected):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority, probe=probe)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    pr = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    result = pr.run(worker)
    _assert_deferred_costs_nothing(queue, authority, pr, payload, expected)
    assert result["deferred"][0]["reason"].startswith("market_evaluation_over_memory")
    assert memory_refusal(lambda: (100 * MIB, 1024 * MIB)) is None
    assert MARKET_EVALUATION_LOCK.acquire(blocking=False)  # a deferred card released the lock
    MARKET_EVALUATION_LOCK.release()


def test_a_card_never_starts_while_the_weekly_template_evaluation_runs_a_batch(tmp_path):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    pr = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    with MARKET_EVALUATION_LOCK:  # the scheduler holds it for the whole batch
        result = pr.run(worker)
    _assert_deferred_costs_nothing(queue, authority, pr, payload, TEMPLATE_BATCH_RUNNING_REASON)
    assert result["deferred"][0]["reason"] == TEMPLATE_BATCH_RUNNING_REASON


def test_the_scheduled_template_batch_holds_the_same_lock_and_waits_for_a_card(tmp_path, monkeypatch):
    from services.research.alpha_replication import replication_controller as rc

    held_inside: list[bool] = []
    done = threading.Event()

    class Scheduler:
        def _run_batch(self, *args: Any) -> dict[str, str]:
            held_inside.append(MARKET_EVALUATION_LOCK.locked())
            done.set()
            return {"action": "batch_evaluated"}

        def run_forever(self, stop: Any, log: Any) -> None:
            pass  # the thread body is not under test: the batch wrapper is

    scheduler = Scheduler()
    monkeypatch.setattr("services.research.alpha_templates.schedule.build_production_scheduler",
                        lambda data_dir: scheduler)
    monkeypatch.delenv("ALPHA_TEMPLATE_EVAL_ENABLED", raising=False)
    config = mock.Mock(data_dir=tmp_path)
    assert rc.start_template_evaluation(config) is not None
    scheduler._run_batch({}, {}, {})
    assert held_inside == [True] and not MARKET_EVALUATION_LOCK.locked()
    done.clear()
    with MARKET_EVALUATION_LOCK:  # a card evaluation in progress: the batch waits for it
        thread = threading.Thread(target=scheduler._run_batch, args=({}, {}, {}))
        thread.start()
        time.sleep(0.2)
        assert not done.is_set()
    thread.join(2)
    assert done.is_set()
    monkeypatch.setenv("ALPHA_TEMPLATE_EVAL_ENABLED", "0")
    assert rc.start_template_evaluation(config) is None


# --- 5. storage ----------------------------------------------------------------------------------------------------

def test_only_a_passed_unregistered_evaluation_is_kept_and_the_file_is_capped(tmp_path):
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority)
    payload, entry = _card(tmp_path, "rej")
    queue.enqueue(payload)
    Probe(tmp_path, {payload["strategy_spec_id"]: entry}).run(worker)
    assert not (tmp_path / "card_backtest_evaluations.json").exists()  # a rejection keeps nothing

    ok_payload, ok_entry = _card(tmp_path, "ok")
    queue.enqueue(ok_payload)
    Probe(tmp_path, {ok_payload["strategy_spec_id"]: ok_entry}, passed=True).run(worker)
    rows = json.loads((tmp_path / "card_backtest_evaluations.json").read_text())
    assert len(rows) == 1
    (run_id,) = rows
    assert load_card_evaluation(tmp_path, run_id)["backtest_run_id"] == run_id

    discard_card_evaluation(tmp_path, run_id)  # registered
    assert load_card_evaluation(tmp_path, run_id) is None and card_run_registered(tmp_path, run_id)
    assert json.loads((tmp_path / "card_backtest_evaluations.json").read_text()) == {}

    with mock.patch.object(admission_module, "MAX_PENDING_CARD_EVALUATIONS", 3):
        for i in range(6):
            persist_card_evaluation(tmp_path, {"backtest_run_id": f"bt-{i}"})
    assert sorted(json.loads((tmp_path / "card_backtest_evaluations.json").read_text())) == ["bt-3", "bt-4", "bt-5"]


def test_a_registered_run_is_not_registered_again_and_its_evaluation_is_dropped(tmp_path):
    from services.research.alpha_replication import replication_controller as rc

    persist_card_evaluation(tmp_path, {"backtest_run_id": "bt-1"})
    config = mock.Mock(data_dir=tmp_path)
    config.demands_provider = lambda tenant: [{"demand_id": "d1"}]
    config.admission_store.get_admission.return_value = {"demand_ref": "d1"}
    entry = {"registry_id": "r1", "strategy_id": "s", "metadata": {"strategy_spec": {"metadata": {
        "card_wiring": {"status": "gate_ready"}}}}}
    run = {"run_id": "x", "status": "completed",
           "metadata": {"backtest_run_id": "bt-1", "replication_gate": {"admission_status": "admitted"}}}
    worker = mock.Mock(list_runs=lambda **k: [run])
    with mock.patch.object(admission_module, "register_card_pass", return_value={"status": "approved"}) as register:
        first = rc._register_card_passes(config, worker, "t", [entry])
        second = rc._register_card_passes(config, worker, "t", [entry])
    assert register.call_count == 1 and first[0]["status"] == "approved" and second == []
    assert load_card_evaluation(tmp_path, "bt-1") is None


def test_unattested_survivorship_defers_before_approval_and_spends_nothing(tmp_path):
    root = tmp_path / "store"
    _market_store(root)  # fixture store: no owner survivorship evidence, so the real check refuses it
    authority = FakeAuthority()
    resolver = wiring.build_gate_dataset_resolver(_env(root), now=lambda: AS_OF)
    with pytest.raises(gmd.GovernedMarketDatasetError) as raised:
        resolver({"dataset_id": "gmd-2026-01-02-deadbeefcafe", "binding": "governed_reference",
                  "scope": "all_governed_tw", "symbols": ["2330.TW"]})
    assert raised.value.code == "survivorship_unattested"
    # the admission readiness check names it, so Governance is never asked
    readiness = replication_controller.card_evaluation_readiness(
        SimpleNamespace(memory_probe=lambda: (100 * MIB, 1024 * MIB), dataset_resolver=resolver))
    reason = readiness({}, {})
    assert reason.startswith("evaluation_data_unavailable:GovernedMarketDatasetError") and "survivorship_unattested" in reason
    # at evaluation time the entry stays pending with 0 attempts and no family trial
    queue, worker = _worker(tmp_path, authority, resolver=resolver)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    result = probe.run(worker)
    _assert_deferred_costs_nothing(queue, authority, probe, payload, "survivorship_unattested")
    assert result["errors"] == []


def test_a_card_deferred_for_retained_memory_is_evaluated_once_the_process_image_is_replaced(tmp_path):
    """Queued small starvation (Dev, actual store): one evaluation leaves the process far above the 281 MiB start
    line, so the next card was deferred on every tick. Measured residency is modelled as the process RSS; the
    replacement the controller asks for between ticks resets it. The guard itself (probe, 90%, 640 MiB) is the
    real one and unchanged."""
    from services.research.alpha_replication.replication_controller import (
        MARKET_WORK_DONE,
        replace_process_image_for_card,
    )

    image = {"rss": 100 * MIB, "replaced": 0}
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority, probe=lambda: (image["rss"], 1024 * MIB))
    large, large_entry = _card(tmp_path, "large")
    small, small_entry = _card(tmp_path, "small")
    for payload in (large, small):
        queue.enqueue(payload)
    pr = Probe(tmp_path, {large["strategy_spec_id"]: large_entry, small["strategy_spec_id"]: small_entry})

    def exec_again(*_args: Any) -> None:
        image.update(rss=100 * MIB, replaced=image["replaced"] + 1)
        MARKET_WORK_DONE.clear()  # a new image carries no heap and no flag

    MARKET_WORK_DONE.clear()
    try:
        with mock.patch.object(replication_controller.os, "execv", exec_again):
            for _ in range(3):
                result = pr.run(worker)
                if result["card_evaluations"]:
                    image["rss"] = 700 * MIB  # what one real evaluation leaves resident
                replace_process_image_for_card(
                    {"reconcile": {"deferred": result["deferred"], "card_evaluations": result["card_evaluations"],
                                   "card_admissions": []}})
    finally:
        MARKET_WORK_DONE.clear()
    assert image["replaced"] == 1  # once, after the large card was evaluated and the small one was deferred
    for payload in (large, small):
        stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
        assert stored["status"] == "rejected" and stored["attempt_count"] == 1  # each evaluated exactly once
    assert len(pr.gate_requests) == 2 and queue.get_entry("tenant-a", small["strategy_spec_id"])["deferral_count"] == 1


def test_without_a_replacement_the_second_card_stays_deferred_on_the_unchanged_guard(tmp_path):
    image_rss = {"rss": 100 * MIB}
    authority = FakeAuthority()
    queue, worker = _worker(tmp_path, authority, probe=lambda: (image_rss["rss"], 1024 * MIB))
    large, large_entry = _card(tmp_path, "large")
    small, small_entry = _card(tmp_path, "small")
    for payload in (large, small):
        queue.enqueue(payload)
    pr = Probe(tmp_path, {large["strategy_spec_id"]: large_entry, small["strategy_spec_id"]: small_entry})
    deferred = []
    for _ in range(3):
        result = pr.run(worker)
        if result["card_evaluations"]:
            image_rss["rss"] = 700 * MIB
        deferred.append(len(result["deferred"]))
    assert deferred == [0, 1, 1] and len(pr.gate_requests) == 1
    # the line is the documented one: refused above 281.6 MiB, started at or below it
    from services.research.alpha_replication.revalidation_worker import memory_refusal

    assert memory_refusal(lambda: (282 * MIB, 1024 * MIB)) and memory_refusal(lambda: (281 * MIB, 1024 * MIB)) is None


class ReceiptsDown(FakeAuthority):
    """The research authority fails ``ensure_run`` (after the gate has run) for the first ``failures`` calls."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures

    def ensure_run(self, *args: Any, **kwargs: Any) -> Any:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("research authority unavailable")
        return super().ensure_run(*args, **kwargs)


def _two_cards(tmp_path, authority, probe):
    queue, worker = _worker(tmp_path, authority, probe=probe)
    large, large_entry = _card(tmp_path, "large")
    small, small_entry = _card(tmp_path, "small")
    for payload in (large, small):
        queue.enqueue(payload)
    pr = Probe(tmp_path, {large["strategy_spec_id"]: large_entry, small["strategy_spec_id"]: small_entry})
    return queue, worker, pr, large, small


def test_a_gate_whose_receipt_fails_still_counts_against_the_one_card_per_tick_bound(tmp_path):
    queue, worker, pr, _large, small = _two_cards(tmp_path, ReceiptsDown(99), lambda: (100 * MIB, 1024 * MIB))
    for tick in (1, 2):
        result = pr.run(worker)
        assert len(pr.gate_requests) == tick and result["card_evaluations"] == 1 and len(result["errors"]) == 1
    assert queue.get_entry("tenant-a", small["strategy_spec_id"])["attempt_count"] == 0


def test_memory_retained_by_a_gate_whose_receipt_failed_still_replaces_the_image(tmp_path):
    """The load and gate ran and left their heap; only the receipt failed. The small card must still get a new image,
    and the failed card keeps its ordinary bounded retry."""
    from services.research.alpha_replication.replication_controller import (
        MARKET_WORK_DONE,
        replace_process_image_for_card,
    )

    image = {"rss": 100 * MIB, "replaced": 0}
    queue, worker, pr, large, small = _two_cards(tmp_path, ReceiptsDown(1), lambda: (image["rss"], 1024 * MIB))

    def exec_again(*_args: Any) -> None:
        image.update(rss=100 * MIB, replaced=image["replaced"] + 1)
        MARKET_WORK_DONE.clear()

    MARKET_WORK_DONE.clear()
    try:
        with mock.patch.object(replication_controller.os, "execv", exec_again):
            for _ in range(5):
                gates = len(pr.gate_requests)
                result = pr.run(worker)
                if len(pr.gate_requests) > gates:
                    image["rss"] = 700 * MIB
                replace_process_image_for_card(
                    {"reconcile": {"deferred": result["deferred"], "card_evaluations": result["card_evaluations"]}})
    finally:
        MARKET_WORK_DONE.clear()
    # tick 1 large (receipt fails, counted), 2 large retry deferred -> new image, 3 large, 4 small deferred -> new image, 5 small
    assert image["replaced"] == 2 and len(pr.gate_requests) == 3
    for payload, attempts in ((large, 2), (small, 1)):
        stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
        assert stored["status"] == "rejected" and stored["attempt_count"] == attempts  # one retry, no DLQ


@pytest.fixture(autouse=True)
def _no_leaked_market_flags():
    from services.research.alpha_replication.revalidation_worker import (
        CARD_MARKET_READ,
        MARKET_READ_REFUSED,
        MARKET_READ_RETENTION_PENDING,
    )

    yield
    CARD_MARKET_READ.clear()
    MARKET_READ_REFUSED.clear()
    MARKET_READ_RETENTION_PENDING.clear()
    replication_controller.MARKET_WORK_DONE.clear()
    replication_controller.TEMPLATE_WAITING.clear()


# --- the real backtest protocol is reached only for an artifact bound to the card's own strategy -----------------


@pytest.mark.parametrize("bound", [True, False])
def test_a_screened_card_runs_the_backtest_protocol_only_for_its_own_strategy_artifact(tmp_path, bound):
    """The sealed replay fixtures used ``screen_artifact()`` unchanged: its own strategy_id is not the card's, so the
    worker reached the gate without ever running the protocol."""
    from services.registry.test_candidate_pool import screen_artifact

    payload, entry = _card(tmp_path)
    artifact = screen_artifact()
    if bound:
        artifact["strategy_id"] = payload["strategy_id"]
    spec = _card_spec(payload["strategy_id"])
    spec["metadata"]["strategy_artifact"] = artifact
    queue, worker = _worker(tmp_path, FakeAuthority())
    queue.enqueue(payload)
    probe = Probe(tmp_path, {payload["strategy_spec_id"]: _registry_entry(payload, spec)})
    assert probe.run(worker)["card_evaluations"] == 1
    assert len(probe.gate_requests) == 1
    assert probe.protocol_datasets == ([CURRENT] if bound else [])


@pytest.mark.parametrize("refused", [False, True])
def test_every_card_market_read_marks_the_image_for_the_templates(tmp_path, refused):
    from services.research.alpha_replication.revalidation_worker import CARD_MARKET_READ

    def resolver(binding):
        if refused:
            raise gmd.GovernedMarketDatasetError("survivorship_unattested", "after the load")
        return _current_dataset(binding)

    queue, worker = _worker(tmp_path, FakeAuthority(), resolver=resolver)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    Probe(tmp_path, {payload["strategy_spec_id"]: entry}).run(worker)
    assert CARD_MARKET_READ.is_set()
    CARD_MARKET_READ.clear()
    replication_controller.card_evaluation_readiness(
        SimpleNamespace(memory_probe=lambda: (100 * MIB, 1024 * MIB), dataset_resolver=resolver))({}, {})
    assert CARD_MARKET_READ.is_set()


# --- a refusal that comes after the full load (CARD read retained, nothing spent) ------------------------------


def _late_refusal_image(tmp_path, monkeypatch):
    """The real gate resolver over a stored market; ``attested`` turns the owner's survivorship check, which runs
    after the load and projection, on and off. Every read, refused or not, leaves 700 MiB until the image is replaced."""
    from services.research.alpha_replication.revalidation_worker import MARKET_READ_REFUSED

    root = tmp_path / "store"
    _market_store(root)
    state = {"attested": False, "rss": 100 * MIB, "replaced": 0, "clock": 0.0, "reads": 0}
    monkeypatch.setattr("services.registry.candidate_pool.market_survivorship_attested",
                        lambda market: state["attested"])
    real = wiring.build_gate_dataset_resolver(_env(root), now=lambda: AS_OF)

    def resolver(binding):
        state["reads"] += 1
        try:
            return real(binding)
        finally:
            state["rss"] = 700 * MIB

    marker = replication_controller._REPLACED_FOR_REFUSED_READ_ENV
    monkeypatch.setenv(marker, "")  # registers the variable for restore
    monkeypatch.delenv(marker)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: state["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)
    events = (replication_controller.MARKET_WORK_DONE, MARKET_READ_REFUSED)
    for event in events:
        event.clear()

    def exec_again(*_args: Any) -> None:
        state.update(rss=100 * MIB, replaced=state["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", state["clock"])
        for event in events:
            event.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)
    return state, resolver, lambda: (state["rss"], 1024 * MIB)


def _replace_after(result: dict[str, Any], admissions: tuple[str, ...] = ()) -> None:
    replication_controller.replace_process_image_for_card({"reconcile": {
        "deferred": result.get("deferred", []), "card_evaluations": result.get("card_evaluations", 0),
        "card_admissions": [{"status": "deferred", "reason": r} for r in admissions]}})


def test_unattested_late_refusal_of_a_queued_card_recovers_to_evaluation(tmp_path, monkeypatch):
    state, resolver, probe_memory = _late_refusal_image(tmp_path, monkeypatch)
    queue, worker = _worker(tmp_path, FakeAuthority(), resolver=resolver, probe=probe_memory)
    large, large_entry = _card(tmp_path, "large")
    small, small_entry = _card(tmp_path, "small")
    for payload in (large, small):
        queue.enqueue(payload)
    pr = Probe(tmp_path, {large["strategy_spec_id"]: large_entry, small["strategy_spec_id"]: small_entry})
    first = pr.run(worker)
    assert "survivorship_unattested" in first["deferred"][0]["reason"] and first["card_evaluations"] == 0
    assert pr.family_total() == 0 and not pr.gate_requests
    assert all(queue.get_entry("tenant-a", p["strategy_spec_id"])["attempt_count"] == 0 for p in (large, small))
    _replace_after(first)
    state["attested"] = True  # the owner evidence is back
    for _ in range(4):
        state["clock"] += 60
        _replace_after(pr.run(worker))
    assert state["replaced"] == 2  # for the refused read, then for the finished first evaluation
    assert len(pr.gate_requests) == 2
    for payload in (large, small):
        stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
        assert stored["status"] == "rejected" and stored["attempt_count"] == 1


def test_unattested_late_refusal_at_admission_readiness_recovers_to_evaluation(tmp_path, monkeypatch):
    state, resolver, probe_memory = _late_refusal_image(tmp_path, monkeypatch)
    readiness = replication_controller.card_evaluation_readiness(
        SimpleNamespace(memory_probe=probe_memory, dataset_resolver=resolver))
    reason = readiness({}, {})
    assert "survivorship_unattested" in reason
    _replace_after({}, (reason,))
    assert state["replaced"] == 0  # a data refusal is not a memory deferral
    state["attested"] = True
    reason = readiness({}, {})
    assert reason.startswith("market_evaluation_over_memory:")
    _replace_after({}, (reason,))
    assert state["replaced"] == 1 and readiness({}, {}) is None
    queue, worker = _worker(tmp_path, FakeAuthority(), resolver=resolver, probe=probe_memory)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    pr = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    for _ in range(2):
        _replace_after(pr.run(worker))
    assert state["replaced"] == 2 and len(pr.gate_requests) == 1
    assert queue.get_entry("tenant-a", payload["strategy_spec_id"])["attempt_count"] == 1


def test_unattested_persistent_late_refusal_replaces_at_a_bounded_rate_and_spends_nothing(tmp_path, monkeypatch):
    state, resolver, probe_memory = _late_refusal_image(tmp_path, monkeypatch)
    queue, worker = _worker(tmp_path, FakeAuthority(), resolver=resolver, probe=probe_memory)
    payload, entry = _card(tmp_path)
    queue.enqueue(payload)
    pr = Probe(tmp_path, {payload["strategy_spec_id"]: entry})
    for _ in range(40):  # one hour of 90 s ticks
        _replace_after(pr.run(worker))
        state["clock"] += 90
    window = replication_controller.REFUSED_READ_REPLACE_SECONDS
    assert 2 <= state["replaced"] <= 1 + 3600 // window and state["reads"] <= state["replaced"] + 1
    assert not pr.gate_requests and pr.family_total() == 0
    stored = queue.get_entry("tenant-a", payload["strategy_spec_id"])
    assert stored["status"] == "pending" and stored["attempt_count"] == 0


@pytest.mark.parametrize("mode", ["template_lock_100mib", "over_memory_700mib"])
def test_card_deferral_protects_non_card_market_dataset_spec_and_preserves_lightweight_plain_progress(
        tmp_path, monkeypatch, mode):
    """After a card defers, the loop continues to plain specs, but any plain spec carrying a governed
    ``backtest_dataset`` reference must still pass through ``_begin_card_evaluation`` (lock + memory guard)
    before ``_lift_card_inputs`` can resolve the dataset, while genuinely lightweight plain specs proceed."""
    root = tmp_path / "store"
    loader_calls = 0

    def sentinel_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal loader_calls
        loader_calls += 1
        raise AssertionError("unexpected load_settled_market_dataset call")

    monkeypatch.setattr(gmd, "load_settled_market_dataset", sentinel_load)
    resolver = wiring.build_gate_dataset_resolver(_env(root), now=lambda: AS_OF)

    card_payload, card_entry = _card(tmp_path, "card")
    plain_market_spec = _strategy_spec(strategy_id="strat-plain-market")
    plain_market_spec["data_dependencies"] = [{"ref": PIN, "kind": "dataset"}]
    plain_market_spec["metadata"] = {
        "backtest_dataset": {"dataset_id": PIN, "binding": "governed_reference", "scope": "all_governed_tw"},
    }
    plain_market_payload = _queue_payload(
        strategy_spec_id="reg-plain-market-1.0.0", strategy_id="strat-plain-market")
    plain_market_entry = _registry_entry(plain_market_payload, plain_market_spec)

    plain_light_spec = _strategy_spec(strategy_id="strat-plain-light")
    plain_light_payload = _queue_payload(
        strategy_spec_id="reg-plain-light-1.0.0", strategy_id="strat-plain-light")
    plain_light_entry = _registry_entry(plain_light_payload, plain_light_spec)

    entries = {
        card_payload["strategy_spec_id"]: card_entry,
        plain_market_payload["strategy_spec_id"]: plain_market_entry,
        plain_light_payload["strategy_spec_id"]: plain_light_entry,
    }
    authority = FakeAuthority()
    probe_mem = (lambda: (100 * MIB, 1024 * MIB)) if mode == "template_lock_100mib" else (lambda: (700 * MIB, 1024 * MIB))
    queue, worker = _worker(tmp_path, authority, resolver=resolver, probe=probe_mem)
    for e in (card_entry, plain_market_entry, plain_light_entry):
        queue.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))

    pr = Probe(tmp_path, entries)
    if mode == "template_lock_100mib":
        with MARKET_EVALUATION_LOCK:
            result = pr.run(worker)
        expected_prefix = TEMPLATE_BATCH_RUNNING_REASON
    else:
        result = pr.run(worker)
        expected_prefix = "market_evaluation_over_memory:"

    assert loader_calls == 0
    assert result["card_evaluations"] == 0 and result["market_evaluations"] == 0
    assert [(d["strategy_spec_id"], d["reason"].startswith(expected_prefix)) for d in result["deferred"]] == [
        (card_payload["strategy_spec_id"], True),
        (plain_market_payload["strategy_spec_id"], True),
    ]
    for spec_id in (card_payload["strategy_spec_id"], plain_market_payload["strategy_spec_id"]):
        stored = queue.get_entry("tenant-a", spec_id)
        assert stored["status"] == "pending" and stored["attempt_count"] == 0 and stored["deferral_count"] == 1
    assert [r.metadata["strategy_spec_id"] for r in pr.gate_requests] == [plain_light_payload["strategy_spec_id"]]
    light_stored = queue.get_entry("tenant-a", plain_light_payload["strategy_spec_id"])
    assert light_stored["status"] == "rejected" and light_stored["attempt_count"] == 1
    assert {t.strategy_spec_id for t in authority.tasks.values()} == {plain_light_payload["strategy_spec_id"]}
    assert {r.strategy_spec_id for r in authority.runs.values()} == {plain_light_payload["strategy_spec_id"]}
    assert not MARKET_EVALUATION_LOCK.locked()


def test_non_card_market_dataset_retention_accounts_for_memory_and_recovers_via_replacement(tmp_path, monkeypatch):
    """A plain spec resolving a governed dataset must account for retention (``CARD_MARKET_READ``,
    ``market_evaluations``, ``MARKET_WORK_DONE``, and ``MARKET_READ_REFUSED`` on late refusal) and trigger
    image replacement so subsequent market-scoped specs do not stay starved."""
    root = tmp_path / "store"
    _market_store(root)
    state = {"attested": True, "rss": 100 * MIB, "replaced": 0, "clock": 0.0, "loads": 0}
    monkeypatch.setattr("services.registry.candidate_pool.market_survivorship_attested", lambda market: state["attested"])
    real_load = gmd.load_settled_market_dataset

    def counting_load(*args: Any, **kwargs: Any) -> Any:
        state["loads"] += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(gmd, "load_settled_market_dataset", counting_load)
    real_resolver = wiring.build_gate_dataset_resolver(_env(root), now=lambda: AS_OF)

    def resolver(binding: Any) -> Any:
        try:
            return real_resolver(binding)
        finally:
            state["rss"] = 700 * MIB

    marker = replication_controller._REPLACED_FOR_REFUSED_READ_ENV
    monkeypatch.setenv(marker, "")
    monkeypatch.delenv(marker)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: state["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        state.update(rss=100 * MIB, replaced=state["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", state["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        revalidation_worker.MARKET_READ_REFUSED.clear()
        revalidation_worker.CARD_MARKET_READ.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)

    def make_plain_market(name: str):
        spec = _strategy_spec(strategy_id=f"strat-{name}")
        spec["data_dependencies"] = [{"ref": PIN, "kind": "dataset"}]
        spec["metadata"] = {
            "backtest_dataset": {"dataset_id": PIN, "binding": "governed_reference", "scope": "all_governed_tw"},
        }
        payload = _queue_payload(strategy_spec_id=f"reg-{name}-1.0.0", strategy_id=f"strat-{name}")
        return payload, _registry_entry(payload, spec)

    p1, e1 = make_plain_market("pm1")
    p2, e2 = make_plain_market("pm2")
    queue, worker = _worker(tmp_path, FakeAuthority(), resolver=resolver, probe=lambda: (state["rss"], 1024 * MIB))
    for entry in (e1, e2):
        queue.enqueue(replication_controller._queue_payload_from_registry_entry(entry, tenant_id="tenant-a"))
    pr = Probe(tmp_path, {p1["strategy_spec_id"]: e1, p2["strategy_spec_id"]: e2})

    # Part A: tick 1 evaluates pm1 (100 MiB -> 700 MiB) and bounds pm2 in the same tick; replacement resets RSS for pm2.
    t1 = pr.run(worker)
    assert t1["card_evaluations"] == 0 and t1["market_evaluations"] == 1
    assert state["loads"] == 1
    assert revalidation_worker.CARD_MARKET_READ.is_set()
    assert t1["deferred"] == [{"tenant_id": "tenant-a", "strategy_spec_id": p2["strategy_spec_id"],
                               "reason": "market_evaluation_tick_limit_reached"}]
    # Replacement condition is armed by market_evaluations via card_blocked_by_retained_memory once a memory deferral happens.
    assert not replication_controller.card_blocked_by_retained_memory(
        {"reconcile": {"deferred": [], "card_evaluations": 0, "market_evaluations": t1["market_evaluations"]}})
    assert replication_controller.MARKET_WORK_DONE.is_set()

    t2 = pr.run(worker)
    assert t2["deferred"][0]["reason"].startswith("market_evaluation_over_memory:")
    replication_controller.replace_process_image_for_card(
        {"reconcile": {"deferred": t2["deferred"], "card_evaluations": t2["card_evaluations"],
                       "market_evaluations": t2["market_evaluations"], "card_admissions": []}})
    assert state["replaced"] == 1

    t3 = pr.run(worker)
    assert t3["market_evaluations"] == 1 and state["loads"] == 2
    assert queue.get_entry("tenant-a", p2["strategy_spec_id"])["status"] == "rejected"

    # Part B: late refusal (survivorship_unattested) on a plain market spec marks retention and recovers after exec.
    exec_again()
    state["attested"] = False
    p3, e3 = make_plain_market("pm3")
    pr.entries[p3["strategy_spec_id"]] = e3
    queue.enqueue(replication_controller._queue_payload_from_registry_entry(e3, tenant_id="tenant-a"))
    t4 = pr.run(worker)
    assert "survivorship_unattested" in t4["deferred"][0]["reason"]
    assert t4["market_evaluations"] == 0 and queue.get_entry("tenant-a", p3["strategy_spec_id"])["attempt_count"] == 0
    assert revalidation_worker.CARD_MARKET_READ.is_set() and revalidation_worker.MARKET_READ_REFUSED.is_set()
    state["attested"] = True
    state["clock"] += 60
    t5 = pr.run(worker)
    assert t5["deferred"][0]["reason"].startswith("market_evaluation_over_memory:")
    replication_controller.replace_process_image_for_card(
        {"reconcile": {"deferred": t5["deferred"], "card_evaluations": t5["card_evaluations"],
                       "market_evaluations": t5["market_evaluations"], "card_admissions": []}})
    assert state["replaced"] == 3
    t6 = pr.run(worker)
    assert t6["market_evaluations"] == 1 and queue.get_entry("tenant-a", p3["strategy_spec_id"])["status"] == "rejected"


def _inline_protocol_entry(spec_id: str, strategy_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    from services.research.alpha_replication.test_revalidation_worker import _attach_real_inputs

    spec = _strategy_spec(strategy_id=strategy_id)
    spec["market_scope"] = {
        "symbols": ["2330", "2317"],
        "asset_classes": ["equity"],
        "frequency": "1d",
        "venues": ["TWSE"],
    }
    _attach_real_inputs(spec, symbols=["2330", "2317"])
    spec["metadata"] = {
        "strategy_artifact": spec.pop("strategy_artifact"),
        "backtest_dataset": spec.pop("backtest_dataset"),
    }
    payload = _queue_payload(strategy_spec_id=spec_id, strategy_id=strategy_id)
    entry = _registry_entry(payload, spec)
    return payload, entry


@pytest.mark.parametrize("mode", ["template_lock_100mib", "over_memory_700mib"])
def test_inline_protocol_specs_are_protected_by_lock_memory_guard_and_keep_lightweight_progress(tmp_path, mode):
    """Non-card specs carrying inline ``metadata.backtest_dataset.records`` and ``metadata.strategy_artifact``
    must pass through ``_begin_card_evaluation`` (lock + memory guard) before running the backtest protocol,
    while genuinely lightweight plain specs queued behind them still make progress."""
    card_payload, card_entry = _card(tmp_path, "card")
    inline_payload, inline_entry = _inline_protocol_entry("reg-inline-1.0.0", "strat-inline")
    plain_spec = _strategy_spec(strategy_id="strat-plain-light")
    plain_payload = _queue_payload(strategy_spec_id="reg-plain-light-1.0.0", strategy_id="strat-plain-light")
    plain_entry = _registry_entry(plain_payload, plain_spec)

    entries = {
        card_payload["strategy_spec_id"]: card_entry,
        inline_payload["strategy_spec_id"]: inline_entry,
        plain_payload["strategy_spec_id"]: plain_entry,
    }
    authority = FakeAuthority()
    probe_mem = (lambda: (100 * MIB, 1024 * MIB)) if mode == "template_lock_100mib" else (lambda: (700 * MIB, 1024 * MIB))
    queue, worker = _worker(tmp_path, authority, resolver=None, probe=probe_mem)
    for e in (card_entry, inline_entry, plain_entry):
        queue.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))

    pr = Probe(tmp_path, entries)
    if mode == "template_lock_100mib":
        with MARKET_EVALUATION_LOCK:
            result = pr.run(worker)
        expected_prefix = TEMPLATE_BATCH_RUNNING_REASON
    else:
        result = pr.run(worker)
        expected_prefix = "market_evaluation_over_memory:"

    assert pr.protocol_datasets == []
    assert result["card_evaluations"] == 0 and result["market_evaluations"] == 0
    assert [(d["strategy_spec_id"], d["reason"].startswith(expected_prefix)) for d in result["deferred"]] == [
        (card_payload["strategy_spec_id"], True),
        (inline_payload["strategy_spec_id"], True),
    ]
    for spec_id in (card_payload["strategy_spec_id"], inline_payload["strategy_spec_id"]):
        stored = queue.get_entry("tenant-a", spec_id)
        assert stored["status"] == "pending" and stored["attempt_count"] == 0 and stored["deferral_count"] == 1
    assert [r.metadata["strategy_spec_id"] for r in pr.gate_requests] == [plain_payload["strategy_spec_id"]]
    light_stored = queue.get_entry("tenant-a", plain_payload["strategy_spec_id"])
    assert light_stored["status"] == "rejected" and light_stored["attempt_count"] == 1
    assert not revalidation_worker.CARD_MARKET_READ.is_set()
    assert not MARKET_EVALUATION_LOCK.locked()


def test_inline_protocol_specs_respect_per_tick_limit_and_retention_replacement(tmp_path, monkeypatch):
    """Inline protocol-capable specs share the per-tick market-work limit and retention accounting
    (``CARD_MARKET_READ``, ``market_evaluations``, ``MARKET_WORK_DONE``, and image replacement) without
    breaking the unchanged 90%/640 MiB memory guard."""
    # Part 1: 3 inline protocol specs + 1 lightweight plain spec -> 1 protocol call in tick 1, lightweight evaluated.
    dir1 = tmp_path / "part1"
    dir1.mkdir()
    inline_pairs = [
        _inline_protocol_entry(f"reg-inline-{i}-1.0.0", f"strat-inline-{i}")
        for i in range(1, 4)
    ]
    plain_spec = _strategy_spec(strategy_id="strat-plain-light")
    plain_payload = _queue_payload(strategy_spec_id="reg-plain-light-1.0.0", strategy_id="strat-plain-light")
    plain_entry = _registry_entry(plain_payload, plain_spec)

    entries1 = {p["strategy_spec_id"]: e for p, e in inline_pairs}
    entries1[plain_payload["strategy_spec_id"]] = plain_entry
    queue1, worker1 = _worker(dir1, FakeAuthority(), resolver=None, probe=lambda: (100 * MIB, 1024 * MIB))
    for _, e in [*inline_pairs, (plain_payload, plain_entry)]:
        queue1.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))

    pr1 = Probe(dir1, entries1)
    t1 = pr1.run(worker1)
    assert len(pr1.protocol_datasets) == 1
    assert t1["market_evaluations"] == 1 and t1["card_evaluations"] == 0
    assert revalidation_worker.CARD_MARKET_READ.is_set()
    assert [d["strategy_spec_id"] for d in t1["deferred"]] == [
        inline_pairs[1][0]["strategy_spec_id"],
        inline_pairs[2][0]["strategy_spec_id"],
    ]
    assert all(d["reason"] == "market_evaluation_tick_limit_reached" for d in t1["deferred"])
    for p, _ in inline_pairs[1:]:
        assert queue1.get_entry("tenant-a", p["strategy_spec_id"])["attempt_count"] == 0
    assert queue1.get_entry("tenant-a", plain_payload["strategy_spec_id"])["status"] == "rejected"

    # Part 2: inline protocol spec (100->700 MiB) followed by a current card -> card defers, exec replaces image, card runs.
    revalidation_worker.CARD_MARKET_READ.clear()
    revalidation_worker.MARKET_READ_REFUSED.clear()
    replication_controller.MARKET_WORK_DONE.clear()
    dir2 = tmp_path / "part2"
    dir2.mkdir()
    state = {"rss": 100 * MIB, "replaced": 0, "clock": 0.0}
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: state["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        state.update(rss=100 * MIB, replaced=state["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", state["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        revalidation_worker.MARKET_READ_REFUSED.clear()
        revalidation_worker.CARD_MARKET_READ.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)

    inline_p, inline_e = _inline_protocol_entry("reg-inline-first-1.0.0", "strat-inline-first")
    card_p, card_e = _card(dir2, "after-inline")
    queue2, worker2 = _worker(dir2, FakeAuthority(), probe=lambda: (state["rss"], 1024 * MIB))
    for e in (inline_e, card_e):
        queue2.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))

    class RetentionProbe(Probe):
        def run(self, worker: AlphaRevalidationWorker, tenant: str = "tenant-a") -> dict[str, Any]:
            def protocol(**kw: Any) -> dict[str, Any]:
                self.protocol_datasets.append(kw["dataset"]["dataset_id"])
                state["rss"] = 700 * MIB
                return {"backtest_run_id": kw["run_id"], "status": "completed", "in_sample": {}, "out_of_sample": {}}

            def evaluate(gate: Any, request: Any) -> FakeGateResponse:
                self.gate_requests.append(request)
                for _ in range(self.trials):
                    gate._trial_counter_store.increment("card-family")
                return FakeGateResponse(passed=self.passed, summary="rejected: oos sharpe")

            with mock.patch.object(worker, "_fetch_strategy_spec_entry",
                                   side_effect=lambda spec_id: self.entries[spec_id]), \
                 mock.patch("services.research.vectorbt.adapter.vectorbt_adapter.run_replication_backtest_protocol", protocol), \
                 mock.patch("services.research.replication.gate.ReplicationGate.evaluate_candidate", evaluate):
                return worker.run_once(tenant_id=tenant)

    pr2 = RetentionProbe(dir2, {inline_p["strategy_spec_id"]: inline_e, card_p["strategy_spec_id"]: card_e})
    r1 = pr2.run(worker2)
    assert r1["market_evaluations"] == 1 and r1["card_evaluations"] == 0
    assert revalidation_worker.CARD_MARKET_READ.is_set()
    assert replication_controller.card_blocked_by_retained_memory(
        {"reconcile": {"deferred": [{"reason": "market_evaluation_over_memory:test"}],
                       "card_evaluations": r1["card_evaluations"],
                       "market_evaluations": r1["market_evaluations"]}})
    assert replication_controller.MARKET_WORK_DONE.is_set()

    r2 = pr2.run(worker2)
    assert r2["deferred"][0]["strategy_spec_id"] == card_p["strategy_spec_id"]
    assert r2["deferred"][0]["reason"].startswith("market_evaluation_over_memory:")
    replication_controller.replace_process_image_for_card(
        {"reconcile": {"deferred": r2["deferred"], "card_evaluations": r2["card_evaluations"],
                       "market_evaluations": r2["market_evaluations"], "card_admissions": []}})
    assert state["replaced"] == 1

    r3 = pr2.run(worker2)
    assert r3["card_evaluations"] == 1 and r3["market_evaluations"] == 1
    assert queue2.get_entry("tenant-a", card_p["strategy_spec_id"])["status"] == "rejected"
    assert queue2.get_entry("tenant-a", card_p["strategy_spec_id"])["attempt_count"] == 1
    assert memory_refusal(lambda: (282 * MIB, 1024 * MIB)) is not None
    assert memory_refusal(lambda: (281 * MIB, 1024 * MIB)) is None


def _stale_pin_non_card_entry(spec_id: str, strategy_id: str, pin_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    spec = _strategy_spec(strategy_id=strategy_id)
    spec["data_dependencies"] = [{"ref": pin_id, "kind": "dataset"}]
    spec["metadata"] = {"backtest_dataset": {"dataset_id": pin_id}}
    payload = _queue_payload(strategy_spec_id=spec_id, strategy_id=strategy_id)
    return payload, _registry_entry(payload, spec)


def test_stale_pinned_non_card_reads_are_bounded_per_tick_without_spending_trials(tmp_path, monkeypatch):
    """4 non-card specs with stale pinned ``metadata.backtest_dataset`` (causing ``snapshot_not_reproducible``)
    must perform at most 1 boundary read in a tick without spending attempts/trials, while a lightweight plain
    spec behind them still progresses."""
    root = tmp_path / "store"
    _market_store(root)
    boundary_calls = 0
    real_boundary = gmd.build_market_boundary

    def counting_boundary(*args: Any, **kwargs: Any) -> Any:
        nonlocal boundary_calls
        boundary_calls += 1
        return real_boundary(*args, **kwargs)

    monkeypatch.setattr(gmd, "build_market_boundary", counting_boundary)
    resolver = wiring.build_gate_dataset_resolver(_env(root), now=lambda: AS_OF)

    stale_pairs = [
        _stale_pin_non_card_entry(
            f"reg-stale-{i}-1.0.0", f"strat-stale-{i}", f"gmd-2026-12-09-00000000000{i}",
        )
        for i in range(1, 5)
    ]
    plain_spec = _strategy_spec(strategy_id="strat-plain-light")
    plain_payload = _queue_payload(strategy_spec_id="reg-plain-light-1.0.0", strategy_id="strat-plain-light")
    plain_entry = _registry_entry(plain_payload, plain_spec)

    entries = {p["strategy_spec_id"]: e for p, e in stale_pairs}
    entries[plain_payload["strategy_spec_id"]] = plain_entry
    queue, worker = _worker(tmp_path, FakeAuthority(), resolver=resolver, probe=lambda: (100 * MIB, 1024 * MIB))
    for _, e in [*stale_pairs, (plain_payload, plain_entry)]:
        queue.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))

    pr = Probe(tmp_path, entries)
    result = pr.run(worker)

    assert boundary_calls == 1
    assert result["market_evaluations"] == 0 and result["card_evaluations"] == 0
    assert len(result["deferred"]) == 4
    assert "snapshot_not_reproducible" in result["deferred"][0]["reason"]
    assert result["deferred"][0]["strategy_spec_id"] == stale_pairs[0][0]["strategy_spec_id"]
    for idx, d in enumerate(result["deferred"][1:], start=1):
        assert d["strategy_spec_id"] == stale_pairs[idx][0]["strategy_spec_id"]
        assert d["reason"] == "market_evaluation_tick_limit_reached"
    for p, _ in stale_pairs:
        stored = queue.get_entry("tenant-a", p["strategy_spec_id"])
        assert stored["status"] == "pending" and stored["attempt_count"] == 0
    assert [r.metadata["strategy_spec_id"] for r in pr.gate_requests] == [plain_payload["strategy_spec_id"]]
    assert pr.family_total() == 1
    assert queue.get_entry("tenant-a", plain_payload["strategy_spec_id"])["status"] == "rejected"
    assert queue.get_entry("tenant-a", plain_payload["strategy_spec_id"])["attempt_count"] == 1


def test_entry_specific_data_refusal_does_not_starve_valid_card_queued_behind_it(tmp_path, monkeypatch):
    """An entry-specific ``evaluation_data_unavailable:`` refusal ahead of a valid whole-market card must not
    monopolize the single per-tick market-work slot across ticks or ping-pong with another stale entry."""
    root = tmp_path / "store"
    _market_store(root)
    boundary_calls = 0
    real_boundary = gmd.build_market_boundary

    def counting_boundary(*args: Any, **kwargs: Any) -> Any:
        nonlocal boundary_calls
        boundary_calls += 1
        return real_boundary(*args, **kwargs)

    monkeypatch.setattr(gmd, "build_market_boundary", counting_boundary)
    resolver = wiring.build_gate_dataset_resolver(_env(root), now=lambda: AS_OF)

    # Case 1: 1 stale-pinned non-card before 1 current whole-market card over 3 ticks.
    dir1 = tmp_path / "case1"
    dir1.mkdir()
    stale1_p, stale1_e = _stale_pin_non_card_entry(
        "reg-stale-one-1.0.0", "strat-stale-one", "gmd-2026-12-09-000000000001")
    card1_p, card1_e = _card(dir1, "current-one")
    queue1, worker1 = _worker(dir1, FakeAuthority(), resolver=resolver, probe=lambda: (100 * MIB, 1024 * MIB))
    for e in (stale1_e, card1_e):
        queue1.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))
    pr1 = Probe(dir1, {stale1_p["strategy_spec_id"]: stale1_e, card1_p["strategy_spec_id"]: card1_e})

    boundary_calls = 0
    t1 = pr1.run(worker1)
    assert boundary_calls == 1 and t1["card_evaluations"] == 0 and t1["market_evaluations"] == 0
    assert "snapshot_not_reproducible" in queue1.get_entry("tenant-a", stale1_p["strategy_spec_id"])["deferred_reason"]
    card_row = queue1.get_entry("tenant-a", card1_p["strategy_spec_id"])
    assert card_row["claim_generation"] == 0 and card_row["attempt_count"] == 0

    boundary_calls = 0
    t2 = pr1.run(worker1)
    assert boundary_calls == 1 and t2["card_evaluations"] == 1 and t2["market_evaluations"] == 1
    card_row = queue1.get_entry("tenant-a", card1_p["strategy_spec_id"])
    assert card_row["status"] == "rejected" and card_row["attempt_count"] == 1 and card_row["claim_generation"] == 1
    # Stale entry was not re-claimed on tick 2, so its original data refusal reason stays intact.
    assert "snapshot_not_reproducible" in queue1.get_entry("tenant-a", stale1_p["strategy_spec_id"])["deferred_reason"]

    boundary_calls = 0
    t3 = pr1.run(worker1)
    assert boundary_calls == 1 and t3["card_evaluations"] == 0 and t3["market_evaluations"] == 0
    stale_row = queue1.get_entry("tenant-a", stale1_p["strategy_spec_id"])
    assert stale_row["status"] == "pending" and stale_row["attempt_count"] == 0 and stale_row["deferral_count"] == 2
    assert pr1.family_total() == 1

    # Case 2: 2 stale-pinned non-card specs before 1 current whole-market card over 3 ticks (no ping-pong starvation).
    dir2 = tmp_path / "case2"
    dir2.mkdir()
    s1_p, s1_e = _stale_pin_non_card_entry("reg-s1-1.0.0", "strat-s1", "gmd-2026-12-09-000000000001")
    s2_p, s2_e = _stale_pin_non_card_entry("reg-s2-1.0.0", "strat-s2", "gmd-2026-12-09-000000000002")
    card2_p, card2_e = _card(dir2, "current-two")
    queue2, worker2 = _worker(dir2, FakeAuthority(), resolver=resolver, probe=lambda: (100 * MIB, 1024 * MIB))
    for e in (s1_e, s2_e, card2_e):
        queue2.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))
    pr2 = Probe(dir2, {
        s1_p["strategy_spec_id"]: s1_e,
        s2_p["strategy_spec_id"]: s2_e,
        card2_p["strategy_spec_id"]: card2_e,
    })

    for tick in range(1, 4):
        boundary_calls = 0
        pr2.run(worker2)
        assert boundary_calls <= 1, f"tick {tick} exceeded boundary read cap"

    card2_row = queue2.get_entry("tenant-a", card2_p["strategy_spec_id"])
    assert card2_row["status"] == "rejected" and card2_row["attempt_count"] == 1 and card2_row["claim_generation"] == 1
    for p in (s1_p, s2_p):
        row = queue2.get_entry("tenant-a", p["strategy_spec_id"])
        assert row["status"] == "pending" and row["attempt_count"] == 0


def test_failed_tick_after_terminal_card_keeps_market_work_done_and_recovers_small_card(tmp_path, monkeypatch):
    """A tick that finishes one card evaluation and then fails before returning (e.g. ``os.replace`` on
    ``alpha_revalidation_metrics.json``) must keep ``MARKET_WORK_DONE`` so the next memory-deferred card triggers
    image replacement and both cards evaluate exactly once without triggering refusal throttling."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "controller_state.json"
    store = ControllerStateStore(state_path)
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        tenant_id="tenant-a", environment="dev", deployment={"git_sha": "test"},
    )
    store.save(state)
    queue = AlphaReplicationQueue(data_dir)
    large_p, large_e = _card(tmp_path, "large")
    small_p, small_e = _card(tmp_path, "small")
    for payload in (large_p, small_p):
        queue.enqueue(payload)
    entries = {large_p["strategy_spec_id"]: large_e, small_p["strategy_spec_id"]: small_e}

    sim = {"rss": 100 * MIB, "replaced": 0, "replace_fail_armed": True, "clock": 0.0}
    protocol_calls: list[str] = []
    gate_calls: list[str] = []
    marker = replication_controller._REPLACED_FOR_REFUSED_READ_ENV
    monkeypatch.setenv(marker, "")
    monkeypatch.delenv(marker)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: sim["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        sim.update(rss=100 * MIB, replaced=sim["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", sim["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        revalidation_worker.MARKET_READ_REFUSED.clear()
        revalidation_worker.CARD_MARKET_READ.clear()

    real_replace = os.replace

    def flaky_metrics_replace(src: Any, dst: Any) -> None:
        if sim["replace_fail_armed"] and str(dst).endswith("alpha_revalidation_metrics.json"):
            sim["replace_fail_armed"] = False
            raise OSError("simulated metrics replace failure")
        real_replace(src, dst)

    def protocol(**kw: Any) -> dict[str, Any]:
        protocol_calls.append(kw["strategy_artifact"]["strategy_id"])
        sim["rss"] = 700 * MIB
        return {"backtest_run_id": kw["run_id"], "status": "completed", "in_sample": {}, "out_of_sample": {}}

    def evaluate(gate: Any, request: Any) -> FakeGateResponse:
        gate_calls.append(request.metadata["strategy_spec_id"])
        gate._trial_counter_store.increment("card-family")
        return FakeGateResponse(passed=False, summary="rejected: oos sharpe")

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)
    monkeypatch.setattr(os, "replace", flaky_metrics_replace)
    monkeypatch.setattr(AlphaRevalidationWorker, "_fetch_strategy_spec_entry",
                        lambda _self, spec_id: entries[spec_id])
    monkeypatch.setattr("services.research.vectorbt.adapter.vectorbt_adapter.run_replication_backtest_protocol",
                        protocol)
    monkeypatch.setattr("services.research.replication.gate.ReplicationGate.evaluate_candidate", evaluate)

    config = ReplicationControllerConfig(
        database_url="", registry_url="http://registry.test", interval_seconds=0, max_ticks=0,
        data_dir=data_dir, state_path=state_path, seed_store_path=tmp_path / "seeds.jsonl",
        authority=FakeAuthority(), admission_store=ReplicationAdmissionStore(data_dir),
        dataset_resolver=_current_dataset,
    )
    config.memory_probe = lambda: (sim["rss"], 1024 * MIB)

    # Tick 1: large card reaches terminal rejected, then os.replace on metrics fails before run_once returns.
    with pytest.raises(OSError, match="simulated metrics replace failure"):
        run_controller_tick(config=config, state=state, store=store, writer=None)
    assert queue.get_entry("tenant-a", large_p["strategy_spec_id"])["status"] == "rejected"
    assert queue.get_entry("tenant-a", large_p["strategy_spec_id"])["attempt_count"] == 1
    assert queue.get_entry("tenant-a", small_p["strategy_spec_id"])["status"] == "pending"
    assert queue.get_entry("tenant-a", small_p["strategy_spec_id"])["attempt_count"] == 0
    assert revalidation_worker.CARD_MARKET_READ.is_set()
    assert replication_controller.MARKET_WORK_DONE.is_set()
    assert not revalidation_worker.MARKET_READ_REFUSED.is_set()
    replication_controller.replace_process_image_for_card({})
    assert sim["replaced"] == 0

    # Tick 2: small card is deferred at 734003200+671088640:1073741824, attempt 0; exec replaces the image.
    tick2 = run_controller_tick(config=config, state=state, store=store, writer=None)
    assert tick2["reconcile"]["deferred"] == [{
        "tenant_id": "tenant-a",
        "strategy_spec_id": small_p["strategy_spec_id"],
        "reason": f"market_evaluation_over_memory:{700 * MIB}+{640 * MIB}:{1024 * MIB}",
    }]
    assert queue.get_entry("tenant-a", small_p["strategy_spec_id"])["attempt_count"] == 0
    replication_controller.replace_process_image_for_card(tick2)
    assert sim["replaced"] == 1
    assert marker not in os.environ

    # Tick 3: fresh image evaluates the small card cleanly.
    tick3 = run_controller_tick(config=config, state=state, store=store, writer=None)
    assert tick3["reconcile"]["card_evaluations"] == 1
    assert queue.get_entry("tenant-a", small_p["strategy_spec_id"])["status"] == "rejected"
    assert queue.get_entry("tenant-a", small_p["strategy_spec_id"])["attempt_count"] == 1
    assert protocol_calls == [large_p["strategy_id"], small_p["strategy_id"]]
    assert gate_calls == [large_p["strategy_spec_id"], small_p["strategy_spec_id"]]
    assert memory_refusal(lambda: (282 * MIB, 1024 * MIB)) is not None
    assert memory_refusal(lambda: (281 * MIB, 1024 * MIB)) is None


def test_failed_tick_after_late_refusal_preserves_refusal_throttling(tmp_path, monkeypatch):
    """A late dataset refusal followed by a metrics persistence failure marks ``MARKET_READ_REFUSED`` (not
    ``MARKET_WORK_DONE``), so replacement stays bounded by the 900 s refused-read spacing."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    state_path = tmp_path / "controller_state.json"
    store = ControllerStateStore(state_path)
    state = ControllerState(
        controller_id="c", controller_name="alpha-replication-controller",
        tenant_id="tenant-a", environment="dev", deployment={"git_sha": "test"},
    )
    store.save(state)
    queue = AlphaReplicationQueue(data_dir)
    card_p, card_e = _card(tmp_path, "refused")
    queue.enqueue(card_p)

    sim = {"rss": 100 * MIB, "replaced": 0, "fail_next_replace": True, "clock": 0.0}
    marker = replication_controller._REPLACED_FOR_REFUSED_READ_ENV
    monkeypatch.setenv(marker, "")
    monkeypatch.delenv(marker)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: sim["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        sim.update(rss=100 * MIB, replaced=sim["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", sim["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        revalidation_worker.MARKET_READ_REFUSED.clear()
        revalidation_worker.CARD_MARKET_READ.clear()

    real_replace = os.replace

    def flaky_replace(src: Any, dst: Any) -> None:
        if sim["fail_next_replace"] and str(dst).endswith("alpha_revalidation_metrics.json"):
            sim["fail_next_replace"] = False
            raise OSError("metrics replace failed on refused tick")
        real_replace(src, dst)

    def late_refusal_resolver(binding: dict[str, Any]) -> dict[str, Any]:
        sim["rss"] = 700 * MIB
        raise gmd.GovernedMarketDatasetError("survivorship_unattested", "after the load")

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)
    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(AlphaRevalidationWorker, "_fetch_strategy_spec_entry",
                        lambda _self, _spec_id: card_e)

    config = ReplicationControllerConfig(
        database_url="", registry_url="http://registry.test", interval_seconds=0, max_ticks=0,
        data_dir=data_dir, state_path=state_path, seed_store_path=tmp_path / "seeds.jsonl",
        authority=FakeAuthority(), admission_store=ReplicationAdmissionStore(data_dir),
        dataset_resolver=late_refusal_resolver,
    )
    config.memory_probe = lambda: (sim["rss"], 1024 * MIB)

    with pytest.raises(OSError, match="metrics replace failed on refused tick"):
        run_controller_tick(config=config, state=state, store=store, writer=None)
    assert not replication_controller.MARKET_WORK_DONE.is_set()
    assert revalidation_worker.MARKET_READ_REFUSED.is_set()

    # Next tick defers on retained memory and gets 1 immediate replacement, setting the refused-read marker.
    tick2 = run_controller_tick(config=config, state=state, store=store, writer=None)
    assert tick2["reconcile"]["deferred"][0]["reason"].startswith("market_evaluation_over_memory:")
    replication_controller.replace_process_image_for_card(tick2)
    assert sim["replaced"] == 1 and os.environ.get(marker) == "1"

    # A second late refusal within 900 s does NOT trigger a second replacement right away.
    sim["clock"] += 60.0
    tick3 = run_controller_tick(config=config, state=state, store=store, writer=None)
    assert "survivorship_unattested" in tick3["reconcile"]["deferred"][0]["reason"]
    tick4 = run_controller_tick(config=config, state=state, store=store, writer=None)
    assert tick4["reconcile"]["deferred"][0]["reason"].startswith("market_evaluation_over_memory:")
    replication_controller.replace_process_image_for_card(tick4)
    assert sim["replaced"] == 1
    assert queue.get_entry("tenant-a", card_p["strategy_spec_id"])["attempt_count"] == 0


def test_timed_out_survivorship_read_delayed_retention_recovers_small_card_with_throttle_and_control(
        tmp_path, monkeypatch):
    """A timed-out survivorship daemon in ``_process_entry`` can retain heap only after the market lock is
    released. While alive, subsequent cards defer with ``survivorship_read_in_flight`` (0 loader calls, 0 execv);
    once exited at 350 MiB, the unchanged guard refuses, ``MARKET_READ_REFUSED`` is promoted, and throttled
    replacement recovers the queued small card (retaining 900s refusal throttling and 100 MiB no-exec control)."""
    from services.research import template_demand_search as tds
    from services.research.alpha_replication.revalidation_worker import (
        MARKET_READ_RETENTION_PENDING,
        SURVIVORSHIP_READ_IN_FLIGHT_REASON,
        survivorship_read_in_flight,
    )

    assert tds.SURVIVORSHIP_READ_TIMEOUT_SECONDS == 90.0
    sim: dict[str, Any] = {"rss": 100 * MIB, "delayed_rss": 350 * MIB, "replaced": 0, "clock": 0.0, "loads": 0}
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def stub_settled_dataset(**_kwargs: Any) -> dict[str, Any]:
        sim["loads"] += 1
        return {
            "dataset_id": CURRENT,
            "records": [{
                "date": "2026-12-09",
                "instrument": "2330.TW",
                "close": 100.0,
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "volume": 1000.0,
                "available_time": "2026-12-09T06:00:00Z",
            }],
        }

    def blocked_attest(_root: Any, sessions: list[str], **_kwargs: Any) -> dict[str, Any]:
        entered.set()
        release.wait(5)
        try:
            return {
                "schema_version": "survivorship_attestation.v1",
                "store": "daily_bars",
                "evidence_digest": "digest-1",
                "includes_delisted": True,
                "includes_suspended": True,
                "window": {"first": sessions[0], "last": sessions[-1], "sessions": len(sessions)},
                "delisted": {"attested": True, "reasons": [], "gaps": []},
                "suspended": {"attested": True, "reasons": [], "gaps": []},
            }
        finally:
            finished.set()

    real_market_from_dataset = tds.market_from_dataset

    def short_timeout_market_from_dataset(dataset: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["timeout_seconds"] = 0.1
        return real_market_from_dataset(dataset, **kwargs)

    monkeypatch.setattr(gmd, "load_settled_market_dataset", stub_settled_dataset)
    monkeypatch.setattr(tds, "attest_daily_bars_window", blocked_attest)
    monkeypatch.setattr(tds, "_corporate_action_halts",
                        lambda *a, **k: {"schema_version": "corporate_action_halts.v1", "status": "known", "windows": []})
    monkeypatch.setattr(tds, "market_from_dataset", short_timeout_market_from_dataset)
    from services.registry.candidate_pool import missing_survivorship_attestations

    monkeypatch.setattr("services.registry.candidate_pool.market_survivorship_attested",
                        lambda market: not missing_survivorship_attestations(market))

    marker = replication_controller._REPLACED_FOR_REFUSED_READ_ENV
    monkeypatch.setenv(marker, "")
    monkeypatch.delenv(marker)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: sim["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        sim.update(rss=100 * MIB, replaced=sim["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", sim["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        revalidation_worker.MARKET_READ_REFUSED.clear()
        MARKET_READ_RETENTION_PENDING.clear()
        revalidation_worker.CARD_MARKET_READ.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)

    real_resolver = wiring.build_gate_dataset_resolver(_env(tmp_path / "store"), now=lambda: AS_OF)
    use_healthy = {"enabled": False}

    def switched_resolver(binding: dict[str, Any]) -> dict[str, Any]:
        if use_healthy["enabled"]:
            return _current_dataset(binding)
        return real_resolver(binding)

    def wait_daemon_exit() -> None:
        assert finished.wait(5)
        for _ in range(200):
            if not survivorship_read_in_flight():
                break
            time.sleep(0.01)
        else:
            pytest.fail("survivorship read slot remained held")

    try:
        # Part A: delayed 350 MiB retention + in-flight exclusion + 900s refusal throttling.
        dir_a = tmp_path / "part_a"
        dir_a.mkdir()
        slow_p, slow_e = _card(dir_a, "slow")
        small_p, small_e = _card(dir_a, "small")
        plain_spec = _strategy_spec(strategy_id="strat-plain-light")
        plain_p = _queue_payload(strategy_spec_id="reg-plain-light-1.0.0", strategy_id="strat-plain-light")
        plain_e = _registry_entry(plain_p, plain_spec)
        queue_a, worker_a = _worker(dir_a, FakeAuthority(), resolver=switched_resolver,
                                    probe=lambda: (sim["rss"], 1024 * MIB))
        for e in (slow_e, small_e, plain_e):
            queue_a.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))
        pr_a = Probe(dir_a, {
            slow_p["strategy_spec_id"]: slow_e,
            small_p["strategy_spec_id"]: small_e,
            plain_p["strategy_spec_id"]: plain_e,
        })

        # Tick 1: slow times out at 0.1s; lightweight plain progresses; cards stay attempt 0.
        t1 = pr_a.run(worker_a)
        assert entered.is_set() and survivorship_read_in_flight()
        assert MARKET_READ_RETENTION_PENDING.is_set()
        assert not revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        assert "survivorship_read_timeout" in t1["deferred"][0]["reason"]
        assert t1["card_evaluations"] == 0 and t1["market_evaluations"] == 0
        assert sim["loads"] == 1
        assert queue_a.get_entry("tenant-a", plain_p["strategy_spec_id"])["status"] == "rejected"
        assert [r.metadata["strategy_spec_id"] for r in pr_a.gate_requests] == [plain_p["strategy_spec_id"]]
        for p in (slow_p, small_p):
            row = queue_a.get_entry("tenant-a", p["strategy_spec_id"])
            assert row["status"] == "pending" and row["attempt_count"] == 0
        _replace_after(t1)
        assert sim["replaced"] == 0

        # Tick 1b while daemon is still alive: excluded immediately with survivorship_read_in_flight, 0 loader calls.
        t1b = pr_a.run(worker_a)
        assert sim["loads"] == 1
        assert all(d["reason"] == SURVIVORSHIP_READ_IN_FLIGHT_REASON for d in t1b["deferred"])
        assert len(pr_a.gate_requests) == 1
        _replace_after(t1b)
        assert sim["replaced"] == 0

        # Simulate daemon retaining 350 MiB ONLY AFTER tick returned, then exit & switch resolver.
        sim["rss"] = sim["delayed_rss"]
        release.set()
        wait_daemon_exit()
        use_healthy["enabled"] = True

        # Tick 2: small & slow defer at 367001600+671088640:1073741824, MARKET_READ_REFUSED promoted, 0 gate on cards.
        t2 = pr_a.run(worker_a)
        assert all(d["reason"] == f"market_evaluation_over_memory:{350 * MIB}+{640 * MIB}:{1024 * MIB}"
                   for d in t2["deferred"])
        assert revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        assert len(pr_a.gate_requests) == 1
        _replace_after(t2)
        assert sim["replaced"] == 1 and os.environ.get(marker) == "1"

        # Tick 3 in fresh image: evaluates small card (rank 0 ahead of data-deferred slow card) cleanly.
        t3 = pr_a.run(worker_a)
        assert t3["card_evaluations"] == 1
        assert queue_a.get_entry("tenant-a", small_p["strategy_spec_id"])["status"] == "rejected"
        assert queue_a.get_entry("tenant-a", small_p["strategy_spec_id"])["attempt_count"] == 1
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["attempt_count"] == 0

        # Complete recovery for slow too while verifying 900s refusal throttling on a 2nd timeout.
        entered.clear()
        release.clear()
        finished.clear()
        use_healthy["enabled"] = False
        revalidation_worker.CARD_MARKET_READ.clear()
        replication_controller.MARKET_WORK_DONE.clear()
        sim["clock"] += 60.0

        t4 = pr_a.run(worker_a)
        assert "survivorship_read_timeout" in t4["deferred"][0]["reason"]
        sim["rss"] = 350 * MIB
        release.set()
        wait_daemon_exit()
        use_healthy["enabled"] = True

        t5 = pr_a.run(worker_a)
        assert t5["deferred"][0]["reason"] == f"market_evaluation_over_memory:{350 * MIB}+{640 * MIB}:{1024 * MIB}"
        assert revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        _replace_after(t5)
        assert sim["replaced"] == 1  # throttled within 900s window

        sim["clock"] += replication_controller.REFUSED_READ_REPLACE_SECONDS
        _replace_after(t5)
        assert sim["replaced"] == 2  # allowed after 900s window

        t6 = pr_a.run(worker_a)
        assert t6["card_evaluations"] == 1
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["status"] == "rejected"
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["attempt_count"] == 1
        assert memory_refusal(lambda: (282 * MIB, 1024 * MIB)) is not None
        assert memory_refusal(lambda: (281 * MIB, 1024 * MIB)) is None

        # Part B: Control at 100 MiB (daemon finishes without raising RSS -> evaluates immediately with 0 execv).
        exec_again()
        os.environ.pop(marker, None)
        sim["replaced"] = 0
        sim["rss"] = 100 * MIB
        entered.clear()
        release.clear()
        finished.clear()
        use_healthy["enabled"] = False

        dir_b = tmp_path / "part_b"
        dir_b.mkdir()
        ctrl_slow_p, ctrl_slow_e = _card(dir_b, "ctrl-slow")
        ctrl_small_p, ctrl_small_e = _card(dir_b, "ctrl-small")
        queue_b, worker_b = _worker(dir_b, FakeAuthority(), resolver=switched_resolver,
                                    probe=lambda: (sim["rss"], 1024 * MIB))
        for e in (ctrl_slow_e, ctrl_small_e):
            queue_b.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))
        pr_b = Probe(dir_b, {
            ctrl_slow_p["strategy_spec_id"]: ctrl_slow_e,
            ctrl_small_p["strategy_spec_id"]: ctrl_small_e,
        })

        cb1 = pr_b.run(worker_b)
        assert "survivorship_read_timeout" in cb1["deferred"][0]["reason"]
        assert MARKET_READ_RETENTION_PENDING.is_set()
        release.set()
        wait_daemon_exit()
        use_healthy["enabled"] = True

        cb2 = pr_b.run(worker_b)
        assert cb2["card_evaluations"] == 1 and sim["replaced"] == 0
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert queue_b.get_entry("tenant-a", ctrl_small_p["strategy_spec_id"])["status"] == "rejected"
        assert queue_b.get_entry("tenant-a", ctrl_small_p["strategy_spec_id"])["attempt_count"] == 1
    finally:
        release.set()
        if entered.is_set():
            finished.wait(5)
            for _ in range(200):
                if not survivorship_read_in_flight():
                    break
                time.sleep(0.01)


def test_timed_out_corporate_action_read_bounds_overlap_and_recovers_delayed_retention(tmp_path, monkeypatch):
    """A timed-out ``discovery-corporate-action-read`` daemon leaves ``_SURVIVORSHIP_READ_SLOT`` free.
    Without tracking it, subsequent ticks spawn 1/2/3/... parallel corporate-action reads and full market
    loads on both failed attestation and valid attestation. Bounding it through ``check_market_memory_or_in_flight``
    keeps live readers and loads at 1, preserves ``corporate_action_halts.status == 'unknown'``, recovers delayed
    350 MiB retention with 900s refusal throttling, and evaluates 100 MiB controls directly."""
    from services.research import template_demand_search as tds
    from services.research.alpha_replication.revalidation_worker import (
        CORPORATE_ACTION_READ_IN_FLIGHT_REASON,
        MARKET_READ_RETENTION_PENDING,
        corporate_action_read_in_flight,
        survivorship_read_in_flight,
    )

    assert tds.CORPORATE_ACTION_READ_TIMEOUT_SECONDS == 10.0
    sim: dict[str, Any] = {
        "rss": 100 * MIB,
        "delayed_rss": 350 * MIB,
        "replaced": 0,
        "clock": 0.0,
        "loads": 0,
        "ca_calls": 0,
        "attested": False,
        "block_ca": True,
    }
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    observed_halts: list[dict[str, Any]] = []

    def stub_settled_dataset(**_kwargs: Any) -> dict[str, Any]:
        sim["loads"] += 1
        return {
            "dataset_id": CURRENT,
            "records": [{
                "date": "2026-12-09",
                "instrument": "2330.TW",
                "close": 100.0,
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "volume": 1000.0,
                "available_time": "2026-12-09T06:00:00Z",
            }],
        }

    def fast_attest(_root: Any, sessions: list[str], **_kwargs: Any) -> dict[str, Any]:
        attested = bool(sim["attested"])
        return {
            "schema_version": "survivorship_attestation.v1",
            "store": "daily_bars",
            "evidence_digest": "digest-ca-1",
            "includes_delisted": attested,
            "includes_suspended": attested,
            "window": {"first": sessions[0], "last": sessions[-1], "sessions": len(sessions)},
            "delisted": {"attested": attested, "reasons": [] if attested else ["unattested"], "gaps": []},
            "suspended": {"attested": attested, "reasons": [] if attested else ["unattested"], "gaps": []},
        }

    def blocked_or_fast_ca(_root: Any, _symbols: Any, _start: str, _end: str, **_kwargs: Any) -> dict[str, Any]:
        sim["ca_calls"] += 1
        if not sim["block_ca"]:
            return {"actions": [], "halt_windows": []}
        entered.set()
        try:
            release.wait(5)
            return {"actions": [], "halt_windows": []}
        finally:
            finished.set()

    real_market_from_dataset = tds.market_from_dataset

    def tracked_market_from_dataset(dataset: Any, **kwargs: Any) -> dict[str, Any]:
        market = real_market_from_dataset(dataset, **kwargs)
        observed_halts.append(dict(market["corporate_action_halts"]))
        return market

    monkeypatch.setattr(gmd, "load_settled_market_dataset", stub_settled_dataset)
    monkeypatch.setattr(tds, "attest_daily_bars_window", fast_attest)
    monkeypatch.setattr(tds._corporate_action_halts, "__defaults__", (0.05,))
    monkeypatch.setattr(tds, "market_from_dataset", tracked_market_from_dataset)
    monkeypatch.setattr("services.source_ingestion.corporate_action_reader.read_corporate_actions",
                        blocked_or_fast_ca)
    from services.registry.candidate_pool import missing_survivorship_attestations

    monkeypatch.setattr("services.registry.candidate_pool.market_survivorship_attested",
                        lambda market: not missing_survivorship_attestations(market))

    marker = replication_controller._REPLACED_FOR_REFUSED_READ_ENV
    monkeypatch.setenv(marker, "")
    monkeypatch.delenv(marker)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: sim["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        sim.update(rss=100 * MIB, replaced=sim["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", sim["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        revalidation_worker.MARKET_READ_REFUSED.clear()
        MARKET_READ_RETENTION_PENDING.clear()
        revalidation_worker.CARD_MARKET_READ.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)

    real_resolver = wiring.build_gate_dataset_resolver(_env(tmp_path / "store"), now=lambda: AS_OF)
    use_healthy = {"enabled": False}

    def switched_resolver(binding: dict[str, Any]) -> dict[str, Any]:
        if use_healthy["enabled"]:
            return _current_dataset(binding)
        return real_resolver(binding)

    def live_ca_threads() -> int:
        return sum(1 for t in threading.enumerate() if t.is_alive() and t.name == "discovery-corporate-action-read")

    def wait_ca_daemon_exit() -> None:
        assert finished.wait(5)
        for _ in range(200):
            if not corporate_action_read_in_flight():
                break
            time.sleep(0.01)
        else:
            pytest.fail("corporate-action reader thread remained alive")

    try:
        # Part A: failed attestation + 1 pending card + 1 plain spec -> no 1/2/3 growth, then 350 MiB retention
        # recovery with 900s refusal throttle.
        dir_a = tmp_path / "part_a"
        dir_a.mkdir()
        slow_p, slow_e = _card(dir_a, "slow-ca")
        plain_spec = _strategy_spec(strategy_id="strat-plain-ca")
        plain_p = _queue_payload(strategy_spec_id="reg-plain-ca-1.0.0", strategy_id="strat-plain-ca")
        plain_e = _registry_entry(plain_p, plain_spec)
        queue_a, worker_a = _worker(dir_a, FakeAuthority(), resolver=switched_resolver,
                                    probe=lambda: (sim["rss"], 1024 * MIB))
        for e in (slow_e, plain_e):
            queue_a.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))
        pr_a = Probe(dir_a, {
            slow_p["strategy_spec_id"]: slow_e,
            plain_p["strategy_spec_id"]: plain_e,
        })

        t1 = pr_a.run(worker_a)
        assert entered.is_set() and corporate_action_read_in_flight() and not survivorship_read_in_flight()
        assert live_ca_threads() == 1 and sim["loads"] == 1 and sim["ca_calls"] == 1
        assert MARKET_READ_RETENTION_PENDING.is_set()
        assert not revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        assert "survivorship_unattested" in t1["deferred"][0]["reason"]
        assert queue_a.get_entry("tenant-a", plain_p["strategy_spec_id"])["status"] == "rejected"
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["attempt_count"] == 0
        _replace_after(t1)
        assert sim["replaced"] == 0

        for _ in (2, 3):
            tn = pr_a.run(worker_a)
            assert [d["reason"] for d in tn["deferred"]] == [CORPORATE_ACTION_READ_IN_FLIGHT_REASON]
            assert live_ca_threads() == 1 and sim["loads"] == 1 and sim["ca_calls"] == 1
            assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["attempt_count"] == 0
            _replace_after(tn)
            assert sim["replaced"] == 0

        sim["rss"] = sim["delayed_rss"]
        release.set()
        wait_ca_daemon_exit()
        use_healthy["enabled"] = True

        t4 = pr_a.run(worker_a)
        assert [d["reason"] for d in t4["deferred"]] == [
            f"market_evaluation_over_memory:{350 * MIB}+{640 * MIB}:{1024 * MIB}"
        ]
        assert revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        _replace_after(t4)
        assert sim["replaced"] == 1 and os.environ.get(marker) == "1"

        t5 = pr_a.run(worker_a)
        assert t5["card_evaluations"] == 1
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["status"] == "rejected"
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["attempt_count"] == 1

        # Second delayed CA timeout within 900s preserves refusal throttling.
        retry_p, retry_e = _card(dir_a, "slow-ca-2")
        queue_a.enqueue(replication_controller._queue_payload_from_registry_entry(retry_e, tenant_id="tenant-a"))
        pr_a.entries[retry_p["strategy_spec_id"]] = retry_e
        entered.clear()
        release.clear()
        finished.clear()
        use_healthy["enabled"] = False
        revalidation_worker.CARD_MARKET_READ.clear()
        replication_controller.MARKET_WORK_DONE.clear()
        sim["clock"] += 60.0

        t6 = pr_a.run(worker_a)
        assert "survivorship_unattested" in t6["deferred"][0]["reason"]
        sim["rss"] = 350 * MIB
        release.set()
        wait_ca_daemon_exit()
        use_healthy["enabled"] = True

        t7 = pr_a.run(worker_a)
        assert t7["deferred"][0]["reason"] == f"market_evaluation_over_memory:{350 * MIB}+{640 * MIB}:{1024 * MIB}"
        _replace_after(t7)
        assert sim["replaced"] == 1
        sim["clock"] += replication_controller.REFUSED_READ_REPLACE_SECONDS
        _replace_after(t7)
        assert sim["replaced"] == 2
        t8 = pr_a.run(worker_a)
        assert t8["card_evaluations"] == 1
        assert queue_a.get_entry("tenant-a", retry_p["strategy_spec_id"])["attempt_count"] == 1
        assert memory_refusal(lambda: (282 * MIB, 1024 * MIB)) is not None
        assert memory_refusal(lambda: (281 * MIB, 1024 * MIB)) is None

        # Part B: valid attestation + 3 cards -> tick 1 evaluates card 1 with unknown corporate_action_halts,
        # ticks 2-3 bound live CA readers and loads to 1, release lets cards 2 & 3 evaluate cleanly.
        exec_again()
        os.environ.pop(marker, None)
        sim.update(rss=100 * MIB, replaced=0, loads=0, ca_calls=0, attested=True, block_ca=True)
        entered.clear()
        release.clear()
        finished.clear()
        use_healthy["enabled"] = False
        observed_halts.clear()

        dir_b = tmp_path / "part_b"
        dir_b.mkdir()
        cards_b = [_card(dir_b, f"valid-{i}") for i in (1, 2, 3)]
        queue_b, worker_b = _worker(dir_b, FakeAuthority(), resolver=switched_resolver,
                                    probe=lambda: (sim["rss"], 1024 * MIB))
        for _p, e in cards_b:
            queue_b.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))
        pr_b = Probe(dir_b, {p["strategy_spec_id"]: e for p, e in cards_b})

        b1 = pr_b.run(worker_b)
        assert b1["card_evaluations"] == 1
        assert len(pr_b.protocol_datasets) == 1
        assert entered.is_set() and corporate_action_read_in_flight()
        assert live_ca_threads() == 1 and sim["loads"] == 1 and sim["ca_calls"] == 1
        assert observed_halts == [{
            "schema_version": "corporate_action_halts.v1",
            "status": "unknown",
            "windows": [],
            "reason": "corporate_action_read_timeout",
        }]

        for _ in (2, 3):
            bn = pr_b.run(worker_b)
            assert [d["reason"] for d in bn["deferred"]] == [CORPORATE_ACTION_READ_IN_FLIGHT_REASON]
            assert live_ca_threads() == 1 and sim["loads"] == 1 and sim["ca_calls"] == 1
            assert len(pr_b.protocol_datasets) == 1
            assert sim["replaced"] == 0

        release.set()
        wait_ca_daemon_exit()
        sim["block_ca"] = False

        b4 = pr_b.run(worker_b)
        assert b4["card_evaluations"] == 1 and len(pr_b.protocol_datasets) == 2
        b5 = pr_b.run(worker_b)
        assert b5["card_evaluations"] == 1 and len(pr_b.protocol_datasets) == 3
        assert sim["replaced"] == 0
        for p, _e in cards_b:
            row = queue_b.get_entry("tenant-a", p["strategy_spec_id"])
            assert row["status"] == "rejected" and row["attempt_count"] == 1

        # Part C: 100 MiB control after failed-attestation CA timeout evaluates directly with 0 execv.
        exec_again()
        os.environ.pop(marker, None)
        sim.update(rss=100 * MIB, replaced=0, loads=0, ca_calls=0, attested=False, block_ca=True)
        entered.clear()
        release.clear()
        finished.clear()
        use_healthy["enabled"] = False

        dir_c = tmp_path / "part_c"
        dir_c.mkdir()
        c_p, c_e = _card(dir_c, "ctrl-ca")
        queue_c, worker_c = _worker(dir_c, FakeAuthority(), resolver=switched_resolver,
                                    probe=lambda: (sim["rss"], 1024 * MIB))
        queue_c.enqueue(replication_controller._queue_payload_from_registry_entry(c_e, tenant_id="tenant-a"))
        pr_c = Probe(dir_c, {c_p["strategy_spec_id"]: c_e})

        c1 = pr_c.run(worker_c)
        assert "survivorship_unattested" in c1["deferred"][0]["reason"]
        assert MARKET_READ_RETENTION_PENDING.is_set()
        release.set()
        wait_ca_daemon_exit()
        use_healthy["enabled"] = True

        c2 = pr_c.run(worker_c)
        assert c2["card_evaluations"] == 1 and sim["replaced"] == 0
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert queue_c.get_entry("tenant-a", c_p["strategy_spec_id"])["attempt_count"] == 1
    finally:
        release.set()
        if entered.is_set():
            finished.wait(5)
            for _ in range(200):
                if not corporate_action_read_in_flight():
                    break
                time.sleep(0.01)


@pytest.mark.parametrize("failure_stage", ["listing", "liquidity_range"])
def test_failed_daily_bars_read_bounds_overlap_and_recovers_delayed_retention(tmp_path, monkeypatch, failure_stage):
    """A partial failure in ``DailyBarsReader`` (``list_symbols`` or ``read_range``) must shut down the pool,
    cancel queued dates, bound blocked siblings across ticks via ``daily_bars_read_in_flight`` (never 3/6/9/12),
    promote delayed 350 MiB retention to ``MARKET_READ_REFUSED`` for 900s-throttled recovery, and let 100 MiB
    controls evaluate immediately without exec."""
    import pyarrow.parquet as pq
    from services.research.alpha_replication.revalidation_worker import (
        DAILY_BARS_READ_IN_FLIGHT_REASON,
        MARKET_READ_RETENTION_PENDING,
        daily_bars_read_in_flight,
    )
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    store_dir = tmp_path / "store"
    days = _market_store(store_dir, count=25)
    small_policy = gmd.MarketPolicy(
        window_days=25, min_history_days=10, liquidity_days=20,
        min_liquidity_observations=5, min_median_traded_value=1_000_000.0,
    )
    monkeypatch.setattr(gmd, "settled_market_policy", lambda: small_policy)

    sim: dict[str, Any] = {
        "rss": 100 * MIB,
        "delayed_rss": 350 * MIB,
        "replaced": 0,
        "clock": 0.0,
        "loads": 0,
        "armed": True,
        "blocked": 0,
    }
    lock = threading.Lock()
    barrier = threading.Barrier(4)
    release = threading.Event()
    entered = threading.Event()

    orig_read_table = pq.read_table
    orig_read_one_date = DailyBarsReader._read_one_date
    listing_targets = tuple(days[:4])
    listing_fail_day = listing_targets[0]
    liq_targets = days[-20:-16]

    def guarded_read_table(path, *args, **kwargs):
        with lock:
            armed = sim["armed"]
        if failure_stage == "listing" and armed and any(d in str(path) for d in listing_targets):
            barrier.wait(5)
            if listing_fail_day in str(path):
                raise OSError("simulated daily bars listing failure")
            with lock:
                sim["blocked"] += 1
            entered.set()
            release.wait(5)
        return orig_read_table(path, *args, **kwargs)

    def guarded_read_one_date(self, trade_date, wanted, columns=None):
        with lock:
            armed = sim["armed"]
        if failure_stage == "liquidity_range" and armed and trade_date in liq_targets:
            barrier.wait(5)
            if trade_date == liq_targets[0]:
                raise OSError(f"simulated liquidity read failure on {trade_date}")
            with lock:
                sim["blocked"] += 1
            entered.set()
            release.wait(5)
        return orig_read_one_date(self, trade_date, wanted, columns)

    monkeypatch.setattr(pq, "read_table", guarded_read_table)
    monkeypatch.setattr(DailyBarsReader, "_read_one_date", guarded_read_one_date)

    real_load = gmd.load_settled_market_dataset

    def counting_load(*args: Any, **kwargs: Any) -> dict[str, Any]:
        sim["loads"] += 1
        return real_load(*args, **kwargs)

    monkeypatch.setattr(gmd, "load_settled_market_dataset", counting_load)

    marker = replication_controller._REPLACED_FOR_REFUSED_READ_ENV
    monkeypatch.setenv(marker, "")
    monkeypatch.delenv(marker)
    monkeypatch.setattr(replication_controller.time, "monotonic", lambda: sim["clock"])
    monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", 0.0)

    def exec_again(*_args: Any) -> None:
        sim.update(rss=100 * MIB, replaced=sim["replaced"] + 1)
        monkeypatch.setattr(replication_controller, "_IMAGE_STARTED", sim["clock"])
        replication_controller.MARKET_WORK_DONE.clear()
        revalidation_worker.MARKET_READ_REFUSED.clear()
        MARKET_READ_RETENTION_PENDING.clear()
        revalidation_worker.CARD_MARKET_READ.clear()

    monkeypatch.setattr(replication_controller.os, "execv", exec_again)

    real_resolver = wiring.build_gate_dataset_resolver(_env(store_dir), now=lambda: AS_OF)

    def active_daily_bars_threads() -> int:
        return sum(1 for t in threading.enumerate() if t.is_alive() and t.name.startswith("daily-bars-read"))

    def wait_siblings_exit() -> None:
        for _ in range(200):
            if not daily_bars_read_in_flight() and active_daily_bars_threads() == 0:
                return
            time.sleep(0.01)
        pytest.fail("daily-bars reader sibling threads remained alive")

    try:
        # Part A: partial failure -> 3 blocked reads (never 6/9/12), lightweight progresses, 350 MiB recovery + 900s throttle.
        dir_a = tmp_path / "part_a"
        dir_a.mkdir()
        slow_p, slow_e = _card(dir_a, "slow-db")
        small_p, small_e = _card(dir_a, "small-db")
        plain_spec = _strategy_spec(strategy_id="strat-plain-db")
        plain_p = _queue_payload(strategy_spec_id="reg-plain-db-1.0.0", strategy_id="strat-plain-db")
        plain_e = _registry_entry(plain_p, plain_spec)
        queue_a, worker_a = _worker(dir_a, FakeAuthority(), resolver=real_resolver,
                                    probe=lambda: (sim["rss"], 1024 * MIB))
        for e in (slow_e, small_e, plain_e):
            queue_a.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))
        pr_a = Probe(dir_a, {
            slow_p["strategy_spec_id"]: slow_e,
            small_p["strategy_spec_id"]: small_e,
            plain_p["strategy_spec_id"]: plain_e,
        })

        t1 = pr_a.run(worker_a)
        assert entered.is_set() and daily_bars_read_in_flight()
        assert sim["blocked"] == 3 and 3 <= active_daily_bars_threads() <= 4 and sim["loads"] == 1
        assert MARKET_READ_RETENTION_PENDING.is_set()
        assert not revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        assert not MARKET_EVALUATION_LOCK.locked()
        assert "OSError" in t1["deferred"][0]["reason"]
        assert queue_a.get_entry("tenant-a", plain_p["strategy_spec_id"])["status"] == "rejected"
        for p in (slow_p, small_p):
            row = queue_a.get_entry("tenant-a", p["strategy_spec_id"])
            assert row["status"] == "pending" and row["attempt_count"] == 0
        _replace_after(t1)
        assert sim["replaced"] == 0

        for _ in (2, 3):
            tn = pr_a.run(worker_a)
            assert all(d["reason"] == DAILY_BARS_READ_IN_FLIGHT_REASON for d in tn["deferred"])
            assert sim["blocked"] == 3 and 3 <= active_daily_bars_threads() <= 4 and sim["loads"] == 1
            for p in (slow_p, small_p):
                assert queue_a.get_entry("tenant-a", p["strategy_spec_id"])["attempt_count"] == 0
            _replace_after(tn)
            assert sim["replaced"] == 0

        sim["armed"] = False
        sim["rss"] = sim["delayed_rss"]
        release.set()
        wait_siblings_exit()

        t4 = pr_a.run(worker_a)
        assert all(d["reason"] == f"market_evaluation_over_memory:{350 * MIB}+{640 * MIB}:{1024 * MIB}"
                   for d in t4["deferred"])
        assert revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not replication_controller.MARKET_WORK_DONE.is_set()
        _replace_after(t4)
        assert sim["replaced"] == 1 and os.environ.get(marker) == "1"

        t5 = pr_a.run(worker_a)
        assert t5["card_evaluations"] == 1
        assert queue_a.get_entry("tenant-a", small_p["strategy_spec_id"])["status"] == "rejected"
        assert queue_a.get_entry("tenant-a", small_p["strategy_spec_id"])["attempt_count"] == 1
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["attempt_count"] == 0

        # Second delayed failure within 900s preserves refusal throttling.
        exec_again()
        sim["replaced"] = 1
        sim.update(rss=100 * MIB, blocked=0, armed=True)
        barrier.reset()
        entered.clear()
        release.clear()
        sim["clock"] += 60.0

        t6 = pr_a.run(worker_a)
        assert "OSError" in t6["deferred"][0]["reason"]
        sim["armed"] = False
        sim["rss"] = 350 * MIB
        release.set()
        wait_siblings_exit()

        t7 = pr_a.run(worker_a)
        assert t7["deferred"][0]["reason"] == f"market_evaluation_over_memory:{350 * MIB}+{640 * MIB}:{1024 * MIB}"
        _replace_after(t7)
        assert sim["replaced"] == 1  # throttled inside 900s window
        sim["clock"] += replication_controller.REFUSED_READ_REPLACE_SECONDS
        _replace_after(t7)
        assert sim["replaced"] == 2  # allowed after 900s window

        t8 = pr_a.run(worker_a)
        assert t8["card_evaluations"] == 1
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["status"] == "rejected"
        assert queue_a.get_entry("tenant-a", slow_p["strategy_spec_id"])["attempt_count"] == 1
        assert memory_refusal(lambda: (282 * MIB, 1024 * MIB)) is not None
        assert memory_refusal(lambda: (281 * MIB, 1024 * MIB)) is None

        # Part B: 100 MiB control evaluates directly with 0 execv once siblings exit.
        exec_again()
        os.environ.pop(marker, None)
        sim.update(rss=100 * MIB, replaced=0, loads=0, blocked=0, armed=True)
        barrier.reset()
        entered.clear()
        release.clear()

        dir_b = tmp_path / "part_b"
        dir_b.mkdir()
        c_slow_p, c_slow_e = _card(dir_b, "ctrl-db-slow")
        c_small_p, c_small_e = _card(dir_b, "ctrl-db-small")
        queue_b, worker_b = _worker(dir_b, FakeAuthority(), resolver=real_resolver,
                                    probe=lambda: (sim["rss"], 1024 * MIB))
        for e in (c_slow_e, c_small_e):
            queue_b.enqueue(replication_controller._queue_payload_from_registry_entry(e, tenant_id="tenant-a"))
        pr_b = Probe(dir_b, {
            c_slow_p["strategy_spec_id"]: c_slow_e,
            c_small_p["strategy_spec_id"]: c_small_e,
        })

        cb1 = pr_b.run(worker_b)
        assert "OSError" in cb1["deferred"][0]["reason"]
        assert MARKET_READ_RETENTION_PENDING.is_set()
        sim["armed"] = False
        release.set()
        wait_siblings_exit()

        cb2 = pr_b.run(worker_b)
        assert cb2["card_evaluations"] == 1 and sim["replaced"] == 0
        assert not MARKET_READ_RETENTION_PENDING.is_set()
        assert not revalidation_worker.MARKET_READ_REFUSED.is_set()
        assert queue_b.get_entry("tenant-a", c_small_p["strategy_spec_id"])["status"] == "rejected"
        assert queue_b.get_entry("tenant-a", c_small_p["strategy_spec_id"])["attempt_count"] == 1
    finally:
        sim["armed"] = False
        release.set()
        wait_siblings_exit()
