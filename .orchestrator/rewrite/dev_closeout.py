"""Dev closeout. Fetch immutable evidence before the write lock, then check the live assignment."""
from collections.abc import Mapping
from pathlib import Path
import re

from common import config_path, display_name_for, normalize_agent_id
from rewrite import dev_plan as plan
from rewrite.dev_plan import _require

# Written only by enter_acceptance. It binds one landed delivery and its owner.
UNAVAILABLE_OWNER = "unavailable_owner_closeout"
_MISSING_PROBE_NOTE = (" Missing completion_tracks.hosted.required_probes "
                       "or an acceptance/probes/<name> artifact.")
_SETTLED_WORKERS = frozenset({"completed", "failed", "superseded"})
_SETTLED_QUEUE = frozenset({
    "completed", "done", "failed", "cancelled", "canceled", "superseded", "skipped", "expired",
})


def unavailable_owner_marker(task):
    record, binding, receipt = (task.get(k) for k in
                                (UNAVAILABLE_OWNER, "review_binding", "integration_receipt"))
    if not all(isinstance(v, dict) for v in (record, binding, receipt)):
        return False
    # Every identity must be present: absent values must never match each other.
    identities = ((record.get("owner"), task.get("owner")),
                  (record.get("head_sha"), binding.get("head_sha")),
                  (record.get("head_sha"), receipt.get("head_sha")),
                  (record.get("merge_commit_sha"), receipt.get("merge_commit_sha")))
    return all(isinstance(a, str) and a and a == b for a, b in identities)


def _hosted_proven(task):
    tracks = task.get("completion_tracks", {})
    hosted = tracks.get("hosted") if isinstance(tracks, Mapping) else None
    return (isinstance(hosted, Mapping) and hosted.get("status") == "done"
            and bool(hosted.get("evidence")))


def _probe_artifacts(task):
    paths = (Path(str(raw).removeprefix("pantheon:")) for raw in task.get("artifacts", []))
    return [p for p in paths if p.parts[:2] == ("acceptance", "probes")]


def _hosted_settled(task):
    """No hosted proof is outstanding.

    As in the owner's own `done` (validate_hosted_completion), a declared hosted
    track must be proven and an undeclared one owes nothing. A task-bound probe
    artifact declares the obligation too.
    """
    tracks = task.get("completion_tracks", {})
    if not isinstance(tracks, Mapping):
        return False
    if "hosted" in tracks:
        return _hosted_proven(task)
    return not _probe_artifacts(task)


def _wait_message(record):
    return (f"Landed {record.get('merge_commit_sha')} with independent approval; "
            f"{record.get('owner')} unavailable ({record.get('reason')}). "
            "Awaiting hosted acceptance before closeout.")


def holds_proven_wait(task):
    """A marked card still blocked although its hosted proof has been recorded.

    Recording the milestone rewrites `next` and the hosted track but leaves the
    block, so enter_acceptance identifies its own wait by the open blocker.
    Releasing it does not depend on the owner staying unavailable.
    """
    return bool(task.get("status") == "blocked" and task.get("waiting_for") == "Human/Ops"
                and task.get("owner") != "Human/Ops"
                and unavailable_owner_marker(task) and _hosted_proven(task))


def _superseded_wait(task):
    """The wait formerly added to every unproven card, though none declared a hosted duty.

    Its track holds nothing but what that write set. Any other hosted field, a
    probe artifact or a changed `next` means someone else owns the wait.
    """
    if not (task.get("status") == "blocked" and task.get("waiting_for") == "Human/Ops"
            and unavailable_owner_marker(task)):
        return False
    record, tracks = task[UNAVAILABLE_OWNER], task.get("completion_tracks")
    hosted = tracks.get("hosted") if isinstance(tracks, Mapping) else None
    return (hosted == dict(status="external_wait", updated_at=record.get("recorded_at"),
                           updated_by="Orchestrator")
            and not _probe_artifacts(task)
            and task.get("next") == _wait_message(record))


