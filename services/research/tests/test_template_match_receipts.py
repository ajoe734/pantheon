"""POOL-REFILL-MATCH-REGISTRATION-20261222-DEV: a match outcome is derived only from the attempt made for it.

Original card: POOL-REFILL-MATCH-REGISTRATION-20261222 (keeps persistence / end-to-end / hosted acceptance).
Everything here runs offline through the formal TemplateDemandSearch, the unchanged
evaluate_template_candidate path and the unchanged registrar call; the demand body has the persona-6507 shape.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from services.research.template_demand_search import RUN_BUDGET
from services.research.tests.test_template_demand_search import entries, setup_search

pytestmark = pytest.mark.usefixtures("isolated_search_memory")

PERSONA = "persona-6507750312870d03a241"
MOMENTUM, VOLUME = "qlib_alpha158:ROC5", "qlib_alpha158:CORR5"
M_A, M_B = "psm-5680a0e3ec85675f", "psm-0b1c2d3e4f506172"


class FamilyGate:
    """Passes only the listed families; counts every evaluation it is asked to make."""

    def __init__(self, passing=("momentum", "volume")):
        self.counts, self.passing, self.families = {}, tuple(passing), []

    def get_family_total_trial_count(self, family):
        return self.counts.get(family, 0)

    def record_family_trial(self, family):
        self.counts[family] = self.counts.get(family, 0) + 1

    def evaluate_candidate(self, request):
        family = request.research_handoff["family_id"]
        self.families.append(family)
        self.record_family_trial(family)
        passed = family.rsplit(":", 1)[-1] in self.passing
        return SimpleNamespace(passed=passed,
                               admission_status=SimpleNamespace(value="admitted" if passed else "rejected"),
                               to_dict=lambda: {"candidate_id": request.candidate_id})


class Registrar:
    def __init__(self, fail_times=0):
        self.calls, self.fail_times = [], fail_times

    def register_passed_attempt(self, *, demand, template, artifact, receipt, backtest_evaluation=None):
        self.calls.append(artifact["artifact_id"])
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("registry_unavailable")
        return {"status": "approved", "registry_id": artifact["artifact_id"], "approval_decision_id": "apv-1"}


def build(tmp_path, *, gate=None, registrar=None, templates=(MOMENTUM, VOLUME), run_budget=RUN_BUDGET):
    search, store, demand, _ = setup_search(tmp_path, gate=gate or FamilyGate(), run_budget=run_budget,
                                            templates=entries(*templates))
    search.registrar = registrar or Registrar()
    sent = []
    real = store.record_template_search
    store.record_template_search = lambda *a, **k: (sent.append(json.loads(json.dumps(a[2]))), real(*a, **k))[1]
    # the demand shape of the recorded persona-6507 cycle
    demand = store.open("tenant-a", dict(persona_id=PERSONA, mandate="TW equity", missing_datasets=[],
                                         tried_families=[], short_measure="effective_bets", pool_version=0))
    return search, store, demand, sent


def request_matches(store, demand, *rows):
    store.record_discovery("tenant-a", demand["demand_id"], {
        "run_at": "2026-12-22T00:00:00Z", "actions": [],
        "match_requests": [{"match_id": mid, "matched_object_type": "strategy_spec", "matched_object_id": obj,
                            "score": 55, "families": fams} for mid, obj, fams in rows]})


def result(row):
    return row["discovery"]["template_search"]


def test_old_same_family_approval_does_not_register_a_new_match_for_another_object(tmp_path):
    search, store, demand, _ = build(tmp_path, templates=(MOMENTUM,))
    request_matches(store, demand, (M_A, "reg-1", ["momentum"]))
    first = result(search.run(demand))
    assert first["match_evaluations"][M_A]["status"] == "registered"
    request_matches(store, demand, (M_A, "reg-1", ["momentum"]), (M_B, "reg-2", ["momentum"]))
    second = result(search.run(demand))
    outcome = second["match_evaluations"][M_B]
    assert outcome["status"] != "registered" and "registered" not in outcome
    assert outcome["status"] == "no_eligible_template" and outcome["attempts"] == []
    assert second["match_evaluations"][M_A] == first["match_evaluations"][M_A]  # decided once, carried forward


def test_unbound_retry_of_an_old_attempt_never_decides_a_match(tmp_path):
    registrar = Registrar(fail_times=1)
    search, store, demand, _ = build(tmp_path, registrar=registrar, templates=(MOMENTUM,))
    search.run(demand)  # legacy run: admitted, registration failed, no match involved
    request_matches(store, demand, (M_A, "reg-1", ["momentum"]))
    row = result(search.run(demand))  # the retry registers the old attempt
    assert len(registrar.calls) == 2
    assert all(r["registration"]["status"] == "approved" for r in row["attempts"].values())
    assert row["match_evaluations"][M_A]["status"] == "no_eligible_template"
    assert row["match_evaluations"][M_A]["attempts"] == []


@pytest.mark.parametrize("order", ["momentum_first", "volume_first"])
def test_two_simultaneous_matches_are_attributed_to_their_own_attempts(tmp_path, order):
    search, store, demand, _ = build(tmp_path, gate=FamilyGate(passing=("momentum",)))
    rows = [(M_A, "reg-1", ["momentum"]), (M_B, "reg-2", ["volume"])]
    request_matches(store, demand, *(rows if order == "momentum_first" else rows[::-1]))
    res = result(search.run(demand))
    by_family = {a["family_id"].rsplit(":", 1)[-1]: aid for aid, a in res["attempts"].items()}
    ev = res["match_evaluations"]
    assert ev[M_A]["status"] == "registered" and ev[M_A]["registered"] == [by_family["momentum"]]
    assert ev[M_B]["status"] == "gate_rejected" and ev[M_B]["attempts"] == [by_family["volume"]]
    assert res["attempts"][by_family["momentum"]]["match_ids"] == [M_A]
    assert res["attempts"][by_family["volume"]]["match_ids"] == [M_B]


def test_formal_record_carries_match_object_and_actual_attempt_and_rejection_is_terminal(tmp_path):
    gate = FamilyGate(passing=())
    search, store, demand, sent = build(tmp_path, gate=gate, templates=(VOLUME,))
    request_matches(store, demand, (M_A, "reg-1", ["volume"]))
    search.run(demand)
    final = sent[-1]
    (aid, receipt), = final["attempts"].items()
    ev = final["match_evaluations"][M_A]
    assert (ev["matched_object_type"], ev["matched_object_id"]) == ("strategy_spec", "reg-1")
    assert ev["attempts"] == [aid] and receipt["match_ids"] == [M_A] and receipt["status"] == "rejected"
    assert ev["status"] == "gate_rejected" and ev["reason"] == "gate_not_passed:1_attempts"
    search.run(demand)
    search.run(demand)
    assert len(gate.families) == 1  # a confirmed terminal outcome is never re-evaluated


def test_transient_registration_failure_stays_open_and_is_retried_on_the_bound_attempt(tmp_path):
    gate, registrar = FamilyGate(), Registrar(fail_times=1)
    search, store, demand, sent = build(tmp_path, gate=gate, registrar=registrar, templates=(MOMENTUM,))
    request_matches(store, demand, (M_A, "reg-1", ["momentum"]))
    first = result(search.run(demand))
    (aid, receipt), = first["attempts"].items()
    assert "registration_error" in receipt and receipt["match_ids"] == [M_A]
    assert first["match_evaluations"][M_A]["status"] == "admitted_unregistered"
    second = result(search.run(demand))
    assert second["match_evaluations"][M_A]["status"] == "registered"
    assert second["match_evaluations"][M_A]["registered"] == [aid]
    assert registrar.calls == [aid, aid] and len(gate.families) == 1
    search.run(demand)  # replay after the terminal outcome
    assert registrar.calls == [aid, aid] and len(gate.families) == 1
    assert sent[-1]["match_evaluations"][M_A]["status"] == "registered"


def test_replay_keeps_decided_outcomes_in_every_persisted_record(tmp_path):
    search, store, demand, sent = build(tmp_path, templates=(MOMENTUM,))
    request_matches(store, demand, (M_A, "reg-1", ["momentum"]))
    search.run(demand)
    sent.clear()
    search.run(demand)
    assert sent and all(rec["match_evaluations"][M_A]["status"] == "registered" for rec in sent)


def test_callers_without_match_requests_keep_the_original_behaviour(tmp_path):
    gate, registrar = FamilyGate(), Registrar()
    search, store, demand, sent = build(tmp_path, gate=gate, registrar=registrar, run_budget=1)
    res = result(search.run(demand))
    assert len(gate.families) == 1  # run budget unchanged, no family steering without match requests
    assert all("match_evaluations" not in rec for rec in sent)
    assert all("match_ids" not in a for a in res["attempts"].values())
    assert all(a["registration"]["status"] == "approved" for a in res["attempts"].values())


def test_match_evaluations_are_bounded_and_match_ids_capped(tmp_path):
    search, store, demand, sent = build(tmp_path, templates=(MOMENTUM,))
    rows = [(f"psm-{i:016x}", f"reg-{i}", ["momentum"]) for i in range(30)]
    request_matches(store, demand, *rows)
    search.run(demand)
    final = sent[-1]
    assert len(final["match_evaluations"]) <= 16
    assert all(len(a["match_ids"]) <= 8 for a in final["attempts"].values())
    assert len(json.dumps(final)) < 20000


@pytest.mark.parametrize("order", ["a_first", "b_first"])
@pytest.mark.parametrize("passing", [("momentum",), ()])
def test_two_matches_for_one_family_do_not_share_one_attempt(tmp_path, order, passing):
    gate = FamilyGate(passing=passing)
    search, store, demand, _ = build(tmp_path, gate=gate, templates=(MOMENTUM,))
    rows = [(M_A, "seed-1", ["momentum"]), (M_B, "reg-2", ["momentum"])]
    request_matches(store, demand, *(rows if order == "a_first" else rows[::-1]))
    ev = result(search.run(demand))["match_evaluations"]
    assert len(gate.families) == 1
    statuses = {mid: ev[mid]["status"] for mid in (M_A, M_B)}
    assert sorted(statuses.values()).count("registered") + sorted(statuses.values()).count("gate_rejected") == 1
    loser = ev[max(M_A, M_B)]  # the lowest match_id owns the single evaluation, whatever the request order
    assert loser["status"] == "no_eligible_template" and loser["attempts"] == []
    assert loser["reason"] == "no_unbound_evaluation_for_families:momentum"


def test_no_template_reason_is_distinct_from_consumed_evaluation(tmp_path):
    search, store, demand, _ = build(tmp_path, templates=(MOMENTUM,))
    request_matches(store, demand, (M_A, "reg-1", ["carry"]))
    ev = result(search.run(demand))["match_evaluations"][M_A]
    assert ev["reason"] == "no_registered_template_for_families:carry"


def test_retry_updates_original_match_even_when_persona_sends_another_match(tmp_path):
    registrar = Registrar(fail_times=1)
    search, store, demand, sent = build(tmp_path, registrar=registrar, templates=(MOMENTUM,))
    request_matches(store, demand, (M_A, "reg-1", ["momentum"]))
    first = result(search.run(demand))
    assert first["match_evaluations"][M_A]["status"] == "admitted_unregistered"
    request_matches(store, demand, (M_B, "reg-2", ["volume"]))  # next cycle no longer sends A
    sent.clear()
    second = result(search.run(demand))
    assert second["match_evaluations"][M_A]["status"] == "registered"
    assert all(rec["match_evaluations"][M_A]["status"] in ("admitted_unregistered", "registered") for rec in sent)
    assert sent[0]["match_evaluations"][M_A]["status"] == "registered"  # updated at the retry write itself
    assert len(registrar.calls) == 2


def test_terminal_match_is_not_retried_on_replay_but_legacy_attempts_are(tmp_path):
    registrar = Registrar(fail_times=1)
    search, store, demand, _ = build(tmp_path, registrar=registrar, templates=(MOMENTUM, "qlib_alpha158:ROC10"))
    request_matches(store, demand, (M_A, "reg-1", ["momentum"]))
    first = result(search.run(demand))  # first attempt fails registration, second one registers the match
    assert first["match_evaluations"][M_A]["status"] == "registered"
    calls = len(registrar.calls)
    search.run(demand)
    search.run(demand)
    assert len(registrar.calls) == calls  # the failed sibling is not retried once its match is terminal
