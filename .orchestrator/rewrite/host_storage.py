"""Bounded host-storage maintenance for the development supervisor host.

Every directory the supervisor or its workers keep writing to needs a cap,
or one bad worktree (2026-12-10: 98 duplicate 358 MB archives in 3.5 hours)
fills the host disk and stalls the fleet.  This module owns the caps and the
free-space reading that the dispatch gate uses; it has no supervisor-state
dependencies so the sweeps can be tested on plain temporary directories.

Sweeps never follow symlinks, never remove a path a live process still uses
(cwd, argv, environment, or an open file), and stop after a bounded number of
removals per pass.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

GIB = 1024 ** 3
DEFAULT_MIN_ENTRY_AGE_SECONDS = 3600.0
PROTECTED_ARCHIVE_REASONS = frozenset({"recovery_uncommitted_wip_quarantine"})
ANTIGRAVITY_HISTORY_DIRS = ("conversations", "brain", "annotations", "log")
# Shared temp entries that belong to the desktop, a CLI daemon or an agent
# session rather than to a finished job, plus flock files (removing one while
# a process is about to lock it would let two holders in).
HOST_TEMP_KEEP_PREFIXES = (".", "codex-daemon-", "codex-bwrap-", "snap", "systemd-", "tmux-")
HOST_TEMP_KEEP_SUFFIXES = (".lock",)
# Well under watchdog heartbeat_stale_seconds (300): the sweep runs inside the
# supervisor cycle, so a large backlog is spread over several passes.
HOST_TEMP_PASS_SECONDS = 30.0


def host_storage_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    cleanup = config.get("worker_worktree_cleanup")
    cleanup = cleanup if isinstance(cleanup, Mapping) else {}
    dispatcher = config.get("ready_dispatcher")
    dispatcher = dispatcher if isinstance(dispatcher, Mapping) else {}

    def number(source: Mapping[str, Any], key: str, default: float) -> float:
        try:
            return max(0.0, float(source.get(key, default) or 0))
        except (TypeError, ValueError):
            return default

    # Every cap defaults to 0 (disabled): these paths are real host
    # directories, so only the host Supervisor config (.orchestrator/config.json
    # rendered into the live config) opts in, and tests never sweep them.
    return {
        "min_free_gb": number(dispatcher, "min_host_disk_free_gb", 0.0),
        "archive_retention_days": number(cleanup, "archive_retention_days", 0.0),
        "archive_max_total_gb": number(cleanup, "archive_max_total_gb", 0.0),
        "worker_temp_idle_hours": number(cleanup, "worker_temp_idle_hours", 0.0),
        "host_temp_idle_hours": number(cleanup, "host_temp_idle_hours", 0.0),
        "antigravity_cli_retention_days": number(cleanup, "antigravity_cli_retention_days", 0.0),
        "max_deletions_per_pass": int(number(cleanup, "host_storage_max_deletions_per_pass", 2000)),
    }


def free_bytes(paths: Iterable[Path]) -> tuple[int, str] | None:
    """Smallest free space (bytes available to this user) across ``paths``."""

    lowest: tuple[int, str] | None = None
    for raw in paths:
        path = Path(raw)
        while not path.exists() and path != path.parent:
            path = path.parent
        try:
            info = os.statvfs(path)
        except OSError:
            continue
        available = int(info.f_bavail) * int(info.f_frsize)
        if lowest is None or available < lowest[0]:
            lowest = (available, str(path))
    return lowest


def next_low_state(*, was_low: bool, free: int, min_free_gb: float) -> bool:
    """Low below the floor; recover only above floor plus a margin (no flapping)."""

    if min_free_gb <= 0:
        return False
    floor = min_free_gb * GIB
    if was_low:
        return free < floor + max(GIB, 0.05 * floor)
    return free < floor


_PATH_TOKEN = r"[^\s:=\"',;]*"


def live_path_references(roots: Iterable[Path], *, proc_root: Path = Path("/proc")) -> set[Path]:
    """Paths strictly under ``roots`` that a live process uses.

    A path counts when it is a process cwd, appears in its argv or
    environment (for example ``VIRTUAL_ENV`` or ``PATH``), is an open file, or
    is bind-mounted into its mount namespace.  The last one is the only trace a
    running container leaves: its environ and fds belong to root.
    A reference to a root itself (a supervisor exporting the root) does not
    pin anything under it.
    """

    root_strings = sorted({str(Path(root)) for root in roots if str(root)}, key=len, reverse=True)
    if not root_strings:
        return set()
    pattern = re.compile("|".join(re.escape(root) + "/" + _PATH_TOKEN for root in root_strings))
    found: set[str] = set()
    try:
        processes = [entry for entry in proc_root.iterdir() if entry.name.isdigit()]
    except OSError:
        return set()
    self_pid = str(os.getpid())
    for process in processes:
        if process.name == self_pid:
            continue
        for name in ("cmdline", "environ", "mountinfo"):
            try:
                text = (process / name).read_bytes().replace(b"\0", b"\n").decode("utf-8", "ignore")
            except OSError:
                continue
            found.update(match.group(0) for match in pattern.finditer(text))
        links = [process / "cwd"]
        try:
            links.extend((process / "fd").iterdir())
        except OSError:
            pass
        for link in links:
            try:
                target = os.readlink(link)
            except OSError:
                continue
            if any(target.startswith(root + "/") for root in root_strings):
                found.add(target)
    return {Path(value.rstrip("/")) for value in found if value.rstrip("/")}


def path_in_use(path: Path, references: set[Path]) -> bool:
    return any(ref == path or path in ref.parents for ref in references)


def _newer_than(path: Path, cutoff: float, *, use_ctime: bool = False) -> bool:
    """True once any entry under ``path`` (itself included) is newer than cutoff.

    ``use_ctime`` also counts the change time: an unpacked archive or an
    installed package keeps old mtimes although it was written just now.
    """

    def stamp(info: os.stat_result) -> float:
        return max(info.st_mtime, info.st_ctime) if use_ctime else info.st_mtime

    try:
        if stamp(os.lstat(path)) >= cutoff:
            return True
    except OSError:
        return False
    if not path.is_dir() or path.is_symlink():
        return False
    for current, dirs, files in os.walk(path, followlinks=False):
        for name in (*dirs, *files):
            try:
                if stamp(os.lstat(os.path.join(current, name))) >= cutoff:
                    return True
            except OSError:
                continue
    return False


def tree_bytes(path: Path) -> int:
    try:
        info = os.lstat(path)
    except OSError:
        return 0
    if not stat.S_ISDIR(info.st_mode):
        return info.st_size if stat.S_ISREG(info.st_mode) else 0
    total = 0
    for current, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                entry = os.lstat(os.path.join(current, name))
            except OSError:
                continue
            if stat.S_ISREG(entry.st_mode):
                total += entry.st_size
    return total


def _remove(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return not os.path.lexists(path)


def _archive_reason(archive_dir: Path) -> str | None:
    try:
        manifest = json.loads((archive_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    reason = manifest.get("reason") if isinstance(manifest, Mapping) else None
    return str(reason) if reason else None


def sweep_worktree_archives(
    archive_root: Path,
    *,
    retention_seconds: float,
    max_total_bytes: int,
    now: float | None = None,
    min_age_seconds: float = DEFAULT_MIN_ENTRY_AGE_SECONDS,
    max_deletions: int = 2000,
) -> dict[str, Any]:
    """Expire disposal archives, oldest first, by age and by total size.

    Recovery quarantine archives back a canonical recovery receipt and are
    never removed here.  An archive younger than ``min_age_seconds`` may still
    be in the middle of being written and is kept even over the size cap.
    """

    now = time.time() if now is None else now
    summary: dict[str, Any] = {"removed": [], "freed_bytes": 0, "kept_bytes": 0}
    root = Path(archive_root)
    if root.is_symlink() or not root.is_dir():
        return summary
    candidates: list[tuple[float, int, Path]] = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return summary
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            mtime = entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        path = Path(entry.path)
        if _archive_reason(path) in PROTECTED_ARCHIVE_REASONS:
            continue
        candidates.append((mtime, tree_bytes(path), path))
    candidates.sort(key=lambda item: item[0])
    total = sum(size for _mtime, size, _path in candidates)
    for mtime, size, path in candidates:
        if len(summary["removed"]) >= max_deletions:
            break
        age = now - mtime
        expired = retention_seconds > 0 and age >= retention_seconds
        over_cap = max_total_bytes > 0 and total > max_total_bytes
        if not (expired or over_cap) or age < min_age_seconds:
            continue
        if _remove(path):
            summary["removed"].append(path.name)
            summary["freed_bytes"] += size
            total -= size
    summary["kept_bytes"] = total
    return summary


def sweep_idle_entries(
    directory: Path,
    *,
    idle_seconds: float,
    references: set[Path],
    now: float | None = None,
    skip_name: Callable[[str], bool] | None = None,
    max_deletions: int = 2000,
) -> dict[str, Any]:
    """Remove direct children of ``directory`` idle for ``idle_seconds``.

    A child is idle when nothing under it changed within the window and no
    live process references it.  ``skip_name`` keeps entries another sweep
    owns (for example per-run worker temp dirs).
    """

    now = time.time() if now is None else now
    summary: dict[str, Any] = {"removed": [], "freed_bytes": 0}
    base = Path(directory)
    if idle_seconds <= 0 or base.is_symlink() or not base.is_dir():
        return summary
    try:
        entries = sorted(os.scandir(base), key=lambda entry: entry.name)
    except OSError:
        return summary
    cutoff = now - idle_seconds
    for entry in entries:
        if len(summary["removed"]) >= max_deletions:
            break
        if skip_name is not None and skip_name(entry.name):
            continue
        path = Path(entry.path)
        if path_in_use(path, references) or _newer_than(path, cutoff):
            continue
        size = tree_bytes(path)
        if _remove(path):
            summary["removed"].append(entry.name)
            summary["freed_bytes"] += size
    return summary


def _remove_disposable(path: Path) -> bool:
    """Remove as much of ``path`` as this user can; True when nothing is left.

    Read-only directories are made writable once.  Files another uid wrote
    (a container running as root) stay, and the caller reports the entry.
    """

    def retry(function: Callable[[str], Any], target: str, _error: Any) -> None:
        try:
            os.chmod(os.path.dirname(target), 0o700)
            if os.path.isdir(target) and not os.path.islink(target):
                os.chmod(target, 0o700)
            function(target)
        except OSError:
            pass

    if path.is_symlink() or not path.is_dir():
        return _remove(path)
    shutil.rmtree(path, onerror=retry)
    return not os.path.lexists(path)


def _holds_linked_worktree(path: Path) -> bool:
    """True when ``path`` or a direct child is a registered git worktree."""

    if path.is_symlink() or not path.is_dir():
        return False
    try:
        children = [Path(entry.path) for entry in os.scandir(path) if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return False
    return any((candidate / ".git").is_file() for candidate in (path, *children))


def sweep_host_temp(
    directory: Path,
    *,
    idle_seconds: float,
    references: set[Path],
    protected: Iterable[Path] = (),
    now: float | None = None,
    max_deletions: int = 2000,
    max_seconds: float = HOST_TEMP_PASS_SECONDS,
) -> dict[str, Any]:
    """Remove this user's idle one-off entries from the shared temp directory.

    Workers are given a private TMPDIR that is deleted with the run, but task
    commands also write repository copies and venvs straight to ``/tmp``.
    ``protected`` paths and whatever contains them belong to another sweep.
    Sockets, devices, other users' entries, agent session scratchpads and
    registered git worktrees (they can hold uncommitted work and need
    ``git worktree remove``) are kept.
    """

    now = time.time() if now is None else now
    summary: dict[str, Any] = {"removed": [], "failed": [], "linked_worktrees": [], "freed_bytes": 0}
    base = Path(directory)
    if idle_seconds <= 0 or base.is_symlink() or not base.is_dir():
        return summary
    uid = os.getuid()
    owned: list[tuple[float, str]] = []
    try:
        entries = list(os.scandir(base))
    except OSError:
        return summary
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        kind = info.st_mode
        if info.st_uid != uid or not (stat.S_ISDIR(kind) or stat.S_ISREG(kind) or stat.S_ISLNK(kind)):
            continue
        if entry.name == f"claude-{uid}" or entry.name.startswith(HOST_TEMP_KEEP_PREFIXES):
            continue
        if entry.name.endswith(HOST_TEMP_KEEP_SUFFIXES):
            continue
        owned.append((info.st_mtime, entry.name))
    cutoff = now - idle_seconds
    kept_roots = {Path(item) for item in protected}
    deadline = time.monotonic() + max_seconds
    for _mtime, name in sorted(owned):
        if len(summary["removed"]) >= max_deletions or time.monotonic() >= deadline:
            break
        path = base / name
        if path_in_use(path, kept_roots) or path_in_use(path, references):
            continue
        if _newer_than(path, cutoff, use_ctime=True):
            continue
        if _holds_linked_worktree(path):
            summary["linked_worktrees"].append(name)
            continue
        size = tree_bytes(path)
        if _remove_disposable(path):
            summary["removed"].append(name)
            summary["freed_bytes"] += size
        else:
            summary["failed"].append(name)
            summary["freed_bytes"] += max(0, size - tree_bytes(path))
    return summary


def sweep_antigravity_cli_history(
    cli_root: Path,
    *,
    retention_seconds: float,
    references: set[Path],
    now: float | None = None,
    max_deletions: int = 2000,
) -> dict[str, Any]:
    """Expire old Antigravity CLI conversations, brain dirs, annotations, logs.

    Pantheon runs Antigravity one-shot (``agy --prompt``) and never resumes a
    conversation, so history older than the retention window is not read by
    any worker.  Credentials, settings, and the CLI install are untouched.
    """

    summary: dict[str, Any] = {"removed": 0, "freed_bytes": 0}
    root = Path(cli_root)
    if retention_seconds <= 0 or root.is_symlink() or not root.is_dir():
        return summary
    for name in ANTIGRAVITY_HISTORY_DIRS:
        remaining = max_deletions - summary["removed"]
        if remaining <= 0:
            break
        result = sweep_idle_entries(
            root / name,
            idle_seconds=retention_seconds,
            references=references,
            now=now,
            max_deletions=remaining,
        )
        summary["removed"] += len(result["removed"])
        summary["freed_bytes"] += result["freed_bytes"]
    return summary
