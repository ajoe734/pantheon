"""Real ai_status + V2 integration using only temporary state and runtime paths."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ai_status as api
import common
from rewrite import task_state_store as store
from rewrite.dev_plan import apply_dev_plan
from rewrite import dev_closeout as closeout


def row(key, **kwargs):
    return dict(id=key, title="Deliver import", owner="Codex", reviewer="Antigravity",
                status="todo", artifacts=["src/import.py"], depends_on=[],
                brief="Original goal.\n", acceptance=["preserve data"], next="investigate") | kwargs


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith(("PANTHEON_", "ORCH_", "AI_", "TASK_", "GIT_")):
            monkeypatch.delenv(name)
    root = tmp_path / "status"
    root.mkdir()
    monkeypatch.chdir(root)
    subprocess.run(["git", "init", "-q", "-b", "dev"], check=True, timeout=10)
    previous = api.STATUS_ROOT
    api.configure_status_root_paths(root)
    try:
        runtime_path = api.ORCHESTRATOR_STATE_FILE
        runtime_path.parent.mkdir(parents=True)
        journal = tmp_path / "journal.jsonl"
        config = {
            "paths": api.load_config()["paths"],
            "task_state_store": {"mode": "authoritative", "event_log": str(journal)},
            "watchdog": {"supervisor_command": [sys.executable, str(ROOT / ".orchestrator/supervisor.py")]},
            "branch_workflow": {"dev_branch": "dev"},
        }
        live = tmp_path / "config.json"
        live.write_text(json.dumps(config))
        for name, value in {
            "AI_NAME": "Orchestrator", "PANTHEON_STATUS_ROOT": str(root),
            "AI_STATUS_ROOT": str(root), "ORCH_STATUS_ROOT": str(root),
            "PANTHEON_LIVE_SUPERVISOR_CONFIG": str(live),
            "PANTHEON_TASK_STATE_STORE_MODE": "authoritative",
            "PANTHEON_TASK_STATE_EVENT_LOG": str(journal),
            "PANTHEON_CANONICAL_TASK_STATE_IDENTITY_JSON": json.dumps(common.canonical_task_state_identity(config)),
        }.items():
            monkeypatch.setenv(name, value)

        def seed(*rows, runtime=None, **extra):
            state = api.default_state() | {"tasks": list(rows), "blockers": [], "handoffs": []} | extra
            store.append_state_commit(journal, state, source="isolated-test")
            api.STATUS_FILE.write_text(json.dumps(state))
            runtime_path.write_text(json.dumps(
                {"version": 2, "workers": {}, "queue": {"events": {}}} | (runtime or {})
            ))
            return journal
        yield seed
    finally:
        api.configure_status_root_paths(previous)


@contextmanager
def transaction(skip=None):
    with ExitStack() as stack:
        if skip != "runtime":
            stack.enter_context(api.runtime_state_lock(api.load_config(), shared=True))
        if skip != "task":
            stack.enter_context(api.canonical_task_state_lock(shared=skip == "exclusive"))
        if skip != "store":
            stack.enter_context(api.authoritative_task_state_transaction())
        state = api.load_state()
        events = stack.enter_context(api.buffer_activity_events()) if skip != "buffer" else []
        yield state, events


def revise(state, changes, **overrides):
    task = state["tasks"][0]
    args = dict(task_id=task["id"], expected_sha256=api.task_mutation_cas_digest(task),
                changes=changes, reason="split import work")
    apply_dev_plan(api, state, **(args | overrides))


def refused(journal, changes, *, skip=None, **kwargs):
    files = (journal, store._head_path(journal), api.STATUS_FILE, api.LOG_FILE, api.ORCHESTRATOR_STATE_FILE)
    def contents():
        return [p.read_bytes() if p.exists() else None for p in files]

    initial = contents()
    with transaction(skip) as (state, events):
        before = deepcopy(state)
        with pytest.raises((ValueError, SystemExit)):
            revise(state, changes, **kwargs)
        assert state == before and events == []
    assert contents() == initial


def test_revision_readback_and_audit(sandbox):
    target = row("legacy", status="blocked", waiting_for="Human/Ops",
                 depends_on=["retained", "old"], dependency_tracks={"retained": "hosted"},
                 external_acceptance={"check": "hosted"}, completion_tracks={"hosted": {"status": "pending"}})
    blocker = dict(task_id="legacy", status="open", owner="Codex", waiting_for="Human/Ops",
                   message="arbitrary old blocker")
    journal = sandbox(target, row("retained", artifacts=[]), row("new", artifacts=[]),
                      blockers=[blocker], terminal_facts={
                          "old": dict(status="done", generation=1, terminal_outcome="completed", recorded_at=api.iso_now())
                      })
    changes = dict(artifacts=["src/new.py"], depends_on=["new", "retained"],
                   brief="分段載入", next="Measure latency")
    with transaction() as (state, events):
        original = state["tasks"][0]
        revise(state, changes)
        assert len(events) == 1 and not api.LOG_FILE.exists()
        assert original is state["tasks"][0]
        assert original["brief"].startswith(target["brief"]) and original["brief"].endswith("分段載入")
        assert original["generation"] == 2 and original["dependency_tracks"] == {"retained": "hosted"}
        for field in ("acceptance", "external_acceptance", "completion_tracks", "title", "status", "waiting_for"):
            assert original[field] == target[field]
        changes["artifacts"].clear()
        assert original["artifacts"] == ["src/new.py"]
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    assert saved == json.loads(api.STATUS_FILE.read_text())
    assert saved["blockers"] == [blocker]
    event, = api.load_logs()
    assert event["agent"] == "Orchestrator" and event["message"] == "split import work"
    assert event["expected_sha256"] == api.task_mutation_cas_digest(target)
    assert event["changes"]["depends_on"] == [target["depends_on"], ["new", "retained"]]
    assert event["result_sha256"] == api.task_mutation_cas_digest(saved["tasks"][0])


MISSING_TEST = "services/telemetry/test_pool_risk_snapshot.py"


def returned_task():
    return row("returned", generation=2, owner="Codex2", reviewer="Claude",
               status="in_progress", artifacts=["services/telemetry/main.py"],
               review_requeue_intent=dict(
                   schema_version=api.REVIEW_REQUEUE_INTENT_SCHEMA_VERSION,
                   intent_id="review-requeue-" + "a" * 64, status="materialized",
                   task_id="returned", task_generation=2, owner="Codex2", reviewer="Claude",
                   reopened_at="2026-12-15T11:50:46Z", reopened_by="Human/Ops", reason="CI failed",
                   queue_event_id="evt-return", event_key="return-key", materialized_at="2026-12-15T11:51:16Z"))


@pytest.fixture
def blocked_return(sandbox, monkeypatch):
    journal = sandbox(returned_task())
    with monkeypatch.context() as owner, transaction() as (state, _):
        owner.setenv("AI_NAME", "Codex2")
        api.command_blocker(state, ["returned", "Test missing from scope", "Claude"])
        api.sync_all(state, refresh_views=False)
    return journal


def test_settled_return_scope_revision(blocked_return):
    before = store.load_snapshot(blocked_return)["state"]
    source = before["tasks"][0]
    digest = api.task_mutation_cas_digest(source)
    paths = source["artifacts"] + [MISSING_TEST]
    with transaction() as (state, events):
        revise(state, {"artifacts": paths}, expected_sha256=digest)
        event, = events
        assert event["type"] == "dev_plan_revised" and event["expected_sha256"] == digest
        api.sync_all(state, refresh_views=False)
    after = store.load_snapshot(blocked_return)["state"]
    saved = after["tasks"][0]
    expected = source | dict(artifacts=paths, generation=3, last_update=saved["last_update"])
    assert event["changes"]["review_requeue_intent"] == [expected.pop("review_requeue_intent"), None]
    assert saved == expected
    assert any(e["state"]["tasks"][0] == source for e in store.load_events(blocked_return))
    assert event["result_sha256"] == api.task_mutation_cas_digest(saved)
    assert after["blockers"] == before["blockers"] and saved["status"] == "blocked"
    refused(blocked_return, {"next": "stale update"}, expected_sha256=digest)


def test_settled_return_dispatch_after_resume(blocked_return, monkeypatch):
    import supervisor

    with transaction() as (state, _):
        task = state["tasks"][0]
        history = deepcopy(task["review_requeue_intent"])
        revise(state, {"artifacts": task["artifacts"] + [MISSING_TEST]})
        api.sync_all(state, refresh_views=False)

    # The revision archives the old receipt. Only reopen mints the next intent.
    revised = store.load_snapshot(blocked_return)["state"]["tasks"][0]
    assert revised["status"] == "blocked" and "review_requeue_intent" not in revised
    args = ["returned", "Run the newly admitted test"]
    monkeypatch.setenv("AI_NAME", "Codex2")
    preflight = api.prepare_external_mutation_preflight("reopen", revised, args)
    with api.bound_external_mutation_preflight(preflight), transaction() as (state, _):
        api.command_reopen(state, args)
        api.sync_all(state, refresh_views=False)

    config, runtime = dispatch_fixture(blocked_return)
    monkeypatch.setattr(supervisor, "sync_status_pipeline", drain_outbox)
    status = supervisor.load_status(config)
    saved = status["tasks"][0]
    assert saved["generation"] == 3 and saved["status"] == "in_progress"
    intent = api.task_review_requeue_record(saved)
    assert intent["status"] == "pending" and intent["intent_id"] != history["intent_id"]
    assert saved["reviewer"] == "Claude" and "waiting_for" not in saved
    with pytest.raises(SystemExit, match="cannot done"):
        api.validate_task_lifecycle_transition(saved, "done")
    assert status["blockers"][0]["status"] == "resolved"
    plan = supervisor.build_dispatch_plan(config, runtime, status, [], live_total=0)
    assert supervisor.reserve_dispatch_plan(config, runtime, plan)
    queued, = supervisor.queue_events(runtime)
    assert queued["task_id"] == saved["id"] and queued["task_generation"] == 3
    assert queued["target_display_name"] == saved["owner"]
    assert queued["review_requeue_intent_id"] == intent["intent_id"]
    assert MISSING_TEST in queued["target_files"]
    assert supervisor.reconcile_review_requeue_materializations(config, runtime)
    runtime["queue"]["events"][queued["event_id"]]["status"] = "completed"
    for _ in range(3):
        status = supervisor.load_status(config)
        current = api.task_review_requeue_record(status["tasks"][0])
        assert current["status"] == "materialized" and current["queue_event_id"] == queued["event_id"]
        plan = supervisor.build_dispatch_plan(config, runtime, status, supervisor.queue_events(runtime), live_total=0)
        assert not plan["events"] and supervisor.queue_events(runtime) == [queued]
    assert any(e["state"]["tasks"][0] == revised for e in store.load_events(blocked_return))


def owner_blocker(**changes):
    return dict(task_id="returned", status="open", owner="Codex2", waiting_for="Claude",
                created_at="2026-12-15T11:52:00Z", message="Missing test") | changes


@pytest.fixture
def historical_return():
    """Portable audit inputs for negative controls without the installed manager."""
    import supervisor

    blocker = owner_blocker()
    source = returned_task() | dict(status="blocked", waiting_for="Claude", next=blocker["message"],
                                    last_update=blocker["created_at"], previous_delivery={"head": "a" * 40})
    record = source["review_requeue_intent"]
    ack = supervisor._review_requeue_activity(record, supervisor._ReviewRequeueReceipt(
        source["id"], record["intent_id"], source["generation"], record["queue_event_id"],
        record["event_key"], record["materialized_at"]))
    report = dict(type="blocker", agent=source["owner"], ts=blocker["created_at"], task_id=source["id"],
                  message="Blocked on Claude: Missing test")
    current = deepcopy(source) | dict(generation=3, last_update="2026-12-15T11:53:00Z",
                                      artifacts=source["artifacts"] + [MISSING_TEST], next="Verify test")
    edit = dict(type="dev_plan_revised", agent="Orchestrator", ts=current["last_update"],
                task_id=source["id"], message="Add test", expected_sha256=api.task_mutation_cas_digest(source),
                result_sha256=api.task_mutation_cas_digest(current),
                changes={k: [v, current[k]] for k, v in source.items() if current[k] != v})
    return current, blocker, [ack, report, edit]


@pytest.mark.parametrize("supplement", [False, True])
def test_historical_return_archived_without_resume(sandbox, historical_return, supplement):
    task, blocker, history = historical_return
    if supplement:
        original = task["brief"]
        task["brief"] += "\n\n[Dev engineering supplement]\nCheck the added test."
        history[-1]["changes"]["brief"] = [original, task["brief"]]
        history[-1]["result_sha256"] = api.task_mutation_cas_digest(task)
    journal = sandbox(task, blockers=[blocker])
    for entry in history:
        api.append_log(entry)
    prior = api.load_logs()
    refused(journal, {"next": "Only a note"})
    refused(journal, {"artifacts": task["artifacts"][:-1]})
    with transaction() as (state, events):
        revise(state, {"brief": "Verify the omitted test on the existing branch."})
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    revised, = saved["tasks"]
    assert saved["blockers"] == [blocker] and revised["status"] == "blocked"
    assert revised["previous_delivery"] == task["previous_delivery"]
    assert revised["generation"] == 4 and "review_requeue_intent" not in revised
    event, = events
    assert api.load_logs() == prior + [event]
    assert event["expected_sha256"] == history[-1]["result_sha256"]
    assert event["result_sha256"] == api.task_mutation_cas_digest(revised)
    assert event["changes"]["review_requeue_intent"] == [task["review_requeue_intent"], None]


@pytest.mark.parametrize("deny", [
    "missing_delivery", "missing_report", "missing_revision", "duplicate", "order", "late", "wrong_queue",
    "event_id", "expected_sha256", "result_sha256", "actor", "extra_field", "after", "before", "generation",
    "owner", "reviewer", "previous_delivery", "blocker", "pending", "manual_hold", "review_decision_intent",
    "lease", "worker", "queue", "brief_rewrite", "brief_truncated", "brief_marker", "brief_blank",
])
def test_historical_return_refuses_incomplete_proof(sandbox, historical_return, deny):
    task, blocker, history = historical_return
    ack, report, edit = history
    runtime = {}
    if deny.startswith("missing_"):
        history.remove({"missing_delivery": ack, "missing_report": report, "missing_revision": edit}[deny])
    elif deny == "duplicate":
        history.append(edit)
    elif deny == "order":
        history.reverse()
    elif deny == "late":
        ack["ts"] = edit["ts"]
    elif deny == "wrong_queue":
        ack["queue_event_id"] = "different"
    elif deny in {"event_id", "expected_sha256", "result_sha256"}:
        edit[deny] = "0" * 64
    elif deny == "actor":
        edit["agent"] = "Codex"
    elif deny == "extra_field":
        edit["changes"]["reviewer"] = ["Antigravity", task["reviewer"]]
    elif deny.startswith("brief_"):
        original = task["brief"]
        marker = "\n\n[Dev engineering supplement]\n"
        task["brief"] = {
            "brief_rewrite": "New goal." + marker + "Check test",
            "brief_truncated": original.rstrip() + marker + "Check test",
            "brief_marker": original + "\n\nCheck test",
            "brief_blank": original + marker + " \n",
        }[deny]
        edit["changes"]["brief"] = [original, task["brief"]]
        edit["result_sha256"] = api.task_mutation_cas_digest(task)
    elif deny in {"before", "after"}:
        edit["changes"]["artifacts"][int(deny == "after")] = ["other.py"]
    elif deny == "generation":
        task["generation"] += 1
    elif deny in {"owner", "reviewer", "previous_delivery"}:
        task[deny] = "Codex" if deny != "previous_delivery" else {"head": "b" * 40}
    elif deny == "blocker":
        blocker["message"] = "Different wait"
    elif deny == "pending":
        task["review_requeue_intent"]["status"] = "pending"
    elif deny in {"manual_hold", "review_decision_intent"}:
        task[deny] = True
    elif deny == "lease":
        runtime["worker_worktrees"] = {"leases": {"returned": {"task_id": "returned", "active": True}}}
    elif deny == "worker":
        runtime["workers"] = {"run": dict(task_id="returned", status="running")}
    elif deny == "queue":
        runtime["queue"] = {"events": {"e": dict(status="queued", intent=dict(task_id="returned"))}}
    journal = sandbox(task, blockers=[blocker], runtime=runtime)
    for entry in history:
        api.append_log(entry)
    refused(journal, {"brief": "Verify the omitted test on the existing branch."})


@pytest.mark.parametrize("change", [
    {"task_generation": 1}, {"task_generation": 3}, {"task_generation": "2"}, {"task_id": "other"},
    {"materialized_at": "2026-12-15T11:52:00Z"}, {"materialized_at": "2026-12-15T11:52:01Z"},
    {"materialized_at": "2026-12-15T11:51:16"},
    {"owner": "Codex"}, {"reviewer": "Antigravity"}, {"status": "unknown"},
    {"queue_event_id": ""}, {"event_key": ""}, {"materialized_at": ""}, {"extra": True},
    {"status": "pending"},
])
def test_invalid_return_record(sandbox, change):
    task = returned_task() | dict(status="blocked", waiting_for="Claude")
    record = task["review_requeue_intent"]
    record.update(change)
    if record["status"] == "pending":
        for key in ("queue_event_id", "event_key", "materialized_at"):
            del record[key]
    refused(sandbox(task, blockers=[owner_blocker()]), {"artifacts": task["artifacts"] + [MISSING_TEST]})


@pytest.mark.parametrize("fields", [
    {"status": "todo"}, {"status": "in_progress"}, {"operator_hold": True}, {"manual_hold": True},
    {"review_binding": {"pr": 1}}, {"delivery_binding": {"pr": 1}}, {"review_decision_intent": {"nonce": "x"}},
    {"execution_authorization": {"grant": "bound"}}, {"worker_recovery": {"status": "pending"}},
    {"review_requeue_intent": {}}, {"review_requeue_intent": False}, {"pending_review_decision": True},
])
def test_return_keeps_existing_fences(sandbox, fields):
    task = returned_task() | dict(status="blocked", waiting_for="Claude") | fields
    refused(sandbox(task, blockers=[owner_blocker()]), {"artifacts": task["artifacts"] + [MISSING_TEST]})


def test_return_requires_settled_handoff_and_writer_order(sandbox):
    task = returned_task() | dict(status="blocked", waiting_for="Claude")
    changes = {"artifacts": task["artifacts"] + [MISSING_TEST]}
    pending = dict(task_id="returned", status="pending", to="Claude")
    refused(sandbox(task, blockers=[owner_blocker()], handoffs=[pending]), changes)
    refused(sandbox(task, row("peer", artifacts=[MISSING_TEST]), blockers=[owner_blocker()]), changes)


@pytest.mark.parametrize("blockers", [
    [], [owner_blocker(manual_hold=True)], [owner_blocker(owner="Claude")],
    [owner_blocker(task_generation=1)], [owner_blocker(), owner_blocker(waiting_for="Codex")],
])
def test_return_requires_current_owner_blocker(sandbox, blockers):
    task = returned_task() | dict(status="blocked", waiting_for="Claude")
    refused(sandbox(task, blockers=blockers), {"artifacts": task["artifacts"] + [MISSING_TEST]})


@pytest.mark.parametrize("runtime", [
    {"workers": {"w": {"task_id": "returned", "status": "running"}}},
    {"queue": {"events": {"e": {"intent": {"task_id": "returned"}, "status": "queued"}}}},
    {"worker_worktrees": {"leases": {"returned": {"task_id": "returned", "active": True}}}},
    {"worker_worktrees": {"leases": {"other": {"task_id": "other", "workspace_task_id": "returned"}}}},
    {"supervisor": {"runtime_phase_reservations": {"r": {"task_id": "returned"}}}},
])
def test_return_requires_idle_runtime(sandbox, runtime):
    task = returned_task() | dict(status="blocked", waiting_for="Claude")
    refused(sandbox(task, runtime=runtime, blockers=[owner_blocker()]),
            {"artifacts": task["artifacts"] + [MISSING_TEST]})


@pytest.mark.parametrize("skip", ["runtime", "task", "exclusive", "store", "buffer"])
def test_requires_transaction(sandbox, skip):
    refused(sandbox(row("a")), {"next": "edit"}, skip=skip)


@pytest.mark.parametrize("field,value", [
    ("AI_NAME", "Codex"), ("AI_NAME", "Human/Ops"), ("ORCH_RUN_ID", "worker"),
    ("ORCH_AGENT_ID", "worker"), ("PANTHEON_WORKTREE_ROOT", "/tmp"),
    (api.LOCAL_HUMAN_OPS_ENV, "1"),
])
def test_actor_binding(sandbox, monkeypatch, field, value):
    journal = sandbox(row("test"))
    monkeypatch.setenv(field, value)
    refused(journal, {"next": "edit"})


def test_wrong_binding_and_stale_input(sandbox):
    journal = sandbox(row("A"))
    refused(journal, {"brief": "extra"}, expected_sha256="0" * 64)
    refused(journal, {"next": "changed"}, reason=" ")
    with transaction() as (state, events):
        state["tasks"][0]["title"] = "forged"
        with pytest.raises(ValueError, match="snapshot"):
            revise(state, {"next": "edit"})
        assert not events
    path = api._live_supervisor_config_path()
    config = json.loads(path.read_text())
    config["branch_workflow"]["dev_branch"] = "master"
    path.write_text(json.dumps(config))
    refused(journal, {"next": "edit"})


@pytest.mark.parametrize("fields", [
    {"status": "in_progress"}, {"status": "review"}, {"status": "review_approved"}, {"status": "done"},
    {"owner": "Human/Ops"}, {"target_repo": "execute-plans"}, {"environment": "prod"},
    {"execution_authorization": {"grant": "bound"}}, {"dev_bridge": {"work_class": "live"}},
    {"review_binding": {"pr": 1}}, {"review_decision_intent": {"pending": True}},
    {"operator_hold": True}, {"worker_recovery": {"status": "pending"}}, {"delivery": {"commit": "old"}},
])
def test_reserved(sandbox, fields):
    refused(sandbox(row("t", **fields)), {"brief": "supplement"})


@pytest.mark.parametrize("runtime", [
    {"workers": {"w": {"task_id": "a", "status": "running"}}},
    {"queue": {"events": {"e": {"intent": {"task_id": "a"}, "status": "queued"}}}},
    {"worker_worktrees": {"leases": {"a": {"task_id": "a"}}}},
    {"supervisor": {"runtime_phase_reservations": {"r": {"task_id": "a"}}}},
    {"workers": None}, {"version": 1},
])
def test_dispatch_fences(sandbox, runtime):
    refused(sandbox(row("a"), runtime=runtime), {"next": "edit"})


@pytest.mark.parametrize("changes", [
    {}, {"actor": "Orchestrator"}, {"owner": "Claude"}, {"status": "todo"}, {"resume": True},
    {"acceptance": []}, {"waiting_for": ""}, {"execution_authorization": {}}, {"dependency_tracks": {}},
    {"next": "investigate"}, {"brief": "字" * 6000}, {"next": "  "}, {"artifacts": []},
    {"artifacts": ["src/a", "src/a"]}, {"depends_on": ["none"]}, {"depends_on": ["a"]},
    {"artifacts": ["safe.py"], "depends_on": ["missing"]},
])
def test_invalid_changes(sandbox, changes):
    refused(sandbox(row("a")), changes)


@pytest.mark.parametrize("path", [
    "/tmp/path", "../outside", "x/../y", ".", "x//y", "a\\b", "x/*", "x\nfoo", ":/root",
    "execute-plans/a", "frontend-checkout:a", "ai-status.json", ".git/config", ".env", "link/a", "folder",
])
def test_invalid_scope(sandbox, path):
    journal = sandbox(row("a"))
    Path("link").symlink_to(api.STATUS_ROOT.parent, target_is_directory=True)
    Path("folder").mkdir()
    refused(journal, {"artifacts": [path]})


def test_graph_and_contract(sandbox):
    journal = sandbox(row("a", depends_on=["b"], dependency_tracks={"b": "hosted"}),
                      row("b", artifacts=["src/b"], completion_tracks={"hosted": {"status": "pending"}}),
                      row("c", depends_on=["a"], artifacts=["src/c"]))
    for changes in ({"depends_on": []}, {"depends_on": ["b", "c"]}, {"artifacts": ["src/b"]}):
        refused(journal, changes)


def test_conflicts_and_required_evidence(sandbox):
    evidence = api._default_evidence_manifest_artifact("a")
    journal = sandbox(row("a", artifacts=[evidence]), row("b", artifacts=["src/**"], status="in_progress"))
    refused(journal, {"artifacts": ["src/new", evidence], "depends_on": ["b"]})
    refused(journal, {"artifacts": ["safe.py"]})


def test_external_board_transaction(sandbox, monkeypatch, tmp_path):
    """Optional adapter smoke against the coordinator's unmodified board.py."""
    directory = os.getenv("DEV_PLAN_BOARD_DIR")
    if not directory:
        pytest.skip("set DEV_PLAN_BOARD_DIR to exercise a local shared supervisor install")
    monkeypatch.syspath_prepend(directory)
    import board

    journal = sandbox(row("external"))
    cfg = dict(store="taskstore", root=str(api.STATUS_ROOT), actor="Orchestrator", state=str(tmp_path),
               live=os.environ["PANTHEON_LIVE_SUPERVISOR_CONFIG"], runtime=str(api.ORCHESTRATOR_STATE_FILE))
    def operation(bound, state, active):
        from rewrite.dev_plan import apply_dev_plan as apply
        task = state["tasks"][0]
        assert not active
        apply(bound, state, task_id=task["id"], expected_sha256=bound.task_mutation_cas_digest(task),
              changes={"next": "adapter integration"}, reason="verify contract")

    result = board.transaction(cfg, "external", operation)
    assert result["external"]["next"] == "adapter integration"
    assert result["external"] == store.load_snapshot(journal)["state"]["tasks"][0]


