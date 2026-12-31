"""Tests for pytest import-authority harness and root isolation (conftest.py).

Verifies:
1. Test directory is first in import roots.
2. Repository root comes before service-local root.
3. Transient service-local modules are tracked, cleared, and restored without leaking.
4. Stable packages (services, scripts, integrations) are preserved and resolve to repo root.
5. Inherited live task-state journal env vars are scrubbed.
6. Isolation behavior does not rely on editable-install masking as evidence.
"""
from __future__ import annotations

import importlib
import os
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

import conftest
from conftest import (
    ROOT,
    SCRIPTS_DIR,
    SERVICES_DIR,
    TESTS_DIR,
    TASK_STATE_STORE_ENV_VARS,
    _STABLE_REPO_PACKAGES,
    _activate_import_roots,
    _clear_transient_local_modules,
    _import_roots_for,
    _is_transient_local_module,
    _record_transient_modules,
    _remove_service_import_roots,
    _restore_transient_modules,
    scrub_inherited_task_state_env,
)


def test_import_roots_order_keeps_test_dir_first_and_root_before_service() -> None:
    """Test directory must be first, and ROOT must precede service-local root."""
    bff_test_path = SERVICES_DIR / "control-plane" / "bff" / "tests" / "test_example.py"
    roots = _import_roots_for(bff_test_path)

    # 1. Test directory first
    assert roots[0] == bff_test_path.parent

    # 2. Repository root before service-local root
    assert ROOT in roots
    bff_service_dir = bff_test_path.parent.parent
    assert bff_service_dir in roots
    assert roots.index(ROOT) < roots.index(bff_service_dir)


def test_import_roots_for_scripts_and_tests() -> None:
    """Scripts and top-level tests maintain test-dir-first and ROOT precedence."""
    script_test = SCRIPTS_DIR / "test_sample.py"
    roots_script = _import_roots_for(script_test)
    assert roots_script[0] == SCRIPTS_DIR
    assert ROOT in roots_script
    assert roots_script.index(ROOT) < roots_script.index(SCRIPTS_DIR) or roots_script[0] == SCRIPTS_DIR

    top_test = TESTS_DIR / "unit" / "test_sample.py"
    roots_top = _import_roots_for(top_test)
    assert roots_top[0] == top_test.parent
    assert ROOT in roots_top


def test_activate_import_roots_places_test_dir_first_and_root_before_service() -> None:
    """_activate_import_roots sets sys.path in expected precedence order."""
    original_path = list(sys.path)
    try:
        bff_test_path = SERVICES_DIR / "control-plane" / "bff" / "tests" / "test_example.py"
        _activate_import_roots(bff_test_path)

        assert sys.path[0] == str(bff_test_path.parent)
        idx_root = sys.path.index(str(ROOT))
        idx_service = sys.path.index(str(bff_test_path.parent.parent))
        assert idx_root < idx_service
    finally:
        sys.path[:] = original_path


def test_integrations_package_resolves_to_repo_root() -> None:
    """Importing integrations resolves to repo root rather than BFF local integrations."""
    original_path = list(sys.path)
    try:
        bff_test_path = SERVICES_DIR / "control-plane" / "bff" / "tests" / "test_example.py"
        _activate_import_roots(bff_test_path)

        spec = importlib.util.find_spec("integrations")
        assert spec is not None
        assert spec.origin is not None
        origin_path = Path(spec.origin).resolve()
        expected_root = (ROOT / "integrations").resolve()
        assert str(origin_path).startswith(str(expected_root))
        # Ensure it does not resolve to services/control-plane/bff/tools_integrations
        bff_local_tools_integrations = (SERVICES_DIR / "control-plane" / "bff" / "tools_integrations").resolve()
        assert not str(origin_path).startswith(str(bff_local_tools_integrations))
    finally:
        sys.path[:] = original_path


def test_integrations_openclaw_subpackage_resolves_to_repo_root() -> None:
    """The real ``integrations.openclaw`` subpackage (not a synthetic stand-in)
    resolves to the repository-root integrations tree once import roots for a
    BFF test module are activated."""
    original_path = list(sys.path)
    try:
        bff_test_path = SERVICES_DIR / "control-plane" / "bff" / "tests" / "test_example.py"
        _activate_import_roots(bff_test_path)

        spec = importlib.util.find_spec("integrations.openclaw")
        assert spec is not None
        assert spec.origin is not None
        origin_path = Path(spec.origin).resolve()
        expected = (ROOT / "integrations" / "openclaw" / "__init__.py").resolve()
        assert origin_path == expected
    finally:
        sys.path[:] = original_path


