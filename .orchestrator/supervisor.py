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
    LockContentionError,
    _activity_source_payload,
    _recent_activity_sources_unlocked,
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
    new_runtime_id,
    first_symlink_component,
    normalize_agent_id,
    normalize_github_repo_slug,
    task_branch_matches,
    is_github_cli_auth_failure,
    resolved_coordinator_status_root,
    config_status_root,
    status_command_runtime_record_from_env,
    status_command_runtime_env,
    task_state_store_runtime_env,
    summarize_failure_reason,
    utc_now,
    WORKER_PROCESS_GENERATION_SCHEMA_VERSION,
    worker_process_generation_id,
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
from rewrite import dev_closeout as rewrite_dev_closeout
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
    has_bound_pr_approval,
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
    prune_runtime_worker_recovery_receipts,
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
_DEFERRED_RECOVERY_PROJECTION_SYNC: ContextVar[
    dict[str, bool] | None
] = ContextVar("deferred_recovery_projection_sync", default=None)
_DEFERRED_RECOVERY_MATERIALIZATIONS: ContextVar[
    list[dict[str, Any]] | None
] = ContextVar("deferred_recovery_materializations", default=None)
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
# Upper bound for one ai_status.py child.  A status command that cannot finish
# (for example because it waits on a lock) must fail, never stall the caller.
STATUS_COMMAND_TIMEOUT_SECONDS = 120.0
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


