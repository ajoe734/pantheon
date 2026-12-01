"""Container health-file contract, using deterministic clocks and the real probe."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from services.trade_journey import lifecycle_projector as lp


ROOT = Path(__file__).resolve().parents[2]
EPOCH = 1_800_000_000
READY = dict(status="ready", accepted_live=True, mode="live", backlog=0, quarantine_count=0)
NOT_READY = [
    {"status": "degraded"},
    {"accepted_live": False},
    {"mode": "recovery"},
    {"mode": "backfill"},
    {"mode": "replay"},
    {"backlog": 1},
    {"quarantine_count": 1},
    {"unresolved_quarantine_count": 1},
]


@pytest.fixture
def probe(tmp_path):
    service = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"][
        "loop-run-projector-scheduler"
    ]
    assert service["healthcheck"]["test"][0] == "CMD-SHELL"
    # Compose unescapes $$ before passing CMD-SHELL to /bin/sh.
    command = service["healthcheck"]["test"][1].replace("$$", "$")
    assert "python" not in command and "psql" not in command
    health_path = tmp_path / "health"
    bin_path = tmp_path / "bin"
    bin_path.mkdir()
    date = bin_path / "date"
    date.write_text('#!/bin/sh\n[ "$1" = +%s ] || exit 1\nprintf "%s\\n" "$TEST_EPOCH"\n')
    date.chmod(0o755)

    def run(*, now=EPOCH, max_age=None):
        env = dict(PATH=str(bin_path), TEST_EPOCH=str(now),
                   LIFECYCLE_PROJECTOR_HEALTH_FILE=str(health_path))
        if max_age is not None:
            env["LIFECYCLE_PROJECTOR_HEALTH_MAX_AGE_SECONDS"] = str(max_age)
        return subprocess.run(["/bin/sh", "-c", command], env=env,
                              capture_output=True, text=True, timeout=5).returncode

    return health_path, run


def test_fresh_ready_file_and_default_freshness_boundary(probe):
    path, run = probe
    writer = lp.ContainerHealthFile(path, wall_clock=lambda: EPOCH)
    assert writer.maybe_write(READY)
    assert path.stat().st_size < 2048
    assert run() == 0
    assert run(now=EPOCH + 120) == 0
    assert run(now=EPOCH + 121) != 0
    assert run(now=EPOCH - 1) != 0
    assert run(now=EPOCH + 121, max_age=300) == 0


def test_missing_health_file_is_unhealthy(probe):
    _, run = probe
    assert run() != 0


@pytest.mark.parametrize("change", NOT_READY)
def test_each_readiness_rule_matches_manual_healthcheck(change, probe, monkeypatch, capsys):
    path, run = probe
    controller = {**READY, **change}
    if "unresolved_quarantine_count" in change:
        controller.pop("quarantine_count")
    monkeypatch.setattr(lp, "_configured_relational_projector",
                        lambda: SimpleNamespace(controller=controller))
    assert lp.healthcheck() == 1
    assert '"ready":false' in capsys.readouterr().out
    lp.ContainerHealthFile(path, wall_clock=lambda: EPOCH).maybe_write(controller)
    assert path.read_text() == f"{EPOCH} 0\n"
    assert run() != 0


@pytest.mark.parametrize("contents", ["", "broken\n", "0 1\n", "1800000000 2\n",
                                     "1800000000 1 extra\n", "-1 1\n",
                                     "x 1\n", "1800000000 1\n"])
def test_malformed_or_stale_health_file_fails_closed(contents, probe):
    path, run = probe
    path.write_text(contents)
    assert run(now=EPOCH + 121) != 0


@pytest.mark.parametrize("max_age", ["invalid", "-1", "1;exit 0"])
def test_invalid_freshness_setting_fails_closed(max_age, probe):
    path, run = probe
    path.write_text(f"{EPOCH} 1\n")
    assert run(max_age=max_age) != 0


def test_throttle_is_monotonic_and_publishes_at_five_second_boundary(tmp_path):
    clock = SimpleNamespace(mono=0.0, wall=EPOCH)
    path = tmp_path / "health"
    writer = lp.ContainerHealthFile(path, monotonic_clock=lambda: clock.mono,
                                    wall_clock=lambda: clock.wall)
    writes = []
    for tick in range(61):
        clock.mono = tick
        clock.wall = EPOCH + tick
        if writer.maybe_write(READY):
            writes.append(tick)
    assert writes == list(range(0, 61, 5))
    clock.mono = 64.999
    clock.wall = EPOCH - 100  # Wall-clock adjustment cannot bypass throttling.
    assert not writer.maybe_write({})
    clock.mono = 65
    assert writer.maybe_write({})
    assert path.read_text() == f"{EPOCH - 100} 0\n"
    assert list(tmp_path.iterdir()) == [path]


def test_atomic_replace_and_temporary_cleanup(tmp_path, monkeypatch):
    path = tmp_path / "health"
    old = f"{EPOCH - 5} 0\n"
    path.write_text(old)
    replace = Path.replace

    def observe(temporary, target):
        assert temporary.parent == target.parent
        assert target.read_text() == old
        assert temporary.read_text() == f"{EPOCH} 1\n"
        return replace(temporary, target)

    monkeypatch.setattr(Path, "replace", observe)
    writer = lp.ContainerHealthFile(path, wall_clock=lambda: EPOCH)
    writer.maybe_write(READY)
    assert path.read_text() == f"{EPOCH} 1\n"
    assert not writer.temporary.exists()

    def fail(*args):
        raise OSError("rename failed")

    monkeypatch.setattr(Path, "replace", fail)
    writer.last_write = None
    with pytest.raises(OSError, match="rename failed"):
        writer.maybe_write({})
    assert path.read_text() == f"{EPOCH} 1\n"
    assert not writer.temporary.exists()


def test_process_restart_discards_previous_health_and_temporary_file(tmp_path):
    writer = lp.ContainerHealthFile(tmp_path / "health")
    writer.path.write_text(f"{EPOCH} 1\n")
    writer.temporary.write_text("partial")
    writer.reset()
    assert list(tmp_path.iterdir()) == []


def test_worker_publishes_after_polls_and_source_failure_even_if_db_failure_record_fails(
    tmp_path, monkeypatch,
):
    clock = SimpleNamespace(now=0)
    path = tmp_path / "health"
    path.write_text(f"{EPOCH} 1\n")
    writer = lp.ContainerHealthFile(path, monotonic_clock=lambda: clock.now,
                                    wall_clock=lambda: EPOCH + clock.now)
    states = []
    projector = SimpleNamespace(checkpoint=0, controller=dict(READY))

    def failure(*args):
        raise OSError("failure DB write also unavailable")

    projector.record_source_failure = failure
    projector.record_poll = lambda **kwargs: None

    class Source:
        async def verify_read_contract(self):
            assert not path.exists()  # Startup cannot inherit stale readiness.

        async def high_watermark(self):
            return 0

        async def start_listener(self):
            pass

        async def fetch_after(self, *args, **kwargs):
            if clock.now == 5:
                raise OSError("source unavailable")
            return []

        async def wait(self, interval):
            assert interval <= 30
            states.append(path.read_text())
            clock.now += 5

        async def close(self):
            pass

    monkeypatch.setenv("TELEMETRY_DB_DSN", "postgresql://fake")
    monkeypatch.setenv("LIFECYCLE_PROJECTOR_POLL_SECONDS", "60")
    monkeypatch.setenv("LIFECYCLE_PROJECTOR_MAX_TICKS", "3")
    monkeypatch.setattr(lp, "ContainerHealthFile", lambda: writer)
    monkeypatch.setattr(lp, "PostgresLifecycleSource", lambda *args, **kwargs: Source())
    monkeypatch.setattr(lp, "_configured_relational_projector", lambda: projector)
    monkeypatch.setattr(lp, "_configured_sweeper", lambda *args: None)
    monkeypatch.setattr(lp, "_configured_receipt_pruner", lambda *args: None)
    assert asyncio.run(lp.run_worker()) == 0
    assert states == [f"{EPOCH} 1\n", f"{EPOCH + 5} 0\n"]
    assert path.read_text() == f"{EPOCH + 10} 1\n"


def test_compose_cadence_and_ephemeral_path():
    service = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"][
        "loop-run-projector-scheduler"
    ]
    health = service["healthcheck"]
    assert {key: health[key] for key in ("interval", "timeout", "retries", "start_period")} == {
        "interval": "15s", "timeout": "10s", "retries": 20, "start_period": "600s",
    }
    path = service["environment"]["LIFECYCLE_PROJECTOR_HEALTH_FILE"]
    assert path == str(lp.CONTAINER_HEALTH_FILE)
    for volume in service["volumes"]:
        assert not Path(path).is_relative_to(volume.split(":")[1])


def test_manual_healthcheck_remains_relational_and_does_not_read_file(monkeypatch, capsys):
    monkeypatch.setattr(lp, "_configured_relational_projector",
                        lambda: SimpleNamespace(controller=READY))

    def forbidden(*args, **kwargs):
        pytest.fail("manual healthcheck must not use container health file")

    monkeypatch.setattr(lp, "ContainerHealthFile", forbidden)
    assert lp.healthcheck() == 0
    assert json.loads(capsys.readouterr().out)["controller"] == READY