def _wait_messages(record):
    """Both texts enter_acceptance can have written for one record."""
    message = _wait_message(record)
    return (message, message + _MISSING_PROBE_NOTE)


def _wait_blocker(api, task, message, created_at):
    return dict(task_id=task["id"], owner=task["owner"], waiting_for="Human/Ops", status="open",
                kind="external", blocker_kind="external", message=message, created_at=created_at,
                task_generation=api.task_assignment_generation(task))


def route(task):
    tracks = task.get("completion_tracks", {})
    if (task.get("status") == "blocked" and task.get("waiting_for") == "Human/Ops"
            and task.get("owner") != "Human/Ops"
            and tracks.get("functional", {}).get("status") == "done"
            and tracks.get("hosted", {}).get("status") == "external_wait"):
        return "resume_integration"
    if task.get("status") == "review_approved" and (
            task.get("owner") == "Human/Ops"
            or unavailable_owner_marker(task) and _hosted_settled(task)):
        return "reconcile_merged_done"


def _canonical_actor(api, live, value):
    if not isinstance(value, str) or not value.strip():
        return ""
    raw = value.strip()
    agents = live.get("agents") if isinstance(live, Mapping) else None
    if isinstance(agents, Mapping):
        agent_id = normalize_agent_id(raw)
        if agent_id and agent_id in agents:
            return display_name_for(live, agent_id)
        raw_cf = raw.casefold()
        for aid, cfg in agents.items():
            if str(aid).casefold() == raw_cf:
                return display_name_for(live, aid)
            if isinstance(cfg, Mapping):
                for field in ("display_name", "name"):
                    if str(cfg.get(field) or "").strip().casefold() == raw_cf:
                        return display_name_for(live, aid)
    return api.canonical_agent_name(raw)


def _validate_worker_recovery(api, task) -> bool:
    """Validate recovery pointer; allow a settled-epoch reassigned pointer only here.

    Returns True only when the reassigned-recovery allowance was used, so
    callers must enforce the full runtime holder fence before proceeding.
    Global recovery predicates in ai_status and worker_recovery stay unchanged.
    """
    try:
        api._dependency_contract_validate_worker_recovery(task["id"], task)
    except api.DependencyContractBusy:
        recovery = task.get(api.WORKER_RECOVERY_TASK_KEY)
        if not isinstance(recovery, Mapping):
            raise
        status = recovery.get("status")
        receipt_id = recovery.get("receipt_id")
        if (not isinstance(status, str) or status.strip() != "reassigned"
                or not isinstance(receipt_id, str) or not receipt_id.strip()):
            raise
        try:
            current_gen = api.task_assignment_generation(task)
        except (TypeError, ValueError, RuntimeError):
            raise
        task_gen = recovery.get("task_generation")
        fence_gen = recovery.get("fence_generation")
        repl_gen = recovery.get("replacement_generation")
        if (type(current_gen) is not int or current_gen < 1
                or any(type(v) is not int for v in (task_gen, fence_gen, repl_gen))
                or not (1 <= task_gen <= fence_gen <= repl_gen == current_gen)):
            raise
        normalized_task = {
            **task,
            api.WORKER_RECOVERY_TASK_KEY: {**recovery, "status": "materialized"},
        }
        api._dependency_contract_validate_worker_recovery(task["id"], normalized_task)
        return True
    return False


