"""Pantheon Dev plan revisions inside the shared supervisor's board transaction."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import common
from development_bridge import canonical_packet_bytes
from development_bridge.dev_bridge_admission import load_admission_record
from multi_repo_registry import repository_artifact_prefixes
from runtime_state import runtime_admission_lock_path
from rewrite.runtime_authority import validate_supervisor_launch_authority
from rewrite.task_state_store import SnapshotTransaction, TERMINAL_TASK_STATUSES

_PLAN_FIELDS = {"artifacts", "depends_on", "brief", "next"}
_SENSITIVE_WORK = {"staging", "credential", "credentials", "funds", "security", "live", "production", "prod", "paper", "hosted", "external", "capital"}
_SERVICE_CONTROLS = {
    "broker", "capital", "execution", "deployment", "dev-paper-principal-issuer", "governance",
    "runtime_manager", "runtime-manager", "paper_fleet_reconciler",
}
_BFF = Path("services/control-plane/bff")
_SENSITIVE_NAMES = ("auth", "token", "credential", "secret", "permission", "rbac", "signing")
_CONTROL_NAMES = ("broker", "capital", "execution", "governance", "deploy", "live_order")
_SCRIPT_CONTROLS = (
    "ai_status", "disposable_container", "compensat", "release", "dev_environment_lease",
    "supervisor", "bridge", "grant", "dispatch", "task_state", "dev_task_packet", "auto_integrator",
    "command_runtime", "dev_remote", "dev_paper_principal", "identity_set_roles", "jwt",
    "dev_acceptance_stage", "dev_candidate_receipt", "dev_steady_state_rows", "fetch_dev_artifact_evidence",
)
_SUPPLEMENT = "\n\n[Dev engineering supplement]\n"
_RESERVED = {
    "execution_authorization", "execution_authorization_policy", "operator_authorization_required",
    "catalog_task_contract_sha256", "artifact_conflict_guard", "proof_ownership",
    "archive_collision_disposition", "operator_acceptance", "operator_hold",
    "human_gate", "requires_human_approval", "dispatch_hold_reason", "non_dispatchable",
    "operator_pause", "manual_hold", "paused", "credential_gate", "production_gate",
    "credentials_gate", "capital_gate", "product_gate", "product_decision", "external_gate",
    "external_data_gate", "deployment_gate", "human_required_roles", "manual_approval_required",
    "review_decision_intent", "review_decision_intent_recovery", "review_decision_resume",
    "review_requeue_intent", "review_binding", "delivery_binding", "review_file",
    "review_evidence", "github_review_bridge", "integration_receipt", "finalize_intent",
    "delivery", "merge_sha", "approved_head", "candidate_sha", "approval_binding",
}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _authority(api, state):
    root = Path(__file__).resolve().parents[2]
    _require(api is sys.modules.get("ai_status") and api.ROOT == root
             and Path(api.__file__).resolve() == root / "scripts/ai_status.py",
             "expected the installed ai_status module")
    markers = (*api.AUTO_WORKER_ENV_MARKERS, "ORCH_TASK_ID", "ORCH_AGENT_ID", "ORCH_PROVIDER", "ORCH_SESSION_ID",
               "ORCH_HEARTBEAT_PATH", "ORCH_RUNNER_STATUS_PATH", "PANTHEON_WORKER_AGENT")
    _require(os.getenv("AI_NAME") == api.current_actor() == "Orchestrator"
             and not any(os.getenv(key) for key in markers)
             and not getattr(api._STATUS_COMMAND_LEASE_LOCAL, "binding", None),
             "only the local Orchestrator may revise plans")
    tx = getattr(api._TASK_STATE_TRANSACTION_LOCAL, "transaction", None)
    _require(isinstance(tx, SnapshotTransaction)
             and isinstance(getattr(api._ACTIVITY_TRANSACTION_LOCAL, "events", None), list),
             "authoritative transaction and buffered activity required")
    api.validate_status_command_runtime_binding()
    _require(Path.cwd() == api.STATUS_ROOT and os.getenv(api.STATUS_ROOT_ENV) == str(api.STATUS_ROOT),
             "wrong local coordination root")
    live_path = Path(os.environ["PANTHEON_LIVE_SUPERVISOR_CONFIG"])
    _require(live_path.is_absolute(), "absolute live supervisor config required")
    live = json.loads(api.read_regular_file_bytes(live_path, source="Dev plan binding"))
    binding = common.canonical_task_state_identity(live)
    _require(binding == common.canonical_task_state_identity_from_environment(
        status_root=api.STATUS_ROOT, event_log=tx._event_path), "wrong TaskStore binding")
    _require(live["watchdog"]["supervisor_command"], "missing promoted runtime")
    validate_supervisor_launch_authority(live, supervisor_path=root / ".orchestrator/supervisor.py")
    repo = api.resolve_repository(live, "pantheon")
    _require(state["project"] == "pantheon" and repo["repo"] == "ajoe734/pantheon"
             and str(live.get("project", "pantheon")).casefold() == "pantheon"
             and live.get("environment", "dev") == state.get("environment", "dev") == "dev"
             and live["branch_workflow"]["dev_branch"] == repo["default_branch"] == "dev",
             "only Pantheon Dev is supported")

    config = api.load_config()
    runtime_path = api._resolve_runtime_source_leaf(config, "state_file")
    _require(runtime_path == common.config_path(live, "state_file"), "wrong runtime source")
    held, _ = common._stable_lock_state()
    for plane, path in (("runtime_admission", runtime_admission_lock_path(config)),
                        ("task_state", common.canonical_task_state_lock_path(api.STATUS_FILE))):
        lock = held.get(str(path))
        _require(lock and lock["plane"] == plane and (plane != "task_state" or not lock["shared"]),
                 f"missing {plane} lock")
        common._assert_stable_lock_identity(path, lock["handle"].fileno())
    # The caller composes assignment/resume *after* the plan. Otherwise a
    # detached caller could omit a competing writer or supply a completed edge.
    _require(state == api.load_state(), "plan must start from the current TaskStore snapshot")
    runtime = json.loads(api.read_regular_file_bytes(runtime_path, source="Dev plan admission"))
    _require(runtime["version"] == 2, "expected V2 runtime")
    return live, runtime


def _verify_bridge(api, task):
    """Bind the original signed assignment, independent of later role routing."""
    bridge = task["dev_bridge"]
    _require(isinstance(bridge, dict) and bridge.get("operator_authorization_required") is False,
             "missing ordinary bridge authority or extra authorization required")
    work = bridge.get("work_class")
    _require(work in api.DEV_BRIDGE_FUNCTIONAL_WORK_CLASSES and work not in _SENSITIVE_WORK
             and bridge.get("mode") not in _SENSITIVE_WORK,
             "bridge work class outside ordinary Dev")
    _require(not any(bridge.get(k) for k in (
        "operator_id", "operator_capability", "operator_authorized_at", "control_activation_id",
        "execution_authorization", "execution_authorization_policy", "operator_authorization",
    )), "cannot revise an operator-authorized bridge contract")
    spec = bridge["task_spec"]
    normalized = api._bridge_assignment_from_metadata(
        {"dev_bridge": deepcopy(bridge)}, task_id=task["id"], title=task["title"],
        owner=spec["owner"], reviewer=spec["reviewer"],
    )
    _require(normalized == bridge, "noncanonical bridge provenance")
    record = load_admission_record(repo_root=str(api.STATUS_ROOT), packet_id=bridge["packet_id"],
                                   packet_digest=bridge["packet_digest"])
    _require(record, "missing durable bridge dispatch admission")
    _require(any(item["task_id"] == task["id"] and item["task_spec"] == spec
                 and item["task_spec_hash"] == bridge["task_spec_hash"] for item in record["tasks"]),
             "task is not bound to admitted packet")
    for field in ("actor", "mode", "intent", "conversation_id", "source_turn_ids", "documents",
                  "audit_conversation_href", "emitted_at"):
        _require(record[field] == bridge[field], f"bridge admission mismatch: {field}")
    constraints = record["constraints"]
    _require(spec["target_repo"] == task["target_repo"] == "pantheon"
             and "pantheon" in constraints["allowedRepos"]
             and constraints["requiresBranchPrMerge"] is True
             and constraints["noDirectShellFromWeb"] is True, "wrong bridge repository or delivery constraints")
    # The durable dispatch record predates work_class. Recover the signed wire
    # form and bind that class to the digest verified at intake. No keys, new
    # signatures, replay ledger consumption or model dependencies at plan time.
    packet = {
        "version": record["packet_version"], "packet_id": record["packet_id"],
        "intent": record["intent"], "emitted_at": record["emitted_at"], "actor": record["actor"],
        "mode": record["mode"], "operator_authorization": None, "work_class": work,
        "source_conversation_id": record["conversation_id"], "source_turn_ids": record["source_turn_ids"],
        "documents": [{("source_refs" if k == "sourceRefs" else k): v for k, v in doc.items()}
                      for doc in record["documents"]],
        "tasks": [item["task_spec"] for item in record["tasks"]],
        "constraints": {"allowed_repos": constraints["allowedRepos"], "requires_branch_pr_merge": True,
                        "no_direct_shell_from_web": True},
        "audit_conversation_href": record["audit_conversation_href"],
    }
    if "tool_capability_intake" in bridge:
        packet["tool_capability_intake"] = bridge["tool_capability_intake"]
    _require(hashlib.sha256(canonical_packet_bytes(packet)).hexdigest() == record["packet_digest"],
             "cannot verify original bridge work class and packet content")
    for field, expected in {
        "title": spec["title"], "acceptance": spec["acceptance"], "summary_zh": spec["summary"],
        "phase": spec["phase"] or "Unassigned", "execution_resources": spec.get("execution_resources", []),
    }.items():
        _require(task.get(field) == expected, f"admitted bridge obligation changed: {field}")


def _editable(api, live, task):
    _require(task["status"] in {"todo", "blocked"}, "plan requires pre-dispatch task")
    _require(api.validate_task_repository_scope(live, task) == "pantheon"
             and task.get("project", "pantheon") == "pantheon"
             and task.get("environment", "dev") == "dev"
             and task.get("target_branch", "dev") == "dev", "outside Pantheon Dev")
    _require(task["owner"] != "Human/Ops" and task.get("task_class") not in {"release", "human_gate"}
             and not any(task.get(key) in _SENSITIVE_WORK for key in ("task_class", "work_class")),
             "reserved owner or work class")
    # Return admission below also needs the owner blocker and revision audit.
    for key in _RESERVED - {api.REVIEW_REQUEUE_INTENT_KEY}:
        _require(not task.get(key), f"reserved authority or delivery binding: {key}")
    if "dev_bridge" in task:
        _verify_bridge(api, task)
    api._dependency_contract_validate_worker_recovery(task["id"], task)


def _strings(value, label):
    _require(isinstance(value, list) and all(
        isinstance(item, str) and item and item == item.strip() and item.isprintable()
        for item in value
    ) and len(set(value)) == len(value), f"invalid or duplicate {label}")
    return list(value)


def _check_new_file(path, *, scope_request=False):
    # A plan must not grant control of the machinery that admits, runs,
    # stores or deploys it. Existing grants are not widened by retaining them.
    parts = path.parts
    _require(parts[0] not in {"bin", "config", "deploy", "env", "ops", "dependencies", "docs-site", "tools"}
             and not any(part.startswith(".") for part in parts)
             and path.name not in {"AGENTS.md", "AI_COLLABORATION_GUIDE.md", "CODEOWNERS",
                                   "conftest.py", "pyproject.toml", "pytest.ini", "requirements.txt",
                                   "cloudbuild.yaml", "ai-status.py", "workflows.py", "storage-manifest.json",
                                   "loop-catalog.registry.json", "ci-test-inventory.json"}
             and not path.name.startswith(("Dockerfile", "docker-compose")),
             "cannot expand repository or deployment controls")
    name = path.as_posix().casefold()
    _require(not any(word in name for word in _SENSITIVE_NAMES)
             and not path.match("package*.json") and path.name != "pnpm-lock.yaml",
             "cannot expand sensitive files or package controls")
    if parts[0] == "scripts":
        _require(scope_request is True and len(parts) == 2 and path.suffix == ".py"
                 and not path.name.casefold().startswith("ci_")
                 and not any(word in name for word in _SCRIPT_CONTROLS + _CONTROL_NAMES),
                 "cannot expand operational scripts or dispatch controls")
    if parts[0] == "services" and len(parts) > 1:
        _require(not _SERVICE_CONTROLS.intersection(name.split("/")),
                 "cannot expand sensitive service controls")
        if parts[1] in {"control-plane", "control_plane"}:
            _require(scope_request is True and path.is_relative_to(_BFF)
                     and path.suffix in {".py", ".json", ".md", ".sql"}
                     and "admin" not in name.split("/")
                     and not any(word in name for word in _CONTROL_NAMES),
                     "cannot expand control plane outside ordinary BFF work")


def _artifacts(api, live, task, value, *, scope_request=False):
    paths = _strings(value, "artifacts")
    previous = set(task.get("artifacts", []))
    required = set(task.get("required_artifacts", []))
    required.update(p for p in previous if p.removeprefix("pantheon:").startswith("docs/deployment/evidence/"))
    _require(paths and required.issubset(paths), "retain required artifacts and evidence")
    roots = {api.STATUS_ROOT, api.ROOT, api.repository_local_path(live, "pantheon")}
    bridge = task.get("dev_bridge", {})
    for raw in set(paths) - previous:
        _require(api._normalize_contract_artifact(raw) == raw and raw != "."
                 and not raw.startswith(("-", "~", "!")) and not any(c in raw for c in ":*?[]|;&$`<>"),
                 "expected a literal repository path")
        path = Path(raw)
        _require(api.repository_relative_artifact_path(live, raw, "pantheon") == path,
                 "use a literal path without a repository alias")
        if not (scope_request and raw == "docs/operations/storage-manifest.json"):
            _check_new_file(path, scope_request=scope_request)
        if "tool_capability_intake" in bridge:
            # A governance-scoped tool grant is narrower than ordinary Dev.
            # The admission proves the signed paths, never a larger grant.
            _require(any(raw == bound or (bound.endswith("/") and raw.startswith(bound))
                         for bound in bridge["task_spec"]["artifacts"]),
                     "outside signed tool engineering scope")
        _require("ai-task-archive" not in path.parts
                 and path.suffix.lower() not in {".pem", ".key", ".p12", ".pfx"}
                 and raw not in {"ai-status.json", "ai-activity-log.jsonl", "current-work.md"},
                 "protected path")
        if raw.startswith("docs/deployment/evidence/"):
            _require(raw.startswith(f"docs/deployment/evidence/{task['id']}/"), "foreign evidence")
        for root in roots:
            target = root / path
            _require(target.resolve() == target and not target.is_dir(), "symlink or directory")
    _require(api.validate_task_repository_scope(live, {**task, "artifacts": paths}) == "pantheon",
             "cross-repository scope")
    return paths


def _dependencies(api, live, state, task, candidate, value):
    old = _strings(task.get("depends_on", []), "existing dependencies")
    deps = _strings(value, "dependencies")
    tracks = task.get("dependency_tracks", {})
    _require(isinstance(tracks, dict) and all(
        k in old and v in api.task_archive_module.COMPLETION_TRACKS for k, v in tracks.items()
    ), "invalid existing dependency tracks")
    resolver = api.task_resolver(dict(state))
    _require(len(deps) <= 256 and task["id"] not in deps, "invalid dependency list")
    for dep in deps:
        source = resolver.get(dep)
        _require(source and source.get("terminal_outcome") != "superseded",
                 "unknown or superseded dependency")
        if dep not in old:
            _require(api.validate_task_repository_scope(live, source) == "pantheon"
                     and source.get("project", "pantheon") == "pantheon",
                     "cross-project dependency")
    for dep in set(old) - set(deps):
        _require(api.dependency_is_satisfied(resolver, dep, task),
                 f"unfinished prerequisite: {dep}")
    candidate["depends_on"] = deps
    if "dependency_tracks" in task:
        candidate["dependency_tracks"] = {k: v for k, v in tracks.items() if k in deps}


def _overlaps(api, left, right):
    return any(repo == r and api._artifact_paths_overlap(path, p)
               for repo, path in left for r, p in right)


def _validate_hosted_wait(api, state, task):
    """A blocked peer may retain external obligations without a source assignment."""
    key = task["id"]
    generation = api.task_assignment_generation(task)
    tracks = task.get("completion_tracks")
    _require(task["status"] == "blocked" and task.get("waiting_for")
             and not api.has_terminal_fact(state, key)
             and isinstance(tracks, dict) and set(tracks) == api.task_archive_module.COMPLETION_TRACKS
             and tracks["functional"]["status"] == "done"
             and tracks["hosted"]["status"] == "external_wait",
             f"conflicting writer: {key}")
    api.ensure_agent(task["waiting_for"])
    evidence = tracks["functional"]["evidence"]
    _require(isinstance(evidence, list) and evidence
             and all(isinstance(ref, str) and ref.strip() for ref in evidence),
             "missing functional evidence")
    _require(not any(task.get(k) for k in (
        "terminal_outcome", "delivery", "operator_acceptance", "review_decision_intent",
        "review_decision_intent_recovery", "review_decision_resume", "review_requeue_intent",
        "finalize_intent", "acceptance_review_request", "pending_review_decision",
        "candidate_sha", "approved_head", "approval_binding",
    )), "unsettled or contradictory delivery")
    _require(all(h["status"] == "done" for h in state.get("handoffs", []) if h["task_id"] == key),
             "outstanding handoff")
    for blocker in state.get("blockers", []):
        if blocker["task_id"] != key or blocker["status"] == "resolved":
            continue
        _require(blocker["status"] == "open" and blocker["owner"] == task["owner"]
                 and blocker["waiting_for"] == task["waiting_for"]
                 and blocker.get("task_generation", generation) == generation
                 and blocker.get("blocker_kind", "external") == "external"
                 and not blocker.get("dependency_id"), "contradictory blocker")

    api._dependency_contract_validate_worker_recovery(key, task)


def _validate_landed_source(api, live, task):
    """Check the frozen PR, independent approval and canonical merge as one identity."""
    key = task["id"]
    generation = api.task_assignment_generation(task)
    delivery = api.require_current_pr_delivery_binding(task, action="share directory scope")
    review = task["review_binding"]
    api.validate_delivery_binding_for_approval(task, review)
    prefix = live["branch_workflow"].get("task_branch_prefix", "task/")
    _require(api.validate_task_repository_scope(live, task) == "pantheon"
             and task.get("project", "pantheon") == "pantheon"
             and task.get("environment", "dev") == "dev"
             and task.get("target_branch", "dev") == delivery["base"] == "dev"
             and re.fullmatch(re.escape(prefix + key) + r"(?:-v[0-9]+)?", delivery["head_branch"]),
             "foreign delivery")
    api.validate_review_manifest_contract_path(task, live, repository_id="pantheon",
                                               review_file=task["review_file"])
    _require(api.canonical_agent_name(task["owner"]) != api.canonical_agent_name(task["reviewer"])
             and api.exact_head_acceptance_available(task, live), "missing independent review")
    if api.GITHUB_REVIEW_BRIDGE_KEY in task:
        api._github_review_bridge_module().validate_result_evidence(
            task[api.GITHUB_REVIEW_BRIDGE_KEY], repository=api.repository_slug(live, "pantheon"),
            actor=task["reviewer"], decision="approve", binding=review,
        )

    # The integrator may consume historical receipts across reassignment.
    # Releasing a source conflict requires proof for this assignment itself.
    receipt = api.integration_receipt.parse_integration_receipt(task.get("integration_receipt"))
    records = (delivery, review, task.get("github_review_bridge", {}), *task.get("completion_tracks", {}).values())
    _require(receipt and receipt["task_generation"] == generation
             and api.integration_receipt.integration_receipt_consumes_candidate(task, config=live)
             and all(record.get("repository", receipt["repository"]) == receipt["repository"]
                     and record.get("task_id", key) == key for record in (delivery, review))
             and receipt["merge_commit_sha"] not in {delivery["head_sha"], delivery["base_sha"]}
             and task.get("merge_sha", receipt["merge_commit_sha"]) == receipt["merge_commit_sha"]
             and all(type(record[field]) is int and record[field] == generation
                     for record in records for field in ("generation", "task_generation") if field in record),
             "missing or stale landed receipt")


def _validate_handoff_runtime(api, runtime, key):
    api.validate_reassignment_runtime_admission(key)
    # The native dependency fence checks the request's task_id. A separate
    # request can also borrow this workspace under workspace_task_id.
    for workspace, lease in runtime.get("worker_worktrees", {}).get("leases", {}).items():
        if key not in (workspace, lease.get("workspace_task_id"), lease.get("task_id")):
            continue
        _require(lease.get("task_id") == lease.get("workspace_task_id") == key
                 and not lease.get("active") and lease.get("released", True) is True
                 and lease.get("status", "released") == "released",
                 "ambiguous worktree lease")
        event = runtime["queue"]["events"].get(lease.get("last_queue_event_id"))
        _require(event and event["intent"]["task_id"] == key and event.get("task_id", key) == key,
                 "unbound worktree lease")


def _validate_writers(api, live, state, tasks, candidate, runtime):
    key = candidate["id"]
    api.enforce_artifact_conflict_admission(state, candidate)
    prospective = {**tasks, key: candidate}
    api._dependency_contract_reachability(prospective, terminal_only=False)
    after = api._dependency_contract_reachability(prospective, terminal_only=True)
    prefixes = tuple(repository_artifact_prefixes(live, "pantheon"))

    def normalized_scope(row):
        # Native legacy scope parsing covers colon markers. Resolve slash
        # aliases as the review/commit path does, too.
        return {(repo, api.repository_relative_artifact_path(live, path, repo).as_posix()
                 if repo == "pantheon" and path.startswith(prefixes) else path)
                for repo, path in api._normalized_task_artifact_scope(row)}

    scopes = {k: normalized_scope(row)
              for k, row in prospective.items() if row["status"] not in TERMINAL_TASK_STATUSES}
    # Only satisfied dependencies can be removed. Check that no transitive
    # ordering between still-active writers is lost through such a removal.
    if set(tasks[key].get("depends_on", [])) - set(candidate.get("depends_on", [])):
        before = api._dependency_contract_reachability(tasks, terminal_only=True)
        for writer in scopes:
            for parent in (before[writer] - after[writer]) & scopes.keys():
                _require(not _overlaps(api, scopes[writer], scopes[parent]), "lost writer ordering")
    added = scopes[key] - normalized_scope(tasks[key])
    affected = {key}
    for other, scope in scopes.items():
        if other == key or not _overlaps(api, added, scope):
            continue
        ordered = other in after[key] or key in after[other]
        peer = tasks[other]
        guard = peer.get("artifact_conflict_guard")
        # Normalization can expose a slash alias the native catalog check missed.
        _require(guard is None or key in guard["allowed_overlap_task_ids"], "catalog veto")
        _require(peer["status"] in {"todo", "blocked"}, f"conflicting writer: {other}")
        if not ordered:
            # Only the exact path or a covering directory can be retired.
            _require(all(Path(parent) == Path(path) or Path(parent) in Path(path).parents
                         for repo, path in added for r, parent in scope
                         if repo == r and api._artifact_paths_overlap(path, parent)),
                     f"conflicting writer: {other}")
            _require(not any(peer.get(k) for k in ("manual_hold", "operator_hold", "operator_pause", "paused"))
                     and peer.get("work_class") not in _SENSITIVE_WORK, "reserved writer")
            _validate_hosted_wait(api, state, peer)
            if added & scope:
                owner, reviewer = api.agent_family(peer["owner"]), api.agent_family(peer["reviewer"])
                _require(owner and reviewer and owner != reviewer
                         and peer.get("github_review_bridge", {}).get("decision") == "approve"
                         and not peer.get("reviewer_authored_head")
                         and not str(peer.get("next", "")).startswith(api.REVIEWER_AUTHORED_HEAD + ":"),
                         "unverified exact-file peer")
            _validate_landed_source(api, live, peer)
            _validate_handoff_runtime(api, runtime, other)
        affected.add(other)
    api._dependency_contract_runtime_fence(runtime, affected, tasks)


def _return_revision(api, task, record, delivered, blocker):
    """Bind the original delivery, owner report and revision in append order."""
    # Use the native rotation-aware reader only on a historical mismatch.
    # Earlier returns for this task are independent of this exact intent.
    events = [e for e, _, _ in api.recent_logical_activity(api.LOG_FILE, not_before=delivered.timestamp())
              if e.get("task_id") == task["id"]
              and e.get("type") in {"review_requeue_materialized", "blocker", "dev_plan_revised"}]
    offsets = [i for i, e in enumerate(events)
               if e.get("review_requeue_intent_id") == record["intent_id"]]
    _require(len(events) >= 3 and offsets == [len(events) - 3],
             "missing or ambiguous return history")
    ack, report, edit = events[-3:]
    _require(ack["type"] == "review_requeue_materialized" and ack["agent"] == "Orchestrator"
             and ack["event_id"] == "supervisor-review-requeue-materialized-" + record["intent_id"]
             and ack["target_agent"] == task["owner"] and ack["ts"] == record["materialized_at"]
             and ack[api.REVIEW_REQUEUE_INTENT_KEY] == record
             and all(ack[k] == record[k] for k in ("event_key", "queue_event_id"))
             and datetime.fromisoformat(record["reopened_at"].replace("Z", "+00:00")) <= delivered,
             "unverified historical delivery")
    _require(report["type"] == "blocker" and api._self_consistent_event_id_matches(report)
             and report["agent"] == task["owner"] and report["ts"] == blocker["created_at"]
             and report["message"] == f"Blocked on {task['waiting_for']}: {blocker['message']}",
             "unverified historical blocker")
    _require(edit["type"] == "dev_plan_revised" and edit["agent"] == "Orchestrator"
             and api._self_consistent_event_id_matches(edit) and edit["message"].strip()
             and edit["ts"] == task["last_update"]
             and datetime.fromisoformat(edit["ts"].replace("Z", "+00:00"))
             > datetime.fromisoformat(report["ts"].replace("Z", "+00:00"))
             and edit["result_sha256"] == api.task_mutation_cas_digest(task),
             "unverified historical scope revision")
    return edit


def _brief_prefix(task):
    original = task.get("brief", "")
    _require(isinstance(original, str), "invalid original brief")
    return original + _SUPPLEMENT


def _audited_return_source(api, task, record, delivered, blockers):
    """Recover the exact blocked preimage of one pre-#9057 scope addition."""
    generation = api.task_assignment_generation(task)
    _require(record["task_generation"] == generation - 1 and generation > 1
             and record["task_id"] == task["id"] and record["owner"] == task["owner"]
             and record["reviewer"] == task["reviewer"] and task["owner"] != task["reviewer"]
             and task["status"] == "blocked" and len(blockers) == 1,
             "expected one adjacent blocked return")
    blocker, = blockers
    _require(not blocker.get("blocker_kind") and not blocker.get("dependency_id")
             and "task_generation" not in blocker and task["waiting_for"] != "Human/Ops",
             "expected an engineering blocker")
    edit = _return_revision(api, task, record, delivered, blocker)
    diff = edit["changes"]
    _require({"generation", "artifacts", "last_update"} <= diff.keys()
             <= {"generation", "artifacts", "last_update", "next", "brief"},
             "expected only a historical scope addition")
    original = dict(task)
    for field, pair in diff.items():
        _require(isinstance(pair, list) and len(pair) == 2 and pair[0] != pair[1]
                 and pair[1] == task[field], "invalid historical revision diff")
        # The native diff uses task.get(), including for absent legacy keys.
        if pair[0] is None:
            original.pop(field, None)
        else:
            original[field] = pair[0]
    if "brief" in diff:
        prefix = _brief_prefix(original)
        brief = task["brief"]
        _require(isinstance(brief, str) and brief.startswith(prefix), "historical brief was rewritten")
        note = brief[len(prefix):]
        _require(note and note == note.strip() and len(brief.encode()) <= api.TASK_BRIEF_MAX_BYTES,
                 "invalid historical brief supplement")
    paths = _strings(original["artifacts"], "original artifacts")
    revised = _strings(task["artifacts"], "revised artifacts")
    _require(type(diff["generation"][1]) is int
             and api.task_assignment_generation(original) == record["task_generation"]
             and revised[:len(paths)] == paths and len(revised) > len(paths)
             and original["last_update"] == blocker["created_at"] and original["next"] == blocker["message"]
             and api.task_mutation_cas_digest(original) == edit["expected_sha256"],
             "unverified historical return source")
    return original


