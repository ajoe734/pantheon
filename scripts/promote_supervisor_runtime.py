#!/usr/bin/env python3
"""Replace the supervisor with one exact authoritative-V2 runtime.

An ordinary promotion replaces executable code and config while keeping the
same durable storage paths. Failed launch restores the qualified incumbent.
Moving storage is a separate, explicitly selected --migrate-storage operation.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

GIT_SCRIPTS_DIR = Path(__file__).resolve().parent / "git"
if str(GIT_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(GIT_SCRIPTS_DIR))

ORCHESTRATOR_DIR = Path(__file__).resolve().parents[1] / ".orchestrator"
if str(ORCHESTRATOR_DIR) not in sys.path:
    sys.path.insert(0, str(ORCHESTRATOR_DIR))

import auto_integrator  # noqa: E402  (shared stable integration lock)
import auto_integrator_install  # noqa: E402
import runtime_state  # noqa: E402  (canonical runtime-admission lock)
import supervisor  # noqa: E402  (existing reserved-phase recovery authority)

from provision_live_supervisor_config import (
    build_live_config,
    ensure_approval_queue_marker,
    first_symlink_component,
    load_json_object,
    parse_repository_integration_roots,
    parse_repository_source_roots,
    validate_python_dependencies,
    validated_immutable_command_root,
    validated_root,
    write_json_atomic,
)


# The deployment layout is host-owned, not repository-owned. The default keeps
# the established operator path working untouched; PANTHEON_DEPLOY_ROOT lets a
# rebuilt or additional host own the same shape under its own home, so the
# control plane is not tied to one machine's directory tree.
DEFAULT_DEPLOY_ROOT = Path.home() / "pantheon-ci-deploy"
DEPLOY_ROOT = Path(
    os.environ.get("PANTHEON_DEPLOY_ROOT") or DEFAULT_DEPLOY_ROOT
).expanduser()
LIVE_SUPERVISOR_CONFIG_PATH = DEPLOY_ROOT / "runtime" / "live-supervisor-mainroot-config.json"
COMMAND_RUNTIME_PARENT = DEPLOY_ROOT / "command-runtimes"
TASK_STATE_MODE = "authoritative"
# A first cycle may run four serial provider probes (up to 120 seconds each)
# before publishing fresh canonical projection health. This is independent of
# the much shorter deadline for stopping one exact process generation.
DEFAULT_HEALTH_TIMEOUT_SECONDS = 600.0
DEFAULT_VERIFIED_DRAIN_CLEANUP_TIMEOUT_SECONDS = 120.0
VERIFIED_DRAIN_CLEANUP_POLL_INTERVAL_SECONDS = 0.25
_REVOCATION_MARKER_KEYS = (
    "dispatch_binding_revoked",
    "dispatch_binding_revocation",
    "revocation_reason",
    "dispatch_binding_revocation_reason",
    "revocation_exception_type",
)
_NON_DRAIN_TERMINAL_STATUSES = frozenset(
    {"admission_wait", "starting", "running", "completed", "failed"}
)
SUPERVISOR_PUBLIC_AUTHORITY_ENV_NAMES = (
    "BRIDGE_SIGNING_PUBLIC_KEYS_JSON",
)
SUPERVISOR_FORBIDDEN_AUTHORITY_ENV_NAMES = (
    "BRIDGE_SIGNING_PRIVATE_KEY",
    "BRIDGE_SIGNING_KEY",
    "BRIDGE_SIGNING_KEY_ID",
)


class StorageMigrationError(RuntimeError, OSError):
    """Raised when storage path migration or rollback encounters an error."""

    def __init__(
        self,
        message: str,
        *,
        forward_error: Exception | None = None,
        migration_record: dict[str, Any] | None = None,
        rollback_errors: list[str] | None = None,
        restoration_verified: bool = False,
        lock_fd: int | None = None,
    ) -> None:
        super().__init__(message)
        self.forward_error = forward_error
        self.migration_record = migration_record
        self.rollback_errors = rollback_errors or []
        self.restoration_verified = restoration_verified
        self.lock_fd = lock_fd


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _path(value: str | Path) -> Path:
    return Path(value).expanduser().absolute()


def _load_json(path: Path, *, label: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular non-symlink file: {path}")
    return load_json_object(path)


def _public_authority_environment(path: Path) -> dict[str, str]:
    """Read the fixed public verifier file without evaluating shell content."""

    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError(f"supervisor verifier env must be an absolute regular file: {path}")
    if stat.S_IMODE(path.stat(follow_symlinks=False).st_mode) != 0o600:
        raise ValueError("supervisor verifier env must have mode 600")
    parsed: dict[str, str] = {}
    for number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, raw_value = line.partition("=")
        if not separator or name not in SUPERVISOR_PUBLIC_AUTHORITY_ENV_NAMES:
            raise ValueError(f"invalid public supervisor authority entry at line {number}")
        try:
            values = shlex.split(raw_value, posix=True)
        except ValueError as exc:
            raise ValueError(f"invalid public supervisor authority entry at line {number}") from exc
        if len(values) != 1 or not values[0].strip() or name in parsed:
            raise ValueError(f"invalid public supervisor authority entry at line {number}")
        parsed[name] = values[0]
    if set(parsed) != set(SUPERVISOR_PUBLIC_AUTHORITY_ENV_NAMES):
        raise ValueError("supervisor verifier env must define every public verifier map")
    return parsed


def supervisor_launch_environment(
    source: Mapping[str, str], *, authority_env_file: Path | None = None
) -> dict[str, str]:
    """Return the verifier-only environment for a directly promoted supervisor."""

    environment = dict(source)
    for name in SUPERVISOR_FORBIDDEN_AUTHORITY_ENV_NAMES:
        environment.pop(name, None)
    if authority_env_file is not None:
        environment.update(_public_authority_environment(authority_env_file))
    for name in SUPERVISOR_PUBLIC_AUTHORITY_ENV_NAMES:
        raw = str(environment.get(name) or "").strip()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} must be valid JSON") from exc
        if not isinstance(payload, dict) or not payload or any(
            not isinstance(key, str)
            or not key.strip()
            or not isinstance(value, str)
            or not value.strip()
            for key, value in payload.items()
        ):
            raise ValueError(f"{name} must be a non-empty public-key map")
        environment[name] = raw
    return environment


def _git_output(root: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise ValueError("candidate V2 source Git identity is unavailable") from exc


def candidate_runtime_identity(repo_root: Path) -> dict[str, str]:
    """Return the only source identity allowed to be launched."""

    identity = validated_immutable_command_root(repo_root)
    root = Path(identity["root"])
    runtime_parent = COMMAND_RUNTIME_PARENT.expanduser().absolute().resolve()
    if root.parent != runtime_parent or root.name != identity["head"]:
        raise ValueError(
            "candidate V2 command source must be the exact "
            f"command-runtimes/<HEAD> checkout under {runtime_parent}"
        )
    if _git_output(root, "status", "--porcelain"):
        raise ValueError("candidate V2 source tree must be clean")
    return identity


def _validate_authoritative_store(config: Mapping[str, Any]) -> None:
    store = config.get("task_state_store")
    if not isinstance(store, Mapping):
        raise ValueError("V2 config must define task_state_store")
    if str(store.get("mode") or "").strip().lower() != TASK_STATE_MODE:
        raise ValueError("V2 config requires task_state_store.mode=authoritative")
    event_log = Path(str(store.get("event_log") or "")).expanduser()
    if not event_log.is_absolute() or event_log.name in {"", ".", ".."}:
        raise ValueError("V2 config requires an absolute task-state event log")


def render_v2_config(
    repo_root: Path,
    *,
    status_root: Path,
    live_config_path: Path,
    python_executable: Path,
    repository_source_roots: Mapping[str, Path | str] | None = None,
    repository_integration_roots: Mapping[str, Path | str] | None = None,
    requirements_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Render a new V2 runtime config without using an incumbent overlay."""

    identity = candidate_runtime_identity(repo_root)
    # Validate before touching any state so a candidate interpreter that is
    # missing a required dependency (or was silently de-virtualized back to
    # the base interpreter) fails here, leaving the incumbent supervisor,
    # live config, leases, and cron/watchdog binding untouched.
    if requirements_path is not None:
        validate_python_dependencies(python_executable, requirements_path)
    repo_config = _load_json(repo_root / ".orchestrator" / "config.json", label="candidate config")
    rendered = build_live_config(
        repo_config,
        existing_live_config=None,
        command_root=repo_root,
        status_root=status_root,
        live_config_path=live_config_path,
        python_executable=python_executable,
        repository_source_roots=repository_source_roots,
        repository_integration_roots=repository_integration_roots,
    )
    _validate_authoritative_store(rendered)
    return rendered, identity


def _pid_path(rendered: Mapping[str, Any]) -> Path:
    paths = rendered.get("paths")
    if not isinstance(paths, Mapping):
        raise ValueError("V2 config must define paths")
    status_file = str(paths.get("status_file") or "").strip()
    if status_file:
        status_root = Path(status_file).expanduser().resolve().parent
        return status_root / ".orchestrator" / "supervisor.pid"
    state_file = Path(str(paths.get("state_file") or "")).expanduser()
    if not state_file.is_absolute():
        raise ValueError("rendered V2 state_file must be absolute")
    if state_file.parent.name == "worker-runtime" and state_file.parent.parent.name == ".orchestrator":
        return state_file.parent.parent / "supervisor.pid"
    return state_file.parent / "supervisor.pid"