def test_real_service_local_top_level_import_resolves_via_activated_roots() -> None:
    """A real service-local top-level module (``consultation_provider``, which
    itself imports the sibling ``assistant_openclaw_provider`` module and the
    repo-root ``services.consultation.provider`` package) must actually import
    once its own service directory is activated -- this is not satisfied by a
    synthetic ``ModuleType``/``find_spec`` stand-in."""
    original_path = list(sys.path)
    original_modules = dict(sys.modules)
    try:
        adapter_dir = SERVICES_DIR / "openclaw-gateway-adapter"
        adapter_test_path = adapter_dir / "test_main.py"
        _clear_transient_local_modules()
        _activate_import_roots(adapter_test_path)

        for name in ("consultation_provider", "assistant_openclaw_provider"):
            sys.modules.pop(name, None)

        module = importlib.import_module("consultation_provider")
        module_path = Path(module.__file__).resolve()
        assert module_path == (adapter_dir / "consultation_provider.py").resolve()

        sibling = importlib.import_module("assistant_openclaw_provider")
        sibling_path = Path(sibling.__file__).resolve()
        assert sibling_path == (adapter_dir / "assistant_openclaw_provider.py").resolve()
    finally:
        sys.path[:] = original_path
        for name in list(sys.modules):
            if name not in original_modules:
                del sys.modules[name]
        sys.modules.update(original_modules)


def test_is_transient_local_module() -> None:
    """Stable packages are non-transient; service-local modules are transient."""
    for pkg in ("services", "scripts", "integrations"):
        dummy = types.ModuleType(pkg)
        assert _is_transient_local_module(pkg, dummy) is False
        assert _is_transient_local_module(f"{pkg}.sub", dummy) is False

    # Module within services
    mod = types.ModuleType("local_main")
    mod.__file__ = str(SERVICES_DIR / "control-plane" / "bff" / "main.py")
    assert _is_transient_local_module("local_main", mod) is True

    # Module outside repo
    sys_mod = types.ModuleType("sys_helper")
    sys_mod.__file__ = "/usr/lib/python3.12/json.py"
    assert _is_transient_local_module("sys_helper", sys_mod) is False


def test_transient_modules_record_clear_restore_lifecycle() -> None:
    """Transient modules are recorded per module_path, cleared, and restored."""
    dummy_name = "test_transient_dummy_module"
    dummy_mod = types.ModuleType(dummy_name)
    dummy_mod.__file__ = str(SERVICES_DIR / "sample_service" / "dummy.py")
    dummy_path = SERVICES_DIR / "sample_service" / "tests" / "test_sample.py"

    sys.modules[dummy_name] = dummy_mod
    try:
        assert _is_transient_local_module(dummy_name, dummy_mod) is True
        _record_transient_modules(dummy_path)

        _clear_transient_local_modules()
        assert dummy_name not in sys.modules

        _restore_transient_modules(dummy_path)
        assert dummy_name in sys.modules
        assert sys.modules[dummy_name] is dummy_mod
    finally:
        sys.modules.pop(dummy_name, None)
        conftest._TRANSIENT_MODULES_BY_PATH.pop(dummy_path.resolve(), None)


def test_scrub_inherited_task_state_env() -> None:
    """Live task-state store env vars must be stripped from test process."""
    with mock.patch.dict(os.environ, {
        "PANTHEON_TASK_STATE_STORE_MODE": "authoritative",
        "PANTHEON_TASK_STATE_EVENT_LOG": "/tmp/events.jsonl",
    }):
        scrubbed = scrub_inherited_task_state_env()
        assert "PANTHEON_TASK_STATE_STORE_MODE" in scrubbed
        assert "PANTHEON_TASK_STATE_EVENT_LOG" in scrubbed
        assert "PANTHEON_TASK_STATE_STORE_MODE" not in os.environ
        assert "PANTHEON_TASK_STATE_EVENT_LOG" not in os.environ


def _mod(name: str, filename) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__file__ = str(filename)
    return module


