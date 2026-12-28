"""A landed approval whose unavailable owner shares the reviewer's model family.

Modelled on TEMPLATE-SEARCH-RUN-BUDGET-20261224, on an isolated board only.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
# The root conftest restores `scripts` modules per test module, so this module
# must own the `ai_status` that the supervisor and the borrowed fixtures share.
import ai_status as api
from rewrite import dev_closeout as closeout

# Configured in fallback order: the reviewer and a same-family lane come first.
LANES = {"antigravity": "Antigravity", "antigravity2": "Antigravity2",
         "antigravity3": "Antigravity3", "claude": "Claude", "claude2": "Claude2"}


@pytest.fixture(autouse=True)
def plan_fixtures(monkeypatch):
    # Loaded at run time: importing that suite at collection would leave it
    # holding this module's `ai_status` instead of its own.
    from rewrite import test_dev_plan

    monkeypatch.setattr(test_dev_plan, "api", api)
    globals().update({name: getattr(test_dev_plan, name) for name in (
        "FROZEN", "approved", "saved_board", "store", "transaction")})


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    from rewrite import test_dev_plan

    yield from test_dev_plan.sandbox.__wrapped__(tmp_path, monkeypatch)


def stalled_card(sandbox, monkeypatch, tmp_path, *, case=""):
    # `scripts/` has its own test_supervisor.py.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    import supervisor
    from test_supervisor import config_fixture, healthy_delivery_health

    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "archive fixture"], check=True)
    read_audit = api._activity_events_across_sources
    task, _proof, events = approved(monkeypatch)
    task.update(status="review_approved", owner="Antigravity", reviewer="Antigravity2",
                generation=7, next="Independent review approved for PR #37.",
                worker_recovery=dict(receipt_id="r", status="materialized"))
    task.pop("waiting_for")
    task.pop("completion_tracks")
    task["integration_receipt"]["task_generation"] = 7
    task["github_review_bridge"]["actor"] = "Antigravity2"
    task["artifacts"] = [a for a in task["artifacts"] if not a.startswith("acceptance/")]
    events[0]["agent"] = "Antigravity2"
    authors = ["Claude2", "Claude"]
    if case == "same_family_author":
        authors.append("Antigravity")
    monkeypatch.setattr(api, "_task_commit_agents",
                        lambda *a, **k: [("a" * 40, name, api.iso_now()) for name in authors])
    monkeypatch.setattr(api, "_dependency_contract_validate_worker_recovery", lambda *a: None)
    if case in ("manual_hold", "operator_pause", "waiting_for"):
        task[case] = True
    elif case == "revoked":
        events.append(dict(events[0], type="reopen"))
    elif case == "pinned_acceptance":
        task["acceptance"] = ["Antigravity performs the closeout"]
    blockers = ([dict(task_id="prior", owner="Antigravity", waiting_for="Human/Ops", status="open")]
                if case == "blocker" else [])
    handoff = {"task_id": "prior", "from": "Antigravity2", "to": "Antigravity", "status": "pending",
               "message": "finalize", "created_at": api.iso_now()}
    journal = sandbox(task, blockers=blockers, handoffs=[handoff])

    config = config_fixture()
    config.setdefault("paths", {}).update(api.load_config()["paths"],
                                          activity_log=str(api.LOG_FILE),
                                          status_file=str(api.STATUS_FILE))
    config["task_state_store"] = {"mode": "authoritative", "event_log": str(journal)}
    config["branch_workflow"] = {"dev_branch": "dev"}
    config["agents"] = {
        key: dict(id=key, display_name=name, provider=key, adapter="codex", max_parallel=2)
        for key, name in LANES.items()}
    config["providers"] = {key: dict(delivery_mode="codex", account=f"{key}-account")
                           for key in LANES}
    config["ready_dispatcher"]["max_concurrent_per_account"] = {
        f"{key}_account": 2 for key in LANES}
    config["worker_reassignment"]["owner_fallbacks"] = {
        "Antigravity": [name for name in LANES.values() if name != "Antigravity"]}
    config["worker_reassignment"]["reviewer_fallbacks"] = {}
    health = healthy_delivery_health(config)
    down = ["antigravity"]
    if case == "no_successor":
        down += ["claude", "claude2"]
    for agent in down:
        health["accounts"][supervisor.agent_account_id(config, agent)] = dict(
            state="retry_after", reason_kind="quota_terminal", retry_at="2999-01-01T00:00:00Z")
    state = {"version": 2, "workers": {}, "queue": {"events": {}}, "delivery_health": health}
    if case == "in_flight_worker":
        state["workers"] = {"run": dict(status="running", task_id="prior", agent_id="claude")}
    monkeypatch.setattr(supervisor, "worker_worktree_source_root", lambda *a, **k: api.STATUS_ROOT)
    monkeypatch.setattr(supervisor, "validate_task_repository_scope", lambda *a: "pantheon")

    def drain(_config):
        with transaction() as (board, _):
            # What `ai_status.py recover` does: a pending outbox stops every pass.
            api.recover_status_activity_outbox(board)
            api.sync_all(board, refresh_views=False)
        return True

    monkeypatch.setattr(supervisor, "sync_status_pipeline", drain)
    supervisor._APPROVED_CLOSEOUT_REFUSALS.clear()

    def cycle():
        changed = supervisor.reconcile_unavailable_assignments(config, state)
        return supervisor.reconcile_unavailable_approved_closeouts(config, state) or changed

    def refusals():
        return [e["message"] for e in read_audit(api.LOG_FILE, source="test")
                if e.get("type") == "approved_closeout_owner_unavailable_refused"]

    return SimpleNamespace(supervisor=supervisor, config=config, state=state, task=deepcopy(task),
                           journal=journal, cycle=cycle, refusals=refusals, health=health,
                           events=events, read_audit=read_audit)


def reassignments(card):
    return [e for e in card.read_audit(api.LOG_FILE, source="test")
            if e.get("type") == "task_reassigned"]


def test_closeout_check_still_refuses_an_owner_of_the_reviewer_family(sandbox, monkeypatch, tmp_path):
    card = stalled_card(sandbox, monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="unverified independent reviewer family"):
        closeout.verify_unavailable_closeout(
            api, card.config, card.task, api.STATUS_ROOT, runtime=card.state)


def test_two_cycles_hand_the_landed_card_to_one_cross_family_owner(sandbox, monkeypatch, tmp_path):
    card = stalled_card(sandbox, monkeypatch, tmp_path)
    assert card.cycle()
    after_first = store.load_snapshot(card.journal)
    assert not card.cycle()
    assert store.load_snapshot(card.journal) == after_first
    assert not card.refusals()

    board = after_first["state"]
    item = board["tasks"][0]
    assert item["owner"] == "Claude" and item["generation"] == 8
    assert item["status"] == "review_approved" and not item.get("waiting_for")
    kept = [k for k in FROZEN if k not in ("owner", "generation")]
    assert {k: item.get(k) for k in kept} == {k: card.task.get(k) for k in kept}
    assert item["next"].startswith(card.task["next"])
    pending = [h for h in board["handoffs"] if h["status"] != "done"]
    assert [(h["from"], h["to"]) for h in pending] == [("Antigravity2", "Claude")]
    assert len(reassignments(card)) == 1

    # The recorded approval still binds with the reassignment in the audit, and
    # the owner's own `done` gate accepts the audited hop.
    card.events.extend(reassignments(card))
    closeout._approval_history(api, item)
    monkeypatch.setattr(api, "_activity_events_across_sources", card.read_audit)
    hop = api._verified_done_owner_reassignment(
        item, commit_owner="Antigravity", current_owner="Claude",
        commit_timestamp="2026-01-01T00:00:00Z")
    assert hop["hops"] == 1

    # The ordinary planner gives the successor exactly one closeout dispatch.
    planned = []

    def queue(_config, event):
        planned.append(event)
        card.state["queue"]["events"]["evt"] = dict(
            status="queued", intent=dict(event, event_id="evt", event_key=event["key"]))
        return True

    for _ in range(2):
        card.supervisor.dispatch_ready_tasks(
            card.config, card.state, status_snapshot=board, live_total_snapshot=0,
            event_sink=queue)
    assert [(e["task_id"], e["target_agent"], e["reason"]) for e in planned] == [
        ("prior", "Claude", "owned_finalize_dispatch")]


def test_replaced_card_still_closes_if_the_successor_is_lost(sandbox, monkeypatch, tmp_path):
    card = stalled_card(sandbox, monkeypatch, tmp_path)
    assert card.cycle()
    card.health["accounts"][card.supervisor.agent_account_id(card.config, "claude")] = dict(
        state="retry_after", reason_kind="quota_terminal", retry_at="2999-01-01T00:00:00Z")
    assert card.cycle(), card.refusals()
    item = saved_board(card)["tasks"][0]
    assert item["owner"] == "Claude" and closeout.route(item) == "reconcile_merged_done"


@pytest.mark.parametrize("case,reason", [
    ("same_family_author", "unverified independent reviewer family"),
    ("revoked", "invalid approval history"),
    ("in_flight_worker", None),
    ("manual_hold", "reserved work, hold or outstanding review"),
    ("operator_pause", "reserved work, hold or outstanding review"),
    ("waiting_for", "not an approved closeout awaiting its owner"),
    ("blocker", "outstanding handoff or blocker"),
    ("pinned_acceptance", "owner replacement refused"),
    ("no_successor", "no available owner outside the reviewer's model family"),
])
def test_unsafe_cards_keep_their_owner(sandbox, monkeypatch, tmp_path, case, reason):
    card = stalled_card(sandbox, monkeypatch, tmp_path, case=case)
    before = store.load_snapshot(card.journal)
    assert not card.cycle() and not card.cycle()
    assert store.load_snapshot(card.journal) == before
    assert card.refusals() == ([reason] if reason else [])


def test_disabled_reassignment_keeps_the_owner(sandbox, monkeypatch, tmp_path):
    card = stalled_card(sandbox, monkeypatch, tmp_path)
    card.config["worker_reassignment"]["enabled"] = False
    before = store.load_snapshot(card.journal)
    assert not card.cycle()
    assert store.load_snapshot(card.journal) == before


def test_health_refresh_covers_the_successor_lanes(sandbox, monkeypatch, tmp_path):
    card = stalled_card(sandbox, monkeypatch, tmp_path)
    # A cold successor lane would never become eligible without a refresh.
    card.health["endpoints"].pop("claude")
    targets = card.supervisor.unavailable_assignment_fallback_refresh_targets(
        card.config, card.state, saved_board(card))
    assert "claude" in {t["id"] for t in targets}


# The live card's commit authors in order, without and with the evidence
# compaction by the reviewer's family (d268dc01f1).
CLAUDE_AUTHORS = ("Claude2", "Claude", "Claude", "Claude")


@pytest.mark.parametrize("authors,refused", [
    (CLAUDE_AUTHORS, []),
    (CLAUDE_AUTHORS + ("Antigravity",), ["unverified independent reviewer family"]),
    (CLAUDE_AUTHORS + ("import",), ["unverified independent reviewer family"]),
    (CLAUDE_AUTHORS + ("automatic",), []),
    (CLAUDE_AUTHORS + ("resolution",), ["unverified independent reviewer family"]),
    (("resolution",), ["unverified independent reviewer family"]),
    (("git-only",), ["unverified independent reviewer family"]),
])
def test_real_recovery_and_trailers_decide_the_replacement(
        sandbox, monkeypatch, tmp_path, authors, refused):
    real_reader = api._task_commit_agents
    real_recovery = api._dependency_contract_validate_worker_recovery
    card = stalled_card(sandbox, monkeypatch, tmp_path)
    with transaction() as (board, _):
        board["tasks"][0]["worker_recovery"] = dict(
            receipt_id="lost-lease-" + "6" * 64, status="materialized",
            task_generation=3, fence_generation=4, replacement_generation=5)
        api.sync_all(board, refresh_views=False)

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=api.STATUS_ROOT, check=True, capture_output=True, text=True).stdout.strip()

    base = git("rev-parse", "HEAD")
    for agent in authors:
        if agent in {"automatic", "resolution"}:
            head = git("rev-parse", "HEAD")
            git("checkout", "--detach", base)
            git("commit", "--allow-empty", "-m", "base refresh")
            base = git("rev-parse", "HEAD")
            git("checkout", "--detach", head)
            git("merge", "--no-ff", "--no-commit", base)
            if agent == "resolution":
                (api.STATUS_ROOT / "resolution").write_text("manual change")
                git("add", "resolution")
            # The merge-only case has an independent author but no owner trailer.
            worker = "Claude" if len(authors) == 1 else "Antigravity"
            git("commit", "--author", f"{worker} <{worker.lower()}-agent@pantheon.local>", "-m", "merge")
            continue
        if agent == "git-only":
            git("commit", "-q", "--allow-empty", "--author", "Claude <claude-agent@pantheon.local>",
                "-m", "prior: work\n\nTask-ID: prior\nReviewer: Antigravity2")
            continue
        attribution = []
        if agent == "import":
            agent = "Claude"
            attribution = ["--author", "Antigravity <antigravity-agent@pantheon.local>"]
        git("commit", "-q", "--allow-empty", *attribution, "-m",
            f"prior: work\n\nLLM-Agent: {agent}\nTask-ID: prior\nReviewer: Antigravity2")
    delivered = dict(base_sha=base, head_sha=git("rev-parse", "HEAD"))
    monkeypatch.setattr(api, "_dependency_contract_validate_worker_recovery", real_recovery)
    # Only the frozen SHAs are substituted; the fixture's binding names no real commit.
    monkeypatch.setattr(api, "_task_commit_agents", lambda task_id, _binding, **kwargs:
                        real_reader(task_id, delivered, **kwargs))

    assert card.cycle() is not bool(refused)
    assert card.refusals() == refused
    assert saved_board(card)["tasks"][0]["owner"] == ("Antigravity" if refused else "Claude")
