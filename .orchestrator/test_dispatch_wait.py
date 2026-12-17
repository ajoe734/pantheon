"""Exercise only isolated canonical snapshots. No deployment or actual worker calls."""
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_policy as dp
import supervisor
from rewrite.dispatch_admission import (
    AdmissionSnapshot, DeliveryEndpoint, DispatchLane, HealthRecord, HealthState,
)
from scripts import ai_status as api


CONFIG = {"agents": {
    "codex": {"display_name": "Codex"},
    "claude": {"display_name": "Claude"},
    "codex1_1": {"dispatch_slot_for": "codex", "display_name": "Codex"},
    "new": {"display_name": "FutureLane"},
}}


@pytest.mark.parametrize("waiting,kind", [
    ("Human/Ops", "operator"), ("supervisor", "unknown"), ("nobody", "unknown"),
    ("codex1_1", "unknown"), ("Codex", "agent"), ("fUTureLane", "agent"), ("", "none"),
])
def test_logical_identity_does_not_clear_external_wait(waiting, kind):
    task = dict(id="P", status="blocked", waiting_for=waiting,
                completion_tracks={"hosted": {"status": "external_wait"}})
    status = dict(tasks=[task], blockers=[dict(task_id="P", status="open", message="done")])
    before = deepcopy(status)
    facts = dp.inspect_dispatch_wait(CONFIG, status, task)
    assert facts["kind"] == kind and facts["needs_recheck"]
    assert facts["hosted"] == "external_wait" and facts["open_blockers"] == 1
    assert not facts["dependency_resume"]
    assert supervisor.task_has_explicit_recovery_hold(status, task, config=CONFIG)
    assert status == before


def test_review_only_runs_with_current_handoff_and_native_admission():
    task = dict(id="C", status="review", owner="Claude", reviewer="Codex", waiting_for="Codex",
                next="Review", last_update="T", delivery_binding={"pr": 12})
    handoff = {"task_id": "C", "from": "Claude", "to": "Codex", "created_at": "T",
               "message": "Review", "status": "pending"}
    status = dict(tasks=[task], blockers=[], handoffs=[handoff])
    lane = DispatchLane("codex", "Codex", 1, (DeliveryEndpoint("endpoint", "provider", "account"),))
    snapshot = AdmissionSnapshot(
        now=datetime.now(timezone.utc),
        endpoint_health={"endpoint": HealthRecord(HealthState.HEALTHY)},
        account_health={"account": HealthRecord(HealthState.HEALTHY)}, account_limits={"account": 1},
    )

    def evaluate(agent="Codex", board=status):
        return dp.evaluate_task_delivery_admission(
            CONFIG, {}, task, agent, {}, status=board, active_task_ids=set(), pending_task_ids=set(),
            agent_loads={}, active_account_loads={}, pending_account_loads={},
        )

    with (
        mock.patch.object(dp, "delivery_lane_for_agent", return_value=lane),
        mock.patch.object(dp, "build_delivery_admission_snapshot", return_value=snapshot),
        mock.patch.object(dp, "dependencies_satisfied", return_value=True),
        mock.patch.object(dp.rewrite_task_machine, "delivery_binding_is_current", return_value=True) as binding,
    ):
        assert evaluate().eligible
        assert evaluate("Claude").reason.value == "agent_wait"
        assert evaluate(board=None).reason.value == "agent_wait"
        binding.return_value = False
        assert not evaluate().eligible
        binding.return_value = True
        handoff["created_at"] = "old"
        assert evaluate().reason.value == "agent_wait"
        handoff["created_at"] = "T"
        status["blockers"].append(dict(task_id="C", status="open"))
        assert evaluate().reason.value == "agent_wait"
        task["waiting_for"] = "Human/Ops"
        assert evaluate().reason.value == "human_hold"


@pytest.fixture
def held(monkeypatch):
    parent = dict(id="P", status="blocked", waiting_for="Human/Ops",
                  completion_tracks={"hosted": {"status": "external_wait"}})
    child = dict(id="C", status="in_progress", owner="Codex", reviewer="Claude",
                 generation=3, depends_on=["D"], development_for="P")
    dep = dict(id="D", status="todo", owner="Claude", reviewer="Codex", depends_on=[])
    board = dict(tasks=[parent, child, dep], blockers=[dict(task_id="P", status="open")],
                 handoffs=[], terminal_facts={})
    monkeypatch.setattr(api, "append_log", mock.Mock())
    monkeypatch.setattr(api, "load_config", lambda: CONFIG)
    monkeypatch.setattr(api, "validate_reassignment_runtime_admission", mock.Mock())
    monkeypatch.setattr(api, "current_actor", lambda: "Codex")
    api.command_blocker(board, ["C", "Waiting for D", "Claude", "task_dependency", "D"])
    monkeypatch.setattr(api, "current_actor", lambda: "Orchestrator")
    monkeypatch.setattr(api._TASK_STATE_TRANSACTION_LOCAL, "transaction", object(), raising=False)
    assert not dp.inspect_dispatch_wait(CONFIG, board, child)["dependency_resume"]
    dep.update(status="done")
    return board


