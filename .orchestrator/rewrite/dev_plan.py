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
from multi_repo_registry import (
    artifact_explicit_repository_id,
    matching_repo_id,
    repositories as registry_repositories,
    repository_artifact_colon_prefixes,
    repository_artifact_prefixes,
    task_declared_target_repository,
    task_target_repository_id,
)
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


_ALLOWED_DEV_REPOS = {
    "pantheon": "ajoe734/pantheon",
    "execute_plans": "ajoe734/execute-plans",
}
_FE_BLOCKED_NAMES = {
    "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "npm-shrinkwrap.json",
    "agents.md", "ai_collaboration_guide.md", "codeowners", "cloudbuild.yaml",
}
_FE_SENSITIVE_NAMES = _SENSITIVE_NAMES + _CONTROL_NAMES + ("live-order",)
_HEX40 = re.compile(r"[0-9a-f]{40}")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _is_execute_plans(repo_id):
    return repo_id == "execute_plans"


def _allowed_projects(repo_id):
    return {"pantheon", "execute-plans", "execute_plans"} if _is_execute_plans(repo_id) else {"pantheon"}


def _registered_dev_repos(api, live):
    coord = live.get("coordination")
    if coord is not None:
        _require(isinstance(coord, dict), "coordination config must be a mapping")
    raw_repos = coord.get("repositories") if isinstance(coord, dict) else None
    if raw_repos is not None:
        _require(isinstance(raw_repos, dict), "coordination.repositories must be a mapping")
        declared = set(raw_repos.keys())
    else:
        declared = {"pantheon"}
    _require("pantheon" in declared, "pantheon repository must be registered")
    result = {}
    for repo_id in declared:
        if repo_id not in _ALLOWED_DEV_REPOS:
            continue
        repo = api.resolve_repository(live, repo_id)
        if repo.get("repo") == _ALLOWED_DEV_REPOS[repo_id] and repo.get("default_branch") == "dev":
            result[repo_id] = repo
    _require("pantheon" in result, "pantheon dev repository must be registered")
    return result


def _strict_task_repo_id(api, live, task):
    repo_id = api.validate_task_repository_scope(live, task)
    declared = task_target_repository_id(live, task)
    top_target = matching_repo_id(live, task.get("target_repo"))
    raw_artifacts = task.get("artifacts")
    if raw_artifacts is not None:
        _require(isinstance(raw_artifacts, list), "invalid task artifacts")
        for item in raw_artifacts:
            _require(isinstance(item, str) and item.strip(), "invalid task artifacts")
            explicit = artifact_explicit_repository_id(live, item)
            if explicit is not None:
                _require(explicit == repo_id, "cross-repository scope")
            elif repo_id != "pantheon":
                _require(declared == repo_id and top_target == repo_id, "cross-repository scope")
    return repo_id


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
    repos = _registered_dev_repos(api, live)
    pantheon = repos["pantheon"]
    _require(state["project"] == "pantheon" and pantheon["repo"] == "ajoe734/pantheon"
             and str(live.get("project", "pantheon")).casefold() == "pantheon"
             and live.get("environment", "dev") == state.get("environment", "dev") == "dev"
             and live["branch_workflow"]["dev_branch"] == pantheon["default_branch"] == "dev",
             "only registered Pantheon Dev repositories are supported")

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


def _verify_bridge(api, task, *, live=None, repo_id=None):
    """Bind the original signed assignment, independent of later role routing."""
    if live is None:
        live_path = Path(os.environ["PANTHEON_LIVE_SUPERVISOR_CONFIG"])
        _require(live_path.is_absolute(), "absolute live supervisor config required")
        live = json.loads(api.read_regular_file_bytes(live_path, source="Dev plan binding"))
    repos = _registered_dev_repos(api, live)
    resolved_repo = repo_id or _strict_task_repo_id(api, live, task)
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
    _require(resolved_repo in repos
             and spec["target_repo"] == task["target_repo"]
             and matching_repo_id(live, spec["target_repo"]) == resolved_repo
             and any(matching_repo_id(live, r) == resolved_repo for r in constraints["allowedRepos"])
             and constraints["requiresBranchPrMerge"] is True
             and constraints["noDirectShellFromWeb"] is True,
             "wrong bridge repository or delivery constraints")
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


