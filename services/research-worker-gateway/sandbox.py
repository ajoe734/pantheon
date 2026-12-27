"""Bounded, fail-closed OS sandbox controls for existing Research Worker Gateway workers.

This module does NOT build a generic Python sandbox engine or a second job store.
It enforces OS-level resource bounds, read-only input staging, secret-free allowlist
environments, Linux user+network namespace egress denial (``unshare -rn``), process-group
timeout/cancel termination, output byte caps, and guaranteed ephemeral workspace cleanup
around an existing activated Pantheon worker entrypoint.

If kernel isolation is unavailable on the host, ``probe_sandbox_isolation`` reports
``available=False`` and ``execute_isolated_worker`` fails closed without running
unisolated code.
"""
from __future__ import annotations

import json
import math
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

try:
    import resource as _resource
except ImportError:  # pragma: no cover - non-POSIX fallback
    _resource = None  # type: ignore[assignment]


DEFAULT_CPU_SECONDS = 30
MAX_CPU_SECONDS = 60
DEFAULT_WALL_TIMEOUT_SECONDS = 30.0
MAX_WALL_TIMEOUT_SECONDS = 60.0
DEFAULT_MEMORY_MB = 2048
MIN_MEMORY_MB = 256
MAX_MEMORY_MB = 4096
DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_FILE_BYTES_CAP = 50 * 1024 * 1024  # 50 MiB
DEFAULT_MAX_OUTPUT_BYTES = 262_144  # 256 KiB
MAX_OUTPUT_BYTES_CAP = 1_048_576  # 1 MiB
DEFAULT_MAX_CHILD_PROCESSES = 32
MAX_CHILD_PROCESSES_CAP = 128
DEFAULT_MAX_OPEN_FILES = 256
MAX_OPEN_FILES_CAP = 1024

DEFAULT_ABS_TOL = 1e-9
DEFAULT_REL_TOL = 1e-7

# Strictly allowlisted host environment variables forwarded to isolated workers.
# Secrets, DB URLs, service tokens, cloud credentials, and HTTP proxies are NEVER inherited.
_SAFE_HOST_ENV_KEYS = ("PATH", "LANG", "LC_ALL")

# When the gateway itself runs as uid=0 (e.g. research container image), drop the worker child
# to nobody:nogroup before unshare so the new user namespace never grants CAP_DAC_OVERRIDE
# over staged read-only inputs.
_UNPRIVILEGED_SANDBOX_UID = 65534
_UNPRIVILEGED_SANDBOX_GID = 65534