def _validate_return_blockers(api, state, task):
    """A queued return must have reached this owner before the engineering wait."""
    record = task[api.REVIEW_REQUEUE_INTENT_KEY]
    generation = api.task_assignment_generation(task)
    delivered = datetime.fromisoformat(record["materialized_at"].replace("Z", "+00:00"))
    _require(type(record["task_generation"]) is int and record["status"] == "materialized"
             and delivered.tzinfo and not task.get("pending_review_decision"),
             "unverified return")
    blockers = [b for b in state.get("blockers", [])
                if b["task_id"] == task["id"] and b["status"] != "resolved"]
    _require(blockers and all(
        b["status"] == "open" and b["owner"] == task["owner"]
        and b["waiting_for"] == task["waiting_for"] and b.get("message")
        and b.get("task_generation", generation) == generation
        and not (b.get("operator_hold") or b.get("manual_hold"))
        and datetime.fromisoformat(b["created_at"].replace("Z", "+00:00")) > delivered
        for b in blockers), "missing or inconsistent owner blocker after return")
    source = task
    if record["task_generation"] != generation:
        source = _audited_return_source(api, task, record, delivered, blockers)
    api._dependency_contract_validate_review_requeue(task["id"], source)


def _original_files(api, live, task, checkout):
    """Only concrete pre-revision files can establish a relationship."""
    for raw in task["artifacts"]:
        path = api.repository_relative_artifact_path(live, raw, "pantheon")
        if path.is_absolute() or ".." in path.parts or any(c in raw for c in "*?[]"):
            continue
        target = checkout / path
        if target.resolve() == target and target.is_file():
            yield path