def test_external_board_settled_return_scope(blocked_return, monkeypatch, tmp_path):
    directory = os.getenv("DEV_PLAN_BOARD_DIR")
    if not directory:
        pytest.skip("set DEV_PLAN_BOARD_DIR to exercise the installed plan adapter")
    monkeypatch.syspath_prepend(directory)
    import board
    from plan import revision

    cfg = dict(store="taskstore", root=str(api.STATUS_ROOT), actor="Orchestrator", state=str(tmp_path),
               live=os.environ["PANTHEON_LIVE_SUPERVISOR_CONFIG"], runtime=str(api.ORCHESTRATOR_STATE_FILE),
               scope="artifacts", work=str(api.STATUS_ROOT))
    before = api.load_state()
    original = before["tasks"][0]
    plan = dict(id="returned", next="Verify coverage", reason="Admit omitted test", include=[MISSING_TEST])
    expected = {"returned": revision(before, "returned")}
    result = board.commit(cfg, expected, [plan])
    after = store.load_snapshot(blocked_return)["state"]
    saved = after["tasks"][0]
    assert result["returned"] == saved
    row_expected = original | dict(generation=3, next=plan["next"], last_update=saved["last_update"],
                                   artifacts=original["artifacts"] + [MISSING_TEST])
    event, = [e for e in api.load_logs() if e["type"] == "dev_plan_revised"]
    assert event["changes"]["review_requeue_intent"] == [row_expected.pop("review_requeue_intent"), None]
    assert saved == row_expected
    assert after["blockers"] == before["blockers"]
    with pytest.raises(ValueError, match="stale plan"):
        board.commit(cfg, expected, [plan])
    assert store.load_snapshot(blocked_return)["state"] == after


def test_ordered_writer_with_assignment_in_same_generation(sandbox):
    journal = sandbox(row("child", generation=5), row("parent", artifacts=["src/lib/"]))
    with transaction() as (state, events):
        task = state["tasks"][0]
        generation = api.task_assignment_generation(task)
        revise(state, {"artifacts": ["src/lib/parser.py"], "depends_on": ["parent"]})
        assignment = api.task_machine.assignment_transition(
            task["owner"], task["reviewer"], "Claude", task["reviewer"],
            actor="Orchestrator", reason="balance workload",
        )
        task.update(owner="Claude", generation=generation + 1)
        api.append_log(api.task_machine.build_assignment_activity_event(
            task_id=task["id"], timestamp=task["last_update"], assignment=assignment,
            old_generation=generation, new_generation=generation + 1,
        ))
        assert len(events) == 2
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]["tasks"][0]
    assert saved["owner"] == "Claude" and saved["generation"] == 6
    assert saved["depends_on"] == ["parent"] and saved["artifacts"] == ["src/lib/parser.py"]


def test_queued_overlapping_writer(sandbox):
    runtime = {"queue": {"events": {"e": {"intent": {"task_id": "other"}, "status": "queued"}}}}
    journal = sandbox(row("a"), row("other", artifacts=["src/lib/"]), runtime=runtime)
    refused(journal, {"artifacts": ["src/lib/file.py"], "depends_on": ["other"]})


def awaiting_hosted(key="prior"):
    """Synthetic native handoff, peer approval, landed receipt and hosted hold."""
    binding = dict(pr=37, head_sha="a" * 40, head_branch=f"task/{key}", base="dev")
    manifest = api._default_evidence_manifest_artifact(key)
    receipt = api.integration_receipt.IntegrationReceipt(
        observation="performed_merge", task_generation=4, repository="ajoe734/pantheon",
        target_branch="dev", pr=binding["pr"], head_sha=binding["head_sha"],
        merge_commit_sha="b" * 40, observed_at=api.iso_now(),
    )
    return row(
        key, status="blocked", waiting_for="Human/Ops", generation=4,
        artifacts=["tests/", "tests/test_previous.py", manifest], review_file=manifest,
        delivery_binding=dict(binding, kind="pull_request", base_sha="c" * 40,
                              required_merge_method="MERGE",
                              evidence_manifest=dict(path=manifest, blob_sha="d" * 40)),
        review_binding=binding,
        github_review_bridge=dict(binding, actor="Antigravity", repository=receipt.repository,
                                  mode="pull_request_review", decision="approve", github_review_id=51,
                                  review_proof_ref=f"refs/tags/pantheon-review/approve/{binding['head_sha']}"),
        integration_receipt=receipt.as_dict(),
        completion_tracks=dict(functional=dict(status="done", evidence=[manifest]),
                               hosted=dict(status="external_wait")),
    )


def test_directory_handoff_keeps_real_hosted_dependency(sandbox):
    prior = awaiting_hosted("upstream")
    task = row("consumer", depends_on=["upstream"], dependency_tracks={"upstream": "hosted"})
    journal = sandbox(task, prior)
    changes = {"artifacts": ["tests/test_new.py"]}
    refused(journal, changes | {"depends_on": []})
    with transaction() as (state, events):
        revise(state, changes)
        assert len(events) == 1
        api.sync_all(state, refresh_views=False)
    saved, unchanged = store.load_snapshot(journal)["state"]["tasks"]
    assert unchanged == prior
    assert saved["depends_on"] == ["upstream"] and saved["dependency_tracks"] == {"upstream": "hosted"}
    assert saved["artifacts"] == changes["artifacts"]


def test_directory_handoff_respects_canonical_review_mode(sandbox):
    prior = awaiting_hosted()
    del prior["github_review_bridge"]
    changes = {"artifacts": ["tests/test_new.py"]}
    journal = sandbox(row("a"), prior)
    refused(journal, changes)
    path = api._live_supervisor_config_path()
    config = json.loads(path.read_text())
    config["review_gate"] = {"github_review_bridge_required": False}
    config["branch_workflow"]["task_pr"] = {"required_status_checks": []}
    path.write_text(json.dumps(config))
    with transaction() as (state, events):
        revise(state, changes)
        assert len(events) == 1
    del prior["review_binding"]
    refused(sandbox(row("a"), prior), changes)


@pytest.mark.parametrize("path,value", [
    ("status", "todo"), ("status", "in_progress"), ("status", "review_approved"),
    ("status", "unknown"), ("waiting_for", ""), ("generation", 5),
    ("completion_tracks.functional.status", "in_progress"),
    ("completion_tracks.functional.evidence", []), ("completion_tracks.functional.evidence", [" "]),
    ("completion_tracks.hosted.status", "pending"), ("completion_tracks.hosted.status", "done"),
    ("completion_tracks.hosted.status", "in_progress"), ("completion_tracks.other", {}),
    ("delivery_binding", None), ("delivery_binding.base_sha", ""),
    ("delivery_binding.evidence_manifest.blob_sha", ""), ("review_file", "unbound.json"),
    ("delivery_binding.task_generation", 3), ("review_binding.generation", 3),
    ("delivery_binding.repository", "another/project"), ("review_binding.task_id", "another"),
    ("review_binding", None), ("review_binding.pr", 84), ("review_binding.head_sha", "e" * 40),
    ("review_binding.head_branch", "task/foreign"), ("review_binding.base", "master"),
    ("github_review_bridge", None), ("github_review_bridge.actor", "Codex"),
    ("github_review_bridge.decision", "reopen"), ("operator_acceptance", {"pr": 37}),
    ("integration_receipt", None), ("integration_receipt.task_generation", 3),
    ("integration_receipt.task_generation", 5), ("integration_receipt.pr", 84),
    ("integration_receipt.head_sha", "e" * 40), ("integration_receipt.merge_commit_sha", ""),
    ("integration_receipt.merge_commit_sha", "a" * 40),
    ("integration_receipt.result", "unknown"), ("integration_receipt.source", "other"),
    ("integration_receipt.repository", "another/project"), ("integration_receipt.target_branch", "main"),
    ("review_decision_intent", {"status": "pending"}), ("review_requeue_intent", {"status": "pending"}),
    ("worker_recovery", {"status": "pending"}), ("finalize_intent", {"status": "pending"}),
    ("merge_sha", "e" * 40), ("terminal_outcome", "superseded"),
])
def test_directory_handoff_rejects_uncertain_peer(sandbox, path, value):
    prior = awaiting_hosted()
    fields = path.split(".")
    record = prior
    for field in fields[:-1]:
        record = record[field]
    record[fields[-1]] = value
    refused(sandbox(row("a"), prior), {"artifacts": ["tests/test_new.py"]})


@pytest.mark.parametrize("runtime", [
    {"workers": {"w": {"task_id": "prior", "status": "running"}}},
    {"workers": {"w": {"task_id": "prior", "status": "expired"}}},
    {"queue": {"events": {"e": {"intent": {"task_id": "prior"}, "status": "queued"}}}},
    {"worker_worktrees": {"leases": {"w": {"task_id": "prior"}}}},
    {"worker_worktrees": {"leases": {"prior": {"task_id": "helper", "workspace_task_id": "prior"}}}},
    {"supervisor": {"runtime_phase_reservations": {"r": {"launch_intent": {"task_id": "prior"}}}}},
])
def test_directory_handoff_fences_peer_runtime(sandbox, runtime):
    refused(sandbox(row("a"), awaiting_hosted(), runtime=runtime), {"artifacts": ["tests/test_new.py"]})


def test_directory_handoff_requires_settled_matching_allocation(sandbox):
    lease = dict(task_id="prior", workspace_task_id="prior", branch="task/prior", path="/tmp/fixture",
                 source_root=str(api.STATUS_ROOT), status_root=str(api.STATUS_ROOT), repository_id="pantheon",
                 base_ref="origin/dev", base_sha="c" * 40, last_used_at=api.iso_now(), last_queue_event_id="e")
    event = dict(intent={"task_id": "another"}, status="completed")
    runtime = {"worker_worktrees": {"leases": {"prior": lease}}, "queue": {"events": {"e": event}}}
    changes = {"artifacts": ["tests/test_new.py"]}
    refused(sandbox(row("a"), awaiting_hosted(), runtime=runtime), changes)
    event["intent"]["task_id"] = "prior"
    lease["active"] = True
    refused(sandbox(row("a"), awaiting_hosted(), runtime=runtime), changes)
    del lease["active"]
    sandbox(row("a"), awaiting_hosted(), runtime=runtime)
    with transaction() as (state, events):
        revise(state, changes)
        assert len(events) == 1


def test_directory_handoff_keeps_other_conflicts(sandbox):
    prior = awaiting_hosted()
    changes = {"artifacts": ["tests/test_new.py"]}
    sandbox(row("a"), prior)
    with transaction() as (state, _):
        revise(state, {"artifacts": ["tests/test_new.py", "tests/test_previous.py"]})
        assert state["tasks"][1] == prior
    refused(sandbox(row("a"), prior, handoffs=[{"task_id": "prior", "status": "pending",
                                                "from": "Codex", "to": "Antigravity"}]), changes)
    refused(sandbox(row("a"), prior, blockers=[dict(task_id="prior", status="open", owner="Codex",
                    waiting_for="Human/Ops", blocker_kind="task_dependency", dependency_id="dep")]), changes)
    refused(sandbox(row("a"), prior, row("writer", artifacts=["tests/"])), changes)


def test_directory_handoff_rejects_wildcard(sandbox):
    prior = awaiting_hosted()
    prior["artifacts"].append("tests/*.py")
    refused(sandbox(row("a"), prior), {"artifacts": ["tests/test_new.py"]})


@pytest.mark.parametrize("grant", ["tests/", "pantheon/tests/"])
def test_directory_handoff_respects_catalog_veto(sandbox, grant):
    prior = awaiting_hosted()
    prior["artifacts"][0] = grant
    scope = [dict(repo=r, path=p) for r, p in sorted(api._normalized_task_artifact_scope(prior))]
    prior["artifact_conflict_guard"] = dict(
        schema_version=1, program_id="suite", task_id=prior["id"], catalog_sha256="a" * 64,
        artifact_scope=scope, allowed_overlap_task_ids=[],
    )
    refused(sandbox(row("a"), prior), {"artifacts": ["tests/test_new.py"]})


def test_catalog_veto_even_when_ordered(sandbox):
    guard = dict(schema_version=1, program_id="suite", task_id="other", catalog_sha256="a" * 64,
                 artifact_scope=[dict(repo="pantheon", path="src/lib")], allowed_overlap_task_ids=[])
    journal = sandbox(row("a"), row("other", artifacts=["src/lib/"], artifact_conflict_guard=guard))
    refused(journal, {"artifacts": ["src/lib/file.py"], "depends_on": ["other"]})


def test_reject_loss_of_transitive_writer_ordering(sandbox):
    # A closed intermediate task is satisfied but its own parent is still active.
    journal = sandbox(row("a", depends_on=["closed"], artifacts=["a.py"]),
                      row("closed", status="done", depends_on=["parent"], artifacts=[]),
                      row("downstream", depends_on=["a"]), row("parent"))
    refused(journal, {"depends_on": []})


@pytest.mark.parametrize("track", [None, "functional", "hosted"])
def test_cannot_replace_open_dependency(sandbox, track):
    journal = sandbox(row("a", depends_on=["b"], dependency_tracks={"b": track} if track else {}),
                      row("b", artifacts=[]), row("replacement", artifacts=[]))
    refused(journal, {"depends_on": ["replacement"]})


def test_abort_before_sync_and_reject_stale_replay(sandbox):
    journal = sandbox(row("a"))
    original = store.load_snapshot(journal)
    with pytest.raises(ValueError, match="outer abort"):
        with transaction() as (state, events):
            digest = api.task_mutation_cas_digest(state["tasks"][0])
            revise(state, {"next": "draft"})
            assert len(events) == 1
            raise ValueError("outer abort")
    assert not api.LOG_FILE.exists() and store.load_snapshot(journal) == original
    with transaction() as (state, events):
        revise(state, {"next": "draft"})
        api.sync_all(state, refresh_views=False)
    refused(journal, {"next": "replay"}, expected_sha256=digest)


def test_operator_wait_kept_without_blocking_engineering(sandbox):
    journal = sandbox(row("a", waiting_for="Human/Ops", next="operator paused"))
    with transaction() as (state, events):
        revise(state, {"brief": "check integration"})
        assert state["tasks"][0]["next"] == "operator paused"
        api.sync_all(state, refresh_views=False)
    assert store.load_snapshot(journal)["state"]["tasks"][0]["waiting_for"] == "Human/Ops"


def test_cannot_overwrite_hold_instructions(sandbox):
    journal = sandbox(row("a", waiting_for="Human/Ops", next="operator paused"))
    refused(journal, {"next": "go"})


def test_foreign_or_superseded_dependency(sandbox):
    journal = sandbox(row("a"), row("b", target_repo="execute-plans"),
                      row("c", status="done", terminal_outcome="superseded"))
    refused(journal, {"depends_on": ["b"]})
    refused(journal, {"depends_on": ["c"]})


@pytest.mark.parametrize("key", ["state_file", "event_log", "supervisor_command"])
def test_wrong_live_source(sandbox, key):
    journal = sandbox(row("a"))
    path = api._live_supervisor_config_path()
    config = json.loads(path.read_text())
    if key == "state_file":
        config["paths"][key] = str(path.parent / "other-state")
    elif key == "event_log":
        config["task_state_store"][key] = str(path.parent / "other-journal")
    else:
        config["watchdog"][key] = [str(path.parent / ".orchestrator/supervisor.py")]
    path.write_text(json.dumps(config))
    refused(journal, {"next": "edit"})


def test_terminal_fact_prevents_revising_active_twin(sandbox):
    journal = sandbox(row("a"), terminal_facts={
        "a": dict(status="done", generation=1, terminal_outcome="completed", recorded_at=api.iso_now())
    })
    refused(journal, {"next": "edit"})


def test_log_failure_leaves_original_untouched(sandbox, monkeypatch):
    journal = sandbox(row("a"))

    def unavailable(event):
        raise OSError("fixture audit failure")

    monkeypatch.setattr(api, "append_log", unavailable)
    refused(journal, {"brief": "extra"})


def admitted_task(monkeypatch, *, work="functional", persist=True, tool=False, **spec):
    """Exercise the native signed intake and its durable admission with test-only keys."""
    from development_bridge import dev_bridge_dispatcher as dispatcher
    from development_bridge import dev_bridge_signer as signer
    from development_bridge.dev_bridge_models import DevTaskPacket, TaskDispatchRecord

    packet = DevTaskPacket(
        packetId="fixture-ingress", emittedAt=api.iso_now(), workClass=work, mode="dev",
        actor={"id": "fixture-source", "capabilities": ["assistant.dev.dispatch"]},
        sourceConversationId="isolated", sourceTurnIds=["source"],
        documents=[{"path": "docs/design.md", "sourceRefs": ["design"]}],
        tasks=[dict(id="source", owner="Codex", reviewer="Antigravity", title="Add search filter",
                    targetRepo="pantheon", artifacts=["services/search/filter.py"],
                    acceptance=["preserve defaults"], summary="Filter", phase="Development") | spec],
        **({"tool_capability_intake": {"request_id": "sample"}} if tool else {}),
    )
    keys = {"fixture": os.urandom(32)}
    signed = signer.sign_packet(packet, key_id="fixture", key_store=keys)
    signer.verify_packet(signed, key_store=keys)
    monkeypatch.setenv(signer.PUBLIC_KEYS_ENV, signer.public_key_environment(keys))
    state = api.default_state() | {"tasks": [], "blockers": [], "handoffs": []}
    batch = dispatcher._materialization_batch_payload(signed)
    api.verify_signed_dev_bridge_packet(batch, state=state)
    api.validate_dev_bridge_batch_dependency_closure(state, batch)
    with api.buffer_activity_events():
        api.run_dev_bridge_materialize_batch(state, batch, commands={"assign": api.command_assign})
    api.read_dev_bridge_materialized_batch(state, batch)
    if persist:
        provenance = dispatcher._admission_provenance(signed)
        # V1 admission stores provenance and spec hashes, without work_class.
        del provenance["work_class"], provenance["operator_authorization_required"]
        records = [TaskDispatchRecord(taskId=t.id, owner=t.owner, reviewer=t.reviewer)
                   .model_dump(mode="json", by_alias=True) for t in signed.tasks]
        dispatcher.persist_admission_record(
            repo_root=str(api.STATUS_ROOT), packet_id=signed.packet_id,
            packet_digest=signer.packet_digest(signed), admitted_at=api.iso_now(),
            dispatch_records=records, **provenance,
        )
    return state["tasks"][0]


def test_admitted_bridge_plan_and_followup(sandbox, monkeypatch):
    task = admitted_task(monkeypatch)
    original = deepcopy(task["dev_bridge"])
    task.update(status="blocked", waiting_for="Human/Ops", owner="Claude")
    journal = sandbox(task, row("parent", artifacts=[]))
    for changes in [
        {"artifacts": task["artifacts"] + ["tests/test_filter.py"], "depends_on": ["parent"]},
        {"brief": "add regression coverage", "next": "check default behavior"},
    ]:
        with transaction() as (state, events):
            revise(state, changes)
            api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]["tasks"][0]
    assert saved["dev_bridge"] == original and saved["owner"] == "Claude"
    assert saved["generation"] == 3 and saved["status"] == "blocked"
    assert saved["artifacts"][-1] == "tests/test_filter.py" and saved["depends_on"] == ["parent"]
    assert saved["brief"].endswith("add regression coverage")
    assert saved["acceptance"] == original["task_spec"]["acceptance"]


@pytest.mark.parametrize("work", ["paper", "hosted", "live", "security"])
def test_sensitive_bridge(sandbox, monkeypatch, work):
    task = admitted_task(monkeypatch, work=work)
    refused(sandbox(task), {"next": "edit"})


@pytest.mark.parametrize("field,value", [
    ("operator_authorization_required", True), ("work_class", "ci"), ("task_spec_hash", "0" * 64),
    ("packet_id", "another"), ("packet_digest", "0" * 64), ("actor", {"id": "other"}),
    ("tool_capability_intake", {"request_id": "different"}),
])
def test_misbound_bridge(sandbox, monkeypatch, field, value):
    task = admitted_task(monkeypatch)
    task["dev_bridge"][field] = value
    refused(sandbox(task), {"brief": "supplement"})


@pytest.mark.parametrize("fields", [
    {"target_repo": "execute-plans"}, {"acceptance": ["changed"]}, {"execution_resources": ["new"]},
    {"execution_authorization_policy": {"kind": "reserved"}}, {"id": "another"},
])
def test_wrong_admitted_obligation(sandbox, monkeypatch, fields):
    task = admitted_task(monkeypatch)
    refused(sandbox(task | fields), {"next": "edit"})


def test_missing_admission(sandbox, monkeypatch):
    task = admitted_task(monkeypatch, persist=False)
    refused(sandbox(task), {"brief": "supplement"})


@pytest.mark.parametrize("path", [
    "scripts/ai_status.py", "scripts/human-ops-status.sh", "scripts/git/worker_commit.py",
    ".github/workflows/deploy.yml", ".orchestrator/rewrite/task_state_store.py", "deploy/run.sh",
    "docs/operations/storage-manifest.json", "pantheon/scripts/ai_status.py", "AGENTS.md", ".githooks/commit-msg", "services/capital/writer.py",
    "services/runtime_auth.py", "scripts/promote_supervisor_runtime.py",
])
def test_no_control_plane_expansion(sandbox, path):
    refused(sandbox(row("a")), {"artifacts": [path]})


# Each denial is the legal transaction below it with exactly one condition changed.
RESUME_IDENTITY_ERROR = (
    "a resume keeps owner, reviewer and brief. Send include, resume and cleared alone, "
    "instructions go in next"
)
SIGNED_SOURCE_DENIALS = {
    "proof": "identify the verified engineering change for each current blocker",
    "brief": RESUME_IDENTITY_ERROR,
    "owner": RESUME_IDENTITY_ERROR,
    "reviewer": RESUME_IDENTITY_ERROR,
    "receipt": "missing or stale landed receipt",
    "queue": "coordinate writer {'tests/test_filter.py': ['prior']}. Independent paths: src/query.py, src/index.py",
}


@pytest.mark.parametrize("resume,deny", [(False, None), (True, None)] + [(True, k) for k in SIGNED_SOURCE_DENIALS])
def test_external_board_commit_with_signed_source(sandbox, monkeypatch, tmp_path, resume, deny):
    directory = os.getenv("DEV_PLAN_BOARD_DIR")
    if not directory:
        pytest.skip("set DEV_PLAN_BOARD_DIR to exercise the installed plan adapter")
    monkeypatch.syspath_prepend(directory)
    import board
    from plan import digest, revision

    source = admitted_task(monkeypatch)
    source["brief"] = "Original signed goal.\n"
    blockers = []
    if resume:
        source.update(status="blocked", waiting_for="Human/Ops", next="missing test scope")
        blockers.append(dict(task_id=source["id"], owner=source["owner"], status="open",
                             waiting_for=source["waiting_for"], created_at=source["last_update"],
                             message=source["next"]))
    parent = row("parent", artifacts=[], status="done" if resume else "todo")
    prior = awaiting_hosted()
    runtime = {}
    if deny == "receipt":
        del prior["integration_receipt"]
    if deny == "queue":
        runtime = {"queue": {"events": {"e": {"intent": {"task_id": prior["id"]}, "status": "queued"}}}}
    held = dict(task_id=prior["id"], owner=prior["owner"], status="open",
                waiting_for=prior["waiting_for"], message="collect external evidence")
    journal = sandbox(source, parent, prior, blockers=blockers + [held], runtime=runtime)
    cfg = dict(store="taskstore", root=str(api.STATUS_ROOT), actor="Orchestrator", state=str(tmp_path),
               live=os.environ["PANTHEON_LIVE_SUPERVISOR_CONFIG"], runtime=str(api.ORCHESTRATOR_STATE_FILE),
               scope="artifacts", work=str(api.STATUS_ROOT))
    base = revision(api.load_state(), "source")
    plan = dict(id="source", next="verify", reason="add coverage",
                include=["src/query.py", "src/index.py", "tests/test_filter.py"],
                depends_on=["parent"], resume=resume)
    proof = "added tests/test_filter.py to the engineering scope"
    if not resume:
        plan["brief"] = "test the filter"
    elif deny != "proof":
        plan["cleared"] = {"1-" + digest(blockers[0])[:12]: proof}
    if deny == "brief":
        plan["brief"] = "test the filter"
    elif deny in ("owner", "reviewer"):
        # A third family keeps the pair independent so only resume identity fails.
        plan[deny] = "Claude"

    files = (journal, store._head_path(journal), api.STATUS_FILE, api.LOG_FILE, api.ORCHESTRATOR_STATE_FILE)

    def contents():
        return [p.read_bytes() if p.exists() else None for p in files]

    initial = contents()
    assert not api.LOG_FILE.exists()
    if deny:
        with pytest.raises(ValueError) as refusal:
            board.commit(cfg, {"source": base}, [plan])
        assert str(refusal.value) == SIGNED_SOURCE_DENIALS[deny]
        assert contents() == initial
        return

    previous = store.load_snapshot(journal)["state"]
    commits = journal.read_bytes()
    result = board.commit(cfg, {"source": base}, [plan])
    appended = journal.read_bytes()
    assert appended.startswith(commits)
    # One state transition, then the native acknowledgement of its audit outbox.
    transition, acknowledgement = [json.loads(line) for line in appended[len(commits):].splitlines()]
    assert [op["path"] for op in acknowledgement["delta"]["ops"]] == [["status_activity_outbox"]]
    state = store.load_snapshot(journal)["state"]
    assert store.apply_state_delta(previous, transition["delta"])["tasks"] == state["tasks"]
    saved, *peers = state["tasks"]
    assert result["source"] == saved and state == json.loads(api.STATUS_FILE.read_text())
    assert saved["generation"] == 2 and saved["depends_on"] == ["parent"]
    assert saved["artifacts"] == source["artifacts"] + plan["include"]
    for field in ("dev_bridge", "owner", "reviewer", "acceptance"):
        assert saved[field] == source[field]
    assert peers == [parent, prior] and state["blockers"][-1] == held
    native, shared = api.load_logs()
    assert native["type"] == "dev_plan_revised" and shared["type"] == "supervisor_plan_revised"
    assert native["task_id"] == shared["task_id"] == "source"
    assert native["agent"] == shared["agent"] == "Orchestrator"
    if not resume:
        assert saved["brief"].startswith(source["brief"]) and saved["brief"].endswith("test the filter")
        assert saved["status"] == source["status"] and state["blockers"] == [held]
    else:
        assert saved["brief"] == source["brief"]
        assert saved["status"] == "in_progress" and "waiting_for" not in saved
        blocker, _ = state["blockers"]
        assert blocker["status"] == "resolved" and blocker["resolution"] == proof
        assert "status" not in native["changes"]
        assert shared["cleared"] == plan["cleared"] and shared["applied_generation"] == 2

    # The committed revision cannot be applied a second time.
    committed = contents()
    with pytest.raises(ValueError) as refusal:
        board.commit(cfg, {"source": base}, [plan])
    assert str(refusal.value) == "stale plan source"
    assert contents() == committed


