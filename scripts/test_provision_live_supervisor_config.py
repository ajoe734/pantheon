from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import provision_live_supervisor_config as provision


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _roots(tmp_path: Path) -> tuple[Path, Path]:
    command = tmp_path / "command"
    status = tmp_path / "status"
    command.mkdir()
    status.mkdir()
    (command / ".orchestrator").mkdir()
    (command / "scripts").mkdir()
    (status / ".git").mkdir()
    (status / ".orchestrator").mkdir()
    (status / "ai-status.json").write_text('{"tasks": []}\n', encoding="utf-8")
    config_source = Path(__file__).resolve().parents[1] / ".orchestrator" / "config.json"
    (command / ".orchestrator" / "config.json").write_bytes(config_source.read_bytes())
    (command / ".orchestrator" / "supervisor.py").write_text("# V2\n", encoding="utf-8")
    for name in ("run-supervisor-watchdog.sh", "promote-supervisor-runtime.sh"):
        path = command / "scripts" / name
        path.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        path.chmod(0o755)
    _git(command, "init", "-b", "dev")
    _git(command, "config", "user.email", "test@example.invalid")
    _git(command, "config", "user.name", "Pantheon Test")
    _git(command, "add", ".")
    _git(command, "commit", "-m", "v2")
    _git(command, "remote", "add", "origin", "https://github.com/ajoe734/pantheon.git")
    return command, status


def _materialization_roots(tmp_path: Path) -> tuple[Path, Path]:
    source, _ = _roots(tmp_path)
    sha = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/remotes/origin/dev", sha)
    return source, tmp_path / "command-runtimes" / sha


def test_materialize_command_runtime_is_standalone_and_reused_read_only(tmp_path: Path) -> None:
    source, destination = _materialization_roots(tmp_path)
    first = provision.materialize_command_root(source_root=source, command_root=destination)
    assert first["head"] == destination.name
    assert (destination / ".git").is_dir()
    assert _git(destination, "rev-parse", "--path-format=absolute", "--git-common-dir") == str(destination / ".git")
    assert _git(destination, "rev-parse", "origin/dev") == destination.name
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in destination.rglob("*") if p.is_file()}
    assert provision.materialize_command_root(source_root=source, command_root=destination) == first
    assert before == {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in destination.rglob("*") if p.is_file()}
    assert not list(destination.parent.glob(".runtime-materialize-*"))
    assert not (source / ".git/worktrees").exists()


def test_materialize_preserves_accepted_ref_ahead_of_checkout(tmp_path: Path) -> None:
    source, destination = _materialization_roots(tmp_path)
    _git(source, "commit", "--allow-empty", "-m", "newer dev")
    accepted = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/remotes/origin/dev", accepted)
    _git(source, "reset", "--hard", destination.name)
    provision.materialize_command_root(source_root=source, command_root=destination)
    assert _git(destination, "rev-parse", "HEAD") == destination.name
    assert _git(destination, "rev-parse", "origin/dev") == accepted


