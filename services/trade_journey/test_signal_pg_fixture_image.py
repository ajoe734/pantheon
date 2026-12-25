"""Unit and contract tests for the shared signal_pg_dsn PostgreSQL fixture."""

from __future__ import annotations

import inspect
import subprocess
import sys
import types
from urllib.parse import urlsplit

import pytest

from scripts.disposable_container import EXPIRES_LABEL, PURPOSE_LABEL
from services.execution.lean_runtime import test_retirement_release_history as retirement_tests
from services.trade_journey import test_hosted_lifecycle_probe as probe_tests
from services.trade_journey import test_signal_snapshot_query_plan as query_plan_tests


def _unset_dsn_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROBE_TEST_POSTGRES_DSN", raising=False)
    monkeypatch.delenv("PANTHEON_TEST_POSTGRES_DSN", raising=False)


def _fake_asyncpg(monkeypatch: pytest.MonkeyPatch, connect_fn) -> None:
    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect_fn))


def _option_value(cmd: list[str], flag: str) -> str:
    idx = cmd.index(flag)
    return cmd[idx + 1]


def _labels_from_cmd(cmd: list[str]) -> dict[str, str]:
    labels: dict[str, str] = {}
    for idx, arg in enumerate(cmd):
        if arg == "--label" and idx + 1 < len(cmd):
            key, value = cmd[idx + 1].split("=", 1)
            labels[key] = value
    return labels


def test_signal_pg_fixture_image_uses_verified_ecr_public_official_image() -> None:
    assert probe_tests.SIGNAL_PG_FIXTURE_IMAGE == "public.ecr.aws/docker/library/postgres:16-alpine"
    assert probe_tests.SIGNAL_PG_FIXTURE_IMAGES == (
        "public.ecr.aws/docker/library/postgres:16-alpine",
        "mirror.gcr.io/library/postgres:16-alpine",
    )
    for image in probe_tests.SIGNAL_PG_FIXTURE_IMAGES:
        assert image.startswith(("public.ecr.aws/", "mirror.gcr.io/"))
        assert "docker.io" not in image
    source = inspect.getsource(probe_tests._signal_pg_dsn)
    assert "postgres:16-alpine" not in source
    assert "SIGNAL_PG_FIXTURE_IMAGES" in source


@pytest.mark.parametrize("env_var", ["PROBE_TEST_POSTGRES_DSN", "PANTHEON_TEST_POSTGRES_DSN"])
def test_signal_pg_dsn_explicit_env_validates_loopback_and_skips_docker(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
) -> None:
    _unset_dsn_env(monkeypatch)
    monkeypatch.setenv(env_var, "  postgresql://postgres:secret@127.0.0.1:5432/test_db  ")
    monkeypatch.setattr(
        probe_tests.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail(f"docker must not be called when {env_var} is set"),
    )

    assert list(probe_tests._signal_pg_dsn()) == ["postgresql://postgres:secret@127.0.0.1:5432/test_db"]


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "postgresql://postgres:secret@10.0.0.2:5432/postgres",
        "postgresql://postgres:secret@127.0.0.1:15432/postgres",
        "postgresql://postgres:secret@127.0.0.1:5432/postgres?sslmode=disable",
    ],
)
def test_signal_pg_dsn_explicit_env_rejects_unsafe_dsn_without_starting_docker(
    monkeypatch: pytest.MonkeyPatch,
    bad_dsn: str,
) -> None:
    _unset_dsn_env(monkeypatch)
    monkeypatch.delenv("PROBE_TEST_POSTGRES_OWNED", raising=False)
    monkeypatch.delenv("PANTHEON_TEST_POSTGRES_OWNED", raising=False)
    monkeypatch.setenv("PROBE_TEST_POSTGRES_DSN", bad_dsn)
    monkeypatch.setattr(
        probe_tests.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("docker must not be called for invalid DSN"),
    )

    with pytest.raises(ValueError) as exc_info:
        next(probe_tests._signal_pg_dsn())
    assert "secret" not in str(exc_info.value)