def test_signed_tool_scope_cannot_be_widened(sandbox, monkeypatch):
    task = admitted_task(monkeypatch, tool=True)
    journal = sandbox(task)
    refused(journal, {"artifacts": task["artifacts"] + ["tests/outside_grant.py"]})
    with transaction() as (state, events):
        revise(state, {"brief": "clarify existing implementation"})
        assert len(events) == 1


def test_original_materialization_readback_is_still_strict(sandbox, monkeypatch):
    task = admitted_task(monkeypatch)
    sandbox(task)
    batch = {"tasks": [{"task_id": task["id"], "title": task["title"], "owner": task["owner"],
                        "reviewer": task["reviewer"], "task_metadata": {"dev_bridge": task["dev_bridge"]}}]}
    with transaction() as (state, events):
        api.read_dev_bridge_materialized_batch(state, batch)
        revise(state, {"artifacts": task["artifacts"] + ["services/search/test_filter.py"]})
        with pytest.raises(SystemExit, match="immutable task-spec mismatch"):
            api.read_dev_bridge_materialized_batch(state, batch)


def test_registered_slash_alias_still_conflicts(sandbox):
    journal = sandbox(row("a"), row("other", artifacts=["pantheon/src/other.py"]))
    refused(journal, {"artifacts": ["src/other.py"]})


def test_settled_return_same_generation_reopen_mints_one_intent(blocked_return, monkeypatch):
    """Engineering blocker (no blocker_kind/dependency_id) after a materialized return.

    The owner command uses a fresh intent at the same generation. The shared
    board transaction has a separate producer and must be tested independently.
    """
    before = store.load_snapshot(blocked_return)["state"]
    blocker, = before["blockers"]
    assert "blocker_kind" not in blocker and "dependency_id" not in blocker
    history = before["tasks"][0]["review_requeue_intent"]
    args = ["returned", "Resume after engineering block"]
    monkeypatch.setenv("AI_NAME", "Codex2")
    preflight = api.prepare_external_mutation_preflight("reopen", before["tasks"][0], args)
    with api.bound_external_mutation_preflight(preflight), transaction() as (state, _):
        api.command_reopen(state, args)
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(blocked_return)["state"]
    task = saved["tasks"][0]
    intent = api.task_review_requeue_record(task)
    assert task["status"] == "in_progress" and "waiting_for" not in task
    assert intent["status"] == "pending" and intent["intent_id"] != history["intent_id"]
    assert (task["owner"], task["reviewer"]) == ("Codex2", "Claude")
    assert saved["blockers"][0]["status"] == "resolved"
    assert task["generation"] == history["task_generation"]
    with pytest.raises(SystemExit, match="cannot reopen"):
        api.prepare_external_mutation_preflight("reopen", task, args)
    queued = assert_one_launch(blocked_return, monkeypatch)
    assert queued["review_requeue_intent_id"] == intent["intent_id"]
    assert queued["event_id"] != history["queue_event_id"]


# The shared supervisor is installed separately. Exercise its real board.commit
# against this checkout's TaskStore, never the running supervisor or its files.
RETURNS = [
    ("DEV-FIX-9A3336D32F423D60", 1, "evt-20261216T225927Z-342ca1cf", "2026-12-18T02:10:04Z"),
    ("INTRADAY-DAILY-RECONCILE-20261111-DEV-5", 1, "evt-20261217T063433Z-d47941fc", "2026-12-18T02:08:37Z"),
    ("INTRADAY-HOSTED-ACCEPTANCE-20261111-DEV-2", 2, "evt-20261216T231639Z-fbc1747d", "2026-12-18T02:08:31Z"),
]


def incident_task(case):
    key, generation, event_id, _ = case
    task = row(key, generation=generation, status="in_progress", owner="Antigravity2",
               reviewer="Codex", review_notes_zh=["Keep the original review findings"])
    stamp = datetime.fromisoformat(event_id.split("-")[1])
    intent = api.new_review_requeue_intent(key, generation, task["owner"], task["reviewer"],
                                           "Human/Ops", "CI failed", "2026-12-16T22:56:25Z")
    task["review_requeue_intent"] = dict(
        intent, status="materialized", queue_event_id=event_id, event_key="prior-" + event_id,
        materialized_at=stamp.isoformat().replace("+00:00", "Z"),
    )
    return task


def drain_outbox(_config):
    with transaction() as (state, _):
        return api.recover_status_activity_outbox(state)


def dispatch_fixture(journal):
    # Keep one healthy lane for the actual owner. Zero cooldown makes a
    # duplicate visible even when both planning passes run within one second.
    task, = store.load_snapshot(journal)["state"]["tasks"]
    owner = task["owner"]
    lane = owner.lower()
    config = {
        "paths": dict(status_file=str(api.STATUS_FILE), state_file=str(api.ORCHESTRATOR_STATE_FILE),
                      activity_log=str(api.LOG_FILE)),
        "task_state_store": dict(mode="authoritative", event_log=str(journal)),
        "agents": {lane: dict(id=lane, display_name=owner, provider=lane, max_parallel=2)},
        "providers": {lane: dict(delivery_mode={"Codex": "codex", "Codex2": "codex",
                                                "Antigravity": "antigravity",
                                                "Antigravity2": "antigravity"}[owner], account="fixture")},
        "ready_dispatcher": dict(enabled=True, max_concurrent_workers=2, max_dispatches_per_tick=2,
                                 max_concurrent_per_account={"fixture": 2}, worker_os_duplicate_guard=False,
                                 active_worker_statuses=["running"], owned_statuses=["in_progress"],
                                 dependency_done_statuses=["done"], unchanged_task_cooldown_seconds=0),
    }
    runtime = json.loads(api.ORCHESTRATOR_STATE_FILE.read_text())
    healthy = dict(state="healthy", valid_until="2999-01-01T00:00:00Z")
    runtime["delivery_health"] = dict(version=1, endpoints={lane: healthy}, accounts={"fixture": healthy})
    return config, runtime


def assert_stalled(journal, monkeypatch):
    import supervisor

    config, runtime = dispatch_fixture(journal)
    task, = supervisor.load_status(config)["tasks"]
    key = task["id"]
    assert task["status"] == "in_progress" and "waiting_for" not in task
    for _ in range(2):
        assert not supervisor.reconcile_review_requeue_materializations(config, runtime)
        status = supervisor.load_status(config)
        trace = supervisor.explain_dispatch_for_task(config, runtime, key, status=status, live_total=0)
        assert trace["agents"][task["owner"]]["first_blocking_gate"] == "review_requeue_already_materialized"
        assert not supervisor.build_dispatch_plan(config, runtime, status, [], live_total=0)["events"]
    with transaction() as (state, events):
        with pytest.raises(SystemExit, match="exclusive dependency wait"):
            api.resume_dispatch_dependency(state, key)
        assert not events
    monkeypatch.setenv("AI_NAME", task["owner"])
    with pytest.raises(SystemExit, match="cannot reopen"):
        api.prepare_external_mutation_preflight("reopen", task, [key, "Retry"])


def test_consumed_return_without_resume_evidence_stays_consumed(sandbox, monkeypatch):
    task = incident_task(RETURNS[0])
    task["last_update"] = RETURNS[0][-1]
    assert_stalled(sandbox(task), monkeypatch)


def materialize_return(journal, monkeypatch):
    """Keep the original queue record and deduplication key across the scope change."""
    import runtime_state
    import supervisor
    import watch_events

    config, runtime = dispatch_fixture(journal)
    plan = supervisor.build_dispatch_plan(config, runtime, supervisor.load_status(config), [], live_total=0)
    with monkeypatch.context() as clock:
        clock.setattr(watch_events, "utc_now", lambda: "2026-12-17T07:59:00Z")
        assert supervisor.reserve_dispatch_plan(config, runtime, plan)
    queued, = supervisor.queue_events(runtime)
    monkeypatch.setattr(supervisor, "sync_status_pipeline", drain_outbox)
    assert supervisor.reconcile_review_requeue_materializations(config, runtime)
    supervisor.finalize_queue_event_record(config, runtime, dict(queue_event_id=queued["event_id"]), "completed")
    runtime_state.save_runtime_state(config, runtime)
    assert not supervisor.reconcile_review_requeue_materializations(config, runtime)
    return queued


def engineering_board(monkeypatch, tmp_path, task, message, *, legacy=False):
    variable = "DEV_PLAN_LEGACY_BOARD_DIR" if legacy else "DEV_PLAN_BOARD_DIR"
    directory = os.getenv(variable)
    if not directory:
        pytest.skip(f"set {variable} to exercise the shared supervisor")
    # Both versions use unqualified imports. Run the reproducer in its own pytest invocation.
    if legacy and os.getenv("DEV_PLAN_BOARD_DIR"):
        pytest.fail("run the legacy adapter separately with DEV_PLAN_BOARD_DIR unset")
    monkeypatch.syspath_prepend(directory)
    monkeypatch.syspath_prepend(str(ROOT / ".orchestrator"))
    import board

    key = task["id"]
    with monkeypatch.context() as owner, transaction() as (state, _):
        owner.setenv("AI_NAME", task["owner"])
        owner.setattr(api, "iso_now", lambda: "2026-12-17T08:00:00Z")
        api.command_blocker(state, [key, message, task["reviewer"]])
        api.sync_all(state, refresh_views=False)
    before = api.load_state()
    cfg = dict(store="taskstore", root=str(api.STATUS_ROOT), actor="Orchestrator", state=str(tmp_path),
               live=os.environ["PANTHEON_LIVE_SUPERVISOR_CONFIG"], runtime=str(api.ORCHESTRATOR_STATE_FILE),
               scope="artifacts", work=str(api.STATUS_ROOT))
    return board, cfg, before


def engineering_resume(sandbox, monkeypatch, tmp_path, task, *, runtime=None, legacy=False):
    journal = sandbox(task, runtime=runtime)
    board, cfg, before = engineering_board(monkeypatch, tmp_path, task, "Waiting for the CI repair", legacy=legacy)
    from plan import digest, revision

    key = task["id"]
    expected = {key: revision(before, key)}
    proof = {"1-" + digest(before["blockers"][0])[:12]: "CI repair merged and verified"}
    plan = dict(id=key, next="Verify the original candidate", reason="Resume engineering",
                resume=True, cleared=proof)

    def commit(**changes):
        return board.commit(cfg, expected, [plan | changes])[key]

    return journal, commit


@pytest.mark.parametrize("case", ["current", "pre9057", "dev8", "legacy_missing_keys"])
def test_external_board_resumes_after_scope_revision(sandbox, monkeypatch, tmp_path, case):
    historical = case != "current"
    if historical:
        # In a disposable archive, place #9057's first-parent dev_plan.py
        # beside the current editor as pre_9057.py. Only the first edit uses it.
        previous = pytest.importorskip("rewrite.pre_9057")
        from rewrite import dev_plan

    task = row("scope-revision", generation=1, status="in_progress", owner="Codex", reviewer="Antigravity2",
               previous_delivery="previous-card", review_notes_zh=["Retain CI findings"])
    if case == "legacy_missing_keys":
        del task["brief"], task["generation"]
    task["review_requeue_intent"] = api.new_review_requeue_intent(
        task["id"], 1, task["owner"], task["reviewer"], "Human/Ops", "CI failed", "2026-12-17T07:58:00Z")
    journal = sandbox(task)
    original = materialize_return(journal, monkeypatch)
    board, cfg, before = engineering_board(monkeypatch, tmp_path, task, "Heartbeat test missing from scope")
    from plan import digest, revision

    key = task["id"]
    expected = {key: revision(before, key)}
    heartbeat = "services/research/tests/test_card_gate_evaluation_ready.py"
    edit = dict(id=key, next="Run the heartbeat test", reason="Admit omitted test", include=[heartbeat])
    if case in {"dev8", "legacy_missing_keys"}:
        edit["brief"] = "Include the heartbeat test in the candidate."
    with monkeypatch.context() as first:
        if historical:
            first.setattr(dev_plan, "apply_dev_plan", previous.apply_dev_plan)
            first.setattr(api, "iso_now", lambda: "2026-12-17T08:01:00Z")
        revised = board.commit(cfg, expected, [edit])[key]
    with pytest.raises(ValueError, match="stale plan"):
        board.commit(cfg, expected, [edit])
    updated = store.load_snapshot(journal)["state"]
    assert updated["tasks"] == [revised] and updated["blockers"] == before["blockers"]
    assert revised["generation"] == 2 and revised["status"] == "blocked"
    assert revised["artifacts"] == task["artifacts"] + [heartbeat]

    current = {key: revision(updated, key)}
    proof = {"1-" + digest(updated["blockers"][0])[:12]: "Heartbeat test added to scope"}
    resume = dict(id=key, next="Verify the original candidate", reason="Resume engineering",
                  resume=True, cleared=proof)
    blocked, = before["tasks"]
    receipt = blocked["review_requeue_intent"]
    if historical:
        assert revised["review_requeue_intent"] == receipt and receipt["task_generation"] == 1
        assert api.task_review_requeue_record(revised) is None
        history = api.load_logs()
        first_edit, = [e for e in history if e["type"] == "dev_plan_revised"]
        assert first_edit["expected_sha256"] == api.task_mutation_cas_digest(blocked)
        assert first_edit["result_sha256"] == api.task_mutation_cas_digest(revised)
        assert first_edit["changes"]["generation"] == [task.get("generation"), 2]
        if "brief" in edit:
            expected_brief = task.get("brief", "") + "\n\n[Dev engineering supplement]\n" + edit["brief"]
            assert first_edit["changes"]["brief"] == [task.get("brief"), expected_brief]
            assert revised["brief"] == expected_brief
        assert "review_requeue_intent" not in first_edit["changes"]
        with pytest.raises(ValueError, match="retain active or unverified return") as denial:
            board.commit(cfg, current, [resume])
        frames = [frame.name for frame in denial.traceback]
        assert "bind_return" in frames and "apply_dev_plan" not in frames
        assert store.load_snapshot(journal)["state"] == updated and api.load_logs() == history

        # A real engineering supplement enters apply_contract without resuming.
        supplement = dict(id=key, next="Verify the existing branch", reason="Clarify CI coverage",
                          brief="Rerun Research suite and shard 1 before independent review.")
        blocked = revised
        revised = board.commit(cfg, current, [supplement])[key]
        assert revised["brief"] == blocked["brief"] + "\n\n[Dev engineering supplement]\n" + supplement["brief"]
        assert revised["generation"] == 3 and revised["status"] == "blocked"
        assert "review_requeue_intent" not in revised
        with pytest.raises(ValueError, match="stale plan"):
            board.commit(cfg, current, [supplement])
        updated = store.load_snapshot(journal)["state"]
        assert updated["blockers"] == before["blockers"] and updated["tasks"] == [revised]
        current = {key: revision(updated, key)}
        with pytest.raises(ValueError, match="each current blocker"):
            board.commit(cfg, current, [resume | {"cleared": {"1-stale": "old blocker"}}])
        assert api.load_logs()[:len(history)] == history

    saved = board.commit(cfg, current, [resume])[key]
    after = store.load_snapshot(journal)
    assert after["state"]["tasks"] == [saved] and after["state"]["blockers"][0]["status"] == "resolved"
    assert saved["generation"] == revised["generation"] and saved["status"] == "in_progress"
    assert "waiting_for" not in saved and "review_requeue_intent" not in saved
    for field in ("owner", "reviewer", "previous_delivery", "review_notes_zh", "acceptance"):
        assert saved[field] == revised[field] == task[field]
    logs = api.load_logs()
    edits = [e for e in logs if e["type"] == "dev_plan_revised"]
    assert len(edits) == (2 if historical else 1)
    native = edits[-1]
    assert [e["review_requeue_intent"] for e in logs if e["type"] == "review_requeue_materialized"] == [receipt]
    assert receipt["status"] == "materialized" and receipt["intent_id"] == task["review_requeue_intent"]["intent_id"]
    assert receipt["queue_event_id"] == original["event_id"] and receipt["event_key"] == original["event_key"]
    assert blocked["review_requeue_intent"] == receipt and "review_requeue_intent" not in revised
    assert native["expected_sha256"] == api.task_mutation_cas_digest(blocked)
    assert native["changes"]["review_requeue_intent"] == [receipt, None]
    assert native["changes"]["generation"] == [blocked["generation"], revised["generation"]]
    assert native["result_sha256"] == api.task_mutation_cas_digest(revised)
    resumed, = [e for e in logs if e["type"] == "supervisor_plan_revised" and e.get("cleared")]
    assert resumed["cleared"] == proof and resumed["changes"]["status"] == ["blocked", "in_progress"]
    with pytest.raises(ValueError, match="stale plan"):
        board.commit(cfg, current, [resume])
    assert store.load_snapshot(journal) == after
    queued = assert_one_launch(journal, monkeypatch)
    assert heartbeat in queued["target_files"] and not queued.get("review_requeue_intent_id")
    assert queued["event_id"] != receipt["queue_event_id"] and queued["event_key"] != receipt["event_key"]


@pytest.mark.parametrize("case", RETURNS)
def test_legacy_board_reproduces_stalled_return(sandbox, monkeypatch, tmp_path, case):
    """Opt-in incident reproducer for the pre-fix board, revision a2841d8cb1ce."""
    task = incident_task(case)
    journal, commit = engineering_resume(sandbox, monkeypatch, tmp_path, task, legacy=True)
    import plan
    with monkeypatch.context() as clock:
        clock.setattr(api, "iso_now", lambda: case[-1])
        clock.setattr(plan, "time", SimpleNamespace(strftime=lambda *args: case[-1], gmtime=plan.time.gmtime))
        saved = commit()
    event, = [e for e in api.load_logs() if e["type"] == "supervisor_plan_revised"]
    assert event["ts"] == saved["last_update"] == case[-1] and event["cleared"]
    assert event["changes"]["status"] == ["blocked", "in_progress"]
    assert saved["review_requeue_intent"] == task["review_requeue_intent"]
    assert_stalled(journal, monkeypatch)


def assert_one_launch(journal, monkeypatch):
    """Real planner, reservation, persisted queue and consumer. Substitute a local child for the provider."""
    import runtime_state
    import supervisor

    config, runtime = dispatch_fixture(journal)
    task, = supervisor.load_status(config)["tasks"]
    key, generation = task["id"], task["generation"]
    results = []

    class LaunchClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 18, 9, 0, tzinfo=tz)

    config["worker_runtime"] = {"queue_lease_seconds": 300}

    def launch(_config, _runtime, request, *, queue_event_id, **kwargs):
        assert request.task_id == key and request.metadata["task_generation"] == generation
        # Read back the saved task from the isolated workspace in a fresh process.
        child = subprocess.run(
            [sys.executable, "-c",
             "import json, os, sys; t, = json.load(open('ai-status.json'))['tasks']; "
             "print(json.dumps([os.getpid(), sys.argv[1], t['id'], t['generation'], t['next']]))",
             queue_event_id],
            cwd=api.STATUS_ROOT, capture_output=True, text=True, check=True, timeout=10,
        )
        result = json.loads(child.stdout)
        results.append(result)
        return True, f"test-{result[0]}", {"auto_delivered": True}

    monkeypatch.setattr(supervisor, "prepare_worker_workspace", lambda *a, **kw: (True, None))
    monkeypatch.setattr(supervisor, "check_worker_tree_clean", lambda *a, **kw: (True, None))
    monkeypatch.setattr(supervisor, "start_worker_for_request", launch)
    monkeypatch.setattr(supervisor, "sync_dispatched_task_status", lambda *a, **kw: True)

    def plan():
        return supervisor.build_dispatch_plan(config, runtime, supervisor.load_status(config),
                                              supervisor.queue_events(runtime), live_total=0)

    initial = plan()
    assert len(initial["events"]) == 1
    prior = deepcopy(runtime["queue"]["events"])
    assert supervisor.reserve_dispatch_plan(config, runtime, initial)
    queued, = [e for e in supervisor.queue_events(runtime) if e["event_id"] not in prior]
    assert queued["task_generation"] == generation and queued["target_display_name"] == task["owner"]
    if api.task_review_requeue_record(task):
        monkeypatch.setattr(supervisor, "sync_status_pipeline", drain_outbox)
        assert supervisor.reconcile_review_requeue_materializations(config, runtime)
        receipt = api.task_review_requeue_record(supervisor.load_status(config)["tasks"][0])
        assert receipt["status"] == "materialized" and receipt["queue_event_id"] == queued["event_id"]
    for stage in ("queued", "started"):
        runtime_state.save_runtime_state(config, runtime)
        runtime = runtime_state.load_runtime_state(config)
        assert not plan()["events"]
        assert runtime["queue"]["events"][queued["event_id"]]["status"] == stage
        # The planner cursor can change independently of a queue append.
        before = deepcopy(runtime["queue"])
        supervisor.reserve_dispatch_plan(config, runtime, initial)
        assert runtime["queue"] == before
        with monkeypatch.context() as clock:
            clock.setattr(supervisor, "datetime", LaunchClock)
            supervisor.process_queue(config, runtime)
        records = runtime["queue"]["events"]
        assert {k: v for k, v in records.items() if k != queued["event_id"]} == prior
        record = records[queued["event_id"]]
        assert record["status"] == "started"
        assert record["lease_acquired_at"] == "2026-12-18T09:00:00Z"
        assert record["lease_expires_at"] == "2026-12-18T09:05:00Z"
        result, = results
        assert result[1:] == [queued["event_id"], key, generation, task["next"]]
        assert record["run_id"] == record["lease_owner"] == f"test-{result[0]}"
    print("isolated launch", record["lease_owner"], result)
    return queued


@pytest.mark.parametrize("case", [None, *RETURNS])
def test_external_board_resumes_once(sandbox, monkeypatch, tmp_path, case):
    task = incident_task(case or RETURNS[0])
    if case is None:
        del task["review_requeue_intent"]
    journal, commit = engineering_resume(sandbox, monkeypatch, tmp_path, task)
    saved = commit()
    after = store.load_snapshot(journal)
    assert after["state"]["tasks"] == [saved]
    assert saved["status"] == "in_progress" and "waiting_for" not in saved
    assert saved["review_notes_zh"] == task["review_notes_zh"]
    assert (saved["owner"], saved["reviewer"]) == (task["owner"], task["reviewer"])
    assert "review_requeue_intent" not in saved
    blocker, = after["state"]["blockers"]
    event, = [e for e in api.load_logs() if e["type"] == "supervisor_plan_revised"]
    assert blocker["status"] == "resolved" and list(event["cleared"].values()) == [blocker["resolution"]]
    assert event["changes"]["status"] == ["blocked", "in_progress"]
    if case:
        generation = task["generation"]
        assert event["changes"]["review_requeue_intent"] == [task["review_requeue_intent"], None]
        assert event["changes"]["generation"] == [generation, generation + 1]
        assert event["applied_generation"] == saved["generation"] == generation + 1
    else:
        assert saved["generation"] == task["generation"]
    with pytest.raises(ValueError, match="stale plan"):
        commit()
    assert store.load_snapshot(journal) == after
    queued = assert_one_launch(journal, monkeypatch)
    if case:
        old = task["review_requeue_intent"]
        assert queued["event_id"] != old["queue_event_id"] and queued["event_key"] != old["event_key"]
        assert not queued.get("review_requeue_intent_id")


@pytest.mark.parametrize("deny,reason", [
    ("lease", "active or unverified return"),
    ("queue", "active or unverified return"),
    ("review_decision_intent", "review decision pending"),
    ("manual_hold", "operator hold still active"),
    ("missing_proof", "active or unverified return"),
    ("stale_proof", "each current blocker"),
    ("pending", "active or unverified return"),
    ("scope", "active or unverified return|missing original scope request"),
    ("generation", "active or unverified return"),
    ("late_receipt", "active or unverified return"),
])
def test_external_board_refuses_unsafe_resume(sandbox, monkeypatch, tmp_path, deny, reason):
    task = incident_task(RETURNS[0])
    record = task["review_requeue_intent"]
    runtime, changes = {}, {}
    if deny == "lease":
        runtime["workers"] = {"run": dict(task_id=task["id"], status="running")}
    elif deny == "queue":
        runtime["queue"] = {"events": {"e": dict(status="queued", intent=dict(task_id=task["id"]))}}
    elif deny == "review_decision_intent":
        task[deny] = {"status": "pending"}
    elif deny == "manual_hold":
        task[deny] = True
    elif deny == "missing_proof":
        changes["cleared"] = {}
    elif deny == "stale_proof":
        changes["cleared"] = {"1-stale": "not this blocker"}
    elif deny == "pending":
        record["status"] = "pending"
        for field in ("queue_event_id", "event_key", "materialized_at"):
            del record[field]
        assert api.task_review_requeue_record(task) == record
    elif deny == "scope":
        changes["include"] = [MISSING_TEST]
    elif deny == "generation":
        task["generation"] += 1
    elif deny == "late_receipt":
        record["materialized_at"] = "2026-12-17T08:00:01Z"
    journal, commit = engineering_resume(sandbox, monkeypatch, tmp_path, task, runtime=runtime)
    files = (journal, store._head_path(journal), api.STATUS_FILE, api.LOG_FILE, api.ORCHESTRATOR_STATE_FILE)
    before = [p.read_bytes() for p in files]
    with pytest.raises(ValueError, match=reason):
        commit(**changes)
    assert [p.read_bytes() for p in files] == before


