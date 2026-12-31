"""DTG-CLEAN-M4: worker workspace filesystem owner.

Worktree preparation, safe reuse/refresh, dirt classification, dirty
archive, registered-lease cleanup, and orphan pruning for worker
worktrees, moved out of .orchestrator/supervisor.py. Operates on
explicit config/state/path inputs and git worktree state. Recovery reads
canonical eligibility and delegates receipt publication to the supervisor's
existing TaskStore transaction; it never owns task transitions or dispatch.
supervisor.py retains cycle timing (interval gating in its callers),
worker task-brief/context materialization, and tree-guard policy.

A handful of symbols (write_activity_log, pid_is_alive,
parse_runtime_timestamp, materialize_worker_context_files,
bind_external_worker_context) remain owned by supervisor.py because
they are shared with unrelated supervisor concerns; they are resolved
lazily via _supervisor_module() so this module can be imported at
supervisor.py's top level without a circular import.
"""
from __future__ import annotations

import errno
import fcntl
import json
import copy
import ctypes
import hashlib
import math
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Sequence

from adapters.base import DeliveryRequest
from common import (
    TASK_STATE_EVENT_LOG_ENV,
    _fsync_directory,
    config_path,
    durable_write_bytes,
    first_symlink_component,
    load_status,
    task_state_store_runtime_env,
    normalize_github_repo_slug,
    read_regular_file_bytes,
    read_regular_file_snapshot,
    task_branch_matches,
    task_state_store_runtime_env,
    utc_now,
)
from dispatch_policy import (
    REASON_OWNED_FINALIZE,
    REASON_OWNED_IN_PROGRESS,
    REASON_OWNED_READY,
    REASON_REVIEW_READY,
    ready_dispatch_settings,
)
from multi_repo_registry import (
    repositories,
    repository_configured_local_path,
    repository_local_path,
    repository_slug,
    resolve_repository,
    validate_task_repository_scope,
)
from rewrite import host_storage
from task_archive import (
    archive_task_path_in_dir,
    archive_tasks_dir_for_status_root,
    read_task_archive_file_safe,
    task_from_archive_snapshot,
)
from rewrite.task_identity import task_generation
from rewrite.worker_recovery import (
    _canonical_worker_recovery_receipt,
    validate_lost_lease_receipt,
    worker_recovery_workspace_facts,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _supervisor_module():
    orchestrator_dir = Path(__file__).resolve().parents[1]
    if str(orchestrator_dir) not in sys.path:
        sys.path.insert(0, str(orchestrator_dir))
    import supervisor

    return supervisor


def write_activity_log(config: dict[str, Any], entry: dict[str, Any]) -> None:
    _supervisor_module().write_activity_log(config, entry)


def pid_is_alive(pid: int | None) -> bool:
    """A recorded PID that cannot be judged counts as alive: leave its files alone."""
    if pid is None or pid == "":
        return False
    # waitpid treats negative values as "any child" or a process group.
    if type(pid) is not int or pid < 0:
        return True
    try:
        return _supervisor_module().pid_is_alive(pid)
    except OverflowError:
        return True


def _parse_iso_utc(value: str | None) -> datetime | None:
    return _supervisor_module().parse_runtime_timestamp(value)


def materialize_worker_context_files(*args: Any, **kwargs: Any) -> Any:
    return _supervisor_module().materialize_worker_context_files(*args, **kwargs)


def bind_external_worker_context(*args: Any, **kwargs: Any) -> Any:
    return _supervisor_module().bind_external_worker_context(*args, **kwargs)

def worker_worktree_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("worker_worktrees")
    settings = raw if isinstance(raw, dict) else {}
    return {
        "root": str(settings.get("root") or "/tmp/pantheon-worker-worktrees"),
    }


def worktree_cleanup_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("worker_worktree_cleanup")
    settings = raw if isinstance(raw, dict) else {}
    return {
        "enabled": bool(settings.get("enabled", True)),
        "cleanup_inactive_leases": bool(settings.get("cleanup_inactive_leases", True)),
        "archive_dirty_worktrees": bool(settings.get("archive_dirty_worktrees", True)),
        "force_remove_archived_dirty": bool(settings.get("force_remove_archived_dirty", True)),
        "archive_root": str(settings.get("archive_root") or "/tmp/pantheon-worker-worktree-archive"),
        "archive_max_file_bytes": int(settings.get("archive_max_file_bytes", 20 * 1024 * 1024) or 0),
        # Bounds one disposal archive before anything is copied; 0 disables.
        "archive_max_total_bytes": int(settings.get("archive_max_total_bytes", 1024 ** 3) or 0),
        # A worktree whose archive failed is not archived again while its git
        # status is unchanged, until this many seconds have passed.
        "archive_failure_retry_seconds": int(
            settings.get("archive_failure_retry_seconds", 6 * 3600) or 0
        ),
        "max_removals_per_tick": int(settings.get("max_removals_per_tick", 25) or 0),
        "orphan_prune_interval_seconds": int(
            settings.get("orphan_prune_interval_seconds", 600) or 0
        ),
        # An orphan whose branch never merges (superseded, abandoned, rejected)
        # would otherwise be skipped by require_merged forever. Removing its
        # worktree loses nothing: the branch and its commits stay in the repo's
        # object database, recoverable with `git worktree add` again. 0 disables
        # this fallback and restores the old permanent-skip behavior.
        "orphan_unmerged_max_age_days": int(
            settings.get("orphan_unmerged_max_age_days", 14) or 0
        ),
    }


def _worktree_last_activity_epoch(
    repository_root: Path, branch: str, worktree_path: Path
) -> float | None:
    """Best-effort last-touched time for staleness comparisons."""

    if branch:
        proc = subprocess.run(
            ["git", "-C", str(repository_root), "log", "-1", "--format=%ct", branch],
            capture_output=True,
            text=True,
            check=False,
        )
        text = proc.stdout.strip()
        if proc.returncode == 0 and text.isdigit():
            return float(text)
    try:
        return worktree_path.stat().st_mtime
    except OSError:
        return None


def _task_id_slug(task_id: str | None) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(task_id or "").lower()).strip("-")
    return slug or "unknown-task"


def worker_task_branch(config: dict[str, Any], task_id: str | None) -> str:
    branch_workflow = config.get("branch_workflow") if isinstance(config.get("branch_workflow"), dict) else {}
    prefix = str(branch_workflow.get("task_branch_prefix") or "task/")
    normalized_task_id = str(task_id or "").strip()
    return f"{prefix}{normalized_task_id}" if normalized_task_id else f"{prefix}unknown-task"


def _worker_worktree_base_root(config: dict[str, Any], settings: dict[str, Any]) -> Path:
    repo_root = config_path(config, "status_file").parents[0]
    configured = Path(os.path.expanduser(str(settings.get("root") or "")))
    if not configured.is_absolute():
        configured = repo_root / configured
    return configured.resolve()


def worker_worktree_source_root(
    config: dict[str, Any],
    *,
    repository_id: str = "pantheon",
) -> Path:
    """Return the registry-owned checkout used for this repository's worktrees.

    The repository registry is the sole source authority for both Pantheon and
    cross-repository delivery.  A live split-root projection supplies absolute
    paths (Pantheon staging for Pantheon; the canonical checkout for each
    external repository); status paths never determine Git source ownership.
    """

    repository_root = repository_local_path(config, repository_id)
    if repository_root is None:
        raise RuntimeError(
            f"delivery repository {repository_id!r} has no registered local_path"
        )
    return repository_root.resolve()


def worker_task_worktree_path(
    config: dict[str, Any],
    task_id: str | None,
    settings: dict[str, Any] | None = None,
    *,
    repository_id: str = "pantheon",
) -> Path:
    active_settings = settings or worker_worktree_settings(config)
    repository_name = str(
        resolve_repository(config, repository_id).get("display_name") or repository_id
    )
    repo_slug = re.sub(r"[^a-z0-9]+", "-", repository_name.lower()).strip("-") or "repo"
    return _worker_worktree_base_root(config, active_settings) / repo_slug / _task_id_slug(task_id)


def worker_request_repository_id(config: dict[str, Any], request: DeliveryRequest) -> str:
    task = request.metadata.get("task")
    task_payload = task if isinstance(task, dict) else {}
    try:
        repository_id = validate_task_repository_scope(config, task_payload)
    except (ValueError, RuntimeError) as exc:
        raise RuntimeError(f"invalid delivery repository scope: {exc}") from exc
    declared = str(request.metadata.get("workspace_repository_id") or "").strip()
    if declared and declared != repository_id:
        raise RuntimeError(
            f"workspace repository mismatch: {declared} != {repository_id}"
        )
    return repository_id


def worker_repository_base_ref(
    config: dict[str, Any],
    repository_id: str,
) -> str:
    default_branch = str(
        resolve_repository(config, repository_id).get("default_branch") or ""
    ).strip()
    if not default_branch:
        raise RuntimeError(
            f"delivery repository {repository_id!r} has no default_branch"
        )
    return f"origin/{default_branch}"


def validate_worker_repository_source(
    config: dict[str, Any],
    repository_id: str,
    source_root: Path,
) -> None:
    configured_root = repository_configured_local_path(config, repository_id)
    if configured_root is None:
        raise RuntimeError(
            f"delivery repository {repository_id!r} has no configured local_path"
        )
    configured_symlink = first_symlink_component(configured_root)
    if configured_symlink is not None:
        raise RuntimeError(
            "repository source root cannot include a symlink component: "
            f"{configured_symlink}"
        )
    if configured_root.resolve() != source_root:
        raise RuntimeError(
            f"repository source root does not match configured local_path: {source_root}"
        )
    if not source_root.is_absolute():
        raise RuntimeError(f"repository source root must be absolute: {source_root}")
    symlink_component = first_symlink_component(source_root)
    if symlink_component is not None:
        raise RuntimeError(
            f"repository source root cannot include a symlink component: {symlink_component}"
        )
    if not source_root.is_dir():
        raise RuntimeError(f"repository source root does not exist: {source_root}")
    top_proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=source_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if top_proc.returncode != 0 or Path(top_proc.stdout.strip()).resolve() != source_root:
        raise RuntimeError(f"repository source root is not a git root: {source_root}")
    expected_slug = normalize_github_repo_slug(repository_slug(config, repository_id))
    if not expected_slug:
        raise RuntimeError(
            f"delivery repository {repository_id!r} has no configured GitHub slug"
        )
    remote_proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=source_root,
        capture_output=True,
        text=True,
        check=False,
    )
    actual_slug = normalize_github_repo_slug(remote_proc.stdout.strip())
    if remote_proc.returncode != 0 or actual_slug != expected_slug:
        raise RuntimeError(
            f"repository source origin mismatch: {actual_slug or 'missing'} != {expected_slug}"
        )


def validate_worker_workspace_binding(
    source_root: Path,
    workspace_path: Path,
    *,
    expected_branch: str | None = None,
) -> None:
    top_proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=workspace_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if top_proc.returncode != 0 or Path(top_proc.stdout.strip()).resolve() != workspace_path:
        raise RuntimeError(
            f"workspace_path is not a git repository root: {workspace_path}"
        )

    def common_dir(root: Path) -> Path:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git common directory is unavailable for {root}")
        path = Path(proc.stdout.strip())
        if not path.is_absolute():
            path = root / path
        return path.resolve()

    if common_dir(workspace_path) != common_dir(source_root):
        raise RuntimeError(
            "workspace_path is not registered to the selected delivery repository"
        )
    records = {
        Path(record["worktree"]).resolve(): record
        for record in _git_worktree_records(source_root)
        if record.get("worktree")
    }
    record = records.get(workspace_path)
    if record is None:
        raise RuntimeError(
            "workspace_path is absent from the selected repository worktree registry"
        )
    branch = _worktree_record_branch(record)
    if expected_branch and not task_branch_matches(branch, expected_branch):
        raise RuntimeError(
            f"workspace branch mismatch: {branch or 'detached'} != {expected_branch}"
        )


def _extract_layer_task_ids(*layers: Any) -> tuple[set[str], bool]:
    """All task/workspace task ids across layers, and whether any is malformed."""
    ids: set[str] = set()
    malformed = False

    def record_id(value: Any) -> None:
        nonlocal malformed
        if value is None or value == "":
            return
        if not isinstance(value, str) or not value.strip() or value.strip() != value:
            malformed = True
            return
        ids.add(value)

    for layer in layers:
        if layer is None:
            continue
        if not isinstance(layer, Mapping):
            malformed = True
            continue
        record_id(layer.get("task_id"))
        record_id(layer.get("workspace_task_id"))
        embedded = layer.get("task")
        if embedded is not None:
            if not isinstance(embedded, Mapping):
                malformed = True
            else:
                record_id(embedded.get("id"))
    return ids, malformed


def worker_workspace_task_id(request: DeliveryRequest) -> str | None:
    if not isinstance(request.metadata, Mapping):
        return None
    ids, malformed = _extract_layer_task_ids({"task_id": request.task_id}, request.metadata)
    if malformed or len(ids) != 1:
        return None
    return next(iter(ids))


def _git_worktree_records(repo_root: Path) -> list[dict[str, str]]:
    proc = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value.strip()
    if current:
        records.append(current)
    return records


def _worktree_record_branch(record: dict[str, str]) -> str:
    branch = str(record.get("branch") or "").strip()
    if branch.startswith("refs/heads/"):
        return branch[len("refs/heads/") :]
    return branch


def _existing_worktree_for_branch(repo_root: Path, branch: str, *, exclude_root: bool) -> Path | None:
    resolved_repo_root = repo_root.resolve()
    for record in _git_worktree_records(repo_root):
        if _worktree_record_branch(record) != branch:
            continue
        path_value = record.get("worktree")
        if not path_value:
            continue
        path = Path(path_value).resolve()
        if exclude_root and path == resolved_repo_root:
            continue
        return path
    return None


def _checkout_gone(path: Path) -> bool:
    """True if nothing is left at path. An unreadable directory is not gone."""
    if not os.path.lexists(path):
        return True
    with suppress(OSError):
        return path.is_dir() and not path.is_symlink() and not any(path.iterdir())
    return False


def _gitdir_named_for(gitdir_name: str, names: set[str]) -> bool:
    """True if Git could have given a checkout called one of names this gitdir.

    Git swaps characters a ref cannot hold for "-", and numbers a taken name.
    """
    return any(
        re.fullmatch(re.escape(re.sub(r"[\x00-\x20\x7f~^:?*\[\\]", "-", name)) + "[0-9]*", gitdir_name)
        for name in names
    )


def _task_registrations(
    repo_root: Path, branch: str, paths: tuple[Path, ...]
) -> list[tuple[Path, Path | None, str]]:
    """(private gitdir, checkout, HEAD) of each registration that may be this task's.

    A registration is a candidate by recorded path, by task branch, or by the name
    Git gave its private gitdir, which survives both ``worktree move`` and detach.
    Being a candidate never permits its removal. The checkout is None when Git no
    longer records where it was.
    """
    common = Path(_index_git(repo_root, "rev-parse", "--git-common-dir").strip())
    admins = (repo_root / common).resolve() / "worktrees"
    targets = {path.resolve() for path in paths}
    names = {path.name for path in targets}
    found: list[tuple[Path, Path | None, str]] = []
    for admin in sorted(admins.iterdir()) if admins.is_dir() else []:
        target = None
        with suppress(FileNotFoundError):
            link = (admin / "gitdir").read_text(encoding="utf-8").strip()
            target = (admin / link).resolve().parent if link else None
        head = ""
        with suppress(FileNotFoundError):
            head = (admin / "HEAD").read_text(encoding="utf-8").strip()
        if (
            target in targets
            or task_branch_matches(head.removeprefix("ref: refs/heads/"), branch)
            or _gitdir_named_for(admin.name, names)
        ):
            found.append((admin, target, head))
    return found


def _check_orphaned_gitdir(repo_root: Path, admin: Path) -> None:
    """Raise unless removing the gitdir of a vanished checkout loses nothing."""
    if os.path.lexists(admin / "locked"):
        raise RuntimeError("orphaned_gitdir_locked")
    _check_index_operation(admin)
    if os.path.lexists(admin / "index.lock"):
        raise RuntimeError("orphaned_gitdir_index_lock")
    _scan_process_users((str(admin),), prefix="orphaned_gitdir")
    _lease_every_file(admin, prefix="orphaned_gitdir")
    # Modes, stages and flags must equal HEAD: anything else exists only here.
    tree = _index_git(repo_root, f"--git-dir={admin}", "ls-tree", "-rz", "--full-tree", "HEAD")
    expected = []
    for entry in tree.split("\0")[:-1]:
        fields, path = entry.split("\t", 1)
        mode, _, oid = fields.split()
        expected.append(f"H {mode} {oid} 0\t{path}\0")
    if _index_git(
        repo_root, f"--git-dir={admin}", "ls-files", "-v", "--stage", "-z"
    ) != "".join(expected):
        raise RuntimeError("orphaned_gitdir_staged_changes")
    _scan_process_users((str(admin),), prefix="orphaned_gitdir")
    _check_index_operation(admin)
    if os.path.lexists(admin / "index.lock"):
        raise RuntimeError("orphaned_gitdir_index_lock")


def _drop_missing_worktree_registrations(
    repo_root: Path, task_branch: str, branch: str, paths: tuple[Path, ...], *, leased: bool,
) -> None:
    """Remove this task's registrations whose checkout vanished, one by one.

    Removal needs the exact path and a HEAD on the branch to be rebuilt. Without
    a lease to name the path, that branch alone identifies the task. Never a
    repository-wide prune: other vanished checkouts may hold the only copy of
    staged work or commits. Branch refs and commits are untouched.
    """
    exact = {path.resolve() for path in paths}
    for admin, target, head in _task_registrations(repo_root, task_branch, paths):
        if target is None or not _checkout_gone(target):
            continue
        on_branch = head == f"ref: refs/heads/{branch}"
        if target not in exact and (leased or not on_branch):
            continue
        if not on_branch:
            raise RuntimeError("orphaned_gitdir_wrong_branch")
        _check_orphaned_gitdir(repo_root, admin)
        if os.path.lexists(target):
            target.rmdir()
        _index_git(repo_root, "worktree", "remove", str(target))


def _branch_checked_out_in_root(repo_root: Path, branch: str) -> bool:
    for record in _git_worktree_records(repo_root):
        path_value = record.get("worktree")
        if not path_value:
            continue
        if Path(path_value).resolve() == repo_root.resolve():
            return _worktree_record_branch(record) == branch
    return False


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=repo_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def _resolve_direct_branch_ref(repo_root: Path, ref: str) -> str | None:
    """Resolve a direct (non-symbolic) commit ref to its lowercase hex SHA."""
    sym = subprocess.run(
        ["git", "symbolic-ref", "--quiet", ref],
        cwd=repo_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if sym.returncode != 1:
        return None
    direct = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if direct.returncode != 0 or commit.returncode != 0:
        return None
    sha = (direct.stdout or "").strip().lower()
    commit_sha = (commit.stdout or "").strip().lower()
    if sha != commit_sha or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return None
    return sha


def _resolve_trusted_remote_branch_ref(
    repo_root: Path, branch: str, base_sha: str,
) -> str | None:
    """Resolve refs/remotes/origin/<branch> only if direct and related to base_sha."""
    remote_ref = f"refs/remotes/origin/{branch}"
    remote_sha = _resolve_direct_branch_ref(repo_root, remote_ref)
    if remote_sha is None:
        return None
    related = subprocess.run(
        ["git", "merge-base", remote_sha, base_sha],
        cwd=repo_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return remote_sha if related.returncode == 0 else None


def _fetch_worker_base_ref(
    repo_root: Path,
    base_ref: str,
    *,
    timeout_seconds: float | None = None,
) -> tuple[bool, str | None]:
    """Refresh the exact remote-tracking ref used to lease worker worktrees.

    ``git fetch origin dev`` updates ``FETCH_HEAD`` but does not necessarily
    update ``refs/remotes/origin/dev`` when the checkout's configured fetch
    refspec tracks only another branch (the live command checkout tracked only
    ``master``).  Worktree creation and freshness checks consume the remote-
    tracking ref, so fetch it with an explicit source and destination.

    ``timeout_seconds`` is available to standalone callers.  The supervisor
    cycle invokes this function only during its pre-admission phase; dispatch
    itself never performs a recovery fetch while holding runtime admission.
    """

    normalized = str(base_ref or "").strip()
    if normalized.startswith("origin/"):
        branch = normalized[len("origin/") :]
        refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
    else:
        refspec = normalized
    if not refspec:
        return False, "missing_base_ref"

    try:
        proc = subprocess.run(
            ["git", "fetch", "origin", refspec, "--quiet"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return False, f"git fetch timed out after {timeout_seconds}s"
    if proc.returncode == 0:
        return True, None
    details = (proc.stderr or proc.stdout or "").strip()
    return False, details or "git fetch failed"


def _git_resolve_commit(repo_root: Path, ref: str) -> tuple[str | None, str | None]:
    """Resolve one ref to the immutable commit a worker can safely use."""

    proc = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    resolved = (proc.stdout or "").strip().lower()
    if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", resolved):
        return resolved, None
    detail = (proc.stderr or proc.stdout or "").strip()
    return None, detail or f"base_ref_unresolved:{ref}"


def resolve_worker_base_snapshot(
    config: dict[str, Any],
    repository_id: str,
    snapshot_cache: dict[str, dict[str, str]],
) -> tuple[dict[str, str] | None, str | None]:
    """Fetch a delivery repository once per cycle and pin its base commit.

    ``origin/<default_branch>`` is intentionally mutable.  A cycle shares one
    resolved commit across every launch for the same repository, while the
    durable worker lease records that exact SHA after a successful launch.
    Git I/O occurs from the existing reserved delivery phase, outside runtime
    admission locks; this cache is deliberately in-memory rather than a second
    runtime-state authority.
    """

    cached = snapshot_cache.get(repository_id)
    if cached is not None:
        error = cached.get("error")
        return (None, error) if error else (cached, None)

    try:
        source_root = worker_worktree_source_root(config, repository_id=repository_id)
        base_ref = worker_repository_base_ref(config, repository_id)
        validate_worker_repository_source(config, repository_id, source_root)
    except RuntimeError as exc:
        error = f"delivery_repository_invalid:{exc}"
        snapshot_cache[repository_id] = {"error": error}
        return None, error

    fetched, fetch_error = _fetch_worker_base_ref(
        source_root,
        base_ref,
        timeout_seconds=30,
    )
    if not fetched:
        error = f"base_fetch_failed:{fetch_error or 'git fetch failed'}"
        snapshot_cache[repository_id] = {"error": error}
        return None, error
    base_sha, resolve_error = _git_resolve_commit(source_root, base_ref)
    if base_sha is None:
        error = f"base_ref_unresolved:{resolve_error or base_ref}"
        snapshot_cache[repository_id] = {"error": error}
        return None, error

    snapshot = {
        "repository_id": repository_id,
        "source_root": str(source_root),
        "base_ref": base_ref,
        "base_sha": base_sha,
        "fetched_at": utc_now(),
    }
    snapshot_cache[repository_id] = snapshot
    return snapshot, None


def _quarantine_incomplete_worker_path(
    path: Path, *, repo_root: Path | None = None,
) -> Path | None:
    """Move an unregistered partial checkout aside so dispatch can recover.

    ``git worktree add`` can leave a populated directory without a ``.git``
    marker when checkout is interrupted (for example by ENOSPC).  These paths
    are not reusable worktrees, but refusing them forever wedges every later
    dispatch for the task.  Preserve the entire directory under the managed
    root and let the caller create a clean worktree at the canonical path.
    A failed removal can also leave a .git file after Git has removed its
    administrative directory. Accept that case only for this repository's
    missing worktree registration; preserve valid or foreign repositories.
    """
    if (
        not path.exists()
        or path.is_symlink()
        or not path.is_dir()
        or not any(path.iterdir())
    ):
        return None

    marker = path / ".git"
    if marker.is_symlink():
        return None
    if marker.exists():
        if repo_root is None or not marker.is_file():
            return None
        try:
            raw = marker.read_text(encoding="utf-8").strip()
            if not raw.startswith("gitdir: ") or "\n" in raw:
                return None
            admin = Path(raw[len("gitdir: "):])
            if not admin.is_absolute():
                admin = path / admin
            common = subprocess.run(
                ["git", "rev-parse", "--git-common-dir"], cwd=repo_root,
                capture_output=True, text=True, check=False,
            )
            if common.returncode or not common.stdout.strip():
                return None
            common_dir = Path(common.stdout.strip())
            if not common_dir.is_absolute():
                common_dir = repo_root / common_dir
            if (
                admin.parent.resolve() != (common_dir / "worktrees").resolve()
                or first_symlink_component(admin) is not None
            ):
                return None
            try:
                admin.lstat()
            except FileNotFoundError:
                pass
            else:
                return None
        except (OSError, ValueError):
            return None
        if _scan_process_paths_in_root(path):
            return None

    quarantine_root = path.parent / ".incomplete-worktree-quarantine"
    quarantine_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    quarantine_path = quarantine_root / f"{path.name}-{stamp}-{os.getpid()}"
    try:
        path.replace(quarantine_path)
    except OSError:
        return None
    try:
        (quarantine_path / "ORCHESTRATOR_QUARANTINE.txt").write_text(
            "Incomplete worker checkout preserved before automatic redispatch.\n"
            f"original_path={path}\n"
            f"quarantined_at={utc_now()}\n",
            encoding="utf-8",
        )
    except OSError:
        # The recovery must still unblock a fresh checkout when the original
        # interruption was ENOSPC and even the small marker cannot be written.
        pass
    return quarantine_path


def _create_worker_worktree(
    repo_root: Path,
    path: Path,
    branch: str,
    base_sha: str,
) -> tuple[bool, str | None, str | None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        if _quarantine_incomplete_worker_path(path, repo_root=repo_root) is None:
            return False, f"Worker worktree path already exists and is not empty: {path}", None

    remote_ref = f"refs/remotes/origin/{branch}"
    if _resolve_direct_branch_ref(repo_root, f"refs/heads/{branch}"):
        command = ["git", "worktree", "add", str(path), branch]
        origin = "existing_local_branch"
    elif _resolve_trusted_remote_branch_ref(repo_root, branch, base_sha):
        command = ["git", "worktree", "add", "-b", branch, str(path), remote_ref]
        origin = "existing_remote_branch"
    else:
        command = ["git", "worktree", "add", "-b", branch, str(path), base_sha]
        origin = "base_snapshot"

    proc = subprocess.run(
        command,
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        details = (proc.stderr or proc.stdout or "").strip()
        return False, f"Failed to create worker worktree {path} for {branch}: {details}", None
    return True, None, origin


_REUSABLE_DIRTY_PREFIXES = (
    ".orchestrator/reviews/",
)

_UNMERGED_PORCELAIN_STATUSES = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})


def _is_reusable_scratch_path(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path or ".." in path.split("/"):
        return False
    return path.startswith(_REUSABLE_DIRTY_PREFIXES)


def _parse_porcelain_z(raw_stdout: str | bytes) -> list[dict[str, str]]:
    """Parse ``git status --porcelain=v1 -z`` preserving both rename/copy paths."""
    text = os.fsdecode(raw_stdout) if isinstance(raw_stdout, (bytes, bytearray)) else raw_stdout
    parts = text.split("\0")
    entries: list[dict[str, str]] = []
    index = 0
    while index < len(parts):
        raw = parts[index]
        index += 1
        if not raw:
            continue
        if len(raw) < 4 or raw[2] != " ":
            raise RuntimeError("malformed_porcelain_z_record")
        status = raw[:2]
        path = raw[3:]
        if not path:
            raise RuntimeError("malformed_porcelain_z_path")
        entry: dict[str, str] = {"status": status, "path": path}
        if status[0] in {"R", "C"} or status[1] in {"R", "C"}:
            if index >= len(parts) or not parts[index]:
                raise RuntimeError("malformed_porcelain_z_rename_source")
            entry["orig_path"] = parts[index]
            index += 1
        entries.append(entry)
    return entries


def _git_porcelain_z_entries(worktree_path: Path) -> list[dict[str, str]]:
    """Read machine-readable NUL-delimited status entries; raise on git failure."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1")
    proc = subprocess.run(
        [
            "git", "status", "--porcelain=v1", "-z",
            "--untracked-files=all", "--ignore-submodules=none",
        ],
        cwd=worktree_path,
        env=env,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (os.fsdecode(proc.stderr).strip() or "no diagnostic").splitlines()[0][:240]
        raise RuntimeError(f"index_git_status_failed ({proc.returncode}): {detail}")
    return _parse_porcelain_z(proc.stdout)


def _classify_worktree_entries(entries: Sequence[Mapping[str, str]]) -> tuple[str, list[str]]:
    """Classify structured porcelain-v1 entries, checking both ends of renames/copies."""
    if not entries:
        return "clean", []
    involved: list[str] = []
    for entry in entries:
        status = str(entry.get("status") or "")
        if "U" in status or status in _UNMERGED_PORCELAIN_STATUSES:
            return "real", []
        path = entry.get("path")
        if not isinstance(path, str) or not _is_reusable_scratch_path(path):
            return "real", []
        involved.append(path)
        if "orig_path" in entry:
            orig_path = entry.get("orig_path")
            if not isinstance(orig_path, str) or not _is_reusable_scratch_path(orig_path):
                return "real", []
            involved.append(orig_path)
    return "scratch_only", sorted(set(involved))


def _classify_worktree_path_dirt(worktree_path: Path) -> tuple[str, list[str]]:
    """Classify dirtiness directly from a worktree using porcelain-v1 -z."""
    return _classify_worktree_entries(_git_porcelain_z_entries(worktree_path))


def _classify_worktree_dirt(porcelain_status: str) -> tuple[str, list[str]]:
    """Classify reused-worktree dirtiness from ``git status --porcelain`` output.

    Returns (classification, paths):
      'clean'        - no tracked/staged changes; paths is []
      'scratch_only' - every change (including both ends of renames/copies) is
                       orchestrator-managed scratch (see _REUSABLE_DIRTY_PREFIXES)
      'real'         - at least one change outside scratch -> must block dispatch
    """
    if "\0" in porcelain_status:
        try:
            return _classify_worktree_entries(_parse_porcelain_z(porcelain_status))
        except RuntimeError:
            return "real", []
    lines = [ln for ln in porcelain_status.splitlines() if ln.strip()]
    if not lines:
        return "clean", []
    paths: list[str] = []
    for ln in lines:
        status = ln[:2] if len(ln) >= 2 else ""
        if "U" in status or status in _UNMERGED_PORCELAIN_STATUSES:
            return "real", []
        body = ln[3:] if len(ln) > 3 else ln.strip()
        # Rename/copy lines render as "old -> new"; both sides must stay inside scratch.
        if (status and (status[0] in {"R", "C"} or status[1] in {"R", "C"})) or " -> " in body:
            sides = body.split(" -> ")
            if len(sides) != 2:
                return "real", []
            for raw_side in sides:
                side = raw_side.strip().strip('"')
                if not _is_reusable_scratch_path(side):
                    return "real", []
                paths.append(side)
        else:
            path = body.strip().strip('"')
            if not _is_reusable_scratch_path(path):
                return "real", []
            paths.append(path)
    return "scratch_only", sorted(set(paths))


def _restore_reusable_scratch(worktree_path: Path, paths: list[str]) -> None:
    """Restore orchestrator scratch paths to HEAD and drop untracked scratch."""
    for path in paths:
        if not _is_reusable_scratch_path(path):
            raise RuntimeError(f"unsafe_scratch_path: {path}")
    subprocess.run(
        ["git", "reset", "-q", "HEAD", "--", *_REUSABLE_DIRTY_PREFIXES],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )
    subprocess.run(
        ["git", "checkout", "-q", "HEAD", "--", *_REUSABLE_DIRTY_PREFIXES],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )
    subprocess.run(
        ["git", "clean", "-fdq", "--", *_REUSABLE_DIRTY_PREFIXES],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )


def _index_git(worktree: Path, *args: str, index: Path | None = None) -> str:
    """Keep git failures distinct from a successful probe that found WIP."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    # Paths are bytes: decoded so that any name survives the round trip.
    proc = subprocess.run(
        ["git", *args], cwd=worktree, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="surrogateescape", check=False,
    )
    if proc.returncode:
        detail = (proc.stderr.strip() or "no diagnostic").splitlines()[0][:240]
        command = args[2] if args[0] == "-c" else args[0]
        raise RuntimeError(f"index_git_{command}_failed ({proc.returncode}): {detail}")
    return proc.stdout


def _index_matches_parent(
    worktree_path: Path, parent: str, *, index: Path | None = None,
    regular_paths: list[str] | None = None,
) -> bool:
    # Include modes, stage and flags. A clean-looking diff alone misses
    # assume-unchanged, skip-worktree and intent-to-add entries.
    # --format quotes non-ASCII paths even with -z. Parse Git's raw records.
    tree = _index_git(worktree_path, "ls-tree", "-rz", parent)
    expected = []
    reg_paths: list[str] = []
    for entry in tree.split("\0")[:-1]:
        fields, path = entry.split("\t", 1)
        mode, _, oid = fields.split()
        expected.append(f"H {mode} {oid} 0\t{path}\0")
        if regular_paths is not None and mode in ("100644", "100755"):
            reg_paths.append(path)
    matched = _index_git(worktree_path, "ls-files", "-v", "--stage", "-z", index=index) == "".join(expected)
    if matched and regular_paths is not None:
        regular_paths[:] = reg_paths
    return matched


def _staged_index_split_paths_matching_head(worktree_path: Path, *, locked: bool = False) -> list[str]:
    """Repair reverse patches only. Breaking a lock needs full single-parent proof."""
    raw = ("--raw", "--no-abbrev", "--no-renames", "-z")
    changes = _index_git(worktree_path, "diff", "--cached", *raw).split("\0")[:-1]
    if not changes or len(changes) % 2:
        return []
    paths = changes[1::2]
    staged = set()
    blobs = {}
    for fields, path in zip(changes[::2], paths):
        _, mode, blob, oid, code = fields.split()
        if code not in {"M", "D"}:
            return []
        blobs[path] = blob
        staged.add((path, mode, oid))

    changed = _index_git(worktree_path, "ls-files", "-mz", "--others", "--exclude-standard")
    unrelated = set(changed.split("\0")[:-1]) - set(paths)
    if any(locked or not path.startswith(_REUSABLE_DIRTY_PREFIXES) for path in unrelated):
        raise RuntimeError("index_split_unrelated_wip")
    head, *parents = _index_git(worktree_path, "rev-list", "--parents", "-1", "HEAD").split()
    if locked and (len(parents) != 1 or not _index_matches_parent(worktree_path, parents[0])):
        return []
    for path, blob in blobs.items():
        candidate = worktree_path / path
        if first_symlink_component(candidate) is not None or not candidate.is_file():
            return []
        if blob != _index_git(worktree_path, "hash-object", "--no-filters", "--", path).strip():
            return []
    if locked:
        return paths

    # Check either merge parent before walking older history. Never discard
    # staged bytes seen only in the index, even if the working file matches HEAD.
    for parent in parents:
        if not _index_git(worktree_path, "diff", "--cached", "--name-only", parent, "--", *paths):
            return paths
    history = _index_git(
        worktree_path, "log", "--format=", "--full-history", "-m", *raw, head, "--", *paths,
    ).split("\0")[:-1]
    for fields, path in zip(history[::2], history[1::2]):
        mode, _, oid, _, _ = fields.split()
        staged.discard((path, mode.removeprefix(":"), oid))
    return [] if staged else paths


def _index_identity(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        or info.st_uid != os.geteuid() or first_symlink_component(path) is not None
    ):
        raise RuntimeError(f"index_unsafe_file: {path.name}")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)


def _process_is_exiting(process: Path) -> bool:
    """True only if every thread is gone or inside exit, so none can write.

    Linux denies access to the proc entries of a process that is exiting.
    """
    try:
        tasks = list((process / "task").iterdir())
    except (FileNotFoundError, ProcessLookupError):
        return True
    for task in tasks:
        try:
            fields = (task / "stat").read_bytes().rsplit(b")", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        # State, then PF_EXITING in the kernel flags.
        if fields[0] not in (b"Z", b"X") and not int(fields[6]) & 0x4:
            return False
    return True


def _capability_set(process: Path, name: str) -> int:
    for line in (process / "status").read_bytes().splitlines():
        key, _, value = line.partition(b":")
        if key == name.encode():
            return int(value, 16)
    raise PermissionError(errno.EACCES, f"no {name} in process status", str(process))


_GIT_SPACE_BYTES = b" \t\r\n"
_GIT_GLOBAL_OPTS_WITH_ARG = frozenset({
    "-C", "-c", "--config-env", "--git-dir", "--work-tree",
    "--namespace", "--super-prefix", "--attr-source",
})
_GIT_EXE_CANDIDATES = (
    "/usr/bin/git",
    "/usr/local/bin/git",
    "/usr/lib/git-core/git",
    "/usr/libexec/git-core/git",
)


def _is_git_executable_name(name: bytes) -> bool:
    return name == b"git" or name.startswith(b"git-")


def _known_git_exe_inodes() -> frozenset[tuple[int, int]]:
    inodes: set[tuple[int, int]] = set()
    which_git = shutil.which("git")
    candidates = (which_git, *_GIT_EXE_CANDIDATES) if which_git else _GIT_EXE_CANDIDATES
    for candidate in candidates:
        try:
            st = os.stat(candidate)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            inodes.add((st.st_dev, st.st_ino))
    return frozenset(inodes)


def _is_valid_head_file(head_path: str) -> bool:
    """True only if `head_path` looks like a valid Git HEAD file or symbolic ref symlink."""
    try:
        st = os.lstat(head_path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise _UnresolvedGitCandidateError(f"cannot lstat HEAD candidate: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        try:
            target = os.readlink(head_path)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as exc:
            raise _UnresolvedGitCandidateError(f"cannot readlink HEAD candidate: {exc}") from exc
        return bool(
            target
            and "\0" not in target
            and target.startswith("refs/")
            and ".." not in Path(target).parts
        )
    if not stat.S_ISREG(st.st_mode) or st.st_size < 5 or st.st_size > 4096:
        return False
    fd = -1
    try:
        fd = os.open(head_path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_size < 5 or fst.st_size > 4096:
            return False
        chunks: list[bytes] = []
        total = 0
        while total < 4097:
            chunk = os.read(fd, 4097 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > 4096:
            return False
        raw = b"".join(chunks)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise _UnresolvedGitCandidateError(f"cannot read HEAD candidate: {exc}") from exc
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
    try:
        if _parse_git_symref_target(raw) is not None:
            return True
    except RuntimeError:
        return False
    return _is_valid_git_oid_bytes(raw)


def _is_valid_gitdir_dir(path: str, *, require_bare_layout: bool = False) -> bool:
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise _UnresolvedGitCandidateError(f"cannot stat gitdir candidate: {exc}") from exc
    if not stat.S_ISDIR(st.st_mode):
        return False
    if not require_bare_layout:
        try:
            os.lstat(os.path.join(path, "HEAD"))
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as exc:
            raise _UnresolvedGitCandidateError(f"cannot lstat gitdir HEAD candidate: {exc}") from exc
        return True

    def _entry_mode(name: str) -> int | None:
        try:
            return os.lstat(os.path.join(path, name)).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            raise _UnresolvedGitCandidateError(f"cannot lstat gitdir entry {name}: {exc}") from exc

    objects_mode = _entry_mode("objects")
    refs_mode = _entry_mode("refs")
    is_bare_layout = (
        objects_mode is not None and stat.S_ISDIR(objects_mode)
        and refs_mode is not None and stat.S_ISDIR(refs_mode)
    )
    if not is_bare_layout:
        commondir_mode = _entry_mode("commondir")
        gitdir_mode = _entry_mode("gitdir")
        is_linked_layout = (
            commondir_mode is not None and stat.S_ISREG(commondir_mode)
            and gitdir_mode is not None and stat.S_ISREG(gitdir_mode)
        )
        if not is_linked_layout:
            return False
    return _is_valid_head_file(os.path.join(path, "HEAD"))


_GIT_STABLE_TIME_MARGIN_NS = 10_000_000
_SYMLINK_MAX_HOPS = 40


def _combine_change_ns(a: int | None, b: int | None) -> int | None:
    if a is None or b is None:
        return None
    return a if a >= b else b


def _stat_stably_predates(st: os.stat_result, cutoff_ns: int) -> bool:
    return (
        st.st_ctime_ns > 0
        and st.st_mtime_ns > 0
        and st.st_ctime_ns < cutoff_ns
        and st.st_mtime_ns < cutoff_ns
    )


def _process_stable_cutoff_ns(process: Path, *, tick_ns: int) -> int:
    """Upper-bound timestamp guaranteed to predate the process's kernel start time."""
    if tick_ns <= 0:
        raise _UnresolvedGitCandidateError("invalid kernel tick duration")
    try:
        stat_bytes = (process / "stat").read_bytes()
        fields = stat_bytes.rsplit(b")", 1)[1].split()
        starttime_ticks = int(fields[19])
        boot_now_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        real_now_ns = time.clock_gettime_ns(time.CLOCK_REALTIME)
    except (FileNotFoundError, ProcessLookupError):
        raise
    except (IndexError, ValueError, OSError) as exc:
        raise _UnresolvedGitCandidateError(f"cannot read process start time: {exc}") from exc
    start_boot_ns = starttime_ticks * tick_ns
    if starttime_ticks < 0 or start_boot_ns > boot_now_ns + tick_ns:
        raise _UnresolvedGitCandidateError("invalid process start time")
    elapsed_ns = boot_now_ns - start_boot_ns if boot_now_ns > start_boot_ns else 0
    start_floor_ns = real_now_ns - elapsed_ns
    cutoff_ns = start_floor_ns - max(_GIT_STABLE_TIME_MARGIN_NS, tick_ns)
    if cutoff_ns <= 0:
        raise _UnresolvedGitCandidateError("process stable cutoff unavailable")
    return cutoff_ns


def _path_symlink_max_change_ns(path: str) -> int | None:
    """Max (ctime_ns, mtime_ns) of every symlink traversed to resolve `path`, or None if missing."""
    if not path or not os.path.isabs(path):
        return None
    if "\0" in path or len(path) > 4096:
        raise _UnresolvedGitCandidateError("path invalid or too long")
    resolved = "/"
    remaining = path.split("/")
    max_change_ns = 0
    hops = 0
    while remaining:
        comp = remaining.pop(0)
        if not comp or comp == ".":
            continue
        if comp == "..":
            resolved = os.path.dirname(resolved)
            continue
        next_path = os.path.join(resolved, comp)
        try:
            st = os.lstat(next_path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            raise _UnresolvedGitCandidateError(f"cannot lstat path component: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            if st.st_ctime_ns <= 0 or st.st_mtime_ns <= 0:
                return None
            max_change_ns = max(max_change_ns, st.st_ctime_ns, st.st_mtime_ns)
            hops += 1
            if hops > _SYMLINK_MAX_HOPS:
                raise _UnresolvedGitCandidateError("symlink chain exceeded limit")
            try:
                link_target = os.readlink(next_path)
            except (FileNotFoundError, NotADirectoryError):
                return None
            except OSError as exc:
                raise _UnresolvedGitCandidateError(f"cannot readlink path component: {exc}") from exc
            if not link_target or "\0" in link_target:
                return None
            if os.path.isabs(link_target):
                resolved = "/"
            remaining = link_target.split("/") + remaining
        else:
            resolved = next_path
    return max_change_ns


def _is_stable_unrelated_dir(
    path: str, cutoff_ns: int, *, require_valid_gitdir: bool = False,
) -> bool:
    """True only if `path` exists as a dir whose symlinks and dir/parent predate `cutoff_ns`."""
    if require_valid_gitdir and not _is_valid_gitdir_dir(path):
        return False
    sym_ns = _path_symlink_max_change_ns(path)
    if sym_ns is None or sym_ns >= cutoff_ns:
        return False
    try:
        real_path = os.path.realpath(path)
        dir_st = os.lstat(real_path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise _UnresolvedGitCandidateError(f"cannot stat directory candidate: {exc}") from exc
    if not stat.S_ISDIR(dir_st.st_mode):
        return False
    if _stat_stably_predates(dir_st, cutoff_ns):
        return True
    parent = os.path.dirname(real_path)
    if parent and parent != real_path:
        try:
            parent_st = os.lstat(parent)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError as exc:
            raise _UnresolvedGitCandidateError(f"cannot stat parent directory candidate: {exc}") from exc
        return _stat_stably_predates(parent_st, cutoff_ns)
    return False


def _extract_cmdline_path_candidates(
    args: Sequence[str], *, cwd: str | None = None, is_git_proc: bool = False,
) -> tuple[
    list[tuple[str, bool]],
    list[tuple[str, str | None]],
    list[tuple[str, str | None]],
    str | None,
    str | None,
]:
    """Extract (path, explicit) candidates, raw gitdir/worktree items, effective and abs bases."""
    effective_base = cwd if (cwd and os.path.isabs(cwd)) else None
    abs_base: str | None = None
    raw_items: list[tuple[str, bool, str | None]] = []
    raw_gitdir_items: list[tuple[str, str | None]] = []
    raw_worktree_items: list[tuple[str, str | None]] = []
    expect_path = False
    expect_base = False
    expect_gitdir = False
    expect_worktree = False
    expect_other_opt_val = False
    in_global_opts = True
    after_ddash = False

    def advance_base(raw_base: str) -> None:
        nonlocal effective_base, abs_base
        if not raw_base:
            return
        if os.path.isabs(raw_base):
            effective_base = raw_base
            abs_base = raw_base
        else:
            if effective_base is not None:
                effective_base = os.path.join(effective_base, raw_base)
            if abs_base is not None:
                abs_base = os.path.join(abs_base, raw_base)

    start_index = 1 if is_git_proc else 0
    if is_git_proc and args:
        raw_items.append((args[0], False, effective_base))

    for arg in args[start_index:]:
        if not after_ddash and expect_other_opt_val:
            raw_items.append((arg, False, effective_base))
            expect_other_opt_val = False
            continue
        if not after_ddash and expect_path:
            base_before = effective_base
            raw_items.append((arg, True, base_before))
            if expect_gitdir:
                raw_gitdir_items.append((arg, base_before))
            if expect_worktree:
                raw_worktree_items.append((arg, base_before))
            if expect_base:
                advance_base(arg)
            expect_path = False
            expect_base = False
            expect_gitdir = False
            expect_worktree = False
            continue
        if not after_ddash and arg == "--":
            after_ddash = True
            in_global_opts = False
            continue
        if not after_ddash and in_global_opts:
            if is_git_proc and (not arg.startswith("-") or arg == "-"):
                in_global_opts = False
                raw_items.append((arg, False, effective_base))
                continue
            if arg.startswith("--git-dir="):
                value = arg[len("--git-dir="):]
                raw_items.append((value, True, effective_base))
                if is_git_proc:
                    raw_gitdir_items.append((value, effective_base))
                continue
            if arg.startswith("--work-tree="):
                value = arg[len("--work-tree="):]
                raw_items.append((value, True, effective_base))
                if is_git_proc:
                    raw_worktree_items.append((value, effective_base))
                continue
            if arg == "--git-dir":
                expect_path = True
                expect_gitdir = is_git_proc
                continue
            if arg == "--work-tree":
                expect_path = True
                expect_worktree = is_git_proc
                continue
            if arg.startswith("-C") and len(arg) > 2:
                value = arg[2:]
                raw_items.append((value, True, effective_base))
                advance_base(value)
                continue
            if arg == "-C":
                expect_path = True
                expect_base = True
                continue
            if is_git_proc and arg in _GIT_GLOBAL_OPTS_WITH_ARG:
                expect_other_opt_val = True
                continue
        raw_items.append((arg, False, effective_base))

    def resolve_one(raw: str, base_for_item: str | None) -> tuple[str, ...]:
        if not raw:
            return ()
        if os.path.isabs(raw):
            return (raw,)
        resolved: list[str] = []
        seen_bases: list[str] = []
        for base in (base_for_item, effective_base, cwd):
            if base and os.path.isabs(base) and base not in seen_bases:
                seen_bases.append(base)
                resolved.append(os.path.join(base, raw))
        return tuple(resolved)

    candidates: list[tuple[str, bool]] = []
    for raw, explicit, base_for_item in raw_items:
        for resolved in resolve_one(raw, base_for_item):
            candidates.append((resolved, explicit))
    return candidates, raw_gitdir_items, raw_worktree_items, effective_base, abs_base


_SCAN_PROCESS_USERS_MAX_PASSES = 8
_SCAN_PROC_EXITING = object()
_GITFILE_MAX_BYTES = 1 << 20
_GITFILE_MAX_HOPS = 4
_GIT_DISCOVERY_MAX_DEPTH = 128


class _UnresolvedGitCandidateError(RuntimeError):
    """Raised when a Git pointer or discovery candidate cannot be resolved within bounds."""


def _parse_gitfile_target_bytes(raw: bytes) -> bytes | None:
    """Parse Git 2.43 gitfile contents (`gitdir: <path>`), preserving raw path bytes."""
    if not raw.startswith(b"gitdir: "):
        return None
    target_bytes = raw[len(b"gitdir: "):].rstrip(b"\r\n")
    if b"\0" in target_bytes:
        target_bytes = target_bytes.split(b"\0", 1)[0]
    return target_bytes or None


def _read_gitfile_hop(
    current: str,
    seen_inodes: set[tuple[int, int]],
    *,
    hop: int,
    strict: bool,
) -> tuple[str | None, int | None]:
    """Read one Git pointer hop non-blockingly, returning (raw_target, hop_change_ns)."""
    if not current or not os.path.isabs(current):
        return None, None
    if "\0" in current or len(current) > 4096:
        if strict:
            raise _UnresolvedGitCandidateError("gitfile candidate path invalid or too long")
        return None, None
    try:
        st_pre = os.stat(current)
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except OSError as exc:
        if strict:
            raise _UnresolvedGitCandidateError(f"cannot stat gitfile candidate: {exc}") from exc
        return None, None
    if not stat.S_ISREG(st_pre.st_mode) or st_pre.st_size < 9:
        return None, None
    fd = -1
    try:
        fd = os.open(current, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size < 9:
            return None, None
        inode_key = (st.st_dev, st.st_ino)
        if inode_key in seen_inodes:
            if strict:
                raise _UnresolvedGitCandidateError("gitfile cycle")
            return None, None
        header_chunks: list[bytes] = []
        header_total = 0
        while header_total < 8:
            chunk = os.read(fd, 8 - header_total)
            if not chunk:
                break
            header_chunks.append(chunk)
            header_total += len(chunk)
        header = b"".join(header_chunks)
        if header != b"gitdir: ":
            return None, None
        if hop >= _GITFILE_MAX_HOPS:
            raise _UnresolvedGitCandidateError(
                f"gitfile chain exceeded {_GITFILE_MAX_HOPS} hops"
            )
        if st.st_size > _GITFILE_MAX_BYTES:
            raise _UnresolvedGitCandidateError(
                f"gitfile exceeds {_GITFILE_MAX_BYTES} bytes ({st.st_size} bytes)"
            )
        cur_sym_ns = _path_symlink_max_change_ns(current) if strict else None
        file_ns = (
            max(st.st_ctime_ns, st.st_mtime_ns)
            if strict and st.st_ctime_ns > 0 and st.st_mtime_ns > 0
            else None
        )
        hop_ns = _combine_change_ns(cur_sym_ns, file_ns) if strict else None
        seen_inodes.add(inode_key)
        chunks: list[bytes] = [header]
        total = header_total
        limit = _GITFILE_MAX_BYTES + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _GITFILE_MAX_BYTES:
            raise _UnresolvedGitCandidateError(
                f"gitfile grew beyond {_GITFILE_MAX_BYTES} bytes"
            )
        raw = b"".join(chunks)
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except _UnresolvedGitCandidateError:
        if strict:
            raise
        return None, None
    except OSError as exc:
        if strict:
            raise _UnresolvedGitCandidateError(f"cannot read gitfile candidate: {exc}") from exc
        return None, None
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
    target_bytes = _parse_gitfile_target_bytes(raw)
    if target_bytes is None:
        return None, None
    return os.fsdecode(target_bytes), hop_ns


def _resolve_gitfile_targets_stamped(
    path: str,
    *,
    cache: dict[str, tuple[str | None, tuple[str, ...], int | None]] | None = None,
) -> tuple[str | None, tuple[str, ...], int | None]:
    """Resolve a Git pointer chain into (auth_target, ref_targets, auth_change_ns).

    Git resolves relative `gitdir:` targets against the logical path's dirname;
    realpath-dirname alternatives are retained only in `ref_targets` to refuse
    matching targets and never participate in `auth_target` or `auth_change_ns`.
    """
    if not path or not os.path.isabs(path):
        return None, (), 0
    if "\0" in path or len(path) > 4096:
        raise _UnresolvedGitCandidateError("gitfile path invalid or too long")
    if cache is not None and path in cache:
        return cache[path]

    ref_targets: list[str] = []
    seen_refs: set[str] = set()
    seen_auth_inodes: set[tuple[int, int]] = set()
    spec_queue: list[tuple[str, int]] = []
    auth_target: str | None = None
    auth_change_ns: int | None = 0

    def record_ref(cand: str) -> None:
        if cand and cand not in seen_refs:
            seen_refs.add(cand)
            ref_targets.append(cand)

    current = path
    hop = 0
    while True:
        target, hop_ns = _read_gitfile_hop(current, seen_auth_inodes, hop=hop, strict=True)
        if target is None:
            break
        auth_change_ns = _combine_change_ns(auth_change_ns, hop_ns)
        if os.path.isabs(target):
            next_auth = target
        else:
            logical_dir = os.path.dirname(current)
            next_auth = os.path.join(logical_dir, target) if logical_dir else ""
            with suppress(OSError):
                real_dir = os.path.dirname(os.path.realpath(current))
                if real_dir and real_dir != logical_dir:
                    spec_cand = os.path.join(real_dir, target)
                    record_ref(spec_cand)
                    spec_queue.append((spec_cand, hop + 1))
        if not next_auth:
            auth_target = None
            break
        record_ref(next_auth)
        auth_target = next_auth
        current = next_auth
        hop += 1

    if spec_queue:
        seen_spec_inodes = set(seen_auth_inodes)
        while spec_queue:
            spec_path, spec_hop = spec_queue.pop(0)
            target, _ = _read_gitfile_hop(
                spec_path, seen_spec_inodes, hop=spec_hop, strict=False,
            )
            if target is None:
                continue
            if os.path.isabs(target):
                spec_next = [target]
            else:
                spec_next = []
                logical_dir = os.path.dirname(spec_path)
                if logical_dir:
                    spec_next.append(os.path.join(logical_dir, target))
                with suppress(OSError):
                    real_dir = os.path.dirname(os.path.realpath(spec_path))
                    if real_dir and real_dir != logical_dir:
                        spec_next.append(os.path.join(real_dir, target))
            for cand in spec_next:
                if cand not in seen_refs:
                    record_ref(cand)
                    spec_queue.append((cand, spec_hop + 1))

    resolved = (auth_target, tuple(ref_targets), auth_change_ns)
    if cache is not None:
        cache[path] = resolved
    return resolved


def _resolve_gitfile_targets(
    path: str,
    *,
    cache: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    """Safely resolve a Git pointer file (`gitdir: ...`) without blocking or loops."""
    del cache
    return _resolve_gitfile_targets_stamped(path)[1]


def _discover_git_dotgit_targets_stamped(
    start_dir: str,
    *,
    dir_cache: dict[str, tuple[str | None, tuple[str, ...], int | None]] | None = None,
    gitfile_cache: dict[str, tuple[str | None, tuple[str, ...], int | None]] | None = None,
) -> tuple[str | None, tuple[str, ...], int | None]:
    """Discover `.git` or bare gitdir upward as (auth_target, ref_targets, auth_change_ns)."""
    if not start_dir or not os.path.isabs(start_dir):
        return None, (), 0
    if "\0" in start_dir or len(start_dir) > 4096:
        raise _UnresolvedGitCandidateError("git discovery start_dir invalid or too long")
    start_sym_ns = _path_symlink_max_change_ns(start_dir)
    try:
        cur = os.path.realpath(start_dir)
    except OSError as exc:
        raise _UnresolvedGitCandidateError(f"cannot resolve git discovery start_dir: {exc}") from exc
    visited_steps: list[tuple[str, int | None]] = []
    auth_target: str | None = None
    ref_targets: tuple[str, ...] = ()
    acc_ns: int | None = 0
    completed = False

    def _dir_change_ns(path: str) -> int | None:
        try:
            st_d = os.lstat(path)
        except OSError as exc:
            raise _UnresolvedGitCandidateError(f"cannot lstat skipped discovery dir: {exc}") from exc
        if st_d.st_ctime_ns <= 0 or st_d.st_mtime_ns <= 0:
            return None
        return max(st_d.st_ctime_ns, st_d.st_mtime_ns)

    for _ in range(_GIT_DISCOVERY_MAX_DEPTH):
        if dir_cache is not None and cur in dir_cache:
            auth_target, ref_targets, acc_ns = dir_cache[cur]
            completed = True
            break
        dot_git = os.path.join(cur, ".git")
        extra_ns: int | None = 0
        try:
            st = os.lstat(dot_git)
        except FileNotFoundError:
            pass
        except NotADirectoryError:
            visited_steps.append((cur, None))
            parent = os.path.dirname(cur)
            if parent == cur:
                completed = True
                break
            cur = parent
            continue
        except OSError as exc:
            raise _UnresolvedGitCandidateError(f"cannot lstat git discovery candidate: {exc}") from exc
        else:
            if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                dot_sym_ns = _path_symlink_max_change_ns(dot_git)
                gf_auth, gf_refs, gf_ns = _resolve_gitfile_targets_stamped(
                    dot_git, cache=gitfile_cache,
                )
                ref_targets = (dot_git, *gf_refs)
                if gf_auth is not None:
                    auth_target = gf_auth
                    acc_ns = _combine_change_ns(dot_sym_ns, gf_ns)
                else:
                    auth_target = dot_git
                    acc_ns = dot_sym_ns
                visited_steps.append((cur, 0))
                completed = True
                break
            if stat.S_ISDIR(st.st_mode):
                if _is_valid_gitdir_dir(dot_git):
                    auth_target = dot_git
                    ref_targets = (dot_git,)
                    acc_ns = 0
                    visited_steps.append((cur, 0))
                    completed = True
                    break
                extra_ns = (
                    max(st.st_ctime_ns, st.st_mtime_ns)
                    if st.st_ctime_ns > 0 and st.st_mtime_ns > 0
                    else None
                )
            else:
                # Non-regular, non-symlink, non-directory (FIFO/socket/device): never open it.
                auth_target = None
                ref_targets = (dot_git,)
                acc_ns = None
                visited_steps.append((cur, 0))
                completed = True
                break
        if _is_valid_gitdir_dir(cur, require_bare_layout=True):
            auth_target = cur
            ref_targets = (cur,)
            acc_ns = _combine_change_ns(_dir_change_ns(cur), extra_ns)
            visited_steps.append((cur, 0))
            completed = True
            break
        visited_steps.append((cur, _combine_change_ns(_dir_change_ns(cur), extra_ns)))
        parent = os.path.dirname(cur)
        if parent == cur:
            completed = True
            break
        cur = parent
    if not completed:
        raise _UnresolvedGitCandidateError(
            f"git discovery exceeded {_GIT_DISCOVERY_MAX_DEPTH} levels"
        )
    if dir_cache is not None:
        for d, step_ns in reversed(visited_steps):
            acc_ns = _combine_change_ns(acc_ns, step_ns)
            dir_cache[d] = (auth_target, ref_targets, acc_ns)
    else:
        for _, step_ns in reversed(visited_steps):
            acc_ns = _combine_change_ns(acc_ns, step_ns)
    return auth_target, ref_targets, _combine_change_ns(acc_ns, start_sym_ns)


def _discover_git_dotgit_targets(
    start_dir: str,
    *,
    dir_cache: dict[str, tuple[str, ...]] | None = None,
    gitfile_cache: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    """Discover `.git` upward from start_dir and resolve pointer files without blocking."""
    del dir_cache, gitfile_cache
    return _discover_git_dotgit_targets_stamped(start_dir)[1]


def _scan_process_users(
    roots: tuple[str, ...], *, prefix: str, lock_stat: os.stat_result | None = None,
) -> bool:
    """Refuse visible users of roots; return True if some process is unreadable.

    A vanished process is absent. One that cannot be inspected is unknown: it
    is returned as hidden only when it is a bystander candidate that is
    non-dumpable or holds capabilities we lack,
    and the caller must then exclude its open files with kernel leases.
    Re-scans boundedly until no new or cmdline-changed same-UID process appears
    between enumeration and inspection.
    """
    resolved_roots = tuple(
        dict.fromkeys(
            path
            for root in roots
            for path in (os.path.normpath(root), os.path.realpath(root))
        )
    )
    euid = os.geteuid()
    own_pid = str(os.getpid())

    def refers(
        value: str,
        *,
        resolve_symlinks: bool = False,
        real_bases: dict[str, str] | None = None,
        known_bases: tuple[str, ...] = (),
        strip_proc_deleted: bool = False,
    ) -> bool:
        if not value:
            return False
        raw_values = [value]
        if strip_proc_deleted and value.endswith(" (deleted)"):
            stripped = value.removesuffix(" (deleted)")
            if stripped:
                raw_values.append(stripped)
        candidates: list[str] = []
        for raw_val in raw_values:
            if raw_val not in candidates:
                candidates.append(raw_val)
            if os.path.isabs(raw_val):
                norm = os.path.normpath(raw_val)
                if norm not in candidates:
                    candidates.append(norm)
                if (
                    resolve_symlinks
                    and "\0" not in raw_val
                    and len(raw_val) <= 4096
                ):
                    with suppress(OSError):
                        real: str | None = None
                        if real_bases is not None and known_bases:
                            for base in known_bases:
                                prefix_slash = base if base.endswith("/") else base + "/"
                                if raw_val.startswith(prefix_slash):
                                    tail = raw_val[len(prefix_slash):]
                                    if tail and "/" not in tail and tail not in (".", ".."):
                                        real_base = real_bases.get(base)
                                        if real_base is None:
                                            real_base = os.path.realpath(base)
                                            real_bases[base] = real_base
                                        real_cand = os.path.join(real_base, tail)
                                        try:
                                            st = os.lstat(real_cand)
                                        except FileNotFoundError:
                                            real = real_cand
                                        else:
                                            real = (
                                                os.path.realpath(real_cand)
                                                if stat.S_ISLNK(st.st_mode)
                                                else real_cand
                                            )
                                        break
                        if real is None:
                            real = os.path.realpath(raw_val)
                        if real not in candidates:
                            candidates.append(real)
        return any(
            cand == root or cand.startswith(root + "/")
            for cand in candidates
            for root in resolved_roots
        )

    def inspect_fds(process: Path) -> None:
        fd_dir = os.path.join(str(process), "fd")
        for name in os.listdir(fd_dir):
            fd_path = os.path.join(fd_dir, name)
            try:
                if refers(os.readlink(fd_path), strip_proc_deleted=True) or (
                    lock_stat is not None and os.path.samestat(os.stat(fd_path), lock_stat)
                ):
                    raise RuntimeError(f"{prefix}_in_use: pid {process.name}")
            except FileNotFoundError:
                continue  # descriptor closed

    proc = Path("/proc")
    hidden = False
    scanned: dict[str, tuple[int, int, int, Any]] = {}
    known_git_inodes = _known_git_exe_inodes()
    clk_tck = os.sysconf("SC_CLK_TCK")
    if clk_tck <= 0:
        raise RuntimeError(f"{prefix}_process_view_unknown: invalid SC_CLK_TCK")
    tick_ns = 1_000_000_000 // clk_tck
    try:
        if (proc / "self").resolve(strict=True).name != own_pid:
            raise RuntimeError(f"{prefix}_process_view_unknown")
        for pass_idx in range(_SCAN_PROCESS_USERS_MAX_PASSES):
            gitfile_cache: dict[str, tuple[str | None, tuple[str, ...], int | None]] = {}
            dotgit_cache: dict[str, tuple[str | None, tuple[str, ...], int | None]] = {}

            current_entries = [
                process for process in proc.iterdir() if process.name.isdigit()
            ]
            live_pids = {process.name for process in current_entries}
            for gone in list(scanned):
                if gone not in live_pids:
                    del scanned[gone]

            pending: list[tuple[Path, tuple[int, int, int, bytes], bytes]] = []
            for process in current_entries:
                pid_name = process.name
                if pid_name == own_pid:
                    continue
                pstat = None
                try:
                    pstat = process.stat()
                    if pstat.st_uid != euid:
                        scanned[pid_name] = (pstat.st_uid, pstat.st_ino, pstat.st_ctime_ns, None)
                        continue
                    exiting_id = (pstat.st_uid, pstat.st_ino, pstat.st_ctime_ns, _SCAN_PROC_EXITING)
                    if scanned.get(pid_name) == exiting_id:
                        continue
                    raw_cmdline = (process / "cmdline").read_bytes()
                    identity = (pstat.st_uid, pstat.st_ino, pstat.st_ctime_ns, raw_cmdline)
                    if scanned.get(pid_name) == identity:
                        continue
                    pending.append((process, identity, raw_cmdline))
                except (ProcessLookupError, FileNotFoundError):
                    if pstat is not None and _process_is_exiting(process):
                        scanned[pid_name] = (pstat.st_uid, pstat.st_ino, pstat.st_ctime_ns, _SCAN_PROC_EXITING)
                    else:
                        scanned.pop(pid_name, None)
                    continue
                except PermissionError:
                    if not _process_is_exiting(process):
                        raise
                    if pstat is not None:
                        scanned[pid_name] = (pstat.st_uid, pstat.st_ino, pstat.st_ctime_ns, _SCAN_PROC_EXITING)

            if pass_idx > 0 and not pending:
                if lock_stat is not None:
                    inspect_fds(proc / own_pid)
                break

            if lock_stat is not None:
                inspect_fds(proc / own_pid)

            for process, identity, raw_cmdline in pending:
                pid_name = process.name
                try:
                    if raw_cmdline.endswith(b"\0"):
                        args = raw_cmdline[:-1].split(b"\0")
                    elif raw_cmdline:
                        args = raw_cmdline.split(b"\0")
                    else:
                        args = []
                    decoded_args = [os.fsdecode(arg) for arg in args]
                    argv0_base = os.path.basename(args[0]) if args else b""
                    comm = (process / "comm").read_bytes().strip()
                    is_git_proc = _is_git_executable_name(argv0_base) or _is_git_executable_name(comm)
                    exe_denied_exc: PermissionError | None = None
                    exe_missing = False
                    if not is_git_proc:
                        exe_path = process / "exe"
                        try:
                            exe_link = os.readlink(exe_path)
                        except PermissionError as denied:
                            exe_denied_exc = denied
                        except (FileNotFoundError, ProcessLookupError):
                            exe_missing = True
                        else:
                            clean_exe = exe_link.removesuffix(" (deleted)")
                            is_git_proc = _is_git_executable_name(
                                os.path.basename(os.fsencode(clean_exe))
                            )
                            if not is_git_proc and known_git_inodes:
                                with suppress(OSError):
                                    exe_stat = os.stat(exe_path)
                                    is_git_proc = (
                                        (exe_stat.st_dev, exe_stat.st_ino) in known_git_inodes
                                    )
                    try:
                        cwd = os.readlink(process / "cwd")
                    except PermissionError as denied:
                        # Check absolute cmdline refs first so explicit users still report in_use.
                        abs_candidates, abs_gitdir_items, abs_worktree_items, _, _ = (
                            _extract_cmdline_path_candidates(decoded_args, is_git_proc=is_git_proc)
                        )
                        for cand, explicit in abs_candidates:
                            if refers(cand, resolve_symlinks=explicit or "/" in cand):
                                raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")
                        if is_git_proc:
                            for is_gitdir, items in (
                                (True, abs_gitdir_items),
                                (False, abs_worktree_items),
                            ):
                                for raw_val, _base in items:
                                    if not os.path.isabs(raw_val):
                                        continue
                                    if refers(raw_val, resolve_symlinks=True):
                                        raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")
                                    if is_gitdir:
                                        with suppress(_UnresolvedGitCandidateError):
                                            if any(
                                                refers(target, resolve_symlinks=True)
                                                for target in _resolve_gitfile_targets_stamped(
                                                    raw_val, cache=gitfile_cache,
                                                )[1]
                                            ):
                                                raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")
                        # Linux denies this for non-dumpable tasks (the link
                        # turns root-owned) and for tasks holding capabilities
                        # we lack. A generic EACCES isn't either proof.
                        # Git can close a lock before committing it by rename.
                        names = (argv0_base, comm)
                        link_uid = (process / "cwd").lstat().st_uid
                        permitted = _capability_set(process, "CapPrm")
                        held = _capability_set(proc / "self", "CapEff")
                        # CAP_SYS_PTRACE (bit 19) would override the subset rule.
                        lacks = bool(permitted & ~held) and not held & (1 << 19)
                        if (
                            (link_uid == euid and not lacks)
                            or is_git_proc
                            or any(not name for name in names)
                            or any(os.fsencode(root) in arg for root in roots for arg in args)
                        ):
                            raise PermissionError(
                                denied.errno,
                                f"{denied.strerror} (comm {comm!r}, link uid {link_uid}, "
                                f"CapPrm {permitted:x}, own CapEff {held:x})",
                                denied.filename,
                            ) from denied
                        hidden = True
                        scanned[pid_name] = identity
                        continue
                    if exe_denied_exc is not None:
                        raise exe_denied_exc
                    if refers(cwd, resolve_symlinks=True, strip_proc_deleted=True):
                        raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")
                    cwd_deleted = False
                    clean_cwd = cwd
                    if cwd.endswith(" (deleted)"):
                        try:
                            os.lstat(cwd)
                        except (FileNotFoundError, NotADirectoryError):
                            cwd_deleted = True
                            clean_cwd = cwd.removesuffix(" (deleted)")
                        except OSError:
                            pass
                    cmd_candidates, raw_gitdir_items, raw_worktree_items, effective_base, abs_base = (
                        _extract_cmdline_path_candidates(
                            decoded_args, cwd=clean_cwd, is_git_proc=is_git_proc,
                        )
                    )
                    env_bases = tuple(
                        dict.fromkeys(
                            base
                            for base in (effective_base, clean_cwd)
                            if base and os.path.isabs(base)
                        )
                    )
                    real_bases: dict[str, str] = {}
                    for cand, explicit in cmd_candidates:
                        if refers(
                            cand,
                            resolve_symlinks=explicit or "/" in cand,
                            real_bases=real_bases,
                            known_bases=env_bases,
                        ):
                            raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")

                    stable_cutoff_ns: int | None = None
                    authoritative_base: str | None = None
                    if is_git_proc:
                        stable_cutoff_ns = _process_stable_cutoff_ns(process, tick_ns=tick_ns)
                        if not cwd_deleted and clean_cwd and os.path.isabs(clean_cwd):
                            if abs_base is not None:
                                abs_sym_ns = _path_symlink_max_change_ns(abs_base)
                                if (
                                    abs_sym_ns is not None
                                    and abs_sym_ns < stable_cutoff_ns
                                    and os.path.realpath(clean_cwd) == os.path.realpath(abs_base)
                                ):
                                    authoritative_base = clean_cwd
                            else:
                                authoritative_base = clean_cwd

                    def resolve_target(
                        raw: str, base_for_item: str | None = None,
                    ) -> tuple[str | None, tuple[str, ...]]:
                        if not raw:
                            return None, ()
                        if os.path.isabs(raw):
                            return raw, (raw,)
                        auth = (
                            os.path.join(authoritative_base, raw)
                            if authoritative_base
                            else None
                        )
                        all_cands = tuple(
                            dict.fromkeys(
                                os.path.join(base, raw)
                                for base in (authoritative_base, base_for_item, effective_base, clean_cwd)
                                if base and os.path.isabs(base)
                            )
                        )
                        return auth, all_cands

                    def classify_gitdir_candidate(cand: str, *, cutoff_ns: int | None) -> str:
                        if refers(
                            cand,
                            resolve_symlinks=True,
                            real_bases=real_bases,
                            known_bases=env_bases,
                        ):
                            return "in_use"
                        if not cand or not os.path.isabs(cand):
                            return "unresolved"
                        if "\0" in cand or len(cand) > 4096:
                            raise _UnresolvedGitCandidateError("gitdir candidate path invalid or too long")
                        try:
                            st = os.stat(cand)
                        except (FileNotFoundError, NotADirectoryError):
                            return "unresolved"
                        except OSError as exc:
                            raise _UnresolvedGitCandidateError(
                                f"cannot stat gitdir candidate: {exc}"
                            ) from exc
                        if stat.S_ISDIR(st.st_mode):
                            if not _is_valid_gitdir_dir(cand):
                                return "unresolved"
                            if cutoff_ns is None:
                                return "unrelated"
                            return (
                                "unrelated"
                                if _is_stable_unrelated_dir(cand, cutoff_ns, require_valid_gitdir=False)
                                else "unresolved"
                            )
                        if stat.S_ISREG(st.st_mode):
                            auth_target, ref_targets, gf_ns = _resolve_gitfile_targets_stamped(
                                cand, cache=gitfile_cache,
                            )
                            if any(refers(t, resolve_symlinks=True) for t in ref_targets):
                                return "in_use"
                            if auth_target is None:
                                return "unresolved"
                            if cutoff_ns is not None and (gf_ns is None or gf_ns >= cutoff_ns):
                                return "unresolved"
                            is_valid_auth = (
                                _is_stable_unrelated_dir(
                                    auth_target, cutoff_ns, require_valid_gitdir=True,
                                )
                                if cutoff_ns is not None
                                else _is_valid_gitdir_dir(auth_target)
                            )
                            return "unrelated" if is_valid_auth else "unresolved"
                        return "unresolved"

                    def check_gitdir_target(
                        raw: str,
                        base_for_item: str | None,
                        *,
                        require_resolved: bool,
                        label: str,
                    ) -> None:
                        auth, all_cands = resolve_target(raw, base_for_item)
                        for cand in all_cands:
                            if classify_gitdir_candidate(cand, cutoff_ns=None) == "in_use":
                                raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")
                        if require_resolved:
                            assert stable_cutoff_ns is not None
                            if (
                                auth is None
                                or classify_gitdir_candidate(auth, cutoff_ns=stable_cutoff_ns) != "unrelated"
                            ):
                                raise _UnresolvedGitCandidateError(
                                    f"unresolved active git {label} target"
                                )

                    def check_existing_path_target(
                        raw: str,
                        base_for_item: str | None,
                        *,
                        require_resolved: bool,
                        expect_dir: bool,
                        label: str,
                    ) -> None:
                        auth, all_cands = resolve_target(raw, base_for_item)
                        for cand in all_cands:
                            if refers(
                                cand,
                                resolve_symlinks=True,
                                real_bases=real_bases,
                                known_bases=env_bases,
                            ):
                                raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")
                        if not require_resolved:
                            return
                        assert stable_cutoff_ns is not None
                        if auth is None or not os.path.isabs(auth):
                            raise _UnresolvedGitCandidateError(
                                f"unresolved active git {label} target"
                            )
                        if expect_dir:
                            if not _is_stable_unrelated_dir(
                                auth, stable_cutoff_ns, require_valid_gitdir=False,
                            ):
                                raise _UnresolvedGitCandidateError(
                                    f"unresolved active git {label} target"
                                )
                            return
                        if "\0" in auth or len(auth) > 4096:
                            raise _UnresolvedGitCandidateError(
                                f"git {label} candidate path invalid or too long"
                            )
                        try:
                            st = os.stat(auth)
                        except (FileNotFoundError, NotADirectoryError):
                            raise _UnresolvedGitCandidateError(
                                f"unresolved active git {label} target"
                            )
                        except OSError as exc:
                            raise _UnresolvedGitCandidateError(
                                f"cannot stat git {label} candidate: {exc}"
                            ) from exc
                        sym_ns = _path_symlink_max_change_ns(auth)
                        if (
                            not stat.S_ISREG(st.st_mode)
                            or sym_ns is None
                            or sym_ns >= stable_cutoff_ns
                        ):
                            raise _UnresolvedGitCandidateError(
                                f"unresolved active git {label} target"
                            )

                    env_git_dir = ""
                    env_work_tree = ""
                    env_index_file = ""
                    for entry in (process / "environ").read_bytes().split(b"\0"):
                        key, sep, value = entry.partition(b"=")
                        if not sep or not value:
                            continue
                        if key == b"GIT_DIR":
                            env_git_dir = os.fsdecode(value)
                        elif key == b"GIT_WORK_TREE":
                            env_work_tree = os.fsdecode(value)
                        elif key == b"GIT_INDEX_FILE":
                            env_index_file = os.fsdecode(value)

                    for raw_val, base_for_item in raw_gitdir_items:
                        check_gitdir_target(
                            raw_val, base_for_item, require_resolved=is_git_proc, label="--git-dir",
                        )
                    if env_git_dir:
                        check_gitdir_target(
                            env_git_dir,
                            None,
                            require_resolved=(is_git_proc and not raw_gitdir_items),
                            label="GIT_DIR",
                        )
                    for raw_val, base_for_item in raw_worktree_items:
                        check_existing_path_target(
                            raw_val,
                            base_for_item,
                            require_resolved=is_git_proc,
                            expect_dir=True,
                            label="--work-tree",
                        )
                    if env_work_tree:
                        check_existing_path_target(
                            env_work_tree,
                            None,
                            require_resolved=(is_git_proc and not raw_worktree_items),
                            expect_dir=True,
                            label="GIT_WORK_TREE",
                        )
                    if env_index_file:
                        check_existing_path_target(
                            env_index_file,
                            None,
                            require_resolved=is_git_proc,
                            expect_dir=False,
                            label="GIT_INDEX_FILE",
                        )
                    if is_git_proc and not raw_gitdir_items and not env_git_dir:
                        assert stable_cutoff_ns is not None
                        discovery_bases = tuple(
                            dict.fromkeys(
                                base
                                for base in (effective_base, None if cwd_deleted else clean_cwd)
                                if base and os.path.isabs(base)
                            )
                        )
                        for base in discovery_bases:
                            if not os.path.isdir(base):
                                continue
                            _, ref_targets, _ = _discover_git_dotgit_targets_stamped(
                                base, dir_cache=dotgit_cache, gitfile_cache=gitfile_cache,
                            )
                            if any(refers(target, resolve_symlinks=True) for target in ref_targets):
                                raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")
                        if authoritative_base is None or not os.path.isdir(authoritative_base):
                            raise _UnresolvedGitCandidateError(
                                "unresolved active git repository target"
                            )
                        auth_target, auth_refs, auth_change_ns = (
                            _discover_git_dotgit_targets_stamped(
                                authoritative_base,
                                dir_cache=dotgit_cache,
                                gitfile_cache=gitfile_cache,
                            )
                        )
                        if any(refers(target, resolve_symlinks=True) for target in auth_refs):
                            raise RuntimeError(f"{prefix}_in_use: pid {pid_name}")
                        if (
                            auth_target is None
                            or auth_change_ns is None
                            or auth_change_ns >= stable_cutoff_ns
                            or not _is_stable_unrelated_dir(
                                auth_target, stable_cutoff_ns, require_valid_gitdir=True,
                            )
                        ):
                            raise _UnresolvedGitCandidateError(
                                "unresolved active git repository target"
                            )
                    inspect_fds(process)
                    if exe_missing:
                        raise _UnresolvedGitCandidateError("process exe unavailable")
                    scanned[pid_name] = identity
                except _UnresolvedGitCandidateError as exc:
                    if _process_is_exiting(process):
                        scanned[pid_name] = (identity[0], identity[1], identity[2], _SCAN_PROC_EXITING)
                        continue
                    raise RuntimeError(f"{prefix}_process_view_unknown: pid {pid_name}: {exc}") from exc
                except (ProcessLookupError, FileNotFoundError):
                    if _process_is_exiting(process):
                        scanned[pid_name] = (identity[0], identity[1], identity[2], _SCAN_PROC_EXITING)
                    else:
                        scanned.pop(pid_name, None)
                    continue
                except PermissionError:
                    if not _process_is_exiting(process):
                        raise
                    scanned[pid_name] = (identity[0], identity[1], identity[2], _SCAN_PROC_EXITING)
        else:
            raise RuntimeError(f"{prefix}_process_view_unknown: process churn during scan")
    except OSError as exc:
        raise RuntimeError(f"{prefix}_process_view_unknown: {exc}") from exc
    return hidden


def _take_write_lease(path: Path, guards: ExitStack, *, prefix: str) -> int:
    """A Linux write lease excludes even read-only opens by another process.

    SIGURG is ignored by default, unlike SIGIO. Check for break requests
    synchronously with F_GETLEASE.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        guards.callback(os.close, fd)
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise RuntimeError(f"{prefix}_identity_changed")
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
    except BlockingIOError as exc:
        raise RuntimeError(f"{prefix}_in_use: {path.name}") from exc
    except OSError as exc:
        raise RuntimeError(f"{prefix}_process_view_unknown: {exc}") from exc
    return fd


_INOTIFY_EVENT_STRUCT = struct.Struct("iIII")
_IN_NONBLOCK = os.O_NONBLOCK
_IN_CLOEXEC = os.O_CLOEXEC
_IN_MODIFY = 0x00000002
_IN_ATTRIB = 0x00000004
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_UNMOUNT = 0x00002000
_IN_Q_OVERFLOW = 0x00004000
_IN_IGNORED = 0x00008000
_IN_ONLYDIR = 0x01000000
_IN_DONT_FOLLOW = 0x02000000
_IN_ISDIR = 0x40000000
_IN_WATCH_MUTATIONS = (
    _IN_MODIFY
    | _IN_ATTRIB
    | _IN_CLOSE_WRITE
    | _IN_MOVED_FROM
    | _IN_MOVED_TO
    | _IN_CREATE
    | _IN_DELETE
    | _IN_DELETE_SELF
    | _IN_MOVE_SELF
    | _IN_DONT_FOLLOW
)
_INOTIFY_LIBC_CACHE: Any = None


def _inotify_libc() -> Any:
    global _INOTIFY_LIBC_CACHE
    if _INOTIFY_LIBC_CACHE is None:
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_init1.restype = ctypes.c_int
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libc.inotify_add_watch.restype = ctypes.c_int
        except (OSError, AttributeError) as exc:
            raise RuntimeError(f"index_lock_watch_unavailable: {exc}") from exc
        _INOTIFY_LIBC_CACHE = libc
    return _INOTIFY_LIBC_CACHE


class _ScopedTreeWatch:
    """ExitStack-scoped Linux inotify watcher eliminating a post-scan full-tree walk."""

    def __init__(self, guards: ExitStack) -> None:
        self._libc = _inotify_libc()
        fd = self._libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise RuntimeError(f"index_lock_watch_unavailable: {os.strerror(err)}")
        self._fd = fd
        guards.callback(self.close)
        self._worktree_wds: set[int] = set()
        self._gitdir_wds: set[int] = set()
        self._ref_parent_wds: dict[int, set[bytes]] = {}
        self._all_wds: set[int] = set()
        self._gitdir_root_wd: int | None = None
        self._roots: dict[str, tuple[Path, os.stat_result]] = {}
        self._file_stamps: dict[str, dict[str, tuple[int, ...]]] = {
            "worktree": {}, "gitdir": {},
        }
        self._tracked_stamps: tuple[tuple[str, tuple[int, ...]], ...] = ()
        self._gitdir_file_stamps: tuple[tuple[str, tuple[int, ...]], ...] = ()
        self.watch_count = 0

    def _changed_error(self, bucket: str) -> str:
        return "index_lock_worktree_changed" if bucket == "worktree" else "index_lock_candidate_changed"

    def _add_watch(self, path: Path | str, *, mask: int, bucket: str) -> int:
        if self._fd < 0:
            raise RuntimeError("index_lock_watch_unavailable: closed")
        wd = self._libc.inotify_add_watch(self._fd, os.fsencode(path), mask)
        if wd < 0:
            err = ctypes.get_errno()
            if err in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise RuntimeError(self._changed_error(bucket))
            raise RuntimeError(f"index_lock_watch_unavailable: {os.strerror(err)}")
        if bucket == "worktree":
            self._worktree_wds.add(wd)
        else:
            self._gitdir_wds.add(wd)
        self._all_wds.add(wd)
        self.watch_count = len(self._all_wds)
        return wd

    def watch_root(self, path: Path, *, bucket: str, root_stat: os.stat_result) -> int:
        wd = self._add_watch(path, mask=_IN_WATCH_MUTATIONS | _IN_ONLYDIR, bucket=bucket)
        self._roots[bucket] = (path, root_stat)
        if bucket == "gitdir":
            self._gitdir_root_wd = wd
        try:
            current = path.lstat()
        except OSError as exc:
            raise RuntimeError(self._changed_error(bucket)) from exc
        if not os.path.samestat(current, root_stat):
            raise RuntimeError(self._changed_error(bucket))
        return wd

    def watch_dir(self, path: Path, *, bucket: str) -> int:
        return self._add_watch(path, mask=_IN_WATCH_MUTATIONS | _IN_ONLYDIR, bucket=bucket)

    def watch_file(self, path: Path, *, bucket: str) -> int:
        return self._add_watch(path, mask=_IN_WATCH_MUTATIONS, bucket=bucket)

    def watch_ref_parent(self, ref_path: Path) -> None:
        parent = ref_path.parent
        try:
            parent_info = parent.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise RuntimeError("index_lock_candidate_changed") from exc
        if not stat.S_ISDIR(parent_info.st_mode):
            return
        if self._fd < 0:
            raise RuntimeError("index_lock_watch_unavailable: closed")
        wd = self._libc.inotify_add_watch(
            self._fd, os.fsencode(parent), _IN_WATCH_MUTATIONS | _IN_ONLYDIR,
        )
        if wd < 0:
            err = ctypes.get_errno()
            if err in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise RuntimeError("index_lock_candidate_changed")
            raise RuntimeError(f"index_lock_watch_unavailable: {os.strerror(err)}")
        if wd not in self._worktree_wds and wd not in self._gitdir_wds:
            names = self._ref_parent_wds.setdefault(wd, set())
            names.add(os.fsencode(ref_path.name))
            names.add(os.fsencode(ref_path.name + ".lock"))
        self._all_wds.add(wd)
        self.watch_count = len(self._all_wds)

    def record_file_stamp(self, path: Path, info: os.stat_result, *, bucket: str) -> None:
        self._file_stamps[bucket][str(path)] = (
            info.st_dev, info.st_ino, info.st_mode,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink,
        )

    def pin_tracked_files(self, worktree: Path, tracked_regular_paths: Sequence[str]) -> None:
        worktree_stamps = self._file_stamps["worktree"]
        pinned: list[tuple[str, tuple[int, ...]]] = []
        for rel_path in tracked_regular_paths:
            full_path = str(worktree / rel_path)
            stamp = worktree_stamps.get(full_path)
            if stamp is None:
                raise RuntimeError("index_lock_worktree_changed")
            pinned.append((full_path, stamp))
        self._tracked_stamps = tuple(pinned)
        self._gitdir_file_stamps = tuple(self._file_stamps["gitdir"].items())
        self._file_stamps["worktree"].clear()
        self._file_stamps["gitdir"].clear()

    def _drain_events(self) -> list[tuple[int, int, bytes]]:
        events: list[tuple[int, int, bytes]] = []
        hdr_size = _INOTIFY_EVENT_STRUCT.size
        while True:
            try:
                buf = os.read(self._fd, 65536)
            except BlockingIOError:
                break
            except OSError as exc:
                raise RuntimeError(f"index_lock_watch_unavailable: {exc}") from exc
            if not buf:
                break
            offset = 0
            buf_len = len(buf)
            while offset < buf_len:
                if offset + hdr_size > buf_len:
                    raise RuntimeError("index_lock_watch_unavailable: truncated event header")
                wd, mask, _cookie, name_len = _INOTIFY_EVENT_STRUCT.unpack_from(buf, offset)
                offset += hdr_size
                if offset + name_len > buf_len:
                    raise RuntimeError("index_lock_watch_unavailable: truncated event name")
                raw_name = buf[offset:offset + name_len].split(b"\0", 1)[0]
                offset += name_len
                events.append((wd, mask, raw_name))
        return events

    def assert_pinned_files_unchanged(self) -> None:
        if self._fd < 0 or "worktree" not in self._roots or "gitdir" not in self._roots:
            raise RuntimeError("index_lock_watch_unavailable: watcher incomplete")
        for path_str, expected in self._tracked_stamps:
            self._add_watch(path_str, mask=_IN_WATCH_MUTATIONS, bucket="worktree")
            try:
                info = os.lstat(path_str)
            except OSError as exc:
                raise RuntimeError("index_lock_worktree_changed") from exc
            if (
                info.st_dev, info.st_ino, info.st_mode,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink,
            ) != expected:
                raise RuntimeError("index_lock_worktree_changed")
        for path_str, expected in self._gitdir_file_stamps:
            self._add_watch(path_str, mask=_IN_WATCH_MUTATIONS, bucket="gitdir")
            try:
                info = os.lstat(path_str)
            except OSError as exc:
                raise RuntimeError("index_lock_candidate_changed") from exc
            if (
                info.st_dev, info.st_ino, info.st_mode,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink,
            ) != expected:
                raise RuntimeError("index_lock_candidate_changed")

    def assert_events_unchanged(
        self, *, allowed_release_events: tuple[str, str] | None = None,
    ) -> None:
        if self._fd < 0 or "worktree" not in self._roots or "gitdir" not in self._roots:
            raise RuntimeError("index_lock_watch_unavailable: watcher incomplete")
        for bucket, (root_path, root_stat) in self._roots.items():
            try:
                current = root_path.lstat()
            except OSError as exc:
                raise RuntimeError(self._changed_error(bucket)) from exc
            if not os.path.samestat(current, root_stat):
                raise RuntimeError(self._changed_error(bucket))
        events = self._drain_events()
        allowed_hold = False
        allowed_move = False
        hold_bytes = os.fsencode(allowed_release_events[0]) if allowed_release_events else b""
        lock_bytes = os.fsencode(allowed_release_events[1]) if allowed_release_events else b""
        for wd, mask, raw_name in events:
            if (
                allowed_release_events is not None
                and wd == self._gitdir_root_wd
                and mask == (_IN_CREATE | _IN_ISDIR)
                and raw_name == hold_bytes
                and not allowed_hold
            ):
                allowed_hold = True
                continue
            if (
                allowed_release_events is not None
                and wd == self._gitdir_root_wd
                and mask == _IN_MOVED_FROM
                and raw_name == lock_bytes
                and not allowed_move
            ):
                allowed_move = True
                continue
            if wd in self._ref_parent_wds:
                if mask & (_IN_Q_OVERFLOW | _IN_UNMOUNT | _IN_DELETE_SELF | _IN_MOVE_SELF | _IN_IGNORED):
                    raise RuntimeError("index_lock_candidate_changed")
                if raw_name in self._ref_parent_wds[wd]:
                    raise RuntimeError("index_lock_git_operation_in_progress")
                continue
            if (mask & (_IN_Q_OVERFLOW | _IN_UNMOUNT)) or wd in self._worktree_wds:
                raise RuntimeError("index_lock_worktree_changed")
            raise RuntimeError("index_lock_candidate_changed")

    def assert_unchanged(
        self,
        *,
        allowed_release_events: tuple[str, str] | None = None,
        check_pinned: bool = True,
    ) -> None:
        if check_pinned:
            self.assert_pinned_files_unchanged()
        self.assert_events_unchanged(allowed_release_events=allowed_release_events)

    def close(self) -> None:
        fd = self._fd
        if fd >= 0:
            self._fd = -1
            with suppress(OSError):
                os.close(fd)


def _walk_and_stamp_tree(
    top: Path,
    *,
    lease_prefix: str | None = None,
    skip: Collection[Path] = (),
    watch: _ScopedTreeWatch | None = None,
    watch_bucket: str | None = None,
) -> tuple[Any, ...]:
    """Walk top once without following symlinks, recording lstat stamps, watches, and optional leases.

    When ``lease_prefix`` is set, take and release a write lease on every
    non-skipped regular file we own or can write, matching ``_lease_every_file``.
    When ``watch`` and ``watch_bucket`` are set, add each directory's inotify
    watch strictly before ``os.scandir`` reads it, and watch regular files with
    ``st_nlink > 1`` so external hardlink writes are also detected.
    """
    skipped_inodes: set[tuple[int, int]] = set()
    if lease_prefix is not None:
        for item in skip:
            try:
                info = item.lstat()
            except FileNotFoundError:
                continue
            skipped_inodes.add((info.st_dev, info.st_ino))

    top_info = top.lstat()
    if not stat.S_ISDIR(top_info.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(top))
    euid = os.geteuid()
    stamps: list[tuple[Any, ...]] = [(
        str(top), top_info.st_dev, top_info.st_ino, top_info.st_mode,
        top_info.st_size, top_info.st_mtime_ns, top_info.st_ctime_ns,
    )]
    stack: list[tuple[Path, bool]] = [(top, True)]
    while stack:
        directory, is_root = stack.pop()
        if watch is not None and watch_bucket is not None:
            if is_root:
                watch.watch_root(directory, bucket=watch_bucket, root_stat=top_info)
            else:
                watch.watch_dir(directory, bucket=watch_bucket)
        with os.scandir(directory) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        child_dirs: list[Path] = []
        for entry in ordered:
            path = Path(entry.path)
            info = entry.stat(follow_symlinks=False)
            stamps.append((
                str(path), info.st_dev, info.st_ino, info.st_mode,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            ))
            if stat.S_ISDIR(info.st_mode):
                child_dirs.append(path)
                continue
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) in skipped_inodes:
                continue
            if watch is not None and watch_bucket is not None:
                watch.record_file_stamp(path, info, bucket=watch_bucket)
                if info.st_nlink > 1:
                    watch.watch_file(path, bucket=watch_bucket)
            # Another user's read-only file cannot be leased or written.
            if lease_prefix is not None and (
                info.st_uid == euid or os.access(path, os.W_OK)
            ):
                with ExitStack() as guards:
                    _take_write_lease(path, guards, prefix=lease_prefix)
        for child_dir in reversed(child_dirs):
            stack.append((child_dir, False))
    return tuple(stamps)


def _lease_every_file(
    top: Path,
    *,
    prefix: str,
    skip: Collection[Path] = (),
    watch: _ScopedTreeWatch | None = None,
    watch_bucket: str | None = None,
) -> tuple[Any, ...]:
    """Raise if any process has a file under top open in a conflicting way.

    Paths alone miss hard links from outside and shared mappings whose
    descriptor is closed; a lease is per inode and sees both.
    """
    return _walk_and_stamp_tree(
        top, lease_prefix=prefix, skip=skip, watch=watch, watch_bucket=watch_bucket,
    )


def _parse_git_symref_target(raw: bytes) -> str | None:
    """Parse Git 2.43 symbolic ref content (`ref:<space*><refname>`), failing closed."""
    if b"\0" in raw:
        raise RuntimeError("index_lock_candidate_changed")
    if not raw.startswith(b"ref:"):
        return None
    target_bytes = raw[4:].lstrip(_GIT_SPACE_BYTES).rstrip(_GIT_SPACE_BYTES)
    if not target_bytes or any(b <= 0x20 or b == 0x7f for b in target_bytes):
        raise RuntimeError("index_lock_candidate_changed")
    ref_name = target_bytes.decode("utf-8", "surrogateescape")
    if (
        os.path.isabs(ref_name)
        or ref_name.startswith("/")
        or ref_name.endswith("/")
        or "\\" in ref_name
        or "//" in ref_name
        or ".." in Path(ref_name).parts
    ):
        raise RuntimeError("index_lock_candidate_changed")
    return ref_name


def _is_valid_git_oid_bytes(raw: bytes) -> bool:
    """True only for a SHA-1 (40 hex) or SHA-256 (64 hex) object id."""
    text = raw.rstrip(_GIT_SPACE_BYTES)
    return len(text) in (40, 64) and all(
        (0x30 <= b <= 0x39) or (0x41 <= b <= 0x46) or (0x61 <= b <= 0x66)
        for b in text
    )


def _gitdir_ref_file_path(gitdir: Path, common_dir: Path, ref_name: str) -> Path:
    """Return the per-worktree or common-dir path for `ref_name`."""
    if (
        ref_name == "HEAD"
        or ref_name.startswith(("refs/worktree/", "refs/bisect/", "refs/rewritten/"))
        or not ref_name.startswith("refs/")
    ):
        return gitdir / ref_name
    return common_dir / ref_name


def _resolve_gitdir_head_refs(
    gitdir: Path, *, expected_ref: str | None = None,
) -> tuple[Path, tuple[str, ...]]:
    """Resolve common gitdir and the chain of symbolic refs starting at HEAD."""
    head_bytes = read_regular_file_bytes(gitdir / "HEAD", source="review HEAD")
    commondir_path = gitdir / "commondir"
    if os.path.lexists(commondir_path):
        rel_bytes = read_regular_file_bytes(commondir_path, source="review commondir").rstrip(b"\r\n")
        if not rel_bytes or b"\0" in rel_bytes:
            raise RuntimeError("index_lock_candidate_changed")
        common_dir = (gitdir / os.fsdecode(rel_bytes)).resolve()
    else:
        common_dir = gitdir.resolve()
    refs: list[str] = []
    seen: set[str] = set()
    current_bytes = head_bytes
    for _ in range(8):
        ref_name = _parse_git_symref_target(current_bytes)
        if ref_name is None:
            if not _is_valid_git_oid_bytes(current_bytes):
                raise RuntimeError("index_lock_candidate_changed")
            break
        if ref_name in seen:
            raise RuntimeError("index_lock_candidate_changed")
        seen.add(ref_name)
        refs.append(ref_name)
        ref_path = _gitdir_ref_file_path(gitdir, common_dir, ref_name)
        try:
            ref_info = ref_path.lstat()
        except FileNotFoundError:
            break
        if not stat.S_ISREG(ref_info.st_mode) or ref_info.st_size > 4096:
            raise RuntimeError("index_lock_candidate_changed")
        current_bytes = read_regular_file_bytes(ref_path, source="review HEAD ref")
    else:
        if _parse_git_symref_target(current_bytes) is not None:
            raise RuntimeError("index_lock_candidate_changed")
    if expected_ref is not None and (not refs or refs[-1] != expected_ref):
        raise RuntimeError("index_lock_candidate_changed")
    return common_dir, tuple(refs)


def _check_head_ref_lock(gitdir: Path, *, expected_ref: str | None = None) -> None:
    """Refuse an active lock on the current branch ref (or symbolic-ref target)."""
    common_dir, refs = _resolve_gitdir_head_refs(gitdir, expected_ref=expected_ref)
    resolved_gitdir = gitdir.resolve()
    for ref_name in refs:
        candidates = [_gitdir_ref_file_path(gitdir, common_dir, ref_name).with_name(
            Path(ref_name).name + ".lock"
        )]
        if resolved_gitdir != common_dir:
            alt_common = common_dir / f"{ref_name}.lock"
            alt_wt = gitdir / f"{ref_name}.lock"
            for alt in (alt_common, alt_wt):
                if alt not in candidates:
                    candidates.append(alt)
        for lock_path in candidates:
            try:
                lock_path.lstat()
            except FileNotFoundError:
                continue
            raise RuntimeError(f"index_lock_git_operation_in_progress: {ref_name}.lock")


def _gitdir_ref_stamp(gitdir: Path, *, expected_ref: str | None = None) -> tuple[Any, ...]:
    """Stamp HEAD, packed-refs, and resolved symbolic refs/locks without running Git."""
    head_path = gitdir / "HEAD"
    head_bytes = read_regular_file_bytes(head_path, source="review HEAD")
    commondir_path = gitdir / "commondir"
    common_dir, refs = _resolve_gitdir_head_refs(gitdir, expected_ref=expected_ref)
    resolved_gitdir = gitdir.resolve()
    entries: list[Any] = [
        _path_stamp(head_path),
        head_bytes,
        _path_stamp(commondir_path),
        _path_stamp(common_dir / "packed-refs"),
    ]
    for ref_name in refs:
        ref_path = _gitdir_ref_file_path(gitdir, common_dir, ref_name)
        entries.append(_path_stamp(ref_path))
        entries.append(_path_stamp(ref_path.with_name(ref_path.name + ".lock")))
        if resolved_gitdir != common_dir:
            entries.append(_path_stamp(common_dir / f"{ref_name}.lock"))
            entries.append(_path_stamp(gitdir / f"{ref_name}.lock"))
    return tuple(entries)


def _check_index_users(
    worktree: Path,
    index: Path,
    guards: ExitStack,
    tree_watch: _ScopedTreeWatch | None = None,
) -> list[int]:
    """Scan visible users and exclude hidden open files with kernel leases."""
    lock = index.with_name("index.lock")
    lock_stat = lock.lstat()
    _scan_process_users(
        (str(worktree), str(index.parent)), prefix="index_lock", lock_stat=lock_stat,
    )
    # Exclude open checkout inodes (including external hardlinks and mappings)
    # before taking the persistent lock/index leases held through publication.
    _lease_every_file(
        worktree, prefix="index_lock", watch=tree_watch, watch_bucket="worktree",
    )
    _lease_every_file(
        index.parent, prefix="index_lock", skip=(lock, index),
        watch=tree_watch, watch_bucket="gitdir",
    )
    return [_take_write_lease(path, guards, prefix="index_lock") for path in (lock, index)]


def _review_competing_writer_refusal(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    task_id: str,
    worktree: Path,
    queue_event_id: str | None,
) -> str | None:
    """Refuse review repair (locked or unlocked) if any competing writer touches task/path."""
    if _conflicting_lease_refusal(state, task_id=task_id, worktree_path=worktree):
        return "index_lock_conflicting_lease"
    leases = (state.get("worker_worktrees") or {}).get("leases") or {}
    lease = leases.get(task_id)
    lease_map = lease if isinstance(lease, Mapping) else {}
    events = (state.get("queue") or {}).get("events") or {}
    event = events.get(queue_event_id) if isinstance(events, Mapping) and queue_event_id else None
    active_statuses = set(ready_dispatch_settings(config).get("active_worker_statuses", []))
    active_statuses.update({"started", "running", "waiting_approval", "suspended_approval",
                            "retry_backoff", "stalled"})

    def active(record: Any) -> bool:
        if not isinstance(record, Mapping):
            return False
        layers = _checked_record_layers(record)
        if layers is None:
            return True
        if _record_has_live_pid(record):
            return True
        now = datetime.now(timezone.utc)
        for layer in layers:
            if layer.get("status") in active_statuses:
                return True
            if bool(layer.get("active")):
                return True
            if "released" in layer and layer.get("released") is not True:
                return True
            expiry = layer.get("lease_expires_at")
            if expiry not in (None, ""):
                expires = _parse_iso_utc(expiry) if isinstance(expiry, str) else None
                if expires is None or expires.tzinfo is None or expires >= now:
                    return True
        return False

    touching_events, touching_workers = _activity_touching(state, task_id, worktree)
    last_id = str(lease_map.get("last_queue_event_id") or "")
    last_event = events.get(last_id) if isinstance(events, Mapping) and last_id else None
    if (
        active(lease_map) or active(event)
        or any(_paths_overlap(worktree, path) for path in active_worker_workspace_roots(config, state))
        or any(
            active(worker) or str(worker.get("status") or "") not in _QUIESCENT_WORKER_STATUSES
            for worker in touching_workers
        )
        or any(
            active(record) or _layer(record).get("status") not in _AT_REST_DELIVERY_STATUSES
            for key, record in touching_events.items()
            if key != queue_event_id
        )
        or (
            bool(last_id) and last_id != queue_event_id
            and isinstance(last_event, Mapping)
            and (active(last_event) or _layer(last_event).get("status") not in _AT_REST_DELIVERY_STATUSES)
        )
        or _unreleased_delivery(config, state, task_id, worktree)
    ):
        return "index_lock_active_lease"
    return None


def _review_index_authority(
    config: dict[str, Any], state: dict[str, Any], request: DeliveryRequest, *,
    task_id: str, repository_id: str, source_root: Path, branch: str, worktree: Path,
    base_ref: str, queue_event_id: str | None, target_agent: str | None, head: str,
    verify_git: bool = True,
) -> str:
    """Re-read canonical review authority and the supervisor's guarded lease state."""
    from rewrite.task_machine import delivery_binding_digest

    supervisor = _supervisor_module()
    task = supervisor.task_index_from_status(config, load_status(config)).get(task_id)
    events = state["queue"]["events"]
    event = events.get(queue_event_id) or {}
    actor = supervisor.canonical_agent_name(config, str(target_agent or ""))
    digest = delivery_binding_digest(task or {})

    def same_review(record: Mapping[str, Any]) -> bool:
        intent = record.get("intent") or {}
        return (
            intent.get("task_id") == task_id and intent.get("reason") == REASON_REVIEW_READY
            and supervisor.canonical_agent_name(config, intent.get("target_agent")) == actor
            and intent.get("task_generation") == task_generation(task)
            and delivery_binding_digest((intent.get("metadata") or {}).get("task") or {}) == digest
        )

    if (
        not task or not digest or request.reason != REASON_REVIEW_READY or request.task_id != task_id
        or task.get("status") != "review" or task.get("waiting_for")
        or task.get("review_decision_intent")
        or task["delivery_binding"].get("head_sha") != head
        or task["delivery_binding"].get("head_branch") != branch
        or (verify_git and _index_git(worktree, "symbolic-ref", "HEAD").strip() != f"refs/heads/{branch}")
        or validate_task_repository_scope(config, task) != repository_id
        or not actor or supervisor.canonical_agent_name(config, task["reviewer"]) != actor
        or supervisor.canonical_agent_name(config, task["owner"]) == actor
        or not queue_event_id or event.get("status") not in {"queued", "pending"}
        or not same_review(event)
        or not task_generation(task) or task_generation(task) != request.metadata.get("task_generation")
        or digest != delivery_binding_digest(request.metadata.get("task") or {})
    ):
        raise RuntimeError("index_lock_review_binding_mismatch")
    if verify_git:
        validate_worker_workspace_binding(source_root, worktree, expected_branch=branch)
    leases = state["worker_worktrees"]["leases"]
    lease = leases.get(task_id) or {}
    prior_agent = supervisor.canonical_agent_name(config, lease.get("last_target_agent"))
    prior_event = events.get(lease.get("last_queue_event_id")) or {}
    # A previous reviewer needs a terminal failure bound to this same
    # delivery. A matching agent name alone cannot prove a retry.
    reviewer_retry = (
        prior_agent == actor and prior_event.get("status") == "failed" and same_review(prior_event)
    )
    if (
        lease.get("task_id") != task_id or lease.get("workspace_task_id") != task_id
        or lease.get("repository_id") != repository_id or lease.get("branch") != branch
        or lease.get("path") != str(worktree) or lease.get("source_root") != str(source_root)
        or lease.get("base_ref") != base_ref or not lease.get("last_queue_event_id")
        or lease["last_queue_event_id"] == queue_event_id
        or (prior_agent != supervisor.canonical_agent_name(config, task["owner"]) and not reviewer_retry)
    ):
        raise RuntimeError("index_lock_lease_mismatch")
    if writer_refusal := _review_competing_writer_refusal(
        config, state, task_id=task_id, worktree=worktree, queue_event_id=queue_event_id,
    ):
        raise RuntimeError(writer_refusal)
    return json.dumps([digest, lease, task_generation(task), task["reviewer"], queue_event_id], sort_keys=True)


def _archive_review_index(
    root: Path, worktree: Path, head: str, original: bytes, lock_id: tuple[int, ...],
) -> Path:
    """One byte-exact snapshot per incident under the existing disposal sweep."""
    manifest = {
        "reason": "review_index_lock", "worktree_path": str(worktree), "source_head": head,
        "index_sha256": hashlib.sha256(original).hexdigest(), "lock_identity": lock_id,
    }
    payload = json.dumps(manifest, sort_keys=True).encode()
    archive = root / ("review-index-" + hashlib.sha256(payload).hexdigest())
    if first_symlink_component(archive) is not None or len(payload) > 16384:
        raise RuntimeError("index_lock_unsafe_archive")
    files = {"index": original, "index.lock": b"", "manifest.json": payload}
    if not archive.exists():
        archive.mkdir(mode=0o700, parents=True)
        for name, data in files.items():
            durable_write_bytes(archive / name, data, mode=0o600)
        _fsync_directory(root)
    for name, data in files.items():
        if read_regular_file_bytes(archive / name, source="review index archive") != data:
            raise RuntimeError("index_lock_archive_mismatch")
    return archive


def _check_index_operation(gitdir: Path) -> None:
    for marker in (
        "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
        "sequencer", "BISECT_START", "index.lock.pid", "HEAD.lock",
    ):
        try:
            (gitdir / marker).lstat()
        except FileNotFoundError:
            continue
        raise RuntimeError(f"index_lock_git_operation_in_progress: {marker}")

    is_linked = os.path.lexists(gitdir / "commondir")
    ignored_root_locks = {"index.lock"} if is_linked else {"index.lock", "packed-refs.lock"}
    try:
        with os.scandir(gitdir) as entries:
            for entry in entries:
                if entry.name.endswith(".lock") and entry.name not in ignored_root_locks:
                    raise RuntimeError(f"index_lock_git_operation_in_progress: {entry.name}")
    except FileNotFoundError:
        pass

    if is_linked:
        private_dirs = (gitdir / "refs", gitdir / "logs")
    else:
        try:
            (gitdir / "logs" / "HEAD.lock").lstat()
        except FileNotFoundError:
            pass
        else:
            raise RuntimeError("index_lock_git_operation_in_progress: logs/HEAD.lock")
        private_dirs = (
            gitdir / "refs" / "worktree",
            gitdir / "refs" / "bisect",
            gitdir / "refs" / "rewritten",
            gitdir / "logs" / "refs" / "worktree",
            gitdir / "logs" / "refs" / "bisect",
            gitdir / "logs" / "refs" / "rewritten",
        )

    for private_dir in private_dirs:
        stack: list[Path] = [private_dir]
        while stack:
            current = stack.pop()
            try:
                dir_info = current.lstat()
            except FileNotFoundError:
                continue
            rel_current = os.path.relpath(current, gitdir)
            if stat.S_ISLNK(dir_info.st_mode):
                raise RuntimeError(f"index_lock_git_operation_in_progress: {rel_current}")
            if not stat.S_ISDIR(dir_info.st_mode):
                continue
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        rel = os.path.relpath(entry.path, gitdir)
                        if entry.name.endswith(".lock"):
                            raise RuntimeError(f"index_lock_git_operation_in_progress: {rel}")
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISLNK(info.st_mode):
                            raise RuntimeError(f"index_lock_git_operation_in_progress: {rel}")
                        if stat.S_ISDIR(info.st_mode):
                            stack.append(Path(entry.path))
            except FileNotFoundError:
                continue


_STALE_ZERO_INDEX_LOCK_MIN_AGE_SECONDS = 300


def _is_stale_zero_index_lock(
    lock_id: tuple[int, ...],
    *,
    min_age_seconds: float = _STALE_ZERO_INDEX_LOCK_MIN_AGE_SECONDS,
) -> bool:
    """True only for a regular 0-byte lock whose mtime and ctime both aged past min_age_seconds."""
    try:
        invalid_age = (
            isinstance(min_age_seconds, bool)
            or not isinstance(min_age_seconds, (int, float))
            or not math.isfinite(min_age_seconds)
            or min_age_seconds <= 0
            or not math.isfinite(min_age_seconds * 1_000_000_000)
        )
    except OverflowError:
        invalid_age = True
    if invalid_age:
        raise RuntimeError("index_lock_invalid_stale_age")
    if lock_id[2] != 0:
        return False
    latest_ns = max(lock_id[3], lock_id[4])
    if latest_ns <= 0:
        return False
    now_ns = time.time_ns()
    min_age_ns = math.ceil(min_age_seconds * 1_000_000_000)
    return now_ns >= latest_ns and (now_ns - latest_ns) >= min_age_ns


def _authorize_state_only(authorize: Callable[..., str], head: str) -> str:
    """Re-check canonical authority and leases without spawning Git subprocesses."""
    try:
        return authorize(head, verify_git=False)
    except TypeError:
        return authorize(head)


def _release_verified_stale_lock(
    *,
    lock: Path,
    index: Path,
    leases: list[int],
    lock_id: tuple[int, ...],
    index_id: tuple[int, ...],
    min_age_seconds: float,
    expected_ref: str | None = None,
    verify_authority: Callable[[], bool] | None = None,
    verify_processes: Callable[[], None] | None = None,
    verify_watch: Callable[[str, str], None] | None = None,
) -> None:
    """Move `lock` into a private hold, re-verify identity/leases, and unlink only our stale inode."""
    hold_dir = Path(tempfile.mkdtemp(prefix="stale-lock-", dir=index.parent))
    moved = hold_dir / "index.lock"
    removed = False

    def _is_verified_unused_stale_moved() -> bool:
        try:
            current_id = _index_identity(moved)
            current_stat = moved.lstat()
            return (
                (current_id[0], current_id[1], current_id[2], current_id[3], current_id[5])
                == (lock_id[0], lock_id[1], 0, lock_id[3], lock_id[5])
                and current_id[4] >= lock_id[4]
                and os.path.samestat(os.fstat(leases[0]), current_stat)
                and _is_stale_zero_index_lock(lock_id, min_age_seconds=min_age_seconds)
                and fcntl.fcntl(leases[0], fcntl.F_GETLEASE) == fcntl.F_WRLCK
            )
        except (OSError, RuntimeError):
            return False

    try:
        try:
            os.rename(lock, moved)
        except FileNotFoundError as exc:
            raise RuntimeError("index_lock_identity_changed") from exc
        except OSError as exc:
            raise RuntimeError(f"index_lock_release_failed: {exc}") from exc

        def _verify_moved_and_index_identity() -> None:
            moved_id = _index_identity(moved)
            moved_stat = moved.lstat()
            # os.rename() updates st_ctime_ns on Linux (ext4/tmpfs), so compare
            # (dev, ino, size, mtime_ns, mode) for exact equality and require ctime_ns >= lock_id[4],
            # plus os.path.samestat against our open F_WRLCK-leased fd `leases[0]`.
            if (
                (moved_id[0], moved_id[1], moved_id[2], moved_id[3], moved_id[5])
                != (lock_id[0], lock_id[1], lock_id[2], lock_id[3], lock_id[5])
                or moved_id[4] < lock_id[4]
                or not os.path.samestat(os.fstat(leases[0]), moved_stat)
                or _index_identity(index) != index_id
                or not os.path.samestat(os.fstat(leases[1]), index.lstat())
            ):
                raise RuntimeError("index_lock_identity_changed")
            if not _is_stale_zero_index_lock(lock_id, min_age_seconds=min_age_seconds):
                raise RuntimeError("index_lock_not_stale")

        _verify_moved_and_index_identity()
        if verify_authority is not None and not verify_authority():
            raise RuntimeError("index_lock_authority_changed")
        _check_index_operation(index.parent)
        _check_head_ref_lock(index.parent, expected_ref=expected_ref)
        if any(fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK for fd in leases):
            raise RuntimeError("index_lock_in_use: lease break requested")
        if verify_processes is not None:
            verify_processes()
        _verify_moved_and_index_identity()
        _check_index_operation(index.parent)
        _check_head_ref_lock(index.parent, expected_ref=expected_ref)
        if any(fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK for fd in leases):
            raise RuntimeError("index_lock_in_use: lease break requested")
        if verify_watch is not None:
            verify_watch(hold_dir.name, lock.name)
        if os.path.lexists(lock):
            raise RuntimeError("index_lock_identity_changed")
        try:
            moved.unlink()
        except OSError as exc:
            raise RuntimeError(f"index_lock_release_failed: {exc}") from exc
        removed = True
        if os.path.lexists(lock):
            raise RuntimeError("index_lock_identity_changed")
    finally:
        if not removed and os.path.lexists(moved):
            with suppress(OSError):
                try:
                    os.link(moved, lock, follow_symlinks=False)
                except FileExistsError:
                    # Never overwrite a competing writer's lock; drop moved only
                    # when it is still our verified, unused, stale 0-byte inode.
                    if _is_verified_unused_stale_moved():
                        os.unlink(moved)
                except PermissionError:
                    if stat.S_ISDIR(moved.lstat().st_mode) and not os.path.lexists(lock):
                        os.rename(moved, lock)
                    else:
                        raise
                else:
                    os.unlink(moved)
        with suppress(OSError):
            hold_dir.rmdir()


def _check_stale_lock_clean_state(
    worktree_path: Path,
    *,
    index: Path,
    head: str,
    index_copy: Path | None = None,
    tracked_regular_paths: list[str] | None = None,
    expected_ref: str | None = None,
) -> None:
    if (
        Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip()) != index.parent
        or _index_git(worktree_path, "rev-parse", "HEAD").strip() != head
    ):
        raise RuntimeError("index_lock_candidate_changed")
    _check_visible_index(worktree_path, index=index_copy)
    if _index_git(worktree_path, "ls-files", "-u", index=index_copy):
        raise RuntimeError("unmerged_index")
    if not _index_matches_parent(
        worktree_path, head, index=index_copy, regular_paths=tracked_regular_paths,
    ):
        raise RuntimeError("index_lock_index_not_head")
    if _index_git(
        worktree_path, "-c", "core.filemode=true", "status", "--porcelain",
        "--ignore-submodules=none", "--untracked-files=all",
        index=index_copy,
    ):
        raise RuntimeError("index_lock_worktree_changed")
    _check_index_operation(index.parent)
    _check_head_ref_lock(index.parent, expected_ref=expected_ref)


def _recover_stale_zero_index_lock(
    worktree_path: Path,
    *,
    index: Path,
    head: str,
    authorize: Callable[[str], str] | None,
    lock_id: tuple[int, ...],
    index_id: tuple[int, ...],
    branch: str | None = None,
    min_age_seconds: float = _STALE_ZERO_INDEX_LOCK_MIN_AGE_SECONDS,
) -> str:
    """Remove a confirmed-stale 0-byte index.lock on a clean authorized review worktree."""
    if not authorize:
        raise RuntimeError("index_lock_missing_authority")
    if lock_id[2] != 0:
        raise RuntimeError("index_lock_nonempty")
    if not _is_stale_zero_index_lock(lock_id, min_age_seconds=min_age_seconds):
        raise RuntimeError("index_lock_not_stale")
    expected_ref = f"refs/heads/{branch}" if branch else None
    _check_index_operation(index.parent)
    _check_head_ref_lock(index.parent, expected_ref=expected_ref)
    lock = index.with_name("index.lock")

    authority = authorize(head)
    with ExitStack() as guards:
        _check_index_users(worktree_path, index, guards)
    _check_stale_lock_clean_state(worktree_path, index=index, head=head, expected_ref=expected_ref)
    if _index_identity(index) != index_id or _index_identity(lock) != lock_id:
        raise RuntimeError("index_lock_identity_changed")
    if authorize(head) != authority:
        raise RuntimeError("index_lock_authority_changed")
    original = read_regular_file_bytes(index, source="review index")
    if _index_identity(index) != index_id or len(original) != index_id[2]:
        raise RuntimeError("index_lock_identity_changed")
    with tempfile.TemporaryDirectory(prefix="stale-lock-idx-") as idx_dir:
        private_index = Path(idx_dir) / "index"
        durable_write_bytes(private_index, original, mode=stat.S_IMODE(index_id[-1]))
        private_index_id = _index_identity(private_index)
        with ExitStack() as guards:
            if authorize(head) != authority:
                raise RuntimeError("index_lock_authority_changed")
            tree_watch = _ScopedTreeWatch(guards)
            leases = _check_index_users(worktree_path, index, guards, tree_watch)
            common_dir, head_refs = _resolve_gitdir_head_refs(index.parent, expected_ref=expected_ref)
            for ref_name in head_refs:
                tree_watch.watch_ref_parent(_gitdir_ref_file_path(index.parent, common_dir, ref_name))
            _check_head_ref_lock(index.parent, expected_ref=expected_ref)
            before_ref_stamp = _gitdir_ref_stamp(index.parent, expected_ref=expected_ref)
            if authorize(head) != authority:
                raise RuntimeError("index_lock_authority_changed")
            # Revalidate strict clean state on private_index so tracked edits, untracked
            # files, mode changes (even with core.filemode=false), HEAD/gitdir changes,
            # hidden index flags, dirty submodules, or git ops fail closed before release.
            tracked_regular_paths: list[str] = []
            _check_stale_lock_clean_state(
                worktree_path, index=index, head=head, index_copy=private_index,
                tracked_regular_paths=tracked_regular_paths, expected_ref=expected_ref,
            )
            tree_watch.pin_tracked_files(worktree_path, tracked_regular_paths)
            if _index_identity(private_index) != private_index_id:
                raise RuntimeError("index_lock_identity_changed")
            # Run the O(N_tracked + N_gitdir) per-file lstat pass BEFORE the bounded
            # pre-rename checks and os.rename(lock, moved). Inotify events remain
            # undrained so activity during this pass is caught by assert_events_unchanged().
            tree_watch.assert_pinned_files_unchanged()
            # Zero-subprocess, zero-walk authority, identity, and lease checks; then run
            # the final live-process scan strictly after the last pre-rename authority read
            # (which may block on the TaskStore flock).
            if _authorize_state_only(authorize, head) != authority:
                raise RuntimeError("index_lock_authority_changed")
            _check_index_operation(index.parent)
            _check_head_ref_lock(index.parent, expected_ref=expected_ref)
            if (
                _index_identity(index) != index_id
                or _index_identity(lock) != lock_id
                or not os.path.samestat(os.fstat(leases[0]), lock.lstat())
                or not os.path.samestat(os.fstat(leases[1]), index.lstat())
            ):
                raise RuntimeError("index_lock_identity_changed")
            if not _is_stale_zero_index_lock(lock_id, min_age_seconds=min_age_seconds):
                raise RuntimeError("index_lock_not_stale")
            if any(fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK for fd in leases):
                raise RuntimeError("index_lock_in_use: lease break requested")
            # Re-verify authority and identity immediately after F_GETLEASE before the
            # final process scan and tree-watch check so replacement or drift fails first.
            if _authorize_state_only(authorize, head) != authority:
                raise RuntimeError("index_lock_authority_changed")
            if (
                _index_identity(index) != index_id
                or _index_identity(lock) != lock_id
                or not os.path.samestat(os.fstat(leases[0]), lock.lstat())
                or not os.path.samestat(os.fstat(leases[1]), index.lstat())
            ):
                raise RuntimeError("index_lock_identity_changed")
            hidden = _scan_process_users((str(worktree_path), str(index.parent)), prefix="index_lock")
            if hidden:
                _lease_every_file(worktree_path, prefix="index_lock")
                _lease_every_file(index.parent, prefix="index_lock", skip=(lock, index))
                _scan_process_users((str(worktree_path), str(index.parent)), prefix="index_lock")
            tree_watch.assert_events_unchanged()
            _check_head_ref_lock(index.parent, expected_ref=expected_ref)
            if _gitdir_ref_stamp(index.parent, expected_ref=expected_ref) != before_ref_stamp:
                raise RuntimeError("index_lock_candidate_changed")

            def verify_release_watch(hold_dir_name: str, lock_name: str) -> None:
                tree_watch.assert_events_unchanged(allowed_release_events=(hold_dir_name, lock_name))
                _check_head_ref_lock(index.parent, expected_ref=expected_ref)
                if _gitdir_ref_stamp(index.parent, expected_ref=expected_ref) != before_ref_stamp:
                    raise RuntimeError("index_lock_candidate_changed")

            def verify_release_processes() -> None:
                _scan_process_users((str(worktree_path), str(index.parent)), prefix="index_lock")

            _release_verified_stale_lock(
                lock=lock,
                index=index,
                leases=leases,
                lock_id=lock_id,
                index_id=index_id,
                min_age_seconds=min_age_seconds,
                expected_ref=expected_ref,
                verify_authority=lambda: _authorize_state_only(authorize, head) == authority,
                verify_processes=verify_release_processes,
                verify_watch=verify_release_watch,
            )
    _fsync_directory(index.parent)
    return "stale_zero_index_lock_removed"


def _restore_reused_index_split(
    worktree_path: Path, paths: list[str], *, index: Path, head: str,
    authorize: Callable[[str], str] | None, archive_root: Path | None,
    lock_id: tuple[int, ...] | None, index_id: tuple[int, ...],
    check_unlocked_split: Callable[[], None] | None = None,
) -> str:
    """Build a candidate privately. Keep the existing Git lock through publication."""
    lock = index.with_name("index.lock")
    if not lock_id:
        if check_unlocked_split is not None:
            check_unlocked_split()
        _index_git(worktree_path, "restore", "--staged", "--source=" + head, "--", *paths)
        return "index_restored"
    if not authorize or not archive_root:
        raise RuntimeError("index_lock_missing_authority")
    authority = authorize(head)
    with ExitStack() as guards:
        _check_index_users(worktree_path, index, guards)
    if index_id[2] > 20 * 1024 * 1024:
        raise RuntimeError("index_lock_archive_too_large")
    original = read_regular_file_bytes(index, source="review index")
    if _index_identity(index) != index_id or len(original) != index_id[2]:
        raise RuntimeError("index_lock_identity_changed")
    with tempfile.TemporaryDirectory(prefix="review-", dir=index.parent) as directory:
        private = Path(directory) / "index"
        durable_write_bytes(private, original, mode=stat.S_IMODE(index_id[-1]))
        _index_git(worktree_path, "restore", "--staged", "--source=" + head, "--", *paths, index=private)

        private_id = _index_identity(private)

        def check_candidate(guards: ExitStack | None = None) -> None:
            if _index_git(
                worktree_path, "-c", "core.filemode=true", "status", "--porcelain",
                "--ignore-submodules=none", "--untracked-files=all", index=private,
            ):
                raise RuntimeError("index_lock_worktree_changed")
            if (
                _staged_index_split_paths_matching_head(worktree_path, locked=True) != paths
                or Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip()) != index.parent
                or _index_git(worktree_path, "rev-parse", "HEAD").strip() != head
            ):
                raise RuntimeError("index_lock_candidate_changed")
            leases = []
            if guards is not None:
                leases = _check_index_users(worktree_path, index, guards)
                # Our own lock is held here, so only processes are asked again.
                _scan_process_users((str(worktree_path), str(index.parent)), prefix="index_lock")
            _check_index_operation(index.parent)
            if (
                _index_identity(index) != index_id or _index_identity(lock) != lock_id
                or _index_identity(private) != private_id
            ):
                raise RuntimeError("index_lock_identity_changed")
            if any(fcntl.fcntl(fd, fcntl.F_GETLEASE) != fcntl.F_WRLCK for fd in leases):
                raise RuntimeError("index_lock_in_use: lease break requested")

        check_candidate()
        archive = _archive_review_index(archive_root, worktree_path, head, original, lock_id)
        if authorize(head) != authority:
            raise RuntimeError("index_lock_authority_changed")
        with ExitStack() as guards:
            check_candidate(guards)
            os.replace(private, index)
            _fsync_directory(index.parent)
            # Git writers are still excluded by the original lock. Never release
            # a replacement, even after the private index has been published.
            if _index_identity(lock) != lock_id:
                raise RuntimeError("index_lock_identity_changed")
            try:
                lock.unlink()
            except OSError as exc:
                raise RuntimeError(f"index_lock_release_failed: index published, archive={archive}, {exc}") from exc
        _fsync_directory(index.parent)
    return f"index_restored+index_lock_archived={archive}"


def _lost_lease_replacement_may_recover_worktree(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    *,
    task_id: str | None,
    repository_id: str,
    source_root: Path,
    branch: str,
    worktree_path: Path,
    base_ref: str,
    queue_event_id: str | None,
    target_agent: str | None,
) -> bool:
    """Authorize WIP quarantine only for the exact fenced replacement.

    A receipt only reaches ``reassigned`` after `_persist_task_reassignment_locked`
    CAS'd it out of ``pending``, and it only reaches ``pending`` after
    `recover_lost_worker_lease` fenced the predecessor using the existing
    poll-stage liveness check (missing process / expired lease), or after a
    verified planned promotion drain. The receipt
    is therefore already durable proof the predecessor process and lease are
    no longer live; no separate liveness probe is needed here.
    """
    if not task_id or str(request.task_id or "") != task_id:
        return False
    # Some unit callers exercise workspace preparation with a legacy
    # non-authoritative fixture that intentionally has no task-state store.
    # Eligibility is an opt-in safety gate: if the canonical binding cannot be
    # read, fail closed and let the existing dirty-worktree guard decide.
    try:
        status = load_status(config)
    except (RuntimeError, OSError, ValueError):
        return False
    supervisor = _supervisor_module()
    task = supervisor.task_index_from_status(config, status).get(task_id)
    if task is None:
        return False
    try:
        canonical_repository_id = validate_task_repository_scope(config, task)
    except (RuntimeError, ValueError):
        return False
    if (
        canonical_repository_id != repository_id
        or not task_branch_matches(branch, worker_task_branch(config, task_id))
    ):
        return False
    receipt = _canonical_worker_recovery_receipt(status, task)
    if receipt is None or str(receipt.get("task_id") or "") != task_id:
        return False
    if not validate_lost_lease_receipt(receipt):
        return False
    if str(receipt.get("status") or "") != "reassigned":
        return False
    receipt_id = str(receipt.get("receipt_id") or "").strip()
    if (
        not receipt_id
        or str(receipt.get("reason_kind") or "")
        not in {"worker_process_missing", "worker_lease_expired", "promotion_drained"}
        or str(request.metadata.get("recovery_receipt_id") or "") != receipt_id
    ):
        return False
    replacement = receipt.get("replacement")
    if not isinstance(replacement, Mapping):
        return False
    generation = task_generation(task)
    try:
        replacement_generation = int(replacement.get("task_generation") or -1)
        request_generation = int(request.metadata.get("task_generation") or -1)
    except (TypeError, ValueError):
        return False
    if replacement_generation != generation or request_generation != generation:
        return False
    role = str(receipt.get("recovery_role") or "")
    if (
        role not in {"owner", "reviewer"}
        or supervisor.task_current_dispatch_responsibility(config, task) != role
        or replacement.get("role") != role
    ):
        return False
    expected_actor = str(replacement.get("agent") or "")
    actual_actor = supervisor.canonical_agent_name(config, str(target_agent or ""))
    if (
        not expected_actor
        or supervisor.canonical_agent_name(config, expected_actor) != actual_actor
        or supervisor.canonical_agent_name(config, str(task.get(role) or "")) != actual_actor
        or str(replacement.get("owner") or "") != str(task.get("owner") or "")
        or str(replacement.get("reviewer") or "")
        != str(task.get("reviewer") or "")
    ):
        return False
    expected_reasons = (
        {REASON_REVIEW_READY}
        if role == "reviewer"
        else {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS, REASON_OWNED_FINALIZE}
    )
    if str(request.reason or "") not in expected_reasons:
        return False

    queue_events_by_id = (state.get("queue") or {}).get("events") or {}
    queue_record = queue_events_by_id.get(str(queue_event_id or ""))
    queue_intent = (
        queue_record.get("intent") if isinstance(queue_record, Mapping) else None
    )
    try:
        queue_generation = int((queue_intent or {}).get("task_generation") or -1)
    except (AttributeError, TypeError, ValueError):
        return False
    if (
        not isinstance(queue_record, Mapping)
        or not isinstance(queue_intent, Mapping)
        or str(queue_record.get("recovery_receipt_id") or "") != receipt_id
        or str(queue_intent.get("recovery_receipt_id") or "") != receipt_id
        or str(queue_intent.get("task_id") or "") != task_id
        or queue_generation != generation
        or supervisor.canonical_agent_name(
            config, str(queue_intent.get("target_agent") or "")
        )
        != actual_actor
    ):
        return False

    leases = (state.get("worker_worktrees") or {}).get("leases") or {}
    lease = leases.get(task_id)
    if not isinstance(lease, Mapping):
        return False
    try:
        lease_path = Path(str(lease.get("path") or "")).resolve()
        lease_source_root = Path(str(lease.get("source_root") or "")).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if (
        str(lease.get("task_id") or "") != task_id
        or str(lease.get("workspace_task_id") or "") != task_id
        or str(lease.get("repository_id") or "") != repository_id
        or not task_branch_matches(
            str(lease.get("branch") or ""), worker_task_branch(config, task_id)
        )
        or str(lease.get("base_ref") or "") != base_ref
        or lease_path != worktree_path.resolve()
        or lease_source_root != source_root.resolve()
    ):
        return False
    active_statuses = {
        str(value)
        for value in ready_dispatch_settings(config).get("active_worker_statuses", [])
    }
    for worker in (state.get("workers") or {}).values():
        if (
            str(worker.get("task_id") or "") == task_id
            and str(worker.get("status") or "") in active_statuses
        ):
            return False
    return True


def _refresh_reused_worker_worktree(
    worktree_path: Path,
    base_sha: str,
    *,
    task_id: str | None = None,
    branch: str | None = None,
    authorize_index_lock: Callable[[str], str] | None = None,
    archive_root: Path | None = None,
    check_unlocked_split: Callable[[], None] | None = None,
    allow_index_split_repair: bool = True,
    stale_lock_min_age_seconds: float = _STALE_ZERO_INDEX_LOCK_MIN_AGE_SECONDS,
    before_merge: Callable[[], str | None] | None = None,
    read_declared: Callable[[], list[str] | None] | None = None,
) -> tuple[bool, str]:
    """Fast-forward a reused worker worktree to the cycle's pinned base SHA.

    Reused worktrees may carry the worker's per-task branch from days ago,
    which means their copy of `scripts/ai_status.py` / supervisor / skills can
    be older than the supervisor root. That stale snapshot has bypassed gates
    such as ORCH-CLOSEOUT-MERGE-GATE (require_merged_pr). Refresh on lease so
    the worker always sees current control-plane code.

    Strategy: merge the already fetched, immutable cycle snapshot with
    `git merge --ff-only <base-sha>`. Never auto-resolve a real merge — if the branch genuinely
    diverged, leave it for the worker to handle. Dirty reused worktrees are
    blocked before dispatch so workers cannot inherit unrelated staged or
    tracked changes. A qualified lost-lease replacement quarantines its WIP
    through the single recovery path before reaching this ordinary refresh.
    """
    scratch_restored = False
    index_restored = ""
    try:
        if any(os.environ.get(name) for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")):
            raise RuntimeError("index_git_environment_override")
        gitdir = Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip())
        index = gitdir / "index"
        lock = gitdir / "index.lock"
        try:
            lock_id = _index_identity(lock)
        except FileNotFoundError:
            lock_id = None
        if lock_id:
            if lock_id[2]:
                raise RuntimeError("index_lock_nonempty")
            _check_index_operation(gitdir)
            if worker_worktree_base_relation(worktree_path, base_sha) not in {"contains_base", "diverged"}:
                raise RuntimeError("index_lock_unsafe_base_relation")
        else:
            _check_visible_index(worktree_path)
            _check_index_operation(gitdir)
            if _index_git(worktree_path, "ls-files", "-u"):
                raise RuntimeError("unmerged_index")

        def status() -> tuple[str, list[str]]:
            return _classify_worktree_path_dirt(worktree_path)

        classification, scratch_paths = status()
        if lock_id and classification != "real":
            if classification != "clean" or not allow_index_split_repair:
                return False, "index_lock_no_parent_split"
            if not _is_stale_zero_index_lock(
                lock_id, min_age_seconds=stale_lock_min_age_seconds,
            ):
                return False, "index_lock_no_parent_split: lock_not_stale"
            index_id = _index_identity(index)
            head = _index_git(worktree_path, "rev-parse", "HEAD").strip()
            lock_status = _recover_stale_zero_index_lock(
                worktree_path,
                index=index,
                head=head,
                authorize=authorize_index_lock,
                lock_id=lock_id,
                index_id=index_id,
                branch=branch,
                min_age_seconds=stale_lock_min_age_seconds,
            )
            if (
                os.path.lexists(lock)
                or _index_identity(index) != index_id
                or status()[0] != "clean"
                or (
                    branch
                    and _index_git(worktree_path, "symbolic-ref", "--quiet", "HEAD").strip()
                    != f"refs/heads/{branch}"
                )
            ):
                return False, "index_lock_postcondition_failed"
            try:
                _check_stale_lock_clean_state(
                    worktree_path, index=index, head=head,
                    expected_ref=f"refs/heads/{branch}" if branch else None,
                )
            except (OSError, RuntimeError) as exc:
                return False, f"index_lock_postcondition_failed: {exc}"
            if os.path.lexists(lock) or _index_identity(index) != index_id:
                return False, "index_lock_postcondition_failed"
            return True, lock_status
        if classification == "real":
            if not allow_index_split_repair:
                return False, "skipped_dirty_worktree"
            index_id = _index_identity(index)
            head = _index_git(worktree_path, "rev-parse", "HEAD").strip()
            paths = _staged_index_split_paths_matching_head(worktree_path, locked=lock_id is not None)
            if not paths:
                return False, "index_lock_not_parent_split" if lock_id else "skipped_dirty_worktree"
            if lock_id:
                _check_submodules(worktree_path)
            if _index_identity(index) != index_id or _index_git(worktree_path, "rev-parse", "HEAD").strip() != head:
                return False, "index_split_changed"
            index_restored = _restore_reused_index_split(
                worktree_path, paths, index=index, head=head, authorize=authorize_index_lock,
                archive_root=archive_root, lock_id=lock_id, index_id=index_id,
                check_unlocked_split=check_unlocked_split,
            )
            classification, scratch_paths = status()
            if lock_id:
                # A review is pinned to this exact delivery, even if dev advanced.
                if classification != "clean" or _index_git(worktree_path, "rev-parse", "HEAD").strip() != head:
                    return False, "index_lock_postcondition_failed"
                return True, index_restored
            if classification == "real":
                return False, "skipped_dirty_worktree"
        if scratch_paths:
            if read_declared is not None:
                # A scratch path the card declares is its work, not litter.
                declared = read_declared()
                if declared is None or any(
                    _task_artifact_covers([item], path)
                    for item in declared for path in scratch_paths
                ):
                    return False, "skipped_dirty_worktree: declared_scratch_wip"
            _check_no_git_activity(worktree_path)
            _restore_reusable_scratch(worktree_path, scratch_paths)
            if status()[0] != "clean":
                return False, "skipped_dirty_worktree"
            scratch_restored = True
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
        return False, f"index_refresh_failed: {exc}"

    try:
        # Only a real fast-forward writes; a diverged or newer branch is left as is.
        if subprocess.run(
            ["git", "-C", str(worktree_path), "merge-base", "--is-ancestor", "HEAD", base_sha],
            capture_output=True, check=False,
        ).returncode == 0 and _fast_forward_would_alter_wip(
            worktree_path, base_sha, [], include_rules=False,
        ):
            return False, "skipped_local_content_in_refresh_path"
    except (OSError, RuntimeError) as exc:
        return False, f"index_refresh_failed: {exc}"
    if before_merge is not None and (refusal := before_merge()):
        return False, refusal
    merge_proc = subprocess.run(
        [
            "git", "-c", "merge.autoStash=false", "-c", "rebase.autoStash=false",
            "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", base_sha,
        ],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if merge_proc.returncode == 0:
        head_proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=False,
        )
        head = (head_proc.stdout or "").strip()
        status_suffixes = []
        if scratch_restored:
            status_suffixes.append("scratch_restored")
        if index_restored:
            status_suffixes.append(index_restored)
        suffix = f"+{'+'.join(status_suffixes)}" if status_suffixes else ""
        return True, (f"ff_to_{head}{suffix}" if head else f"ff_ok{suffix}")
    details = (merge_proc.stderr or merge_proc.stdout or "").strip().splitlines()[0] if (merge_proc.stderr or merge_proc.stdout) else "unknown"
    if worker_worktree_base_relation(worktree_path, base_sha) == "diverged":
        return False, "skipped_non_fast_forward"
    return False, f"merge_failed: {details}"


def _task_artifact_covers(artifacts: list[str], path: str) -> bool:
    if "\\" in path:
        return False
    candidate = path
    if candidate.startswith("./"):
        candidate = candidate[2:]
    if not candidate or candidate.startswith("/") or ".." in candidate.split("/"):
        return False
    for raw in artifacts:
        artifact = str(raw or "").strip().replace("\\", "/")
        if artifact.startswith("./"):
            artifact = artifact[2:]
        if not artifact or artifact.startswith("/") or ".." in artifact.split("/"):
            return False
        # A declared directory covers what is under it, as worker_commit does.
        if candidate == artifact or candidate.startswith(artifact.rstrip("/") + "/"):
            return True
    return False


# Upper bound on the journal suffix one engineering-resume proof may read.
_ENGINEERING_HISTORY_MAX_BYTES = 256 * 1024 * 1024


def _committed_events_newest_first(event_log: str, snapshot: Mapping[str, Any]):
    """Yield committed TaskStore events backwards from the snapshot head.

    Each event must carry its own valid digest and be the one its successor
    links to. Only the bounded suffix is read, never the whole journal.
    """
    from rewrite import task_state_store

    position = int(snapshot["byte_size"])
    floor = max(0, position - _ENGINEERING_HISTORY_MAX_BYTES)
    expected = snapshot["last_event_sha256"]
    sequence = int(snapshot["event_count"])
    pending = b""
    descriptor = os.open(event_log, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        while position > floor:
            size = min(1024 * 1024, position - floor)
            position -= size
            lines = (os.pread(descriptor, size, position) + pending).split(b"\n")
            # Short of the file start, the first piece may be a partial line.
            pending = lines.pop(0) if position else b""
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                event = json.loads(raw)
                task_state_store.validate_event(
                    event,
                    expected_sequence=sequence,
                    previous_sha256=event.get("previous_event_sha256"),
                )
                if event["event_sha256"] != expected:
                    raise ValueError("task-state history chain mismatch")
                expected = event["previous_event_sha256"]
                sequence -= 1
                yield event
    finally:
        os.close(descriptor)


def _engineering_resume_refusal(
    config: dict[str, Any],
    state: Mapping[str, Any],
    task: Mapping[str, Any],
    *,
    actor: str,
    repository_id: str,
    branch: str,
    worktree_path: Path,
    source_root: Path,
    base_ref: str,
    queue_event_id: str | None = None,
) -> str | None:
    """Return why a blocked-then-rescoped task may not keep its dirty worktree.

    ``None`` means committed facts show that this writer held this worktree at
    the leased generation, blocked there, and the same task was later widened
    and unblocked for the same owner. The lease has no generation of its own:
    it comes from the queue event the lease names. Audit or activity rows are
    never read, so an uncommitted transaction proves nothing.
    """
    supervisor = _supervisor_module()
    task_id = str(task.get("id") or "")
    refusal = _owner_lease_refusal(
        config, state, task_id=task_id, actor=actor, repository_id=repository_id,
        branch=branch, worktree_path=worktree_path, source_root=source_root, base_ref=base_ref,
    )
    if refusal:
        return refusal
    lease = state["worker_worktrees"]["leases"][task_id]
    events = (state.get("queue") or {}).get("events") or {}
    leased_event_id = str(lease.get("last_queue_event_id") or "")
    record = events.get(leased_event_id)
    generation = task_generation(task)
    if (
        leased_event_id
        and queue_event_id
        and leased_event_id == queue_event_id
        and isinstance(record, Mapping)
        and _is_verified_prelaunch_retry(
            config, state, leased_event_id, record, lease,
            queue_event_id=queue_event_id, actor=actor, task_id=task_id,
            generation=generation, require_prior_exit=False,
        )
    ):
        prior_id = _layer(lease.get("prelaunch_admission")).get("prior_event_id")
        if isinstance(prior_id, str) and prior_id:
            record = events.get(prior_id)
    intent = _delivery_intent(record)
    if intent is None:
        return "lease.last_queue_event_id"
    leased = intent.get("task_generation")
    if type(leased) is not int or not 0 < leased < generation:
        return "queue.task_generation"
    if (
        intent.get("task_id") != task_id
        or intent.get("reason") not in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}
        or supervisor.canonical_agent_name(config, str(intent.get("target_agent") or "")) != actor
    ):
        return "queue.intent"

    if task.get("waiting_for"):
        return "task.waiting_for"
    try:
        since = datetime.fromisoformat(str(lease.get("last_used_at") or "").replace("Z", "+00:00"))

        def after_lease(value: Any) -> bool:
            return datetime.fromisoformat(str(value or "").replace("Z", "+00:00")) >= since

        from rewrite import task_state_store

        event_log = task_state_store_runtime_env(config)[TASK_STATE_EVENT_LOG_ENV]
        snapshot = task_state_store.load_snapshot(event_log)
        rows = [row for row in snapshot["state"].get("tasks", []) if row.get("id") == task_id]
        if rows != [task]:
            return "task_snapshot"
        blockers = [
            item for item in snapshot["state"].get("blockers", [])
            if item.get("task_id") == task_id
        ]
        if any(item.get("status") != "resolved" for item in blockers):
            return "blocker.open"
        if not any(
            item.get("owner") == task.get("owner")
            and item.get("resolved_by") == "Orchestrator"
            and after_lease(item.get("created_at")) and after_lease(item.get("resolved_at"))
            for item in blockers
        ):
            return "blocker.resolution"

        newer = generation
        for event in _committed_events_newest_first(event_log, snapshot):
            if not after_lease(event.get("committed_at")):
                break
            delta = event["delta"]
            if any(op["path"][0] == "tasks" for op in delta["ops"]):
                return "history.tasks_replaced"
            changes = delta.get("tasks") or {}
            if task_id in changes.get("remove", []):
                return "history.task_removed"
            row = next((r for r in changes.get("upsert", []) if r.get("id") == task_id), None)
            if row is None:
                continue
            for field in ("owner", "target_repo"):
                if row.get(field) != task.get(field):
                    return f"history.{field}"
            if row.get("status") not in {"todo", "in_progress", "blocked"}:
                return "history.status"
            row_generation = task_generation(row)
            if not max(leased, newer - 1) <= row_generation <= newer:
                return "history.generation_chain"
            if row_generation == leased:
                # Newest committed row of the leased assignment.
                if row.get("status") != "blocked":
                    return "history.block"
                if not set(row.get("artifacts") or []) < set(task.get("artifacts") or []):
                    return "history.scope_amendment"
                return None
            newer = row_generation
    except Exception:  # noqa: BLE001 - unreadable evidence never admits WIP
        return "history.unreadable"
    return "history.incomplete"


def _status_root(config: dict[str, Any]) -> str:
    return str(config_path(config, "status_file").parents[0].resolve())


def _lease_is_occupied(lease: Mapping[str, Any]) -> bool:
    """True if any layer of a lease claims to be active, unreleased, running, or unexpired."""
    if _record_has_live_pid(lease):
        return True
    runs = _run_names(lease, "run_id", "lease_owner", "active_run_id")
    if runs is None or len(runs) > 1:
        return True
    now = datetime.now(timezone.utc)
    for layer in _record_layers(lease):
        if bool(layer.get("active")):
            return True
        if "released" in layer and layer.get("released") is not True:
            return True
        if layer.get("status") not in (None, "", "released"):
            return True
        # A lease written here names no run and carries no lease times. Any
        # that does must show a readable, past release after its acquisition.
        times = {
            key: _parse_iso_utc(value) if isinstance(value, str) else None
            for key in ("lease_acquired_at", "lease_released_at")
            if (value := layer.get(key)) not in (None, "")
        }
        if any(moment is None or moment.tzinfo is None or moment > now for moment in times.values()):
            return True
        released = times.get("lease_released_at")
        if released is None:
            if times or any(layer.get(key) for key in ("lease_owner", "run_id", "active_run_id")):
                return True
        elif times.get("lease_acquired_at", released) > released:
            return True
        expiry = layer.get("lease_expires_at")
        if expiry not in (None, ""):
            parsed = _parse_iso_utc(expiry) if isinstance(expiry, str) else None
            if parsed is None or parsed.tzinfo is None or parsed >= now:
                return True
    return False


def _runtime_leases(state: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Worktree leases; {} when the fields are absent, None when null or malformed."""
    bucket = state.get("worker_worktrees", {})
    leases = bucket.get("leases", {}) if isinstance(bucket, Mapping) else None
    return leases if isinstance(leases, Mapping) else None


def _conflicting_lease_refusal(
    state: Mapping[str, Any], *, task_id: str, worktree_path: Path | None = None,
) -> str | None:
    """Check own lease occupancy and foreign leases bound to this task or path."""
    leases = _runtime_leases(state)
    if leases is None:
        return "lease"
    for key, other in leases.items():
        if key == task_id:
            if other is not None:
                lease_layers = _checked_record_layers(other)
                if lease_layers is None:
                    return "lease"
                ids, malformed = _extract_layer_task_ids(*lease_layers)
                if malformed or (task_id and ids and ids != {task_id}):
                    return "lease.task_id"
                if _lease_is_occupied(other):
                    return "active_lease"
            continue
        if not isinstance(other, Mapping):
            continue
        other_layers = _record_layers(other)
        if task_id and task_id in _named_task_ids(*other_layers):
            return "conflicting_lease"
        if worktree_path is not None and any(
            _paths_overlap(worktree_path, other_path)
            for other_path in _record_workspace_paths(other, include_path=True)
        ):
            return "conflicting_lease"
    _, _, linked_leases = _linked_activity_touching(state, task_id, worktree_path)
    for key, other in linked_leases.items():
        if key == task_id:
            if _lease_is_occupied(other):
                return "active_lease"
            continue
        return "active_lease" if _lease_is_occupied(other) else "conflicting_lease"
    return None


def _owner_lease_refusal(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    task_id: str,
    actor: str,
    repository_id: str,
    branch: str,
    worktree_path: Path,
    source_root: Path,
    base_ref: str,
    required: bool = True,
    max_generation: int | None = None,
) -> str | None:
    """Return why the runtime lease does not attribute this checkout to actor.

    Without ``required`` a lease, or a field of it, may be absent; whatever it
    does say must still agree.
    """
    supervisor = _supervisor_module()
    if refusal := _conflicting_lease_refusal(
        state, task_id=task_id, worktree_path=worktree_path,
    ):
        return refusal
    leases = (state.get("worker_worktrees") or {}).get("leases") or {}
    lease = leases.get(task_id)
    if lease is None:
        return "lease" if required else None
    lease_layers = _checked_record_layers(lease)
    if lease_layers is None:
        return "lease"
    if not isinstance(lease.get("wip_resume") or {}, Mapping):
        return "lease.wip_resume"
    if not isinstance(lease.get("prelaunch_admission") or {}, Mapping):
        return "lease.prelaunch_admission"

    def differs(field: str, matches: Callable[[str], bool], optional: bool = False) -> bool:
        value = str(lease.get(field) or "")
        return not matches(value) if value else required and not optional

    for field, expected in (
        ("task_id", task_id), ("workspace_task_id", task_id),
        ("repository_id", repository_id), ("base_ref", base_ref), ("branch", branch),
    ):
        if differs(field, expected.__eq__):
            return f"lease.{field}"
    for field, expected_path, optional in (
        ("path", worktree_path, False), ("source_root", source_root, False),
        ("status_root", Path(_status_root(config)), True),
    ):
        if differs(field, lambda value: Path(value).resolve() == expected_path.resolve(), optional):
            return f"lease.{field}"
    if differs(
        "last_target_agent",
        lambda value: supervisor.canonical_agent_name(config, value) == actor,
    ):
        return "lease.last_target_agent"
    if lease.get("owner") not in (None, ""):
        raw_owner = lease.get("owner")
        if not isinstance(raw_owner, str) or supervisor.canonical_agent_name(config, raw_owner) != actor:
            return "lease.owner"
    if lease.get("task_generation") not in (None, ""):
        raw_gen = lease.get("task_generation")
        if type(raw_gen) is int:
            gen_value = raw_gen
        elif isinstance(raw_gen, str) and raw_gen.isdecimal():
            gen_value = int(raw_gen)
        else:
            return "lease.task_generation"
        if gen_value <= 0 or (max_generation is not None and gen_value > max_generation):
            return "lease.task_generation"

    # Outer and nested layers on the lease (metadata, intent, request_snapshot)
    # may omit fields, but any value any layer carries must agree with attribution.
    for layer in lease_layers:
        ids, malformed = _extract_layer_task_ids(layer)
        if malformed or (ids and ids != {task_id}):
            return "lease.task_id"
        for field, expected in (
            ("repository_id", repository_id), ("workspace_repository_id", repository_id),
            ("base_ref", base_ref), ("workspace_base_ref", base_ref),
            ("branch", branch), ("workspace_branch", branch),
        ):
            val = layer.get(field)
            if val not in (None, "") and (not isinstance(val, str) or val != expected):
                return f"lease.{field}"
        for field, expected_path in (
            ("path", worktree_path), ("workspace_path", worktree_path),
            ("source_root", source_root), ("workspace_source_root", source_root),
            ("status_root", Path(_status_root(config))),
        ):
            val = layer.get(field)
            if val in (None, ""):
                continue
            if not isinstance(val, str):
                return f"lease.{field}"
            try:
                if Path(val).resolve() != expected_path.resolve():
                    return f"lease.{field}"
            except (OSError, TypeError, ValueError):
                return f"lease.{field}"
        for field in (
            "owner", "last_target_agent", "target_agent", "logical_agent_id", "target_display_name",
        ):
            val = layer.get(field)
            if val not in (None, "") and (
                not isinstance(val, str) or supervisor.canonical_agent_name(config, val) != actor
            ):
                return f"lease.{field}"
        raw_task = layer.get("task")
        if raw_task is not None and not isinstance(raw_task, Mapping):
            return "lease.task"
        embedded_task = _layer(raw_task)
        for raw_gen, label in (
            (layer.get("task_generation"), "lease.task_generation"),
            (embedded_task.get("generation"), "lease.task_generation"),
        ):
            if raw_gen in (None, ""):
                continue
            if type(raw_gen) is int:
                gen_value = raw_gen
            elif isinstance(raw_gen, str) and raw_gen.isdecimal():
                gen_value = int(raw_gen)
            else:
                return label
            if gen_value <= 0 or (max_generation is not None and gen_value > max_generation):
                return label
        embedded_owner = embedded_task.get("owner")
        if embedded_owner not in (None, "") and (
            not isinstance(embedded_owner, str)
            or supervisor.canonical_agent_name(config, embedded_owner) != actor
        ):
            return "lease.owner"
    return None


# Worker statuses that can never write again once their process is gone. A
# retry parent stays "retry_queued"; its queued delivery is the successor.
_EXITED_WORKER_STATUSES = frozenset(
    {"completed", "failed", "reassigned", "retried", "superseded", "retry_queued"}
)


# Any of these shows that a delivery was leased, even if no run is named.
_LEASE_TRACES = ("lease_acquired_at", "lease_expires_at", "lease_released_at")


# Any of these on a queue record shows that a run may once have held it.
# ``processed_at`` is separated because schedule_queue_event_retry writes it on
# pre-launch transient failures before any worker or lease exists.
_HARD_LAUNCH_TRACES = (
    "run_id", "lease_owner", "lease_acquired_at", "lease_expires_at", "lease_released_at",
    "requeued_at", "requeue_reason", "retry_parent_run_id", "approval_parent_run_id",
    "skip_reason", "active_run_id",
)
_LAUNCH_TRACES = (*_HARD_LAUNCH_TRACES, "processed_at")


# Statuses that show nobody is writing now. Anything else, known or not, is
# treated as a writer. Lost or drained workers are fenced before replacement.
_AT_REST_DELIVERY_STATUSES = (
    None, "", "queued", "pending", "retry_backoff", "completed", "done", "failed", "cancelled",
)
_QUIESCENT_WORKER_STATUSES = _EXITED_WORKER_STATUSES | {
    "recovery_pending", "promotion_drained", "cancelled", "terminated",
}


def _delivery_intent(record: Any) -> Mapping[str, Any] | None:
    """The intent of a well-formed queue record; None means unknown evidence."""
    intent = record.get("intent") if isinstance(record, Mapping) else None
    if not isinstance(intent, Mapping):
        return None
    texts = [
        record.get("status"),
        record.get("task_id"),
        record.get("workspace_task_id"),
    ]
    texts += [
        intent.get(key)
        for key in ("task_id", "workspace_task_id", "reason", "target_agent")
    ]
    if any(value is not None and not isinstance(value, str) for value in texts):
        return None
    return intent


def _layer(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _record_layers(record: Any) -> tuple[Mapping[str, Any], ...]:
    """Outer record, intent, request_snapshot and each layer's metadata."""
    outer = _layer(record)
    intent = _layer(outer.get("intent"))
    snapshot = _layer(outer.get("request_snapshot"))
    return (
        outer,
        _layer(outer.get("metadata")),
        intent,
        _layer(intent.get("metadata")),
        snapshot,
        _layer(snapshot.get("metadata")),
    )


def _checked_record_layers(record: Any) -> tuple[Mapping[str, Any], ...] | None:
    """Validated record layers; None if record or any nested layer is non-mapping."""
    if record is None:
        return ()
    if not isinstance(record, Mapping):
        return None
    for field in ("metadata", "intent", "request_snapshot"):
        val = record.get(field)
        if val is not None and not isinstance(val, Mapping):
            return None
    for parent_field in ("intent", "request_snapshot"):
        parent = record.get(parent_field)
        if isinstance(parent, Mapping):
            meta = parent.get("metadata")
            if meta is not None and not isinstance(meta, Mapping):
                return None
    return _record_layers(record)


def _record_event_ids(record: Any) -> set[str]:
    """All queue event ids referenced in any layer of record."""
    found: set[str] = set()
    for layer in _record_layers(record):
        for key in ("queue_event_id", "event_id"):
            val = layer.get(key)
            if isinstance(val, str) and val:
                found.add(val)
    return found


def _record_run_ids(record: Any) -> set[str]:
    """All run ids referenced in any layer of record."""
    found: set[str] = set()
    for layer in _record_layers(record):
        for key in (
            "run_id", "lease_owner", "active_run_id",
            "retry_parent_run_id", "approval_parent_run_id",
        ):
            val = layer.get(key)
            if isinstance(val, str) and val:
                found.add(val)
    return found


def _record_workspace_paths(record: Any, *, include_path: bool = False) -> list[Path]:
    """All valid workspace paths recorded in any layer of record."""
    keys = ("workspace_path", "path") if include_path else ("workspace_path",)
    paths: list[Path] = []
    for layer in _record_layers(record):
        for key in keys:
            val = layer.get(key)
            if isinstance(val, str) and val:
                paths.append(Path(val))
    return paths


def _named_task_ids(*layers: Mapping[str, Any]) -> set[str]:
    names = [layer.get("task_id") for layer in layers]
    names += [layer.get("workspace_task_id") for layer in layers]
    names += [_layer(layer.get("task")).get("id") for layer in layers]
    return {name for name in names if isinstance(name, str) and name}


def _delivery_task_ids(record: Any) -> set[str]:
    """Every task a queue record names, however malformed the rest of it is."""
    return _named_task_ids(*_record_layers(record))


def _run_names(record: Mapping[str, Any], *keys: str) -> set[str] | None:
    """Run identities under keys across all layers; None if malformed."""
    layers = _checked_record_layers(record)
    if layers is None:
        return None
    found: set[str] = set()
    for layer in layers:
        for key in keys:
            value = layer.get(key)
            if value is None or value == "":
                continue
            if not isinstance(value, str):
                return None
            found.add(value)
    return found


def _delivery_has_active_or_unreleased_layer(record: Any) -> bool:
    """True if any layer of a delivery record marks it active, unreleased, or non-at-rest."""
    layers = _checked_record_layers(record)
    if layers is None:
        return True
    now = datetime.now(timezone.utc)
    for idx, layer in enumerate(layers):
        if bool(layer.get("active")):
            return True
        if "released" in layer and layer.get("released") is not True:
            return True
        if "status" in layer and layer.get("status") not in _AT_REST_DELIVERY_STATUSES:
            return True
        if idx > 0 and layer.get("lease_expires_at") not in (None, ""):
            expiry = layer.get("lease_expires_at")
            parsed = _parse_iso_utc(expiry) if isinstance(expiry, str) else None
            if parsed is None or parsed.tzinfo is None or parsed >= now:
                return True
    return False


def _worker_has_active_layer(worker: Any, allowed_statuses: frozenset[str]) -> bool:
    """True if any layer of a worker record is active, unreleased, live, or non-allowed status."""
    layers = _checked_record_layers(worker)
    if layers is None:
        return True
    if _record_has_live_pid(worker):
        return True
    now = datetime.now(timezone.utc)
    for idx, layer in enumerate(layers):
        if bool(layer.get("active")):
            return True
        if "released" in layer and layer.get("released") is not True:
            return True
        st = layer.get("status")
        if idx == 0:
            if str(st or "") not in allowed_statuses:
                return True
        else:
            if st not in (None, "") and str(st) not in allowed_statuses:
                return True
            if layer.get("lease_expires_at") not in (None, ""):
                expiry = layer.get("lease_expires_at")
                parsed = _parse_iso_utc(expiry) if isinstance(expiry, str) else None
                if parsed is None or parsed.tzinfo is None or parsed >= now:
                    return True
    return False


def _release_timestamp_state(record: Any) -> tuple[bool, bool]:
    """Return (valid_released, has_invalid_timestamp) across all record layers."""
    layers = _checked_record_layers(record)
    if not layers:  # absent (null) or malformed: nothing is known to be released
        return False, True
    if _delivery_has_active_or_unreleased_layer(record):
        return False, False
    now = datetime.now(timezone.utc)

    def moment(value: Any) -> datetime | None:
        parsed = _parse_iso_utc(value) if isinstance(value, str) else None
        return parsed if parsed and parsed.tzinfo else None

    released_values: list[datetime] = []
    acquired_values: list[datetime] = []
    for layer in layers:
        raw_rel = layer.get("lease_released_at")
        if raw_rel not in (None, ""):
            parsed = moment(raw_rel)
            if parsed is None or parsed > now:
                return False, True
            released_values.append(parsed)
        raw_acq = layer.get("lease_acquired_at")
        if raw_acq not in (None, ""):
            parsed = moment(raw_acq)
            if parsed is None or parsed > now:
                return False, True
            acquired_values.append(parsed)
    if len(set(released_values)) > 1:
        return False, True
    outer_released = layers[0].get("lease_released_at")
    if outer_released in (None, ""):
        return False, False
    released_dt = moment(outer_released)
    if released_dt is None or released_dt > now:
        return False, True
    if any(acq > released_dt for acq in acquired_values):
        return False, True
    return True, False


def _lease_released(record: Mapping[str, Any]) -> bool:
    """True only for a readable non-future release time not before acquisition."""
    return _release_timestamp_state(record)[0]


def _has_hard_launch_trace(record: Mapping[str, Any]) -> bool:
    layers = _checked_record_layers(record)
    if layers is None:
        return True
    return any(layer.get(key) not in (None, "") for layer in layers for key in _HARD_LAUNCH_TRACES)


def _has_launch_trace(record: Mapping[str, Any]) -> bool:
    layers = _checked_record_layers(record)
    if layers is None:
        return True
    return any(layer.get(key) not in (None, "") for layer in layers for key in _LAUNCH_TRACES)


def _has_lease_trace(record: Mapping[str, Any]) -> bool:
    layers = _checked_record_layers(record)
    if layers is None:
        return True
    return any(layer.get(key) not in (None, "") for layer in layers for key in _LEASE_TRACES)


def _is_zoned_iso(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    parsed = _parse_iso_utc(value)
    return parsed is not None and parsed.tzinfo is not None


def _record_has_live_pid(record: Any) -> bool:
    """True if any layer of a record carries a live or unverifiable pid/child_pid."""
    for layer in _record_layers(record):
        for key in ("pid", "child_pid"):
            if pid_is_alive(layer.get(key)):
                return True
    return False


def _event_has_workers(state: Mapping[str, Any], event_id: str) -> bool:
    if not event_id:
        return False
    for worker in (state.get("workers") or {}).values():
        if not isinstance(worker, Mapping):
            continue
        if event_id in _record_event_ids(worker):
            return True
    return False


def _verify_prior_event_for_resume(
    config: dict[str, Any],
    state: Mapping[str, Any],
    prior_event_id: str,
    lease: Mapping[str, Any],
    *,
    actor: str,
    task_id: str,
    generation: int,
    require_exit: bool,
) -> str | None:
    """Verify the predecessor event preserved in prelaunch_admission."""
    supervisor = _supervisor_module()
    events = (state.get("queue") or {}).get("events") or {}
    prior_rec = events.get(prior_event_id)
    prior_intent = _delivery_intent(prior_rec)
    if prior_intent is None:
        return "lease.last_queue_event_id"
    prior_gen = prior_intent.get("task_generation")
    gen_ok = (prior_gen == generation) if require_exit else (
        type(prior_gen) is int and 0 < prior_gen <= generation
    )
    if (
        prior_intent.get("task_id") != task_id
        or not gen_ok
        or prior_intent.get("reason") not in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}
        or supervisor.canonical_agent_name(config, str(prior_intent.get("target_agent") or "")) != actor
    ):
        return "queue.intent"
    if _record_has_live_pid(prior_rec):
        return "writer_live_pid"
    named = _run_names(prior_rec, "lease_owner", "run_id", "active_run_id")
    if named is None:
        return "queue.run_identity"
    linked_workers = [
        worker for run, worker in (state.get("workers") or {}).items()
        if isinstance(worker, Mapping)
        and (
            run in named
            or bool(_record_run_ids(worker) & named)
            or prior_event_id in _record_event_ids(worker)
        )
    ]
    if any(
        _delivery_contradicts(
            config, lease, prior_event_id, prior_intent, worker,
            record=prior_rec, owner=actor, max_generation=generation, expected_task_id=task_id,
        )
        for worker in linked_workers or [{}]
    ):
        return "writer_identity_conflict"
    refusal, exited = _prior_run_state(config, state, prior_event_id, prior_rec, lease)
    if refusal:
        return refusal
    if require_exit and not exited:
        return "writer_exit_unproven"
    if not exited and _has_launch_trace(prior_rec):
        return "writer_exit_unproven"
    return None


def _is_verified_prelaunch_retry(
    config: dict[str, Any],
    state: Mapping[str, Any],
    event_id: str,
    record: Mapping[str, Any],
    lease: Mapping[str, Any],
    *,
    queue_event_id: str | None,
    actor: str,
    task_id: str,
    generation: int,
    require_prior_exit: bool,
) -> bool:
    """True only for an admitted, never-launched delivery retrying cleanly."""
    same_event = bool(queue_event_id) and event_id == queue_event_id
    if lease.get("last_queue_event_id") != event_id:
        return False
    admission = lease.get("prelaunch_admission")
    if not isinstance(admission, Mapping):
        return False
    prior_attempt = admission.get("prior_attempt_count")
    prior_retry = admission.get("prior_retry_count")
    prior_processed = admission.get("prior_processed_at")
    if (
        admission.get("event_id") != event_id
        or admission.get("task_generation") != generation
        or type(prior_attempt) is not int or prior_attempt < 0
        or type(prior_retry) is not int or prior_retry < 0
        or (prior_processed is not None and not _is_zoned_iso(prior_processed))
    ):
        return False
    if (
        _has_hard_launch_trace(record)
        or _record_has_live_pid(record)
        or record.get("pid") not in (None, "")
        or _event_has_workers(state, event_id)
    ):
        return False
    raw_attempt = record.get("attempt_count")
    raw_retry = record.get("retry_count")
    attempt_count = 0 if raw_attempt is None else raw_attempt
    retry_count = 0 if raw_retry is None else raw_retry
    if (
        type(attempt_count) is not int or attempt_count < 0
        or type(retry_count) is not int or retry_count < 0
    ):
        return False
    delta_a = attempt_count - prior_attempt
    delta_r = retry_count - prior_retry
    rec_processed = record.get("processed_at")
    has_retry_evidence = (
        retry_count >= 1
        and attempt_count >= retry_count
        and isinstance(record.get("error"), str)
        and bool(record["error"].strip())
        and _is_zoned_iso(rec_processed)
        and _is_zoned_iso(record.get("next_retry_at"))
        and _is_zoned_iso(record.get("last_attempt_at"))
    )
    status = record.get("status")
    has_pending_wait = (
        status == "pending"
        and isinstance(record.get("last_wait_reason"), str)
        and bool(record["last_wait_reason"].strip())
    )
    if status in {"queued", "pending"}:
        if rec_processed in (None, ""):
            if prior_processed is not None or delta_r != 0:
                return False
            if delta_a == 0:
                pass
            elif (
                same_event
                and delta_a == 1
                and has_pending_wait
                and _is_zoned_iso(record.get("last_attempt_at"))
            ):
                pass
            else:
                return False
        elif _is_zoned_iso(rec_processed):
            if not (same_event and has_pending_wait and has_retry_evidence):
                return False
            if not (
                (delta_a == 1 and delta_r == 1)
                or (
                    delta_a in {0, 1}
                    and delta_r == 0
                    and prior_retry >= 1
                    and prior_processed == rec_processed
                )
            ):
                return False
        else:
            return False
    elif status == "retry_backoff":
        if not same_event:
            return False
        if not (
            has_retry_evidence
            and (
                (delta_a == 1 and delta_r == 1)
                or (
                    delta_a == 0
                    and delta_r == 0
                    and prior_retry >= 1
                    and prior_processed == rec_processed
                )
            )
        ):
            return False
    else:
        return False
    prior_event_id = admission.get("prior_event_id")
    if prior_event_id is None:
        return not require_prior_exit
    if not isinstance(prior_event_id, str) or not prior_event_id or prior_event_id == event_id:
        return False
    return _verify_prior_event_for_resume(
        config, state, prior_event_id, lease,
        actor=actor, task_id=task_id, generation=generation, require_exit=require_prior_exit,
    ) is None


def _exited_owner_resume_refusal(
    config: dict[str, Any],
    state: Mapping[str, Any],
    task: Mapping[str, Any],
    *,
    actor: str,
    repository_id: str,
    branch: str,
    worktree_path: Path,
    source_root: Path,
    base_ref: str,
    queue_event_id: str | None = None,
) -> str | None:
    """Return why the previous same-owner writer is not proven to have exited.

    The lease attributes the checkout; its queue event must belong to this
    assignment generation and show that it ended: a released (finalized)
    delivery, or only exited worker records. A delivery admitted here but
    never launched (including a verified transient pre-launch retry_backoff)
    must still prove its preserved predecessor event exited. An expired lease
    or a missing worker record alone proves nothing.
    """
    supervisor = _supervisor_module()
    task_id = str(task.get("id") or "")
    refusal = _owner_lease_refusal(
        config, state, task_id=task_id, actor=actor, repository_id=repository_id,
        branch=branch, worktree_path=worktree_path, source_root=source_root, base_ref=base_ref,
    )
    if refusal:
        return refusal
    if task.get("waiting_for"):
        return "task.waiting_for"
    lease = state["worker_worktrees"]["leases"][task_id]
    event_id = str(lease.get("last_queue_event_id") or "")
    record = ((state.get("queue") or {}).get("events") or {}).get(event_id)
    intent = _delivery_intent(record)
    if intent is None:
        return "lease.last_queue_event_id"
    generation = task_generation(task)
    if (
        intent.get("task_id") != task_id
        or intent.get("task_generation") != generation
        or intent.get("reason") not in {REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS}
        or supervisor.canonical_agent_name(config, str(intent.get("target_agent") or "")) != actor
    ):
        return "queue.intent"
    refusal, exited = _prior_run_state(config, state, event_id, record, lease)
    if refusal:
        return refusal
    never_launched = (
        (lease.get("wip_resume") or {}).get("event_id") == event_id
        and _is_verified_prelaunch_retry(
            config, state, event_id, record, lease,
            queue_event_id=queue_event_id, actor=actor, task_id=task_id,
            generation=generation, require_prior_exit=True,
        )
    )
    if not (exited or never_launched):
        return "writer_exit_unproven"
    return None


def _prior_run_state(
    config: dict[str, Any], state: Mapping[str, Any], event_id: str,
    record: Mapping[str, Any], lease: Mapping[str, Any],
) -> tuple[str | None, bool]:
    """(refusal, proven exited) for the run that held a delivery record."""
    if _checked_record_layers(record) is None:
        return "queue.malformed", False
    if _record_has_live_pid(record):
        return "writer_live_pid", False
    if _delivery_has_active_or_unreleased_layer(record):
        return "queue.in_flight", False
    valid_released, invalid_release = _release_timestamp_state(record)
    if invalid_release:
        return "queue.invalid_release", False
    intent = record.get("intent") or {}
    # Exit evidence must belong to the run that held this delivery. A requeue
    # erases that identity, so an older retry/approval parent cannot stand in.
    named = _run_names(record, "lease_owner", "run_id", "active_run_id")
    parents = _run_names(record, "retry_parent_run_id", "approval_parent_run_id")
    if named is None or parents is None:
        return "queue.run_identity", False
    if len(named) > 1:
        return "queue.run_conflict", False
    if not named and not record.get("requeued_at"):
        named = parents
        # Both parents can be set and neither is known to be the newer one.
        if len(named) > 1:
            return "queue.run_conflict", False
    run = next(iter(named), "")
    expected_tid = str(lease.get("task_id") or intent.get("task_id") or "")
    if _delivery_contradicts(
        config, lease, event_id, intent, {}, record=record, expected_task_id=expected_tid,
    ):
        return "writer_identity_conflict", False
    proven = bool(run) and _run_exit_proven(
        config, state, event_id, intent, run, lease, record=record,
    )
    if run and run in (state.get("workers") or {}) and not proven:
        return "writer_identity_conflict", False
    released = bool(
        run and record.get("status") in {"completed", "failed"} and valid_released
    )
    return None, released or proven


def _mappings(*values: Any) -> list[Mapping[str, Any]] | None:
    """The given record layers, or None if any present one is not a mapping."""
    if any(value and not isinstance(value, Mapping) for value in values):
        return None
    return [value or {} for value in values]


def _linked_activity_touching(
    state: Mapping[str, Any], task_id: str, worktree_path: Path | None,
) -> tuple[dict[str, Any], list[Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    """Deliveries, workers, and leases of this task or checkout, linked together.

    Either kind is found by task name or recorded path, and linked
    bidirectionally across leases, runs, and queue events over all layers.
    """
    events = _layer(_layer(state.get("queue")).get("events"))
    workers = _layer(state.get("workers"))
    leases = _layer(_layer(state.get("worker_worktrees")).get("leases"))

    def touches(record: Any, *, include_path: bool = False) -> bool:
        layers = _record_layers(record)
        return (bool(task_id) and task_id in _named_task_ids(*layers)) or (
            worktree_path is not None
            and any(
                _paths_overlap(worktree_path, path)
                for path in _record_workspace_paths(record, include_path=include_path)
            )
        )

    def lease_event_ids(lease_val: Any) -> set[str]:
        found = _record_event_ids(lease_val)
        for layer in _record_layers(lease_val):
            last_id = layer.get("last_queue_event_id")
            if isinstance(last_id, str) and last_id:
                found.add(last_id)
        outer = _layer(lease_val)
        for section, fields in (
            ("prelaunch_admission", ("event_id", "prior_event_id")),
            ("wip_resume", ("event_id",)),
        ):
            sub = _layer(outer.get(section))
            for field in fields:
                val = sub.get(field)
                if isinstance(val, str) and val:
                    found.add(val)
        return found

    matched_runs = {run for run, worker in workers.items() if touches(worker)}
    keys = {key for key, record in events.items() if touches(record)}
    matched_leases = {
        lk for lk, lv in leases.items()
        if (bool(task_id) and lk == task_id) or touches(lv, include_path=True)
    }
    runs = set(matched_runs)
    for lk in matched_leases:
        lv = leases.get(lk)
        keys |= lease_event_ids(lv) & events.keys()
        runs |= _record_run_ids(lv)
    for _ in range(len(events) + len(workers) + len(leases) + 2):
        new_keys = set(keys)
        new_runs = set(runs)
        for run in matched_runs:
            worker = workers.get(run)
            new_keys |= _record_event_ids(worker) & events.keys()
            new_runs |= _record_run_ids(worker)
            new_runs.add(run)
        for key in list(new_keys):
            if key in events:
                ev = events[key]
                new_runs |= _record_run_ids(ev)
                new_keys |= _record_event_ids(ev) & events.keys()
        for lk in matched_leases:
            lv = leases.get(lk)
            new_keys |= lease_event_ids(lv) & events.keys()
            new_runs |= _record_run_ids(lv)
        for key, rec in events.items():
            if key not in new_keys and (
                bool(_record_run_ids(rec) & new_runs)
                or bool(_record_event_ids(rec) & new_keys)
            ):
                new_keys.add(key)
        new_matched_runs = {
            run for run, worker in workers.items()
            if run in new_runs
            or bool(_record_run_ids(worker) & new_runs)
            or bool(_record_event_ids(worker) & new_keys)
        }
        new_matched_leases = set(matched_leases) | {
            lk for lk, lv in leases.items()
            if bool(_record_run_ids(lv) & new_runs)
            or bool(lease_event_ids(lv) & new_keys)
        }
        if (
            new_keys == keys
            and new_runs == runs
            and new_matched_runs == matched_runs
            and new_matched_leases == matched_leases
        ):
            break
        keys, runs, matched_runs, matched_leases = (
            new_keys, new_runs, new_matched_runs, new_matched_leases
        )
    found_events = {key: record for key, record in events.items() if key in keys}
    found_workers = [_layer(workers[run]) for run in matched_runs if run in workers]
    found_leases = {lk: _layer(leases[lk]) for lk in matched_leases if lk in leases}
    return found_events, found_workers, found_leases


def _activity_touching(
    state: Mapping[str, Any], task_id: str, worktree_path: Path,
) -> tuple[dict[str, Any], list[Mapping[str, Any]]]:
    """Deliveries and workers of this task or checkout, judged together."""
    found_events, found_workers, _ = _linked_activity_touching(state, task_id, worktree_path)
    return found_events, found_workers


def _delivery_contradicts(
    config: dict[str, Any], lease: Mapping[str, Any], event_id: str,
    intent: Mapping[str, Any], worker: Mapping[str, Any],
    *, record: Mapping[str, Any] | None = None, owner: str = "",
    max_generation: int | None = None, expected_task_id: str = "",
) -> bool:
    """True if any provided identity of a delivery disagrees or is malformed.

    A field a record does not carry proves nothing either way. An earlier
    generation is history; only one newer than ``max_generation`` is refused.
    """
    outer = _mappings(intent, worker, record)
    if outer is None:
        return True
    intent, worker, record = outer
    intent_layers = _checked_record_layers(intent)
    worker_layers = _checked_record_layers(worker)
    record_layers = _checked_record_layers(record)
    if intent_layers is None or worker_layers is None or record_layers is None:
        return True
    layers = (*record_layers, *intent_layers, *worker_layers)
    expected_tid = expected_task_id or str(intent.get("task_id") or "")
    ids, malformed = _extract_layer_task_ids(*layers)
    if malformed or (expected_tid and (ids - {expected_tid})) or (not expected_tid and len(ids) > 1):
        return True
    tasks = _mappings(*(layer.get("task") for layer in layers))
    if tasks is None or any(
        expected_tid and str(task.get("id") or expected_tid) != expected_tid
        for task in tasks
    ):
        return True
    canonical = _supervisor_module().canonical_agent_name
    # A review delivery targets the reviewer; every other one targets the owner.
    if not owner and intent.get("reason") != REASON_REVIEW_READY:
        owner = canonical(config, str(intent.get("target_agent") or ""))
    claimed = [task.get("owner") for task in tasks] + [layer.get("owner") for layer in layers]
    if any(value not in (None, "") and not isinstance(value, str) for value in claimed):
        return True
    owners = {canonical(config, value) for value in claimed if value}
    if len(owners | ({owner} if owner else set())) > 1:
        return True
    generations = {
        str(value) for value in (
            *(layer.get("task_generation") for layer in layers),
            *(task.get("generation") for task in tasks),
        ) if value not in (None, "")
    }
    if len(generations) > 1 or any(
        not value.isdecimal()
        or (max_generation is not None and int(value) > max_generation)
        for value in generations
    ):
        return True
    agents = [
        layer.get(key) for layer in layers
        for key in ("logical_agent_id", "target_agent", "target_display_name")
    ]
    # agent_id names a dispatch slot unless no logical identity was recorded.
    if not any(layer.get("logical_agent_id") for layer in (*worker_layers, *record_layers)):
        agents.append(worker.get("agent_id"))
    if any(agent not in (None, "") and not isinstance(agent, str) for agent in agents):
        return True
    named = {canonical(config, agent) for agent in agents if agent}
    if len(named | ({owner} if owner else set())) > 1:
        return True
    expected = {
        "event_id": event_id, "queue_event_id": event_id,
        "task_id": expected_tid, "workspace_task_id": expected_tid,
        "task_generation": intent.get("task_generation"),
        "workspace_mode": "isolated_worktree",
        "workspace_path": lease.get("path"), "workspace_branch": lease.get("branch"),
        "workspace_repository_id": lease.get("repository_id"),
        "workspace_source_root": lease.get("source_root"),
        "workspace_base_ref": lease.get("base_ref"), "status_root": _status_root(config),
    }
    path_fields = {"workspace_path", "workspace_source_root", "status_root"}
    for source in layers:
        for field, value in expected.items():
            actual = source.get(field)
            if actual in (None, "") or value in (None, ""):
                continue
            if field in path_fields:
                if not isinstance(actual, str) or not isinstance(value, str):
                    return True
                try:
                    if Path(actual).resolve() != Path(value).resolve():
                        return True
                except (OSError, TypeError):
                    return True
            elif field == "task_generation":
                if isinstance(actual, bool) or not str(actual).isdecimal() or str(actual) != str(value):
                    return True
            elif not isinstance(actual, str) or actual != str(value):
                return True
    return False


def _run_exit_proven(
    config: dict[str, Any], state: Mapping[str, Any], event_id: str,
    intent: Mapping[str, Any], run: str, lease: Mapping[str, Any],
    *, record: Mapping[str, Any] | None = None,
) -> bool:
    """True if run's own record matches this delivery and shows it exited."""
    worker = (state.get("workers") or {}).get(run)
    if not isinstance(worker, Mapping):
        return False
    expected_tid = str(lease.get("task_id") or intent.get("task_id") or "")
    if _delivery_contradicts(
        config, lease, event_id, intent, worker,
        record=record, expected_task_id=expected_tid,
    ):
        return False
    canonical = _supervisor_module().canonical_agent_name
    agent = str(worker.get("logical_agent_id") or worker.get("agent_id") or "")
    return bool(
        _worker_shows_exit(config, worker, run)
        and worker.get("queue_event_id") == event_id
        and worker.get("task_id") == intent.get("task_id")
        and agent
        and canonical(config, agent) == canonical(config, str(intent.get("target_agent") or ""))
        and (record is None or not _delivery_has_active_or_unreleased_layer(record))
        and not _record_has_live_pid(record)
    )


def _identity_contradicts(config: dict[str, Any], record: Any, actor: str = "") -> bool:
    """True if a record names unreadable or two runs, or an owner other than actor.

    Without ``actor`` the owners named by its layers only have to agree.
    """
    runs = _run_names(record, "run_id", "lease_owner", "active_run_id")
    if runs is None or len(runs) > 1:
        return True
    canonical = _supervisor_module().canonical_agent_name
    owners = {actor} if actor else set()
    for layer in _record_layers(record):
        for owner in (layer.get("owner"), _layer(layer.get("task")).get("owner")):
            if owner in (None, ""):
                continue
            if not isinstance(owner, str):
                return True
            owners.add(canonical(config, owner))
    return len(owners) > 1


def _worker_shows_exit(config: dict[str, Any], worker: Any, run: str) -> bool:
    """True if worker is run's own consistent record and shows that it exited."""
    return bool(
        isinstance(worker, Mapping)
        and worker.get("run_id") == run
        and not _identity_contradicts(config, worker)
        and _run_names(worker, "run_id", "lease_owner", "active_run_id") == {run}
        and str(worker.get("status") or "") in _EXITED_WORKER_STATUSES
        and not _worker_has_active_layer(worker, _EXITED_WORKER_STATUSES)
        and not _record_has_live_pid(worker)
    )


def _duplicate_wake_holder(record: Any) -> str | None:
    """The run a skipped duplicate wake deferred to, if the record held nothing."""
    if (
        _checked_record_layers(record) is None
        or record.get("status") != "completed"
        or record.get("skip_reason") != "task_already_active"
        or _has_lease_trace(record)
        or _record_has_live_pid(record)
        or _delivery_has_active_or_unreleased_layer(record)
        or _run_names(record, "lease_owner", "run_id", "retry_parent_run_id", "approval_parent_run_id")
    ):
        return None
    holders = _run_names(record, "active_run_id") or set()
    return next(iter(holders)) if len(holders) == 1 else None


def _holder_run_ended(
    config: dict[str, Any], state: Mapping[str, Any], task_id: str, run: str,
    records: Mapping[str, Any], lease: Mapping[str, Any],
) -> bool:
    """True if run held this task's lease and is shown to have ended.

    Its own exit record, or else a delivery that records the lease it held:
    another skipped wake naming the same run proves nothing.
    """
    worker = (state.get("workers") or {}).get(run)
    if worker is not None:
        return _worker_shows_exit(config, worker, run) and worker.get("task_id") == task_id
    for event_id, record in records.items():
        if _run_names(record, "lease_owner", "run_id") != {run}:
            continue
        intent = _delivery_intent(record)
        if intent is None or intent.get("task_id") != task_id:
            continue
        refusal, exited = _prior_run_state(config, state, event_id, record, lease)
        if not refusal and exited:
            return True
    return False


def _unreleased_delivery(
    config: dict[str, Any], state: Mapping[str, Any], task_id: str, worktree_path: Path,
) -> bool:
    """True if a delivery of this task or checkout holds a lease not released or shown exited.

    A retry drops the run name but keeps the lease time; its parent run's exit
    record then has to account for it.
    """
    lease = (_runtime_leases(state) or {}).get(task_id)
    lease = lease if isinstance(lease, Mapping) else {}
    touching = _activity_touching(state, task_id, worktree_path)[0]
    for event_id, record in touching.items():
        if _delivery_has_active_or_unreleased_layer(record):
            return True
        valid_released, invalid_release = _release_timestamp_state(record)
        if invalid_release:
            return True
        named = _run_names(record, "lease_owner", "run_id", "active_run_id")
        parents = _run_names(record, "retry_parent_run_id", "approval_parent_run_id")
        if named is None or parents is None or len(named) > 1:
            return True
        if valid_released:
            continue
        if holder := _duplicate_wake_holder(record):
            if not _holder_run_ended(config, state, task_id, holder, touching, lease):
                return True
            continue
        if not (named or _has_lease_trace(record)):
            continue
        if _delivery_intent(record) is None:
            return True
        refusal, exited = _prior_run_state(config, state, event_id, record, lease)
        if refusal or not exited:
            return True
    return False


def _resume_conflict_refusal(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    task_id: str,
    actor: str,
    repository_id: str,
    branch: str,
    worktree_path: Path,
    source_root: Path,
    base_ref: str,
    queue_event_id: str | None,
    delivery: Mapping[str, Any],
    generation: int,
) -> str | None:
    """Conflicts and competing writers that block every owner-WIP resume."""
    refusal = _owner_lease_refusal(
        config, state, task_id=task_id, actor=actor, repository_id=repository_id,
        branch=branch, worktree_path=worktree_path, source_root=source_root,
        base_ref=base_ref, required=False, max_generation=generation,
    )
    if refusal:
        return refusal
    events = (state.get("queue") or {}).get("events") or {}
    touching, workers = _activity_touching(state, task_id, worktree_path)
    for key, record in events.items():
        named_tasks = _delivery_task_ids(record)
        if named_tasks and key not in touching:
            continue
        status = record.get("status") if isinstance(record, Mapping) else None
        intent = _delivery_intent(record)
        if not named_tasks:
            # Possibly ours: ignored only when visibly at rest.
            # Keep ignoring unrelated completed/failed rows with malformed
            # intent lists when no live PID or valid active/future layer exists.
            completed_at_rest = False
            if status in ("completed", "failed") and not _record_has_live_pid(record):
                if _checked_record_layers(record) is None:
                    now = datetime.now(timezone.utc)
                    completed_at_rest = True
                    for idx, layer in enumerate(_record_layers(record)):
                        if (
                            bool(layer.get("active"))
                            or ("released" in layer and layer.get("released") is not True)
                            or ("status" in layer and layer.get("status") not in _AT_REST_DELIVERY_STATUSES)
                        ):
                            completed_at_rest = False
                            break
                        if idx > 0 and layer.get("lease_expires_at") not in (None, ""):
                            parsed = (
                                _parse_iso_utc(layer["lease_expires_at"])
                                if isinstance(layer["lease_expires_at"], str)
                                else None
                            )
                            if parsed is None or parsed.tzinfo is None or parsed >= now:
                                completed_at_rest = False
                                break
                        raw_rel = layer.get("lease_released_at")
                        if raw_rel not in (None, ""):
                            parsed = _parse_iso_utc(raw_rel) if isinstance(raw_rel, str) else None
                            if parsed is None or parsed.tzinfo is None or parsed > now:
                                completed_at_rest = False
                                break
                else:
                    completed_at_rest = (
                        not _delivery_has_active_or_unreleased_layer(record)
                        and not _release_timestamp_state(record)[1]
                    )
            if completed_at_rest or (
                not _record_has_live_pid(record)
                and not _delivery_has_active_or_unreleased_layer(record)
                and not _release_timestamp_state(record)[1]
                and status in ("queued", "pending")
                and (
                    _lease_released(record)
                    or _run_names(record, "lease_owner", "run_id", "active_run_id") == set()
                    and not _has_lease_trace(record)
                )
            ):
                continue
            return "queue.unidentified"
        if intent is None:
            return "queue.malformed"
        if key in touching and _identity_contradicts(config, record, actor):
            return "writer_identity_conflict"
        if (
            status not in _AT_REST_DELIVERY_STATUSES
            or _record_has_live_pid(record)
            or _delivery_has_active_or_unreleased_layer(record)
        ):
            return "queue.in_flight"
    if any(
        _worker_has_active_layer(worker, _EXITED_WORKER_STATUSES)
        for worker in workers
    ):
        return "active_worker"
    if any(_identity_contradicts(config, worker, actor) for worker in workers):
        return "writer_identity_conflict"
    if _unreleased_delivery(config, state, task_id, worktree_path):
        return "queue.unreleased_lease"
    lease = ((state.get("worker_worktrees") or {}).get("leases") or {}).get(task_id) or {}
    intent = {"task_id": task_id, "task_generation": generation}
    if queue_event_id in events:
        intent = _delivery_intent(events[queue_event_id])
    if (
        intent is None
        or intent.get("task_id") != task_id
        or intent.get("task_generation") != generation
        or _delivery_contradicts(
            config, lease, str(queue_event_id or ""), intent, delivery,
            record=events.get(queue_event_id) if isinstance(events, Mapping) else None,
            owner=actor, max_generation=generation, expected_task_id=task_id,
        )
    ):
        return "delivery.identity"
    leased_id = str(lease.get("last_queue_event_id") or "")
    if leased_id not in events:
        return None
    record = events[leased_id]
    intent = _delivery_intent(record)
    if intent is None:
        return "queue.intent"
    target = str(intent.get("target_agent") or "")
    if intent.get("task_id", task_id) != task_id or (
        target and _supervisor_module().canonical_agent_name(config, target) != actor
    ):
        return "writer_identity_conflict"
    named = _run_names(record, "lease_owner", "run_id", "active_run_id")
    if named is None:
        return "queue.run_identity"
    leased = [
        worker for run, worker in (state.get("workers") or {}).items()
        if isinstance(worker, Mapping)
        and (
            run in named
            or bool(_record_run_ids(worker) & named)
            or leased_id in _record_event_ids(worker)
        )
    ]
    if any(
        _delivery_contradicts(
            config, lease, leased_id, intent, worker,
            record=record, owner=actor, max_generation=generation, expected_task_id=task_id,
        )
        for worker in leased or [{}]
    ):
        return "writer_identity_conflict"
    refusal, exited = _prior_run_state(config, state, leased_id, record, lease)
    if refusal:
        return refusal
    if not exited and (
        _has_launch_trace(record)
        or (
            _layer(lease.get("prelaunch_admission")).get("event_id") == leased_id
            and _layer(lease.get("prelaunch_admission")).get("prior_event_id")
        )
    ):
        if not _is_verified_prelaunch_retry(
            config, state, leased_id, record, lease,
            queue_event_id=queue_event_id, actor=actor, task_id=task_id,
            generation=generation, require_prior_exit=False,
        ):
            return "writer_exit_unproven"
    return None


def _worktree_has_live_process(worktree_path: Path) -> bool:
    """False only if no process can be shown or suspected to use this checkout."""
    try:
        root = worktree_path.resolve()
        gitdir = Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip()).resolve()
        _scan_process_users((str(root), str(gitdir)), prefix="checkout")

        # Walk the disk, not git's listing: ignored files and nested
        # repositories can be held open for writing too.
        for top in (root, gitdir):
            _lease_every_file(top, prefix="checkout")
        return False
    except (OSError, RuntimeError):
        return True


_GIT_REDIRECT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
)


# Overrides diff.ignoreSubmodules and .gitmodules, which hide submodule changes.
_FULL_STATUS = ("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")


def _check_visible_index(worktree_path: Path, *, index: Path | None = None) -> None:
    """Refuse state in which git status cannot be trusted to show every change."""
    if any(name in os.environ for name in _GIT_REDIRECT_ENV):
        raise RuntimeError("git_env_override")
    entries = _index_git(worktree_path, "ls-files", "-v", "-z", index=index).split("\0")[:-1]
    # Lower-case tags are assume-unchanged, "S" is skip-worktree.
    if any(not entry.startswith(("H ", "M ")) for entry in entries):
        raise RuntimeError("index_hidden_entries")
    _check_submodules(worktree_path, index=index)


def _check_submodules(worktree_path: Path, *, index: Path | None = None) -> None:
    """WIP archives cannot hold submodule content, so it must provably be unchanged.

    Recurses because config inside a submodule can hide its own submodules.
    """
    for entry in _index_git(worktree_path, "ls-files", "--stage", "-z", index=index).split("\0")[:-1]:
        fields, name = entry.split("\t", 1)
        mode, oid, _ = fields.split()
        if mode != "160000":
            continue
        path = worktree_path / name
        if first_symlink_component(path) is None and (
            not os.path.lexists(path) or (path.is_dir() and not any(path.iterdir()))
        ):
            continue
        if first_symlink_component(path) is not None or not (path / ".git").exists():
            raise RuntimeError(f"submodule_unverifiable: {name}")
        _check_visible_index(path)
        if _index_git(path, "rev-parse", "HEAD").strip() != oid or _index_git(path, *_FULL_STATUS):
            raise RuntimeError(f"submodule_changes: {name}")


def _check_git_state(worktree_path: Path, gitdir: Path) -> None:
    """No unfinished git operation, index lock or unmerged entry."""
    _check_index_operation(gitdir)
    if os.path.lexists(gitdir / "index.lock"):
        raise RuntimeError("index_lock")
    if _index_git(worktree_path, "ls-files", "-u"):
        raise RuntimeError("unmerged_index")


def _check_no_git_activity(worktree_path: Path) -> None:
    """The cheap last look before a write or removal: processes, then git state.

    Per-file checks and identity stamps take long enough for a process or a git
    operation to start unseen, and neither changes any file they compare.
    """
    root = worktree_path.resolve()
    gitdir = Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip()).resolve()
    _scan_process_users((str(root), str(gitdir)), prefix="checkout")
    _check_git_state(worktree_path, gitdir)


def _check_quiet_checkout(worktree_path: Path) -> None:
    gitdir = Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip())
    _check_git_state(worktree_path, gitdir)
    if _worktree_has_live_process(worktree_path):
        raise RuntimeError("live_process")
    _check_no_git_activity(worktree_path)


def _check_checkout_clean_state(worktree_path: Path, *, include_leases: bool = True) -> None:
    """Verify visible index, submodules, no unfinished git op, unmerged entries, or live users."""
    _check_visible_index(worktree_path)
    if include_leases:
        _check_quiet_checkout(worktree_path)
    else:
        _check_no_git_activity(worktree_path)


def _path_stamp(path: Path) -> tuple[Any, ...]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return (str(path),)
    return (
        str(path), info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _tree_stamp(root: Path) -> tuple[Any, ...]:
    """Identity of an archive and everything in it; links are never followed."""
    def fail(error: OSError) -> None:
        raise error

    paths = [root]
    if os.path.lexists(root):
        for top, dirs, files in os.walk(root, onerror=fail):
            paths.extend(Path(top) / name for name in (*dirs, *files))
    return tuple(_path_stamp(path) for path in sorted(paths))


def _checkout_stamp(worktree_path: Path) -> tuple[Any, ...]:
    """Identity of HEAD, the index and every dirty path, without reading content.

    ctime is included, so a change that is later undone still differs.
    """
    paths = [
        worktree_path / name.rstrip("/")
        for entry in _git_porcelain_z_entries(worktree_path)
        for name in (entry["path"], entry.get("orig_path"))
        if name
    ]
    for path in list(paths):
        if path.is_dir() and not path.is_symlink():
            paths.extend(sorted(path.rglob("*")))
    return (
        _index_git(worktree_path, "rev-parse", "--symbolic-full-name", "HEAD"),
        _index_git(worktree_path, "rev-parse", "HEAD"),
        _index_git(worktree_path, "ls-files", "-v", "--stage", "-z"),
        tuple(_path_stamp(path) for path in paths),
    )


def _seal(worktree_path: Path, archive_dir: Path | None = None) -> tuple[Any, ...]:
    """What a verification covered: the checkout and, if given, its archive."""
    return (
        _checkout_stamp(worktree_path),
        _tree_stamp(archive_dir) if archive_dir is not None else (),
    )


def _stable_read(
    worktree_path: Path, read: Callable[[], Any], *, archive_dir: Path | None = None,
) -> Any:
    """Return read() only if the checkout stayed quiet and unchanged throughout.

    A per-file read cannot see a change to a file it has already passed, so
    writers, git state and every identity are checked again after the last one.
    ``archive_dir`` must stay unchanged over the same span.
    """
    before = _seal(worktree_path, archive_dir)
    result = read()
    _check_quiet_checkout(worktree_path)
    if _seal(worktree_path, archive_dir) != before:
        raise RuntimeError("checkout_changed_during_verification")
    return result


def _checkout_writer_refusal(
    config: dict[str, Any], state: Mapping[str, Any], *, task_id: str, worktree_path: Path,
) -> str | None:
    """Why a writer may still hold this task or path, however clean the tree is."""
    if refusal := _conflicting_lease_refusal(
        state, task_id=task_id, worktree_path=worktree_path,
    ):
        return refusal
    events, workers = _activity_touching(state, task_id, worktree_path)
    if any(
        _worker_has_active_layer(worker, _QUIESCENT_WORKER_STATUSES)
        for worker in workers
    ) or any(
        _paths_overlap(worktree_path, active)
        for active in active_worker_workspace_roots(config, state)
    ):
        return "active_worker"
    if any(
        _layer(record).get("status") not in _AT_REST_DELIVERY_STATUSES
        or _record_has_live_pid(record)
        or _delivery_has_active_or_unreleased_layer(record)
        for record in events.values()
    ):
        return "queue.in_flight"
    if _unreleased_delivery(config, state, task_id, worktree_path):
        return "queue.unreleased_lease"
    return None


def _other_tree_writer_refusal(
    config: dict[str, Any], state: Mapping[str, Any], *,
    source_root: Path, branch: str, paths: tuple[Path, ...], selected: Path,
) -> str | None:
    """Why another registered checkout of this card may still have a writer.

    ``selected`` is judged by its own checks. A registration is this card's by
    branch family, path or gitdir name, whichever branch it is on now.
    """
    names = {path.name for path in paths}
    for admin, target, head in _task_registrations(source_root, branch, paths):
        if target is None or target == selected.resolve():
            continue
        current = head.removeprefix("ref: refs/heads/")
        # A numbered name (<slug>1) stays this card's even where another card
        # is called exactly that: neither branch nor card list tells them apart.
        if not (
            task_branch_matches(current, branch)
            or target in paths
            or _gitdir_named_for(admin.name, names)
            or not current.startswith("task/")
        ):
            continue
        if any(
            _paths_overlap(target, active)
            for active in active_worker_workspace_roots(config, state)
        ):
            return f"active_worker: {target}"
        if _checkout_gone(target):
            _scan_process_users((str(target),), prefix="checkout")
        elif _worktree_has_live_process(target):
            return f"live_process: {target}"
    return None


def _branch_version(name: str, canonical_branch: str) -> int | None:
    if not task_branch_matches(name, canonical_branch):
        return None
    # The unnumbered branch is version 1.
    return int(name[len(canonical_branch) + 2:] or 1)


def _branch_continues_lease(
    candidate_path: Path,
    recorded_branch: str,
    task_branch: str,
    *,
    require_ahead: bool,
    required_commits: tuple[str, ...] = (),
) -> bool:
    """True if candidate_path stays on or legitimately continues recorded_branch."""
    current = _index_git(candidate_path, "branch", "--show-current").strip()
    older = _branch_version(recorded_branch, task_branch)
    newer = _branch_version(current, task_branch)
    if older is None or newer is None:
        return False
    if current != recorded_branch:
        if newer <= older:
            return False
        ref = f"refs/heads/{recorded_branch}"
        if not _resolve_direct_branch_ref(candidate_path, ref):
            ref = f"refs/remotes/origin/{recorded_branch}"
            if not _resolve_direct_branch_ref(candidate_path, ref):
                return False
        ahead, behind = (
            _index_git(candidate_path, "rev-list", "--count", span).strip()
            for span in (f"{ref}..HEAD", f"HEAD..{ref}")
        )
        if behind != "0" or (require_ahead and ahead == "0"):
            return False
    for commit in required_commits:
        if (
            commit
            and _index_git(candidate_path, "rev-list", "--count", f"HEAD..{commit}").strip() != "0"
        ):
            return False
    return True


def _lease_branch_still_holds(leased: Path, recorded: str, branch: str) -> bool:
    """True if the checkout is on its recorded branch, or continued it on -vN.

    A branch the lease does not name yet counts only when it has a higher number
    and carries commits on top of the recorded one. Renaming proves nothing.
    """
    return _branch_continues_lease(leased, recorded, branch, require_ahead=True)


def _original_checkout_refusal(
    config: dict[str, Any], state: Mapping[str, Any], *, task_id: str,
    repository_id: str, source_root: Path, branch: str, requested: Path | None,
    owner_dispatch: bool,
) -> str | None:
    """Why the leased checkout may not be left behind for another or a new one.

    A lease whose checkout is used again is judged with that checkout. Before
    it is replaced or rebuilt, its evidence must be complete and consistent.
    """
    if owner_dispatch and (refusal := _conflicting_lease_refusal(
        state, task_id=task_id, worktree_path=requested,
    )):
        return refusal
    leases = (state.get("worker_worktrees") or {}).get("leases") or {}
    lease = leases.get(task_id)
    if lease is None:
        return None
    lease_layers = _checked_record_layers(lease)
    if lease_layers is None:
        return "lease"
    lease_ids, lease_malformed = _extract_layer_task_ids(*lease_layers)
    if lease_malformed or (lease_ids and lease_ids != {task_id}):
        return "lease.task_id"
    for field, expected in (
        ("task_id", task_id), ("workspace_task_id", task_id), ("repository_id", repository_id),
    ):
        if str(lease.get(field) or expected) != expected:
            return f"lease.{field}"
    for layer in lease_layers:
        raw_task = layer.get("task")
        if raw_task is not None and not isinstance(raw_task, Mapping):
            return "lease.task"
        for field in ("repository_id", "workspace_repository_id"):
            val = layer.get(field)
            if val not in (None, "") and (not isinstance(val, str) or val != repository_id):
                return "lease.repository_id"
    recorded = Path(str(lease.get("path") or "")).expanduser()
    if not recorded.is_absolute() or first_symlink_component(recorded) is not None:
        return "lease.path"
    leased = recorded.resolve()
    if leased in {source_root.resolve(), Path(_status_root(config))}:
        return "lease.shared_root"
    recorded_branch = str(lease.get("branch") or "")
    for layer in lease_layers:
        for field in ("path", "workspace_path"):
            val = layer.get(field)
            if val in (None, ""):
                continue
            if not isinstance(val, str):
                return f"lease.{field}"
            try:
                if Path(val).resolve() != leased:
                    return f"lease.{field}"
            except (OSError, TypeError, ValueError):
                return f"lease.{field}"
        for field in ("branch", "workspace_branch"):
            val = layer.get(field)
            if val in (None, ""):
                continue
            if not isinstance(val, str):
                return f"lease.{field}"
            if recorded_branch:
                if val != recorded_branch:
                    return f"lease.{field}"
            elif not task_branch_matches(val, branch):
                return f"lease.{field}"
    if owner_dispatch and (refusal := _conflicting_lease_refusal(
        state, task_id=task_id, worktree_path=leased,
    )):
        return refusal
    present = _present_lease_path(lease, repository_id) is not None
    if present and requested in (None, leased):
        if recorded_branch and not _lease_branch_still_holds(leased, recorded_branch, branch):
            return "lease.branch"
        return None
    if refusal := _conflicting_lease_refusal(
        state, task_id=task_id, worktree_path=leased,
    ):
        return refusal
    if refusal := _checkout_writer_refusal(
        config, state, task_id=task_id, worktree_path=leased,
    ):
        return refusal
    leased_branch = recorded_branch or branch
    if not task_branch_matches(leased_branch, branch):
        return "lease.branch"
    if present:
        validate_worker_workspace_binding(source_root, leased, expected_branch=leased_branch)
        if recorded_branch and not _lease_branch_still_holds(leased, recorded_branch, branch):
            return "lease.branch"
        _check_visible_index(leased)
        _check_quiet_checkout(leased)
        if requested is not None and requested != leased:
            if _classify_worktree_path_dirt(leased)[0] == "real":
                return f"leased checkout {leased} still holds uncommitted work"
            leased_current = _index_git(leased, "branch", "--show-current").strip()
            leased_head = _index_git(leased, "rev-parse", "--verify", "HEAD^{commit}").strip()
            if not _branch_continues_lease(
                requested, leased_current, branch,
                require_ahead=False, required_commits=(leased_head,),
            ):
                return "lease.branch"
            if (
                recorded_branch
                and recorded_branch != leased_current
                and not _branch_continues_lease(
                    requested, recorded_branch, branch,
                    require_ahead=False, required_commits=(leased_head,),
                )
            ):
                return "lease.branch"
        return None
    # Gone is different from moved: Git still knows where a moved checkout is.
    registrations = _task_registrations(source_root, branch, (leased,))
    registered = any(target == leased for _, target, _ in registrations)
    for admin, target, head in registrations:
        if target is None:
            return "leased_checkout_unverifiable"
        if not _checkout_gone(target):
            if target != leased:
                return "leased_checkout_moved"
        elif target == leased:
            # A detached or switched HEAD may be the only name of its commits.
            if head != f"ref: refs/heads/{leased_branch}":
                return "leased_checkout_branch"
            _check_orphaned_gitdir(source_root, admin)
        elif not registered:
            # Possibly this checkout, moved and then removed, unless it is
            # plainly on another task's branch.
            name = head.removeprefix("ref: refs/heads/")
            if name == head or task_branch_matches(name, branch):
                return "leased_checkout_unverifiable"
    _scan_process_users((str(leased),), prefix="leased_checkout")
    if (
        requested is not None
        and recorded_branch
        and not _branch_continues_lease(requested, recorded_branch, branch, require_ahead=False)
    ):
        return "lease.branch"
    return None


def _owner_dispatch_safety_refusal(
    config: dict[str, Any], state: Mapping[str, Any], *,
    task_id: str, branch: str, worktree_path: Path,
) -> str | None:
    """Why this checkout must be left alone: no repair, cleanup or dispatch.

    Distinct from "owner WIP resume does not apply", after which the ordinary
    refresh may still repair a checkout that nobody else can be writing.
    """
    try:
        _check_visible_index(worktree_path)
        if refusal := _checkout_writer_refusal(
            config, state, task_id=task_id, worktree_path=worktree_path,
        ):
            return refusal
        if _git_porcelain_z_entries(worktree_path):
            lease = (state.get("worker_worktrees") or {}).get("leases", {}).get(task_id)
            if isinstance(lease, Mapping) and lease.get("branch") and lease["branch"] != branch:
                return "lease.branch"
        _check_quiet_checkout(worktree_path)
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)
    return None


def _bounded_file_digest(path: Path, limit: int) -> tuple[str, int, int]:
    """(sha256, mode, size) of a regular file, streamed and never past limit."""
    if first_symlink_component(path) is not None:
        raise RuntimeError("wip_symlink")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("wip_not_regular_file")
        digest, size = hashlib.sha256(), 0
        while limit <= 0 or info.st_size <= limit:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                return digest.hexdigest(), stat.S_IMODE(info.st_mode), size
            size += len(chunk)
            digest.update(chunk)
            if 0 < limit < size:
                break
    raise RuntimeError("wip_too_large")


def _owner_wip_limits(config: dict[str, Any]) -> tuple[int, int]:
    settings = worktree_cleanup_settings(config)
    return (
        int(settings["archive_max_file_bytes"]),
        int(settings["archive_max_total_bytes"]),
    )


def _owner_wip_snapshot(
    config: dict[str, Any], worktree_path: Path, branch: str, artifacts: list[str],
) -> tuple[str, str]:
    """Validate scope, branch, processes and git state; return (HEAD, WIP digest)."""
    return _stable_read(
        worktree_path, lambda: _read_owner_wip(config, worktree_path, branch, artifacts),
    )


def _read_owner_wip(
    config: dict[str, Any], worktree_path: Path, branch: str, artifacts: list[str],
) -> tuple[str, str]:
    _check_visible_index(worktree_path)
    if _index_git(worktree_path, "symbolic-ref", "--short", "HEAD").strip() != branch:
        raise RuntimeError("branch_changed")
    _check_quiet_checkout(worktree_path)
    max_file, max_total = _owner_wip_limits(config)
    staged = _index_git(
        worktree_path, "diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z",
        "--ignore-submodules=none",
    )
    digest, total = hashlib.sha256(f"{branch}\0{staged}".encode("utf-8", "surrogateescape")), 0

    def blob_size(oid: str) -> int:
        if not oid.strip("0"):
            return 0
        size = int(_index_git(worktree_path, "cat-file", "-s", oid))
        if 0 < max_file < size:
            raise RuntimeError("wip_too_large")
        return size

    for fields in staged.split("\0")[:-1:2]:
        if "160000" in fields.lstrip(":").split()[:2]:
            raise RuntimeError("wip_submodule")
        blob_size(fields.split()[2])
        total += blob_size(fields.split()[3])
    unstaged = _index_git(worktree_path, "diff", "--raw", "--no-abbrev", "--no-renames", "-z")
    for fields in unstaged.split("\0")[:-1:2]:
        blob_size(fields.split()[2])
    for entry in sorted(
        _git_porcelain_z_entries(worktree_path),
        key=lambda item: (item["path"], item.get("orig_path") or "", item["status"]),
    ):
        code, name = entry["status"], entry["path"]
        if (
            "U" in code or code in _UNMERGED_PORCELAIN_STATUSES
            or not _task_artifact_covers(artifacts, name)
        ):
            raise RuntimeError("wip_out_of_scope")
        orig = entry.get("orig_path")
        if "orig_path" in entry or set(code) & {"R", "C"}:
            if not isinstance(orig, str) or not _task_artifact_covers(artifacts, orig):
                raise RuntimeError("wip_out_of_scope")
        content, mode, size = "", 0, 0
        if os.path.lexists(worktree_path / name):
            content, mode, size = _bounded_file_digest(worktree_path / name, max_file)
        total += size
        digest.update(
            f"\0{code}\0{name}\0{orig or ''}\0{mode}\0{content}".encode("utf-8", "surrogateescape")
        )
    if 0 < max_total < total:
        raise RuntimeError("wip_too_large")
    return _index_git(worktree_path, "rev-parse", "HEAD").strip(), digest.hexdigest()


def _bounded_git_bytes(worktree_path: Path, args: list[str], limit: int | None) -> bytes:
    """Raw git output, stopping git as soon as it exceeds limit bytes."""
    output = bytearray()
    with subprocess.Popen(
        ["git", "-C", str(worktree_path), *args],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        while chunk := proc.stdout.read(64 * 1024):
            output += chunk
            if limit is not None and len(output) > limit:
                proc.kill()
                raise RuntimeError("wip_too_large")
    if proc.returncode:
        raise RuntimeError("wip_git_failed")
    return bytes(output)


# Archived patches must restore with `git apply`: no textconv, external diff,
# colour or diff.* setting may rewrite them.
_RAW_DIFF = (
    "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
    "-c", "diff.suppressBlankEmpty=false",
    "diff", "--binary", "--no-textconv", "--no-ext-diff", "--no-color", "--unified=3",
    "--submodule=short", "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/",
)
_PATCH_COMMANDS = (
    ("diff.patch", _RAW_DIFF),
    ("diff-staged.patch", (*_RAW_DIFF, "--cached")),
)


def _staged_patch_restores_index(worktree_path: Path, patch: bytes) -> bool:
    """True if HEAD plus the patch rebuilds every staged blob and mode."""
    with tempfile.TemporaryDirectory() as scratch:
        index, patch_file = Path(scratch) / "index", Path(scratch) / "staged.patch"
        _index_git(worktree_path, "read-tree", "HEAD", index=index)
        if patch:
            patch_file.write_bytes(patch)
            _index_git(
                worktree_path, "apply", "--cached", "--whitespace=nowarn", str(patch_file),
                index=index,
            )
        listing = ("ls-files", "--stage", "-z")
        return _index_git(worktree_path, *listing, index=index) == _index_git(worktree_path, *listing)


def _owner_archive_matches(
    config: dict[str, Any], archive_dir: Path, worktree_path: Path,
) -> bool:
    """True only if the archive is intact and equals the current WIP."""
    try:
        before = _tree_stamp(archive_dir)
        return (
            _compare_owner_archive(config, archive_dir, worktree_path)
            and _tree_stamp(archive_dir) == before
        )
    except OSError:
        return False


def _compare_owner_archive(
    config: dict[str, Any], archive_dir: Path, worktree_path: Path,
) -> bool:
    try:
        root = _worktree_archive_root(config).resolve()
        if (
            first_symlink_component(archive_dir) is not None
            or archive_dir.resolve() == root or not archive_dir.resolve().is_relative_to(root)
        ):
            return False
        manifest = json.loads((archive_dir / "manifest.json").read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or manifest.get("complete") is not True
            or manifest.get("worktree_path") != str(worktree_path)
            or not all(
                isinstance(manifest.get(key), dict)
                for key in ("file_checksums", "file_modes", "archive_checksums")
            )
            or not all(
                isinstance(manifest.get(key), list)
                and all(isinstance(item, str) for item in manifest[key])
                for key in ("deleted_files", "untracked_paths")
            )
        ):
            return False
        checksums, modes = manifest["file_checksums"], manifest["file_modes"]
        max_file, max_total = _owner_wip_limits(config)
        sizes = [
            (archive_dir / name).lstat().st_size
            for name in ("status.txt", "diff.patch", "diff-staged.patch", "untracked-files.txt")
        ]
        for name in checksums:
            size = (archive_dir / "files" / name).lstat().st_size
            if 0 < max_file < size:
                return False
            sizes.append(size)
        if 0 < max_total < sum(sizes):
            return False
        problem, patches = _verify_archive_payloads(archive_dir, manifest)
        if problem:
            return False
        for name, args in _PATCH_COMMANDS:
            if _bounded_git_bytes(worktree_path, [*args], len(patches[name])) != patches[name]:
                return False
        if not _staged_patch_restores_index(worktree_path, patches["diff-staged.patch"]):
            return False
        # What is deleted, present and untracked comes from the checkout, never
        # from the manifest being checked.
        dirty_entries = _git_porcelain_z_entries(worktree_path)
        dirty = {entry["path"] for entry in dirty_entries}
        for entry in dirty_entries:
            orig_path = entry.get("orig_path")
            if isinstance(orig_path, str) and orig_path and not os.path.lexists(worktree_path / orig_path):
                dirty.add(orig_path)
        present = {name for name in dirty if os.path.lexists(worktree_path / name)}
        untracked = _index_git(
            worktree_path, "ls-files", "--others", "--exclude-standard", "-z",
        ).split("\0")[:-1]
        if (
            set(checksums) != present
            or sorted(manifest["deleted_files"]) != sorted(dirty - present)
            or manifest["untracked_paths"] != untracked
            or patches["untracked-files.txt"] != "\n".join(untracked).encode("utf-8")
        ):
            return False
        return all(
            _bounded_file_digest(worktree_path / name, max_file)[:2] == (checksum, modes[name])
            for name, checksum in checksums.items()
        )
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def _preserve_owner_wip(
    config: dict[str, Any], lease: Mapping[str, Any], worktree_path: Path,
    verify: Callable[[], tuple[str, str]], snapshot: tuple[str, str],
) -> dict[str, str] | None:
    """Archive WIP before a new writer gets it; an intact equal archive is reused.

    Reuse does not depend on the lease: an admission refused after archiving
    records nothing, and must not add a copy on every retry. ``created`` marks
    an archive made by this call.
    """
    digest = snapshot[1]
    previous = lease.get("wip_resume") or {}
    root = _worktree_archive_root(config)
    candidates = [path.parent for path in sorted(root.glob("*/manifest.json"), reverse=True)]
    if previous.get("digest") == digest and previous.get("archive"):
        candidates.insert(0, Path(str(previous["archive"])))
    archive = next(
        (path for path in candidates if _owner_archive_matches(config, path, worktree_path)), None,
    )
    created = archive is None
    if archive is not None:
        with suppress(OSError):
            os.utime(archive)  # the disposal sweep drops the oldest first
    else:
        max_file, max_total = _owner_wip_limits(config)
        archive = _archive_dirty_worktree(
            worktree_path, root,
            reason="owner_wip_resume_preserve",
            max_file_bytes=max_file, max_total_bytes=max_total, bound_patches=True,
        )
        if archive is None:
            return None
        if not _owner_archive_matches(config, archive, worktree_path):
            # A mismatch may mean the source moved on, leaving this the only copy.
            # Delete it only while the source is still what was to be preserved,
            # so that retries do not pile up damaged copies.
            with suppress(OSError, RuntimeError, ValueError):
                if verify() == snapshot:
                    shutil.rmtree(archive, ignore_errors=True)
            return None
    return {"digest": digest, "archive": str(archive), "created": created}


def _same_owner_reopen_wip_may_resume(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    *,
    task_id: str | None,
    repository_id: str,
    branch: str,
    worktree_path: Path,
    target_agent: str | None,
    source_root: Path,
    base_ref: str,
    queue_event_id: str | None = None,
) -> tuple[Callable[[], tuple[str, str]], tuple[str, str]] | None:
    """Allow the original owner to continue its own dirty task-artifact WIP.

    Exact canonical facts must agree: an in-progress task with a canonical
    review-requeue record (or, with none, a committed engineering scope
    amendment and resume, or a leased same-owner writer proven to have exited,
    whose WIP is archived first) for the same generation/owner/reviewer, a
    dispatch to that owner (never the reviewer), the task's own branch and a
    lease (if any) for this very path, no other active worker or process on the
    path, no conflict or unfinished git operation, and every dirty path covered
    by the task's declared artifacts. Nothing is committed, stashed, reset or
    removed; any ambiguity fails closed.

    Returns (re-verify, snapshot) on admission so the caller can require the
    same snapshot again before handing over the lease.
    """

    if not task_id or str(request.task_id or "") != task_id:
        return None
    if str(request.reason or "") != REASON_OWNED_IN_PROGRESS:
        return None
    def mark_applicable() -> None:
        # From here a "no" is a refusal: the caller must not repair or launch.
        # Scratch-only dirt is not owner WIP and keeps its ordinary cleanup.
        try:
            dirt_kind = _classify_worktree_path_dirt(worktree_path)[0]
        except (OSError, RuntimeError):
            dirt_kind = "real"
        if dirt_kind == "real":
            request.metadata["owner_wip_resume_applies"] = True

    mark_applicable()
    lease = (state.get("worker_worktrees") or {}).get("leases", {}).get(task_id)
    try:
        status = load_status(config)
    except (RuntimeError, OSError, ValueError):
        return None
    supervisor = _supervisor_module()
    task = supervisor.task_index_from_status(config, status).get(task_id)
    if task is None or str(task.get("status") or "") != "in_progress":
        return None
    try:
        canonical_repository_id = validate_task_repository_scope(config, task)
    except (RuntimeError, ValueError):
        return None
    if canonical_repository_id != repository_id or not task_branch_matches(
        branch, worker_task_branch(config, task_id)
    ):
        return None
    record = supervisor.task_review_requeue_record(task)
    if record is not None:
        mark_applicable()
    generation = task_generation(task)
    try:
        if int(request.metadata.get("task_generation") or -1) != generation:
            return None
    except (TypeError, ValueError):
        return None
    if record is not None:
        requested = _mappings(request.metadata.get("task"))
        if requested is None:
            return None
        embedded = requested[0].get(supervisor.REVIEW_REQUEUE_INTENT_KEY)
        if isinstance(embedded, Mapping) and str(
            embedded.get("intent_id") or ""
        ) != str(record.get("intent_id") or ""):
            return None
    elif task.get(supervisor.REVIEW_REQUEUE_INTENT_KEY) is not None:
        return None
    actor = supervisor.canonical_agent_name(config, str(target_agent or ""))
    owner = supervisor.canonical_agent_name(config, str(task.get("owner") or ""))
    reviewer = supervisor.canonical_agent_name(config, str(task.get("reviewer") or ""))
    if not actor or actor != owner or actor == reviewer:
        return None
    if supervisor.task_current_dispatch_responsibility(config, task) != "owner":
        return None
    if lease is not None:
        try:
            if (
                not isinstance(lease, Mapping)
                or Path(str(lease.get("path") or "")).resolve() != worktree_path.resolve()
                or str(lease.get("repository_id") or repository_id) != repository_id
                or str(lease.get("branch") or "") != branch
            ):
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        prior = str(lease.get("last_target_agent") or "")
        if prior and supervisor.canonical_agent_name(config, prior) != actor:
            return None
    if any(
        _paths_overlap(worktree_path, active)
        for active in active_worker_workspace_roots(config, state)
    ):
        return None
    artifacts = [
        str(item).removeprefix(f"{repository_id}:") for item in (task.get("artifacts") or [])
    ]
    if not _git_dirty_entries(worktree_path):
        return None
    conflict = _resume_conflict_refusal(
        config, state, task_id=task_id, actor=actor, repository_id=repository_id,
        branch=branch, worktree_path=worktree_path, source_root=source_root,
        base_ref=base_ref, queue_event_id=queue_event_id, generation=generation,
        delivery={"task_id": request.task_id, "metadata": request.metadata},
    )
    if conflict:
        request.metadata["owner_wip_resume_refusal"] = conflict
        return None

    def verify() -> tuple[str, str]:
        return _owner_wip_snapshot(config, worktree_path, branch, artifacts)

    try:
        snapshot = verify()
    except (OSError, RuntimeError, ValueError):
        return None
    if record is None:
        # Last, so history is read only for an otherwise admissible dirty tree.
        refusal = _engineering_resume_refusal(
            config, state, task, actor=actor, repository_id=repository_id,
            branch=branch, worktree_path=worktree_path,
            source_root=source_root, base_ref=base_ref,
            queue_event_id=queue_event_id,
        )
        if refusal:
            exit_refusal = _exited_owner_resume_refusal(
                config, state, task, actor=actor, repository_id=repository_id,
                branch=branch, worktree_path=worktree_path, source_root=source_root,
                base_ref=base_ref, queue_event_id=queue_event_id,
            )
            preserved = None if exit_refusal else _preserve_owner_wip(
                config, state["worker_worktrees"]["leases"][task_id], worktree_path,
                verify, snapshot,
            )
            if preserved is None:
                request.metadata["owner_wip_resume_refusal"] = refusal
                request.metadata["exited_owner_resume_refusal"] = (
                    exit_refusal or "wip_preservation_failed"
                )
                return None
            if preserved.pop("created", False):
                request.metadata["owner_wip_new_archive"] = preserved["archive"]
            request.metadata["owner_wip_preserved"] = {**preserved, "event_id": queue_event_id}
    return verify, snapshot


def _fast_forward_would_alter_wip(
    worktree_path: Path, base_sha: str, dirty: list[str], *, include_rules: bool = True,
) -> bool:
    """True if moving HEAD to base could change or overwrite local content.

    Incoming changes to a dirty path, to ignore or attribute rules, or to a
    submodule pointer all can, even when git itself accepts the fast-forward.
    So can an incoming file or directory where an untracked or ignored one is.
    A clean checkout has no WIP for rules to reinterpret: ``include_rules``
    False asks only whether local content sits on an incoming path.
    """
    # No exclude rules: git silently overwrites ignored files.
    local = {
        name.rstrip("/") for name in os.fsdecode(_bounded_git_bytes(
            worktree_path, ["ls-files", "-z", "--others"], None,
        )).split("\0") if name
    }
    local.update(dirty)
    local_dirs = {str(parent) for name in local for parent in Path(name).parents}
    fields = os.fsdecode(_bounded_git_bytes(
        worktree_path, ["diff", "--raw", "--no-renames", "-z", "HEAD", base_sha, "--"], None,
    )).split("\0")[:-1]
    for meta, path in zip(fields[::2], fields[1::2]):
        modes = meta.lstrip(":").split()[:2]
        if include_rules and (
            "160000" in modes or Path(path).name in {".gitignore", ".gitattributes"}
        ):
            return True
        if path in local_dirs or any(
            str(part) in local for part in (Path(path), *Path(path).parents)
        ):
            return True
    return False


def _resume_owner_wip_worktree(
    worktree_path: Path, base_sha: str, *, before_merge: Callable[[], str | None] | None = None,
) -> tuple[bool, str]:
    """Reuse owner WIP untouched; only a non-overwriting fast-forward is tried.

    Autostash is explicitly disabled so git can never stash, rewrite or
    conflict-mark owner WIP. The resulting workspace is validated (no
    unmerged paths, no new stash, identical dirty set) before admission.
    """

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(worktree_path), *args],
            capture_output=True, text=True, check=False,
        )

    def snapshot() -> tuple[list[tuple[str, str, str]], str]:
        entries = sorted(
            (e["status"], e["path"], e.get("orig_path", ""))
            for e in _git_porcelain_z_entries(worktree_path)
        )
        return entries, git("stash", "list", "--format=%H").stdout

    before, stashes = snapshot()
    dirty_paths = [path for _, path, _ in before] + [orig for _, _, orig in before if orig]
    if _fast_forward_would_alter_wip(worktree_path, base_sha, dirty_paths):
        return True, "owner_wip_resumed"
    if before_merge is not None and (refusal := before_merge()):
        return False, refusal
    merged = git(
        "-c", "merge.autoStash=false", "-c", "rebase.autoStash=false",
        "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", base_sha,
    )
    after, stashes_after = snapshot()
    unmerged = git("diff", "--name-only", "--diff-filter=U").stdout.strip()
    if unmerged or stashes_after != stashes or any("U" in code for code, _, _ in after):
        return False, "owner_wip_resume_invalid_workspace"
    if after != before:
        return False, "owner_wip_resume_dirty_set_changed"
    return True, "owner_wip_resumed" if merged.returncode else "owner_wip_resumed+ff"


def _recovery_worktree_archive_root(config: dict[str, Any]) -> Path:
    """Resolve the managed archive root used for recovery WIP snapshots."""

    settings = worktree_cleanup_settings(config)
    archive_root = Path(os.path.expanduser(str(settings["archive_root"])))
    if not archive_root.is_absolute():
        archive_root = config_path(config, "status_file").parents[0] / archive_root
    return archive_root.resolve()


def _verify_archive_payloads(
    archive_dir: Path, manifest: Mapping[str, Any],
) -> tuple[str | None, dict[str, bytes]]:
    """Check every archived patch and file against the manifest."""
    checksums = manifest["file_checksums"]
    file_modes = manifest["file_modes"]
    archive_checksums = manifest["archive_checksums"]
    archived_bytes: dict[str, bytes] = {}
    for name in ("status.txt", "diff.patch", "diff-staged.patch", "untracked-files.txt"):
        payload = read_regular_file_bytes(archive_dir / name, source="recovery archive")
        if hashlib.sha256(payload).hexdigest() != archive_checksums.get(name):
            return "recovery_archive_checksum_mismatch", archived_bytes
        archived_bytes[name] = payload
    for rel_path, checksum in checksums.items():
        if (
            not isinstance(rel_path, str) or not rel_path
            or Path(rel_path).is_absolute() or ".." in Path(rel_path).parts
            or not isinstance(checksum, str) or re.fullmatch(r"[0-9a-f]{64}", checksum) is None
            or not isinstance(file_modes[rel_path], int)
        ):
            return "recovery_archive_invalid", archived_bytes
        archived = archive_dir / "files" / rel_path
        if not archived.resolve().is_relative_to((archive_dir / "files").resolve()):
            return "recovery_archive_invalid", archived_bytes
        payload, archived_stat = read_regular_file_snapshot(archived, source="recovery archive")
        if (
            hashlib.sha256(payload).hexdigest() != checksum
            or stat.S_IMODE(archived_stat.st_mode) != file_modes[rel_path]
        ):
            return "recovery_archive_checksum_mismatch", archived_bytes
    return None, archived_bytes


def _recovery_hold_prefix(worktree_path: Path) -> str:
    return f".recovery-hold-{hashlib.sha256(os.fsencode(worktree_path)).hexdigest()[:16]}-"


def _file_identity(fd: int) -> tuple[str, int]:
    digest, offset = hashlib.sha256(), 0
    while chunk := os.pread(fd, 1 << 20, offset):
        digest.update(chunk)
        offset += len(chunk)
    return digest.hexdigest(), stat.S_IMODE(os.fstat(fd).st_mode)


def _reclaim_recovery_holds(worktree_path: Path, archive_dir: Path | None) -> bool:
    """Drop earlier holds that lose nothing; True if none is left.

    A held name goes only when its content has another name or is in the
    intact archive, and nobody has it open. Anything else stays.
    """
    archived: set[tuple[str, int]] = set()
    if archive_dir is not None:
        with suppress(OSError, ValueError, KeyError, TypeError, RuntimeError):
            manifest = json.loads((archive_dir / "manifest.json").read_text(encoding="utf-8"))
            if not _verify_archive_payloads(archive_dir, manifest)[0]:
                archived = {
                    (checksum, manifest["file_modes"][name])
                    for name, checksum in manifest["file_checksums"].items()
                }
    clear = True
    for holding in worktree_path.parent.glob(f"{_recovery_hold_prefix(worktree_path)}*"):
        with suppress(OSError, RuntimeError):
            for held in (holding / "moved", holding / "source"):
                if not os.path.lexists(held):
                    continue
                with ExitStack() as guards:
                    fd = _take_write_lease(held, guards, prefix="recovery_source")
                    if os.fstat(fd).st_nlink > 1 or _file_identity(fd) in archived:
                        held.unlink()
            holding.rmdir()
        clear = clear and not os.path.lexists(holding)
    return clear


def _remove_archived_source(source: Path, holding: Path, checksum: str, mode: int) -> bool:
    """Delete source only if it is still the archived file and nobody has it.

    The write lease excludes other openers. The path is emptied by moving
    whatever it names into the hold, and only the moved file is judged, so a
    replacement is put back instead of being deleted.
    """
    held, moved = holding / "source", holding / "moved"
    os.link(source, held, follow_symlinks=False)
    removed = False
    try:
        with ExitStack() as guards:
            fd = _take_write_lease(held, guards, prefix="recovery_source")

            def archived() -> bool:
                return (
                    stat.S_ISREG(os.fstat(fd).st_mode)
                    and _file_identity(fd) == (checksum, mode)
                )

            if not archived():
                return False
            os.rename(source, moved)
            # An open already under way now waits on the lease.
            removed = (
                os.path.samestat(os.fstat(fd), moved.lstat())
                and fcntl.fcntl(fd, fcntl.F_GETLEASE) == fcntl.F_WRLCK
                and archived()
            )
            if not removed and not os.path.samestat(os.fstat(fd), moved.lstat()) and archived():
                held.unlink()  # replaced: the archive has this, and nobody has it open
    finally:
        # Anything not removed goes back, never over a new file. If it cannot,
        # the held name stays: it may be the only copy.
        if os.path.lexists(moved):
            with suppress(OSError):
                if not removed:
                    os.link(moved, source, follow_symlinks=False)
                moved.unlink()
        if os.path.lexists(held) and (
            removed
            or (os.path.lexists(source) and os.path.samestat(source.lstat(), held.lstat()))
        ):
            held.unlink()
    return removed


def _restore_would_overwrite_untracked(worktree_path: Path) -> bool:
    """True if restoring tracked paths would write over a file git does not track."""
    def names(*args: str) -> set[str]:
        return set(_index_git(worktree_path, *args, "-z").split("\0")[:-1])

    diff = ("--name-only", "--no-renames", "--ignore-submodules=none")
    tracked = names("diff", *diff) | names("diff", "--cached", *diff)
    # No exclude rules: restore overwrites ignored files too.
    others = {name.rstrip("/") for name in names("ls-files", "--others")}

    def parents(paths: set[str]) -> set[str]:
        return {str(parent) for name in paths for parent in Path(name).parents}

    return bool(
        tracked & (others | parents(others)) or others & parents(tracked)
    )


def _quarantine_recovery_worktree(
    repo_root: Path,
    worktree_path: Path,
    *,
    branch: str,
    archive_root: Path,
    task_id: str,
    repository_id: str,
    max_file_bytes: int,
    publish_archive: Callable[[dict[str, Any]], bool],
    existing_archive: Mapping[str, Any] | None = None,
    authority_refusal: Callable[[], str | None] | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Quarantine WIP without changing the committed task branch.

    The canonical recovery receipt records the complete archive BEFORE any
    source restoration. Retrying that exact binding resumes the same operation;
    ignored files, committed source, and other worktrees are never removed.
    """
    def git(*args: str, raw: bool = False) -> subprocess.CompletedProcess[Any]:
        return subprocess.run(
            ["git", "-C", str(worktree_path), *args],
            capture_output=True, text=not raw, check=False,
        )

    head = git("rev-parse", "--verify", "HEAD^{commit}")
    checked_branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
    if head.returncode or checked_branch.returncode or checked_branch.stdout.strip() != branch:
        return False, "recovery_branch_identity_mismatch", None
    current_head = head.stdout.strip()
    source_head = current_head
    binding = dict(existing_archive) if existing_archive is not None else None
    try:
        if _restore_would_overwrite_untracked(worktree_path):
            return False, "recovery_tracked_untracked_overlap", binding
        prior_archive = Path(str((binding or {}).get("archive_path") or ""))
        # At most one held file per checkout: no new attempt while one remains.
        if not _reclaim_recovery_holds(worktree_path, (
            prior_archive if binding is not None
            and prior_archive.resolve().is_relative_to(archive_root.resolve()) else None
        )):
            return False, "recovery_hold_pending", binding
        if binding is None:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            ref_slug = _task_id_slug(task_id)
            recovery_ref = f"refs/pantheon/recovery/{ref_slug}/{stamp}-{os.getpid()}-{time.time_ns()}"
            backup = subprocess.run(
                ["git", "-C", str(repo_root), "update-ref", recovery_ref, source_head, ""],
                capture_output=True, text=True, check=False,
            )
            if backup.returncode:
                return False, "recovery_branch_backup_failed", None
            archive_dir = _archive_dirty_worktree(
                worktree_path, archive_root,
                reason="recovery_uncommitted_wip_quarantine",
                max_file_bytes=max_file_bytes,
            )
            if archive_dir is None:
                return False, "recovery_wip_archive_failed", None
            binding = {
                "repository_id": repository_id,
                "workspace_path": str(worktree_path),
                "branch": branch,
                "source_head": source_head,
                "archive_path": str(archive_dir),
                "preserved_branch_ref": recovery_ref,
            }
            manifest_path = archive_dir / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest.update(preserved_branch_ref=recovery_ref, preserved_branch_head=source_head)
            durable_write_bytes(
                manifest_path,
                (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )
        else:
            source_head = str(binding.get("source_head") or "")
            archive_dir = Path(str(binding.get("archive_path") or ""))
            if (
                binding.get("repository_id") != repository_id
                or binding.get("branch") != branch
                or re.fullmatch(r"[0-9a-f]{40,64}", source_head) is None
                or Path(str(binding.get("workspace_path") or "")).resolve() != worktree_path.resolve()
                or not archive_dir.resolve().is_relative_to(archive_root.resolve())
                or archive_dir.resolve() == archive_root.resolve()
                or first_symlink_component(archive_dir) is not None
                or not str(binding.get("preserved_branch_ref") or "").startswith(
                    f"refs/pantheon/recovery/{_task_id_slug(task_id)}/"
                )
            ):
                return False, "recovery_archive_binding_mismatch", binding
            manifest = json.loads((archive_dir / "manifest.json").read_text(encoding="utf-8"))

        if not isinstance(manifest, dict) or manifest.get("complete") is not True:
            return False, "recovery_wip_archive_incomplete", binding
        if (
            manifest.get("preserved_branch_head") != source_head
            or manifest.get("preserved_branch_ref") != binding["preserved_branch_ref"]
            or Path(str(manifest.get("worktree_path") or "")).resolve() != worktree_path.resolve()
        ):
            return False, "recovery_archive_identity_mismatch", binding
        preserved = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify",
             f"{binding['preserved_branch_ref']}^{{commit}}"],
            capture_output=True, text=True, check=False,
        )
        if preserved.returncode or preserved.stdout.strip() != source_head:
            return False, "recovery_source_ref_mismatch", binding
        current_status = git("status", "--porcelain", "--untracked-files=all")
        current_diff, current_staged = (
            git(*command, raw=True) for _, command in _PATCH_COMMANDS
        )
        current_untracked = git("ls-files", "--others", "--exclude-standard", "-z")
        if any(item.returncode for item in (current_status, current_diff, current_staged, current_untracked)):
            return False, "recovery_source_read_failed", binding
        if current_head != source_head:
            # A completed quarantine may have reached the ordinary fast-forward
            # before preparation was interrupted. Validate the historical
            # archive without rewriting that legitimate committed advancement.
            # Dirty continuation still requires the exact archived source HEAD.
            ancestry = git("merge-base", "--is-ancestor", source_head, current_head)
            if current_status.stdout.strip() or ancestry.returncode != 0:
                return False, "recovery_branch_changed_after_archive", binding
        untracked_paths = manifest["untracked_paths"]
        checksums = manifest["file_checksums"]
        file_modes = manifest["file_modes"]
        archive_checksums = manifest["archive_checksums"]
        if (
            not isinstance(untracked_paths, list)
            or not isinstance(checksums, dict)
            or not isinstance(file_modes, dict)
            or not isinstance(archive_checksums, dict)
            or not all(isinstance(path, str) for path in untracked_paths)
            or len(set(untracked_paths)) != len(untracked_paths)
            or not set(untracked_paths).issubset(checksums)
            or set(file_modes) != set(checksums)
        ):
            return False, "recovery_archive_invalid", binding
        problem, archived_bytes = _verify_archive_payloads(archive_dir, manifest)
        if problem:
            return False, problem, binding
        same_snapshot = (
            current_status.stdout.encode("utf-8") == archived_bytes["status.txt"]
            and current_diff.stdout == archived_bytes["diff.patch"]
            and current_staged.stdout == archived_bytes["diff-staged.patch"]
        )
        remaining_untracked = [item for item in current_untracked.stdout.split("\0") if item]
        resumed_after_restore = (
            existing_archive is not None
            and not current_diff.stdout and not current_staged.stdout
            and set(remaining_untracked).issubset(untracked_paths)
        )
        if not same_snapshot and not resumed_after_restore:
            return False, "recovery_wip_changed_after_archive", binding
        checked_paths = list(checksums) if same_snapshot else remaining_untracked
        for rel_path in checked_paths:
            source = worktree_path / rel_path
            if not source.resolve().is_relative_to(worktree_path.resolve()):
                return False, "recovery_wip_changed_after_archive", binding
            payload, source_stat = read_regular_file_snapshot(source, source="recovery WIP")
            if (hashlib.sha256(payload).hexdigest() != checksums[rel_path]
                    or stat.S_IMODE(source_stat.st_mode) != file_modes[rel_path]):
                return False, "recovery_wip_changed_after_archive", binding
        verified_head = git("rev-parse", "HEAD")
        if verified_head.returncode or verified_head.stdout.strip() != current_head:
            return False, "recovery_branch_changed_after_archive", binding
        if not publish_archive(binding):
            return False, "recovery_archive_publication_failed", binding
        # Everything compared from here on must still be as it was when the
        # comparison ends, not just as each file was when it was read.
        sealed = _seal(worktree_path, archive_dir)
        published_manifest = json.loads((archive_dir / "manifest.json").read_text(encoding="utf-8"))
        if published_manifest != manifest or _verify_archive_payloads(archive_dir, manifest)[0]:
            return False, "recovery_archive_changed_after_publication", binding

        # Publication can block on canonical persistence and projection. A
        # source or index edit during that interval must not be overwritten by
        # restoration from the earlier archive.
        published_status = git("status", "--porcelain", "--untracked-files=all")
        published_diff, published_staged = (
            git(*command, raw=True) for _, command in _PATCH_COMMANDS
        )
        published_untracked = git("ls-files", "--others", "--exclude-standard", "-z")
        published_branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
        published_head = git("rev-parse", "HEAD")
        if any(item.returncode for item in (
            published_status, published_diff, published_staged,
            published_untracked, published_branch, published_head,
        )):
            return False, "recovery_source_read_failed", binding
        if (published_head.stdout.strip() != current_head
                or published_branch.stdout.strip() != branch):
            return False, "recovery_branch_changed_after_publication", binding
        if any(before.stdout != after.stdout for before, after in (
            (current_status, published_status), (current_diff, published_diff),
            (current_staged, published_staged), (current_untracked, published_untracked),
        )):
            return False, "recovery_wip_changed_after_publication", binding
        for rel_path in checked_paths:
            source = worktree_path / rel_path
            if not source.resolve().is_relative_to(worktree_path.resolve()):
                return False, "recovery_wip_changed_after_publication", binding
            payload, source_stat = read_regular_file_snapshot(source, source="recovery WIP")
            if (hashlib.sha256(payload).hexdigest() != checksums[rel_path]
                    or stat.S_IMODE(source_stat.st_mode) != file_modes[rel_path]):
                return False, "recovery_wip_changed_after_publication", binding

        # This restores only tracked/indexed source. Unlike removing a whole
        # worktree, it leaves ignored local files and all commits untouched.
        # Only paths that the comparison above covered are restored.
        tracked = sorted({
            name
            for scope in ((), ("--cached",))
            for name in _index_git(
                worktree_path, "diff", *scope, "--name-only", "--no-renames",
                "--ignore-submodules=none", "-z",
            ).split("\0")[:-1]
        })
        # Card and competing writers first, the checkout after them.
        if authority_refusal is not None and authority_refusal():
            return False, "recovery_authority_changed_after_publication", binding
        try:
            _check_checkout_clean_state(worktree_path, include_leases=True)
        except (OSError, RuntimeError):
            return False, "recovery_checkout_in_use", binding
        if _seal(worktree_path, archive_dir) != sealed:
            return False, "recovery_changed_during_verification", binding
        if same_snapshot and tracked:
            # Publication may have created ignored files, which neither the
            # comparisons nor the seal above cover.
            if _restore_would_overwrite_untracked(worktree_path):
                return False, "recovery_tracked_untracked_overlap", binding
            try:
                _check_no_git_activity(worktree_path)
            except (OSError, RuntimeError):
                return False, "recovery_checkout_in_use", binding
            restored = subprocess.run(
                ["git", "-C", str(worktree_path), "--literal-pathspecs", "restore",
                 f"--source={source_head}", "--staged", "--worktree",
                 "--pathspec-from-file=-", "--pathspec-file-nul"],
                input="\0".join(tracked).encode("utf-8", "surrogateescape"),
                capture_output=True, check=False,
            )
            if restored.returncode:
                return False, "recovery_wip_restore_failed", binding
        if remaining_untracked:
            # Checked once: rereading the whole archive between comparing and
            # deleting a source would leave that source unguarded meanwhile.
            if _verify_archive_payloads(archive_dir, manifest)[0]:
                return False, "recovery_archive_changed_after_publication", binding
            # Restoring took time: ask again before any source is removed.
            if authority_refusal is not None and authority_refusal():
                return False, "recovery_authority_changed_after_publication", binding
            try:
                _check_checkout_clean_state(worktree_path, include_leases=True)
            except (OSError, RuntimeError):
                return False, "recovery_checkout_in_use", binding
            def as_restored(pending: list[str]) -> bool:
                """Same registration, branch and HEAD; only ``pending`` is left."""
                try:
                    validate_worker_workspace_binding(repo_root, worktree_path, expected_branch=branch)
                except RuntimeError:
                    return False
                return (
                    _index_git(worktree_path, "symbolic-ref", "HEAD").strip() == f"refs/heads/{branch}"
                    and _index_git(worktree_path, "rev-parse", "HEAD").strip() == current_head
                    and sorted(
                        (entry["status"], entry["path"])
                        for entry in _git_porcelain_z_entries(worktree_path)
                    ) == sorted(("??", name) for name in pending)
                )

            if not as_restored(remaining_untracked):
                return False, "recovery_checkout_changed_before_removal", binding
            holding = Path(tempfile.mkdtemp(
                prefix=_recovery_hold_prefix(worktree_path), dir=worktree_path.parent,
            ))
            try:
                for position, rel_path in enumerate(remaining_untracked):
                    # Each removal is its own write: ask again, and keep what is
                    # left if authority moved or anyone is in the checkout.
                    if authority_refusal is not None and authority_refusal():
                        return False, "recovery_authority_changed_after_publication", binding
                    if not as_restored(remaining_untracked[position:]):
                        return False, "recovery_checkout_changed_before_removal", binding
                    if _tree_stamp(archive_dir) != sealed[1]:
                        return False, "recovery_archive_changed_after_publication", binding
                    # Last: git operations, locks and processes, per removal.
                    try:
                        _check_checkout_clean_state(worktree_path, include_leases=False)
                    except (OSError, RuntimeError):
                        return False, "recovery_checkout_in_use", binding
                    if not _remove_archived_source(
                        worktree_path / rel_path, holding,
                        checksums[rel_path], file_modes[rel_path],
                    ):
                        return False, "recovery_untracked_changed_after_archive", binding
            finally:
                # Fails, keeping the content, if a source could not be put back.
                with suppress(OSError):
                    holding.rmdir()
        final_status = git("status", "--porcelain", "--untracked-files=all")
        final_head = git("rev-parse", "HEAD")
        if (final_status.returncode or final_head.returncode
                or final_status.stdout.strip() or final_head.stdout.strip() != current_head):
            return False, "recovery_wip_restore_incomplete", binding
        return True, "quarantined_wip", binding
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False, "recovery_wip_archive_unavailable", binding


def worker_worktree_base_relation(worktree_path: Path, base_sha: str) -> str:
    """Describe ancestry, distinguishing a negative answer from Git failure."""

    head_contains_base = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_sha, "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if head_contains_base.returncode == 0:
        return "contains_base"
    if head_contains_base.returncode != 1:
        return "base_relation_failed"
    head_is_base_ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "HEAD", base_sha],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if head_is_base_ancestor.returncode == 0:
        return "behind_base"
    if head_is_base_ancestor.returncode != 1:
        return "base_relation_failed"
    return "diverged"


def _present_lease_path(lease: Any, repository_id: str) -> Path | None:
    """The leased checkout of this repository, unless its directory is gone."""
    if not isinstance(lease, Mapping) or not lease.get("path"):
        return None
    if str(lease.get("repository_id") or repository_id) != repository_id:
        return None
    path = Path(str(lease["path"])).expanduser()
    # An unreadable directory stays leased, so that verification refuses it.
    return None if _checkout_gone(path) else path


def _verify_leased_checkout(
    source_root: Path, leased: Path, requested: Path | None, branch: str,
) -> Path:
    """Check the original lease before any other tree is found or created."""
    if requested is not None and requested != leased.resolve():
        # Another tree may replace the lease only if nothing is left behind.
        if _classify_worktree_path_dirt(leased)[0] == "real":
            raise RuntimeError(f"leased checkout {leased} still holds uncommitted work")
        return requested
    if not leased.is_absolute() or first_symlink_component(leased) is not None:
        raise RuntimeError(f"leased checkout path cannot be trusted: {leased}")
    resolved = leased.resolve()
    validate_worker_workspace_binding(source_root, resolved, expected_branch=branch)
    return resolved


def _context_write_alias(worktree_path: Path, task_id: str | None) -> str | None:
    """Why writing the generated task brief could change another file."""
    relative = _supervisor_module()._generated_worker_task_brief_path(task_id)
    destination = worktree_path / relative
    try:
        if first_symlink_component(destination) is not None:
            return "context_destination_symlink"
        try:
            info = destination.lstat()
        except FileNotFoundError:
            info = None
        if info and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            return "context_destination_linked"
        if _index_git(worktree_path, "ls-files", "-z", "--", relative):
            return "context_destination_tracked"
    except (OSError, RuntimeError) as exc:
        return f"context_destination_unverifiable: {exc}"
    return None


def _has_task_store(config: dict[str, Any]) -> bool:
    """Whether there are cards to read at all, readable right now or not."""
    try:
        task_state_store_runtime_env(config)
    except (RuntimeError, OSError, ValueError):
        return False
    return True


def _card_authority(config: dict[str, Any], task_id: str) -> Any:
    """The canonical fields that decide who may continue a card, read afresh."""
    supervisor = _supervisor_module()
    try:
        task = supervisor.task_index_from_status(config, load_status(config)).get(task_id)
    except (RuntimeError, OSError, ValueError):
        return "unreadable" if _has_task_store(config) else "no_task_store"
    if task is None:
        return None
    return (
        task_generation(task),
        task.get(supervisor.REVIEW_REQUEUE_INTENT_KEY),
        *(task.get(key) for key in (
            "status", "owner", "reviewer", "artifacts", "waiting_for",
            "target_repo", "repository_id",
        )),
    )


def prepare_worker_workspace(
    config: dict[str, Any],
    state: dict[str, Any],
    request: DeliveryRequest,
    *,
    queue_event_id: str | None,
    target_agent: str | None,
    worker_base_snapshots: dict[str, dict[str, str]] | None = None,
) -> tuple[bool, str | None]:
    """Lease one isolated task worktree from a cycle-pinned repository base."""

    # Workspace provenance is projected from the canonical receipt, never
    # accepted as queue-supplied filesystem or cleanup authority.
    request.metadata.pop("recovery_workspace", None)
    settings = worker_worktree_settings(config)
    workspace_task_id = worker_workspace_task_id(request)
    if not workspace_task_id:
        message = "Cannot dispatch without a task-scoped isolated worktree identity."
        write_activity_log(
            config,
            {
                "type": "dispatch_blocked_worktree_lease",
                "task_id": request.task_id,
                "target_agent": target_agent,
                "queue_event_id": queue_event_id,
                "message": message,
                "refresh_status": "missing_workspace_task_id",
            },
        )
        return False, message
    events = (state.get("queue") or {}).get("events") or {}
    if queue_event_id and isinstance(events, Mapping) and queue_event_id in events:
        active_event = events[queue_event_id]
        if (
            not isinstance(active_event, Mapping)
            or any(
                active_event.get(field) is not None and not isinstance(active_event.get(field), Mapping)
                for field in ("intent", "metadata", "request_snapshot")
            )
        ):
            event_ids, event_malformed = set(), True
        else:
            nested_malformed = any(
                isinstance(active_event.get(sub), Mapping)
                and active_event[sub].get("metadata") is not None
                and not isinstance(active_event[sub].get("metadata"), Mapping)
                for sub in ("intent", "request_snapshot")
            )
            event_ids, event_malformed = _extract_layer_task_ids(*_record_layers(active_event))
            event_malformed = event_malformed or nested_malformed
        if event_malformed or (event_ids and event_ids != {workspace_task_id}):
            message = (
                f"Cannot dispatch {workspace_task_id}: queue event {queue_event_id} "
                "has contradicting or malformed task/workspace identity."
            )
            write_activity_log(
                config,
                {
                    "type": "dispatch_blocked_worktree_lease",
                    "task_id": request.task_id,
                    "workspace_task_id": workspace_task_id,
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "message": message,
                    "refresh_status": "workspace_task_id_mismatch",
                },
            )
            return False, message
    try:
        repository_id = worker_request_repository_id(config, request)
    except RuntimeError as exc:
        message = (
            f"Cannot lease isolated worker worktree for {workspace_task_id}: {exc}."
        )
        write_activity_log(
            config,
            {
                "type": "dispatch_blocked_worktree_lease",
                "task_id": request.task_id,
                "workspace_task_id": workspace_task_id,
                "target_agent": target_agent,
                "queue_event_id": queue_event_id,
                "message": message,
                "refresh_status": "delivery_repository_invalid",
            },
        )
        return False, message

    snapshot_cache = worker_base_snapshots if worker_base_snapshots is not None else {}
    base_snapshot, snapshot_error = resolve_worker_base_snapshot(
        config,
        repository_id,
        snapshot_cache,
    )
    if base_snapshot is None:
        message = (
            f"Cannot lease isolated worker worktree for {workspace_task_id}: "
            f"{snapshot_error or 'base snapshot unavailable'}."
        )
        write_activity_log(
            config,
            {
                "type": "dispatch_blocked_worktree_lease",
                "task_id": request.task_id,
                "workspace_task_id": workspace_task_id,
                "target_agent": target_agent,
                "queue_event_id": queue_event_id,
                "message": message,
                "workspace_repository_id": repository_id,
                "refresh_status": "base_snapshot_unavailable",
            },
        )
        return False, message

    source_root = Path(base_snapshot["source_root"])
    base_ref = base_snapshot["base_ref"]
    base_sha = base_snapshot["base_sha"]
    base_fetched_at = base_snapshot["fetched_at"]
    if request.metadata.get("workspace_path"):
        status_root = config_path(config, "status_file").parents[0].resolve()
        raw_workspace_path = Path(
            os.path.expanduser(str(request.metadata["workspace_path"]))
        )
        try:
            if not raw_workspace_path.is_absolute():
                raise RuntimeError("workspace_path must be absolute")
            workspace_symlink = first_symlink_component(raw_workspace_path)
            if workspace_symlink is not None:
                raise RuntimeError(
                    f"workspace_path contains a symlink component: {workspace_symlink}"
                )
            workspace_path = raw_workspace_path.resolve()
            if workspace_path in {status_root, source_root}:
                raise RuntimeError(
                    "workspace_path resolves to the shared supervisor or repository source checkout"
                )
            validate_worker_workspace_binding(
                source_root,
                workspace_path,
                expected_branch=worker_task_branch(config, workspace_task_id),
            )
        except RuntimeError as exc:
            message = (
                f"Cannot dispatch existing workspace for {workspace_task_id}: {exc}. "
                "Refusing unregistered checkout fallback."
            )
            write_activity_log(
                config,
                {
                    "type": "dispatch_blocked_worktree_lease",
                    "task_id": request.task_id,
                    "workspace_task_id": workspace_task_id,
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "message": message,
                    "workspace_path": str(raw_workspace_path),
                    "refresh_status": "workspace_binding_rejected",
                },
            )
            return False, message
        # A bound request still goes through the same reuse/recovery checks.
        # Binding a path cannot bypass dirty-worktree admission.

    status_root = config_path(config, "status_file").parents[0].resolve()
    repo_root = source_root
    branch = worker_task_branch(config, workspace_task_id)
    worktree_path = worker_task_worktree_path(
        config,
        workspace_task_id,
        settings,
        repository_id=repository_id,
    )
    if request.metadata.get("workspace_path"):
        worktree_path = workspace_path
    reused = False
    creation_origin: str | None = None
    recovery_workspace: dict[str, str] = {}

    def refuse(status: str, message: str) -> tuple[bool, str]:
        write_activity_log(config, {
            "type": "dispatch_blocked_worktree_lease",
            "task_id": request.task_id,
            "workspace_task_id": workspace_task_id,
            "target_agent": target_agent,
            "queue_event_id": queue_event_id,
            "message": message,
            "workspace_path": str(worktree_path),
            "refresh_status": status,
        })
        return False, message

    leases = _runtime_leases(state)
    if leases is None:
        return refuse(
            "lease",
            f"Cannot lease isolated worker worktree for {workspace_task_id}: malformed worker_worktrees.",
        )

    judged_path = Path(str(_layer(leases.get(workspace_task_id)).get("path") or worktree_path))

    def lease_binding() -> Any:
        """Lease, linked deliveries and workers, and card authority, as of now.

        The card is the slow read, so it comes first: what it takes to read it
        cannot hide a later change to the lease or activity.
        """
        card = _card_authority(config, workspace_task_id)
        return (*memory_binding(), card)

    def memory_binding() -> tuple[Any, ...]:
        """The part of the binding held in memory: cheap enough to read last."""
        current = _runtime_leases(state)
        lease = None if current is None else current.get(workspace_task_id)
        queue = _layer(_layer(state.get("queue")).get("events"))
        ids = (queue_event_id, _layer(lease).get("last_queue_event_id"))
        return copy.deepcopy((
            current is None, lease, [queue.get(str(item)) for item in ids if item],
            _activity_touching(state, workspace_task_id, judged_path),
        ))

    approved_binding = lease_binding()
    # What was judged: registration/branch/HEAD, then for owner WIP the exact
    # checkout and archive. Every later write is compared against these.
    approved_identity: tuple[Any, ...] | None = None
    approved_stamp: tuple[Any, ...] | None = None
    approved_archive: tuple[Any, ...] | None = None

    def checkout_identity() -> tuple[Any, ...]:
        return _cleanup_binding(repo_root, worktree_path.resolve())

    def archive_stamp() -> tuple[Any, ...]:
        preserved = request.metadata.get("owner_wip_preserved")
        return _tree_stamp(Path(preserved["archive"])) if preserved else ()

    def handover_refusal() -> str | None:
        """Unless the approved, readable facts still hold, nothing is handed over."""
        binding = lease_binding()
        if "unreadable" in (approved_binding[-1], binding[-1]):
            return "card_unreadable"
        return None if binding == approved_binding else "lease_changed_before_handover"

    def owner_wip_holds(expected: tuple[str, str]) -> tuple[bool, bool]:
        """(checkout still as ``expected``, archive still equal to it), as of now."""
        nonlocal approved_archive
        preserved = request.metadata.get("owner_wip_preserved")
        archived = Path(preserved["archive"]) if preserved else None
        intact = unchanged = False
        try:
            sealed = archive_stamp()
            intact = not archived or _owner_archive_matches(config, archived, worktree_path)
            validate_worker_workspace_binding(repo_root, worktree_path, expected_branch=branch)
            # Last: branch, processes, git state and WIP must still hold now,
            # including anything that changed while the archive was compared.
            unchanged = wip_verify() == expected
            intact = intact and archive_stamp() == sealed
            if intact and approved_archive is None:
                approved_archive = sealed
        except (OSError, RuntimeError, ValueError):
            pass
        return unchanged, intact

    def discard_new_archive(made: str | None, expected: tuple[str, str]) -> None:
        """Drop this call's copy only if the checkout, read now, still holds it all.

        An earlier verdict is not enough: when that cannot be shown, it is kept.
        """
        if made:
            with suppress(OSError, RuntimeError, ValueError):
                if wip_verify() == expected:
                    shutil.rmtree(made, ignore_errors=True)

    def competing_writer() -> str | None:
        if request.reason == REASON_REVIEW_READY:
            return _review_competing_writer_refusal(
                config, state, task_id=workspace_task_id,
                worktree=worktree_path, queue_event_id=queue_event_id,
            )
        return _checkout_writer_refusal(
            config, state, task_id=workspace_task_id, worktree_path=worktree_path,
        )

    def action_refusal() -> str | None:
        """The last look before anything is moved, written or handed over.

        Card, lease, activity and writers are read before the slow checkout
        look and again after it; that second card read takes time too, so the
        checkout is looked at once more and memory is read last.
        """
        try:
            before = _checkout_stamp(worktree_path)
        except (OSError, RuntimeError, ValueError) as exc:
            return str(exc)
        for _ in range(2):
            if refusal := handover_refusal() or competing_writer() or checkout_moved(before):
                return refusal
        # Nothing slow is left: the linked records, lease and writers as of now.
        if memory_binding() != approved_binding[:-1]:
            return "lease_changed_before_handover"
        if refusal := competing_writer():
            return refusal
        try:
            _check_no_git_activity(worktree_path)
        except (OSError, RuntimeError) as exc:
            return str(exc)
        return None

    def checkout_moved(before: tuple[Any, ...]) -> str | None:
        """Processes, git state and the approved checkout and archive, as of now."""
        try:
            _check_checkout_clean_state(worktree_path, include_leases=True)
            validate_worker_workspace_binding(repo_root, worktree_path, expected_branch=branch)
            if approved_identity is not None and checkout_identity() != approved_identity:
                return "worktree_changed_before_handover"
            if _checkout_stamp(worktree_path) != (approved_stamp or before):
                return "worktree_changed_before_handover"
            if approved_archive is not None and archive_stamp() != approved_archive:
                return "owner_wip_archive_changed_before_handover"
        except (OSError, RuntimeError, ValueError) as exc:
            return str(exc)
        return None

    if request.reason == REASON_REVIEW_READY:
        cur_event = (state.get("queue", {}).get("events") or {}).get(queue_event_id) or {}
        if isinstance(cur_event, Mapping) and cur_event.get("status") in {"started", "waiting_approval"}:
            return False, "review_workspace_already_leased"
    owner_reason = str(request.reason or "") in {
        REASON_OWNED_READY, REASON_OWNED_IN_PROGRESS,
    }
    try:
        original_refusal = _original_checkout_refusal(
            config, state, task_id=workspace_task_id, repository_id=repository_id,
            source_root=repo_root, branch=branch,
            requested=workspace_path if request.metadata.get("workspace_path") else None,
            owner_dispatch=(request.reason != REASON_REVIEW_READY),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        original_refusal = str(exc)
    if original_refusal:
        return refuse(
            "leased_workspace_rejected",
            f"Cannot reuse task workspace for {workspace_task_id}: {original_refusal}",
        )
    leased = _present_lease_path(leases.get(workspace_task_id), repository_id)
    if leased is None:
        # Rebuild a vanished checkout from the branch its lease recorded.
        recorded = str(_layer(leases.get(workspace_task_id)).get("branch") or "")
        if recorded and not request.metadata.get("workspace_path"):
            if _resolve_direct_branch_ref(repo_root, f"refs/heads/{recorded}"):
                branch = recorded
            elif _resolve_trusted_remote_branch_ref(repo_root, recorded, base_sha):
                branch = recorded
            else:
                return refuse(
                    "leased_workspace_rejected",
                    f"Cannot rebuild vanished workspace for {workspace_task_id}: "
                    f"recorded branch {recorded} cannot be resolved locally or from origin.",
                )
        elif recorded and _resolve_direct_branch_ref(repo_root, f"refs/heads/{recorded}"):
            branch = recorded
    else:
        try:
            worktree_path = _verify_leased_checkout(
                repo_root, leased,
                workspace_path if request.metadata.get("workspace_path") else None, branch,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            return refuse(
                "leased_workspace_rejected",
                f"Cannot reuse task workspace for {workspace_task_id}: {exc}",
            )

    # A registration whose directory vanished (for example /tmp cleared by a
    # host reboot) is not a reusable workspace. Drop it so the task branch,
    # which Git keeps, is checked out again, unless its private index or a
    # process there still holds something.
    recorded_path = str(_layer(leases.get(workspace_task_id)).get("path") or "")
    if leases.get(workspace_task_id) is None:
        drop_refusal = (
            _review_competing_writer_refusal(
                config, state, task_id=workspace_task_id,
                worktree=worktree_path, queue_event_id=queue_event_id,
            )
            if request.reason == REASON_REVIEW_READY
            else _checkout_writer_refusal(
                config, state, task_id=workspace_task_id, worktree_path=worktree_path,
            )
        )
        if drop_refusal:
            return refuse(
                drop_refusal,
                f"Cannot replace vanished workspace of {workspace_task_id}: {drop_refusal}.",
            )
    try:
        _drop_missing_worktree_registrations(
            repo_root, worker_task_branch(config, workspace_task_id), branch,
            (worktree_path, *([Path(recorded_path)] if recorded_path else [])),
            leased=bool(recorded_path),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return refuse(
            "leased_workspace_rejected",
            f"Cannot replace vanished workspace of {workspace_task_id}: {exc}",
        )

    # Prefer the registered task workspace: a worker may have continued its
    # published changes on -vN while the original branch still exists elsewhere.
    existing = None
    for record in _git_worktree_records(repo_root):
        if not record.get("worktree") or Path(record["worktree"]).resolve() != worktree_path.resolve():
            continue
        try:
            validate_worker_workspace_binding(
                repo_root, worktree_path, expected_branch=branch,
            )
        except RuntimeError as exc:
            return False, f"Cannot reuse task workspace {worktree_path}: {exc}"
        branch = _worktree_record_branch(record)
        existing = worktree_path
        break
    if existing is None:
        existing = _existing_worktree_for_branch(repo_root, branch, exclude_root=True)
    if existing and _checkout_gone(existing):
        return refuse(
            "leased_workspace_rejected",
            f"Cannot reuse vanished workspace {existing} of {workspace_task_id}.",
        )
    if existing:
        worktree_path = existing
        reused = True
    # Before a checkout is reused or created, no other one of this card may
    # still be written: restarts lose the records, not the processes.
    try:
        canonical = worker_task_branch(config, workspace_task_id)
        default_path = worker_task_worktree_path(
            config, workspace_task_id, settings, repository_id=repository_id,
        )
        other_writer = _other_tree_writer_refusal(
            config, state, source_root=repo_root, branch=canonical,
            paths=tuple(
                Path(path).resolve()
                for path in (default_path, recorded_path) if path
            ),
            selected=worktree_path,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        other_writer = str(exc)
    if other_writer:
        return refuse(
            "other_checkout_in_use",
            f"Cannot dispatch {workspace_task_id} in {worktree_path}: {other_writer}.",
        )
    if worktree_path.resolve() in {status_root, repo_root.resolve()}:
        return refuse(
            "shared_checkout_rejected",
            f"Cannot dispatch {workspace_task_id} in a shared checkout: {worktree_path}.",
        )
    if not reused:
        if writer := _checkout_writer_refusal(
            config, state, task_id=workspace_task_id, worktree_path=worktree_path,
        ):
            return refuse(writer, f"Cannot create task workspace {worktree_path}: {writer}.")
        try:
            _scan_process_users((str(worktree_path),), prefix="checkout")
        except (OSError, RuntimeError) as exc:
            return refuse("live_process", f"Cannot create task workspace {worktree_path}: {exc}.")
    if existing:
        if repository_id == "pantheon" and (
            alias := _context_write_alias(worktree_path, request.task_id)
        ):
            return refuse(alias, f"Cannot write worker context in {worktree_path}: {alias}.")
        if request.reason == REASON_REVIEW_READY:
            record = (state.get("queue", {}).get("events") or {}).get(queue_event_id) or {}
            if record.get("status") in {"started", "waiting_approval"}:
                return False, "review_workspace_already_leased"
            try:
                review_gitdir = Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip())
                (review_gitdir / "index.lock").lstat()
            except FileNotFoundError:
                if writer_refusal := _review_competing_writer_refusal(
                    config, state, task_id=workspace_task_id,
                    worktree=worktree_path, queue_event_id=queue_event_id,
                ):
                    return refuse(
                        writer_refusal,
                        f"Cannot reuse review workspace {worktree_path}: {writer_refusal}.",
                    )
                try:
                    _check_visible_index(worktree_path)
                    if _index_git(worktree_path, "ls-files", "-u"):
                        raise RuntimeError("unmerged_index")
                    _check_index_operation(review_gitdir)
                except (OSError, RuntimeError) as exc:
                    return refuse(
                        str(exc),
                        f"Cannot reuse review workspace {worktree_path}: {exc}.",
                    )
                if _worktree_has_live_process(worktree_path):
                    return refuse(
                        "index_lock_in_use",
                        f"Cannot reuse review workspace {worktree_path}: index_lock_in_use.",
                    )
            except (OSError, RuntimeError) as exc:
                return refuse(
                    "index_lock_probe_failed",
                    f"Cannot reuse review workspace {worktree_path}: index_lock_probe_failed: {exc}.",
                )
        recovery_eligible = _lost_lease_replacement_may_recover_worktree(
            config, state, request,
            task_id=workspace_task_id,
            repository_id=repository_id,
            source_root=repo_root,
            branch=branch,
            worktree_path=worktree_path,
            base_ref=base_ref,
            queue_event_id=queue_event_id,
            target_agent=target_agent,
        )
        # A locked index cannot be quarantined or resumed as owner WIP.
        if recovery_eligible or request.reason == REASON_OWNED_IN_PROGRESS:
            try:
                gitdir = Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip())
                (gitdir / "index.lock").lstat()
            except FileNotFoundError:
                pass
            except (OSError, RuntimeError) as exc:
                return False, f"index_lock_probe_failed: {exc}"
            else:
                return False, "index_lock_wip_recovery_refused"
        if recovery_eligible:
            if writer_refusal := _checkout_writer_refusal(
                config, state, task_id=workspace_task_id, worktree_path=worktree_path,
            ):
                if writer_refusal == "active_worker":
                    return False, f"Cannot quarantine active worker workspace {worktree_path}."
                return False, f"Cannot quarantine recovery WIP for {workspace_task_id}: {writer_refusal}."
            try:
                _check_checkout_clean_state(worktree_path, include_leases=True)
                has_dirty = bool(_git_porcelain_z_entries(worktree_path))
            except (OSError, RuntimeError) as exc:
                return False, f"Cannot quarantine recovery WIP for {workspace_task_id}: {exc}."
            supervisor = _supervisor_module()
            status = load_status(config)
            task = supervisor.task_index_from_status(config, status).get(workspace_task_id)
            receipt = _canonical_worker_recovery_receipt(status, task) if task else None
            if receipt is None or receipt.get("receipt_id") != request.metadata.get("recovery_receipt_id"):
                return False, "Recovery receipt changed before workspace preparation."
            recovery_workspace = worker_recovery_workspace_facts(receipt.get("workspace"))
            if recovery_workspace or has_dirty:
                active_roots = active_worker_workspace_roots(config, state)
                if any(_paths_overlap(worktree_path, active) for active in active_roots):
                    return False, f"Cannot quarantine active worker workspace {worktree_path}."
                cleanup_settings = worktree_cleanup_settings(config)
                recovered, recovery_status, binding = _quarantine_recovery_worktree(
                    repo_root, worktree_path,
                    branch=branch,
                    archive_root=_recovery_worktree_archive_root(config),
                    task_id=workspace_task_id,
                    repository_id=repository_id,
                    max_file_bytes=int(cleanup_settings["archive_max_file_bytes"]),
                    existing_archive=recovery_workspace or None,
                    authority_refusal=lambda: handover_refusal() or _checkout_writer_refusal(
                        config, state, task_id=workspace_task_id, worktree_path=worktree_path,
                    ),
                    publish_archive=lambda facts: supervisor.persist_worker_recovery_workspace(
                        config,
                        task_id=workspace_task_id,
                        receipt_id=str(request.metadata["recovery_receipt_id"]),
                        expected_generation=request.metadata["task_generation"],
                        workspace=facts,
                    ),
                )
                write_activity_log(
                    config,
                    {
                        "type": "worker_recovery_workspace_quarantine",
                        "task_id": request.task_id,
                        "target_agent": target_agent,
                        "queue_event_id": queue_event_id,
                        "recovery_receipt_id": request.metadata["recovery_receipt_id"],
                        "recovery_ok": recovered,
                        "recovery_status": recovery_status,
                        "workspace": binding,
                    },
                )
                if not recovered:
                    return False, f"Cannot quarantine recovery WIP for {workspace_task_id}: {recovery_status}."
                recovery_workspace = worker_recovery_workspace_facts(binding)
    if not reused:
        if _branch_checked_out_in_root(repo_root, branch):
            message = (
                f"Cannot lease isolated worker worktree for {workspace_task_id}: "
                f"branch {branch} is currently checked out in supervisor root {repo_root}. "
                "Move the supervisor root back to dev or finish that root task branch first."
            )
            write_activity_log(
                config,
                {
                    "type": "dispatch_blocked_worktree_lease",
                    "task_id": request.task_id,
                    "workspace_task_id": workspace_task_id,
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "message": message,
                    "workspace_branch": branch,
                    "workspace_path": str(worktree_path),
                    "status_root": str(status_root),
                    "workspace_source_root": str(repo_root),
                },
            )
            return False, message
        created, error, creation_origin = _create_worker_worktree(
            repo_root,
            worktree_path,
            branch,
            base_sha,
        )
        if not created:
            message = error or f"Failed to create worker worktree for {workspace_task_id}."
            write_activity_log(
                config,
                {
                    "type": "dispatch_blocked_worktree_lease",
                    "task_id": request.task_id,
                    "workspace_task_id": workspace_task_id,
                    "target_agent": target_agent,
                    "queue_event_id": queue_event_id,
                    "message": message,
                    "workspace_branch": branch,
                    "workspace_path": str(worktree_path),
                    "status_root": str(status_root),
                    "workspace_source_root": str(repo_root),
                },
            )
            return False, message

    # Reused and recreated task branches share exactly one refresh/admission
    # policy. Only a brand-new branch created at the pinned base needs no merge.
    request.metadata.pop("owner_wip_resume_admitted", None)
    request.metadata.pop("owner_wip_resume_refusal", None)
    request.metadata.pop("exited_owner_resume_refusal", None)
    request.metadata.pop("owner_wip_preserved", None)
    request.metadata.pop("owner_wip_new_archive", None)
    request.metadata.pop("owner_wip_resume_applies", None)
    wip_verify: Callable[[], tuple[str, str]] | None = None
    wip_expected: tuple[str, str] | None = None
    refresh_status = ""
    try:
        approved_identity = checkout_identity()
        if approved_identity[1].strip() != f"refs/heads/{branch}":
            return refuse("branch_changed", f"Cannot reuse {worktree_path}: branch_changed.")
    except (OSError, RuntimeError, ValueError) as exc:
        return refuse("head_probe_failed", f"Cannot verify HEAD in {worktree_path}: {exc}.")
    if reused or creation_origin != "base_snapshot":
        non_review_reuse = reused and request.reason != REASON_REVIEW_READY
        safety_refusal = _owner_dispatch_safety_refusal(
            config, state, task_id=workspace_task_id, branch=branch, worktree_path=worktree_path,
        ) if non_review_reuse else None
        admission = None
        if safety_refusal is None and reused and not recovery_workspace:
            admission = _same_owner_reopen_wip_may_resume(
                config, state, request,
                task_id=workspace_task_id,
                repository_id=repository_id,
                branch=branch,
                worktree_path=worktree_path,
                target_agent=target_agent,
                source_root=repo_root,
                base_ref=base_ref,
                queue_event_id=queue_event_id,
            )
        unchanged = intact = False
        sealed_before, drift = None, None
        if reused and not admission:
            try:
                sealed_before = _checkout_stamp(worktree_path)
            except (OSError, RuntimeError, ValueError):
                drift = "worktree_unverifiable"
        drift = drift or handover_refusal()
        # Archiving and reading the card took time: nothing is fast-forwarded or
        # written unless what is on disk and running still holds after both.
        if admission:
            wip_verify, (wip_head, wip_digest) = admission
            try:
                approved_stamp = _checkout_stamp(worktree_path)
            except (OSError, RuntimeError, ValueError):
                drift = drift or "worktree_unverifiable"
            unchanged, intact = owner_wip_holds((wip_head, wip_digest))
        elif not drift and reused:
            if non_review_reuse and safety_refusal is None:
                safety_refusal = _owner_dispatch_safety_refusal(
                    config, state, task_id=workspace_task_id, branch=branch,
                    worktree_path=worktree_path,
                )
            if not safety_refusal:
                try:
                    if _checkout_stamp(worktree_path) != sealed_before:
                        drift = "worktree_changed_before_refresh"
                except (OSError, RuntimeError, ValueError):
                    drift = "worktree_unverifiable"
        if drift:
            if admission:
                discard_new_archive(
                    request.metadata.pop("owner_wip_new_archive", None), (wip_head, wip_digest),
                )
            refresh_ok, refresh_status = False, drift
        elif safety_refusal:
            refresh_ok, refresh_status = False, f"skipped_dirty_worktree: {safety_refusal}"
        elif admission and not (unchanged and intact):
            discard_new_archive(
                request.metadata.pop("owner_wip_new_archive", None), (wip_head, wip_digest),
            )
            refresh_ok, refresh_status = False, "skipped_dirty_worktree: owner_wip_changed_before_refresh"
        elif admission:
            refresh_ok, refresh_status = _resume_owner_wip_worktree(
                worktree_path, base_sha, before_merge=action_refusal,
            )
            # Freshly validated by the canonical checks above and the
            # post-merge workspace validation; only then may the launch
            # dirty-tree guard admit exactly this scoped owner WIP.
            if refresh_ok:
                head = _git_resolve_commit(worktree_path, "HEAD")[0]
                wip_expected = (head if head in {wip_head, base_sha} else wip_head, wip_digest)
                request.metadata["owner_wip_resume_admitted"] = True
        elif request.metadata.pop("owner_wip_resume_applies", False):
            refresh_ok, refresh_status = False, "skipped_dirty_worktree"
        else:
            def authorize_index_lock(head: str, *, verify_git: bool = True) -> str:
                return _review_index_authority(
                    config, state, request, task_id=workspace_task_id, repository_id=repository_id,
                    source_root=repo_root, branch=branch, worktree=worktree_path, base_ref=base_ref,
                    queue_event_id=queue_event_id, target_agent=target_agent, head=head,
                    verify_git=verify_git,
                )

            def check_unlocked_review_split() -> None:
                if writer_refusal := _review_competing_writer_refusal(
                    config, state, task_id=workspace_task_id,
                    worktree=worktree_path, queue_event_id=queue_event_id,
                ):
                    raise RuntimeError(writer_refusal)
                _check_visible_index(worktree_path)
                if _index_git(worktree_path, "ls-files", "-u"):
                    raise RuntimeError("unmerged_index")
                gitdir = Path(_index_git(worktree_path, "rev-parse", "--absolute-git-dir").strip())
                _check_index_operation(gitdir)
                if _worktree_has_live_process(worktree_path):
                    raise RuntimeError("index_lock_in_use")
                _check_no_git_activity(worktree_path)

            def read_declared() -> list[str] | None:
                try:
                    row = _supervisor_module().task_index_from_status(
                        config, load_status(config),
                    ).get(workspace_task_id)
                except (RuntimeError, OSError, ValueError):
                    return None if _has_task_store(config) else []
                return _declared_card_paths(config, str(workspace_task_id or ""), row)

            refresh_ok, refresh_status = _refresh_reused_worker_worktree(
                worktree_path, base_sha, task_id=workspace_task_id, branch=branch,
                authorize_index_lock=authorize_index_lock if reused else None,
                archive_root=_worktree_archive_root(config),
                check_unlocked_split=(
                    check_unlocked_review_split
                    if reused and request.reason == REASON_REVIEW_READY
                    else None
                ),
                allow_index_split_repair=(request.reason == REASON_REVIEW_READY),
                before_merge=action_refusal,
                read_declared=read_declared,
            )
        write_activity_log(config, {
            "type": "worker_worktree_refreshed",
            "task_id": request.task_id,
            "target_agent": target_agent,
            "queue_event_id": queue_event_id,
            "workspace_branch": branch,
            "workspace_path": str(worktree_path),
            "status_root": str(status_root),
            "workspace_source_root": str(repo_root),
            "workspace_repository_id": repository_id,
            "workspace_base_ref": base_ref,
            "workspace_base_sha": base_sha,
            "refresh_ok": refresh_ok,
            "refresh_status": refresh_status,
            **({"resume_refusal": request.metadata["owner_wip_resume_refusal"]}
               if "owner_wip_resume_refusal" in request.metadata else {}),
            **({key: request.metadata[key]
                for key in ("exited_owner_resume_refusal", "owner_wip_preserved")
                if key in request.metadata}),
        })
        if refresh_ok:
            # A fast-forward is the one change the refresh may make to the
            # identity; it becomes the approved one only if it is exactly that.
            try:
                refreshed = checkout_identity()
                if (
                    refreshed[1] != approved_identity[1]
                    or refreshed[2].strip() not in {approved_identity[2].strip(), base_sha}
                ):
                    refresh_ok, refresh_status = False, "worktree_changed_during_refresh"
                else:
                    approved_identity = refreshed
                    if wip_expected is not None:
                        approved_stamp = _checkout_stamp(worktree_path)
            except (OSError, RuntimeError, ValueError):
                refresh_ok, refresh_status = False, "worktree_unverifiable"
            if not refresh_ok:
                request.metadata.pop("owner_wip_resume_admitted", None)
        if not refresh_ok and refresh_status != "skipped_non_fast_forward":
            return False, (
                f"Cannot lease isolated worker worktree for {workspace_task_id}: "
                f"worktree {worktree_path} refresh failed ({refresh_status})."
            )

    base_relation = (
        "exact_base" if not reused and creation_origin == "base_snapshot"
        else worker_worktree_base_relation(worktree_path, base_sha)
    )
    if base_relation == "base_relation_failed":
        return False, (
            f"Cannot lease isolated worker worktree for {workspace_task_id}: "
            f"worktree {worktree_path} base_relation_failed."
        )

    try:
        expected_head = _index_git(worktree_path, "rev-parse", "--verify", "HEAD^{commit}").strip()
    except (OSError, RuntimeError) as exc:
        return refuse("head_probe_failed", f"Cannot verify HEAD in {worktree_path}: {exc}.")
    generated_context = (
        _supervisor_module()._generated_worker_task_brief_path(request.task_id)
        if repository_id == "pantheon"
        else None
    )

    def pre_write_guard(*, allowed_untracked: set[str] | None = None) -> str | None:
        if writer_refusal := competing_writer():
            return writer_refusal
        try:
            _check_checkout_clean_state(worktree_path, include_leases=True)
            validate_worker_workspace_binding(repo_root, worktree_path, expected_branch=branch)
            if _index_git(worktree_path, "symbolic-ref", "--quiet", "HEAD").strip() != f"refs/heads/{branch}":
                return "branch_changed"
            if _index_git(worktree_path, "rev-parse", "--verify", "HEAD^{commit}").strip() != expected_head:
                return "head_changed"
            allowed = allowed_untracked or set()
            for entry in _git_porcelain_z_entries(worktree_path):
                if entry.get("status") != "??" or entry.get("path") not in allowed:
                    return "unexpected_dirt"
        except (OSError, RuntimeError) as exc:
            return str(exc)
        return None

    request.metadata.pop("owner_wip_resume_applies", None)
    workspace_meta_keys = (
        "workspace_mode",
        "workspace_path",
        "workspace_branch",
        "status_root",
        "workspace_source_root",
        "workspace_repository_id",
        "workspace_base_ref",
        "workspace_base_sha",
        "workspace_base_fetched_at",
        "workspace_base_relation",
    )
    context_meta_keys = ("materialized_context_files", "generated_context_files")
    had_workspace_meta = {k: request.metadata[k] for k in workspace_meta_keys if k in request.metadata}
    had_context_meta = {k: request.metadata[k] for k in context_meta_keys if k in request.metadata}
    had_context_files = list(request.context_files)

    def restore_workspace_meta() -> None:
        for k in workspace_meta_keys:
            if k in had_workspace_meta:
                request.metadata[k] = had_workspace_meta[k]
            else:
                request.metadata.pop(k, None)
        for k in context_meta_keys:
            if k in had_context_meta:
                request.metadata[k] = had_context_meta[k]
            else:
                request.metadata.pop(k, None)
        request.context_files = list(had_context_files)

    # The card is read first; the checkout is judged after it, then written.
    write_refusal = handover_refusal()
    if not write_refusal:
        if wip_verify is None:
            write_refusal = pre_write_guard(allowed_untracked=set())
        elif wip_expected is not None:
            unchanged, intact = owner_wip_holds(wip_expected)
            if not (unchanged and intact):
                discard_new_archive(
                    request.metadata.pop("owner_wip_new_archive", None), wip_expected,
                )
                write_refusal = "owner_wip_changed_before_context_write"
    write_refusal = write_refusal or action_refusal()
    if write_refusal:
        return refuse(
            write_refusal, f"Cannot write worker context in {worktree_path}: {write_refusal}.",
        )
    request.metadata.update(
        {
            "workspace_mode": "isolated_worktree",
            "workspace_path": str(worktree_path),
            "workspace_branch": branch,
            "status_root": str(status_root),
            "workspace_source_root": str(repo_root),
            "workspace_repository_id": repository_id,
            "workspace_base_ref": base_ref,
            "workspace_base_sha": base_sha,
            "workspace_base_fetched_at": base_fetched_at,
            "workspace_base_relation": base_relation,
        }
    )
    if repository_id == "pantheon":
        if alias := _context_write_alias(worktree_path, request.task_id):
            restore_workspace_meta()
            return refuse(alias, f"Cannot write worker context in {worktree_path}: {alias}.")
        materialized_context_files = materialize_worker_context_files(
            config, request, worktree_path
        )
    else:
        materialized_context_files = bind_external_worker_context(
            config, request, repository_id
        )
    new_archive = request.metadata.pop("owner_wip_new_archive", None)
    if wip_verify is not None and wip_expected is not None:
        unchanged, intact = owner_wip_holds(wip_expected)
        # Ownership and occupancy are judged after the slow comparisons, the
        # checkout once more after that, and then both again with nothing slow
        # left before the lease is written.
        refusal = handover_refusal() or competing_writer()
        if not refusal and unchanged and intact:
            unchanged, intact = owner_wip_holds(wip_expected)
        if not refusal and unchanged and intact:
            refusal = action_refusal()
        if refusal or not (intact and unchanged):
            discard_new_archive(new_archive, wip_expected)
            request.metadata.pop("owner_wip_resume_admitted", None)
            restore_workspace_meta()
            reason = refusal or "owner_wip_changed_before_lease"
            return False, (
                f"Cannot lease isolated worker worktree for {workspace_task_id}: "
                f"worktree {worktree_path} {reason}."
            )
    else:
        allowed_after = (
            {generated_context}
            if repository_id == "pantheon"
            and generated_context
            and generated_context in materialized_context_files
            else set()
        )
        guard_refusal = (
            handover_refusal()
            or pre_write_guard(allowed_untracked=allowed_after)
            or action_refusal()
        )
        if guard_refusal:
            restore_workspace_meta()
            return refuse(
                guard_refusal,
                f"Cannot lease isolated worker worktree for {workspace_task_id}: {guard_refusal}.",
            )
    leases = state.setdefault("worker_worktrees", {}).setdefault("leases", {})
    prior_lease = leases.get(workspace_task_id)
    leases[workspace_task_id] = {
        "task_id": request.task_id,
        "workspace_task_id": workspace_task_id,
        "branch": branch,
        "path": str(worktree_path),
        "status_root": str(status_root),
        "source_root": str(repo_root),
        "repository_id": repository_id,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "base_fetched_at": base_fetched_at,
        "base_relation": base_relation,
        "last_queue_event_id": queue_event_id,
        "last_target_agent": target_agent,
        "last_used_at": utc_now(),
        "materialized_context_files": materialized_context_files,
    }
    if preserved := request.metadata.get("owner_wip_preserved"):
        leases[workspace_task_id]["wip_resume"] = preserved
    if request.metadata.get("owner_wip_resume_admitted") is True:
        prev_id = str(_layer(prior_lease).get("last_queue_event_id") or "")
        prior_admission = _layer(_layer(prior_lease).get("prelaunch_admission"))
        prev_event = _layer(events.get(prev_id) if isinstance(events, Mapping) and prev_id else None)
        if (
            prev_id
            and prior_admission.get("event_id") == prev_id
            and (prev_id == queue_event_id or not _has_launch_trace(prev_event))
        ):
            preserved_prior = prior_admission.get("prior_event_id")
        else:
            preserved_prior = prev_id or None
        cur_event = _layer(events.get(queue_event_id) if isinstance(events, Mapping) and queue_event_id else None)
        cur_attempt = cur_event.get("attempt_count")
        cur_retry = cur_event.get("retry_count")
        cur_processed = cur_event.get("processed_at")
        leases[workspace_task_id]["prelaunch_admission"] = {
            "event_id": queue_event_id,
            "prior_event_id": preserved_prior,
            "prior_attempt_count": cur_attempt if type(cur_attempt) is int and cur_attempt >= 0 else 0,
            "prior_retry_count": cur_retry if type(cur_retry) is int and cur_retry >= 0 else 0,
            "prior_processed_at": cur_processed if _is_zoned_iso(cur_processed) else None,
            "task_generation": request.metadata.get("task_generation"),
        }
    if recovery_receipt_id := str(
        request.metadata.get("recovery_receipt_id") or ""
    ).strip():
        leases[workspace_task_id]["recovery_receipt_id"] = recovery_receipt_id
        leases[workspace_task_id]["recovery_started_at"] = utc_now()
    if recovery_workspace:
        request.metadata["recovery_workspace"] = recovery_workspace
        provenance_text = (
            "\n\nRecovery workspace provenance (advisory, not delivery approval):\n"
            + json.dumps(recovery_workspace, sort_keys=True)
            + "\nThe committed task branch is preserved. Uncommitted WIP was quarantined; "
            "inspect its manifest and binary patches before selectively restoring changes. "
            "Do not treat the archived WIP or preserved source head as accepted delivery.\n"
        )
        if provenance_text not in request.message:
            request.message += provenance_text
        leases[workspace_task_id]["recovery_workspace"] = recovery_workspace
    write_activity_log(
        config,
        {
            "type": "worker_worktree_reused" if reused else "worker_worktree_allocated",
            "task_id": request.task_id,
            "workspace_task_id": workspace_task_id,
            "target_agent": target_agent,
            "queue_event_id": queue_event_id,
            "workspace_branch": branch,
            "workspace_path": str(worktree_path),
            "status_root": str(status_root),
            "workspace_source_root": str(repo_root),
            "workspace_repository_id": repository_id,
            "workspace_base_ref": base_ref,
            "workspace_base_sha": base_sha,
            "workspace_base_relation": base_relation,
        },
    )
    return True, None


def _git_dirty_entries(cwd: Path | None = None) -> list[dict[str, str]]:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all",
         "--ignore-submodules=none"],
        cwd=cwd or _REPO_ROOT,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    try:
        return _parse_porcelain_z(proc.stdout)
    except RuntimeError:
        return []


def isolated_workspace_commit_sha(
    workspace_mode: str | None,
    workspace_path: str | Path | None,
) -> str | None:
    """Read HEAD for a worker-owned worktree, never a shared checkout.

    A commit in a shared root cannot be attributed to one worker, so it must not
    renew that worker's lease. Isolated task worktrees provide the ownership
    boundary required for a real per-worker progress signal.
    """
    if str(workspace_mode or "").strip() != "isolated_worktree" or not workspace_path:
        return None
    try:
        path = Path(workspace_path).expanduser().resolve()
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    sha = str(result.stdout or "").strip().lower()
    return sha if re.fullmatch(r"[0-9a-f]{40,64}", sha) else None


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    except OSError:
        return False
    return True


def _paths_overlap(left: Path, right: Path) -> bool:
    try:
        left_resolved = left.resolve()
        right_resolved = right.resolve()
    except OSError:
        return False
    return _path_is_within(left_resolved, right_resolved) or _path_is_within(right_resolved, left_resolved)


def active_worker_workspace_roots(config: dict[str, Any], state: dict[str, Any]) -> set[Path]:
    active_statuses = {str(value) for value in ready_dispatch_settings(config).get("active_worker_statuses", [])}
    active_statuses.update(
        {"running", "started", "waiting_approval", "suspended_approval", "retry_backoff", "stalled"}
    )
    roots: set[Path] = set()
    for worker in state.get("workers", {}).values():
        if not isinstance(worker, Mapping):
            continue
        status = str(worker.get("status") or "")
        if status not in active_statuses and not _record_has_live_pid(worker):
            continue
        for layer in _record_layers(worker):
            workspace_path = layer.get("workspace_path")
            if not isinstance(workspace_path, str) or not workspace_path:
                continue
            try:
                roots.add(Path(workspace_path).expanduser().resolve())
            except OSError:
                continue
    return roots


def _dirty_entry_planned_bytes(source: Path) -> int:
    """Bytes archiving one dirty entry would copy; links are never followed."""
    return host_storage.tree_bytes(source)


def _tree_signature(source: Path, max_file_bytes: int) -> tuple[tuple[int, int, int, int], str | None]:
    """(files, bytes, links, newest mtime_ns) of a nested tree, or why it cannot be archived."""
    files = size = links = newest = 0
    problem: str | None = None
    for current, dirs, names in os.walk(source, followlinks=False):
        for name in (*names, *dirs):
            path = os.path.join(current, name)
            try:
                info = os.lstat(path)
            except OSError:
                problem = problem or "changed_during_archive"
                continue
            newest = max(newest, info.st_mtime_ns)
            if stat.S_ISLNK(info.st_mode):
                links += 1
            elif stat.S_ISREG(info.st_mode):
                files += 1
                size += info.st_size
                if max_file_bytes > 0 and info.st_size > max_file_bytes:
                    problem = problem or f"too_large:{info.st_size}"
            elif not stat.S_ISDIR(info.st_mode):
                problem = problem or "unsupported_file"
    return (files, size, links, newest), problem


def _copy_regular_file(source: str, destination: str) -> str:
    if not stat.S_ISREG(os.lstat(source).st_mode):
        raise OSError(errno.EINVAL, "not a regular file", source)
    return shutil.copy2(source, destination, follow_symlinks=False)


def _fsync_tree(root: Path) -> None:
    for current, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            path = os.path.join(current, name)
            if os.path.islink(path):
                continue
            descriptor = os.open(path, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        _fsync_directory(Path(current))


def _archive_dirty_worktree(
    worktree_path: Path,
    archive_root: Path,
    *,
    reason: str,
    max_file_bytes: int,
    allow_links_and_trees: bool = False,
    max_total_bytes: int = 0,
    failure: dict[str, Any] | None = None,
    bound_patches: bool = False,
) -> Path | None:
    """Snapshot source WIP; an incomplete archive never authorizes disposal.

    An incomplete attempt is deleted again: the caller leaves the source
    worktree untouched, so the partial copy preserves nothing the worktree
    does not already hold, and keeping it let one unarchivable worktree fill
    the host disk with a new copy every cleanup tick (2026-12-10).  Why the
    attempt failed is reported through ``failure``.

    Recovery quarantine restores and deletes files from the archive, so it
    accepts regular files only.  Disposal cleanup passes
    ``allow_links_and_trees``: an untracked symlink is archived as the link
    itself (never followed) and a nested repository or other untracked tree
    is copied whole, links preserved.  ``max_total_bytes`` bounds one attempt
    before anything is copied.  ``bound_patches`` also counts the patches
    against it, stopping git as soon as the budget is exceeded.
    """
    report = failure if failure is not None else {}
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", worktree_path.name).strip("-") or "worktree"
    archive_dir = archive_root / f"{slug}-{timestamp}-{os.getpid()}"
    suffix = 1
    while archive_dir.exists():
        suffix += 1
        archive_dir = archive_root / f"{slug}-{timestamp}-{os.getpid()}-{suffix}"

    def run_git(args: list[str], *, raw: bool = False) -> subprocess.CompletedProcess[Any]:
        return subprocess.run(
            ["git", "-C", str(worktree_path), *args],
            capture_output=True, text=not raw, check=False,
        )

    def safe_relative(rel_path: str) -> bool:
        parts = Path(rel_path).parts
        return bool(parts) and not Path(rel_path).is_absolute() and ".." not in parts

    def discard_partial(reason_code: str, **details: Any) -> None:
        report.update(reason=reason_code, **details)
        shutil.rmtree(archive_dir, ignore_errors=True)

    created = False
    try:
        if first_symlink_component(archive_dir) is not None:
            report.update(reason="archive_root_symlink")
            return None
        entries = _git_dirty_entries(worktree_path)
        patch_budget: int | None = None
        if max_total_bytes > 0:
            planned = sum(
                _dirty_entry_planned_bytes(worktree_path / entry["path"].rstrip("/"))
                for entry in entries
                if safe_relative(entry["path"].rstrip("/"))
            )
            if planned > max_total_bytes:
                report.update(reason="total_too_large", planned_bytes=planned)
                return None
            if bound_patches:
                patch_budget = max_total_bytes - planned
        # Durable file replacement fsyncs its immediate parent; newly created
        # ancestor directories must also be published before disposal is safe.
        directories_to_sync: set[Path] = set()
        directory = archive_dir
        while not directory.exists():
            directories_to_sync.add(directory.parent)
            directory = directory.parent
        archive_dir.mkdir(parents=True)
        created = True
        status_proc = run_git(["status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"])
        # Text-mode pipes normalize CRLF, losing distinct staged bytes even
        # when the working-tree copy is preserved separately.
        patch_procs = []
        for args in (list(command) for _, command in _PATCH_COMMANDS):
            if patch_budget is None:
                patch_procs.append(run_git(args, raw=True))
                continue
            payload = _bounded_git_bytes(worktree_path, args, patch_budget)
            patch_budget -= len(payload)
            patch_procs.append(subprocess.CompletedProcess(args, 0, stdout=payload))
        diff_proc, staged_diff_proc = patch_procs
        untracked_proc = run_git(["ls-files", "--others", "--exclude-standard", "-z"])
        commands = {
            "status": status_proc, "diff": diff_proc,
            "diff_staged": staged_diff_proc, "untracked": untracked_proc,
        }
        archive_checksums: dict[str, str] = {}
        for name, result in (
            ("status.txt", status_proc), ("diff.patch", diff_proc),
            ("diff-staged.patch", staged_diff_proc),
        ):
            payload = result.stdout if isinstance(result.stdout, bytes) else (result.stdout or "").encode("utf-8")
            durable_write_bytes(archive_dir / name, payload)
            archive_checksums[name] = hashlib.sha256(payload).hexdigest()
        untracked_paths = [path for path in untracked_proc.stdout.split("\0") if path]
        untracked_payload = "\n".join(untracked_paths).encode("utf-8")
        durable_write_bytes(archive_dir / "untracked-files.txt", untracked_payload)
        archive_checksums["untracked-files.txt"] = hashlib.sha256(untracked_payload).hexdigest()

        copied: list[str] = []
        skipped: list[str] = []
        deleted: list[str] = []
        checksums: dict[str, str] = {}
        file_modes: dict[str, int] = {}
        symlinks: dict[str, str] = {}
        trees: dict[str, dict[str, int]] = {}
        complete = all(result.returncode == 0 for result in commands.values())
        if status_proc.stdout.strip() and not entries:
            complete = False
        files_root = archive_dir / "files"

        def publish_parents(destination: Path) -> None:
            parent = destination.parent
            parent.mkdir(parents=True, exist_ok=True)
            while parent != archive_dir:
                directories_to_sync.add(parent.parent)
                parent = parent.parent

        for entry in entries:
            rel_path = entry["path"]
            rel_clean = rel_path.rstrip("/")
            if not safe_relative(rel_clean):
                skipped.append(f"{rel_path}\tunsupported_path")
                continue
            orig_path = entry.get("orig_path")
            if isinstance(orig_path, str) and orig_path:
                orig_clean = orig_path.rstrip("/")
                if not safe_relative(orig_clean):
                    skipped.append(f"{orig_path}\tunsupported_path")
                    continue
                orig_source = worktree_path / orig_clean
                if (
                    first_symlink_component(orig_source) is not None
                    or not orig_source.resolve().is_relative_to(worktree_path.resolve())
                ):
                    skipped.append(f"{orig_path}\tunsupported_path")
                    continue
                if not os.path.lexists(orig_source) and orig_path not in deleted:
                    deleted.append(orig_path)
            source = worktree_path / rel_clean
            link_component = first_symlink_component(source)
            if allow_links_and_trees and link_component == source:
                try:
                    target = os.readlink(source)
                    destination = files_root / rel_clean
                    publish_parents(destination)
                    os.symlink(target, destination)
                    if os.readlink(source) != target:
                        skipped.append(f"{rel_path}\tchanged_during_archive")
                        continue
                except OSError:
                    skipped.append(rel_path)
                    continue
                symlinks[rel_path] = target
                copied.append(rel_path)
                continue
            if (
                link_component is not None
                or not source.resolve().is_relative_to(worktree_path.resolve())
            ):
                skipped.append(f"{rel_path}\tunsupported_path")
                continue
            if not source.exists() and "D" in entry["status"]:
                deleted.append(rel_path)
                continue
            try:
                if allow_links_and_trees and source.is_dir():
                    before, problem = _tree_signature(source, max_file_bytes)
                    if problem is not None:
                        skipped.append(f"{rel_path}\t{problem}")
                        continue
                    destination = files_root / rel_clean
                    publish_parents(destination)
                    shutil.copytree(
                        source, destination, symlinks=True, copy_function=_copy_regular_file,
                    )
                    _fsync_tree(destination)
                    after, problem = _tree_signature(source, max_file_bytes)
                    if problem is not None or after != before:
                        skipped.append(f"{rel_path}\tchanged_during_archive")
                        continue
                    trees[rel_path] = {"files": before[0], "bytes": before[1], "symlinks": before[2]}
                    copied.append(rel_path)
                    continue
                if not source.is_file():
                    skipped.append(f"{rel_path}\tunsupported_file")
                    continue
                size = source.stat().st_size
                if max_file_bytes > 0 and size > max_file_bytes:
                    skipped.append(f"{rel_path}\ttoo_large:{size}")
                    continue
                archived_bytes, source_stat = read_regular_file_snapshot(source, source="worktree archive")
                if max_file_bytes > 0 and len(archived_bytes) > max_file_bytes:
                    skipped.append(f"{rel_path}\ttoo_large:{len(archived_bytes)}")
                    continue
                destination = files_root / rel_path
                directory = destination.parent
                while directory != archive_dir:
                    directories_to_sync.add(directory.parent)
                    directory = directory.parent
                mode = stat.S_IMODE(source_stat.st_mode)
                durable_write_bytes(destination, archived_bytes, mode=mode)
                verified_bytes, verified_stat = read_regular_file_snapshot(source, source="worktree archive")
                if verified_bytes != archived_bytes or stat.S_IMODE(verified_stat.st_mode) != mode:
                    skipped.append(f"{rel_path}\tchanged_during_archive")
                    continue
                checksums[rel_path] = hashlib.sha256(archived_bytes).hexdigest()
                file_modes[rel_path] = mode
                copied.append(rel_path)
            except (OSError, RuntimeError, shutil.Error):
                skipped.append(rel_path)

        archived_untracked = set(checksums) | set(symlinks) | set(trees)
        complete = complete and not skipped and set(untracked_paths).issubset(archived_untracked)
        if not complete:
            discard_partial(
                "incomplete",
                skipped=skipped[:20],
                skipped_count=len(skipped),
                command_returncodes={name: result.returncode for name, result in commands.items()},
            )
            return None
        durable_write_bytes(archive_dir / "copied-files.txt", "\n".join(copied).encode("utf-8"))
        durable_write_bytes(archive_dir / "skipped-files.txt", "\n".join(skipped).encode("utf-8"))
        manifest = {
            "archived_at": utc_now(),
            "worktree_path": str(worktree_path),
            "reason": reason,
            "status_returncode": status_proc.returncode,
            "command_returncodes": {name: result.returncode for name, result in commands.items()},
            "complete": complete,
            "copied_files": copied,
            "skipped_files": skipped,
            "deleted_files": deleted,
            "file_checksums": checksums,
            "file_modes": file_modes,
            "archive_checksums": archive_checksums,
            "untracked_paths": untracked_paths,
        }
        if symlinks:
            manifest["symlinks"] = symlinks
        if trees:
            manifest["trees"] = trees
        durable_write_bytes(
            archive_dir / "manifest.json",
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
        for directory in sorted(directories_to_sync, key=lambda path: len(path.parts), reverse=True):
            _fsync_directory(directory)
        return archive_dir
    except (OSError, ValueError, RuntimeError) as exc:
        # The caller leaves the source untouched when no completed archive is
        # returned, so a partial copy is redundant; remove it.
        if created:
            discard_partial("error", error=type(exc).__name__)
        else:
            report.update(reason="error", error=type(exc).__name__)
        return None


def _merged_task_branches(repo_root: Path, base_ref: str) -> set[str]:
    merged_branches: set[str] = set()
    if not _git_ref_exists(repo_root, base_ref):
        return merged_branches
    proc = subprocess.run(
        # Plain names: the default listing marks checked-out branches "*" or "+".
        ["git", "branch", "--merged", base_ref, "--list", "task/*", "--format=%(refname)"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return merged_branches
    for line in proc.stdout.splitlines():
        name = line.strip().removeprefix("refs/heads/")
        if name:
            merged_branches.add(name)
    return merged_branches


def _remove_worker_worktree(
    repo_root: Path,
    worktree_path: Path,
    *,
    force: bool,
) -> subprocess.CompletedProcess[str]:
    command = ["git", "-C", str(repo_root), "worktree", "remove"]
    if force:
        command.append("--force")
    command.append(str(worktree_path))
    return subprocess.run(command, capture_output=True, text=True, check=False)


_TERMINAL_TASK_STATUSES = frozenset({"done", "superseded", "cancelled"})


def _tree_matches_archive(source: Path, archived: Path, max_file_bytes: int) -> bool:
    """Verify live nested directory matches archived tree byte-for-byte."""
    if first_symlink_component(source) is not None or first_symlink_component(archived) is not None:
        return False
    if not source.is_dir() or not archived.is_dir():
        return False

    def collect(root: Path) -> tuple[set[str], dict[str, str], dict[str, tuple[str, int]]] | None:
        dirs: set[str] = set()
        links: dict[str, str] = {}
        files: dict[str, tuple[str, int]] = {}
        for current, subdirs, names in os.walk(root, followlinks=False):
            current_path = Path(current)
            for dname in subdirs:
                p = current_path / dname
                rel = str(p.relative_to(root))
                if os.path.islink(p):
                    links[rel] = os.readlink(p)
                else:
                    dirs.add(rel)
            for name in names:
                p = current_path / name
                rel = str(p.relative_to(root))
                info = p.lstat()
                if stat.S_ISLNK(info.st_mode):
                    links[rel] = os.readlink(p)
                elif stat.S_ISREG(info.st_mode):
                    digest, mode, _ = _bounded_file_digest(p, max_file_bytes)
                    files[rel] = (digest, mode)
                else:
                    return None
        return dirs, links, files

    try:
        live = collect(source)
        saved = collect(archived)
    except (OSError, RuntimeError):
        return False
    return live is not None and saved is not None and live == saved


def _disposal_archive_matches(
    archive_dir: Path, worktree_path: Path, *, max_file_bytes: int,
) -> bool:
    """Verify disposal archive is complete and matches the live checkout exactly."""
    try:
        return _stable_read(worktree_path, lambda: _compare_disposal_archive(
            archive_dir, worktree_path, max_file_bytes=max_file_bytes,
        ), archive_dir=archive_dir)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def _compare_disposal_archive(
    archive_dir: Path, worktree_path: Path, *, max_file_bytes: int,
) -> bool:
    try:
        manifest = json.loads((archive_dir / "manifest.json").read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or manifest.get("complete") is not True
            or manifest.get("worktree_path") != str(worktree_path)
            or not all(
                isinstance(manifest.get(key), dict)
                for key in ("file_checksums", "file_modes", "archive_checksums")
            )
            or not all(
                isinstance(manifest.get(key), list)
                and all(isinstance(item, str) for item in manifest[key])
                for key in ("deleted_files", "untracked_paths")
            )
        ):
            return False
        archived_symlinks = manifest.get("symlinks") or {}
        archived_trees = manifest.get("trees") or {}
        if not isinstance(archived_symlinks, dict) or not isinstance(archived_trees, dict):
            return False
        problem, archived_bytes = _verify_archive_payloads(archive_dir, manifest)
        if problem:
            return False
        status_proc = subprocess.run(
            [
                "git", "-C", str(worktree_path), "status", "--porcelain",
                "--untracked-files=all", "--ignore-submodules=none",
            ],
            capture_output=True, check=False,
        )
        if status_proc.returncode != 0 or status_proc.stdout != archived_bytes["status.txt"]:
            return False
        for name, args in _PATCH_COMMANDS:
            if _bounded_git_bytes(worktree_path, [*args], len(archived_bytes[name])) != archived_bytes[name]:
                return False
        if not _staged_patch_restores_index(worktree_path, archived_bytes["diff-staged.patch"]):
            return False
        untracked = _index_git(
            worktree_path, "ls-files", "--others", "--exclude-standard", "-z",
        ).split("\0")[:-1]
        if (
            manifest["untracked_paths"] != untracked
            or archived_bytes["untracked-files.txt"] != "\n".join(untracked).encode("utf-8")
        ):
            return False
        checksums = manifest["file_checksums"]
        file_modes = manifest["file_modes"]
        live_files: set[str] = set()
        live_deleted: list[str] = []
        live_symlinks: dict[str, str] = {}
        live_trees: set[str] = set()
        wt_resolved = worktree_path.resolve()
        files_root = archive_dir / "files"
        for entry in _git_porcelain_z_entries(worktree_path):
            rel_path = entry["path"]
            rel_clean = rel_path.rstrip("/")
            parts = Path(rel_clean).parts
            if not parts or Path(rel_clean).is_absolute() or ".." in parts:
                return False
            orig_path = entry.get("orig_path")
            if isinstance(orig_path, str) and orig_path:
                orig_clean = orig_path.rstrip("/")
                orig_parts = Path(orig_clean).parts
                if not orig_parts or Path(orig_clean).is_absolute() or ".." in orig_parts:
                    return False
                orig_source = worktree_path / orig_clean
                if (
                    first_symlink_component(orig_source) is not None
                    or not orig_source.resolve().is_relative_to(wt_resolved)
                ):
                    return False
                if not os.path.lexists(orig_source) and orig_path not in live_deleted:
                    live_deleted.append(orig_path)
            source = worktree_path / rel_clean
            link_component = first_symlink_component(source)
            if link_component == source:
                live_symlinks[rel_path] = os.readlink(source)
                continue
            if link_component is not None or not source.resolve().is_relative_to(wt_resolved):
                return False
            if not source.exists() and "D" in entry["status"]:
                if rel_path not in live_deleted:
                    live_deleted.append(rel_path)
                continue
            if source.is_dir():
                if not _tree_matches_archive(source, files_root / rel_clean, max_file_bytes):
                    return False
                live_trees.add(rel_path)
                continue
            if not source.is_file():
                return False
            if rel_path not in checksums or rel_path not in file_modes:
                return False
            if _bounded_file_digest(source, max_file_bytes)[:2] != (checksums[rel_path], file_modes[rel_path]):
                return False
            live_files.add(rel_path)
        # The archived links and trees themselves, not just their manifest rows.
        for rel_path, target in archived_symlinks.items():
            saved = files_root / rel_path.rstrip("/")
            if not saved.is_symlink() or os.readlink(saved) != target:
                return False
        return (
            live_files == set(checksums)
            and sorted(live_deleted) == sorted(manifest["deleted_files"])
            and live_symlinks == archived_symlinks
            and live_trees == set(archived_trees)
        )
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


def _cleanup_activity_protection(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    task_id: str,
    lease: Mapping[str, Any],
    wt_path: Path,
) -> tuple[str, str] | None:
    """Writers and unfinished deliveries, from in-memory state: cheap to ask last."""
    if refusal := _checkout_writer_refusal(
        config, state, task_id=task_id, worktree_path=wt_path,
    ):
        return "active", refusal
    events = _layer(_layer(state.get("queue")).get("events"))
    touching_events = _activity_touching(state, task_id, wt_path)[0]
    last_id = str(lease.get("last_queue_event_id") or "")
    if last_id and last_id in events and last_id not in touching_events:
        touching_events = {**touching_events, last_id: events[last_id]}
    if any(
        str(_layer(rec).get("status") or "") not in _TERMINAL_QUEUE_STATUSES
        for rec in touching_events.values()
    ):
        return "skipped", "pending_delivery"
    return None


def _declared_card_paths(
    config: dict[str, Any], task_id: str, row: Any,
) -> list[str] | None:
    """Paths the card declares; None when no authoritative record says.

    The compact projection of a finished card carries no artifacts, so its
    scope comes from the archived card.
    """
    if not task_id:
        return []
    source = row
    if not (isinstance(row, Mapping) and "artifacts" in row):
        try:
            archive = archive_task_path_in_dir(task_id, archive_tasks_dir_for_status_root(
                config_path(config, "status_file").parent,
            ))
            source = task_from_archive_snapshot(json.loads(read_task_archive_file_safe(archive)))
            if not isinstance(source, Mapping) or str(source.get("id") or "") != task_id:
                return None
        except FileNotFoundError:
            return None if isinstance(row, Mapping) and not row.get("owner") else []
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return None
    # A repository prefix is dropped whichever it names: looking here is harmless.
    paths = [
        re.sub(r"^[\w.-]+:", "", str(item)).rstrip("/")
        for item in (source.get("artifacts") or [])
    ]
    return [path for path in paths if path]


def _has_ignored_artifact_wip(worktree_path: Path, artifacts: Any) -> bool:
    """True if Git ignores a file the card declares: status never shows it."""
    # A repository prefix is dropped whichever it names: looking here is harmless.
    paths = [re.sub(r"^[\w.-]+:", "", str(item)).rstrip("/") for item in (artifacts or [])]
    paths = [path for path in paths if path]
    if not paths:
        return False
    listed = _index_git(
        worktree_path, "ls-files", "-z",
        "--others", "--ignored", "--exclude-standard", "--", *paths,
    )
    # Interpreter caches and generated worker context are not anyone's draft.
    return any(
        "__pycache__" not in Path(name).parts
        and not name.startswith(".orchestrator/worker-runtime/")
        for name in listed.split("\0") if name
    )


def _checkout_claimed_elsewhere(
    wt_path: Path, task_id: str, tasks: Mapping[str, Any],
) -> bool:
    """True if a live card other than task_id may own what is in this checkout.

    Path and gitdir names survive a branch switch, so the branch alone never
    settles ownership. A numbered gitdir that is also another card's own name
    settles nothing either way: it is held only while it has something to lose.
    """
    gitdir = Path(_index_git(wt_path, "rev-parse", "--absolute-git-dir").strip()).name
    slugs = {str(card): _task_id_slug(str(card)) for card in tasks}
    for card, slug in slugs.items():
        row = _layer(tasks[card])
        if card == task_id or str(row.get("status") or "") in _TERMINAL_TASK_STATUSES:
            continue
        if wt_path.name == slug or gitdir == slug:
            return True
        if _gitdir_named_for(gitdir, {slug}) and (
            gitdir not in slugs.values()
            or _classify_worktree_path_dirt(wt_path)[0] == "real"
            or _has_ignored_artifact_wip(wt_path, row.get("artifacts"))
        ):
            return True
    return False


def _cleanup_worktree_protection(
    config: dict[str, Any],
    state: Mapping[str, Any],
    *,
    task_id: str | None,
    lease: Mapping[str, Any],
    wt_path: Path,
    branch: str | None,
    repository_root: Path | None,
    active_roots: set[Path],
    live_paths: set[Path],
    canonical_tasks: Mapping[str, Any] | None,
    exists: bool,
    checkout_checked: bool = False,
) -> tuple[str, str] | None:
    """Shared cleanup/dispatch guard returning ('active'|'skipped', reason) if protected."""
    effective_task_id = str(
        task_id or lease.get("workspace_task_id") or lease.get("task_id") or ""
    )
    if any(_paths_overlap(wt_path, active) for active in active_roots):
        return "active", "active_worker_root"
    if any(_paths_overlap(wt_path, live) for live in live_paths):
        return "active", "live_process_path"
    if exists and not checkout_checked:
        try:
            _check_checkout_clean_state(wt_path)
        except (OSError, RuntimeError) as exc:
            reason = str(exc)
            if reason == "live_process":
                return "active", reason
            if reason in {"unmerged_index", "index_lock"}:
                return "skipped", reason
            return "skipped", f"unsafe_git_state:{reason}"
    elif not exists:
        try:
            _scan_process_users((str(wt_path),), prefix="leased_checkout")
        except (OSError, RuntimeError):
            return "active", "live_process"
    activity = _cleanup_activity_protection(
        config, state, task_id=effective_task_id, lease=lease, wt_path=wt_path,
    )
    if activity is not None and activity[0] == "active":
        return activity
    if exists and canonical_tasks is None and _has_task_store(config):
        return "skipped", "task_status_unreadable"
    if activity is not None:
        return activity
    if exists and canonical_tasks is not None:
        try:
            if _checkout_claimed_elsewhere(wt_path, effective_task_id, canonical_tasks):
                return "skipped", "checkout_attribution_conflict"
        except (OSError, RuntimeError):
            return "skipped", "resumable_git_state"

    task_row = (
        canonical_tasks.get(effective_task_id)
        if canonical_tasks is not None and effective_task_id
        else None
    )
    task_status = str(task_row.get("status") or "") if isinstance(task_row, Mapping) else ""
    is_terminal_task = (
        canonical_tasks is not None
        and (task_row is None or task_status in _TERMINAL_TASK_STATUSES)
    )
    is_non_terminal_task = (
        task_row is not None and task_status not in _TERMINAL_TASK_STATUSES
    )
    default_branch = worker_task_branch(config, effective_task_id) if effective_task_id else ""
    recorded_branch = str(lease.get("branch") or branch or "")
    if exists and recorded_branch:
        # A finished or missing task row does not make another branch ours.
        try:
            actual_branch = _index_git(wt_path, "symbolic-ref", "--quiet", "--short", "HEAD").strip()
        except (OSError, RuntimeError):
            return "skipped", "resumable_git_state"
        if (
            actual_branch != recorded_branch
            or (branch and actual_branch != branch)
            or (default_branch and not task_branch_matches(actual_branch, default_branch))
            or (not is_terminal_task and default_branch and actual_branch != default_branch)
        ):
            return "skipped", "branch_attribution_pending"
    if is_terminal_task and exists:
        # A finished card's ignored draft is still the only copy, and the
        # disposal archive does not hold ignored files.
        declared = _declared_card_paths(config, effective_task_id, task_row)
        try:
            if _has_ignored_artifact_wip(wt_path, ["."] if declared is None else declared):
                return "skipped", (
                    "artifact_scope_unknown" if declared is None else "ignored_artifact_wip"
                )
        except (OSError, RuntimeError):
            return "skipped", "resumable_git_state"
    if not is_terminal_task:
        if any(lease.get(key) for key in ("wip_resume", "prelaunch_admission", "recovery_workspace")):
            return "skipped", "resumable_lease"
        if (
            effective_task_id
            and recorded_branch
            and default_branch
            and recorded_branch != default_branch
        ):
            return "skipped", "branch_attribution_pending"
        if exists and (is_non_terminal_task or effective_task_id or lease):
            try:
                if _git_porcelain_z_entries(wt_path) or _has_ignored_artifact_wip(
                    wt_path, _layer(task_row).get("artifacts"),
                ):
                    return "skipped", "resumable_wip"
            except (OSError, RuntimeError):
                return "skipped", "resumable_git_state"
        if (
            not exists
            and (is_non_terminal_task or (bool(effective_task_id) and bool(recorded_branch)))
            and repository_root is not None
            and repository_root.is_dir()
            and default_branch
        ):
            try:
                registrations = _task_registrations(repository_root, default_branch, (wt_path,))
            except (OSError, RuntimeError):
                return "skipped", "vanished_registration_pending"
            if any(target is None or target == wt_path or not _checkout_gone(target) for _, target, _ in registrations):
                return "skipped", "vanished_registration_pending"
    return None


def _cleanup_binding(
    repository_root: Path, worktree_path: Path,
) -> tuple[Mapping[str, str] | None, str, str]:
    """Registration, branch and HEAD of a checkout as Git reports them now."""
    record = next((
        item for item in _git_worktree_records(repository_root)
        if item.get("worktree") and Path(item["worktree"]).resolve() == worktree_path
    ), None)
    return (
        record,
        _index_git(worktree_path, "rev-parse", "--symbolic-full-name", "HEAD"),
        _index_git(worktree_path, "rev-parse", "HEAD"),
    )


def _cleanup_registered_worker_worktrees(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    source: str,
    require_merged: bool,
    include_unregistered: bool = False,
    only_workspace_paths: set[Path] | None = None,
) -> bool:
    settings = worktree_cleanup_settings(config)
    if not settings["enabled"]:
        return False
    worktree_settings = worker_worktree_settings(config)
    base_root = _worker_worktree_base_root(config, worktree_settings)
    status_root = config_path(config, "status_file").parents[0]
    if _runtime_leases(state) is None:
        return False
    leases = state.setdefault("worker_worktrees", {}).setdefault("leases", {})
    active_roots = active_worker_workspace_roots(config, state)
    live_paths = _scan_process_paths_in_root(base_root) if base_root.exists() else set()
    def current_tasks() -> Mapping[str, Any] | None:
        try:
            return _supervisor_module().task_index_from_status(config, load_status(config))
        except (RuntimeError, OSError, ValueError):
            return None

    canonical_tasks = current_tasks()
    normalized_only = {path.resolve() for path in only_workspace_paths} if only_workspace_paths else None
    missing_lease_paths: list[str] = []
    protected_missing_details: list[dict[str, str]] = []
    protected_missing_active = 0
    protected_missing_skipped = 0
    for workspace_id, lease in list(leases.items()):
        if not isinstance(lease, Mapping) or not lease.get("path"):
            continue
        try:
            lease_path = Path(str(lease["path"])).expanduser().resolve()
        except OSError:
            continue
        if normalized_only is not None and lease_path not in normalized_only:
            continue
        if not lease_path.exists():
            leased = copy.deepcopy(lease)
            repository_id = str(lease.get("repository_id") or "pantheon")
            lease_source: Path | None = None
            try:
                raw_source = lease.get("source_root") or worker_worktree_source_root(
                    config, repository_id=repository_id,
                )
                lease_source = Path(str(raw_source)).expanduser().resolve()
            except (RuntimeError, OSError, ValueError):
                lease_source = None

            def judge_missing(tasks: Mapping[str, Any] | None) -> tuple[str, str] | None:
                return _cleanup_worktree_protection(
                    config,
                    state,
                    task_id=str(workspace_id),
                    lease=leased,
                    wt_path=lease_path,
                    branch=str(leased.get("branch") or ""),
                    repository_root=lease_source,
                    active_roots=active_worker_workspace_roots(config, state),
                    live_paths=live_paths,
                    canonical_tasks=tasks,
                    exists=False,
                )

            protection = judge_missing(canonical_tasks) or judge_missing(current_tasks())
            if protection is None:
                # Both looks took time: the last one reads memory only.
                protection = _cleanup_activity_protection(
                    config, state, task_id=str(workspace_id), lease=leased, wt_path=lease_path,
                )
                if protection is None and (
                    _layer(_runtime_leases(state)).get(workspace_id) != leased
                    or lease_path.exists()
                ):
                    protection = "skipped", "worktree_changed_before_remove"
            if protection is not None:
                if not base_root.exists() or not _path_is_within(lease_path, base_root):
                    kind, reason = protection
                    if kind == "active":
                        protected_missing_active += 1
                    else:
                        protected_missing_skipped += 1
                    protected_missing_details.append(
                        {"path": str(lease_path), "disposition": f"{kind}:{reason}"}
                    )
                continue
            leases.pop(workspace_id, None)
            missing_lease_paths.append(str(lease_path))
    if not base_root.exists():
        if not missing_lease_paths:
            return False
        state.setdefault("worker_worktree_cleanup", {})["last_run"] = {
            "at": utc_now(),
            "source": source,
            "status_root": str(status_root.resolve()),
            "checked": len(missing_lease_paths) + len(protected_missing_details),
            "removed": 0,
            "skipped": protected_missing_skipped,
            "active": protected_missing_active,
            "archived": 0,
            "failed": 0,
            "missing_leases": len(missing_lease_paths),
            "stale_unmerged": 0,
            "details": [
                {"path": path, "disposition": "missing_lease_removed"}
                for path in missing_lease_paths
            ] + protected_missing_details,
        }
        return True
    max_removals = max(0, int(settings["max_removals_per_tick"]))
    archive_root = Path(os.path.expanduser(str(settings["archive_root"])))
    if not archive_root.is_absolute():
        archive_root = status_root / archive_root
    retry_seconds = max(0, int(settings["archive_failure_retry_seconds"]))
    cleanup_bucket = state.setdefault("worker_worktree_cleanup", {})
    archive_failures = cleanup_bucket.get("archive_failures")
    if not isinstance(archive_failures, dict):
        archive_failures = {}
    pruned_failures = {key for key in archive_failures if not Path(key).exists()}
    for key in pruned_failures:
        archive_failures.pop(key, None)
    if archive_failures or "archive_failures" in cleanup_bucket:
        cleanup_bucket["archive_failures"] = archive_failures

    repository_sources: dict[Path, tuple[str, str]] = {}

    def add_repository_source(
        repository_id: str,
        source_root: Path,
        base_ref: str,
    ) -> None:
        repository_sources.setdefault(source_root.resolve(), (repository_id, base_ref))

    registered_repository_ids = (
        list(repositories(config)) if include_unregistered else ["pantheon"]
    )
    for repository_id in registered_repository_ids:
        try:
            source_root = worker_worktree_source_root(
                config,
                repository_id=repository_id,
            )
            base_ref = worker_repository_base_ref(config, repository_id)
        except RuntimeError:
            continue
        if source_root.is_dir():
            add_repository_source(repository_id, source_root, base_ref)

    for lease in leases.values():
        if not isinstance(lease, dict):
            continue
        repository_id = str(lease.get("repository_id") or "pantheon")
        try:
            source_root = Path(
                str(
                    lease.get("source_root")
                    or worker_worktree_source_root(config, repository_id=repository_id)
                )
            ).expanduser().resolve()
            base_ref = str(
                lease.get("base_ref")
                or worker_repository_base_ref(config, repository_id)
            )
        except RuntimeError:
            continue
        if source_root.is_dir():
            add_repository_source(repository_id, source_root, base_ref)

    records_by_path: dict[Path, tuple[dict[str, str], Path]] = {}
    merged_by_root: dict[Path, set[str]] = {}
    for repository_root, (_repository_id, base_ref) in repository_sources.items():
        if not repository_root.is_dir():
            continue
        if require_merged:
            merged_by_root[repository_root] = _merged_task_branches(
                repository_root, base_ref
            )
        for record in _git_worktree_records(repository_root):
            wt_value = record.get("worktree")
            if not wt_value:
                continue
            try:
                wt_path = Path(wt_value).expanduser().resolve()
            except OSError:
                continue
            records_by_path[wt_path] = (record, repository_root)

    candidates: list[
        tuple[str | None, dict[str, Any], Path, str | None, Path]
    ] = []
    candidate_paths: set[Path] = set()
    for workspace_id, lease in list(leases.items()):
        if not isinstance(lease, dict):
            continue
        path_value = lease.get("path")
        if not path_value:
            continue
        try:
            wt_path = Path(str(path_value)).expanduser().resolve()
        except OSError:
            continue
        if not _path_is_within(wt_path, base_root):
            continue
        if normalized_only is not None and wt_path not in normalized_only:
            continue
        record_binding = records_by_path.get(wt_path)
        record = record_binding[0] if record_binding is not None else {}
        repository_id = str(lease.get("repository_id") or "pantheon")
        try:
            lease_source = Path(
                str(
                    lease.get("source_root")
                    or worker_worktree_source_root(config, repository_id=repository_id)
                )
            ).expanduser().resolve()
        except RuntimeError:
            continue
        repository_root = record_binding[1] if record_binding is not None else lease_source
        branch = str(_worktree_record_branch(record) or lease.get("branch") or "")
        candidates.append(
            (str(workspace_id), lease, wt_path, branch, repository_root)
        )
        candidate_paths.add(wt_path)

    if include_unregistered:
        for wt_path, (record, repository_root) in records_by_path.items():
            if wt_path in candidate_paths or not _path_is_within(wt_path, base_root):
                continue
            if normalized_only is not None and wt_path not in normalized_only:
                continue
            candidates.append(
                (None, {}, wt_path, _worktree_record_branch(record), repository_root)
            )

    def card_of(branch: str | None, tasks: Mapping[str, Any] | None) -> str | None:
        """The card whose task branch a checkout without a lease is registered on."""
        matches = [
            str(task_id) for task_id in (tasks or {})
            if branch and task_branch_matches(branch, worker_task_branch(config, str(task_id)))
        ]
        # A live card wins over a finished one that shares the branch name.
        return min(matches, default=None, key=lambda task_id: str(
            _layer(tasks[task_id]).get("status") or ""
        ) in _TERMINAL_TASK_STATUSES)


    summary: dict[str, Any] = {
        "at": utc_now(),
        "source": source,
        "status_root": str(status_root.resolve()),
        "workspace_source_roots": sorted(str(root) for root in repository_sources),
        "checked": len(protected_missing_details),
        "removed": 0,
        "skipped": protected_missing_skipped,
        "active": protected_missing_active,
        "archived": 0,
        "failed": 0,
        "missing_leases": len(missing_lease_paths),
        "stale_unmerged": 0,
        "details": [
            {"path": path, "disposition": "missing_lease_removed"}
            for path in missing_lease_paths
        ] + protected_missing_details,
    }
    changed = bool(missing_lease_paths) or bool(pruned_failures)
    removed_paths: list[str] = []
    for workspace_id, lease_row, wt_path, branch, repository_root in candidates:
        if summary["removed"] >= max_removals and wt_path.exists():
            break
        summary["checked"] += 1
        task_ref = (
            workspace_id if workspace_id is not None else card_of(branch, canonical_tasks)
        )
        # What is removed must still be bound as it was when judged removable.
        lease_key = workspace_id if workspace_id is not None else task_ref
        leased = copy.deepcopy(leases.get(lease_key))
        try:
            bound = _cleanup_binding(repository_root, wt_path) if wt_path.exists() else None
        except (OSError, RuntimeError):
            bound = None
        protection = _cleanup_worktree_protection(
            config,
            state,
            task_id=task_ref,
            lease=lease_row,
            wt_path=wt_path,
            branch=branch,
            repository_root=repository_root,
            active_roots=active_roots,
            live_paths=live_paths,
            canonical_tasks=canonical_tasks,
            exists=wt_path.exists(),
        )
        if protection is not None:
            kind, reason = protection
            if kind == "active":
                summary["active"] += 1
            else:
                summary["skipped"] += 1
            summary["details"].append(
                {"path": str(wt_path), "disposition": f"{kind}:{reason}"}
            )
            continue
        if require_merged and (
            not branch or branch not in merged_by_root.get(repository_root, set())
        ):
            max_age_days = settings["orphan_unmerged_max_age_days"]
            stale_enough = False
            if max_age_days > 0:
                last_active = _worktree_last_activity_epoch(repository_root, branch, wt_path)
                if last_active is not None:
                    age_days = (time.time() - last_active) / 86400.0
                    stale_enough = age_days >= max_age_days
            if not stale_enough:
                summary["skipped"] += 1
                continue
            summary["stale_unmerged"] += 1
        if not wt_path.exists():
            if workspace_id is not None:
                if leases.get(workspace_id) != leased or _cleanup_activity_protection(
                    config, state, task_id=task_ref or "", lease=_layer(leased), wt_path=wt_path,
                ):
                    summary["skipped"] += 1
                    continue
                leases.pop(workspace_id, None)
                summary["missing_leases"] += 1
                changed = True
            continue

        status_proc = subprocess.run(
            [
                "git", "--no-optional-locks", "-C", str(wt_path), "status", "--porcelain",
                "--untracked-files=all", "--ignore-submodules=none",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if status_proc.returncode != 0:
            summary["failed"] += 1
            summary["details"].append({"path": str(wt_path), "error": (status_proc.stderr or status_proc.stdout or "").strip()})
            continue

        force_remove = False
        archive_dir: Path | None = None
        if status_proc.stdout.strip():
            if not settings["archive_dirty_worktrees"]:
                summary["skipped"] += 1
                continue
            memo_key = str(wt_path)
            status_sha = hashlib.sha256(status_proc.stdout.encode("utf-8")).hexdigest()
            prior = archive_failures.get(memo_key)
            prior = prior if isinstance(prior, dict) and prior.get("status_sha256") == status_sha else None
            if prior is not None:
                last_failed = _parse_iso_utc(str(prior.get("failed_at") or ""))
                if last_failed is not None and (
                    datetime.now(timezone.utc) - last_failed
                ).total_seconds() < retry_seconds:
                    summary["skipped"] += 1
                    summary["details"].append(
                        {"path": memo_key, "disposition": "archive_failed_unchanged"}
                    )
                    continue
            failure: dict[str, Any] = {}
            archive_dir = _archive_dirty_worktree(
                wt_path,
                archive_root,
                reason=source,
                max_file_bytes=int(settings["archive_max_file_bytes"]),
                allow_links_and_trees=True,
                max_total_bytes=int(settings["archive_max_total_bytes"]),
                failure=failure,
            )
            if archive_dir is None:
                attempts = int(prior.get("attempts") or 0) + 1 if prior is not None else 1
                archive_failures[memo_key] = {
                    "status_sha256": status_sha,
                    "failed_at": utc_now(),
                    "attempts": attempts,
                    "source": source,
                    **{key: failure[key] for key in ("reason", "planned_bytes", "skipped", "skipped_count", "error") if key in failure},
                }
                cleanup_bucket["archive_failures"] = archive_failures
                changed = True
                summary["failed"] += 1
                summary["details"].append(
                    {"path": memo_key, "error": "archive_failed", "reason": failure.get("reason")}
                )
                if attempts == 1:
                    write_activity_log(
                        config,
                        {
                            "type": "worktree_archive_failed",
                            "message": (
                                f"Worker worktree {memo_key} has uncommitted changes that could not "
                                f"be archived ({failure.get('reason') or 'unknown'}); it is kept and "
                                "not archived again until its git status changes."
                            ),
                            "source": source,
                            "path": memo_key,
                            "failure": archive_failures[memo_key],
                        },
                    )
                continue
            if archive_failures.pop(memo_key, None) is not None:
                changed = True
            force_remove = bool(settings["force_remove_archived_dirty"])
            summary["archived"] += 1
            summary["details"].append({"path": str(wt_path), "archive": str(archive_dir)})
            if not force_remove:
                summary["skipped"] += 1
                continue

        if late_writer := _checkout_writer_refusal(
            config, state, task_id=task_ref or "", worktree_path=wt_path,
        ):
            summary["failed"] += 1
            summary["details"].append({"path": str(wt_path), "error": late_writer})
            continue
        try:
            _check_checkout_clean_state(wt_path, include_leases=True)
        except (OSError, RuntimeError) as exc:
            summary["failed"] += 1
            summary["details"].append({"path": str(wt_path), "error": str(exc)})
            continue
        try:
            sealed = _seal(wt_path, archive_dir)
        except (OSError, RuntimeError) as exc:
            summary["failed"] += 1
            summary["details"].append({"path": str(wt_path), "error": str(exc)})
            continue
        if force_remove:
            if archive_dir is None or not _disposal_archive_matches(
                archive_dir, wt_path, max_file_bytes=int(settings["archive_max_file_bytes"]),
            ):
                summary["failed"] += 1
                summary["details"].append(
                    {"path": str(wt_path), "error": "archive_verification_failed_before_remove"}
                )
                continue
        else:
            try:
                if _git_porcelain_z_entries(wt_path):
                    summary["failed"] += 1
                    summary["details"].append(
                        {"path": str(wt_path), "error": "worktree_dirtied_before_remove"}
                    )
                    continue
            except (OSError, RuntimeError) as exc:
                summary["failed"] += 1
                summary["details"].append({"path": str(wt_path), "error": str(exc)})
                continue

        def changed_since_verification() -> str | None:
            """Nothing verified above moved; no writer or git operation appeared."""
            try:
                _check_checkout_clean_state(wt_path, include_leases=True)
                unchanged = (
                    bound is not None
                    and _cleanup_binding(repository_root, wt_path) == bound
                    and _seal(wt_path, archive_dir) == sealed
                )
            except (OSError, RuntimeError) as exc:
                return str(exc)
            return None if unchanged else "worktree_changed_before_remove"

        def lease_changed() -> bool:
            current = _runtime_leases(state)
            return (
                current is None
                or current.get(lease_key) != leased
                # A checkout judged without a lease must still have none.
                or (workspace_id is None and any(
                    _layer(row).get("path")
                    and _paths_overlap(wt_path, Path(str(row["path"])).expanduser())
                    for row in current.values()
                ))
            )

        def judged_again() -> str | None:
            """The whole protection judgment, on the state and cards as of now."""
            if lease_changed():
                return "worktree_changed_before_remove"
            tasks = current_tasks()
            if workspace_id is None and card_of(branch, tasks) != task_ref:
                return "worktree_changed_before_remove"
            protection = _cleanup_worktree_protection(
                config,
                state,
                task_id=task_ref,
                lease=_layer(leased) if workspace_id is not None else {},
                wt_path=wt_path,
                branch=branch,
                repository_root=repository_root,
                active_roots=active_worker_workspace_roots(config, state),
                live_paths=live_paths,
                canonical_tasks=tasks,
                exists=True,
                checkout_checked=True,
            )
            if protection is not None:
                return protection[1]
            # Reading the cards takes time: the lease may have been rebound.
            return "worktree_changed_before_remove" if lease_changed() else None

        def moved_at_last() -> str | None:
            """The checkout again after the last card read, then memory."""
            if refusal := changed_since_verification():
                return refusal
            activity = _cleanup_activity_protection(
                config, state, task_id=task_ref or "",
                lease=_layer(leased) if workspace_id is not None else {}, wt_path=wt_path,
            )
            if activity is not None:
                return activity[1]
            if lease_changed():
                return "worktree_changed_before_remove"
            try:
                _check_no_git_activity(wt_path)
            except (OSError, RuntimeError) as exc:
                return str(exc)
            return None

        # Reading the cards takes time, and so does looking at the checkout: do
        # both, then both again, and end on the checkout without a card read.
        refusal = (
            changed_since_verification()
            or judged_again()
            or changed_since_verification()
            or judged_again()
            or moved_at_last()
        )
        if refusal:
            summary["failed"] += 1
            summary["details"].append({"path": str(wt_path), "error": refusal})
            continue
        remove_proc = _remove_worker_worktree(
            repository_root, wt_path, force=force_remove
        )
        if remove_proc.returncode != 0:
            summary["failed"] += 1
            summary["details"].append(
                {"path": str(wt_path), "error": (remove_proc.stderr or remove_proc.stdout or "").strip()}
            )
            continue
        # Removal takes time: never drop a lease that was rebound meanwhile.
        if workspace_id is not None and not lease_changed():
            _runtime_leases(state).pop(workspace_id, None)
        summary["removed"] += 1
        removed_paths.append(str(wt_path))
        changed = True

    if changed or summary["checked"]:
        bucket = state.setdefault("worker_worktree_cleanup", {})
        bucket["last_run"] = summary
    if removed_paths:
        write_activity_log(
            config,
            {
                "type": "worktree_pruned",
                "message": f"Pruned {len(removed_paths)} worker worktree(s): {', '.join(removed_paths)}",
                "source": source,
                "archived": summary["archived"],
                "failed": summary["failed"],
            },
        )
    return changed


def cleanup_inactive_worker_worktrees(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    reclaim_codex_catalog: bool = False,
) -> bool:
    settings = worktree_cleanup_settings(config)
    if not settings["cleanup_inactive_leases"]:
        return False
    if reclaim_codex_catalog:
        try:
            reclaim_codex_worker_catalogs(
                config,
                state,
                include_unregistered=False,
            )
        except Exception:  # catalog cleanup must never block worktree cleanup
            pass
    return _cleanup_registered_worker_worktrees(
        config,
        state,
        source="worker_lifecycle",
        require_merged=False,
        include_unregistered=False,
    )


def _scan_process_paths_in_root(base_root: Path) -> set[Path]:
    """Return paths used by live process working directories or commands."""
    base_str = str(base_root)
    referenced: set[Path] = set()
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return referenced
    self_pid = os.getpid()
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        if int(name) == self_pid:
            continue
        try:
            cwd = (entry / "cwd").resolve(strict=True)
            if cwd == base_root.resolve() or base_root.resolve() in cwd.parents:
                referenced.add(cwd)
        except OSError:
            pass
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore")
        if base_str not in cmdline:
            continue
        for tok in cmdline.split(" "):
            if tok.startswith(base_str):
                try:
                    referenced.add(Path(tok).resolve())
                except OSError:
                    pass
    return referenced


WORKER_TEMP_ROOT_ENV = "PANTHEON_WORKER_TEMP_ROOT"
DEFAULT_WORKER_TEMP_ROOT = "/tmp/pantheon-worker-temp"
_WORKER_TEMP_NAME_RE = re.compile(r"^(\d+)-([A-Za-z0-9_.-]+)$")


def worker_temp_root(config: Mapping[str, Any] | None = None) -> Path:
    """Single configurable root that holds one temp directory per worker."""
    configured = os.environ.get(WORKER_TEMP_ROOT_ENV, "").strip()
    if not configured and isinstance(config, Mapping):
        raw = config.get("worker_worktree_cleanup")
        if isinstance(raw, Mapping):
            configured = str(raw.get("worker_temp_root") or "").strip()
    return Path(os.path.expanduser(configured or DEFAULT_WORKER_TEMP_ROOT))


def _safe_run_id(run_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(run_id)).lstrip(".") or "run"


def create_worker_temp_dir(run_id: str, pid: int, root: Path | None = None) -> Path:
    """Create ``<root>/<pid>-<run_id>`` (mode 0700). The name encodes the owner."""
    base = (Path(root) if root is not None else worker_temp_root()).absolute()
    if first_symlink_component(base) is not None:
        raise RuntimeError(f"worker temp root contains a symlink: {base}")
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{int(pid)}-{_safe_run_id(run_id)}"
    # Never adopt a pre-existing directory or a symlink to somebody else's run.
    path.mkdir(mode=0o700)
    return path


def remove_worker_temp_dir(path: Path, root: Path | None = None) -> bool:
    """Remove one worker temp dir; refuses anything not directly under the root."""
    base = Path(root) if root is not None else worker_temp_root()
    target = Path(path)
    try:
        if first_symlink_component(base) is not None or target.parent.absolute() != base.absolute():
            return False
        if target.is_symlink():
            target.unlink()
            return True
        if not target.is_dir() or not _WORKER_TEMP_NAME_RE.match(target.name):
            return False
        shutil.rmtree(target, ignore_errors=True)
        return not target.exists()
    except (OSError, RuntimeError):
        return False


def _worker_runner_alive(pid: int, run_id: str) -> bool:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    # A recycled pid can only keep a dir longer (another runner), never delete a live one.
    return b"worker_runner" in raw


def prune_orphan_worker_temp(
    root: Path | None = None,
    *,
    is_alive: Callable[[int, str], bool] | None = None,
) -> list[str]:
    """Remove worker temp dirs directly under ``root`` whose runner is gone.

    Symlinks are unlinked (never followed); entries not matching the
    ``<pid>-<run_id>`` naming are left alone; a live runner's dir is kept.
    """
    base = Path(root) if root is not None else worker_temp_root()
    alive = is_alive or _worker_runner_alive
    removed: list[str] = []
    try:
        # A worker's private /proc cannot establish host liveness. Even its
        # writable child would lose files to rmtree through the read-only
        # parent. Check the mount itself so aliases and env -i cannot bypass it.
        if first_symlink_component(base) is not None or os.statvfs(base).f_flag & os.ST_RDONLY:
            return removed
        entries = list(os.scandir(base))
    except (OSError, RuntimeError):
        return removed
    for entry in entries:
        match = _WORKER_TEMP_NAME_RE.match(entry.name)
        if not match:
            continue
        try:
            if entry.is_symlink():
                os.unlink(entry.path)
                removed.append(entry.name)
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        pid = int(match.group(1))
        if alive(pid, match.group(2)):
            continue
        shutil.rmtree(entry.path, ignore_errors=True)
        if not os.path.lexists(entry.path):
            removed.append(entry.name)
    return removed


CODEX_WORKER_HOME_ROOT_ENV = "PANTHEON_CODEX_WORKER_HOME_ROOT"
DEFAULT_CODEX_WORKER_HOME_SUBPATH = Path(".cache") / "pantheon" / "codex-workers"
_CODEX_REMOTE_PLUGIN_CATALOG_FILENAME_RE = re.compile(r"^[0-9a-f]{16,64}\.json$")
_SETTLED_WORKER_STATUSES = frozenset({"completed", "failed", "superseded"})
_TERMINAL_RUNNER_RECEIPT_STATUSES = frozenset({"completed", "failed", "promotion_drained"})
_TERMINAL_QUEUE_STATUSES = frozenset({"completed", "failed", "done", "cancelled", "superseded"})
_SETTLED_RECOVERY_RECEIPT_STATUSES = frozenset(
    {"materialized", "reassigned", "held", "settled", "superseded", "completed", "failed"}
)
_MAX_RUNNER_RECEIPT_BYTES = 2 * 1024 * 1024


def codex_worker_home_root(config: Mapping[str, Any] | None = None) -> Path:
    """Managed root holding per-run isolated Codex worker CLI homes."""
    configured = os.environ.get(CODEX_WORKER_HOME_ROOT_ENV, "").strip()
    if not configured and isinstance(config, Mapping):
        raw = config.get("worker_worktree_cleanup")
        if isinstance(raw, Mapping):
            configured = str(raw.get("codex_worker_home_root") or "").strip()
    if configured:
        return Path(os.path.expanduser(configured))
    return Path.home() / DEFAULT_CODEX_WORKER_HOME_SUBPATH


def normalize_codex_worker_run_id(run_id: Any) -> str:
    """Match .orchestrator/bin/codex run-id normalization, failing closed on traversal."""
    raw = str(run_id or "")
    if not raw:
        return ""
    replaced = re.sub(r"[^A-Za-z0-9_.-]", "-", raw)
    squeezed = re.sub(r"-+", "-", replaced)
    normalized = squeezed.strip("-")
    if not normalized or normalized in {".", ".."} or "/" in normalized or "\\" in normalized:
        return ""
    return normalized


def _protected_shared_codex_homes(config: Mapping[str, Any] | None) -> set[Path]:
    protected: set[Path] = set()
    home = Path.home()
    candidates: list[Path] = [
        home / ".codex",
        home / ".codex2",
        home / ".codex-lupin",
    ]
    if isinstance(config, Mapping):
        providers = config.get("providers")
        if isinstance(providers, Mapping):
            for provider in providers.values():
                if not isinstance(provider, Mapping):
                    continue
                codex_cfg = provider.get("codex")
                if not isinstance(codex_cfg, Mapping):
                    continue
                raw_home = str(codex_cfg.get("codex_home") or "").strip()
                if raw_home:
                    candidates.append(Path(os.path.expanduser(raw_home)))
    for candidate in candidates:
        try:
            protected.add(candidate.resolve())
        except OSError:
            continue
    return protected


_AncestorChain = tuple[tuple[str, int, int], ...]


def _open_no_follow_dir_component(
    name: str,
    *,
    dir_fd: int,
) -> tuple[int | None, str | None]:
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        return None, "invalid_path"
    flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        return os.open(name, flags, dir_fd=dir_fd), None
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlink_refused"
        if exc.errno == errno.ENOTDIR:
            try:
                st = os.lstat(name, dir_fd=dir_fd)
                if stat.S_ISLNK(st.st_mode):
                    return None, "symlink_refused"
            except OSError:
                pass
            return None, "not_a_directory"
        return None, f"os_error:{exc.errno}"


def _verify_fd_live_path(fd: int, expected_path: Path) -> bool:
    """Confirm an open directory fd still points at expected_path when /proc/self/fd exists."""
    try:
        live = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        if not os.path.isdir("/proc/self/fd"):
            return True
        return False
    return live == str(expected_path)


def _open_no_follow_abs_dir(
    path: Path,
    *,
    expected_chain: _AncestorChain | None = None,
) -> tuple[int | None, _AncestorChain | None, str | None]:
    """Walk an absolute path from '/' one component at a time without following symlinks."""
    if not path.is_absolute():
        return None, None, "invalid_path"
    parts = path.parts
    if not parts or parts[0] != os.sep or any(p in {"", ".", ".."} for p in parts[1:]):
        return None, None, "invalid_path"
    root_flags = (
        os.O_RDONLY
        | os.O_DIRECTORY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        cur_fd = os.open(os.sep, root_flags)
    except OSError as exc:
        return None, None, f"os_error:{exc.errno}"
    try:
        cur_st = os.fstat(cur_fd)
        root_entry = (os.sep, cur_st.st_dev, cur_st.st_ino)
        if expected_chain is not None and (not expected_chain or expected_chain[0] != root_entry):
            return None, None, "path_changed"
        chain: list[tuple[str, int, int]] = [root_entry]
        for idx, part in enumerate(parts[1:], start=1):
            next_fd, err = _open_no_follow_dir_component(part, dir_fd=cur_fd)
            if next_fd is None:
                return None, None, err
            try:
                next_st = os.fstat(next_fd)
                parent_st = os.stat("..", dir_fd=next_fd)
                if (parent_st.st_dev, parent_st.st_ino) != (cur_st.st_dev, cur_st.st_ino):
                    os.close(next_fd)
                    return None, None, "path_changed"
            except OSError as exc:
                try:
                    os.close(next_fd)
                except OSError:
                    pass
                return None, None, f"os_error:{exc.errno}"
            os.close(cur_fd)
            cur_fd = next_fd
            cur_st = next_st
            entry = (part, cur_st.st_dev, cur_st.st_ino)
            chain.append(entry)
            if expected_chain is not None and (
                idx >= len(expected_chain) or expected_chain[idx] != entry
            ):
                return None, None, "path_changed"
        chain_tuple = tuple(chain)
        if expected_chain is not None and chain_tuple != expected_chain:
            return None, None, "path_changed"
        if not _verify_fd_live_path(cur_fd, path):
            return None, None, "path_changed"
        handed_fd = cur_fd
        cur_fd = -1
        return handed_fd, chain_tuple, None
    except OSError as exc:
        return None, None, f"os_error:{exc.errno}"
    finally:
        if cur_fd >= 0:
            try:
                os.close(cur_fd)
            except OSError:
                pass


def _open_and_validate_codex_worker_home_root(
    base_root: Path,
    config: Mapping[str, Any] | None,
) -> tuple[int | None, Path | None, _AncestorChain | None, str | None]:
    raw = Path(os.path.expanduser(str(base_root)))
    if not raw.is_absolute() or ".." in raw.parts:
        return None, None, None, "invalid_root"
    base_fd, root_chain, open_err = _open_no_follow_abs_dir(raw)
    if base_fd is None or root_chain is None:
        return None, None, None, open_err or "root_unavailable"
    try:
        chain_ids = {(dev, ino) for _part, dev, ino in root_chain}
        base_id = (root_chain[-1][1], root_chain[-1][2])
        home_resolved = Path.home().resolve()
        if raw in {Path("/"), home_resolved}:
            return None, None, None, "protected_root_refused"
        if base_id == (root_chain[0][1], root_chain[0][2]):
            return None, None, None, "protected_root_refused"
        try:
            home_st = os.stat(home_resolved)
            if base_id == (home_st.st_dev, home_st.st_ino):
                return None, None, None, "protected_root_refused"
        except OSError:
            return None, None, None, "protected_root_refused"
        for shared_home in _protected_shared_codex_homes(config):
            if _paths_overlap(raw, shared_home):
                return None, None, None, "protected_root_refused"
            try:
                shared_st = os.stat(shared_home)
                if (shared_st.st_dev, shared_st.st_ino) in chain_ids:
                    return None, None, None, "protected_root_refused"
            except OSError:
                pass
        env_home = os.environ.get("CODEX_HOME", "").strip()
        if env_home:
            try:
                env_resolved = Path(os.path.expanduser(env_home)).resolve()
            except OSError:
                return None, None, None, "protected_root_refused"
            if raw == env_resolved or _path_is_within(raw, env_resolved):
                return None, None, None, "protected_root_refused"
            try:
                env_st = os.stat(env_resolved)
                if (env_st.st_dev, env_st.st_ino) in chain_ids:
                    return None, None, None, "protected_root_refused"
            except OSError:
                pass
        handed_fd = base_fd
        base_fd = -1
        return handed_fd, raw, root_chain, None
    except (RuntimeError, OSError):
        return None, None, None, "root_unavailable"
    finally:
        if base_fd >= 0:
            try:
                os.close(base_fd)
            except OSError:
                pass


def _open_and_validate_codex_runner_status_dir(
    config: Mapping[str, Any],
) -> tuple[Path | None, _AncestorChain | None, str | None]:
    if not isinstance(config, Mapping):
        return None, None, "status_dir_unavailable"
    paths = config.get("paths")
    if not isinstance(paths, Mapping):
        return None, None, "status_dir_unavailable"
    status_dir: Path | None = None
    if paths.get("state_file"):
        try:
            state_dir = config_path(dict(config), "state_file").parent
            root = state_dir if state_dir.name == "worker-runtime" else state_dir / "worker-runtime"
            status_dir = root / "status"
        except (KeyError, OSError, ValueError):
            return None, None, "status_dir_unavailable"
    elif paths.get("status_file"):
        try:
            status_dir = (
                config_path(dict(config), "status_file").parent
                / ".orchestrator"
                / "worker-runtime"
                / "status"
            )
        except (KeyError, OSError, ValueError):
            return None, None, "status_dir_unavailable"
    else:
        return None, None, "status_dir_unavailable"
    status_fd, status_chain, err = _open_no_follow_abs_dir(status_dir)
    if status_fd is None or status_chain is None:
        return None, None, err or "status_dir_unavailable"
    try:
        os.close(status_fd)
    except OSError:
        pass
    return status_dir, status_chain, None


def _is_codex_command(command: Any) -> bool:
    if not isinstance(command, list) or not command:
        return False
    exe = str(command[0] or "").strip()
    return bool(exe) and Path(exe).name == "codex"


def _is_codex_worker_record(worker: Mapping[str, Any]) -> bool:
    mode = str(worker.get("mode") or "").strip().lower()
    provider = str(worker.get("provider") or "").strip().lower()
    run_id = str(worker.get("run_id") or "").strip().lower()
    return (
        mode == "codex"
        or provider.startswith("codex")
        or _is_codex_command(worker.get("command"))
        or run_id.startswith("codex-")
    )


def _read_codex_runner_receipt(
    status_dir: Path,
    status_chain: _AncestorChain,
    home_name: str,
) -> tuple[dict[str, Any] | None, str | None]:
    dir_fd, _chain, dir_err = _open_no_follow_abs_dir(status_dir, expected_chain=status_chain)
    if dir_fd is None:
        if dir_err == "symlink_refused":
            return None, "symlink_refused"
        if dir_err in {"missing", "path_changed", "not_a_directory", "invalid_path"}:
            return None, "status_dir_path_changed"
        return None, dir_err or "status_dir_unavailable"
    file_fd: int | None = None
    receipt_name = f"{home_name}.json"
    try:
        flags = (
            os.O_RDONLY
            | os.O_NOFOLLOW
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            file_fd = os.open(receipt_name, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return None, "unverified_missing_receipt"
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None, "receipt_symlink_refused"
            if exc.errno == errno.ENXIO:
                return None, "receipt_not_regular_file"
            return None, f"receipt_open_error:{exc.errno}"
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "receipt_not_regular_file"
        if st.st_size > _MAX_RUNNER_RECEIPT_BYTES:
            return None, "receipt_too_large"
        before_st = os.lstat(receipt_name, dir_fd=dir_fd)
        if stat.S_ISLNK(before_st.st_mode):
            return None, "receipt_symlink_refused"
        if not stat.S_ISREG(before_st.st_mode):
            return None, "receipt_not_regular_file"
        if (before_st.st_dev, before_st.st_ino) != (st.st_dev, st.st_ino):
            return None, "receipt_changed_during_read"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(file_fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_RUNNER_RECEIPT_BYTES:
                return None, "receipt_too_large"
            chunks.append(chunk)
        after_st = os.lstat(receipt_name, dir_fd=dir_fd)
        if not stat.S_ISREG(after_st.st_mode) or (after_st.st_dev, after_st.st_ino) != (
            st.st_dev,
            st.st_ino,
        ):
            return None, "receipt_changed_during_read"
        if not _verify_fd_live_path(dir_fd, status_dir):
            return None, "status_dir_path_changed"
        raw_bytes = b"".join(chunks)
    except OSError as exc:
        return None, f"receipt_read_error:{exc.errno}"
    finally:
        if file_fd is not None:
            try:
                os.close(file_fd)
            except OSError:
                pass
        try:
            os.close(dir_fd)
        except OSError:
            pass
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "unverified_malformed_receipt"
    if not isinstance(payload, dict):
        return None, "unverified_malformed_receipt"
    if normalize_codex_worker_run_id(payload.get("run_id")) != home_name:
        return None, "receipt_run_id_mismatch"
    if not _is_codex_command(payload.get("command")):
        return None, "not_codex_worker_receipt"
    return payload, None


def _scan_live_codex_worker_homes(base_root: Path) -> set[str]:
    """Return normalized Codex worker home names referenced by live /proc processes."""
    referenced: set[str] = set()
    try:
        resolved_base = base_root.resolve()
    except OSError:
        return referenced
    prefixes = tuple(
        dict.fromkeys(
            prefix.rstrip(os.sep) + os.sep
            for prefix in (str(resolved_base), str(base_root))
            if prefix
        )
    )

    def _record_path_str(value: str) -> None:
        if not value:
            return
        for prefix in prefixes:
            if value.startswith(prefix):
                remainder = value[len(prefix) :]
                child = remainder.split(os.sep, 1)[0]
                norm = normalize_codex_worker_run_id(child)
                if norm:
                    referenced.add(norm)
                return

    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return referenced
    self_pid = os.getpid()
    for entry in entries:
        name = entry.name
        if not name.isdigit() or int(name) == self_pid:
            continue
        try:
            cwd = (entry / "cwd").resolve(strict=True)
            if resolved_base in cwd.parents:
                norm = normalize_codex_worker_run_id(cwd.relative_to(resolved_base).parts[0])
                if norm:
                    referenced.add(norm)
        except OSError:
            pass
        try:
            raw_cmd = (entry / "cmdline").read_bytes()
        except OSError:
            raw_cmd = b""
        if raw_cmd:
            for part in raw_cmd.split(b"\x00"):
                if not part:
                    continue
                token = part.decode("utf-8", errors="ignore")
                _record_path_str(token)
                if token.startswith("CODEX_HOME="):
                    _record_path_str(token[len("CODEX_HOME=") :])
                elif token.startswith("ORCH_RUN_ID="):
                    norm = normalize_codex_worker_run_id(token[len("ORCH_RUN_ID=") :])
                    if norm:
                        referenced.add(norm)
        try:
            raw_env = (entry / "environ").read_bytes()
        except OSError:
            raw_env = b""
        if raw_env:
            for item in raw_env.split(b"\x00"):
                if item.startswith(b"CODEX_HOME="):
                    val = item[len(b"CODEX_HOME=") :].decode("utf-8", errors="ignore")
                    _record_path_str(val)
                elif item.startswith(b"ORCH_RUN_ID="):
                    val = item[len(b"ORCH_RUN_ID=") :].decode("utf-8", errors="ignore")
                    norm = normalize_codex_worker_run_id(val)
                    if norm:
                        referenced.add(norm)
    return referenced


def _inspect_codex_catalog_dir(
    base_fd: int,
    resolved_root: Path,
    root_chain: _AncestorChain,
    home_name: str,
) -> tuple[str, _AncestorChain | None, list[tuple[str, int, tuple[int, int]]]]:
    """Inspect <home>/cache/remote_plugin_catalog without following symlinks or retaining fds.

    Returns (status, catalog_ancestor_chain, [(filename, size_bytes, (st_dev, st_ino)), ...]).
    """
    base_id = (root_chain[-1][1], root_chain[-1][2])
    home_fd, home_err = _open_no_follow_dir_component(home_name, dir_fd=base_fd)
    if home_fd is None:
        return ("no_catalog" if home_err == "missing" else (home_err or "os_error")), None, []
    cache_fd: int | None = None
    catalog_fd: int | None = None
    try:
        try:
            home_st = os.fstat(home_fd)
            home_parent = os.stat("..", dir_fd=home_fd)
        except OSError as exc:
            return f"os_error:{exc.errno}", None, []
        if (home_parent.st_dev, home_parent.st_ino) != base_id:
            return "path_changed", None, []

        cache_fd, cache_err = _open_no_follow_dir_component("cache", dir_fd=home_fd)
        if cache_fd is None:
            return (
                "no_catalog" if cache_err == "missing" else (cache_err or "os_error")
            ), None, []
        try:
            cache_st = os.fstat(cache_fd)
            cache_parent = os.stat("..", dir_fd=cache_fd)
        except OSError as exc:
            return f"os_error:{exc.errno}", None, []
        if (cache_parent.st_dev, cache_parent.st_ino) != (home_st.st_dev, home_st.st_ino):
            return "path_changed", None, []

        catalog_fd, cat_err = _open_no_follow_dir_component(
            "remote_plugin_catalog", dir_fd=cache_fd
        )
        if catalog_fd is None:
            return (
                "no_catalog" if cat_err == "missing" else (cat_err or "os_error")
            ), None, []
        try:
            cat_st = os.fstat(catalog_fd)
            cat_parent = os.stat("..", dir_fd=catalog_fd)
        except OSError as exc:
            return f"os_error:{exc.errno}", None, []
        if (cat_parent.st_dev, cat_parent.st_ino) != (cache_st.st_dev, cache_st.st_ino):
            return "path_changed", None, []

        target_path = resolved_root / home_name / "cache" / "remote_plugin_catalog"
        if not _verify_fd_live_path(catalog_fd, target_path):
            return "path_changed", None, []

        catalog_chain: _AncestorChain = root_chain + (
            (home_name, home_st.st_dev, home_st.st_ino),
            ("cache", cache_st.st_dev, cache_st.st_ino),
            ("remote_plugin_catalog", cat_st.st_dev, cat_st.st_ino),
        )
        try:
            names = sorted(os.listdir(catalog_fd))
        except OSError as exc:
            return f"os_error:{exc.errno}", None, []
        files: list[tuple[str, int, tuple[int, int]]] = []
        for entry_name in names:
            try:
                st = os.lstat(entry_name, dir_fd=catalog_fd)
            except FileNotFoundError:
                continue
            except OSError as exc:
                return f"os_error:{exc.errno}", None, []
            if stat.S_ISLNK(st.st_mode):
                return "symlink_refused", None, []
            if (
                _CODEX_REMOTE_PLUGIN_CATALOG_FILENAME_RE.fullmatch(entry_name)
                and stat.S_ISREG(st.st_mode)
                and st.st_nlink == 1
            ):
                files.append((entry_name, int(st.st_size), (st.st_dev, st.st_ino)))
        if not files:
            return "no_catalog", None, []
        return "has_catalog", catalog_chain, files
    finally:
        if catalog_fd is not None:
            try:
                os.close(catalog_fd)
            except OSError:
                pass
        if cache_fd is not None:
            try:
                os.close(cache_fd)
            except OSError:
                pass
        try:
            os.close(home_fd)
        except OSError:
            pass


def _unlink_verified_codex_catalog_file(
    resolved_root: Path,
    home_name: str,
    catalog_chain: _AncestorChain,
    filename: str,
    expected_file_id: tuple[int, int],
) -> tuple[str, int]:
    """Re-bind every ancestor from '/' and verify directory + file identities before unlink."""
    target_dir = resolved_root / home_name / "cache" / "remote_plugin_catalog"
    cat_fd, _chain, cat_err = _open_no_follow_abs_dir(target_dir, expected_chain=catalog_chain)
    if cat_fd is None:
        if cat_err == "symlink_refused":
            return "symlink_refused", 0
        if cat_err in {"missing", "path_changed", "not_a_directory", "invalid_path"}:
            return "path_changed", 0
        return "failed", 0
    try:
        try:
            st = os.lstat(filename, dir_fd=cat_fd)
        except FileNotFoundError:
            return "missing", 0
        except OSError:
            return "failed", 0
        if stat.S_ISLNK(st.st_mode):
            return "symlink_refused", 0
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return "path_changed", 0
        if (st.st_dev, st.st_ino) != expected_file_id:
            return "path_changed", 0
        if not _verify_fd_live_path(cat_fd, target_dir):
            return "path_changed", 0
        try:
            os.unlink(filename, dir_fd=cat_fd)
        except FileNotFoundError:
            return "missing", 0
        except OSError:
            return "failed", 0
        return "removed", int(st.st_size)
    finally:
        try:
            os.close(cat_fd)
        except OSError:
            pass


def reclaim_codex_worker_catalogs(
    config: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    root: Path | None = None,
    include_unregistered: bool = False,
    max_homes: int | None = None,
    is_pid_alive: Callable[[int | None], bool] | None = None,
    live_home_scanner: Callable[[Path], set[str]] | None = None,
) -> dict[str, Any]:
    """Reclaim generated cache/remote_plugin_catalog/*.json payloads from settled Codex worker homes.

    Preserves the shared CLI home and each run's auth.json, config.toml,
    models_cache.json, sessions, sqlite audit/state logs, and worktree.
    Fails closed on active runs, pending same-home leases or retries,
    unverified/missing receipts, path changes, overlaps, or symlinks.
    """
    settings = worktree_cleanup_settings(dict(config) if isinstance(config, Mapping) else {})
    cap = (
        max(0, int(max_homes))
        if max_homes is not None
        else max(0, int(settings["max_removals_per_tick"]))
    )
    summary: dict[str, Any] = {
        "enabled": bool(settings["enabled"]),
        "root": "",
        "include_unregistered": bool(include_unregistered),
        "cap": cap,
        "checked_homes": 0,
        "reclaimed_homes": 0,
        "removed_files": 0,
        "reclaimed_bytes": 0,
        "skipped": 0,
        "failed": 0,
        "symlink_refused": 0,
        "details": [],
    }
    if not settings["enabled"] or cap <= 0:
        return summary

    status_dir, status_chain, status_err = _open_and_validate_codex_runner_status_dir(config)
    if status_dir is None or status_chain is None:
        if status_err == "symlink_refused":
            summary["symlink_refused"] += 1
        return summary

    configured_root = Path(root) if root is not None else codex_worker_home_root(config)
    base_fd, resolved_root, root_chain, root_err = _open_and_validate_codex_worker_home_root(
        configured_root, config
    )
    if base_fd is None or resolved_root is None or root_chain is None:
        if root_err == "symlink_refused":
            summary["symlink_refused"] += 1
        return summary
    summary["root"] = str(resolved_root)

    try:
        workers_map = state.get("workers") if isinstance(state, Mapping) else {}
        workers_by_home: dict[str, list[Any]] = {}
        if isinstance(workers_map, Mapping):
            for w_key, worker in workers_map.items():
                names: set[str] = set()
                norm_key = normalize_codex_worker_run_id(w_key)
                if norm_key:
                    names.add(norm_key)
                if isinstance(worker, Mapping):
                    norm_run = normalize_codex_worker_run_id(worker.get("run_id"))
                    if norm_run:
                        names.add(norm_run)
                for norm in names:
                    workers_by_home.setdefault(norm, []).append(worker)

        reserved_homes: set[str] = set()
        env_codex_home = os.environ.get("CODEX_HOME", "").strip()
        if env_codex_home:
            try:
                env_codex_resolved = Path(os.path.expanduser(env_codex_home)).resolve()
                if (
                    _path_is_within(env_codex_resolved, resolved_root)
                    and env_codex_resolved != resolved_root
                ):
                    norm_env = normalize_codex_worker_run_id(
                        env_codex_resolved.relative_to(resolved_root).parts[0]
                    )
                    if norm_env:
                        reserved_homes.add(norm_env)
            except OSError:
                pass
        supervisor_state = state.get("supervisor") if isinstance(state, Mapping) else {}
        reservations = (
            supervisor_state.get("runtime_phase_reservations")
            if isinstance(supervisor_state, Mapping)
            else {}
        )
        if isinstance(reservations, Mapping):
            for reservation in reservations.values():
                if not isinstance(reservation, Mapping):
                    continue
                receipt = reservation.get("launch_receipt")
                worker = receipt.get("worker") if isinstance(receipt, Mapping) else None
                if isinstance(worker, Mapping):
                    norm = normalize_codex_worker_run_id(worker.get("run_id"))
                    if norm:
                        reserved_homes.add(norm)

        unsettled_queue_homes: set[str] = set()
        unsettled_queue_event_ids: set[str] = set()
        queue_state = state.get("queue") if isinstance(state, Mapping) else {}
        queue_events = queue_state.get("events") if isinstance(queue_state, Mapping) else {}
        if isinstance(queue_events, Mapping):
            for event_id, record in queue_events.items():
                if not isinstance(record, Mapping):
                    continue
                rec_status = str(record.get("status") or "").strip().lower()
                if rec_status in _TERMINAL_QUEUE_STATUSES:
                    continue
                if event_id:
                    unsettled_queue_event_ids.add(str(event_id).strip())
                for field in ("run_id", "lease_owner", "retry_parent_run_id"):
                    norm = normalize_codex_worker_run_id(record.get(field))
                    if norm:
                        unsettled_queue_homes.add(norm)

        pending_recovery_homes: set[str] = set()
        recovery_receipts = (
            state.get("worker_recovery_receipts") if isinstance(state, Mapping) else {}
        )
        if isinstance(recovery_receipts, Mapping):
            for rec in recovery_receipts.values():
                if not isinstance(rec, Mapping):
                    continue
                rec_status = str(rec.get("status") or "").strip().lower()
                if rec_status in _SETTLED_RECOVERY_RECEIPT_STATUSES:
                    continue
                for field in ("worker_run_id", "run_id"):
                    norm = normalize_codex_worker_run_id(rec.get(field))
                    if norm:
                        pending_recovery_homes.add(norm)

        if include_unregistered:
            try:
                candidate_names = sorted(os.listdir(base_fd))
            except OSError:
                return summary
        else:
            candidate_names = sorted(
                home_name
                for home_name, bound in workers_by_home.items()
                if bound
                and all(
                    isinstance(w, Mapping)
                    and _is_codex_worker_record(w)
                    and str(w.get("status") or "").strip().lower() in _SETTLED_WORKER_STATUSES
                    for w in bound
                )
            )
            if not candidate_names:
                return summary

        alive_fn = is_pid_alive or pid_is_alive
        scanner_fn = live_home_scanner or _scan_live_codex_worker_homes
        live_homes: set[str] | None = None
        processed_homes = 0
        max_details = 100

        def _record_detail(entry: dict[str, Any]) -> None:
            if len(summary["details"]) < max_details:
                summary["details"].append(entry)

        for home_name in candidate_names:
            if processed_homes >= cap:
                break
            if home_name != normalize_codex_worker_run_id(home_name):
                summary["skipped"] += 1
                continue

            inspect_status, catalog_chain, catalog_files = _inspect_codex_catalog_dir(
                base_fd, resolved_root, root_chain, home_name
            )
            if inspect_status == "no_catalog":
                continue
            summary["checked_homes"] += 1
            if inspect_status == "symlink_refused":
                summary["symlink_refused"] += 1
                _record_detail({"home": home_name, "disposition": "symlink_refused"})
                continue
            if inspect_status == "path_changed":
                summary["skipped"] += 1
                _record_detail({"home": home_name, "disposition": "path_changed"})
                continue
            if inspect_status != "has_catalog" or catalog_chain is None:
                summary["failed"] += 1
                _record_detail({"home": home_name, "disposition": inspect_status})
                processed_homes += 1
                continue

            if home_name in reserved_homes:
                summary["skipped"] += 1
                _record_detail({"home": home_name, "disposition": "active_reservation"})
                continue
            if home_name in unsettled_queue_homes:
                summary["skipped"] += 1
                _record_detail(
                    {"home": home_name, "disposition": "pending_queue_retry_or_lease"}
                )
                continue
            if home_name in pending_recovery_homes:
                summary["skipped"] += 1
                _record_detail(
                    {"home": home_name, "disposition": "pending_recovery_receipt"}
                )
                continue

            bound_workers = workers_by_home.get(home_name, [])
            skip_reason: str | None = None
            if bound_workers:
                for worker in bound_workers:
                    if not isinstance(worker, Mapping) or not _is_codex_worker_record(worker):
                        skip_reason = "non_codex_worker_binding"
                        break
                    w_status = str(worker.get("status") or "").strip().lower()
                    if w_status not in _SETTLED_WORKER_STATUSES:
                        skip_reason = "active_or_pending_retry_worker"
                        break
                    if alive_fn(worker.get("pid")) or alive_fn(worker.get("child_pid")):
                        skip_reason = "worker_pid_alive"
                        break
                    qid = str(worker.get("queue_event_id") or "").strip()
                    if qid and qid in unsettled_queue_event_ids:
                        skip_reason = "pending_queue_retry_or_lease"
                        break
            if skip_reason is not None:
                summary["skipped"] += 1
                _record_detail({"home": home_name, "disposition": skip_reason})
                continue

            receipt, receipt_err = _read_codex_runner_receipt(status_dir, status_chain, home_name)
            if receipt is None:
                if receipt_err in {"receipt_symlink_refused", "symlink_refused"}:
                    summary["symlink_refused"] += 1
                else:
                    summary["skipped"] += 1
                _record_detail(
                    {"home": home_name, "disposition": receipt_err or "unverified_missing_receipt"}
                )
                continue

            if alive_fn(receipt.get("pid")) or alive_fn(receipt.get("child_pid")):
                summary["skipped"] += 1
                _record_detail({"home": home_name, "disposition": "receipt_pid_alive"})
                continue

            receipt_status = str(receipt.get("status") or "").strip().lower()
            receipt_finished_at = str(receipt.get("finished_at") or "").strip()
            receipt_terminal = (
                receipt_status in _TERMINAL_RUNNER_RECEIPT_STATUSES
                and bool(receipt_finished_at)
            )
            settled_recovery = bool(bound_workers) and all(
                str(w.get("status") or "").strip().lower() in {"failed", "superseded"}
                for w in bound_workers
            )
            if not receipt_terminal and not settled_recovery:
                summary["skipped"] += 1
                _record_detail({"home": home_name, "disposition": "receipt_not_terminal"})
                continue

            if live_homes is None:
                live_homes = scanner_fn(resolved_root)
            if home_name in live_homes:
                summary["skipped"] += 1
                _record_detail({"home": home_name, "disposition": "live_process_reference"})
                continue

            home_removed = 0
            home_bytes = 0
            home_failed = False
            home_symlink_refused = False
            home_path_changed = False
            for filename, size_bytes, expected_file_id in catalog_files:
                outcome, unlinked_size = _unlink_verified_codex_catalog_file(
                    resolved_root, home_name, catalog_chain, filename, expected_file_id
                )
                if outcome == "missing":
                    continue
                if outcome == "symlink_refused":
                    home_symlink_refused = True
                    break
                if outcome == "path_changed":
                    home_path_changed = True
                    break
                if outcome != "removed":
                    home_failed = True
                    continue
                home_removed += 1
                home_bytes += unlinked_size if unlinked_size >= 0 else size_bytes

            if home_symlink_refused:
                summary["symlink_refused"] += 1
                _record_detail({"home": home_name, "disposition": "symlink_refused"})
            if home_path_changed:
                summary["skipped"] += 1
                _record_detail({"home": home_name, "disposition": "path_changed"})
            if home_removed > 0:
                summary["reclaimed_homes"] += 1
                summary["removed_files"] += home_removed
                summary["reclaimed_bytes"] += home_bytes
                if home_failed:
                    disposition = "reclaimed_partial_error"
                elif home_path_changed:
                    disposition = "reclaimed_partial_path_changed"
                else:
                    disposition = "reclaimed"
                _record_detail(
                    {
                        "home": home_name,
                        "disposition": disposition,
                        "removed_files": home_removed,
                        "reclaimed_bytes": home_bytes,
                    }
                )
            if home_failed:
                summary["failed"] += 1
                if home_removed == 0:
                    _record_detail({"home": home_name, "disposition": "unlink_failed"})
            if home_removed > 0 or home_failed:
                processed_homes += 1
    finally:
        try:
            os.close(base_fd)
        except OSError:
            pass

    return summary


def _worktree_archive_root(config: dict[str, Any]) -> Path:
    archive_root = Path(os.path.expanduser(str(worktree_cleanup_settings(config)["archive_root"])))
    if not archive_root.is_absolute():
        archive_root = config_path(config, "status_file").parents[0] / archive_root
    return archive_root


def antigravity_cli_roots(config: Mapping[str, Any]) -> list[Path]:
    """CLI state directories of every configured Antigravity provider home."""

    from adapters.antigravity import antigravity_cli_root

    roots: list[Path] = []
    providers = config.get("providers")
    for provider_id, provider in (providers.items() if isinstance(providers, Mapping) else []):
        if not isinstance(provider, Mapping) or provider.get("delivery_mode") != "antigravity":
            continue
        root = antigravity_cli_root(dict(config), str(provider_id))
        if root not in roots:
            roots.append(root)
    return roots


def sweep_host_storage(config: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Apply the host directory caps; host Supervisor maintenance only.

    Runs at the orphan-prune cadence.  Covers the dirty-worktree archive root,
    worker temp entries that are not per-run dirs (those belong to
    ``prune_orphan_worker_temp``), Antigravity CLI history, and idle one-off
    entries that task commands leave directly under ``host_temp_root``.
    """

    settings = host_storage.host_storage_settings(config)
    if not any(
        settings[key] > 0
        for key in (
            "archive_retention_days",
            "archive_max_total_gb",
            "worker_temp_idle_hours",
            "antigravity_cli_retention_days",
            "host_temp_idle_hours",
        )
    ):
        return {}
    limit = max(0, int(settings["max_deletions_per_pass"]))
    now = time.time()
    temp_root = worker_temp_root(config)
    cli_roots = (
        antigravity_cli_roots(config) if settings["antigravity_cli_retention_days"] > 0 else []
    )
    cleanup = config.get("worker_worktree_cleanup")
    cleanup = cleanup if isinstance(cleanup, Mapping) else {}
    host_temp_roots = (
        [Path(os.path.expanduser(str(cleanup.get("host_temp_root") or "/tmp")))]
        if settings["host_temp_idle_hours"] > 0
        else []
    )
    references = host_storage.live_path_references([temp_root, *cli_roots, *host_temp_roots])
    archives = host_storage.sweep_worktree_archives(
        _worktree_archive_root(config),
        retention_seconds=settings["archive_retention_days"] * 86400,
        max_total_bytes=int(settings["archive_max_total_gb"] * host_storage.GIB),
        now=now,
        max_deletions=limit,
    )
    temp = host_storage.sweep_idle_entries(
        temp_root,
        idle_seconds=settings["worker_temp_idle_hours"] * 3600,
        references=references,
        now=now,
        skip_name=lambda name: bool(_WORKER_TEMP_NAME_RE.match(name)),
        max_deletions=limit,
    )
    antigravity = {"removed": 0, "freed_bytes": 0}
    for cli_root in cli_roots:
        result = host_storage.sweep_antigravity_cli_history(
            cli_root,
            retention_seconds=settings["antigravity_cli_retention_days"] * 86400,
            references=references,
            now=now,
            max_deletions=limit,
        )
        antigravity["removed"] += result["removed"]
        antigravity["freed_bytes"] += result["freed_bytes"]
    host_temp: dict[str, Any] = {"removed": [], "failed": [], "linked_worktrees": [], "freed_bytes": 0}
    for host_temp_root in host_temp_roots:
        host_temp = host_storage.sweep_host_temp(
            host_temp_root,
            idle_seconds=settings["host_temp_idle_hours"] * 3600,
            references=references,
            protected=[
                _worker_worktree_base_root(config, worker_worktree_settings(config)),
                _worktree_archive_root(config),
                temp_root,
                config_path(config, "status_file").parents[0],
                *cli_roots,
            ],
            now=now,
            max_deletions=limit,
        )
    summary = {
        "at": utc_now(),
        "archives_removed": len(archives["removed"]),
        "archives_kept_bytes": archives["kept_bytes"],
        "worker_temp_removed": temp["removed"][:50],
        "antigravity_history_removed": antigravity["removed"],
        "host_temp_removed": len(host_temp["removed"]),
        "host_temp_removed_names": host_temp["removed"][:50],
        "host_temp_failed": host_temp["failed"][:20],
        "host_temp_linked_worktrees": host_temp["linked_worktrees"][:20],
        "freed_bytes": sum(
            part["freed_bytes"] for part in (archives, temp, antigravity, host_temp)
        ),
    }
    state.setdefault("worker_worktree_cleanup", {})["host_storage_sweep"] = summary
    if any(
        (summary["freed_bytes"], archives["removed"], temp["removed"], antigravity["removed"], host_temp["removed"])
    ):
        write_activity_log(
            config,
            {
                "type": "host_storage_swept",
                "message": (
                    f"Host storage caps freed {summary['freed_bytes'] / host_storage.GIB:.2f} GiB: "
                    f"{summary['archives_removed']} worktree archive(s), "
                    f"{len(temp['removed'])} idle worker temp entr(ies), "
                    f"{antigravity['removed']} Antigravity history entr(ies), "
                    f"{len(host_temp['removed'])} idle host temp entr(ies)."
                ),
                **summary,
            },
        )
    return summary


def refresh_host_storage(config: dict[str, Any], state: dict[str, Any]) -> bool:
    """Record whether free disk is below ``ready_dispatcher.min_host_disk_free_gb``.

    The dispatcher reads ``state["host_storage"]["low"]`` and starts no new
    worker while it is set; running workers continue and the cleanup sweeps
    keep running.  State changes only on a transition, which is also written
    to the activity log as the operator notice.
    """

    settings = host_storage.host_storage_settings(config)
    record = state.get("host_storage") if isinstance(state.get("host_storage"), dict) else {}
    was_low = bool(record.get("low"))
    min_free_gb = float(settings["min_free_gb"])
    if min_free_gb <= 0:
        if not was_low and record.get("min_free_gb") in (None, 0, 0.0):
            return False
        state["host_storage"] = {"low": False, "min_free_gb": 0.0, "changed_at": utc_now()}
        return True
    measured = host_storage.free_bytes(
        [
            _worker_worktree_base_root(config, worker_worktree_settings(config)),
            config_path(config, "status_file").parents[0],
            _worktree_archive_root(config),
            worker_temp_root(config),
        ]
    )
    if measured is None:
        return False
    free, path = measured
    low = host_storage.next_low_state(was_low=was_low, free=free, min_free_gb=min_free_gb)
    if record and low == was_low and record.get("min_free_gb") == min_free_gb:
        return False
    state["host_storage"] = {
        "low": low,
        "free_gb": round(free / host_storage.GIB, 1),
        "min_free_gb": min_free_gb,
        "path": path,
        "changed_at": utc_now(),
    }
    if low != was_low:
        write_activity_log(
            config,
            {
                "type": "host_storage_low" if low else "host_storage_recovered",
                "message": (
                    f"Host disk free {free / host_storage.GIB:.1f} GiB at {path} is below "
                    f"{min_free_gb:g} GiB: new worker dispatch is paused until space is freed."
                    if low
                    else f"Host disk free {free / host_storage.GIB:.1f} GiB at {path}: worker dispatch resumed."
                ),
                **state["host_storage"],
            },
        )
    return True


def prune_orphan_worktrees(
    config: dict[str, Any],
    state: dict[str, Any],
    *,
    sweep_worker_temp: bool = False,
    reclaim_codex_catalog: bool = False,
) -> bool:
    """Remove finished worker worktrees whose branches are merged.

    The host-PID worker temp sweep runs only when ``sweep_worker_temp`` is set,
    and bounded Codex remote plugin catalog reclamation runs only when
    ``reclaim_codex_catalog`` is set; only the host Supervisor maintenance call
    passes them. Inside an isolated PID namespace live runners are invisible,
    so any other caller must not sweep.
    """
    settings = worktree_cleanup_settings(config)
    interval = settings["orphan_prune_interval_seconds"]
    bucket = state.setdefault("worker_worktree_cleanup", {})
    if interval > 0:
        last_at = bucket.get("last_orphan_prune_at")
        last_dt = _parse_iso_utc(str(last_at or ""))
        now = datetime.now(timezone.utc)
        if last_dt is not None and (now - last_dt).total_seconds() < interval:
            return False
    bucket["last_orphan_prune_at"] = utc_now()
    if sweep_worker_temp:
        try:
            prune_orphan_worker_temp(worker_temp_root(config))
        except Exception:  # temp cleanup must never block worktree pruning
            pass
        try:
            sweep_host_storage(config, state)
        except Exception:  # storage caps must never block worktree pruning
            pass
    if reclaim_codex_catalog:
        try:
            reclaim_codex_worker_catalogs(
                config,
                state,
                include_unregistered=True,
            )
        except Exception:  # catalog cleanup must never block worktree pruning
            pass
    return _cleanup_registered_worker_worktrees(
        config,
        state,
        source="worker_worktree_cleanup",
        require_merged=True,
        include_unregistered=True,
    )


def _currentbase_lease_refusal(
    lease: Any, *, repo_root: Path, worktree_path: Path, task_id: str, owner: str,
    task_generation: int, repository_id: str, branches: set[str],
) -> str | None:
    """Why this lease does not attribute the checkout to this idle recovery.

    Every layer's explicit owner, task, repository, branch and path must agree.
    """
    if lease is None or not isinstance(lease, Mapping):
        return "lease_required"
    layers = _checked_record_layers(lease)
    if layers is None:
        return "lease_mismatch"
    ids, malformed = _extract_layer_task_ids(*layers)
    if malformed or lease.get("task_id") != task_id or ids != {task_id}:
        return "lease_mismatch"
    if not (lease.get("owner") or lease.get("agent")):
        return "lease_mismatch"
    generation = lease.get("task_generation")
    if generation is None or str(generation) != str(task_generation):
        return "lease_mismatch"
    for layer in layers:
        embedded = _layer(layer.get("task"))
        for value, expected in (
            (layer.get("owner"), {owner}), (layer.get("agent"), {owner}),
            (layer.get("last_target_agent"), {owner}), (layer.get("target_agent"), {owner}),
            (layer.get("logical_agent_id"), {owner}), (embedded.get("owner"), {owner}),
            (layer.get("repository_id"), {repository_id}),
            (layer.get("workspace_repository_id"), {repository_id}),
            (layer.get("branch"), branches), (layer.get("workspace_branch"), branches),
        ):
            if value not in (None, "") and (not isinstance(value, str) or value not in expected):
                return "lease_mismatch"
        for value in (layer.get("task_generation"), embedded.get("generation")):
            if value not in (None, "") and str(value) != str(task_generation):
                return "lease_mismatch"
        for value, expected_path in (
            (layer.get("path"), worktree_path), (layer.get("workspace_path"), worktree_path),
            (layer.get("source_root"), repo_root), (layer.get("workspace_source_root"), repo_root),
        ):
            if value in (None, ""):
                continue
            if not isinstance(value, str) or Path(value).resolve() != Path(expected_path).resolve():
                return "lease_mismatch"
    if _lease_is_occupied(lease):
        return "lease_occupied"
    return None


def recover_currentbase_worktree(
    repo_root: Path, worktree_path: Path, *, task_id: str, base_sha: str, declared_paths: list[str], source_branch: str, target_branch: str | None = None, owner: str, task_generation: int, lease: Mapping[str, Any] | None = None, repository_id: str = "pantheon", publish_provenance: Callable[[dict[str, Any]], bool] | None = None, existing_provenance: Mapping[str, Any] | None = None) -> tuple[bool, str, dict[str, Any] | None]:
    if not task_id or not owner or task_generation <= 0: return False, "invalid_task_metadata", None
    if not declared_paths or Path(worktree_path).resolve() == Path(repo_root).resolve() or source_branch in ("dev", "master"): return False, ("empty_declared_scope" if not declared_paths else "physical_shared_root_cannot_recover"), None
    task_branch = f"task/{task_id}"

    def lease_refusal(*branches: str) -> str | None:
        return _currentbase_lease_refusal(
            lease, repo_root=repo_root, worktree_path=worktree_path, task_id=task_id,
            owner=owner, task_generation=task_generation, repository_id=repository_id,
            branches=set(branches),
        )

    # A retry may find the lease already moved to the recovered branch.
    if refusal := lease_refusal(source_branch, target_branch or f"{source_branch}-v2"): return False, refusal, None

    def unregistered() -> str | None:
        # Matching lease strings do not make a clone this repository's worktree.
        try:
            validate_worker_workspace_binding(
                Path(repo_root).resolve(), Path(worktree_path).resolve(),
            )
        except (OSError, RuntimeError):
            return "workspace_binding_rejected"
        return None

    if refusal := unregistered(): return False, refusal, None
    res_base, _ = _git_resolve_commit(repo_root, base_sha); source_head, _ = _git_resolve_commit(repo_root, source_branch if source_branch.startswith("refs/") else f"refs/heads/{source_branch}")
    if not res_base or not source_head: return False, "base_or_source_unresolved", None
    if not task_branch_matches(source_branch, task_branch): return False, "source_branch_mismatch", None
    auth_base = next((c for ref in ("refs/remotes/origin/dev", "refs/heads/dev") if (c := _git_resolve_commit(repo_root, ref)[0])), None)
    if not auth_base or res_base != auth_base or (lease.get("base_ref") and (len(str(lease["base_ref"])) in (40, 64) or next((c for ref in (f"refs/remotes/{lease['base_ref']}" if not str(lease['base_ref']).startswith("refs/") else str(lease['base_ref']), f"refs/heads/{lease['base_ref']}" if not str(lease['base_ref']).startswith("refs/") else str(lease['base_ref'])) if (c := _git_resolve_commit(repo_root, ref)[0])), None) != auth_base)): return False, "stale_base", None
    if not task_branch_matches(target_branch := (target_branch or f"{source_branch}-v2"), source_branch): return False, "invalid_target_branch", None
    mb = subprocess.run(["git", "-C", str(repo_root), "merge-base", source_head, res_base], capture_output=True, text=True).stdout.strip(); diff_p = subprocess.run(["git", "-C", str(repo_root), "diff", "--binary", mb or source_head, source_head, "--", *declared_paths], capture_output=True)
    if diff_p.returncode != 0: return False, "diff_generation_failed", None
    patch_sha = hashlib.sha256(diff_p.stdout).hexdigest(); b_ref = f"refs/pantheon/recovery/{_task_id_slug(task_id)}/{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}-{time.time_ns()}"; curr = subprocess.run(["git", "-C", str(worktree_path), "symbolic-ref", "--quiet", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    prov = {"task_id": task_id, "repository_id": repository_id, "owner": owner, "task_generation": task_generation, "source_branch": source_branch, "source_head": source_head, "base_sha": res_base, "target_branch": target_branch, "worktree_path": str(worktree_path), "declared_paths": list(declared_paths), "patch_sha256": patch_sha, "preserved_source_ref": b_ref, "recovered_at": utc_now()}
    if _git_ref_exists(repo_root, f"refs/heads/{target_branch}"):
        h = subprocess.run(["git", "-C", str(worktree_path), "rev-parse", "--verify", "HEAD^{commit}"], capture_output=True, text=True).stdout.strip()
        if curr != target_branch or not h or subprocess.run(["git", "-C", str(worktree_path), "merge-base", "--is-ancestor", res_base, h], capture_output=True).returncode != 0: return False, "target_branch_already_exists", None
        cur_d = subprocess.run(["git", "-C", str(worktree_path), "diff", "--cached", "--binary", "--", *declared_paths], capture_output=True)
        if not cur_d.stdout: cur_d = subprocess.run(["git", "-C", str(repo_root), "diff", "--binary", res_base, h, "--", *declared_paths], capture_output=True)
        if hashlib.sha256(cur_d.stdout).hexdigest() != patch_sha: return False, "target_branch_patch_mismatch", None
        if not isinstance(existing_provenance, Mapping) or any(existing_provenance.get(k) != prov.get(k) for k in ("task_id", "repository_id", "owner", "task_generation", "source_branch", "source_head", "base_sha", "target_branch", "patch_sha256", "worktree_path", "declared_paths")): return False, "recovery_provenance_mismatch", None
        # Only the restored patch may be pending: staged, in scope, nobody writing.
        try:
            _check_checkout_clean_state(worktree_path, include_leases=True)
            staged_names = ("diff", "--cached", "--name-only", "-z")
            if (
                any(entry["status"][1] != " " for entry in _git_porcelain_z_entries(worktree_path))
                or _index_git(worktree_path, *staged_names)
                != _index_git(worktree_path, *staged_names, "--", *declared_paths)
            ):
                return False, "worktree_dirty_cannot_recover", None
        except (OSError, RuntimeError) as exc:
            return False, str(exc), None
        # Keep the original provenance: this retry preserved nothing new.
        preserved_ref = str(existing_provenance.get("preserved_source_ref") or "")
        if (
            not preserved_ref.startswith(f"refs/pantheon/recovery/{_task_id_slug(task_id)}/")
            or _git_resolve_commit(repo_root, preserved_ref)[0] != source_head
        ):
            return False, "recovery_provenance_mismatch", None
        prov.update(preserved_source_ref=preserved_ref, recovered_at=existing_provenance.get("recovered_at"))
        return True, "already_recovered", prov
    if curr != source_branch: return False, "source_branch_mismatch", None
    if not callable(publish_provenance): return False, "publication_callback_required", None
    if refusal := lease_refusal(source_branch): return False, refusal, None

    def check_quiet_visible_clean() -> str | None:
        status_proc = subprocess.run(
            ["git", "-C", str(worktree_path), "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"],
            capture_output=True, text=True,
        )
        if status_proc.returncode != 0:
            return "status_probe_failed"
        if status_proc.stdout.strip():
            return "worktree_dirty_cannot_recover"
        try:
            _check_checkout_clean_state(worktree_path, include_leases=True)
        except (OSError, RuntimeError) as exc:
            return str(exc)
        return None

    if pre_err := check_quiet_visible_clean():
        return False, pre_err, None
    with tempfile.TemporaryDirectory(prefix="pantheon-recovery-index-") as index_dir:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(index_dir) / "index"))
        if subprocess.run(["git", "-C", str(repo_root), "read-tree", res_base], env=env, capture_output=True).returncode != 0: return False, "read_tree_failed", None
        if diff_p.stdout and subprocess.run(["git", "-C", str(repo_root), "apply", "--check", "--cached", "-"], env=env, input=diff_p.stdout, capture_output=True).returncode != 0: return False, "patch_conflict", None
    if not publish_provenance(prov): return False, "provenance_publication_failed", None
    if refusal := unregistered(): return False, refusal, None
    if next((c for ref in ("refs/remotes/origin/dev", "refs/heads/dev") if (c := _git_resolve_commit(repo_root, ref)[0])), None) != res_base: return False, "stale_base", None
    if refusal := lease_refusal(source_branch): return False, refusal, None
    if subprocess.run(["git", "-C", str(worktree_path), "symbolic-ref", "--quiet", "--short", "HEAD"], capture_output=True, text=True).stdout.strip() != source_branch: return False, "source_branch_mismatch", None
    if _git_ref_exists(repo_root, f"refs/heads/{target_branch}"): return False, "target_branch_already_exists", None
    if (_git_resolve_commit(repo_root, source_branch if source_branch.startswith("refs/") else f"refs/heads/{source_branch}")[0] != source_head or subprocess.run(["git", "-C", str(worktree_path), "rev-parse", "--verify", "HEAD^{commit}"], capture_output=True, text=True).stdout.strip() != source_head): return False, "stale_source", None
    if post_err := check_quiet_visible_clean():
        return False, post_err, None
    if subprocess.run(["git", "-C", str(repo_root), "update-ref", b_ref, source_head, ""], capture_output=True).returncode != 0: return False, "source_backup_failed", None
    if subprocess.run(["git", "-C", str(worktree_path), "checkout", "--no-overwrite-ignore", "-b", target_branch, res_base], capture_output=True).returncode != 0: return False, "checkout_target_branch_failed", None
    if diff_p.stdout and subprocess.run(["git", "-C", str(worktree_path), "apply", "--index", "-"], input=diff_p.stdout, capture_output=True).returncode != 0: return False, "patch_apply_failed", None
    return True, "currentbase_recovered", prov

recover_worker_currentbase_delivery = recover_currentbase_worktree