def test_signal_pg_dsn_disposable_container_uses_ecr_public_labels_readiness_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unset_dsn_env(monkeypatch)
    monkeypatch.setattr(probe_tests.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(probe_tests, "available_image", lambda images: images[0])
    monkeypatch.setattr(probe_tests.time, "sleep", lambda _seconds: None)

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(probe_tests.subprocess, "run", fake_run)

    attempts = 0
    closed = False

    class FakeConn:
        async def close(self) -> None:
            nonlocal closed
            closed = True

    async def fake_connect(dsn: str, timeout: float = 1) -> FakeConn:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionRefusedError("postgres starting")
        return FakeConn()

    _fake_asyncpg(monkeypatch, fake_connect)

    gen = probe_tests._signal_pg_dsn()
    dsn = next(gen)
    parsed = urlsplit(dsn)
    assert parsed.scheme == "postgresql"
    assert parsed.hostname == "127.0.0.1"
    assert parsed.port is not None
    assert parsed.path == "/postgres"
    assert probe_tests._validate_owned_loopback_pg_dsn(dsn) == dsn
    assert attempts == 2
    assert closed is True
    assert len(calls) == 2

    with pytest.raises(StopIteration):
        next(gen)

    assert len(calls) == 3
    assert calls[0] == ["docker", "info"]

    start_cmd = calls[1]
    assert start_cmd[0] == "docker" and start_cmd[1] == "run"
    assert "--rm" in start_cmd and "-d" in start_cmd
    assert start_cmd[-1] == probe_tests.SIGNAL_PG_FIXTURE_IMAGE
    assert _option_value(start_cmd, "-e") == "POSTGRES_PASSWORD=postgres"
    assert _option_value(start_cmd, "-p") == f"127.0.0.1:{parsed.port}:5432"

    container_name = _option_value(start_cmd, "--name")
    assert container_name.startswith("pantheon-signal-qa-")
    labels = _labels_from_cmd(start_cmd)
    assert labels[PURPOSE_LABEL] == "pantheon-signal-qa"
    assert int(labels[EXPIRES_LABEL]) > 0

    assert calls[2] == ["docker", "rm", "-f", "-v", container_name]


def test_signal_pg_dsn_cleans_up_container_on_readiness_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unset_dsn_env(monkeypatch)
    monkeypatch.setattr(probe_tests.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(probe_tests, "available_image", lambda images: images[0])
    now = 0.0

    def fake_sleep(_seconds: float) -> None:
        nonlocal now
        now += 31.0

    monkeypatch.setattr(probe_tests.time, "sleep", fake_sleep)
    monkeypatch.setattr(probe_tests.time, "monotonic", lambda: now)

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(probe_tests.subprocess, "run", fake_run)

    async def always_fail(dsn: str, timeout: float = 1):
        raise OSError("not ready")

    _fake_asyncpg(monkeypatch, always_fail)

    with pytest.raises(OSError, match="not ready"):
        next(probe_tests._signal_pg_dsn())

    assert len(calls) == 3
    container_name = _option_value(calls[1], "--name")
    assert calls[2] == ["docker", "rm", "-f", "-v", container_name]


def test_signal_pg_dsn_retries_on_rate_limit_and_falls_back_to_verified_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unset_dsn_env(monkeypatch)
    monkeypatch.setattr(probe_tests.shutil, "which", lambda name: "/usr/bin/docker")
    sleeps: list[float] = []
    monkeypatch.setattr(probe_tests.time, "sleep", lambda seconds: sleeps.append(seconds))

    calls: list[list[str]] = []
    pull_attempts = 0

    def fake_run(cmd, **kwargs):
        nonlocal pull_attempts
        calls.append(list(cmd))
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1, "", "No such image")
        if cmd[:2] != ["docker", "pull"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        pull_attempts += 1
        if pull_attempts <= 2:
            return subprocess.CompletedProcess(
                cmd,
                125,
                "",
                "docker: toomanyrequests: Rate exceeded",
            )
        return subprocess.CompletedProcess(cmd, 0, "container-id\n", "")

    monkeypatch.setattr(probe_tests.subprocess, "run", fake_run)

    class FakeConn:
        async def close(self) -> None:
            return None

    async def fake_connect(dsn: str, timeout: float = 1) -> FakeConn:
        return FakeConn()

    _fake_asyncpg(monkeypatch, fake_connect)

    gen = probe_tests._signal_pg_dsn()
    dsn = next(gen)
    assert probe_tests._validate_owned_loopback_pg_dsn(dsn) == dsn

    with pytest.raises(StopIteration):
        next(gen)

    pull_cmds = [c for c in calls if c[:2] == ["docker", "pull"]]
    start_cmds = [c for c in calls if c[:2] == ["docker", "run"]]
    assert [c[-1] for c in start_cmds] == ["mirror.gcr.io/library/postgres:16-alpine"]
    assert [c[-1] for c in pull_cmds] == [
        "public.ecr.aws/docker/library/postgres:16-alpine",
        "public.ecr.aws/docker/library/postgres:16-alpine",
        "mirror.gcr.io/library/postgres:16-alpine",
    ]
    assert sleeps == [3.0]
    container_name = _option_value(start_cmds[-1], "--name")
    assert calls[-1] == ["docker", "rm", "-f", "-v", container_name]


def test_signal_pg_dsn_fails_fast_on_non_rate_limit_start_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unset_dsn_env(monkeypatch)
    monkeypatch.setattr(probe_tests.shutil, "which", lambda name: "/usr/bin/docker")
    sleeps: list[float] = []
    monkeypatch.setattr(probe_tests.time, "sleep", lambda seconds: sleeps.append(seconds))
    _fake_asyncpg(monkeypatch, lambda *args, **kwargs: None)

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(
            cmd,
            125,
            "",
            "docker: invalid reference format",
        )

    monkeypatch.setattr(probe_tests.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError) as exc_info:
        next(probe_tests._signal_pg_dsn())

    msg = str(exc_info.value)
    assert "125" in msg
    assert probe_tests.SIGNAL_PG_FIXTURE_IMAGE in msg
    assert "invalid reference format" in msg
    assert sleeps == []
    assert [c[1] for c in calls] == ["info", "image", "image", "pull"]


def test_signal_pg_dsn_surfaces_all_errors_when_rate_limit_retries_exhaust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unset_dsn_env(monkeypatch)
    monkeypatch.setattr(probe_tests.shutil, "which", lambda name: "/usr/bin/docker")
    sleeps: list[float] = []
    monkeypatch.setattr(probe_tests.time, "sleep", lambda seconds: sleeps.append(seconds))
    _fake_asyncpg(monkeypatch, lambda *args, **kwargs: None)

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(
            cmd,
            125,
            "",
            "docker: toomanyrequests: Rate exceeded",
        )

    monkeypatch.setattr(probe_tests.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError) as exc_info:
        next(probe_tests._signal_pg_dsn())

    msg = str(exc_info.value)
    assert "public.ecr.aws/docker/library/postgres:16-alpine" in msg
    assert "mirror.gcr.io/library/postgres:16-alpine" in msg
    assert "toomanyrequests" in msg
    assert sleeps == [3.0, 3.0]
    assert [c[1] for c in calls] == ["info", "image", "image", "pull", "pull", "pull", "pull"]


def test_retirement_and_query_plan_suites_share_canonical_signal_pg_dsn() -> None:
    assert retirement_tests.signal_pg_dsn is probe_tests.signal_pg_dsn
    assert query_plan_tests.signal_pg_dsn is probe_tests.signal_pg_dsn