def scope(key, path):
    task = row(key, status="blocked", waiting_for="Human/Ops")
    request = dict(task_id=key, owner=task["owner"], task_generation=1, message="add coverage",
                   requested_artifacts=[path], status="open", created_at=api.iso_now(), waiting_for="Human/Ops")
    return task, request


BFF = "services/control-plane/bff"
TRADING = f"{BFF}/agora/trading_data"
CLEANUP = "scripts/cleanup_market_run_files.py"
CLEANUP_TEST = "scripts/test_cleanup_market_run_files.py"


def engineering_request(monkeypatch, original, additions):
    monkeypatch.setattr(api, "repository_local_path", lambda *a: api.STATUS_ROOT)
    task, issue = scope("consumer", additions[0])
    task["artifacts"] = original
    issue["requested_artifacts"] = additions
    for raw in original + additions:
        target = api.STATUS_ROOT / raw.removeprefix("pantheon:")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    return task, issue, {"artifacts": original + additions}


@pytest.mark.parametrize("original, additions, brief", [
    ([f"{BFF}/agora/trading_room/paper_book_readback.py"],
     [f"{BFF}/tests/test_agora_paper_book_readback.py"], "Verify readback"),
    ([f"pantheon:{TRADING}/factor_executor.py"],
     [f"{TRADING}/router.py", f"{TRADING}/test_trading_data.py"], "Unify cancellation"),
    (["src/market.py"], [CLEANUP, CLEANUP_TEST], f"Check `{CLEANUP}` and `{CLEANUP_TEST}`."),
], ids=["L02", "G03", "P10"])
def test_scoped_engineering_examples(sandbox, monkeypatch, original, additions, brief):
    task, issue, changes = engineering_request(monkeypatch, original, additions)
    task["brief"] = brief
    journal = sandbox(task, blockers=[issue])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        event, = events
        assert event["type"] == "dev_plan_revised"
        assert event["changes"]["artifacts"] == [original, changes["artifacts"]]
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    assert saved["tasks"][0]["artifacts"] == changes["artifacts"]
    assert saved["tasks"][0]["generation"] == 2
    assert saved["tasks"][0]["status"] == "in_progress"
    assert saved["blockers"][0]["status"] == "resolved"


@pytest.mark.parametrize("path", [
    f"{BFF}/auth/router.py", f"{BFF}/governance/policy.py", f"{BFF}/admin/test_users.py",
    f"{BFF}/capital/test_reader.py", f"{BFF}/deployment/test_config.py",
    f"{TRADING}/test_AUTH.py", f"{TRADING}/test_signing.py", f"{BFF}/oauth/test_read.py",
    f"{BFF}/tests/test_token.py", f"{BFF}/credentials/test_reader.py", f"{BFF}/test_rbac.py",
    f"{BFF}/test_permissions.py", f"{TRADING}/package.json", f"{TRADING}/conftest.py",
    f"{TRADING}/deploy.py", f"{TRADING}/Dockerfile", f"{TRADING}/setup.sh",
    f"{BFF}/agora/trading_room/router.py", "services/control-plane/persona/test_main.py",
    "services/control_plane/bff/test_read.py", "services/broker/test_main.py",
    "services/capital/test_main.py", "services/execution/test_main.py", "services/governance/test_main.py",
    "services/deployment/test_main.py", "services/dev-paper-principal-issuer/test_main.py",
    "services/runtime-manager/test_main.py", "services/paper_fleet_reconciler/test_main.py",
    "services/runtime_auth.py", "services/runtime_auth_extra.py", "services/service_token_file.py",
    "scripts/ai_status.py", "scripts/ai-status.sh", "scripts/human-ops-status.sh",
    "scripts/canonical-task-state-binding.sh", "scripts/git/task_start.sh", "scripts/git/test_files.py",
    "scripts/deploy_nonprod_vm.sh", "scripts/deploy_dev.py", "scripts/compensate_missing.py",
    "scripts/cross_repo_release_controller.py", "scripts/auto_deploy_dev_pair.py",
    "scripts/dev_environment_lease.py", "scripts/run_with_dev_environment_lease.sh",
    "scripts/disposable_container.py", "scripts/test_supervisor.py", "scripts/probe_bridge.py",
    "scripts/some_grant.py", "scripts/test_Secret.py", "scripts/test_dispatch.py",
    "scripts/seed_task_state_v2.py", "scripts/run.sh", "scripts/nested/cleanup.py",
    "scripts/run_ibkr_live_order_cancel.py", "scripts/run_broker_sandbox_order_smoke.py",
    "scripts/ci_docs_only_change.py", "scripts/dev_candidate_receipt.py", "scripts/dev_acceptance_stage.py",
    "services/broker/main.py", "services/control-plane/persona/main.py",
])
def test_scoped_controls_are_never_granted(sandbox, monkeypatch, path):
    task, issue, changes = engineering_request(monkeypatch, [f"{TRADING}/factor_executor.py"], [path])
    task["acceptance"] = [path]
    journal = sandbox(task, blockers=[issue])
    refused(journal, changes, resolve_scope=True)
    refused(journal, changes)


@pytest.mark.parametrize("path", [f"{BFF}/tests/test_reader.py", f"{TRADING}/router.py", CLEANUP, CLEANUP_TEST])
@pytest.mark.parametrize("case", ["background", "prose", "stale", "duplicate", "missing", "symlink"])
def test_expansion_needs_current_exact_request(sandbox, monkeypatch, case, path):
    task, issue, changes = engineering_request(monkeypatch, [f"{TRADING}/factor_executor.py"], [path])
    task["brief"] = issue["message"] = path
    if case == "prose":
        issue.pop("requested_artifacts")
    elif case == "stale":
        issue["task_generation"] = 2
    elif case == "duplicate":
        issue["requested_artifacts"] = [path, path]
    elif case in {"missing", "symlink"}:
        Path(path).unlink()
        if case == "symlink":
            Path(path).symlink_to(api.STATUS_ROOT / task["artifacts"][0])
    refused(sandbox(task, blockers=[issue]), changes, resolve_scope=case != "background")


@pytest.mark.parametrize("case", ["module", "acceptance", "import", "from", "reverse", "literal", "data"])
def test_script_ownership(sandbox, monkeypatch, case):
    original, path = (CLEANUP, CLEANUP_TEST) if case == "module" else ("src/reader.py", CLEANUP)
    if case == "data":
        original = "src/inputs.json"
    task, issue, changes = engineering_request(monkeypatch, ["pantheon:" + original], [path])
    if case == "acceptance":
        task["acceptance"] = [f"檢查「pantheon:{path}」"]
    elif case == "import":
        Path(original).write_text("import scripts.cleanup_market_run_files as cleanup")
    elif case == "from":
        Path(original).write_text("from scripts import cleanup_market_run_files as cleanup")
    elif case == "reverse":
        Path(path).write_text("from src.reader import run\nraise AssertionError('must not execute')")
    elif case == "literal":
        Path(original).write_text(f"tool = {path!r}")
    elif case == "data":
        Path(path).write_text(f"inputs = {original!r}")
    sandbox(task, blockers=[issue])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        assert state["tasks"][0]["artifacts"] == changes["artifacts"] and len(events) == 1


@pytest.mark.parametrize("case", ["foreign", "unrelated", "substring", "supplement", "comment", "dynamic",
                                  "symlink_source", "batch", "cross_directory", "audit"])
def test_unproven_scope_is_atomic(sandbox, monkeypatch, case):
    original = "src/reader.py"
    additions = ["scripts/unrelated_tool.py"]
    if case == "foreign":
        additions = [f"{BFF}/test_read.py"]
    elif case == "batch":
        additions = [CLEANUP, CLEANUP_TEST]
    elif case == "cross_directory":
        original = f"{BFF}/agora/trading_room/reader.py"
        additions = [f"{TRADING}/test_read.py", f"{TRADING}/router.py"]
    path = additions[0]
    task, issue, changes = engineering_request(monkeypatch, [original], additions)
    task["next"] = issue["message"] = path
    if case == "substring":
        task["brief"] = f"other/{path} {path}.bak execute-plans:{path}"
    elif case == "supplement":
        task["brief"] += "\n\n[Dev engineering supplement]\n" + path
    elif case == "comment":
        Path(original).write_text(f"# import scripts.unrelated_tool\n# {path}")
    elif case == "dynamic":
        Path(original).write_text(f"tool = f'{{prefix}}{path}'")
    elif case == "symlink_source":
        Path(original).unlink()
        Path("other.py").write_text(f"tool = {path!r}")
        Path(original).symlink_to(api.STATUS_ROOT / "other.py")
    elif case in {"batch", "audit"}:
        task["brief"] = path
    if case == "audit":
        def unavailable(event):
            raise OSError("fixture audit failure")
        monkeypatch.setattr(api, "append_log", unavailable)
    refused(sandbox(task, blockers=[issue]), changes, resolve_scope=True)


def config(tmp_path):
    return dict(store="taskstore", root=str(api.STATUS_ROOT), actor="Orchestrator", state=str(tmp_path),
                live=os.environ["PANTHEON_LIVE_SUPERVISOR_CONFIG"], runtime=str(api.ORCHESTRATOR_STATE_FILE),
                scope="artifacts", work=str(api.STATUS_ROOT))


def manager(monkeypatch):
    if not os.getenv("DEV_PLAN_BOARD_DIR"):
        pytest.skip("requires the installed development Supervisor adapter")
    monkeypatch.syspath_prepend(os.environ["DEV_PLAN_BOARD_DIR"])
    import board
    return board


@pytest.fixture(params=[9104, 9453])
def returned_scope(sandbox, monkeypatch, request):
    """A consumed return and one later owner request, with or without a formal PR review."""
    if request.param == 9453:
        key = "TW-CHIP-REFRESH-NONTRADING-DAY-CATCHUP-20261227-DEV-2"
        files = ["services/source_ingestion/tests/test_finmind_broker_backfill.py",
                 "services/source_ingestion/tests/test_taifex_openapi_response_forms.py"]
        reopened_by = "Codex2"
        task = row(key, owner="Antigravity", reviewer=reopened_by,
                   artifacts=["pantheon:services/source_ingestion/finmind_broker_backfill.py",
                              "pantheon:services/source_ingestion/connectors/taiwan_official.py"],
                   github_review_bridge=return_bridge(pr=9453, actor=reopened_by, head_branch=f"task/{key}"))
    else:
        key = "AGORA-PLATFORM-SOURCES-LOADER-20261221"
        files = ["services/source_ingestion/tests/test_reconcile_tolerates_newer_state.py",
                 "services/source_ingestion/tests/test_steady_tick_overhead.py"]
        reopened_by = "Human/Ops"
        task = row(key, artifacts=["pantheon:services/source_ingestion/controller_worker.py"])
    task["artifacts"].append(f"docs/deployment/evidence/{key}/evidence.json")
    task.update(generation=1, status="in_progress", target_repo="pantheon",
                review_notes_zh=["Retain earlier review findings"])
    task["review_requeue_intent"] = api.new_review_requeue_intent(
        key, 1, task["owner"], task["reviewer"], reopened_by, "CI failed", "2026-12-17T07:58:00Z")
    handoffs = [{"task_id": key, "from": actor, "to": recipient, "status": "done"}
                for actor, recipient in [(task["owner"], task["reviewer"]), (task["reviewer"], task["owner"])]]
    journal = sandbox(task, handoffs=handoffs)
    queued = materialize_return(journal, monkeypatch)
    monkeypatch.setattr(api, "repository_local_path", lambda *a: api.STATUS_ROOT)
    for path in files:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).touch()
    subprocess.run(["git", "add", "--", *files], check=True, timeout=10)
    with monkeypatch.context() as owner, transaction() as (state, _):
        owner.setenv("AI_NAME", task["owner"])
        owner.setattr(api, "iso_now", lambda: "2026-12-17T08:00:00Z")
        api.command_blocker(state, [key, "Need both tests", "Human/Ops", "artifact-contract", *files])
        api.sync_all(state, refresh_views=False)
    before = store.load_snapshot(journal)["state"]
    receipt = before["tasks"][0]["review_requeue_intent"]
    assert receipt["status"] == "materialized" and receipt["queue_event_id"] == queued["event_id"]
    issue, = before["blockers"]
    assert before["handoffs"] == handoffs and issue["requested_artifacts"] == files
    assert issue["task_generation"] == receipt["task_generation"] == 1
    return journal, before, files


def test_returned_scope_transaction(returned_scope, monkeypatch):
    journal, before, files = returned_scope
    source, = before["tasks"]
    history = api.load_logs()
    digest = api.task_mutation_cas_digest(source)
    changes = dict(artifacts=source["artifacts"] + files, next="Repair both tests")
    with transaction() as (state, events):
        revise(state, changes, expected_sha256=digest, resolve_scope=True)
        assert len(events) == 1
        api.sync_all(state, refresh_views=False)
    after = store.load_snapshot(journal)["state"]
    saved, = after["tasks"]
    expected = source | changes | dict(status="in_progress", generation=2, last_update=saved["last_update"])
    receipt = expected.pop("review_requeue_intent")
    expected.pop("waiting_for")
    assert saved == expected and after["handoffs"] == before["handoffs"]
    issue, = after["blockers"]
    assert issue == before["blockers"][0] | dict(status="resolved", resolved_at=issue["resolved_at"])
    logs = api.load_logs()
    assert logs[:-1] == history and logs[-1]["type"] == "dev_plan_revised"
    event = logs[-1]
    assert event["expected_sha256"] == digest and event["result_sha256"] == api.task_mutation_cas_digest(saved)
    assert event["changes"]["review_requeue_intent"] == [receipt, None]
    assert event["changes"]["generation"] == [1, 2]
    assert "github_review_bridge" not in event["changes"] and "scope_deliveries" not in event
    with pytest.raises(SystemExit, match="cannot done"):
        api.validate_task_lifecycle_transition(saved, "done")
    assert [e["review_requeue_intent"] for e in history if e["type"] == "review_requeue_materialized"] == [receipt]
    assert any(e["state"]["tasks"] == [source] for e in store.load_events(journal))
    refused(journal, changes, expected_sha256=digest, resolve_scope=True)
    queued = assert_one_launch(journal, monkeypatch)
    assert queued["task_generation"] == 2 and set(files) <= set(queued["target_files"])
    assert not queued.get("review_requeue_intent_id") and queued["event_key"] != receipt["event_key"]
    assert [e["type"] for e in api.load_logs()].count("dev_plan_revised") == 1


@pytest.mark.parametrize("deny", [
    "pending", "review_decision_intent", "operator_pause", "lease", "partial", "prose",
    "wrong_owner", "wrong_generation", "handoff", "second_blocker", "writer",
    "wrong_return_generation", "missing_generation", "cross_repo", "missing_file", "unrequested",
])
def test_returned_scope_refuses_unsafe_resume(returned_scope, sandbox, deny):
    _, before, files = returned_scope
    task, = before["tasks"]
    issue, = before["blockers"]
    receipt = task["review_requeue_intent"]
    runtime = {}
    if deny == "pending":
        receipt["status"] = "pending"
        for field in ("queue_event_id", "event_key", "materialized_at"):
            del receipt[field]
    elif deny == "review_decision_intent":
        task[deny] = {"nonce": "pending"}
    elif deny == "operator_pause":
        task[deny] = True
    elif deny == "lease":
        runtime["worker_worktrees"] = {"leases": {task["id"]: dict(task_id=task["id"], active=True)}}
    elif deny == "partial":
        files = files[:1]
    elif deny == "prose":
        issue["message"] = " ".join(issue.pop("requested_artifacts"))
    elif deny == "wrong_owner":
        receipt["owner"] = "Codex2"
    elif deny == "wrong_generation":
        issue["task_generation"] = 2
    elif deny == "wrong_return_generation":
        receipt["task_generation"] = 2
    elif deny == "missing_generation":
        del issue["task_generation"]
    elif deny == "cross_repo":
        files = [files[0], "execute-plans:src/test_extra.py"]
        issue["requested_artifacts"] = files
    elif deny == "missing_file":
        Path(files[-1]).unlink()
    elif deny == "unrequested":
        Path("test_extra.py").touch()
        files = [*files, "test_extra.py"]
    elif deny == "handoff":
        before["handoffs"][0]["status"] = "pending"
    elif deny == "second_blocker":
        before["blockers"].append(dict(issue, message="Separate decision"))
    elif deny == "writer":
        before["tasks"].append(row("peer", status="in_progress", artifacts=[files[-1]]))
    journal = sandbox(*before["tasks"], blockers=before["blockers"], handoffs=before["handoffs"], runtime=runtime)
    refused(journal, dict(artifacts=task["artifacts"] + files, next="Repair both tests"), resolve_scope=True)


@pytest.mark.parametrize("deny", [None, "unrequested"])
def test_external_board_returned_scope(returned_scope, monkeypatch, tmp_path, deny):
    journal, before, files = returned_scope
    before = attach_signed_source(monkeypatch, journal)
    board = manager(monkeypatch)
    from plan import digest, revision
    import recovery_evidence

    source, = before["tasks"]
    key = source["id"]
    assert recovery_evidence.historical(api, before, source)
    plan = dict(id=key, include=files, resume=True, next="Repair both tests", reason="Admit omitted tests",
                cleared={"1-" + digest(before["blockers"][0])[:12]: "Both requested tests verified"})
    expected = {key: revision(before, key)}
    reviewed = bool(source.get("github_review_bridge"))
    # Only the observed external adapters are expected to refuse nonempty include.
    adapter = hashlib.sha256(Path(recovery_evidence.__file__).read_bytes()).hexdigest()
    legacy = (legacy_return_adapter() if reviewed
              else adapter == "7c981622bb916875dcfb1d1a8521dc6ea8bdc8bbbc7ba215456a27a981553ea6")
    if legacy and deny:
        pytest.skip("legacy adapter refuses the legal request. Its denial is asserted by the case without an extra file")
    if legacy and reviewed:
        assert_board_return_denial(board, tmp_path, journal, before, expected, plan)
        return
    if legacy:
        history = api.load_logs()
        with pytest.raises(ValueError, match="retain active or unverified return") as denial:
            board.commit(config(tmp_path), expected, [plan])
        frames = [frame.name for frame in denial.traceback]
        assert "bind_return" in frames and "apply_dev_plan" not in frames
        assert store.load_snapshot(journal)["state"] == before and api.load_logs() == history
        return
    queued = assert_board_return_resume(board, tmp_path, monkeypatch, journal, before, expected, plan,
                                        added=files, deny=deny)
    if not deny:
        assert set(files) <= set(queued["target_files"])


@pytest.mark.parametrize("path", ["tests/test_previous.py", "docs/operations/storage-manifest.json"])
def test_requested_scope_transaction(sandbox, monkeypatch, tmp_path, path):
    task, issue = scope("consumer", path)
    prior = awaiting_hosted()
    if path not in prior["artifacts"]:
        prior["artifacts"].append(path)
    journal = sandbox(task, prior, blockers=[issue])
    monkeypatch.setattr(api, "repository_local_path", lambda *a: api.STATUS_ROOT)
    target = api.STATUS_ROOT / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()
    with transaction() as (state, events):
        revise(state, {"artifacts": task["artifacts"]+[path]}, resolve_scope=True)
        assert events[0]["type"] == "dev_plan_revised"
        assert events[0]["changes"]["status"] == ["blocked", "in_progress"]
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    assert saved["tasks"][1] == prior
    assert "waiting_for" not in saved["tasks"][0] and saved["blockers"][0]["status"] == "resolved"


@pytest.mark.parametrize("change", ["manual_hold", "operator_pause", "credential_gate", "product_decision",
                                    "different", "missing", "multiple", "live", "unmerged", "active"])
def test_scope_refuses_other_decisions(sandbox, monkeypatch, change):
    path = "tests/test_previous.py"
    task, issue = scope("consumer", path)
    prior = awaiting_hosted()
    issues = [issue]
    runtime = {}
    if change == "different":
        issue["requested_artifacts"] = ["tests/test_other.py"]
    elif change == "multiple":
        issues.append(dict(issue, message="needs approval"))
    elif change == "live":
        task["work_class"] = change
    elif change == "unmerged":
        prior.pop("integration_receipt")
    elif change == "active":
        runtime["queue"] = {"events": {"e": {"intent": {"task_id": prior["id"]}, "status": "queued"}}}
    elif change != "missing":
        task[change] = True
    journal = sandbox(task, prior, blockers=issues, runtime=runtime)
    monkeypatch.setattr(api, "repository_local_path", lambda *a: api.STATUS_ROOT)
    if change != "missing":
        (api.STATUS_ROOT / "tests").mkdir()
        (api.STATUS_ROOT / path).touch()
    before = store.load_snapshot(journal)
    with pytest.raises((ValueError, SystemExit)), transaction() as (state, events):
        revise(state, {"artifacts": task["artifacts"]+[path]}, resolve_scope=True)
    assert store.load_snapshot(journal) == before and not events


@pytest.mark.parametrize("original,path", [
    ("src/import.py", "tests/test_previous.py"),
    (f"{TRADING}/factor_executor.py", f"{TRADING}/router.py"),
    (CLEANUP_TEST, CLEANUP),
])
def test_manager_resumes_owner_request(sandbox, monkeypatch, tmp_path, original, path):
    board = manager(monkeypatch)
    from plan import digest, revision
    task = row("consumer", status="in_progress", artifacts=[original])
    journal = sandbox(task, awaiting_hosted())
    monkeypatch.setattr(api, "repository_local_path", lambda *a: api.STATUS_ROOT)
    for relative in (original, path):
        Path(relative).parent.mkdir(parents=True, exist_ok=True)
        Path(relative).touch()
    if original == CLEANUP_TEST:
        Path(original).write_text("from scripts import cleanup_market_run_files as cl")
    with monkeypatch.context() as owner, transaction() as (state, _):
        owner.setenv("AI_NAME", "Codex")
        api.command_blocker(state, ["consumer", "test missing", "Human/Ops", "artifact-contract", path])
        api.sync_all(state, refresh_views=False)
    before = api.load_state()
    plan = dict(id="consumer", include=[path], resume=True, next="Run test", reason="Scope repaired",
                cleared={"1-"+digest(before["blockers"][0])[:12]: "test scope verified"})
    board.commit(config(tmp_path), {"consumer":revision(before, "consumer")}, [plan])
    saved = store.load_snapshot(journal)["state"]
    assert saved["tasks"][0]["artifacts"] == [original, path]
    assert saved["tasks"][0]["status"] == "in_progress" and saved["blockers"][0]["status"] == "resolved"


def approved(monkeypatch, human=False):
    if human:
        # Archive indexing requires HEAD inside the disposable Git fixture.
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "archive fixture"], cwd=api.STATUS_ROOT, check=True)
    task = awaiting_hosted()
    task["artifacts"].append("acceptance/probes/round-trip")
    if human:
        task.update(owner="Human/Ops", status="review_approved")
        task.pop("waiting_for")
        task.pop("completion_tracks")
    events = [dict(task_id="prior", agent="Antigravity", type="review_approved",
                   review_binding=task["review_binding"], ts=api.iso_now())]
    api._github_review_bridge_module()
    import canonical_review_gate_ci as gate
    monkeypatch.setattr(api, "_activity_events_across_sources", lambda *a, **k: iter(events))
    monkeypatch.setattr(api, "_merged_commit", lambda root, head, *a, **k: (head, "c"*40))
    monkeypatch.setattr(api, "_task_commit_agents", lambda *a, **k: [("a"*40, task["owner"], api.iso_now())])
    monkeypatch.setattr(api, "run_git_command", lambda *a, **k: "https://github.com/ajoe734/pantheon.git")
    monkeypatch.setattr(gate, "review_proof_tag_exists", lambda **k: True)
    monkeypatch.setattr(gate, "inspect_proof_tag", lambda **k: SimpleNamespace(status="confirmed_absent"))
    proof = dict(run=11, attempt=2, stack="healthy", backend_sha="c"*40, frontend_sha="e"*40,
                 release_artifact=91, verdict_artifact=92, workflow_sha="d"*40, deployment_verdict="passed",
                 probes={"check:deployed-pair-identity":"passed", "probe:round-trip":"passed"})
    return task, proof, events


def apply(state, task, receipt):
    command = closeout.route(task)
    args = [task["id"], "Restore approved delivery"]
    if command == "resume_integration":
        proof = closeout.prepare(api, task, command, lambda _: receipt)
    else:
        proof = api.prepare_external_mutation_preflight(command, task, args)
    with api.bound_external_mutation_preflight(proof):
        getattr(api, "command_"+command)(state, args)


@pytest.mark.parametrize("human", [False, True])
def test_verified_closeout(sandbox, monkeypatch, human):
    task, receipt, _ = approved(monkeypatch, human)
    journal = sandbox(task)
    with transaction() as (state, events):
        apply(state, task, receipt)
        assert events[0]["actor"] == "Orchestrator"
        if not human:
            assert events[0]["receipt"]["run"] == 11 and events[-1]["type"] == "integration_resumed"
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    if human:
        assert not saved["tasks"] and api.load_archived_snapshot("prior")["task"]["status"] == "done"
    else:
        item = saved["tasks"][0]
        assert item["status"] == "review_approved" and item["owner"] == task["owner"]
        assert item["completion_tracks"]["hosted"]["status"] == "done"
        assert saved["handoffs"][-1]["to"] == item["owner"]


@pytest.mark.parametrize("human", [False, True])
@pytest.mark.parametrize("case", ["live", "manual_hold", "operator_hold", "operator_pause", "reopen",
                                  "tag", "same_family", "unlanded", "reviewer_authored_head", "staging"])
def test_reserved_closeout(sandbox, monkeypatch, human, case):
    task, receipt, events = approved(monkeypatch, human)
    if case == "live":
        task["work_class"] = "live"
    elif case == "staging":
        task["environment"] = "staging"
    elif case == "reopen":
        events.append(dict(events[0], type="reopen"))
    elif case == "tag":
        import canonical_review_gate_ci as gate
        monkeypatch.setattr(gate, "review_proof_tag_exists", lambda **k: False)
    elif case == "same_family":
        monkeypatch.setattr(api, "_task_commit_agents", lambda *a, **kw: [("a"*40, "Antigravity2", "")])
    elif case == "unlanded":
        task["integration_receipt"]["result"] = "unknown"
    else:
        task[case] = True
    journal = sandbox(task)
    before = store.load_snapshot(journal)
    with pytest.raises((ValueError, SystemExit, RuntimeError)), transaction() as (state, audit):
        apply(state, task, receipt)
    assert store.load_snapshot(journal) == before and not audit


