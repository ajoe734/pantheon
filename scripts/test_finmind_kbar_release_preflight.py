"""Isolated regression suite for KBar managed-release script checks in deploy_nonprod_vm.sh."""
from __future__ import annotations

import contextlib
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import threading
from pathlib import Path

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
    """Create a stub docker binary recording compose/container events."""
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
    docker_py = f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

events_file = Path({str(events_file)!r})
state = json.loads(Path({str(state_file)!r}).read_text(encoding="utf-8"))
args = sys.argv[1:]

def record(kind, **kw):
    with events_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"event": kind, "args": args, **kw}}) + "\\n")

if args[:1] == ["compose"]:
    rest = args[1:]
    while rest and rest[0] in ("-p", "-f"):
        rest = rest[2:]
    sub = rest[0] if rest else ""
    if sub == "run":
        if "runtime-manager" in rest:
            record("resolve_symbols")
            print(state["symbols"])
            sys.exit(0)
        record("compose_run")
        sys.exit(0)
    if sub == "ps":
        if "source-ingest" in rest:
            print("cid-source-ingest")
        elif "source-ingest-scheduler" in rest:
            print("cid-scheduler")
        elif "source-ingest-agora-projector" in rest:
            print("cid-projector")
        sys.exit(0)
    if sub == "images":
        print(state["compose_image_id"])
        sys.exit(0)
    if sub == "up":
        env_snapshot = {{
            k: os.environ.get(k, "")
            for k in (
                "PANTHEON_EXTERNAL_EGRESS",
                "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS",
                "FINMIND_API_TOKEN",
                "SOURCE_INGEST_BOUNDED_CONNECTOR_ID",
            )
            if k in os.environ
        }}
        record("compose_up", env=env_snapshot)
        sys.exit(0)
    if sub in ("build", "rm"):
        record(f"compose_{{sub}}")
        sys.exit(0)
    if sub == "config":
        if "--format" in rest and "json" in rest:
            print(json.dumps({{"services": {{"source-ingest": {{"image": "pantheon-source-ingest"}}}}}}))
        sys.exit(0)
    record("compose_other")
    sys.exit(0)

if args[:1] == ["image"] and len(args) > 1 and args[1] == "inspect":
    print(state["image_id"])
    sys.exit(0)

if args[:1] == ["ps"]:
    filter_arg = next((a.split("name=^")[-1].rstrip("$") for a in args if "name=^" in a), "")
    if filter_arg:
        print(f"cid-{{filter_arg}}")
    sys.exit(0)

if args[:1] == ["inspect"]:
    fmt = args[2] if len(args) > 2 and args[1] == "--format" else ""
    target = args[-1]
    if "{{{{.Image}}}}" in fmt:
        print(state["image_id"])
    elif "{{{{.Id}}}}" in fmt:
        print("sha256:" + "b" * 64)
    elif "org.opencontainers.image.revision" in fmt:
        print("abc123")
    elif "Config.Env" in fmt:
        if target == "cid-scheduler":
            print(json.dumps(state["scheduler_env"]))
        else:
            print(json.dumps(state["container_env"]))
    elif "State.Status" in fmt:
        print("exited")
    elif "State.ExitCode" in fmt:
        print("0")
    sys.exit(0)

if args[:1] == ["exec"]:
    cmd = " ".join(args[1:])
    record("docker_exec", cmd=cmd)
    if "controller_token" in cmd:
        print(state["controller_token"])
    sys.exit(0)

if args[:1] == ["cp"] and state.get("with_official_readback"):
    record("docker_cp")
    Path(args[2]).write_text(json.dumps({{
        "row1": {{
            "connectorId": "tw-twse-tpex-official-market",
            "ingestRunId": "run-1",
            "sourceId": "src-1",
            "asOf": "2026-12-09T08:00:00Z",
            "freshness": {{"sourceTimestamp": "2026-12-09T08:00:00Z", "sourceTimeStatus": "valid", "status": "fresh", "stale": False}},
        }}
    }}), encoding="utf-8")
    sys.exit(0)

if args[:1] in (["stop"], ["start"], ["rm"]):
    record(f"docker_{{args[0]}}")
    sys.exit(0)