def test_native_resume_preserves_hosted_parent_and_is_idempotent(held):
    parent, child, _ = held["tasks"]
    before = deepcopy(held)
    assert dp.inspect_dispatch_wait(CONFIG, held, child)["dependency_resume"] == "D"
    assert api.resume_dispatch_dependency(held, "C") == "D"
    assert child["status"] == "in_progress" and child["generation"] == 4
    assert "waiting_for" not in child and child["development_for"] == "P"
    assert held["blockers"][1]["status"] == "resolved"
    assert parent == before["tasks"][0] and held["blockers"][0] == before["blockers"][0]
    api.validate_reassignment_runtime_admission.assert_called_once_with("C")
    assert api.append_log.call_args.args[0]["agent"] == "Orchestrator"
    with pytest.raises(SystemExit):
        api.resume_dispatch_dependency(held, "C")


@pytest.mark.parametrize("case", [
    "actor", "generation", "handoff", "second", "human", "hosted", "legacy", "review",
    "pending", "missing", "claim", "lease", "transaction", "superseded",
])
def test_resume_rechecks_facts_inside_transaction(held, case, monkeypatch):
    _, task, dep = held["tasks"]
    blocker = held["blockers"][1]
    if case == "actor":
        monkeypatch.setattr(api, "current_actor", lambda: "Codex")
    if case == "generation":
        task["generation"] += 1
    if case == "handoff":
        held["handoffs"].append(dict(task_id="C", status="pending"))
    if case == "second":
        held["blockers"].append(dict(task_id="C", status="open"))
    if case == "human":
        task["waiting_for"] = blocker["waiting_for"] = "Human/Ops"
    if case == "hosted":
        task["completion_tracks"] = {"hosted": {"status": "external_wait"}}
    if case == "legacy":
        blocker.pop("blocker_kind")
    if case == "review":
        task["review_binding"] = {"pr": 1}
    if case == "pending":
        task["depends_on"].append("P")
    if case == "missing":
        held["tasks"].remove(dep)
    if case == "claim":
        dep.update(status="review", next="done")
    if case == "lease":
        api.validate_reassignment_runtime_admission.side_effect = SystemExit("leased")
    if case == "transaction":
        api._TASK_STATE_TRANSACTION_LOCAL.transaction = None
    if case == "superseded":
        dep.update(terminal_outcome="superseded")
    before = deepcopy(held)
    with pytest.raises(SystemExit):
        api.resume_dispatch_dependency(held, "C")
    assert held == before


def settled_intent(task, generation=None):
    return dict(
        schema_version=api.REVIEW_REQUEUE_INTENT_SCHEMA_VERSION, intent_id="review-requeue-" + "a" * 64,
        status="materialized", task_id=task["id"], task_generation=generation or task["generation"],
        owner=task["owner"], reviewer=task["reviewer"], reopened_at="2026-12-15T11:50:46Z",
        reopened_by="Human/Ops", reason="CI failed", queue_event_id="evt", event_key="key",
        materialized_at="2026-12-15T11:51:16Z",
    )


@pytest.mark.parametrize("offset", [0, -1])
def test_native_resume_replaces_settled_requeue_intent(held, offset):
    _, child, _ = held["tasks"]
    history = settled_intent(child, child["generation"] + offset)
    child["review_requeue_intent"] = deepcopy(history)
    assert dp.inspect_dispatch_wait(CONFIG, held, child)["dependency_resume"] == "D"
    assert api.resume_dispatch_dependency(held, "C") == "D"
    intent = child["review_requeue_intent"]
    assert intent["status"] == "pending" and intent["task_generation"] == child["generation"] == 4
    assert intent["intent_id"] != history["intent_id"]
    assert (intent["owner"], intent["reviewer"]) == ("Codex", "Claude")
    assert dp.task_review_requeue_record(child) == intent
    assert api.append_log.call_args.args[0]["review_requeue_intent"] == intent
    with pytest.raises(SystemExit):
        api.resume_dispatch_dependency(held, "C")


@pytest.mark.parametrize("change", [
    {"status": "pending"}, {"task_generation": 9}, {"task_id": "other"}, {"owner": "Claude"},
    {"queue_event_id": ""}, {"extra": 1},
])
def test_native_resume_refuses_unsettled_requeue_intent(held, change):
    _, child, _ = held["tasks"]
    child["review_requeue_intent"] = settled_intent(child) | change
    assert not dp.inspect_dispatch_wait(CONFIG, held, child)["dependency_resume"]
    before = deepcopy(held)
    with pytest.raises(SystemExit):
        api.resume_dispatch_dependency(held, "C")
    assert held == before