def test_materialize_cli_does_not_render_live_config(tmp_path: Path, capsys) -> None:
    source, destination = _materialization_roots(tmp_path)
    assert provision.main([
        "--materialize-command-root", "--source-root", str(source),
        "--command-root", str(destination), "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["head"] == destination.name


@pytest.mark.parametrize("mode", ["--validate-command-root-only", "--validate-python-dependencies-only"])
def test_materialize_rejects_ambiguous_cli_mode(mode: str) -> None:
    with pytest.raises(SystemExit) as exc:
        provision.parse_args([
            "--materialize-command-root", "--source-root", "/source",
            "--command-root", "/runtime", mode,
        ])
    assert exc.value.code == 2


def test_materialize_reuses_old_bootstrap_worktree_without_conversion(tmp_path: Path) -> None:
    source, destination = _materialization_roots(tmp_path)
    destination.parent.mkdir()
    _git(source, "worktree", "add", "--detach", str(destination), destination.name)
    gitfile = (destination / ".git").read_bytes()
    provision.materialize_command_root(source_root=source, command_root=destination)
    assert (destination / ".git").read_bytes() == gitfile


@pytest.mark.parametrize("damage", ["dirty", "wrong-head", "wrong-remote", "symlink"])
def test_materialize_rejects_existing_invalid_runtime_without_repair(tmp_path: Path, damage: str) -> None:
    source, destination = _materialization_roots(tmp_path)
    provision.materialize_command_root(source_root=source, command_root=destination)
    if damage == "dirty":
        (destination / "untracked").write_text("keep me")
    elif damage == "wrong-head":
        _git(destination, "config", "user.name", "Test")
        _git(destination, "config", "user.email", "test@example.invalid")
        _git(destination, "commit", "--allow-empty", "-m", "wrong identity")
    elif damage == "wrong-remote":
        _git(destination, "remote", "set-url", "origin", "https://example.invalid/other")
    else:
        destination.rename(destination.parent / "original")
        destination.symlink_to(destination.parent / "original", target_is_directory=True)
    before = _git(destination, "rev-parse", "HEAD")
    with pytest.raises(ValueError):
        provision.materialize_command_root(source_root=source, command_root=destination)
    assert _git(destination, "rev-parse", "HEAD") == before
    if damage == "dirty":
        assert (destination / "untracked").read_text() == "keep me"
    assert not list(destination.parent.glob(".runtime-materialize-*"))


def test_materialize_rejects_unaccepted_sha_before_creating_runtime(tmp_path: Path) -> None:
    source, destination = _materialization_roots(tmp_path)
    _git(source, "commit", "--allow-empty", "-m", "not on dev")
    destination = destination.parent / _git(source, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="Git operation failed"):
        provision.materialize_command_root(source_root=source, command_root=destination)
    assert not destination.parent.exists()


def test_materialize_does_not_publish_missing_launch_entrypoints(tmp_path: Path) -> None:
    source, destination = _materialization_roots(tmp_path)
    _git(source, "rm", "scripts/run-supervisor-watchdog.sh")
    _git(source, "commit", "-m", "incomplete runtime")
    _git(source, "update-ref", "refs/remotes/origin/dev", "HEAD")
    destination = destination.parent / _git(source, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="missing regular non-symlink path"):
        provision.materialize_command_root(source_root=source, command_root=destination)
    assert not destination.exists()
    assert not list(destination.parent.iterdir())


@pytest.mark.parametrize("valid_winner", [True, False])
def test_materialize_validates_publish_race_winner(tmp_path: Path, monkeypatch, valid_winner: bool) -> None:
    import shutil

    source, destination = _materialization_roots(tmp_path)
    publish = provision._publish_directory_no_clobber

    def racing_publish(candidate: Path, target: Path) -> None:
        shutil.copytree(candidate, target)
        if not valid_winner:
            (target / "untracked").write_text("race winner")
        publish(candidate, target)

    monkeypatch.setattr(provision, "_publish_directory_no_clobber", racing_publish)
    if valid_winner:
        assert provision.materialize_command_root(source_root=source, command_root=destination)["head"] == destination.name
    else:
        with pytest.raises(ValueError, match="must be clean"):
            provision.materialize_command_root(source_root=source, command_root=destination)
        assert (destination / "untracked").read_text() == "race winner"
    assert not list(destination.parent.glob(".runtime-materialize-*"))


def _integration_clone(tmp_path: Path, repository_id: str) -> Path:
    remote = tmp_path / f"{repository_id}.git"
    source = tmp_path / f"{repository_id}-source"
    remote.mkdir()
    source.mkdir()
    _git(remote, "init", "--bare")
    _git(source, "init", "-b", "dev")
    _git(source, "config", "user.email", "test@example.invalid")
    _git(source, "config", "user.name", "Pantheon Test")
    (source / "README.md").write_text(repository_id + "\n", encoding="utf-8")
    _git(source, "add", "README.md")
    _git(source, "commit", "-m", "initial")
    _git(source, "remote", "add", "origin", str(remote))
    _git(source, "push", "-u", "origin", "dev")
    head = _git(source, "rev-parse", "HEAD")
    destination = tmp_path / "integration-runtimes" / repository_id / head
    destination.parent.mkdir(parents=True)
    _git(destination.parent, "clone", str(remote), str(destination))
    _git(destination, "checkout", "--detach", head)
    return destination


@pytest.mark.parametrize("retired_key", ["account_group", "quota_group", "dispatch_group"])
def test_provider_account_aliases_are_rejected(retired_key: str) -> None:
    config = {"providers": {"codex": {retired_key: "old"}}}

    with pytest.raises(ValueError, match=f"providers.codex.{retired_key} is retired"):
        provision.validate_provider_accounts(config)


def test_provider_account_is_required() -> None:
    with pytest.raises(ValueError, match="providers.codex.account is required"):
        provision.validate_provider_accounts({"providers": {"codex": {}}})

    provision.validate_provider_accounts({"providers": {"codex": {"account": "codex"}}})


@pytest.mark.parametrize("mode", ["off", "shadow", "", "projection"])
def test_task_state_store_rejects_every_non_authoritative_mode(
    tmp_path: Path, mode: str
) -> None:
    repo = {"task_state_store": {"mode": mode, "event_log": "ignored.jsonl"}}

    with pytest.raises(ValueError, match="must be 'authoritative'"):
        provision.apply_task_state_store(
            repo,
            {},
            command_root=tmp_path / "command",
            status_root=tmp_path / "status",
            live_config_path=tmp_path / "runtime" / "live.json",
        )


def test_task_state_store_uses_external_runtime_journal(tmp_path: Path) -> None:
    command = tmp_path / "command"
    status = tmp_path / "status"
    runtime = tmp_path / "runtime"
    command.mkdir()
    status.mkdir()
    runtime.mkdir()
    rendered: dict[str, object] = {}

    provision.apply_task_state_store(
        {"task_state_store": {"mode": "authoritative", "event_log": "v2.jsonl"}},
        rendered,
        command_root=command,
        status_root=status,
        live_config_path=runtime / "live.json",
    )

    store = rendered["task_state_store"]
    assert isinstance(store, dict)
    assert store == {"mode": "authoritative", "event_log": str(runtime / "task-state" / "v2.jsonl")}


def test_validated_command_root_is_self_contained_and_clean(tmp_path: Path) -> None:
    command, _status = _roots(tmp_path)

    identity = provision.validated_immutable_command_root(command)

    assert identity["root"] == str(command.resolve())
    assert len(identity["head"]) == 40
    assert identity["repository"] == "https://github.com/ajoe734/pantheon.git"
    (command / "untracked.txt").write_text("no\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must be clean"):
        provision.validated_immutable_command_root(command)


def test_build_live_config_ignores_live_overlay_and_renders_v2_paths(tmp_path: Path) -> None:
    command, status = _roots(tmp_path)
    repo_config = json.loads((command / ".orchestrator" / "config.json").read_text(encoding="utf-8"))
    live_path = tmp_path / "runtime" / "live.json"

    rendered = provision.build_live_config(
        repo_config,
        existing_live_config={"task_state_store": {"mode": "shadow"}, "extra": "stale"},
        command_root=command,
        status_root=status,
        live_config_path=live_path,
        python_executable=Path(sys.executable),
    )

    assert "extra" not in rendered
    assert rendered["task_state_store"]["mode"] == "authoritative"
    assert Path(rendered["task_state_store"]["event_log"]).parent == live_path.parent / "task-state"
    assert rendered["paths"]["status_file"] == str(status / "ai-status.json")


def test_build_live_config_projects_repository_claude_foreground_policy(
    tmp_path: Path,
) -> None:
    command, status = _roots(tmp_path)
    repo_config = json.loads(
        (command / ".orchestrator" / "config.json").read_text(encoding="utf-8")
    )

    rendered = provision.build_live_config(
        repo_config,
        existing_live_config={
            "providers": {
                "claude": {
                    "runtime": {"env": {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "0"}}
                }
            }
        },
        command_root=command,
        status_root=status,
        live_config_path=tmp_path / "runtime" / "live.json",
        python_executable=Path(sys.executable),
    )

    for provider_id in ("claude", "claude2"):
        assert (
            rendered["providers"][provider_id]["runtime"]["env"][
                "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"
            ]
            == "1"
        )


def test_build_live_config_uses_native_default_antigravity_primary(tmp_path: Path) -> None:
    command, status = _roots(tmp_path)
    repo_config = json.loads(
        (command / ".orchestrator" / "config.json").read_text(encoding="utf-8")
    )

    rendered = provision.build_live_config(
        repo_config,
        existing_live_config=None,
        command_root=command,
        status_root=status,
        live_config_path=tmp_path / "runtime" / "live.json",
        python_executable=Path(sys.executable),
    )

    for provider_id in ("antigravity", "antigravity2"):
        provider = rendered["providers"][provider_id]
        # The retired gemini-4-argon-high pin left the AGY CLI catalog
        # (OPS-AGY-RETIRED-MODEL-DEFAULT-20261201); no primary pin means the
        # existing primary slot dispatches with the native CLI default model.
        assert "model" not in provider["antigravity"]
        assert provider["antigravity"]["output_format"] == "stream-json"
        assert provider["runtime"]["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
        assert provider["model_rotation"] == {
            "enabled": True,
            "fallback": "claude-sonnet-5-5-medium",
            "cooldown_seconds": 900,
        }


def test_build_live_config_projects_explicit_repository_source_roots(tmp_path: Path) -> None:
    command, status = _roots(tmp_path)
    execute_root = tmp_path / "execute-plans"
    execute_root.mkdir()
    _git(execute_root, "init", "-b", "dev")
    repo_config = json.loads(
        (command / ".orchestrator" / "config.json").read_text(encoding="utf-8")
    )

    rendered = provision.build_live_config(
        repo_config,
        existing_live_config=None,
        command_root=command,
        status_root=status,
        live_config_path=tmp_path / "runtime" / "live.json",
        python_executable=Path(sys.executable),
        repository_source_roots={
            "pantheon": command,
            "execute_plans": execute_root,
        },
    )

    repositories = rendered["coordination"]["repositories"]
    assert repositories["pantheon"]["local_path"] == str(command.resolve())
    assert repositories["execute_plans"]["local_path"] == str(execute_root.resolve())
    # The renderer only owns host topology (local_path/integration_path); the
    # committed GitHub slug must pass through unchanged so repository_slug()
    # keeps resolving cross-repository review evidence for execute_plans.
    assert repositories["pantheon"]["repo"] == "ajoe734/pantheon"
    assert repositories["execute_plans"]["repo"] == "ajoe734/execute-plans"


def test_build_live_config_projects_clean_standalone_integration_roots(
    tmp_path: Path,
) -> None:
    command, status = _roots(tmp_path)
    pantheon_integration = _integration_clone(tmp_path, "pantheon")
    execute_integration = _integration_clone(tmp_path, "execute_plans")
    repo_config = json.loads(
        (command / ".orchestrator" / "config.json").read_text(encoding="utf-8")
    )

    rendered = provision.build_live_config(
        repo_config,
        existing_live_config=None,
        command_root=command,
        status_root=status,
        live_config_path=tmp_path / "runtime" / "live.json",
        python_executable=Path(sys.executable),
        repository_source_roots={"pantheon": command},
        repository_integration_roots={
            "pantheon": pantheon_integration,
            "execute_plans": execute_integration,
        },
    )

    repositories = rendered["coordination"]["repositories"]
    assert repositories["pantheon"]["local_path"] == str(command.resolve())
    assert repositories["pantheon"]["integration_path"] == str(
        pantheon_integration.resolve()
    )
    assert repositories["execute_plans"]["integration_path"] == str(
        execute_integration.resolve()
    )
    assert repositories["pantheon"]["repo"] == "ajoe734/pantheon"
    assert repositories["execute_plans"]["repo"] == "ajoe734/execute-plans"
    for root in (pantheon_integration, execute_integration):
        assert _git(root, "status", "--porcelain", "--untracked-files=all") == ""
        assert _git(root, "rev-parse", "--git-common-dir") == ".git"


def test_repository_integration_root_rejects_dirty_or_unversioned_clone(
    tmp_path: Path,
) -> None:
    integration = _integration_clone(tmp_path, "pantheon")
    (integration / "untracked.txt").write_text("dirty\n", encoding="utf-8")
    rendered = {"coordination": {"repositories": {"pantheon": {}}}}

    with pytest.raises(ValueError, match="must be clean"):
        provision.apply_repository_integration_roots(
            rendered,
            {"pantheon": integration},
        )


def test_repository_source_root_requires_absolute_git_root(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be absolute"):
        provision.parse_repository_source_roots(["pantheon=relative/root"])

    with pytest.raises(ValueError, match="not a Git checkout"):
        provision.apply_repository_source_roots(
            {"coordination": {"repositories": {}}},
            {"pantheon": tmp_path},
        )


def test_validate_python_dependencies_reports_real_installed_versions(
    tmp_path: Path,
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("# comment\npytest\n", encoding="utf-8")

    versions = provision.validate_python_dependencies(Path(sys.executable), requirements)

    assert set(versions) == {"pytest"}
    assert versions["pytest"]


def test_validate_python_dependencies_fails_closed_for_missing_package(
    tmp_path: Path,
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("definitely-not-a-real-package-xyz\n", encoding="utf-8")

    with pytest.raises(ValueError, match="python dependency preflight failed"):
        provision.validate_python_dependencies(Path(sys.executable), requirements)


def test_validate_python_dependencies_rejects_a_de_virtualized_interpreter(
    tmp_path: Path,
) -> None:
    """Prove the failure mode this task closes: an interpreter that no longer
    has the venv's packages (e.g. the base interpreter behind a resolved venv
    symlink) is rejected instead of silently accepted."""

    requirements = tmp_path / "requirements.txt"
    requirements.write_text("pytest\n", encoding="utf-8")
    base_interpreter = Path("/usr/bin/python3")
    if not base_interpreter.is_file():
        pytest.skip("no base system interpreter available on this host")

    with pytest.raises(ValueError, match="python dependency preflight failed"):
        provision.validate_python_dependencies(base_interpreter, requirements)


def test_validate_python_dependencies_enforces_the_version_specifier(
    tmp_path: Path,
) -> None:
    """Metadata-only comparisons were rejected because they never enforce
    the requirements file's version specifier at all. A satisfiable
    specifier must pass and an unsatisfiable one must fail closed with the
    real installed version named in the error."""

    installed_version = provision.validate_python_dependencies(
        Path(sys.executable), _write_requirements(tmp_path, "pytest\n")
    )["pytest"]

    satisfiable = _write_requirements(tmp_path, "pytest>=1\n")
    versions = provision.validate_python_dependencies(Path(sys.executable), satisfiable)
    assert versions["pytest"] == installed_version

    unsatisfiable = _write_requirements(tmp_path, "pytest>=9999,<10000\n")
    with pytest.raises(ValueError, match="does not satisfy"):
        provision.validate_python_dependencies(Path(sys.executable), unsatisfiable)


def _write_requirements(tmp_path: Path, content: str, *, name: str = "requirements.txt") -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def test_validate_python_dependencies_actually_imports_not_just_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A distribution can report a version that satisfies every specifier
    while its module fails to import (a broken native extension, a
    half-removed package). Metadata-only preflight passed this silently;
    the real preflight must import the module and fail closed here."""

    site_dir = tmp_path / "fake-site"
    package_dir = site_dir / "broken_pkg"
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text(
        "raise RuntimeError('this module cannot actually be imported')\n",
        encoding="utf-8",
    )
    dist_info = site_dir / "broken_pkg-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: broken-pkg\nVersion: 1.0\n", encoding="utf-8"
    )

    requirements = _write_requirements(tmp_path, "broken-pkg\n")
    existing_pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(filter(None, [str(site_dir), existing_pythonpath])),
    )

    with pytest.raises(ValueError, match="python dependency preflight failed"):
        provision.validate_python_dependencies(Path(sys.executable), requirements)


def _install_fake_distribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, name: str, version: str
) -> None:
    """Register an importable fake distribution reporting an exact version.

    Mirrors ``test_validate_python_dependencies_actually_imports_not_just_metadata``
    above: a real dist-info directory plus an importable package under a
    dedicated site directory prepended to PYTHONPATH, so the real preflight
    probe sees a genuine ``importlib.metadata`` version string instead of a
    value this test synthesizes by hand.
    """

    site_dir = tmp_path / f"fake-site-{name}"
    import_name = name.lower().replace("-", "_")
    package_dir = site_dir / import_name
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text("", encoding="utf-8")
    dist_info = site_dir / f"{import_name}-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8"
    )
    existing_pythonpath = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(filter(None, [str(site_dir), existing_pythonpath])),
    )


def test_validate_python_dependencies_rejects_a_prerelease_against_a_release_specifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A numeric-prefix comparator strips the ``rc1`` suffix before comparing,
    so it silently accepts a pre-release build against a specifier that never
    opted into pre-releases. The standard PEP 440 specifier authority must
    reject it instead."""

    _install_fake_distribution(tmp_path, monkeypatch, name="fake-prerelease-pkg", version="2.9rc1")
    requirements = _write_requirements(tmp_path, "fake-prerelease-pkg>=2.9,<3\n")

    with pytest.raises(ValueError, match="does not satisfy"):
        provision.validate_python_dependencies(Path(sys.executable), requirements)


def test_validate_python_dependencies_rejects_a_release_before_a_required_post_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A numeric-prefix comparator ignores the ``.post1`` suffix on the
    specifier's target version, so it silently treats ``2.9`` as satisfying
    ``>=2.9.post1`` even though PEP 440 orders a post-release after the
    release it is based on (``2.9 < 2.9.post1``)."""

    _install_fake_distribution(tmp_path, monkeypatch, name="fake-postrelease-pkg", version="2.9")
    requirements = _write_requirements(tmp_path, "fake-postrelease-pkg>=2.9.post1\n")

    with pytest.raises(ValueError, match="does not satisfy"):
        provision.validate_python_dependencies(Path(sys.executable), requirements)


def test_validate_python_dependencies_rejects_an_invalid_specifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A numeric-prefix comparator cannot parse ``not-a-version`` at all, so
    it silently falls back to comparing against ``0`` and accepts almost
    anything. The standard specifier authority must reject the malformed
    requirements entry outright instead of accepting it."""

    _install_fake_distribution(tmp_path, monkeypatch, name="fake-invalid-specifier-pkg", version="1.0")
    requirements = _write_requirements(tmp_path, "fake-invalid-specifier-pkg>=not-a-version\n")

    with pytest.raises(ValueError, match="invalid specifier"):
        provision.validate_python_dependencies(Path(sys.executable), requirements)


def test_cli_preserves_a_venv_symlink_path_instead_of_resolving_it(
    tmp_path: Path,
) -> None:
    """A venv's bin/python is normally a symlink chain to the base
    interpreter. Fully resolving --python before storing it collapses that
    chain and launches the base interpreter directly, which never finds the
    venv's pyvenv.cfg and silently loses every package the venv provides."""

    command, status = _roots(tmp_path)
    live_path = tmp_path / "runtime" / "live.json"
    fake_venv_python = tmp_path / "fake-venv" / "bin" / "python3"
    fake_venv_python.parent.mkdir(parents=True)
    fake_venv_python.symlink_to(Path(sys.executable))

    code = provision.main(
        [
            "--repo-config",
            str(command / ".orchestrator" / "config.json"),
            "--live-config",
            str(live_path),
            "--command-root",
            str(command),
            "--status-root",
            str(status),
            "--python",
            str(fake_venv_python),
            "--json",
        ]
    )

    assert code == 0
    installed = json.loads(live_path.read_text(encoding="utf-8"))
    assert installed["watchdog"]["supervisor_command"][0] == str(fake_venv_python)
    assert installed["watchdog"]["supervisor_command"][0] != str(
        fake_venv_python.resolve()
    )


def test_cli_dependency_preflight_failure_leaves_no_config_behind(
    tmp_path: Path,
) -> None:
    """A failed dependency preflight must not create the live config at all,
    matching the "preserve incumbent" requirement for provisioning."""

    command, status = _roots(tmp_path)
    live_path = tmp_path / "runtime" / "live.json"
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("definitely-not-a-real-package-xyz\n", encoding="utf-8")

    code = provision.main(
        [
            "--repo-config",
            str(command / ".orchestrator" / "config.json"),
            "--live-config",
            str(live_path),
            "--command-root",
            str(command),
            "--status-root",
            str(status),
            "--python",
            sys.executable,
            "--requirements",
            str(requirements),
            "--json",
        ]
    )

    assert code == 2
    assert not live_path.exists()


def test_cli_validate_python_dependencies_only_never_touches_live_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The lightweight preflight-only CLI mode (used by bootstrap/sync before
    they ever mutate incumbent state) must run the real preflight and return
    without any of --repo-config/--live-config/--status-root."""

    command, _status = _roots(tmp_path)
    requirements = _write_requirements(tmp_path, "pytest\n")

    code = provision.main(
        [
            "--command-root",
            str(command),
            "--python",
            sys.executable,
            "--requirements",
            str(requirements),
            "--validate-python-dependencies-only",
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["python_dependencies"]["pytest"]
    assert not (tmp_path / "runtime").exists()


def test_cli_validate_python_dependencies_only_fails_closed(tmp_path: Path) -> None:
    command, _status = _roots(tmp_path)
    requirements = _write_requirements(tmp_path, "definitely-not-a-real-package-xyz\n")

    code = provision.main(
        [
            "--command-root",
            str(command),
            "--python",
            sys.executable,
            "--requirements",
            str(requirements),
            "--validate-python-dependencies-only",
        ]
    )

    assert code == 2


def _fake_sha(tmp_path: Path, marker: str) -> str:
    import hashlib

    return hashlib.sha1((str(tmp_path) + marker).encode()).hexdigest()


def test_ensure_supervisor_python_environment_provisions_and_reuses(
    tmp_path: Path,
) -> None:
    """Single owner of the provisioning/reuse/publish policy that bootstrap
    and sync-dev-root both call into. A fresh SHA must be provisioned in
    isolation and published; a repeat call for the exact same SHA must reuse
    it read-only and never touch the site-packages it already installed --
    the same same-SHA re-entry guarantee bootstrap and sync each need."""

    python_parent = tmp_path / "supervisor-python"
    requirements = _write_requirements(tmp_path, "packaging\n")
    sha = _fake_sha(tmp_path, "fresh")

    first = provision.ensure_supervisor_python_environment(
        python_parent=python_parent, sha=sha, requirements_path=requirements
    )
    assert first["reused"] is False
    python_executable = Path(first["python_executable"])
    assert python_executable == python_parent / sha / "bin" / "python3"
    assert python_executable.is_file()
    assert first["python_dependencies"]["packaging"]
    # Real imports/intake under the final published interpreter, not just
    # metadata: the published venv must actually import the dependency.
    subprocess.run(
        [str(python_executable), "-c", "import packaging"], check=True
    )
    site_packages = next((python_parent / sha / "lib").glob("python*/site-packages"))
    installed_at = {p: p.stat().st_mtime for p in site_packages.rglob("*") if p.is_file()}
    leftover_candidates = list(python_parent.glob(f".supervisor-python-provision-{sha}.*"))
    assert leftover_candidates == []

    second = provision.ensure_supervisor_python_environment(
        python_parent=python_parent, sha=sha, requirements_path=requirements
    )
    assert second["reused"] is True
    assert second["python_executable"] == first["python_executable"]
    reused_at = {p: p.stat().st_mtime for p in site_packages.rglob("*") if p.is_file()}
    assert reused_at == installed_at, (
        "reusing an already-verified per-SHA environment must not rewrite any "
        "file in it"
    )


def test_ensure_supervisor_python_environment_rejects_invalid_sha(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="lowercase full SHA"):
        provision.ensure_supervisor_python_environment(
            python_parent=tmp_path / "supervisor-python",
            sha="not-a-sha",
            requirements_path=_write_requirements(tmp_path, "packaging\n"),
        )


def test_ensure_supervisor_python_environment_preserves_incumbent_on_failed_preflight(
    tmp_path: Path,
) -> None:
    """A failed dependency preflight for a fresh candidate must leave any
    existing (even already-broken) per-SHA directory completely untouched and
    must not leak a temporary candidate directory -- the "preserve incumbent"
    requirement that both entrypoints depend on this shared function for."""

    python_parent = tmp_path / "supervisor-python"
    sha = _fake_sha(tmp_path, "broken")
    incumbent_dir = python_parent / sha
    incumbent_bin = incumbent_dir / "bin"
    incumbent_bin.mkdir(parents=True)
    # A real interpreter that exists but does not satisfy the requirements
    # below, so the read-only reuse check fails closed and the function must
    # attempt (and then fail) a fresh isolated provision instead of mutating
    # this directory.
    (incumbent_bin / "python3").symlink_to(Path(sys.executable))
    marker = incumbent_dir / "marker.txt"
    marker.write_text("incumbent\n", encoding="utf-8")

    requirements = _write_requirements(tmp_path, "definitely-not-a-real-package-xyz\n")

    with pytest.raises(ValueError, match="failed to install supervisor Python dependencies"):
        provision.ensure_supervisor_python_environment(
            python_parent=python_parent, sha=sha, requirements_path=requirements
        )

    assert marker.read_text(encoding="utf-8") == "incumbent\n", (
        "a failed fresh-candidate preflight must leave the existing per-SHA "
        "directory byte-for-byte untouched"
    )
    assert list(python_parent.glob(f".supervisor-python-provision-{sha}.*")) == [], (
        "a failed provision must not leak its isolated candidate directory"
    )


def test_ensure_supervisor_python_environment_rejects_invalid_publish_race_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_publish_directory_no_clobber`` treats a concurrent publisher's
    EEXIST as success even if that publisher's directory never actually
    lands a working interpreter. This function's caller-facing proof must
    therefore be earned by the exact path it selected (``python_dir``), not
    by the discarded candidate that only proves our own, possibly-losing,
    provisioning attempt was valid."""

    python_parent = tmp_path / "supervisor-python"
    requirements = _write_requirements(tmp_path, "packaging\n")
    sha = _fake_sha(tmp_path, "raced")
    python_dir = python_parent / sha

    real_publish = provision._publish_directory_no_clobber

    def _racing_publish(source: Path, destination: Path) -> None:
        # Simulate losing the publish race to a concurrent publisher that
        # created the destination directory but never finished installing a
        # working interpreter into it -- exactly the "final bin/python3 does
        # not exist" scenario the acceptance gap describes.
        destination.mkdir(parents=True)

    monkeypatch.setattr(provision, "_publish_directory_no_clobber", _racing_publish)

    with pytest.raises(ValueError, match="invalid winner"):
        provision.ensure_supervisor_python_environment(
            python_parent=python_parent, sha=sha, requirements_path=requirements
        )

    assert not (python_dir / "bin" / "python3").is_file()
    assert list(python_parent.glob(f".supervisor-python-provision-{sha}.*")) == [], (
        "a rejected racing winner must not leak the losing candidate directory"
    )

    monkeypatch.setattr(provision, "_publish_directory_no_clobber", real_publish)


def test_ensure_supervisor_python_environment_requires_existing_requirements_file(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="requirements file does not exist"):
        provision.ensure_supervisor_python_environment(
            python_parent=tmp_path / "supervisor-python",
            sha=_fake_sha(tmp_path, "missing-requirements"),
            requirements_path=tmp_path / "does-not-exist.txt",
        )


def test_cli_ensure_python_environment_prints_python_executable_as_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Entrypoint-level coverage of the consolidated CLI mode both
    bootstrap-orchestrator-runtime.sh and sync-dev-root.sh call into."""

    command, _status = _roots(tmp_path)
    requirements = _write_requirements(tmp_path, "packaging\n")
    python_parent = tmp_path / "supervisor-python"

    code = provision.main(
        [
            "--command-root",
            str(command),
            "--python-parent",
            str(python_parent),
            "--requirements",
            str(requirements),
            "--ensure-python-environment",
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    command_head = provision.validated_immutable_command_root(command)["head"]
    assert payload["python_executable"] == str(
        python_parent / command_head / "bin" / "python3"
    )
    assert payload["reused"] is False
    assert not (tmp_path / "runtime").exists()


def test_cli_ensure_python_environment_requires_python_parent(tmp_path: Path) -> None:
    command, _status = _roots(tmp_path)

    with pytest.raises(SystemExit):
        provision.parse_args(
            ["--command-root", str(command), "--ensure-python-environment"]
        )


def test_cli_creates_one_v2_config_without_merging_an_incumbent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    command, status = _roots(tmp_path)
    live_path = tmp_path / "runtime" / "live.json"

    code = provision.main(
        [
            "--repo-config",
            str(command / ".orchestrator" / "config.json"),
            "--live-config",
            str(live_path),
            "--command-root",
            str(command),
            "--status-root",
            str(status),
            "--python",
            sys.executable,
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["config_created"] is True
    installed = json.loads(live_path.read_text(encoding="utf-8"))
    assert installed["task_state_store"]["mode"] == "authoritative"


@pytest.mark.parametrize("section,key,value", [
    ("ready_dispatcher", "max_concurrent_workers", value)
    for value in (None, True, False, "13", "", 13.0, 13.5, -1, [], {})
] + [
    ("watchdog", "max_active_workers", value)
    for value in (12, 13, 14, None, True, "13", [], {})
])
def test_build_live_config_rejects_invalid_fleet_contract(tmp_path, section, key, value):
    config = json.loads((Path(__file__).resolve().parents[1] / ".orchestrator/config.json").read_text())
    config[section][key] = value
    with pytest.raises(ValueError, match=key):
        provision.build_live_config(
            config, existing_live_config=None, command_root=tmp_path,
            status_root=tmp_path, live_config_path=tmp_path / "live.json",
            python_executable=Path(sys.executable),
        )


def test_build_live_config_retires_incumbent_watchdog_cap(tmp_path):
    command, status = _roots(tmp_path)
    config = json.loads((command / ".orchestrator/config.json").read_text())
    rendered = provision.build_live_config(
        config, existing_live_config={"watchdog": {"max_active_workers": 12}},
        command_root=command, status_root=status,
        live_config_path=tmp_path / "runtime/live.json",
        python_executable=Path(sys.executable),
    )
    from supervisor_watchdog import watchdog_settings
    fleet_cap = config["ready_dispatcher"]["max_concurrent_workers"]
    assert fleet_cap != 12
    assert rendered["ready_dispatcher"]["max_concurrent_workers"] == fleet_cap
    assert "max_active_workers" not in rendered["watchdog"]
    assert watchdog_settings(rendered)["max_active_workers"] == fleet_cap
    del config["ready_dispatcher"]["max_concurrent_workers"]
    with pytest.raises(ValueError, match="max_concurrent_workers"):
        provision.build_live_config(
            config, existing_live_config=rendered, command_root=command,
            status_root=status, live_config_path=tmp_path / "runtime/live.json",
            python_executable=Path(sys.executable),
        )


def test_build_live_config_rejects_contradictory_review_bridge_policy(tmp_path):
    command, status = _roots(tmp_path)
    config = json.loads((command / ".orchestrator/config.json").read_text())
    config["review_gate"] = {"github_review_bridge_required": False}
    assert "Pantheon canonical review gate" in config["branch_workflow"]["task_pr"]["required_status_checks"]
    with pytest.raises(ValueError, match="contradictory review bridge policy"):
        provision.build_live_config(
            config,
            existing_live_config=None,
            command_root=command,
            status_root=status,
            live_config_path=tmp_path / "runtime/live.json",
            python_executable=Path(sys.executable),
        )


def test_build_live_config_retains_declared_task_pr_status_checks(tmp_path):
    command, status = _roots(tmp_path)
    config = json.loads((command / ".orchestrator/config.json").read_text())
    rendered = provision.build_live_config(
        config,
        existing_live_config=None,
        command_root=command,
        status_root=status,
        live_config_path=tmp_path / "runtime/live.json",
        python_executable=Path(sys.executable),
    )
    assert rendered["review_gate"]["github_review_bridge_required"] is True
    assert rendered["review_gate"]["github_review_identity"] == "shared"
    assert rendered["branch_workflow"]["task_pr"]["required_status_checks"] == [
        "Commit trailers",
        "Runtime mirror guard",
        "Smoke acceptance",
        "Service suites",
        "Pantheon canonical review gate",
    ]


def test_build_live_config_rejects_invalid_github_review_identity(tmp_path):
    command, status = _roots(tmp_path)
    config = json.loads((command / ".orchestrator/config.json").read_text())
    config["review_gate"]["github_review_identity"] = "invalid-identity"
    with pytest.raises(ValueError, match="review_gate.github_review_identity must be 'shared' or 'independent'"):
        provision.build_live_config(
            config,
            existing_live_config=None,
            command_root=command,
            status_root=status,
            live_config_path=tmp_path / "runtime/live.json",
            python_executable=Path(sys.executable),
        )


def test_shipped_repo_config_has_no_coordination_integration_path() -> None:
    config_source = Path(__file__).resolve().parents[1] / ".orchestrator" / "config.json"
    data = json.loads(config_source.read_text(encoding="utf-8"))
    repositories = data.get("coordination", {}).get("repositories", {})
    assert repositories, "expected coordination.repositories in shipped config"
    for name, repo_entry in repositories.items():
        assert (
            "integration_path" not in repo_entry
        ), f"repository {name} must not declare integration_path in repo config"