def _validate_unavailable_runtime_fence(api, live, runtime, task, *, reassigned_recovery=False):
    """Prove no live worker, lease, reservation, or non-owner delivery holds the task."""
    _require(isinstance(runtime, Mapping) and runtime.get("version") == 2,
             "runtime admission snapshot unavailable")
    key = task["id"]
    owner_actor = _canonical_actor(api, live, task.get("owner"))
    _require(bool(owner_actor), "missing owner identity for runtime fence")

    def _records(value, label):
        _require(isinstance(value, Mapping), f"runtime {label} is malformed")
        for record_key, item in value.items():
            _require(isinstance(item, Mapping), f"runtime {label} record is malformed")
            yield record_key, item

    workers = runtime.get("workers")
    for _run_id, worker in _records(workers, "workers"):
        status = str(worker.get("status") or "").strip()
        if status in _SETTLED_WORKERS:
            continue
        worker_task_id = worker.get("task_id")
        _require(isinstance(worker_task_id, str) and worker_task_id.strip(),
                 "unattributable active worker")
        _require(worker_task_id != key and worker.get("workspace_task_id") != key,
                 f"active worker for {key}")

    queue = runtime.get("queue")
    _require(isinstance(queue, Mapping), "runtime queue is malformed")
    queue_events = queue.get("events")
    for _event_id, record in _records(queue_events, "queue.events"):
        status = str(record.get("status") or "").strip()
        if status in _SETTLED_QUEUE:
            continue
        intent = record.get("intent")
        _require(isinstance(intent, Mapping), "runtime queue intent is malformed")
        intent_task_id = intent.get("task_id")
        _require(isinstance(intent_task_id, str) and intent_task_id.strip(),
                 "unattributable queued intent")
        bound = (
            intent_task_id,
            record.get("task_id"),
            intent.get("workspace_task_id"),
            record.get("workspace_task_id"),
        )
        if key not in bound:
            continue
        _require(status in {"queued", "pending"},
                 "affected task has an in-flight dispatch event")
        _require(intent_task_id == key and record.get("task_id", key) == key,
                 "ambiguous queued delivery for task")
        _require(all(record.get(f) in (None, "") for f in (
            "lease_owner", "run_id", "lease_acquired_at", "lease_expires_at",
        )), "affected task has a leased dispatch event")
        raw_targets = [
            v for v in (
                intent.get("target_display_name"),
                intent.get("target_agent"),
                record.get("target_agent"),
            )
            if isinstance(v, str) and v.strip()
        ]
        _require(bool(raw_targets), "queued delivery missing target actor")
        resolved_targets = [_canonical_actor(api, live, v) for v in raw_targets]
        _require(all(t and t.casefold() == owner_actor.casefold() for t in resolved_targets),
                 "queued delivery targets another actor")

    worktrees = runtime.get("worker_worktrees", {})
    _require(isinstance(worktrees, Mapping), "runtime worktree leases are malformed")
    leases = worktrees.get("leases", {})
    for workspace, lease in _records(leases, "worktree leases"):
        if key not in (workspace, lease.get("task_id"), lease.get("workspace_task_id")):
            continue
        if reassigned_recovery:
            _require(False, "affected task has a worktree lease")
        _require(lease.get("task_id") == lease.get("workspace_task_id") == key
                 and not lease.get("active") and lease.get("released", True) is True
                 and lease.get("status", "released") == "released",
                 "affected task has a worktree lease")
        api._dependency_contract_inactive_worktree_lease(key, task, lease, queue_events)

    supervisor = runtime.get("supervisor", {})
    _require(isinstance(supervisor, Mapping), "runtime supervisor is malformed")
    reservations = supervisor.get("runtime_phase_reservations", {})
    for _name, reservation in _records(reservations, "phase reservations"):
        _require(reservation.get("task_id") != key,
                 "affected task has an off-lock phase reservation")
        for launch_key in ("launch_intent", "launch_receipt"):
            launch = reservation.get(launch_key)
            if launch is None:
                continue
            _require(isinstance(launch, Mapping),
                     f"unattributable off-lock {launch_key}")
            if launch_key == "launch_receipt" and "worker" in launch:
                _require(launch.get("task_id") != key and launch.get("workspace_task_id") != key,
                         "affected task has an off-lock launch reservation")
                worker_payload = launch.get("worker")
                _require(isinstance(worker_payload, Mapping),
                         "runtime launch_receipt worker is malformed")
                launch = worker_payload
            launch_task_id = launch.get("task_id")
            _require(isinstance(launch_task_id, str) and launch_task_id.strip(),
                     "unattributable off-lock launch reservation")
            _require(launch_task_id != key and launch.get("workspace_task_id") != key,
                     "affected task has an off-lock launch reservation")

    if reassigned_recovery:
        receipts = runtime.get("worker_recovery_receipts", {})
        _require(isinstance(receipts, Mapping), "runtime worker_recovery_receipts is malformed")
        receipt_id = str(task[api.WORKER_RECOVERY_TASK_KEY]["receipt_id"]).strip()
        if receipt_id in receipts:
            runtime_receipt = receipts[receipt_id]
            _require(isinstance(runtime_receipt, Mapping)
                     and str(runtime_receipt.get("status") or "").strip() == "reassigned",
                     "runtime worker recovery receipt is not reassigned")
            replacement = runtime_receipt.get("replacement")
            if replacement is not None:
                _require(isinstance(replacement, Mapping),
                         "runtime worker recovery replacement is malformed")
                run_id = replacement.get("worker_run_id")
                if run_id is not None and str(run_id).strip():
                    run_worker = workers.get(str(run_id).strip())
                    _require(isinstance(run_worker, Mapping)
                             and str(run_worker.get("status") or "").strip() in _SETTLED_WORKERS,
                             "runtime worker recovery replacement worker is not settled")
                for field in ("agent", "owner"):
                    raw_actor = replacement.get(field)
                    if raw_actor is not None and str(raw_actor).strip():
                        _require(_canonical_actor(api, live, raw_actor).casefold() == owner_actor.casefold(),
                                 "runtime worker recovery replacement targets another actor")