def _validate_anchor_pr_bridge(api, live, task, repo_id):
    bridge = task.get(api.GITHUB_REVIEW_BRIDGE_KEY)
    _require(isinstance(bridge, dict) and bool(bridge), "invalid anchor PR bridge")
    _require(task["status"] == "blocked" and task.get("waiting_for") == "Human/Ops",
             "anchor PR scope request requires blocked Human/Ops wait")
    _require(bridge.get("mode") != "pull_request_review"
             and bridge.get("decision") in {None, "", "anchor", "wip"}
             and bridge.get("github_review_id") is None
             and bridge.get("review_proof_ref") is None
             and bridge.get("intent_nonce") is None,
             "github_review_bridge is not an unreviewed anchor or WIP PR")
    _validate_bridge_target(api, live, task, repo_id, bridge)
    head_sha = bridge.get("head_sha")
    _require(head_sha is None or (isinstance(head_sha, str) and _HEX40.fullmatch(head_sha)),
             "invalid anchor PR head SHA")


def _validate_bridge_target(api, live, task, repo_id, bridge):
    """The recorded PR must be this card's own branch in its registered repository."""
    expected_repo = api.repository_slug(live, repo_id)
    _require(expected_repo and bridge.get("repository") == expected_repo
             and bridge.get("base", "dev") == "dev",
             "anchor PR bridge targets a different repository or base")
    prefix = live["branch_workflow"].get("task_branch_prefix", "task/")
    head_branch = bridge.get("head_branch")
    _require(isinstance(head_branch, str)
             and re.fullmatch(re.escape(prefix + task["id"]) + r"(?:-v[0-9]+)?", head_branch),
             "anchor PR bridge head branch mismatch")
    pr_num = bridge.get("pr") if bridge.get("pr") is not None else bridge.get("pr_number")
    _require(type(pr_num) is int and pr_num > 0, "invalid anchor PR number")


def _validate_return_bridge(api, live, task, repo_id):
    """The reopen record must be the one written by this card's formal return."""
    bridge = task[api.GITHUB_REVIEW_BRIDGE_KEY]
    record = task[api.REVIEW_REQUEUE_INTENT_KEY]
    _validate_bridge_target(api, live, task, repo_id, bridge)
    reviews = api._github_review_bridge_module()
    # The target check tolerates a missing base and a legacy PR field. A return proof may not.
    _require(bridge.get("base") == "dev"
             and all(type(bridge.get(key)) is int and bridge[key] > 0 for key in ("pr", "github_review_id")),
             "returned review bridge lacks its base, PR or review id")
    actor = bridge.get("actor")
    _require(isinstance(actor, str) and actor.strip() and actor == record.get("reopened_by")
             and actor != task["owner"], "returned review bridge lacks an independent reviewer")
    head_sha, nonce = bridge.get("head_sha"), bridge.get("intent_nonce")
    _require(bridge.get("decision") == reviews.REOPEN
             and isinstance(head_sha, str) and _HEX40.fullmatch(head_sha)
             and bridge.get("review_proof_ref") == "refs/tags/"
             + reviews.review_proof_tag_name(decision=reviews.REOPEN, head_sha=head_sha)
             and isinstance(nonce, str) and nonce,
             "returned review bridge does not prove the reviewed head")
    recorded = api._parse_utc_timestamp(bridge.get("recorded_at"))
    reopened = api._parse_utc_timestamp(record.get("reopened_at"))
    _require(recorded and reopened and recorded <= reopened,
             "returned review bridge belongs to another review decision")


