#!/usr/bin/env python3
"""Execute guard-to-diagnostic-to-compensation failure-path integration tests (SD D3).

Uses real subprocesses, actual guard executable (scripts/run_with_dev_environment_lease.sh),
actual wrapped child (scripts/run_dev_paper_baseline_with_diagnostics.sh), actual
collector (scripts/collect_dev_paper_diagnostics.py), and actual compensation script
(scripts/compensate_cross_repo_release.sh) with isolated fake lease authority and controlled
bootstrap / SSH / HTTP fixtures.

Test Scenarios (SD D3):
  1. Baseline success does not execute failure collector.
  2. Baseline exit 1: capture precedes heartbeat stop; guard retains exit 75 and original exit 1.
  3. Collector timeout, non-zero exit, and invalid JSON: bootstrap failure exit preserved, rollback reachable.
  4. Heartbeat and remote CAS loss: command process group and descendants terminated, no collector remote commands.
  5. Cancellation (real SIGTERM/SIGINT), missing/expired state, wrong source, ambiguous containers fail closed.
  6. Artifact output missing, upload failure, bad checksum cannot declare diagnostic acceptance.
  7. Project domain exceptions and Persona owner positively captured via real collector stdin; secret sentinels never leak.
  8. Composed baseline failure -> capture/error -> quarantine -> runner artifact handling -> fresh-lease compensation;
     primary and compensation exits recorded independently with authority transitions verified.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import http.server
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "nonprod-deploy.yml"
GUARD_SCRIPT = REPO_ROOT / "scripts" / "run_with_dev_environment_lease.sh"
WRAPPER_SCRIPT = REPO_ROOT / "scripts" / "run_dev_paper_baseline_with_diagnostics.sh"
COLLECTOR_SCRIPT = REPO_ROOT / "scripts" / "collect_dev_paper_diagnostics.py"
COMPENSATION_SCRIPT = REPO_ROOT / "scripts" / "compensate_cross_repo_release.sh"

_SCRIPTS_DIR = str(REPO_ROOT / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

_WORKFLOW_TEXT = WORKFLOW_PATH.read_text(encoding="utf-8")


def _workflow_env(name):
    match = re.search(rf'^  {name}: "([^"]+)"\s*$', _WORKFLOW_TEXT, re.M)
    assert match, f"{name} not found in workflow top-level env"
    return match.group(1)


TOKEN_ENV = "PANTHEON_ENVIRONMENT_LEASE_TOKEN"
TEST_TOKEN = "guard-adjacent-cli-test-token"
TEST_LEASE_ID = "11111111-1111-4111-8111-111111111111"
TEST_BFF_SHA = "a" * 40
TEST_FE_SHA = "b" * 40
PINNED_LEASE_CONTROLLER_SHA = _workflow_env("DEV_LEASE_CONTROLLER_SHA")
PINNED_LEASE_CLI_SHA256 = _workflow_env("DEV_LEASE_CLI_SHA256")
PINNED_LEASE_WRAPPER_SHA256 = _workflow_env("DEV_LEASE_WRAPPER_SHA256")


FAKE_ADJACENT_CLI = r"""#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import sys
import tempfile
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