def _validate_landed_source(api, live, task, *, owner_unavailable=False):
    if not owner_unavailable:
        plan._validate_landed_source(api, live, task)
        return
    receipt = api.integration_receipt.parse_integration_receipt(task.get("integration_receipt"))
    generation = api.task_assignment_generation(task)
    if receipt and 1 <= receipt["task_generation"] < generation:
        _require(api.integration_receipt.integration_receipt_consumes_candidate(task, config=live),
                 "missing or stale landed receipt")
        normalized = {
            **task,
            "integration_receipt": {**task["integration_receipt"], "task_generation": generation},
        }
        plan._validate_landed_source(api, live, normalized)
        return
    plan._validate_landed_source(api, live, task)


def _validate_hosted_wait(api, state, task, *, owner_unavailable=False):
    if owner_unavailable and _validate_worker_recovery(api, task):
        normalized = {
            **task,
            api.WORKER_RECOVERY_TASK_KEY: {
                **task[api.WORKER_RECOVERY_TASK_KEY],
                "status": "materialized",
            },
        }
        plan._validate_hosted_wait(api, state, normalized)
        return
    plan._validate_hosted_wait(api, state, task)


def _unreserved(api, task, *, owner_unavailable=False, live=None) -> bool:
    allow = {"review_file", "review_binding", "delivery_binding", "github_review_bridge",
             "integration_receipt", "merge_sha", "review_evidence", "artifact_conflict_guard"}
    reassigned_recovery = False
    if owner_unavailable:
        # A lost closeout lease of the paused owner is history once it is settled.
        reassigned_recovery = _validate_worker_recovery(api, task)
    _require(not any(task.get(k) for k in plan._RESERVED - allow)
             and (owner_unavailable or not task.get("worker_recovery"))
             and not any(task.get(k) for k in ("execution_resources", "pending_review_decision",
                 "external_acceptance", "acceptance_review_request", "terminal_outcome",
                 "delivery", "reviewer_authored_head", "permission_gate", "authorization_required"))
             and not str(task.get("next", "")).startswith(api.REVIEWER_AUTHORED_HEAD + ":")
             and not api.reviewer_authored_head_hold(task)
             and not any(str(task.get(k, "")).casefold() in plan._SENSITIVE_WORK | {"human_gate", "release"}
                         for k in ("work_class", "task_class"))
             and not str(task.get("gate_status", "")).startswith("pending_human"),
             "reserved work, hold or outstanding review")
    if "dev_bridge" in task:
        # The supervisor passes its config: its environment names no config file.
        plan._verify_bridge(api, task, live=live)
    return reassigned_recovery