def _editable(api, live, task, *, resolve_scope=False):
    _require(task["status"] in {"todo", "blocked"}, "plan requires pre-dispatch task")
    repos = _registered_dev_repos(api, live)
    repo_id = _strict_task_repo_id(api, live, task)
    _require(repo_id in repos
             and task.get("project", "pantheon") in _allowed_projects(repo_id)
             and task.get("environment", "dev") == "dev"
             and task.get("target_branch", "dev") == "dev", "outside registered Dev repositories")
    _require(task["owner"] != "Human/Ops" and task.get("task_class") not in {"release", "human_gate"}
             and not any(task.get(key) in _SENSITIVE_WORK for key in ("task_class", "work_class")),
             "reserved owner or work class")
    # Return admission below also needs the owner blocker and revision audit.
    allowed_reserved = {api.REVIEW_REQUEUE_INTENT_KEY}
    bridge = task.get(api.GITHUB_REVIEW_BRIDGE_KEY)
    returned_review = False
    if resolve_scope and bridge:
        returned_review = (api.REVIEW_REQUEUE_INTENT_KEY in task and isinstance(bridge, dict)
                           and bridge.get("mode") == "pull_request_review")
        validate = _validate_return_bridge if returned_review else _validate_anchor_pr_bridge
        validate(api, live, task, repo_id)
        allowed_reserved.add(api.GITHUB_REVIEW_BRIDGE_KEY)
    for key in _RESERVED - allowed_reserved:
        _require(not task.get(key), f"reserved authority or delivery binding: {key}")
    if "dev_bridge" in task:
        _verify_bridge(api, task, live=live, repo_id=repo_id)
    api._dependency_contract_validate_worker_recovery(task["id"], task)
    # A formal return has narrower scope than an unreviewed anchor PR.
    return returned_review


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


def _check_new_file_execute_plans(path, *, scope_request):
    parts = path.parts
    _require(parts and not any(part.startswith(".") for part in parts),
             "cannot expand execute-plans hidden or workflow controls")
    _require(parts[0] not in {"bin", "config", "deploy", "env", "ops", "dependencies", "tools", "scripts", "public"},
             "cannot expand execute-plans operational or control directories")
    lname = path.name.casefold()
    _require(lname not in _FE_BLOCKED_NAMES
             and not re.fullmatch(r"package.*\.json", lname)
             and not re.fullmatch(r"tsconfig.*\.json", lname)
             and not lname.startswith(("vite.config.", "dockerfile", "docker-compose",
                                       "playwright.config.", "vitest.config.", "eslint.config.")),
             "cannot expand execute-plans package, build, or repository controls")
    name = path.as_posix().casefold()
    _require(not any(word in name for word in _FE_SENSITIVE_NAMES),
             "cannot expand execute-plans sensitive or control-plane files")
    _require(scope_request is True, "execute-plans file expansion requires scope_request")
    # The owner names the files; admission checks the repository and protected paths.
    _require(parts[0] in {"src", "e2e", "docs"}, "outside frontend engineering sources")


