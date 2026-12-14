#!/usr/bin/env python3
from __future__ import annotations

import argparse
import atexit
import faulthandler
import fcntl
import fnmatch
import hashlib
import itertools
import json
import math
import os
import random
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, NamedTuple
from zoneinfo import ZoneInfo

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from functools import wraps
from review_independence import (
    AGENT_FAMILIES,
    agent_family,
    attach_review_independence_exception,
    build_review_independence_exception,
    find_audited_manual_reviewer_recovery_exception,
    review_exception_capacity_evidence,
    validate_manual_review_independence_exception,
)
import model_rotation
import pi_runtime
import runtime_state as promotion_state
import auto_integrator_unblock_contract as unblock_contract
from approval_queue import prune_stale_approvals
from adapters import ADAPTERS, build_adapter
from adapters.base import DeliveryRequest
from common import (
    ACTIVITY_LOG_ARCHIVE_SUBDIR,
    DISPATCH_RETRY_LINEAGE_KEY,
    LockContentionError,
    RECOVERY_RETRY_LINEAGE_KEY,
    _activity_source_payload,
    _recent_activity_sources_unlocked,
    _trace_unrecorded_dispatch_chain_to_root,
    _trace_unrecorded_recovery_chain_to_root,
    _validated_recovery_worker_reason,
    _worker_matches_non_recovery_retry_ancestor,
    _worker_matches_retry_ancestor,
    _worker_parent_chain_reaches_replacement,
    _worker_parent_chain_reaches_replacement_with_lineage,
    activity_audit_lock_file,
    agent_config_for,
    bound_commit_subject,
    canonical_task_state_lock_file,
    canonical_task_state_identity,
    config_path,
    cmdline_is_worker_runner,
    current_pid_namespace,
    display_name_for,
    load_config,
    load_json,
    load_status,
    mark_dispatch_retry_lineage_requeued_from_started,
    mark_recovery_retry_lineage_requeued_from_started,
    new_runtime_id,
    first_symlink_component,
    normalize_agent_id,
    normalize_github_repo_slug,
    record_dispatch_retry_lineage_requeue,
    record_dispatch_retry_lineage_start,
    record_recovery_retry_lineage_requeue,
    record_recovery_retry_lineage_start,
    task_branch_matches,
    is_github_cli_auth_failure,
    resolved_coordinator_status_root,
    config_status_root,
    status_command_runtime_record_from_env,
    status_command_runtime_env,
    task_state_store_runtime_env,
    summarize_failure_reason,
    utc_now,
    validated_dispatch_retry_lineage,
    validated_queue_intent_binding,
    validated_recovery_retry_lineage,
    validated_worker_nested_bindings,
    WORKER_PROCESS_GENERATION_SCHEMA_VERSION,
    worker_process_generation_id,
    worker_retry_parent_matches_dispatch_lineage,
    worker_retry_parent_matches_recovery_replacement,
    worker_run_matches_recovery_replacement,
    write_failure_evidence,
    write_json,
    write_status,
    write_activity_log as _write_activity_log_immediate,
    worker_runtime_paths,
)
from dispatch_policy import (
    DISPATCH_STATUS_ACTIONS,
    REASON_OWNED_FINALIZE,
    REASON_OWNED_IN_PROGRESS,
    REASON_OWNED_READY,
    REASON_REVIEW_READY,
    build_delivery_admission_snapshot,
    dispatch_event_is_in_unchanged_cooldown,
    dispatch_reason_priority,
    evaluate_dispatch_candidate,
    evaluate_task_delivery_admission,
    dispatch_wait_blocks_target,
    inspect_dispatch_wait,
    is_execution_dispatch_reason,
    is_non_default_repository_finalization_pending,
    is_operator_exact_head_acceptance,
    normalized_status_set,
    ready_dispatch_settings,
    task_execution_resources,
    task_has_current_canonical_integration_receipt,
    task_review_requeue_is_materialized,
    validate_execution_resource_limits,
)
from multi_repo_registry import (
    artifact_repository_id,
    repository_configured_local_path,
    repository_local_path,
    repository_relative_artifact_path,
    repository_slug,
    repositories,
    resolve_repository,
    task_declared_target_repository,
    task_primary_repository_id,
    task_target_repository_id,
    validate_task_repository_scope,
)
from provider_permissions import probe_provider_auth
from rebase_helper import continue_or_skip_empty
from rewrite.worker_workspace import (
    _REUSABLE_DIRTY_PREFIXES,
    _archive_dirty_worktree,
    _branch_checked_out_in_root,
    _classify_worktree_dirt,
    _create_worker_worktree,
    _cleanup_registered_worker_worktrees,
    _existing_worktree_for_branch,
    _fetch_worker_base_ref,
    _git_dirty_entries,
    _git_ref_exists,
    _git_resolve_commit,
    _git_worktree_records,
    _lost_lease_replacement_may_recover_worktree,
    _merged_task_branches,
    _path_is_within,
    _paths_overlap,
    _quarantine_incomplete_worker_path,
    _refresh_reused_worker_worktree,
    _remove_worker_worktree,
    _restore_reused_index_split,
    _restore_reusable_scratch,
    _scan_process_paths_in_root,
    _staged_index_split_paths_matching_head,
    _task_id_slug,
    _worker_worktree_base_root,
    _worktree_last_activity_epoch,
    _worktree_record_branch,
    active_worker_workspace_roots,
    cleanup_inactive_worker_worktrees,
    isolated_workspace_commit_sha,
    prepare_worker_workspace,
    prune_orphan_worktrees,
    refresh_host_storage,
    resolve_worker_base_snapshot,
    validate_worker_repository_source,
    validate_worker_workspace_binding,
    worker_repository_base_ref,
    worker_request_repository_id,
    worker_task_branch,
    worker_task_worktree_path,
    worker_worktree_base_relation,
    worker_worktree_settings,
    worker_worktree_source_root,
    worker_workspace_task_id,
    worktree_cleanup_settings,
)
from runtime_state import (
    load_approval_state,
    load_runtime_state,
    load_runtime_state_snapshot,
    queue_event_by_id,
    queue_event_record,
    queue_events,
    runtime_state_lock,
    runtime_state_update,
    save_runtime_state,
    trim_terminal_queue_records,
)
import task_archive
from task_archive import (
    TaskResolver,
    archive_task_path_in_dir,
    archive_tasks_dir_for_status_root,
    compact_completion_tracks,
    completion_track_status,
    dependency_satisfied_for,
    dependency_track_for,
    load_archived_snapshot,
    read_task_archive_file_safe,
    task_from_archive_snapshot,
)
from watch_events import (
    _queue_delivery_event_locked,
    trim_seen_events,
)

# Supervisor Authority V2 modules.
from rewrite import concurrency as rewrite_concurrency
from rewrite import dispatch_admission as rewrite_dispatch_admission
from rewrite import integration_receipt
from rewrite import provider_health as rewrite_provider_health
from rewrite import task_machine as rewrite_task_machine
from rewrite import task_state_store as rewrite_task_state_store
from rewrite.task_state_store import (
    review_decision_task_digest as review_intent_recovery_task_digest,
)
from rewrite import worker_lifecycle as rewrite_worker_lifecycle
from rewrite.runtime_authority import validate_supervisor_launch_authority
from rewrite.task_identity import task_generation
from rewrite.task_contract import (
    _ai_status_module,
    requires_pr_delivery_binding,
    validate_reassignment_against_acceptance,
)
from rewrite.worker_recovery import (
    LOST_LEASE_RECEIPT_SCHEMA_VERSION,
    MAX_WORKER_RECOVERY_RECEIPTS,
    WORKER_RECOVERY_RECEIPTS_KEY,
    WORKER_RECOVERY_TASK_KEY,
    _canonical_worker_recovery_receipt,
    _prune_worker_recovery_receipts,
    _worker_recovery_activity_event,
    _worker_recovery_pointer,
    build_lost_lease_receipt,
    capture_worker_recovery_continuation,
    count_lost_worker_recovery_outcome,
    task_has_active_worker_recovery,
    task_has_pending_worker_recovery,
    validate_lost_lease_receipt,
    worker_recovery_continuation_text,
    worker_recovery_responsibility_is_obsolete,
    worker_recovery_workspace_facts,
)

# Review-decision-intent lost-lease recovery (this module's own; not a
# separate rewrite/ module -- see review_decision_intent_replay_eligible).
REVIEW_INTENT_RECOVERY_TASK_KEY = "review_decision_intent_recovery"
REVIEW_INTENT_RECOVERY_SCHEMA_VERSION = 1


def build_review_decision_intent_recovery_receipt(
    *,
    task_id: str,
    task_generation: int,
    task_digest: str,
    intent: Mapping[str, Any],
    detected_at: str | None = None,
) -> dict[str, Any]:
    """Build one typed, replay-stable receipt binding a lost review lease.

    Bound exactly to the pending intent's nonce/actor/command/message and to
    the task's current generation/digest, so a later stale intent, a
    different actor, or a changed task can never satisfy this receipt's
    currency check.
    """

    nonce = str(intent.get("nonce") or "")
    basis = {"task_id": task_id, "task_generation": task_generation, "nonce": nonce}
    digest = hashlib.sha256(
        json.dumps(basis, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": REVIEW_INTENT_RECOVERY_SCHEMA_VERSION,
        "receipt_id": f"review-intent-lease-{digest}",
        "task_id": task_id,
        "task_generation": task_generation,
        "task_digest": task_digest,
        "nonce": nonce,
        "actor": str(intent.get("actor") or ""),
        "command": str(intent.get("command") or ""),
        "message": str(intent.get("message") or ""),
        "detected_at": detected_at or utc_now(),
    }


def review_decision_intent_recovery_is_current(
    receipt: Any,
    *,
    task_id: str,
    task_generation: int,
    task_digest: str,
    intent: Mapping[str, Any] | None,
) -> bool:
    """Whether a recovery receipt still authorizes replaying this exact intent."""

    if not isinstance(receipt, Mapping) or not isinstance(intent, Mapping):
        return False
    if receipt.get("schema_version") != REVIEW_INTENT_RECOVERY_SCHEMA_VERSION:
        return False
    return (
        str(receipt.get("task_id") or "") == task_id
        and receipt.get("task_generation") == task_generation
        and str(receipt.get("task_digest") or "") == task_digest
        and str(receipt.get("nonce") or "") == str(intent.get("nonce") or "")
        and str(receipt.get("actor") or "") == str(intent.get("actor") or "")
        and str(receipt.get("command") or "") == str(intent.get("command") or "")
        and str(receipt.get("message") or "") == str(intent.get("message") or "")
    )




_DEFERRED_DISPATCH_STATUS_SYNCS: ContextVar[
    list[tuple[dict[str, Any], str | None, str | None]] | None
] = ContextVar("deferred_dispatch_status_syncs", default=None)
_DEFERRED_WORKER_RECOVERY_MATERIALIZATIONS: ContextVar[
    list["_WorkerRecoveryMaterialization"] | None
] = ContextVar("deferred_worker_recovery_materializations", default=None)
_DELIVERY_BATCH_DISPATCH_SYNCS: ContextVar[
    list[tuple[dict[str, Any], str | None, str | None]] | None
] = ContextVar("delivery_batch_dispatch_syncs", default=None)
_DELIVERY_BATCH_RECOVERY_PROJECTION_PENDING: ContextVar[list[bool] | None] = (
    ContextVar("delivery_batch_recovery_projection_pending", default=None)
)
_CYCLE_ATTEMPTED_DISPATCH_EVENT_IDS: ContextVar[set[str] | None] = ContextVar(
    "cycle_attempted_dispatch_event_ids", default=None
)
_DEFERRED_WORKER_TERMINATIONS: ContextVar[
    list[tuple[int, int]] | None
] = ContextVar(
    "deferred_worker_terminations",
    default=None,
)
_DEFERRED_AUTO_COMMIT_ARCHIVES: ContextVar[
    list[dict[str, Any]] | None
] = ContextVar(
    "deferred_auto_commit_archives",
    default=None,
)
_DEFERRED_ACTIVITY_EVENTS: ContextVar[
    list[tuple[dict[str, Any], dict[str, Any]]] | None
] = ContextVar(
    "deferred_supervisor_activity_events",
    default=None,
)
_CYCLE_METRICS: ContextVar[dict[str, Any] | None] = ContextVar(
    "supervisor_cycle_metrics",
    default=None,
)
_SCHEDULED_CYCLE_SAMPLE: ContextVar[dict[str, Any] | None] = ContextVar(
    "supervisor_scheduled_cycle_sample",
    default=None,
)
_RUNTIME_PHASE_RESERVATION: ContextVar[str | None] = ContextVar(
    "supervisor_runtime_phase_reservation",
    default=None,
)
_RUNTIME_PHASE_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    "supervisor_runtime_phase_context",
    default=None,
)


CYCLE_PHASE_METRICS_MAX = 64
CYCLE_BATCH_COUNT_MAX = 16
RUNTIME_PHASE_LAUNCH_INTENT_STALE_DEFAULT_SECONDS = 30.0
RUNTIME_PHASE_LAUNCH_INTENT_STALE_MAX_SECONDS = 300.0
REVIEW_REQUEUE_INTENT_KEY = "review_requeue_intent"
REVIEW_REQUEUE_INTENT_SCHEMA_VERSION = 1
AUTO_INTEGRATOR_UNBLOCK_REQUEST_SCHEMA = unblock_contract.REQUEST_SCHEMA
AUTO_INTEGRATOR_UNBLOCK_INBOX = unblock_contract.REQUEST_INBOX
AUTO_INTEGRATOR_UNBLOCK_RECEIPTS = unblock_contract.RECEIPT_ROOT
AUTO_INTEGRATOR_UNBLOCK_ARCHIVE = ".orchestrator/auto-integrator-unblock-archive"
AUTO_INTEGRATOR_UNBLOCK_DRAIN_MAX = 32


def write_activity_log(config: dict[str, Any], entry: dict[str, Any]) -> None:
    """Defer audit filesystem I/O while runtime admission is exclusive.

    The entry is copied at the call boundary so later runtime-state mutation
    cannot change the audit payload.  Outside a supervisor transaction the
    canonical writer is used immediately, preserving direct-call behavior.
    """

    deferred = _DEFERRED_ACTIVITY_EVENTS.get()
    if deferred is not None:
        deferred.append((config, deepcopy(entry)))
        return
    _write_activity_log_immediate(config, entry)


def _record_cycle_phase_elapsed(name: str, elapsed_seconds: float) -> None:
    """Accumulate one bounded phase timing for the active cycle.

    Phase names are source-owned constants passed to ``_safe_phase``.  Keeping
    one aggregate row per name avoids placing task ids, provider output, or an
    ever-growing timing history in runtime state.
    """

    metrics = _CYCLE_METRICS.get()
    if not isinstance(metrics, dict):
        return
    phases = metrics.setdefault("phases", {})
    if name not in phases and len(phases) >= CYCLE_PHASE_METRICS_MAX - 1:
        name = "other"
    row = phases.setdefault(
        name,
        {"count": 0, "elapsed_seconds": 0.0, "max_seconds": 0.0},
    )
    elapsed = max(0.0, float(elapsed_seconds))
    row["count"] = int(row.get("count", 0)) + 1
    row["elapsed_seconds"] = float(row.get("elapsed_seconds", 0.0)) + elapsed
    row["max_seconds"] = max(float(row.get("max_seconds", 0.0)), elapsed)


def _record_cycle_batch_count(name: str, count: int) -> None:
    metrics = _CYCLE_METRICS.get()
    if not isinstance(metrics, dict):
        return
    batches = metrics.setdefault("batch_counts", {})
    if name not in batches and len(batches) >= CYCLE_BATCH_COUNT_MAX - 1:
        name = "other"
    batches[name] = int(batches.get(name, 0)) + max(0, int(count))


def _record_cycle_runtime_lock_hold(elapsed_seconds: float) -> None:
    """Retain the longest *transaction* hold, never slow reserved phase work."""

    metrics = _CYCLE_METRICS.get()
    if not isinstance(metrics, dict):
        return
    metrics["runtime_lock_hold_seconds"] = max(
        float(metrics.get("runtime_lock_hold_seconds", 0.0)),
        max(0.0, float(elapsed_seconds)),
    )


@contextmanager
def _measured_runtime_state_lock(config: dict[str, Any]):
    """Acquire runtime admission and measure only the exclusive hold.

    ``runtime_lock_hold_seconds`` is canary evidence about the time other
    writers are excluded.  Starting the clock before the blocking acquisition
    conflates contention with ownership and can report an arbitrarily long
    hold even when the critical section is bounded.
    """

    with runtime_state_lock(config, shared=False, nonblocking=False):
        acquired_at = time.monotonic()
        try:
            yield
        finally:
            _record_cycle_runtime_lock_hold(time.monotonic() - acquired_at)


def _bounded_cycle_metrics_snapshot(*, finished_monotonic: float) -> dict[str, Any] | None:
    metrics = _CYCLE_METRICS.get()
    if not isinstance(metrics, dict):
        return None
    started = float(metrics.get("started_monotonic", finished_monotonic))
    phases = {
        str(name)[:80]: {
            "count": int(row.get("count", 0)),
            "elapsed_seconds": round(float(row.get("elapsed_seconds", 0.0)), 3),
            "max_seconds": round(float(row.get("max_seconds", 0.0)), 3),
        }
        for name, row in list((metrics.get("phases") or {}).items())[
            :CYCLE_PHASE_METRICS_MAX
        ]
        if isinstance(row, dict)
    }
    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "cycle_elapsed_seconds": round(max(0.0, finished_monotonic - started), 3),
        "phase_elapsed": phases,
        "batch_counts": {
            str(name)[:80]: max(0, int(count))
            for name, count in list((metrics.get("batch_counts") or {}).items())[
                :CYCLE_BATCH_COUNT_MAX
            ]
        },
    }
    cadence = metrics.get("cadence")
    if isinstance(cadence, dict):
        snapshot["cadence"] = {
            "scheduled_deadline": round(float(cadence.get("scheduled_deadline", 0.0)), 6),
            "start_overshoot_seconds": round(
                max(0.0, float(cadence.get("start_overshoot_seconds", 0.0))),
                3,
            ),
            "skipped_deadlines_before_start": max(
                0,
                int(cadence.get("skipped_deadlines_before_start", 0)),
            ),
        }
    if "runtime_lock_hold_seconds" in metrics:
        snapshot["runtime_lock_hold_seconds"] = round(
            max(0.0, float(metrics["runtime_lock_hold_seconds"])),
            3,
        )
    return snapshot


SESSION_ID_PATTERNS = [
    re.compile(r'"session_id"\s*:\s*"([^"]+)"'),
    re.compile(r'"sessionId"\s*:\s*"([^"]+)"'),
]
URL_PATTERN = re.compile(r"https://github\.com/[^\s)]+")
RATE_LIMIT_EVENT_LINE_PATTERN = re.compile(r'"type"\s*:\s*"rate_limit_event"', re.IGNORECASE)
NONTHROTTLING_RATE_LIMIT_STATUSES = frozenset({"allowed", "allowed_warning"})
NONTHROTTLING_RATE_LIMIT_LINE_PATTERN = re.compile(
    r'"status"\s*:\s*"(?:allowed|allowed_warning)"',
    re.IGNORECASE,
)
RATE_LIMIT_FIRST_STATUS_PATTERN = re.compile(r'"status"\s*:\s*"([^"]*)"', re.IGNORECASE)
RUNNER_FAILURE_STATUSES = frozenset({"error", "failed"})
PROVIDER_STREAM_FAILURE_STATUSES = frozenset(
    {"blocked", "denied", "error", "failed", "rate_limited", "rejected"}
)
PROVIDER_STREAM_FAILURE_TYPES = frozenset({"error", "failure"})
PROVIDER_STREAM_FAILURE_SUBTYPES = frozenset(
    {"error", "error_during_execution", "failed", "failure"}
)

LOCAL_TZ = ZoneInfo("Asia/Taipei")
SUPERVISOR_LOG_QUIET = False
GENERIC_WORKER_EXIT_REASON = "Worker exited before the task reached a terminal status."
_UNSET = object()


def supervisor_pid_path(config: dict[str, Any]) -> Path:
    coord_root = resolved_coordinator_status_root(config)
    return coord_root / ".orchestrator" / "supervisor.pid"


def supervisor_lock_path(config: dict[str, Any]) -> Path:
    coord_root = resolved_coordinator_status_root(config)
    return coord_root / ".orchestrator" / "supervisor.lock"


# Held open for the lifetime of the winning supervisor process. The advisory
# flock is released automatically by the kernel when the process exits (or is
# killed), so a crashed supervisor never leaves the lock stuck.
_SINGLETON_LOCK_HANDLE: Any = None


def acquire_singleton_lock(config: dict[str, Any]) -> bool:
    """Acquire the exclusive supervisor singleton lock.

    Returns True if this process is now the sole supervisor, False if another
    live supervisor already holds the lock (in which case the caller should
    exit WITHOUT touching the shared pid file or runtime state). This is the
    race-proof single-instance guard that covers every launch path
    (cron/tmux/run-supervisor.sh and the watchdog's direct spawn), replacing
    the PID-ordering heuristic that broke under PID wraparound.
    """
    global _SINGLETON_LOCK_HANDLE
    path = supervisor_lock_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _SINGLETON_LOCK_HANDLE = handle
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
    except OSError:
        pass
    return True


def check_status_root_consistency(config: dict[str, Any], allow_isolated: bool = False) -> None:
    env_val = os.environ.get("PANTHEON_STATUS_ROOT")
    if not env_val or not env_val.strip():
        # 完全清空的 env -> 不檢查
        return

    env_status_root = Path(os.path.expanduser(env_val.strip())).resolve()
    cfg_status_root = config_status_root(config)

    if env_status_root != cfg_status_root:
        if allow_isolated:
            return
        msg = (
            f"ERROR: PANTHEON_STATUS_ROOT consistency gate failed!\n"
            f"  Environment PANTHEON_STATUS_ROOT = {env_status_root}\n"
            f"  Config resolved status root     = {cfg_status_root}\n"
            f"Paths do not match. To run supervisor in this configuration, "
            f"either unset PANTHEON_STATUS_ROOT, align the config paths, or pass --allow-isolated-status-root."
        )
        print(msg, file=sys.stderr)
        sys.exit(1)


def write_supervisor_pid(config: dict[str, Any]) -> None:
    path = supervisor_pid_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{os.getpid()}\n", encoding="utf-8")


def clear_supervisor_pid(config: dict[str, Any]) -> None:
    path = supervisor_pid_path(config)
    if not path.exists():
        return
    try:
        current = path.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if current == str(os.getpid()):
        try:
            with runtime_state_lock(config, shared=False, nonblocking=False):
                state = load_runtime_state(config)
                supervisor_state = state.setdefault("supervisor", {})
                supervisor_state["pid"] = os.getpid()
                supervisor_state["lifecycle"] = "stopping"
                supervisor_state["last_heartbeat_at"] = utc_now()
                save_runtime_state(config, state)
        except Exception:
            pass
        path.unlink(missing_ok=True)


def cmdline_is_supervisor_process(parts: list[str]) -> bool:
    current_script = str(Path(__file__).resolve())
    current_script_name = str(Path(__file__).name)
    current_script_rel = ".orchestrator/supervisor.py"
    if not parts:
        return False
    executable = Path(parts[0]).name
    if parts[0] in {current_script, current_script_rel}:
        return True
    if not executable.startswith("python"):
        return False
    return any(
        part == current_script
        or part == current_script_rel
        or part.endswith(f"/{current_script_name}")
        for part in parts[1:]
    )


def iter_matching_supervisor_pids() -> list[int]:
    current_repo_root = str(THIS_DIR.parent.resolve())
    matches: list[int] = []
    for proc_dir in Path("/proc").iterdir():
        if not proc_dir.name.isdigit():
            continue
        pid = int(proc_dir.name)
        cmdline_path = proc_dir / "cmdline"
        try:
            raw = cmdline_path.read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        parts = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
        try:
            proc_cwd = str((proc_dir / "cwd").resolve())
        except OSError:
            proc_cwd = ""
        if cmdline_is_supervisor_process(parts) and proc_cwd == current_repo_root:
            matches.append(pid)
    return sorted(matches)


def terminate_other_supervisors(config: dict[str, Any]) -> None:
    """Terminate every other matching supervisor process except this one.

    Called only by the process that just won the singleton flock, so killing all
    other matches (rather than only lower-PID "older" ones) is safe and clears
    any lock-less straggler from an earlier code version. The previous
    pid < current_pid heuristic silently failed under PID wraparound, which let a
    later-started supervisor with a smaller PID coexist with an earlier one.
    """
    current_pid = os.getpid()
    terminated: list[int] = []
    for pid in iter_matching_supervisor_pids():
        if pid == current_pid:
            continue
        if not pid_is_alive(pid):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            continue
        deadline = time.time() + 2.0
        while time.time() < deadline and pid_is_alive(pid):
            time.sleep(0.1)
        if pid_is_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            deadline = time.time() + 1.0
            while time.time() < deadline and pid_is_alive(pid):
                time.sleep(0.05)
        terminated.append(pid)
    for pid in terminated:
        write_activity_log(
            config,
            {
                "type": "supervisor_replaced",
                "message": f"Terminated older supervisor process {pid} while starting {current_pid}.",
                "old_pid": pid,
                "new_pid": current_pid,
            },
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the local orchestrator supervisor loop.")
    parser.add_argument("--config", default=".orchestrator/config.json")
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help=(
            "Override supervisor poll interval in seconds. Values below "
            "config.supervisor.poll_interval_seconds require --allow-fast-poll."
        ),
    )
    parser.add_argument(
        "--allow-fast-poll",
        action="store_true",
        help=(
            "Authorize --poll-interval below the configured value. Reserved for "
            "ad-hoc incident debugging; do not use for steady-state runs."
        ),
    )
    parser.add_argument(
        "--allow-isolated-status-root",
        action="store_true",
        help=(
            "Allow supervisor to start when environment PANTHEON_STATUS_ROOT "
            "does not match config resolved status root."
        ),
    )
    parser.add_argument("--quiet", action="store_true", help="Suppress terminal heartbeat output.")
    parser.add_argument("--verbose", action="store_true", help="Print active worker and queue details each tick.")
    parser.add_argument(
        "--request-delivery-health-refresh",
        action="store_true",
        help=(
            "Record an explicit Human/Ops request that authorizes the next "
            "cycle to probe delivery health even past a cached future "
            "retry_at, then exit without starting the poll loop."
        ),
    )
    return parser.parse_args()


CONFIG_DEFAULT_POLL_INTERVAL_SECONDS = 300.0


class FastPollNotAllowedError(SystemExit):
    """Raised when --poll-interval is below config without --allow-fast-poll."""


def resolve_poll_interval(
    config: dict[str, Any],
    *,
    cli_value: float | None,
    allow_fast_poll: bool,
) -> tuple[float, str]:
    configured = float(
        config.get("supervisor", {}).get(
            "poll_interval_seconds", CONFIG_DEFAULT_POLL_INTERVAL_SECONDS
        )
    )
    if cli_value is None:
        return configured, "config"
    if cli_value <= 0:
        raise FastPollNotAllowedError(
            f"--poll-interval must be positive (got {cli_value})."
        )
    if cli_value < configured and not allow_fast_poll:
        raise FastPollNotAllowedError(
            f"--poll-interval={cli_value}s is below config.supervisor.poll_interval_seconds={configured}s. "
            "Pass --allow-fast-poll to authorize an ad-hoc fast cadence, or update config.json "
            "if this is a steady-state change."
        )
    return cli_value, "cli"


def console_log(message: str, *, quiet: bool = False) -> None:
    if quiet:
        return
    timestamp = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {message}", flush=True)


def install_stall_trace_handler() -> None:
    """Allow Human/Ops to capture a live supervisor traceback with SIGUSR2."""

    try:
        faulthandler.register(signal.SIGUSR2, file=sys.stderr, all_threads=True)
    except (AttributeError, OSError, RuntimeError) as exc:
        console_log(
            f"supervisor stall trace handler unavailable: {type(exc).__name__}: {exc}",
            quiet=SUPERVISOR_LOG_QUIET,
        )


def parse_runtime_timestamp(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def heartbeat_lag_seconds(previous_heartbeat: str | None, current_heartbeat: str | None) -> float | None:
    previous_dt = parse_runtime_timestamp(previous_heartbeat)
    current_dt = parse_runtime_timestamp(current_heartbeat)
    if previous_dt is None or current_dt is None:
        return None
    return max(0.0, (current_dt - previous_dt).total_seconds())


def watchdog_safe_mode_active(state: dict[str, Any], now: datetime | None = None) -> bool:
    watchdog = state.get("watchdog", {}) if isinstance(state.get("watchdog"), dict) else {}
    safe_mode_until = parse_runtime_timestamp(str(watchdog.get("safe_mode_until") or ""))
    if safe_mode_until is None:
        return False
    now_dt = now or datetime.now(timezone.utc)
    return now_dt.astimezone(timezone.utc) < safe_mode_until.astimezone(timezone.utc)


def record_watchdog_safe_mode_observed(config: dict[str, Any], state: dict[str, Any], now: str) -> bool:
    watchdog = state.setdefault("watchdog", {})
    safe_mode_until = str(watchdog.get("safe_mode_until") or "").strip()
    if not safe_mode_until:
        return False
    if watchdog.get("last_safe_mode_observed_until") == safe_mode_until:
        return False
    watchdog["last_safe_mode_observed_until"] = safe_mode_until
    write_activity_log(
        config,
        {
            "type": "watchdog_safe_mode_dispatch_suppressed",
            "message": f"Watchdog safe mode suppresses new supervisor dispatch until {safe_mode_until}.",
            "safe_mode_until": safe_mode_until,
            "reason": watchdog.get("safe_mode_reason"),
        },
    )
    return True


def format_runtime_timestamp_local(ts: str | None) -> str:
    dt = parse_runtime_timestamp(ts)
    if dt is None:
        return "-"
    return dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def summarize_runtime(state: dict[str, Any], approval_state: dict[str, Any]) -> dict[str, Any]:
    workers = state.get("workers", {}) or {}
    queue_events = state.get("queue", {}).get("events", {}) or {}
    pending_approvals = approval_state.get("pending", []) or []
    active_statuses = {"running", "started", "waiting_approval", "suspended_approval", "retry_backoff", "stalled"}
    active_workers = [
        {
            "run_id": run_id,
            "task_id": worker.get("task_id"),
            "agent_id": worker.get("agent_id"),
            "provider": worker.get("provider"),
            "status": worker.get("status"),
            "lease_status_description": worker_lease_status_description({}, worker),
        }
        for run_id, worker in workers.items()
        if worker.get("status") in active_statuses
    ]
    queue_items = [
        {
            "event_id": event_id,
            "status": record.get("status"),
            "run_id": record.get("run_id"),
            "error": record.get("error"),
        }
        for event_id, record in queue_events.items()
        if str(record.get("status") or "") not in {"completed", "done"}
    ]
    return {
        "active_worker_count": len(active_workers),
        "queue_count": len(queue_items),
        "pending_approval_count": len(pending_approvals),
        "active_workers": active_workers,
        "queue_items": queue_items,
    }


def archived_task_owner_reviewer_with_receipt_proof(
    config: dict[str, Any],
    task_id: str,
    archived_snapshot: Mapping[str, Any],
    arch_task: Mapping[str, Any],
    *,
    expected_archive_root: str,
    state: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Return canonicalized ``(owner, reviewer)`` from an archived task snapshot.

    A physical archive file on disk is not, by itself, canonical authority: it
    proves nothing about which terminal transition actually produced it. This
    only trusts ``arch_task``'s owner/reviewer once the exact snapshot hash
    matches the canonical ``archive_receipts`` entry recorded at archive time
    (``scripts/ai_status.py::_archive_receipt_for_snapshot``), and a matching
    ``terminal_facts`` entry proves the same generation under canonical
    lock/CAS. Missing or conflicting proof fails closed to ``("", "")``.

    ``expected_archive_root`` is the exact archive root the caller actually
    read ``archived_snapshot`` from (see ``archive_tasks_dir_for_status_root``
    at the call site). A receipt recorded against a different, foreign
    archive root proves nothing about the archive this caller is looking at
    and must not be trusted, even if its snapshot hash and generation happen
    to match: it fails closed to ``("", "")`` the same as a missing receipt.

    ``state`` is the caller's own freshly reloaded canonical task-state
    mapping (already carrying normalized ``archive_receipts``/
    ``terminal_facts``) when the caller has one on hand. This function does
    not fall back to a second, separately imported ``ai_status`` disk read
    when the caller's own fresh read is unavailable or failed: a failed
    caller-side read is canonical evidence being unavailable, not permission
    to trust a differently-configured module instance's disk state instead,
    so it fails closed to ``("", "")`` the same as a missing receipt.
    """

    task_id = str(task_id or "").strip()
    if not task_id:
        return "", ""
    expected_archive_root = str(expected_archive_root or "").strip()
    if not expected_archive_root:
        return "", ""
    if not isinstance(state, Mapping):
        return "", ""
    canonical_state: Mapping[str, Any] = state
    receipts = canonical_state.get("archive_receipts")
    facts = canonical_state.get("terminal_facts")
    canonical_json_sha256 = task_archive._canonical_json_sha256
    if not isinstance(receipts, Mapping) or not isinstance(facts, Mapping):
        return "", ""
    receipt = receipts.get(task_id)
    fact = facts.get(task_id)
    if not isinstance(receipt, Mapping) or not isinstance(fact, Mapping):
        return "", ""
    if str(receipt.get("archive_root") or "").strip() != expected_archive_root:
        return "", ""
    try:
        snapshot_hash_matches = canonical_json_sha256(archived_snapshot) == receipt.get("snapshot_sha256")
    except Exception:
        return "", ""
    if not snapshot_hash_matches:
        return "", ""
    arch_gen = arch_task.get("generation")
    if arch_gen is None:
        arch_gen = arch_task.get("task_generation")
    try:
        generation_matches = arch_gen is not None and int(fact.get("generation")) == int(arch_gen)
    except (TypeError, ValueError):
        generation_matches = False
    if not generation_matches:
        return "", ""
    # Matching generation alone does not prove the fact and the archive agree
    # on *what happened* at that generation: a freshly reloaded terminal_facts
    # entry that disagrees with the archived snapshot's own recorded
    # status/terminal_outcome for the same generation is a conflicting fact,
    # not corroborating proof, and must fail closed the same as a missing one.
    fact_status = str(fact.get("status") or "").strip().lower()
    arch_status = str(arch_task.get("status") or "").strip().lower()
    if not fact_status or not arch_status or fact_status != arch_status:
        return "", ""
    fact_outcome = str(fact.get("terminal_outcome") or "").strip().lower()
    arch_outcome = str(
        arch_task.get("terminal_outcome") or archived_snapshot.get("terminal_outcome") or ""
    ).strip().lower()
    if not fact_outcome or not arch_outcome or fact_outcome != arch_outcome:
        return "", ""
    snapshot_task_id = str(
        (archived_snapshot.get("task") or {}).get("id")
        if isinstance(archived_snapshot.get("task"), Mapping)
        else ""
    )
    if str(archived_snapshot.get("task_id") or snapshot_task_id or "") != task_id:
        return "", ""
    return (
        canonical_agent_name(config, str(arch_task.get("owner") or "")).casefold(),
        canonical_agent_name(config, str(arch_task.get("reviewer") or "")).casefold(),
    )


def canonical_task_with_archive_proof(
    config: dict[str, Any],
    task: Mapping[str, Any] | None,
    *,
    state: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Resolve a thin terminal row for lease validation, never for resurrection.

    Keep lifecycle authority in the caller's canonical snapshot. Rich evidence
    comes only from the archive bound to that snapshot's receipt and fact; a
    dispatch snapshot is not a substitute. Every caller, including final CAS
    revalidation, uses this same resolver and still checks the exact event.
    """
    if not isinstance(task, Mapping) or task.get("status") != "done" or task.get("owner"):
        return task
    if state is None:
        state = _safe_load_canonical_status(config)
    if not isinstance(state, Mapping):
        return task
    task_id = str(task.get("id") or "")
    fact = (state.get("terminal_facts") or {}).get(task_id)
    if not isinstance(fact, Mapping) or any(
        task.get(key) != fact.get(key)
        for key in ("status", "terminal_outcome", "generation")
    ):
        return task
    try:
        status_root = config_path(config, "status_file").parent.resolve()
        archive_file = archive_task_path_in_dir(task_id, archive_tasks_dir_for_status_root(status_root))
        snapshot = json.loads(read_task_archive_file_safe(archive_file))
        archived_task = task_from_archive_snapshot(snapshot)
        if not isinstance(archived_task, Mapping):
            return task
        owner, _reviewer = archived_task_owner_reviewer_with_receipt_proof(
            config, task_id, snapshot, archived_task,
            expected_archive_root=str(status_root / "ai-task-archive"), state=state,
        )
        if not owner or str(archived_task.get("id") or "") != task_id:
            return task
        # Return a detached evidence view, never insert into the active table.
        return {**archived_task, **task,
                "owner": archived_task.get("owner"), "reviewer": archived_task.get("reviewer")}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return task


def terminal_task_roles_were_archive_proven(
    thin_task: Mapping[str, Any] | None,
    resolved_task: Mapping[str, Any] | None,
) -> bool:
    """Return whether the resolver hydrated terminal roles from a valid archive.

    A thin terminal projection intentionally omits owner/reviewer.  The only
    supported way to recover those roles is ``canonical_task_with_archive_proof``;
    a malformed or drifting receipt leaves the projection thin.  Markerless
    dead-worker cleanup is permitted only in the former case.
    """

    if not isinstance(thin_task, Mapping) or not isinstance(resolved_task, Mapping):
        return False
    if str(thin_task.get("status") or "").strip().lower() != "done":
        return False
    if str(thin_task.get("owner") or "").strip() or str(thin_task.get("reviewer") or "").strip():
        return False
    if str(resolved_task.get("id") or "") != str(thin_task.get("id") or ""):
        return False
    if str(resolved_task.get("generation") or "") != str(thin_task.get("generation") or ""):
        return False
    return bool(
        str(resolved_task.get("owner") or "").strip()
        and str(resolved_task.get("reviewer") or "").strip()
    )


def assistant_dev_bridge_tooling_dirs(repo_root: Path) -> list[Path]:
    """Use this supervisor's command source; repo_root supplies data only."""

    return [THIS_DIR]


def assistant_dev_bridge_allowed_repositories(config: dict[str, Any]) -> list[str]:
    """Return the bridge-contract names explicitly admitted by the live registry.

    ``repositories(config)`` supplies the canonical metadata and aliases, but
    its defaults include retired or host-local integrations.  A live bridge
    must not silently admit those defaults: only entries explicitly declared
    in ``coordination.repositories`` are part of this supervisor's authority.
    The bridge protocol names repositories by their canonical display name,
    except Pantheon's stable lowercase protocol spelling.
    """

    coordination = config.get("coordination")
    configured = (
        coordination.get("repositories")
        if isinstance(coordination, Mapping)
        else None
    )
    if not isinstance(configured, Mapping) or not configured:
        raise ValueError(
            "assistant development bridge requires non-empty "
            "coordination.repositories live registry"
        )

    allowed: list[str] = []
    for repository_id in configured:
        normalized_id = str(repository_id or "").strip()
        if not normalized_id:
            raise ValueError("coordination.repositories contains an empty repository id")
        repository = resolve_repository(config, normalized_id)
        if normalized_id == "pantheon":
            bridge_name = "pantheon"
        else:
            bridge_name = str(repository.get("display_name") or "").strip()
        if not bridge_name:
            raise ValueError(
                "assistant development bridge repository has no contract name: "
                f"{normalized_id}"
            )
        if bridge_name in allowed:
            raise ValueError(
                "assistant development bridge registry has duplicate contract name: "
                f"{bridge_name}"
            )
        allowed.append(bridge_name)

    if "pantheon" not in allowed:
        raise ValueError(
            "assistant development bridge registry must explicitly admit pantheon"
        )
    return allowed


def run_persona_tool_gap_pump(repo_root: Path, settings: dict[str, Any], state: dict[str, Any]) -> dict[str, Any] | None:
    """Submit Governance-bound Persona tool-gap requests (DEV-A) before the inbox drain; never raises."""
    try:
        from development_bridge.persona_tool_gap_pump import pump_enabled, pump_persona_tool_gaps

        if settings.get("persona_tool_gap_pump") is False or not pump_enabled():
            return None
        summary = pump_persona_tool_gaps(
            repo_root=repo_root,
            inbox_dir=settings.get("inbox_path") or settings.get("inbox_dir"),
        )
    except Exception as exc:  # noqa: BLE001 - the drain must continue
        summary = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    state.setdefault("assistant_dev_bridge", {})["last_persona_tool_gap_pump"] = {
        **summary, "at": utc_now()}
    return summary


def sync_persona_tool_gap_receipts_to_owner(receipts: list[dict[str, Any]]) -> dict[str, Any]:
    """Write restricted drain receipts back to the Persona owner so personas can read them."""
    try:
        from development_bridge.persona_tool_gap_pump import pump_enabled, sync_drained_receipts

        if not pump_enabled():
            return {"status": "disabled", "synced": 0}
        return sync_drained_receipts(receipts)
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}", "synced": 0}


def drain_assistant_dev_packet_inbox(config: dict[str, Any], state: dict[str, Any]) -> bool:
    settings = config.get("assistant_dev_bridge") if isinstance(config.get("assistant_dev_bridge"), dict) else {}
    if settings.get("enabled") is False:
        return False

    try:
        repo_root = config_path(config, "status_file").parent
    except KeyError:
        repo_root = THIS_DIR.parent
    tooling_dirs = assistant_dev_bridge_tooling_dirs(repo_root)
    for tooling_dir in reversed(tooling_dirs):
        tooling_path = str(tooling_dir)
        sys.path[:] = [tooling_path, *(entry for entry in sys.path if entry != tooling_path)]

    try:
        from importlib.util import find_spec

        # Check origins before importing or reusing cached code. A missing
        # command package is unavailable, never permission to execute files
        # from the mutable status root or another command checkout.
        for module_name, relative_path in (
            ("development_bridge", "development_bridge/__init__.py"),
            ("development_bridge.dev_bridge_inbox", "development_bridge/dev_bridge_inbox.py"),
        ):
            expected_source = (THIS_DIR / relative_path).resolve()
            if not expected_source.is_file():
                raise RuntimeError(f"command runtime bridge source is missing: {expected_source}")
            module_spec = find_spec(module_name)
            if (
                module_spec is None
                or module_spec.origin is None
                or Path(module_spec.origin).resolve() != expected_source
            ):
                raise RuntimeError(f"bridge import is outside the command runtime: {module_name}")
        from development_bridge.dev_bridge_inbox import drain_task_packet_inbox
    except Exception as exc:
        write_activity_log(
            config,
            {
                "type": "assistant_dev_packet_drain_unavailable",
                "message": f"Assistant dev packet inbox drain unavailable: {type(exc).__name__}: {exc}",
                "searched_tooling_dirs": [str(path) for path in tooling_dirs],
            },
        )
        bridge_state = state.setdefault("assistant_dev_bridge", {})
        bridge_state["last_drain_at"] = utc_now()
        bridge_state["last_result"] = {
            "status": "unavailable",
            "error": f"{type(exc).__name__}: {exc}",
        }
        return True

    limit_value = settings.get("max_packets_per_tick", settings.get("limit", 4))
    try:
        limit = max(0, int(limit_value))
    except (TypeError, ValueError):
        limit = 4
    bridge_runtime_env = {
        "PANTHEON_STATUS_ROOT": str(repo_root.resolve()),
        "PANTHEON_ASSISTANT_DEV_BRIDGE_REQUIRE_TASK_STATE_READBACK": "1",
        **status_command_runtime_env(config),
        "PANTHEON_ASSISTANT_DEV_BRIDGE_ALLOWED_REPOS": ",".join(
            assistant_dev_bridge_allowed_repositories(config)
        ),
    }
    persona_gap_pump = run_persona_tool_gap_pump(repo_root, settings, state)
    result = drain_task_packet_inbox(
        repo_root=str(repo_root),
        inbox_dir=settings.get("inbox_path") or settings.get("inbox_dir"),
        limit=limit,
        dispatch_env=bridge_runtime_env,
    )
    processed_count = int(result.get("processedCount") or 0)
    error_count = int(result.get("errorCount") or 0)
    if processed_count == 0 and error_count == 0:
        return False

    bridge_state = state.setdefault("assistant_dev_bridge", {})
    bridge_state["last_drain_at"] = utc_now()
    bridge_state["last_result"] = result
    canonical_readbacks = [
        readback
        for item in result.get("packets", [])
        if isinstance(item, dict)
        for dispatch_result in [item.get("result")]
        if isinstance(dispatch_result, dict)
        for audit_refs in [dispatch_result.get("auditRefs")]
        if isinstance(audit_refs, dict)
        for readback in [audit_refs.get("materializationReadback")]
        if isinstance(readback, dict) and readback.get("status") == "verified"
    ]
    tool_gap_receipts = [
        dict(gap_receipt)
        for item in [*result.get("packets", []), *result.get("errors", [])]
        if isinstance(item, dict)
        for gap_receipt in [item.get("personaToolGapReceipt")]
        if isinstance(gap_receipt, dict) and str(gap_receipt.get("request_id") or "").strip()
    ][:16]
    if tool_gap_receipts:
        bridge_state["last_tool_gap_receipts"] = tool_gap_receipts
        bridge_state["last_tool_gap_owner_sync"] = sync_persona_tool_gap_receipts_to_owner(tool_gap_receipts)
    activity_event: dict[str, Any] = {
        "type": "assistant_dev_packet_inbox_drained",
        "message": (
            "Drained assistant dev packet inbox: "
            f"processed={processed_count} errors={error_count}"
        ),
        "processed_count": processed_count,
        "error_count": error_count,
        "packet_ids": [
            item.get("packetId")
            for item in result.get("packets", [])
            if isinstance(item, dict) and item.get("packetId")
        ],
        "canonical_task_ids": sorted(
            {
                str(task_id)
                for readback in canonical_readbacks
                for task_id in readback.get("taskIds", [])
                if str(task_id or "").strip()
            }
        ),
        "canonical_readbacks": canonical_readbacks,
    }
    if tool_gap_receipts:
        activity_event["tool_capability_request_ids"] = sorted(
            {
                str(item.get("request_id"))
                for item in tool_gap_receipts
                if str(item.get("request_id") or "").strip()
            }
        )
        activity_event["tool_gap_receipts"] = [
            {
                "request_id": item.get("request_id"),
                "version": item.get("version"),
                "tenant_id": item.get("tenant_id"),
                "persona_id": item.get("persona_id"),
                "capability_gap_type": item.get("capability_gap_type"),
                "routing_outcome": item.get("routing_outcome"),
                "target_owner": item.get("target_owner"),
                "engineering_task_id": item.get("engineering_task_id"),
                "engineering_task_status": item.get("engineering_task_status"),
                "profile_changed": False,
            }
            for item in tool_gap_receipts
        ]
    write_activity_log(config, activity_event)
    return True


def safe_load_approval_state(config: dict[str, Any]) -> dict[str, Any]:
    try:
        return load_approval_state(config)
    except KeyError:
        return {"pending": [], "history": []}


def stamp_supervisor_runtime_state(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    heartbeat_at: str,
    lifecycle: str | None = None,
    loop_started_at: str | object = _UNSET,
    loop_finished_at: str | object = _UNSET,
    loop_error: str | None | object = _UNSET,
) -> None:
    supervisor_state = state.setdefault("supervisor", {})
    current_pid = os.getpid()
    previous_pid = supervisor_state.get("pid")

    supervisor_state["pid"] = current_pid
    # Worker PIDs in this state belong to the supervisor's PID namespace;
    # readers in another namespace must not judge them through their /proc.
    supervisor_state["pid_namespace"] = current_pid_namespace()
    supervisor_state["last_heartbeat_at"] = heartbeat_at
    if not supervisor_state.get("started_at") or previous_pid != current_pid:
        supervisor_state["started_at"] = heartbeat_at
        supervisor_state["last_successful_loop_at"] = None
        supervisor_state["last_loop_started_at"] = None
        supervisor_state["last_loop_finished_at"] = None
        supervisor_state["last_loop_duration_ms"] = None
        supervisor_state["last_loop_error"] = None

    if lifecycle is not None:
        supervisor_state["lifecycle"] = lifecycle
    if loop_started_at is not _UNSET:
        supervisor_state["last_loop_started_at"] = loop_started_at
    if loop_finished_at is not _UNSET:
        supervisor_state["last_loop_finished_at"] = loop_finished_at
    if loop_error is not _UNSET:
        supervisor_state["last_loop_error"] = loop_error
    effective_loop_started_at = (
        loop_started_at
        if isinstance(loop_started_at, str)
        else supervisor_state.get("last_loop_started_at")
    )
    if (
        loop_finished_at is not _UNSET
        and isinstance(effective_loop_started_at, str)
        and isinstance(loop_finished_at, str)
    ):
        started_dt = parse_runtime_timestamp(effective_loop_started_at)
        finished_dt = parse_runtime_timestamp(loop_finished_at)
        if started_dt is not None and finished_dt is not None:
            supervisor_state["last_loop_duration_ms"] = max(0, int((finished_dt - started_dt).total_seconds() * 1000))
    if (
        loop_finished_at is not _UNSET
        and loop_finished_at is not None
        and loop_error is not _UNSET
        and loop_error is None
    ):
        supervisor_state["last_successful_loop_at"] = loop_finished_at

def bootstrap_supervisor_runtime_state(
    config: dict[str, Any],
    *,
    lifecycle: str = "starting",
) -> dict[str, Any]:
    """Initialize one supervisor process without discarding active leases.

    Every V2 process start restores the exact V2 runtime cache.  This retains
    each active lease across supervisor replacement and watchdog restart.
    """

    with runtime_state_update(config) as state:
        heartbeat_at = utc_now()
        stamp_supervisor_runtime_state(
            config,
            state,
            heartbeat_at=heartbeat_at,
            lifecycle=lifecycle,
        )
        return state


def log_runtime_summary(
    state: dict[str, Any],
    approval_state: dict[str, Any],
    *,
    changed: bool,
    quiet: bool,
    verbose: bool,
    previous_heartbeat: str | None = None,
    warn_after_seconds: float = 10.0,
    once: bool = False,
) -> None:
    summary = summarize_runtime(state, approval_state)
    supervisor_state = state.get("supervisor", {}) or {}
    heartbeat = supervisor_state.get("last_heartbeat_at") or "-"
    heartbeat_local = format_runtime_timestamp_local(heartbeat if heartbeat != "-" else None)
    lag_seconds = heartbeat_lag_seconds(previous_heartbeat, heartbeat)
    lag_summary = f"{lag_seconds:.1f}s" if lag_seconds is not None else "-"
    lifecycle = str(supervisor_state.get("lifecycle") or "idle")
    mode = "once" if once else "tick"
    console_log(
        (
            f"supervisor {mode}: lifecycle={lifecycle} heartbeat={heartbeat_local} lag={lag_summary} changed={'yes' if changed else 'no'} "
            f"queue={summary['queue_count']} "
            f"approvals={summary['pending_approval_count']} "
            f"active_workers={summary['active_worker_count']}"
        ),
        quiet=quiet,
    )
    if lag_seconds is not None and lag_seconds > warn_after_seconds:
        console_log(
            f"WARNING heartbeat lag exceeded threshold: {lag_seconds:.1f}s > {warn_after_seconds:.1f}s",
            quiet=quiet,
        )
    if not verbose or quiet:
        return
    console_log(f"heartbeat: {heartbeat_local} (utc={heartbeat}, lag={lag_summary})", quiet=quiet)
    if summary["active_workers"]:
        details = ", ".join(
            f"{item['agent_id'] or item['provider']}:{item['task_id']}({item['status']})"
            for item in summary["active_workers"]
        )
        console_log(f"active workers: {details}", quiet=quiet)
    else:
        console_log("active workers: none", quiet=quiet)
    if summary["queue_items"]:
        details = ", ".join(
            f"{item['event_id']}({item['status']})"
            for item in summary["queue_items"]
        )
        console_log(f"queue: {details}", quiet=quiet)
    else:
        console_log("queue: empty", quiet=quiet)


def resolve_agent_model_preference(config: dict[str, Any], agent: dict[str, Any]) -> str | None:
    explicit = str(agent.get("model_preference") or "").strip()
    if explicit:
        return explicit

    provider_id = str(agent.get("provider") or agent.get("id") or "").strip()
    provider = config.get("providers", {}).get(provider_id, {})
    model_preference = provider.get("model_preference", {})
    if not isinstance(model_preference, dict):
        return None

    agent_id = str(agent.get("id") or "").strip()
    direct = str(model_preference.get(agent_id) or "").strip()
    if direct:
        return direct

    if agent_id == provider_id:
        default = str(model_preference.get("default") or "").strip()
        if default:
            return default
    return None


def provider_config_for(config: dict[str, Any], provider: str | None) -> dict[str, Any]:
    providers = config.get("providers", {}) or {}
    raw = str(provider or "").strip()
    if not raw or not isinstance(providers.get(raw), dict):
        return {}
    return dict(providers[raw])


def validate_provider_accounts(config: dict[str, Any]) -> None:
    """Enforce the single authoritative account and capacity schema."""
    from supervisor_watchdog import validated_fleet_worker_cap

    validated_fleet_worker_cap(config)
    settings = ready_dispatch_settings(config)
    errors: list[str] = []
    retired_ready_keys = {
        "disabled_agents": "use agents.<id>.max_parallel=0",
        "max_tasks_per_agent": "use agents.<id>.max_parallel",
        "max_tasks_per_agent_by_agent": "use agents.<id>.max_parallel",
        "max_concurrent_per_quota_group": "use max_concurrent_per_account",
        "preferred_lane_order": "task assignment is owner/reviewer only",
        "preferredLaneOrder": "task assignment is owner/reviewer only",
    }
    for key, replacement in retired_ready_keys.items():
        if key in settings:
            errors.append(f"ready_dispatcher.{key} is retired; {replacement}")
    terminal_queue_limit = settings.get("terminal_queue_history_limit")
    if (
        isinstance(terminal_queue_limit, bool)
        or not isinstance(terminal_queue_limit, int)
        or terminal_queue_limit < 0
    ):
        errors.append("ready_dispatcher.terminal_queue_history_limit must be an integer >= 0")
    providers = config.get("providers", {}) or {}
    agents = config.get("agents", {}) or {}
    account_limits = settings.get("max_concurrent_per_account")
    if not isinstance(account_limits, dict):
        errors.append("ready_dispatcher.max_concurrent_per_account must be an object")
        account_limits = {}
    normalized_account_limits: dict[str, Any] = {}
    for raw_account, raw_limit in account_limits.items():
        account = normalize_agent_id(str(raw_account))
        if not account or account in normalized_account_limits:
            errors.append(
                "ready_dispatcher.max_concurrent_per_account has an invalid or duplicate account"
            )
            continue
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            errors.append(
                f"ready_dispatcher.max_concurrent_per_account.{raw_account} must be an integer"
            )
            continue
        if isinstance(raw_limit, bool) or limit < 0:
            errors.append(
                f"ready_dispatcher.max_concurrent_per_account.{raw_account} must be >= 0"
            )
            continue
        normalized_account_limits[account] = limit
    configured_accounts: set[str] = set()
    for provider, provider_cfg in providers.items():
        if not isinstance(provider_cfg, dict):
            errors.append(f"providers.{provider} must be an object")
            continue
        account = normalize_agent_id(str(provider_cfg.get("account") or ""))
        if not account:
            errors.append(f"providers.{provider}.account is required")
        else:
            configured_accounts.add(account)
        for retired in ("file_inbox", "allow_inbox_fallback"):
            if retired in provider_cfg:
                errors.append(
                    f"providers.{provider}.{retired} is retired; delivery must fail closed"
                )
        aliases = [
            key
            for key in ("account_group", "quota_group", "dispatch_group")
            if str(provider_cfg.get(key) or "").strip()
        ]
        if aliases:
            errors.append(
                f"providers.{provider} uses deprecated account aliases: {', '.join(aliases)}"
            )
    for account in sorted(configured_accounts):
        if account not in normalized_account_limits:
            errors.append(
                f"ready_dispatcher.max_concurrent_per_account.{account} is required"
            )
    slots_by_parent: dict[str, set[str]] = {}
    for agent_id, agent_cfg in agents.items():
        if not isinstance(agent_cfg, dict):
            errors.append(f"agents.{agent_id} must be an object")
            continue
        if "file_inbox_path" in agent_cfg:
            errors.append(f"agents.{agent_id}.file_inbox_path is retired")
        adapter = str(agent_cfg.get("adapter") or "")
        if adapter not in ADAPTERS:
            errors.append(f"agents.{agent_id}.adapter is unsupported: {adapter or '(empty)'}")
        provider_id = str(agent_cfg.get("provider") or "").strip()
        if not provider_id or not provider_config_for(config, provider_id):
            errors.append(
                f"agents.{agent_id}.provider does not name a configured provider: "
                f"{provider_id or '(empty)'}"
            )
        if agent_is_dispatch_slot(agent_cfg):
            parent = normalize_agent_id(str(agent_cfg.get("dispatch_slot_for") or ""))
            normalized_slot = normalize_agent_id(agent_id)
            parent_cfg = agents.get(parent)
            if not parent or not isinstance(parent_cfg, dict) or agent_is_dispatch_slot(parent_cfg):
                errors.append(f"agents.{agent_id}.dispatch_slot_for has no logical parent")
            slots_by_parent.setdefault(parent, set()).add(normalized_slot)
            continue
        try:
            capacity = int(agent_cfg.get("max_parallel"))
        except (TypeError, ValueError):
            errors.append(f"agents.{agent_id}.max_parallel is required")
            continue
        if capacity < 0:
            errors.append(f"agents.{agent_id}.max_parallel must be >= 0")
    for agent_id, agent_cfg in agents.items():
        if not isinstance(agent_cfg, dict) or agent_is_dispatch_slot(agent_cfg):
            continue
        declared = {
            normalize_agent_id(str(slot))
            for slot in (agent_cfg.get("worker_slots") or [])
            if normalize_agent_id(str(slot))
        }
        actual = slots_by_parent.get(normalize_agent_id(agent_id), set())
        if declared != actual:
            errors.append(
                f"agents.{agent_id}.worker_slots must exactly match dispatch_slot_for children"
            )
    reassignment = config.get("worker_reassignment", {}) or {}
    if not isinstance(reassignment, dict):
        errors.append("worker_reassignment must be an object")
    else:
        known_reassignment_agents = {
            canonical_agent_name(config, name).casefold()
            for name in known_agent_display_names(config)
            if canonical_agent_name(config, name)
        }
        review_only_keys = review_only_agent_keys(config)
        if review_only_keys - known_reassignment_agents:
            errors.append("worker_reassignment.review_only_agents has unknown agent")
        for mapping_name in ("owner_fallbacks", "reviewer_fallbacks"):
            mapping = reassignment.get(mapping_name, {})
            if not isinstance(mapping, dict):
                errors.append(f"worker_reassignment.{mapping_name} must be an object")
                continue
            for raw_root, raw_targets in mapping.items():
                root = canonical_agent_name(config, str(raw_root))
                if not root or root.casefold() not in known_reassignment_agents:
                    errors.append(
                        f"worker_reassignment.{mapping_name} has unknown root {raw_root!r}"
                    )
                if not isinstance(raw_targets, list):
                    errors.append(
                        f"worker_reassignment.{mapping_name}.{raw_root} must be a list"
                    )
                    continue
                for raw_target in raw_targets:
                    target = canonical_agent_name(config, str(raw_target))
                    if not target or target.casefold() not in known_reassignment_agents:
                        errors.append(
                            f"worker_reassignment.{mapping_name}.{raw_root} has unknown target {raw_target!r}"
                        )
                    elif mapping_name == "owner_fallbacks" and target.casefold() in review_only_keys:
                        errors.append(f"owner_fallbacks.{raw_root} targets review-only agent {raw_target!r}")
    if errors:
        raise ValueError("invalid provider account configuration: " + "; ".join(errors))


def provider_account_id(config: dict[str, Any], provider: str | None) -> str:
    provider_cfg = provider_config_for(config, provider)
    return normalize_agent_id(str(provider_cfg.get("account") or ""))


def agent_provider_key(config: dict[str, Any], agent_id: str | None) -> str:
    """Return the exact configured provider key for an agent.

    Account/concurrency identities intentionally normalize punctuation, while
    provider configuration and capability reports retain keys such as
    ``codex1-1``.  Auth probes must use the latter or slotted providers silently
    miss their own runtime profile.
    """
    normalized_agent = normalize_agent_id(agent_id or "")
    if not normalized_agent:
        return ""
    agent = (config.get("agents", {}) or {}).get(normalized_agent, {}) or {}
    raw_provider = str(agent.get("provider") or "").strip()
    providers = config.get("providers", {}) or {}
    if raw_provider in providers:
        return raw_provider
    return ""


def agent_account_id(config: dict[str, Any], agent_id: str | None) -> str:
    # Provider keys retain punctuation (for example ``codex1-1``), while
    # account identities normalize it.  Resolve the exact provider key before
    # asking for its account or slotted lanes silently lose their account.
    provider_key = agent_provider_key(config, agent_id)
    return provider_account_id(config, provider_key)


def active_account_counts(
    config: dict[str, Any],
    state: dict[str, Any],
    active_statuses: set[str],
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for worker in state.get("workers", {}).values():
        if worker.get("status") not in active_statuses:
            continue
        group_id = provider_account_id(
            config,
            str(worker.get("provider") or worker.get("agent_id") or ""),
        )
        if group_id:
            counts[group_id] = counts.get(group_id, 0) + 1
    return counts


def queued_account_counts(
    config: dict[str, Any],
    state: dict[str, Any],
    events: list[dict[str, Any]] | None = None,
    task_map: dict[str, dict[str, Any]] | None = None,
    *,
    status: Mapping[str, Any] | None = None,
    exclude_event_ids: set[str] | None = None,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    queue_records = state.get("queue", {}).get("events", {})
    active_statuses = {str(value) for value in ready_dispatch_settings(config).get("active_worker_statuses", [])}
    active_queue_event_ids = {
        str(worker.get("queue_event_id") or "")
        for worker in state.get("workers", {}).values()
        if worker.get("status") in active_statuses and worker.get("queue_event_id")
    }
    if events is None:
        events = queue_events(state)
    queued_events = events
    inconsistent_event_ids = (
        exclude_event_ids
        if exclude_event_ids is not None
        else _proven_inconsistent_recovery_queue_rows(
            config,
            state,
            queued_events,
            task_map=task_map,
            status=status,
        )[0]
    )
    for event in queued_events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            continue
        if event_id in inconsistent_event_ids:
            continue
        if event_id in active_queue_event_ids:
            continue
        record = queue_records.get(event_id, {})
        if str(record.get("status") or "") in {"completed", "failed"}:
            continue
        if task_map is not None and stale_dispatch_skip_message(config, event, task_map):
            continue
        group_id = agent_account_id(config, str(event.get("target_agent") or ""))
        if not group_id:
            continue
        counts[group_id] = counts.get(group_id, 0) + 1
    return counts

def queue_event_sort_key(event: Mapping[str, Any]) -> tuple[str, str]:
    if not isinstance(event, Mapping):
        return ("", "")
    created_at = str(event.get("created_at") or event.get("queued_at") or "").strip()
    event_id = str(event.get("event_id") or "").strip()
    return (created_at, event_id)


def _event_has_recovery_receipt(event: Mapping[str, Any]) -> bool:
    if not isinstance(event, Mapping):
        return False
    meta = event.get("metadata")
    return bool(
        str(event.get("recovery_receipt_id") or "").strip()
        or (isinstance(meta, Mapping) and str(meta.get("recovery_receipt_id") or "").strip())
    )


def _queue_event_precedes(
    candidate: Mapping[str, Any],
    current: Mapping[str, Any],
) -> bool:
    """Keep inter-task queue order strictly on (created_at, event_id); narrow
    receipt preference exclusively to competing same-second duplicate intents
    for the same task_id."""
    cand_key = queue_event_sort_key(candidate)
    curr_key = queue_event_sort_key(current)
    cand_task_id = str(candidate.get("task_id") or "").strip()
    curr_task_id = str(current.get("task_id") or "").strip()
    if (
        cand_task_id
        and cand_task_id == curr_task_id
        and cand_key[0] == curr_key[0]
    ):
        cand_rank = 0 if _event_has_recovery_receipt(candidate) else 1
        curr_rank = 0 if _event_has_recovery_receipt(current) else 1
        if cand_rank != curr_rank:
            return cand_rank < curr_rank
    return cand_key < curr_key


def active_execution_resource_counts(
    state: dict[str, Any],
    task_map: Mapping[str, Any],
    active_statuses: set[str],
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for worker in (state.get("workers", {}) or {}).values():
        if not isinstance(worker, Mapping):
            continue
        if str(worker.get("status") or "") not in active_statuses:
            continue
        task_id = str(worker.get("task_id") or "")
        task = task_map.get(task_id)
        if not isinstance(task, Mapping):
            continue
        for res in task_execution_resources(task):
            counts[res] = counts.get(res, 0) + 1
    return counts


def queued_execution_resource_counts(
    config: dict[str, Any],
    state: dict[str, Any],
    events: list[dict[str, Any]] | None = None,
    task_map: dict[str, dict[str, Any]] | None = None,
    *,
    status: Mapping[str, Any] | None = None,
    exclude_event_ids: set[str] | None = None,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    if task_map is None:
        return counts
    queue_records = (state.get("queue", {}) or {}).get("events", {}) or {}
    settings = ready_dispatch_settings(config)
    active_statuses = {
        str(value) for value in settings.get("active_worker_statuses", [])
    }
    active_queue_event_ids = {
        str(worker.get("queue_event_id") or "")
        for worker in (state.get("workers", {}) or {}).values()
        if isinstance(worker, Mapping)
        and str(worker.get("status") or "") in active_statuses
        and worker.get("queue_event_id")
    }
    queued_events = queue_events(state) if events is None else events
    inconsistent_event_ids = (
        exclude_event_ids
        if exclude_event_ids is not None
        else _proven_inconsistent_recovery_queue_rows(
            config,
            state,
            queued_events,
            task_map=task_map,
            status=status,
        )[0]
    )
    for event in queued_events:
        if not isinstance(event, Mapping):
            continue
        event_id = str(event.get("event_id") or "")
        if not event_id or event_id in inconsistent_event_ids or event_id in active_queue_event_ids:
            continue
        record = queue_records.get(event_id, {})
        if not isinstance(record, Mapping):
            record = {}
        if str(record.get("status") or "") in {"completed", "failed"}:
            continue
        if stale_dispatch_skip_message(config, event, task_map):
            continue
        task_id = str(event.get("task_id") or "")
        task = task_map.get(task_id)
        if not isinstance(task, Mapping):
            continue
        for res in task_execution_resources(task):
            counts[res] = counts.get(res, 0) + 1
    return counts


def account_concurrency_limit(
    config: dict[str, Any],
    agent_id: str | None,
    settings: dict[str, Any] | None = None,
) -> int | None:
    settings = settings or ready_dispatch_settings(config)
    group_id = agent_account_id(config, agent_id)
    return rewrite_concurrency.account_limit(
        group_id,
        settings=settings,
    )


def agent_is_dispatch_slot(agent: dict[str, Any] | None) -> bool:
    return bool(isinstance(agent, dict) and str(agent.get("dispatch_slot_for") or "").strip())


def logical_worker_slot_ids(config: dict[str, Any], agent_id: str | None) -> list[str]:
    normalized = normalize_agent_id(agent_id or "")
    if not normalized:
        return []
    agents = config.get("agents", {}) or {}
    logical_agent = agents.get(normalized) or {}
    slot_ids: list[str] = []
    seen: set[str] = set()
    for raw_slot in logical_agent.get("worker_slots", []) or []:
        slot_id = normalize_agent_id(str(raw_slot or ""))
        if slot_id and slot_id in agents and slot_id not in seen:
            seen.add(slot_id)
            slot_ids.append(slot_id)
    for slot_id, slot_agent in agents.items():
        if normalize_agent_id(str((slot_agent or {}).get("dispatch_slot_for") or "")) != normalized:
            continue
        normalized_slot = normalize_agent_id(slot_id)
        if normalized_slot and normalized_slot not in seen:
            seen.add(normalized_slot)
            slot_ids.append(normalized_slot)
    return slot_ids


def dispatch_loop_agent_ids(config: dict[str, Any]) -> list[str]:
    return [
        normalize_agent_id(agent_id)
        for agent_id, agent in (config.get("agents", {}) or {}).items()
        if normalize_agent_id(agent_id) and not agent_is_dispatch_slot(agent)
    ]


def agent_dispatch_capacity(config: dict[str, Any], agent_id: str | None, settings: dict[str, Any] | None = None) -> int:
    normalized = normalize_agent_id(agent_id or "")
    settings = settings or ready_dispatch_settings(config)
    return rewrite_concurrency.max_parallel(
        config,
        normalized,
        settings=settings,
        display_name=display_name_for(config, normalized),
    )


def delivery_health_settings(config: Mapping[str, Any]) -> dict[str, int]:
    """Return the single timing policy for cached delivery evidence.

    The old supervisor had separate 300s admission, 900s cache reuse, pause,
    recovery and hysteresis clocks.  V2 has one evidence TTL and one bounded
    refresh retry interval.  The values live in a dedicated section so no
    provider adapter or queue path can invent its own cadence.
    """

    raw = config.get("delivery_health")
    raw = raw if isinstance(raw, Mapping) else {}

    def positive(name: str, default: int) -> int:
        try:
            return max(1, int(raw.get(name, default)))
        except (TypeError, ValueError):
            return default

    return {
        "evidence_ttl_seconds": positive("evidence_ttl_seconds", 300),
        "retry_after_seconds": positive("retry_after_seconds", 60),
        "refresh_max_per_cycle": positive("refresh_max_per_cycle", 4),
    }


def runtime_delivery_health(state: Mapping[str, Any]) -> dict[str, Any]:
    """Read the one scheduler health authority from runtime state.

    ``provider_capabilities.json`` is intentionally not consulted here: it is
    adapter telemetry and may be stale.  All callers receive a detached,
    normalized snapshot so planning is pure.
    """

    return rewrite_provider_health.normalize_delivery_health(
        state.get("delivery_health") if isinstance(state, Mapping) else None
    )


def _delivery_endpoint_for_agent(
    config: dict[str, Any],
    endpoint_id: str,
    *,
    exclusive: bool,
) -> rewrite_dispatch_admission.DeliveryEndpoint:
    agent = (config.get("agents", {}) or {}).get(normalize_agent_id(endpoint_id))
    agent = agent if isinstance(agent, Mapping) else {}
    provider = agent_provider_key(config, endpoint_id)
    provider_config = provider_config_for(config, provider)
    configured = bool(agent and provider and provider_config)
    # Physical worker slots describe delivery topology, not independent
    # scheduling policy.  Their capacity is governed by the logical parent;
    # requiring agents.<slot>.max_parallel would disable every correctly
    # configured slot because startup validation intentionally requires that
    # field only on logical agents.
    capacity_agent_id = normalize_agent_id(
        str(agent.get("dispatch_slot_for") or endpoint_id)
    )
    # Config validation establishes that every live agent has a supported
    # adapter and provider.  This remaining static gate protects a stale
    # runtime event whose endpoint was removed after it was queued.
    enabled = configured and agent_dispatch_capacity(config, capacity_agent_id) > 0
    return rewrite_dispatch_admission.DeliveryEndpoint(
        endpoint_id=normalize_agent_id(endpoint_id),
        provider_id=provider,
        account_id=agent_account_id(config, endpoint_id),
        enabled=enabled,
        can_auto_deliver=enabled,
        exclusive=exclusive,
    )


def delivery_lane_for_agent(
    config: dict[str, Any],
    agent_id: str,
) -> rewrite_dispatch_admission.DispatchLane:
    """Project configured logical worker topology into pure admission input."""

    logical_id = normalize_agent_id(agent_id)
    configured_slots = logical_worker_slot_ids(config, logical_id)
    slots = configured_slots or [logical_id]
    return rewrite_dispatch_admission.DispatchLane(
        lane_id=logical_id,
        assignment_identity=display_name_for(config, logical_id) or logical_id,
        max_parallel=agent_dispatch_capacity(config, logical_id),
        endpoints=tuple(
            _delivery_endpoint_for_agent(
                config,
                slot,
                exclusive=bool(configured_slots),
            )
            for slot in slots
        ),
        enabled=logical_id in (config.get("agents", {}) or {}),
    )


def _admission_health_records(
    snapshot: Mapping[str, Any],
    bucket: str,
) -> dict[str, rewrite_dispatch_admission.HealthRecord]:
    records: dict[str, rewrite_dispatch_admission.HealthRecord] = {}
    values = snapshot.get(bucket)
    if not isinstance(values, Mapping):
        return records
    for identity, raw in values.items():
        if not isinstance(raw, Mapping):
            continue
        # Apply expiry while projecting the durable document.  The evaluator
        # deliberately has no schema or timestamp parser, but it must never
        # see an expired ``healthy`` entry as launch permission.
        entry = (
            rewrite_provider_health.endpoint_health_entry(snapshot, str(identity))
            if bucket == "endpoints"
            else rewrite_provider_health.account_health_entry(snapshot, str(identity))
        )
        state = str(entry.get("state") or "unknown")
        records[str(identity)] = rewrite_dispatch_admission.HealthRecord(
            state=state,
            retry_at=_parse_iso_utc(str(entry.get("retry_at") or "")),
            refresh_at=_parse_iso_utc(str(entry.get("retry_at") or "")),
        )
    return records




def review_decision_intent_replay_eligible(
    config: dict[str, Any],
    task: Mapping[str, Any],
    agent_name: str,
) -> bool:
    """Whether ``agent_name`` may retry a pending review decision intent.

    A pending ``review_decision_intent`` ordinarily fences every mutation and
    dispatch for its task (see AI_COLLABORATION_GUIDE.md section 3): only the
    exact actor who reserved it may replay the exact same command/message to
    finalize its nonce. This is the one narrow, supervisor-owned exception --
    true only when a durable recovery receipt
    (this module's own ``review_decision_intent_recovery`` receipt) still exactly matches the live
    pending intent's nonce/actor/command/message and the task's current
    generation/digest, and ``agent_name`` is that exact actor. Any drift (a
    different agent, a missing/stale receipt, a changed generation or digest)
    fails closed to the ordinary fence -- this is what prevents both
    impersonation and a generic worker racing the frozen reservation.
    """

    intent = task.get("review_decision_intent")
    if not isinstance(intent, Mapping):
        return False
    if canonical_agent_name(config, agent_name) != canonical_agent_name(
        config, str(intent.get("actor") or "")
    ):
        return False
    return review_decision_intent_recovery_is_current(
        task.get(REVIEW_INTENT_RECOVERY_TASK_KEY),
        task_id=str(task.get("id") or ""),
        task_generation=task_generation(task),
        task_digest=review_intent_recovery_task_digest(task),
        intent=intent,
    )




def idle_delivery_health_refresh_targets(
    config: dict[str, Any],
    state: Mapping[str, Any],
    status_snapshot: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Return due probes for configured endpoints without task demand.

    Admission demand is intentionally still preferred by the caller: it is the
    closest proof needed to unblock a real queue intent.  It cannot, however,
    be the only source of fresh delivery evidence.  A quiet fleet otherwise
    leaves an expired auth or quota observation closed until an unrelated task
    happens to target that lane.

    When ``status_snapshot`` is supplied, only active delivery lanes (lanes with
    active tasks, active workers, or queued delivery intents) are considered for
    idle refresh.  Idle lanes without tasks or workers never receive expensive
    probes.
    """

    active_agent_ids: set[str] | None = None
    if status_snapshot is not None:
        active_agent_ids = set()
        for task in status_snapshot.get("tasks", []) or []:
            if not isinstance(task, Mapping):
                continue
            status = str(task.get("status") or "").lower()
            owner = normalize_agent_id(str(task.get("owner") or ""))
            reviewer = normalize_agent_id(str(task.get("reviewer") or ""))
            if status in {"todo", "in_progress", "review_approved", "blocked"}:
                if owner:
                    active_agent_ids.add(owner)
            elif status == "review":
                if reviewer:
                    active_agent_ids.add(reviewer)
        for worker in (state.get("workers") or {}).values():
            if not isinstance(worker, Mapping):
                continue
            agent_id = normalize_agent_id(str(worker.get("agent_id") or worker.get("logical_agent_id") or ""))
            if agent_id:
                active_agent_ids.add(agent_id)
        for record in ((state.get("queue") or {}).get("events") or {}).values():
            if not isinstance(record, Mapping) or str(record.get("status") or "") in {"completed", "failed"}:
                continue
            intent = record.get("intent") if isinstance(record.get("intent"), Mapping) else record
            agent_id = normalize_agent_id(str(intent.get("target_agent") or ""))
            if agent_id:
                active_agent_ids.add(agent_id)

    health = runtime_delivery_health(state)
    endpoint_health = _admission_health_records(health, "endpoints")
    account_health = _admission_health_records(health, "accounts")
    now = datetime.now(timezone.utc)
    targets: list[dict[str, str]] = []
    seen: set[str] = set()

    for logical_agent_id in dispatch_loop_agent_ids(config):
        if active_agent_ids is not None and logical_agent_id not in active_agent_ids:
            continue
        lane = delivery_lane_for_agent(config, logical_agent_id)
        for endpoint in lane.endpoints:
            endpoint_id = normalize_agent_id(endpoint.endpoint_id)
            if (
                not endpoint_id
                or endpoint_id in seen
                or not endpoint.enabled
                or not endpoint.can_auto_deliver
                or not endpoint.provider_id
                or not endpoint.account_id
            ):
                continue
            _reason, target = rewrite_dispatch_admission.health_gate_for_endpoint(
                endpoint_id=endpoint_id,
                account_id=endpoint.account_id,
                endpoint_health=endpoint_health,
                account_health=account_health,
                now=now,
            )
            if target is None or target.scope is not rewrite_dispatch_admission.HealthScope.ENDPOINT:
                continue
            seen.add(endpoint_id)
            targets.append({"scope": target.scope.value, "id": endpoint_id})
    return targets


def _configured_delivery_endpoints(
    config: dict[str, Any],
) -> list[rewrite_dispatch_admission.DeliveryEndpoint]:
    """Return the exact deliverable endpoints, deduplicated by endpoint id.

    Shared by the due-only scan above and the authorized bypass scan below so
    the two never enumerate a different endpoint set.
    """

    endpoints: list[rewrite_dispatch_admission.DeliveryEndpoint] = []
    seen: set[str] = set()
    for logical_agent_id in dispatch_loop_agent_ids(config):
        lane = delivery_lane_for_agent(config, logical_agent_id)
        for endpoint in lane.endpoints:
            endpoint_id = normalize_agent_id(endpoint.endpoint_id)
            if (
                not endpoint_id
                or endpoint_id in seen
                or not endpoint.enabled
                or not endpoint.can_auto_deliver
                or not endpoint.provider_id
                or not endpoint.account_id
            ):
                continue
            seen.add(endpoint_id)
            endpoints.append(endpoint)
    return endpoints


def reconcile_delivery_health_topology(
    config: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Prune health rows that no longer belong to delivery topology.

    Runtime delivery health is a projection of configured endpoints and the
    capacity accounts those endpoints reference.  A provider declaration on
    its own is not a delivery lane and therefore cannot retain an endpoint or
    account row.  This reconciler deliberately keeps every configured row
    byte-for-byte and leaves all non-health runtime state untouched.

    The caller owns persistence.  Production calls this only from
    ``apply_post_dispatch_maintenance``, inside the existing reserved runtime
    phase and whole-state CAS transaction.
    """

    health = state.get("delivery_health")
    if not isinstance(health, Mapping):
        return False

    endpoints = _configured_delivery_endpoints(config)
    configured = {
        "endpoints": {
            normalize_agent_id(endpoint.endpoint_id) for endpoint in endpoints
        },
        "accounts": {
            normalize_agent_id(endpoint.account_id) for endpoint in endpoints
        },
    }
    updated: dict[str, Any] | None = None
    for bucket, allowed in configured.items():
        records = health.get(bucket)
        if not isinstance(records, Mapping):
            continue
        orphaned = [identity for identity in records if str(identity) not in allowed]
        if not orphaned:
            continue
        if updated is None:
            updated = deepcopy(dict(health))
        updated_records = dict(records)
        for identity in orphaned:
            updated_records.pop(identity, None)
        updated[bucket] = updated_records

    if updated is None:
        return False
    state["delivery_health"] = updated
    return True


def _delivery_health_topology_fingerprint(config: dict[str, Any]) -> str:
    """Hash the exact endpoint/provider/account triples that gate delivery.

    Used to detect a genuine config-topology change so the authorized bypass
    below fires once per new topology instead of every cycle.
    """

    parts = sorted(
        f"{endpoint.endpoint_id}:{endpoint.provider_id}:{endpoint.account_id}"
        for endpoint in _configured_delivery_endpoints(config)
    )
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _delivery_health_refresh_authority(state: Mapping[str, Any]) -> dict[str, Any]:
    supervisor_state = state.get("supervisor") if isinstance(state, Mapping) else None
    authority = (
        supervisor_state.get("delivery_health_refresh_authority")
        if isinstance(supervisor_state, Mapping)
        else None
    )
    return dict(authority) if isinstance(authority, Mapping) else {}


def authorized_delivery_health_refresh_targets(
    config: dict[str, Any],
    state: Mapping[str, Any],
) -> list[dict[str, str]]:
    """Return an exact, bounded refresh scan that may bypass a future retry_at.

    ``idle_delivery_health_refresh_targets`` only proposes a target once its
    own cached retry/refresh deadline has already arrived, which is correct
    steady-state behaviour but leaves a lane closed until that deadline even
    when a live probe would now succeed -- for example right after supervisor
    startup, after the delivery topology itself changed, or when Human/Ops
    has explicitly asked for a fresh read. This scan authorizes exactly those
    three cases and nothing else: it returns targets only when the exact
    delivery topology fingerprint differs from the last one this process
    recorded, or an explicit Human/Ops refresh request is pending. Both
    signals are consumed by
    ``record_delivery_health_refresh_authority_consumed`` in the same cycle
    that folds these targets into the probe demand, so an unchanged topology
    never retriggers the bypass on a later cycle. It never returns a target
    for a lane whose cached evidence is already healthy -- there is nothing
    to repair, so bypassing its retry_at would only spend a probe for no
    reason.
    """

    authority = _delivery_health_refresh_authority(state)
    fingerprint = _delivery_health_topology_fingerprint(config)
    topology_changed = str(authority.get("topology_fingerprint") or "") != fingerprint
    human_ops_requested = bool(authority.get("human_ops_refresh_requested_at"))
    if not topology_changed and not human_ops_requested:
        return []

    health = runtime_delivery_health(state)
    healthy = rewrite_provider_health.DeliveryHealthState.HEALTHY.value
    targets: list[dict[str, str]] = []
    for endpoint in _configured_delivery_endpoints(config):
        endpoint_entry = rewrite_provider_health.endpoint_health_entry(
            health, endpoint.endpoint_id
        )
        account_entry = rewrite_provider_health.account_health_entry(
            health, endpoint.account_id
        )
        if endpoint_entry.get("state") == healthy and account_entry.get("state") == healthy:
            continue
        targets.append(
            {"scope": rewrite_dispatch_admission.HealthScope.ENDPOINT.value, "id": endpoint.endpoint_id}
        )
    return targets


def record_delivery_health_refresh_authority_consumed(
    config: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Persist the topology fingerprint and clear a spent Human/Ops request.

    Must run once per cycle, after ``authorized_delivery_health_refresh_targets``
    has already been folded into that same cycle's probe demand, so the
    bypass it authorized cannot fire again for an unchanged topology or a
    request that was already honoured.
    """

    supervisor_state = state.setdefault("supervisor", {})
    authority = supervisor_state.setdefault("delivery_health_refresh_authority", {})
    fingerprint = _delivery_health_topology_fingerprint(config)
    changed = False
    if authority.get("topology_fingerprint") != fingerprint:
        authority["topology_fingerprint"] = fingerprint
        changed = True
    if authority.get("human_ops_refresh_requested_at"):
        authority["human_ops_refresh_requested_at"] = None
        changed = True
    return changed


def _auto_integrator_unblock_task_id(request: Mapping[str, Any]) -> str:
    return unblock_contract.task_id_from_identity(request)


def _behind_reopen_message(target_branch: str) -> str:
    target = str(target_branch or "dev").strip() or "dev"
    return (
        f"Auto-integrator BEHIND return: merge origin/{target} into the task branch "
        "with no other change and resubmit; reviewer must confirm "
        f"git diff origin/{target}...HEAD equals the previously approved change."
    )


def _source_owned_reopen_message(reason: str, target_branch: str, detail: str) -> str:
    if reason == unblock_contract.EXACT_HEAD_BEHIND_BASE_REASON:
        return _behind_reopen_message(target_branch)
    return (
        f"Auto-integrator source-owned return ({reason}): this repository's fix "
        "belongs to the source task, not a Pantheon tooling repair. Repair the "
        "source branch, push a new head and resubmit for exact-head review; "
        f"prior approval does not carry to a changed head. Detail: {str(detail)[:500]}"
    )


def _validate_auto_integrator_unblock_request(
    config: dict[str, Any], request: Mapping[str, Any], filename: str, status: Mapping[str, Any]
) -> tuple[dict[str, Any], Mapping[str, Any]]:
    """Validate every authority binding without granting publisher identity."""

    required = unblock_contract.REQUEST_FIELDS
    if set(request) != required or request.get("schema") != AUTO_INTEGRATOR_UNBLOCK_REQUEST_SCHEMA:
        raise ValueError("unblock request schema or fields are invalid")
    if filename != unblock_contract.request_filename(request):
        raise ValueError("unblock request filename is not its canonical digest")
    status_root = config_path(config, "status_file").parent.resolve()
    if request.get("status_root") != str(status_root):
        raise ValueError("unblock request status identity mismatch")
    canonical_identity = canonical_task_state_identity(config)
    if request.get("status_identity_sha256") != canonical_identity.get("identity_sha256"):
        raise ValueError("unblock request canonical task-state identity mismatch")
    issued_runtime = status_command_runtime_record_from_env(status_command_runtime_env(config))
    if request.get("command_runtime_sha") != issued_runtime.get("source_sha"):
        raise ValueError("unblock request command runtime is stale or unpromoted")
    source_task_id = str(request.get("source_task_id") or "")
    reason = unblock_contract.validate_reason(request.get("reason"))
    if not (
        unblock_contract.requires_repair_task(reason, request.get("repository_id"))
        or unblock_contract.requires_source_reopen(reason, request.get("repository_id"))
    ):
        raise ValueError("authority/evidence blocker must be resolved on its source task")
    if request.get("unblock_task_id") != _auto_integrator_unblock_task_id(request):
        raise ValueError("unblock request task namespace mismatch")
    source = next(
        (item for item in status.get("tasks", []) if item.get("id") == source_task_id), None
    )
    if not isinstance(source, Mapping):
        raise ValueError("unblock request source task is not active")
    # Enforce again under the canonical lock, including already queued requests
    # from older producers. A caller cannot reset depth in the request body.
    unblock_contract.require_root_repair_source(source_task_id, source)
    if unblock_contract.requires_source_reopen(reason, request.get("repository_id")):
        if str(source.get("status") or "") != "review_approved":
            raise ValueError("unblock request source task is not review_approved")
        if source.get("review_decision_intent") not in (None, {}, []):
            raise ValueError("unblock request source task has a pending review decision intent")
    elif str(source.get("status") or "") not in {"in_progress", "review", "review_approved"}:
        raise ValueError("unblock request source task is not integration-active")
    if task_generation(source) != request.get("source_task_generation"):
        raise ValueError("unblock request source generation is stale")
    binding = source.get("delivery_binding")
    if not isinstance(binding, Mapping):
        raise ValueError("unblock request source lacks canonical delivery binding")
    if request.get("pr") != (binding.get("pr") or binding.get("pr_number")):
        raise ValueError("unblock request PR differs from canonical delivery binding")
    if request.get("head_sha") != str(binding.get("head_sha") or "").lower():
        raise ValueError("unblock request head differs from canonical delivery binding")
    # Canonical identity: target_repo may be written as the config key
    # (execute_plans), display name or slug (execute-plans); the request always
    # carries the config key. Missing target_repo means pantheon; an unknown
    # declared repo fails closed.
    if task_declared_target_repository(source):
        repository_id = task_target_repository_id(config, source)
        if repository_id is None:
            raise ValueError("unblock request source target_repo is not a configured repository")
    else:
        repository_id = "pantheon"
    if request.get("repository_id") != repository_id:
        raise ValueError("unblock request repository differs from canonical task")
    resolve_repository(config, repository_id)
    if request.get("repository_slug") != repository_slug(config, repository_id):
        raise ValueError("unblock request repository slug is not canonical")
    workflow = config.get("branch_workflow") or {}
    workflow = workflow if isinstance(workflow, Mapping) else {}
    auto = workflow.get("auto_integrator") or config.get("auto_integrator") or {}
    auto = auto if isinstance(auto, Mapping) else {}
    expected_owner = str(auto.get("unblock_owner") or source.get("owner") or "")
    expected_reviewer = str(auto.get("unblock_reviewer") or source.get("reviewer") or "")
    if request.get("owner") != expected_owner or request.get("reviewer") != expected_reviewer:
        raise ValueError("unblock request owner/reviewer differs from canonical task")
    return dict(request), source


AUTO_INTEGRATOR_UNBLOCK_DELIVERY_RULE = (
    "Delivery rule: deliver the fix from this repair task's own branch and PR only. "
    "Do NOT push to the source task's branch: commits carrying this repair task's "
    "Task-ID make the source task's handoff fail the commit trailer check. "
    "If the defect is in the source PR's own commits, start from origin/dev and "
    "restate the needed change as your own commit. "
    "If you need a file outside this task's artifact contract, report a block "
    "naming that file instead of working around it."
)


def materialize_auto_integrator_unblock_requests(config: dict[str, Any]) -> bool:
    """Supervisor-only, authoritative and idempotent unblock materialization."""

    inbox = config_path(config, "status_file").parent / AUTO_INTEGRATOR_UNBLOCK_INBOX
    if not inbox.exists():
        return False
    if inbox.is_symlink() or not inbox.is_dir():
        raise RuntimeError(f"auto-integrator unblock inbox is unsafe: {inbox}")
    changed = False
    status_path = config_path(config, "status_file")
    status_root = status_path.parent
    receipt_root = status_root / AUTO_INTEGRATOR_UNBLOCK_RECEIPTS
    archive_root = status_root / AUTO_INTEGRATOR_UNBLOCK_ARCHIVE

    def finalize(
        path: Path,
        outcome: str,
        detail: str,
        task_id: str = "",
        *,
        coalesced_identity=None,
        request_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        destination_dir = archive_root / outcome
        receipt_dir = receipt_root / outcome
        destination_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        receipt_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        receipt: dict[str, Any] = {
            "schema": unblock_contract.RECEIPT_SCHEMA,
            "request_sha256": path.stem,
            "outcome": outcome,
            "detail": detail[:500],
            "task_id": task_id,
            "processed_at": utc_now(),
        }
        if coalesced_identity is not None:
            receipt["coalesced_identity"] = coalesced_identity
        if request_metadata is not None:
            for key in (
                "reason",
                "source_task_id",
                "source_task_generation",
                "repository_id",
                "repository_slug",
                "pr",
                "head_sha",
            ):
                if key in request_metadata:
                    receipt[key] = request_metadata[key]
        write_json(receipt_dir / f"{path.stem}.json", receipt)
        os.replace(path, destination_dir / path.name)

    def finalize_safely(
        path: Path, outcome: str, detail: str, task_id: str = ""
    ) -> bool:
        """Keep a request retryable when receipt or archive finalization fails."""

        try:
            finalize(path, outcome, detail, task_id)
        except Exception:
            return False
        return True

    for path in sorted(inbox.glob("*.json"))[:AUTO_INTEGRATOR_UNBLOCK_DRAIN_MAX]:
        if path.is_symlink() or not path.is_file():
            continue
        try:
            request = load_json(path, default={})
            if not isinstance(request, Mapping):
                raise ValueError("unblock request is not a JSON object")
            if unblock_contract.requires_source_reopen(
                str(request.get("reason") or ""), request.get("repository_id")
            ):
                with canonical_task_state_lock_file(status_path, shared=False, nonblocking=False):
                    status = load_status(config)
                    valid, source = _validate_auto_integrator_unblock_request(
                        config, request, path.name, status
                    )
                    task_id = valid["unblock_task_id"]
                    binding = source.get("delivery_binding")
                    binding = binding if isinstance(binding, Mapping) else {}
                    repo_meta = resolve_repository(config, str(valid["repository_id"]))
                    target_branch = (
                        str(binding.get("base") or repo_meta.get("default_branch") or "dev").strip()
                        or "dev"
                    )
                    reopen_message = _source_owned_reopen_message(
                        str(valid["reason"]), target_branch, str(valid["detail"])
                    )
                script, env = status_command_subprocess_context(config)
                env["AI_NAME"] = "Human/Ops"
                env["PANTHEON_LOCAL_HUMAN_OPS"] = "1"
                env["HUMAN_OPS_REASON"] = f"auto-integrator-behind-unblock:{path.stem}"
                result = subprocess.run(
                    [
                        sys.executable,
                        str(script),
                        "reopen",
                        str(valid["source_task_id"]),
                        reopen_message,
                    ],
                    cwd=str(status_root),
                    capture_output=True,
                    text=True,
                    env=env,
                )
                if result.returncode != 0:
                    write_activity_log(
                        config,
                        {
                            "type": "auto_integrator_unblock_reopen_failed",
                            "task_id": str(valid["source_task_id"]),
                            "request_sha256": path.stem,
                            "message": (
                                result.stderr.strip()
                                or result.stdout.strip()
                                or "Auto-integrator BEHIND source reopen failed."
                            )[:1000],
                        },
                    )
                    continue
                finalize(
                    path,
                    "processed",
                    "reopened source task",
                    task_id,
                    request_metadata=valid,
                )
                changed = True
                continue
            with canonical_task_state_lock_file(status_path, shared=False, nonblocking=False):
                status = load_status(config)
                valid, source = _validate_auto_integrator_unblock_request(
                    config, request, path.name, status
                )
                task_id = valid["unblock_task_id"]
                # Coalesce retry generations and changing symptoms for the same
                # source delivery under the canonical lock. Preserve the first
                # task/provenance and bind this request's receipt to that scope.
                identity = unblock_contract.repair_identity(valid)
                same_scope = [item for item in status.get("tasks", [])
                              if isinstance(item.get("unblock_request"), Mapping)
                              and unblock_contract.repair_identity(item["unblock_request"]) == identity]
                if len(same_scope) > 1:
                    raise ValueError("multiple existing repair tasks for the same delivery require consolidation")
                if same_scope and same_scope[0].get("id") != task_id:
                    finalize(path, "processed", "coalesced with existing delivery repair",
                             str(same_scope[0]["id"]), coalesced_identity=identity)
                    continue
                if task_id in (status.get("terminal_facts") or {}):
                    raise ValueError("unblock task is already terminal; cannot resurrect")
                existing = next(
                    (item for item in status.get("tasks", []) if item.get("id") == task_id),
                    None,
                )
                if existing is not None:
                    provenance = existing.get("unblock_request")
                    expected_provenance = {
                        "request_sha256": path.stem,
                        "source_task_id": valid["source_task_id"],
                        "source_task_generation": valid["source_task_generation"],
                        "repository_slug": valid["repository_slug"],
                        "pr": valid["pr"],
                        "head_sha": valid["head_sha"],
                        "command_runtime_sha": valid["command_runtime_sha"],
                    }
                    if provenance != expected_provenance:
                        raise ValueError("existing unblock task provenance mismatch")
                    finalize(path, "processed", "already materialized", task_id)
                    continue
                timestamp = utc_now()
                detail = str(valid["detail"])
                unblock_next = f"{detail}\n\n{AUTO_INTEGRATOR_UNBLOCK_DELIVERY_RULE}"
                unblock_task: dict[str, Any] = {
                    "id": task_id,
                    "title": f"Unblock integration for {valid['source_task_id']}: {valid['reason']}",
                    "phase": "Auto-integrator unblock",
                    "owner": valid["owner"],
                    "reviewer": valid["reviewer"],
                    "status": "todo",
                    "generation": 1,
                    "depends_on": [],
                    "target_repo": valid["repository_id"],
                    "summary_zh": (
                        f"auto-integrator 無法安全整合 {valid['source_task_id']}: "
                        f"{valid['reason']}. 請修正 PR/rebase/CI 後交回整合。"
                    ),
                    "acceptance": [
                        f"Root cause for {valid['source_task_id']} integration blocker is documented",
                        (
                            "The fix is delivered from this repair task's own branch and PR "
                            f"(Task-ID {task_id} only); the source PR is superseded or no longer stranded"
                        ),
                    ],
                    "artifacts": [
                        "scripts/git/auto_integrator.py",
                        f"docs/deployment/evidence/{task_id}/evidence.json",
                    ],
                    "next": unblock_next,
                    "last_update": timestamp,
                    "auto_created_by": "supervisor:auto_integrator_unblock_request",
                    "auto_generated": True,
                    "unblock_request": {
                        "request_sha256": path.stem,
                        "source_task_id": valid["source_task_id"],
                        "source_task_generation": valid["source_task_generation"],
                        "repository_slug": valid["repository_slug"],
                        "pr": valid["pr"],
                        "head_sha": valid["head_sha"],
                        "command_runtime_sha": valid["command_runtime_sha"],
                    },
                }
                if len(unblock_next.encode("utf-8")) <= 16 * 1024:
                    unblock_task["brief"] = unblock_next
                status.setdefault("tasks", []).append(unblock_task)
                event = {
                "event_id": f"auto-integrator-unblock-{path.stem}",
                "ts": timestamp,
                "agent": "Orchestrator",
                "type": "auto_integrator_unblock_materialized",
                "task_id": task_id,
                "source_task_id": valid["source_task_id"],
                "message": detail,
                }
                status["status_activity_outbox"] = _compose_status_activity_outbox(
                    status.get("status_activity_outbox"), event
                )
                write_status(config, status, source="supervisor-auto-integrator-unblock")
            finalize(path, "processed", "materialized", task_id)
            changed = True
        except (KeyError, ValueError) as exc:
            finalize_safely(path, "rejected", str(exc))
        except Exception as exc:
            finalize_safely(path, "error", f"{type(exc).__name__}: {exc}")
    if changed:
        sync_status_pipeline(config)
    return changed


def request_delivery_health_refresh(state: dict[str, Any]) -> bool:
    """Record an explicit Human/Ops request for the authorized bypass scan.

    Callers must hold the runtime-state lock (``runtime_state_update``); this
    function only mutates the given in-memory snapshot.
    """

    supervisor_state = state.setdefault("supervisor", {})
    authority = supervisor_state.setdefault("delivery_health_refresh_authority", {})
    authority["human_ops_refresh_requested_at"] = utc_now()
    return True


def probe_demanded_delivery_health(
    config: dict[str, Any],
    demands: Iterable[Mapping[str, Any]],
    *,
    quiet: bool,
    state: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Observe only exact endpoints requested by the pure evaluator.

    This is deliberately post-delivery I/O.  A stale lane is fail-closed for
    the current cycle, but a fresh healthy lane never waits for another
    provider CLI subprocess before its queue intent is launched.  Account
    capacity is evidenced through the endpoint that made the request; there
    is no separate account probe or old pause-recovery scheduler.
    """

    max_refresh = delivery_health_settings(config)["refresh_max_per_cycle"]
    endpoint_ids: list[str] = []
    demand_flags: dict[str, bool] = {}
    for raw in demands:
        if not isinstance(raw, Mapping) or str(raw.get("scope") or "") != "endpoint":
            continue
        endpoint_id = normalize_agent_id(str(raw.get("id") or ""))
        if endpoint_id and endpoint_id not in endpoint_ids:
            endpoint_ids.append(endpoint_id)
            if raw.get("check_capacity"):
                demand_flags[endpoint_id] = True
        elif endpoint_id and raw.get("check_capacity"):
            demand_flags[endpoint_id] = True
        if len(endpoint_ids) >= max_refresh:
            break

    health = runtime_delivery_health(state) if state is not None else {}
    accounts = health.get("accounts", {}) if isinstance(health, Mapping) else {}

    observations: list[dict[str, Any]] = []
    for endpoint_id in endpoint_ids:
        provider_id = agent_provider_key(config, endpoint_id)
        account_id = agent_account_id(config, endpoint_id)
        if not provider_id or not account_id:
            continue
        account_entry = (
            rewrite_provider_health.account_health_entry(health, account_id)
            if isinstance(health, Mapping)
            else {}
        )
        if account_entry.get("state") == "unknown" and isinstance(health, Mapping):
            accounts_bucket = health.get("accounts", {})
            if isinstance(accounts_bucket, Mapping):
                for k in accounts_bucket:
                    if normalize_agent_id(str(k)) == account_id:
                        account_entry = rewrite_provider_health.account_health_entry(health, str(k))
                        break
        needs_capacity = (
            demand_flags.get(endpoint_id, False)
            or account_entry.get("state") != "healthy"
            or account_entry.get("reason_kind") in (
                "quota_terminal",
                "quota",
                "quota_reached",
                "capacity",
                "capacity_retryable",
            )
            or bool(account_entry.get("quota_reset_at"))
        )
        probe_kwargs: dict[str, Any] = {"force": True}
        provider_cfg = (config.get("providers", {}) or {}).get(provider_id, {}) or {}
        delivery_mode = str(provider_cfg.get("delivery_mode") or provider_id).strip().lower()
        if delivery_mode == "antigravity" or (
            needs_capacity and (delivery_mode == "claude_cli" or demand_flags.get(endpoint_id, False))
        ):
            probe_kwargs["check_capacity"] = True
        probe = _safe_phase(
            f"probe_delivery_health:{endpoint_id}",
            probe_provider_auth,
            config,
            provider_id,
            **probe_kwargs,
        )
        if not isinstance(probe, Mapping):
            probe = {
                "provider": provider_id,
                "ready": False,
                "status": "probe_error",
                "error": "delivery health probe returned no normalized observation",
                "checked_at": utc_now(),
                "source": "live",
            }
        observations.append(
            {
                "endpoint_id": endpoint_id,
                "account_id": account_id,
                "probe": dict(probe),
            }
        )
    return observations


def apply_delivery_health_observations(
    config: dict[str, Any],
    state: dict[str, Any],
    observations: Iterable[Mapping[str, Any]],
) -> bool:
    """Commit post-I/O endpoint observations to the one health authority."""

    settings = delivery_health_settings(config)
    snapshot = runtime_delivery_health(state)
    updated = snapshot
    for observation in observations:
        if not isinstance(observation, Mapping):
            continue
        endpoint_id = str(observation.get("endpoint_id") or "").strip()
        account_id = str(observation.get("account_id") or "").strip()
        probe = observation.get("probe")
        if not endpoint_id or not account_id or not isinstance(probe, Mapping):
            continue
        updated = rewrite_provider_health.apply_probe(
            updated,
            endpoint_id=endpoint_id,
            account_id=account_id,
            probe=probe,
            valid_for_seconds=settings["evidence_ttl_seconds"],
            retry_after_seconds=settings["retry_after_seconds"],
        )
    if updated == snapshot:
        return False
    state["delivery_health"] = updated
    return True


def record_delivery_health_failure(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    agent_id: str | None,
    failure_kind: str,
    detail: str | None = None,
    retry_at: object = None,
) -> bool:
    """Project a worker failure into the same admission evidence document."""

    endpoint_id = normalize_agent_id(str(agent_id or ""))
    account_id = agent_account_id(config, endpoint_id)
    if not endpoint_id or not account_id:
        return False
    settings = delivery_health_settings(config)
    before = runtime_delivery_health(state)
    after = rewrite_provider_health.apply_failure(
        before,
        endpoint_id=endpoint_id,
        account_id=account_id,
        failure_kind=failure_kind,
        retry_at=retry_at,
        valid_for_seconds=settings["evidence_ttl_seconds"],
        retry_after_seconds=settings["retry_after_seconds"],
        detail=detail,
    )
    if after == before:
        return False
    state["delivery_health"] = after
    return True


def record_delivery_health_worker_progress(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: Mapping[str, Any],
) -> bool:
    """Let live model output from a worker clear a stale auth verdict on its endpoint."""

    endpoint_id = normalize_agent_id(str(worker.get("agent_id") or ""))
    progress_at = _parse_iso_utc(str(worker.get("last_work_progress_at") or ""))
    if not endpoint_id or progress_at is None:
        return False
    before = runtime_delivery_health(state)
    after = rewrite_provider_health.apply_worker_progress(
        before,
        endpoint_id=endpoint_id,
        progress_at=progress_at,
        valid_for_seconds=delivery_health_settings(config)["evidence_ttl_seconds"],
    )
    if after == before:
        return False
    state["delivery_health"] = after
    return True


def worker_execution_context_files(task_id: str | None) -> list[str]:
    """Describe worker context without writing into the command checkout.

    The common context helper materializes a generated task brief beside the
    supervisor source.  That is appropriate for an interactive source
    checkout, but a mutable bootstrap incumbent must keep its tracked source
    tree byte-clean until promotion captures it.  Isolated worker preparation
    already copies a status-root brief when one exists and otherwise renders
    the brief inside the task worktree, so queue construction only needs the
    stable repository-relative destination here.
    """

    files = ["AI_COLLABORATION_GUIDE.md"]
    normalized_task_id = normalize_agent_id(task_id or "")
    if normalized_task_id:
        files.append(
            f".orchestrator/task-briefs/{normalized_task_id}.md"
        )
    for relative_path in (
        ".orchestrator/skills/worker-anchor-commit.md",
        ".orchestrator/skills/task-closeout-finalization.md",
    ):
        if (THIS_DIR.parent / relative_path).is_file():
            files.append(relative_path)
    files.append("ai-status.json")
    return files


def _materialized_todo_retry_allows_in_progress_continuation(
    *,
    config: Mapping[str, Any] | None,
    task: Mapping[str, Any],
    canonical_receipt: Mapping[str, Any],
    replacement: Mapping[str, Any],
    rep_record: Mapping[str, Any],
    rep_queue_id: str,
    rep_run_id: str,
    runtime_state: Mapping[str, Any] | None,
    expected_actor_norm: str,
    norm_actor: Callable[[Any], str],
    event_reason: str = REASON_OWNED_IN_PROGRESS,
) -> bool:
    """Allow an owned_in_progress or owned_finalize successor after a proven materialized owner retry."""

    previous = canonical_receipt.get("previous")
    prev_status = (
        str(previous.get("status") or "").strip().lower()
        if isinstance(previous, Mapping)
        else ""
    )
    if event_reason == REASON_OWNED_IN_PROGRESS:
        if prev_status != "todo":
            return False
        expected_rep_reason = REASON_OWNED_READY
    elif event_reason == REASON_OWNED_FINALIZE:
        if prev_status == "todo":
            expected_rep_reason = REASON_OWNED_READY
        elif prev_status == "in_progress":
            expected_rep_reason = REASON_OWNED_IN_PROGRESS
        else:
            return False
    else:
        return False

    rep_skip_reason = str(rep_record.get("skip_reason") or "").strip()
    if rep_skip_reason not in {
        "stale_dispatch_event",
        "task_generation_changed_before_launch",
    }:
        return False

    receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
    rep_task_id = str(task.get("id") or "").strip()
    rep_gen = _strict_positive_int(replacement.get("task_generation"))
    if (
        not receipt_id
        or not rep_task_id
        or rep_gen is None
        or rep_gen != task_generation(task)
    ):
        return False

    rep_intent_ok, rep_validated_receipt = validated_queue_intent_binding(
        rep_record,
        event_id=rep_queue_id,
        task_id=rep_task_id,
        task_generation=rep_gen,
    )
    if not rep_intent_ok or rep_validated_receipt != receipt_id:
        return False

    rep_intent = rep_record.get("intent")
    if not isinstance(rep_intent, Mapping):
        return False
    if str(rep_intent.get("reason") or "").strip() != expected_rep_reason:
        return False
    rep_record_reason = str(rep_record.get("reason") or "").strip()
    if rep_record_reason and rep_record_reason != expected_rep_reason:
        return False

    if norm_actor(replacement.get("agent")) != expected_actor_norm:
        return False
    rep_owner_norm = norm_actor(replacement.get("owner"))
    if rep_owner_norm and rep_owner_norm != expected_actor_norm:
        return False
    if (
        norm_actor(
            rep_intent.get("target_display_name") or rep_intent.get("target_agent")
        )
        != expected_actor_norm
    ):
        return False

    rep_retry_parent = str(rep_record.get("retry_parent_run_id") or "").strip()
    rep_approval_parent = str(rep_record.get("approval_parent_run_id") or "").strip()
    if rep_retry_parent and rep_approval_parent and rep_retry_parent != rep_approval_parent:
        return False
    rep_parent_run_id = rep_retry_parent or rep_approval_parent
    if not rep_parent_run_id:
        return False

    if not worker_retry_parent_matches_recovery_replacement(
        runtime_state,
        receipt_id=receipt_id,
        task_id=rep_task_id,
        task_generation=rep_gen,
        queue_event_id=rep_queue_id,
        replacement_run_id=rep_run_id,
        parent_run_id=rep_parent_run_id,
    ):
        return False

    lineage_ok, lineage = validated_recovery_retry_lineage(
        rep_record,
        receipt_id=receipt_id,
        task_id=rep_task_id,
        task_generation=rep_gen,
        queue_event_id=rep_queue_id,
        replacement_run_id=rep_run_id,
    )
    if not lineage_ok:
        return False
    if lineage is not None and lineage["root_reason"] != expected_rep_reason:
        return False

    workers_map = (
        runtime_state.get("workers")
        if isinstance(runtime_state, Mapping)
        else None
    )
    if not isinstance(workers_map, Mapping):
        return False
    visited: set[str] = set()
    cur_run_id = rep_parent_run_id
    while cur_run_id:
        if cur_run_id in visited:
            return False
        visited.add(cur_run_id)
        ancestor = workers_map.get(cur_run_id)
        if ancestor is None:
            if lineage is None:
                return False
            root_worker = workers_map.get(rep_run_id)
            if root_worker is not None:
                root_snap = root_worker.get("request_snapshot") if isinstance(root_worker, Mapping) else None
                if (
                    not isinstance(root_snap, Mapping)
                    or str(root_snap.get("reason") or "").strip() != expected_rep_reason
                ):
                    return False
            return True
        if not isinstance(ancestor, Mapping):
            return False
        snap = ancestor.get("request_snapshot")
        if (
            not isinstance(snap, Mapping)
            or str(snap.get("reason") or "").strip() != expected_rep_reason
        ):
            return False
        if cur_run_id == rep_run_id:
            return True
        cur_run_id = str(ancestor.get("parent_run_id") or "").strip()
    return False


def _event_matches_review_requeue_record(
    *,
    record: Mapping[str, Any],
    event: Mapping[str, Any],
    event_id: str,
    rep_queue_id: str,
    requeue_record: Mapping[str, Any],
    queue_events_map: Mapping[str, Any] | None,
) -> bool:
    """Verify the queue intent/event binds the exact current canonical review_requeue_intent."""

    requeue_intent_id = str(requeue_record.get("intent_id") or "").strip()
    requeue_status = str(requeue_record.get("status") or "").strip()
    if not requeue_intent_id or requeue_status not in {"pending", "materialized"}:
        return False

    if str(event.get("review_requeue_intent_id") or "").strip() != requeue_intent_id:
        return False
    event_meta = event.get("metadata")
    if event_meta is not None:
        if (
            not isinstance(event_meta, Mapping)
            or str(event_meta.get("review_requeue_intent_id") or "").strip()
            != requeue_intent_id
        ):
            return False

    record_intent = record.get("intent")
    if isinstance(record_intent, Mapping):
        if (
            str(record_intent.get("review_requeue_intent_id") or "").strip()
            != requeue_intent_id
        ):
            return False
        rec_meta = record_intent.get("metadata")
        if rec_meta is not None:
            if (
                not isinstance(rec_meta, Mapping)
                or str(rec_meta.get("review_requeue_intent_id") or "").strip()
                != requeue_intent_id
            ):
                return False

    event_key = str(event.get("event_key") or event.get("key") or "").strip()
    if not event_key:
        return False
    rec_event_key = str(record.get("event_key") or "").strip()
    if rec_event_key and rec_event_key != event_key:
        return False
    if isinstance(record_intent, Mapping):
        rec_intent_key = str(
            record_intent.get("event_key") or record_intent.get("key") or ""
        ).strip()
        if rec_intent_key and rec_intent_key != event_key:
            return False

    if requeue_status == "materialized":
        mat_qid = str(requeue_record.get("queue_event_id") or "").strip()
        mat_key = str(requeue_record.get("event_key") or "").strip()
        if (
            not mat_qid
            or mat_qid == rep_queue_id
            or mat_qid != event_id
            or not mat_key
            or mat_key != event_key
        ):
            return False
        return True

    if f'"review_requeue_intent_id": "{requeue_intent_id}"' not in event_key:
        return False
    if isinstance(event_meta, Mapping):
        embedded_task = event_meta.get("task")
        if (
            isinstance(embedded_task, Mapping)
            and REVIEW_REQUEUE_INTENT_KEY in embedded_task
            and embedded_task.get(REVIEW_REQUEUE_INTENT_KEY) != requeue_record
        ):
            return False
    if isinstance(queue_events_map, Mapping):
        for other_qid, other_row in queue_events_map.items():
            if str(other_qid or "").strip() == event_id:
                continue
            if not isinstance(other_row, Mapping):
                continue
            other_intent = other_row.get("intent")
            if (
                isinstance(other_intent, Mapping)
                and str(other_intent.get("review_requeue_intent_id") or "").strip()
                == requeue_intent_id
            ):
                return False
    return True


def _released_recovery_run_matches_replacement(
    *,
    runtime_state: Mapping[str, Any] | None,
    rep_record: Mapping[str, Any],
    receipt_id: str,
    task_id: str,
    rep_gen: int,
    rep_queue_id: str,
    rep_run_id: str,
    released_run: str,
) -> bool:
    """Verify a released recovery run is the replacement or its proven retry descendant."""

    if not released_run:
        return False
    if released_run == rep_run_id:
        return True

    rep_retry_parent = str(rep_record.get("retry_parent_run_id") or "").strip()
    rep_approval_parent = str(rep_record.get("approval_parent_run_id") or "").strip()
    if rep_retry_parent and rep_approval_parent and rep_retry_parent != rep_approval_parent:
        return False
    rep_parent = rep_retry_parent or rep_approval_parent
    if not rep_parent:
        return False

    lineage_ok, lineage = validated_recovery_retry_lineage(
        rep_record,
        receipt_id=receipt_id,
        task_id=task_id,
        task_generation=rep_gen,
        queue_event_id=rep_queue_id,
        replacement_run_id=rep_run_id,
    )
    if not lineage_ok:
        return False

    workers_map = (
        runtime_state.get("workers")
        if isinstance(runtime_state, Mapping)
        else None
    )
    released_worker = (
        workers_map.get(released_run)
        if isinstance(workers_map, Mapping)
        else None
    )
    if released_worker is None:
        if lineage is None:
            return False
    else:
        if not isinstance(released_worker, Mapping):
            return False
        if (
            str(released_worker.get("status") or "").strip().lower()
            not in {"completed", "done", "failed", "retry_queued"}
            or str(released_worker.get("run_id") or "").strip() != released_run
            or str(released_worker.get("task_id") or "").strip() != task_id
            or _strict_positive_int(released_worker.get("task_generation")) != rep_gen
            or str(released_worker.get("queue_event_id") or "").strip() != rep_queue_id
            or str(released_worker.get("recovery_receipt_id") or "").strip()
            != receipt_id
            or str(released_worker.get("parent_run_id") or "").strip() != rep_parent
        ):
            return False

    if lineage is None:
        if not isinstance(workers_map, Mapping):
            return False
        return _worker_parent_chain_reaches_replacement(
            workers_map,
            receipt_id=receipt_id,
            task_id=task_id,
            task_generation=rep_gen,
            queue_event_id=rep_queue_id,
            replacement_run_id=rep_run_id,
            start_parent_run_id=rep_parent,
            initial_visited={released_run},
        )

    if (
        lineage.get("latest_run_id") != released_run
        or lineage.get("latest_status") != "started"
        or lineage.get("latest_parent_run_id") != rep_parent
        or int(lineage.get("retry_hop_count") or 0) < 1
    ):
        return False
    return _worker_parent_chain_reaches_replacement_with_lineage(
        workers_map if isinstance(workers_map, Mapping) else {},
        receipt_id=receipt_id,
        task_id=task_id,
        task_generation=rep_gen,
        queue_event_id=rep_queue_id,
        replacement_run_id=rep_run_id,
        start_parent_run_id=rep_parent,
        lineage=lineage,
        start_step=1,
        initial_visited={released_run},
    )


def _has_completed_same_gen_successor_progress(
    *,
    runtime_state: Mapping[str, Any] | None,
    task_id: str,
    task_generation: int,
    rep_queue_id: str,
    rep_run_id: str,
    event_id: str,
    allowed_reasons: set[str],
) -> bool:
    """Verify at least one non-recovery same-generation successor completed cleanly."""

    if not task_id or task_generation < 1 or not allowed_reasons:
        return False
    queue_obj = (
        runtime_state.get("queue")
        if isinstance(runtime_state, Mapping)
        else None
    )
    queue_events_map = (
        queue_obj.get("events") if isinstance(queue_obj, Mapping) else None
    )
    workers_map = (
        runtime_state.get("workers")
        if isinstance(runtime_state, Mapping)
        else None
    )

    if isinstance(queue_events_map, Mapping):
        for raw_qid, qrow in queue_events_map.items():
            qid = str(raw_qid or "").strip()
            if (
                not qid
                or qid in {rep_queue_id, event_id}
                or not isinstance(qrow, Mapping)
            ):
                continue
            q_status = str(qrow.get("status") or "").strip().lower()
            if (
                q_status not in {"completed", "done"}
                or str(qrow.get("skip_reason") or "").strip()
                or str(qrow.get("lost_lease_receipt_id") or "").strip()
            ):
                continue
            qok, qrcpt = validated_queue_intent_binding(
                qrow,
                event_id=qid,
                task_id=task_id,
                task_generation=task_generation,
            )
            if not qok or qrcpt != "":
                continue
            q_intent = qrow.get("intent")
            if not isinstance(q_intent, Mapping) or str(
                q_intent.get("reason") or ""
            ).strip() not in allowed_reasons:
                continue
            q_run = str(qrow.get("run_id") or "").strip()
            q_lease = str(qrow.get("lease_owner") or "").strip()
            if q_run and q_lease and q_run != q_lease:
                continue
            eff_run = q_run or q_lease
            if not eff_run or eff_run == rep_run_id:
                continue
            if isinstance(workers_map, Mapping) and eff_run in workers_map:
                ow = workers_map.get(eff_run)
                if not isinstance(ow, Mapping):
                    continue
                if (
                    str(ow.get("status") or "").strip().lower()
                    not in {"completed", "done"}
                    or str(ow.get("run_id") or "").strip() != eff_run
                    or str(ow.get("task_id") or "").strip() != task_id
                    or _strict_positive_int(ow.get("task_generation"))
                    != task_generation
                    or str(ow.get("queue_event_id") or "").strip() != qid
                    or str(ow.get("recovery_receipt_id") or "").strip() != ""
                ):
                    continue
                wok, wrcpt = validated_worker_nested_bindings(
                    ow,
                    event_id=qid,
                    task_id=task_id,
                    task_generation=task_generation,
                )
                if not wok or wrcpt != "":
                    continue
            return True

    if isinstance(workers_map, Mapping):
        for raw_owid, owner_worker in workers_map.items():
            if not isinstance(owner_worker, Mapping):
                continue
            ow_run_id = str(owner_worker.get("run_id") or "").strip()
            if (
                not ow_run_id
                or ow_run_id != str(raw_owid or "").strip()
                or ow_run_id == rep_run_id
            ):
                continue
            if (
                str(owner_worker.get("status") or "").strip().lower()
                not in {"completed", "done"}
            ):
                continue
            ow_qid = str(owner_worker.get("queue_event_id") or "").strip()
            if not ow_qid or ow_qid in {rep_queue_id, event_id}:
                continue
            if (
                str(owner_worker.get("task_id") or "").strip() != task_id
                or _strict_positive_int(owner_worker.get("task_generation"))
                != task_generation
                or str(owner_worker.get("recovery_receipt_id") or "").strip() != ""
            ):
                continue
            ow_snap = owner_worker.get("request_snapshot")
            if not isinstance(ow_snap, Mapping) or str(
                ow_snap.get("reason") or ""
            ).strip() not in allowed_reasons:
                continue
            wok, wrcpt = validated_worker_nested_bindings(
                owner_worker,
                event_id=ow_qid,
                task_id=task_id,
                task_generation=task_generation,
            )
            if not wok or wrcpt != "":
                continue
            if isinstance(queue_events_map, Mapping) and ow_qid in queue_events_map:
                qrow = queue_events_map.get(ow_qid)
                if not isinstance(qrow, Mapping):
                    continue
                if (
                    str(qrow.get("status") or "").strip().lower()
                    not in {"completed", "done"}
                    or str(qrow.get("skip_reason") or "").strip()
                    or str(qrow.get("lost_lease_receipt_id") or "").strip()
                ):
                    continue
                qok, qrcpt = validated_queue_intent_binding(
                    qrow,
                    event_id=ow_qid,
                    task_id=task_id,
                    task_generation=task_generation,
                )
                if not qok or qrcpt != "":
                    continue
                q_intent = qrow.get("intent")
                if not isinstance(q_intent, Mapping) or str(
                    q_intent.get("reason") or ""
                ).strip() not in allowed_reasons:
                    continue
                q_run = str(qrow.get("run_id") or "").strip()
                q_lease = str(qrow.get("lease_owner") or "").strip()
                if (q_run and q_run != ow_run_id) or (
                    q_lease and q_lease != ow_run_id
                ):
                    continue
            return True

    return False


def _retained_recovery_predecessor_released(
    *,
    runtime_state: Mapping[str, Any] | None,
    rep_record: Mapping[str, Any] | None,
    receipt_id: str,
    receipt_role: str,
    task_id: str,
    rep_gen: int,
    rep_queue_id: str,
    rep_run_id: str,
    allow_failed_or_stale_skip: bool = True,
    allow_superseded: bool = False,
) -> bool:
    """Validate any retained predecessor worker and queue evidence for release."""

    allowed_worker_statuses = (
        {"completed", "done", "failed", "retry_queued", "superseded"}
        if allow_superseded
        else {"completed", "done", "failed", "retry_queued"}
    )
    workers_map = (
        runtime_state.get("workers")
        if isinstance(runtime_state, Mapping)
        else None
    )
    matching_workers: list[tuple[str, str, Mapping[str, Any]]] = []
    if isinstance(workers_map, Mapping):
        for raw_wid, worker in workers_map.items():
            if not isinstance(worker, Mapping):
                continue
            w_run_id = str(worker.get("run_id") or "").strip()
            w_queue_id = str(worker.get("queue_event_id") or "").strip()
            w_receipt_id = str(worker.get("recovery_receipt_id") or "").strip()
            is_rep_worker = (
                w_run_id == rep_run_id or str(raw_wid or "").strip() == rep_run_id
            )
            matches_rep = (
                is_rep_worker
                or w_queue_id == rep_queue_id
                or bool(receipt_id and w_receipt_id == receipt_id)
            )
            if not matches_rep:
                continue
            w_status = str(worker.get("status") or "").strip().lower()
            if w_status not in allowed_worker_statuses:
                return False
            if not w_run_id or w_run_id != str(raw_wid or "").strip():
                return False
            if is_rep_worker and w_run_id != rep_run_id:
                return False
            if (
                str(worker.get("task_id") or "").strip() != task_id
                or _strict_positive_int(worker.get("task_generation")) != rep_gen
                or w_queue_id != rep_queue_id
                or w_receipt_id != receipt_id
            ):
                return False
            nested_ok, nested_rcpt = validated_worker_nested_bindings(
                worker,
                event_id=rep_queue_id,
                task_id=task_id,
                task_generation=rep_gen,
            )
            if not nested_ok or (nested_rcpt and nested_rcpt != receipt_id):
                return False
            matching_workers.append((w_run_id, w_status, worker))

    def _proven_retry_ancestors(
        start_parent: str,
        *,
        exclude_run: str = "",
        include_rep_root_if_lineage: bool = False,
    ) -> set[str]:
        ancestors: set[str] = set()
        if not isinstance(workers_map, Mapping):
            return ancestors
        visited: set[str] = set()
        cur = str(start_parent or "").strip()
        while cur:
            if cur in visited or cur == exclude_run:
                break
            visited.add(cur)
            cur_worker = workers_map.get(cur)
            if not isinstance(cur_worker, Mapping):
                break
            ancestors.add(cur)
            if cur == rep_run_id:
                break
            cur = str(cur_worker.get("parent_run_id") or "").strip()
        if (
            include_rep_root_if_lineage
            and rep_run_id
            and rep_run_id != exclude_run
            and rep_run_id not in ancestors
        ):
            root_worker = workers_map.get(rep_run_id)
            if (
                isinstance(root_worker, Mapping)
                and str(root_worker.get("status") or "").strip().lower()
                == "retry_queued"
                and not str(root_worker.get("parent_run_id") or "").strip()
            ):
                ancestors.add(rep_run_id)
        return ancestors

    if rep_record is None:
        if isinstance(workers_map, Mapping):
            for w_run_id, _w_status, worker in matching_workers:
                w_parent = str(worker.get("parent_run_id") or "").strip()
                if w_run_id == rep_run_id:
                    if w_parent:
                        return False
                elif not w_parent or w_parent == w_run_id:
                    return False
                seen_chain = {w_run_id}
                cur_p = w_parent
                while cur_p:
                    if cur_p in seen_chain:
                        return False
                    seen_chain.add(cur_p)
                    p_worker = workers_map.get(cur_p)
                    if not isinstance(p_worker, Mapping):
                        break
                    cur_p = str(p_worker.get("parent_run_id") or "").strip()
        if allow_failed_or_stale_skip:
            return True
        if any(w_status == "failed" for _wid, w_status, _w in matching_workers):
            return False
        retry_runs = {
            w_run_id
            for w_run_id, w_status, _w in matching_workers
            if w_status == "retry_queued"
        }
        if not retry_runs:
            return True
        completed_descendants = [
            (w_run_id, worker)
            for w_run_id, w_status, worker in matching_workers
            if w_status in {"completed", "done"} and w_run_id != rep_run_id
        ]
        if len(completed_descendants) != 1 or not isinstance(workers_map, Mapping):
            return False
        desc_run_id, desc_worker = completed_descendants[0]
        if any(
            w_status in {"completed", "done"} and w_run_id != desc_run_id
            for w_run_id, w_status, _w in matching_workers
        ):
            return False
        chain_ancestors: set[str] = set()
        visited_chain = {desc_run_id}
        cur_p = str(desc_worker.get("parent_run_id") or "").strip()
        reached_rep = False
        while cur_p:
            if cur_p in visited_chain:
                return False
            visited_chain.add(cur_p)
            p_worker = workers_map.get(cur_p)
            if not isinstance(p_worker, Mapping):
                return False
            chain_ancestors.add(cur_p)
            if cur_p == rep_run_id:
                reached_rep = True
                break
            cur_p = str(p_worker.get("parent_run_id") or "").strip()
        if not reached_rep:
            return False
        return retry_runs.issubset(chain_ancestors)

    if not isinstance(rep_record, Mapping):
        return False
    if str(rep_record.get("lost_lease_receipt_id") or "").strip():
        return False
    rep_record_status = str(rep_record.get("status") or "").strip().lower()
    allowed_record_statuses = (
        {"completed", "done", "failed"}
        if allow_failed_or_stale_skip
        else {"completed", "done"}
    )
    if rep_record_status not in allowed_record_statuses:
        return False
    rep_intent_ok, rep_validated_receipt = validated_queue_intent_binding(
        rep_record,
        event_id=rep_queue_id,
        task_id=task_id,
        task_generation=rep_gen,
    )
    if not rep_intent_ok or rep_validated_receipt != receipt_id:
        return False
    rep_intent = rep_record.get("intent")
    if isinstance(rep_intent, Mapping):
        rep_intent_reason = str(rep_intent.get("reason") or "").strip()
        expected_rep_reasons = (
            {REASON_REVIEW_READY}
            if receipt_role == "reviewer"
            else {
                REASON_OWNED_READY,
                REASON_OWNED_IN_PROGRESS,
                REASON_OWNED_FINALIZE,
            }
        )
        if rep_intent_reason and rep_intent_reason not in expected_rep_reasons:
            return False

    rep_skip_reason = str(rep_record.get("skip_reason") or "").strip()
    rep_run_field = str(rep_record.get("run_id") or "").strip()
    rep_lease_owner = str(rep_record.get("lease_owner") or "").strip()
    if rep_run_field and rep_lease_owner and rep_run_field != rep_lease_owner:
        return False
    released_run = rep_run_field or rep_lease_owner

    if rep_record_status in {"completed", "done"} and not rep_skip_reason:
        terminal_released_statuses = (
            {"completed", "done", "superseded"}
            if allow_superseded
            else {"completed", "done"}
        )
        proven_ancestors: set[str] = set()
        if released_run:
            if not _released_recovery_run_matches_replacement(
                runtime_state=runtime_state,
                rep_record=rep_record,
                receipt_id=receipt_id,
                task_id=task_id,
                rep_gen=rep_gen,
                rep_queue_id=rep_queue_id,
                rep_run_id=rep_run_id,
                released_run=released_run,
            ):
                return False
            if isinstance(workers_map, Mapping) and released_run in workers_map:
                rel_worker = workers_map.get(released_run)
                if (
                    not isinstance(rel_worker, Mapping)
                    or str(rel_worker.get("status") or "").strip().lower()
                    not in terminal_released_statuses
                ):
                    return False
            if released_run != rep_run_id:
                rep_retry_parent = str(rep_record.get("retry_parent_run_id") or "").strip()
                rep_approval_parent = str(
                    rep_record.get("approval_parent_run_id") or ""
                ).strip()
                if (
                    rep_retry_parent
                    and rep_approval_parent
                    and rep_retry_parent != rep_approval_parent
                ):
                    return False
                rep_parent = rep_retry_parent or rep_approval_parent
                if not rep_parent:
                    return False
                lineage_ok, lineage = validated_recovery_retry_lineage(
                    rep_record,
                    receipt_id=receipt_id,
                    task_id=task_id,
                    task_generation=rep_gen,
                    queue_event_id=rep_queue_id,
                    replacement_run_id=rep_run_id,
                )
                if not lineage_ok:
                    return False
                proven_ancestors = _proven_retry_ancestors(
                    rep_parent,
                    exclude_run=released_run,
                    include_rep_root_if_lineage=(
                        lineage is not None
                        and int(lineage.get("retry_hop_count") or 0) >= 1
                    ),
                )
        completed_seen = 0
        for w_run_id, w_status, _worker in matching_workers:
            if w_status in terminal_released_statuses:
                completed_seen += 1
                if released_run:
                    if w_run_id != released_run:
                        return False
                elif completed_seen > 1:
                    return False
            elif w_status == "retry_queued":
                if w_run_id not in proven_ancestors:
                    return False
            else:
                return False
        return True

    if allow_failed_or_stale_skip and (
        (rep_record_status == "failed" and not rep_skip_reason)
        or (
            rep_record_status in {"completed", "done"}
            and rep_skip_reason
            in {"stale_dispatch_event", "task_generation_changed_before_launch"}
        )
    ):
        if (
            bool(str(rep_record.get("lease_released_at") or "").strip())
            and bool(released_run)
            and _released_recovery_run_matches_replacement(
                runtime_state=runtime_state,
                rep_record=rep_record,
                receipt_id=receipt_id,
                task_id=task_id,
                rep_gen=rep_gen,
                rep_queue_id=rep_queue_id,
                rep_run_id=rep_run_id,
                released_run=released_run,
            )
        ):
            proven_ancestors = set()
            if released_run != rep_run_id:
                rep_retry_parent = str(rep_record.get("retry_parent_run_id") or "").strip()
                rep_approval_parent = str(
                    rep_record.get("approval_parent_run_id") or ""
                ).strip()
                if (
                    rep_retry_parent
                    and rep_approval_parent
                    and rep_retry_parent != rep_approval_parent
                ):
                    return False
                rep_parent = rep_retry_parent or rep_approval_parent
                if not rep_parent:
                    return False
                lineage_ok, lineage = validated_recovery_retry_lineage(
                    rep_record,
                    receipt_id=receipt_id,
                    task_id=task_id,
                    task_generation=rep_gen,
                    queue_event_id=rep_queue_id,
                    replacement_run_id=rep_run_id,
                )
                if not lineage_ok:
                    return False
                proven_ancestors = _proven_retry_ancestors(
                    rep_parent,
                    exclude_run=released_run,
                    include_rep_root_if_lineage=(
                        lineage is not None
                        and int(lineage.get("retry_hop_count") or 0) >= 1
                    ),
                )
            for w_run_id, w_status, _worker in matching_workers:
                if w_run_id == released_run:
                    continue
                if w_status != "retry_queued" or w_run_id not in proven_ancestors:
                    return False
            return True
        if not released_run:
            rep_retry_parent = str(rep_record.get("retry_parent_run_id") or "").strip()
            rep_approval_parent = str(
                rep_record.get("approval_parent_run_id") or ""
            ).strip()
            if (
                rep_retry_parent
                and rep_approval_parent
                and rep_retry_parent != rep_approval_parent
            ):
                return False
            rep_parent = rep_retry_parent or rep_approval_parent
            if rep_parent and worker_retry_parent_matches_recovery_replacement(
                runtime_state,
                receipt_id=receipt_id,
                task_id=task_id,
                task_generation=rep_gen,
                queue_event_id=rep_queue_id,
                replacement_run_id=rep_run_id,
                parent_run_id=rep_parent,
            ):
                lineage_ok, lineage = validated_recovery_retry_lineage(
                    rep_record,
                    receipt_id=receipt_id,
                    task_id=task_id,
                    task_generation=rep_gen,
                    queue_event_id=rep_queue_id,
                    replacement_run_id=rep_run_id,
                )
                if not lineage_ok:
                    return False
                proven_ancestors = _proven_retry_ancestors(
                    rep_parent,
                    include_rep_root_if_lineage=(
                        lineage is not None
                        and int(lineage.get("retry_hop_count") or 0) >= 1
                    ),
                )
                for w_run_id, w_status, _worker in matching_workers:
                    if w_status != "retry_queued" or w_run_id not in proven_ancestors:
                        return False
                return True
        return False

    return False


def _materialized_recovery_allows_review_requeue_dispatch(
    *,
    config: Mapping[str, Any] | None,
    canonical_status: Mapping[str, Any] | None,
    record: Mapping[str, Any],
    event: Mapping[str, Any],
    event_id: str,
    task: Mapping[str, Any],
    canonical_receipt: Mapping[str, Any],
    replacement: Mapping[str, Any],
    rep_record: Mapping[str, Any] | None,
    rep_queue_id: str,
    rep_run_id: str,
    runtime_state: Mapping[str, Any] | None,
) -> bool:
    """Admit exact current review_requeue_intent after materialized recovery release."""

    if str(task.get("waiting_for") or "").strip():
        return False
    if task.get("review_decision_intent") not in (None, {}, []):
        return False
    if isinstance(canonical_status, Mapping):
        wait = inspect_dispatch_wait(
            dict(config) if isinstance(config, Mapping) else {},
            canonical_status,
            task,
        )
        if (
            wait.get("human_ops_hold")
            or wait.get("open_blockers")
            or wait.get("waiting_for")
        ):
            return False

    requeue_record = task_review_requeue_record(task)
    if requeue_record is None:
        return False

    queue_obj = (
        runtime_state.get("queue")
        if isinstance(runtime_state, Mapping)
        else None
    )
    queue_events_map = (
        queue_obj.get("events") if isinstance(queue_obj, Mapping) else None
    )
    if not _event_matches_review_requeue_record(
        record=record,
        event=event,
        event_id=event_id,
        rep_queue_id=rep_queue_id,
        requeue_record=requeue_record,
        queue_events_map=queue_events_map,
    ):
        return False

    norm_task_id = str(task.get("id") or "").strip()
    rep_gen = _strict_positive_int(replacement.get("task_generation"))
    receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
    if not norm_task_id or rep_gen is None or not receipt_id:
        return False

    receipt_role = str(
        canonical_receipt.get("recovery_role") or replacement.get("role") or ""
    ).strip()
    return _retained_recovery_predecessor_released(
        runtime_state=runtime_state,
        rep_record=rep_record,
        receipt_id=receipt_id,
        receipt_role=receipt_role,
        task_id=norm_task_id,
        rep_gen=rep_gen,
        rep_queue_id=rep_queue_id,
        rep_run_id=rep_run_id,
        allow_failed_or_stale_skip=True,
    )


def _materialized_recovery_allows_review_decision_intent_replay_dispatch(
    *,
    config: Mapping[str, Any] | None,
    canonical_status: Mapping[str, Any] | None,
    record: Mapping[str, Any],
    event: Mapping[str, Any],
    event_id: str,
    task: Mapping[str, Any],
    canonical_receipt: Mapping[str, Any],
    replacement: Mapping[str, Any],
    rep_record: Mapping[str, Any] | None,
    rep_queue_id: str,
    rep_run_id: str,
    runtime_state: Mapping[str, Any] | None,
    expected_actor_norm: str,
    norm_actor: Callable[[Any], str],
    expected_statuses: set[str],
    receipt_role: str,
) -> bool:
    """Admit one supervisor-authorized review_decision_intent replay after recovery."""

    if receipt_role == "reviewer":
        previous = canonical_receipt.get("previous")
        prev_status = (
            str(previous.get("status") or "").strip().lower()
            if isinstance(previous, Mapping)
            else ""
        )
        if prev_status not in ({"review"} | expected_statuses):
            return False

    if str(task.get("waiting_for") or "").strip():
        return False
    if task.get(REVIEW_REQUEUE_INTENT_KEY) not in (None, {}, []):
        return False
    if isinstance(canonical_status, Mapping):
        wait = inspect_dispatch_wait(
            dict(config) if isinstance(config, Mapping) else {},
            canonical_status,
            task,
        )
        if (
            wait.get("human_ops_hold")
            or wait.get("open_blockers")
            or wait.get("waiting_for")
        ):
            return False

    norm_task_id = str(task.get("id") or "").strip()
    rep_gen = _strict_positive_int(replacement.get("task_generation"))
    receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
    if (
        not norm_task_id
        or rep_gen is None
        or not receipt_id
        or task_generation(dict(task)) != rep_gen
    ):
        return False

    intent = task.get("review_decision_intent")
    if not isinstance(intent, Mapping):
        return False
    intent_command = str(intent.get("command") or "").strip()
    intent_nonce = str(intent.get("nonce") or "").strip()
    if intent_command not in {"approve", "reopen"} or not intent_nonce:
        return False
    if str(intent.get("task_id") or "").strip() != norm_task_id:
        return False
    current_task_digest = str(review_intent_recovery_task_digest(dict(task)) or "").strip()
    if (
        not current_task_digest
        or str(intent.get("task_digest") or "").strip() != current_task_digest
    ):
        return False

    event_actor_raw = str(
        event.get("target_display_name") or event.get("target_agent") or ""
    ).strip()
    if isinstance(config, Mapping):
        if not review_decision_intent_replay_eligible(
            dict(config), task, event_actor_raw
        ):
            return False
    else:
        if norm_actor(intent.get("actor")) != expected_actor_norm:
            return False
        if not review_decision_intent_recovery_is_current(
            task.get(REVIEW_INTENT_RECOVERY_TASK_KEY),
            task_id=norm_task_id,
            task_generation=rep_gen,
            task_digest=current_task_digest,
            intent=intent,
        ):
            return False

    if not _retained_recovery_predecessor_released(
        runtime_state=runtime_state,
        rep_record=rep_record,
        receipt_id=receipt_id,
        receipt_role=receipt_role,
        task_id=norm_task_id,
        rep_gen=rep_gen,
        rep_queue_id=rep_queue_id,
        rep_run_id=rep_run_id,
        allow_failed_or_stale_skip=True,
        allow_superseded=(receipt_role == "reviewer"),
    ):
        return False

    workers_map = (
        runtime_state.get("workers")
        if isinstance(runtime_state, Mapping)
        else None
    )
    live_statuses = {
        "started",
        "running",
        "waiting_approval",
        "retry_backoff",
        "stalled",
        "recovery_pending",
        "promotion_drained",
        "suspended_approval",
    }
    if isinstance(config, Mapping):
        live_statuses |= normalized_status_set(
            ready_dispatch_settings(dict(config)).get("active_worker_statuses"),
            [],
        )
    if isinstance(workers_map, Mapping):
        for worker in workers_map.values():
            if not isinstance(worker, Mapping):
                continue
            if (
                str(worker.get("task_id") or "").strip() == norm_task_id
                and str(worker.get("status") or "").strip().lower() in live_statuses
            ):
                return False

    if not rewrite_task_machine.delivery_binding_is_current(task):
        return False
    current_digest = str(rewrite_task_machine.delivery_binding_digest(task) or "").strip()
    if not current_digest:
        return False

    intent_binding = intent.get("binding")
    task_binding = task.get("delivery_binding")
    if (
        isinstance(intent_binding, Mapping)
        and intent_binding
        and isinstance(task_binding, Mapping)
    ):
        intent_head = str(intent_binding.get("head_sha") or "").strip().lower()
        task_head = str(task_binding.get("head_sha") or "").strip().lower()
        if intent_head and task_head and intent_head != task_head:
            return False
        if (
            intent_binding.get("pr") is not None
            and task_binding.get("pr") is not None
            and intent_binding.get("pr") != task_binding.get("pr")
        ):
            return False
        intent_em = intent_binding.get("evidence_manifest")
        task_em = task_binding.get("evidence_manifest")
        if isinstance(intent_em, Mapping) and isinstance(task_em, Mapping):
            intent_blob = str(intent_em.get("blob_sha") or "").strip().lower()
            task_blob = str(task_em.get("blob_sha") or "").strip().lower()
            if intent_blob and task_blob and intent_blob != task_blob:
                return False

    event_key = str(event.get("event_key") or event.get("key") or "").strip()
    digest_marker = f'"delivery_binding_digest": "{current_digest}"'
    if not event_key or digest_marker not in event_key:
        return False
    rec_event_key = str(record.get("event_key") or "").strip()
    if rec_event_key and rec_event_key != event_key:
        return False
    record_intent = record.get("intent")
    if isinstance(record_intent, Mapping):
        rec_intent_key = str(
            record_intent.get("event_key") or record_intent.get("key") or ""
        ).strip()
        if rec_intent_key and rec_intent_key != event_key:
            return False

    embedded_tasks: list[Mapping[str, Any]] = []
    for container in (event, record_intent):
        if not isinstance(container, Mapping):
            continue
        direct_task = container.get("task")
        if isinstance(direct_task, Mapping):
            embedded_tasks.append(direct_task)
        meta = container.get("metadata")
        if isinstance(meta, Mapping) and isinstance(meta.get("task"), Mapping):
            embedded_tasks.append(meta["task"])
    nonce_marker = f"replay nonce {intent_nonce}:"
    for embedded_task in embedded_tasks:
        if (
            "delivery_binding" in embedded_task
            and rewrite_task_machine.delivery_binding_digest(embedded_task)
            != current_digest
        ):
            return False
        if "next" in embedded_task:
            next_text = str(embedded_task.get("next") or "")
            if "replay nonce " in next_text and nonce_marker not in next_text:
                return False

    queue_obj = (
        runtime_state.get("queue")
        if isinstance(runtime_state, Mapping)
        else None
    )
    queue_events_map = (
        queue_obj.get("events") if isinstance(queue_obj, Mapping) else None
    )
    if isinstance(queue_events_map, Mapping):
        for raw_other_qid, other_row in queue_events_map.items():
            norm_other_qid = str(raw_other_qid or "").strip()
            if not norm_other_qid or norm_other_qid in {event_id, rep_queue_id}:
                continue
            if not isinstance(other_row, Mapping):
                continue
            other_intent = other_row.get("intent")
            other_intent_map = other_intent if isinstance(other_intent, Mapping) else {}
            other_task_id = str(
                other_row.get("task_id") or other_intent_map.get("task_id") or ""
            ).strip()
            if other_task_id != norm_task_id:
                continue
            other_status = str(other_row.get("status") or "").strip().lower()
            if other_status in {"started", "waiting_approval", "retry_backoff"}:
                return False
            raw_other_gen = (
                other_row.get("task_generation")
                if other_row.get("task_generation") is not None
                else other_intent_map.get("task_generation")
            )
            other_gen = _strict_positive_int(raw_other_gen)
            other_reason = str(
                other_row.get("reason") or other_intent_map.get("reason") or ""
            ).strip()
            if (
                other_gen == rep_gen
                and other_reason == REASON_REVIEW_READY
                and other_status in {"queued", "pending"}
            ):
                return False

    return True


def _materialized_recovery_allows_fresh_review_handoff_dispatch(
    *,
    config: Mapping[str, Any] | None,
    canonical_status: Mapping[str, Any] | None,
    record: Mapping[str, Any],
    event: Mapping[str, Any],
    event_id: str,
    task: Mapping[str, Any],
    canonical_receipt: Mapping[str, Any],
    replacement: Mapping[str, Any],
    rep_record: Mapping[str, Any] | None,
    rep_queue_id: str,
    rep_run_id: str,
    runtime_state: Mapping[str, Any] | None,
    expected_actor_norm: str,
    norm_actor: Callable[[Any], str],
    expected_statuses: set[str],
) -> bool:
    """Admit a proven fresh same-generation review_ready_dispatch after reviewer recovery."""

    previous = canonical_receipt.get("previous")
    prev_status = (
        str(previous.get("status") or "").strip().lower()
        if isinstance(previous, Mapping)
        else ""
    )
    if prev_status not in ({"review"} | expected_statuses):
        return False

    if str(task.get("waiting_for") or "").strip():
        return False
    if task.get("review_decision_intent") not in (None, {}, []):
        return False
    if task.get(REVIEW_REQUEUE_INTENT_KEY) not in (None, {}, []):
        return False
    if isinstance(canonical_status, Mapping):
        wait = inspect_dispatch_wait(
            dict(config) if isinstance(config, Mapping) else {},
            canonical_status,
            task,
        )
        if (
            wait.get("human_ops_hold")
            or wait.get("open_blockers")
            or wait.get("waiting_for")
        ):
            return False

    norm_task_id = str(task.get("id") or "").strip()
    rep_gen = _strict_positive_int(replacement.get("task_generation"))
    receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
    if not norm_task_id or rep_gen is None or not receipt_id:
        return False

    if not _retained_recovery_predecessor_released(
        runtime_state=runtime_state,
        rep_record=rep_record,
        receipt_id=receipt_id,
        receipt_role="reviewer",
        task_id=norm_task_id,
        rep_gen=rep_gen,
        rep_queue_id=rep_queue_id,
        rep_run_id=rep_run_id,
        allow_failed_or_stale_skip=True,
    ):
        return False

    if not rewrite_task_machine.delivery_binding_is_current(task):
        return False
    current_digest = str(rewrite_task_machine.delivery_binding_digest(task) or "").strip()
    if not current_digest:
        return False

    event_key = str(event.get("event_key") or event.get("key") or "").strip()
    digest_marker = f'"delivery_binding_digest": "{current_digest}"'
    if not event_key or digest_marker not in event_key:
        return False
    rec_event_key = str(record.get("event_key") or "").strip()
    if rec_event_key and rec_event_key != event_key:
        return False
    record_intent = record.get("intent")
    if isinstance(record_intent, Mapping):
        rec_intent_key = str(
            record_intent.get("event_key") or record_intent.get("key") or ""
        ).strip()
        if rec_intent_key and rec_intent_key != event_key:
            return False

    embedded_tasks: list[Mapping[str, Any]] = []
    for container in (event, record_intent):
        if not isinstance(container, Mapping):
            continue
        direct_task = container.get("task")
        if isinstance(direct_task, Mapping):
            embedded_tasks.append(direct_task)
        meta = container.get("metadata")
        if isinstance(meta, Mapping) and isinstance(meta.get("task"), Mapping):
            embedded_tasks.append(meta["task"])
    for embedded_task in embedded_tasks:
        if (
            "delivery_binding" in embedded_task
            and rewrite_task_machine.delivery_binding_digest(embedded_task)
            != current_digest
        ):
            return False

    if isinstance(rep_record, Mapping):
        rep_intent = rep_record.get("intent")
        rep_intent_map = rep_intent if isinstance(rep_intent, Mapping) else {}
        for raw_rep_key in (
            rep_record.get("event_key"),
            rep_intent_map.get("event_key"),
            rep_intent_map.get("key"),
        ):
            if digest_marker in str(raw_rep_key or ""):
                return False
        rep_meta = rep_intent_map.get("metadata")
        for rep_task in (
            rep_intent_map.get("task"),
            rep_meta.get("task") if isinstance(rep_meta, Mapping) else None,
        ):
            if (
                isinstance(rep_task, Mapping)
                and "delivery_binding" in rep_task
                and rewrite_task_machine.delivery_binding_digest(rep_task)
                == current_digest
            ):
                return False

    prev_continuation = (
        previous.get("continuation") if isinstance(previous, Mapping) else None
    )
    prev_source = (
        prev_continuation.get("source")
        if isinstance(prev_continuation, Mapping)
        else None
    )
    prev_head_sha = (
        str(prev_source.get("head_sha") or "").strip().lower()
        if isinstance(prev_source, Mapping)
        else ""
    )
    task_binding = task.get("delivery_binding")
    current_head_sha = (
        str(task_binding.get("head_sha") or "").strip().lower()
        if isinstance(task_binding, Mapping)
        and str(task_binding.get("kind") or "").strip() == "pull_request"
        else ""
    )
    if prev_head_sha and current_head_sha and current_head_sha == prev_head_sha:
        return False

    queue_obj = (
        runtime_state.get("queue")
        if isinstance(runtime_state, Mapping)
        else None
    )
    queue_events_map = (
        queue_obj.get("events") if isinstance(queue_obj, Mapping) else None
    )
    workers_map = (
        runtime_state.get("workers")
        if isinstance(runtime_state, Mapping)
        else None
    )

    if isinstance(queue_events_map, Mapping):
        for raw_other_qid, other_row in queue_events_map.items():
            norm_other_qid = str(raw_other_qid or "").strip()
            if not norm_other_qid or norm_other_qid in {event_id, rep_queue_id}:
                continue
            if not isinstance(other_row, Mapping):
                continue
            other_intent = other_row.get("intent")
            other_intent_map = other_intent if isinstance(other_intent, Mapping) else {}
            other_task_id = str(
                other_row.get("task_id") or other_intent_map.get("task_id") or ""
            ).strip()
            raw_other_gen = (
                other_row.get("task_generation")
                if other_row.get("task_generation") is not None
                else other_intent_map.get("task_generation")
            )
            other_gen = _strict_positive_int(raw_other_gen)
            other_reason = str(
                other_row.get("reason") or other_intent_map.get("reason") or ""
            ).strip()
            if (
                other_task_id != norm_task_id
                or other_gen != rep_gen
                or other_reason != REASON_REVIEW_READY
            ):
                continue
            if not any(
                digest_marker in str(raw_k or "")
                for raw_k in (
                    other_row.get("event_key"),
                    other_intent_map.get("event_key"),
                    other_intent_map.get("key"),
                )
            ):
                continue
            other_status = str(other_row.get("status") or "").strip().lower()
            other_skip = str(other_row.get("skip_reason") or "").strip()
            if other_status in {
                "queued",
                "pending",
                "started",
                "waiting_approval",
                "retry_backoff",
            } or (other_status in {"completed", "done"} and not other_skip):
                return False

    proof_a = _has_completed_same_gen_successor_progress(
        runtime_state=runtime_state,
        task_id=norm_task_id,
        task_generation=rep_gen,
        rep_queue_id=rep_queue_id,
        rep_run_id=rep_run_id,
        event_id=event_id,
        allowed_reasons={REASON_OWNED_IN_PROGRESS, REASON_OWNED_READY},
    )

    proof_b = bool(
        prev_head_sha and current_head_sha and prev_head_sha != current_head_sha
    )

    proof_c = False
    mat_dt = parse_runtime_timestamp(
        str(canonical_receipt.get("materialized_at") or "").strip()
    )
    expected_owner_norm = norm_actor(task.get("owner"))
    if (
        mat_dt is not None
        and expected_owner_norm
        and isinstance(canonical_status, Mapping)
    ):
        for handoff in canonical_status.get("handoffs") or []:
            if not isinstance(handoff, Mapping):
                continue
            if (
                str(handoff.get("task_id") or "").strip() != norm_task_id
                or str(handoff.get("status") or "").strip().lower() != "pending"
                or norm_actor(handoff.get("from")) != expected_owner_norm
                or norm_actor(handoff.get("to")) != expected_actor_norm
            ):
                continue
            h_dt = parse_runtime_timestamp(
                str(handoff.get("created_at") or "").strip()
            )
            if (
                h_dt is not None
                and (h_dt.tzinfo is not None) == (mat_dt.tzinfo is not None)
                and h_dt > mat_dt
            ):
                proof_c = True
                break

    return bool(proof_a or proof_b or proof_c)


def _materialized_recovery_allows_owned_finalize_dispatch(
    *,
    config: Mapping[str, Any] | None,
    canonical_status: Mapping[str, Any] | None,
    task: Mapping[str, Any],
    canonical_receipt: Mapping[str, Any],
    replacement: Mapping[str, Any],
    rep_record: Mapping[str, Any] | None,
    rep_queue_id: str,
    rep_run_id: str,
    runtime_state: Mapping[str, Any] | None,
    event_id: str,
    expected_actor_norm: str,
    norm_actor: Callable[[Any], str],
) -> bool:
    """Admit same-generation owned_finalize_dispatch after proven owner recovery release."""

    previous = canonical_receipt.get("previous")
    prev_status = (
        str(previous.get("status") or "").strip().lower()
        if isinstance(previous, Mapping)
        else ""
    )
    if prev_status not in {"todo", "in_progress"}:
        return False

    if str(task.get("waiting_for") or "").strip():
        return False
    if task.get("review_decision_intent") not in (None, {}, []):
        return False
    if task.get(REVIEW_REQUEUE_INTENT_KEY) not in (None, {}, []):
        return False
    if isinstance(canonical_status, Mapping):
        wait = inspect_dispatch_wait(
            dict(config) if isinstance(config, Mapping) else {},
            canonical_status,
            task,
        )
        if (
            wait.get("human_ops_hold")
            or wait.get("open_blockers")
            or wait.get("waiting_for")
        ):
            return False

    norm_task_id = str(task.get("id") or "").strip()
    rep_gen = _strict_positive_int(replacement.get("task_generation"))
    receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
    receipt_role = str(
        canonical_receipt.get("recovery_role") or replacement.get("role") or ""
    ).strip()
    if not norm_task_id or rep_gen is None or not receipt_id:
        return False

    if _retained_recovery_predecessor_released(
        runtime_state=runtime_state,
        rep_record=rep_record,
        receipt_id=receipt_id,
        receipt_role=receipt_role,
        task_id=norm_task_id,
        rep_gen=rep_gen,
        rep_queue_id=rep_queue_id,
        rep_run_id=rep_run_id,
        allow_failed_or_stale_skip=False,
    ):
        return True

    if isinstance(rep_record, Mapping):
        rep_record_status = str(rep_record.get("status") or "").strip().lower()
        if (
            rep_record_status in {"completed", "done"}
            and not str(rep_record.get("lost_lease_receipt_id") or "").strip()
            and _materialized_todo_retry_allows_in_progress_continuation(
                config=config,
                task=task,
                canonical_receipt=canonical_receipt,
                replacement=replacement,
                rep_record=rep_record,
                rep_queue_id=rep_queue_id,
                rep_run_id=rep_run_id,
                runtime_state=runtime_state,
                expected_actor_norm=expected_actor_norm,
                norm_actor=norm_actor,
                event_reason=REASON_OWNED_FINALIZE,
            )
            and _retained_recovery_predecessor_released(
                runtime_state=runtime_state,
                rep_record=rep_record,
                receipt_id=receipt_id,
                receipt_role=receipt_role,
                task_id=norm_task_id,
                rep_gen=rep_gen,
                rep_queue_id=rep_queue_id,
                rep_run_id=rep_run_id,
                allow_failed_or_stale_skip=True,
            )
        ):
            return True

    if _retained_recovery_predecessor_released(
        runtime_state=runtime_state,
        rep_record=rep_record,
        receipt_id=receipt_id,
        receipt_role=receipt_role,
        task_id=norm_task_id,
        rep_gen=rep_gen,
        rep_queue_id=rep_queue_id,
        rep_run_id=rep_run_id,
        allow_failed_or_stale_skip=True,
    ) and _has_completed_same_gen_successor_progress(
        runtime_state=runtime_state,
        task_id=norm_task_id,
        task_generation=rep_gen,
        rep_queue_id=rep_queue_id,
        rep_run_id=rep_run_id,
        event_id=event_id,
        allowed_reasons={
            REASON_OWNED_IN_PROGRESS,
            REASON_OWNED_READY,
            REASON_REVIEW_READY,
        },
    ):
        return True

    return False


def _materialized_recovery_allows_successor_dispatch(
    *,
    config: Mapping[str, Any] | None,
    canonical_status: Mapping[str, Any] | None = None,
    record: Mapping[str, Any],
    event: Mapping[str, Any],
    event_id: str,
    task: Mapping[str, Any],
    canonical_receipt: Mapping[str, Any],
    replacement: Mapping[str, Any],
    rep_queue_id: str,
    rep_run_id: str,
    runtime_state: Mapping[str, Any] | None,
    queue_parent: str,
) -> bool:
    """Allow a same-generation successor dispatch after materialized recovery completes."""

    norm_event_id = str(event_id or "").strip()
    norm_task_id = str(task.get("id") or "").strip()
    rep_gen = _strict_positive_int(replacement.get("task_generation"))
    if (
        not norm_event_id
        or not norm_task_id
        or rep_gen is None
        or norm_event_id == rep_queue_id
    ):
        return False

    event_reason = str(event.get("reason") or "").strip()
    if event_reason == REASON_REVIEW_READY:
        expected_statuses = (
            normalized_status_set(
                ready_dispatch_settings(dict(config)).get("review_statuses"),
                ["review"],
            )
            if isinstance(config, Mapping)
            else {"review"}
        )
        event_role = "reviewer"
    elif event_reason == REASON_OWNED_FINALIZE:
        expected_statuses = (
            normalized_status_set(
                ready_dispatch_settings(dict(config)).get("finalize_statuses"),
                ["review_approved"],
            )
            if isinstance(config, Mapping)
            else {"review_approved"}
        )
        event_role = "owner"
    elif event_reason == REASON_OWNED_IN_PROGRESS:
        expected_statuses = {"in_progress"}
        event_role = "owner"
    else:
        return False

    if str(task.get("status") or "").strip().lower() not in expected_statuses:
        return False
    if task.get(REVIEW_REQUEUE_INTENT_KEY) is not None and task_review_requeue_record(task) is None:
        return False

    record_intent = record.get("intent")
    if isinstance(record_intent, Mapping):
        intent_reason = str(record_intent.get("reason") or "").strip()
        if intent_reason and intent_reason != event_reason:
            return False

    def _norm_actor(raw_actor: Any) -> str:
        text = str(raw_actor or "").strip()
        if not text:
            return ""
        if isinstance(config, Mapping):
            return normalize_agent_id(canonical_agent_name(dict(config), text))
        return normalize_agent_id(text)

    expected_actor_norm = _norm_actor(task.get(event_role))
    if not expected_actor_norm:
        return False
    event_actor_norm = _norm_actor(
        event.get("target_display_name") or event.get("target_agent")
    )
    if event_actor_norm != expected_actor_norm:
        return False
    if isinstance(record_intent, Mapping):
        intent_actor_raw = (
            record_intent.get("target_display_name")
            or record_intent.get("target_agent")
        )
        if (
            str(intent_actor_raw or "").strip()
            and _norm_actor(intent_actor_raw) != expected_actor_norm
        ):
            return False

    raw_receipt_role = str(canonical_receipt.get("recovery_role") or "").strip()
    raw_rep_role = str(replacement.get("role") or "").strip()
    if raw_receipt_role and raw_rep_role and raw_receipt_role != raw_rep_role:
        return False
    receipt_role = raw_receipt_role or raw_rep_role
    if receipt_role not in {"owner", "reviewer"}:
        return False

    if queue_parent and queue_parent == rep_run_id:
        return False
    if record.get(RECOVERY_RETRY_LINEAGE_KEY) is not None:
        return False
    if not queue_parent and record.get(DISPATCH_RETRY_LINEAGE_KEY) is not None:
        return False
    receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
    workers_map = (
        runtime_state.get("workers")
        if isinstance(runtime_state, Mapping)
        else None
    )
    queue_obj = (
        runtime_state.get("queue")
        if isinstance(runtime_state, Mapping)
        else None
    )
    queue_events_map = (
        queue_obj.get("events") if isinstance(queue_obj, Mapping) else None
    )
    if queue_parent:
        successor_record = (
            record if "intent" in record else {**dict(record), "intent": event}
        )
        if not worker_retry_parent_matches_dispatch_lineage(
            runtime_state,
            queue_record=successor_record,
            task_id=norm_task_id,
            task_generation=rep_gen,
            queue_event_id=norm_event_id,
            parent_run_id=queue_parent,
            expected_reason=event_reason,
            forbidden_run_id=rep_run_id,
            forbidden_queue_event_id=rep_queue_id,
            forbidden_receipt_id=receipt_id,
        ):
            return False

    if isinstance(workers_map, Mapping):
        active_statuses = (
            normalized_status_set(
                ready_dispatch_settings(dict(config)).get("active_worker_statuses"),
                ["running", "waiting_approval", "retry_backoff", "stalled"],
            )
            if isinstance(config, Mapping)
            else {"running", "waiting_approval", "retry_backoff", "stalled"}
        )
        for raw_wid, worker in workers_map.items():
            if not isinstance(worker, Mapping):
                continue
            if str(worker.get("status") or "").strip().lower() not in active_statuses:
                continue
            if (
                str(worker.get("queue_event_id") or "").strip() == rep_queue_id
                or str(worker.get("run_id") or "").strip() == rep_run_id
                or str(raw_wid or "").strip() == rep_run_id
                or (
                    receipt_id
                    and str(worker.get("recovery_receipt_id") or "").strip()
                    == receipt_id
                )
            ):
                return False

    rep_record = (
        queue_events_map.get(rep_queue_id)
        if isinstance(queue_events_map, Mapping)
        else None
    )
    if (
        event_reason == REASON_REVIEW_READY
        and task.get("review_decision_intent") not in (None, {}, [])
    ):
        return _materialized_recovery_allows_review_decision_intent_replay_dispatch(
            config=config,
            canonical_status=canonical_status,
            record=record,
            event=event,
            event_id=norm_event_id,
            task=task,
            canonical_receipt=canonical_receipt,
            replacement=replacement,
            rep_record=rep_record,
            rep_queue_id=rep_queue_id,
            rep_run_id=rep_run_id,
            runtime_state=runtime_state,
            expected_actor_norm=expected_actor_norm,
            norm_actor=_norm_actor,
            expected_statuses=expected_statuses,
            receipt_role=receipt_role,
        )
    role_changed = event_role != receipt_role
    if role_changed:
        if task.get("review_decision_intent") not in (None, {}, []):
            return False
        if (
            event_reason == REASON_OWNED_IN_PROGRESS
            and task_review_requeue_record(task) is not None
        ):
            requeue_record = task_review_requeue_record(task)
            if (
                requeue_record is None
                or str(task.get("waiting_for") or "").strip()
                or task.get("review_decision_intent") not in (None, {}, [])
                or (
                    isinstance(canonical_status, Mapping)
                    and (
                        (wait := inspect_dispatch_wait(
                            dict(config) if isinstance(config, Mapping) else {},
                            canonical_status,
                            task,
                        )).get("human_ops_hold")
                        or wait.get("open_blockers")
                        or wait.get("waiting_for")
                    )
                )
                or not _event_matches_review_requeue_record(
                    record=record,
                    event=event,
                    event_id=norm_event_id,
                    rep_queue_id=rep_queue_id,
                    requeue_record=requeue_record,
                    queue_events_map=queue_events_map,
                )
            ):
                return False
        return _retained_recovery_predecessor_released(
            runtime_state=runtime_state,
            rep_record=rep_record,
            receipt_id=receipt_id,
            receipt_role=receipt_role,
            task_id=norm_task_id,
            rep_gen=rep_gen,
            rep_queue_id=rep_queue_id,
            rep_run_id=rep_run_id,
            allow_failed_or_stale_skip=True,
        )

    if (
        event_reason == REASON_OWNED_IN_PROGRESS
        and task_review_requeue_record(task) is not None
    ):
        return _materialized_recovery_allows_review_requeue_dispatch(
            config=config,
            canonical_status=canonical_status,
            record=record,
            event=event,
            event_id=norm_event_id,
            task=task,
            canonical_receipt=canonical_receipt,
            replacement=replacement,
            rep_record=rep_record,
            rep_queue_id=rep_queue_id,
            rep_run_id=rep_run_id,
            runtime_state=runtime_state,
        )

    if event_reason == REASON_REVIEW_READY:
        return _materialized_recovery_allows_fresh_review_handoff_dispatch(
            config=config,
            canonical_status=canonical_status,
            record=record,
            event=event,
            event_id=norm_event_id,
            task=task,
            canonical_receipt=canonical_receipt,
            replacement=replacement,
            rep_record=rep_record,
            rep_queue_id=rep_queue_id,
            rep_run_id=rep_run_id,
            runtime_state=runtime_state,
            expected_actor_norm=expected_actor_norm,
            norm_actor=_norm_actor,
            expected_statuses=expected_statuses,
        )

    if event_reason == REASON_OWNED_FINALIZE:
        return _materialized_recovery_allows_owned_finalize_dispatch(
            config=config,
            canonical_status=canonical_status,
            task=task,
            canonical_receipt=canonical_receipt,
            replacement=replacement,
            rep_record=rep_record,
            rep_queue_id=rep_queue_id,
            rep_run_id=rep_run_id,
            runtime_state=runtime_state,
            event_id=norm_event_id,
            expected_actor_norm=expected_actor_norm,
            norm_actor=_norm_actor,
        )

    if isinstance(rep_record, Mapping):
        rep_record_status = str(rep_record.get("status") or "").strip().lower()
        if (
            rep_record_status in {"completed", "done"}
            and not str(rep_record.get("lost_lease_receipt_id") or "").strip()
            and event_reason == REASON_OWNED_IN_PROGRESS
            and _materialized_todo_retry_allows_in_progress_continuation(
                config=config,
                task=task,
                canonical_receipt=canonical_receipt,
                replacement=replacement,
                rep_record=rep_record,
                rep_queue_id=rep_queue_id,
                rep_run_id=rep_run_id,
                runtime_state=runtime_state,
                expected_actor_norm=expected_actor_norm,
                norm_actor=_norm_actor,
                event_reason=event_reason,
            )
        ):
            return True
        return False
    previous = canonical_receipt.get("previous")
    prev_status = (
        str(previous.get("status") or "").strip().lower()
        if isinstance(previous, Mapping)
        else ""
    )
    if (
        not role_changed
        and event_reason == REASON_OWNED_IN_PROGRESS
        and prev_status == "todo"
    ):
        if isinstance(workers_map, Mapping):
            for raw_wid, worker in workers_map.items():
                if not isinstance(worker, Mapping):
                    continue
                is_rep_worker = (
                    str(worker.get("run_id") or "").strip() == rep_run_id
                    or str(raw_wid or "").strip() == rep_run_id
                )
                matches_rep = (
                    is_rep_worker
                    or str(worker.get("queue_event_id") or "").strip() == rep_queue_id
                    or (
                        receipt_id
                        and str(worker.get("recovery_receipt_id") or "").strip()
                        == receipt_id
                    )
                )
                if not matches_rep:
                    continue
                w_status = str(worker.get("status") or "").strip().lower()
                if w_status == "failed":
                    return False
                if is_rep_worker:
                    if w_status not in {"completed", "done", "retry_queued"}:
                        return False
                    w_snap = worker.get("request_snapshot")
                    if isinstance(w_snap, Mapping):
                        w_reason = str(w_snap.get("reason") or "").strip()
                        if w_reason and w_reason != REASON_OWNED_READY:
                            return False
        return True
    if event_reason == REASON_OWNED_FINALIZE and prev_status in {"todo", "in_progress"}:
        return _retained_recovery_predecessor_released(
            runtime_state=runtime_state,
            rep_record=None,
            receipt_id=receipt_id,
            receipt_role=receipt_role,
            task_id=norm_task_id,
            rep_gen=rep_gen,
            rep_queue_id=rep_queue_id,
            rep_run_id=rep_run_id,
            allow_failed_or_stale_skip=False,
        )
    return False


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


def _validate_queue_launch_binding(
    *,
    record: Mapping[str, Any] | None,
    event: Mapping[str, Any],
    event_id: str,
    task_id: str,
    expected_task_generation: Any,
    canonical_status: Mapping[str, Any] | None = None,
    task: Mapping[str, Any] | None = None,
    runtime_state: Mapping[str, Any] | None = None,
    parent_run_id: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Validate cross-copy queue/intent/metadata/receipt bindings before worker launch."""

    norm_event_id = str(event_id or "").strip()
    norm_task_id = str(task_id or "").strip()
    expected_gen = _strict_positive_int(expected_task_generation)
    if not norm_event_id or not norm_task_id or expected_gen is None:
        return False, ""
    if not isinstance(event, Mapping):
        return False, ""

    record_map = record if isinstance(record, Mapping) else {}
    retry_parent = str(record_map.get("retry_parent_run_id") or "").strip()
    approval_parent = str(record_map.get("approval_parent_run_id") or "").strip()
    if retry_parent and approval_parent and retry_parent != approval_parent:
        return False, ""
    queue_parent = retry_parent or approval_parent

    validation_record = (
        record_map
        if "intent" in record_map
        else {**dict(record_map), "intent": event}
    )
    intent_ok, validated_receipt = validated_queue_intent_binding(
        validation_record,
        event_id=norm_event_id,
        task_id=norm_task_id,
        task_generation=expected_gen,
    )
    if not intent_ok:
        return False, ""
    if "intent" in record_map:
        event_ok, event_receipt = validated_queue_intent_binding(
            {**dict(record_map), "intent": event},
            event_id=norm_event_id,
            task_id=norm_task_id,
            task_generation=expected_gen,
        )
        if not event_ok or event_receipt != validated_receipt:
            return False, ""

    if isinstance(canonical_status, Mapping) and isinstance(task, Mapping):
        canonical_receipt = _canonical_worker_recovery_receipt(
            dict(canonical_status), dict(task)
        )
        if (
            task.get(WORKER_RECOVERY_TASK_KEY) not in (None, {}, [])
            and canonical_receipt is None
            and (
                validated_receipt
                or not _is_historical_materialized_recovery_pointer(
                    task, expected_gen
                )
            )
        ):
            return False, ""
        if validated_receipt or canonical_receipt is not None:
            if not isinstance(canonical_receipt, Mapping):
                return False, ""
            receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
            receipt_status = str(canonical_receipt.get("status") or "").strip()
            if not receipt_id:
                return False, ""
            if receipt_status in {"held", "resolved"}:
                fence_gen = _strict_positive_int(
                    canonical_receipt.get("fence_generation")
                )
                if (
                    validated_receipt
                    or fence_gen is None
                    or fence_gen > expected_gen
                ):
                    return False, ""
            elif receipt_status in {"reassigned", "materialized"}:
                replacement = canonical_receipt.get("replacement")
                if not isinstance(replacement, Mapping):
                    return False, ""
                rep_gen = _strict_positive_int(replacement.get("task_generation"))
                if rep_gen is None:
                    return False, ""
                pointer = task.get(WORKER_RECOVERY_TASK_KEY)
                if (
                    isinstance(pointer, Mapping)
                    and pointer.get("replacement_generation") is not None
                    and _strict_positive_int(pointer.get("replacement_generation"))
                    != rep_gen
                ):
                    return False, ""
                if rep_gen != expected_gen:
                    if (
                        receipt_status != "materialized"
                        or validated_receipt
                        or not (1 <= rep_gen < expected_gen)
                    ):
                        return False, ""
                else:
                    rep_queue_id = str(
                        replacement.get("queue_event_id") or ""
                    ).strip()
                    if receipt_status == "reassigned":
                        if validated_receipt != receipt_id:
                            return False, ""
                        if rep_queue_id and rep_queue_id != norm_event_id:
                            return False, ""
                    else:
                        rep_run_id = str(
                            replacement.get("worker_run_id") or ""
                        ).strip()
                        if not rep_queue_id or not rep_run_id:
                            return False, ""
                        if (
                            parent_run_id is not None
                            and str(parent_run_id or "").strip() != queue_parent
                        ):
                            return False, ""
                        if validated_receipt or norm_event_id == rep_queue_id:
                            if (
                                validated_receipt != receipt_id
                                or rep_queue_id != norm_event_id
                            ):
                                return False, ""
                            if not queue_parent or not worker_retry_parent_matches_recovery_replacement(
                                runtime_state,
                                receipt_id=receipt_id,
                                task_id=norm_task_id,
                                task_generation=expected_gen,
                                queue_event_id=norm_event_id,
                                replacement_run_id=rep_run_id,
                                parent_run_id=queue_parent,
                            ):
                                return False, ""
                        elif not _materialized_recovery_allows_successor_dispatch(
                            config=config,
                            canonical_status=canonical_status,
                            record=record_map,
                            event=event,
                            event_id=norm_event_id,
                            task=task,
                            canonical_receipt=canonical_receipt,
                            replacement=replacement,
                            rep_queue_id=rep_queue_id,
                            rep_run_id=rep_run_id,
                            runtime_state=runtime_state,
                            queue_parent=queue_parent,
                        ):
                            return False, ""
            else:
                return False, ""
    return True, validated_receipt


def _queue_event_is_recovery_related(
    record: Mapping[str, Any] | None,
    event: Mapping[str, Any],
    *,
    canonical_status: Mapping[str, Any] | None = None,
    task: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a queue row or its task carries worker-recovery state."""

    if isinstance(record, Mapping):
        if str(record.get("recovery_receipt_id") or "").strip():
            return True
        intent = record.get("intent")
        if isinstance(intent, Mapping) and _event_has_recovery_receipt(intent):
            return True
    if _event_has_recovery_receipt(event):
        return True
    if isinstance(task, Mapping):
        pointer = task.get(WORKER_RECOVERY_TASK_KEY)
        if isinstance(pointer, Mapping):
            if str(pointer.get("status") or "").strip() in {"pending", "held", "reassigned"}:
                return True
            if (
                isinstance(record, Mapping)
                and str(record.get("last_wait_reason") or "").strip()
                == "inconsistent_queue_intent_binding"
            ):
                return True
        elif pointer not in (None, {}, []):
            return True
        if (
            isinstance(canonical_status, Mapping)
            and _canonical_worker_recovery_receipt(dict(canonical_status), dict(task))
            is not None
        ):
            return True
    return False


def _is_proven_inconsistent_recovery_queue_event(
    config: dict[str, Any],
    state: Mapping[str, Any],
    event: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    *,
    task_map: Mapping[str, Any] | None = None,
    status: Mapping[str, Any] | None = None,
    active_queue_event_ids: set[str] | None = None,
) -> bool:
    """Return True only when an unlaunched recovery queue row fails launch binding."""

    if not isinstance(event, Mapping):
        return False
    event_id = str(event.get("event_id") or "").strip()
    task_id = str(event.get("task_id") or "").strip()
    if not event_id or not task_id:
        return False

    record_map = record if isinstance(record, Mapping) else {}
    record_status = str(record_map.get("status") or "")
    if record_status in {"completed", "failed"}:
        return False
    if (
        record_status in {"started", "waiting_approval"}
        and record_map.get("lease_owner")
        and record_map.get("run_id")
    ):
        return False
    if active_queue_event_ids is None:
        active_statuses = normalized_status_set(
            ready_dispatch_settings(config).get("active_worker_statuses"), []
        )
        active_queue_event_ids = {
            str(worker.get("queue_event_id") or "").strip()
            for worker in ((state.get("workers") or {}) if isinstance(state, Mapping) else {}).values()
            if isinstance(worker, Mapping)
            and str(worker.get("status") or "") in active_statuses
            and str(worker.get("queue_event_id") or "").strip()
        }
    if event_id in active_queue_event_ids:
        return False

    raw_task = task_map.get(task_id) if isinstance(task_map, Mapping) else None
    task = raw_task if isinstance(raw_task, Mapping) else None
    if not _queue_event_is_recovery_related(
        record_map,
        event,
        canonical_status=status,
        task=task,
    ):
        return False

    parent_run_id = (
        str(
            record_map.get("retry_parent_run_id")
            or record_map.get("approval_parent_run_id")
            or ""
        ).strip()
        or None
    )
    binding_ok, _ = _validate_queue_launch_binding(
        record=record_map,
        event=event,
        event_id=event_id,
        task_id=task_id,
        expected_task_generation=event.get("task_generation"),
        canonical_status=status,
        task=task,
        runtime_state=state,
        parent_run_id=parent_run_id,
        config=config,
    )
    return not binding_ok


def _proven_inconsistent_recovery_queue_rows(
    config: dict[str, Any],
    state: Mapping[str, Any],
    events: list[dict[str, Any]] | None = None,
    *,
    task_map: Mapping[str, Any] | None = None,
    status: Mapping[str, Any] | None = None,
) -> tuple[set[str], set[str]]:
    """Collect (event_ids, task_ids) for unlaunched recovery rows failing launch binding."""

    if not isinstance(state, Mapping):
        return set(), set()
    queued_events = queue_events(dict(state)) if events is None else events
    if not queued_events:
        return set(), set()

    active_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("active_worker_statuses"), []
    )
    active_queue_event_ids = {
        str(worker.get("queue_event_id") or "").strip()
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, Mapping)
        and str(worker.get("status") or "") in active_statuses
        and str(worker.get("queue_event_id") or "").strip()
    }
    queue_records = (state.get("queue") or {}).get("events") or {}
    if not isinstance(queue_records, Mapping):
        queue_records = {}
    lookup_task_map = (
        task_index_from_status(config, dict(status))
        if isinstance(status, Mapping)
        else task_map
    )

    bad_event_ids: set[str] = set()
    bad_task_ids: set[str] = set()
    for event in queued_events:
        if not isinstance(event, Mapping):
            continue
        event_id = str(event.get("event_id") or "").strip()
        if not event_id:
            continue
        record = queue_records.get(event_id, {})
        if _is_proven_inconsistent_recovery_queue_event(
            config,
            state,
            event,
            record if isinstance(record, Mapping) else {},
            task_map=lookup_task_map,
            status=status,
            active_queue_event_ids=active_queue_event_ids,
        ):
            bad_event_ids.add(event_id)
            task_id = str(event.get("task_id") or "").strip()
            if task_id:
                bad_task_ids.add(task_id)
    return bad_event_ids, bad_task_ids


def _runtime_state_without_queue_event_ids(
    state: dict[str, Any],
    excluded_event_ids: set[str],
) -> dict[str, Any]:
    """Return a shallow state view excluding specific queue row ids from endpoint/slot accounting."""

    if not excluded_event_ids or not isinstance(state, Mapping):
        return state
    queue = state.get("queue")
    if not isinstance(queue, Mapping):
        return state
    events = queue.get("events")
    if not isinstance(events, Mapping):
        return state
    filtered_events = {
        qid: rec
        for qid, rec in events.items()
        if str(qid or "").strip() not in excluded_event_ids
    }
    return {
        **state,
        "queue": {
            **queue,
            "events": filtered_events,
        },
    }


def build_request(
    config: dict[str, Any],
    event: dict[str, Any],
    *,
    agent_id_override: str | None = None,
) -> DeliveryRequest:
    logical_agent = agent_config_for(config, event["target_agent"])
    agent = agent_config_for(config, agent_id_override or event["target_agent"])
    raw_metadata = event.get("metadata")
    if raw_metadata is not None and not isinstance(raw_metadata, Mapping):
        raise ValueError("dispatch event metadata must be a mapping")
    metadata = dict(raw_metadata or {})
    # Only durable queue intents reach build_request, and their single writer,
    # ``_queue_delivery_event_locked``, stores the task under ``metadata.task``.
    event_task = metadata.get("task")
    if isinstance(event_task, Mapping):
        # The admission planner already owns resource validation and capacity
        # reservation.  Carry that exact declaration to the spawned worker so
        # a runtime harness can reject an undeclared shared-VM action before it
        # starts Docker services.
        metadata.setdefault(
            "execution_resources",
            task_execution_resources(event_task),
        )
    dispatch_event_key = str(event.get("event_key") or "").strip()
    if dispatch_event_key:
        metadata.setdefault("dispatch_event_key", dispatch_event_key)
    event_task_id = str(event.get("task_id") or "").strip()
    meta_task_id = str(metadata.get("task_id") or "").strip()
    if event_task_id and meta_task_id and meta_task_id != event_task_id:
        raise ValueError("dispatch event metadata.task_id disagrees with event.task_id")
    event_id = str(event.get("event_id") or event.get("queue_event_id") or "").strip()
    for raw_meta_qid in (metadata.get("event_id"), metadata.get("queue_event_id")):
        meta_qid = str(raw_meta_qid or "").strip()
        if event_id and meta_qid and meta_qid != event_id:
            raise ValueError("dispatch event metadata queue_event_id disagrees with event_id")
    if "task_generation" in event:
        event_gen = _strict_positive_int(event.get("task_generation"))
        if metadata.get("task_generation") is not None:
            meta_gen = _strict_positive_int(metadata.get("task_generation"))
            if event_gen is None or meta_gen != event_gen:
                raise ValueError(
                    "dispatch event metadata.task_generation disagrees with event.task_generation"
                )
        metadata.setdefault("task_generation", event.get("task_generation"))
    top_receipt = str(event.get("recovery_receipt_id") or "").strip()
    meta_receipt = str(metadata.get("recovery_receipt_id") or "").strip()
    if top_receipt and meta_receipt and top_receipt != meta_receipt:
        raise ValueError(
            "dispatch event metadata.recovery_receipt_id disagrees with event.recovery_receipt_id"
        )
    recovery_receipt_id = top_receipt or meta_receipt
    if recovery_receipt_id:
        metadata["recovery_receipt_id"] = recovery_receipt_id
    model_preference = resolve_agent_model_preference(config, agent)
    if model_preference and "model_preference" not in metadata:
        metadata["model_preference"] = model_preference
    logical_agent_id = normalize_agent_id(str(logical_agent.get("id") or event.get("target_agent") or ""))
    if logical_agent_id and "logical_agent_id" not in metadata:
        metadata["logical_agent_id"] = logical_agent_id
    if agent_id_override:
        metadata["dispatch_slot_id"] = agent["id"]
        metadata["dispatch_slot"] = agent.get("slot_id") or agent["id"]
        metadata["target_display_name"] = event.get("target_display_name") or display_name_for(config, logical_agent_id)
    context_files = event.get("context_files")
    if context_files is None:
        context_files = worker_execution_context_files(event.get("task_id"))
    message = event["message"]
    if recovery_receipt_id and config.get("paths", {}).get("status_file"):
        # Read advisory history from the canonical receipt, never from an
        # untrusted queue snapshot. The same prompt reaches workers with a
        # tracked brief and workers in an external delivery repository.
        status = load_status(config)
        task = task_index_from_status(config, status).get(str(event.get("task_id") or ""))
        if task is not None:
            continuation = worker_recovery_continuation_text(
                config,
                status,
                task,
                receipt_id=recovery_receipt_id,
                generation=event.get("task_generation"),
                actor=canonical_agent_name(config, str(event.get("target_agent") or "")),
                role="reviewer" if event.get("reason") == REASON_REVIEW_READY else "owner",
            )
            if continuation:
                message += "\n\n" + continuation + "\n"
    return DeliveryRequest(
        agent_id=agent["id"],
        provider=agent.get("provider", agent["id"]),
        delivery_mode=config.get("providers", {}).get(agent.get("provider", agent["id"]), {}).get(
            "delivery_mode", str(agent.get("adapter") or "")
        ),
        message=message,
        task_id=event.get("task_id"),
        reason=event.get("reason"),
        context_files=context_files,
        target_files=event.get("target_files", []),
        metadata=metadata,
    )


def queue_status(state: dict[str, Any], event_id: str) -> dict[str, Any]:
    return queue_event_record(state, event_id)


def request_snapshot(request: DeliveryRequest) -> dict[str, Any]:
    return {
        "agent_id": request.agent_id,
        "provider": request.provider,
        "delivery_mode": request.delivery_mode,
        "message": request.message,
        "task_id": request.task_id,
        "task_generation": request.metadata.get("task_generation"),
        "reason": request.reason,
        "context_files": list(request.context_files),
        "target_files": list(request.target_files),
        "metadata": dict(request.metadata),
    }


def request_from_snapshot(snapshot: dict[str, Any]) -> DeliveryRequest:
    return DeliveryRequest(
        agent_id=snapshot["agent_id"],
        provider=snapshot["provider"],
        delivery_mode=snapshot["delivery_mode"],
        message=snapshot["message"],
        task_id=snapshot.get("task_id"),
        reason=snapshot.get("reason"),
        context_files=list(snapshot.get("context_files", []) or []),
        target_files=list(snapshot.get("target_files", []) or []),
        metadata=dict(snapshot.get("metadata", {}) or {}),
    )
















































# Orchestrator-managed per-task scratch that a worker routinely dirties inside its
# own worktree. Tracked task briefs are deliberately absent: they are task source,
# not regenerable runtime state, and dispatch must never restore or overwrite them.














def _task_brief_context_candidates(task_id: str | None, rel_context_path: str) -> list[str]:
    normalized = rel_context_path.replace("\\", "/").strip()
    candidates = [normalized]
    if normalized.startswith(".orchestrator/task-briefs/") and task_id:
        hyphen_slug = _task_id_slug(task_id)
        underscore_slug = hyphen_slug.replace("-", "_")
        for slug in (underscore_slug, hyphen_slug, normalize_agent_id(task_id)):
            if slug:
                candidates.append(f".orchestrator/task-briefs/{slug}.md")
    ordered: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered


def _tracked_worker_context_path(
    workspace_path: Path,
    candidates: list[str],
) -> str | None:
    """Resolve a branch-owned context file without mutating its bytes."""

    for candidate in candidates:
        proc = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", candidate],
            cwd=workspace_path,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and (workspace_path / candidate).is_file():
            return candidate
    return None


def _generated_worker_task_brief_path(task_id: str | None) -> str:
    return (
        ".orchestrator/worker-runtime/task-context/"
        f"{_task_id_slug(task_id)}.md"
    )


_GENERATED_WORKER_TASK_BRIEF_MARKER = (
    "Generated in the worker workspace because the supervisor root did not "
    "have a task brief file."
)


def _generated_task_brief_bullets(task: Mapping[str, Any], field: str) -> list[str]:
    """Render the canonical task list fields without inventing fallback scope."""

    values = task.get(field)
    if not isinstance(values, list):
        return ["- (none)"]
    normalized = [str(value).strip() for value in values if str(value).strip()]
    if not normalized:
        return ["- (none)"]
    if field == "acceptance":
        return [f"{index}. {value}" for index, value in enumerate(normalized, start=1)]
    return [f"- {value}" for value in normalized]


def _replace_request_context_path(
    request: DeliveryRequest,
    source_path: str,
    destination_path: str,
) -> None:
    if source_path == destination_path:
        return
    request.message = request.message.replace(
        f"- {source_path}",
        f"- {destination_path}",
    )


def _append_request_context_path(
    request: DeliveryRequest,
    after_path: str,
    extra_path: str,
) -> None:
    if not extra_path or f"- {extra_path}" in request.message:
        return
    anchor = f"- {after_path}"
    if anchor in request.message:
        request.message = request.message.replace(
            anchor,
            f"{anchor}\n- {extra_path}",
            1,
        )
    else:
        request.message = request.message.rstrip() + f"\n- {extra_path}\n"


def _canonical_task_for_worker_context(
    config: dict[str, Any],
    task_id: str | None,
    request: DeliveryRequest | None = None,
) -> Mapping[str, Any] | None:
    normalized_id = str(task_id or "").strip()
    if normalized_id:
        task = task_index_from_status(config, load_status(config)).get(normalized_id)
        if isinstance(task, Mapping):
            return task
    if request is not None:
        meta_task = request.metadata.get("task")
        if isinstance(meta_task, Mapping):
            meta_id = str(meta_task.get("id") or "").strip()
            if not normalized_id or not meta_id or meta_id == normalized_id:
                return meta_task
    return None


def _task_canonical_brief_text(task: Mapping[str, Any] | None) -> str:
    if not isinstance(task, Mapping):
        return ""
    raw = task.get("brief")
    return raw.strip() if isinstance(raw, str) else ""


def _render_static_brief_with_canonical_context(
    source_text: str,
    task: Mapping[str, Any],
    *,
    finalization_context: bool = False,
) -> str:
    brief_text = _task_canonical_brief_text(task)
    if not brief_text:
        return source_text
    if finalization_context:
        status_line = (
            "- Status: query the governed `ai-status.sh show` command; "
            "do not transcribe it into this file."
        )
        next_line = (
            "- Next: close out only the already-reviewed delivery; "
            "do not commit this generated brief as an approval record."
        )
    else:
        status_line = f"- Status: {task.get('status') or '-'}"
        next_line = f"- Next: {task.get('next') or '-'}"
    canonical_block = "\n".join(
        [
            "## Canonical Task Context",
            status_line,
            next_line,
            "",
            "## Brief",
            brief_text,
            "",
        ]
    )
    prefix = source_text.rstrip()
    if not prefix:
        return canonical_block
    return f"{prefix}\n\n{canonical_block}"


def _generated_worker_task_brief(
    config: dict[str, Any],
    task_id: str | None,
    *,
    finalization_context: bool = False,
    task_override: Mapping[str, Any] | None = None,
) -> str:
    task = (
        task_override
        if isinstance(task_override, Mapping)
        else task_index_from_status(config, load_status(config)).get(str(task_id or ""))
    )
    if not task:
        return "\n".join(
            [
                f"# Task Brief: {task_id or 'unknown-task'}",
                "",
                _GENERATED_WORKER_TASK_BRIEF_MARKER,
                "",
                "## Coordination Root",
                "- Auto workers inherit `PANTHEON_STATUS_ROOT`, `PANTHEON_COMMAND_ROOT`, and `PANTHEON_COMMAND_RUNTIME_SHA` from the supervisor.",
                "- Run `$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh` for governed status changes; git, tests, and product edits continue in this task worktree while canonical status, activity, archive and lock writes are routed to the validated central root.",
                "",
            ]
        )
    task_lines = [
        f"- Title: {task.get('title') or '-'}",
        f"- Owner: {task.get('owner') or '-'}",
        f"- Reviewer: {task.get('reviewer') or '-'}",
    ]
    if finalization_context:
        task_lines.extend(
            [
                "- Status: query the governed `ai-status.sh show` command; do not transcribe it into this file.",
                "- Next: close out only the already-reviewed delivery; do not commit this generated brief as an approval record.",
            ]
        )
    else:
        task_lines.extend(
            [
                f"- Status: {task.get('status') or '-'}",
                f"- Next: {task.get('next') or '-'}",
            ]
        )
    brief_text = str(task.get("brief") or "").strip()
    acceptance_lines = _generated_task_brief_bullets(task, "acceptance")
    artifact_lines = _generated_task_brief_bullets(task, "artifacts")
    dependency_lines = _generated_task_brief_bullets(task, "depends_on")
    return "\n".join(
        [
            f"# Task Brief: {task.get('id') or task_id}",
            "",
            _GENERATED_WORKER_TASK_BRIEF_MARKER,
            "",
            "## Task",
            *task_lines,
            "",
            "## Brief",
            brief_text or "-",
            "",
            "## Summary",
            str(task.get("summary_zh") or "-"),
            "",
            "## Acceptance",
            *acceptance_lines,
            "",
            "## Scoped Artifacts",
            *artifact_lines,
            "",
            "## Prerequisites",
            *dependency_lines,
            "",
            "## Coordination Root",
            "- Auto workers inherit `PANTHEON_STATUS_ROOT`, `PANTHEON_COMMAND_ROOT`, and `PANTHEON_COMMAND_RUNTIME_SHA` from the supervisor.",
            "- Run `$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh` for governed status changes; git, tests, and product edits continue in this task worktree while canonical status, activity, archive and lock writes are routed to the validated central root.",
            "",
        ]
    )


def materialize_worker_context_files(
    config: dict[str, Any],
    request: DeliveryRequest,
    workspace_path: Path,
) -> list[str]:
    """Bind task-brief context without changing tracked task source.

    A brief already tracked by the task branch is immutable dispatch input. If
    the branch has no brief, the fallback is copied or generated under the
    existing ignored worker-runtime tree and the wake-up prompt is rewritten to
    that effective path.
    """
    if not request.context_files:
        return []
    status_root = config_path(config, "status_file").parents[0].resolve()
    materialized: list[str] = []
    generated: list[str] = []
    effective_context_files: list[str] = []
    is_finalize = request.reason == "owned_finalize_dispatch"
    canonical_task: Mapping[str, Any] | None = None
    canonical_task_loaded = False

    def _load_canonical_task() -> Mapping[str, Any] | None:
        nonlocal canonical_task, canonical_task_loaded
        if not canonical_task_loaded:
            canonical_task = _canonical_task_for_worker_context(
                config, request.task_id, request
            )
            canonical_task_loaded = True
        return canonical_task

    for rel_context_path in request.context_files:
        rel_value = str(rel_context_path or "").strip().replace("\\", "/")
        if not rel_value:
            continue
        if Path(rel_value).is_absolute():
            effective_context_files.append(rel_value)
            continue
        if not rel_value.startswith(".orchestrator/task-briefs/"):
            effective_context_files.append(rel_value)
            continue

        candidates = _task_brief_context_candidates(request.task_id, rel_value)
        tracked_context = _tracked_worker_context_path(workspace_path, candidates)
        if tracked_context is not None:
            effective_context_files.append(tracked_context)
            materialized.append(tracked_context)
            _replace_request_context_path(request, rel_value, tracked_context)
            task = _load_canonical_task()
            if _task_canonical_brief_text(task):
                # Never mutate a git-tracked reviewed brief. Emit an ignored
                # runtime companion so every owner/reviewer/finalize dispatch
                # carries the current canonical `brief` next to `next`.
                generated_context = _generated_worker_task_brief_path(request.task_id)
                destination = workspace_path / generated_context
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(
                    _generated_worker_task_brief(
                        config,
                        request.task_id,
                        finalization_context=is_finalize,
                        task_override=task,
                    ),
                    encoding="utf-8",
                )
                effective_context_files.append(generated_context)
                materialized.append(generated_context)
                generated.append(generated_context)
                _append_request_context_path(
                    request, tracked_context, generated_context
                )
            continue

        generated_context = _generated_worker_task_brief_path(request.task_id)
        destination = workspace_path / generated_context
        destination.parent.mkdir(parents=True, exist_ok=True)
        task = _load_canonical_task()
        if is_finalize:
            # A fresh finalize worktree still needs task context, but the
            # ignored fallback must not transcribe the just-recorded approval.
            # Canonical status remains available through governed `show`.
            destination.write_text(
                _generated_worker_task_brief(
                    config,
                    request.task_id,
                    finalization_context=True,
                    task_override=task,
                ),
                encoding="utf-8",
            )
        else:
            copied = False
            for candidate in candidates:
                source = status_root / candidate
                if not source.exists() or not source.is_file():
                    continue
                if task is not None and _task_canonical_brief_text(task):
                    destination.write_text(
                        _render_static_brief_with_canonical_context(
                            source.read_text(encoding="utf-8"),
                            task,
                            finalization_context=False,
                        ),
                        encoding="utf-8",
                    )
                else:
                    shutil.copy2(source, destination)
                copied = True
                break
            if not copied:
                destination.write_text(
                    _generated_worker_task_brief(
                        config,
                        request.task_id,
                        task_override=task,
                    ),
                    encoding="utf-8",
                )
        effective_context_files.append(generated_context)
        materialized.append(generated_context)
        generated.append(generated_context)
        _replace_request_context_path(request, rel_value, generated_context)

    request.context_files = list(dict.fromkeys(effective_context_files))
    if materialized:
        request.metadata["materialized_context_files"] = list(
            dict.fromkeys(materialized)
        )
    if generated:
        request.metadata["generated_context_files"] = list(dict.fromkeys(generated))
    return list(dict.fromkeys(materialized))


def bind_external_worker_context(
    config: dict[str, Any],
    request: DeliveryRequest,
    repository_id: str,
) -> list[str]:
    """Bind Pantheon-owned instructions without writing them into another repo."""

    if repository_id == "pantheon":
        return []
    status_root = config_path(config, "status_file").parents[0].resolve()
    command_root = THIS_DIR.parent.resolve()
    bound_context: list[str] = []
    missing_context: list[str] = []
    inline_task_briefs: list[tuple[str, str]] = []
    is_finalize = request.reason == "owned_finalize_dispatch"
    canonical_task: Mapping[str, Any] | None = None
    canonical_task_loaded = False

    def _load_canonical_task() -> Mapping[str, Any] | None:
        nonlocal canonical_task, canonical_task_loaded
        if not canonical_task_loaded:
            canonical_task = _canonical_task_for_worker_context(
                config, request.task_id, request
            )
            canonical_task_loaded = True
        return canonical_task

    for raw_path in request.context_files:
        raw_value = str(raw_path or "").strip()
        if not raw_value:
            continue
        candidate = Path(raw_value)
        if candidate.is_absolute():
            resolved = candidate.resolve()
            for root in (status_root, command_root):
                try:
                    resolved.relative_to(root)
                except ValueError:
                    continue
                if resolved.is_file():
                    bound_context.append(str(resolved))
                    break
            if not resolved.is_file():
                missing_context.append(raw_value)
            continue
        found = False
        for root in (status_root, command_root):
            resolved = (root / candidate).resolve()
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            if resolved.is_file():
                bound_context.append(str(resolved))
                found = True
                break
        if found:
            if ".orchestrator/task-briefs/" in raw_value and request.task_id:
                task = _load_canonical_task()
                if _task_canonical_brief_text(task):
                    inline_task_briefs.append(
                        (
                            f"{raw_value} (canonical task context)",
                            _generated_worker_task_brief(
                                config,
                                request.task_id,
                                finalization_context=is_finalize,
                                task_override=task,
                            ),
                        )
                    )
            continue
        missing_context.append(raw_value)
        if ".orchestrator/task-briefs/" in raw_value and request.task_id:
            task = _load_canonical_task()
            inline_task_briefs.append(
                (
                    raw_value,
                    _generated_worker_task_brief(
                        config,
                        request.task_id,
                        finalization_context=is_finalize,
                        task_override=task,
                    ),
                )
            )

    # Keep the delivery checkout pristine.  A generated Pantheon task brief in
    # an execute-plans worktree is neither product source nor valid evidence.
    request.context_files = list(dict.fromkeys(bound_context))
    delivery_targets = [
        str(repository_relative_artifact_path(config, artifact, repository_id))
        for artifact in request.target_files
        if artifact_repository_id(config, artifact, repository_id) == repository_id
    ]
    request.metadata["workspace_target_files"] = delivery_targets
    if missing_context:
        # The wake-up template already contains the relative context list. Do
        # not leave paths that cannot be read in that list: models otherwise
        # retry the missing read at the end of a productive run and turn it
        # into a false worker failure. Task briefs remain available as inline
        # generated context without adding untracked files to the delivery
        # repository; other unavailable context is explicitly marked so the
        # worker can use governed task state instead.
        for missing in missing_context:
            replacement = f"- (unavailable context; use governed task state): {missing}"
            request.message = request.message.replace(f"- {missing}", replacement)
    if inline_task_briefs:
        request.metadata["inline_context_files"] = [path for path, _ in inline_task_briefs]
        request.message += "\n\nGenerated task-scoped context (inline; not a repository artifact):\n"
        for path, brief in inline_task_briefs:
            request.message += f"\n### {path}\n{brief.rstrip()}\n"
    context_lines = "\n".join(f"- {path}" for path in request.context_files) or "- (none; use governed task show)"
    target_lines = "\n".join(f"- {path}" for path in delivery_targets) or "- (none)"
    request.message += (
        "\n\nCross-repository delivery authority (this section overrides any relative "
        "Pantheon path above):\n"
        f"- Delivery repository id: {repository_id}\n"
        "- The current working directory is the supervisor-leased delivery worktree. "
        "Do not create another checkout or edit supervisor configuration.\n"
        "- The task branch is already provisioned. Do not run Pantheon's relative "
        "task_start.sh here; if the branch binding is wrong, report a blocker.\n"
        "- Run governed lifecycle commands only through "
        "`$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh`; relative Pantheon scripts "
        "are not part of this repository.\n"
        "- Read-only context files:\n"
        f"{context_lines}\n"
        "- Repository-relative delivery targets:\n"
        f"{target_lines}\n"
    )
    return []




def worker_tree_guard_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("worker_tree_guard")
    settings = raw if isinstance(raw, dict) else {}
    blocking_globs = settings.get("blocking_globs")
    auto_restore_globs = settings.get("auto_restore_globs")
    return {
        "enabled": bool(settings.get("enabled", False)),
        "mode": str(settings.get("mode") or "warn").strip().lower(),
        "blocking_globs": list(blocking_globs)
        if isinstance(blocking_globs, list)
        else [
            ".orchestrator/supervisor.py",
            "supervisor.py",
            ".orchestrator/skills/**",
            "branch-strategy.md",
            "docs/conventions/GIT_WORKFLOW.md",
            "config*.json",
            ".orchestrator/config*.json",
            "docs/**",
        ],
        "auto_restore_globs": list(auto_restore_globs)
        if isinstance(auto_restore_globs, list)
        else [
            "ai-activity-log.jsonl",
            "ai-status.json",
            "current-work.md",
            "dashboard-bundle.json",
            "docs-site/**",
        ],
        "auto_restore_enabled": bool(settings.get("auto_restore_enabled", False)),
    }






def worker_commit_progress_snapshot(worker: dict[str, Any]) -> dict[str, Any]:
    sha = isolated_workspace_commit_sha(
        worker.get("workspace_mode"),
        worker.get("workspace_path"),
    )
    return {"commit_sha": sha} if sha else {}


def update_worker_commit_progress(
    worker: dict[str, Any],
    now: datetime,
) -> tuple[bool, bool]:
    """Observe an isolated worker's HEAD and record newly committed work.

    Returns ``(state_changed, progress_advanced)``. Merely learning a baseline
    snapshot changes state but does not manufacture progress for workers that
    predate this field.
    """
    current = worker_commit_progress_snapshot(worker)
    if not current:
        return False, False
    previous_raw = worker.get("work_progress_snapshot")
    previous = previous_raw if isinstance(previous_raw, dict) else {}
    if current == previous:
        return False, False
    baseline_missing = not previous
    advanced = (
        not baseline_missing
        and rewrite_worker_lifecycle.has_work_progress(previous, current)
    )
    worker["work_progress_snapshot"] = current
    if advanced:
        observed_at = _isoformat_utc(now)
        worker["last_commit_progress_at"] = observed_at
        worker["last_work_progress_at"] = observed_at
        worker["commit_progress_count"] = int(worker.get("commit_progress_count", 0)) + 1
    return True, advanced


def _path_matches_any_glob(path: str, patterns: list[Any]) -> bool:
    normalized = path.replace("\\", "/")
    basename = Path(normalized).name
    for raw_pattern in patterns:
        pattern = str(raw_pattern or "").strip().replace("\\", "/")
        if not pattern:
            continue
        if fnmatch.fnmatchcase(normalized, pattern):
            return True
        if "/" not in pattern and fnmatch.fnmatchcase(basename, pattern):
            return True
    return False


def check_worker_tree_clean(
    config: dict[str, Any],
    *,
    run_id: str | None,
    task_id: str | None,
    target_agent: str | None,
    queue_event_id: str | None,
    cwd: Path | None = None,
) -> tuple[bool, str | None]:
    settings = worker_tree_guard_settings(config)
    if not settings.get("enabled"):
        return True, None
    mode = str(settings.get("mode") or "warn").lower()
    if mode in {"off", "disabled", "false"}:
        return True, None

    dirty_entries = _git_dirty_entries(cwd)
    if not dirty_entries:
        return True, None

    blocking_globs = settings.get("blocking_globs") or []
    blocking_entries = [
        entry
        for entry in dirty_entries
        if _path_matches_any_glob(entry["path"], blocking_globs)
    ]
    if not blocking_entries:
        return True, None


    display_entries = [f"{entry['status']} {entry['path']}" for entry in blocking_entries[:20]]
    remaining = max(0, len(blocking_entries) - len(display_entries))
    suffix = f" (+{remaining} more)" if remaining else ""
    message = (
        "Worker tree guard found dirty high-fragility files before dispatch; "
        "anchor or close out the existing task-owned diff before yielding: "
        + "; ".join(display_entries)
        + suffix
    )
    activity_type = "dispatch_blocked_dirty_tree" if mode == "block" else "dispatch_dirty_tree_warning"
    write_activity_log(
        config,
        {
            "type": activity_type,
            "task_id": task_id,
            "target_agent": target_agent,
            "message": message,
            "queue_event_id": queue_event_id,
            "worker_run_id": run_id,
            "blocking_paths": [entry["path"] for entry in blocking_entries],
            "mode": mode,
            "workspace_path": str(cwd) if cwd else None,
        },
    )
    return mode != "block", message


class StaleDispatchBeforeLaunch(RuntimeError):
    """The canonical task assignment changed before adapter process spawn."""


INCONSISTENT_LAUNCH_BINDING_ERROR = (
    "Inconsistent queue/metadata/receipt binding before worker launch."
)


def promotion_launch_guard(operation):
    @wraps(operation)
    def guarded(config, state, *args, **kwargs):
        # The final fresh admission read and adapter process creation share the
        # promotion lock. Detached runtime-phase snapshots cannot bypass it.
        with runtime_state_lock(config):
            current = (
                load_runtime_state(config)
                if config.get("paths", {}).get("state_file")
                else state
            )
            runtime = (
                status_command_runtime_record_from_env(status_command_runtime_env(config))
                if current.get("promotion")
                else {}
            )
            request = args[0] if args else kwargs.get("request")
            if getattr(promotion_state, "promotion_launch_allowed", None) and not promotion_state.promotion_launch_allowed(
                current, runtime, request.task_id if request is not None else None
            ):
                return False, "runtime_promotion_fenced", None
            result = operation(config, state, *args, **kwargs)
        # The recovery projection child acquires runtime admission itself.
        # When inside a reserved phase with deferred materializations, the
        # phase flush owns canonical commit and projection after CAS succeeds.
        if (
            isinstance(result, tuple)
            and len(result) > 0
            and result[0]
            and request is not None
            and getattr(request, "metadata", {}).get("recovery_receipt_id")
            and config.get("paths", {}).get("status_file")
            and (
                _RUNTIME_PHASE_RESERVATION.get() is None
                or _DEFERRED_WORKER_RECOVERY_MATERIALIZATIONS.get() is None
            )
        ):
            deferred_recovery = _DELIVERY_BATCH_RECOVERY_PROJECTION_PENDING.get()
            if deferred_recovery is not None:
                deferred_recovery.append(True)
            else:
                sync_status_pipeline(config)
        return result
    return guarded


@promotion_launch_guard
def start_worker_for_request(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    *,
    dispatch_event: Mapping[str, Any],
    queue_event_id: str | None,
    attempt_count: int,
    event_id_for_log: str | None,
    parent_run_id: str | None = None,
    delivery_mode_override: str | None = None,
    activity_type: str = "worker_started",
    activity_message: str | None = None,
    latest_task_map: Mapping[str, dict[str, Any]] | None = None,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    raw_req_meta = getattr(request, "metadata", None)
    if raw_req_meta is not None and not isinstance(raw_req_meta, Mapping):
        return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None
    req_meta = raw_req_meta if isinstance(raw_req_meta, Mapping) else {}
    req_task_id = str(getattr(request, "task_id", "") or "").strip()
    event_task_id = str(dispatch_event.get("task_id") or "").strip()
    meta_task_id = str(req_meta.get("task_id") or "").strip()
    task_ids = {v for v in (req_task_id, event_task_id, meta_task_id) if v}
    if len(task_ids) > 1:
        return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None
    expected_task_id = next(iter(task_ids), "")

    raw_event_gen = dispatch_event.get("task_generation")
    raw_meta_gen = req_meta.get("task_generation")
    parsed_gens: set[int] = set()
    for raw_g in (raw_event_gen, raw_meta_gen):
        if raw_g is not None:
            parsed_g = _strict_positive_int(raw_g)
            if parsed_g is None:
                return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None
            parsed_gens.add(parsed_g)
    if len(parsed_gens) > 1:
        return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None
    expected_gen = next(iter(parsed_gens), None)

    norm_qid = str(queue_event_id or "").strip()
    for raw_qid in (
        dispatch_event.get("event_id"),
        dispatch_event.get("queue_event_id"),
        req_meta.get("event_id"),
        req_meta.get("queue_event_id"),
    ):
        qid = str(raw_qid or "").strip()
        if norm_qid and qid and qid != norm_qid:
            return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None

    req_receipt = str(req_meta.get("recovery_receipt_id") or "").strip()
    event_receipt = str(dispatch_event.get("recovery_receipt_id") or "").strip()
    if req_receipt and event_receipt and req_receipt != event_receipt:
        return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None

    enforce_queue_binding = False
    q_record: Any = None
    q_intent: Mapping[str, Any] | None = None
    if norm_qid:
        queue_events_map = (
            (state.get("queue") or {}).get("events")
            if isinstance(state.get("queue"), Mapping)
            else None
        )
        q_record = (
            queue_events_map.get(norm_qid)
            if isinstance(queue_events_map, Mapping)
            else None
        )
        q_intent = (
            q_record.get("intent")
            if isinstance(q_record, Mapping) and isinstance(q_record.get("intent"), Mapping)
            else None
        )
        enforce_queue_binding = (
            is_execution_dispatch_reason(str(dispatch_event.get("reason") or ""))
            or event_task_id != ""
            or raw_event_gen is not None
            or (
                q_intent is not None
                and (
                    str(q_intent.get("task_id") or "").strip() != ""
                    or q_intent.get("task_generation") is not None
                )
            )
        )
        if enforce_queue_binding:
            if not expected_task_id or expected_gen is None:
                return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None
            binding_ok, validated_receipt = _validate_queue_launch_binding(
                record=q_record if isinstance(q_record, Mapping) else {},
                event=dispatch_event,
                event_id=norm_qid,
                task_id=expected_task_id,
                expected_task_generation=expected_gen,
                runtime_state=state,
                parent_run_id=parent_run_id,
                config=config,
            )
            if not binding_ok:
                return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None
            if (validated_receipt and req_receipt != validated_receipt) or (
                req_receipt and q_intent is not None and not validated_receipt
            ):
                return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None

    agent = agent_config_for(config, request.agent_id)
    adapter_name = delivery_mode_override or str(agent.get("adapter") or "")
    # Admission already consumed the only dispatch health authority.  Adapters
    # receive no cached capability report, so inspection telemetry cannot reopen
    # the retired hysteresis/pause control plane during launch.
    adapter = build_adapter(adapter_name, config=config, provider_capabilities={})
    initial_work_progress_snapshot = worker_commit_progress_snapshot(
        {
            "workspace_mode": request.metadata.get("workspace_mode"),
            "workspace_path": request.metadata.get("workspace_path"),
        }
    )
    issued_command_env = status_command_runtime_env(config)
    issued_command_runtime = status_command_runtime_record_from_env(issued_command_env)
    request.metadata["status_command_runtime"] = issued_command_runtime
    request.metadata["task_state_identity"] = json.loads(
        issued_command_env.get("PANTHEON_CANONICAL_TASK_STATE_IDENTITY_JSON", "{}")
    )
    _persist_runtime_phase_launch_intent(
        config,
        state,
        request=request,
        queue_event_id=queue_event_id,
        attempt_count=attempt_count,
        event_id_for_log=event_id_for_log,
        parent_run_id=parent_run_id,
        adapter_name=str(adapter_name),
        activity_type=activity_type,
        activity_message=activity_message,
    )
    delivery_invoked = False
    binding_rejected = False
    try:
        # Keep the canonical assignment read lock through process creation.
        # Human/Ops reassignment takes the exclusive side of this lock, so a
        # committed owner, reviewer, or generation change can never race past
        # this final read and still launch the stale queue snapshot.
        with canonical_task_state_lock_file(
            config_path(config, "status_file"),
            shared=True,
            nonblocking=False,
        ):
            latest_status = load_status(config)
            latest_task_map = task_index_from_status(config, latest_status)
            stale_message = stale_dispatch_skip_message(
                config,
                dict(dispatch_event),
                latest_task_map,
            )
            if stale_message:
                raise StaleDispatchBeforeLaunch(stale_message)
            if enforce_queue_binding:
                final_binding_ok, final_validated_receipt = _validate_queue_launch_binding(
                    record=q_record if isinstance(q_record, Mapping) else {},
                    event=dispatch_event,
                    event_id=norm_qid,
                    task_id=expected_task_id,
                    expected_task_generation=expected_gen,
                    canonical_status=latest_status,
                    task=latest_task_map.get(expected_task_id),
                    runtime_state=state,
                    parent_run_id=parent_run_id,
                    config=config,
                )
                if (
                    not final_binding_ok
                    or (
                        final_validated_receipt
                        and req_receipt != final_validated_receipt
                    )
                    or (
                        req_receipt
                        and not final_validated_receipt
                        and q_intent is not None
                    )
                ):
                    binding_rejected = True
            if not binding_rejected:
                delivery_invoked = True
                result = adapter.deliver(request)
    except BaseException:
        if not delivery_invoked:
            # No adapter process can exist yet. Remove the crash-recovery
            # marker so a deliberate stale cancellation is not mistaken for
            # an ambiguous in-flight launch on the next supervisor cycle.
            _discard_unlaunched_runtime_phase_intent(config, state)
        raise
    if binding_rejected:
        _discard_unlaunched_runtime_phase_intent(config, state)
        return False, INCONSISTENT_LAUNCH_BINDING_ERROR, None
    if not result.ok:
        if (result.metadata.get("auth_probe") or {}).get("status") == "auth_retry_after":
            return False, result.error, result.as_dict()
        failure_run_id = (
            f"{event_id_for_log or queue_event_id}-attempt-{max(1, int(attempt_count))}"
        )
        failure_worker = {
            "provider": request.provider,
            "agent_id": request.agent_id,
            "task_id": request.task_id,
            "queue_event_id": event_id_for_log,
            "run_id": failure_run_id,
            "log_path": result.log_path,
        }
        failure_summary = summarize_failure_reason(result.error or result.notes or "Worker delivery failed.", request.provider)
        raw_ref = write_failure_evidence(
            config,
            worker=failure_worker,
            reason=result.error or result.notes or "Worker delivery failed.",
            failure_kind=failure_summary.get("kind"),
        )
        write_activity_log(
            config,
            {
                "type": "worker_failed",
                "task_id": request.task_id,
                "target_agent": display_name_for(config, agent["id"]),
                "delivery_mode": result.mode,
                "message": failure_summary.get("summary") or "Worker delivery failed.",
                "queue_event_id": event_id_for_log,
                "parent_run_id": parent_run_id,
                "raw_ref": raw_ref,
            },
        )
        return False, failure_summary.get("summary") or result.error or result.notes or "Worker delivery failed.", None

    worker_run_id = result.run_id or new_runtime_id(request.provider)
    logical_agent_id = str(request.metadata.get("logical_agent_id") or agent["id"])
    dispatch_slot_id = str(request.metadata.get("dispatch_slot_id") or "")
    result_pid = result.pid if isinstance(result.pid, int) and not isinstance(result.pid, bool) else None
    result_pid_start_ticks = worker_pid_start_ticks(result_pid)
    result_process_generation = (
        worker_process_generation_id(
            task_id=str(request.task_id or ""),
            worker_run_id=str(worker_run_id),
            queue_event_id=str(queue_event_id or ""),
            pid=result_pid,
            pid_start_ticks=result_pid_start_ticks,
        )
        if request.task_id
        and queue_event_id
        and result_pid is not None
        and result_pid_start_ticks is not None
        else None
    )
    now_dt = datetime.now(timezone.utc)
    now = _isoformat_utc(now_dt)
    result_metadata = result.metadata if isinstance(result.metadata, dict) else {}
    recovery_receipt_id = str(
        request.metadata.get("recovery_receipt_id") or ""
    ).strip()
    worker_record = {
        "run_id": worker_run_id,
        "provider": request.provider,
        "agent_id": agent["id"],
        "logical_agent_id": logical_agent_id,
        "dispatch_slot_id": dispatch_slot_id or None,
        "dispatch_slot": request.metadata.get("dispatch_slot"),
        "account": provider_account_id(config, request.provider),
        "task_id": request.task_id,
        "task_generation": request.metadata.get("task_generation"),
        "session_id": result.session_id,
        "mode": result.mode,
        "status": "running",
        "last_event_at": now,
        "last_heartbeat_at": None,
        "lease_acquired_at": now,
        "lease_expires_at": worker_lease_expiry(config, now_dt),
        "deferred_action": None,
        "resume_token": result.resume_token or result.session_id,
        "pr_url": normalize_pr_url(config, result.pr_url),
        "session_url": result.session_url,
        "attempt_count": attempt_count,
        "queue_event_id": queue_event_id,
        "command": result.command,
        "log_path": result.log_path,
        "payload_path": result.payload_path,
        "workspace_mode": request.metadata.get("workspace_mode"),
        "workspace_path": request.metadata.get("workspace_path"),
        "workspace_branch": request.metadata.get("workspace_branch"),
        "workspace_repository_id": request.metadata.get("workspace_repository_id"),
        "workspace_source_root": request.metadata.get("workspace_source_root"),
        "workspace_base_ref": request.metadata.get("workspace_base_ref"),
        "work_progress_snapshot": initial_work_progress_snapshot,
        "last_commit_progress_at": None,
        "last_work_progress_at": None,
        "provider_stream_last_event_key": None,
        "provider_progress_event_type": None,
        "provider_terminal_status": None,
        "provider_error": None,
        "provider_usage": None,
        "commit_progress_count": 0,
        "status_root": request.metadata.get("status_root"),
        "task_state_identity": json.loads(
            issued_command_env.get("PANTHEON_CANONICAL_TASK_STATE_IDENTITY_JSON", "{}")
        ),
        "status_command_runtime": issued_command_runtime,
        "pid": result_pid,
        "pid_start_ticks": result_pid_start_ticks,
        "process_generation": result_process_generation,
        "heartbeat_path": result_metadata.get("heartbeat_path"),
        "runner_status_path": result_metadata.get("runner_status_path"),
        "native_log_path": result_metadata.get("native_log_path"),
        "notes": result.notes,
        "metadata": result_metadata,
        "request_snapshot": request_snapshot(request),
        "recovery_receipt_id": recovery_receipt_id or None,
        "parent_run_id": parent_run_id,
        # A retry is represented by a new worker record.  Carry the attempt
        # number into that child instead of resetting its retry budget to zero;
        # otherwise a process that repeatedly disappears can retry forever.
        "retry_count": max(0, int(attempt_count) - 1),
        "next_retry_at": None,
        "last_error": None,
    }
    state.setdefault("workers", {})[worker_run_id] = worker_record
    if queue_event_id:
        q_record = queue_status(state, queue_event_id)
        w_status = str(worker_record.get("status") or "running")
        desired_status = "waiting_approval" if w_status == "waiting_approval" else "started"
        q_record["status"] = desired_status
        q_record["run_id"] = worker_run_id
        q_record["lease_owner"] = worker_run_id
        q_record["lease_acquired_at"] = worker_record.get("lease_acquired_at") or utc_now()
        q_record["lease_expires_at"] = worker_record.get("lease_expires_at") or queue_lease_expiry(config)
        q_record["processed_at"] = q_record.get("processed_at") or utc_now()
        q_record.pop("requeue_reason", None)
        q_record.pop("requeued_at", None)
        if recovery_receipt_id:
            q_record["recovery_receipt_id"] = recovery_receipt_id
            record_recovery_retry_lineage_start(state, q_record, worker_record)
        elif parent_run_id or DISPATCH_RETRY_LINEAGE_KEY in q_record:
            record_dispatch_retry_lineage_start(state, q_record, worker_record)
    if recovery_receipt_id:
        runtime_receipt = state.setdefault(
            WORKER_RECOVERY_RECEIPTS_KEY, {}
        ).get(recovery_receipt_id)
        if isinstance(runtime_receipt, dict):
            runtime_receipt["runtime_status"] = "materialized"
            replacement = runtime_receipt.get("replacement")
            if isinstance(replacement, dict):
                replacement["queue_event_id"] = queue_event_id
                replacement["worker_run_id"] = worker_run_id
    record_worker_runtime_measurement(
        config,
        state,
        "worker_started",
        {
            "workers_started": 1,
            "queue_leases_started": 1 if queue_event_id else 0,
        },
        details={
            "worker_run_id": worker_run_id,
            "queue_event_id": queue_event_id,
            "pid": result_pid,
            "pid_start_ticks": result_pid_start_ticks,
            "process_generation": result_process_generation,
            "task_id": request.task_id,
            "agent_id": agent["id"],
            "provider": request.provider,
            "lease_expires_at": state["workers"][worker_run_id].get("lease_expires_at"),
        },
        emit_activity=False,
    )
    # Direct callers retain the immediate whole-state save. Reserved slow
    # phases instead publish an exact-token launch receipt into their durable
    # reservation. A restart can adopt that receipt (or the runner marker tied
    # to the pre-launch intent) without bypassing the phase's whole-state CAS.
    if _RUNTIME_PHASE_RESERVATION.get() is None:
        save_runtime_state(config, state)
    else:
        _persist_runtime_phase_launch_receipt(config, state, worker_record)
    expected_gen = _strict_positive_int(request.metadata.get("task_generation"))
    if (
        recovery_receipt_id
        and expected_gen is not None
        and queue_event_id
        and config.get("paths", {}).get("status_file")
    ):
        mat_item = _WorkerRecoveryMaterialization(
            receipt_id=recovery_receipt_id,
            task_id=str(request.task_id or ""),
            expected_generation=expected_gen,
            queue_event_id=str(queue_event_id),
            worker_run_id=str(worker_run_id),
            require_started_binding=True,
        )
        deferred_mats = _DEFERRED_WORKER_RECOVERY_MATERIALIZATIONS.get()
        if (
            _RUNTIME_PHASE_RESERVATION.get() is not None
            and deferred_mats is not None
        ):
            deferred_mats.append(mat_item)
        else:
            _commit_worker_recovery_materializations(
                config,
                [mat_item],
                sync_projection=False,
                runtime_state_snapshot=state,
            )
    write_activity_log(
        config,
        {
            "type": activity_type,
            "task_id": request.task_id,
            "target_agent": display_name_for(config, agent["id"]),
            "provider": request.provider,
            "delivery_mode": result.mode,
            "message": activity_message or f"Worker started via {result.adapter}: {request.reason}",
            "queue_event_id": event_id_for_log,
            "worker_run_id": worker_run_id,
            "pid": result_pid,
            "pid_start_ticks": result_pid_start_ticks,
            "process_generation": result_process_generation,
            "parent_run_id": parent_run_id,
            "command": result.command,
            "log_path": result.log_path,
            "payload_path": result.payload_path,
            "workspace_mode": request.metadata.get("workspace_mode"),
            "workspace_path": request.metadata.get("workspace_path"),
            "workspace_branch": request.metadata.get("workspace_branch"),
            "workspace_repository_id": request.metadata.get("workspace_repository_id"),
            "workspace_source_root": request.metadata.get("workspace_source_root"),
            "workspace_base_ref": request.metadata.get("workspace_base_ref"),
            "status_root": request.metadata.get("status_root"),
        },
    )
    return True, worker_run_id, result.as_dict()


def inspect_command_runtime_health(config: dict[str, Any]) -> dict[str, Any]:
    """Return the existing command-runtime admission result for this cycle."""

    checked_at = utc_now()
    try:
        issued_env = status_command_runtime_env(config)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return {
            "healthy": False,
            "checked_at": checked_at,
            "reason": "command_runtime_integrity_failed",
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "healthy": True,
        "checked_at": checked_at,
        "reason": "healthy",
        "error": None,
        "runtime": status_command_runtime_record_from_env(issued_env),
    }


def record_command_runtime_health(
    state: dict[str, Any],
    health: Mapping[str, Any],
) -> bool:
    """Publish command-runtime health in the existing Supervisor state."""

    normalized = deepcopy(dict(health))
    supervisor_state = state.setdefault("supervisor", {})
    if supervisor_state.get("command_runtime_health") == normalized:
        return False
    supervisor_state["command_runtime_health"] = normalized
    return True


def command_runtime_dispatch_block_reason(state: Mapping[str, Any]) -> str | None:
    """Return a global dispatch hold only for an explicit failed health probe."""

    supervisor_state = state.get("supervisor")
    if not isinstance(supervisor_state, Mapping):
        return None
    health = supervisor_state.get("command_runtime_health")
    if not isinstance(health, Mapping) or health.get("healthy") is not False:
        return None
    detail = str(health.get("error") or health.get("reason") or "unknown error").strip()
    return f"Command runtime integrity is unhealthy: {detail}"


def _set_pending_wait_reason(record: dict[str, Any], reason: str) -> None:
    record["status"] = "pending"
    record["last_wait_reason"] = reason
    if reason != "health_refresh_required":
        record["last_blocking_reason"] = reason
        record["last_blocking_reason_at"] = utc_now()


def _active_worker_for_queue_reattach(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    event_id: str,
    event: Mapping[str, Any],
    record: Mapping[str, Any],
    event_workers: list[tuple[str, Mapping[str, Any]]],
    active_event_workers: list[tuple[str, Mapping[str, Any]]],
    task_map: Mapping[str, Mapping[str, Any]],
    status: Mapping[str, Any],
) -> tuple[str, Mapping[str, Any]] | None:
    """Validate whether an incomplete queue record may adopt a live worker."""

    if len(active_event_workers) != 1:
        return None
    raw_run_id, active_worker = active_event_workers[0]
    active_run_id = str(active_worker.get("run_id") or "").strip()
    if not active_run_id or active_run_id != str(raw_run_id or "").strip():
        return None

    record_status = str(record.get("status") or "").strip()
    if record_status == "queued":
        if len(event_workers) != 1 or not _queue_record_allows_initial_queued_crash_adoption(
            record
        ):
            return None
    elif record_status in {"started", "waiting_approval"}:
        if (
            str(record.get("requeue_reason") or "").strip()
            or str(record.get("requeued_at") or "").strip()
        ):
            return None
        record_run_id = str(record.get("run_id") or "").strip()
        record_lease_owner = str(record.get("lease_owner") or "").strip()
        if record_run_id and record_run_id != active_run_id:
            return None
        if record_lease_owner and record_lease_owner != active_run_id:
            return None
    else:
        return None

    event_task_id = str(event.get("task_id") or "").strip()
    if not event_task_id or str(active_worker.get("task_id") or "").strip() != event_task_id:
        return None
    event_gen = _strict_positive_int(event.get("task_generation"))
    if event_gen is None or _strict_positive_int(active_worker.get("task_generation")) != event_gen:
        return None

    now = datetime.now(timezone.utc)
    if "lease_expires_at" in active_worker and active_worker.get("lease_expires_at") is not None:
        w_exp = _parse_iso_utc(str(active_worker.get("lease_expires_at") or ""))
        if (
            w_exp is None
            or now > w_exp
            or worker_lease_is_expired(config, dict(active_worker), now)
        ):
            return None
    elif worker_lease_is_expired(config, dict(active_worker), now):
        return None

    validation_record = (
        record if "intent" in record else {**dict(record), "intent": event}
    )
    intent_ok, intent_receipt_id = validated_queue_intent_binding(
        validation_record,
        event_id=event_id,
        task_id=event_task_id,
        task_generation=event_gen,
    )
    if not intent_ok:
        return None
    if "intent" in record:
        event_ok, event_receipt_id = validated_queue_intent_binding(
            {**dict(record), "intent": event},
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_gen,
        )
        if not event_ok or event_receipt_id != intent_receipt_id:
            return None
    nested_ok, nested_receipt_id = validated_worker_nested_bindings(
        active_worker,
        event_id=event_id,
        task_id=event_task_id,
        task_generation=event_gen,
    )
    if not nested_ok:
        return None
    worker_receipt_id = str(active_worker.get("recovery_receipt_id") or "").strip() or nested_receipt_id
    if intent_receipt_id != worker_receipt_id:
        return None

    task = task_map.get(event_task_id)
    if not isinstance(task, Mapping):
        return None
    try:
        current_gen = task_generation(dict(task))
    except (TypeError, ValueError, RuntimeError):
        return None
    if current_gen != event_gen:
        return None
    if task.get("review_decision_intent") not in (None, {}, []):
        target_agent = str(
            event.get("target_display_name") or event.get("target_agent") or ""
        ).strip()
        if not review_decision_intent_replay_eligible(config, task, target_agent):
            return None

    canonical_receipt = _canonical_worker_recovery_receipt(dict(status), dict(task))
    if (
        task.get(WORKER_RECOVERY_TASK_KEY) not in (None, {}, [])
        and canonical_receipt is None
        and (
            intent_receipt_id
            or not _is_historical_materialized_recovery_pointer(task, event_gen)
        )
    ):
        return None
    if intent_receipt_id or canonical_receipt is not None:
        if not isinstance(canonical_receipt, Mapping):
            return None
        receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
        receipt_status = str(canonical_receipt.get("status") or "").strip()
        if not receipt_id:
            return None
        if receipt_status in {"held", "resolved"}:
            fence_gen = _strict_positive_int(canonical_receipt.get("fence_generation"))
            if intent_receipt_id or fence_gen is None or fence_gen > event_gen:
                return None
        elif receipt_status == "reassigned":
            replacement = canonical_receipt.get("replacement")
            if not isinstance(replacement, Mapping):
                return None
            rep_gen = _strict_positive_int(replacement.get("task_generation"))
            if (
                rep_gen != event_gen
                or not _worker_recovery_pointer_matches_replacement_generation(task, rep_gen)
                or intent_receipt_id != receipt_id
            ):
                return None
            rep_queue_id = str(replacement.get("queue_event_id") or "").strip()
            rep_run_id = str(replacement.get("worker_run_id") or "").strip()
            if rep_queue_id and rep_queue_id != event_id:
                return None
            if rep_run_id and rep_run_id != active_run_id:
                return None
        elif receipt_status == "materialized":
            replacement = canonical_receipt.get("replacement")
            if not isinstance(replacement, Mapping):
                return None
            rep_gen = _strict_positive_int(replacement.get("task_generation"))
            if (
                rep_gen is None
                or not _worker_recovery_pointer_matches_replacement_generation(task, rep_gen)
            ):
                return None
            if rep_gen != event_gen:
                if intent_receipt_id or not (1 <= rep_gen < event_gen):
                    return None
            else:
                rep_queue_id = str(replacement.get("queue_event_id") or "").strip()
                rep_run_id = str(replacement.get("worker_run_id") or "").strip()
                if not rep_queue_id or not rep_run_id:
                    return None
                if intent_receipt_id or event_id == rep_queue_id:
                    if intent_receipt_id != receipt_id or rep_queue_id != event_id:
                        return None
                    if active_run_id != rep_run_id and not worker_run_matches_recovery_replacement(
                        state,
                        receipt_id=receipt_id,
                        task_id=event_task_id,
                        task_generation=event_gen,
                        queue_event_id=event_id,
                        replacement_run_id=rep_run_id,
                        candidate_run_id=active_run_id,
                    ):
                        return None
        else:
            return None

    return active_run_id, active_worker


def process_queue(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    delivery_outcome: dict[str, bool] | None = None,
    health_refresh_demand: list[dict[str, str]] | None = None,
    worker_base_snapshots: dict[str, dict[str, str]] | None = None,
) -> bool:
    """Reconcile queued intents and launch at most one worker process.

    A runtime-phase reservation carries one crash-recoverable launch intent and
    receipt.  Launching a second process in the same reservation would replace
    that evidence and orphan the first process after a hard crash.

    ``health_refresh_demand``, when supplied, collects the exact endpoints a
    pending intent is waiting on so the caller can fold them into the same
    cycle's live probe pass. Before this parameter existed, a pending intent
    only recorded ``last_wait_reason``/``last_health_refresh_requested_at`` as
    bookkeeping timestamps and dropped the actual endpoint identifiers on the
    floor -- nothing ever re-probed them, so an intent stuck waiting on a
    lane whose cached health had merely gone stale (not a durable failure)
    could wait forever. Diagnosed 2026-08-17 on AGORA-HOSTED-SERVICE-PROOF-20260815.
    """
    if delivery_outcome is not None:
        delivery_outcome["launched"] = False
    with runtime_state_lock(config):
        current = load_runtime_state(config) if config.get("paths", {}).get("state_file") else state
        runtime = status_command_runtime_record_from_env(status_command_runtime_env(config)) if current.get("promotion") else {}
        if not promotion_state.promotion_admission_allowed(current, runtime):
            return False
    if not bool(ready_dispatch_settings(config).get("enabled", False)):
        return False
    if command_runtime_dispatch_block_reason(state):
        return False
    changed = False
    status = load_status(config)
    task_map = task_index_from_status(config, status)
    active_statuses = {str(value) for value in ready_dispatch_settings(config).get("active_worker_statuses", [])}
    queued_events = sorted(queue_events(state), key=queue_event_sort_key)
    for event in queued_events:
        if not promotion_state.promotion_launch_allowed(current, runtime, str(event.get("task_id") or "")):
            continue
        event_id = event.get("event_id")
        if not event_id:
            continue
        existing_record = state.get("queue", {}).get("events", {}).get(event_id, {})
        record = queue_status(state, event_id)
        event_key = str(event.get("event_key") or "")
        if event_key and record.get("event_key") != event_key:
            record["event_key"] = event_key
            changed = True
        if record.get("status") in {"completed", "failed"}:
            continue
        if record.get("status") in {"started", "waiting_approval"} and record.get("lease_owner") and record.get("run_id"):
            continue
        if record.get("status") == "retry_backoff":
            next_retry_at = _parse_iso_utc(str(record.get("next_retry_at") or ""))
            if next_retry_at is not None and next_retry_at > datetime.now(timezone.utc):
                continue
        if not is_execution_dispatch_reason(str(event.get("reason") or "")):
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "unsupported_dispatch_reason"
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "message": (
                        "Rejected a noncanonical delivery intent. Supervisor V2 "
                        "launches only intents emitted by the shared task planner."
                    ),
                    "queue_event_id": event_id,
                    "dispatch_reason": event.get("reason"),
                },
            )
            changed = True
            continue
        event_workers = [
            (str(raw_run_id or "").strip(), worker)
            for raw_run_id, worker in state.get("workers", {}).items()
            if isinstance(worker, Mapping)
            and str(worker.get("queue_event_id") or "").strip() == event_id
        ]
        active_event_workers = [
            (raw_run_id, worker)
            for raw_run_id, worker in event_workers
            if worker.get("status") in active_statuses
        ]
        if active_event_workers:
            reattach = _active_worker_for_queue_reattach(
                config,
                state,
                event_id=str(event_id),
                event=event,
                record=record,
                event_workers=event_workers,
                active_event_workers=active_event_workers,
                task_map=task_map,
                status=status,
            )
            if reattach is not None:
                active_run_id, active_worker = reattach
                desired_status = "waiting_approval" if active_worker.get("status") == "waiting_approval" else "started"
                if (
                    record.get("status") != desired_status
                    or record.get("run_id") != active_run_id
                    or record.get("lease_owner") != active_run_id
                ):
                    record["status"] = desired_status
                    record["run_id"] = active_run_id
                    record["lease_owner"] = active_run_id
                    record["lease_acquired_at"] = record.get("lease_acquired_at") or active_worker.get("lease_acquired_at") or utc_now()
                    record["lease_expires_at"] = active_worker.get("lease_expires_at") or queue_lease_expiry(config)
                    record["processed_at"] = record.get("processed_at") or utc_now()
                    sync_dispatched_task_status(
                        config,
                        event,
                        run_id=record["run_id"],
                        workspace_path=(
                            active_worker.get("workspace_path")
                            or (
                                (active_worker.get("request_snapshot") or {})
                                .get("metadata", {})
                                .get("workspace_path")
                            )
                            or config_path(config, "status_file").parent
                        ),
                    )
                    changed = True
            continue
        skip_message = stale_dispatch_skip_message(config, event, task_map)
        if skip_message:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "stale_dispatch_event"
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "message": skip_message,
                    "queue_event_id": event_id,
                },
            )
            changed = True
            continue
        task_id = str(event.get("task_id") or "").strip()
        active_task_worker = next(
            (
                worker
                for worker in state.get("workers", {}).values()
                if task_id
                and str(worker.get("task_id") or "").strip() == task_id
                and worker.get("status") in active_statuses
            ),
            None,
        )
        if active_task_worker:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "task_already_active"
            record["active_run_id"] = active_task_worker.get("run_id")
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": task_id,
                    "target_agent": event.get("target_display_name") or event.get("target_agent"),
                    "message": (
                        f"Skipped duplicate wake event for {task_id}: "
                        f"active worker {active_task_worker.get('run_id') or 'unknown'} "
                        "already owns the task lease."
                    ),
                    "queue_event_id": event_id,
                    "worker_run_id": active_task_worker.get("run_id"),
                },
            )
            changed = True
            continue
        endpoint_id = str(event.get("delivery_endpoint_id") or "").strip()
        if not endpoint_id:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "retired_intent_without_exact_endpoint"
            changed = True
            continue
        decision = evaluate_queued_delivery_admission(
            config,
            state,
            event,
            task_map,
            queued_events,
            status=status,
        )
        if decision is None:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "delivery_intent_schema_or_task_changed"
            changed = True
            continue
        if not decision.eligible:
            reason_code = decision.reason.value if decision.reason is not None else "delivery_eligibility_changed"
            if reason_code in {
                "task_not_dispatchable",
                "task_leased",
                "task_pending",
                "human_hold",
                "agent_wait",
                "no_delivery_endpoint",
            }:
                record["status"] = "completed"
                record["processed_at"] = utc_now()
                record["skip_reason"] = reason_code
            else:
                _set_pending_wait_reason(record, reason_code)
                if decision.needs_health_refresh:
                    record["last_health_refresh_requested_at"] = utc_now()
                    if health_refresh_demand is not None:
                        for target in decision.health_refresh_targets:
                            entry = {"scope": target.scope.value, "id": target.identifier}
                            if entry not in health_refresh_demand:
                                health_refresh_demand.append(entry)
            changed = True
            continue
        binding_ok, _ = _validate_queue_launch_binding(
            record=record,
            event=event,
            event_id=str(event_id or ""),
            task_id=task_id,
            expected_task_generation=event.get("task_generation"),
            canonical_status=status,
            task=task_map.get(task_id),
            runtime_state=state,
            config=config,
        )
        if not binding_ok:
            _set_pending_wait_reason(record, "inconsistent_queue_intent_binding")
            changed = True
            continue
        request = build_request(config, event, agent_id_override=endpoint_id)
        workspace_ok, workspace_message = prepare_worker_workspace(
            config,
            state,
            request,
            queue_event_id=str(event_id or ""),
            target_agent=str(event.get("target_display_name") or event.get("target_agent") or ""),
            worker_base_snapshots=worker_base_snapshots,
        )
        if not workspace_ok:
            _set_pending_wait_reason(record, workspace_message)
            record["worktree_lease_blocked_at"] = utc_now()
            changed = True
            continue
        request_metadata = getattr(request, "metadata", {}) if hasattr(request, "metadata") else {}
        workspace_path = request_metadata.get("workspace_path") if isinstance(request_metadata, dict) else None
        owner_wip_admitted = (
            isinstance(request_metadata, dict)
            and request_metadata.get("owner_wip_resume_admitted") is True
        )
        if owner_wip_admitted:
            guard_ok, guard_message = True, None
        else:
            guard_ok, guard_message = check_worker_tree_clean(
                config,
                run_id=str(event_id or ""),
                task_id=str(event.get("task_id") or ""),
                target_agent=str(event.get("target_display_name") or event.get("target_agent") or ""),
                queue_event_id=str(event_id or ""),
                cwd=Path(str(workspace_path)) if workspace_path else None,
            )
        if not guard_ok:
            _set_pending_wait_reason(record, guard_message)
            record["dirty_tree_guard_at"] = utc_now()
            changed = True
            continue
        latest_status = load_status(config)
        latest_task_map = task_index_from_status(config, latest_status)
        late_skip_message = stale_dispatch_skip_message(
            config,
            event,
            latest_task_map,
        )
        latest_task = latest_task_map.get(task_id)
        if not late_skip_message and latest_task and latest_task.get("waiting_for"):
            wait = inspect_dispatch_wait(config, latest_status, latest_task)
            if dispatch_wait_blocks_target(wait, str(event.get("target_agent") or "")):
                record.update(status="completed", processed_at=utc_now(), skip_reason="wait_before_launch")
                changed = True
                continue
        if late_skip_message:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "task_generation_changed_before_launch"
            record["error"] = late_skip_message
            changed = True
            continue
        parent_run_id = (
            str(
                record.get("retry_parent_run_id")
                or record.get("approval_parent_run_id")
                or ""
            ).strip()
            or None
        )
        late_binding_ok, _ = _validate_queue_launch_binding(
            record=record,
            event=event,
            event_id=str(event_id or ""),
            task_id=task_id,
            expected_task_generation=event.get("task_generation"),
            canonical_status=latest_status,
            task=latest_task_map.get(task_id),
            runtime_state=state,
            parent_run_id=parent_run_id,
            config=config,
        )
        if not late_binding_ok:
            _set_pending_wait_reason(record, "inconsistent_queue_intent_binding")
            changed = True
            continue
        # An older runtime may have queued the review, or workspace
        # preparation may have supplied objects missing during planning.
        if event.get("reason") == REASON_REVIEW_READY:
            task = latest_task_map[task_id]
            conflict = _review_author_conflict(config, task)
            if conflict:
                persist_reviewer_authored_head_hold(config, task, conflict)
                record.update(
                    status="completed", processed_at=utc_now(), skip_reason="reviewer_authored_head",
                )
                changed = True
                continue
        attempt_count = int(record.get("attempt_count", 0)) + 1
        try:
            ok, worker_outcome, delivery = start_worker_for_request(
                config,
                state,
                request,
                dispatch_event=event,
                queue_event_id=event_id,
                attempt_count=attempt_count,
                event_id_for_log=event_id,
                parent_run_id=parent_run_id,
                latest_task_map=latest_task_map,
            )
        except StaleDispatchBeforeLaunch as exc:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "task_generation_changed_before_launch"
            record["error"] = str(exc)
            write_activity_log(
                config,
                {
                    "type": "wake_skipped",
                    "task_id": event.get("task_id"),
                    "target_agent": event.get("target_display_name")
                    or event.get("target_agent"),
                    "message": str(exc),
                    "queue_event_id": event_id,
                    "dispatch_reason": event.get("reason"),
                },
            )
            changed = True
            continue
        if not ok and worker_outcome == INCONSISTENT_LAUNCH_BINDING_ERROR:
            _set_pending_wait_reason(record, "inconsistent_queue_intent_binding")
            changed = True
            continue
        record["attempt_count"] = attempt_count
        record["last_attempt_at"] = utc_now()
        if not ok:
            auth_probe = ((delivery or {}).get("metadata") or {}).get("auth_probe")
            if isinstance(auth_probe, dict) and auth_probe.get("status") == "auth_retry_after":
                # A launch-time refresh failure is the same observation as a
                # probe failure. Keep the existing intent behind health admission;
                # do not reinterpret OAuth 429 as authenticated model capacity.
                apply_delivery_health_observations(config, state, [{
                    "endpoint_id": request.agent_id,
                    "account_id": agent_account_id(config, request.agent_id),
                    "probe": auth_probe,
                }])
                _set_pending_wait_reason(record, "endpoint_retry_after")
                record["error"] = auth_probe.get("error")
                changed = True
                continue
            failure_run_id = (
                f"{event_id}-attempt-{max(1, int(record.get('attempt_count', 0)))}"
            )
            failure_worker = {
                "provider": request.provider,
                "agent_id": request.agent_id,
                "task_id": request.task_id,
                "queue_event_id": event_id,
                "run_id": failure_run_id,
                "retry_count": max(0, int(record.get("attempt_count", 0)) - 1),
                "request_snapshot": request_snapshot(request),
                "work_progress_snapshot": worker_commit_progress_snapshot(
                    {
                        "workspace_mode": request.metadata.get("workspace_mode"),
                        "workspace_path": request.metadata.get("workspace_path"),
                    }
                ),
            }
            failure_reason = str(worker_outcome or "")
            failure = classify_worker_failure(config, failure_worker, failure_reason)
            failure_summary = summarize_failure_reason(failure_reason, request.provider)
            raw_ref = write_failure_evidence(
                config,
                worker=failure_worker,
                reason=failure_reason,
                failure_kind=str(failure.get("kind") or ""),
            )
            failure_kind = str(failure.get("kind") or "")
            rotation_outcome = maybe_rotate_provider_model(
                config, state, request.provider, failure_kind, failure_reason
            )
            if rotation_outcome == "rotated":
                schedule_queue_event_retry(
                    config,
                    record,
                    provider=request.provider,
                    reason=failure_summary.get("summary") or failure_reason,
                )
                write_activity_log(
                    config,
                    {
                        "type": "dispatch_retry_scheduled",
                        "provider": request.provider,
                        "task_id": request.task_id,
                        "queue_event_id": event_id,
                        "message": (
                            f"Model rotation triggered for {request.provider} "
                            f"({failure.get('label')}); re-dispatching on the alternate model "
                            f"at {record.get('next_retry_at')}: "
                            f"{failure_summary.get('summary') or failure_reason}"
                        ),
                        "next_retry_at": record.get("next_retry_at"),
                        "raw_ref": raw_ref,
                    },
                )
                changed = True
                continue
            record_delivery_health_failure(
                config,
                state,
                agent_id=request.agent_id,
                failure_kind=failure_kind,
                detail=failure_summary.get("summary") or failure_reason,
            )
            if (
                failure_kind in {"transient", "capacity", "capacity_retryable"}
            ):
                retry = worker_retry_settings(config, request.provider)
                retry_count = int(record.get("retry_count", 0))
                max_attempts = int(retry.get("max_attempts", 5))
                if retry_count < max_attempts:
                    schedule_queue_event_retry(
                        config,
                        record,
                        provider=request.provider,
                        reason=failure_summary.get("summary") or failure_reason,
                    )
                    write_activity_log(
                        config,
                        {
                            "type": "dispatch_retry_scheduled",
                            "provider": request.provider,
                            "task_id": request.task_id,
                            "queue_event_id": event_id,
                            "message": (
                                f"Transient dispatch failure detected ({failure.get('label')}); "
                                f"retry {record.get('retry_count')} scheduled at {record.get('next_retry_at')}: "
                                f"{failure_summary.get('summary') or failure_reason}"
                            ),
                            "next_retry_at": record.get("next_retry_at"),
                            "raw_ref": raw_ref,
                        },
                    )
                    changed = True
                    continue
            record["status"] = "failed"
            record["error"] = failure_summary.get("summary") or worker_outcome
            if raw_ref:
                record["raw_ref"] = raw_ref
            record["processed_at"] = utc_now()
            changed = True
            continue

        worker_run_id = worker_outcome or event_id
        queue_started_at = datetime.now(timezone.utc)
        record["status"] = "started"
        record["run_id"] = worker_run_id
        record["lease_owner"] = worker_run_id
        record["lease_acquired_at"] = _isoformat_utc(queue_started_at)
        record["lease_expires_at"] = queue_lease_expiry(config, queue_started_at)
        record["processed_at"] = _isoformat_utc(queue_started_at)
        for key in (
            "last_wait_reason",
            "last_blocking_reason",
            "last_blocking_reason_at",
            "requeue_reason",
            "requeued_at",
        ):
            record.pop(key, None)
        sync_dispatched_task_status(
            config,
            event,
            run_id=worker_run_id,
            workspace_path=workspace_path or config_path(config, "status_file").parent,
        )
        changed = True
        if delivery_outcome is not None:
            delivery_outcome["launched"] = True
        break
    return changed


def pid_is_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == pid:
            return False
    except ChildProcessError:
        pass
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.exists():
        try:
            content = proc_stat.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            content = ""
        rparen = content.rfind(")")
        if rparen != -1:
            rest = content[rparen + 1:].strip().split()
            if rest and rest[0] in {"Z", "X"}:
                return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def worker_pid_start_ticks(pid: int | None, proc_root: Path | None = None) -> int | None:
    """Return Linux's immutable process start-time token for PID reuse checks."""

    if not pid:
        return None
    root = proc_root if proc_root is not None else Path("/proc")
    try:
        raw_stat = (root / str(pid) / "stat").read_text(
            encoding="utf-8",
            errors="ignore",
        )
    except OSError:
        return None
    closing_paren = raw_stat.rfind(")")
    if closing_paren < 0:
        return None
    fields = raw_stat[closing_paren + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except (TypeError, ValueError):
        return None


def worker_process_identity(worker: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a validated immutable worker/process generation binding."""

    task_id = str(worker.get("task_id") or "").strip()
    worker_run_id = str(worker.get("run_id") or "").strip()
    queue_event_id = str(worker.get("queue_event_id") or "").strip()
    process_generation = str(worker.get("process_generation") or "").strip()
    pid = worker.get("pid")
    pid_start_ticks = worker.get("pid_start_ticks")
    if (
        not task_id
        or not worker_run_id
        or not queue_event_id
        or not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or not isinstance(pid_start_ticks, int)
        or isinstance(pid_start_ticks, bool)
        or pid_start_ticks <= 0
    ):
        return None
    expected_generation = worker_process_generation_id(
        task_id=task_id,
        worker_run_id=worker_run_id,
        queue_event_id=queue_event_id,
        pid=pid,
        pid_start_ticks=pid_start_ticks,
    )
    if process_generation != expected_generation:
        return None
    return {
        "schema_version": WORKER_PROCESS_GENERATION_SCHEMA_VERSION,
        "task_id": task_id,
        "worker_run_id": worker_run_id,
        "queue_event_id": queue_event_id,
        "pid": pid,
        "pid_start_ticks": pid_start_ticks,
        "process_generation": process_generation,
    }


def _proc_activity_record(pid: int, proc_root: Path) -> dict[str, Any] | None:
    stat_path = proc_root / str(pid) / "stat"
    try:
        raw_stat = stat_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    closing_paren = raw_stat.rfind(")")
    if closing_paren < 0:
        return None
    fields = raw_stat[closing_paren + 2 :].split()
    if len(fields) < 20 or fields[0] == "Z":
        return None
    try:
        cpu_ticks = int(fields[11]) + int(fields[12])
        start_ticks = int(fields[19])
    except (TypeError, ValueError):
        return None

    io_bytes = 0
    try:
        for line in (proc_root / str(pid) / "io").read_text(encoding="utf-8", errors="ignore").splitlines():
            key, _, value = line.partition(":")
            if key in {"read_bytes", "write_bytes"}:
                io_bytes += int(value.strip())
    except (OSError, ValueError):
        pass

    try:
        command = (proc_root / str(pid) / "comm").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        command = ""
    return {
        "pid_token": f"{pid}:{start_ticks}",
        "cpu_ticks": cpu_ticks,
        "io_bytes": io_bytes,
        "command": command,
    }


def worker_process_activity_snapshot(pid: int | None, proc_root: Path | None = None) -> dict[str, Any]:
    """Summarize measurable activity below the worker runner process."""
    if not pid:
        return {"processes": [], "cpu_ticks": 0, "io_bytes": 0, "commands": []}
    root = proc_root if proc_root is not None else Path("/proc")
    pending = [int(pid)]
    visited: set[int] = set()
    records: list[dict[str, Any]] = []
    while pending:
        parent = pending.pop()
        if parent in visited:
            continue
        visited.add(parent)
        children_path = root / str(parent) / "task" / str(parent) / "children"
        try:
            children = [int(value) for value in children_path.read_text(encoding="utf-8").split()]
        except (OSError, ValueError):
            children = []
        for child in children:
            if child in visited:
                continue
            pending.append(child)
            record = _proc_activity_record(child, root)
            if record is not None:
                records.append(record)
    return {
        "processes": sorted(record["pid_token"] for record in records),
        "cpu_ticks": sum(int(record["cpu_ticks"]) for record in records),
        "io_bytes": sum(int(record["io_bytes"]) for record in records),
        "commands": sorted({str(record["command"]) for record in records if record["command"]}),
    }


def worker_process_activity_advanced(previous: dict[str, Any] | None, current: dict[str, Any]) -> bool:
    if not previous or not current.get("processes"):
        return False
    return bool(
        int(current.get("cpu_ticks") or 0) > int(previous.get("cpu_ticks") or 0)
        or int(current.get("io_bytes") or 0) > int(previous.get("io_bytes") or 0)
        or list(current.get("processes") or []) != list(previous.get("processes") or [])
    )


# Worker wakeup template always embeds `auto worker 身分是：<DisplayName>` in argv;
# scan /proc to recover the truth when state["workers"] bookkeeping drifts.
WORKER_AGENT_CMDLINE_MARKER = re.compile(r"auto worker 身分是：([A-Za-z][A-Za-z0-9_]*)")
def scan_live_worker_pids_by_agent(proc_root: Path | None = None) -> dict[str, list[int]]:
    """Return live worker PIDs grouped by agent display name parsed from /proc/*/cmdline."""
    root = proc_root if proc_root is not None else Path("/proc")
    result: dict[str, list[int]] = {}
    try:
        entries = list(root.iterdir())
    except OSError:
        return result
    self_pid = os.getpid()
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == self_pid:
            continue
        proc_stat = entry / "stat"
        if proc_stat.exists():
            try:
                stat_content = proc_stat.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                stat_content = ""
            rparen = stat_content.rfind(")")
            if rparen != -1:
                rest = stat_content[rparen + 1:].strip().split()
                if rest and rest[0] in {"Z", "X"}:
                    continue
        if proc_root is None and not pid_is_alive(pid):
            continue
        cmdline_path = entry / "cmdline"
        try:
            raw = cmdline_path.read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore")
        match = WORKER_AGENT_CMDLINE_MARKER.search(cmdline)
        if not match:
            continue
        # Each worker run spawns ~3 processes carrying the same wakeword prompt
        # (worker_runner.py wrapper, the CLI shim, and the CLI binary). Only the
        # worker_runner.py wrapper is exactly one-per-worker, so count it alone;
        # otherwise the live worker count is ~3x inflated and max_concurrent_workers
        # freezes dispatch at ~1/3 of its configured value (OPS-DISPATCH-PIDCOUNT-001).
        # A raw substring search over the whole cmdline blob is not an identity
        # boundary: provider descendants inherit the wake prompt as an argv
        # value and can carry the same "worker_runner.py" text, so the scan
        # must instead require an exact argv path token whose basename is
        # worker_runner.py under an .orchestrator directory, bound to the actual
        # interpreter or script invocation (OPS-SUPERVISOR-WORKER-IDENTITY-CORRECTIVE-001).
        raw_cmd = raw[:-1] if raw.endswith(b"\x00") else raw
        argv_parts = [part.decode("utf-8", errors="ignore") for part in raw_cmd.split(b"\x00")]
        if not cmdline_is_worker_runner(argv_parts):
            continue
        agent = match.group(1)
        result.setdefault(agent, []).append(pid)
    return result


def terminate_worker_pid(
    pid: int | None,
    *,
    expected_start_ticks: int | None = None,
) -> bool:
    if not pid:
        return False
    if (
        expected_start_ticks is not None
        and worker_pid_start_ticks(pid) != expected_start_ticks
    ):
        return False

    def identity_bound_is_alive(candidate_pid: int) -> bool:
        if not pid_is_alive(candidate_pid):
            return False
        return (
            expected_start_ticks is None
            or worker_pid_start_ticks(candidate_pid) == expected_start_ticks
        )

    deferred = _DEFERRED_WORKER_TERMINATIONS.get()
    if deferred is not None:
        # A terminal state must never be published until the process is
        # positively gone. Queue the identity-bound termination for immediately
        # after runtime admission instead of sending TERM and reporting success
        # while the worker can still mutate state.
        if any(item[0] == pid for item in deferred):
            return False
        if not identity_bound_is_alive(pid):
            return True
        start_ticks = expected_start_ticks or worker_pid_start_ticks(pid)
        if start_ticks is None:
            # Without Linux's immutable process-start token, a reused PID is
            # indistinguishable from the intended worker. Fail closed: do not
            # signal it and do not let the caller publish a terminal outcome.
            return False
        deferred.append((pid, start_ticks))
        return False
    # Confirmed termination is the sole lifecycle operation.  Do not publish a
    # terminal worker record until the exact PID generation is gone.
    try:
        return rewrite_worker_lifecycle.confirm_kill(
            pid,
            is_alive=identity_bound_is_alive,
            send_signal=os.kill,
            sleep=time.sleep,
            monotonic=time.monotonic,
        )
    except Exception:
        return False


def terminate_worker_process_generation(worker: Mapping[str, Any]) -> bool:
    """Signal only the exact process generation captured when this run started."""

    identity = worker_process_identity(worker)
    if identity is None:
        return False
    if worker_pid_start_ticks(identity["pid"]) != identity["pid_start_ticks"]:
        return False
    return terminate_worker_pid(
        identity["pid"],
        expected_start_ticks=identity["pid_start_ticks"],
    )


def worker_process_generation_is_current(worker: Mapping[str, Any]) -> bool:
    identity = worker_process_identity(worker)
    return bool(
        identity is not None
        and worker_pid_start_ticks(identity["pid"]) == identity["pid_start_ticks"]
    )


def normalize_pr_url(config: dict[str, Any], url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    repo = str(repository_slug(config, "pantheon") or "").strip()
    if not repo:
        return cleaned
    expected = f"github.com/{repo}/"
    if "github.com/" in cleaned and expected not in cleaned:
        return None
    return cleaned


def canonical_agent_name(config: dict[str, Any], value: str | None) -> str:
    # scripts/ai_status.py has a separate, older canonical_agent_name(name)
    # that resolves against a hardcoded KNOWN_AGENTS/AGENT_ALIASES table
    # instead of live config -- it predates this config-driven version and
    # is missing worker-slot ids (e.g. codex1_1) present here. Investigated
    # 2026-08-17: no evidence in ai-status.json/activity-log/task-archive of
    # this ever causing a real mismatch (owner/reviewer values observed in
    # practice are always pre-normalized display names), so left as a known,
    # low-risk divergence rather than unified across ~60 call sites with no
    # existing test coverage.
    raw = str(value or "").strip()
    if not raw:
        return ""
    agent_id = normalize_agent_id(raw)
    if agent_id and agent_id in config.get("agents", {}):
        return display_name_for(config, agent_id)
    for known in known_agent_display_names(config):
        if known.casefold() == raw.casefold():
            return known
    return raw



def file_iso_mtime(path: Path) -> str | None:
    if not path.exists():
        return None
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_provider_stream_event(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalize provider-specific stream envelopes into the existing shape.

    Antigravity's ``stream-json`` mode wraps its lifecycle records as
    ``{"event": ..., "result": {...}}``/``{"event": ..., "step_update": {...}}``.
    The supervisor already has one structured-provider path for Claude and
    similar adapters; this keeps AGY on that path instead of introducing a
    second parser or state machine.
    """

    if not isinstance(payload, Mapping):
        return None
    event = str(payload.get("event") or "").strip().lower()
    if event == "init":
        normalized = dict(payload)
        normalized["type"] = "init"
        normalized["provider_event"] = "init"
        return normalized
    if event == "step_update":
        step = payload.get("step_update")
        normalized = dict(payload)
        normalized["type"] = "step_update"
        normalized["provider_event"] = "step_update"
        if isinstance(step, Mapping):
            normalized["step_type"] = str(step.get("type") or step.get("step_type") or "").strip().lower()
        return normalized
    if event == "result":
        result = payload.get("result")
        normalized = dict(result) if isinstance(result, Mapping) else {}
        normalized["type"] = "result"
        normalized["provider_event"] = "result"
        normalized["result"] = result
        for key in ("conversation_id", "session_id", "session_url", "pr_url"):
            if normalized.get(key) in (None, "") and payload.get(key) not in (None, ""):
                normalized[key] = payload.get(key)
        return normalized
    if payload.get("type"):
        return dict(payload)
    return None


def _provider_stream_session_id(payload: Mapping[str, Any]) -> str | None:
    for key in ("session_id", "conversation_id", "session", "conversation"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("result", "step_update"):
        nested = payload.get(key)
        if isinstance(nested, Mapping):
            value = _provider_stream_session_id(nested)
            if value:
                return value
    return None


def provider_stream_event_key(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        dict(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def provider_stream_event_is_meaningful(payload: Mapping[str, Any]) -> bool:
    """Return whether a provider event extends a worker's work lease.

    Streamed tool calls and text deltas show that a model is alive, but do not
    establish that the task moved forward.  Treating each of them as work
    progress lets an agent indefinitely renew a lease by repeatedly reading
    the same files.  Source/commit observations cover durable work.  The sole
    step-update exception is a completed validation command with a terminal
    test result: it is bounded, produces reviewable evidence, and gives an
    active worker time to act on that result before its next source commit.
    """
    event_type = str(payload.get("type") or "").strip().lower()
    if event_type == "init":
        return False
    if event_type == "step_update":
        step = payload.get("step_update")
        if not isinstance(step, Mapping):
            return False
        if str(step.get("type") or step.get("step_type") or "").strip().lower() != "tool":
            return False
        if str(step.get("state") or "").strip().lower() != "done":
            return False
        if str(step.get("tool_name") or "").strip().lower() not in {
            "run_command",
            "execute_command",
            "shell",
            "bash",
        }:
            return False
        tool_info = step.get("tool_info")
        if not isinstance(tool_info, Mapping):
            return False
        parameters = tool_info.get("parameters")
        command = " ".join(
            str(parameters.get(key) or "")
            for key in ("CommandLine", "command", "cmd")
        ) if isinstance(parameters, Mapping) else ""
        output = str(tool_info.get("output") or "")
        command_lower = command.lower()
        output_lower = output.lower()
        validation_markers = (
            "pytest",
            "unittest",
            "npm test",
            "npm run test",
            "pnpm test",
            "yarn test",
            "cargo test",
            "go test",
            "mvn test",
            "gradle test",
        )
        terminal_result_markers = (
            " passed",
            " failed",
            " error",
            "test session",
            "[100%]",
        )
        return any(marker in command_lower for marker in validation_markers) and any(
            marker in output_lower for marker in terminal_result_markers
        )
    if event_type == "user":
        return False
    return bool(event_type)


def _provider_result_error(payload: Mapping[str, Any]) -> Any:
    if payload.get("is_error") is True:
        return payload.get("error") or payload.get("status") or "provider_result_error"
    if payload.get("error") not in (None, "", {}, []):
        return payload.get("error")
    status = str(payload.get("status") or "").strip().lower()
    subtype = str(payload.get("subtype") or "").strip().lower()
    if status in PROVIDER_STREAM_FAILURE_STATUSES or subtype in PROVIDER_STREAM_FAILURE_SUBTYPES:
        return payload.get("message") or payload.get("status") or payload.get("subtype")
    return None


def update_from_log(
    config: dict[str, Any],
    worker: dict[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """Ingest provider output and advance progress only on a new meaningful event."""
    log_path_value = worker.get("log_path")
    if not log_path_value:
        return False
    log_path = Path(log_path_value)
    if not log_path.exists():
        return False
    mtime = file_iso_mtime(log_path)
    if mtime and (not worker.get("last_event_at") or mtime > worker.get("last_event_at", "")):
        worker["last_event_at"] = mtime
    try:
        content = log_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    meaningful_progress_advanced = False
    latest_meaningful_key: str | None = None
    latest_meaningful_type: str | None = None
    is_pi = worker.get("mode") == "pi" or worker.get("adapter") == "pi"
    if is_pi:
        pi_state = pi_runtime.stream_state(content)
        if pi_state["session_id"]:
            worker["session_id"] = pi_state["session_id"]
        if pi_state["settled"]:
            worker["provider_terminal_status"] = "error" if pi_state["error"] else "success"
            if pi_state["error"]:
                worker["provider_error"] = pi_state["error"]
            else:
                worker.pop("provider_error", None)
            worker["provider_usage"] = {key: value for key, value in pi_state["usage"].items()
                                        if isinstance(value, (int, float)) and not isinstance(value, bool)}
        else:
            worker.pop("provider_terminal_status", None)
            worker.pop("provider_error", None)
    # Pi text/retry events are liveness, not durable task progress. Existing
    # source/commit observations still advance the worker's work lease.
    for line in ([] if is_pi else content.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        normalized = normalize_provider_stream_event(payload)
        if normalized is None:
            continue
        session_id = _provider_stream_session_id(normalized) or _provider_stream_session_id(payload)
        if not worker.get("session_id") and session_id:
            worker["session_id"] = session_id
            worker.setdefault("resume_token", worker["session_id"])
        if normalized.get("type") == "result":
            if normalized.get("stop_reason") == "tool_deferred" and worker.get("status") not in {
                "retry_queued",
                "completed",
                "failed",
                "superseded",
            }:
                worker["status"] = "waiting_approval"
                worker["deferred_tool_use"] = normalized.get("deferred_tool_use")
            raw_pr_url = normalized.get("pr_url")
            has_structured_pr_url = (
                bool(normalize_pr_url(config, worker.get("pr_url")))
                and str(worker.get("pr_url_source") or "") == "result_payload"
            )
            if raw_pr_url and not has_structured_pr_url:
                normalized_pr_url = normalize_pr_url(config, raw_pr_url)
                if normalized_pr_url:
                    worker["pr_url"] = normalized_pr_url
                    worker["pr_url_source"] = "result_payload"
                    worker["prepared_review_head"] = True
            if normalized.get("session_url") and not worker.get("session_url"):
                worker["session_url"] = normalized.get("session_url")
            usage = normalized.get("usage")
            if isinstance(usage, Mapping):
                numeric_usage = {
                    str(key): value
                    for key, value in usage.items()
                    if isinstance(value, (int, float)) and not isinstance(value, bool)
                }
                if numeric_usage:
                    worker["provider_usage"] = numeric_usage
            error = _provider_result_error(normalized)
            if error is not None:
                worker["provider_terminal_status"] = "error"
                worker["provider_error"] = error
            else:
                status = str(normalized.get("status") or normalized.get("subtype") or "success").strip().lower()
                worker["provider_terminal_status"] = status or "success"

        if provider_stream_event_is_meaningful(normalized):
            latest_meaningful_key = provider_stream_event_key(normalized)
            latest_meaningful_type = str(normalized.get("type") or "")

    if latest_meaningful_key and latest_meaningful_key != worker.get("provider_stream_last_event_key"):
        worker["provider_stream_last_event_key"] = latest_meaningful_key
        worker["provider_progress_event_type"] = latest_meaningful_type
        worker["last_work_progress_at"] = _isoformat_utc(now or datetime.now(timezone.utc))
        meaningful_progress_advanced = True
    if not worker.get("session_id"):
        for pattern in SESSION_ID_PATTERNS:
            match = pattern.search(content)
            if match:
                worker["session_id"] = match.group(1)
                worker.setdefault("resume_token", worker["session_id"])
                break
    if not worker.get("pr_url"):
        for url in URL_PATTERN.findall(content):
            if "/pull/" in url:
                scraped_pr_url = normalize_pr_url(config, url)
                if scraped_pr_url:
                    worker["pr_url"] = scraped_pr_url
                    worker["pr_url_source"] = "log_scrape"
                    break
    normalized_worker_pr_url = normalize_pr_url(config, worker.get("pr_url"))
    worker["pr_url"] = normalized_worker_pr_url
    if not normalized_worker_pr_url:
        worker.pop("pr_url_source", None)
        worker.pop("prepared_review_head", None)
    if not worker.get("session_url"):
        for url in URL_PATTERN.findall(content):
            if "/agent" in url or "/sessions/" in url:
                worker["session_url"] = url
                break
    return meaningful_progress_advanced


def worker_was_terminated_by_sigterm(worker: dict[str, Any]) -> bool:
    """Return True if worker was reaped/terminated by SIGTERM or SIGKILL signal/exit code."""
    sig = worker.get("runner_signal")
    if sig in {9, 15, "9", "15", "SIGKILL", "SIGTERM"}:
        return True
    try:
        exit_code = int(worker.get("exit_code", 0))
    except (TypeError, ValueError):
        exit_code = 0
    if exit_code in {137, 143}:
        return True
    return False


def worker_has_authoritative_runner_failure(worker: dict[str, Any]) -> bool:
    """Return whether worker_runner published a terminal failure marker.

    The provider transcript is mixed-trust content: prompts, tool output,
    source snippets, and provider stderr all share one log.  A regex match in
    that file is therefore not evidence that the provider failed.  The runner
    status file is the authority for plain-text CLIs and is copied onto the
    worker record by ``update_worker_runtime_markers``.
    """

    status = str(worker.get("runner_status") or "").strip().lower()
    if status not in RUNNER_FAILURE_STATUSES:
        return False
    return not worker_was_terminated_by_sigterm(worker)


def worker_uses_structured_provider_stream(worker: dict[str, Any]) -> bool:
    """Return whether top-level JSON lines are provenanced provider stream envelopes.

    Requires explicit stream_json command flag, provider stream configuration, or known
    structured-stream CLI modes when stream_json or structured_stream is explicitly enabled
    (or when command flags like --output-format stream-json or --json are present).
    """

    if worker.get("stream_json") is False or worker.get("structured_stream") is False:
        return False
    command = worker.get("command")
    if isinstance(command, list):
        normalized = [str(part).strip().lower() for part in command]
        if ("--output-format" in normalized and "stream-json" in normalized) or "--json" in normalized:
            return True
    if bool(worker.get("stream_json") or worker.get("structured_stream") or worker.get("provider_uses_stream_json")):
        return True
    mode = str(worker.get("mode") or "").strip().lower()
    if mode in {"claude_cli", "stream_json"}:
        return True
    return False


def is_authoritative_provider_failure_envelope(
    worker: dict[str, Any], payload: dict[str, Any]
) -> bool:
    """Recognize terminal control envelopes, never arbitrary JSON content."""

    if not worker_uses_structured_provider_stream(worker):
        return False
    payload = normalize_provider_stream_event(payload) or payload
    message = payload.get("message")
    role = message.get("role") if isinstance(message, dict) else None
    if payload.get("type") == "user" or role == "user":
        return False

    info = rate_limit_info_payload(payload)
    if info is not None:
        status = str(info.get("status") or "").strip().lower()
        return status in PROVIDER_STREAM_FAILURE_STATUSES

    payload_type = str(payload.get("type") or "").strip().lower()
    payload_status = str(payload.get("status") or "").strip().lower()
    payload_subtype = str(payload.get("subtype") or "").strip().lower()
    if payload_type in PROVIDER_STREAM_FAILURE_TYPES:
        return True
    if payload_type != "result":
        return False
    return bool(
        payload.get("is_error") is True
        or payload.get("error") not in (None, "", {}, [])
        or payload_status in PROVIDER_STREAM_FAILURE_STATUSES
        or payload_subtype in PROVIDER_STREAM_FAILURE_SUBTYPES
    )


def is_runner_gated_provider_error_envelope(
    worker: dict[str, Any], payload: dict[str, Any]
) -> bool:
    """Recognize a retry/error control event after the runner failed.

    Claude and Qwen can emit a structured retry record followed by ordinary
    assistant text.  The assistant text is not authoritative, but the control
    record is once the runner independently reports terminal failure.
    """

    if not worker_uses_structured_provider_stream(worker):
        return False
    payload_type = str(payload.get("type") or "").strip().lower()
    payload_subtype = str(payload.get("subtype") or "").strip().lower()
    return bool(
        payload_type == "system"
        and payload_subtype in {"api_error", "api_retry"}
        and (
            payload.get("error") not in (None, "", {}, [])
            or payload.get("error_status") not in (None, "")
        )
    )


NATIVE_LOG_QUOTA_MARKERS = (
    "resource_exhausted",
    "individual quota reached",
    "quota reached",
)
NATIVE_LOG_AUTH_MARKERS = (
    "not logged into antigravity",
    "not authenticated",
)


def native_log_failure(log_path_value: Any) -> str | None:
    """Return a sanitized provider-native error line bound to one invocation.

    Antigravity's ``stream-json`` stdout only carries opaque ``error_message``
    step updates with no error text when a request fails mid-turn (the CLI
    keeps retrying internally), so ``detect_worker_failure``'s stdout scan
    never sees the actual RESOURCE_EXHAUSTED/429 body. The CLI's own
    ``--log-file`` output still records it. Scan newest-first so the newest
    marker line is returned. An auth marker older than an
    ``authenticated successfully`` line that carries no auth marker itself is
    superseded and skipped, matching the probe lifecycle in
    ``provider_permissions._antigravity_probe_ready``. Quota markers are never
    skipped.
    """
    if not log_path_value:
        return None
    log_path = Path(log_path_value)
    if not log_path.exists():
        return None
    try:
        lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    auth_superseded = False
    for idx in range(len(lines) - 1, -1, -1):
        stripped = lines[idx].strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if any(marker in lowered for marker in NATIVE_LOG_QUOTA_MARKERS):
            return stripped
        if any(marker in lowered for marker in NATIVE_LOG_AUTH_MARKERS):
            if not auth_superseded:
                return stripped
        elif "authenticated successfully" in lowered:
            auth_superseded = True
    return None


def detect_worker_failure(worker: dict[str, Any]) -> str | None:
    log_path_value = worker.get("log_path")
    if not log_path_value:
        return None
    log_path = Path(log_path_value)
    if not log_path.exists():
        return None
    try:
        content = log_path.read_text(encoding="utf-8", errors="ignore")
        lines = content.splitlines()
    except OSError:
        return None

    if worker.get("mode") == "pi" or worker.get("adapter") == "pi":
        pi_state = pi_runtime.stream_state(content)
        # Do not convert an interrupted run or a recoverable retry into an
        # account failure. Pi's exit code alone does not prove model success.
        if worker_was_terminated_by_sigterm(worker):
            return None
        error = pi_state["error"] if pi_state["settled"] else None
        if not pi_state["settled"] and worker.get("runner_status") in {"completed", "failed"}:
            error = "Pi exited without a settled model result"
        return json.dumps({"type": "result", "is_error": True, "error": error}) if error else None

    runner_failed = worker_has_authoritative_runner_failure(worker)
    is_sigterm = worker_was_terminated_by_sigterm(worker)
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        stripped = line.strip()
        if not stripped:
            continue
        if '"ts":' in stripped and '"type":' in stripped:
            continue
        try:
            stream_payload = json.loads(stripped)
        except json.JSONDecodeError:
            stream_payload = None
        if isinstance(stream_payload, dict):
            if is_authoritative_provider_failure_envelope(worker, stream_payload):
                if is_generic_result_error_envelope(stream_payload):
                    rejected_line = preceding_rejected_rate_limit_line(worker, lines, idx)
                    if rejected_line:
                        return rejected_line
                return stripped
            if runner_failed and not is_sigterm and is_runner_gated_provider_error_envelope(worker, stream_payload):
                return stripped
            if is_captured_orchestrator_record(stream_payload):
                continue
            if is_allowed_rate_limit_event(stream_payload):
                continue
            message = stream_payload.get("message")
            role = message.get("role") if isinstance(message, dict) else None
            if stream_payload.get("type") == "user" or role == "user":
                continue
            # A top-level JSON object which is not one of the provider control
            # envelopes above is transcript content. Do not inspect its nested strings.
            continue
    return native_log_failure(worker.get("native_log_path"))


def is_captured_orchestrator_record(payload: dict[str, Any]) -> bool:
    if payload.get("event_id") or payload.get("event_key"):
        return True
    if payload.get("queue_event_id") or payload.get("worker_run_id"):
        return True
    if payload.get("target_agent") or payload.get("target_display_name"):
        return True
    if isinstance(payload.get("metadata"), dict) and isinstance(payload.get("context_files"), list):
        return True
    return False


def rate_limit_info_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return the rate-limit envelope carried by one worker stream record."""
    if not isinstance(payload, dict):
        return None
    candidates: list[dict[str, Any]] = [payload]
    message = payload.get("message")
    if isinstance(message, dict):
        candidates.append(message)
    for candidate in candidates:
        if str(candidate.get("type") or "") != "rate_limit_event":
            continue
        info = candidate.get("rate_limit_info")
        if isinstance(info, dict):
            return info
    return None


GENERIC_RESULT_DETAIL_KEYS = (
    "error",
    "errors",
    "result",
    "message",
    "detail",
    "details",
    "reason",
    "error_message",
)


def is_generic_result_error_envelope(payload: dict[str, Any]) -> bool:
    """True for a terminal ``result`` error that names no quota detail itself."""

    payload = normalize_provider_stream_event(payload) or payload
    if str(payload.get("type") or "").strip().lower() != "result":
        return False
    if rate_limit_info_payload(payload) is not None:
        return False
    # A result is "reset-less" when it carries no quota horizon of its own and
    # is not an explicit non-quota failure (auth, non-429 status).  The real
    # Claude CLI ending carries api_error=usage_limit_reached / 429 plus human
    # text but no reset, so the preceding trusted rejection supplies it.
    status = payload.get("api_error_status")
    if status not in (None, "", 429, "429"):
        return False
    error_type = str(payload.get("api_error_type") or "").strip().lower()
    if error_type and error_type not in ("rate_limit_error", "usage_limit_reached"):
        return False
    texts: list[str] = []
    for key in GENERIC_RESULT_DETAIL_KEYS + ("api_error",):
        value = payload.get(key)
        if value not in (None, "", [], {}):
            texts.append(value if isinstance(value, str) else json.dumps(value, default=str))
    joined = " ".join(texts)
    if re.search(
        r"\b(?:401|403|unauthori[sz]ed|authenticat\w*|invalid[ _-]?api[ _-]?key|forbidden|credential\w*|login)\b",
        joined,
        re.IGNORECASE,
    ):
        return False
    if rewrite_provider_health._extract_reset_timestamp(joined):
        return False
    return True


def is_rejected_rate_limit_event(payload: dict[str, Any]) -> bool:
    """True when the top-level rate-limit status is ``rejected``.

    Only the envelope's own status decides; a nested window or overage status
    never promotes or demotes the top-level verdict.
    """

    info = rate_limit_info_payload(payload)
    if info is None:
        return False
    return str(info.get("status") or "").strip().lower() == "rejected"


def preceding_rejected_rate_limit_line(
    worker: dict[str, Any], lines: list[str], result_idx: int
) -> str | None:
    """Return the rejected rate-limit event that preceded a generic error result.

    The CLI reports ``resetsAt`` on the structured ``rate_limit_event`` and then
    ends with a generic error ``result``.  Scanning only newest-first loses the
    reset.  The scan stops at an earlier ``result`` so that a prior attempt's
    outcome is never attributed to this one, and it only trusts top-level
    provider stream records of a structured provider stream.
    """

    if not worker_uses_structured_provider_stream(worker):
        return None
    for idx in range(result_idx - 1, -1, -1):
        stripped = lines[idx].strip()
        if not stripped:
            continue
        # Same timestamped-annotation exclusion as detect_worker_failure's scan.
        if '"ts":' in stripped and '"type":' in stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict) or is_captured_orchestrator_record(payload):
            continue
        payload = normalize_provider_stream_event(payload) or payload
        message = payload.get("message")
        role = message.get("role") if isinstance(message, dict) else None
        if payload.get("type") == "user" or role == "user":
            continue
        if str(payload.get("type") or "").strip().lower() == "result":
            return None
        if is_rejected_rate_limit_event(payload):
            return stripped
    return None


def failure_reset_retry_at(failure_kind: str | None, reason: str | None) -> str | None:
    """Reset time carried by a terminal quota reason, lost by the short summary."""

    if not is_terminal_quota_failure_kind(failure_kind) or not reason:
        return None
    return rewrite_provider_health._extract_reset_timestamp(str(reason))


def is_allowed_rate_limit_event(payload: dict[str, Any]) -> bool:
    """True for a quota *notice* the CLI emits while still serving the request.

    The Claude CLI reports quota headroom as ``rate_limit_event`` records whose
    status is ``allowed`` (below threshold) or ``allowed_warning`` (past the
    warning threshold but still served); only ``rejected`` means the request was
    actually throttled. Accepting just ``allowed`` made a live
    ``allowed_warning`` notice match ``WORKER_FAILURE_PATTERNS``, so a healthy
    worker was recorded as failed, classified ``terminal``, and its task
    reassigned away from an owner that never failed.
    """
    info = rate_limit_info_payload(payload)
    if info is None:
        return False
    return str(info.get("status") or "").strip().lower() in NONTHROTTLING_RATE_LIMIT_STATUSES


def is_allowed_rate_limit_line(line: str) -> bool:
    """Raw-line fallback for a nonthrottling rate-limit notice.

    Worker logs can carry a truncated or wrapped stream record that no longer
    parses as JSON. The failure regexes still match its ``rate_limit_event``
    substring, so the same nonterminal notice must be recognised textually.
    A parseable record is decided by its top-level status alone, so a nested
    window or overage status never changes the verdict.
    """
    if not RATE_LIMIT_EVENT_LINE_PATTERN.search(line):
        return False
    try:
        parsed = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        parsed = None
    if isinstance(parsed, dict) and rate_limit_info_payload(parsed) is not None:
        return is_allowed_rate_limit_event(parsed)
    first_status = RATE_LIMIT_FIRST_STATUS_PATTERN.search(line)
    if first_status is None:
        return False
    return bool(NONTHROTTLING_RATE_LIMIT_LINE_PATTERN.fullmatch(first_status.group(0)))


def is_rejected_rate_limit_line(line: str) -> bool:
    """True for a stored rate-limit event whose top-level status is rejected."""
    if not RATE_LIMIT_EVENT_LINE_PATTERN.search(line):
        return False
    try:
        parsed = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        parsed = None
    if isinstance(parsed, dict) and rate_limit_info_payload(parsed) is not None:
        return is_rejected_rate_limit_event(parsed)
    first_status = RATE_LIMIT_FIRST_STATUS_PATTERN.search(line)
    return bool(first_status and first_status.group(1).strip().lower() == "rejected")


def classify_worker_failure(config: dict[str, Any], worker: dict[str, Any], reason: str | None) -> dict[str, Any] | None:
    if not reason:
        return None
    provider = str(worker.get("provider") or worker.get("agent_id") or "").strip().lower()
    normalized = str(reason or "").lower()
    retry = worker_retry_settings(config, worker.get("provider"))
    transient_patterns = [str(pattern).lower() for pattern in retry.get("transient_error_patterns", [])]

    auth_markers = {
        "status: 401",
        "unauthorized",
        "authentication",
        "not authenticated",
        "auth failed",
        "invalid api key",
        "forbidden",
        "permission denied",
    }
    terminal_quota_markers = {
        "status: 402",
        "credit balance is too low",
        "billing_error",
        "hit your limit",
        "hit your usage limit",
        "exhausted your capacity",
        "no quota",
        "you have no quota",
        "quota exceeded",
        "quota_exceeded",
        "quota_reached",
        "exceeded your monthly quota",
        "individual quota reached",
        "free daily quota has been reached",
        "free tier quota exceeded",
        "quota will reset after",
        "terminalquotaerror",
    }
    retryable_capacity_markers = {
        "status: 429",
        "retryablequotaerror",
        "quota_exhausted",
        "resource_exhausted",
        "rate limit",
        "rate limited",
        "no capacity available",
    }
    unknown_critical_markers = {
        "an unexpected critical error occurred",
        "[object object]",
    }

    # A nonthrottling rate-limit notice can still reach a stored last_error via an
    # older worker record or an operator-supplied reason. It never denotes a
    # failed request, so it must stay nonterminal and redispatchable rather than
    # pausing the provider or reassigning the task.
    if is_allowed_rate_limit_line(str(reason or "")):
        return {"kind": "transient", "transient": True, "label": "allowed rate-limit notice"}
    if is_rejected_rate_limit_line(str(reason or "")):
        return {"kind": "quota_terminal", "transient": False, "label": "quota terminal"}
    if is_github_cli_auth_failure(reason):
        return {"kind": "tool_auth", "transient": False, "label": "tool auth"}
    if re.search(r"\b(?:you(?:'ve| have)\s+)?hit your(?:\s+\w+){0,3}\s+limit\b", normalized):
        return {"kind": "quota_terminal", "transient": False, "label": "quota terminal"}
    if any(marker in normalized for marker in terminal_quota_markers):
        return {"kind": "quota_terminal", "transient": False, "label": "quota terminal"}
    if any(marker in normalized for marker in retryable_capacity_markers):
        return {"kind": "capacity_retryable", "transient": True, "label": "capacity/429"}
    if any(marker in normalized for marker in auth_markers):
        return {"kind": "auth", "transient": False, "label": "auth"}
    if provider.startswith("gemini") and any(marker in normalized for marker in unknown_critical_markers):
        return {"kind": "unknown_critical", "transient": False, "label": "unknown critical error"}
    if any(pattern in normalized for pattern in transient_patterns):
        return {"kind": "transient", "transient": True, "label": "transient"}
    if any(marker in normalized for marker in unknown_critical_markers):
        return {"kind": "unknown_critical", "transient": False, "label": "unknown critical error"}
    return {"kind": "terminal", "transient": False, "label": "terminal"}


_parse_iso_utc = parse_runtime_timestamp


def _isoformat_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def worker_runtime_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("worker_runtime")
    settings = dict(raw if isinstance(raw, dict) else {})
    supervisor_settings = config.get("supervisor", {}) if isinstance(config.get("supervisor"), dict) else {}
    settings.setdefault("worker_lease_seconds", supervisor_settings.get("worker_lease_seconds", 1800))
    settings.setdefault("queue_lease_seconds", supervisor_settings.get("queue_lease_seconds", 1800))
    settings.setdefault("heartbeat_stale_seconds", supervisor_settings.get("heartbeat_stale_seconds", 300))
    settings.setdefault("heartbeat_grace_seconds", supervisor_settings.get("heartbeat_grace_seconds", 60))
    settings.setdefault(
        "work_progress_stale_seconds",
        supervisor_settings.get(
            "work_progress_stale_seconds",
            int(settings.get("heartbeat_stale_seconds", 300))
            + int(settings.get("heartbeat_grace_seconds", 60)),
        ),
    )
    settings.setdefault("runner_heartbeat_interval_seconds", 15)
    return settings


WORKER_RUNTIME_METRIC_COUNTERS = (
    "workers_started",
    "queue_leases_started",
    "marker_updates",
    "lease_refreshes",
    "missing_process_workers_reconciled",
    "missing_process_workers_reassigned",
    "missing_process_recoveries_pending",
    "missing_process_tasks_held",
    "missing_process_workers_superseded",
    "expired_lease_workers_reconciled",
    "expired_lease_workers_reassigned",
    "expired_lease_recoveries_pending",
    "expired_lease_tasks_held",
    "expired_lease_workers_superseded",
    "started_queue_records_requeued",
    "started_queue_records_failed",
    "stale_queue_records_completed",
    "capacity_pending_queue_events",
)


def worker_runtime_metrics_bucket(state: dict[str, Any]) -> dict[str, Any]:
    bucket = state.setdefault("worker_runtime_metrics", {})
    bucket.setdefault("version", 1)
    bucket.setdefault("updated_at", None)
    totals = bucket.setdefault("totals", {})
    for key in WORKER_RUNTIME_METRIC_COUNTERS:
        totals.setdefault(key, 0)
    bucket.setdefault("last_measurements", {})
    return bucket


def positive_runtime_counts(counts: dict[str, Any]) -> dict[str, int]:
    positive: dict[str, int] = {}
    for key, value in counts.items():
        try:
            amount = int(value)
        except (TypeError, ValueError):
            continue
        if amount > 0:
            positive[key] = amount
    return positive


def record_worker_runtime_measurement(
    config: dict[str, Any],
    state: dict[str, Any],
    measurement: str,
    counts: dict[str, Any],
    *,
    details: dict[str, Any] | None = None,
    emit_activity: bool = True,
) -> bool:
    positive = positive_runtime_counts(counts)
    if not positive and not details:
        return False
    now = utc_now()
    bucket = worker_runtime_metrics_bucket(state)
    totals = bucket.setdefault("totals", {})
    for key, amount in positive.items():
        totals[key] = int(totals.get(key, 0) or 0) + amount
    bucket["updated_at"] = now
    bucket.setdefault("last_measurements", {})[measurement] = {
        "at": now,
        "counts": positive,
        "details": details or {},
    }
    if emit_activity and positive:
        try:
            write_activity_log(
                config,
                {
                    "type": "worker_runtime_metrics",
                    "measurement": measurement,
                    "message": f"Worker runtime measurement {measurement}: {positive}",
                    "counts": positive,
                    "details": details or {},
                },
            )
        except KeyError:
            pass
    return True


def worker_lease_expiry(config: dict[str, Any], now: datetime | None = None) -> str:
    settings = worker_runtime_settings(config)
    now_dt = now or datetime.now(timezone.utc)
    return _isoformat_utc(now_dt + timedelta(seconds=max(60, int(settings.get("worker_lease_seconds", 1800)))))


def queue_lease_expiry(config: dict[str, Any], now: datetime | None = None) -> str:
    settings = worker_runtime_settings(config)
    now_dt = now or datetime.now(timezone.utc)
    return _isoformat_utc(now_dt + timedelta(seconds=max(60, int(settings.get("queue_lease_seconds", 1800)))))


def refresh_worker_lease(config: dict[str, Any], worker: dict[str, Any], now: datetime | None = None) -> None:
    now_dt = now or datetime.now(timezone.utc)
    worker.setdefault("lease_acquired_at", _isoformat_utc(now_dt))
    worker["lease_expires_at"] = worker_lease_expiry(config, now_dt)


def _load_runtime_marker(path_value: Any) -> dict[str, Any] | None:
    if not path_value:
        return None
    path = Path(str(path_value))
    if not path.exists():
        return None
    try:
        payload = load_json(path, default={}) or {}
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def update_worker_runtime_markers(worker: dict[str, Any]) -> bool:
    metadata = worker.setdefault("metadata", {}) if isinstance(worker.get("metadata"), dict) else {}
    heartbeat_path = worker.get("heartbeat_path") or metadata.get("heartbeat_path")
    status_path = worker.get("runner_status_path") or metadata.get("runner_status_path")
    changed = False
    status_payload = _load_runtime_marker(status_path)
    heartbeat_payload = _load_runtime_marker(heartbeat_path)
    for payload in (status_payload, heartbeat_payload):
        if not payload:
            continue
        heartbeat_at = str(payload.get("last_heartbeat_at") or payload.get("updated_at") or "").strip()
        if heartbeat_at and heartbeat_at > str(worker.get("last_heartbeat_at") or ""):
            worker["last_heartbeat_at"] = heartbeat_at
            changed = True
        child_pid = payload.get("child_pid")
        if child_pid and worker.get("child_pid") != child_pid:
            worker["child_pid"] = child_pid
            changed = True
    if status_payload:
        runner_status = str(status_payload.get("status") or "").strip()
        if runner_status and worker.get("runner_status") != runner_status:
            worker["runner_status"] = runner_status
            changed = True
        if status_payload.get("finished_at") and worker.get("runner_finished_at") != status_payload.get("finished_at"):
            worker["runner_finished_at"] = status_payload.get("finished_at")
            changed = True
        if "exit_code" in status_payload and worker.get("exit_code") != status_payload.get("exit_code"):
            worker["exit_code"] = status_payload.get("exit_code")
            changed = True
        if status_payload.get("signal") and worker.get("runner_signal") != status_payload.get("signal"):
            worker["runner_signal"] = status_payload.get("signal")
            changed = True
    return changed


def worker_runner_succeeded(worker: dict[str, Any]) -> bool:
    runner_status = str(worker.get("runner_status") or "").strip().lower()
    if runner_status not in {"completed", "success", "succeeded"}:
        return False
    try:
        exit_code = int(worker.get("exit_code", 0))
    except (TypeError, ValueError):
        return False
    return exit_code == 0 and not worker.get("runner_signal")


def worker_dispatch_responsibility(worker: Mapping[str, Any]) -> str | None:
    """Return the task lane that was assigned to this worker run.

    The dispatch reason is captured with the worker request and is therefore
    stable even after the task has advanced to its next lifecycle phase.
    """

    dispatch_reason = str(
        (worker.get("request_snapshot") or {}).get("reason") or ""
    ).strip()
    if dispatch_reason == REASON_REVIEW_READY:
        return "reviewer"
    if dispatch_reason in {
        REASON_OWNED_READY,
        REASON_OWNED_IN_PROGRESS,
        REASON_OWNED_FINALIZE,
    }:
        return "owner"
    return None


def task_current_dispatch_responsibility(
    config: dict[str, Any], task: Mapping[str, Any]
) -> str | None:
    """Return the lane currently responsible for an open task lifecycle phase."""

    settings = ready_dispatch_settings(config)
    task_status = str(task.get("status") or "").strip().lower()
    if task_status in normalized_status_set(settings.get("review_statuses"), ["review"]):
        return "reviewer"
    if task_status in (
        normalized_status_set(settings.get("owned_statuses"), ["todo", "in_progress"])
        | normalized_status_set(settings.get("finalize_statuses"), ["review_approved"])
    ):
        return "owner"
    return None


def worker_completed_after_responsibility_transition(
    config: dict[str, Any],
    worker: Mapping[str, Any],
    task: Mapping[str, Any] | None,
    *,
    activity_events: list[dict[str, Any]] | None = None,
) -> bool:
    """Whether a successful exited worker already handed responsibility onward.

    This is intentionally narrower than a task completion proof.  It does
    not approve product delivery.  It only prevents a dead worker that
    reported success from creating a lost-lease recovery fence after
    canonical task state has already moved to another lane (or a terminal
    state).

    A validated ``RESPONSIBILITY_TRANSFER_EVENT_TYPES`` event bound to this
    exact worker process must exist and independently pass
    ``canonical_worker_terminal_status``'s exact-event proof (self-consistent
    event_id, authenticated actor, matching generation/pending-intent binding
    for a reopen, and no pending review-decision fence).  Unknown or absent
    evidence fails closed to strict recovery.
    """

    if not isinstance(task, Mapping) or not worker_runner_succeeded(dict(worker)):
        return False
    dispatched_role = worker_dispatch_responsibility(worker)
    if dispatched_role is None:
        return False
    if task_current_dispatch_responsibility(config, task) == dispatched_role:
        return False
    candidate_event = _latest_task_governance_event(
        worker,
        activity_events,
        event_types=GOVERNANCE_TRANSITION_EVENT_TYPES,
    )
    if candidate_event is None or str(candidate_event.get("type") or "") not in RESPONSIBILITY_TRANSFER_EVENT_TYPES:
        return False
    if not status_event_matches_worker_process(candidate_event, worker):
        return False
    return (
        canonical_worker_terminal_status(
            config,
            worker,
            task,
            activity_events=activity_events,
        )
        is not None
    )


def complete_worker_after_responsibility_transition(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    message: str,
    last_event_at: str | None = None,
    governance_activity_events: list[dict[str, Any]] | None = None,
) -> bool:
    """Close a successful run whose canonical responsibility already moved."""

    return _revalidate_and_commit_worker_terminal_status(
        config,
        state,
        worker,
        message=message,
        last_event_at=last_event_at,
        governance_activity_events=governance_activity_events,
    )


def worker_heartbeat_is_stale(config: dict[str, Any], worker: dict[str, Any], now: datetime | None = None) -> bool:
    settings = worker_runtime_settings(config)
    heartbeat_dt = _parse_iso_utc(str(worker.get("last_heartbeat_at") or ""))
    if heartbeat_dt is None:
        return True
    now_dt = now or datetime.now(timezone.utc)
    stale_after = int(settings.get("heartbeat_stale_seconds", 300)) + int(settings.get("heartbeat_grace_seconds", 60))
    return (now_dt - heartbeat_dt.astimezone(timezone.utc)).total_seconds() > max(60, stale_after)


def worker_lease_requires_work_progress(config: dict[str, Any]) -> bool:
    supervisor_settings = config.get("supervisor", {}) if isinstance(config.get("supervisor"), dict) else {}
    return bool(supervisor_settings.get("lease_requires_work_progress", True))


def worker_provider_print_timeout_seconds(
    config: dict[str, Any], worker: Mapping[str, Any]
) -> float | None:
    """Return the bounded CLI runtime for a provider, if it declares one.

    Active subprocess CPU/I/O is only safe as a lease-progress fallback when
    the worker has an independently enforced provider deadline.  Keeping this
    bound derived from the adapter's ``print_timeout`` makes the provider
    configuration the single source of truth instead of introducing another
    timeout that can drift from the launched command.
    """

    provider = str(worker.get("provider") or "").strip()
    providers = config.get("providers")
    provider_config = providers.get(provider) if isinstance(providers, dict) else None
    adapter_config = (
        provider_config.get("antigravity")
        if isinstance(provider_config, dict)
        else None
    )
    raw_timeout = (
        str(adapter_config.get("print_timeout") or "").strip().lower()
        if isinstance(adapter_config, dict)
        else ""
    )
    match = re.fullmatch(r"(?P<value>\d+(?:\.\d+)?)(?P<unit>[smhd])", raw_timeout)
    if match is None:
        return None
    multipliers = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    seconds = float(match.group("value")) * multipliers[match.group("unit")]
    return seconds if seconds > 0 else None


def worker_meaningful_progress_is_fresh(
    config: dict[str, Any], worker: Mapping[str, Any], now: datetime
) -> bool:
    settings = worker_runtime_settings(config)
    latest_progress = _parse_iso_utc(str(worker.get("last_work_progress_at") or ""))
    if latest_progress is None:
        latest_progress = _parse_iso_utc(
            str(worker.get("lease_acquired_at") or worker.get("started_at") or "")
        )
    if latest_progress is None:
        return False
    return rewrite_worker_lifecycle.lease_progress_is_fresh(
        last_progress_epoch=latest_progress.timestamp(),
        now_epoch=now.timestamp(),
        stall_seconds=float(settings.get("work_progress_stale_seconds", 360)),
    )


def worker_active_process_lease_deadline(
    config: dict[str, Any], worker: Mapping[str, Any]
) -> datetime | None:
    timeout_seconds = worker_provider_print_timeout_seconds(config, worker)
    started_at = _parse_iso_utc(
        str(worker.get("lease_acquired_at") or worker.get("started_at") or "")
    )
    if timeout_seconds is None or started_at is None:
        return None
    return started_at + timedelta(seconds=timeout_seconds)


def worker_active_process_lease_is_fresh(
    config: dict[str, Any], worker: Mapping[str, Any], now: datetime
) -> bool:
    """Allow a bounded active child process to keep a healthy lease alive.

    Provider output and commits are still the preferred progress signals.  A
    quiet test process can use this fallback only while its process tree keeps
    advancing, its provider is quiet, it has a configured hard timeout, and
    that deadline has not passed.  A provider without a timeout never receives
    this grace.  Provider output that continues without durable work is an
    active agent loop, not a quiet foreground validation command.
    """

    deadline = worker_active_process_lease_deadline(config, worker)
    if deadline is None or now >= deadline:
        return False
    last_activity = _parse_iso_utc(str(worker.get("last_active_process_at") or ""))
    if last_activity is None:
        return False
    settings = worker_runtime_settings(config)
    last_provider_event = _parse_iso_utc(str(worker.get("last_event_at") or ""))
    if last_provider_event is not None and rewrite_worker_lifecycle.lease_progress_is_fresh(
        last_progress_epoch=last_provider_event.timestamp(),
        now_epoch=now.timestamp(),
        stall_seconds=float(settings.get("work_progress_stale_seconds", 360)),
    ):
        return False
    return rewrite_worker_lifecycle.lease_progress_is_fresh(
        last_progress_epoch=last_activity.timestamp(),
        now_epoch=now.timestamp(),
        stall_seconds=float(settings.get("work_progress_stale_seconds", 360)),
    )


def worker_lease_progress_is_fresh(
    config: dict[str, Any],
    worker: dict[str, Any],
    now: datetime | None = None,
) -> bool:
    settings = worker_runtime_settings(config)
    now_dt = now or datetime.now(timezone.utc)
    # A worker legitimately blocked on an unresolved tool-use approval has no
    # observable progress signal by design for as long as the approval stays
    # open (up to the provider's approval_wait_seconds, commonly much longer
    # than work_progress_stale_seconds). Reclaiming its lease as "stuck" here
    # kills a healthy, correctly-waiting process and surfaces as "Approval
    # state disappeared before the worker could resume" on the next
    # reconciliation tick. Heartbeat freshness (checked separately by the
    # caller) still catches a genuinely hung process in this state; only the
    # work-progress dimension is exempted.
    if str(worker.get("status") or "") in {"waiting_approval", "suspended_approval"}:
        return True
    if worker_meaningful_progress_is_fresh(config, worker, now_dt):
        return True
    return worker_active_process_lease_is_fresh(config, worker, now_dt)


def worker_lease_can_renew(
    config: dict[str, Any],
    worker: dict[str, Any],
    now: datetime | None = None,
) -> bool:
    now_dt = now or datetime.now(timezone.utc)
    if worker_heartbeat_is_stale(config, worker, now_dt):
        return False
    return not worker_lease_requires_work_progress(config) or worker_lease_progress_is_fresh(
        config,
        worker,
        now_dt,
    )


def worker_lease_is_expired(config: dict[str, Any], worker: dict[str, Any], now: datetime | None = None) -> bool:
    lease_expires_at = _parse_iso_utc(str(worker.get("lease_expires_at") or ""))
    if lease_expires_at is None:
        return False
    now_dt = now or datetime.now(timezone.utc)
    # Do not wait for a previously renewed short lease to elapse after the
    # provider deadline.  This is the hard stop that prevents active CPU/I/O
    # alone from keeping a wedged provider process alive indefinitely.
    deadline = worker_active_process_lease_deadline(config, worker)
    if (
        deadline is not None
        and now_dt >= deadline
        and not worker_meaningful_progress_is_fresh(config, worker, now_dt)
    ):
        return True
    return now_dt > lease_expires_at.astimezone(timezone.utc) and not worker_lease_can_renew(
        config,
        worker,
        now_dt,
    )


def worker_lease_status_description(config: dict[str, Any], worker: dict[str, Any], now: datetime | None = None) -> str:
    """Return explicit lease state description: healthy_long_finalize, healthy_running, stuck_lease, or expired."""
    now_dt = now or datetime.now(timezone.utc)
    req_snap = worker.get("request_snapshot")
    reason = str((req_snap if isinstance(req_snap, dict) else {}).get("reason") or "")
    is_finalize_or_review = reason in {"owned_finalize_dispatch", "review_ready_dispatch"}
    if worker_lease_is_expired(config, worker, now_dt):
        return "expired"
    if worker_heartbeat_is_stale(config, worker, now_dt) or (
        worker_lease_requires_work_progress(config) and not worker_lease_progress_is_fresh(config, worker, now_dt)
    ):
        return "stuck_lease"
    if is_finalize_or_review:
        return "healthy_long_finalize" if reason == "owned_finalize_dispatch" else "healthy_long_review"
    return "healthy_running"



def normalize_runtime_delivery_health(state: dict[str, Any]) -> bool:
    """Ensure the V2 delivery-health snapshot has its canonical shape."""

    changed = False
    normalized = runtime_delivery_health(state)
    if state.get("delivery_health") != normalized:
        state["delivery_health"] = normalized
        changed = True
    return changed




def is_terminal_quota_failure_kind(kind: str | None) -> bool:
    return str(kind or "").strip().lower() == "quota_terminal"


def maybe_rotate_provider_model(
    config: dict[str, Any],
    state: dict[str, Any],
    provider: str | None,
    failure_kind: str | None,
    reason: str | None,
    *,
    now: datetime | None = None,
) -> str:
    """Rotate a model-rotation provider off its exhausted model instead of pausing.

    Returns one of:
      - ``"disabled"``   -> provider has no model rotation; use the normal path.
      - ``"ineligible"`` -> failure is not a model-exhaustion kind (e.g. auth); normal path.
      - ``"rotated"``    -> the exhausted model was cooled and another model is still
                            available; the caller should re-dispatch on the SAME provider
                            (the adapter will pick the alternate model) and skip the
                            dispatch pause / cross-provider reassignment.
      - ``"exhausted"``  -> every rotation model is now cooling; the caller should apply
                            the normal dispatch pause / reassignment.
    """
    provider_id = normalize_agent_id(provider or "")
    if not provider_id or not model_rotation.rotation_enabled(config, provider_id):
        return "disabled"
    if str(failure_kind or "").strip().lower() not in model_rotation.ROTATION_ELIGIBLE_FAILURE_KINDS:
        return "ineligible"
    now = now or datetime.now(timezone.utc)
    slot = model_rotation.active_slot(config, provider_id, now=now)
    if slot is None:
        return "exhausted"
    cooled_until = model_rotation.cool_slot(config, provider_id, slot, now=now)
    next_slot = model_rotation.active_slot(config, provider_id, now=now)
    outcome = "rotated" if next_slot is not None else "exhausted"
    write_activity_log(
        config,
        {
            "type": "provider_model_rotated" if outcome == "rotated" else "provider_model_exhausted",
            "provider": provider_id,
            "cooled_slot": slot,
            "cooled_until": cooled_until,
            "next_slot": next_slot,
            "message": (
                f"Rotated {provider_id} off its {slot} model until {cooled_until}; "
                f"switching to the {next_slot} model."
                if outcome == "rotated"
                else (
                    f"All rotation models for {provider_id} are cooling "
                    f"(last cooled {slot} until {cooled_until}); pausing dispatch."
                )
            ),
        },
    )
    return outcome


def record_delivery_health_for_reaped_worker(
    config: dict[str, Any], state: dict[str, Any], worker: dict[str, Any]
) -> str | None:
    """Preserve a detected terminal failure from a reaped worker log.

    Lease reaping is only evidence collection.  It feeds the same delivery
    health document as an ordinary worker exit; it does not own a second
    provider-pause or reassignment path.
    """
    if worker_was_terminated_by_sigterm(worker):
        return None
    detected_reason = detect_worker_failure(worker)
    if not detected_reason:
        return None
    pause_kind = str(
        classify_worker_failure(config, worker, detected_reason).get("kind") or ""
    )
    if pause_kind not in {"auth", "quota_terminal", "capacity", "capacity_retryable"}:
        return None
    write_failure_evidence(
        config, worker=worker, reason=detected_reason, failure_kind=pause_kind
    )
    record_delivery_health_failure(
        config,
        state,
        agent_id=str(worker.get("agent_id") or ""),
        failure_kind=pause_kind,
        detail=detected_reason,
    )
    return detected_reason


def worker_retry_settings(config: dict[str, Any], provider: str | None) -> dict[str, Any]:
    retry = dict(config.get("worker_retry", {}) or {})
    if provider:
        retry.update((config.get("providers", {}).get(provider, {}).get("retry", {}) or {}))
    retry.setdefault("enabled", True)
    retry.setdefault("max_attempts", 5)
    retry.setdefault("backoff_schedule_seconds", [5, 15, 30, 60, 120])
    retry.setdefault("jitter_seconds", 3)
    retry.setdefault(
        "transient_error_patterns",
        [
            "429",
            "resource_exhausted",
            "rate limit",
            "rate limited",
            "timed out",
            "etimedout",
            "econnreset",
            "temporarily unavailable",
            "try again later",
            "server overloaded",
            "deadline exceeded",
        ],
    )
    return retry


def worker_reassignment_settings(config: dict[str, Any]) -> dict[str, Any]:
    settings = dict(config.get("worker_reassignment", {}) or {})
    settings.setdefault("enabled", False)
    settings.setdefault("max_reassignments_per_cycle", 4)
    settings.setdefault("owner_fallbacks", {})
    settings.setdefault("reviewer_fallbacks", {})
    return settings


def review_only_agent_keys(config: dict[str, Any]) -> set[str]:
    """Casefolded agents that may review but never own execution work."""
    names = worker_reassignment_settings(config).get("review_only_agents") or []
    return {canonical_agent_name(config, str(name)).casefold() for name in names}


def load_balance_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only policy for saturated- or transiently-blocked-lane reassignment.

    Off by default. Every other automatic owner reassignment in this file
    fires only when the incumbent is durably unavailable (see
    ``assignment_terminal_unavailability``); it never fires because the
    incumbent's lane is simply full while healthy, or merely between health
    probes. That leaves either a full, busy, perfectly healthy lane, or one
    stuck on a stale/expired probe with zero active workers, owning
    not-yet-started work while a less-loaded fallback sits idle -- see
    ``assignment_saturated_recoverable`` and
    ``assignment_transiently_blocked_recoverable``, which this settles.
    ``min_saturated_seconds`` gates both signals identically: most transient
    blocks self-heal within one probe cycle, so acting on either signal too
    quickly would churn ownership for something that was about to recover.
    """

    raw = config.get("worker_reassignment")
    raw = raw.get("load_balance") if isinstance(raw, Mapping) else None
    raw = raw if isinstance(raw, Mapping) else {}

    def non_negative(name: str, default: int) -> int:
        try:
            return max(0, int(raw.get(name, default)))
        except (TypeError, ValueError):
            return default

    return {
        "enabled": bool(raw.get("enabled", False)),
        "min_saturated_seconds": non_negative("min_saturated_seconds", 900),
    }


def failure_loop_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only policy for the repeated-failure auto-governance loop.

    Off by default. When a task fails ``max_failures_in_window`` times
    within ``window_seconds`` under its current owner, it is auto-reassigned
    to the next configured ``owner_fallbacks`` candidate -- same governed
    pipeline as ``assignment_saturated_recoverable`` -- up to
    ``max_auto_reassignments`` times. If it keeps failing at that rate even
    after exhausting those attempts, it is put on an explicit Human/Ops hold
    instead of being bounced between agents forever: auto-remediation gets a
    bounded number of tries, then escalates rather than spinning silently.
    See ``reconcile_failure_loops``.
    """

    raw = config.get("worker_reassignment")
    raw = raw.get("failure_loop") if isinstance(raw, Mapping) else None
    raw = raw if isinstance(raw, Mapping) else {}

    def positive(name: str, default: int) -> int:
        try:
            return max(1, int(raw.get(name, default)))
        except (TypeError, ValueError):
            return default

    return {
        "enabled": bool(raw.get("enabled", False)),
        "max_failures_in_window": positive("max_failures_in_window", 3),
        "window_seconds": positive("window_seconds", 3600),
        "max_auto_reassignments": positive("max_auto_reassignments", 1),
    }


def normalized_mapping_values(mapping: dict[str, Any], key: str) -> list[str]:
    target = (key or "").strip().casefold()
    for candidate_key, values in mapping.items():
        if str(candidate_key).strip().casefold() != target:
            continue
        return [str(value).strip() for value in list(values or []) if str(value).strip()]
    return []


def known_agent_display_names(config: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for agent_id, agent in (config.get("agents", {}) or {}).items():
        if agent_is_dispatch_slot(agent):
            continue
        display_name = str(agent.get("display_name") or agent.get("name") or agent_id).strip()
        if not display_name or "legacy alias" in display_name.lower():
            continue
        names.add(display_name)
    return names



def agent_is_known(config: dict[str, Any], agent_name: str | None) -> bool:
    """True if the name maps to an agent in the roster (display name or id).

    A task owner/reviewer that is not in the roster is a stale historical
    assignment. It can never run, so it must be treated as unable-to-take and
    reassigned.
    """
    name = str(agent_name or "").strip()
    if not name:
        return False
    if name in known_agent_display_names(config):
        return True
    agent_id = normalize_agent_id(name)
    return bool(agent_id and agent_id in (config.get("agents", {}) or {}))


def review_only_owner_block(
    config: dict[str, Any], task: dict[str, Any], agent: str
) -> dict[str, Any] | None:
    """Reject owner-lane dispatch to a review-only agent; reviews pass through."""
    key = canonical_agent_name(config, agent).casefold()
    owner = canonical_agent_name(config, str(task.get("owner") or "")).casefold()
    if key == owner and key in review_only_agent_keys(config):
        return {"eligible": False, "first_blocking_gate": "review_only",
                "block_reason": "Review-only agents are never dispatched for owner work"}
    return None


def reassignment_candidate_order(
    config: dict[str, Any],
    mapping: dict[str, Any],
    *,
    roots: list[str],
    exclude: set[str] | None = None,
) -> list[str]:
    """Return only the configured, cycle-safe fallback allow-list.

    Assignment recovery may change responsibility but not task scope.  The
    configured graph therefore defines the complete set of permitted targets;
    a healthy but unrelated roster lane is not an implicit fallback.
    """

    excluded = {
        canonical_agent_name(config, name).casefold()
        for name in (exclude or set())
        if canonical_agent_name(config, name)
    }
    ordered: list[str] = []
    seen: set[str] = set(excluded)
    configured = bounded_fallback_candidates(config, mapping, roots=roots)
    for raw_name in configured:
        name = canonical_agent_name(config, raw_name)
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        ordered.append(name)
    return ordered


EXPLICIT_HUMAN_REVIEWER = "Human/Ops"


def reviewer_is_explicit_human_gate(reviewer: str | None) -> bool:
    """Return whether the canonical task explicitly requires Human/Ops review.

    Human/Ops is a governance actor, not an auto-worker lane. Availability
    planning must therefore preserve this reviewer even when ordinary worker
    eligibility checks correctly report that it cannot be dispatched.
    """

    return str(reviewer or "").strip().casefold() == EXPLICIT_HUMAN_REVIEWER.casefold()


def agent_can_take_task(
    config: dict[str, Any],
    agent_name: str | None,
    task: dict[str, Any] | None,
    *,
    state: dict[str, Any] | None = None,
) -> bool:
    name = str(agent_name or "").strip()
    if not name:
        return False
    if agent_dispatch_capacity(config, normalize_agent_id(name)) == 0:
        return False
    if not agent_is_known(config, name):
        return False
    if state is not None:
        health = runtime_delivery_health(state)
        lane = delivery_lane_for_agent(config, normalize_agent_id(name))
        healthy_endpoint = any(
            rewrite_provider_health.endpoint_health_entry(health, endpoint.endpoint_id).get("state")
            == rewrite_provider_health.DeliveryHealthState.HEALTHY.value
            and rewrite_provider_health.account_health_entry(health, endpoint.account_id).get("state")
            == rewrite_provider_health.DeliveryHealthState.HEALTHY.value
            for endpoint in lane.endpoints
        )
        if not healthy_endpoint:
            return False
    return True


def bounded_fallback_candidates(
    config: dict[str, Any],
    mapping: dict[str, Any],
    *,
    roots: list[str],
) -> list[str]:
    """Return a deterministic, cycle-safe breadth-first fallback order.

    Direct configured fallbacks retain their declared order and every discovered
    candidate may contribute its own configured fallbacks. A case-insensitive
    seen set bounds traversal by the finite configured/roster names even when
    mappings contain cycles such as Codex -> Codex2 -> Codex.
    """

    queue: list[str] = []
    seen: set[str] = set()

    def enqueue(raw_name: str | None) -> None:
        name = canonical_agent_name(config, raw_name)
        key = name.casefold()
        if not name or key in seen:
            return
        seen.add(key)
        queue.append(name)

    for root in roots:
        for candidate in normalized_mapping_values(mapping, root):
            enqueue(candidate)

    ordered: list[str] = []
    cursor = 0
    while cursor < len(queue):
        candidate = queue[cursor]
        cursor += 1
        ordered.append(candidate)
        for child in normalized_mapping_values(mapping, candidate):
            enqueue(child)
    return ordered


def reviewer_fallback_search_order(
    config: dict[str, Any],
    settings: dict[str, Any],
    *,
    reviewer: str,
    owner: str,
    candidate_owner: str,
) -> list[str]:
    """Reviewer fallback chain :func:`plan_task_assignment_pair` walks for an
    owner reassignment, past its fixed seed (the incumbent reviewer).

    Single definition shared with :func:`unavailable_assignment_fallback_refresh_targets`.
    A second, hand-maintained copy of this traversal previously covered only
    owner-side fallbacks when requesting live health refreshes, so a reviewer
    whose cached health had gone stale (no dispatch had touched it recently)
    was never re-probed and silently starved every owner reassignment attempt
    that needed it -- diagnosed 2026-08-17 on AGORA-HOSTED-SERVICE-PROOF-20260815
    after Codex2 hit a durable quota_terminal state: the planner correctly
    found Codex as a viable new owner but could never pair it with a reviewer
    because Claude's (and then Claude2's) health had never been refreshed.
    """

    reviewer_mapping = settings.get("reviewer_fallbacks", {}) or {}
    # Implementation eligibility does not grant reviewer eligibility.
    return bounded_fallback_candidates(
        config,
        reviewer_mapping,
        roots=[name for name in (reviewer, owner, candidate_owner) if name],
    )


def order_reviewers_cross_family_first(
    config: dict[str, Any],
    candidate_owner: str,
    reviewer_order: list[str],
) -> list[str]:
    """Stable-partition reviewers: other model families before the owner's own.

    Same-family reviewers remain last in the search; the planner separately
    requires terminal unavailability of every other family's configured lanes.
    """

    owner_family = agent_family(candidate_owner)
    if owner_family is None:
        return list(reviewer_order)
    other: list[str] = []
    same: list[str] = []
    for name in reviewer_order:
        canonical = canonical_agent_name(config, name)
        (same if agent_family(canonical) == owner_family else other).append(name)
    return other + same


def plan_task_assignment_pair(
    config: dict[str, Any],
    task: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    fixed_owner: str | None = None,
    owner_candidates: list[str] | None = None,
    preferred_reviewers: list[str] | None = None,
    allowed_reviewers: list[str] | None = None,
    excluded_reviewers: set[str] | None = None,
    preserve_in_progress_incumbents: bool = False,
    require_owner_ready: bool = True,
    require_reviewer_ready: bool = True,
) -> tuple[str, str] | None:
    """Plan one viable, independent owner/reviewer pair before mutation.

    The search considers a candidate owner together with its reviewer options;
    it never rejects an otherwise viable owner merely because that agent is the
    incumbent reviewer. Same-family review requires durable terminal evidence,
    without merging distinct agent identities or account/quota groups.
    """

    owner = canonical_agent_name(config, str(task.get("owner") or ""))
    reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))
    explicit_human_reviewer = reviewer_is_explicit_human_gate(reviewer)
    task_status = str(task.get("status") or "").strip().lower()
    allowed_reviewer_keys = (
        {
            canonical_agent_name(config, name).casefold()
            for name in allowed_reviewers
            if canonical_agent_name(config, name)
        }
        if allowed_reviewers is not None
        else None
    )
    excluded_reviewer_keys = {
        canonical_agent_name(config, name).casefold()
        for name in (excluded_reviewers or set())
        if canonical_agent_name(config, name)
    }

    settings = worker_reassignment_settings(config)
    owner_mapping = settings.get("owner_fallbacks", {}) or {}
    if fixed_owner is not None:
        owner_order = [canonical_agent_name(config, fixed_owner)]
    elif owner_candidates is not None:
        owner_order = [canonical_agent_name(config, name) for name in owner_candidates]
    else:
        owner_fallbacks = reassignment_candidate_order(
            config,
            owner_mapping,
            roots=[owner] if owner else [],
            exclude={owner} if owner else set(),
        )
        owner_order = ([owner] if owner else []) + owner_fallbacks
    if fixed_owner is None:
        owner_order = [n for n in owner_order
                       if canonical_agent_name(config, n).casefold() not in review_only_agent_keys(config)]

    seen_owners: set[str] = set()
    for candidate_owner in owner_order:
        candidate_owner = canonical_agent_name(config, candidate_owner)
        owner_key = candidate_owner.casefold()
        if not candidate_owner or owner_key in seen_owners:
            continue
        seen_owners.add(owner_key)
        incumbent_owner = fixed_owner is None and owner_key == owner.casefold()
        owner_state = (
            None
            if incumbent_owner and preserve_in_progress_incumbents and task_status == "in_progress"
            else state
        )
        if require_owner_ready and not agent_can_take_task(
            config, candidate_owner, task, state=owner_state
        ):
            continue

        if explicit_human_reviewer:
            # An explicit human gate is not a fallback candidate. Keep it as
            # the only reviewer while owner/helper recovery searches for a
            # viable auto-worker; incompatible constraints fail closed below.
            reviewer_order = [reviewer]
        else:
            reviewer_order = list(preferred_reviewers or ([reviewer] if reviewer else []))
            reviewer_order.extend(
                reviewer_fallback_search_order(
                    config,
                    settings,
                    reviewer=reviewer,
                    owner=owner,
                    candidate_owner=candidate_owner,
                )
            )
        if not explicit_human_reviewer:
            reviewer_order = order_reviewers_cross_family_first(
                config, candidate_owner, reviewer_order
            )
        seen_reviewers: set[str] = set()
        for candidate_reviewer in reviewer_order:
            candidate_reviewer = canonical_agent_name(config, candidate_reviewer)
            reviewer_key = candidate_reviewer.casefold()
            if (
                not candidate_reviewer
                or reviewer_key in seen_reviewers
                or reviewer_key == owner_key
                or reviewer_key in excluded_reviewer_keys
                or (
                    allowed_reviewer_keys is not None
                    and reviewer_key not in allowed_reviewer_keys
                )
            ):
                continue
            seen_reviewers.add(reviewer_key)
            if (
                agent_family(candidate_owner) is not None
                and agent_family(candidate_owner) == agent_family(candidate_reviewer)
                and not other_review_families_terminal(config, state, candidate_owner)
            ):
                continue
            incumbent_reviewer = reviewer_key == reviewer.casefold()
            reviewer_state = (
                None
                if incumbent_reviewer and preserve_in_progress_incumbents and task_status == "in_progress"
                else state
            )
            if (
                not require_reviewer_ready
                or reviewer_is_explicit_human_gate(candidate_reviewer)
                or agent_can_take_task(
                    config,
                    candidate_reviewer,
                    task,
                    state=reviewer_state,
                )
            ):
                return candidate_owner, candidate_reviewer
    return None


def status_command_subprocess_context(
    config: dict[str, Any],
    *,
    workspace_path: str | Path | None = None,
) -> tuple[Path, dict[str, str]]:
    status_root = config_path(config, "status_file").parent
    issued_env = status_command_runtime_env(config)
    command_root = Path(str(issued_env["PANTHEON_COMMAND_ROOT"])).resolve()
    env = os.environ.copy()
    # A supervisor launched from an auto-worker shell must not accidentally
    # borrow that worker's lease identity for a different dispatch.
    for key in DISPATCH_STATUS_WORKER_ENV_NAMES:
        env.pop(key, None)
    env.update(issued_env)
    env["PANTHEON_STATUS_ROOT"] = str(status_root)
    # ``-B`` is local to one interpreter.  Status commands import additional
    # command-root modules and may themselves launch Python children, so bind
    # the inheritable form at this common subprocess boundary.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if workspace_path is not None and str(workspace_path).strip():
        workspace_root = Path(str(workspace_path)).expanduser().resolve()
        env["PANTHEON_WORKTREE_ROOT"] = str(workspace_root)
        env["ORCH_WORKSPACE_PATH"] = str(workspace_root)
    return command_root / "scripts" / "ai_status.py", env


DISPATCH_STATUS_WORKER_ENV_NAMES = (
    "ORCH_RUN_ID",
    "ORCH_TASK_ID",
    "PANTHEON_WORKTREE_ROOT",
    "ORCH_WORKSPACE_PATH",
    "ORCH_RUNNER_STATUS_PATH",
    "ORCH_HEARTBEAT_PATH",
)


def _worker_request_metadata(worker: dict[str, Any]) -> dict[str, Any]:
    snapshot = worker.get("request_snapshot")
    if not isinstance(snapshot, dict):
        return {}
    metadata = snapshot.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _resolve_dispatch_status_path(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return str(Path(raw).expanduser().resolve())


def _runtime_worker_record_for_status_sync(
    config: dict[str, Any],
    run_id: str,
) -> dict[str, Any]:
    if not run_id or not (config.get("paths", {}) or {}).get("state_file"):
        return {}
    state = load_runtime_state(config)
    workers = state.get("workers")
    if not isinstance(workers, dict):
        return {}
    worker = workers.get(run_id)
    return worker if isinstance(worker, dict) else {}


def _apply_dispatch_status_worker_binding(
    config: dict[str, Any],
    env: dict[str, str],
    *,
    run_id: str,
    task_id: str,
    workspace_path: str | Path | None = None,
) -> None:
    for env_name in DISPATCH_STATUS_WORKER_ENV_NAMES:
        env.pop(env_name, None)

    lease_run_id = str(run_id or "").strip()
    if not lease_run_id:
        return

    env["ORCH_RUN_ID"] = lease_run_id
    env["ORCH_TASK_ID"] = task_id

    workspace_root = _resolve_dispatch_status_path(workspace_path)
    if workspace_root:
        env["PANTHEON_WORKTREE_ROOT"] = workspace_root
        env["ORCH_WORKSPACE_PATH"] = workspace_root

    worker = _runtime_worker_record_for_status_sync(config, lease_run_id)
    if not worker:
        return

    worker_task_id = str(worker.get("task_id") or task_id).strip()
    if worker_task_id:
        env["ORCH_TASK_ID"] = worker_task_id

    request_metadata = _worker_request_metadata(worker)
    if not workspace_root:
        workspace_root = _resolve_dispatch_status_path(
            worker.get("workspace_path") or request_metadata.get("workspace_path")
        )
    if workspace_root:
        env["PANTHEON_WORKTREE_ROOT"] = workspace_root
        env["ORCH_WORKSPACE_PATH"] = workspace_root

    status_root = _resolve_dispatch_status_path(
        worker.get("status_root") or request_metadata.get("status_root")
    )
    if status_root:
        env["PANTHEON_STATUS_ROOT"] = status_root

    worker_metadata = worker.get("metadata") if isinstance(worker.get("metadata"), dict) else {}
    runner_status_path = _resolve_dispatch_status_path(
        worker.get("runner_status_path")
        or worker.get("status_path")
        or worker_metadata.get("runner_status_path")
    )
    if runner_status_path:
        env["ORCH_RUNNER_STATUS_PATH"] = runner_status_path

    heartbeat_path = _resolve_dispatch_status_path(
        worker.get("heartbeat_path")
        or worker_metadata.get("heartbeat_path")
    )
    if heartbeat_path:
        env["ORCH_HEARTBEAT_PATH"] = heartbeat_path


def sync_status_pipeline(config: dict[str, Any]) -> bool:
    script, env = status_command_subprocess_context(config)
    if not script.exists():
        write_activity_log(
            config,
            {
                "type": "task_reassignment_sync_failed",
                "message": f"Status recovery script not found at {script}.",
            },
        )
        return False
    result = subprocess.run(
        [sys.executable, str(script), "recover"],
        cwd=str(config_path(config, "status_file").parent),
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode == 0:
        return True
    write_activity_log(
        config,
        {
            "type": "task_reassignment_sync_failed",
            "message": f"Status recovery failed after supervisor write: {result.stderr.strip() or result.stdout.strip() or 'unknown error'}",
        },
    )
    return False


def _status_activity_outbox(events: list[dict[str, Any]]) -> dict[str, Any]:
    body = json.dumps(
        events,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return {
        "schema_version": 1,
        "transaction_id": "ai-status-tx-" + hashlib.sha256(body).hexdigest(),
        "events": events,
    }


def _validated_status_activity_outbox_events(
    value: Any,
) -> list[dict[str, Any]] | None:
    """Return a safe copy of pending audit events, or fail closed."""

    if value in (None, {}, []):
        return []
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "transaction_id", "events"}
        or value.get("schema_version") != 1
        or not isinstance(value.get("events"), list)
        or not value["events"]
        or any(
            not isinstance(event, dict)
            or not isinstance(event.get("event_id"), str)
            or not event["event_id"]
            or event["event_id"] != event["event_id"].strip()
            for event in value["events"]
        )
        or len({str(event["event_id"]) for event in value["events"]})
        != len(value["events"])
    ):
        return None
    expected = _status_activity_outbox(value["events"])
    if value.get("transaction_id") != expected["transaction_id"]:
        return None
    return deepcopy(value["events"])


def _compose_status_activity_outbox(
    pending: Any,
    event: dict[str, Any],
) -> dict[str, Any] | None:
    """Append one event without discarding a pending status transaction."""

    events = _validated_status_activity_outbox_events(pending)
    if events is None:
        return None
    matches = [
        existing
        for existing in events
        if str(existing.get("event_id") or "") == str(event.get("event_id") or "")
    ]
    if matches and any(existing != event for existing in matches):
        return None
    if not matches:
        events.append(deepcopy(event))
    return _status_activity_outbox(events)


def sync_dispatched_task_status(
    config: dict[str, Any],
    event: dict[str, Any],
    run_id: str | None = None,
    workspace_path: str | Path | None = None,
) -> bool:
    mutation = prepare_dispatched_task_status_mutation(
        config,
        event,
        run_id=run_id,
        workspace_path=workspace_path,
    )
    if mutation is None:
        return False

    script, env = status_command_subprocess_context(
        config,
        workspace_path=mutation["workspace_path"],
    )
    if not script.exists():
        write_activity_log(
            config,
            {
                "type": "task_dispatch_sync_failed",
                "task_id": mutation["task_id"],
                "message": f"Dispatch status sync script not found at {script}.",
            },
        )
        return False

    env["AI_NAME"] = mutation["actor"]
    _apply_dispatch_status_worker_binding(
        config,
        env,
        run_id=mutation["run_id"],
        task_id=mutation["task_id"],
        workspace_path=mutation["workspace_path"],
    )
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            mutation["command"],
            mutation["task_id"],
            mutation["message"],
        ],
        cwd=str(config_path(config, "status_file").parent),
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode == 0:
        write_activity_log(
            config,
            {
                "type": "task_dispatch_synced",
                "task_id": mutation["task_id"],
                "target_agent": mutation["actor"],
                "dispatch_reason": mutation["dispatch_reason"],
                "message": mutation["message"],
            },
        )
        return True

    write_activity_log(
        config,
        {
            "type": "task_dispatch_sync_failed",
            "task_id": mutation["task_id"],
            "target_agent": mutation["actor"],
            "dispatch_reason": mutation["dispatch_reason"],
            "message": (
                result.stderr.strip()
                or result.stdout.strip()
                or "Dispatch status sync failed."
            )[:1000],
        },
    )
    return False


def _strict_positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 1 else None


def prepare_dispatched_task_status_mutation(
    config: dict[str, Any],
    event: Mapping[str, Any],
    *,
    run_id: str | None = None,
    workspace_path: str | Path | None = None,
    task_map: Mapping[str, Mapping[str, Any]] | None = None,
    status: Mapping[str, Any] | None = None,
    runtime_state: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build one lease-bound compare-and-set row without mutating state."""

    reason = str(event.get("reason") or "").strip()
    action = DISPATCH_STATUS_ACTIONS.get(reason)
    if action is None:
        return None
    if not config.get("paths", {}).get("status_file"):
        return None

    deferred = _DEFERRED_DISPATCH_STATUS_SYNCS.get()
    if deferred is not None:
        deferred.append(
            (
                dict(event),
                run_id,
                str(workspace_path) if workspace_path is not None else None,
            )
        )
        return None

    lease_run_id = str(run_id or "").strip()
    workspace_binding = str(workspace_path or "").strip()
    if lease_run_id and not workspace_binding:
        write_activity_log(
            config,
            {
                "type": "task_dispatch_sync_failed",
                "task_id": event.get("task_id"),
                "dispatch_reason": reason,
                "message": (
                    "Dispatch status sync refused an incomplete worker lease: "
                    f"ORCH_RUN_ID={lease_run_id} has no workspace binding."
                ),
            },
        )
        return None

    task_id = str(event.get("task_id") or "").strip()
    target_agent = str(event.get("target_display_name") or display_name_for(config, str(event.get("target_agent") or ""))).strip()
    if not task_id or not target_agent:
        return None

    command_name, eligible_statuses = action
    tasks = task_map
    canonical_status = status
    if tasks is None:
        canonical_status = load_status(config)
        tasks = task_index_from_status(config, canonical_status)
    task = tasks.get(task_id)
    if not task:
        return None
    if task.get("review_decision_intent") not in (None, {}, []):
        return None
    if str(task.get("owner") or "").strip() != target_agent:
        return None
    if str(task.get("status") or "").lower() not in eligible_statuses:
        return None
    current_generation = task_generation(dict(task))
    if current_generation < 1:
        return None

    raw_event_meta = event.get("metadata")
    if raw_event_meta is not None and not isinstance(raw_event_meta, Mapping):
        return None
    event_meta = raw_event_meta if isinstance(raw_event_meta, Mapping) else {}
    meta_task_id = str(event_meta.get("task_id") or "").strip()
    if meta_task_id and meta_task_id != task_id:
        return None
    raw_event_gen = event.get("task_generation")
    raw_meta_gen = event_meta.get("task_generation")
    if raw_event_gen is not None:
        bound_generation = _strict_positive_int(raw_event_gen)
        if bound_generation != current_generation:
            return None
    if raw_meta_gen is not None:
        meta_generation = _strict_positive_int(raw_meta_gen)
        if meta_generation != current_generation:
            return None
    if raw_event_gen is None and raw_meta_gen is None:
        bound_generation = current_generation
    else:
        bound_generation = current_generation

    event_queue_ids = {
        str(raw).strip()
        for raw in (
            event.get("event_id"),
            event.get("queue_event_id"),
            event_meta.get("event_id"),
            event_meta.get("queue_event_id"),
        )
        if str(raw or "").strip()
    }
    if len(event_queue_ids) > 1:
        return None
    queue_event_id = next(iter(event_queue_ids), "")
    event_receipt_id = str(event.get("recovery_receipt_id") or "").strip()
    meta_receipt_id = str(event_meta.get("recovery_receipt_id") or "").strip()
    if event_receipt_id and meta_receipt_id and event_receipt_id != meta_receipt_id:
        return None
    recovery_receipt_id = event_receipt_id or meta_receipt_id
    if canonical_status is not None:
        canonical_receipt = _canonical_worker_recovery_receipt(canonical_status, task)
        if (
            task.get(WORKER_RECOVERY_TASK_KEY) not in (None, {}, [])
            and canonical_receipt is None
            and (
                recovery_receipt_id
                or not _is_historical_materialized_recovery_pointer(
                    task, current_generation
                )
            )
        ):
            return None
        if recovery_receipt_id or canonical_receipt is not None:
            if not isinstance(canonical_receipt, Mapping):
                return None
            receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
            receipt_status = str(canonical_receipt.get("status") or "").strip()
            if not receipt_id:
                return None
            if receipt_status in {"held", "resolved"}:
                fence_gen = _strict_positive_int(canonical_receipt.get("fence_generation"))
                if recovery_receipt_id or fence_gen is None or fence_gen > current_generation:
                    return None
            elif receipt_status == "materialized":
                replacement = canonical_receipt.get("replacement")
                if not isinstance(replacement, Mapping):
                    return None
                rep_gen = _strict_positive_int(replacement.get("task_generation"))
                if rep_gen is None:
                    return None
                pointer = task.get(WORKER_RECOVERY_TASK_KEY)
                if (
                    isinstance(pointer, Mapping)
                    and pointer.get("replacement_generation") is not None
                    and _strict_positive_int(pointer.get("replacement_generation")) != rep_gen
                ):
                    return None
                if rep_gen != current_generation:
                    if recovery_receipt_id or not (1 <= rep_gen < current_generation):
                        return None
                else:
                    if recovery_receipt_id and recovery_receipt_id != receipt_id:
                        return None
                    recovery_receipt_id = receipt_id
                    if queue_event_id and str(replacement.get("queue_event_id") or "").strip() != queue_event_id:
                        return None
                    replacement_run_id = str(replacement.get("worker_run_id") or "").strip()
                    if lease_run_id and replacement_run_id != lease_run_id:
                        if not queue_event_id:
                            return None
                        lineage_runtime = runtime_state
                        if lineage_runtime is None and config.get("paths", {}).get("state_file"):
                            try:
                                lineage_runtime = load_runtime_state_snapshot(config)
                            except (KeyError, OSError, RuntimeError):
                                lineage_runtime = None
                        if not worker_run_matches_recovery_replacement(
                            lineage_runtime,
                            receipt_id=receipt_id,
                            task_id=task_id,
                            task_generation=current_generation,
                            queue_event_id=queue_event_id,
                            replacement_run_id=replacement_run_id,
                            candidate_run_id=lease_run_id,
                        ):
                            return None
            else:
                return None

    message = {
        REASON_OWNED_READY: f"Supervisor auto-started {task_id} after successful dispatch.",
        REASON_OWNED_FINALIZE: f"Supervisor resumed {task_id} for finalize after successful dispatch.",
        REASON_OWNED_IN_PROGRESS: f"Supervisor re-dispatched {task_id}; task remains in progress.",
    }[reason]
    mutation: dict[str, Any] = {
        "actor": target_agent,
        "command": command_name,
        "dispatch_reason": reason,
        "expected_statuses": sorted(eligible_statuses),
        "message": message,
        "run_id": lease_run_id,
        "task_id": task_id,
        "workspace_path": workspace_binding,
        "task_generation": bound_generation,
    }
    if queue_event_id:
        mutation["queue_event_id"] = queue_event_id
    if recovery_receipt_id:
        mutation["recovery_receipt_id"] = recovery_receipt_id
    return mutation


def sync_dispatched_task_status_batch(
    config: dict[str, Any],
    deferred: list[tuple[dict[str, Any], str | None, str | None]],
    *,
    _allow_item_fallback: bool = True,
) -> bool:
    """Commit lease-bound dispatch mutations through one ai-status process.

    Slow payload rendering and subprocess work happen after runtime admission is
    released.  ``ai_status.py`` revalidates every worker lease against one
    runtime snapshot, applies every owner/status CAS to one authoritative task
    snapshot, and publishes one activity outbox transaction.  If one invalid
    row rejects the batch, supervisor isolates each entry individually so valid
    launches still advance independently.
    """

    if not deferred:
        return False
    try:
        status = load_status(config)
    except (KeyError, OSError, RuntimeError):
        return False
    task_map = task_index_from_status(config, status)
    runtime_snapshot: Mapping[str, Any] | None = None
    if config.get("paths", {}).get("state_file") and any(
        isinstance(task_map.get(str(ev.get("task_id") or "").strip()), Mapping)
        and task_map[str(ev.get("task_id") or "").strip()].get(WORKER_RECOVERY_TASK_KEY)
        not in (None, {}, [])
        for ev, _run_id, _ws in deferred
    ):
        try:
            runtime_snapshot = load_runtime_state_snapshot(config)
        except (KeyError, OSError, RuntimeError):
            runtime_snapshot = None
    mutations: list[dict[str, Any]] = []
    attempted_entries: list[tuple[dict[str, Any], str | None, str | None]] = []
    seen_task_ids: set[str] = set()
    for event, run_id, workspace_path in deferred:
        mutation = prepare_dispatched_task_status_mutation(
            config,
            event,
            run_id=run_id,
            workspace_path=workspace_path,
            task_map=task_map,
            status=status,
            runtime_state=runtime_snapshot,
        )
        if mutation is None:
            continue
        task_id = str(mutation["task_id"])
        if task_id in seen_task_ids:
            continue
        seen_task_ids.add(task_id)
        mutation.pop("dispatch_reason", None)
        mutations.append(mutation)
        attempted_entries.append((event, run_id, workspace_path))
    if not mutations:
        return False

    script, env = status_command_subprocess_context(config)
    if not script.exists():
        write_activity_log(
            config,
            {
                "type": "task_dispatch_batch_sync_failed",
                "mutation_count": len(mutations),
                "message": f"Dispatch batch status script not found at {script}.",
            },
        )
        return False

    payload_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            prefix="pantheon-dispatch-status-batch-",
            suffix=".json",
            delete=False,
        ) as handle:
            json.dump(
                {"schema_version": 1, "mutations": mutations},
                handle,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            payload_path = Path(handle.name)

        for env_name in DISPATCH_STATUS_WORKER_ENV_NAMES:
            env.pop(env_name, None)
        env["AI_NAME"] = "Human/Ops"
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                "supervisor-dispatch-batch",
                str(payload_path),
            ],
            cwd=str(config_path(config, "status_file").parent),
            capture_output=True,
            text=True,
            env=env,
        )
    finally:
        if payload_path is not None:
            try:
                payload_path.unlink()
            except FileNotFoundError:
                pass

    task_ids = [str(mutation["task_id"]) for mutation in mutations]
    if result.returncode == 0:
        write_activity_log(
            config,
            {
                "type": "task_dispatch_batch_synced",
                "mutation_count": len(mutations),
                "task_ids": task_ids,
                "message": (
                    f"Committed {len(mutations)} dispatch status mutations in one "
                    "authoritative snapshot transaction."
                ),
            },
        )
        return True

    write_activity_log(
        config,
        {
            "type": "task_dispatch_batch_sync_failed",
            "mutation_count": len(mutations),
            "task_ids": task_ids,
            "message": (
                result.stderr.strip()
                or result.stdout.strip()
                or "Dispatch status batch failed."
            )[:1000],
        },
    )
    if _allow_item_fallback and len(attempted_entries) > 1:
        any_synced = False
        for entry in attempted_entries:
            if sync_dispatched_task_status_batch(
                config,
                [entry],
                _allow_item_fallback=False,
            ):
                any_synced = True
        return any_synced
    return False


def _confirm_deferred_worker_terminations(
    deferred_terminations: list[tuple[int, int]],
) -> None:
    """Confirm exact process generations only after runtime admission is free."""

    for pid, expected_start_ticks in deferred_terminations:
        if worker_pid_start_ticks(pid) != expected_start_ticks:
            continue

        def deferred_worker_is_alive(candidate_pid: int) -> bool:
            if not pid_is_alive(candidate_pid):
                return False
            return worker_pid_start_ticks(candidate_pid) == expected_start_ticks

        rewrite_worker_lifecycle.confirm_kill(
            pid,
            is_alive=deferred_worker_is_alive,
            send_signal=os.kill,
            sleep=time.sleep,
            monotonic=time.monotonic,
        )


def _flush_deferred_runtime_side_effects(
    config: dict[str, Any],
    *,
    dispatch_status_syncs: list[tuple[dict[str, Any], str | None, str | None]],
    worker_terminations: list[tuple[int, int]],
    auto_commit_archives: list[dict[str, Any]],
    activity_events: list[tuple[dict[str, Any], dict[str, Any]]],
    worker_recovery_materializations: list["_WorkerRecoveryMaterialization"] | None = None,
) -> bool:
    """Run all subprocess/audit side effects after the short state commit."""

    _confirm_deferred_worker_terminations(worker_terminations)
    for activity_config, activity_event in activity_events:
        _write_activity_log_immediate(activity_config, activity_event)
    _record_cycle_batch_count("runtime_activity_events", len(activity_events))

    archive_changed = False
    for action in auto_commit_archives:
        result = execute_auto_commit_archive(config, action)
        archive_changed = (
            apply_auto_commit_archive_result(config, action, result)
            or archive_changed
        )

    recovery_changed = False
    if worker_recovery_materializations:
        deferred_recovery = _DELIVERY_BATCH_RECOVERY_PROJECTION_PENDING.get()
        recovery_changed = _commit_worker_recovery_materializations(
            config,
            list(worker_recovery_materializations),
            sync_projection=deferred_recovery is None,
            revalidate_runtime=True,
        )
        if recovery_changed and deferred_recovery is not None:
            deferred_recovery.append(True)

    sync_changed = sync_dispatched_task_status_batch(
        config,
        dispatch_status_syncs,
    )
    return archive_changed or recovery_changed or sync_changed


def _runtime_state_cas_digest(state: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        state,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _runtime_phase_reservation_record(
    state: Mapping[str, Any],
    phase_name: str,
    reservation_token: str,
) -> dict[str, Any] | None:
    supervisor_state = state.get("supervisor")
    if not isinstance(supervisor_state, Mapping):
        return None
    reservations = supervisor_state.get("runtime_phase_reservations")
    if not isinstance(reservations, Mapping):
        return None
    reservation = reservations.get(phase_name)
    if not isinstance(reservation, dict):
        return None
    if str(reservation.get("token") or "") != reservation_token:
        return None
    return reservation


def _persist_runtime_phase_launch_intent(
    config: dict[str, Any],
    scratch: dict[str, Any],
    *,
    request: DeliveryRequest,
    queue_event_id: str | None,
    attempt_count: int,
    event_id_for_log: str | None,
    parent_run_id: str | None,
    adapter_name: str,
    activity_type: str,
    activity_message: str | None,
) -> None:
    """Publish an exact-token intent before an adapter may create a process."""

    context = _RUNTIME_PHASE_CONTEXT.get()
    if not isinstance(context, dict):
        return
    phase_name = str(context.get("phase_name") or "")
    reservation_token = str(context.get("reservation_token") or "")
    expected_digest = str(context.get("expected_digest") or "")
    if not phase_name or not reservation_token or not expected_digest:
        raise RuntimeError("reserved runtime phase launch context is incomplete")

    prepared_at = utc_now()
    prepared_epoch_seconds = time.time()
    prepared_boottime_ticks = _runtime_launch_prepared_boottime_ticks()
    recovery_receipt_id = str(
        request.metadata.get("recovery_receipt_id") or ""
    ).strip()
    intent = {
        "schema_version": 1,
        "status": "prepared",
        "prepared_at": prepared_at,
        "prepared_epoch_seconds": prepared_epoch_seconds,
        "task_id": request.task_id,
        "task_generation": request.metadata.get("task_generation"),
        "queue_event_id": queue_event_id,
        "event_id_for_log": event_id_for_log,
        "agent_id": request.agent_id,
        "provider": request.provider,
        "attempt_count": max(1, int(attempt_count)),
        "parent_run_id": parent_run_id,
        "adapter_name": adapter_name,
        "activity_type": activity_type,
        "activity_message": activity_message,
        "request_snapshot": request_snapshot(request),
        "event": {
            "event_id": queue_event_id,
            "task_id": request.task_id,
            "task_generation": request.metadata.get("task_generation"),
            "target_agent": request.agent_id,
            "target_display_name": request.metadata.get("target_display_name")
            or display_name_for(config, request.agent_id),
            "provider": request.provider,
            "reason": request.reason,
        },
    }
    if recovery_receipt_id:
        intent["recovery_receipt_id"] = recovery_receipt_id
        intent["event"]["recovery_receipt_id"] = recovery_receipt_id
    if prepared_boottime_ticks is not None:
        # Linux process start ticks and CLOCK_BOOTTIME share the same boot
        # epoch.  Persisting the pre-spawn boundary avoids the one-second
        # precision loss in /proc/stat's wall-clock ``btime`` value.
        intent["prepared_boottime_ticks"] = prepared_boottime_ticks

    with _measured_runtime_state_lock(config):
        current = load_runtime_state(config)
        reservation = _runtime_phase_reservation_record(
            current,
            phase_name,
            reservation_token,
        )
        if reservation is None or _runtime_state_cas_digest(current) != expected_digest:
            raise RuntimeError(
                "runtime phase changed before durable worker launch intent"
            )
        reservation["launch_intent"] = deepcopy(intent)
        save_runtime_state(config, current)
        context["expected_digest"] = _runtime_state_cas_digest(current)

    scratch_reservation = _runtime_phase_reservation_record(
        scratch,
        phase_name,
        reservation_token,
    )
    if scratch_reservation is None:
        raise RuntimeError("detached runtime phase lost its worker launch reservation")
    scratch_reservation["launch_intent"] = deepcopy(intent)


def _discard_unlaunched_runtime_phase_intent(
    config: dict[str, Any],
    scratch: dict[str, Any],
) -> None:
    """Remove the exact launch intent after a pre-spawn canonical rejection."""

    context = _RUNTIME_PHASE_CONTEXT.get()
    if not isinstance(context, dict):
        return
    phase_name = str(context.get("phase_name") or "")
    reservation_token = str(context.get("reservation_token") or "")
    expected_digest = str(context.get("expected_digest") or "")
    if not phase_name or not reservation_token or not expected_digest:
        raise RuntimeError("reserved runtime phase launch context is incomplete")

    with _measured_runtime_state_lock(config):
        current = load_runtime_state(config)
        reservation = _runtime_phase_reservation_record(
            current,
            phase_name,
            reservation_token,
        )
        if reservation is None or _runtime_state_cas_digest(current) != expected_digest:
            raise RuntimeError(
                "runtime phase changed before stale launch intent cancellation"
            )
        if not isinstance(reservation.get("launch_intent"), Mapping):
            raise RuntimeError("reserved runtime phase lost its worker launch intent")
        reservation.pop("launch_intent", None)
        save_runtime_state(config, current)
        context["expected_digest"] = _runtime_state_cas_digest(current)

    scratch_reservation = _runtime_phase_reservation_record(
        scratch,
        phase_name,
        reservation_token,
    )
    if scratch_reservation is None:
        raise RuntimeError("detached runtime phase lost its worker launch reservation")
    scratch_reservation.pop("launch_intent", None)


def _persist_runtime_phase_launch_receipt(
    config: dict[str, Any],
    scratch: dict[str, Any],
    worker: Mapping[str, Any],
) -> None:
    """Durably bind a launched worker to its reservation before phase CAS."""

    context = _RUNTIME_PHASE_CONTEXT.get()
    if not isinstance(context, dict):
        return
    phase_name = str(context.get("phase_name") or "")
    reservation_token = str(context.get("reservation_token") or "")
    expected_digest = str(context.get("expected_digest") or "")
    receipt = {
        "schema_version": 1,
        "recorded_at": utc_now(),
        "worker": deepcopy(dict(worker)),
    }
    conflict = False
    task_generation_conflict = False
    with _measured_runtime_state_lock(config):
        current = load_runtime_state(config)
        reservation = _runtime_phase_reservation_record(
            current,
            phase_name,
            reservation_token,
        )
        if reservation is None or _runtime_state_cas_digest(current) != expected_digest:
            conflict = True
        else:
            # Receipt authority is a two-plane CAS. Runtime bytes alone are
            # insufficient because assignment/lifecycle may change while git
            # and adapter delivery run outside locks.
            with canonical_task_state_lock_file(
                config_path(config, "status_file"),
                shared=True,
                nonblocking=False,
            ):
                status = load_status(config)
                current_tasks = task_index_from_status(config, status)
                task_generation_conflict = not worker_matches_current_assignment(
                    config,
                    dict(worker),
                    current_tasks,
                )
            if task_generation_conflict:
                conflict = True
            else:
                reservation["launch_receipt"] = deepcopy(receipt)
                save_runtime_state(config, current)
                context["expected_digest"] = _runtime_state_cas_digest(current)

    if conflict:
        # The detached snapshot no longer has commit authority. Termination is
        # deliberately outside runtime admission and is generation-bound.
        token = _DEFERRED_WORKER_TERMINATIONS.set(None)
        try:
            terminate_worker_process_generation(worker)
        finally:
            _DEFERRED_WORKER_TERMINATIONS.reset(token)
        raise RuntimeError(
            "canonical task generation changed before worker launch receipt"
            if task_generation_conflict
            else "runtime phase changed before durable worker launch receipt"
        )

    scratch_reservation = _runtime_phase_reservation_record(
        scratch,
        phase_name,
        reservation_token,
    )
    if scratch_reservation is None:
        token = _DEFERRED_WORKER_TERMINATIONS.set(None)
        try:
            terminate_worker_process_generation(worker)
        finally:
            _DEFERRED_WORKER_TERMINATIONS.reset(token)
        raise RuntimeError("detached runtime phase lost its worker launch reservation")
    scratch_reservation["launch_receipt"] = deepcopy(receipt)


def _runtime_launch_marker_candidates(
    config: dict[str, Any],
    intent: Mapping[str, Any],
) -> list[tuple[dict[str, Any], Path]]:
    """Find markers whose immutable start time proves post-intent order."""

    task_id = str(intent.get("task_id") or "")
    agent_ids = {
        normalize_agent_id(str(intent.get("agent_id") or "")),
        normalize_agent_id(str(intent.get("provider") or "")),
        normalize_agent_id(str(intent.get("adapter_name") or "")),
    }
    agent_ids.discard("")
    prepared_epoch = _runtime_launch_prepared_epoch_seconds(intent)
    if prepared_epoch is None:
        return []
    status_dir = worker_runtime_paths(config, "launch-recovery-probe")[
        "status_path"
    ].parent
    if not status_dir.is_dir():
        return []

    candidates: list[tuple[dict[str, Any], Path]] = []
    for path in sorted(status_dir.glob("*.json")):
        try:
            if path.is_symlink():
                continue
        except OSError:
            continue
        marker = _load_runtime_marker(path)
        if not isinstance(marker, dict):
            continue
        if str(marker.get("task_id") or "") != task_id:
            continue
        marker_agent = normalize_agent_id(str(marker.get("agent") or ""))
        if agent_ids and marker_agent and marker_agent not in agent_ids:
            continue
        if not str(marker.get("run_id") or ""):
            continue
        marker_started_at = _parse_iso_utc(str(marker.get("started_at") or ""))
        if marker_started_at is None:
            continue
        if marker_started_at.tzinfo is None:
            marker_started_at = marker_started_at.replace(tzinfo=timezone.utc)
        # worker_runner timestamps have one-second resolution.  A marker in
        # the same wall-clock second as a fractional intent boundary, or equal
        # to a legacy second-resolution boundary, cannot prove strictly
        # post-intent order and must fail closed.  A matching live process may
        # still be recovered through the boot-tick proof below.
        if marker_started_at.timestamp() <= prepared_epoch:
            continue
        candidates.append((marker, path))

    return candidates


def _runtime_launch_marker_is_terminal_or_dead(
    marker: Mapping[str, Any],
) -> bool:
    """Return whether marker-only recovery cannot claim a live generation."""

    marker_status = str(marker.get("status") or "").lower()
    if marker_status in {"completed", "failed", "terminated", "cancelled"}:
        return True
    raw_pid = marker.get("pid")
    pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
    return not pid_is_alive(pid)


def _runtime_launch_intent_stale_seconds(config: Mapping[str, Any]) -> float:
    supervisor_settings = config.get("supervisor")
    settings = supervisor_settings if isinstance(supervisor_settings, Mapping) else {}
    raw = settings.get(
        "runtime_phase_launch_intent_stale_seconds",
        RUNTIME_PHASE_LAUNCH_INTENT_STALE_DEFAULT_SECONDS,
    )
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        seconds = RUNTIME_PHASE_LAUNCH_INTENT_STALE_DEFAULT_SECONDS
    if not math.isfinite(seconds):
        seconds = RUNTIME_PHASE_LAUNCH_INTENT_STALE_DEFAULT_SECONDS
    return min(
        RUNTIME_PHASE_LAUNCH_INTENT_STALE_MAX_SECONDS,
        max(1.0, seconds),
    )


def _runtime_launch_prepared_epoch_seconds(
    intent: Mapping[str, Any],
) -> float | None:
    try:
        prepared_epoch = float(intent.get("prepared_epoch_seconds") or 0.0)
    except (TypeError, ValueError):
        prepared_epoch = 0.0
    if prepared_epoch > 0 and math.isfinite(prepared_epoch):
        return prepared_epoch
    prepared_at = _parse_iso_utc(str(intent.get("prepared_at") or ""))
    if prepared_at is None:
        return None
    if prepared_at.tzinfo is None:
        prepared_at = prepared_at.replace(tzinfo=timezone.utc)
    return prepared_at.timestamp()


def _linux_clock_ticks_per_second() -> float | None:
    try:
        ticks = float(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, OSError, TypeError, ValueError):
        return None
    return ticks if ticks > 0 and math.isfinite(ticks) else None


def _runtime_launch_prepared_boottime_ticks() -> int | None:
    """Return the current Linux boot-relative tick boundary when available."""

    ticks_per_second = _linux_clock_ticks_per_second()
    clock_boottime = getattr(time, "CLOCK_BOOTTIME", None)
    if ticks_per_second is None or clock_boottime is None:
        return None
    try:
        boottime_seconds = float(time.clock_gettime(clock_boottime))
    except (OSError, TypeError, ValueError):
        return None
    if boottime_seconds < 0 or not math.isfinite(boottime_seconds):
        return None
    return math.floor(boottime_seconds * ticks_per_second)


def _proc_boot_epoch_seconds(proc_root: Path) -> float | None:
    """Read Linux's boot wall-clock epoch from one procfs root."""

    try:
        lines = (proc_root / "stat").read_text(
            encoding="utf-8",
            errors="ignore",
        ).splitlines()
    except OSError:
        return None
    for line in lines:
        fields = line.split()
        if len(fields) != 2 or fields[0] != "btime":
            continue
        try:
            boot_epoch = float(fields[1])
        except (TypeError, ValueError):
            return None
        return boot_epoch if boot_epoch > 0 and math.isfinite(boot_epoch) else None
    return None


def _proc_process_started_epoch_seconds(
    proc_root: Path,
    pid_start_ticks: int,
) -> float | None:
    boot_epoch = _proc_boot_epoch_seconds(proc_root)
    ticks_per_second = _linux_clock_ticks_per_second()
    if boot_epoch is None or ticks_per_second is None or pid_start_ticks < 0:
        return None
    return boot_epoch + (pid_start_ticks / ticks_per_second)


def _runtime_launch_intent_is_stale(
    config: Mapping[str, Any],
    intent: Mapping[str, Any],
) -> bool:
    prepared_epoch = _runtime_launch_prepared_epoch_seconds(intent)
    if prepared_epoch is None:
        return True
    return max(0.0, time.time() - prepared_epoch) >= _runtime_launch_intent_stale_seconds(config)


def _proc_worker_runner_launch_marker(
    config: dict[str, Any],
    intent: Mapping[str, Any],
    entry: Path,
) -> tuple[dict[str, Any], Path] | None:
    """Return exact task/agent launch evidence for one live worker wrapper.

    Worker prompts are not an identity boundary.  The adapter binds the exact
    task, logical agent/provider, and run id in the wrapper environment before
    ``Popen``.  Reading those fields together with Linux PID start ticks gives
    recovery process-generation evidence even when the runner has not yet
    published its first atomic JSON marker.
    """

    raw_cmdline = (entry / "cmdline").read_bytes()
    if not raw_cmdline:
        return None
    raw_cmd = raw_cmdline[:-1] if raw_cmdline.endswith(b"\x00") else raw_cmdline
    argv_parts = [part.decode("utf-8", errors="ignore") for part in raw_cmd.split(b"\x00")]
    if not cmdline_is_worker_runner(argv_parts):
        return None
    raw_environ = (entry / "environ").read_bytes()
    env: dict[str, str] = {}
    for item in raw_environ.split(b"\0"):
        if b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        env[key.decode("utf-8", errors="ignore")] = value.decode(
            "utf-8",
            errors="ignore",
        )

    task_id = str(intent.get("task_id") or "")
    if not task_id or env.get("ORCH_TASK_ID") != task_id:
        return None
    intent_agents = {
        normalize_agent_id(str(intent.get("agent_id") or "")),
        normalize_agent_id(str(intent.get("provider") or "")),
    }
    intent_agents.discard("")
    process_agents = {
        normalize_agent_id(env.get("ORCH_AGENT_ID", "")),
        normalize_agent_id(env.get("ORCH_PROVIDER", "")),
    }
    process_agents.discard("")
    if not process_agents or (
        intent_agents and intent_agents.isdisjoint(process_agents)
    ):
        return None

    try:
        pid = int(entry.name)
    except ValueError:
        return None
    pid_start_ticks = worker_pid_start_ticks(pid, proc_root=entry.parent)
    if pid_start_ticks is None:
        raise RuntimeError("exact worker-runner PID generation is unreadable")
    process_started_epoch = _proc_process_started_epoch_seconds(
        entry.parent,
        pid_start_ticks,
    )
    prepared_epoch = _runtime_launch_prepared_epoch_seconds(intent)
    if process_started_epoch is None or prepared_epoch is None:
        raise RuntimeError("worker-runner launch epoch is unreadable")

    raw_prepared_boottime_ticks = intent.get("prepared_boottime_ticks")
    if raw_prepared_boottime_ticks is not None:
        try:
            prepared_boottime_ticks = int(raw_prepared_boottime_ticks)
        except (TypeError, ValueError):
            raise RuntimeError("worker launch boot-tick boundary is invalid")
        if prepared_boottime_ticks < 0:
            raise RuntimeError("worker launch boot-tick boundary is invalid")
        if pid_start_ticks < prepared_boottime_ticks:
            return None

    # ``btime`` is intentionally whole-second procfs data, so its reconstructed
    # wall epoch can lead real time by less than one second.  The persisted
    # boot-tick boundary above provides the exact check for newly written
    # intents; this fallback keeps older intents recoverable while rejecting
    # process generations that are definitively earlier than the intent.
    if process_started_epoch + 1.0 < prepared_epoch:
        return None
    argv = argv_parts
    run_id = str(env.get("ORCH_RUN_ID") or "")
    if not run_id and "--run-id" in argv:
        index = argv.index("--run-id") + 1
        if index < len(argv):
            run_id = argv[index]
    if not run_id:
        raise RuntimeError("exact worker-runner run id is unreadable")
    status_path = worker_runtime_paths(config, run_id)["status_path"]
    return (
        {
            "run_id": run_id,
            "agent": env.get("ORCH_AGENT_ID") or env.get("ORCH_PROVIDER"),
            "task_id": task_id,
            "status": "running",
            "pid": pid,
            "pid_start_ticks": pid_start_ticks,
            "started_at": _isoformat_utc(
                datetime.fromtimestamp(process_started_epoch, tz=timezone.utc)
            ),
            "process_started_epoch_seconds": process_started_epoch,
            "command": argv[argv.index("--") + 1:] if "--" in argv else [],
            "launch_recovered_from": "proc_environ",
        },
        status_path,
    )


def _runtime_launch_process_candidates(
    config: dict[str, Any],
    intent: Mapping[str, Any],
    *,
    proc_root: Path | None = None,
) -> tuple[list[tuple[dict[str, Any], Path]], bool]:
    """Return exact live launch processes and whether the scan was conclusive."""

    root = proc_root if proc_root is not None else Path("/proc")
    try:
        entries = list(root.iterdir())
    except OSError:
        return [], False
    candidates: list[tuple[dict[str, Any], Path]] = []
    conclusive = True
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            candidate = _proc_worker_runner_launch_marker(config, intent, entry)
        except PermissionError:
            # Workers are spawned under the supervisor uid. An unreadable
            # same-uid process might therefore be the missing wrapper; a
            # different-uid process cannot be this launch generation.
            try:
                same_uid = entry.stat().st_uid == os.geteuid()
            except OSError:
                same_uid = False
            if same_uid:
                conclusive = False
            continue
        except RuntimeError:
            conclusive = False
            continue
        except OSError:
            # A disappearing PID is proof that it is no longer live. Other
            # unreadable same-uid processes fail closed.
            try:
                same_uid = entry.exists() and entry.stat().st_uid == os.geteuid()
            except OSError:
                same_uid = False
            if same_uid:
                conclusive = False
            continue
        if candidate is not None:
            candidates.append(candidate)
    unique: dict[tuple[str, int], tuple[dict[str, Any], Path]] = {}
    for marker, path in candidates:
        unique[(str(marker.get("run_id") or ""), int(marker.get("pid") or 0))] = (
            marker,
            path,
        )
    return list(unique.values()), conclusive


def _validate_launch_intent_binding(
    *,
    intent: Mapping[str, Any],
    marker: Mapping[str, Any] | None = None,
    worker: Mapping[str, Any] | None = None,
    queue_record: Mapping[str, Any] | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Validate cross-copy consistency of task, generation, queue, and receipt bindings."""
    snapshot = intent.get("request_snapshot")
    snapshot_map = snapshot if isinstance(snapshot, Mapping) else {}
    raw_snapshot_meta = snapshot_map.get("metadata")
    snapshot_meta = (
        raw_snapshot_meta if isinstance(raw_snapshot_meta, Mapping) else {}
    )
    intent_event = intent.get("event") if isinstance(intent.get("event"), Mapping) else {}
    raw_intent_event_meta = intent_event.get("metadata")
    intent_event_meta = (
        raw_intent_event_meta if isinstance(raw_intent_event_meta, Mapping) else {}
    )
    marker_map = marker if isinstance(marker, Mapping) else {}
    worker_map = worker if isinstance(worker, Mapping) else {}
    raw_worker_snapshot = worker_map.get("request_snapshot")
    worker_snapshot = (
        raw_worker_snapshot if isinstance(raw_worker_snapshot, Mapping) else {}
    )
    raw_worker_snapshot_meta = worker_snapshot.get("metadata")
    worker_snapshot_meta = (
        raw_worker_snapshot_meta
        if isinstance(raw_worker_snapshot_meta, Mapping)
        else {}
    )
    raw_worker_meta = worker_map.get("metadata")
    worker_meta = raw_worker_meta if isinstance(raw_worker_meta, Mapping) else {}
    q_record = queue_record if isinstance(queue_record, Mapping) else {}
    raw_q_intent = q_record.get("intent")
    q_intent = raw_q_intent if isinstance(raw_q_intent, Mapping) else {}
    raw_q_intent_meta = q_intent.get("metadata")
    q_intent_meta = (
        raw_q_intent_meta if isinstance(raw_q_intent_meta, Mapping) else {}
    )

    malformed_metadata = any(
        raw is not None and not isinstance(raw, Mapping)
        for raw in (
            snapshot,
            raw_snapshot_meta,
            raw_intent_event_meta,
            raw_worker_snapshot,
            raw_worker_snapshot_meta,
            raw_worker_meta,
            raw_q_intent,
            raw_q_intent_meta,
        )
    )

    identity_maps = (
        intent,
        snapshot_map,
        snapshot_meta,
        intent_event,
        intent_event_meta,
        marker_map,
        worker_map,
        worker_snapshot,
        worker_snapshot_meta,
        worker_meta,
        q_intent,
        q_intent_meta,
    )

    task_ids = {
        str(m.get("task_id") or "").strip()
        for m in identity_maps
        if str(m.get("task_id") or "").strip()
    }
    task_conflict = len(task_ids) > 1
    task_id = next(iter(task_ids)) if len(task_ids) == 1 else None

    parsed_gens: set[int] = set()
    generation_conflict = False
    for m in identity_maps:
        raw_gen = m.get("task_generation")
        if raw_gen is None:
            continue
        parsed_gen = _strict_positive_int(raw_gen)
        if parsed_gen is None:
            generation_conflict = True
        else:
            parsed_gens.add(parsed_gen)
    if len(parsed_gens) > 1:
        generation_conflict = True
    task_generation = (
        next(iter(parsed_gens))
        if (not generation_conflict and len(parsed_gens) == 1)
        else None
    )

    queue_ids = {
        str(raw).strip()
        for raw in (
            event_id,
            intent.get("queue_event_id"),
            snapshot_map.get("queue_event_id"),
            snapshot_meta.get("queue_event_id"),
            intent_event.get("event_id"),
            intent_event.get("queue_event_id"),
            intent_event_meta.get("event_id"),
            intent_event_meta.get("queue_event_id"),
            marker_map.get("queue_event_id"),
            worker_map.get("queue_event_id"),
            worker_snapshot.get("queue_event_id"),
            worker_snapshot_meta.get("queue_event_id"),
            worker_meta.get("queue_event_id"),
            q_record.get("event_id"),
            q_record.get("queue_event_id"),
            q_intent.get("event_id"),
            q_intent.get("queue_event_id"),
            q_intent_meta.get("event_id"),
            q_intent_meta.get("queue_event_id"),
        )
        if str(raw or "").strip()
    }
    queue_conflict = len(queue_ids) > 1
    queue_event_id = next(iter(queue_ids)) if len(queue_ids) == 1 else None

    receipt_ids = {
        str(m.get("recovery_receipt_id") or "").strip()
        for m in (*identity_maps, q_record)
        if str(m.get("recovery_receipt_id") or "").strip()
    }
    receipt_conflict = len(receipt_ids) > 1
    has_any_receipt = len(receipt_ids) > 0
    recovery_receipt_id = (
        next(iter(receipt_ids)) if len(receipt_ids) == 1 else None
    )

    return {
        "task_id": task_id,
        "task_generation": task_generation,
        "queue_event_id": queue_event_id,
        "recovery_receipt_id": recovery_receipt_id,
        "task_conflict": task_conflict,
        "generation_conflict": generation_conflict,
        "queue_conflict": queue_conflict,
        "identity_conflict": (
            task_conflict
            or generation_conflict
            or queue_conflict
            or malformed_metadata
        ),
        "receipt_conflict": receipt_conflict,
        "has_any_receipt": has_any_receipt,
    }


def _verified_adopted_recovery_receipt_id(
    *,
    worker: Mapping[str, Any],
    intent: Mapping[str, Any],
    queue_record: Mapping[str, Any],
    event_id: str,
    marker: Mapping[str, Any] | None = None,
    adopted_from_marker: bool = False,
) -> str | None:
    """Verify recovery receipt binding across adopted worker, launch intent, and queue record."""
    if adopted_from_marker and not str(worker.get("recovery_receipt_id") or "").strip():
        return None
    binding = _validate_launch_intent_binding(
        intent=intent,
        marker=marker,
        worker=worker,
        queue_record=queue_record,
        event_id=event_id,
    )
    if binding["identity_conflict"] or binding["receipt_conflict"]:
        return None
    norm_event_id = str(event_id or "").strip()
    candidate_receipt = binding["recovery_receipt_id"]
    if (
        not norm_event_id
        or not candidate_receipt
        or not binding["task_id"]
        or binding["task_generation"] is None
        or binding["queue_event_id"] != norm_event_id
    ):
        return None

    w_task_id = str(worker.get("task_id") or "").strip()
    w_task_gen = _strict_positive_int(worker.get("task_generation"))
    w_queue_id = str(worker.get("queue_event_id") or "").strip()
    if (
        w_task_id != binding["task_id"]
        or w_task_gen != binding["task_generation"]
        or w_queue_id != norm_event_id
    ):
        return None

    q_intent = queue_record.get("intent")
    if not isinstance(q_intent, Mapping):
        return None
    if (
        str(q_intent.get("task_id") or "").strip() != binding["task_id"]
        or _strict_positive_int(q_intent.get("task_generation")) != binding["task_generation"]
    ):
        return None
    q_intent_meta = (
        q_intent.get("metadata")
        if isinstance(q_intent.get("metadata"), Mapping)
        else {}
    )
    q_intent_receipt = str(
        q_intent.get("recovery_receipt_id")
        or q_intent_meta.get("recovery_receipt_id")
        or ""
    ).strip()
    if q_intent_receipt != candidate_receipt:
        return None
    return candidate_receipt


def _worker_record_from_runtime_launch_marker(
    config: dict[str, Any],
    intent: Mapping[str, Any],
    marker: Mapping[str, Any],
    status_path: Path,
) -> dict[str, Any] | None:
    snapshot = intent.get("request_snapshot")
    if not isinstance(snapshot, dict):
        return None
    binding = _validate_launch_intent_binding(intent=intent, marker=marker)
    if binding["identity_conflict"]:
        return None
    run_id = str(marker.get("run_id") or "")
    task_id = binding["task_id"] or ""
    queue_event_id = binding["queue_event_id"]
    raw_pid = marker.get("pid")
    pid = (
        raw_pid
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0
        else None
    )
    raw_marker_ticks = marker.get("pid_start_ticks")
    marker_pid_start_ticks = (
        raw_marker_ticks
        if isinstance(raw_marker_ticks, int)
        and not isinstance(raw_marker_ticks, bool)
        and raw_marker_ticks > 0
        else None
    )
    pid_start_ticks: int | None = None
    if pid is not None:
        if pid_is_alive(pid):
            reread_ticks = worker_pid_start_ticks(pid)
            if reread_ticks is None:
                if pid_is_alive(pid):
                    return None
                pid = None
            elif marker_pid_start_ticks is not None and reread_ticks != marker_pid_start_ticks:
                pid = None
            else:
                pid_start_ticks = reread_ticks
        else:
            pid = None
    marker_status = str(marker.get("status") or "").lower()
    if marker_status == "completed":
        worker_status = "completed"
    elif marker_status in {"failed", "terminated", "cancelled"}:
        worker_status = "failed"
    elif pid is not None:
        worker_status = "running"
    else:
        worker_status = "failed"
    started_at = str(marker.get("started_at") or intent.get("prepared_at") or utc_now())
    started_dt = _parse_iso_utc(started_at) or datetime.now(timezone.utc)
    metadata = snapshot.get("metadata")
    metadata = deepcopy(metadata) if isinstance(metadata, dict) else {}
    runtime_paths = worker_runtime_paths(config, run_id)
    metadata.update(
        {
            "heartbeat_path": str(runtime_paths["heartbeat_path"]),
            "runner_status_path": str(status_path),
            "launch_recovered": True,
        }
    )
    task_generation = binding["task_generation"]
    recovery_receipt_id: str | None = (
        binding["recovery_receipt_id"]
        if (
            not binding["receipt_conflict"]
            and binding["recovery_receipt_id"]
            and task_id
            and queue_event_id
            and task_generation is not None
        )
        else None
    )
    provider = str(intent.get("provider") or snapshot.get("provider") or "")
    agent_id = str(intent.get("agent_id") or snapshot.get("agent_id") or provider)
    process_generation = (
        worker_process_generation_id(
            task_id=task_id,
            worker_run_id=run_id,
            queue_event_id=str(queue_event_id or ""),
            pid=pid,
            pid_start_ticks=pid_start_ticks,
        )
        if task_id and queue_event_id and pid is not None and pid_start_ticks is not None
        else None
    )
    return {
        "run_id": run_id,
        "provider": provider,
        "agent_id": agent_id,
        "logical_agent_id": str(metadata.get("logical_agent_id") or agent_id),
        "dispatch_slot_id": metadata.get("dispatch_slot_id"),
        "dispatch_slot": metadata.get("dispatch_slot"),
        "account": provider_account_id(config, provider),
        "task_id": task_id,
        "task_generation": task_generation,
        "session_id": None,
        "mode": snapshot.get("delivery_mode"),
        "status": worker_status,
        "last_event_at": utc_now(),
        "last_heartbeat_at": marker.get("last_heartbeat_at"),
        "lease_acquired_at": _isoformat_utc(started_dt),
        "lease_expires_at": worker_lease_expiry(config, started_dt),
        "deferred_action": None,
        "resume_token": None,
        "pr_url": None,
        "session_url": None,
        "attempt_count": max(1, int(intent.get("attempt_count") or 1)),
        "queue_event_id": queue_event_id,
        "command": deepcopy(marker.get("command") or []),
        "log_path": None,
        "payload_path": None,
        "workspace_mode": metadata.get("workspace_mode"),
        "workspace_path": metadata.get("workspace_path"),
        "workspace_branch": metadata.get("workspace_branch"),
        "workspace_repository_id": metadata.get("workspace_repository_id"),
        "workspace_source_root": metadata.get("workspace_source_root"),
        "workspace_base_ref": metadata.get("workspace_base_ref"),
        "work_progress_snapshot": {},
        "last_commit_progress_at": None,
        "last_work_progress_at": None,
        "commit_progress_count": 0,
        "status_root": metadata.get("status_root"),
        "status_command_runtime": metadata.get("status_command_runtime"),
        "task_state_identity": deepcopy(metadata.get("task_state_identity")),
        "pid": pid,
        "pid_start_ticks": pid_start_ticks,
        "process_generation": process_generation,
        "heartbeat_path": str(runtime_paths["heartbeat_path"]),
        "runner_status_path": str(status_path),
        "notes": "Recovered from a durable pre-launch reservation intent.",
        "metadata": metadata,
        "request_snapshot": deepcopy(snapshot),
        "recovery_receipt_id": recovery_receipt_id or None,
        "parent_run_id": intent.get("parent_run_id"),
        "retry_count": max(0, int(intent.get("attempt_count") or 1) - 1),
        "next_retry_at": None,
        "last_error": (
            None
            if worker_status != "failed"
            else "Reserved launch marker was terminal or its exact process generation was no longer live."
        ),
    }


def _clear_stale_runtime_phase_launch_intent(
    config: dict[str, Any],
    *,
    phase_name: str,
    reservation_token: str,
    intent: Mapping[str, Any],
    marker_count: int,
    runtime_admission_locked: bool = False,
) -> bool:
    """Clear an unchanged stale intent after a conclusive zero-process scan.

    Callers that already own the canonical runtime-admission lock may set
    ``runtime_admission_locked``.  This is needed by runtime promotion, which
    owns that lock across its stop/drain/migrate transaction and therefore
    cannot acquire the non-reentrant file lock a second time.
    """

    cleared = False
    lock = (
        nullcontext()
        if runtime_admission_locked
        else _measured_runtime_state_lock(config)
    )
    with lock:
        current = load_runtime_state(config)
        reservation = _runtime_phase_reservation_record(
            current,
            phase_name,
            reservation_token,
        )
        if (
            reservation is None
            or isinstance(reservation.get("launch_receipt"), Mapping)
            or reservation.get("launch_intent") != dict(intent)
        ):
            return False
        reservations = current.setdefault("supervisor", {}).setdefault(
            "runtime_phase_reservations",
            {},
        )
        reservations.pop(phase_name, None)
        if not reservations:
            current["supervisor"].pop("runtime_phase_reservations", None)
        save_runtime_state(config, current)
        cleared = True

    if cleared:
        write_activity_log(
            config,
            {
                "type": "runtime_phase_launch_intent_expired",
                "phase": phase_name,
                "task_id": intent.get("task_id"),
                "queue_event_id": intent.get("queue_event_id"),
                "marker_count": max(0, int(marker_count)),
                "message": (
                    "Cleared a stale reserved-phase launch intent after an exact "
                    "task/agent /proc scan proved that no worker-runner process "
                    "remained live."
                ),
            },
        )
    return cleared


def _runtime_launch_worker_is_conclusively_exited(
    worker: Mapping[str, Any],
    *,
    adopted_marker: Mapping[str, Any] | None = None,
) -> bool:
    """Return True only when exact process or terminal evidence proves the launch exited."""
    identity = worker_process_identity(worker)
    if identity is not None:
        pid = identity["pid"]
        if not pid_is_alive(pid):
            return True
        current_ticks = worker_pid_start_ticks(pid)
        if current_ticks is None:
            return not pid_is_alive(pid)
        return current_ticks != identity["pid_start_ticks"]
    raw_pid = worker.get("pid")
    if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
        if not pid_is_alive(raw_pid):
            return True
        raw_ticks = worker.get("pid_start_ticks")
        if (
            isinstance(raw_ticks, int)
            and not isinstance(raw_ticks, bool)
            and raw_ticks > 0
        ):
            current_ticks = worker_pid_start_ticks(raw_pid)
            if current_ticks is None:
                return not pid_is_alive(raw_pid)
            return current_ticks != raw_ticks
        return False
    if isinstance(adopted_marker, Mapping):
        marker_pid = adopted_marker.get("pid")
        if isinstance(marker_pid, int) and not isinstance(marker_pid, bool) and marker_pid > 0:
            if not pid_is_alive(marker_pid):
                return True
            marker_ticks = adopted_marker.get("pid_start_ticks")
            if (
                isinstance(marker_ticks, int)
                and not isinstance(marker_ticks, bool)
                and marker_ticks > 0
            ):
                current_ticks = worker_pid_start_ticks(marker_pid)
                if current_ticks is None:
                    return not pid_is_alive(marker_pid)
                return current_ticks != marker_ticks
            return False
    terminal_statuses = {"completed", "failed", "terminated", "cancelled"}
    for raw_status in (
        worker.get("status"),
        worker.get("runner_status"),
        adopted_marker.get("status") if isinstance(adopted_marker, Mapping) else None,
    ):
        if str(raw_status or "").strip().lower() in terminal_statuses:
            return True
    return False


def _launch_binding_matches_identity(
    binding: Mapping[str, Any],
    *,
    intent: Mapping[str, Any],
    worker: Mapping[str, Any],
    expected_event_id: str | None = None,
) -> bool:
    """Return True only when intent and worker agree on exact task, queue, and generation."""
    if binding.get("identity_conflict"):
        return False
    bound_task_id = str(binding.get("task_id") or "").strip()
    bound_event_id = str(binding.get("queue_event_id") or "").strip()
    if not bound_task_id or not bound_event_id:
        return False
    if expected_event_id is not None and bound_event_id != expected_event_id:
        return False
    if (
        str(intent.get("task_id") or "").strip() != bound_task_id
        or str(intent.get("queue_event_id") or "").strip() != bound_event_id
        or str(worker.get("task_id") or "").strip() != bound_task_id
        or str(worker.get("queue_event_id") or "").strip() != bound_event_id
    ):
        return False
    bound_gen = binding.get("task_generation")
    if bound_gen is not None and (
        _strict_positive_int(intent.get("task_generation")) != bound_gen
        or _strict_positive_int(worker.get("task_generation")) != bound_gen
    ):
        return False
    return True


def _recover_runtime_phase_reservation(
    config: dict[str, Any],
    phase_name: str,
    *,
    runtime_admission_locked: bool = False,
) -> bool | None:
    """Adopt a launched worker before allowing a reserved phase to repeat.

    ``None`` means there is no recoverable prior reservation and the caller may
    start a new phase. ``False`` retains an unresolved launch intent fail
    closed. ``True`` means the exact worker/queue lease was adopted.
    """

    lock = (
        nullcontext()
        if runtime_admission_locked
        else _measured_runtime_state_lock(config)
    )
    cleared_legacy = False
    with lock:
        current = load_runtime_state(config)
        reservations = current.setdefault("supervisor", {}).setdefault(
            "runtime_phase_reservations",
            {},
        )
        reservation = reservations.get(phase_name)
        if not isinstance(reservation, dict):
            return None
        reservation_snapshot = deepcopy(reservation)
        intent = reservation_snapshot.get("launch_intent")
        if not isinstance(intent, Mapping):
            # Older/non-launch reservations have no external side effect to
            # adopt. A singleton restart may safely discard that stale token.
            reservations.pop(phase_name, None)
            if not reservations:
                current["supervisor"].pop("runtime_phase_reservations", None)
            save_runtime_state(config, current)
            cleared_legacy = True
        else:
            snapshot_receipt = reservation_snapshot.get("launch_receipt")
            if snapshot_receipt is not None:
                snapshot_receipt_worker = (
                    snapshot_receipt.get("worker")
                    if isinstance(snapshot_receipt, Mapping)
                    else None
                )
                if not isinstance(snapshot_receipt, Mapping) or not isinstance(
                    snapshot_receipt_worker, Mapping
                ):
                    return False
                pre_binding = _validate_launch_intent_binding(
                    intent=intent,
                    worker=snapshot_receipt_worker,
                )
                if not _launch_binding_matches_identity(
                    pre_binding,
                    intent=intent,
                    worker=snapshot_receipt_worker,
                ):
                    return False
                snapshot_event_id = str(pre_binding["queue_event_id"])
            else:
                snapshot_event_id = str(intent.get("queue_event_id") or "").strip()
            snapshot_queue_events = (
                (current.get("queue") or {}).get("events")
                if isinstance(current.get("queue"), Mapping)
                else None
            )
            queue_record_snapshot = (
                deepcopy(snapshot_queue_events.get(snapshot_event_id))
                if snapshot_event_id and isinstance(snapshot_queue_events, Mapping)
                else None
            )

    if cleared_legacy:
        return None

    receipt = reservation_snapshot.get("launch_receipt")
    receipt_worker = receipt.get("worker") if isinstance(receipt, Mapping) else None
    worker = deepcopy(receipt_worker) if isinstance(receipt_worker, Mapping) else None
    adopted_marker: Mapping[str, Any] | None = None
    adopted_from_marker = False
    if worker is None:
        marker_candidates = _runtime_launch_marker_candidates(config, intent)
        process_candidates, process_scan_conclusive = (
            _runtime_launch_process_candidates(config, intent)
        )
        if not process_scan_conclusive:
            return False

        candidate: tuple[dict[str, Any], Path] | None = None
        if len(process_candidates) == 1:
            process_marker, process_status_path = process_candidates[0]
            process_run_id = str(process_marker.get("run_id") or "")
            matching_markers = [
                item
                for item in marker_candidates
                if str(item[0].get("run_id") or "") == process_run_id
            ]
            candidate = (
                matching_markers[0]
                if len(matching_markers) == 1
                else (process_marker, process_status_path)
            )
        elif len(process_candidates) > 1:
            # More than one exact task/agent worker wrapper is real ambiguity,
            # not merely stale marker debris. Preserve the reservation until
            # operators or process exit reduce it to one generation.
            return False
        elif len(marker_candidates) == 1 and _runtime_launch_marker_is_terminal_or_dead(
            marker_candidates[0][0]
        ):
            # A unique post-intent terminal/dead marker is sufficient to
            # recover the terminal outcome. A marker that still claims a live
            # worker must match an exact post-intent /proc generation above;
            # uniqueness alone never authorizes a new queue lease binding.
            candidate = marker_candidates[0]
        elif not _runtime_launch_intent_is_stale(config, intent):
            # The runner may not have written its first marker yet. The bounded
            # grace avoids a duplicate launch during ordinary spawn latency.
            return False
        else:
            reservation_token = str(reservation_snapshot.get("token") or "")
            if not _clear_stale_runtime_phase_launch_intent(
                config,
                phase_name=phase_name,
                reservation_token=reservation_token,
                intent=intent,
                marker_count=len(marker_candidates),
                runtime_admission_locked=runtime_admission_locked,
            ):
                return False
            return None

        if candidate is None:
            return False
        marker, status_path = candidate
        adopted_marker = marker
        adopted_from_marker = True
        worker = _worker_record_from_runtime_launch_marker(
            config,
            intent,
            marker,
            status_path,
        )
        if worker is None:
            return False
    else:
        update_worker_runtime_markers(worker)

    run_id = str(worker.get("run_id") or "").strip()
    pre_binding = _validate_launch_intent_binding(
        intent=intent,
        marker=adopted_marker,
        worker=worker,
    )
    if not run_id or not _launch_binding_matches_identity(
        pre_binding,
        intent=intent,
        worker=worker,
    ):
        return False
    event_id = str(pre_binding["queue_event_id"])

    reservation_token = str(reservation_snapshot.get("token") or "")
    adopted = False
    allow_post_adoption_sync = False
    reconciled_obsolete_info: dict[str, Any] | None = None
    adopted_worker_snapshot: dict[str, Any] | None = None
    lock = (
        nullcontext()
        if runtime_admission_locked
        else _measured_runtime_state_lock(config)
    )
    with lock:
        current = load_runtime_state(config)
        current_reservation = _runtime_phase_reservation_record(
            current,
            phase_name,
            reservation_token,
        )
        if (
            current_reservation is None
            or current_reservation.get("launch_intent")
            != reservation_snapshot.get("launch_intent")
            or current_reservation.get("launch_receipt")
            != reservation_snapshot.get("launch_receipt")
        ):
            return False
        live_queue_events = (
            (current.get("queue") or {}).get("events")
            if isinstance(current.get("queue"), Mapping)
            else None
        )
        queue_record = (
            live_queue_events.get(event_id)
            if isinstance(live_queue_events, Mapping)
            else None
        )
        if not isinstance(queue_record, dict):
            return False
        if snapshot_event_id and (
            event_id != snapshot_event_id
            or queue_record_snapshot is None
            or queue_record != queue_record_snapshot
        ):
            return False
        adopted_worker = deepcopy(worker)
        binding = _validate_launch_intent_binding(
            intent=intent,
            marker=adopted_marker,
            worker=adopted_worker,
            queue_record=queue_record,
            event_id=event_id,
        )
        if not _launch_binding_matches_identity(
            binding,
            intent=intent,
            worker=adopted_worker,
            expected_event_id=event_id,
        ):
            return False
        if (
            isinstance(queue_record.get("intent"), Mapping)
            and binding["task_generation"] is not None
        ):
            q_ok, _ = validated_queue_intent_binding(
                queue_record,
                event_id=event_id,
                task_id=binding["task_id"],
                task_generation=binding["task_generation"],
            )
            if not q_ok:
                return False
        active_statuses = normalized_status_set(
            ready_dispatch_settings(config).get("active_worker_statuses"),
            ["running", "waiting_approval"],
        )
        workers_map = (
            current.get("workers")
            if isinstance(current.get("workers"), Mapping)
            else {}
        )
        existing_self = workers_map.get(run_id)
        self_active = (
            isinstance(existing_self, Mapping)
            and str(existing_self.get("status") or "").strip() in active_statuses
        )
        q_status = str(queue_record.get("status") or "").strip()
        q_run_id = str(queue_record.get("run_id") or "").strip()
        q_lease_owner = str(queue_record.get("lease_owner") or "").strip()
        obsolete_reason = ""
        winning_run_id = ""
        if q_status in {"completed", "failed"}:
            if (
                not isinstance(queue_record.get("intent"), Mapping)
                or binding["task_generation"] is None
                or binding["receipt_conflict"]
            ):
                return False
            obsolete_reason = f"queue_already_{q_status}"
            winning_run_id = q_run_id or q_lease_owner
        elif q_status in {"started", "waiting_approval"} and (
            q_run_id != run_id or q_lease_owner != run_id
        ):
            if (
                not isinstance(queue_record.get("intent"), Mapping)
                or binding["task_generation"] is None
                or binding["receipt_conflict"]
            ):
                return False
            winner_worker = workers_map.get(q_run_id) if q_run_id else None
            if (
                q_run_id
                and q_run_id == q_lease_owner
                and isinstance(winner_worker, Mapping)
                and str(winner_worker.get("run_id") or "").strip() == q_run_id
                and str(winner_worker.get("queue_event_id") or "").strip() == event_id
                and str(winner_worker.get("task_id") or "").strip() == binding["task_id"]
                and _strict_positive_int(winner_worker.get("task_generation"))
                == binding["task_generation"]
            ):
                obsolete_reason = "superseded_by_competing_queue_run"
                winning_run_id = q_run_id
            else:
                return False

        if obsolete_reason:
            if (
                self_active
                or not _runtime_launch_worker_is_conclusively_exited(
                    worker,
                    adopted_marker=adopted_marker,
                )
            ):
                return False
            reservations = current.setdefault("supervisor", {}).setdefault(
                "runtime_phase_reservations",
                {},
            )
            reservations.pop(phase_name, None)
            if not reservations:
                current["supervisor"].pop("runtime_phase_reservations", None)
            save_runtime_state(config, current)
            reconciled_obsolete_info = {
                "type": "runtime_phase_launch_reservation_reconciled",
                "phase": phase_name,
                "task_id": binding["task_id"],
                "queue_event_id": event_id,
                "worker_run_id": run_id,
                "queue_status": q_status,
                "winning_run_id": winning_run_id or None,
                "reservation_token": reservation_token,
                "reason": obsolete_reason,
                "message": (
                    f"Reconciled conclusively exited reserved-phase launch {run_id} "
                    f"for {event_id} ({obsolete_reason}) while preserving queue and winner state."
                ),
            }
        else:
            if q_status in {"started", "waiting_approval"}:
                if q_run_id != run_id or q_lease_owner != run_id:
                    return False
            elif q_status not in {"", "queued", "pending", "retry_backoff"}:
                return False
            elif (q_run_id and q_run_id != run_id) or (
                q_lease_owner and q_lease_owner != run_id
            ):
                return False
            bound_task_id = str(binding.get("task_id") or "").strip()
            if run_id in workers_map:
                if not isinstance(existing_self, dict):
                    return False
                if str(existing_self.get("run_id") or "").strip() != run_id:
                    return False
                persisted_binding = _validate_launch_intent_binding(
                    intent=intent,
                    marker=adopted_marker,
                    worker=existing_self,
                    queue_record=queue_record,
                    event_id=event_id,
                )
                if (
                    not _launch_binding_matches_identity(
                        persisted_binding,
                        intent=intent,
                        worker=existing_self,
                        expected_event_id=event_id,
                    )
                    or persisted_binding["task_id"] != binding["task_id"]
                    or persisted_binding["queue_event_id"] != binding["queue_event_id"]
                    or persisted_binding["task_generation"] != binding["task_generation"]
                    or persisted_binding["receipt_conflict"]
                ):
                    return False
            for existing_run_id, existing_worker in workers_map.items():
                if not isinstance(existing_worker, Mapping):
                    continue
                norm_existing_key = str(existing_run_id or "").strip()
                if norm_existing_key == run_id:
                    continue
                if str(existing_worker.get("run_id") or "").strip() == run_id:
                    return False
                existing_qid = str(existing_worker.get("queue_event_id") or "").strip()
                existing_tid = str(existing_worker.get("task_id") or "").strip()
                if str(existing_worker.get("status") or "").strip() in active_statuses and (
                    existing_qid == event_id
                    or (bound_task_id and existing_tid == bound_task_id)
                ):
                    return False
            verified_receipt_id = _verified_adopted_recovery_receipt_id(
                worker=adopted_worker,
                intent=intent,
                queue_record=queue_record,
                event_id=event_id,
                marker=adopted_marker,
                adopted_from_marker=adopted_from_marker,
            )
            if run_id in workers_map:
                existing_worker_binding = _validate_launch_intent_binding(
                    intent={},
                    worker=existing_self,
                )
                if (
                    existing_worker_binding["identity_conflict"]
                    or existing_worker_binding["receipt_conflict"]
                ):
                    return False
                existing_receipt = existing_worker_binding["recovery_receipt_id"]
                if existing_worker_binding["has_any_receipt"] and (
                    not existing_receipt
                    or verified_receipt_id is None
                    or existing_receipt != verified_receipt_id
                ):
                    return False
                persisted_verified_receipt_id = _verified_adopted_recovery_receipt_id(
                    worker=existing_self,
                    intent=intent,
                    queue_record=queue_record,
                    event_id=event_id,
                    marker=adopted_marker,
                    adopted_from_marker=False,
                )
                if persisted_verified_receipt_id != verified_receipt_id:
                    return False
            adopted_worker["recovery_receipt_id"] = verified_receipt_id
            allow_post_adoption_sync = (
                not binding["identity_conflict"]
                and not binding["receipt_conflict"]
                and (not binding["has_any_receipt"] or verified_receipt_id is not None)
            )
            current.setdefault("workers", {}).setdefault(run_id, adopted_worker)
            persisted_worker = current["workers"][run_id]
            if verified_receipt_id and not str(persisted_worker.get("recovery_receipt_id") or "").strip():
                persisted_worker["recovery_receipt_id"] = verified_receipt_id
            worker_status = str(persisted_worker.get("status") or "running")
            if worker_status == "waiting_approval":
                queue_record["status"] = "waiting_approval"
            elif worker_status == "completed":
                queue_record["status"] = "completed"
            elif worker_status in {"failed", "terminated", "cancelled"}:
                queue_record["status"] = "failed"
            else:
                queue_record["status"] = "started"
            queue_record["run_id"] = run_id
            queue_record["lease_owner"] = run_id
            queue_record["lease_acquired_at"] = persisted_worker.get("lease_acquired_at") or utc_now()
            queue_record["lease_expires_at"] = persisted_worker.get("lease_expires_at") or queue_lease_expiry(config)
            queue_record["processed_at"] = queue_record.get("processed_at") or utc_now()
            queue_record.pop("requeue_reason", None)
            queue_record.pop("requeued_at", None)
            queue_record["attempt_count"] = max(
                int(queue_record.get("attempt_count", 0) or 0),
                int(intent.get("attempt_count", 1) or 1),
            )
            if verified_receipt_id:
                queue_record["recovery_receipt_id"] = verified_receipt_id
                record_recovery_retry_lineage_start(
                    current, queue_record, persisted_worker
                )
            elif (
                str(persisted_worker.get("parent_run_id") or "").strip()
                or DISPATCH_RETRY_LINEAGE_KEY in queue_record
            ):
                record_dispatch_retry_lineage_start(
                    current, queue_record, persisted_worker
                )
            record_worker_runtime_measurement(
                config,
                current,
                "worker_launch_recovered",
                {"workers_started": 1, "queue_leases_started": 1},
                details={
                    "worker_run_id": run_id,
                    "queue_event_id": event_id,
                    "task_id": persisted_worker.get("task_id"),
                    "agent_id": persisted_worker.get("agent_id"),
                    "provider": persisted_worker.get("provider"),
                },
                emit_activity=False,
            )
            reservations = current.setdefault("supervisor", {}).setdefault(
                "runtime_phase_reservations",
                {},
            )
            reservations.pop(phase_name, None)
            if not reservations:
                current["supervisor"].pop("runtime_phase_reservations", None)
            adopted_worker_snapshot = deepcopy(persisted_worker)
            save_runtime_state(config, current)
            adopted = True

    if reconciled_obsolete_info is not None:
        write_activity_log(config, reconciled_obsolete_info)
        return None

    if adopted:
        log_worker = adopted_worker_snapshot or worker
        write_activity_log(
            config,
            {
                "type": "worker_launch_recovered",
                "task_id": log_worker.get("task_id"),
                "target_agent": display_name_for(config, str(log_worker.get("agent_id") or "")),
                "provider": log_worker.get("provider"),
                "message": (
                    "Adopted the exact worker process/queue lease from a durable "
                    "reserved-phase launch intent after supervisor interruption."
                ),
                "queue_event_id": event_id,
                "worker_run_id": run_id,
                "pid": log_worker.get("pid"),
                "pid_start_ticks": log_worker.get("pid_start_ticks"),
                "process_generation": log_worker.get("process_generation"),
            },
        )
        event = intent.get("event")
        if isinstance(event, dict) and allow_post_adoption_sync:
            sync_dispatched_task_status(
                config,
                event,
                run_id=run_id,
                workspace_path=log_worker.get("workspace_path")
                or config_path(config, "status_file").parent,
            )
    return adopted


def _terminate_processes_started_by_failed_phase(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> None:
    """Fail closed if a slow phase launched a process but lost its state CAS."""

    prior_workers = before.get("workers") if isinstance(before, Mapping) else {}
    prior_workers = prior_workers if isinstance(prior_workers, Mapping) else {}
    next_workers = after.get("workers") if isinstance(after, Mapping) else {}
    next_workers = next_workers if isinstance(next_workers, Mapping) else {}
    for run_id, worker in next_workers.items():
        if not isinstance(worker, Mapping):
            continue
        prior = prior_workers.get(run_id)
        prior_generation = (
            str(prior.get("process_generation") or "")
            if isinstance(prior, Mapping)
            else ""
        )
        next_generation = str(worker.get("process_generation") or "")
        if next_generation and next_generation != prior_generation:
            terminate_worker_process_generation(worker)


def _safe_load_canonical_task(
    config: Mapping[str, Any],
    task_map: Mapping[str, Any],
    task_id: str,
) -> Mapping[str, Any] | None:
    try:
        st = load_status(dict(config))
        return canonical_task_with_archive_proof(
            dict(config), task_index_from_status(dict(config), st).get(task_id), state=st,
        )
    except KeyError:
        if not (config.get("paths") and isinstance(config["paths"], Mapping) and config["paths"].get("status_file")):
            return task_map.get(task_id)
        return None
    except Exception:
        return None


def _safe_load_canonical_status(config: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a fresh canonical task-state read, or ``None`` on any failure.

    Used to give ``active_worker_governance_lease_decision`` the same-cycle
    canonical ``archive_receipts``/``terminal_facts`` it needs to validate a
    physical archive snapshot, without a second unrelated disk root.
    """

    try:
        return load_status(dict(config))
    except Exception:
        return None


# A reserved phase is allowed to lose its CAS: a concurrent writer wins and the
# next cycle redoes the work.  A phase that loses it *every* cycle is a stall,
# not contention -- and the only trace it leaves is one activity-log line, while
# cycle metrics still report the phase as executed and the watchdog still reports
# the supervisor healthy.  Track consecutive discards per phase so that case
# becomes visible on the supervisor's own console.
SUSTAINED_PHASE_DISCARD_THRESHOLD = 3
_PHASE_DISCARD_STREAKS: dict[str, int] = {}


def record_reserved_phase_outcome(phase_name: str, *, committed: bool) -> int:
    """Return the consecutive-discard streak for one reserved phase."""

    if committed:
        _PHASE_DISCARD_STREAKS.pop(phase_name, None)
        return 0
    streak = _PHASE_DISCARD_STREAKS.get(phase_name, 0) + 1
    _PHASE_DISCARD_STREAKS[phase_name] = streak
    return streak


def _run_reserved_runtime_phase(
    config: dict[str, Any],
    phase_name: str,
    operation: Any,
) -> bool:
    """Run slow runtime I/O between a token reservation and whole-state CAS.

    The singleton supervisor first publishes a bounded reservation in a short
    exclusive transaction. Slow process, worktree, git, marker, and prune I/O
    then mutates a detached snapshot with activity/status side effects deferred.
    A second short transaction commits that snapshot only when the reservation
    and every runtime byte still match. A concurrent writer therefore wins; a
    process launched by the losing phase is terminated by exact PID generation.
    """

    reservation_token = new_runtime_id(f"phase-{phase_name}")
    existing_reservation = False
    with _measured_runtime_state_lock(config):
        baseline = load_runtime_state(config)
        reservations = baseline.setdefault("supervisor", {}).setdefault(
            "runtime_phase_reservations",
            {},
        )
        existing_reservation = isinstance(reservations.get(phase_name), dict)
        if not existing_reservation:
            reserved = deepcopy(baseline)
            reserved_reservations = reserved.setdefault("supervisor", {}).setdefault(
                "runtime_phase_reservations",
                {},
            )
            reserved_reservations[phase_name] = {
                "token": reservation_token,
                "reserved_at": utc_now(),
            }
            save_runtime_state(config, reserved)
    if existing_reservation:
        recovery_result = _recover_runtime_phase_reservation(config, phase_name)
        if recovery_result is not None:
            return recovery_result
        # Recovery proved that the previous token had no external launch to
        # adopt. Reserve and run a fresh phase now so quota/auth fallback or
        # reassignment is not delayed for another supervisor cadence.
        return _run_reserved_runtime_phase(config, phase_name, operation)

    reserved_digest = _runtime_state_cas_digest(reserved)
    scratch = deepcopy(reserved)
    phase_context = {
        "phase_name": phase_name,
        "reservation_token": reservation_token,
        "expected_digest": reserved_digest,
    }

    deferred_dispatches: list[tuple[dict[str, Any], str | None, str | None]] = []
    deferred_terminations: list[tuple[int, int]] = []
    deferred_archives: list[dict[str, Any]] = []
    deferred_activity_events: list[tuple[dict[str, Any], dict[str, Any]]] = []
    deferred_materializations: list[_WorkerRecoveryMaterialization] = []
    dispatch_token = _DEFERRED_DISPATCH_STATUS_SYNCS.set(deferred_dispatches)
    termination_token = _DEFERRED_WORKER_TERMINATIONS.set(deferred_terminations)
    archive_token = _DEFERRED_AUTO_COMMIT_ARCHIVES.set(deferred_archives)
    activity_token = _DEFERRED_ACTIVITY_EVENTS.set(deferred_activity_events)
    materialization_token = _DEFERRED_WORKER_RECOVERY_MATERIALIZATIONS.set(
        deferred_materializations
    )
    phase_token = _RUNTIME_PHASE_RESERVATION.set(reservation_token)
    phase_context_token = _RUNTIME_PHASE_CONTEXT.set(phase_context)
    phase_error: BaseException | None = None
    changed = False
    try:
        changed = bool(operation(scratch))
    except BaseException as exc:  # the reservation must be cleared before isolation
        phase_error = exc
    finally:
        _RUNTIME_PHASE_CONTEXT.reset(phase_context_token)
        _RUNTIME_PHASE_RESERVATION.reset(phase_token)
        _DEFERRED_WORKER_RECOVERY_MATERIALIZATIONS.reset(materialization_token)
        _DEFERRED_DISPATCH_STATUS_SYNCS.reset(dispatch_token)
        _DEFERRED_WORKER_TERMINATIONS.reset(termination_token)
        _DEFERRED_AUTO_COMMIT_ARCHIVES.reset(archive_token)
        _DEFERRED_ACTIVITY_EVENTS.reset(activity_token)

    committed = False
    launch_recovery_pending = False
    rejection_reason = "runtime_digest_or_reservation_changed"
    with _measured_runtime_state_lock(config):
        current = load_runtime_state(config)
        current_reservation = (
            ((current.get("supervisor") or {}).get("runtime_phase_reservations") or {})
            .get(phase_name, {})
        )
        cas_matches = (
            isinstance(current_reservation, Mapping)
            and current_reservation.get("token") == reservation_token
            and _runtime_state_cas_digest(current)
            == str(phase_context.get("expected_digest") or "")
        )
        if phase_error is None and cas_matches:
            rejection_reason = "canonical_transition_revalidation_failed"
            status_file = (
                config.get("paths", {}).get("status_file")
                if isinstance(config.get("paths"), Mapping)
                else None
            )
            task_lock = (
                canonical_task_state_lock_file(status_file, shared=True)
                if status_file
                else nullcontext()
            )
            with task_lock:
                has_log_path = (
                    bool((config.get("paths") or {}).get("activity_log"))
                    if isinstance(config.get("paths"), Mapping)
                    else False
                )
                disk_events = recent_governance_activity_events(dict(config))
                fresh_events = disk_events if has_log_path else (disk_events or [])

                if deferred_terminations:
                    now_dt = datetime.now(timezone.utc)
                    for term_pid, term_ticks in deferred_terminations:
                        target_worker = None
                        for candidate_worker in itertools.chain(
                            (reserved.get("workers") or {}).values(),
                            (scratch.get("workers") or {}).values(),
                        ):
                            if (
                                isinstance(candidate_worker, Mapping)
                                and int(candidate_worker.get("pid") or 0) == term_pid
                            ):
                                target_worker = candidate_worker
                                break
                        if target_worker is None:
                            cas_matches = False
                            break
                        if (
                            term_ticks is not None
                            and target_worker.get("pid_start_ticks") is not None
                            and int(term_ticks) != int(target_worker.get("pid_start_ticks"))
                        ):
                            cas_matches = False
                            break

                        t_id = str(target_worker.get("task_id") or "")
                        if t_id:
                            fresh_task = _safe_load_canonical_task(config, {}, t_id)
                            if fresh_task is None:
                                cas_matches = False
                                break
                            if fresh_task.get("review_decision_intent") not in (None, {}, []):
                                cas_matches = False
                                break

                            # Reason-specific termination validation:
                            # 1. Genuine lease expiry / progress timeout
                            is_lease_expired = worker_lease_is_expired(config, target_worker, now_dt)

                            # 2. Task generation fence advanced
                            is_gen_fence = not worker_matches_current_task_generation(target_worker, fresh_task)

                            # 3. Governance lease decision (responsibility transfer, authorized cancellation, terminal status)
                            fresh_decision = active_worker_governance_lease_decision(
                                config,
                                target_worker,
                                fresh_task,
                                activity_events=fresh_events,
                                state=_safe_load_canonical_status(config),
                            )
                            is_gov_terminate = fresh_decision.get("action") == "terminate"

                            if not (is_lease_expired or is_gen_fence or is_gov_terminate):
                                cas_matches = False
                                break
                        else:
                            if not worker_lease_is_expired(config, target_worker, now_dt):
                                cas_matches = False
                                break

                if cas_matches:
                    res_workers = reserved.get("workers") or {}
                    scr_workers = scratch.get("workers") or {}
                    res_queue = (reserved.get("queue") or {}).get("events") or {}
                    scr_queue = (scratch.get("queue") or {}).get("events") or {}

                    for r_id, r_worker in res_workers.items():
                        if not isinstance(r_worker, Mapping):
                            continue
                        s_worker = scr_workers.get(r_id)
                        r_status = str(r_worker.get("status") or "")
                        s_status = str((s_worker or {}).get("status") or "")
                        q_ev_id = r_worker.get("queue_event_id")
                        q_res_status = str((res_queue.get(q_ev_id) or {}).get("status") or "")
                        q_scr_status = str((scr_queue.get(q_ev_id) or {}).get("status") or "")

                        transitioned_to_superseded = (
                            r_status != "superseded" and s_status == "superseded"
                        )
                        superseded_queue_cleanup = (
                            s_status == "superseded"
                            and bool(q_ev_id)
                            and q_res_status != "completed"
                            and q_scr_status == "completed"
                        )

                        transitioned_to_completed = (
                            r_status != "completed"
                            and (s_status == "completed" or (s_worker is None and q_scr_status == "completed"))
                        )
                        queue_transitioned_to_completed = (
                            bool(q_ev_id)
                            and q_res_status != "completed"
                            and q_scr_status == "completed"
                        )

                        t_id = str(r_worker.get("task_id") or "")
                        if not t_id:
                            continue

                        if transitioned_to_superseded or superseded_queue_cleanup:
                            fresh_status = _safe_load_canonical_status(config)
                            fresh_thin_task = (
                                task_index_from_status(config, fresh_status).get(t_id)
                                if isinstance(fresh_status, Mapping)
                                else None
                            )
                            fresh_task = canonical_task_with_archive_proof(
                                config, fresh_thin_task, state=fresh_status
                            )
                            if fresh_task is None:
                                # A terminal-dead-worker cleanup still relies on
                                # the same current canonical/archive proof as any
                                # other supersede.  The task may have been valid
                                # when polling classified it, but a proof that
                                # drifts before this CAS must veto the whole
                                # runtime update rather than releasing a slot on
                                # stale authority.
                                cas_matches = False
                                break

                            is_gen_fence = not worker_matches_current_task_generation(r_worker, fresh_task)
                            fresh_decision = active_worker_governance_lease_decision(
                                config,
                                r_worker,
                                fresh_task,
                                activity_events=fresh_events,
                                state=_safe_load_canonical_status(config),
                            )
                            is_gov_terminate = fresh_decision.get("action") == "terminate"

                            r_role = (
                                "reviewer"
                                if str((r_worker.get("request_snapshot") or {}).get("reason") or "") == REASON_REVIEW_READY
                                else "owner"
                            )
                            expected_actor = str(fresh_task.get(r_role) or "")
                            r_actor = display_name_for(
                                config, str(r_worker.get("agent_id") or r_worker.get("provider") or "")
                            )
                            is_actor_mismatch = bool(expected_actor and r_actor and r_actor != expected_actor)
                            is_terminal_dead_worker = (
                                str(fresh_task.get("status") or "").strip().lower() == "done"
                                and terminal_task_roles_were_archive_proven(
                                    fresh_thin_task, fresh_task
                                )
                                and worker_process_is_confirmed_gone(r_worker)
                            )

                            has_pending_intent = fresh_task.get("review_decision_intent") not in (None, {}, [])
                            if has_pending_intent:
                                now_dt = datetime.now(timezone.utc)
                                is_dead_attempt = (
                                    not pid_is_alive(r_worker.get("pid"))
                                    or not worker_process_generation_is_current(r_worker)
                                )
                                is_expired_lease = worker_lease_is_expired(config, r_worker, now_dt)
                                if not (is_dead_attempt or is_expired_lease or is_gen_fence or is_gov_terminate or is_actor_mismatch):
                                    cas_matches = False
                                    break
                            else:
                                if not (
                                    is_gen_fence
                                    or is_gov_terminate
                                    or is_actor_mismatch
                                    or is_terminal_dead_worker
                                ):
                                    cas_matches = False
                                    break

                        elif transitioned_to_completed or queue_transitioned_to_completed:
                            fresh_task = _safe_load_canonical_task(config, {}, t_id)
                            if fresh_task is None:
                                cas_matches = False
                                break
                            fresh_terminal = canonical_worker_terminal_status(
                                config,
                                r_worker,
                                fresh_task,
                                activity_events=fresh_events,
                            )
                            if fresh_terminal is None and not worker_fence_proves_queue_completion(
                                r_worker
                            ):
                                failed_requeued_match = (
                                    r_status == "failed"
                                    and isinstance(s_worker, Mapping)
                                    and str(s_worker.get("run_id") or "").strip()
                                    == str(r_worker.get("run_id") or "").strip()
                                    and str(s_worker.get("task_id") or "").strip()
                                    == str(r_worker.get("task_id") or "").strip()
                                    and s_worker.get("task_generation")
                                    == r_worker.get("task_generation")
                                    and str(s_worker.get("queue_event_id") or "").strip()
                                    == str(r_worker.get("queue_event_id") or "").strip()
                                    and s_worker.get("pid") == r_worker.get("pid")
                                    and s_worker.get("pid_start_ticks")
                                    == r_worker.get("pid_start_ticks")
                                    and str(s_worker.get("process_generation") or "").strip()
                                    == str(r_worker.get("process_generation") or "").strip()
                                )
                                stale_todo_retry_retired = (
                                    not transitioned_to_completed
                                    and queue_transitioned_to_completed
                                    and s_status == "retry_queued"
                                    and _stale_started_todo_retry_proves_queue_completion(
                                        config,
                                        s_worker if failed_requeued_match else r_worker,
                                        scr_queue.get(q_ev_id),
                                        fresh_task,
                                    )
                                )
                                if not stale_todo_retry_retired:
                                    cas_matches = False
                                    break

                if cas_matches:
                    phase_reservations = (
                        scratch.setdefault("supervisor", {})
                        .setdefault("runtime_phase_reservations", {})
                    )
                    phase_reservations.pop(phase_name, None)
                    if not phase_reservations:
                        scratch["supervisor"].pop("runtime_phase_reservations", None)
                    save_runtime_state(config, scratch)
                    committed = True

        if not committed and (
            isinstance(current_reservation, Mapping)
            and current_reservation.get("token") == reservation_token
        ):
            launch_recovery_pending = bool(
                phase_error is not None
                and isinstance(current_reservation.get("launch_intent"), Mapping)
            )
            if not launch_recovery_pending:
                reservations = (
                    current.setdefault("supervisor", {})
                    .setdefault("runtime_phase_reservations", {})
                )
                reservations.pop(phase_name, None)
                if not reservations:
                    current["supervisor"].pop("runtime_phase_reservations", None)
                save_runtime_state(config, current)

    if not committed:
        if not launch_recovery_pending:
            _terminate_processes_started_by_failed_phase(reserved, scratch)
        if phase_error is not None:
            raise phase_error
        streak = record_reserved_phase_outcome(phase_name, committed=False)
        write_activity_log(
            config,
            {
                "type": "runtime_phase_cas_conflict",
                "phase": phase_name,
                "reason_code": rejection_reason,
                "consecutive_discards": streak,
                "message": (
                    f"Discarded reserved runtime phase {phase_name}: {rejection_reason}."
                ),
            },
        )
        if streak >= SUSTAINED_PHASE_DISCARD_THRESHOLD:
            console_log(
                f"reserved phase '{phase_name}' discarded {streak} cycles in a row "
                f"({rejection_reason}); its observations are not landing",
            )
        return False

    record_reserved_phase_outcome(phase_name, committed=True)
    batch_dispatches = _DELIVERY_BATCH_DISPATCH_SYNCS.get()
    if (
        batch_dispatches is not None
        and phase_name == "process_queue"
        and deferred_dispatches
    ):
        batch_dispatches.extend(deferred_dispatches)
        phase_dispatch_syncs: list[tuple[dict[str, Any], str | None, str | None]] = []
    else:
        phase_dispatch_syncs = deferred_dispatches
    side_effect_changed = _flush_deferred_runtime_side_effects(
        config,
        dispatch_status_syncs=phase_dispatch_syncs,
        worker_terminations=deferred_terminations,
        auto_commit_archives=deferred_archives,
        activity_events=deferred_activity_events,
        worker_recovery_materializations=deferred_materializations,
    )
    return changed or side_effect_changed


def _run_dispatch_plan_transaction(
    config: dict[str, Any],
    operation: Any,
) -> bool:
    """Plan and reserve durable intents in one bounded runtime transaction.

    Planning has no network, provider-cache, process-scan, git, or subprocess
    I/O. Queue append and ``seen_event_keys`` commit share the runtime admission
    lock, so a queued intent cannot create the whole-state CAS conflict caused
    by the retired detached-phase implementation.
    """

    def transaction() -> bool:
        state = load_runtime_state(config)
        changed = bool(operation(state))
        if changed:
            save_runtime_state(config, state)
        return changed

    return _run_with_deferred_dispatch_status_syncs(config, transaction)


def _run_with_deferred_dispatch_status_syncs(
    config: dict[str, Any],
    operation: Any,
) -> bool:
    """Run one short supervisor mutation and flush slow side effects post-lock."""

    deferred: list[tuple[dict[str, Any], str | None, str | None]] = []
    deferred_terminations: list[tuple[int, int]] = []
    deferred_archives: list[dict[str, Any]] = []
    deferred_activity_events: list[tuple[dict[str, Any], dict[str, Any]]] = []
    deferred_materializations: list[_WorkerRecoveryMaterialization] = []
    token = _DEFERRED_DISPATCH_STATUS_SYNCS.set(deferred)
    termination_token = _DEFERRED_WORKER_TERMINATIONS.set(deferred_terminations)
    archive_token = _DEFERRED_AUTO_COMMIT_ARCHIVES.set(deferred_archives)
    activity_token = _DEFERRED_ACTIVITY_EVENTS.set(deferred_activity_events)
    materialization_token = _DEFERRED_WORKER_RECOVERY_MATERIALIZATIONS.set(
        deferred_materializations
    )
    changed = False
    operation_error: BaseException | None = None
    try:
        with _measured_runtime_state_lock(config):
            changed = bool(operation())
    except BaseException as exc:
        operation_error = exc
    finally:
        _DEFERRED_WORKER_RECOVERY_MATERIALIZATIONS.reset(materialization_token)
        _DEFERRED_DISPATCH_STATUS_SYNCS.reset(token)
        _DEFERRED_WORKER_TERMINATIONS.reset(termination_token)
        _DEFERRED_AUTO_COMMIT_ARCHIVES.reset(archive_token)
        _DEFERRED_ACTIVITY_EVENTS.reset(activity_token)

    if operation_error is not None:
        # The mutation did not return successfully, so this wrapper has no
        # proof that its canonical/status, archive, or activity intents match a
        # committed runtime transition.  Exact process-generation termination
        # is the sole exception: it is compensating cleanup that must not be
        # skipped just because the mutation raised after scheduling it.
        _confirm_deferred_worker_terminations(deferred_terminations)
        raise operation_error

    side_effect_changed = _flush_deferred_runtime_side_effects(
        config,
        dispatch_status_syncs=deferred,
        worker_terminations=deferred_terminations,
        auto_commit_archives=deferred_archives,
        activity_events=deferred_activity_events,
        worker_recovery_materializations=deferred_materializations,
    )
    return changed or side_effect_changed




MISSING_HANDOFF_EXIT_REASON = (
    "Owner worker exited cleanly after preparing a PR head but never advanced the "
    "task to review/handoff."
)

GOVERNANCE_ASSIGNMENT_EVENT_TYPES = frozenset({"assign", "task_reassigned"})
GOVERNANCE_LIFECYCLE_EVENT_TYPES = frozenset(
    {
        "assign",
        "start",
        "progress",
        "note",
        "reopen",
        "handoff",
        "review_approved",
        "integration_resumed",
        "blocker",
        "done",
        "supersede",
        "superseded",
        "cancel",
        "cancelled",
        "canceled",
        "task_reassigned",
    }
)
GOVERNANCE_TERMINAL_EVENT_TYPES = frozenset(
    {"done", "supersede", "superseded", "cancel", "cancelled", "canceled"}
)
GOVERNANCE_TERMINAL_TASK_STATUSES = frozenset(
    {"done", "superseded", "cancelled", "canceled"}
)
# The one set of exact-worker events that can prove a dispatched attempt's
# responsibility already transferred to another lane. Both
# canonical_worker_terminal_status and worker_completed_after_responsibility_
# transition key off this same set so an event that would fail the strict
# classifier's checks cannot still slip through the narrower helper.
RESPONSIBILITY_TRANSFER_EVENT_TYPES = frozenset(
    {"handoff", "review_approved", "done", "reopen", "blocker"}
)
# Event types that represent a governance lifecycle state/responsibility transition.
# Non-transition events such as clarification notes ("note") or progress updates
# ("progress") do not supersede or invalidate an earlier authentic responsibility transfer.
GOVERNANCE_TRANSITION_EVENT_TYPES = frozenset(
    event_type
    for event_type in GOVERNANCE_LIFECYCLE_EVENT_TYPES
    if event_type not in {"note", "progress", "integration_resumed"}
)


def _ai_status_activity_event_id_matches(event: Mapping[str, Any]) -> bool:
    event_id = str(event.get("event_id") or "").strip()
    if not event_id.startswith("ai-status-event-"):
        return False
    payload = dict(event)
    payload.pop("event_id", None)
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return event_id == "ai-status-event-" + hashlib.sha256(encoded).hexdigest()


def _governance_event_after_worker_start(
    worker: Mapping[str, Any],
    event: Mapping[str, Any],
) -> bool:
    started_at = _parse_iso_utc(
        str(
            worker.get("lease_acquired_at")
            or worker.get("runner_started_at")
            or worker.get("started_at")
            or ""
        )
    )
    event_at = _parse_iso_utc(str(event.get("ts") or ""))
    return started_at is not None and event_at is not None and event_at >= started_at


def _latest_task_governance_event(
    worker: Mapping[str, Any],
    activity_events: list[dict[str, Any]] | None,
    *,
    event_types: frozenset[str],
) -> dict[str, Any] | None:
    task_id = str(worker.get("task_id") or "").strip()
    if not task_id:
        return None
    for event in reversed(activity_events or []):
        if (
            str(event.get("task_id") or "").strip() == task_id
            and str(event.get("type") or "") in event_types
            and _governance_event_after_worker_start(worker, event)
        ):
            return event
    return None


def status_event_matches_worker_process(
    event: Mapping[str, Any] | None,
    worker: Mapping[str, Any],
) -> bool:
    """Return whether a canonical status event was emitted by this exact run.

    ``ai-status`` binds a status mutation to the immutable process identity and
    also records task generation, actor, and workspace provenance.  The latter
    is deliberately richer than the small identity returned here, so compare
    every identity field rather than requiring the two mappings to have the
    same shape.  A mismatched identity field still fails closed.
    """

    identity = worker_process_identity(worker)
    if identity is None or not isinstance(event, Mapping):
        return False
    command = event.get("status_command")
    lease = command.get("worker_lease") if isinstance(command, Mapping) else None
    return isinstance(lease, Mapping) and all(
        lease.get(field) == value for field, value in identity.items()
    )


def worker_fence_proves_queue_completion(worker: Mapping[str, Any]) -> bool:
    """Return True when a lease fence already proves this attempt is finished.

    ``canonical_worker_terminal_status`` proves a queue completion from the
    worker's own exact lifecycle event.  A worker that lost its lease never
    produces one: it was fenced mid-flight, so its task row stays non-terminal
    and no exact completion event exists.  Its durable recovery receipt is the
    proof instead -- the same evidence the superseded branch above already
    accepts -- and the process must additionally be gone, so a live attempt can
    never be completed out from under itself.

    Without this, every reconciler that legitimately retires the fenced
    attempt's queue record (``reconcile_queue_records`` by worker status,
    ``reconcile_queue_intents`` by stale-dispatch skip) asserts a transition
    this guard can never accept.  The whole reserved maintenance phase is then
    discarded every cycle, and the delivery-health observations committed by
    that same phase die with it -- which expires every lane's health evidence
    and stops the fleet dispatching anything at all.
    """

    if not isinstance(worker, Mapping):
        return False
    if str(worker.get("status") or "") not in {"recovery_pending", "superseded"}:
        return False
    if not str(worker.get("lost_lease_receipt_id") or "").strip():
        return False
    if not str(worker.get("lease_fenced_at") or "").strip():
        return False
    return not pid_is_alive(worker.get("pid")) or not worker_process_generation_is_current(
        worker
    )


def _stale_started_todo_retry_proves_queue_completion(
    config: dict[str, Any],
    worker: Mapping[str, Any] | None,
    queue_record: Mapping[str, Any] | None,
    fresh_task: Mapping[str, Any] | None,
) -> bool:
    """Return True when an exited retry_queued owned_ready_dispatch worker is retired by task progression."""

    if not isinstance(worker, Mapping) or not isinstance(queue_record, Mapping):
        return False
    if str(worker.get("status") or "").strip() != "retry_queued":
        return False
    if pid_is_alive(worker.get("pid")) and worker_process_generation_is_current(worker):
        return False
    if str(queue_record.get("status") or "").strip() != "completed":
        return False
    if str(queue_record.get("skip_reason") or "").strip() not in {
        "stale_dispatch_event",
        "task_generation_changed_before_launch",
    }:
        return False
    retry_parent = str(
        queue_record.get("retry_parent_run_id")
        or queue_record.get("approval_parent_run_id")
        or ""
    ).strip()
    if not retry_parent:
        return False
    snap = worker.get("request_snapshot")
    if not isinstance(snap, Mapping) or str(snap.get("reason") or "").strip() != REASON_OWNED_READY:
        return False
    intent = queue_record.get("intent")
    if not isinstance(intent, Mapping) or str(intent.get("reason") or "").strip() != REASON_OWNED_READY:
        return False
    if (
        not isinstance(fresh_task, Mapping)
        or str(fresh_task.get("status") or "").strip().lower() != "in_progress"
    ):
        return False
    norm_qid = str(worker.get("queue_event_id") or "").strip()
    norm_tid = str(worker.get("task_id") or "").strip()
    w_gen = _strict_positive_int(worker.get("task_generation"))
    if not norm_qid or not norm_tid or w_gen is None or w_gen != task_generation(dict(fresh_task)):
        return False
    if not validated_queue_intent_binding(
        queue_record,
        event_id=norm_qid,
        task_id=norm_tid,
        task_generation=w_gen,
    )[0]:
        return False
    fresh_status = _safe_load_canonical_status(config)
    if not isinstance(fresh_status, Mapping):
        return False
    return (
        stale_dispatch_skip_message(
            config,
            dict(intent),
            task_index_from_status(config, dict(fresh_status)),
        )
        is not None
    )


def worker_process_is_confirmed_gone(worker: Mapping[str, Any]) -> bool:
    """Return whether an identity-bound worker PID has definitely exited.

    A missing or malformed identity is not proof of an exited process.  That
    distinction matters for a canonical ``done`` task: its obsolete lease can
    be released only after the original worker PID itself is known to be gone,
    never merely because the runtime record lacks a marker.
    """

    identity = worker_process_identity(worker)
    return bool(identity) and not pid_is_alive(identity.get("pid"))


def canonical_worker_terminal_status(
    config: dict[str, Any],
    worker: Mapping[str, Any],
    task: Mapping[str, Any] | None,
    *,
    activity_events: list[dict[str, Any]] | None,
    required_role: str | None = None,
    state: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a terminal task status proven by this worker's exact event.

    A current terminal task row is not enough to complete an arbitrary exited
    process: the append-only lifecycle event must be bound to the worker's
    exact PID generation and actor. This reuses the existing activity log and
    status-command lease binding; it is not a second completion mechanism.

    A reviewer's own exact ``reopen`` also proves the dispatched reviewer
    attempt has already ended -- responsibility moved back to the owner with
    the reviewer's rejection recorded -- independent of the runner's own
    exit/signal. Returning that proof here, rather than only in the
    already-alive lease decision, is what lets both normal polling and boot
    reconciliation recognize the exact transfer before either falls back to
    generic lost-lease fencing.
    """

    task = canonical_task_with_archive_proof(config, task, state=state)
    if not isinstance(task, Mapping):
        return None
    if task.get("review_decision_intent") not in (None, {}, []):
        # A pending review decision intent has its own two-phase recovery mechanism.
        # Responsibility transfer cannot be recognized while the intent fence is pending.
        return None
    dispatch_reason = str((worker.get("request_snapshot") or {}).get("reason") or "").strip()
    if dispatch_reason in {REASON_REVIEW_READY}:
        expected_role = "reviewer"
        expected_actor = str(task.get("reviewer") or "").strip()
    elif dispatch_reason in {
        REASON_OWNED_READY,
        REASON_OWNED_IN_PROGRESS,
        REASON_OWNED_FINALIZE,
    }:
        expected_role = "owner"
        expected_actor = str(task.get("owner") or "").strip()
    else:
        return None
    if required_role and expected_role != required_role:
        return None
    worker_actor = canonical_agent_name(
        config,
        display_name_for(
            config,
            str(worker.get("logical_agent_id") or worker.get("agent_id") or worker.get("provider") or ""),
        ),
    )
    if not worker_actor or worker_actor.casefold() != canonical_agent_name(config, expected_actor).casefold():
        return None

    if isinstance(task, Mapping) and task.get("review_decision_intent") not in (None, {}, []):
        return None

    settings = ready_dispatch_settings(config)
    review_statuses = normalized_status_set(settings.get("review_statuses"), ["review"])
    approved_statuses = normalized_status_set(settings.get("finalize_statuses"), ["review_approved"])
    done_statuses = normalized_status_set(settings.get("dependency_done_statuses"), ["done"])
    reopen_statuses = frozenset({"in_progress"})
    task_status = str(task.get("status") or "").strip().lower()

    # The transfer event must be the latest governance transition event for the task.
    # Non-transition telemetry (such as authorized clarification notes or progress)
    # does not supersede an authentic responsibility transfer, but any subsequent
    # assignment or lifecycle transition (e.g. task_reassigned, assign, blocker,
    # or a later transfer) means this worker's responsibility was superseded.
    latest_transition = _latest_task_governance_event(
        worker,
        activity_events,
        event_types=GOVERNANCE_TRANSITION_EVENT_TYPES,
    )
    if latest_transition is None or str(latest_transition.get("type") or "") not in RESPONSIBILITY_TRANSFER_EVENT_TYPES:
        return None
    latest_terminal = latest_transition

    if not status_event_matches_worker_process(latest_terminal, worker):
        return None
    event_actor = str(
        latest_terminal.get("agent")
        or latest_terminal.get("actor")
        or latest_terminal.get("author")
        or ""
    ).strip()
    # A missing actor fails closed.
    if not event_actor or canonical_agent_name(config, event_actor).casefold() != worker_actor.casefold():
        return None

    event_type = str(latest_terminal.get("type") or "").strip().lower()

    # Authenticated validation applied unconditionally across ALL accepted transfer types:
    # 1. Event ID must be present and match its digest (fails closed on missing, forged, or hand-edited event)
    if not _ai_status_activity_event_id_matches(latest_terminal):
        return None
    # 2. Worker must strictly match the current task generation
    if not worker_matches_current_task_generation(worker, task):
        return None
    blocked_statuses = frozenset({"blocked"})
    valid_statuses = {
        "handoff": review_statuses,
        "review_approved": approved_statuses,
        "done": done_statuses,
        "reopen": reopen_statuses,
        "blocker": blocked_statuses,
    }.get(event_type, frozenset())
    if task_status not in valid_statuses:
        return None
    if event_type == "review_approved" and expected_role != "reviewer":
        return None
    if event_type in {"handoff", "done"} and expected_role != "owner":
        return None

    if event_type == "reopen":
        if expected_role != "reviewer":
            return None
        if not worker_matches_current_task_generation(worker, task):
            return None
        requeue_intent = task.get(REVIEW_REQUEUE_INTENT_KEY)
        if not isinstance(requeue_intent, Mapping):
            return None
        if str(requeue_intent.get("status") or "").strip().lower() != "pending":
            return None
        if _strict_positive_int(requeue_intent.get("task_generation")) != task_generation(task):
            return None
        requeue_reviewer = canonical_agent_name(config, str(requeue_intent.get("reviewer") or ""))
        requeue_actor = canonical_agent_name(config, str(requeue_intent.get("reopened_by") or ""))
        if requeue_reviewer.casefold() != worker_actor.casefold():
            return None
        if requeue_actor.casefold() != worker_actor.casefold():
            return None

        # Bind the current canonical review_requeue_intent to the event's committed intent.
        event_requeue_intent = latest_terminal.get("review_requeue_intent")
        if not isinstance(event_requeue_intent, Mapping):
            return None
        for field in (
            "intent_id",
            "task_id",
            "task_generation",
            "owner",
            "reviewer",
            "reopened_by",
            "reopened_at",
            "reason",
            "status",
        ):
            if str(event_requeue_intent.get(field) or "") != str(requeue_intent.get(field) or ""):
                return None
        if str(task.get("id") or "").strip() != str(requeue_intent.get("task_id") or "").strip():
            return None
        if str(task.get("owner") or "").strip().casefold() != str(requeue_intent.get("owner") or "").strip().casefold():
            return None

        event_bridge = latest_terminal.get("github_review_bridge")
        if event_bridge is not None:
            if not isinstance(event_bridge, Mapping):
                return None
            bridge_decision = str(event_bridge.get("decision") or "").strip().lower()
            if bridge_decision != "reopen":
                return None
            bridge_actor = canonical_agent_name(config, str(event_bridge.get("actor") or ""))
            if bridge_actor.casefold() != worker_actor.casefold():
                return None

        task_bridge = task.get("github_review_bridge")
        if task_bridge is not None:
            if not isinstance(task_bridge, Mapping):
                return None
            if event_bridge is not None:
                for field in ("pr", "head_sha", "decision", "actor"):
                    ev_val = str(event_bridge.get(field) or "").strip()
                    tk_val = str(task_bridge.get(field) or "").strip()
                    if field == "head_sha":
                        if ev_val.lower() != tk_val.lower():
                            return None
                    elif field == "pr":
                        if ev_val.lstrip("#") != tk_val.lstrip("#"):
                            return None
                    elif field == "actor":
                        if canonical_agent_name(config, ev_val).casefold() != canonical_agent_name(config, tk_val).casefold():
                            return None
                    else:
                        if ev_val != tk_val:
                            return None

        task_review = task.get("review_binding")
        if task_review is not None:
            if not isinstance(task_review, Mapping):
                return None
            if event_bridge is not None:
                ev_head = str(event_bridge.get("head_sha") or "").strip()
                tk_head = str(task_review.get("head_sha") or "").strip()
                if ev_head and tk_head and ev_head.lower() != tk_head.lower():
                    return None
                ev_pr = str(event_bridge.get("pr") or "").strip()
                tk_pr = str(task_review.get("pr") or "").strip()
                if ev_pr and tk_pr and ev_pr.lstrip("#") != tk_pr.lstrip("#"):
                    return None

        task_delivery = task.get("delivery_binding")
        if task_delivery is not None:
            if not isinstance(task_delivery, Mapping):
                return None
            if str(task_delivery.get("kind") or "").strip() == "pull_request" and event_bridge is not None:
                ev_head = str(event_bridge.get("head_sha") or "").strip()
                tk_head = str(task_delivery.get("head_sha") or "").strip()
                if ev_head and tk_head and ev_head.lower() != tk_head.lower():
                    return None
                ev_pr = str(event_bridge.get("pr") or "").strip()
                tk_pr = str(task_delivery.get("pr") or "").strip()
                if ev_pr and tk_pr and ev_pr.lstrip("#") != tk_pr.lstrip("#"):
                    return None

        req_snap = worker.get("request_snapshot")
        if isinstance(req_snap, Mapping):
            snap_meta = req_snap.get("metadata")
            if isinstance(snap_meta, Mapping):
                snap_task = snap_meta.get("task")
                dispatched_delivery = (
                    snap_task.get("delivery_binding")
                    if isinstance(snap_task, Mapping) and isinstance(snap_task.get("delivery_binding"), Mapping)
                    else snap_meta.get("delivery_binding")
                )
                if isinstance(dispatched_delivery, Mapping):
                    dispatched_wrapper = (
                        snap_task
                        if isinstance(snap_task, Mapping)
                        else {"id": task.get("id"), "delivery_binding": dispatched_delivery}
                    )
                    if not rewrite_task_machine.delivery_binding_is_current(dispatched_wrapper):
                        return None
                    if event_bridge is not None:
                        disp_head = str(dispatched_delivery.get("head_sha") or "").strip()
                        ev_head = str(event_bridge.get("head_sha") or "").strip()
                        if disp_head and ev_head and disp_head.lower() != ev_head.lower():
                            return None
                        disp_pr = str(dispatched_delivery.get("pr") or "").strip()
                        ev_pr = str(event_bridge.get("pr") or "").strip()
                        if disp_pr and ev_pr and disp_pr.lstrip("#") != ev_pr.lstrip("#"):
                            return None
                        disp_manifest = dispatched_delivery.get("evidence_manifest")
                        if isinstance(disp_manifest, Mapping) and task_delivery is not None and isinstance(task_delivery, Mapping):
                            task_manifest = task_delivery.get("evidence_manifest")
                            if isinstance(task_manifest, Mapping):
                                if str(disp_manifest.get("blob_sha") or "").strip().lower() != str(task_manifest.get("blob_sha") or "").strip().lower():
                                    return None
                                if str(disp_manifest.get("path") or "").strip() != str(task_manifest.get("path") or "").strip():
                                    return None

    elif event_type == "handoff":
        event_delivery = latest_terminal.get("delivery_binding")
        task_delivery = task.get("delivery_binding")
        has_delivery = (
            requires_pr_delivery_binding(task)
            or event_delivery is not None
            or task_delivery is not None
        )
        if has_delivery:
            if not isinstance(event_delivery, Mapping) or not isinstance(task_delivery, Mapping):
                return None
            if not rewrite_task_machine.delivery_binding_is_current(task):
                return None
            event_task = dict(task, delivery_binding=event_delivery)
            if not rewrite_task_machine.delivery_binding_is_current(event_task):
                return None
            event_kind = str(event_delivery.get("kind") or "").strip()
            task_kind = str(task_delivery.get("kind") or "").strip()
            if event_kind != task_kind:
                return None
            if event_kind == "pull_request":
                for field in (
                    "pr",
                    "head_sha",
                    "head_branch",
                    "base",
                    "base_sha",
                    "required_merge_method",
                ):
                    ev_val = str(event_delivery.get(field) or "").strip()
                    tk_val = str(task_delivery.get(field) or "").strip()
                    if field in ("head_sha", "base_sha"):
                        if ev_val.lower() != tk_val.lower():
                            return None
                    elif field == "pr":
                        if ev_val.lstrip("#") != tk_val.lstrip("#"):
                            return None
                    elif field == "required_merge_method":
                        if ev_val.upper() != tk_val.upper():
                            return None
                    else:
                        if ev_val != tk_val:
                            return None
                ev_manifest = event_delivery.get("evidence_manifest")
                tk_manifest = task_delivery.get("evidence_manifest")
                if not isinstance(ev_manifest, Mapping) or not isinstance(tk_manifest, Mapping):
                    return None
                if str(ev_manifest.get("path") or "").strip() != str(tk_manifest.get("path") or "").strip():
                    return None
                if str(ev_manifest.get("blob_sha") or "").strip().lower() != str(tk_manifest.get("blob_sha") or "").strip().lower():
                    return None
            elif event_kind == "artifact_contract":
                if str(event_delivery.get("task_id") or "").strip() != str(task_delivery.get("task_id") or "").strip():
                    return None
                if str(event_delivery.get("contract_sha256") or "").strip().lower() != str(task_delivery.get("contract_sha256") or "").strip().lower():
                    return None
            else:
                return None

            req_snap = worker.get("request_snapshot")
            if isinstance(req_snap, Mapping):
                snap_meta = req_snap.get("metadata")
                if isinstance(snap_meta, Mapping):
                    snap_task = snap_meta.get("task")
                    dispatched_delivery = (
                        snap_task.get("delivery_binding")
                        if isinstance(snap_task, Mapping) and isinstance(snap_task.get("delivery_binding"), Mapping)
                        else snap_meta.get("delivery_binding")
                    )
                    if isinstance(dispatched_delivery, Mapping):
                        dispatched_wrapper = (
                            snap_task
                            if isinstance(snap_task, Mapping)
                            else dict(task, delivery_binding=dispatched_delivery)
                        )
                        dispatched_digest = rewrite_task_machine.delivery_binding_digest(dispatched_wrapper)
                        current_digest = rewrite_task_machine.delivery_binding_digest(task)
                        if dispatched_digest is not None and dispatched_digest != current_digest:
                            return None

    elif event_type == "review_approved":
        event_bridge = latest_terminal.get("github_review_bridge")
        task_bridge = task.get("github_review_bridge")
        if event_bridge is not None or task_bridge is not None:
            if not isinstance(event_bridge, Mapping) or not isinstance(task_bridge, Mapping):
                return None
            for field in ("pr", "head_sha", "decision", "actor"):
                ev_val = str(event_bridge.get(field) or "").strip()
                tk_val = str(task_bridge.get(field) or "").strip()
                if field == "head_sha":
                    if ev_val.lower() != tk_val.lower():
                        return None
                elif field == "pr":
                    if ev_val.lstrip("#") != tk_val.lstrip("#"):
                        return None
                else:
                    if ev_val != tk_val:
                        return None
        event_review = latest_terminal.get("review_binding")
        task_review = task.get("review_binding")
        if event_review is not None or task_review is not None:
            if not isinstance(event_review, Mapping) or not isinstance(task_review, Mapping):
                return None
            for field in ("pr", "head_sha", "head_branch", "base"):
                ev_val = str(event_review.get(field) or "").strip()
                tk_val = str(task_review.get(field) or "").strip()
                if field == "head_sha":
                    if ev_val.lower() != tk_val.lower():
                        return None
                elif field == "pr":
                    if ev_val.lstrip("#") != tk_val.lstrip("#"):
                        return None
                else:
                    if ev_val != tk_val:
                        return None
        task_delivery = task.get("delivery_binding")
        has_delivery = (
            requires_pr_delivery_binding(task)
            or task_delivery is not None
        )
        if has_delivery:
            if not isinstance(task_delivery, Mapping) or not rewrite_task_machine.delivery_binding_is_current(task):
                return None
            if task_delivery.get("kind") == "pull_request":
                if event_bridge and isinstance(event_bridge, Mapping):
                    if str(event_bridge.get("head_sha") or "").strip().lower() != str(task_delivery.get("head_sha") or "").strip().lower():
                        return None
                    if str(event_bridge.get("pr") or "").strip().lstrip("#") != str(task_delivery.get("pr") or "").strip().lstrip("#"):
                        return None
                if task_review and isinstance(task_review, Mapping):
                    if str(task_review.get("head_sha") or "").strip().lower() != str(task_delivery.get("head_sha") or "").strip().lower():
                        return None
                    if str(task_review.get("pr") or "").strip().lstrip("#") != str(task_delivery.get("pr") or "").strip().lstrip("#"):
                        return None

            req_snap = worker.get("request_snapshot")
            if isinstance(req_snap, Mapping):
                snap_meta = req_snap.get("metadata")
                if isinstance(snap_meta, Mapping):
                    snap_task = snap_meta.get("task")
                    dispatched_delivery = (
                        snap_task.get("delivery_binding")
                        if isinstance(snap_task, Mapping) and isinstance(snap_task.get("delivery_binding"), Mapping)
                        else snap_meta.get("delivery_binding")
                    )
                    if isinstance(dispatched_delivery, Mapping):
                        dispatched_wrapper = (
                            snap_task
                            if isinstance(snap_task, Mapping)
                            else dict(task, delivery_binding=dispatched_delivery)
                        )
                        dispatched_digest = rewrite_task_machine.delivery_binding_digest(dispatched_wrapper)
                        current_digest = rewrite_task_machine.delivery_binding_digest(task)
                        if dispatched_digest is not None and dispatched_digest != current_digest:
                            return None
                        disp_manifest = dispatched_delivery.get("evidence_manifest")
                        curr_manifest = task_delivery.get("evidence_manifest")
                        if isinstance(disp_manifest, Mapping) or isinstance(curr_manifest, Mapping):
                            if not isinstance(disp_manifest, Mapping) or not isinstance(curr_manifest, Mapping):
                                return None
                            if str(disp_manifest.get("blob_sha") or "").strip().lower() != str(curr_manifest.get("blob_sha") or "").strip().lower():
                                return None
                            if str(disp_manifest.get("path") or "").strip() != str(curr_manifest.get("path") or "").strip():
                                return None

    elif event_type == "done":
        event_delivery = latest_terminal.get("delivery")
        task_delivery = task.get("delivery")
        if event_delivery is not None or task_delivery is not None:
            if not isinstance(event_delivery, Mapping) or not isinstance(task_delivery, Mapping):
                return None
            for field in (
                "commit",
                "repository_id",
                "repository_slug",
                "branch",
                "target_branch",
                "head_sha",
                "merge_commit",
                "pr",
                "kind",
                "commit_source",
            ):
                if field in event_delivery or field in task_delivery:
                    ev_val = str(event_delivery.get(field) or "").strip()
                    tk_val = str(task_delivery.get(field) or "").strip()
                    if field in ("commit", "head_sha", "merge_commit"):
                        if ev_val.lower() != tk_val.lower():
                            return None
                        if ev_val and not rewrite_task_machine._is_hex(ev_val, 40):
                            return None
                        if tk_val and not rewrite_task_machine._is_hex(tk_val, 40):
                            return None
                    elif field == "pr":
                        if ev_val.lstrip("#") != tk_val.lstrip("#"):
                            return None
                    else:
                        if ev_val != tk_val:
                            return None

            task_review = task.get("review_binding")
            if isinstance(task_review, Mapping):
                rev_head = str(task_review.get("head_sha") or "").strip().lower()
                rev_branch = str(task_review.get("head_branch") or "").strip()
                rev_pr = str(task_review.get("pr") or "").strip().lstrip("#")
                if str(task_delivery.get("commit_source") or "").strip() == "canonical_approved_head":
                    delivered_commit = str(task_delivery.get("commit") or "").strip().lower()
                    if rev_head and delivered_commit != rev_head:
                        return None
                if rev_branch:
                    delivered_branch = str(task_delivery.get("branch") or "").strip()
                    if delivered_branch and delivered_branch != rev_branch:
                        return None
                if rev_pr:
                    delivered_pr = str(task_delivery.get("pr") or "").strip().lstrip("#")
                    if delivered_pr and delivered_pr != rev_pr:
                        return None

            req_snap = worker.get("request_snapshot")
            if isinstance(req_snap, Mapping):
                snap_meta = req_snap.get("metadata")
                if isinstance(snap_meta, Mapping):
                    snap_task = snap_meta.get("task")
                    if isinstance(snap_task, Mapping):
                        snap_review = snap_task.get("review_binding")
                        if isinstance(snap_review, Mapping) and isinstance(task_review, Mapping):
                            if str(snap_review.get("head_sha") or "").strip().lower() != str(task_review.get("head_sha") or "").strip().lower():
                                return None
    return task_status


def active_worker_governance_lease_decision(
    config: dict[str, Any],
    worker: Mapping[str, Any],
    task: Mapping[str, Any] | None,
    *,
    activity_events: list[dict[str, Any]] | None,
    state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify whether canonical governance truth may end this active lease.

    Absence, ambiguity, an ordinary ``assign``/``note``/review transition, or a
    concurrent task mutation all preserve the process. Only terminal lifecycle
    truth or the latest exact canonical ``task_reassigned`` event can authorize
    responsibility transfer here.

    ``state`` is the caller's own freshly reloaded canonical task-state
    mapping, when available, used only to validate archive-receipt provenance
    for a terminal-cancellation task whose owner/reviewer were already
    stripped (see ``archived_task_owner_reviewer_with_receipt_proof``).
    """

    task = canonical_task_with_archive_proof(config, task, state=state)
    if isinstance(task, Mapping) and task.get("review_decision_intent") not in (None, {}, []):
        intent = task.get("review_decision_intent") or {}
        return {
            "action": "preserve",
            "reason_code": "pending_review_decision_intent",
            "source_event_id": intent.get("intent_id"),
            "source_event_type": "review_decision_intent",
        }

    latest_lifecycle = _latest_task_governance_event(
        worker,
        activity_events,
        event_types=GOVERNANCE_TRANSITION_EVENT_TYPES,
    )
    if latest_lifecycle is not None and str(latest_lifecycle.get("type") or "") in RESPONSIBILITY_TRANSFER_EVENT_TYPES:
        if task is not None:
            terminal_status = canonical_worker_terminal_status(
                config,
                worker,
                task,
                activity_events=activity_events,
            )
            if terminal_status is not None:
                return {
                    "action": "terminate",
                    "reason_code": "exact_worker_lifecycle_transition",
                    "source_event_id": latest_lifecycle.get("event_id"),
                    "source_event_type": latest_lifecycle.get("type"),
                }
            return {
                "action": "preserve",
                "reason_code": "unvalidated_lifecycle_transition",
                "source_event_id": latest_lifecycle.get("event_id"),
                "source_event_type": latest_lifecycle.get("type"),
                "producer_event_matches_process": status_event_matches_worker_process(
                    latest_lifecycle,
                    worker,
                ),
            }
    if latest_lifecycle is not None and str(latest_lifecycle.get("type") or "") in GOVERNANCE_TERMINAL_EVENT_TYPES:
        worker_actor = canonical_agent_name(
            config,
            display_name_for(
                config,
                str(
                    worker.get("logical_agent_id")
                    or worker.get("agent_id")
                    or worker.get("provider")
                    or ""
                ),
            ),
        )
        event_actor = str(
            latest_lifecycle.get("agent")
            or latest_lifecycle.get("actor")
            or latest_lifecycle.get("author")
            or ""
        ).strip()
        if (
            status_event_matches_worker_process(latest_lifecycle, worker)
            and _ai_status_activity_event_id_matches(latest_lifecycle)
            and event_actor
            and canonical_agent_name(config, event_actor).casefold() == worker_actor.casefold()
        ):
            return {
                "action": "terminate",
                "reason_code": "terminal_activity_truth",
                "source_event_id": latest_lifecycle.get("event_id"),
                "source_event_type": latest_lifecycle.get("type"),
            }

    settings = ready_dispatch_settings(config)
    done_statuses = normalized_status_set(
        settings.get("dependency_done_statuses"),
        ["done"],
    ) | GOVERNANCE_TERMINAL_TASK_STATUSES
    if isinstance(task, Mapping) and str(task.get("status") or "").lower() in done_statuses:
        task_status_lower = str(task.get("status") or "").lower()
        task_terminal_outcome = str(task.get("terminal_outcome") or "").lower()
        is_terminal_cancellation = (
            task_status_lower in {"cancelled", "canceled", "superseded"}
            or task_terminal_outcome in {"cancelled", "canceled", "superseded"}
        )
        if (
            is_terminal_cancellation
            and latest_lifecycle is not None
            and str(latest_lifecycle.get("type") or "").lower() in {"cancel", "cancelled", "canceled", "supersede", "superseded"}
            and _ai_status_activity_event_id_matches(latest_lifecycle)
        ):
            event_actor = str(
                latest_lifecycle.get("agent")
                or latest_lifecycle.get("actor")
                or latest_lifecycle.get("author")
                or ""
            ).strip()
            event_gen = latest_lifecycle.get("task_generation")
            if event_gen is None:
                event_gen = latest_lifecycle.get("generation")
            worker_gen = worker.get("task_generation")
            if worker_gen is None and isinstance(worker.get("request_snapshot"), Mapping):
                worker_gen = (worker["request_snapshot"] or {}).get("task_generation")
            task_gen = task.get("generation")
            if task_gen is None:
                task_gen = task.get("task_generation")

            task_owner = canonical_agent_name(config, str(task.get("owner") or "")).casefold()
            task_reviewer = canonical_agent_name(config, str(task.get("reviewer") or "")).casefold()
            if not task_owner and not task_reviewer and str(task.get("id") or ""):
                req_task = None
                if isinstance(worker.get("request_snapshot"), Mapping):
                    req_snap = worker.get("request_snapshot") or {}
                    meta = req_snap.get("metadata")
                    if isinstance(meta, Mapping) and isinstance(meta.get("task"), Mapping):
                        req_task = meta["task"]
                    elif isinstance(req_snap.get("task"), Mapping):
                        req_task = req_snap["task"]
                if isinstance(req_task, Mapping):
                    req_task_gen = req_task.get("generation")
                    if req_task_gen is None:
                        req_task_gen = req_task.get("task_generation")
                    gen_matches = True
                    if task_gen is not None and req_task_gen is not None and str(req_task_gen) != str(task_gen):
                        gen_matches = False
                    if worker_gen is not None and req_task_gen is not None and str(req_task_gen) != str(worker_gen):
                        gen_matches = False
                    if gen_matches and str(req_task.get("id") or "") == str(task.get("id") or ""):
                        task_owner = canonical_agent_name(config, str(req_task.get("owner") or "")).casefold()
                        task_reviewer = canonical_agent_name(config, str(req_task.get("reviewer") or "")).casefold()



            event_actor_canon = canonical_agent_name(config, event_actor).casefold()
            actor_authorized = bool(
                event_actor
                and (
                    event_actor in {"Human/Ops", "Orchestrator"}
                    or (task_owner and event_actor_canon == task_owner)
                    or (task_reviewer and event_actor_canon == task_reviewer)
                )
            )
            generation_valid = (
                worker_matches_current_task_generation(worker, task)
                and (event_gen is None or worker_gen is None or str(event_gen) == str(worker_gen))
                and (event_gen is None or task_gen is None or str(event_gen) == str(task_gen))
            )
            if actor_authorized and generation_valid:
                return {
                    "action": "terminate",
                    "reason_code": "authorized_terminal_cancellation",
                    "source_event_id": latest_lifecycle.get("event_id"),
                    "source_event_type": latest_lifecycle.get("type"),
                }
        return {
            "action": "preserve",
            "reason_code": "missing_or_ambiguous_task_truth",
            "source_event_id": latest_lifecycle.get("event_id") if latest_lifecycle else None,
            "source_event_type": latest_lifecycle.get("type") if latest_lifecycle else None,
            "producer_event_matches_process": status_event_matches_worker_process(
                latest_lifecycle,
                worker,
            ),
        }
    if task is None:
        return {
            "action": "preserve",
            "reason_code": "missing_or_ambiguous_task_truth",
            "source_event_id": latest_lifecycle.get("event_id") if latest_lifecycle else None,
            "source_event_type": latest_lifecycle.get("type") if latest_lifecycle else None,
            "producer_event_matches_process": status_event_matches_worker_process(
                latest_lifecycle,
                worker,
            ),
        }

    latest_assignment = _latest_task_governance_event(
        worker,
        activity_events,
        event_types=GOVERNANCE_ASSIGNMENT_EVENT_TYPES,
    )
    if latest_assignment is None or latest_assignment.get("type") != "task_reassigned":
        return {
            "action": "preserve",
            "reason_code": "governance_only_transition",
            "source_event_id": latest_lifecycle.get("event_id") if latest_lifecycle else None,
            "source_event_type": latest_lifecycle.get("type") if latest_lifecycle else None,
            "producer_event_matches_process": status_event_matches_worker_process(
                latest_lifecycle,
                worker,
            ),
        }
    validated_assignment = rewrite_task_machine.validate_assignment_activity_event(
        latest_assignment
    )
    if validated_assignment is None:
        return {
            "action": "preserve",
            "reason_code": "invalid_reassignment_evidence",
            "source_event_id": latest_assignment.get("event_id"),
            "source_event_type": latest_assignment.get("type"),
        }

    current_owner = canonical_agent_name(config, str(task.get("owner") or ""))
    current_reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))
    new_owner = canonical_agent_name(config, validated_assignment.new_owner)
    new_reviewer = canonical_agent_name(config, validated_assignment.new_reviewer)
    current_generation = task_generation(task)
    if (
        current_owner.casefold() != new_owner.casefold()
        or current_reviewer.casefold() != new_reviewer.casefold()
        or (
            validated_assignment.generation is not None
            and current_generation != validated_assignment.generation
        )
    ):
        return {
            "action": "preserve",
            "reason_code": "concurrent_assignment_mutation",
            "source_event_id": latest_assignment.get("event_id"),
            "source_event_type": latest_assignment.get("type"),
        }

    worker_actor = canonical_agent_name(
        config,
        display_name_for(
            config,
            str(
                worker.get("logical_agent_id")
                or worker.get("agent_id")
                or worker.get("provider")
                or ""
            ),
        ),
    )
    dispatch_reason = str((worker.get("request_snapshot") or {}).get("reason") or "")
    if dispatch_reason == REASON_REVIEW_READY:
        old_actor = canonical_agent_name(
            config,
            validated_assignment.old_reviewer,
        )
        new_actor = new_reviewer
        role = "reviewer"
    else:
        old_actor = canonical_agent_name(
            config,
            validated_assignment.old_owner,
        )
        new_actor = new_owner
        role = "owner"
    if (
        not worker_actor
        or worker_actor.casefold() != old_actor.casefold()
        or worker_actor.casefold() == new_actor.casefold()
    ):
        return {
            "action": "preserve",
            "reason_code": "reassignment_does_not_move_worker_role",
            "source_event_id": latest_assignment.get("event_id"),
            "source_event_type": latest_assignment.get("type"),
        }
    return {
        "action": "terminate",
        "reason_code": f"exact_{role}_reassignment",
        "source_event_id": latest_assignment.get("event_id"),
        "source_event_type": latest_assignment.get("type"),
    }


def record_worker_governance_lease_guard(
    config: dict[str, Any],
    worker: dict[str, Any],
    task: Mapping[str, Any] | None,
    decision: Mapping[str, Any],
) -> bool:
    """Record one deduplicated runtime/audit observation without ending work."""

    identity = worker_process_identity(worker)
    observed = {
        "action": str(decision.get("action") or "preserve"),
        "reason_code": str(decision.get("reason_code") or "governance_only_transition"),
        "task_status": str(task.get("status") or "missing") if isinstance(task, Mapping) else "missing",
        "task_last_update": str(task.get("last_update") or "") if isinstance(task, Mapping) else None,
        "source_event_id": decision.get("source_event_id"),
        "source_event_type": decision.get("source_event_type"),
        "producer_event_matches_process": bool(decision.get("producer_event_matches_process")),
        "process_generation": identity.get("process_generation") if identity else None,
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            observed,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    previous = worker.get("governance_lease_guard")
    if isinstance(previous, Mapping) and previous.get("fingerprint") == fingerprint:
        return False
    recorded_at = utc_now()
    worker["governance_lease_guard"] = {
        **observed,
        "fingerprint": fingerprint,
        "recorded_at": recorded_at,
    }
    termination_pending = observed["reason_code"].endswith(
        "termination_pending_confirmation"
    )
    write_activity_log(
        config,
        {
            "type": (
                "worker_governance_lease_termination_deferred"
                if termination_pending
                else "worker_governance_lease_preserved"
            ),
            "task_id": worker.get("task_id"),
            "provider": worker.get("provider"),
            "worker_run_id": worker.get("run_id"),
            "queue_event_id": worker.get("queue_event_id"),
            "pid": identity.get("pid") if identity else worker.get("pid"),
            "pid_start_ticks": identity.get("pid_start_ticks") if identity else worker.get("pid_start_ticks"),
            "process_generation": identity.get("process_generation") if identity else worker.get("process_generation"),
            "task_status": observed["task_status"],
            "source_event_id": observed["source_event_id"],
            "source_event_type": observed["source_event_type"],
            "producer_event_matches_process": observed["producer_event_matches_process"],
            "reason_code": observed["reason_code"],
            "message": (
                (
                    "Kept the worker nonterminal while its exact process-generation "
                    "termination waits for post-admission confirmation"
                    if termination_pending
                    else "Preserved the healthy active worker lease across a governance-only task transition"
                )
                + f" ({observed['reason_code']})."
            ),
        },
    )
    return True


def worker_prepared_review_head(worker: dict[str, Any]) -> bool:
    """True for an owner run that pushed a PR head and then exited cleanly.

    That shape is not a plain provider failure: the run did the work and only
    skipped the handoff transition. Redispatching the same owner reproduces the
    same clean exit forever, which is the observed token loop.

    A PR URL scraped from arbitrary provider prose is not proof that this worker
    prepared this task's head: task briefs, gh output, and evidence files can all
    mention PR URLs. Only a structured result payload (or a future explicit
    prepared-head flag) can trigger the missing-handoff blocker. Finalize
    dispatches are also excluded: a review-approved owner may cleanly exit while
    waiting for auto-merge, and that must not move the task to blocked.
    """
    if not str(worker.get("pr_url") or "").strip():
        return False
    pr_url_source = str(worker.get("pr_url_source") or "").strip()
    if pr_url_source == "log_scrape":
        return False
    if worker.get("prepared_review_head") is not True and pr_url_source != "result_payload":
        return False
    dispatch_reason = str((worker.get("request_snapshot") or {}).get("reason") or "").strip()
    return dispatch_reason in {
        REASON_OWNED_READY,
        REASON_OWNED_IN_PROGRESS,
    }


def owner_worker_canonical_handoff_status(
    config: dict[str, Any],
    worker: dict[str, Any],
    task: dict[str, Any] | None,
    *,
    activity_events: list[dict[str, Any]] | None = None,
) -> str | None:
    """Return the canonical outcome reached by this exact owner worker.

    Once an owned implementation run advances its task to review, reviewer
    approval, or done, that task transition is the worker's durable outcome.
    Failure-log scanning and assignment mismatch handling must not reinterpret
    the old owner process as a missing result after responsibility has moved to
    the reviewer.
    """

    return canonical_worker_terminal_status(
        config,
        worker,
        task,
        activity_events=activity_events,
        required_role="owner",
    )


def _coerce_observed_worker_task_generation(raw_gen: Any) -> int | None:
    """Parse a worker-observed task generation without ever guessing one.

    Returns ``None`` for anything that is not an unambiguous positive
    integer generation value: absent, boolean, non-numeric, non-finite,
    fractional, or non-positive. Only ``int`` or an integral ``float`` is
    accepted -- ``2.9`` must not silently truncate to ``2``. A missing or
    malformed observation must never fall back to the task's current
    generation and must never raise -- callers treat ``None`` as "no valid
    observed binding" and refuse the write entirely.
    """
    if raw_gen is None or isinstance(raw_gen, bool):
        return None
    if isinstance(raw_gen, int):
        generation = raw_gen
    elif isinstance(raw_gen, float):
        if not math.isfinite(raw_gen) or not raw_gen.is_integer():
            return None
        generation = int(raw_gen)
    else:
        try:
            generation = int(raw_gen)
        except (TypeError, ValueError, OverflowError):
            return None
    return generation if generation >= 1 else None


def observed_worker_task_generation(worker: dict[str, Any]) -> int | None:
    """Extract the exact task generation this worker was dispatched against.

    Reads every copy that is actually present -- the worker's own
    ``task_generation`` field, its dispatch ``request_snapshot``, and that
    snapshot's ``metadata`` -- and requires all present copies to parse to
    the same valid positive generation. A malformed container shape (for
    example a non-mapping ``request_snapshot`` or ``metadata``) is rejected
    without calling ``.get`` on it, and any present-but-invalid or
    conflicting copy makes the whole observation invalid. Returns ``None``
    (never a substitute value) whenever no consistent valid generation can
    be established.
    """
    request_snapshot = worker.get("request_snapshot")
    if request_snapshot is not None and not isinstance(request_snapshot, Mapping):
        return None

    metadata = request_snapshot.get("metadata") if isinstance(request_snapshot, Mapping) else None
    if metadata is not None and not isinstance(metadata, Mapping):
        return None

    observations: list[int | None] = []
    if "task_generation" in worker:
        observations.append(_coerce_observed_worker_task_generation(worker.get("task_generation")))
    if isinstance(request_snapshot, Mapping) and "task_generation" in request_snapshot:
        observations.append(_coerce_observed_worker_task_generation(request_snapshot.get("task_generation")))
    if isinstance(metadata, Mapping) and "task_generation" in metadata:
        observations.append(_coerce_observed_worker_task_generation(metadata.get("task_generation")))

    if not observations or any(value is None for value in observations):
        return None
    if len(set(observations)) != 1:
        return None
    return observations[0]


def _blocked_hold_already_committed(
    config: dict[str, Any],
    *,
    task_id: str,
    waiting_for: str,
    blocker_kind: str,
) -> bool:
    """Distinguish a precommit ``write_status`` failure from an already
    durable hold whose derived-file projection merely failed to land.

    ``write_status`` journals the authoritative commit before it projects
    ``status_file``; a projection failure (for example an unwritable or
    replaced status path) still leaves the journal committed. ``load_status``
    reads directly from that journal, independent of the failed projection,
    so re-reading it after a ``write_status`` exception tells the caller
    whether the transition it built already became durable. Returning
    ``None`` for an already-committed hold would make the caller believe no
    write occurred while the task is, in fact, already blocked -- exactly
    the storage-failure/no-partial-write violation this guards against.
    """
    try:
        reloaded = load_status(config)
    except Exception:
        return False
    reloaded_task = task_index_from_status(config, reloaded).get(task_id)
    if not reloaded_task:
        return False
    if str(reloaded_task.get("status") or "") != "blocked":
        return False
    if str(reloaded_task.get("waiting_for") or "") != waiting_for:
        return False
    return any(
        str(blocker.get("task_id") or "") == task_id
        and str(blocker.get("status") or "") == "open"
        and str(blocker.get("blocker_kind") or "") == blocker_kind
        for blocker in (reloaded.get("blockers") or [])
    )


def _prepare_missing_handoff_blocker_locked(
    config: dict[str, Any],
    worker: dict[str, Any],
    *,
    expected_owner: str | None = None,
    expected_reviewer: str | None = None,
    expected_status: str | None = None,
    expected_generation: int | None = None,
) -> dict[str, Any] | None:
    """Record an actionable missing-handoff blocker for a prepared-but-unhanded task."""
    if not config.get("paths", {}).get("status_file"):
        return None

    task_id = str(worker.get("task_id") or "").strip()
    if not task_id:
        return None
    owner_agent = display_name_for(config, str(worker.get("agent_id") or worker.get("provider") or "")).strip()
    if not owner_agent:
        return None

    try:
        status = load_status(config)
    except Exception:
        return None
    if status.get("status_activity_outbox") not in (None, {}, []):
        return None
    task = task_index_from_status(config, status).get(task_id)
    if not task:
        return None
    if task.get("review_decision_intent") not in (None, {}, []):
        return None
    if task_has_active_worker_recovery(task):
        return None
    if str(task.get("waiting_for") or "").strip():
        return None

    old_owner = str(task.get("owner") or "").strip()
    old_reviewer = str(task.get("reviewer") or "").strip()
    old_status = str(task.get("status") or "").strip()
    old_generation = task_generation(task)

    if expected_generation is None:
        expected_generation = observed_worker_task_generation(worker)
    if expected_generation is None:
        # No valid observed worker binding: refuse the write rather than
        # substitute the task's current generation or skip the fence.
        return None

    if expected_owner is not None:
        if (
            old_owner != expected_owner.strip()
            and canonical_agent_name(config, old_owner) != canonical_agent_name(config, expected_owner)
        ):
            return None
    if (
        old_owner != owner_agent
        and canonical_agent_name(config, old_owner) != canonical_agent_name(config, owner_agent)
    ):
        return None

    if expected_reviewer is not None:
        if (
            old_reviewer != expected_reviewer.strip()
            and canonical_agent_name(config, old_reviewer) != canonical_agent_name(config, expected_reviewer)
        ):
            return None

    if expected_status is not None and old_status != expected_status.strip():
        return None

    if expected_generation is not None and old_generation != expected_generation:
        return None

    reviewer = old_reviewer
    waiting_for = reviewer or owner_agent
    if any(
        str(blocker.get("task_id") or "") == task_id
        and str(blocker.get("status") or "") == "open"
        and str(blocker.get("blocker_kind") or "") == "missing_handoff"
        for blocker in (status.get("blockers") or [])
    ):
        return None

    pr_url = str(worker.get("pr_url") or "").strip()
    timestamp = utc_now()
    message = (
        f"{owner_agent} prepared {pr_url or 'a PR head'} for {task_id} and exited without "
        f"moving the task to review/handoff. Redispatch is suspended to stop an "
        f"owned_in_progress_dispatch loop: confirm the prepared head, then hand off to "
        f"{waiting_for} (or reopen the task) through scripts/ai-status.sh."
    )

    try:
        task["status"] = rewrite_task_machine.transition(
            task.get("status"),
            rewrite_task_machine.TaskAction.BLOCK.value,
        ).value
    except rewrite_task_machine.TransitionError:
        return None
    task["waiting_for"] = waiting_for
    task["last_update"] = timestamp
    task["next"] = message

    status.setdefault("blockers", []).append(
        {
            "task_id": task_id,
            "owner": owner_agent,
            "waiting_for": waiting_for,
            "message": message,
            "status": "open",
            "created_at": timestamp,
            "blocker_kind": "missing_handoff",
            "pr_url": pr_url or None,
            "worker_run_id": worker.get("run_id"),
        }
    )

    event = {
        "event_id": "supervisor-missing-handoff-"
        + hashlib.sha256(
            f"{task_id}\0{timestamp}\0{owner_agent}\0{pr_url}".encode("utf-8")
        ).hexdigest(),
        "ts": timestamp,
        "agent": "Orchestrator",
        "type": "task_missing_handoff_blocked",
        "task_id": task_id,
        "target_agent": owner_agent,
        "waiting_for": waiting_for,
        "pr_url": pr_url or None,
        "message": message,
    }
    status["status_activity_outbox"] = _status_activity_outbox([event])
    try:
        write_status(config, status, source="supervisor-missing-handoff")
    except Exception:
        if _blocked_hold_already_committed(
            config,
            task_id=task_id,
            waiting_for=waiting_for,
            blocker_kind="missing_handoff",
        ):
            # The journal commit already landed the blocked hold; only the
            # derived-file projection failed. Report the event as committed
            # so the caller still runs sync_status_pipeline to repair
            # projection, instead of pretending the write never happened.
            return event
        return None
    return event


def record_missing_handoff_blocker(
    config: dict[str, Any],
    worker: dict[str, Any],
    *,
    expected_owner: str | None = None,
    expected_reviewer: str | None = None,
    expected_status: str | None = None,
    expected_generation: int | None = None,
) -> dict[str, Any] | None:
    if not config.get("paths", {}).get("status_file"):
        return None
    try:
        status_path = config_path(config, "status_file")
    except Exception:
        return None
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        event = _prepare_missing_handoff_blocker_locked(
            config,
            worker,
            expected_owner=expected_owner,
            expected_reviewer=expected_reviewer,
            expected_status=expected_status,
            expected_generation=expected_generation,
        )
    if event is None:
        return None
    sync_status_pipeline(config)
    write_activity_log(
        config,
        {
            "type": "task_missing_handoff_blocked",
            "provider": worker.get("provider"),
            "task_id": event["task_id"],
            "message": event["message"],
            "worker_run_id": worker.get("run_id"),
            "pr_url": event.get("pr_url"),
        },
    )
    return event


def _prepare_failure_loop_blocker_locked(
    config: dict[str, Any],
    *,
    task_id: str,
    message: str,
    expected_owner: str | None = None,
    expected_reviewer: str | None = None,
    expected_status: str | None = None,
    expected_generation: int | None = None,
) -> dict[str, Any] | None:
    """Record an actionable failure-loop hold for a task that keeps failing
    even after ``reconcile_failure_loops`` already tried reassigning it.

    Mirrors ``_prepare_missing_handoff_blocker_locked``'s shape: same
    outbox-clear precondition, same BLOCK transition + ``waiting_for`` +
    ``next`` fields, same open-blocker de-dup (by ``blocker_kind``) so a
    repeat call is a no-op instead of stacking duplicate blockers.
    """

    if not config.get("paths", {}).get("status_file"):
        return None

    try:
        status = load_status(config)
    except Exception:
        return None
    if status.get("status_activity_outbox") not in (None, {}, []):
        return None
    task = task_index_from_status(config, status).get(task_id)
    if not task:
        return None
    if task.get("review_decision_intent") not in (None, {}, []):
        return None
    if task_has_active_worker_recovery(task):
        return None
    if str(task.get("waiting_for") or "").strip():
        return None

    old_owner = str(task.get("owner") or "").strip()
    old_reviewer = str(task.get("reviewer") or "").strip()
    old_status = str(task.get("status") or "").strip()
    old_generation = task_generation(task)

    if expected_owner is not None:
        if (
            old_owner != expected_owner.strip()
            and canonical_agent_name(config, old_owner) != canonical_agent_name(config, expected_owner)
        ):
            return None
    if expected_reviewer is not None:
        if (
            old_reviewer != expected_reviewer.strip()
            and canonical_agent_name(config, old_reviewer) != canonical_agent_name(config, expected_reviewer)
        ):
            return None
    if expected_status is not None and old_status != expected_status.strip():
        return None
    if expected_generation is not None and old_generation != expected_generation:
        return None

    if any(
        str(blocker.get("task_id") or "") == task_id
        and str(blocker.get("status") or "") == "open"
        and str(blocker.get("blocker_kind") or "") == "failure_loop"
        for blocker in (status.get("blockers") or [])
    ):
        return None

    timestamp = utc_now()
    try:
        task["status"] = rewrite_task_machine.transition(
            task.get("status"),
            rewrite_task_machine.TaskAction.BLOCK.value,
        ).value
    except rewrite_task_machine.TransitionError:
        return None
    task["waiting_for"] = "Human/Ops"
    task["last_update"] = timestamp
    task["next"] = message

    status.setdefault("blockers", []).append(
        {
            "task_id": task_id,
            "owner": task.get("owner"),
            "waiting_for": "Human/Ops",
            "message": message,
            "status": "open",
            "created_at": timestamp,
            "blocker_kind": "failure_loop",
        }
    )

    event = {
        "event_id": "supervisor-failure-loop-"
        + hashlib.sha256(f"{task_id}\0{timestamp}".encode("utf-8")).hexdigest(),
        "ts": timestamp,
        "agent": "Orchestrator",
        "type": "task_failure_loop_blocked",
        "task_id": task_id,
        "waiting_for": "Human/Ops",
        "message": message,
    }
    status["status_activity_outbox"] = _status_activity_outbox([event])
    try:
        write_status(config, status, source="supervisor-failure-loop")
    except Exception:
        if _blocked_hold_already_committed(
            config,
            task_id=task_id,
            waiting_for="Human/Ops",
            blocker_kind="failure_loop",
        ):
            # The journal commit already landed the blocked hold; only the
            # derived-file projection failed. Report the event as committed
            # so the caller still runs sync_status_pipeline to repair
            # projection, instead of pretending the write never happened.
            return event
        return None
    return event


def record_failure_loop_blocker(
    config: dict[str, Any],
    *,
    task_id: str,
    message: str,
    expected_owner: str | None = None,
    expected_reviewer: str | None = None,
    expected_status: str | None = None,
    expected_generation: int | None = None,
) -> dict[str, Any] | None:
    if not config.get("paths", {}).get("status_file"):
        return None
    try:
        status_path = config_path(config, "status_file")
    except Exception:
        return None
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        event = _prepare_failure_loop_blocker_locked(
            config,
            task_id=task_id,
            message=message,
            expected_owner=expected_owner,
            expected_reviewer=expected_reviewer,
            expected_status=expected_status,
            expected_generation=expected_generation,
        )
    if event is None:
        return None
    sync_status_pipeline(config)
    write_activity_log(
        config,
        {
            "type": "task_failure_loop_blocked",
            "task_id": event["task_id"],
            "message": event["message"],
        },
    )
    return event










def _review_author_conflict(config: dict[str, Any], task: Mapping[str, Any]) -> str:
    if (
        task.get("status") != "review"
        or task.get("waiting_for")
        or task.get("review_decision_intent")
    ):
        return ""
    return _ai_status_module().reviewer_authored_head_message(
        task, str(task.get("reviewer") or ""), config=config,
    )


def persist_reviewer_authored_head_hold(
    config: dict[str, Any], expected: Mapping[str, Any], message: str,
) -> bool:
    """CAS the observed review and any active recovery fence together.

    Git runs before taking the task lock. A concurrent decision, reassignment
    or new handoff invalidates the observation, including same-generation edits.
    """
    task_id = str(expected["id"])
    with canonical_task_state_lock_file(config_path(config, "status_file"), shared=False):
        status = load_status(config)
        task = task_index_from_status(config, status).get(task_id)
        if (
            task != expected or task.get("status") != "review"
            or task.get("waiting_for") or task.get("review_decision_intent")
        ):
            return False
        timestamp = utc_now()
        task.update(waiting_for="Human/Ops", next=message, last_update=timestamp)
        if task_has_active_worker_recovery(task):
            receipt = _canonical_worker_recovery_receipt(status, task)
            if not receipt or receipt.get("recovery_role") != "reviewer":
                return False
            receipt.update(status="held", last_attempt_at=timestamp)
            status[WORKER_RECOVERY_RECEIPTS_KEY][receipt["receipt_id"]] = receipt
            task[WORKER_RECOVERY_TASK_KEY] = _worker_recovery_pointer(receipt)
        event = {
            "event_id": "supervisor-review-author-" + hashlib.sha256(
                f"{task_id}\0{task_generation(task)}\0{message}".encode()
            ).hexdigest(),
            "ts": timestamp, "agent": "Orchestrator", "type": "reviewer_authored_head",
            "task_id": task_id, "waiting_for": "Human/Ops", "message": message,
        }
        outbox = _compose_status_activity_outbox(status.get("status_activity_outbox"), event)
        if outbox is None:
            return False
        status["status_activity_outbox"] = outbox
        write_status(config, status, source="supervisor-review-author-hold")
    sync_status_pipeline(config)
    return True


def _persist_worker_recovery_receipt_locked(
    config: dict[str, Any],
    receipt: Mapping[str, Any],
    *,
    expected_owner: str,
    expected_reviewer: str,
    expected_status: str,
    expected_generation: int,
) -> bool:
    """CAS one pending lost-lease receipt into canonical TaskStore truth."""

    if not validate_lost_lease_receipt(receipt):
        return False
    status = load_status(config)
    task_id = str(receipt.get("task_id") or "").strip()
    task = next(
        (item for item in (status.get("tasks") or []) if item.get("id") == task_id),
        None,
    )
    if task is None:
        return False
    if task.get("review_decision_intent") not in (None, {}, []):
        # A pending review decision intent has its own typed recovery receipt and
        # replay protocol. Generic worker recovery must never bump generation,
        # overwrite next/last_update, or attach a worker_recovery pointer to this task.
        return False
    receipt_id = str(receipt.get("receipt_id") or "").strip()
    existing = _canonical_worker_recovery_receipt(status, task)
    if (
        existing is not None
        and str(existing.get("receipt_id") or "") == receipt_id
        and str(existing.get("task_id") or "") == task_id
    ):
        # Exact replay after the receipt+fence TaskStore commit but before the
        # runtime cache CAS.  The caller adopts the canonical receipt.
        return True
    if (
        str(task.get("owner") or "") != expected_owner
        or str(task.get("reviewer") or "") != expected_reviewer
        or str(task.get("status") or "") != expected_status
        or task_generation(task) != expected_generation
    ):
        return False
    receipts = status.get(WORKER_RECOVERY_RECEIPTS_KEY)
    if receipts is None:
        receipts = {}
        status[WORKER_RECOVERY_RECEIPTS_KEY] = receipts
    if not isinstance(receipts, dict):
        return False
    if existing is not None:
        if str(existing.get("status") or "") == "pending":
            # One task has one active recovery owner.  A later detector adopts
            # it instead of replacing an unresolved canonical receipt.
            return False
    timestamp = utc_now()
    canonical = deepcopy(dict(receipt))
    canonical_status = str(canonical.get("status") or "pending")
    if canonical_status not in {"pending", "held", "resolved"}:
        return False
    if canonical_status == "pending" and _ai_status_module().reviewer_authored_head_hold(task):
        canonical_status = "held"
    canonical["status"] = canonical_status
    canonical["fence_generation"] = expected_generation + 1
    canonical["last_attempt_at"] = timestamp
    canonical["attempt_count"] = max(1, int(canonical.get("attempt_count", 0) or 0))
    previous = canonical.get("previous")
    canonical["previous"] = {
        **(dict(previous) if isinstance(previous, Mapping) else {}),
        "continuation": capture_worker_recovery_continuation(status, task),
    }
    if existing is not None:
        canonical["previous_receipt_id"] = existing.get("receipt_id")
    receipts[receipt_id] = canonical
    task[WORKER_RECOVERY_TASK_KEY] = _worker_recovery_pointer(canonical)
    # Generation is the canonical worker lease fencing token.  Fence in the
    # same TaskStore transaction as the durable receipt, before searching for
    # a fallback, so a vanished worker's late command cannot mutate the task
    # even when no replacement capacity is currently available.
    # A generation-bound reopen outbox row belongs to the lost lease. Its
    # activity history remains durable, while this receipt now uniquely owns
    # the replacement identity.
    task.pop(REVIEW_REQUEUE_INTENT_KEY, None)
    task["generation"] = expected_generation + 1
    task["last_update"] = timestamp
    event = _worker_recovery_activity_event(
        canonical,
        event_type=(
            "worker_promotion_continuation_pending"
            if canonical_status == "pending" and canonical.get("reason_kind") == "promotion_drained"
            else "worker_lost_lease_recovery_pending"
            if canonical_status == "pending"
            else f"worker_lost_lease_recovery_{canonical_status}"
        ),
        timestamp=timestamp,
        message=(
            f"Supervisor fenced lost worker lease {receipt_id}; waiting for an eligible configured fallback assignment."
            if canonical_status == "pending"
            else f"Supervisor fenced lost worker lease {receipt_id}; recovery is {canonical_status}."
        ),
    )
    composed = _compose_status_activity_outbox(
        status.get("status_activity_outbox"), event
    )
    if composed is None:
        return False
    status["status_activity_outbox"] = composed
    _prune_worker_recovery_receipts(status, current_receipt_id=receipt_id)
    write_status(config, status, source="supervisor-worker-lost-lease")
    return True


def persist_worker_recovery_receipt(
    config: dict[str, Any],
    receipt: Mapping[str, Any],
    *,
    expected_owner: str,
    expected_reviewer: str,
    expected_status: str,
    expected_generation: int,
) -> bool:
    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        applied = _persist_worker_recovery_receipt_locked(
            config,
            receipt,
            expected_owner=expected_owner,
            expected_reviewer=expected_reviewer,
            expected_status=expected_status,
            expected_generation=expected_generation,
        )
    if not applied:
        return False
    return sync_status_pipeline(config)


def persist_worker_recovery_workspace(
    config: dict[str, Any],
    *,
    task_id: str,
    receipt_id: str,
    expected_generation: int,
    workspace: Mapping[str, Any],
) -> bool:
    """Record quarantine provenance in the existing receipt before WIP removal.

    This is an advisory filesystem fact, not a new assignment or delivery
    binding. An identical retry reuses it; another receipt/generation or a
    conflicting workspace cannot replace a committed archive reference.
    """

    facts = worker_recovery_workspace_facts(workspace)
    if not facts:
        return False
    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(status_path, shared=False, nonblocking=False):
        status = load_status(config)
        task = task_index_from_status(config, status).get(task_id)
        if (
            task is None
            or isinstance(expected_generation, bool)
            or task_generation(task) != expected_generation
            or task.get("review_decision_intent") not in (None, {}, [])
        ):
            return False
        try:
            repository_id = validate_task_repository_scope(config, task)
        except (RuntimeError, ValueError):
            return False
        if facts["repository_id"] != repository_id or not task_branch_matches(
            facts["branch"], worker_task_branch(config, task_id)
        ):
            return False
        receipt = _canonical_worker_recovery_receipt(status, task)
        replacement = receipt.get("replacement") if receipt else None
        pointer = task.get(WORKER_RECOVERY_TASK_KEY)
        role = str(receipt.get("recovery_role") or "") if receipt else ""
        if (
            receipt is None
            or not validate_lost_lease_receipt(receipt)
            or receipt.get("receipt_id") != receipt_id
            or receipt.get("status") != "reassigned"
            or task_current_dispatch_responsibility(config, task) != role
            or not isinstance(replacement, Mapping)
            or replacement.get("role") != role
            or not str(replacement.get("agent") or "").strip()
            or canonical_agent_name(config, str(replacement.get("agent") or ""))
            != canonical_agent_name(config, str(task.get(role) or ""))
            or replacement.get("task_generation") != expected_generation
            or not isinstance(pointer, Mapping)
            or pointer.get("replacement_generation") != expected_generation
            or replacement.get("owner") != task.get("owner")
            or replacement.get("reviewer") != task.get("reviewer")
        ):
            return False
        if receipt.get("workspace") is not None:
            return receipt["workspace"] == facts
        receipt["workspace"] = facts
        event = _worker_recovery_activity_event(
            receipt,
            event_type="worker_lost_lease_workspace_preserved",
            timestamp=utc_now(),
            message=(
                f"Preserved task source {facts['source_head']} and quarantined WIP "
                f"at {facts['archive_path']} before recovery workspace cleanup."
            ),
        )
        composed = _compose_status_activity_outbox(status.get("status_activity_outbox"), event)
        if composed is None:
            return False
        status["status_activity_outbox"] = composed
        status[WORKER_RECOVERY_RECEIPTS_KEY][receipt_id] = receipt
        write_status(config, status, source="supervisor-worker-recovery-workspace")
    sync_status_pipeline(config)
    return True


def _persist_approved_worker_recovery_binding_locked(
    config: dict[str, Any],
    *,
    task_id: str,
    receipt: Mapping[str, Any],
    expected_owner: str,
    expected_reviewer: str,
    expected_generation: int,
) -> bool:
    """Retry an approved closeout without changing its frozen review pair.

    The lost-worker fence already advances ``generation`` before this helper
    runs.  A closeout retry therefore needs a new dispatch identity, but it
    must not create a new owner/reviewer assignment: doing that would make an
    otherwise valid exact-head approval appear to belong to the wrong reviewer.
    """

    status = load_status(config)
    if status.get("status_activity_outbox") not in (None, {}, []):
        return False
    task = task_index_from_status(config, status).get(task_id)
    if task is None or task.get("review_decision_intent") not in (None, {}, []):
        return False
    finalize_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("finalize_statuses"),
        ["review_approved"],
    )
    if (
        str(task.get("status") or "").strip().lower() not in finalize_statuses
        or str(task.get("owner") or "") != expected_owner
        or str(task.get("reviewer") or "") != expected_reviewer
        or task_generation(task) != expected_generation
    ):
        return False
    canonical = _canonical_worker_recovery_receipt(status, task)
    receipt_id = str(receipt.get("receipt_id") or "").strip()
    if (
        not receipt_id
        or canonical is None
        or str(canonical.get("receipt_id") or "") != receipt_id
        or str(canonical.get("status") or "") != "pending"
        or int(canonical.get("fence_generation") or 0) != expected_generation
    ):
        return False

    timestamp = utc_now()
    role = str(canonical.get("recovery_role") or "owner")
    canonical.update(
        {
            "status": "reassigned",
            "last_attempt_at": timestamp,
            "attempt_count": int(canonical.get("attempt_count", 0) or 0) + 1,
            "reassigned_at": timestamp,
            "replacement": {
                "role": role,
                "agent": expected_owner,
                "owner": expected_owner,
                "reviewer": expected_reviewer,
                "task_generation": expected_generation,
                "queue_event_id": None,
                "worker_run_id": None,
                "preserved_review_binding": True,
            },
        }
    )
    receipts = status.get(WORKER_RECOVERY_RECEIPTS_KEY)
    if not isinstance(receipts, dict):
        return False
    receipts[receipt_id] = deepcopy(canonical)
    task[WORKER_RECOVERY_TASK_KEY] = _worker_recovery_pointer(canonical)
    task["last_update"] = timestamp
    message = (
        f"Supervisor recovered approved closeout lease {receipt_id} without "
        "changing the exact owner/reviewer approval binding."
    )
    event = _worker_recovery_activity_event(
        canonical,
        event_type="worker_lost_lease_recovery_binding_preserved",
        timestamp=timestamp,
        message=message,
    )
    composed = _compose_status_activity_outbox(
        status.get("status_activity_outbox"), event
    )
    if composed is None:
        return False
    status["status_activity_outbox"] = composed
    _prune_worker_recovery_receipts(status, current_receipt_id=receipt_id)
    write_status(config, status, source="supervisor-approved-closeout-recovery")
    return True


def persist_approved_worker_recovery_binding(
    config: dict[str, Any],
    *,
    task_id: str,
    receipt: Mapping[str, Any],
    expected_owner: str,
    expected_reviewer: str,
    expected_generation: int,
) -> bool:
    """Publish a binding-preserving retry for a lost approved closeout worker."""

    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        applied = _persist_approved_worker_recovery_binding_locked(
            config,
            task_id=task_id,
            receipt=receipt,
            expected_owner=expected_owner,
            expected_reviewer=expected_reviewer,
            expected_generation=expected_generation,
        )
    if not applied:
        return False
    return sync_status_pipeline(config)




def _resolve_obsolete_worker_recovery_receipt_locked(
    config: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
) -> bool:
    """Release a pending fence after canonical responsibility moved onward.

    A recovery receipt protects reassignment while its lane remains current.
    Once canonical state has moved to another lane, retaining that fence only
    blocks the successor.  This transaction changes receipt bookkeeping and
    emits an auditable event; it deliberately leaves task status, assignment,
    generation, and successor instructions untouched.
    """

    status = load_status(config)
    if status.get("status_activity_outbox") not in (None, {}, []):
        return False
    task = task_index_from_status(config, status).get(task_id)
    if task is None or task.get("review_decision_intent") not in (None, {}, []):
        return False
    receipt = _canonical_worker_recovery_receipt(status, task)
    if (
        receipt is None
        or str(receipt.get("receipt_id") or "") != receipt_id
        or str(receipt.get("status") or "") != "pending"
        or not worker_recovery_responsibility_is_obsolete(config, task, receipt)
    ):
        return False

    timestamp = utc_now()
    previous_role = str(receipt.get("recovery_role") or "owner")
    current_role = task_current_dispatch_responsibility(config, task)
    receipt.update(
        {
            "status": "resolved",
            "resolved_at": timestamp,
            "resolved_reason": (
                "canonical task responsibility moved from "
                f"{previous_role} to {current_role or 'terminal/non-dispatch'}"
            ),
        }
    )
    receipts = status.get(WORKER_RECOVERY_RECEIPTS_KEY)
    if not isinstance(receipts, dict):
        return False
    receipts[receipt_id] = deepcopy(receipt)
    task.pop(WORKER_RECOVERY_TASK_KEY, None)
    task["last_update"] = timestamp
    message = (
        f"Supervisor released stale lost-lease fence {receipt_id}: "
        f"canonical responsibility moved from {previous_role} to "
        f"{current_role or 'terminal/non-dispatch'}.")
    event = _worker_recovery_activity_event(
        receipt,
        event_type="worker_lost_lease_recovery_resolved",
        timestamp=timestamp,
        message=message,
    )
    composed = _compose_status_activity_outbox(
        status.get("status_activity_outbox"), event
    )
    if composed is None:
        return False
    status["status_activity_outbox"] = composed
    _prune_worker_recovery_receipts(status, current_receipt_id=receipt_id)
    write_status(config, status, source="supervisor-worker-recovery-resolved")
    return True


def resolve_obsolete_worker_recovery_receipt(
    config: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
) -> bool:
    """Atomically release a recovery fence made obsolete by a handoff."""

    if not receipt_id or not task_id:
        return False
    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        applied = _resolve_obsolete_worker_recovery_receipt_locked(
            config,
            receipt_id=receipt_id,
            task_id=task_id,
        )
    if not applied:
        return False
    sync_status_pipeline(config)
    return True


def _review_exception_capacity_evidence(
    config: dict[str, Any],
    owner: str,
    reviewer: str,
    task: dict[str, Any] | None = None,
    *,
    state: dict[str, Any] | None = None,
) -> dict[str, str]:
    return review_exception_capacity_evidence(
        config, owner, reviewer, task, state=state,
        load_snapshot=load_runtime_state_snapshot,
        terminal_unavailability=assignment_terminal_unavailability,
        can_take_task=agent_can_take_task,
    )


def other_review_families_terminal(
    config: dict[str, Any],
    state: dict[str, Any] | None,
    owner: str,
) -> bool:
    """Busy, retryable, stale or unreadable lanes must wait for a later cycle.

    Inspect every configured other-family lane, including lanes outside the
    current fallback list. Zero-capacity or absent delivery configuration has
    no review capacity; otherwise only durable quota/auth exhaustion qualifies.
    Never decide from truncated exception prose or agent_can_take_task(False).
    """

    try:
        if state is None:
            state = load_runtime_state_snapshot(config)
        owner_family = agent_family(owner)
        for agent_id in config.get("agents", {}) or {}:
            family = agent_family(agent_id)
            if family is None or family == owner_family:
                continue
            reason = assignment_terminal_unavailability(config, state, agent_id)
            if reason not in {
                "configured_zero_capacity", "configured_no_delivery_endpoint"
            } and not (
                reason and reason.startswith(("terminal_quota:", "terminal_auth:"))
            ):
                return False
    except Exception:  # noqa: BLE001 - unknown capacity cannot justify an exception
        return False
    return True


_MANUAL_REVIEW_AUDIT_ROTATION_WINDOW_SECONDS = 86400


def _extract_task_governance_events(
    payload: bytes,
    task_id: str,
) -> list[dict[str, Any]]:
    needle = task_id.encode("utf-8")
    events: list[dict[str, Any]] = []
    for raw_line in payload.splitlines():
        if not raw_line.strip() or needle not in raw_line:
            continue
        try:
            event = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if (
            isinstance(event, dict)
            and str(event.get("task_id") or "").strip() == task_id
            and str(event.get("type") or "") in GOVERNANCE_LIFECYCLE_EVENT_TYPES
        ):
            events.append(event)
    return events


def _task_governance_activity_events(
    config: dict[str, Any],
    task_id: str,
    *,
    include_recent_archives: bool = False,
) -> list[dict[str, Any]] | None:
    """Read task-scoped governance events from the active log (and recent archives).

    Acquires only the rank-3 shared activity_audit lock, so it is safe both
    unlocked and under rank-2 task_state. Fails closed (None) on missing or
    unreadable audit files.
    """

    normalized_task_id = str(task_id or "").strip()
    if not normalized_task_id:
        return None
    try:
        log_path = config_path(config, "activity_log")
    except (KeyError, ValueError):
        return None
    if not log_path.exists() or log_path.is_symlink() or not log_path.is_file():
        return None
    events: list[dict[str, Any]] = []
    try:
        with activity_audit_lock_file(log_path, shared=True, nonblocking=False):
            if include_recent_archives:
                archive_dir = log_path.parent / ACTIVITY_LOG_ARCHIVE_SUBDIR
                if archive_dir.is_dir():
                    sources = _recent_activity_sources_unlocked(
                        log_path,
                        not_before=time.time() - _MANUAL_REVIEW_AUDIT_ROTATION_WINDOW_SECONDS,
                    )
                    for _source, payload in sources:
                        events.extend(
                            _extract_task_governance_events(payload, normalized_task_id)
                        )
                    return events
            payload = _activity_source_payload(log_path)
            events.extend(_extract_task_governance_events(payload, normalized_task_id))
    except Exception:  # noqa: BLE001 - unreadable audit must fail closed
        return None
    return events


def _has_eligible_cross_family_reviewer_fallback(
    config: dict[str, Any],
    state: dict[str, Any] | None,
    task: dict[str, Any],
    *,
    owner: str,
    reviewer: str,
    previous_owner: str = "",
    previous_reviewer: str = "",
    lost_agent: str = "",
) -> bool:
    """Whether any configured cross-family reviewer fallback is currently eligible."""

    owner_family = agent_family(owner)
    if owner_family is None:
        return False
    settings = worker_reassignment_settings(config)
    candidates = reassignment_candidate_order(
        config,
        settings.get("reviewer_fallbacks", {}) or {},
        roots=[reviewer, owner, previous_reviewer, previous_owner],
        exclude={reviewer, owner, lost_agent},
    )
    for candidate in candidates:
        if agent_family(candidate) == owner_family:
            continue
        if agent_can_take_task(config, candidate, task, state=state):
            return True
    return False


def _audited_manual_reviewer_recovery_exception(
    config: dict[str, Any],
    status: Mapping[str, Any],
    task: Mapping[str, Any],
    receipt: Mapping[str, Any],
    *,
    owner: str,
    reviewer: str,
) -> dict[str, Any] | None:
    """Return the validated audited manual exception for unchanged review recovery."""

    if (
        not isinstance(receipt, Mapping)
        or str(task.get("status") or "").strip().lower() != "review"
        or str(receipt.get("recovery_role") or "").strip().lower() != "reviewer"
        or str(receipt.get("reason_kind") or "").strip().lower() != "worker_process_missing"
        or str(receipt.get("status") or "").strip().lower() != "pending"
    ):
        return None
    canonical_owner = canonical_agent_name(config, owner)
    canonical_reviewer = canonical_agent_name(config, reviewer)
    owner_family = agent_family(canonical_owner)
    if (
        owner_family is None
        or owner_family != agent_family(canonical_reviewer)
        or reviewer_is_explicit_human_gate(canonical_reviewer)
    ):
        return None
    task_id = str(task.get("id") or "").strip()
    active_events = _task_governance_activity_events(
        config, task_id, include_recent_archives=False
    )
    if active_events is None:
        return None
    canonicalize = lambda name: canonical_agent_name(config, name)
    result = find_audited_manual_reviewer_recovery_exception(
        task=task,
        status=status,
        receipt=receipt,
        activity_events=active_events,
        owner=canonical_owner,
        reviewer=canonical_reviewer,
        canonicalize=canonicalize,
        validate_reassignment_event=rewrite_task_machine.validate_assignment_activity_event,
        validate_assign_event=_ai_status_activity_event_id_matches,
    )
    has_prior_handoff = any(
        str(event.get("type") or "").strip() == "handoff" for event in active_events
    )
    if result is not None and has_prior_handoff:
        return result
    # Active log either rotated after the appointment/prior handoff or held only
    # a chained recovery hop: check recent rotated archives if present.
    try:
        log_path = config_path(config, "activity_log")
        has_archives = (log_path.parent / ACTIVITY_LOG_ARCHIVE_SUBDIR).is_dir()
    except (KeyError, ValueError, OSError):
        has_archives = False
    if not has_archives:
        return result
    recent_events = _task_governance_activity_events(
        config, task_id, include_recent_archives=True
    )
    if not recent_events:
        return None
    return find_audited_manual_reviewer_recovery_exception(
        task=task,
        status=status,
        receipt=receipt,
        activity_events=recent_events,
        owner=canonical_owner,
        reviewer=canonical_reviewer,
        canonicalize=canonicalize,
        validate_reassignment_event=rewrite_task_machine.validate_assignment_activity_event,
        validate_assign_event=_ai_status_activity_event_id_matches,
    )


def _persist_task_reassignment_locked(
    config: dict[str, Any],
    *,
    task_id: str,
    new_owner: str,
    new_reviewer: str,
    message: str,
    lifecycle_action: rewrite_task_machine.TaskAction | None = None,
    handoff_to: str | None = None,
    handoff_from: str | None = None,
    resolve_open_blockers: bool = False,
    resolve_open_handoffs: bool = False,
    expected_owner: str | None = None,
    expected_reviewer: str | None = None,
    expected_status: str | None = None,
    expected_generation: int | None = None,
    worker_recovery_receipt: Mapping[str, Any] | None = None,
    expected_rejection: Mapping[str, Any] | None = None,
) -> bool:
    status = load_status(config)
    if status.get("status_activity_outbox") not in (None, {}, []):
        return False
    tasks = status.get("tasks", []) or []
    timestamp = utc_now()
    task = next((item for item in tasks if item.get("id") == task_id), None)
    if task is None or task.get("review_decision_intent") not in (None, {}, []):
        return False

    if _ai_status_module().reviewer_authored_head_hold(task):
        # Only an explicit local operator assignment releases this review.
        return False

    if expected_rejection is not None and (
        task != expected_rejection or not _pending_source_rejection(status, task)
    ):
        return False

    old_owner = str(task.get("owner") or "")
    old_reviewer = str(task.get("reviewer") or "")
    old_status = str(task.get("status") or "")
    if old_status == "blocked" and lifecycle_action is not None and task_has_explicit_recovery_hold(
        status, task, config=config,
    ):
        return False  # A new canonical hold can arrive between planning and commit.
    old_generation = task_generation(task)
    if expected_owner is not None and old_owner != expected_owner:
        return False
    if expected_reviewer is not None and old_reviewer != expected_reviewer:
        return False
    if expected_status is not None and old_status != expected_status:
        return False
    if expected_generation is not None and old_generation != expected_generation:
        return False
    if worker_recovery_receipt is None and task_has_active_worker_recovery(task):
        # The typed lost-lease receipt uniquely owns assignment mutation while
        # its fence is pending or its reassignment awaits materialization.
        return False
    try:
        validate_reassignment_against_acceptance(
            task,
            new_owner=new_owner,
            new_reviewer=new_reviewer,
        )
    except ValueError:
        return False
    recovery_receipt: dict[str, Any] | None = None
    if worker_recovery_receipt is not None:
        recovery_receipt = deepcopy(dict(worker_recovery_receipt))
        receipt_id = str(recovery_receipt.get("receipt_id") or "").strip()
        existing_recovery = _canonical_worker_recovery_receipt(status, task)
        if (
            not receipt_id
            or str(recovery_receipt.get("task_id") or "") != task_id
            or int(recovery_receipt.get("fence_generation") or 0) != old_generation
            or existing_recovery is None
            or str(existing_recovery.get("receipt_id") or "") != receipt_id
            or str(existing_recovery.get("status") or "") != "pending"
        ):
            return False
    if (
        reviewer_is_explicit_human_gate(old_reviewer)
        and not reviewer_is_explicit_human_gate(new_reviewer)
    ):
        # Supervisor availability repair may move execution ownership, but it
        # cannot silently weaken an explicit human review gate. An intentional
        # operator reassignment remains available through governed ai-status.
        return False
    exception = None
    if (
        agent_family(new_owner) is not None
        and agent_family(new_owner) == agent_family(new_reviewer)
    ):
        # Recheck the live snapshot at the canonical mutation boundary. The
        # planner's snapshot may have aged, or a caller may have pinned a pair.
        # This read is lock-free: task_state must not acquire runtime_admission.
        try:
            review_state = load_runtime_state_snapshot(config)
        except Exception:  # noqa: BLE001
            return False
        if other_review_families_terminal(config, review_state, new_owner):
            exception = build_review_independence_exception(
                owner=new_owner,
                reviewer=new_reviewer,
                capacity_evidence=_review_exception_capacity_evidence(
                    config, new_owner, new_reviewer, task, state=review_state
                ),
            )
        else:
            same_pair = (
                canonical_agent_name(config, old_owner).casefold()
                == canonical_agent_name(config, new_owner).casefold()
                and canonical_agent_name(config, old_reviewer).casefold()
                == canonical_agent_name(config, new_reviewer).casefold()
            )
            previous = (
                recovery_receipt.get("previous")
                if isinstance(recovery_receipt, Mapping)
                and isinstance(recovery_receipt.get("previous"), Mapping)
                else {}
            )
            lost_agent = (
                str((recovery_receipt.get("worker") or {}).get("agent") or "")
                if isinstance(recovery_receipt, Mapping)
                and isinstance(recovery_receipt.get("worker"), Mapping)
                else ""
            )
            if (
                recovery_receipt is None
                or lifecycle_action is not None
                or not same_pair
                or _has_eligible_cross_family_reviewer_fallback(
                    config,
                    review_state,
                    task,
                    owner=new_owner,
                    reviewer=new_reviewer,
                    previous_owner=canonical_agent_name(
                        config, str(previous.get("owner") or "")
                    ),
                    previous_reviewer=canonical_agent_name(
                        config, str(previous.get("reviewer") or "")
                    ),
                    lost_agent=lost_agent,
                )
                or not agent_can_take_task(config, new_reviewer, task, state=review_state)
            ):
                return False
            exception = _audited_manual_reviewer_recovery_exception(
                config,
                status,
                task,
                recovery_receipt,
                owner=new_owner,
                reviewer=new_reviewer,
            )
            if exception is None:
                return False
        reasons = "; ".join(
            f"{entry['family']}={entry['reason']}" for entry in exception["considered"]
        )
        message = f"{message} review_independence_exception: {reasons}"
    try:
        assignment = rewrite_task_machine.assignment_transition(
            old_owner,
            old_reviewer,
            new_owner,
            new_reviewer,
            actor="Orchestrator",
            reason=message,
            expected_owner=expected_owner,
            expected_reviewer=expected_reviewer,
        )
    except rewrite_task_machine.TransitionError:
        return False
    task["owner"] = assignment.new_owner
    task["reviewer"] = assignment.new_reviewer
    if lifecycle_action is not None:
        try:
            task["status"] = rewrite_task_machine.transition(
                old_status, lifecycle_action.value
            ).value
        except rewrite_task_machine.TransitionError:
            return False
        if task["status"] in {"todo", "in_progress"}:
            task.pop("waiting_for", None)
    task["last_update"] = timestamp
    # Reassignment creates a new generation identity. Retire any prior reopen
    # outbox row atomically so it cannot suppress replacement dispatch.
    task.pop(REVIEW_REQUEUE_INTENT_KEY, None)
    task["generation"] = old_generation + 1
    if recovery_receipt is None:
        task["next"] = message
    if recovery_receipt is not None:
        role = str(recovery_receipt.get("recovery_role") or "owner")
        replacement_agent = (
            assignment.new_reviewer if role == "reviewer" else assignment.new_owner
        )
        recovery_receipt.update(
            {
                "status": "reassigned",
                "last_attempt_at": timestamp,
                "attempt_count": int(recovery_receipt.get("attempt_count", 0) or 0) + 1,
                "reassigned_at": timestamp,
                "replacement": {
                    "role": role,
                    "agent": replacement_agent,
                    "owner": assignment.new_owner,
                    "reviewer": assignment.new_reviewer,
                    "task_generation": old_generation + 1,
                    "queue_event_id": None,
                    "worker_run_id": None,
                },
            }
        )
        receipts = status.get(WORKER_RECOVERY_RECEIPTS_KEY)
        if not isinstance(receipts, dict):
            return False
        receipts[recovery_receipt["receipt_id"]] = deepcopy(recovery_receipt)
        task[WORKER_RECOVERY_TASK_KEY] = _worker_recovery_pointer(recovery_receipt)

    if resolve_open_blockers:
        for blocker in status.get("blockers", []) or []:
            if blocker.get("task_id") != task_id or blocker.get("status") == "resolved":
                continue
            blocker["status"] = "resolved"
            blocker["resolved_at"] = timestamp
            blocker["resolution_ref"] = f"recovery_reassignment:{task_id}"

    for handoff in status.get("handoffs", []) or []:
        if handoff.get("task_id") != task_id or handoff.get("status") == "done":
            continue
        if resolve_open_handoffs:
            handoff["status"] = "done"
            handoff["resolved_at"] = timestamp
            continue
        target = str(handoff.get("to") or "")
        if target in {old_owner, old_reviewer} and target not in {new_owner, new_reviewer}:
            handoff["status"] = "done"
            handoff["resolved_at"] = timestamp

    if handoff_to:
        status.setdefault("handoffs", []).append(
            {
                "task_id": task_id,
                "from": handoff_from or old_owner or old_reviewer or new_owner,
                "to": handoff_to,
                "message": message,
                "status": "pending",
                "created_at": timestamp,
            }
        )

    event = rewrite_task_machine.build_assignment_activity_event(
        task_id=task_id,
        timestamp=timestamp,
        assignment=assignment,
        old_generation=old_generation,
        new_generation=old_generation + 1,
    )
    if exception is not None:
        event["review_independence_exception"] = exception
    if recovery_receipt is not None:
        event["recovery_receipt_id"] = recovery_receipt["receipt_id"]
        event["worker_recovery_receipt"] = deepcopy(recovery_receipt)
    status["status_activity_outbox"] = _status_activity_outbox([event])
    write_status(config, status, source="supervisor-reassignment")
    return True


def persist_task_reassignment(
    config: dict[str, Any],
    *,
    task_id: str,
    new_owner: str,
    new_reviewer: str,
    message: str,
    lifecycle_action: rewrite_task_machine.TaskAction | None = None,
    handoff_to: str | None = None,
    handoff_from: str | None = None,
    resolve_open_blockers: bool = False,
    resolve_open_handoffs: bool = False,
    expected_owner: str | None = None,
    expected_reviewer: str | None = None,
    expected_status: str | None = None,
    expected_generation: int | None = None,
    worker_recovery_receipt: Mapping[str, Any] | None = None,
    expected_rejection: Mapping[str, Any] | None = None,
) -> bool:
    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        applied = _persist_task_reassignment_locked(
            config,
            task_id=task_id,
            new_owner=new_owner,
            new_reviewer=new_reviewer,
            message=message,
            lifecycle_action=lifecycle_action,
            handoff_to=handoff_to,
            handoff_from=handoff_from,
            resolve_open_blockers=resolve_open_blockers,
            resolve_open_handoffs=resolve_open_handoffs,
            expected_owner=expected_owner,
            expected_reviewer=expected_reviewer,
            expected_status=expected_status,
            expected_generation=expected_generation,
            worker_recovery_receipt=worker_recovery_receipt,
            expected_rejection=expected_rejection,
        )
    if not applied:
        return False
    return sync_status_pipeline(config)


def _worker_recovery_pointer_matches_replacement_generation(
    task: Mapping[str, Any],
    expected_generation: int,
) -> bool:
    """Return True unless task.worker_recovery.replacement_generation conflicts."""

    pointer = task.get(WORKER_RECOVERY_TASK_KEY)
    if not isinstance(pointer, Mapping):
        return True
    raw_rep_gen = pointer.get("replacement_generation")
    if raw_rep_gen is None:
        return True
    return _strict_positive_int(raw_rep_gen) == expected_generation


def _mark_worker_recovery_materialized_locked(
    config: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    expected_generation: int,
    queue_event_id: str,
    worker_run_id: str,
) -> bool:
    """Backfill replacement lineage after the runtime launch receipt is durable."""

    status = load_status(config)
    task = next(
        (item for item in (status.get("tasks") or []) if item.get("id") == task_id),
        None,
    )
    if (
        task is None
        or task.get("review_decision_intent") not in (None, {}, [])
        or task_generation(task) != expected_generation
    ):
        return False
    receipt = _canonical_worker_recovery_receipt(status, task)
    if receipt is None or str(receipt.get("receipt_id") or "") != receipt_id:
        return False
    replacement = receipt.get("replacement")
    if not isinstance(replacement, Mapping):
        return False
    if _strict_positive_int(replacement.get("task_generation")) != expected_generation:
        return False
    if not _worker_recovery_pointer_matches_replacement_generation(
        task, expected_generation
    ):
        return False
    prior_queue = str(replacement.get("queue_event_id") or "")
    prior_worker = str(replacement.get("worker_run_id") or "")
    if prior_queue and prior_queue != queue_event_id:
        return False
    if prior_worker and prior_worker != worker_run_id:
        return False
    if (
        str(receipt.get("status") or "") == "materialized"
        and prior_queue == queue_event_id
        and prior_worker == worker_run_id
    ):
        return True
    timestamp = utc_now()
    receipt["status"] = "materialized"
    receipt["materialized_at"] = timestamp
    receipt["replacement"] = {
        **dict(replacement),
        "queue_event_id": queue_event_id,
        "worker_run_id": worker_run_id,
    }
    receipts = status.get(WORKER_RECOVERY_RECEIPTS_KEY)
    if not isinstance(receipts, dict):
        return False
    receipts[receipt_id] = deepcopy(receipt)
    task[WORKER_RECOVERY_TASK_KEY] = _worker_recovery_pointer(receipt)
    event = _worker_recovery_activity_event(
        receipt,
        event_type="worker_lost_lease_recovery_materialized",
        timestamp=timestamp,
        message=(
            f"Lost-lease recovery {receipt_id} materialized replacement worker "
            f"{worker_run_id} from queue intent {queue_event_id}."
        ),
    )
    composed = _compose_status_activity_outbox(
        status.get("status_activity_outbox"), event
    )
    if composed is None:
        return False
    status["status_activity_outbox"] = composed
    write_status(config, status, source="supervisor-worker-recovery-materialized")
    return True


class _WorkerRecoveryMaterialization(NamedTuple):
    receipt_id: str
    task_id: str
    expected_generation: int
    queue_event_id: str
    worker_run_id: str
    require_started_binding: bool = False


def _commit_worker_recovery_materializations(
    config: dict[str, Any],
    materializations: list[_WorkerRecoveryMaterialization],
    *,
    sync_projection: bool = True,
    revalidate_runtime: bool = False,
    runtime_state_snapshot: Mapping[str, Any] | None = None,
) -> bool:
    """Backfill matching replacement lineage receipts in one canonical commit."""
    if not materializations:
        return False
    status_path = config_path(config, "status_file")
    applied = replay = False
    runtime_lock = (
        runtime_state_lock(config, shared=True, nonblocking=False)
        if revalidate_runtime
        else nullcontext()
    )
    with runtime_lock:
        live_runtime = (
            load_runtime_state(config)
            if revalidate_runtime
            else runtime_state_snapshot
        )
        with canonical_task_state_lock_file(
            status_path,
            shared=False,
            nonblocking=False,
        ):
            status = load_status(config)
            tasks = task_index_from_status(config, status)
            events = _validated_status_activity_outbox_events(
                status.get("status_activity_outbox")
            )
            if events is None:
                return False
            by_id = {event["event_id"]: event for event in events}
            receipts = status.get(WORKER_RECOVERY_RECEIPTS_KEY)
            if not isinstance(receipts, dict):
                return False
            seen_receipt_ids: set[str] = set()
            staged_events: dict[str, dict[str, Any]] = {}
            staged: list[
                tuple[
                    str,
                    dict[str, Any],
                    dict[str, Any],
                    dict[str, Any],
                    dict[str, Any],
                ]
            ] = []
            for item in materializations:
                receipt_id = str(item.receipt_id or "").strip()
                task_id = str(item.task_id or "").strip()
                queue_event_id = str(item.queue_event_id or "").strip()
                worker_run_id = str(item.worker_run_id or "").strip()
                expected_gen = _strict_positive_int(item.expected_generation)
                if (
                    not receipt_id
                    or not task_id
                    or not queue_event_id
                    or not worker_run_id
                    or expected_gen is None
                    or receipt_id in seen_receipt_ids
                ):
                    continue
                task = tasks.get(task_id)
                if (
                    not isinstance(task, dict)
                    or task.get("review_decision_intent") not in (None, {}, [])
                ):
                    continue
                try:
                    current_gen = task_generation(task)
                except (TypeError, ValueError, RuntimeError):
                    continue
                if current_gen != expected_gen:
                    continue
                receipt = _canonical_worker_recovery_receipt(status, task)
                if receipt is None or str(receipt.get("receipt_id") or "") != receipt_id:
                    continue
                receipt_status = str(receipt.get("status") or "")
                if receipt_status not in {"reassigned", "materialized"}:
                    continue
                replacement = receipt.get("replacement")
                if not isinstance(replacement, Mapping):
                    continue
                if _strict_positive_int(replacement.get("task_generation")) != expected_gen:
                    continue
                if not _worker_recovery_pointer_matches_replacement_generation(
                    task, expected_gen
                ):
                    continue
                prior_queue = str(replacement.get("queue_event_id") or "")
                prior_worker = str(replacement.get("worker_run_id") or "")
                if prior_queue and prior_queue != queue_event_id:
                    continue
                if prior_worker and prior_worker != worker_run_id:
                    continue
                if receipt_status == "materialized":
                    if prior_queue == queue_event_id and prior_worker == worker_run_id:
                        replay = True
                    continue
                if live_runtime is not None:
                    matched, ambiguous, _from_started = _match_worker_recovery_backfill_candidate(
                        config,
                        live_runtime,
                        receipt_id=receipt_id,
                        task_id=task_id,
                        generation=expected_gen,
                        allow_queued_adoption=not item.require_started_binding,
                    )
                    if ambiguous or matched != (queue_event_id, worker_run_id):
                        continue
                worker_info = receipt.get("worker")
                if worker_info is not None and not isinstance(worker_info, Mapping):
                    continue
                timestamp = utc_now()
                try:
                    updated_receipt = deepcopy(receipt)
                    updated_receipt["status"] = "materialized"
                    updated_receipt["materialized_at"] = timestamp
                    updated_receipt["replacement"] = {
                        **dict(replacement),
                        "queue_event_id": queue_event_id,
                        "worker_run_id": worker_run_id,
                    }
                    pointer = _worker_recovery_pointer(updated_receipt)
                    event = _worker_recovery_activity_event(
                        updated_receipt,
                        event_type="worker_lost_lease_recovery_materialized",
                        timestamp=timestamp,
                        message=(
                            f"Lost-lease recovery {receipt_id} materialized replacement worker "
                            f"{worker_run_id} from queue intent {queue_event_id}."
                        ),
                    )
                except (AttributeError, KeyError, TypeError, ValueError):
                    continue
                event_id = str(event.get("event_id") or "")
                if not event_id:
                    continue
                existing = (
                    staged_events.get(event_id)
                    if event_id in staged_events
                    else by_id.get(event_id)
                )
                if existing is not None:
                    if existing != event:
                        continue
                    replay = True
                else:
                    staged_events[event_id] = event
                seen_receipt_ids.add(receipt_id)
                staged.append((receipt_id, task, updated_receipt, pointer, event))
            if staged:
                for receipt_id, task, updated_receipt, pointer, event in staged:
                    by_id.setdefault(event["event_id"], event)
                    receipts[receipt_id] = updated_receipt
                    task[WORKER_RECOVERY_TASK_KEY] = pointer
                status["status_activity_outbox"] = _status_activity_outbox(
                    list(by_id.values())
                )
                write_status(config, status, source="supervisor-worker-recovery-materialized")
                applied = True
    if not (applied or replay):
        return False
    if sync_projection:
        sync_status_pipeline(config)
    return True


def mark_worker_recovery_materialized(
    config: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    task_generation: int,
    queue_event_id: str,
    worker_run_id: str,
    sync_projection: bool = True,
) -> bool:
    if not all((receipt_id, task_id, queue_event_id, worker_run_id)):
        return False
    return _commit_worker_recovery_materializations(
        config,
        [
            _WorkerRecoveryMaterialization(
                receipt_id=receipt_id,
                task_id=task_id,
                expected_generation=task_generation,
                queue_event_id=queue_event_id,
                worker_run_id=worker_run_id,
            )
        ],
        sync_projection=sync_projection,
    )


def _rearm_worker_recovery_receipt_locked(
    config: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    expected_generation: int,
    reason: str,
) -> bool:
    """Return an unmaterialized replacement to its typed pending fence."""

    status = load_status(config)
    if status.get("status_activity_outbox") not in (None, {}, []):
        return False
    task = task_index_from_status(config, status).get(task_id)
    if (
        task is None
        or task.get("review_decision_intent") not in (None, {}, [])
        or task_generation(task) != expected_generation
    ):
        return False
    receipt = _canonical_worker_recovery_receipt(status, task)
    if receipt is None or str(receipt.get("receipt_id") or "") != receipt_id:
        return False
    replacement = receipt.get("replacement")
    try:
        replacement_generation = int(
            (replacement or {}).get("task_generation") or 0
        )
    except (AttributeError, TypeError, ValueError):
        return False
    if (
        str(receipt.get("status") or "") != "reassigned"
        or not isinstance(replacement, Mapping)
        or replacement_generation != expected_generation
        or not _worker_recovery_pointer_matches_replacement_generation(
            task, expected_generation
        )
    ):
        return False

    timestamp = utc_now()
    history = receipt.get("replacement_history")
    history = list(history) if isinstance(history, list) else []
    history.append(
        {
            **deepcopy(dict(replacement)),
            "retired_at": timestamp,
            "retired_reason": reason,
        }
    )
    receipt.update(
        {
            "status": "pending",
            "fence_generation": expected_generation,
            "last_attempt_at": timestamp,
            "replacement": None,
            "replacement_history": history,
        }
    )
    receipts = status.get(WORKER_RECOVERY_RECEIPTS_KEY)
    if not isinstance(receipts, dict):
        return False
    receipts[receipt_id] = deepcopy(receipt)
    task[WORKER_RECOVERY_TASK_KEY] = _worker_recovery_pointer(receipt)
    task["last_update"] = timestamp
    message = (
        f"Supervisor retained lost-lease fence {receipt_id} after an "
        f"unmaterialized replacement became unavailable: {reason}"
    )
    event = _worker_recovery_activity_event(
        receipt,
        event_type="worker_lost_lease_recovery_retry_pending",
        timestamp=timestamp,
        message=message,
        # One receipt may exhaust more than one replacement generation. Keep
        # each retry transaction independently idempotent in the activity log.
        event_identity=f"generation-{expected_generation}-attempt-{len(history)}",
    )
    composed = _compose_status_activity_outbox(
        status.get("status_activity_outbox"), event
    )
    if composed is None:
        return False
    status["status_activity_outbox"] = composed
    write_status(config, status, source="supervisor-worker-recovery-retry")
    return True


def rearm_worker_recovery_receipt(
    config: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    task_generation: int,
    reason: str,
) -> bool:
    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        applied = _rearm_worker_recovery_receipt_locked(
            config,
            receipt_id=receipt_id,
            task_id=task_id,
            expected_generation=task_generation,
            reason=reason,
        )
    if not applied:
        return False
    sync_status_pipeline(config)
    return True


def assignment_terminal_unavailability(
    config: dict[str, Any],
    state: dict[str, Any],
    agent_name: str | None,
) -> str | None:
    """Return durable terminal unavailability, never a stale/unknown probe."""

    agent_id = normalize_agent_id(agent_name)
    if not agent_id or agent_id not in (config.get("agents", {}) or {}):
        return "unknown_agent"
    if agent_dispatch_capacity(config, agent_id) == 0:
        return "configured_zero_capacity"
    lane = delivery_lane_for_agent(config, agent_id)
    endpoints = [
        endpoint
        for endpoint in lane.endpoints
        if endpoint.endpoint_id
        and endpoint.provider_id
        and endpoint.account_id
        and endpoint.enabled
        and endpoint.can_auto_deliver
    ]
    if not endpoints:
        return "configured_no_delivery_endpoint"
    health = runtime_delivery_health(state)
    terminal_reasons: list[str] = []
    for delivery_endpoint in endpoints:
        endpoint = rewrite_provider_health.endpoint_health_entry(
            health, delivery_endpoint.endpoint_id
        )
        account_entry = rewrite_provider_health.account_health_entry(
            health, delivery_endpoint.account_id
        )
        if (
            account_entry.get("state")
            == rewrite_provider_health.DeliveryHealthState.RETRY_AFTER.value
            and str(account_entry.get("reason_kind") or "") == "quota_terminal"
        ):
            terminal_reasons.append(
                f"terminal_quota:{delivery_endpoint.provider_id}"
            )
            continue
        if (
            endpoint.get("state")
            == rewrite_provider_health.DeliveryHealthState.UNAVAILABLE.value
            and str(endpoint.get("reason_kind") or "") == "auth"
        ):
            terminal_reasons.append(
                f"terminal_auth:{delivery_endpoint.provider_id}"
            )
            continue
        # One physical endpoint that is healthy, stale, or retryable keeps the
        # logical lane recoverable in place.  Reassign only when every exact
        # endpoint is durably terminal.
        return None
    return terminal_reasons[0] if terminal_reasons else None


LOAD_BALANCE_REASON = "sustained_lane_saturation"


def assignment_saturated_recoverable(
    config: dict[str, Any],
    owner: str,
    *,
    agent_loads: Mapping[str, list[int]],
    fallback_candidates: list[str],
) -> str | None:
    """Return the load-balance reason when a fully-healthy owner lane is
    saturated and a configured fallback currently has spare capacity.

    This is deliberately narrow and never overlaps
    ``assignment_terminal_unavailability``: it only looks at current
    occupancy vs. ``agents.<id>.max_parallel``, never at health/auth/quota,
    and only returns non-None when a *configured* fallback (not an arbitrary
    roster agent) is presently under its own capacity. Callers must also
    hold this condition for a minimum duration before acting on it -- a
    momentarily full lane is normal dispatch noise, not a load-balance
    signal, and treating it as one would thrash ownership every cycle.
    """

    capacity = agent_dispatch_capacity(config, normalize_agent_id(owner))
    if capacity <= 0:
        return None
    if len(agent_loads.get(owner, [])) < capacity:
        return None
    for candidate in fallback_candidates:
        candidate_capacity = agent_dispatch_capacity(config, normalize_agent_id(candidate))
        if candidate_capacity <= 0:
            continue
        if len(agent_loads.get(candidate, [])) < candidate_capacity:
            return LOAD_BALANCE_REASON
    return None


LOAD_BALANCE_TRANSIENT_REASON = "owner_transiently_blocked"


def assignment_transiently_blocked_recoverable(
    config: dict[str, Any],
    task: dict[str, Any],
    owner: str,
    *,
    state: dict[str, Any],
    agent_loads: Mapping[str, list[Any]] | None = None,
    fallback_candidates: list[str],
) -> str | None:
    """Return the load-balance reason when the owner cannot take this task
    right now for ANY reason -- stale/unknown health cache, a short
    retry-after window, zero capacity -- while a configured fallback
    currently has live spare capacity and satisfies dispatch readiness.

    Unlike ``assignment_terminal_unavailability`` this does not require the
    block to be durable: ``agent_can_take_task`` already fails closed on
    anything short of a currently-healthy endpoint and account, which covers
    transient states that normally clear on their own within one probe
    cycle. Precisely because most of these self-heal quickly, callers MUST
    hold this condition for the same minimum duration as
    ``assignment_saturated_recoverable`` before acting -- reassigning away
    from an owner that was about to recover on its own just churns
    ownership for nothing.

    Requires at least one configured fallback candidate to have live spare
    capacity (current load < dispatch capacity) according to the canonical
    active-load model, and satisfy dispatch readiness via ``agent_can_take_task``.
    A healthy fallback already at max_parallel is ineligible.
    """

    if agent_can_take_task(config, owner, task, state=state):
        return None
    if agent_loads is None:
        active_statuses = normalized_status_set(
            ready_dispatch_settings(config).get("active_worker_statuses"), []
        )
        agent_loads = agent_dispatch_loads(config, state, active_statuses)
    for candidate in fallback_candidates:
        candidate_capacity = agent_dispatch_capacity(config, normalize_agent_id(candidate))
        if candidate_capacity <= 0:
            continue
        candidate_name = canonical_agent_name(config, candidate) or candidate
        candidate_load = len(agent_loads.get(candidate, agent_loads.get(candidate_name, [])))
        if candidate_load >= candidate_capacity:
            continue
        if agent_can_take_task(config, candidate, task, state=state):
            return LOAD_BALANCE_TRANSIENT_REASON
    return None


def _demand_endpoint_health_refresh(
    config: dict[str, Any],
    agent_name: str,
    *,
    endpoint_health: Mapping[str, rewrite_dispatch_admission.HealthRecord],
    account_health: Mapping[str, rewrite_dispatch_admission.HealthRecord],
    now: datetime,
    targets: list[dict[str, str]],
) -> None:
    """Append a due refresh target for ``agent_name``'s endpoint(s), if any.

    Shared by every fallback-candidate refresh scan so a candidate's
    viability is judged by exactly one rule (``health_gate_for_endpoint``)
    instead of independently-maintained copies that can silently disagree --
    as they did until 2026-08-17 (OPS-HEALTH-GATE-ACCOUNT-PRECEDENCE-20260817
    / OPS-HEALTH-GATE-UNIFY-20260817).
    """

    if not agent_name:
        return
    lane = delivery_lane_for_agent(config, normalize_agent_id(agent_name))
    for endpoint in lane.endpoints:
        if (
            not endpoint.endpoint_id
            or not endpoint.provider_id
            or not endpoint.account_id
            or not endpoint.enabled
            or not endpoint.can_auto_deliver
        ):
            continue
        _reason, refresh_target = rewrite_dispatch_admission.health_gate_for_endpoint(
            endpoint_id=endpoint.endpoint_id,
            account_id=endpoint.account_id,
            endpoint_health=endpoint_health,
            account_health=account_health,
            now=now,
        )
        if refresh_target is None:
            continue
        target = {"scope": refresh_target.scope.value, "id": refresh_target.identifier}
        if target not in targets:
            targets.append(target)


def unavailable_assignment_fallback_refresh_targets(
    config: dict[str, Any],
    state: dict[str, Any],
    status: Mapping[str, Any],
) -> list[dict[str, str]]:
    """Request bounded live evidence for possible reassignment targets.

    Recovery cannot safely bind a task to a fallback whose credential health
    is stale or unknown.  Without this demand path, however, only the broken
    incumbent is probed and every alternative can remain unknown forever.
    The normal observer applies the configured per-cycle bound.
    """

    settings = worker_reassignment_settings(config)
    if not settings.get("enabled", True):
        return []
    review_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("review_statuses"), ["review"]
    )
    eligible_owner_statuses = {"todo", "in_progress", "review_approved", "blocked"}
    health = runtime_delivery_health(state)
    endpoint_records = _admission_health_records(health, "endpoints")
    account_records = _admission_health_records(health, "accounts")
    now = datetime.now(timezone.utc)
    targets: list[dict[str, str]] = []

    def demand_refresh(agent_name: str) -> None:
        _demand_endpoint_health_refresh(
            config,
            agent_name,
            endpoint_health=endpoint_records,
            account_health=account_records,
            now=now,
            targets=targets,
        )

    for task in status.get("tasks", []) or []:
        if not isinstance(task, dict):
            continue
        task_status = str(task.get("status") or "").strip().lower()
        owner = canonical_agent_name(config, str(task.get("owner") or ""))
        reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))
        role = ""
        unavailable_actor = ""
        mapping: dict[str, Any] = {}
        excluded: set[str] = set()
        if task_status in review_statuses and not reviewer_is_explicit_human_gate(reviewer):
            if assignment_terminal_unavailability(config, state, reviewer):
                role = "reviewer"
                unavailable_actor = reviewer
                mapping = settings.get("reviewer_fallbacks", {}) or {}
                excluded = {owner, reviewer}
        elif task_status in eligible_owner_statuses:
            if assignment_terminal_unavailability(config, state, owner):
                role = "owner"
                unavailable_actor = owner
                mapping = settings.get("owner_fallbacks", {}) or {}
                excluded = {owner, reviewer}
        if not role:
            continue

        for candidate in reassignment_candidate_order(
            config,
            mapping,
            roots=[unavailable_actor],
            exclude=excluded,
        ):
            if role == "reviewer" and candidate.casefold() == owner.casefold():
                continue
            demand_refresh(candidate)
            if role != "owner" or reviewer_is_explicit_human_gate(reviewer):
                continue
            # plan_task_assignment_pair must also pair the reassigned owner
            # with a reviewer it can independently verify healthy. A stale
            # incumbent reviewer (nobody dispatched to it recently, not any
            # durable unavailability of its own) would otherwise never get
            # re-probed, and the planner would have a viable owner with no
            # viable reviewer to pair it with -- see reviewer_fallback_search_order.
            demand_refresh(reviewer)
            for reviewer_candidate in reviewer_fallback_search_order(
                config,
                settings,
                reviewer=reviewer,
                owner=owner,
                candidate_owner=candidate,
            ):
                if reviewer_candidate.casefold() == candidate.casefold():
                    continue
                demand_refresh(reviewer_candidate)
    return targets


def zero_fleet_assignment_refresh_targets(
    config: dict[str, Any],
    state: Mapping[str, Any],
    status: Mapping[str, Any],
    *,
    live_total: int,
) -> list[dict[str, str]]:
    """Demand fallback-candidate health refresh while the fleet is at zero.

    ``unavailable_assignment_fallback_refresh_targets`` only widens its scan
    past the incumbent once that incumbent is durably (terminally)
    unavailable -- correct restraint while a worker is still running,
    because a live worker keeps touching its own lane and a merely stale
    probe self-heals within one more dispatch/recovery cycle anyway. Once
    the fleet reaches zero active workers nothing does that anymore: the
    incumbent's evidence goes ``unknown`` on the ordinary
    ``delivery_health.evidence_ttl_seconds`` clock, which is not "terminal",
    so the terminal-only scan stays silent, and
    ``idle_delivery_health_refresh_targets`` only refreshes the exact
    incumbent recorded on the canonical task row -- never the configured
    fallback candidates that ``plan_task_assignment_pair`` /
    ``worker_recovery_assignment_pair`` actually need probed to place ready
    work or replace a lost worker. With zero workers left to ever touch
    those fallback lanes again, this is a self-lock: dispatch and recovery
    both retry every cycle, but every retry reads the same stale evidence
    because nothing ever asked to refresh it. This closes that gap by
    demanding the same configured owner/reviewer fallback graph
    ``unavailable_assignment_fallback_refresh_targets`` would eventually
    demand -- same probe budget, same health gate -- for every dispatch-ready
    task and every task fenced behind a pending worker-recovery receipt, but
    only while ``live_total == 0``. A running fleet must gain no extra probes
    from this path; its own dispatch/recovery cycles already regenerate this
    demand as they touch each lane.
    """

    if live_total > 0:
        return []
    settings = worker_reassignment_settings(config)
    review_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("review_statuses"), ["review"]
    )
    eligible_owner_statuses = {"todo", "in_progress", "review_approved", "blocked"}
    health = runtime_delivery_health(state)
    endpoint_records = _admission_health_records(health, "endpoints")
    account_records = _admission_health_records(health, "accounts")
    now = datetime.now(timezone.utc)
    targets: list[dict[str, str]] = []

    def demand_refresh(agent_name: str) -> None:
        _demand_endpoint_health_refresh(
            config,
            agent_name,
            endpoint_health=endpoint_records,
            account_health=account_records,
            now=now,
            targets=targets,
        )

    for task in status.get("tasks", []) or []:
        if not isinstance(task, dict):
            continue
        task_status = str(task.get("status") or "").strip().lower()
        owner = canonical_agent_name(config, str(task.get("owner") or ""))
        reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))
        pending_recovery = task_has_pending_worker_recovery(task)
        owner_side = pending_recovery or task_status in eligible_owner_statuses
        reviewer_side = (
            pending_recovery or task_status in review_statuses
        ) and not reviewer_is_explicit_human_gate(reviewer)
        if not owner_side and not reviewer_side:
            continue

        # ``plan_task_assignment_pair`` and ``worker_recovery_assignment_pair``
        # do not only walk the fallback graph from the current canonical
        # owner/reviewer -- a pending recovery receipt also seeds its search
        # from the pre-loss "previous" owner/reviewer and excludes the lost
        # agent itself. Mirror that here so this demand scan discovers every
        # root the real planners can actually use, not just the ones the
        # unavailable-fallback scan already widens to once an incumbent is
        # terminally unavailable.
        receipt = _canonical_worker_recovery_receipt(status, task) if pending_recovery else None
        previous = receipt.get("previous") if isinstance(receipt, Mapping) else None
        previous = previous if isinstance(previous, Mapping) else {}
        previous_owner = canonical_agent_name(config, str(previous.get("owner") or ""))
        previous_reviewer = canonical_agent_name(config, str(previous.get("reviewer") or ""))
        lost_agent = (
            canonical_agent_name(
                config, str((receipt.get("worker") or {}).get("agent") or "")
            )
            if isinstance(receipt, Mapping)
            else ""
        )

        owner_candidates: list[str] = []
        if owner_side:
            demand_refresh(owner)
            # ``plan_task_assignment_pair`` excludes only the incumbent owner
            # itself (``reassignment_candidate_order(..., exclude={owner})``)
            # -- it "never rejects an otherwise viable owner merely because
            # that agent is the incumbent reviewer". Excluding the reviewer
            # here too silently dropped exactly that candidate (for example
            # Codex -> [Codex2] with reviewer Codex2) from ever being probed,
            # so the real planner's viable (Codex2, <new reviewer>) pair
            # stayed unreachable behind stale evidence forever.
            owner_exclude = {owner} | ({lost_agent} if lost_agent else set())
            owner_roots = [name for name in (owner, previous_owner) if name]
            for candidate in reassignment_candidate_order(
                config,
                settings.get("owner_fallbacks", {}) or {},
                roots=owner_roots,
                exclude=owner_exclude,
            ):
                demand_refresh(candidate)
                owner_candidates.append(candidate)

        # ``plan_task_assignment_pair`` pairs every candidate owner it finds
        # (including the incumbent) with a reviewer fallback search rooted at
        # that candidate -- it does this whenever it considers an owner
        # reassignment at all, not only when the task's own status also
        # happens to fall in ``review_statuses``. An ordinary ``todo`` /
        # ``in_progress`` task never enters ``review_statuses``, so gating
        # this chain behind ``reviewer_side`` left every such task's reviewer
        # fallback graph undemanded: a stale incumbent or fallback reviewer
        # then starved every owner-reassignment attempt the real planner
        # would otherwise have completed.
        seen_reviewer_candidates: set[str] = set()

        def demand_reviewer_chain(candidate_owner: str) -> None:
            for reviewer_candidate in reviewer_fallback_search_order(
                config,
                settings,
                reviewer=reviewer,
                owner=owner,
                candidate_owner=candidate_owner,
            ):
                key = reviewer_candidate.casefold()
                if key in seen_reviewer_candidates:
                    continue
                seen_reviewer_candidates.add(key)
                demand_refresh(reviewer_candidate)

        if (owner_side or reviewer_side) and not reviewer_is_explicit_human_gate(reviewer):
            demand_refresh(reviewer)
            demand_reviewer_chain(owner)
            for candidate in owner_candidates:
                demand_reviewer_chain(candidate)

        if reviewer_side:
            # ``worker_recovery_assignment_pair``'s reviewer-role search also
            # seeds reviewer fallbacks from the receipt's previous
            # owner/reviewer roots, excluding the lost agent.
            reviewer_recovery_roots = [
                name for name in (reviewer, owner, previous_reviewer, previous_owner) if name
            ]
            if previous_reviewer or previous_owner:
                reviewer_exclude = {reviewer, owner} | ({lost_agent} if lost_agent else set())
                for candidate in reassignment_candidate_order(
                    config,
                    settings.get("reviewer_fallbacks", {}) or {},
                    roots=reviewer_recovery_roots,
                    exclude=reviewer_exclude,
                ):
                    key = candidate.casefold()
                    if key in seen_reviewer_candidates:
                        continue
                    seen_reviewer_candidates.add(key)
                    demand_refresh(candidate)
    return targets


def queued_intent_health_refresh_targets(
    config: dict[str, Any],
    state: Mapping[str, Any],
    queue_snapshot: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Demand delivery health refresh for unstarted queued intents needing fresh evidence."""
    health = runtime_delivery_health(state)
    endpoint_records = _admission_health_records(health, "endpoints")
    account_records = _admission_health_records(health, "accounts")
    now = datetime.now(timezone.utc)
    targets: list[dict[str, str]] = []
    queue_records = (state.get("queue") or {}).get("events") or {}
    for event in queue_snapshot:
        record = queue_records.get(str(event.get("event_id") or "")) or {}
        status = str(record.get("status") or "")
        if status in {"completed", "failed", "started", "waiting_approval"}:
            continue
        if status == "retry_backoff":
            next_retry_at = _parse_iso_utc(str(record.get("next_retry_at") or ""))
            if next_retry_at is not None and next_retry_at > now:
                continue
        _demand_endpoint_health_refresh(
            config,
            str(event.get("target_agent") or event.get("target_display_name") or ""),
            endpoint_health=endpoint_records,
            account_health=account_records,
            now=now,
            targets=targets,
        )
    return targets


def task_has_explicit_recovery_hold(
    status: Mapping[str, Any], task: Mapping[str, Any], *, config: Mapping[str, Any] | None = None,
) -> bool:
    """Never use provider reassignment to resolve a canonical task dependency."""
    return inspect_dispatch_wait(config or {}, status, task)["recovery_hold"]


def _source_owner_pair(
    config: dict[str, Any], state: dict[str, Any], task: dict[str, Any],
    candidate_owner: str, *, excluded_reviewers: set[str], ready_pairs_tried: bool = False,
) -> tuple[str, str] | None:
    """Defer reviewer health only, never configured capacity or independence."""
    family = agent_family(candidate_owner)
    if not family:
        return None
    configured = {
        display_name_for(config, endpoint.endpoint_id)
        for endpoint in _configured_delivery_endpoints(config)
        if account_concurrency_limit(config, endpoint.endpoint_id)
    }
    allowed = [name for name in configured if agent_family(name) not in (None, family)]
    # Lost-lease recovery already tried ready pairs for every owner. The
    # rejecting reviewer is a new owner candidate here, so try ready first.
    for require_ready in ((False,) if ready_pairs_tried else (True, False)):
        pair = plan_task_assignment_pair(
            config, task, state=state, owner_candidates=[candidate_owner],
            allowed_reviewers=allowed, excluded_reviewers=excluded_reviewers,
            require_reviewer_ready=require_ready,
        )
        if pair:
            return pair
    return None


def _task_source_authors(
    config: dict[str, Any], task: dict[str, Any], binding: Mapping[str, Any] | None,
) -> set[str] | None:
    """Identify task authors at a bound head or on an unfinished owner branch."""
    task_id = task["id"]
    branch = worker_task_branch(config, task_id)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "--no-replace-objects", *args], cwd=source,
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout

    try:
        repository = validate_task_repository_scope(config, task)
        source = worker_worktree_source_root(config, repository_id=repository)
        base_ref = worker_repository_base_ref(config, repository)
        if git("rev-parse", "--is-shallow-repository").strip() != "false":
            return None
        if binding is None:
            # A lost lease can precede the first commit. Check both refs so
            # neither an unpushed anchor nor a pushed partial head is missed.
            heads = git("for-each-ref", "--format=%(objectname)",
                        f"refs/heads/{branch}", f"refs/remotes/origin/{branch}").splitlines()
            if not heads:
                return set()
        else:
            head = str(binding.get("head_sha") or "")
            if (binding.get("head_branch") != branch or not re.fullmatch(r"[0-9a-f]{40}", head)
                    or base_ref != f"origin/{binding.get('base')}"):
                return None
            heads = [head]
            if binding.get("kind") == "pull_request":
                base_ref = str(binding.get("base_sha") or "")
                if not re.fullmatch(r"[0-9a-f]{40}", base_ref):
                    return None
            elif (binding.get("repository") != repository_slug(config, repository)
                  or git("rev-parse", "--verify", f"refs/heads/{branch}").strip() != head):
                # Never infer authors from a newer branch after a rejection.
                return None
        base = git("rev-parse", "--verify", f"{base_ref}^{{commit}}").strip()
        history = git("log", "-z", "--format=%H %P%n%B", *heads, f"^{base}", "--")
        authors = set()
        for record in history.split("\x00"):
            if not record:
                continue
            header, _, body = record.partition("\n")
            commit, *parents = header.split()
            trailers = _BRANCH_TRAILER_RE.findall(body)
            if len(parents) > 1 and not trailers:
                # Attributed resolutions count as source below. Only an
                # automatic two-parent base refresh can omit trailers. Compare
                # against Git's automatic merge, not a combined diff (which
                # hides resolutions matching either parent's version).
                if len(parents) != 2:
                    return None
                git("merge-base", "--is-ancestor", parents[1], base)
                if git("show", "--remerge-diff", "--format=", "--no-ext-diff",
                       "--no-textconv", "--ignore-submodules=none", commit, "--"):
                    return None
                continue
            agents = [value for key, value in trailers if key == "LLM-Agent"]
            if [value for key, value in trailers if key == "Task-ID"] != [task_id] or len(agents) != 1:
                return None
            author = canonical_agent_name(config, agents[0])
            if not agent_is_known(config, author):
                return None
            authors.add(author)
        return authors if binding is None or task["owner"] in authors else None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def _pending_source_rejection(status: Mapping[str, Any], task: Mapping[str, Any]) -> bool:
    intent = task_review_requeue_intent(task)
    recovery = task.get(WORKER_RECOVERY_TASK_KEY)
    bridge = task.get("github_review_bridge")
    if (
        not intent
        or not isinstance(bridge, Mapping)
        or bridge.get("decision") != "reopen"
        or bridge.get("actor") != task["reviewer"]
        or bridge.get("mode") != "pull_request_review"
        or not bridge.get("pr")
        or not bridge.get("github_review_id")
        or intent["task_generation"] != task_generation(task)
        or not task_generation(task)
        or task.get("status") != "in_progress"
        or intent["reopened_by"] != task["reviewer"]
        or not re.fullmatch(r"review-requeue-[0-9a-f]{64}", str(intent["intent_id"]))
        or not isinstance(intent["reason"], str)
        or not intent["reason"].strip()
        or not _parse_iso_utc(str(intent["reopened_at"]))
        or task.get("execution_resources", []) != []
        or "hosted" in (task.get("completion_tracks") or {})
        or (recovery is not None and (
            not isinstance(recovery, Mapping) or recovery.get("status") != "materialized"
        ))
        or any(task.get(key) is not None for key in (
            "delivery_binding", "review_binding", "review_decision_intent",
            "operator_acceptance", "integration_receipt", "finalize_intent",
        ))
    ):
        return False
    # command_reopen writes a pending handoff back to the unavailable owner.
    # Only that exact transfer is part of the rejection, never another hold.
    transfer = {
        "task_id": task["id"], "from": task["reviewer"], "to": task["owner"],
        "message": intent["reason"], "created_at": intent["reopened_at"], "status": "pending",
    }
    others = [h for h in status.get("handoffs", []) or [] if h != transfer]
    return not task_has_explicit_recovery_hold({**status, "handoffs": others}, task)


def reconcile_unavailable_assignments(
    config: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Bounded recovery for assignments on durably unavailable lanes, plus
    optional load-balance recovery for saturated or transiently-blocked
    lanes.

    This owns the automatic availability/load-balance lane only when a task
    has no active typed worker-recovery receipt. Lost-lease recovery uniquely
    owns its receipt lane and generation fence. The durable branch does not
    infer unavailability from a stale or missing probe. The
    load-balance branch (gated by ``load_balance_settings``, off by default)
    is the only place occupancy vs. ``agents.<id>.max_parallel`` and a
    non-durable dispatch block both feed an assignment decision -- see
    ``assignment_saturated_recoverable`` and
    ``assignment_transiently_blocked_recoverable``.  Neither branch launches
    work; the normal planner consumes the committed assignment on a later
    pass.
    """

    settings = worker_reassignment_settings(config)
    if not settings.get("enabled", True):
        return False
    limit = max(0, int(settings.get("max_reassignments_per_cycle", 4) or 0))
    if limit == 0:
        return False
    load_balance = load_balance_settings(config)

    status = load_status(config)
    tasks = [task for task in status.get("tasks", []) if isinstance(task, dict)]
    active_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("active_worker_statuses"), []
    )
    _active_agents, active_pairs = active_worker_indexes(state, active_statuses)
    task_map = {str(task.get("id") or ""): task for task in tasks}
    inconsistent_event_ids, _ = _proven_inconsistent_recovery_queue_rows(
        config,
        state,
        task_map=task_map,
        status=status,
    )
    accounting_state = _runtime_state_without_queue_event_ids(
        state, inconsistent_event_ids
    )
    _pending_agents, pending_pairs, _pending_keys = outstanding_delivery_indexes(
        config,
        accounting_state,
        task_map=task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_task_ids = {task_id for task_id, _agent in active_pairs if task_id}
    pending_agents_by_task: dict[str, set[str]] = {}
    for pending_task_id, pending_agent in pending_pairs:
        if not pending_task_id:
            continue
        canonical_pending_agent = canonical_agent_name(config, pending_agent)
        pending_agents_by_task.setdefault(pending_task_id, set()).add(
            canonical_pending_agent or str(pending_agent).strip()
        )
    eligible_owner_statuses = {"todo", "in_progress", "review_approved", "blocked"}
    # A load-balance move never touches a task that has already started under
    # its incumbent (in_progress) or that is on an explicit recovery hold
    # (blocked) -- only work that has not begun moves for capacity reasons.
    load_balance_eligible_statuses = {"todo", "review_approved"}
    review_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("review_statuses"), ["review"]
    )
    agent_loads = agent_dispatch_loads(
        config,
        accounting_state,
        active_statuses,
        task_map=task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    load_balance_watch = state.setdefault("load_balance_watch", {})
    changed = False
    for stale_task_id in [tid for tid in load_balance_watch if tid not in task_map]:
        load_balance_watch.pop(stale_task_id, None)
        changed = True
    actions: list[dict[str, Any]] = []
    reserved_endpoints: set[str] = set()

    for task in tasks:
        if len(actions) >= limit:
            break
        task_id = str(task.get("id") or "").strip()
        task_status = str(task.get("status") or "").strip().lower()
        # A live worker still owns the task lease even if its latest health
        # observation has become terminal.  Poll/reap that worker before
        # changing the canonical assignment.
        if not task_id or task_id in active_task_ids:
            continue
        if task_has_active_worker_recovery(task):
            continue
        if task_status == "blocked" and task_has_explicit_recovery_hold(status, task, config=config):
            continue
        owner = canonical_agent_name(config, str(task.get("owner") or ""))
        reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))

        role = ""
        unavailable_actor = ""
        unavailable_reason: str | None = None
        is_load_balance = False
        load_balance_owner_candidates: list[str] = []
        if task_status in review_statuses and not reviewer_is_explicit_human_gate(reviewer):
            unavailable_reason = assignment_terminal_unavailability(
                config, state, reviewer
            )
            if unavailable_reason:
                role = "reviewer"
                unavailable_actor = reviewer
        elif task_status in eligible_owner_statuses:
            unavailable_reason = (
                "review_only" if owner.casefold() in review_only_agent_keys(config)
                else assignment_terminal_unavailability(config, state, owner)
            )
            if unavailable_reason:
                role = "owner"
                unavailable_actor = owner
            elif (
                load_balance["enabled"]
                and owner
                and task_status in load_balance_eligible_statuses
            ):
                fallback_candidates = reassignment_candidate_order(
                    config,
                    settings.get("owner_fallbacks", {}) or {},
                    roots=[owner],
                    exclude={owner, reviewer},
                )
                saturation_reason = assignment_saturated_recoverable(
                    config,
                    owner,
                    agent_loads=agent_loads,
                    fallback_candidates=fallback_candidates,
                ) or assignment_transiently_blocked_recoverable(
                    config,
                    task,
                    owner,
                    state=state,
                    agent_loads=agent_loads,
                    fallback_candidates=fallback_candidates,
                )
                if saturation_reason is None:
                    if task_id in load_balance_watch:
                        load_balance_watch.pop(task_id, None)
                        changed = True
                else:
                    watch_entry = load_balance_watch.get(task_id) or {}
                    first_seen_at = _parse_iso_utc(str(watch_entry.get("first_seen_at") or ""))
                    now_at = _parse_iso_utc(utc_now())
                    if first_seen_at is None:
                        load_balance_watch[task_id] = {
                            "first_seen_at": utc_now(),
                            "owner": owner,
                        }
                        changed = True
                    elif (
                        now_at is not None
                        and (now_at - first_seen_at).total_seconds()
                        >= load_balance["min_saturated_seconds"]
                    ):
                        role = "owner"
                        unavailable_actor = owner
                        unavailable_reason = saturation_reason
                        is_load_balance = True
                        fallback_candidates.sort(
                            key=lambda name: (
                                agent_dispatch_capacity(config, normalize_agent_id(name))
                                - len(agent_loads.get(name, []))
                            ),
                            reverse=True,
                        )
                        load_balance_owner_candidates = [
                            name for name in fallback_candidates
                            if agent_dispatch_capacity(config, normalize_agent_id(name))
                            > len(agent_loads.get(name, agent_loads.get(canonical_agent_name(config, name), [])))
                        ]
        if not role or not unavailable_reason:
            continue

        # A delivery intent normally makes a task busy.  The exception is an
        # unleased intent targeting the exact actor that is now durably
        # unavailable: keeping that intent busy would prevent the sole
        # reassignment path from ever changing the assignment, while queue
        # admission would keep the same intent pending forever.  Once the
        # assignment is committed below, normal queue reconciliation retires
        # the old generation-bound intent as stale.  A pending intent for any
        # other actor still blocks recovery to avoid duplicate delivery.
        unavailable_actor_key = unavailable_actor.casefold()
        if any(
            pending_actor.casefold() != unavailable_actor_key
            for pending_actor in pending_agents_by_task.get(task_id, set())
            if pending_actor
        ):
            continue

        if role == "reviewer":
            candidates = reassignment_candidate_order(
                config,
                settings.get("reviewer_fallbacks", {}) or {},
                roots=[reviewer],
                exclude={owner, reviewer},
            )
            # After a change of owner, a recovered quota must not make a
            # previous author the reviewer of their own commits.
            binding = task.get("delivery_binding")
            if (
                task_generation(task) > 1 and isinstance(binding, Mapping)
                and binding.get("kind") == "pull_request"
                and any(agent_can_take_task(config, name, task, state=state) for name in candidates)
            ):
                authors = _task_source_authors(config, task, binding)
                if not authors:
                    continue
                candidates = [
                    name for name in candidates if name not in authors
                    and (len(authors) == 1 or agent_family(name) not in (None, agent_family(owner)))
                ]
            pair = plan_task_assignment_pair(
                config,
                task,
                state=state,
                fixed_owner=owner,
                preferred_reviewers=candidates,
                allowed_reviewers=candidates,
                excluded_reviewers={reviewer},
                require_owner_ready=False,
            )
        else:
            if task.get(REVIEW_REQUEUE_INTENT_KEY) is not None and not task_review_requeue_record(task):
                # Never erase a stale reopen by treating it as ordinary work.
                continue
            candidates = (
                load_balance_owner_candidates
                if is_load_balance
                else reassignment_candidate_order(
                    config,
                    settings.get("owner_fallbacks", {}) or {},
                    roots=[owner],
                    exclude={owner, reviewer},
                )
            )
            pair = plan_task_assignment_pair(
                config,
                task,
                state=state,
                owner_candidates=candidates,
                preferred_reviewers=[reviewer],
            )
        # A rejected PR has no review authority left. Only after ordinary
        # pairs fail may its rejecting reviewer take the implementation.
        replacement = None
        if (
            pair is None and role == "owner"
            and unavailable_reason.startswith(("terminal_quota:", "terminal_auth:"))
            and task_id not in pending_agents_by_task
            and not reviewer_is_explicit_human_gate(reviewer)
            and _pending_source_rejection(status, task)
            and reviewer in reassignment_candidate_order(
                config, settings.get("owner_fallbacks", {}) or {}, roots=[owner], exclude={owner},
            )
            and agent_can_take_task(config, reviewer, task, state=state)
        ):
            authors = _task_source_authors(config, task, task["github_review_bridge"])
            if not authors:
                continue
            pair = _source_owner_pair(config, state, task, reviewer, excluded_reviewers=authors)
            if not pair:
                continue
            # Model the same generation change as the reassignment CAS. Count
            # earlier moves before the next dispatch pass reserves real slots.
            candidate = dict(task, owner=pair[0], reviewer=pair[1], generation=task_generation(task) + 1)
            candidate.pop(REVIEW_REQUEUE_INTENT_KEY)
            accounts = queued_account_counts(
                config,
                accounting_state,
                queue_events(accounting_state),
                task_map,
                status=status,
                exclude_event_ids=inconsistent_event_ids,
            )
            for action in actions:
                target = action[action["role"]]
                account = action["account"] or agent_account_id(config, normalize_agent_id(target))
                accounts[account] = accounts.get(account, 0) + 1
            replacement = evaluate_task_delivery_admission(
                config, accounting_state, candidate, reviewer, task_resolver_for_config(config, task_map),
                active_task_ids=active_task_ids,
                pending_task_ids=set(pending_agents_by_task) | {a["task_id"] for a in actions},
                agent_loads=agent_loads,
                active_account_loads=active_account_counts(config, accounting_state, active_statuses),
                pending_account_loads=accounts,
                provisional_reserved_endpoint_ids=reserved_endpoints,
            )
            if not replacement.eligible:
                continue
        if pair is None:
            continue
        new_owner, new_reviewer = pair
        if is_load_balance:
            current_loads = agent_dispatch_loads(
                config,
                accounting_state,
                active_statuses,
                task_map=task_map,
                status=status,
                exclude_event_ids=inconsistent_event_ids,
            )
            owner_capacity = agent_dispatch_capacity(config, normalize_agent_id(new_owner))
            assigned_in_cycle = sum(1 for a in actions if a.get("owner") == new_owner)
            candidate_key = canonical_agent_name(config, new_owner) or new_owner
            current_owner_load = (
                len(current_loads.get(new_owner, current_loads.get(candidate_key, [])))
                + assigned_in_cycle
            )
            if (
                owner_capacity <= 0
                or current_owner_load >= owner_capacity
                or not agent_can_take_task(config, new_owner, task, state=state)
            ):
                continue
            if unavailable_reason == LOAD_BALANCE_TRANSIENT_REASON:
                condition = "was blocked from auto-dispatch (unhealthy/stale probe/retry-after)"
            else:
                condition = "was full"
            message = (
                f"Load-balanced owner from {unavailable_actor} to {new_owner}: "
                f"lane {condition} for >= {load_balance['min_saturated_seconds']}s while "
                f"{new_owner} had spare capacity; planner will redispatch normally."
            )
        else:
            recovery_reason = (
                f"Recovery reassigned {role} from {unavailable_actor} after "
                f"durable {unavailable_reason}; planner will redispatch normally."
            )
            prior_next = str(task.get("next") or "").strip()
            # The no-receipt reassignment path below overwrites task["next"]
            # with this message. A qualified source's handoff/acceptance
            # instructions must survive an ordinary unavailable-owner fallback
            # rather than being replaced outright; append the short recovery
            # reason instead. Do not nest onto an already-generic recovery
            # note, or repeated fallbacks would grow the field unboundedly.
            if prior_next and not prior_next.startswith(("Recovery reassigned ", "Load-balanced owner from ")):
                message = f"{prior_next} Recovery: {recovery_reason}"
            else:
                message = recovery_reason
        if not persist_task_reassignment(
            config,
            task_id=task_id,
            new_owner=new_owner,
            new_reviewer=new_reviewer,
            message=message,
            lifecycle_action=(
                rewrite_task_machine.TaskAction.REOPEN
                if task_status == "blocked"
                else None
            ),
            handoff_from=unavailable_actor,
            handoff_to=new_reviewer if role == "reviewer" else None,
            expected_owner=owner,
            expected_reviewer=reviewer,
            expected_status=str(task.get("status") or ""),
            expected_generation=task_generation(task),
            expected_rejection=task if replacement else None,
        ):
            continue
        load_balance_watch.pop(task_id, None)
        if replacement and replacement.endpoint_id:
            reserved_endpoints.add(replacement.endpoint_id)
        task["owner"] = new_owner
        task["reviewer"] = new_reviewer
        agent_loads.setdefault(new_owner, []).append(1)
        actions.append(
            {
                "task_id": task_id,
                "role": role,
                "from": unavailable_actor,
                "owner": new_owner,
                "reviewer": new_reviewer,
                "reason": unavailable_reason,
                "account": replacement.account_id if replacement else None,
                "trigger": "load_balance" if is_load_balance else "durable_unavailable",
            }
        )
        changed = True

    return changed


def reconcile_failure_loops(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Bounded auto-governance for a task that keeps failing under its owner.

    Off by default (``worker_reassignment.failure_loop.enabled``).  Two-tier
    response, both reusing existing governed write paths so this adds no new
    mutation authority: the first ``max_auto_reassignments`` times a task
    hits the failure threshold within the window, it is hand-checked to the
    next configured ``owner_fallbacks`` candidate via the same
    ``plan_task_assignment_pair``/``persist_task_reassignment`` pipeline the
    load-balance mechanism uses -- on the theory the failure may be
    agent-specific.  If it keeps failing at that rate under a fresh owner
    too, further reassignment is unlikely to be the fix: the task is put on
    an explicit Human/Ops hold (``record_failure_loop_blocker``) instead of
    being bounced between agents forever, so it stops consuming capacity for
    nothing and surfaces for investigation rather than spinning silently.

    Never touches a task with a live active worker (that generation may yet
    succeed) or one already on any explicit hold.
    """

    settings = failure_loop_settings(config)
    if not settings["enabled"]:
        return False
    reassignment_settings = worker_reassignment_settings(config)
    if not reassignment_settings.get("enabled", True):
        return False

    status = load_status(config)
    tasks = [task for task in status.get("tasks", []) if isinstance(task, dict)]
    task_map = {str(task.get("id") or ""): task for task in tasks}
    active_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("active_worker_statuses"), []
    )
    _active_agents, active_pairs = active_worker_indexes(state, active_statuses)
    active_task_ids = {task_id for task_id, _agent in active_pairs if task_id}
    eligible_statuses = {"todo", "in_progress"}

    watch = state.setdefault("failure_loop_watch", {})
    for stale_task_id in [tid for tid in watch if tid not in task_map]:
        watch.pop(stale_task_id, None)

    failure_counts = recent_task_failure_counts(
        config, window_seconds=settings["window_seconds"]
    )
    changed = False
    for task_id, count in failure_counts.items():
        if count < settings["max_failures_in_window"]:
            continue
        task = task_map.get(task_id)
        if not task:
            continue
        task_status = str(task.get("status") or "").strip().lower()
        if task_status not in eligible_statuses:
            continue
        if task_has_active_worker_recovery(task):
            continue
        if task_id in active_task_ids:
            continue
        if str(task.get("waiting_for") or "").strip():
            continue

        entry = watch.setdefault(task_id, {"auto_reassignments": 0})
        owner = canonical_agent_name(config, str(task.get("owner") or ""))
        reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))
        attempts_used = int(entry.get("auto_reassignments", 0))

        if attempts_used < settings["max_auto_reassignments"]:
            candidates = reassignment_candidate_order(
                config,
                reassignment_settings.get("owner_fallbacks", {}) or {},
                roots=[owner] if owner else [],
                exclude={owner, reviewer},
            )
            pair = plan_task_assignment_pair(
                config,
                task,
                state=state,
                owner_candidates=candidates,
                preferred_reviewers=[reviewer],
            )
            if pair is None:
                continue
            new_owner, new_reviewer = pair
            message = (
                f"Repeated failures ({count} in {settings['window_seconds']}s) under "
                f"{owner}; auto-reassigning to {new_owner} "
                f"(attempt {attempts_used + 1}/{settings['max_auto_reassignments']})."
            )
            if not persist_task_reassignment(
                config,
                task_id=task_id,
                new_owner=new_owner,
                new_reviewer=new_reviewer,
                message=message,
                handoff_from=owner,
                expected_owner=owner,
                expected_reviewer=reviewer,
                expected_status=str(task.get("status") or ""),
                expected_generation=task_generation(task),
            ):
                continue
            task["owner"] = new_owner
            task["reviewer"] = new_reviewer
            entry["auto_reassignments"] = attempts_used + 1
            changed = True
        else:
            message = (
                f"Repeated failures ({count} in {settings['window_seconds']}s) persisted "
                f"under {owner} even after {attempts_used} auto-reassignment(s); "
                f"holding for Human/Ops investigation."
            )
            if (
                record_failure_loop_blocker(
                    config,
                    task_id=task_id,
                    message=message,
                    expected_owner=owner,
                    expected_reviewer=reviewer,
                    expected_status=str(task.get("status") or ""),
                    expected_generation=task_generation(task),
                )
                is not None
            ):
                watch.pop(task_id, None)
                changed = True

    return changed






def retry_delay_seconds(config: dict[str, Any], worker: dict[str, Any]) -> float:
    retry = worker_retry_settings(config, worker.get("provider"))
    retry_count = int(worker.get("retry_count", 0))
    schedule = list(retry.get("backoff_schedule_seconds", []) or [5, 15, 30, 60, 120])
    index = min(retry_count, len(schedule) - 1)
    base_delay = float(schedule[index])
    jitter = float(retry.get("jitter_seconds", 0) or 0)
    return base_delay + (random.uniform(0, jitter) if jitter > 0 else 0)


def schedule_queue_event_retry(config: dict[str, Any], record: dict[str, Any], *, provider: str | None, reason: str) -> None:
    delay = retry_delay_seconds(
        config,
        {
            "provider": provider,
            "retry_count": int(record.get("retry_count", 0)),
        },
    )
    retry_at = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + delay, tz=timezone.utc)
    record["status"] = "retry_backoff"
    record["retry_count"] = int(record.get("retry_count", 0)) + 1
    record["next_retry_at"] = retry_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    record["error"] = reason
    record["processed_at"] = utc_now()


def request_for_worker(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
) -> DeliveryRequest | None:
    snapshot = worker.get("request_snapshot")
    if isinstance(snapshot, dict) and snapshot.get("message"):
        return request_from_snapshot(snapshot)
    queue_event_id = worker.get("queue_event_id")
    if not queue_event_id:
        return None
    event = queue_event_by_id(state, str(queue_event_id))
    return build_request(config, event) if event is not None else None


def schedule_worker_retry(config: dict[str, Any], worker: dict[str, Any], reason: str) -> None:
    delay = retry_delay_seconds(config, worker)
    retry_at = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() + delay, tz=timezone.utc)
    worker["status"] = "retry_backoff"
    worker["retry_count"] = int(worker.get("retry_count", 0)) + 1
    worker["next_retry_at"] = retry_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    worker["last_error"] = reason
    worker["last_event_at"] = utc_now()


def schedule_retry_from_worker_failure(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    reason: str,
) -> tuple[bool, bool]:
    retry = worker_retry_settings(config, worker.get("provider"))
    failure = classify_worker_failure(config, worker, reason)
    max_attempts = int(retry.get("max_attempts", 5))
    retry_count = int(worker.get("retry_count", 0))
    request = request_for_worker(config, state, worker)
    if request is None:
        return False, False
    if retry_count < max_attempts:
        schedule_worker_retry(config, worker, reason)
        write_activity_log(
            config,
            {
                "type": "worker_retry_scheduled",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": f"Transient worker failure detected ({failure.get('label')}); retry {worker.get('retry_count')} scheduled at {worker.get('next_retry_at')}: {reason}",
                "worker_run_id": worker["run_id"],
                "next_retry_at": worker.get("next_retry_at"),
            },
        )
        console_log(
            f"retry scheduled: provider={worker.get('provider')} task={worker.get('task_id')} kind={failure.get('label')} next={worker.get('next_retry_at')}",
            quiet=SUPERVISOR_LOG_QUIET,
        )
        return True, True

    return False, False


def retry_due_workers(
    config: dict[str, Any],
    state: dict[str, Any],
    now: datetime,
) -> bool:
    changed = False
    for worker in list(state.get("workers", {}).values()):
        if worker.get("status") != "retry_backoff":
            continue
        next_retry_at = _parse_iso_utc(worker.get("next_retry_at"))
        if next_retry_at is None or next_retry_at > now:
            continue
        queue_event_id = str(worker.get("queue_event_id") or "")
        if not queue_event_id:
            worker["status"] = "failed"
            worker["last_event_at"] = utc_now()
            write_activity_log(
                config,
                {
                    "type": "worker_failed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": "Retry was due, but the original durable queue intent is missing.",
                    "worker_run_id": worker["run_id"],
                },
            )
            changed = True
            continue
        record = queue_status(state, queue_event_id)
        record["status"] = "queued"
        record.pop("lease_owner", None)
        record.pop("lease_expires_at", None)
        record.pop("run_id", None)
        record.pop("approval_parent_run_id", None)
        record["retry_parent_run_id"] = worker.get("run_id")
        worker["status"] = "retry_queued"
        worker["last_event_at"] = utc_now()
        if str(worker.get("recovery_receipt_id") or "").strip():
            record_recovery_retry_lineage_requeue(state, record, worker)
        else:
            record_dispatch_retry_lineage_requeue(state, record, worker)
        write_activity_log(
            config,
            {
                "type": "worker_retry_queued",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": "Retry returned to the durable delivery queue for normal launch revalidation.",
                "worker_run_id": worker.get("run_id"),
                "queue_event_id": queue_event_id,
            },
        )
        changed = True
    return changed


def poll_worker_observation_stage(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    now: datetime,
    active_worker_statuses: set[str],
    poll_counts: dict[str, int],
) -> dict[str, Any]:
    """Observe one worker and apply lease/expiry effects as one Phase-4 stage.

    This is the first physical extraction from the historical ``poll_workers``
    god-function. The stage owns runtime markers, provider-log ingestion,
    per-worker commit/process progress, lease renewal, and expired-lease
    termination. The driver receives only the facts needed by later assignment,
    approval, stall, and completion stages.
    """
    changed = False
    marker_changed = update_worker_runtime_markers(worker)
    if marker_changed:
        poll_counts["marker_updates"] += 1
        changed = True
    meaningful_progress_advanced = update_from_log(config, worker, now=now)
    commit_progress_advanced = False
    alive = pid_is_alive(worker.get("pid"))
    if meaningful_progress_advanced and alive and record_delivery_health_worker_progress(config, state, worker):
        changed = True
    if (
        alive
        and worker.get("status") in active_worker_statuses
        and config.get("supervisor", {}).get("observe_worker_commit_progress", True)
    ):
        commit_state_changed, commit_progress_advanced = update_worker_commit_progress(
            worker,
            now,
        )
        if commit_state_changed:
            changed = True
        if commit_progress_advanced:
            poll_counts["commit_progress_updates"] += 1

    process_activity_advanced = False
    if alive and config.get("supervisor", {}).get("adaptive_stall_detection", True):
        previous_process_activity = worker.get("process_activity_snapshot")
        current_process_activity = worker_process_activity_snapshot(worker.get("pid"))
        process_activity_advanced = worker_process_activity_advanced(
            previous_process_activity if isinstance(previous_process_activity, dict) else None,
            current_process_activity,
        )
        if current_process_activity != previous_process_activity:
            worker["process_activity_snapshot"] = current_process_activity
            changed = True
        heartbeat_fresh = bool(worker.get("last_heartbeat_at")) and not worker_heartbeat_is_stale(
            config,
            worker,
            now,
        )
        # An active subprocess is allowed to keep a lease only through its
        # provider-configured hard deadline.  The bounded timestamp below is
        # deliberately separate from semantic provider/commit progress.
        if process_activity_advanced and not heartbeat_fresh:
            process_activity_advanced = False
        elif process_activity_advanced:
            worker["last_active_process_at"] = (
                now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            )
            changed = True

    if (
        alive
        and worker.get("status") in active_worker_statuses
        and worker.get("last_heartbeat_at")
        and worker_lease_can_renew(config, worker, now)
    ):
        refresh_worker_lease(config, worker, now)
        poll_counts["lease_refreshes"] += 1
        if worker.get("queue_event_id"):
            record = queue_status(state, worker["queue_event_id"])
            record["lease_owner"] = worker.get("run_id")
            record["lease_expires_at"] = queue_lease_expiry(config, now)

    stop = False
    if alive and worker.get("status") in active_worker_statuses and worker_lease_is_expired(config, worker, now):
        if not terminate_worker_pid(worker.get("pid")):
            # Deferred termination is confirmed after runtime admission. Keep
            # the worker nonterminal until a later cycle observes it gone.
            # Preserve the observation contract even on this early return.
            # The poll driver reads ``alive`` before honoring ``stop``; omitting
            # it turns a normal deferred-termination observation into a
            # supervisor-wide KeyError and skips worker reconciliation.
            return {"changed": changed, "alive": alive, "stop": True}
        # The poll driver owns the typed lost-lease receipt, generation fence,
        # and capacity-aware reassignment/hold after the process is reaped.
        # Finalising the queue here previously stranded an ``in_progress``
        # task with no runnable worker.
        return {
            "changed": changed,
            "alive": alive,
            "meaningful_progress_advanced": meaningful_progress_advanced,
            "commit_progress_advanced": commit_progress_advanced,
            "process_activity_advanced": process_activity_advanced,
            "lease_expired": True,
            "stop": True,
        }

    return {
        "changed": changed,
        "alive": alive,
        "meaningful_progress_advanced": meaningful_progress_advanced,
        "commit_progress_advanced": commit_progress_advanced,
        "process_activity_advanced": process_activity_advanced,
        "stop": stop,
    }


def poll_worker_approval_stage(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    pending: list[dict[str, Any]],
    resolved: list[dict[str, Any]],
    alive: bool,
) -> dict[str, bool]:
    """Apply one worker's approval lifecycle and signal driver short-circuiting."""
    changed = False
    if pending:
        approval = pending[0]
        next_status = "waiting_approval" if pid_is_alive(worker.get("pid")) else "suspended_approval"
        if worker.get("status") != next_status:
            worker["status"] = next_status
            worker["deferred_action"] = approval.get("approval_id")
            worker["last_event_at"] = approval.get("created_at") or worker.get("last_event_at") or utc_now()
            write_activity_log(
                config,
                {
                    "type": "worker_waiting_approval",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": (
                        f"Worker suspended for approval {approval.get('approval_id')}"
                        if next_status == "suspended_approval"
                        else f"Worker waiting on approval {approval.get('approval_id')}"
                    ),
                    "worker_run_id": worker["run_id"],
                    "approval_id": approval.get("approval_id"),
                },
            )
            if worker.get("queue_event_id"):
                q_rec = queue_status(state, worker["queue_event_id"])
                q_rec["status"] = "waiting_approval"
                if worker.get("run_id"):
                    q_rec["run_id"] = worker.get("run_id")
                    q_rec["lease_owner"] = worker.get("run_id")
            changed = True
        return {"changed": changed, "stop": True}

    if worker.get("status") in {"waiting_approval", "suspended_approval"} and resolved:
        latest = resolved[-1]
        if latest.get("approval_id") != worker.get("last_approval_id"):
            worker["last_approval_id"] = latest.get("approval_id")
            if latest.get("decision") == "allow" and not alive:
                queue_event_id = str(worker.get("queue_event_id") or "").strip()
                queue_events = state.setdefault("queue", {}).setdefault("events", {})
                queue_record = queue_events.get(queue_event_id)
                if not queue_event_id or not isinstance(queue_record, dict):
                    worker["status"] = "failed"
                    worker["last_error"] = (
                        "Approved suspended worker cannot be relaunched because its durable queue intent is missing."
                    )
                    worker["last_event_at"] = utc_now()
                    return {"changed": True, "stop": True}
                queue_record["status"] = "queued"
                queue_record.pop("lease_owner", None)
                queue_record.pop("lease_expires_at", None)
                queue_record.pop("run_id", None)
                queue_record.pop("retry_parent_run_id", None)
                queue_record["approval_parent_run_id"] = worker.get("run_id")
                queue_record["approval_id"] = latest.get("approval_id")
                worker["status"] = "retry_queued"
                worker["deferred_action"] = None
                worker["deferred_tool_use"] = None
                worker["last_event_at"] = utc_now()
                if str(worker.get("recovery_receipt_id") or "").strip():
                    record_recovery_retry_lineage_requeue(state, queue_record, worker)
                else:
                    record_dispatch_retry_lineage_requeue(state, queue_record, worker)
                write_activity_log(
                    config,
                    {
                        "type": "worker_approval_requeued",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": (
                            f"Returned approval {latest.get('approval_id')} to the durable queue "
                            "for normal launch revalidation."
                        ),
                        "worker_run_id": worker["run_id"],
                        "approval_id": latest.get("approval_id"),
                        "queue_event_id": queue_event_id,
                    },
                )
                return {"changed": True, "stop": True}
            if latest.get("decision") == "deny":
                worker["status"] = "failed"
                worker["last_event_at"] = utc_now()
                write_activity_log(
                    config,
                    {
                        "type": "worker_failed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": latest.get("note") or "Worker approval denied.",
                        "worker_run_id": worker["run_id"],
                        "approval_id": latest.get("approval_id"),
                    },
                )
                finalize_queue_event_record(
                    config,
                    state,
                    worker,
                    "failed",
                    latest.get("note") or "Worker approval denied.",
                )
                return {"changed": True, "stop": True}
        # Preserve the incumbent dirty-state contract while a resolved worker
        # is normalized below, even when this approval was seen on a prior tick.
        changed = True

    current_status = worker.get("status")
    if current_status in {"waiting_approval", "suspended_approval"}:
        worker["deferred_action"] = None
        worker["deferred_tool_use"] = None
        if not resolved:
            worker["last_approval_id"] = None
        if alive:
            worker["status"] = "running"
            worker["last_event_at"] = utc_now()
        else:
            worker["status"] = "failed"
            worker["last_event_at"] = utc_now()
            worker["last_error"] = (
                "Approval state disappeared before the worker could resume."
                if current_status == "waiting_approval"
                else "Approval state disappeared before the suspended worker could resume."
            )
            write_activity_log(
                config,
                {
                    "type": "worker_failed",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": worker["last_error"],
                    "worker_run_id": worker["run_id"],
                },
            )
            finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
        changed = True

    return {"changed": changed, "stop": False}


def poll_worker_stall_stage(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    alive: bool,
    progress_advanced: bool,
    now: datetime,
    stall_after: float,
) -> dict[str, bool]:
    """Fence a stale worker for the existing next-cycle lease recovery path."""
    if worker.get("status") == "retry_queued":
        return {"changed": False, "stop": True}
    if not alive:
        return {"changed": False, "stop": False}

    changed = False
    if worker.get("status") == "stalled" and progress_advanced:
        worker["status"] = "running"
        worker["last_event_at"] = worker.get("last_event_at") or utc_now()
        write_activity_log(
            config,
            {
                "type": "worker_recovered",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": "Worker produced meaningful provider or commit progress after being marked stalled; status restored to running.",
                "worker_run_id": worker["run_id"],
            },
        )
        console_log(
            f"worker recovered: task={worker.get('task_id')} provider={worker.get('provider')} run={worker.get('run_id')}",
            quiet=SUPERVISOR_LOG_QUIET,
        )
        return {"changed": True, "stop": True}

    last_work_progress_dt = _parse_iso_utc(str(worker.get("last_work_progress_at") or ""))
    baseline = last_work_progress_dt or _parse_iso_utc(str(worker.get("lease_acquired_at") or ""))
    if baseline is not None:
        stalled_for_seconds = (now - baseline).total_seconds()
        # A quiet, bounded foreground validation command is allowed to retain
        # its active-process grace.  A provider that continues to emit tool or
        # text steps without source/commit progress is not such a command.
        if (
            stalled_for_seconds >= stall_after
            and worker.get("status") != "stalled"
            and not worker_lease_progress_is_fresh(config, worker, now)
        ):
            worker["status"] = "stalled"
            # Do not terminate here: the observation stage owns the one
            # typed lost-lease recovery path.  Fencing the lease makes the
            # next cycle take that path instead of leaving a stale worker to
            # occupy its initial multi-hour lease.
            worker["lease_expires_at"] = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            write_activity_log(
                config,
                {
                    "type": "worker_stalled",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": (
                        f"Worker appears stalled after {int(stall_after)} seconds without "
                        "durable work progress; its lease was fenced for typed recovery."
                    ),
                    "worker_run_id": worker["run_id"],
                },
            )
            changed = True
    # Preserve the existing stage short-circuit for live workers. The
    # observation stage is the only code allowed to terminate a worker and
    # materialize its typed recovery receipt.
    return {"changed": changed, "stop": True}


def poll_worker_failure_stage(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
) -> dict[str, bool]:
    """Classify and apply one exited worker's provider failure response."""
    # A retry parent retains its original PID/log for evidence after the child
    # launches.  Never classify that stale log again: doing so can cool the
    # newly selected rotation slot and reassign the task while the retry child
    # is actively working.  The other statuses below are likewise inactive or
    # intentionally waiting outside the failure path.
    if worker.get("status") in {
        "completed",
        "failed",
        "waiting_approval",
        "suspended_approval",
        "reassigned",
        "retried",
        "retry_backoff",
        "retry_queued",
        "superseded",
    }:
        return {"changed": False, "stop": True}
    # Structured provider result errors remain authoritative even when the
    # wrapper exits with code 0; AGY reports some terminal failures that way.
    failure_reason = detect_worker_failure(worker)
    if not failure_reason:
        return {"changed": False, "stop": False}

    failure = classify_worker_failure(config, worker, failure_reason)
    failure_summary = summarize_failure_reason(
        failure_reason,
        str(worker.get("provider") or worker.get("agent_id") or ""),
    )
    summarized_reason = failure_summary.get("summary") or failure_reason
    failure_kind = str(failure.get("kind") or "")
    raw_ref = write_failure_evidence(
        config,
        worker=worker,
        reason=failure_reason,
        failure_kind=failure_kind,
    )
    console_log(
        f"worker failure: provider={worker.get('provider')} task={worker.get('task_id')} kind={failure.get('label')} transient={'yes' if failure.get('transient') else 'no'} reason={failure_reason}",
        quiet=SUPERVISOR_LOG_QUIET,
    )
    rotation_provider = str(worker.get("provider") or worker.get("agent_id") or "")
    rotation_retry = worker_retry_settings(config, rotation_provider)
    rotation_budget_left = int(worker.get("retry_count", 0)) < int(rotation_retry.get("max_attempts", 5))
    rotation_outcome = (
        maybe_rotate_provider_model(config, state, rotation_provider, failure_kind, failure_reason)
        if rotation_budget_left
        else "exhausted"
    )
    if rotation_outcome == "rotated":
        schedule_worker_retry(config, worker, summarized_reason)
        write_activity_log(
            config,
            {
                "type": "worker_retry_scheduled",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": (
                    f"Model rotation triggered for {rotation_provider} "
                    f"({failure.get('label')}); re-dispatching on the alternate model "
                    f"at {worker.get('next_retry_at')}: {summarized_reason}"
                ),
                "worker_run_id": worker["run_id"],
                "next_retry_at": worker.get("next_retry_at"),
                "raw_ref": raw_ref,
            },
        )
        return {"changed": True, "stop": True}

    record_delivery_health_failure(
        config,
        state,
        agent_id=str(worker.get("agent_id") or ""),
        failure_kind=failure_kind,
        detail=summarized_reason,
        retry_at=failure_reset_retry_at(failure_kind, failure_reason),
    )
    if (
        is_terminal_quota_failure_kind(failure_kind)
    ):
        worker["status"] = "failed"
        worker["last_error"] = summarized_reason
        worker["last_error_raw_ref"] = raw_ref
        worker["last_event_at"] = utc_now()
        write_activity_log(
            config,
            {
                "type": "worker_failed",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": summarized_reason,
                "worker_run_id": worker["run_id"],
                "pr_url": worker.get("pr_url"),
                "session_url": worker.get("session_url"),
                "raw_ref": raw_ref,
            },
        )
        # Preserve the incumbent raw failure reason on this terminal quota path.
        finalize_queue_event_record(config, state, worker, "failed", failure_reason)
        return {"changed": True, "stop": True}

    retry_exhausted = False
    if (
        failure_kind in {"transient", "capacity", "capacity_retryable"}
    ):
        handled, retry_changed = schedule_retry_from_worker_failure(
            config,
            state,
            worker,
            failure_reason,
        )
        if handled:
            return {"changed": bool(retry_changed), "stop": True}
        retry = worker_retry_settings(config, worker.get("provider"))
        retry_exhausted = worker_retry_attempt_index(worker) >= int(
            retry.get("max_attempts", 5)
        )

    worker["status"] = "failed"
    worker["last_error"] = summarized_reason
    worker["last_error_raw_ref"] = raw_ref
    worker["last_event_at"] = utc_now()
    write_activity_log(
        config,
        {
            "type": "worker_failed",
            "provider": worker.get("provider"),
            "task_id": worker.get("task_id"),
            "message": summarized_reason,
            "worker_run_id": worker["run_id"],
            "pr_url": worker.get("pr_url"),
            "session_url": worker.get("session_url"),
            "raw_ref": raw_ref,
        },
    )
    finalize_queue_event_record(config, state, worker, "failed", summarized_reason)
    if retry_exhausted:
        record_retry_exhausted_worker_terminal_outcome(
            config,
            worker,
            reason=summarized_reason,
        )
    return {"changed": True, "stop": True}


def poll_worker_completion_stage(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    task_map: dict[str, dict[str, Any]],
    redispatch_statuses: set[str],
    governance_activity_events: list[dict[str, Any]] | None = None,
) -> dict[str, bool]:
    """Classify a cleanly exited worker and apply its terminal transition."""
    if worker.get("status") in {
        "completed",
        "failed",
        "waiting_approval",
        "suspended_approval",
        "retry_queued",
    }:
        return {"changed": False, "stop": True}

    task = task_map.get(worker.get("task_id"))
    task_status = str((task or {}).get("status") or "").lower()
    canonical_terminal_status = canonical_worker_terminal_status(
        config,
        worker,
        task,
        activity_events=governance_activity_events,
    )
    if canonical_terminal_status is not None:
        if _revalidate_and_commit_worker_terminal_status(
            config,
            state,
            worker,
            task_map=task_map,
            expected_status=canonical_terminal_status,
            governance_activity_events=governance_activity_events,
            message="Background worker process exited.",
        ):
            return {"changed": True, "stop": True}
        return {"changed": False, "stop": True}

    if task_status in redispatch_statuses:
        if worker_prepared_review_head(worker):
            # A clean owner exit that already pushed the review head is a missing
            # handoff, not a provider failure. Reassigning or redispatching the
            # same owner reproduces the same clean exit every tick; surface the
            # concrete blocker instead and take the task out of owner dispatch.
            # Never substitute the task's current generation here: only an
            # exact, validly-typed generation observed on this worker's own
            # dispatch record may fence the write. record_missing_handoff_blocker
            # refuses (no write) when this is None.
            worker_task_gen = observed_worker_task_generation(worker)
            blocker = record_missing_handoff_blocker(
                config,
                worker,
                expected_owner=str(task.get("owner") or "") if task else None,
                expected_reviewer=str(task.get("reviewer") or "") if task else None,
                expected_status=str(task.get("status") or "") if task else None,
                expected_generation=worker_task_gen,
            )
            if blocker is not None:
                worker["status"] = "failed"
                worker["last_event_at"] = utc_now()
                worker["last_error"] = MISSING_HANDOFF_EXIT_REASON
                write_activity_log(
                    config,
                    {
                        "type": "worker_failed",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "message": MISSING_HANDOFF_EXIT_REASON,
                        "worker_run_id": worker["run_id"],
                        "pr_url": worker.get("pr_url"),
                        "session_url": worker.get("session_url"),
                    },
                )
                finalize_queue_event_record(
                    config, state, worker, "failed", MISSING_HANDOFF_EXIT_REASON
                )
                return {"changed": True, "stop": True}
            return {"changed": False, "stop": True}
        generic_failure_summary = summarize_failure_reason(
            GENERIC_WORKER_EXIT_REASON,
            str(worker.get("provider") or worker.get("agent_id") or ""),
        )
        raw_ref = write_failure_evidence(
            config,
            worker=worker,
            reason=GENERIC_WORKER_EXIT_REASON,
            failure_kind="generic_exit",
        )
        worker["status"] = "failed"
        worker["last_event_at"] = utc_now()
        worker["last_error"] = GENERIC_WORKER_EXIT_REASON
        write_activity_log(
            config,
            {
                "type": "worker_failed",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": worker["last_error"],
                "worker_run_id": worker["run_id"],
                "pr_url": worker.get("pr_url"),
                "session_url": worker.get("session_url"),
            },
        )
        finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
        return {"changed": True, "stop": True}

    worker["status"] = "failed"
    worker["last_event_at"] = utc_now()
    worker["last_error"] = GENERIC_WORKER_EXIT_REASON
    write_activity_log(
        config,
        {
            "type": "worker_failed",
            "provider": worker.get("provider"),
            "task_id": worker.get("task_id"),
            "message": worker["last_error"],
            "worker_run_id": worker["run_id"],
            "pr_url": worker.get("pr_url"),
            "session_url": worker.get("session_url"),
        },
    )
    finalize_queue_event_record(config, state, worker, "failed", worker["last_error"])
    return {"changed": True, "stop": True}


def poll_worker_orphan_stage(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    run_id: str,
    valid_queue_event_ids: set[str],
    task_map: dict[str, dict[str, Any]],
) -> dict[str, bool]:
    """Reap a dead worker whose queue record disappeared before observation."""
    queue_event_id = worker.get("queue_event_id")
    orphan_statuses = {"running", "waiting_approval", "retry_backoff", "stalled"}
    if (
        not queue_event_id
        or queue_event_id in valid_queue_event_ids
        or worker.get("status") not in orphan_statuses
        or pid_is_alive(worker.get("pid"))
    ):
        return {"changed": False, "stop": False}

    task_status = str(task_map.get(worker.get("task_id"), {}).get("status") or "").lower()
    state.setdefault("workers", {}).pop(run_id, None)
    write_activity_log(
        config,
        {
            "type": "worker_reaped",
            "provider": worker.get("provider"),
            "task_id": worker.get("task_id"),
            "message": (
                "Dropped orphaned worker after its queue event disappeared; open tasks will be redispatched."
                if task_status in {"todo", "in_progress", "review", "blocked"}
                else "Dropped orphaned worker after its queue event disappeared."
            ),
            "worker_run_id": worker.get("run_id"),
        },
    )
    return {"changed": True, "stop": True}


def _revalidate_and_commit_worker_terminal_status(
    config: Mapping[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    task_map: Mapping[str, Any] | None = None,
    expected_status: str | None = None,
    last_event_at: str | None = None,
    activity_events: list[dict[str, Any]] | None = None,
    governance_activity_events: list[dict[str, Any]] | None = None,
    message: str | None = None,
) -> bool:
    task_id = str(worker.get("task_id") or "")
    if not task_id:
        return False
    status_file = config.get("paths", {}).get("status_file") if isinstance(config.get("paths"), Mapping) else None
    lock_ctx = (
        canonical_task_state_lock_file(status_file, shared=True)
        if status_file
        else nullcontext()
    )
    with lock_ctx:
        fresh_task = _safe_load_canonical_task(config, task_map or {}, task_id)
        if fresh_task is None or not worker_matches_current_task_generation(worker, fresh_task):
            return False
        has_log_path = bool((config.get("paths") or {}).get("activity_log")) if isinstance(config.get("paths"), Mapping) else False
        disk_events = recent_governance_activity_events(dict(config))
        fresh_events = disk_events if has_log_path else (disk_events or governance_activity_events or activity_events or [])
        fresh_terminal = canonical_worker_terminal_status(
            config,
            worker,
            fresh_task,
            activity_events=fresh_events,
        )
        if fresh_terminal is None:
            return False
        if expected_status is not None and fresh_terminal != expected_status:
            return False

        worker["status"] = "completed"
        worker["last_event_at"] = last_event_at or utc_now()
        worker.pop("last_error", None)
        finalize_queue_event_record(config, state, worker, "completed")
        write_activity_log(
            config,
            {
                "type": "worker_completed",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": message or (
                    "Owner worker reached canonical task outcome "
                    f"{fresh_terminal}; review/finalize responsibility advanced."
                ),
                "worker_run_id": worker.get("run_id"),
                "pr_url": worker.get("pr_url"),
                "session_url": worker.get("session_url"),
            },
        )
        return True


def poll_worker_assignment_stage(
    config: Mapping[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    run_id: str,
    task_map: Mapping[str, Any],
    active_worker_statuses: set[str],
    alive: bool,
    activity_events: list[dict[str, Any]] | None = None,
    governance_activity_events: list[dict[str, Any]] | None = None,
) -> dict[str, bool]:
    """Apply redelivery and current-assignment lease rules."""
    changed = False
    task_id = str(worker.get("task_id") or "")
    task = _safe_load_canonical_task(config, task_map, task_id)
    generation_fence_crossed = isinstance(
        task, Mapping
    ) and not worker_matches_current_task_generation(worker, task)
    handoff_status = canonical_worker_terminal_status(
        config,
        worker,
        task,
        activity_events=governance_activity_events,
    )
    lease_guard_decision: dict[str, Any] | None = None
    if handoff_status is not None:
        if alive:
            terminal_statuses = normalized_status_set(
                ready_dispatch_settings(config).get("dependency_done_statuses"),
                ["done"],
            )
            if handoff_status in terminal_statuses:
                if not terminate_worker_process_generation(worker):
                    changed = record_worker_governance_lease_guard(
                        config,
                        worker,
                        task,
                        {
                            "action": "preserve",
                            "reason_code": (
                                "terminal_termination_pending_confirmation"
                                if worker_process_generation_is_current(worker)
                                else "terminal_process_identity_unproven"
                            ),
                            "source_event_id": None,
                            "source_event_type": None,
                        },
                    ) or changed
                    return {"changed": changed, "stop": True}
            elif not generation_fence_crossed:
                producer_event = _latest_task_governance_event(
                    worker,
                    governance_activity_events,
                    event_types=RESPONSIBILITY_TRANSFER_EVENT_TYPES,
                )
                producer_event_matches_process = status_event_matches_worker_process(
                    producer_event,
                    worker,
                )
                lease_guard_decision = {
                    "action": (
                        "terminate"
                        if producer_event_matches_process
                        else "preserve"
                    ),
                    "reason_code": (
                        "exact_worker_lifecycle_transition"
                        if producer_event_matches_process
                        else "canonical_review_handoff"
                    ),
                    "source_event_id": producer_event.get("event_id") if producer_event else None,
                    "source_event_type": producer_event.get("type") if producer_event else None,
                    "producer_event_matches_process": producer_event_matches_process,
                }
                if lease_guard_decision["action"] == "preserve":
                    changed = record_worker_governance_lease_guard(
                        config,
                        worker,
                        task,
                        lease_guard_decision,
                    ) or changed
        if not alive or handoff_status in normalized_status_set(
            ready_dispatch_settings(config).get("dependency_done_statuses"),
            ["done"],
        ):
            if _revalidate_and_commit_worker_terminal_status(
                config,
                state,
                worker,
                task_map=task_map,
                expected_status=handoff_status,
                activity_events=activity_events,
                governance_activity_events=governance_activity_events,
                message=(
                    "Owner worker reached canonical task outcome "
                    f"{handoff_status}; review/finalize responsibility advanced."
                ),
            ):
                return {"changed": True, "stop": True}
            return {"changed": False, "stop": False}

    fresh_task = _safe_load_canonical_task(config, task_map, task_id)
    eval_task_map = {task_id: fresh_task} if fresh_task is not None else {}
    if worker.get("queue_event_id") and not worker_matches_current_assignment(config, worker, eval_task_map):
        if worker.get("status") == "superseded":
            return {"changed": False, "stop": True}
        task_id = str(worker.get("task_id") or "")
        status_file = config.get("paths", {}).get("status_file") if isinstance(config.get("paths"), Mapping) else None
        lock_ctx = (
            canonical_task_state_lock_file(status_file, shared=True)
            if status_file
            else nullcontext()
        )
        with lock_ctx:
            current_task = _safe_load_canonical_task(config, task_map, task_id)
            if current_task is not None and worker_matches_current_assignment(config, worker, {task_id: current_task}):
                return {"changed": False, "stop": False}
            curr_generation_fence_crossed = isinstance(
                current_task, Mapping
            ) and not worker_matches_current_task_generation(worker, current_task)
            has_log_path = bool((config.get("paths") or {}).get("activity_log")) if isinstance(config.get("paths"), Mapping) else False
            disk_events = recent_governance_activity_events(dict(config))
            fresh_events = disk_events if has_log_path else (disk_events or governance_activity_events or activity_events or [])
            if curr_generation_fence_crossed:
                decision = {
                    "action": "terminate",
                    "reason_code": "task_generation_fence",
                    "source_event_id": None,
                    "source_event_type": None,
                }
            else:
                decision = active_worker_governance_lease_decision(
                    config,
                    worker,
                    current_task,
                    activity_events=fresh_events,
                    state=_safe_load_canonical_status(config),
                )
            if decision["action"] != "terminate":
                if alive:
                    changed = record_worker_governance_lease_guard(
                        config,
                        worker,
                        current_task,
                        decision,
                    ) or changed
                return {"changed": changed, "stop": False}
            if alive and not terminate_worker_process_generation(worker):
                changed = record_worker_governance_lease_guard(
                    config,
                    worker,
                    current_task,
                    {
                        **decision,
                        "action": "preserve",
                        "reason_code": (
                            "authorized_transition_termination_pending_confirmation"
                            if worker_process_generation_is_current(worker)
                            else "authorized_transition_process_identity_unproven"
                        ),
                    },
                ) or changed
                return {"changed": changed, "stop": True}

            worker["status"] = "superseded"
            worker["last_event_at"] = utc_now()
            reason_code = decision.get("reason_code")
            if reason_code == "exact_worker_lifecycle_transition":
                worker["last_error"] = "Worker superseded after exact task responsibility transition."
                final_queue_status = "completed"
            elif reason_code == "task_generation_fence":
                worker["last_error"] = "Worker superseded after task generation fence advanced."
                final_queue_status = "completed"
            elif reason_code in {"authorized_terminal_cancellation", "terminal_task_truth", "terminal_activity_truth"}:
                worker["last_error"] = "Worker superseded after authorized terminal cancellation."
                final_queue_status = "cancelled"
            else:
                worker["last_error"] = f"Worker superseded: {reason_code}."
                final_queue_status = "cancelled"
            finalize_queue_event_record(
                config,
                state,
                worker,
                final_queue_status,
                worker["last_error"],
            )
            write_activity_log(
                config,
                {
                    "type": "worker_superseded",
                    "provider": worker.get("provider"),
                    "task_id": worker.get("task_id"),
                    "message": worker["last_error"],
                    "worker_run_id": worker.get("run_id"),
                    "queue_event_id": worker.get("queue_event_id"),
                    "process_generation": worker.get("process_generation"),
                    "governance_reason_code": decision.get("reason_code"),
                    "source_event_id": decision.get("source_event_id"),
                },
            )
            console_log(
                f"worker superseded: task={worker.get('task_id')} provider={worker.get('provider')} run={worker.get('run_id')}",
                quiet=SUPERVISOR_LOG_QUIET,
            )
            return {"changed": True, "stop": True}

    stale_assignment_statuses = {
        "retry_backoff",
        "stalled",
        "waiting_approval",
        "suspended_approval",
    }
    if (
        not alive
        and worker.get("queue_event_id")
        and worker.get("status") in stale_assignment_statuses
        and not worker_matches_current_assignment(config, worker, task_map)
    ):
        state.setdefault("workers", {}).pop(run_id, None)
        finalize_queue_event_record(
            config,
            state,
            worker,
            "completed",
            "Dropped stale worker after task ownership/review assignment moved to another agent.",
        )
        write_activity_log(
            config,
            {
                "type": "worker_reaped",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "message": "Dropped stale worker after task responsibility moved to another agent.",
                "worker_run_id": worker.get("run_id"),
            },
        )
        return {"changed": True, "stop": True}

    return {"changed": changed, "stop": False}


def poll_workers(
    config: dict[str, Any],
    state: dict[str, Any],
    activity_events: list[dict[str, Any]] | None = None,
    governance_activity_events: list[dict[str, Any]] | None = None,
) -> bool:
    if state.get("promotion") and state["promotion"].get("phase") not in {"ready", "rolled_back"}:
        return False
    changed = False
    approval_state = load_approval_state(config)
    status_snapshot = load_status(config)
    task_map = task_index_from_status(config, status_snapshot)
    valid_queue_event_ids = set(state.get("queue", {}).get("events", {}))
    redispatch_statuses = redispatch_candidate_statuses(config)
    active_worker_statuses = {str(value) for value in ready_dispatch_settings(config).get("active_worker_statuses", [])}
    pending_by_run: dict[str, list[dict[str, Any]]] = {}
    resolved_by_run: dict[str, list[dict[str, Any]]] = {}
    for item in approval_state.get("pending", []):
        run_id = item.get("worker_run_id")
        if run_id:
            pending_by_run.setdefault(run_id, []).append(item)
    for item in approval_state.get("history", []):
        run_id = item.get("worker_run_id")
        if run_id:
            resolved_by_run.setdefault(run_id, []).append(item)

    stall_after = float(
        worker_runtime_settings(config).get("work_progress_stale_seconds", 360)
    )
    now = datetime.now(timezone.utc)
    changed = retry_due_workers(config, state, now) or changed
    poll_counts = {
        "marker_updates": 0,
        "commit_progress_updates": 0,
        "lease_refreshes": 0,
        "missing_process_workers_reconciled": 0,
        "missing_process_workers_reassigned": 0,
        "missing_process_recoveries_pending": 0,
        "missing_process_tasks_held": 0,
        "missing_process_workers_superseded": 0,
        "expired_lease_workers_reconciled": 0,
        "expired_lease_workers_reassigned": 0,
        "expired_lease_recoveries_pending": 0,
        "expired_lease_tasks_held": 0,
        "expired_lease_workers_superseded": 0,
    }
    workers = state.setdefault("workers", {})
    if workers and not activity_events:
        activity_events = recent_governance_activity_events(config)
    if workers and not governance_activity_events:
        governance_activity_events = activity_events or recent_governance_activity_events(config)
    for run_id, worker in list(workers.items()):
        if promotion_state.valid_promotion_drain(state, worker) and not pid_is_alive(worker.get("pid")):
            changed = recover_lost_worker_lease(config, state, worker, reason_kind="promotion_drained", reason="Planned runtime promotion drain.", status=status_snapshot) or changed
            continue
        orphan = poll_worker_orphan_stage(
            config,
            state,
            worker,
            run_id=run_id,
            valid_queue_event_ids=valid_queue_event_ids,
            task_map=task_map,
        )
        changed = bool(orphan["changed"]) or changed
        if orphan["stop"]:
            continue
        observation = poll_worker_observation_stage(
            config,
            state,
            worker,
            now=now,
            active_worker_statuses=active_worker_statuses,
            poll_counts=poll_counts,
        )
        changed = bool(observation["changed"]) or changed
        alive = bool(observation["alive"])
        progress_advanced = bool(
            observation.get("meaningful_progress_advanced")
            or observation.get("commit_progress_advanced")
        )
        lease_expired = bool(observation.get("lease_expired"))
        missing_process = bool(
            not alive and str(worker.get("status") or "") in {"running", "stalled"}
        )
        if lease_expired or missing_process:
            task = task_map.get(str(worker.get("task_id") or ""))
            if missing_process and worker_completed_after_responsibility_transition(
                config, worker, task, activity_events=governance_activity_events
            ):
                complete_worker_after_responsibility_transition(
                    config,
                    state,
                    worker,
                    message=(
                        "Worker runner succeeded and canonical task responsibility "
                        "already advanced to its successor lane."
                    ),
                )
                changed = True
                continue
            terminal = canonical_worker_terminal_status(
                config,
                worker,
                task,
                activity_events=governance_activity_events,
            )
            if terminal is not None:
                if _revalidate_and_commit_worker_terminal_status(
                    config,
                    state,
                    worker,
                    task_map=task_map,
                    expected_status=terminal,
                    activity_events=activity_events,
                    governance_activity_events=governance_activity_events,
                    message=(
                        "Worker completed after reaching canonical task outcome "
                        f"{terminal}."
                    ),
                ):
                    changed = True
                    continue
            reason_kind = (
                "worker_lease_expired"
                if lease_expired
                else "worker_process_missing"
            )
            reaped_failure_reason = (
                record_delivery_health_for_reaped_worker(config, state, worker)
                if lease_expired or missing_process
                else None
            )
            reason = reaped_failure_reason or (
                (
                    "Worker lease expired after observed work progress became stale."
                    if worker_lease_requires_work_progress(config)
                    and not worker_lease_progress_is_fresh(config, worker, now)
                    else "Worker lease expired after heartbeat became stale."
                )
                if lease_expired
                else "Worker process disappeared while its canonical lease was active."
            )
            recovered = recover_lost_worker_lease(
                config,
                state,
                worker,
                reason_kind=reason_kind,
                reason=reason,
                status=status_snapshot,
            )
            changed = recovered or changed
            if recovered:
                count_lost_worker_recovery_outcome(
                    poll_counts,
                    state,
                    worker,
                    reason_kind=reason_kind,
                )
            continue
        if observation["stop"]:
            continue
        assignment = poll_worker_assignment_stage(
            config,
            state,
            worker,
            run_id=run_id,
            task_map=task_map,
            active_worker_statuses=active_worker_statuses,
            alive=alive,
            activity_events=activity_events,
            governance_activity_events=governance_activity_events,
        )
        changed = bool(assignment["changed"]) or changed
        if assignment["stop"]:
            continue
        approval = poll_worker_approval_stage(
            config,
            state,
            worker,
            pending=pending_by_run.get(worker["run_id"], []),
            resolved=resolved_by_run.get(worker["run_id"], []),
            alive=alive,
        )
        changed = bool(approval["changed"]) or changed
        if approval["stop"]:
            continue

        stall = poll_worker_stall_stage(
            config,
            state,
            worker,
            alive=alive,
            progress_advanced=progress_advanced,
            now=now,
            stall_after=stall_after,
        )
        changed = bool(stall["changed"]) or changed
        if stall["stop"]:
            continue

        failure = poll_worker_failure_stage(
            config,
            state,
            worker,
        )
        changed = bool(failure["changed"]) or changed
        if failure["stop"]:
            continue

        completion = poll_worker_completion_stage(
            config,
            state,
            worker,
            task_map=task_map,
            redispatch_statuses=redispatch_statuses,
            governance_activity_events=governance_activity_events,
        )
        changed = bool(completion["changed"]) or changed
    changed = reconcile_pending_worker_recoveries(config, state) or changed
    changed = (
        reconcile_review_decision_intent_lease_recovery(config, state) or changed
    )
    record_worker_runtime_measurement(
        config,
        state,
        "poll_workers",
        poll_counts,
        emit_activity=bool(
            poll_counts["missing_process_workers_reconciled"]
            or poll_counts["expired_lease_workers_reconciled"]
        ),
    )
    return changed


























def auto_commit_archive_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("auto_commit_archive")
    settings = raw if isinstance(raw, dict) else {}
    timeout_seconds = int(settings.get("script_timeout_seconds", 180))
    return {
        "enabled": bool(settings.get("enabled", True)),
        "tick_interval_seconds": int(settings.get("tick_interval_seconds", 1800) or 0),
        "script_timeout_seconds": timeout_seconds,
        "pending_stale_seconds": int(
            settings.get(
                "pending_stale_seconds",
                max(300, timeout_seconds * 2),
            )
            or 0
        ),
    }


def maybe_auto_commit_archive(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Schedule archive publication without running a subprocess under lock.

    The caller owns the exclusive runtime-admission lock. The old implementation
    launched ``auto_commit_archive.py`` here and could hold admission for its
    full 180-second timeout while that script fetched, pushed, and opened a PR.
    This phase now records one tokenized intent only. The enclosing supervisor
    transaction executes it after releasing admission, then applies telemetry
    through ``apply_auto_commit_archive_result`` only if the token is still
    current.
    """
    settings = auto_commit_archive_settings(config)
    if not settings["enabled"]:
        return False

    deferred = _DEFERRED_AUTO_COMMIT_ARCHIVES.get()
    if deferred is None:
        # This phase is safe only inside the supervisor's deferred transaction.
        # A direct caller cannot silently regain the old locked subprocess path.
        return False

    interval = settings["tick_interval_seconds"]
    bucket = state.setdefault("auto_commit_archive", {})
    if str(bucket.get("pending_token") or "").strip():
        pending_since = _parse_iso_utc(str(bucket.get("pending_since") or ""))
        now = datetime.now(timezone.utc)
        pending_age = (
            (now - pending_since).total_seconds()
            if pending_since is not None
            else float("inf")
        )
        if pending_age < settings["pending_stale_seconds"]:
            return False
        bucket["last_error"] = "stale pending archive action expired"
        bucket["pending_token"] = None
        bucket["pending_since"] = None
    if interval > 0:
        last_at = bucket.get("last_run_at")
        last_dt = _parse_iso_utc(str(last_at or ""))
        now = datetime.now(timezone.utc)
        if last_dt is not None and (now - last_dt).total_seconds() < interval:
            return False

    try:
        repo_root = config_path(config, "status_file").parents[0]
    except KeyError:
        bucket["last_error"] = "status_file path not configured"
        return True
    script = repo_root / ".orchestrator" / "auto_commit_archive.py"
    if not script.exists():
        bucket["last_error"] = "script missing"
        return True

    scheduled_at = utc_now()
    action = {
        "token": new_runtime_id("archive"),
        "scheduled_at": scheduled_at,
        "repo_root": str(repo_root),
        "script": str(script),
        "timeout_seconds": settings["script_timeout_seconds"],
    }
    bucket["pending_token"] = action["token"]
    bucket["pending_since"] = scheduled_at
    bucket["last_error"] = None
    deferred.append(action)
    return True


def execute_auto_commit_archive(
    config: dict[str, Any],
    action: dict[str, Any],
) -> dict[str, Any]:
    """Run one previously scheduled archive action outside runtime admission."""

    del config  # the immutable action carries every execution input
    started_at = utc_now()
    try:
        proc = subprocess.run(
            ["python3", str(action["script"]), "--quiet"],
            cwd=str(action["repo_root"]),
            capture_output=True,
            text=True,
            timeout=int(action["timeout_seconds"]),
        )
    except subprocess.TimeoutExpired:
        return {
            "started_at": started_at,
            "finished_at": utc_now(),
            "last_error": "timeout",
        }
    except OSError as exc:
        return {
            "started_at": started_at,
            "finished_at": utc_now(),
            "last_error": f"spawn failed: {exc}",
        }

    stdout_tail = (proc.stdout or "").strip().splitlines()[-1:] if proc.stdout else []
    stderr_tail = (proc.stderr or "").strip().splitlines()[-1:] if proc.stderr else []
    return {
        "started_at": started_at,
        "finished_at": utc_now(),
        "last_error": None if proc.returncode == 0 else "nonzero exit",
        "last_exit": proc.returncode,
        "last_stdout": stdout_tail[0] if stdout_tail else "",
        "last_stderr": stderr_tail[0] if stderr_tail else "",
        # The script prints this marker only after it actually opens a PR.
        "opened_pr": proc.returncode == 0
        and "opened PR for" in (proc.stdout or ""),
    }


def apply_auto_commit_archive_result(
    config: dict[str, Any],
    action: dict[str, Any],
    result: dict[str, Any],
) -> bool:
    """Apply post-lock archive telemetry iff the scheduling token is current."""

    with runtime_state_lock(config, shared=False, nonblocking=False):
        state = load_runtime_state(config)
        bucket = state.setdefault("auto_commit_archive", {})
        if str(bucket.get("pending_token") or "") != str(action.get("token") or ""):
            return False
        if str(bucket.get("pending_since") or "") != str(
            action.get("scheduled_at") or ""
        ):
            return False

        bucket.pop("pending_token", None)
        bucket.pop("pending_since", None)
        bucket["last_run_at"] = result.get("finished_at") or utc_now()
        for key in (
            "started_at",
            "finished_at",
            "last_error",
            "last_exit",
            "last_stdout",
            "last_stderr",
        ):
            if key in result:
                bucket[key] = result[key]
        save_runtime_state(config, state)
    # Archive telemetry is operational state, but the dashboard and docs are
    # derived views.  Refreshing those views here runs after the short state
    # commit yet still on the supervisor's only cycle thread.  A slow derived
    # view must not prevent that thread from recording a successful loop or
    # observing worker progress.  The regular status projection refreshes the
    # views from this durable state on its next run.
    return bool(result.get("opened_pr"))


def trim_worker_history(state: dict[str, Any], max_entries: int) -> None:
    workers = state.get("workers", {})
    if len(workers) <= max_entries:
        return
    ordered = sorted(workers.items(), key=lambda item: item[1].get("last_event_at") or "")
    state["workers"] = dict(ordered[-max_entries:])


# Worker statuses whose lifecycle is settled.  A queue record may only be
# finalized once every worker bound to it has reached one of these; an
# unsettled worker (``recovery_pending`` after a lost lease, ``promotion_drained``
# during a planned runtime cutover, ``retry_queued`` before its retry launches)
# is neither active nor finished, and its queue record must be left alone.
SETTLED_WORKER_STATUSES = frozenset({"completed", "failed", "superseded"})


def reconcile_queue_records(config: dict[str, Any], state: dict[str, Any]) -> bool:
    changed = False
    queue_events = state.get("queue", {}).get("events", {})
    if not queue_events:
        return False
    active_statuses = {str(value) for value in ready_dispatch_settings(config).get("active_worker_statuses", [])}
    workers_by_event: dict[str, list[dict[str, Any]]] = {}
    for worker in (state.get("workers") or {}).values():
        if isinstance(worker, Mapping):
            qid = str(worker.get("queue_event_id") or "").strip()
            if qid:
                workers_by_event.setdefault(qid, []).append(worker)

    for event_id, workers in workers_by_event.items():
        record = queue_events.get(event_id)
        if not isinstance(record, dict):
            continue
        if any(worker.get("status") in active_statuses for worker in workers):
            continue
        # Completing the record of an unsettled worker cannot be proven by a
        # terminal task status, so the reserved post-dispatch maintenance phase
        # fails canonical transition revalidation and discards its whole result
        # every cycle until the worker settles (observed 2026-09-17 after a
        # promotion drain left two ``recovery_pending`` workers behind).
        if any(worker.get("status") not in SETTLED_WORKER_STATUSES for worker in workers):
            continue
        latest = sorted(workers, key=lambda item: item.get("last_event_at") or "", reverse=True)[0]
        next_status = "failed" if any(worker.get("status") == "failed" for worker in workers) else "completed"
        if record.get("status") != next_status:
            record["status"] = next_status
            record["processed_at"] = latest.get("last_event_at") or utc_now()
            event_key = str(record.get("event_key") or "")
            if event_key:
                state.setdefault("seen_event_keys", {})[event_key] = record[
                    "processed_at"
                ]
            if next_status == "failed" and latest.get("last_error"):
                record["error"] = latest.get("last_error")
            changed = True
    return changed


def _reset_queue_record_for_redispatch(record: dict[str, Any], *, reason: str) -> None:
    record["status"] = "queued"
    record["requeued_at"] = utc_now()
    record["requeue_reason"] = reason
    for key in (
        "processed_at",
        "error",
        "lease_owner",
        "lease_acquired_at",
        "lease_expires_at",
        "lease_released_at",
        "last_wait_reason",
        "last_blocking_reason",
        "last_blocking_reason_at",
        "run_id",
    ):
        record.pop(key, None)


def worker_retry_attempt_index(worker: dict[str, Any]) -> int:
    """Return retries already consumed across a parent/child worker chain."""

    return max(
        int(worker.get("retry_count", 0) or 0),
        max(0, int(worker.get("attempt_count", 0) or 0) - 1),
    )






def _worker_recovery_candidate_has_capacity(
    config: dict[str, Any],
    state: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    *,
    owner: str,
    reviewer: str,
    target_agent: str,
) -> bool:
    candidate = deepcopy(task)
    candidate["owner"] = owner
    candidate["reviewer"] = reviewer
    candidate.pop(WORKER_RECOVERY_TASK_KEY, None)
    candidate_status = deepcopy(status)
    candidate_status["tasks"] = [
        candidate if item.get("id") == candidate.get("id") else item
        for item in (status.get("tasks") or [])
    ]
    task_map = task_index_from_status(config, candidate_status)
    settings = ready_dispatch_settings(config)
    active_statuses = normalized_status_set(settings.get("active_worker_statuses"), [])
    queued = queue_events(state)
    inconsistent_event_ids, _ = _proven_inconsistent_recovery_queue_rows(
        config,
        state,
        queued,
        status=status,
    )
    accounting_state = _runtime_state_without_queue_event_ids(
        state, inconsistent_event_ids
    )
    _active_agents, active_pairs = active_worker_indexes(accounting_state, active_statuses)
    _pending_agents, pending_pairs, _pending_keys = outstanding_delivery_indexes(
        config,
        accounting_state,
        queued,
        task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_task_ids = {task_id for task_id, _agent in active_pairs if task_id}
    pending_task_ids = {task_id for task_id, _agent in pending_pairs if task_id}
    active_resources = active_execution_resource_counts(
        accounting_state, task_map, active_statuses
    )
    pending_resources = queued_execution_resource_counts(
        config,
        accounting_state,
        queued,
        task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    configured_limits = settings.get("execution_resource_limits")
    resource_limits = (
        dict(configured_limits)
        if isinstance(configured_limits, Mapping)
        else {"pantheon-dev": 1}
    )
    decision = evaluate_task_delivery_admission(
        config,
        accounting_state,
        candidate,
        target_agent,
        task_resolver_for_config(config, task_map),
        status=candidate_status,
        active_task_ids=active_task_ids,
        pending_task_ids=pending_task_ids,
        agent_loads=agent_dispatch_loads(
            config,
            accounting_state,
            active_statuses,
            queued,
            task_map,
            status=status,
            exclude_event_ids=inconsistent_event_ids,
        ),
        active_account_loads=active_account_counts(
            config, accounting_state, active_statuses
        ),
        pending_account_loads=queued_account_counts(
            config,
            accounting_state,
            queued,
            task_map,
            status=status,
            exclude_event_ids=inconsistent_event_ids,
        ),
        active_resource_loads=active_resources,
        pending_resource_loads=pending_resources,
        resource_limits=resource_limits,
        live_total=sum(
            1
            for worker in (state.get("workers") or {}).values()
            if str(worker.get("status") or "") in active_statuses
        ),
    )
    return bool(decision.eligible)


_BRANCH_TRAILER_RE = re.compile(
    r"^(LLM-Agent|Reviewer|Task-ID):[ \t]*(.+?)[ \t]*$", re.MULTILINE
)


def task_branch_incumbent_pair(
    config: dict[str, Any], task: Mapping[str, Any]
) -> tuple[str, str] | None:
    """Return the (owner, reviewer) named by the task branch's own commits.

    Reads the commits the task branch has ahead of the repository base and
    returns the pair from the newest commit whose Task-ID matches and which
    carries both an LLM-Agent and a Reviewer trailer. None when the branch,
    base or trailers are unavailable (best effort; never raises).
    """

    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return None
    try:
        repository_id = validate_task_repository_scope(config, dict(task))
        source = worker_worktree_source_root(config, repository_id=repository_id)
        base_ref = worker_repository_base_ref(config, repository_id)
        branch = worker_task_branch(config, task_id)
        for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
            proc = subprocess.run(
                [
                    "git", "log", "--no-merges", "--format=%B%x00",
                    f"{base_ref}..{ref}",
                ],
                cwd=source,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                continue
            for body in proc.stdout.split("\x00"):
                trailers = {k: v for k, v in _BRANCH_TRAILER_RE.findall(body)}
                if trailers.get("Task-ID", "").strip() != task_id:
                    continue
                owner = canonical_agent_name(config, trailers.get("LLM-Agent", ""))
                reviewer = canonical_agent_name(config, trailers.get("Reviewer", ""))
                if owner and reviewer:
                    return owner, reviewer
    except Exception:  # noqa: BLE001 - advisory evidence
        return None
    return None


def worker_recovery_assignment_pair(
    config: dict[str, Any],
    state: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    receipt: Mapping[str, Any],
) -> tuple[str, str] | None:
    """Choose only a configured, healthy fallback with current capacity."""

    settings = worker_reassignment_settings(config)
    owner = canonical_agent_name(config, str(task.get("owner") or ""))
    reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))
    if receipt.get("reason_kind") == "promotion_drained":
        target = reviewer if receipt.get("recovery_role") == "reviewer" else owner
        if owner and reviewer and _worker_recovery_candidate_has_capacity(
            config, state, status, task, owner=owner, reviewer=reviewer, target_agent=target,
        ):
            return owner, reviewer
        if not assignment_terminal_unavailability(config, state, target):
            return None
        # A drain continues on its pair, but a lane that became durably
        # unavailable (quota_terminal, zero capacity) would hold the receipt
        # forever while Human/Ops reassignment refuses active recovery; fall
        # through to the configured fallbacks (2026-10-07 PiAstra, 2026-11-27 Claude).
    finalize_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("finalize_statuses"),
        ["review_approved"],
    )
    if str(task.get("status") or "").strip().lower() in finalize_statuses:
        # A reviewed delivery has a frozen exact-head reviewer binding.  The
        # replacement is a closeout retry, not a new delivery assignment, so
        # it may only reuse the current owner/reviewer pair.  If the owner is
        # unavailable we hold the receipt until that lane recovers instead of
        # silently turning the former reviewer into the owner and invalidating
        # its own approval.
        if owner and reviewer and _worker_recovery_candidate_has_capacity(
            config,
            state,
            status,
            task,
            owner=owner,
            reviewer=reviewer,
            target_agent=owner,
        ):
            return owner, reviewer
        return None
    previous = receipt.get("previous")
    previous = previous if isinstance(previous, Mapping) else {}
    previous_owner = canonical_agent_name(
        config, str(previous.get("owner") or "")
    )
    previous_reviewer = canonical_agent_name(
        config, str(previous.get("reviewer") or "")
    )
    role = str(receipt.get("recovery_role") or "owner")
    lost_agent = str((receipt.get("worker") or {}).get("agent") or "")
    if (
        receipt.get("reason_kind") == "worker_process_missing"
        and owner
        and reviewer
        and owner.casefold() != reviewer.casefold()
        and task_branch_incumbent_pair(config, task)
        == (owner, reviewer)
    ):
        # A pushed head already carries the incumbent LLM-Agent/Reviewer
        # trailers; any other pair would be refused at handoff. Keep the pair
        # whenever the incumbent of the lost role can still take the task.
        pair = plan_task_assignment_pair(
            config,
            task,
            state=state,
            owner_candidates=[owner],
            preferred_reviewers=[reviewer],
            allowed_reviewers=[reviewer],
            require_owner_ready=role != "reviewer",
            require_reviewer_ready=role == "reviewer",
        )
        if pair == (owner, reviewer) and _worker_recovery_candidate_has_capacity(
            config, state, status, task,
            owner=owner, reviewer=reviewer,
            target_agent=reviewer if role == "reviewer" else owner,
        ):
            return pair
    if role == "reviewer":
        reviewer_candidates = reassignment_candidate_order(
            config,
            settings.get("reviewer_fallbacks", {}) or {},
            roots=[reviewer, owner, previous_reviewer, previous_owner],
            exclude={reviewer, owner, lost_agent},
        )
        reviewer_candidates = order_reviewers_cross_family_first(
            config, owner, reviewer_candidates
        )
        for candidate_reviewer in reviewer_candidates:
            pair = plan_task_assignment_pair(
                config,
                task,
                state=state,
                fixed_owner=owner,
                preferred_reviewers=[candidate_reviewer],
                allowed_reviewers=[candidate_reviewer],
                require_owner_ready=False,
            )
            if pair and _worker_recovery_candidate_has_capacity(
                config,
                state,
                status,
                task,
                owner=pair[0],
                reviewer=pair[1],
                target_agent=pair[1],
            ):
                return pair
        # Losing a process does not make its configured reviewer unavailable.
        # When every alternate lane is down, retry the healthy incumbent via
        # the same fenced receipt/generation transaction, not ordinary dispatch.
        if receipt.get("reason_kind") == "worker_process_missing":
            pair = plan_task_assignment_pair(
                config,
                task,
                state=state,
                fixed_owner=owner,
                preferred_reviewers=[reviewer],
                allowed_reviewers=[reviewer],
                require_owner_ready=False,
            )
            if (
                pair is None
                and not _has_eligible_cross_family_reviewer_fallback(
                    config,
                    state,
                    task,
                    owner=owner,
                    reviewer=reviewer,
                    previous_owner=previous_owner,
                    previous_reviewer=previous_reviewer,
                    lost_agent=lost_agent,
                )
                and _audited_manual_reviewer_recovery_exception(
                    config,
                    status,
                    task,
                    receipt,
                    owner=owner,
                    reviewer=reviewer,
                )
                is not None
                and agent_can_take_task(config, reviewer, task, state=state)
            ):
                pair = (owner, reviewer)
            if pair and _worker_recovery_candidate_has_capacity(
                config, state, status, task,
                owner=pair[0], reviewer=pair[1], target_agent=pair[1],
            ):
                return pair
        return None

    owner_candidates = reassignment_candidate_order(
        config,
        settings.get("owner_fallbacks", {}) or {},
        roots=[owner, previous_owner],
        exclude={owner, lost_agent},
    )
    for candidate_owner in owner_candidates:
        pair = plan_task_assignment_pair(
            config,
            task,
            state=state,
            owner_candidates=[candidate_owner],
        )
        if pair and _worker_recovery_candidate_has_capacity(
            config,
            state,
            status,
            task,
            owner=pair[0],
            reviewer=pair[1],
            target_agent=pair[0],
        ):
            return pair
    # A missing process does not make the configured owner unhealthy; once
    # alternates fail, retry the healthy incumbent through the same fenced CAS.
    if receipt.get("reason_kind") == "worker_process_missing" and owner and reviewer:
        pair = plan_task_assignment_pair(
            config,
            task,
            state=state,
            owner_candidates=[owner],
            preferred_reviewers=[reviewer],
            allowed_reviewers=[reviewer],
            require_reviewer_ready=False,  # reviewer readiness is checked at review dispatch
        )
        if pair and _worker_recovery_candidate_has_capacity(
            config, state, status, task,
            owner=pair[0], reviewer=pair[1], target_agent=pair[0],
        ):
            return pair
    # Exhaust ready pairs and incumbent retries first. A terminal owner
    # should not strand source work until an independent reviewer can run.
    if (
        role == "owner"
        and task.get("status") == "in_progress"
        and owner
        and reviewer
        and not task.get("execution_resources")
        and "hosted" not in (task.get("completion_tracks") or {})
        and not task_has_explicit_recovery_hold(status, task, config=config)
        and assignment_terminal_unavailability(config, state, owner)
    ):
        authors = _task_source_authors(config, task, None)
        if authors is None:
            return None
        for candidate_owner in owner_candidates:
            pair = _source_owner_pair(
                config, state, task, candidate_owner, excluded_reviewers=authors, ready_pairs_tried=True,
            )
            if pair and _worker_recovery_candidate_has_capacity(
                config, state, status, task,
                owner=pair[0], reviewer=pair[1], target_agent=pair[0],
            ):
                return pair
    return None


def _adopt_worker_recovery_receipt(
    state: dict[str, Any],
    receipt: Mapping[str, Any],
) -> bool:
    receipt_id = str(receipt.get("receipt_id") or "")
    receipts = state.setdefault(WORKER_RECOVERY_RECEIPTS_KEY, {})
    normalized = deepcopy(dict(receipt))
    existing = receipts.get(receipt_id)
    # Runtime reservation fields are a projection of the exact canonical
    # reassignment, not competing authority. Preserve them while receipt,
    # replacement identity, and generation still match so every poll does not
    # erase and recreate the same queue reservation.
    if (
        isinstance(existing, Mapping)
        and str(normalized.get("status") or "") == "reassigned"
        and str(existing.get("status") or "") == "reassigned"
    ):
        canonical_replacement = normalized.get("replacement")
        runtime_replacement = existing.get("replacement")
        if (
            isinstance(canonical_replacement, dict)
            and isinstance(runtime_replacement, Mapping)
            and all(
                canonical_replacement.get(key) == runtime_replacement.get(key)
                for key in ("agent", "owner", "reviewer", "task_generation")
            )
        ):
            queue_event_id = str(runtime_replacement.get("queue_event_id") or "")
            if queue_event_id and not canonical_replacement.get("queue_event_id"):
                canonical_replacement["queue_event_id"] = queue_event_id
            runtime_status = str(existing.get("runtime_status") or "")
            if runtime_status:
                normalized["runtime_status"] = runtime_status
    if existing == normalized:
        return False
    receipts[receipt_id] = normalized
    return True


def reserve_worker_recovery_replacement(
    config: dict[str, Any],
    state: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    receipt: Mapping[str, Any],
) -> bool:
    """Reserve the exact reassigned receipt/generation without another CAS."""

    if str(receipt.get("status") or "") != "reassigned":
        return False
    receipt_id = str(receipt.get("receipt_id") or "").strip()
    replacement = receipt.get("replacement")
    pointer = task.get(WORKER_RECOVERY_TASK_KEY)
    if not isinstance(replacement, Mapping) or not isinstance(pointer, Mapping):
        return False
    generation = task_generation(task)
    try:
        replacement_generation = int(replacement.get("task_generation") or 0)
        pointer_generation = int(pointer.get("replacement_generation") or 0)
    except (TypeError, ValueError):
        return False
    if (
        not receipt_id
        or str(pointer.get("receipt_id") or "") != receipt_id
        or str(pointer.get("status") or "") != "reassigned"
        or replacement_generation != generation
        or pointer_generation != generation
    ):
        return False
    role = str(receipt.get("recovery_role") or "owner")
    target_agent = str(
        replacement.get("agent")
        or (
            replacement.get("reviewer")
            if role == "reviewer"
            else replacement.get("owner")
        )
        or ""
    )
    if not target_agent:
        return False
    task_map = task_index_from_status(config, status)
    resolver = task_resolver_for_config(config, task_map)
    candidate = task_execution_dispatch_candidate(
        config,
        task,
        target_agent,
        resolver,
    )
    if candidate is None:
        return False
    activity_events = recent_governance_activity_events(config)
    event = build_dispatch_event(
        task,
        target_agent,
        candidate[0],
        resolver,
        activity_events=activity_events,
        config=config,
    )
    if (
        str(event.get("recovery_receipt_id") or "") != receipt_id
        or _strict_positive_int(event.get("task_generation")) != generation
    ):
        return False
    active_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("active_worker_statuses"), []
    )
    live_total = sum(
        1
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, Mapping)
        and str(worker.get("status") or "") in active_statuses
    )
    return reserve_dispatch_plan(
        config,
        state,
        {
            "planned_at": utc_now(),
            "events": [event],
            "dispatch_cursor": None,
            "live_total": live_total,
        },
        activity_events=activity_events,
    )


def _fence_lost_worker_runtime(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    receipt: Mapping[str, Any],
) -> bool:
    _adopt_worker_recovery_receipt(state, receipt)
    receipt_id = str(receipt.get("receipt_id") or "")
    next_status = (
        "recovery_pending"
        if str(receipt.get("status") or "") == "pending"
        else "superseded"
    )
    if worker.get("status") != next_status:
        worker["status"] = next_status
    worker["lease_fenced_at"] = worker.get("lease_fenced_at") or utc_now()
    worker["lost_lease_receipt_id"] = receipt_id
    worker["last_error"] = str(receipt.get("reason") or "Worker lease was lost.")
    worker["last_event_at"] = worker.get("lease_fenced_at")
    finalize_queue_event_record(
        config,
        state,
        worker,
        "failed",
        str(receipt.get("reason") or "Worker lease was lost."),
    )
    queue_event_id = str(worker.get("queue_event_id") or "")
    if queue_event_id:
        record = queue_status(state, queue_event_id)
        record["lost_lease_receipt_id"] = receipt_id
        record["recovery_status"] = str(receipt.get("status") or "")
    return True


def attempt_worker_recovery_reassignment(
    config: dict[str, Any],
    state: dict[str, Any],
    status: dict[str, Any],
    task: dict[str, Any],
    receipt: Mapping[str, Any],
) -> bool:
    if task.get("review_decision_intent") not in (None, {}, []):
        return False
    if str(receipt.get("status") or "") != "pending":
        return _adopt_worker_recovery_receipt(state, receipt)
    if status.get("status_activity_outbox") not in (None, {}, []):
        # A receipt/fence commit may have survived while its activity publish
        # was interrupted. Use the existing canonical recovery pipeline to
        # drain that transaction before attempting the reassignment CAS.
        sync_status_pipeline(config)
        status = load_status(config)
        task = task_index_from_status(config, status).get(
            str(task.get("id") or "")
        )
        if (
            task is None
            or status.get("status_activity_outbox") not in (None, {}, [])
        ):
            return _adopt_worker_recovery_receipt(state, receipt)
        canonical = _canonical_worker_recovery_receipt(status, task)
        if (
            canonical is None
            or str(canonical.get("receipt_id") or "")
            != str(receipt.get("receipt_id") or "")
        ):
            return _adopt_worker_recovery_receipt(state, receipt)
        receipt = canonical
        if str(receipt.get("status") or "") != "pending":
            return _adopt_worker_recovery_receipt(state, receipt)
    if (
        str(task.get("status") or "").strip().lower() == "blocked"
        and task_has_explicit_recovery_hold(status, task, config=config)
    ):
        return _adopt_worker_recovery_receipt(state, receipt)
    pair = worker_recovery_assignment_pair(config, state, status, task, receipt)
    if pair is None:
        return _adopt_worker_recovery_receipt(state, receipt)
    role = str(receipt.get("recovery_role") or "owner")
    target = pair[1] if role == "reviewer" else pair[0]
    finalize_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("finalize_statuses"),
        ["review_approved"],
    )
    preserves_approved_binding = (
        str(task.get("status") or "").strip().lower() in finalize_statuses
        and pair
        == (
            canonical_agent_name(config, str(task.get("owner") or "")),
            canonical_agent_name(config, str(task.get("reviewer") or "")),
        )
    )
    if preserves_approved_binding:
        persist_approved_worker_recovery_binding(
            config,
            task_id=str(task.get("id") or ""),
            receipt=receipt,
            expected_owner=str(task.get("owner") or ""),
            expected_reviewer=str(task.get("reviewer") or ""),
            expected_generation=task_generation(task),
        )
    else:
        message = (
            f"Supervisor recovered lost lease {receipt.get('receipt_id')} by assigning "
            f"the {role} lane to {target}; the next planner cycle owns dispatch."
        )
        persist_task_reassignment(
            config,
            task_id=str(task.get("id") or ""),
            new_owner=pair[0],
            new_reviewer=pair[1],
            message=message,
            expected_owner=str(task.get("owner") or ""),
            expected_reviewer=str(task.get("reviewer") or ""),
            expected_status=str(task.get("status") or ""),
            expected_generation=task_generation(task),
            worker_recovery_receipt=receipt,
        )
    # The canonical CAS may have committed even if activity publication was
    # interrupted.  Re-read authority and adopt it instead of issuing a second
    # reassignment after restart.
    latest = load_status(config)
    latest_task = task_index_from_status(config, latest).get(str(task.get("id") or ""))
    if latest_task is None:
        return False
    canonical = _canonical_worker_recovery_receipt(latest, latest_task)
    if (
        canonical is None
        or str(canonical.get("receipt_id") or "") != str(receipt.get("receipt_id") or "")
        or str(canonical.get("status") or "") not in {"reassigned", "materialized"}
    ):
        return False
    _adopt_worker_recovery_receipt(state, canonical)
    run_id = str(canonical.get("worker_run_id") or "")
    worker = (state.get("workers") or {}).get(run_id)
    if isinstance(worker, dict):
        if worker.get("status") != "superseded":
            worker["status"] = "superseded"
        worker["recovery_replacement"] = deepcopy(canonical.get("replacement"))
    return True


def recover_lost_worker_lease(
    config: dict[str, Any],
    state: dict[str, Any],
    worker: dict[str, Any],
    *,
    reason_kind: str,
    reason: str,
    status: dict[str, Any] | None = None,
) -> bool:
    """Shared boot/poll recovery path for a missing PID or expired lease."""

    drain = promotion_state.valid_promotion_drain(state, worker)
    if drain:
        runtime = status_command_runtime_record_from_env(status_command_runtime_env(config))
        if not promotion_state.promotion_admission_allowed(state, runtime):
            return False
        reason_kind = "promotion_drained"
        reason = "Planned runtime promotion drain; continue the existing task lease."
    elif reason_kind == "promotion_drained":
        return False
    status = status if isinstance(status, dict) else load_status(config)
    task_id = str(worker.get("task_id") or "")
    thin_task = task_index_from_status(config, status).get(task_id)
    task = canonical_task_with_archive_proof(config, thin_task, state=status)
    if drain and task is not None:
        existing = _canonical_worker_recovery_receipt(status, task)
        if existing and existing.get("receipt_id") == "promotion-drain-" + drain["digest"]:
            # Replay after TaskStore committed but the detached runtime CAS
            # lost. Adopt the one canonical continuation; never mint another.
            drain["status"] = "consumed"
            drain["recovery_receipt_id"] = existing["receipt_id"]
            _fence_lost_worker_runtime(config, state, worker, existing)
            return True
    if task is None or not worker_matches_current_task_generation(worker, task):
        if drain:
            drain["status"] = "consumed"
            drain["resolution"] = "canonical_task_generation_advanced"
        worker["status"] = "superseded"
        worker["lease_fenced_at"] = worker.get("lease_fenced_at") or utc_now()
        finalize_queue_event_record(config, state, worker, "completed")
        return True
    if str(task.get("status") or "") == "done":
        # Normal done has already been offered to the exact-worker classifier.
        # A Human/Ops supersede instead uses the existing governance authority
        # contract. It must release dead attempts too, not only live PIDs.
        decision = active_worker_governance_lease_decision(
            config, worker, task, state=status,
            activity_events=recent_governance_activity_events(config),
        )
        # "preserve" protects a process that may still be running.  The
        # terminal status command can win the canonical race before the
        # supervisor has committed ``runner_finished_at``.  That markerless
        # case is safe only when the resolver has rehydrated this otherwise
        # thin task from its receipt-proven archive and the identity-bound PID
        # is gone; an invalid archive keeps the lease intact.
        marker_confirms_exit = bool(worker.get("runner_finished_at")) and not (
            worker_process_generation_is_current(worker)
        )
        archive_proven_dead_worker = (
            terminal_task_roles_were_archive_proven(thin_task, task)
            and worker_process_is_confirmed_gone(worker)
        )
        if (
            decision.get("action") != "terminate"
            and not marker_confirms_exit
            and not archive_proven_dead_worker
        ):
            return False
        if drain:
            drain["status"] = "consumed"
            drain.setdefault("resolution", "canonical_responsibility_advanced")
        worker["status"] = "superseded"
        worker["lease_fenced_at"] = worker.get("lease_fenced_at") or utc_now()
        finalize_queue_event_record(config, state, worker, "completed")
        return True
    role = (
        "reviewer"
        if str((worker.get("request_snapshot") or {}).get("reason") or "")
        == REASON_REVIEW_READY
        else "owner"
    )
    actor = display_name_for(
        config, str(worker.get("agent_id") or worker.get("provider") or "")
    )
    expected_actor = str(task.get(role) or "")
    if not expected_actor:
        # Missing evidence is not a proven reassignment. Preserve this worker
        # without poisoning unrelated validated cleanup in the same CAS batch.
        return False
    if canonical_agent_name(config, actor).casefold() != canonical_agent_name(config, expected_actor).casefold():
        if drain:
            drain["status"] = "consumed"
            drain.setdefault("resolution", "canonical_responsibility_advanced")
        worker["status"] = "superseded"
        worker["lease_fenced_at"] = worker.get("lease_fenced_at") or utc_now()
        finalize_queue_event_record(config, state, worker, "completed")
        return True
    if task.get("review_decision_intent") not in (None, {}, []):
        # A pending review decision intent has its own typed recovery mechanism
        # (reconcile_review_decision_intent_lease_recovery). Fencing a generic lost
        # lease must not mutate generation, next, or last_update on this task.
        if drain:
            drain["status"] = "consumed"
            drain.setdefault("resolution", "canonical_responsibility_advanced")
        worker["status"] = "superseded"
        worker["lease_fenced_at"] = worker.get("lease_fenced_at") or utc_now()
        finalize_queue_event_record(config, state, worker, "completed")
        return True
    # A reviewer already running at promotion can lose its lease before
    # the planner has observed this head. Hold it before choosing a fallback.
    held = (
        str(task.get("status") or "").strip().lower() == "blocked"
        or _ai_status_module().reviewer_authored_head_hold(task)
    )
    if not held and role == "reviewer":
        conflict = _review_author_conflict(config, task)
        if conflict:
            held = persist_reviewer_authored_head_hold(config, task, conflict)
    receipt = build_lost_lease_receipt(
        config,
        worker,
        task,
        reason_kind=reason_kind,
        reason=reason,
        status="held" if held else "pending",
    )
    if drain:
        receipt["type"] = "worker_promotion_drained"
        receipt["receipt_id"] = "promotion-drain-" + drain["digest"]
        receipt["dedupe_key"] = "promotion-drain:" + drain["digest"]
        receipt["promotion_drain"] = deepcopy(drain)
    persist_worker_recovery_receipt(
        config,
        receipt,
        expected_owner=str(task.get("owner") or ""),
        expected_reviewer=str(task.get("reviewer") or ""),
        expected_status=str(task.get("status") or ""),
        expected_generation=task_generation(task),
    )
    latest = load_status(config)
    latest_task = task_index_from_status(config, latest).get(task_id)
    canonical = (
        _canonical_worker_recovery_receipt(latest, latest_task)
        if latest_task is not None
        else None
    )
    if (
        canonical is None
        or str(canonical.get("receipt_id") or "") != str(receipt.get("receipt_id") or "")
    ):
        # A competing detector may have won the canonical receipt+generation
        # CAS. This lease is stale either way; fence it immediately and let
        # the winning receipt remain the sole recovery authority.
        if drain:
            drain["status"] = "consumed"
            drain.setdefault("resolution", "canonical_responsibility_advanced")
        worker["status"] = "superseded"
        worker["lease_fenced_at"] = worker.get("lease_fenced_at") or utc_now()
        finalize_queue_event_record(config, state, worker, "completed")
        return True
    runtime_drain = state.get("promotion", {}).get("receipts", {}).get(str(worker.get("run_id") or ""))
    if isinstance(runtime_drain, dict):
        runtime_drain["status"] = "consumed"
        runtime_drain["recovery_receipt_id"] = canonical["receipt_id"]
        if not drain:
            runtime_drain["resolution"] = "rejected_unverified_drain_ordinary_recovery"
    _fence_lost_worker_runtime(config, state, worker, canonical)
    write_activity_log(
        config,
        {
            "type": "worker_promotion_drained" if drain else "worker_lost_lease",
            "task_id": task_id,
            "provider": worker.get("provider"),
            "worker_run_id": worker.get("run_id"),
            "queue_event_id": worker.get("queue_event_id"),
            "recovery_receipt_id": canonical.get("receipt_id"),
            "reason_kind": reason_kind,
            "message": reason,
        },
    )
    if str(canonical.get("status") or "") != "pending":
        return True
    return attempt_worker_recovery_reassignment(
        config, state, latest, latest_task, canonical
    ) or True


def review_decision_intent_lease_is_lost(
    config: dict[str, Any],
    state: Mapping[str, Any],
    task: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """Whether the worker that reserved a pending review intent is gone.

    True only once the intent has outlived one full worker-lease window
    *and* no live worker record still holds an unexpired lease on the task.
    Both conditions guard against racing a reservation that is still
    legitimately in flight (for example, mid GitHub I/O) -- the intent's own
    age is checked first because a worker record can be reaped well before
    its lease would nominally expire.
    """

    intent = task.get("review_decision_intent")
    if not isinstance(intent, Mapping):
        return False
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return False
    now_dt = now or datetime.now(timezone.utc)
    created_at = _parse_iso_utc(str(intent.get("created_at") or ""))
    if created_at is None:
        return False
    runtime_settings = worker_runtime_settings(config)
    review_gate = config.get("review_gate")
    bridge_required = not isinstance(review_gate, Mapping) or review_gate.get(
        "github_review_bridge_required", True
    ) is not False
    if bridge_required:
        recovery_delay_seconds = max(
            60, int(runtime_settings.get("worker_lease_seconds", 1800))
        )
    else:
        # Canonical task review mode has no GitHub write that could be
        # partially committed after a process disappears. Retain a bounded
        # heartbeat grace so a just-reserved intent cannot race its worker,
        # but do not strand a known-gone reviewer for the full execution
        # lease window.
        recovery_delay_seconds = max(
            60,
            int(runtime_settings.get("heartbeat_stale_seconds", 300))
            + int(runtime_settings.get("heartbeat_grace_seconds", 60)),
        )
    if now_dt - created_at < timedelta(seconds=recovery_delay_seconds):
        return False
    live_statuses = {"started", "waiting_approval"} | normalized_status_set(
        ready_dispatch_settings(config).get("active_worker_statuses"), []
    )
    for worker in (state.get("workers") or {}).values():
        if not isinstance(worker, Mapping):
            continue
        if str(worker.get("task_id") or "") != task_id:
            continue
        if str(worker.get("status") or "") not in live_statuses:
            continue
        if worker_lease_is_expired(config, dict(worker), now_dt):
            continue
        return False
    return True


def _persist_review_decision_intent_recovery_receipt_locked(
    config: dict[str, Any],
    *,
    task_id: str,
    receipt: Mapping[str, Any],
    expected_generation: int,
    expected_task_digest: str,
) -> bool:
    status = load_status(config)
    task = task_index_from_status(config, status).get(task_id)
    if task is None:
        return False
    intent = task.get("review_decision_intent")
    if (
        not isinstance(intent, Mapping)
        or task_generation(task) != expected_generation
        or review_intent_recovery_task_digest(task) != expected_task_digest
    ):
        return False
    if not review_decision_intent_recovery_is_current(
        receipt,
        task_id=task_id,
        task_generation=expected_generation,
        task_digest=expected_task_digest,
        intent=intent,
    ):
        return False
    existing = task.get(REVIEW_INTENT_RECOVERY_TASK_KEY)
    if isinstance(existing, Mapping) and str(existing.get("receipt_id") or "") == str(
        receipt.get("receipt_id") or ""
    ):
        return True
    # Only the recovery-receipt field changes. Every other field, including
    # ``last_update``, is left untouched: the frozen intent's CAS digest
    # depends on the full task row, and this write must not perturb it.
    task[REVIEW_INTENT_RECOVERY_TASK_KEY] = deepcopy(dict(receipt))
    write_status(config, status, source="supervisor-review-intent-lease-recovery")
    return True


def persist_review_decision_intent_recovery_receipt(
    config: dict[str, Any],
    *,
    task_id: str,
    receipt: Mapping[str, Any],
    expected_generation: int,
    expected_task_digest: str,
) -> bool:
    """Durably mint one lost-lease recovery receipt onto its exact task row."""

    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(status_path, shared=False, nonblocking=False):
        applied = _persist_review_decision_intent_recovery_receipt_locked(
            config,
            task_id=task_id,
            receipt=receipt,
            expected_generation=expected_generation,
            expected_task_digest=expected_task_digest,
        )
    if not applied:
        return False
    write_activity_log(
        config,
        {
            "type": "review_decision_intent_lease_recovery_pending",
            "task_id": task_id,
            "receipt_id": receipt.get("receipt_id"),
            "nonce": receipt.get("nonce"),
            "actor": receipt.get("actor"),
            "command": receipt.get("command"),
            "message": (
                "Supervisor detected a lost worker lease for the pending "
                f"{receipt.get('command')} decision on {task_id}; "
                f"{receipt.get('actor')} may now be redispatched to replay "
                f"nonce {receipt.get('nonce')} exactly."
            ),
        },
    )
    return sync_status_pipeline(config)


def reconcile_review_decision_intent_lease_recovery(
    config: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Mint replay receipts for review decision intents with a lost lease.

    This is the supervisor-owned half of the recovery lane: it never touches
    GitHub, never mutates owner/reviewer/generation, and never edits any
    field the frozen intent's CAS digest depends on. It only records, once
    per lost lease, that the exact original actor may be redispatched to
    replay the exact same nonce -- ``task_execution_dispatch_candidate`` and
    ``evaluate_task_delivery_admission`` are what actually let that one
    redispatch through.
    """

    status = load_status(config)
    changed = False
    for task in status.get("tasks", []) or []:
        if not isinstance(task, dict):
            continue
        intent = task.get("review_decision_intent")
        if not isinstance(intent, Mapping):
            continue
        task_id = str(task.get("id") or "").strip()
        actor = str(intent.get("actor") or "").strip()
        command = str(intent.get("command") or "").strip()
        if not task_id or not actor or command not in {"approve", "reopen"}:
            # operator_accept is a direct local Human/Ops action, never a
            # dispatched worker lane; there is no worker lease to recover.
            continue

        expected_digest = str(intent.get("task_digest") or "").strip()
        current_digest = review_intent_recovery_task_digest(task)
        # The legacy generic worker-recovery collision migration path that
        # used to run here (reconcile_legacy_review_decision_intent_collision)
        # has been retired: no current task row exercises it, and it was a
        # narrow one-time journal replay for a bug class the current
        # review-decision-intent CAS design no longer produces. A digest
        # mismatch is now always treated as a non-recoverable lease -- the
        # supervisor never rewrites a task row to compensate for a stale
        # intent digest.
        if current_digest != expected_digest:
            continue

        if not review_decision_intent_lease_is_lost(config, state, task):
            continue
        generation = task_generation(task)
        digest = review_intent_recovery_task_digest(task)
        existing = task.get(REVIEW_INTENT_RECOVERY_TASK_KEY)
        if review_decision_intent_recovery_is_current(
            existing,
            task_id=task_id,
            task_generation=generation,
            task_digest=digest,
            intent=intent,
        ):
            continue
        receipt = build_review_decision_intent_recovery_receipt(
            task_id=task_id,
            task_generation=generation,
            task_digest=digest,
            intent=intent,
        )
        if persist_review_decision_intent_recovery_receipt(
            config,
            task_id=task_id,
            receipt=receipt,
            expected_generation=generation,
            expected_task_digest=digest,
        ):
            changed = True
            status = load_status(config)
    return changed




def _queue_record_allows_initial_queued_crash_adoption(
    queue_record: Mapping[str, Any],
) -> bool:
    if str(queue_record.get("status") or "").strip() != "queued":
        return False
    if (
        str(queue_record.get("run_id") or "").strip()
        or str(queue_record.get("lease_owner") or "").strip()
    ):
        return False
    for revoked_key in (
        "requeued_at",
        "requeue_reason",
        "retry_parent_run_id",
        "approval_parent_run_id",
        "lease_released_at",
        "lease_expires_at",
        "last_attempt_at",
        "processed_at",
    ):
        if str(queue_record.get(revoked_key) or "").strip():
            return False
    if queue_record.get(RECOVERY_RETRY_LINEAGE_KEY) not in (None, {}, []):
        return False
    if queue_record.get(DISPATCH_RETRY_LINEAGE_KEY) not in (None, {}, []):
        return False
    attempt_count = queue_record.get("attempt_count")
    if isinstance(attempt_count, bool):
        return False
    if attempt_count not in (None, "", 0):
        try:
            if int(attempt_count) > 0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _match_worker_recovery_backfill_candidate(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    generation: int,
    allow_queued_adoption: bool = True,
) -> tuple[tuple[str, str] | None, bool, bool]:
    """Resolve the unique active replacement queue/worker pair under runtime authority."""

    active_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("active_worker_statuses"),
        ["running", "waiting_approval"],
    )
    workers_map = (
        state.get("workers") if isinstance(state.get("workers"), Mapping) else {}
    )
    queue_events_map = (
        (state.get("queue") or {}).get("events")
        if isinstance(state.get("queue"), Mapping)
        else {}
    )
    started_matches: list[tuple[str, str]] = []
    queued_active_matches: list[tuple[str, str]] = []
    now = datetime.now(timezone.utc)
    if isinstance(workers_map, Mapping) and isinstance(queue_events_map, Mapping):
        for raw_event_id, queue_record in queue_events_map.items():
            event_id = str(raw_event_id or "").strip()
            if not event_id or not isinstance(queue_record, Mapping):
                continue
            record_receipt_id = str(
                queue_record.get("recovery_receipt_id") or ""
            ).strip()
            if record_receipt_id and record_receipt_id != receipt_id:
                continue
            intent_ok, intent_receipt_id = validated_queue_intent_binding(
                queue_record,
                event_id=event_id,
                task_id=task_id,
                task_generation=generation,
            )
            if not intent_ok or intent_receipt_id != receipt_id:
                continue

            def _worker_matches(expected_run_id: str, candidate: Mapping[str, Any]) -> bool:
                if (
                    str(candidate.get("run_id") or "").strip() != expected_run_id
                    or str(candidate.get("queue_event_id") or "").strip() != event_id
                    or str(candidate.get("status") or "").strip() not in active_statuses
                    or str(candidate.get("recovery_receipt_id") or "").strip() != receipt_id
                    or str(candidate.get("task_id") or "").strip() != task_id
                    or _strict_positive_int(candidate.get("task_generation")) != generation
                ):
                    return False
                if "lease_expires_at" in candidate and candidate.get("lease_expires_at") is not None:
                    w_exp = _parse_iso_utc(str(candidate.get("lease_expires_at") or ""))
                    if (
                        w_exp is None
                        or now > w_exp
                        or worker_lease_is_expired(config, dict(candidate), now)
                    ):
                        return False
                elif worker_lease_is_expired(config, dict(candidate), now):
                    return False
                nested_ok, _ = validated_worker_nested_bindings(
                    candidate,
                    event_id=event_id,
                    task_id=task_id,
                    task_generation=generation,
                )
                return nested_ok

            queue_status = str(queue_record.get("status") or "").strip()
            queue_run_id = str(queue_record.get("run_id") or "").strip()
            lease_owner = str(queue_record.get("lease_owner") or "").strip()
            if queue_status in {"started", "waiting_approval"}:
                if not queue_run_id or lease_owner != queue_run_id:
                    continue
                q_exp = _parse_iso_utc(str(queue_record.get("lease_expires_at") or ""))
                if q_exp is None or now > q_exp:
                    continue
                worker = workers_map.get(queue_run_id)
                if not isinstance(worker, Mapping) or not _worker_matches(queue_run_id, worker):
                    continue
                started_matches.append((event_id, queue_run_id))
            elif (
                allow_queued_adoption
                and _queue_record_allows_initial_queued_crash_adoption(queue_record)
            ):
                event_workers = [
                    (str(raw_run_id or "").strip(), worker)
                    for raw_run_id, worker in workers_map.items()
                    if isinstance(worker, Mapping)
                    and str(worker.get("queue_event_id") or "").strip() == event_id
                ]
                if len(event_workers) != 1:
                    continue
                raw_run_id, worker = event_workers[0]
                if not raw_run_id or not _worker_matches(raw_run_id, worker):
                    continue
                queued_active_matches.append((event_id, raw_run_id))
    if started_matches:
        if len(started_matches) == 1:
            return started_matches[0], False, True
        return None, True, True
    if queued_active_matches:
        if len(queued_active_matches) == 1:
            return queued_active_matches[0], False, False
        return None, True, False
    return None, False, False


def reconcile_pending_worker_recoveries(
    config: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Adopt and retry canonical recovery receipts on every boot/poll cycle."""

    status = load_status(config)
    changed = False
    if status.get("status_activity_outbox") not in (None, {}, []):
        # Recovery receipts in held/reassigned/materialized states do not enter
        # the pending reassignment helper. Drain their interrupted canonical
        # activity transaction here so every receipt status is restart-safe.
        sync_status_pipeline(config)
        status = load_status(config)
        if status.get("status_activity_outbox") not in (None, {}, []):
            return False
        changed = True
    limit = int(
        worker_reassignment_settings(config).get("max_reassignments_per_cycle", 4)
        or 4
    )
    attempted = 0
    pending_materializations: list[_WorkerRecoveryMaterialization] = []
    materialized_task_ids: list[str] = []
    for task in status.get("tasks", []) or []:
        if not isinstance(task, dict):
            continue
        if task.get("review_decision_intent") not in (None, {}, []):
            continue
        receipt = _canonical_worker_recovery_receipt(status, task)
        if receipt is None:
            continue
        changed = _adopt_worker_recovery_receipt(state, receipt) or changed
        if (
            str(receipt.get("status") or "") == "pending"
            and worker_recovery_responsibility_is_obsolete(config, task, receipt)
        ):
            if resolve_obsolete_worker_recovery_receipt(
                config,
                receipt_id=str(receipt.get("receipt_id") or ""),
                task_id=str(task.get("id") or ""),
            ):
                runtime_receipts = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
                if isinstance(runtime_receipts, dict):
                    runtime_receipts.pop(str(receipt.get("receipt_id") or ""), None)
                changed = True
                status = load_status(config)
            continue
        if task_has_active_worker_recovery(task) and receipt.get("recovery_role") == "reviewer":
            conflict = _review_author_conflict(config, task)
            if conflict:
                if not persist_reviewer_authored_head_hold(config, task, conflict):
                    continue
                status = load_status(config)
                task = task_index_from_status(config, status).get(task["id"])
                receipt = _canonical_worker_recovery_receipt(status, task) if task else None
                changed = True
                if not receipt:
                    continue
                _adopt_worker_recovery_receipt(state, receipt)
        if receipt.get("status") == "held":
            # Also settle a pre-promotion pending lease after a restart.
            worker = (state.get("workers") or {}).get(receipt.get("worker_run_id"))
            if (
                isinstance(worker, dict) and worker.get("status") == "recovery_pending"
                and worker.get("lost_lease_receipt_id") == receipt["receipt_id"]
            ):
                _fence_lost_worker_runtime(config, state, worker, receipt)
                changed = True
            continue
        if str(receipt.get("status") or "") == "reassigned":
            receipt_id = str(receipt.get("receipt_id") or "")
            task_id = str(task.get("id") or "")
            generation = task_generation(task)
            if not _worker_recovery_pointer_matches_replacement_generation(
                task, generation
            ):
                continue
            matched_replacement, ambiguous_replacement, matched_from_started = (
                _match_worker_recovery_backfill_candidate(
                    config,
                    state,
                    receipt_id=receipt_id,
                    task_id=task_id,
                    generation=generation,
                )
            )
            if matched_replacement is not None:
                matched_event_id, matched_run_id = matched_replacement
                pending_materializations.append(
                    _WorkerRecoveryMaterialization(
                        receipt_id=receipt_id,
                        task_id=task_id,
                        expected_generation=generation,
                        queue_event_id=matched_event_id,
                        worker_run_id=matched_run_id,
                        require_started_binding=matched_from_started,
                    )
                )
                materialized_task_ids.append(task_id)
                continue
            if ambiguous_replacement:
                continue

            replacement_records: list[tuple[str, dict[str, Any]]] = []
            for raw_event_id, raw_record in (
                (state.get("queue") or {}).get("events") or {}
            ).items():
                norm_raw_event_id = str(raw_event_id or "").strip()
                if not norm_raw_event_id or not isinstance(raw_record, dict):
                    continue
                intent_ok, intent_receipt = validated_queue_intent_binding(
                    raw_record,
                    event_id=norm_raw_event_id,
                    task_id=task_id,
                    task_generation=generation,
                )
                if intent_ok and intent_receipt == receipt_id:
                    replacement_records.append((norm_raw_event_id, raw_record))

            # Do not count this receipt's own reservation against the lane
            # whose health/capacity we are re-evaluating.
            retry_state = deepcopy(state)
            retry_queue = (retry_state.get("queue") or {}).get("events") or {}
            if isinstance(retry_queue, dict):
                for event_id, _record in replacement_records:
                    retry_queue.pop(event_id, None)
            replacement = receipt.get("replacement")
            replacement = replacement if isinstance(replacement, Mapping) else {}
            role = str(receipt.get("recovery_role") or "owner")
            replacement_target = str(
                replacement.get("agent")
                or (
                    replacement.get("reviewer")
                    if role == "reviewer"
                    else replacement.get("owner")
                )
                or ""
            )
            replacement_has_capacity = bool(
                replacement_target
                and _worker_recovery_candidate_has_capacity(
                    config,
                    retry_state,
                    status,
                    task,
                    owner=str(replacement.get("owner") or task.get("owner") or ""),
                    reviewer=str(
                        replacement.get("reviewer") or task.get("reviewer") or ""
                    ),
                    target_agent=replacement_target,
                )
            )
            alternate_pair = (
                None
                if replacement_has_capacity
                else worker_recovery_assignment_pair(
                    config, retry_state, status, task, receipt
                )
            )
            current_pair = (
                str(replacement.get("owner") or ""),
                str(replacement.get("reviewer") or ""),
            )
            if (
                alternate_pair is not None
                and alternate_pair != current_pair
                and attempted < limit
            ):
                reason = (
                    f"replacement lane {replacement_target or '(unknown)'} lost "
                    "dispatch health or capacity before worker materialization"
                )
                if rearm_worker_recovery_receipt(
                    config,
                    receipt_id=receipt_id,
                    task_id=task_id,
                    task_generation=generation,
                    reason=reason,
                ):
                    for _event_id, record in replacement_records:
                        record["status"] = "completed"
                        record["processed_at"] = utc_now()
                        record["skip_reason"] = (
                            "worker_recovery_replacement_superseded"
                        )
                        record["recovery_status"] = "superseded"
                    status = load_status(config)
                    refreshed_task = task_index_from_status(config, status).get(task_id)
                    refreshed = (
                        _canonical_worker_recovery_receipt(status, refreshed_task)
                        if refreshed_task is not None
                        else None
                    )
                    if refreshed_task is not None and refreshed is not None:
                        attempted += 1
                        changed = (
                            attempt_worker_recovery_reassignment(
                                config,
                                state,
                                status,
                                refreshed_task,
                                refreshed,
                            )
                            or changed
                        )
                    changed = True
                    status = load_status(config)
                    continue

            # If the replacement lane is viable again, retry the exact durable
            # runtime intent and reserve it from the typed recovery path. This
            # preserves the receipt and replacement generation; it never asks
            # a generic assignment lane to mutate canonical authority.
            if replacement_has_capacity:
                for _event_id, record in replacement_records:
                    if str(record.get("status") or "") != "queued":
                        _reset_queue_record_for_redispatch(
                            record,
                            reason=(
                                "lost-lease replacement did not materialize; "
                                "retrying exact durable intent"
                            ),
                        )
                        changed = True
                changed = (
                    reserve_worker_recovery_replacement(
                        config,
                        state,
                        status,
                        task,
                        receipt,
                    )
                    or changed
                )
        if str(receipt.get("status") or "") != "pending" or attempted >= limit:
            continue
        attempted += 1
        changed = (
            attempt_worker_recovery_reassignment(
                config, state, status, task, receipt
            )
            or changed
        )
        if changed:
            status = load_status(config)
    if pending_materializations:
        deferred_materializations = _DEFERRED_WORKER_RECOVERY_MATERIALIZATIONS.get()
        if deferred_materializations is not None:
            existing_by_key = {
                (item.receipt_id, item.queue_event_id, item.worker_run_id): idx
                for idx, item in enumerate(deferred_materializations)
            }
            for item in pending_materializations:
                key = (item.receipt_id, item.queue_event_id, item.worker_run_id)
                existing_idx = existing_by_key.get(key)
                if existing_idx is None:
                    existing_by_key[key] = len(deferred_materializations)
                    deferred_materializations.append(item)
                elif item.require_started_binding and not deferred_materializations[existing_idx].require_started_binding:
                    deferred_materializations[existing_idx] = item
        elif _commit_worker_recovery_materializations(
            config, pending_materializations, sync_projection=True
        ):
            status = load_status(config)
            refreshed_index = task_index_from_status(config, status)
            for task_id in materialized_task_ids:
                refreshed_task = refreshed_index.get(task_id)
                refreshed = (
                    _canonical_worker_recovery_receipt(status, refreshed_task)
                    if refreshed_task is not None
                    else None
                )
                if refreshed is not None and str(refreshed.get("status") or "") == "materialized":
                    _adopt_worker_recovery_receipt(state, refreshed)
            changed = True
    changed = (
        reconcile_pending_dispatched_task_starts(config, state, status=status)
        or changed
    )
    return changed


def _collect_pending_dispatched_task_starts(
    config: dict[str, Any],
    state: Mapping[str, Any],
    status: Mapping[str, Any],
) -> list[tuple[dict[str, Any], str | None, str | None]]:
    """Return active started leases whose canonical todo->in_progress start is missing."""

    workers = state.get("workers")
    queue_events_map = (state.get("queue") or {}).get("events") if isinstance(state.get("queue"), Mapping) else None
    if not isinstance(workers, Mapping) or not isinstance(queue_events_map, Mapping):
        return []
    now = datetime.now(timezone.utc)
    tasks = task_index_from_status(config, status)
    attempted_in_cycle = _CYCLE_ATTEMPTED_DISPATCH_EVENT_IDS.get() or set()
    candidates_by_task: dict[str, list[tuple[dict[str, Any], str | None, str | None]]] = {}

    for raw_event_id, record in queue_events_map.items():
        event_id = str(raw_event_id or "").strip()
        if not event_id or event_id in attempted_in_cycle or not isinstance(record, Mapping):
            continue
        if str(record.get("status") or "").strip() not in {"started", "waiting_approval"}:
            continue
        run_id = str(record.get("run_id") or "").strip()
        lease_owner = str(record.get("lease_owner") or "").strip()
        if not run_id or lease_owner != run_id:
            continue
        q_lease_expires_at = _parse_iso_utc(str(record.get("lease_expires_at") or ""))
        if q_lease_expires_at is None or now > q_lease_expires_at:
            continue
        intent = record.get("intent")
        if not isinstance(intent, Mapping):
            continue
        reason = str(intent.get("reason") or "").strip()
        action = DISPATCH_STATUS_ACTIONS.get(reason)
        if action is None:
            continue
        task_id = str(intent.get("task_id") or "").strip()
        if not task_id:
            continue

        task = tasks.get(task_id)
        if not isinstance(task, Mapping) or task.get("review_decision_intent") not in (None, {}, []):
            continue
        _command_name, eligible_statuses = action
        if str(task.get("status") or "").strip().lower() not in eligible_statuses:
            continue
        current_generation = task_generation(dict(task))
        if current_generation <= 0:
            continue
        expected_owner = str(task.get("owner") or "").strip()
        if not expected_owner:
            continue
        intent_ok, intent_receipt_id = validated_queue_intent_binding(
            record,
            event_id=event_id,
            task_id=task_id,
            task_generation=current_generation,
        )
        if not intent_ok:
            continue
        intent_target = str(
            intent.get("target_display_name")
            or display_name_for(config, str(intent.get("target_agent") or ""))
        ).strip()
        if intent_target != expected_owner:
            continue

        worker = workers.get(run_id)
        if not isinstance(worker, Mapping):
            continue
        if str(worker.get("run_id") or "").strip() != run_id:
            continue
        if str(worker.get("queue_event_id") or "").strip() != event_id:
            continue
        if str(worker.get("task_id") or "").strip() != task_id:
            continue
        if str(worker.get("status") or "").strip() not in {"running", "waiting_approval"}:
            continue
        worker_generation = _strict_positive_int(worker.get("task_generation"))
        if worker_generation != current_generation:
            continue
        w_lease_expires_at = _parse_iso_utc(str(worker.get("lease_expires_at") or ""))
        if (
            w_lease_expires_at is None
            or now > w_lease_expires_at
            or worker_lease_is_expired(config, dict(worker), now)
        ):
            continue
        if not pid_is_alive(worker.get("pid")):
            continue
        if (
            worker.get("pid_start_ticks") is not None
            or worker.get("process_generation")
        ) and not worker_process_generation_is_current(worker):
            continue
        worker_actor = display_name_for(
            config,
            str(worker.get("logical_agent_id") or worker.get("agent_id") or ""),
        ).strip()
        if worker_actor != expected_owner:
            continue
        nested_ok, nested_worker_receipt_id = validated_worker_nested_bindings(
            worker,
            event_id=event_id,
            task_id=task_id,
            task_generation=current_generation,
        )
        if not nested_ok:
            continue
        req_snap = worker.get("request_snapshot")
        req_snap_map = req_snap if isinstance(req_snap, Mapping) else {}
        req_meta = req_snap_map.get("metadata") if isinstance(req_snap_map.get("metadata"), Mapping) else {}
        workspace_path = str(
            worker.get("workspace_path")
            or req_meta.get("workspace_path")
            or ""
        ).strip()
        if not workspace_path:
            continue

        worker_receipt_id = str(worker.get("recovery_receipt_id") or "").strip()
        record_receipt_id = str(record.get("recovery_receipt_id") or "").strip()
        any_runtime_receipt = any(
            (intent_receipt_id, worker_receipt_id, nested_worker_receipt_id, record_receipt_id)
        )
        canonical_receipt = _canonical_worker_recovery_receipt(status, task)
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
            continue
        if any_runtime_receipt or canonical_receipt is not None:
            if not isinstance(canonical_receipt, Mapping):
                continue
            receipt_id = str(canonical_receipt.get("receipt_id") or "").strip()
            receipt_status = str(canonical_receipt.get("status") or "").strip()
            if not receipt_id:
                continue
            if receipt_status in {"held", "resolved"}:
                fence_gen = _strict_positive_int(canonical_receipt.get("fence_generation"))
                if any_runtime_receipt or fence_gen is None or fence_gen > current_generation:
                    continue
            elif receipt_status == "materialized":
                replacement = canonical_receipt.get("replacement")
                if not isinstance(replacement, Mapping):
                    continue
                replacement_generation = _strict_positive_int(
                    replacement.get("task_generation")
                )
                if replacement_generation is None:
                    continue
                pointer = task.get(WORKER_RECOVERY_TASK_KEY)
                if (
                    isinstance(pointer, Mapping)
                    and pointer.get("replacement_generation") is not None
                    and _strict_positive_int(pointer.get("replacement_generation"))
                    != replacement_generation
                ):
                    continue
                if replacement_generation != current_generation:
                    if any_runtime_receipt or not (
                        1 <= replacement_generation < current_generation
                    ):
                        continue
                else:
                    if intent_receipt_id != receipt_id or worker_receipt_id != receipt_id:
                        continue
                    if nested_worker_receipt_id and nested_worker_receipt_id != receipt_id:
                        continue
                    if record_receipt_id and record_receipt_id != receipt_id:
                        continue
                    if str(replacement.get("queue_event_id") or "").strip() != event_id:
                        continue
                    replacement_run_id = str(replacement.get("worker_run_id") or "").strip()
                    if not worker_run_matches_recovery_replacement(
                        state,
                        receipt_id=receipt_id,
                        task_id=task_id,
                        task_generation=current_generation,
                        queue_event_id=event_id,
                        replacement_run_id=replacement_run_id,
                        candidate_run_id=run_id,
                    ):
                        continue
            else:
                continue

        event_payload = dict(intent)
        event_payload.setdefault("event_id", event_id)
        candidates_by_task.setdefault(task_id, []).append(
            (event_payload, run_id, workspace_path)
        )

    pending: list[tuple[dict[str, Any], str | None, str | None]] = []
    for entries in candidates_by_task.values():
        if len(entries) == 1:
            pending.append(entries[0])
    pending.sort(key=lambda item: queue_event_sort_key(item[0]))
    return pending


def reconcile_pending_dispatched_task_starts(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    status: Mapping[str, Any] | None = None,
) -> bool:
    """Replay missing todo->in_progress starts for live, exact-authority leases."""

    canonical_status = load_status(config) if status is None else status
    pending = _collect_pending_dispatched_task_starts(config, state, canonical_status)
    if not pending:
        return False
    deferred = _DEFERRED_DISPATCH_STATUS_SYNCS.get()
    if deferred is not None:
        existing_pairs = {
            (str(ev.get("event_id") or ""), str(rid or ""))
            for ev, rid, _ws in deferred
        }
        for entry in pending:
            key = (str(entry[0].get("event_id") or ""), str(entry[1] or ""))
            if key not in existing_pairs:
                deferred.append(entry)
                existing_pairs.add(key)
        return False
    return bool(sync_dispatched_task_status_batch(config, pending))


def _prepare_worker_terminal_outcome_locked(
    config: dict[str, Any],
    worker: dict[str, Any],
    *,
    reason: str,
    blocker_kind: str,
    activity_type: str,
) -> dict[str, Any] | None:
    """Move an open task to its one durable, operator-actionable outcome."""

    if not config.get("paths", {}).get("status_file"):
        return None
    task_id = str(worker.get("task_id") or "").strip()
    run_id = str(worker.get("run_id") or "").strip()
    provider = str(worker.get("provider") or worker.get("agent_id") or "").strip()
    if not task_id or not run_id or not provider:
        return None

    status = load_status(config)
    pending_outbox = status.get("status_activity_outbox")
    if _validated_status_activity_outbox_events(pending_outbox) is None:
        return None
    task = task_index_from_status(config, status).get(task_id)
    if not task:
        return None
    previous_status = str(task.get("status") or "").strip().lower()
    settings = ready_dispatch_settings(config)
    open_statuses = (
        normalized_status_set(settings.get("owned_statuses"), ["todo", "in_progress"])
        | normalized_status_set(settings.get("review_statuses"), ["review"])
        | normalized_status_set(settings.get("finalize_statuses"), ["review_approved"])
    )
    if previous_status not in open_statuses:
        return None

    dispatch_reason = str((worker.get("request_snapshot") or {}).get("reason") or "").strip()
    expected_actor = str(
        task.get("reviewer")
        if dispatch_reason == REASON_REVIEW_READY or previous_status == "review"
        else task.get("owner")
        or ""
    ).strip()
    worker_actor = display_name_for(
        config,
        str(worker.get("agent_id") or worker.get("provider") or ""),
    ).strip()
    if expected_actor and worker_actor and worker_actor != expected_actor:
        return None

    if any(
        str(blocker.get("task_id") or "") == task_id
        and str(blocker.get("status") or "") == "open"
        and str(blocker.get("blocker_kind") or "") == blocker_kind
        for blocker in (status.get("blockers") or [])
    ):
        return None

    timestamp = utc_now()
    waiting_for = expected_actor or worker_actor or provider
    message = (
        f"Supervisor recorded terminal worker outcome for task={task_id}, "
        f"run={run_id}, provider={provider}: {reason} Retry budget was exhausted "
        f"or the request could not be reconstructed; task moved from "
        f"{previous_status} to blocked. Confirm the failure, then reopen or "
        f"reassign through scripts/ai-status.sh."
    )
    event = {
        "event_id": f"supervisor-{blocker_kind}-"
        + hashlib.sha256(
            f"{task_id}\0{run_id}\0{provider}\0{reason}".encode("utf-8")
        ).hexdigest(),
        "ts": timestamp,
        "agent": "Orchestrator",
        "type": activity_type,
        "task_id": task_id,
        "target_agent": waiting_for,
        "provider": provider,
        "worker_run_id": run_id,
        "reason": reason,
        "outcome": "terminal_failure",
        "previous_status": previous_status,
        "message": message,
    }
    composed_outbox = _compose_status_activity_outbox(pending_outbox, event)
    if composed_outbox is None:
        return None
    try:
        task["status"] = rewrite_task_machine.transition(
            previous_status,
            rewrite_task_machine.TaskAction.BLOCK.value,
        ).value
    except rewrite_task_machine.TransitionError:
        return None
    task["waiting_for"] = waiting_for
    task["last_update"] = timestamp
    task["next"] = message
    status.setdefault("blockers", []).append(
        {
            "task_id": task_id,
            "owner": str(task.get("owner") or worker_actor or provider),
            "waiting_for": waiting_for,
            "message": message,
            "status": "open",
            "created_at": timestamp,
            "blocker_kind": blocker_kind,
            "previous_status": previous_status,
            "provider": provider,
            "worker_run_id": run_id,
            "failure_reason": reason,
            "dispatch_reason": dispatch_reason or None,
        }
    )
    status["status_activity_outbox"] = composed_outbox
    write_status(config, status, source="supervisor-worker-terminal-outcome")
    return event


def record_worker_terminal_outcome(
    config: dict[str, Any],
    worker: dict[str, Any],
    *,
    reason: str,
    blocker_kind: str,
    activity_type: str,
) -> dict[str, Any] | None:
    """Persist and publish one terminal worker outcome through task authority."""

    if not config.get("paths", {}).get("status_file"):
        return None
    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        event = _prepare_worker_terminal_outcome_locked(
            config,
            worker,
            reason=reason,
            blocker_kind=blocker_kind,
            activity_type=activity_type,
        )
    if event is None:
        return None
    sync_status_pipeline(config)
    write_activity_log(
        config,
        {
            "type": activity_type,
            "provider": event["provider"],
            "task_id": event["task_id"],
            "message": event["message"],
            "worker_run_id": event["worker_run_id"],
            "reason": event["reason"],
            "outcome": event["outcome"],
            "previous_status": event["previous_status"],
        },
    )
    return event


def record_retry_exhausted_worker_terminal_outcome(
    config: dict[str, Any],
    worker: dict[str, Any],
    *,
    reason: str,
) -> dict[str, Any] | None:
    """Stop a transient delivery loop once its configured retry budget is spent."""

    return record_worker_terminal_outcome(
        config,
        worker,
        reason=reason,
        blocker_kind="worker_retry_exhausted",
        activity_type="task_worker_retry_exhausted_blocked",
    )


def reconcile_runtime_on_boot(config: dict[str, Any], state: dict[str, Any]) -> bool:
    if state.get("promotion") and state["promotion"].get("phase") not in {"ready", "rolled_back"}:
        return False
    # Account topology is V2 configuration, not runtime state to migrate.
    # Starting from a persisted V2 cache therefore needs no account rewrite.
    changed = False
    now = datetime.now(timezone.utc)
    active_statuses = {str(value) for value in ready_dispatch_settings(config).get("active_worker_statuses", [])}
    redispatch_statuses = redispatch_candidate_statuses(config)
    counts = {
        "marker_updates": 0,
        "lease_refreshes": 0,
        "missing_process_workers_reconciled": 0,
        "missing_process_workers_reassigned": 0,
        "missing_process_recoveries_pending": 0,
        "missing_process_tasks_held": 0,
        "missing_process_workers_superseded": 0,
        "expired_lease_workers_reconciled": 0,
        "expired_lease_workers_reassigned": 0,
        "expired_lease_recoveries_pending": 0,
        "expired_lease_tasks_held": 0,
        "expired_lease_workers_superseded": 0,
        "started_queue_records_requeued": 0,
        "started_queue_records_failed": 0,
        "stale_queue_records_completed": 0,
    }
    try:
        status_snapshot = load_status(config)
        task_map = task_index_from_status(config, status_snapshot)
    except KeyError:
        status_snapshot = {}
        task_map = {}
    governance_activity_events = recent_governance_activity_events(config)
    workers = state.setdefault("workers", {})

    for run_id, worker in list(workers.items()):
        if promotion_state.valid_promotion_drain(state, worker) and not pid_is_alive(worker.get("pid")):
            changed = recover_lost_worker_lease(config, state, worker, reason_kind="promotion_drained", reason="Planned runtime promotion drain.", status=status_snapshot) or changed
            continue
        if worker.get("status") not in active_statuses:
            continue
        marker_changed = update_worker_runtime_markers(worker)
        if marker_changed:
            counts["marker_updates"] += 1
            changed = True
        alive = pid_is_alive(worker.get("pid"))
        missing_process = worker.get("status") in {"running", "stalled"} and not alive
        expired_lease = alive and worker_lease_is_expired(config, worker, now)
        if (
            alive
            and not expired_lease
            and worker.get("last_heartbeat_at")
            and worker_lease_can_renew(config, worker, now)
        ):
            refresh_worker_lease(config, worker, now)
            counts["lease_refreshes"] += 1
            if worker.get("queue_event_id"):
                record = queue_status(state, worker["queue_event_id"])
                record["lease_owner"] = worker.get("run_id")
                record["lease_expires_at"] = queue_lease_expiry(config, now)
            changed = True
            continue
        if not missing_process and not expired_lease:
            continue
        if alive and not terminate_worker_pid(worker.get("pid")):
            # The post-lock confirmer owns the signal path. Do not classify the
            # still-live worker as terminal during this admission transaction.
            continue
        boot_reason_kind = (
            "worker_lease_expired"
            if expired_lease
            else "worker_process_missing"
        )
        reaped_failure_reason = (
            record_delivery_health_for_reaped_worker(config, state, worker)
            if missing_process or expired_lease
            else None
        )
        reason = reaped_failure_reason or (
            "Worker lease expired during supervisor boot reconciliation."
            if expired_lease
            else "Worker process missing during supervisor boot reconciliation."
        )
        task = task_map.get(str(worker.get("task_id") or ""))
        # A supervisor restart can observe the owner process only after it has
        # successfully handed the task to review.  This is the same condition
        # handled in the ordinary polling path: the dead PID is historical,
        # not a lost lease.  Re-check it here before creating a recovery
        # receipt, otherwise every restart briefly fences an already-valid
        # handoff and wastes a recovery cycle.
        if missing_process and worker_completed_after_responsibility_transition(
            config, worker, task, activity_events=governance_activity_events
        ):
            complete_worker_after_responsibility_transition(
                config,
                state,
                worker,
                message=(
                    "Worker runner succeeded and canonical task responsibility "
                    "already advanced to its successor lane during supervisor "
                    "boot reconciliation."
                ),
                last_event_at=worker.get("runner_finished_at"),
            )
            changed = True
            continue
        handoff_status = canonical_worker_terminal_status(
            config,
            worker,
            task,
            activity_events=governance_activity_events,
        )
        if handoff_status is not None:
            if _revalidate_and_commit_worker_terminal_status(
                config,
                state,
                worker,
                task_map=task_map,
                expected_status=handoff_status,
                last_event_at=worker.get("runner_finished_at"),
                governance_activity_events=governance_activity_events,
                message=(
                    "Owner worker reached canonical task outcome "
                    f"{handoff_status} during supervisor boot reconciliation."
                ),
            ):
                changed = True
                continue

        if recover_lost_worker_lease(
            config,
            state,
            worker,
            reason_kind=boot_reason_kind,
            reason=reason,
            status=status_snapshot,
        ):
            count_lost_worker_recovery_outcome(
                counts,
                state,
                worker,
                reason_kind=boot_reason_kind,
            )
            changed = True
        continue

    queue_records = state.setdefault("queue", {}).setdefault("events", {})
    queued_events = queue_events(state)
    for event in queued_events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            continue
        record = queue_records.get(event_id)
        if not isinstance(record, dict):
            continue
        if str(record.get("status") or "") not in {"started", "stalled"}:
            continue
        related_active = [
            worker
            for worker in workers.values()
            if worker.get("queue_event_id") == event_id and worker.get("status") in active_statuses
        ]
        if related_active:
            continue
        skip_message = stale_dispatch_skip_message(config, event, task_map)
        if skip_message:
            record["status"] = "completed"
            record["processed_at"] = utc_now()
            record["skip_reason"] = "stale_dispatch_event"
            record["requeue_reason"] = "started event became stale while supervisor was offline"
            counts["stale_queue_records_completed"] += 1
            changed = True
            continue
        task_status = str(task_map.get(str(event.get("task_id") or ""), {}).get("status") or "").lower()
        if task_status in redispatch_statuses:
            _reset_queue_record_for_redispatch(
                record,
                reason="started queue record had no active worker during supervisor boot reconciliation",
            )
            counts["started_queue_records_requeued"] += 1
        else:
            record["status"] = "failed"
            record["processed_at"] = utc_now()
            record["error"] = "Started queue record had no active worker and task is no longer redispatchable."
            counts["started_queue_records_failed"] += 1
        changed = True
    changed = reconcile_pending_worker_recoveries(config, state) or changed
    changed = (
        reconcile_review_decision_intent_lease_recovery(config, state) or changed
    )
    corrective_counts = {
        key: value
        for key, value in counts.items()
        if key not in {"marker_updates", "lease_refreshes"}
    }
    record_worker_runtime_measurement(
        config,
        state,
        "boot_reconciliation",
        counts,
        emit_activity=bool(positive_runtime_counts(corrective_counts)),
    )
    return changed





def redispatch_candidate_statuses(config: dict[str, Any]) -> set[str]:
    settings = ready_dispatch_settings(config)
    statuses = set(str(value).lower() for value in settings.get("review_statuses", []))
    statuses.update(str(value).lower() for value in settings.get("finalize_statuses", []))
    statuses.update(str(value).lower() for value in settings.get("owned_statuses", []))
    return statuses


def task_resolver_for_config(
    config: dict[str, Any],
    task_lookup: TaskResolver | dict[str, dict[str, Any]],
) -> TaskResolver:
    if isinstance(task_lookup, TaskResolver):
        return task_lookup
    # The archive is presentation/audit evidence only.  Scheduler dependency
    # decisions receive compact terminal facts through task_index_from_status.
    return TaskResolver(task_lookup, allow_archive_lookup=False)


def _task_resolver(task_lookup: TaskResolver | dict[str, dict[str, Any]]) -> TaskResolver:
    if isinstance(task_lookup, TaskResolver):
        return task_lookup
    return TaskResolver(task_lookup, allow_archive_lookup=False)


def dependencies_satisfied(task: dict[str, Any], task_lookup: TaskResolver | dict[str, dict[str, Any]], done_statuses: set[str]) -> bool:
    resolver = _task_resolver(task_lookup)
    for dep_id in task.get("depends_on", []) or []:
        if not dependency_satisfied_for(task, str(dep_id), resolver, done_statuses):
            return False
    return True


def task_dependency_signature(task: dict[str, Any], task_lookup: TaskResolver | dict[str, dict[str, Any]]) -> str:
    resolver = _task_resolver(task_lookup)
    parts: list[str] = []
    for dep_id in task.get("depends_on", []) or []:
        dependency_id = str(dep_id)
        track = dependency_track_for(task, dependency_id) or "invalid"
        dependency = resolver.get(dependency_id)
        status = (
            completion_track_status(dependency, track)
            if track in {"functional", "hosted"}
            else resolver.dependency_status(dependency_id)
        )
        parts.append(f"{dependency_id}[{track}]:{status}")
    return "|".join(parts)


def active_worker_indexes(state: dict[str, Any], active_statuses: set[str]) -> tuple[set[str], set[tuple[str, str]]]:
    agents: set[str] = set()
    task_agents: set[tuple[str, str]] = set()
    for worker in state.get("workers", {}).values():
        if worker.get("status") not in active_statuses:
            continue
        agent_id = str(worker.get("agent_id") or "")
        task_id = str(worker.get("task_id") or "")
        if agent_id:
            agents.add(agent_id)
        if task_id and agent_id:
            task_agents.add((task_id, agent_id))
    return agents, task_agents


def outstanding_delivery_indexes(
    config: dict[str, Any],
    state: dict[str, Any],
    events: list[dict[str, Any]] | None = None,
    task_map: dict[str, dict[str, Any]] | None = None,
    *,
    status: Mapping[str, Any] | None = None,
    exclude_event_ids: set[str] | None = None,
) -> tuple[set[str], set[tuple[str, str]], set[str]]:
    agents: set[str] = set()
    task_agents: set[tuple[str, str]] = set()
    event_keys: set[str] = set()
    queue_records = state.get("queue", {}).get("events", {})
    queued_events = queue_events(state) if events is None else events
    inconsistent_event_ids = (
        exclude_event_ids
        if exclude_event_ids is not None
        else _proven_inconsistent_recovery_queue_rows(
            config,
            state,
            queued_events,
            task_map=task_map,
            status=status,
        )[0]
    )
    for event in queued_events:
        event_id = event.get("event_id")
        if not event_id:
            continue
        if str(event_id).strip() in inconsistent_event_ids:
            continue
        record = queue_records.get(event_id, {})
        if str(record.get("status") or "") in {"completed", "failed"}:
            continue
        if task_map is not None and stale_dispatch_skip_message(config, event, task_map):
            continue
        event_key = str(event.get("event_key") or "")
        if event_key:
            event_keys.add(event_key)
        agent_id = str(event.get("target_agent") or "")
        task_id = str(event.get("task_id") or "")
        if agent_id:
            agents.add(agent_id)
        if task_id and agent_id:
            task_agents.add((task_id, agent_id))
    return agents, task_agents, event_keys


def finalize_queue_event_record(config: dict[str, Any], state: dict[str, Any], worker: dict[str, Any], status: str, error: str | None = None) -> None:
    queue_event_id = worker.get("queue_event_id")
    if not queue_event_id:
        return
    active_statuses = {str(value) for value in ready_dispatch_settings(config).get("active_worker_statuses", [])}
    for item in state.get("workers", {}).values():
        if item.get("run_id") == worker.get("run_id"):
            continue
        if item.get("queue_event_id") == queue_event_id and item.get("status") in active_statuses:
            return
    record = queue_status(state, queue_event_id)
    record["status"] = status
    record["processed_at"] = utc_now()
    record["lease_released_at"] = record["processed_at"]
    event_key = str(record.get("event_key") or "")
    if event_key:
        state.setdefault("seen_event_keys", {})[event_key] = record["processed_at"]
    if worker.get("run_id"):
        record["lease_owner"] = worker.get("run_id")
    if error:
        record["error"] = error


def _recovery_retry_parent_from_stale_workers(
    event: Mapping[str, Any],
    record: Mapping[str, Any],
    related_worker_items: list[tuple[str, dict[str, Any]]],
) -> tuple[str, dict[str, Any]] | None:
    """Return the unique recovery retry-parent worker to preserve across stale retry requeue."""
    event_id = str(event.get("event_id") or "").strip()
    raw_event_meta = event.get("metadata")
    if raw_event_meta is not None and not isinstance(raw_event_meta, Mapping):
        return None
    event_meta = raw_event_meta if isinstance(raw_event_meta, Mapping) else {}
    top_receipt = str(event.get("recovery_receipt_id") or "").strip()
    meta_receipt = str(event_meta.get("recovery_receipt_id") or "").strip()
    if top_receipt and meta_receipt and top_receipt != meta_receipt:
        return None
    event_receipt_id = top_receipt or meta_receipt
    if not event_id or not event_receipt_id:
        return None
    record_receipt_id = str(record.get("recovery_receipt_id") or "").strip()
    if record_receipt_id and record_receipt_id != event_receipt_id:
        return None
    event_task_id = str(event.get("task_id") or "").strip()
    event_task_gen = _strict_positive_int(event.get("task_generation"))
    if not event_task_id or event_task_gen is None:
        return None
    for raw_qid in (
        event.get("queue_event_id"),
        event_meta.get("event_id"),
        event_meta.get("queue_event_id"),
    ):
        qid = str(raw_qid or "").strip()
        if qid and qid != event_id:
            return None
    meta_task_id = str(event_meta.get("task_id") or "").strip()
    if meta_task_id and meta_task_id != event_task_id:
        return None
    if (
        event_meta.get("task_generation") is not None
        and _strict_positive_int(event_meta.get("task_generation")) != event_task_gen
    ):
        return None
    if isinstance(record.get("intent"), Mapping):
        intent_ok, intent_receipt = validated_queue_intent_binding(
            record,
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
        )
        if not intent_ok or intent_receipt != event_receipt_id:
            return None
    record_run_id = str(record.get("run_id") or "").strip()
    record_lease_owner = str(record.get("lease_owner") or "").strip()
    if record_run_id and record_lease_owner and record_run_id != record_lease_owner:
        return None
    expected_run_id = record_run_id or record_lease_owner
    matches: list[tuple[str, dict[str, Any]]] = []
    for run_id, worker in related_worker_items:
        norm_run_id = str(run_id or "").strip()
        if not norm_run_id or str(worker.get("run_id") or "").strip() != norm_run_id:
            continue
        if expected_run_id and norm_run_id != expected_run_id:
            continue
        if (
            str(worker.get("task_id") or "").strip() != event_task_id
            or _strict_positive_int(worker.get("task_generation")) != event_task_gen
            or str(worker.get("queue_event_id") or "").strip() != event_id
            or str(worker.get("recovery_receipt_id") or "").strip() != event_receipt_id
        ):
            continue
        nested_ok, _ = validated_worker_nested_bindings(
            worker,
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
        )
        if not nested_ok:
            continue
        matches.append((norm_run_id, worker))
    if len(matches) == 1:
        return matches[0]
    return None


def _dispatch_retry_parent_from_stale_workers(
    event: Mapping[str, Any],
    record: Mapping[str, Any],
    related_worker_items: list[tuple[str, dict[str, Any]]],
) -> tuple[str, dict[str, Any]] | None:
    """Return the unique non-recovery retry-parent worker to preserve across stale retry requeue."""
    event_id = str(event.get("event_id") or "").strip()
    raw_event_meta = event.get("metadata")
    if raw_event_meta is not None and not isinstance(raw_event_meta, Mapping):
        return None
    event_meta = raw_event_meta if isinstance(raw_event_meta, Mapping) else {}
    if (
        str(event.get("recovery_receipt_id") or "").strip()
        or str(event_meta.get("recovery_receipt_id") or "").strip()
        or str(record.get("recovery_receipt_id") or "").strip()
    ):
        return None
    event_task_id = str(event.get("task_id") or "").strip()
    event_task_gen = _strict_positive_int(event.get("task_generation"))
    if not event_id or not event_task_id or event_task_gen is None:
        return None
    for raw_qid in (
        event.get("queue_event_id"),
        event_meta.get("event_id"),
        event_meta.get("queue_event_id"),
    ):
        qid = str(raw_qid or "").strip()
        if qid and qid != event_id:
            return None
    meta_task_id = str(event_meta.get("task_id") or "").strip()
    if meta_task_id and meta_task_id != event_task_id:
        return None
    if (
        event_meta.get("task_generation") is not None
        and _strict_positive_int(event_meta.get("task_generation")) != event_task_gen
    ):
        return None
    if isinstance(record.get("intent"), Mapping):
        intent_ok, intent_receipt = validated_queue_intent_binding(
            record,
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
        )
        if not intent_ok or intent_receipt != "":
            return None
    record_run_id = str(record.get("run_id") or "").strip()
    record_lease_owner = str(record.get("lease_owner") or "").strip()
    if record_run_id and record_lease_owner and record_run_id != record_lease_owner:
        return None
    expected_run_id = record_run_id or record_lease_owner
    matches: list[tuple[str, dict[str, Any]]] = []
    for run_id, worker in related_worker_items:
        norm_run_id = str(run_id or "").strip()
        if not norm_run_id or str(worker.get("run_id") or "").strip() != norm_run_id:
            continue
        if expected_run_id and norm_run_id != expected_run_id:
            continue
        if (
            str(worker.get("task_id") or "").strip() != event_task_id
            or _strict_positive_int(worker.get("task_generation")) != event_task_gen
            or str(worker.get("queue_event_id") or "").strip() != event_id
            or str(worker.get("recovery_receipt_id") or "").strip() != ""
        ):
            continue
        nested_ok, nested_rcpt = validated_worker_nested_bindings(
            worker,
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
        )
        if not nested_ok or nested_rcpt != "":
            continue
        matches.append((norm_run_id, worker))
    if len(matches) == 1:
        return matches[0]
    return None


def _validated_failed_retry_event_context(
    event: Mapping[str, Any],
    record: Mapping[str, Any],
    related_worker_items: list[tuple[str, dict[str, Any]]],
) -> tuple[str, str, int, str, str, str] | None:
    """Validate common failed-worker requeue bindings and return (event_id, task_id, gen, expected_run_id, existing_parent, event_receipt_id)."""
    if str(record.get("lost_lease_receipt_id") or "").strip():
        return None
    event_id = str(event.get("event_id") or "").strip()
    raw_event_meta = event.get("metadata")
    if raw_event_meta is not None and not isinstance(raw_event_meta, Mapping):
        return None
    event_meta = raw_event_meta if isinstance(raw_event_meta, Mapping) else {}
    top_receipt = str(event.get("recovery_receipt_id") or "").strip()
    meta_receipt = str(event_meta.get("recovery_receipt_id") or "").strip()
    if top_receipt and meta_receipt and top_receipt != meta_receipt:
        return None
    event_receipt_id = top_receipt or meta_receipt
    event_task_id = str(event.get("task_id") or "").strip()
    event_task_gen = _strict_positive_int(event.get("task_generation"))
    if not event_id or not event_task_id or event_task_gen is None:
        return None
    for raw_qid in (
        event.get("queue_event_id"),
        event_meta.get("event_id"),
        event_meta.get("queue_event_id"),
    ):
        qid = str(raw_qid or "").strip()
        if qid and qid != event_id:
            return None
    meta_task_id = str(event_meta.get("task_id") or "").strip()
    if meta_task_id and meta_task_id != event_task_id:
        return None
    if (
        event_meta.get("task_generation") is not None
        and _strict_positive_int(event_meta.get("task_generation")) != event_task_gen
    ):
        return None
    record_run_id = str(record.get("run_id") or "").strip()
    record_lease_owner = str(record.get("lease_owner") or "").strip()
    if record_run_id and record_lease_owner and record_run_id != record_lease_owner:
        return None
    expected_run_id = record_run_id or record_lease_owner
    if not expected_run_id:
        return None
    if any(
        str(w.get("status") or "").strip().lower() in {"recovery_pending", "superseded"}
        for _, w in related_worker_items
    ):
        return None
    retry_parent = str(record.get("retry_parent_run_id") or "").strip()
    approval_parent = str(record.get("approval_parent_run_id") or "").strip()
    if retry_parent and approval_parent and retry_parent != approval_parent:
        return None
    return (
        event_id,
        event_task_id,
        event_task_gen,
        expected_run_id,
        retry_parent or approval_parent,
        event_receipt_id,
    )


def _recovery_retry_parent_from_failed_workers(
    event: Mapping[str, Any],
    record: Mapping[str, Any],
    related_worker_items: list[tuple[str, dict[str, Any]]],
    state: Mapping[str, Any],
) -> tuple[str, dict[str, Any] | None] | None:
    """Return the proven failed recovery worker (or evicted run_id) to preserve across requeue."""
    if record.get(DISPATCH_RETRY_LINEAGE_KEY) is not None:
        return None
    ctx = _validated_failed_retry_event_context(event, record, related_worker_items)
    if ctx is None:
        return None
    (
        event_id,
        event_task_id,
        event_task_gen,
        expected_run_id,
        existing_queue_parent,
        event_receipt_id,
    ) = ctx
    if not event_receipt_id:
        return None
    record_receipt_id = str(record.get("recovery_receipt_id") or "").strip()
    if record_receipt_id and record_receipt_id != event_receipt_id:
        return None
    if isinstance(record.get("intent"), Mapping):
        intent_ok, intent_receipt = validated_queue_intent_binding(
            record,
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
        )
        if not intent_ok or intent_receipt != event_receipt_id:
            return None

    parsed_lineage: dict[str, Any] | None = None
    raw_lineage = record.get(RECOVERY_RETRY_LINEAGE_KEY)
    if raw_lineage is not None:
        if not isinstance(raw_lineage, Mapping):
            return None
        lineage_root = str(raw_lineage.get("root_run_id") or "").strip()
        lineage_ok, parsed_lineage = validated_recovery_retry_lineage(
            record,
            receipt_id=event_receipt_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
            queue_event_id=event_id,
            replacement_run_id=lineage_root,
        )
        if not lineage_ok or parsed_lineage is None:
            return None
        if (
            parsed_lineage["latest_status"] != "started"
            or parsed_lineage["latest_run_id"] != expected_run_id
            or existing_queue_parent != parsed_lineage["latest_parent_run_id"]
        ):
            return None

    workers_map = state.get("workers") if isinstance(state.get("workers"), Mapping) else {}
    matches = [
        (str(run_id or "").strip(), worker)
        for run_id, worker in related_worker_items
        if str(run_id or "").strip() == expected_run_id
        and str(worker.get("run_id") or "").strip() == expected_run_id
    ]
    if len(matches) > 1:
        return None

    def _lineage_present_ancestors_ok(pl: Mapping[str, Any]) -> bool:
        root_id = pl["root_run_id"]
        if root_id != expected_run_id:
            root_w = workers_map.get(root_id)
            if root_w is not None and not _worker_matches_retry_ancestor(
                root_w,
                run_id=root_id,
                receipt_id=event_receipt_id,
                task_id=event_task_id,
                task_generation=event_task_gen,
                queue_event_id=event_id,
                require_empty_parent=True,
            ):
                return False
        latest_parent = pl["latest_parent_run_id"]
        if latest_parent:
            lp_w = workers_map.get(latest_parent)
            if lp_w is not None and not _worker_matches_retry_ancestor(
                lp_w,
                run_id=latest_parent,
                receipt_id=event_receipt_id,
                task_id=event_task_id,
                task_generation=event_task_gen,
                queue_event_id=event_id,
                require_empty_parent=(latest_parent == root_id),
            ):
                return False
        return True

    if len(matches) == 1:
        _, worker = matches[0]
        if str(worker.get("status") or "").strip().lower() != "failed":
            return None
        if (
            str(worker.get("task_id") or "").strip() != event_task_id
            or _strict_positive_int(worker.get("task_generation")) != event_task_gen
            or str(worker.get("queue_event_id") or "").strip() != event_id
            or str(worker.get("recovery_receipt_id") or "").strip() != event_receipt_id
        ):
            return None
        nested_ok, nested_rcpt = validated_worker_nested_bindings(
            worker,
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
        )
        if not nested_ok or (nested_rcpt and nested_rcpt != event_receipt_id):
            return None
        worker_reason = _validated_recovery_worker_reason(record, worker)
        if not worker_reason:
            return None
        worker_parent = str(worker.get("parent_run_id") or "").strip()
        if parsed_lineage is not None:
            if (
                worker_parent != parsed_lineage["latest_parent_run_id"]
                or worker_reason != parsed_lineage["root_reason"]
                or not _lineage_present_ancestors_ok(parsed_lineage)
            ):
                return None
        else:
            if worker_parent != existing_queue_parent:
                return None
            if worker_parent and _trace_unrecorded_recovery_chain_to_root(
                workers_map,
                start_run_id=worker_parent,
                receipt_id=event_receipt_id,
                task_id=event_task_id,
                task_generation=event_task_gen,
                queue_event_id=event_id,
                expected_reason=worker_reason,
            ) is None:
                return None
        return (expected_run_id, worker)

    if workers_map.get(expected_run_id) is not None or parsed_lineage is None:
        return None
    if not _lineage_present_ancestors_ok(parsed_lineage):
        return None
    return (expected_run_id, None)


def _dispatch_retry_parent_from_failed_workers(
    event: Mapping[str, Any],
    record: Mapping[str, Any],
    related_worker_items: list[tuple[str, dict[str, Any]]],
    state: Mapping[str, Any],
) -> tuple[str, dict[str, Any] | None] | None:
    """Return the proven failed non-recovery worker (or evicted run_id) to preserve across requeue."""
    if (
        record.get(RECOVERY_RETRY_LINEAGE_KEY) is not None
        or str(record.get("recovery_receipt_id") or "").strip()
    ):
        return None
    ctx = _validated_failed_retry_event_context(event, record, related_worker_items)
    if ctx is None:
        return None
    (
        event_id,
        event_task_id,
        event_task_gen,
        expected_run_id,
        existing_queue_parent,
        event_receipt_id,
    ) = ctx
    if event_receipt_id:
        return None
    if isinstance(record.get("intent"), Mapping):
        intent_ok, intent_receipt = validated_queue_intent_binding(
            record,
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
        )
        if not intent_ok or intent_receipt != "":
            return None

    parsed_lineage: dict[str, Any] | None = None
    if record.get(DISPATCH_RETRY_LINEAGE_KEY) is not None:
        lineage_ok, parsed_lineage = validated_dispatch_retry_lineage(
            record,
            task_id=event_task_id,
            task_generation=event_task_gen,
            queue_event_id=event_id,
        )
        if not lineage_ok or parsed_lineage is None:
            return None
        if (
            parsed_lineage["latest_status"] != "started"
            or parsed_lineage["latest_run_id"] != expected_run_id
            or existing_queue_parent != parsed_lineage["latest_parent_run_id"]
        ):
            return None

    workers_map = state.get("workers") if isinstance(state.get("workers"), Mapping) else {}
    matches = [
        (str(run_id or "").strip(), worker)
        for run_id, worker in related_worker_items
        if str(run_id or "").strip() == expected_run_id
        and str(worker.get("run_id") or "").strip() == expected_run_id
    ]
    if len(matches) > 1:
        return None

    def _lineage_present_ancestors_ok(pl: Mapping[str, Any]) -> bool:
        root_id = pl["root_run_id"]
        if root_id != expected_run_id:
            root_w = workers_map.get(root_id)
            if root_w is not None and not _worker_matches_non_recovery_retry_ancestor(
                root_w,
                run_id=root_id,
                task_id=event_task_id,
                task_generation=event_task_gen,
                queue_event_id=event_id,
                expected_reason=pl["root_reason"],
                require_empty_parent=True,
            ):
                return False
        latest_parent = pl["latest_parent_run_id"]
        if latest_parent:
            lp_w = workers_map.get(latest_parent)
            if lp_w is not None and not _worker_matches_non_recovery_retry_ancestor(
                lp_w,
                run_id=latest_parent,
                task_id=event_task_id,
                task_generation=event_task_gen,
                queue_event_id=event_id,
                expected_reason=pl["root_reason"],
                require_empty_parent=(latest_parent == root_id),
            ):
                return False
        return True

    if len(matches) == 1:
        _, worker = matches[0]
        if str(worker.get("status") or "").strip().lower() != "failed":
            return None
        if (
            str(worker.get("task_id") or "").strip() != event_task_id
            or _strict_positive_int(worker.get("task_generation")) != event_task_gen
            or str(worker.get("queue_event_id") or "").strip() != event_id
            or str(worker.get("recovery_receipt_id") or "").strip() != ""
        ):
            return None
        nested_ok, nested_rcpt = validated_worker_nested_bindings(
            worker,
            event_id=event_id,
            task_id=event_task_id,
            task_generation=event_task_gen,
        )
        if not nested_ok or nested_rcpt != "":
            return None
        worker_reason = _validated_recovery_worker_reason(record, worker)
        if not worker_reason:
            return None
        worker_parent = str(worker.get("parent_run_id") or "").strip()
        if parsed_lineage is not None:
            if (
                worker_parent != parsed_lineage["latest_parent_run_id"]
                or worker_reason != parsed_lineage["root_reason"]
                or not _lineage_present_ancestors_ok(parsed_lineage)
            ):
                return None
        else:
            if worker_parent != existing_queue_parent:
                return None
            if worker_parent and _trace_unrecorded_dispatch_chain_to_root(
                workers_map,
                start_run_id=worker_parent,
                task_id=event_task_id,
                task_generation=event_task_gen,
                queue_event_id=event_id,
                expected_reason=worker_reason,
            ) is None:
                return None
        return (expected_run_id, worker)

    if workers_map.get(expected_run_id) is not None or parsed_lineage is None:
        return None
    if not _lineage_present_ancestors_ok(parsed_lineage):
        return None
    return (expected_run_id, None)


def _apply_failed_retry_requeue(
    config: dict[str, Any],
    state: dict[str, Any],
    event_id: str,
    record: dict[str, Any],
    parent_pair: tuple[str, dict[str, Any] | None],
    *,
    is_recovery: bool,
) -> bool:
    """Promote a proven failed worker into retry_queued and bind queue retry lineage."""
    parent_run_id, worker = parent_pair
    if worker is not None:
        prev_status = worker.get("status")
        worker["status"] = "retry_queued"
        ok = (
            record_recovery_retry_lineage_requeue(state, record, worker)
            if is_recovery
            else record_dispatch_retry_lineage_requeue(state, record, worker)
        )
        if not ok:
            worker["status"] = prev_status
            return False
        worker["last_event_at"] = utc_now()
        write_activity_log(
            config,
            {
                "type": "worker_retry_queued",
                "provider": worker.get("provider"),
                "task_id": worker.get("task_id"),
                "worker_run_id": worker.get("run_id"),
                "queue_event_id": event_id,
                "message": (
                    "Returned failed recovery worker to the durable queue while preserving retry lineage."
                    if is_recovery
                    else "Returned failed dispatch worker to the durable queue while preserving retry lineage."
                ),
            },
        )
    else:
        ok = (
            mark_recovery_retry_lineage_requeued_from_started(
                state, record, run_id=parent_run_id
            )
            if is_recovery
            else mark_dispatch_retry_lineage_requeued_from_started(
                state, record, run_id=parent_run_id
            )
        )
        if not ok:
            return False
    record.pop("run_id", None)
    record.pop("lease_owner", None)
    record.pop("lease_acquired_at", None)
    record.pop("lease_expires_at", None)
    record.pop("approval_parent_run_id", None)
    record["retry_parent_run_id"] = parent_run_id
    if is_recovery and worker is not None and not str(record.get("recovery_receipt_id") or "").strip():
        record["recovery_receipt_id"] = str(
            worker.get("recovery_receipt_id") or ""
        ).strip()
    return True


def reconcile_queue_intents(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Reconcile leases against intents held in the same runtime snapshot.

    A queued intent without a worker is normal: it is the durable work waiting
    for delivery.  The retired JSONL queue treated that condition as an orphan
    after a timer and could delete it independently of the runtime-state CAS.
    """

    events = queue_events(state)
    task_map = task_index_from_status(config, load_status(config))
    active_statuses = {str(value) for value in ready_dispatch_settings(config).get("active_worker_statuses", [])}
    redispatch_statuses = redispatch_candidate_statuses(config)
    queue_records = state.setdefault("queue", {}).setdefault("events", {})
    workers = state.setdefault("workers", {})
    changed = False
    now = datetime.now(timezone.utc)

    workers_by_event: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for run_id, worker in workers.items():
        if isinstance(worker, Mapping):
            qid = str(worker.get("queue_event_id") or "").strip()
            if qid:
                workers_by_event.setdefault(qid, []).append((run_id, worker))

    for event in events:
        event_id = event.get("event_id")
        if not event_id:
            continue

        record = queue_records.get(event_id, {})
        record_status = str(record.get("status") or "")
        related_worker_items = workers_by_event.get(event_id, [])
        related_workers = [worker for _, worker in related_worker_items]

        # Fast path for completed records without related workers
        if record_status in {"completed", "done"} and not related_worker_items:
            continue

        has_active_worker = any(worker.get("status") in active_statuses for worker in related_workers)

        # ``retry_backoff`` is a scheduler hold, not a live process.  When its
        # process is gone, release only the lease; preserve the exact intent so
        # a later delivery uses the same generation-bound work item.
        stale_retry_workers = (
            record_status in {"started", "retry_backoff"}
            and bool(related_worker_items)
            and all(
                str(worker.get("status") or "") == "retry_backoff"
                and (
                    ((next_retry_at := _parse_iso_utc(worker.get("next_retry_at"))) is not None and next_retry_at <= now)
                    or worker.get("runner_finished_at") is not None
                )
                and not worker_process_generation_is_current(worker)
                for _, worker in related_worker_items
            )
        )
        if stale_retry_workers:
            recovery_parent = _recovery_retry_parent_from_stale_workers(
                event, record, related_worker_items
            )
            dispatch_parent: tuple[str, dict[str, Any]] | None = None
            if recovery_parent is None and (
                DISPATCH_RETRY_LINEAGE_KEY in record
                or str(record.get("retry_parent_run_id") or "").strip()
                or str(record.get("approval_parent_run_id") or "").strip()
            ):
                dispatch_parent = _dispatch_retry_parent_from_stale_workers(
                    event, record, related_worker_items
                )
            preserved_parent = recovery_parent or dispatch_parent
            preserved_parent_run_id = (
                preserved_parent[0] if preserved_parent is not None else ""
            )
            for run_id, worker in related_worker_items:
                if (
                    preserved_parent is not None
                    and str(run_id or "").strip() == preserved_parent_run_id
                ):
                    worker["status"] = "retry_queued"
                    worker["last_event_at"] = utc_now()
                    write_activity_log(
                        config,
                        {
                            "type": "worker_retry_queued",
                            "provider": worker.get("provider"),
                            "task_id": worker.get("task_id"),
                            "worker_run_id": worker.get("run_id"),
                            "queue_event_id": event_id,
                            "message": (
                                "Returned overdue recovery retry-backoff worker to the "
                                "durable queue while preserving retry lineage."
                                if recovery_parent is not None
                                else "Returned overdue dispatch retry-backoff worker to the "
                                "durable queue while preserving retry lineage."
                            ),
                        },
                    )
                    continue
                workers.pop(run_id, None)
                write_activity_log(
                    config,
                    {
                        "type": "worker_reaped",
                        "provider": worker.get("provider"),
                        "task_id": worker.get("task_id"),
                        "worker_run_id": worker.get("run_id"),
                        "queue_event_id": event_id,
                        "message": (
                            "Dropped an overdue retry-backoff worker whose "
                            "recorded process generation is absent."
                        ),
                    },
                )
            record["status"] = "queued"
            record.pop("processed_at", None)
            record.pop("error", None)
            record.pop("lease_owner", None)
            record.pop("lease_acquired_at", None)
            record.pop("lease_expires_at", None)
            if recovery_parent is not None:
                record.pop("run_id", None)
                record.pop("approval_parent_run_id", None)
                record["retry_parent_run_id"] = preserved_parent_run_id
                if not str(record.get("recovery_receipt_id") or "").strip():
                    record["recovery_receipt_id"] = str(
                        recovery_parent[1].get("recovery_receipt_id") or ""
                    ).strip()
                record_recovery_retry_lineage_requeue(
                    state, record, recovery_parent[1]
                )
            elif dispatch_parent is not None:
                record.pop("run_id", None)
                record.pop("approval_parent_run_id", None)
                record["retry_parent_run_id"] = preserved_parent_run_id
                record_dispatch_retry_lineage_requeue(
                    state, record, dispatch_parent[1]
                )
            changed = True
            continue

        skip_message = stale_dispatch_skip_message(config, event, task_map)
        current_task = task_map.get(str(event.get("task_id") or ""))
        current_status = str(current_task.get("status") or "").lower() if current_task else ""

        if (
            skip_message
            and not has_active_worker
            and record_status not in {"completed", "done"}
        ):
            completed = queue_status(state, event_id)
            if (
                record_status == "failed"
                and str(event.get("reason") or "").strip() == REASON_OWNED_READY
                and current_status == "in_progress"
                and isinstance(current_task, Mapping)
                and _strict_positive_int(event.get("task_generation"))
                == task_generation(dict(current_task))
            ):
                failed_recovery_parent = _recovery_retry_parent_from_failed_workers(
                    event, completed, related_worker_items, state
                )
                if failed_recovery_parent is not None:
                    _apply_failed_retry_requeue(
                        config,
                        state,
                        event_id,
                        completed,
                        failed_recovery_parent,
                        is_recovery=True,
                    )
            completed["status"] = "completed"
            completed["processed_at"] = completed.get("processed_at") or utc_now()
            completed["skip_reason"] = "stale_dispatch_event"
            changed = True
            continue

        if not related_workers and record_status in {"started", "waiting_approval", "retry_backoff", "stalled"}:
            record["status"] = "queued"
            record.pop("processed_at", None)
            record.pop("error", None)
            changed = True
            continue

        if (
            record_status == "failed"
            and not has_active_worker
            and current_status in redispatch_statuses
            and not str(record.get("lost_lease_receipt_id") or "").strip()
        ):
            failed_recovery_parent = _recovery_retry_parent_from_failed_workers(
                event, record, related_worker_items, state
            )
            failed_dispatch_parent: tuple[str, dict[str, Any] | None] | None = None
            if failed_recovery_parent is None and (
                DISPATCH_RETRY_LINEAGE_KEY in record
                or str(record.get("retry_parent_run_id") or "").strip()
                or str(record.get("approval_parent_run_id") or "").strip()
            ):
                failed_dispatch_parent = _dispatch_retry_parent_from_failed_workers(
                    event, record, related_worker_items, state
                )
            if failed_recovery_parent is not None:
                _apply_failed_retry_requeue(
                    config,
                    state,
                    event_id,
                    record,
                    failed_recovery_parent,
                    is_recovery=True,
                )
            elif failed_dispatch_parent is not None:
                _apply_failed_retry_requeue(
                    config,
                    state,
                    event_id,
                    record,
                    failed_dispatch_parent,
                    is_recovery=False,
                )
            record["status"] = "queued"
            record.pop("processed_at", None)
            record.pop("error", None)
            changed = True
            continue

    return changed


def task_index_from_status(config: dict[str, Any], status: dict[str, Any]) -> dict[str, dict[str, Any]]:
    schema = config.get("schema", {})
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    tasks = {
        str(task.get(task_id_field)): task
        for task in status.get(tasks_path, [])
        if task.get(task_id_field)
    }
    terminal_facts = status.get("terminal_facts")
    if terminal_facts is None:
        terminal_facts = {}
    if not isinstance(terminal_facts, dict):
        raise RuntimeError("canonical terminal_facts must be an object")
    for raw_task_id, raw_fact in terminal_facts.items():
        task_id = str(raw_task_id or "").strip()
        if task_id in tasks:
            # A terminal row stays active only while the archive outbox is
            # recovering.  The row remains the current lifecycle record until
            # that transaction removes it.
            continue
        if not isinstance(raw_fact, dict):
            raise RuntimeError(f"canonical terminal fact is invalid: {task_id}")
        if (
            raw_fact.get("status") != "done"
            or str(raw_fact.get("terminal_outcome") or "")
            not in {"completed", "superseded"}
            or not isinstance(raw_fact.get("generation"), int)
            or int(raw_fact["generation"]) < 1
        ):
            raise RuntimeError(f"canonical terminal fact is invalid: {task_id}")
        terminal_task = {
            "id": task_id,
            "status": "done",
            "terminal_outcome": raw_fact["terminal_outcome"],
            "generation": raw_fact["generation"],
        }
        tracks = compact_completion_tracks(raw_fact.get("completion_tracks"))
        if tracks:
            terminal_task["completion_tracks"] = tracks
        tasks[task_id] = terminal_task
    return tasks


def current_dispatch_event_key(
    config: dict[str, Any],
    event: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    *,
    activity_events: list[dict[str, Any]] | None = None,
) -> str | None:
    reason = str(event.get("reason") or "")
    if not is_execution_dispatch_reason(reason):
        return None

    task_id = str(event.get("task_id") or "")
    task = task_map.get(task_id)
    if not task:
        return None

    target_agent = str(event.get("target_display_name") or display_name_for(config, str(event.get("target_agent") or "")))
    resolver = task_resolver_for_config(config, task_map)
    candidate = task_execution_dispatch_candidate(
        config,
        task,
        target_agent,
        resolver,
    )
    if candidate is None or candidate[0] != reason:
        return None

    return str(
        build_dispatch_event(
            task,
            target_agent,
            reason,
            resolver,
            activity_events=activity_events,
            config=config,
        ).get("key")
        or ""
    )


def task_execution_dispatch_candidate(
    config: dict[str, Any],
    task: dict[str, Any],
    agent_name: str,
    task_resolver: TaskResolver | dict[str, dict[str, Any]],
    *,
    settings: dict[str, Any] | None = None,
) -> tuple[str, int] | None:
    """Return the canonical execution reason and priority for one assignment.

    Dispatch and diagnostics must use the same lifecycle ladder. A second,
    status-only copy previously let control paths disagree about whether a task
    could actually be queued.
    """

    if _ai_status_module().reviewer_authored_head_hold(task):
        return None
    if task_has_pending_worker_recovery(task):
        # The receipt transaction already fenced the lost generation.  Do not
        # let the ordinary planner redispatch the incumbent while fallback
        # eligibility/capacity is still unresolved.
        return None
    if is_operator_exact_head_acceptance(task):
        # Human/Ops exact-head acceptance is consumed by serialized
        # integration. It is not an owner-closeout job, so dispatching a
        # worker here only creates a futile finalize/recovery loop.
        return None
    raw_requeue = task.get(REVIEW_REQUEUE_INTENT_KEY)
    requeue_record = task_review_requeue_record(task)
    if raw_requeue is not None and requeue_record is None:
        # A malformed canonical outbox row must never degrade into an ordinary
        # in-progress poll that can bypass its idempotency contract.
        return None
    if task.get("review_decision_intent") not in (None, {}, []):
        # A crash between canonical reservation and GitHub/finalize leaves a
        # durable mutation fence. No owner/reviewer worker may race that exact
        # decision; only the same ai-status command may replay its nonce. The
        # one narrow exception is a supervisor-minted lost-lease recovery
        # receipt that proves the original reserving worker's lease is gone:
        # it lets the exact original actor fall through to the ordinary
        # reason computation below, bound to the same nonce/command/message/
        # generation. Any other agent, or a stale receipt, still hits this
        # unconditional fence.
        if not review_decision_intent_replay_eligible(config, task, agent_name):
            return None
    dispatch_settings = settings or ready_dispatch_settings(config)
    review_statuses = normalized_status_set(
        dispatch_settings.get("review_statuses"),
        ["review"],
    )
    finalize_statuses = normalized_status_set(
        dispatch_settings.get("finalize_statuses"),
        ["review_approved"],
    )
    dependency_done_statuses = normalized_status_set(
        dispatch_settings.get("dependency_done_statuses"),
        ["done"],
    )
    schema = config.get("schema", {})
    owner_field = schema.get("assignee_field", "owner")
    reviewer_field = schema.get("reviewer_field", "reviewer")
    task_status = str(task.get("status") or "").lower()
    canonical_status = (
        "review"
        if task_status in review_statuses
        else "review_approved"
        if task_status in finalize_statuses
        else task_status
    )
    decision = rewrite_task_machine.dispatch_reason(
        canonical_status,
        is_owner=task.get(owner_field) == agent_name,
        is_reviewer=task.get(reviewer_field) == agent_name,
        deps_satisfied=dependencies_satisfied(
            task,
            task_resolver,
            dependency_done_statuses,
        ),
    )
    if decision is None:
        return None
    if (
        decision is rewrite_task_machine.DispatchReason.OWNED_FINALIZE
        and is_non_default_repository_finalization_pending(config, task)
    ):
        # Approval and cron integration are separate transactions. Closeout
        # starts only after the canonical integrator records this exact landing.
        # Consume the same predicate evaluate_task_delivery_admission uses so
        # planning, runtime reservation, and this freshness/candidate path
        # cannot disagree about whether a receipt is required (any repository,
        # Pantheon included, with a live review_binding stays gated until its
        # exact receipt lands; a row with no PR delivery in flight is unaffected).
        return None
    if (
        decision is rewrite_task_machine.DispatchReason.REVIEW_READY
        and not rewrite_task_machine.delivery_binding_is_current(task)
    ):
        # A reviewer must receive one frozen PR/artifact contract.  A missing
        # binding is a canonical recovery problem, not a reason to start a
        # worker that cannot complete the review.
        return None
    reasons = {
        rewrite_task_machine.DispatchReason.REVIEW_READY: REASON_REVIEW_READY,
        rewrite_task_machine.DispatchReason.OWNED_FINALIZE: REASON_OWNED_FINALIZE,
        rewrite_task_machine.DispatchReason.OWNED_IN_PROGRESS: REASON_OWNED_IN_PROGRESS,
        rewrite_task_machine.DispatchReason.OWNED_READY: REASON_OWNED_READY,
    }
    return reasons[decision], decision.value




def recent_task_failure_counts(
    config: dict[str, Any],
    *,
    window_seconds: int,
    tail_bytes: int = 524288,
) -> dict[str, int]:
    """Count ``worker_failed`` activity-log events per task within the last
    ``window_seconds``, from a bounded read of the tail of the log.

    The activity log is append-only, periodically rotated, and can grow into
    the tens of MB -- nothing else in the supervisor reads it back, by
    design.  This reads only the last ``tail_bytes`` (default 512KiB, tens of
    thousands of events at typical entry sizes -- comfortably more than an
    hour of fleet activity) rather than the whole file, and holds no
    cross-cycle offset, so it is naturally correct across rotation: every
    call re-reads fresh from the current end of file instead of trusting a
    stored position that rotation could invalidate.
    """

    path_str = (config.get("paths") or {}).get("activity_log")
    if not path_str:
        return {}
    path = Path(path_str)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - tail_bytes))
            raw = handle.read()
    except OSError:
        return {}
    lines = raw.decode("utf-8", errors="ignore").splitlines()
    if size > tail_bytes and lines:
        lines = lines[1:]  # first line may have been cut mid-record

    cutoff = _parse_iso_utc(utc_now())
    counts: dict[str, int] = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") != "worker_failed":
            continue
        task_id = str(entry.get("task_id") or "").strip()
        if not task_id:
            continue
        observed_at = _parse_iso_utc(str(entry.get("ts") or ""))
        if cutoff is not None and observed_at is not None:
            if (cutoff - observed_at).total_seconds() > window_seconds:
                continue
        counts[task_id] = counts.get(task_id, 0) + 1
    return counts


def recent_governance_activity_events(
    config: dict[str, Any],
    *,
    tail_bytes: int = 2 * 1024 * 1024,
) -> list[dict[str, Any]]:
    """Read the bounded tail of the existing activity log for exact bindings."""

    path_str = (config.get("paths") or {}).get("activity_log")
    if not path_str:
        return []
    path = Path(path_str)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - tail_bytes))
            raw = handle.read()
    except OSError:
        return []
    lines = raw.decode("utf-8", errors="ignore").splitlines()
    if size > tail_bytes and lines:
        lines = lines[1:]
    events: list[dict[str, Any]] = []
    for line in lines:
        try:
            event = json.loads(line.strip())
        except (TypeError, json.JSONDecodeError):
            continue
        if (
            isinstance(event, dict)
            and str(event.get("type") or "") in GOVERNANCE_LIFECYCLE_EVENT_TYPES
        ):
            events.append(event)
    return events


def agent_dispatch_loads(
    config: dict[str, Any],
    state: dict[str, Any],
    active_statuses: set[str],
    events: list[dict[str, Any]] | None = None,
    task_map: dict[str, dict[str, Any]] | None = None,
    *,
    status: Mapping[str, Any] | None = None,
    exclude_event_ids: set[str] | None = None,
) -> dict[str, list[int]]:
    loads: dict[str, list[int]] = {}
    represented_queue_event_ids: set[str] = set()

    for worker in state.get("workers", {}).values():
        if worker.get("status") not in active_statuses:
            continue
        reason = str(worker.get("request_snapshot", {}).get("reason") or "")
        priority = dispatch_reason_priority(reason)
        if priority is None:
            continue
        agent_name = display_name_for(config, str(worker.get("agent_id") or ""))
        if not agent_name:
            continue
        loads.setdefault(agent_name, []).append(priority)
        queue_event_id = str(worker.get("queue_event_id") or "")
        if queue_event_id:
            represented_queue_event_ids.add(queue_event_id)

    queue_records = state.get("queue", {}).get("events", {})
    queued_events = queue_events(state) if events is None else events
    inconsistent_event_ids = (
        exclude_event_ids
        if exclude_event_ids is not None
        else _proven_inconsistent_recovery_queue_rows(
            config,
            state,
            queued_events,
            task_map=task_map,
            status=status,
        )[0]
    )
    for event in queued_events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            continue
        if event_id in inconsistent_event_ids:
            continue
        if event_id in represented_queue_event_ids:
            continue
        record = queue_records.get(event_id, {})
        if str(record.get("status") or "") in {"completed", "failed"}:
            continue
        if task_map is not None and stale_dispatch_skip_message(config, event, task_map):
            continue
        reason = str(event.get("reason") or "")
        priority = dispatch_reason_priority(reason)
        if priority is None:
            continue
        agent_name = str(event.get("target_display_name") or display_name_for(config, str(event.get("target_agent") or "")))
        if not agent_name:
            continue
        loads.setdefault(agent_name, []).append(priority)

    return loads


def worker_matches_current_assignment(
    config: dict[str, Any],
    worker: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
) -> bool:
    task_id = str(worker.get("task_id") or "")
    task = task_map.get(task_id)
    if not task:
        return False

    if not worker_matches_current_task_generation(worker, task):
        return False
    agent_name = display_name_for(config, str(worker.get("agent_id") or ""))
    candidate = task_execution_dispatch_candidate(
        config,
        task,
        agent_name,
        task_resolver_for_config(config, task_map),
    )
    if candidate is None:
        return False
    current_reason = candidate[0]
    lease_reason = str((worker.get("request_snapshot") or {}).get("reason") or "")
    if not lease_reason:
        return True
    if lease_reason in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}:
        return current_reason in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}
    return current_reason == lease_reason


def worker_matches_current_task_generation(
    worker: Mapping[str, Any],
    task: Mapping[str, Any],
) -> bool:
    """Treat canonical task generation as the worker lease fencing token."""

    snapshot = worker.get("request_snapshot") or {}
    snapshot_metadata = snapshot.get("metadata") if isinstance(snapshot, dict) else {}
    if not isinstance(snapshot_metadata, dict):
        snapshot_metadata = {}
    raw_bound_generations = (
        worker.get("task_generation"),
        snapshot.get("task_generation") if isinstance(snapshot, dict) else None,
        snapshot_metadata.get("task_generation"),
    )
    if any(
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        for value in raw_bound_generations
    ):
        return False
    bound_generations = {int(value) for value in raw_bound_generations}
    return len(bound_generations) == 1 and task_generation(task) in bound_generations


def stale_dispatch_skip_message(
    config: dict[str, Any],
    event: dict[str, Any],
    task_map: dict[str, dict[str, Any]],
    *,
    activity_events: list[dict[str, Any]] | None = None,
) -> str | None:
    reason = str(event.get("reason") or "")
    if not is_execution_dispatch_reason(reason):
        return None

    expected_key = current_dispatch_event_key(
        config, event, task_map, activity_events=activity_events
    )
    task_id = str(event.get("task_id") or "unknown task")
    current_task = task_map.get(task_id)
    raw_event_gen = event.get("task_generation")
    event_gen = _strict_positive_int(raw_event_gen)
    if current_task is not None and event_gen != task_generation(current_task):
        if raw_event_gen is not None and event_gen is None:
            return f"Skipped invalid queued wake event for {task_id}: malformed task generation."
        return f"Skipped stale queued wake event for {task_id}: task generation changed after the wake-up was queued."
    if expected_key is None:
        return f"Skipped stale queued wake event for {task_id}: task is no longer eligible for {reason}."

    queued_key = str(event.get("event_key") or "")
    if queued_key and queued_key != expected_key:
        return f"Skipped stale queued wake event for {task_id}: task state changed after the wake-up was queued."

    return None


def task_review_requeue_record(
    task: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return one exact canonical reopen outbox row, or fail closed.

    The task row is the durable producer side of the outbox.  Runtime queue
    reservation uses ``intent_id`` as part of its event key, so replay after a
    crash is harmless and a later reopen cannot be mistaken for the old one.
    """

    if not isinstance(task, Mapping):
        return None
    raw = task.get(REVIEW_REQUEUE_INTENT_KEY)
    if not isinstance(raw, Mapping):
        return None
    intent = dict(raw)
    required = {
        "schema_version",
        "intent_id",
        "status",
        "task_id",
        "task_generation",
        "owner",
        "reviewer",
        "reopened_at",
        "reopened_by",
        "reason",
    }
    record_status = str(intent.get("status") or "")
    if record_status == "materialized":
        required.update({"queue_event_id", "event_key", "materialized_at"})
    try:
        intent_generation = int(intent.get("task_generation") or 0)
    except (TypeError, ValueError):
        return None
    if (
        set(intent) != required
        or intent.get("schema_version") != REVIEW_REQUEUE_INTENT_SCHEMA_VERSION
        or record_status not in {"pending", "materialized"}
        or not str(intent.get("intent_id") or "").startswith("review-requeue-")
        or str(intent.get("task_id") or "") != str(task.get("id") or "")
        or intent_generation != task_generation(task)
        or str(intent.get("owner") or "") != str(task.get("owner") or "")
        or str(intent.get("reviewer") or "") != str(task.get("reviewer") or "")
        or (
            record_status == "materialized"
            and not all(
                str(intent.get(key) or "").strip()
                for key in ("queue_event_id", "event_key", "materialized_at")
            )
        )
    ):
        return None
    return deepcopy(intent)


def task_review_requeue_intent(
    task: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    record = task_review_requeue_record(task)
    if record is None or str(record.get("status") or "") != "pending":
        return None
    return record


class _ReviewRequeueReceipt(NamedTuple):
    task_id: str
    intent_id: str
    generation: int
    queue_event_id: str
    event_key: str
    materialized_at: str
    expected_intent: dict[str, Any] | None = None


def _review_requeue_activity(
    record: dict[str, Any], receipt: _ReviewRequeueReceipt
) -> dict[str, Any]:
    task_id, intent_id, _, queue_event_id, event_key, materialized_at, _ = receipt
    materialized = {
        **record,
        "status": "materialized",
        "queue_event_id": queue_event_id,
        "event_key": event_key,
        "materialized_at": materialized_at,
    }
    return {
        "event_id": f"supervisor-review-requeue-materialized-{intent_id}",
        "ts": materialized_at,
        "agent": "Orchestrator",
        "type": "review_requeue_materialized",
        "task_id": task_id,
        "target_agent": record.get("owner"),
        "queue_event_id": queue_event_id,
        "event_key": event_key,
        "review_requeue_intent_id": intent_id,
        REVIEW_REQUEUE_INTENT_KEY: materialized,
        "message": (
            f"Canonical review-requeue intent {intent_id} materialized as "
            f"runtime queue event {queue_event_id}."
        ),
    }


def _commit_review_requeue_receipts(
    config: dict[str, Any], receipts: list[_ReviewRequeueReceipt]
) -> bool:
    """Commit matching acknowledgements and their audit events together."""
    if not receipts:
        return False
    with canonical_task_state_lock_file(
        config_path(config, "status_file"), shared=False, nonblocking=False
    ):
        status = load_status(config)
        tasks = task_index_from_status(config, status)
        events = _validated_status_activity_outbox_events(
            status.get("status_activity_outbox")
        )
        if events is None:
            return False
        by_id = {event["event_id"]: event for event in events}
        applied = replay = False
        for receipt in receipts:
            task = tasks.get(receipt.task_id)
            if task is None or task_generation(task) != receipt.generation:
                continue
            record = task_review_requeue_record(task)
            if record is None or record["intent_id"] != receipt.intent_id:
                continue
            # The scanner saw a pending row before acquiring the lock. Even a
            # same-generation edit must invalidate that receipt.
            if receipt.expected_intent is not None and record != receipt.expected_intent:
                continue
            if record["status"] == "materialized":
                replay = replay or (
                    record["queue_event_id"] == receipt.queue_event_id
                    and record["event_key"] == receipt.event_key
                    and record["materialized_at"] == receipt.materialized_at
                )
                continue
            event = _review_requeue_activity(record, receipt)
            existing = by_id.setdefault(event["event_id"], event)
            if existing != event:
                return False
            task[REVIEW_REQUEUE_INTENT_KEY] = event[REVIEW_REQUEUE_INTENT_KEY]
            applied = True
        if applied:
            status["status_activity_outbox"] = _status_activity_outbox(list(by_id.values()))
            write_status(config, status, source="supervisor-review-requeue-materialized")
    if not (applied or replay):
        return False
    # The durable outbox remains retryable if recovery loses the lock or fails.
    sync_status_pipeline(config)
    return True


def mark_review_requeue_materialized(
    config: dict[str, Any],
    *,
    task_id: str,
    intent_id: str,
    task_generation: int,
    queue_event_id: str,
    event_key: str,
    materialized_at: str,
) -> bool:
    if not all(
        (task_id, intent_id, queue_event_id, event_key, materialized_at)
    ):
        return False
    receipt = _ReviewRequeueReceipt(
        task_id, intent_id, task_generation, queue_event_id, event_key, materialized_at
    )
    return _commit_review_requeue_receipts(config, [receipt])


def reconcile_review_requeue_materializations(
    config: dict[str, Any],
    state: Mapping[str, Any] | None = None,
) -> bool:
    """Recover the canonical ack for an already-committed runtime append.

    Queue append and ``seen_event_keys`` are one runtime transaction.  Requiring
    both exact records distinguishes a crash after reserve (ack it) from a
    crash before reserve (leave the canonical intent pending for retry).
    """

    runtime = (
        state
        if isinstance(state, Mapping)
        else load_runtime_state_snapshot(config)
    )
    queue_records = ((runtime.get("queue") or {}).get("events") or {})
    seen = runtime.get("seen_event_keys") or {}
    if not isinstance(queue_records, Mapping) or not isinstance(seen, Mapping):
        return False
    status = load_status(config)
    changed = False
    if status.get("status_activity_outbox") not in (None, {}, []):
        # A materialized reopen acknowledgement may have committed just before
        # activity publication failed. Retry the existing canonical pipeline
        # even though there is no longer a pending intent for the scanner.
        sync_status_pipeline(config)
        status = load_status(config)
        if status.get("status_activity_outbox") not in (None, {}, []):
            return False
        changed = True
    pending = {
        str(task["id"]): intent
        for task in status.get("tasks", []) or []
        if isinstance(task, Mapping)
        and task.get("id")
        and (intent := task_review_requeue_intent(task)) is not None
    }
    if not pending:
        return changed
    matches: dict[str, _ReviewRequeueReceipt | None] = {}
    for event_id, row in queue_records.items():
        queued = row.get("intent") if isinstance(row, Mapping) else None
        if not isinstance(queued, Mapping):
            continue
        task_id = str(queued.get("task_id") or "")
        intent = pending.get(task_id)
        if intent is None or queued.get("review_requeue_intent_id") != intent["intent_id"]:
            continue
        # Two queue records claiming this intent make the receipt ambiguous.
        if task_id in matches:
            matches[task_id] = None
            continue
        matches[task_id] = None
        metadata = queued.get("metadata")
        embedded = metadata.get("task") if isinstance(metadata, Mapping) else None
        event_key = queued.get("event_key")
        created_at = queued.get("created_at")
        if (
            not all(
                isinstance(v, str) and v and v == v.strip()
                for v in (event_id, event_key, created_at)
            )
            or queued.get("event_id") != event_id
            or row.get("event_key") != event_key
            or event_key not in seen
            or not isinstance(embedded, Mapping)
            or embedded.get("id") != task_id
            or embedded.get("generation") != queued.get("task_generation")
            or metadata.get("review_requeue_intent_id") != intent["intent_id"]
            or embedded.get(REVIEW_REQUEUE_INTENT_KEY) != intent
        ):
            continue
        generation = queued.get("task_generation")
        if type(generation) is int and generation == int(intent["task_generation"]):
            matches[task_id] = _ReviewRequeueReceipt(
                task_id, intent["intent_id"], generation, event_id, event_key, created_at, intent
            )
    receipts = [receipt for key in pending if (receipt := matches.get(key)) is not None]
    return _commit_review_requeue_receipts(config, receipts) or changed


def task_integration_resume_revision(
    task: Mapping[str, Any] | None,
    activity_events: list[dict[str, Any]] | None = None,
    *,
    config: dict[str, Any] | None = None,
) -> int:
    """Return the number of exact reviewed integrations restored for ``task``.

    A Human/Ops ``resume_integration`` preserves the existing delivery and
    approval bindings; it deliberately does not change the assignment
    generation.  Its owner-finalize dispatch must nevertheless be a fresh
    delivery request.  Otherwise the cooldown key from the failed integration
    attempt suppresses the restored closeout for the whole cooldown window.

    The canonical ``integration_resumed`` activity event is already append-only
    and task-scoped, so it is the single source of this revision.  Once that
    fresh dispatch has been attempted, its new key is again protected by the
    ordinary cooldown gate.
    """

    if activity_events is None and config is not None:
        activity_events = recent_governance_activity_events(config)
    if not isinstance(activity_events, (list, tuple)) or not isinstance(task, Mapping):
        return 0
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        return 0
    return sum(
        1
        for event in activity_events
        if isinstance(event, Mapping)
        and str(event.get("task_id") or "").strip() == task_id
        and str(event.get("type") or "").strip().lower()
        == "integration_resumed"
    )


def ready_dispatch_signature(
    task: dict[str, Any],
    reason: str,
    task_lookup: TaskResolver | dict[str, dict[str, Any]],
    *,
    activity_events: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
) -> str:
    # A review-requeue event is reserved while the canonical outbox record is
    # ``pending``, then the exact same record is acknowledged as
    # ``materialized``.  Its intent id is part of the reserved event identity,
    # so it must remain part of a late freshness check after acknowledgement.
    # Otherwise the checker recomputes a different key and discards the one
    # durable event before it can launch a worker.
    requeue_intent = task_review_requeue_record(task)
    signature = {
            "delivery_binding_digest": rewrite_task_machine.delivery_binding_digest(task),
            "dependency_signature": task_dependency_signature(task, task_lookup),
            "depends_on": list(task.get("depends_on", []) or []),
            "owner": task.get("owner"),
            "reason": reason,
            "review_requeue_intent_id": (
                requeue_intent.get("intent_id") if requeue_intent else None
            ),
            "reviewer": task.get("reviewer"),
            "execution_resources": task_execution_resources(task),
            "status": task.get("status"),
            "task_generation": task_generation(task),
            "task_id": task.get("id"),
    }
    if reason == REASON_OWNED_FINALIZE:
        resume_revision = task_integration_resume_revision(
            task, activity_events=activity_events, config=config
        )
        if resume_revision > 0:
            signature["integration_resume_revision"] = resume_revision
    return json.dumps(signature, sort_keys=True, ensure_ascii=True)


def build_dispatch_event(
    task: dict[str, Any],
    target_agent: str,
    reason: str,
    task_lookup: TaskResolver | dict[str, dict[str, Any]],
    *,
    activity_events: list[dict[str, Any]] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resolver = _task_resolver(task_lookup)
    dependencies = [
        str(item or "").strip()
        for item in (task.get("depends_on") or [])
        if str(item or "").strip()
    ]
    resume_revision = (
        task_integration_resume_revision(
            task, activity_events=activity_events, config=config
        )
        if reason == REASON_OWNED_FINALIZE
        else 0
    )
    requeue_intent = task_review_requeue_intent(task)
    review_intent = task.get("review_decision_intent")
    replay_next_override = None
    if (
        config is not None
        and isinstance(review_intent, Mapping)
        and review_decision_intent_replay_eligible(config, task, target_agent)
    ):
        # Lost-lease recovery: the canonical task row is frozen while the
        # intent is pending, so the replay instruction cannot live in the
        # task's own ``next`` field -- it is injected only into this one
        # dispatch event instead.
        replay_next_override = (
            "Supervisor lost-lease recovery: a previous worker's lease was "
            f"lost while a {review_intent.get('command')} decision for "
            f"{task.get('id')} was durably reserved. Do not perform any "
            "other task work or edit any file. Run exactly this command to "
            f"replay nonce {review_intent.get('nonce')}: "
            f"AI_NAME={review_intent.get('actor')} "
            '"$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" '
            f"{review_intent.get('command')} {task.get('id')} "
            f"\"{review_intent.get('message')}\""
        )
    task_payload = {
        "id": task.get("id"),
        "generation": task_generation(task),
        "owner": task.get("owner"),
        "reviewer": task.get("reviewer"),
        "artifacts": list(task.get("artifacts", []) or []),
        "brief": task.get("brief"),
        "next": (
            replay_next_override
            if replay_next_override is not None
            else task.get("next")
        ),
        "depends_on": dependencies,
        "execution_resources": task_execution_resources(task),
        "dependency_truth": [
            {
                "task_id": dependency_id,
                "status": (
                    completion_track_status(
                        resolver.get(dependency_id),
                        dependency_track_for(task, dependency_id) or "invalid",
                    )
                    if dependency_track_for(task, dependency_id)
                    in {"functional", "hosted"}
                    else resolver.dependency_status(dependency_id)
                ),
                "satisfied": dependency_satisfied_for(task, dependency_id, resolver),
                **(
                    {"track": dependency_track_for(task, dependency_id)}
                    if dependency_track_for(task, dependency_id)
                    not in {None, "terminal"}
                    else {}
                ),
            }
            for dependency_id in dependencies
        ],
    }
    for key in (
        "task_class",
        "delivery_binding",
        "target_repo",
        "target_repository",
        "target_repo_id",
        "repository_id",
        "source_ref",
        "metadata",
        "external_delivery",
    ):
        if key in task:
            task_payload[key] = task.get(key)
    if resume_revision > 0:
        task_payload["integration_resume_revision"] = resume_revision
    if requeue_intent is not None:
        task_payload[REVIEW_REQUEUE_INTENT_KEY] = deepcopy(requeue_intent)
    current_generation = task_generation(task)
    recovery_pointer = task.get(WORKER_RECOVERY_TASK_KEY)
    pointer_status = (
        str(recovery_pointer.get("status") or "").strip()
        if isinstance(recovery_pointer, Mapping)
        else ""
    )
    raw_pointer_rep_gen = (
        recovery_pointer.get("replacement_generation")
        if isinstance(recovery_pointer, Mapping)
        else None
    )
    pointer_rep_gen = _strict_positive_int(raw_pointer_rep_gen)
    recovery_receipt_id = (
        str(recovery_pointer.get("receipt_id") or "").strip()
        if isinstance(recovery_pointer, Mapping)
        and pointer_status == "reassigned"
        and (
            pointer_rep_gen == current_generation
            if raw_pointer_rep_gen is not None
            else True
        )
        else ""
    )
    if recovery_receipt_id:
        task_payload[WORKER_RECOVERY_TASK_KEY] = deepcopy(dict(recovery_pointer))
    signature = ready_dispatch_signature(
        task, reason, task_lookup, activity_events=activity_events, config=config
    )
    event: dict[str, Any] = {
        "key": f"dispatcher:{target_agent}:{task.get('id')}:{reason}:{signature}",
        "task_id": task.get("id"),
        "task_generation": current_generation,
        "target_agent": target_agent,
        "reason": reason,
        "task": task_payload,
    }
    if resume_revision > 0:
        event["integration_resume_revision"] = resume_revision
    if requeue_intent is not None:
        event["review_requeue_intent_id"] = requeue_intent["intent_id"]
    if recovery_receipt_id:
        event["recovery_receipt_id"] = recovery_receipt_id
    return event




def evaluate_queued_delivery_admission(
    config: dict[str, Any],
    state: dict[str, Any],
    event: Mapping[str, Any],
    task_map: dict[str, dict[str, Any]],
    queue_events: list[dict[str, Any]],
    *, status: Mapping[str, Any] | None = None,
) -> rewrite_dispatch_admission.DispatchDecision | None:
    """Late revalidate one queue intent with the planner's exact predicate.

    The current event is removed from the occupancy snapshot because its own
    reservation is the capacity being consumed.  Any other active intent for
    the task remains a closed duplicate gate.
    """

    task_id = str(event.get("task_id") or "")
    task = task_map.get(task_id)
    endpoint_id = str(event.get("delivery_endpoint_id") or "").strip()
    target_agent = str(event.get("target_agent") or "").strip()
    event_id = str(event.get("event_id") or "")
    if task is None or not endpoint_id or not target_agent:
        return None
    bad_event_ids, _ = _proven_inconsistent_recovery_queue_rows(
        config,
        state,
        queue_events,
        task_map=task_map,
        status=status,
    )
    excluded_ids = bad_event_ids | {event_id}
    other_events = [
        candidate
        for candidate in queue_events
        if str(candidate.get("event_id") or "").strip() not in excluded_ids
        and _queue_event_precedes(candidate, event)
    ]
    delivery_state = _runtime_state_without_queue_event_ids(state, excluded_ids)
    settings = ready_dispatch_settings(config)
    active_statuses = normalized_status_set(settings.get("active_worker_statuses"), [])
    _active_agents, active_pairs = active_worker_indexes(delivery_state, active_statuses)
    _pending_agents, pending_pairs, _pending_keys = outstanding_delivery_indexes(
        config,
        delivery_state,
        other_events,
        task_map,
        status=status,
        exclude_event_ids=excluded_ids,
    )
    active_task_ids = {item for item, _agent in active_pairs if item}
    pending_task_ids = {item for item, _agent in pending_pairs if item}
    agent_loads = agent_dispatch_loads(
        config,
        delivery_state,
        active_statuses,
        other_events,
        task_map,
        status=status,
        exclude_event_ids=excluded_ids,
    )
    active_accounts = active_account_counts(config, delivery_state, active_statuses)
    pending_accounts = queued_account_counts(
        config,
        delivery_state,
        other_events,
        task_map,
        status=status,
        exclude_event_ids=excluded_ids,
    )
    active_resources = active_execution_resource_counts(
        delivery_state, task_map, active_statuses
    )
    pending_resources = queued_execution_resource_counts(
        config,
        delivery_state,
        other_events,
        task_map,
        status=status,
        exclude_event_ids=excluded_ids,
    )
    resolver = task_resolver_for_config(config, task_map)
    return evaluate_task_delivery_admission(
        config,
        delivery_state,
        task,
        target_agent,
        resolver,
        status=status,
        active_task_ids=active_task_ids,
        pending_task_ids=pending_task_ids,
        agent_loads=agent_loads,
        active_account_loads=active_accounts,
        pending_account_loads=pending_accounts,
        active_resource_loads=active_resources,
        pending_resource_loads=pending_resources,
        requested_endpoint_id=endpoint_id,
    )


def dispatch_global_block_reason(
    config: dict[str, Any],
    settings: dict[str, Any],
    *,
    state: Mapping[str, Any] | None = None,
    live_total: int,
    active_task_ids: set[str],
    pending_task_ids: set[str],
) -> str | None:
    if not settings.get("enabled", True):
        return "Dispatch planner is disabled"
    runtime_block = command_runtime_dispatch_block_reason(state or {})
    if runtime_block:
        return runtime_block
    maximum = ready_dispatch_max_concurrent_workers(config)
    pending_only = len(pending_task_ids - active_task_ids)
    if maximum is not None and live_total + pending_only >= maximum:
        return (
            f"Global capacity is full ({live_total + pending_only}/{maximum}; "
            f"live={live_total}, pending={pending_only})"
        )
    return None




def dispatch_ready_tasks(
    config: dict[str, Any],
    state: dict[str, Any],
    agent_ids_override: list[str] | None = None,
    max_dispatches_override: int | None = None,
    activity_events: list[dict[str, Any]] | None = None,
    status_snapshot: dict[str, Any] | None = None,
    queue_events_snapshot: list[dict[str, Any]] | None = None,
    live_total_snapshot: int | None = None,
    event_sink: Any | None = None,
    review_holds: list[tuple[dict[str, Any], str]] | None = None,
) -> bool:
    """Plan all currently executable canonical work up to hard capacities.

    This is the only routine scheduling path.  It never changes task ownership,
    waits for a second policy lane, or revalidates the packet that materialized an
    already-canonical task.  Recovery may change assignment in its own phase;
    the scheduler only consumes the resulting current board.
    The caller must supply an in-memory sink. Durable queue writes belong only
    to :func:`reserve_dispatch_plan`, inside the runtime admission transaction.
    """

    if event_sink is None:
        raise ValueError("dispatch planner requires an in-memory event sink")

    settings = ready_dispatch_settings(config)
    if not settings.get("enabled", True):
        return False
    # Zero is an explicit hard stop.  Return before reading the board or queue;
    # a disabled fleet must not depend on those stores being present.
    if ready_dispatch_max_concurrent_workers(config) == 0:
        return False

    status = status_snapshot if isinstance(status_snapshot, dict) else load_status(config)
    changed = False
    schema = config.get("schema", {})
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
    # The candidate list stays active-only, while dependency resolution also
    # consumes compact terminal facts from the same authoritative projection.
    # Building a second tasks-only map here made archived dependencies appear
    # missing even after their terminal facts were migrated.
    task_map = task_index_from_status(config, status)
    task_resolver = task_resolver_for_config(config, task_map)
    active_statuses = normalized_status_set(settings.get("active_worker_statuses"), [])
    queued_snapshot = (
        queue_events(state) if queue_events_snapshot is None else queue_events_snapshot
    )
    inconsistent_event_ids, inconsistent_task_ids = _proven_inconsistent_recovery_queue_rows(
        config,
        state,
        queued_snapshot,
        task_map=task_map,
        status=status,
    )
    accounting_state = _runtime_state_without_queue_event_ids(
        state, inconsistent_event_ids
    )
    _active_agents, active_task_agents = active_worker_indexes(
        accounting_state, active_statuses
    )
    _pending_agents, pending_task_agents, pending_event_keys = outstanding_delivery_indexes(
        config,
        accounting_state,
        queued_snapshot,
        task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_task_ids = {task_id for task_id, _agent_id in active_task_agents if task_id}
    pending_task_ids = {task_id for task_id, _agent_id in pending_task_agents if task_id}
    agent_loads = agent_dispatch_loads(
        config,
        accounting_state,
        active_statuses,
        queued_snapshot,
        task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_quota_counts = active_account_counts(config, accounting_state, active_statuses)
    pending_quota_counts = queued_account_counts(
        config,
        accounting_state,
        queued_snapshot,
        task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_resource_counts = active_execution_resource_counts(
        accounting_state, task_map, active_statuses
    )
    pending_resource_counts = queued_execution_resource_counts(
        config,
        accounting_state,
        queued_snapshot,
        task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    configured_resource_limits = settings.get("execution_resource_limits")
    resource_limits = (
        dict(configured_resource_limits)
        if isinstance(configured_resource_limits, Mapping)
        else {"pantheon-dev": 1}
    )
    seen = state.setdefault("seen_event_keys", {})
    try:
        unchanged_cooldown_seconds = max(
            0.0,
            float(settings.get("unchanged_task_cooldown_seconds", 900)),
        )
    except (TypeError, ValueError):
        unchanged_cooldown_seconds = 900.0
    dispatch_started_at = utc_now()

    configured_tick_limit = (
        settings.get("max_dispatches_per_tick", 4)
        if max_dispatches_override is None
        else max_dispatches_override
    )
    try:
        max_dispatches = max(0, int(configured_tick_limit))
    except (TypeError, ValueError):
        max_dispatches = 0
    if max_dispatches == 0:
        return changed

    max_concurrent = ready_dispatch_max_concurrent_workers(config)
    live_total = (
        live_total_snapshot
        if live_total_snapshot is not None
        else sum(len(pids) for pids in scan_live_worker_pids_by_agent().values())
    )
    pending_only_total = len(pending_task_ids - active_task_ids)
    if max_concurrent is not None:
        free_global_slots = max(0, max_concurrent - live_total - pending_only_total)
        if free_global_slots == 0:
            console_log(
                f"ready dispatch skipped: live worker count {live_total} >= "
                f"max_concurrent_workers {max_concurrent}"
                if pending_only_total == 0
                else (
                    f"ready dispatch skipped: reserved worker count "
                    f"{live_total + pending_only_total} >= max_concurrent_workers "
                    f"{max_concurrent} (live={live_total}, pending={pending_only_total})"
                ),
                quiet=SUPERVISOR_LOG_QUIET,
            )
            return changed
        max_dispatches = min(max_dispatches, free_global_slots)

    sequence = (
        [normalize_agent_id(agent_id) for agent_id in agent_ids_override if normalize_agent_id(agent_id)]
        if agent_ids_override
        else dispatch_loop_agent_ids(config)
    )
    dispatch_state = state.setdefault("ready_dispatcher", {})
    try:
        cursor = int(dispatch_state.get("dispatch_cursor", 0))
    except (TypeError, ValueError):
        cursor = 0
    if sequence:
        cursor %= len(sequence)
        agent_ids = sequence[cursor:] + sequence[:cursor]
    else:
        agent_ids = []
    considered = 0
    dispatches = 0
    provisional_reserved_endpoint_ids: set[str] = set()
    refresh_demands = state.setdefault("delivery_health_refresh_demands", [])
    if not isinstance(refresh_demands, list):
        refresh_demands = []
        state["delivery_health_refresh_demands"] = refresh_demands

    if activity_events is None:
        activity_events = recent_governance_activity_events(config)

    for agent_id in agent_ids:
        if dispatches >= max_dispatches:
            break
        considered += 1
        target_agent = display_name_for(config, agent_id)
        if not target_agent:
            continue

        agent_capacity = agent_dispatch_capacity(config, agent_id, settings)
        current_load = len(agent_loads.get(target_agent, []))
        available_slots = max(0, agent_capacity - current_load)
        if available_slots == 0:
            continue

        quota_limit = account_concurrency_limit(config, agent_id, settings)
        quota_group = agent_account_id(config, agent_id)
        quota_used = active_quota_counts.get(quota_group, 0) + pending_quota_counts.get(
            quota_group,
            0,
        )
        if quota_limit is not None:
            available_slots = min(available_slots, max(0, quota_limit - quota_used))
        if available_slots == 0:
            continue

        candidates: list[tuple[int, int, dict[str, Any], dict[str, Any]]] = []
        for index, task in enumerate(tasks):
            task_id = str(task.get(task_id_field) or "")
            if not task_id or task_id in inconsistent_task_ids:
                continue
            decision = review_only_owner_block(config, task, target_agent) or evaluate_dispatch_candidate(
                config,
                accounting_state,
                status,
                task,
                target_agent,
                task_resolver,
                settings=settings,
                active_task_ids=active_task_ids,
                pending_task_ids=pending_task_ids,
                pending_event_keys=pending_event_keys,
                agent_loads=agent_loads,
                active_account_loads=active_quota_counts,
                pending_account_loads=pending_quota_counts,
                active_resource_loads=active_resource_counts,
                pending_resource_loads=pending_resource_counts,
                resource_limits=resource_limits,
                seen_event_keys=seen,
                checked_at=dispatch_started_at,
                cooldown_seconds=unchanged_cooldown_seconds,
                live_total=live_total,
                activity_events=activity_events,
            )
            if not decision["eligible"]:
                for target in decision.get("health_refresh_targets", []) or []:
                    if not isinstance(target, Mapping):
                        continue
                    scope = str(target.get("scope") or "")
                    identity = str(target.get("id") or "")
                    demand = {"scope": scope, "id": identity}
                    if scope in {"endpoint", "account"} and identity and demand not in refresh_demands:
                        refresh_demands.append(demand)
                continue
            priority = int(decision["priority"])
            candidates.append(
                (
                    priority,
                    index,
                    task,
                    decision,
                )
            )

        candidates.sort(key=lambda item: item[:2])
        occurrence_limit = min(available_slots, max_dispatches - dispatches)
        selected = 0
        for _, _, task, _initial_decision in candidates:
            if selected >= occurrence_limit or dispatches >= max_dispatches:
                break
            # Candidate discovery is intentionally side-effect free. Re-run
            # the same admission predicate immediately before reservation so
            # each accepted event contributes its exact endpoint to the
            # remainder of this plan.
            decision = review_only_owner_block(config, task, target_agent) or evaluate_dispatch_candidate(
                config,
                accounting_state,
                status,
                task,
                target_agent,
                task_resolver,
                settings=settings,
                active_task_ids=active_task_ids,
                pending_task_ids=pending_task_ids,
                pending_event_keys=pending_event_keys,
                agent_loads=agent_loads,
                active_account_loads=active_quota_counts,
                pending_account_loads=pending_quota_counts,
                active_resource_loads=active_resource_counts,
                pending_resource_loads=pending_resource_counts,
                resource_limits=resource_limits,
                seen_event_keys=seen,
                checked_at=dispatch_started_at,
                cooldown_seconds=unchanged_cooldown_seconds,
                live_total=live_total,
                activity_events=activity_events,
                provisional_reserved_endpoint_ids=provisional_reserved_endpoint_ids,
            )
            if not decision["eligible"]:
                for target in decision.get("health_refresh_targets", []) or []:
                    if not isinstance(target, Mapping):
                        continue
                    scope = str(target.get("scope") or "")
                    identity = str(target.get("id") or "")
                    demand = {"scope": scope, "id": identity}
                    if scope in {"endpoint", "account"} and identity and demand not in refresh_demands:
                        refresh_demands.append(demand)
                continue
            req_resources = task_execution_resources(task)
            if any(
                active_resource_counts.get(res, 0) + pending_resource_counts.get(res, 0)
                >= resource_limits.get(res, 1)
                for res in req_resources
            ):
                continue
            task_id = str(task.get(task_id_field) or "")
            reason = str(decision["reason"])
            if reason == REASON_REVIEW_READY:
                conflict = _review_author_conflict(config, task)
                if conflict:
                    if review_holds is not None:
                        review_holds.append((task, conflict))
                    continue
            event = dict(decision["event"])
            queued = event_sink(config, event)
            if not queued:
                continue

            seen[event["key"]] = dispatch_started_at
            pending_event_keys.add(event["key"])
            pending_task_ids.add(task_id)
            pending_task_agents.add((task_id, agent_id))
            agent_loads.setdefault(target_agent, []).append(
                dispatch_reason_priority(reason) or 9
            )
            if quota_group:
                pending_quota_counts[quota_group] = pending_quota_counts.get(quota_group, 0) + 1
            for res in req_resources:
                pending_resource_counts[res] = pending_resource_counts.get(res, 0) + 1
            endpoint_id = normalize_agent_id(str(decision.get("delivery_endpoint_id") or ""))
            if endpoint_id:
                provisional_reserved_endpoint_ids.add(endpoint_id)
            changed = True
            dispatches += 1
            selected += 1

    if sequence and considered and not agent_ids_override:
        dispatch_state["dispatch_cursor"] = (cursor + considered) % len(sequence)
    return changed


def build_dispatch_plan(
    config: dict[str, Any],
    runtime_snapshot: dict[str, Any],
    status_snapshot: dict[str, Any],
    queue_snapshot: list[dict[str, Any]],
    *,
    live_total: int,
    activity_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the sole planner without writing runtime or queue state."""

    scratch = deepcopy(runtime_snapshot)
    scratch.pop("delivery_health_refresh_demands", None)
    events: list[dict[str, Any]] = []

    def capture(_config: dict[str, Any], event: dict[str, Any]) -> bool:
        events.append(deepcopy(event))
        return True

    review_holds: list[tuple[dict[str, Any], str]] = []
    dispatch_ready_tasks(
        config,
        scratch,
        status_snapshot=status_snapshot,
        queue_events_snapshot=queue_snapshot,
        live_total_snapshot=live_total,
        event_sink=capture,
        review_holds=review_holds,
        activity_events=activity_events,
    )
    refresh_targets = list(scratch.get("delivery_health_refresh_demands") or [])
    for target_list in (
        queued_intent_health_refresh_targets(config, scratch, queue_snapshot),
        unavailable_assignment_fallback_refresh_targets(config, scratch, status_snapshot),
        # With zero active workers, nothing else will ever touch a fallback
        # candidate's lane again on its own -- see
        # ``zero_fleet_assignment_refresh_targets`` for the self-lock this
        # closes. A running fleet (live_total > 0) gets nothing extra here.
        zero_fleet_assignment_refresh_targets(
            config, scratch, status_snapshot, live_total=live_total
        ),
        # A startup or otherwise idle supervisor still needs to repair due
        # evidence.  Keep these targets after task/fallback demand so bounded
        # probing spends the current cycle on an immediately blocked task first.
        idle_delivery_health_refresh_targets(
            config, scratch, status_snapshot=status_snapshot
        ),
        # Startup, a config-topology change, or an explicit Human/Ops request may
        # authorize probing a lane whose cached retry_at has not yet elapsed.
        # This bypass is bounded to those exact triggers (see
        # ``authorized_delivery_health_refresh_targets``); it is not a
        # every-cycle probe path.
        authorized_delivery_health_refresh_targets(config, scratch),
    ):
        for target in target_list:
            if target not in refresh_targets:
                refresh_targets.append(target)
    dispatcher_state = scratch.get("ready_dispatcher")
    cursor = (
        dispatcher_state.get("dispatch_cursor")
        if isinstance(dispatcher_state, dict)
        else None
    )
    return {
        "planned_at": utc_now(),
        "review_holds": review_holds,
        "events": events,
        "dispatch_cursor": cursor,
        "live_total": max(0, int(live_total)),
        "health_refresh_targets": refresh_targets,
    }


def reserve_dispatch_plan(
    config: dict[str, Any],
    state: dict[str, Any],
    plan: Mapping[str, Any],
    *,
    activity_events: list[dict[str, Any]] | None = None,
) -> bool:
    """CAS-like reservation of a precomputed plan under runtime admission.

    Canonical assignment and lifecycle are revalidated again by
    :func:`process_queue` immediately before launch. This transaction owns only
    duplicate intent and global/account/agent capacity reservation.
    """

    events = plan.get("events")
    if not isinstance(events, list) or not events:
        return False
    if command_runtime_dispatch_block_reason(state):
        return False
    settings = ready_dispatch_settings(config)
    active_statuses = normalized_status_set(settings.get("active_worker_statuses"), [])
    queued_events = queue_events(state)
    dispatch_status = load_status(config)
    task_map = task_index_from_status(config, dispatch_status)
    inconsistent_event_ids, inconsistent_task_ids = _proven_inconsistent_recovery_queue_rows(
        config,
        state,
        queued_events,
        task_map=task_map,
        status=dispatch_status,
    )
    accounting_state = _runtime_state_without_queue_event_ids(
        state, inconsistent_event_ids
    )
    _active_agents, active_pairs = active_worker_indexes(accounting_state, active_statuses)
    _pending_agents, pending_pairs, pending_keys = outstanding_delivery_indexes(
        config,
        accounting_state,
        queued_events,
        task_map,
        status=dispatch_status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_task_ids = {task_id for task_id, _agent in active_pairs if task_id}
    pending_task_ids = {task_id for task_id, _agent in pending_pairs if task_id}
    agent_loads = agent_dispatch_loads(
        config,
        accounting_state,
        active_statuses,
        queued_events,
        task_map,
        status=dispatch_status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_accounts = active_account_counts(config, accounting_state, active_statuses)
    pending_accounts = queued_account_counts(
        config,
        accounting_state,
        queued_events,
        task_map,
        status=dispatch_status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_resources = active_execution_resource_counts(
        accounting_state, task_map, active_statuses
    )
    pending_resources = queued_execution_resource_counts(
        config,
        accounting_state,
        queued_events,
        task_map,
        status=dispatch_status,
        exclude_event_ids=inconsistent_event_ids,
    )
    configured_resource_limits = settings.get("execution_resource_limits")
    resource_limits = (
        dict(configured_resource_limits)
        if isinstance(configured_resource_limits, Mapping)
        else {"pantheon-dev": 1}
    )
    resolver = task_resolver_for_config(config, task_map)
    active_worker_count = sum(
        1
        for worker in (state.get("workers") or {}).values()
        if str(worker.get("status") or "") in active_statuses
    )
    live_total = max(active_worker_count, max(0, int(plan.get("live_total") or 0)))
    planned_at = str(plan.get("planned_at") or utc_now())
    if activity_events is None:
        activity_events = recent_governance_activity_events(config)
    changed = False

    for raw_event in events:
        if not isinstance(raw_event, dict):
            continue
        event = deepcopy(raw_event)
        if stale_dispatch_skip_message(
            config, event, task_map, activity_events=activity_events
        ):
            continue
        event_key = str(event.get("key") or "")
        task_id = str(event.get("task_id") or "")
        target_agent = str(event.get("target_agent") or "")
        agent_id = normalize_agent_id(target_agent)
        if (
            not event_key
            or not task_id
            or not agent_id
            or not is_execution_dispatch_reason(str(event.get("reason") or ""))
            or task_id in active_task_ids
            or task_id in pending_task_ids
            or task_id in inconsistent_task_ids
            or event_key in pending_keys
        ):
            continue
        task_obj = task_map.get(task_id) if task_map else None
        if not task_obj:
            continue
        endpoint_id = str(event.get("delivery_endpoint_id") or "").strip() or None
        current_accounting_state = _runtime_state_without_queue_event_ids(
            state, inconsistent_event_ids
        )
        admission = evaluate_task_delivery_admission(
            config,
            current_accounting_state,
            task_obj,
            target_agent,
            resolver,
            status=dispatch_status,
            active_task_ids=active_task_ids,
            pending_task_ids=pending_task_ids,
            agent_loads=agent_loads,
            active_account_loads=active_accounts,
            pending_account_loads=pending_accounts,
            active_resource_loads=active_resources,
            pending_resource_loads=pending_resources,
            resource_limits=resource_limits,
            live_total=live_total,
            requested_endpoint_id=endpoint_id,
        )
        if not admission.eligible:
            continue
        req_resources = task_execution_resources(task_obj)
        account = agent_account_id(config, agent_id)
        event["delivery_endpoint_id"] = admission.endpoint_id
        event["provider"] = admission.provider_id
        if not event.get("context_files"):
            event["context_files"] = worker_execution_context_files(task_id)
        before_queue_ids = set(
            ((state.get("queue") or {}).get("events") or {}).keys()
        )
        if not _queue_delivery_event_locked(config, state, event):
            continue
        recovery_receipt_id = str(event.get("recovery_receipt_id") or "")
        if recovery_receipt_id:
            for queued_event_id, queued_record in (
                state.get("queue", {}).get("events", {}) or {}
            ).items():
                if queued_event_id in before_queue_ids:
                    continue
                intent = (
                    queued_record.get("intent")
                    if isinstance(queued_record, Mapping)
                    else None
                )
                if not isinstance(intent, Mapping) or str(
                    intent.get("event_key") or ""
                ) != event_key:
                    continue
                queued_record["recovery_receipt_id"] = recovery_receipt_id
                runtime_receipt = state.setdefault(
                    WORKER_RECOVERY_RECEIPTS_KEY, {}
                ).get(recovery_receipt_id)
                if isinstance(runtime_receipt, dict):
                    runtime_receipt["runtime_status"] = "queued"
                    replacement = runtime_receipt.get("replacement")
                    if isinstance(replacement, dict):
                        replacement["queue_event_id"] = queued_event_id
                break
        pending_keys.add(event_key)
        pending_task_ids.add(task_id)
        pending_pairs.add((task_id, agent_id))
        agent_loads.setdefault(target_agent, []).append(
            dispatch_reason_priority(str(event.get("reason") or "")) or 9
        )
        if account:
            pending_accounts[account] = pending_accounts.get(account, 0) + 1
        for res in req_resources:
            pending_resources[res] = pending_resources.get(res, 0) + 1
        state.setdefault("seen_event_keys", {})[event_key] = planned_at
        changed = True

    cursor = plan.get("dispatch_cursor")
    if cursor is not None:
        dispatcher_state = state.setdefault("ready_dispatcher", {})
        if dispatcher_state.get("dispatch_cursor") != cursor:
            dispatcher_state["dispatch_cursor"] = cursor
            changed = True
    return changed


def ready_dispatch_max_concurrent_workers(config: dict[str, Any]) -> int | None:
    max_concurrent_setting = ready_dispatch_settings(config).get("max_concurrent_workers")
    try:
        max_concurrent = int(max_concurrent_setting) if max_concurrent_setting not in (None, "") else None
    except (TypeError, ValueError):
        return None
    return max(0, max_concurrent) if max_concurrent is not None else None


def explain_dispatch_for_task(
    config: dict[str, Any],
    state: dict[str, Any],
    task_id: str,
    *,
    target_agent_filter: str | None = None,
    status: dict[str, Any] | None = None,
    live_total: int | None = None,
    activity_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serialize the same candidate decisions consumed by the scheduler."""

    status = status if isinstance(status, dict) else load_status(config)
    settings = ready_dispatch_settings(config)
    schema = config.get("schema", {})
    tasks_path = schema.get("tasks_path", "tasks")
    task_id_field = schema.get("task_id_field", "id")
    tasks = [task for task in status.get(tasks_path, []) if task.get(task_id_field)]
    task_map = task_index_from_status(config, status)
    task = task_map.get(task_id)
    if task is None:
        return {"task_id": task_id, "error": f"Task {task_id} not found", "agents": {}}
    task_resolver = task_resolver_for_config(config, task_map)
    active_statuses = normalized_status_set(settings.get("active_worker_statuses"), [])
    inconsistent_event_ids, _ = _proven_inconsistent_recovery_queue_rows(
        config,
        state,
        task_map=task_map,
        status=status,
    )
    accounting_state = _runtime_state_without_queue_event_ids(
        state, inconsistent_event_ids
    )
    _active_agents, active_pairs = active_worker_indexes(
        accounting_state, active_statuses
    )
    _pending_agents, pending_pairs, pending_keys = outstanding_delivery_indexes(
        config,
        accounting_state,
        task_map=task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_task_ids = {item for item, _agent in active_pairs if item}
    pending_task_ids = {item for item, _agent in pending_pairs if item}
    agent_loads = agent_dispatch_loads(
        config,
        accounting_state,
        active_statuses,
        task_map=task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_accounts = active_account_counts(config, accounting_state, active_statuses)
    pending_accounts = queued_account_counts(
        config,
        accounting_state,
        task_map=task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    active_resources = active_execution_resource_counts(
        accounting_state, task_map, active_statuses
    )
    pending_resources = queued_execution_resource_counts(
        config,
        accounting_state,
        task_map=task_map,
        status=status,
        exclude_event_ids=inconsistent_event_ids,
    )
    configured_resource_limits = settings.get("execution_resource_limits")
    resource_limits = (
        dict(configured_resource_limits)
        if isinstance(configured_resource_limits, Mapping)
        else {"pantheon-dev": 1}
    )
    seen = state.get("seen_event_keys")
    seen = seen if isinstance(seen, dict) else {}
    try:
        cooldown = max(0.0, float(settings.get("unchanged_task_cooldown_seconds", 900)))
    except (TypeError, ValueError):
        cooldown = 900.0
    checked_at = utc_now()
    if live_total is None:
        live_total = sum(len(pids) for pids in scan_live_worker_pids_by_agent().values())
    if activity_events is None:
        activity_events = recent_governance_activity_events(config)
    result: dict[str, Any] = {
        "task_id": task_id,
        "task_status": task.get("status"),
        "task_owner": task.get("owner"),
        "task_reviewer": task.get("reviewer"),
        "agents": {},
    }
    global_block = dispatch_global_block_reason(
        config,
        settings,
        state=state,
        live_total=live_total,
        active_task_ids=active_task_ids,
        pending_task_ids=pending_task_ids,
    )
    if global_block:
        result["global_block_reason"] = global_block

    agent_ids = list(dispatch_loop_agent_ids(config))
    for agent_id in (config.get("agents", {}) or {}):
        if agent_id not in agent_ids:
            agent_ids.append(agent_id)
    if target_agent_filter:
        wanted = normalize_agent_id(target_agent_filter)
        agent_ids = [
            agent_id
            for agent_id in agent_ids
            if agent_id == wanted
            or display_name_for(config, agent_id) == target_agent_filter
        ]
    for agent_id in agent_ids:
        target_agent = display_name_for(config, agent_id)
        if not target_agent:
            continue
        decision = review_only_owner_block(config, task, target_agent) or evaluate_dispatch_candidate(
            config,
            accounting_state,
            status,
            task,
            target_agent,
            task_resolver,
            settings=settings,
            active_task_ids=active_task_ids,
            pending_task_ids=pending_task_ids,
            pending_event_keys=pending_keys,
            agent_loads=agent_loads,
            active_account_loads=active_accounts,
            pending_account_loads=pending_accounts,
            active_resource_loads=active_resources,
            pending_resource_loads=pending_resources,
            resource_limits=resource_limits,
            seen_event_keys=seen,
            checked_at=checked_at,
            cooldown_seconds=cooldown,
            activity_events=activity_events,
        )
        trace = {
            "display_name": target_agent,
            "blocked": not bool(decision["eligible"]),
            "first_blocking_gate": decision.get("first_blocking_gate"),
            "block_reason": decision.get("block_reason"),
        }
        if decision["eligible"]:
            trace.update(
                {
                    "candidate_reason": decision["reason"],
                    "candidate_priority": decision["priority"],
                    "verdict": "eligible for the sole delivery queue",
                }
            )
        result["agents"][target_agent] = trace
    return result




RUNTIME_LOCK_HOLD_WARN_DEFAULT_SECONDS = 30.0


def record_runtime_lock_hold(
    config: dict[str, Any],
    state: dict[str, Any],
    held_since: float,
    *,
    quiet: bool = False,
) -> float:
    """Publish how long this cycle owned the exclusive runtime-admission lock.

    Every status command an auto worker runs takes the same lock shared, so this
    number is the ceiling on how long ``approve``, ``assign``, and ``note`` can
    be made to wait. Leaving it unmeasured is how a 771s hold stayed invisible
    until reviewers noticed nine-minute stalls.
    """

    held_seconds = round(max(0.0, time.monotonic() - held_since), 3)
    _record_cycle_runtime_lock_hold(held_seconds)
    supervisor_state = state.setdefault("supervisor", {})
    supervisor_state["runtime_lock_hold_seconds"] = held_seconds
    peak = supervisor_state.get("runtime_lock_hold_peak_seconds")
    if not isinstance(peak, (int, float)) or held_seconds > float(peak):
        supervisor_state["runtime_lock_hold_peak_seconds"] = held_seconds
    warn_after = float(
        config.get("supervisor", {}).get(
            "runtime_lock_hold_warn_after_seconds",
            RUNTIME_LOCK_HOLD_WARN_DEFAULT_SECONDS,
        )
    )
    exceeded = warn_after > 0 and held_seconds > warn_after
    supervisor_state["runtime_lock_hold_exceeded"] = exceeded
    if exceeded:
        console_log(
            f"runtime-admission lock held {held_seconds}s (> {warn_after}s); "
            "concurrent approve/assign/note commands queued for that long",
            quiet=quiet,
        )
    return held_seconds


def publish_cycle_metrics_to_state(
    state: dict[str, Any],
    *,
    finished_monotonic: float | None = None,
) -> dict[str, Any] | None:
    """Replace the prior bounded cycle sample and retain only scalar peaks."""

    finished = time.monotonic() if finished_monotonic is None else finished_monotonic
    snapshot = _bounded_cycle_metrics_snapshot(finished_monotonic=finished)
    if snapshot is None:
        return None
    supervisor_state = state.setdefault("supervisor", {})
    supervisor_state["last_cycle_metrics"] = snapshot
    supervisor_state["cycle_elapsed_seconds"] = snapshot["cycle_elapsed_seconds"]
    supervisor_state["cycle_elapsed_peak_seconds"] = round(
        max(
            float(supervisor_state.get("cycle_elapsed_peak_seconds", 0.0)),
            float(snapshot["cycle_elapsed_seconds"]),
        ),
        3,
    )
    cadence = snapshot.get("cadence")
    if isinstance(cadence, dict):
        overshoot = float(cadence.get("start_overshoot_seconds", 0.0))
        supervisor_state["cadence_overshoot_seconds"] = overshoot
        supervisor_state["cadence_overshoot_peak_seconds"] = round(
            max(
                float(supervisor_state.get("cadence_overshoot_peak_seconds", 0.0)),
                overshoot,
            ),
            3,
        )
    return snapshot


DELIVERY_HEALTH_OBSERVATION_PHASE = "delivery_health_observations"


def commit_delivery_health_observations(
    config: dict[str, Any],
    observations: Iterable[Mapping[str, Any]],
) -> bool:
    """Commit probe results in a transaction of their own.

    Delivery health is read-only evidence about a provider endpoint: it takes
    part in no worker or queue transition, so it must not be discarded by one.
    Committing it inside the maintenance phase meant every transition that phase
    could not prove -- a queue record the guard could not justify, a worker whose
    exact completion event had not landed yet -- also threw away that cycle's
    probe results.  Evidence expires after
    ``delivery_health.evidence_ttl_seconds``, so a sustained discard rate expires
    every lane, the dispatcher then refuses every lane for
    ``HEALTH_REFRESH_REQUIRED``, and no worker is left to change the state that
    would end it.

    This phase performs no transition, so the canonical revalidation in
    ``_run_reserved_runtime_phase`` has nothing to reject: it can only lose a
    genuine concurrent-writer CAS race, which the next cycle redoes.
    """

    return bool(
        _run_reserved_runtime_phase(
            config,
            DELIVERY_HEALTH_OBSERVATION_PHASE,
            lambda state: apply_delivery_health_observations(config, state, observations),
        )
    )


def apply_post_dispatch_maintenance(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    delivery_health_observations: Iterable[Mapping[str, Any]],
    task_state_projection_snapshot: dict[str, Any] | None,
    assistant_dev_bridge_snapshot: dict[str, Any] | None,
    quiet: bool,
) -> bool:
    """Apply slow observations after launch; their effects feed the next plan."""

    changed = bool(reconcile_runtime_on_boot(config, state))
    changed = bool(
        apply_delivery_health_observations(
            config, state, delivery_health_observations
        )
    ) or changed
    # Apply observations first, then remove any row which is not owned by the
    # current endpoint/account topology.  This order ensures even an obsolete
    # in-flight observation cannot recreate a provider-only orphan projection.
    changed = bool(reconcile_delivery_health_topology(config, state)) or changed
    changed = (
        bool(record_delivery_health_refresh_authority_consumed(config, state))
        or changed
    )
    changed = bool(reconcile_unavailable_assignments(config, state)) or changed
    changed = bool(reconcile_failure_loops(config, state)) or changed
    if isinstance(assistant_dev_bridge_snapshot, dict):
        bridge_state = assistant_dev_bridge_snapshot.get("state")
        if isinstance(bridge_state, dict):
            state["assistant_dev_bridge"] = deepcopy(bridge_state)
            changed = bool(assistant_dev_bridge_snapshot.get("changed")) or changed
    changed = bool(reconcile_queue_records(config, state)) or changed
    changed = bool(reconcile_queue_intents(config, state)) or changed
    changed = bool(maybe_auto_commit_archive(config, state)) or changed
    if isinstance(task_state_projection_snapshot, dict):
        report = task_state_projection_snapshot.get("report")
        if isinstance(report, dict):
            state.setdefault("supervisor", {})["task_state_projection"] = deepcopy(report)
            changed = bool(task_state_projection_snapshot.get("changed")) or changed
    return changed


def _flush_delivery_batch_post_launch_syncs(
    config: dict[str, Any],
    *,
    dispatch_syncs: list[tuple[dict[str, Any], str | None, str | None]],
    recovery_projection_pending: list[bool],
    quiet: bool = False,
) -> bool:
    """Commit dispatch status transitions and recovery projections once per batch."""

    batch_synced = False
    if dispatch_syncs:
        batch_synced = bool(
            _safe_phase(
                "sync_dispatched_task_status_batch_delivery",
                sync_dispatched_task_status_batch,
                config,
                dispatch_syncs,
                quiet=quiet,
                critical=True,
            )
        )
    recovery_synced = False
    ran_recovery_sync = 0
    if recovery_projection_pending and not batch_synced:
        ran_recovery_sync = 1
        recovery_synced = bool(
            _safe_phase(
                "sync_worker_recovery_projection_batch",
                sync_status_pipeline,
                config,
                quiet=quiet,
                critical=True,
            )
        )
    _record_cycle_batch_count("recovery_projection_syncs", ran_recovery_sync)
    return batch_synced or recovery_synced


def run_once(
    config: dict[str, Any],
    *,
    quiet: bool = False,
    verbose: bool = False,
    once: bool = False,
) -> bool:
    cycle_metrics: dict[str, Any] = {
        "started_monotonic": time.monotonic(),
        "phases": {},
        "batch_counts": {},
        "critical_phase_errors": [],
    }
    scheduled_sample = _SCHEDULED_CYCLE_SAMPLE.get()
    if isinstance(scheduled_sample, dict):
        cycle_metrics["cadence"] = dict(scheduled_sample)
    cycle_metrics_token = _CYCLE_METRICS.set(cycle_metrics)
    try:
        initial_runtime_snapshot = load_runtime_state_snapshot(config)
    except Exception:
        initial_runtime_snapshot = {}
    try:
        write_supervisor_pid(config)
        unblock_materialized = bool(
            _safe_phase(
                "materialize_auto_integrator_unblock_requests",
                materialize_auto_integrator_unblock_requests,
                config,
                quiet=quiet,
                critical=True,
            )
        )
        # Stamp identity in one short transaction, then plan/queue outside the
        # exclusive lock against immutable local snapshots.
        changed = _run_with_deferred_dispatch_status_syncs(
            config,
            lambda: _run_once_locked(
                config,
                quiet=quiet,
            )
        )
        changed = unblock_materialized or changed
        pruned_approvals = _safe_phase(
            "prune_stale_approvals",
            prune_stale_approvals,
            config,
            quiet=quiet,
        )
        changed = bool(pruned_approvals) or changed
        # Close the previous cycle's local worker/process observations before
        # taking planner snapshots.  A dead or completed worker must not keep
        # capacity occupied for another cycle.  This phase performs no slow
        # provider/GitHub/bridge I/O and never launches a process.
        pre_plan_poll_changed = bool(
            _safe_phase(
                "poll_workers_before_plan_reserved",
                _run_reserved_runtime_phase,
                config,
                "poll_workers_before_plan",
                lambda state: poll_workers(
                    config,
                    state,
                    activity_events=[],
                    governance_activity_events=[],
                ),
                quiet=quiet,
                critical=True,
            )
        )
        changed = pre_plan_poll_changed or changed

        # A prior cycle may have committed the runtime queue reservation and
        # crashed before writing its canonical consumer acknowledgement.  Ack
        # that exact queue+seen pair before planning so restart cannot append a
        # second row for the still-pending TaskStore intent.
        requeue_ack_changed = bool(
            _safe_phase(
                "reconcile_review_requeue_materializations_before_plan",
                reconcile_review_requeue_materializations,
                config,
                quiet=quiet,
                critical=True,
            )
        )
        changed = requeue_ack_changed or changed

        command_runtime_health = _safe_phase(
            "inspect_command_runtime_health",
            inspect_command_runtime_health,
            config,
            quiet=quiet,
            critical=True,
        )
        if not isinstance(command_runtime_health, dict):
            command_runtime_health = {
                "healthy": False,
                "checked_at": utc_now(),
                "reason": "command_runtime_health_unavailable",
                "error": "Supervisor could not produce a command-runtime health result",
            }
        runtime_health_changed = bool(
            _safe_phase(
                "record_command_runtime_health_reserved",
                _run_reserved_runtime_phase,
                config,
                "command_runtime_health",
                lambda state: record_command_runtime_health(
                    state,
                    command_runtime_health,
                ),
                quiet=quiet,
                critical=True,
            )
        )
        changed = runtime_health_changed or changed

        dispatch_status_snapshot = _safe_phase(
            "load_dispatch_status_snapshot", load_status, config, quiet=quiet,
            critical=True,
        )
        if not isinstance(dispatch_status_snapshot, dict):
            dispatch_status_snapshot = {}
        live_pid_snapshot = _safe_phase(
            "scan_live_worker_pids", scan_live_worker_pids_by_agent, quiet=quiet,
            critical=True,
        )
        if not isinstance(live_pid_snapshot, dict):
            live_pid_snapshot = {}
        live_total_snapshot = sum(
            len(pids) for pids in live_pid_snapshot.values() if isinstance(pids, list)
        )
        planning_runtime_snapshot = _safe_phase(
            "load_planning_runtime_snapshot",
            load_runtime_state_snapshot,
            config,
            quiet=quiet,
            critical=True,
        )
        if not isinstance(planning_runtime_snapshot, dict):
            planning_runtime_snapshot = {}
        dispatch_queue_snapshot = queue_events(planning_runtime_snapshot)
        dispatch_plan = (
            _safe_phase(
                "build_dispatch_plan",
                build_dispatch_plan,
                config,
                planning_runtime_snapshot,
                dispatch_status_snapshot,
                dispatch_queue_snapshot,
                live_total=live_total_snapshot,
                quiet=quiet,
                critical=True,
            )
            if command_runtime_health.get("healthy") is True
            else {
                "planned_at": utc_now(),
                "events": [],
                "live_total": live_total_snapshot,
                "health_refresh_targets": [],
                "global_block_reason": command_runtime_dispatch_block_reason(
                    {"supervisor": {"command_runtime_health": command_runtime_health}}
                ),
            }
        )
        if not isinstance(dispatch_plan, dict):
            dispatch_plan = {"events": []}
        for task, message in dispatch_plan.get("review_holds", []):
            changed = bool(_safe_phase(
                "reviewer_authored_head", persist_reviewer_authored_head_hold,
                config, task, message, quiet=quiet, critical=True,
            )) or changed
        dispatch_changed = bool(
            _safe_phase(
                "dispatch_plan_transaction",
                _run_dispatch_plan_transaction,
                config,
                lambda state: (
                    False
                    if watchdog_safe_mode_active(state)
                    else reserve_dispatch_plan(config, state, dispatch_plan)
                ),
                quiet=quiet,
                critical=True,
            )
        )
        changed = dispatch_changed or changed
        requeue_ack_changed = bool(
            _safe_phase(
                "reconcile_review_requeue_materializations_after_reserve",
                reconcile_review_requeue_materializations,
                config,
                quiet=quiet,
                critical=True,
            )
        )
        changed = requeue_ack_changed or changed
        process_changed = False
        max_delivery_launches = max(
            0,
            int(ready_dispatch_settings(config).get("max_dispatches_per_tick", 4) or 0),
        )
        queued_health_refresh_demand: list[dict[str, str]] = []
        # This cache is intentionally scoped to one supervisor cycle.  It
        # provides one exact remote base per repository without creating a
        # second persisted source of truth alongside worker leases.
        worker_base_snapshots: dict[str, dict[str, str]] = {}
        delivery_batch_dispatches: list[tuple[dict[str, Any], str | None, str | None]] = []
        delivery_batch_recovery_pending: list[bool] = []
        batch_dispatch_token = _DELIVERY_BATCH_DISPATCH_SYNCS.set(delivery_batch_dispatches)
        batch_recovery_token = _DELIVERY_BATCH_RECOVERY_PROJECTION_PENDING.set(
            delivery_batch_recovery_pending
        )
        try:
            for _delivery_index in range(max_delivery_launches):
                delivery_outcome: dict[str, bool] = {}
                delivery_changed = bool(
                    _safe_phase(
                        "process_queue_reserved",
                        _run_reserved_runtime_phase,
                        config,
                        "process_queue",
                        lambda state: (
                            False
                            if watchdog_safe_mode_active(state)
                            else process_queue(
                                config,
                                state,
                                delivery_outcome=delivery_outcome,
                                health_refresh_demand=queued_health_refresh_demand,
                                worker_base_snapshots=worker_base_snapshots,
                            )
                        ),
                        quiet=quiet,
                        critical=True,
                    )
                )
                process_changed = delivery_changed or process_changed
                if not delivery_changed or not delivery_outcome.get("launched", False):
                    break
        finally:
            _DELIVERY_BATCH_RECOVERY_PROJECTION_PENDING.reset(batch_recovery_token)
            _DELIVERY_BATCH_DISPATCH_SYNCS.reset(batch_dispatch_token)
            batch_sync_changed = _flush_delivery_batch_post_launch_syncs(
                config,
                dispatch_syncs=delivery_batch_dispatches,
                recovery_projection_pending=delivery_batch_recovery_pending,
                quiet=quiet,
            )
            process_changed = batch_sync_changed or process_changed
        changed = process_changed or changed

        # Slow observation/maintenance follows launch and feeds the next cycle.
        maintenance_runtime_snapshot = _safe_phase(
            "load_maintenance_runtime_snapshot",
            load_runtime_state_snapshot,
            config,
            quiet=quiet,
        )
        if not isinstance(maintenance_runtime_snapshot, dict):
            maintenance_runtime_snapshot = {}
        bridge_runtime_scratch: dict[str, Any] = {}
        bridge_drain_changed = bool(
            _safe_phase(
                "drain_assistant_dev_packet_inbox",
                drain_assistant_dev_packet_inbox,
                config,
                bridge_runtime_scratch,
                quiet=quiet,
            )
        )
        bridge_state = bridge_runtime_scratch.get("assistant_dev_bridge")
        bridge_snapshot = (
            {"changed": bridge_drain_changed, "state": deepcopy(bridge_state)}
            if isinstance(bridge_state, dict)
            else None
        )
        # Bridge materialization is a canonical mutation even if its optional
        # runtime-observability snapshot loses a later CAS race.  Report the
        # cycle as changed so callers never treat a successfully drained packet
        # as an idle supervisor pass.
        changed = bridge_drain_changed or changed
        _safe_phase(
            "continue_or_skip_empty",
            continue_or_skip_empty,
            THIS_DIR.parent,
            quiet=quiet,
        )
        probe_targets = list(queued_health_refresh_demand)
        for target in dispatch_plan.get("health_refresh_targets", []):
            if target not in probe_targets:
                probe_targets.append(target)
        delivery_health_observations = probe_demanded_delivery_health(
            config,
            probe_targets,
            quiet=quiet,
            state=maintenance_runtime_snapshot,
        )
        task_state_projection_snapshot = _safe_phase(
            "prefetch_task_state_projection",
            prefetch_task_state_projection,
            config,
            maintenance_runtime_snapshot,
            quiet=quiet,
        )
        # Delivery health is read-only evidence about a provider endpoint: it
        # takes part in no worker or queue transition, so it must not be
        # discarded by one.  Committing it in the maintenance phase meant every
        # rejected transition there -- a queue record the guard could not prove,
        # a worker whose exact completion event had not landed yet -- also threw
        # away that cycle's probe results.  Evidence expires after
        # delivery_health.evidence_ttl_seconds, so a sustained discard rate
        # expires every lane and the dispatcher then refuses every lane for
        # HEALTH_REFRESH_REQUIRED, with no worker left to change the state that
        # would end it.  Commit the observations in their own short transaction
        # first; the topology reconcile below still runs afterwards and still
        # sees them, because that phase reloads runtime state.
        health_changed = bool(
            _safe_phase(
                "apply_delivery_health_observations",
                commit_delivery_health_observations,
                config,
                delivery_health_observations,
            )
        )
        changed = health_changed or changed
        attempted_dispatch_events = {
            str(ev.get("event_id") or "").strip()
            for ev, _rid, _ws in delivery_batch_dispatches
            if str(ev.get("event_id") or "").strip()
        }
        attempted_dispatch_token = _CYCLE_ATTEMPTED_DISPATCH_EVENT_IDS.set(
            attempted_dispatch_events
        )
        try:
            maintenance_changed = bool(
                _safe_phase(
                    "apply_post_dispatch_maintenance",
                    _run_reserved_runtime_phase,
                    config,
                    "post_dispatch_maintenance",
                    lambda state: apply_post_dispatch_maintenance(
                        config,
                        state,
                        # Already committed above in its own transaction.
                        delivery_health_observations=(),
                        task_state_projection_snapshot=task_state_projection_snapshot,
                        assistant_dev_bridge_snapshot=bridge_snapshot,
                        quiet=quiet,
                    ),
                    quiet=quiet,
                )
            )
        finally:
            _CYCLE_ATTEMPTED_DISPATCH_EVENT_IDS.reset(attempted_dispatch_token)
        changed = maintenance_changed or changed
        prune_changed = bool(
            _safe_phase(
                "prune_worktrees_reserved",
                _run_reserved_runtime_phase,
                config,
                "prune_worktrees",
                lambda state: _run_reserved_worktree_prunes(config, state),
                quiet=quiet,
            )
        )
        changed = prune_changed or changed
        finalized = bool(
            _safe_phase(
                "finalize_runtime_cycle",
                _run_with_deferred_dispatch_status_syncs,
                config,
                lambda: _finalize_runtime_cycle_locked(
                    config,
                    quiet=quiet,
                    critical_phase_errors=tuple(
                        cycle_metrics.get("critical_phase_errors", [])
                    ),
                ),
                quiet=quiet,
                critical=True,
            )
        )
        changed = finalized or changed
        postlock_state = _safe_phase(
            "load_postlock_runtime_snapshot",
            load_runtime_state_snapshot,
            config,
            quiet=quiet,
        )
        if isinstance(postlock_state, dict):
            _safe_phase(
                "log_runtime_summary",
                lambda: log_runtime_summary(
                    postlock_state,
                    safe_load_approval_state(config),
                    changed=changed,
                    quiet=quiet,
                    verbose=verbose,
                    previous_heartbeat=(
                        (initial_runtime_snapshot.get("supervisor") or {}).get(
                            "last_heartbeat_at"
                        )
                        if isinstance(initial_runtime_snapshot, dict)
                        else None
                    ),
                    warn_after_seconds=float(
                        config.get("supervisor", {}).get(
                            "heartbeat_warn_after_seconds",
                            10.0,
                        )
                    ),
                    once=once,
                ),
                quiet=quiet,
            )
        _safe_phase(
            "persist_complete_cycle_metrics",
            persist_complete_cycle_metrics,
            config,
            quiet=quiet,
        )
        return changed
    finally:
        _CYCLE_METRICS.reset(cycle_metrics_token)


def sync_task_state_projection(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Reconcile the durable task journal with its derived board projection.

    The V2 journal is authoritative.  This phase verifies its derived JSON
    projection once and repairs only that projection; it never imports state
    from a retired format or a second authority.
    """

    runtime_env = task_state_store_runtime_env(config)
    raw_event_log = str(runtime_env.get("PANTHEON_TASK_STATE_EVENT_LOG") or "").strip()
    if not raw_event_log:
        return False

    checked_at = utc_now()
    event_log = Path(raw_event_log)
    status_file = config_path(config, "status_file", "ai-status.json")
    supervisor_state = state.setdefault("supervisor", {})
    previous = supervisor_state.get("task_state_projection")
    previous = previous if isinstance(previous, dict) else {}

    try:
        with canonical_task_state_lock_file(status_file, shared=False):
            file_state = load_json(status_file, default={})
            if not isinstance(file_state, dict):
                raise RuntimeError("task state projection must be a JSON object")
            snapshot = rewrite_task_state_store.load_snapshot(event_log)
            if not snapshot["event_count"]:
                raise RuntimeError("authoritative task-state journal is empty")
            canonical_state = snapshot["state"]
            repaired = (
                rewrite_task_state_store.sha256_json(file_state)
                != snapshot["state_sha256"]
            )
            if repaired:
                write_json(status_file, canonical_state)
                file_state = load_json(status_file, default={})
            report = rewrite_task_state_store.verify_snapshot(snapshot, file_state)
            caught_up = bool(report["ok"])
            if not caught_up:
                raise RuntimeError(
                    "task-state projection remains divergent after reconciliation"
                )

        supervisor_state["task_state_projection"] = {
            "mode": "authoritative",
            "ok": True,
            "event_log": str(event_log),
            "last_checked_at": checked_at,
            "last_success_at": checked_at,
            "last_error": None,
            # Parity after reconciliation, not "a write happened".
            "caught_up": caught_up,
            "repaired": repaired,
            **report,
        }
        return repaired
    except Exception as exc:  # per-phase isolation keeps the incumbent loop observable
        failure = {
            "mode": "authoritative",
            "ok": False,
            "event_log": str(event_log),
            "last_checked_at": checked_at,
            "last_error": f"{type(exc).__name__}: {exc}",
            # Parity was never established this cycle, and no repair is claimed.
            "caught_up": False,
            "repaired": False,
        }
        for key in (
            "event_count",
            "last_event_id",
            "projected_state_sha256",
            "expected_state_sha256",
            "last_success_at",
        ):
            if key in previous:
                failure[key] = previous[key]
        supervisor_state["task_state_projection"] = failure
        console_log(
            f"task-state projection reconciliation failed: {failure['last_error']}",
            quiet=SUPERVISOR_LOG_QUIET,
        )
        return False


def prefetch_task_state_projection(
    config: dict[str, Any],
    runtime_snapshot: dict[str, Any],
) -> dict[str, Any] | None:
    """Reconcile the task projection before runtime admission.

    Authoritative journal validation takes the canonical task lock and may need
    to repair its derived JSON projection. Keeping that wait outside the
    exclusive runtime lock lets worker-lease commands continue validating
    admission while this independent state plane reaches parity.
    """

    previous = (
        (runtime_snapshot.get("supervisor") or {}).get("task_state_projection")
        if isinstance(runtime_snapshot, dict)
        else None
    )
    scratch = {
        "supervisor": {
            **(
                {"task_state_projection": deepcopy(previous)}
                if isinstance(previous, dict)
                else {}
            )
        }
    }
    changed = sync_task_state_projection(config, scratch)
    report = scratch["supervisor"].get("task_state_projection")
    if not isinstance(report, dict):
        return None
    return {
        "changed": bool(changed),
        "report": deepcopy(report),
    }


def _safe_phase(
    name: str,
    fn,
    *args,
    quiet: bool = False,
    critical: bool = False,
    **kwargs,
):
    """Run one supervisor cycle phase in isolation.

    Supervisor Authority V2 failure isolation: a
    failure in one phase must degrade only that phase, never abort the whole
    cycle. Historically the cycle body was a single flat ``try`` over ~30
    independent phases, so one raise (e.g. a missing activity-log archive)
    short-circuited dispatch/finalize/archive and crash-looped the supervisor
    for hours. Wrapping each phase turns that total outage into a one-line,
    self-describing degradation of a single subsystem.

    Returns the phase result, or ``None`` if the phase raised.
    """
    started = time.monotonic()
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - deliberate per-phase isolation
        if critical:
            metrics = _CYCLE_METRICS.get()
            if isinstance(metrics, dict):
                errors = metrics.setdefault("critical_phase_errors", [])
                if isinstance(errors, list):
                    errors.append(f"{name}:{type(exc).__name__}:{exc}")
        console_log(
            f"cycle phase '{name}' failed: {type(exc).__name__}: {exc}; "
            "other phases continue",
            quiet=quiet,
        )
        return None
    finally:
        _record_cycle_phase_elapsed(name, time.monotonic() - started)


def _run_once_locked(
    config: dict[str, Any],
    *,
    quiet: bool = False,
) -> bool:
    lock_held_since = time.monotonic()
    loop_started_at = utc_now()
    state = load_runtime_state(config)
    stamp_supervisor_runtime_state(
        config,
        state,
        heartbeat_at=loop_started_at,
        lifecycle="running",
        loop_started_at=loop_started_at,
    )
    save_runtime_state(config, state)
    changed = False
    try:
        changed = normalize_runtime_delivery_health(state) or changed
        if watchdog_safe_mode_active(state):
            changed = _safe_phase("record_watchdog_safe_mode_observed", record_watchdog_safe_mode_observed, config, state, loop_started_at, quiet=quiet) or changed

        record_runtime_lock_hold(config, state, lock_held_since, quiet=quiet)
        _record_cycle_batch_count(
            "dispatch_status_mutations",
            len(_DEFERRED_DISPATCH_STATUS_SYNCS.get() or []),
        )
        _record_cycle_batch_count(
            "runtime_activity_events",
            len(_DEFERRED_ACTIVITY_EVENTS.get() or []),
        )
        save_runtime_state(config, state)
        return changed
    except Exception as exc:
        loop_finished_at = utc_now()
        stamp_supervisor_runtime_state(
            config,
            state,
            heartbeat_at=loop_finished_at,
            lifecycle="degraded",
            loop_finished_at=loop_finished_at,
            loop_error=f"{type(exc).__name__}: {exc}",
        )
        record_runtime_lock_hold(config, state, lock_held_since, quiet=quiet)
        _record_cycle_batch_count(
            "dispatch_status_mutations",
            len(_DEFERRED_DISPATCH_STATUS_SYNCS.get() or []),
        )
        _record_cycle_batch_count(
            "runtime_activity_events",
            len(_DEFERRED_ACTIVITY_EVENTS.get() or []),
        )
        publish_cycle_metrics_to_state(state)
        save_runtime_state(config, state)
        raise


def run_supervisor_cycle(
    config: dict[str, Any],
    *,
    quiet: bool = False,
    verbose: bool = False,
) -> bool:
    try:
        return run_once(config, quiet=quiet, verbose=verbose, once=False)
    except Exception as exc:
        console_log(
            f"supervisor cycle failed: {type(exc).__name__}: {exc}; continuing after next poll",
            quiet=quiet,
        )
        return False


def _run_reserved_worktree_prunes(
    config: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Prune ordinary orphaned and inactive worker worktrees.

    Also refreshes the host free-space reading that gates new dispatch, so
    the gate follows the cleanup that runs in the same phase.
    """

    changed = prune_orphan_worktrees(
        config,
        state,
        sweep_worker_temp=True,
        reclaim_codex_catalog=True,
    )
    changed = (
        cleanup_inactive_worker_worktrees(
            config,
            state,
            reclaim_codex_catalog=True,
        )
        or changed
    )
    try:
        return refresh_host_storage(config, state) or changed
    except Exception:  # a failed free-space reading keeps the previous gate
        return changed


def _finalize_runtime_cycle_locked(
    config: dict[str, Any],
    *,
    quiet: bool,
    critical_phase_errors: tuple[str, ...] = (),
) -> bool:
    """Commit post-I/O queue reconciliation and the truthful cycle heartbeat."""

    state = load_runtime_state(config)
    changed = bool(
        _safe_phase(
            "reconcile_queue_records_post_io",
            reconcile_queue_records,
            config,
            state,
            quiet=quiet,
        )
    )
    changed = bool(
        _safe_phase(
            "reconcile_queue_intents_post_io",
            reconcile_queue_intents,
            config,
            state,
            quiet=quiet,
        )
    ) or changed
    _safe_phase(
        "trim_worker_history",
        trim_worker_history,
        state,
        int(config.get("supervisor", {}).get("max_worker_history", 200)),
        quiet=quiet,
    )
    _safe_phase(
        "trim_seen_events",
        trim_seen_events,
        state,
        int(ready_dispatch_settings(config).get("seen_event_history_limit", 2000)),
        quiet=quiet,
    )
    active_statuses = {
        str(value).strip().lower()
        for value in ready_dispatch_settings(config).get("active_worker_statuses", [])
    }
    protected_queue_event_ids = {
        str(worker.get("queue_event_id") or "").strip()
        for worker in (state.get("workers") or {}).values()
        if isinstance(worker, Mapping)
        and str(worker.get("status") or "").strip().lower() in active_statuses
        and str(worker.get("queue_event_id") or "").strip()
    }
    removed_queue_records = _safe_phase(
        "trim_terminal_queue_records",
        trim_terminal_queue_records,
        state,
        int(ready_dispatch_settings(config).get("terminal_queue_history_limit", 200)),
        protected_event_ids=protected_queue_event_ids,
        quiet=quiet,
    )
    changed = bool(removed_queue_records) or changed
    loop_finished_at = utc_now()
    loop_error = (
        "critical phase failures: " + "; ".join(critical_phase_errors)
        if critical_phase_errors
        else None
    )
    stamp_supervisor_runtime_state(
        config,
        state,
        heartbeat_at=loop_finished_at,
        lifecycle="degraded" if loop_error else "running",
        loop_finished_at=loop_finished_at,
        loop_error=loop_error,
    )
    save_runtime_state(config, state)
    return changed


def persist_complete_cycle_metrics(config: dict[str, Any]) -> bool:
    """Persist the complete post-lock cycle sample in one short transaction."""

    with _measured_runtime_state_lock(config):
        state = load_runtime_state(config)
        snapshot = publish_cycle_metrics_to_state(
            state,
            finished_monotonic=time.monotonic(),
        )
        if snapshot is None:
            return False
        supervisor_state = state.setdefault("supervisor", {})
        longest_hold = round(
            max(
                0.0,
                float(snapshot.get("runtime_lock_hold_seconds", 0.0)),
            ),
            3,
        )
        supervisor_state["runtime_lock_hold_seconds"] = longest_hold
        supervisor_state["runtime_lock_hold_peak_seconds"] = round(
            max(
                longest_hold,
                float(supervisor_state.get("runtime_lock_hold_peak_seconds", 0.0)),
            ),
            3,
        )
        save_runtime_state(config, state)
    return True


def run_deadline_scheduler(
    cycle: Any,
    poll_interval: float,
    *,
    sleep: Any = time.sleep,
    monotonic: Any = time.monotonic,
    on_cycle_complete: Any | None = None,
    max_cycles: int | None = None,
) -> None:
    """Run cycles on an anchored monotonic deadline without catch-up spinning.

    The first cycle is immediate.  Every later target is derived from that
    monotonic schedule, so work consumes the interval instead of being followed
    by another full sleep.  If work spans one or more deadlines, those missed
    starts are skipped in one arithmetic step and the next cycle waits for the
    first future deadline.  This makes overrun behavior deterministic and
    prevents an overloaded supervisor from entering a zero-sleep busy loop.
    """

    interval = float(poll_interval)
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("poll_interval must be a finite positive number")
    if max_cycles is not None and max_cycles < 0:
        raise ValueError("max_cycles cannot be negative")

    deadline = float(monotonic())
    skipped_before_start = 0
    completed = 0
    while max_cycles is None or completed < max_cycles:
        before_sleep = float(monotonic())
        sleep_seconds = max(0.0, deadline - before_sleep)
        if sleep_seconds > 0:
            sleep(sleep_seconds)
        started = float(monotonic())
        cadence_sample = {
            "scheduled_deadline": deadline,
            "start_overshoot_seconds": max(0.0, started - deadline),
            "skipped_deadlines_before_start": skipped_before_start,
        }
        token = _SCHEDULED_CYCLE_SAMPLE.set(cadence_sample)
        try:
            cycle()
        finally:
            _SCHEDULED_CYCLE_SAMPLE.reset(token)
        finished = float(monotonic())
        next_deadline = deadline + interval
        skipped = 0
        if next_deadline < finished:
            skipped = int(math.floor((finished - next_deadline) / interval)) + 1
            next_deadline += skipped * interval
        completion = {
            **cadence_sample,
            "cycle_elapsed_seconds": max(0.0, finished - started),
            "sleep_before_start_seconds": sleep_seconds,
            "skipped_deadlines_after_cycle": skipped,
            "next_deadline": next_deadline,
        }
        if on_cycle_complete is not None:
            try:
                on_cycle_complete(completion)
            except Exception as exc:  # telemetry must never terminate scheduling
                console_log(
                    "scheduler completion telemetry failed: "
                    f"{type(exc).__name__}: {exc}; future cycles continue",
                    quiet=SUPERVISOR_LOG_QUIET,
                )
        deadline = next_deadline
        skipped_before_start = skipped
        completed += 1


def publish_scheduler_cadence_completion(
    config: dict[str, Any],
    sample: Mapping[str, Any],
) -> bool:
    """Persist cadence telemetry without delaying the next scheduler cycle."""

    try:
        # ``runtime_state_update`` owns one read-modify-write lock.  Do not
        # call load_runtime_state/save_runtime_state inside a separately held
        # runtime lock: both acquire that same sidecar and can self-deadlock.
        with runtime_state_update(config, nonblocking=True) as state:
            supervisor_state = state.setdefault("supervisor", {})
            elapsed = round(
                max(0.0, float(sample.get("cycle_elapsed_seconds", 0.0))), 3
            )
            supervisor_state["scheduler_cycle_elapsed_seconds"] = elapsed
            supervisor_state["scheduler_cycle_elapsed_peak_seconds"] = round(
                max(
                    elapsed,
                    float(
                        supervisor_state.get(
                            "scheduler_cycle_elapsed_peak_seconds", 0.0
                        )
                    ),
                ),
                3,
            )
            supervisor_state["cadence_skipped_deadlines"] = max(
                0,
                int(sample.get("skipped_deadlines_after_cycle", 0)),
            )
            supervisor_state["cadence_next_deadline_monotonic"] = round(
                float(sample.get("next_deadline", 0.0)),
                6,
            )
    except LockContentionError:
        # Completion samples are observability only. The next scheduler cycle
        # must never wait behind an unrelated runtime writer to publish them.
        return False
    return True


def export_worker_dependency_python(config: Mapping[str, Any]) -> None:
    """Hand workers the shared test interpreter (scripts/dev/ensure_worker_test_python.py).

    Adapters copy this process's environment into every worker, so one export
    here reaches all of them. An explicit operator setting wins, and a missing
    interpreter is skipped rather than handed out.
    """
    configured = str((config.get("worker_runtime") or {}).get("dependency_python") or "").strip()
    if not configured or os.environ.get("PANTHEON_DEPENDENCY_PYTHON"):
        return
    interpreter = Path(configured).expanduser()
    if interpreter.is_file():
        os.environ["PANTHEON_DEPENDENCY_PYTHON"] = str(interpreter)


def main() -> int:
    global SUPERVISOR_LOG_QUIET
    args = parse_args()
    SUPERVISOR_LOG_QUIET = args.quiet
    config = load_config(args.config)
    install_stall_trace_handler()
    validate_supervisor_launch_authority(config, supervisor_path=Path(__file__))
    validate_provider_accounts(config)
    check_status_root_consistency(config, allow_isolated=args.allow_isolated_status_root)
    export_worker_dependency_python(config)
    if args.request_delivery_health_refresh:
        with runtime_state_update(config) as state:
            request_delivery_health_refresh(state)
        console_log(
            "recorded an explicit delivery-health refresh request for the "
            "next supervisor cycle",
            quiet=args.quiet,
        )
        return 0
    if not acquire_singleton_lock(config):
        console_log(
            "another supervisor already holds the singleton lock; exiting without "
            "touching shared state",
            quiet=args.quiet,
        )
        return 0
    terminate_other_supervisors(config)
    atexit.register(clear_supervisor_pid, config)
    write_supervisor_pid(config)
    bootstrap_supervisor_runtime_state(
        config,
        lifecycle="starting",
    )
    poll_interval, poll_source = resolve_poll_interval(
        config,
        cli_value=args.poll_interval,
        allow_fast_poll=args.allow_fast_poll,
    )
    console_log(
        f"starting supervisor pid={os.getpid()} poll_interval={poll_interval:.1f}s "
        f"source={poll_source} config={args.config}",
        quiet=args.quiet,
    )
    if args.once:
        run_once(
            config,
            quiet=args.quiet,
            verbose=args.verbose,
            once=True,
        )
        return 0
    def scheduled_cycle() -> bool:
        return run_supervisor_cycle(
            config,
            quiet=args.quiet,
            verbose=args.verbose,
        )

    run_deadline_scheduler(
        scheduled_cycle,
        poll_interval,
        on_cycle_complete=lambda sample: publish_scheduler_cadence_completion(
            config,
            sample,
        ),
    )


if __name__ == "__main__":
    raise SystemExit(main())