def ordinary(api, task, command):
    _require(command and route(task) == command and api.current_actor() == "Orchestrator",
             "not an Orchestrator Dev closeout")
    _unreserved(api, task, owner_unavailable=unavailable_owner_marker(task))
    if command == "reconcile_merged_done":
        _require(not task.get("waiting_for") and all(t["status"] == "done"
                 for t in task.get("completion_tracks", {}).values()), "unfinished Human/Ops obligation")
        api.validate_hosted_completion(task)


def required_probes(task):
    # Only structured requirements or actual probe artifacts, never text in a blocker.
    hosted = task["completion_tracks"]["hosted"]
    ids = set(hosted.get("required_probes", []))
    ids.update("probe:" + p.parts[2] for p in _probe_artifacts(task) if len(p.parts) >= 3)
    _require(ids and all(re.fullmatch(r"(?:probe|check):[\w.-]+", s) and
                         s != "check:deployed-pair-identity" for s in ids),
             "no task-bound deterministic probe: completion_tracks.hosted.required_probes "
         "or an acceptance/probes/<name> artifact is missing")
    return sorted(ids)


def _verify_git(api, task, receipt, root):
    api._github_review_bridge_module()
    import canonical_review_gate_ci as gate

    head, merge = receipt["head_sha"], receipt["merge_commit_sha"]
    repo = receipt["repository"]
    _require(receipt["target_branch"] == "dev" and repo == "ajoe734/pantheon"
             and api.normalize_github_repo_slug(api.run_git_command(
                 ["remote", "get-url", "origin"], cwd=root, failure_message="missing origin")) ==
                 api.normalize_github_repo_slug(repo), "wrong Dev repository")
    api._merged_commit(root, head, merge, label="reviewed head")
    api._merged_commit(root, merge, "origin/dev", label="landed PR")
    authors = api._task_commit_agents(
        task["id"], task["delivery_binding"], repository_root=root, require_trailer=True)
    reviewer = api.agent_family(task["reviewer"])
    names = [name for _, name, _ in authors]
    if task["owner"] != "Human/Ops":
        names.append(task["owner"])
    # Human-authored changes have no model family. Unknown aliases are not humans.
    _require(reviewer and authors and all(
        (name == task["owner"] == "Human/Ops") or (api.agent_family(name) is not None
            and not api.reviewer_conflicts_with_author(task["reviewer"], name))
        for name in names), "unverified independent reviewer family")
    _require(gate.review_proof_tag_exists(repository=repo, head_sha=head)
             and gate.inspect_proof_tag(repository=repo, expected_head_sha=head,
                 ref="refs/tags/" + gate.review_proof_tag_name(
                     decision=gate.REOPEN_DECISION, head_sha=head)).status == "confirmed_absent",
             "missing exact-head proof or unresolved reopen")


def prepare(api, task, command, read_deployment=None):
    """Called only by the local manager. No caller-supplied CLI evidence is accepted."""
    ordinary(api, task, command)
    live = api.load_config()
    _validate_landed_source(api, live, task, owner_unavailable=unavailable_owner_marker(task))
    receipt = task["integration_receipt"]
    _require(task.get("github_review_bridge", {}).get("decision") == "approve",
             "independent approval tag required")
    source = api.STATUS_ROOT
    if command == "resume_integration":
        required = required_probes(task)
    _verify_git(api, task, receipt, source)
    result = dict(command=command, task_id=task["id"], task_digest=api.task_mutation_cas_digest(task),
                  merge=receipt["merge_commit_sha"], head=receipt["head_sha"])
    if command == "resume_integration":
        proof = read_deployment(required)
        _require(proof["stack"] == "healthy" and proof["deployment_verdict"] == "passed"
                 and proof["probes"]["check:deployed-pair-identity"] == "passed"
                 and all(proof["probes"].get(k) == "passed" for k in required)
                 and not any(v == "failed" for v in proof["probes"].values())
                 and all(type(proof[k]) is int and proof[k] > 0 for k in
                         ("run", "attempt", "release_artifact", "verdict_artifact"))
                 and all(re.fullmatch("[a-f0-9]{40}", proof[k]) for k in
                         ("backend_sha", "frontend_sha", "workflow_sha")), "incomplete Dev receipt")
        api._merged_commit(source, result["merge"], proof["backend_sha"], label="served release")
        result.update(deployment=proof, required=required)
    return result