def _artifacts(api, live, state, task, value, *, scope_request=False):
    """Check every requested path. Return them with those a merged child already delivered."""
    paths = _strings(value, "artifacts")
    repos = _registered_dev_repos(api, live)
    repo_id = _strict_task_repo_id(api, live, task)
    _require(repo_id in repos, "outside registered Dev repositories")
    is_fe = _is_execute_plans(repo_id)
    previous = set(task.get("artifacts", []))
    required = set(task.get("required_artifacts", []))
    required.update(
        p for p in previous
        if api.repository_relative_artifact_path(live, p, repo_id).as_posix().startswith("docs/deployment/evidence/")
    )
    _require(paths and required.issubset(paths), "retain required artifacts and evidence")
    seen_rel = set()
    for item in paths:
        explicit = artifact_explicit_repository_id(live, item)
        _require(explicit is None or explicit == repo_id, "cross-repository scope")
        rel_key = api.repository_relative_artifact_path(live, item, repo_id).as_posix()
        _require(rel_key not in seen_rel, "invalid or duplicate artifacts")
        seen_rel.add(rel_key)
    _require(_strict_task_repo_id(api, live, {**task, "artifacts": paths}) == repo_id,
             "cross-repository scope")
    if is_fe:
        fe_root = api.repository_local_path(live, repo_id)
        _require(fe_root is not None, "missing execute-plans checkout path")
        roots = {fe_root}
    else:
        roots = {r for r in (api.STATUS_ROOT, api.ROOT, api.repository_local_path(live, "pantheon")) if r is not None}
    # A delivered file is settled, never granted, so only the rules on which new
    # files a plan may grant do not apply to it.
    delivered = (_delivered_scope(api, live, state, task, [p for p in paths if p not in previous])
                 if scope_request else {})
    bridge = task.get("dev_bridge", {})
    for raw in paths:
        path = api.repository_relative_artifact_path(live, raw, repo_id)
        for root in roots:
            target = root / path
            _require(target.resolve() == target, "symlink")
        if raw in previous:
            continue
        _require(not any((root / path).is_dir() for root in roots), "directory")
        _require(api._normalize_contract_artifact(raw) == raw, "expected a literal repository path")
        rel_raw = raw.removeprefix("execute-plans:") if is_fe and raw.startswith("execute-plans:") else raw
        _require(rel_raw and rel_raw != "."
                 and not rel_raw.startswith(("-", "~", "!")) and not any(c in rel_raw for c in ":*?[]|;&$`<>"),
                 "expected a literal repository path")
        path = Path(rel_raw)
        _require(api.repository_relative_artifact_path(live, raw, repo_id) == path
                 and api.repository_relative_artifact_path(live, rel_raw, repo_id) == path,
                 "use a literal path without a repository alias")
        rel_posix = path.as_posix()
        if raw in delivered:
            pass
        elif is_fe:
            _check_new_file_execute_plans(path, scope_request=scope_request)
        elif not (scope_request and rel_posix == "docs/operations/storage-manifest.json"):
            _check_new_file(path, scope_request=scope_request)
        if "tool_capability_intake" in bridge:
            # A governance-scoped tool grant is narrower than ordinary Dev.
            # The admission proves the signed paths, never a larger grant.
            _require(any(raw == bound or (bound.endswith("/") and raw.startswith(bound))
                         for bound in bridge["task_spec"]["artifacts"]),
                     "outside signed tool engineering scope")
        _require("ai-task-archive" not in path.parts
                 and path.suffix.lower() not in {".pem", ".key", ".p12", ".pfx"}
                 and rel_posix not in {"ai-status.json", "ai-activity-log.jsonl", "current-work.md"},
                 "protected path")
        if rel_posix.startswith("docs/deployment/evidence/"):
            _require(rel_posix.startswith(f"docs/deployment/evidence/{task['id']}/"), "foreign evidence")
    return paths, delivered


def _dependencies(api, live, state, task, candidate, value):
    old = _strings(task.get("depends_on", []), "existing dependencies")
    deps = _strings(value, "dependencies")
    tracks = task.get("dependency_tracks", {})
    _require(isinstance(tracks, dict) and all(
        k in old and v in api.task_archive_module.COMPLETION_TRACKS for k, v in tracks.items()
    ), "invalid existing dependency tracks")
    repos = _registered_dev_repos(api, live)
    resolver = api.task_resolver(dict(state))
    _require(len(deps) <= 256 and task["id"] not in deps, "invalid dependency list")
    for dep in deps:
        source = resolver.get(dep)
        _require(source and source.get("terminal_outcome") != "superseded",
                 "unknown or superseded dependency")
        if dep not in old:
            source_repo = _strict_task_repo_id(api, live, source)
            _require(source_repo in repos
                     and source.get("project", "pantheon") in _allowed_projects(source_repo)
                     and source.get("environment", "dev") == "dev"
                     and source.get("target_branch", "dev") == "dev",
                     "cross-project dependency")
    for dep in set(old) - set(deps):
        _require(api.dependency_is_satisfied(resolver, dep, task),
                 f"unfinished prerequisite: {dep}")
    candidate["depends_on"] = deps
    if "dependency_tracks" in task:
        candidate["dependency_tracks"] = {k: v for k, v in tracks.items() if k in deps}


def _repo_matches(left_repo, right_repo):
    return left_repo == right_repo or left_repo is None or right_repo is None


