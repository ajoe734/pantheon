"""Isolated regression suite for KBar managed-release script checks in deploy_nonprod_vm.sh."""
from __future__ import annotations

import contextlib
import http.server
import importlib
import io
import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEPLOY_SCRIPT = ROOT / "scripts" / "deploy_nonprod_vm.sh"
REAL_PREFLIGHT = ROOT / "scripts" / "finmind_kbar_1m_preflight.py"
REAL_RUN = ROOT / "scripts" / "finmind_kbar_1m_run.py"

CONNECTOR_ID = "tw-finmind-kbar-1m"
DATASET = "tw_price_1m"
ALLOWED_HOSTS = "api.finmindtrade.com"
TEST_REFRESH_RUN_ID = "90100001"
TEST_REFRESH_NOW = "2026-12-09T08:00:00Z"


class _StubSourceIngestServer:
    """Local HTTP stub recording all requests to SOURCE_INGEST_API_URL."""

    def __init__(self, *, complete_kbar_flow: bool = False) -> None:
        self.requests: list[dict[str, object]] = []
        self.connector_exists = False
        self.schedule_enabled = False
        self.complete_kbar_flow = complete_kbar_flow
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _record(self, method: str) -> dict | None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                parsed = json.loads(raw) if raw.strip() else None
                outer.requests.append({"method": method, "path": self.path, "body": parsed})
                return parsed

            def do_GET(self) -> None:  # noqa: N802
                self._record("GET")
                if self.path == "/readyz":
                    self._send(200, {"status": "ok", "live": True, "dependencies": {}})
                    return
                if not outer.complete_kbar_flow:
                    self._send(404, {"detail": "unexpected_get"})
                    return
                if self.path == f"/api/source-ingest/connectors/{CONNECTOR_ID}":
                    if not outer.connector_exists:
                        self._send(404, {"detail": "not_found"})
                    else:
                        self._send(200, {"connector": {"connector_id": CONNECTOR_ID, "status": "enabled", "metadata": {}}, "state": {}})
                    return
                if self.path == f"/api/source-ingest/connectors/{CONNECTOR_ID}/schedule":
                    self._send(200, {"schedule": {"enabled": outer.schedule_enabled}})
                    return
                self._send(404, {"detail": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                body = self._record("POST") or {}
                if not outer.complete_kbar_flow:
                    self._send(500, {"detail": "unexpected_post"})
                    return
                if self.path == "/api/source-ingest/connectors":
                    outer.connector_exists = True
                    self._send(200, {"status": "created"})
                    return
                if self.path == "/api/source-ingest/active-universe/schedule":
                    self._send(200, {"enqueued": [{"connector_id": CONNECTOR_ID}]})
                    return
                if self.path == "/api/source-ingest/run-scheduled":
                    self._send(200, {"ran": [{"connector_id": CONNECTOR_ID, "status": "completed"}], "failed": []})
                    return
                self._send(404, {"detail": f"unexpected_post:{self.path}:{body}"})

            def do_PUT(self) -> None:  # noqa: N802
                body = self._record("PUT") or {}
                if not outer.complete_kbar_flow:
                    self._send(500, {"detail": "unexpected_put"})
                    return
                if self.path == f"/api/source-ingest/connectors/{CONNECTOR_ID}/schedule":
                    outer.schedule_enabled = bool(body.get("enabled"))
                    self._send(200, {"schedule": {"enabled": outer.schedule_enabled}})
                    return
                if self.path == f"/api/source-ingest/connectors/{CONNECTOR_ID}/lifecycle":
                    self._send(200, {"status": "updated"})
                    return
                self._send(404, {"detail": "unexpected_put"})

            def log_message(self, *args: object) -> None:
                pass

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True

        self._srv = _Server(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self) -> "_StubSourceIngestServer":
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def _install_docker_stub(tmp_path: Path, *, symbols: str = "2330,2317", with_official_readback: bool = False) -> tuple[Path, Path]:
    """Create fast POSIX bash stubs for docker, ssh, and gcloud recording events."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    events_file = tmp_path / "docker-events.jsonl"
    state_file = tmp_path / "docker-state.json"
    state_file.write_text(
        json.dumps(
            {
                "image_id": "sha256:" + "a" * 64,
                "compose_image_id": "a" * 64,
                "container_env": [
                    "PANTHEON_EXTERNAL_EGRESS=deny",
                    "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
                    "PORT=8097",
                ],
                "scheduler_env": [
                    "PANTHEON_TENANT_ID=tenant-dev",
                    "PANTHEON_ENV=dev",
                    "GIT_SHA=abc123",
                    "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=0",
                ],
                "symbols": symbols,
                "controller_token": "stub-controller-token-xyz",
                "with_official_readback": with_official_readback,
            }
        ),
        encoding="utf-8",
    )
    docker_sh = """#!/usr/bin/env bash
set -euo pipefail
EVENTS_FILE=__EVENTS_FILE__
SYMBOLS=__SYMBOLS__
CTRL_TOK=__CTRL_TOK__
WITH_OFFICIAL=__WITH_OFFICIAL__

json_str() {
  local s="${1:-}"
  s="${s//\\\\/\\\\\\\\}"
  s="${s//\\"/\\\\\\"}"
  printf '"%s"' "${s}"
}

record_event() {
  local kind="$1"
  printf '{"event":%s,"targets":%s}\\n' "$(json_str "${kind}")" "$(json_str "${2:-}")" >> "${EVENTS_FILE}"
}

case "${1:-}" in
  compose)
    shift
    while [[ "${1:-}" == "-p" || "${1:-}" == "-f" ]]; do
      shift 2
    done
    sub="${1:-}"
    case "${sub}" in
      run)
        if [[ " $* " == *" runtime-manager "* ]]; then
          record_event resolve_symbols
          printf '%s\\n' "${SYMBOLS}"
        else
          record_event compose_run
        fi
        ;;
      ps)
        if [[ " $* " == *" source-ingest "* ]]; then
          printf 'cid-source-ingest\\n'
        elif [[ " $* " == *" source-ingest-scheduler "* ]]; then
          printf 'cid-scheduler\\n'
        elif [[ " $* " == *" source-ingest-agora-projector "* ]]; then
          printf 'cid-projector\\n'
        fi
        ;;
      images)
        printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\n'
        ;;
      up)
        env_parts=()
        force=false
        [[ " $* " == *" --force-recreate "* ]] && force=true
        for k in PANTHEON_EXTERNAL_EGRESS PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS FINMIND_API_TOKEN SOURCE_INGEST_BOUNDED_CONNECTOR_ID; do
          if [[ -n "${!k+x}" ]]; then
            env_parts+=("$(json_str "${k}"):$(json_str "${!k}")")
          fi
        done
        joined=""
        for p in "${env_parts[@]}"; do
          joined="${joined:+${joined},}${p}"
        done
        printf '{"event":"compose_up","force_recreate":%s,"env":{%s}}\\n' "${force}" "${joined}" >> "${EVENTS_FILE}"
        ;;
      build|rm)
        record_event "compose_${sub}" "$*"
        ;;
      config)
        if [[ " $* " == *" --format "* && " $* " == *" json "* ]]; then
          printf '{"services":{"source-ingest":{"image":"pantheon-source-ingest"}}}\\n'
        fi
        ;;
      *)
        record_event compose_other "$*"
        ;;
    esac
    ;;
  image)
    if [[ "${2:-}" == "inspect" ]]; then
      printf 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\n'
    else
      record_event docker_other
    fi
    ;;
  ps)
    for a in "$@"; do
      if [[ "${a}" == *"name=^"* ]]; then
        f="${a#*name=^}"
        f="${f%\\$}"
        if [[ -n "${f}" ]]; then
          printf 'cid-%s\\n' "${f}"
        fi
        break
      fi
    done
    ;;
  inspect)
    fmt=""
    if [[ "${2:-}" == "--format" && $# -ge 3 ]]; then
      fmt="${3}"
    fi
    target="${@: -1}"
    case "${fmt}" in
      *"{{.Image}}"*)
        printf 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\n'
        ;;
      *"{{.Id}}"*)
        printf 'sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\\n'
        ;;
      *"org.opencontainers.image.revision"*)
        printf 'abc123\\n'
        ;;
      *"Config.Env"*)
        if [[ "${target}" == "cid-scheduler" ]]; then
          printf '["PANTHEON_TENANT_ID=tenant-dev","PANTHEON_ENV=dev","GIT_SHA=abc123","SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=0"]\\n'
        else
          printf '["PANTHEON_EXTERNAL_EGRESS=deny","PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=","PORT=8097"]\\n'
        fi
        ;;
      *"State.Status"*)
        printf 'exited\\n'
        ;;
      *"State.ExitCode"*)
        printf '0\\n'
        ;;
    esac
    ;;
  exec)
    shift
    if [[ "$*" == *" posture apply" ]]; then
      printf '{"event":"posture_apply","cid":%s,"env":%s}\\n' "$(json_str "$2")" "$(cat)" >> "${EVENTS_FILE}"
      exit 0
    fi
    if [[ "$*" == *" posture clear" ]]; then
      printf '{"event":"posture_clear","cid":%s}\\n' "$(json_str "$2")" >> "${EVENTS_FILE}"
      exit "${STUB_POSTURE_CLEAR_RC:-0}"
    fi
    printf '{"event":"docker_exec","cmd":%s}\\n' "$(json_str "$*")" >> "${EVENTS_FILE}"
    if [[ "$*" == *"controller_token"* ]]; then
      printf '%s\\n' "${CTRL_TOK}"
    fi
    ;;
  cp)
    if [[ "${WITH_OFFICIAL}" == "1" ]]; then
      record_event docker_cp
      printf '%s\\n' '{"row1":{"connectorId":"tw-twse-tpex-official-market","ingestRunId":"run-1","sourceId":"src-1","asOf":"2026-12-09T08:00:00Z","freshness":{"sourceTimestamp":"2026-12-09T08:00:00Z","sourceTimeStatus":"valid","status":"fresh","stale":false}}}' > "$3"
    else
      record_event docker_other
    fi
    ;;
  stop|start|rm|restart|kill)
    record_event "docker_${1}" "$*"
    ;;
  *)
    record_event docker_other
    ;;
