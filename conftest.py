"""Root pytest harness for full-suite collection.

Pantheon services intentionally keep small service-local modules named
``main.py``, ``adapter.py``, ``models.py``, and similar.  A root pytest run must
not let one service's top-level imports leak into another service's tests.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parent
SERVICES_DIR = ROOT / "services"
SCRIPTS_DIR = ROOT / "scripts"
TESTS_DIR = ROOT / "tests"
# A worker shell and a task worktree inherit the provisioned live task-state
# journal binding. A test run must never reach it: an inherited event log turns
# any fixture board into a real authoritative commit.
TASK_STATE_STORE_ENV_VARS = (
    "PANTHEON_TASK_STATE_STORE_MODE",
    "PANTHEON_TASK_STATE_EVENT_LOG",
)
_STABLE_REPO_PACKAGES = {"integrations", "scripts", "services"}
_TRANSIENT_MODULES_BY_PATH: dict[Path, dict[str, ModuleType]] = {}


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _module_file(module: ModuleType) -> Path | None:
    filename = getattr(module, "__file__", None)
    if not filename:
        return None
    try:
        return Path(filename).resolve()
    except OSError:
        return None


_SEP = os.sep
_SERVICES_STR = str(SERVICES_DIR)
_SCRIPTS_STR = str(SCRIPTS_DIR)
_TESTS_STR = str(TESTS_DIR)


def _under(path: str, root: str) -> bool:
    # Plain string containment on already-resolved paths; equivalent to
    # Path.is_relative_to without per-module Path object construction.
    return path == root or path.startswith(root + _SEP)


def _module_realpath(module: ModuleType) -> str | None:
    """Resolve a module file freshly (symlinks included) as a string.

    Deliberately uncached so mutated ``__file__`` values and changed symlinks
    are always classified from their current identity.
    """

    filename = getattr(module, "__file__", None)
    if not filename:
        return None
    try:
        # Same resolution semantics as _module_file (Path.resolve, including its
        # RuntimeError on symlink loops); only the containment test is string-based.
        return str(Path(filename).resolve())
    except OSError:
        return None


def _scan_realpath(module: ModuleType, parents: dict[str, str]) -> str | None:
    """``_module_realpath`` within one scan, resolving each parent directory once.

    ``parents`` belongs to a single scan and is dropped with it. Anything that
    is not a plain file under a resolvable parent (file symlink, ``.``/``..``
    tail, bare name, NUL byte, non-``str``) takes ``_module_realpath``.
    """

    filename = getattr(module, "__file__", None)
    if isinstance(filename, str) and "\0" not in filename:
        head, tail = os.path.split(filename)
        if head and tail not in ("", ".", ".."):
            base = parents.get(head)
            if base is None:
                try:
                    base = parents[head] = str(Path(head).resolve())
                except (OSError, RuntimeError):
                    # Let the full resolution report it, with its own message.
                    return _module_realpath(module)
            path = os.path.join(base, tail)
            # Tested on the resolved parent: "missing/../link" reaches a link
            # that the unresolved text does not.
            if not os.path.islink(path):
                return path
    return _module_realpath(module)


def _is_transient_local_module(
    name: str, module: ModuleType, parents: dict[str, str] | None = None
) -> bool:
    root_name = name.partition(".")[0]
    path = _module_realpath(module) if parents is None else _scan_realpath(module, parents)
    if path is None:
        return False

    local = (
        _under(path, _SERVICES_STR)
        or _under(path, _SCRIPTS_STR)
        or _under(path, _TESTS_STR)
    )

    if root_name in _STABLE_REPO_PACKAGES:
        # A stable package name is only genuinely stable when it actually
        # resolves under its canonical repo-root package directory. A stray
        # module cached under a stable name but resolved from a service-local
        # or test-local directory (for example a wrong-sys.path collision
        # between the root ``integrations`` package and a same-named
        # service-local subpackage) is a poisoned cache entry, not a stable
        # package: treat it as transient so it gets cleared and re-resolved.
        if _under(path, str(ROOT / root_name)):
            return False
        return local

    return local


def _clear_transient_local_modules() -> None:
    parents: dict[str, str] = {}
    for name, module in list(sys.modules.items()):
        if module is not None and _is_transient_local_module(name, module, parents):
            del sys.modules[name]


def _remove_service_import_roots() -> None:
    retained: list[str] = []
    for entry in sys.path:
        if not entry:
            retained.append(entry)
            continue
        try:
            path = Path(entry).resolve()
        except OSError:
            retained.append(entry)
            continue
        if path == ROOT:
            retained.append(entry)
            continue
        if (
            _is_relative_to(path, SERVICES_DIR)
            or _is_relative_to(path, SCRIPTS_DIR)
            or _is_relative_to(path, TESTS_DIR)
        ):
            continue
        retained.append(entry)
    sys.path[:] = retained


def _import_roots_for(module_path: Path) -> list[Path]:
    path = module_path.resolve()
    roots: list[Path] = []

    # 1. Test directory first
    test_dir = path.parent
    roots.append(test_dir)

    # 2. Repository root before service-local root
    roots.append(ROOT)

    # 3. Service-local root
    if _is_relative_to(path, SCRIPTS_DIR):
        roots.append(SCRIPTS_DIR)
    elif _is_relative_to(path, SERVICES_DIR):
        if path.parent.name == "tests":
            roots.append(path.parent.parent)
        else:
            roots.append(path.parent)

    unique_roots: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        text = str(root)
        if text not in seen:
            seen.add(text)
            unique_roots.append(root)
    return unique_roots


def _activate_import_roots(module_path: Path) -> None:
    _remove_service_import_roots()
    for root in reversed(_import_roots_for(module_path)):
        text = str(root)
        if text in sys.path:
            sys.path.remove(text)
        sys.path.insert(0, text)


def _record_transient_modules(module_path: Path) -> None:
    _TRANSIENT_MODULES_BY_PATH[module_path.resolve()] = {
        name: module
        for name, module in sys.modules.items()
        if module is not None and _is_transient_local_module(name, module)
    }


def _restore_transient_modules(module_path: Path) -> None:
    for name, module in _TRANSIENT_MODULES_BY_PATH.get(module_path.resolve(), {}).items():
        sys.modules[name] = module


class IsolatedServiceModule(pytest.Module):
    def _getobj(self):  # noqa: ANN001
        module_path = Path(self.path)
        _clear_transient_local_modules()
        _activate_import_roots(module_path)
        module = super()._getobj()
        _record_transient_modules(module_path)
        return module


def pytest_pycollect_makemodule(module_path: Path, parent):  # noqa: ANN001
    return IsolatedServiceModule.from_parent(parent, path=module_path)


def scrub_inherited_task_state_env() -> list[str]:
    """Drop any inherited live task-state journal binding from this process."""

    return [name for name in TASK_STATE_STORE_ENV_VARS if os.environ.pop(name, None) is not None]


def pytest_configure(config):  # noqa: ANN001
    scrub_inherited_task_state_env()


def pytest_runtest_setup(item):  # noqa: ANN001
    scrub_inherited_task_state_env()
    module_path = Path(item.path)
    _clear_transient_local_modules()
    _activate_import_roots(module_path)
    _restore_transient_modules(module_path)

