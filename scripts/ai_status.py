#!/usr/bin/env python3
from __future__ import annotations

import gzip
import base64
import binascii
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from threading import local
from typing import Any, Generator, Mapping
from zoneinfo import ZoneInfo

# Status-command integrity validation runs after repo-local imports. Prevent
# those imports from creating an untracked __pycache__ that would make the
# command runtime fail its own dirty executable/import check.
sys.dont_write_bytecode = True

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1]
STATUS_ROOT_ENV = "PANTHEON_STATUS_ROOT"
STATUS_COMMAND_ROOT_ENV = "PANTHEON_COMMAND_ROOT"
STATUS_COMMAND_SHA_ENV = "PANTHEON_COMMAND_RUNTIME_SHA"
STATUS_COMMAND_REMOTE_ENV = "PANTHEON_COMMAND_REMOTE"
STATUS_COMMAND_BASE_REF_ENV = "PANTHEON_COMMAND_BASE_REF"
TASK_STATE_STORE_MODE_ENV = "PANTHEON_TASK_STATE_STORE_MODE"
TASK_STATE_EVENT_LOG_ENV = "PANTHEON_TASK_STATE_EVENT_LOG"
STATUS_OUTBOX_VISIBILITY_ENABLED_ENV = "PANTHEON_STATUS_OUTBOX_VISIBILITY_ENABLED"
AUTO_WORKER_ENV_MARKERS = (
    "ORCH_RUN_ID",
    "PANTHEON_WORKTREE_ROOT",
    "ORCH_WORKSPACE_PATH",
)


def _status_root_env_value() -> str:
    return str(os.environ.get(STATUS_ROOT_ENV) or "").strip()


def _resolve_status_root_from_env() -> Path:
    raw = _status_root_env_value()
    if raw:
        return Path(os.path.expanduser(raw)).resolve()
    return ROOT


STATUS_ROOT = _resolve_status_root_from_env()
ORCHESTRATOR_DIR = ROOT / ".orchestrator"
if str(ORCHESTRATOR_DIR) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR_DIR))

from review_independence import (
    AGENT_FAMILIES,
    agent_family,
    attach_review_independence_exception,
    build_review_independence_exception,
)
from dispatch_policy import (
    ALLOWLISTED_EXECUTION_RESOURCES,
    inspect_dispatch_wait,
    normalize_execution_resources,
    task_execution_resources,
    task_review_requeue_record,
)
import task_archive as task_archive_module
from task_archive import (
    ARCHIVE_TASKS_DIR,
    dependency_satisfied_for,
    DEFAULT_RECENT_LIMIT as DEFAULT_ARCHIVE_RECENT_LIMIT,
    TaskResolver,
    archive_display_path,
    archive_task_path,
    archive_task_snapshot,
    is_terminal_task,
    load_archive_index,
    load_archived_raw_bytes,
    load_archived_snapshot,
    rebuild_archive_index,
    recent_terminal_summaries,
)
from multi_repo_registry import (
    artifact_explicit_repository_id,
    artifact_repository_id,
    repository_configured_local_path,
    repository_local_path,
    repository_relative_artifact_path,
    repository_slug,
    resolve_repository,
    task_artifact_repository_ids,
    task_target_repository_id,
    validate_task_repository_scope,
)
from common import runtime_source_regular_file
from runtime_state import (
    _resolve_runtime_source_leaf,
    activity_audit_lock_file,
    canonical_task_state_lock_file,
    load_runtime_state_snapshot,
    runtime_state_lock,
)
from rewrite.task_state_store import (
    append_state_commit,
    load_snapshot,
    review_decision_task_digest,
    snapshot_transaction,
)
from rewrite.worker_recovery import task_has_active_worker_recovery
from rewrite import integration_receipt, task_machine, task_state_store
from rewrite.task_contract import (
    OpenPullRequestDiscovery,
    _delivery_contract_payload,
    _discover_open_pull_request_for_branch,
    _legacy_delivery_branch_pair,
    _mapping_has_pull_request_identity,
    _safe_repo_relative_path,
    _validated_pr_binding,
    exact_head_acceptance_evidence_matches,
    operator_acceptance_evidence_matches,
    pull_request_delivery_reason,
    require_current_pr_delivery_binding,
    requires_pr_delivery_binding,
    resolve_approval_binding,
    resolve_handoff_delivery_binding,
    resolve_operator_accept_delivery_binding,
    review_gate_delivery_kind,
    task_normalized_artifact_patterns,
    validate_delivery_binding_for_approval,
    validate_handoff_pr_delivery_binding,
    validate_reassignment_against_acceptance,
    validate_review_manifest_contract_path,
    validate_role_based_acceptance,
)
from development_bridge.dev_bridge_materialize import (
    _DEV_BRIDGE_MATERIALIZATION_LOCAL,
    dev_bridge_materialize_mutation_environment,
    dev_bridge_replay_ledger,
    load_dev_bridge_materialize_batch,
    read_dev_bridge_materialized_batch,
    run_dev_bridge_materialize_batch,
    validate_dev_bridge_batch_dependency_closure,
    verify_signed_dev_bridge_packet,
)
from rewrite.status_projection import (
    _mirror_log_tail,
    _task_text_fields,
    activity_log_message,
    build_dashboard_bundle,
    build_dispatch_policy_summary,
    canonical_tier_labels,
    count_terminal_since,
    dashboard_orchestrator_state,
    delivery_binding_stale_evidence,
    detect_truth_mismatches,
    display_task_status,
    display_task_title,
    expected_task_actor,
    format_display_timestamp,
    github_review_bridge_evidence_matches,
    int_config_setting,
    int_mapping_config_setting,
    load_json_file,
    localize_embedded_timestamps,
    merged_delivery_evidence,
    mismatch_resolution_hint,
    normalize_runtime_queue,
    normalize_runtime_workers,
    normalized_source_ref,
    parse_timestamp,
    pending_status_write_count,
    pid_is_alive,
    proc_pid_state,
    sync_docs_site,
    task_delivery_layer,
    task_status_is_nonterminal,
    terminal_archive_projection,
    worker_has_live_runtime,
    write_current_work,
    write_dashboard_bundle,
)
from common import (
    ActivityAuditInvariantError,
    CANONICAL_TASK_STATE_IDENTITY_ENV,
    DuplicateActivityJSONKeyError,
    WORKER_PROCESS_GENERATION_PREFIX,
    WORKER_PROCESS_GENERATION_SCHEMA_VERSION,
    activity_audit_invariant_error,
    activity_audit_lock_path,
    activity_audit_source_paths_unlocked,
    append_activity_log_entries_unlocked,
    canonical_task_state_lock_path,
    durable_write_bytes,
    first_symlink_component,
    github_review_bridge_required,
    github_review_identity,
    git_toplevel,
    has_unresolved_launch_reservation_for_candidate,
    normalize_github_repo_slug,
    prepare_activity_audit_unlocked,
    read_activity_log_tail_bytes,
    read_regular_file_bytes,
    recent_activity_event_digests_unlocked,
    recent_logical_activity,
    strict_activity_json_loads,
    utc_now as iso_now,
    canonical_task_state_identity_from_environment,
    validate_status_command_runtime,
    validated_activity_event_digests_unlocked,
    validated_queue_intent_binding,
    validated_retained_retry_ancestry,
    validated_worker_nested_bindings,
    worker_process_generation_id,
    worker_run_matches_recovery_replacement,
)

GIT_TOOLS_DIR = ROOT / "scripts" / "git"


def _commit_trailer_checker():
    """Lazily import the shared Git commit-identity checker.

    Deferred (rather than a module-level import) so a process that never
    reaches `done`-finalize commit-identity validation -- for example the
    reopen/handoff CLI paths -- does not require
    scripts/git/check_commit_trailers.py to be importable. A command root
    copy that only carries `scripts/*.py` (no `scripts/git/`) must still be
    able to run every ai_status.py command except the one that actually
    needs this module.
    """
    if str(GIT_TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(GIT_TOOLS_DIR))
    import check_commit_trailers

    return check_commit_trailers


# Derived dashboard rendering intentionally uses an atomic projection-only
# reader. Canonical mutation/admission callers must use runtime_state's locked
# APIs instead; taking a runtime lock here while task-state is held would
# reverse the global runtime -> task -> audit order.
load_runtime_state = load_runtime_state_snapshot

STATUS_FILE = STATUS_ROOT / "ai-status.json"
LOG_FILE = STATUS_ROOT / "ai-activity-log.jsonl"
LOG_ROTATE_MAX_BYTES = int(os.environ.get("AI_STATUS_LOG_ROTATE_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_ROTATE_KEEP_LINES = int(os.environ.get("AI_STATUS_LOG_ROTATE_KEEP_LINES", "1000"))
STATUS_ACTIVITY_OUTBOX_KEY = "status_activity_outbox"
STATUS_ACTIVITY_OUTBOX_SCHEMA_VERSION = 1
STATUS_ARCHIVE_OUTBOX_KEY = "status_archive_outbox"
STATUS_ARCHIVE_OUTBOX_SCHEMA_VERSION = task_archive_module.STATUS_ARCHIVE_OUTBOX_SCHEMA_VERSION
TERMINAL_FACTS_KEY = "terminal_facts"
ARCHIVE_RECEIPTS_KEY = "archive_receipts"
ARCHIVE_RECEIPT_SCHEMA_VERSION = 1
REVIEW_REQUEUE_INTENT_KEY = "review_requeue_intent"
REVIEW_REQUEUE_INTENT_SCHEMA_VERSION = 1
WORKER_RECOVERY_TASK_KEY = "worker_recovery"
WORKER_RECOVERY_RECEIPTS_KEY = "worker_recovery_receipts"
RECOGNIZED_WORKER_RECOVERY_STATUSES = frozenset(
    {"pending", "held", "resolved", "reassigned", "materialized"}
)
SUPERVISOR_DISPATCH_BATCH_SCHEMA_VERSION = 1
SUPERVISOR_DISPATCH_BATCH_MAX_MUTATIONS = 64
SUPERVISOR_DISPATCH_BATCH_COMMAND = "supervisor-dispatch-batch"
DEV_BRIDGE_BATCH_SCHEMA_VERSION = 1
DEV_BRIDGE_BATCH_MAX_TASKS = 64
DEV_BRIDGE_BATCH_MATERIALIZE_COMMAND = "dev-bridge-materialize-batch"
DEV_BRIDGE_BATCH_READBACK_COMMAND = "dev-bridge-materialize-readback"
# Work classes describe signed task scope, not a separate MFA permission.
# Only live work receives an explicit operator hold at intake; existing holds
# and canonical task/dependency/readback checks apply to every class.
DEV_BRIDGE_FUNCTIONAL_WORK_CLASSES = frozenset(
    {"functional", "paper", "read_only", "ci", "reconcile_only"}
)
DEV_BRIDGE_WORK_CLASSES = DEV_BRIDGE_FUNCTIONAL_WORK_CLASSES | {
    "security",
    "hosted",
    "live",
}
DEV_BRIDGE_BATCH_ACTOR = "assistant.dev.source"
GLOBAL_STATUS_LOCK_ORDER = (
    "runtime_admission",
    "task_state",
    "activity_audit",
)
_ACTIVITY_TRANSACTION_LOCAL = local()
_TASK_STATE_TRANSACTION_LOCAL = local()
_STATUS_COMMAND_LEASE_LOCAL = local()
_EXTERNAL_MUTATION_PREFLIGHT_LOCAL = local()
LOCAL_HUMAN_OPS_ENV = "PANTHEON_LOCAL_HUMAN_OPS"
TASK_BRIEF_MAX_BYTES = 16 * 1024
DEFAULT_ASSIGNMENT_NEXT = "Assignment created"
NON_CREATION_NEXT_EXACT = frozenset(
    {
        DEFAULT_ASSIGNMENT_NEXT,
        "Ownership updated",
    }
)
NON_CREATION_NEXT_PREFIXES = (
    "Supervisor auto-started ",
    "Supervisor resumed ",
    "Supervisor re-dispatched ",
)
LOCAL_HUMAN_OPS_ACTIONS = frozenset(
    {
        "assign",
        "set-brief",
        "recover-briefs",
        "milestone",
        "dependency-track",
        "dependency-contract",
        "execution-resource",
        "artifact-contract",
        "reopen",
        "resume_integration",
        "note",
        "reconcile_merged_done",
        "supersede",
        "retire_archive_collision",
        "sync",
        "archive_correct_review_file",
        "archive_reconcile",
        "archive_collision_fence",
        "record_terminal_fact",
        "operator_accept",
        "handoff",
    }
)
DEV_BRIDGE_CONSUMED_KEY = "consumed_dev_bridge_packets"
LEGACY_OPERATOR_ASSERTION_KEYS = (
    "consumed_operator_assertions",
    "consumed_canonical_mutation_assertions",
)
def resolve_orchestrator_state_file(status_root: Path) -> Path:
    worker_runtime_path = status_root / ".orchestrator" / "worker-runtime" / "state.json"
    legacy_path = status_root / ".orchestrator" / "state.json"
    worker_runtime_queue = status_root / ".orchestrator" / "worker-runtime" / "approval-queue.json"
    legacy_queue = status_root / ".orchestrator" / "approval-queue.json"
    if runtime_source_regular_file(worker_runtime_path):
        return worker_runtime_path
    if runtime_source_regular_file(legacy_path):
        return legacy_path
    if runtime_source_regular_file(legacy_queue) and not runtime_source_regular_file(worker_runtime_queue):
        return legacy_path
    return worker_runtime_path


def resolve_approval_queue_file(status_root: Path) -> Path:
    worker_runtime_state = status_root / ".orchestrator" / "worker-runtime" / "state.json"
    legacy_state = status_root / ".orchestrator" / "state.json"
    worker_runtime_queue = status_root / ".orchestrator" / "worker-runtime" / "approval-queue.json"
    legacy_queue = status_root / ".orchestrator" / "approval-queue.json"
    if runtime_source_regular_file(worker_runtime_queue):
        return worker_runtime_queue
    if runtime_source_regular_file(legacy_queue):
        return legacy_queue
    if runtime_source_regular_file(legacy_state) and not runtime_source_regular_file(worker_runtime_state):
        return legacy_queue
    return worker_runtime_queue


CURRENT_WORK_FILE = STATUS_ROOT / "current-work.md"
DOCS_SITE_DIR = STATUS_ROOT / "docs-site"
CONFIG_FILE = ROOT / ".orchestrator" / "config.json"
ORCHESTRATOR_STATE_FILE = resolve_orchestrator_state_file(STATUS_ROOT)
APPROVAL_QUEUE_FILE = resolve_approval_queue_file(STATUS_ROOT)
DASHBOARD_BUNDLE_FILE = STATUS_ROOT / "dashboard-bundle.json"


def configure_status_root_paths(status_root: str | Path) -> Path:
    """Bind every governed status/archive/audit path to one root."""

    global STATUS_ROOT
    global STATUS_FILE, LOG_FILE, CURRENT_WORK_FILE, DOCS_SITE_DIR
    global ORCHESTRATOR_STATE_FILE, APPROVAL_QUEUE_FILE
    global DASHBOARD_BUNDLE_FILE, ARCHIVE_TASKS_DIR

    root = Path(status_root).expanduser().resolve()
    STATUS_ROOT = root
    STATUS_FILE = root / "ai-status.json"
    LOG_FILE = root / "ai-activity-log.jsonl"
    CURRENT_WORK_FILE = root / "current-work.md"
    DOCS_SITE_DIR = root / "docs-site"
    ORCHESTRATOR_STATE_FILE = resolve_orchestrator_state_file(root)
    APPROVAL_QUEUE_FILE = resolve_approval_queue_file(root)
    DASHBOARD_BUNDLE_FILE = root / "dashboard-bundle.json"

    task_archive_module.STATUS_ROOT = root
    task_archive_module.STATUS_FILE = STATUS_FILE
    task_archive_module.ARCHIVE_DIR = root / "ai-task-archive"
    task_archive_module.ARCHIVE_TASKS_DIR = task_archive_module.ARCHIVE_DIR / "tasks"
    task_archive_module.ARCHIVE_INDEX_FILE = task_archive_module.ARCHIVE_DIR / "index.json"
    ARCHIVE_TASKS_DIR = task_archive_module.ARCHIVE_TASKS_DIR
    return root


configure_status_root_paths(STATUS_ROOT)


def _auto_worker_requires_explicit_status_root() -> bool:
    return any(str(os.environ.get(marker) or "").strip() for marker in AUTO_WORKER_ENV_MARKERS)


def _worker_workspace_root() -> Path | None:
    roots: list[tuple[str, Path]] = []
    env_names = ("PANTHEON_WORKTREE_ROOT", "ORCH_WORKSPACE_PATH")
    present: list[str] = []
    for env_name in env_names:
        raw = str(os.environ.get(env_name) or "").strip()
        if not raw:
            continue
        present.append(env_name)
        expanded = Path(os.path.expanduser(raw))
        if not expanded.is_absolute():
            raise RuntimeError(f"{env_name} must be an absolute path when set")
        symlink_component = first_symlink_component(expanded)
        if symlink_component is not None:
            raise RuntimeError(
                f"{env_name} cannot include a symlink component: {symlink_component}"
            )
        roots.append((env_name, expanded.resolve()))
    if not roots:
        return None
    if len(present) != len(env_names):
        missing = [name for name in env_names if name not in present]
        raise RuntimeError(
            "delivery workspace binding requires both PANTHEON_WORKTREE_ROOT and "
            f"ORCH_WORKSPACE_PATH; missing {', '.join(missing)}"
        )
    first_name, first_root = roots[0]
    for env_name, root in roots[1:]:
        if root != first_root:
            raise RuntimeError(
                f"{first_name} and {env_name} disagree on delivery worktree root: "
                f"{first_root} != {root}"
            )
    return first_root


def _status_root_from_runtime_path(raw: str, *, label: str) -> Path:
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        raise RuntimeError(f"{label} must be absolute when set")
    symlink_comp = first_symlink_component(path)
    if symlink_comp is not None:
        raise RuntimeError(f"{label} path contains a symlink component: {symlink_comp}")
    if path.is_symlink():
        raise RuntimeError(f"{label} cannot be a symlink: {path}")
    resolved = path.resolve()
    parent = resolved.parent
    if (
        parent.name not in {"status", "heartbeats"}
        or parent.parent.name != "worker-runtime"
        or parent.parent.parent.name != ".orchestrator"
    ):
        raise RuntimeError(
            f"{label} is not under .orchestrator/worker-runtime: {resolved}"
        )
    return parent.parent.parent.parent.resolve()


def _supervisor_expected_status_root() -> Path | None:
    roots: list[Path] = []
    for env_name in ("ORCH_RUNNER_STATUS_PATH", "ORCH_HEARTBEAT_PATH"):
        raw = str(os.environ.get(env_name) or "").strip()
        if not raw:
            continue
        root = _status_root_from_runtime_path(raw, label=env_name)
        if root not in roots:
            roots.append(root)
    if len(roots) > 1:
        raise RuntimeError(
            "ORCH_RUNNER_STATUS_PATH and ORCH_HEARTBEAT_PATH disagree on "
            f"the supervisor coordination root: {roots[0]} != {roots[1]}"
        )
    return roots[0] if roots else None


def _command_env(name: str, default: str = "") -> str:
    return str(os.environ.get(name) or default).strip()


def validate_status_command_runtime_binding() -> None:
    """Ensure auto-worker status commands run from the installed command root."""

    store_mode = _command_env(TASK_STATE_STORE_MODE_ENV).lower()
    if store_mode != "authoritative":
        raise RuntimeError(
            f"{TASK_STATE_STORE_MODE_ENV}=authoritative is required for status commands"
        )
    raw_event_log = _command_env(TASK_STATE_EVENT_LOG_ENV)
    if not raw_event_log or not Path(os.path.expanduser(raw_event_log)).is_absolute():
        raise RuntimeError(
            f"{TASK_STATE_EVENT_LOG_ENV} must be an absolute path in authoritative mode"
        )
    if not _command_env(CANONICAL_TASK_STATE_IDENTITY_ENV):
        raise RuntimeError(
            f"{CANONICAL_TASK_STATE_IDENTITY_ENV} is required in authoritative mode"
        )

    raw_root = _command_env(STATUS_COMMAND_ROOT_ENV)
    if not raw_root:
        if _auto_worker_requires_explicit_status_root():
            raise RuntimeError(
                "PANTHEON_COMMAND_ROOT is required for auto-worker status commands"
            )
        return

    expected_sha = _command_env(STATUS_COMMAND_SHA_ENV)
    if not expected_sha:
        raise RuntimeError("PANTHEON_COMMAND_RUNTIME_SHA is required for auto-worker status commands")

    expected_remote = _command_env(STATUS_COMMAND_REMOTE_ENV, "ajoe734/pantheon")
    base_ref = _command_env(STATUS_COMMAND_BASE_REF_ENV, "origin/dev") or "origin/dev"
    runtime = validate_status_command_runtime(
        Path(os.path.expanduser(raw_root)),
        expected_sha=expected_sha,
        expected_remote=expected_remote,
        base_ref=base_ref,
    )
    command_root = Path(runtime["root"])

    current_root = ROOT.resolve()
    if current_root != command_root:
        raise RuntimeError(
            "auto-worker status command must execute the installed command runtime: "
            f"running {current_root}, expected {command_root}"
        )

STATUS_WORKER_PROCESS_GENERATION_SCHEMA_VERSION = (
    WORKER_PROCESS_GENERATION_SCHEMA_VERSION
)
STATUS_WORKER_PROCESS_GENERATION_PREFIX = WORKER_PROCESS_GENERATION_PREFIX
status_worker_process_generation_id = worker_process_generation_id


def _clear_status_command_lease_binding() -> None:
    try:
        delattr(_STATUS_COMMAND_LEASE_LOCAL, "binding")
    except AttributeError:
        pass


def local_human_ops_requested() -> bool:
    if str(os.environ.get("ORCH_RUN_ID") or "").strip():
        return False
    return str(os.environ.get(LOCAL_HUMAN_OPS_ENV) or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def local_human_ops_audit_fields() -> dict[str, Any]:
    if not local_human_ops_requested():
        return {}
    fields: dict[str, Any] = {"operator_mode": "local_human_ops"}
    reason = str(os.environ.get("HUMAN_OPS_REASON") or "").strip()
    if reason:
        fields["operator_reason"] = reason
    return fields


def _validated_status_command_worker_lease(
    worker: Mapping[str, Any],
    *,
    run_id: str,
    task_id: str,
) -> dict[str, Any]:
    worker_run_id = str(worker.get("run_id") or "").strip()
    worker_task_id = str(worker.get("task_id") or "").strip()
    queue_event_id = str(worker.get("queue_event_id") or "").strip()
    process_generation = str(worker.get("process_generation") or "").strip()
    pid = worker.get("pid")
    pid_start_ticks = worker.get("pid_start_ticks")
    request_snapshot = worker.get("request_snapshot")
    snapshot_generation = (
        request_snapshot.get("task_generation")
        if isinstance(request_snapshot, Mapping)
        else None
    )
    metadata_generation = (
        (request_snapshot.get("metadata") or {}).get("task_generation")
        if isinstance(request_snapshot, Mapping)
        and isinstance(request_snapshot.get("metadata"), Mapping)
        else None
    )
    raw_task_generation = worker.get("task_generation")
    generation_values = [
        value
        for value in (raw_task_generation, snapshot_generation, metadata_generation)
        if value is not None
    ]
    if not generation_values or any(
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        for value in generation_values
    ) or len(set(generation_values)) != 1:
        raise RuntimeError(
            f"active status command lease for ORCH_RUN_ID={run_id} has no exact task generation"
        )
    task_generation = int(generation_values[0])
    if worker_run_id != run_id or worker_task_id != task_id:
        raise RuntimeError("active status command process generation has mismatched run/task identity")
    if (
        not queue_event_id
        or not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or not isinstance(pid_start_ticks, int)
        or isinstance(pid_start_ticks, bool)
        or pid_start_ticks <= 0
    ):
        raise RuntimeError(
            f"active status command lease for ORCH_RUN_ID={run_id} has no exact process generation"
        )
    expected = status_worker_process_generation_id(
        task_id=task_id,
        worker_run_id=run_id,
        queue_event_id=queue_event_id,
        pid=pid,
        pid_start_ticks=pid_start_ticks,
    )
    if process_generation != expected:
        raise RuntimeError(
            f"active status command lease for ORCH_RUN_ID={run_id} has invalid process generation"
        )
    return {
        "schema_version": STATUS_WORKER_PROCESS_GENERATION_SCHEMA_VERSION,
        "task_id": task_id,
        "worker_run_id": run_id,
        "queue_event_id": queue_event_id,
        "pid": pid,
        "pid_start_ticks": pid_start_ticks,
        "process_generation": process_generation,
        "task_generation": task_generation,
        "actor": normalize_worker_actor(dict(worker)),
        "workspace_repository_id": str(
            _worker_metadata_value(worker, "workspace_repository_id") or ""
        ).strip(),
        "workspace_branch": str(
            _worker_metadata_value(worker, "workspace_branch") or ""
        ).strip(),
        "workspace_source_root": str(
            _worker_metadata_value(worker, "workspace_source_root") or ""
        ).strip(),
    }


def status_command_metadata() -> dict[str, Any] | None:
    raw_root = _command_env(STATUS_COMMAND_ROOT_ENV)
    raw_sha = _command_env(STATUS_COMMAND_SHA_ENV)
    if not raw_root and not raw_sha:
        return None
    delivery_root = _worker_workspace_root()
    payload: dict[str, Any] = {
        "command_root": str(Path(os.path.expanduser(raw_root)).resolve()) if raw_root else None,
        "source_sha": raw_sha or None,
        "base_ref": _command_env(STATUS_COMMAND_BASE_REF_ENV) or None,
        "remote": normalize_github_repo_slug(
            _command_env(STATUS_COMMAND_REMOTE_ENV)
        ),
        "status_root": str(STATUS_ROOT),
        "delivery_root": str(delivery_root) if delivery_root is not None else None,
        "wrapper_root": str(os.environ.get("PANTHEON_STATUS_COMMAND_WRAPPER_ROOT") or "").strip() or None,
    }
    worker_lease = getattr(_STATUS_COMMAND_LEASE_LOCAL, "binding", None)
    if isinstance(worker_lease, Mapping):
        payload["worker_lease"] = dict(worker_lease)
    return {key: value for key, value in payload.items() if value not in (None, "")}


TASK_ID_COMMAND_ARG_INDEX: dict[str, int] = {
    "assign": 0,
    "set-brief": 0,
    "milestone": 0,
    "dependency-track": 0,
    "execution-resource": 0,
    "artifact-contract": 0,
    "start": 0,
    "progress": 0,
    "note": 0,
    "reopen": 0,
    "handoff": 0,
    "blocker": 0,
    "done": 0,
    "reconcile_merged_done": 0,
    "supersede": 0,
    "retire_archive_collision": 0,
    "archive_collision_fence": 0,
    "approve": 0,
    "archive_correct_review_file": 0,
}
ACTIVE_WORKER_LEASE_STATUSES = {
    "running",
    "started",
    "waiting_approval",
    "suspended_approval",
    "retry_backoff",
    "stalled",
}


def _parse_utc_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _metadata_path(value: Any, *, label: str) -> Path:
    text = str(value or "").strip()
    if not text:
        raise RuntimeError(f"{label} is required for active status command lease validation")
    path = Path(os.path.expanduser(text))
    if not path.is_absolute():
        raise RuntimeError(f"{label} must be an absolute path")
    symlink_component = first_symlink_component(path)
    if symlink_component is not None:
        raise RuntimeError(f"{label} cannot include a symlink component: {symlink_component}")
    return path.resolve()


def _worker_status_command_runtime(worker: Mapping[str, Any]) -> Mapping[str, Any] | None:
    direct = worker.get("status_command_runtime")
    if isinstance(direct, Mapping):
        return direct
    metadata = worker.get("metadata")
    if isinstance(metadata, Mapping) and isinstance(metadata.get("status_command_runtime"), Mapping):
        return metadata["status_command_runtime"]
    snapshot = worker.get("request_snapshot")
    if isinstance(snapshot, Mapping):
        snapshot_metadata = snapshot.get("metadata")
        if isinstance(snapshot_metadata, Mapping) and isinstance(snapshot_metadata.get("status_command_runtime"), Mapping):
            return snapshot_metadata["status_command_runtime"]
    return None


def _worker_metadata_value(worker: Mapping[str, Any], key: str) -> Any:
    value = worker.get(key)
    if value not in (None, ""):
        return value
    snapshot = worker.get("request_snapshot")
    if isinstance(snapshot, Mapping):
        metadata = snapshot.get("metadata")
        if isinstance(metadata, Mapping):
            value = metadata.get(key)
            if value not in (None, ""):
                return value
    return None


def _command_task_id(command: str, args: list[str]) -> str | None:
    index = TASK_ID_COMMAND_ARG_INDEX.get(command)
    if index is None or len(args) <= index:
        return None
    return str(args[index] or "").strip() or None


def _find_worker_worktree_lease(
    runtime_state: Mapping[str, Any],
    *,
    worker: Mapping[str, Any],
    task_id: str | None,
    workspace_root: Path | None,
    status_root: Path,
) -> tuple[str, Mapping[str, Any]] | None:
    raw_leases = (
        runtime_state.get("worker_worktrees", {})
        if isinstance(runtime_state.get("worker_worktrees"), Mapping)
        else {}
    ).get("leases", {})
    if not isinstance(raw_leases, Mapping):
        return None
    snapshot = worker.get("request_snapshot")
    metadata = snapshot.get("metadata") if isinstance(snapshot, Mapping) else None
    workspace_task_id = ""
    if isinstance(metadata, Mapping):
        workspace_task_id = str(metadata.get("workspace_task_id") or "").strip()
    workspace_task_id = workspace_task_id or str(task_id or "").strip()
    if workspace_task_id and isinstance(raw_leases.get(workspace_task_id), Mapping):
        return workspace_task_id, raw_leases[workspace_task_id]
    for key, candidate in raw_leases.items():
        if not isinstance(candidate, Mapping):
            continue
        if task_id and str(candidate.get("task_id") or "").strip() not in {"", task_id}:
            continue
        try:
            candidate_status_root = _metadata_path(candidate.get("status_root"), label="worker_worktrees lease status_root")
        except RuntimeError:
            continue
        if candidate_status_root != status_root:
            continue
        if workspace_root is not None:
            try:
                candidate_path = _metadata_path(candidate.get("path"), label="worker_worktrees lease path")
            except RuntimeError:
                continue
            if candidate_path != workspace_root:
                continue
        return str(key), candidate
    return None


def _declared_lease_workspace_roots(
    runtime_state: Mapping[str, Any],
    *,
    worker: Mapping[str, Any],
    task_id: str | None,
    status_root: Path,
) -> tuple[Path, ...]:
    """Return the worktree roots the supervisor recorded for this worker run.

    Both sources live in central runtime state, which is written by the
    supervisor outside every task worktree.  A candidate can rewrite its own
    environment but not this file, so these paths stay true even when the
    worker's workspace variables are missing.
    """

    roots: list[Path] = []
    raw_workspace = _worker_metadata_value(worker, "workspace_path")
    if raw_workspace not in (None, ""):
        roots.append(_metadata_path(raw_workspace, label="worker workspace_path"))
    lease_match = _find_worker_worktree_lease(
        runtime_state,
        worker=worker,
        task_id=task_id,
        workspace_root=None,
        status_root=status_root,
    )
    if lease_match is not None:
        raw_lease_path = lease_match[1].get("path")
        if raw_lease_path not in (None, ""):
            roots.append(_metadata_path(raw_lease_path, label="worktree lease path"))
    ordered: list[Path] = []
    for root in roots:
        if root not in ordered:
            ordered.append(root)
    return tuple(ordered)


def active_lease_workspace_roots() -> tuple[Path, ...]:
    """Return the canonical candidate-controlled worktrees for this run.

    ``PANTHEON_WORKTREE_ROOT`` / ``ORCH_WORKSPACE_PATH`` cannot be the
    authority for "which directory is candidate-controlled": the candidate owns
    its own environment and can simply unset both, which silently removes its
    worktree from every workspace-scoped boundary while its run lease stays
    valid.  Consumers that need that boundary — notably the protected closeout
    verifier's forbidden roots — must ask the supervisor's runtime state
    instead.  Returns an empty tuple when there is no active run lease.
    """

    run_id = str(os.environ.get("ORCH_RUN_ID") or "").strip()
    if not run_id:
        return ()
    config = load_config()
    runtime_state = load_runtime_state_snapshot(config)
    workers = runtime_state.get("workers", {})
    worker = workers.get(run_id) if isinstance(workers, Mapping) else None
    if not isinstance(worker, Mapping):
        raise RuntimeError(
            f"active status command lease not found for ORCH_RUN_ID={run_id}"
        )
    task_id = str(worker.get("task_id") or "").strip() or str(
        os.environ.get("ORCH_TASK_ID") or ""
    ).strip()
    return _declared_lease_workspace_roots(
        runtime_state,
        worker=worker,
        task_id=task_id or None,
        status_root=STATUS_ROOT.resolve(),
    )


def normalize_logical_actor(name: str | None) -> str:
    if not name:
        return ""
    trimmed = str(name).strip()
    slot_id = trimmed.lower().replace("-", "_")
    slot_match = re.fullmatch(r"codex([12])_[1-4]", slot_id)
    if slot_match:
        return "codex" if slot_match.group(1) == "1" else "codex2"
    return canonical_agent_name(trimmed).casefold()


def validate_active_status_command_lease(
    command: str,
    args: list[str],
    *,
    runtime_state_snapshot: Mapping[str, Any] | None = None,
    config_snapshot: dict[str, Any] | None = None,
) -> None:
    """Validate the supervisor-issued worker lease before canonical mutation."""

    _clear_status_command_lease_binding()
    run_id = str(os.environ.get("ORCH_RUN_ID") or "").strip()
    actor = current_actor()

    if not run_id:
        if local_human_ops_requested():
            if command not in LOCAL_HUMAN_OPS_ACTIONS:
                raise RuntimeError(
                    f"local Human/Ops cannot authorize {command}; allowed actions are "
                    + ", ".join(sorted(LOCAL_HUMAN_OPS_ACTIONS))
                )
            return
        raise RuntimeError(
            "canonical mutation requires an exact active worker lease or explicit "
            f"local Human/Ops mode ({LOCAL_HUMAN_OPS_ENV}=1)"
        )

    config = config_snapshot if isinstance(config_snapshot, dict) else load_config()
    runtime_state = (
        runtime_state_snapshot
        if isinstance(runtime_state_snapshot, Mapping)
        else load_runtime_state_snapshot(config)
    )
    workers = runtime_state.get("workers", {})
    if not isinstance(workers, Mapping):
        raise RuntimeError("central runtime state has no worker records")
    worker = workers.get(run_id)
    if not isinstance(worker, Mapping):
        raise RuntimeError(f"active status command lease not found for ORCH_RUN_ID={run_id}")

    # Bind lease to normalized logical actor
    worker_actor = normalize_worker_actor(dict(worker))
    if worker_actor:
        normalized_actor = normalize_logical_actor(actor)
        normalized_worker_agent = normalize_logical_actor(worker_actor)
        if normalized_actor != normalized_worker_agent:
            raise RuntimeError(
                f"status command lease AI identity mismatch: actor {actor} (normalized: {normalized_actor}) != worker actor {worker_actor} (normalized: {normalized_worker_agent})"
            )

    status = str(worker.get("status") or "").strip()
    if status not in ACTIVE_WORKER_LEASE_STATUSES:
        raise RuntimeError(
            f"active status command lease for ORCH_RUN_ID={run_id} is not running: {status or 'missing'}"
        )
    expires_at = _parse_utc_timestamp(worker.get("lease_expires_at"))
    if expires_at is None:
        raise RuntimeError(f"active status command lease for ORCH_RUN_ID={run_id} has no lease_expires_at")
    if datetime.now(timezone.utc) > expires_at:
        raise RuntimeError(f"active status command lease for ORCH_RUN_ID={run_id} is expired")

    command_task_id = _command_task_id(command, args)
    env_task_id = str(os.environ.get("ORCH_TASK_ID") or "").strip()
    worker_task_id = str(worker.get("task_id") or "").strip()
    expected_task_id = command_task_id or env_task_id
    if command_task_id and env_task_id and command_task_id != env_task_id:
        raise RuntimeError(
            f"status command task mismatch: argv task {command_task_id} != ORCH_TASK_ID {env_task_id}"
        )
    if worker_task_id and expected_task_id and worker_task_id != expected_task_id:
        raise RuntimeError(
            f"status command task mismatch: worker task {worker_task_id} != command task {expected_task_id}"
        )
    if worker_task_id and not expected_task_id:
        raise RuntimeError(
            f"status command task identity is required for worker task {worker_task_id}"
        )

    status_root = STATUS_ROOT.resolve()
    worker_status_root = _metadata_path(
        _worker_metadata_value(worker, "status_root"),
        label="worker status_root",
    )
    if worker_status_root != status_root:
        raise RuntimeError(
            f"status command root mismatch: worker status_root {worker_status_root} != {status_root}"
        )

    workspace_root = _worker_workspace_root()
    worker_workspace_raw = _worker_metadata_value(worker, "workspace_path")
    if worker_workspace_raw not in (None, ""):
        worker_workspace = _metadata_path(worker_workspace_raw, label="worker workspace_path")
        # The supervisor recorded which worktree this run owns.  Treating the
        # environment binding as optional let a candidate unset both workspace
        # variables and drop out of every workspace-scoped check while its
        # lease stayed valid, so the canonical value is the authority here and
        # an absent binding fails closed instead of widening the lease.
        if workspace_root is None:
            raise RuntimeError(
                f"status command workspace binding is required: lease for ORCH_RUN_ID={run_id} "
                f"owns worktree {worker_workspace} but PANTHEON_WORKTREE_ROOT and "
                "ORCH_WORKSPACE_PATH are unset"
            )
        if worker_workspace != workspace_root:
            raise RuntimeError(
                f"status command workspace mismatch: worker workspace {worker_workspace} != {workspace_root}"
            )
        workspace_root = worker_workspace

    runtime_metadata = status_command_metadata() or {}
    issued_runtime = _worker_status_command_runtime(worker)
    if not isinstance(issued_runtime, Mapping):
        raise RuntimeError(f"active status command lease for ORCH_RUN_ID={run_id} has no issued command runtime")
    issued_root = _metadata_path(issued_runtime.get("command_root"), label="issued command_root")
    running_root = _metadata_path(runtime_metadata.get("command_root"), label="running command_root")
    if issued_root != running_root:
        raise RuntimeError(
            f"status command runtime root mismatch: issued {issued_root} != running {running_root}"
        )
    issued_sha = str(issued_runtime.get("source_sha") or "").strip()
    running_sha = str(runtime_metadata.get("source_sha") or "").strip()
    if not issued_sha or issued_sha != running_sha:
        raise RuntimeError(
            f"status command runtime SHA mismatch: issued {issued_sha or 'missing'} != running {running_sha or 'missing'}"
        )

    lease_match = _find_worker_worktree_lease(
        runtime_state,
        worker=worker,
        task_id=worker_task_id or expected_task_id,
        workspace_root=workspace_root,
        status_root=status_root,
    )
    if lease_match is None:
        raise RuntimeError(f"active worktree lease not found for ORCH_RUN_ID={run_id}")
    lease_key, lease = lease_match
    if worker_task_id and str(lease.get("task_id") or "").strip() not in {"", worker_task_id}:
        raise RuntimeError(
            f"worktree lease task mismatch for {lease_key}: {lease.get('task_id')} != {worker_task_id}"
        )
    lease_status_root = _metadata_path(lease.get("status_root"), label="worktree lease status_root")
    if lease_status_root != status_root:
        raise RuntimeError(
            f"worktree lease status root mismatch for {lease_key}: {lease_status_root} != {status_root}"
        )
    worker_repository_id = str(
        _worker_metadata_value(worker, "workspace_repository_id") or ""
    ).strip()
    lease_repository_id = str(lease.get("repository_id") or "").strip()
    if not worker_repository_id or not lease_repository_id:
        raise RuntimeError(
            f"worktree lease {lease_key} has no exact delivery repository identity"
        )
    if worker_repository_id != lease_repository_id:
        raise RuntimeError(
            f"worktree lease repository mismatch for {lease_key}: "
            f"{lease_repository_id} != {worker_repository_id}"
        )
    raw_lease_path = lease.get("path")
    if raw_lease_path not in (None, ""):
        lease_path = _metadata_path(raw_lease_path, label="worktree lease path")
        if workspace_root is None:
            raise RuntimeError(
                f"status command workspace binding is required: worktree lease {lease_key} "
                f"owns {lease_path} but PANTHEON_WORKTREE_ROOT and ORCH_WORKSPACE_PATH "
                "are unset"
            )
        if lease_path != workspace_root:
            raise RuntimeError(
                f"worktree lease path mismatch for {lease_key}: {lease_path} != {workspace_root}"
            )

    _STATUS_COMMAND_LEASE_LOCAL.binding = _validated_status_command_worker_lease(
        worker,
        run_id=run_id,
        task_id=worker_task_id or str(expected_task_id or ""),
    )


def _path_parent_under_root(path: Path, root: Path) -> bool:
    try:
        path.parent.resolve().relative_to(root)
        return True
    except (OSError, ValueError):
        return False


def _existing_path_is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _validate_directory_no_symlinks_recursive(directory: Path, label: str) -> None:
    if directory.is_symlink():
        raise RuntimeError(f"PANTHEON_STATUS_ROOT {label} directory cannot be a symlink: {directory}")
    if not directory.exists() or not directory.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(directory):
        for dirname in dirnames:
            p = Path(dirpath) / dirname
            if p.is_symlink():
                raise RuntimeError(f"PANTHEON_STATUS_ROOT {label} component cannot be a symlink: {p}")
        for filename in filenames:
            p = Path(dirpath) / filename
            if p.is_symlink():
                raise RuntimeError(f"PANTHEON_STATUS_ROOT {label} leaf cannot be a symlink: {p}")


def validate_status_root_binding() -> None:
    """Fail closed before any governed status command can hit a stale worktree."""

    raw_root = _status_root_env_value()
    if not raw_root:
        if _auto_worker_requires_explicit_status_root():
            raise RuntimeError(
                "PANTHEON_STATUS_ROOT is required for auto workers running outside "
                "the supervisor coordination root"
            )
        return

    expanded_root = Path(os.path.expanduser(raw_root))
    if not expanded_root.is_absolute():
        raise RuntimeError("PANTHEON_STATUS_ROOT must be an absolute path")
    symlink_component = first_symlink_component(expanded_root)
    if symlink_component is not None:
        raise RuntimeError(
            f"PANTHEON_STATUS_ROOT cannot include a symlink component: {symlink_component}"
        )

    root = expanded_root.resolve()
    if root != STATUS_ROOT:
        raise RuntimeError(
            f"PANTHEON_STATUS_ROOT binding mismatch: env resolves to {root}, "
            f"module is bound to {STATUS_ROOT}"
        )
    if not root.exists() or not root.is_dir():
        raise RuntimeError(f"PANTHEON_STATUS_ROOT does not exist or is not a directory: {root}")

    workspace_root = _worker_workspace_root()
    if workspace_root is not None and root == workspace_root:
        raise RuntimeError(
            "PANTHEON_STATUS_ROOT must point at the supervisor coordination "
            "root, not the isolated task worktree"
        )
    expected_root = _supervisor_expected_status_root()
    if expected_root is not None and root != expected_root:
        raise RuntimeError(
            "PANTHEON_STATUS_ROOT does not match the supervisor runtime "
            f"coordination root: {root} != {expected_root}"
        )

    git_root = git_toplevel(root)
    if git_root != root:
        raise RuntimeError(
            f"PANTHEON_STATUS_ROOT must be a git repository root: {root}"
        )
    if not STATUS_FILE.exists() or not STATUS_FILE.is_file():
        raise RuntimeError(
            f"PANTHEON_STATUS_ROOT is missing required ai-status.json: {STATUS_FILE}"
        )
    symlink_comp_status = first_symlink_component(STATUS_FILE)
    if symlink_comp_status is not None:
        raise RuntimeError(f"ai-status.json cannot be a symlink: {STATUS_FILE} (contains symlink component: {symlink_comp_status})")
    if _existing_path_is_symlink(STATUS_FILE):
        raise RuntimeError(f"ai-status.json cannot be a symlink: {STATUS_FILE}")

    for label, path in {
        "activity_log": LOG_FILE,
        "current_work": CURRENT_WORK_FILE,
        "docs_site": DOCS_SITE_DIR,
        "dashboard_bundle": DASHBOARD_BUNDLE_FILE,
        "orchestrator_state": ORCHESTRATOR_STATE_FILE,
        "approval_queue": APPROVAL_QUEUE_FILE,
        "archive_dir": task_archive_module.ARCHIVE_DIR,
        "archive_tasks_dir": task_archive_module.ARCHIVE_TASKS_DIR,
        "archive_index": task_archive_module.ARCHIVE_INDEX_FILE,
        "task_state_lock": canonical_task_state_lock_path(STATUS_FILE),
        "activity_audit_lock": activity_audit_lock_path(LOG_FILE),
        "docs_site_ai_status": DOCS_SITE_DIR / "ai-status.json",
        "docs_site_current_work": DOCS_SITE_DIR / "current-work.md",
        "docs_site_dashboard_bundle": DOCS_SITE_DIR / "dashboard-bundle.json",
        "docs_site_orchestrator_state": DOCS_SITE_DIR / "orchestrator-state.json",
        "docs_site_approval_queue": DOCS_SITE_DIR / "approval-queue.json",
        "docs_site_ai_activity_log": DOCS_SITE_DIR / "ai-activity-log.jsonl",
    }.items():
        if not _path_parent_under_root(Path(path), root):
            raise RuntimeError(
                f"PANTHEON_STATUS_ROOT path binding for {label} escapes root: {path}"
            )
        symlink_comp = first_symlink_component(Path(path))
        if symlink_comp is not None:
            raise RuntimeError(
                f"PANTHEON_STATUS_ROOT path binding for {label} cannot be a symlink: {path} (contains symlink component: {symlink_comp})"
            )
        if _existing_path_is_symlink(Path(path)):
            raise RuntimeError(
                f"PANTHEON_STATUS_ROOT path binding for {label} cannot be a symlink: {path}"
            )

    for path, label in (
        (root / "ai-task-archive", "task archive"),
        (root / "archive" / "logs", "activity rotation archive"),
        (root / ".orchestrator" / "logs" / "activity-log-archive", "legacy activity archive"),
        (root / ".orchestrator" / "logs" / "activity-rotation", "activity rotation"),
        (root / ".orchestrator" / "worker-runtime", "worker runtime"),
    ):
        symlink_comp = first_symlink_component(path)
        if symlink_comp is not None:
            raise RuntimeError(f"PANTHEON_STATUS_ROOT {label} component cannot be a symlink: {symlink_comp}")
        _validate_directory_no_symlinks_recursive(path, label)

    assert_task_archive_root_binding()

KNOWN_AGENTS = {
    "PiAstra": {
        "capability_lane": ["integration", "status-system", "schema", "acceptance"],
        "default_branch": "feat/pi-astra-collab-system",
    },
    "Claude": {
        "capability_lane": ["execution", "control-plane", "governance-review"],
        "default_branch": "feat/claude-execution-control",
    },
    "Claude2": {
        "capability_lane": ["execution", "control-plane", "governance-review"],
        "default_branch": "feat/claude2-execution-control",
    },
    "Antigravity": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity-research-runtime",
    },
    "Antigravity2": {
        "capability_lane": ["gcp", "ci-cd", "runtime-packaging", "worker-ops"],
        "default_branch": "feat/antigravity2-research-runtime",
    },
    "Codex": {
        "capability_lane": ["integration", "status-system", "schema", "acceptance"],
        "default_branch": "feat/codex-collab-system",
    },
    "Codex2": {
        "capability_lane": ["integration", "status-system", "schema", "acceptance"],
        "default_branch": "feat/codex-collab-system",
    },
    "Copilot": {
        "capability_lane": ["research-ingest", "external-search", "spec-review", "critique"],
        "default_branch": "feat/copilot-research-critique",
    },
    "Human/Ops": {
        "capability_lane": ["human-gate", "operations", "signoff"],
        "default_branch": "human/ops",
    },
}

AGENT_ALIASES = {
    "claude2": "Claude2",
    "claude 2": "Claude2",
    # Gemini/Gemini2 were retired as standalone worker identities in
    # OPS-RETIRE-GHOST-AGENT-IDENTITIES.  Canonical task history can still
    # contain those display names (and older materializers can replay them),
    # so normalize them to the current Antigravity lanes without restoring
    # retired capacity or adding them to KNOWN_AGENTS.
    "gemini": "Antigravity",
    "gemini2": "Antigravity2",
    "gemini 2": "Antigravity2",
    "antigravity": "Antigravity",
    "antigravity2": "Antigravity2",
    "agy": "Antigravity",
    "agy2": "Antigravity2",
    "codex2": "Codex2",
    "codex (2)": "Codex2",
    "codex3": "Codex",
    "codex (3)": "Codex",
    "grok": "Copilot",
    "copilot": "Copilot",
    "copilot host": "Copilot",
    "copilot_host": "Copilot",
    "human": "Human/Ops",
    "human ops": "Human/Ops",
    "human/ops": "Human/Ops",
    "human-ops": "Human/Ops",
    "ops": "Human/Ops",
}

EXTERNAL_TASK_PREFIXES = {"OC", "RS", "LP", "OSS", "SPIKE"}
EXTERNAL_TASK_ID_TOKENS = {
    "DATASOURCE",
    "OPENCLAW",
    "OSS",
    "SEARCH",
    "SOURCE",
}
EXTERNAL_TASK_TEXT_KEYWORDS = {
    "external",
    "external source",
    "external search",
    "openclaw",
    "oss",
    "searchgateway",
    "source/search",
    "source-ingest",
    "source_ingestion",
}
EXTERNAL_TASK_ARTIFACT_PREFIXES = (
    "integrations/",
    "services/openclaw",
    "services/search",
    "services/source_ingestion",
)
TASK_TERMINAL_SUPERSEDED = "superseded"
DEFAULT_DELIVERY_GATES = {
    "require_commit_hash": True,
    "require_git_clean": False,
    "record_remote_status": True,
    "require_merged_pr": True,
}
DEFAULT_COMMIT_CONVENTIONS = {
    "subject_must_include_task_id": True,
    "required_body_fields": ["LLM-Agent", "Task-ID", "Reviewer"],
}
FIRST_PROMPT_PRIORITY = [
    "AI_COLLABORATION_GUIDE.md",
    "ai-status.json",
    "TARGET_ARCHITECTURE.md",
    "CANONICAL_DOCUMENT_MAP.md",
    "ROADMAP.md",
    "DEVELOPMENT_WORKBREAKDOWN.md",
    "WORKBENCH_DELIVERY_BACKLOG.md",
    "DELIVERY_CLOSURE_AND_LOOP_STATES.md",
    "EXECUTION_PROOF_AND_MATURITY_LEVELS.md",
]
OPTIONAL_CURRENT_WORK_REFERENCES = (
    ("CANONICAL_DOCUMENT_MAP.md", "Canonical map"),
    ("DOCUMENT_AUTHORITY_AND_RECORD_BOUNDARY.md", "Document boundary"),
    ("DEVELOPMENT_WORKBREAKDOWN.md", "Full backlog"),
    ("WORKBENCH_DELIVERY_BACKLOG.md", "Workbench backlog"),
    ("DELIVERY_CLOSURE_AND_LOOP_STATES.md", "Loop closure"),
    ("EXECUTION_PROOF_AND_MATURITY_LEVELS.md", "Execution proof"),
)
DISPLAY_TIMEZONE = ZoneInfo("Asia/Taipei")
DISPLAY_TIMEZONE_LABEL = "台灣時間 (UTC+8)"
ISO_TIMESTAMP_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b")
def default_canonical_document_layers() -> dict[str, list[str]]:
    return {
        "L0 Collaboration & State": [
            "AI_COLLABORATION_GUIDE.md",
            "ai-status.json",
            "ai-activity-log.jsonl",
        ],
        "L0.5 Derived Narrative": [
            "current-work.md",
        ],
        "L1 Platform Architecture & Policy": [
            "TARGET_ARCHITECTURE.md",
            "OPENCLAW_RUNTIME_CONTRACT.md",
            "PERSONA_RUNTIME_MODEL.md",
            "BINDING_AND_DEPLOYMENT_SEMANTICS.md",
            "PAPER_CANARY_LIVE_POLICY.md",
            "ROLLBACK_AND_POSITION_SEMANTICS.md",
            "LINEAGE_AND_TELEMETRY_STORAGE_DECISIONS.md",
            "EVOLUTION_REVIEW_AND_THRESHOLDS.md",
            "CROSS_SERVICE_CONSISTENCY_AND_SAGA_POLICY.md",
            "KILL_SWITCH_AND_SAFE_MODE_EXECUTION_POLICY.md",
            "MULTI_PERSONA_AGGREGATION_AND_CONFLICT_RESOLUTION.md",
            "TELEMETRY_INGEST_AND_STORAGE_ARCHITECTURE.md",
            "DATABASE_OWNERSHIP_AND_SHARED_CLUSTER_POLICY.md",
            "EVENT_ORDERING_AND_DELIVERY_GUARANTEES.md",
            "EVOLUTION_COOLDOWN_AND_CONVERGENCE_POLICY.md",
            "BFF_HA_AND_CONTROL_PLANE_RESILIENCE.md",
            "LOOP_TRIGGER_AND_CONCURRENCY_POLICY.md",
        ],
        "L2 Planning & Execution": [
            "CANONICAL_DOCUMENT_MAP.md",
            "DOCUMENT_AUTHORITY_AND_RECORD_BOUNDARY.md",
            "ROADMAP.md",
            "DEVELOPMENT_WORKBREAKDOWN.md",
            "WORKBENCH_DELIVERY_BACKLOG.md",
            "DELIVERY_CLOSURE_AND_LOOP_STATES.md",
            "EXECUTION_PROOF_AND_MATURITY_LEVELS.md",
            "OSS_INTEGRATION_CHECKLIST.md",
        ],
        "L3 Supporting Design & Migration": [
            "CANONICAL_CONTRACT_MIGRATION_DECISION.md",
            "WORK_REBASELINE.md",
            "Pantheon_總索引版系統分析文件.md",
            "Pantheon_資料表_Schema_設計版.md",
            "Pantheon_API_Service_Contract_設計版.md",
        ],
    }


def flatten_canonical_document_layers(layers: dict[str, list[str]]) -> list[str]:
    flattened: list[str] = []
    for documents in layers.values():
        for document in documents:
            if document not in flattened:
                flattened.append(document)
    return flattened


def sync_canonical_document_metadata(state: dict[str, Any]) -> None:
    default_layers = default_canonical_document_layers()
    layers = state.get("canonical_document_layers")
    merge_default_layers = str(state.get("project") or "").strip() in {"", "pantheon"}
    if not isinstance(layers, dict) or not layers:
        layers = default_layers
    else:
        normalized_layers: dict[str, list[str]] = {}
        for key, value in layers.items():
            if isinstance(value, list):
                normalized_layers[str(key)] = [str(item) for item in value]
        if not normalized_layers:
            normalized_layers = default_layers
        elif merge_default_layers:
            for key, default_documents in default_layers.items():
                existing_documents = normalized_layers.get(key, [])
                merged_documents = list(existing_documents)
                for document in default_documents:
                    if document not in merged_documents:
                        merged_documents.append(document)
                normalized_layers[key] = merged_documents
        layers = normalized_layers
    current_work = "current-work.md"
    derived_layer = "L0.5 Derived Narrative"
    removed_current_work = False
    for key, documents in layers.items():
        if key == derived_layer:
            continue
        filtered = [document for document in documents if document != current_work]
        if len(filtered) != len(documents):
            removed_current_work = True
            layers[key] = filtered
    derived_documents = [str(item) for item in layers.get(derived_layer, []) if str(item).strip()]
    if current_work in derived_documents:
        derived_documents = [document for document in derived_documents if document != current_work]
    derived_payload = [current_work, *derived_documents] if (removed_current_work or derived_documents) else None
    if derived_payload is None and derived_layer in layers:
        derived_payload = [current_work]

    reordered_layers: dict[str, list[str]] = {}
    inserted = False
    for key, documents in layers.items():
        if key == derived_layer:
            continue
        reordered_layers[key] = documents
        if key == "L0 Collaboration & State" and derived_payload is not None:
            reordered_layers[derived_layer] = derived_payload
            inserted = True

    if derived_payload is not None and not inserted:
        reordered_layers[derived_layer] = derived_payload

    if not reordered_layers and derived_payload is not None:
        reordered_layers[derived_layer] = derived_payload

    layers = reordered_layers
    state["canonical_document_layers"] = layers
    state["canonical_files"] = flatten_canonical_document_layers(layers)


def canonical_file_set(state: dict[str, Any]) -> set[str]:
    sync_canonical_document_metadata(state)
    return {
        str(item)
        for item in state.get("canonical_files", [])
        if str(item).strip()
    }




def human_join(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def build_onboarding_prompt(state: dict[str, Any]) -> str:
    canonical_files = canonical_file_set(state)
    prompt_files = [item for item in FIRST_PROMPT_PRIORITY if item in canonical_files]
    if not prompt_files:
        prompt_files = FIRST_PROMPT_PRIORITY[:2]

    parts = [f"Read {human_join(prompt_files)} first."]
    if "current-work.md" in canonical_files:
        parts.append("Use current-work.md as a human summary only; do not treat it as the primary machine context.")
    if "ai-activity-log.jsonl" in canonical_files:
        parts.append("Use ai-activity-log.jsonl only when you need targeted recent history.")
    parts.append("Treat generated views as derived from machine-readable state.")
    parts.append("Follow the canonical lifecycle todo -> in_progress -> review -> review_approved -> done.")
    parts.append("Use scripts/ai-status.sh for every state change.")
    return " ".join(parts)








def canonical_agent_name(name: str | None) -> str:
    # .orchestrator/supervisor.py has a separate, newer canonical_agent_name
    # (config, value) that resolves against the live config.json agent
    # registry instead of KNOWN_AGENTS/AGENT_ALIASES below. This function
    # predates that (present since the initial commit) and is missing
    # worker-slot ids (e.g. codex1_1) the supervisor.py version resolves.
    # Investigated 2026-08-17: no evidence in ai-status.json/activity-log/
    # task-archive of this ever causing a real mismatch (owner/reviewer
    # values observed in practice are always pre-normalized display names),
    # so left as a known, low-risk divergence rather than unified across
    # ~60 call sites here with no existing test coverage.
    if name is None:
        return ""
    trimmed = str(name).strip()
    if not trimmed:
        return ""
    canonical_by_lower = {agent.lower(): agent for agent in KNOWN_AGENTS}
    lowered = trimmed.lower()
    if lowered in canonical_by_lower:
        return canonical_by_lower[lowered]
    alias_target = AGENT_ALIASES.get(lowered)
    if alias_target:
        return alias_target
    return trimmed



def current_actor(default: str = "Codex") -> str:
    if local_human_ops_requested():
        return "Human/Ops"
    return canonical_agent_name(os.environ.get("AI_NAME", default))


def default_state() -> dict[str, Any]:
    timestamp = iso_now()
    canonical_layers = default_canonical_document_layers()
    return {
        "project": "pantheon",
        "sprint": "2026-04-09-canonical-adoption-platform-plan",
        "objective": (
            "Adopt the layered canonical document system, align architecture and planning truth, and publish the "
            "full Pantheon platform backlog without overwriting historical collaboration records."
        ),
        "updated_at": timestamp,
        "canonical_document_layers": canonical_layers,
        "canonical_files": flatten_canonical_document_layers(canonical_layers),
        "agents": [
            {
                "name": name,
                "capability_lane": meta["capability_lane"],
                "status": "idle",
                "current_task_ids": [],
                "branch": meta["default_branch"],
                "next": "",
                "last_update": None,
            }
            for name, meta in KNOWN_AGENTS.items()
        ],
        "tasks": [
            {
                "id": "P1-001",
                "title": "Define SignalStoreClient contract",
                "phase": "Phase 1",
                "owner": "Codex",
                "reviewer": "Claude2",
                "status": "todo",
                "depends_on": [],
                "artifacts": ["services/signal-store/client.py"],
                "acceptance": [
                    "interface documented",
                    "example payload added",
                    "consumer assumptions listed",
                ],
                "next": "Lock interface for downstream work",
                "last_update": None,
            },
            {
                "id": "P2-001",
                "title": "Define signal JSON schema",
                "phase": "Phase 2",
                "owner": "Claude2",
                "reviewer": "Claude",
                "status": "todo",
                "depends_on": ["P1-001"],
                "artifacts": ["services/research/schema.json"],
                "acceptance": [
                    "payload keys documented",
                    "worker contract references same schema",
                ],
                "next": "Publish worker payload contract",
                "last_update": None,
            },
            {
                "id": "P3-001",
                "title": "Wire LEAN runtime signal consumer",
                "phase": "Phase 3",
                "owner": "Claude",
                "reviewer": "Claude2",
                "status": "todo",
                "depends_on": ["P1-001", "P2-001"],
                "artifacts": ["services/execution/lean-runtime/"],
                "acceptance": [
                    "runtime can consume signal payload",
                    "broker config edge documented",
                ],
                "next": "Connect signal intake to execution plane",
                "last_update": None,
            },
            {
                "id": "P4-001",
                "title": "Draft control-plane routing contract",
                "phase": "Phase 4",
                "owner": "Claude",
                "reviewer": "Codex",
                "status": "todo",
                "depends_on": ["P2-001"],
                "artifacts": ["services/control-plane/router/"],
                "acceptance": [
                    "router contract documented",
                    "monitoring handoff documented",
                ],
                "next": "Define router and monitoring handoff",
                "last_update": None,
            },
        ],
        "handoffs": [],
        "blockers": [],
        # Terminal dependency truth remains in the authoritative TaskStore
        # after the richer, human-facing archive snapshot has been written.
        # The archive is deliberately not consulted by scheduling.
        TERMINAL_FACTS_KEY: {},
        # A receipt is created only after the rich archive snapshot and index
        # have both been read back from this canonical root.
        ARCHIVE_RECEIPTS_KEY: {},
    }


def _validate_task_state_projection_binding(store_mode: str) -> None:
    """Reject a journal transaction whose projection was rebound in-process.

    Background workers inherit the live task-state journal environment so that
    governed status commands can reach the canonical coordination root. Unit
    tests and helper processes sometimes override ``STATUS_FILE`` directly.
    Without this binding check, such a helper can append fixture state to the
    inherited live journal even though its intended projection is temporary.
    """

    expected = (STATUS_ROOT / "ai-status.json").expanduser().absolute()
    actual = STATUS_FILE.expanduser().absolute()
    if actual != expected:
        raise RuntimeError(
            f"{store_mode} task-state projection binding mismatch: "
            f"STATUS_FILE {actual} != STATUS_ROOT projection {expected}"
        )
    # Unit-level callers may bind temporary module globals without a process
    # status root. Real commands always require PANTHEON_STATUS_ROOT before
    # they enter this path, and therefore must carry the issued identity.
    if store_mode == "authoritative" and (
        str(os.environ.get(STATUS_ROOT_ENV) or "").strip()
        or str(os.environ.get(CANONICAL_TASK_STATE_IDENTITY_ENV) or "").strip()
    ):
        canonical_task_state_identity_from_environment(
            status_root=STATUS_ROOT,
            event_log=_task_state_event_path(store_mode),
        )


def load_state() -> dict[str, Any]:
    store_mode = str(os.environ.get(TASK_STATE_STORE_MODE_ENV) or "").strip().lower()
    if store_mode and store_mode != "authoritative":
        raise SystemExit(
            f"{TASK_STATE_STORE_MODE_ENV} must be authoritative when configured"
        )
    if store_mode == "authoritative":
        _validate_task_state_projection_binding(store_mode)
        event_path = _task_state_event_path(store_mode)
        # One compact V2 head read plus a crash tail only.  The frozen archive
        # and prior transition prefix are deliberately outside this hot path.
        transaction = getattr(_TASK_STATE_TRANSACTION_LOCAL, "transaction", None)
        snapshot = (
            transaction.load_snapshot()
            if transaction is not None
            else load_snapshot(event_path)
        )
        if not snapshot["event_count"]:
            raise SystemExit(
                "Authoritative task-state journal is empty; refusing ai-status.json fallback."
            )
        state = snapshot["state"]
        if not isinstance(state, dict) or not state:
            raise SystemExit("Authoritative task-state projection is not a non-empty object.")
        sync_canonical_document_metadata(state)
        normalize_state_agents(state)
        normalize_terminal_facts(state)
        normalize_archive_receipts(state)
        return state
    try:
        payload = read_regular_file_bytes(
            STATUS_FILE,
            source="canonical status state",
        )
    except FileNotFoundError:
        return default_state()
    if not payload.strip():
        raise SystemExit(f"Refusing to initialize from empty status file: {STATUS_FILE}")
    state = json.loads(payload.decode("utf-8", errors="strict"))
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    normalize_terminal_facts(state)
    normalize_archive_receipts(state)
    return state


@contextmanager
def canonical_task_state_lock(*, shared: bool = False, nonblocking: bool = False):
    with canonical_task_state_lock_file(
        STATUS_FILE,
        shared=shared,
        nonblocking=nonblocking,
    ):
        yield


@contextmanager
def authoritative_task_state_transaction():
    """Reuse one validated journal snapshot across a governed mutation."""

    store_mode = str(os.environ.get(TASK_STATE_STORE_MODE_ENV) or "").strip().lower()
    if store_mode and store_mode != "authoritative":
        raise RuntimeError(
            f"{TASK_STATE_STORE_MODE_ENV} must be authoritative when configured"
        )
    if store_mode != "authoritative":
        yield
        return
    _validate_task_state_projection_binding(store_mode)
    event_path = _task_state_event_path(store_mode)
    if getattr(_TASK_STATE_TRANSACTION_LOCAL, "transaction", None) is not None:
        raise RuntimeError("nested authoritative task-state transaction")
    with snapshot_transaction(event_path) as transaction:
        _TASK_STATE_TRANSACTION_LOCAL.transaction = transaction
        try:
            yield
        finally:
            del _TASK_STATE_TRANSACTION_LOCAL.transaction


def load_logs() -> list[dict[str, Any]]:
    payload = read_activity_log_tail_bytes(LOG_FILE, max_lines=None)
    if payload is None:
        return []
    logs: list[dict[str, Any]] = []
    for line_no, line in enumerate(
        payload.decode("utf-8", errors="strict").splitlines(),
        start=1,
    ):
        line = line.strip()
        if not line:
            continue
        try:
            entry = strict_activity_json_loads(line)
        except DuplicateActivityJSONKeyError as exc:
            raise RuntimeError(
                f"ai-activity-log.jsonl line {line_no} contains {exc}"
            ) from exc
        except json.JSONDecodeError as exc:
            print(
                f"Warning: skipping malformed ai-activity-log.jsonl line {line_no}: {exc}",
                file=sys.stderr,
            )
            continue
        if not isinstance(entry, dict):
            raise RuntimeError(
                f"ai-activity-log.jsonl line {line_no} is not an object row"
            )
        logs.append(entry)
    return logs




def load_config() -> dict[str, Any]:
    payload = load_json_file(CONFIG_FILE, {})
    if not isinstance(payload, dict):
        return {}
    paths = payload.setdefault("paths", {})
    if isinstance(paths, dict):
        state_file = ORCHESTRATOR_STATE_FILE
        try:
            state_file.relative_to(STATUS_ROOT)
        except ValueError:
            state_file = resolve_orchestrator_state_file(STATUS_ROOT)
        approval_queue = APPROVAL_QUEUE_FILE
        try:
            approval_queue.relative_to(STATUS_ROOT)
        except ValueError:
            approval_queue = resolve_approval_queue_file(STATUS_ROOT)
        paths.update(
            {
                "status_file": str(STATUS_FILE),
                "activity_log": str(LOG_FILE),
                "current_work": str(CURRENT_WORK_FILE),
                "dashboard": str(DOCS_SITE_DIR / "index.html"),
                "state_file": str(state_file),
                "approval_queue": str(approval_queue),
                "provider_capabilities": str(STATUS_ROOT / ".orchestrator" / "provider_capabilities.json"),
            }
        )
    return payload








def save_state(state: dict[str, Any]) -> None:
    store_mode = str(os.environ.get(TASK_STATE_STORE_MODE_ENV) or "").strip().lower()
    if store_mode and store_mode != "authoritative":
        raise RuntimeError(
            f"{TASK_STATE_STORE_MODE_ENV} must be authoritative when configured"
        )
    if store_mode == "authoritative":
        _validate_task_state_projection_binding(store_mode)
        event_path = _task_state_event_path(store_mode)
        source = (
            str(os.environ.get("ORCH_RUN_ID") or "").strip()
            or str(os.environ.get("AI_NAME") or "").strip()
            or "ai-status"
        )
        transaction = getattr(_TASK_STATE_TRANSACTION_LOCAL, "transaction", None)
        if transaction is not None:
            transaction.append_state_commit(state, source=source)
        else:
            append_state_commit(event_path, state, source=source)
    serialized = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=STATUS_FILE.parent, delete=False) as handle:
        handle.write(serialized)
        handle.flush()
        os.fsync(handle.fileno())
        temp_path = Path(handle.name)
    os.replace(temp_path, STATUS_FILE)
    _fsync_directory(STATUS_FILE.parent)
    if STATUS_FILE.read_text(encoding="utf-8") != serialized:
        raise RuntimeError("canonical task-state readback mismatch")


def _task_state_event_path(mode: str) -> Path:
    raw_path = str(os.environ.get(TASK_STATE_EVENT_LOG_ENV) or "").strip()
    if not raw_path:
        raise SystemExit(f"{TASK_STATE_EVENT_LOG_ENV} is required in {mode} mode")
    event_path = Path(os.path.expanduser(raw_path))
    if not event_path.is_absolute():
        raise SystemExit(f"{TASK_STATE_EVENT_LOG_ENV} must be an absolute path")
    return event_path


def _fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_sprint_started_at(state: dict[str, Any]) -> None:
    current_sprint = str(state.get("sprint") or "").strip()
    if not current_sprint:
        return
    on_disk: dict[str, Any] = {}
    if STATUS_FILE.exists():
        try:
            on_disk = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            on_disk = {}
    on_disk_sprint = str(on_disk.get("sprint") or "").strip()
    on_disk_started_at = on_disk.get("sprint_started_at")
    if on_disk_sprint == current_sprint and on_disk_started_at:
        state["sprint_started_at"] = on_disk_started_at
        return
    state["sprint_started_at"] = iso_now()




def task_resolver(state: dict[str, Any]) -> TaskResolver:
    normalize_terminal_facts(state)
    return TaskResolver(
        state.get("tasks", []),
        terminal_facts=state.get(TERMINAL_FACTS_KEY),
        allow_archive_lookup=False,
    )



def task_archive_recent_limit() -> int:
    return DEFAULT_ARCHIVE_RECENT_LIMIT


def assert_task_archive_root_binding() -> None:
    expected_status = STATUS_FILE.expanduser().resolve()
    expected_archive = expected_status.parent / "ai-task-archive"
    bindings = {
        "STATUS_FILE": task_archive_module.STATUS_FILE.expanduser().resolve(),
        "ARCHIVE_DIR": task_archive_module.ARCHIVE_DIR.expanduser().resolve(),
        "ARCHIVE_TASKS_DIR": task_archive_module.ARCHIVE_TASKS_DIR.expanduser().resolve(),
        "ARCHIVE_INDEX_FILE": task_archive_module.ARCHIVE_INDEX_FILE.expanduser().resolve(),
    }
    expected = {
        "STATUS_FILE": expected_status,
        "ARCHIVE_DIR": expected_archive,
        "ARCHIVE_TASKS_DIR": expected_archive / "tasks",
        "ARCHIVE_INDEX_FILE": expected_archive / "index.json",
    }
    if bindings != expected:
        raise RuntimeError(
            "task archive/status root binding mismatch; refusing split task-state locks"
        )


def _status_archive_terminal_outcome(task: Any) -> str:
    """Return the exact archive outcome, with one legacy compatibility case."""

    if not isinstance(task, dict) or task.get("status") != "done":
        return ""
    if "terminal_outcome" not in task:
        return "completed"
    outcome = task.get("terminal_outcome")
    if outcome in {"completed", "superseded"}:
        return str(outcome)
    return ""


def _terminal_fact_for_task(
    task: Mapping[str, Any],
    *,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Create the small immutable dependency fact retained after archival."""

    task_id = str(task.get("id") or "").strip()
    outcome = _status_archive_terminal_outcome(dict(task))
    try:
        generation = int(task.get("generation", 1))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"terminal task has invalid generation: {task_id}") from exc
    if not task_id or not outcome or generation < 1:
        raise RuntimeError(f"terminal task cannot produce a dependency fact: {task_id}")
    fact = {
        "status": "done",
        "terminal_outcome": outcome,
        "generation": generation,
        "recorded_at": str(recorded_at or iso_now()),
    }
    tracks = task_archive_module.compact_completion_tracks(
        task.get("completion_tracks")
    )
    if tracks:
        fact["completion_tracks"] = tracks
    return fact


def normalize_terminal_facts(state: dict[str, Any]) -> None:
    """Validate the TaskStore's compact terminal-dependency index.

    This is authoritative state, not an archive index: an invalid fact must
    stop a scheduler rather than fall through to an archive lookup.
    """

    raw_facts = state.get(TERMINAL_FACTS_KEY)
    if raw_facts in (None, {}):
        state[TERMINAL_FACTS_KEY] = {}
        return
    if not isinstance(raw_facts, dict):
        raise RuntimeError("terminal_facts must be an object")
    normalized: dict[str, dict[str, Any]] = {}
    for raw_task_id, raw_fact in raw_facts.items():
        task_id = str(raw_task_id or "").strip()
        if not task_id or not isinstance(raw_fact, Mapping):
            raise RuntimeError("terminal_facts contains an invalid entry")
        try:
            generation = int(raw_fact.get("generation"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"terminal fact has invalid generation: {task_id}") from exc
        outcome = str(raw_fact.get("terminal_outcome") or "").strip().lower()
        recorded_at = str(raw_fact.get("recorded_at") or "").strip()
        if (
            raw_fact.get("status") != "done"
            or outcome not in {"completed", "superseded"}
            or generation < 1
            or not recorded_at
        ):
            raise RuntimeError(f"terminal fact has invalid lifecycle data: {task_id}")
        fact = {
            "status": "done",
            "terminal_outcome": outcome,
            "generation": generation,
            "recorded_at": recorded_at,
        }
        tracks = task_archive_module.compact_completion_tracks(
            raw_fact.get("completion_tracks")
        )
        if tracks:
            fact["completion_tracks"] = tracks
        normalized[task_id] = fact
    state[TERMINAL_FACTS_KEY] = normalized


def record_terminal_fact(
    state: dict[str, Any],
    task: Mapping[str, Any],
    *,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Atomically retain a terminal fact; conflicting terminal history fails."""

    normalize_terminal_facts(state)
    task_id = str(task.get("id") or "").strip()
    _guard_collision_fact_admission(state, task_id)
    candidate = _terminal_fact_for_task(task, recorded_at=recorded_at)
    facts = state[TERMINAL_FACTS_KEY]
    existing = facts.get(task_id)
    if existing is not None:
        existing_identity = {
            "status": existing.get("status"),
            "terminal_outcome": existing.get("terminal_outcome"),
            "generation": existing.get("generation"),
            "completion_tracks": existing.get("completion_tracks") or {},
        }
        candidate_identity = {
            "status": candidate.get("status"),
            "terminal_outcome": candidate.get("terminal_outcome"),
            "generation": candidate.get("generation"),
            "completion_tracks": candidate.get("completion_tracks") or {},
        }
        if existing_identity != candidate_identity:
            raise RuntimeError(f"terminal fact conflicts with existing TaskStore fact: {task_id}")
        return deepcopy(existing)
    facts[task_id] = candidate
    return deepcopy(candidate)


def has_terminal_fact(state: Mapping[str, Any], task_id: str) -> bool:
    facts = state.get(TERMINAL_FACTS_KEY)
    return isinstance(facts, Mapping) and str(task_id or "").strip() in facts


def normalize_archive_receipts(state: dict[str, Any]) -> None:
    """Validate archive write receipts retained with terminal facts.

    Receipts are part of the canonical task projection, not a second archive
    index.  They prove which root was read back before an outbox was cleared;
    an old terminal fact is valid without one and is explicitly reported as
    needing reconciliation.
    """

    raw = state.get(ARCHIVE_RECEIPTS_KEY)
    if raw in (None, {}):
        state[ARCHIVE_RECEIPTS_KEY] = {}
        return
    if not isinstance(raw, dict):
        raise RuntimeError("archive_receipts must be an object")
    facts = state.get(TERMINAL_FACTS_KEY)
    if not isinstance(facts, Mapping):
        raise RuntimeError("archive_receipts requires terminal_facts")
    normalized: dict[str, dict[str, str | int]] = {}
    required = {
        "schema_version",
        "archive_root",
        "snapshot_sha256",
        "index_sha256",
        "recorded_at",
    }
    for raw_task_id, raw_receipt in raw.items():
        task_id = str(raw_task_id or "").strip()
        if (
            not task_id
            or task_id not in facts
            or not isinstance(raw_receipt, Mapping)
            or set(raw_receipt) != required
            or raw_receipt.get("schema_version") != ARCHIVE_RECEIPT_SCHEMA_VERSION
        ):
            raise RuntimeError("archive_receipts contains an invalid entry")
        archive_root = str(raw_receipt.get("archive_root") or "").strip()
        snapshot_sha256 = str(raw_receipt.get("snapshot_sha256") or "").strip()
        index_sha256 = str(raw_receipt.get("index_sha256") or "").strip()
        recorded_at = str(raw_receipt.get("recorded_at") or "").strip()
        if (
            not archive_root
            or not recorded_at
            or not re.fullmatch(r"[0-9a-f]{64}", snapshot_sha256)
            or not re.fullmatch(r"[0-9a-f]{64}", index_sha256)
        ):
            raise RuntimeError("archive_receipt fields are invalid")
        normalized[task_id] = {
            "schema_version": ARCHIVE_RECEIPT_SCHEMA_VERSION,
            "archive_root": archive_root,
            "snapshot_sha256": snapshot_sha256,
            "index_sha256": index_sha256,
            "recorded_at": recorded_at,
        }
    state[ARCHIVE_RECEIPTS_KEY] = normalized


def _archive_root_identity() -> str:
    assert_task_archive_root_binding()
    return str(task_archive_module.ARCHIVE_DIR.expanduser().resolve())


def _archive_receipt_for_snapshot(
    *,
    archive_root: str,
    snapshot: Mapping[str, Any],
    index: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": ARCHIVE_RECEIPT_SCHEMA_VERSION,
        "archive_root": archive_root,
        "snapshot_sha256": _canonical_json_sha256(snapshot),
        "index_sha256": _canonical_json_sha256(index),
        "recorded_at": iso_now(),
    }




def archive_terminal_task_from_state(state: dict[str, Any], task: dict[str, Any], *, archived_at: str | None = None) -> dict[str, Any]:
    assert_task_archive_root_binding()
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        raise SystemExit("Cannot archive a task without an id")
    terminal_outcome = _status_archive_terminal_outcome(task)
    if not terminal_outcome:
        raise RuntimeError(
            f"terminal task has invalid archive outcome: {task_id}"
        )
    related_handoffs = [deepcopy(handoff) for handoff in state.get("handoffs", []) if handoff.get("task_id") == task_id]
    related_blockers = [deepcopy(blocker) for blocker in state.get("blockers", []) if blocker.get("task_id") == task_id]
    existing = load_archived_snapshot(task_id)
    task_clean = deepcopy(task)
    task_clean.pop("status_write_pending", None)
    task_clean.pop("status_write_pending_count", None)
    snapshot = {
        "version": 1,
        "task_id": task_id,
        "archived_at": archived_at
        or (
            str(existing.get("archived_at") or "").strip()
            if isinstance(existing, dict)
            else ""
        )
        or iso_now(),
        "terminal_status": "done",
        "terminal_outcome": terminal_outcome,
        "task": task_clean,
        "handoffs": related_handoffs,
        "blockers": related_blockers,
    }
    _validate_status_archive_snapshot(snapshot)
    if existing is not None:
        _validate_status_archive_snapshot(existing)
        if is_terminal_task(task):
            if _canonical_json_sha256(existing) != _canonical_json_sha256(snapshot):
                raise RuntimeError(
                    f"existing archive snapshot conflicts with terminal task: {task_id}"
                )
        snapshot = deepcopy(existing)

    # The archive is only a rich derived record.  Dependency resolution keeps
    # this compact fact in the TaskStore even after recovery removes the active
    # terminal row.
    record_terminal_fact(state, task, recorded_at=str(snapshot["archived_at"]))

    pending = state.get(STATUS_ARCHIVE_OUTBOX_KEY)
    snapshots: list[dict[str, Any]] = []
    if pending not in (None, {}, []):
        snapshots = list(
            task_archive_module.validate_status_archive_outbox(
                pending,
                expected_archive_root=_archive_root_identity(),
            )["snapshots"]
        )
    same_task = [
        item
        for item in snapshots
        if str(item.get("task_id") or "") == task_id
    ]
    if same_task and any(
        _canonical_json_sha256(item) != _canonical_json_sha256(snapshot)
        for item in same_task
    ):
        raise RuntimeError(f"archive outbox payload conflict: {task_id}")
    if not same_task:
        snapshots.append(snapshot)
    state[STATUS_ARCHIVE_OUTBOX_KEY] = task_archive_module.status_archive_outbox_payload(
        snapshots,
        archive_root=_archive_root_identity(),
    )
    # Retain the terminal row and its references until the archive and rebuilt
    # index are durable. Recovery removes them in the same final status write
    # that clears this outbox, so readers never observe a vanished task.
    return snapshot


def _canonical_json_sha256(value: Any) -> str:
    payload = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _activity_event(entry: dict[str, Any]) -> dict[str, Any]:
    event = deepcopy(entry)
    command_metadata = status_command_metadata()
    if command_metadata and "status_command" not in event:
        event["status_command"] = command_metadata
    if not str(event.get("event_id") or "").strip():
        event["event_id"] = "ai-status-event-" + _canonical_json_sha256(event)
    return event


@contextmanager
def buffer_activity_events():
    previous = getattr(_ACTIVITY_TRANSACTION_LOCAL, "events", None)
    events: list[dict[str, Any]] = []
    _ACTIVITY_TRANSACTION_LOCAL.events = events
    try:
        yield events
    finally:
        if previous is None:
            try:
                delattr(_ACTIVITY_TRANSACTION_LOCAL, "events")
            except AttributeError:
                pass
        else:
            _ACTIVITY_TRANSACTION_LOCAL.events = previous


def _append_log_unlocked(entry: dict[str, Any]) -> None:
    _append_logs_unlocked([entry])


def _append_logs_unlocked(entries: list[dict[str, Any]]) -> None:
    append_activity_log_entries_unlocked(
        LOG_FILE,
        entries,
        rotate_bytes=LOG_ROTATE_MAX_BYTES,
        keep_lines=LOG_ROTATE_KEEP_LINES,
    )


def append_log(entry: dict[str, Any]) -> None:
    event = _activity_event(entry)
    buffer = getattr(_ACTIVITY_TRANSACTION_LOCAL, "events", None)
    if isinstance(buffer, list):
        buffer.append(event)
        return
    with activity_audit_lock_file(LOG_FILE, shared=False, nonblocking=False):
        _append_log_unlocked(event)


def _activity_event_index_unlocked(event_ids: set[str]) -> dict[str, str]:
    try:
        prepare_activity_audit_unlocked(LOG_FILE)
        return validated_activity_event_digests_unlocked(LOG_FILE, event_ids)
    except ActivityAuditInvariantError:
        raise
    except RuntimeError as exc:
        raise activity_audit_invariant_error(
            exc,
            log_path=LOG_FILE,
            operation="status_outbox_recovery",
        ) from exc


# Clock-step slack when bounding which archives an outbox event could have
# been rotated into.
OUTBOX_ARCHIVE_MTIME_SLACK_SECONDS = 3600


def _outbox_event_index_unlocked(events: list[dict[str, Any]]) -> dict[str, str]:
    """Look up outbox events without revalidating the whole activity history.

    An outbox event exists before it can be appended, so only the active log
    and archives rotated after its ts can hold it. An event without a
    parseable ts falls back to the whole-history index.
    """

    event_ids = {str(event["event_id"]) for event in events}
    created = [_parse_utc_timestamp(event.get("ts")) for event in events]
    if any(value is None for value in created):
        return _activity_event_index_unlocked(event_ids)
    not_before = (
        min(value.timestamp() for value in created if value is not None)
        - OUTBOX_ARCHIVE_MTIME_SLACK_SECONDS
    )
    try:
        return recent_activity_event_digests_unlocked(
            LOG_FILE,
            event_ids,
            not_before=not_before,
        )
    except ActivityAuditInvariantError:
        raise
    except RuntimeError as exc:
        raise activity_audit_invariant_error(
            exc,
            log_path=LOG_FILE,
            operation="status_outbox_recovery",
        ) from exc


def _active_activity_event_digests_unlocked(
    event_ids: set[str],
) -> dict[str, str]:
    """Look for a just-appended outbox transaction in a bounded active tail."""

    payload = read_activity_log_tail_bytes(
        LOG_FILE,
        max_lines=max(64, len(event_ids) * 8),
    )
    result: dict[str, str] = {}
    for line_number, raw_line in enumerate((payload or b"").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            entry = strict_activity_json_loads(
                raw_line.decode("utf-8", errors="strict")
            )
        except (
            UnicodeError,
            json.JSONDecodeError,
            DuplicateActivityJSONKeyError,
        ) as exc:
            raise ActivityAuditInvariantError(
                "active activity tail is unreadable",
                invariant="activity_tail_json",
                evidence={
                    "log_path": str(LOG_FILE),
                    "tail_line_number": line_number,
                    "error_type": type(exc).__name__,
                },
            ) from exc
        if not isinstance(entry, dict):
            raise ActivityAuditInvariantError(
                "active activity tail row is not an object",
                invariant="activity_tail_json",
                evidence={
                    "log_path": str(LOG_FILE),
                    "tail_line_number": line_number,
                },
            )
        event_id = str(entry.get("event_id") or "")
        if event_id not in event_ids:
            continue
        digest = _canonical_json_sha256(entry)
        existing = result.get(event_id)
        if existing is not None and existing != digest:
            raise RuntimeError(f"activity outbox payload conflict: {event_id}")
        result[event_id] = digest
    return result


def _status_archive_snapshot_is_valid(snapshot: Any) -> bool:
    if not isinstance(snapshot, dict) or set(snapshot) != {
        "version",
        "task_id",
        "archived_at",
        "terminal_status",
        "terminal_outcome",
        "task",
        "handoffs",
        "blockers",
    }:
        return False
    task = snapshot.get("task")
    terminal_outcome = _status_archive_terminal_outcome(task)
    return bool(
        snapshot.get("version") == 1
        and snapshot.get("terminal_status") == "done"
        and str(snapshot.get("task_id") or "").strip()
        and str(snapshot.get("archived_at") or "").strip()
        and isinstance(task, dict)
        and task.get("id") == snapshot.get("task_id")
        and task.get("status") == "done"
        and terminal_outcome
        and snapshot.get("terminal_outcome") == terminal_outcome
        and isinstance(snapshot.get("handoffs"), list)
        and isinstance(snapshot.get("blockers"), list)
    )


def _validate_status_archive_snapshot(snapshot: Any) -> dict[str, Any]:
    if not _status_archive_snapshot_is_valid(snapshot):
        raise RuntimeError("status archive snapshot contract is invalid")
    return snapshot


def _status_archive_fault(point: str) -> None:
    if str(os.environ.get("LOOP_TEST_ARCHIVE_SIGKILL_AFTER") or "").strip() == point:
        os.kill(os.getpid(), 9)


def recover_status_archive_outbox(state: dict[str, Any]) -> bool:
    pending = state.get(STATUS_ARCHIVE_OUTBOX_KEY)
    if pending in (None, {}, []):
        return False
    assert_task_archive_root_binding()
    pending = task_archive_module.validate_status_archive_outbox(
        pending,
        expected_archive_root=_archive_root_identity(),
    )
    state[STATUS_ARCHIVE_OUTBOX_KEY] = pending
    for expected in pending["snapshots"]:
        # A receipt repair may intentionally queue an already-existing rich
        # snapshot (including a governed correction context). Do not rebuild a
        # second shape from its task row; verify the exact stored bytes first.
        actual = load_archived_snapshot(str(expected["task_id"]))
        if actual is None:
            actual = archive_task_snapshot(
                deepcopy(expected["task"]),
                handoffs=deepcopy(expected["handoffs"]),
                blockers=deepcopy(expected["blockers"]),
                archived_at=str(expected["archived_at"]),
                recent_limit=task_archive_recent_limit(),
            )
        actual_digest = _canonical_json_sha256(actual)
        if actual_digest != pending["snapshot_sha256s"][expected["task_id"]]:
            raise RuntimeError(
                f"status archive outbox readback mismatch: {expected['task_id']}"
            )
        raw_shas = pending.get("archive_file_sha256s") or {}
        expected_raw_sha = raw_shas.get(str(expected["task_id"])) or expected.get("archive_file_sha256")
        if expected_raw_sha:
            actual_bytes = load_archived_raw_bytes(str(expected["task_id"]))
            if actual_bytes is None or hashlib.sha256(actual_bytes).hexdigest() != expected_raw_sha:
                raise RuntimeError(
                    f"status archive outbox byte readback mismatch: {expected['task_id']}"
                )
    rebuilt_index = rebuild_archive_index(recent_limit=task_archive_recent_limit())
    readback_index = load_archive_index()
    if _canonical_json_sha256(readback_index) != _canonical_json_sha256(rebuilt_index):
        raise RuntimeError("status archive index readback mismatch")
    _status_archive_fault("rebuild")
    archived_ids = {str(item["task_id"]) for item in pending["snapshots"]}
    active_by_id = {
        str(task.get("id") or ""): task
        for task in state.get("tasks", [])
        if isinstance(task, dict)
    }
    for expected in pending["snapshots"]:
        task_id = str(expected["task_id"])
        active = active_by_id.get(task_id)
        if active is not None:
            active_clean = deepcopy(active)
            active_clean.pop("status_write_pending", None)
            active_clean.pop("status_write_pending_count", None)
            expected_clean = deepcopy(expected["task"])
            expected_clean.pop("status_write_pending", None)
            expected_clean.pop("status_write_pending_count", None)
            if _canonical_json_sha256(active_clean) != _canonical_json_sha256(expected_clean):
                raise RuntimeError(
                    f"active terminal task changed during archive recovery: {task_id}"
                )
        record_terminal_fact(
            state,
            expected["task"],
            recorded_at=str(expected["archived_at"]),
        )
    normalize_archive_receipts(state)
    archive_root = str(pending["archive_root"])
    receipts = state[ARCHIVE_RECEIPTS_KEY]
    for expected in pending["snapshots"]:
        task_id = str(expected["task_id"])
        receipts[task_id] = _archive_receipt_for_snapshot(
            archive_root=archive_root,
            snapshot=expected,
            index=readback_index,
        )
    state["tasks"] = [
        task
        for task in state.get("tasks", [])
        if str(task.get("id") or "") not in archived_ids
    ]
    state["handoffs"] = [
        handoff
        for handoff in state.get("handoffs", [])
        if str(handoff.get("task_id") or "") not in archived_ids
    ]
    state["blockers"] = [
        blocker
        for blocker in state.get("blockers", [])
        if str(blocker.get("task_id") or "") not in archived_ids
    ]
    state[STATUS_ARCHIVE_OUTBOX_KEY] = None
    _update_pending_outbox_indicators(state)
    save_state(state)
    return True


def is_status_outbox_visibility_enabled() -> bool:
    val = os.environ.get(STATUS_OUTBOX_VISIBILITY_ENABLED_ENV)
    if val is not None:
        return val.strip().lower() in ("1", "true", "yes", "on")
    return False


def _pending_outbox_write_counts(state: dict[str, Any]) -> dict[str, int]:
    """Count queued writes per task id across both outbox planes.

    Only writes that name a task are counted. A board-wide event (a wave
    open/close, for example) must never make an untouched task look stale.
    """

    pending_activity = state.get(STATUS_ACTIVITY_OUTBOX_KEY)
    pending_events = (
        pending_activity.get("events")
        if isinstance(pending_activity, dict)
        else None
    )
    if not isinstance(pending_events, list):
        pending_events = []

    pending_archive = state.get(STATUS_ARCHIVE_OUTBOX_KEY)
    archive_snapshots = (
        pending_archive.get("snapshots") if isinstance(pending_archive, dict) else None
    )
    if not isinstance(archive_snapshots, list):
        archive_snapshots = []

    counts: dict[str, int] = {}
    for queued in (*pending_events, *archive_snapshots):
        if not isinstance(queued, dict):
            continue
        task_id = queued.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            continue
        counts[task_id] = counts.get(task_id, 0) + 1
    return counts


def _update_pending_outbox_indicators(state: dict[str, Any]) -> None:
    """Stamp per-task markers for status writes queued behind an integrity block.

    The outbox already makes the write itself durable. Without these markers the
    task row stays byte-identical to its pre-attempt state, so a stale board row
    is indistinguishable from a task nobody touched. Flag off restores exactly
    the incumbent shape by removing the markers.
    """

    counts = (
        _pending_outbox_write_counts(state)
        if is_status_outbox_visibility_enabled()
        else {}
    )
    for task in state.get("tasks", []):
        if not isinstance(task, dict):
            continue
        pending = counts.get(str(task.get("id") or ""), 0)
        if pending > 0:
            task["status_write_pending"] = True
            task["status_write_pending_count"] = pending
        else:
            task.pop("status_write_pending", None)
            task.pop("status_write_pending_count", None)


def _validate_status_activity_outbox(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "transaction_id",
        "events",
    }:
        raise RuntimeError("status activity outbox schema is not exact")
    events = value.get("events")
    if (
        value.get("schema_version") != STATUS_ACTIVITY_OUTBOX_SCHEMA_VERSION
        or not isinstance(events, list)
        or not events
        or any(
            not isinstance(event, dict)
            or not isinstance(event.get("event_id"), str)
            or not event["event_id"]
            or event["event_id"] != event["event_id"].strip()
            for event in events
        )
        or len({str(event["event_id"]) for event in events}) != len(events)
    ):
        raise RuntimeError("status activity outbox contract is invalid")
    expected_id = "ai-status-tx-" + _canonical_json_sha256(events)
    if value.get("transaction_id") != expected_id:
        raise RuntimeError("status activity outbox digest mismatch")
    return value


def recover_status_activity_outbox(
    state: dict[str, Any],
    *,
    known_unappended: bool = False,
) -> bool:
    pending = state.get(STATUS_ACTIVITY_OUTBOX_KEY)
    if pending in (None, {}, []):
        return False
    pending = _validate_status_activity_outbox(pending)
    pending_event_ids = {str(event["event_id"]) for event in pending["events"]}
    with activity_audit_lock_file(LOG_FILE, shared=False, nonblocking=False):
        existing = (
            {}
            if known_unappended
            else _outbox_event_index_unlocked(pending["events"])
        )
        missing: list[dict[str, Any]] = []
        for event in pending["events"]:
            event_id = str(event["event_id"])
            digest = _canonical_json_sha256(event)
            if event_id in existing:
                if existing[event_id] != digest:
                    raise RuntimeError(
                        f"activity outbox payload conflict: {event_id}"
                    )
                continue
            missing.append(event)
            existing[event_id] = digest
        try:
            _append_logs_unlocked(missing)
        except ActivityAuditInvariantError:
            _update_pending_outbox_indicators(state)
            save_state(state)
            refresh_derived_status_views(state)
            raise
        final = _active_activity_event_digests_unlocked(pending_event_ids)
        if set(final) != pending_event_ids:
            final = _outbox_event_index_unlocked(pending["events"])
        if any(
            final.get(str(event["event_id"])) != _canonical_json_sha256(event)
            for event in pending["events"]
        ):
            raise RuntimeError("status activity outbox append/readback mismatch")
        state[STATUS_ACTIVITY_OUTBOX_KEY] = None
        _update_pending_outbox_indicators(state)
        save_state(state)
    return True


def commit_state_with_activity_outbox(
    state: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    defer_activity_recovery: bool = False,
) -> None:
    if events:
        state[STATUS_ACTIVITY_OUTBOX_KEY] = {
            "schema_version": STATUS_ACTIVITY_OUTBOX_SCHEMA_VERSION,
            "transaction_id": "ai-status-tx-" + _canonical_json_sha256(events),
            "events": deepcopy(events),
        }
    _update_pending_outbox_indicators(state)
    save_state(state)
    if state.get(STATUS_ARCHIVE_OUTBOX_KEY) not in (None, {}, []):
        _status_archive_fault("pending_status")
    recover_status_archive_outbox(state)
    # `defer_activity_recovery` leaves a non-empty activity outbox as durable,
    # self-describing recovery state instead of flushing it inline: the flush
    # is a second task-state event, and a caller that promised its own
    # canonical mutation is exactly one commit (e.g. the dev-bridge batch
    # materializer) must not fold that into its own atomicity accounting. The
    # next governed write command's leading recovery step -- or an explicit
    # `recover` -- picks it up later as ordinary, non-gating projection work.
    if events and not defer_activity_recovery:
        recover_status_activity_outbox(state, known_unappended=True)


def ensure_agent(name: str) -> dict[str, Any]:
    canonical = canonical_agent_name(name)
    if canonical not in KNOWN_AGENTS:
        raise SystemExit(f"Unknown agent: {name}")
    return KNOWN_AGENTS[canonical]


def get_agent(state: dict[str, Any], name: str) -> dict[str, Any]:
    name = canonical_agent_name(name)
    ensure_agent(name)
    for agent in state["agents"]:
        if agent["name"] == name:
            return agent
    meta = KNOWN_AGENTS[name]
    agent = {
        "name": name,
        "capability_lane": meta["capability_lane"],
        "status": "idle",
        "current_task_ids": [],
        "branch": meta["default_branch"],
        "next": "",
        "last_update": None,
    }
    state["agents"].append(agent)
    return agent


def get_task(state: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    for task in state["tasks"]:
        if task["id"] == task_id:
            return task
    return None


def task_assignment_generation(task: Mapping[str, Any] | None) -> int:
    """Return the persisted assignment epoch; legacy snapshots start at one."""

    if not isinstance(task, Mapping):
        return 0
    value = task.get("generation", 1)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise RuntimeError(
            f"Task {task.get('id') or '?'} has invalid assignment generation"
        )
    return value


def validate_bound_status_command_task_authority(
    state: dict[str, Any], command: str, args: list[str]
) -> None:
    """Revalidate the worker lease against the locked canonical task row."""

    binding = getattr(_STATUS_COMMAND_LEASE_LOCAL, "binding", None)
    if not isinstance(binding, Mapping):
        return
    task_id = _command_task_id(command, args)
    task = get_task(state, task_id)
    if task is None:
        raise RuntimeError(f"active status command task is missing: {task_id}")
    lease_generation = binding.get("task_generation")
    current_generation = task_assignment_generation(task)
    if lease_generation != current_generation:
        raise RuntimeError(
            f"active status command task generation mismatch: "
            f"lease {lease_generation} != canonical {current_generation}"
        )
    actor = canonical_agent_name(str(binding.get("actor") or current_actor()))
    current_roles = {
        canonical_agent_name(task.get("owner")),
        canonical_agent_name(task.get("reviewer")),
    }
    if actor not in current_roles:
        raise RuntimeError(
            f"active status command actor {actor} no longer owns a canonical role for {task_id}"
        )


def parse_csv_env(name: str) -> list[str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_delimited_env(name: str, delimiter: str = "||") -> list[str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return []
    return [item.strip() for item in value.split(delimiter) if item.strip()]


def parse_json_env(name: str) -> dict[str, Any]:
    value = os.environ.get(name, "").strip()
    if not value:
        return {}
    payload = json.loads(value)
    if not isinstance(payload, dict):
        raise SystemExit(f"{name} must decode to a JSON object")
    return payload


def parse_bool_env(name: str) -> bool | None:
    value = os.environ.get(name)
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise SystemExit(f"{name} must be a boolean-like string")


def delivery_gate_settings() -> dict[str, bool]:
    settings = dict(DEFAULT_DELIVERY_GATES)
    config = load_config()
    payload = config.get("delivery_gates", {})
    if isinstance(payload, dict):
        for key in DEFAULT_DELIVERY_GATES:
            value = payload.get(key)
            if isinstance(value, bool):
                settings[key] = value

    env_overrides = {
        "TASK_REQUIRE_COMMIT_HASH": "require_commit_hash",
        "TASK_REQUIRE_GIT_CLEAN": "require_git_clean",
        "TASK_RECORD_REMOTE_STATUS": "record_remote_status",
        "TASK_REQUIRE_MERGED_PR": "require_merged_pr",
    }
    for env_name, field_name in env_overrides.items():
        parsed = parse_bool_env(env_name)
        if parsed is not None:
            settings[field_name] = parsed
    return settings


def commit_convention_settings() -> dict[str, Any]:
    settings = deepcopy(DEFAULT_COMMIT_CONVENTIONS)
    config = load_config()
    payload = config.get("commit_conventions", {})
    if isinstance(payload, dict):
        subject_required = payload.get("subject_must_include_task_id")
        if isinstance(subject_required, bool):
            settings["subject_must_include_task_id"] = subject_required
        required_fields = payload.get("required_body_fields")
        if isinstance(required_fields, list):
            normalized = [str(item).strip() for item in required_fields if str(item).strip()]
            if normalized:
                settings["required_body_fields"] = normalized

    subject_override = parse_bool_env("TASK_REQUIRE_SUBJECT_TASK_ID")
    if subject_override is not None:
        settings["subject_must_include_task_id"] = subject_override

    body_fields = os.environ.get("TASK_COMMIT_REQUIRED_FIELDS", "").strip()
    if body_fields:
        settings["required_body_fields"] = [item.strip() for item in body_fields.split(",") if item.strip()]
    return settings


def run_git_command(
    args: list[str],
    *,
    cwd: Path | None = None,
    required: bool = True,
    failure_message: str | None = None,
) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        if required:
            detail = result.stderr.strip() or result.stdout.strip() or "git command failed"
            raise SystemExit(failure_message or detail)
        return ""
    return result.stdout.strip()


def git_command_succeeds(args: list[str], *, cwd: Path | None = None) -> bool:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def run_gh_json_command(args: list[str], *, cwd: Path | None = None) -> dict[str, Any] | None:
    result = subprocess.run(
        ["gh", *args],
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def classify_push_status(ahead: int, behind: int) -> str:
    if ahead == 0 and behind == 0:
        return "in_sync"
    if ahead > 0 and behind == 0:
        return "ahead"
    if ahead == 0 and behind > 0:
        return "behind"
    return "diverged"


def delivery_merge_target_branch(config: dict[str, Any], repository_id: str) -> str:
    if repository_id == "pantheon":
        branch = str((config.get("branch_workflow") or {}).get("dev_branch") or "").strip()
        if branch:
            return branch
    repo = resolve_repository(config, repository_id)
    branch = str(repo.get("default_branch") or "").strip()
    return branch or "main"


def pull_request_status_for_branch(repository_root: Path, branch: str) -> dict[str, Any] | None:
    if not branch or branch == "HEAD":
        return None
    return run_gh_json_command(
        [
            "pr",
            "view",
            branch,
            "--json",
            "number,state,mergeStateStatus,mergedAt,mergeCommit,autoMergeRequest,url",
        ],
        cwd=repository_root,
    )


def format_pull_request_status(pr: dict[str, Any] | None) -> str:
    if not pr:
        return ""
    number = pr.get("number")
    state = str(pr.get("state") or "unknown")
    merge_state = str(pr.get("mergeStateStatus") or "unknown")
    url = str(pr.get("url") or "").strip()
    auto_merge = "enabled" if pr.get("autoMergeRequest") else "disabled"
    prefix = f" PR #{number}" if number else " PR"
    parts = [f"{prefix} is {state}", f"mergeState={merge_state}", f"autoMerge={auto_merge}"]
    if url:
        parts.append(url)
    return "; ".join(parts)


def enforce_delivery_merged_gate(
    config: dict[str, Any],
    delivery: dict[str, Any],
    *,
    repository_root: Path,
    repository_id: str,
    branch: str,
    remote_names: list[str],
    delivery_ref: str = "HEAD",
) -> None:
    target_branch = delivery_merge_target_branch(config, repository_id)
    delivery["merge_target_branch"] = target_branch
    if not remote_names:
        raise SystemExit(
            "Cannot finalize task: delivery_gates.require_merged_pr is enabled, "
            "but the repository has no git remote to verify the task PR merge."
        )
    remote = "origin" if "origin" in remote_names else remote_names[0]
    target_ref = f"{remote}/{target_branch}"
    delivery["merge_target_ref"] = target_ref
    run_git_command(["fetch", remote, target_branch], cwd=repository_root, required=False)
    target_sha = run_git_command(
        ["rev-parse", "--verify", target_ref],
        cwd=repository_root,
        required=False,
    )
    if not target_sha:
        raise SystemExit(
            "Cannot finalize task: unable to verify task PR merge because "
            f"`{target_ref}` is unavailable."
        )
    delivery["merge_target_sha"] = target_sha
    merged = git_command_succeeds(
        ["merge-base", "--is-ancestor", delivery_ref, target_ref],
        cwd=repository_root,
    )
    delivery["merge_test_commit"] = delivery_ref
    delivery["head_merged_to_target"] = merged
    if merged:
        return
    pr_status = pull_request_status_for_branch(repository_root, branch)
    status_text = format_pull_request_status(pr_status)
    detail = f";{status_text}" if status_text else ""
    raise SystemExit(
        "Cannot finalize task: the task branch HEAD is not merged into "
        f"`{target_ref}` yet{detail}. Keep the task in `review_approved`, "
        "refresh the PR branch if it is behind, and run `done` only after "
        "GitHub reports the PR merged."
    )


def approved_closeout_commit_ref(
    task: Mapping[str, Any],
    *,
    repository_root: Path,
    branch: str,
) -> str | None:
    """Return the immutable reviewed head used for an approved closeout.

    A reusable worker worktree may be fast-forwarded to a later ``dev`` tip
    after the task PR merges.  That workspace movement must not replace the
    exact task commit that was independently reviewed or explicitly accepted
    by Human/Ops. Only complete exact-head evidence may select this path;
    legacy or incomplete rows retain the existing HEAD-based validation.
    """

    if str(task.get("status") or "").strip() != "review_approved":
        return None
    if not exact_head_acceptance_available(task, load_config()):
        return None
    binding = task.get(APPROVAL_BINDING_KEY)
    if not isinstance(binding, Mapping):
        return None
    approved_head = str(binding.get("head_sha") or "").strip().lower()
    approved_branch = str(binding.get("head_branch") or "").strip()
    if not APPROVAL_HEAD_SHA_RE.fullmatch(approved_head):
        raise SystemExit(
            "Cannot finalize task: canonical approval has an invalid exact head SHA."
        )
    # A rewritten replacement PR branch `<branch>-v<N>`, which the
    # auto-integrator delivers like the leased branch, is the same delivery.
    if re.sub(r"-v[0-9]+$", "", approved_branch) != re.sub(r"-v[0-9]+$", "", branch):
        raise SystemExit(
            "Cannot finalize task: delivery branch does not match canonical approved "
            f"head branch ({branch} != {approved_branch or 'missing'})."
        )

    commit_ref = f"{approved_head}^{{commit}}"
    if not git_command_succeeds(["cat-file", "-e", commit_ref], cwd=repository_root):
        subprocess.run(
            ["git", "fetch", "--quiet", "origin", approved_head],
            cwd=repository_root,
            capture_output=True,
            text=True,
            check=False,
        )
    if not git_command_succeeds(["cat-file", "-e", commit_ref], cwd=repository_root):
        raise SystemExit(
            "Cannot finalize task: canonical approved head is unavailable in the "
            f"delivery repository ({approved_head})."
        )
    return approved_head


def exact_head_acceptance_available(
    task: Mapping[str, Any], config: Mapping[str, Any]
) -> bool:
    """Resolve exact-head acceptance in the configured review mode.

    Canonical-task review temporarily omits only the GitHub proof write. The
    same delivery/review binding is still recorded atomically and callers
    below validate the immutable approval audit before restoring or closing a
    task. Normal mode keeps the existing GitHub/operator evidence predicate.
    """

    if exact_head_acceptance_evidence_matches(task):
        return True
    if github_review_bridge_required(config):
        return False
    delivery = task.get(DELIVERY_BINDING_KEY)
    approval = task.get(APPROVAL_BINDING_KEY)
    if not isinstance(delivery, Mapping) or not isinstance(approval, Mapping):
        return False
    if str(delivery.get("kind") or "") != "pull_request":
        return False
    return all(
        str(delivery.get(field) or "").strip()
        == str(approval.get(field) or "").strip()
        for field in ("pr", "head_sha", "head_branch", "base")
    )


def approved_closeout_metadata_ref(
    task: Mapping[str, Any],
    *,
    repository_root: Path,
    approved_ref: str | None,
) -> str | None:
    """Return the commit whose trailers attest an approved delivery.

    The immutable reviewed head is always the commit used to prove that the
    delivered PR reached the target branch. A task branch may, however, end in
    its own merge of the frozen base solely to make the PR current. That merge
    has no authored change or trailers; its first parent is the task's last
    authored commit. Treating the merge object as the authored delivery makes
    a valid reviewed PR impossible to close, while accepting arbitrary
    ancestors would weaken the trailer contract.

    This exception is deliberately narrow: it applies only to an exact
    reviewed merge tip with exactly two parents and with a target-base
    ancestor as its second parent. The merge subject is intentionally not
    part of the proof: workers may describe the same no-content base refresh
    as ``merge dev``, ``merge origin/dev``, or ``merge dev to refresh stale
    base``. A task may have refreshed that base more than once while waiting
    for review, so consecutive merges with the same structural relationship
    are unwrapped through their first parent.

    The traversal never searches arbitrary history: each skipped merge must
    have exactly two commit-shaped parents and its second parent must equal
    the frozen base or be its ancestor. The selected first non-refresh commit
    still undergoes the ordinary task-id and trailer validation below. Any
    other shape stops the traversal and retains the existing fail-closed
    validation.
    """

    if not approved_ref:
        return None
    binding = task.get(DELIVERY_BINDING_KEY)
    if not isinstance(binding, Mapping):
        return approved_ref
    frozen_base = str(binding.get("base_sha") or "").strip().lower()
    if not APPROVAL_HEAD_SHA_RE.fullmatch(frozen_base):
        return approved_ref
    metadata_ref = approved_ref
    while True:
        parents = run_git_command(
            ["show", "-s", "--format=%P", metadata_ref],
            cwd=repository_root,
            failure_message="Cannot finalize task: canonical approved head parents are unavailable.",
        ).split()
        if len(parents) != 2:
            return metadata_ref
        authored_parent, merged_base = (parent.strip().lower() for parent in parents)
        if not (
            APPROVAL_HEAD_SHA_RE.fullmatch(authored_parent)
            and APPROVAL_HEAD_SHA_RE.fullmatch(merged_base)
        ):
            return metadata_ref
        if merged_base != frozen_base and not git_command_succeeds(
            ["merge-base", "--is-ancestor", merged_base, frozen_base],
            cwd=repository_root,
        ):
            return metadata_ref
        metadata_ref = authored_parent


def validate_loop_completion_claim(task: dict[str, Any]) -> None:
    """Gate the done transition for loop-autopilot tasks.

    Raises SystemExit with a descriptive message when the task's evidence
    fields are insufficient to support the done claim.
    """
    import loop_done_guardrail
    gaps = loop_done_guardrail.check_task(task)
    if gaps:
        task_id = task.get("id", "?")
        raise SystemExit(
            f"Loop task {task_id} done claim rejected:\n" +
            "\n".join(f"  ✗ {gap}" for gap in gaps)
        )


def validate_protected_closeout_transition(
    task: dict[str, Any],
    *,
    transition: str,
    consume: bool = False,
    transition_actor: str = "",
) -> dict[str, Any] | None:
    """Delegate protected Human/Ops verdict checks to the loop guardrail."""

    import loop_done_guardrail

    try:
        return loop_done_guardrail.validate_protected_closeout_transition(
            task,
            transition=transition,
            consume=consume,
            transition_actor=transition_actor,
        )
    except Exception as exc:
        task_id = task.get("id", "?")
        raise SystemExit(
            f"Protected Human/Ops verdict rejected for {task_id} "
            f"{transition} transition: {type(exc).__name__}: {exc}"
        ) from exc


def _resolved_git_common_dir(repository_root: Path) -> Path:
    raw_common_dir = run_git_command(
        ["rev-parse", "--git-common-dir"],
        cwd=repository_root,
        failure_message=(
            "Cannot finalize task: delivery repository git common directory is unavailable."
        ),
    )
    common_dir = Path(raw_common_dir)
    if not common_dir.is_absolute():
        common_dir = repository_root / common_dir
    return common_dir.resolve()


def _registered_worktree_paths(repository_root: Path) -> set[Path]:
    output = run_git_command(
        ["worktree", "list", "--porcelain"],
        cwd=repository_root,
        failure_message=(
            "Cannot finalize task: registered delivery worktrees are unavailable."
        ),
    )
    paths: set[Path] = set()
    for line in output.splitlines():
        if not line.startswith("worktree "):
            continue
        paths.add(Path(line.removeprefix("worktree ")).expanduser().resolve())
    return paths


def _validate_delivery_workspace_repository(
    config: dict[str, Any],
    *,
    repository_id: str,
    repository_root: Path,
    registered_root: Path,
    action: str = "finalize",
) -> None:
    if not repository_root.is_dir() or git_toplevel(repository_root) != repository_root:
        raise SystemExit(
            f"Cannot {action} task: delivery workspace must be a git repository root: {repository_root}."
        )
    if not registered_root.is_dir() or git_toplevel(registered_root) != registered_root:
        raise SystemExit(
            f"Cannot {action} task: registered repository local_path is not a git root: "
            f"{registered_root}."
        )
    if _resolved_git_common_dir(repository_root) != _resolved_git_common_dir(registered_root):
        raise SystemExit(
            f"Cannot {action} task: delivery workspace is not registered to the configured "
            f"{repository_id} checkout."
        )
    if repository_root not in _registered_worktree_paths(registered_root):
        raise SystemExit(
            f"Cannot {action} task: delivery workspace is not present in the configured "
            "repository worktree registry."
        )
    expected_slug = normalize_github_repo_slug(repository_slug(config, repository_id))
    if not expected_slug:
        raise SystemExit(
            f"Cannot {action} task: repository `{repository_id}` has no configured GitHub slug."
        )
    actual_slug = normalize_github_repo_slug(
        run_git_command(
            ["remote", "get-url", "origin"],
            cwd=repository_root,
            failure_message=(
                f"Cannot {action} task: delivery workspace origin remote is unavailable."
            ),
        )
    )
    if actual_slug != expected_slug:
        raise SystemExit(
            f"Cannot {action} task: delivery workspace origin does not match task "
            f"repository ({actual_slug or 'missing'} != {expected_slug})."
        )


def _live_supervisor_config_path() -> Path:
    raw = str(os.environ.get("PANTHEON_LIVE_SUPERVISOR_CONFIG") or "").strip()
    if raw:
        return Path(raw)
    deploy = Path(os.environ.get("PANTHEON_DEPLOY_ROOT") or Path.home() / "pantheon-ci-deploy")
    return deploy.expanduser() / "runtime" / "live-supervisor-mainroot-config.json"


def _done_delivery_repository_root(
    config: dict[str, Any],
    task: dict[str, Any],
    repository_id: str,
    *,
    action: str = "finalize",
) -> tuple[Path, dict[str, Any]]:
    try:
        workspace_root = _worker_workspace_root()
    except RuntimeError as exc:
        raise SystemExit(f"Cannot {action} task: {exc}.") from exc
    run_id = str(os.environ.get("ORCH_RUN_ID") or "").strip()
    binding = getattr(_STATUS_COMMAND_LEASE_LOCAL, "binding", None)
    if run_id:
        if not isinstance(binding, Mapping):
            raise SystemExit(
                f"Cannot {action} task: active worker delivery workspace has no validated lease binding."
            )
        lease_repository_id = str(
            binding.get("workspace_repository_id") or ""
        ).strip()
        if lease_repository_id != repository_id:
            raise SystemExit(
                f"Cannot {action} task: worker lease repository does not match task artifacts "
                f"({lease_repository_id or 'missing'} != {repository_id})."
            )
        binding_task_id = str(binding.get("task_id") or "").strip()
        if binding_task_id != str(task.get("id") or "").strip():
            task_label = "closeout" if action == "finalize" else action
            raise SystemExit(
                f"Cannot {action} task: worker lease task does not match {task_label} task."
            )
        try:
            registered_root = _metadata_path(
                binding.get("workspace_source_root"),
                label="worker lease workspace_source_root",
            )
        except RuntimeError as exc:
            raise SystemExit(f"Cannot {action} task: {exc}.") from exc
    else:
        if action == "handoff":
            live_path = _live_supervisor_config_path()
            try:
                live_config = json.loads(live_path.read_text(encoding="utf-8"))
                if not isinstance(live_config, dict):
                    raise ValueError(
                        f"live supervisor config must be a dict: {type(live_config)}"
                    )
                live_repo = resolve_repository(live_config, repository_id)
            except (OSError, ValueError) as exc:
                raise SystemExit(
                    f"Cannot {action} task: live supervisor config is unreadable: {live_path}."
                ) from exc
            integration_raw = str(live_repo.get("integration_path") or "").strip()
        else:
            integration_raw = ""
        if action == "handoff" and integration_raw:
            configured_root = Path(integration_raw).expanduser()
            if not configured_root.is_absolute():
                raise SystemExit(
                    f"Cannot {action} task: repository `{repository_id}` integration_path must be absolute."
                )
            configured_symlink = first_symlink_component(configured_root)
            if configured_symlink is not None:
                raise SystemExit(
                    f"Cannot {action} task: registered repository integration_path cannot include a "
                    f"symlink component: {configured_symlink}."
                )
            registered_root = configured_root.resolve(strict=False)
        else:
            configured_root = repository_configured_local_path(config, repository_id)
            if configured_root is None:
                raise SystemExit(
                    f"Cannot {action} task: repository `{repository_id}` has no local_path configured."
                )
            configured_symlink = first_symlink_component(configured_root)
            if configured_symlink is not None:
                raise SystemExit(
                    f"Cannot {action} task: registered repository local_path cannot include a "
                    f"symlink component: {configured_symlink}."
                )
            resolved_registered_root = repository_local_path(config, repository_id)
            if resolved_registered_root is None:
                raise SystemExit(
                    f"Cannot {action} task: repository `{repository_id}` has no local_path configured."
                )
            registered_root = resolved_registered_root.resolve(strict=False)
    if workspace_root is None:
        if run_id:
            raise SystemExit(
                f"Cannot {action} task: active worker delivery workspace requires both "
                "PANTHEON_WORKTREE_ROOT and ORCH_WORKSPACE_PATH."
            )
        if not registered_root.is_dir():
            raise SystemExit(
                f"Cannot {action} task: registered delivery repository does not exist: "
                f"{registered_root}."
            )
        if action == "handoff":
            _validate_delivery_workspace_repository(
                config,
                repository_id=repository_id,
                repository_root=registered_root,
                registered_root=registered_root,
                action=action,
            )
        return registered_root, {
            "repository_path_source": "repository_registry",
            "workspace_env_names": [],
            "workspace_env_match": False,
            "workspace_lease_validated": False,
        }

    canonical_status_root = STATUS_ROOT.resolve()
    if workspace_root == canonical_status_root:
        raise SystemExit(
            f"Cannot {action} task: delivery workspace must differ from the canonical status root."
        )
    _validate_delivery_workspace_repository(
        config,
        repository_id=repository_id,
        repository_root=workspace_root,
        registered_root=registered_root,
        action=action,
    )

    source = "explicit_workspace_env"
    lease_validated = False
    if run_id:
        source = "worker_lease"
        lease_validated = True

    return workspace_root, {
        "repository_path_source": source,
        "workspace_env_names": ["PANTHEON_WORKTREE_ROOT", "ORCH_WORKSPACE_PATH"],
        "workspace_env_match": True,
        "workspace_lease_validated": lease_validated,
    }


def _delivered_commit_timestamp(
    repository_root: Path,
    task: Mapping[str, Any],
    *,
    commit_ref: str = "",
) -> str:
    """Return the ISO timestamp the delivered content was actually authored at.

    This is the author date: a rebase or `git commit --amend` rewrites the
    committer date to the rewrite time, so a branch rebased onto dev after a
    reassignment would otherwise look authored after that reassignment.

    A squash merge creates a brand-new commit object with a fresh
    author/committer date stamped at merge time, while copying the
    original commit's message -- including any LLM-Agent/Reviewer trailer
    -- verbatim. Reading HEAD's own timestamp after such a merge makes a
    trailer that was correct when written look like it postdates a
    reassignment that in reality only happened after the real authoring,
    not before it.

    When a caller already selected the authored metadata commit, use it.
    Otherwise, when the task recorded an exact reviewed head (APPROVAL_BINDING_KEY),
    prefer that commit's own timestamp instead -- fetching it from origin
    first if the local checkout does not already have the object. GitHub
    keeps every PR commit reachable by SHA even after a squash-merge
    deletes the source branch, so this is a targeted, bounded fetch of one
    already-known object, not a discovery search. Falls back to HEAD's own
    timestamp when no reviewed head is recorded or that exact object
    cannot be resolved even after the fetch attempt.
    """

    selected_ref = str(commit_ref or "").strip()
    if selected_ref:
        return run_git_command(
            ["show", "-s", "--format=%aI", selected_ref],
            cwd=repository_root,
            failure_message=(
                "Cannot finalize task: delivered commit timestamp is "
                "unavailable for reassignment verification."
            ),
        )

    binding = task.get(APPROVAL_BINDING_KEY)
    reviewed_head = (
        str(binding.get("head_sha") or "").strip()
        if isinstance(binding, Mapping)
        else ""
    )
    if reviewed_head and APPROVAL_HEAD_SHA_RE.fullmatch(reviewed_head):
        reachable = git_command_succeeds(
            ["cat-file", "-e", reviewed_head], cwd=repository_root
        )
        if not reachable:
            subprocess.run(
                ["git", "fetch", "--quiet", "origin", reviewed_head],
                cwd=repository_root,
                capture_output=True,
                text=True,
                check=False,
            )
            reachable = git_command_succeeds(
                ["cat-file", "-e", reviewed_head], cwd=repository_root
            )
        if reachable:
            return run_git_command(
                ["show", "-s", "--format=%aI", reviewed_head],
                cwd=repository_root,
                failure_message=(
                    "Cannot finalize task: delivered commit timestamp is "
                    "unavailable for reassignment verification."
                ),
            )
    return run_git_command(
        ["show", "-s", "--format=%aI", "HEAD"],
        cwd=repository_root,
        failure_message=(
            "Cannot finalize task: delivered commit timestamp is "
            "unavailable for reassignment verification."
        ),
    )


def collect_done_delivery_metadata(task: dict[str, Any], actor: str) -> dict[str, Any]:
    settings = delivery_gate_settings()
    commit_rules = commit_convention_settings()
    config = load_config()
    try:
        repository_id = validate_task_repository_scope(config, task)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"Cannot finalize task: {exc}") from exc
    repository_root, repository_path_metadata = _done_delivery_repository_root(
        config, task, repository_id
    )
    repository_slug_value = repository_slug(config, repository_id)
    branch = run_git_command(
        ["rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repository_root,
        failure_message="Cannot finalize task: git branch information is unavailable.",
    )
    delivery: dict[str, Any] = {
        "recorded_at": iso_now(),
        "repository_id": repository_id,
        "repository_path": str(repository_root),
        "repository_slug": repository_slug_value,
        "branch": branch,
        "git_clean_required": settings["require_git_clean"],
        "canonical_status_root": str(STATUS_ROOT.resolve()),
        "canonical_status_root_source": STATUS_ROOT_ENV,
        "roots_separated": repository_root != STATUS_ROOT.resolve(),
        **repository_path_metadata,
    }
    command_metadata = status_command_metadata()
    if command_metadata:
        delivery["status_command_runtime"] = command_metadata
    if repository_path_metadata["repository_path_source"] == "worker_lease":
        binding = getattr(_STATUS_COMMAND_LEASE_LOCAL, "binding", {})
        expected_branch = str(binding.get("workspace_branch") or "").strip()
        if expected_branch and branch != expected_branch:
            raise SystemExit(
                "Cannot finalize task: delivery branch does not match worker lease "
                f"({branch} != {expected_branch})."
            )

    if settings["require_commit_hash"]:
        workspace_head = run_git_command(
            ["rev-parse", "HEAD"],
            cwd=repository_root,
            failure_message="Cannot finalize task: a HEAD commit hash is required before moving to done.",
        )
        if not workspace_head:
            raise SystemExit("Cannot finalize task: a HEAD commit hash is required before moving to done.")
        approved_ref = approved_closeout_commit_ref(
            task,
            repository_root=repository_root,
            branch=branch,
        )
        commit_ref = approved_ref or "HEAD"
        metadata_ref = approved_closeout_metadata_ref(
            task,
            repository_root=repository_root,
            approved_ref=approved_ref,
        ) or commit_ref
        commit_hash = (
            run_git_command(
                ["rev-parse", commit_ref],
                cwd=repository_root,
                failure_message="Cannot finalize task: the delivered commit hash is unavailable.",
            )
            if approved_ref
            else workspace_head
        )
        if not commit_hash:
            raise SystemExit(
                "Cannot finalize task: the delivered commit hash is required before moving to done."
            )
        delivery["commit"] = commit_hash
        delivery["commit_source"] = (
            "canonical_approved_head" if approved_ref else "workspace_head"
        )
        delivery["commit_metadata_ref"] = metadata_ref
        delivery["commit_metadata_source"] = (
            "approved_merge_first_parent"
            if approved_ref and metadata_ref != approved_ref
            else delivery["commit_source"]
        )
        if approved_ref:
            delivery["workspace_head"] = workspace_head
        subject = run_git_command(
            ["show", "-s", "--format=%s", metadata_ref],
            cwd=repository_root,
            failure_message="Cannot finalize task: latest commit subject is unavailable.",
        )
        body = run_git_command(
            ["show", "-s", "--format=%b", metadata_ref],
            cwd=repository_root,
            failure_message="Cannot finalize task: latest commit body is unavailable.",
        )
        author_name = run_git_command(
            ["show", "-s", "--format=%an", metadata_ref],
            cwd=repository_root,
            failure_message="Cannot finalize task: latest commit author name is unavailable.",
        )
        author_email = run_git_command(
            ["show", "-s", "--format=%ae", metadata_ref],
            cwd=repository_root,
            failure_message="Cannot finalize task: latest commit author email is unavailable.",
        )
        delivery["commit_subject"] = subject
        delivery["commit_author"] = {
            "name": author_name,
            "email": author_email,
        }

        task_id = str(task.get("id") or "").strip()
        full_message = f"{subject}\n\n{body}" if body else subject
        checker = _commit_trailer_checker()

        required_fields = list(commit_rules.get("required_body_fields", []))
        if "Task-ID" not in required_fields:
            required_fields.append("Task-ID")

        prefix_required = bool(commit_rules.get("subject_must_include_task_id", True))
        problems = checker.check_message(
            full_message,
            required=tuple(required_fields),
            prefix_required=prefix_required,
            expected_task_id=task_id,
            delivery_class="product",
        )
        metadata_fields = checker.parse_trailers(body)
        expected_fields = {
            "LLM-Agent": actor,
            "Task-ID": task_id,
            "Reviewer": canonical_agent_name(task.get("reviewer")),
        }
        mismatched_fields: list[tuple[str, str]] = []
        commit_timestamp = ""
        for field_name in required_fields:
            actual_value = metadata_fields.get(field_name)
            if not actual_value:
                continue
            expected_value = expected_fields.get(field_name)
            if expected_value and actual_value != expected_value:
                # The supervisor reassigns owner and reviewer as a pair when
                # a lane goes unavailable, so a merged delivery can carry
                # stale `LLM-Agent` and `Reviewer` trailers at once. Both are
                # verified against the audited reassignment chain instead of
                # failing closed and requiring a Human/Ops sign-off.
                if field_name in {"LLM-Agent", "Reviewer"} and not commit_timestamp:
                    commit_timestamp = _delivered_commit_timestamp(
                        repository_root,
                        task,
                        commit_ref=metadata_ref if approved_ref else "",
                    )
                    delivery["commit_timestamp"] = commit_timestamp
                    delivery["commit_timestamp_ref"] = (
                        metadata_ref if approved_ref else "reviewed_head_or_workspace_head"
                    )
                if field_name == "LLM-Agent":
                    delivery["commit_owner_reassignment"] = (
                        _verified_done_owner_reassignment(
                            task,
                            commit_owner=actual_value,
                            current_owner=actor,
                            commit_timestamp=commit_timestamp,
                        )
                    )
                    continue
                if field_name == "Reviewer":
                    delivery["commit_reviewer_reassignment"] = (
                        _verified_done_reviewer_reassignment(
                            task,
                            commit_reviewer=actual_value,
                            current_reviewer=expected_value,
                            commit_timestamp=commit_timestamp,
                            delivered_head=commit_hash,
                        )
                    )
                    continue
                mismatched_fields.append((field_name, expected_value))

        if problems:
            missing_trailers = [
                p.split(": ", 1)[1] for p in problems if p.startswith("missing trailer: ")
            ]
            other_problems = [
                p for p in problems if not p.startswith("missing trailer: ")
            ]
            issue_parts = []
            if missing_trailers:
                missing_list = ", ".join(f"`{f}: ...`" for f in missing_trailers)
                issue_parts.append(f"latest commit body must include {missing_list}")
            if other_problems:
                issue_parts.extend(other_problems)
            raise SystemExit(f"Cannot finalize task: {'; '.join(issue_parts)}.")

        if mismatched_fields:
            mismatch_list = ", ".join(
                f"`{field_name}` must be `{expected_value}`"
                for field_name, expected_value in mismatched_fields
            )
            raise SystemExit(
                f"Cannot finalize task: latest commit body fields must match task metadata: {mismatch_list}."
            )

        delivery["commit_metadata"] = metadata_fields

    porcelain = run_git_command(
        ["status", "--porcelain"],
        cwd=repository_root,
        failure_message="Cannot finalize task: git status is unavailable.",
    )
    dirty_entries = [line for line in porcelain.splitlines() if line.strip()]
    delivery["git_clean"] = not dirty_entries
    delivery["dirty_entry_count"] = len(dirty_entries)

    if settings["require_git_clean"] and dirty_entries:
        raise SystemExit(
            "Cannot finalize task: git working tree is dirty while delivery_gates.require_git_clean is enabled."
        )

    remotes_output = run_git_command(
        ["remote"],
        cwd=repository_root,
        required=False,
    )
    remote_names = [line.strip() for line in remotes_output.splitlines() if line.strip()]
    delivery["remote_present"] = bool(remote_names)
    if remote_names:
        delivery["remote_names"] = remote_names

    if settings["record_remote_status"] and remote_names:
        upstream = run_git_command(
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
            cwd=repository_root,
            required=False,
        )
        delivery["upstream"] = upstream or None
        if upstream:
            counts = run_git_command(
                ["rev-list", "--left-right", "--count", f"{upstream}...HEAD"],
                cwd=repository_root,
                failure_message="Cannot finalize task: unable to compute branch push status against upstream.",
            )
            try:
                behind_text, ahead_text = counts.split()
                behind = int(behind_text)
                ahead = int(ahead_text)
            except ValueError as exc:
                raise SystemExit("Cannot finalize task: malformed git push status output.") from exc
            delivery["ahead"] = ahead
            delivery["behind"] = behind
            delivery["push_status"] = classify_push_status(ahead, behind)
        else:
            delivery["push_status"] = "no_upstream"

    if settings["require_merged_pr"]:
        enforce_delivery_merged_gate(
            config,
            delivery,
            repository_root=repository_root,
            repository_id=repository_id,
            branch=branch,
            remote_names=remote_names,
            delivery_ref=str(delivery.get("commit") or "HEAD"),
        )

    return delivery


def task_metadata_from_env() -> dict[str, Any]:
    metadata = parse_json_env("TASK_METADATA_JSON")
    explicit_fields = {
        "task_class": os.environ.get("TASK_CLASS", "").strip() or None,
        "auto_created_by": os.environ.get("TASK_AUTO_CREATED_BY", "").strip() or None,
    }
    for key, value in explicit_fields.items():
        if value is not None:
            metadata[key] = value

    for env_name, field_name in (
        ("TASK_AUTO_GENERATED", "auto_generated"),
        ("TASK_MUTATES_CANONICAL", "mutates_canonical"),
    ):
        parsed = parse_bool_env(env_name)
        if parsed is not None:
            metadata[field_name] = parsed

    return metadata


def dependency_is_satisfied(
    resolver: TaskResolver,
    dep_id: str,
    consumer_task: Mapping[str, Any] | None = None,
) -> bool:
    return dependency_satisfied_for(consumer_task, dep_id, resolver)


def ensure_review_finalize_handoff(
    state: dict[str, Any],
    task: dict[str, Any],
    *,
    from_agent: str,
    timestamp: str,
    message: str | None = None,
) -> None:
    # An explicit Human/Ops exact-head acceptance already has its own
    # integration authority. It must not be translated into an owner worker
    # handoff merely because it shares ``review_approved`` with peer review.
    if operator_acceptance_evidence_matches(task):
        return
    owner = canonical_agent_name(task.get("owner"))
    if not owner:
        return
    pending_owner_handoff = next(
        (
            handoff
            for handoff in state.get("handoffs", [])
            if handoff.get("task_id") == task.get("id")
            and handoff.get("to") == owner
            and handoff.get("status") != "done"
        ),
        None,
    )
    if pending_owner_handoff:
        if message:
            pending_owner_handoff["message"] = message
        return

    state.setdefault("handoffs", []).append(
        {
            "task_id": task.get("id"),
            "from": canonical_agent_name(from_agent),
            "to": owner,
            "message": message or "Review approved. Owner must finalize this task to move it from review_approved to done.",
            "status": "pending",
            "created_at": timestamp,
        }
    )


def validate_state(state: dict[str, Any]) -> None:
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    normalize_terminal_facts(state)
    for task in state["tasks"]:
        ensure_agent(task["owner"])
        ensure_agent(task["reviewer"])
        if task["owner"] == task["reviewer"]:
            raise SystemExit(f"Task {task['id']} has identical owner and reviewer")
        if task["status"] == "blocked" and not task.get("waiting_for"):
            block_reason = task.get("block_reason")
            if not (
                isinstance(block_reason, dict)
                and str(block_reason.get("kind") or "").strip()
                and str(block_reason.get("required_action") or "").strip()
            ):
                raise SystemExit(
                    f"Blocked task {task['id']} is missing waiting_for or a structured block_reason"
                )
    for blocker in state.get("blockers", []):
        ensure_agent(blocker["owner"])
        ensure_agent(blocker["waiting_for"])

    for handoff in state.get("handoffs", []):
        ensure_agent(handoff["from"])
        ensure_agent(handoff["to"])


def normalize_state_agents(state: dict[str, Any]) -> None:
    for task in state.get("tasks", []):
        task["owner"] = canonical_agent_name(task.get("owner"))
        task["reviewer"] = canonical_agent_name(task.get("reviewer"))
        if task.get("waiting_for"):
            task["waiting_for"] = canonical_agent_name(task.get("waiting_for"))

    for blocker in state.get("blockers", []):
        blocker["owner"] = canonical_agent_name(blocker.get("owner"))
        blocker["waiting_for"] = canonical_agent_name(blocker.get("waiting_for"))

    for handoff in state.get("handoffs", []):
        handoff["from"] = canonical_agent_name(handoff.get("from"))
        handoff["to"] = canonical_agent_name(handoff.get("to"))

    for agent in state.get("agents", []):
        agent["name"] = canonical_agent_name(agent.get("name"))


def recompute_agents(state: dict[str, Any]) -> None:
    deduped_agents: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for agent in state.get("agents", []):
        name = agent.get("name")
        if not name or name in seen_names:
            continue
        deduped_agents.append(agent)
        seen_names.add(name)
    state["agents"] = deduped_agents

    by_owner: dict[str, list[dict[str, Any]]] = {name: [] for name in KNOWN_AGENTS}
    resolver = task_resolver(state)
    for task in state["tasks"]:
        by_owner.setdefault(task["owner"], []).append(task)

    for name in KNOWN_AGENTS:
        agent = get_agent(state, name)
        owned = by_owner.get(name, [])
        active = [task for task in owned if task["status"] in {"in_progress", "review", "blocked"}]
        approved = [
            task
            for task in owned
            if task["status"] == "review_approved"
            and not operator_acceptance_evidence_matches(task)
        ]
        queued = [task for task in owned if task["status"] == "todo"]
        ready = [
            task
            for task in queued
            if all(
                dependency_is_satisfied(resolver, dep_id, task)
                for dep_id in task.get("depends_on", [])
            )
        ]
        waiting = [task for task in queued if task not in ready]

        if any(task["status"] == "blocked" for task in active):
            agent["status"] = "blocked"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif any(task["status"] == "in_progress" for task in active):
            agent["status"] = "working"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif any(task["status"] == "review" for task in active):
            agent["status"] = "reviewing"
            agent["current_task_ids"] = [task["id"] for task in active]
        elif approved:
            agent["status"] = "finalize"
            agent["current_task_ids"] = [task["id"] for task in approved]
        elif ready:
            agent["status"] = "ready"
            agent["current_task_ids"] = [task["id"] for task in ready]
        elif waiting:
            agent["status"] = "waiting"
            agent["current_task_ids"] = [task["id"] for task in waiting[:3]]
        else:
            agent["status"] = "idle"
            agent["current_task_ids"] = []

        if active:
            latest = sorted(
                active,
                key=lambda task: task.get("last_update") or "",
                reverse=True,
            )[0]
            agent["next"] = latest.get("next", "")
            agent["last_update"] = latest.get("last_update")
        elif approved:
            agent["next"] = approved[0].get("next", "")
            agent["last_update"] = approved[0].get("last_update")
        elif ready:
            agent["next"] = ready[0].get("next", "")
            agent["last_update"] = ready[0].get("last_update")
        elif waiting:
            agent["next"] = waiting[0].get("next", "")
            if not agent.get("last_update"):
                agent["last_update"] = waiting[0].get("last_update")
        elif queued:
            agent["next"] = queued[0].get("next", "")
        else:
            # Idle agents should not keep stale dispatch text from long-closed tasks.
            agent["next"] = ""
            if not agent.get("last_update"):
                agent["last_update"] = None


def recompute_workload(state: dict[str, Any]) -> None:
    summary: dict[str, dict[str, int]] = {}
    for name in KNOWN_AGENTS:
        summary[name] = {
            "total": 0,
            "active": 0,
            "blocked": 0,
            "done": 0,
            "review": 0,
            "review_approved": 0,
            "todo": 0,
        }

    for task in state["tasks"]:
        owner = task["owner"]
        bucket = summary[owner]
        bucket["total"] += 1
        bucket[task["status"] if task["status"] in bucket else "todo"] += 1
        if task["status"] in {"in_progress", "review", "blocked"}:
            bucket["active"] += 1

    state["workload_summary"] = summary














def normalize_worker_actor(worker: dict[str, Any]) -> str:
    for candidate in (worker.get("logical_agent_id"), worker.get("agent_id"), worker.get("target_agent"), worker.get("provider")):
        normalized = str(candidate or "").strip().lower().replace("-", "_")
        if re.match(r"^codex1_[1-4]$", normalized):
            return "Codex"
        if re.match(r"^codex2_[1-4]$", normalized):
            return "Codex2"
        canonical = canonical_agent_name(candidate)
        if canonical:
            return canonical
        lowered = str(candidate or "").strip().lower()
        if lowered in {"grok", "copilot"}:
            return "Copilot"
    return str(worker.get("agent_id") or worker.get("provider") or "").strip()
















MERGED_DELIVERY_RE = re.compile(
    r"\b(?:PR\s*#?\d+[^.\n;]*?)?\bmerged\s+(?:to|into)\s+(?:origin/)?(?P<target>dev|main)\s+as\s+(?P<sha>[0-9a-fA-F]{40})\b",
    re.IGNORECASE,
)
EXACT_HEAD_RE = re.compile(
    r"\b(?:exact[- ]head|exact\s+head|head)\s+(?P<sha>[0-9a-fA-F]{40})\b",
    re.IGNORECASE,
)


















DASHBOARD_LOG_TAIL_LINES = 5000








def sync_all(
    state: dict[str, Any],
    *,
    refresh_views: bool = True,
    defer_activity_recovery: bool = False,
) -> None:
    assert_task_archive_root_binding()
    sync_canonical_document_metadata(state)
    normalize_state_agents(state)
    normalize_terminal_facts(state)
    normalize_archive_receipts(state)
    validate_state(state)
    normalize_handoffs(state)
    recompute_agents(state)
    recompute_workload(state)
    ensure_sprint_started_at(state)
    state["updated_at"] = iso_now()
    buffered = getattr(_ACTIVITY_TRANSACTION_LOCAL, "events", None)
    events = list(buffered) if isinstance(buffered, list) else []
    commit_state_with_activity_outbox(
        state, events, defer_activity_recovery=defer_activity_recovery
    )
    if refresh_views:
        refresh_derived_status_views(state)


def refresh_derived_status_views(state: dict[str, Any]) -> None:
    """Refresh projections after canonical state and audit are durable."""

    logs = load_logs()
    write_current_work(state, logs)
    write_dashboard_bundle(state)
    sync_docs_site(state)


@contextmanager
def derived_status_views_lock():
    """Serialize derived projections without extending the canonical task lock."""

    lock_path = STATUS_FILE.parent / ".orchestrator" / "status-derived-views.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(
        lock_path,
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise RuntimeError(
                f"derived status views lock must be a regular file: {lock_path}"
            )
        os.fchmod(descriptor, stat.S_IRUSR | stat.S_IWUSR)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def refresh_derived_status_views_if_current(state: dict[str, Any]) -> bool:
    """Render only if this command still owns the latest canonical projection."""

    expected_sha256 = _canonical_json_sha256(state)
    with derived_status_views_lock():
        try:
            current = json.loads(
                read_regular_file_bytes(
                    STATUS_FILE,
                    source="canonical status projection",
                ).decode("utf-8", errors="strict")
            )
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        if (
            not isinstance(current, dict)
            or _canonical_json_sha256(current) != expected_sha256
        ):
            return False
        refresh_derived_status_views(state)
    return True


def mark_blockers_resolved(state: dict[str, Any], task_id: str) -> None:
    for blocker in state.get("blockers", []):
        if blocker["task_id"] == task_id and blocker["status"] == "open":
            blocker["status"] = "resolved"
            blocker["resolved_at"] = iso_now()


def mark_handoffs_done(state: dict[str, Any], task_id: str) -> None:
    for handoff in state.get("handoffs", []):
        if handoff["task_id"] == task_id and handoff["status"] != "done":
            handoff["status"] = "done"
            handoff["resolved_at"] = iso_now()


def mark_handoffs_done_for_actor(state: dict[str, Any], task_id: str, actor: str) -> None:
    for handoff in state.get("handoffs", []):
        if handoff["task_id"] == task_id and handoff.get("to") == actor and handoff["status"] != "done":
            handoff["status"] = "done"
            handoff["resolved_at"] = iso_now()


def normalize_handoffs(state: dict[str, Any]) -> None:
    task_map = {task["id"]: task for task in state["tasks"]}
    pending_by_task: dict[str, list[dict[str, Any]]] = {}
    for handoff in state.get("handoffs", []):
        if handoff.get("status") == "done":
            continue
        pending_by_task.setdefault(handoff["task_id"], []).append(handoff)

    for task_id, pending in pending_by_task.items():
        task = task_map.get(task_id)
        if task:
            task_status = task.get("status")
            if task_status in {"in_progress", "blocked", "done"}:
                for handoff in pending:
                    handoff["status"] = "done"
                    handoff["resolved_at"] = iso_now()
                continue
            if task_status == "review_approved":
                if operator_acceptance_evidence_matches(task):
                    for handoff in pending:
                        handoff["status"] = "done"
                        handoff["resolved_at"] = iso_now()
                    continue
                owner = canonical_agent_name(task.get("owner"))
                owner_handoffs = [handoff for handoff in pending if handoff.get("to") == owner]
                for handoff in pending:
                    if handoff not in owner_handoffs:
                        handoff["status"] = "done"
                        handoff["resolved_at"] = iso_now()
                if not owner_handoffs:
                    ensure_review_finalize_handoff(
                        state,
                        task,
                        from_agent=canonical_agent_name(task.get("reviewer")),
                        timestamp=iso_now(),
                        message=task.get("next"),
                    )
                continue

        for handoff in pending[:-1]:
            handoff["status"] = "done"
            handoff["resolved_at"] = iso_now()

    for task in state.get("tasks", []):
        if task.get("status") != "review_approved":
            continue
        if operator_acceptance_evidence_matches(task):
            for handoff in state.get("handoffs", []):
                if (
                    handoff.get("task_id") == task.get("id")
                    and handoff.get("status") != "done"
                ):
                    handoff["status"] = "done"
                    handoff["resolved_at"] = iso_now()
            continue
        task_id = task.get("id")
        owner = canonical_agent_name(task.get("owner"))
        pending = [
            handoff
            for handoff in state.get("handoffs", [])
            if handoff.get("task_id") == task_id and handoff.get("status") != "done"
        ]
        owner_handoffs = [handoff for handoff in pending if handoff.get("to") == owner]
        for handoff in pending:
            if handoff not in owner_handoffs:
                handoff["status"] = "done"
                handoff["resolved_at"] = iso_now()
        if not owner_handoffs:
            ensure_review_finalize_handoff(
                state,
                task,
                from_agent=canonical_agent_name(task.get("reviewer")),
                timestamp=iso_now(),
                message=task.get("next"),
            )


def _bridge_assignment_from_metadata(
    metadata: dict[str, Any],
    *,
    task_id: str,
    owner: str,
    reviewer: str,
    title: str | None,
) -> dict[str, Any] | None:
    bridge = metadata.get("dev_bridge")
    if bridge is None:
        return None
    if not isinstance(bridge, dict):
        raise SystemExit("TASK_METADATA_JSON.dev_bridge must be an object")
    packet_id = str(bridge.get("packet_id") or "").strip()
    packet_digest = str(bridge.get("packet_digest") or "").strip()
    expected_hash = str(bridge.get("task_spec_hash") or "").strip()
    spec = bridge.get("task_spec")
    if (
        not packet_id
        or not re.fullmatch(r"[0-9a-f]{64}", packet_digest)
        or not expected_hash
        or not isinstance(spec, dict)
    ):
        raise SystemExit(
            "TASK_METADATA_JSON.dev_bridge requires packet_id, a SHA-256 packet_digest, "
            "task_spec_hash, and task_spec"
        )

    conversation_id = bridge.get("conversation_id")
    source_turn_ids = bridge.get("source_turn_ids")
    documents = bridge.get("documents")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise SystemExit("Bridge assignment conversation_id is required")
    if not isinstance(source_turn_ids, list) or any(
        not isinstance(item, str) for item in source_turn_ids
    ):
        raise SystemExit("Bridge assignment source_turn_ids must be a string list")
    if not isinstance(documents, list) or any(
        not isinstance(item, dict) for item in documents
    ):
        raise SystemExit("Bridge assignment documents must be an object list")
    if any(
        not isinstance(item.get("path"), str) or not item["path"].strip()
        for item in documents
    ):
        raise SystemExit("Bridge assignment documents entries require a non-empty path")

    required_text = {
        "id": task_id,
        "owner": owner,
        "reviewer": reviewer,
    }
    normalized_spec = deepcopy(spec)
    for field, expected in required_text.items():
        actual = str(spec.get(field) or "").strip()
        if field in {"owner", "reviewer"}:
            actual = canonical_agent_name(actual)
        if actual != expected:
            raise SystemExit(
                f"Bridge assignment {field} mismatch: command={expected!r} metadata={actual!r}"
            )
        normalized_spec[field] = actual
    spec_title = str(spec.get("title") or "").strip()
    if not spec_title:
        raise SystemExit("Bridge assignment task_spec.title is required")
    if title and spec_title != title:
        raise SystemExit(
            f"Bridge assignment title mismatch: command={title!r} metadata={spec_title!r}"
        )
    normalized_spec["title"] = spec_title

    target_repo = str(spec.get("target_repo") or "").strip()
    if not target_repo:
        raise SystemExit("Bridge assignment task_spec.target_repo is required")
    normalized_spec["target_repo"] = target_repo

    for field in ("depends_on", "artifacts", "acceptance"):
        value = spec.get(field)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise SystemExit(f"Bridge assignment task_spec.{field} must be a string list")
        normalized_spec[field] = list(value)
    if "dependency_tracks" in spec:
        dependency_tracks = spec.get("dependency_tracks")
        if not isinstance(dependency_tracks, dict):
            raise SystemExit(
                "Bridge assignment task_spec.dependency_tracks must be an object"
            )
        if any(
            not isinstance(key, str)
            or not isinstance(value, str)
            or value.strip().lower() not in {"functional", "hosted"}
            for key, value in dependency_tracks.items()
        ):
            raise SystemExit(
                "Bridge assignment task_spec.dependency_tracks contains an invalid track"
            )
        if any(key not in normalized_spec["depends_on"] for key in dependency_tracks):
            raise SystemExit(
                "Bridge assignment task_spec.dependency_tracks references an undeclared dependency"
            )
        normalized_spec["dependency_tracks"] = {
            str(key): str(value).strip().lower()
            for key, value in dependency_tracks.items()
        }
    if "execution_resources" in spec:
        try:
            normalized_spec["execution_resources"] = normalize_execution_resources(
                spec.get("execution_resources")
            )
        except ValueError as err:
            raise SystemExit(f"Bridge assignment task_spec: {err}")
    for field in ("phase", "summary"):
        value = spec.get(field)
        if value is not None and not isinstance(value, str):
            raise SystemExit(f"Bridge assignment task_spec.{field} must be a string or null")
        normalized_spec[field] = value

    encoded = json.dumps(
        normalized_spec,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    actual_hash = hashlib.sha256(encoded).hexdigest()
    if actual_hash != expected_hash:
        raise SystemExit("Bridge assignment task_spec_hash does not match task_spec")
    normalized_bridge = deepcopy(bridge)
    normalized_bridge["packet_id"] = packet_id
    normalized_bridge["packet_digest"] = packet_digest
    normalized_bridge["conversation_id"] = conversation_id.strip()
    normalized_bridge["source_turn_ids"] = list(source_turn_ids)
    normalized_bridge["documents"] = deepcopy(documents)
    normalized_bridge["task_spec"] = normalized_spec
    metadata["dev_bridge"] = normalized_bridge
    return normalized_bridge


def _normalized_task_artifact_scope(task: Mapping[str, Any]) -> list[tuple[str, str]]:
    raw_artifacts = task.get("artifacts")
    if not isinstance(raw_artifacts, list):
        return []
    target_repo = str(task.get("target_repo") or "").strip() or "pantheon"
    target_repo = {"execute_plans": "execute-plans", "frontend-checkout": "execute-plans",
                   "ajoe734/execute-plans": "execute-plans", "ajoe734/pantheon": "pantheon"}.get(target_repo, target_repo)
    normalized: list[tuple[str, str]] = []
    for raw in raw_artifacts:
        if not isinstance(raw, str) or not raw.strip():
            continue
        value = raw.strip().rstrip("/")
        prefix, separator, suffix = value.partition(":")
        if separator and prefix in {"execute-plans", "frontend-checkout"}:
            normalized.append(("execute-plans", suffix.lstrip("/")))
        elif separator and prefix == "pantheon":
            normalized.append(("pantheon", suffix.lstrip("/")))
        elif value.startswith("execute-plans/"):
            normalized.append(
                ("execute-plans", value.removeprefix("execute-plans/"))
            )
        elif value.startswith("frontend-checkout/"):
            normalized.append(
                ("execute-plans", value.removeprefix("frontend-checkout/"))
            )
        else:
            normalized.append((target_repo, value))
    return normalized


def _artifact_paths_overlap(left: str, right: str) -> bool:
    left_parts = PurePosixPath(left.rstrip("/")).parts
    right_parts = PurePosixPath(right.rstrip("/")).parts
    for left_part, right_part in zip(left_parts, right_parts):
        if "**" in (left_part, right_part):
            return True
        left_glob = any(char in left_part for char in "*?[")
        right_glob = any(char in right_part for char in "*?[")
        if left_glob and right_glob:
            # Unknown pattern intersections are conservatively overlapping.
            continue
        if left_glob:
            if not fnmatch.fnmatchcase(right_part, left_part):
                return False
        elif right_glob:
            if not fnmatch.fnmatchcase(left_part, right_part):
                return False
        elif left_part != right_part:
            return False
    # A directory grant includes its descendants.
    return True


def _validated_artifact_conflict_guard(
    task: Mapping[str, Any],
) -> dict[str, Any] | None:
    guard = task.get("artifact_conflict_guard")
    if guard is None:
        return None
    required = {
        "schema_version",
        "program_id",
        "catalog_sha256",
        "task_id",
        "artifact_scope",
        "allowed_overlap_task_ids",
    }
    if not isinstance(guard, dict) or set(guard) != required:
        raise SystemExit("artifact conflict guard contract is not exact")
    task_id = str(task.get("id") or "").strip()
    if (
        guard.get("schema_version") != 1
        or guard.get("task_id") != task_id
        or not isinstance(guard.get("program_id"), str)
        or not guard["program_id"].strip()
        or not isinstance(guard.get("catalog_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", guard["catalog_sha256"])
    ):
        raise SystemExit(f"artifact conflict guard identity is invalid for {task_id}")
    allowed = guard.get("allowed_overlap_task_ids")
    if (
        not isinstance(allowed, list)
        or any(not isinstance(item, str) or not item.strip() for item in allowed)
        or len(allowed) != len(set(allowed))
    ):
        raise SystemExit(f"artifact conflict guard allowlist is invalid for {task_id}")
    scope = guard.get("artifact_scope")
    if (
        not isinstance(scope, list)
        or any(
            not isinstance(item, dict)
            or set(item) != {"repo", "path"}
            or not isinstance(item.get("repo"), str)
            or not item["repo"].strip()
            or not isinstance(item.get("path"), str)
            or not item["path"].strip()
            for item in scope
        )
    ):
        raise SystemExit(f"artifact conflict guard scope is invalid for {task_id}")
    expected_scope = [
        {"repo": repo, "path": path}
        for repo, path in sorted(_normalized_task_artifact_scope(task))
    ]
    if scope != expected_scope:
        raise SystemExit(f"artifact conflict guard scope mismatch for {task_id}")
    return guard


def enforce_artifact_conflict_admission(
    state: dict[str, Any],
    candidate: dict[str, Any],
) -> None:
    candidate_id = str(candidate.get("id") or "").strip()
    candidate_guard = _validated_artifact_conflict_guard(candidate)
    candidate_scope = _normalized_task_artifact_scope(candidate)
    for other in state.get("tasks", []):
        if not isinstance(other, dict):
            continue
        other_id = str(other.get("id") or "").strip()
        if not other_id or other_id == candidate_id:
            continue
        if str(other.get("status") or "") in {"done", "cancelled", "superseded"}:
            continue
        other_guard = _validated_artifact_conflict_guard(other)
        if candidate_guard is None and other_guard is None:
            continue
        overlap = any(
            left_repo == right_repo and _artifact_paths_overlap(left_path, right_path)
            for left_repo, left_path in candidate_scope
            for right_repo, right_path in _normalized_task_artifact_scope(other)
        )
        if not overlap:
            continue
        if (
            candidate_guard is not None
            and other_id not in candidate_guard["allowed_overlap_task_ids"]
        ):
            raise SystemExit(
                f"artifact conflict guard rejected overlap: {candidate_id} <-> {other_id}"
            )
        if (
            other_guard is not None
            and candidate_id not in other_guard["allowed_overlap_task_ids"]
        ):
            raise SystemExit(
                f"artifact conflict guard rejected overlap: {candidate_id} <-> {other_id}"
            )


def _catalog_assignment_revision_allows_guard_change(
    task: Mapping[str, Any],
    metadata: Mapping[str, Any],
) -> bool:
    current_guard = task.get("artifact_conflict_guard")
    incoming_guard = metadata.get("artifact_conflict_guard")
    if current_guard == incoming_guard:
        return True

    from_sha = str(
        os.environ.get("TASK_ASSIGN_CATALOG_REVISION_FROM_SHA") or ""
    ).strip()
    to_sha = str(
        os.environ.get("TASK_ASSIGN_CATALOG_REVISION_TO_SHA") or ""
    ).strip()
    if not from_sha and not to_sha:
        return False
    if current_actor() != "Human/Ops":
        raise SystemExit(
            "Only Human/Ops can revise a catalog-bound assignment."
        )
    if (
        not re.fullmatch(r"[0-9a-f]{64}", from_sha)
        or not re.fullmatch(r"[0-9a-f]{64}", to_sha)
        or from_sha == to_sha
    ):
        raise SystemExit("Catalog assignment revision SHA binding is invalid.")
    if not isinstance(current_guard, dict) or not isinstance(incoming_guard, dict):
        raise SystemExit("Catalog assignment revision requires both exact guards.")
    if current_guard.get("catalog_sha256") != from_sha:
        raise SystemExit("Catalog assignment revision source SHA is not current.")
    if incoming_guard.get("catalog_sha256") != to_sha:
        raise SystemExit("Catalog assignment revision target SHA is not exact.")

    current_without_sha = {
        key: value
        for key, value in current_guard.items()
        if key != "catalog_sha256"
    }
    incoming_without_sha = {
        key: value
        for key, value in incoming_guard.items()
        if key != "catalog_sha256"
    }
    if current_without_sha != incoming_without_sha:
        raise SystemExit(
            "Catalog assignment revision cannot change artifact scope or overlap authority."
        )
    if task.get("program_id") != metadata.get("program_id"):
        raise SystemExit("Catalog assignment revision program identity is not exact.")
    contract_sha = str(
        metadata.get("catalog_task_contract_sha256") or ""
    ).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", contract_sha):
        raise SystemExit(
            "Catalog assignment revision task contract digest is invalid."
        )
    return True


def validate_reassignment_runtime_admission(task_id: str) -> None:
    """Require settled dispatch authority in the caller's admission transaction.

    Governed callers hold runtime(shared) -> task(exclusive) through commit.
    Read the raw source: projections can prune workers or normalize malformed
    launch records away. Never acquire a runtime lock under the task lock.
    """
    def reject(reason: str) -> None:
        raise SystemExit(
            f"Cannot reassign task {task_id}: {reason}; "
            "wait for normal supervisor settlement"
        )

    try:
        runtime = json.loads(read_regular_file_bytes(
            _resolve_runtime_source_leaf(load_config(), "state_file"),
            source="reassignment runtime admission",
        ))
    except (OSError, ValueError) as exc:
        reject(f"runtime admission snapshot unavailable: {exc}")
    if not isinstance(runtime, Mapping) or runtime.get("version") != 2:
        reject("runtime admission snapshot is not V2")

    def records(value: Any, label: str):
        if not isinstance(value, Mapping):
            reject(f"runtime {label} is malformed")
        for record in value.values():
            if not isinstance(record, Mapping):
                reject(f"runtime {label} record is malformed")
            yield record

    def affects_task(record: Mapping[str, Any]) -> bool:
        # Unattributable records cannot prove that this task is unleased.
        return not record.get("task_id") or record.get("task_id") == task_id

    # Expired timestamps or missing PIDs do not settle a lease; recovery owns
    # that decision. Retained older generations must settle normally as well.
    for worker in records(runtime.get("workers"), "workers"):
        if worker.get("status") not in {"completed", "failed", "superseded"} and affects_task(worker):
            reject("active worker lease")
    queue = runtime.get("queue")
    if not isinstance(queue, Mapping):
        reject("runtime queue is malformed")
    for event in records(queue.get("events"), "queue.events"):
        if event.get("status") in {"completed", "failed"}:
            continue
        intent = event.get("intent")
        if not isinstance(intent, Mapping):
            reject("runtime queue intent is malformed")
        if affects_task(intent) or event.get("task_id") == task_id:
            reject("queued or launching dispatch intent")
    supervisor = runtime.get("supervisor", {})
    if not isinstance(supervisor, Mapping):
        reject("runtime supervisor is malformed")
    for reservation in records(supervisor.get("runtime_phase_reservations", {}), "phase reservations"):
        for key in ("launch_intent", "launch_receipt"):
            if key not in reservation:
                continue
            launch = reservation[key]
            if not isinstance(launch, Mapping):
                reject(f"runtime {key} is malformed")
            if key == "launch_receipt":
                launch = launch.get("worker")
                if not isinstance(launch, Mapping):
                    reject("runtime launch_receipt worker is malformed")
            # Even a terminal detached worker has not settled until its
            # reservation receipt is committed by the supervisor.
            if affects_task(launch):
                reject(f"unsettled {key}")


def validate_task_brief(value: Any, *, allow_empty: bool = False) -> str:
    """Validate task brief text and enforce the 16 KB UTF-8 size budget."""

    if not isinstance(value, str):
        raise SystemExit("Task brief must be a string")
    text = value.strip()
    if not text:
        if allow_empty:
            return ""
        raise SystemExit("Task brief cannot be empty")
    byte_len = len(text.encode("utf-8"))
    if byte_len > TASK_BRIEF_MAX_BYTES:
        raise SystemExit(
            f"Task brief exceeds {TASK_BRIEF_MAX_BYTES} bytes "
            f"(16 KB cap; got {byte_len} bytes)"
        )
    return text


def command_assign(state: dict[str, Any], args: list[str]) -> bool | None:
    if len(args) < 3:
        raise SystemExit("Usage: assign <task-id> <owner> <reviewer> [title]")
    task_id, owner, reviewer = args[0], canonical_agent_name(args[1]), canonical_agent_name(args[2])
    title = args[3] if len(args) > 3 else os.environ.get("TASK_TITLE")
    summary_zh = os.environ.get("TASK_SUMMARY_ZH")
    assignment_next = os.environ.get("TASK_NEXT", "").strip()
    assignment_brief_env = os.environ.get("TASK_BRIEF", "").strip()
    metadata = task_metadata_from_env()
    if "dev_bridge" in metadata and not bool(
        getattr(_DEV_BRIDGE_MATERIALIZATION_LOCAL, "active", False)
    ):
        raise SystemExit(
            "Bridge provenance can only be created by "
            f"{DEV_BRIDGE_BATCH_MATERIALIZE_COMMAND}."
        )
    if "brief" in metadata:
        raise SystemExit(
            "Task brief cannot be set via TASK_METADATA_JSON; "
            "use TASK_NEXT (or TASK_BRIEF) on creation or the explicit set-brief command."
        )
    ensure_agent(owner)
    ensure_agent(reviewer)
    if owner == reviewer:
        raise SystemExit("Reviewer cannot equal owner")

    bridge = _bridge_assignment_from_metadata(
        metadata,
        task_id=task_id,
        owner=owner,
        reviewer=reviewer,
        title=title,
    )
    if bridge is not None:
        spec = bridge["task_spec"]
        title = spec["title"]
        summary_zh = spec.get("summary")
        phase = spec.get("phase") or "Unassigned"
        depends_on = list(spec.get("depends_on") or [])
        dependency_tracks = dict(spec.get("dependency_tracks") or {})
        execution_resources = list(spec.get("execution_resources") or [])
        artifacts = list(spec.get("artifacts") or [])
        acceptance = list(spec.get("acceptance") or [])
        target_repo = spec.get("target_repo")
        # Live operations remain on the existing explicit Human/Ops hold.
        # Ordinary signed dev work needs no separate MFA service or grant.
        if bridge.get("work_class") == "live":
            metadata["waiting_for"] = "Human/Ops"
    else:
        phase = os.environ.get("TASK_PHASE", "Unassigned")
        depends_on = parse_csv_env("TASK_DEPENDS_ON")
        dependency_tracks = parse_json_env("TASK_DEPENDENCY_TRACKS_JSON")
        raw_resources_json = os.environ.get("TASK_EXECUTION_RESOURCES_JSON")
        raw_resources_csv = os.environ.get("TASK_EXECUTION_RESOURCES")
        if raw_resources_json is not None:
            try:
                parsed = json.loads(raw_resources_json)
            except Exception:
                raise SystemExit("TASK_EXECUTION_RESOURCES_JSON must be a valid JSON list")
            try:
                execution_resources = normalize_execution_resources(parsed)
            except ValueError as err:
                raise SystemExit(f"Task execution resources: {err}")
        elif raw_resources_csv is not None:
            raw_parts = [x.strip() for x in raw_resources_csv.split(",")]
            try:
                execution_resources = normalize_execution_resources(raw_parts)
            except ValueError as err:
                raise SystemExit(f"Task execution resources: {err}")
        else:
            execution_resources = []
        artifacts = _ensure_evidence_manifest_artifact(
            task_id, parse_csv_env("TASK_ARTIFACTS")
        )
        acceptance = parse_csv_env("TASK_ACCEPTANCE")
        target_repo = os.environ.get("TASK_TARGET_REPO") or metadata.get("target_repo")
    if any(
        not isinstance(key, str)
        or not isinstance(value, str)
        or value.strip().lower() not in {"functional", "hosted"}
        or key not in depends_on
        for key, value in dependency_tracks.items()
    ):
        raise SystemExit(
            "Task dependency tracks must reference declared dependencies and use "
            "functional or hosted"
        )
    dependency_tracks = {
        str(key): str(value).strip().lower()
        for key, value in dependency_tracks.items()
    }

    task = get_task(state, task_id)
    if task is not None and parse_bool_env("TASK_ASSIGN_CREATE_ONLY") is True:
        raise SystemExit(
            f"Task {task_id} already exists; create-only assignment refused."
        )
    artifact_guard_changed = bool(
        task is not None
        and task.get("artifact_conflict_guard") is not None
        and "artifact_conflict_guard" in metadata
        and metadata["artifact_conflict_guard"] != task["artifact_conflict_guard"]
    )
    catalog_assignment_revision = False
    if artifact_guard_changed:
        catalog_assignment_revision = (
            _catalog_assignment_revision_allows_guard_change(task, metadata)
        )
        if not catalog_assignment_revision:
            raise SystemExit(
                f"Task {task_id} artifact conflict guard is immutable."
            )
    if task is None:
        if has_terminal_fact(state, task_id) or load_archived_snapshot(task_id) is not None:
            raise SystemExit(
                f"Cannot assign task {task_id}: task is already terminal/archived"
            )
        try:
            validate_role_based_acceptance(acceptance, KNOWN_AGENTS)
        except ValueError as exc:
            raise SystemExit(f"Cannot assign task {task_id}: {exc}") from exc
        candidate = {
            "id": task_id,
            "artifacts": artifacts,
            **metadata,
            "owner": owner,
            "reviewer": reviewer,
            "title": title,
        }
        if target_repo:
            candidate["target_repo"] = str(target_repo).strip()
        config = load_config()
        try:
            validate_task_repository_scope(config, candidate)
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(f"Cannot assign task {task_id}: {exc}") from exc
        enforce_artifact_conflict_admission(state, candidate)
    elif bridge is not None:
        # Existing bridge rows have their own exact packet/digest/spec replay
        # check below.  Keep its precise conflict semantics instead of treating
        # a mismatched signed packet as an ordinary metadata edit.
        pass
    elif catalog_assignment_revision:
        candidate = deepcopy(task)
        candidate.update(metadata)
        candidate.update(
            {
                "id": task_id,
                "owner": owner,
                "reviewer": reviewer,
                "title": title,
            }
        )
        if target_repo:
            candidate["target_repo"] = str(target_repo).strip()
        # This transition does not admit a new scope. Validate that the revised
        # candidate still matches the pre-existing exact guard, but do not
        # retroactively reject it because another already-active task later
        # acquired a conflicting scope.
        _validated_artifact_conflict_guard(candidate)
    else:
        # An existing task is already admitted.  Replacing its current runtime
        # owner/reviewer must not re-run repository artifact admission: a task
        # that later overlaps the same path would otherwise make Human/Ops
        # unable to revoke a broken assignment.  Conversely, assignment is not
        # a back door for changing the admitted source contract.
        changed_metadata = sorted(
            key for key, value in metadata.items() if task.get(key) != value
        )
        if changed_metadata:
            raise SystemExit(
                f"Task {task_id} contract metadata is immutable during reassignment: "
                + ", ".join(changed_metadata)
            )
        if title and title != task.get("title"):
            raise SystemExit(
                f"Task {task_id} title is immutable during reassignment."
            )
        if target_repo and target_repo != task.get("target_repo"):
            raise SystemExit(
                f"Task {task_id} target_repo is immutable during reassignment."
            )
    timestamp = iso_now()
    old_owner = str(task.get("owner") or "") if task is not None else ""
    old_reviewer = str(task.get("reviewer") or "") if task is not None else ""
    if task is None:
        if has_terminal_fact(state, task_id):
            raise SystemExit(
                f"Task {task_id} is terminal. Create a new follow-up task instead of reusing the terminal task id."
            )
        raw_initial_brief = assignment_brief_env or assignment_next
        initial_brief = (
            validate_task_brief(raw_initial_brief) if raw_initial_brief else ""
        )
        task = {
            "id": task_id,
            "generation": 1,
            "title": title,
            "summary_zh": summary_zh,
            "phase": phase,
            "owner": owner,
            "reviewer": reviewer,
            "status": "todo",
            "depends_on": depends_on,
            "dependency_tracks": dependency_tracks,
            "execution_resources": execution_resources,
            "artifacts": artifacts,
            "acceptance": acceptance,
            "next": assignment_next or DEFAULT_ASSIGNMENT_NEXT,
            "last_update": timestamp,
        }
        if target_repo:
            task["target_repo"] = str(target_repo).strip()
        task.update(metadata)
        if initial_brief:
            task["brief"] = initial_brief
        review_exception = _coordinator_review_independence_exception(owner, reviewer, task)
        state["tasks"].append(task)
    else:
        if assignment_brief_env and assignment_brief_env != task.get("brief"):
            raise SystemExit(
                f"Task {task_id} brief cannot be replaced via assign; "
                "use the explicit set-brief command."
            )
        if bridge is not None:
            existing_bridge = task.get("dev_bridge")
            if not isinstance(existing_bridge, dict):
                raise SystemExit(
                    f"Bridge assignment conflict: task {task_id} already exists without bridge provenance"
                )
            existing_packet = str(existing_bridge.get("packet_id") or "").strip()
            existing_digest = str(existing_bridge.get("packet_digest") or "").strip()
            existing_hash = str(existing_bridge.get("task_spec_hash") or "").strip()
            if (
                existing_packet == bridge["packet_id"]
                and existing_digest == bridge["packet_digest"]
                and existing_hash == bridge["task_spec_hash"]
                and existing_bridge == bridge
            ):
                return False
            raise SystemExit(
                f"Bridge assignment conflict: task {task_id} is already bound to "
                f"packet={existing_packet!r} digest={existing_digest!r} spec={existing_hash!r}"
            )
        if current_actor() != "Human/Ops":
            raise SystemExit(
                "Only Human/Ops may change an existing task assignment."
            )
        if (
            is_terminal_task(task)
            or has_terminal_fact(state, task_id)
            or load_archived_snapshot(task_id) is not None
        ):
            raise SystemExit(
                f"Cannot reassign task {task_id}: task is already terminal/archived"
            )
        conflict = reviewer_authored_head_message(task, reviewer)
        if conflict:
            raise SystemExit(f"Cannot reassign task {task_id}: {conflict}")
        if task_has_active_worker_recovery(task):
            raise SystemExit(
                f"Task {task_id} has active supervisor worker recovery; wait for "
                "that receipt to materialize or reach a durable hold before reassignment."
            )
        try:
            validate_reassignment_against_acceptance(
                task,
                new_owner=owner,
                new_reviewer=reviewer,
            )
        except ValueError as exc:
            raise SystemExit(f"Cannot reassign task {task_id}: {exc}") from exc
        assignment_reason = (
            os.environ.get("TASK_ASSIGN_REASON", "").strip()
            or os.environ.get("HUMAN_OPS_REASON", "").strip()
            or assignment_next
            or "Human/Ops updated the current runtime assignment."
        )
        try:
            assignment = task_machine.assignment_transition(
                old_owner,
                old_reviewer,
                owner,
                reviewer,
                actor=current_actor(),
                reason=assignment_reason,
                expected_owner=(
                    os.environ.get("TASK_ASSIGN_EXPECTED_OWNER") or None
                ),
                expected_reviewer=(
                    os.environ.get("TASK_ASSIGN_EXPECTED_REVIEWER") or None
                ),
            )
        except task_machine.TransitionError as exc:
            raise SystemExit(
                f"Task {task_id} assignment transition rejected: {exc}"
            ) from exc
        validate_reassignment_runtime_admission(task_id)
        review_exception = _coordinator_review_independence_exception(owner, reviewer, task)
        old_generation = task_assignment_generation(task)
        if reviewer_authored_head_hold(task):
            if reviewer == old_reviewer:
                raise SystemExit(f"Cannot reassign task {task_id}: {task['next']}")
            task.pop("waiting_for")
        task["owner"] = assignment.new_owner
        task["reviewer"] = assignment.new_reviewer
        task["generation"] = old_generation + 1
        if title:
            task["title"] = title
        if summary_zh:
            task["summary_zh"] = summary_zh
        if metadata:
            task.update(metadata)
        # Reassignment creates a new delivery generation. The audit log keeps
        # the prior reopen lineage, while its generation-bound queue outbox row
        # must not survive and fail closed against the replacement.
        task.pop(REVIEW_REQUEUE_INTENT_KEY, None)
        task["last_update"] = timestamp
        task["next"] = assignment_next or "Ownership updated"

    agent = get_agent(state, owner)
    if os.environ.get("TASK_BRANCH"):
        agent["branch"] = os.environ["TASK_BRANCH"]

    event = {
            "ts": timestamp,
            "agent": current_actor(),
            "type": "task_reassigned" if old_owner or old_reviewer else "assign",
            "task_id": task_id,
            "message": f"Assigned {task_id} to {owner} with reviewer {reviewer}",
        }
    if old_owner or old_reviewer:
        event = task_machine.build_assignment_activity_event(
            task_id=task_id,
            timestamp=timestamp,
            assignment=assignment,
            old_generation=old_generation,
            new_generation=task["generation"],
        )
        event["reason"] = assignment_reason
    else:
        # A first-ever assignment (no prior owner/reviewer to reassign from) is
        # structurally distinct from a reassignment, but a `done` closeout still
        # needs to verify it the same way when a commit's Reviewer trailer was
        # written before this event landed. Carry the same old/new fields a
        # task_reassigned event carries so that verification never has to parse
        # the free-text `message`.
        event["old_owner"] = ""
        event["new_owner"] = owner
        event["old_reviewer"] = ""
        event["new_reviewer"] = reviewer
    if review_exception is not None:
        event["review_independence_exception"] = review_exception
    event.update(local_human_ops_audit_fields())
    append_log(event)


def apply_task_lifecycle_transition(
    task: dict[str, Any], action: str
) -> task_machine.TaskState:
    """Apply the target returned by the sole canonical lifecycle authority."""

    try:
        target = task_machine.transition(task.get("status"), action)
    except task_machine.TransitionError as exc:
        raise SystemExit(
            f"Task {task.get('id') or '?'} cannot {action}: {exc}"
        ) from exc
    task["status"] = target.value
    task.pop("failure_streak", None)
    return target


def command_start(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: start <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can start {task_id}")
    timestamp = iso_now()
    apply_task_lifecycle_transition(task, "start")
    task["last_update"] = timestamp
    task["next"] = message
    mark_handoffs_done_for_actor(state, task_id, actor)
    mark_blockers_resolved(state, task_id)
    append_log({"ts": timestamp, "agent": actor, "type": "start", "task_id": task_id, "message": message})


def command_progress(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: progress <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can progress {task_id}")
    timestamp = iso_now()
    apply_task_lifecycle_transition(task, "progress")
    task["last_update"] = timestamp
    task["next"] = message
    mark_handoffs_done_for_actor(state, task_id, actor)
    append_log({"ts": timestamp, "agent": actor, "type": "progress", "task_id": task_id, "message": message})


def command_note(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: note <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    timestamp = iso_now()
    task["last_update"] = timestamp
    # A note remains auditable without erasing the operator's assignment
    # instructions or the identity of the hold that assign must release.
    if not reviewer_authored_head_hold(task):
        task["next"] = message
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "note",
            "task_id": task_id,
            "message": message,
            **local_human_ops_audit_fields(),
        }
    )


def command_set_brief(state: dict[str, Any], args: list[str]) -> None:
    """Explicitly replace a task's immutable creation brief under coordinator authority."""

    if len(args) >= 2:
        task_id = args[0]
        raw_brief = args[1]
        reason = args[2].strip() if len(args) > 2 else os.environ.get("TASK_BRIEF_REASON", "").strip()
    elif len(args) == 1 and os.environ.get("TASK_BRIEF") is not None:
        task_id = args[0]
        raw_brief = os.environ.get("TASK_BRIEF", "")
        reason = os.environ.get("TASK_BRIEF_REASON", "").strip()
    else:
        raise SystemExit("Usage: set-brief <task-id> <brief> [reason]")

    if current_actor() != "Human/Ops":
        raise SystemExit("Only Human/Ops can replace a task brief")

    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if (
        is_terminal_task(task)
        or has_terminal_fact(state, task_id)
        or load_archived_snapshot(task_id) is not None
    ):
        raise SystemExit(
            f"Cannot replace brief for task {task_id}: task is already terminal/archived"
        )

    new_brief = validate_task_brief(raw_brief)
    previous_brief = task.get("brief")
    timestamp = iso_now()
    task["brief"] = new_brief
    task["last_update"] = timestamp
    append_log(
        {
            "ts": timestamp,
            "agent": "Human/Ops",
            "type": "brief_replaced",
            "task_id": task_id,
            "message": reason or f"Replaced brief for {task_id}",
            "previous_brief_sha256": (
                hashlib.sha256(previous_brief.encode("utf-8")).hexdigest()
                if isinstance(previous_brief, str) and previous_brief
                else None
            ),
            "brief_sha256": hashlib.sha256(new_brief.encode("utf-8")).hexdigest(),
            "previous_brief_bytes": (
                len(previous_brief.encode("utf-8"))
                if isinstance(previous_brief, str)
                else 0
            ),
            "brief_bytes": len(new_brief.encode("utf-8")),
            **local_human_ops_audit_fields(),
        }
    )


def _is_open_task_row(task: Any) -> bool:
    if not isinstance(task, Mapping):
        return False
    status = str(task.get("status") or "").strip().lower()
    return status not in {"done", "superseded", "supersede", "cancelled", "canceled"}


def _compile_task_id_scan_regex(task_ids: set[str]) -> re.Pattern[bytes]:
    encoded = [
        re.escape(json.dumps(tid, ensure_ascii=False).encode("utf-8"))
        for tid in sorted(task_ids)
    ]
    return re.compile(b'"id"\\s*:\\s*(' + b"|".join(encoded) + b")")


def _extract_event_task_rows(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    delta = event.get("delta")
    if isinstance(delta, Mapping):
        tasks_delta = delta.get("tasks")
        if isinstance(tasks_delta, Mapping):
            upserts = tasks_delta.get("upsert")
            if isinstance(upserts, list):
                rows.extend(row for row in upserts if isinstance(row, dict))
        ops = delta.get("ops")
        if isinstance(ops, list):
            for op in ops:
                if (
                    isinstance(op, Mapping)
                    and op.get("op") == "set"
                    and op.get("path") == ["tasks"]
                    and isinstance(op.get("value"), list)
                ):
                    rows.extend(row for row in op["value"] if isinstance(row, dict))
    if not rows:
        embedded_state = event.get("state")
        if isinstance(embedded_state, Mapping) and isinstance(embedded_state.get("tasks"), list):
            rows.extend(row for row in embedded_state["tasks"] if isinstance(row, dict))
    return rows


def _scan_event_log_for_first_task_rows(
    event_path: Path,
    target_ids: set[str],
    *,
    start_offset: int = 0,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Stream the V2 task-state event log to find each target task's first recorded row."""

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(event_path, flags)
    except OSError as exc:
        raise SystemExit(f"Unable to read task-state event log {event_path}: {exc}") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise SystemExit(f"Task-state event log must be a regular file: {event_path}")
        file_size = int(info.st_size)
        if not target_ids or start_offset >= file_size:
            return {}, file_size
        remaining = set(target_ids)
        pattern = _compile_task_id_scan_regex(remaining)
        first_seen: dict[str, dict[str, Any]] = {}
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            if start_offset > 0:
                stream.seek(start_offset)
            for raw_line in stream:
                if not remaining:
                    break
                if not raw_line.strip():
                    continue
                hits: set[str] = set()
                for match in pattern.finditer(raw_line):
                    try:
                        matched_id = json.loads(match.group(1).decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if matched_id in remaining:
                        hits.add(matched_id)
                if not hits:
                    continue
                try:
                    event = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise SystemExit(
                        f"Task-state event log contains malformed JSON: {exc}"
                    ) from exc
                if not isinstance(event, Mapping):
                    continue
                found_here = False
                for row in _extract_event_task_rows(event):
                    row_id = str(row.get("id") or "").strip()
                    if row_id in remaining:
                        first_seen[row_id] = {
                            "sequence": event.get("sequence"),
                            "committed_at": event.get("committed_at"),
                            "source": event.get("source"),
                            "status": row.get("status"),
                            "generation": row.get("generation"),
                            "next": row.get("next"),
                        }
                        remaining.remove(row_id)
                        found_here = True
                if found_here and remaining:
                    pattern = _compile_task_id_scan_regex(remaining)
        return first_seen, file_size
    finally:
        os.close(descriptor)


def _evaluate_brief_recovery_for_state(
    state: Mapping[str, Any],
    first_seen: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Classify every open task for brief recovery without mutating state."""

    recoverable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    recovered_texts: dict[str, str] = {}

    open_tasks = [
        task
        for task in (state.get("tasks") or [])
        if _is_open_task_row(task) and str(task.get("id") or "").strip()
    ]
    for task in sorted(open_tasks, key=lambda row: str(row.get("id") or "")):
        task_id = str(task.get("id") or "").strip()
        existing_brief = task.get("brief")
        if isinstance(existing_brief, str) and existing_brief.strip():
            skipped.append({"task_id": task_id, "reason": "already_has_brief"})
            continue
        if pending_review_decision_intent(task) is not None:
            skipped.append(
                {"task_id": task_id, "reason": "pending_review_decision_intent"}
            )
            continue
        if task.get("archive_collision_disposition") is not None:
            skipped.append({"task_id": task_id, "reason": "archive_collision_fence"})
            continue

        record = first_seen.get(task_id)
        if record is None:
            skipped.append({"task_id": task_id, "reason": "not_found_in_event_log"})
            continue

        first_status = str(record.get("status") or "").strip().lower()
        first_generation = record.get("generation")
        raw_next = record.get("next")
        next_text = raw_next.strip() if isinstance(raw_next, str) else ""

        if first_status != "todo" or first_generation not in (None, 1):
            skipped.append(
                {
                    "task_id": task_id,
                    "reason": "first_event_not_creation",
                    "creation_sequence": record.get("sequence"),
                }
            )
            continue
        if not next_text or next_text == DEFAULT_ASSIGNMENT_NEXT:
            skipped.append(
                {
                    "task_id": task_id,
                    "reason": "default_placeholder",
                    "creation_sequence": record.get("sequence"),
                }
            )
            continue
        if next_text in NON_CREATION_NEXT_EXACT or next_text.startswith(
            NON_CREATION_NEXT_PREFIXES
        ):
            skipped.append(
                {
                    "task_id": task_id,
                    "reason": "first_event_not_creation",
                    "creation_sequence": record.get("sequence"),
                }
            )
            continue
        byte_len = len(next_text.encode("utf-8"))
        if byte_len > TASK_BRIEF_MAX_BYTES:
            skipped.append(
                {
                    "task_id": task_id,
                    "reason": "exceeds_brief_size_cap",
                    "creation_sequence": record.get("sequence"),
                    "brief_bytes": byte_len,
                }
            )
            continue

        current_next = str(task.get("next") or "").strip()
        recovered_texts[task_id] = next_text
        recoverable.append(
            {
                "task_id": task_id,
                "creation_sequence": record.get("sequence"),
                "creation_committed_at": record.get("committed_at"),
                "brief_bytes": byte_len,
                "brief_sha256": hashlib.sha256(next_text.encode("utf-8")).hexdigest(),
                "next_changed": current_next != next_text,
            }
        )

    return recoverable, skipped, recovered_texts


def _brief_recovery_report(
    *,
    mode: str,
    event_path: Path,
    recoverable: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    applied_count: int,
    committed: bool,
) -> dict[str, Any]:
    skipped_by_reason: dict[str, int] = {}
    for item in skipped:
        reason = str(item.get("reason") or "unknown")
        skipped_by_reason[reason] = skipped_by_reason.get(reason, 0) + 1
    return {
        "mode": mode,
        "event_log": str(event_path),
        "open_task_count": len(recoverable) + len(skipped),
        "recoverable_count": len(recoverable),
        "applied_count": applied_count,
        "committed": committed,
        "skipped_count": len(skipped),
        "skipped_by_reason": dict(sorted(skipped_by_reason.items())),
        "recoverable": recoverable,
        "skipped": skipped,
    }


def run_recover_briefs(args: list[str]) -> int:
    """Restore open tasks' `brief` from their first creation `next` in the TaskStore journal."""

    if args == []:
        apply_changes = False
    elif args == ["--apply"]:
        apply_changes = True
    else:
        raise SystemExit("Usage: recover-briefs [--apply]")

    store_mode = str(os.environ.get(TASK_STATE_STORE_MODE_ENV) or "").strip().lower()
    if apply_changes:
        if (
            current_actor() != "Human/Ops"
            or not local_human_ops_requested()
            or any(str(os.environ.get(key) or "").strip() for key in AUTO_WORKER_ENV_MARKERS)
        ):
            raise SystemExit(
                "recover-briefs --apply requires explicit local Human/Ops, never a worker"
            )
        if store_mode != "authoritative":
            raise SystemExit("recover-briefs --apply requires authoritative TaskStore mode")

    event_path = _task_state_event_path(store_mode or "authoritative")

    if not apply_changes:
        try:
            with canonical_task_state_lock(shared=True, nonblocking=True):
                state = load_state()
                pending_planes = [
                    key
                    for key in (
                        STATUS_ARCHIVE_OUTBOX_KEY,
                        STATUS_ACTIVITY_OUTBOX_KEY,
                    )
                    if state.get(key) not in (None, {}, [])
                ]
                if pending_planes:
                    raise ActivityAuditInvariantError(
                        "canonical status recovery is pending",
                        invariant="status_recovery_pending",
                        evidence={"pending_planes": pending_planes},
                    )
                snapshot_state = deepcopy(state)
        except BlockingIOError:
            _emit_fail_closed(
                ActivityAuditInvariantError(
                    "canonical task-state lock is busy",
                    invariant="status_task_lock_busy",
                    evidence={
                        "command": "recover-briefs",
                        "lock_path": str(canonical_task_state_lock_path(STATUS_FILE)),
                    },
                )
            )
            return 75
        except ActivityAuditInvariantError as exc:
            _emit_fail_closed(exc)
            return 2

        target_ids = {
            str(task.get("id") or "").strip()
            for task in (snapshot_state.get("tasks") or [])
            if _is_open_task_row(task)
            and str(task.get("id") or "").strip()
            and not (isinstance(task.get("brief"), str) and task["brief"].strip())
            and pending_review_decision_intent(task) is None
            and task.get("archive_collision_disposition") is None
        }
        first_seen, _ = _scan_event_log_for_first_task_rows(event_path, target_ids)
        recoverable, skipped, _ = _evaluate_brief_recovery_for_state(
            snapshot_state, first_seen
        )
        report = _brief_recovery_report(
            mode="dry_run",
            event_path=event_path,
            recoverable=recoverable,
            skipped=skipped,
            applied_count=0,
            committed=False,
        )
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
        return 0

    # Pre-scan the immutable journal prefix outside the exclusive write lock so
    # multi-gigabyte journals do not stall active workers during recovery.
    with canonical_task_state_lock(shared=True):
        prescan_state = load_state()
        prescan_targets = {
            str(task.get("id") or "").strip()
            for task in (prescan_state.get("tasks") or [])
            if _is_open_task_row(task)
            and str(task.get("id") or "").strip()
            and not (isinstance(task.get("brief"), str) and task["brief"].strip())
            and pending_review_decision_intent(task) is None
            and task.get("archive_collision_disposition") is None
        }
    first_seen, scanned_bytes = _scan_event_log_for_first_task_rows(
        event_path, prescan_targets
    )

    config = load_config()
    committed_state: dict[str, Any] | None = None
    applied_ids: list[str] = []
    with runtime_state_lock(config, shared=True):
        with canonical_task_state_lock(shared=False):
            validate_active_status_command_lease("recover-briefs", args)
            with authoritative_task_state_transaction():
                state = load_state()
                recover_status_archive_outbox(state)
                recover_status_activity_outbox(state)
                missing_targets = {
                    str(task.get("id") or "").strip()
                    for task in (state.get("tasks") or [])
                    if _is_open_task_row(task)
                    and str(task.get("id") or "").strip()
                    and not (isinstance(task.get("brief"), str) and task["brief"].strip())
                    and pending_review_decision_intent(task) is None
                    and task.get("archive_collision_disposition") is None
                    and str(task.get("id") or "").strip() not in first_seen
                }
                if missing_targets:
                    tail_seen, _ = _scan_event_log_for_first_task_rows(
                        event_path, missing_targets, start_offset=scanned_bytes
                    )
                    first_seen.update(tail_seen)
                recoverable, skipped, recovered_texts = _evaluate_brief_recovery_for_state(
                    state, first_seen
                )
                if recovered_texts:
                    timestamp = iso_now()
                    with buffer_activity_events():
                        for task in state.get("tasks", []):
                            task_id = str(task.get("id") or "").strip()
                            if task_id in recovered_texts:
                                task["brief"] = recovered_texts[task_id]
                                task["last_update"] = timestamp
                                applied_ids.append(task_id)
                        applied_ids.sort()
                        append_log(
                            {
                                "ts": timestamp,
                                "agent": "Human/Ops",
                                "type": "briefs_recovered",
                                "task_ids": applied_ids,
                                "applied_count": len(applied_ids),
                                "message": (
                                    f"Recovered creation brief for {len(applied_ids)} "
                                    "open task(s) from task-state event log"
                                ),
                                **local_human_ops_audit_fields(),
                            }
                        )
                        sync_all(state, refresh_views=False)
                    committed_state = deepcopy(state)

    if committed_state is not None:
        refresh_derived_status_views_if_current(committed_state)
    report = _brief_recovery_report(
        mode="applied",
        event_path=event_path,
        recoverable=recoverable,
        skipped=skipped,
        applied_count=len(applied_ids),
        committed=committed_state is not None,
    )
    print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


def command_milestone(state: dict[str, Any], args: list[str]) -> None:
    """Record a functional or hosted completion track without closing the task.

    A task can remain ``blocked`` on an external hosted proof while its
    independently verified functional track is complete.  Downstream tasks
    opt into that track through ``dependency_tracks``; ordinary ``depends_on``
    entries remain terminal dependencies for backward compatibility.
    """

    if len(args) < 4:
        raise SystemExit(
            "Usage: milestone <task-id> <functional|hosted> "
            "<pending|in_progress|done|external_wait> <message>"
        )
    task_id, track, status, message = (
        args[0],
        args[1].strip().lower(),
        args[2].strip().lower(),
        args[3],
    )
    if track not in {"functional", "hosted"}:
        raise SystemExit("Milestone track must be functional or hosted")
    if status not in {"pending", "in_progress", "done", "external_wait"}:
        raise SystemExit("Milestone status is invalid")
    actor = current_actor()
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if actor not in {
        canonical_agent_name(task.get("owner")),
        canonical_agent_name(task.get("reviewer")),
        "Human/Ops",
    }:
        raise SystemExit(
            f"Only the owner ({task.get('owner')}), reviewer ({task.get('reviewer')}), "
            f"or Human/Ops can update {track} for {task_id}"
        )
    evidence = parse_delimited_env("TASK_MILESTONE_EVIDENCE")
    if status == "done" and not evidence:
        raise SystemExit(
            "A done milestone requires TASK_MILESTONE_EVIDENCE with one or more "
            "repo-relative evidence paths or run references"
        )
    timestamp = iso_now()
    tracks = task.setdefault("completion_tracks", {})
    if not isinstance(tracks, dict):
        raise SystemExit(f"Task {task_id} completion_tracks is invalid")
    record = tracks.setdefault(track, {})
    if not isinstance(record, dict):
        raise SystemExit(f"Task {task_id} completion track {track} is invalid")
    record.update(
        {
            "status": status,
            "message": message,
            "updated_at": timestamp,
            "updated_by": actor,
        }
    )
    if evidence:
        record["evidence"] = evidence
    task["last_update"] = timestamp
    task["next"] = message
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "completion_milestone",
            "task_id": task_id,
            "track": track,
            "status": status,
            "message": message,
            **local_human_ops_audit_fields(),
        }
    )


def load_dependency_contract_batch(path: str) -> dict[str, Any]:
    """Read bounded command input, never a replacement task or watched inbox."""
    candidate = Path(path)
    if not candidate.is_absolute() or not candidate.is_file():
        raise SystemExit("dependency-contract requires an absolute regular JSON file")
    with candidate.open("rb") as stream:
        raw = stream.read(1_048_577)
    if len(raw) > 1_048_576:
        raise SystemExit("dependency-contract request exceeds 1 MiB")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        batch = json.loads(raw, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError) as exc:
        raise SystemExit(f"Invalid dependency-contract JSON: {exc}") from exc
    if not isinstance(batch, dict) or set(batch) != {"reason", "tasks"}:
        raise SystemExit("dependency-contract fields must be exactly reason and tasks")
    reason = batch["reason"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 4096:
        raise SystemExit("dependency-contract reason must be nonempty, at most 4096 characters")
    rows = batch["tasks"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise SystemExit("dependency-contract requires 1..32 task rows")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"task_id", "expected_sha256", "depends_on"}:
            raise SystemExit("dependency-contract row fields must be task_id, expected_sha256, depends_on")
        task_id = row["task_id"]
        if not isinstance(task_id, str) or not task_id or task_id != task_id.strip() or task_id in seen:
            raise SystemExit("dependency-contract task IDs must be nonempty and distinct")
        seen.add(task_id)
        if not isinstance(row["expected_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", row["expected_sha256"]):
            raise SystemExit("dependency-contract expected_sha256 must bind the complete task row")
        deps = row["depends_on"]
        if not isinstance(deps, list) or len(deps) > 256 or any(
            not isinstance(dep, str) or not dep or dep != dep.strip() or dep == task_id
            for dep in deps
        ) or len(set(deps)) != len(deps):
            raise SystemExit("dependency-contract dependencies must be distinct nonempty non-self IDs (at most 256)")
    return batch


class DependencyContractBusy(RuntimeError):
    """Existing dispatch/review authority must settle before a revision."""


def _dependency_contract_inactive_worktree_lease(
    task_id: str,
    task: Mapping[str, Any],
    lease: Mapping[str, Any],
    queue_events: Mapping[str, Any],
) -> None:
    """Raise unless a retained lease is provably inactive allocation metadata.

    Absence of an explicit active/released field is not proof by itself.
    Every correlated signal must independently agree the lease is inactive:
    the lease's own identity fields must be well-formed and self-consistent,
    the queue event it last touched must have settled to completed, and the
    task's own worker_recovery must already pass the existing settled/held
    recovery validator. Any missing, inconsistent, or malformed signal falls
    back to the unconditional rejection.
    """
    identity_fields = (
        "branch", "path", "status_root", "source_root", "repository_id",
        "base_ref", "base_sha", "last_used_at",
    )
    if lease.get("task_id") != task_id or lease.get("workspace_task_id") != task_id:
        raise DependencyContractBusy("affected task has a worktree lease")
    for key in identity_fields:
        value = lease.get(key)
        if not isinstance(value, str) or not value.strip():
            raise DependencyContractBusy("affected task has a worktree lease")
    event_id = lease.get("last_queue_event_id")
    event = queue_events.get(event_id) if isinstance(event_id, str) and event_id.strip() else None
    if not isinstance(event, Mapping) or event.get("status") != "completed":
        raise DependencyContractBusy("affected task has a worktree lease")
    # Delegate to the existing settled-recovery contract; its own busy
    # reasons already distinguish pending/reassigned/malformed recovery.
    _dependency_contract_validate_worker_recovery(task_id, task)


def _dependency_contract_runtime_fence(
    runtime: Mapping[str, Any], task_ids: set[str], tasks: Mapping[str, Mapping[str, Any]],
) -> None:
    settled = {"done", "completed", "failed", "cancelled", "canceled", "superseded", "skipped", "expired"}

    def records(value, label):
        if not isinstance(value, Mapping):
            raise DependencyContractBusy(f"runtime {label} is unavailable or malformed")
        for item in value.values():
            if not isinstance(item, Mapping):
                raise DependencyContractBusy(f"runtime {label} record is malformed")
            yield item

    for worker in records(runtime.get("workers"), "workers"):
        if worker.get("status") not in settled and not worker.get("task_id"):
            raise DependencyContractBusy("unattributable active worker")
        if worker.get("task_id") in task_ids and worker.get("status") not in settled:
            raise DependencyContractBusy(f"active worker for {worker.get('task_id')}")
    queue = runtime.get("queue")
    if not isinstance(queue, Mapping):
        raise DependencyContractBusy("runtime queue is malformed")
    for event in records(queue.get("events"), "queue.events"):
        intent = event.get("intent")
        if not isinstance(intent, Mapping):
            raise DependencyContractBusy("runtime queue intent is malformed")
        if event.get("status") not in settled and not intent.get("task_id"):
            raise DependencyContractBusy("unattributable queued intent")
        if (intent.get("task_id") in task_ids or event.get("task_id") in task_ids) and event.get("status") not in settled:
            raise DependencyContractBusy("affected task has a queued launch intent")
    queue_events = queue.get("events")
    worktrees = runtime.get("worker_worktrees", {})
    if not isinstance(worktrees, Mapping):
        raise DependencyContractBusy("runtime worktree leases are malformed")
    for lease in records(worktrees.get("leases", {}), "worktree leases"):
        lease_task_id = lease.get("task_id")
        if lease_task_id in task_ids:
            _dependency_contract_inactive_worktree_lease(
                lease_task_id, tasks.get(lease_task_id, {}), lease, queue_events,
            )
    supervisor = runtime.get("supervisor", {})
    if not isinstance(supervisor, Mapping):
        raise DependencyContractBusy("runtime supervisor is malformed")
    for reservation in records(supervisor.get("runtime_phase_reservations", {}), "phase reservations"):
        bound_ids = set()
        if reservation.get("task_id"):
            bound_ids.add(reservation["task_id"])
        for key in ("launch_intent", "launch_receipt"):
            launch = reservation.get(key)
            if launch is not None:
                if not isinstance(launch, Mapping) or not launch.get("task_id"):
                    raise DependencyContractBusy("unattributable off-lock launch reservation")
                bound_ids.add(launch["task_id"])
        # A phase can plan its next task after the current receipt. Its token
        # alone does not constrain the rest of the detached operation's scope.
        if not bound_ids or bound_ids & task_ids:
            raise DependencyContractBusy("affected or unattributable off-lock phase reservation")
        raise DependencyContractBusy("off-lock phase may still plan an affected task")


def _dependency_contract_reachability(tasks: Mapping[str, Mapping[str, Any]], *, terminal_only: bool) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    visiting: set[str] = set()

    def visit(task_id):
        if task_id in visiting:
            raise SystemExit(f"dependency-contract prospective graph cycle includes {task_id}")
        if task_id in result:
            return result[task_id]
        visiting.add(task_id)
        ancestors = set()
        task = tasks[task_id]
        for dep in task.get("depends_on") or []:
            if terminal_only and (task.get("dependency_tracks") or {}).get(dep) not in (None, "terminal"):
                continue
            ancestors.add(dep)
            if dep in tasks:
                ancestors.update(visit(dep))
        visiting.remove(task_id)
        result[task_id] = ancestors
        return ancestors

    for task_id in tasks:
        visit(task_id)
    return result


def _dependency_contract_validate_worker_recovery(
    task_id: str, task: Mapping[str, Any]
) -> None:
    recovery = task.get(WORKER_RECOVERY_TASK_KEY)
    if recovery in (None, {}, []):
        return
    if not isinstance(recovery, Mapping):
        raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
    receipt_id = recovery.get("receipt_id")
    if not isinstance(receipt_id, str) or not receipt_id.strip():
        raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
    status = recovery.get("status")
    if not isinstance(status, str) or status.strip() not in RECOGNIZED_WORKER_RECOVERY_STATUSES:
        raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
    status = status.strip()
    try:
        current_generation = task_assignment_generation(task)
    except (TypeError, ValueError, RuntimeError):
        raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
    required_generation_keys = {"task_generation", "fence_generation"}
    if status == "reassigned":
        required_generation_keys.add("replacement_generation")
    for req_key in required_generation_keys:
        if req_key not in recovery:
            raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
    all_gen_keys = {"task_generation", "fence_generation", "replacement_generation"}.union(
        k for k in recovery if "generation" in k
    )
    for gen_key in all_gen_keys:
        if gen_key not in recovery:
            continue
        raw_gen = recovery.get(gen_key)
        if gen_key in required_generation_keys:
            if isinstance(raw_gen, bool) or not isinstance(raw_gen, int):
                raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
            if raw_gen < 0 or raw_gen > current_generation:
                raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
        else:
            if raw_gen is not None:
                if isinstance(raw_gen, bool) or not isinstance(raw_gen, int):
                    raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
                if raw_gen < 0 or raw_gen > current_generation:
                    raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")
    if task_has_active_worker_recovery(task):
        raise DependencyContractBusy(f"{task_id} has pending {WORKER_RECOVERY_TASK_KEY}")


def _dependency_contract_validate_review_requeue(
    task_id: str,
    task: Mapping[str, Any],
    *,
    allow_pending_unschedulable: bool = False,
) -> bool:
    """Validate a reopen record and return whether its generation must move.

    A review reopen is normally materialized before the owner receives the
    queue event.  When that owner later records a real blocker, the completed
    outbox record is historical state rather than live dispatch authority.  A
    narrower race is possible when Human/Ops corrects an unsatisfied stale
    dependency after the reviewer has reopened the task but before the
    supervisor has materialized that reopen.  The runtime fence above proves
    there is no active worker, queue event, lease, or off-lock reservation in
    that case; carrying the pending intent to the new assignment generation
    preserves the existing outbox instead of stranding the owner or creating a
    second reopen mechanism.
    """
    record = task_review_requeue_record(task)
    if record is None:
        raise DependencyContractBusy(f"{task_id} has pending {REVIEW_REQUEUE_INTENT_KEY}")
    if record.get("status") == "materialized":
        if task.get("status") != "blocked":
            raise DependencyContractBusy(f"{task_id} has pending {REVIEW_REQUEUE_INTENT_KEY}")
        return False
    if (
        allow_pending_unschedulable
        and record.get("status") == "pending"
        and task.get("status") == "in_progress"
    ):
        return True
    raise DependencyContractBusy(f"{task_id} has pending {REVIEW_REQUEUE_INTENT_KEY}")



def revise_dependency_contracts(state: dict[str, Any], batch: Mapping[str, Any], runtime: Mapping[str, Any]) -> dict[str, Any]:
    """Validate detached prospective rows before one canonical/outbox commit."""
    if os.environ.get("AI_NAME") != "Human/Ops" or not local_human_ops_requested() or any(
        str(os.environ.get(key) or "").strip() for key in AUTO_WORKER_ENV_MARKERS
    ):
        raise SystemExit("dependency-contract requires explicit local Human/Ops, never a worker")
    tasks = {task["id"]: task for task in state["tasks"]}
    digest = task_mutation_cas_digest(batch)
    rows = batch["tasks"]
    ids = {row["task_id"] for row in rows}
    # An exact retry observes the last committed revision, even if dispatch
    # subsequently started. It cannot write, clear a fence, or advance an epoch.
    if all(
        task_id in tasks
        and (tasks[task_id].get("contract_revision") or {}).get("request_sha256") == digest
        and tasks[task_id].get("depends_on") == row["depends_on"]
        for row in rows for task_id in [row["task_id"]]
    ):
        return {"status": "replayed", "task_ids": sorted(ids), "request_sha256": digest}
    _dependency_contract_runtime_fence(runtime, ids, tasks)
    prospective = deepcopy(tasks)
    terminal_facts = state.get(TERMINAL_FACTS_KEY) or {}
    timestamp = iso_now()
    changes = []
    for row in rows:
        task_id = row["task_id"]
        task = tasks.get(task_id)
        if task is None or task_id in terminal_facts or is_terminal_task(task):
            raise SystemExit(f"dependency-contract requires admitted nonterminal task: {task_id}")
        if task_mutation_cas_digest(task) != row["expected_sha256"]:
            raise SystemExit(f"dependency-contract expected-state CAS failed: {task_id}")
        unschedulable_in_progress = False
        if task.get("status") == "in_progress":
            # Unschedulable in_progress: at least one current dependency is
            # unsatisfied/superseded. Runtime fence and pending-intent checks
            # still apply; a schedulable in_progress task stays busy.
            resolver = task_resolver(state)
            current_deps = task.get("depends_on")
            if not isinstance(current_deps, list) or all(
                dependency_is_satisfied(resolver, dep, task) for dep in current_deps
            ):
                raise DependencyContractBusy(f"{task_id} is in_progress with all dependencies satisfied")
            unschedulable_in_progress = True
        elif task.get("status") not in {"todo", "blocked"}:
            raise DependencyContractBusy(f"{task_id} is not pre-dispatch todo/blocked")
        carry_pending_review_requeue = False
        for field in ("review_decision_intent", "review_decision_intent_recovery", "review_decision_resume", "review_requeue_intent", "worker_recovery", "finalize_intent"):
            value = task.get(field)
            if value not in (None, {}, []):
                if field == "worker_recovery":
                    _dependency_contract_validate_worker_recovery(task_id, task)
                    continue
                if field == REVIEW_REQUEUE_INTENT_KEY:
                    carry_pending_review_requeue = _dependency_contract_validate_review_requeue(
                        task_id,
                        task,
                        allow_pending_unschedulable=unschedulable_in_progress,
                    )
                    continue
                raise DependencyContractBusy(f"{task_id} has pending {field}")
        bridge = task.get("dev_bridge")
        work_class = bridge.get("work_class") if isinstance(bridge, dict) else None
        # Editing dependencies does not grant execution authority. Local
        # operators may reconcile ordinary hosted work without minting grants.
        if work_class in {"security", "live"} or any(
            task.get(field) not in (None, {}, [], "") for field in (
                "artifact_conflict_guard", "catalog_task_contract_sha256", "proof_ownership",
            )
        ) or (work_class != "hosted" and any(
            task.get(field) not in (None, {}, [], "")
            for field in ("execution_authorization", "execution_authorization_policy")
        )):
            raise SystemExit(f"dependency-contract does not revise privileged/catalog authority: {task_id}")
        old_deps = task.get("depends_on")
        tracks = task.get("dependency_tracks", {})
        if not isinstance(old_deps, list) or not isinstance(tracks, dict) or any(
            key not in old_deps or value not in {"functional", "hosted", "terminal"}
            for key, value in tracks.items()
        ):
            raise SystemExit(f"invalid existing dependency contract: {task_id}")
        if old_deps == row["depends_on"]:
            raise SystemExit(f"dependency-contract row has no edge change: {task_id}")
        missing = [dep for dep in row["depends_on"] if dep not in tasks and dep not in terminal_facts]
        if missing:
            raise SystemExit(f"unresolved canonical dependencies for {task_id}: {missing}")
        revised = prospective[task_id]
        revised["depends_on"] = list(row["depends_on"])
        revised["dependency_tracks"] = {dep: track for dep, track in tracks.items() if dep in row["depends_on"]}
        revised_generation = task_assignment_generation(task) + 1
        revised["generation"] = revised_generation
        if carry_pending_review_requeue:
            carried_requeue = deepcopy(task[REVIEW_REQUEUE_INTENT_KEY])
            carried_requeue["task_generation"] = revised_generation
            revised[REVIEW_REQUEUE_INTENT_KEY] = carried_requeue
        change = {
            "task_id": task_id, "expected_sha256": row["expected_sha256"],
            "previous": {"depends_on": old_deps, "dependency_tracks": tracks, "generation": task_assignment_generation(task)},
            "current": {key: deepcopy(revised[key]) for key in ("depends_on", "dependency_tracks", "generation")},
        }
        if carry_pending_review_requeue:
            change["previous"]["review_requeue_task_generation"] = task[REVIEW_REQUEUE_INTENT_KEY]["task_generation"]
            change["current"]["review_requeue_task_generation"] = revised_generation
        revised["contract_revision"] = {
            "kind": "dependency_contract", "request_sha256": digest,
            "reason": batch["reason"], "updated_at": timestamp, "updated_by": "Human/Ops",
            **deepcopy(change),
        }
        revised["last_update"] = timestamp
        # Preserve next/status/waiting_for and all real hold messages verbatim.
        changes.append(change)
    _dependency_contract_reachability(prospective, terminal_only=False)
    before = _dependency_contract_reachability(tasks, terminal_only=True)
    after = _dependency_contract_reachability(prospective, terminal_only=True)
    active = [task_id for task_id, task in tasks.items() if not is_terminal_task(task)]
    scopes = {task_id: _normalized_task_artifact_scope(tasks[task_id]) for task_id in active}
    historical_unordered = []
    for index, left in enumerate(active):
        for right in active[index + 1:]:
            old_order = (right in before[left], left in before[right])
            new_order = (right in after[left], left in after[right])
            if any(old_order) and old_order == new_order:
                continue
            if not any(lrepo == rrepo and _artifact_paths_overlap(lpath, rpath)
                       for lrepo, lpath in scopes[left] for rrepo, rpath in scopes[right]):
                continue
            if not any(old_order):
                historical_unordered.append([left, right])
                continue
            if not any(new_order):
                raise SystemExit(f"dependency-contract would unserialize overlapping writers: {left}, {right}")
            if not {left, right} <= ids:
                raise SystemExit(f"dependency-contract writer reversal requires both rows: {left}, {right}")
    historical_missing = {
        task_id: [dep for dep in task.get("depends_on") or [] if dep not in tasks and dep not in terminal_facts]
        for task_id, task in tasks.items() if task_id not in ids
    }
    historical_missing = {key: value for key, value in historical_missing.items() if value}
    for task in state["tasks"]:
        if task["id"] in ids:
            task.update(prospective[task["id"]])
    append_log({
        "ts": timestamp, "agent": "Human/Ops", "type": "dependency_contract_revised",
        "task_ids": sorted(ids), "request_sha256": digest, "changes": changes,
        "message": batch["reason"], "command_runtime_sha": os.environ.get(STATUS_COMMAND_SHA_ENV),
        **local_human_ops_audit_fields(),
    })
    return {"status": "committed", "task_ids": sorted(ids), "request_sha256": digest,
            "historical_missing_dependencies": historical_missing,
            "historical_unordered_writers": historical_unordered}


def run_dependency_contract_batch(args: list[str]) -> int:
    if len(args) != 1:
        raise SystemExit("Usage: dependency-contract <absolute-request-path>")
    if os.environ.get("AI_NAME") != "Human/Ops" or not local_human_ops_requested() or any(
        str(os.environ.get(key) or "").strip() for key in AUTO_WORKER_ENV_MARKERS
    ):
        raise SystemExit("dependency-contract requires explicit local Human/Ops, never a worker")
    if os.environ.get(TASK_STATE_STORE_MODE_ENV) != "authoritative":
        raise SystemExit("dependency-contract requires authoritative TaskStore mode")
    batch = load_dependency_contract_batch(args[0])
    config = load_config()
    committed = None
    try:
        with runtime_state_lock(config, shared=True):
            # Read the existing canonical runtime source under its admission
            # lock. Projection normalization/pruning may hide malformed leases
            # or orphaned approval workers; neither proves absence of a launch.
            try:
                runtime = json.loads(read_regular_file_bytes(
                    _resolve_runtime_source_leaf(config, "state_file"),
                    source="dependency-contract runtime admission",
                ))
            except (OSError, ValueError) as exc:
                raise DependencyContractBusy(f"runtime admission snapshot unavailable: {exc}") from exc
            if not isinstance(runtime, Mapping) or runtime.get("version") != 2:
                raise DependencyContractBusy("runtime is not a V2 admission snapshot")
            with canonical_task_state_lock(shared=False):
                with authoritative_task_state_transaction():
                    state = load_state()
                    validate_active_status_command_lease("dependency-contract", args)
                    pending = state.get(STATUS_ACTIVITY_OUTBOX_KEY)
                    with buffer_activity_events() as events:
                        if pending not in (None, {}, []):
                            events.extend(deepcopy(_validate_status_activity_outbox(pending)["events"]))
                        result = revise_dependency_contracts(state, batch, runtime)
                        if result["status"] == "committed":
                            sync_all(state, refresh_views=False, defer_activity_recovery=True)
                            committed = deepcopy(state)
                    snapshot = _TASK_STATE_TRANSACTION_LOCAL.transaction.load_snapshot()
                    result["checkpoint"] = {key: snapshot.get(key) for key in ("event_count", "last_event_id", "state_sha256")}
                    result["tasks"] = [deepcopy(get_task(snapshot["state"], task_id)) for task_id in result["task_ids"]]
    except DependencyContractBusy as exc:
        print(json.dumps({"status": "busy", "reason": str(exc)}))
        return 75
    if committed is not None:
        refresh_derived_status_views_if_current(committed)
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))
    return 0


def command_dependency_track(state: dict[str, Any], args: list[str]) -> None:
    """Apply one audited dependency-track contract revision to an active task."""

    if len(args) < 4:
        raise SystemExit(
            "Usage: dependency-track <task-id> <dependency-id> "
            "<functional|hosted|terminal> <reason>"
        )
    task_id, dependency_id, track, reason = (
        args[0],
        args[1],
        args[2].strip().lower(),
        args[3],
    )
    if current_actor() != "Human/Ops":
        raise SystemExit("Only Human/Ops can revise dependency tracks")
    if track not in {"functional", "hosted", "terminal"}:
        raise SystemExit("Dependency track must be functional, hosted, or terminal")
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if dependency_id not in list(task.get("depends_on") or []):
        raise SystemExit(
            f"Dependency {dependency_id} is not declared by task {task_id}"
        )
    if str(task.get("status") or "").lower() in {
        "in_progress",
        "review",
        "review_approved",
    }:
        raise SystemExit(
            f"Task {task_id} is active in lifecycle state {task.get('status')}; "
            "revise dependency tracks before dispatch"
        )
    timestamp = iso_now()
    tracks = task.setdefault("dependency_tracks", {})
    if not isinstance(tracks, dict):
        raise SystemExit(f"Task {task_id} dependency_tracks is invalid")
    previous = tracks.get(dependency_id)
    if track == "terminal":
        # ``dependency_tracks`` stores named milestone overrides only.  An
        # absent entry is the canonical terminal-task dependency contract, so
        # restoring that contract removes the override instead of persisting
        # a third value that older readers would reject.
        tracks.pop(dependency_id, None)
    else:
        tracks[dependency_id] = track
    task["contract_revision"] = {
        "kind": "dependency_track",
        "dependency_id": dependency_id,
        "previous": previous,
        "current": track,
        "reason": reason,
        "updated_at": timestamp,
        "updated_by": "Human/Ops",
    }
    task["last_update"] = timestamp
    task["next"] = reason
    append_log(
        {
            "ts": timestamp,
            "agent": "Human/Ops",
            "type": "dependency_track_revised",
            "task_id": task_id,
            "dependency_id": dependency_id,
            "previous": previous,
            "track": track,
            "message": reason,
            **local_human_ops_audit_fields(),
        }
    )


def command_execution_resource(state: dict[str, Any], args: list[str]) -> None:
    """Apply one audited execution-resource contract revision to a non-active task."""

    if len(args) < 4:
        raise SystemExit(
            "Usage: execution-resource <task-id> <add|remove> "
            "<resource> <reason>"
        )
    task_id, action, resource, reason = (
        args[0],
        args[1].strip().lower(),
        args[2].strip().lower(),
        args[3],
    )
    if current_actor() != "Human/Ops":
        raise SystemExit("Only Human/Ops can revise execution resources")
    if action not in {"add", "remove"}:
        raise SystemExit("Action must be add or remove")
    if not resource or resource not in ALLOWLISTED_EXECUTION_RESOURCES:
        raise SystemExit(
            "Task execution resources must use allowlisted execution resources: "
            + ", ".join(sorted(ALLOWLISTED_EXECUTION_RESOURCES))
        )
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    status = str(task.get("status") or "").lower()
    if has_terminal_fact(state, task_id) or status in {"done", "superseded"}:
        raise SystemExit(
            f"Task {task_id} is terminal in lifecycle state {task.get('status')}; "
            "cannot revise execution resources"
        )
    if status in {
        "in_progress",
        "review",
        "review_approved",
    }:
        raise SystemExit(
            f"Task {task_id} is active in lifecycle state {task.get('status')}; "
            "revise execution resources before dispatch"
        )
    if status not in {"todo", "blocked"}:
        raise SystemExit(
            f"Task {task_id} is in non-pre-dispatch lifecycle state {task.get('status')!r}; "
            "execution resources can only be revised in pre-dispatch states todo or blocked"
        )
    timestamp = iso_now()
    try:
        current_resources = task_execution_resources(task)
    except ValueError as err:
        raise SystemExit(str(err))

    if action == "add":
        if resource in current_resources:
            normalized_resources = list(current_resources)
        else:
            normalized_resources = current_resources + [resource]
    else:
        normalized_resources = [r for r in current_resources if r != resource]

    task["execution_resources"] = normalized_resources
    task["contract_revision"] = {
        "kind": "execution_resource",
        "action": action,
        "resource": resource,
        "previous": current_resources,
        "current": normalized_resources,
        "reason": reason,
        "updated_at": timestamp,
        "updated_by": "Human/Ops",
    }
    task["last_update"] = timestamp
    task["next"] = reason
    append_log(
        {
            "ts": timestamp,
            "agent": "Human/Ops",
            "type": "execution_resource_revised",
            "task_id": task_id,
            "action": action,
            "resource": resource,
            "previous": current_resources,
            "current": normalized_resources,
            "message": reason,
            **local_human_ops_audit_fields(),
        }
    )


_EVIDENCE_MANIFEST_ARTIFACT_RE = re.compile(
    r"(?:^|:)docs/deployment/evidence/.+/evidence\.json$"
)


def _default_evidence_manifest_artifact(task_id: str) -> str:
    """Canonical fallback evidence-manifest path for a task with none declared."""

    return f"docs/deployment/evidence/{task_id}/evidence.json"


def _ensure_evidence_manifest_artifact(
    task_id: str, artifacts: list[str]
) -> list[str]:
    """Guarantee a new task's contract pre-authorizes an evidence-manifest path.

    Review admission requires a committed JSON evidence manifest, but a task's
    artifact contract is otherwise immutable once dispatched (see
    ``command_artifact_contract``): revision is only allowed while a task is
    still ``todo``/``blocked``, and a worker typically only discovers the
    missing path at handoff time, after dispatch. That gap forced most
    observed ``superseded`` tasks to be fully replaced by a corrected
    successor rather than simply amended in place. Pre-authorizing a default
    path at creation time removes the gap at its source.
    """

    if any(_EVIDENCE_MANIFEST_ARTIFACT_RE.search(item) for item in artifacts):
        return artifacts
    return [*artifacts, _default_evidence_manifest_artifact(task_id)]


def _normalize_contract_artifact(value: str) -> str:
    """Normalize one repository artifact without changing its repository marker."""

    raw = str(value or "").strip()
    if not raw:
        raise SystemExit("Artifact path must be a non-empty repository-relative path")

    prefix, separator, relative = raw.partition(":")
    if separator:
        if prefix not in {"pantheon", "execute-plans", "frontend-checkout"}:
            raise SystemExit(
                "Artifact repository prefix must be pantheon, execute-plans, "
                "or frontend-checkout"
            )
        raw_relative = relative
    else:
        raw_relative = raw

    normalized = _safe_repo_relative_path(
        raw_relative.rstrip("/"), label="artifact path"
    )
    rendered = normalized.as_posix()
    return f"{prefix}:{rendered}" if separator else rendered


def command_artifact_contract(state: dict[str, Any], args: list[str]) -> None:
    """Revise a pre-dispatch task's artifact contract under Human/Ops authority.

    Evidence manifests are part of a task's immutable review contract, but a
    worker may discover the need for one only after implementation.  This
    command provides the missing governed transition: it is restricted to
    ``todo``/``blocked`` rows, records an audited contract revision, and never
    edits a task that is already active in review or has a catalog conflict
    guard whose scope would become stale.
    """

    if len(args) < 4:
        raise SystemExit(
            "Usage: artifact-contract <task-id> <add|remove> <artifact> <reason>"
        )
    task_id, action, raw_artifact, reason = (
        args[0],
        args[1].strip().lower(),
        args[2],
        args[3],
    )
    if current_actor() != "Human/Ops":
        raise SystemExit("Only Human/Ops can revise task artifact contracts")
    if action not in {"add", "remove"}:
        raise SystemExit("Artifact contract action must be add or remove")
    if not str(reason or "").strip():
        raise SystemExit("Artifact contract revision reason is required")

    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    status = str(task.get("status") or "").strip().lower()
    if has_terminal_fact(state, task_id) or status in {"done", "superseded"}:
        raise SystemExit(
            f"Task {task_id} is terminal in lifecycle state {task.get('status')}"
        )
    if status in {"in_progress", "review", "review_approved"}:
        raise SystemExit(
            f"Task {task_id} is active in lifecycle state {task.get('status')}; "
            "revise artifacts before dispatch"
        )
    if status not in {"todo", "blocked"}:
        raise SystemExit(
            f"Task {task_id} is in non-pre-dispatch lifecycle state "
            f"{task.get('status')!r}; artifact contracts can only be revised "
            "in pre-dispatch states todo or blocked"
        )

    artifact = _normalize_contract_artifact(raw_artifact)
    current = task.get("artifacts")
    if current is None:
        current_artifacts: list[str] = []
    elif isinstance(current, list) and all(isinstance(item, str) for item in current):
        current_artifacts = [item.strip() for item in current if item.strip()]
    else:
        raise SystemExit(f"Task {task_id} artifacts must be a string list")

    if task.get("artifact_conflict_guard") is not None:
        raise SystemExit(
            f"Task {task_id} has an immutable artifact conflict guard; revise its "
            "catalog contract instead of changing artifact scope"
        )

    if action == "add":
        if artifact in current_artifacts:
            raise SystemExit(f"Task {task_id} already declares artifact {artifact}")
        candidate = deepcopy(task)
        candidate["artifacts"] = [*current_artifacts, artifact]
        enforce_artifact_conflict_admission(state, candidate)
        updated = candidate["artifacts"]
    else:
        if artifact not in current_artifacts:
            raise SystemExit(f"Task {task_id} does not declare artifact {artifact}")
        updated = [item for item in current_artifacts if item != artifact]

    timestamp = iso_now()
    task["artifacts"] = updated
    task["contract_revision"] = {
        "kind": "artifact_contract",
        "action": action,
        "artifact": artifact,
        "previous": current_artifacts,
        "current": updated,
        "reason": reason,
        "updated_at": timestamp,
        "updated_by": "Human/Ops",
    }
    task["last_update"] = timestamp
    task["next"] = reason
    append_log(
        {
            "ts": timestamp,
            "agent": "Human/Ops",
            "type": "artifact_contract_revised",
            "task_id": task_id,
            "action": action,
            "artifact": artifact,
            "previous": current_artifacts,
            "current": updated,
            "message": reason,
            **local_human_ops_audit_fields(),
        }
    )


def command_reopen(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: reopen <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        if has_terminal_fact(state, task_id) or load_archived_snapshot(task_id) is not None:
            raise SystemExit(
                f"Task {task_id} is terminal and cannot be reopened in place. Create a new follow-up task that references {task_id}."
            )
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if actor not in {owner, reviewer, "Human/Ops"}:
        raise SystemExit(
            f"Only the owner ({owner}), reviewer ({reviewer}), or Human/Ops can reopen {task_id}"
        )
    preflight = consume_external_mutation_preflight("reopen", task)
    github_review_bridge = dict(preflight.get(GITHUB_REVIEW_BRIDGE_KEY) or {})
    binding_mismatch = str(
        preflight.get(REVIEW_BINDING_MISMATCH_PREFLIGHT_KEY) or ""
    ).strip()
    timestamp = iso_now()
    task.pop(REVIEW_DECISION_INTENT_KEY, None)
    task.pop(REVIEW_DECISION_INTENT_RECOVERY_KEY, None)
    # Authorship holds expire with the frozen head. Identify them while
    # status and next still describe the review being reopened.
    preserve_hold = (
        actor != "Human/Ops"
        and task.get("waiting_for") == "Human/Ops"
        and not reviewer_authored_head_hold(task)
    )
    # A held todo has never started: use the existing START transition after
    # the operator-only preflight, then the same durable requeue intent below.
    apply_task_lifecycle_transition(task, "start" if task.get("status") == "todo" else "reopen")
    generation = max(1, int(task.get("generation", 1) or 1))
    landed = integration_receipt.parse_integration_receipt(task.get("integration_receipt"))
    if landed is not None and landed["task_generation"] == generation:
        generation += 1
    requeue_basis = {
        "schema_version": REVIEW_REQUEUE_INTENT_SCHEMA_VERSION,
        "task_id": task_id,
        "task_generation": generation,
        "owner": owner,
        "reviewer": reviewer,
        "reopened_at": timestamp,
        "reopened_by": actor,
        "reason": message,
    }
    requeue_intent = {
        **requeue_basis,
        # Timestamp/task content can repeat within one second after an earlier
        # reopen completes. A fresh cryptographic nonce prevents an old durable
        # queue row from becoming indistinguishable from this new intent.
        "intent_id": "review-requeue-" + os.urandom(32).hex(),
        "status": "pending",
    }
    # The canonical task row and its activity outbox are committed by the same
    # TaskStore transaction in ``main``.  The supervisor materializes this
    # immutable intent into the runtime queue with the intent id as its
    # idempotency key; a crash on either side can therefore replay safely.
    task[REVIEW_REQUEUE_INTENT_KEY] = deepcopy(requeue_intent)
    task["generation"], task["last_update"] = generation, timestamp
    task["next"] = message
    if not preserve_hold:
        task.pop("waiting_for", None)
    # A reviewer rejection returns the work to the owner.  A subsequent
    # handoff must freeze the new deliverable instead of reusing this head.
    task.pop(DELIVERY_BINDING_KEY, None)
    task.pop(APPROVAL_BINDING_KEY, None)
    task.pop("review_file", None)
    if github_review_bridge:
        task[GITHUB_REVIEW_BRIDGE_KEY] = dict(github_review_bridge)
    else:
        task.pop(GITHUB_REVIEW_BRIDGE_KEY, None)
    if not preserve_hold:
        mark_blockers_resolved(state, task_id)
    mark_handoffs_done(state, task_id)
    if actor == reviewer and owner and owner != reviewer:
        state.setdefault("handoffs", []).append(
            {
                "task_id": task_id,
                "from": reviewer,
                "to": owner,
                "message": message,
                "status": "pending",
                "created_at": timestamp,
            }
        )
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "reopen",
            "task_id": task_id,
            "message": message,
            REVIEW_REQUEUE_INTENT_KEY: deepcopy(requeue_intent),
            **local_human_ops_audit_fields(),
            **(
                {GITHUB_REVIEW_BRIDGE_KEY: dict(github_review_bridge)}
                if github_review_bridge
                else {}
            ),
            **(
                {REVIEW_BINDING_MISMATCH_PREFLIGHT_KEY: binding_mismatch}
                if binding_mismatch
                else {}
            ),
        }
    )


def command_resume_integration(state: dict[str, Any], args: list[str]) -> None:
    """Restore a blocked, exactly-reviewed PR to integration eligibility.

    ``reopen`` means the implementation is no longer accepted and therefore
    intentionally clears its frozen delivery binding. It must not be used for
    a transient failure in the serialized integrator itself: doing so loses a
    valid exact-head approval and creates an avoidable second review cycle.

    This recovery command is deliberately narrower. Only local Human/Ops can
    use it, only from ``blocked``, and only when the stored PR delivery,
    review, and GitHub bridge evidence still identify the same approved head.
    The auto-integrator independently re-reads the live PR, checks, and gate
    before it can merge anything.
    """

    if len(args) < 2:
        raise SystemExit("Usage: resume_integration <task-id> <message>")
    task_id, message = args[0], args[1]
    if current_actor() != "Human/Ops":
        raise SystemExit("Only local Human/Ops may resume a blocked reviewed integration")
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")

    validate_task_lifecycle_transition(task, "resume_integration")
    delivery = task.get(DELIVERY_BINDING_KEY)
    approval = task.get(APPROVAL_BINDING_KEY)
    if not isinstance(delivery, Mapping) or str(delivery.get("kind") or "") != "pull_request":
        raise SystemExit(
            f"{task_id} cannot resume integration without a pull-request delivery binding"
        )
    if not isinstance(approval, Mapping):
        raise SystemExit(
            f"{task_id} cannot resume integration without an exact review binding"
        )
    for field in ("pr", "head_sha", "head_branch", "base"):
        if str(delivery.get(field) or "").strip() != str(approval.get(field) or "").strip():
            raise SystemExit(
                f"{task_id} cannot resume integration: delivery and review {field} differ"
            )
    if not exact_head_acceptance_available(task, load_config()):
        raise SystemExit(
            f"{task_id} cannot resume integration without matching exact-head acceptance evidence"
        )

    # Reuse the merge gate's audit interpretation. Restoring a status must
    # not contradict an outstanding explicit rejection hidden by a later
    # environment blocker. No synthetic approval or audit rewrite is made.
    git_scripts = str(ROOT / "scripts" / "git")
    if git_scripts not in sys.path:
        sys.path.insert(0, git_scripts)
    import task_review_merge_gate as review_gate
    audit_approval = review_gate.load_approval_record(task_id, status_root=STATUS_ROOT)
    resume_error = review_gate.integration_resume_error(task, audit_approval)
    if resume_error:
        raise SystemExit(f"{task_id} cannot resume integration: {resume_error}")

    timestamp = iso_now()
    apply_task_lifecycle_transition(task, "resume_integration")
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("waiting_for", None)
    mark_blockers_resolved(state, task_id)
    ensure_review_finalize_handoff(
        state,
        task,
        from_agent=canonical_agent_name(task.get("reviewer")),
        timestamp=timestamp,
        message=message,
    )
    append_log(
        {
            "ts": timestamp,
            "agent": "Human/Ops",
            "type": "integration_resumed",
            "task_id": task_id,
            "message": message,
            **local_human_ops_audit_fields(),
        }
    )


def reject_stale_reviewer_trailer_at_handoff(
    task: Mapping[str, Any], binding: Mapping[str, Any]
) -> None:
    """Refuse a delivered head whose Reviewer trailer names a replaced reviewer.

    Only fires when an audited reassignment chain already carries the trailer's
    reviewer to the current reviewer; everything else is left to the existing
    done-time verification. Best effort on unavailable git/audit data.
    """

    head = str(binding.get("head_sha") or "").strip().lower()
    current = canonical_agent_name(task.get("reviewer"))
    if not APPROVAL_HEAD_SHA_RE.fullmatch(head) or not current:
        return
    try:
        repository_root = Path.cwd()
        body = run_git_command(
            ["show", "-s", "--format=%b", head],
            cwd=repository_root,
            required=False,
        )
    except OSError:
        return
    trailer = _commit_trailer_checker().parse_trailers(body).get("Reviewer")
    trailer_reviewer = canonical_agent_name(trailer) if trailer else ""
    if not trailer_reviewer or trailer_reviewer == current:
        return
    if trailer_reviewer not in KNOWN_AGENTS:
        return
    task_id = str(task.get("id") or "").strip()
    try:
        audited = _audited_reassignment_events(
            task_id, source="handoff reviewer trailer admission", unavailable_message=""
        )
        _walk_audited_role_chain(
            audited,
            role="reviewer",
            start=trailer_reviewer,
            end=current,
            failure_message="",
        )
    except SystemExit:
        return
    raise SystemExit(
        f"Cannot hand off {task_id}: commit {head} has `Reviewer: {trailer}` but an "
        f"audited reassignment replaced that reviewer; amend the commit so its "
        f"Reviewer trailer is `{current}` before review."
    )


def _task_commit_agents(
    task_id: str, binding: Mapping[str, Any], *, repository_root: Path | None = None,
) -> list[tuple[str, str, str]]:
    """Read (commit, LLM-Agent, committer time) for this exact task delivery."""
    head = str(binding.get("head_sha") or "").strip().lower()
    if not APPROVAL_HEAD_SHA_RE.fullmatch(head) or not task_id:
        return []
    base = str(binding.get("base_sha") or "").strip().lower()
    revisions = (
        ["--no-merges", f"{base}..{head}"]
        if APPROVAL_HEAD_SHA_RE.fullmatch(base) else ["-1", head]
    )
    # One local read per binding, including the timestamps needed by the
    # handoff audit. Git separates records with NUL, never a message newline.
    try:
        history = subprocess.run(
            ["git", "log", "--no-notes", "-z", "--format=%H%n%cI%n%b", *revisions, "--"],
            cwd=repository_root or Path.cwd(), capture_output=True, text=True,
            check=True, timeout=10 if repository_root else None,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        ).stdout
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return []
    checker = _commit_trailer_checker()
    result: list[tuple[str, str, str]] = []
    for record in history.split("\0"):
        if not record:
            continue
        sha, commit_ts, body = record.split("\n", 2)
        trailers = checker.parse_trailers(body.strip())
        if str(trailers.get("Task-ID") or "").strip() != task_id:
            continue
        found = str(trailers.get("LLM-Agent") or "").strip()
        if found:
            result.append((sha, found, commit_ts))
    return result


REVIEWER_AUTHORED_HEAD = "reviewer_authored_head"


def reviewer_authored_head_hold(task: Mapping[str, Any]) -> bool:
    return (
        task.get("status") == "review"
        and task.get("waiting_for") == "Human/Ops"
        and str(task.get("next") or "").startswith(REVIEWER_AUTHORED_HEAD + ":")
    )


def reviewer_authored_head_message(
    task: Mapping[str, Any], reviewer: str, *, config: dict[str, Any] | None = None,
) -> str:
    """Use the registered source checkout, independent of the command runtime."""
    if task.get("status") != "review" or not task_machine.delivery_binding_is_current(task):
        return ""
    binding = task[DELIVERY_BINDING_KEY]
    if binding["kind"] != "pull_request":
        return ""
    try:
        if config is None:
            config = load_config()
            # Human/Ops runs in the command checkout. Its template can point
            # at a state-only root instead of the supervisor's Git database.
            if local_human_ops_requested():
                live = json.loads(_live_supervisor_config_path().read_text(encoding="utf-8"))
                if isinstance(live, dict) and live.get("coordination"):
                    config = live
        source = repository_local_path(config, validate_task_repository_scope(config, task))
    except (OSError, ValueError, RuntimeError):
        return ""
    if source is None:
        return ""
    reviewer = canonical_agent_name(reviewer)
    commits = [
        sha for sha, agent, _ in _task_commit_agents(
            str(task["id"]), binding, repository_root=source
        )
        if canonical_agent_name(agent) == reviewer
    ]
    if not commits:
        return ""
    return (
        f"{REVIEWER_AUTHORED_HEAD}: {reviewer} authored {', '.join(commits)} "
        f"on head {binding['head_sha']}. Human/Ops must assign another reviewer."
    )


def reject_owner_trailer_mismatch_at_handoff(
    task: Mapping[str, Any], binding: Mapping[str, Any]
) -> None:
    """Refuse a delivered head whose task commits name an agent other than the owner.

    Reads only the commit messages of the delivered range (frozen base..head,
    or the head alone when the binding carries no base). A non-owner
    `LLM-Agent` trailer is tolerated only when the audited owner reassignment
    chain carries that agent to the current owner. Runs on the exact head the
    review will bind, so an amend is re-checked at the next handoff. Best
    effort on unavailable git data; done-time verification stays unchanged.
    """

    owner = canonical_agent_name(task.get("owner"))
    task_id = str(task.get("id") or "").strip()
    if not owner:
        return
    # The handoff holds the task lock. Reuse this task's audit for each commit.
    audit_cache: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}
    for sha, found, commit_ts in _task_commit_agents(task_id, binding):
        if canonical_agent_name(found) == owner:
            continue
        try:
            _verified_done_owner_reassignment(
                dict(task),
                commit_owner=found,
                current_owner=owner,
                commit_timestamp=commit_ts,
                audit_cache=audit_cache,
            )
        except SystemExit:
            raise SystemExit(
                f"Cannot hand off {task_id}: commit {sha} has `LLM-Agent: {found}` "
                f"but the task owner is {owner} and no audited task_reassigned "
                f"chain (following the commit time {commit_ts or 'unknown'}) explains "
                f"it; amend the commit so its LLM-Agent trailer is `{owner}` "
                f"before review."
            ) from None


def command_handoff(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 3:
        raise SystemExit("Usage: handoff <task-id> <to-agent> <message>")
    task_id, to_agent, message = args[0], canonical_agent_name(args[1]), args[2]
    actor = current_actor()
    ensure_agent(actor)
    ensure_agent(to_agent)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can hand off {task_id} for review")
    if task.get("reviewer") != to_agent:
        raise SystemExit(
            f"{task_id} handoff target must match the assigned reviewer ({task.get('reviewer')}); reassign reviewer first if needed"
        )
    preflight = consume_external_mutation_preflight("handoff", task)
    binding = dict(preflight.get(DELIVERY_BINDING_KEY) or {})
    manifest = binding.get("evidence_manifest")
    if binding.get("kind") == "pull_request" and (
        not isinstance(manifest, Mapping)
        or not str(manifest.get("path") or "").strip()
    ):
        raise SystemExit(f"{task_id} review admission returned no evidence manifest identity")
    reject_stale_reviewer_trailer_at_handoff(task, binding)
    reject_owner_trailer_mismatch_at_handoff(task, binding)
    timestamp = iso_now()
    apply_task_lifecycle_transition(task, "handoff")
    task.pop(REVIEW_REQUEUE_INTENT_KEY, None)
    task["last_update"] = timestamp
    task["next"] = message
    # One handoff starts one new review epoch. Never let an earlier approval,
    # bridge write, closeout, or crash-recovery intent compete with the newly
    # admitted delivery identity.
    for stale_key in (
        APPROVAL_BINDING_KEY,
        GITHUB_REVIEW_BRIDGE_KEY,
        OPERATOR_ACCEPTANCE_KEY,
        "review_file",
        "review_notes_zh",
        "protected_closeout_verdict",
        "delivery",
        "terminal_outcome",
        "review_requeue_intent",
        REVIEW_DECISION_INTENT_KEY,
    ):
        task.pop(stale_key, None)
    task[DELIVERY_BINDING_KEY] = deepcopy(binding)
    if isinstance(manifest, Mapping):
        task["review_file"] = str(manifest["path"])
    mark_handoffs_done_for_actor(state, task_id, actor)
    mark_blockers_resolved(state, task_id)
    state.setdefault("handoffs", []).append(
        {
            "task_id": task_id,
            "from": actor,
            "to": to_agent,
            "message": message,
            "status": "pending",
            "created_at": timestamp,
        }
    )
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "handoff",
            "task_id": task_id,
            "message": f"Handoff to {to_agent}: {message}",
            DELIVERY_BINDING_KEY: deepcopy(binding),
            **(
                {"review_file": str(manifest["path"])}
                if isinstance(manifest, Mapping)
                else {}
            ),
        }
    )


def validate_blocker_reason(
    state: dict[str, Any],
    task: Mapping[str, Any],
    args: list[str],
) -> None:
    """Validate dependency claims synchronously; never create a second scheduler.

    Dependency readiness already belongs to ``TaskResolver`` and dispatch
    admission.  A task that declares dependencies must therefore classify a
    blocker as either ``external`` or ``task_dependency <task-id>``.  The latter
    is checked against current canonical truth before any lifecycle mutation.
    The owner command records this checked dependency for later revalidation.
    """

    dependencies = [
        str(item or "").strip()
        for item in (task.get("depends_on") or [])
        if str(item or "").strip()
    ]
    if not args:
        if dependencies:
            raise SystemExit(
                "Tasks with declared dependencies must classify blockers as "
                "external or task_dependency <task-id>"
            )
        return

    reason_kind = str(args[0] or "").strip().lower()
    if reason_kind == "external":
        if len(args) != 1:
            raise SystemExit(
                "Usage: blocker <task-id> <message> <waiting-for> external"
            )
        return
    if reason_kind != "task_dependency" or len(args) != 2:
        raise SystemExit(
            "Usage: blocker <task-id> <message> <waiting-for> "
            "[external | task_dependency <task-id>]"
        )

    dependency_task_id = str(args[1] or "").strip()
    if dependency_task_id not in dependencies:
        raise SystemExit(
            f"{dependency_task_id or '(missing)'} is not a declared dependency of "
            f"{task.get('id') or '?'}"
        )
    resolver = task_resolver(state)
    dependency_status = resolver.dependency_status(dependency_task_id)
    if dependency_satisfied_for(task, dependency_task_id, resolver):
        raise SystemExit(
            f"{dependency_task_id} is already canonically satisfied "
            f"({dependency_status}); refusing to block {task.get('id') or '?'}"
        )


def command_blocker(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 3:
        raise SystemExit(
            "Usage: blocker <task-id> <message> <waiting-for> "
            "[external | task_dependency <task-id>]"
        )
    task_id, message, waiting_for = args[0], args[1], canonical_agent_name(args[2])
    actor = current_actor()
    ensure_agent(actor)
    ensure_agent(waiting_for)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can block {task_id}")
    validate_blocker_reason(state, task, args[3:])
    timestamp = iso_now()
    apply_task_lifecycle_transition(task, "block")
    task["waiting_for"] = waiting_for
    task["last_update"] = timestamp
    task["next"] = message
    mark_handoffs_done_for_actor(state, task_id, actor)
    blocker = {
        "task_id": task_id,
        "owner": actor,
        "waiting_for": waiting_for,
        "message": message,
        "status": "open",
        "created_at": timestamp,
    }
    if len(args) == 5 and args[3].strip().lower() == "task_dependency":
        blocker.update(
            blocker_kind="task_dependency", dependency_id=args[4].strip(),
            task_generation=task_assignment_generation(task),
        )
    state.setdefault("blockers", []).append(blocker)
    append_log({"ts": timestamp, "agent": actor, "type": "blocker", "task_id": task_id, "message": f"Blocked on {waiting_for}: {message}"})


def resume_dispatch_dependency(state: dict[str, Any], task_id: str) -> str:
    """Reopen one proved source dependency in Orchestrator's governed board transaction.

    No CLI alias or user-supplied verdict. The caller holds runtime(shared)
    then task(exclusive) through sync_all, just as for native assignment.
    """
    if current_actor() != "Orchestrator" or getattr(
        _TASK_STATE_TRANSACTION_LOCAL, "transaction", None
    ) is None:
        raise SystemExit("Dependency recovery requires an authoritative Orchestrator transaction")
    task = get_task(state, task_id)
    if (
        not task or has_terminal_fact(state, task_id) or pending_review_decision_intent(task)
        or reviewer_authored_head_hold(task) or task_has_active_worker_recovery(task)
    ):
        raise SystemExit("Cannot resume a terminal, recovering or review-bound task")
    for role in ("owner", "reviewer"):
        ensure_agent(task[role])
    config = load_config()
    wait = inspect_dispatch_wait(config, state, task)
    dep = wait["dependency_resume"]
    if not dep:
        raise SystemExit("No current, satisfied and exclusive dependency wait")
    validate_reassignment_runtime_admission(task_id)
    timestamp = iso_now()
    previous = task_assignment_generation(task)
    apply_task_lifecycle_transition(task, "reopen")
    task.pop("waiting_for")
    message = f"Canonical dependency {dep} satisfied. Resume the original development contract."
    task.update(generation=previous + 1, last_update=timestamp, next=message)
    mark_blockers_resolved(state, task_id)
    append_log({
        "ts": timestamp, "type": "dispatch_dependency_resumed", "task_id": task_id,
        "agent": current_actor(), "dependency_id": dep, "message": message,
        "old_generation": previous, "new_generation": previous + 1,
    })
    return dep


def _required_reconcile_env(name: str) -> str:
    value = str(os.environ.get(name) or "").strip()
    if not value:
        raise SystemExit(f"{name} is required for reconcile_merged_done")
    return value


def _validated_git_root(raw_root: str, *, label: str) -> Path:
    candidate = Path(os.path.expanduser(raw_root))
    if not candidate.is_absolute():
        raise SystemExit(f"{label} must be an absolute path")
    symlink_component = first_symlink_component(candidate)
    if symlink_component is not None:
        raise SystemExit(f"{label} cannot include a symlink component: {symlink_component}")
    root = candidate.resolve()
    if not root.is_dir() or git_toplevel(root) != root:
        raise SystemExit(f"{label} must be a git repository root: {root}")
    return root


def _merged_commit(
    repository_root: Path,
    raw_commit: str,
    target_ref: str,
    *,
    label: str,
) -> tuple[str, str]:
    commit = run_git_command(
        ["rev-parse", "--verify", f"{raw_commit}^{{commit}}"],
        cwd=repository_root,
        failure_message=f"Cannot reconcile task: {label} commit is unavailable.",
    )
    target_sha = run_git_command(
        ["rev-parse", "--verify", target_ref],
        cwd=repository_root,
        failure_message=f"Cannot reconcile task: {label} target ref {target_ref} is unavailable.",
    )
    if not git_command_succeeds(
        ["merge-base", "--is-ancestor", commit, target_ref],
        cwd=repository_root,
    ):
        raise SystemExit(
            f"Cannot reconcile task: {label} commit {commit} is not merged into {target_ref}."
        )
    return commit, target_sha


def _activity_events_across_sources(
    log_path: Path,
    *,
    source: str,
) -> Generator[dict[str, Any], None, None]:
    """Yield activity-log event dicts across live + archived sources, oldest first.

    Rotation moves the oldest lines out of the live tail into an immutable
    gzip archive once the log exceeds LOG_ROTATE_MAX_BYTES -- under normal
    fleet write volume that can happen within hours, not as some rare edge
    case. A governed check that needs to find one specific historical event
    (e.g. an audited task_reassigned row proving an owner/reviewer handoff)
    must not assume that event is still in the live tail: it has to walk the
    same disjoint, ordered live+archive source list
    activity_audit_source_paths_unlocked already validates, not just LOG_FILE.

    Malformed lines are not tolerated here, matching how every other reader of
    these canonical sources behaves: a source that will not parse strictly is
    an audit-integrity problem, and silently skipping it would let a tampered
    line drop a reassignment hop out of the chain.
    """

    for audit_source in activity_audit_source_paths_unlocked(log_path):
        if audit_source.suffix == ".gz":
            with gzip.open(audit_source, "rb") as handle:
                payload = handle.read()
        else:
            payload = read_regular_file_bytes(audit_source, source=source)
        for raw_line in payload.splitlines():
            if not raw_line.strip():
                continue
            event = strict_activity_json_loads(raw_line)
            if not isinstance(event, dict):
                continue
            if str(event.get("record_type") or "") == "pantheon.activity.lineage_head.v1":
                # Rotation lineage control row, not an activity event.
                continue
            yield event


def _audited_reassignment_events(
    task_id: str,
    *,
    source: str,
    unavailable_message: str,
) -> list[tuple[datetime, dict[str, Any]]]:
    """Return canonical audited `task_reassigned` events for a task, oldest first.

    Events written by the supervisor and the local Human/Ops assignment command
    both qualify because they use the shared canonical assignment writer. Their
    actor-specific `event_id` is a digest over the event payload, so a
    hand-appended activity line cannot manufacture a reassignment hop. The
    narrative `task_reassigned` lines `write_activity_log` emits alongside them
    use `from_owner`/`to_owner` keys and carry no identity digest; they are
    skipped on purpose.

    The search spans the live tail *and* the rotated archives. Reading only
    LOG_FILE made a legitimate, audited reassignment vanish the moment routine
    rotation moved it out of the tail, which permanently stranded the task at
    `done`.
    """

    try:
        events = list(_activity_events_across_sources(LOG_FILE, source=source))
    except (FileNotFoundError, RuntimeError) as exc:
        raise SystemExit(unavailable_message) from exc

    audited: list[tuple[datetime, dict[str, Any]]] = []
    for event in events:
        validated = task_machine.validate_assignment_activity_event(event)
        if validated is None or validated.task_id != task_id or not validated.old_owner:
            continue
        event_timestamp = _parse_utc_timestamp(validated.timestamp)
        if event_timestamp is None:
            continue
        audited.append((event_timestamp, validated.as_dict()))
    audited.sort(key=lambda item: item[0])
    return audited


def _walk_audited_role_chain(
    audited: list[tuple[datetime, dict[str, Any]]],
    *,
    role: str,
    start: str,
    end: str,
    failure_message: str,
    not_before: datetime | None = None,
) -> list[tuple[datetime, dict[str, Any]]]:
    """Return the audited hops that carry `role` from `start` to `end`.

    Reassignment is routine and repeatable -- a provider runs out of quota and
    the supervisor hands the lane to a fallback -- so a role can legitimately
    move several times before closeout. The walk therefore accepts a chain of
    any length. What it will not accept is a gap: once the chain is anchored at
    `start`, every later audited hop for this role must continue it. An audited
    hop that starts somewhere else means the audit no longer explains the
    canonical row, and the caller must fail closed rather than guess.

    ``not_before`` is used by delivered-task closeout to exclude reassignment
    cycles that predate the commit being finalized; post-delivery continuity
    remains fully audited and fail-closed.
    """

    old_key = f"old_{role}"
    new_key = f"new_{role}"
    changes = [
        item
        for item in audited
        if not_before is None or item[0] >= not_before
        if canonical_agent_name(item[1].get(old_key))
        != canonical_agent_name(item[1].get(new_key))
    ]

    chain: list[tuple[datetime, dict[str, Any]]] = []
    cursor = ""
    for index, (event_timestamp, event) in enumerate(changes):
        old_value = canonical_agent_name(event.get(old_key))
        new_value = canonical_agent_name(event.get(new_key))
        if not chain:
            if old_value != start:
                # Audited history that predates the identity we start from.
                continue
        elif old_value != cursor:
            raise SystemExit(failure_message)
        if any(
            other_index != index and other_timestamp == event_timestamp
            for other_index, (other_timestamp, _) in enumerate(changes)
        ):
            raise SystemExit(
                f"Cannot verify {role} reassignment: audited {role} reassignment "
                "ordering is ambiguous."
            )
        chain.append((event_timestamp, event))
        cursor = new_value

    if not chain or cursor != end:
        raise SystemExit(failure_message)
    return chain


def _verified_reassignment_chain(
    task: dict[str, Any],
    *,
    role: str,  # "owner" or "reviewer"
    evidence_agent: str,
    current_agent: str,
) -> dict[str, Any]:
    """Prove an audited chain of reassignments carries `role` from the merged
    evidence identity to the canonical one."""

    task_id = str(task.get("id") or "").strip()
    failure_message = (
        f"Cannot reconcile task: merged evidence does not bind the canonical {role} metadata "
        "and no exact task_reassigned audit event chain explains the drift."
    )
    audited = _audited_reassignment_events(
        task_id,
        source=f"canonical {role} reassignment evidence",
        unavailable_message=(
            f"Cannot reconcile task: canonical {role} differs from merged evidence and "
            "the activity audit is unavailable."
        ),
    )
    chain = _walk_audited_role_chain(
        audited,
        role=role,
        start=canonical_agent_name(evidence_agent),
        end=canonical_agent_name(current_agent),
        failure_message=failure_message,
    )

    last_event = chain[-1][1]
    return {
        "event_id": str(last_event.get("event_id") or "").strip() or None,
        "ts": str(last_event.get("ts") or "").strip(),
        f"old_{role}": canonical_agent_name(evidence_agent),
        f"new_{role}": canonical_agent_name(current_agent),
        "hops": len(chain),
        "message": str(last_event.get("message") or "").strip(),
    }


def _coordinator_review_independence_exception(
    owner: str, reviewer: str, task: dict[str, Any],
) -> dict[str, Any] | None:
    """Use supervisor diagnostics without taking runtime_admission under task_state."""
    owner_family = agent_family(owner)
    if owner_family is None or owner_family != agent_family(reviewer):
        return None
    raw = os.environ.get("TASK_REVIEW_EXCEPTION_EVIDENCE", "")
    stated: dict[str, str] = {}
    for part in raw.split(";"):
        family, sep, reason = part.partition("=")
        if sep and family.strip() and reason.strip():
            stated[family.strip().casefold()] = reason.strip()
    if raw.strip() and not stated:
        raise SystemExit(
            "TASK_REVIEW_EXCEPTION_EVIDENCE must use family=reason;family=reason"
        )
    try:
        # Lazy policy backend: retain exactly the supervisor's health/eligibility
        # rules. Its evidence wrapper delegates to review_independence and reads
        # the atomic snapshot once, never the runtime admission lock.
        import supervisor

        evidence = supervisor._review_exception_capacity_evidence(
            load_config(), owner, reviewer, task
        )
    except Exception as exc:  # noqa: BLE001 - retain an auditable read failure
        evidence = {
            family: f"evidence_unavailable:{type(exc).__name__}"
            for family in set(AGENT_FAMILIES.values()) - {owner_family}
        }
    available = [reason.removeprefix("available:") for reason in evidence.values()
                 if reason.startswith("available:")]
    if available and not stated:
        raise SystemExit(
            f"Cannot assign task {task['id']}: same-family review has available "
            f"other-family agent(s): {', '.join(sorted(available))}. "
            "Choose a cross-family reviewer or state the exception with "
            'TASK_REVIEW_EXCEPTION_EVIDENCE="family=reason;family=reason".'
        )
    exception = build_review_independence_exception(
        owner=owner, reviewer=reviewer, capacity_evidence={**evidence, **stated}
    )
    exception["source"] = "caller" if stated else "runtime_snapshot"
    if stated:
        # Preserve the supplied evidence verbatim, including reasons longer than
        # the bounded per-family diagnostic excerpts.
        exception["stated_evidence"] = raw
    return exception


def _verified_reviewer_reassignment(
    task: dict[str, Any],
    *,
    evidence_reviewer: str,
    current_reviewer: str,
) -> dict[str, Any]:
    """Return the exact canonical reassignment chain that explains reviewer drift."""
    return _verified_reassignment_chain(
        task,
        role="reviewer",
        evidence_agent=evidence_reviewer,
        current_agent=current_reviewer,
    )


def _verified_owner_reassignment(
    task: dict[str, Any],
    *,
    evidence_owner: str,
    current_owner: str,
) -> dict[str, Any]:
    """Return the exact canonical reassignment chain that explains owner drift."""
    return _verified_reassignment_chain(
        task,
        role="owner",
        evidence_agent=evidence_owner,
        current_agent=current_owner,
    )


def _verified_done_owner_reassignment(
    task: dict[str, Any],
    *,
    commit_owner: str,
    current_owner: str,
    commit_timestamp: str,
    audit_cache: dict[str, list[tuple[datetime, dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """Prove that canonical audited reassignments explain owner drift at done.

    Owner reassignment is a normal, recurring event rather than an anomaly: a
    provider hits its quota or goes unreachable and the supervisor hands the
    lane to a fallback, often swapping the reviewer in the same event and more
    than once before the task closes out. Demanding a single hop with a frozen
    reviewer is what forced Human/Ops to hand-run `reconcile_merged_done` for
    every reassigned task, so walk the whole audited chain instead. The audit
    still has to account for the drift end to end -- this is a verification
    path, not a waiver.
    """

    task_id = str(task.get("id") or "").strip()
    reviewer = canonical_agent_name(task.get("reviewer"))
    delivered_at = _parse_utc_timestamp(commit_timestamp)
    if delivered_at is None:
        raise SystemExit(
            "Cannot finalize task: delivered commit timestamp is unavailable for "
            "owner reassignment ordering."
        )
    audited = audit_cache.get(task_id) if audit_cache is not None else None
    if audited is None:
        audited = _audited_reassignment_events(
            task_id,
            source="canonical done owner reassignment evidence",
            unavailable_message=(
                "Cannot finalize task: prior-owner LLM-Agent trailer requires an exact "
                "canonical audited task_reassigned event, but the activity audit is unavailable."
            ),
        )
        if audit_cache is not None:
            audit_cache[task_id] = audited
    owner_changes = [
        (event_timestamp, event)
        for event_timestamp, event in audited
        if canonical_agent_name(event.get("old_owner"))
        != canonical_agent_name(event.get("new_owner"))
    ]
    if not owner_changes:
        raise SystemExit(
            "Cannot finalize task: prior-owner LLM-Agent trailer requires an exact "
            "canonical audited task_reassigned event."
        )
    if not any(
        canonical_agent_name(event.get("old_owner"))
        != canonical_agent_name(event.get("new_owner"))
        for event_timestamp, event in audited
        if event_timestamp >= delivered_at
    ):
        raise SystemExit(
            "Cannot finalize task: audited owner reassignment must follow the delivered commit."
        )

    chain = _walk_audited_role_chain(
        audited,
        role="owner",
        start=canonical_agent_name(commit_owner),
        end=canonical_agent_name(current_owner),
        failure_message=(
            "Cannot finalize task: the latest audited owner reassignment chain does "
            "not bind the commit owner to the current owner."
        ),
        not_before=delivered_at,
    )

    # The supervisor picks a new owner/reviewer pair in one event, so the
    # reviewer in force when the owner chain opened must still reach the
    # canonical reviewer through the same audit. A reviewer that drifts with no
    # audited hop to explain it is exactly the forgery this gate exists to stop.
    reviewer_continuity_failure = (
        "Cannot finalize task: reviewer continuity is not explained by the audited "
        "reassignment chain."
    )
    chain_opened_at, first_event = chain[0]
    reviewer_at_chain_start = canonical_agent_name(first_event.get("old_reviewer"))
    reviewer_chain: list[tuple[datetime, dict[str, Any]]] = []
    if reviewer_at_chain_start != reviewer:
        reviewer_chain = _walk_audited_role_chain(
            audited,
            role="reviewer",
            start=reviewer_at_chain_start,
            end=reviewer,
            failure_message=reviewer_continuity_failure,
            not_before=chain_opened_at,
        )
    elif any(
        canonical_agent_name(event.get("old_reviewer"))
        != canonical_agent_name(event.get("new_reviewer"))
        for event_timestamp, event in audited
        if event_timestamp >= chain_opened_at
    ):
        raise SystemExit(reviewer_continuity_failure)

    last_event = chain[-1][1]
    return {
        "event_id": str(last_event.get("event_id")),
        "ts": str(last_event.get("ts")),
        "old_owner": canonical_agent_name(commit_owner),
        "new_owner": canonical_agent_name(current_owner),
        "hops": len(chain),
        "reviewer": reviewer,
        "message": str(last_event.get("message") or ""),
        "commit_timestamp": commit_timestamp,
        **({"reviewer_hops": len(reviewer_chain)} if reviewer_chain else {}),
    }


def _self_consistent_event_id_matches(event: Mapping[str, Any]) -> bool:
    """Verify the generic digest `append_log` stamps on an unbespoke event.

    `_activity_event()` sets `event_id` to `ai-status-event-<sha256 of the
    rest of the event>` whenever the caller does not supply one of its own --
    the scheme a plain `assign` event gets. Recomputing and comparing catches
    a hand-edited log line the same way the canonical task-machine validator
    does for reassignment audit events.
    """

    payload = {key: value for key, value in event.items() if key != "event_id"}
    expected = "ai-status-event-" + _canonical_json_sha256(payload)
    return str(event.get("event_id") or "") == expected


LEGACY_ASSIGN_MESSAGE_RE = re.compile(
    r"^Assigned (?P<task_id>\S+) to (?P<owner>\S+) with reviewer (?P<reviewer>\S+)$"
)


def _legacy_assign_event_new_reviewer(
    event: Mapping[str, Any], task_id: str
) -> str | None:
    """Recover new_reviewer from a pre-OPS-DONE-REVIEWER-ASSIGN-AUDIT-GAP-20260818
    assign event.

    command_assign did not always stamp old_reviewer/new_reviewer on a
    first-ever assignment; before that fix landed, the event carried only a
    free-text `message` in one exact, unchanging format (the single f-string
    command_assign has ever used to build it: "Assigned {task_id} to {owner}
    with reviewer {reviewer}"). Parsing that one known historical shape here
    is precise, not a heuristic -- and the caller still requires the event's
    digest to self-consistently match, so this trusts the same audited
    record the structured fields would have, just read differently.
    """

    match = LEGACY_ASSIGN_MESSAGE_RE.match(str(event.get("message") or ""))
    if match is None or match.group("task_id") != task_id:
        return None
    return match.group("reviewer")


def _audited_initial_reviewer_assignment(
    task_id: str,
    *,
    source: str,
    unavailable_message: str,
) -> tuple[datetime, dict[str, Any]] | None:
    """Return the task's audited first-ever reviewer assignment, if any.

    A commit's Reviewer trailer can only fail to name a real prior identity
    when the task itself had no reviewer yet -- there is no task_reassigned
    hop to walk in that case, only the `assign` event that first bound one.
    Trust mirrors `_audited_reassignment_events`: only an `assign` event from
    a privileged actor (`Orchestrator`, or the governed `Human/Ops`
    local-operator path) with an explicitly empty `old_reviewer` (proving it
    was genuinely the first assignment, not a later reassignment) and a
    self-consistent event digest qualifies. `new_reviewer` is read from the
    event's own structured field when present, or recovered from its
    `message` for a legacy pre-fix event that never had the field (see
    _legacy_assign_event_new_reviewer) -- both are verified against the same
    digest before being trusted.
    """

    try:
        events = list(_activity_events_across_sources(LOG_FILE, source=source))
    except (FileNotFoundError, RuntimeError) as exc:
        raise SystemExit(unavailable_message) from exc

    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for event in events:
        if (
            event.get("type") != "assign"
            or str(event.get("task_id") or "").strip() != task_id
            or event.get("agent") not in {"Orchestrator", "Human/Ops"}
            or event.get("old_reviewer")
            or not _self_consistent_event_id_matches(event)
        ):
            continue
        new_reviewer = event.get("new_reviewer") or _legacy_assign_event_new_reviewer(
            event, task_id
        )
        if not new_reviewer:
            continue
        event_timestamp = _parse_utc_timestamp(event.get("ts"))
        if event_timestamp is None:
            continue
        candidates.append((event_timestamp, {**event, "new_reviewer": new_reviewer}))
    candidates.sort(key=lambda item: item[0])
    return candidates[0] if candidates else None


def _verified_done_reviewer_reassignment(
    task: dict[str, Any],
    *,
    commit_reviewer: str,
    current_reviewer: str,
    commit_timestamp: str,
    delivered_head: str = "",
) -> dict[str, Any]:
    """Prove that canonical audited reassignments explain reviewer drift at done.

    When the reassignment precedes the delivered commit (the worker kept
    writing the replaced reviewer's name), the chain is accepted only if the
    canonical approval binding names exactly ``delivered_head`` while the task
    is review_approved (approval is only recordable by the current reviewer).

    A delivered commit whose `LLM-Agent` trailer went stale almost always has a
    stale `Reviewer` trailer too, because the supervisor reassigns the pair
    together. Failing that trailer outright left the owner with a merged
    delivery it could never finalize, so verify it against the same audit the
    owner trailer uses.

    A commit can also land while the task had no reviewer at all yet (the
    trailer then carries whatever free-text placeholder a worker wrote, e.g.
    "pending", not a real prior identity). There is no reassignment chain to
    walk from a placeholder, so that case is instead explained by the task's
    audited first-ever reviewer assignment.
    """

    task_id = str(task.get("id") or "").strip()
    delivered_at = _parse_utc_timestamp(commit_timestamp)
    if delivered_at is None:
        raise SystemExit(
            "Cannot finalize task: delivered commit timestamp is unavailable for "
            "reviewer reassignment ordering."
        )

    commit_reviewer_canonical = canonical_agent_name(commit_reviewer)
    if commit_reviewer_canonical not in KNOWN_AGENTS:
        first_assignment = _audited_initial_reviewer_assignment(
            task_id,
            source="canonical done reviewer reassignment evidence",
            unavailable_message=(
                "Cannot finalize task: prior-reviewer Reviewer trailer requires an "
                "audited first reviewer assignment event, but the activity audit is "
                "unavailable."
            ),
        )
        if (
            first_assignment is None
            or canonical_agent_name(first_assignment[1].get("new_reviewer"))
            != canonical_agent_name(current_reviewer)
            or first_assignment[0] < delivered_at
        ):
            raise SystemExit(
                "Cannot finalize task: no audited first reviewer assignment explains "
                "the commit's unset Reviewer trailer binding to the current reviewer."
            )
        event = first_assignment[1]
        return {
            "event_id": str(event.get("event_id")),
            "ts": str(event.get("ts")),
            "old_reviewer": "",
            "new_reviewer": canonical_agent_name(current_reviewer),
            "hops": 1,
            "owner": canonical_agent_name(task.get("owner")),
            "message": str(event.get("message") or ""),
            "commit_timestamp": commit_timestamp,
        }

    audited = _audited_reassignment_events(
        task_id,
        source="canonical done reviewer reassignment evidence",
        unavailable_message=(
            "Cannot finalize task: prior-reviewer Reviewer trailer requires an exact "
            "canonical audited task_reassigned event, but the activity audit is unavailable."
        ),
    )
    reviewer_changes = [
        (event_timestamp, event)
        for event_timestamp, event in audited
        if canonical_agent_name(event.get("old_reviewer"))
        != canonical_agent_name(event.get("new_reviewer"))
    ]
    chain_not_before: datetime | None = delivered_at
    head_bound_approval = False
    if reviewer_changes and not any(
        event_timestamp >= delivered_at for event_timestamp, _ in reviewer_changes
    ):
        approval = task.get(APPROVAL_BINDING_KEY)
        approved_head = (
            str(approval.get("head_sha") or "").strip().lower()
            if isinstance(approval, Mapping)
            else ""
        )
        delivered = str(delivered_head or "").strip().lower()
        if not (
            delivered
            and approved_head == delivered
            and str(task.get("status") or "").strip() == "review_approved"
        ):
            raise SystemExit(
                "Cannot finalize task: audited reviewer reassignment must follow the "
                "delivered commit, or the current reviewer's canonical approval must "
                "bind the exact delivered head "
                f"(delivered={delivered or 'unknown'}, approved={approved_head or 'missing'})."
            )
        chain_not_before = None
        head_bound_approval = True
    chain = _walk_audited_role_chain(
        audited,
        role="reviewer",
        start=commit_reviewer_canonical,
        end=canonical_agent_name(current_reviewer),
        failure_message=(
            "Cannot finalize task: the audited reviewer reassignment chain does not "
            "bind the commit reviewer to the current reviewer."
        ),
        not_before=chain_not_before,
    )

    last_event = chain[-1][1]
    return {
        "approved_head_binding": head_bound_approval,
        "event_id": str(last_event.get("event_id")),
        "ts": str(last_event.get("ts")),
        "old_reviewer": commit_reviewer_canonical,
        "new_reviewer": canonical_agent_name(current_reviewer),
        "hops": len(chain),
        "owner": canonical_agent_name(task.get("owner")),
        "message": str(last_event.get("message") or ""),
        "commit_timestamp": commit_timestamp,
    }


def _validated_reconcile_delivery(task: dict[str, Any]) -> dict[str, Any]:
    """Return one exact task-scoped delivery already merged to its dev ref."""

    config = load_config()
    try:
        repository_id = validate_task_repository_scope(config, task)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"Cannot reconcile task: {exc}") from exc
    repository_slug_value = repository_slug(config, repository_id)
    if not repository_slug_value:
        raise SystemExit("Cannot reconcile task: a single delivery repository is required.")
    requested_slug = normalize_github_repo_slug(
        _required_reconcile_env("RECONCILE_DELIVERY_REPOSITORY")
    )
    expected_slug = normalize_github_repo_slug(repository_slug_value)
    if requested_slug != expected_slug:
        raise SystemExit(
            "Cannot reconcile task: delivery repository does not match task artifacts "
            f"({requested_slug} != {expected_slug})."
        )
    delivery_root = _validated_git_root(
        _required_reconcile_env("RECONCILE_DELIVERY_ROOT"),
        label="RECONCILE_DELIVERY_ROOT",
    )
    actual_slug = normalize_github_repo_slug(
        run_git_command(
            ["remote", "get-url", "origin"],
            cwd=delivery_root,
            failure_message="Cannot reconcile task: delivery origin remote is unavailable.",
        )
    )
    if actual_slug != expected_slug:
        raise SystemExit(
            "Cannot reconcile task: delivery checkout origin does not match task artifacts "
            f"({actual_slug} != {expected_slug})."
        )
    delivery_target_ref = str(
        os.environ.get("RECONCILE_DELIVERY_TARGET_REF") or "origin/dev"
    ).strip()
    delivery_commit, delivery_target_sha = _merged_commit(
        delivery_root,
        _required_reconcile_env("RECONCILE_DELIVERY_COMMIT"),
        delivery_target_ref,
        label="delivery",
    )
    return {
        "repository_id": repository_id,
        "repository_slug": expected_slug,
        "repository_path": str(delivery_root),
        "commit": delivery_commit,
        "merge_target_ref": delivery_target_ref,
        "merge_target_sha": delivery_target_sha,
        "head_merged_to_target": True,
    }


def validate_merged_tooling_done(task: dict[str, Any]) -> dict[str, Any]:
    """Validate Human/Ops direct delivery for one development-tooling task."""

    task_id = str(task.get("id") or "").strip()
    if str(task.get("task_class") or "").strip() != "development_tooling":
        raise SystemExit(
            "Cannot reconcile task: direct tooling delivery requires "
            "task_class=development_tooling."
        )
    delivery = _validated_reconcile_delivery(task)
    commit_message = run_git_command(
        ["show", "-s", "--format=%B", delivery["commit"]],
        cwd=Path(delivery["repository_path"]),
        failure_message="Cannot reconcile task: tooling delivery commit message is unavailable.",
    )
    if not task_id:
        raise SystemExit(
            "Cannot reconcile task: tooling delivery commit does not bind the task id."
        )
    checker = _commit_trailer_checker()
    problems = checker.check_message(
        commit_message,
        required=("Task-ID",),
        prefix_required=True,
        expected_task_id=task_id,
        delivery_class="tooling",
    )
    if problems:
        raise SystemExit(
            "Cannot reconcile task: tooling delivery commit does not bind the task id: "
            + "; ".join(problems)
        )
    return {
        "recorded_at": iso_now(),
        "reconciled_from_tooling_delivery": True,
        "delivery_class": "development_tooling",
        "operator_authorized": True,
        **delivery,
    }


def validate_operator_accepted_merged_delivery(task: dict[str, Any]) -> dict[str, Any]:
    """Validate closeout of the exact head explicitly accepted by Human/Ops.

    This does not impersonate a reviewer. It is admitted only after the
    distinct operator exact-head proof has been recorded, and the caller must
    prove that same head is already merged into the task's declared target.
    """

    if not operator_acceptance_evidence_matches(task):
        raise SystemExit(
            "Cannot reconcile task: no valid Human/Ops exact-head acceptance is recorded."
        )
    binding = _validated_pr_binding(
        task.get(APPROVAL_BINDING_KEY) or {}, str(task.get("id") or "")
    )
    delivery = _validated_reconcile_delivery(task)
    if str(delivery.get("commit") or "").lower() != binding["head_sha"]:
        raise SystemExit(
            "Cannot reconcile task: operator closeout must verify the exact accepted "
            "PR head as the merged delivery commit."
        )
    acceptance = dict(task.get(OPERATOR_ACCEPTANCE_KEY) or {})
    if normalize_github_repo_slug(str(acceptance.get("repository") or "")) != str(
        delivery["repository_slug"]
    ):
        raise SystemExit(
            "Cannot reconcile task: operator acceptance repository differs from "
            "the merged delivery repository."
        )
    return {
        "recorded_at": iso_now(),
        "reconciled_from_operator_acceptance": True,
        "delivery_class": "operator_exact_head",
        "operator_authorized": True,
        "operator_acceptance": {
            "pr": binding["pr"],
            "head_sha": binding["head_sha"],
            "proof_ref": str(
                acceptance.get("operator_acceptance_proof_ref") or ""
            ),
        },
        **delivery,
    }


def _verified_artifact_contract_review_approval(
    task: Mapping[str, Any],
    *,
    delivery_binding: Mapping[str, Any],
    not_before: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the unrevoked handoff and approval audit events for an artifact contract."""

    task_id = str(task.get("id") or "").strip()
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    current_generation = task_assignment_generation(task)
    try:
        if not_before is not None:
            events = [
                entry
                for entry, _source_path, _line_number in recent_logical_activity(
                    LOG_FILE,
                    not_before=not_before,
                )
            ]
        else:
            events = list(
                _activity_events_across_sources(
                    LOG_FILE,
                    source="canonical artifact review approval evidence",
                )
            )
    except (FileNotFoundError, RuntimeError) as exc:
        raise SystemExit(
            f"Cannot reconcile task: activity audit is unavailable for {task_id}."
        ) from exc

    active_handoff: dict[str, Any] | None = None
    active_approval: dict[str, Any] | None = None
    for event in events:
        if str(event.get("task_id") or "").strip() != task_id:
            continue
        event_type = str(event.get("type") or "").strip()
        if event_type in {
            "reopen",
            "blocker",
            "assign",
            "task_reassigned",
            "superseded",
            "start",
            "progress",
            "artifact_contract_revised",
        }:
            active_handoff = None
            active_approval = None
            continue
        if event_type == "handoff":
            active_approval = None
            if (
                _self_consistent_event_id_matches(event)
                and canonical_agent_name(event.get("agent")) == owner
                and event.get(DELIVERY_BINDING_KEY) == dict(delivery_binding)
            ):
                active_handoff = dict(event)
            else:
                active_handoff = None
            continue
        if event_type == "review_approved":
            if active_handoff is None or not _self_consistent_event_id_matches(event):
                active_approval = None
                continue
            if event.get(APPROVAL_BINDING_KEY) not in (None, {}):
                raise SystemExit(
                    f"Cannot reconcile task: {task_id} artifact-contract approval event unexpectedly carries a PR review_binding."
                )
            active_approval = dict(event)

    if active_handoff is None:
        raise SystemExit(
            f"Cannot reconcile task: {task_id} has no unrevoked audited artifact-contract handoff event matching the current delivery binding."
        )
    if active_approval is None:
        raise SystemExit(
            f"Cannot reconcile task: {task_id} has no unrevoked audited review_approved event for the current handoff epoch."
        )
    approved_by = canonical_agent_name(active_approval.get("agent"))
    if approved_by != reviewer:
        raise SystemExit(
            f"Cannot reconcile task: audited review_approved actor ({approved_by or 'missing'}) does not match the current assigned reviewer ({reviewer})."
        )
    status_cmd = active_approval.get("status_command")
    worker_lease = (
        status_cmd.get("worker_lease")
        if isinstance(status_cmd, Mapping)
        else None
    )
    approval_generation = None
    if isinstance(worker_lease, Mapping):
        lease_task_id = str(worker_lease.get("task_id") or "").strip()
        if lease_task_id != task_id:
            raise SystemExit(
                f"Cannot reconcile task: audited review_approved worker lease task ({lease_task_id or 'missing'}) does not match {task_id}."
            )
        lease_actor = canonical_agent_name(worker_lease.get("actor"))
        if lease_actor != reviewer:
            raise SystemExit(
                f"Cannot reconcile task: audited review_approved worker lease actor ({lease_actor or 'missing'}) does not match assigned reviewer ({reviewer})."
            )
        approval_generation = worker_lease.get("task_generation")
    if approval_generation is None:
        approval_generation = active_approval.get(
            "task_generation", active_approval.get("generation")
        )
    if (
        isinstance(approval_generation, bool)
        or not isinstance(approval_generation, int)
        or approval_generation != current_generation
    ):
        raise SystemExit(
            f"Cannot reconcile task: audited review_approved generation ({approval_generation!r}) does not match current task generation ({current_generation})."
        )
    return active_handoff, active_approval


def validate_human_ops_owner_artifact_delivery(task: dict[str, Any]) -> dict[str, Any]:
    """Validate canonical review_approved closeout for a Human/Ops-owned hosted artifact acceptance task."""

    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import loop_done_guardrail

    task_id = str(task.get("id") or "").strip()
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if loop_done_guardrail.requires_protected_closeout_verdict(task):
        raise SystemExit(
            f"Cannot reconcile task: protected product closeout task {task_id} requires exact-head PR delivery and protected verdict verification."
        )
    raw_delivery_binding = task.get(DELIVERY_BINDING_KEY)
    if (
        not isinstance(raw_delivery_binding, Mapping)
        or str(raw_delivery_binding.get("kind") or "").strip() != "artifact_contract"
        or not task_machine.delivery_binding_is_current(task)
    ):
        raise SystemExit(
            f"Cannot reconcile task: {task_id} artifact delivery contract is missing or stale; reopen and re-handoff the current artifact contract first."
        )
    if (
        requires_pr_delivery_binding(task)
        or pull_request_delivery_reason(task)
        or task.get("integration_receipt") is not None
    ):
        raise SystemExit(
            f"Cannot reconcile task: {task_id} carries pull-request delivery identity or requires a PR delivery binding and cannot close as an artifact-only contract."
        )
    config = load_config()
    delivery_kind, delivery_reason = review_gate_delivery_kind(task, config)
    if delivery_kind != "artifact_contract":
        raise SystemExit(
            f"Cannot reconcile task: {task_id} resolved to delivery kind {delivery_kind!r} ({delivery_reason}) and cannot close as an artifact-only contract."
        )
    try:
        repository_id = validate_task_repository_scope(config, task)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"Cannot reconcile task: {exc}") from exc

    allowed_patterns = task_normalized_artifact_patterns(
        task, config, repository_id=repository_id
    )
    evidence_prefix = f"docs/deployment/evidence/{task_id}"
    if not allowed_patterns or any(
        pat.rstrip("/") != evidence_prefix
        and not pat.startswith(evidence_prefix + "/")
        for pat in allowed_patterns
    ):
        raise SystemExit(
            f"Cannot reconcile task: artifact-contract owner closeout is restricted to task-scoped evidence artifacts under {evidence_prefix}/."
        )
    expected_review_file = _default_evidence_manifest_artifact(task_id)
    task_review_file = str(task.get("review_file") or "").strip()
    env_review_file = os.environ.get("REVIEW_FILE", "").strip()
    if task_review_file and task_review_file != expected_review_file:
        raise SystemExit(
            f"Cannot reconcile task: {task_id} review_file {task_review_file!r} does not match expected task evidence path {expected_review_file!r}."
        )
    if env_review_file and env_review_file != expected_review_file:
        raise SystemExit(
            f"Cannot reconcile task: REVIEW_FILE={env_review_file!r} does not match expected task evidence path {expected_review_file!r}."
        )
    review_file = validate_review_manifest_contract_path(
        task,
        config,
        repository_id=repository_id,
        review_file=expected_review_file,
    )

    tracks = task.get("completion_tracks")
    hosted = tracks.get("hosted") if isinstance(tracks, Mapping) else None
    if not isinstance(hosted, Mapping):
        raise SystemExit(
            f"Task {task_id} cannot finalize: declared hosted completion must be done with evidence."
        )
    validate_hosted_completion(task)
    hosted_evidence = [
        str(item).strip()
        for item in (hosted.get("evidence") or [])
        if isinstance(item, str) and str(item).strip()
    ]
    if review_file not in hosted_evidence:
        raise SystemExit(
            f"Cannot reconcile task: {task_id} completion_tracks.hosted.evidence must cite the task evidence artifact {review_file!r}."
        )
    hosted_message = str(hosted.get("message") or "").strip()
    hosted_text = " ".join([hosted_message, *hosted_evidence])
    not_before_timestamps = [
        ts.timestamp()
        for ts in (
            _parse_utc_timestamp(hosted.get("updated_at")),
            _parse_utc_timestamp(task.get("last_update")),
        )
        if ts is not None
    ]
    not_before = (
        min(not_before_timestamps) - OUTBOX_ARCHIVE_MTIME_SLACK_SECONDS
        if not_before_timestamps
        else None
    )

    active_handoff, active_approval = _verified_artifact_contract_review_approval(
        task,
        delivery_binding=raw_delivery_binding,
        not_before=not_before,
    )
    handoff_message = str(active_handoff.get("message") or "").strip()
    approval_message = str(active_approval.get("message") or "").strip()

    delivery = _validated_reconcile_delivery(task)
    delivery_root = Path(delivery["repository_path"])
    delivery_commit = str(delivery["commit"]).strip().lower()
    merge_target_sha = str(delivery["merge_target_sha"]).strip().lower()

    evidence_disk_path = delivery_root / review_file
    symlink_component = first_symlink_component(evidence_disk_path)
    if symlink_component is not None:
        raise SystemExit(
            f"Cannot reconcile task: evidence path cannot include a symlink component: {symlink_component}"
        )
    blob_at_commit = run_git_command(
        ["rev-parse", "--verify", f"{delivery_commit}:{review_file}"],
        cwd=delivery_root,
        failure_message=(
            f"Cannot reconcile task: published evidence file {review_file!r} is absent at commit {delivery_commit}."
        ),
    ).lower()
    blob_at_target = run_git_command(
        ["rev-parse", "--verify", f"{merge_target_sha}:{review_file}"],
        cwd=delivery_root,
        failure_message=(
            f"Cannot reconcile task: published evidence file {review_file!r} is absent at {delivery['merge_target_ref']}."
        ),
    ).lower()
    if blob_at_commit != blob_at_target:
        raise SystemExit(
            "Cannot reconcile task: published evidence file differs between the publication commit and the merge target ref."
        )
    commit_for_file = run_git_command(
        ["log", "-n", "1", "--format=%H", delivery_commit, "--", review_file],
        cwd=delivery_root,
        failure_message="Cannot reconcile task: unable to resolve publication commit for evidence file.",
    ).lower()
    target_commit_for_file = run_git_command(
        ["log", "-n", "1", "--format=%H", merge_target_sha, "--", review_file],
        cwd=delivery_root,
        failure_message="Cannot reconcile task: unable to resolve target commit for evidence file.",
    ).lower()
    if (
        not APPROVAL_HEAD_SHA_RE.fullmatch(commit_for_file)
        or commit_for_file != target_commit_for_file
    ):
        raise SystemExit(
            "Cannot reconcile task: published evidence file history is not immutable on the merge target ref."
        )
    blob_proc = subprocess.run(
        ["git", "cat-file", "blob", blob_at_commit],
        cwd=delivery_root,
        capture_output=True,
        check=False,
    )
    if blob_proc.returncode != 0 or not blob_proc.stdout:
        raise SystemExit(
            "Cannot reconcile task: unable to read immutable published evidence blob."
        )
    committed_bytes = blob_proc.stdout
    if evidence_disk_path.exists():
        if not evidence_disk_path.is_file():
            raise SystemExit(
                f"Cannot reconcile task: evidence path is not a regular file: {evidence_disk_path}"
            )
        if git_command_succeeds(
            ["merge-base", "--is-ancestor", commit_for_file, "HEAD"],
            cwd=delivery_root,
        ) and evidence_disk_path.read_bytes() != committed_bytes:
            raise SystemExit(
                "Cannot reconcile task: working evidence file differs from the published immutable commit."
            )
    evidence_sha256 = hashlib.sha256(committed_bytes).hexdigest()
    try:
        evidence_payload = json.loads(committed_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SystemExit(
            "Cannot reconcile task: published evidence file is not valid UTF-8 JSON."
        ) from exc
    if not isinstance(evidence_payload, Mapping):
        raise SystemExit(
            "Cannot reconcile task: published evidence file root must be a JSON object."
        )
    payload_task_id = str(evidence_payload.get("task_id") or "").strip()
    if payload_task_id != task_id:
        raise SystemExit(
            f"Cannot reconcile task: published evidence file task_id ({payload_task_id or 'missing'!r}) does not match {task_id!r}."
        )

    pub_commit_body = run_git_command(
        ["show", "-s", "--format=%b", commit_for_file],
        cwd=delivery_root,
        failure_message="Cannot reconcile task: publication commit message is unavailable.",
    )
    pub_trailers = _commit_trailer_checker().parse_trailers(pub_commit_body)
    pub_task_id = str(pub_trailers.get("Task-ID") or "").strip()
    if not pub_task_id or pub_task_id == task_id:
        raise SystemExit(
            "Cannot reconcile task: published evidence commit must bind a separate completed publication task."
        )
    raw_pub_snapshot = load_archived_snapshot(pub_task_id)
    if raw_pub_snapshot is None:
        raise SystemExit(
            f"Cannot reconcile task: separate publication task {pub_task_id} is not archived as completed."
        )
    try:
        pub_snapshot = _validate_status_archive_snapshot(deepcopy(dict(raw_pub_snapshot)))
    except RuntimeError as exc:
        raise SystemExit(
            f"Cannot reconcile task: publication task {pub_task_id} archive snapshot is invalid."
        ) from exc
    if (
        pub_snapshot.get("terminal_status") != "done"
        or pub_snapshot.get("terminal_outcome") != "completed"
    ):
        raise SystemExit(
            f"Cannot reconcile task: separate publication task {pub_task_id} is not completed."
        )
    pub_task = pub_snapshot["task"]
    pub_owner = canonical_agent_name(pub_task.get("owner"))
    pub_reviewer = canonical_agent_name(pub_task.get("reviewer"))
    if (
        pub_owner not in KNOWN_AGENTS
        or pub_reviewer not in KNOWN_AGENTS
        or pub_owner == pub_reviewer
    ):
        raise SystemExit(
            f"Cannot reconcile task: publication task {pub_task_id} lacks independent owner/reviewer metadata."
        )
    if (
        canonical_agent_name(pub_trailers.get("LLM-Agent")) != pub_owner
        or canonical_agent_name(pub_trailers.get("Reviewer")) != pub_reviewer
    ):
        raise SystemExit(
            f"Cannot reconcile task: publication commit trailers do not match publication task {pub_task_id} owner/reviewer."
        )
    pub_allowed_patterns = task_normalized_artifact_patterns(
        pub_task, config, repository_id=repository_id
    )
    if review_file not in pub_allowed_patterns:
        raise SystemExit(
            f"Cannot reconcile task: publication task {pub_task_id} does not declare the acceptance evidence artifact {review_file!r}."
        )
    pub_delivery_binding = pub_task.get(DELIVERY_BINDING_KEY)
    pub_review_binding = pub_task.get(APPROVAL_BINDING_KEY)
    if (
        not isinstance(pub_delivery_binding, Mapping)
        or str(pub_delivery_binding.get("kind") or "").strip() != "pull_request"
        or not isinstance(pub_review_binding, Mapping)
    ):
        raise SystemExit(
            f"Cannot reconcile task: publication task {pub_task_id} lacks exact-head PR delivery and review bindings."
        )
    validated_pub_delivery = _validated_pr_binding(pub_delivery_binding, pub_task_id)
    validated_pub_review = _validated_pr_binding(pub_review_binding, pub_task_id)
    if validated_pub_delivery != validated_pub_review:
        raise SystemExit(
            f"Cannot reconcile task: publication task {pub_task_id} delivery and review bindings do not match."
        )
    pub_head_sha = validated_pub_delivery["head_sha"]
    pub_pr = validated_pub_delivery["pr"]
    if pub_head_sha != commit_for_file:
        raise SystemExit(
            f"Cannot reconcile task: publication commit {commit_for_file} does not match publication task {pub_task_id} reviewed head {pub_head_sha}."
        )
    pub_merge_sha = str(
        (pub_task.get("integration_receipt") or {}).get("merge_commit_sha")
        or (pub_task.get("delivery") or {}).get("merge_target_sha")
        or (pub_task.get("delivery") or {}).get("workspace_head")
        or ""
    ).strip().lower()
    allowed_publication_commits = {
        sha
        for sha in (pub_head_sha, pub_merge_sha)
        if APPROVAL_HEAD_SHA_RE.fullmatch(sha)
    }
    if delivery_commit not in allowed_publication_commits:
        raise SystemExit(
            f"Cannot reconcile task: supplied delivery commit {delivery_commit} does not match the completed publication task {pub_task_id}."
        )

    if evidence_sha256 not in approval_message.lower():
        raise SystemExit(
            "Cannot reconcile task: audited review_approved message does not bind the exact published evidence SHA-256."
        )
    if evidence_sha256 not in hosted_text.lower() or evidence_sha256 not in handoff_message.lower():
        raise SystemExit(
            "Cannot reconcile task: hosted completion milestone and handoff must bind the exact published evidence SHA-256."
        )
    if not any(sha in approval_message.lower() for sha in allowed_publication_commits):
        raise SystemExit(
            "Cannot reconcile task: audited review_approved message does not cite the verified publication commit."
        )
    if not any(sha in hosted_text.lower() for sha in allowed_publication_commits):
        raise SystemExit(
            "Cannot reconcile task: completion_tracks.hosted does not cite the verified publication commit."
        )
    accepted_release = evidence_payload.get("accepted_release")
    if isinstance(accepted_release, Mapping):
        root_workflow = str(accepted_release.get("root_workflow") or "").strip()
        if root_workflow and (
            root_workflow not in approval_message
            or root_workflow not in hosted_text
        ):
            raise SystemExit(
                "Cannot reconcile task: approval and hosted milestone must cite the accepted release root_workflow recorded in the evidence file."
            )
        for release_key in ("bff", "frontend"):
            release_sha = str(accepted_release.get(release_key) or "").strip().lower()
            if release_sha and (
                release_sha not in approval_message.lower()
                or release_sha not in hosted_text.lower()
            ):
                raise SystemExit(
                    f"Cannot reconcile task: approval and hosted milestone must cite the accepted release {release_key} commit recorded in the evidence file."
                )

    return {
        "recorded_at": iso_now(),
        "reconciled_from_human_ops_owner_review_approved": True,
        "reconciled_from_human_ops_owner_artifact_review_approved": True,
        "delivery_kind": "artifact_contract",
        "owner": owner,
        "reviewer": reviewer,
        "review_file": review_file,
        "evidence_manifest": {
            "path": review_file,
            "blob_sha": blob_at_commit,
            "sha256": evidence_sha256,
        },
        "artifact_review_evidence": {
            "handoff_event_id": str(active_handoff.get("event_id") or ""),
            "handoff_at": str(active_handoff.get("ts") or ""),
            "contract_sha256": str(raw_delivery_binding.get("contract_sha256") or ""),
            "approval_event_id": str(active_approval.get("event_id") or ""),
            "approved_at": str(active_approval.get("ts") or ""),
            "reviewer": reviewer,
            "task_generation": task_assignment_generation(task),
            "evidence_sha256": evidence_sha256,
        },
        "publication_task": {
            "task_id": pub_task_id,
            "owner": pub_owner,
            "reviewer": pub_reviewer,
            "pr": pub_pr,
            "head_sha": pub_head_sha,
            **({"merge_commit_sha": pub_merge_sha} if pub_merge_sha else {}),
        },
        **delivery,
    }


def validate_human_ops_owner_merged_delivery(task: dict[str, Any]) -> dict[str, Any]:
    """Validate canonical review_approved closeout for a Human/Ops-owned task."""

    task_id = str(task.get("id") or "").strip()
    owner = canonical_agent_name(task.get("owner"))
    if owner != "Human/Ops":
        raise SystemExit(
            f"Cannot reconcile task: only Human/Ops-owned tasks may use canonical review_approved owner closeout (owner is {owner or 'missing'})."
        )
    if str(task.get("status") or "").strip() != "review_approved":
        raise SystemExit(
            "Cannot reconcile task: canonical Human/Ops owner closeout requires status=review_approved."
        )
    reviewer = canonical_agent_name(task.get("reviewer"))
    if not reviewer or reviewer == owner or reviewer not in KNOWN_AGENTS:
        raise SystemExit(
            "Cannot reconcile task: canonical Human/Ops owner closeout requires an assigned independent peer reviewer."
        )
    raw_delivery_binding = task.get(DELIVERY_BINDING_KEY)
    if (
        isinstance(raw_delivery_binding, Mapping)
        and str(raw_delivery_binding.get("kind") or "").strip() == "artifact_contract"
    ):
        return validate_human_ops_owner_artifact_delivery(task)
    delivery_binding = require_current_pr_delivery_binding(task, action="reconcile")
    frozen_manifest = dict(delivery_binding["evidence_manifest"])
    frozen_review_file = str(frozen_manifest.get("path") or "").strip()
    env_review_file = os.environ.get("REVIEW_FILE", "").strip()
    if env_review_file and env_review_file != frozen_review_file:
        raise SystemExit(
            f"{task_id or 'task'}: REVIEW_FILE={env_review_file!r} differs from the manifest frozen at handoff ({frozen_review_file!r}); reopen and re-handoff the intended exact PR delivery"
        )
    if not exact_head_acceptance_available(task, load_config()):
        raise SystemExit(
            "Cannot reconcile task: canonical exact-head peer review binding is missing or does not match the frozen PR delivery binding."
        )
    binding = _validated_pr_binding(task.get(APPROVAL_BINDING_KEY) or {}, task_id)
    delivery = _validated_reconcile_delivery(task)
    if str(delivery.get("commit") or "").lower() != binding["head_sha"]:
        raise SystemExit(
            "Cannot reconcile task: owner closeout must verify the exact reviewed PR head as the merged delivery commit."
        )
    return {
        "recorded_at": iso_now(),
        "reconciled_from_human_ops_owner_review_approved": True,
        "owner": owner,
        "reviewer": reviewer,
        "review_file": frozen_review_file,
        "review_binding": dict(binding),
        "evidence_manifest": frozen_manifest,
        **delivery,
    }


def validate_merged_done_evidence(task: dict[str, Any]) -> dict[str, Any]:
    """Validate immutable, dev-merged review and delivery evidence.

    This recovery path is intentionally stricter than the normal owner closeout:
    it is only for an already-delivered task whose canonical row lost the
    review-approved transition.  Both the review artifact and the delivered
    commit must already be reachable from their respective dev refs.
    """

    task_id = str(task.get("id") or "").strip()
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if not task_id or not owner or not reviewer or owner == reviewer:
        raise SystemExit("Cannot reconcile task: task owner/reviewer metadata is invalid.")

    raw_evidence_file = _required_reconcile_env("RECONCILE_EVIDENCE_FILE")
    evidence_rel = Path(raw_evidence_file)
    if evidence_rel.is_absolute() or ".." in evidence_rel.parts:
        raise SystemExit("RECONCILE_EVIDENCE_FILE must be a repository-relative path without '..'.")
    evidence_path = ROOT / evidence_rel
    symlink_component = first_symlink_component(evidence_path)
    if symlink_component is not None:
        raise SystemExit(
            f"RECONCILE_EVIDENCE_FILE cannot include a symlink component: {symlink_component}"
        )
    evidence_path = evidence_path.resolve()
    try:
        evidence_path.relative_to(ROOT.resolve())
    except ValueError as exc:
        raise SystemExit("RECONCILE_EVIDENCE_FILE escapes the command repository.") from exc
    if not evidence_path.is_file():
        raise SystemExit(f"RECONCILE_EVIDENCE_FILE is not a regular file: {evidence_path}")
    evidence_posix = evidence_rel.as_posix()
    if not git_command_succeeds(
        ["ls-files", "--error-unmatch", "--", evidence_posix],
        cwd=ROOT,
    ):
        raise SystemExit("Cannot reconcile task: evidence file is not tracked by Pantheon git.")

    evidence_target_ref = str(
        os.environ.get("RECONCILE_EVIDENCE_TARGET_REF") or "origin/dev"
    ).strip()
    evidence_commit, evidence_target_sha = _merged_commit(
        ROOT,
        _required_reconcile_env("RECONCILE_EVIDENCE_COMMIT"),
        evidence_target_ref,
        label="evidence",
    )
    evidence_at_commit = run_git_command(
        ["show", f"{evidence_commit}:{evidence_posix}"],
        cwd=ROOT,
        failure_message=(
            "Cannot reconcile task: evidence file is absent from the supplied evidence commit."
        ),
    )
    evidence_text = evidence_path.read_text(encoding="utf-8")
    if evidence_text.rstrip("\n") != evidence_at_commit.rstrip("\n"):
        raise SystemExit(
            "Cannot reconcile task: working evidence file differs from the supplied merged commit."
        )

    required_lines = {
        "task": rf"^# Task Brief:\s*{re.escape(task_id)}\s*$",
        "status": r"^- Status:\s*review_approved\s*$",
    }
    missing = [
        label
        for label, pattern in required_lines.items()
        if re.search(pattern, evidence_text, flags=re.MULTILINE) is None
    ]
    if missing:
        raise SystemExit(
            "Cannot reconcile task: merged evidence does not bind the canonical "
            f"{', '.join(missing)} metadata."
        )

    evidence_owner_match = re.search(
        r"^- Owner:\s*(?P<owner>.+?)\s*$",
        evidence_text,
        flags=re.MULTILINE,
    )
    evidence_owner = canonical_agent_name(
        evidence_owner_match.group("owner") if evidence_owner_match else ""
    )
    if not evidence_owner:
        raise SystemExit(
            "Cannot reconcile task: merged evidence has invalid owner metadata."
        )
    owner_reassignment = None
    if evidence_owner != owner:
        owner_reassignment = _verified_owner_reassignment(
            task,
            evidence_owner=evidence_owner,
            current_owner=owner,
        )

    evidence_reviewer_match = re.search(
        r"^- Reviewer:\s*(?P<reviewer>.+?)\s*$",
        evidence_text,
        flags=re.MULTILINE,
    )
    evidence_reviewer = canonical_agent_name(
        evidence_reviewer_match.group("reviewer") if evidence_reviewer_match else ""
    )
    if not evidence_reviewer or evidence_reviewer == evidence_owner:
        raise SystemExit(
            "Cannot reconcile task: merged evidence has invalid independent reviewer metadata."
        )
    reviewer_reassignment = None
    if evidence_reviewer != reviewer:
        reviewer_reassignment = _verified_reviewer_reassignment(
            task,
            evidence_reviewer=evidence_reviewer,
            current_reviewer=reviewer,
        )

    delivery = _validated_reconcile_delivery(task)
    expected_slug = str(delivery["repository_slug"])
    delivery_root = Path(delivery["repository_path"])
    delivery_commit = str(delivery["commit"])
    if expected_slug not in evidence_text or delivery_commit not in evidence_text:
        raise SystemExit(
            "Cannot reconcile task: merged review evidence does not cite the verified "
            "delivery repository and full commit."
        )

    return {
        "recorded_at": iso_now(),
        "reconciled_from_merged_evidence": True,
        **delivery,
        "review_evidence": {
            "file": evidence_posix,
            "commit": evidence_commit,
            "merge_target_ref": evidence_target_ref,
            "merge_target_sha": evidence_target_sha,
            "owner": evidence_owner,
            "canonical_owner": owner,
            "reviewer": evidence_reviewer,
            "canonical_reviewer": reviewer,
            "status": "review_approved",
            **(
                {"owner_reassignment": owner_reassignment}
                if owner_reassignment is not None
                else {}
            ),
            **(
                {"reviewer_reassignment": reviewer_reassignment}
                if reviewer_reassignment is not None
                else {}
            ),
        },
    }


def _assert_no_active_execution(
    task_id: str, *, active_task: Mapping[str, Any] | None = None
) -> None:
    """Fail closed if any active worker, lease, or queue intent exists for task."""
    if active_task is not None and task_has_active_worker_recovery(active_task):
        raise RuntimeError(
            f"cannot reconcile stale resurrected task with active worker recovery: {task_id}"
        )

    binding = getattr(_STATUS_COMMAND_LEASE_LOCAL, "binding", None)
    if isinstance(binding, Mapping) and str(binding.get("task_id") or "").strip() == task_id:
        raise RuntimeError(
            f"cannot reconcile stale resurrected task with active command lease: {task_id}"
        )

    state_file = ORCHESTRATOR_STATE_FILE if ORCHESTRATOR_STATE_FILE.exists() else (STATUS_ROOT / ".orchestrator" / "state.json")
    if state_file.exists():
        try:
            orc_state = json.loads(read_regular_file_bytes(state_file, source="orchestrator runtime state"))
        except Exception as exc:
            raise RuntimeError(
                f"orchestrator runtime state is unavailable or malformed: {exc}"
            ) from exc
        if not isinstance(orc_state, Mapping):
            raise RuntimeError(
                "orchestrator runtime state is not a valid JSON object"
            )

        workers = orc_state.get("workers")
        if isinstance(workers, Mapping):
            worker_items = list(workers.values())
        elif isinstance(workers, list):
            worker_items = workers
        elif workers is not None:
            raise RuntimeError(f"orchestrator runtime workers structure is malformed: {task_id}")
        else:
            worker_items = []

        for worker in worker_items:
            if not isinstance(worker, Mapping):
                raise RuntimeError(f"orchestrator runtime worker item is malformed: {task_id}")
            if str(worker.get("task_id") or "").strip() == task_id:
                status = str(worker.get("status") or "").strip()
                if status in {
                    "running",
                    "started",
                    "waiting_approval",
                    "suspended_approval",
                    "retry_backoff",
                    "stalled",
                    "active",
                }:
                    raise RuntimeError(
                        f"cannot reconcile stale resurrected task with active worker ({status}): {task_id}"
                    )

        queue = orc_state.get("queue")
        if isinstance(queue, Mapping):
            events = queue.get("events")
            if isinstance(events, Mapping):
                event_items = list(events.values())
            elif isinstance(events, list):
                event_items = events
            elif events is not None:
                raise RuntimeError(f"orchestrator runtime queue events structure is malformed: {task_id}")
            else:
                event_items = []

            for ev in event_items:
                if not isinstance(ev, Mapping):
                    raise RuntimeError(f"orchestrator runtime queue event is malformed: {task_id}")
                if str(ev.get("task_id") or "").strip() == task_id:
                    q_status = str(ev.get("status") or "").strip()
                    if q_status in {
                        "queued",
                        "started",
                        "running",
                        "waiting_approval",
                        "suspended_approval",
                        "retry_backoff",
                        "stalled",
                        "admitted",
                        "active",
                    }:
                        raise RuntimeError(
                            f"cannot reconcile stale resurrected task with active queue event ({q_status}): {task_id}"
                        )
        elif queue is not None:
            raise RuntimeError(f"orchestrator runtime queue structure is malformed: {task_id}")

        worktrees = orc_state.get("worker_worktrees")
        if isinstance(worktrees, Mapping):
            leases = worktrees.get("leases")
            if isinstance(leases, Mapping):
                lease_items = list(leases.values())
            elif isinstance(leases, list):
                lease_items = leases
            elif leases is not None:
                raise RuntimeError(f"orchestrator runtime worktree leases structure is malformed: {task_id}")
            else:
                lease_items = []

            for lease in lease_items:
                if not isinstance(lease, Mapping):
                    raise RuntimeError(f"orchestrator runtime worktree lease item is malformed: {task_id}")
                if str(lease.get("task_id") or "").strip() == task_id:
                    raise RuntimeError(
                        f"cannot reconcile stale resurrected task with active worktree lease: {task_id}"
                    )
        elif worktrees is not None:
            raise RuntimeError(f"orchestrator runtime worker_worktrees structure is malformed: {task_id}")

        supervisor = orc_state.get("supervisor")
        if isinstance(supervisor, Mapping):
            reservations = supervisor.get("runtime_phase_reservations")
            if isinstance(reservations, Mapping):
                res_items = list(reservations.values())
            elif isinstance(reservations, list):
                res_items = reservations
            elif reservations is not None:
                raise RuntimeError(f"orchestrator runtime reservations structure is malformed: {task_id}")
            else:
                res_items = []

            for res in res_items:
                if not isinstance(res, Mapping):
                    raise RuntimeError(f"orchestrator runtime reservation item is malformed: {task_id}")
                if str(res.get("task_id") or "").strip() == task_id:
                    raise RuntimeError(
                        f"cannot reconcile stale resurrected task with active supervisor reservation: {task_id}"
                    )
                launch_intent = res.get("launch_intent")
                if isinstance(launch_intent, Mapping):
                    if str(launch_intent.get("task_id") or "").strip() == task_id:
                        l_status = str(launch_intent.get("status") or "").strip()
                        if l_status in {
                            "prepared",
                            "pending",
                            "active",
                            "dispatched",
                            "running",
                            "started",
                            "admitted",
                            "",
                        }:
                            raise RuntimeError(
                                f"cannot reconcile stale resurrected task with supervisor launch reservation ({l_status}): {task_id}"
                            )
                elif launch_intent is not None:
                    raise RuntimeError(f"orchestrator runtime launch_intent structure is malformed: {task_id}")
        elif supervisor is not None:
            raise RuntimeError(f"orchestrator runtime supervisor structure is malformed: {task_id}")


def _validated_same_delivery_archive_recovery(
    active_task: Mapping[str, Any],
    *,
    delivery: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    """Admit one stale resurrection without changing its completed archive.

    Merged-evidence validation has already proved ``delivery``. This helper
    only answers whether an existing completed snapshot is the same original
    task generation, scope and delivery. Any uncertainty remains the ordinary
    archive conflict.
    """

    task_id = str(active_task.get("id") or "").strip()
    try:
        archived = _validate_status_archive_snapshot(deepcopy(dict(snapshot)))
    except RuntimeError as exc:
        raise RuntimeError(
            f"existing archive snapshot conflicts with terminal task: {task_id}"
        ) from exc
    archived_task = archived["task"]
    active_gen = task_assignment_generation(active_task)
    archive_gen = task_assignment_generation(archived_task)
    if (
        archived.get("terminal_outcome") != "completed"
        or str(archived.get("task_id") or "") != task_id
        or active_gen != archive_gen
    ):
        raise RuntimeError(
            f"existing archive snapshot conflicts with terminal task: {task_id}"
        )

    scope_fields = (
        "title",
        "phase",
        "depends_on",
        "dependency_tracks",
        "artifacts",
        "acceptance",
        "target_repo",
        "task_class",
        "dev_bridge",
        "execution_authorization",
    )
    if any(
        deepcopy(active_task.get(field)) != deepcopy(archived_task.get(field))
        for field in scope_fields
    ):
        raise RuntimeError(
            f"existing archive snapshot conflicts with terminal task: {task_id}"
        )

    archived_delivery = archived_task.get("delivery")
    if not isinstance(archived_delivery, Mapping) or any(
        str(archived_delivery.get(field) or "").strip()
        != str(delivery.get(field) or "").strip()
        for field in ("repository_id", "repository_slug", "commit")
    ):
        raise RuntimeError(
            f"existing archive snapshot conflicts with terminal task: {task_id}"
        )

    review_evidence = archived_delivery.get("review_evidence")
    current_review = delivery.get("review_evidence")
    if not isinstance(review_evidence, Mapping) or not isinstance(current_review, Mapping):
        raise RuntimeError(
            f"existing archive snapshot conflicts with terminal task: {task_id}"
        )
    for field in ("file", "commit", "merge_target_ref", "merge_target_sha"):
        val_archive = str(review_evidence.get(field) or "").strip()
        val_current = str(current_review.get(field) or "").strip()
        if (val_archive or val_current) and val_archive != val_current:
            raise RuntimeError(
                f"existing archive snapshot conflicts with terminal task: {task_id}"
            )
    evidence_owner = canonical_agent_name(current_review.get("owner"))
    evidence_reviewer = canonical_agent_name(current_review.get("reviewer"))
    if (
        canonical_agent_name(review_evidence.get("owner")) != evidence_owner
        or canonical_agent_name(review_evidence.get("reviewer")) != evidence_reviewer
    ):
        raise RuntimeError(
            f"existing archive snapshot conflicts with terminal task: {task_id}"
        )

    archive_owner = canonical_agent_name(archived_task.get("owner"))
    archive_reviewer = canonical_agent_name(archived_task.get("reviewer"))
    if evidence_owner != archive_owner:
        _verified_owner_reassignment(
            dict(active_task),
            evidence_owner=evidence_owner,
            current_owner=archive_owner,
        )
    if evidence_reviewer != archive_reviewer:
        _verified_reviewer_reassignment(
            dict(active_task),
            evidence_reviewer=evidence_reviewer,
            current_reviewer=archive_reviewer,
        )
    return deepcopy(dict(archived))


def _queue_existing_archive_snapshot(
    state: dict[str, Any],
    snapshot: Mapping[str, Any],
    *,
    archive_file_sha256: str | None = None,
) -> None:
    """Queue an already-validated immutable snapshot for normal readback."""

    archived = deepcopy(dict(snapshot))
    record_terminal_fact(
        state,
        archived["task"],
        recorded_at=str(archived["archived_at"]),
    )
    pending = state.get(STATUS_ARCHIVE_OUTBOX_KEY)
    snapshots: list[dict[str, Any]] = []
    archive_file_sha256s: dict[str, str] = {}
    if pending not in (None, {}, []):
        validated_pending = task_archive_module.validate_status_archive_outbox(
            pending,
            expected_archive_root=_archive_root_identity(),
        )
        snapshots = list(validated_pending["snapshots"])
        if "archive_file_sha256s" in validated_pending:
            archive_file_sha256s = dict(validated_pending["archive_file_sha256s"])
    same_task = [item for item in snapshots if item["task_id"] == archived["task_id"]]
    if same_task and any(
        _canonical_json_sha256(item) != _canonical_json_sha256(archived)
        for item in same_task
    ):
        raise RuntimeError(f"archive outbox payload conflict: {archived['task_id']}")
    if not same_task:
        snapshots.append(archived)
    if archive_file_sha256:
        archive_file_sha256s[str(archived["task_id"])] = str(archive_file_sha256).strip()
    state[STATUS_ARCHIVE_OUTBOX_KEY] = task_archive_module.status_archive_outbox_payload(
        snapshots,
        archive_root=_archive_root_identity(),
        archive_file_sha256s=archive_file_sha256s or None,
    )


def command_reconcile_merged_done(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: reconcile_merged_done <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    current_reviewer = canonical_agent_name(task.get("reviewer"))
    if actor != "Human/Ops" and actor != current_reviewer:
        raise SystemExit(
            "Only Human/Ops or the task's current reviewer "
            f"({current_reviewer or 'unknown'}) can reconcile an already-merged "
            "task to done"
        )
    validate_task_lifecycle_transition(task, "reconcile_done")

    preflight = consume_external_mutation_preflight(
        "reconcile_merged_done", task
    )
    delivery = deepcopy(preflight["delivery"])
    if delivery.get("reconciled_from_human_ops_owner_artifact_review_approved"):
        pub_task_id = str(
            (delivery.get("publication_task") or {}).get("task_id") or ""
        ).strip()
        if pub_task_id and get_task(state, pub_task_id) is not None:
            raise SystemExit(
                f"Cannot reconcile task: separate publication task {pub_task_id} is still active and not archived."
            )
        raw_terminal_facts = state.get(TERMINAL_FACTS_KEY)
        if isinstance(raw_terminal_facts, Mapping) and raw_terminal_facts:
            pub_fact = raw_terminal_facts.get(pub_task_id)
            if (
                not isinstance(pub_fact, Mapping)
                or pub_fact.get("status") != "done"
                or pub_fact.get("terminal_outcome") != "completed"
            ):
                raise SystemExit(
                    f"Cannot reconcile task: separate publication task {pub_task_id} has no completed terminal fact in canonical state."
                )
        task_handoffs = [
            handoff
            for handoff in (state.get("handoffs") or [])
            if isinstance(handoff, Mapping)
            and str(handoff.get("task_id") or "").strip() == task_id
        ]
        if task_handoffs and not any(
            handoff.get("status") != "done"
            and canonical_agent_name(handoff.get("from")) == current_reviewer
            and canonical_agent_name(handoff.get("to")) == "Human/Ops"
            for handoff in task_handoffs
        ):
            raise SystemExit(
                f"Cannot reconcile task: {task_id} has no pending finalize handoff from reviewer {current_reviewer} to Human/Ops."
            )
        if not str(task.get("review_file") or "").strip() and str(
            delivery.get("review_file") or ""
        ).strip():
            task["review_file"] = str(delivery["review_file"]).strip()
    recovered_archive = deepcopy(preflight.get("recovered_immutable_archive"))
    if recovered_archive is not None:
        current_archive = load_archived_snapshot(task_id)
        current_raw_bytes = load_archived_raw_bytes(task_id)
        if (
            current_archive is None
            or _canonical_json_sha256(current_archive)
            != _canonical_json_sha256(recovered_archive)
        ):
            raise RuntimeError(
                f"existing archive snapshot changed during reconciliation: {task_id}"
            )

    timestamp = iso_now()
    delivery["recorded_at"] = timestamp
    verdict_ref = deepcopy(preflight.get("protected_closeout_verdict"))
    if verdict_ref is not None:
        task["protected_closeout_verdict"] = verdict_ref
    apply_task_lifecycle_transition(task, "reconcile_done")
    task["terminal_outcome"] = "completed"
    task["last_update"] = timestamp
    task["next"] = message
    task["delivery"] = delivery
    task.pop("waiting_for", None)
    mark_blockers_resolved(state, task_id)
    mark_handoffs_done(state, task_id)
    if recovered_archive is not None:
        # The historical snapshot is the durable terminal row. Put that exact
        # task back into the normal archive outbox path so readback, receipt,
        # active-row removal and the authoritative state commit retain their
        # existing ordering. Fresh reconciliation evidence belongs in the
        # append-only activity audit, never in the immutable archive bytes.
        task.clear()
        task.update(deepcopy(recovered_archive["task"]))
        raw_file_sha = None
        if current_raw_bytes is not None:
            raw_file_sha = hashlib.sha256(current_raw_bytes).hexdigest()
        _queue_existing_archive_snapshot(state, recovered_archive, archive_file_sha256=raw_file_sha)
    else:
        archive_terminal_task_from_state(state, task, archived_at=timestamp)

    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "reconcile_merged_done",
            "task_id": task_id,
            "message": message,
            "delivery": delivery,
            **(
                {
                    "recovered_immutable_archive": {
                        "archived_at": str(recovered_archive["archived_at"]),
                        "snapshot_sha256": _canonical_json_sha256(recovered_archive),
                    }
                }
                if recovered_archive is not None
                else {}
            ),
        }
    )


def command_done(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: done <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("owner") != actor:
        raise SystemExit(f"Only the owner ({task.get('owner')}) can finalize {task_id} to done")
    preflight = consume_external_mutation_preflight("done", task)
    done_review_file = str(preflight.get("review_file") or "")
    if done_review_file:
        task["review_file"] = done_review_file
    timestamp = iso_now()
    delivery = deepcopy(preflight["delivery"])
    delivery["recorded_at"] = timestamp
    verdict_ref = deepcopy(preflight.get("protected_closeout_verdict"))
    if verdict_ref is not None:
        task["protected_closeout_verdict"] = verdict_ref
    apply_task_lifecycle_transition(task, "done")
    task["terminal_outcome"] = "completed"
    task["last_update"] = timestamp
    task["next"] = message
    task["delivery"] = delivery
    task.pop("waiting_for", None)
    mark_blockers_resolved(state, task_id)
    mark_handoffs_done(state, task_id)
    archive_terminal_task_from_state(state, task, archived_at=timestamp)
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "done",
            "task_id": task_id,
            "message": message,
            "delivery": delivery,
        }
    )


def command_supersede(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: supersede <task-id> <message> [replacement-task-id]")
    task_id, message = args[0], args[1]
    replacement_task_id = args[2].strip() if len(args) > 2 and args[2].strip() else ""
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    owner = canonical_agent_name(task.get("owner"))
    reviewer = canonical_agent_name(task.get("reviewer"))
    if actor not in {owner, reviewer, "Human/Ops"}:
        raise SystemExit(
            f"Only the owner ({owner}), reviewer ({reviewer}), or Human/Ops "
            f"can supersede {task_id}"
        )
    timestamp = iso_now()
    apply_task_lifecycle_transition(task, "supersede")
    task["terminal_outcome"] = TASK_TERMINAL_SUPERSEDED
    task["last_update"] = timestamp
    task["next"] = message
    if replacement_task_id:
        task["superseded_by"] = replacement_task_id
    task.pop("waiting_for", None)
    mark_blockers_resolved(state, task_id)
    mark_handoffs_done(state, task_id)
    archive_terminal_task_from_state(state, task, archived_at=timestamp)
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "superseded",
            "task_id": task_id,
            "message": message,
            **local_human_ops_audit_fields(),
            **({"replacement_task_id": replacement_task_id} if replacement_task_id else {}),
        }
    )


DELIVERY_BINDING_KEY = "delivery_binding"
APPROVAL_BINDING_KEY = "review_binding"
GITHUB_REVIEW_BRIDGE_KEY = "github_review_bridge"
OPERATOR_ACCEPTANCE_KEY = "operator_acceptance"
REVIEW_DECISION_INTENT_KEY = "review_decision_intent"
REVIEW_DECISION_INTENT_SCHEMA_VERSION = 1
# Supervisor-owned lost-lease recovery receipt (.orchestrator/supervisor.py).
# Excluded from review_decision_task_digest alongside the intent itself so a
# supervisor-minted receipt can never invalidate the frozen reservation.
REVIEW_DECISION_INTENT_RECOVERY_KEY = "review_decision_intent_recovery"
REVIEW_DECISION_BRIDGE_REQUIRED_KEY = "review_decision_bridge_required"
REVIEW_DECISION_RESUME_KEY = "review_decision_resume"
REVIEW_DECISION_EXACT_BINDING_KEY = "review_decision_exact_binding"
REVIEW_DECISION_REPOSITORY_KEY = "review_decision_repository"
APPROVAL_HEAD_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
DEFAULT_APPROVAL_BASE_BRANCH = "dev"
REQUIRED_REVIEW_MERGE_METHOD = "MERGE"
GITHUB_CANONICAL_REVIEW_CONTEXT = "Pantheon canonical review gate"
GITHUB_REVIEW_MODES = {
    "pull_request_review",
}
REVIEW_BINDING_MISMATCH_PREFLIGHT_KEY = "review_binding_mismatch"


class ReviewBindingMismatchError(RuntimeError):
    """A persisted review binding definitively differs from GitHub truth."""


class ReviewIntentAdmissionInvalid(RuntimeError):
    """A reservation became invalid before any GitHub write began."""

    def __init__(self, *, task_id: str, nonce: str, detail: str) -> None:
        super().__init__(detail)
        self.task_id = task_id
        self.nonce = nonce


def _github_review_bridge_module():
    scripts_git = ROOT / "scripts" / "git"
    if str(scripts_git) not in sys.path:
        sys.path.insert(0, str(scripts_git))
    try:
        import github_review_bridge
    except ImportError as exc:  # pragma: no cover - deployment packaging guard
        raise SystemExit("GitHub review bridge is unavailable") from exc
    return github_review_bridge


_PULL_REQUEST_URL_RE = re.compile(r"https?://[^\s]+/pull/\d+(?:\b|/)", re.IGNORECASE)
_LEGACY_PULL_REQUEST_FIELDS = frozenset(
    {
        "pr",
        "pr_number",
        "pr_url",
        "pull_request",
        "pull_request_number",
        "pull_request_url",
    }
)














def review_evidence_file_committed(
    *, repository: str, head_sha: str, review_file: str
) -> bool:
    """Return whether `review_file` exists as a real file at `head_sha` on GitHub.

    Queries the GitHub Contents API directly against the exact commit rather
    than local git objects, because the head being checked (an approved PR
    head, or the head at approval time) is not guaranteed to be fetched into
    the local checkout at command-run time.

    PR delivery now freezes the manifest at handoff and never calls this helper
    from `done`; a missing PR manifest is an invalid legacy row that must be
    reopened and handed off again. This helper remains for the artifact-only
    approval/closeout compatibility path.
    """
    review_file = (review_file or "").strip().lstrip("/")
    if not repository or not head_sha or not review_file:
        return False
    encoded_path = urllib.parse.quote(review_file, safe="/")
    query = urllib.parse.urlencode({"ref": head_sha})
    result = run_gh_json_command(
        ["api", "--method", "GET", f"repos/{repository}/contents/{encoded_path}?{query}"]
    )
    return isinstance(result, Mapping) and str(result.get("type") or "") == "file"


def bridge_github_review_decision(
    task: dict[str, Any],
    *,
    actor: str,
    decision: str,
    message: str,
    binding: Mapping[str, Any],
    intent_nonce: str = "",
) -> dict[str, Any]:
    """Represent an exact-head governed verdict on the delivery PR.

    The bridge runs before canonical state changes.  A failed GitHub write
    therefore leaves the task in its prior lifecycle state instead of
    manufacturing an internal-only approval.
    """

    github_review_bridge = _github_review_bridge_module()

    config = load_config()
    try:
        repository_id = validate_task_repository_scope(config, task)
        identity = github_review_identity(config)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(
            f"GitHub review bridge rejected {decision} for {task.get('id') or '?'}: {exc}"
        ) from exc
    repository_slug_value = repository_slug(config, repository_id)
    if not repository_slug_value:
        raise SystemExit(
            "GitHub review bridge requires one delivery repository with a "
            f"configured GitHub slug for {task.get('id') or '?'}."
        )
    try:
        result = github_review_bridge.bridge_review_decision(
            repository=repository_slug_value,
            task_id=str(task.get("id") or ""),
            actor=actor,
            decision=decision,
            message=message,
            binding=binding,
            intent_nonce=intent_nonce,
            identity=identity,
        )
    except github_review_bridge.ReviewBindingMismatch as exc:
        raise ReviewBindingMismatchError(str(exc)) from exc
    except github_review_bridge.GitHubReviewBridgeError as exc:
        raise SystemExit(
            f"GitHub review bridge rejected {decision} for "
            f"{task.get('id') or '?'}: {exc}"
        ) from exc
    payload = result.as_dict()
    if not isinstance(payload, dict):
        raise SystemExit("GitHub review bridge returned invalid evidence")
    mode = str(payload.get("mode") or "").strip()
    if mode not in GITHUB_REVIEW_MODES:
        raise SystemExit(
            f"GitHub review bridge returned unsupported mode {mode!r}; "
            f"must be one of {sorted(GITHUB_REVIEW_MODES)}"
        )
    if intent_nonce and str(payload.get("intent_nonce") or "") != intent_nonce:
        raise SystemExit("GitHub review bridge returned evidence for a different intent")
    return payload








EXTERNAL_MUTATION_COMMANDS = frozenset(
    {
        "handoff",
        "approve",
        "operator_accept",
        "reopen",
        "done",
        "reconcile_merged_done",
        "archive_reconcile",
        "archive_collision_fence",
    }
)


def task_mutation_cas_digest(task: Mapping[str, Any]) -> str:
    """Digest the exact task row inspected before external review I/O."""

    encoded = json.dumps(
        task,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_review_decision_intent(value: Any) -> dict[str, Any]:
    exact_keys = {
        "schema_version",
        "nonce",
        "command",
        "decision",
        "task_id",
        "task_digest",
        "actor",
        "message",
        "repository",
        "binding",
        "transition_payload",
        "created_at",
        "intent_sha256",
    }
    if not isinstance(value, Mapping) or set(value) != exact_keys:
        raise RuntimeError("review decision intent schema is not exact")
    intent = deepcopy(dict(value))
    command = str(intent.get("command") or "")
    expected_decision = {
        "approve": "approve",
        "operator_accept": "operator_accept",
        "reopen": "reopen",
    }.get(command)
    nonce = str(intent.get("nonce") or "")
    task_id = str(intent.get("task_id") or "").strip()
    actor = str(intent.get("actor") or "").strip()
    message = str(intent.get("message") or "")
    repository = str(intent.get("repository") or "").strip()
    task_digest = str(intent.get("task_digest") or "")
    binding = intent.get("binding")
    transition_payload = intent.get("transition_payload")
    if (
        intent.get("schema_version") != REVIEW_DECISION_INTENT_SCHEMA_VERSION
        or not re.fullmatch(r"[0-9a-f]{32}", nonce)
        or expected_decision is None
        or intent.get("decision") != expected_decision
        or not task_id
        or not actor
        or not message
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or not re.fullmatch(r"[0-9a-f]{64}", task_digest)
        or not isinstance(binding, Mapping)
        or not isinstance(transition_payload, Mapping)
        or not str(intent.get("created_at") or "").strip()
    ):
        raise RuntimeError("review decision intent contract is invalid")
    _validated_pr_binding(binding, task_id)
    unsigned = {key: value for key, value in intent.items() if key != "intent_sha256"}
    if intent.get("intent_sha256") != _canonical_json_sha256(unsigned):
        raise RuntimeError("review decision intent digest mismatch")
    return intent


def pending_review_decision_intent(task: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = task.get(REVIEW_DECISION_INTENT_KEY)
    if raw in (None, {}, []):
        return None
    return validate_review_decision_intent(raw)


def _review_intent_request_matches(
    intent: Mapping[str, Any],
    *,
    command: str,
    args: list[str],
    actor: str,
) -> bool:
    message = args[1] if len(args) >= 2 else ""
    return (
        intent.get("command") == command
        and intent.get("task_id") == (args[0] if args else "")
        and intent.get("actor") == actor
        and intent.get("message") == message
    )


def enforce_pending_review_decision_fence(
    task: Mapping[str, Any],
    *,
    command: str,
    args: list[str],
    allow_matching_resume: bool = False,
) -> dict[str, Any] | None:
    intent = pending_review_decision_intent(task)
    if intent is None:
        return None
    actor = current_actor()
    if allow_matching_resume and _review_intent_request_matches(
        intent,
        command=command,
        args=args,
        actor=actor,
    ):
        return intent
    raise SystemExit(
        f"{task.get('id') or 'task'} has pending {intent['command']} intent "
        f"{intent['nonce']}; all other task mutations are blocked until the "
        "same decision is retried and finalized"
    )


def _preflight_from_review_intent(
    task: Mapping[str, Any], intent: Mapping[str, Any]
) -> dict[str, Any]:
    payload = deepcopy(dict(intent["transition_payload"]))
    payload.update(
        {
            "command": str(intent["command"]),
            "task_id": str(intent["task_id"]),
            "task_digest": task_mutation_cas_digest(task),
            REVIEW_DECISION_BRIDGE_REQUIRED_KEY: True,
            REVIEW_DECISION_RESUME_KEY: True,
            REVIEW_DECISION_EXACT_BINDING_KEY: deepcopy(intent["binding"]),
            REVIEW_DECISION_REPOSITORY_KEY: str(intent["repository"]),
        }
    )
    return payload


def validate_hosted_completion(task: Mapping[str, Any]) -> None:
    tracks = task.get("completion_tracks", {})
    if isinstance(tracks, Mapping) and "hosted" not in tracks:
        return
    hosted = tracks.get("hosted") if isinstance(tracks, Mapping) else None
    evidence = hosted.get("evidence") if isinstance(hosted, Mapping) else None
    if (
        not isinstance(hosted, Mapping)
        or hosted.get("status") != "done"
        or not isinstance(evidence, list)
        or not evidence
        or any(not isinstance(ref, str) or not ref.strip() for ref in evidence)
    ):
        raise SystemExit(
            f"Task {task.get('id') or '?'} cannot finalize: declared hosted completion "
            "must be done with evidence. Preserve functional/review/merge evidence "
            "and record the outstanding hosted proof with the existing blocker command."
        )


def validate_task_lifecycle_transition(task: Mapping[str, Any], action: str) -> None:
    try:
        task_machine.transition(task.get("status"), action)
    except task_machine.TransitionError as exc:
        raise SystemExit(
            f"Task {task.get('id') or '?'} cannot {action}: {exc}"
        ) from exc
    if action in {"done", "reconcile_done"}:
        validate_hosted_completion(task)


def prepare_external_mutation_preflight(
    command: str,
    task: dict[str, Any],
    args: list[str],
) -> dict[str, Any]:
    """Perform slow review/delivery evidence work without canonical locks.

    The returned task digest is checked again under the exclusive task-state
    lock immediately before applying the lifecycle transition.  A concurrent
    mutation therefore invalidates the prepared result instead of committing
    evidence for a task row the reviewer did not inspect.
    """

    if command not in EXTERNAL_MUTATION_COMMANDS:
        raise RuntimeError(f"unsupported external mutation preflight: {command}")
    minimum_args = 3 if command == "handoff" else 2
    if len(args) < minimum_args:
        usage = (
            "handoff <task-id> <to-agent> <message>"
            if command == "handoff"
            else f"{command} <task-id> <message>"
        )
        raise SystemExit(f"Usage: {usage}")
    task_id = args[0]
    message = args[2] if command == "handoff" else args[1]
    if str(task.get("id") or "") != task_id:
        raise SystemExit(f"Unknown task: {task_id}")
    actor = current_actor()
    ensure_agent(actor)
    existing_intent = pending_review_decision_intent(task)
    if existing_intent is not None:
        if command in {"approve", "operator_accept", "reopen"} and _review_intent_request_matches(
            existing_intent,
            command=command,
            args=args,
            actor=actor,
        ):
            return _preflight_from_review_intent(task, existing_intent)
        raise SystemExit(
            f"{task_id} has pending {existing_intent['command']} intent "
            f"{existing_intent['nonce']}; retry that exact decision before {command}"
        )
    digest = task_mutation_cas_digest(task)
    payload: dict[str, Any] = {
        "command": command,
        "task_id": task_id,
        "task_digest": digest,
    }

    if command == "archive_collision_fence":
        payload.update(_prepare_archive_collision_fence(task, args))
        return payload

    if command == "archive_reconcile":
        payload.update(_prepare_archive_collision(task, args))
        return payload

    if command == "handoff":
        to_agent = canonical_agent_name(args[1])
        ensure_agent(to_agent)
        if canonical_agent_name(task.get("owner")) != actor:
            raise SystemExit(
                f"Only the owner ({task.get('owner')}) can hand off {task_id} for review"
            )
        if canonical_agent_name(task.get("reviewer")) != to_agent:
            raise SystemExit(
                f"{task_id} handoff target must match the assigned reviewer "
                f"({task.get('reviewer')}); reassign reviewer first if needed"
            )
        validate_task_lifecycle_transition(task, "handoff")
        binding = resolve_handoff_delivery_binding(task, load_config())
        manifest = binding.get("evidence_manifest")
        if binding.get("kind") == "pull_request" and (
            not isinstance(manifest, Mapping)
            or not str(manifest.get("path") or "").strip()
        ):
            raise SystemExit(
                f"{task_id} review admission returned no evidence manifest identity"
            )
        payload[DELIVERY_BINDING_KEY] = deepcopy(binding)
        return payload

    if command == "operator_accept":
        if actor != "Human/Ops" or not local_human_ops_requested():
            raise SystemExit(
                "Only explicit local Human/Ops mode may record an operator acceptance"
            )
        validate_task_lifecycle_transition(task, "approve")
        config = load_config()
        try:
            repository_id = validate_task_repository_scope(config, task)
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(f"Cannot operator-accept task {task_id}: {exc}") from exc
        repository_slug_value = repository_slug(config, repository_id)
        if not repository_slug_value:
            raise SystemExit(
                f"Cannot operator-accept task {task_id} without a GitHub repository slug"
            )
        delivery = resolve_operator_accept_delivery_binding(
            task,
            config,
            repository_slug_value,
        )
        binding = _validated_pr_binding(delivery, task_id)
        candidate = deepcopy(task)
        verdict_ref = validate_protected_closeout_transition(
            candidate,
            transition="review_approved",
            transition_actor=actor,
        )
        payload.update(
            {
                APPROVAL_BINDING_KEY: dict(binding),
                OPERATOR_ACCEPTANCE_KEY: {},
                DELIVERY_BINDING_KEY: deepcopy(delivery),
                "protected_closeout_verdict": deepcopy(verdict_ref),
                "delivery_kind": "pull_request",
                "delivery_kind_reason": DELIVERY_BINDING_KEY,
                REVIEW_DECISION_BRIDGE_REQUIRED_KEY: True,
                REVIEW_DECISION_REPOSITORY_KEY: repository_slug_value,
                REVIEW_DECISION_EXACT_BINDING_KEY: deepcopy(delivery),
            }
        )
        return payload

    if command == "approve":
        if canonical_agent_name(task.get("reviewer")) != actor:
            raise SystemExit(
                f"Only the reviewer ({task.get('reviewer')}) can approve {task_id}"
            )
        validate_task_lifecycle_transition(task, "approve")
        review_notes = parse_delimited_env("REVIEW_NOTES_ZH")
        requested_review_file = os.environ.get("REVIEW_FILE", "").strip()
        config = load_config()
        delivery_kind, delivery_reason = review_gate_delivery_kind(task, config)
        delivery = task.get(DELIVERY_BINDING_KEY)
        if delivery_kind == "pull_request":
            delivery = require_current_pr_delivery_binding(task, action="approve")
        frozen_manifest = (
            delivery.get("evidence_manifest")
            if isinstance(delivery, Mapping)
            else None
        )
        frozen_review_file = (
            str(frozen_manifest.get("path") or "").strip()
            if isinstance(frozen_manifest, Mapping)
            else ""
        )
        if (
            requested_review_file
            and frozen_review_file
            and requested_review_file != frozen_review_file
        ):
            raise SystemExit(
                f"{task_id}: REVIEW_FILE={requested_review_file!r} differs from the "
                f"manifest frozen at handoff ({frozen_review_file!r}); reopen and "
                "hand off the intended exact delivery"
            )
        review_file = frozen_review_file or requested_review_file
        try:
            repository_id = validate_task_repository_scope(config, task)
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(f"Cannot approve task {task_id}: {exc}") from exc
        repository_slug_value = repository_slug(config, repository_id)
        if delivery_kind == "pull_request":
            github_review_bridge = _github_review_bridge_module()
            try:
                github_review_bridge.revalidate_review_admission(
                    repository=repository_slug_value,
                    delivery_binding=delivery,
                    allow_base_advance=True,
                )
            except github_review_bridge.GitHubReviewBridgeError as exc:
                raise SystemExit(
                    f"Cannot approve task {task_id}: review admission is missing or "
                    f"stale: {exc}. Reopen, refresh the branch, and hand off the new "
                    "exact head."
                ) from exc
        binding = resolve_approval_binding(task)
        validate_delivery_binding_for_approval(task, binding)
        if review_file and binding and (
            not repository_slug_value
            or not review_evidence_file_committed(
                repository=repository_slug_value,
                head_sha=binding["head_sha"],
                review_file=review_file,
            )
        ):
            raise SystemExit(
                f"{task_id}: REVIEW_FILE={review_file!r} was not found at the reviewed "
                f"head {binding['head_sha'][:12]} in {repository_slug_value or '?'}. "
                "The evidence manifest must already be committed and present in the PR "
                "diff before approval."
            )
        candidate = deepcopy(task)
        if review_notes:
            candidate["review_notes_zh"] = review_notes
        if review_file:
            candidate["review_file"] = review_file
        verdict_ref = validate_protected_closeout_transition(
            candidate,
            transition="review_approved",
        )
        payload.update(
            {
                "review_notes_zh": review_notes,
                "review_file": review_file,
                APPROVAL_BINDING_KEY: dict(binding),
                GITHUB_REVIEW_BRIDGE_KEY: {},
                "protected_closeout_verdict": deepcopy(verdict_ref),
                "delivery_kind": delivery_kind,
                "delivery_kind_reason": delivery_reason,
                REVIEW_DECISION_BRIDGE_REQUIRED_KEY: bool(binding),
                **(
                    {REVIEW_DECISION_REPOSITORY_KEY: repository_slug_value}
                    if binding
                    else {}
                ),
                **(
                    {REVIEW_DECISION_EXACT_BINDING_KEY: deepcopy(delivery)}
                    if binding and isinstance(delivery, Mapping)
                    else {}
                ),
            }
        )
        return payload

    if command == "reopen":
        owner = canonical_agent_name(task.get("owner"))
        reviewer = canonical_agent_name(task.get("reviewer"))
        if actor not in {owner, reviewer, "Human/Ops"}:
            raise SystemExit(
                f"Only the owner ({owner}), reviewer ({reviewer}), or Human/Ops "
                f"can reopen {task_id}"
            )
        action = "reopen"
        if task.get("status") == "todo":
            own_unheld = owner == "Human/Ops" and not task.get("waiting_for")
            if actor != "Human/Ops" or not local_human_ops_requested() or (
                task.get("waiting_for") != "Human/Ops" and not own_unheld
            ):
                raise SystemExit("Only local Human/Ops may reopen an operator-held todo task")
            action = "start"
        validate_task_lifecycle_transition(task, action)
        binding: dict[str, Any] = {}
        exact_binding: dict[str, Any] = {}
        repository_slug_value = ""
        if actor == reviewer:
            explicit_binding = bool(
                os.environ.get("REVIEW_PR", "").strip()
                or os.environ.get("REVIEW_HEAD_SHA", "").strip()
            )
            if explicit_binding:
                binding = resolve_approval_binding(task)
            elif isinstance(task.get(DELIVERY_BINDING_KEY), Mapping):
                binding = resolve_approval_binding(task)
            elif isinstance(task.get(APPROVAL_BINDING_KEY), Mapping):
                binding = dict(task[APPROVAL_BINDING_KEY])
            if binding:
                delivery = task.get(DELIVERY_BINDING_KEY)
                exact_binding = (
                    deepcopy(dict(delivery))
                    if isinstance(delivery, Mapping)
                    and str(delivery.get("kind") or "") == "pull_request"
                    else deepcopy(binding)
                )
                config = load_config()
                try:
                    repository_id = validate_task_repository_scope(config, task)
                except (ValueError, RuntimeError) as exc:
                    raise SystemExit(f"Cannot reopen task {task_id}: {exc}") from exc
                repository_slug_value = repository_slug(config, repository_id) or ""
                if not repository_slug_value:
                    raise SystemExit(
                        f"Cannot reopen task {task_id} without a GitHub repository slug"
                    )
        payload.update(
            {
                APPROVAL_BINDING_KEY: dict(binding),
                GITHUB_REVIEW_BRIDGE_KEY: {},
                REVIEW_DECISION_BRIDGE_REQUIRED_KEY: bool(binding),
                **(
                    {REVIEW_DECISION_REPOSITORY_KEY: repository_slug_value}
                    if binding
                    else {}
                ),
                **(
                    {REVIEW_DECISION_EXACT_BINDING_KEY: exact_binding}
                    if exact_binding
                    else {}
                ),
            }
        )
        return payload

    if command == "reconcile_merged_done":
        current_reviewer = canonical_agent_name(task.get("reviewer"))
        recovered_archive = None
        operator_accepted = operator_acceptance_evidence_matches(task)
        if operator_accepted and (
            actor != "Human/Ops" or not local_human_ops_requested()
        ):
            raise SystemExit(
                "Only explicit local Human/Ops may close an operator-accepted exact head"
            )
        if not operator_accepted and actor != "Human/Ops" and actor != current_reviewer:
            raise SystemExit(
                "Only Human/Ops or the task's current reviewer "
                f"({current_reviewer or 'unknown'}) can reconcile an already-merged "
                "task to done"
            )
        validate_task_lifecycle_transition(task, "reconcile_done")
        delivery_class = str(
            os.environ.get("RECONCILE_DELIVERY_CLASS") or ""
        ).strip()
        if operator_accepted:
            if delivery_class:
                raise SystemExit(
                    "RECONCILE_DELIVERY_CLASS is not valid for operator exact-head closeout"
                )
            delivery = validate_operator_accepted_merged_delivery(task)
            verdict_ref = None
        elif delivery_class:
            if delivery_class != "development_tooling":
                raise SystemExit(
                    "RECONCILE_DELIVERY_CLASS must be development_tooling when set"
                )
            if actor != "Human/Ops":
                raise SystemExit(
                    "Only Human/Ops may reconcile direct development-tooling delivery"
                )
            delivery = validate_merged_tooling_done(task)
            verdict_ref = None
        elif not os.environ.get("RECONCILE_EVIDENCE_FILE", "").strip() and (
            canonical_agent_name(task.get("owner")) == "Human/Ops"
            or (
                local_human_ops_requested()
                and str(task.get("status") or "").strip() == "review_approved"
            )
        ):
            if actor != "Human/Ops" or not local_human_ops_requested():
                raise SystemExit(
                    "Only explicit local Human/Ops may close a Human/Ops-owned review_approved task"
                )
            delivery = validate_human_ops_owner_merged_delivery(task)
            verdict_ref = validate_protected_closeout_transition(
                task,
                transition="done",
                consume=True,
                transition_actor=actor,
            )
        else:
            existing_archive = load_archived_snapshot(task_id)
            delivery = validate_merged_done_evidence(task)
            recovered_archive = (
                _validated_same_delivery_archive_recovery(
                    task,
                    delivery=delivery,
                    snapshot=existing_archive,
                )
                if existing_archive is not None
                else None
            )
            if recovered_archive is not None:
                validate_hosted_completion(recovered_archive["task"])
            verdict_ref = validate_protected_closeout_transition(
                task,
                transition="done",
                consume=True,
                transition_actor=actor,
            )
        payload.update(
            {
                "delivery": deepcopy(delivery),
                "protected_closeout_verdict": deepcopy(verdict_ref),
                **(
                    {"recovered_immutable_archive": recovered_archive}
                    if recovered_archive is not None
                    else {}
                ),
            }
        )
        return payload

    if canonical_agent_name(task.get("owner")) != actor:
        raise SystemExit(
            f"Only the owner ({task.get('owner')}) can finalize {task_id} to done"
        )
    validate_task_lifecycle_transition(task, "done")
    candidate = deepcopy(task)
    config = load_config()
    delivery_kind, delivery_reason = review_gate_delivery_kind(candidate, config)
    if delivery_kind == "pull_request":
        if operator_acceptance_evidence_matches(candidate):
            delivery = candidate.get(DELIVERY_BINDING_KEY)
            if (
                not isinstance(delivery, Mapping)
                or str(delivery.get("kind") or "") != "pull_request"
            ):
                raise SystemExit(
                    f"{task_id} has invalid PR delivery binding for operator acceptance"
                )
            frozen_manifest = delivery.get("evidence_manifest")
            frozen_review_file = (
                str(frozen_manifest.get("path") or "").strip()
                if isinstance(frozen_manifest, Mapping)
                else ""
            )
            done_review_file = os.environ.get("REVIEW_FILE", "").strip()
            if (
                done_review_file
                and frozen_review_file
                and done_review_file != frozen_review_file
            ):
                raise SystemExit(
                    f"{task_id}: REVIEW_FILE={done_review_file!r} differs from the "
                    f"manifest frozen at handoff ({frozen_review_file!r}); reopen and "
                    "re-handoff the intended exact PR delivery"
                )
            done_review_file = ""
        else:
            delivery = require_current_pr_delivery_binding(candidate, action="finalize")
            frozen_manifest = delivery["evidence_manifest"]
            assert isinstance(frozen_manifest, Mapping)
            frozen_review_file = str(frozen_manifest.get("path") or "").strip()
            done_review_file = os.environ.get("REVIEW_FILE", "").strip()
            if done_review_file and done_review_file != frozen_review_file:
                raise SystemExit(
                    f"{task_id}: REVIEW_FILE={done_review_file!r} differs from the "
                    f"manifest frozen at handoff ({frozen_review_file!r}); reopen and "
                    "re-handoff the intended exact PR delivery"
                )
            done_review_file = ""
    else:
        done_review_file = os.environ.get("REVIEW_FILE", "").strip()
    if done_review_file and not candidate.get("review_file"):
        approved_head_sha = str(
            (candidate.get(APPROVAL_BINDING_KEY) or {}).get("head_sha") or ""
        ).strip()
        if approved_head_sha:
            config = load_config()
            try:
                repository_id = validate_task_repository_scope(config, candidate)
            except (ValueError, RuntimeError) as exc:
                raise SystemExit(f"Cannot finalize task {task_id}: {exc}") from exc
            repository_slug_value = repository_slug(config, repository_id)
            if not repository_slug_value or not review_evidence_file_committed(
                repository=repository_slug_value,
                head_sha=approved_head_sha,
                review_file=done_review_file,
            ):
                raise SystemExit(
                    f"{task_id}: REVIEW_FILE={done_review_file!r} was not present at "
                    f"the reviewed head {approved_head_sha[:12]} the reviewer actually "
                    "approved. Evidence added after approval invalidates the exact-head "
                    "binding and requires a fresh independent review of the commit that "
                    "adds it -- see task-closeout-finalization.md 'Review Evidence "
                    "Manifest Rule'. Do not bind a manifest that was only added "
                    "post-approval."
                )
        candidate["review_file"] = done_review_file
    validate_loop_completion_claim(candidate)
    delivery = collect_done_delivery_metadata(candidate, actor)
    verdict_ref = validate_protected_closeout_transition(
        candidate,
        transition="done",
        consume=True,
        transition_actor=actor,
    )
    payload.update(
        {
            "review_file": done_review_file if not task.get("review_file") else "",
            "delivery": deepcopy(delivery),
            "protected_closeout_verdict": deepcopy(verdict_ref),
            "delivery_kind": delivery_kind,
            "delivery_kind_reason": delivery_reason,
        }
    )
    return payload


def reserve_review_decision_intent(
    state: dict[str, Any],
    *,
    command: str,
    args: list[str],
    preflight: Mapping[str, Any],
) -> dict[str, Any]:
    """Durably reserve one exact GitHub decision before performing its I/O."""

    task_id = args[0] if args else ""
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    existing = enforce_pending_review_decision_fence(
        task,
        command=command,
        args=args,
        allow_matching_resume=True,
    )
    if existing is not None:
        if review_decision_task_digest(task) != existing["task_digest"]:
            raise SystemExit(
                f"{task_id} changed while review decision intent {existing['nonce']} "
                "was pending; refusing to replay GitHub authority"
            )
        return deepcopy(task)

    validated = validate_external_mutation_preflight(command, task, preflight)
    if not validated.get(REVIEW_DECISION_BRIDGE_REQUIRED_KEY):
        raise RuntimeError("review decision reservation requires GitHub bridge I/O")
    binding = validated.get(REVIEW_DECISION_EXACT_BINDING_KEY)
    if not isinstance(binding, Mapping):
        raise RuntimeError("review decision reservation has no exact binding")
    _validated_pr_binding(binding, task_id)
    repository = str(validated.get(REVIEW_DECISION_REPOSITORY_KEY) or "").strip()
    if not repository:
        raise RuntimeError("review decision reservation has no repository identity")
    transition_payload = {
        key: deepcopy(value)
        for key, value in validated.items()
        if key
        not in {
            "command",
            "task_id",
            "task_digest",
            REVIEW_DECISION_BRIDGE_REQUIRED_KEY,
            REVIEW_DECISION_RESUME_KEY,
            REVIEW_DECISION_EXACT_BINDING_KEY,
            REVIEW_DECISION_REPOSITORY_KEY,
            GITHUB_REVIEW_BRIDGE_KEY,
            REVIEW_BINDING_MISMATCH_PREFLIGHT_KEY,
        }
    }
    unsigned = {
        "schema_version": REVIEW_DECISION_INTENT_SCHEMA_VERSION,
        "nonce": secrets.token_hex(16),
        "command": command,
        "decision": command,
        "task_id": task_id,
        "task_digest": review_decision_task_digest(task),
        "actor": current_actor(),
        "message": args[1],
        "repository": repository,
        "binding": deepcopy(dict(binding)),
        "transition_payload": transition_payload,
        "created_at": iso_now(),
    }
    intent = {
        **unsigned,
        "intent_sha256": _canonical_json_sha256(unsigned),
    }
    validate_review_decision_intent(intent)
    task[REVIEW_DECISION_INTENT_KEY] = intent
    # Reservation is itself the canonical outbox commit. It deliberately does
    # not recover or replace an unrelated pending audit/archive outbox.
    save_state(state)
    return deepcopy(task)


def execute_review_decision_intent(task: Mapping[str, Any]) -> dict[str, Any]:
    """Perform external admission and, when enabled, GitHub decision I/O."""

    intent = pending_review_decision_intent(task)
    if intent is None:
        raise RuntimeError("review decision GitHub I/O requires a pending intent")
    task_id = str(intent["task_id"])
    if review_decision_task_digest(task) != intent["task_digest"]:
        raise SystemExit(
            f"{task_id} changed while review decision intent {intent['nonce']} was "
            "pending; refusing GitHub I/O"
        )
    config = load_config()
    try:
        repository_id = validate_task_repository_scope(config, dict(task))
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"GitHub review intent rejected for {task_id}: {exc}") from exc
    repository_slug_value = repository_slug(config, repository_id)
    if not repository_slug_value:
        raise SystemExit(f"GitHub review intent has no repository slug for {task_id}")
    if repository_slug_value != intent["repository"]:
        raise SystemExit(
            f"GitHub repository identity changed while review intent {intent['nonce']} "
            "was pending"
        )

    binding = deepcopy(dict(intent["binding"]))
    command = str(intent["command"])
    admission = None
    if command == "approve":
        github_review_bridge = _github_review_bridge_module()
        try:
            admission = github_review_bridge.revalidate_review_admission(
                repository=repository_slug_value,
                delivery_binding=binding,
                allow_base_advance=True,
            )
        except github_review_bridge.GitHubReviewBridgeError as exc:
            raise ReviewIntentAdmissionInvalid(
                task_id=task_id,
                nonce=str(intent["nonce"]),
                detail=(
                    f"Cannot {command} task {task_id}: the reserved exact delivery is "
                    f"no longer an open, current review admission: {exc}"
                ),
            ) from exc
    elif command == "operator_accept":
        github_review_bridge = _github_review_bridge_module()
        try:
            admission = github_review_bridge.revalidate_operator_admission(
                repository=repository_slug_value,
                delivery_binding=binding,
                allow_base_advance=True,
            )
        except github_review_bridge.GitHubReviewBridgeError as exc:
            raise ReviewIntentAdmissionInvalid(
                task_id=task_id,
                nonce=str(intent["nonce"]),
                detail=(
                    f"Cannot operator-accept task {task_id}: the reserved exact delivery is "
                    f"no longer an open, current admission: {exc}"
                ),
            ) from exc
    result = deepcopy(dict(intent["transition_payload"]))
    result.update(
        {
            "command": command,
            "task_id": task_id,
            "intent_nonce": str(intent["nonce"]),
        }
    )
    if command == "operator_accept":
        try:
            evidence = github_review_bridge.bridge_operator_acceptance(
                repository=repository_slug_value,
                task_id=task_id,
                actor=str(intent["actor"]),
                message=str(intent["message"]),
                binding=binding,
                intent_nonce=str(intent["nonce"]),
                current_admission=admission,
            )
        except github_review_bridge.GitHubReviewBridgeError as exc:
            raise SystemExit(
                f"GitHub rejected operator acceptance for {task_id}: {exc}"
            ) from exc
        result[OPERATOR_ACCEPTANCE_KEY] = dict(evidence)
        return result
    if not github_review_bridge_required(config):
        return result
    try:
        evidence = bridge_github_review_decision(
            dict(task),
            actor=str(intent["actor"]),
            decision=str(intent["decision"]),
            message=str(intent["message"]),
            binding=binding,
            intent_nonce=str(intent["nonce"]),
        )
    except ReviewBindingMismatchError as exc:
        if command != "reopen":
            raise SystemExit(
                f"GitHub rejected approval for {task_id}: {exc}. Reopen the task "
                "and hand off the actual PR head before approving it."
            ) from exc
        result[REVIEW_BINDING_MISMATCH_PREFLIGHT_KEY] = str(exc)
        result[GITHUB_REVIEW_BRIDGE_KEY] = {}
        return result
    result[GITHUB_REVIEW_BRIDGE_KEY] = dict(evidence)
    return result


def finalize_review_decision_intent(
    state: dict[str, Any],
    *,
    command: str,
    args: list[str],
    external_result: Mapping[str, Any],
) -> dict[str, Any]:
    """CAS the reserved intent, then atomically transition, evidence, clear."""

    task_id = args[0] if args else ""
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    intent = enforce_pending_review_decision_fence(
        task,
        command=command,
        args=args,
        allow_matching_resume=True,
    )
    if intent is None:
        raise SystemExit(f"{task_id} review decision intent is no longer pending")
    if (
        external_result.get("command") != command
        or external_result.get("task_id") != task_id
        or external_result.get("intent_nonce") != intent["nonce"]
    ):
        raise SystemExit(f"{task_id} GitHub result does not match its pending intent")
    if review_decision_task_digest(task) != intent["task_digest"]:
        raise SystemExit(
            f"{task_id} changed while review decision intent {intent['nonce']} was "
            "pending; refusing stale finalization"
        )

    mismatch = str(
        external_result.get(REVIEW_BINDING_MISMATCH_PREFLIGHT_KEY) or ""
    ).strip()
    evidence = external_result.get(GITHUB_REVIEW_BRIDGE_KEY)
    operator_evidence = external_result.get(OPERATOR_ACCEPTANCE_KEY)
    if mismatch:
        if command != "reopen" or evidence not in (None, {}, []):
            raise SystemExit("only reviewer reopen may finalize a binding mismatch")
    elif command == "operator_accept":
        if not isinstance(operator_evidence, Mapping):
            raise SystemExit(f"{task_id} operator intent produced no acceptance evidence")
        github_review_bridge = _github_review_bridge_module()
        try:
            github_review_bridge.validate_operator_acceptance_evidence(
                operator_evidence,
                repository=str(intent["repository"]),
                actor=str(intent["actor"]),
                binding=intent["binding"],
                intent_nonce=str(intent["nonce"]),
            )
        except github_review_bridge.GitHubReviewBridgeError as exc:
            raise SystemExit(
                f"{task_id} operator acceptance evidence is invalid: {exc}"
            ) from exc
    elif github_review_bridge_required(load_config()):
        if not isinstance(evidence, Mapping):
            raise SystemExit(f"{task_id} review intent produced no GitHub evidence")
        github_review_bridge = _github_review_bridge_module()
        try:
            github_review_bridge.validate_result_evidence(
                evidence,
                repository=str(intent["repository"]),
                actor=str(intent["actor"]),
                decision=str(intent["decision"]),
                binding=intent["binding"],
                intent_nonce=str(intent["nonce"]),
            )
        except github_review_bridge.GitHubReviewBridgeError as exc:
            raise SystemExit(f"{task_id} GitHub intent evidence is invalid: {exc}") from exc
    elif evidence not in (None, {}, []):
        raise SystemExit(
            f"{task_id} canonical task review mode must not receive GitHub evidence"
        )

    # Existing audit/archive outboxes predate the reservation. They are safe to
    # recover only now, after admission and GitHub I/O succeeded. Recheck the
    # intent on both sides of recovery so projection work cannot mask drift.
    recover_status_archive_outbox(state)
    recover_status_activity_outbox(state)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"{task_id} disappeared during outbox recovery")
    current_intent = pending_review_decision_intent(task)
    if current_intent != intent or review_decision_task_digest(task) != intent["task_digest"]:
        raise SystemExit(f"{task_id} changed during review intent finalization")

    final_preflight = deepcopy(dict(intent["transition_payload"]))
    final_preflight.update(
        {
            "command": command,
            "task_id": task_id,
            "task_digest": task_mutation_cas_digest(task),
            GITHUB_REVIEW_BRIDGE_KEY: deepcopy(dict(evidence))
            if isinstance(evidence, Mapping)
            else {},
            OPERATOR_ACCEPTANCE_KEY: deepcopy(dict(operator_evidence))
            if isinstance(operator_evidence, Mapping)
            else {},
            **(
                {REVIEW_BINDING_MISMATCH_PREFLIGHT_KEY: mismatch}
                if mismatch
                else {}
            ),
        }
    )
    function = {
        "approve": command_approve,
        "operator_accept": command_operator_accept,
        "reopen": command_reopen,
    }[command]
    with bound_external_mutation_preflight(final_preflight):
        with buffer_activity_events():
            function(state, args)
            sync_all(state, refresh_views=False)
    return deepcopy(state)


def abort_review_decision_intent(
    state: dict[str, Any],
    *,
    command: str,
    args: list[str],
    nonce: str,
) -> dict[str, Any]:
    """Clear only a reservation whose read-only re-admission failed."""

    task_id = args[0] if args else ""
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    intent = enforce_pending_review_decision_fence(
        task,
        command=command,
        args=args,
        allow_matching_resume=True,
    )
    if intent is None:
        raise SystemExit(f"{task_id} review decision intent is no longer pending")
    if (
        intent["nonce"] != nonce
        or review_decision_task_digest(task) != intent["task_digest"]
    ):
        raise SystemExit(
            f"{task_id} changed while aborting invalid review intent; leaving it "
            "fenced for explicit recovery"
        )
    task.pop(REVIEW_DECISION_INTENT_KEY, None)
    task.pop(REVIEW_DECISION_INTENT_RECOVERY_KEY, None)
    save_state(state)
    return deepcopy(state)


@contextmanager
def bound_external_mutation_preflight(
    preflight: Mapping[str, Any] | None,
) -> Generator[None, None, None]:
    previous = getattr(_EXTERNAL_MUTATION_PREFLIGHT_LOCAL, "value", None)
    _EXTERNAL_MUTATION_PREFLIGHT_LOCAL.value = deepcopy(preflight)
    try:
        yield
    finally:
        if previous is None:
            try:
                delattr(_EXTERNAL_MUTATION_PREFLIGHT_LOCAL, "value")
            except AttributeError:
                pass
        else:
            _EXTERNAL_MUTATION_PREFLIGHT_LOCAL.value = previous


def validate_external_mutation_preflight(
    command: str,
    task: Mapping[str, Any],
    value: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """CAS-check prepared external evidence before any canonical mutation."""

    if not isinstance(value, Mapping):
        raise RuntimeError(
            f"{command} requires lock-free external mutation preflight"
        )
    task_id = str(task.get("id") or "")
    if value.get("command") != command or value.get("task_id") != task_id:
        raise RuntimeError(
            f"external mutation preflight identity mismatch for {command} {task_id}"
        )
    current_digest = task_mutation_cas_digest(task)
    if value.get("task_digest") != current_digest:
        raise SystemExit(
            f"{task_id} changed after external review evidence was prepared; "
            f"discarding stale {command} result and requiring a fresh attempt"
        )
    if "bound_archive_file_sha256" in value and value["bound_archive_file_sha256"]:
        raw_bytes = load_archived_raw_bytes(task_id)
        if raw_bytes is None or hashlib.sha256(raw_bytes).hexdigest() != value["bound_archive_file_sha256"]:
            raise SystemExit(
                f"{task_id} archive file bytes changed after external evidence was prepared; "
                f"discarding stale {command} result and requiring a fresh attempt"
            )
    return deepcopy(dict(value))


def consume_external_mutation_preflight(
    command: str, task: Mapping[str, Any]
) -> dict[str, Any]:
    """Consume evidence already CAS-checked under the canonical write lock."""

    value = getattr(_EXTERNAL_MUTATION_PREFLIGHT_LOCAL, "value", None)
    return validate_external_mutation_preflight(command, task, value)


def command_operator_accept(state: dict[str, Any], args: list[str]) -> None:
    """Record an explicit Human/Ops acceptance without relabelling it review."""

    if len(args) < 2:
        raise SystemExit("Usage: operator_accept <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor()
    if actor != "Human/Ops" or not local_human_ops_requested():
        raise SystemExit("Only explicit local Human/Ops mode may record an operator acceptance")
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    preflight = consume_external_mutation_preflight("operator_accept", task)
    binding = dict(preflight.get(APPROVAL_BINDING_KEY) or {})
    acceptance = dict(preflight.get(OPERATOR_ACCEPTANCE_KEY) or {})
    verdict_ref = deepcopy(preflight.get("protected_closeout_verdict"))
    if not binding or not acceptance:
        raise RuntimeError("operator acceptance requires exact-head binding and evidence")

    timestamp = iso_now()
    task.pop(REVIEW_DECISION_INTENT_KEY, None)
    task.pop(REVIEW_DECISION_INTENT_RECOVERY_KEY, None)
    apply_task_lifecycle_transition(task, "approve")
    task[APPROVAL_BINDING_KEY] = binding
    task[OPERATOR_ACCEPTANCE_KEY] = acceptance
    if preflight.get(DELIVERY_BINDING_KEY):
        task[DELIVERY_BINDING_KEY] = deepcopy(dict(preflight[DELIVERY_BINDING_KEY]))
    # A direct operator acceptance replaces the pending peer-review handoff;
    # leave no hidden reviewer obligation after the task is review_approved.
    task.pop(GITHUB_REVIEW_BRIDGE_KEY, None)
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("waiting_for", None)
    if verdict_ref is not None:
        task["protected_closeout_verdict"] = verdict_ref
    mark_blockers_resolved(state, task_id)
    mark_handoffs_done(state, task_id)
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "operator_accepted",
            "task_id": task_id,
            "message": message,
            APPROVAL_BINDING_KEY: binding,
            OPERATOR_ACCEPTANCE_KEY: acceptance,
            **local_human_ops_audit_fields(),
        }
    )


def command_approve(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 2:
        raise SystemExit("Usage: approve <task-id> <message>")
    task_id, message = args[0], args[1]
    actor = current_actor()
    ensure_agent(actor)
    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown task: {task_id}")
    if task.get("reviewer") != actor:
        raise SystemExit(f"Only the reviewer ({task.get('reviewer')}) can approve {task_id}")
    preflight = consume_external_mutation_preflight("approve", task)
    review_notes = list(preflight.get("review_notes_zh") or [])
    review_file = str(preflight.get("review_file") or "")
    binding = dict(preflight.get(APPROVAL_BINDING_KEY) or {})
    verdict_ref = deepcopy(preflight.get("protected_closeout_verdict"))
    github_review_bridge = dict(preflight.get(GITHUB_REVIEW_BRIDGE_KEY) or {})

    timestamp = iso_now()
    task.pop(REVIEW_DECISION_INTENT_KEY, None)
    task.pop(REVIEW_DECISION_INTENT_RECOVERY_KEY, None)
    apply_task_lifecycle_transition(task, "approve")
    task["last_update"] = timestamp
    task["next"] = message
    task.pop("waiting_for", None)
    if review_notes:
        task["review_notes_zh"] = review_notes
    if review_file:
        task["review_file"] = review_file
    if binding:
        task[APPROVAL_BINDING_KEY] = dict(binding)
    else:
        task.pop(APPROVAL_BINDING_KEY, None)
    if github_review_bridge:
        task[GITHUB_REVIEW_BRIDGE_KEY] = dict(github_review_bridge)
    else:
        task.pop(GITHUB_REVIEW_BRIDGE_KEY, None)
    if verdict_ref is not None:
        task["protected_closeout_verdict"] = verdict_ref
    mark_blockers_resolved(state, task_id)
    mark_handoffs_done_for_actor(state, task_id, actor)
    ensure_review_finalize_handoff(
        state,
        task,
        from_agent=actor,
        timestamp=timestamp,
        message=message,
    )
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "review_approved",
            "task_id": task_id,
            "message": message,
            # The audit event is the immutable copy the merge gate reads; the
            # task row copy is a convenience for `show`.
            **({APPROVAL_BINDING_KEY: dict(binding)} if binding else {}),
            **(
                {GITHUB_REVIEW_BRIDGE_KEY: dict(github_review_bridge)}
                if github_review_bridge
                else {}
            ),
        }
    )


def command_sync(state: dict[str, Any], _args: list[str]) -> None:
    return None


def command_retire_archive_collision(
    state: dict[str, Any], args: list[str]
) -> None:
    """Retire one blocked row that improperly reused an archived task id.

    This is deliberately narrower than ``supersede``.  The immutable archive
    remains the authority for the original task id, while a distinct completed
    replacement proves where the later delivery was preserved.  No archive is
    rewritten and no active scope is declared complete by this repair.
    """

    if current_actor() != "Human/Ops":
        raise SystemExit(
            "Only local Human/Ops may retire an active/archive collision"
        )
    if len(args) != 3:
        raise SystemExit(
            "Usage: retire_archive_collision "
            "<task-id> <completed-replacement-task-id> <message>"
        )
    task_id = str(args[0] or "").strip()
    replacement_task_id = str(args[1] or "").strip()
    message = str(args[2] or "").strip()
    if (
        not task_id
        or not replacement_task_id
        or task_id == replacement_task_id
        or not message
    ):
        raise SystemExit("Archive-collision retirement fields are invalid")

    active = get_task(state, task_id)
    if active is None:
        raise SystemExit(f"Unknown active task: {task_id}")
    if active.get("status") != "blocked":
        raise SystemExit(
            f"Archive-collision retirement requires a blocked active task: {task_id}"
        )

    normalize_terminal_facts(state)
    normalize_archive_receipts(state)
    if has_terminal_fact(state, task_id):
        raise SystemExit(
            f"Active task {task_id} already has a terminal fact; use ordinary "
            "archive recovery instead"
        )
    if get_task(state, replacement_task_id) is not None:
        raise SystemExit(
            f"Replacement task is still active: {replacement_task_id}"
        )
    replacement_fact = state[TERMINAL_FACTS_KEY].get(replacement_task_id)
    if not isinstance(replacement_fact, Mapping) or (
        replacement_fact.get("status") != "done"
        or replacement_fact.get("terminal_outcome") != "completed"
    ):
        raise SystemExit(
            f"Replacement task is not canonically completed: {replacement_task_id}"
        )

    archived = load_archived_snapshot(task_id)
    replacement_archive = load_archived_snapshot(replacement_task_id)
    try:
        archived = _validate_status_archive_snapshot(archived)
        replacement_archive = _validate_status_archive_snapshot(
            replacement_archive
        )
    except RuntimeError as exc:
        raise SystemExit(f"Archive-collision evidence is invalid: {exc}") from exc
    archived_task = archived["task"]
    if archived.get("terminal_outcome") != "completed":
        raise SystemExit(
            f"Original archive is not completed: {task_id}"
        )
    if task_assignment_generation(active) != task_assignment_generation(
        archived_task
    ):
        raise SystemExit(
            f"Active/archive generation mismatch for {task_id}"
        )
    if not _snapshot_matches_terminal_fact(
        replacement_archive,
        replacement_fact,
        task_id=replacement_task_id,
    ):
        raise SystemExit(
            f"Replacement archive conflicts with its terminal fact: "
            f"{replacement_task_id}"
        )

    # Rebuild only the derived index, then prove the exact immutable snapshots
    # still read back before the active row is removed from TaskStore.
    rebuilt_index = rebuild_archive_index(
        recent_limit=task_archive_recent_limit()
    )
    readback_index = load_archive_index()
    if _canonical_json_sha256(readback_index) != _canonical_json_sha256(
        rebuilt_index
    ):
        raise RuntimeError("archive index readback mismatch")
    archived_readback = load_archived_snapshot(task_id)
    replacement_readback = load_archived_snapshot(replacement_task_id)
    if (
        _canonical_json_sha256(archived_readback)
        != _canonical_json_sha256(archived)
        or _canonical_json_sha256(replacement_readback)
        != _canonical_json_sha256(replacement_archive)
    ):
        raise RuntimeError("archive snapshot changed during collision retirement")

    recorded_fact = record_terminal_fact(
        state,
        archived_task,
        recorded_at=str(archived["archived_at"]),
    )
    state[ARCHIVE_RECEIPTS_KEY][task_id] = _archive_receipt_for_snapshot(
        archive_root=_archive_root_identity(),
        snapshot=archived,
        index=readback_index,
    )

    retired_at = iso_now()
    state[task_state_store.DRAIN_MARKER_KEY] = {
        "reason": message,
        "actor": current_actor(),
        "approved_at": retired_at,
        "task_ids": [task_id],
    }
    active_digest = _canonical_json_sha256(active)
    active_delivery = deepcopy(active.get(DELIVERY_BINDING_KEY))
    active_review = deepcopy(active.get(APPROVAL_BINDING_KEY))
    related_handoffs = sum(
        handoff.get("task_id") == task_id
        for handoff in state.get("handoffs", [])
        if isinstance(handoff, Mapping)
    )
    related_blockers = sum(
        blocker.get("task_id") == task_id
        for blocker in state.get("blockers", [])
        if isinstance(blocker, Mapping)
    )
    state["tasks"] = [
        task
        for task in state.get("tasks", [])
        if str(task.get("id") or "") != task_id
    ]
    state["handoffs"] = [
        handoff
        for handoff in state.get("handoffs", [])
        if str(handoff.get("task_id") or "") != task_id
    ]
    state["blockers"] = [
        blocker
        for blocker in state.get("blockers", [])
        if str(blocker.get("task_id") or "") != task_id
    ]
    append_log(
        {
            "ts": retired_at,
            "agent": current_actor(),
            "type": "active_archive_collision_retired",
            "task_id": task_id,
            "replacement_task_id": replacement_task_id,
            "message": message,
            "active_task_sha256": active_digest,
            "archived_snapshot_sha256": _canonical_json_sha256(archived),
            "replacement_snapshot_sha256": _canonical_json_sha256(
                replacement_archive
            ),
            "terminal_fact": recorded_fact,
            "removed_handoff_count": related_handoffs,
            "removed_blocker_count": related_blockers,
            **(
                {"active_delivery_binding": active_delivery}
                if isinstance(active_delivery, Mapping)
                else {}
            ),
            **(
                {"active_review_binding": active_review}
                if isinstance(active_review, Mapping)
                else {}
            ),
            **local_human_ops_audit_fields(),
        }
    )


def command_record_terminal_fact(state: dict[str, Any], args: list[str]) -> None:
    """Record one verified historical terminal dependency without archive lookup.

    This is a local Human/Ops repair primitive for a coordination root that
    was initialized after completed work.  It never changes an active row and
    cannot reopen or rewrite a recorded fact.
    """

    if current_actor() != "Human/Ops":
        raise SystemExit("Only local Human/Ops may record a terminal fact")
    if len(args) != 3:
        raise SystemExit(
            "Usage: record_terminal_fact <task-id> <generation> <completed|superseded>"
        )
    task_id = str(args[0] or "").strip()
    try:
        generation = int(args[1])
    except (TypeError, ValueError) as exc:
        raise SystemExit("Terminal fact generation must be a positive integer") from exc
    outcome = str(args[2] or "").strip().lower()
    if not task_id or generation < 1 or outcome not in {"completed", "superseded"}:
        raise SystemExit("Terminal fact fields are invalid")
    if get_task(state, task_id) is not None:
        raise SystemExit(
            f"Cannot record terminal fact for active task {task_id}; transition its canonical row instead"
        )
    normalize_terminal_facts(state)
    existing = state[TERMINAL_FACTS_KEY].get(task_id)
    fact = record_terminal_fact(
        state,
        {
            "id": task_id,
            "generation": generation,
            "status": "done",
            "terminal_outcome": outcome,
        },
    )
    if existing is None:
        append_log(
            {
                "ts": fact["recorded_at"],
                "agent": current_actor(),
                "type": "terminal_fact_recorded",
                "task_id": task_id,
                "message": f"Recorded historical terminal dependency fact ({outcome}, generation {generation})",
                **local_human_ops_audit_fields(),
            }
        )


def _read_reconciliation_snapshot(source_tasks_dir: Path, task_id: str) -> dict[str, Any] | None:
    if Path(task_id).name != task_id or task_id in {".", ".."}:
        raise SystemExit(f"Terminal fact has unsafe task id for archive reconciliation: {task_id}")
    candidate = source_tasks_dir / f"{task_id}.json"
    if not candidate.exists():
        return None
    if candidate.is_symlink() or not candidate.is_file():
        raise SystemExit(f"Archive reconciliation source is not a regular file: {candidate}")
    try:
        snapshot = json.loads(task_archive_module.read_task_archive_file_safe(candidate))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Archive reconciliation source is unreadable: {candidate}: {exc}") from exc
    try:
        task_archive_module.validate_archive_snapshot(snapshot)
    except RuntimeError as exc:
        raise SystemExit(
            f"Archive reconciliation source has an invalid snapshot: {candidate}: {exc}"
        ) from exc
    return snapshot


def _snapshot_matches_terminal_fact(
    snapshot: Mapping[str, Any],
    fact: Mapping[str, Any],
    *,
    task_id: str,
) -> bool:
    task = snapshot.get("task")
    if not isinstance(task, Mapping):
        return False
    return (
        str(snapshot.get("task_id") or "") == task_id
        and str(snapshot.get("terminal_outcome") or "")
        == str(fact.get("terminal_outcome") or "")
        and task_assignment_generation(task) == int(fact.get("generation") or 0)
    )


def _archive_scope_digest(task: Mapping[str, Any]) -> str:
    # Hash the actual fields, never a cached dev_bridge spec hash.
    return _canonical_json_sha256({key: task.get(key) for key in (
        "id", "title", "phase", "depends_on", "dependency_tracks", "artifacts",
        "acceptance", "target_repo", "task_class", "source_ref",
    )})


def _is_archive_collision(task: Mapping[str, Any], snapshot: Mapping[str, Any]) -> bool:
    historical = snapshot["task"]
    return (task_assignment_generation(task) != task_assignment_generation(historical)
            or _archive_scope_digest(task) != _archive_scope_digest(historical))


def _guard_collision_fact_admission(state: Mapping[str, Any], task_id: str) -> None:
    """The old single-fact primitive must not bypass a parent's collision gate."""
    for parent in state.get("tasks", []):
        if parent.get("status") == "done":
            continue
        parent_id = str(parent.get("id") or "")
        if task_id != parent_id and task_id not in (parent.get("depends_on") or []):
            continue
        marker = parent.get(task_state_store.ARCHIVE_COLLISION_KEY)
        if marker is not None:
            if (parent.get("status") != "blocked"
                    or marker.get("parent_sha256") != task_state_store.collision_parent_digest(parent)
                    or task_id not in marker.get("qualified_facts", {})):
                raise RuntimeError(f"archive collision fact admission rejected: {task_id}")
            continue
        snapshot = load_archived_snapshot(parent_id)
        if snapshot is not None and _is_archive_collision(parent, snapshot):
            raise RuntimeError(
                f"archive collision {parent_id} requires explicit disposition before fact {task_id}"
            )


def _collision_archive_identity(task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", task_id):
        raise SystemExit("Unsafe archive collision task id")
    snapshot = _validate_status_archive_snapshot(load_archived_snapshot(task_id))
    raw = load_archived_raw_bytes(task_id)
    if raw is None or json.loads(raw) != snapshot or snapshot.get("task_id") != task_id:
        raise RuntimeError(f"Archive collision readback mismatch: {task_id}")
    if snapshot.get("terminal_outcome") != "completed":
        raise SystemExit(f"Archive collision requires completed historical archive: {task_id}")
    return snapshot, {
        "task_id": task_id,
        "generation": task_assignment_generation(snapshot["task"]),
        "snapshot_sha256": _canonical_json_sha256(snapshot),
        "archive_file_sha256": hashlib.sha256(raw).hexdigest(),
        "scope_sha256": _archive_scope_digest(snapshot["task"]),
    }


def _collision_merged_json(commit: str, path: str) -> dict[str, Any]:
    if (not re.fullmatch(r"[0-9a-f]{40}", commit) or not path
            or Path(path).is_absolute() or ".." in Path(path).parts):
        raise SystemExit("Collision evidence requires full commit and repository-relative path")
    _merged_commit(ROOT, commit, "origin/dev", label="collision evidence")
    text = run_git_command(["show", f"{commit}:{path}"], cwd=ROOT,
                           failure_message="Merged collision evidence file is unavailable")
    try:
        evidence = json.loads(text)
    except ValueError as exc:
        raise SystemExit("Collision evidence must be JSON") from exc
    if not isinstance(evidence, dict):
        raise SystemExit("Collision evidence must be an object")
    return evidence


def _collision_review(reference: Mapping[str, Any], subject: Mapping[str, Any]) -> None:
    """Require a separately merged, independently authored qualification record.

    This is historical acceptance of the exact subject, never hosted readiness.
    A reviewer must explicitly qualify legacy evidence before this record exists.
    """
    if not isinstance(reference, Mapping):
        raise SystemExit("Missing independent collision review evidence")
    review = _collision_merged_json(str(reference.get("commit") or ""),
                                    str(reference.get("file") or ""))
    owner = canonical_agent_name(review.get("owner"))
    reviewer = canonical_agent_name(review.get("reviewer"))
    if (review.get("schema") != "pantheon.archive-collision-review.v1"
            or review.get("decision") != "approved" or not owner or not reviewer
            or owner == reviewer or review.get("subject_sha256") != _canonical_json_sha256(subject)
            or not str(review.get("rationale") or "").strip()):
        raise SystemExit("Missing or mismatched independent collision review evidence")


def _require_local_collision_operator() -> None:
    if (current_actor() != "Human/Ops" or not local_human_ops_requested()
            or canonical_agent_name(os.environ.get("AI_NAME", "")) != "Human/Ops"):
        raise SystemExit("Only explicit local Human/Ops may activate an archive collision fence")
    if getattr(_STATUS_COMMAND_LEASE_LOCAL, "binding", None):
        raise SystemExit("Archive collision fence rejects a worker command lease")


def _assert_collision_fence_idle(task: Mapping[str, Any]) -> None:
    state_file = ORCHESTRATOR_STATE_FILE if ORCHESTRATOR_STATE_FILE.exists() else STATUS_ROOT / ".orchestrator/state.json"
    if not state_file.exists():
        raise SystemExit("Collision fence requires available runtime state")
    runtime = json.loads(read_regular_file_bytes(state_file, source="orchestrator runtime state"))
    if not isinstance(runtime, dict) or runtime.get("version") != 2:
        raise SystemExit("Collision fence requires a valid V2 runtime inventory")
    _assert_no_active_execution(str(task["id"]), active_task=task)


def _prepare_archive_collision_fence(task: dict[str, Any], args: list[str]) -> dict[str, Any]:
    _require_local_collision_operator()
    if len(args) != 2:
        raise SystemExit("Usage: archive_collision_fence <parent-id> <request-json-file>")
    request = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    if (not isinstance(request, dict) or set(request) != {"schema", "parent", "reason"}
            or request.get("schema") != "pantheon.archive-collision-fence.v1"
            or not isinstance(request.get("reason"), str) or not request["reason"].strip()):
        raise SystemExit("Invalid archive collision fence request")
    snapshot, identity = _collision_archive_identity(args[0])
    if (type(snapshot["task"].get("generation")) is not int
            or snapshot["task"]["generation"] < 1):
        raise SystemExit("Malformed archive collision generation")
    if not _is_archive_collision(task, snapshot):
        raise SystemExit("Matching archive must use same-delivery reconciliation")
    _assert_collision_fence_idle(task)
    marker = task.get(task_state_store.ARCHIVE_COLLISION_KEY)
    if marker is not None:
        task_state_store.validate_archive_collision_fences({"tasks": [task]}, None)
        if (marker.get("phase") != "activation"
                or marker["activation"]["request"] != request
                or marker["activation"]["archive"] != identity):
            raise SystemExit("Collision fence replay differs from committed activation")
    else:
        if (task.get("status") != "todo" or type(task.get("generation")) is not int
                or task["generation"] < 1 or not task.get("owner") or not task.get("reviewer")
                or task.get("terminal_outcome")
                or not isinstance(task.get("depends_on", []), list)
                or any(not isinstance(dep, str) or not dep for dep in task.get("depends_on", []))):
            raise SystemExit("Collision fence requires a well-formed active todo parent")
        expected = {**identity, "active_generation": task_assignment_generation(task),
                    "active_sha256": task_mutation_cas_digest(task),
                    "active_scope_sha256": _archive_scope_digest(task)}
        if request["parent"] != expected:
            raise SystemExit("Stale collision fence parent CAS or archive identity")
    return {"collision_fence_request": request, "collision_fence_archive": identity,
            "bound_archive_file_sha256": identity["archive_file_sha256"]}


def command_archive_collision_fence(state: dict[str, Any], args: list[str]) -> None:
    _require_local_collision_operator()
    parent = get_task(state, args[0])
    if parent is None:
        raise SystemExit("Unknown collision parent")
    prepared = consume_external_mutation_preflight("archive_collision_fence", parent)
    _assert_collision_fence_idle(parent)
    if has_terminal_fact(state, args[0]):
        raise SystemExit("Collision parent already has a terminal fact")
    request = prepared["collision_fence_request"]
    if parent.get(task_state_store.ARCHIVE_COLLISION_KEY) is not None:
        return
    if parent.get("status") != "todo":
        raise SystemExit("Collision fence requires an active todo parent")
    before = deepcopy(state)
    timestamp = iso_now()
    apply_task_lifecycle_transition(parent, "block")
    parent.update(waiting_for="Human/Ops", next=request["reason"], last_update=timestamp)
    marker = {
        "disposition": "retain_blocked", "actor": "Human/Ops", "phase": "activation",
        "parent_sha256": task_state_store.collision_parent_digest(parent),
        "activation": {"request": request, "archive": prepared["collision_fence_archive"],
                       "actor": "Human/Ops", "activated_at": timestamp},
        "qualified_facts": {}, "withheld_task_ids": list(parent.get("depends_on") or []),
    }
    parent[task_state_store.ARCHIVE_COLLISION_KEY] = marker
    task_state_store.validate_archive_collision_fences(state, before)
    append_log({"ts": timestamp, "agent": current_actor(), "type": "archive_collision_fenced",
                "task_id": args[0], "message": request["reason"], "disposition": deepcopy(marker),
                **local_human_ops_audit_fields()})


def _prepare_archive_collision(task: dict[str, Any], args: list[str]) -> dict[str, Any]:
    if current_actor() != "Human/Ops" or not local_human_ops_requested():
        raise SystemExit("Only explicit local Human/Ops may reconcile an archive collision")
    if len(args) != 3:
        raise SystemExit("Usage: archive_reconcile <parent-id> <merged-evidence-file> <evidence-commit>")
    validate_task_lifecycle_transition(task, "reconcile_collision")
    evidence = _collision_merged_json(args[2], args[1])
    if evidence.get("schema") != "pantheon.archive-collision.v1":
        raise SystemExit("Unknown archive collision evidence schema")
    parent_archive, identity = _collision_archive_identity(args[0])
    if not _is_archive_collision(task, parent_archive):
        raise SystemExit("Matching archive must use same-delivery reconciliation")
    expected_parent = {
        **identity,
        "active_generation": task_assignment_generation(task),
        "active_sha256": task_state_store.collision_parent_digest(task),
        "active_scope_sha256": _archive_scope_digest(task),
        "disposition": "retain_blocked",
    }
    if evidence.get("parent") != expected_parent:
        raise SystemExit("Stale collision parent CAS, generation, scope or archive identity")
    marker = task.get(task_state_store.ARCHIVE_COLLISION_KEY) or {}
    activation = marker.get("activation")
    if activation is not None:
        _require_local_collision_operator()
        if (activation.get("archive") != identity
                or evidence.get("activation_sha256") != _canonical_json_sha256(activation)):
            raise SystemExit("Stale collision activation/archive binding")
    rows = evidence.get("dependencies")
    if not isinstance(rows, list) or not rows:
        raise SystemExit("Collision evidence requires independent dependency classification")
    ids = [row.get("task_id") for row in rows if isinstance(row, dict)]
    if len(ids) != len(rows) or len(set(ids)) != len(ids) or set(ids) != set(task.get("depends_on") or []):
        raise SystemExit("Collision evidence dependency coverage is incomplete or duplicated")
    snapshots = []
    raw_shas = {}
    qualified_facts = {}
    withheld = []
    for row in rows:
        dep_id = row["task_id"]
        snapshot, dep_identity = _collision_archive_identity(dep_id)
        if any(row.get(key) != value for key, value in dep_identity.items()):
            raise SystemExit(f"Collision dependency archive identity changed: {dep_id}")
        if row.get("disposition") == "withheld":
            if not str(row.get("reason") or "").strip():
                raise SystemExit(f"Withheld dependency needs a reason: {dep_id}")
            withheld.append(dep_id)
            continue
        if row.get("disposition") != "qualified":
            raise SystemExit(f"Unknown dependency disposition: {dep_id}")
        deliveries = row.get("deliveries")
        if not isinstance(deliveries, list) or not deliveries:
            raise SystemExit(f"Missing merged delivery lineage: {dep_id}")
        historical_delivery = snapshot["task"].get("delivery") or {}
        if not any(isinstance(d, dict) and d.get("commit") == historical_delivery.get("commit")
                   and d.get("repository") == historical_delivery.get("repository_slug") for d in deliveries):
            raise SystemExit(f"Delivery lineage does not bind the historical archive: {dep_id}")
        for delivery in deliveries:
            if (not isinstance(delivery, dict) or not re.fullmatch(r"[0-9a-f]{40}", str(delivery.get("commit") or ""))
                    or delivery.get("repository") not in {"ajoe734/pantheon", "ajoe734/execute-plans"}):
                raise SystemExit(f"Invalid delivery lineage: {dep_id}")
            root = _validated_git_root(str(delivery.get("root") or ""), label="collision delivery root")
            remote = run_git_command(["remote", "get-url", "origin"], cwd=root,
                                     failure_message="Collision delivery origin unavailable")
            if normalize_github_repo_slug(remote) != delivery["repository"]:
                raise SystemExit(f"Collision delivery repository mismatch: {dep_id}")
            _merged_commit(root, delivery["commit"], "origin/dev", label=dep_id)
        _collision_review(row.get("review"), {key: value for key, value in row.items() if key != "review"})
        snapshots.append(snapshot)
        raw_shas[dep_id] = dep_identity["archive_file_sha256"]
        qualified_facts[dep_id] = _terminal_fact_for_task(snapshot["task"], recorded_at=snapshot["archived_at"])
    _collision_review(evidence.get("review"), {key: value for key, value in evidence.items() if key != "review"})
    return {
        "collision_evidence": evidence,
        "collision_snapshots": snapshots,
        "collision_raw_sha256s": raw_shas,
        "collision_qualified_facts": qualified_facts,
        "collision_withheld": withheld,
        "bound_archive_file_sha256": identity["archive_file_sha256"],
    }


def _reconcile_archive_collision(state: dict[str, Any], args: list[str]) -> None:
    if current_actor() != "Human/Ops" or not local_human_ops_requested():
        raise SystemExit("Only explicit local Human/Ops may reconcile an archive collision")
    parent = get_task(state, args[0])
    if parent is None:
        raise SystemExit("Unknown collision parent")
    prepared = consume_external_mutation_preflight("archive_reconcile", parent)
    evidence = prepared["collision_evidence"]
    # Runtime shared lock excludes planner launches; canonical transaction
    # excludes parent/dependency changes between this readback and commit.
    _assert_no_active_execution(args[0], active_task=parent)
    for row in evidence["dependencies"]:
        dep_id = row["task_id"]
        if get_task(state, dep_id) is not None:
            raise SystemExit(f"Collision dependency is active: {dep_id}")
        _assert_no_active_execution(dep_id)
        _, identity = _collision_archive_identity(dep_id)
        if any(row.get(key) != value for key, value in identity.items()):
            raise SystemExit(f"Collision dependency changed after preflight: {dep_id}")
        existing = (state.get(TERMINAL_FACTS_KEY) or {}).get(dep_id)
        if existing is not None and existing != prepared["collision_qualified_facts"].get(dep_id):
            raise SystemExit(f"Collision dependency terminal fact conflicts: {dep_id}")
    if has_terminal_fact(state, args[0]):
        raise SystemExit("Collision parent already has a terminal fact")
    marker = {
        "disposition": "retain_blocked", "actor": "Human/Ops",
        "parent_sha256": evidence["parent"]["active_sha256"],
        "evidence_sha256": _canonical_json_sha256(evidence),
        "evidence_file": args[1], "evidence_commit": args[2],
        "qualified_facts": prepared["collision_qualified_facts"],
        "withheld_task_ids": prepared["collision_withheld"],
        "parent_archive": evidence["parent"],
    }
    previous = parent.get(task_state_store.ARCHIVE_COLLISION_KEY)
    if previous is not None and "activation" in previous:
        _require_local_collision_operator()
        marker["activation"] = deepcopy(previous["activation"])
    if previous is not None and previous.get("phase") != "activation":
        if previous != marker:
            raise SystemExit("Collision replay differs from committed disposition")
        # Facts/receipts are recovered by the existing durable outbox before
        # command execution. A replay cannot synthesize missing recovery work.
        for dep_id, fact in marker["qualified_facts"].items():
            if (state.get(TERMINAL_FACTS_KEY) or {}).get(dep_id) != fact or not (state.get(ARCHIVE_RECEIPTS_KEY) or {}).get(dep_id):
                raise SystemExit("Collision replay requires archive outbox recovery")
        return
    before = deepcopy(state)
    apply_task_lifecycle_transition(parent, "reconcile_collision")
    parent[task_state_store.ARCHIVE_COLLISION_KEY] = marker
    task_state_store.validate_archive_collision_fences(state, before)
    snapshots = prepared["collision_snapshots"]
    if snapshots:
        state[STATUS_ARCHIVE_OUTBOX_KEY] = task_archive_module.status_archive_outbox_payload(
            snapshots, archive_root=_archive_root_identity(),
            archive_file_sha256s=prepared["collision_raw_sha256s"],
        )
    append_log({
        "ts": iso_now(), "agent": current_actor(), "type": "archive_collision_reconciled",
        "task_id": args[0], "message": "Retained nonmatching parent blocked; qualified historical archive recovery only.",
        "disposition": deepcopy(marker), **local_human_ops_audit_fields(),
    })


def command_archive_reconcile(state: dict[str, Any], args: list[str]) -> None:
    """Reconcile rich snapshots only for already-canonical terminal facts.

    This deliberately does not bulk-copy a former status root.  The current
    TaskStore terminal facts select the only records that may be imported;
    every selected source snapshot must match its fact exactly and enters via
    the normal receipt-bearing archive outbox.
    """

    if current_actor() != "Human/Ops":
        raise SystemExit("Only local Human/Ops may reconcile a terminal archive")
    if len(args) == 3:
        _reconcile_archive_collision(state, args)
        return
    if len(args) != 1:
        raise SystemExit("Usage: archive_reconcile <absolute-source-archive-tasks-dir>")
    raw_source = Path(os.path.expanduser(str(args[0] or "").strip()))
    if not raw_source.is_absolute():
        raise SystemExit("Archive reconciliation source must be an absolute tasks directory")
    symlink_component = first_symlink_component(raw_source)
    if symlink_component is not None:
        raise SystemExit(
            f"Archive reconciliation source cannot contain a symlink component: {symlink_component}"
        )
    source_tasks_dir = raw_source.resolve()
    canonical_tasks_dir = task_archive_module.ARCHIVE_TASKS_DIR.expanduser().resolve()
    if source_tasks_dir == canonical_tasks_dir:
        raise SystemExit("Archive reconciliation source must not be the canonical archive root")
    if not source_tasks_dir.is_dir():
        raise SystemExit(f"Archive reconciliation source directory is missing: {source_tasks_dir}")

    normalize_terminal_facts(state)
    normalize_archive_receipts(state)
    snapshots: list[dict[str, Any]] = []
    missing_source_ids: list[str] = []
    existing_ids: list[str] = []
    for task_id, fact in sorted(state[TERMINAL_FACTS_KEY].items()):
        canonical_snapshot = load_archived_snapshot(task_id)
        source_snapshot = _read_reconciliation_snapshot(source_tasks_dir, task_id)
        if source_snapshot is not None and not _snapshot_matches_terminal_fact(
            source_snapshot, fact, task_id=task_id
        ):
            raise SystemExit(
                f"Archive reconciliation source conflicts with canonical terminal fact: {task_id}"
            )
        if canonical_snapshot is not None:
            if source_snapshot is not None and (
                _canonical_json_sha256(canonical_snapshot)
                != _canonical_json_sha256(source_snapshot)
            ):
                raise SystemExit(
                    f"Archive reconciliation source conflicts with canonical snapshot: {task_id}"
                )
            snapshots.append(canonical_snapshot)
            existing_ids.append(task_id)
        elif source_snapshot is not None:
            snapshots.append(source_snapshot)
        else:
            missing_source_ids.append(task_id)

    if snapshots:
        state[STATUS_ARCHIVE_OUTBOX_KEY] = task_archive_module.status_archive_outbox_payload(
            snapshots,
            archive_root=_archive_root_identity(),
        )
    append_log(
        {
            "ts": iso_now(),
            "agent": current_actor(),
            "type": "terminal_archive_reconciled",
            "message": "Reconciled canonical terminal archive snapshots from an explicitly selected former root.",
            "source_archive_tasks_dir": str(source_tasks_dir),
            "reconciled_task_ids": [str(snapshot["task_id"]) for snapshot in snapshots],
            "existing_canonical_task_ids": existing_ids,
            "missing_source_task_ids": missing_source_ids,
            **local_human_ops_audit_fields(),
        }
    )


def validate_archive_review_file_target(task_id: str, review_file: str) -> tuple[str, str]:
    normalized = task_archive_module.normalize_archive_review_file(review_file)
    candidate = ROOT / normalized
    symlink_component = first_symlink_component(candidate)
    if symlink_component is not None:
        raise SystemExit(
            f"Archive review_file target cannot include a symlink component: "
            f"{symlink_component}"
        )
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(ROOT.resolve(strict=True))
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(
            f"Archive review_file target must be a regular file inside the command root: "
            f"{normalized}"
        ) from exc
    if not resolved.is_file():
        raise SystemExit(
            f"Archive review_file target must be a regular file: {normalized}"
        )
    try:
        evidence = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"Archive review_file target is not readable JSON: {normalized}: {exc}"
        ) from exc
    evidence_task = evidence.get("task") if isinstance(evidence, dict) else None
    if not isinstance(evidence_task, dict):
        raise SystemExit(
            f"Archive review_file target is missing a task object: {normalized}"
        )
    if str(evidence_task.get("id") or "").strip() != task_id:
        raise SystemExit(
            f"Archive review_file target task.id does not match {task_id}: {normalized}"
        )
    if str(evidence_task.get("review_file") or "").strip() != normalized:
        raise SystemExit(
            f"Archive review_file target task.review_file does not match {normalized}"
        )

    snapshot = task_archive_module.load_archived_snapshot(task_id)
    if snapshot is None:
        raise SystemExit(f"Unknown archived task: {task_id}")
    candidate_task = deepcopy(snapshot["task"])
    candidate_task["review_file"] = normalized
    try:
        validate_loop_completion_claim(candidate_task)
    except SystemExit as exc:
        raise SystemExit(
            f"Archive review_file target fails loop completion validation: {exc}"
        ) from exc
    return normalized, hashlib.sha256(resolved.read_bytes()).hexdigest()


def command_archive_correct_review_file(
    state: dict[str, Any],
    args: list[str],
) -> None:
    if len(args) < 3:
        raise SystemExit(
            "Usage: archive_correct_review_file "
            "<task-id> <repo-relative-review-file> <reason>"
        )
    task_id, review_file, reason = args[0], args[1], args[2]
    actor = current_actor()
    ensure_agent(actor)
    if actor != "Human/Ops":
        raise SystemExit(
            "Only Human/Ops can correct an archived task review_file"
        )
    if get_task(state, task_id) is not None:
        raise SystemExit(
            f"Cannot correct archive review_file while {task_id} is active"
        )
    normalized, digest = validate_archive_review_file_target(task_id, review_file)
    corrected = task_archive_module.correct_archived_task_review_file(
        task_id,
        normalized,
        actor=actor,
        reason=reason,
        evidence_sha256=digest,
        canonical_lock_held=True,
    )
    context = corrected["correction_context"]
    append_log(
        {
            "ts": context["corrected_at"],
            "agent": actor,
            "type": "archive_review_file_corrected",
            "task_id": task_id,
            "message": reason,
            "review_file": normalized,
            "evidence_sha256": digest,
        }
    )


def _normalized_repo_relative_json_path(raw: str, *, label: str) -> str:
    value = str(raw or "").strip().replace("\\", "/")
    path = PurePosixPath(value)
    if (
        not value
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.suffix != ".json"
    ):
        raise SystemExit(f"{label} must be a normalized repository-relative JSON path")
    return path.as_posix()


def _active_task_ancestors(
    state: Mapping[str, Any],
    task_id: str,
    *,
    visiting: set[str] | None = None,
) -> set[str]:
    tasks = {
        str(task.get("id") or ""): task
        for task in state.get("tasks", [])
        if isinstance(task, Mapping) and str(task.get("id") or "")
    }
    if task_id not in tasks:
        raise SystemExit(f"Proof ownership references inactive task: {task_id}")
    visiting = set(visiting or ())
    if task_id in visiting:
        raise SystemExit(f"Proof ownership dependency cycle includes {task_id}")
    visiting.add(task_id)
    ancestors: set[str] = set()
    for dependency_id in tasks[task_id].get("depends_on", []) or []:
        dependency_id = str(dependency_id or "").strip()
        if not dependency_id:
            continue
        ancestors.add(dependency_id)
        if dependency_id in tasks:
            ancestors.update(
                _active_task_ancestors(
                    state,
                    dependency_id,
                    visiting=visiting,
                )
            )
    return ancestors


def validate_active_proof_ownership(
    state: dict[str, Any],
    task_id: str,
    proof_ownership_file: str,
) -> dict[str, Any]:
    normalized = _normalized_repo_relative_json_path(
        proof_ownership_file,
        label="proof ownership file",
    )
    candidate = ROOT / normalized
    symlink_component = first_symlink_component(candidate)
    if symlink_component is not None:
        raise SystemExit(
            f"Proof ownership file cannot include a symlink component: "
            f"{symlink_component}"
        )
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(ROOT.resolve(strict=True))
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(
            f"Proof ownership file must be inside the command root: {normalized}"
        ) from exc
    if not resolved.is_file():
        raise SystemExit(f"Proof ownership file must be a regular file: {normalized}")
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"Proof ownership file is not readable JSON: {normalized}: {exc}"
        ) from exc
    required = {
        "schema_version",
        "program_id",
        "base_catalog_sha256",
        "generated_at",
        "delegations",
    }
    if not isinstance(payload, dict) or set(payload) != required:
        raise SystemExit("Proof ownership root contract is not exact")
    if payload.get("schema_version") != 1:
        raise SystemExit("Proof ownership schema_version must be 1")
    program_id = str(payload.get("program_id") or "").strip()
    base_catalog_sha256 = str(payload.get("base_catalog_sha256") or "").strip()
    if not program_id or not re.fullmatch(r"[0-9a-f]{64}", base_catalog_sha256):
        raise SystemExit("Proof ownership identity is invalid")

    task = get_task(state, task_id)
    if task is None:
        raise SystemExit(f"Unknown active task: {task_id}")
    guard = _validated_artifact_conflict_guard(task)
    if (
        str(task.get("program_id") or "").strip() != program_id
        or guard is None
        or guard["program_id"] != program_id
        or guard["catalog_sha256"] != base_catalog_sha256
    ):
        raise SystemExit(
            f"Proof ownership base catalog does not match active task {task_id}"
        )

    raw_delegations = payload.get("delegations")
    if not isinstance(raw_delegations, list) or not raw_delegations:
        raise SystemExit("Proof ownership delegations must be a non-empty list")
    delegation_fields = {
        "source_task_id",
        "proof",
        "owner_task_id",
        "final_witness_task_id",
        "reason",
    }
    task_delegations: list[dict[str, str]] = []
    identities: set[tuple[str, str]] = set()
    for index, raw in enumerate(raw_delegations):
        if not isinstance(raw, dict) or set(raw) != delegation_fields:
            raise SystemExit(
                f"Proof ownership delegation {index} contract is not exact"
            )
        delegation = {
            key: str(raw.get(key) or "").strip()
            for key in sorted(delegation_fields)
        }
        if any(not value for value in delegation.values()):
            raise SystemExit(
                f"Proof ownership delegation {index} contains an empty field"
            )
        identity = (
            delegation["source_task_id"],
            delegation["proof"],
        )
        if identity in identities:
            raise SystemExit("Proof ownership contains a duplicate delegation")
        identities.add(identity)
        if delegation["source_task_id"] != task_id:
            continue
        if delegation["proof"] not in (task.get("proof_required") or []):
            raise SystemExit(
                f"Delegated proof is not required by active task {task_id}"
            )
        owner_id = delegation["owner_task_id"]
        witness_id = delegation["final_witness_task_id"]
        if task_id not in _active_task_ancestors(state, owner_id):
            raise SystemExit(
                f"Proof owner {owner_id} is not a descendant of {task_id}"
            )
        if (
            owner_id != witness_id
            and owner_id not in _active_task_ancestors(state, witness_id)
        ):
            raise SystemExit(
                f"Proof witness {witness_id} is not a descendant of {owner_id}"
            )
        task_delegations.append(delegation)
    if not task_delegations:
        raise SystemExit(
            f"Proof ownership file has no delegation for active task {task_id}"
        )

    return {
        "schema_version": 1,
        "program_id": program_id,
        "base_catalog_sha256": base_catalog_sha256,
        "proof_ownership_file": normalized,
        "proof_ownership_sha256": hashlib.sha256(resolved.read_bytes()).hexdigest(),
        "delegations": task_delegations,
    }


def command_attach_proof_ownership(
    state: dict[str, Any],
    args: list[str],
) -> None:
    if len(args) < 3:
        raise SystemExit(
            "Usage: attach_proof_ownership "
            "<task-id> <repo-relative-proof-ownership-file> <reason>"
        )
    task_id, proof_ownership_file, reason = args[0], args[1], args[2]
    actor = current_actor()
    ensure_agent(actor)
    if actor != "Human/Ops":
        raise SystemExit(
            "Only Human/Ops can attach program proof ownership"
        )
    context = validate_active_proof_ownership(
        state,
        task_id,
        proof_ownership_file,
    )
    task = get_task(state, task_id)
    assert task is not None
    immutable = {
        key: context[key]
        for key in (
            "schema_version",
            "program_id",
            "base_catalog_sha256",
            "proof_ownership_file",
            "proof_ownership_sha256",
            "delegations",
        )
    }
    existing = task.get("proof_ownership")
    if existing is not None:
        existing_immutable = {
            key: existing.get(key)
            for key in immutable
        } if isinstance(existing, dict) else {}
        if existing_immutable != immutable:
            raise SystemExit(
                f"Active task {task_id} already has different proof ownership"
            )
    timestamp = iso_now()
    task["proof_ownership"] = {
        **immutable,
        "attached_by": actor,
        "attached_at": (
            existing.get("attached_at")
            if isinstance(existing, dict) and existing.get("attached_at")
            else timestamp
        ),
        "reason": reason,
    }
    task["last_update"] = timestamp
    task["next"] = (
        f"{reason} Delegated proof remains required from "
        + ", ".join(
            delegation["owner_task_id"]
            for delegation in context["delegations"]
        )
        + "; current task review must not claim that delegated proof as locally or "
        "hosted-complete."
    )
    append_log(
        {
            "ts": timestamp,
            "agent": actor,
            "type": "program_proof_ownership_attached",
            "task_id": task_id,
            "message": reason,
            "proof_ownership_file": context["proof_ownership_file"],
            "proof_ownership_sha256": context["proof_ownership_sha256"],
            "delegations": context["delegations"],
        }
    )


def command_prompt(state: dict[str, Any], _args: list[str]) -> None:
    print(build_onboarding_prompt(state))


def command_show(state: dict[str, Any], args: list[str]) -> None:
    if len(args) < 1:
        raise SystemExit("Usage: show <task-id>")
    task_id = args[0]
    resolver = task_resolver(deepcopy(state))
    source = resolver.source(task_id)
    active_task = resolver.get(task_id) if source == "active" else None
    if active_task is not None:
        payload = {
            "source": "active",
            "task": active_task,
        }
        print(
            json.dumps(
                payload,
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    snapshot = load_archived_snapshot(task_id)
    receipts = state.get(ARCHIVE_RECEIPTS_KEY) or {}
    facts = state.get(TERMINAL_FACTS_KEY) or {}
    if snapshot is not None:
        payload = {
            "source": "archive",
            "snapshot_path": archive_display_path(archive_task_path(task_id)),
            "snapshot": snapshot,
        }
        if task_id in receipts:
            payload["archive_receipt"] = deepcopy(receipts[task_id])
        if task_id in facts:
            payload["terminal_fact"] = deepcopy(facts[task_id])
        print(
            json.dumps(
                payload,
                indent=2,
                ensure_ascii=False,
            )
        )
        return
    if source == "terminal_fact":
        payload = {
            "source": "terminal_fact",
            "task": deepcopy(facts[task_id]),
            "archive_missing": True,
        }
        if task_id in receipts:
            payload["archive_receipt"] = deepcopy(receipts[task_id])
        print(
            json.dumps(
                payload,
                indent=2,
                ensure_ascii=False,
            )
        )
        return
    raise SystemExit(f"Unknown task: {task_id}")


def _emit_fail_closed(error: ActivityAuditInvariantError) -> None:
    print(
        json.dumps(
            {
                "status": "fail_closed",
                "diagnostic": error.diagnostic,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )


def load_supervisor_dispatch_batch(path_value: str) -> list[dict[str, Any]]:
    """Load one bounded, exact dispatch mutation packet from a regular file."""

    if not path_value:
        raise SystemExit(
            f"Usage: {SUPERVISOR_DISPATCH_BATCH_COMMAND} <absolute-payload-path>"
        )
    path = Path(os.path.expanduser(path_value))
    if not path.is_absolute():
        raise SystemExit("Supervisor dispatch batch payload path must be absolute")
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise SystemExit(f"Unable to inspect supervisor dispatch batch payload: {exc}") from exc
    if not stat.S_ISREG(metadata.st_mode) or path.is_symlink():
        raise SystemExit("Supervisor dispatch batch payload must be a non-symlink regular file")
    if metadata.st_size > 1024 * 1024:
        raise SystemExit("Supervisor dispatch batch payload exceeds 1 MiB")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Invalid supervisor dispatch batch payload: {exc}") from exc
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "mutations"}:
        raise SystemExit("Supervisor dispatch batch payload schema is not exact")
    if payload.get("schema_version") != SUPERVISOR_DISPATCH_BATCH_SCHEMA_VERSION:
        raise SystemExit("Unsupported supervisor dispatch batch schema version")
    mutations = payload.get("mutations")
    if (
        not isinstance(mutations, list)
        or not mutations
        or len(mutations) > SUPERVISOR_DISPATCH_BATCH_MAX_MUTATIONS
    ):
        raise SystemExit(
            "Supervisor dispatch batch mutations must contain between 1 and "
            f"{SUPERVISOR_DISPATCH_BATCH_MAX_MUTATIONS} rows"
        )

    allowed_commands = {"start", "progress", "note"}
    normalized: list[dict[str, Any]] = []
    seen_task_ids: set[str] = set()
    required_keys = {
        "actor",
        "command",
        "expected_statuses",
        "message",
        "run_id",
        "task_id",
        "workspace_path",
    }
    optional_keys = {
        "queue_event_id",
        "task_generation",
        "recovery_receipt_id",
    }
    allowed_keys = required_keys | optional_keys
    for index, mutation in enumerate(mutations):
        if not isinstance(mutation, dict):
            raise SystemExit(f"Supervisor dispatch batch row {index} schema is not exact")
        keys = set(mutation)
        if not required_keys.issubset(keys) or not keys.issubset(allowed_keys):
            raise SystemExit(f"Supervisor dispatch batch row {index} schema is not exact")
        row = {key: mutation.get(key) for key in required_keys}
        for field, limit in (
            ("actor", 80),
            ("command", 32),
            ("message", 4096),
            ("run_id", 256),
            ("task_id", 256),
            ("workspace_path", 4096),
        ):
            value = row[field]
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise SystemExit(
                    f"Supervisor dispatch batch row {index} has invalid {field}"
                )
            row[field] = value.strip()
        for opt_field in ("queue_event_id", "recovery_receipt_id"):
            if opt_field in mutation:
                opt_val = mutation.get(opt_field)
                if not isinstance(opt_val, str) or not opt_val.strip() or len(opt_val) > 256:
                    raise SystemExit(
                        f"Supervisor dispatch batch row {index} has invalid {opt_field}"
                    )
                row[opt_field] = opt_val.strip()
        if "task_generation" in mutation:
            gen_val = mutation.get("task_generation")
            if isinstance(gen_val, bool) or not isinstance(gen_val, int) or gen_val < 1:
                raise SystemExit(
                    f"Supervisor dispatch batch row {index} has invalid task_generation"
                )
            row["task_generation"] = gen_val
        if row["command"] not in allowed_commands:
            raise SystemExit(
                f"Supervisor dispatch batch row {index} command is not dispatch-safe"
            )
        expected_statuses = row["expected_statuses"]
        if (
            not isinstance(expected_statuses, list)
            or not expected_statuses
            or len(expected_statuses) > 4
            or any(
                not isinstance(value, str)
                or not value.strip()
                or len(value) > 64
                for value in expected_statuses
            )
        ):
            raise SystemExit(
                f"Supervisor dispatch batch row {index} has invalid expected_statuses"
            )
        row["expected_statuses"] = sorted(
            {str(value).strip().lower() for value in expected_statuses}
        )
        task_id = str(row["task_id"])
        if task_id in seen_task_ids:
            raise SystemExit(
                f"Supervisor dispatch batch repeats task mutation: {task_id}"
            )
        seen_task_ids.add(task_id)
        normalized.append(row)
    return normalized


@contextmanager
def supervisor_dispatch_mutation_environment(mutation: Mapping[str, Any]):
    """Bind one batch row to the exact worker lease it claims."""

    bindings = {
        "AI_NAME": str(mutation["actor"]),
        "ORCH_RUN_ID": str(mutation["run_id"]),
        "ORCH_TASK_ID": str(mutation["task_id"]),
        "PANTHEON_WORKTREE_ROOT": str(mutation["workspace_path"]),
        "ORCH_WORKSPACE_PATH": str(mutation["workspace_path"]),
    }
    previous = {name: os.environ.get(name) for name in bindings}
    try:
        os.environ.update(bindings)
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        _clear_status_command_lease_binding()


def _strict_positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 1 else None


def _canonical_worker_recovery_receipt_in_state(
    state: Mapping[str, Any],
    task: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    pointer = task.get(WORKER_RECOVERY_TASK_KEY)
    receipts = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
    if not isinstance(pointer, Mapping) or not isinstance(receipts, Mapping):
        return None
    receipt_id = str(pointer.get("receipt_id") or "").strip()
    receipt = receipts.get(receipt_id)
    if not receipt_id or not isinstance(receipt, Mapping):
        return None
    if (
        str(receipt.get("receipt_id") or "").strip() != receipt_id
        or str(receipt.get("task_id") or "").strip() != str(task.get("id") or "").strip()
        or str(pointer.get("status") or "").strip() != str(receipt.get("status") or "").strip()
    ):
        return None
    return receipt


def _is_historical_materialized_recovery_pointer(
    task: Mapping[str, Any],
    expected_generation: int,
) -> bool:
    """Return True only for a well-formed materialized pointer from a prior generation."""

    pointer = task.get(WORKER_RECOVERY_TASK_KEY)
    if not isinstance(pointer, Mapping):
        return False
    if str(pointer.get("status") or "").strip() != "materialized":
        return False
    if not str(pointer.get("receipt_id") or "").strip():
        return False
    rep_gen = _strict_positive_int(pointer.get("replacement_generation"))
    return rep_gen is not None and 1 <= rep_gen < expected_generation


def _normalize_logical_actor_for_config(
    name: Any,
    config: Mapping[str, Any] | None = None,
) -> str:
    if not isinstance(name, str):
        return ""
    trimmed = name.strip()
    if not trimmed:
        return ""
    if isinstance(config, Mapping):
        agents = config.get("agents")
        norm_id = re.sub(r"[^a-z0-9]+", "_", trimmed.lower()).strip("_")
        if isinstance(agents, Mapping) and norm_id in agents:
            agent_cfg = agents.get(norm_id)
            if isinstance(agent_cfg, Mapping):
                slot_parent = str(agent_cfg.get("dispatch_slot_for") or "").strip()
                if slot_parent:
                    parent_norm = re.sub(r"[^a-z0-9]+", "_", slot_parent.lower()).strip("_")
                    parent_cfg = agents.get(parent_norm) if parent_norm else None
                    if isinstance(parent_cfg, Mapping) and parent_cfg.get("display_name"):
                        return normalize_logical_actor(str(parent_cfg.get("display_name")))
                    return normalize_logical_actor(slot_parent)
                disp = str(agent_cfg.get("display_name") or "").strip()
                if disp:
                    return normalize_logical_actor(disp)
    return normalize_logical_actor(trimmed)


def _validate_supervisor_dispatch_batch_authority(
    state: Mapping[str, Any],
    task: Mapping[str, Any],
    mutation: Mapping[str, Any],
    runtime_snapshot: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
) -> None:
    """Revalidate exact queue, run, lease, generation, and recovery receipt authority."""

    task_id = str(mutation["task_id"])
    actor = str(mutation["actor"])
    actor_norm = _normalize_logical_actor_for_config(actor, config)
    if not actor_norm:
        raise RuntimeError(
            f"Supervisor dispatch batch invalid actor {actor!r} for {task_id}"
        )
    reviewer_norm = _normalize_logical_actor_for_config(task.get("reviewer"), config)
    expected_run_id = str(mutation["run_id"]).strip()
    current_generation = task_assignment_generation(dict(task))
    if "task_generation" in mutation:
        mutation_generation = mutation["task_generation"]
        if (
            isinstance(mutation_generation, bool)
            or not isinstance(mutation_generation, int)
            or mutation_generation != current_generation
        ):
            raise RuntimeError(
                f"Supervisor dispatch batch generation mismatch for {task_id}: "
                f"{mutation_generation!r} != {current_generation}"
            )

    binding = getattr(_STATUS_COMMAND_LEASE_LOCAL, "binding", None)
    raw_mutation_qid = mutation.get("queue_event_id")
    raw_mutation_eid = mutation.get("event_id")
    if (
        (raw_mutation_qid is not None and not isinstance(raw_mutation_qid, str))
        or (raw_mutation_eid is not None and not isinstance(raw_mutation_eid, str))
    ):
        raise RuntimeError(
            f"Supervisor dispatch batch invalid queue_event_id for {task_id}"
        )
    mutation_queue_event_id = str(raw_mutation_qid or "").strip()
    mutation_event_id = str(raw_mutation_eid or "").strip()
    if (
        mutation_queue_event_id
        and mutation_event_id
        and mutation_queue_event_id != mutation_event_id
    ):
        raise RuntimeError(
            f"Supervisor dispatch batch queue binding mismatch for {task_id}: "
            f"{mutation_event_id} != {mutation_queue_event_id}"
        )
    mutation_queue_event_id = mutation_queue_event_id or mutation_event_id
    mutation_receipt_id = str(mutation.get("recovery_receipt_id") or "").strip()
    has_runtime_binding = (
        isinstance(binding, Mapping)
        or bool(mutation_queue_event_id)
        or bool(mutation_receipt_id)
    )

    intent_receipt_id = ""
    worker_receipt_id = ""
    nested_worker_receipt_id = ""
    record_receipt_id = ""
    queue_event_id = mutation_queue_event_id

    if has_runtime_binding:
        binding_queue_event_id = (
            str(binding.get("queue_event_id") or "").strip()
            if isinstance(binding, Mapping)
            else ""
        )
        if (
            mutation_queue_event_id
            and binding_queue_event_id
            and mutation_queue_event_id != binding_queue_event_id
        ):
            raise RuntimeError(
                f"Supervisor dispatch batch queue binding mismatch for {task_id}: "
                f"{mutation_queue_event_id} != {binding_queue_event_id}"
            )
        queue_event_id = mutation_queue_event_id or binding_queue_event_id
        if not queue_event_id:
            raise RuntimeError(
                f"Supervisor dispatch batch missing queue_event_id for {task_id}"
            )

        workers = runtime_snapshot.get("workers")
        worker = workers.get(expected_run_id) if isinstance(workers, Mapping) else None
        if not isinstance(worker, Mapping):
            raise RuntimeError(
                f"Supervisor dispatch batch missing worker {expected_run_id} for {task_id}"
            )
        if (
            str(worker.get("run_id") or "").strip() != expected_run_id
            or str(worker.get("task_id") or "").strip() != task_id
            or str(worker.get("queue_event_id") or "").strip() != queue_event_id
            or str(worker.get("status") or "").strip() not in ACTIVE_WORKER_LEASE_STATUSES
        ):
            raise RuntimeError(
                f"Supervisor dispatch batch stale worker lease {expected_run_id} for {task_id}"
            )
        now = datetime.now(timezone.utc)
        w_exp = _parse_utc_timestamp(worker.get("lease_expires_at"))
        if w_exp is None or now > w_exp:
            raise RuntimeError(
                f"Supervisor dispatch batch expired worker lease {expected_run_id} for {task_id}"
            )
        w_gen = worker.get("task_generation")
        if isinstance(w_gen, bool) or not isinstance(w_gen, int) or w_gen != current_generation:
            raise RuntimeError(
                f"Supervisor dispatch batch worker generation mismatch for {task_id}: "
                f"{w_gen!r} != {current_generation}"
            )
        nested_ok, nested_worker_receipt_id = validated_worker_nested_bindings(
            worker,
            event_id=queue_event_id,
            task_id=task_id,
            task_generation=current_generation,
        )
        if not nested_ok:
            raise RuntimeError(
                f"Supervisor dispatch batch worker nested binding conflict for {task_id}"
            )
        raw_req_snap = worker.get("request_snapshot")
        if raw_req_snap is not None and not isinstance(raw_req_snap, Mapping):
            raise RuntimeError(
                f"Supervisor dispatch batch invalid worker request_snapshot for {task_id}"
            )
        req_snap = raw_req_snap if isinstance(raw_req_snap, Mapping) else {}
        raw_req_meta = req_snap.get("metadata")
        if raw_req_meta is not None and not isinstance(raw_req_meta, Mapping):
            raise RuntimeError(
                f"Supervisor dispatch batch invalid worker request_snapshot.metadata for {task_id}"
            )
        req_meta = raw_req_meta if isinstance(raw_req_meta, Mapping) else {}
        raw_worker_meta = worker.get("metadata")
        if raw_worker_meta is not None and not isinstance(raw_worker_meta, Mapping):
            raise RuntimeError(
                f"Supervisor dispatch batch invalid worker metadata for {task_id}"
            )
        worker_meta = raw_worker_meta if isinstance(raw_worker_meta, Mapping) else {}

        saw_worker_actor = False
        for raw_w_actor in (
            worker.get("logical_agent_id") if "logical_agent_id" in worker else None,
            worker.get("agent_id") if "agent_id" in worker else None,
            worker.get("dispatch_slot_id") if "dispatch_slot_id" in worker else None,
            worker.get("target_agent") if "target_agent" in worker else None,
            req_snap.get("agent_id") if "agent_id" in req_snap else None,
            req_meta.get("logical_agent_id") if "logical_agent_id" in req_meta else None,
            req_meta.get("dispatch_slot_id") if "dispatch_slot_id" in req_meta else None,
            req_meta.get("target_display_name") if "target_display_name" in req_meta else None,
            worker_meta.get("logical_agent_id") if "logical_agent_id" in worker_meta else None,
            worker_meta.get("dispatch_slot_id") if "dispatch_slot_id" in worker_meta else None,
            worker_meta.get("target_display_name") if "target_display_name" in worker_meta else None,
        ):
            if raw_w_actor is None:
                continue
            saw_worker_actor = True
            if _normalize_logical_actor_for_config(raw_w_actor, config) != actor_norm:
                raise RuntimeError(
                    f"Supervisor dispatch batch worker actor mismatch for {task_id}: "
                    f"{raw_w_actor!r} != {actor!r}"
                )
        if not saw_worker_actor and "provider" in worker and worker.get("provider") is not None:
            if _normalize_logical_actor_for_config(worker.get("provider"), config) != actor_norm:
                raise RuntimeError(
                    f"Supervisor dispatch batch worker provider mismatch for {task_id}"
                )

        queue_obj = runtime_snapshot.get("queue")
        queue_events_map = (
            queue_obj.get("events") if isinstance(queue_obj, Mapping) else None
        )
        queue_record = (
            queue_events_map.get(queue_event_id)
            if isinstance(queue_events_map, Mapping)
            else None
        )
        if not isinstance(queue_record, Mapping):
            raise RuntimeError(
                f"Supervisor dispatch batch missing queue record {queue_event_id} for {task_id}"
            )
        if (
            str(queue_record.get("status") or "").strip() not in {"started", "waiting_approval"}
            or str(queue_record.get("run_id") or "").strip() != expected_run_id
            or str(queue_record.get("lease_owner") or "").strip() != expected_run_id
        ):
            raise RuntimeError(
                f"Supervisor dispatch batch stale queue lease {queue_event_id} for {task_id}"
            )
        q_exp = _parse_utc_timestamp(queue_record.get("lease_expires_at"))
        if q_exp is None or now > q_exp:
            raise RuntimeError(
                f"Supervisor dispatch batch expired queue lease {queue_event_id} for {task_id}"
            )
        raw_q_retry = queue_record.get("retry_parent_run_id")
        raw_q_approval = queue_record.get("approval_parent_run_id")
        raw_w_parent = worker.get("parent_run_id")
        if (
            (raw_q_retry is not None and not isinstance(raw_q_retry, str))
            or (raw_q_approval is not None and not isinstance(raw_q_approval, str))
            or (raw_w_parent is not None and not isinstance(raw_w_parent, str))
        ):
            raise RuntimeError(
                f"Supervisor dispatch batch malformed parent binding for {task_id}"
            )
        q_retry = str(raw_q_retry or "").strip()
        q_approval = str(raw_q_approval or "").strip()
        if q_retry and q_approval and q_retry != q_approval:
            raise RuntimeError(
                f"Supervisor dispatch batch conflicting queue parents for {task_id}"
            )
        q_parent = q_retry or q_approval
        w_parent = str(raw_w_parent or "").strip()
        if w_parent != q_parent or (w_parent and w_parent == expected_run_id):
            raise RuntimeError(
                f"Supervisor dispatch batch parent binding mismatch for {task_id}: "
                f"{w_parent!r} != {q_parent!r}"
            )
        if w_parent and not validated_retained_retry_ancestry(
            config,
            workers,
            start_parent_run_id=w_parent,
            expected_actor_norm=actor_norm,
            expected_role="owner",
            forbidden_run_id=expected_run_id,
            require_actor=False,
        ):
            raise RuntimeError(
                f"Supervisor dispatch batch invalid retained retry ancestry for {task_id}: "
                f"{w_parent!r}"
            )

        intent = queue_record.get("intent")
        if not isinstance(intent, Mapping):
            raise RuntimeError(
                f"Supervisor dispatch batch missing queue intent {queue_event_id} for {task_id}"
            )
        intent_ok, intent_receipt_id = validated_queue_intent_binding(
            queue_record,
            event_id=queue_event_id,
            task_id=task_id,
            task_generation=current_generation,
        )
        if not intent_ok:
            raise RuntimeError(
                f"Supervisor dispatch batch intent binding conflict for {task_id}"
            )
        intent_meta = (
            intent.get("metadata") if isinstance(intent.get("metadata"), Mapping) else {}
        )
        if (
            str(intent.get("reason") or "").strip() == "review_ready_dispatch"
            or str(queue_record.get("reason") or "").strip() == "review_ready_dispatch"
            or str(req_snap.get("reason") or "").strip() == "review_ready_dispatch"
        ):
            raise RuntimeError(
                f"Supervisor dispatch batch cannot use review_ready_dispatch for owner start on {task_id}"
            )
        intent_target = str(
            intent.get("target_display_name") or intent.get("target_agent") or ""
        ).strip()
        if not intent_target:
            raise RuntimeError(
                f"Supervisor dispatch batch intent actor mismatch for {task_id}"
            )
        for raw_ev_actor in (
            intent.get("target_agent") if "target_agent" in intent else None,
            intent.get("target_display_name") if "target_display_name" in intent else None,
            intent.get("delivery_endpoint_id") if "delivery_endpoint_id" in intent else None,
            intent_meta.get("logical_agent_id") if "logical_agent_id" in intent_meta else None,
            intent_meta.get("target_display_name") if "target_display_name" in intent_meta else None,
            intent_meta.get("dispatch_slot_id") if "dispatch_slot_id" in intent_meta else None,
            queue_record.get("target_agent") if "target_agent" in queue_record else None,
            queue_record.get("target_display_name") if "target_display_name" in queue_record else None,
            queue_record.get("delivery_endpoint_id") if "delivery_endpoint_id" in queue_record else None,
        ):
            if raw_ev_actor is None:
                continue
            if _normalize_logical_actor_for_config(raw_ev_actor, config) != actor_norm:
                raise RuntimeError(
                    f"Supervisor dispatch batch intent actor mismatch for {task_id}: "
                    f"{raw_ev_actor!r} != {actor!r}"
                )

        for other_id, other_record in queue_events_map.items():
            if str(other_id or "").strip() == queue_event_id or not isinstance(other_record, Mapping):
                continue
            if str(other_record.get("status") or "").strip() not in {"started", "waiting_approval"}:
                continue
            other_intent = other_record.get("intent")
            if isinstance(other_intent, Mapping):
                other_meta = (
                    other_intent.get("metadata")
                    if isinstance(other_intent.get("metadata"), Mapping)
                    else {}
                )
                if (
                    str(other_intent.get("task_id") or "").strip() == task_id
                    or str(other_meta.get("task_id") or "").strip() == task_id
                ):
                    raise RuntimeError(
                        f"Supervisor dispatch batch found ambiguous active queue lease {other_id} for {task_id}"
                    )

        worker_receipt_id = str(worker.get("recovery_receipt_id") or "").strip()
        record_receipt_id = str(queue_record.get("recovery_receipt_id") or "").strip()

    if isinstance(runtime_snapshot, Mapping) and has_unresolved_launch_reservation_for_candidate(
        runtime_snapshot,
        event_id=queue_event_id,
        task_id=task_id,
        run_id=expected_run_id,
        receipt_id=(
            mutation_receipt_id
            or intent_receipt_id
            or worker_receipt_id
            or nested_worker_receipt_id
            or record_receipt_id
        ),
        task_generation=current_generation,
        same_run_only=True,
    ):
        raise RuntimeError(
            f"Supervisor dispatch batch blocked by unresolved launch reservation "
            f"for {task_id} run {expected_run_id}"
        )

    any_runtime_receipt = any(
        (
            mutation_receipt_id,
            intent_receipt_id,
            worker_receipt_id,
            nested_worker_receipt_id,
            record_receipt_id,
        )
    )
    canonical_receipt = _canonical_worker_recovery_receipt_in_state(state, task)
    if (
        task.get(WORKER_RECOVERY_TASK_KEY) not in (None, {}, [])
        and canonical_receipt is None
        and (
            any_runtime_receipt
            or not _is_historical_materialized_recovery_pointer(
                task, current_generation
            )
        )
    ):
        raise RuntimeError(
            f"Supervisor dispatch batch canonical recovery pointer mismatch for {task_id}"
        )
    if any_runtime_receipt or canonical_receipt is not None:
        if not isinstance(canonical_receipt, Mapping):
            raise RuntimeError(
                f"Supervisor dispatch batch missing canonical recovery receipt for {task_id}"
            )
        receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
        receipt_status = str(canonical_receipt.get("status") or "").strip()
        if not receipt_id:
            raise RuntimeError(
                f"Supervisor dispatch batch recovery receipt {receipt_id or '?'} is missing receipt_id for {task_id}"
            )
        if receipt_status in {"held", "resolved"}:
            fence_gen = _strict_positive_int(canonical_receipt.get("fence_generation"))
            if any_runtime_receipt or fence_gen is None or fence_gen > current_generation:
                raise RuntimeError(
                    f"Supervisor dispatch batch historical recovery receipt {receipt_id} ({receipt_status}) mismatch for {task_id}"
                )
        elif receipt_status == "materialized":
            replacement = canonical_receipt.get("replacement")
            if not isinstance(replacement, Mapping):
                raise RuntimeError(
                    f"Supervisor dispatch batch recovery receipt {receipt_id} missing replacement for {task_id}"
                )
            rep_gen = _strict_positive_int(replacement.get("task_generation"))
            if rep_gen is None:
                raise RuntimeError(
                    f"Supervisor dispatch batch recovery receipt {receipt_id} has invalid replacement generation for {task_id}"
                )
            pointer = task.get(WORKER_RECOVERY_TASK_KEY)
            if (
                isinstance(pointer, Mapping)
                and pointer.get("replacement_generation") is not None
                and _strict_positive_int(pointer.get("replacement_generation")) != rep_gen
            ):
                raise RuntimeError(
                    f"Supervisor dispatch batch recovery pointer replacement_generation mismatch for {task_id}"
                )
            if rep_gen != current_generation:
                if any_runtime_receipt or not (1 <= rep_gen < current_generation):
                    raise RuntimeError(
                        f"Supervisor dispatch batch recovery receipt {receipt_id} generation mismatch for {task_id}: "
                        f"{rep_gen} != {current_generation}"
                    )
            else:
                raw_rec_role = canonical_receipt.get("recovery_role")
                if raw_rec_role is not None and (
                    not isinstance(raw_rec_role, str) or raw_rec_role.strip() != "owner"
                ):
                    raise RuntimeError(
                        f"Supervisor dispatch batch recovery role mismatch for {task_id}: "
                        f"{raw_rec_role!r} != 'owner'"
                    )
                raw_rep_role = replacement.get("role")
                if raw_rep_role is not None and (
                    not isinstance(raw_rep_role, str) or raw_rep_role.strip() != "owner"
                ):
                    raise RuntimeError(
                        f"Supervisor dispatch batch replacement role mismatch for {task_id}: "
                        f"{raw_rep_role!r} != 'owner'"
                    )
                has_rep_agent = "agent" in replacement and replacement.get("agent") is not None
                has_rep_target = (
                    "target_agent" in replacement and replacement.get("target_agent") is not None
                )
                if not has_rep_agent and not has_rep_target:
                    raise RuntimeError(
                        f"Supervisor dispatch batch replacement missing agent for {task_id}"
                    )
                for raw_rep_actor in (
                    replacement.get("agent") if has_rep_agent else None,
                    replacement.get("target_agent") if has_rep_target else None,
                    replacement.get("owner") if "owner" in replacement else None,
                    (
                        pointer.get("target_agent")
                        if isinstance(pointer, Mapping) and "target_agent" in pointer
                        else None
                    ),
                ):
                    if raw_rep_actor is None:
                        continue
                    if _normalize_logical_actor_for_config(raw_rep_actor, config) != actor_norm:
                        raise RuntimeError(
                            f"Supervisor dispatch batch replacement actor mismatch for {task_id}: "
                            f"{raw_rep_actor!r} != {actor!r}"
                        )
                if (
                    "reviewer" in replacement
                    and replacement.get("reviewer") is not None
                    and reviewer_norm
                    and _normalize_logical_actor_for_config(replacement.get("reviewer"), config)
                    != reviewer_norm
                ):
                    raise RuntimeError(
                        f"Supervisor dispatch batch replacement reviewer mismatch for {task_id}"
                    )
                if mutation_receipt_id and mutation_receipt_id != receipt_id:
                    raise RuntimeError(
                        f"Supervisor dispatch batch mutation receipt mismatch for {task_id}: "
                        f"{mutation_receipt_id} != {receipt_id}"
                    )
                if has_runtime_binding:
                    if intent_receipt_id != receipt_id or worker_receipt_id != receipt_id:
                        raise RuntimeError(
                            f"Supervisor dispatch batch runtime receipt mismatch for {task_id}"
                        )
                    if nested_worker_receipt_id and nested_worker_receipt_id != receipt_id:
                        raise RuntimeError(
                            f"Supervisor dispatch batch worker nested receipt mismatch for {task_id}"
                        )
                    if record_receipt_id and record_receipt_id != receipt_id:
                        raise RuntimeError(
                            f"Supervisor dispatch batch queue record receipt mismatch for {task_id}"
                        )
                    if str(replacement.get("queue_event_id") or "").strip() != queue_event_id:
                        raise RuntimeError(
                            f"Supervisor dispatch batch receipt queue mismatch for {task_id}: "
                            f"{replacement.get('queue_event_id')!r} != {queue_event_id!r}"
                        )
                replacement_run_id = str(replacement.get("worker_run_id") or "").strip()
                if replacement_run_id != expected_run_id:
                    if not (
                        has_runtime_binding
                        and worker_run_matches_recovery_replacement(
                            runtime_snapshot,
                            receipt_id=receipt_id,
                            task_id=task_id,
                            task_generation=current_generation,
                            queue_event_id=queue_event_id,
                            replacement_run_id=replacement_run_id,
                            candidate_run_id=expected_run_id,
                            config=config,
                            expected_actor=actor_norm,
                            expected_role="owner",
                        )
                    ):
                        raise RuntimeError(
                            f"Supervisor dispatch batch receipt run mismatch for {task_id}: "
                            f"{replacement.get('worker_run_id')!r} != {expected_run_id!r}"
                        )
                elif has_runtime_binding and not worker_run_matches_recovery_replacement(
                    runtime_snapshot,
                    receipt_id=receipt_id,
                    task_id=task_id,
                    task_generation=current_generation,
                    queue_event_id=queue_event_id,
                    replacement_run_id=replacement_run_id,
                    candidate_run_id=expected_run_id,
                    config=config,
                    expected_actor=actor_norm,
                    expected_role="owner",
                ):
                    raise RuntimeError(
                        f"Supervisor dispatch batch invalid recovery root state for {task_id}: "
                        f"{expected_run_id!r}"
                    )
        else:
            raise RuntimeError(
                f"Supervisor dispatch batch recovery receipt {receipt_id} is not materialized ({receipt_status}) for {task_id}"
            )


def run_supervisor_dispatch_batch(
    state: dict[str, Any],
    mutations: list[dict[str, Any]],
    *,
    commands: Mapping[str, Any],
    runtime_snapshot: Mapping[str, Any],
    config: dict[str, Any],
) -> None:
    """Apply dispatch status CAS rows to one in-memory canonical snapshot."""

    for mutation in mutations:
        task_id = str(mutation["task_id"])
        actor = str(mutation["actor"])
        command = str(mutation["command"])
        task = get_task(state, task_id)
        if task is None:
            raise RuntimeError(f"Supervisor dispatch batch task is missing: {task_id}")
        if pending_review_decision_intent(task) is not None:
            raise RuntimeError(
                f"Supervisor dispatch batch is fenced by pending review decision "
                f"intent for {task_id}"
            )
        if str(task.get("owner") or "").strip() != actor:
            raise RuntimeError(
                f"Supervisor dispatch batch owner CAS failed for {task_id}: "
                f"{task.get('owner')} != {actor}"
            )
        current_status = str(task.get("status") or "").strip().lower()
        if current_status not in set(mutation["expected_statuses"]):
            raise RuntimeError(
                f"Supervisor dispatch batch status CAS failed for {task_id}: "
                f"{current_status or 'missing'} not in {mutation['expected_statuses']}"
            )
        command_args = [task_id, str(mutation["message"])]
        with supervisor_dispatch_mutation_environment(mutation):
            validate_active_status_command_lease(
                command,
                command_args,
                runtime_state_snapshot=runtime_snapshot,
                config_snapshot=config,
            )
            validate_bound_status_command_task_authority(
                state, command, command_args
            )
            _validate_supervisor_dispatch_batch_authority(
                state,
                task,
                mutation,
                runtime_snapshot,
                config=config,
            )
            commands[command](state, command_args)












def canonical_external_mutation_preflight(
    command: str,
    args: list[str],
) -> dict[str, Any]:
    """Snapshot one task under shared locks, then do all external I/O unlocked."""

    task_id = args[0] if args else ""

    def read_task_snapshot() -> dict[str, Any]:
        with canonical_task_state_lock(shared=True):
            with authoritative_task_state_transaction():
                state = load_state()
                task = get_task(state, task_id)
                if task is None:
                    if command == "reopen" and has_terminal_fact(state, task_id):
                        raise SystemExit(
                            f"Task {task_id} is terminal and cannot be reopened in place. "
                            f"Create a new follow-up task that references {task_id}."
                        )
                    raise SystemExit(f"Unknown task: {task_id}")
                return deepcopy(task)

    config = load_config()
    with runtime_state_lock(config, shared=True):
        validate_active_status_command_lease(command, args)
        task_snapshot = read_task_snapshot()

    # No runtime, task-state, or audit lock is held beyond this point.
    return prepare_external_mutation_preflight(command, task_snapshot, args)


def run_two_phase_review_decision(
    command: str,
    args: list[str],
    preflight: Mapping[str, Any],
) -> dict[str, Any]:
    """Reserve -> unlock GitHub -> CAS finalize for PR approve/reopen."""

    config = load_config()
    reserved_task: dict[str, Any]
    with runtime_state_lock(config, shared=True):
        validate_active_status_command_lease(command, args)
        with canonical_task_state_lock(shared=False):
            with authoritative_task_state_transaction():
                state = load_state()
                task_id = args[0] if args else ""
                task = get_task(state, task_id)
                if task is None:
                    raise SystemExit(f"Unknown task: {task_id}")
                enforce_pending_review_decision_fence(
                    task,
                    command=command,
                    args=args,
                    allow_matching_resume=True,
                )
                validate_bound_status_command_task_authority(state, command, args)
                reserved_task = reserve_review_decision_intent(
                    state,
                    command=command,
                    args=args,
                    preflight=preflight,
                )

    # This is the only network-writing phase. No runtime, canonical task, or
    # activity lock is held here.
    try:
        external_result = execute_review_decision_intent(reserved_task)
    except ReviewIntentAdmissionInvalid as exc:
        # Re-admission is read-only and runs before bridge_review_decision, so
        # this is the one failure class that can safely release the fence.
        # Any bridge failure may be partial and intentionally leaves the same
        # nonce pending for an idempotent retry.
        with runtime_state_lock(config, shared=True):
            validate_active_status_command_lease(command, args)
            with canonical_task_state_lock(shared=False):
                with authoritative_task_state_transaction():
                    state = load_state()
                    aborted_state = abort_review_decision_intent(
                        state,
                        command=command,
                        args=args,
                        nonce=exc.nonce,
                    )
        refresh_derived_status_views_if_current(aborted_state)
        raise SystemExit(str(exc)) from exc

    committed_state: dict[str, Any]
    with runtime_state_lock(config, shared=True):
        validate_active_status_command_lease(command, args)
        with canonical_task_state_lock(shared=False):
            with authoritative_task_state_transaction():
                state = load_state()
                validate_bound_status_command_task_authority(state, command, args)
                committed_state = finalize_review_decision_intent(
                    state,
                    command=command,
                    args=args,
                    external_result=external_result,
                )
    refresh_derived_status_views_if_current(committed_state)
    return committed_state


def main(argv: list[str]) -> int:
    validate_status_command_runtime_binding()
    validate_status_root_binding()

    command = argv[1] if len(argv) > 1 else "sync"
    args = argv[2:]

    if command == "dependency-contract":
        return run_dependency_contract_batch(args)

    if command == "recover-briefs":
        return run_recover_briefs(args)

    read_only_commands = {
        "prompt": command_prompt,
        "show": command_show,
    }

    commands = {
        "assign": command_assign,
        "set-brief": command_set_brief,
        "start": command_start,
        "progress": command_progress,
        "note": command_note,
        "milestone": command_milestone,
        "dependency-track": command_dependency_track,
        "execution-resource": command_execution_resource,
        "artifact-contract": command_artifact_contract,
        "reopen": command_reopen,
        "resume_integration": command_resume_integration,
        "handoff": command_handoff,
        "blocker": command_blocker,
        "done": command_done,
        "reconcile_merged_done": command_reconcile_merged_done,
        "supersede": command_supersede,
        "retire_archive_collision": command_retire_archive_collision,
        "approve": command_approve,
        "operator_accept": command_operator_accept,
        "record_terminal_fact": command_record_terminal_fact,
        "archive_reconcile": command_archive_reconcile,
        "archive_collision_fence": command_archive_collision_fence,
        "archive_correct_review_file": command_archive_correct_review_file,
        "attach_proof_ownership": command_attach_proof_ownership,
        "sync": command_sync,
    }

    if command == SUPERVISOR_DISPATCH_BATCH_COMMAND:
        if len(args) != 1:
            raise SystemExit(
                f"Usage: {SUPERVISOR_DISPATCH_BATCH_COMMAND} <absolute-payload-path>"
            )
        # Payload/config reads and command-runtime git validation happen before
        # the global lock order begins.  The transaction below is strictly:
        # runtime_admission(shared) -> task_state(exclusive) -> activity_audit.
        mutations = load_supervisor_dispatch_batch(args[0])
        config = load_config()
        committed_state: dict[str, Any] | None = None
        with runtime_state_lock(config, shared=True):
            runtime_snapshot = load_runtime_state_snapshot(config)
            with canonical_task_state_lock(shared=False):
                with authoritative_task_state_transaction():
                    state = load_state()
                    recover_status_archive_outbox(state)
                    recover_status_activity_outbox(state)
                    with buffer_activity_events():
                        run_supervisor_dispatch_batch(
                            state,
                            mutations,
                            commands=commands,
                            runtime_snapshot=runtime_snapshot,
                            config=config,
                        )
                        sync_all(state, refresh_views=False)
                    committed_state = deepcopy(state)
        if committed_state is not None:
            refresh_derived_status_views_if_current(committed_state)
        print(
            json.dumps(
                {
                    "status": "committed",
                    "mutation_count": len(mutations),
                    "task_ids": [mutation["task_id"] for mutation in mutations],
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        )
        return 0

    if command == DEV_BRIDGE_BATCH_MATERIALIZE_COMMAND:
        if len(args) != 1:
            raise SystemExit(
                f"Usage: {DEV_BRIDGE_BATCH_MATERIALIZE_COMMAND} <absolute-payload-path>"
            )
        # Same lock order as every other governed mutation:
        # runtime_admission(shared) -> task_state(exclusive) -> activity_audit.
        # Every packet task row is applied to one in-memory
        # snapshot and reaches the journal/status file through exactly one
        # save at the bottom of the transaction, so a failure on any row -- or
        # the process dying before that save -- leaves zero rows committed.
        batch = load_dev_bridge_materialize_batch(args[0])
        verify_signed_dev_bridge_packet(batch)
        committed_state: dict[str, Any] | None = None
        commit_happened = False
        config = load_config()
        with runtime_state_lock(config, shared=True):
            with canonical_task_state_lock(shared=False):
                with authoritative_task_state_transaction():
                    state = load_state()
                    verify_signed_dev_bridge_packet(batch, state=state)
                    validate_dev_bridge_batch_dependency_closure(state, batch)
                # Receipt, archive, activity and dashboard projections are
                # audit-only for packet materialization. Do not recover them
                # inside this command: recovery would add an unrelated journal
                # event and make a successful batch larger than one commit (or
                # make an immediate exact retry larger than zero). Preserve any
                # valid pending activity events in the next durable outbox.
                    pending_activity = state.get(STATUS_ACTIVITY_OUTBOX_KEY)
                    pending_events: list[dict[str, Any]] = []
                    if pending_activity not in (None, {}, []):
                        pending_events = deepcopy(
                            _validate_status_activity_outbox(pending_activity)["events"]
                        )
                    with buffer_activity_events() as activity_events:
                        activity_events.extend(pending_events)
                        results = run_dev_bridge_materialize_batch(
                            state, batch, commands=commands
                        )
                    # The one-shot operator authorization is itself canonical
                    # state, so even a fully pre-existing packet commits its
                    # nonce consumption exactly once. The activity-log outbox
                    # remains deferred so this is still one canonical commit.
                        sync_all(
                            state,
                            refresh_views=False,
                            defer_activity_recovery=True,
                        )
                        commit_happened = True
                    if commit_happened:
                        committed_state = deepcopy(state)
        if committed_state is not None:
            refresh_derived_status_views_if_current(committed_state)
        print(
            json.dumps(
                {
                    "status": "committed" if commit_happened else "replayed",
                    "packetId": batch["packet_id"],
                    "packetDigest": batch["packet_digest"],
                    "taskCount": len(results),
                    "taskIds": [item["task_id"] for item in results],
                    "changedTaskIds": [
                        item["task_id"] for item in results if item["changed"]
                    ],
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        )
        return 0

    if command == DEV_BRIDGE_BATCH_READBACK_COMMAND:
        if len(args) != 1:
            raise SystemExit(
                f"Usage: {DEV_BRIDGE_BATCH_READBACK_COMMAND} <absolute-payload-path>"
            )
        if str(os.environ.get(TASK_STATE_STORE_MODE_ENV) or "").strip().lower() != "authoritative":
            raise SystemExit(
                "Dev bridge materialize readback requires authoritative task-state mode"
            )
        batch = load_dev_bridge_materialize_batch(args[0])
        try:
            with canonical_task_state_lock(shared=True, nonblocking=True):
                with authoritative_task_state_transaction():
                    state = load_state()
                    results = read_dev_bridge_materialized_batch(state, batch)
                    transaction = getattr(
                        _TASK_STATE_TRANSACTION_LOCAL, "transaction", None
                    )
                    snapshot = (
                        transaction.load_snapshot()
                        if transaction is not None
                        else load_snapshot(
                            _task_state_event_path("authoritative")
                        )
                    )
        except BlockingIOError:
            _emit_fail_closed(
                ActivityAuditInvariantError(
                    "canonical task-state lock is busy",
                    invariant="status_task_lock_busy",
                    evidence={
                        "command": command,
                        "lock_path": str(canonical_task_state_lock_path(STATUS_FILE)),
                    },
                )
            )
            return 75
        pending_projections = [
            key
            for key in (STATUS_ARCHIVE_OUTBOX_KEY, STATUS_ACTIVITY_OUTBOX_KEY)
            if state.get(key) not in (None, {}, [])
        ]
        print(
            json.dumps(
                {
                    "status": "verified",
                    "packetId": batch["packet_id"],
                    "packetDigest": batch["packet_digest"],
                    "taskIds": [item["taskId"] for item in results],
                    "tasks": results,
                    "pendingAuditProjections": pending_projections,
                    "checkpoint": {
                        "eventCount": snapshot.get("event_count"),
                        "lastEventId": snapshot.get("last_event_id"),
                        "stateSha256": snapshot.get("state_sha256"),
                    },
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        )
        return 0

    if command == "recover":
        if args:
            raise SystemExit("Usage: recover")
        committed_state: dict[str, Any] | None = None
        try:
            config = load_config()
            with runtime_state_lock(config, shared=True):
                with canonical_task_state_lock(shared=False, nonblocking=True):
                    with authoritative_task_state_transaction():
                        state = load_state()
                        pending_planes = [
                            key
                            for key in (
                                STATUS_ARCHIVE_OUTBOX_KEY,
                                STATUS_ACTIVITY_OUTBOX_KEY,
                            )
                            if state.get(key) not in (None, {}, [])
                        ]
                        try:
                            archive_recovered = recover_status_archive_outbox(state)
                            activity_recovered = recover_status_activity_outbox(state)
                            if archive_recovered or activity_recovered:
                                committed_state = deepcopy(state)
                        except ActivityAuditInvariantError:
                            raise
                        except RuntimeError as exc:
                            raise ActivityAuditInvariantError(
                                "canonical status recovery failed integrity checks",
                                invariant="status_recovery_integrity",
                                evidence={
                                    "command": command,
                                    "pending_planes": pending_planes,
                                    "error": str(exc),
                                },
                            ) from exc
        except BlockingIOError:
            _emit_fail_closed(
                ActivityAuditInvariantError(
                    "canonical task-state lock is busy",
                    invariant="status_task_lock_busy",
                    evidence={
                        "command": command,
                        "lock_path": str(canonical_task_state_lock_path(STATUS_FILE)),
                    },
                )
            )
            return 75
        except ActivityAuditInvariantError as exc:
            _emit_fail_closed(exc)
            return 2
        if committed_state is not None:
            try:
                refresh_derived_status_views_if_current(committed_state)
            except ActivityAuditInvariantError as exc:
                _emit_fail_closed(exc)
                return 2
        print(
            json.dumps(
                {
                    "status": (
                        "recovered"
                        if archive_recovered or activity_recovered
                        else "no_pending_recovery"
                    ),
                    "archive_outbox_recovered": archive_recovered,
                    "activity_outbox_recovered": activity_recovered,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        )
        return 0

    if command in read_only_commands:
        # Read-only commands must never join the writer convoy or mutate
        # recovery state. Writers/supervisor own outbox recovery; a reader
        # reports a bounded fail-closed diagnostic instead.
        try:
            with canonical_task_state_lock(shared=True, nonblocking=True):
                state = load_state()
                pending_planes = [
                    key
                    for key in (
                        STATUS_ARCHIVE_OUTBOX_KEY,
                        STATUS_ACTIVITY_OUTBOX_KEY,
                    )
                    if state.get(key) not in (None, {}, [])
                ]
                if pending_planes:
                    raise ActivityAuditInvariantError(
                        "canonical status recovery is pending",
                        invariant="status_recovery_pending",
                        evidence={"pending_planes": pending_planes},
                    )
                read_only_commands[command](state, args)
        except BlockingIOError as exc:
            _emit_fail_closed(
                ActivityAuditInvariantError(
                    "canonical task-state lock is busy",
                    invariant="status_task_lock_busy",
                    evidence={
                        "command": command,
                        "lock_path": str(canonical_task_state_lock_path(STATUS_FILE)),
                    },
                )
            )
            return 75
        except ActivityAuditInvariantError as exc:
            _emit_fail_closed(exc)
            return 2
        return 0

    if command not in commands:
        raise SystemExit(f"Unknown command: {command}")

    external_preflight = (
        canonical_external_mutation_preflight(command, args)
        if command in EXTERNAL_MUTATION_COMMANDS and (command != "archive_reconcile" or len(args) == 3)
        else None
    )

    if (
        command in {"approve", "operator_accept", "reopen"}
        and external_preflight is not None
        and external_preflight.get(REVIEW_DECISION_BRIDGE_REQUIRED_KEY)
    ):
        run_two_phase_review_decision(command, args, external_preflight)
        return 0

    def run_mutation() -> dict[str, Any] | None:
        state = load_state()
        task_id = args[0] if args else ""
        task = get_task(state, task_id) if task_id else None
        if task is not None:
            enforce_pending_review_decision_fence(
                task,
                command=command,
                args=args,
            )
        if external_preflight is not None:
            task = get_task(state, task_id)
            if task is None:
                raise SystemExit(f"Unknown task: {task_id}")
            validate_external_mutation_preflight(
                command,
                task,
                external_preflight,
            )
        if local_human_ops_requested():
            dev_bridge_replay_ledger(state)
        validate_bound_status_command_task_authority(state, command, args)
        recover_status_archive_outbox(state)
        recover_status_activity_outbox(state)
        with bound_external_mutation_preflight(external_preflight):
            with buffer_activity_events():
                command_result = commands[command](state, args)
                if command_result is False:
                    return None
                sync_all(state, refresh_views=False)
        return deepcopy(state)

    committed_state: dict[str, Any] | None
    config = load_config()
    with runtime_state_lock(config, shared=True):
        if str(os.environ.get("ORCH_RUN_ID") or "").strip():
            validate_active_status_command_lease(command, args)
        with canonical_task_state_lock(shared=False):
            if not str(os.environ.get("ORCH_RUN_ID") or "").strip():
                validate_active_status_command_lease(command, args)
            with authoritative_task_state_transaction():
                committed_state = run_mutation()
    if committed_state is not None:
        refresh_derived_status_views_if_current(committed_state)
    return 0


if __name__ == "__main__":
    # Modules such as rewrite.task_contract lazily `import ai_status`; give them
    # this running module so worker lease state set here is visible there.
    sys.modules.setdefault("ai_status", sys.modules[__name__])
    raise SystemExit(main(sys.argv))