def _approval_history(api, task, log_path=None):
    api._github_review_bridge_module()
    import task_review_merge_gate as gate
    approval = gate.load_approval_record(task["id"], events=[
        e for e in api._activity_events_across_sources(log_path or api.LOG_FILE, source="Dev closeout")
        if e.get("task_id") == task["id"]])
    _require(not approval.is_operator_acceptance and not approval.revoked
             and not gate.integration_resume_error(task, approval), "invalid approval history")


def _finalize_only_handoffs(state, task):
    return all(h["status"] == "done" or
               (h.get("from") == task["reviewer"] and h.get("to") == task["owner"])
               for h in state.get("handoffs", []) if h["task_id"] == task["id"])


def awaits_unavailable_owner(task):
    """Cheap prefilter. The supervisor alone decides whether the owner is unavailable."""
    if task.get("owner") == "Human/Ops" or not isinstance(task.get("integration_receipt"), dict):
        return False
    if task.get("status") == "review_approved":
        return not (unavailable_owner_marker(task) and _hosted_settled(task))
    return _superseded_wait(task) or holds_proven_wait(task)


def require_replaceable_owner(api, state, task):
    """Under the task lock: no open hold or handoff may be swept away by a new owner."""
    key = task["id"]
    _require(not api.has_terminal_fact(state, key), "closeout changed")
    _require(not any(b["task_id"] == key and b["status"] != "resolved"
                     for b in state.get("blockers", []))
             and _finalize_only_handoffs(state, task), "outstanding handoff or blocker")


def verify_unavailable_closeout(api, live, task, root, *, runtime=None, successor=None):
    """Slow git and GitHub proof of the landed, independently approved head. No writes.

    ``successor`` is the owner about to replace one of the reviewer's model
    family. Only the family comparison sees it; every author is still checked.
    """
    _require(awaits_unavailable_owner(task)
             and (_superseded_wait(task) or holds_proven_wait(task)
                  or not task.get("waiting_for")),
             "not an approved closeout awaiting its owner")
    reassigned = _unreserved(api, task, owner_unavailable=True, live=live)
    _validate_unavailable_runtime_fence(api, live, runtime, task, reassigned_recovery=reassigned)
    _validate_landed_source(api, live, task, owner_unavailable=True)
    _require(task.get("github_review_bridge", {}).get("decision") == "approve",
             "independent approval tag required")
    _verify_git(api, {**task, "owner": successor} if successor else task,
                task["integration_receipt"], root)
    _approval_history(api, task, config_path(live, "activity_log"))