def _overlaps(api, left, right):
    return any(_repo_matches(repo, r) and api._artifact_paths_overlap(path, p)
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
    repos = _registered_dev_repos(api, live)
    peer_repo = _strict_task_repo_id(api, live, task)
    _require(peer_repo in repos
             and task.get("project", "pantheon") in _allowed_projects(peer_repo)
             and task.get("environment", "dev") == "dev"
             and task.get("target_branch", "dev") == delivery["base"] == "dev"
             and re.fullmatch(re.escape(prefix + key) + r"(?:-v[0-9]+)?", delivery["head_branch"]),
             "foreign delivery")
    api.validate_review_manifest_contract_path(task, live, repository_id=peer_repo,
                                               review_file=task["review_file"])
    _require(api.canonical_agent_name(task["owner"]) != api.canonical_agent_name(task["reviewer"])
             and api.exact_head_acceptance_available(task, live), "missing independent review")
    if api.GITHUB_REVIEW_BRIDGE_KEY in task:
        api._github_review_bridge_module().validate_result_evidence(
            task[api.GITHUB_REVIEW_BRIDGE_KEY], repository=api.repository_slug(live, peer_repo),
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


_LEGACY_WRITER_REPO_ALIASES = {
    "frontend-checkout": "execute_plans",
    "execute-plans": "execute_plans",
    "execute_plans": "execute_plans",
    "ajoe734/execute-plans": "execute_plans",
    "pantheon": "pantheon",
    "ajoe734/pantheon": "pantheon",
}


def _writer_repo_id(live, all_repos, value):
    candidate = str(value or "").strip()
    if not candidate:
        return None
    matched = matching_repo_id(live, candidate)
    if matched is not None:
        return matched
    cleaned = candidate.strip("/:").casefold()
    if not cleaned:
        return None
    for repo_id in all_repos:
        aliases = {
            p.rstrip(":").casefold()
            for p in repository_artifact_colon_prefixes(live, repo_id)
        } | {
            p.rstrip("/").casefold()
            for p in repository_artifact_prefixes(live, repo_id)
        }
        if cleaned in aliases:
            return repo_id
    legacy = _LEGACY_WRITER_REPO_ALIASES.get(cleaned)
    return legacy if legacy in all_repos else None


def _normalized_writer_scope(api, live, all_repos, row):
    raw_artifacts = row.get("artifacts")
    if not isinstance(raw_artifacts, list):
        return set()
    raw_target = task_declared_target_repository(row)
    declared_repo = _writer_repo_id(live, all_repos, raw_target) if raw_target else None
    if declared_repo is not None:
        default_repos = {declared_repo}
    elif raw_target:
        parts = [p.strip() for p in re.split(r"[+,]", raw_target) if p.strip()]
        default_repos = set()
        for part in parts:
            matched = _writer_repo_id(live, all_repos, part)
            default_repos.add(matched)
        if not parts:
            default_repos.add(None)
    else:
        default_repos = {"pantheon"}
        try:
            inferred = api.validate_task_repository_scope(live, row)
        except ValueError:
            default_repos.add(None)
        else:
            if inferred:
                default_repos.add(inferred)

    def _rel_posix(raw_value, target_repo):
        cleaned = str(raw_value).strip().replace("\\", "/")
        was_abs = Path(cleaned).is_absolute()
        if target_repo in all_repos:
            rel = api.repository_relative_artifact_path(live, cleaned, target_repo).as_posix()
            if target_repo == "execute_plans":
                low = rel.casefold()
                for legacy_prefix in ("frontend-checkout:", "frontend-checkout/"):
                    if low.startswith(legacy_prefix):
                        rel = rel[len(legacy_prefix):]
                        break
        else:
            rel = cleaned
            while rel.startswith("./"):
                rel = rel[2:]
            tokens = []
            if target_repo:
                tokens.append(str(target_repo))
            if raw_target:
                tokens.extend(p.strip() for p in re.split(r"[+,]", raw_target) if p.strip())
            for token in tokens:
                low = rel.casefold()
                for sep in (":", "/"):
                    prefix = f"{token}{sep}".casefold()
                    if low.startswith(prefix):
                        rel = rel[len(prefix):]
                        break
            rel = rel.rstrip("/") or "."
        if not was_abs:
            rel = rel.lstrip("/") or "."
        return rel

    result = set()
    for raw in raw_artifacts:
        if not isinstance(raw, str) or not raw.strip():
            continue
        explicit = artifact_explicit_repository_id(live, raw)
        if explicit is None:
            cleaned = str(raw).strip().replace("\\", "/")
            while cleaned.startswith("./"):
                cleaned = cleaned[2:]
            head, sep, _ = cleaned.partition(":")
            if sep:
                explicit = _writer_repo_id(live, all_repos, head)
            elif cleaned.casefold().startswith("frontend-checkout/") and "execute_plans" in all_repos:
                explicit = "execute_plans"
        if explicit is not None:
            result.add((explicit, _rel_posix(raw, explicit)))
        else:
            for target_repo in default_repos:
                result.add((target_repo, _rel_posix(raw, target_repo)))
    return result


def _validate_writers(api, live, state, tasks, candidate, runtime):
    key = candidate["id"]
    api.enforce_artifact_conflict_admission(state, candidate)
    prospective = {**tasks, key: candidate}
    api._dependency_contract_reachability(prospective, terminal_only=False)
    after = api._dependency_contract_reachability(prospective, terminal_only=True)
    all_repos = registry_repositories(live)
    normalized_scope = lambda row: _normalized_writer_scope(api, live, all_repos, row)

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
            _require(all(r is not None and (Path(parent) == Path(path) or Path(parent) in Path(path).parents)
                         for repo, path in added for r, parent in scope
                         if _repo_matches(repo, r) and api._artifact_paths_overlap(path, parent)),
                     f"conflicting writer: {other}")
            _require(not any(peer.get(k) for k in ("manual_hold", "operator_hold", "operator_pause", "paused"))
                     and peer.get("work_class") not in _SENSITIVE_WORK, "reserved writer")
            _validate_hosted_wait(api, state, peer)
            if any(_repo_matches(repo, r) and path == p for repo, path in added for r, p in scope):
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


def _original_files(api, live, task, checkout, repo_id="pantheon"):
    """Only concrete pre-revision files can establish a relationship."""
    for raw in task["artifacts"]:
        path = api.repository_relative_artifact_path(live, raw, repo_id)
        if not path.parts or path.is_absolute() or ".." in path.parts or any(c in raw for c in "*?[]"):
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


def _delivered_scope(api, live, state, task, paths):
    """Match requested files to this card's merged children. This proves delivery, never ownership."""
    key = task["id"]
    issues = [b for b in state.get("blockers", []) if b["task_id"] == key and b["status"] == "open"
              and b.get("requested_artifacts") and b.get("created_at")]
    if len(issues) != 1:
        return {}
    requested_at = datetime.fromisoformat(issues[0]["created_at"].replace("Z", "+00:00"))
    # Only work finished after the request can answer it. An owner asking again
    # for a file that an earlier child changed still needs the file itself.
    receipts = [(datetime.fromisoformat(r["recorded_at"].replace("Z", "+00:00")), child, r)
                for child, r in (state.get("archive_receipts") or {}).items()]
    repo_id = _strict_task_repo_id(api, live, task)
    relative = lambda raw: api.repository_relative_artifact_path(live, raw, repo_id).as_posix()
    pending = {relative(p): p for p in paths}
    active = {t["id"] for t in state["tasks"]}
    found = {}
    for recorded_at, child, archived in sorted(receipts, key=lambda r: r[:2], reverse=True):
        if recorded_at <= requested_at or not pending:
            break
        snapshot = api.load_archived_snapshot(child)
        row = snapshot.get("task") if snapshot else None
        if not isinstance(row, dict) or row.get("development_for") != key:
            continue
        # The structured parent field counts only inside the snapshot whose
        # digest the TaskStore recorded when it archived this child.
        fact = (state.get("terminal_facts") or {}).get(child, {})
        generation = api.task_assignment_generation(row)
        _require(archived["archive_root"] == api._archive_root_identity()
                 and archived["snapshot_sha256"] == api._canonical_json_sha256(snapshot)
                 and snapshot["task_id"] == row["id"] == child and child not in active
                 and row["status"] == fact.get("status") == "done"
                 and snapshot["terminal_outcome"] == row.get("terminal_outcome") == fact.get("terminal_outcome")
                 and fact.get("generation") == generation, f"unverified child archive: {child}")
        if row["terminal_outcome"] != "completed" or _strict_task_repo_id(api, live, row) != repo_id:
            continue
        covered = pending.keys() & {relative(p) for p in row["artifacts"]}
        if not covered:
            continue
        # Same landed proof as a directory handoff. Operator acceptance cannot
        # stand in for the independent review of a child.
        _require(not row.get("operator_acceptance"), f"child lacks independent review: {child}")
        _validate_landed_source(api, live, row)
        landed = row["integration_receipt"]
        # Reconciliation can write a receipt long after the merge it describes.
        if datetime.fromisoformat(landed["observed_at"].replace("Z", "+00:00")) <= requested_at:
            continue
        for path in covered:
            found[pending.pop(path)] = dict(
                task_id=child, task_generation=generation, pr=landed["pr"], head_sha=landed["head_sha"],
                merge_commit_sha=landed["merge_commit_sha"], snapshot_sha256=archived["snapshot_sha256"])
    return found


def _scope_request_generation(api, task, issue):
    """Return the generation an open request must carry to speak for the current owner.

    A request from an earlier owner counts only when canonical reassignment
    events carry its author, one generation at a time, to the present row.
    """
    gen = api.task_assignment_generation(task)
    if issue["owner"] == task["owner"]:
        return gen
    asked = issue.get("task_generation")
    refusal = "not the current owner's scope request"
    created = api._parse_utc_timestamp(issue.get("created_at"))
    _require(created and (asked is None or type(asked) is int), refusal)
    audited = api._audited_reassignment_events(
        task["id"], source="Dev scope request reassignment evidence",
        unavailable_message="scope request reassignment audit is unavailable")
    hops = sorted((e for at, e in audited if at >= created),
                  key=lambda e: e.get("generation") or 0)
    owner, cursor, reviewer = issue["owner"], asked, None
    for hop in hops:
        old = hop.get("old_generation")
        _require(type(old) is int and hop["old_owner"] == owner
                 and (cursor is None or old == cursor)
                 and (reviewer is None or hop["old_reviewer"] == reviewer), refusal)
        owner, reviewer, cursor = hop["new_owner"], hop["new_reviewer"], hop["generation"]
    _require(hops and owner == task["owner"] and reviewer == task["reviewer"] and cursor == gen, refusal)
    return gen if asked is None else asked


def _scope_request(api, live, state, task, added, delivered=()):
    """A worker can ask for an engineering file. It cannot release anyone else's wait."""
    key = task["id"]
    opened = [b for b in state.get("blockers", []) if b["task_id"] == key and b["status"] != "resolved"]
    _require(task["status"] == "blocked" and task.get("waiting_for") == "Human/Ops"
             and len(opened) == 1 and (added or delivered) and task["reviewer"] != task["owner"]
             and not any(task.get(k) for k in ("completion_tracks", "execution_resources",
                 "external_acceptance", "pending_review_decision"))
             and not str(task.get("next", "")).startswith(api.REVIEWER_AUTHORED_HEAD + ":"),
             "not a standalone engineering wait")
    issue = opened[0]
    _require(issue["status"] == "open"
             and issue["waiting_for"] == task["waiting_for"] and issue.get("created_at")
             and not issue.get("blocker_kind")
             and not issue.get("kind") and not issue.get("dependency_id")
             and not any(issue.get(k) for k in _RESERVED), "not the current owner's scope request")
    gen = _scope_request_generation(api, task, issue)
    _require(issue.get("task_generation", gen) == gen, "not the current owner's scope request")
    repo_id = _strict_task_repo_id(api, live, task)
    is_fe = _is_execute_plans(repo_id)
    requested = issue.get("requested_artifacts")
    if requested is not None:
        _require(type(issue.get("task_generation")) is int and issue["task_generation"] == gen,
                 "scope differs from worker request")
        relative = lambda raw: api.repository_relative_artifact_path(live, raw, repo_id).as_posix()
        req_norm = set()
        for item in _strings(requested, "requested artifacts"):
            explicit = artifact_explicit_repository_id(live, item)
            _require(explicit is None or explicit == repo_id, "scope differs from worker request")
            _require(api._normalize_contract_artifact(item) == item, "scope differs from worker request")
            rel_raw = item.removeprefix("execute-plans:" if is_fe else "pantheon:")
            rel = relative(item)
            _require(Path(rel) == Path(rel_raw) and relative(rel_raw) == rel, "scope differs from worker request")
            _require(rel not in req_norm, "invalid or duplicate requested artifacts")
            req_norm.add(rel)
        # A request may repeat files the card already owns; those need no grant.
        _require(req_norm - {relative(p) for p in task["artifacts"]}
                 == {relative(p) for p in added | set(delivered)}, "scope differs from worker request")
    else:
        # Legacy messages are evidence of the paths only. The Supervisor must
        # separately bind its resolution to this exact open blocker.
        _require(api.REVIEW_REQUEUE_INTENT_KEY not in task, "returned work requires structured request")
        _require(issue.get("message") and all(p in issue["message"] for p in added),
                 "missing original file request")
    checkout = api.repository_local_path(live, repo_id)
    _require(checkout is not None, "missing repository checkout path")
    original = set(_original_files(api, live, task, checkout, repo_id)) if not is_fe else set()
    # Parse each file at most once under the board locks, never across revisions.
    parsed = {}

    def references(path):
        if path not in parsed:
            parsed[path] = _python_references(checkout / path)
        return parsed[path]

    for p in added:
        path = api.repository_relative_artifact_path(live, p, repo_id) if is_fe else Path(p)
        _require((checkout / path).is_file() and (checkout / path).resolve() == checkout / path,
                 "existing engineering file required")
        if is_fe:
            _require(requested is not None, "execute-plans scope expansion requires structured request")
        elif path.is_relative_to(_BFF):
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
    returned_review = _editable(api, live, task, resolve_scope=resolve_scope)
    returned = api.REVIEW_REQUEUE_INTENT_KEY in task
    if returned:
        _validate_return_blockers(api, state, task)
    if returned or resolve_scope:
        _require(all(h["status"] == "done" for h in state.get("handoffs", [])
                     if h["task_id"] == task_id), "outstanding handoff")
        _validate_handoff_runtime(api, runtime, task_id)
    else:
        api.validate_reassignment_runtime_admission(task_id)

    prospective = deepcopy(state)
    candidate = api.get_task(prospective, task_id)
    delivered = {}
    if "artifacts" in changes:
        paths, delivered = _artifacts(api, live, state, task, changes["artifacts"],
                                      scope_request=resolve_scope)
        # Files a merged child delivered stop here, so they reach neither the
        # card nor writer checks.
        candidate["artifacts"] = [p for p in paths if p not in delivered]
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
    _require(candidate != task or delivered, "no plan change")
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
        _require(changes.keys() <= {"artifacts", "next"} and old <= new and (old < new or delivered), "add files only")
        # Match the request to the original assignment, including any verified
        # return. Only the audited candidate advances to the next generation.
        added = new - old
        if returned_review and added:
            # Only the reviewed assignment can add tests. Delivered files
            # have already been removed and confer no write authority.
            _require(record["task_generation"] == api.task_assignment_generation(task)
                     and record["reopened_by"] == task["reviewer"]
                     and all(Path(p).match("test_*.py") for p in added),
                     "returned review requires same-generation reviewer and test files")
        _scope_request(api, live, state, task, added, delivered)
        api.apply_task_lifecycle_transition(candidate, "reopen")
        candidate.pop("waiting_for")
        api.mark_blockers_resolved(prospective, task_id)
    api.validate_state(prospective)
    diff = {k: [task.get(k), candidate.get(k)] for k in task.keys() | candidate.keys()
            if task.get(k) != candidate.get(k)}
    _require(candidate.get(api.GITHUB_REVIEW_BRIDGE_KEY) == task.get(api.GITHUB_REVIEW_BRIDGE_KEY)
             and api.GITHUB_REVIEW_BRIDGE_KEY not in diff,
             "github_review_bridge is immutable")
    event = {
        "ts": candidate["last_update"], "agent": api.current_actor(), "type": "dev_plan_revised",
        "task_id": task_id, "message": reason.strip(), "changes": diff,
        "expected_sha256": expected_sha256, "result_sha256": api.task_mutation_cas_digest(candidate),
    }
    if delivered:
        event["scope_deliveries"] = [{"path": p, **delivered[p]}
                                     for p in changes["artifacts"] if p in delivered]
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