def _incumbent_pid_path(live_config_path: Path, rendered: Mapping[str, Any]) -> Path:
    """Read the incumbent PID location only from its installed config.

    Status-root replacement is an ordinary V2 operation: command source and
    coordination state may both change together.  The prior config is the
    only durable identity for the process to stop; process cwd and a global
    product-root PID file are not authority.
    """

    if not live_config_path.exists():
        return _pid_path(rendered)
    incumbent = _load_json(live_config_path, label="installed live config")
    candidate = _pid_path(incumbent)
    if not candidate.exists():
        paths = incumbent.get("paths") if isinstance(incumbent.get("paths"), Mapping) else {}
        state_file = str(paths.get("state_file") or "").strip()
        if state_file:
            legacy_pid = Path(state_file).expanduser().parent / "supervisor.pid"
            if legacy_pid.exists():
                return legacy_pid
    return candidate


def _read_pid(path: Path) -> int | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
        pid = int(value)
    except (OSError, ValueError):
        return None
    return pid if pid > 0 and value == str(pid) else None


def _process_is_supervisor(pid: int) -> bool:
    try:
        raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
    except OSError:
        return False
    argv = [item for item in raw.decode("utf-8", errors="ignore").split("\0") if item]
    return any(Path(item).name == "supervisor.py" for item in argv)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        # A launched candidate is our direct child. kill(pid, 0) alone counts
        # its unreaped zombie as alive forever while this promoter is running.
        exited_pid, _status = os.waitpid(pid, os.WNOHANG)
        if exited_pid == pid:
            return False
    except ChildProcessError:
        pass  # Incumbents and workers may belong to another parent.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        raw_stat = (Path("/proc") / str(pid) / "stat").read_text()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    fields = raw_stat[raw_stat.rfind(")") + 2 :].split()
    if fields and fields[0] in {"Z", "X"}:
        return False
    return True


def _worker_pid_start_ticks(pid: int | None, proc_root: Path | None = None) -> int | None:
    """Return Linux's immutable process start-time token for PID reuse checks."""
    if not pid or pid <= 0:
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


def _worker_process_identity(
    worker: Mapping[str, Any],
    *,
    run_id: str = "",
) -> dict[str, Any] | None:
    """Return a validated immutable worker/process generation binding."""
    try:
        import common
    except ImportError:
        return None

    task_id = str(worker.get("task_id") or "").strip()
    worker_run_id = str(worker.get("run_id") or run_id).strip()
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
    try:
        expected_generation = common.worker_process_generation_id(
            task_id=task_id,
            worker_run_id=worker_run_id,
            queue_event_id=queue_event_id,
            pid=pid,
            pid_start_ticks=pid_start_ticks,
        )
    except Exception:
        return None
    if process_generation != expected_generation:
        return None
    return {
        "schema_version": getattr(common, "WORKER_PROCESS_GENERATION_SCHEMA_VERSION", 1),
        "task_id": task_id,
        "worker_run_id": worker_run_id,
        "queue_event_id": queue_event_id,
        "pid": pid,
        "pid_start_ticks": pid_start_ticks,
        "process_generation": process_generation,
    }


def stop_existing_supervisor(pid_path: Path, *, timeout_seconds: float) -> int | None:
    """Stop the recorded supervisor.  No replacement is attempted on failure."""

    pid = _read_pid(pid_path)
    if pid is None or not _pid_alive(pid):
        return None
    if not _process_is_supervisor(pid):
        raise ValueError(f"pid file does not identify a supervisor process: {pid}")
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout_seconds
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if _pid_alive(pid):
        raise RuntimeError(f"existing supervisor did not stop within {timeout_seconds:g}s")
    return pid