def test_human_owner_cannot_bypass_hosted_wait(sandbox, monkeypatch):
    task, receipt, _ = approved(monkeypatch, True)
    task["completion_tracks"] = {"hosted": {"status": "external_wait"}}
    sandbox(task)
    with pytest.raises((ValueError, SystemExit)), transaction() as (state, events):
        apply(state, task, receipt)
    assert not events


@pytest.mark.parametrize("case", ["failed", "skipped", "missing", "unhealthy", "unbound"])
def test_deployment_receipt_refused(sandbox, monkeypatch, case):
    task, receipt, _ = approved(monkeypatch)
    if case == "unbound":
        task["artifacts"].pop()
    elif case == "unhealthy":
        receipt["stack"] = case
    elif case == "missing":
        receipt["probes"].pop("probe:round-trip")
    else:
        receipt["probes"]["probe:round-trip"] = case
    sandbox(task)
    with pytest.raises(ValueError), transaction() as (state, events):
        apply(state, task, receipt)
    assert not events


@pytest.mark.parametrize("human", [False, True])
def test_live_adapter_closeout(sandbox, monkeypatch, tmp_path, human):
    manager(monkeypatch)
    import merged_recovery
    task, receipt, _ = approved(monkeypatch, human)
    sandbox(task)
    monkeypatch.setattr(merged_recovery.evidence, "verified_dev_deployment", lambda *a: receipt)
    result = merged_recovery.poll_taskstore(config(tmp_path), api.load_state(), {"workers":{}}, lambda: None)
    assert result["prior"]["status"] == ("done" if human else "review_approved"), result


# ---------------------------------------------------------------------------
# WP-U3: Registered execute-plans Dev repository support
# ---------------------------------------------------------------------------

def _enable_execute_plans(tmp_path, *, default_branch="dev", registered=True, repo_slug="ajoe734/execute-plans"):
    fe_root = tmp_path / "execute-plans"
    fe_root.mkdir(exist_ok=True)
    path = api._live_supervisor_config_path()
    cfg = json.loads(path.read_text())
    repos = {"pantheon": {"repo": "ajoe734/pantheon", "local_path": str(api.STATUS_ROOT), "default_branch": "dev"}}
    if registered:
        repos["execute_plans"] = {
            "repo": repo_slug,
            "local_path": str(fe_root),
            "default_branch": default_branch,
        }
    cfg["coordination"] = {"repositories": repos}
    path.write_text(json.dumps(cfg))
    return fe_root


def _fe_scope_fixture(tmp_path, original, additions, *, brief="Extend plugin runtime", acceptance=None,
                      requested=None, bridge=None, **task_overrides):
    fe_root = _enable_execute_plans(tmp_path)
    for raw in original + additions:
        rel = raw.removeprefix("execute-plans:")
        if rel.startswith("pantheon:") or rel.startswith("pantheon/") or rel.startswith("frontend-checkout:"):
            continue
        if rel.startswith("execute-plans/"):
            rel = rel.removeprefix("execute-plans/")
        target = fe_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    task = row(
        "FE-PLUGIN-120",
        status="blocked",
        waiting_for="Human/Ops",
        target_repo="execute-plans",
        artifacts=list(original),
        brief=brief,
        acceptance=acceptance if acceptance is not None else ["preserve plugin contract"],
        **task_overrides,
    )
    if bridge is not None:
        task["github_review_bridge"] = bridge
    issue = dict(
        task_id=task["id"],
        owner=task["owner"],
        task_generation=task.get("generation", 1),
        message="request frontend scope files",
        requested_artifacts=list(additions) if requested is None else list(requested),
        status="open",
        created_at=api.iso_now(),
        waiting_for="Human/Ops",
    )
    return fe_root, task, issue, {"artifacts": list(original) + list(additions)}


def _anchor_bridge(task_id="anchor-task", *, repo="ajoe734/pantheon", decision="anchor",
                   pr=9107, pr_key="pr", head_sha="a" * 40, base="dev", head_branch=None, **extra):
    bridge = {
        "repository": repo,
        "base": base,
        "head_branch": head_branch if head_branch is not None else f"task/{task_id}",
        pr_key: pr,
    }
    if decision is not None:
        bridge["decision"] = decision
    if head_sha is not None:
        bridge["head_sha"] = head_sha
    bridge.update(extra)
    return bridge


@pytest.mark.parametrize("original, additions, requested", [
    (["execute-plans:src/widgets/view.ts"], ["execute-plans:docs/contracts/widget.json"], None),
    (["execute-plans:src/a.ts"], ["execute-plans:src/widgets/catalog.ts"], None),
    (["execute-plans:src/a.ts"], ["execute-plans:e2e/nested/view.spec.ts"], None),
    (
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        ["execute-plans:src/agora/plugins/PluginRuntime.ts", "execute-plans:src/agora/plugins/catalog.ts"],
        None,
    ),
    (
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        ["execute-plans:src/agora/plugins/PluginRuntime.test.tsx", "execute-plans:src/agora/plugins/__tests__/loader.test.ts"],
        ["src/agora/plugins/PluginRuntime.test.tsx", "src/agora/plugins/__tests__/loader.test.ts"],
    ),
    (
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        ["src/agora/plugins/PluginRuntime.ts"],
        ["execute-plans:src/agora/plugins/PluginRuntime.ts"],
    ),
    (
        ["execute-plans:e2e/existing.spec.ts"],
        ["execute-plans:e2e/agora-winner-branch-hosted.spec.ts"],
        None,
    ),
], ids=["contract","same-repo-source","nested-e2e","plugins-prefixed", "tests-bare-request", "bare-add-prefixed-request", "e2e-existing"])
def test_execute_plans_scope_request_positive(sandbox, tmp_path, original, additions, requested):
    sandbox()
    _, task, issue, changes = _fe_scope_fixture(tmp_path, original, additions, requested=requested)
    journal = sandbox(task, blockers=[issue])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        event, = events
        assert event["type"] == "dev_plan_revised"
        assert event["changes"]["artifacts"] == [original, changes["artifacts"]]
        assert event["changes"]["status"] == ["blocked", "in_progress"]
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    assert saved["tasks"][0]["artifacts"] == changes["artifacts"]
    assert saved["tasks"][0]["generation"] == 2
    assert saved["tasks"][0]["status"] == "in_progress"
    assert "waiting_for" not in saved["tasks"][0]
    assert saved["blockers"][0]["status"] == "resolved"


@pytest.mark.parametrize("field", ["brief", "acceptance"])
def test_execute_plans_e2e_allowed_when_named_in_original_contract(sandbox, tmp_path, field):
    sandbox()
    e2e = "e2e/plugins-smoke.spec.ts"
    kwargs = {field: f"Run execute-plans:{e2e} after update." if field == "brief" else [f"Verify {e2e}"]}
    _, task, issue, changes = _fe_scope_fixture(
        tmp_path,
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        [f"execute-plans:{e2e}"],
        **kwargs,
    )
    journal = sandbox(task, blockers=[issue])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        assert len(events) == 1
        api.sync_all(state, refresh_views=False)
    assert store.load_snapshot(journal)["state"]["tasks"][0]["artifacts"] == changes["artifacts"]


def test_execute_plans_background_revision_and_cross_repo_dep(sandbox, tmp_path):
    sandbox()
    _enable_execute_plans(tmp_path)
    fe_task = row("FE-1", target_repo="execute-plans", project="execute-plans",
                  artifacts=["execute-plans:src/agora/plugins/loaderMap.generated.ts"])
    be_task = row("BE-1", target_repo="pantheon", artifacts=["services/search/filter.py"])
    journal = sandbox(fe_task, be_task)
    with transaction() as (state, events):
        revise(state, {"brief": "Align with BE contract", "next": "check schema", "depends_on": ["BE-1"]})
        assert len(events) == 1
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]["tasks"][0]
    assert saved["depends_on"] == ["BE-1"] and saved["next"] == "check schema"
    assert saved["brief"].endswith("Align with BE contract") and saved["generation"] == 2

    # Background file addition to execute-plans is strictly forbidden.
    refused(journal, {"artifacts": fe_task["artifacts"] + ["execute-plans:src/agora/plugins/PluginRuntime.ts"]})


def test_execute_plans_admitted_bridge_plan(sandbox, monkeypatch, tmp_path):
    from development_bridge import dev_bridge_dispatcher as dispatcher
    from development_bridge import dev_bridge_signer as signer
    from development_bridge.dev_bridge_models import DevTaskPacket, TaskDispatchRecord

    sandbox()
    _enable_execute_plans(tmp_path)
    packet = DevTaskPacket(
        packetId="fe-bridge", emittedAt=api.iso_now(), workClass="functional", mode="dev",
        actor={"id": "fixture-source", "capabilities": ["assistant.dev.dispatch"]},
        sourceConversationId="isolated", sourceTurnIds=["source"],
        documents=[{"path": "docs/fe.md", "sourceRefs": ["fe"]}],
        tasks=[dict(id="fe-src", owner="Codex", reviewer="Antigravity", title="Update FE plugin",
                    targetRepo="execute-plans",
                    artifacts=["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
                    acceptance=["preserve contract"], summary="FE", phase="Development")],
        constraints={"allowedRepos": ["execute-plans"], "requiresBranchPrMerge": True, "noDirectShellFromWeb": True},
    )
    keys = {"fixture": os.urandom(32)}
    signed = signer.sign_packet(packet, key_id="fixture", key_store=keys)
    monkeypatch.setenv(signer.PUBLIC_KEYS_ENV, signer.public_key_environment(keys))
    state = api.default_state() | {"tasks": [], "blockers": [], "handoffs": []}
    batch = dispatcher._materialization_batch_payload(signed)
    api.verify_signed_dev_bridge_packet(batch, state=state)
    with api.buffer_activity_events():
        api.run_dev_bridge_materialize_batch(state, batch, commands={"assign": api.command_assign})
    provenance = dispatcher._admission_provenance(signed)
    del provenance["work_class"], provenance["operator_authorization_required"]
    records = [TaskDispatchRecord(taskId=t.id, owner=t.owner, reviewer=t.reviewer)
               .model_dump(mode="json", by_alias=True) for t in signed.tasks]
    dispatcher.persist_admission_record(
        repo_root=str(api.STATUS_ROOT), packet_id=signed.packet_id,
        packet_digest=signer.packet_digest(signed), admitted_at=api.iso_now(),
        dispatch_records=records, **provenance,
    )
    task = state["tasks"][0]
    journal = sandbox(task)
    with transaction() as (st, events):
        revise(st, {"next": "verify plugin catalog"})
        assert len(events) == 1
        api.sync_all(st, refresh_views=False)
    assert store.load_snapshot(journal)["state"]["tasks"][0]["next"] == "verify plugin catalog"


@pytest.mark.parametrize("path", [
    ".github/workflows/pfg-agora-journey-e2e-hosted-acceptance.yml",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "vite.config.ts",
    "tsconfig.json",
    "tsconfig.app.json",
    ".env",
    ".env.local",
    "src/agora/plugins/auth.ts",
    "src/agora/plugins/tokenStore.ts",
    "src/agora/plugins/deployConfig.ts",
    "e2e/deploy-check.spec.ts",
    "e2e/auth.spec.ts",
    "Dockerfile",
    "crawl_final.mjs",
    "ops/release.sh",
    "docs/.internal/build.json",
])
def test_execute_plans_protected_paths(sandbox, tmp_path, path):
    sandbox()
    _, task, issue, changes = _fe_scope_fixture(
        tmp_path,
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        [f"execute-plans:{path}"],
    )
    journal = sandbox(task, blockers=[issue])
    refused(journal, changes, resolve_scope=True)
    refused(journal, changes)


@pytest.mark.parametrize("case", [
    "fe_add_pantheon_colon",
    "fe_add_pantheon_slash",
    "fe_no_target_repo_mix",
    "pantheon_add_fe",
    "fe_alias_frontend_checkout",
    "fe_alias_slash",
    "fe_duplicate_rel",
])
def test_cross_repo_mixing_and_aliases_refused(sandbox, tmp_path, case):
    sandbox()
    fe_root = _enable_execute_plans(tmp_path)
    (fe_root / "src/agora/plugins").mkdir(parents=True, exist_ok=True)
    (fe_root / "src/agora/plugins/loaderMap.generated.ts").touch()
    (fe_root / "src/agora/plugins/PluginRuntime.ts").touch()
    (api.STATUS_ROOT / "services").mkdir(parents=True, exist_ok=True)
    (api.STATUS_ROOT / "services/foo.py").touch()

    if case == "pantheon_add_fe":
        task = row("P-1", status="blocked", waiting_for="Human/Ops", target_repo="pantheon",
                   artifacts=["services/foo.py"])
        add = "execute-plans:src/agora/plugins/PluginRuntime.ts"
    elif case == "fe_no_target_repo_mix":
        task = row("FE-MIX", status="blocked", waiting_for="Human/Ops",
                   artifacts=["execute-plans:src/agora/plugins/loaderMap.generated.ts"])
        add = "pantheon:services/foo.py"
    else:
        task = row("FE-MIX", status="blocked", waiting_for="Human/Ops", target_repo="execute-plans",
                   artifacts=["execute-plans:src/agora/plugins/loaderMap.generated.ts"])
        add = {
            "fe_add_pantheon_colon": "pantheon:services/foo.py",
            "fe_add_pantheon_slash": "pantheon/services/foo.py",
            "fe_alias_frontend_checkout": "frontend-checkout:src/agora/plugins/PluginRuntime.ts",
            "fe_alias_slash": "execute-plans/src/agora/plugins/PluginRuntime.ts",
            "fe_duplicate_rel": "src/agora/plugins/loaderMap.generated.ts",
        }[case]
    issue = dict(task_id=task["id"], owner=task["owner"], task_generation=1, message=add,
                 requested_artifacts=[add], status="open", created_at=api.iso_now(), waiting_for="Human/Ops")
    journal = sandbox(task, blockers=[issue])
    refused(journal, {"artifacts": task["artifacts"] + [add]}, resolve_scope=True)


@pytest.mark.parametrize("case", [
    "unregistered", "non_dev_branch", "staging_env", "main_target_branch",
    "lean_engine", "prose_only", "missing_file", "symlink_file", "symlink_source",
])
def test_execute_plans_registration_and_file_integrity_refused(sandbox, tmp_path, case):
    sandbox()
    original = ["execute-plans:src/agora/plugins/loaderMap.generated.ts"]
    additions = ["execute-plans:src/agora/plugins/PluginRuntime.ts"]
    fe_root, task, issue, changes = _fe_scope_fixture(tmp_path, original, additions)
    if case == "unregistered":
        _enable_execute_plans(tmp_path, registered=False)
    elif case == "non_dev_branch":
        _enable_execute_plans(tmp_path, default_branch="main")
    elif case == "staging_env":
        task["environment"] = "staging"
    elif case == "main_target_branch":
        task["target_branch"] = "main"
    elif case == "lean_engine":
        task["target_repo"] = "lean_engine"
    elif case == "prose_only":
        issue.pop("requested_artifacts")
        issue["message"] = additions[0]
    elif case == "missing_file":
        (fe_root / "src/agora/plugins/PluginRuntime.ts").unlink()
    elif case == "symlink_file":
        target = fe_root / "src/agora/plugins/PluginRuntime.ts"
        target.unlink()
        target.symlink_to(fe_root / "src/agora/plugins/loaderMap.generated.ts")
    elif case == "symlink_source":
        src = fe_root / "src/agora/plugins/loaderMap.generated.ts"
        other = fe_root / "src/agora/plugins/real.ts"
        other.touch()
        src.unlink()
        src.symlink_to(other)
    journal = sandbox(task, blockers=[issue])
    refused(journal, changes, resolve_scope=True)


# ---------------------------------------------------------------------------
# WP-U4: Anchor / WIP PR scope expansion with immutable github_review_bridge
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("decision, pr_key", [
    ("anchor", "pr"),
    ("wip", "pr"),
    (None, "pr"),
    ("anchor", "pr_number"),
])
def test_anchor_pr_scope_request_positive(sandbox, monkeypatch, decision, pr_key):
    original = [f"{TRADING}/factor_executor.py"]
    additions = [f"{TRADING}/router.py"]
    task, issue, changes = engineering_request(monkeypatch, original, additions)
    bridge = _anchor_bridge(task["id"], decision=decision, pr_key=pr_key)
    task["github_review_bridge"] = deepcopy(bridge)
    journal = sandbox(task, blockers=[issue])
    digest = api.task_mutation_cas_digest(task)
    with transaction() as (state, events):
        revise(state, changes, expected_sha256=digest, resolve_scope=True)
        event, = events
        assert event["type"] == "dev_plan_revised"
        assert "github_review_bridge" not in event["changes"]
        assert event["changes"]["status"] == ["blocked", "in_progress"]
        assert event["changes"]["artifacts"] == [original, changes["artifacts"]]
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    assert saved["tasks"][0]["github_review_bridge"] == bridge
    assert saved["tasks"][0]["generation"] == 2
    assert saved["tasks"][0]["status"] == "in_progress"
    assert "waiting_for" not in saved["tasks"][0]
    assert saved["blockers"][0]["status"] == "resolved"
    refused(journal, {"next": "stale"}, expected_sha256=digest, resolve_scope=True)


def test_execute_plans_anchor_pr_scope_request_positive(sandbox, tmp_path):
    sandbox()
    original = ["execute-plans:src/agora/plugins/loaderMap.generated.ts"]
    additions = [
        "execute-plans:src/agora/plugins/PluginRuntime.ts",
        "execute-plans:src/agora/plugins/catalog.ts",
    ]
    bridge = _anchor_bridge("FE-PLUGIN-120", repo="ajoe734/execute-plans", pr=1247, decision="anchor")
    _, task, issue, changes = _fe_scope_fixture(tmp_path, original, additions, bridge=deepcopy(bridge))
    journal = sandbox(task, blockers=[issue])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        event, = events
        assert "github_review_bridge" not in event["changes"]
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]["tasks"][0]
    assert saved["github_review_bridge"] == bridge
    assert saved["artifacts"] == changes["artifacts"]
    assert saved["generation"] == 2
    assert saved["status"] == "in_progress"


def test_anchor_pr_background_edit_refused(sandbox, monkeypatch):
    task, issue, changes = engineering_request(
        monkeypatch, [f"{TRADING}/factor_executor.py"], [f"{TRADING}/router.py"]
    )
    task["github_review_bridge"] = _anchor_bridge(task["id"])
    journal = sandbox(task, blockers=[issue])
    refused(journal, changes, resolve_scope=False)
    refused(journal, {"next": "background note"}, resolve_scope=False)


@pytest.mark.parametrize("field,value", [
    ("review_decision_intent", {"nonce": "pending"}),
    ("integration_receipt", {"result": "landed"}),
    ("review_binding", {"pr": 9107}),
    ("delivery_binding", {"pr": 9107}),
    ("approved_head", "b" * 40),
    ("review_file", "evidence.json"),
    ("manual_hold", True),
    ("operator_hold", True),
])
def test_anchor_pr_rejects_reserved_state(sandbox, monkeypatch, field, value):
    task, issue, changes = engineering_request(
        monkeypatch, [f"{TRADING}/factor_executor.py"], [f"{TRADING}/router.py"]
    )
    task["github_review_bridge"] = _anchor_bridge(task["id"])
    task[field] = value
    journal = sandbox(task, blockers=[issue])
    refused(journal, changes, resolve_scope=True)


@pytest.mark.parametrize("bad_bridge, waiting_for, status", [
    (_anchor_bridge("consumer", decision="approve"), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", decision="reopen"), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", mode="pull_request_review"), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", github_review_id=51), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", review_proof_ref="refs/tags/pantheon-review/approve/" + "a" * 40), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", intent_nonce="deadbeef"), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", repo="ajoe734/execute-plans"), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", head_branch="task/other"), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", base="master"), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", head_sha="not-a-sha"), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", pr=0), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", pr=True), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer", pr=None), "Human/Ops", "blocked"),
    (_anchor_bridge("consumer"), "Codex", "blocked"),
    (_anchor_bridge("consumer"), "Human/Ops", "todo"),
])
def test_anchor_pr_rejects_invalid_bridge_or_wait(sandbox, monkeypatch, bad_bridge, waiting_for, status):
    task, issue, changes = engineering_request(
        monkeypatch, [f"{TRADING}/factor_executor.py"], [f"{TRADING}/router.py"]
    )
    task["github_review_bridge"] = bad_bridge
    task["waiting_for"] = waiting_for
    task["status"] = status
    issue["waiting_for"] = waiting_for
    journal = sandbox(task, blockers=[issue])
    refused(journal, changes, resolve_scope=True)


def test_external_board_anchor_pr_scope_request(sandbox, monkeypatch, tmp_path):
    board = manager(monkeypatch)
    from plan import digest, revision

    original = [f"{TRADING}/factor_executor.py"]
    addition = f"{TRADING}/router.py"
    task, _, _ = engineering_request(monkeypatch, original, [addition])
    task["status"] = "in_progress"
    task.pop("waiting_for", None)
    bridge = _anchor_bridge(task["id"], decision="anchor", pr=9107)
    task["github_review_bridge"] = deepcopy(bridge)
    journal = sandbox(task)
    live_path = api._live_supervisor_config_path()
    live_cfg = json.loads(live_path.read_text())
    live_cfg["branch_workflow"]["task_branch_prefix"] = "task/"
    live_path.write_text(json.dumps(live_cfg))
    with monkeypatch.context() as owner, transaction() as (state, _):
        owner.setenv("AI_NAME", task["owner"])
        api.command_blocker(state, [task["id"], "need router", "Human/Ops", "artifact-contract", addition])
        api.sync_all(state, refresh_views=False)
    before = api.load_state()
    plan = dict(
        id=task["id"], include=[addition], resume=True, next="Update router",
        reason="Anchor PR scope request",
        cleared={"1-" + digest(before["blockers"][0])[:12]: "verified router sibling"},
    )
    result = board.commit(config(tmp_path), {task["id"]: revision(before, task["id"])}, [plan])
    saved = store.load_snapshot(journal)["state"]
    assert result[task["id"]] == saved["tasks"][0]
    assert saved["tasks"][0]["github_review_bridge"] == bridge
    assert saved["tasks"][0]["artifacts"] == original + [addition]
    assert saved["tasks"][0]["status"] == "in_progress"
    assert saved["tasks"][0]["generation"] == 2
    assert saved["blockers"][0]["status"] == "resolved"


@pytest.mark.parametrize("mixed_artifacts", [
    ["execute-plans:src/agora/plugins/catalog.ts", "pantheon:services/example.py"],
    ["execute-plans:src/agora/plugins/catalog.ts", "pantheon/services/example.py"],
    ["execute-plans:src/agora/plugins/catalog.ts", "services/example.py"],
], ids=["colon-pantheon", "slash-pantheon", "bare-pantheon"])
def test_mixed_repo_task_without_target_repo_refused(sandbox, tmp_path, mixed_artifacts):
    sandbox()
    fe_root = _enable_execute_plans(tmp_path)
    (fe_root / "src/agora/plugins").mkdir(parents=True, exist_ok=True)
    (fe_root / "src/agora/plugins/catalog.ts").touch()
    (fe_root / "src/agora/plugins/PluginRuntime.ts").touch()
    (api.STATUS_ROOT / "services").mkdir(parents=True, exist_ok=True)
    (api.STATUS_ROOT / "services/example.py").touch()

    mixed = row("FE-MIXED", status="blocked", waiting_for="Human/Ops", artifacts=list(mixed_artifacts))
    addition = "execute-plans:src/agora/plugins/PluginRuntime.ts"
    issue = dict(
        task_id=mixed["id"], owner=mixed["owner"], task_generation=1,
        message="request plugin runtime", requested_artifacts=[addition],
        status="open", created_at=api.iso_now(), waiting_for="Human/Ops",
    )
    journal = sandbox(mixed, blockers=[issue])
    refused(journal, {"next": "next-only edit"})
    refused(journal, {"brief": "brief-only edit"})
    refused(journal, {"artifacts": ["execute-plans:src/agora/plugins/catalog.ts"]})
    refused(journal, {"artifacts": list(mixed_artifacts) + [addition]}, resolve_scope=True)


@pytest.mark.parametrize("consumer_repo, consumer_artifacts", [
    ("pantheon", ["services/search/filter.py"]),
    ("execute-plans", ["execute-plans:src/agora/plugins/loaderMap.generated.ts"]),
], ids=["pantheon-consumer", "fe-consumer"])
@pytest.mark.parametrize("mixed_artifacts", [
    ["execute-plans:src/agora/plugins/catalog.ts", "pantheon:services/example.py"],
    ["execute-plans:src/agora/plugins/catalog.ts", "services/example.py"],
], ids=["prefixed-mixed", "bare-mixed"])
def test_adding_mixed_repo_dependency_without_target_repo_refused(
    sandbox, tmp_path, consumer_repo, consumer_artifacts, mixed_artifacts
):
    sandbox()
    _enable_execute_plans(tmp_path)
    consumer = row("consumer", target_repo=consumer_repo, artifacts=list(consumer_artifacts))
    mixed = row("FE-MIXED-DEP", artifacts=list(mixed_artifacts))
    journal = sandbox(consumer, mixed)
    refused(journal, {"depends_on": [mixed["id"]]})