def _python_references(source):
    """Static absolute imports and literal paths only. Never import task code."""
    if source.suffix != ".py" or source.stat().st_size > 1_048_576:
        return set()
    try:
        tree = ast.parse(common.read_regular_file_bytes(source, source="Dev scope reference").decode("utf-8"))
    except (SyntaxError, UnicodeError, RecursionError):
        return set()
    refs = set()
    pending = [tree]
    while pending:
        node = pending.pop()
        # A constant fragment of a computed path is not a literal reference.
        if isinstance(node, (ast.JoinedStr, ast.BinOp)):
            continue
        pending.extend(ast.iter_child_nodes(node))
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            refs.add(node.value)
        elif isinstance(node, ast.Import):
            refs.update(alias.name.replace(".", "/") + ".py" for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            module = node.module.replace(".", "/")
            refs.add(module + ".py")
            refs.update(f"{module}/{alias.name}.py" for alias in node.names)
    return refs


def _script_related(path, task, original, references):
    if path.match("test_*.py") and path.with_name(path.name[5:]) in original:
        return True
    # A later plan supplement, next step or blocker cannot grant ownership.
    texts = [task.get("brief", "").partition(_SUPPLEMENT)[0], *task.get("acceptance", [])]
    literal = re.compile(r"(?<![\w./:\\-])(?:pantheon:)?" + re.escape(path.as_posix())
                         + r"(?![\w/\\-]|\.\w)")
    if any(literal.search(text) for text in texts):
        return True
    refs = references(path)
    return any(old.as_posix() in refs or path.as_posix() in references(old) for old in original)


def _scope_request(api, live, state, task, added, runtime):
    """A worker can ask for an engineering file. It cannot release anyone else's wait."""
    key = task["id"]
    opened = [b for b in state.get("blockers", []) if b["task_id"] == key and b["status"] != "resolved"]
    _require(task["status"] == "blocked" and task.get("waiting_for") == "Human/Ops"
             and len(opened) == 1 and added and task["reviewer"] != task["owner"]
             and not any(task.get(k) for k in ("completion_tracks", "execution_resources",
                 "external_acceptance", "review_requeue_intent", "pending_review_decision"))
             and not str(task.get("next", "")).startswith(api.REVIEWER_AUTHORED_HEAD + ":")
             and all(h["status"] == "done" for h in state.get("handoffs", []) if h["task_id"] == key),
             "not a standalone engineering wait")
    issue = opened[0]
    gen = api.task_assignment_generation(task)
    _require(issue["status"] == "open" and issue["owner"] == task["owner"]
             and issue["waiting_for"] == task["waiting_for"] and issue.get("created_at")
             and issue.get("task_generation", gen) == gen and not issue.get("blocker_kind")
             and not issue.get("kind") and not issue.get("dependency_id")
             and not any(issue.get(k) for k in _RESERVED), "not the current owner's scope request")
    requested = issue.get("requested_artifacts")
    if requested is not None:
        _require(type(issue.get("task_generation")) is int and issue["task_generation"] == gen
                 and set(_strings(requested, "requested artifacts")) == added,
                 "scope differs from worker request")
    else:
        # Legacy messages are evidence of the paths only. The Supervisor must
        # separately bind its resolution to this exact open blocker.
        _require(issue.get("message") and all(p in issue["message"] for p in added),
                 "missing original file request")
    checkout = api.repository_local_path(live, "pantheon")
    original = set(_original_files(api, live, task, checkout))
    # Parse each file at most once under the board locks, never across revisions.
    parsed = {}

    def references(path):
        if path not in parsed:
            parsed[path] = _python_references(checkout / path)
        return parsed[path]

    for p in added:
        path = Path(p)
        _require((checkout / path).is_file() and (checkout / path).resolve() == checkout / path,
                 "existing engineering file required")
        if path.is_relative_to(_BFF):
            _require(requested and any(old.is_relative_to(_BFF) and
                     (path.match("test_*.py") or old.parent == path.parent) for old in original),
                     "requested BFF test or same-directory sibling required")
        elif path.parts[0] == "scripts":
            _require(requested and _script_related(path, task, original, references),
                     "requested script needs an original task reference")
        else:
            _require(path.match("test_*.py") or p == "docs/operations/storage-manifest.json",
                     "existing development test or storage manifest required")
    resolver = api.TaskResolver(state["tasks"], terminal_facts=state.get("terminal_facts"),
                                allow_archive_lookup=False)
    _require(all(api.dependency_satisfied_for(task, d, resolver) for d in task.get("depends_on", [])),
             "unsatisfied prerequisite")
    _validate_handoff_runtime(api, runtime, key)


def _prepare(api, state, task_id, expected_sha256, changes, reason, resolve_scope):
    live, runtime = _authority(api, state)
    _require(isinstance(changes, dict) and changes and changes.keys() <= _PLAN_FIELDS,
             "unsupported or empty plan")
    _require(isinstance(reason, str) and reason.strip() and len(reason) <= 4096, "reason required")
    tasks = {row["id"]: row for row in state["tasks"]}
    _require(len(tasks) == len(state["tasks"]) and task_id in tasks
             and not api.has_terminal_fact(state, task_id), "unknown, duplicate or terminal task")
    task = tasks[task_id]
    _require(api.task_mutation_cas_digest(task) == expected_sha256, "stale plan")
    _editable(api, live, task)
    if api.REVIEW_REQUEUE_INTENT_KEY in task:
        _require(all(h["status"] == "done" for h in state.get("handoffs", [])
                     if h["task_id"] == task_id), "outstanding handoff")
        _validate_return_blockers(api, state, task)
        _validate_handoff_runtime(api, runtime, task_id)
    else:
        api.validate_reassignment_runtime_admission(task_id)

    prospective = deepcopy(state)
    candidate = api.get_task(prospective, task_id)
    if "artifacts" in changes:
        candidate["artifacts"] = _artifacts(api, live, task, changes["artifacts"], scope_request=resolve_scope)
    if "depends_on" in changes:
        _dependencies(api, live, state, task, candidate, changes["depends_on"])
    if "brief" in changes:
        note = api.validate_task_brief(changes["brief"])
        candidate["brief"] = _brief_prefix(task) + note
        api.validate_task_brief(candidate["brief"])
        _require(len(candidate["brief"].encode()) <= api.TASK_BRIEF_MAX_BYTES, "brief exceeds budget")
    if "next" in changes:
        step = api.validate_task_brief(changes["next"])
        _require(len(step) <= 6000, "next too long")
        if task["status"] == "todo" and task.get("waiting_for") == "Human/Ops":
            _require(step == task.get("next"), "preserve operator hold instructions")
        candidate["next"] = step
    _require(candidate != task, "no plan change")
    record = task.get(api.REVIEW_REQUEUE_INTENT_KEY)
    if record and record["task_generation"] != api.task_assignment_generation(task):
        # board.commit routes notes separately. Only a contract revision
        # can archive the old offset, and it cannot discard the added files.
        _require(any(candidate.get(k) != task.get(k) for k in ("artifacts", "brief", "depends_on"))
                 and set(task["artifacts"]) <= set(candidate["artifacts"]),
                 "historical return requires a scope-preserving contract revision")
    _validate_writers(api, live, state, tasks, candidate, runtime)
    candidate.update(generation=api.task_assignment_generation(task) + 1, last_update=api.iso_now())
    # A materialized receipt is an offset for the old generation only.
    # Retain it in the same audited revision, never as the new outbox.
    candidate.pop(api.REVIEW_REQUEUE_INTENT_KEY, None)
    if resolve_scope:
        old, new = set(task["artifacts"]), set(candidate["artifacts"])
        _require(changes.keys() <= {"artifacts", "next"} and old < new, "add files only")
        _scope_request(api, live, state, task, new - old, runtime)
        api.apply_task_lifecycle_transition(candidate, "reopen")
        candidate.pop("waiting_for")
        api.mark_blockers_resolved(prospective, task_id)
    api.validate_state(prospective)
    diff = {k: [task.get(k), candidate.get(k)] for k in task.keys() | candidate.keys()
            if task.get(k) != candidate.get(k)}
    event = {
        "ts": candidate["last_update"], "agent": api.current_actor(), "type": "dev_plan_revised",
        "task_id": task_id, "message": reason.strip(), "changes": diff,
        "expected_sha256": expected_sha256, "result_sha256": api.task_mutation_cas_digest(candidate),
    }
    _require(len(json.dumps(event, ensure_ascii=False).encode()) <= 1_048_576, "plan audit exceeds 1 MiB")
    return task, candidate, event, prospective.get("blockers")


def apply_dev_plan(api, state, *, task_id, expected_sha256, changes, reason, resolve_scope=False):
    """Stage one revision. The caller owns sync_all and aborts on any exception."""
    try:
        task, candidate, event, blockers = _prepare(api, state, task_id, expected_sha256, changes, reason, resolve_scope)
        api.append_log(event)
    except (KeyError, AttributeError, TypeError, OSError, RuntimeError) as exc:
        raise ValueError(f"Dev plan admission failed: {exc}") from exc
    task.clear()
    task.update(candidate)
    if resolve_scope:
        state["blockers"] = blockers