esac
"""
    docker_sh = (
        docker_sh.replace("__EVENTS_FILE__", repr(str(events_file)))
        .replace("__SYMBOLS__", repr(symbols))
        .replace("__CTRL_TOK__", repr("stub-controller-token-xyz"))
        .replace("__WITH_OFFICIAL__", "1" if with_official_readback else "0")
    )
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(docker_sh, encoding="utf-8")
    docker_bin.chmod(0o755)
    for remote_cmd in ("ssh", "gcloud"):
        stub = bin_dir / remote_cmd
        stub.write_text(
            "#!/usr/bin/env bash\n"
            f'printf \'{{"event":"unexpected_remote_cmd","cmd":{json.dumps(remote_cmd)}}}\\n\' >> {str(events_file)!r}\n'
            "exit 99\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
    return bin_dir, events_file


def _prepare_managed_dir(
    tmp_path: Path,
    *,
    include_preflight: bool = True,
    include_run: bool = True,
    preflight_body: str | None = None,
    run_body: str | None = None,
) -> Path:
    managed = tmp_path / "managed" / "dev-root"
    managed.mkdir(parents=True, exist_ok=True)
    (managed / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (managed / "services").symlink_to(ROOT / "services")
    scripts_dir = managed / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    if include_preflight:
        text = preflight_body if preflight_body is not None else REAL_PREFLIGHT.read_text(encoding="utf-8")
        (scripts_dir / "finmind_kbar_1m_preflight.py").write_text(text, encoding="utf-8")
    if include_run:
        text = run_body if run_body is not None else REAL_RUN.read_text(encoding="utf-8")
        (scripts_dir / "finmind_kbar_1m_run.py").write_text(text, encoding="utf-8")
    return managed


def _strict_json_loads(raw: str) -> dict:
    def _reject(token: str) -> None:
        raise ValueError(f"non-finite JSON constant {token}")

    data = json.loads(raw, parse_constant=_reject)
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return data


def _run_refresh_entrypoint(
    tmp_path: Path,
    managed_dir: Path,
    port: int,
    bin_dir: Path,
    *,
    non_blocking: bool = True,
    bounded_runtime_run: bool = False,
    connector_id: str = CONNECTOR_ID,
    allowed_hosts: str = ALLOWED_HOSTS,
    dataset: str = DATASET,
    extra_env: dict[str, str] | None = None,
    script_path: Path = DEPLOY_SCRIPT,
) -> tuple[subprocess.CompletedProcess[str], dict | None]:
    out_file = tmp_path / "outcome.json"
    out_file.unlink(missing_ok=True)
    state_root = tmp_path / "bounded-runtime-state"
    state_root.mkdir(parents=True, exist_ok=True)
    proc_root = tmp_path / "proc"
    proc_root.mkdir(parents=True, exist_ok=True)
    steady_tmp = tmp_path / "steady-tmp"
    steady_tmp.mkdir(parents=True, exist_ok=True)
    run_tmp = tmp_path / "tmp"
    run_tmp.mkdir(parents=True, exist_ok=True)
    env = {
        k: os.environ[k]
        for k in ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ")
        if k in os.environ
    }
    env.update({
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "DEV_DEPLOY_SSH_HOST": "",
        "PANTHEON_REMOTE_DIR": str(managed_dir),
        "SOURCE_INGEST_API_URL": f"http://127.0.0.1:{port}",
        "FINMIND_API_TOKEN": "finmind-secret-token-9999",
        "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS": "30",
        "BOUNDED_RUNTIME_STATE_ROOT": str(state_root),
        "STEADY_CHECK_PROC_ROOT": str(proc_root),
        "STEADY_CHECK_TMP_DIR": str(steady_tmp),
        "TMPDIR": str(run_tmp),
        "PANTHEON_BOUNDED_REFRESH_RESTORE_LOG": str(tmp_path / "restore.log"),
        "PANTHEON_REFRESH_RUN_ID": TEST_REFRESH_RUN_ID,
        "PANTHEON_REFRESH_NOW": TEST_REFRESH_NOW,
        "PANTHEON_REFRESH_PREFLIGHT_NOW": TEST_REFRESH_NOW,
    })
    if extra_env:
        env.update(extra_env)

    cmd = ["bash", str(script_path), "--refresh-only"]
    if non_blocking:
        cmd.append("--non-blocking")
    if bounded_runtime_run:
        cmd.extend(["--bounded-runtime-run", "--run-hosts", allowed_hosts, "--run-max-records", "500", "--run-finmind"])
    cmd.extend([
        "--connector-id", connector_id,
        "--allowed-hosts", allowed_hosts,
        "--dataset", dataset,
        "--output", str(out_file),
    ])
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, cwd=str(ROOT))
    outcome = _strict_json_loads(out_file.read_text(encoding="utf-8")) if out_file.exists() else None
    return proc, outcome


def _events(events_file: Path) -> list[dict]:
    if not events_file.exists():
        return []
    return [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def _posture_events(events: list[dict]) -> list[dict]:
    """The bounded posture applies and clears, in order. The serving source-ingest is never stopped or recreated."""
    assert [e for e in events if e["event"] == "compose_up"] == []
    for event in events:
        if event["event"] in ("docker_stop", "docker_rm", "docker_restart", "docker_kill", "compose_rm", "compose_other"):
            assert not {"source-ingest", "cid-source-ingest"} & set(event["targets"].split()), event
    found = [e for e in events if e["event"] in ("posture_apply", "posture_clear")]
    names = [e["event"] for e in found]
    assert names == (["posture_apply", "posture_clear"] * len(names))[: len(names)]
    assert all(e["cid"] == "cid-source-ingest" for e in found)
    for applied in found[::2]:
        assert applied["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
        assert applied["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == ALLOWED_HOSTS
        assert applied["env"]["FINMIND_API_TOKEN"] == "finmind-secret-token-9999"
    return found


_GUARDED_EXEC_FN_CACHE: str | None = None


def _extract_guarded_exec_fn() -> str:
    global _GUARDED_EXEC_FN_CACHE
    if _GUARDED_EXEC_FN_CACHE is not None:
        return _GUARDED_EXEC_FN_CACHE
    text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    start_marker = "_finmind_kbar_1m_guarded_exec() {"
    end_marker = "\nKBAR_GUARD_PY\n}"
    start_idx = text.find(start_marker)
    assert start_idx != -1, f"missing {start_marker!r} in {DEPLOY_SCRIPT}"
    end_idx = text.find(end_marker, start_idx)
    assert end_idx != -1, f"missing {end_marker!r} after {start_marker!r} in {DEPLOY_SCRIPT}"
    _GUARDED_EXEC_FN_CACHE = text[start_idx : end_idx + len(end_marker)]
    return _GUARDED_EXEC_FN_CACHE


def _run_guarded_exec(
    tmp_path: Path,
    managed_dir: Path,
    *,
    mode: str,
    port: int | None = None,
    bin_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict, str, bytes]:
    run_tmp = tmp_path / "guard-tmp"
    run_tmp.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / f"guard-{mode}.log"
    log_file.unlink(missing_ok=True)
    env = {
        k: os.environ[k]
        for k in ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ")
        if k in os.environ
    }
    path_val = os.environ.get("PATH", "/usr/bin:/bin")
    if bin_dir is not None:
        path_val = f"{bin_dir}:{path_val}"
    env.update({
        "PATH": path_val,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "DEV_DEPLOY_SSH_HOST": "",
        "FINMIND_API_TOKEN": "finmind-secret-token-9999",
        "SOURCE_INGEST_CONTROLLER_TOKEN": "stub-controller-token-xyz",
        "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS": "30",
        "KBAR_SESSION_DATE": "2026-12-09",
        "PANTHEON_REFRESH_NOW": TEST_REFRESH_NOW,
        "PANTHEON_REFRESH_PREFLIGHT_NOW": TEST_REFRESH_NOW,
        "TMPDIR": str(run_tmp),
        "BOUNDED_REFRESH_CAPTURED_LOG_FILE": str(log_file),
    })
    if port is not None:
        env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    if extra_env:
        env.update(extra_env)
    script = _extract_guarded_exec_fn() + '\n_finmind_kbar_1m_guarded_exec "$1" "$2"\n'
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script, "_", mode, str(managed_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"_finmind_kbar_1m_guarded_exec failed ({proc.returncode}): {proc.stderr}"
    parsed = _strict_json_loads(proc.stdout)
    log_bytes = log_file.read_bytes() if log_file.exists() else b""
    log_text = log_bytes.decode("utf-8")
    return proc, parsed, log_text, log_bytes


@pytest.mark.parametrize(
    ("include_preflight", "include_run", "expected_missing"),
    [
        (False, True, ["scripts/finmind_kbar_1m_preflight.py"]),
        (True, False, ["scripts/finmind_kbar_1m_run.py"]),
        (False, False, ["scripts/finmind_kbar_1m_preflight.py", "scripts/finmind_kbar_1m_run.py"]),
    ],
)
@pytest.mark.parametrize("bounded_runtime_run", [False, True])
def test_missing_kbar_scripts_produce_explicit_skipped_receipt_without_mutation(
    tmp_path: Path,
    include_preflight: bool,
    include_run: bool,
    expected_missing: list[str],
    bounded_runtime_run: bool,
) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=include_preflight, include_run=include_run)
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir,
            non_blocking=True, bounded_runtime_run=bounded_runtime_run,
            extra_env={"PANTHEON_REFRESH_CALL_ID": "48529129855-call"},
        )
    assert proc.returncode == 0, proc.stderr
    assert outcome is not None
    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "managed_release_missing_kbar_scripts"
    assert outcome["missing_scripts"] == expected_missing
    assert outcome["managed_dir"] == str(managed)
    assert outcome["connector_id"] == CONNECTOR_ID
    assert outcome["dataset"] == DATASET
    assert outcome["requests_made"] == 0
    assert outcome["call_id"] == "48529129855-call"
    for missing_rel in expected_missing:
        assert missing_rel in outcome["detail"]
    assert "KBar preflight execution failed: " not in outcome["reason"]
    # Zero provider or source-ingest API writes/runs beyond /readyz.
    assert [r["path"] for r in srv.requests] == ["/readyz"]
    # Zero container mutations (no stop, compose_up, docker_rm, or docker_exec).
    mutating = [e for e in _events(events_file) if e["event"] not in ("resolve_symbols",)]
    assert mutating == []


def test_missing_run_script_detected_by_run_session_directly_is_skipped(tmp_path: Path) -> None:
    """Defense-in-depth: if preflight is skipped and only run script is missing, run session still skips cleanly."""
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=False)
    bin_dir, _ = _install_docker_stub(tmp_path)
    patched_deploy = tmp_path / "deploy_patched.sh"
    content = DEPLOY_SCRIPT.read_text(encoding="utf-8").replace(
        'preflight_output="$(check_finmind_kbar_1m_preflight)"',
        'preflight_output=\'{"status":"proceed","session_date":"2026-12-09"}\'',
    )
    patched_deploy.write_text(content, encoding="utf-8")
    with _StubSourceIngestServer() as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir,
            non_blocking=True, script_path=patched_deploy,
        )
    assert proc.returncode == 0, proc.stderr
    assert outcome is not None
    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "managed_release_missing_kbar_scripts"
    assert outcome["missing_scripts"] == ["scripts/finmind_kbar_1m_run.py"]
    assert outcome["requests_made"] == 0
    assert {r["path"] for r in srv.requests} == {"/readyz"}


@pytest.mark.parametrize("target_name", ["finmind_kbar_1m_preflight.py", "finmind_kbar_1m_run.py"])
@pytest.mark.parametrize("kind", ["broken_symlink", "directory", "unreadable"])
def test_unusable_kbar_scripts_fail_closed_not_skipped(tmp_path: Path, target_name: str, kind: str) -> None:
    if kind == "unreadable" and os.geteuid() == 0:
        pytest.skip("root ignores 000 read-permission checks")
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True)
    target = managed / "scripts" / target_name
    target.unlink()
    if kind == "broken_symlink":
        target.symlink_to(managed / "scripts" / "does-not-exist.py")
    elif kind == "directory":
        target.mkdir()
    else:
        target.write_text("print('{}')\n", encoding="utf-8")
        target.chmod(0o000)

    bin_dir, events_file = _install_docker_stub(tmp_path)
    # Run blocking on preflight target and non-blocking on run target (dual-mode covered in permission tests).
    results: list[tuple[bool, subprocess.CompletedProcess[str], dict | None]] = []
    try:
        with _StubSourceIngestServer() as srv:
            non_blocking = target_name != "finmind_kbar_1m_preflight.py"
            proc, outcome = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=non_blocking)
            results.append((non_blocking, proc, outcome))
    finally:
        if kind == "unreadable" and target.exists():
            target.chmod(0o644)

    for non_blocking, proc, outcome in results:
        assert proc.returncode == 0 if non_blocking else proc.returncode != 0
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_script_unusable"
        assert outcome["reason"] != "managed_release_missing_kbar_scripts"
        assert target_name in outcome["reason"]
        assert target_name in outcome["detail"]
    assert [r["path"] for r in srv.requests] == ["/readyz"] * len(results)
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    ("preflight_body", "expected_error_code", "expected_snippet"),
    [
        (
            "import os, sys\nsys.stderr.write('Bearer secret-jwt-abc FINMIND_API_TOKEN=' + os.environ['FINMIND_API_TOKEN'] + '\\n')\nsys.stderr.write('boom_preflight_crash\\n')\nraise SystemExit(2)\n",
            "kbar_preflight_execution_failed",
            "boom_preflight_crash",
        ),
        (
            "import json, sys\nprint(json.dumps({'status': 'skipped', 'reason': 'weekend'}))\nraise SystemExit(1)\n",
            "kbar_preflight_execution_failed",
            "rc=1",
        ),
        ("pass\n", "kbar_preflight_invalid_output", "empty stdout"),
        ("print('not-json')\n", "kbar_preflight_invalid_output", "invalid JSON"),
        ("print('[]')\n", "kbar_preflight_invalid_output", "expected JSON object"),
        ("print('{\"status\": \"bogus\"}')\n", "kbar_preflight_invalid_output", "invalid status"),
        ("print('{\"status\": \"proceed\"}')\n", "kbar_preflight_invalid_output", "invalid session_date"),
        ("print('{\"status\": \"skipped\"}')\n", "kbar_preflight_invalid_output", "missing reason"),
    ],
)
def test_preflight_execution_errors_and_invalid_output_remain_failed_and_redact_secrets(
    tmp_path: Path,
    preflight_body: str,
    expected_error_code: str,
    expected_snippet: str,
) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body)
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "error"
    assert payload["error_code"] == expected_error_code
    assert expected_snippet in payload["detail"]
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped


def test_preflight_execution_errors_formal_entrypoint_blocking_and_non_blocking(
    tmp_path: Path,
) -> None:
    preflight_body = (
        "import os, sys\n"
        "sys.stderr.write('Bearer secret-jwt-abc FINMIND_API_TOKEN=' + os.environ['FINMIND_API_TOKEN'] + '\\n')\n"
        "sys.stderr.write('boom_preflight_crash\\n')\n"
        "raise SystemExit(2)\n"
    )
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body)
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["detail"].strip() != ""
        assert "finmind-secret-token-9999" not in json.dumps(outcome)
        assert "secret-jwt-abc" not in json.dumps(outcome)
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    ("run_body", "expected_reason", "expected_snippet"),
    [
        (
            "import os, sys\nsys.stderr.write('Bearer tok ' + os.environ['SOURCE_INGEST_CONTROLLER_TOKEN'] + ' ' + os.environ['FINMIND_API_TOKEN'] + '\\n')\nsys.stderr.write('run_boom_exit_3\\n')\nraise SystemExit(3)\n",
            "kbar_1m_run_failed_rc_3",
            "run_boom_exit_3",
        ),
        (
            "import json, sys\nprint(json.dumps({'status': 'completed', 'reason': 'refreshed'}))\nraise SystemExit(1)\n",
            "kbar_1m_run_failed_rc_1",
            "rc=1",
        ),
        ("pass\n", "kbar_1m_run_invalid_receipt", "empty stdout"),
        ("print('not-json')\n", "kbar_1m_run_invalid_receipt", "invalid JSON"),
        ("print('[]')\n", "kbar_1m_run_invalid_receipt", "expected JSON object"),
        ("print('{\"status\": \"bogus\"}')\n", "kbar_1m_run_invalid_receipt", "invalid status"),
        ("print('{\"status\": \"completed\"}')\n", "kbar_1m_run_invalid_receipt", "missing reason"),
    ],
)
def test_run_script_failures_and_invalid_receipts_stay_failed_and_restore_steady(
    tmp_path: Path,
    run_body: str,
    expected_reason: str,
    expected_snippet: str,
) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, run_body=run_body)
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == expected_reason
    assert "requests_made" not in payload
    assert expected_snippet in payload["detail"]
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped


def test_run_script_failures_formal_entrypoint_restores_steady(
    tmp_path: Path,
) -> None:
    run_body = (
        "import os, sys\n"
        "sys.stderr.write('Bearer tok ' + os.environ['SOURCE_INGEST_CONTROLLER_TOKEN'] + ' ' + os.environ['FINMIND_API_TOKEN'] + '\\n')\n"
        "sys.stderr.write('run_boom_exit_3\\n')\n"
        "raise SystemExit(3)\n"
    )
    expected_reason = "kbar_1m_run_failed_rc_3"
    expected_snippet = "run_boom_exit_3"
    preflight_ok = (
        'import json\n'
        f'print(json.dumps({{"status": "proceed", "session_date": "2026-12-09", '
        f'"connector_id": {CONNECTOR_ID!r}, "dataset": {DATASET!r}}}))\n'
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == expected_reason
        assert "requests_made" not in outcome
        assert expected_snippet in outcome["detail"]
        assert "finmind-secret-token-9999" not in json.dumps(outcome)
        assert "stub-controller-token-xyz" not in json.dumps(outcome)
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 4
    assert posture_events[0]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert posture_events[1]["event"] == "posture_clear"
    assert posture_events[3]["event"] == "posture_clear"


@pytest.mark.parametrize(
    ("preflight_now", "expected_reason"),
    [
        ("2026-12-09T07:49:00Z", "not_yet_published_before_1550_taipei"),
        ("2026-12-09T11:05:00Z", "broker_window_imminent"),
    ],
)
def test_complete_managed_version_respects_real_preflight_skip_windows(
    tmp_path: Path, preflight_now: str, expected_reason: str
) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True)
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir,
            non_blocking=True,
            extra_env={"PANTHEON_REFRESH_PREFLIGHT_NOW": preflight_now},
        )
    assert proc.returncode == 0, proc.stderr
    assert outcome is not None
    assert outcome["status"] == "skipped"
    assert outcome["reason"] == expected_reason
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []
    assert [r["path"] for r in srv.requests] == ["/readyz"]


def test_complete_managed_version_executes_real_kbar_preflight_and_run_end_to_end(tmp_path: Path) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True)
    bin_dir, events_file = _install_docker_stub(tmp_path, symbols="2330,2317")
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir,
            non_blocking=True,
            extra_env={"PANTHEON_REFRESH_PREFLIGHT_NOW": "2026-12-09T08:00:00Z"},
        )
        schedule_disabled_on_exit = not srv.schedule_enabled
    assert proc.returncode == 0, proc.stderr
    assert outcome is not None
    assert outcome["status"] == "completed"
    assert outcome["reason"] == "refreshed"
    assert outcome["session_date"] == "2026-12-09"
    assert outcome["symbols"] == 2
    assert outcome["ran"] == 1
    assert schedule_disabled_on_exit
    paths = [r["path"] for r in srv.requests]
    assert "/api/source-ingest/active-universe/schedule" in paths
    assert "/api/source-ingest/run-scheduled" in paths
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 2
    assert posture_events[0]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert posture_events[0]["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == ALLOWED_HOSTS
    assert posture_events[0]["env"]["FINMIND_API_TOKEN"] == "finmind-secret-token-9999"
    assert posture_events[1]["event"] == "posture_clear"


def test_failed_posture_clear_force_recreates_source_ingest_back_to_egress_deny(tmp_path: Path) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True)
    bin_dir, events_file = _install_docker_stub(tmp_path, symbols="2330,2317")
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc, _ = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir,
            non_blocking=True, extra_env={"STUB_POSTURE_CLEAR_RC": "1"},
        )
    assert proc.returncode == 0, proc.stderr
    events = _events(events_file)
    names = [e["event"] for e in events]
    recreated = [e for e in events if e["event"] == "compose_up"]
    assert len(recreated) == 1 and recreated[0]["force_recreate"] is True
    assert names.index("posture_clear") < names.index("compose_up")
    assert recreated[0]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert recreated[0]["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == ""


def test_missing_credential_still_skips_before_preflight_even_when_scripts_absent(tmp_path: Path) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=False, include_run=False)
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir,
            non_blocking=True,
            extra_env={"FINMIND_API_TOKEN": ""},
        )
    assert proc.returncode == 0, proc.stderr
    assert outcome is not None
    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "missing_credential"
    assert srv.requests == []
    assert _events(events_file) == []


def test_unrelated_connector_works_when_kbar_scripts_are_absent(tmp_path: Path) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=False, include_run=False)
    bin_dir, _ = _install_docker_stub(tmp_path, with_official_readback=True)
    patched_deploy = tmp_path / "deploy_official.sh"
    content = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    content = content.replace(
        '  preflight_output="$(check_taiwan_refresh_preflight "${force}")"',
        '  preflight_output=\'{"status": "proceed"}\'',
    ).replace(
        '  verify_bounded_source_refresh_readback "${refresh_started_at}" || refresh_rc=$?\n',
        "",
    )
    patched_deploy.write_text(content, encoding="utf-8")
    with _StubSourceIngestServer() as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir,
            non_blocking=False,
            connector_id="tw-twse-tpex-official-market",
            allowed_hosts="openapi.twse.com.tw,www.tpex.org.tw",
            dataset="tw_price_daily",
            script_path=patched_deploy,
        )
    assert proc.returncode == 0, proc.stderr
    assert outcome is not None
    assert outcome["status"] == "completed"
    assert outcome["connector_id"] == "tw-twse-tpex-official-market"


def test_scripts_dir_permission_denied_fails_closed_not_skipped(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory 0600 permission checks")
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True)
    scripts_dir = managed / "scripts"
    bin_dir, events_file = _install_docker_stub(tmp_path)
    scripts_dir.chmod(0o600)
    try:
        with _StubSourceIngestServer() as srv:
            proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
            proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)
    finally:
        scripts_dir.chmod(0o755)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_script_unusable"
        assert outcome["reason"] != "managed_release_missing_kbar_scripts"
        assert "EACCES" in outcome["detail"]
        assert "EACCES" in outcome["log"]
    assert [r["path"] for r in srv.requests] == ["/readyz", "/readyz"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


def test_scripts_dir_permission_lost_after_preflight_fails_in_run_and_restores_steady(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory 0600 permission checks")
    preflight_lock_dir = (
        "import json, os\n"
        "os.chmod(os.path.join(os.getcwd(), 'scripts'), 0o600)\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_lock_dir
    )
    scripts_dir = managed / "scripts"
    bin_dir, events_file = _install_docker_stub(tmp_path)
    try:
        with _StubSourceIngestServer() as srv:
            proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
            scripts_dir.chmod(0o755)
            proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)
    finally:
        scripts_dir.chmod(0o755)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "kbar_script_unusable"
        assert outcome["error_code"] == "kbar_script_unusable"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert "EACCES" in outcome["detail"]
        assert "EACCES" in outcome["log"]
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 4
    assert posture_events[1]["event"] == "posture_clear"
    assert posture_events[3]["event"] == "posture_clear"


def test_scripts_dir_not_a_directory_fails_closed_with_enotdir(tmp_path: Path) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True)
    scripts_dir = managed / "scripts"
    shutil.rmtree(scripts_dir)
    scripts_dir.write_text("not-a-dir\n", encoding="utf-8")
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode != 0
    assert out_blk is not None
    assert out_blk["status"] == "failed"
    assert out_blk["error_code"] == "kbar_script_unusable"
    assert out_blk["reason"] != "managed_release_missing_kbar_scripts"
    assert "ENOTDIR" in out_blk["detail"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    "receipt_payload",
    [
        {"status": "completed", "reason": "refreshed", "connector_id": "other", "dataset": "other"},
        {"status": "completed", "reason": "refreshed", "connector_id": "other", "dataset": DATASET},
        {"status": "completed", "reason": "refreshed", "connector_id": CONNECTOR_ID, "dataset": "other"},
        {"status": "completed", "reason": "refreshed"},
        {"status": "skipped", "reason": "weekend", "connector_id": "other", "dataset": "other"},
    ],
)
def test_run_script_identity_mismatch_is_rejected_without_run_scheduled(
    tmp_path: Path,
    receipt_payload: dict[str, str],
) -> None:
    run_body = f"import json\nprint(json.dumps({receipt_payload!r}))\n"
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, run_body=run_body)
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == "kbar_1m_run_invalid_receipt"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert "invalid identity" in payload["detail"]
    assert log_text.strip() != ""


def test_run_script_identity_mismatch_formal_entrypoint_restores_steady(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = "import json\nprint(json.dumps({'status': 'completed', 'reason': 'refreshed', 'connector_id': 'other', 'dataset': 'other'}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 1
    assert out_blk is not None
    assert out_blk["status"] == "failed"
    assert out_blk["reason"] == "kbar_1m_run_invalid_receipt"
    assert out_blk["connector_id"] == CONNECTOR_ID
    assert out_blk["dataset"] == DATASET
    assert "invalid identity" in out_blk["detail"]
    assert out_blk["log"].strip() != ""
    assert "/api/source-ingest/run-scheduled" not in [r["path"] for r in srv.requests]
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"


@pytest.mark.parametrize(
    "preflight_payload",
    [
        {"status": "proceed", "session_date": "2026-12-09", "connector_id": "other", "dataset": "other"},
        {"status": "proceed", "session_date": "2026-12-09", "connector_id": CONNECTOR_ID, "dataset": "other"},
        {"status": "skipped", "reason": "weekend", "connector_id": "other", "dataset": DATASET},
        {"status": "proceed", "session_date": "2026-12-09"},
    ],
)
def test_preflight_identity_mismatch_is_rejected_without_mutation(
    tmp_path: Path,
    preflight_payload: dict[str, str],
) -> None:
    preflight_body = f"import json\nprint(json.dumps({preflight_payload!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "error"
    assert payload["error_code"] == "kbar_preflight_invalid_output"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert "invalid identity" in payload["detail"]
    assert log_text.strip() != ""


def test_preflight_identity_mismatch_formal_entrypoint_without_mutation(tmp_path: Path) -> None:
    preflight_body = "import json\nprint(json.dumps({'status': 'proceed', 'session_date': '2026-12-09', 'connector_id': 'other', 'dataset': 'other'}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)

    assert proc_nb.returncode == 0
    assert out_nb is not None
    assert out_nb["status"] == "failed"
    assert out_nb["error_code"] == "kbar_preflight_invalid_output"
    assert out_nb["connector_id"] == CONNECTOR_ID
    assert out_nb["dataset"] == DATASET
    assert "invalid identity" in out_nb["detail"]
    assert out_nb["log"].strip() != ""
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    ("preflight_body", "expected_error_code"),
    [
        ("import sys\nsys.stdout.buffer.write(b'\\xff')\n", "kbar_preflight_invalid_output"),
        (
            "import os, sys\n"
            "sys.stdout.buffer.write(b'Bearer secret-jwt-abc FINMIND_API_TOKEN=' + os.environ['FINMIND_API_TOKEN'].encode() + b'\\xff')\n",
            "kbar_preflight_invalid_output",
        ),
        (
            "import os, sys\n"
            "sys.stderr.buffer.write(b'Bearer secret-jwt-abc FINMIND_API_TOKEN=' + os.environ['FINMIND_API_TOKEN'].encode() + b'\\xff')\n"
            "sys.stdout.buffer.write(b'\\xff')\n"
            "raise SystemExit(2)\n",
            "kbar_preflight_execution_failed",
        ),
    ],
)
def test_preflight_non_utf8_bytes_fail_with_diagnostic_reason_and_redact_secrets(
    tmp_path: Path,
    preflight_body: str,
    expected_error_code: str,
) -> None:
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "error"
    assert payload["error_code"] == expected_error_code
    assert "no_output" not in payload["reason"]
    assert "not valid UTF-8" in payload["detail"]
    assert "not valid UTF-8" in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped


def test_preflight_non_utf8_bytes_formal_entrypoint_redacts_secrets(tmp_path: Path) -> None:
    preflight_body = (
        "import os, sys\n"
        "sys.stderr.buffer.write(b'Bearer secret-jwt-abc FINMIND_API_TOKEN=' + os.environ['FINMIND_API_TOKEN'].encode() + b'\\xff')\n"
        "sys.stdout.buffer.write(b'\\xff')\n"
        "raise SystemExit(2)\n"
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode != 0
    assert out_blk is not None
    assert out_blk["status"] == "failed"
    assert out_blk["error_code"] == "kbar_preflight_execution_failed"
    assert "no_output" not in out_blk["reason"]
    assert "not valid UTF-8" in out_blk["detail"]
    assert "not valid UTF-8" in out_blk["log"]
    assert out_blk["log"].strip() != ""
    dumped = json.dumps(out_blk)
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    ("run_body", "expected_reason"),
    [
        ("import sys\nsys.stdout.buffer.write(b'\\xff')\n", "kbar_1m_run_invalid_receipt"),
        (
            "import os, sys\n"
            "msg = ('Bearer tok ' + os.environ['SOURCE_INGEST_CONTROLLER_TOKEN'] + ' ' + os.environ['FINMIND_API_TOKEN']).encode() + b'\\xff'\n"
            "sys.stderr.buffer.write(msg)\n"
            "sys.stdout.buffer.write(b'\\xff')\n"
            "raise SystemExit(3)\n",
            "kbar_1m_run_failed_rc_3",
        ),
    ],
)
def test_run_non_utf8_bytes_fail_with_diagnostic_reason_and_restore_steady(
    tmp_path: Path,
    run_body: str,
    expected_reason: str,
) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, run_body=run_body)
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == expected_reason
    assert "not valid UTF-8" in payload["detail"]
    assert "not valid UTF-8" in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped


def test_run_non_utf8_bytes_formal_entrypoint_restores_steady(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = (
        "import os, sys\n"
        "msg = ('Bearer tok ' + os.environ['SOURCE_INGEST_CONTROLLER_TOKEN'] + ' ' + os.environ['FINMIND_API_TOKEN']).encode() + b'\\xff'\n"
        "sys.stderr.buffer.write(msg)\n"
        "sys.stdout.buffer.write(b'\\xff')\n"
        "raise SystemExit(3)\n"
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)

    assert proc_nb.returncode == 0
    assert out_nb is not None
    assert out_nb["status"] == "failed"
    assert out_nb["reason"] == "kbar_1m_run_failed_rc_3"
    assert "not valid UTF-8" in out_nb["detail"]
    assert "not valid UTF-8" in out_nb["log"]
    assert out_nb["log"].strip() != ""
    dumped = json.dumps(out_nb)
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"


@pytest.mark.parametrize(
    ("receipt_patch", "expected_snippet"),
    [
        ({"intraday_status": "failed"}, "contradictory intraday_status"),
        ({"intraday_status": "error"}, "contradictory intraday_status"),
        ({"error": "HTTP 402", "error_code": "provider_402_quota_stop"}, "contradictory error"),
        ({"error_code": "provider_402_quota_stop"}, "contradictory error_code"),
        ({"session_date": "2026-12-08"}, "does not match preflight"),
        ({"session_date": "bad-date"}, "invalid completed session_date"),
        ({"ran": 0}, "invalid completed count"),
        ({"symbols": 0}, "invalid completed count"),
        ({"enqueued": 0}, "invalid completed count"),
        ({"ran": True}, "invalid completed count"),
    ],
)
def test_run_completed_receipt_semantic_contradictions_and_bad_counts_fail_closed(
    tmp_path: Path,
    receipt_patch: dict[str, object],
    expected_snippet: str,
) -> None:
    receipt = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "completed",
        "reason": "refreshed",
        "session_date": "2026-12-09",
        "symbols": 2,
        "enqueued": 1,
        "ran": 1,
        **receipt_patch,
    }
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, run_body=run_body)
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == "kbar_1m_run_invalid_receipt"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert expected_snippet in payload["detail"]
    if receipt_patch == {"ran": 0}:
        assert "ran=0" in payload["detail"]
    elif receipt_patch == {"symbols": 0}:
        assert "symbols=0" in payload["detail"]
    elif receipt_patch == {"enqueued": 0}:
        assert "enqueued=0" in payload["detail"]
    assert log_text.strip() != ""


def test_run_completed_receipt_contradiction_formal_entrypoint_restores_steady(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    receipt = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "completed",
        "reason": "refreshed",
        "session_date": "2026-12-09",
        "symbols": 2,
        "enqueued": 1,
        "ran": 0,
    }
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 1
    assert out_blk is not None
    assert out_blk["status"] == "failed"
    assert out_blk["reason"] == "kbar_1m_run_invalid_receipt"
    assert out_blk["connector_id"] == CONNECTOR_ID
    assert out_blk["dataset"] == DATASET
    assert "invalid completed count" in out_blk["detail"]
    assert "ran=0" in out_blk["detail"]
    assert out_blk["log"].strip() != ""
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"


@pytest.mark.parametrize(
    "preflight_raw",
    [
        json.dumps({"status": "skipped", "reason": "weekend", "connector_id": CONNECTOR_ID, "dataset": DATASET, "requests_made": float("nan")}),
        json.dumps({"status": "proceed", "session_date": "2026-12-09", "connector_id": CONNECTOR_ID, "dataset": DATASET, "requests_made": float("inf")}),
    ],
)
def test_non_finite_json_values_rejected_on_preflight(tmp_path: Path, preflight_raw: str) -> None:
    preflight_body = f"print({preflight_raw!r})\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "error"
    assert payload["error_code"] == "kbar_preflight_invalid_output"
    assert "non-finite" in payload["detail"]
    assert "non-finite" in log_text


def test_non_finite_json_values_rejected_on_preflight_formal_entrypoint(tmp_path: Path) -> None:
    preflight_raw = json.dumps({"status": "proceed", "session_date": "2026-12-09", "connector_id": CONNECTOR_ID, "dataset": DATASET, "requests_made": float("inf")})
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=f"print({preflight_raw!r})\n"
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode != 0
    assert out_blk is not None
    assert out_blk["status"] == "failed"
    assert out_blk["error_code"] == "kbar_preflight_invalid_output"
    assert "non-finite" in out_blk["detail"]
    assert "non-finite" in out_blk["log"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    "run_raw",
    [
        json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": 1, "ran": float("nan")}),
        json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": float("-inf"), "ran": 1}),
    ],
)
def test_non_finite_json_values_rejected_on_run(tmp_path: Path, run_raw: str) -> None:
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, run_body=f"print({run_raw!r})\n"
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == "kbar_1m_run_invalid_receipt"
    assert "non-finite" in payload["detail"]
    assert "non-finite" in log_text


def test_non_finite_json_values_rejected_on_run_formal_entrypoint(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_raw = json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": 1, "ran": float("nan")})
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=f"print({run_raw!r})\n"
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 1
    assert out_blk is not None
    assert out_blk["status"] == "failed"
    assert out_blk["reason"] == "kbar_1m_run_invalid_receipt"
    assert "non-finite" in out_blk["detail"]
    assert "non-finite" in out_blk["log"]
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"


@pytest.mark.parametrize(
    ("preflight_body", "expected_error_code", "expected_snippet", "non_blocking"),
    [
        (
            "import json\nprint(json.dumps({'status': 'x' * 135000}))\n",
            "kbar_preflight_invalid_output",
            "invalid status",
            False,
        ),
        (
            "import json, os\n"
            "print(json.dumps({"
            f"'status': 'error', 'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}, "
            "'reason': 'Bearer secret-jwt-abc ' + 'x' * 135000, "
            "'detail': 'FINMIND_API_TOKEN=' + os.environ['FINMIND_API_TOKEN'] + ' ' + 'y' * 135000"
            "}))\n",
            None,
            "FINMIND_API_TOKEN=[REDACTED]",
            True,
        ),
    ],
)
def test_oversized_preflight_outputs_stay_bounded_redacted_and_write_outcome(
    tmp_path: Path,
    preflight_body: str,
    expected_error_code: str | None,
    expected_snippet: str,
    non_blocking: bool,
) -> None:
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc, outcome = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=non_blocking)

    assert proc.returncode == (0 if non_blocking else 1)
    assert outcome is not None
    assert outcome["status"] == "failed"
    if expected_error_code is not None:
        assert outcome["error_code"] == expected_error_code
    assert expected_snippet in outcome["detail"]
    assert len(outcome["reason"]) <= 2048
    assert len(outcome["detail"]) <= 512
    assert 0 < len(outcome["log"]) <= 4096
    dumped = json.dumps(outcome)
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    ("run_body", "expected_reason", "expected_snippet", "non_blocking"),
    [
        (
            "import json\nprint(json.dumps({'status': 'x' * 135000}))\n",
            "kbar_1m_run_invalid_receipt",
            "invalid status",
            True,
        ),
        (
            "import json, os\n"
            "print(json.dumps({"
            f"'status': 'failed', 'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}, "
            "'reason': 'Bearer tok ' + 'x' * 135000, "
            "'detail': os.environ['SOURCE_INGEST_CONTROLLER_TOKEN'] + ' ' + 'y' * 135000"
            "}))\n",
            "Bearer [REDACTED]",
            "[REDACTED]",
            False,
        ),
    ],
)
def test_oversized_run_outputs_stay_bounded_redacted_and_write_outcome(
    tmp_path: Path,
    run_body: str,
    expected_reason: str,
    expected_snippet: str,
    non_blocking: bool,
) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc, outcome = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=non_blocking)

    assert proc.returncode == (0 if non_blocking else 1)
    assert outcome is not None
    assert outcome["status"] == "failed"
    assert expected_reason in outcome["reason"]
    assert expected_snippet in outcome["detail"]
    assert len(outcome["reason"]) <= 240
    assert len(outcome["detail"]) <= 512
    assert 0 < len(outcome["log"]) <= 4096
    dumped = json.dumps(outcome)
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"


@pytest.mark.parametrize(
    ("preflight_payload", "expected_snippet", "bounded_runtime_run"),
    [
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "error": "calendar read failed",
                "error_code": "calendar_read_failed",
            },
            "contradictory error",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "error_code": "calendar_read_failed",
            },
            "contradictory error_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "skipped",
                "reason": "holiday",
                "error": "calendar read failed",
                "error_code": "calendar_read_failed",
            },
            "contradictory error",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "skipped",
                "reason": "holiday",
                "error_code": "calendar_read_failed",
            },
            "contradictory error_code",
            True,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "noop",
                "reason": "already_done",
                "error": "Bearer secret-jwt-abc FINMIND_API_TOKEN=finmind-secret-token-9999",
            },
            "contradictory error",
            False,
        ),
    ],
)
def test_preflight_contradictory_error_fields_fail_closed_without_run_or_mutation(
    tmp_path: Path,
    preflight_payload: dict[str, object],
    expected_snippet: str,
    bounded_runtime_run: bool,
) -> None:
    del bounded_runtime_run
    preflight_body = f"import json\nprint(json.dumps({preflight_payload!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=None
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "error"
    assert payload["error_code"] == "kbar_preflight_invalid_output"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert expected_snippet in payload["detail"]
    assert expected_snippet in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped


def test_preflight_contradictory_error_fields_formal_entrypoint(
    tmp_path: Path,
) -> None:
    preflight_payload = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "skipped",
        "reason": "holiday",
        "error": "Bearer secret-jwt-abc FINMIND_API_TOKEN=finmind-secret-token-9999",
        "error_code": "calendar_read_failed",
    }
    managed = _prepare_managed_dir(
        tmp_path,
        include_preflight=True,
        include_run=True,
        preflight_body=f"import json\nprint(json.dumps({preflight_payload!r}))\n",
        run_body=None,
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=False, bounded_runtime_run=True
        )

    assert proc.returncode == 1
    assert outcome is not None
    assert outcome["status"] == "failed"
    assert outcome["error_code"] == "kbar_preflight_invalid_output"
    assert outcome["connector_id"] == CONNECTOR_ID
    assert outcome["dataset"] == DATASET
    assert "contradictory error" in outcome["detail"]
    assert "contradictory error" in outcome["log"]
    dumped = json.dumps(outcome)
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped
    assert [r["path"] for r in srv.requests] == ["/readyz"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    ("receipt_patch", "expected_snippet"),
    [
        ({"error": "HTTP 402", "error_code": "provider_402_quota_stop"}, "contradictory error"),
        ({"error_code": "provider_402_quota_stop"}, "contradictory error_code"),
        ({"error": "Bearer tok stub-controller-token-xyz finmind-secret-token-9999"}, "contradictory error"),
    ],
)
def test_run_skipped_contradictory_error_fields_fail_closed_and_restore_steady(
    tmp_path: Path,
    receipt_patch: dict[str, object],
    expected_snippet: str,
) -> None:
    receipt = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "skipped",
        "reason": "kbar_not_run",
        "ran": 0,
        **receipt_patch,
    }
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, run_body=run_body)
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == "kbar_1m_run_invalid_receipt"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert expected_snippet in payload["detail"]
    assert expected_snippet in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped


def test_run_skipped_contradictory_error_fields_formal_entrypoint_restores_steady(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    receipt = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "skipped",
        "reason": "kbar_not_run",
        "ran": 0,
        "error": "Bearer tok stub-controller-token-xyz finmind-secret-token-9999",
    }
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)

    assert proc_nb.returncode == 0
    assert out_nb is not None
    assert out_nb["status"] == "failed"
    assert out_nb["reason"] == "kbar_1m_run_invalid_receipt"
    assert out_nb["connector_id"] == CONNECTOR_ID
    assert out_nb["dataset"] == DATASET
    assert "contradictory error" in out_nb["detail"]
    assert "contradictory error" in out_nb["log"]
    dumped = json.dumps(out_nb)
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped
    events = _events(events_file)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


@pytest.mark.parametrize(
    ("preflight_raw", "bounded_runtime_run"),
    [
        (
            f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"error","detail":"calendar read failed","status":"proceed","session_date":"2026-12-09"}}',
            False,
        ),
        (
            f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"error","detail":"Bearer secret-jwt-abc FINMIND_API_TOKEN=finmind-secret-token-9999","status":"skipped","reason":"holiday"}}',
            True,
        ),
        (
            f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"proceed","session_date":"2026-12-09","meta":{{"k":1,"k":2}}}}',
            False,
        ),
    ],
)
def test_preflight_duplicate_json_keys_fail_closed_without_run_or_mutation(
    tmp_path: Path,
    preflight_raw: str,
    bounded_runtime_run: bool,
) -> None:
    del bounded_runtime_run
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=f"print({preflight_raw!r})\n", run_body=None
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "error"
    assert payload["error_code"] == "kbar_preflight_invalid_output"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert payload["requests_made"] == 0
    assert "duplicate JSON key" in payload["detail"]
    assert "duplicate JSON key" in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped


def test_preflight_duplicate_json_keys_formal_entrypoint(
    tmp_path: Path,
) -> None:
    preflight_raw = (
        f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"error",'
        '"detail":"Bearer secret-jwt-abc FINMIND_API_TOKEN=finmind-secret-token-9999","status":"skipped","reason":"holiday"}}'
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=f"print({preflight_raw!r})\n", run_body=None
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=True, bounded_runtime_run=True
        )

    assert proc.returncode == 0
    assert outcome is not None
    assert outcome["status"] == "failed"
    assert outcome["error_code"] == "kbar_preflight_invalid_output"
    assert outcome["connector_id"] == CONNECTOR_ID
    assert outcome["dataset"] == DATASET
    assert outcome["requests_made"] == 0
    assert "duplicate JSON key" in outcome["detail"]
    assert "duplicate JSON key" in outcome["log"]
    dumped = json.dumps(outcome)
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped
    assert [r["path"] for r in srv.requests] == ["/readyz"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    "run_raw",
    [
        f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"failed","status":"skipped","reason":"provider_402_quota_stop"}}',
        f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"failed","detail":"Bearer tok stub-controller-token-xyz finmind-secret-token-9999","status":"completed","reason":"refreshed","session_date":"2026-12-09","symbols":2,"enqueued":1,"ran":1}}',
        f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"skipped","reason":"kbar_not_run","ran":0,"meta":{{"a":1,"a":2}}}}',
    ],
)
def test_run_duplicate_json_keys_fail_closed_and_restore_steady(
    tmp_path: Path,
    run_raw: str,
) -> None:
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, run_body=f"print({run_raw!r})\n"
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == "kbar_1m_run_invalid_receipt"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert "requests_made" not in payload
    assert "duplicate JSON key" in payload["detail"]
    assert "duplicate JSON key" in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped


def test_run_duplicate_json_keys_formal_entrypoint_restores_steady(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_raw = f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"failed","detail":"Bearer tok stub-controller-token-xyz finmind-secret-token-9999","status":"completed","reason":"refreshed","session_date":"2026-12-09","symbols":2,"enqueued":1,"ran":1}}'
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=f"print({run_raw!r})\n"
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 1
    assert out_blk is not None
    assert out_blk["status"] == "failed"
    assert out_blk["reason"] == "kbar_1m_run_invalid_receipt"
    assert out_blk["connector_id"] == CONNECTOR_ID
    assert out_blk["dataset"] == DATASET
    assert "requests_made" not in out_blk
    assert "duplicate JSON key" in out_blk["detail"]
    assert "duplicate JSON key" in out_blk["log"]
    dumped = json.dumps(out_blk)
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped
    events = _events(events_file)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


@pytest.mark.parametrize(
    ("run_raw", "expected_reason", "expected_requests_made"),
    [
        (
            json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": 2}),
            "provider_402_quota_stop",
            2,
        ),
        (
            json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": 0}),
            "provider_402_quota_stop",
            0,
        ),
        (
            json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop"}),
            "provider_402_quota_stop",
            None,
        ),
        (
            json.dumps({"connector_id": "other-connector", "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": 2}),
            "kbar_1m_run_failed_rc_1",
            None,
        ),
        (
            json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": True}),
            "provider_402_quota_stop",
            None,
        ),
        (
            json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": -1}),
            "provider_402_quota_stop",
            None,
        ),
        (
            json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": "2"}),
            "provider_402_quota_stop",
            None,
        ),
        (
            f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"failed","reason":"provider_402_quota_stop","requests_made":5,"requests_made":2}}',
            "kbar_1m_run_failed_rc_1",
            None,
        ),
    ],
)
def test_run_failed_exit_preserves_verified_requests_made_and_omits_unknown(
    tmp_path: Path,
    run_raw: str,
    expected_reason: str,
    expected_requests_made: int | None,
) -> None:
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, run_body=f"print({run_raw!r})\nraise SystemExit(1)\n"
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == expected_reason
    assert payload["exit_code"] == 1
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    if expected_requests_made is not None:
        assert payload["requests_made"] == expected_requests_made
    else:
        assert "requests_made" not in payload
    assert log_text.strip() != ""


@pytest.mark.parametrize(
    ("run_raw", "expected_reason", "expected_requests_made", "non_blocking"),
    [
        (
            json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": 2}),
            "provider_402_quota_stop",
            2,
            False,
        ),
        (
            f'{{"connector_id":"{CONNECTOR_ID}","dataset":"{DATASET}","status":"failed","reason":"provider_402_quota_stop","requests_made":5,"requests_made":2}}',
            "kbar_1m_run_failed_rc_1",
            None,
            True,
        ),
    ],
)
def test_run_failed_exit_requests_made_formal_entrypoint(
    tmp_path: Path,
    run_raw: str,
    expected_reason: str,
    expected_requests_made: int | None,
    non_blocking: bool,
) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=f"print({run_raw!r})\nraise SystemExit(1)\n"
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc, outcome = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=non_blocking)

    assert proc.returncode == (0 if non_blocking else 1)
    assert outcome is not None
    assert outcome["status"] == "failed"
    assert outcome["reason"] == expected_reason
    assert outcome["exit_code"] == 1
    assert outcome["connector_id"] == CONNECTOR_ID
    assert outcome["dataset"] == DATASET
    if expected_requests_made is not None:
        assert outcome["requests_made"] == expected_requests_made
    else:
        assert "requests_made" not in outcome
    assert outcome["log"].strip() != ""
    events = _events(events_file)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


@pytest.mark.parametrize(
    ("preflight_raw", "bounded_runtime_run"),
    [
        (
            "\x1e" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "proceed", "session_date": "2026-12-09"}) + "\n",
            False,
        ),
        (
            json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "proceed", "session_date": "2026-12-09"}) + "\x0c\n",
            True,
        ),
        (
            "\ufeff" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "skipped", "reason": "holiday", "secret": "Bearer tok finmind-secret-token-9999"}) + "\n",
            False,
        ),
        (
            "\x1e",
            False,
        ),
    ],
)
def test_preflight_illegal_json_control_whitespace_fails_closed_without_run_or_mutation(
    tmp_path: Path,
    preflight_raw: str,
    bounded_runtime_run: bool,
) -> None:
    del bounded_runtime_run
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=f"import sys\nsys.stdout.write({preflight_raw!r})\n", run_body=None
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "error"
    assert payload["error_code"] == "kbar_preflight_invalid_output"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert payload["requests_made"] == 0
    assert "invalid JSON" in payload["detail"]
    assert "invalid JSON" in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "Bearer tok" not in dumped


def test_preflight_illegal_json_control_whitespace_formal_entrypoint(
    tmp_path: Path,
) -> None:
    preflight_raw = "\ufeff" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "skipped", "reason": "holiday", "secret": "Bearer tok finmind-secret-token-9999"}) + "\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=f"import sys\nsys.stdout.write({preflight_raw!r})\n", run_body=None
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=False, bounded_runtime_run=True
        )

    assert proc.returncode == 1
    assert outcome is not None
    assert outcome["status"] == "failed"
    assert outcome["error_code"] == "kbar_preflight_invalid_output"
    assert outcome["connector_id"] == CONNECTOR_ID
    assert outcome["dataset"] == DATASET
    assert outcome["requests_made"] == 0
    assert "invalid JSON" in outcome["detail"]
    assert "invalid JSON" in outcome["log"]
    dumped = json.dumps(outcome)
    assert "finmind-secret-token-9999" not in dumped
    assert "Bearer tok" not in dumped
    assert [r["path"] for r in srv.requests] == ["/readyz"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    "run_raw",
    [
        json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": 1, "ran": 1}) + "\x0c\n",
        "\x1e" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": 1, "ran": 1, "secret": "Bearer tok finmind-secret-token-9999 stub-controller-token-xyz"}) + "\n",
        "\x0b" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "skipped", "reason": "kbar_not_run", "ran": 0}) + "\n",
    ],
)
def test_run_illegal_json_control_whitespace_fails_closed_and_restores_steady(
    tmp_path: Path,
    run_raw: str,
) -> None:
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, run_body=f"import sys\nsys.stdout.write({run_raw!r})\n"
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == "kbar_1m_run_invalid_receipt"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert "requests_made" not in payload
    assert "invalid JSON" in payload["detail"]
    assert "invalid JSON" in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped
    assert "Bearer tok" not in dumped


def test_run_illegal_json_control_whitespace_formal_entrypoint_restores_steady(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_raw = "\x1e" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": 1, "ran": 1, "secret": "Bearer tok finmind-secret-token-9999 stub-controller-token-xyz"}) + "\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=f"import sys\nsys.stdout.write({run_raw!r})\n"
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)

    assert proc_nb.returncode == 0
    assert out_nb is not None
    assert out_nb["status"] == "failed"
    assert out_nb["reason"] == "kbar_1m_run_invalid_receipt"
    assert out_nb["connector_id"] == CONNECTOR_ID
    assert out_nb["dataset"] == DATASET
    assert "requests_made" not in out_nb
    assert "invalid JSON" in out_nb["detail"]
    assert "invalid JSON" in out_nb["log"]
    dumped = json.dumps(out_nb)
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped
    assert "Bearer tok" not in dumped
    events = _events(events_file)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


@pytest.mark.parametrize(
    "run_raw",
    [
        "\x1e" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": 2}) + "\n",
        json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": 2}) + "\x0c\n",
    ],
)
def test_run_nonzero_exit_illegal_control_whitespace_omits_requests_made(
    tmp_path: Path,
    run_raw: str,
) -> None:
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, run_body=f"import sys\nsys.stdout.write({run_raw!r})\nraise SystemExit(1)\n"
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == "kbar_1m_run_failed_rc_1"
    assert payload["exit_code"] == 1
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert "requests_made" not in payload
    assert log_text.strip() != ""


def test_run_nonzero_exit_illegal_control_whitespace_formal_entrypoint(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_raw = "\x1e" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "failed", "reason": "provider_402_quota_stop", "requests_made": 2}) + "\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=f"import sys\nsys.stdout.write({run_raw!r})\nraise SystemExit(1)\n"
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 1
    assert out_blk is not None
    assert out_blk["status"] == "failed"
    assert out_blk["reason"] == "kbar_1m_run_failed_rc_1"
    assert out_blk["exit_code"] == 1
    assert out_blk["connector_id"] == CONNECTOR_ID
    assert out_blk["dataset"] == DATASET
    assert "requests_made" not in out_blk
    assert out_blk["log"].strip() != ""
    events = _events(events_file)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


def test_valid_rfc8259_whitespace_around_preflight_and_run_json_succeeds(tmp_path: Path) -> None:
    preflight_raw = " \t\r\n" + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "proceed", "session_date": "2026-12-09"}) + "\r\n\t "
    run_raw = "\n\t " + json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": 1, "ran": 1}) + " \r\n"
    managed = _prepare_managed_dir(
        tmp_path,
        include_preflight=True,
        include_run=True,
        preflight_body=f"import sys\nsys.stdout.write({preflight_raw!r})\n",
        run_body=f"import sys\nsys.stdout.write({run_raw!r})\n",
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 0
    assert out_blk is not None
    assert out_blk["status"] == "completed"
    assert out_blk["session_date"] == "2026-12-09"
    assert out_blk["symbols"] == 2
    assert out_blk["enqueued"] == 1
    assert out_blk["ran"] == 1
    events = _events(events_file)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


def test_run_completed_preserves_validated_fields_and_requests_made_after_28_meta_keys(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    payload: dict[str, object] = {
        "status": "completed",
        "reason": "refreshed",
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
    }
    for i in range(1, 29):
        payload[f"m{i:02d}"] = "Bearer tok finmind-secret-token-9999" if i == 1 else f"v{i:02d}"
    payload["session_date"] = "2026-12-09"
    payload["symbols"] = 2
    payload["enqueued"] = 1
    payload["ran"] = 1
    payload["intraday_status"] = "completed"
    payload["requests_made"] = 3
    run_raw = json.dumps(payload, sort_keys=False)
    managed = _prepare_managed_dir(
        tmp_path,
        include_preflight=True,
        include_run=True,
        preflight_body=preflight_ok,
        run_body=f"import sys\nsys.stdout.write({run_raw!r} + '\\n')\n",
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 0
    assert out_blk is not None
    assert out_blk["status"] == "completed"
    assert out_blk["reason"] == "refreshed"
    assert out_blk["connector_id"] == CONNECTOR_ID
    assert out_blk["dataset"] == DATASET
    assert out_blk["session_date"] == "2026-12-09"
    assert out_blk["symbols"] == 2
    assert out_blk["enqueued"] == 1
    assert out_blk["ran"] == 1
    assert out_blk["intraday_status"] == "completed"
    assert out_blk["requests_made"] == 3
    assert sum(1 for k in out_blk if k.startswith("m")) <= 22
    assert len([k for k in out_blk if k != "log"]) <= 32
    dumped = json.dumps(out_blk)
    assert "finmind-secret-token-9999" not in dumped
    assert "Bearer tok" not in dumped
    events = _events(events_file)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


def test_preflight_and_run_preserve_priority_fields_preceded_by_35_meta_keys(tmp_path: Path) -> None:
    preflight_payload: dict[str, object] = {f"m{i:02d}": f"v{i:02d}" for i in range(1, 36)}
    preflight_payload.update({
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "proceed",
        "session_date": "2026-12-09",
        "requests_made": 0,
    })
    preflight_raw = json.dumps(preflight_payload, sort_keys=False)

    dir_a = tmp_path / "case_a"
    dir_a.mkdir()
    managed_a = _prepare_managed_dir(
        dir_a,
        include_preflight=True,
        include_run=True,
        preflight_body=f"import sys\nsys.stdout.write({preflight_raw!r} + '\\n')\n",
        run_body=None,
    )
    bin_a, events_a = _install_docker_stub(dir_a)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv_a:
        proc_a_blk, out_a_blk = _run_refresh_entrypoint(dir_a, managed_a, srv_a.port, bin_a, non_blocking=False)

    assert proc_a_blk.returncode == 0
    assert out_a_blk is not None
    assert out_a_blk["status"] == "completed"
    assert out_a_blk["session_date"] == "2026-12-09"
    assert any(r["path"] == "/api/source-ingest/run-scheduled" for r in srv_a.requests)
    assert len(_posture_events(_events(events_a))) == 2

    run_failed_payload: dict[str, object] = {f"m{i:02d}": f"v{i:02d}" for i in range(1, 36)}
    run_failed_payload.update({
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "failed",
        "reason": "provider_402_quota_stop",
        "detail": "HTTP 402",
        "error_code": "quota_stop",
        "requests_made": 4,
        "symbols": 2,
    })
    run_failed_raw = json.dumps(run_failed_payload, sort_keys=False)

    dir_b = tmp_path / "case_b"
    dir_b.mkdir()
    managed_b = _prepare_managed_dir(
        dir_b,
        include_preflight=True,
        include_run=True,
        preflight_body=f"import sys\nsys.stdout.write({preflight_raw!r} + '\\n')\n",
        run_body=f"import sys\nsys.stdout.write({run_failed_raw!r} + '\\n')\n",
    )
    bin_b, events_b = _install_docker_stub(dir_b)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv_b:
        proc_b_blk, out_b_blk = _run_refresh_entrypoint(dir_b, managed_b, srv_b.port, bin_b, non_blocking=False)

    assert proc_b_blk.returncode == 1
    assert out_b_blk is not None
    assert out_b_blk["status"] == "failed"
    assert out_b_blk["connector_id"] == CONNECTOR_ID
    assert out_b_blk["dataset"] == DATASET
    assert out_b_blk["reason"] == "provider_402_quota_stop"
    assert out_b_blk["detail"] == "HTTP 402"
    assert out_b_blk["error_code"] == "quota_stop"
    assert out_b_blk["requests_made"] == 4
    assert out_b_blk["symbols"] == 2
    assert sum(1 for k in out_b_blk if k.startswith("m")) <= 24
    assert len([k for k in out_b_blk if k != "log"]) <= 32
    events = _events(events_b)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


@pytest.mark.parametrize(
    ("preflight_payload", "expected_snippet", "bounded_runtime_run"),
    [
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "exit_code": 2,
            },
            "contradictory exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "exit_code": 2,
            },
            "contradictory exit_code",
            True,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "exit_code": -1,
            },
            "contradictory exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "skipped",
                "reason": "holiday",
                "exit_code": 2,
            },
            "contradictory exit_code",
            True,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "noop",
                "reason": "already_done",
                "exit_code": 2,
            },
            "contradictory exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "exit_code": False,
            },
            "invalid exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "exit_code": True,
            },
            "invalid exit_code",
            True,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "exit_code": "0",
            },
            "invalid exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "proceed",
                "session_date": "2026-12-09",
                "exit_code": "Bearer secret-jwt-abc FINMIND_API_TOKEN=finmind-secret-token-9999",
            },
            "invalid exit_code",
            False,
        ),
    ],
)
def test_preflight_conflicting_or_invalid_exit_code_fails_closed_without_run_or_mutation(
    tmp_path: Path,
    preflight_payload: dict[str, object],
    expected_snippet: str,
    bounded_runtime_run: bool,
) -> None:
    del bounded_runtime_run
    preflight_body = f"import json\nprint(json.dumps({preflight_payload!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=None
    )
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "error"
    assert payload["error_code"] == "kbar_preflight_invalid_output"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert payload["requests_made"] == 0
    assert expected_snippet in payload["detail"]
    assert expected_snippet in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped


@pytest.mark.parametrize(
    ("exit_code_val", "expected_snippet", "non_blocking", "bounded_runtime_run"),
    [
        (2, "contradictory exit_code", False, True),
        ("Bearer secret-jwt-abc FINMIND_API_TOKEN=finmind-secret-token-9999", "invalid exit_code", True, False),
    ],
)
def test_preflight_conflicting_or_invalid_exit_code_formal_entrypoint(
    tmp_path: Path,
    exit_code_val: object,
    expected_snippet: str,
    non_blocking: bool,
    bounded_runtime_run: bool,
) -> None:
    preflight_payload = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "proceed",
        "session_date": "2026-12-09",
        "exit_code": exit_code_val,
    }
    managed = _prepare_managed_dir(
        tmp_path,
        include_preflight=True,
        include_run=True,
        preflight_body=f"import json\nprint(json.dumps({preflight_payload!r}))\n",
        run_body=None,
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=non_blocking, bounded_runtime_run=bounded_runtime_run
        )

    assert proc.returncode == (0 if non_blocking else 1)
    assert outcome is not None
    assert outcome["status"] == "failed"
    assert outcome["error_code"] == "kbar_preflight_invalid_output"
    assert outcome["connector_id"] == CONNECTOR_ID
    assert outcome["dataset"] == DATASET
    assert outcome["requests_made"] == 0
    assert expected_snippet in outcome["detail"]
    assert expected_snippet in outcome["log"]
    dumped = json.dumps(outcome)
    assert "finmind-secret-token-9999" not in dumped
    assert "secret-jwt-abc" not in dumped
    assert [r["path"] for r in srv.requests] == ["/readyz"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []
    assert list((tmp_path / "bounded-runtime-state").iterdir()) == []


@pytest.mark.parametrize(
    ("receipt", "expected_snippet", "bounded_runtime_run"),
    [
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "completed",
                "reason": "refreshed",
                "session_date": "2026-12-09",
                "symbols": 2,
                "enqueued": 1,
                "ran": 1,
                "exit_code": 2,
            },
            "contradictory exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "completed",
                "reason": "refreshed",
                "session_date": "2026-12-09",
                "symbols": 2,
                "enqueued": 1,
                "ran": 1,
                "exit_code": 2,
            },
            "contradictory exit_code",
            True,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "skipped",
                "reason": "kbar_not_run",
                "ran": 0,
                "exit_code": 2,
            },
            "contradictory exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "skipped",
                "reason": "kbar_not_run",
                "ran": 0,
                "exit_code": 2,
            },
            "contradictory exit_code",
            True,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "completed",
                "reason": "refreshed",
                "session_date": "2026-12-09",
                "symbols": 2,
                "enqueued": 1,
                "ran": 1,
                "exit_code": False,
            },
            "invalid exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "completed",
                "reason": "refreshed",
                "session_date": "2026-12-09",
                "symbols": 2,
                "enqueued": 1,
                "ran": 1,
                "exit_code": "Bearer tok stub-controller-token-xyz finmind-secret-token-9999",
            },
            "invalid exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "skipped",
                "reason": "kbar_not_run",
                "ran": 0,
                "exit_code": True,
            },
            "invalid exit_code",
            False,
        ),
        (
            {
                "connector_id": CONNECTOR_ID,
                "dataset": DATASET,
                "status": "skipped",
                "reason": "kbar_not_run",
                "ran": 0,
                "exit_code": "2",
            },
            "invalid exit_code",
            False,
        ),
    ],
)
def test_run_conflicting_or_invalid_exit_code_fails_closed_and_restores_steady(
    tmp_path: Path,
    receipt: dict[str, object],
    expected_snippet: str,
    bounded_runtime_run: bool,
) -> None:
    del bounded_runtime_run
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, run_body=run_body)
    _, payload, log_text, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == "failed"
    assert payload["reason"] == "kbar_1m_run_invalid_receipt"
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET
    assert "requests_made" not in payload
    assert expected_snippet in payload["detail"]
    assert expected_snippet in log_text
    assert log_text.strip() != ""
    dumped = json.dumps(payload) + "\n" + log_text
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped
    assert "Bearer tok" not in dumped


@pytest.mark.parametrize(
    ("exit_code_val", "expected_snippet", "non_blocking", "bounded_runtime_run"),
    [
        (2, "contradictory exit_code", False, True),
        ("Bearer tok stub-controller-token-xyz finmind-secret-token-9999", "invalid exit_code", True, False),
    ],
)
def test_run_conflicting_or_invalid_exit_code_formal_entrypoint(
    tmp_path: Path,
    exit_code_val: object,
    expected_snippet: str,
    non_blocking: bool,
    bounded_runtime_run: bool,
) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    receipt = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "completed",
        "reason": "refreshed",
        "session_date": "2026-12-09",
        "symbols": 2,
        "enqueued": 1,
        "ran": 1,
        "exit_code": exit_code_val,
    }
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=f"import json\nprint(json.dumps({receipt!r}))\n"
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc, outcome = _run_refresh_entrypoint(
            tmp_path,
            managed,
            srv.port,
            bin_dir,
            non_blocking=non_blocking,
            bounded_runtime_run=bounded_runtime_run,
            extra_env={"BOUNDED_RUNTIME_STATE_ROOT": str(state_dir)},
        )

    assert proc.returncode == (0 if non_blocking else 1)
    assert outcome is not None
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
    assert outcome["connector_id"] == CONNECTOR_ID
    assert outcome["dataset"] == DATASET
    assert "requests_made" not in outcome
    assert expected_snippet in outcome["detail"]
    assert expected_snippet in outcome["log"]
    dumped = json.dumps(outcome)
    assert "finmind-secret-token-9999" not in dumped
    assert "stub-controller-token-xyz" not in dumped
    assert "Bearer tok" not in dumped
    events = _events(events_file)
    posture_events = _posture_events(events)
    if bounded_runtime_run:
        assert len(posture_events) == 1
        assert posture_events[0]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
        assert (state_dir / f"pantheon-bounded-runtime-{TEST_REFRESH_RUN_ID}" / "state.env").is_file()
    else:
        assert len(posture_events) == 2
        assert posture_events[1]["event"] == "posture_clear"
        assert len([e for e in events if e["event"] == "docker_start"]) == 1


@pytest.mark.parametrize(
    ("exit_code_patch", "bounded_runtime_run"),
    [
        ({}, False),
        ({"exit_code": 0}, True),
    ],
)
def test_preflight_absent_or_zero_exit_code_with_real_run_completes(
    tmp_path: Path,
    exit_code_patch: dict[str, object],
    bounded_runtime_run: bool,
) -> None:
    preflight_payload = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "proceed",
        "session_date": "2026-12-09",
        **exit_code_patch,
    }
    preflight_body = f"import json\nprint(json.dumps({preflight_payload!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=None
    )
    _, guard_payload, _, _ = _run_guarded_exec(tmp_path / "guard", managed, mode="preflight")
    assert guard_payload["status"] == "proceed"

    bin_dir, events_file = _install_docker_stub(tmp_path)
    blk_state = tmp_path / "state-blk"
    blk_state.mkdir()
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(
            tmp_path,
            managed,
            srv.port,
            bin_dir,
            non_blocking=False,
            bounded_runtime_run=bounded_runtime_run,
            extra_env={"BOUNDED_RUNTIME_STATE_ROOT": str(blk_state)},
        )

    assert proc_blk.returncode == 0
    assert out_blk is not None
    assert out_blk["status"] == "completed"
    assert out_blk["reason"] == "refreshed"
    assert out_blk["session_date"] == "2026-12-09"
    assert out_blk["symbols"] == 2
    assert out_blk["enqueued"] == 1
    assert out_blk["ran"] == 1
    assert len([r for r in srv.requests if r["path"] == "/api/source-ingest/run-scheduled"]) == 1
    events = _events(events_file)
    posture_events = _posture_events(events)
    if bounded_runtime_run:
        assert len(posture_events) == 1
        assert (blk_state / f"pantheon-bounded-runtime-{TEST_REFRESH_RUN_ID}" / "state.env").is_file()
    else:
        assert len(posture_events) == 2
        assert posture_events[1]["event"] == "posture_clear"
        assert len([e for e in events if e["event"] == "docker_start"]) == 1


@pytest.mark.parametrize("exit_code_patch", [{}, {"exit_code": 0}])
@pytest.mark.parametrize("run_status", ["completed", "skipped"])
def test_run_absent_or_zero_exit_code_succeeds_and_restores_steady(
    tmp_path: Path,
    exit_code_patch: dict[str, object],
    run_status: str,
) -> None:
    if run_status == "completed":
        receipt: dict[str, object] = {
            "connector_id": CONNECTOR_ID,
            "dataset": DATASET,
            "status": "completed",
            "reason": "refreshed",
            "session_date": "2026-12-09",
            "symbols": 2,
            "enqueued": 1,
            "ran": 1,
            **exit_code_patch,
        }
    else:
        receipt = {
            "connector_id": CONNECTOR_ID,
            "dataset": DATASET,
            "status": "skipped",
            "reason": "kbar_not_run",
            "ran": 0,
            **exit_code_patch,
        }
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, run_body=run_body)
    _, payload, _, _ = _run_guarded_exec(tmp_path, managed, mode="run")
    assert payload["status"] == run_status
    assert payload["connector_id"] == CONNECTOR_ID
    assert payload["dataset"] == DATASET


@pytest.mark.parametrize(
    ("run_status", "exit_code_patch"),
    [
        ("completed", {"exit_code": 0}),
        ("skipped", {}),
    ],
)
def test_run_absent_or_zero_exit_code_formal_entrypoint_restores_steady(
    tmp_path: Path,
    run_status: str,
    exit_code_patch: dict[str, object],
) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    if run_status == "completed":
        receipt: dict[str, object] = {
            "connector_id": CONNECTOR_ID,
            "dataset": DATASET,
            "status": "completed",
            "reason": "refreshed",
            "session_date": "2026-12-09",
            "symbols": 2,
            "enqueued": 1,
            "ran": 1,
            **exit_code_patch,
        }
    else:
        receipt = {
            "connector_id": CONNECTOR_ID,
            "dataset": DATASET,
            "status": "skipped",
            "reason": "kbar_not_run",
            "ran": 0,
            **exit_code_patch,
        }
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=f"import json\nprint(json.dumps({receipt!r}))\n"
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 0
    assert out_blk is not None
    assert out_blk["status"] == run_status
    assert out_blk["connector_id"] == CONNECTOR_ID
    assert out_blk["dataset"] == DATASET
    events = _events(events_file)
    posture_events = _posture_events(events)
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"
    assert len([e for e in events if e["event"] == "docker_start"]) == 1


@pytest.mark.parametrize("exit_code_patch", [{}, {"exit_code": 0}])
def test_preflight_skipped_absent_or_zero_exit_code_succeeds_without_mutation(
    tmp_path: Path,
    exit_code_patch: dict[str, object],
) -> None:
    preflight_payload = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "skipped",
        "reason": "weekend",
        **exit_code_patch,
    }
    preflight_body = f"import json\nprint(json.dumps({preflight_payload!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=None
    )
    _, payload, _, _ = _run_guarded_exec(tmp_path, managed, mode="preflight")
    assert payload["status"] == "skipped"
    assert payload["reason"] == "weekend"


def test_preflight_skipped_zero_exit_code_formal_entrypoint(tmp_path: Path) -> None:
    preflight_payload = {
        "connector_id": CONNECTOR_ID,
        "dataset": DATASET,
        "status": "skipped",
        "reason": "weekend",
        "exit_code": 0,
    }
    managed = _prepare_managed_dir(
        tmp_path,
        include_preflight=True,
        include_run=True,
        preflight_body=f"import json\nprint(json.dumps({preflight_payload!r}))\n",
        run_body=None,
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode == 0
    assert out_blk is not None
    assert out_blk["status"] == "skipped"
    assert out_blk["reason"] == "weekend"
    assert [r["path"] for r in srv.requests] == ["/readyz"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


def test_write_bounded_refresh_outcome_streams_base_json_without_mktemp() -> None:
    script_text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    writer = script_text.split("  write_bounded_refresh_outcome() {", 1)[1].split(
        "  handle_pre_mutation_refresh_exit() {", 1
    )[0]
    assert "mktemp" not in writer
    assert "3< <(printf '%s' \"${base_json}\")" in writer
    assert "os.fdopen(3," in writer


@pytest.mark.parametrize(
    ("outer_ssh_host", "bounded_runtime_run"),
    [
        ("offline.invalid", False),
        ("35.194.154.62", True),
    ],
)
def test_entrypoint_stays_offline_despite_outer_ssh_proc_run_id_and_clock_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outer_ssh_host: str,
    bounded_runtime_run: bool,
) -> None:
    outer_proc = tmp_path / "outer-proc"
    (outer_proc / "99991").mkdir(parents=True)
    (outer_proc / "99991" / "environ").write_bytes(
        f"PANTHEON_REFRESH_RUN_ID={TEST_REFRESH_RUN_ID}\x00PANTHEON_DEPLOY_COMPONENT=refresh-only\x00".encode("utf-8")
    )
    (outer_proc / "99992").mkdir(parents=True)
    (outer_proc / "99992" / "environ").write_bytes(
        b"PANTHEON_REFRESH_RUN_ID=777777\x00PANTHEON_DEPLOY_COMPONENT=refresh-only\x00"
    )
    for k, v in {
        "DEV_DEPLOY_SSH_HOST": outer_ssh_host,
        "DEV_DEPLOY_SSH_USER": "outer-user",
        "DEPLOY_ENV": "dev",
        "TARGET_ENV": "dev",
        "GITHUB_RUN_ID": "777777",
        "PANTHEON_REFRESH_RUN_ID": "777777",
        "PANTHEON_REFRESH_NOW": "2026-12-09T01:00:00Z",
        "PANTHEON_REFRESH_PREFLIGHT_NOW": "2026-12-09T01:00:00Z",
        "STEADY_CHECK_PROC_ROOT": str(outer_proc),
    }.items():
        monkeypatch.setenv(k, v)

    missing_dir = tmp_path / "case-missing"
    missing_dir.mkdir()
    managed_missing = _prepare_managed_dir(missing_dir, include_preflight=False, include_run=False)
    bin_missing, events_missing = _install_docker_stub(missing_dir)

    complete_dir = tmp_path / "case-complete"
    complete_dir.mkdir()
    managed_complete = _prepare_managed_dir(complete_dir, include_preflight=True, include_run=True)
    bin_complete, events_complete = _install_docker_stub(complete_dir)

    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_m, out_m = _run_refresh_entrypoint(
            missing_dir,
            managed_missing,
            srv.port,
            bin_missing,
            non_blocking=True,
            bounded_runtime_run=bounded_runtime_run,
        )
        proc_c, out_c = _run_refresh_entrypoint(
            complete_dir,
            managed_complete,
            srv.port,
            bin_complete,
            non_blocking=True,
            bounded_runtime_run=bounded_runtime_run,
        )

    assert proc_m.returncode == 0, proc_m.stderr
    assert out_m is not None
    assert out_m["status"] == "skipped"
    assert out_m["reason"] == "managed_release_missing_kbar_scripts"
    assert "previous_profile_process" not in out_m
    assert [e for e in _events(events_missing) if e["event"] == "unexpected_remote_cmd"] == []

    assert proc_c.returncode == 0, proc_c.stderr
    assert out_c is not None
    assert out_c["status"] == "completed"
    assert out_c["reason"] == "refreshed"
    assert "previous_profile_process" not in out_c
    assert [e for e in _events(events_complete) if e["event"] == "unexpected_remote_cmd"] == []
    if bounded_runtime_run:
        assert (complete_dir / "bounded-runtime-state" / f"pantheon-bounded-runtime-{TEST_REFRESH_RUN_ID}" / "state.env").is_file()
        assert not (complete_dir / "bounded-runtime-state" / "pantheon-bounded-runtime-777777").exists()


def test_multibyte_cjk_preflight_failure_respects_utf8_and_json_byte_bounds(tmp_path: Path) -> None:
    preflight_body = (
        "import sys\n"
        "sys.stderr.write('中' * 2200 + ' finmind-secret-token-9999\\n')\n"
        "sys.stdout.write('文' * 2200 + '\\n')\n"
        "raise SystemExit(2)\n"
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    blk_dir = tmp_path / "blk"
    blk_dir.mkdir()
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(blk_dir, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode != 0
    assert out_blk is not None
    raw_bytes = (blk_dir / "outcome.json").read_bytes()
    assert len(raw_bytes) <= 21504
    assert b"finmind-secret-token-9999" not in raw_bytes
    assert out_blk["status"] == "failed"
    assert out_blk["error_code"] == "kbar_preflight_execution_failed"
    assert "KBar preflight execution failed (rc=2):" in out_blk["reason"]
    assert 0 < len(out_blk["log"].encode("utf-8")) <= 4096
    assert len(json.dumps(out_blk["log"])) - 2 <= 4096
    assert len(json.dumps(out_blk["detail"])) - 2 <= 512
    assert len(json.dumps(out_blk["reason"])) - 2 <= 512
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


def test_multibyte_emoji_and_control_run_failure_respects_utf8_and_json_byte_bounds(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = (
        "import sys\n"
        "sys.stderr.write('🚀' * 2200 + ' stub-controller-token-xyz\\n')\n"
        "sys.stdout.write('日' * 1500 + '\\x01' * 1500 + '\\n')\n"
        "raise SystemExit(2)\n"
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    blk_dir = tmp_path / "blk"
    blk_dir.mkdir()
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(blk_dir, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode != 0
    assert out_blk is not None
    raw_bytes = (blk_dir / "outcome.json").read_bytes()
    assert len(raw_bytes) <= 21504
    assert b"finmind-secret-token-9999" not in raw_bytes
    assert b"stub-controller-token-xyz" not in raw_bytes
    assert out_blk["status"] == "failed"
    assert "requests_made" not in out_blk
    assert 0 < len(out_blk["log"].encode("utf-8")) <= 4096
    assert len(json.dumps(out_blk["log"])) - 2 <= 4096
    assert len(json.dumps(out_blk["detail"])) - 2 <= 512
    assert len(json.dumps(out_blk["reason"])) - 2 <= 240
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"


@pytest.mark.parametrize("target_mode", ["preflight", "run"])
def test_multibyte_error_json_payload_stays_within_outcome_byte_budget(
    tmp_path: Path,
    target_mode: str,
) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    if target_mode == "preflight":
        payload = {
            "connector_id": CONNECTOR_ID,
            "dataset": DATASET,
            "status": "error",
            "error_code": "kbar_preflight_err",
            "reason": "因" * 1000,
            "detail": "錯" * 3000,
            "extra_emoji": "🚀" * 3000,
        }
        preflight_body = f"import json\nprint(json.dumps({payload!r}))\n"
        run_body = None
    else:
        payload = {
            "connector_id": CONNECTOR_ID,
            "dataset": DATASET,
            "status": "failed",
            "reason": "因" * 1000,
            "detail": "錯" * 3000,
            "extra_emoji": "🚀" * 3000,
        }
        preflight_body = preflight_ok
        run_body = f"import json\nprint(json.dumps({payload!r}))\n"

    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=run_body
    )
    bin_dir, _ = _install_docker_stub(tmp_path)
    blk_dir = tmp_path / "blk"
    blk_dir.mkdir()
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(blk_dir, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode != 0
    assert out_blk is not None
    raw_bytes = (blk_dir / "outcome.json").read_bytes()
    assert len(raw_bytes) <= 21504
    assert out_blk["status"] == "failed"
    assert out_blk["connector_id"] == CONNECTOR_ID
    assert out_blk["dataset"] == DATASET
    assert 0 < len(out_blk["log"].encode("utf-8")) <= 4096
    assert len(json.dumps(out_blk["log"])) - 2 <= 4096
    assert len(json.dumps(out_blk["detail"])) - 2 <= 512
    assert len(json.dumps(out_blk["reason"])) - 2 <= (512 if target_mode == "preflight" else 240)


def test_preflight_error_with_lone_surrogate_detail_preserves_diagnostics(tmp_path: Path) -> None:
    preflight_body = (
        'print(\'{"connector_id": "tw-finmind-kbar-1m", "dataset": "tw_price_1m", '
        '"status": "error", "reason": "provider_402_quota_stop", '
        '"detail": "HTTP 402: upstream \\\\ud800 Bearer finmind-secret-token-9999"}\')\n'
    )
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body)
    bin_dir, events_file = _install_docker_stub(tmp_path)
    nb_dir = tmp_path / "nb"
    blk_dir = tmp_path / "blk"
    nb_dir.mkdir()
    blk_dir.mkdir()
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(nb_dir, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(blk_dir, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for sub_dir, outcome in ((nb_dir, out_nb), (blk_dir, out_blk)):
        assert outcome is not None
        raw_bytes = (sub_dir / "outcome.json").read_bytes()
        assert b"finmind-secret-token-9999" not in raw_bytes
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_preflight_invalid_output"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert outcome["requests_made"] == 0
        assert "no_output" not in outcome["reason"]
        assert "invalid UTF-8" in outcome["reason"]
        assert "provider_402_quota_stop" in outcome["detail"]
        assert "HTTP 402: upstream" in outcome["detail"]
        assert 0 < len(outcome["log"].encode("utf-8")) <= 4096
        assert "invalid UTF-8" in outcome["log"]
        assert "provider_402_quota_stop" in outcome["log"]
        assert "HTTP 402: upstream" in outcome["log"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


def test_run_failed_with_lone_surrogate_detail_preserves_diagnostics_and_restores_steady(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = (
        'print(\'{"connector_id": "tw-finmind-kbar-1m", "dataset": "tw_price_1m", '
        '"status": "failed", "reason": "provider_402_quota_stop", '
        '"detail": "HTTP 402: upstream \\\\ud800 stub-controller-token-xyz"}\')\n'
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    blk_dir = tmp_path / "blk"
    blk_dir.mkdir()
    with _StubSourceIngestServer() as srv:
        proc_blk, out_blk = _run_refresh_entrypoint(blk_dir, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_blk.returncode != 0
    assert out_blk is not None
    raw_bytes = (blk_dir / "outcome.json").read_bytes()
    assert b"stub-controller-token-xyz" not in raw_bytes
    assert b"finmind-secret-token-9999" not in raw_bytes
    assert out_blk["status"] == "failed"
    assert out_blk["reason"] == "kbar_1m_run_invalid_receipt"
    assert "requests_made" not in out_blk
    assert "invalid UTF-8" in out_blk["detail"]
    assert "provider_402_quota_stop" in out_blk["detail"]
    assert "HTTP 402: upstream" in out_blk["detail"]
    assert 0 < len(out_blk["log"].encode("utf-8")) <= 4096
    assert "invalid UTF-8" in out_blk["log"]
    assert "provider_402_quota_stop" in out_blk["log"]
    assert "HTTP 402: upstream" in out_blk["log"]
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 2
    assert posture_events[1]["event"] == "posture_clear"


def test_run_completed_with_lone_surrogate_reason_fails_closed_instead_of_completed(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = (
        'print(\'{"connector_id": "tw-finmind-kbar-1m", "dataset": "tw_price_1m", '
        '"status": "completed", "session_date": "2026-12-09", '
        '"symbols": 1, "enqueued": 1, "ran": 1, "reason": "\\\\ud800"}\')\n'
    )
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    nb_dir = tmp_path / "nb"
    blk_dir = tmp_path / "blk"
    nb_dir.mkdir()
    blk_dir.mkdir()
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(nb_dir, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(blk_dir, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert "requests_made" not in outcome
        assert "invalid UTF-8" in outcome["detail"]
        assert 0 < len(outcome["log"].encode("utf-8")) <= 4096
        assert "invalid UTF-8" in outcome["log"]
    posture_events = _posture_events(_events(events_file))
    assert len(posture_events) == 4
    assert posture_events[1]["event"] == "posture_clear"
    assert posture_events[3]["event"] == "posture_clear"


@pytest.mark.parametrize(
    ("target_mode", "raw_json", "exit_code"),
    [
        (
            "preflight",
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"skipped","reason":"\\ud800"}',
            0,
        ),
        (
            "preflight",
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"proceed","session_date":"2026-12-09","\\ud800":"x"}',
            0,
        ),
        (
            "run",
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"completed","session_date":"2026-12-09","symbols":1,"enqueued":1,"ran":1,"reason":"ok","meta":["\\udfff"]}',
            0,
        ),
        (
            "run",
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"completed","session_date":"2026-12-09","symbols":1,"enqueued":1,"ran":1,"reason":"\\udc00\\ud800"}',
            0,
        ),
        (
            "run",
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"failed","reason":"provider_402_\\ud800","requests_made":3}',
            2,
        ),
    ],
)
def test_other_lone_and_reversed_surrogates_fail_closed(
    tmp_path: Path,
    target_mode: str,
    raw_json: str,
    exit_code: int,
) -> None:
    script_body = f"import sys\nprint({raw_json!r})\nsys.exit({exit_code})\n"
    if target_mode == "preflight":
        managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, preflight_body=script_body, run_body=None)
    else:
        managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True, run_body=script_body)
    _, payload, log_text, log_bytes = _run_guarded_exec(tmp_path, managed, mode=target_mode)
    assert payload["status"] == ("error" if target_mode == "preflight" else "failed")
    assert "requests_made" not in payload or (target_mode == "preflight" and payload["requests_made"] == 0)
    assert 0 < len(log_bytes) <= 4096
    if exit_code == 0:
        assert "invalid UTF-8" in payload["detail"]
        assert "invalid UTF-8" in log_text
    else:
        assert payload["reason"] == f"kbar_1m_run_failed_rc_{exit_code}"


@pytest.mark.parametrize(
    ("target_mode", "raw_json", "exit_code", "non_blocking"),
    [
        (
            "preflight",
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"proceed","session_date":"2026-12-09","\\ud800":"x"}',
            0,
            False,
        ),
        (
            "run",
            '{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m","status":"failed","reason":"provider_402_\\ud800","requests_made":3}',
            2,
            True,
        ),
    ],
)
def test_other_lone_and_reversed_surrogates_formal_entrypoint(
    tmp_path: Path,
    target_mode: str,
    raw_json: str,
    exit_code: int,
    non_blocking: bool,
) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    script_body = f"import sys\nprint({raw_json!r})\nsys.exit({exit_code})\n"
    if target_mode == "preflight":
        preflight_body, run_body = script_body, None
    else:
        preflight_body, run_body = preflight_ok, script_body

    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc, outcome = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=non_blocking)

    assert proc.returncode == (0 if non_blocking else 1)
    assert outcome is not None
    assert outcome["status"] == "failed"
    assert "requests_made" not in outcome or (target_mode == "preflight" and outcome["requests_made"] == 0)
    assert 0 < len(outcome["log"].encode("utf-8")) <= 4096
    if exit_code == 0:
        assert "invalid UTF-8" in outcome["detail"]
        assert "invalid UTF-8" in outcome["log"]
    else:
        assert outcome["reason"] == f"kbar_1m_run_failed_rc_{exit_code}"
    if target_mode == "preflight":
        assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []
    else:
        posture_events = _posture_events(_events(events_file))
        assert len(posture_events) == 2
        assert posture_events[1]["event"] == "posture_clear"


def test_valid_paired_emoji_surrogate_escapes_are_preserved(tmp_path: Path) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )

    # 1. Preflight status=error with valid paired emoji surrogate escape
    pre_dir = tmp_path / "pre-err"
    pre_dir.mkdir()
    pre_managed = _prepare_managed_dir(
        pre_dir,
        include_preflight=True,
        include_run=True,
        preflight_body=(
            'print(\'{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m",'
            '"status":"error","reason":"provider_402_quota_stop","detail":"HTTP 402: upstream \\\\ud83d\\\\ude80"}\')\n'
        ),
    )
    pre_bin, pre_events = _install_docker_stub(pre_dir)
    pre_blk = pre_dir / "blk"
    pre_blk.mkdir()

    # 2. Run status=failed with valid paired emoji surrogate escape
    fail_dir = tmp_path / "run-fail"
    fail_dir.mkdir()
    fail_managed = _prepare_managed_dir(
        fail_dir,
        include_preflight=True,
        include_run=True,
        preflight_body=preflight_ok,
        run_body=(
            'print(\'{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m",'
            '"status":"failed","reason":"provider_402_quota_stop","detail":"HTTP 402: upstream \\\\ud83d\\\\ude80","requests_made":2}\')\n'
        ),
    )
    fail_bin, fail_events = _install_docker_stub(fail_dir)
    fail_blk = fail_dir / "blk"
    fail_blk.mkdir()

    # 3. Run status=completed with valid paired emoji surrogate escape
    ok_dir = tmp_path / "run-ok"
    ok_dir.mkdir()
    ok_managed = _prepare_managed_dir(
        ok_dir,
        include_preflight=True,
        include_run=True,
        preflight_body=preflight_ok,
        run_body=(
            'print(\'{"connector_id":"tw-finmind-kbar-1m","dataset":"tw_price_1m",'
            '"status":"completed","session_date":"2026-12-09","symbols":1,"enqueued":1,"ran":1,'
            '"reason":"refreshed \\\\ud83d\\\\ude80"}\')\n'
        ),
    )
    ok_bin, ok_events = _install_docker_stub(ok_dir)
    ok_blk = ok_dir / "blk"
    ok_blk.mkdir()

    with _StubSourceIngestServer() as srv:
        p_pre_blk, o_pre_blk = _run_refresh_entrypoint(pre_blk, pre_managed, srv.port, pre_bin, non_blocking=False)
        p_fail_blk, o_fail_blk = _run_refresh_entrypoint(fail_blk, fail_managed, srv.port, fail_bin, non_blocking=False)
        p_ok_blk, o_ok_blk = _run_refresh_entrypoint(ok_blk, ok_managed, srv.port, ok_bin, non_blocking=False)

    assert p_pre_blk.returncode != 0
    assert o_pre_blk is not None
    assert o_pre_blk["status"] == "failed"
    assert o_pre_blk["reason"] == "HTTP 402: upstream 🚀"
    assert o_pre_blk["detail"] == "HTTP 402: upstream 🚀"
    assert "HTTP 402: upstream 🚀" in o_pre_blk["log"]
    assert "provider_402_quota_stop" in o_pre_blk["log"]
    assert [e for e in _events(pre_events) if e["event"] != "resolve_symbols"] == []

    assert p_fail_blk.returncode != 0
    assert o_fail_blk is not None
    assert o_fail_blk["status"] == "failed"
    assert o_fail_blk["reason"] == "provider_402_quota_stop"
    assert o_fail_blk["detail"] == "HTTP 402: upstream 🚀"
    assert o_fail_blk["requests_made"] == 2
    assert "HTTP 402: upstream 🚀" in o_fail_blk["log"]
    fail_posture = _posture_events(_events(fail_events))
    assert len(fail_posture) == 2
    assert fail_posture[1]["event"] == "posture_clear"

    assert p_ok_blk.returncode == 0
    assert o_ok_blk is not None
    assert o_ok_blk["status"] == "completed"
    assert o_ok_blk["reason"] == "refreshed 🚀"
    assert o_ok_blk["log"] == ""
    ok_posture = _posture_events(_events(ok_events))
    assert len(ok_posture) == 2
    assert ok_posture[1]["event"] == "posture_clear"


# --- INTRADAY-KBAR-MISSED-SESSION-20261224 -------------------------------------------------------
# Real owner path: real run.py, real SourceIngestionRuntime app, real intraday store and K2/K3.
# Only the FinMind HTTP read, the clock and the disk probe are replaced.
_CATCH_UP_SYMBOLS = ("0050", "2317", "2330")
_HELD_SESSIONS = ("2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23")


def _kbar_rows(symbol: str, day: str) -> list[dict]:
    start = datetime.fromisoformat(f"{day}T09:00:00")
    return [{"date": day, "minute": (start + timedelta(minutes=i)).strftime("%H:%M:%S"), "stock_id": symbol,
             "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 5} for i in range(271)]


class _CatchUpWorld:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, held=_HELD_SESSIONS) -> None:
        from fastapi.testclient import TestClient

        from services.source_ingestion import intraday_backfill as ib
        from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher, KBarHourlyBudget
        from services.source_ingestion.intraday_store import IntradayStore

        self.now = datetime(2026, 12, 28, 10, 50, tzinfo=timezone.utc)
        self.calls: list[tuple[str, str]] = []
        self.fail: dict[tuple[str, str], BaseException] = {}
        self.empty: set[tuple[str, str]] = set()
        usage = SimpleNamespace(free=1000 * 1024**3)
        self.store = IntradayStore(tmp_path / "intraday", usage_fn=lambda _p: usage)
        for day in held:
            for symbol in _CATCH_UP_SYMBOLS:
                self.store.put_symbol_day(symbol, day, self._stored_rows(symbol, day), raw_envelope={"symbol": symbol})

        monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("INTRADAY_STORE_ROOT", str(tmp_path / "intraday"))
        monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", "source-test-secret")
        monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
        monkeypatch.setenv("FINMIND_API_TOKEN", "finmind-test-token")
        monkeypatch.setenv("SOURCE_INGEST_FRONTIER_BACKOFF_SECONDS", "1")
        monkeypatch.setattr(IntradayStore, "from_env", classmethod(lambda cls, **kw: self.store))
        budget = KBarHourlyBudget(4500)
        monkeypatch.setattr(ib, "shared_kbar_budget", lambda: budget)
        monkeypatch.setattr(ib, "_utc_now", lambda: self.now)

        def fake_fetch(_fetcher, symbol, day):
            self.calls.append((symbol, day))
            if (symbol, day) in self.fail:
                raise self.fail[(symbol, day)]
            rows = [] if (symbol, day) in self.empty else _kbar_rows(symbol, day)
            return {"data": rows}, {"fetched_at": self.now.isoformat().replace("+00:00", "Z")}

        monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch)
        monkeypatch.delitem(sys.modules, "services.source_ingestion.main", raising=False)
        module = importlib.reload(importlib.import_module("services.source_ingestion.main"))
        self.client = TestClient(module.app)
        self.token = module.runtime.controller_token
        # the deployed controller publishes its tenant identity; controller-owned runs require it
        from services.source_ingestion.controller_state import ControllerState, ControllerStateStore

        ControllerStateStore(module.runtime.CONTROLLER_STATE_PATH).save(ControllerState(
            controller_id="kbar-test", controller_name="kbar-test", environment="dev",
            tenant_id="tenant-dev", deployment={}))

    @staticmethod
    def _stored_rows(symbol: str, day: str) -> list[dict]:
        out = []
        for row in _kbar_rows(symbol, day):
            start = datetime.fromisoformat(f"{day}T{row['minute']}+08:00")
            out.append({"symbol": symbol, "session_date": day, "bar_start": start.isoformat(),
                        "bar_end": (start + timedelta(minutes=1)).isoformat(), "open": 100.0, "high": 101.0,
                        "low": 99.0, "close": 100.0, "volume": 5, "fetched_at": f"{day}T10:50:00Z"})
        return out

    def plan(self, session_date: str) -> str:
        from services.source_ingestion.intraday_backfill import print_session_plan

        out = io.StringIO()
        env = {"KBAR_SESSION_DATE": session_date, "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS": ",".join(_CATCH_UP_SYMBOLS)}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            print_session_plan()
        return out.getvalue().strip()

    def run(self, session_date: str = "2026-12-28", *, timeout: str = "900", extra_env: dict | None = None) -> dict:
        def urlopen(req, timeout=None):
            path = "/" + req.full_url.split("://", 1)[1].split("/", 1)[1]
            resp = self.client.request(req.get_method(), path, content=req.data, headers=dict(req.header_items()))
            if resp.status_code >= 400:
                raise urllib.error.HTTPError(req.full_url, resp.status_code, "err", {}, io.BytesIO(resp.content))
            return contextlib.closing(io.BytesIO(resp.content))

        env = {"SOURCE_INGEST_API_URL": "http://runtime.test", "SOURCE_INGEST_CONTROLLER_TOKEN": self.token,
               "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS": ",".join(_CATCH_UP_SYMBOLS),
               "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS": timeout, "KBAR_SESSION_DATE": session_date,
               "KBAR_SESSION_PLAN": self.plan(session_date), **(extra_env or {})}
        real_gmtime = time.gmtime
        gmtime = lambda *a: real_gmtime(*a) if a else real_gmtime(self.now.timestamp())
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", urlopen), \
                mock.patch("time.gmtime", gmtime), contextlib.redirect_stdout(out):
            with pytest.raises(SystemExit):
                exec(compile(REAL_RUN.read_text(encoding="utf-8"), "KBAR_RUN_PY", "exec"), {"__name__": "__kbar__"})
        return json.loads(out.getvalue().strip().splitlines()[-1])


def _by_day(receipt: dict) -> dict[str, tuple[str, str]]:
    return {s["session_date"]: (s["result"], s["reason"]) for s in receipt["sessions"]}


def test_missed_session_is_fetched_by_the_next_refresh_newest_first(tmp_path, monkeypatch):
    world = _CatchUpWorld(tmp_path, monkeypatch)
    receipt = world.run("2026-12-28")

    assert receipt["status"] == "completed" and receipt["session_date"] == "2026-12-28", receipt
    # newest first, then only the missed day: no holiday (12-25), weekend or stored day is requested
    assert world.calls == [(s, d) for d in ("2026-12-28", "2026-12-24") for s in _CATCH_UP_SYMBOLS]
    assert [s["session_date"] for s in receipt["sessions"]] == [
        "2026-12-28", "2026-12-24", "2026-12-23", "2026-12-22", "2026-12-21"]
    assert _by_day(receipt)["2026-12-24"] == ("fetched", "pending_official")
    assert _by_day(receipt)["2026-12-23"] == ("skipped", "already_stored")
    for symbol in _CATCH_UP_SYMBOLS:
        rows = world.store.read_rows(symbol, "2026-12-24")
        assert len(rows) == 271
        assert {r["fetched_at"] for r in rows} == {"2026-12-28T10:50:00Z"}
        # never available as of its own session day: unreconciled bars have no availability time yet
        assert all(not str(r.get("bar_availability_ts") or "").startswith("2026-12-24") for r in rows)
        assert world.store.symbol_day_status(symbol, "2026-12-24") == "accepted"

    again = world.run("2026-12-28")
    assert again["status"] == "completed" and len(world.calls) == 6
    assert _by_day(again)["2026-12-24"] == ("skipped", "already_stored")


def test_quarantined_and_provider_empty_sessions_are_not_fetched_again(tmp_path, monkeypatch):
    world = _CatchUpWorld(tmp_path, monkeypatch, held=("2026-12-21", "2026-12-23"))
    world.empty = {(s, "2026-12-22") for s in _CATCH_UP_SYMBOLS}
    first = world.run("2026-12-28")
    assert first["status"] == "completed", first
    assert world.store.symbol_day_status("0050", "2026-12-22") == "provider_empty"
    world.store.quarantine_symbol_day("0050", "2026-12-23", reason="conflicting_duplicate_minute_bars",
                                      detail={}, incoming_rows=[], raw_envelope={"symbol": "0050"})
    before = len(world.calls)
    second = world.run("2026-12-28")
    assert second["status"] == "completed" and len(world.calls) == before, second


def test_one_failed_late_session_is_reported_and_the_others_still_run(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindFetchError

    world = _CatchUpWorld(tmp_path, monkeypatch, held=("2026-12-21", "2026-12-23"))
    world.fail = {("2317", "2026-12-24"): FinMindFetchError("boom")}
    receipt = world.run("2026-12-28")
    assert receipt["status"] == "failed" and receipt["reason"] == "kbar_catch_up_session_failed", receipt
    days = _by_day(receipt)
    assert days["2026-12-28"][0] == "fetched"
    assert days["2026-12-24"] == ("failed", "kbar_run_failed")
    assert days["2026-12-22"][0] == "fetched", days


def test_failed_newest_session_does_not_hide_the_late_ones(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindFetchError

    world = _CatchUpWorld(tmp_path, monkeypatch)
    world.fail = {("0050", "2026-12-28"): FinMindFetchError("boom")}
    receipt = world.run("2026-12-28")
    assert receipt["status"] == "failed" and receipt["reason"] == "kbar_run_failed", receipt
    assert _by_day(receipt)["2026-12-28"] == ("failed", "kbar_run_failed")
    assert _by_day(receipt)["2026-12-24"][0] == "fetched"


@pytest.mark.parametrize("failing_day", ["2026-12-28", "2026-12-24"])
def test_provider_quota_answer_stops_the_whole_run(tmp_path, monkeypatch, failing_day):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindQuotaError

    world = _CatchUpWorld(tmp_path, monkeypatch, held=("2026-12-21", "2026-12-23"))
    world.fail = {("0050", failing_day): FinMindQuotaError("402")}
    receipt = world.run("2026-12-28")
    assert receipt["status"] == "failed" and receipt["reason"] == "provider_402_quota_stop", receipt
    assert world.calls[-1] == ("0050", failing_day)
    assert _by_day(receipt)["2026-12-22"] == ("skipped", "provider_402_quota_stop")


@pytest.mark.parametrize(("now", "timeout", "reason"), [
    ((11, 6), "900", "broker_window_imminent"),
    ((13, 10), "900", "broker_window_imminent"),
    ((10, 50), "30", "run_timeout_budget"),
])
def test_late_sessions_respect_broker_window_and_run_timeout(tmp_path, monkeypatch, now, timeout, reason):
    world = _CatchUpWorld(tmp_path, monkeypatch)
    world.now = datetime(2026, 12, 28, *now, tzinfo=timezone.utc)
    receipt = world.run("2026-12-28", timeout=timeout)
    assert receipt["status"] == "completed", receipt
    assert world.calls == [(s, "2026-12-28") for s in _CATCH_UP_SYMBOLS]
    assert _by_day(receipt)["2026-12-24"] == ("skipped", reason)


def test_no_further_session_is_queued_once_the_owner_does_not_run_one(tmp_path, monkeypatch):
    world = _CatchUpWorld(tmp_path, monkeypatch)
    real_request = world.client.request

    def request(method, path, **kw):
        if path.endswith("/run-scheduled"):
            return SimpleNamespace(status_code=200, content=json.dumps(
                {"ran": [], "failed": [], "skipped": ["tw-finmind-kbar-1m"]}).encode())
        return real_request(method, path, **kw)

    monkeypatch.setattr(world.client, "request", request)
    receipt = world.run("2026-12-28")
    assert receipt["status"] == "skipped", receipt
    assert _by_day(receipt)["2026-12-24"] == ("skipped", "not_attempted_after:kbar_not_run")


def _enqueue_without_running(world: _CatchUpWorld, day: str) -> None:
    """A job an earlier refresh queued while the owner was cooling and therefore never claimed."""
    real_request = world.client.request

    def request(method, path, **kw):
        if path.endswith("/run-scheduled"):
            return SimpleNamespace(status_code=200, content=json.dumps(
                {"ran": [], "failed": [], "skipped": ["tw-finmind-kbar-1m"]}).encode())
        return real_request(method, path, **kw)

    with mock.patch.object(world.client, "request", request):
        assert world.run(day)["status"] == "skipped"
    time.sleep(1.1)  # the owner orders queued jobs by a whole-second timestamp


def test_repeated_failure_waits_the_receipt_backoff_and_leaves_nothing_queued(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindFetchError

    world = _CatchUpWorld(tmp_path, monkeypatch)
    runtime = sys.modules["services.source_ingestion.main"].runtime
    runtime.FRONTIER_BACKOFF_SECONDS = 3
    monkeypatch.setenv("SOURCE_INGEST_FRONTIER_BACKOFF_SECONDS", "3")
    world.fail = {(s, "2026-12-28"): FinMindFetchError("boom") for s in _CATCH_UP_SYMBOLS}
    # the first refresh has no time for the late session, so nothing succeeds and the failure stays counted
    first = world.run("2026-12-28", timeout="30")
    assert _by_day(first)["2026-12-24"] == ("skipped", "run_timeout_budget"), first
    time.sleep(4)  # the first 3s cooldown is over; the same failure again doubles it to 6s
    waits: list[float] = []
    real_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: (waits.append(s), real_sleep(s)))
    receipt = world.run("2026-12-28")

    assert [w for w in waits if w >= 1] == [8.0], (waits, receipt)
    assert _by_day(receipt)["2026-12-24"][0] == "fetched", receipt
    assert world.store.symbol_day_status("0050", "2026-12-24") == "accepted"
    assert [i for i in runtime.store.list_frontier() if i.status in {"queued", "retry", "running"}] == []


def test_older_queued_job_is_run_and_the_newest_session_still_runs_in_this_refresh(tmp_path, monkeypatch):
    world = _CatchUpWorld(tmp_path, monkeypatch)
    _enqueue_without_running(world, "2026-12-24")
    receipt = world.run("2026-12-28")

    assert receipt["status"] == "completed", receipt
    assert world.calls == [(s, d) for d in ("2026-12-24", "2026-12-28") for s in _CATCH_UP_SYMBOLS]
    assert _by_day(receipt)["2026-12-28"][0] == "fetched"
    assert _by_day(receipt)["2026-12-24"] == ("fetched", "ran_from_earlier_queued_job")


def test_claimed_older_session_is_never_reported_as_the_requested_one(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindFetchError

    world = _CatchUpWorld(tmp_path, monkeypatch)
    _enqueue_without_running(world, "2026-12-24")
    world.fail = {(s, "2026-12-24"): FinMindFetchError("boom") for s in _CATCH_UP_SYMBOLS}
    receipt = world.run("2026-12-28")

    assert receipt["status"] == "failed" and receipt["reason"] == "claimed_session_mismatch", receipt
    assert _by_day(receipt)["2026-12-28"] == ("failed", "claimed_session_mismatch")
    assert _by_day(receipt)["2026-12-24"] == ("skipped", "not_attempted_after:claimed_session_mismatch")
    assert {d for _, d in world.calls} == {"2026-12-24"}


@pytest.mark.parametrize("crosses_while", ["planned_wait", "oversleep"])
def test_cooldown_wait_never_crosses_into_the_broker_window(tmp_path, monkeypatch, crosses_while):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindFetchError

    world = _CatchUpWorld(tmp_path, monkeypatch)
    world.fail = {("0050", "2026-12-28"): FinMindFetchError("boom")}
    waits: list[float] = []

    def sleep(seconds):
        waits.append(seconds)
        world.now = datetime(2026, 12, 28, 11, 6, tzinfo=timezone.utc)

    monkeypatch.setattr(time, "sleep", sleep)
    if crosses_while == "planned_wait":  # 11:04:59 plus the 3s cooldown passes 11:05
        world.now = datetime(2026, 12, 28, 11, 4, 59, tzinfo=timezone.utc)
    receipt = world.run("2026-12-28")

    assert _by_day(receipt)["2026-12-24"] == ("skipped", "broker_window_imminent"), receipt
    assert {d for _, d in world.calls} == {"2026-12-28"}
    assert bool([w for w in waits if w >= 1]) == (crosses_while == "oversleep")


def test_late_session_with_an_official_row_reconciles_at_its_real_time(tmp_path, monkeypatch):
    from services.source_ingestion.intraday_reconcile import read_reconciled_rows
    from services.source_ingestion.tests.test_intraday_volume_basis import _closing_report_line, _write_jsonl

    world = _CatchUpWorld(tmp_path, monkeypatch)
    day = "2026-12-24"
    official_root = tmp_path / "data" / "market_data_store"
    lines = []
    for symbol in _CATCH_UP_SYMBOLS:
        body = {"symbol": symbol, "symbol_canonical": f"{symbol}.TWSE", "date": day, "market": "TWSE",
                "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
                "volume": 271 * 5 * 1000, "available_time": f"{day}T06:30:00Z"}
        lines.append({"metadata": {"body": json.dumps(body)}})
        # sessions from 2026-12-15 take their volume basis from the same-day close capture
        lines.append(_closing_report_line(symbol, day, h=101.0, c=100.0, volume_shares=271 * 5 * 1000,
                                          collector_capture_time=f"{day}T06:40:00Z"))
    _write_jsonl(official_root, day, lines)
    receipt = world.run("2026-12-28")

    assert receipt["status"] == "completed", receipt
    assert _by_day(receipt)[day] == ("fetched", "reconciled")
    for symbol in _CATCH_UP_SYMBOLS:
        rows = read_reconciled_rows(world.store, symbol, day)
        assert len(rows) == 271
        assert {r["fetched_at"] for r in rows} == {"2026-12-28T10:50:00Z"}
        assert {r["bar_availability_ts"] for r in rows} == {"2026-12-28T10:50:00Z"}


@pytest.mark.parametrize("exec_fails", [False, True])
def test_run_reads_the_live_store_plan_from_the_api_container(tmp_path, monkeypatch, exec_fails):
    """No KBAR_SESSION_PLAN: the real run.py asks a docker that runs the real helper against the real store."""
    world = _CatchUpWorld(tmp_path, monkeypatch)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n" + ("exit 1\n" if exec_fails else
        '[[ "$1" == exec ]] || exit 2\nshift\nwhile [[ "$1" == -e ]]; do export "$2"; shift 2; done\n'
        '[[ "$1" == cid-source-ingest && "$2" == python3 ]] || exit 3\nshift 2\n'
        f'PYTHONPATH={ROOT} INTRADAY_STORE_ROOT={tmp_path / "intraday"} exec {sys.executable} "$@"\n'),
        encoding="utf-8")
    docker.chmod(0o755)

    receipt = world.run(extra_env={"KBAR_SESSION_PLAN": "", "KBAR_API_CONTAINER_ID": "cid-source-ingest",
                                   "PATH": f"{bin_dir}:{os.environ['PATH']}"})

    if exec_fails:
        assert (receipt["status"], receipt["reason"]) == ("failed", "kbar_catch_up_plan_unavailable")
        assert receipt["catch_up"] == "plan_error:plan_exec_failed"
        assert {day for _, day in world.calls} == {"2026-12-28"}
    else:
        assert (receipt["status"], receipt["catch_up"]) == ("completed", "ok")
        assert _by_day(receipt)["2026-12-24"][0] == "fetched"
        assert {day for _, day in world.calls} == {"2026-12-28", "2026-12-24"}


@pytest.mark.parametrize("override", ["", '{"sessions": []}'])
def test_shell_hands_the_api_container_id_to_the_run(tmp_path, override):
    """The deploy function passes the container id and leaves a KBAR_SESSION_PLAN override alone."""
    managed = tmp_path / "managed"
    (managed / "scripts").mkdir(parents=True)
    (managed / "scripts" / "finmind_kbar_1m_run.py").write_text(
        "import json, os\nprint(json.dumps({'connector_id': 'tw-finmind-kbar-1m', 'dataset': 'tw_price_1m',"
        " 'status': 'failed', 'reason': 'probe', 'detail': json.dumps([os.environ.get('KBAR_API_CONTAINER_ID'),"
        " os.environ.get('KBAR_SESSION_PLAN', '')])}))\n", encoding="utf-8")
    script = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    functions = script[script.index("_finmind_kbar_1m_guarded_exec() {"):script.index("# Records the call id of this invocation")]
    env = {**os.environ, "PANTHEON_REMOTE_DIR": str(managed), "KBAR_SESSION_DATE": "2026-12-28",
           "SOURCE_INGEST_CONTROLLER_TOKEN": "probe-controller-token"}
    env.pop("KBAR_SESSION_PLAN", None)
    if override:
        env["KBAR_SESSION_PLAN"] = override
    proc = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + functions +
         '\nrun_finmind_kbar_1m_session cid-source-ingest\nprintf "%s" "$KBAR_1M_JSON"'],
        capture_output=True, text=True, timeout=60, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(json.loads(proc.stdout)["detail"]) == ["cid-source-ingest", override]
