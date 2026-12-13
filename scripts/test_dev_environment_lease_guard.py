from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import email.utils
import hashlib
import http.server
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPT = REPO_ROOT / "scripts" / "run_with_dev_environment_lease.sh"
LEASE_CLI = REPO_ROOT / "scripts" / "dev_environment_lease.py"
TOKEN_ENV = "PANTHEON_ENVIRONMENT_LEASE_TOKEN"
TEST_TOKEN = "guard-adjacent-cli-test-token"
TEST_LEASE_ID = "11111111-1111-4111-8111-111111111111"


FAKE_ADJACENT_CLI = r'''#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path

TOKEN_ENV = "PANTHEON_ENVIRONMENT_LEASE_TOKEN"


def option(name: str) -> str:
    index = sys.argv.index(name)
    return sys.argv[index + 1]


def start_ticks(pid: int) -> int:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return int(raw[raw.rfind(")") + 1 :].strip().split()[19])


def resolve_argument(pid: int, value: str) -> str:
    path = Path(value)
    if not path.is_absolute():
        path = Path(os.readlink(f"/proc/{pid}/cwd")) / path
    return str(path.resolve())


command = sys.argv[1]
if command == "heartbeat-loop":
    state_file = str(Path(option("--state-file")).resolve())
    identity_file = Path(option("--identity-json-out"))
    pid = os.getpid()
    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    identity_file.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "status": "running",
                "pid": pid,
                "startTicks": start_ticks(pid),
                "cmdlineSha256": hashlib.sha256(cmdline).hexdigest(),
                "expectedCli": str(Path(__file__).resolve()),
                "stateFile": state_file,
                "recordedAt": "2026-07-13T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    if os.environ.get("FAKE_HEARTBEAT_IGNORE_TERM") == "1":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGTERM, lambda *_args: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_args: sys.exit(0))
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    while True:
        time.sleep(1)

if command == "verify-heartbeat-identity":
    assert TOKEN_ENV not in os.environ
    identity = json.loads(Path(option("--identity-file")).read_text(encoding="utf-8"))
    pid = int(option("--pid"))
    expected_cli = str(Path(option("--expected-cli")).resolve())
    state_file = str(Path(option("--state-file")).resolve())
    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    arguments = [os.fsdecode(part) for part in cmdline.rstrip(b"\0").split(b"\0")]
    assert identity["pid"] == pid
    assert identity["startTicks"] == start_ticks(pid)
    assert identity["cmdlineSha256"] == hashlib.sha256(cmdline).hexdigest()
    assert identity["expectedCli"] == expected_cli
    assert identity["stateFile"] == state_file
    assert any(resolve_argument(pid, value) == expected_cli for value in arguments)
    state_index = arguments.index("--state-file")
    assert resolve_argument(pid, arguments[state_index + 1]) == state_file
    print('{"status":"verified"}')
    raise SystemExit(0)

if command == "verify":
    token = os.environ.get(TOKEN_ENV, "").encode("utf-8")
    assert hashlib.sha256(token).hexdigest() == os.environ["FAKE_EXPECTED_TOKEN_SHA256"]
    count_file = Path(os.environ["FAKE_VERIFY_COUNT_FILE"])
    count = int(count_file.read_text(encoding="utf-8") or "0") + 1
    count_file.write_text(f"{count}\n", encoding="utf-8")
    fail_at = int(os.environ.get("FAKE_VERIFY_FAIL_AT", "0"))
    if fail_at and count >= fail_at:
        print("simulated GitHub API outage", file=sys.stderr)
        raise SystemExit(78)
    print('{"status":"verified"}')
    raise SystemExit(0)

raise SystemExit(f"unsupported fake CLI command: {command}")
'''


NESTED_TARGET = r'''
grandchild_file="$1"
pid_file="$2"
(
  sleep 30 &
  grandchild=$!
  printf '%s\n' "${grandchild}" >"${grandchild_file}"
  wait "${grandchild}"
) &
nested=$!
sleep 30 &
background=$!
while [[ ! -s "${grandchild_file}" ]]; do sleep 0.02; done
grandchild="$(tr -d '[:space:]' <"${grandchild_file}")"
printf '%s %s %s %s\n' "$$" "${nested}" "${background}" "${grandchild}" >"${pid_file}"
wait
'''