@pytest.mark.parametrize("addition, peer_artifact", [
    ("src/agora/plugins/catalog.ts", None),
    ("src/agora/plugins/catalog.ts", "execute-plans:src/agora/plugins/catalog.ts"),
    ("execute-plans:src/agora/plugins/catalog.ts", "execute-plans:src/agora/plugins/catalog.ts"),
    ("execute-plans:src/agora/plugins/catalog.ts", "execute_plans:src/agora/plugins/catalog.ts"),
], ids=[
    "bare-no-peer",
    "bare-with-hyphen-peer",
    "prefixed-with-hyphen-peer",
    "prefixed-with-underscore-peer",
])
def test_inferred_fe_task_bare_addition_and_writer_conflicts_refused(
    sandbox, tmp_path, addition, peer_artifact
):
    sandbox()
    fe_root = _enable_execute_plans(tmp_path)
    (fe_root / "src/agora/plugins").mkdir(parents=True, exist_ok=True)
    (fe_root / "src/agora/plugins/loaderMap.generated.ts").touch()
    (fe_root / "src/agora/plugins/catalog.ts").touch()
    task = row(
        "FE-INFERRED", status="blocked", waiting_for="Human/Ops",
        artifacts=["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
    )
    issue = dict(
        task_id=task["id"], owner=task["owner"], task_generation=1,
        message="request catalog", requested_artifacts=[addition],
        status="open", created_at=api.iso_now(), waiting_for="Human/Ops",
    )
    rows = [task]
    if peer_artifact is not None:
        rows.append(row("FE-PEER", status="in_progress", artifacts=[peer_artifact]))
    journal = sandbox(*rows, blockers=[issue])
    refused(journal, {"artifacts": task["artifacts"] + [addition]}, resolve_scope=True)


def test_inferred_fe_task_prefixed_addition_positive(sandbox, tmp_path):
    sandbox()
    fe_root = _enable_execute_plans(tmp_path)
    (fe_root / "src/agora/plugins").mkdir(parents=True, exist_ok=True)
    (fe_root / "src/agora/plugins/loaderMap.generated.ts").touch()
    (fe_root / "src/agora/plugins/catalog.ts").touch()
    addition = "execute-plans:src/agora/plugins/catalog.ts"
    task = row(
        "FE-INFERRED", status="blocked", waiting_for="Human/Ops",
        artifacts=["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
    )
    issue = dict(
        task_id=task["id"], owner=task["owner"], task_generation=1,
        message="request catalog", requested_artifacts=[addition],
        status="open", created_at=api.iso_now(), waiting_for="Human/Ops",
    )
    journal = sandbox(task, blockers=[issue])
    with transaction() as (state, events):
        revise(state, {"artifacts": task["artifacts"] + [addition]}, resolve_scope=True)
        assert len(events) == 1
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    assert saved["tasks"][0]["generation"] == 2
    assert saved["tasks"][0]["status"] == "in_progress"
    assert saved["blockers"][0]["status"] == "resolved"


@pytest.mark.parametrize("addition", [
    "execute-plans:src/agora/plugins/catalog.ts",
    "src/agora/plugins/catalog.ts",
], ids=["prefixed-add", "bare-add"])
@pytest.mark.parametrize("peer_target, peer_artifact", [
    ("execute-plans", "execute_plans:src/agora/plugins/catalog.ts"),
    (None, "execute_plans:src/agora/plugins/catalog.ts"),
    ("execute-plans", "execute_plans/src/agora/plugins/catalog.ts"),
    ("execute-plans", "frontend-checkout:src/agora/plugins/catalog.ts"),
    ("execute-plans", "frontend-checkout/src/agora/plugins/catalog.ts"),
    ("execute-plans", "src/agora/plugins/catalog.ts"),
    ("execute_plans", "src/agora/plugins/catalog.ts"),
], ids=[
    "underscore-colon-with-target",
    "underscore-colon-no-target",
    "underscore-slash",
    "frontend-checkout-colon",
    "frontend-checkout-slash",
    "bare-hyphen-target",
    "bare-underscore-target",
])
def test_explicit_fe_writer_conflict_normalization(sandbox, tmp_path, addition, peer_target, peer_artifact):
    sandbox()
    _, task, issue, changes = _fe_scope_fixture(
        tmp_path,
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        [addition],
    )
    peer_kwargs = {"artifacts": [peer_artifact]}
    if peer_target is not None:
        peer_kwargs["target_repo"] = peer_target
    peer = row("FE-PEER", status="in_progress", **peer_kwargs)
    journal = sandbox(task, peer, blockers=[issue])
    refused(journal, changes, resolve_scope=True)


def test_explicit_fe_catalog_guard_veto_with_underscore_alias(sandbox, tmp_path):
    sandbox()
    addition = "execute-plans:src/agora/plugins/catalog.ts"
    _, task, issue, changes = _fe_scope_fixture(
        tmp_path,
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        [addition],
    )
    peer = row(
        "FE-GUARDED",
        status="todo",
        target_repo="execute-plans",
        artifacts=["execute_plans:src/agora/plugins/catalog.ts"],
    )
    peer["artifact_conflict_guard"] = {
        "schema_version": 1,
        "program_id": "wp-u3-test",
        "catalog_sha256": "0" * 64,
        "task_id": peer["id"],
        "artifact_scope": [
            {"repo": repo, "path": path}
            for repo, path in sorted(api._normalized_task_artifact_scope(peer))
        ],
        "allowed_overlap_task_ids": [],
    }
    journal = sandbox(task, peer, blockers=[issue])
    files = (journal, store._head_path(journal), api.STATUS_FILE, api.LOG_FILE, api.ORCHESTRATOR_STATE_FILE)
    initial = [p.read_bytes() if p.exists() else None for p in files]
    with transaction() as (state, events):
        before = deepcopy(state)
        with pytest.raises(ValueError, match="catalog veto"):
            revise(state, changes, resolve_scope=True)
        assert state == before and events == []
    assert [p.read_bytes() if p.exists() else None for p in files] == initial


@pytest.mark.parametrize("path, kwargs", [
    ("src/agora/plugins/broker/policy.ts", {}),
    ("src/agora/plugins/capital/policy.ts", {}),
    ("src/agora/plugins/execution/policy.ts", {}),
    ("src/agora/plugins/governance/policy.ts", {}),
    ("src/agora/plugins/live_order/policy.ts", {}),
    ("src/agora/plugins/live-order/policy.ts", {}),
    ("src/agora/plugins/BrokerClient.ts", {}),
    ("src/agora/plugins/GovernancePanel.tsx", {}),
    ("e2e/broker.spec.ts", {"brief": "Run execute-plans:e2e/broker.spec.ts"}),
    ("e2e/governance.spec.ts", {"acceptance": ["Verify e2e/governance.spec.ts"]}),
], ids=[
    "broker-policy",
    "capital-policy",
    "execution-policy",
    "governance-policy",
    "live-order-underscore",
    "live-order-hyphen",
    "broker-client",
    "governance-panel",
    "e2e-broker-named-in-brief",
    "e2e-governance-named-in-acceptance",
])
def test_execute_plans_control_plane_paths_refused(sandbox, tmp_path, path, kwargs):
    sandbox()
    _, task, issue, changes = _fe_scope_fixture(
        tmp_path,
        ["execute-plans:src/agora/plugins/PluginRuntime.ts"],
        [f"execute-plans:{path}"],
        **kwargs,
    )
    journal = sandbox(task, blockers=[issue])
    refused(journal, changes, resolve_scope=True)
    refused(journal, changes, resolve_scope=False)


@pytest.mark.parametrize("peer_target, peer_artifacts", [
    ("frontend-checkout", ["src/agora/plugins/catalog.ts"]),
    ("FRONTEND-CHECKOUT", ["src/agora/plugins/catalog.ts"]),
    ("frontend-checkout/", ["src/agora/plugins/catalog.ts"]),
    ("ajoe734/execute-plans", ["src/agora/plugins/catalog.ts"]),
    ("pantheon+frontend-checkout", ["src/agora/plugins/catalog.ts"]),
    ("unknown-legacy-fe", ["src/agora/plugins/catalog.ts"]),
    ("pantheon+unknown-legacy-fe", ["src/agora/plugins/catalog.ts"]),
    (None, [
        "execute-plans:src/agora/plugins/other.ts",
        "lean_engine:Algorithm.cs",
        "src/agora/plugins/catalog.ts",
    ]),
], ids=[
    "frontend-checkout-bare",
    "frontend-checkout-upper",
    "frontend-checkout-slash",
    "slug-execute-plans",
    "pantheon-plus-frontend-checkout",
    "unknown-target-repo",
    "pantheon-plus-unknown-target",
    "ambiguous-multi-non-pantheon",
])
def test_fe_writer_conflict_legacy_and_ambiguous_target_repo_refused(
    sandbox, tmp_path, peer_target, peer_artifacts
):
    sandbox()
    _, task, issue, changes = _fe_scope_fixture(
        tmp_path,
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        ["execute-plans:src/agora/plugins/catalog.ts"],
    )
    peer_kwargs = {"artifacts": list(peer_artifacts)}
    if peer_target is not None:
        peer_kwargs["target_repo"] = peer_target
    peer = row("FE-PEER", status="in_progress", **peer_kwargs)
    journal = sandbox(task, peer, blockers=[issue])
    refused(journal, changes, resolve_scope=True)
    if peer_target == "frontend-checkout":
        saved = store.load_snapshot(journal)["state"]
        assert saved["tasks"][0]["status"] == "blocked"
        assert saved["tasks"][0].get("generation", 1) == 1
        assert saved["blockers"][0]["status"] == "open"


def test_fe_catalog_guard_veto_with_frontend_checkout_target(sandbox, tmp_path):
    sandbox()
    _, task, issue, changes = _fe_scope_fixture(
        tmp_path,
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        ["execute-plans:src/agora/plugins/catalog.ts"],
    )
    peer = row(
        "FE-GUARDED",
        status="todo",
        target_repo="frontend-checkout",
        artifacts=["src/agora/plugins/catalog.ts"],
    )
    peer["artifact_conflict_guard"] = {
        "schema_version": 1,
        "program_id": "wp-u3-test",
        "catalog_sha256": "0" * 64,
        "task_id": peer["id"],
        "artifact_scope": [
            {"repo": repo, "path": path}
            for repo, path in sorted(api._normalized_task_artifact_scope(peer))
        ],
        "allowed_overlap_task_ids": [],
    }
    journal = sandbox(task, peer, blockers=[issue])
    files = (journal, store._head_path(journal), api.STATUS_FILE, api.LOG_FILE, api.ORCHESTRATOR_STATE_FILE)
    initial = [p.read_bytes() if p.exists() else None for p in files]
    with transaction() as (state, events):
        before = deepcopy(state)
        with pytest.raises(SystemExit, match="artifact conflict guard rejected overlap: FE-PLUGIN-120 <-> FE-GUARDED"):
            revise(state, changes, resolve_scope=True)
        assert state == before and events == []
    assert [p.read_bytes() if p.exists() else None for p in files] == initial


def test_pantheon_peer_same_relpath_does_not_conflict_with_execute_plans(sandbox, tmp_path):
    sandbox()
    _, task, issue, changes = _fe_scope_fixture(
        tmp_path,
        ["execute-plans:src/agora/plugins/loaderMap.generated.ts"],
        ["execute-plans:src/agora/plugins/catalog.ts"],
    )
    peer = row(
        "BE-PEER",
        status="in_progress",
        target_repo="pantheon",
        artifacts=["src/agora/plugins/catalog.ts"],
    )
    journal = sandbox(task, peer, blockers=[issue])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        assert len(events) == 1
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    assert saved["tasks"][0]["artifacts"] == changes["artifacts"]
    assert saved["tasks"][0]["status"] == "in_progress"
    assert saved["tasks"][0]["generation"] == 2
    assert saved["blockers"][0]["status"] == "resolved"


AGENT_SYNC = "integrations/openclaw/persona_agent_sync.py"
AGENT_SYNC_TEST = "integrations/openclaw/test_persona_agent_sync.py"


def merged_child(key="consumer-DEV-2", **changes):
    """One completed development child with its own PR, review and landed receipt."""
    child = awaiting_hosted(key)
    for field in ("waiting_for", "completion_tracks"):
        child.pop(field)
    child["artifacts"] = [AGENT_SYNC, AGENT_SYNC_TEST, child["review_file"]]
    return child | dict(status="done", terminal_outcome="completed", development_for="consumer") | changes


def settlement(sandbox, monkeypatch, *children, additions=(AGENT_SYNC, AGENT_SYNC_TEST), peers=None, requested_at=None,
               original=("integrations/openclaw/broker_reader.py",), held=()):
    """Archive the children through the native outbox, after the parent's request.

    ``held`` names files the request repeats although the card already owns them.
    """
    task, issue, changes = engineering_request(monkeypatch, list(original), list(additions))
    issue["requested_artifacts"] = [*held, *additions]
    issue["created_at"] = requested_at or "2026-01-01T00:00:00Z"
    if peers is None:
        peers = [row("open-writer", artifacts=[AGENT_SYNC, AGENT_SYNC_TEST])]
    journal = sandbox(task, *peers, *children, blockers=[issue])
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q",
                    "--allow-empty", "-m", "archive base"], check=True, timeout=10)
    with transaction() as (state, _):
        for child in children:
            api.archive_terminal_task_from_state(state, api.get_task(state, child["id"]))
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    assert not {c["id"] for c in children} & {t["id"] for t in saved["tasks"]}
    assert {c["id"] for c in children} <= saved["archive_receipts"].keys()
    return journal, task, changes


def test_merged_child_settles_request_without_write_grant(sandbox, monkeypatch):
    journal, task, changes = settlement(sandbox, monkeypatch, merged_child())
    before = store.load_snapshot(journal)["state"]
    with transaction() as (state, events):
        revise(state, changes | {"next": "Sync dev"}, resolve_scope=True)
        event, = events
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    current = saved["tasks"][0]
    assert current["artifacts"] == task["artifacts"] and "artifacts" not in event["changes"]
    assert current["status"] == "in_progress" and "waiting_for" not in current
    assert current["generation"] == 2 and current["next"] == "Sync dev"
    assert saved["blockers"][0]["status"] == "resolved"
    assert saved["tasks"][1:] == before["tasks"][1:]
    receipt = before["archive_receipts"]["consumer-DEV-2"]
    assert event["scope_deliveries"] == [
        dict(path=path, task_id="consumer-DEV-2", task_generation=4, pr=37, head_sha="a" * 40,
             merge_commit_sha="b" * 40, snapshot_sha256=receipt["snapshot_sha256"])
        for path in (AGENT_SYNC, AGENT_SYNC_TEST)]


def test_settlement_needs_no_next_step(sandbox, monkeypatch):
    _, task, changes = settlement(sandbox, monkeypatch, merged_child())
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        assert state["tasks"][0]["artifacts"] == task["artifacts"] and len(events) == 1


def test_mixed_request_grants_only_the_undelivered_file(sandbox, monkeypatch):
    extra = "tests/test_extra.py"
    _, task, changes = settlement(sandbox, monkeypatch, merged_child(), additions=[AGENT_SYNC, extra])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        assert state["tasks"][0]["artifacts"] == task["artifacts"] + [extra]
        assert [d["path"] for d in events[0]["scope_deliveries"]] == [AGENT_SYNC]


@pytest.mark.parametrize("extra,peers", [
    ("src/program.py", []),
    ("scripts/ai_status.py", []),
    ("services/broker/test_main.py", []),
    ("tests/test_extra.py", [row("open-writer", artifacts=["tests/test_extra.py"], status="in_progress")]),
])
def test_mixed_request_keeps_every_check_for_undelivered_files(sandbox, monkeypatch, extra, peers):
    journal, _, changes = settlement(sandbox, monkeypatch, merged_child(),
                                     additions=[AGENT_SYNC, extra], peers=peers)
    refused(journal, changes, resolve_scope=True)


@pytest.mark.parametrize("path,value", [
    ("integration_receipt", None), ("integration_receipt.merge_commit_sha", ""),
    ("integration_receipt.head_sha", "e" * 40), ("integration_receipt.repository", "another/project"),
    ("integration_receipt.task_generation", 3), ("generation", 5), ("delivery_binding.task_generation", 3),
    ("review_binding", None), ("github_review_bridge", None), ("github_review_bridge.decision", "reopen"),
    ("github_review_bridge.actor", "Codex"), ("operator_acceptance", {"pr": 37}),
    ("development_for", "another"), ("development_for", None), ("terminal_outcome", "superseded"),
    ("artifacts", ["integrations/openclaw/", "docs/deployment/evidence/consumer-DEV-2/evidence.json"]),
    ("artifacts", [AGENT_SYNC_TEST, "docs/deployment/evidence/consumer-DEV-2/evidence.json"]),
])
def test_unproven_child_cannot_settle_request(sandbox, monkeypatch, path, value):
    child = merged_child()
    fields = path.split(".")
    record = child
    for field in fields[:-1]:
        record = record[field]
    if value is None:
        del record[fields[-1]]
    else:
        record[fields[-1]] = value
    journal, _, changes = settlement(sandbox, monkeypatch, child, peers=[])
    refused(journal, changes, resolve_scope=True)


@pytest.mark.parametrize("case", ["snapshot", "missing_snapshot", "receipt", "root", "fact", "live_twin", "unarchived"])
def test_settlement_needs_canonical_archive(sandbox, monkeypatch, case):
    journal, _, changes = settlement(sandbox, monkeypatch, merged_child(), peers=[])
    state = store.load_snapshot(journal)["state"]
    key = "consumer-DEV-2"
    archive = api.task_archive_module.archive_task_path(key)
    if case == "snapshot":
        snapshot = json.loads(archive.read_text())
        snapshot["task"]["title"] = "Rewritten"
        archive.write_text(json.dumps(snapshot))
    elif case == "missing_snapshot":
        archive.unlink()
    elif case == "receipt":
        del state["archive_receipts"][key]
    elif case == "root":
        state["archive_receipts"][key]["archive_root"] = "/another/ai-task-archive"
    elif case == "fact":
        state["terminal_facts"][key]["generation"] = 5
    elif case == "live_twin":
        state["tasks"].append(row(key, artifacts=[]))
    elif case == "unarchived":
        del state["archive_receipts"][key], state["terminal_facts"][key]
        state["tasks"].append(merged_child())
    store.append_state_commit(journal, state, source="isolated-test")
    api.STATUS_FILE.write_text(json.dumps(state))
    refused(journal, changes, resolve_scope=True)


@pytest.mark.parametrize("requested_at,merged_at", [
    ("2099-01-01T00:00:00Z", None), ("2026-01-01T00:00:00Z", "2025-12-31T23:59:59Z")])
def test_delivery_before_the_request_does_not_answer_it(sandbox, monkeypatch, requested_at, merged_at):
    child = merged_child()
    if merged_at:
        child["integration_receipt"]["observed_at"] = merged_at
    journal, _, changes = settlement(sandbox, monkeypatch, child, peers=[], requested_at=requested_at)
    refused(journal, changes, resolve_scope=True)


@pytest.mark.parametrize("case", ["subset", "prose", "manual_hold", "external_acceptance", "sensitive"])
def test_settlement_keeps_request_and_hold_checks(sandbox, monkeypatch, case):
    journal, task, changes = settlement(sandbox, monkeypatch, merged_child(), peers=[])
    state = store.load_snapshot(journal)["state"]
    if case == "subset":
        changes["artifacts"].pop()
    elif case == "prose":
        issue = state["blockers"][0]
        issue["message"] = " ".join(issue.pop("requested_artifacts"))
    elif case in {"manual_hold", "external_acceptance"}:
        state["tasks"][0][case] = {"check": "hosted"}
    elif case == "sensitive":
        state["tasks"][0]["work_class"] = "live"
    store.append_state_commit(journal, state, source="isolated-test")
    api.STATUS_FILE.write_text(json.dumps(state))
    refused(journal, changes, resolve_scope=True)


# ---------------------------------------------------------------------------
# delivered-script-request-settlement
# ---------------------------------------------------------------------------

RELEASE_TEST = "scripts/test_release_manifest.py"


def control_child(*paths, **changes):
    child = merged_child()
    child["artifacts"] = [*paths, child["review_file"]]
    return child | changes


@pytest.mark.parametrize("path", [
    RELEASE_TEST, "scripts/test_supervisor_restart.py", ".orchestrator/rewrite/test_dev_plan.py",
    "services/broker/test_main.py",
])
def test_merged_child_settles_control_named_request(sandbox, monkeypatch, path):
    journal, task, changes = settlement(sandbox, monkeypatch, control_child(path), additions=[path], peers=[])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        event, = events
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    current = saved["tasks"][0]
    assert current["artifacts"] == task["artifacts"] and "artifacts" not in event["changes"]
    assert current["status"] == "in_progress" and saved["blockers"][0]["status"] == "resolved"
    assert [d["path"] for d in event["scope_deliveries"]] == [path]


@pytest.mark.parametrize("case", ["no_child", "unreviewed", "operator_accepted", "early", "other_parent",
                                  "other_repository", "other_file", "background"])
def test_control_named_request_needs_a_qualified_child(sandbox, monkeypatch, case):
    child = control_child(RELEASE_TEST)
    if case == "unreviewed":
        del child["review_binding"]
    elif case == "operator_accepted":
        child["operator_acceptance"] = {"pr": 37}
    elif case == "early":
        child["integration_receipt"]["observed_at"] = "2025-12-31T23:59:59Z"
    elif case == "other_parent":
        child["development_for"] = "another"
    elif case == "other_repository":
        child["integration_receipt"]["repository"] = "another/project"
    elif case == "other_file":
        child = control_child("scripts/test_release_other.py")
    children = [] if case == "no_child" else [child]
    journal, _, changes = settlement(sandbox, monkeypatch, *children, additions=[RELEASE_TEST], peers=[])
    refused(journal, changes, resolve_scope=case != "background")


@pytest.mark.parametrize("path", [
    "ai-status.json", "scripts/release.pem", "docs/deployment/evidence/consumer-DEV-2/evidence.json",
    "scripts/test_release_*.py", "execute-plans:scripts/test_release_manifest.py",
])
def test_delivery_does_not_relax_path_checks(sandbox, monkeypatch, path):
    journal, _, changes = settlement(sandbox, monkeypatch, control_child(path), additions=[path], peers=[])
    refused(journal, changes, resolve_scope=True)


def test_delivery_does_not_relax_the_symlink_check(sandbox, monkeypatch):
    journal, task, changes = settlement(sandbox, monkeypatch, control_child(RELEASE_TEST),
                                        additions=[RELEASE_TEST], peers=[])
    Path(RELEASE_TEST).unlink()
    Path(RELEASE_TEST).symlink_to(api.STATUS_ROOT / task["artifacts"][0])
    refused(journal, changes, resolve_scope=True)


# ---------------------------------------------------------------------------
# scope-request-already-held-files
# ---------------------------------------------------------------------------

BUDGET_TEST = "scripts/test_check_market_data_budget.py"
CHIP = "services/source_ingestion/chip_publication_schedule.py"
BUDGET_CARD = ("pantheon:services/source_ingestion/daily_bars_store.py", "pantheon:" + BUDGET_TEST)


@pytest.mark.parametrize("original,held", [
    (BUDGET_CARD, BUDGET_TEST),
    (BUDGET_CARD, "pantheon:" + BUDGET_TEST),
    ((BUDGET_CARD[0], BUDGET_TEST), "pantheon:" + BUDGET_TEST),
], ids=["prefixed-card-bare-request", "same-spelling", "bare-card-prefixed-request"])
def test_held_file_in_request_does_not_block_resume(sandbox, monkeypatch, original, held):
    journal, task, changes = settlement(sandbox, monkeypatch, control_child(CHIP), additions=[CHIP],
                                        peers=[], original=original, held=[held])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        event, = events
        api.sync_all(state, refresh_views=False)
    saved = store.load_snapshot(journal)["state"]
    current = saved["tasks"][0]
    assert current["artifacts"] == task["artifacts"] and current["status"] == "in_progress"
    assert saved["blockers"][0]["status"] == "resolved"
    assert [d["path"] for d in event["scope_deliveries"]] == [CHIP]


def test_held_file_beside_a_new_file_grants_only_the_new_file(sandbox, monkeypatch):
    extra = "tests/test_extra.py"
    _, task, changes = settlement(sandbox, monkeypatch, control_child(CHIP), additions=[CHIP, extra],
                                  peers=[], original=BUDGET_CARD, held=[BUDGET_TEST])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        assert state["tasks"][0]["artifacts"] == task["artifacts"] + [extra]
        assert [d["path"] for d in events[0]["scope_deliveries"]] == [CHIP]


@pytest.mark.parametrize("additions,held", [
    ([CHIP, "src/program.py"], [BUDGET_TEST]),
    ([CHIP, "scripts/ai_status.py"], [BUDGET_TEST]),
    ([CHIP], ["execute-plans:" + BUDGET_TEST]),
    ([CHIP], [BUDGET_TEST, "pantheon:" + BUDGET_TEST]),
    ([CHIP], ["./" + BUDGET_TEST]),
    ([CHIP], ["scripts/test_other_budget.py"]),
], ids=["unproven", "control", "other-repository", "duplicate-spelling", "unnormalized", "not-held"])
def test_held_file_does_not_relax_the_rest_of_the_request(sandbox, monkeypatch, additions, held):
    journal, _, changes = settlement(sandbox, monkeypatch, control_child(CHIP), additions=additions,
                                     peers=[], original=BUDGET_CARD, held=held)
    # The request alone carries the held spelling; the plan never adds it.
    refused(journal, changes, resolve_scope=True)


@pytest.mark.parametrize("additions", [[], ["tests/test_extra.py"]], ids=["nothing", "unrequested"])
def test_request_of_only_held_files_stays_refused(sandbox, monkeypatch, additions):
    task, issue, changes = engineering_request(monkeypatch, list(BUDGET_CARD), [BUDGET_TEST])
    for path in additions:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).touch()
    changes = {"artifacts": [*BUDGET_CARD, *additions], "next": "Resume"}
    refused(sandbox(task, blockers=[issue]), changes, resolve_scope=True)


# ---------------------------------------------------------------------------
# returned-review-delivered-scope
# ---------------------------------------------------------------------------

