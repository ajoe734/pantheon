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
    environment (for example ``VIRTUAL_ENV`` or ``PATH``), or is an open file.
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
        for name in ("cmdline", "environ"):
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


def _newer_than(path: Path, cutoff: float) -> bool:
    """True once any entry under ``path`` (itself included) is newer than cutoff."""

    try:
        if os.lstat(path).st_mtime >= cutoff:
            return True
    except OSError:
        return False
    if not path.is_dir() or path.is_symlink():
        return False
    for current, dirs, files in os.walk(path, followlinks=False):
        for name in (*dirs, *files):
            try:
                if os.lstat(os.path.join(current, name)).st_mtime >= cutoff:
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