def enter_acceptance(api, live, state, task, reason, *, runtime=None):
    """Under the task lock, hand a verified card to closeout without reassigning it.

    Delivery, approval, owner and reviewer stay as they are. A card owing no
    hosted proof, or already holding it, only needs the closeout marker. An
    outstanding obligation becomes a Human/Ops external wait, which the existing
    hosted route resumes. A superseded wait, or one whose hosted proof has since
    been recorded, is released first. `reason` is unused for the latter, which
    keeps the marker that wrote the wait.
    """
    key, owner = task["id"], task["owner"]
    superseded, proven = _superseded_wait(task), holds_proven_wait(task)
    release = superseded or proven
    _require(awaits_unavailable_owner(task) and (release or not task.get("waiting_for"))
             and not api.has_terminal_fact(state, key), "closeout changed")
    reassigned = _unreserved(api, task, owner_unavailable=True, live=live)
    _validate_unavailable_runtime_fence(api, live, runtime, task, reassigned_recovery=reassigned)
    tracks = task.get("completion_tracks", {})
    _require(isinstance(tracks, dict) and all(isinstance(t, dict) for t in tracks.values()),
             "completion_tracks is not an object of track records")
    opened = [b for b in state.get("blockers", [])
              if b["task_id"] == key and b["status"] != "resolved"]
    if release:
        record = task[UNAVAILABLE_OWNER]
        messages = _wait_messages(record) if proven else (_wait_message(record),)
        _require(any(opened == [_wait_blocker(api, task, m, record["recorded_at"])]
                     for m in messages), "outstanding handoff or blocker")
        if superseded:
            tracks = {name: t for name, t in tracks.items() if name != "hosted"}
        else:
            # The closeout refuses malformed evidence; never release into that.
            api.validate_hosted_completion(task)
        opened = []
    settled = _hosted_settled(dict(task, completion_tracks=tracks))
    # The closeout needs every track done, and only these two are settled here.
    _require(not settled or all(
        t.get("status") == "done" for name, t in tracks.items()
        if name != "functional"), "unfinished completion track")
    _require(not opened and _finalize_only_handoffs(state, task), "outstanding handoff or blocker")
    now, merge = api.iso_now(), task["integration_receipt"]["merge_commit_sha"]
    if release:
        api.apply_task_lifecycle_transition(task, "resume_integration")
        task.pop("waiting_for")
        api.mark_blockers_resolved(state, key)
    if not proven:
        record = task[UNAVAILABLE_OWNER] = dict(
            owner=owner, head_sha=task["review_binding"]["head_sha"],
            merge_commit_sha=merge, reason=reason, recorded_at=now)
    task["last_update"] = now
    task["completion_tracks"] = tracks
    if tracks.get("functional", {}).get("status") != "done":
        tracks["functional"] = dict(status="done", evidence=[task["review_file"], "merge:" + merge],
                                    updated_at=now, updated_by="Orchestrator")
    if settled:
        duty = ("Hosted evidence is recorded" if "hosted" in tracks
                else "No hosted obligation is declared")
        why = "" if proven else f"{owner} unavailable ({reason}). "
        task["next"] = f"{why}{duty}; Orchestrator closes the landed delivery."
        return task["next"]
    message = _wait_message(record)
    hosted = tracks.get("hosted", {})
    if not (hosted.get("required_probes") or any(len(p.parts) >= 3 for p in _probe_artifacts(task))):
        message += _MISSING_PROBE_NOTE
    # The message marks this wait as a real obligation; see _superseded_wait.
    tracks["hosted"] = dict(hosted, status="external_wait", message=message,
                            updated_at=now, updated_by="Orchestrator")
    api.apply_task_lifecycle_transition(task, "block")
    task.update(waiting_for="Human/Ops", next=message)
    api.mark_handoffs_done(state, key)
    state.setdefault("blockers", []).append(_wait_blocker(api, task, message, now))
    return message


def admit(api, state, task, command):
    """Recheck canonical state, locks, workers and holds before either transaction."""
    proof = api.consume_external_mutation_preflight(command, task)
    ordinary(api, task, command)
    live, runtime = plan._authority(api, state)
    key = task["id"]
    _require(not api.has_terminal_fact(state, key)
             and proof["merge"] == task["integration_receipt"]["merge_commit_sha"]
             and proof["head"] == task["review_binding"]["head_sha"], "delivery changed")
    owner_unavailable = unavailable_owner_marker(task)
    _validate_landed_source(api, live, task, owner_unavailable=owner_unavailable)
    plan._validate_handoff_runtime(api, runtime, key)
    api._dependency_contract_runtime_fence(runtime, {key}, {t["id"]: t for t in state["tasks"]})
    opened = [b for b in state.get("blockers", []) if b["task_id"] == key and b["status"] != "resolved"]
    if command == "resume_integration":
        _validate_hosted_wait(api, state, task, owner_unavailable=owner_unavailable)
        _require(len(opened) <= 1 and not any(b.get(k) for b in opened for k in plan._RESERVED)
                 and all(b.get("kind") in (None, "external") and not b.get("requested_artifacts")
                         for b in opened), "unrelated blocker")
    else:
        _require(not opened and _finalize_only_handoffs(state, task), "outstanding handoff or blocker")
        _approval_history(api, task)
    return proof