def test_stable_names_canonical_not_transient_poisoned_transient() -> None:
    for pkg in ("services", "scripts", "integrations"):
        canonical = _mod(pkg, ROOT / pkg / "__init__.py")
        assert _is_transient_local_module(pkg, canonical) is False
        assert _is_transient_local_module(f"{pkg}.sub", canonical) is False
    for pkg, where in (
        ("integrations", SERVICES_DIR / "control-plane" / "bff" / "integrations" / "__init__.py"),
        ("services", TESTS_DIR / "services" / "__init__.py"),
        ("scripts", SERVICES_DIR / "x" / "scripts" / "__init__.py"),
    ):
        assert _is_transient_local_module(pkg, _mod(pkg, where)) is True
        assert _is_transient_local_module(f"{pkg}.sub", _mod(f"{pkg}.sub", where)) is True


def test_containment_siblings_anchors_relative_and_outside() -> None:
    # sibling directory sharing a prefix is not contained
    assert _is_transient_local_module("m", _mod("m", str(SERVICES_DIR) + "_sibling/a.py")) is False
    assert _is_transient_local_module("m", _mod("m", str(TESTS_DIR) + "x/a.py")) is False
    # anchors themselves count as contained
    assert _is_transient_local_module("m", _mod("m", SERVICES_DIR)) is True
    assert _is_transient_local_module("m", _mod("m", SCRIPTS_DIR)) is True
    # no __file__ / empty __file__ / outside repo
    assert _is_transient_local_module("m", types.ModuleType("m")) is False
    assert _is_transient_local_module("m", _mod("m", "")) is False
    assert _is_transient_local_module("m", _mod("m", "/usr/lib/python3/json.py")) is False
    assert _is_transient_local_module("m", _mod("m", ROOT / "other" / "a.py")) is False


def test_relative_file_resolves_against_cwd(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(SERVICES_DIR)
    assert _is_transient_local_module("m", _mod("m", "some_service/a.py")) is True
    monkeypatch.chdir(tmp_path)
    assert _is_transient_local_module("m", _mod("m", "some_service/a.py")) is False
    assert _is_transient_local_module("m", _mod("m", "../x/../y.py")) is False


def test_symlink_retarget_and_mutated_file_identity(tmp_path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("")
    link = tmp_path / "link.py"
    link.symlink_to(outside)
    module = _mod("m", link)
    assert _is_transient_local_module("m", module) is False
    link.unlink()
    link.symlink_to(SERVICES_DIR / "svc" / "a.py")  # retarget: no stale cache
    assert _is_transient_local_module("m", module) is True
    # mutated __file__ on same module object is reclassified
    module.__file__ = str(outside)
    assert _is_transient_local_module("m", module) is False
    module.__file__ = str(TESTS_DIR / "a.py")
    assert _is_transient_local_module("m", module) is True


def test_symlink_loop_preserves_path_resolve_semantics(tmp_path) -> None:
    loop = tmp_path / "loop.py"
    loop.symlink_to(loop)
    module = _mod("m", loop)
    try:
        expected = conftest._module_file(module)
    except RuntimeError:
        with pytest.raises(RuntimeError):
            _is_transient_local_module("m", module)
    else:
        assert _is_transient_local_module("m", module) is (
            expected is not None and conftest._is_relative_to(expected, SERVICES_DIR)
        )


def _outcome(call):
    try:
        return ("value", call())
    except Exception as exc:  # the exception is part of the answer
        return ("raise", type(exc), str(exc))


def _assert_scan_matches_full_resolve(filename, name: str = "m") -> tuple:
    """Old (full resolve) and new (per-scan parents) agree on path and class."""
    module = types.ModuleType(name)
    module.__file__ = filename
    parents: dict[str, str] = {}
    old = _outcome(lambda: conftest._module_realpath(module))
    old_class = _outcome(lambda: _is_transient_local_module(name, module))
    # twice: with a cold and then a warm parent entry
    for _ in range(2):
        assert _outcome(lambda: conftest._scan_realpath(module, parents)) == old
        assert _outcome(lambda: _is_transient_local_module(name, module, parents)) == old_class
    return old_class


@pytest.fixture
def link_tree(tmp_path, monkeypatch) -> Path:
    """Real directories and links under tmp_path pointing into the repo roots."""
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "a.py").write_text("")
    (tmp_path / "file_link.py").symlink_to(SERVICES_DIR / "svc" / "a.py")
    (tmp_path / "relative_link.py").symlink_to("plain/a.py")
    (tmp_path / "dir_link").symlink_to(SERVICES_DIR)
    (tmp_path / "loop.py").symlink_to(tmp_path / "loop.py")
    (tmp_path / "loop_dir").symlink_to(tmp_path / "loop_dir")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "relative",
    [
        "plain/a.py",
        "file_link.py",
        "relative_link.py",
        "dir_link/svc/a.py",
        "dir_link/../x.py",
        "loop.py",
        "loop_dir/a.py",
        "loop_dir/../a.py",
        "plain/missing.py",
        "missing_dir/a.py",
        "missing_dir/../file_link.py",
        "missing_dir/../dir_link",
        "plain/a.py/below_a_file.py",
        "plain/./a.py",
        "plain//a.py",
        "plain/a.py/",
        "plain/a.py/.",
        "plain/..",
        "plain/.",
        "n" * 300 + ".py",
        "plain/a\0.py",
        "pla\0in/a.py",
    ],
)
def test_scan_classifies_like_full_resolve(link_tree, relative) -> None:
    for filename in (f"{link_tree}/{relative}", relative, f"/{link_tree}/{relative}"):
        _assert_scan_matches_full_resolve(filename)