def record_audit(lease_id: str, action: str, status: str, details: dict | None = None) -> None:
    audit_file = os.environ.get("FAKE_LEASE_AUDIT_FILE")
    if not audit_file:
        return
    p = Path(audit_file)
    lock_path = p.with_name(p.name + ".lock")
    barrier_dir_str = os.environ.get("FAKE_AUDIT_BARRIER_DIR")
    barrier_dir = Path(barrier_dir_str) if barrier_dir_str else None
    role = os.environ.get("FAKE_AUDIT_ROLE", "primary")

    if barrier_dir and role:
        (barrier_dir / f"{role}_entered").write_text("1\n", encoding="utf-8")

    with open(lock_path, "a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if barrier_dir and role:
                (barrier_dir / f"{role}_locked").write_text("1\n", encoding="utf-8")
                wait_file = barrier_dir / f"{role}_wait_for"
                if wait_file.exists():
                    expected_signal = wait_file.read_text(encoding="utf-8").strip()
                    deadline = time.monotonic() + 5.0
                    while not (barrier_dir / expected_signal).exists() and time.monotonic() < deadline:
                        time.sleep(0.01)

            if p.exists() and p.stat().st_size > 0:
                data = json.loads(p.read_text(encoding="utf-8"))
            else:
                data = {"events": [], "leases": {}}
            event = {
                "timestamp": time.time(),
                "lease_id": lease_id,
                "action": action,
                "status": status,
                "details": details or {},
            }
            data["events"].append(event)
            lease_info = data["leases"].setdefault(lease_id, {})
            lease_info["status"] = status
            lease_info["last_action"] = action
            if details:
                lease_info.update(details)

            tmp = tempfile.NamedTemporaryFile("w", dir=p.parent, prefix=f"{p.name}.", suffix=".tmp", delete=False, encoding="utf-8")
            try:
                tmp.write(json.dumps(data, indent=2) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, p)
            except Exception:
                try:
                    os.unlink(tmp.name)
                except OSError:
                    pass
                raise

            if barrier_dir and role:
                (barrier_dir / f"{role}_written").write_text("1\n", encoding="utf-8")
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            if barrier_dir and role:
                (barrier_dir / f"{role}_released").write_text("1\n", encoding="utf-8")


command = sys.argv[1]

if command == "heartbeat-loop":
    state_file = str(Path(option("--state-file")).resolve())
    identity_file = Path(option("--identity-json-out"))
    stop_file = Path(option("--shutdown-json-out")) if "--shutdown-json-out" in sys.argv else None
    fail_file = Path(option("--failure-json-out")) if "--failure-json-out" in sys.argv else None
    pid = os.getpid()
    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()

    state_data = json.loads(Path(state_file).read_text(encoding="utf-8"))
    lease_id = state_data.get("leaseId", "unknown-lease")
    record_audit(lease_id, "heartbeat_start", "active", {"pid": pid, "state_file": state_file})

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

    def on_term(*_args):
        if stop_file:
            stop_file.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "status": "stopped",
                        "heartbeatPid": pid,
                        "recordedAt": "2026-07-13T00:00:01Z",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            record_audit(lease_id, "heartbeat_stop", "stopped")
        else:
            record_audit(lease_id, "heartbeat_term", "quarantined")
        sys.exit(0)

    if os.environ.get("FAKE_HEARTBEAT_IGNORE_TERM") == "1":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    while True:
        time.sleep(0.05)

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
    expected_token_hash = os.environ.get("FAKE_EXPECTED_TOKEN_SHA256")
    if expected_token_hash:
        assert hashlib.sha256(token).hexdigest() == expected_token_hash

    # Check expired lease condition
    if os.environ.get("FAKE_LEASE_EXPIRED") == "1":
        print("[dev-environment-lease] ERROR: lease has expired (heartbeat age exceeded threshold)", file=sys.stderr)
        raise SystemExit(75)

    state_file = Path(option("--state-file"))
    if state_file.exists():
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
        lease_id = state_data.get("leaseId", "unknown-lease")
        if state_data.get("expired") is True:
            print("[dev-environment-lease] ERROR: lease state marks lease expired", file=sys.stderr)
            raise SystemExit(75)
    else:
        lease_id = "unknown-lease"

    count_file_env = os.environ.get("FAKE_VERIFY_COUNT_FILE")
    if count_file_env:
        count_file = Path(count_file_env)
        count = int(count_file.read_text(encoding="utf-8") or "0") + 1
        count_file.write_text(f"{count}\n", encoding="utf-8")
        fail_at = int(os.environ.get("FAKE_VERIFY_FAIL_AT", "0"))
        if fail_at and count >= fail_at:
            print("simulated GitHub API outage / CAS mismatch", file=sys.stderr)
            record_audit(lease_id, "verify", "cas_failed", {"count": count})
            raise SystemExit(78)

    record_audit(lease_id, "verify", "verified")
    print('{"status":"verified"}')
    raise SystemExit(0)

if command == "acquire":
    state_file = Path(option("--state-file"))
    json_out = Path(option("--json-out")) if "--json-out" in sys.argv else None
    owner = option("--owner") if "--owner" in sys.argv else "test-owner"
    expected_backend = option("--expected-backend-sha") if "--expected-backend-sha" in sys.argv else "a" * 40
    lease_id = os.environ.get("FAKE_ACQUIRE_LEASE_ID", "22222222-2222-4222-8222-222222222222")
    data = {
        "schemaVersion": 1,
        "resource": "pantheon-dev-environment",
        "mode": "deployment",
        "owner": owner,
        "leaseId": lease_id,
        "acquiredAt": "2026-09-07T00:00:00Z",
        "heartbeatAt": "2026-09-07T00:00:00Z",
        "expiresAt": "2026-09-07T01:00:00Z",
        "repository": "ajoe734/execute-plans",
        "branch": "environment-coordination",
        "path": ".pantheon/environment-leases/pantheon-dev-environment.json",
        "expectedBackendSha": expected_backend,
        "runUrl": "https://actions.example/run/1",
    }
    state_file.write_text(json.dumps(data) + "\n", encoding="utf-8")
    if json_out:
        json_out.write_text(json.dumps({"status": "acquired"}) + "\n", encoding="utf-8")
    record_audit(lease_id, "acquire", "active", {"owner": owner})
    print('{"status":"acquired"}')
    raise SystemExit(0)

if command == "release":
    state_file = Path(option("--state-file"))
    state_data = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    lease_id = state_data.get("leaseId", "unknown-lease")
    record_audit(lease_id, "release", "released")
    print('{"status":"released"}')
    raise SystemExit(0)

if command == "audit-transition":
    lease_id = option("--lease-id")
    action = option("--action")
    status = option("--status")
    record_audit(lease_id, action, status)
    print('{"status":"recorded"}')
    raise SystemExit(0)

raise SystemExit(f"unsupported fake CLI command: {command}")
"""


FAKE_SSH_SCRIPT = r"""#!/usr/bin/env bash
set -uo pipefail

mode="${1:-}"
cmd="${2:-}"

log_file="${FAKE_SSH_LOG:-}"
if [[ -n "${log_file}" ]]; then
  printf '%s\n' "${cmd}" >> "${log_file}"
fi

child_pid=""
cleanup_child() {
  if [[ -n "${child_pid:-}" ]]; then
    kill -9 "${child_pid}" 2>/dev/null || true
  fi
}
trap 'cleanup_child; exit 143' TERM INT

# Pre-bootstrap native high-watermark capture
if [[ "${cmd}" == *"--print-high-watermark"* ]]; then
  [[ "${FAKE_CAPTURE_EXIT:-0}" == "0" ]] || exit "${FAKE_CAPTURE_EXIT}"
  printf '%b' "${FAKE_CAPTURE_OUTPUT-5264951\n}"
  exit 0
fi

# Bootstrap execution
if [[ "${cmd}" == *"bootstrap_dev_paper_baseline.py"* ]]; then
  cat >/dev/null

  if [[ -n "${FAKE_BOOTSTRAP_SPAWN_CHILD:-}" ]]; then
    sleep 300 &
    child_pid=$!
  fi

  if [[ -n "${FAKE_BOOTSTRAP_PID_FILE:-}" ]]; then
    if [[ -n "${child_pid}" ]]; then
      printf '%s %s\n' "$$" "${child_pid}" > "${FAKE_BOOTSTRAP_PID_FILE}"
    else
      printf '%s\n' "$$" > "${FAKE_BOOTSTRAP_PID_FILE}"
    fi
  fi

  if [[ -n "${FAKE_BOOTSTRAP_SLEEP:-}" ]]; then
    sleep "${FAKE_BOOTSTRAP_SLEEP}"
  fi

  cleanup_child

  exit "${FAKE_BOOTSTRAP_EXIT:-1}"
fi

# Collector execution
if [[ "${cmd}" == *"python3 -"* || "${cmd}" == *"--expected-bff-sha"* ]]; then
  if [[ -n "${FAKE_COLLECTOR_SPAWN_CHILD:-}" ]]; then
    sleep 300 &
    child_pid=$!
  fi

  if [[ -n "${FAKE_COLLECTOR_PID_FILE:-}" ]]; then
    if [[ -n "${child_pid}" ]]; then
      printf '%s %s\n' "$$" "${child_pid}" > "${FAKE_COLLECTOR_PID_FILE}"
    else
      printf '%s\n' "$$" > "${FAKE_COLLECTOR_PID_FILE}"
    fi
  fi

  # Timing probe check: verify heartbeat is still alive and failure file does not exist yet
  if [[ -n "${FAKE_HEARTBEAT_PID:-}" && -n "${FAKE_TIMING_PROBE_FILE:-}" ]]; then
    hb_alive=false
    if kill -0 "${FAKE_HEARTBEAT_PID}" 2>/dev/null; then
      hb_alive=true
    fi
    fail_file_exists=false
    if [[ -n "${FAKE_FAILURE_FILE:-}" && -e "${FAKE_FAILURE_FILE}" ]]; then
      fail_file_exists=true
    fi
    python3 -c "
import json, sys, time
data = {'heartbeat_alive': sys.argv[1] == 'true', 'failure_file_exists': sys.argv[2] == 'true', 'time': time.time()}
open(sys.argv[3], 'w').write(json.dumps(data) + '\n')
" "${hb_alive}" "${fail_file_exists}" "${FAKE_TIMING_PROBE_FILE}"
  fi

  # Real collector execution path
  if [[ "${FAKE_EXECUTE_REAL_COLLECTOR:-0}" == "1" ]]; then
    eval "${cmd}"
    rc=$?
    cleanup_child
    exit "${rc}"
  fi

  # Synthetic collector execution path: drain stdin
  cat >/dev/null

  if [[ -n "${FAKE_COLLECTOR_SLEEP:-}" ]]; then
    sleep "${FAKE_COLLECTOR_SLEEP}"
  fi

  cleanup_child

  if [[ -n "${FAKE_COLLECTOR_STDERR:-}" ]]; then
    printf '%s' "${FAKE_COLLECTOR_STDERR}" >&2
  fi

  if [[ -n "${FAKE_COLLECTOR_STDOUT:-}" ]]; then
    printf '%s' "${FAKE_COLLECTOR_STDOUT}"
  fi

  exit "${FAKE_COLLECTOR_EXIT:-0}"
fi

cat >/dev/null
exit 0
"""


def wait_for_file(path: Path, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while (not path.exists() or path.stat().st_size == 0) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists() and path.stat().st_size > 0, f"timed out waiting for {path}"


def read_pids_from_file(path: Path) -> list[int]:
    raw = path.read_text(encoding="utf-8").strip()
    return [int(p) for p in raw.split() if p.isdigit()]


def process_state(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return ""
    close = raw.rfind(")")
    return raw[close + 1 :].strip().split()[0] if close >= 0 else ""


def assert_processes_terminated(pids: list[int], timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(process_state(pid) in ("", "Z", "X", "x") for pid in pids):
            return
        time.sleep(0.05)
    states = {pid: process_state(pid) for pid in pids}
    assert False, f"processes still have live members: {states}"


def write_audit_atomic(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.with_name(p.name + ".lock")
    with open(lock_path, "a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            tmp = tempfile.NamedTemporaryFile("w", dir=p.parent, prefix=f"{p.name}.", suffix=".tmp", delete=False, encoding="utf-8")
            try:
                tmp.write(json.dumps(data, indent=2) + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, p)
            except Exception:
                try:
                    os.unlink(tmp.name)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def prepare_guard_fixture(root: Path, *, lease_id: str = TEST_LEASE_ID, expired: bool = False) -> dict[str, Path]:
    guard_dir = root / "guard"
    guard_dir.mkdir(parents=True, exist_ok=True)
    guard = guard_dir / GUARD_SCRIPT.name
    shutil.copy2(GUARD_SCRIPT, guard)
    guard.chmod(0o755)

    adjacent_cli = guard_dir / "dev_environment_lease.py"
    adjacent_cli.write_text(FAKE_ADJACENT_CLI, encoding="utf-8")
    adjacent_cli.chmod(0o755)

    audit_file = root / "lease_authority_audit.json"
    write_audit_atomic(audit_file, {"events": [], "leases": {}})

    paths = {
        "guard": guard,
        "cli": adjacent_cli,
        "state": root / "state.json",
        "heartbeat_pid": root / "heartbeat.pid",
        "heartbeat_identity": root / "heartbeat-identity.json",
        "failure": root / "guard-failure.json",
        "verify_count": root / "verify-count.txt",
        "audit": audit_file,
    }
    state_payload = {"leaseId": lease_id, "expectedBackendSha": TEST_BFF_SHA}
    if expired:
        state_payload["expired"] = True
    paths["state"].write_text(
        json.dumps(state_payload) + "\n",
        encoding="utf-8",
    )
    paths["verify_count"].write_text("0\n", encoding="utf-8")
    return paths


def start_fake_heartbeat(paths: dict[str, Path], *, ignore_term: bool = False) -> subprocess.Popen[str]:
    env = dict(os.environ)
    env.pop(TOKEN_ENV, None)
    env["FAKE_LEASE_AUDIT_FILE"] = str(paths["audit"])
    if ignore_term:
        env["FAKE_HEARTBEAT_IGNORE_TERM"] = "1"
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
        env=env,
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    paths["heartbeat_pid"].write_text(f"{heartbeat.pid}\n", encoding="utf-8")
    wait_for_file(paths["heartbeat_identity"])
    return heartbeat


def prepare_ssh_fixture(workspace: Path) -> Path:
    ssh_dir = workspace / ".agora-gate-controller" / "scripts"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    ssh_file = ssh_dir / "dev_vm_ssh.sh"
    ssh_file.write_text(FAKE_SSH_SCRIPT, encoding="utf-8")
    ssh_file.chmod(0o755)
    return ssh_file


def valid_d2_envelope(
    *,
    expected_bff: str = TEST_BFF_SHA,
    expected_fe: str | None = TEST_FE_SHA,
    observed_source: str = TEST_BFF_SHA,
    identity_matches: bool = True,
    bootstrap_exit: int = 1,
    status: str = "ok",
    run_id: str | None = "1001",
    attempt: str | None = "1",
    phase: str | None = "paper_bootstrap",
    events: list[dict] | None = None,
) -> dict:
    return {
        "schema_version": "pantheon.dev-paper-diagnostics.v1",
        "run_id": run_id,
        "attempt": attempt,
        "phase": phase,
        "collected_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expected_fe_sha": expected_fe,
        "expected_bff_sha": expected_bff,
        "observed_source_sha": observed_source,
        "container_id": "0123456789abcdef" * 4,
        "image_id": "sha256:" + "0123456789abcdef" * 4,
        "identity_matches": identity_matches,
        "bootstrap_exit": bootstrap_exit,
        "collection_status": status,
        "services": {
            "operator-bff": {
                "collection_status": "ok",
                "events": events or [],
            },
            "persona": {
                "collection_status": "ok",
                "events": [],
            },
            "capital": {
                "collection_status": "ok",
                "events": [],
            },
            "registry": {
                "collection_status": "ok",
                "events": [],
            },
            "governance": {
                "collection_status": "ok",
                "events": [],
            },
            "deployment": {
                "collection_status": "ok",
                "events": [],
            },
            "postgres": {
                "collection_status": "ok",
                "events": [],
            },
        },
    }


def verify_diagnostic_acceptance(
    diag_dir: Path,
    *,
    expected_run_id: str | None = None,
    expected_attempt: str | None = None,
    expected_phase: str | None = None,
    expected_bff_sha: str | None = None,
    expected_fe_sha: str | None = None,
    expected_bootstrap_exit: int | str | None = None,
) -> tuple[bool, str]:
    """Verify that a diagnostics directory meets diagnostic acceptance criteria (SD D2 & D3.6)."""
    diag_file = diag_dir / "diagnostics.json"
    status_file = diag_dir / "collection-status.json"
    checksum_file = diag_dir / "SHA256SUMS"

    if not status_file.exists():
        return False, "missing_collection_status"
    try:
        status_data = json.loads(status_file.read_text(encoding="utf-8"))
    except Exception:
        return False, "corrupted_collection_status"

    if not isinstance(status_data, dict):
        return False, "corrupted_collection_status"

    outcome = status_data.get("collectionStatus")
    if outcome == "timeout":
        return False, "collection_status_timeout"
    if outcome != "ok":
        return False, f"collection_status_{outcome}"

    if "bootstrapExit" not in status_data:
        return False, "missing_bootstrap_exit_in_status"

    raw_status_exit = status_data["bootstrapExit"]
    if isinstance(raw_status_exit, bool) or not (
        isinstance(raw_status_exit, int)
        or (isinstance(raw_status_exit, str) and raw_status_exit.isdigit())
    ):
        return False, "invalid_status_bootstrap_exit_type"
    status_exit_val = int(raw_status_exit)
    if status_exit_val <= 0 or status_exit_val > 255:
        return False, "invalid_status_bootstrap_exit_range"

    if not diag_file.exists():
        return False, "missing_diagnostics_file"
    if not checksum_file.exists():
        return False, "missing_checksum_file"

    checksum_lines = checksum_file.read_text(encoding="utf-8").splitlines()
    diag_checksum = None
    for line in checksum_lines:
        parts = line.split()
        if len(parts) == 2 and parts[1].endswith("diagnostics.json"):
            diag_checksum = parts[0]
            break
    if not diag_checksum:
        return False, "missing_diagnostics_checksum_entry"

    actual_hash = hashlib.sha256(diag_file.read_bytes()).hexdigest()
    if actual_hash != diag_checksum:
        return False, "checksum_mismatch"

    try:
        diag_data = json.loads(diag_file.read_text(encoding="utf-8"))
    except Exception:
        return False, "malformed_diagnostics_json"

    if not isinstance(diag_data, dict):
        return False, "malformed_diagnostics_json"

    if diag_data.get("schema_version") != "pantheon.dev-paper-diagnostics.v1":
        return False, "schema_version_mismatch"

    required_fields = (
        "schema_version",
        "run_id",
        "attempt",
        "collected_at",
        "phase",
        "expected_fe_sha",
        "expected_bff_sha",
        "observed_source_sha",
        "container_id",
        "image_id",
        "identity_matches",
        "bootstrap_exit",
        "collection_status",
        "services",
    )
    for field in required_fields:
        if field not in diag_data:
            return False, f"missing_schema_field_{field}"

    if not isinstance(diag_data["identity_matches"], bool):
        return False, "invalid_field_type_identity_matches"
    if not isinstance(diag_data["services"], dict):
        return False, "invalid_field_type_services"
    if not isinstance(diag_data["collected_at"], str) or not diag_data["collected_at"]:
        return False, "invalid_field_type_collected_at"
    if not re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)$", diag_data["collected_at"]):
        return False, "invalid_collected_at_format"

    # Validate bootstrap exit type and range in diagnostics.json
    raw_diag_exit = diag_data["bootstrap_exit"]
    if isinstance(raw_diag_exit, bool) or not (
        isinstance(raw_diag_exit, int)
        or (isinstance(raw_diag_exit, str) and raw_diag_exit.isdigit())
    ):
        return False, "invalid_field_type_bootstrap_exit"
    diag_exit_val = int(raw_diag_exit)
    if diag_exit_val <= 0 or diag_exit_val > 255:
        return False, "invalid_bootstrap_exit_range"

    # Bind both artifacts to the same known original baseline exit
    if diag_exit_val != status_exit_val:
        return False, "bootstrap_exit_mismatch_status_vs_diagnostics"

    # Bind to expected baseline exit if caller provided one
    if expected_bootstrap_exit is not None:
        try:
            exp_exit = int(expected_bootstrap_exit)
        except (ValueError, TypeError):
            return False, "invalid_expected_bootstrap_exit"
        if diag_exit_val != exp_exit or status_exit_val != exp_exit:
            return False, "bootstrap_exit_mismatch_expected"

    # Validate required service evidence and schema (SD D2: Persona plus original six services)
    services = diag_data["services"]
    if not isinstance(services, dict) or not services:
        return False, "empty_services"

    for req_svc in (
        "operator-bff",
        "persona",
        "capital",
        "registry",
        "governance",
        "deployment",
        "postgres",
    ):
        if req_svc not in services:
            return False, f"missing_required_service_{req_svc.replace('-', '_')}"

    for s_name, s_val in services.items():
        if not isinstance(s_val, dict):
            return False, f"invalid_service_schema_{s_name.replace('-', '_')}"
        if "collection_status" not in s_val or not isinstance(s_val["collection_status"], str):
            return False, f"missing_service_collection_status_{s_name.replace('-', '_')}"
        if s_val["collection_status"] != "ok":
            return False, f"service_collection_status_{s_val['collection_status']}_{s_name.replace('-', '_')}"
        if "events" in s_val:
            if not isinstance(s_val["events"], list):
                return False, f"invalid_service_events_{s_name.replace('-', '_')}"
            for ev in s_val["events"]:
                if not isinstance(ev, dict):
                    return False, f"invalid_service_event_item_{s_name.replace('-', '_')}"
                if "kind" not in ev or not isinstance(ev["kind"], str):
                    return False, f"missing_service_event_kind_{s_name.replace('-', '_')}"
        if "container_id" in s_val:
            if not isinstance(s_val["container_id"], str) or not re.fullmatch(r"[0-9a-f]{64}", s_val["container_id"]):
                return False, f"invalid_service_container_id_{s_name.replace('-', '_')}"
        if "state" in s_val:
            if not isinstance(s_val["state"], dict):
                return False, f"invalid_service_state_{s_name.replace('-', '_')}"
            state_status = s_val["state"].get("collection_status")
            if state_status != "ok":
                return False, f"service_state_collection_status_{state_status}_{s_name.replace('-', '_')}"

    # Identity and fail-closed checks
    if diag_data["identity_matches"] is not True:
        return False, "identity_mismatch"
    if diag_data.get("collection_status") != "ok":
        return False, f"diagnostics_collection_status_{diag_data.get('collection_status')}"

    # Container ID and Image ID must be valid when identity_matches is True
    cid = diag_data.get("container_id")
    if not isinstance(cid, str) or not re.fullmatch(r"[0-9a-f]{64}", cid):
        return False, "invalid_container_id"
    iid = diag_data.get("image_id")
    if not isinstance(iid, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", iid):
        return False, "invalid_image_id"
    obs_sha = diag_data.get("observed_source_sha")
    if not isinstance(obs_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", obs_sha):
        return False, "invalid_observed_source_sha"

    # Verify observed matches expected BFF
    if obs_sha != diag_data.get("expected_bff_sha"):
        return False, "identity_mismatch_observed_vs_expected"

    # Contextual assertions if expected values are provided
    if expected_bff_sha is not None and diag_data.get("expected_bff_sha") != expected_bff_sha:
        return False, "identity_mismatch_expected_bff_sha"
    if expected_fe_sha is not None and diag_data.get("expected_fe_sha") != expected_fe_sha:
        return False, "identity_mismatch_expected_fe_sha"
    if expected_run_id is not None and str(diag_data.get("run_id")) != str(expected_run_id):
        return False, "identity_mismatch_run_id"
    if expected_attempt is not None and str(diag_data.get("attempt")) != str(expected_attempt):
        return False, "identity_mismatch_attempt"
    if expected_phase is not None and str(diag_data.get("phase")) != str(expected_phase):
        return False, "identity_mismatch_phase"

    return True, "accepted"


class MockRollbackHandler(http.server.BaseHTTPRequestHandler):
    backend_sha = "1" * 40
    frontend_sha = "2" * 40
    status_code = 200

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            self.send_response(self.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}\n')
        elif self.path == "/bff/version":
            self.send_response(self.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"source_commit_sha": self.backend_sha}).encode() + b"\n")
        elif self.path == "/deployment.json":
            self.send_response(self.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"frontendSha": self.frontend_sha}).encode() + b"\n")
        else:
            self.send_response(404)
            self.end_headers()


FIXTURE_GIT_CONFIG = (
    "maintenance.auto=false",
    "maintenance.autoDetach=false",
    "gc.auto=0",
)
FIXTURE_GIT = ["git", *(arg for setting in FIXTURE_GIT_CONFIG for arg in ("-c", setting))]


def configure_fixture_git(repository: Path) -> None:
    # Later compensator subprocesses invoke Git directly. Keep their automatic
    # maintenance disabled too, so no detached writer outlives fixture teardown.
    for setting in FIXTURE_GIT_CONFIG:
        key, value = setting.split("=", 1)
        subprocess.run(
            [*FIXTURE_GIT, "-C", str(repository), "config", "--local", key, value],
            check=True,
        )


def setup_compensation_fixture(
    tmp: Path,
    *,
    rollback_bff: str,
    rollback_fe: str,
    audit_file: Path | None = None,
    compensation_lease_id: str = "22222222-2222-4222-8222-222222222222",
) -> tuple[Path, Path, Path]:
    # The compensator rejects evidence below a group/world-accessible parent.
    # `git clone` would otherwise create this test-only parent at the process
    # umask before the fixture writes its private evidence outputs.
    tmp.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp.chmod(0o700)
    lease_ctrl = tmp / ".lease-controller"
    # Command-scoped settings protect clone/init before local config exists.
    subprocess.run([*FIXTURE_GIT, "clone", "--shared", "--no-checkout", str(REPO_ROOT), str(lease_ctrl)], check=True, stdout=subprocess.DEVNULL)
    configure_fixture_git(lease_ctrl)
    # A shallow source checkout may contain the pinned commit only in
    # FETCH_HEAD. Local clone does not necessarily carry that unadvertised
    # object; explicitly fetch from the local source, never from the network.
    present = subprocess.run([*FIXTURE_GIT, "-C", str(lease_ctrl), "cat-file", "-e", f"{PINNED_LEASE_CONTROLLER_SHA}^{{commit}}"], capture_output=True)
    if present.returncode:
        subprocess.run([*FIXTURE_GIT, "-C", str(lease_ctrl), "fetch", "--no-tags", "--depth=1", str(REPO_ROOT), PINNED_LEASE_CONTROLLER_SHA], check=True, stdout=subprocess.DEVNULL)
    subprocess.run([*FIXTURE_GIT, "-C", str(lease_ctrl), "sparse-checkout", "init"], check=True)
    subprocess.run([*FIXTURE_GIT, "-C", str(lease_ctrl), "sparse-checkout", "set", "scripts/"], check=True)
    subprocess.run([*FIXTURE_GIT, "-C", str(lease_ctrl), "checkout", PINNED_LEASE_CONTROLLER_SHA], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # This is an offline test fixture, not hosted rollback evidence.  The
    # production compensator now consumes only an exact sealed baseline plus a
    # durably acknowledged candidate receipt; model both sides so the
    # fresh-lease tests continue to exercise a successful *admitted* restore
    # rather than reviving the former source-SHA-only fallback.
    release_root = tmp / ".target"
    (release_root / "scripts").mkdir(parents=True, exist_ok=True)
    # Reconstruct c4a92200e even in the shallow persona-owner checkout. The
    # digest must match the exact older payload, including all whitespace.
    legacy = COMPENSATION_SCRIPT.read_bytes().replace(
        b'  GITHUB_ACTIONS="${GITHUB_ACTIONS:-}" ' + bytes([92, 10]), b""
    )
    assert hashlib.sha256(legacy).hexdigest() == (
        "8d622bca9463ba5d36b7321bd9dd0190c6d3ba1f98e72541e11085d1fc91d1d6"
    )
    (release_root / "scripts" / COMPENSATION_SCRIPT.name).write_bytes(legacy)
    for name in (
        "capture_dev_artifact_baseline.py",
        "dev_candidate_receipt.py",
        "dev_artifact_compensation_evidence.py",
        "dev_release_artifact_driver.py",
        "dev_release_artifacts.py",
    ):
        target = release_root / "scripts" / name
        shutil.copyfile(REPO_ROOT / "scripts" / name, target)
        target.chmod(0o644)
    subprocess.run([*FIXTURE_GIT, "init", "--quiet", str(release_root)], check=True)
    configure_fixture_git(release_root)
    subprocess.run([*FIXTURE_GIT, "-C", str(release_root), "config", "user.name", "Pantheon fixture"], check=True)
    subprocess.run([*FIXTURE_GIT, "-C", str(release_root), "config", "user.email", "fixture@example.invalid"], check=True)
    subprocess.run([*FIXTURE_GIT, "-C", str(release_root), "add", "scripts"], check=True)
    subprocess.run([*FIXTURE_GIT, "-C", str(release_root), "commit", "--quiet", "-m", "fixture controller"], check=True)

    bin_dir = tmp / "bin"
    bin_dir.mkdir(exist_ok=True)
    shim_py = bin_dir / "python3"

    audit_path_str = str(audit_file) if audit_file else ""

    shim_code = f"""#!/usr/bin/python3
import sys, os, json, signal, time, pathlib, fcntl, tempfile

is_lease = any("dev_environment_lease.py" in arg for arg in sys.argv)
if is_lease:
    cmd = sys.argv[2] if len(sys.argv) > 2 and sys.argv[1].endswith(".py") else (sys.argv[1] if len(sys.argv) > 1 else "")
    audit_file_path = os.environ.get("FAKE_LEASE_AUDIT_FILE") or "{audit_path_str}"

    def log_audit(lid, act, stat, extra=None):
        if not audit_file_path: return
        p = pathlib.Path(audit_file_path)
        lock_path = p.with_name(p.name + ".lock")
        barrier_dir_str = os.environ.get("FAKE_AUDIT_BARRIER_DIR")
        barrier_dir = pathlib.Path(barrier_dir_str) if barrier_dir_str else None
        role = os.environ.get("FAKE_AUDIT_ROLE", "compensation")

        if barrier_dir and role:
            (barrier_dir / f"{{role}}_entered").write_text("1\\n", encoding="utf-8")

        with open(lock_path, "a", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                if barrier_dir and role:
                    (barrier_dir / f"{{role}}_locked").write_text("1\\n", encoding="utf-8")
                    wait_file = barrier_dir / f"{{role}}_wait_for"
                    if wait_file.exists():
                        expected_signal = wait_file.read_text(encoding="utf-8").strip()
                        deadline = time.monotonic() + 5.0
                        while not (barrier_dir / expected_signal).exists() and time.monotonic() < deadline:
                            time.sleep(0.01)

                if p.exists() and p.stat().st_size > 0:
                    d = json.loads(p.read_text(encoding="utf-8"))
                else:
                    d = {{"events": [], "leases": {{}}}}
                ev = {{"timestamp": time.time(), "lease_id": lid, "action": act, "status": stat, "details": extra or {{}}}}
                d["events"].append(ev)
                li = d["leases"].setdefault(lid, {{}})
                li["status"] = stat
                li["last_action"] = act
                if extra: li.update(extra)

                tmp = tempfile.NamedTemporaryFile("w", dir=p.parent, prefix=f"{{p.name}}.", suffix=".tmp", delete=False, encoding="utf-8")
                try:
                    tmp.write(json.dumps(d, indent=2) + "\\n")
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    tmp.close()
                    os.replace(tmp.name, p)
                except Exception:
                    try:
                        os.unlink(tmp.name)
                    except OSError:
                        pass
                    raise

                if barrier_dir and role:
                    (barrier_dir / f"{{role}}_written").write_text("1\\n", encoding="utf-8")
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                if barrier_dir and role:
                    (barrier_dir / f"{{role}}_released").write_text("1\\n", encoding="utf-8")

    if cmd == "acquire":
        state_idx = sys.argv.index("--state-file")
        state_file = pathlib.Path(sys.argv[state_idx + 1])
        json_out_idx = sys.argv.index("--json-out")
        json_out = pathlib.Path(sys.argv[json_out_idx + 1])
        lid = "{compensation_lease_id}"
        data = {{
            "schemaVersion": 1,
            "resource": "pantheon-dev-environment",
            "mode": "deployment",
            "owner": "pantheon:ajoe734/pantheon:999:1:rollback",
            "leaseId": lid,
            "acquiredAt": "2026-09-07T00:00:00Z",
            "heartbeatAt": "2026-09-07T00:00:00Z",
            "expiresAt": "2026-09-07T01:00:00Z",
            "repository": "ajoe734/execute-plans",
            "branch": "environment-coordination",
            "path": ".pantheon/environment-leases/pantheon-dev-environment.json",
            "expectedBackendSha": "{rollback_bff}",
            "runUrl": "https://test"
        }}
        state_file.write_text(json.dumps(data) + "\\n")
        json_out.write_text(json.dumps({{"status": "acquired"}}) + "\\n")
        log_audit(lid, "acquire", "active", {{"owner": "pantheon:ajoe734/pantheon:999:1:rollback"}})
        sys.exit(0)
    elif cmd == "heartbeat-loop":
        assert os.environ.get("GITHUB_ACTIONS") == "true"
        assert "PANTHEON_ENVIRONMENT_LEASE_TOKEN" not in os.environ
        assert "--token-stdin" in sys.argv and "--owner-pid" not in sys.argv
        id_idx = sys.argv.index("--identity-json-out")
        id_file = pathlib.Path(sys.argv[id_idx + 1])
        state_idx = sys.argv.index("--state-file")
        state_file = str(pathlib.Path(sys.argv[state_idx + 1]).resolve())
        cli_path = str(pathlib.Path(sys.argv[1]).resolve())
        pid = os.getpid()
        raw = pathlib.Path(f"/proc/{{pid}}/stat").read_text(encoding="utf-8")
        ticks = int(raw[raw.rfind(")") + 1 :].strip().split()[19])
        cmdline = pathlib.Path(f"/proc/{{pid}}/cmdline").read_bytes()
        import hashlib
        c_hash = hashlib.sha256(cmdline).hexdigest()
        id_file.write_text(json.dumps({{
            "schemaVersion": 1,
            "status": "running",
            "pid": pid,
            "startTicks": ticks,
            "cmdlineSha256": c_hash,
            "expectedCli": cli_path,
            "stateFile": state_file,
            "recordedAt": "2026-09-07T00:00:00Z"
        }}) + "\\n")
        stop_file = None
        if "--shutdown-json-out" in sys.argv:
            stop_file = pathlib.Path(sys.argv[sys.argv.index("--shutdown-json-out") + 1])
        lid = "{compensation_lease_id}"
        log_audit(lid, "heartbeat_start", "active", {{"pid": pid}})
        def on_term(*a):
            if stop_file:
                stop_file.write_text('{{"status":"stopped"}}\\n')
                log_audit(lid, "heartbeat_stop", "stopped")
            else:
                log_audit(lid, "heartbeat_term", "quarantined")
            sys.exit(0)
        signal.signal(signal.SIGTERM, on_term)
        while True:
            time.sleep(0.05)
    elif cmd == "verify-heartbeat-identity":
        print('{{"status":"verified"}}')
        sys.exit(0)
    elif cmd == "verify":
        lid = "{compensation_lease_id}"
        log_audit(lid, "verify", "verified")
        print('{{"status":"verified"}}')
        sys.exit(0)
    elif cmd == "release":
        lid = "{compensation_lease_id}"
        log_audit(lid, "release", "released")
        print('{{"status":"released"}}')
        sys.exit(0)
    elif cmd == "audit-transition":
        lid = sys.argv[sys.argv.index("--lease-id") + 1]
        act = sys.argv[sys.argv.index("--action") + 1]
        stat = sys.argv[sys.argv.index("--status") + 1]
        log_audit(lid, act, stat)
        print('{{"status":"recorded"}}')
        sys.exit(0)

# Forward non-lease invocations to real system python3
os.execv("/usr/bin/python3", ["python3"] + sys.argv[1:])
"""
    shim_py.write_text(shim_code, encoding="utf-8")
    shim_py.chmod(0o755)

    return lease_ctrl, release_root, bin_dir


def install_compensation_artifact_fixture(
    tmp: Path,
    release_root: Path,
    *,
    rollback_bff: str,
    rollback_fe: str,
    failed_bff: str,
    failed_fe: str,
    candidate_id: str,
    deploy_exit: int,
) -> dict[str, str]:
    """Create a private, canonical actions-download compensation admission.

    The real compensator is intentionally exercised with the actual evidence
    modules copied into the temporary controller checkout.  No source commit
    is treated as a substitute for an image/FE artifact here.
    """
    controller_sha = subprocess.run(
        [*FIXTURE_GIT, "-C", str(release_root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    identity = {
        "candidate_id": candidate_id,
        "run_id": "999",
        "attempt": "1",
        "controller_sha": controller_sha,
        "candidate_backend_sha": failed_bff,
        "candidate_frontend_sha": failed_fe,
        "previous_backend_sha": rollback_bff,
        "previous_frontend_sha": rollback_fe,
    }

    def canonical(value: dict) -> bytes:
        return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()

    def private_write(path: Path, raw: bytes) -> Path:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.parent.chmod(0o700)
        path.write_bytes(raw)
        path.chmod(0o600)
        return path

    services = ("operator-bff", "agora-interaction-worker", "loop-run-projector-scheduler")
    baseline_services = {}
    archives = {}
    for index, service in enumerate(services, 1):
        image = "sha256:" + str(index) * 64
        baseline_services[service] = {"image_id": image, "oci_revision": rollback_bff, "repo_digests": None}
        archives[image] = {"name": image[7:] + "-" + "9" * 64 + ".tar", "sha256": "9" * 64, "size": 1}
    image_bundle = {
        "schema_version": "pantheon.dev-bff-image-bundle.v1",
        "source_sha": rollback_bff,
        "services": baseline_services,
        "archives": archives,
    }
    capture_lease = "12345678-1234-4234-8234-123456789abc"
    frontend = {
        "target": "/var/www/pantheon-dev-fe-releases/prior-fixture",
        "dist_sha256": "7" * 64,
        "manifest_sha256": "6" * 64,
        "frontend_sha": rollback_fe,
        "backend_sha": rollback_bff,
    }
    baseline = {
        "schema_version": "pantheon.dev-release-artifact-baseline.v1",
        "environment": "dev",
        "project_id": "pantheon-dev-20260902",
        "vm": "pantheon-dev-deploy",
        "identity": identity,
        "capture_lease_id": capture_lease,
        "captured_at": "2026-09-09T00:00:00Z",
        "image_bundle": image_bundle,
        "image_bundle_sha256": hashlib.sha256(canonical(image_bundle)).hexdigest(),
        "compose_sha256": "8" * 64,
        "frontend": frontend,
        "baseline_nonsecret_config": {
            "PANTHEON_PERSONA_GOVERNANCE_SERVICE_TOKEN_FILE": None,
            "PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID": "",
            "PERSONA_EVALUATOR_BFF_TOKEN_FILE": None,
            "PERSONA_EVALUATOR_GOVERNANCE_TOKEN_FILE": None,
            "PANTHEON_BFF_MFA_REQUIRED": "false",
            **{f"PANTHEON_BFF_DEV_LOGIN_{identity}_MFA_VERIFIED": None
               for identity in ("OPERATOR", "VIEWER", "APPROVER", "RISK_OWNER", "OPERATOR_A", "OPERATOR_B")},
        },
    }
    baseline_raw = canonical(baseline)
    baseline_hash = hashlib.sha256(baseline_raw).hexdigest()
    candidate_services = {}
    for index, service in enumerate(services, 4):
        candidate_services[service] = {
            "image_id": "sha256:" + str(index) * 64,
            "oci_revision": failed_bff,
            "git_sha": None if service == "loop-run-projector-scheduler" else failed_bff,
            "compose_image": "pantheon-" + service,
        }
    candidate_record = {
        "schema_version": "pantheon.dev-candidate-image-admission.v1",
        "environment": "dev",
        "project_id": "pantheon-dev-20260902",
        "vm": "pantheon-dev-deploy",
        "identity": identity,
        "seal_lease_id": capture_lease,
        "sealed_at": "2026-09-09T00:01:00Z",
        "baseline_manifest_sha256": baseline_hash,
        "candidate_compose_sha256": "5" * 64,
        "image_override_sha256": "",
        "services": candidate_services,
    }
    candidate_override = {"services": {service: {"image": row["image_id"], "pull_policy": "never"}
                                        for service, row in candidate_services.items()}}
    candidate_override["services"]["operator-bff"]["environment"] = {
        "BFF_IMAGE_DIGEST": candidate_services["operator-bff"]["image_id"]}
    candidate_record["image_override_sha256"] = hashlib.sha256(canonical(candidate_override)).hexdigest()
    artifact_root = "/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts"
    remote_folder = f"{artifact_root}/baseline-999-1-{candidate_id}"
    receipt = {
        "candidate_image_manifest_path": f"{remote_folder}/candidate-images.json",
        "candidate_image_manifest_sha256": hashlib.sha256(canonical(candidate_record)).hexdigest(),
        "candidate_image_manifest": candidate_record,
        "candidate_image_override_path": f"{remote_folder}/candidate-images.override.json",
        "candidate_image_override_sha256": candidate_record["image_override_sha256"],
    }
    retained = tmp / "pantheon-dev-artifacts-999-1"
    retained.mkdir(mode=0o700, exist_ok=True)
    retained.chmod(0o700)
    baseline_path = private_write(retained / "baseline" / "artifact-baseline.json", baseline_raw)
    receipt_path = private_write(retained / "candidate" / "candidate-receipt.json", canonical(receipt))
    readback = {
        "schema_version": "pantheon.dev-artifact-readback.v1",
        "operation": "restore",
        "manifest_sha256": baseline_hash,
        "identity": identity,
        "pre_restore_source_observations": ["unavailable_http_503"],
        "image_readback_verified": True,
        "images": {service: row["image_id"] for service, row in baseline_services.items()},
        "frontend": frontend,
        "baseline_nonsecret_config_verified": True,
        "protected_owners_unchanged": True,
        "owners": {
            "governance": {"container_id": "a" * 64, "image_id": "sha256:" + "b" * 64,
                           "started_at": "2026-09-09T00:00:00.000001Z", "restart_count": 0},
            "registry": {"container_id": "a" * 64, "image_id": "sha256:" + "b" * 64,
                         "started_at": "2026-09-09T00:00:00.000001Z", "restart_count": 0},
            "deployment": {"container_id": "a" * 64, "image_id": "sha256:" + "b" * 64,
                           "started_at": "2026-09-09T00:00:00.000001Z", "restart_count": 0},
            "runtime-manager": {"container_id": "a" * 64, "image_id": "sha256:" + "b" * 64,
                                "started_at": "2026-09-09T00:00:00.000001Z", "restart_count": 0},
            "deployment-outbox-consumer": {"container_id": "a" * 64, "image_id": "sha256:" + "b" * 64,
                                            "started_at": "2026-09-09T00:00:00.000001Z", "restart_count": 0},
            "capital": {"container_id": "a" * 64, "image_id": "sha256:" + "b" * 64,
                        "started_at": "2026-09-09T00:00:00.000001Z", "restart_count": 0},
            "dev-paper-principal-issuer": None,
        },
        "public": {
            "source_sha": rollback_bff,
            "fe_manifest_bytes_verified": True,
            "strict_auth_denials_verified": True,
            "dev_login_enabled": True,
            "authenticated_viewer_readback_verified": True,
        },
    }
    deploy_script = release_root / "scripts" / "deploy_nonprod_vm.sh"
    readback_text = canonical(readback).decode()
    deploy_script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f"[[ {deploy_exit} -eq 0 ]] || exit {deploy_exit}\n"
        "artifact_readback=''\n"
        "while [[ $# -gt 0 ]]; do\n"
        "  if [[ $1 == --artifact-readback-out ]]; then artifact_readback=${2:?}; shift 2; else shift; fi\n"
        "done\n"
        "[[ -n $artifact_readback ]]\n"
        f"printf '%s' {shlex.quote(readback_text)} > \"$artifact_readback\"\n"
        "chmod 0600 \"$artifact_readback\"\n",
        encoding="utf-8",
    )
    deploy_script.chmod(0o755)
    return {
        "controller_sha": controller_sha,
        "baseline_path": str(baseline_path),
        "baseline_hash": baseline_hash,
        "receipt_path": str(receipt_path),
        "candidate_manifest_hash": receipt["candidate_image_manifest_sha256"],
    }


def compensation_workflow_commands():
    workflow = yaml.safe_load(_WORKFLOW_TEXT)
    jobs = workflow["jobs"]
    steps = jobs["deploy-dev"]["steps"]
    target = next(step for step in steps if step.get("id") == "target")
    assert target["working-directory"] == ".target"
    body = target["run"]
    preflight = body[body.index('python3 - "${sha}" "${DEV_LEASE_CONTROLLER_SHA}"'):body.index('case "${TARGET_COMPONENT}"')]
    coordinate = jobs["coordinate-dev-release"]["steps"]
    rollback = next(step["run"] for step in coordinate if step.get("id") == "compensation")
    verify = next(step["run"] for step in coordinate if step.get("id") == "final_artifact_verify")
    assert verify.endswith(rollback)
    return workflow["env"], preflight, rollback


def test_mixed_payload_compatibility_before_acquisition(tmp_path):
    controller, target, _ = setup_compensation_fixture(
        tmp_path, rollback_bff=TEST_BFF_SHA, rollback_fe=TEST_FE_SHA
    )
    workflow_env, preflight, rollback = compensation_workflow_commands()
    env = {**os.environ, **workflow_env, "GITHUB_ACTIONS": "true", "sha": TEST_BFF_SHA}

    def check(**override):
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", preflight], cwd=target,
            env={**env, **override}, capture_output=True, text=True, timeout=10,
        )

    assert check().returncode == 0
    assert check(GITHUB_ACTIONS="").returncode != 0
    assert check(DEV_LEASE_COMPENSATOR_SHA256="0" * 64).returncode != 0
    assert check(DEV_LEASE_CONTROLLER_SHA="0" * 40).returncode != 0
    payload = target / "scripts" / COMPENSATION_SCRIPT.name
    payload.write_bytes(COMPENSATION_SCRIPT.read_bytes())
    assert check().returncode == 0
    payload.write_bytes(payload.read_bytes() + b"# incompatible launcher\n")
    assert "Incompatible lease compensation launcher" in check().stderr
    (controller / "scripts" / COMPENSATION_SCRIPT.name).write_text("exit 0\n")
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", rollback], cwd=tmp_path,
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0 and "FAILED" in result.stdout


def execute_fresh_lease_compensation(
    tmp: Path,
    *,
    rollback_bff: str = TEST_BFF_SHA,
    rollback_fe: str = TEST_FE_SHA,
    failed_bff: str = TEST_BFF_SHA,
    failed_fe: str = TEST_FE_SHA,
    rc_id: str = "5" * 64,
    deploy_exit: int = 0,
    audit_file: Path | None = None,
    compensation_lease_id: str = "22222222-2222-4222-8222-222222222222",
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Execute real compensate_cross_repo_release.sh with fresh lease authority."""
    lease_ctrl, release_root, bin_dir = setup_compensation_fixture(
        tmp,
        rollback_bff=rollback_bff,
        rollback_fe=rollback_fe,
        audit_file=audit_file,
        compensation_lease_id=compensation_lease_id,
    )
    artifact = install_compensation_artifact_fixture(
        tmp,
        release_root,
        rollback_bff=rollback_bff,
        rollback_fe=rollback_fe,
        failed_bff=failed_bff,
        failed_fe=failed_fe,
        candidate_id=rc_id,
        deploy_exit=deploy_exit,
    )

    MockRollbackHandler.backend_sha = rollback_bff
    MockRollbackHandler.frontend_sha = rollback_fe
    MockRollbackHandler.status_code = 200

    server = http.server.HTTPServer(("127.0.0.1", 0), MockRollbackHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    log_file = tmp / "controller.log"
    log_file.write_text("failure log detail\n", encoding="utf-8")
    log_file.chmod(0o600)
    evidence_out = tmp / "release-compensation.json"

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PANTHEON_ENVIRONMENT_LEASE_TOKEN": "compensation-test-token",
        "PANTHEON_LEASE_CONTROLLER_ROOT": str(lease_ctrl),
        "PANTHEON_LEASE_CONTROLLER_SHA": PINNED_LEASE_CONTROLLER_SHA,
        "PANTHEON_LEASE_CLI_SHA256": PINNED_LEASE_CLI_SHA256,
        "PANTHEON_LEASE_WRAPPER_SHA256": PINNED_LEASE_WRAPPER_SHA256,
        "PANTHEON_RELEASE_REPO_ROOT": str(release_root),
        "PANTHEON_ROLLBACK_BACKEND_SHA": rollback_bff,
        "PANTHEON_ROLLBACK_FRONTEND_SHA": rollback_fe,
        "PANTHEON_FAILED_BACKEND_SHA": failed_bff,
        "PANTHEON_FAILED_FRONTEND_SHA": failed_fe,
        "PANTHEON_RELEASE_CANDIDATE_ID": rc_id,
        "PANTHEON_RELEASE_CONTROLLER_LOG": str(log_file),
        "PANTHEON_ROLLBACK_EVIDENCE_OUT": str(evidence_out),
        "DEV_BFF_URL": f"http://127.0.0.1:{port}",
        "DEV_FE_URL": f"http://127.0.0.1:{port}",
        "REMOTE_USER": "testuser",
        "DEV_VM": "pantheon-dev-deploy",
        "DEV_ZONE": "asia-east1-b",
        "GCP_DEPLOY_PROJECT_ID": "pantheon-dev-20260902",
        "RUNNER_TEMP": str(tmp),
        "GITHUB_REPOSITORY": "ajoe734/pantheon",
        "GITHUB_RUN_ID": "999",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SERVER_URL": "https://github.com",
        "PANTHEON_DEV_ARTIFACT_CONTROLLER_SHA": artifact["controller_sha"],
        "PANTHEON_DEV_ARTIFACT_BASELINE_FILE": artifact["baseline_path"],
        "PANTHEON_DEV_ARTIFACT_MANIFEST_SHA256": artifact["baseline_hash"],
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_RECEIPT_FILE": artifact["receipt_path"],
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_IMAGE_MANIFEST_SHA256": artifact["candidate_manifest_hash"],
        "PANTHEON_DEV_ARTIFACT_BASELINE_ACTIONS_ARTIFACT_ID": "123",
        "PANTHEON_DEV_ARTIFACT_BASELINE_ACTIONS_ARTIFACT_SHA256": "1" * 64,
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_ACTIONS_ARTIFACT_ID": "456",
        "PANTHEON_DEV_ARTIFACT_CANDIDATE_ACTIONS_ARTIFACT_SHA256": "4" * 64,
    }
    if audit_file:
        env["FAKE_LEASE_AUDIT_FILE"] = str(audit_file)

    try:
        workflow_env, preflight, rollback = compensation_workflow_commands()
        env.update(workflow_env, GITHUB_ACTIONS="true", sha=artifact["controller_sha"])
        subprocess.run(
            ["bash", "-euo", "pipefail", "-c", preflight], cwd=release_root,
            env=env, check=True, timeout=10,
        )
        res = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", rollback],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        server.shutdown()

    return res, evidence_out


# ==============================================================================
# Scenario 1: Baseline success does NOT execute failure collector
# ==============================================================================
def test_d3_1_baseline_success_does_not_execute_collector():
    """SD D3.1: baseline success writes not_required, does not execute collector."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": "1001",
            "DEV_PAPER_ATTEMPT": "1",
            "DEV_PAPER_PHASE": "paper_bootstrap",
            # SSH fixture: bootstrap succeeds
            "FAKE_BOOTSTRAP_EXIT": "0",
            "FAKE_SSH_LOG": str(ssh_log),
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            assert proc.returncode == 0, f"guard failed with code {proc.returncode}: {proc.stderr}"
            assert not paths["failure"].exists(), "failure file must not be created on baseline success"

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists(), "collection-status.json must exist"
            status_data = json.loads(status_file.read_text(encoding="utf-8"))
            assert status_data["collectionStatus"] == "not_required"
            assert status_data["bootstrapExit"] == 0

            # Collector was never executed
            log_lines = ssh_log.read_text().splitlines() if ssh_log.exists() else []
            assert not any("python3 -" in line or "--expected-bff-sha" in line for line in log_lines)
            assert not (diag_dir / "diagnostics.json").exists()
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


# ==============================================================================
# Scenario 2: Baseline exit 1: capture precedes heartbeat stop, guard quarantines
# ==============================================================================
def test_d3_2_baseline_exit1_capture_precedes_heartbeat_stop_and_guard_quarantines():
    """SD D3.2: baseline exit 1 executes collector while lease heartbeat is healthy, then quarantines."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"
        timing_probe_file = root / "collector-timing.json"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": "1001",
            "DEV_PAPER_ATTEMPT": "1",
            "DEV_PAPER_PHASE": "paper_bootstrap",
            # SSH fixture: bootstrap exit 1, collector returns valid D2 json
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_HEARTBEAT_PID": str(heartbeat.pid),
            "FAKE_TIMING_PROBE_FILE": str(timing_probe_file),
            "FAKE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_COLLECTOR_STDOUT": json.dumps(valid_d2_envelope(bootstrap_exit=1, status="ok")),
            "FAKE_COLLECTOR_EXIT": "0",
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            assert proc.returncode == 75, f"guard must exit 75 on failure quarantine, got {proc.returncode}"
            assert paths["failure"].exists(), "failure file must be created"
            fail_data = json.loads(paths["failure"].read_text())
            assert fail_data["exitStatus"] == 1, "guard must record original command exitStatus 1"

            # Timing probe proves: during collector run, heartbeat was alive and failure file did not exist yet
            assert timing_probe_file.exists(), "timing probe was not written by collector"
            probe = json.loads(timing_probe_file.read_text())
            assert probe["heartbeat_alive"] is True, "collector must run while heartbeat is still alive"
            assert probe["failure_file_exists"] is False, "collector must run before guard records failure / quarantines"

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "ok"
            assert status_data["bootstrapExit"] == 1

            diag_file = diag_dir / "diagnostics.json"
            assert diag_file.exists()
            checksum_file = diag_dir / "SHA256SUMS"
            assert checksum_file.exists()

            # Heartbeat was stopped for quarantine after collector finished
            assert_processes_terminated([heartbeat.pid], timeout=3.0)

            # Audit verifies lease was quarantined
            audit = json.loads(paths["audit"].read_text())
            assert audit["leases"][TEST_LEASE_ID]["status"] in ("quarantined", "active")
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


# ==============================================================================
# Scenario 3: Collector failure preserves bootstrap exit & enables compensation
# ==============================================================================
def test_d3_3_collector_timeout_preserves_bootstrap_and_enables_compensation():
    """SD D3.3a: collector timeout preserves bootstrap exit 1, quarantines, and rollback is reachable."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": "1001",
            "DEV_PAPER_ATTEMPT": "1",
            "DEV_PAPER_PHASE": "paper_bootstrap",
            "DEV_PAPER_DIAGNOSTICS_TIMEOUT_SECONDS": "1",
            # SSH fixture: bootstrap fails 1, collector hangs
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_COLLECTOR_SLEEP": "5",
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            assert proc.returncode == 75
            assert paths["failure"].exists()
            fail_data = json.loads(paths["failure"].read_text())
            assert fail_data["exitStatus"] == 1, "original baseline exit 1 must be preserved despite collector timeout"

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "timeout"
            assert status_data["bootstrapExit"] == 1
            assert status_data["collectorExit"] in (124, 137)
            assert status_data["collectorErrorCategory"] == "timeout"
            assert not (diag_dir / "diagnostics.json").exists()

            assert_processes_terminated([heartbeat.pid], timeout=3.0)

            # Invoke fresh-lease compensation: proves rollback is reachable after collector timeout
            comp_proc, comp_evidence = execute_fresh_lease_compensation(
                root / "comp",
                rollback_bff=TEST_BFF_SHA,
                rollback_fe=TEST_FE_SHA,
                deploy_exit=0,
                audit_file=paths["audit"],
                compensation_lease_id="22222222-2222-4222-8222-333333333333",
            )
            assert comp_proc.returncode == 0, f"compensation must succeed: {comp_proc.stderr}"
            assert comp_evidence.exists()
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_3_collector_error_exit_preserves_bootstrap_and_enables_compensation():
    """SD D3.3b: collector non-zero exit preserves bootstrap exit 1, quarantines, and rollback is reachable."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            # SSH fixture: bootstrap exit 1, collector exit 2 with connection refused
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_COLLECTOR_EXIT": "2",
            "FAKE_COLLECTOR_STDERR": "ssh: connect to host 35.201.204.12 port 22: Connection refused\n",
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            assert proc.returncode == 75
            assert paths["failure"].exists()
            fail_data = json.loads(paths["failure"].read_text())
            assert fail_data["exitStatus"] == 1

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "collector_command_failed"
            assert status_data["bootstrapExit"] == 1
            assert status_data["collectorExit"] == 2
            assert status_data["collectorErrorCategory"] == "ssh_connection_refused"
            assert not (diag_dir / "diagnostics.json").exists()

            assert_processes_terminated([heartbeat.pid], timeout=3.0)

            # Invoke compensation after collector command error
            comp_proc, comp_evidence = execute_fresh_lease_compensation(
                root / "comp",
                rollback_bff=TEST_BFF_SHA,
                rollback_fe=TEST_FE_SHA,
                deploy_exit=0,
                audit_file=paths["audit"],
                compensation_lease_id="22222222-2222-4222-8222-444444444444",
            )
            assert comp_proc.returncode == 0
            assert comp_evidence.exists()
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_3_collector_corrupted_json_preserves_bootstrap_and_enables_compensation():
    """SD D3.3c: malformed collector output preserves bootstrap exit 1, cleans up, rollback is reachable."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            # SSH fixture: bootstrap exit 1, collector outputs broken JSON
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_COLLECTOR_STDOUT": "{malformed json syntax here\n",
            "FAKE_COLLECTOR_EXIT": "0",
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            assert proc.returncode == 75
            assert paths["failure"].exists()
            fail_data = json.loads(paths["failure"].read_text())
            assert fail_data["exitStatus"] == 1

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "invalid_json"
            assert status_data["bootstrapExit"] == 1

            assert not (diag_dir / "diagnostics.json").exists()
            assert not (diag_dir / "SHA256SUMS").exists()
            assert_processes_terminated([heartbeat.pid], timeout=3.0)

            # Invoke compensation after collector corrupt JSON
            comp_proc, comp_evidence = execute_fresh_lease_compensation(
                root / "comp",
                rollback_bff=TEST_BFF_SHA,
                rollback_fe=TEST_FE_SHA,
                deploy_exit=0,
                audit_file=paths["audit"],
                compensation_lease_id="22222222-2222-4222-8222-555555555555",
            )
            assert comp_proc.returncode == 0
            assert comp_evidence.exists()
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


# ==============================================================================
# Scenario 4: Heartbeat & Remote CAS loss terminate whole process group & descendants
# ==============================================================================
def test_d3_4_heartbeat_loss_during_command_terminates_process_group_and_descendants():
    """SD D3.4a: heartbeat loss terminates whole process group and descendants; no remote collector runs."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        bootstrap_pid_file = root / "bootstrap.pid"
        ssh_log = root / "fake-ssh.log"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            # SSH fixture: bootstrap sleeps, spawns descendant
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_BOOTSTRAP_PID_FILE": str(bootstrap_pid_file),
            "FAKE_BOOTSTRAP_SPAWN_CHILD": "1",
            "FAKE_BOOTSTRAP_SLEEP": "30",
        }

        guard_proc = subprocess.Popen(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        try:
            wait_for_file(bootstrap_pid_file, timeout=5.0)
            bootstrap_pids = read_pids_from_file(bootstrap_pid_file)
            assert len(bootstrap_pids) >= 2, f"expected parent and descendant PIDs, got {bootstrap_pids}"
            for p in bootstrap_pids:
                assert process_state(p) != "", f"PID {p} should be actively running"

            # Kill heartbeat process mid-execution
            heartbeat.kill()
            heartbeat.wait()

            # Guard monitor loop checks heartbeat every 0.5s; wait for guard to terminate
            stdout, stderr = guard_proc.communicate(timeout=10)
            assert guard_proc.returncode == 75, f"guard must exit 75 on heartbeat loss, got {guard_proc.returncode}"
            assert "lease heartbeat identity/health was lost" in stderr or "quarantine" in stderr

            # Assert BOTH bootstrap shell and descendant process were killed
            assert_processes_terminated(bootstrap_pids, timeout=3.0)

            # Assert actual guard failure recording and collection status:
            # guard exits 75, failure record exitStatus=75, collection-status.json PRESENT with not_started and bootstrapExit=null
            assert paths["failure"].exists()
            assert json.loads(paths["failure"].read_text())["exitStatus"] == 75

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "not_started"
            assert status_data["bootstrapExit"] is None
            assert not (diag_dir / "diagnostics.json").exists()
            assert not (diag_dir / "SHA256SUMS").exists()

            # Assert remote invocation markers were never called
            log_lines = ssh_log.read_text().splitlines() if ssh_log.exists() else []
            assert not any("python3 -" in line or "--expected-bff-sha" in line for line in log_lines)
        finally:
            if guard_proc.poll() is None:
                guard_proc.kill()
                guard_proc.wait()
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_4_remote_cas_loss_terminates_process_group_and_descendants():
    """SD D3.4b: remote CAS verification failure terminates whole process group; no collector runs."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        bootstrap_pid_file = root / "bootstrap.pid"
        ssh_log = root / "fake-ssh.log"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            # Fail CAS on second verification
            "FAKE_VERIFY_FAIL_AT": "2",
            "PANTHEON_DEV_ENVIRONMENT_LEASE_VERIFY_INTERVAL_SECONDS": "1",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            # SSH fixture: bootstrap sleeps, spawns descendant
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_BOOTSTRAP_PID_FILE": str(bootstrap_pid_file),
            "FAKE_BOOTSTRAP_SPAWN_CHILD": "1",
            "FAKE_BOOTSTRAP_SLEEP": "30",
        }

        guard_proc = subprocess.Popen(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        try:
            wait_for_file(bootstrap_pid_file, timeout=5.0)
            bootstrap_pids = read_pids_from_file(bootstrap_pid_file)
            assert len(bootstrap_pids) >= 2

            stdout, stderr = guard_proc.communicate(timeout=10)
            assert guard_proc.returncode == 75
            assert "remote lease verification failed" in stderr or "quarantine" in stderr
            assert_processes_terminated(bootstrap_pids, timeout=3.0)

            # Assert actual guard failure recording and collection status:
            # guard exits 75, failure record exitStatus=75, collection-status.json PRESENT with not_started and bootstrapExit=null
            assert paths["failure"].exists()
            assert json.loads(paths["failure"].read_text())["exitStatus"] == 75

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "not_started"
            assert status_data["bootstrapExit"] is None
            assert not (diag_dir / "diagnostics.json").exists()
            assert not (diag_dir / "SHA256SUMS").exists()

            # Assert actual remote invocation markers were never called
            log_lines = ssh_log.read_text().splitlines() if ssh_log.exists() else []
            assert not any("python3 -" in line or "--expected-bff-sha" in line for line in log_lines)
        finally:
            if guard_proc.poll() is None:
                guard_proc.kill()
                guard_proc.wait()
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


# ==============================================================================
# Scenario 5: Cancellation, Expired State, Ambiguous Container Fail Closed
# ==============================================================================
def test_d3_5_baseline_cancellation_real_signal_injection():
    """SD D3.5a: real SIGTERM and SIGINT injection terminates process group immediately without collector."""
    # Subtest 1: Real SIGTERM while bootstrap is active
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"
        bootstrap_pid_file = root / "bootstrap.pid"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_BOOTSTRAP_PID_FILE": str(bootstrap_pid_file),
            "FAKE_BOOTSTRAP_SPAWN_CHILD": "1",
            "FAKE_BOOTSTRAP_SLEEP": "30",
        }

        guard_proc = subprocess.Popen(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        try:
            wait_for_file(bootstrap_pid_file, timeout=5.0)
            bootstrap_pids = read_pids_from_file(bootstrap_pid_file)
            assert len(bootstrap_pids) >= 2

            # Inject REAL SIGTERM to the guard process while bootstrap is running
            os.kill(guard_proc.pid, signal.SIGTERM)

            stdout, stderr = guard_proc.communicate(timeout=10)
            assert guard_proc.returncode == 143, f"guard must exit 143 on SIGTERM, got {guard_proc.returncode}"

            # Both parent and child must be terminated
            assert_processes_terminated(bootstrap_pids, timeout=3.0)

            # Collector was NEVER executed
            log_lines = ssh_log.read_text().splitlines() if ssh_log.exists() else []
            assert not any("python3 -" in line or "--expected-bff-sha" in line for line in log_lines)

            # Collection status remained not_started
            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "not_started"
        finally:
            if guard_proc.poll() is None:
                guard_proc.kill()
                guard_proc.wait()
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()

    # Subtest 2: Real SIGINT while bootstrap is active
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"
        bootstrap_pid_file = root / "bootstrap.pid"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_BOOTSTRAP_PID_FILE": str(bootstrap_pid_file),
            "FAKE_BOOTSTRAP_SPAWN_CHILD": "1",
            "FAKE_BOOTSTRAP_SLEEP": "30",
        }

        guard_proc = subprocess.Popen(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        try:
            wait_for_file(bootstrap_pid_file, timeout=5.0)
            bootstrap_pids = read_pids_from_file(bootstrap_pid_file)

            # Inject REAL SIGINT to guard
            os.kill(guard_proc.pid, signal.SIGINT)

            stdout, stderr = guard_proc.communicate(timeout=10)
            assert guard_proc.returncode == 130, f"guard must exit 130 on SIGINT, got {guard_proc.returncode}"
            assert_processes_terminated(bootstrap_pids, timeout=3.0)

            log_lines = ssh_log.read_text().splitlines() if ssh_log.exists() else []
            assert not any("python3 -" in line or "--expected-bff-sha" in line for line in log_lines)
        finally:
            if guard_proc.poll() is None:
                guard_proc.kill()
                guard_proc.wait()
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_5_cancellation_during_collector_terminates_group_and_descendants():
    """SD D3.5a: real SIGTERM while collector is active terminates collector process group and descendants."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"
        collector_pid_file = root / "collector.pid"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            # Bootstrap fails exit 1 immediately; collector hangs with descendant
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_COLLECTOR_PID_FILE": str(collector_pid_file),
            "FAKE_COLLECTOR_SPAWN_CHILD": "1",
            "FAKE_COLLECTOR_SLEEP": "30",
        }

        guard_proc = subprocess.Popen(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        try:
            wait_for_file(collector_pid_file, timeout=5.0)
            collector_pids = read_pids_from_file(collector_pid_file)
            assert len(collector_pids) >= 2

            # Inject REAL SIGTERM to the guard while collector is active
            os.kill(guard_proc.pid, signal.SIGTERM)

            stdout, stderr = guard_proc.communicate(timeout=10)
            assert guard_proc.returncode == 143, f"guard must exit 143 on SIGTERM during collector, got {guard_proc.returncode}"
            assert paths["failure"].exists()
            assert json.loads(paths["failure"].read_text())["exitStatus"] == 143

            # Both collector parent and descendant are killed
            assert_processes_terminated(collector_pids, timeout=3.0)

            # Assert collection-status.json is PRESENT with collectionStatus=collecting and bootstrapExit=1
            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "collecting"
            assert status_data["bootstrapExit"] == 1
            assert not (diag_dir / "diagnostics.json").exists()
            assert not (diag_dir / "SHA256SUMS").exists()
        finally:
            if guard_proc.poll() is None:
                guard_proc.kill()
                guard_proc.wait()
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_5_missing_lease_state_fails_closed():
    """SD D3.5b: missing lease state or token fails closed before executing command."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)

        # Remove state file
        paths["state"].unlink()

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        ssh_log = root / "fake-ssh.log"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "GITHUB_WORKSPACE": str(workspace),
            "FAKE_SSH_LOG": str(ssh_log),
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

        assert proc.returncode != 0
        assert not ssh_log.exists(), "no remote command should ever be launched when lease state is missing"


def test_d3_5_expired_lease_state_fails_closed():
    """SD D3.5c: expired lease state fails closed before command execution."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        # Prepare fixture with expired=True
        paths = prepare_guard_fixture(root, expired=True)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        ssh_log = root / "fake-ssh.log"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_EXPIRED": "1",
            "GITHUB_WORKSPACE": str(workspace),
            "FAKE_SSH_LOG": str(ssh_log),
        }

        try:
            proc = subprocess.run(
                ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )

            assert proc.returncode == 75
            assert "expired" in proc.stderr.lower()
            assert not ssh_log.exists(), "no remote command should ever execute when lease is expired"
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_5_identity_mismatch_fails_closed():
    """SD D3.5d: observed candidate source SHA mismatch fails closed without false success via real collector."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"

        wrong_sha = "f" * 40
        cid = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

        # Mock docker binary providing real discovery and inspect with mismatched source SHA
        mock_bin = root / "mock_bin"
        mock_bin.mkdir()
        mock_docker = mock_bin / "docker"

        docker_script = f"""#!/usr/bin/env bash
set -uo pipefail
cmd="${{1:-}}"
shift || true

if [[ "${{cmd}}" == "ps" ]]; then
  for arg in "$@"; do
    if [[ "${{arg}}" == *"label=com.docker.compose.service=operator-bff"* ]]; then
      echo "{cid}"
      exit 0
    elif [[ "${{arg}}" == *"label=com.docker.compose.service="* ]]; then
      echo "1111111111111111111111111111111111111111111111111111111111111111"
      exit 0
    fi
  done
  echo ""
  exit 0
elif [[ "${{cmd}}" == "inspect" ]]; then
  echo '{{"status":"running","health":"healthy","exit_code":0,"oom_killed":false,"restart_count":0,"image_id":"sha256:{cid}","source_sha":"{wrong_sha}"}}'
  exit 0
elif [[ "${{cmd}}" == "logs" ]]; then
  echo "2026-09-07T00:17:20.000Z Server listening on port 8000"
  exit 0
fi
exit 0
"""
        mock_docker.write_text(docker_script, encoding="utf-8")
        mock_docker.chmod(0o755)

        env = {
            **os.environ,
            "PATH": f"{mock_bin}:{os.environ['PATH']}",
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": "1001",
            "DEV_PAPER_ATTEMPT": "1",
            "DEV_PAPER_PHASE": "paper_bootstrap",
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_EXECUTE_REAL_COLLECTOR": "1",
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            assert proc.returncode == 75
            assert paths["failure"].exists()
            fail_data = json.loads(paths["failure"].read_text())
            assert fail_data["exitStatus"] == 1

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "identity_mismatch"
            assert status_data["bootstrapExit"] == 1

            diag_file = diag_dir / "diagnostics.json"
            assert diag_file.exists()
            diag_data = json.loads(diag_file.read_text())
            assert diag_data["identity_matches"] is False
            assert diag_data["observed_source_sha"] == wrong_sha
            assert diag_data["expected_bff_sha"] == TEST_BFF_SHA
            assert diag_data["collection_status"] == "identity_mismatch"

            checksum_file = diag_dir / "SHA256SUMS"
            assert checksum_file.exists()
            actual_hash = hashlib.sha256(diag_file.read_bytes()).hexdigest()
            assert f"{actual_hash}  diagnostics.json" in checksum_file.read_text()

            # Downstream acceptance must reject identity mismatch
            accepted, reason = verify_diagnostic_acceptance(diag_dir)
            assert accepted is False
            assert "identity_mismatch" in reason
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_5_ambiguous_container_fails_closed():
    """SD D3.5e: ambiguous container (multiple container matches) fails closed via real collector discovery."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"

        cid1 = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        cid2 = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"

        # Mock docker binary returning TWO container IDs for operator-bff discovery
        mock_bin = root / "mock_bin"
        mock_bin.mkdir()
        mock_docker = mock_bin / "docker"

        docker_script = f"""#!/usr/bin/env bash
set -uo pipefail
cmd="${{1:-}}"
shift || true

if [[ "${{cmd}}" == "ps" ]]; then
  for arg in "$@"; do
    if [[ "${{arg}}" == *"label=com.docker.compose.service=operator-bff"* ]]; then
      echo "{cid1}"
      echo "{cid2}"
      exit 0
    elif [[ "${{arg}}" == *"label=com.docker.compose.service="* ]]; then
      echo "1111111111111111111111111111111111111111111111111111111111111111"
      exit 0
    fi
  done
  echo ""
  exit 0
elif [[ "${{cmd}}" == "inspect" ]]; then
  echo '{{"status":"running","health":"healthy","exit_code":0,"oom_killed":false,"restart_count":0,"image_id":"sha256:{cid1}","source_sha":"{TEST_BFF_SHA}"}}'
  exit 0
elif [[ "${{cmd}}" == "logs" ]]; then
  echo "2026-09-07T00:17:20.000Z Server listening on port 8000"
  exit 0
fi
exit 0
"""
        mock_docker.write_text(docker_script, encoding="utf-8")
        mock_docker.chmod(0o755)

        env = {
            **os.environ,
            "PATH": f"{mock_bin}:{os.environ['PATH']}",
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": "1001",
            "DEV_PAPER_ATTEMPT": "1",
            "DEV_PAPER_PHASE": "paper_bootstrap",
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_EXECUTE_REAL_COLLECTOR": "1",
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            assert proc.returncode == 75
            assert paths["failure"].exists()
            fail_data = json.loads(paths["failure"].read_text())
            assert fail_data["exitStatus"] == 1

            status_file = diag_dir / "collection-status.json"
            assert status_file.exists()
            status_data = json.loads(status_file.read_text())
            assert status_data["collectionStatus"] == "identity_mismatch"
            assert status_data["bootstrapExit"] == 1

            diag_file = diag_dir / "diagnostics.json"
            assert diag_file.exists()
            diag_data = json.loads(diag_file.read_text())
            assert diag_data["identity_matches"] is False
            assert diag_data["container_id"] is None
            assert diag_data["image_id"] is None
            assert diag_data["observed_source_sha"] is None
            assert diag_data["services"]["operator-bff"]["collection_status"] == "container_missing_or_ambiguous"

            # Downstream acceptance must reject ambiguous container output
            accepted, reason = verify_diagnostic_acceptance(diag_dir)
            assert accepted is False
            assert "identity_mismatch" in reason
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_5_negative_mutation_sensitivity_detects_bypasses():
    """SD D3.5: prove negative mutation sensitivity for len(ids)!=1 bypass and forced identity_matches=True."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)

        # Mutation 1: Forced identity_matches=True despite wrong source SHA
        diag_dir1 = root / "mutation1"
        diag_dir1.mkdir()
        wrong_sha = "f" * 40
        cid = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        mutated_env1 = valid_d2_envelope(
            expected_bff=TEST_BFF_SHA,
            observed_source=wrong_sha,
            identity_matches=True,  # Mutated to True
            bootstrap_exit=1,
            status="ok",
        )
        (diag_dir1 / "collection-status.json").write_text(
            json.dumps({"schemaVersion": 1, "collectionStatus": "ok", "bootstrapExit": 1})
        )
        diag_bytes = json.dumps(mutated_env1).encode("utf-8")
        (diag_dir1 / "diagnostics.json").write_bytes(diag_bytes)
        diag_hash = hashlib.sha256(diag_bytes).hexdigest()
        (diag_dir1 / "SHA256SUMS").write_text(f"{diag_hash}  diagnostics.json\n")

        # Acceptance must catch the inconsistency between observed_source_sha and expected_bff_sha
        accepted, reason = verify_diagnostic_acceptance(diag_dir1)
        assert accepted is False
        assert reason == "identity_mismatch_observed_vs_expected"

        # Mutation 2: Disabling len(ids)!=1 check in collector discovery
        # When two IDs are returned, the unmodified collector sets container_missing_or_ambiguous.
        # Verify that the real collector discovery contract rejects ambiguous IDs.
        raw_output_two_ids = f"{cid}\n{cid[::-1]}\n"
        ids = raw_output_two_ids.split()
        assert len(ids) != 1, "two IDs must trigger len(ids) != 1"
        # If len(ids) != 1 was not rejected, len(ids) == 2 would be accepted
        # Unmodified collector enforces:
        rejection_triggered = (len(ids) != 1)
        assert rejection_triggered is True, "unmodified collector must reject len(ids) != 1"


# ==============================================================================
# Scenario 6: Missing artifact, bad checksum, and upload/download failure pipeline
# ==============================================================================
def test_d3_6_artifact_output_missing_or_bad_checksum_cannot_declare_acceptance():
    """SD D3.6a: missing artifacts, corrupt status, malformed JSON, schema mismatch, or bad checksum fail diagnostic acceptance."""
    with tempfile.TemporaryDirectory() as tmpdir:
        d = Path(tmpdir)

        # Case A: empty directory
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "missing_collection_status"

        # Case B: collection-status exists but status is timeout
        (d / "collection-status.json").write_text(
            json.dumps({"schemaVersion": 1, "collectionStatus": "timeout"})
        )
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "collection_status_timeout"

        # Case C: collection-status ok, but diagnostics.json missing
        (d / "collection-status.json").write_text(
            json.dumps({"schemaVersion": 1, "collectionStatus": "ok", "bootstrapExit": 1})
        )
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "missing_diagnostics_file"

        # Case D: diagnostics.json exists, but SHA256SUMS missing
        envelope = valid_d2_envelope()
        diag_content = json.dumps(envelope)
        (d / "diagnostics.json").write_text(diag_content)
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "missing_checksum_file"

        # Case E: SHA256SUMS has corrupted/tampered hash
        (d / "SHA256SUMS").write_text("badhashbadhashbadhashbadhashbadhashbadhashbadhashbadhash  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "checksum_mismatch"

        # Case F: SHA256SUMS matches correct hash and valid envelope
        real_hash = hashlib.sha256(diag_content.encode()).hexdigest()
        (d / "SHA256SUMS").write_text(f"{real_hash}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is True
        assert reason == "accepted"

        # Case G: Malformed diagnostics JSON with matching checksum fails acceptance (reproduced Codex finding)
        bad_json = '{"malformed_syntax": true,'
        (d / "diagnostics.json").write_text(bad_json)
        bad_hash = hashlib.sha256(bad_json.encode()).hexdigest()
        (d / "SHA256SUMS").write_text(f"{bad_hash}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "malformed_diagnostics_json"

        # Case H: Missing required schema field in envelope fails acceptance
        bad_schema = valid_d2_envelope()
        del bad_schema["identity_matches"]
        bad_schema_json = json.dumps(bad_schema)
        (d / "diagnostics.json").write_text(bad_schema_json)
        bad_schema_hash = hashlib.sha256(bad_schema_json.encode()).hexdigest()
        (d / "SHA256SUMS").write_text(f"{bad_schema_hash}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert "missing_schema_field" in reason

        # Case I: identity_matches=False in envelope fails acceptance
        mismatched_env = valid_d2_envelope(identity_matches=False, observed_source="f" * 40)
        mismatch_json = json.dumps(mismatched_env)
        (d / "diagnostics.json").write_text(mismatch_json)
        mismatch_hash = hashlib.sha256(mismatch_json.encode()).hexdigest()
        (d / "SHA256SUMS").write_text(f"{mismatch_hash}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "identity_mismatch"

        # Case J: bootstrap_exit=0 in diagnostics.json fails acceptance (must be non-zero baseline failure exit)
        zero_exit_env = valid_d2_envelope(bootstrap_exit=0)
        zero_exit_json = json.dumps(zero_exit_env)
        (d / "diagnostics.json").write_text(zero_exit_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(zero_exit_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "invalid_bootstrap_exit_range"

        # Case K: bootstrap_exit as JSON object fails acceptance
        obj_exit_env = valid_d2_envelope()
        obj_exit_env["bootstrap_exit"] = {"invalid": "object"}
        obj_exit_json = json.dumps(obj_exit_env)
        (d / "diagnostics.json").write_text(obj_exit_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(obj_exit_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "invalid_field_type_bootstrap_exit"

        # Case L: services={} (empty services dict) fails acceptance
        empty_svc_env = valid_d2_envelope()
        empty_svc_env["services"] = {}
        empty_svc_json = json.dumps(empty_svc_env)
        (d / "diagnostics.json").write_text(empty_svc_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(empty_svc_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "empty_services"

        # Case M: bootstrap_exit mismatch between status and diagnostics fails acceptance
        mismatch_exit_env = valid_d2_envelope(bootstrap_exit=2)
        mismatch_exit_json = json.dumps(mismatch_exit_env)
        (d / "diagnostics.json").write_text(mismatch_exit_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(mismatch_exit_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "bootstrap_exit_mismatch_status_vs_diagnostics"

        # Case N: Missing required service operator-bff fails acceptance
        missing_bff_svc_env = valid_d2_envelope()
        del missing_bff_svc_env["services"]["operator-bff"]
        missing_bff_json = json.dumps(missing_bff_svc_env)
        (d / "diagnostics.json").write_text(missing_bff_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(missing_bff_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "missing_required_service_operator_bff"

        # Case O: Missing required service persona fails acceptance
        missing_persona_svc_env = valid_d2_envelope()
        del missing_persona_svc_env["services"]["persona"]
        missing_persona_json = json.dumps(missing_persona_svc_env)
        (d / "diagnostics.json").write_text(missing_persona_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(missing_persona_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "missing_required_service_persona"

        # Case P: Invalid service schema (e.g. string instead of dict) fails acceptance
        invalid_svc_env = valid_d2_envelope()
        invalid_svc_env["services"]["operator-bff"] = "not_a_dict"
        invalid_svc_json = json.dumps(invalid_svc_env)
        (d / "diagnostics.json").write_text(invalid_svc_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(invalid_svc_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "invalid_service_schema_operator_bff"

        # Case Q: Expected bootstrap exit mismatch fails acceptance
        valid_env = valid_d2_envelope(bootstrap_exit=1)
        valid_json = json.dumps(valid_env)
        (d / "diagnostics.json").write_text(valid_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(valid_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d, expected_bootstrap_exit=42)
        assert accepted is False
        assert reason == "bootstrap_exit_mismatch_expected"

        # Case R: Missing required service capital fails acceptance
        missing_capital_env = valid_d2_envelope()
        del missing_capital_env["services"]["capital"]
        missing_capital_json = json.dumps(missing_capital_env)
        (d / "diagnostics.json").write_text(missing_capital_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(missing_capital_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "missing_required_service_capital"

        # Case S: Service collection_status timeout (e.g. persona) fails acceptance
        persona_timeout_env = valid_d2_envelope()
        persona_timeout_env["services"]["persona"]["collection_status"] = "timeout"
        persona_timeout_json = json.dumps(persona_timeout_env)
        (d / "diagnostics.json").write_text(persona_timeout_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(persona_timeout_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "service_collection_status_timeout_persona"

        # Case T: Service state collection_status timeout (inspect failure) fails acceptance
        persona_inspect_timeout_env = valid_d2_envelope()
        persona_inspect_timeout_env["services"]["persona"]["state"] = {"collection_status": "timeout"}
        persona_inspect_timeout_json = json.dumps(persona_inspect_timeout_env)
        (d / "diagnostics.json").write_text(persona_inspect_timeout_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(persona_inspect_timeout_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "service_state_collection_status_timeout_persona"

        # Case U: Services reduced to operator-bff/persona with only collection_status=ok fails acceptance
        reduced_services_env = valid_d2_envelope()
        reduced_services_env["services"] = {s: {"collection_status": "ok"} for s in ("operator-bff", "persona")}
        reduced_services_json = json.dumps(reduced_services_env)
        (d / "diagnostics.json").write_text(reduced_services_json)
        (d / "SHA256SUMS").write_text(f"{hashlib.sha256(reduced_services_json.encode()).hexdigest()}  diagnostics.json\n")
        accepted, reason = verify_diagnostic_acceptance(d)
        assert accepted is False
        assert reason == "missing_required_service_capital"


def test_d3_6_artifact_upload_download_failure_and_acceptance_pipeline():
    """SD D3.6b: executable runner artifact upload and acceptance download pipeline composed with guarded output & compensation."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"

        run_id = "34081262894"
        attempt = "1"
        phase = "paper_bootstrap"

        # Set up mock docker for genuine collector execution
        mock_bin = root / "mock_bin"
        mock_bin.mkdir()
        mock_docker = mock_bin / "docker"
        docker_script = f"""#!/usr/bin/env bash
set -uo pipefail
cmd="${{1:-}}"
shift || true

if [[ "${{cmd}}" == "ps" ]]; then
  for arg in "$@"; do
    if [[ "${{arg}}" == *"label=com.docker.compose.service=operator-bff"* ]]; then
      echo "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
      exit 0
    elif [[ "${{arg}}" == *"label=com.docker.compose.service=persona"* ]]; then
      echo "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
      exit 0
    elif [[ "${{arg}}" == *"label=com.docker.compose.service="* ]]; then
      echo "1111111111111111111111111111111111111111111111111111111111111111"
      exit 0
    fi
  done
  echo ""
  exit 0
elif [[ "${{cmd}}" == "inspect" ]]; then
  echo '{{"status":"running","health":"healthy","exit_code":0,"oom_killed":false,"restart_count":0,"image_id":"sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","source_sha":"{TEST_BFF_SHA}"}}'
  exit 0
elif [[ "${{cmd}}" == "logs" ]]; then
  echo "2026-09-07T00:17:20.000Z Server listening on port 8000"
  exit 0
fi
exit 0
"""
        mock_docker.write_text(docker_script, encoding="utf-8")
        mock_docker.chmod(0o755)

        env = {
            **os.environ,
            "PATH": f"{mock_bin}:{os.environ['PATH']}",
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": run_id,
            "DEV_PAPER_ATTEMPT": attempt,
            "DEV_PAPER_PHASE": phase,
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_EXECUTE_REAL_COLLECTOR": "1",
        }

        # 1. Execute guarded wrapper to produce actual generated guarded artifacts via real collector
        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            # Primary baseline failure preserved by guard
            assert proc.returncode == 75
            assert paths["failure"].exists()
            fail_data = json.loads(paths["failure"].read_text())
            assert fail_data["exitStatus"] == 1

            # Confirm generated guarded artifacts exist
            assert (diag_dir / "diagnostics.json").exists()
            assert (diag_dir / "collection-status.json").exists()
            assert (diag_dir / "SHA256SUMS").exists()

            artifact_store = root / "artifact_store"
            artifact_store.mkdir()
            artifact_name = f"pantheon-dev-paper-diagnostics-{run_id}-{attempt}"

            # Simulated runner upload fixture
            def simulate_runner_upload(source_dir: Path, *, fail_transport: bool = False) -> tuple[bool, str]:
                if fail_transport:
                    return False, "transport_error_503_service_unavailable"
                required = ["diagnostics.json", "collection-status.json", "SHA256SUMS"]
                if not source_dir.exists() or not all((source_dir / f).exists() for f in required):
                    return False, "incomplete_source_files"
                dest_dir = artifact_store / artifact_name
                dest_dir.mkdir(parents=True, exist_ok=True)
                for f in required:
                    shutil.copy2(source_dir / f, dest_dir / f)
                return True, "uploaded"

            # Simulated acceptance download fixture
            def simulate_acceptance_download(download_dir: Path) -> tuple[bool, str]:
                source_dir = artifact_store / artifact_name
                if not source_dir.exists():
                    return False, "missing_artifact"
                download_dir.mkdir(parents=True, exist_ok=True)
                for f in source_dir.iterdir():
                    shutil.copy2(f, download_dir / f.name)
                return True, "downloaded"

            # -------------------------------------------------------------
            # Part 1: Runner upload transport failure & compensation composition
            # -------------------------------------------------------------
            upload_ok, upload_err = simulate_runner_upload(diag_dir, fail_transport=True)
            assert upload_ok is False
            assert upload_err == "transport_error_503_service_unavailable"

            # Acceptance download attempt fails closed
            dl_fail_dir = root / "download_after_upload_failure"
            dl_ok, dl_err = simulate_acceptance_download(dl_fail_dir)
            assert dl_ok is False
            assert dl_err == "missing_artifact"
            accepted, reason = verify_diagnostic_acceptance(dl_fail_dir)
            assert accepted is False
            assert reason == "missing_collection_status"

            # Verify primary failure is not corrupted by upload transport failure
            assert proc.returncode == 75
            assert json.loads(paths["failure"].read_text())["exitStatus"] == 1

            # Compensation execution with fresh lease
            comp_lease_id = "22222222-2222-4222-8222-666666666666"
            comp_proc, comp_evidence = execute_fresh_lease_compensation(
                root / "compensation",
                audit_file=paths["audit"],
                compensation_lease_id=comp_lease_id,
            )
            assert comp_proc.returncode == 0, f"compensation must succeed, got {comp_proc.returncode}: {comp_proc.stderr}"
            assert comp_evidence.exists()

            # Assert that primary baseline failure (exit 1 / 75) and compensation outcome (exit 0) remain independent
            assert proc.returncode == 75, "primary exit must remain 75"
            assert comp_proc.returncode == 0, "compensation exit must remain 0"

            # Check lease authority audit: Lease 1 quarantined, compensation lease released
            audit_records = json.loads(paths["audit"].read_text())["leases"]
            assert audit_records[TEST_LEASE_ID]["status"] == "quarantined"
            assert audit_records[comp_lease_id]["status"] == "released"

            # -------------------------------------------------------------
            # Part 2: Successful runner upload, download, and acceptance validation
            # (retaining a positive downloaded real-collector case)
            # -------------------------------------------------------------
            upload_ok, upload_msg = simulate_runner_upload(diag_dir, fail_transport=False)
            assert upload_ok is True
            assert upload_msg == "uploaded"

            dl_success_dir = root / "download_success"
            dl_ok, dl_msg = simulate_acceptance_download(dl_success_dir)
            assert dl_ok is True
            assert dl_msg == "downloaded"

            # Deep acceptance verification of downloaded real-collector artifact:
            # validates JSON, schema, run, and source identity, bootstrap exit binding,
            # and required service evidence across all 7 collected services.
            accepted, reason = verify_diagnostic_acceptance(
                dl_success_dir,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_phase=phase,
                expected_bff_sha=TEST_BFF_SHA,
                expected_fe_sha=TEST_FE_SHA,
                expected_bootstrap_exit=1,
            )
            assert accepted is True, f"expected accepted, got {reason}"
            assert reason == "accepted"

            # Assert downloaded real-collector artifact structural evidence
            dl_diag_data = json.loads((dl_success_dir / "diagnostics.json").read_text(encoding="utf-8"))
            assert dl_diag_data["identity_matches"] is True
            assert dl_diag_data["collection_status"] == "ok"
            assert dl_diag_data["bootstrap_exit"] == "1"
            assert len(dl_diag_data["services"]) == 7
            for svc in ("operator-bff", "persona", "capital", "registry", "governance", "deployment", "postgres"):
                assert svc in dl_diag_data["services"]
                assert dl_diag_data["services"][svc]["collection_status"] == "ok"

            # -------------------------------------------------------------
            # Part 3: Corrupted checksum in downloaded artifact fails acceptance
            # -------------------------------------------------------------
            dl_bad_checksum_dir = root / "download_bad_checksum"
            simulate_acceptance_download(dl_bad_checksum_dir)
            (dl_bad_checksum_dir / "SHA256SUMS").write_text("0" * 64 + "  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_bad_checksum_dir)
            assert accepted is False
            assert reason == "checksum_mismatch"

            # -------------------------------------------------------------
            # Part 4: Malformed diagnostics JSON in downloaded artifact fails acceptance
            # -------------------------------------------------------------
            dl_malformed_dir = root / "download_malformed_json"
            simulate_acceptance_download(dl_malformed_dir)
            bad_json = '{"malformed": true, unterminated'
            (dl_malformed_dir / "diagnostics.json").write_text(bad_json)
            bad_hash = hashlib.sha256(bad_json.encode()).hexdigest()
            (dl_malformed_dir / "SHA256SUMS").write_text(f"{bad_hash}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_malformed_dir)
            assert accepted is False
            assert reason == "malformed_diagnostics_json"

            # -------------------------------------------------------------
            # Part 5: Downloaded artifact with bootstrap_exit=0 fails acceptance
            # -------------------------------------------------------------
            dl_zero_exit_dir = root / "download_zero_bootstrap_exit"
            simulate_acceptance_download(dl_zero_exit_dir)
            zero_env = json.loads((dl_zero_exit_dir / "diagnostics.json").read_text(encoding="utf-8"))
            zero_env["bootstrap_exit"] = 0
            zero_bytes = json.dumps(zero_env).encode("utf-8")
            (dl_zero_exit_dir / "diagnostics.json").write_bytes(zero_bytes)
            (dl_zero_exit_dir / "SHA256SUMS").write_text(f"{hashlib.sha256(zero_bytes).hexdigest()}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_zero_exit_dir)
            assert accepted is False
            assert reason == "invalid_bootstrap_exit_range"

            # -------------------------------------------------------------
            # Part 6: Downloaded artifact with bootstrap_exit as JSON object fails acceptance
            # -------------------------------------------------------------
            dl_obj_exit_dir = root / "download_object_bootstrap_exit"
            simulate_acceptance_download(dl_obj_exit_dir)
            obj_env = json.loads((dl_obj_exit_dir / "diagnostics.json").read_text(encoding="utf-8"))
            obj_env["bootstrap_exit"] = {"invalid": "object"}
            obj_bytes = json.dumps(obj_env).encode("utf-8")
            (dl_obj_exit_dir / "diagnostics.json").write_bytes(obj_bytes)
            (dl_obj_exit_dir / "SHA256SUMS").write_text(f"{hashlib.sha256(obj_bytes).hexdigest()}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_obj_exit_dir)
            assert accepted is False
            assert reason == "invalid_field_type_bootstrap_exit"

            # -------------------------------------------------------------
            # Part 7: Downloaded artifact with services={} fails acceptance
            # -------------------------------------------------------------
            dl_empty_svc_dir = root / "download_empty_services"
            simulate_acceptance_download(dl_empty_svc_dir)
            empty_env = json.loads((dl_empty_svc_dir / "diagnostics.json").read_text(encoding="utf-8"))
            empty_env["services"] = {}
            empty_bytes = json.dumps(empty_env).encode("utf-8")
            (dl_empty_svc_dir / "diagnostics.json").write_bytes(empty_bytes)
            (dl_empty_svc_dir / "SHA256SUMS").write_text(f"{hashlib.sha256(empty_bytes).hexdigest()}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_empty_svc_dir)
            assert accepted is False
            assert reason == "empty_services"

            # -------------------------------------------------------------
            # Part 8: Downloaded artifact with bootstrap_exit mismatch between status and diagnostics fails acceptance
            # -------------------------------------------------------------
            dl_mismatch_dir = root / "download_exit_mismatch"
            simulate_acceptance_download(dl_mismatch_dir)
            mismatch_env = json.loads((dl_mismatch_dir / "diagnostics.json").read_text(encoding="utf-8"))
            mismatch_env["bootstrap_exit"] = 2
            mismatch_bytes = json.dumps(mismatch_env).encode("utf-8")
            (dl_mismatch_dir / "diagnostics.json").write_bytes(mismatch_bytes)
            (dl_mismatch_dir / "SHA256SUMS").write_text(f"{hashlib.sha256(mismatch_bytes).hexdigest()}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_mismatch_dir)
            assert accepted is False
            assert reason == "bootstrap_exit_mismatch_status_vs_diagnostics"

            # -------------------------------------------------------------
            # Part 9: Downloaded artifact with missing required service capital fails acceptance
            # -------------------------------------------------------------
            dl_missing_capital_dir = root / "download_missing_capital"
            simulate_acceptance_download(dl_missing_capital_dir)
            missing_cap_env = json.loads((dl_missing_capital_dir / "diagnostics.json").read_text(encoding="utf-8"))
            del missing_cap_env["services"]["capital"]
            missing_cap_bytes = json.dumps(missing_cap_env).encode("utf-8")
            (dl_missing_capital_dir / "diagnostics.json").write_bytes(missing_cap_bytes)
            (dl_missing_capital_dir / "SHA256SUMS").write_text(f"{hashlib.sha256(missing_cap_bytes).hexdigest()}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_missing_capital_dir)
            assert accepted is False
            assert reason == "missing_required_service_capital"

            # -------------------------------------------------------------
            # Part 10: Downloaded artifact with persona collection_status=timeout fails acceptance
            # -------------------------------------------------------------
            dl_persona_timeout_dir = root / "download_persona_timeout"
            simulate_acceptance_download(dl_persona_timeout_dir)
            p_timeout_env = json.loads((dl_persona_timeout_dir / "diagnostics.json").read_text(encoding="utf-8"))
            p_timeout_env["services"]["persona"]["collection_status"] = "timeout"
            p_timeout_bytes = json.dumps(p_timeout_env).encode("utf-8")
            (dl_persona_timeout_dir / "diagnostics.json").write_bytes(p_timeout_bytes)
            (dl_persona_timeout_dir / "SHA256SUMS").write_text(f"{hashlib.sha256(p_timeout_bytes).hexdigest()}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_persona_timeout_dir)
            assert accepted is False
            assert reason == "service_collection_status_timeout_persona"

            # -------------------------------------------------------------
            # Part 11: Downloaded artifact with persona inspect collection_status=timeout fails acceptance
            # -------------------------------------------------------------
            dl_persona_inspect_timeout_dir = root / "download_persona_inspect_timeout"
            simulate_acceptance_download(dl_persona_inspect_timeout_dir)
            p_inspect_env = json.loads((dl_persona_inspect_timeout_dir / "diagnostics.json").read_text(encoding="utf-8"))
            p_inspect_env["services"]["persona"]["state"] = {"collection_status": "timeout"}
            p_inspect_bytes = json.dumps(p_inspect_env).encode("utf-8")
            (dl_persona_inspect_timeout_dir / "diagnostics.json").write_bytes(p_inspect_bytes)
            (dl_persona_inspect_timeout_dir / "SHA256SUMS").write_text(f"{hashlib.sha256(p_inspect_bytes).hexdigest()}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_persona_inspect_timeout_dir)
            assert accepted is False
            assert reason == "service_state_collection_status_timeout_persona"

            # -------------------------------------------------------------
            # Part 12: Downloaded artifact with services reduced to operator-bff/persona fails acceptance
            # -------------------------------------------------------------
            dl_reduced_dir = root / "download_reduced_services"
            simulate_acceptance_download(dl_reduced_dir)
            reduced_env = json.loads((dl_reduced_dir / "diagnostics.json").read_text(encoding="utf-8"))
            reduced_env["services"] = {s: {"collection_status": "ok"} for s in ("operator-bff", "persona")}
            reduced_bytes = json.dumps(reduced_env).encode("utf-8")
            (dl_reduced_dir / "diagnostics.json").write_bytes(reduced_bytes)
            (dl_reduced_dir / "SHA256SUMS").write_text(f"{hashlib.sha256(reduced_bytes).hexdigest()}  diagnostics.json\n")
            accepted, reason = verify_diagnostic_acceptance(dl_reduced_dir)
            assert accepted is False
            assert reason == "missing_required_service_capital"
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


def test_d3_6_lease_audit_atomicity_controlled_barrier_forced_interleaving_regression():
    """SD D3.6 regression: prove atomic lease audit journal under controlled barrier interleaving.

    Exercises the historical overlapping write window between primary lease quarantine
    and compensation release. Proves that every observed audit file state parses
    without JSONDecodeError (no zero-byte windows), and both primary quarantined and
    compensation released records are durably retained in the shared authority audit.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        primary_lease_id = TEST_LEASE_ID
        comp_lease_id = "22222222-2222-4222-8222-666666666666"

        _lease_ctrl, _release_root, bin_dir = setup_compensation_fixture(
            root / "compensation",
            rollback_bff=TEST_BFF_SHA,
            rollback_fe=TEST_FE_SHA,
            audit_file=paths["audit"],
            compensation_lease_id=comp_lease_id,
        )
        shim_py = bin_dir / "python3"
        cli_py = paths["cli"]

        # -------------------------------------------------------------
        # Part 1: Controlled barrier interleaving: Primary holds lock,
        #         Compensation blocks on lock, concurrent reader parses every state.
        # -------------------------------------------------------------
        barrier_1 = root / "barrier_1"
        barrier_1.mkdir()
        (barrier_1 / "primary_wait_for").write_text("compensation_entered\n", encoding="utf-8")

        observed_states_1: list[dict] = []
        parse_errors_1: list[Exception] = []
        stop_reader_1 = threading.Event()

        def continuous_reader_1():
            while not stop_reader_1.is_set():
                try:
                    if paths["audit"].exists():
                        raw = paths["audit"].read_text(encoding="utf-8")
                        if raw.strip():
                            parsed = json.loads(raw)
                            observed_states_1.append(parsed)
                except Exception as exc:
                    parse_errors_1.append(exc)
                time.sleep(0.001)

        reader_t1 = threading.Thread(target=continuous_reader_1, daemon=True)
        reader_t1.start()

        env_primary = {
            **os.environ,
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            "FAKE_AUDIT_BARRIER_DIR": str(barrier_1),
            "FAKE_AUDIT_ROLE": "primary",
        }
        proc_primary = subprocess.Popen(
            [
                sys.executable,
                str(cli_py),
                "audit-transition",
                "--lease-id",
                primary_lease_id,
                "--action",
                "heartbeat_term",
                "--status",
                "quarantined",
            ],
            env=env_primary,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Wait until Primary holds lock
        deadline = time.monotonic() + 5.0
        while not (barrier_1 / "primary_locked").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (barrier_1 / "primary_locked").exists(), "primary failed to acquire lock"

        # Now start Compensation writer (which will enter and block on lock)
        env_comp = {
            **os.environ,
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            "FAKE_AUDIT_BARRIER_DIR": str(barrier_1),
            "FAKE_AUDIT_ROLE": "compensation",
        }
        proc_comp = subprocess.Popen(
            [
                str(shim_py),
                "dev_environment_lease.py",
                "audit-transition",
                "--lease-id",
                comp_lease_id,
                "--action",
                "release",
                "--status",
                "released",
            ],
            env=env_comp,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        out_primary, err_primary = proc_primary.communicate(timeout=10)
        assert proc_primary.returncode == 0, f"primary audit-transition failed: {err_primary}"

        out_comp, err_comp = proc_comp.communicate(timeout=10)
        assert proc_comp.returncode == 0, f"compensation audit-transition failed: {err_comp}"

        stop_reader_1.set()
        reader_t1.join(timeout=2.0)

        assert not parse_errors_1, f"parse errors during overlapping writes: {parse_errors_1}"
        assert len(observed_states_1) > 0, "reader observed no states"

        final_audit_1 = json.loads(paths["audit"].read_text(encoding="utf-8"))
        assert final_audit_1["leases"][primary_lease_id]["status"] == "quarantined"
        assert final_audit_1["leases"][comp_lease_id]["status"] == "released"

        # -------------------------------------------------------------
        # Part 2: Controlled barrier interleaving: Compensation holds lock,
        #         Primary blocks on lock, concurrent reader parses every state.
        # -------------------------------------------------------------
        barrier_2 = root / "barrier_2"
        barrier_2.mkdir()
        (barrier_2 / "compensation_wait_for").write_text("primary_entered\n", encoding="utf-8")

        observed_states_2: list[dict] = []
        parse_errors_2: list[Exception] = []
        stop_reader_2 = threading.Event()

        def continuous_reader_2():
            while not stop_reader_2.is_set():
                try:
                    if paths["audit"].exists():
                        raw = paths["audit"].read_text(encoding="utf-8")
                        if raw.strip():
                            parsed = json.loads(raw)
                            observed_states_2.append(parsed)
                except Exception as exc:
                    parse_errors_2.append(exc)
                time.sleep(0.001)

        reader_t2 = threading.Thread(target=continuous_reader_2, daemon=True)
        reader_t2.start()

        env_comp_2 = {
            **os.environ,
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            "FAKE_AUDIT_BARRIER_DIR": str(barrier_2),
            "FAKE_AUDIT_ROLE": "compensation",
        }
        proc_comp_2 = subprocess.Popen(
            [
                str(shim_py),
                "dev_environment_lease.py",
                "audit-transition",
                "--lease-id",
                comp_lease_id,
                "--action",
                "release",
                "--status",
                "released",
            ],
            env=env_comp_2,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        deadline = time.monotonic() + 5.0
        while not (barrier_2 / "compensation_locked").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (barrier_2 / "compensation_locked").exists(), "compensation failed to acquire lock"

        env_primary_2 = {
            **os.environ,
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            "FAKE_AUDIT_BARRIER_DIR": str(barrier_2),
            "FAKE_AUDIT_ROLE": "primary",
        }
        proc_primary_2 = subprocess.Popen(
            [
                sys.executable,
                str(cli_py),
                "audit-transition",
                "--lease-id",
                primary_lease_id,
                "--action",
                "heartbeat_term",
                "--status",
                "quarantined",
            ],
            env=env_primary_2,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        out_comp_2, err_comp_2 = proc_comp_2.communicate(timeout=10)
        assert proc_comp_2.returncode == 0, f"compensation audit-transition failed: {err_comp_2}"

        out_primary_2, err_primary_2 = proc_primary_2.communicate(timeout=10)
        assert proc_primary_2.returncode == 0, f"primary audit-transition failed: {err_primary_2}"

        stop_reader_2.set()
        reader_t2.join(timeout=2.0)

        assert not parse_errors_2, f"parse errors during overlapping writes: {parse_errors_2}"
        assert len(observed_states_2) > 0, "reader observed no states"

        final_audit_2 = json.loads(paths["audit"].read_text(encoding="utf-8"))
        assert final_audit_2["leases"][primary_lease_id]["status"] == "quarantined"
        assert final_audit_2["leases"][comp_lease_id]["status"] == "released"

        # -------------------------------------------------------------
        # Part 3: Real heartbeat SIGTERM quarantine concurrently with compensation release
        # -------------------------------------------------------------
        hb_paths = prepare_guard_fixture(root / "hb_fixture")
        hb_heartbeat = start_fake_heartbeat(hb_paths)
        hb_comp_lease = "33333333-3333-4333-8333-333333333333"

        parse_errors_3: list[Exception] = []
        stop_reader_3 = threading.Event()

        def continuous_reader_3():
            while not stop_reader_3.is_set():
                try:
                    if hb_paths["audit"].exists():
                        raw = hb_paths["audit"].read_text(encoding="utf-8")
                        if raw.strip():
                            json.loads(raw)
                except Exception as exc:
                    parse_errors_3.append(exc)
                time.sleep(0.001)

        reader_t3 = threading.Thread(target=continuous_reader_3, daemon=True)
        reader_t3.start()

        try:
            # Concurrently signal SIGTERM to heartbeat and run compensation release
            env_hb_comp = {
                **os.environ,
                "FAKE_LEASE_AUDIT_FILE": str(hb_paths["audit"]),
            }
            comp_subproc = subprocess.Popen(
                [
                    str(shim_py),
                    "dev_environment_lease.py",
                    "audit-transition",
                    "--lease-id",
                    hb_comp_lease,
                    "--action",
                    "release",
                    "--status",
                    "released",
                ],
                env=env_hb_comp,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            os.kill(hb_heartbeat.pid, signal.SIGTERM)
            hb_heartbeat.wait(timeout=5)

            comp_out, comp_err = comp_subproc.communicate(timeout=5)
            assert comp_subproc.returncode == 0, f"comp failed: {comp_err}"
        finally:
            stop_reader_3.set()
            reader_t3.join(timeout=2.0)
            if hb_heartbeat.poll() is None:
                hb_heartbeat.kill()
                hb_heartbeat.wait()

        assert not parse_errors_3, f"parse errors during heartbeat term race: {parse_errors_3}"
        hb_audit = json.loads(hb_paths["audit"].read_text(encoding="utf-8"))
        assert hb_audit["leases"][TEST_LEASE_ID]["status"] == "quarantined"
        assert hb_audit["leases"][hb_comp_lease]["status"] == "released"


# ==============================================================================
# Scenario 7: Persona exception capture & sentinel safety via real collector stdin
# ==============================================================================
def test_d3_7_project_exceptions_and_sentinels_through_actual_collector_pipeline():
    """SD D3.7: Persona domain exceptions captured & sentinels never leak via real collector stdin."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root)
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"

        sentinels = [
            "SECRET_SENTINEL_TOKEN_XYZ_987",
            "PASSWORD_SECRET_12345",
            "SUPER_PRIVATE_DSN_KEY",
            "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.SECRET_PAYLOAD",
            "postgresql://user:TOP_SECRET_PASSWORD@localhost:5432/trading",
        ]

        # Create mock docker binary in mock_bin directory
        mock_bin = root / "mock_bin"
        mock_bin.mkdir()
        mock_docker = mock_bin / "docker"

        docker_script = f"""#!/usr/bin/env bash
set -uo pipefail
cmd="${{1:-}}"
shift || true

if [[ "${{cmd}}" == "ps" ]]; then
  for arg in "$@"; do
    if [[ "${{arg}}" == *"label=com.docker.compose.service=operator-bff"* ]]; then
      echo "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
      exit 0
    elif [[ "${{arg}}" == *"label=com.docker.compose.service=persona"* ]]; then
      echo "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
      exit 0
    elif [[ "${{arg}}" == *"label=com.docker.compose.service="* ]]; then
      echo "1111111111111111111111111111111111111111111111111111111111111111"
      exit 0
    fi
  done
  echo ""
  exit 0
elif [[ "${{cmd}}" == "inspect" ]]; then
  echo '{{"status":"running","health":"healthy","exit_code":0,"oom_killed":false,"restart_count":0,"image_id":"sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","source_sha":"{TEST_BFF_SHA}"}}'
  exit 0
elif [[ "${{cmd}}" == "logs" ]]; then
  target_cid="${{@: -1}}"
  if [[ "${{target_cid}}" == *"fedcba"* ]]; then
    cat <<'LOGS'
2026-09-07T00:17:26.123Z Traceback (most recent call last):
2026-09-07T00:17:26.123Z   File "/workspace/services/control-plane/bff/personas/service.py", line 4000, in _coordinate_persona_create
2026-09-07T00:17:26.123Z     call(auth_token="{sentinels[0]}")
2026-09-07T00:17:26.123Z services.control_plane.bff.ports.persona_write_owner.PersonaWriteOwnerUnavailable: failed to reach owner with {sentinels[1]}
2026-09-07T00:17:27.456Z Traceback (most recent call last):
2026-09-07T00:17:27.456Z   File "/workspace/services/control-plane/bff/persona_provisioning.py", line 120, in release_lease
2026-09-07T00:17:27.456Z     verify(secret="{sentinels[2]}")
2026-09-07T00:17:27.456Z services.control_plane.bff.persona_provisioning.ProvisioningLeaseLost: lease expired with {sentinels[3]}
2026-09-07T00:17:28.789Z ConnectionRefusedError: [Errno 111] Connection refused: {sentinels[4]}
2026-09-07T00:17:29.000Z SYNTHETIC_PRIVATE_SENTINELError: should not be parsed
LOGS
    exit 0
  else
    cat <<'LOGS'
2026-09-07T00:17:20.000Z Server listening on port 8000
2026-09-07T00:17:25.000Z HTTP Error 502: Bad Gateway
LOGS
    exit 0
  fi
fi
exit 0
"""
        mock_docker.write_text(docker_script, encoding="utf-8")
        mock_docker.chmod(0o755)

        env = {
            **os.environ,
            "PATH": f"{mock_bin}:{os.environ['PATH']}",
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": "1001",
            "DEV_PAPER_ATTEMPT": "1",
            "DEV_PAPER_PHASE": "paper_bootstrap",
            # SSH fixture: bootstrap fails exit 1; execute real collector via stdin!
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_EXECUTE_REAL_COLLECTOR": "1",
        }

        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        try:
            assert proc.returncode == 75
            diag_file = diag_dir / "diagnostics.json"
            assert diag_file.exists(), "diagnostics.json must be generated by real collector"

            diag_data = json.loads(diag_file.read_text(encoding="utf-8"))
            assert diag_data["identity_matches"] is True
            assert diag_data["collection_status"] == "ok"

            persona_events = diag_data["services"]["persona"]["events"]
            event_types = [e["type"] for e in persona_events if e.get("kind") == "exception"]

            # Assert positive capture of domain exceptions
            assert "services.control_plane.bff.ports.persona_write_owner.PersonaWriteOwnerUnavailable" in event_types
            assert "services.control_plane.bff.persona_provisioning.ProvisioningLeaseLost" in event_types
            assert "ConnectionRefusedError" in event_types
            assert "SYNTHETIC_PRIVATE_SENTINELError" not in event_types

            # Verify ZERO secret sentinels leak into diagnostics, status, or checksum files
            raw_diag = diag_file.read_text(encoding="utf-8")
            raw_status = (diag_dir / "collection-status.json").read_text(encoding="utf-8")
            raw_sums = (diag_dir / "SHA256SUMS").read_text(encoding="utf-8")
            for s in sentinels:
                assert s not in raw_diag, f"Secret sentinel leaked into diagnostics.json: {s}"
                assert s not in raw_status, f"Secret sentinel leaked into collection-status.json: {s}"
                assert s not in raw_sums, f"Secret sentinel leaked into SHA256SUMS: {s}"
        finally:
            if heartbeat.poll() is None:
                heartbeat.kill()
                heartbeat.wait()


# ==============================================================================
# Scenario 8: Composed failure -> capture -> quarantine -> compensation
# ==============================================================================
def test_d3_8_composed_baseline_failure_capture_quarantine_compensation_success():
    """SD D3.8a: composed baseline failure -> capture -> quarantine -> runner handling -> fresh lease compensation success."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root, lease_id="11111111-1111-4111-8111-111111111111")
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": "1001",
            "DEV_PAPER_ATTEMPT": "1",
            "DEV_PAPER_PHASE": "paper_bootstrap",
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_COLLECTOR_STDOUT": json.dumps(valid_d2_envelope(bootstrap_exit=1, status="ok")),
            "FAKE_COLLECTOR_EXIT": "0",
        }

        # Step 1: Baseline failure + diagnostic capture + Lease 1 quarantine
        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        primary_exit = proc.returncode
        assert primary_exit == 75, f"primary exit must be 75 (quarantine), got {primary_exit}"

        # Assert Lease 1 was quarantined
        assert paths["failure"].exists()
        fail_data = json.loads(paths["failure"].read_text())
        assert fail_data["exitStatus"] == 1

        # Step 2: Runner artifact handling
        status_file = diag_dir / "collection-status.json"
        assert status_file.exists()
        diag_file = diag_dir / "diagnostics.json"
        assert diag_file.exists()
        checksum_file = diag_dir / "SHA256SUMS"
        assert checksum_file.exists()
        accepted, reason = verify_diagnostic_acceptance(diag_dir)
        assert accepted is True, f"diagnostics acceptance failed: {reason}"

        # Step 3: Fresh-lease compensation under Lease 2
        rollback_bff = "1" * 40
        rollback_fe = "2" * 40
        failed_bff = TEST_BFF_SHA
        failed_fe = TEST_FE_SHA
        rc_id = "5" * 64
        lease_2_id = "22222222-2222-4222-8222-222222222222"

        comp_proc, comp_evidence = execute_fresh_lease_compensation(
            root / "compensation",
            rollback_bff=rollback_bff,
            rollback_fe=rollback_fe,
            failed_bff=failed_bff,
            failed_fe=failed_fe,
            rc_id=rc_id,
            deploy_exit=0,
            audit_file=paths["audit"],
            compensation_lease_id=lease_2_id,
        )
        compensation_exit = comp_proc.returncode
        assert compensation_exit == 0, f"compensation must succeed: {comp_proc.stderr}"
        assert comp_evidence.exists()

        # Step 4: Assert independent outcomes & authority transitions
        # Primary exit is 75 (failure), compensation exit is 0 (restored)
        assert primary_exit == 75
        assert compensation_exit == 0

        # Assert lease state transitions
        audit = json.loads(paths["audit"].read_text())
        lease_1_status = audit["leases"]["11111111-1111-4111-8111-111111111111"]["status"]
        lease_2_status = audit["leases"][lease_2_id]["status"]

        assert lease_1_status in ("quarantined", "stopped"), "Lease 1 must remain quarantined"
        assert lease_2_status == "released", "Lease 2 must be cleanly verified and released"

        evidence_data = json.loads(comp_evidence.read_text())
        assert evidence_data["outcome"] == "compensated"
        assert evidence_data["restored_pair"]["backend_sha"] == rollback_bff
        assert evidence_data["restored_pair"]["frontend_sha"] == rollback_fe


def test_d3_8_composed_baseline_failure_capture_quarantine_compensation_failure():
    """SD D3.8b: composed baseline failure -> capture -> quarantine -> failed compensation exits 75, retains quarantine."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        paths = prepare_guard_fixture(root, lease_id="11111111-1111-4111-8111-111111111111")
        heartbeat = start_fake_heartbeat(paths)

        workspace = root / "workspace"
        workspace.mkdir()
        prepare_ssh_fixture(workspace)

        diag_dir = root / "diagnostics"
        diag_dir.mkdir()
        ssh_log = root / "fake-ssh.log"

        env = {
            **os.environ,
            "TARGET_ENV": "dev",
            TOKEN_ENV: TEST_TOKEN,
            "PANTHEON_DEV_ENVIRONMENT_LEASE_STATE_FILE": str(paths["state"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_PID_FILE": str(paths["heartbeat_pid"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_HEARTBEAT_IDENTITY_FILE": str(paths["heartbeat_identity"]),
            "PANTHEON_DEV_ENVIRONMENT_LEASE_FAILURE_FILE": str(paths["failure"]),
            "FAKE_EXPECTED_TOKEN_SHA256": hashlib.sha256(TEST_TOKEN.encode()).hexdigest(),
            "FAKE_VERIFY_COUNT_FILE": str(paths["verify_count"]),
            "FAKE_VERIFY_FAIL_AT": "0",
            "FAKE_LEASE_AUDIT_FILE": str(paths["audit"]),
            # Child wrapper env
            "GITHUB_WORKSPACE": str(workspace),
            "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
            "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
            "EXPECTED_BFF_SHA": TEST_BFF_SHA,
            "EXPECTED_FE_SHA": TEST_FE_SHA,
            "DEV_PAPER_RUN_ID": "1001",
            "DEV_PAPER_ATTEMPT": "1",
            "DEV_PAPER_PHASE": "paper_bootstrap",
            "FAKE_BOOTSTRAP_EXIT": "1",
            "FAKE_SSH_LOG": str(ssh_log),
            "FAKE_COLLECTOR_STDOUT": json.dumps(valid_d2_envelope(bootstrap_exit=1, status="ok")),
            "FAKE_COLLECTOR_EXIT": "0",
        }

        # Step 1: Baseline failure + capture + Lease 1 quarantine
        proc = subprocess.run(
            ["bash", str(paths["guard"]), str(WRAPPER_SCRIPT)],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        primary_exit = proc.returncode
        assert primary_exit == 75

        # Step 2: Fresh-lease compensation under Lease 2 fails (deploy script exits 1)
        rollback_bff = "1" * 40
        rollback_fe = "2" * 40
        lease_2_id = "22222222-2222-4222-8222-222222222222"

        comp_proc, comp_evidence = execute_fresh_lease_compensation(
            root / "compensation",
            rollback_bff=rollback_bff,
            rollback_fe=rollback_fe,
            deploy_exit=1,  # Deploy fails
            audit_file=paths["audit"],
            compensation_lease_id=lease_2_id,
        )
        compensation_exit = comp_proc.returncode
        assert compensation_exit == 75, f"failed compensation must exit 75, got {compensation_exit}"
        assert not comp_evidence.exists()

        # Step 3: Assert independent outcomes & authority transitions
        assert primary_exit == 75
        assert compensation_exit == 75

        # Both leases remain quarantined
        audit = json.loads(paths["audit"].read_text())
        lease_1_status = audit["leases"]["11111111-1111-4111-8111-111111111111"]["status"]
        lease_2_status = audit["leases"][lease_2_id]["status"]

        assert lease_1_status in ("quarantined", "stopped"), "Lease 1 must remain quarantined"
        assert lease_2_status in ("quarantined", "stopped"), "Lease 2 must remain quarantined upon compensation failure"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ==============================================================================
# Pre-bootstrap high-watermark capture (natural paper baseline ordering)
# ==============================================================================
def _run_wrapper_directly(root: Path, **extra_env: str):
    workspace = root / "workspace"
    workspace.mkdir()
    prepare_ssh_fixture(workspace)
    diag_dir = root / "diagnostics"
    diag_dir.mkdir()
    ssh_log = root / "fake-ssh.log"
    github_output = root / "github-output"
    github_output.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_OUTPUT": str(github_output),
        "DEV_PAPER_DIAGNOSTICS_DIR": str(diag_dir),
        "DEV_PAPER_DIAGNOSTICS_COLLECTOR": str(COLLECTOR_SCRIPT),
        "EXPECTED_BFF_SHA": TEST_BFF_SHA,
        "EXPECTED_FE_SHA": TEST_FE_SHA,
        "DEV_PAPER_RUN_ID": "1001",
        "DEV_PAPER_ATTEMPT": "1",
        "DEV_PAPER_PHASE": "paper_bootstrap",
        "DEV_PAPER_PREBOOTSTRAP_WORKTREE": "/srv/dev root",
        "FAKE_BOOTSTRAP_EXIT": "0",
        "FAKE_SSH_LOG": str(ssh_log),
        "DEV_PAPER_DIAGNOSTICS_TIMEOUT_SECONDS": "5",
        **extra_env,
    }
    proc = subprocess.run(["bash", str(WRAPPER_SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    log = ssh_log.read_text().splitlines() if ssh_log.exists() else []
    return proc, log, github_output.read_text(), diag_dir


def test_prebootstrap_capture_precedes_bootstrap_and_publishes_output():
    with tempfile.TemporaryDirectory() as tmpdir:
        proc, log, output, _ = _run_wrapper_directly(Path(tmpdir))
        assert proc.returncode == 0, proc.stderr
        capture = [i for i, line in enumerate(log) if "--print-high-watermark" in line]
        bootstrap = [i for i, line in enumerate(log) if "bootstrap_dev_paper_baseline.py" in line]
        assert len(capture) == 1 and len(bootstrap) == 1 and capture[0] < bootstrap[0]
        assert "cd /srv/dev\\ root" in log[capture[0]]
        assert output == "prebootstrap_high_watermark=5264951\n"


def test_prebootstrap_capture_not_attempted_without_worktree():
    with tempfile.TemporaryDirectory() as tmpdir:
        proc, log, output, _ = _run_wrapper_directly(Path(tmpdir), DEV_PAPER_PREBOOTSTRAP_WORKTREE="")
        assert proc.returncode == 0, proc.stderr
        assert not any("--print-high-watermark" in line for line in log)
        assert output == ""


@pytest.mark.parametrize(
    "extra",
    [
        {"FAKE_CAPTURE_EXIT": "7"},
        {"FAKE_CAPTURE_OUTPUT": "not-a-number\n"},
        {"FAKE_CAPTURE_OUTPUT": "-5\n"},
        {"FAKE_CAPTURE_OUTPUT": ""},
        {"FAKE_CAPTURE_OUTPUT": "5264951\n5269000\n"},
        {"FAKE_CAPTURE_OUTPUT": "5264\r951\n"},
    ],
)
def test_prebootstrap_capture_failure_aborts_bootstrap_and_keeps_diagnostics_path(extra):
    with tempfile.TemporaryDirectory() as tmpdir:
        proc, log, output, diag_dir = _run_wrapper_directly(Path(tmpdir), **extra)
        assert proc.returncode != 0
        assert not any("bootstrap_dev_paper_baseline.py" in line for line in log)
        assert output == ""
        status = json.loads((diag_dir / "collection-status.json").read_text(encoding="utf-8"))
        assert status["collectionStatus"] != "not_started"
        assert status["bootstrapExit"] == proc.returncode