def launch_v2_supervisor(
    rendered: Mapping[str, Any],
    *,
    identity: Mapping[str, str],
    status_root: Path,
    authority_env_file: Path | None = None,
) -> int:
    watchdog = rendered.get("watchdog")
    if not isinstance(watchdog, Mapping):
        raise ValueError("V2 config must define watchdog")
    argv = watchdog.get("supervisor_command")
    if not isinstance(argv, list) or not argv or any(not isinstance(item, str) for item in argv):
        raise ValueError("V2 supervisor command is invalid")
    root = Path(identity["root"])
    environment = supervisor_launch_environment(
        os.environ, authority_env_file=authority_env_file
    )
    environment.update(
        {
            "PANTHEON_COMMAND_ROOT": str(root),
            "PANTHEON_COMMAND_RUNTIME_SHA": identity["head"],
            "PANTHEON_COMMAND_REMOTE": identity["repository"],
            "PANTHEON_COMMAND_BASE_REF": "origin/dev",
            "PANTHEON_STATUS_ROOT": str(status_root),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    log_path = status_root / ".orchestrator" / "logs" / "supervisor.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fd = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC,
        0o600,
    )
    os.chmod(log_path, 0o600)
    with os.fdopen(log_fd, "ab") as log_output:
        process = subprocess.Popen(
            argv,
            cwd=root,
            env=environment,
            stdout=log_output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return int(process.pid)


def _write_evidence(path: Path | None, result: Mapping[str, Any]) -> None:
    if path is None:
        return
    if not path.is_absolute():
        raise ValueError("evidence path must be absolute")
    write_json_atomic(path, dict(result))


def seal_command_runtime(root: Path) -> dict[str, Any]:
    """Remove write bits from one validated immutable command runtime.

    Auto workers execute status commands from this tree but never need to
    mutate it.  Sealing every non-symlink entry turns an accidental edit into
    an immediate permission error instead of poisoning every later worker's
    command-runtime integrity check.  Execute bits and all read bits are
    preserved.
    """

    root = root.expanduser().absolute()
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"command runtime seal target must be a direct directory: {root}")
    root = root.resolve()
    changed_paths = 0
    sealed_paths = 0
    for current_root, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        current = Path(current_root)
        for name in (*filenames, *dirnames):
            path = current / name
            if path.is_symlink():
                continue
            mode = stat.S_IMODE(path.stat(follow_symlinks=False).st_mode)
            sealed_mode = mode & ~0o222
            if mode != sealed_mode:
                os.chmod(path, sealed_mode, follow_symlinks=False)
                changed_paths += 1
            sealed_paths += 1
    root_mode = stat.S_IMODE(root.stat(follow_symlinks=False).st_mode)
    sealed_root_mode = root_mode & ~0o222
    if root_mode != sealed_root_mode:
        os.chmod(root, sealed_root_mode, follow_symlinks=False)
        changed_paths += 1
    sealed_paths += 1
    return {
        "outcome": "sealed",
        "root": str(root),
        "sealed_paths": sealed_paths,
        "changed_paths": changed_paths,
    }


def verify_worker_sandbox(root: Path) -> dict[str, Any]:
    """Prove bubblewrap can enforce the provider's read-only runtime mount."""

    binary = shutil.which("bwrap")
    if not binary:
        raise ValueError(
            "bubblewrap (bwrap) is required before promoting a worker command runtime"
        )
    runtime_root = root.expanduser().resolve()
    probe = subprocess.run(
        [
            binary,
            "--die-with-parent",
            "--unshare-pid",
            "--bind",
            "/",
            "/",
            "--dev-bind",
            "/dev",
            "/dev",
            "--ro-bind",
            str(runtime_root),
            str(runtime_root),
            "--proc",
            "/proc",
            "--",
            "/bin/true",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "bubblewrap probe failed").strip()
        raise ValueError(f"worker command-runtime sandbox is unavailable: {detail}")
    return {
        "outcome": "available",
        "binary": str(Path(binary).resolve()),
        "command_root": str(runtime_root),
    }


def sync_coordination_root_code(candidate_root: Path, status_root: Path) -> dict[str, Any]:
    """Preserve the coordination checkout; executable code is immutable.

    The status root is shared mutable state and may contain worker-owned or
    operator-owned changes. Promotion must therefore never mirror, remove, or
    chmod repository files there. Supervisor and governed command execution
    are pinned to candidate_root, the validated command-runtimes/<SHA> tree.
    """

    return {
        "outcome": "preserved",
        "reason": "coordination_root_is_state_only",
        "candidate_root": str(candidate_root.resolve()),
        "status_root": str(status_root.resolve()),
        "paths": [],
    }


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def require_unchanged_storage(
    incumbent: Mapping[str, Any] | None, rendered: Mapping[str, Any],
) -> None:
    """Keep a code update from implicitly becoming a data migration."""
    if not incumbent:
        return
    for section, key in (
        ("task_state_store", "event_log"),
        ("paths", "state_file"),
        ("paths", "approval_queue"),
    ):
        old_path = (incumbent.get(section) or {}).get(key)
        new_path = (rendered.get(section) or {}).get(key)
        if old_path != new_path:
            raise ValueError(
                f"ordinary promotion cannot change {section}.{key}; "
                "keep the installed data path or explicitly select --migrate-storage"
            )


def _preflight_storage_migration(
    incumbent: Mapping[str, Any] | None,
    rendered: Mapping[str, Any],
) -> None:
    """Preflight storage paths for symlinks, collisions, and filesystem constraints."""
    if not incumbent:
        return

    old_store = incumbent.get("task_state_store") if isinstance(incumbent.get("task_state_store"), Mapping) else {}
    new_store = rendered.get("task_state_store") if isinstance(rendered.get("task_state_store"), Mapping) else {}
    old_log_raw = str(old_store.get("event_log") or "").strip()
    new_log_raw = str(new_store.get("event_log") or "").strip()
    if old_log_raw and new_log_raw and old_log_raw != new_log_raw:
        old_event_log = Path(old_log_raw).expanduser()
        new_event_log = Path(new_log_raw).expanduser()
        if not old_event_log.is_absolute():
            raise ValueError(f"incumbent task-state event_log must be absolute: {old_event_log}")
        if not new_event_log.is_absolute():
            raise ValueError(f"rendered task-state event_log must be absolute: {new_event_log}")

        old_sym = first_symlink_component(old_event_log)
        if old_sym is not None or old_event_log.is_symlink():
            raise ValueError(f"incumbent task-state event log contains symlink: {old_sym or old_event_log}")
        new_sym = first_symlink_component(new_event_log)
        if new_sym is not None or new_event_log.is_symlink():
            raise ValueError(f"rendered task-state event log contains symlink: {new_sym or new_event_log}")

        if old_event_log.exists():
            if not old_event_log.is_file():
                raise ValueError(f"incumbent task-state event log must be a regular file: {old_event_log}")
            # Destination collision and symlink preflight for all sidecars
            for suffix, label in (
                ("", "journal"),
                (".head.json", "head"),
                (".lock", "lock"),
                (".legacy-anchor.json", "legacy anchor"),
            ):
                old_candidate = old_event_log.with_name(f"{old_event_log.name}{suffix}") if suffix else old_event_log
                new_candidate = new_event_log.with_name(f"{new_event_log.name}{suffix}") if suffix else new_event_log
                if old_candidate.is_symlink():
                    raise ValueError(f"incumbent task-state {label} contains symlink: {old_candidate}")
                if new_candidate.exists() or new_candidate.is_symlink():
                    raise RuntimeError(f"target task-state {label} collision: {new_candidate} already exists")

            # Filesystem constraints: verify same filesystem
            target_ancestor = new_event_log.parent
            while not target_ancestor.exists() and target_ancestor != target_ancestor.parent:
                target_ancestor = target_ancestor.parent
            anc_sym = first_symlink_component(target_ancestor)
            if anc_sym is not None or target_ancestor.is_symlink():
                raise ValueError(f"target task-state parent contains symlink: {anc_sym or target_ancestor}")
            if old_event_log.stat().st_dev != target_ancestor.stat().st_dev:
                raise RuntimeError(
                    f"cannot migrate task-state across filesystem boundary: {old_event_log} to {new_event_log}"
                )

    old_paths = incumbent.get("paths") if isinstance(incumbent.get("paths"), Mapping) else {}
    new_paths = rendered.get("paths") if isinstance(rendered.get("paths"), Mapping) else {}
    for key in ("state_file", "approval_queue"):
        old_val = str(old_paths.get(key) or "").strip()
        new_val = str(new_paths.get(key) or "").strip()
        if old_val and new_val and old_val != new_val:
            old_p = Path(old_val).expanduser()
            new_p = Path(new_val).expanduser()
            if not old_p.is_absolute() or not new_p.is_absolute():
                raise ValueError(f"storage {key} paths must be absolute: {old_p}, {new_p}")
            old_sym = first_symlink_component(old_p)
            if old_sym is not None or old_p.is_symlink():
                raise ValueError(f"incumbent {key} contains symlink: {old_sym or old_p}")
            new_sym = first_symlink_component(new_p)
            if new_sym is not None or new_p.is_symlink():
                raise ValueError(f"rendered {key} contains symlink: {new_sym or new_p}")
            if old_p.exists() and not _is_retired_path_fence(old_p) and (new_p.exists() or new_p.is_symlink()):
                raise RuntimeError(f"target {key} collision: {new_p} already exists")


def qualify_incumbent_identity(
    incumbent: Mapping[str, Any] | None,
    *,
    candidate_identity: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    if not incumbent:
        return None

    candidate_root: Path | None = None
    watchdog = incumbent.get("watchdog")
    if isinstance(watchdog, Mapping):
        cmd = watchdog.get("supervisor_command")
        if isinstance(cmd, list):
            for item in cmd:
                if isinstance(item, str) and item.endswith(".orchestrator/supervisor.py"):
                    candidate_root = Path(item).expanduser().resolve().parent.parent
                    break

    if candidate_root is None and "command_root" in incumbent and isinstance(incumbent["command_root"], str):
        candidate_root = Path(incumbent["command_root"]).expanduser().resolve()

    if candidate_root is None and "identity" in incumbent and isinstance(incumbent["identity"], Mapping):
        ident_root = incumbent["identity"].get("root")
        if isinstance(ident_root, str) and ident_root.strip():
            candidate_root = Path(ident_root).expanduser().resolve()

    if candidate_root is None:
        return None

    ident = validated_immutable_command_root(candidate_root)
    if "identity" in incumbent and isinstance(incumbent["identity"], Mapping):
        expected_head = incumbent["identity"].get("head")
        if expected_head and ident["head"] != expected_head:
            raise ValueError(
                f"incumbent identity head mismatch: expected {expected_head}, found {ident['head']}"
            )
    return ident


def _is_retired_path_fence(path: Path) -> bool:
    try:
        st = os.lstat(str(path))
    except OSError:
        return False
    mode = st.st_mode
    if stat.S_ISFIFO(mode):
        return True
    if stat.S_ISDIR(mode):
        return True
    return False


def _create_retired_path_fence(path: Path) -> None:
    """Create a restrictive directory fence; any other existing entry (incl. a FIFO) fails closed."""
    p = Path(path)
    if first_symlink_component(p) is not None:
        raise RuntimeError(f"cannot establish retired-path fence through symlink: {p}")
    if p.is_dir() and not any(p.iterdir()):
        os.chmod(p, 0o700)
    else:
        try:
            p.mkdir(mode=0o700, exist_ok=False)
        except OSError as exc:
            raise RuntimeError(f"cannot establish retired-path fence at {p}: {exc}") from exc
    _fsync_dir(p.parent)


def _remove_retired_path_fence(path: Path) -> None:
    p = Path(path)
    try:
        st = os.lstat(str(p))
    except OSError:
        return
    mode = st.st_mode
    if stat.S_ISFIFO(mode):
        try:
            os.unlink(str(p))
        except OSError:
            pass
    elif stat.S_ISDIR(mode):
        try:
            os.rmdir(str(p))
        except OSError:
            pass


def _rollback_storage_files(
    files: list[tuple[str, str]],
) -> tuple[bool, list[str], list[tuple[str, str]], list[str]]:
    """Idempotently roll back moved storage files in reverse order, preserving restored originals.

    Returns (restoration_verified, rollback_errors, unrestored_files, fsynced_directories).
    """
    rollback_errors: list[str] = []
    unrestored_files: list[tuple[str, str]] = []
    rollback_dirs: set[Path] = set()

    for old_file, new_file in reversed(files):
        old_p = Path(old_file)
        new_p = Path(new_file)

        # 1. If already restored (old file exists as non-fence, and new file is absent):
        if old_p.exists() and not _is_retired_path_fence(old_p) and not new_p.exists():
            rollback_dirs.add(old_p.parent)
            continue

        # 2. If retired path fence exists at old path, remove it before replacing
        if _is_retired_path_fence(old_p):
            _remove_retired_path_fence(old_p)
            if _is_retired_path_fence(old_p):
                rollback_errors.append(f"failed to remove retired-path fence before rollback: {old_file}")
                unrestored_files.append((old_file, new_file))
                continue

        # 3. If new file exists, roll back new -> old
        if new_p.exists():
            try:
                os.replace(str(new_p), str(old_p))
                rollback_dirs.add(old_p.parent)
                rollback_dirs.add(new_p.parent)
            except Exception as r_exc:
                rollback_errors.append(f"file rollback failed ({new_file} -> {old_file}): {r_exc}")
                unrestored_files.append((old_file, new_file))
        else:
            # Neither new_p exists nor valid old_p exists
            if not (old_p.exists() and not _is_retired_path_fence(old_p)):
                rollback_errors.append(f"neither old nor new path exists for rollback ({old_file}, {new_file})")
                unrestored_files.append((old_file, new_file))

    for d in rollback_dirs:
        try:
            _fsync_dir(d)
        except Exception as r_exc:
            rollback_errors.append(f"fsync rollback dir failed ({d}): {r_exc}")

    storage_verified = (len(unrestored_files) == 0) and all(
        Path(old_file).exists()
        and not _is_retired_path_fence(Path(old_file))
        and not Path(new_file).exists()
        for old_file, new_file in files
    )
    restoration_verified = (len(rollback_errors) == 0) and storage_verified
    return restoration_verified, rollback_errors, unrestored_files, sorted(str(d) for d in rollback_dirs)


def _recover_stopped_runtime_phase_reservations(
    incumbent: Mapping[str, Any],
    active_reservations: list[str],
) -> list[str]:
    """Reuse the supervisor's recovery protocol after its process is stopped.

    Only reservations without a launch intent are cleared directly by that
    protocol. Launch reservations are adopted or remain fail-closed under the
    existing exact worker/process identity checks in ``supervisor.py``.
    """

    recovered: list[str] = []
    config = dict(incumbent)
    for phase_name in active_reservations:
        outcome = supervisor._recover_runtime_phase_reservation(
            config,
            phase_name,
            runtime_admission_locked=True,
        )
        if outcome is False:
            raise RuntimeError(
                "cannot promote runtime: supervisor reservation could not be "
                f"safely recovered: {phase_name}"
            )
        recovered.append(phase_name)
    return recovered


def _worker_published_terminal_marker(
    worker: Mapping[str, Any], *, run_id: str, pid: Any
) -> bool:
    """True only when this exact run's runner recorded that it finished."""
    marker_path = worker.get("runner_status_path") or (worker.get("metadata") or {}).get("runner_status_path")
    if not marker_path or not isinstance(pid, int) or not Path(marker_path).is_file():
        return False
    marker = _load_json(Path(marker_path), label="runner terminal marker")
    return marker.get("run_id") == run_id and marker.get("pid") == pid and bool(marker.get("finished_at"))


def _worker_same_process_alive(pid: int, expected_ticks: int | None) -> bool:
    """True only while the same worker process generation remains alive."""
    if not _pid_alive(pid):
        return False
    if expected_ticks is None:
        return True
    current_ticks = _worker_pid_start_ticks(pid)
    if current_ticks is None:
        # Handle the /proc exit race without falsely claiming exit if still alive.
        return _pid_alive(pid)
    return current_ticks == expected_ticks


def _marker_has_revocation(marker: Mapping[str, Any]) -> bool:
    return any(bool(marker.get(key)) for key in _REVOCATION_MARKER_KEYS)


def _terminal_payload_from_marker(
    marker: Mapping[str, Any],
    *,
    worker: Mapping[str, Any],
    require_promotion_drained_status: bool,
) -> dict[str, Any] | None:
    if not isinstance(marker, Mapping) or _marker_has_revocation(marker):
        return None
    status = marker.get("status")
    if require_promotion_drained_status:
        if status != "promotion_drained":
            return None
    elif status in _NON_DRAIN_TERMINAL_STATUSES:
        return None
    if "task_id" in marker and marker.get("task_id") != worker.get("task_id"):
        return None
    if (
        type(marker.get("pid")) is not int
        or type(marker.get("signal")) is not int
        or type(marker.get("exit_code")) is not int
    ):
        return None
    finished_at = marker.get("finished_at")
    if not isinstance(finished_at, str) or not finished_at.strip():
        return None
    return {
        key: marker.get(key)
        for key in (
            "run_id",
            "pid",
            "signal",
            "exit_code",
            "finished_at",
            "status_command_runtime",
            "promotion_drain_digest",
        )
    }


def _regular_file_stat_token(path: Path) -> tuple[int, int, int, int, int] | None:
    """Cheap change-detection token for a regular non-symlink file."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _validated_prepared_drain_binding(
    state: Mapping[str, Any],
    *,
    run_id: str,
    worker: Mapping[str, Any],
    expected_receipt: Mapping[str, Any],
    conflict_statuses: set[str] | frozenset[str],
    require_process_identity: bool = False,
) -> tuple[Mapping[str, Any], Mapping[str, Any], dict[str, Any]] | None:
    """Validate fence, worker lease binding, and prepared receipt in one place."""
    fence = state.get("promotion")
    if (
        not isinstance(fence, Mapping)
        or fence.get("phase") != "draining"
        or fence.get("epoch") != expected_receipt.get("epoch")
    ):
        return None
    workers = state.get("workers")
    current_worker = workers.get(str(run_id)) if isinstance(workers, Mapping) else None
    if (
        not isinstance(current_worker, Mapping)
        or str(current_worker.get("status") or "").strip() not in conflict_statuses
        or runtime_state.promotion_worker_binding(current_worker)
        != runtime_state.promotion_worker_binding(worker)
        or (
            require_process_identity
            and _worker_process_identity(current_worker, run_id=str(run_id)) is None
        )
    ):
        return None
    receipts = fence.get("receipts")
    current = receipts.get(str(run_id)) if isinstance(receipts, Mapping) else None
    if (
        not isinstance(current, dict)
        or current.get("status") != "prepared"
        or current.get("digest") != expected_receipt.get("digest")
    ):
        return None
    if runtime_state.valid_promotion_drain(state, current_worker, terminal=False) is None:
        return None
    return fence, current_worker, current


def _marker_matches_prepared_receipt(
    marker_path: Path,
    *,
    run_id: str,
    fence: Mapping[str, Any],
    worker: Mapping[str, Any],
    prepared: Mapping[str, Any],
    require_promotion_drained_status: bool,
) -> dict[str, Any] | None:
    """Validate marker file against a cached/live prepared drain without mutating state."""
    if marker_path.is_symlink() or not marker_path.is_file():
        return None
    try:
        marker = _load_json(marker_path, label="planned drain terminal marker")
    except (OSError, ValueError):
        return None
    terminal = _terminal_payload_from_marker(
        marker,
        worker=worker,
        require_promotion_drained_status=require_promotion_drained_status,
    )
    if terminal is None:
        return None
    probe_receipt = dict(prepared)
    probe_receipt["status"] = "drained"
    probe_receipt["terminal"] = terminal
    probe_state = {
        "promotion": {
            **fence,
            "receipts": {str(run_id): probe_receipt},
        }
    }
    if runtime_state.valid_promotion_drain(probe_state, worker, terminal=True) is None:
        return None
    return terminal


def qualify_and_drain_incumbent_writers(
    incumbent: Mapping[str, Any] | None,
    *,
    timeout_seconds: float = 15.0,
    cleanup_timeout_seconds: float = DEFAULT_VERIFIED_DRAIN_CLEANUP_TIMEOUT_SECONDS,
    recover_stopped_reservations: bool = False,
) -> dict[str, Any]:
    """Qualify incumbent runtime state and drain active worker processes before cutover."""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("termination timeout must be finite and positive")
    if not math.isfinite(cleanup_timeout_seconds) or cleanup_timeout_seconds < 0:
        raise ValueError("verified drain cleanup timeout must be finite and non-negative")
    if not incumbent:
        return {
            "drained": True,
            "workers_drained": [],
            "cleanup_grace_run_ids": [],
            "cleanup_grace_waited_seconds": {},
            "reservations": [],
        }

    old_paths = incumbent.get("paths") if isinstance(incumbent.get("paths"), Mapping) else {}
    old_state_val = str(old_paths.get("state_file") or "").strip()
    if not old_state_val:
        return {
            "drained": True,
            "workers_drained": [],
            "cleanup_grace_run_ids": [],
            "cleanup_grace_waited_seconds": {},
            "reservations": [],
        }

    state_path = Path(old_state_val).expanduser()
    if not state_path.exists() or not state_path.is_file() or state_path.is_symlink():
        return {
            "drained": True,
            "workers_drained": [],
            "cleanup_grace_run_ids": [],
            "cleanup_grace_waited_seconds": {},
            "reservations": [],
        }

    try:
        raw_state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"cannot inspect incumbent runtime state: {exc}") from exc

    if not isinstance(raw_state, Mapping):
        return {
            "drained": True,
            "workers_drained": [],
            "cleanup_grace_run_ids": [],
            "cleanup_grace_waited_seconds": {},
            "reservations": [],
        }

    # 1. Check reservations
    supervisor_info = raw_state.get("supervisor") if isinstance(raw_state.get("supervisor"), Mapping) else {}
    reservations = supervisor_info.get("runtime_phase_reservations") if isinstance(supervisor_info.get("runtime_phase_reservations"), Mapping) else {}
    active_reservations = [
        str(k) for k, v in reservations.items()
        if isinstance(v, Mapping) and str(v.get("status") or "").strip() in {
            "prepared", "pending", "active", "dispatched", "running", "started", "admitted", ""
        }
    ]
    recovered_reservations: list[str] = []
    if active_reservations and recover_stopped_reservations:
        recovered_reservations = _recover_stopped_runtime_phase_reservations(
            incumbent, active_reservations
        )
        raw_state = json.loads(state_path.read_text(encoding="utf-8"))
        supervisor_info = (
            raw_state.get("supervisor")
            if isinstance(raw_state.get("supervisor"), Mapping)
            else {}
        )
        reservations = (
            supervisor_info.get("runtime_phase_reservations")
            if isinstance(supervisor_info.get("runtime_phase_reservations"), Mapping)
            else {}
        )
        active_reservations = [
            str(key) for key, value in reservations.items()
            if isinstance(value, Mapping) and str(value.get("status") or "").strip()
            in {"prepared", "pending", "active", "dispatched", "running", "started", "admitted", ""}
        ]
    if active_reservations:
        raise RuntimeError(
            f"cannot promote runtime: active supervisor reservations exist: {active_reservations}"
        )

    # 2. Check and drain workers
    workers = raw_state.get("workers") if isinstance(raw_state.get("workers"), Mapping) else {}
    workers_drained: list[int] = []
    drained_run_ids: set[str] = set()
    exited_run_ids: set[str] = set()
    cleanup_grace_run_ids: set[str] = set()
    cleanup_grace_waited_seconds: dict[str, float] = {}
    conflict_statuses = {
        "queued",
        "started",
        "running",
        "waiting_approval",
        "suspended_approval",
        "retry_backoff",
        "stalled",
        "admitted",
    }
    for run_id, worker in workers.items():
        if not isinstance(worker, Mapping):
            continue
        pid = worker.get("pid")
        status = str(worker.get("status") or "").strip()
        if status not in conflict_statuses:
            continue
        if isinstance(pid, int) and pid > 0 and _pid_alive(pid):
            identity = _worker_process_identity(worker, run_id=run_id)
            current_ticks = _worker_pid_start_ticks(pid)
            if identity is None or (
                current_ticks is not None
                and current_ticks != identity.get("pid_start_ticks")
            ):
                raise RuntimeError(
                    f"cannot promote runtime: active worker {run_id} has unknown or reused process identity (PID {pid})"
                )
            marker_path = worker.get("runner_status_path") or (worker.get("metadata") or {}).get("runner_status_path")
            if not marker_path:
                raise RuntimeError(f"worker {run_id} has no runner readiness marker")
            marker_file = Path(marker_path)
            readiness_deadline = time.monotonic() + timeout_seconds
            while True:
                marker = _load_json(marker_file, label="runner readiness marker") if marker_file.exists() else {}
                if (marker.get("run_id") == run_id and marker.get("pid") == pid
                        and marker.get("status_command_runtime") == worker.get("status_command_runtime")
                        and marker.get("status") in {"admission_wait", "starting", "running"}
                        and not marker.get("finished_at")):
                    break
                if time.monotonic() >= readiness_deadline or not _pid_alive(pid):
                    raise RuntimeError(f"worker {run_id} did not publish promotion signal readiness")
                time.sleep(0.05)
            if _worker_pid_start_ticks(pid) != identity["pid_start_ticks"]:
                raise RuntimeError(f"worker {run_id} process generation changed before drain")
            with runtime_state.runtime_state_update(dict(incumbent)) as drain_state:
                receipt = runtime_state.prepare_promotion_drain(drain_state, worker)
            # The durable intent precedes the signal; a failed kill is not a drain.
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + timeout_seconds
            expected_ticks = identity.get("pid_start_ticks")
            exited_within_initial_deadline = False
            while True:
                if time.monotonic() > deadline:
                    break
                if not _worker_same_process_alive(pid, expected_ticks):
                    if time.monotonic() <= deadline:
                        exited_within_initial_deadline = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.05, remaining))
            used_cleanup_grace = False
            if not exited_within_initial_deadline:
                state_token = _regular_file_stat_token(state_path)
                marker_token = _regular_file_stat_token(marker_file)
                binding: tuple[Mapping[str, Any], Mapping[str, Any], dict[str, Any]] | None = None
                if (
                    cleanup_timeout_seconds > 0
                    and state_token is not None
                    and marker_token is not None
                ):
                    try:
                        live_state = runtime_state.load_runtime_state(dict(incumbent))
                    except Exception:
                        live_state = None
                    if live_state is not None:
                        binding = _validated_prepared_drain_binding(
                            live_state,
                            run_id=str(run_id),
                            worker=worker,
                            expected_receipt=receipt,
                            conflict_statuses=conflict_statuses,
                            require_process_identity=True,
                        )
                if binding is None or (
                    _marker_matches_prepared_receipt(
                        marker_file,
                        run_id=str(run_id),
                        fence=binding[0],
                        worker=binding[1],
                        prepared=binding[2],
                        require_promotion_drained_status=True,
                    )
                    is None
                ):
                    raise RuntimeError(
                        f"worker process {pid} ({run_id}) did not stop within {timeout_seconds:g}s"
                    )
                cached_fence, cached_worker, cached_prepared = binding
                used_cleanup_grace = True
                cleanup_started = deadline
                cleanup_deadline = deadline + cleanup_timeout_seconds
                cleanup_exited_at: float | None = None
                while True:
                    if time.monotonic() > cleanup_deadline:
                        break
                    alive = _worker_same_process_alive(pid, expected_ticks)
                    observed_at = time.monotonic()
                    if not alive:
                        if observed_at <= cleanup_deadline:
                            cleanup_exited_at = observed_at
                        break
                    if observed_at >= cleanup_deadline:
                        break
                    next_state_token = _regular_file_stat_token(state_path)
                    next_marker_token = _regular_file_stat_token(marker_file)
                    if next_state_token is None or next_marker_token is None:
                        raise RuntimeError(
                            f"worker process {pid} ({run_id}) lost verified planned drain binding during cleanup"
                        )
                    if next_state_token != state_token:
                        try:
                            live_state = runtime_state.load_runtime_state(dict(incumbent))
                        except Exception as exc:
                            raise RuntimeError(
                                f"worker process {pid} ({run_id}) lost verified planned drain binding during cleanup"
                            ) from exc
                        refreshed = _validated_prepared_drain_binding(
                            live_state,
                            run_id=str(run_id),
                            worker=worker,
                            expected_receipt=receipt,
                            conflict_statuses=conflict_statuses,
                            require_process_identity=True,
                        )
                        if refreshed is None or (
                            _marker_matches_prepared_receipt(
                                marker_file,
                                run_id=str(run_id),
                                fence=refreshed[0],
                                worker=refreshed[1],
                                prepared=refreshed[2],
                                require_promotion_drained_status=True,
                            )
                            is None
                        ):
                            raise RuntimeError(
                                f"worker process {pid} ({run_id}) lost verified planned drain binding during cleanup"
                            )
                        cached_fence, cached_worker, cached_prepared = refreshed
                        state_token = next_state_token
                        marker_token = next_marker_token
                    elif next_marker_token != marker_token:
                        if (
                            _marker_matches_prepared_receipt(
                                marker_file,
                                run_id=str(run_id),
                                fence=cached_fence,
                                worker=cached_worker,
                                prepared=cached_prepared,
                                require_promotion_drained_status=True,
                            )
                            is None
                        ):
                            raise RuntimeError(
                                f"worker process {pid} ({run_id}) lost verified planned drain binding during cleanup"
                            )
                        marker_token = next_marker_token
                    remaining = cleanup_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(
                        min(
                            VERIFIED_DRAIN_CLEANUP_POLL_INTERVAL_SECONDS,
                            remaining,
                        )
                    )
                if cleanup_exited_at is None:
                    raise RuntimeError(
                        f"worker process {pid} ({run_id}) did not finish verified drain cleanup "
                        f"within {cleanup_timeout_seconds:g}s (after {timeout_seconds:g}s termination timeout)"
                    )
                cleanup_grace_run_ids.add(str(run_id))
                cleanup_grace_waited_seconds[str(run_id)] = round(
                    max(0.0, cleanup_exited_at - cleanup_started), 3
                )
            try:
                marker = _load_json(marker_file, label="planned drain terminal marker")
            except (OSError, ValueError) as exc:
                raise RuntimeError(
                    f"worker {run_id} lacks matching planned SIGTERM terminal receipt"
                ) from exc
            terminal_payload = _terminal_payload_from_marker(
                marker,
                worker=worker,
                require_promotion_drained_status=used_cleanup_grace,
            )
            if terminal_payload is None:
                raise RuntimeError(f"worker {run_id} lacks matching planned SIGTERM terminal receipt")
            with runtime_state.runtime_state_update(dict(incumbent)) as drain_state:
                binding = _validated_prepared_drain_binding(
                    drain_state,
                    run_id=str(run_id),
                    worker=worker,
                    expected_receipt=receipt,
                    conflict_statuses=conflict_statuses,
                )
                if binding is None:
                    raise RuntimeError("stale promotion drain receipt CAS")
                _fence, current_worker, current = binding
                current["status"] = "drained"
                current["terminal"] = terminal_payload
                if not runtime_state.valid_promotion_drain(drain_state, current_worker):
                    raise RuntimeError(f"worker {run_id} lacks matching planned SIGTERM terminal receipt")
            workers_drained.append(pid)
            drained_run_ids.add(str(run_id))
        elif _worker_published_terminal_marker(worker, run_id=run_id, pid=pid):
            # The worker already exited on its own (for example after finishing
            # its task) and its runner wrote a terminal marker, but the stopped
            # incumbent never reconciled the record. The candidate's boot
            # reconciliation handles it like any other exited worker.
            exited_run_ids.add(str(run_id))
        else:
            raise RuntimeError(
                f"cannot promote runtime: active worker {run_id} in un-drainable status {status}"
            )

    # 3. Check in-flight queue events
    queue_events = (
        raw_state.get("queue", {}).get("events", {})
        if isinstance(raw_state.get("queue"), Mapping) and isinstance(raw_state.get("queue", {}).get("events"), Mapping)
        else {}
    )
    in_flight_events = [
        str(eid) for eid, ev in queue_events.items()
        if isinstance(ev, Mapping)
        and str(ev.get("status") or "").strip() in {"started", "running", "admitted"}
        and str(ev.get("run_id") or "") not in drained_run_ids | exited_run_ids
    ]
    if in_flight_events:
        raise RuntimeError(
            f"cannot promote runtime: in-flight queue events exist: {in_flight_events}"
        )

    # 4. Check and drain active task-state store lock writers
    old_store = incumbent.get("task_state_store") if isinstance(incumbent.get("task_state_store"), Mapping) else {}
    old_log_raw = str(old_store.get("event_log") or "").strip()
    if old_log_raw:
        old_log = Path(old_log_raw).expanduser()
        old_lock = old_log.with_name(f"{old_log.name}.lock")
        if old_lock.exists() and not _is_retired_path_fence(old_lock):
            deadline = time.monotonic() + timeout_seconds
            lock_drained = False
            while time.monotonic() < deadline:
                probe_fd = None
                try:
                    probe_fd = os.open(old_lock, os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    lock_drained = True
                    break
                except (BlockingIOError, OSError):
                    time.sleep(0.05)
                finally:
                    if probe_fd is not None:
                        try:
                            fcntl.flock(probe_fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                        try:
                            os.close(probe_fd)
                        except OSError:
                            pass
            if not lock_drained:
                raise RuntimeError(
                    f"cannot promote runtime: task-state store lock {old_lock} is held by active writer"
                )

    return {
        "drained": True,
        "workers_drained": workers_drained,
        "drained_run_ids": sorted(drained_run_ids),
        "exited_run_ids": sorted(exited_run_ids),
        "cleanup_grace_run_ids": sorted(cleanup_grace_run_ids),
        "cleanup_grace_waited_seconds": cleanup_grace_waited_seconds,
        "reservations": recovered_reservations,
    }


def _migrate_storage_paths(
    incumbent: Mapping[str, Any] | None,
    rendered: Mapping[str, Any],
    *,
    keep_lock: bool = False,
) -> dict[str, Any]:
    """Atomically relocate storage files when live config paths change."""
    if not incumbent:
        return {"migrated": False, "files": [], "lock_fd": None, "fsynced_directories": []}

    _preflight_storage_migration(incumbent, rendered)

    moved_files: list[tuple[str, str]] = []
    dirs_to_fsync: set[Path] = set()

    old_store = incumbent.get("task_state_store") if isinstance(incumbent.get("task_state_store"), Mapping) else {}
    new_store = rendered.get("task_state_store") if isinstance(rendered.get("task_state_store"), Mapping) else {}
    old_log_raw = str(old_store.get("event_log") or "").strip()
    new_log_raw = str(new_store.get("event_log") or "").strip()

    old_lock_fd: int | None = None

    try:
        if old_log_raw and new_log_raw and old_log_raw != new_log_raw:
            old_event_log = Path(old_log_raw).expanduser()
            new_event_log = Path(new_log_raw).expanduser()
            if old_event_log.exists():
                old_lock = old_event_log.with_name(f"{old_event_log.name}.lock")
                if old_lock.exists():
                    try:
                        old_lock_fd = os.open(old_lock, os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
                    except OSError as exc:
                        raise RuntimeError(f"cannot open task-state store lock {old_lock}: {exc}") from exc
                    try:
                        fcntl.flock(old_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except (BlockingIOError, OSError) as exc:
                        raise RuntimeError(
                            f"cannot migrate storage paths: task-state store lock {old_lock} is held by another process"
                        ) from exc

                # Double check no collision before moving any files
                for suffix, label in (
                    ("", "journal"),
                    (".head.json", "head"),
                    (".lock", "lock"),
                    (".legacy-anchor.json", "legacy anchor"),
                ):
                    new_file = new_event_log.with_name(f"{new_event_log.name}{suffix}") if suffix else new_event_log
                    if new_file.exists() or new_file.is_symlink():
                        raise RuntimeError(f"target task-state {label} collision: {new_file} already exists")

                new_event_log.parent.mkdir(parents=True, exist_ok=True)
                os.chmod(new_event_log.parent, 0o700)
                dirs_to_fsync.add(old_event_log.parent)
                dirs_to_fsync.add(new_event_log.parent)
                if new_event_log.parent.parent.exists():
                    dirs_to_fsync.add(new_event_log.parent.parent)

                for suffix in ("", ".head.json", ".lock", ".legacy-anchor.json"):
                    old_file = old_event_log.with_name(f"{old_event_log.name}{suffix}") if suffix else old_event_log
                    new_file = new_event_log.with_name(f"{new_event_log.name}{suffix}") if suffix else new_event_log
                    if old_file.exists() and not _is_retired_path_fence(old_file):
                        os.replace(old_file, new_file)
                        moved_files.append((str(old_file), str(new_file)))
                        if suffix in (".lock", ".head.json"):
                            _create_retired_path_fence(old_file)

        old_paths = incumbent.get("paths") if isinstance(incumbent.get("paths"), Mapping) else {}
        new_paths = rendered.get("paths") if isinstance(rendered.get("paths"), Mapping) else {}
        for key in ("state_file", "approval_queue"):
            old_val = str(old_paths.get(key) or "").strip()
            new_val = str(new_paths.get(key) or "").strip()
            if old_val and new_val and old_val != new_val:
                old_p = Path(old_val).expanduser()
                new_p = Path(new_val).expanduser()
                if old_p.exists() and not _is_retired_path_fence(old_p):
                    if new_p.exists() or new_p.is_symlink():
                        raise RuntimeError(f"target {key} collision: {new_p} already exists")
                    new_p.parent.mkdir(parents=True, exist_ok=True)
                    os.chmod(new_p.parent, 0o700)
                    dirs_to_fsync.add(old_p.parent)
                    dirs_to_fsync.add(new_p.parent)
                    if new_p.parent.parent.exists():
                        dirs_to_fsync.add(new_p.parent.parent)
                    os.replace(old_p, new_p)
                    moved_files.append((str(old_p), str(new_p)))
                    _create_retired_path_fence(old_p)

        for d in dirs_to_fsync:
            _fsync_dir(d)

    except Exception as exc:
        restoration_verified, rollback_errors, unrestored_files, fsynced_rollback_dirs = (
            _rollback_storage_files(moved_files)
        )
        all_fsynced = sorted(set(str(d) for d in dirs_to_fsync) | set(fsynced_rollback_dirs))

        migration_record = {
            "migrated": bool(moved_files),
            "files": moved_files,
            "unrestored_files": unrestored_files,
            "lock_fd": old_lock_fd,
            "restoration_verified": restoration_verified,
            "rollback_errors": rollback_errors,
            "fsynced_directories": all_fsynced,
        }

        # Retain exclusion through verified recovery:
        # If keep_lock is True, OR if restoration is NOT verified, DO NOT release old_lock_fd!
        if not keep_lock and restoration_verified and old_lock_fd is not None:
            try:
                fcntl.flock(old_lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(old_lock_fd)
            except OSError:
                pass
            old_lock_fd = None

        err_msg = f"{exc}; rollback failures: {'; '.join(rollback_errors)}" if rollback_errors else str(exc)
        migration_err = StorageMigrationError(
            err_msg,
            forward_error=exc,
            migration_record=migration_record,
            rollback_errors=rollback_errors,
            restoration_verified=restoration_verified,
            lock_fd=old_lock_fd,
        )
        raise migration_err from exc
    finally:
        if not keep_lock and old_lock_fd is not None:
            try:
                fcntl.flock(old_lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(old_lock_fd)
            except OSError:
                pass

    return {
        "migrated": bool(moved_files),
        "files": moved_files,
        "fsynced_directories": sorted(str(d) for d in dirs_to_fsync),
        "lock_fd": old_lock_fd if keep_lock else None,
    }


def verify_promotion_health(config: dict[str, Any], identity: Mapping[str, str], pid: int, *, timeout_seconds: float) -> dict[str, Any]:
    """Wait boundedly for the exact child and its canonical TaskStore readback."""
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("health timeout must be finite and positive")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            raise RuntimeError("promoted supervisor exited before health readback")
        state = runtime_state.load_runtime_state(config)
        info = state.get("supervisor", {})
        health = info.get("command_runtime_health", {})
        projection = info.get("task_state_projection", {})
        fence = state.get("promotion", {})
        if (info.get("pid") == pid and info.get("lifecycle") == "running"
                and health.get("healthy") is True
                and runtime_state.promotion_runtime(health.get("runtime", {})) == runtime_state.promotion_runtime(identity)
                and str(health.get("checked_at") or "") > str(fence.get("started_at") or "")
                and projection.get("ok") is True and projection.get("caught_up") is True
                and str(projection.get("last_checked_at") or "") > str(fence.get("started_at") or "")):
            return {"pid": pid, "runtime": runtime_state.promotion_runtime(identity),
                    "health": health, "canonical_readback": projection}
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    raise RuntimeError("promoted supervisor health/canonical readback timed out")


def stop_unaccepted_candidate(pid: int, *, timeout_seconds: float) -> None:
    # A failed boot may never create a pid file. Target the process returned by
    # launch, and require its exact /proc start ticks throughout termination.
    if not _pid_alive(pid):
        return
    ticks = _worker_pid_start_ticks(pid)
    if ticks is None or not _process_is_supervisor(pid):
        raise RuntimeError("cannot qualify unaccepted candidate for rollback")
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout_seconds
    while _pid_alive(pid) and _worker_pid_start_ticks(pid) == ticks:
        if time.monotonic() >= deadline:
            raise RuntimeError("unaccepted candidate did not stop; rollback fenced")
        time.sleep(0.05)


def verify_incumbent_drain_capability(incumbent: Mapping[str, Any], identity: Mapping[str, str]) -> None:
    """A first installation cannot manufacture terminal evidence for old runners."""
    state = runtime_state.load_runtime_state(dict(incumbent))
    active_workers = any(w.get("status") in runtime_state.RUNTIME_ADMISSION_CONFLICT_STATUSES
                         for w in state["workers"].values())
    reservations = state.get("supervisor", {}).get("runtime_phase_reservations", {})
    if not active_workers and not reservations:
        return
    root = Path(identity["root"])
    for path, marker in ((".orchestrator/worker_runner.py", "def planned_drain_digest("),
                         (".orchestrator/supervisor.py", "def promotion_launch_guard(")):
        if marker not in (root / path).read_text():
            raise RuntimeError("incumbent workers or reservations lack promotion drain capability; let them finish before first activation")


def _flush_adopted_dispatch_syncs(
    config: Mapping[str, Any],
    pending: list[tuple[dict[str, Any], str | None, str | None]],
    result: dict[str, Any],
) -> None:
    """Sync adopted dispatches once; the caller must not hold runtime admission.

    Never raises: a failed status sync must not interrupt cutover or rollback.
    """

    while pending:
        event, run_id, workspace_path = pending.pop(0)
        record = {"task_id": event.get("task_id"), "run_id": run_id, "synced": False}
        try:
            # The lease was issued to the incumbent's command runtime, and the
            # status command only accepts it from that same runtime.
            worker = runtime_state.load_runtime_state(dict(config))["workers"].get(run_id) or {}
            record["synced"] = supervisor.sync_dispatched_task_status_batch(
                dict(config),
                [(event, run_id, workspace_path)],
                status_command_runtime=worker.get("status_command_runtime"),
            )
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
        result.setdefault("adopted_dispatch_syncs", []).append(record)


def _replace_supervisor_locked(
    repo_root: Path,
    *,
    status_root: Path,
    live_config_path: Path,
    python_executable: Path,
    termination_timeout: float,
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT_SECONDS,
    cleanup_timeout: float = DEFAULT_VERIFIED_DRAIN_CLEANUP_TIMEOUT_SECONDS,
    evidence_path: Path | None = None,
    authority_env_file: Path | None = None,
    repository_source_roots: Mapping[str, Path | str] | None = None,
    repository_integration_roots: Mapping[str, Path | str] | None = None,
    requirements_path: Path | None = None,
    migrate_storage: bool = False,
) -> dict[str, Any]:
    """Stop old, install exact V2 config, then launch exact V2 source."""

    if not math.isfinite(termination_timeout) or termination_timeout <= 0:
        raise ValueError("termination timeout must be finite and positive")
    if not math.isfinite(health_timeout) or health_timeout <= 0:
        raise ValueError("health timeout must be finite and positive")
    if not math.isfinite(cleanup_timeout) or cleanup_timeout < 0:
        raise ValueError("verified drain cleanup timeout must be finite and non-negative")
    rendered, identity = render_v2_config(
        repo_root,
        status_root=status_root,
        live_config_path=live_config_path,
        python_executable=python_executable,
        repository_source_roots=repository_source_roots,
        repository_integration_roots=repository_integration_roots,
        requirements_path=requirements_path,
    )
    # A direct promotion bypasses the watchdog wrapper, so prove that the
    # verifier-only child environment is complete before stopping the healthy
    # incumbent. This keeps a bad authority file from turning into downtime.
    supervisor_launch_environment(os.environ, authority_env_file=authority_env_file)
    rendered_bytes = (json.dumps(rendered, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    approval_queue_value = rendered.get("paths", {}).get("approval_queue")
    if not isinstance(approval_queue_value, str) or not approval_queue_value.strip():
        raise ValueError("rendered V2 config must define paths.approval_queue")
    approval_queue_path = Path(approval_queue_value).expanduser().absolute()
    incumbent = _load_json(live_config_path, label="installed live config") if live_config_path.exists() else None
    if not migrate_storage:
        require_unchanged_storage(incumbent, rendered)
    incumbent_pid_path = _incumbent_pid_path(live_config_path, rendered)
    result: dict[str, Any] = {
        "schema_version": 2,
        "kind": "supervisor_v2_replacement",
        "recorded_at": _utc_now(),
        "candidate": identity,
        "live_config": str(live_config_path),
        "config_sha256": _sha256(rendered_bytes),
        "task_state_store": dict(rendered["task_state_store"]),
        "repository_source_roots": {
            repository_id: str(entry.get("local_path"))
            for repository_id, entry in (
                (rendered.get("coordination") or {}).get("repositories") or {}
            ).items()
            if isinstance(entry, dict) and entry.get("local_path")
        },
        "repository_integration_roots": {
            repository_id: str(entry.get("integration_path"))
            for repository_id, entry in (
                (rendered.get("coordination") or {}).get("repositories") or {}
            ).items()
            if isinstance(entry, dict) and entry.get("integration_path")
        },
        "approval_queue": str(approval_queue_path),
        "supervisor_verifier_env_file": str(authority_env_file) if authority_env_file else None,
        "incumbent_pid_file": str(incumbent_pid_path),
        "stopped_pid": None,
        "launched_pid": None,
        "termination_timeout_seconds": termination_timeout,
        "verified_drain_cleanup_timeout_seconds": cleanup_timeout,
        "health_timeout_seconds": health_timeout,
        "outcome": "failed",
    }
    # Runtime promotion and supervisor reservation recovery share one
    # canonical, re-entrant lock implementation.  A raw flock here would
    # acquire the same sidecar inode without registering in stable_sidecar_lock,
    # then deadlock when recovery re-enters through runtime_state_lock.
    admission_lock = runtime_state.runtime_state_lock(rendered)
    admission_lock_entered = False
    fence_epoch = None
    adopted_syncs: list[tuple[dict[str, Any], str | None, str | None]] = []

    def readback_without_admission(config, runtime_identity, pid):
        nonlocal admission_lock, admission_lock_entered
        admission_lock.__exit__(None, None, None)
        admission_lock_entered = False
        try:
            _flush_adopted_dispatch_syncs(config, adopted_syncs, result)
            return verify_promotion_health(config, runtime_identity, pid,
                                           timeout_seconds=health_timeout)
        finally:
            admission_lock = runtime_state.runtime_state_lock(dict(config))
            admission_lock.__enter__()
            admission_lock_entered = True

    try:
        admission_lock.__enter__()
        admission_lock_entered = True
        result["command_runtime_seal"] = seal_command_runtime(Path(identity["root"]))
        result["worker_sandbox_preflight"] = verify_worker_sandbox(
            Path(identity["root"])
        )
        if incumbent:
            incumbent_identity = qualify_incumbent_identity(incumbent, candidate_identity=identity)
            if incumbent_identity is None:
                raise RuntimeError("existing incumbent identity is not qualified for rollback")
        else:
            incumbent_identity = None

        if incumbent:
            if runtime_state.runtime_admission_lock_path(dict(incumbent)) != runtime_state.runtime_admission_lock_path(rendered):
                raise RuntimeError("promotion cannot change canonical runtime admission root")
            verify_incumbent_drain_capability(incumbent, incumbent_identity)
        fence_config = dict(incumbent) if incumbent else rendered
        with runtime_state.runtime_state_update(fence_config) as fence_state:
            fence_epoch = runtime_state.begin_promotion(fence_state, incumbent_identity or identity, identity)
        result["promotion_epoch"] = fence_epoch

        # Quiesce the incumbent before sampling and draining its writers.  The
        # incumbent owns process_queue, so draining first leaves a race where
        # it can reserve and launch a replacement worker between the drain and
        # the cutover.  A failed drain below restarts the qualified incumbent
        # against its untouched config; storage migration has not started yet.
        stopped_pid = stop_existing_supervisor(
            incumbent_pid_path, timeout_seconds=termination_timeout
        )
        result["stopped_pid"] = stopped_pid

        if incumbent:
            try:
                with supervisor.deferred_dispatch_status_syncs(adopted_syncs):
                    result["writer_drain"] = qualify_and_drain_incumbent_writers(
                        incumbent,
                        timeout_seconds=termination_timeout,
                        cleanup_timeout_seconds=cleanup_timeout,
                        recover_stopped_reservations=True,
                    )
            except Exception as drain_exc:
                if stopped_pid is not None:
                    try:
                        result["restarted_pid"] = launch_v2_supervisor(
                            incumbent,
                            identity=incumbent_identity,
                            status_root=status_root,
                            authority_env_file=authority_env_file,
                        )
                        result["rollback_health"] = readback_without_admission(incumbent, incumbent_identity, result["restarted_pid"])
                        with runtime_state.runtime_state_update(dict(incumbent)) as restored:
                            runtime_state.finish_promotion(restored, fence_epoch, rollback=True)
                    except Exception as restart_exc:
                        raise RuntimeError(
                            f"{drain_exc}; incumbent restart failed: {restart_exc}"
                        ) from drain_exc
                raise

        migration_record: dict[str, Any] | None = None
        lock_fd: int | None = None
        config_written = False
        restoration_verified = False
        launch_succeeded = False
        try:
            migration_record = (
                _migrate_storage_paths(incumbent, rendered, keep_lock=True)
                if migrate_storage
                else {"migrated": False, "files": []}
            )
            lock_fd = migration_record.get("lock_fd")
            result["storage_migration"] = {
                "migrated": migration_record["migrated"],
                "files": migration_record["files"],
                "fsynced_directories": migration_record.get("fsynced_directories", []),
            }
            ensure_approval_queue_marker(approval_queue_path)
            write_json_atomic(live_config_path, rendered)
            config_written = True
            with runtime_state.runtime_state_update(rendered) as candidate_state:
                candidate_state["promotion"]["phase"] = "verifying"
            result["launched_pid"] = launch_v2_supervisor(
                rendered,
                identity=identity,
                status_root=status_root,
                authority_env_file=authority_env_file,
            )
            # The migrated journal lock follows its inode. Release it for the
            # candidate's canonical readback, then reacquire before rollback.
            if lock_fd is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            result["promotion_health"] = readback_without_admission(rendered, identity, result["launched_pid"])
            with runtime_state.runtime_state_update(rendered) as candidate_state:
                runtime_state.finish_promotion(candidate_state, fence_epoch)
            launch_succeeded = True
        except Exception as launch_exc:
            result["launch_error"] = f"{type(launch_exc).__name__}: {launch_exc}"
            if result.get("launched_pid"):
                # Candidate must stop before restoring/moving any authority files.
                try:
                    stop_unaccepted_candidate(result["launched_pid"], timeout_seconds=termination_timeout)
                except Exception as stop_exc:
                    result["rollback_stop_error"] = f"{type(stop_exc).__name__}: {stop_exc}"
                    raise RuntimeError(
                        f"{result['launch_error']}; rollback stop failed: {result['rollback_stop_error']}"
                    ) from stop_exc
            if lock_fd is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rollback_errors: list[str] = []
            if getattr(launch_exc, "migration_record", None):
                migration_record = launch_exc.migration_record
            if getattr(launch_exc, "lock_fd", None) is not None:
                lock_fd = launch_exc.lock_fd
            if getattr(launch_exc, "rollback_errors", None):
                for err in launch_exc.rollback_errors:
                    if err not in rollback_errors:
                        rollback_errors.append(err)

            if migration_record and not getattr(launch_exc, "restoration_verified", False):
                files_to_rollback = migration_record.get("files", [])
                if files_to_rollback:
                    r_verified, r_errors, r_unrestored, _ = _rollback_storage_files(files_to_rollback)
                    for err in r_errors:
                        if err not in rollback_errors:
                            rollback_errors.append(err)
                    if not r_verified:
                        migration_record["restoration_verified"] = False
                    if r_unrestored:
                        migration_record["unrestored_files"] = r_unrestored

            config_restored_and_verified = False
            if incumbent:
                try:
                    write_json_atomic(live_config_path, incumbent)
                except Exception as r_exc:
                    rollback_errors.append(f"config restoration failed: {r_exc}")
                try:
                    if live_config_path.exists() and not live_config_path.is_symlink():
                        on_disk_config = json.loads(live_config_path.read_text(encoding="utf-8"))
                        if on_disk_config == incumbent:
                            config_restored_and_verified = True
                        else:
                            rollback_errors.append(
                                f"live config does not match incumbent after restoration: {live_config_path}"
                            )
                    else:
                        rollback_errors.append(
                            f"live config missing or symlink after restoration: {live_config_path}"
                        )
                except Exception as v_exc:
                    rollback_errors.append(f"config verification read failed: {v_exc}")
            else:
                config_restored_and_verified = True

            storage_verified = True
            if migration_record:
                storage_verified = all(
                    Path(old_file).exists()
                    and not _is_retired_path_fence(Path(old_file))
                    and not Path(new_file).exists()
                    for old_file, new_file in migration_record.get("files", [])
                )

            restoration_verified = (
                len(rollback_errors) == 0
                and config_restored_and_verified
                and storage_verified
            )
            result["restoration_verified"] = restoration_verified

            if stopped_pid is not None and incumbent:
                if not restoration_verified:
                    rollback_errors.append(
                        "refusing to restart incumbent against incomplete restoration / split storage"
                    )
                elif incumbent_identity is None:
                    rollback_errors.append(
                        "refusing to restart incumbent: incumbent identity is not qualified"
                    )
                else:
                    if lock_fd is not None:
                        try:
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                        try:
                            os.close(lock_fd)
                        except OSError:
                            pass
                        lock_fd = None
                    try:
                        restarted_pid = launch_v2_supervisor(
                            incumbent,
                            identity=incumbent_identity,
                            status_root=status_root,
                            authority_env_file=authority_env_file,
                        )
                        result["restarted_pid"] = restarted_pid
                        result["rollback_health"] = readback_without_admission(incumbent, incumbent_identity, result["restarted_pid"])
                        with runtime_state.runtime_state_update(dict(incumbent)) as restored:
                            runtime_state.finish_promotion(restored, fence_epoch, rollback=True)
                    except Exception as r_exc:
                        rollback_errors.append(f"incumbent restart failed: {r_exc}")

            if restoration_verified and stopped_pid is None:
                with runtime_state.runtime_state_update(fence_config) as restored:
                    runtime_state.finish_promotion(restored, fence_epoch, rollback=True)
            if rollback_errors:
                result["rollback_errors"] = rollback_errors
                err_msg = f"{launch_exc}; rollback failures: {'; '.join(rollback_errors)}"
                raise RuntimeError(err_msg) from launch_exc
            raise launch_exc
        finally:
            if lock_fd is not None:
                if launch_succeeded or restoration_verified:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                    try:
                        os.close(lock_fd)
                    except OSError:
                        pass

        result["outcome"] = "launched"
        result["exit_code"] = 0
        try:
            result["coordination_code_sync"] = sync_coordination_root_code(
                Path(identity["root"]), status_root
            )
        except Exception as sync_exc:
            result["coordination_code_sync"] = {
                "outcome": "failed",
                "error": f"{type(sync_exc).__name__}: {sync_exc}",
            }
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["exit_code"] = 1
        if fence_epoch and result.get("stopped_pid") is None and result.get("launched_pid") is None:
            try:
                with runtime_state.runtime_state_update(fence_config) as restored:
                    if restored.get("promotion", {}).get("phase") == "draining":
                        runtime_state.finish_promotion(restored, fence_epoch, rollback=True)
            except Exception as restore_exc:
                result["admission_restore_error"] = str(restore_exc)
    finally:
        if admission_lock_entered:
            admission_lock.__exit__(None, None, None)
        # Paths that never reached a readback still owe the adopted syncs.
        if incumbent:
            _flush_adopted_dispatch_syncs(incumbent, adopted_syncs, result)
    _write_evidence(evidence_path, result)
    return result


def replace_supervisor(
    repo_root: Path,
    *,
    status_root: Path,
    live_config_path: Path,
    python_executable: Path,
    termination_timeout: float,
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT_SECONDS,
    cleanup_timeout: float = DEFAULT_VERIFIED_DRAIN_CLEANUP_TIMEOUT_SECONDS,
    evidence_path: Path | None = None,
    authority_env_file: Path | None = None,
    repository_source_roots: Mapping[str, Path | str] | None = None,
    repository_integration_roots: Mapping[str, Path | str] | None = None,
    requirements_path: Path | None = None,
    migrate_storage: bool = False,
) -> dict[str, Any]:
    """Validate and switch config while excluding the canonical merge owner."""

    with auto_integrator.lock_file(status_root / auto_integrator.DEFAULT_LOCK):
        result = _replace_supervisor_locked(
            repo_root,
            status_root=status_root,
            live_config_path=live_config_path,
            python_executable=python_executable,
            termination_timeout=termination_timeout,
            health_timeout=health_timeout,
            cleanup_timeout=cleanup_timeout,
            evidence_path=evidence_path,
            authority_env_file=authority_env_file,
            repository_source_roots=repository_source_roots,
            repository_integration_roots=repository_integration_roots,
            requirements_path=requirements_path,
            migrate_storage=migrate_storage,
        )
        if result.get("outcome") == "launched":
            result["auto_integrator_cron_rebound"] = auto_integrator_install.rebind_installed_cron(
                repo_root, status_root, live_config_path,
            )
        return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="Exact V2 command source root.")
    parser.add_argument("--status-root", required=True)
    parser.add_argument("--live-config", default=str(LIVE_SUPERVISOR_CONFIG_PATH))
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument(
        "--requirements",
        default=None,
        help=(
            "Minimal supervisor dependency contract to preflight-check against "
            "--python before stopping the incumbent. Defaults to "
            "<repo>/.orchestrator/requirements.txt when that file exists."
        ),
    )
    parser.add_argument("--termination-timeout", type=float, default=15.0)
    parser.add_argument(
        "--health-timeout", type=float, default=DEFAULT_HEALTH_TIMEOUT_SECONDS,
        help="Seconds to wait for exact runtime and fresh canonical projection health; independent of process termination.",
    )
    parser.add_argument("--evidence-path")
    parser.add_argument(
        "--authority-env-file",
        help=(
            "Absolute mode-600 public-verifier environment file. Required when "
            "the calling environment does not already provide the verifier map."
        ),
    )
    parser.add_argument(
        "--repository-source-root",
        action="append",
        default=[],
        metavar="REPOSITORY_ID=/ABSOLUTE/GIT/ROOT",
        help="Render an absolute source checkout into coordination.repositories.",
    )
    parser.add_argument(
        "--repository-integration-root",
        action="append",
        default=[],
        metavar="REPOSITORY_ID=/ABSOLUTE/GIT/ROOT",
        help="Render a dedicated clean merge checkout into coordination.repositories.",
    )
    parser.add_argument("--promote", action="store_true", help="Stop and replace the runtime.")
    parser.add_argument(
        "--migrate-storage", action="store_true",
        help="Explicitly move durable task/runtime data to the rendered paths during promotion.",
    )
    parser.add_argument("--discover-only", action="store_true", help="Render and validate only.")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.promote == args.discover_only:
        parser.error("select exactly one of --promote or --discover-only")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = _path(args.repo)
    status_root = _path(args.status_root)
    live_config_path = _path(args.live_config)
    python_executable = _path(args.python)
    try:
        repository_source_roots = parse_repository_source_roots(
            args.repository_source_root
        )
        repository_integration_roots = parse_repository_integration_roots(
            args.repository_integration_root
        )
        if not python_executable.is_file():
            raise ValueError(f"python executable does not exist: {python_executable}")
        requirements_path = (
            _path(args.requirements)
            if args.requirements
            else repo_root / ".orchestrator" / "requirements.txt"
        )
        if not requirements_path.is_file():
            if args.requirements:
                raise ValueError(f"requirements file does not exist: {requirements_path}")
            requirements_path = None
        validated_root(status_root, label="status root", required=(".git", "ai-status.json"))
        if args.discover_only:
            rendered, identity = render_v2_config(
                repo_root,
                status_root=status_root,
                live_config_path=live_config_path,
                python_executable=python_executable,
                repository_source_roots=repository_source_roots,
                repository_integration_roots=repository_integration_roots,
                requirements_path=requirements_path,
            )
            incumbent = _load_json(live_config_path, label="installed live config") if live_config_path.exists() else None
            if not args.migrate_storage:
                require_unchanged_storage(incumbent, rendered)
            result: dict[str, Any] = {
                "schema_version": 2,
                "kind": "supervisor_v2_replacement_preflight",
                "outcome": "ready",
                "candidate": identity,
                "live_config": str(live_config_path),
                "task_state_store": dict(rendered["task_state_store"]),
                "supervisor_command": rendered["watchdog"]["supervisor_command"],
                "repository_source_roots": {
                    repository_id: str(entry.get("local_path"))
                    for repository_id, entry in (
                        (rendered.get("coordination") or {}).get("repositories") or {}
                    ).items()
                    if isinstance(entry, dict) and entry.get("local_path")
                },
                "repository_integration_roots": {
                    repository_id: str(entry.get("integration_path"))
                    for repository_id, entry in (
                        (rendered.get("coordination") or {}).get("repositories") or {}
                    ).items()
                    if isinstance(entry, dict) and entry.get("integration_path")
                },
            }
        else:
            evidence_path = _path(args.evidence_path) if args.evidence_path else None
            authority_env_file = (
                _path(args.authority_env_file) if args.authority_env_file else None
            )
            result = replace_supervisor(
                repo_root,
                status_root=status_root,
                live_config_path=live_config_path,
                python_executable=python_executable,
                termination_timeout=args.termination_timeout,
                health_timeout=args.health_timeout,
                evidence_path=evidence_path,
                authority_env_file=authority_env_file,
                repository_source_roots=repository_source_roots,
                repository_integration_roots=repository_integration_roots,
                requirements_path=requirements_path,
                migrate_storage=args.migrate_storage,
            )
    except (OSError, ValueError, auto_integrator.IntegrationLockError) as exc:
        result = {"outcome": "failed", "exit_code": 1, "error": f"{type(exc).__name__}: {exc}"}
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"supervisor_v2_replacement={result['outcome']}")
        if result.get("error"):
            print(result["error"], file=sys.stderr)
    return int(result.get("exit_code", 0 if result.get("outcome") == "ready" else 1))


if __name__ == "__main__":
    raise SystemExit(main())