def return_bridge(**changes):
    """The record a native reviewer reopen keeps on the card."""
    head = "d" * 40
    bridge = dict(mode="pull_request_review", decision="reopen", actor="Antigravity",
                repository="ajoe734/pantheon", base="dev", head_branch="task/consumer", head_sha=head,
                pr=9280, github_review_id=6503344216, intent_nonce="effa724b",
                review_proof_ref=f"refs/tags/pantheon-review/reopen/{head}",
                recorded_at="2026-12-17T07:57:58Z") | changes
    # An ellipsis leaves the field out of the record altogether.
    return {key: value for key, value in bridge.items() if value is not ...}


def returned_delivery(sandbox, monkeypatch, *, additions=(AGENT_SYNC,), bridge=None, child=None, fields=None,
                      record=None):
    """A consumed formal return, a later native request, then the child's merge."""
    original = ["integrations/openclaw/broker_reader.py"]
    _, _, changes = engineering_request(monkeypatch, original, list(additions))
    task = row("consumer", status="in_progress", artifacts=original,
               github_review_bridge=return_bridge(**(bridge or {})))
    task["review_requeue_intent"] = api.new_review_requeue_intent(
        "consumer", 1, task["owner"], task["reviewer"], "Antigravity", "CI failed", "2026-12-17T07:58:00Z")
    handoffs = [{"task_id": "consumer", "from": actor, "to": recipient, "status": "done"}
                for actor, recipient in [("Codex", "Antigravity"), ("Antigravity", "Codex")]]
    journal = sandbox(task, handoffs=handoffs)
    materialize_return(journal, monkeypatch)
    with monkeypatch.context() as owner, transaction() as (state, _):
        owner.setenv("AI_NAME", task["owner"])
        owner.setattr(api, "iso_now", lambda: "2026-12-17T08:00:00Z")
        api.command_blocker(state, ["consumer", "Need the file", "Human/Ops", "artifact-contract", *additions])
        api.sync_all(state, refresh_views=False)
    state = store.load_snapshot(journal)["state"]
    state["tasks"][0].update(fields or {})
    state["tasks"][0]["review_requeue_intent"].update(record or {})
    state["tasks"].append(merged_child() if child is None else child)
    store.append_state_commit(journal, state, source="isolated-test")
    api.STATUS_FILE.write_text(json.dumps(state))
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q",
                    "--allow-empty", "-m", "archive base"], check=True, timeout=10)
    with transaction() as (state, _):
        api.archive_terminal_task_from_state(state, api.get_task(state, "consumer-DEV-2"))
        api.sync_all(state, refresh_views=False)
    return journal, store.load_snapshot(journal)["state"], changes | {"next": "Sync dev"}


def test_delivered_return_resumes_without_new_scope(sandbox, monkeypatch):
    journal, before, changes = returned_delivery(sandbox, monkeypatch)
    source, = before["tasks"]
    history = api.load_logs()
    digest = api.task_mutation_cas_digest(source)
    with transaction() as (state, events):
        revise(state, changes, expected_sha256=digest, resolve_scope=True)
        event, = events
        api.sync_all(state, refresh_views=False)
    after = store.load_snapshot(journal)["state"]
    saved, = after["tasks"]
    expected = source | dict(status="in_progress", generation=2, next="Sync dev",
                             last_update=saved["last_update"])
    receipt = expected.pop("review_requeue_intent")
    expected.pop("waiting_for")
    # Same files and reopen record. No approval, so review starts over.
    assert saved == expected and after["handoffs"] == before["handoffs"]
    assert after["blockers"][0]["status"] == "resolved"
    assert event["changes"]["review_requeue_intent"] == [receipt, None]
    assert "github_review_bridge" not in event["changes"]
    assert [d["path"] for d in event["scope_deliveries"]] == [AGENT_SYNC]
    assert api.load_logs()[:-1] == history
    with pytest.raises(SystemExit, match="cannot done"):
        api.validate_task_lifecycle_transition(saved, "done")
    for _ in range(3):
        refused(journal, changes, expected_sha256=digest, resolve_scope=True)
    queued = assert_one_launch(journal, monkeypatch)
    assert queued["task_generation"] == 2 and AGENT_SYNC not in queued["target_files"]
    assert [e["type"] for e in api.load_logs()].count("dev_plan_revised") == 1


@pytest.mark.parametrize("deny", [None, "unrequested"])
def test_external_board_delivered_return(sandbox, monkeypatch, tmp_path, deny):
    """A legacy adapter refuses this card before the native editor runs. A current one resumes it once."""
    # Build the card first: the adapter directory has its own supervisor module.
    journal, _, _ = returned_delivery(sandbox, monkeypatch)
    before = attach_signed_source(monkeypatch, journal)
    board = manager(monkeypatch)
    from plan import digest, revision

    plan = dict(id="consumer", include=[AGENT_SYNC], resume=True, next="Sync dev", reason="Child delivered it",
                cleared={"1-" + digest(before["blockers"][0])[:12]: "Child merge verified"})
    expected = {"consumer": revision(before, "consumer")}
    if legacy_return_adapter():
        if deny:
            pytest.skip("legacy adapter refuses the legal request. Its denial is asserted by the case without an extra file")
        assert_board_return_denial(board, tmp_path, journal, before, expected, plan)
        return
    queued = assert_board_return_resume(board, tmp_path, monkeypatch, journal, before, expected, plan,
                                        added=[], delivered=[AGENT_SYNC], deny=deny)
    if not deny:
        assert AGENT_SYNC not in queued["target_files"]


def legacy_return_adapter():
    """Adapters observed to refuse a returned-review resume. Any other adapter must resume it."""
    import plan as adapter

    return hashlib.sha256(Path(adapter.__file__).read_bytes()).hexdigest() in {
        "acf63b13e14b2f7b9f1351c13ba5c40572132977b7a0e0873ebd79567e7f9a72",
        "79fdc14f46fea16545f764a418b699d8bdce9d723ffba0f7385a30a73e8a74f2",
    }


def attach_signed_source(monkeypatch, journal):
    """Admit a signed source for the fixture's own card, keeping its roles, files and history."""
    state = store.load_snapshot(journal)["state"]
    task, = state["tasks"]
    spec = {k: task[k] for k in ("id", "title", "owner", "reviewer", "artifacts", "acceptance")}
    signed = admitted_task(monkeypatch, **spec)
    # The signature also binds these obligations to the card.
    task.update({k: signed[k] for k in ("dev_bridge", "target_repo", "summary_zh", "phase", "execution_resources")
                 if k in signed})
    store.append_state_commit(journal, state, source="isolated-test")
    api.STATUS_FILE.write_text(json.dumps(state))
    return store.load_snapshot(journal)["state"]


def assert_board_return_resume(board, tmp_path, monkeypatch, journal, before, expected, plan, *,
                               added, delivered=(), deny=None):
    """One legal commit, two refused replays and one launch, or an untouched card for an extra file."""
    source, = before["tasks"]
    key = source["id"]
    files = (journal, store._head_path(journal), api.STATUS_FILE, api.LOG_FILE, api.ORCHESTRATOR_STATE_FILE)

    def contents():
        return [p.read_bytes() if p.exists() else None for p in files]

    initial = contents()
    if deny:
        extra = "tests/test_unrequested.py"
        Path(extra).parent.mkdir(parents=True, exist_ok=True)
        Path(extra).touch()
        subprocess.run(["git", "add", "--", extra], check=True, timeout=10)
        with pytest.raises(ValueError, match="^scope differs from worker request$"):
            board.commit(config(tmp_path), expected, [plan | {"include": plan["include"] + [extra]}])
        assert contents() == initial
        return None

    history = api.load_logs()
    commits = journal.read_bytes()
    result = board.commit(config(tmp_path), expected, [plan])
    appended = journal.read_bytes()
    assert appended.startswith(commits)
    # One state transition, then the native acknowledgement of its audit outbox.
    transition, acknowledgement = [json.loads(line) for line in appended[len(commits):].splitlines()]
    assert [op["path"] for op in acknowledgement["delta"]["ops"]] == [["status_activity_outbox"]]
    after = store.load_snapshot(journal)["state"]
    assert store.apply_state_delta(before, transition["delta"])["tasks"] == after["tasks"]
    saved, = after["tasks"]
    assert result[key] == saved and after == json.loads(api.STATUS_FILE.read_text())

    # Roles, brief, acceptance, signed source and review history are all part of this equality.
    generation = api.task_assignment_generation(source)
    row_expected = source | dict(status="in_progress", generation=generation + 1, next=plan["next"],
                                 artifacts=source["artifacts"] + added, last_update=saved["last_update"])
    receipt = row_expected.pop("review_requeue_intent")
    row_expected.pop("waiting_for")
    assert saved == row_expected and after["handoffs"] == before["handoffs"]
    issue, = after["blockers"]
    proof, = plan["cleared"].values()
    assert issue == before["blockers"][0] | dict(status="resolved", resolution=proof,
                                                resolved_at=issue["resolved_at"], resolved_by="Orchestrator")

    logs = api.load_logs()
    assert logs[:len(history)] == history
    native, *notes, shared = logs[len(history):]
    # A request settled without a new file also leaves the adapter's native note.
    assert [(e["type"], e["task_id"]) for e in notes] == ([] if added else [("note", key)])
    assert native["type"] == "dev_plan_revised" and shared["type"] == "supervisor_plan_revised"
    assert native["task_id"] == shared["task_id"] == key
    assert native["agent"] == shared["agent"] == "Orchestrator"
    assert native["expected_sha256"] == api.task_mutation_cas_digest(source)
    assert native["changes"]["review_requeue_intent"] == [receipt, None]
    assert native["changes"]["generation"] == [source.get("generation"), generation + 1]
    assert shared["cleared"] == plan["cleared"]
    assert [d["path"] for d in native.get("scope_deliveries", [])] == list(delivered)

    committed = contents()
    for _ in range(2):
        with pytest.raises(ValueError, match=f"^stale plan {key}$"):
            board.commit(config(tmp_path), expected, [plan])
        assert contents() == committed
    queued = assert_one_launch(journal, monkeypatch)
    assert queued["task_generation"] == saved["generation"] and queued["target_display_name"] == source["owner"]
    assert not queued.get("review_requeue_intent_id")
    assert queued["event_id"] != receipt["queue_event_id"] and queued["event_key"] != receipt["event_key"]
    return queued


def assert_board_return_denial(board, tmp_path, journal, before, expected, plan):
    issue, = before["blockers"]
    assert issue["requested_artifacts"] == plan["include"]
    assert issue["task_generation"] == before["tasks"][0]["review_requeue_intent"]["task_generation"]
    history = api.load_logs()
    with pytest.raises(ValueError, match="missing original scope request") as denial:
        board.commit(config(tmp_path), expected, [plan])
    frames = [frame.name for frame in denial.traceback]
    assert frames[-3:] == ["prepare", "check_dev_resume", "require"]
    assert "apply_dev_plan" not in frames and "apply_contract" not in frames
    assert store.load_snapshot(journal)["state"] == before and api.load_logs() == history


def test_delivered_return_rejects_unrequested_test(sandbox, monkeypatch):
    journal, _, changes = returned_delivery(sandbox, monkeypatch)
    Path("test_extra.py").touch()
    changes["artifacts"].append("test_extra.py")
    refused(journal, changes, resolve_scope=True)


def test_delivered_return_grants_only_requested_existing_test(sandbox, monkeypatch):
    test = "tests/test_extra.py"
    journal, before, changes = returned_delivery(sandbox, monkeypatch, additions=[AGENT_SYNC, test])
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        event, = events
        api.sync_all(state, refresh_views=False)
    saved, = store.load_snapshot(journal)["state"]["tasks"]
    assert saved["artifacts"] == before["tasks"][0]["artifacts"] + [test]
    assert [d["path"] for d in event["scope_deliveries"]] == [AGENT_SYNC]
    queued = assert_one_launch(journal, monkeypatch)
    assert test in queued["target_files"] and AGENT_SYNC not in queued["target_files"]


def test_returned_review_cannot_expand_to_non_test(sandbox, monkeypatch):
    journal, _, changes = returned_delivery(sandbox, monkeypatch, additions=["docs/operations/storage-manifest.json"])
    refused(journal, changes, resolve_scope=True)


def test_returned_review_requires_assigned_reviewer_for_new_tests(sandbox, monkeypatch):
    journal, _, changes = returned_delivery(sandbox, monkeypatch, additions=["tests/test_extra.py"],
                                            bridge={"actor": "Claude"}, record={"reopened_by": "Claude"})
    refused(journal, changes, resolve_scope=True)


@pytest.mark.parametrize("bridge", [
    dict(mode="anchor"), dict(decision="approve"), dict(repository="ajoe734/execute-plans"),
    dict(base="master"), dict(head_branch="task/other"), dict(head_sha="e" * 40), dict(head_sha=None),
    dict(pr=0), dict(pr=True), dict(actor="Claude"), dict(intent_nonce=""), dict(recorded_at="2026-12-17T07:58:01Z"),
])
def test_delivered_return_requires_the_matching_reopen_record(sandbox, monkeypatch, bridge):
    journal, _, changes = returned_delivery(sandbox, monkeypatch, bridge=bridge)
    refused(journal, changes, resolve_scope=True)


@pytest.mark.parametrize("bridge, reopened_by", [
    (dict(base=...), "Antigravity"),
    (dict(pr=..., pr_number=9280), "Antigravity"),
    (dict(github_review_id=...), "Antigravity"),
    (dict(github_review_id=None), "Antigravity"),
    (dict(github_review_id=0), "Antigravity"),
    (dict(github_review_id="6503344216"), "Antigravity"),
    (dict(actor=""), ""),
    (dict(actor=None), None),
    (dict(actor="Codex"), "Codex"),
], ids=["no-base", "legacy-pr", "no-review-id", "null-review-id", "zero-review-id",
        "text-review-id", "empty-actor", "null-actor", "owner-actor"])
def test_delivered_return_rejects_an_incomplete_reopen_record(sandbox, monkeypatch, bridge, reopened_by):
    journal, _, changes = returned_delivery(sandbox, monkeypatch, bridge=bridge,
                                            record={"reopened_by": reopened_by})
    with transaction() as (state, events):
        with pytest.raises(ValueError, match="returned review bridge"):
            revise(state, changes, resolve_scope=True)
        assert events == []
    refused(journal, changes, resolve_scope=True)


def test_delivered_return_settles_a_control_named_script_test(sandbox, monkeypatch):
    control = "scripts/test_dev_environment_lease_deploy_contract.py"
    journal, before, changes = returned_delivery(sandbox, monkeypatch, additions=(control,),
                                                 child=control_child(control))
    with transaction() as (state, events):
        revise(state, changes, resolve_scope=True)
        assert [d["path"] for d in events[0]["scope_deliveries"]] == [control]
        assert state["tasks"][0]["artifacts"] == before["tasks"][0]["artifacts"]
        assert state["tasks"][0]["status"] == "in_progress"


@pytest.mark.parametrize("case", ["unreviewed", "early", "manual_hold", "operator_pause",
                                  "review_file", "delivery_binding", "background"])
def test_delivered_return_keeps_existing_fences(sandbox, monkeypatch, case):
    child = merged_child()
    fields = {}
    if case == "unreviewed":
        del child["review_binding"]
    elif case == "early":
        child["integration_receipt"]["observed_at"] = "2026-12-17T07:59:59Z"
    elif case != "background":
        fields[case] = {"held": True}
    journal, _, changes = returned_delivery(sandbox, monkeypatch, child=child, fields=fields)
    refused(journal, changes, resolve_scope=case != "background")


# ---------------------------------------------------------------------------
# approved-merged-closeout-owner-unavailable
# ---------------------------------------------------------------------------

def paused_card(sandbox, monkeypatch, tmp_path, *, case="", hosted_proven=False, prepare=None):
    """A landed, independently approved card whose owner Codex is out of quota."""
    import supervisor
    from test_supervisor import config_fixture, healthy_delivery_health

    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "archive fixture"], check=True)
    task, receipt, events = approved(monkeypatch)
    task["status"] = "review_approved"
    task.pop("waiting_for")
    task.pop("completion_tracks")
    if hosted_proven:
        task["completion_tracks"] = {
            track: dict(status="done", evidence=["run:1"]) for track in ("functional", "hosted")}
    if case in ("manual_hold", "operator_hold", "operator_pause", "paused", "waiting_for"):
        task[case] = True
    elif case == "unmerged":
        task.pop("integration_receipt")
    elif case == "other_head":
        task["review_binding"] = dict(task["review_binding"], head_sha="f" * 40)
    elif case == "reopen":
        events.append(dict(events[0], type="reopen"))
    elif case == "no_approval":
        events.clear()
    elif case in ("no_proof_tag", "reopen_tag"):
        import canonical_review_gate_ci as gate
        if case == "no_proof_tag":
            monkeypatch.setattr(gate, "review_proof_tag_exists", lambda **k: False)
        else:
            monkeypatch.setattr(gate, "inspect_proof_tag",
                                lambda **k: SimpleNamespace(status="present"))
    if prepare:
        prepare(task)
    blockers = ([dict(task_id="prior", owner="Codex", waiting_for="Human/Ops", status="open")]
                if case == "blocker" else [])
    handoff = {"task_id": "prior", "from": "Antigravity", "to": "Codex", "status": "pending",
               "message": "finalize", "created_at": api.iso_now()}
    journal = sandbox(task, blockers=blockers, handoffs=[handoff])

    config = config_fixture()
    config.setdefault("paths", {}).update(api.load_config()["paths"],
                                          activity_log=str(api.LOG_FILE),
                                          status_file=str(api.STATUS_FILE))
    config["task_state_store"] = {"mode": "authoritative", "event_log": str(journal)}
    config["branch_workflow"] = {"dev_branch": "dev"}
    health = healthy_delivery_health(config)
    if case != "owner_available":
        account = supervisor.agent_account_id(config, "codex")
        health["accounts"][account] = dict(
            state="retry_after", reason_kind="quota_terminal", retry_at="2999-01-01T00:00:00Z")
    state = {"version": 2, "workers": {}, "queue": {"events": {}}, "delivery_health": health}
    monkeypatch.setattr(supervisor, "worker_worktree_source_root", lambda *a, **k: api.STATUS_ROOT)
    monkeypatch.setattr(supervisor, "validate_task_repository_scope", lambda *a: "pantheon")

    def drain(_config):
        with transaction() as (board, _):
            api.sync_all(board, refresh_views=False)
        return True

    monkeypatch.setattr(supervisor, "sync_status_pipeline", drain)
    supervisor._APPROVED_CLOSEOUT_REFUSALS.clear()

    def cycle():
        return supervisor.reconcile_unavailable_approved_closeouts(config, state)

    return SimpleNamespace(supervisor=supervisor, config=config, state=state, task=deepcopy(task),
                           receipt=receipt, journal=journal, cycle=cycle)


def saved_board(card):
    return store.load_snapshot(card.journal)["state"]


FROZEN = ("owner", "reviewer", "generation", "delivery_binding", "review_binding",
          "github_review_bridge", "integration_receipt", "review_file")


def test_unavailable_owner_stall_without_acceptance_handover(sandbox, monkeypatch, tmp_path):
    card = paused_card(sandbox, monkeypatch, tmp_path)
    assert card.supervisor.assignment_terminal_unavailability(
        card.config, card.state, "Codex").startswith("terminal_quota:")
    before = store.load_snapshot(card.journal)
    for _ in range(3):
        # The only two pre-existing exits: reassignment and Orchestrator closeout.
        assert not card.supervisor.reconcile_unavailable_assignments(card.config, card.state)
        assert closeout.route(saved_board(card)["tasks"][0]) is None
    assert store.load_snapshot(card.journal) == before


@pytest.mark.parametrize("settled_recovery", [False, True])
def test_unavailable_owner_card_enters_acceptance(sandbox, monkeypatch, tmp_path, settled_recovery):
    card = paused_card(sandbox, monkeypatch, tmp_path)
    if settled_recovery:
        monkeypatch.setattr(api, "_dependency_contract_validate_worker_recovery", lambda *a: None)
        with transaction() as (board, _):
            board["tasks"][0]["worker_recovery"] = {"receipt_id": "r", "status": "materialized"}
            api.sync_all(board, refresh_views=False)
        card.task = saved_board(card)["tasks"][0]
    assert card.cycle()
    board = saved_board(card)
    item = board["tasks"][0]
    assert item["status"] == "blocked" and item["waiting_for"] == "Human/Ops"
    assert {k: item.get(k) for k in FROZEN} == {k: card.task.get(k) for k in FROZEN}
    assert item["completion_tracks"]["functional"]["status"] == "done"
    assert item["completion_tracks"]["hosted"]["status"] == "external_wait"
    assert board["blockers"][0]["kind"] == "external" and board["handoffs"][0]["status"] == "done"
    assert not card.cycle()

    # The existing hosted route resumes it, then the Orchestrator closes it.
    with transaction() as (state, _):
        current = state["tasks"][0]
        assert closeout.route(current) == "resume_integration"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    item = saved_board(card)["tasks"][0]
    assert item["status"] == "review_approved" and item["owner"] == "Codex"
    assert not card.cycle()
    with transaction() as (state, events):
        current = state["tasks"][0]
        assert closeout.route(current) == "reconcile_merged_done"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    archived = api.load_archived_snapshot("prior")["task"]
    assert archived["status"] == "done" and not saved_board(card)["tasks"]
    assert {k: archived.get(k) for k in FROZEN} == {k: card.task.get(k) for k in FROZEN}


def test_unavailable_owner_with_hosted_proof_is_closed(sandbox, monkeypatch, tmp_path):
    card = paused_card(sandbox, monkeypatch, tmp_path, hosted_proven=True)
    assert closeout.route(card.task) is None and card.cycle()
    with transaction() as (state, _):
        current = state["tasks"][0]
        assert current["status"] == "review_approved"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    assert api.load_archived_snapshot("prior")["task"]["status"] == "done"


def test_supervisor_verifies_a_bridge_card_without_config_environment(sandbox, monkeypatch, tmp_path):
    seen = []

    def registered(api_, live):
        seen.append(live)
        raise ValueError("bridge check reached")

    card = paused_card(sandbox, monkeypatch, tmp_path,
                       prepare=lambda task: task.update(dev_bridge={"packet_id": "p"}))
    monkeypatch.delenv("PANTHEON_LIVE_SUPERVISOR_CONFIG")
    monkeypatch.setattr(closeout.plan, "_registered_dev_repos", registered)
    assert not card.cycle()
    assert seen == [card.config]


def test_admitted_bridge_card_verifies_with_supervisor_config_only(sandbox, monkeypatch):
    task = admitted_task(monkeypatch)
    sandbox(task)
    live = json.loads(Path(os.environ["PANTHEON_LIVE_SUPERVISOR_CONFIG"]).read_text())
    monkeypatch.delenv("PANTHEON_LIVE_SUPERVISOR_CONFIG")
    with pytest.raises(KeyError, match="PANTHEON_LIVE_SUPERVISOR_CONFIG"):
        closeout._unreserved(api, task, owner_unavailable=True)
    closeout._unreserved(api, task, owner_unavailable=True, live=live)


def test_supervisor_reads_approvals_from_its_configured_log(sandbox, monkeypatch, tmp_path):
    card = paused_card(sandbox, monkeypatch, tmp_path)
    events = list(api._activity_events_across_sources(api.LOG_FILE))
    configured = tmp_path / "configured-activity.jsonl"
    read = []

    def history(path, **kwargs):
        read.append(path)
        return iter(events if path == configured else [])

    monkeypatch.setattr(api, "_activity_events_across_sources", history)
    card.config["paths"]["activity_log"] = str(configured)
    assert card.cycle()
    assert read == [configured]


@pytest.mark.parametrize("extra,closes", [(None, True), ("operator", False)])
def test_unavailable_owner_with_hosted_proof_never_wedges(
        sandbox, monkeypatch, tmp_path, extra, closes):
    def pending(task):
        task["completion_tracks"]["functional"] = {"status": "pending"}
        if extra:
            task["completion_tracks"][extra] = {"status": "pending"}

    card = paused_card(sandbox, monkeypatch, tmp_path, hosted_proven=True, prepare=pending)
    before = store.load_snapshot(card.journal)
    assert card.cycle() is closes
    if not closes:
        assert store.load_snapshot(card.journal) == before
        return
    with transaction() as (state, _):
        current = state["tasks"][0]
        assert current["completion_tracks"]["functional"]["status"] == "done"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    assert api.load_archived_snapshot("prior")["task"]["status"] == "done"


@pytest.mark.parametrize("missing", [None, ""])
@pytest.mark.parametrize("field", ["owner", "head_sha", "merge_commit_sha"])
def test_unavailable_marker_requires_every_identity(field, missing):
    task = dict(owner="Codex", review_binding={"head_sha": "a"},
                integration_receipt={"head_sha": "a", "merge_commit_sha": "c"},
                unavailable_owner_closeout=dict(owner="Codex", head_sha="a", merge_commit_sha="c"))
    assert closeout.unavailable_owner_marker(task)
    records = [task["unavailable_owner_closeout"]] + {
        "owner": [task], "head_sha": [task["review_binding"], task["integration_receipt"]],
        "merge_commit_sha": [task["integration_receipt"]]}[field]
    for record in records:
        record[field] = missing
    assert not closeout.unavailable_owner_marker(task)


@pytest.mark.parametrize("case", [
    "owner_available", "unmerged", "other_head", "reopen", "reopen_tag", "no_approval",
    "no_proof_tag", "manual_hold", "operator_hold", "operator_pause", "paused", "waiting_for",
    "blocker"])
def test_unavailable_owner_refusals(sandbox, monkeypatch, tmp_path, case):
    card = paused_card(sandbox, monkeypatch, tmp_path, case=case)
    before = store.load_snapshot(card.journal)
    assert not card.cycle() and not card.cycle()
    assert store.load_snapshot(card.journal) == before


@pytest.mark.parametrize("hosted", [None, "pending", "external_wait"])
def test_unavailable_marker_never_skips_hosted_acceptance(sandbox, monkeypatch, tmp_path, hosted):
    card = paused_card(sandbox, monkeypatch, tmp_path)
    task = card.task
    task[closeout.UNAVAILABLE_OWNER] = dict(
        owner="Codex", head_sha="a" * 40,
        merge_commit_sha=task["integration_receipt"]["merge_commit_sha"])
    if hosted:
        task["completion_tracks"] = {"hosted": {"status": hosted}}
    assert closeout.route(task) is None