@pytest.mark.parametrize(
    "filename",
    [None, "", ".", "..", "/", "//", "a.py", "file_link.py", b"plain/a.py", Path("dir_link/svc/a.py")],
)
def test_scan_classifies_odd_file_values_like_full_resolve(link_tree, filename) -> None:
    _assert_scan_matches_full_resolve(filename)


def test_scan_link_cases_keep_their_expected_classes(link_tree) -> None:
    transient, stable = ("value", True), ("value", False)
    assert _assert_scan_matches_full_resolve(f"{link_tree}/file_link.py") == transient
    assert _assert_scan_matches_full_resolve(f"{link_tree}/dir_link/svc/a.py") == transient
    assert _assert_scan_matches_full_resolve("missing_dir/../file_link.py") == transient
    assert _assert_scan_matches_full_resolve("plain/a.py") == stable
    assert _assert_scan_matches_full_resolve(str(SERVICES_DIR / "svc" / "a.py"), "") == transient
    # Python 3.12 raises on a symlink loop, 3.13 returns the path unresolved.
    loop = f"{link_tree}/loop.py"
    try:
        resolved = conftest._module_file(_mod("m", loop))
    except RuntimeError:
        expected = ("raise", RuntimeError)
    else:
        expected = ("value", conftest._is_relative_to(resolved, SERVICES_DIR))
    assert _assert_scan_matches_full_resolve(loop)[:2] == expected


def test_one_scan_resolves_each_parent_once_and_keeps_nothing(tmp_path, monkeypatch) -> None:
    names = [f"scan_probe_{index}" for index in range(3)]
    resolved: list[str] = []
    real_resolve = Path.resolve

    def spy(self, *args, **kwargs):
        if str(self).startswith(str(tmp_path)):
            resolved.append(str(self))
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", spy)
    try:
        for name in names:
            sys.modules[name] = _mod(name, tmp_path / name)
            sys.modules[name].__file__ = str(tmp_path / f"{name}.py")
        _clear_transient_local_modules()
        assert resolved == [str(tmp_path)]
        _clear_transient_local_modules()
        assert resolved == [str(tmp_path)] * 2
    finally:
        for name in names:
            sys.modules.pop(name, None)


def test_next_scan_sees_retargeted_directory_and_mutated_file(tmp_path) -> None:
    (tmp_path / "outside").mkdir()
    link = tmp_path / "pkg"
    link.symlink_to(tmp_path / "outside")
    name = "scan_probe_retarget"
    module = _mod(name, "")
    module.__file__ = str(link / "a.py")
    sys.modules[name] = module
    try:
        _clear_transient_local_modules()
        assert sys.modules[name] is module
        link.unlink()
        link.symlink_to(SERVICES_DIR / "svc")
        _clear_transient_local_modules()
        assert name not in sys.modules

        module.__file__ = str(tmp_path / "outside" / "a.py")
        sys.modules[name] = module
        _clear_transient_local_modules()
        assert sys.modules[name] is module
        module.__file__ = str(TESTS_DIR / "a.py")
        _clear_transient_local_modules()
        assert name not in sys.modules
    finally:
        sys.modules.pop(name, None)