def _run_status_command(
    argv: list[str], *, cwd: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one status command; report a timeout as an ordinary failure."""

    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            env=env,
            timeout=STATUS_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            argv,
            124,
            stdout="",
            stderr=f"status command timed out after {STATUS_COMMAND_TIMEOUT_SECONDS:g}s",
        )


@contextmanager
def deferred_dispatch_status_syncs(
    collected: list[tuple[dict[str, Any], str | None, str | None]],
):
    """Collect dispatch status syncs for a caller that owns runtime admission.

    The status child needs that lock too, so the caller must pass ``collected``
    to ``sync_dispatched_task_status_batch`` only after releasing it.
    """

    token = _DEFERRED_DISPATCH_STATUS_SYNCS.set(collected)
    try:
        yield collected
    finally:
        _DEFERRED_DISPATCH_STATUS_SYNCS.reset(token)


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
    run_persona_tool_gap_pump(repo_root, settings, state)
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
    for event in queued_events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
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
    for event in queued_events:
        if not isinstance(event, Mapping):
            continue
        event_id = str(event.get("event_id") or "")
        if not event_id or event_id in active_queue_event_ids:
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




def _provider_delivery_mode(config: dict[str, Any], provider_id: str) -> str:
    provider = provider_config_for(config, provider_id)
    return str(provider.get("delivery_mode") or provider_id).strip().lower()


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
            # Antigravity usage is requested by dispatch or recovery, never by idle polling.
            if _provider_delivery_mode(config, endpoint.provider_id) == "antigravity":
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
                result = _run_status_command(
                    [
                        sys.executable,
                        str(script),
                        "reopen",
                        str(valid["source_task_id"]),
                        reopen_message,
                    ],
                    cwd=str(status_root),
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


def _merge_delivery_health_targets(
    targets: dict[str, dict[str, Any]],
    demands: Iterable[Mapping[str, Any]],
    limit: int,
) -> None:
    """Keep first-demand order, including capacity upgrades after the cap."""
    for raw in demands:
        if not isinstance(raw, Mapping) or raw.get("scope") != "endpoint":
            continue
        endpoint_id = normalize_agent_id(str(raw.get("id") or ""))
        if not endpoint_id:
            continue
        if endpoint_id not in targets:
            if len(targets) >= limit:
                continue
            targets[endpoint_id] = {"scope": "endpoint", "id": endpoint_id}
        if raw.get("check_capacity"):
            targets[endpoint_id]["check_capacity"] = True


def _revalidate_deferred_health_targets(
    config: dict[str, Any],
    targets: list[dict[str, Any]],
    planned: Mapping[str, Any],
    current: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Narrow the original plan without refilling slots or reissuing refresh authority."""
    endpoints = {e.endpoint_id: e for e in _configured_delivery_endpoints(config)}
    before = runtime_delivery_health(planned)
    health = runtime_delivery_health(current)
    endpoint_health = _admission_health_records(health, "endpoints")
    account_health = _admission_health_records(health, "accounts")
    now = datetime.now(timezone.utc)
    result = []
    for target in targets:
        endpoint = endpoints.get(target["id"])
        if endpoint is None:
            continue
        # The plan may carry a one-shot startup or Human/Ops refresh, already
        # consumed by maintenance. It cannot override a *new* cooldown.
        if (
            before["endpoints"].get(endpoint.endpoint_id) != health["endpoints"].get(endpoint.endpoint_id)
            or before["accounts"].get(endpoint.account_id) != health["accounts"].get(endpoint.account_id)
        ):
            _, due = rewrite_dispatch_admission.health_gate_for_endpoint(
                endpoint_id=endpoint.endpoint_id,
                account_id=endpoint.account_id,
                endpoint_health=endpoint_health,
                account_health=account_health,
                now=now,
            )
            if due is None:
                continue
        result.append(target)
    return result


def probe_demanded_delivery_health(
    config: dict[str, Any],
    demands: Iterable[Mapping[str, Any]],
    *,
    quiet: bool,
    state: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Observe only exact endpoints requested by the pure evaluator.

    A stale lane stays closed until a fresh observation is committed and
    queue admission is re-evaluated. Healthy lanes launch first. Account
    capacity is evidenced through the endpoint that made the request; there
    is no separate account probe or old pause-recovery scheduler.
    """

    max_refresh = delivery_health_settings(config)["refresh_max_per_cycle"]
    requests: dict[str, dict[str, Any]] = {}
    _merge_delivery_health_targets(requests, demands, max_refresh)

    health = runtime_delivery_health(state) if state is not None else {}
    observations: list[dict[str, Any]] = []
    for endpoint_id, target in requests.items():
        check_capacity = bool(target.get("check_capacity"))
        provider_id = agent_provider_key(config, endpoint_id)
        account_id = provider_account_id(config, provider_id)
        if not provider_id or not account_id:
            continue
        delivery_mode = _provider_delivery_mode(config, provider_id)
        if delivery_mode == "claude_cli" and not check_capacity:
            account = rewrite_provider_health.account_health_entry(health, account_id)
            if account["state"] == "unknown":
                for key in health.get("accounts", {}):
                    if normalize_agent_id(key) == account_id:
                        account = rewrite_provider_health.account_health_entry(health, key)
                        break
            check_capacity = (
                account["state"] != "healthy"
                or account.get("reason_kind") in {
                    "quota_terminal", "quota", "quota_reached", "capacity", "capacity_retryable",
                }
                or bool(account.get("quota_reset_at"))
            )
        probe_kwargs: dict[str, Any] = {"force": True}
        if check_capacity or delivery_mode == "antigravity":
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
        ".orchestrator/skills/worker-artifact-scope-preflight.md",
        ".orchestrator/skills/worker-anchor-commit.md",
        ".orchestrator/skills/task-closeout-finalization.md",
    ):
        if (THIS_DIR.parent / relative_path).is_file():
            files.append(relative_path)
    files.append("ai-status.json")
    return files


def build_request(
    config: dict[str, Any],
    event: dict[str, Any],
    *,
    agent_id_override: str | None = None,
) -> DeliveryRequest:
    logical_agent = agent_config_for(config, event["target_agent"])
    agent = agent_config_for(config, agent_id_override or event["target_agent"])
    metadata = dict(event.get("metadata", {}) or {})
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
    if "task_generation" in event:
        metadata.setdefault("task_generation", event.get("task_generation"))
    recovery_receipt_id = str(event.get("recovery_receipt_id") or "").strip()
    if recovery_receipt_id and not str(metadata.get("recovery_receipt_id") or "").strip():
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
    if event.get("reason") in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}:
        message += (
            "\nOwner 在大量寫碼前與 handoff 前都要執行 `git diff --name-only origin/dev`，"
            "連同預計修改及未追蹤檔案比對目前 task 的 artifacts。\n"
            "缺少必要路徑時立即停下，用下列命令提出 requested_artifacts 申請，每個精確的倉庫相對路徑各傳一個參數。\n"
            f'`AI_NAME={display_name_for(config, logical_agent_id)} "$PANTHEON_COMMAND_ROOT/scripts/ai-status.sh" '
            'blocker "$TASK" "<reason>" Human/Ops artifact-contract "<path>"`。獲准並重新開工後再比對。\n'
            "平行任務初始契約未含 docs/operations/storage-manifest.json 時禁止自行修改該檔。"
            "涉及寫入變更時，將完整 runtime budget、建議條目與 manifest_sync_required=true "
            "寫入 docs/deployment/evidence/<TASK-ID>/evidence.json，交由單一任務統一登錄。\n"
        )
    continuation_receipt_id = recovery_receipt_id
    if not continuation_receipt_id and isinstance(event_task, Mapping):
        task_recovery_pointer = event_task.get(WORKER_RECOVERY_TASK_KEY)
        if (
            isinstance(task_recovery_pointer, Mapping)
            and str(task_recovery_pointer.get("status") or "")
            in {"reassigned", "materialized"}
        ):
            continuation_receipt_id = str(
                task_recovery_pointer.get("receipt_id") or ""
            ).strip()
    if continuation_receipt_id and config.get("paths", {}).get("status_file"):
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
                receipt_id=continuation_receipt_id,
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


class DirectLaunchRuntimeConflict(StaleDispatchBeforeLaunch):
    """Committed runtime state or an unadopted reservation blocks direct launch."""


def _pending_runtime_phase_launch_reservation(state: Mapping[str, Any]) -> str | None:
    supervisor_state = state.get("supervisor")
    if not isinstance(supervisor_state, Mapping):
        return None
    reservations = supervisor_state.get("runtime_phase_reservations")
    if not isinstance(reservations, Mapping):
        return None
    for phase_name, reservation in reservations.items():
        if not isinstance(reservation, Mapping):
            continue
        if (
            reservation.get("launch_intent") is not None
            or reservation.get("launch_receipt") is not None
        ):
            return str(phase_name)
    return None


_UNSET_WORKSPACE_LEASE = object()


def _extract_pending_launch_reservation_identity(
    config: Mapping[str, Any] | None,
    reservation: Any,
) -> dict[str, Any] | None:
    if not isinstance(reservation, Mapping):
        return None
    raw_intent = reservation.get("launch_intent")
    if raw_intent is not None and not isinstance(raw_intent, Mapping):
        return None
    intent = raw_intent if isinstance(raw_intent, Mapping) else None
    raw_receipt = reservation.get("launch_receipt")
    if raw_receipt is not None and not isinstance(raw_receipt, Mapping):
        return None
    raw_worker = (
        raw_receipt.get("worker")
        if isinstance(raw_receipt, Mapping)
        else None
    )
    if raw_receipt is not None and not isinstance(raw_worker, Mapping):
        return None
    receipt_worker = raw_worker if isinstance(raw_worker, Mapping) else None
    if intent is None and receipt_worker is None:
        return None

    if receipt_worker is not None and not _worker_has_valid_optional_process_identity(
        receipt_worker
    ):
        return None
    if (
        receipt_worker is not None
        and isinstance(receipt_worker.get("request_snapshot"), Mapping)
        and not str(receipt_worker.get("agent_id") or "").strip()
    ):
        return None

    worker_metadata = (
        receipt_worker.get("metadata")
        if receipt_worker is not None
        and isinstance(receipt_worker.get("metadata"), Mapping)
        else {}
    )
    worker_snapshot = (
        receipt_worker.get("request_snapshot")
        if receipt_worker is not None
        and isinstance(receipt_worker.get("request_snapshot"), Mapping)
        else {}
    )
    worker_snapshot_meta = (
        worker_snapshot.get("metadata")
        if isinstance(worker_snapshot.get("metadata"), Mapping)
        else {}
    )
    intent_snapshot = (
        intent.get("request_snapshot")
        if intent is not None
        and isinstance(intent.get("request_snapshot"), Mapping)
        else {}
    )
    intent_snapshot_meta = (
        intent_snapshot.get("metadata")
        if isinstance(intent_snapshot.get("metadata"), Mapping)
        else {}
    )
    intent_event = (
        intent.get("event")
        if intent is not None and isinstance(intent.get("event"), Mapping)
        else {}
    )

    intent_task_ids = (
        {
            str(v).strip()
            for v in (
                intent.get("task_id"),
                intent_snapshot.get("task_id"),
                intent_event.get("task_id"),
            )
            if str(v or "").strip()
        }
        if intent is not None
        else set()
    )
    worker_task_ids = (
        {
            str(v).strip()
            for v in (
                receipt_worker.get("task_id"),
                worker_snapshot.get("task_id"),
            )
            if str(v or "").strip()
        }
        if receipt_worker is not None
        else set()
    )
    all_task_ids = intent_task_ids | worker_task_ids
    if len(all_task_ids) > 1:
        return None
    task_id = next(iter(all_task_ids)) if all_task_ids else ""

    gen_slots = [
        (receipt_worker.get("task_generation") if receipt_worker is not None else None),
        worker_metadata.get("task_generation"),
        worker_snapshot.get("task_generation"),
        worker_snapshot_meta.get("task_generation"),
        (intent.get("task_generation") if intent is not None else None),
        intent_snapshot.get("task_generation"),
        intent_snapshot_meta.get("task_generation"),
        intent_event.get("task_generation"),
    ]
    observed_gens: set[int] = set()
    for raw_gen in gen_slots:
        if raw_gen is None:
            continue
        parsed_gen = _parse_positive_int_generation(raw_gen)
        if parsed_gen is None:
            return None
        observed_gens.add(parsed_gen)
    if len(observed_gens) > 1:
        return None
    task_gen = next(iter(observed_gens)) if observed_gens else 0

    event_id_slots = [
        (intent.get("queue_event_id") if intent is not None else None),
        intent_event.get("event_id"),
        (receipt_worker.get("queue_event_id") if receipt_worker is not None else None),
    ]
    observed_event_ids = {
        str(v).strip() for v in event_id_slots if str(v or "").strip()
    }
    if len(observed_event_ids) > 1:
        return None
    queue_event_id = next(iter(observed_event_ids)) if observed_event_ids else ""

    worker_run_id = (
        str(receipt_worker.get("run_id") or "").strip()
        if receipt_worker is not None
        else ""
    )

    w_rcpt = (
        str(receipt_worker.get("recovery_receipt_id") or "").strip()
        if receipt_worker is not None
        else ""
    )
    w_meta_rcpt = str(worker_metadata.get("recovery_receipt_id") or "").strip()
    w_snap_rcpt = str(worker_snapshot_meta.get("recovery_receipt_id") or "").strip()
    i_rcpt = (
        str(intent.get("recovery_receipt_id") or "").strip()
        if intent is not None
        else ""
    )
    i_snap_rcpt = str(intent_snapshot_meta.get("recovery_receipt_id") or "").strip()
    i_ev_rcpt = str(intent_event.get("recovery_receipt_id") or "").strip()
    all_rcpts = {
        v
        for v in (w_rcpt, w_meta_rcpt, w_snap_rcpt, i_rcpt, i_snap_rcpt, i_ev_rcpt)
        if v
    }
    if len(all_rcpts) > 1:
        return None
    if all_rcpts:
        if (
            receipt_worker is not None
            and "recovery_receipt_id" in receipt_worker
            and not w_rcpt
        ):
            return None
        if intent is not None and "recovery_receipt_id" in intent and not i_rcpt:
            return None
        recovery_receipt_id = next(iter(all_rcpts))
    else:
        recovery_receipt_id = ""

    worker_agent = ""
    if receipt_worker is not None:
        worker_agent, w_actor_ok = _strict_worker_actor(config, receipt_worker)
        if not w_actor_ok:
            return None
    intent_agent = ""
    if intent is not None:
        intent_agent, i_actor_ok = _collect_consistent_actor(
            config,
            (
                intent.get("agent_id"),
                intent_snapshot.get("agent_id"),
                intent_snapshot_meta.get("logical_agent_id"),
                intent_snapshot_meta.get("dispatch_slot_id"),
                intent_event.get("target_agent"),
            ),
            fallback_values=(
                intent.get("provider"),
                intent_snapshot.get("provider"),
                intent_event.get("provider"),
            ),
        )
        if not i_actor_ok:
            return None
    if (
        worker_agent
        and intent_agent
        and worker_agent.casefold() != intent_agent.casefold()
    ):
        return None
    resolved_agent = worker_agent or intent_agent

    intent_reason = intent_snapshot.get("reason") or intent_event.get("reason")
    worker_role = (
        _recovery_worker_role(receipt_worker, intent_reason)
        if receipt_worker is not None
        else _recovery_role_from_reason(intent_reason)
    )

    return {
        "task_id": task_id,
        "task_generation": task_gen,
        "queue_event_id": queue_event_id,
        "worker_run_id": worker_run_id,
        "recovery_receipt_id": recovery_receipt_id,
        "worker_agent": resolved_agent,
        "worker_role": worker_role,
    }


def _pending_launch_reservation_matches_recovery_receipt(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    task: Mapping[str, Any],
    receipt: Mapping[str, Any],
    replacement_records: Iterable[tuple[str, Mapping[str, Any]]] = (),
) -> bool:
    supervisor_state = state.get("supervisor")
    if not isinstance(supervisor_state, Mapping):
        return False
    reservations = supervisor_state.get("runtime_phase_reservations")
    if not isinstance(reservations, Mapping):
        return False
    t_id = str(task.get("id") or "").strip()
    t_gen = task_generation(dict(task))
    rcpt_id = str(receipt.get("receipt_id") or "").strip()
    if not t_id or t_gen <= 0 or not rcpt_id:
        return False
    rep_event_ids = {
        str(ev_id) for ev_id, _rec in replacement_records if str(ev_id)
    }
    queue_map = (state.get("queue") or {}).get("events")
    for reservation in reservations.values():
        ident = _extract_pending_launch_reservation_identity(config, reservation)
        if ident is None:
            continue
        if ident["task_id"] != t_id:
            continue
        if ident["task_generation"] != t_gen:
            continue
        if ident["recovery_receipt_id"] != rcpt_id:
            continue
        q_ev_id = ident["queue_event_id"]
        if not q_ev_id:
            continue
        if rep_event_ids and q_ev_id not in rep_event_ids:
            continue
        if not _recovery_replacement_identity_matches(
            receipt,
            config=config,
            task_id=t_id,
            task_generation=t_gen,
            queue_event_id=q_ev_id,
            worker_run_id=ident["worker_run_id"] or None,
            worker_agent=ident["worker_agent"],
            worker_role=ident["worker_role"],
            expected_owner=str(task.get("owner") or ""),
            expected_reviewer=str(task.get("reviewer") or ""),
            expected_receipt_id=rcpt_id,
            is_runtime=False,
        ):
            continue
        if (
            isinstance(queue_map, Mapping)
            and q_ev_id in queue_map
            and not _recovery_queue_identity_matches(
                config,
                state,
                receipt_id=rcpt_id,
                task_id=t_id,
                task_generation=t_gen,
                queue_event_id=q_ev_id,
                worker_run_id=ident["worker_run_id"] or None,
                worker_agent=ident["worker_agent"],
                worker_role=ident["worker_role"],
            )
        ):
            continue
        return True
    return False


def _pending_launch_reservation_matches_task(
    config: dict[str, Any],
    state: Mapping[str, Any],
    task: Mapping[str, Any],
) -> bool:
    supervisor_state = state.get("supervisor")
    if not isinstance(supervisor_state, Mapping):
        return False
    reservations = supervisor_state.get("runtime_phase_reservations")
    if not isinstance(reservations, Mapping):
        return False
    t_id = str(task.get("id") or "").strip()
    t_gen = task_generation(dict(task))
    if not t_id or t_gen <= 0:
        return False
    owner_actor = _recovery_canonical_agent(config, task.get("owner"))
    reviewer_actor = _recovery_canonical_agent(config, task.get("reviewer"))
    for reservation in reservations.values():
        ident = _extract_pending_launch_reservation_identity(config, reservation)
        if ident is None:
            continue
        if ident["task_id"] != t_id or ident["task_generation"] != t_gen:
            continue
        expected_actor = (
            reviewer_actor if ident["worker_role"] == "reviewer" else owner_actor
        )
        if (
            expected_actor
            and ident["worker_agent"]
            and ident["worker_agent"].casefold() == expected_actor.casefold()
        ):
            return True
    return False


def _recover_pending_runtime_phase_launch_reservations(
    config: dict[str, Any],
) -> bool:
    if not (config.get("paths") or {}).get("state_file"):
        return False
    snapshot = load_runtime_state_snapshot(config)
    supervisor_state = snapshot.get("supervisor")
    if not isinstance(supervisor_state, Mapping):
        return False
    reservations = supervisor_state.get("runtime_phase_reservations")
    if not isinstance(reservations, Mapping):
        return False
    pending_phases = [
        str(phase_name)
        for phase_name, reservation in reservations.items()
        if isinstance(reservation, Mapping)
        and (
            reservation.get("launch_intent") is not None
            or reservation.get("launch_receipt") is not None
        )
    ]
    changed = False
    for phase_name in pending_phases:
        outcome = _recover_runtime_phase_reservation(config, phase_name)
        if outcome is True:
            changed = True
    return changed


def _direct_launch_runtime_leases(
    state: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, bool]:
    if "worker_worktrees" not in state:
        return {}, True
    bucket = state.get("worker_worktrees")
    if not isinstance(bucket, Mapping):
        return None, False
    if "leases" not in bucket:
        return {}, True
    leases = bucket.get("leases")
    if not isinstance(leases, Mapping):
        return None, False
    return leases, True


def _workspace_paths_overlap(path_a: str, path_b: str) -> bool:
    norm_a = os.path.normpath(str(path_a or "").strip())
    norm_b = os.path.normpath(str(path_b or "").strip())
    if not norm_a or not norm_b:
        return False
    pa = Path(norm_a)
    pb = Path(norm_b)
    return pa == pb or pa in pb.parents or pb in pa.parents


def _normalize_workspace_branch(branch: Any) -> str:
    raw = str(branch or "").strip()
    if raw.startswith("refs/heads/"):
        return raw[len("refs/heads/") :]
    return raw


def _workspace_lease_other_key_conflict(
    committed_leases: Mapping[str, Any],
    *,
    workspace_task_id: str,
    task_id: str,
    queue_event_id: str = "",
    prep_path: str = "",
    prep_branch: str = "",
    prep_repo: str = "",
    prep_mode: str = "",
    prep_source_root: str = "",
    prep_status_root: str = "",
) -> str | None:
    norm_prep_path = (
        os.path.normpath(str(prep_path or "").strip())
        if str(prep_path or "").strip()
        else ""
    )
    norm_prep_branch = _normalize_workspace_branch(prep_branch)
    shared_roots = {
        os.path.normpath(str(p).strip())
        for p in (prep_status_root, prep_source_root)
        if str(p or "").strip()
    }
    check_isolated_path = bool(
        norm_prep_path
        and str(prep_mode or "").strip().lower() != "shared"
        and norm_prep_path not in shared_roots
    )
    for other_key, other_lease in committed_leases.items():
        if workspace_task_id and other_key == workspace_task_id:
            continue
        if not isinstance(other_lease, Mapping):
            return (
                f"Skipped launch for {task_id or queue_event_id}: "
                f"committed workspace lease {other_key} is malformed."
            )
        other_tid = str(other_lease.get("task_id") or "").strip()
        other_wtid = str(other_lease.get("workspace_task_id") or "").strip()
        if (
            (workspace_task_id and workspace_task_id in {other_tid, other_wtid})
            or (task_id and task_id in {other_tid, other_wtid})
        ):
            return (
                f"Skipped launch for {task_id or queue_event_id}: "
                f"foreign workspace lease {other_key} already binds "
                f"{workspace_task_id or task_id}."
            )
        if check_isolated_path:
            other_path = str(other_lease.get("path") or "").strip()
            if other_path:
                norm_other_path = os.path.normpath(other_path)
                other_shared_roots = {
                    os.path.normpath(str(p).strip())
                    for p in (
                        other_lease.get("status_root"),
                        other_lease.get("source_root"),
                    )
                    if str(p or "").strip()
                }
                if (
                    norm_other_path == norm_prep_path
                    or norm_other_path not in other_shared_roots
                ) and _workspace_paths_overlap(prep_path, other_path):
                    return (
                        f"Skipped launch for {task_id or queue_event_id}: "
                        f"isolated workspace path {prep_path} overlaps lease {other_key}."
                    )
        if norm_prep_branch:
            other_branch = _normalize_workspace_branch(other_lease.get("branch"))
            other_repo = str(other_lease.get("repository_id") or "").strip()
            if other_branch == norm_prep_branch and (
                not prep_repo or not other_repo or other_repo == prep_repo
            ):
                return (
                    f"Skipped launch for {task_id or queue_event_id}: "
                    f"workspace branch {norm_prep_branch} collides with lease {other_key}."
                )
    return None


def _direct_launch_workspace_lease_check_and_extract(
    config: dict[str, Any],
    committed_state: Mapping[str, Any],
    *,
    caller_state: Mapping[str, Any],
    task_id: str,
    queue_event_id: str,
    request: DeliveryRequest | None = None,
    prior_workspace_lease: Any = _UNSET_WORKSPACE_LEASE,
    pre_workspace: bool = False,
) -> tuple[str, Mapping[str, Any] | None, str | None]:
    committed_leases, committed_ok = _direct_launch_runtime_leases(committed_state)
    if not committed_ok or committed_leases is None:
        return (
            "",
            None,
            f"Skipped direct launch for {task_id or queue_event_id}: "
            "committed worker_worktrees is malformed.",
        )
    caller_leases, caller_ok = _direct_launch_runtime_leases(caller_state)
    if not caller_ok or caller_leases is None:
        return (
            "",
            None,
            f"Skipped direct launch for {task_id or queue_event_id}: "
            "caller worker_worktrees is malformed.",
        )

    workspace_task_id = (
        worker_workspace_task_id(request) if request is not None else None
    ) or str(task_id or "").strip()

    if pre_workspace:
        if workspace_task_id:
            caller_prior = caller_leases.get(workspace_task_id)
            committed_cur = committed_leases.get(workspace_task_id)
            if committed_cur is not None and not isinstance(committed_cur, Mapping):
                return (
                    workspace_task_id,
                    None,
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"committed workspace lease for {workspace_task_id} is malformed.",
                )
            if committed_cur != caller_prior:
                return (
                    workspace_task_id,
                    None,
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"committed workspace lease for {workspace_task_id} changed concurrently.",
                )
            for other_key, other_lease in committed_leases.items():
                if other_key == workspace_task_id or not isinstance(other_lease, Mapping):
                    continue
                other_tid = str(other_lease.get("task_id") or "").strip()
                other_wtid = str(other_lease.get("workspace_task_id") or "").strip()
                if (
                    workspace_task_id in {other_tid, other_wtid}
                    or (task_id and task_id in {other_tid, other_wtid})
                ):
                    return (
                        workspace_task_id,
                        None,
                        f"Skipped direct launch for {task_id or queue_event_id}: "
                        f"foreign workspace lease {other_key} already binds {workspace_task_id}.",
                    )
        return workspace_task_id, None, None

    req_meta = (
        request.metadata
        if request is not None and isinstance(request.metadata, Mapping)
        else {}
    )
    prepared_raw = (
        caller_leases.get(workspace_task_id) if workspace_task_id else None
    )
    prepared_lease: Mapping[str, Any] | None = None
    committed_cur = (
        committed_leases.get(workspace_task_id) if workspace_task_id else None
    )
    if prepared_raw is not None:
        if not isinstance(prepared_raw, Mapping):
            return (
                workspace_task_id,
                None,
                f"Skipped direct launch for {task_id or queue_event_id}: "
                f"prepared workspace lease for {workspace_task_id} is malformed.",
            )
        prepared_lease = prepared_raw
        prep_tid = str(prepared_lease.get("task_id") or "").strip()
        prep_wtid = str(prepared_lease.get("workspace_task_id") or "").strip()
        if prep_tid and task_id and prep_tid != task_id:
            return (
                workspace_task_id,
                None,
                f"Skipped direct launch for {task_id or queue_event_id}: "
                f"prepared workspace lease task_id {prep_tid} mismatches {task_id}.",
            )
        if prep_wtid and workspace_task_id and prep_wtid != workspace_task_id:
            return (
                workspace_task_id,
                None,
                f"Skipped direct launch for {task_id or queue_event_id}: "
                f"prepared workspace lease workspace_task_id {prep_wtid} mismatches {workspace_task_id}.",
            )
        for lease_key, meta_key in (
            ("path", "workspace_path"),
            ("branch", "workspace_branch"),
            ("repository_id", "workspace_repository_id"),
            ("source_root", "workspace_source_root"),
            ("status_root", "status_root"),
        ):
            l_val = str(prepared_lease.get(lease_key) or "").strip()
            m_val = str(req_meta.get(meta_key) or "").strip()
            if l_val and m_val:
                if lease_key in {"path", "source_root", "status_root"}:
                    if os.path.normpath(l_val) != os.path.normpath(m_val):
                        return (
                            workspace_task_id,
                            None,
                            f"Skipped direct launch for {task_id or queue_event_id}: "
                            f"prepared workspace lease {lease_key} mismatches request {meta_key}.",
                        )
                elif lease_key == "branch":
                    if _normalize_workspace_branch(l_val) != _normalize_workspace_branch(m_val):
                        return (
                            workspace_task_id,
                            None,
                            f"Skipped direct launch for {task_id or queue_event_id}: "
                            f"prepared workspace lease {lease_key} mismatches request {meta_key}.",
                        )
                elif l_val != m_val:
                    return (
                        workspace_task_id,
                        None,
                        f"Skipped direct launch for {task_id or queue_event_id}: "
                        f"prepared workspace lease {lease_key} mismatches request {meta_key}.",
                    )
        lease_q = str(prepared_lease.get("last_queue_event_id") or "").strip()
        if queue_event_id and lease_q and lease_q != queue_event_id:
            if (
                prior_workspace_lease is not _UNSET_WORKSPACE_LEASE
                and prepared_lease != prior_workspace_lease
            ):
                return (
                    workspace_task_id,
                    None,
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"prepared workspace lease queue event {lease_q} mismatches {queue_event_id}.",
                )
            if committed_cur != prepared_lease:
                return (
                    workspace_task_id,
                    None,
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"prepared workspace lease queue event {lease_q} conflicts with committed lease.",
                )
            prepared_lease = None

    if workspace_task_id:
        if prior_workspace_lease is not _UNSET_WORKSPACE_LEASE:
            if committed_cur != prior_workspace_lease and (
                prepared_lease is None or committed_cur != prepared_lease
            ):
                return (
                    workspace_task_id,
                    None,
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"committed workspace lease for {workspace_task_id} changed concurrently before spawn.",
                )
        elif committed_cur is not None:
            if not isinstance(committed_cur, Mapping):
                return (
                    workspace_task_id,
                    None,
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"committed workspace lease for {workspace_task_id} is malformed.",
                )
            if prepared_lease is not None and committed_cur != prepared_lease:
                cur_tid = str(committed_cur.get("task_id") or "").strip()
                cur_wtid = str(committed_cur.get("workspace_task_id") or "").strip()
                if (cur_tid and task_id and cur_tid != task_id) or (
                    cur_wtid and cur_wtid != workspace_task_id
                ):
                    return (
                        workspace_task_id,
                        None,
                        f"Skipped direct launch for {task_id or queue_event_id}: "
                        f"committed workspace lease for {workspace_task_id} has mismatched task identity.",
                    )
                for lease_key in (
                    "path",
                    "branch",
                    "repository_id",
                    "source_root",
                    "status_root",
                ):
                    c_val = str(committed_cur.get(lease_key) or "").strip()
                    p_val = str(prepared_lease.get(lease_key) or "").strip()
                    if c_val and p_val:
                        if lease_key in {"path", "source_root", "status_root"}:
                            if os.path.normpath(c_val) != os.path.normpath(p_val):
                                return (
                                    workspace_task_id,
                                    None,
                                    f"Skipped direct launch for {task_id or queue_event_id}: "
                                    f"committed workspace lease {lease_key} conflicts with prepared lease.",
                                )
                        elif lease_key == "branch":
                            if _normalize_workspace_branch(
                                c_val
                            ) != _normalize_workspace_branch(p_val):
                                return (
                                    workspace_task_id,
                                    None,
                                    f"Skipped direct launch for {task_id or queue_event_id}: "
                                    f"committed workspace lease {lease_key} conflicts with prepared lease.",
                                )
                        elif c_val != p_val:
                            return (
                                workspace_task_id,
                                None,
                                f"Skipped direct launch for {task_id or queue_event_id}: "
                                f"committed workspace lease {lease_key} conflicts with prepared lease.",
                            )
                cur_q = str(committed_cur.get("last_queue_event_id") or "").strip()
                committed_events = (
                    (committed_state.get("queue") or {}).get("events") or {}
                )
                cur_q_record = (
                    committed_events.get(cur_q)
                    if cur_q and isinstance(committed_events, Mapping)
                    else None
                )
                cur_q_status = (
                    str(cur_q_record.get("status") or "").strip().lower()
                    if isinstance(cur_q_record, Mapping)
                    else ""
                )
                if (
                    not cur_q
                    or cur_q == queue_event_id
                    or cur_q_status not in {"completed", "failed"}
                ):
                    return (
                        workspace_task_id,
                        None,
                        f"Skipped direct launch for {task_id or queue_event_id}: "
                        f"committed workspace lease for {workspace_task_id} is owned by non-terminal queue event {cur_q or '(unknown)'}.",
                    )

    prep_path = str(
        (prepared_lease.get("path") if isinstance(prepared_lease, Mapping) else None)
        or req_meta.get("workspace_path")
        or ""
    ).strip()
    prep_branch = str(
        (prepared_lease.get("branch") if isinstance(prepared_lease, Mapping) else None)
        or req_meta.get("workspace_branch")
        or ""
    ).strip()
    prep_repo = str(
        (prepared_lease.get("repository_id") if isinstance(prepared_lease, Mapping) else None)
        or req_meta.get("workspace_repository_id")
        or ""
    ).strip()
    prep_mode = str(req_meta.get("workspace_mode") or "").strip().lower()
    prep_source_root = str(
        (prepared_lease.get("source_root") if isinstance(prepared_lease, Mapping) else None)
        or req_meta.get("workspace_source_root")
        or ""
    ).strip()
    prep_status_root = str(
        (prepared_lease.get("status_root") if isinstance(prepared_lease, Mapping) else None)
        or req_meta.get("status_root")
        or ""
    ).strip()
    norm_prep_path = os.path.normpath(prep_path) if prep_path else ""
    shared_roots = {
        os.path.normpath(p)
        for p in (prep_status_root, prep_source_root)
        if p
    }
    check_isolated_path = bool(
        norm_prep_path
        and prep_mode != "shared"
        and norm_prep_path not in shared_roots
    )

    other_key_conflict = _workspace_lease_other_key_conflict(
        committed_leases,
        workspace_task_id=workspace_task_id,
        task_id=task_id,
        queue_event_id=queue_event_id,
        prep_path=prep_path,
        prep_branch=prep_branch,
        prep_repo=prep_repo,
        prep_mode=prep_mode,
        prep_source_root=prep_source_root,
        prep_status_root=prep_status_root,
    )
    if other_key_conflict:
        return workspace_task_id, None, other_key_conflict

    return workspace_task_id, prepared_lease, None


def _build_reservation_workspace_lease_record(
    config: dict[str, Any],
    committed_state: Mapping[str, Any],
    scratch_state: Mapping[str, Any],
    *,
    task_id: str,
    queue_event_id: str,
    request: DeliveryRequest | None = None,
    prior_workspace_lease: Any = _UNSET_WORKSPACE_LEASE,
) -> tuple[dict[str, Any] | None, str | None]:
    workspace_task_id, prepared_lease, lease_conflict = (
        _direct_launch_workspace_lease_check_and_extract(
            config,
            committed_state,
            caller_state=scratch_state,
            task_id=task_id,
            queue_event_id=queue_event_id,
            request=request,
            prior_workspace_lease=prior_workspace_lease,
        )
    )
    if lease_conflict:
        return None, lease_conflict
    if not workspace_task_id or not isinstance(prepared_lease, Mapping):
        return None, None
    committed_leases, committed_ok = _direct_launch_runtime_leases(committed_state)
    if not committed_ok or committed_leases is None:
        return (
            None,
            f"Skipped launch for {task_id or queue_event_id}: "
            "committed worker_worktrees is malformed.",
        )
    prior_present = workspace_task_id in committed_leases
    prior_raw = committed_leases.get(workspace_task_id) if prior_present else None
    if prior_present and not isinstance(prior_raw, Mapping):
        return (
            None,
            f"Skipped launch for {task_id or queue_event_id}: "
            f"committed workspace lease for {workspace_task_id} is malformed.",
        )
    return (
        {
            "schema_version": 1,
            "task_id": str(task_id or ""),
            "workspace_task_id": workspace_task_id,
            "queue_event_id": str(queue_event_id or "") or None,
            "lease": deepcopy(dict(prepared_lease)),
            "prior_lease_present": prior_present,
            "prior_lease": deepcopy(dict(prior_raw)) if prior_present else None,
        },
        None,
    )


def _validate_reservation_workspace_lease_for_adoption(
    current: Mapping[str, Any],
    reservation: Mapping[str, Any],
    *,
    worker: Mapping[str, Any],
    intent: Mapping[str, Any],
    task_id: str,
    queue_event_id: str,
    recovery_receipt_id: str,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    committed_leases, committed_ok = _direct_launch_runtime_leases(current)
    if not committed_ok or committed_leases is None:
        return False, None, None

    raw_intent = reservation.get("launch_intent")
    raw_receipt = reservation.get("launch_receipt")
    intent_ws_raw = (
        raw_intent.get("workspace_lease") if isinstance(raw_intent, Mapping) else None
    )
    receipt_ws_raw = (
        raw_receipt.get("workspace_lease") if isinstance(raw_receipt, Mapping) else None
    )
    if intent_ws_raw is not None and not isinstance(intent_ws_raw, Mapping):
        return False, None, None
    if receipt_ws_raw is not None and not isinstance(receipt_ws_raw, Mapping):
        return False, None, None
    intent_ws_present = isinstance(intent_ws_raw, Mapping)
    receipt_ws_present = isinstance(receipt_ws_raw, Mapping)
    if intent_ws_present and receipt_ws_present and dict(intent_ws_raw) != dict(receipt_ws_raw):
        return False, None, None
    ws_record = (
        receipt_ws_raw
        if receipt_ws_present
        else (intent_ws_raw if intent_ws_present else None)
    )

    worker_metadata = (
        worker.get("metadata") if isinstance(worker.get("metadata"), Mapping) else {}
    )
    worker_snapshot = (
        worker.get("request_snapshot")
        if isinstance(worker.get("request_snapshot"), Mapping)
        else {}
    )
    worker_snapshot_meta = (
        worker_snapshot.get("metadata")
        if isinstance(worker_snapshot.get("metadata"), Mapping)
        else {}
    )
    intent_snapshot = (
        intent.get("request_snapshot")
        if isinstance(intent.get("request_snapshot"), Mapping)
        else {}
    )
    intent_snapshot_meta = (
        intent_snapshot.get("metadata")
        if isinstance(intent_snapshot.get("metadata"), Mapping)
        else {}
    )

    def _lease_field_matches(lease_key: str, left: str, right: str) -> bool:
        if lease_key in {"path", "source_root", "status_root"}:
            return os.path.normpath(left) == os.path.normpath(right)
        if lease_key == "branch":
            return _normalize_workspace_branch(left) == _normalize_workspace_branch(
                right
            )
        return left == right

    def _meta_matches_lease(lease_map: Mapping[str, Any]) -> bool:
        field_pairs = (
            ("path", "workspace_path"),
            ("branch", "workspace_branch"),
            ("repository_id", "workspace_repository_id"),
            ("source_root", "workspace_source_root"),
            ("status_root", "status_root"),
        )
        sources = (worker, worker_snapshot_meta, intent_snapshot_meta)
        for lease_key, meta_key in field_pairs:
            l_val = str(lease_map.get(lease_key) or "").strip()
            if not l_val:
                continue
            for src in sources:
                m_val = str(src.get(meta_key) or "").strip()
                if m_val and not _lease_field_matches(lease_key, l_val, m_val):
                    return False
        return True

    def _extract_meta_value(meta_key: str, fallback: str = "") -> str:
        for src in (worker, worker_metadata, worker_snapshot_meta, intent_snapshot_meta):
            val = str(src.get(meta_key) or "").strip()
            if val:
                return val
        return fallback

    if ws_record is not None:
        ws_task_id = str(ws_record.get("workspace_task_id") or "").strip()
        if not ws_task_id:
            return False, None, None
        rec_task_id = str(ws_record.get("task_id") or "").strip()
        if rec_task_id and task_id and rec_task_id != task_id:
            return False, None, None
        if task_id and ws_task_id != task_id:
            return False, None, None
        for src in (worker_metadata, worker_snapshot_meta, intent_snapshot_meta):
            declared_wtid = str(src.get("workspace_task_id") or "").strip()
            if declared_wtid and declared_wtid != ws_task_id:
                return False, None, None
        rec_queue_event_id = str(ws_record.get("queue_event_id") or "").strip()
        if rec_queue_event_id and queue_event_id and rec_queue_event_id != queue_event_id:
            return False, None, None
        prepared_lease = ws_record.get("lease")
        if not isinstance(prepared_lease, Mapping) or not prepared_lease:
            return False, None, None
        if "prior_lease" not in ws_record:
            return False, None, None
        prior_present = ws_record.get("prior_lease_present")
        if not isinstance(prior_present, bool):
            return False, None, None
        prior_lease = ws_record.get("prior_lease")
        if prior_present:
            if not isinstance(prior_lease, Mapping):
                return False, None, None
        elif prior_lease is not None:
            return False, None, None

        prep_tid = str(prepared_lease.get("task_id") or "").strip()
        if prep_tid and task_id and prep_tid != task_id:
            return False, None, None
        prep_wtid = str(prepared_lease.get("workspace_task_id") or "").strip()
        if prep_wtid and prep_wtid != ws_task_id:
            return False, None, None
        prep_q = str(prepared_lease.get("last_queue_event_id") or "").strip()
        if prep_q and queue_event_id and prep_q != queue_event_id:
            return False, None, None
        prep_rcpt = str(prepared_lease.get("recovery_receipt_id") or "").strip()
        if prep_rcpt and recovery_receipt_id and prep_rcpt != recovery_receipt_id:
            return False, None, None
        if not _meta_matches_lease(prepared_lease):
            return False, None, None

        committed_present = ws_task_id in committed_leases
        committed_cur = (
            committed_leases.get(ws_task_id) if committed_present else None
        )
        if committed_present and not isinstance(committed_cur, Mapping):
            return False, None, None
        if prior_present:
            if not committed_present or (
                committed_cur != prior_lease and committed_cur != prepared_lease
            ):
                return False, None, None
        else:
            if committed_present and committed_cur != prepared_lease:
                return False, None, None

        other_conflict = _workspace_lease_other_key_conflict(
            committed_leases,
            workspace_task_id=ws_task_id,
            task_id=task_id,
            queue_event_id=queue_event_id,
            prep_path=str(
                prepared_lease.get("path")
                or _extract_meta_value("workspace_path")
            ),
            prep_branch=str(
                prepared_lease.get("branch")
                or _extract_meta_value("workspace_branch")
            ),
            prep_repo=str(
                prepared_lease.get("repository_id")
                or _extract_meta_value("workspace_repository_id")
            ),
            prep_mode=_extract_meta_value("workspace_mode"),
            prep_source_root=str(
                prepared_lease.get("source_root")
                or _extract_meta_value("workspace_source_root")
            ),
            prep_status_root=str(
                prepared_lease.get("status_root")
                or _extract_meta_value("status_root")
            ),
        )
        if other_conflict:
            return False, None, None
        return True, ws_task_id, deepcopy(dict(prepared_lease))

    # Legacy reservation without workspace_lease: never fabricate a lease,
    # still reject same-key and cross-key workspace lease conflicts.
    legacy_ws_task_id = _extract_meta_value("workspace_task_id", str(task_id or "").strip())
    if legacy_ws_task_id and legacy_ws_task_id in committed_leases:
        committed_cur = committed_leases.get(legacy_ws_task_id)
        if not isinstance(committed_cur, Mapping):
            return False, None, None
        cur_tid = str(committed_cur.get("task_id") or "").strip()
        cur_wtid = str(committed_cur.get("workspace_task_id") or "").strip()
        if (cur_tid and task_id and cur_tid != task_id) or (
            cur_wtid and cur_wtid != legacy_ws_task_id
        ):
            return False, None, None
        if not _meta_matches_lease(committed_cur):
            return False, None, None
        cur_q = str(committed_cur.get("last_queue_event_id") or "").strip()
        if cur_q and queue_event_id and cur_q != queue_event_id:
            committed_events = (
                (current.get("queue") or {}).get("events") or {}
            )
            cur_q_record = (
                committed_events.get(cur_q)
                if isinstance(committed_events, Mapping)
                else None
            )
            cur_q_status = (
                str(cur_q_record.get("status") or "").strip().lower()
                if isinstance(cur_q_record, Mapping)
                else ""
            )
            if cur_q_status not in {"completed", "failed"}:
                return False, None, None

    other_conflict = _workspace_lease_other_key_conflict(
        committed_leases,
        workspace_task_id=legacy_ws_task_id,
        task_id=task_id,
        queue_event_id=queue_event_id,
        prep_path=_extract_meta_value("workspace_path"),
        prep_branch=_extract_meta_value("workspace_branch"),
        prep_repo=_extract_meta_value("workspace_repository_id"),
        prep_mode=_extract_meta_value("workspace_mode"),
        prep_source_root=_extract_meta_value("workspace_source_root"),
        prep_status_root=_extract_meta_value("status_root"),
    )
    if other_conflict:
        return False, None, None
    return True, None, None


def _direct_launch_runtime_conflict_reason(
    config: dict[str, Any],
    committed_state: Mapping[str, Any],
    *,
    caller_state: Mapping[str, Any],
    task_id: str,
    task_generation: int,
    queue_event_id: str,
    recovery_receipt_id: str,
    worker_agent: str,
    worker_role: str,
    expected_owner: str | None,
    expected_reviewer: str | None,
    request: DeliveryRequest | None = None,
    prior_workspace_lease: Any = _UNSET_WORKSPACE_LEASE,
    pre_workspace: bool = False,
) -> str | None:
    pending_phase = _pending_runtime_phase_launch_reservation(committed_state)
    if pending_phase is not None:
        return (
            f"Skipped direct launch for {task_id or queue_event_id}: "
            f"unadopted runtime phase reservation {pending_phase} has launch state."
        )

    if queue_event_id:
        committed_q = (
            ((committed_state.get("queue") or {}).get("events") or {}).get(
                queue_event_id
            )
        )
        if isinstance(committed_q, Mapping):
            q_status = str(committed_q.get("status") or "").strip()
            if (
                q_status in {"started", "waiting_approval", "completed", "failed"}
                or str(committed_q.get("run_id") or "").strip()
                or str(committed_q.get("lease_owner") or "").strip()
            ):
                return (
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"queue event {queue_event_id} is already committed "
                    f"(status={q_status or 'unknown'})."
                )

    active_statuses = {
        str(value)
        for value in ready_dispatch_settings(config).get("active_worker_statuses", [])
    }
    try:
        req_gen = int(task_generation or 0)
    except (TypeError, ValueError):
        req_gen = 0
    caller_workers = caller_state.get("workers") if isinstance(caller_state, Mapping) else {}
    caller_workers = caller_workers if isinstance(caller_workers, Mapping) else {}
    committed_workers = committed_state.get("workers") if isinstance(committed_state, Mapping) else {}
    if isinstance(committed_workers, Mapping):
        for run_id, worker in committed_workers.items():
            if not isinstance(worker, Mapping):
                continue
            if str(worker.get("status") or "") not in active_statuses:
                continue
            w_queue = str(worker.get("queue_event_id") or "").strip()
            if queue_event_id and w_queue == queue_event_id:
                return (
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"active worker {run_id} already owns queue event {queue_event_id}."
                )
            w_receipt = str(worker.get("recovery_receipt_id") or "").strip()
            if recovery_receipt_id and w_receipt == recovery_receipt_id:
                return (
                    f"Skipped direct launch for {task_id or queue_event_id}: "
                    f"active worker {run_id} already binds recovery receipt {recovery_receipt_id}."
                )
            w_task = str(worker.get("task_id") or "").strip()
            if task_id and w_task == task_id:
                try:
                    w_gen = int(worker.get("task_generation") or 0)
                except (TypeError, ValueError):
                    w_gen = 0
                caller_worker = caller_workers.get(run_id)
                caller_non_active = (
                    isinstance(caller_worker, Mapping)
                    and str(caller_worker.get("status") or "") not in active_statuses
                )
                if (
                    req_gen > 0
                    and w_gen > 0
                    and w_gen != req_gen
                    and caller_non_active
                    and not pid_is_alive(worker.get("pid"))
                ):
                    continue
                return (
                    f"Skipped direct launch for {task_id}: "
                    f"active worker {run_id} already exists in committed runtime state."
                )

    if recovery_receipt_id:
        if not _recovery_queue_identity_matches(
            config,
            committed_state,
            receipt_id=recovery_receipt_id,
            task_id=task_id,
            task_generation=req_gen,
            queue_event_id=queue_event_id,
            worker_run_id=None,
            worker_agent=worker_agent,
            worker_role=worker_role,
        ):
            return (
                f"Skipped direct launch for {task_id}: "
                f"committed queue conflicts with recovery receipt {recovery_receipt_id}."
            )
        committed_receipts = committed_state.get(WORKER_RECOVERY_RECEIPTS_KEY)
        if (
            isinstance(committed_receipts, Mapping)
            and recovery_receipt_id in committed_receipts
            and not _recovery_replacement_identity_matches(
                committed_receipts.get(recovery_receipt_id),
                config=config,
                task_id=task_id,
                task_generation=req_gen,
                queue_event_id=queue_event_id,
                worker_run_id=None,
                worker_agent=worker_agent,
                worker_role=worker_role,
                expected_owner=expected_owner,
                expected_reviewer=expected_reviewer,
                expected_receipt_id=recovery_receipt_id,
                is_runtime=True,
            )
        ):
            return (
                f"Skipped direct launch for {task_id}: "
                f"committed runtime recovery receipt {recovery_receipt_id} conflicts or is already materialized."
            )

    _ws_task_id, _prepared_lease, lease_conflict = (
        _direct_launch_workspace_lease_check_and_extract(
            config,
            committed_state,
            caller_state=caller_state,
            task_id=task_id,
            queue_event_id=queue_event_id,
            request=request,
            prior_workspace_lease=prior_workspace_lease,
            pre_workspace=pre_workspace,
        )
    )
    if lease_conflict:
        return lease_conflict

    return None


def _merge_direct_launch_into_committed_state(
    config: dict[str, Any],
    direct_committed_state: dict[str, Any],
    *,
    caller_state: Mapping[str, Any],
    worker_record: Mapping[str, Any],
    queue_event_id: str | None,
    dispatch_event: Mapping[str, Any],
    recovery_receipt_id: str,
    recovery_task_gen: int,
    recovery_worker_actor: str,
    recovery_worker_role: str,
    expected_owner: str | None,
    expected_reviewer: str | None,
    result_pid: int | None,
    result_pid_start_ticks: int | None,
    result_process_generation: str | None,
    task_id: str | None,
    agent_id: str,
    provider: str,
    workspace_task_id: str | None = None,
    prepared_workspace_lease: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    if direct_committed_state is caller_state:
        return direct_committed_state, True
    if not config_path(config, "state_file").exists() and not any(
        (
            direct_committed_state.get("workers"),
            (direct_committed_state.get("queue") or {}).get("events"),
            (direct_committed_state.get("worker_worktrees") or {}).get("leases"),
            direct_committed_state.get(WORKER_RECOVERY_RECEIPTS_KEY),
            (
                (direct_committed_state.get("supervisor") or {}).get(
                    "runtime_phase_reservations"
                )
            ),
            direct_committed_state.get("promotion"),
        )
    ):
        return dict(caller_state), True

    if workspace_task_id and isinstance(prepared_workspace_lease, Mapping):
        direct_committed_state.setdefault("worker_worktrees", {}).setdefault(
            "leases", {}
        )[workspace_task_id] = deepcopy(dict(prepared_workspace_lease))

    worker_run_id = str(worker_record.get("run_id") or "")
    direct_committed_state.setdefault("workers", {})[worker_run_id] = deepcopy(
        dict(worker_record)
    )
    if queue_event_id:
        committed_events = direct_committed_state.setdefault("queue", {}).setdefault(
            "events", {}
        )
        caller_q = ((caller_state.get("queue") or {}).get("events") or {}).get(
            queue_event_id
        )
        if queue_event_id not in committed_events and isinstance(caller_q, Mapping):
            committed_events[queue_event_id] = deepcopy(dict(caller_q))
        committed_q = queue_status(direct_committed_state, queue_event_id)
        if isinstance(caller_q, Mapping):
            for key in (
                "status",
                "run_id",
                "lease_owner",
                "lease_acquired_at",
                "lease_expires_at",
                "processed_at",
            ):
                if key in caller_q:
                    committed_q[key] = caller_q[key]
            if recovery_receipt_id:
                committed_q["recovery_receipt_id"] = recovery_receipt_id
            caller_intent = (
                caller_q.get("intent")
                if isinstance(caller_q.get("intent"), Mapping)
                else {}
            )
            event_key = str(
                caller_q.get("event_key")
                or caller_intent.get("event_key")
                or dispatch_event.get("event_key")
                or ""
            ).strip()
            if event_key:
                caller_seen = (caller_state.get("seen_event_keys") or {}).get(event_key)
                committed_seen = direct_committed_state.setdefault(
                    "seen_event_keys", {}
                )
                if event_key not in committed_seen and caller_seen is not None:
                    committed_seen[event_key] = deepcopy(caller_seen)
        else:
            w_status = str(worker_record.get("status") or "running")
            committed_q["status"] = (
                "waiting_approval" if w_status == "waiting_approval" else "started"
            )
            committed_q["run_id"] = worker_run_id
            committed_q["lease_owner"] = worker_run_id
            committed_q["lease_acquired_at"] = (
                worker_record.get("lease_acquired_at") or utc_now()
            )
            committed_q["lease_expires_at"] = (
                worker_record.get("lease_expires_at") or queue_lease_expiry(config)
            )
            committed_q["processed_at"] = committed_q.get("processed_at") or utc_now()
            if recovery_receipt_id:
                committed_q["recovery_receipt_id"] = recovery_receipt_id

    committed_recovery_ok = True
    if recovery_receipt_id:
        committed_receipts = direct_committed_state.get(WORKER_RECOVERY_RECEIPTS_KEY)
        caller_receipts = caller_state.get(WORKER_RECOVERY_RECEIPTS_KEY)
        if (
            isinstance(committed_receipts, Mapping)
            and recovery_receipt_id in committed_receipts
        ):
            committed_recovery_ok = _apply_runtime_worker_recovery_materialized(
                direct_committed_state,
                config=config,
                receipt_id=recovery_receipt_id,
                task_id=str(task_id or ""),
                task_generation=recovery_task_gen,
                queue_event_id=str(queue_event_id or ""),
                worker_run_id=worker_run_id,
                worker_agent=recovery_worker_actor,
                worker_role=recovery_worker_role,
                expected_owner=expected_owner,
                expected_reviewer=expected_reviewer,
            )
        elif (
            isinstance(caller_receipts, Mapping)
            and recovery_receipt_id in caller_receipts
        ):
            direct_committed_state.setdefault(WORKER_RECOVERY_RECEIPTS_KEY, {})[
                recovery_receipt_id
            ] = deepcopy(caller_receipts[recovery_receipt_id])

    record_worker_runtime_measurement(
        config,
        direct_committed_state,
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
            "task_id": task_id,
            "agent_id": agent_id,
            "provider": provider,
            "lease_expires_at": direct_committed_state["workers"][worker_run_id].get(
                "lease_expires_at"
            ),
        },
        emit_activity=False,
    )
    return direct_committed_state, committed_recovery_ok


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
        # Its canonical receipt is already durable; run projection after unlock
        # (or coalesce within an active reserved phase / delivery batch).
        # Reserved runtime phases defer materialization until CAS commit, so
        # they own scheduling recovery projection sync themselves.
        if (
            isinstance(result, tuple)
            and len(result) > 0
            and result[0]
            and request is not None
            and getattr(request, "metadata", {}).get("recovery_receipt_id")
            and config.get("paths", {}).get("status_file")
            and _DEFERRED_RECOVERY_MATERIALIZATIONS.get() is None
        ):
            deferred_recovery_sync = _DEFERRED_RECOVERY_PROJECTION_SYNC.get()
            if deferred_recovery_sync is not None:
                deferred_recovery_sync["pending"] = True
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
    prior_workspace_lease: Any = _UNSET_WORKSPACE_LEASE,
) -> tuple[bool, str | None, dict[str, Any] | None]:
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
    direct_committed_state: dict[str, Any] | None = (
        load_runtime_state(config)
        if _RUNTIME_PHASE_RESERVATION.get() is None
        and config.get("paths", {}).get("state_file")
        else None
    )
    (
        active_recovery_receipt_id,
        launch_rcpt_conflict,
        launch_rcpt_missing_or_empty,
    ) = _resolve_launch_recovery_receipt_id(
        state,
        queue_event_id=str(queue_event_id or ""),
        dispatch_event=dispatch_event,
        request=request,
        committed_state=direct_committed_state,
    )
    if (
        active_recovery_receipt_id
        and not launch_rcpt_conflict
        and config.get("paths", {}).get("status_file")
    ):
        with canonical_task_state_lock_file(
            config_path(config, "status_file"),
            shared=True,
            nonblocking=False,
        ):
            pre_intent_status = load_status(config)
            pre_intent_tasks = task_index_from_status(config, pre_intent_status)
            pre_intent_task = pre_intent_tasks.get(str(request.task_id or ""))
            pre_intent_receipt = (
                _canonical_worker_recovery_receipt(pre_intent_status, pre_intent_task)
                if isinstance(pre_intent_task, Mapping)
                else None
            )
            if _is_historical_materialized_recovery_handoff(
                config,
                pre_intent_task,
                pre_intent_receipt,
                receipt_id=active_recovery_receipt_id,
                queue_event_id=str(queue_event_id or ""),
                worker_role=_recovery_role_from_reason(request.reason),
                request_reason=request.reason,
                dispatch_event=dispatch_event,
            ):
                active_recovery_receipt_id = ""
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
        recovery_receipt_id=active_recovery_receipt_id,
        review_requeue_intent_id=str(
            dispatch_event.get("review_requeue_intent_id") or ""
        ).strip()
        or None,
        prior_workspace_lease=prior_workspace_lease,
    )
    delivery_invoked = False
    direct_workspace_task_id = ""
    direct_prepared_workspace_lease: Mapping[str, Any] | None = None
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
            if launch_rcpt_conflict:
                raise StaleDispatchBeforeLaunch(
                    f"Skipped recovery dispatch for {request.task_id or queue_event_id}: "
                    "conflicting recovery_receipt_id across queue, request, and dispatch event."
                )
            pre_task_id = str(request.task_id or "")
            pre_task_gen = _parse_positive_int_generation(
                request.metadata.get("task_generation")
            ) or 0
            pre_actor = _recovery_canonical_agent(
                config,
                request.metadata.get("logical_agent_id") or request.agent_id,
            )
            pre_role = _recovery_role_from_reason(request.reason)
            pre_task = latest_task_map.get(pre_task_id)
            pre_canonical_receipt = (
                _canonical_worker_recovery_receipt(latest_status, pre_task)
                if isinstance(pre_task, Mapping)
                else None
            )
            historical_handoff_cleared = False
            pre_recovery_receipt_id = active_recovery_receipt_id
            if pre_recovery_receipt_id:
                if _is_historical_materialized_recovery_handoff(
                    config,
                    pre_task,
                    pre_canonical_receipt,
                    receipt_id=pre_recovery_receipt_id,
                    queue_event_id=str(queue_event_id or ""),
                    worker_role=pre_role,
                    request_reason=request.reason,
                    dispatch_event=dispatch_event,
                ):
                    active_recovery_receipt_id = ""
                    historical_handoff_cleared = True
                else:
                    if launch_rcpt_missing_or_empty:
                        raise StaleDispatchBeforeLaunch(
                            f"Skipped recovery dispatch for {pre_task_id}: "
                            f"recovery receipt {pre_recovery_receipt_id} is missing or empty "
                            "in queue/request/event metadata."
                        )
                    pre_queue_ok = _recovery_queue_identity_matches(
                        config,
                        state,
                        receipt_id=pre_recovery_receipt_id,
                        task_id=pre_task_id,
                        task_generation=pre_task_gen,
                        queue_event_id=str(queue_event_id or ""),
                        worker_run_id=None,
                        worker_agent=pre_actor,
                        worker_role=pre_role,
                    )
                    pre_canonical_ok = (
                        pre_canonical_receipt is not None
                        and str(pre_canonical_receipt.get("receipt_id") or "")
                        == pre_recovery_receipt_id
                        and _recovery_replacement_identity_matches(
                            pre_canonical_receipt,
                            config=config,
                            task_id=pre_task_id,
                            task_generation=pre_task_gen,
                            queue_event_id=str(queue_event_id or ""),
                            worker_run_id=None,
                            worker_agent=pre_actor,
                            worker_role=pre_role,
                            expected_owner=str(pre_task.get("owner") or "")
                            if isinstance(pre_task, Mapping)
                            else None,
                            expected_reviewer=str(pre_task.get("reviewer") or "")
                            if isinstance(pre_task, Mapping)
                            else None,
                            expected_receipt_id=pre_recovery_receipt_id,
                            is_runtime=False,
                        )
                    )
                    pre_runtime_receipts = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
                    pre_runtime_receipt = (
                        pre_runtime_receipts.get(pre_recovery_receipt_id)
                        if isinstance(pre_runtime_receipts, Mapping)
                        else None
                    )
                    pre_runtime_ok = (
                        pre_runtime_receipt is None
                        and not (
                            isinstance(pre_runtime_receipts, Mapping)
                            and pre_recovery_receipt_id in pre_runtime_receipts
                        )
                    ) or _recovery_replacement_identity_matches(
                        pre_runtime_receipt,
                        config=config,
                        task_id=pre_task_id,
                        task_generation=pre_task_gen,
                        queue_event_id=str(queue_event_id or ""),
                        worker_run_id=None,
                        worker_agent=pre_actor,
                        worker_role=pre_role,
                        expected_owner=str(pre_task.get("owner") or "")
                        if isinstance(pre_task, Mapping)
                        else None,
                        expected_reviewer=str(pre_task.get("reviewer") or "")
                        if isinstance(pre_task, Mapping)
                        else None,
                        expected_receipt_id=pre_recovery_receipt_id,
                        is_runtime=True,
                    )
                    if not (pre_queue_ok and pre_canonical_ok and pre_runtime_ok):
                        raise StaleDispatchBeforeLaunch(
                            f"Skipped recovery dispatch for {pre_task_id}: "
                            f"recovery receipt {pre_recovery_receipt_id} identity "
                            "or existing binding conflicts."
                        )
            elif not historical_handoff_cleared:
                if _unscoped_recovery_receipt_conflict(
                    state,
                    canonical_receipt=pre_canonical_receipt,
                    task_id=pre_task_id,
                    task_generation=pre_task_gen,
                    queue_event_id=str(queue_event_id or ""),
                    worker_run_id=None,
                ) or (
                    direct_committed_state is not None
                    and _unscoped_recovery_receipt_conflict(
                        direct_committed_state,
                        canonical_receipt=pre_canonical_receipt,
                        task_id=pre_task_id,
                        task_generation=pre_task_gen,
                        queue_event_id=str(queue_event_id or ""),
                        worker_run_id=None,
                    )
                ):
                    raise StaleDispatchBeforeLaunch(
                        f"Skipped dispatch for {pre_task_id}: "
                        "existing canonical or runtime recovery receipt conflicts "
                        "with this queue event."
                    )
            if direct_committed_state is not None:
                direct_task_id = str(request.task_id or "")
                try:
                    direct_task_gen = int(request.metadata.get("task_generation") or 0)
                except (TypeError, ValueError):
                    direct_task_gen = 0
                direct_task = latest_task_map.get(direct_task_id)
                direct_actor = _recovery_canonical_agent(
                    config,
                    request.metadata.get("logical_agent_id") or request.agent_id,
                )
                direct_role = _recovery_role_from_reason(request.reason)
                direct_conflict = _direct_launch_runtime_conflict_reason(
                    config,
                    direct_committed_state,
                    caller_state=state,
                    task_id=direct_task_id,
                    task_generation=direct_task_gen,
                    queue_event_id=str(queue_event_id or ""),
                    recovery_receipt_id=active_recovery_receipt_id,
                    worker_agent=direct_actor,
                    worker_role=direct_role,
                    expected_owner=(
                        str(direct_task.get("owner") or "")
                        if isinstance(direct_task, Mapping)
                        else None
                    ),
                    expected_reviewer=(
                        str(direct_task.get("reviewer") or "")
                        if isinstance(direct_task, Mapping)
                        else None
                    ),
                    request=request,
                    prior_workspace_lease=prior_workspace_lease,
                )
                if direct_conflict:
                    raise DirectLaunchRuntimeConflict(direct_conflict)
                (
                    direct_workspace_task_id,
                    direct_prepared_workspace_lease,
                    direct_lease_conflict,
                ) = _direct_launch_workspace_lease_check_and_extract(
                    config,
                    direct_committed_state,
                    caller_state=state,
                    task_id=direct_task_id,
                    queue_event_id=str(queue_event_id or ""),
                    request=request,
                    prior_workspace_lease=prior_workspace_lease,
                )
                if direct_lease_conflict:
                    raise DirectLaunchRuntimeConflict(direct_lease_conflict)
            delivery_invoked = True
            result = adapter.deliver(request)
    except BaseException:
        if not delivery_invoked:
            # No adapter process can exist yet. Remove the crash-recovery
            # marker so a deliberate stale cancellation is not mistaken for
            # an ambiguous in-flight launch on the next supervisor cycle.
            _discard_unlaunched_runtime_phase_intent(config, state)
        raise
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
    recovery_receipt_id = active_recovery_receipt_id
    worker_req_snapshot = request_snapshot(request)
    if not recovery_receipt_id and isinstance(worker_req_snapshot.get("metadata"), dict):
        worker_req_snapshot["metadata"].pop("recovery_receipt_id", None)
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
        "request_snapshot": worker_req_snapshot,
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
        if recovery_receipt_id:
            q_record["recovery_receipt_id"] = recovery_receipt_id
    recovery_worker_actor = ""
    recovery_worker_role = ""
    recovery_task_gen = 0
    expected_owner: str | None = None
    expected_reviewer: str | None = None
    recovery_can_materialize = False
    if recovery_receipt_id:
        try:
            recovery_task_gen = int(request.metadata.get("task_generation") or 0)
        except (TypeError, ValueError):
            recovery_task_gen = 0
        recovery_worker_actor = _recovery_worker_actor(config, worker_record)
        recovery_worker_role = _recovery_worker_role(
            worker_record, dispatch_event.get("reason")
        )
        latest_recovery_task = (
            latest_task_map.get(str(request.task_id or ""))
            if isinstance(latest_task_map, Mapping)
            else None
        )
        expected_owner = (
            str(latest_recovery_task.get("owner") or "")
            if isinstance(latest_recovery_task, Mapping)
            else None
        )
        expected_reviewer = (
            str(latest_recovery_task.get("reviewer") or "")
            if isinstance(latest_recovery_task, Mapping)
            else None
        )
        runtime_receipts_map = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
        has_runtime_receipt = (
            isinstance(runtime_receipts_map, Mapping)
            and recovery_receipt_id in runtime_receipts_map
        )
        queue_ok = _recovery_queue_identity_matches(
            config,
            state,
            receipt_id=recovery_receipt_id,
            task_id=str(request.task_id or ""),
            task_generation=recovery_task_gen,
            queue_event_id=str(queue_event_id or ""),
            worker_run_id=str(worker_run_id),
            worker_agent=recovery_worker_actor,
            worker_role=recovery_worker_role,
        )
        runtime_materialized = False
        if queue_ok and has_runtime_receipt:
            runtime_materialized = _apply_runtime_worker_recovery_materialized(
                state,
                config=config,
                receipt_id=recovery_receipt_id,
                task_id=str(request.task_id or ""),
                task_generation=recovery_task_gen,
                queue_event_id=str(queue_event_id or ""),
                worker_run_id=str(worker_run_id),
                worker_agent=recovery_worker_actor,
                worker_role=recovery_worker_role,
                expected_owner=expected_owner,
                expected_reviewer=expected_reviewer,
            )
        recovery_can_materialize = queue_ok and (
            not has_runtime_receipt or runtime_materialized
        )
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
        if direct_committed_state is not None:
            state_to_save, committed_recovery_ok = (
                _merge_direct_launch_into_committed_state(
                    config,
                    direct_committed_state,
                    caller_state=state,
                    worker_record=worker_record,
                    queue_event_id=queue_event_id,
                    dispatch_event=dispatch_event,
                    recovery_receipt_id=recovery_receipt_id,
                    recovery_task_gen=recovery_task_gen,
                    recovery_worker_actor=recovery_worker_actor,
                    recovery_worker_role=recovery_worker_role,
                    expected_owner=expected_owner,
                    expected_reviewer=expected_reviewer,
                    result_pid=result_pid,
                    result_pid_start_ticks=result_pid_start_ticks,
                    result_process_generation=result_process_generation,
                    task_id=request.task_id,
                    agent_id=agent["id"],
                    provider=request.provider,
                    workspace_task_id=direct_workspace_task_id,
                    prepared_workspace_lease=direct_prepared_workspace_lease,
                )
            )
            recovery_can_materialize = (
                recovery_can_materialize and committed_recovery_ok
            )
            save_runtime_state(config, state_to_save)
        else:
            save_runtime_state(config, state)
    else:
        _persist_runtime_phase_launch_receipt(config, state, worker_record)
    if (
        recovery_receipt_id
        and recovery_can_materialize
        and config.get("paths", {}).get("status_file")
    ):
        deferred_materializations = _DEFERRED_RECOVERY_MATERIALIZATIONS.get()
        if deferred_materializations is not None:
            deferred_materializations.append(
                {
                    "receipt_id": recovery_receipt_id,
                    "task_id": str(request.task_id or ""),
                    "task_generation": int(request.metadata.get("task_generation") or 0),
                    "queue_event_id": str(queue_event_id or ""),
                    "worker_run_id": str(worker_run_id),
                    "worker_agent": recovery_worker_actor,
                    "worker_role": recovery_worker_role,
                }
            )
        else:
            mark_worker_recovery_materialized(
                config,
                receipt_id=recovery_receipt_id,
                task_id=str(request.task_id or ""),
                task_generation=int(request.metadata.get("task_generation") or 0),
                queue_event_id=str(queue_event_id or ""),
                worker_run_id=str(worker_run_id),
                worker_agent=recovery_worker_actor,
                worker_role=recovery_worker_role,
                sync_projection=False,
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
        if (
            _RUNTIME_PHASE_RESERVATION.get() is None
            and _pending_runtime_phase_launch_reservation(current) is not None
        ):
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
        record = queue_status(state, event_id)
        event_key = str(event.get("event_key") or "")
        if event_key and record.get("event_key") != event_key:
            record["event_key"] = event_key
            changed = True
        if record.get("status") in {"completed", "failed"}:
            continue
        if record.get("status") in {"started", "waiting_approval"} and record.get("lease_owner") and record.get("run_id"):
            started_worker = state.get("workers", {}).get(str(record.get("run_id") or ""))
            if isinstance(started_worker, Mapping):
                changed = (
                    _sync_started_todo_worker_status(
                        config,
                        state,
                        started_worker,
                        status=status,
                        task_map=task_map,
                    )
                    or changed
                )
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
        active_worker = next(
            (
                worker
                for worker in state.get("workers", {}).values()
                if worker.get("queue_event_id") == event_id and worker.get("status") in active_statuses
            ),
            None,
        )
        if active_worker:
            desired_status = "waiting_approval" if active_worker.get("status") == "waiting_approval" else "started"
            active_run_id = active_worker.get("run_id") or event_id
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
        if (
            _RUNTIME_PHASE_RESERVATION.get() is None
            and config.get("paths", {}).get("state_file")
        ):
            pq_task = task_map.get(task_id)
            (
                pq_receipt_id,
                pq_rcpt_conflict,
                _pq_rcpt_missing,
            ) = _resolve_launch_recovery_receipt_id(
                state,
                queue_event_id=str(event_id or ""),
                dispatch_event=event,
                committed_state=current,
            )
            if pq_rcpt_conflict:
                pq_receipt_id = ""
            pq_role = _recovery_role_from_reason(event.get("reason"))
            if pq_receipt_id and isinstance(pq_task, Mapping):
                pq_canonical_receipt = _canonical_worker_recovery_receipt(
                    status, pq_task
                )
                if _is_historical_materialized_recovery_handoff(
                    config,
                    pq_task,
                    pq_canonical_receipt,
                    receipt_id=pq_receipt_id,
                    queue_event_id=str(event_id or ""),
                    worker_role=pq_role,
                    request_reason=event.get("reason"),
                    dispatch_event=event,
                ):
                    pq_receipt_id = ""
            try:
                pq_task_gen = int(event.get("task_generation") or 0)
            except (TypeError, ValueError):
                pq_task_gen = 0
            pq_conflict = _direct_launch_runtime_conflict_reason(
                config,
                current,
                caller_state=state,
                task_id=task_id,
                task_generation=pq_task_gen,
                queue_event_id=str(event_id or ""),
                recovery_receipt_id=pq_receipt_id,
                worker_agent=_recovery_canonical_agent(
                    config, event.get("target_agent") or endpoint_id
                ),
                worker_role=pq_role,
                expected_owner=(
                    str(pq_task.get("owner") or "")
                    if isinstance(pq_task, Mapping)
                    else None
                ),
                expected_reviewer=(
                    str(pq_task.get("reviewer") or "")
                    if isinstance(pq_task, Mapping)
                    else None
                ),
                pre_workspace=True,
            )
            if pq_conflict:
                continue
        request = build_request(config, event, agent_id_override=endpoint_id)
        ws_task_id = worker_workspace_task_id(request) or task_id
        prior_ws_lease_present = False
        ws_bucket = state.get("worker_worktrees")
        ws_leases = (
            ws_bucket.get("leases")
            if isinstance(ws_bucket, Mapping)
            else None
        )
        if isinstance(ws_leases, Mapping) and ws_task_id in ws_leases:
            prior_ws_lease_present = True
            prior_ws_lease = deepcopy(ws_leases[ws_task_id])
        else:
            prior_ws_lease = None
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
                latest_task_map=latest_task_map,
                prior_workspace_lease=prior_ws_lease,
            )
        except DirectLaunchRuntimeConflict:
            if _RUNTIME_PHASE_RESERVATION.get() is None and ws_task_id:
                if prior_ws_lease_present:
                    state.setdefault("worker_worktrees", {}).setdefault(
                        "leases", {}
                    )[ws_task_id] = prior_ws_lease
                else:
                    ws_bucket = state.get("worker_worktrees")
                    if isinstance(ws_bucket, dict) and isinstance(
                        ws_bucket.get("leases"), dict
                    ):
                        ws_bucket["leases"].pop(ws_task_id, None)
            continue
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
        for key in ("last_wait_reason", "last_blocking_reason", "last_blocking_reason_at"):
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
            if normalized.get("stop_reason") == "tool_deferred":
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


def registered_agent_names(config: dict[str, Any]) -> list[str]:
    names: dict[str, None] = {}
    for agent_id, agent in (config.get("agents", {}) or {}).items():
        if agent_is_dispatch_slot(agent):
            continue
        display_name = str(agent.get("display_name") or agent.get("name") or agent_id).strip()
        if not display_name or "legacy alias" in display_name.lower():
            continue
        names[display_name] = None
    return list(names)


def known_agent_display_names(config: dict[str, Any]) -> set[str]:
    return set(registered_agent_names(config))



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
    mapping: dict[str, Any] | None,
    *,
    roots: list[str],
    exclude: set[str] | None = None,
) -> list[str]:
    """An absent review graph uses live lanes. Explicit maps remain binding."""

    excluded = {
        canonical_agent_name(config, name).casefold()
        for name in (exclude or set())
        if canonical_agent_name(config, name)
    }
    ordered: list[str] = []
    seen: set[str] = set(excluded)
    if mapping is None:
        configured = [
            name for name in registered_agent_names(config)
            if not reviewer_is_explicit_human_gate(name)
            and agent_dispatch_capacity(config, normalize_agent_id(name)) > 0
        ]
    else:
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
    """Share reviewer discovery between health refresh and assignment."""
    return reassignment_candidate_order(
        config,
        settings.get("reviewer_fallbacks"),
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
    source_authors: set[str] | None = None,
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
    if source_authors is None:
        source_authors = _assignment_source_authors(config, task)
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
                or not _source_reviewer_allowed(candidate_reviewer, source_authors)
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
    status_command_runtime: Mapping[str, Any] | None = None,
) -> tuple[Path, dict[str, str]]:
    """Bind the status child to this runtime, or to a worker's issued one."""

    status_root = config_path(config, "status_file").parent
    issued_env = status_command_runtime_env(
        config,
        {"status_command_runtime": status_command_runtime}
        if status_command_runtime
        else None,
    )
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
    result = _run_status_command(
        [sys.executable, str(script), "recover"],
        cwd=str(config_path(config, "status_file").parent),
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
    result = _run_status_command(
        [
            sys.executable,
            str(script),
            mutation["command"],
            mutation["task_id"],
            mutation["message"],
        ],
        cwd=str(config_path(config, "status_file").parent),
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


def prepare_dispatched_task_status_mutation(
    config: dict[str, Any],
    event: Mapping[str, Any],
    *,
    run_id: str | None = None,
    workspace_path: str | Path | None = None,
    task_map: Mapping[str, Mapping[str, Any]] | None = None,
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
    if tasks is None:
        tasks = task_index_from_status(config, load_status(config))
    task = tasks.get(task_id)
    if not task:
        return None
    if str(task.get("owner") or "").strip() != target_agent:
        return None
    if str(task.get("status") or "").lower() not in eligible_statuses:
        return None

    message = {
        REASON_OWNED_READY: f"Supervisor auto-started {task_id} after successful dispatch.",
        REASON_OWNED_FINALIZE: f"Supervisor resumed {task_id} for finalize after successful dispatch.",
        REASON_OWNED_IN_PROGRESS: f"Supervisor re-dispatched {task_id}; task remains in progress.",
    }[reason]
    return {
        "actor": target_agent,
        "command": command_name,
        "dispatch_reason": reason,
        "expected_statuses": sorted(eligible_statuses),
        "message": message,
        "run_id": lease_run_id,
        "task_id": task_id,
        "workspace_path": workspace_binding,
    }


def sync_dispatched_task_status_batch(
    config: dict[str, Any],
    deferred: list[tuple[dict[str, Any], str | None, str | None]],
    *,
    status_command_runtime: Mapping[str, Any] | None = None,
) -> bool:
    """Commit lease-bound dispatch mutations through one ai-status process.

    Slow payload rendering and subprocess work happen after runtime admission is
    released.  ``ai_status.py`` revalidates every worker lease against one
    runtime snapshot, applies every owner/status CAS to one authoritative task
    snapshot, and publishes one activity outbox transaction.  One invalid row
    aborts the whole canonical batch.
    """

    if not deferred:
        return False
    try:
        status = load_status(config)
    except (KeyError, OSError, RuntimeError):
        return False
    task_map = task_index_from_status(config, status)
    mutations: list[dict[str, Any]] = []
    seen_task_ids: set[str] = set()
    for event, run_id, workspace_path in deferred:
        mutation = prepare_dispatched_task_status_mutation(
            config,
            event,
            run_id=run_id,
            workspace_path=workspace_path,
            task_map=task_map,
        )
        if mutation is None:
            continue
        task_id = str(mutation["task_id"])
        if task_id in seen_task_ids:
            continue
        seen_task_ids.add(task_id)
        mutation.pop("dispatch_reason", None)
        mutations.append(mutation)
    if not mutations:
        return False

    script, env = status_command_subprocess_context(
        config,
        status_command_runtime=status_command_runtime,
    )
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
        result = _run_status_command(
            [
                sys.executable,
                str(script),
                "supervisor-dispatch-batch",
                str(payload_path),
            ],
            cwd=str(config_path(config, "status_file").parent),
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
    recovery_projection_sync: dict[str, bool] | None = None,
    recovery_materializations: list[dict[str, Any]] | None = None,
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

    materialization_applied = False
    for item in recovery_materializations or ():
        if mark_worker_recovery_materialized(
            config,
            receipt_id=str(item.get("receipt_id") or ""),
            task_id=str(item.get("task_id") or ""),
            task_generation=int(item.get("task_generation") or 0),
            queue_event_id=str(item.get("queue_event_id") or ""),
            worker_run_id=str(item.get("worker_run_id") or ""),
            worker_agent=item.get("worker_agent"),
            worker_role=item.get("worker_role"),
            sync_projection=False,
        ):
            materialization_applied = True
            if recovery_projection_sync is not None:
                recovery_projection_sync["pending"] = True

    sync_changed = sync_dispatched_task_status_batch(
        config,
        dispatch_status_syncs,
    )
    if sync_changed and recovery_projection_sync is not None:
        recovery_projection_sync["pending"] = False
    if (
        materialization_applied
        and not sync_changed
        and recovery_projection_sync is None
    ):
        sync_status_pipeline(config)
    return archive_changed or materialization_applied or sync_changed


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
    recovery_receipt_id: str | None = None,
    review_requeue_intent_id: str | None = None,
    prior_workspace_lease: Any = _UNSET_WORKSPACE_LEASE,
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
    effective_recovery_receipt_id = (
        str(request.metadata.get("recovery_receipt_id") or "").strip()
        if recovery_receipt_id is None
        else str(recovery_receipt_id).strip()
    )
    effective_requeue_intent_id = str(
        review_requeue_intent_id
        or request.metadata.get("review_requeue_intent_id")
        or ""
    ).strip()
    snapshot = request_snapshot(request)
    if not effective_recovery_receipt_id and isinstance(snapshot.get("metadata"), dict):
        snapshot["metadata"].pop("recovery_receipt_id", None)
    intent_event = {
        "event_id": queue_event_id,
        "task_id": request.task_id,
        "task_generation": request.metadata.get("task_generation"),
        "target_agent": request.agent_id,
        "target_display_name": request.metadata.get("target_display_name")
        or display_name_for(config, request.agent_id),
        "provider": request.provider,
        "reason": request.reason,
    }
    if effective_recovery_receipt_id:
        intent_event["recovery_receipt_id"] = effective_recovery_receipt_id
    if effective_requeue_intent_id:
        intent_event["review_requeue_intent_id"] = effective_requeue_intent_id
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
        "recovery_receipt_id": effective_recovery_receipt_id or None,
        "request_snapshot": snapshot,
        "event": intent_event,
    }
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
        ws_lease_record, ws_lease_conflict = (
            _build_reservation_workspace_lease_record(
                config,
                current,
                scratch,
                task_id=str(request.task_id or ""),
                queue_event_id=str(queue_event_id or ""),
                request=request,
                prior_workspace_lease=prior_workspace_lease,
            )
        )
        if ws_lease_conflict:
            raise RuntimeError(ws_lease_conflict)
        if ws_lease_record is not None:
            intent["workspace_lease"] = deepcopy(ws_lease_record)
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
                existing_intent = reservation.get("launch_intent")
                if existing_intent is not None and not isinstance(
                    existing_intent, Mapping
                ):
                    conflict = True
                elif isinstance(existing_intent, Mapping):
                    intent_ws_raw = existing_intent.get("workspace_lease")
                    if intent_ws_raw is not None:
                        if not isinstance(intent_ws_raw, Mapping):
                            conflict = True
                        else:
                            ws_tid = str(
                                intent_ws_raw.get("workspace_task_id") or ""
                            ).strip()
                            scratch_leases, scratch_ok = (
                                _direct_launch_runtime_leases(scratch)
                            )
                            if (
                                not scratch_ok
                                or scratch_leases is None
                                or (
                                    ws_tid
                                    and ws_tid in scratch_leases
                                    and scratch_leases.get(ws_tid)
                                    != intent_ws_raw.get("lease")
                                )
                            ):
                                conflict = True
                            else:
                                receipt["workspace_lease"] = deepcopy(
                                    dict(intent_ws_raw)
                                )
                else:
                    ws_lease_record, ws_lease_conflict = (
                        _build_reservation_workspace_lease_record(
                            config,
                            current,
                            scratch,
                            task_id=str(worker.get("task_id") or ""),
                            queue_event_id=str(worker.get("queue_event_id") or ""),
                        )
                    )
                    if ws_lease_conflict:
                        conflict = True
                    elif ws_lease_record is not None:
                        receipt["workspace_lease"] = deepcopy(ws_lease_record)
                if not conflict:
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


def _worker_record_from_runtime_launch_marker(
    config: dict[str, Any],
    intent: Mapping[str, Any],
    marker: Mapping[str, Any],
    status_path: Path,
) -> dict[str, Any] | None:
    snapshot = intent.get("request_snapshot")
    if not isinstance(snapshot, dict):
        return None
    run_id = str(marker.get("run_id") or "")
    task_id = str(intent.get("task_id") or snapshot.get("task_id") or "")
    queue_event_id = str(intent.get("queue_event_id") or "") or None
    raw_pid = marker.get("pid")
    pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
    pid_start_ticks = worker_pid_start_ticks(pid) if pid_is_alive(pid) else None
    if pid_start_ticks is None:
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
    recovery_receipt_id = str(
        metadata.get("recovery_receipt_id")
        or intent.get("recovery_receipt_id")
        or ""
    ).strip()
    return {
        "run_id": run_id,
        "provider": provider,
        "agent_id": agent_id,
        "logical_agent_id": str(metadata.get("logical_agent_id") or agent_id),
        "dispatch_slot_id": metadata.get("dispatch_slot_id"),
        "dispatch_slot": metadata.get("dispatch_slot"),
        "account": provider_account_id(config, provider),
        "task_id": task_id,
        "task_generation": snapshot.get("task_generation")
        or metadata.get("task_generation")
        or intent.get("task_generation"),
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
            or reservation.get("launch_receipt") is not None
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
        raw_intent = reservation_snapshot.get("launch_intent")
        raw_receipt = reservation_snapshot.get("launch_receipt")
        if raw_intent is None and raw_receipt is None:
            # Older/non-launch reservations have no external side effect to
            # adopt. A singleton restart may safely discard that stale token.
            reservations.pop(phase_name, None)
            if not reservations:
                current["supervisor"].pop("runtime_phase_reservations", None)
            save_runtime_state(config, current)
            cleared_legacy = True

    if cleared_legacy:
        return None

    if raw_intent is not None and not isinstance(raw_intent, Mapping):
        return False
    if raw_receipt is not None and not isinstance(raw_receipt, Mapping):
        return False
    intent: Mapping[str, Any] = (
        raw_intent if isinstance(raw_intent, Mapping) else {}
    )
    receipt = raw_receipt if isinstance(raw_receipt, Mapping) else None
    worker: dict[str, Any] | None = None
    if receipt is not None:
        receipt_worker = receipt.get("worker")
        if not isinstance(receipt_worker, Mapping):
            return False
        worker = deepcopy(dict(receipt_worker))
        update_worker_runtime_markers(worker)
    else:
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
        worker = _worker_record_from_runtime_launch_marker(
            config,
            intent,
            marker,
            status_path,
        )
        if worker is None:
            return False

    run_id = str(worker.get("run_id") or "")
    event_id = str(worker.get("queue_event_id") or intent.get("queue_event_id") or "")
    if not run_id or not event_id:
        return False
    if not _worker_has_valid_optional_process_identity(worker):
        return False

    reservation_token = str(reservation_snapshot.get("token") or "")
    if runtime_admission_locked and _DEFERRED_DISPATCH_STATUS_SYNCS.get() is None:
        # Syncing inline would deadlock: the status child waits for the lock
        # this process holds.  Refuse before the reservation is consumed.
        raise RuntimeError(
            "locked reservation recovery requires deferred_dispatch_status_syncs"
        )

    raw_worker_snapshot = worker.get("request_snapshot")
    if raw_worker_snapshot is not None and not isinstance(raw_worker_snapshot, Mapping):
        return False
    worker_snapshot: Mapping[str, Any] = (
        raw_worker_snapshot if isinstance(raw_worker_snapshot, Mapping) else {}
    )
    raw_worker_snapshot_meta = worker_snapshot.get("metadata")
    if raw_worker_snapshot_meta is not None and not isinstance(
        raw_worker_snapshot_meta, Mapping
    ):
        return False
    worker_snapshot_meta: Mapping[str, Any] = (
        raw_worker_snapshot_meta
        if isinstance(raw_worker_snapshot_meta, Mapping)
        else {}
    )
    raw_intent_snapshot = intent.get("request_snapshot")
    if raw_intent_snapshot is not None and not isinstance(raw_intent_snapshot, Mapping):
        return False
    intent_snapshot: Mapping[str, Any] = (
        raw_intent_snapshot if isinstance(raw_intent_snapshot, Mapping) else {}
    )
    raw_intent_snapshot_meta = intent_snapshot.get("metadata")
    if raw_intent_snapshot_meta is not None and not isinstance(
        raw_intent_snapshot_meta, Mapping
    ):
        return False
    intent_snapshot_meta: Mapping[str, Any] = (
        raw_intent_snapshot_meta
        if isinstance(raw_intent_snapshot_meta, Mapping)
        else {}
    )
    raw_intent_event = intent.get("event")
    if raw_intent_event is not None and not isinstance(raw_intent_event, Mapping):
        return False
    intent_event: Mapping[str, Any] = (
        raw_intent_event if isinstance(raw_intent_event, Mapping) else {}
    )
    # Keep worker.metadata tolerant of non-Mapping debris so unrelated tasks
    # are not starved by a malformed envelope metadata field.
    worker_metadata = (
        worker.get("metadata") if isinstance(worker.get("metadata"), Mapping) else {}
    )

    observed_event_ids = {
        str(v).strip()
        for v in (
            worker.get("queue_event_id"),
            intent.get("queue_event_id"),
            intent_event.get("event_id"),
        )
        if str(v or "").strip()
    }
    if len(observed_event_ids) != 1 or event_id not in observed_event_ids:
        return False
    if (
        raw_intent is not None
        and "queue_event_id" in intent
        and str(intent.get("queue_event_id") or "").strip()
        and str(intent.get("queue_event_id") or "").strip()
        != str(worker.get("queue_event_id") or "").strip()
    ):
        return False

    observed_task_ids = {
        str(v).strip()
        for v in (
            worker.get("task_id"),
            worker_snapshot.get("task_id"),
            intent.get("task_id"),
            intent_snapshot.get("task_id"),
            intent_event.get("task_id"),
        )
        if str(v or "").strip()
    }
    if len(observed_task_ids) > 1:
        return False
    worker_task_id = next(iter(observed_task_ids)) if observed_task_ids else ""

    status_file = (
        config.get("paths", {}).get("status_file")
        if isinstance(config.get("paths"), Mapping)
        else None
    )
    if status_file and not worker_task_id:
        return False

    observed_gens: set[int] = set()
    for raw_gen in (
        worker.get("task_generation"),
        worker_metadata.get("task_generation"),
        worker_snapshot.get("task_generation"),
        worker_snapshot_meta.get("task_generation"),
        intent.get("task_generation"),
        intent_snapshot.get("task_generation"),
        intent_snapshot_meta.get("task_generation"),
        intent_event.get("task_generation"),
    ):
        if raw_gen is None:
            continue
        parsed_gen = _parse_positive_int_generation(raw_gen)
        if parsed_gen is None:
            return False
        observed_gens.add(parsed_gen)
    if len(observed_gens) > 1:
        return False
    if raw_worker_snapshot is not None:
        bound_gens = (
            worker.get("task_generation"),
            worker_snapshot.get("task_generation"),
            worker_snapshot_meta.get("task_generation"),
        )
        if any(
            isinstance(v, bool) or not isinstance(v, int) or v < 1
            for v in bound_gens
        ):
            return False
        if len({int(v) for v in bound_gens}) != 1:
            return False
    worker_task_generation = next(iter(observed_gens)) if observed_gens else 0
    if status_file and worker_task_generation < 1:
        return False

    w_rcpt = str(worker.get("recovery_receipt_id") or "").strip()
    w_meta_rcpt = str(worker_metadata.get("recovery_receipt_id") or "").strip()
    w_snap_rcpt = str(worker_snapshot_meta.get("recovery_receipt_id") or "").strip()
    i_rcpt = str(intent.get("recovery_receipt_id") or "").strip()
    i_snap_rcpt = str(intent_snapshot_meta.get("recovery_receipt_id") or "").strip()
    i_ev_rcpt = str(intent_event.get("recovery_receipt_id") or "").strip()
    all_res_rcpts = {
        v
        for v in (w_rcpt, w_meta_rcpt, w_snap_rcpt, i_rcpt, i_snap_rcpt, i_ev_rcpt)
        if v
    }
    if len(all_res_rcpts) > 1:
        return False
    candidate_rcpt = next(iter(all_res_rcpts)) if all_res_rcpts else ""

    worker_actor, worker_actor_ok = _strict_worker_actor(config, worker)
    if not worker_actor_ok:
        return False
    if raw_worker_snapshot is not None and not str(worker.get("agent_id") or "").strip():
        return False
    intent_actor, intent_actor_ok = _collect_consistent_actor(
        config,
        (
            intent.get("agent_id"),
            intent_snapshot.get("agent_id"),
            intent_snapshot_meta.get("logical_agent_id"),
            intent_snapshot_meta.get("dispatch_slot_id"),
            intent_event.get("target_agent"),
        ),
        fallback_values=(
            intent.get("provider"),
            intent_snapshot.get("provider"),
            intent_event.get("provider"),
        ),
    )
    if not intent_actor_ok:
        return False
    if (
        worker_actor
        and intent_actor
        and worker_actor.casefold() != intent_actor.casefold()
    ):
        return False
    observed_roles = {
        _recovery_role_from_reason(reason_val)
        for reason_val in (
            worker_snapshot.get("reason"),
            intent_snapshot.get("reason"),
            intent_event.get("reason"),
        )
        if str(reason_val or "").strip()
    }
    if len(observed_roles) > 1:
        return False

    adopted = False
    historical_handoff_cleared = False
    recovery_receipt_id = ""
    adopted_queue_intent: dict[str, Any] | None = None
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
        if current_reservation is None:
            return False
        worker_role = _recovery_worker_role(worker, intent_event.get("reason"))

        # Unconditional queue identity & conflict check (read-only).
        queue_events_map = (
            (current.get("queue") or {}).get("events")
            if isinstance(current.get("queue"), Mapping)
            else None
        )
        existing_queue_record = (
            queue_events_map.get(event_id)
            if isinstance(queue_events_map, Mapping)
            else None
        )
        queue_rcpt = ""
        queue_intent_for_handoff: Mapping[str, Any] = {}
        if isinstance(existing_queue_record, Mapping):
            q_run_id = str(existing_queue_record.get("run_id") or "").strip()
            q_lease_owner = str(
                existing_queue_record.get("lease_owner") or ""
            ).strip()
            q_status = str(existing_queue_record.get("status") or "").strip().lower()
            if q_run_id and q_run_id != run_id:
                return False
            if q_lease_owner and q_lease_owner != run_id:
                return False
            if q_status in {
                "started",
                "waiting_approval",
                "completed",
                "failed",
            } and not (
                q_run_id == run_id and (not q_lease_owner or q_lease_owner == run_id)
            ):
                return False
            raw_qi = existing_queue_record.get("intent")
            if raw_qi is not None and not isinstance(raw_qi, Mapping):
                return False
            if isinstance(raw_qi, Mapping):
                queue_intent_for_handoff = raw_qi
                adopted_queue_intent = deepcopy(dict(raw_qi))
                qi_task_id = str(raw_qi.get("task_id") or "").strip()
                if qi_task_id and worker_task_id and qi_task_id != worker_task_id:
                    return False
                if raw_qi.get("task_generation") is not None:
                    qi_gen = _parse_positive_int_generation(raw_qi.get("task_generation"))
                    if qi_gen is None or (
                        worker_task_generation > 0 and qi_gen != worker_task_generation
                    ):
                        return False
                qi_target = _recovery_canonical_agent(
                    config, raw_qi.get("target_agent")
                )
                if (
                    qi_target
                    and worker_actor
                    and qi_target.casefold() != worker_actor.casefold()
                ):
                    return False
                qi_reason = raw_qi.get("reason")
                if (
                    str(qi_reason or "").strip()
                    and _recovery_role_from_reason(qi_reason) != worker_role
                ):
                    return False
            q_rcpt = str(
                existing_queue_record.get("recovery_receipt_id") or ""
            ).strip()
            qi_rcpt = str(
                queue_intent_for_handoff.get("recovery_receipt_id") or ""
            ).strip()
            if q_rcpt and qi_rcpt and q_rcpt != qi_rcpt:
                return False
            queue_rcpt = q_rcpt or qi_rcpt
            if candidate_rcpt and queue_rcpt and candidate_rcpt != queue_rcpt:
                return False

        # Unconditional canonical identity & recovery receipt check.
        expected_owner: str | None = None
        expected_reviewer: str | None = None
        canonical_receipt_for_unscoped: Any = None
        effective_check_rcpt = candidate_rcpt or queue_rcpt
        if status_file:
            with canonical_task_state_lock_file(
                status_file,
                shared=True,
                nonblocking=False,
            ):
                canonical_status = load_status(config)
                canonical_task_map = task_index_from_status(config, canonical_status)
                canonical_task = canonical_task_map.get(worker_task_id)
                if (
                    canonical_task is None
                    or canonical_task.get("review_decision_intent")
                    not in (None, {}, [])
                    or task_generation(canonical_task) != worker_task_generation
                ):
                    return False
                if (
                    raw_worker_snapshot is not None
                    and not worker_matches_current_task_generation(
                        worker, canonical_task
                    )
                ):
                    return False
                expected_owner = str(canonical_task.get("owner") or "")
                expected_reviewer = str(canonical_task.get("reviewer") or "")
                expected_role_actor = _recovery_canonical_agent(
                    config,
                    expected_reviewer if worker_role == "reviewer" else expected_owner,
                )
                if (
                    expected_role_actor
                    and worker_actor
                    and expected_role_actor.casefold() != worker_actor.casefold()
                ):
                    return False
                canonical_receipt = _canonical_worker_recovery_receipt(
                    canonical_status, canonical_task
                )
                canonical_receipt_for_unscoped = canonical_receipt
                if effective_check_rcpt:
                    handoff_event = dict(intent_event)
                    if not str(handoff_event.get("review_requeue_intent_id") or "").strip():
                        requeue_id = str(
                            queue_intent_for_handoff.get("review_requeue_intent_id")
                            or intent_snapshot_meta.get("review_requeue_intent_id")
                            or worker_metadata.get("review_requeue_intent_id")
                            or worker_snapshot_meta.get("review_requeue_intent_id")
                            or ""
                        ).strip()
                        if requeue_id:
                            handoff_event["review_requeue_intent_id"] = requeue_id
                    handoff_reason = (
                        worker_snapshot.get("reason")
                        or intent_snapshot.get("reason")
                        or queue_intent_for_handoff.get("reason")
                        or intent_event.get("reason")
                    )
                    assignment_ok = (
                        worker_matches_current_assignment(
                            config, worker, canonical_task_map
                        )
                        if raw_worker_snapshot is not None
                        else True
                    )
                    if assignment_ok and _is_historical_materialized_recovery_handoff(
                        config,
                        canonical_task,
                        canonical_receipt,
                        receipt_id=effective_check_rcpt,
                        queue_event_id=event_id,
                        worker_role=worker_role,
                        request_reason=handoff_reason,
                        dispatch_event=handoff_event,
                    ):
                        historical_handoff_cleared = True
                        recovery_receipt_id = ""
                        worker["recovery_receipt_id"] = None
                        if isinstance(worker.get("metadata"), dict):
                            worker["metadata"].pop("recovery_receipt_id", None)
                        if isinstance(worker.get("request_snapshot"), dict) and isinstance(
                            worker["request_snapshot"].get("metadata"), dict
                        ):
                            worker["request_snapshot"]["metadata"].pop(
                                "recovery_receipt_id", None
                            )
                    else:
                        if (
                            ("recovery_receipt_id" in worker and not w_rcpt)
                            or (
                                raw_intent is not None
                                and "recovery_receipt_id" in intent
                                and not i_rcpt
                            )
                            or not candidate_rcpt
                        ):
                            return False
                        recovery_receipt_id = candidate_rcpt
                        if (
                            canonical_receipt is None
                            or str(canonical_receipt.get("receipt_id") or "")
                            != recovery_receipt_id
                            or not _recovery_replacement_identity_matches(
                                canonical_receipt,
                                config=config,
                                task_id=worker_task_id,
                                task_generation=worker_task_generation,
                                queue_event_id=event_id,
                                worker_run_id=run_id,
                                worker_agent=worker_actor,
                                worker_role=worker_role,
                                expected_owner=expected_owner,
                                expected_reviewer=expected_reviewer,
                                expected_receipt_id=recovery_receipt_id,
                                is_runtime=False,
                            )
                        ):
                            return False
                elif _unscoped_recovery_receipt_conflict(
                    {},
                    canonical_receipt=canonical_receipt,
                    task_id=worker_task_id,
                    task_generation=worker_task_generation,
                    queue_event_id=event_id,
                    worker_run_id=run_id,
                ):
                    return False
        elif effective_check_rcpt:
            if (
                ("recovery_receipt_id" in worker and not w_rcpt)
                or (
                    raw_intent is not None
                    and "recovery_receipt_id" in intent
                    and not i_rcpt
                )
                or not candidate_rcpt
            ):
                return False
            recovery_receipt_id = candidate_rcpt

        active_statuses = {
            str(value)
            for value in ready_dispatch_settings(config).get(
                "active_worker_statuses", []
            )
        }
        worker_is_active = str(worker.get("status") or "") in active_statuses
        existing_workers = current.get("workers")
        if isinstance(existing_workers, Mapping):
            if run_id in existing_workers and not _persisted_worker_matches_reservation_identity(
                config,
                existing_workers.get(run_id),
                expected_worker=worker,
                run_id=run_id,
                task_id=worker_task_id,
                task_generation=worker_task_generation,
                queue_event_id=event_id,
                worker_actor=worker_actor,
                worker_role=worker_role,
                recovery_receipt_id=recovery_receipt_id,
            ):
                return False
            for other_run_id, other_worker in existing_workers.items():
                if other_run_id == run_id or not isinstance(other_worker, Mapping):
                    continue
                if str(other_worker.get("status") or "") not in active_statuses:
                    continue
                if str(other_worker.get("queue_event_id") or "").strip() == event_id:
                    return False
                other_meta = (
                    other_worker.get("metadata")
                    if isinstance(other_worker.get("metadata"), Mapping)
                    else {}
                )
                other_snap = (
                    other_worker.get("request_snapshot")
                    if isinstance(other_worker.get("request_snapshot"), Mapping)
                    else {}
                )
                other_snap_meta = (
                    other_snap.get("metadata")
                    if isinstance(other_snap.get("metadata"), Mapping)
                    else {}
                )
                other_rcpts = {
                    str(v).strip()
                    for v in (
                        other_worker.get("recovery_receipt_id"),
                        other_meta.get("recovery_receipt_id"),
                        other_snap_meta.get("recovery_receipt_id"),
                    )
                    if str(v or "").strip()
                }
                if recovery_receipt_id and recovery_receipt_id in other_rcpts:
                    return False
                if (
                    worker_is_active
                    and worker_task_id
                    and str(other_worker.get("task_id") or "").strip() == worker_task_id
                ):
                    other_gen = (
                        _parse_positive_int_generation(
                            other_worker.get("task_generation")
                        )
                        or 0
                    )
                    if (
                        worker_task_generation <= 0
                        or other_gen <= 0
                        or other_gen == worker_task_generation
                        or pid_is_alive(other_worker.get("pid"))
                    ):
                        return False

        if isinstance(queue_events_map, Mapping):
            for other_ev_id, other_q in queue_events_map.items():
                if str(other_ev_id) == event_id or not isinstance(other_q, Mapping):
                    continue
                other_q_status = str(other_q.get("status") or "").strip().lower()
                if other_q_status not in {"started", "waiting_approval"}:
                    continue
                other_q_run = str(
                    other_q.get("run_id") or other_q.get("lease_owner") or ""
                ).strip()
                if other_q_run and other_q_run == run_id:
                    continue
                other_qi = (
                    other_q.get("intent")
                    if isinstance(other_q.get("intent"), Mapping)
                    else {}
                )
                other_q_rcpt = str(
                    other_q.get("recovery_receipt_id")
                    or other_qi.get("recovery_receipt_id")
                    or ""
                ).strip()
                if recovery_receipt_id and other_q_rcpt == recovery_receipt_id:
                    return False
                other_q_task = str(other_qi.get("task_id") or "").strip()
                other_q_gen = (
                    _parse_positive_int_generation(other_qi.get("task_generation"))
                    or 0
                )
                if (
                    worker_is_active
                    and worker_task_id
                    and other_q_task == worker_task_id
                    and (
                        worker_task_generation <= 0
                        or other_q_gen <= 0
                        or other_q_gen == worker_task_generation
                    )
                ):
                    return False

        has_runtime_receipt = False
        if recovery_receipt_id:
            if not _recovery_queue_identity_matches(
                config,
                current,
                receipt_id=recovery_receipt_id,
                task_id=worker_task_id,
                task_generation=worker_task_generation,
                queue_event_id=event_id,
                worker_run_id=run_id,
                worker_agent=worker_actor,
                worker_role=worker_role,
            ):
                return False
            runtime_receipts = current.get(WORKER_RECOVERY_RECEIPTS_KEY)
            has_runtime_receipt = (
                isinstance(runtime_receipts, Mapping)
                and recovery_receipt_id in runtime_receipts
            )
            if has_runtime_receipt and not _apply_runtime_worker_recovery_materialized(
                current,
                config=config,
                receipt_id=recovery_receipt_id,
                task_id=worker_task_id,
                task_generation=worker_task_generation,
                queue_event_id=event_id,
                worker_run_id=run_id,
                worker_agent=worker_actor,
                worker_role=worker_role,
                expected_owner=expected_owner,
                expected_reviewer=expected_reviewer,
                dry_run=True,
            ):
                return False
        elif not historical_handoff_cleared and _unscoped_recovery_receipt_conflict(
            current,
            canonical_receipt=canonical_receipt_for_unscoped,
            task_id=worker_task_id,
            task_generation=worker_task_generation,
            queue_event_id=event_id,
            worker_run_id=run_id,
        ):
            return False
        ws_ok, adopted_ws_task_id, adopted_ws_lease = (
            _validate_reservation_workspace_lease_for_adoption(
                current,
                current_reservation,
                worker=worker,
                intent=intent,
                task_id=worker_task_id,
                queue_event_id=event_id,
                recovery_receipt_id=recovery_receipt_id,
            )
        )
        if not ws_ok:
            return False
        current.setdefault("workers", {}).setdefault(run_id, deepcopy(worker))
        persisted_worker = current["workers"][run_id]
        queue_record = queue_status(current, event_id)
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
        queue_record["attempt_count"] = max(
            int(queue_record.get("attempt_count", 0) or 0),
            int(intent.get("attempt_count", 1) or 1),
        )
        if recovery_receipt_id:
            if not persisted_worker.get("recovery_receipt_id"):
                persisted_worker["recovery_receipt_id"] = recovery_receipt_id
            queue_record["recovery_receipt_id"] = recovery_receipt_id
            if has_runtime_receipt and not _apply_runtime_worker_recovery_materialized(
                current,
                config=config,
                receipt_id=recovery_receipt_id,
                task_id=worker_task_id,
                task_generation=worker_task_generation,
                queue_event_id=event_id,
                worker_run_id=run_id,
                worker_agent=worker_actor,
                worker_role=worker_role,
                expected_owner=expected_owner,
                expected_reviewer=expected_reviewer,
            ):
                return False
        elif historical_handoff_cleared:
            queue_record.pop("recovery_receipt_id", None)
            if isinstance(queue_record.get("intent"), dict):
                queue_record["intent"].pop("recovery_receipt_id", None)
        if adopted_ws_task_id and isinstance(adopted_ws_lease, Mapping):
            current.setdefault("worker_worktrees", {}).setdefault("leases", {})[
                adopted_ws_task_id
            ] = deepcopy(adopted_ws_lease)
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
        save_runtime_state(config, current)
        adopted = True

    if adopted:
        write_activity_log(
            config,
            {
                "type": "worker_launch_recovered",
                "task_id": worker.get("task_id"),
                "target_agent": display_name_for(config, str(worker.get("agent_id") or "")),
                "provider": worker.get("provider"),
                "message": (
                    "Adopted the exact worker process/queue lease from a durable "
                    "reserved-phase launch intent after supervisor interruption."
                ),
                "queue_event_id": event_id,
                "worker_run_id": run_id,
                "pid": worker.get("pid"),
                "pid_start_ticks": worker.get("pid_start_ticks"),
                "process_generation": worker.get("process_generation"),
            },
        )
        materialized = False
        if recovery_receipt_id and config.get("paths", {}).get("status_file"):
            materialized = mark_worker_recovery_materialized(
                config,
                receipt_id=recovery_receipt_id,
                task_id=worker_task_id,
                task_generation=worker_task_generation,
                queue_event_id=event_id,
                worker_run_id=run_id,
                worker_agent=worker_actor,
                worker_role=worker_role,
                sync_projection=False,
            )
        dispatch_synced = False
        event = (
            intent.get("event")
            if isinstance(intent.get("event"), dict)
            else adopted_queue_intent
        )
        if isinstance(event, dict):
            dispatch_synced = sync_dispatched_task_status(
                config,
                event,
                run_id=run_id,
                workspace_path=worker.get("workspace_path")
                or config_path(config, "status_file").parent,
            )
        if materialized and not dispatch_synced:
            deferred_recovery_sync = _DEFERRED_RECOVERY_PROJECTION_SYNC.get()
            if deferred_recovery_sync is not None:
                deferred_recovery_sync["pending"] = True
            elif not runtime_admission_locked:
                sync_status_pipeline(config)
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

    if _DEFERRED_RECOVERY_PROJECTION_SYNC.get() is None:
        local_recovery_sync = {"pending": False}
        recovery_sync_token = _DEFERRED_RECOVERY_PROJECTION_SYNC.set(
            local_recovery_sync
        )
        try:
            return _run_reserved_runtime_phase(config, phase_name, operation)
        finally:
            _DEFERRED_RECOVERY_PROJECTION_SYNC.reset(recovery_sync_token)
            if local_recovery_sync.get("pending"):
                sync_status_pipeline(config)
                local_recovery_sync["pending"] = False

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
    deferred_recovery_materializations: list[dict[str, Any]] = []
    dispatch_token = _DEFERRED_DISPATCH_STATUS_SYNCS.set(deferred_dispatches)
    termination_token = _DEFERRED_WORKER_TERMINATIONS.set(deferred_terminations)
    archive_token = _DEFERRED_AUTO_COMMIT_ARCHIVES.set(deferred_archives)
    activity_token = _DEFERRED_ACTIVITY_EVENTS.set(deferred_activity_events)
    materialization_token = _DEFERRED_RECOVERY_MATERIALIZATIONS.set(
        deferred_recovery_materializations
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
        _DEFERRED_RECOVERY_MATERIALIZATIONS.reset(materialization_token)
        _DEFERRED_ACTIVITY_EVENTS.reset(activity_token)
        _DEFERRED_AUTO_COMMIT_ARCHIVES.reset(archive_token)
        _DEFERRED_WORKER_TERMINATIONS.reset(termination_token)
        _DEFERRED_DISPATCH_STATUS_SYNCS.reset(dispatch_token)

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
                                cas_matches = False
                                break

                if cas_matches and deferred_recovery_materializations:
                    fresh_status = _safe_load_canonical_status(config)
                    fresh_tasks = (
                        task_index_from_status(config, fresh_status)
                        if isinstance(fresh_status, Mapping)
                        else {}
                    )
                    scratch_receipts = scratch.get(WORKER_RECOVERY_RECEIPTS_KEY)
                    for item in deferred_recovery_materializations:
                        item_receipt_id = str(item.get("receipt_id") or "")
                        item_task_id = str(item.get("task_id") or "")
                        try:
                            item_gen = int(item.get("task_generation") or 0)
                        except (TypeError, ValueError):
                            cas_matches = False
                            break
                        item_queue = str(item.get("queue_event_id") or "")
                        item_worker = str(item.get("worker_run_id") or "")
                        item_agent = item.get("worker_agent")
                        item_role = item.get("worker_role")
                        fresh_task = fresh_tasks.get(item_task_id)
                        if (
                            fresh_task is None
                            or fresh_task.get("review_decision_intent")
                            not in (None, {}, [])
                            or task_generation(fresh_task) != item_gen
                        ):
                            cas_matches = False
                            break
                        fresh_receipt = _canonical_worker_recovery_receipt(
                            fresh_status, fresh_task
                        )
                        exp_owner = str(fresh_task.get("owner") or "")
                        exp_reviewer = str(fresh_task.get("reviewer") or "")
                        if (
                            fresh_receipt is None
                            or str(fresh_receipt.get("receipt_id") or "")
                            != item_receipt_id
                            or not _recovery_replacement_identity_matches(
                                fresh_receipt,
                                config=config,
                                task_id=item_task_id,
                                task_generation=item_gen,
                                queue_event_id=item_queue,
                                worker_run_id=item_worker,
                                worker_agent=item_agent,
                                worker_role=item_role,
                                expected_owner=exp_owner,
                                expected_reviewer=exp_reviewer,
                                expected_receipt_id=item_receipt_id,
                                is_runtime=False,
                            )
                            or not _recovery_queue_identity_matches(
                                config,
                                scratch,
                                receipt_id=item_receipt_id,
                                task_id=item_task_id,
                                task_generation=item_gen,
                                queue_event_id=item_queue,
                                worker_run_id=item_worker,
                                worker_agent=item_agent,
                                worker_role=item_role,
                            )
                        ):
                            cas_matches = False
                            break
                        if (
                            isinstance(scratch_receipts, Mapping)
                            and item_receipt_id in scratch_receipts
                            and not _recovery_replacement_identity_matches(
                                scratch_receipts.get(item_receipt_id),
                                config=config,
                                task_id=item_task_id,
                                task_generation=item_gen,
                                queue_event_id=item_queue,
                                worker_run_id=item_worker,
                                worker_agent=item_agent,
                                worker_role=item_role,
                                expected_owner=exp_owner,
                                expected_reviewer=exp_reviewer,
                                expected_receipt_id=item_receipt_id,
                                is_runtime=True,
                            )
                        ):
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
                and (
                    current_reservation.get("launch_intent") is not None
                    or current_reservation.get("launch_receipt") is not None
                )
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
        elif deferred_recovery_materializations:
            # Leave canonical recovery receipt unassigned until adoption runs;
            # keep projection flush pending on reserved-phase exception so
            # pre-existing callers observe the deferred sync contract.
            recovery_sync = _DEFERRED_RECOVERY_PROJECTION_SYNC.get()
            if recovery_sync is not None:
                recovery_sync["pending"] = True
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
    side_effect_changed = _flush_deferred_runtime_side_effects(
        config,
        dispatch_status_syncs=deferred_dispatches,
        worker_terminations=deferred_terminations,
        auto_commit_archives=deferred_archives,
        activity_events=deferred_activity_events,
        recovery_projection_sync=_DEFERRED_RECOVERY_PROJECTION_SYNC.get(),
        recovery_materializations=deferred_recovery_materializations,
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
    token = _DEFERRED_DISPATCH_STATUS_SYNCS.set(deferred)
    termination_token = _DEFERRED_WORKER_TERMINATIONS.set(deferred_terminations)
    archive_token = _DEFERRED_AUTO_COMMIT_ARCHIVES.set(deferred_archives)
    activity_token = _DEFERRED_ACTIVITY_EVENTS.set(deferred_activity_events)
    changed = False
    operation_error: BaseException | None = None
    try:
        with _measured_runtime_state_lock(config):
            changed = bool(operation())
    except BaseException as exc:
        operation_error = exc
    finally:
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
        if int(requeue_intent.get("task_generation") or 0) != task_generation(task):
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
        settings.get("reviewer_fallbacks"),
        roots=[reviewer, owner, previous_reviewer, previous_owner],
        exclude={reviewer, owner, lost_agent},
    )
    authors = _assignment_source_authors(config, task)
    for candidate in candidates:
        if agent_family(candidate) == owner_family or not _source_reviewer_allowed(candidate, authors):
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
    landed_owner_replacement: bool = False,
) -> bool:
    status = load_status(config)
    if status.get("status_activity_outbox") not in (None, {}, []):
        return False
    tasks = status.get("tasks", []) or []
    timestamp = utc_now()
    task = next((item for item in tasks if item.get("id") == task_id), None)
    if task is None or task.get("review_decision_intent") not in (None, {}, []):
        return False

    # Recheck the live delivery under the task lock. Role and generation
    # comparisons alone do not establish that integration is still idle.
    # Approved lease retries have their own binding-preserving transaction.
    if is_non_default_repository_finalization_pending(config, task):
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
    if not _source_reviewer_allowed(new_reviewer, _assignment_source_authors(config, task)):
        return False
    guarded: Mapping[str, Any] = task
    if landed_owner_replacement:
        # The delivery has landed: only its owner moves. Reviewer, binding and
        # approval audit stay, and identity-pinned acceptance still applies.
        if (
            new_reviewer != old_reviewer
            or old_status != "review_approved"
            or lifecycle_action is not None
            or not isinstance(task.get("integration_receipt"), dict)
        ):
            return False
        guarded = {**task, "status": "in_progress"}
    try:
        validate_reassignment_against_acceptance(
            guarded,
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


def _parse_positive_int_generation(raw_val: Any) -> int | None:
    if isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, str) and not raw_val.strip():
        return None
    try:
        parsed = int(raw_val)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _worker_has_valid_optional_process_identity(worker: Mapping[str, Any]) -> bool:
    raw_pid = worker.get("pid")
    if raw_pid is not None and (
        isinstance(raw_pid, bool)
        or not isinstance(raw_pid, int)
        or raw_pid <= 0
    ):
        return False
    has_proc_gen = (
        worker.get("process_generation") not in (None, "")
        or worker.get("pid_start_ticks") is not None
    )
    if has_proc_gen:
        return worker_process_identity(worker) is not None
    return True


def _collect_consistent_actor(
    config: Mapping[str, Any] | None,
    primary_values: Iterable[Any],
    *,
    fallback_values: Iterable[Any] = (),
) -> tuple[str, bool]:
    observed = [
        canonical
        for raw in primary_values
        if (canonical := _recovery_canonical_agent(config, raw))
    ]
    if not observed:
        observed = [
            canonical
            for raw in fallback_values
            if (canonical := _recovery_canonical_agent(config, raw))
        ]
    if len({val.casefold() for val in observed}) > 1:
        return "", False
    return (observed[0] if observed else ""), True


def _strict_worker_actor(
    config: Mapping[str, Any] | None,
    worker: Mapping[str, Any],
) -> tuple[str, bool]:
    if not isinstance(worker, Mapping):
        return "", False
    if "agent_id" in worker and not str(worker.get("agent_id") or "").strip():
        return "", False
    snapshot = (
        worker.get("request_snapshot")
        if isinstance(worker.get("request_snapshot"), Mapping)
        else {}
    )
    snap_meta = (
        snapshot.get("metadata")
        if isinstance(snapshot.get("metadata"), Mapping)
        else {}
    )
    return _collect_consistent_actor(
        config,
        (
            worker.get("agent_id"),
            worker.get("logical_agent_id"),
            worker.get("dispatch_slot_id"),
            snapshot.get("agent_id"),
            snap_meta.get("logical_agent_id"),
            snap_meta.get("dispatch_slot_id"),
        ),
        fallback_values=(worker.get("provider"), snapshot.get("provider")),
    )


def _resolve_launch_recovery_receipt_id(
    state: Mapping[str, Any],
    *,
    queue_event_id: str,
    dispatch_event: Mapping[str, Any],
    request: DeliveryRequest | None = None,
    committed_state: Mapping[str, Any] | None = None,
) -> tuple[str, bool, bool]:
    req_meta = (
        request.metadata
        if request is not None and isinstance(request.metadata, Mapping)
        else None
    )
    ev_meta = (
        dispatch_event.get("metadata")
        if isinstance(dispatch_event, Mapping)
        and isinstance(dispatch_event.get("metadata"), Mapping)
        else None
    )

    def _queue_sources(source_state: Mapping[str, Any] | None) -> tuple[
        Mapping[str, Any] | None,
        Mapping[str, Any] | None,
        Mapping[str, Any] | None,
    ]:
        if not queue_event_id or not isinstance(source_state, Mapping):
            return None, None, None
        q_events = (
            source_state.get("queue", {}).get("events")
            if isinstance(source_state.get("queue"), Mapping)
            else None
        )
        q_rec = (
            q_events.get(queue_event_id)
            if isinstance(q_events, Mapping)
            else None
        )
        if not isinstance(q_rec, Mapping):
            return None, None, None
        qi = q_rec.get("intent") if isinstance(q_rec.get("intent"), Mapping) else None
        qi_meta = (
            qi.get("metadata")
            if isinstance(qi, Mapping) and isinstance(qi.get("metadata"), Mapping)
            else None
        )
        return q_rec, qi, qi_meta

    q_rec, qi, qi_meta = _queue_sources(state)
    cq_rec, cqi, cqi_meta = _queue_sources(committed_state)
    sources = (req_meta, dispatch_event, ev_meta, q_rec, qi, qi_meta, cq_rec, cqi, cqi_meta)
    observed = {
        str(src.get("recovery_receipt_id") or "").strip()
        for src in sources
        if isinstance(src, Mapping) and str(src.get("recovery_receipt_id") or "").strip()
    }
    if len(observed) > 1:
        return "", True, False
    resolved = next(iter(observed)) if observed else ""
    if not resolved:
        return "", False, False

    has_missing_or_empty = any(
        isinstance(src, Mapping)
        and "recovery_receipt_id" in src
        and not str(src.get("recovery_receipt_id") or "").strip()
        for src in sources
    )
    q_has_id = any(
        isinstance(src, Mapping) and str(src.get("recovery_receipt_id") or "").strip() == resolved
        for src in (q_rec, qi, qi_meta, cq_rec, cqi, cqi_meta)
    )
    ev_has_id = any(
        isinstance(src, Mapping) and str(src.get("recovery_receipt_id") or "").strip() == resolved
        for src in (dispatch_event, ev_meta)
    )
    req_has_id = (
        isinstance(req_meta, Mapping)
        and str(req_meta.get("recovery_receipt_id") or "").strip() == resolved
    )
    if (q_has_id and not ev_has_id) or (request is not None and not req_has_id):
        has_missing_or_empty = True
    return resolved, False, has_missing_or_empty


def _unscoped_recovery_receipt_conflict(
    state: Mapping[str, Any],
    *,
    canonical_receipt: Any,
    task_id: str,
    task_generation: int,
    queue_event_id: str,
    worker_run_id: str | None = None,
) -> bool:
    if isinstance(canonical_receipt, Mapping):
        c_status = str(canonical_receipt.get("status") or "").strip().lower()
        c_rep = (
            canonical_receipt.get("replacement")
            if isinstance(canonical_receipt.get("replacement"), Mapping)
            else {}
        )
        c_rep_gen = _parse_positive_int_generation(c_rep.get("task_generation")) or 0
        c_rep_ev = str(c_rep.get("queue_event_id") or "").strip()
        c_rep_worker = str(c_rep.get("worker_run_id") or "").strip()
        if (
            task_generation > 0
            and c_rep_gen == task_generation
            and c_status in {"pending", "reassigned", "held"}
        ):
            return True
        if queue_event_id and c_rep_ev == queue_event_id and (
            worker_run_id is None
            or (c_status == "materialized" and c_rep_worker != worker_run_id)
        ):
            return True
    rt_receipts = (
        state.get(WORKER_RECOVERY_RECEIPTS_KEY)
        if isinstance(state, Mapping)
        else None
    )
    if isinstance(rt_receipts, Mapping):
        for rt_rcpt in rt_receipts.values():
            if not isinstance(rt_rcpt, Mapping):
                continue
            if str(rt_rcpt.get("task_id") or "").strip() != task_id:
                continue
            rt_rep = rt_rcpt.get("replacement")
            if not isinstance(rt_rep, Mapping):
                continue
            rt_rep_gen = _parse_positive_int_generation(rt_rep.get("task_generation")) or 0
            rt_rep_ev = str(rt_rep.get("queue_event_id") or "").strip()
            rt_rep_worker = str(rt_rep.get("worker_run_id") or "").strip()
            rt_status = str(rt_rcpt.get("status") or "").strip().lower()
            rt_rstatus = str(rt_rcpt.get("runtime_status") or "").strip().lower()
            rt_is_materialized = (
                rt_rstatus == "materialized" or rt_status == "materialized"
            )
            if (
                (task_generation <= 0 or rt_rep_gen == task_generation)
                and not rt_is_materialized
                and (
                    rt_status in {"pending", "reassigned", "held"}
                    or rt_rstatus in {"pending", "reassigned", "held"}
                )
            ):
                return True
            if queue_event_id and rt_rep_ev == queue_event_id and (
                worker_run_id is None
                or (rt_rep_worker and rt_rep_worker != worker_run_id)
            ):
                return True
    return False


def _recovery_canonical_agent(
    config: Mapping[str, Any] | None,
    value: Any,
) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if isinstance(config, Mapping):
        return canonical_agent_name(dict(config), raw)
    return raw


def _recovery_role_from_reason(reason: Any) -> str:
    return (
        "reviewer"
        if str(reason or "").strip() == REASON_REVIEW_READY
        else "owner"
    )


def _recovery_receipt_role(
    receipt: Mapping[str, Any],
    replacement: Mapping[str, Any],
) -> str:
    raw = str(
        replacement.get("role") or receipt.get("recovery_role") or "owner"
    ).strip().lower()
    return "reviewer" if raw == "reviewer" else "owner"


def _recovery_worker_actor(
    config: Mapping[str, Any] | None,
    worker: Mapping[str, Any],
) -> str:
    return _recovery_canonical_agent(
        config,
        worker.get("logical_agent_id")
        or worker.get("agent_id")
        or worker.get("provider"),
    )


def _recovery_worker_role(
    worker: Mapping[str, Any],
    fallback_reason: Any = None,
) -> str:
    snapshot = worker.get("request_snapshot")
    reason = (
        snapshot.get("reason")
        if isinstance(snapshot, Mapping)
        else None
    ) or fallback_reason
    return _recovery_role_from_reason(reason)


def _recovery_replacement_identity_matches(
    receipt: Any,
    *,
    config: Mapping[str, Any] | None,
    task_id: str,
    task_generation: int,
    queue_event_id: str,
    worker_run_id: str | None = None,
    worker_agent: str | None = None,
    worker_role: str | None = None,
    expected_owner: str | None = None,
    expected_reviewer: str | None = None,
    expected_receipt_id: str | None = None,
    is_runtime: bool = False,
) -> bool:
    if not isinstance(receipt, Mapping):
        return False
    if expected_receipt_id is not None:
        exp_rid = str(expected_receipt_id).strip()
        raw_rid = str(receipt.get("receipt_id") or "").strip()
        if not exp_rid or not raw_rid or raw_rid != exp_rid:
            return False
    if str(receipt.get("task_id") or "") != task_id:
        return False
    raw_status = str(receipt.get("status") or "").strip()
    if raw_status and raw_status not in {"reassigned", "materialized"}:
        return False
    replacement = receipt.get("replacement")
    if not isinstance(replacement, Mapping):
        return False
    try:
        replacement_generation = int(replacement.get("task_generation") or 0)
        expected_gen = int(task_generation or 0)
    except (TypeError, ValueError):
        return False
    if expected_gen <= 0 or replacement_generation != expected_gen:
        return False
    role = _recovery_receipt_role(receipt, replacement)
    if worker_role is not None and role != str(worker_role).strip().lower():
        return False
    rep_owner = _recovery_canonical_agent(config, replacement.get("owner"))
    rep_reviewer = _recovery_canonical_agent(config, replacement.get("reviewer"))
    rep_agent = _recovery_canonical_agent(config, replacement.get("agent"))
    if rep_agent:
        expected_rep_role_actor = rep_reviewer if role == "reviewer" else rep_owner
        if (
            expected_rep_role_actor
            and rep_agent.casefold() != expected_rep_role_actor.casefold()
        ):
            return False
    exp_owner = _recovery_canonical_agent(config, expected_owner)
    exp_reviewer = _recovery_canonical_agent(config, expected_reviewer)
    if exp_owner and rep_owner and rep_owner.casefold() != exp_owner.casefold():
        return False
    if (
        exp_reviewer
        and rep_reviewer
        and rep_reviewer.casefold() != exp_reviewer.casefold()
    ):
        return False
    exp_role_actor = exp_reviewer if role == "reviewer" else exp_owner
    if (
        rep_agent
        and exp_role_actor
        and rep_agent.casefold() != exp_role_actor.casefold()
    ):
        return False
    if worker_agent is not None:
        act_agent = _recovery_canonical_agent(config, worker_agent)
        target = rep_agent or (rep_reviewer if role == "reviewer" else rep_owner)
        if target and act_agent and target.casefold() != act_agent.casefold():
            return False
        if (
            exp_role_actor
            and act_agent
            and exp_role_actor.casefold() != act_agent.casefold()
        ):
            return False
    prior_queue = str(replacement.get("queue_event_id") or "").strip()
    prior_worker = str(replacement.get("worker_run_id") or "").strip()
    req_queue = str(queue_event_id or "").strip()
    req_worker = str(worker_run_id).strip() if worker_run_id is not None else ""
    if req_queue and prior_queue and prior_queue != req_queue:
        return False
    if req_worker and prior_worker and prior_worker != req_worker:
        return False
    if is_runtime:
        rt_status = str(receipt.get("runtime_status") or "").strip()
        is_materialized = rt_status == "materialized" or raw_status == "materialized"
        if worker_run_id is None:
            if is_materialized or prior_worker:
                return False
        elif is_materialized and (
            prior_worker != req_worker or prior_queue != req_queue
        ):
            return False
    else:
        if worker_run_id is None:
            if raw_status == "materialized" or prior_worker:
                return False
        elif raw_status == "materialized" and (
            prior_worker != req_worker or prior_queue != req_queue
        ):
            return False
    return True


def _is_historical_materialized_recovery_handoff(
    config: Mapping[str, Any] | None,
    task: Any,
    canonical_receipt: Any,
    *,
    receipt_id: str,
    queue_event_id: str,
    worker_role: str,
    request_reason: Any,
    dispatch_event: Mapping[str, Any],
) -> bool:
    if not isinstance(canonical_receipt, Mapping) or not isinstance(task, Mapping):
        return False
    if str(canonical_receipt.get("receipt_id") or "").strip() != receipt_id:
        return False
    if str(canonical_receipt.get("status") or "").strip() != "materialized":
        return False
    replacement = canonical_receipt.get("replacement")
    if not isinstance(replacement, Mapping):
        return False
    prior_queue = str(replacement.get("queue_event_id") or "").strip()
    prior_worker = str(replacement.get("worker_run_id") or "").strip()
    req_queue = str(queue_event_id or "").strip()
    if not prior_queue or not prior_worker or not req_queue or req_queue == prior_queue:
        return False
    if task_current_dispatch_responsibility(dict(config or {}), task) != worker_role:
        return False
    if worker_role != _recovery_receipt_role(canonical_receipt, replacement):
        return True
    previous = canonical_receipt.get("previous")
    previous_status = (
        str(previous.get("status") or "").strip()
        if isinstance(previous, Mapping)
        else ""
    )
    if (
        str(request_reason or "").strip() == REASON_OWNED_FINALIZE
        and previous_status != "review_approved"
    ):
        return True
    if str(dispatch_event.get("review_requeue_intent_id") or "").strip():
        return True
    return False


def _persisted_worker_matches_reservation_identity(
    config: Mapping[str, Any] | None,
    existing_worker: Any,
    *,
    expected_worker: Mapping[str, Any],
    run_id: str,
    task_id: str,
    task_generation: int,
    queue_event_id: str,
    worker_actor: str,
    worker_role: str,
    recovery_receipt_id: str,
) -> bool:
    if not isinstance(existing_worker, Mapping):
        return False
    e_run_id = str(existing_worker.get("run_id") or "").strip()
    if e_run_id and e_run_id != run_id:
        return False
    e_task_id = str(existing_worker.get("task_id") or "").strip()
    if task_id:
        if e_task_id != task_id:
            return False
    elif e_task_id:
        return False
    raw_e_gen = existing_worker.get("task_generation")
    if task_generation > 0:
        try:
            if int(raw_e_gen) != task_generation:
                return False
        except (TypeError, ValueError):
            return False
    elif raw_e_gen not in (None, ""):
        try:
            if int(raw_e_gen) != 0:
                return False
        except (TypeError, ValueError):
            return False
    e_queue = str(existing_worker.get("queue_event_id") or "").strip()
    if e_queue and queue_event_id and e_queue != queue_event_id:
        return False
    if recovery_receipt_id and queue_event_id and not e_queue:
        return False
    e_actor = _recovery_worker_actor(config, existing_worker)
    if worker_actor:
        if not e_actor or e_actor.casefold() != worker_actor.casefold():
            return False
    elif e_actor:
        return False
    for id_field in ("agent_id", "provider"):
        exp_val = str(expected_worker.get(id_field) or "").strip()
        e_val = str(existing_worker.get(id_field) or "").strip()
        if exp_val and e_val and exp_val.casefold() != e_val.casefold():
            return False
    e_snapshot = existing_worker.get("request_snapshot")
    e_reason = (
        str(e_snapshot.get("reason") or "").strip()
        if isinstance(e_snapshot, Mapping)
        else ""
    )
    if e_reason and _recovery_role_from_reason(e_reason) != worker_role:
        return False
    e_meta = existing_worker.get("metadata") if isinstance(existing_worker.get("metadata"), Mapping) else {}
    e_snap_meta = (
        e_snapshot.get("metadata")
        if isinstance(e_snapshot, Mapping) and isinstance(e_snapshot.get("metadata"), Mapping)
        else {}
    )
    e_receipt_id = str(
        existing_worker.get("recovery_receipt_id")
        or e_meta.get("recovery_receipt_id")
        or e_snap_meta.get("recovery_receipt_id")
        or ""
    ).strip()
    if recovery_receipt_id:
        if e_receipt_id and e_receipt_id != recovery_receipt_id:
            return False
    elif e_receipt_id:
        return False
    for int_field in ("pid", "pid_start_ticks"):
        exp_int = expected_worker.get(int_field)
        e_int = existing_worker.get(int_field)
        if exp_int not in (None, "") and e_int not in (None, ""):
            try:
                if int(exp_int) != int(e_int):
                    return False
            except (TypeError, ValueError):
                return False
    exp_proc_gen = str(expected_worker.get("process_generation") or "").strip()
    e_proc_gen = str(existing_worker.get("process_generation") or "").strip()
    if exp_proc_gen and e_proc_gen and exp_proc_gen != e_proc_gen:
        return False
    return True


def _recovery_queue_identity_matches(
    config: Mapping[str, Any] | None,
    state: Mapping[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    task_generation: int,
    queue_event_id: str,
    worker_run_id: str | None = None,
    worker_agent: str | None = None,
    worker_role: str | None = None,
) -> bool:
    queue_record = (
        ((state.get("queue") or {}).get("events") or {}).get(queue_event_id)
        if isinstance(state, Mapping)
        else None
    )
    if not isinstance(queue_record, Mapping):
        return True
    q_receipt_id = str(queue_record.get("recovery_receipt_id") or "").strip()
    if q_receipt_id and q_receipt_id != receipt_id:
        return False
    q_run_id = str(queue_record.get("run_id") or "").strip()
    q_lease_owner = str(queue_record.get("lease_owner") or "").strip()
    if worker_run_id is None:
        if q_run_id or q_lease_owner:
            return False
    else:
        req_worker = str(worker_run_id).strip()
        if q_run_id and q_run_id != req_worker:
            return False
        if q_lease_owner and q_lease_owner != req_worker:
            return False
    intent = queue_record.get("intent")
    if isinstance(intent, Mapping):
        i_task_id = str(intent.get("task_id") or "").strip()
        if i_task_id and i_task_id != task_id:
            return False
        i_receipt_id = str(intent.get("recovery_receipt_id") or "").strip()
        if i_receipt_id and i_receipt_id != receipt_id:
            return False
        if intent.get("task_generation") is not None:
            try:
                if int(intent.get("task_generation")) != int(task_generation or 0):
                    return False
            except (TypeError, ValueError):
                return False
        i_target = _recovery_canonical_agent(config, intent.get("target_agent"))
        act_agent = _recovery_canonical_agent(config, worker_agent)
        if i_target and act_agent and i_target.casefold() != act_agent.casefold():
            return False
        i_reason = intent.get("reason")
        if i_reason and worker_role is not None:
            if _recovery_role_from_reason(i_reason) != str(worker_role).strip().lower():
                return False
    return True


def _runtime_recovery_receipt_conflicts_with_canonical(
    existing: Mapping[str, Any],
    canonical: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    expected_receipt_id: str | None = None,
) -> bool:
    e_rid = str(existing.get("receipt_id") or "").strip()
    c_rid = str(canonical.get("receipt_id") or "").strip()
    exp_rid = str(expected_receipt_id or c_rid).strip()
    if exp_rid and (not e_rid or e_rid != exp_rid):
        return True
    if e_rid and c_rid and e_rid != c_rid:
        return True
    e_task = str(existing.get("task_id") or "").strip()
    c_task = str(canonical.get("task_id") or "").strip()
    if e_task and c_task and e_task != c_task:
        return True
    e_rep = existing.get("replacement")
    c_rep = canonical.get("replacement")
    e_status = str(existing.get("status") or "").strip()
    e_rt_status = str(existing.get("runtime_status") or "").strip()
    c_status = str(canonical.get("status") or "").strip()
    if e_status and e_status not in {
        "pending",
        "reassigned",
        "materialized",
        "held",
        "resolved",
    }:
        return True
    if e_status == "materialized" and c_status != "materialized":
        return True
    e_worker = (
        str(e_rep.get("worker_run_id") or "").strip()
        if isinstance(e_rep, Mapping)
        else ""
    )
    e_queue = (
        str(e_rep.get("queue_event_id") or "").strip()
        if isinstance(e_rep, Mapping)
        else ""
    )
    c_worker = (
        str(c_rep.get("worker_run_id") or "").strip()
        if isinstance(c_rep, Mapping)
        else ""
    )
    c_queue = (
        str(c_rep.get("queue_event_id") or "").strip()
        if isinstance(c_rep, Mapping)
        else ""
    )
    if e_status == "materialized" or e_rt_status == "materialized" or e_worker:
        if not isinstance(e_rep, Mapping):
            return True
        if c_status == "pending":
            return True
        if isinstance(c_rep, Mapping):
            if c_worker and e_worker and c_worker != e_worker:
                return True
            if c_queue and e_queue and c_queue != e_queue:
                return True
            if c_status == "materialized" and (
                e_worker != c_worker or (c_queue and e_queue and e_queue != c_queue)
            ):
                return True
    if isinstance(e_rep, Mapping) and isinstance(c_rep, Mapping):
        try:
            e_gen = int(e_rep.get("task_generation") or 0)
            c_gen = int(c_rep.get("task_generation") or 0)
        except (TypeError, ValueError):
            return True
        if e_gen > 0 and c_gen > 0:
            if e_gen > c_gen:
                return True
            if e_gen == c_gen:
                if _recovery_receipt_role(existing, e_rep) != _recovery_receipt_role(
                    canonical, c_rep
                ):
                    return True
                for key in ("agent", "owner", "reviewer"):
                    e_val = _recovery_canonical_agent(config, e_rep.get(key))
                    c_val = _recovery_canonical_agent(config, c_rep.get(key))
                    if e_val and c_val and e_val.casefold() != c_val.casefold():
                        return True
                if e_queue and c_queue and e_queue != c_queue:
                    return True
                if e_worker and c_worker and e_worker != c_worker:
                    return True
            else:
                if (
                    e_status == "materialized"
                    or e_rt_status == "materialized"
                    or e_worker
                ):
                    return True
    return False


def _apply_runtime_worker_recovery_materialized(
    state: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    task_generation: int,
    queue_event_id: str,
    worker_run_id: str,
    config: Mapping[str, Any] | None = None,
    worker_agent: str | None = None,
    worker_role: str | None = None,
    expected_owner: str | None = None,
    expected_reviewer: str | None = None,
    dry_run: bool = False,
) -> bool:
    if not all((receipt_id, task_id, queue_event_id, worker_run_id)):
        return False
    runtime_receipt = state.setdefault(
        WORKER_RECOVERY_RECEIPTS_KEY, {}
    ).get(receipt_id)
    if not _recovery_replacement_identity_matches(
        runtime_receipt,
        config=config,
        task_id=task_id,
        task_generation=task_generation,
        queue_event_id=queue_event_id,
        worker_run_id=worker_run_id,
        worker_agent=worker_agent,
        worker_role=worker_role,
        expected_owner=expected_owner,
        expected_reviewer=expected_reviewer,
        expected_receipt_id=receipt_id,
        is_runtime=True,
    ):
        return False
    if not dry_run:
        runtime_receipt["runtime_status"] = "materialized"
        replacement = runtime_receipt["replacement"]
        replacement["queue_event_id"] = queue_event_id
        replacement["worker_run_id"] = worker_run_id
    return True


def _mark_worker_recovery_materialized_locked(
    config: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    expected_generation: int,
    queue_event_id: str,
    worker_run_id: str,
    worker_agent: str | None = None,
    worker_role: str | None = None,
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
    if not _recovery_replacement_identity_matches(
        receipt,
        config=config,
        task_id=task_id,
        task_generation=expected_generation,
        queue_event_id=queue_event_id,
        worker_run_id=worker_run_id,
        worker_agent=worker_agent,
        worker_role=worker_role,
        expected_owner=str(task.get("owner") or ""),
        expected_reviewer=str(task.get("reviewer") or ""),
        expected_receipt_id=receipt_id,
        is_runtime=False,
    ):
        return False
    replacement = receipt["replacement"]
    prior_queue = str(replacement.get("queue_event_id") or "")
    prior_worker = str(replacement.get("worker_run_id") or "")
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


def mark_worker_recovery_materialized(
    config: dict[str, Any],
    *,
    receipt_id: str,
    task_id: str,
    task_generation: int,
    queue_event_id: str,
    worker_run_id: str,
    worker_agent: str | None = None,
    worker_role: str | None = None,
    sync_projection: bool = True,
) -> bool:
    if not all((receipt_id, task_id, queue_event_id, worker_run_id)):
        return False
    status_path = config_path(config, "status_file")
    with canonical_task_state_lock_file(
        status_path,
        shared=False,
        nonblocking=False,
    ):
        applied = _mark_worker_recovery_materialized_locked(
            config,
            receipt_id=receipt_id,
            task_id=task_id,
            expected_generation=task_generation,
            queue_event_id=queue_event_id,
            worker_run_id=worker_run_id,
            worker_agent=worker_agent,
            worker_role=worker_role,
        )
    if not applied:
        return False
    if sync_projection:
        sync_status_pipeline(config)
    return True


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
        if is_non_default_repository_finalization_pending(config, task):
            continue
        task_status = str(task.get("status") or "").strip().lower()
        owner = canonical_agent_name(config, str(task.get("owner") or ""))
        reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))
        if has_bound_pr_approval(task):
            successors = _landed_closeout_successor_candidates(config, task)
            if successors and assignment_terminal_unavailability(config, state, owner):
                for candidate in successors:
                    demand_refresh(candidate)
            continue
        role = ""
        unavailable_actor = ""
        mapping: dict[str, Any] | None = {}
        excluded: set[str] = set()
        if task_status in review_statuses and not reviewer_is_explicit_human_gate(reviewer):
            if assignment_terminal_unavailability(config, state, reviewer):
                role = "reviewer"
                unavailable_actor = reviewer
                mapping = settings.get("reviewer_fallbacks")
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
        if is_non_default_repository_finalization_pending(config, task):
            continue
        task_status = str(task.get("status") or "").strip().lower()
        owner = canonical_agent_name(config, str(task.get("owner") or ""))
        if has_bound_pr_approval(task):
            # A landed PR can still need its incumbent for closeout.
            if task_status == "review_approved":
                demand_refresh(owner)
            continue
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
                    settings.get("reviewer_fallbacks"),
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
            allowed_reviewers=allowed, source_authors=excluded_reviewers,
            require_reviewer_ready=require_ready,
        )
        if pair:
            return pair
    return None


def _task_source_authors(
    config: dict[str, Any], task: dict[str, Any], binding: Mapping[str, Any] | None,
    *, allow_unattributed_wip: bool = False,
) -> set[str] | None:
    """Prove the full range for takeover, or collect exclusions on unfinished work."""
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
        authors = set()
        trailer_owners = set()
        unfinished = allow_unattributed_wip and binding is None
        for entry in _ai_status_module().task_source_history(source, heads, base):
            if entry.is_automatic_base_merge(source, base):
                continue
            authors.update(canonical_agent_name(config, name) for name in entry.agents(task_id))
            if unfinished:
                continue
            agents = entry.values("LLM-Agent")
            if entry.values("Task-ID") != [task_id] or len(agents) != 1:
                return None
            author = canonical_agent_name(config, _ai_status_module().canonical_agent_name(agents[0]))
            if not agent_is_known(config, author):
                return None
            trailer_owners.add(author)
        return authors if binding is None or task["owner"] in trailer_owners else None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def _assignment_source_authors(config: dict[str, Any], task: dict[str, Any]) -> set[str] | None:
    """Use frozen review evidence or the current unfinished branch.

    Reopened work can advance beyond the rejection. Only the special
    rejecting-reviewer takeover needs proof at the exact rejected head.
    """
    status = task.get("status")
    if status not in {"review", "in_progress", "blocked"}:
        return set()
    try:
        repo = validate_task_repository_scope(config, task)
        root = worker_worktree_source_root(config, repository_id=repo)
    except (ValueError, RuntimeError, OSError):
        return set()
    if status == "review":
        binding = task.get("delivery_binding")
        if not isinstance(binding, Mapping) or binding.get("kind") != "pull_request":
            return set()
        return {name for _, name, _ in _ai_status_module()._task_commit_agents(
            task["id"], binding, repository_root=root)}
    if not (root / ".git").exists():
        return set()
    return _task_source_authors(config, task, None, allow_unattributed_wip=True)


def _source_reviewer_allowed(reviewer: str, authors: set[str] | None) -> bool:
    if reviewer_is_explicit_human_gate(reviewer):
        return True
    if not authors:
        return authors is not None
    conflict = _ai_status_module().reviewer_conflicts_with_author
    return bool(agent_family(reviewer)) and not any(conflict(reviewer, author) for author in authors)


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


def _landed_closeout_successor_candidates(
    config: dict[str, Any], task: Mapping[str, Any],
) -> list[str] | None:
    """Owner fallbacks for a landed card whose owner alone blocks its closeout.

    None unless the recorded owner shares the reviewer's model family, which
    the closeout's independence check refuses; only another family qualifies.
    """

    settings = worker_reassignment_settings(config)
    owner = canonical_agent_name(config, str(task.get("owner") or ""))
    reviewer = canonical_agent_name(config, str(task.get("reviewer") or ""))
    family = agent_family(reviewer)
    if (
        not settings.get("enabled", True)
        or str(task.get("status") or "") != "review_approved"
        or family is None
        or agent_family(owner) != family
        or not rewrite_dev_closeout.awaits_unavailable_owner(task)
    ):
        return None
    return [
        name
        for name in reassignment_candidate_order(
            config,
            settings.get("owner_fallbacks", {}) or {},
            roots=[owner],
            exclude={owner, reviewer},
        )
        if agent_family(name) not in (None, family)
    ]


# In-process only: a restart may probe a refused card once more.
_APPROVED_CLOSEOUT_REFUSALS: dict[tuple[str, str], float] = {}
APPROVED_CLOSEOUT_PROBE_SECONDS = 600


def reconcile_unavailable_approved_closeouts(
    config: dict[str, Any],
    state: dict[str, Any],
) -> bool:
    """Move a landed approval past an owner who is out of quota or auth.

    ``reconcile_unavailable_assignments`` never reassigns a bound approval, so
    the card would otherwise wait for that owner. At most one card moves per
    pass, and a refused card is verified again only after a cool-down.

    A wait this pass wrote is also released once hosted proof is recorded,
    whether or not the owner has recovered: no other route takes such a card.

    An owner of the reviewer's model family can never close the card here, so
    it is replaced through the assignment transaction instead. Reviewer and
    approval stay, and the new owner finalizes through ordinary dispatch.
    """

    if not (config.get("paths") or {}).get("status_file"):
        return False
    status = load_status(config)
    if status.get("status_activity_outbox") not in (None, {}, []):
        return False
    active_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("active_worker_statuses"), []
    )
    _agents, active_pairs = active_worker_indexes(state, active_statuses)
    active_task_ids = {task_id for task_id, _agent in active_pairs if task_id}
    for task in status.get("tasks", []) or []:
        if not isinstance(task, dict) or not rewrite_dev_closeout.awaits_unavailable_owner(task):
            continue
        task_id = str(task.get("id") or "")
        if not task_id or task_id in active_task_ids or task_has_pending_worker_recovery(task):
            continue
        if _pending_launch_reservation_matches_task(config, state, task):
            continue
        owner = canonical_agent_name(config, str(task.get("owner") or ""))
        reason = assignment_terminal_unavailability(config, state, owner)
        if (not (reason or "").startswith(("terminal_quota:", "terminal_auth:"))
                and not rewrite_dev_closeout.holds_proven_wait(task)):
            continue
        probe_key = (str(config_path(config, "status_file")), task_id)
        refused_at = _APPROVED_CLOSEOUT_REFUSALS.get(probe_key)
        if refused_at is not None and time.monotonic() - refused_at < APPROVED_CLOSEOUT_PROBE_SECONDS:
            continue
        api = _ai_status_module()
        try:
            root = worker_worktree_source_root(
                config, repository_id=validate_task_repository_scope(config, task)
            )
            successor = None
            candidates = _landed_closeout_successor_candidates(config, task)
            if candidates is not None:
                pair = plan_task_assignment_pair(
                    config,
                    task,
                    state=state,
                    owner_candidates=candidates,
                    preferred_reviewers=[str(task["reviewer"])],
                    allowed_reviewers=[str(task["reviewer"])],
                    require_reviewer_ready=False,
                )
                if pair is None:
                    raise ValueError("no available owner outside the reviewer's model family")
                successor = pair[0]
            rewrite_dev_closeout.verify_unavailable_closeout(
                api, config, task, root, runtime=state,
                **({"successor": successor} if successor else {}),
            )
            digest = api.task_mutation_cas_digest(task)
            with canonical_task_state_lock_file(
                config_path(config, "status_file"), shared=False, nonblocking=False
            ):
                fresh = load_status(config)
                current = task_index_from_status(config, fresh).get(task_id)
                if (
                    fresh.get("status_activity_outbox") not in (None, {}, [])
                    or current is None
                    or api.task_mutation_cas_digest(current) != digest
                ):
                    continue
                if successor:
                    rewrite_dev_closeout.require_replaceable_owner(api, fresh, current)
                    message = (
                        f"Owner reassigned from {owner} to {successor} for closeout after "
                        f"durable {reason}; {owner} shares the reviewer's model family."
                    )
                    if not _persist_task_reassignment_locked(
                        config,
                        task_id=task_id,
                        new_owner=successor,
                        new_reviewer=str(current["reviewer"]),
                        message=f"{str(current.get('next') or '').strip()} {message}".strip(),
                        handoff_from=str(current["reviewer"]),
                        handoff_to=successor,
                        resolve_open_handoffs=True,
                        expected_owner=str(current["owner"]),
                        expected_reviewer=str(current["reviewer"]),
                        expected_status="review_approved",
                        expected_generation=task_generation(current),
                        landed_owner_replacement=True,
                    ):
                        raise ValueError("owner replacement refused")
                else:
                    message = rewrite_dev_closeout.enter_acceptance(
                        api, config, fresh, current, reason, runtime=state
                    )
                    timestamp = utc_now()
                    event = {
                        "event_id": "unavailable-owner-closeout-"
                        + hashlib.sha256(f"{task_id}\0{timestamp}".encode()).hexdigest(),
                        "ts": timestamp,
                        "agent": "Orchestrator",
                        "type": "approved_closeout_owner_unavailable",
                        "task_id": task_id,
                        "message": message,
                    }
                    fresh["status_activity_outbox"] = _compose_status_activity_outbox(
                        None, event
                    )
                    write_status(config, fresh, source="supervisor-unavailable-owner-closeout")
        except (ImportError, OSError, KeyError, TypeError, AttributeError, ValueError,
                RuntimeError, SystemExit, subprocess.SubprocessError) as exc:
            _APPROVED_CLOSEOUT_REFUSALS[probe_key] = time.monotonic()
            write_activity_log(
                config,
                {
                    "type": "approved_closeout_owner_unavailable_refused",
                    "task_id": task_id,
                    "message": str(exc)[:200],
                },
            )
            continue
        sync_status_pipeline(config)
        return True
    return False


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
    _pending_agents, pending_pairs, _pending_keys = outstanding_delivery_indexes(
        config, state, task_map=task_map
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
    # Only unstarted work or non-PR closeout can move for capacity.
    load_balance_eligible_statuses = {"todo", "review_approved"}
    review_statuses = normalized_status_set(
        ready_dispatch_settings(config).get("review_statuses"), ["review"]
    )
    agent_loads = agent_dispatch_loads(config, state, active_statuses, task_map=task_map)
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
        # Discard inherited saturation timers even after the receipt lands.
        if has_bound_pr_approval(task) or is_non_default_repository_finalization_pending(config, task):
            if task_id in load_balance_watch:
                load_balance_watch.pop(task_id)
                changed = True
            continue
        # A live worker still owns the task lease even if its latest health
        # observation has become terminal.  Poll/reap that worker before
        # changing the canonical assignment.
        if not task_id or task_id in active_task_ids:
            continue
        if task_has_active_worker_recovery(task):
            continue
        if _pending_launch_reservation_matches_task(config, state, task):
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
                settings.get("reviewer_fallbacks"),
                roots=[reviewer],
                exclude={owner, reviewer},
            )
            # After a change of owner, a recovered quota must not make a
            # previous author the reviewer of their own commits.
            binding = task.get("delivery_binding")
            authors = None
            if (
                task_generation(task) > 1 and isinstance(binding, Mapping)
                and binding.get("kind") == "pull_request"
                and any(agent_can_take_task(config, name, task, state=state) for name in candidates)
            ):
                authors = _task_source_authors(config, task, binding)
                if not authors:
                    continue
            pair = plan_task_assignment_pair(
                config,
                task,
                state=state,
                fixed_owner=owner,
                preferred_reviewers=candidates,
                allowed_reviewers=candidates,
                excluded_reviewers={reviewer},
                source_authors=authors,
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
            accounts = queued_account_counts(config, state, queue_events(state), task_map)
            for action in actions:
                target = action[action["role"]]
                account = action["account"] or agent_account_id(config, normalize_agent_id(target))
                accounts[account] = accounts.get(account, 0) + 1
            replacement = evaluate_task_delivery_admission(
                config, state, candidate, reviewer, task_resolver_for_config(config, task_map),
                active_task_ids=active_task_ids,
                pending_task_ids=set(pending_agents_by_task) | {a["task_id"] for a in actions},
                agent_loads=agent_loads,
                active_account_loads=active_account_counts(config, state, active_statuses),
                pending_account_loads=accounts,
                provisional_reserved_endpoint_ids=reserved_endpoints,
            )
            if not replacement.eligible:
                continue
        if pair is None:
            continue
        new_owner, new_reviewer = pair
        if is_load_balance:
            current_loads = agent_dispatch_loads(config, state, active_statuses, task_map=task_map)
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
        if _pending_launch_reservation_matches_task(config, state, task):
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
        record["retry_parent_run_id"] = worker.get("run_id")
        worker["status"] = "retry_queued"
        worker["last_event_at"] = utc_now()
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
                queue_record["approval_parent_run_id"] = worker.get("run_id")
                queue_record["approval_id"] = latest.get("approval_id")
                worker["status"] = "retry_queued"
                worker["deferred_action"] = None
                worker["deferred_tool_use"] = None
                worker["last_event_at"] = utc_now()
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
    if worker.get("status") in {"completed", "failed", "waiting_approval", "suspended_approval"}:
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
        write_failure_evidence(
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


def _is_recovery_queue_record(
    state: Mapping[str, Any],
    event_id: str,
    record: Mapping[str, Any],
    *,
    event: Mapping[str, Any] | None = None,
    status: Mapping[str, Any] | None = None,
    task: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a queue row belongs to a worker recovery replacement."""

    if str(record.get("recovery_receipt_id") or "").strip():
        return True
    intent = record.get("intent")
    if isinstance(intent, Mapping) and str(intent.get("recovery_receipt_id") or "").strip():
        return True
    if isinstance(event, Mapping) and str(event.get("recovery_receipt_id") or "").strip():
        return True
    if not event_id:
        return False
    runtime_receipts = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
    if isinstance(runtime_receipts, Mapping):
        for receipt in runtime_receipts.values():
            if not isinstance(receipt, Mapping):
                continue
            replacement = receipt.get("replacement")
            if (
                isinstance(replacement, Mapping)
                and str(replacement.get("queue_event_id") or "").strip() == event_id
            ):
                return True
    if isinstance(status, Mapping) and isinstance(task, Mapping):
        canonical_receipt = _canonical_worker_recovery_receipt(status, task)
        if isinstance(canonical_receipt, Mapping):
            replacement = canonical_receipt.get("replacement")
            if (
                isinstance(replacement, Mapping)
                and str(replacement.get("queue_event_id") or "").strip() == event_id
            ):
                return True
    return False


def _sync_started_todo_worker_status(
    config: dict[str, Any],
    state: Mapping[str, Any],
    worker: Mapping[str, Any],
    *,
    status: Mapping[str, Any],
    task_map: Mapping[str, dict[str, Any]],
    now: datetime | None = None,
) -> bool:
    """Idempotently backfill ``todo -> in_progress`` for a verified live owner worker."""

    if not config.get("paths", {}).get("status_file"):
        return False
    run_id = str(worker.get("run_id") or "").strip()
    task_id = str(worker.get("task_id") or "").strip()
    event_id = str(worker.get("queue_event_id") or "").strip()
    if not run_id or not task_id or not event_id:
        return False
    active_statuses = {
        str(value)
        for value in ready_dispatch_settings(config).get("active_worker_statuses", [])
    }
    if str(worker.get("status") or "") not in active_statuses:
        return False
    if not pid_is_alive(worker.get("pid")):
        return False
    if worker.get("pid_start_ticks") is not None or worker.get("process_generation"):
        if not worker_process_generation_is_current(worker):
            return False
    now_dt = now or datetime.now(timezone.utc)
    if worker_lease_is_expired(config, dict(worker), now_dt):
        return False

    queue_record = ((state.get("queue") or {}).get("events") or {}).get(event_id)
    if not isinstance(queue_record, Mapping):
        return False
    q_status = str(queue_record.get("status") or "").strip().lower()
    if q_status not in {"started", "waiting_approval"}:
        return False
    if str(queue_record.get("run_id") or "").strip() != run_id:
        return False
    if str(queue_record.get("lease_owner") or "").strip() != run_id:
        return False
    raw_q_expiry = str(queue_record.get("lease_expires_at") or "").strip()
    if raw_q_expiry:
        q_expires_at = _parse_iso_utc(raw_q_expiry)
        if q_expires_at is None or q_expires_at.astimezone(timezone.utc) <= now_dt:
            return False

    task = task_map.get(task_id)
    if not isinstance(task, Mapping):
        return False
    if str(task.get("status") or "").strip().lower() != "todo":
        return False
    if task.get("review_decision_intent") not in (None, {}, []):
        return False
    if not worker_matches_current_assignment(config, dict(worker), dict(task_map)):
        return False

    queue_intent = queue_record.get("intent")
    worker_snapshot = (
        worker.get("request_snapshot")
        if isinstance(worker.get("request_snapshot"), Mapping)
        else {}
    )
    worker_reason = str(worker_snapshot.get("reason") or "").strip()
    intent_reason = (
        str(queue_intent.get("reason") or "").strip()
        if isinstance(queue_intent, Mapping)
        else ""
    )
    if not worker_reason and not intent_reason:
        return False
    if worker_reason and worker_reason != REASON_OWNED_READY:
        return False
    if intent_reason and intent_reason != REASON_OWNED_READY:
        return False

    worker_role = _recovery_worker_role(worker, intent_reason or worker_reason)
    if worker_role != "owner":
        return False
    expected_owner = str(task.get("owner") or "").strip()
    expected_reviewer = str(task.get("reviewer") or "").strip()
    worker_actor = _recovery_worker_actor(config, worker)
    if (
        not expected_owner
        or not worker_actor
        or canonical_agent_name(config, worker_actor).casefold()
        != canonical_agent_name(config, expected_owner).casefold()
    ):
        return False

    try:
        worker_task_gen = int(worker.get("task_generation") or 0)
    except (TypeError, ValueError):
        return False
    if worker_task_gen < 1 or worker_task_gen != task_generation(task):
        return False

    receipt_ids = {
        str(value).strip()
        for value in (
            worker.get("recovery_receipt_id"),
            queue_record.get("recovery_receipt_id"),
            queue_intent.get("recovery_receipt_id")
            if isinstance(queue_intent, Mapping)
            else None,
        )
        if str(value or "").strip()
    }
    if len(receipt_ids) > 1:
        return False
    if receipt_ids:
        receipt_id = next(iter(receipt_ids))
        canonical_receipt = _canonical_worker_recovery_receipt(status, task)
        if (
            not isinstance(canonical_receipt, Mapping)
            or str(canonical_receipt.get("receipt_id") or "") != receipt_id
            or str(canonical_receipt.get("status") or "") != "materialized"
            or not _recovery_replacement_identity_matches(
                canonical_receipt,
                config=config,
                task_id=task_id,
                task_generation=worker_task_gen,
                queue_event_id=event_id,
                worker_run_id=run_id,
                worker_agent=worker_actor,
                worker_role=worker_role,
                expected_owner=expected_owner,
                expected_reviewer=expected_reviewer,
                expected_receipt_id=receipt_id,
                is_runtime=False,
            )
            or not _recovery_queue_identity_matches(
                config,
                state,
                receipt_id=receipt_id,
                task_id=task_id,
                task_generation=worker_task_gen,
                queue_event_id=event_id,
                worker_run_id=run_id,
                worker_agent=worker_actor,
                worker_role=worker_role,
            )
        ):
            return False
        runtime_receipts = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
        if isinstance(runtime_receipts, Mapping) and receipt_id in runtime_receipts:
            if not _recovery_replacement_identity_matches(
                runtime_receipts.get(receipt_id),
                config=config,
                task_id=task_id,
                task_generation=worker_task_gen,
                queue_event_id=event_id,
                worker_run_id=run_id,
                worker_agent=worker_actor,
                worker_role=worker_role,
                expected_owner=expected_owner,
                expected_reviewer=expected_reviewer,
                expected_receipt_id=receipt_id,
                is_runtime=True,
            ):
                return False

    worker_agent_id = str(
        worker.get("logical_agent_id")
        or worker.get("agent_id")
        or worker.get("provider")
        or ""
    ).strip()
    sync_event = dict(queue_intent) if isinstance(queue_intent, Mapping) else {}
    sync_event.update(
        {
            "event_id": event_id,
            "task_id": task_id,
            "task_generation": worker_task_gen,
            "reason": REASON_OWNED_READY,
            "target_agent": worker_agent_id,
            "target_display_name": expected_owner,
        }
    )
    workspace_path = (
        worker.get("workspace_path")
        or (
            (worker.get("request_snapshot") or {})
            .get("metadata", {})
            .get("workspace_path")
        )
        or config_path(config, "status_file").parent
    )
    return bool(
        sync_dispatched_task_status(
            config,
            sync_event,
            run_id=run_id,
            workspace_path=workspace_path,
        )
    )


def _sync_started_todo_workers_status(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    status: Mapping[str, Any],
    now: datetime | None = None,
) -> bool:
    workers = state.get("workers")
    if not isinstance(workers, Mapping) or not workers:
        return False
    task_map = task_index_from_status(config, dict(status))
    synced = False
    for worker in workers.values():
        if not isinstance(worker, Mapping):
            continue
        synced = (
            _sync_started_todo_worker_status(
                config,
                state,
                worker,
                status=status,
                task_map=task_map,
                now=now,
            )
            or synced
        )
    return synced


def _recovery_queue_record_has_protected_lease(
    config: dict[str, Any],
    state: Mapping[str, Any],
    event_id: str,
    record: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when a queued replacement row still has a protected run or lease."""

    q_status = str(record.get("status") or "").strip().lower()
    q_run_id = str(record.get("run_id") or "").strip()
    q_lease_owner = str(record.get("lease_owner") or "").strip()
    run_ids = {rid for rid in (q_run_id, q_lease_owner) if rid}
    workers = state.get("workers") if isinstance(state, Mapping) else None
    if isinstance(workers, Mapping):
        for w_run_id, worker in workers.items():
            if not isinstance(worker, Mapping):
                continue
            matches = str(w_run_id or "") in run_ids or (
                bool(event_id) and str(worker.get("queue_event_id") or "") == event_id
            )
            if not matches:
                continue
            if str(worker.get("status") or "").strip().lower() not in SETTLED_WORKER_STATUSES:
                return True
            if pid_is_alive(worker.get("pid")):
                return True
    for rid in run_ids:
        marker_path = worker_runtime_paths(config, rid)["status_path"]
        marker = _load_runtime_marker(marker_path)
        if isinstance(marker, Mapping) and not _runtime_launch_marker_is_terminal_or_dead(
            marker
        ):
            return True
    if q_status in {"started", "waiting_approval", "stalled"}:
        raw_expiry = str(record.get("lease_expires_at") or "").strip()
        now_dt = now or datetime.now(timezone.utc)
        if raw_expiry:
            expires_at = _parse_iso_utc(raw_expiry)
            if expires_at is None or expires_at.astimezone(timezone.utc) > now_dt:
                return True
        elif q_lease_owner:
            return True
    return False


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
    _active_agents, active_pairs = active_worker_indexes(state, active_statuses)
    _pending_agents, pending_pairs, _pending_keys = outstanding_delivery_indexes(
        config, state, queued, task_map
    )
    active_task_ids = {task_id for task_id, _agent in active_pairs if task_id}
    pending_task_ids = {task_id for task_id, _agent in pending_pairs if task_id}
    active_resources = active_execution_resource_counts(state, task_map, active_statuses)
    pending_resources = queued_execution_resource_counts(
        config, state, queued, task_map
    )
    configured_limits = settings.get("execution_resource_limits")
    resource_limits = (
        dict(configured_limits)
        if isinstance(configured_limits, Mapping)
        else {"pantheon-dev": 1}
    )
    decision = evaluate_task_delivery_admission(
        config,
        state,
        candidate,
        target_agent,
        task_resolver_for_config(config, task_map),
        status=candidate_status,
        active_task_ids=active_task_ids,
        pending_task_ids=pending_task_ids,
        agent_loads=agent_dispatch_loads(
            config, state, active_statuses, queued, task_map
        ),
        active_account_loads=active_account_counts(config, state, active_statuses),
        pending_account_loads=queued_account_counts(
            config, state, queued, task_map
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
            try:
                history = _ai_status_module().task_source_history(source, [ref], base_ref)
            except subprocess.SubprocessError:
                continue
            for entry in history:
                if len(entry.parents) > 1:
                    continue
                # Advisory role pinning uses the declared pair only. The
                # planner still checks the full author set before reuse.
                trailers = dict(entry.trailers)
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
    authors = _assignment_source_authors(config, task)
    if authors is None and not reviewer_is_explicit_human_gate(reviewer):
        return None
    incumbent_allowed = _source_reviewer_allowed(reviewer, authors)
    if receipt.get("reason_kind") == "promotion_drained" and incumbent_allowed:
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
            source_authors=authors,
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
            settings.get("reviewer_fallbacks"),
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
                source_authors=authors,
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
                source_authors=authors,
                fixed_owner=owner,
                preferred_reviewers=[reviewer],
                allowed_reviewers=[reviewer],
                require_owner_ready=False,
            )
            if (
                pair is None
                and incumbent_allowed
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
            source_authors=authors,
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
            source_authors=authors,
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
    if isinstance(existing, Mapping):
        if _runtime_recovery_receipt_conflicts_with_canonical(
            existing,
            normalized,
            expected_receipt_id=receipt_id,
        ):
            return False
        existing_status = str(existing.get("status") or "").strip()
        existing_rt_status = str(existing.get("runtime_status") or "").strip()
        normalized_status = str(normalized.get("status") or "").strip()
        existing_replacement = existing.get("replacement")
        canonical_replacement = normalized.get("replacement")
        existing_worker = (
            str(existing_replacement.get("worker_run_id") or "").strip()
            if isinstance(existing_replacement, Mapping)
            else ""
        )
        existing_queue = (
            str(existing_replacement.get("queue_event_id") or "").strip()
            if isinstance(existing_replacement, Mapping)
            else ""
        )
        # Runtime reservation fields are a projection of the exact canonical
        # reassignment, not competing authority. Preserve them while receipt,
        # replacement identity, and generation still match so every poll does not
        # erase and recreate the same queue reservation.
        if (
            normalized_status == "reassigned"
            and existing_status in {"", "reassigned"}
        ):
            if isinstance(canonical_replacement, dict) and isinstance(
                existing_replacement, Mapping
            ):
                try:
                    c_gen = int(canonical_replacement.get("task_generation") or 0)
                    e_gen = int(existing_replacement.get("task_generation") or 0)
                except (TypeError, ValueError):
                    return False
                roles_match = _recovery_receipt_role(
                    existing, existing_replacement
                ) == _recovery_receipt_role(normalized, canonical_replacement)
                actors_match = True
                for key in ("agent", "owner", "reviewer"):
                    c_val = _recovery_canonical_agent(
                        None, canonical_replacement.get(key)
                    )
                    e_val = _recovery_canonical_agent(
                        None, existing_replacement.get(key)
                    )
                    if c_val and e_val and c_val.casefold() != e_val.casefold():
                        actors_match = False
                        break
                if c_gen > 0 and c_gen == e_gen and roles_match and actors_match:
                    if existing_queue and not canonical_replacement.get("queue_event_id"):
                        canonical_replacement["queue_event_id"] = existing_queue
                    if existing_worker and not canonical_replacement.get(
                        "worker_run_id"
                    ):
                        canonical_replacement["worker_run_id"] = existing_worker
                    if existing_rt_status:
                        normalized["runtime_status"] = existing_rt_status
        elif (
            normalized_status == "materialized"
            and existing_rt_status == "materialized"
        ):
            normalized["runtime_status"] = "materialized"
        # Fail-closed non-downgrade guard: never drop or alter an already-bound
        # worker_run_id, materialized status, or bound queue_event_id.
        next_replacement = normalized.get("replacement")
        next_worker = (
            str(next_replacement.get("worker_run_id") or "").strip()
            if isinstance(next_replacement, Mapping)
            else ""
        )
        next_queue = (
            str(next_replacement.get("queue_event_id") or "").strip()
            if isinstance(next_replacement, Mapping)
            else ""
        )
        next_status = str(normalized.get("status") or "").strip()
        next_rt_status = str(normalized.get("runtime_status") or "").strip()
        if existing_worker and next_worker != existing_worker:
            return False
        if existing_rt_status == "materialized" and next_rt_status != "materialized":
            return False
        if existing_status == "materialized" and next_status != "materialized":
            return False
        if (
            existing_queue
            and (
                existing_worker
                or existing_rt_status == "materialized"
                or existing_status == "materialized"
            )
            and next_queue != existing_queue
        ):
            return False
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
    runtime_receipts = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
    runtime_receipt = (
        runtime_receipts.get(receipt_id)
        if isinstance(runtime_receipts, Mapping)
        else None
    )
    if isinstance(runtime_receipt, Mapping):
        if _runtime_recovery_receipt_conflicts_with_canonical(
            runtime_receipt,
            receipt,
            config=config,
            expected_receipt_id=receipt_id,
        ):
            return False
        rt_rep = runtime_receipt.get("replacement")
        rt_worker = (
            str(rt_rep.get("worker_run_id") or "").strip()
            if isinstance(rt_rep, Mapping)
            else ""
        )
        if (
            str(runtime_receipt.get("status") or "").strip() == "materialized"
            or str(runtime_receipt.get("runtime_status") or "").strip() == "materialized"
            or rt_worker
        ):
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
        or int(event.get("task_generation") or 0) != generation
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
    backfill_projection_pending = False
    backfill_sync_failed = False

    def flush_backfill_projection(
        *,
        reload_status: bool = True,
        require_clear_outbox: bool = False,
    ) -> bool:
        nonlocal status, backfill_projection_pending, backfill_sync_failed, changed
        if not backfill_projection_pending:
            return True
        if not backfill_sync_failed:
            if sync_status_pipeline(config):
                backfill_projection_pending = False
                if reload_status:
                    status = load_status(config)
                changed = True
                return True
            backfill_sync_failed = True
        if not require_clear_outbox:
            return False
        # Re-read durable status even after sync_status_pipeline returns False
        # (e.g. outbox drained before a derived-view refresh failure, or cleared
        # concurrently) without retrying the failed projection sync on every row.
        status = load_status(config)
        if status.get("status_activity_outbox") in (None, {}, []):
            backfill_projection_pending = False
            changed = True
            return True
        return False

    def refresh_task_and_receipt(
        target_task_id: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        refreshed_task = task_index_from_status(config, status).get(target_task_id)
        refreshed_receipt = (
            _canonical_worker_recovery_receipt(status, refreshed_task)
            if refreshed_task is not None
            else None
        )
        return refreshed_task, refreshed_receipt

    try:
        for task in list(status.get("tasks", []) or []):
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
                if backfill_projection_pending:
                    if not flush_backfill_projection(require_clear_outbox=True):
                        continue
                    task, receipt = refresh_task_and_receipt(str(task.get("id") or ""))
                    if (
                        task is None
                        or receipt is None
                        or str(receipt.get("status") or "") != "pending"
                        or not worker_recovery_responsibility_is_obsolete(
                            config, task, receipt
                        )
                    ):
                        continue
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
                    if backfill_projection_pending:
                        if status.get("status_activity_outbox") in (None, {}, []):
                            backfill_projection_pending = False
                        else:
                            backfill_sync_failed = True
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
                runtime_receipts = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
                runtime_receipt = (
                    runtime_receipts.get(receipt_id)
                    if isinstance(runtime_receipts, Mapping)
                    else None
                )
                if isinstance(
                    runtime_receipt, Mapping
                ) and _runtime_recovery_receipt_conflicts_with_canonical(
                    runtime_receipt,
                    receipt,
                    config=config,
                    expected_receipt_id=receipt_id,
                ):
                    continue
                replacement_worker = None
                replacement_worker_actor = ""
                replacement_worker_role = ""
                for worker in (state.get("workers") or {}).values():
                    if not isinstance(worker, Mapping):
                        continue
                    try:
                        worker_generation = int(worker.get("task_generation") or 0)
                    except (TypeError, ValueError):
                        continue
                    worker_queue_event_id = str(worker.get("queue_event_id") or "")
                    worker_run_id = str(worker.get("run_id") or "")
                    queue_record = (
                        (state.get("queue") or {}).get("events") or {}
                    ).get(worker_queue_event_id)
                    queue_intent = (
                        queue_record.get("intent")
                        if isinstance(queue_record, Mapping)
                        else None
                    )
                    try:
                        queue_generation = int(
                            (queue_intent or {}).get("task_generation") or 0
                        )
                    except (AttributeError, TypeError, ValueError):
                        continue
                    if not (
                        str(worker.get("recovery_receipt_id") or "") == receipt_id
                        and str(worker.get("task_id") or "") == task_id
                        and worker_generation == generation
                        and isinstance(queue_intent, Mapping)
                        and str(queue_intent.get("recovery_receipt_id") or "")
                        == receipt_id
                        and str(queue_intent.get("task_id") or "") == task_id
                        and queue_generation == generation
                        and worker_queue_event_id
                        and worker_run_id
                    ):
                        continue
                    if not _worker_has_valid_optional_process_identity(worker):
                        continue
                    raw_worker_snapshot = worker.get("request_snapshot")
                    if raw_worker_snapshot is not None:
                        if not isinstance(raw_worker_snapshot, Mapping):
                            continue
                        if not worker_matches_current_task_generation(worker, task):
                            continue
                        snap_task_id = str(
                            raw_worker_snapshot.get("task_id") or ""
                        ).strip()
                        if snap_task_id and snap_task_id != task_id:
                            continue
                        if not str(worker.get("agent_id") or "").strip():
                            continue
                        snap_meta = raw_worker_snapshot.get("metadata")
                        if isinstance(snap_meta, Mapping):
                            snap_rcpt = str(
                                snap_meta.get("recovery_receipt_id") or ""
                            ).strip()
                            if snap_rcpt and snap_rcpt != receipt_id:
                                continue
                    worker_meta = worker.get("metadata")
                    if (
                        isinstance(worker_meta, Mapping)
                        and worker_meta.get("task_generation") is not None
                        and _parse_positive_int_generation(
                            worker_meta.get("task_generation")
                        )
                        != generation
                    ):
                        continue
                    candidate_actor, actor_ok = _strict_worker_actor(config, worker)
                    if not actor_ok:
                        continue
                    candidate_role = _recovery_worker_role(
                        worker, queue_intent.get("reason")
                    )
                    if not _recovery_queue_identity_matches(
                        config,
                        state,
                        receipt_id=receipt_id,
                        task_id=task_id,
                        task_generation=generation,
                        queue_event_id=worker_queue_event_id,
                        worker_run_id=worker_run_id,
                        worker_agent=candidate_actor,
                        worker_role=candidate_role,
                    ):
                        continue
                    if not _recovery_replacement_identity_matches(
                        receipt,
                        config=config,
                        task_id=task_id,
                        task_generation=generation,
                        queue_event_id=worker_queue_event_id,
                        worker_run_id=worker_run_id,
                        worker_agent=candidate_actor,
                        worker_role=candidate_role,
                        expected_owner=str(task.get("owner") or ""),
                        expected_reviewer=str(task.get("reviewer") or ""),
                        expected_receipt_id=receipt_id,
                        is_runtime=False,
                    ):
                        continue
                    if isinstance(
                        runtime_receipt, Mapping
                    ) and not _recovery_replacement_identity_matches(
                        runtime_receipt,
                        config=config,
                        task_id=task_id,
                        task_generation=generation,
                        queue_event_id=worker_queue_event_id,
                        worker_run_id=worker_run_id,
                        worker_agent=candidate_actor,
                        worker_role=candidate_role,
                        expected_owner=str(task.get("owner") or ""),
                        expected_reviewer=str(task.get("reviewer") or ""),
                        expected_receipt_id=receipt_id,
                        is_runtime=True,
                    ):
                        continue
                    replacement_worker = worker
                    replacement_worker_actor = candidate_actor
                    replacement_worker_role = candidate_role
                    break
                if replacement_worker is not None and mark_worker_recovery_materialized(
                    config,
                    receipt_id=receipt_id,
                    task_id=task_id,
                    task_generation=generation,
                    queue_event_id=str(replacement_worker.get("queue_event_id") or ""),
                    worker_run_id=str(replacement_worker.get("run_id") or ""),
                    worker_agent=replacement_worker_actor,
                    worker_role=replacement_worker_role,
                    sync_projection=False,
                ):
                    backfill_projection_pending = True
                    status = load_status(config)
                    refreshed_task = task_index_from_status(config, status).get(
                        task_id
                    )
                    refreshed = (
                        _canonical_worker_recovery_receipt(status, refreshed_task)
                        if refreshed_task is not None
                        else None
                    )
                    if refreshed is not None:
                        changed = _adopt_worker_recovery_receipt(state, refreshed) or changed
                    changed = True
                    continue

                if isinstance(runtime_receipt, Mapping):
                    rt_rep = runtime_receipt.get("replacement")
                    rt_worker = (
                        str(rt_rep.get("worker_run_id") or "").strip()
                        if isinstance(rt_rep, Mapping)
                        else ""
                    )
                    if (
                        str(runtime_receipt.get("status") or "").strip()
                        == "materialized"
                        or str(runtime_receipt.get("runtime_status") or "").strip()
                        == "materialized"
                        or rt_worker
                    ):
                        continue

                replacement_records: list[tuple[str, dict[str, Any]]] = []
                for raw_event_id, raw_record in (
                    (state.get("queue") or {}).get("events") or {}
                ).items():
                    if not isinstance(raw_record, dict):
                        continue
                    intent = raw_record.get("intent")
                    if not isinstance(intent, Mapping):
                        continue
                    try:
                        intent_generation = int(intent.get("task_generation") or 0)
                    except (TypeError, ValueError):
                        continue
                    if (
                        str(intent.get("recovery_receipt_id") or "") == receipt_id
                        and str(intent.get("task_id") or "") == task_id
                        and intent_generation == generation
                    ):
                        replacement_records.append((str(raw_event_id), raw_record))

                if any(
                    _recovery_queue_record_has_protected_lease(
                        config, state, event_id, record
                    )
                    for event_id, record in replacement_records
                ):
                    continue
                if _pending_launch_reservation_matches_recovery_receipt(
                    config,
                    state,
                    task=task,
                    receipt=receipt,
                    replacement_records=replacement_records,
                ):
                    continue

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
                    if backfill_projection_pending:
                        if not flush_backfill_projection(require_clear_outbox=True):
                            continue
                        task, receipt = refresh_task_and_receipt(task_id)
                        if (
                            task is None
                            or receipt is None
                            or str(receipt.get("status") or "") != "reassigned"
                            or str(receipt.get("receipt_id") or "") != receipt_id
                            or task_generation(task) != generation
                        ):
                            continue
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
            if backfill_projection_pending:
                if not flush_backfill_projection(require_clear_outbox=True):
                    continue
                task, receipt = refresh_task_and_receipt(str(task.get("id") or ""))
                if (
                    task is None
                    or receipt is None
                    or str(receipt.get("status") or "") != "pending"
                ):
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
    finally:
        flush_backfill_projection(reload_status=False)
    if changed:
        status = load_status(config)
    changed = (
        _sync_started_todo_workers_status(config, state, status=status)
        or changed
    )
    return changed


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
        if _is_recovery_queue_record(
            state,
            event_id,
            record,
            event=event,
            status=status_snapshot,
            task=task_map.get(str(event.get("task_id") or "")),
        ) and _recovery_queue_record_has_protected_lease(
            config,
            state,
            event_id,
            record,
            now=now,
        ):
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
) -> tuple[set[str], set[tuple[str, str]], set[str]]:
    agents: set[str] = set()
    task_agents: set[tuple[str, str]] = set()
    event_keys: set[str] = set()
    queue_records = state.get("queue", {}).get("events", {})
    queued_events = queue_events(state) if events is None else events
    for event in queued_events:
        event_id = event.get("event_id")
        if not event_id:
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
            for run_id, worker in related_worker_items:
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
            changed = True
            continue

        skip_message = stale_dispatch_skip_message(config, event, task_map)

        if skip_message and not has_active_worker:
            completed = queue_status(state, event_id)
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

        current_task = task_map.get(str(event.get("task_id") or ""))
        current_status = str(current_task.get("status") or "").lower() if current_task else ""

        if record_status == "failed" and not has_active_worker and current_status in redispatch_statuses:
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
    for event in queued_events:
        event_id = str(event.get("event_id") or "")
        if not event_id:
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
    if current_task is not None and int(event.get("task_generation") or 0) != task_generation(current_task):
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
    recovery_pointer = task.get(WORKER_RECOVERY_TASK_KEY)
    recovery_pointer_status = (
        str(recovery_pointer.get("status") or "")
        if isinstance(recovery_pointer, Mapping)
        else ""
    )
    recovery_pointer_receipt_id = (
        str(recovery_pointer.get("receipt_id") or "")
        if isinstance(recovery_pointer, Mapping)
        and recovery_pointer_status in {"reassigned", "materialized"}
        else ""
    )
    if recovery_pointer_receipt_id:
        task_payload[WORKER_RECOVERY_TASK_KEY] = deepcopy(dict(recovery_pointer))
    recovery_receipt_id = ""
    if recovery_pointer_receipt_id and recovery_pointer_status == "reassigned":
        raw_rep_gen = recovery_pointer.get("replacement_generation")
        if raw_rep_gen is None:
            recovery_receipt_id = recovery_pointer_receipt_id
        else:
            try:
                if int(raw_rep_gen) == task_generation(task):
                    recovery_receipt_id = recovery_pointer_receipt_id
            except (TypeError, ValueError):
                recovery_receipt_id = ""
    signature = ready_dispatch_signature(
        task, reason, task_lookup, activity_events=activity_events, config=config
    )
    event: dict[str, Any] = {
        "key": f"dispatcher:{target_agent}:{task.get('id')}:{reason}:{signature}",
        "task_id": task.get("id"),
        "task_generation": task_generation(task),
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
    current_key = queue_event_sort_key(event)
    other_events = [
        candidate
        for candidate in queue_events
        if str(candidate.get("event_id") or "") != event_id
        and queue_event_sort_key(candidate) < current_key
    ]
    queue = state.get("queue", {})
    queue_events_dict = dict(queue.get("events", {})) if isinstance(queue, dict) else {}
    queue_events_dict.pop(event_id, None)
    delivery_state = {
        **state,
        "queue": {
            **queue,
            "events": queue_events_dict,
        },
    }
    settings = ready_dispatch_settings(config)
    active_statuses = normalized_status_set(settings.get("active_worker_statuses"), [])
    _active_agents, active_pairs = active_worker_indexes(delivery_state, active_statuses)
    _pending_agents, pending_pairs, _pending_keys = outstanding_delivery_indexes(
        config,
        delivery_state,
        other_events,
        task_map,
    )
    active_task_ids = {item for item, _agent in active_pairs if item}
    pending_task_ids = {item for item, _agent in pending_pairs if item}
    agent_loads = agent_dispatch_loads(
        config, delivery_state, active_statuses, other_events, task_map
    )
    active_accounts = active_account_counts(config, delivery_state, active_statuses)
    pending_accounts = queued_account_counts(
        config, delivery_state, other_events, task_map
    )
    active_resources = active_execution_resource_counts(
        delivery_state, task_map, active_statuses
    )
    pending_resources = queued_execution_resource_counts(
        config, delivery_state, other_events, task_map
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
    _active_agents, active_task_agents = active_worker_indexes(state, active_statuses)
    _pending_agents, pending_task_agents, pending_event_keys = outstanding_delivery_indexes(
        config,
        state,
        queue_events_snapshot,
        task_map,
    )
    active_task_ids = {task_id for task_id, _agent_id in active_task_agents if task_id}
    pending_task_ids = {task_id for task_id, _agent_id in pending_task_agents if task_id}
    agent_loads = agent_dispatch_loads(
        config, state, active_statuses, queue_events_snapshot, task_map
    )
    active_quota_counts = active_account_counts(config, state, active_statuses)
    pending_quota_counts = queued_account_counts(
        config, state, queue_events_snapshot, task_map
    )
    active_resource_counts = active_execution_resource_counts(
        state, task_map, active_statuses
    )
    pending_resource_counts = queued_execution_resource_counts(
        config, state, queue_events_snapshot, task_map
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
            if not task_id:
                continue
            decision = review_only_owner_block(config, task, target_agent) or evaluate_dispatch_candidate(
                config,
                state,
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
                state,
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
    _active_agents, active_pairs = active_worker_indexes(state, active_statuses)
    _pending_agents, pending_pairs, pending_keys = outstanding_delivery_indexes(
        config,
        state,
        queued_events,
        task_map,
    )
    active_task_ids = {task_id for task_id, _agent in active_pairs if task_id}
    pending_task_ids = {task_id for task_id, _agent in pending_pairs if task_id}
    agent_loads = agent_dispatch_loads(
        config, state, active_statuses, queued_events, task_map
    )
    active_accounts = active_account_counts(config, state, active_statuses)
    pending_accounts = queued_account_counts(config, state, queued_events, task_map)
    active_resources = active_execution_resource_counts(
        state, task_map, active_statuses
    )
    pending_resources = queued_execution_resource_counts(
        config, state, queued_events, task_map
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
            or event_key in pending_keys
        ):
            continue
        task_obj = task_map.get(task_id) if task_map else None
        if not task_obj:
            continue
        endpoint_id = str(event.get("delivery_endpoint_id") or "").strip() or None
        admission = evaluate_task_delivery_admission(
            config,
            state,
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
        pre_recovery_receipt_id = str(event.get("recovery_receipt_id") or "").strip()
        if pre_recovery_receipt_id:
            pre_runtime_receipts = state.get(WORKER_RECOVERY_RECEIPTS_KEY)
            if (
                isinstance(pre_runtime_receipts, Mapping)
                and pre_recovery_receipt_id in pre_runtime_receipts
            ):
                try:
                    pre_ev_gen = int(event.get("task_generation") or 0)
                except (TypeError, ValueError):
                    pre_ev_gen = 0
                if not _recovery_replacement_identity_matches(
                    pre_runtime_receipts.get(pre_recovery_receipt_id),
                    config=config,
                    task_id=task_id,
                    task_generation=pre_ev_gen,
                    queue_event_id="",
                    worker_run_id=None,
                    worker_agent=str(event.get("target_agent") or ""),
                    worker_role=_recovery_role_from_reason(event.get("reason")),
                    expected_receipt_id=pre_recovery_receipt_id,
                    is_runtime=True,
                ):
                    continue
        if not _queue_delivery_event_locked(config, state, event):
            continue
        recovery_receipt_id = str(event.get("recovery_receipt_id") or "")
        if recovery_receipt_id:
            for queued_event_id, queued_record in (
                state.get("queue", {}).get("events", {}) or {}
            ).items():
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
                    try:
                        ev_gen = int(event.get("task_generation") or 0)
                    except (TypeError, ValueError):
                        ev_gen = 0
                    if _recovery_replacement_identity_matches(
                        runtime_receipt,
                        config=config,
                        task_id=task_id,
                        task_generation=ev_gen,
                        queue_event_id=str(queued_event_id),
                        worker_run_id=None,
                        worker_agent=str(event.get("target_agent") or ""),
                        worker_role=_recovery_role_from_reason(event.get("reason")),
                        expected_receipt_id=recovery_receipt_id,
                        is_runtime=True,
                    ):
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
    task_map = task_index_from_status(config, status)
    task = task_map.get(task_id)
    if task is None:
        return {"task_id": task_id, "error": f"Task {task_id} not found", "agents": {}}
    task_resolver = task_resolver_for_config(config, task_map)
    active_statuses = normalized_status_set(settings.get("active_worker_statuses"), [])
    _active_agents, active_pairs = active_worker_indexes(state, active_statuses)
    _pending_agents, pending_pairs, pending_keys = outstanding_delivery_indexes(
        config, state, task_map=task_map
    )
    active_task_ids = {item for item, _agent in active_pairs if item}
    pending_task_ids = {item for item, _agent in pending_pairs if item}
    agent_loads = agent_dispatch_loads(
        config, state, active_statuses, task_map=task_map
    )
    active_accounts = active_account_counts(config, state, active_statuses)
    pending_accounts = queued_account_counts(config, state, task_map=task_map)
    active_resources = active_execution_resource_counts(
        state, task_map, active_statuses
    )
    pending_resources = queued_execution_resource_counts(
        config, state, task_map=task_map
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
            state,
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


def prune_runtime_recovery_receipts(
    config: dict[str, Any],
    runtime_snapshot: Mapping[str, Any],
) -> bool:
    """Bound runtime recovery receipts in a transaction of their own.

    Like delivery health, this takes part in no worker or queue transition, so
    a rejected maintenance transition must not discard it.  The snapshot check
    keeps the usual cycle free of the extra transaction.
    """

    receipts = runtime_snapshot.get(WORKER_RECOVERY_RECEIPTS_KEY)
    if not isinstance(receipts, Mapping) or len(receipts) <= MAX_WORKER_RECOVERY_RECEIPTS:
        return False

    def prune(state: dict[str, Any]) -> bool:
        status = load_status(config)
        if not isinstance(status.get("tasks"), list):
            return False
        return bool(prune_runtime_worker_recovery_receipts(state, status))

    return bool(_run_reserved_runtime_phase(config, "worker_recovery_receipts", prune))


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
    changed = bool(reconcile_unavailable_approved_closeouts(config, state)) or changed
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
        pending_launch_recovered = bool(
            _safe_phase(
                "recover_pending_runtime_phase_launch_reservations",
                _recover_pending_runtime_phase_launch_reservations,
                config,
                quiet=quiet,
                critical=True,
            )
        )
        changed = pending_launch_recovered or changed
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
        launched_count = 0
        # This cache is intentionally scoped to one supervisor cycle.  It
        # provides one exact remote base per repository without creating a
        # second persisted source of truth alongside worker leases.
        worker_base_snapshots: dict[str, dict[str, str]] = {}
        delivery_recovery_sync = {"pending": False}
        recovery_sync_token = _DEFERRED_RECOVERY_PROJECTION_SYNC.set(
            delivery_recovery_sync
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
                if delivery_outcome.get("launched", False):
                    launched_count += 1
                if not delivery_changed or not delivery_outcome.get("launched", False):
                    break
            # Spend one cycle budget in queue-first order. Merge the plan
            # before probing so it can upgrade an immediate capacity check.
            refresh_limit = delivery_health_settings(config)["refresh_max_per_cycle"]
            health_targets: dict[str, dict[str, Any]] = {}
            _merge_delivery_health_targets(health_targets, queued_health_refresh_demand, refresh_limit)
            immediate_count = len(health_targets)
            _merge_delivery_health_targets(
                health_targets, dispatch_plan.get("health_refresh_targets", []), refresh_limit
            )
            ordered_targets = list(health_targets.values())
            # When queued work hit expired delivery_health evidence, refresh
            # and retry launch immediately before slow maintenance so a long
            # maintenance pass cannot starve healthy lanes past the TTL.
            if immediate_count:
                immediate_health_snapshot = _safe_phase(
                    "load_immediate_health_runtime_snapshot",
                    load_runtime_state_snapshot,
                    config,
                    quiet=quiet,
                )
                if not isinstance(immediate_health_snapshot, dict):
                    immediate_health_snapshot = {}
                immediate_health_observations = probe_demanded_delivery_health(
                    config,
                    ordered_targets[:immediate_count],
                    quiet=quiet,
                    state=immediate_health_snapshot,
                )
                immediate_health_changed = bool(
                    _safe_phase(
                        "apply_immediate_delivery_health_observations",
                        commit_delivery_health_observations,
                        config,
                        immediate_health_observations,
                    )
                )
                changed = immediate_health_changed or changed
                if (
                    immediate_health_observations
                    and launched_count < max_delivery_launches
                ):
                    for _retry_index in range(max_delivery_launches - launched_count):
                        delivery_outcome = {}
                        delivery_changed = bool(
                            _safe_phase(
                                "process_queue_after_health_refresh_reserved",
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
                                        health_refresh_demand=[],
                                        worker_base_snapshots=worker_base_snapshots,
                                    )
                                ),
                                quiet=quiet,
                                critical=True,
                            )
                        )
                        process_changed = delivery_changed or process_changed
                        if delivery_outcome.get("launched", False):
                            launched_count += 1
                        if (
                            not delivery_changed
                            or not delivery_outcome.get("launched", False)
                        ):
                            break
        finally:
            _DEFERRED_RECOVERY_PROJECTION_SYNC.reset(recovery_sync_token)
            if delivery_recovery_sync.get("pending"):
                _safe_phase(
                    "sync_worker_recovery_projection_batch",
                    sync_status_pipeline,
                    config,
                    quiet=quiet,
                    critical=True,
                )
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
        changed = bool(
            _safe_phase(
                "prune_runtime_recovery_receipts",
                prune_runtime_recovery_receipts,
                config,
                maintenance_runtime_snapshot,
                quiet=quiet,
            )
        ) or changed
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
        task_state_projection_snapshot = _safe_phase(
            "prefetch_task_state_projection",
            prefetch_task_state_projection,
            config,
            maintenance_runtime_snapshot,
            quiet=quiet,
        )
        maintenance_changed = bool(
            _safe_phase(
                "apply_post_dispatch_maintenance",
                _run_reserved_runtime_phase,
                config,
                "post_dispatch_maintenance",
                lambda state: apply_post_dispatch_maintenance(
                    config,
                    state,
                    # Delivery health is committed in its own short transaction
                    # outside maintenance so rejected transitions cannot drop it.
                    delivery_health_observations=(),
                    task_state_projection_snapshot=task_state_projection_snapshot,
                    assistant_dev_bridge_snapshot=bridge_snapshot,
                    quiet=quiet,
                ),
                quiet=quiet,
            )
        )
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
        # Pruning can outlast the entire evidence TTL. Spend only the unused
        # suffix of the queue-first budget, after cleanup and before finalize.
        remaining_health_targets = ordered_targets[immediate_count:]
        if remaining_health_targets:
            post_prune_snapshot = _safe_phase(
                "load_post_maintenance_health_runtime_snapshot",
                load_runtime_state_snapshot,
                config,
                quiet=quiet,
            )
            if isinstance(post_prune_snapshot, dict):
                targets = _revalidate_deferred_health_targets(
                    config, remaining_health_targets, planning_runtime_snapshot, post_prune_snapshot
                )
                if targets:
                    observations = probe_demanded_delivery_health(
                        config, targets, quiet=quiet, state=post_prune_snapshot
                    )
                    changed = bool(
                        _safe_phase(
                            "apply_delivery_health_observations",
                            commit_delivery_health_observations,
                            config,
                            observations,
                        )
                    ) or changed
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