record("docker_other")
sys.exit(0)
"""
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(docker_py, encoding="utf-8")
    docker_bin.chmod(0o755)
    for remote_cmd in ("ssh", "gcloud"):
        stub = bin_dir / remote_cmd
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"with Path({str(events_file)!r}).open('a', encoding='utf-8') as fh:\n"
            f"    fh.write(json.dumps({{'event': 'unexpected_remote_cmd', 'cmd': {remote_cmd!r}, 'args': sys.argv[1:]}}) + '\\n')\n"
            "sys.exit(99)\n",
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
    try:
        with _StubSourceIngestServer() as srv:
            proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
            proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)
    finally:
        if kind == "unreadable" and target.exists():
            target.chmod(0o644)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_script_unusable"
        assert outcome["reason"] != "managed_release_missing_kbar_scripts"
        assert target_name in outcome["reason"]
        assert target_name in outcome["detail"]
    assert [r["path"] for r in srv.requests] == ["/readyz", "/readyz"]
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
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == expected_error_code
        assert expected_snippet in outcome["reason"]
        assert expected_snippet in outcome["detail"]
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
    # Bounded runtime was entered and restored cleanly for each run.
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[0]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 2
    assert up_events[0]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert up_events[0]["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == ALLOWED_HOSTS
    assert up_events[0]["env"]["FINMIND_API_TOKEN"] == "finmind-secret-token-9999"
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


def test_scripts_dir_not_a_directory_fails_closed_with_enotdir(tmp_path: Path) -> None:
    managed = _prepare_managed_dir(tmp_path, include_preflight=True, include_run=True)
    scripts_dir = managed / "scripts"
    shutil.rmtree(scripts_dir)
    scripts_dir.write_text("not-a-dir\n", encoding="utf-8")
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_script_unusable"
        assert outcome["reason"] != "managed_release_missing_kbar_scripts"
        assert "ENOTDIR" in outcome["detail"]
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
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = f"import json\nprint(json.dumps({receipt_payload!r}))\n"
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
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert "invalid identity" in outcome["detail"]
        assert outcome["log"].strip() != ""
    assert "/api/source-ingest/run-scheduled" not in [r["path"] for r in srv.requests]
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_preflight_invalid_output"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert "invalid identity" in outcome["detail"]
        assert outcome["log"].strip() != ""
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
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == expected_error_code
        assert "no_output" not in outcome["reason"]
        assert "not valid UTF-8" in outcome["detail"]
        assert "not valid UTF-8" in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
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
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == expected_reason
        assert "not valid UTF-8" in outcome["detail"]
        assert "not valid UTF-8" in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "stub-controller-token-xyz" not in dumped
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
        **receipt_patch,
    }
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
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
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert expected_snippet in outcome["detail"]
        if receipt_patch == {"ran": 0}:
            assert "ran=0" in outcome["detail"]
        elif receipt_patch == {"symbols": 0}:
            assert "symbols=0" in outcome["detail"]
        elif receipt_patch == {"enqueued": 0}:
            assert "enqueued=0" in outcome["detail"]
        assert outcome["log"].strip() != ""
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer() as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode != 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_preflight_invalid_output"
        assert "non-finite" in outcome["detail"]
        assert "non-finite" in outcome["log"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


@pytest.mark.parametrize(
    "run_raw",
    [
        json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": 1, "ran": float("nan")}),
        json.dumps({"connector_id": CONNECTOR_ID, "dataset": DATASET, "status": "completed", "reason": "refreshed", "session_date": "2026-12-09", "symbols": 2, "enqueued": float("-inf"), "ran": 1}),
    ],
)
def test_non_finite_json_values_rejected_on_run(tmp_path: Path, run_raw: str) -> None:
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = f"print({run_raw!r})\n"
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
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert "non-finite" in outcome["detail"]
        assert "non-finite" in outcome["log"]
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


@pytest.mark.parametrize(
    ("preflight_body", "expected_error_code", "expected_snippet"),
    [
        (
            "import json\nprint(json.dumps({'status': 'x' * 135000}))\n",
            "kbar_preflight_invalid_output",
            "invalid status",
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
        ),
    ],
)
def test_oversized_preflight_outputs_stay_bounded_redacted_and_write_outcome(
    tmp_path: Path,
    preflight_body: str,
    expected_error_code: str | None,
    expected_snippet: str,
) -> None:
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body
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
    ("run_body", "expected_reason", "expected_snippet"),
    [
        (
            "import json\nprint(json.dumps({'status': 'x' * 135000}))\n",
            "kbar_1m_run_invalid_receipt",
            "invalid status",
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
        ),
    ],
)
def test_oversized_run_outputs_stay_bounded_redacted_and_write_outcome(
    tmp_path: Path,
    run_body: str,
    expected_reason: str,
    expected_snippet: str,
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
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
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
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
    preflight_body = f"import json\nprint(json.dumps({preflight_payload!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=None
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=True, bounded_runtime_run=bounded_runtime_run
        )
        proc_blk, out_blk = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=False, bounded_runtime_run=bounded_runtime_run
        )

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_preflight_invalid_output"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert expected_snippet in outcome["detail"]
        assert expected_snippet in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "secret-jwt-abc" not in dumped
    assert [r["path"] for r in srv.requests] == ["/readyz", "/readyz"]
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
        **receipt_patch,
    }
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert expected_snippet in outcome["detail"]
        assert expected_snippet in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "stub-controller-token-xyz" not in dumped
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
    preflight_body = f"print({preflight_raw!r})\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=None
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=True, bounded_runtime_run=bounded_runtime_run
        )
        proc_blk, out_blk = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=False, bounded_runtime_run=bounded_runtime_run
        )

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_preflight_invalid_output"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert outcome["requests_made"] == 0
        assert "duplicate JSON key" in outcome["detail"]
        assert "duplicate JSON key" in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "secret-jwt-abc" not in dumped
    assert [r["path"] for r in srv.requests] == ["/readyz", "/readyz"]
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
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = f"print({run_raw!r})\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert "requests_made" not in outcome
        assert "duplicate JSON key" in outcome["detail"]
        assert "duplicate JSON key" in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "stub-controller-token-xyz" not in dumped
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = f"print({run_raw!r})\nraise SystemExit(1)\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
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
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
    preflight_body = f"import sys\nsys.stdout.write({preflight_raw!r})\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=None
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=True, bounded_runtime_run=bounded_runtime_run
        )
        proc_blk, out_blk = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=False, bounded_runtime_run=bounded_runtime_run
        )

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_preflight_invalid_output"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert outcome["requests_made"] == 0
        assert "invalid JSON" in outcome["detail"]
        assert "invalid JSON" in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "Bearer tok" not in dumped
    assert [r["path"] for r in srv.requests] == ["/readyz", "/readyz"]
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
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = f"import sys\nsys.stdout.write({run_raw!r})\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert "requests_made" not in outcome
        assert "invalid JSON" in outcome["detail"]
        assert "invalid JSON" in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "stub-controller-token-xyz" not in dumped
        assert "Bearer tok" not in dumped
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = f"import sys\nsys.stdout.write({run_raw!r})\nraise SystemExit(1)\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "kbar_1m_run_failed_rc_1"
        assert outcome["exit_code"] == 1
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert "requests_made" not in outcome
        assert outcome["log"].strip() != ""
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "completed"
        assert outcome["session_date"] == "2026-12-09"
        assert outcome["symbols"] == 2
        assert outcome["enqueued"] == 1
        assert outcome["ran"] == 1
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "completed"
        assert outcome["reason"] == "refreshed"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert outcome["session_date"] == "2026-12-09"
        assert outcome["symbols"] == 2
        assert outcome["enqueued"] == 1
        assert outcome["ran"] == 1
        assert outcome["intraday_status"] == "completed"
        assert outcome["requests_made"] == 3
        assert sum(1 for k in outcome if k.startswith("m")) <= 22
        assert len([k for k in outcome if k != "log"]) <= 32
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "Bearer tok" not in dumped
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
        proc_a_nb, out_a_nb = _run_refresh_entrypoint(dir_a, managed_a, srv_a.port, bin_a, non_blocking=True)
        proc_a_blk, out_a_blk = _run_refresh_entrypoint(dir_a, managed_a, srv_a.port, bin_a, non_blocking=False)

    assert proc_a_nb.returncode == 0
    assert proc_a_blk.returncode == 0
    for outcome in (out_a_nb, out_a_blk):
        assert outcome is not None
        assert outcome["status"] == "completed"
        assert outcome["session_date"] == "2026-12-09"
    assert any(r["path"] == "/api/source-ingest/run-scheduled" for r in srv_a.requests)
    assert len([e for e in _events(events_a) if e["event"] == "compose_up"]) == 4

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
        proc_b_nb, out_b_nb = _run_refresh_entrypoint(dir_b, managed_b, srv_b.port, bin_b, non_blocking=True)
        proc_b_blk, out_b_blk = _run_refresh_entrypoint(dir_b, managed_b, srv_b.port, bin_b, non_blocking=False)

    assert proc_b_nb.returncode == 0
    assert proc_b_blk.returncode == 1
    for outcome in (out_b_nb, out_b_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert outcome["reason"] == "provider_402_quota_stop"
        assert outcome["detail"] == "HTTP 402"
        assert outcome["error_code"] == "quota_stop"
        assert outcome["requests_made"] == 4
        assert outcome["symbols"] == 2
        assert sum(1 for k in outcome if k.startswith("m")) <= 24
        assert len([k for k in outcome if k != "log"]) <= 32
    events = _events(events_b)
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
    preflight_body = f"import json\nprint(json.dumps({preflight_payload!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_body, run_body=None
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=True, bounded_runtime_run=bounded_runtime_run
        )
        proc_blk, out_blk = _run_refresh_entrypoint(
            tmp_path, managed, srv.port, bin_dir, non_blocking=False, bounded_runtime_run=bounded_runtime_run
        )

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_preflight_invalid_output"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert outcome["requests_made"] == 0
        assert expected_snippet in outcome["detail"]
        assert expected_snippet in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "secret-jwt-abc" not in dumped
    assert [r["path"] for r in srv.requests] == ["/readyz", "/readyz"]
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
    preflight_ok = (
        "import json\n"
        f"print(json.dumps({{'status': 'proceed', 'session_date': '2026-12-09', "
        f"'connector_id': {CONNECTOR_ID!r}, 'dataset': {DATASET!r}}}))\n"
    )
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    nb_state = tmp_path / "state-nb"
    blk_state = tmp_path / "state-blk"
    nb_state.mkdir()
    blk_state.mkdir()
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(
            tmp_path,
            managed,
            srv.port,
            bin_dir,
            non_blocking=True,
            bounded_runtime_run=bounded_runtime_run,
            extra_env={"BOUNDED_RUNTIME_STATE_ROOT": str(nb_state)},
        )
        proc_blk, out_blk = _run_refresh_entrypoint(
            tmp_path,
            managed,
            srv.port,
            bin_dir,
            non_blocking=False,
            bounded_runtime_run=bounded_runtime_run,
            extra_env={"BOUNDED_RUNTIME_STATE_ROOT": str(blk_state)},
        )

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 1
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert "requests_made" not in outcome
        assert expected_snippet in outcome["detail"]
        assert expected_snippet in outcome["log"]
        assert outcome["log"].strip() != ""
        dumped = json.dumps(outcome)
        assert "finmind-secret-token-9999" not in dumped
        assert "stub-controller-token-xyz" not in dumped
        assert "Bearer tok" not in dumped
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    if bounded_runtime_run:
        assert len(up_events) == 2
        assert up_events[0]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
        assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
        assert (nb_state / f"pantheon-bounded-runtime-{TEST_REFRESH_RUN_ID}" / "state.env").is_file()
        assert (blk_state / f"pantheon-bounded-runtime-{TEST_REFRESH_RUN_ID}" / "state.env").is_file()
    else:
        assert len(up_events) == 4
        assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
        assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
        assert len([e for e in events if e["event"] == "docker_start"]) == 2


@pytest.mark.parametrize("exit_code_patch", [{}, {"exit_code": 0}])
@pytest.mark.parametrize("bounded_runtime_run", [False, True])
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
    bin_dir, events_file = _install_docker_stub(tmp_path)
    nb_state = tmp_path / "state-nb"
    blk_state = tmp_path / "state-blk"
    nb_state.mkdir()
    blk_state.mkdir()
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(
            tmp_path,
            managed,
            srv.port,
            bin_dir,
            non_blocking=True,
            bounded_runtime_run=bounded_runtime_run,
            extra_env={"BOUNDED_RUNTIME_STATE_ROOT": str(nb_state)},
        )
        proc_blk, out_blk = _run_refresh_entrypoint(
            tmp_path,
            managed,
            srv.port,
            bin_dir,
            non_blocking=False,
            bounded_runtime_run=bounded_runtime_run,
            extra_env={"BOUNDED_RUNTIME_STATE_ROOT": str(blk_state)},
        )

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "completed"
        assert outcome["reason"] == "refreshed"
        assert outcome["session_date"] == "2026-12-09"
        assert outcome["symbols"] == 2
        assert outcome["enqueued"] == 1
        assert outcome["ran"] == 1
    assert len([r for r in srv.requests if r["path"] == "/api/source-ingest/run-scheduled"]) == 2
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    if bounded_runtime_run:
        assert len(up_events) == 2
        assert (nb_state / f"pantheon-bounded-runtime-{TEST_REFRESH_RUN_ID}" / "state.env").is_file()
        assert (blk_state / f"pantheon-bounded-runtime-{TEST_REFRESH_RUN_ID}" / "state.env").is_file()
    else:
        assert len(up_events) == 4
        assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
        assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
        assert len([e for e in events if e["event"] == "docker_start"]) == 2


@pytest.mark.parametrize("exit_code_patch", [{}, {"exit_code": 0}])
@pytest.mark.parametrize("run_status", ["completed", "skipped"])
def test_run_absent_or_zero_exit_code_succeeds_and_restores_steady(
    tmp_path: Path,
    exit_code_patch: dict[str, object],
    run_status: str,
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
    run_body = f"import json\nprint(json.dumps({receipt!r}))\n"
    managed = _prepare_managed_dir(
        tmp_path, include_preflight=True, include_run=True, preflight_body=preflight_ok, run_body=run_body
    )
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == run_status
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
    events = _events(events_file)
    up_events = [e for e in events if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert len([e for e in events if e["event"] == "docker_start"]) == 2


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
    bin_dir, events_file = _install_docker_stub(tmp_path)
    with _StubSourceIngestServer(complete_kbar_flow=True) as srv:
        proc_nb, out_nb = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=True)
        proc_blk, out_blk = _run_refresh_entrypoint(tmp_path, managed, srv.port, bin_dir, non_blocking=False)

    assert proc_nb.returncode == 0
    assert proc_blk.returncode == 0
    for outcome in (out_nb, out_blk):
        assert outcome is not None
        assert outcome["status"] == "skipped"
        assert outcome["reason"] == "weekend"
    assert [r["path"] for r in srv.requests] == ["/readyz", "/readyz"]
    assert [e for e in _events(events_file) if e["event"] != "resolve_symbols"] == []


def test_write_bounded_refresh_outcome_streams_base_json_without_mktemp() -> None:
    script_text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    writer = script_text.split("  write_bounded_refresh_outcome() {", 1)[1].split(
        "  handle_pre_mutation_refresh_exit() {", 1
    )[0]
    assert "mktemp" not in writer
    assert "3< <(printf '%s' \"${base_json}\")" in writer
    assert "os.fdopen(3," in writer


@pytest.mark.parametrize("outer_ssh_host", ["offline.invalid", "35.194.154.62"])
@pytest.mark.parametrize("bounded_runtime_run", [False, True])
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
        assert len(raw_bytes) <= 21504
        assert b"finmind-secret-token-9999" not in raw_bytes
        assert outcome["status"] == "failed"
        assert outcome["error_code"] == "kbar_preflight_execution_failed"
        assert "KBar preflight execution failed (rc=2):" in outcome["reason"]
        assert 0 < len(outcome["log"].encode("utf-8")) <= 4096
        assert len(json.dumps(outcome["log"])) - 2 <= 4096
        assert len(json.dumps(outcome["detail"])) - 2 <= 512
        assert len(json.dumps(outcome["reason"])) - 2 <= 512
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
        assert len(raw_bytes) <= 21504
        assert b"finmind-secret-token-9999" not in raw_bytes
        assert b"stub-controller-token-xyz" not in raw_bytes
        assert outcome["status"] == "failed"
        assert "requests_made" not in outcome
        assert 0 < len(outcome["log"].encode("utf-8")) <= 4096
        assert len(json.dumps(outcome["log"])) - 2 <= 4096
        assert len(json.dumps(outcome["detail"])) - 2 <= 512
        assert len(json.dumps(outcome["reason"])) - 2 <= 240
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
        assert len(raw_bytes) <= 21504
        assert outcome["status"] == "failed"
        assert outcome["connector_id"] == CONNECTOR_ID
        assert outcome["dataset"] == DATASET
        assert 0 < len(outcome["log"].encode("utf-8")) <= 4096
        assert len(json.dumps(outcome["log"])) - 2 <= 4096
        assert len(json.dumps(outcome["detail"])) - 2 <= 512
        assert len(json.dumps(outcome["reason"])) - 2 <= (512 if target_mode == "preflight" else 240)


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
        assert b"stub-controller-token-xyz" not in raw_bytes
        assert b"finmind-secret-token-9999" not in raw_bytes
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "kbar_1m_run_invalid_receipt"
        assert "requests_made" not in outcome
        assert "invalid UTF-8" in outcome["detail"]
        assert "provider_402_quota_stop" in outcome["detail"]
        assert "HTTP 402: upstream" in outcome["detail"]
        assert 0 < len(outcome["log"].encode("utf-8")) <= 4096
        assert "invalid UTF-8" in outcome["log"]
        assert "provider_402_quota_stop" in outcome["log"]
        assert "HTTP 402: upstream" in outcome["log"]
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
    up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
    assert len(up_events) == 4
    assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
        up_events = [e for e in _events(events_file) if e["event"] == "compose_up"]
        assert len(up_events) == 4
        assert up_events[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
        assert up_events[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"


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
    pre_nb, pre_blk = pre_dir / "nb", pre_dir / "blk"
    pre_nb.mkdir()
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
    fail_nb, fail_blk = fail_dir / "nb", fail_dir / "blk"
    fail_nb.mkdir()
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
    ok_nb, ok_blk = ok_dir / "nb", ok_dir / "blk"
    ok_nb.mkdir()
    ok_blk.mkdir()

    with _StubSourceIngestServer() as srv:
        p_pre_nb, o_pre_nb = _run_refresh_entrypoint(pre_nb, pre_managed, srv.port, pre_bin, non_blocking=True)
        p_pre_blk, o_pre_blk = _run_refresh_entrypoint(pre_blk, pre_managed, srv.port, pre_bin, non_blocking=False)
        p_fail_nb, o_fail_nb = _run_refresh_entrypoint(fail_nb, fail_managed, srv.port, fail_bin, non_blocking=True)
        p_fail_blk, o_fail_blk = _run_refresh_entrypoint(fail_blk, fail_managed, srv.port, fail_bin, non_blocking=False)
        p_ok_nb, o_ok_nb = _run_refresh_entrypoint(ok_nb, ok_managed, srv.port, ok_bin, non_blocking=True)
        p_ok_blk, o_ok_blk = _run_refresh_entrypoint(ok_blk, ok_managed, srv.port, ok_bin, non_blocking=False)

    assert p_pre_nb.returncode == 0
    assert p_pre_blk.returncode != 0
    for outcome in (o_pre_nb, o_pre_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "HTTP 402: upstream 🚀"
        assert outcome["detail"] == "HTTP 402: upstream 🚀"
        assert "HTTP 402: upstream 🚀" in outcome["log"]
        assert "provider_402_quota_stop" in outcome["log"]
    assert [e for e in _events(pre_events) if e["event"] != "resolve_symbols"] == []

    assert p_fail_nb.returncode == 0
    assert p_fail_blk.returncode != 0
    for outcome in (o_fail_nb, o_fail_blk):
        assert outcome is not None
        assert outcome["status"] == "failed"
        assert outcome["reason"] == "provider_402_quota_stop"
        assert outcome["detail"] == "HTTP 402: upstream 🚀"
        assert outcome["requests_made"] == 2
        assert "HTTP 402: upstream 🚀" in outcome["log"]
    fail_up = [e for e in _events(fail_events) if e["event"] == "compose_up"]
    assert len(fail_up) == 4
    assert fail_up[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert fail_up[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"

    assert p_ok_nb.returncode == 0
    assert p_ok_blk.returncode == 0
    for outcome in (o_ok_nb, o_ok_blk):
        assert outcome is not None
        assert outcome["status"] == "completed"
        assert outcome["reason"] == "refreshed 🚀"
        assert outcome["log"] == ""
    ok_up = [e for e in _events(ok_events) if e["event"] == "compose_up"]
    assert len(ok_up) == 4
    assert ok_up[1]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
    assert ok_up[3]["env"]["PANTHEON_EXTERNAL_EGRESS"] == "deny"