def test_review_approved_is_still_not_resumable(sandbox, monkeypatch, tmp_path):
    card = paused_card(sandbox, monkeypatch, tmp_path)
    with pytest.raises(SystemExit, match="resume_integration"), transaction() as (state, _):
        api.command_resume_integration(state, ["prior", "resume"])


def test_installed_adapter_finishes_unavailable_owner_card(sandbox, monkeypatch, tmp_path):
    # Pantheon's supervisor must be imported before the adapter's namesake is on the path.
    card = paused_card(sandbox, monkeypatch, tmp_path)
    assert card.cycle()
    manager(monkeypatch)
    import merged_recovery
    monkeypatch.setattr(merged_recovery.evidence, "verified_dev_deployment", lambda *a: card.receipt)

    def poll():
        return merged_recovery.poll_taskstore(
            config(tmp_path), api.load_state(), {"workers": {}}, lambda: None)

    first = poll()
    assert first["prior"]["status"] == "review_approved", first
    second = poll()
    assert second["prior"]["status"] == "done", second


# ---------------------------------------------------------------------------
# unavailable-owner-closeout-reassigned-recovery
# ---------------------------------------------------------------------------

REASSIGNED_RECEIPT_ID = (
    "lost-lease-bb7fecae631b7fceb542f72eafee2ff9a509dc4304b2986ca26e97046d95d140"
)
REASSIGNED_POINTER = {
    "receipt_id": REASSIGNED_RECEIPT_ID,
    "status": "reassigned",
    "task_generation": 3,
    "fence_generation": 4,
    "replacement_generation": 4,
}


def reassigned_paused_card(
    sandbox,
    monkeypatch,
    tmp_path,
    *,
    case="",
    hosted_proven=False,
    queue_record=None,
    runtime_extra=None,
    prepare=None,
):
    def _prepare(task):
        task["generation"] = 4
        task["worker_recovery"] = deepcopy(REASSIGNED_POINTER)
        if isinstance(task.get("integration_receipt"), dict):
            task["integration_receipt"]["task_generation"] = 2
        if prepare:
            prepare(task)

    card = paused_card(
        sandbox,
        monkeypatch,
        tmp_path,
        case=case,
        hosted_proven=hosted_proven,
        prepare=_prepare,
    )
    default_queue_record = {
        "status": "pending",
        "intent": {
            "event_id": "evt-codex-pending",
            "event_key": "key-codex-pending",
            "task_id": "prior",
            "task_generation": 4,
            "reason": "owned_finalize_dispatch",
            "target_agent": "codex",
            "target_display_name": "Codex",
        },
    }
    card.state["queue"] = {
        "events": {
            "evt-codex-pending": (
                deepcopy(queue_record) if queue_record is not None else default_queue_record
            )
        }
    }
    card.state["supervisor"] = {
        "runtime_phase_reservations": {
            "apply_post_dispatch_maintenance": {
                "token": "phase-maintenance-1",
                "reserved_at": api.iso_now(),
            }
        }
    }
    if runtime_extra:
        for k, v in runtime_extra.items():
            card.state[k] = deepcopy(v)
    api.ORCHESTRATOR_STATE_FILE.write_text(json.dumps(card.state))
    return card


def test_unavailable_owner_reassigned_recovery_enters_acceptance_and_closes(
    sandbox, monkeypatch, tmp_path
):
    card = reassigned_paused_card(sandbox, monkeypatch, tmp_path)
    frozen_keys = FROZEN + ("worker_recovery",)

    assert card.cycle()
    after_first = store.load_snapshot(card.journal)
    item = after_first["state"]["tasks"][0]
    assert item["status"] == "blocked" and item["waiting_for"] == "Human/Ops"
    assert {k: item.get(k) for k in frozen_keys} == {k: card.task.get(k) for k in frozen_keys}
    assert item["completion_tracks"]["functional"]["status"] == "done"
    assert item["completion_tracks"]["hosted"]["status"] == "external_wait"
    assert after_first["state"]["blockers"][0]["kind"] == "external"
    assert after_first["state"]["handoffs"][0]["status"] == "done"

    assert not card.cycle()
    assert store.load_snapshot(card.journal) == after_first

    # Retire the stale pending Codex queue event through the supervisor's normal
    # queue reconciliation, clear the finished maintenance phase reservation,
    # and persist the settled runtime snapshot before hosted resume.
    assert card.supervisor.reconcile_queue_intents(card.config, card.state)
    assert card.state["queue"]["events"]["evt-codex-pending"]["status"] == "completed"
    card.state["supervisor"].pop("runtime_phase_reservations", None)
    api.ORCHESTRATOR_STATE_FILE.write_text(json.dumps(card.state))

    with transaction() as (state, _):
        current = state["tasks"][0]
        assert closeout.route(current) == "resume_integration"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    resumed = saved_board(card)["tasks"][0]
    assert resumed["status"] == "review_approved" and resumed["owner"] == "Codex"
    assert {k: resumed.get(k) for k in frozen_keys} == {k: card.task.get(k) for k in frozen_keys}
    assert not card.cycle()

    with transaction() as (state, _):
        current = state["tasks"][0]
        assert closeout.route(current) == "reconcile_merged_done"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    archived = api.load_archived_snapshot("prior")["task"]
    assert archived["status"] == "done" and not saved_board(card)["tasks"]
    assert {k: archived.get(k) for k in frozen_keys} == {k: card.task.get(k) for k in frozen_keys}


@pytest.mark.parametrize("refusal", [
    "pending_recovery",
    "repl_gen_future",
    "repl_gen_zero",
    "inverted_gens",
    "empty_receipt_id",
    "future_integration_receipt",
    "running_worker",
    "recovery_pending_worker",
    "unattributable_worker",
    "active_lease",
    "bare_lease",
    "released_lease",
    "borrowed_lease",
    "queue_started",
    "queue_launching",
    "queue_retry_backoff",
    "queue_lease_owner",
    "queue_run_id",
    "queue_other_actor",
    "queue_missing_actor",
    "queue_unattributable",
    "phase_task_id",
    "phase_launch_intent",
    "phase_launch_receipt",
    "receipt_pending",
    "receipt_active_worker",
    "receipt_other_actor",
])
def test_unavailable_owner_reassigned_recovery_refusals(
    sandbox, monkeypatch, tmp_path, refusal
):
    queue_record = None
    runtime_extra = None

    def _prepare(task):
        if refusal == "pending_recovery":
            task["worker_recovery"] = {
                "receipt_id": REASSIGNED_RECEIPT_ID,
                "status": "pending",
                "task_generation": 3,
                "fence_generation": 4,
            }
        elif refusal == "repl_gen_future":
            task["worker_recovery"]["replacement_generation"] = 5
        elif refusal == "repl_gen_zero":
            task["worker_recovery"]["replacement_generation"] = 0
        elif refusal == "inverted_gens":
            task["worker_recovery"]["task_generation"] = 4
            task["worker_recovery"]["fence_generation"] = 3
        elif refusal == "empty_receipt_id":
            task["worker_recovery"]["receipt_id"] = ""
        elif refusal == "future_integration_receipt":
            task["integration_receipt"]["task_generation"] = 5

    if refusal == "running_worker":
        runtime_extra = {"workers": {"w1": {"task_id": "prior", "status": "running"}}}
    elif refusal == "recovery_pending_worker":
        runtime_extra = {"workers": {"w1": {"task_id": "prior", "status": "recovery_pending"}}}
    elif refusal == "unattributable_worker":
        runtime_extra = {"workers": {"w1": {"status": "running"}}}
    elif refusal == "active_lease":
        runtime_extra = {
            "worker_worktrees": {"leases": {"prior": {"task_id": "prior", "active": True}}}
        }
    elif refusal == "bare_lease":
        runtime_extra = {"worker_worktrees": {"leases": {"prior": {"task_id": "prior"}}}}
    elif refusal == "released_lease":
        runtime_extra = {
            "worker_worktrees": {
                "leases": {
                    "prior": {
                        "task_id": "prior",
                        "workspace_task_id": "prior",
                        "active": False,
                        "released": True,
                        "status": "released",
                        "branch": "task/prior",
                        "path": "/tmp/fixture",
                        "status_root": str(api.STATUS_ROOT),
                        "source_root": str(api.STATUS_ROOT),
                        "repository_id": "pantheon",
                        "base_ref": "origin/dev",
                        "base_sha": "c" * 40,
                        "last_used_at": api.iso_now(),
                        "last_queue_event_id": "evt-done",
                    }
                }
            }
        }
    elif refusal == "borrowed_lease":
        runtime_extra = {
            "worker_worktrees": {
                "leases": {"other": {"task_id": "other", "workspace_task_id": "prior"}}
            }
        }
    elif refusal in ("queue_started", "queue_launching", "queue_retry_backoff"):
        queue_record = {
            "status": refusal.removeprefix("queue_"),
            "intent": {
                "event_id": "evt-codex-pending",
                "task_id": "prior",
                "target_agent": "codex",
                "target_display_name": "Codex",
            },
        }
    elif refusal == "queue_lease_owner":
        queue_record = {
            "status": "pending",
            "lease_owner": "w1",
            "intent": {
                "event_id": "evt-codex-pending",
                "task_id": "prior",
                "target_agent": "codex",
                "target_display_name": "Codex",
            },
        }
    elif refusal == "queue_run_id":
        queue_record = {
            "status": "pending",
            "run_id": "w1",
            "intent": {
                "event_id": "evt-codex-pending",
                "task_id": "prior",
                "target_agent": "codex",
                "target_display_name": "Codex",
            },
        }
    elif refusal == "queue_other_actor":
        queue_record = {
            "status": "pending",
            "intent": {
                "event_id": "evt-codex-pending",
                "task_id": "prior",
                "target_agent": "claude",
                "target_display_name": "Claude",
            },
        }
    elif refusal == "queue_missing_actor":
        queue_record = {
            "status": "pending",
            "intent": {"event_id": "evt-codex-pending", "task_id": "prior"},
        }
    elif refusal == "queue_unattributable":
        queue_record = {"status": "pending", "intent": {"event_id": "evt-orphan"}}
    elif refusal == "phase_task_id":
        runtime_extra = {
            "supervisor": {
                "runtime_phase_reservations": {"launch": {"task_id": "prior"}}
            }
        }
    elif refusal == "phase_launch_intent":
        runtime_extra = {
            "supervisor": {
                "runtime_phase_reservations": {
                    "launch": {"launch_intent": {"task_id": "prior"}}
                }
            }
        }
    elif refusal == "phase_launch_receipt":
        runtime_extra = {
            "supervisor": {
                "runtime_phase_reservations": {
                    "launch": {"launch_receipt": {"worker": {"task_id": "prior"}}}
                }
            }
        }
    elif refusal == "receipt_pending":
        runtime_extra = {
            "worker_recovery_receipts": {REASSIGNED_RECEIPT_ID: {"status": "pending"}}
        }
    elif refusal == "receipt_active_worker":
        runtime_extra = {
            "workers": {"w-old": {"task_id": "other", "status": "running"}},
            "worker_recovery_receipts": {
                REASSIGNED_RECEIPT_ID: {
                    "status": "reassigned",
                    "replacement": {"worker_run_id": "w-old", "agent": "Codex"},
                }
            },
        }
    elif refusal == "receipt_other_actor":
        runtime_extra = {
            "worker_recovery_receipts": {
                REASSIGNED_RECEIPT_ID: {
                    "status": "reassigned",
                    "replacement": {"agent": "Claude"},
                }
            }
        }

    card = reassigned_paused_card(
        sandbox,
        monkeypatch,
        tmp_path,
        queue_record=queue_record,
        runtime_extra=runtime_extra,
        prepare=_prepare,
    )
    before = store.load_snapshot(card.journal)
    assert not card.cycle() and not card.cycle()
    assert store.load_snapshot(card.journal) == before


def test_unavailable_owner_enter_acceptance_requires_clean_runtime(
    sandbox, monkeypatch, tmp_path
):
    card = reassigned_paused_card(sandbox, monkeypatch, tmp_path)
    state = saved_board(card)
    task = state["tasks"][0]
    with pytest.raises(ValueError, match="runtime admission snapshot unavailable"):
        closeout.enter_acceptance(
            api, card.config, state, task, "terminal_quota:codex", runtime=None
        )
    busy_runtime = {
        "version": 2,
        "workers": {"w1": {"task_id": "prior", "status": "running"}},
        "queue": {"events": {}},
    }
    with pytest.raises(ValueError, match="active worker"):
        closeout.enter_acceptance(
            api, card.config, state, task, "terminal_quota:codex", runtime=busy_runtime
        )


def test_unavailable_owner_reassigned_recovery_invariance(
    sandbox, monkeypatch, tmp_path
):
    from rewrite import worker_recovery

    card = reassigned_paused_card(
        sandbox, monkeypatch, tmp_path, case="owner_available"
    )
    before = store.load_snapshot(card.journal)
    assert not card.cycle()
    assert store.load_snapshot(card.journal) == before

    # Global predicates stay strict.
    assert worker_recovery.task_has_active_worker_recovery(card.task) is True
    with pytest.raises(api.DependencyContractBusy, match="has pending worker_recovery"):
        api._dependency_contract_validate_worker_recovery(card.task["id"], card.task)


def test_dev_plan_editable_still_refuses_reassigned_recovery(sandbox):
    pre_dispatch = row("editable", generation=4, worker_recovery=deepcopy(REASSIGNED_POINTER))
    journal = sandbox(pre_dispatch)
    refused(journal, {"next": "note"})


# ---------------------------------------------------------------------------
# unavailable-owner-closeout-hosted-wait
# ---------------------------------------------------------------------------

def no_hosted_duty(task):
    task["artifacts"] = [a for a in task["artifacts"] if not a.startswith("acceptance/")]


def test_unavailable_owner_without_hosted_obligation_is_closed(sandbox, monkeypatch, tmp_path):
    card = paused_card(sandbox, monkeypatch, tmp_path, prepare=no_hosted_duty)
    assert card.cycle()
    board = saved_board(card)
    item = board["tasks"][0]
    assert item["status"] == "review_approved" and not item.get("waiting_for")
    assert "hosted" not in item["completion_tracks"] and not board.get("blockers")
    for _ in range(3):
        assert not card.cycle()
    with transaction() as (state, _):
        current = state["tasks"][0]
        assert closeout.route(current) == "reconcile_merged_done"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    archived = api.load_archived_snapshot("prior")["task"]
    assert archived["status"] == "done" and not saved_board(card)["tasks"]
    assert {k: archived.get(k) for k in FROZEN} == {k: card.task.get(k) for k in FROZEN}


def superseded_wait_card(sandbox, monkeypatch, tmp_path, *, edit=None, prepare=no_hosted_duty):
    """A card exactly as the former unconditional external_wait left it on the board."""
    card = paused_card(sandbox, monkeypatch, tmp_path, prepare=prepare)
    stamp = "2026-12-24T17:37:43Z"
    merge = card.task["integration_receipt"]["merge_commit_sha"]
    message = (f"Landed {merge} with independent approval; Codex unavailable "
               "(terminal_quota:codex). Awaiting hosted acceptance before closeout.")
    with transaction() as (board, _):
        task = board["tasks"][0]
        task["unavailable_owner_closeout"] = dict(
            owner="Codex", head_sha=task["review_binding"]["head_sha"], merge_commit_sha=merge,
            reason="terminal_quota:codex", recorded_at=stamp)
        task["completion_tracks"] = {
            "functional": dict(status="done", evidence=["merge:" + merge],
                               updated_at=stamp, updated_by="Orchestrator"),
            "hosted": dict(status="external_wait", updated_at=stamp, updated_by="Orchestrator")}
        task.update(status="blocked", waiting_for="Human/Ops", next=message)
        api.mark_handoffs_done(board, "prior")
        board["blockers"] = [dict(
            task_id="prior", owner="Codex", waiting_for="Human/Ops", status="open",
            kind="external", blocker_kind="external", message=message, created_at=stamp,
            task_generation=api.task_assignment_generation(task))]
        if edit:
            edit(board)
        api.sync_all(board, refresh_views=False)
    card.task = saved_board(card)["tasks"][0]
    return card


def test_superseded_wait_is_released_and_closed(sandbox, monkeypatch, tmp_path):
    card = superseded_wait_card(sandbox, monkeypatch, tmp_path)
    assert card.cycle()
    board = saved_board(card)
    item = board["tasks"][0]
    assert item["status"] == "review_approved" and not item.get("waiting_for")
    assert "hosted" not in item["completion_tracks"]
    assert all(b["status"] == "resolved" for b in board["blockers"])
    for _ in range(3):
        assert not card.cycle()
    with transaction() as (state, _):
        current = state["tasks"][0]
        assert closeout.route(current) == "reconcile_merged_done"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    archived = api.load_archived_snapshot("prior")["task"]
    assert archived["status"] == "done" and not saved_board(card)["tasks"]
    assert {k: archived.get(k) for k in FROZEN} == {k: card.task.get(k) for k in FROZEN}


def _hosted_field(**fields):
    return lambda board: board["tasks"][0]["completion_tracks"]["hosted"].update(fields)


@pytest.mark.parametrize("edit", [
    _hosted_field(required_probes=["probe:round-trip"]),
    _hosted_field(message="deploy still outstanding"),
    _hosted_field(updated_by="Human/Ops"),
    _hosted_field(updated_at="2026-12-24T18:00:00Z"),
    lambda board: board["tasks"][0]["artifacts"].append("acceptance/probes/round-trip"),
    lambda board: board["tasks"][0]["artifacts"].append("acceptance/probes"),
    lambda board: board["tasks"][0].update(manual_hold=True),
    lambda board: board["tasks"][0].update(next="Human/Ops is checking this"),
    lambda board: board["tasks"][0].update(waiting_for="Antigravity"),
    lambda board: board["blockers"][0].update(message="operator hold"),
    lambda board: board["blockers"][0].update(requested_artifacts=["src/x.py"]),
    lambda board: board["blockers"].append(dict(board["blockers"][0], message="second")),
], ids=["required_probes", "tracked", "other_writer", "later_update", "probe", "probe_dir",
        "manual_hold", "next", "waiting_for", "blocker_text", "scope_request", "second_blocker"])
def test_other_waits_are_never_released(sandbox, monkeypatch, tmp_path, edit):
    card = superseded_wait_card(sandbox, monkeypatch, tmp_path, edit=edit)
    before = store.load_snapshot(card.journal)
    assert not card.cycle() and not card.cycle()
    assert store.load_snapshot(card.journal) == before


@pytest.mark.parametrize("declared,artifacts,missing", [
    ({"status": "pending"}, [], True),
    ({"status": "pending", "required_probes": ["probe:round-trip"]}, [], False),
    (None, ["acceptance/probes/round-trip"], False),
    (None, ["pantheon:acceptance/probes"], True),
])
def test_declared_hosted_obligation_keeps_waiting(
        sandbox, monkeypatch, tmp_path, declared, artifacts, missing):
    def declare(task):
        no_hosted_duty(task)
        task["artifacts"] += artifacts
        if declared:
            task["completion_tracks"] = {"hosted": deepcopy(declared)}

    card = paused_card(sandbox, monkeypatch, tmp_path, prepare=declare)
    # The owner's own `done` owes the same proof for a declared track.
    if declared:
        with pytest.raises(SystemExit, match="declared hosted completion"):
            api.validate_hosted_completion(card.task)
    assert card.cycle()
    item = saved_board(card)["tasks"][0]
    assert item["status"] == "blocked" and item["waiting_for"] == "Human/Ops"
    hosted = item["completion_tracks"]["hosted"]
    assert hosted["status"] == "external_wait"
    assert hosted.get("required_probes") == (declared or {}).get("required_probes")
    assert ("Missing completion_tracks.hosted.required_probes" in item["next"]) is missing
    # A new wait is never mistaken for a superseded one.
    before = store.load_snapshot(card.journal)
    assert not card.cycle() and closeout.route(item) != "reconcile_merged_done"
    assert store.load_snapshot(card.journal) == before


def test_installed_adapter_closes_superseded_wait(sandbox, monkeypatch, tmp_path):
    card = superseded_wait_card(sandbox, monkeypatch, tmp_path)
    assert card.cycle()
    manager(monkeypatch)
    import merged_recovery

    result = merged_recovery.poll_taskstore(
        config(tmp_path), api.load_state(), {"workers": {}}, lambda: None)
    assert result["prior"]["status"] == "done", result


# ---------------------------------------------------------------------------
# hosted-done-blocked-closeout-release
# ---------------------------------------------------------------------------

PROBE_NOTE = (" Missing completion_tracks.hosted.required_probes "
              "or an acceptance/probes/<name> artifact.")


def recover_owner(card):
    card.state["delivery_health"]["accounts"].clear()
    assert not card.supervisor.assignment_terminal_unavailability(card.config, card.state, "Codex")


def proven_wait_card(sandbox, monkeypatch, tmp_path, *, edit=None, prepare=None):
    """The closeout writes its own hosted wait, then the milestone is recorded done."""
    card = paused_card(sandbox, monkeypatch, tmp_path, prepare=prepare)
    assert card.cycle()
    monkeypatch.setenv("AI_NAME", "Human/Ops")
    monkeypatch.setenv("TASK_MILESTONE_EVIDENCE", "run:1")
    with transaction() as (board, _):
        api.command_milestone(board, ["prior", "hosted", "done", "hosted proof recorded"])
        if edit:
            edit(board)
        api.sync_all(board, refresh_views=False)
    monkeypatch.setenv("AI_NAME", "Orchestrator")
    card.task = saved_board(card)["tasks"][0]
    return card


@pytest.mark.parametrize("recovered", [False, True], ids=["owner_paused", "owner_recovered"])
@pytest.mark.parametrize("probes", [False, True], ids=["probe_note", "probes"])
def test_proven_wait_is_released_and_closed(sandbox, monkeypatch, tmp_path, recovered, probes):
    def declare(task):
        if not probes:
            no_hosted_duty(task)
            task["completion_tracks"] = {"hosted": {"status": "pending"}}

    card = proven_wait_card(sandbox, monkeypatch, tmp_path, prepare=declare)
    held = saved_board(card)
    item = held["tasks"][0]
    assert item["status"] == "blocked" and item["next"] == "hosted proof recorded"
    assert held["blockers"][0]["message"].endswith(PROBE_NOTE) is not probes
    # Neither pre-existing route takes the card, which is what stalled it.
    assert closeout.route(item) is None
    if recovered:
        recover_owner(card)
    assert card.cycle()
    board = saved_board(card)
    released = board["tasks"][0]
    assert released["status"] == "review_approved" and not released.get("waiting_for")
    kept = (*FROZEN, "unavailable_owner_closeout")
    assert {k: released.get(k) for k in kept} == {k: card.task.get(k) for k in kept}
    assert released["completion_tracks"] == card.task["completion_tracks"]
    assert [dict(b, status="open", resolved_at=None) for b in board["blockers"]] == [
        dict(held["blockers"][0], resolved_at=None)]
    assert board["blockers"][0]["status"] == "resolved"
    assert card.state["queue"]["events"] == {}
    before = store.load_snapshot(card.journal)
    for _ in range(3):
        assert not card.cycle()
    assert store.load_snapshot(card.journal) == before
    with transaction() as (state, _):
        current = state["tasks"][0]
        assert closeout.route(current) == "reconcile_merged_done"
        apply(state, current, card.receipt)
        api.sync_all(state, refresh_views=False)
    archived = api.load_archived_snapshot("prior")["task"]
    assert archived["status"] == "done" and not saved_board(card)["tasks"]
    assert {k: archived.get(k) for k in FROZEN} == {k: card.task.get(k) for k in FROZEN}


def _board_task(**fields):
    return lambda board: board["tasks"][0].update(fields)


@pytest.mark.parametrize("recovered", [False, True], ids=["owner_paused", "owner_recovered"])
@pytest.mark.parametrize("edit", [
    _hosted_field(status="external_wait"),
    _hosted_field(evidence=[]),
    _hosted_field(evidence="run:1"),
    _board_task(manual_hold=True),
    _board_task(waiting_for="Antigravity"),
    _board_task(review_binding={"head_sha": "f" * 40}),
    _board_task(unavailable_owner_closeout=None),
    lambda board: board["tasks"][0]["unavailable_owner_closeout"].update(merge_commit_sha="f" * 40),
    lambda board: board["tasks"][0]["completion_tracks"].update(extra={"status": "pending"}),
    lambda board: board["blockers"][0].update(message="operator hold"),
    lambda board: board["blockers"][0].update(requested_artifacts=["src/x.py"]),
    lambda board: board["blockers"].append(dict(board["blockers"][0], message="second")),
    lambda board: board["blockers"].clear(),
], ids=["not_done", "no_evidence", "malformed_evidence", "manual_hold", "waiting_for",
        "other_head", "no_marker", "other_merge", "other_track", "blocker_text",
        "scope_request", "second_blocker", "no_blocker"])
def test_unproven_or_held_waits_stay(sandbox, monkeypatch, tmp_path, edit, recovered):
    card = proven_wait_card(sandbox, monkeypatch, tmp_path, edit=edit)
    if recovered:
        recover_owner(card)
    before = store.load_snapshot(card.journal)
    assert not card.cycle() and not card.cycle()
    assert store.load_snapshot(card.journal) == before


@pytest.mark.parametrize("busy", ["worker", "lease"])
def test_proven_wait_keeps_runtime_and_handoff_fences(sandbox, monkeypatch, tmp_path, busy):
    card = proven_wait_card(sandbox, monkeypatch, tmp_path)
    recover_owner(card)
    if busy == "worker":
        card.state["workers"]["w1"] = {"task_id": "prior", "status": "running"}
    else:
        card.state["worker_worktrees"] = {"leases": {"prior": {"task_id": "prior", "active": True}}}
    before = store.load_snapshot(card.journal)
    assert not card.cycle() and not card.cycle()
    assert store.load_snapshot(card.journal) == before
