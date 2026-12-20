"""Dev closeout. Fetch immutable evidence before the write lock, then check the live assignment."""
from pathlib import Path
import re

from rewrite import dev_plan as plan
from rewrite.dev_plan import _require


def route(task):
    tracks = task.get("completion_tracks", {})
    if (task.get("status") == "blocked" and task.get("waiting_for") == "Human/Ops"
            and task.get("owner") != "Human/Ops"
            and tracks.get("functional", {}).get("status") == "done"
            and tracks.get("hosted", {}).get("status") == "external_wait"):
        return "resume_integration"
    if task.get("owner") == "Human/Ops" and task.get("status") == "review_approved":
        return "reconcile_merged_done"


def ordinary(api, task, command):
    _require(command and route(task) == command and api.current_actor() == "Orchestrator",
             "not an Orchestrator Dev closeout")
    allow = {"review_file", "review_binding", "delivery_binding", "github_review_bridge",
             "integration_receipt", "merge_sha", "review_evidence", "artifact_conflict_guard"}
    _require(not any(task.get(k) for k in plan._RESERVED - allow)
             and not any(task.get(k) for k in ("execution_resources", "pending_review_decision",
                 "external_acceptance", "acceptance_review_request", "worker_recovery", "terminal_outcome",
                 "delivery", "reviewer_authored_head", "permission_gate", "authorization_required"))
             and not str(task.get("next", "")).startswith(api.REVIEWER_AUTHORED_HEAD + ":")
             and not api.reviewer_authored_head_hold(task)
             and not any(str(task.get(k, "")).casefold() in plan._SENSITIVE_WORK | {"human_gate", "release"}
                         for k in ("work_class", "task_class"))
             and not str(task.get("gate_status", "")).startswith("pending_human"),
             "reserved work, hold or outstanding review")
    if "dev_bridge" in task:
        plan._verify_bridge(api, task)
    if command == "reconcile_merged_done":
        _require(not task.get("waiting_for") and all(t["status"] == "done"
                 for t in task.get("completion_tracks", {}).values()), "unfinished Human/Ops obligation")
        api.validate_hosted_completion(task)


def required_probes(task):
    # Only structured requirements or actual probe artifacts, never text in a blocker.
    hosted = task["completion_tracks"]["hosted"]
    ids = set(hosted.get("required_probes", []))
    for raw in task.get("artifacts", []):
        path = Path(raw.removeprefix("pantheon:"))
        if len(path.parts) >= 3 and path.parts[:2] == ("acceptance", "probes"):
            ids.add("probe:" + path.parts[2])
    _require(ids and all(re.fullmatch(r"(?:probe|check):[\w.-]+", s) and
                         s != "check:deployed-pair-identity" for s in ids),
             "no task-bound deterministic probe")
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
    authors = api._task_commit_agents(task["id"], task["delivery_binding"], repository_root=root)
    reviewer = api.agent_family(task["reviewer"])
    names = [name for _, name, _ in authors]
    if task["owner"] != "Human/Ops":
        names.append(task["owner"])
    # Human-authored changes have no model family. Unknown aliases are not humans.
    _require(reviewer and authors and all(
        (name == task["owner"] == "Human/Ops") or api.agent_family(name) not in (None, reviewer)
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
    plan._validate_landed_source(api, live, task)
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


def admit(api, state, task, command):
    """Recheck canonical state, locks, workers and holds before either transaction."""
    proof = api.consume_external_mutation_preflight(command, task)
    ordinary(api, task, command)
    live, runtime = plan._authority(api, state)
    key = task["id"]
    _require(not api.has_terminal_fact(state, key)
             and proof["merge"] == task["integration_receipt"]["merge_commit_sha"]
             and proof["head"] == task["review_binding"]["head_sha"], "delivery changed")
    plan._validate_landed_source(api, live, task)
    plan._validate_handoff_runtime(api, runtime, key)
    api._dependency_contract_runtime_fence(runtime, {key}, {t["id"]: t for t in state["tasks"]})
    opened = [b for b in state.get("blockers", []) if b["task_id"] == key and b["status"] != "resolved"]
    if command == "resume_integration":
        plan._validate_hosted_wait(api, state, task)
        _require(len(opened) <= 1 and not any(b.get(k) for b in opened for k in plan._RESERVED)
                 and all(b.get("kind") in (None, "external") and not b.get("requested_artifacts")
                         for b in opened), "unrelated blocker")
    else:
        _require(not opened and all(h["status"] == "done" or
                 (h.get("from") == task["reviewer"] and h.get("to") == task["owner"])
                 for h in state.get("handoffs", []) if h["task_id"] == key), "outstanding handoff or blocker")
        api._github_review_bridge_module()
        import task_review_merge_gate as gate
        approval = gate.load_approval_record(key, events=[
            e for e in api._activity_events_across_sources(api.LOG_FILE, source="Dev closeout")
            if e.get("task_id") == key])
        _require(not approval.is_operator_acceptance and not approval.revoked
                 and not gate.integration_resume_error(task, approval), "invalid approval history")
    return proof