def wait_for_file(path: Path, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while (not path.exists() or path.stat().st_size == 0) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists() and path.stat().st_size > 0, f"timed out waiting for {path}"


def process_state(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return ""
    close = raw.rfind(")")
    return raw[close + 1 :].strip().split()[0] if close >= 0 else ""


def assert_processes_terminated(pids: list[int]) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if all(process_state(pid) in ("", "Z", "X", "x") for pid in pids):
            return
        time.sleep(0.05)
    states = {pid: process_state(pid) for pid in pids}
    assert False, f"guarded process group still has live members: {states}"


def prepare_fixture(root: Path) -> dict[str, Path]:
    guard_dir = root / "guard"
    guard_dir.mkdir()
    guard = guard_dir / GUARD_SCRIPT.name
    shutil.copy2(GUARD_SCRIPT, guard)
    adjacent_cli = guard_dir / "dev_environment_lease.py"
    adjacent_cli.write_text(FAKE_ADJACENT_CLI, encoding="utf-8")
    adjacent_cli.chmod(0o755)

    paths = {
        "guard": guard,
        "cli": adjacent_cli,
        "state": root / "state.json",
        "heartbeat_pid": root / "heartbeat.pid",
        "heartbeat_identity": root / "heartbeat-identity.json",
        "failure": root / "guard-failure.json",
        "verify_count": root / "verify-count.txt",
        "target_pids": root / "target-pids.txt",
        "grandchild": root / "grandchild.pid",
    }
    paths["state"].write_text(
        json.dumps({"leaseId": TEST_LEASE_ID, "expectedBackendSha": "a" * 40})
        + "\n",
        encoding="utf-8",
    )
    paths["verify_count"].write_text("0\n", encoding="utf-8")
    return paths


def start_fake_heartbeat(
    paths: dict[str, Path], *, ignore_term: bool = False
) -> subprocess.Popen[str]:
    environment = dict(os.environ)
    environment.pop(TOKEN_ENV, None)
    if ignore_term:
        environment["FAKE_HEARTBEAT_IGNORE_TERM"] = "1"
    heartbeat = subprocess.Popen(
        [
            sys.executable,
            str(paths["cli"]),
            "heartbeat-loop",
            "--state-file",
            str(paths["state"]),
            "--identity-json-out",
            str(paths["heartbeat_identity"]),
        ],
        env=environment,
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    paths["heartbeat_pid"].write_text(f"{heartbeat.pid}\n", encoding="utf-8")
    wait_for_file(paths["heartbeat_identity"])
    return heartbeat


def guard_environment(paths: dict[str, Path], *, fail_at: int = 0) -> dict[str, str]:
    return {
        **os.environ,
        "TARGET_ENV": "dev",
        TOKEN_ENV: TEST_TOKEN,
        "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(
            paths["heartbeat_pid"]
        ),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(
            paths["heartbeat_identity"]
        ),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_VERIFY_INTERVAL_SECONDS": "1",
        "PANTHEON_DEV_ENVIRONMENT_LEASE_MAX_HEARTBEAT_AGE_SECONDS": "120",
        "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(
            TEST_TOKEN.encode("utf-8")
        ).hexdigest(),
        "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
        "FAKE_VERIFY_FAIL_AT": str(fail_at),
    }


def start_nested_guard(
    paths: dict[str, Path],
    *,
    fail_at: int = 0,
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    environment = guard_environment(paths, fail_at=fail_at)
    environment.update(extra_env or {})
    guard = subprocess.Popen(
        [
            "bash",
            str(paths["guard"]),
            "bash",
            "-c",
            NESTED_TARGET,
            "lease-target",
            str(paths["grandchild"]),
            str(paths["target_pids"]),
        ],
        cwd=REPO_ROOT,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    wait_for_file(paths["target_pids"])
    return guard


def read_target_pids(path: Path) -> list[int]:
    return [int(value) for value in path.read_text(encoding="utf-8").split()]


def assert_secret_absent_from_process(pid: int, secret: str) -> None:
    encoded = secret.encode("utf-8")
    assert encoded not in Path(f"/proc/{pid}/cmdline").read_bytes()
    assert encoded not in Path(f"/proc/{pid}/environ").read_bytes()


def stop_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.kill()
    process.wait(timeout=3)


def test_real_cli_heartbeat_identity_binds_pid_start_cmdline_cli_and_state() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state_file = root / "state.json"
        identity_file = root / "heartbeat-identity.json"
        state_file.write_text("{}\n", encoding="utf-8")
        environment = dict(os.environ)
        environment.pop(TOKEN_ENV, None)
        heartbeat = subprocess.Popen(
            [
                sys.executable,
                str(LEASE_CLI),
                "heartbeat-loop",
                "--owner-pid", str(os.getpid()),
                "--state-file",
                str(state_file),
                "--ttl-seconds",
                "30",
                "--interval-seconds",
                "10",
                "--identity-json-out",
                str(identity_file),
                "--token-stdin",
            ],
            env=environment,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert heartbeat.stdin is not None
            heartbeat.stdin.write("identity-test-token\n")
            heartbeat.stdin.close()
            heartbeat.stdin = None
            wait_for_file(identity_file)
            assert_secret_absent_from_process(heartbeat.pid, "identity-test-token")
            verified = subprocess.run(
                [
                    sys.executable,
                    str(LEASE_CLI),
                    "verify-heartbeat-identity",
                    "--identity-file",
                    str(identity_file),
                    "--pid",
                    str(heartbeat.pid),
                    "--expected-cli",
                    str(LEASE_CLI),
                    "--state-file",
                    str(state_file),
                ],
                cwd=REPO_ROOT,
                env=environment,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
            assert verified.returncode == 0, verified.stderr

            identity = json.loads(identity_file.read_text(encoding="utf-8"))
            identity["startTicks"] += 1
            identity_file.write_text(json.dumps(identity) + "\n", encoding="utf-8")
            rejected = subprocess.run(
                [
                    sys.executable,
                    str(LEASE_CLI),
                    "verify-heartbeat-identity",
                    "--identity-file",
                    str(identity_file),
                    "--pid",
                    str(heartbeat.pid),
                    "--expected-cli",
                    str(LEASE_CLI),
                    "--state-file",
                    str(state_file),
                ],
                cwd=REPO_ROOT,
                env=environment,
                text=True,
                capture_output=True,
                timeout=5,
                check=False,
            )
            assert rejected.returncode == 75
            assert "startTicks mismatch" in rejected.stderr
        finally:
            if heartbeat.poll() is None:
                heartbeat.terminate()
            heartbeat.communicate(timeout=3)


def test_periodic_remote_verify_outage_kills_entire_isolated_process_group() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        paths = prepare_fixture(Path(tmp))
        malicious_log = Path(tmp) / "malicious-cli.log"
        malicious_cli = Path(tmp) / "malicious-cli.py"
        malicious_cli.write_text(
            f"from pathlib import Path\nPath({str(malicious_log)!r}).write_text('used')\n",
            encoding="utf-8",
        )
        heartbeat = start_fake_heartbeat(paths)
        guard = start_nested_guard(
            paths,
            fail_at=2,
            extra_env={"PANTHEON_DEV_ENVIRONMENT_LEASE_CLI": str(malicious_cli)},
        )
        try:
            target_pids = read_target_pids(paths["target_pids"])
            assert_secret_absent_from_process(guard.pid, TEST_TOKEN)
            assert_secret_absent_from_process(heartbeat.pid, TEST_TOKEN)
            for target_pid in target_pids:
                assert_secret_absent_from_process(target_pid, TEST_TOKEN)
            parent_pid = target_pids[0]
            assert os.getpgid(parent_pid) == parent_pid
            assert os.getsid(parent_pid) == parent_pid
            assert all(os.getpgid(pid) == parent_pid for pid in target_pids)
            _stdout, stderr = guard.communicate(timeout=10)
            heartbeat.wait(timeout=3)
        finally:
            stop_process(guard)
            stop_process(heartbeat)

        assert guard.returncode == 75, stderr
        assert "remote lease verification failed" in stderr
        assert int(paths["verify_count"].read_text(encoding="utf-8")) >= 2
        assert not malicious_log.exists()
        assert_processes_terminated(target_pids)


def test_nonzero_command_stops_heartbeat_and_preserves_exit_evidence() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        paths = prepare_fixture(Path(tmp))
        heartbeat = start_fake_heartbeat(paths)
        completed = subprocess.run(
            ["bash", str(paths["guard"]), "bash", "-c", "exit 42"],
            cwd=REPO_ROOT,
            env=guard_environment(paths),
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        try:
            heartbeat.wait(timeout=3)
        finally:
            stop_process(heartbeat)

        assert completed.returncode == 75, completed.stderr
        failure = json.loads(paths["failure"].read_text(encoding="utf-8"))
        assert failure["status"] == "guarded_command_failed"
        assert failure["exitStatus"] == 42, (completed.stdout, completed.stderr, failure)
        assert heartbeat.poll() is not None


def test_initial_and_final_remote_verify_failures_stop_heartbeat() -> None:
    for fail_at, expected_count in ((1, 1), (2, 2)):
        with tempfile.TemporaryDirectory() as tmp:
            paths = prepare_fixture(Path(tmp))
            heartbeat = start_fake_heartbeat(paths)
            completed = subprocess.run(
                ["bash", str(paths["guard"]), "true"],
                cwd=REPO_ROOT,
                env=guard_environment(paths, fail_at=fail_at),
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            try:
                heartbeat.wait(timeout=3)
            finally:
                stop_process(heartbeat)

            assert completed.returncode == 75, completed.stderr
            assert (
                int(paths["verify_count"].read_text(encoding="utf-8"))
                == expected_count
            )
            assert heartbeat.poll() is not None


def test_deploy_step_guard_does_not_retry_failed_remote_verify() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        paths = prepare_fixture(Path(tmp))
        heartbeat = start_fake_heartbeat(paths)
        completed = subprocess.run(
            ["bash", str(paths["guard"]), "true"],
            cwd=REPO_ROOT,
            env=guard_environment(paths, fail_at=1),
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        try:
            heartbeat.wait(timeout=3)
        finally:
            stop_process(heartbeat)

        assert completed.returncode == 75, completed.stderr
        assert int(paths["verify_count"].read_text(encoding="utf-8")) == 1
        assert heartbeat.poll() is not None


def test_term_resistant_heartbeat_is_killed_after_identity_safe_wait() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        paths = prepare_fixture(Path(tmp))
        heartbeat = start_fake_heartbeat(paths, ignore_term=True)
        completed = subprocess.run(
            ["bash", str(paths["guard"]), "bash", "-c", "exit 42"],
            cwd=REPO_ROOT,
            env=guard_environment(paths),
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        try:
            heartbeat.wait(timeout=3)
        finally:
            stop_process(heartbeat)

        assert completed.returncode == 75, completed.stderr
        assert heartbeat.returncode == -signal.SIGKILL


def test_cancellation_stops_command_group_and_heartbeat() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        paths = prepare_fixture(Path(tmp))
        heartbeat = start_fake_heartbeat(paths)
        guard = start_nested_guard(paths)
        target_pids = read_target_pids(paths["target_pids"])
        guard.terminate()
        try:
            _stdout, stderr = guard.communicate(timeout=10)
            heartbeat.wait(timeout=3)
        finally:
            stop_process(guard)
            stop_process(heartbeat)

        assert guard.returncode == 143, stderr
        assert heartbeat.poll() is not None
        assert_processes_terminated(target_pids)


def test_stopped_heartbeat_kills_nested_and_background_processes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        paths = prepare_fixture(Path(tmp))
        heartbeat = start_fake_heartbeat(paths)
        guard = start_nested_guard(paths)
        try:
            target_pids = read_target_pids(paths["target_pids"])
            os.kill(heartbeat.pid, signal.SIGSTOP)
            _stdout, stderr = guard.communicate(timeout=10)
            heartbeat.wait(timeout=3)
        finally:
            if heartbeat.poll() is None:
                os.kill(heartbeat.pid, signal.SIGCONT)
            stop_process(guard)
            stop_process(heartbeat)

        assert guard.returncode == 75, stderr
        assert any(
            message in stderr
            for message in (
                "lease heartbeat identity/health was lost",
                "lease heartbeat was lost during remote verification",
            )
        ), stderr
        assert_processes_terminated(target_pids)


def test_guard_rejects_unsafe_heartbeat_states_and_cli_override() -> None:
    script = GUARD_SCRIPT.read_text(encoding="utf-8")
    assert 'LEASE_CLI="${SCRIPT_DIR}/dev_environment_lease.py"' in script
    assert "PANTHEON_DEV_ENVIRONMENT_LEASE_CLI:-" not in script
    assert '""|T*|t*|Z*|X*|x*) return 1 ;;' in script
    assert 'D*) return 1 ;;' not in script
    assert "verify-heartbeat-identity" in script
    assert "REMOTE_VERIFY_INTERVAL_SECONDS" in script
    assert 'kill -TERM -- "-${pgid}"' in script
    assert 'kill -KILL -- "-${pgid}"' in script

    quarantine = script.split("stop_heartbeat_for_quarantine() {", 1)[1].split(
        "\n}\n\ncleanup_command()", 1
    )[0]
    term_index = quarantine.index('kill -TERM "${heartbeat_pid}"')
    continue_index = quarantine.index('kill -CONT "${heartbeat_pid}"')
    kill_index = quarantine.index('kill -KILL "${heartbeat_pid}"')
    assert term_index < continue_index < kill_index
    assert quarantine[term_index:continue_index].count(
        "heartbeat_identity_matches"
    ) == 1
    assert quarantine.count('kill -CONT "${heartbeat_pid}"') == 1
    assert 'kill -CONT "${heartbeat_pid}"' not in quarantine[kill_index:]


def test_heartbeat_survives_subshell_step_exit_and_sighup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        paths = prepare_fixture(root)

        # Launch heartbeat via a subshell step that disowns and exits, simulating GHA step lifecycle
        step_script = f"""
        python3 "{paths['cli']}" heartbeat-loop \
            --state-file "{paths['state']}" \
            --identity-json-out "{paths['heartbeat_identity']}" \
            >/dev/null 2>&1 &
        pid=$!
        disown "$pid" 2>/dev/null || true
        printf '%s\\n' "$pid" > "{paths['heartbeat_pid']}"
        """
        subshell = subprocess.run(
            ["bash", "-c", step_script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        wait_for_file(paths["heartbeat_identity"])
        heartbeat_pid = int(paths["heartbeat_pid"].read_text(encoding="utf-8").strip())

        try:
            # Send SIGHUP to the detached heartbeat process; it must ignore it and stay alive
            if hasattr(signal, "SIGHUP"):
                os.kill(heartbeat_pid, signal.SIGHUP)
            time.sleep(0.1)

            # Guarded command execution in the subsequent step must succeed under this heartbeat
            completed = subprocess.run(
                ["bash", str(paths["guard"]), "echo", "deploy-step-ok"],
                cwd=REPO_ROOT,
                env=guard_environment(paths),
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            assert completed.returncode == 0, completed.stderr
            assert "deploy-step-ok" in completed.stdout
        finally:
            try:
                os.kill(heartbeat_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def test_rate_limited_heartbeat_loss_preserves_rate_limit_failure_json_for_compensation() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        paths = prepare_fixture(root)
        rate_limit_failure = {
            "schemaVersion": 1,
            "status": "lost",
            "reason": "rate_limited",
            "rateLimitKind": "primary",
            "rateLimitResetAt": "2026-11-14T07:58:56Z",
            "resource": "pantheon-dev-hosted",
            "repository": "ajoe734/pantheon",
            "branch": "pantheon-environment-leases",
            "path": "leases/dev-hosted.json",
            "detectedAt": "2026-11-14T07:50:54Z",
            "error": "GitHub API 403: API rate limit exceeded for user ID 169176954.",
        }
        paths["failure"].write_text(
            json.dumps(rate_limit_failure, indent=2) + "\n", encoding="utf-8"
        )
        completed = subprocess.run(
            ["bash", str(paths["guard"]), "echo", "should-not-run"],
            cwd=REPO_ROOT,
            env=guard_environment(paths),
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert completed.returncode == 75, completed.stderr
        assert "should-not-run" not in completed.stdout
        persisted = json.loads(paths["failure"].read_text(encoding="utf-8"))
        assert persisted["reason"] == "rate_limited"
        assert persisted["rateLimitResetAt"] == "2026-11-14T07:58:56Z"


class _HeartbeatClock:
    """Pause inside the first poll after two renewals, until the owner is a zombie."""

    def __init__(self, root: Path, interval: float):
        self.root = root
        self.pause_at = 2 * interval
        self.elapsed = 0.0

    def monotonic(self) -> float:
        return self.elapsed

    def sleep(self, seconds: float) -> None:
        if self.elapsed == self.pause_at:
            (self.root / "poll-started").write_text(str(self.elapsed))
            wait_for_file(self.root / "owner-exited")
        self.elapsed += seconds
        (self.root / "clock").write_text(str(self.elapsed))


def _make_real_cli_proxy_fixture(
    root: Path, api_url: str, *, controlled_interval: float | None = None
) -> dict[str, Path]:
    guard_dir = root / "guard"
    guard_dir.mkdir()
    guard = guard_dir / GUARD_SCRIPT.name
    shutil.copy2(GUARD_SCRIPT, guard)
    adjacent_cli = guard_dir / "dev_environment_lease.py"
    clock_setup = ""
    if controlled_interval is not None:
        clock_setup = (
            "from pathlib import Path\n"
            "from test_dev_environment_lease_guard import _HeartbeatClock\n"
            f"lease.time = _HeartbeatClock(Path({str(root)!r}), {controlled_interval!r})\n"
        )
    adjacent_cli.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"sys.path.insert(0, {str(LEASE_CLI.parent)!r})\n"
        "import dev_environment_lease as lease\n"
        "argv = list(sys.argv[1:])\n"
        "if argv and argv[0] in ('verify', 'heartbeat-loop', 'acquire', 'release'):\n"
        f"    argv.extend(['--api-url', {api_url!r}])\n"
        f"{clock_setup}"
        "lease.__file__ = __file__\n"
        "sys.argv = [__file__, *argv]\n"
        "lease.main()\n",
        encoding="utf-8",
    )
    adjacent_cli.chmod(0o755)
    return {
        "guard": guard,
        "cli": adjacent_cli,
        "state": root / "state.json",
        "heartbeat_pid": root / "heartbeat.pid",
        "heartbeat_identity": root / "heartbeat-identity.json",
        "failure": root / "guard-failure.json",
        "shutdown": root / "heartbeat-stop.json",
        "heartbeat_log": root / "heartbeat.log",
    }


class _MockGitHubLeaseServer:
    def __init__(
        self, initial_state: dict, content_sha: str, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.lock = threading.Lock()
        self.state = dict(initial_state)
        self.content_sha = content_sha
        self.deleted_at = None
        self.put_count = 0
        self.post_reset_puts = 0
        self.mode = "ok"
        self.remaining = 4900
        self.reset_at = datetime.now(timezone.utc) + timedelta(minutes=30)
        self.quota_403_until: float = 0.0
        self.quota_403_reset_at: datetime | None = None
        self.foreign_after_reset = False
        self.secondary_429 = False
        self.plain_403 = False

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _format: str, *_args: object) -> None:
                return

            def _send(self, status: int, body: dict, extra_headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(body).encode("utf-8")
                now_dt = datetime.now(timezone.utc)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Date", email.utils.format_datetime(now_dt, usegmt=True))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _maybe_fail(self) -> bool:
                with outer.lock:
                    if outer.plain_403:
                        self._send(
                            403,
                            {"message": "Resource not accessible by integration"},
                            {"X-RateLimit-Remaining": "4900"},
                        )
                        return True
                    if outer.secondary_429:
                        self._send(
                            429,
                            {"message": "You have exceeded a secondary rate limit."},
                            {"Retry-After": "180"},
                        )
                        return True
                    if outer.quota_403_until and time.monotonic() < outer.quota_403_until:
                        reset_dt = outer.quota_403_reset_at or (
                            datetime.now(timezone.utc) + timedelta(seconds=600)
                        )
                        self._send(
                            403,
                            {"message": "API rate limit exceeded for user ID 169176954."},
                            {
                                "X-RateLimit-Remaining": "0",
                                "X-RateLimit-Reset": str(int(reset_dt.timestamp())),
                            },
                        )
                        return True
                    if outer.foreign_after_reset and outer.quota_403_until and time.monotonic() >= outer.quota_403_until:
                        outer.state["leaseId"] = "22222222-2222-4222-8222-222222222222"
                        outer.state["owner"] = "pantheon:foreign-holder"
                        outer.content_sha = "f" * 40
                return False

            def do_GET(self) -> None:
                if self._maybe_fail():
                    return
                with outer.lock:
                    encoded = base64.b64encode(
                        (json.dumps(outer.state, sort_keys=True) + "\n").encode("utf-8")
                    ).decode("ascii")
                    payload = {
                        "encoding": "base64",
                        "content": encoded,
                        "sha": outer.content_sha,
                    }
                    headers = {
                        "X-RateLimit-Remaining": str(outer.remaining),
                        "X-RateLimit-Reset": str(int(outer.reset_at.timestamp())),
                    }
                self._send(200, payload, headers)

            def do_DELETE(self) -> None:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with outer.lock:
                    if self.headers.get("Authorization") != f"Bearer {TEST_TOKEN}":
                        self._send(401, {})
                        return
                    if request["sha"] != outer.content_sha or outer.deleted_at is not None:
                        self._send(409, {})
                        return
                    outer.deleted_at = clock()
                self._send(200, {})

            def do_PUT(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                if self._maybe_fail():
                    return
                req = json.loads(raw.decode("utf-8"))
                with outer.lock:
                    if req.get("sha") != outer.content_sha:
                        self._send(409, {"message": "CAS conflict"})
                        return
                    outer.state = json.loads(base64.b64decode(req["content"]).decode("utf-8"))
                    outer.put_count += 1
                    if outer.quota_403_until and time.monotonic() >= outer.quota_403_until:
                        outer.post_reset_puts += 1
                    outer.content_sha = f"{outer.put_count:040x}"
                    headers = {
                        "X-RateLimit-Remaining": str(max(0, outer.remaining - 1)),
                        "X-RateLimit-Reset": str(int(outer.reset_at.timestamp())),
                    }
                    new_sha = outer.content_sha
                self._send(200, {"content": {"sha": new_sha}}, headers)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _start_real_heartbeat(
    paths: dict[str, Path], *, interval_seconds: float = 1.0, ttl_seconds: int = 30,
    owner_pid: int | None = None,
) -> subprocess.Popen[str]:
    env = dict(os.environ)
    env.pop(TOKEN_ENV, None)
    env.pop("GITHUB_ACTIONS", None)
    log_handle = open(paths["heartbeat_log"], "w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            str(paths["cli"]),
            "heartbeat-loop",
            "--owner-pid", str(owner_pid if owner_pid is not None else os.getpid()),
            "--state-file",
            str(paths["state"]),
            "--ttl-seconds",
            str(ttl_seconds),
            "--interval-seconds",
            str(interval_seconds),
            "--failure-json-out",
            str(paths["failure"]),
            "--shutdown-json-out",
            str(paths["shutdown"]),
            "--identity-json-out",
            str(paths["heartbeat_identity"]),
            "--token-stdin",
        ],
        env=env,
        text=True,
        stdin=subprocess.PIPE,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    assert proc.stdin is not None
    proc.stdin.write(TEST_TOKEN + "\n")
    proc.stdin.close()
    proc.stdin = None
    log_handle.close()
    paths["heartbeat_pid"].write_text(f"{proc.pid}\n", encoding="utf-8")
    wait_for_file(paths["heartbeat_identity"])
    return proc


def _real_guard_env(paths: dict[str, Path], *, verify_interval: int = 1) -> dict[str, str]:
    return {
        **os.environ,
        "TARGET_ENV": "dev",
        TOKEN_ENV: TEST_TOKEN,
        "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_LOG": str(paths["heartbeat_log"]),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_VERIFY_INTERVAL_SECONDS": str(verify_interval),
        "PANTHEON_DEV_ENVIRONMENT_LEASE_MAX_HEARTBEAT_AGE_SECONDS": "120",
    }


def _initial_lease_state(now: datetime, *, expires: datetime) -> dict:
    return {
        "schemaVersion": 1,
        "resource": "pantheon-dev-environment",
        "mode": "deployment",
        "owner": "pantheon:ajoe734/pantheon:47959867093:1",
        "leaseId": TEST_LEASE_ID,
        "acquiredAt": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "heartbeatAt": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "expiresAt": expires.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "repository": "ajoe734/execute-plans",
        "branch": "environment-coordination",
        "path": ".pantheon/environment-leases/pantheon-dev-environment.json",
        "expectedBackendSha": "a" * 40,
        "runUrl": "https://github.com/ajoe734/pantheon/actions/runs/47959867093",
    }


def test_root_47959867093_guard_ends_deploy_when_unextended_heartbeat_hits_12min_quota_403() -> None:
    now = datetime.now(timezone.utc)
    initial = _initial_lease_state(now, expires=now + timedelta(seconds=300))
    mock_gh = _MockGitHubLeaseServer(initial, "1" * 40)
    mock_gh.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _make_real_cli_proxy_fixture(root, mock_gh.url)
            paths["state"].write_text(
                json.dumps({**initial, "contentSha": "1" * 40}) + "\n", encoding="utf-8"
            )
            heartbeat = _start_real_heartbeat(paths, interval_seconds=1.0, ttl_seconds=300)
            switch_marker = root / "switch-happened"
            try:
                guard = subprocess.Popen(
                    [
                        "bash",
                        str(paths["guard"]),
                        "bash",
                        "-c",
                        f"sleep 15; touch {switch_marker}",
                    ],
                    cwd=REPO_ROOT,
                    env=_real_guard_env(paths, verify_interval=1),
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                time.sleep(0.6)
                with mock_gh.lock:
                    mock_gh.quota_403_until = time.monotonic() + 720.0
                    mock_gh.quota_403_reset_at = datetime.now(timezone.utc) + timedelta(minutes=12)
                _stdout, stderr = guard.communicate(timeout=15)
                heartbeat.wait(timeout=5)
            finally:
                stop_process(heartbeat)

            assert guard.returncode == 75, stderr
            assert not switch_marker.exists()
            failure = json.loads(paths["failure"].read_text(encoding="utf-8"))
            assert failure["status"] == "lost"
            assert failure["reason"] == "rate_limited"
    finally:
        mock_gh.stop()


def test_guard_and_heartbeat_survive_primary_quota_403_inside_verified_expires_at_without_starving_command() -> None:
    now = datetime.now(timezone.utc)
    initial = _initial_lease_state(now, expires=now + timedelta(seconds=30))
    initial_sha = "1" * 40
    mock_gh = _MockGitHubLeaseServer(initial, initial_sha)
    # First renewal observes remaining < 1500 and extends expiresAt to reset + 120s.
    reset_target = now + timedelta(seconds=6)
    mock_gh.remaining = 1200
    mock_gh.reset_at = reset_target
    mock_gh.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _make_real_cli_proxy_fixture(root, mock_gh.url)
            paths["state"].write_text(
                json.dumps({**initial, "contentSha": initial_sha}) + "\n", encoding="utf-8"
            )
            heartbeat = _start_real_heartbeat(paths, interval_seconds=1.0, ttl_seconds=30)
            tick_log = root / "command-ticks.txt"
            try:
                # The server counts a PUT before sending its response. Wait for the
                # CLI to publish that response's SHA, then check the same snapshot.
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    extended_state = json.loads(paths["state"].read_text(encoding="utf-8"))
                    with mock_gh.lock:
                        if initial_sha != extended_state["contentSha"] == mock_gh.content_sha:
                            break
                    time.sleep(0.05)
                else:
                    raise AssertionError("heartbeat did not persist the renewed lease SHA")
                assert mock_gh.put_count >= 1
                extended_exp = datetime.fromisoformat(
                    extended_state["expiresAt"].replace("Z", "+00:00")
                )
                assert extended_exp >= reset_target.replace(microsecond=0) + timedelta(seconds=120)

                # Launch a guarded command that ticks every 0.25s for ~7s; while running,
                # inject primary quota 403 for 3s so both heartbeat and periodic verify wait.
                tick_script = root / "tick.py"
                tick_script.write_text(
                    "import sys, time\n"
                    "path = sys.argv[1]\n"
                    "with open(path, 'a', encoding='utf-8') as handle:\n"
                    "    for _ in range(28):\n"
                    "        handle.write(f'{time.monotonic():.3f}\\n')\n"
                    "        handle.flush()\n"
                    "        time.sleep(0.25)\n",
                    encoding="utf-8",
                )
                guard = subprocess.Popen(
                    ["bash", str(paths["guard"]), sys.executable, str(tick_script), str(tick_log)],
                    cwd=REPO_ROOT,
                    env=_real_guard_env(paths, verify_interval=1),
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                # Wait until command has started ticking, then trigger 3s primary quota 403.
                wait_for_file(tick_log, timeout=5.0)
                with mock_gh.lock:
                    mock_gh.quota_403_reset_at = datetime.now(timezone.utc) + timedelta(seconds=3)
                    mock_gh.quota_403_until = time.monotonic() + 3.0
                    mock_gh.remaining = 4999
                    mock_gh.reset_at = datetime.now(timezone.utc) + timedelta(hours=1)
                _stdout, stderr = guard.communicate(timeout=25)
                heartbeat.terminate()
                heartbeat.wait(timeout=5)
            finally:
                stop_process(heartbeat)

            assert guard.returncode == 0, (stderr, paths["heartbeat_log"].read_text(encoding="utf-8"))
            assert not paths["failure"].exists()
            assert mock_gh.post_reset_puts >= 1
            # Command must NOT have been stalled by SIGSTOP across the 3s quota wait.
            ticks = [float(line) for line in tick_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert len(ticks) == 28
            max_gap = max(b - a for a, b in zip(ticks, ticks[1:]))
            assert max_gap < 2.2, f"command was starved during quota wait: max_gap={max_gap:.2f}s"

            # Both verify (stderr) and heartbeat (heartbeat.log) logged the structured wait line.
            verify_wait_events = [
                json.loads(line)
                for line in stderr.splitlines()
                if line.strip().startswith("{") and '"rate_limit_waiting"' in line
            ]
            hb_wait_events = [
                json.loads(line)
                for line in paths["heartbeat_log"].read_text(encoding="utf-8").splitlines()
                if line.strip().startswith("{") and '"rate_limit_waiting"' in line
            ]
            assert any(
                ev.get("phase") == "verify"
                and ev.get("rateLimitResetAt")
                and ev.get("waitSeconds")
                and ev.get("verifiedExpiresAt")
                for ev in verify_wait_events
            ), stderr
            assert any(
                ev.get("phase") == "heartbeat"
                and ev.get("rateLimitResetAt")
                and ev.get("waitSeconds")
                and ev.get("verifiedExpiresAt")
                for ev in hb_wait_events
            ), paths["heartbeat_log"].read_text(encoding="utf-8")
            # No transient quota-wait temp files left behind.
            assert not list(root.glob(".quota-wait.*"))
    finally:
        mock_gh.stop()


def test_guard_fails_closed_after_primary_quota_403_when_foreign_owner_replaces_lease() -> None:
    now = datetime.now(timezone.utc)
    initial = _initial_lease_state(now, expires=now + timedelta(seconds=300))
    mock_gh = _MockGitHubLeaseServer(initial, "1" * 40)
    mock_gh.remaining = 4900
    mock_gh.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = _make_real_cli_proxy_fixture(root, mock_gh.url)
            paths["state"].write_text(
                json.dumps({**initial, "contentSha": "1" * 40}) + "\n", encoding="utf-8"
            )
            heartbeat = _start_real_heartbeat(paths, interval_seconds=1.0, ttl_seconds=300)
            started_marker = root / "started"
            try:
                guard = subprocess.Popen(
                    [
                        "bash",
                        str(paths["guard"]),
                        "bash",
                        "-c",
                        f"echo started > {started_marker}; sleep 20",
                    ],
                    cwd=REPO_ROOT,
                    env=_real_guard_env(paths, verify_interval=1),
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                wait_for_file(started_marker, timeout=5.0)
                with mock_gh.lock:
                    mock_gh.quota_403_reset_at = datetime.now(timezone.utc) + timedelta(seconds=2)
                    mock_gh.quota_403_until = time.monotonic() + 2.0
                    mock_gh.foreign_after_reset = True
                _stdout, stderr = guard.communicate(timeout=20)
                heartbeat.wait(timeout=5)
            finally:
                stop_process(heartbeat)

            assert guard.returncode == 75, stderr
            assert mock_gh.post_reset_puts == 0
    finally:
        mock_gh.stop()


def test_guard_fails_closed_on_secondary_429_and_plain_403_even_with_extended_expires_at() -> None:
    for mode in ("secondary_429", "plain_403"):
        now = datetime.now(timezone.utc)
        initial = _initial_lease_state(now, expires=now + timedelta(seconds=900))
        mock_gh = _MockGitHubLeaseServer(initial, "1" * 40)
        mock_gh.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                paths = _make_real_cli_proxy_fixture(root, mock_gh.url)
                paths["state"].write_text(
                    json.dumps({**initial, "contentSha": "1" * 40}) + "\n", encoding="utf-8"
                )
                heartbeat = _start_real_heartbeat(paths, interval_seconds=1.0, ttl_seconds=300)
                started_marker = root / "started"
                try:
                    guard = subprocess.Popen(
                        [
                            "bash",
                            str(paths["guard"]),
                            "bash",
                            "-c",
                            f"echo started > {started_marker}; sleep 20",
                        ],
                        cwd=REPO_ROOT,
                        env=_real_guard_env(paths, verify_interval=1),
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    wait_for_file(started_marker, timeout=5.0)
                    with mock_gh.lock:
                        if mode == "secondary_429":
                            mock_gh.secondary_429 = True
                        else:
                            mock_gh.plain_403 = True
                    _stdout, stderr = guard.communicate(timeout=15)
                    heartbeat.wait(timeout=5)
                finally:
                    stop_process(heartbeat)

                assert guard.returncode == 75, (mode, stderr)
        finally:
            mock_gh.stop()


def test_manual_owner_renews_then_releases_before_next_interval_even_as_zombie(tmp_path):
    now = datetime.now(timezone.utc)
    initial = _initial_lease_state(now, expires=now + timedelta(seconds=300))
    initial["mode"] = "qualification"
    server = _MockGitHubLeaseServer(
        initial, "1" * 40, clock=lambda: float((tmp_path / "clock").read_text())
    )
    server.start()
    owner = subprocess.Popen(["sleep", "20"])
    try:
        interval = 1.5
        paths = _make_real_cli_proxy_fixture(tmp_path, server.url, controlled_interval=interval)
        paths["state"].write_text(json.dumps({**initial, "contentSha": "1" * 40}))
        heartbeat = _start_real_heartbeat(paths, interval_seconds=interval, owner_pid=owner.pid)
        try:
            identity = json.loads(paths["heartbeat_identity"].read_text())
            assert identity["ownerPid"] == owner.pid
            assert identity["ownerStartTicks"] > 0
            wait_for_file(tmp_path / "poll-started", timeout=6)
            exited = float((tmp_path / "poll-started").read_text())
            assert exited == 2 * interval
            assert server.put_count == 2
            assert server.deleted_at is None
            owner.terminate()  # Deliberately leave /proc/<pid>/stat present until after release.
            assert_processes_terminated([owner.pid])
            assert process_state(owner.pid) == "Z"
            (tmp_path / "owner-exited").write_text("resume")
            assert heartbeat.wait(timeout=3) == 0, paths["heartbeat_log"].read_text()
            assert process_state(owner.pid) == "Z"
            assert server.put_count == 2
            assert exited < server.deleted_at < exited + interval
            record = json.loads(paths["shutdown"].read_text())
            assert record["reason"] == "owner_exited"
            assert record["ownerStartTicks"] == identity["ownerStartTicks"]
            assert record["releaseStatus"] == "released"
            for key in ("state", "heartbeat_identity", "heartbeat_log", "shutdown"):
                assert TEST_TOKEN not in paths[key].read_text()
        finally:
            stop_process(heartbeat)
    finally:
        stop_process(owner)
        server.stop()
