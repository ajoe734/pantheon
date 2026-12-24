"""A scope request stays usable after an audited reassignment of its task."""
from __future__ import annotations

import sys

import pytest

from rewrite import task_state_store as store
from rewrite.test_dev_plan import api, revise, row, sandbox, transaction  # noqa: F401

PATH = "docs/operations/storage-manifest.json"
REFUSAL = "not the current owner's scope request"


@pytest.fixture(autouse=True)
def installed_module(monkeypatch):
    # Other suites in one pytest process can drop the module the editor checks.
    monkeypatch.setitem(sys.modules, "ai_status", api)


def request(monkeypatch, *, structured=False, **issue):
    monkeypatch.setattr(api, "repository_local_path", lambda *a: api.STATUS_ROOT)
    target = api.STATUS_ROOT / PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()
    task = row("consumer", owner="Claude2", status="blocked", waiting_for="Human/Ops")
    blocker = dict(task_id="consumer", owner="Claude", waiting_for="Human/Ops", status="open",
                   created_at="2026-12-24T03:43:19Z", message=f"Register entries in {PATH}")
    if structured:
        blocker.update(requested_artifacts=[PATH], task_generation=1)
    return task, blocker | issue


def hop(task, old_owner, new_owner, old_generation, *, ts="2026-12-24T03:59:58Z",
        old_reviewer="Antigravity", new_reviewer="Antigravity"):
    """Write one reassignment exactly as the canonical writers do."""
    assignment = api.task_machine.assignment_transition(
        old_owner, old_reviewer, new_owner, new_reviewer, actor="Orchestrator", reason="quota pause")
    api.append_log(api.task_machine.build_assignment_activity_event(
        task_id=task["id"], timestamp=ts, assignment=assignment,
        old_generation=old_generation, new_generation=old_generation + 1))


def resume(task):
    return {"artifacts": task["artifacts"] + [PATH]}


def accept(journal, task):
    with transaction() as (state, events):
        revise(state, resume(task), resolve_scope=True)
        assert [e["type"] for e in events] == ["dev_plan_revised"]
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    result, = saved["tasks"]
    assert result["status"] == "in_progress" and "waiting_for" not in result
    assert result["artifacts"] == task["artifacts"] + [PATH]
    assert (result["owner"], result["generation"]) == (task["owner"], task["generation"] + 1)
    blocker, = saved["blockers"]
    assert blocker["status"] == "resolved" and blocker["owner"] == "Claude"


def reject(journal, task, match=REFUSAL):
    before = store.load_snapshot(journal)
    with pytest.raises(ValueError, match=match), transaction() as (state, events):
        revise(state, resume(task), resolve_scope=True)
    assert store.load_snapshot(journal) == before and not events


@pytest.mark.parametrize("structured", [False, True], ids=["message", "structured"])
def test_reassigned_owner_continues_request(sandbox, monkeypatch, structured):
    sandbox()
    task, issue = request(monkeypatch, structured=structured)
    task["generation"] = 2
    hop(task, "Claude", "Claude2", 1)
    accept(sandbox(task, blockers=[issue]), task)


@pytest.mark.parametrize("structured", [False, True], ids=["message", "structured"])
def test_chain_includes_owner_and_reviewer_moves(sandbox, monkeypatch, structured):
    sandbox()
    task, issue = request(monkeypatch, structured=structured)
    task.update(generation=4, reviewer="Antigravity2")
    hop(task, "Claude", "Codex", 1)
    hop(task, "Codex", "Claude2", 2)
    hop(task, "Claude2", "Claude2", 3, new_reviewer="Antigravity2")
    accept(sandbox(task, blockers=[issue]), task)


def test_refusal_persists_without_audit(sandbox, monkeypatch):
    sandbox()
    task, issue = request(monkeypatch)
    task["generation"] = 2
    journal = sandbox(task, blockers=[issue])
    for _ in range(3):
        reject(journal, task)


@pytest.mark.parametrize("case", [
    "other_owner", "other_task", "before_request", "gap", "unexplained_generation",
    "moved_on", "reviewer_drift", "request_generation", "tampered",
])
def test_unproven_reassignment_is_refused(sandbox, monkeypatch, case):
    sandbox()
    task, issue = request(monkeypatch, structured=case == "request_generation")
    task["generation"] = 2
    if case == "other_owner":
        hop(task, "Codex", "Claude2", 1)
    elif case == "other_task":
        hop({"id": "elsewhere"}, "Claude", "Claude2", 1)
    elif case == "before_request":
        hop(task, "Claude", "Claude2", 1, ts="2026-12-24T03:00:00Z")
    elif case == "gap":
        task["generation"] = 4
        hop(task, "Claude", "Codex", 1)
        hop(task, "Codex", "Claude2", 3)
    elif case == "unexplained_generation":
        task["generation"] = 3
        hop(task, "Claude", "Claude2", 1)
    elif case == "moved_on":
        hop(task, "Claude", "Codex", 1)
    elif case == "reviewer_drift":
        task["reviewer"] = "Antigravity2"
        hop(task, "Claude", "Claude2", 1)
    elif case == "request_generation":
        task["generation"] = 3
        hop(task, "Claude", "Claude2", 2)
    else:
        api.append_log(dict(
            type="task_reassigned", agent="Orchestrator", task_id=task["id"],
            event_id="supervisor-task-reassigned-" + "0" * 64, ts="2026-12-24T03:59:58Z",
            old_owner="Claude", new_owner="Claude2", old_reviewer="Antigravity",
            new_reviewer="Antigravity", old_generation=1, generation=2, message="hand written"))
    reject(sandbox(task, blockers=[issue]), task)


@pytest.mark.parametrize("case", ["manual_hold", "operator_pause", "blocker_hold", "multiple",
                                  "external_acceptance", "completion_tracks"])
def test_reassignment_does_not_release_other_waits(sandbox, monkeypatch, case):
    sandbox()
    task, issue = request(monkeypatch)
    task["generation"] = 2
    issues = [issue]
    if case == "blocker_hold":
        issue["manual_hold"] = True
    elif case == "multiple":
        issues.append(dict(issue, message="needs approval"))
    elif case == "completion_tracks":
        task[case] = {"hosted": {"status": "external_wait"}}
    else:
        task[case] = {"check": "hosted"}
    hop(task, "Claude", "Claude2", 1)
    reject(sandbox(task, blockers=issues), task,
           match="reserved authority" if case in {"manual_hold", "operator_pause"} else "standalone|current owner")


def test_current_owner_path_still_requires_its_generation(sandbox, monkeypatch):
    sandbox()
    task, issue = request(monkeypatch, structured=True, owner="Claude2")
    task["generation"] = 2
    hop(task, "Claude2", "Claude2", 1, new_reviewer="Antigravity")
    reject(sandbox(task, blockers=[issue]), task)