class SandboxUnavailableError(RuntimeError):
    """Raised when required OS sandbox isolation primitives are unavailable."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class SandboxLimits:
    cpu_seconds: int = DEFAULT_CPU_SECONDS
    wall_timeout_seconds: float = DEFAULT_WALL_TIMEOUT_SECONDS
    memory_mb: int = DEFAULT_MEMORY_MB
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    max_child_processes: int = DEFAULT_MAX_CHILD_PROCESSES
    max_open_files: int = DEFAULT_MAX_OPEN_FILES

    def bounded(self) -> "SandboxLimits":
        return SandboxLimits(
            cpu_seconds=max(1, min(int(self.cpu_seconds), MAX_CPU_SECONDS)),
            wall_timeout_seconds=max(0.5, min(float(self.wall_timeout_seconds), MAX_WALL_TIMEOUT_SECONDS)),
            memory_mb=max(MIN_MEMORY_MB, min(int(self.memory_mb), MAX_MEMORY_MB)),
            max_file_bytes=max(65_536, min(int(self.max_file_bytes), MAX_FILE_BYTES_CAP)),
            max_output_bytes=max(4_096, min(int(self.max_output_bytes), MAX_OUTPUT_BYTES_CAP)),
            max_child_processes=max(4, min(int(self.max_child_processes), MAX_CHILD_PROCESSES_CAP)),
            max_open_files=max(64, min(int(self.max_open_files), MAX_OPEN_FILES_CAP)),
        )

    def to_dict(self, *, input_mount_mode: Optional[str] = None) -> Dict[str, Any]:
        b = self.bounded()
        resolved_mode = (
            input_mount_mode
            if input_mount_mode is not None
            else _input_mount_mode_for_drop(_drop_to_unprivileged_if_root())
        )
        return {
            "cpu_seconds": b.cpu_seconds,
            "wall_timeout_seconds": b.wall_timeout_seconds,
            "memory_mb": b.memory_mb,
            "max_file_bytes": b.max_file_bytes,
            "max_output_bytes": b.max_output_bytes,
            "max_child_processes": b.max_child_processes,
            "max_open_files": b.max_open_files,
            "outbound_network": "default_denied_netns",
            "input_mount_mode": resolved_mode,
            "workspace_policy": "ephemeral_removed_in_finally",
        }


@dataclass(frozen=True)
class IsolationProbeResult:
    available: bool
    network_isolation: str
    rlimit_isolation: bool
    unshare_path: Optional[str]
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "network_isolation": self.network_isolation,
            "rlimit_isolation": self.rlimit_isolation,
            "unshare_path": self.unshare_path,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SandboxExecutionResult:
    outcome: str  # completed | failed | timeout | output_limit_exceeded | canceled
    exit_code: int
    stdout: str
    stderr: str
    stdout_bytes: int
    stderr_bytes: int
    duration_ms: int
    workspace_cleaned: bool
    isolation: Dict[str, Any]
    limits: Dict[str, Any]
    error_code: Optional[str] = None
    error_detail: Optional[str] = None


def _has_rlimits() -> bool:
    if _resource is None:
        return False
    required = ("setrlimit", "RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_FSIZE", "RLIMIT_NOFILE")
    return all(hasattr(_resource, name) for name in required)


def _drop_to_unprivileged_if_root() -> Optional[tuple[int, int]]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return (_UNPRIVILEGED_SANDBOX_UID, _UNPRIVILEGED_SANDBOX_GID)
    return None


def _input_mount_mode_for_drop(drop_ids: Optional[tuple[int, int]]) -> str:
    return "read_only_0440_dir_0550" if drop_ids is not None else "read_only_0400_dir_0500"


def _apply_privilege_drop(drop_ids: Optional[tuple[int, int]]) -> None:
    if drop_ids is None:
        return
    drop_uid, drop_gid = drop_ids
    os.setgroups([])
    os.setgid(drop_gid)
    os.setuid(drop_uid)


def _count_uid_processes(uid: Optional[int] = None) -> int:
    target_uid = os.getuid() if uid is None else int(uid)
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return 32
    count = 0
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid == target_uid:
                count += 1
        except OSError:
            continue
    return max(count, 1)


def probe_sandbox_isolation() -> IsolationProbeResult:
    """Probe whether kernel network-namespace + POSIX rlimit isolation is genuinely usable."""
    if os.getenv("RESEARCH_WORKER_GATEWAY_FORCE_ISOLATION_UNAVAILABLE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }:
        return IsolationProbeResult(
            available=False,
            network_isolation="unavailable",
            rlimit_isolation=_has_rlimits(),
            unshare_path=None,
            reason="isolation_disabled_by_operator_override",
        )

    if not _has_rlimits():
        return IsolationProbeResult(
            available=False,
            network_isolation="unavailable",
            rlimit_isolation=False,
            unshare_path=None,
            reason="posix_rlimits_unavailable",
        )

    configured_unshare = os.getenv("RESEARCH_WORKER_GATEWAY_UNSHARE_BIN", "").strip()
    unshare_path = configured_unshare or shutil.which("unshare")
    if not unshare_path or not os.path.isfile(unshare_path):
        return IsolationProbeResult(
            available=False,
            network_isolation="unavailable",
            rlimit_isolation=True,
            unshare_path=None,
            reason="unshare_binary_not_found",
        )

    drop_ids = _drop_to_unprivileged_if_root()
    try:
        probe = subprocess.run(
            [unshare_path, "--user", "--map-current-user", "--net", "true"],
            capture_output=True,
            text=True,
            timeout=5,
            preexec_fn=(lambda: _apply_privilege_drop(drop_ids)) if drop_ids is not None else None,
        )
    except Exception as exc:  # noqa: BLE001
        return IsolationProbeResult(
            available=False,
            network_isolation="unavailable",
            rlimit_isolation=True,
            unshare_path=unshare_path,
            reason=f"unshare_probe_exception:{type(exc).__name__}",
        )

    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip()[:160]
        return IsolationProbeResult(
            available=False,
            network_isolation="unavailable",
            rlimit_isolation=True,
            unshare_path=unshare_path,
            reason=f"unshare_netns_denied:{detail or f'rc={probe.returncode}'}",
        )

    return IsolationProbeResult(
        available=True,
        network_isolation="linux_unshare_unprivileged_user_netns",
        rlimit_isolation=True,
        unshare_path=unshare_path,
        reason="ok",
    )


def _apply_rlimits(limits: SandboxLimits, *, uid_proc_baseline: int) -> None:
    if _resource is None:
        return
    b = limits.bounded()

    def _clamp_set(limit_const: int, target: int) -> None:
        soft, hard = _resource.getrlimit(limit_const)
        if hard != _resource.RLIM_INFINITY:
            effective = min(target, hard)
            hard_next = min(effective, hard)
        else:
            effective = target
            hard_next = effective
        if soft != _resource.RLIM_INFINITY:
            effective = min(effective, soft)
        _resource.setrlimit(limit_const, (effective, hard_next))

    _clamp_set(_resource.RLIMIT_CPU, b.cpu_seconds)
    _clamp_set(_resource.RLIMIT_AS, b.memory_mb * 1024 * 1024)
    _clamp_set(_resource.RLIMIT_FSIZE, b.max_file_bytes)
    _clamp_set(_resource.RLIMIT_NOFILE, b.max_open_files)
    if hasattr(_resource, "RLIMIT_NPROC"):
        nproc_target = max(uid_proc_baseline + b.max_child_processes, uid_proc_baseline + 8)
        _clamp_set(_resource.RLIMIT_NPROC, nproc_target)


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


def _cleanup_workspace(workspace: Path) -> bool:
    if not workspace.exists():
        return True
    # Restore write permissions so read-only input directory/files can be removed cleanly.
    for root, dirs, files in os.walk(workspace, topdown=True):
        root_path = Path(root)
        try:
            os.chmod(root_path, 0o700)
        except OSError:
            pass
        for dname in dirs:
            try:
                os.chmod(root_path / dname, 0o700)
            except OSError:
                pass
        for fname in files:
            try:
                os.chmod(root_path / fname, 0o600)
            except OSError:
                pass
    shutil.rmtree(workspace, ignore_errors=False)
    return not workspace.exists()


def execute_isolated_worker(
    *,
    entrypoint: str | Path,
    repo_root: str | Path,
    job_id: str,
    input_payload: Mapping[str, Any],
    input_env_var: str = "STATSMODELS_DATASET_PATH",
    worker_env: Optional[Mapping[str, str]] = None,
    limits: Optional[SandboxLimits] = None,
    python_executable: Optional[str] = None,
    seed: int = 0,
    cancel_check: Optional[Callable[[], bool]] = None,
    extra_args: Sequence[str] = (),
) -> SandboxExecutionResult:
    """Execute one approved worker entrypoint inside a bounded, netns-isolated workspace.

    Fail-closed: raises ``SandboxUnavailableError`` if OS isolation is unavailable.
    Never inherits host secrets/tokens/DB credentials. Always deletes the ephemeral
    workspace in ``finally:``.
    """
    probe = probe_sandbox_isolation()
    if not probe.available or not probe.unshare_path:
        raise SandboxUnavailableError(
            "sandbox_isolation_unavailable",
            f"Required OS sandbox isolation is unavailable: {probe.reason}",
        )

    bounded_limits = (limits or SandboxLimits()).bounded()
    entrypoint_path = Path(entrypoint).resolve()
    repo_root_path = Path(repo_root).resolve()
    if not entrypoint_path.is_file():
        raise SandboxUnavailableError("worker_entrypoint_missing", f"Worker entrypoint not found: {entrypoint_path}")

    safe_job_prefix = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(job_id))[:48] or "job"
    workspace = Path(tempfile.mkdtemp(prefix=f"rwg-sbx-{safe_job_prefix}-"))
    workspace_cleaned = False
    started = time.monotonic()

    drop_ids = _drop_to_unprivileged_if_root()
    try:
        os.chmod(workspace, 0o700)
        inputs_dir = workspace / "inputs"
        tmp_dir = workspace / "tmp"
        inputs_dir.mkdir(mode=0o700)
        tmp_dir.mkdir(mode=0o700)

        input_file = inputs_dir / "dataset.json"
        input_bytes = json.dumps(dict(input_payload), sort_keys=True, ensure_ascii=False).encode("utf-8")
        if len(input_bytes) > bounded_limits.max_file_bytes:
            raise SandboxUnavailableError(
                "input_size_limit_exceeded",
                f"Input payload ({len(input_bytes)} bytes) exceeds max_file_bytes ({bounded_limits.max_file_bytes})",
            )
        input_file.write_bytes(input_bytes)
        if drop_ids is not None:
            drop_uid, drop_gid = drop_ids
            os.chown(workspace, 0, drop_gid)
            os.chmod(workspace, 0o750)
            os.chown(inputs_dir, 0, drop_gid)
            os.chown(input_file, 0, drop_gid)
            os.chmod(input_file, 0o440)
            os.chmod(inputs_dir, 0o550)
            os.chown(tmp_dir, drop_uid, drop_gid)
            os.chmod(tmp_dir, 0o700)
        else:
            os.chmod(input_file, 0o400)
            os.chmod(inputs_dir, 0o500)

        actual_file_mode = stat.S_IMODE(input_file.stat().st_mode)
        actual_dir_mode = stat.S_IMODE(inputs_dir.stat().st_mode)
        actual_input_mount_mode = f"read_only_{actual_file_mode:04o}_dir_{actual_dir_mode:04o}"

        # Secret-free allowlist environment only.
        env: Dict[str, str] = {}
        for key in _SAFE_HOST_ENV_KEYS:
            val = os.environ.get(key)
            if val is not None:
                env[key] = val
        env.update(
            {
                "HOME": str(tmp_dir),
                "TMPDIR": str(tmp_dir),
                "TEMP": str(tmp_dir),
                "TMP": str(tmp_dir),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONNOUSERSITE": "1",
                "PYTHONUNBUFFERED": "1",
                "PYTHONHASHSEED": str(int(seed)),
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "NUMEXPR_NUM_THREADS": "1",
                "PYTHONPATH": str(repo_root_path),
                input_env_var: str(input_file),
            }
        )
        if worker_env:
            for k, v in worker_env.items():
                env[str(k)] = str(v)

        py_exe = python_executable or sys.executable
        cmd = [
            probe.unshare_path,
            "--user",
            "--map-current-user",
            "--net",
            py_exe,
            str(entrypoint_path),
            *[str(a) for a in extra_args],
        ]
        uid_procs = _count_uid_processes(drop_ids[0] if drop_ids is not None else None)

        def _preexec() -> None:
            _apply_privilege_drop(drop_ids)
            _apply_rlimits(bounded_limits, uid_proc_baseline=uid_procs)

        proc = subprocess.Popen(
            cmd,
            cwd=str(tmp_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            preexec_fn=_preexec,
        )

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        total_bytes = 0
        outcome = "completed"
        error_code: Optional[str] = None
        error_detail: Optional[str] = None
        deadline = started + bounded_limits.wall_timeout_seconds

        sel = selectors.DefaultSelector()
        assert proc.stdout is not None and proc.stderr is not None
        os.set_blocking(proc.stdout.fileno(), False)
        os.set_blocking(proc.stderr.fileno(), False)
        sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
        sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")

        try:
            while sel.get_map():
                if cancel_check is not None and cancel_check():
                    _kill_process_group(proc)
                    outcome = "canceled"
                    error_code = "worker_canceled"
                    error_detail = "Isolated worker execution was canceled or revoked while running"
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _kill_process_group(proc)
                    outcome = "timeout"
                    error_code = "worker_timeout"
                    error_detail = f"Isolated worker exceeded wall_timeout_seconds={bounded_limits.wall_timeout_seconds}"
                    break

                events = sel.select(timeout=min(0.05, remaining))
                for key, _mask in events:
                    stream = key.fileobj
                    try:
                        chunk = os.read(stream.fileno(), 16_384)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        sel.unregister(stream)
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > bounded_limits.max_output_bytes:
                        _kill_process_group(proc)
                        outcome = "output_limit_exceeded"
                        error_code = "output_limit_exceeded"
                        error_detail = (
                            f"Isolated worker output exceeded max_output_bytes={bounded_limits.max_output_bytes}"
                        )
                        break
                    if key.data == "stdout":
                        stdout_chunks.append(chunk)
                    else:
                        stderr_chunks.append(chunk)

                if outcome != "completed":
                    break
        finally:
            sel.close()
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                proc.stderr.close()
            except OSError:
                pass

        if outcome == "completed":
            remaining = max(0.05, deadline - time.monotonic())
            try:
                exit_code = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                _kill_process_group(proc)
                outcome = "timeout"
                exit_code = -signal.SIGKILL
                error_code = "worker_timeout"
                error_detail = f"Isolated worker exceeded wall_timeout_seconds={bounded_limits.wall_timeout_seconds}"
            else:
                if exit_code != 0:
                    outcome = "failed"
                    error_code = "worker_execution_failed"
                    error_detail = f"Isolated worker exited with code {exit_code}"
        else:
            exit_code = proc.returncode if proc.returncode is not None else -signal.SIGKILL

        stdout_bytes_joined = b"".join(stdout_chunks)
        stderr_bytes_joined = b"".join(stderr_chunks)
        duration_ms = int((time.monotonic() - started) * 1000)
    finally:
        workspace_cleaned = _cleanup_workspace(workspace)

    return SandboxExecutionResult(
        outcome=outcome,
        exit_code=exit_code,
        stdout=stdout_bytes_joined.decode("utf-8", errors="replace"),
        stderr=stderr_bytes_joined.decode("utf-8", errors="replace"),
        stdout_bytes=len(stdout_bytes_joined),
        stderr_bytes=len(stderr_bytes_joined),
        duration_ms=duration_ms,
        workspace_cleaned=workspace_cleaned,
        isolation=probe.to_dict(),
        limits=bounded_limits.to_dict(input_mount_mode=actual_input_mount_mode),
        error_code=error_code,
        error_detail=error_detail,
    )


def compare_reproducible_results(
    first: Mapping[str, Any],
    second: Mapping[str, Any],
    *,
    abs_tol: float = DEFAULT_ABS_TOL,
    rel_tol: float = DEFAULT_REL_TOL,
) -> Dict[str, Any]:
    """Compare two independent worker outputs against prespecified tolerances."""
    mismatches: list[str] = []
    max_abs_diff = 0.0

    for label, payload in (("first", first), ("second", second)):
        if payload.get("real_backend") is not True or payload.get("stub") is not False:
            mismatches.append(f"{label}: non-real or stub backend output rejected")

    for pinned_field in ("backend", "analysis_path", "seed", "input_digest", "code_digest", "env_digest"):
        if first.get(pinned_field) != second.get(pinned_field):
            mismatches.append(
                f"{pinned_field} mismatch: {first.get(pinned_field)!r} != {second.get(pinned_field)!r}"
            )

    def _walk(a: Any, b: Any, path: str) -> None:
        nonlocal max_abs_diff
        if type(a) is bool or type(b) is bool:
            if a is not b:
                mismatches.append(f"{path}: bool mismatch {a!r} != {b!r}")
            return
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            fa, fb = float(a), float(b)
            if not (math.isfinite(fa) and math.isfinite(fb)):
                mismatches.append(f"{path}: non-finite number {a!r} vs {b!r}")
                return
            diff = abs(fa - fb)
            if diff > max_abs_diff:
                max_abs_diff = diff
            if not math.isclose(fa, fb, rel_tol=rel_tol, abs_tol=abs_tol):
                mismatches.append(f"{path}: numeric diff {diff} exceeds tol(abs={abs_tol}, rel={rel_tol})")
            return
        if isinstance(a, Mapping) and isinstance(b, Mapping):
            keys_a, keys_b = set(a.keys()), set(b.keys())
            if keys_a != keys_b:
                mismatches.append(f"{path}: key mismatch {sorted(keys_a)} != {sorted(keys_b)}")
                return
            for key in sorted(keys_a):
                _walk(a[key], b[key], f"{path}.{key}")
            return
        if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
            if len(a) != len(b):
                mismatches.append(f"{path}: length mismatch {len(a)} != {len(b)}")
                return
            for idx, (ia, ib) in enumerate(zip(a, b)):
                _walk(ia, ib, f"{path}[{idx}]")
            return
        if a != b:
            mismatches.append(f"{path}: value mismatch {a!r} != {b!r}")

    _walk(first.get("results_summary"), second.get("results_summary"), "results_summary")
    exact_digest_match = bool(
        first.get("result_digest") and first.get("result_digest") == second.get("result_digest")
    )
    return {
        "reproducible": len(mismatches) == 0,
        "exact_result_digest_match": exact_digest_match,
        "abs_tol": abs_tol,
        "rel_tol": rel_tol,
        "max_abs_diff": max_abs_diff,
        "mismatches": mismatches,
    }
