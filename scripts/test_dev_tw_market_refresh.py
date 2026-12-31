from __future__ import annotations

import gzip
import hashlib
import json
import io
import os
import re
import shutil
import subprocess
import sys
import threading
import tempfile
import time as time_mod
from types import SimpleNamespace
import urllib.error
import urllib.parse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch, MagicMock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "dev-tw-market-refresh.yml"
DEPLOY_SCRIPT = ROOT / "scripts" / "deploy_nonprod_vm.sh"

_DEPLOY_SCRIPT_TEXT_CACHE: str | None = None
_COMPILED_HEREDOCS: dict[tuple[str, str], Any] = {}


@pytest.fixture(autouse=True, scope="module")
def _child_bytecode_cache(tmp_path_factory):
    """Let the many child interpreters reuse bytecode, in a run-private directory.

    With bytecode writing disabled in the environment, a clean checkout recompiles every imported module in
    every embedded ``python3`` of the deploy script, which alone pushed this file past its 600s limit.
    """
    with patch.dict(os.environ, {"PYTHONPYCACHEPREFIX": str(tmp_path_factory.mktemp("pycache"))}):
        os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
        yield


def _deploy_script_text() -> str:
    global _DEPLOY_SCRIPT_TEXT_CACHE
    if _DEPLOY_SCRIPT_TEXT_CACHE is None:
        _DEPLOY_SCRIPT_TEXT_CACHE = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    return _DEPLOY_SCRIPT_TEXT_CACHE


def _exec_embedded_python(
    code: str,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    label: str = "<embedded>",
    fixed_now: str | None = None,
) -> Any:
    """Execute an embedded heredoc in-process with isolated env, argv, stdio, and optional fixed clock."""
    import builtins
    import types

    key = (label, code)
    compiled = _COMPILED_HEREDOCS.get(key)
    if compiled is None:
        compiled = compile(code, label, "exec")
        _COMPILED_HEREDOCS[key] = compiled
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    globals_ns: dict[str, Any] = {"__name__": "__main__"}
    if fixed_now is not None:
        import datetime as _dt_mod

        fixed_dt = _dt_mod.datetime.fromisoformat(fixed_now.replace("Z", "+00:00"))

        class _FixedDateTime(_dt_mod.datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_dt.astimezone(tz) if tz is not None else fixed_dt.replace(tzinfo=None)

        dt_proxy = types.ModuleType("datetime")
        dt_proxy.__dict__.update(_dt_mod.__dict__)
        dt_proxy.datetime = _FixedDateTime  # type: ignore[attr-defined]
        orig_import = builtins.__import__

        def _fake_import(name, globs=None, locs=None, fromlist=(), level=0):
            if name == "datetime" and level == 0:
                return dt_proxy
            return orig_import(name, globs, locs, fromlist, level)

        ns_builtins = dict(builtins.__dict__)
        ns_builtins["__import__"] = _fake_import
        globals_ns["__builtins__"] = ns_builtins

    rc = 0
    env_ctx = patch.dict(os.environ, env, clear=False) if env is not None else patch.dict(os.environ, {}, clear=False)
    with env_ctx, patch.object(sys, "argv", [label, *argv]), redirect_stdout(stdout_buf), patch.object(sys, "stderr", stderr_buf):
        try:
            exec(compiled, globals_ns)
        except SystemExit as exc:
            if exc.code is None:
                rc = 0
            elif isinstance(exc.code, bool):
                rc = int(exc.code)
            elif isinstance(exc.code, int):
                rc = exc.code
            else:
                stderr_buf.write(str(exc.code) + "\n")
                rc = 1
    return types.SimpleNamespace(returncode=rc, stdout=stdout_buf.getvalue(), stderr=stderr_buf.getvalue())


def test_workflow_file_exists_and_parses():
    assert WORKFLOW_PATH.exists(), f"Workflow file missing: {WORKFLOW_PATH}"
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert data.get("name") == "Dev Taiwan Market Daily Refresh"


def test_workflow_triggers():
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    on = data.get("on") or data.get(True)  # YAML true can map to True
    assert on is not None, "Missing 'on' trigger specification in workflow"

    # Schedule trigger: 07:00 UTC (15:00 Asia/Taipei) on trading days (Monday to Friday)
    schedule = on.get("schedule")
    assert schedule is not None, "Missing schedule trigger"
    cron_exprs = [item.get("cron") for item in schedule if isinstance(item, dict)]
    assert "0 7 * * 1-5" in cron_exprs, f"Expected cron '0 7 * * 1-5', got: {cron_exprs}"

    # workflow_dispatch trigger with force and broker_window boolean inputs
    wf_dispatch = on.get("workflow_dispatch")
    assert wf_dispatch is not None, "Missing workflow_dispatch trigger"
    inputs = wf_dispatch.get("inputs") or {}
    assert "force" in inputs, "workflow_dispatch must declare 'force' input"
    force_input = inputs["force"]
    assert force_input.get("type") == "boolean", f"force input must be boolean, got {force_input}"
    assert force_input.get("default") is False, f"force default must be false, got {force_input}"
    assert "broker_window" in inputs, "workflow_dispatch must declare 'broker_window' input"
    bw_input = inputs["broker_window"]
    assert bw_input.get("type") == "boolean", f"broker_window input must be boolean, got {bw_input}"
    assert bw_input.get("default") is False, f"broker_window default must be false, got {bw_input}"


def _eval_gha_expr(expr: str, *, event_name: str, schedule: str | None, broker_window: bool = False, refresh_slot: str | None = None, broker_preflight_complete: str = "false", broker_window_open: str = "true") -> Any:
    """Evaluate a restricted GitHub Actions expression using Python boolean/short-circuit rules."""
    raw = str(expr).strip()
    if raw.startswith("${{") and raw.endswith("}}"):
        raw = raw[3:-2].strip()
    env_map = {"REFRESH_SLOT": refresh_slot if refresh_slot is not None else ""}
    github_map = {"event_name": event_name, "event": {"schedule": schedule}}
    inputs_map = {"broker_window": broker_window}
    steps_map = {
        "broker_preflight": {"outputs": {"complete": broker_preflight_complete}},
        "plan": {"outputs": {"broker_window_open": broker_window_open}},
    }

    class _AttrDict(dict):
        def __getattr__(self, item: str) -> Any:
            val = self.get(item)
            return _AttrDict(val) if isinstance(val, dict) else val

    py_expr = raw.replace("&&", " and ").replace("||", " or ")
    return eval(
        py_expr,
        {"__builtins__": {}},
        {
            "github": _AttrDict(github_map),
            "inputs": _AttrDict(inputs_map),
            "env": _AttrDict(env_map),
            "steps": _AttrDict(steps_map),
        },
    )


def test_finmind_refresh_skipped_before_broker_publication_crons():
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    job = data["jobs"]["refresh"]
    slot_expr = str(job["env"]["REFRESH_SLOT"])
    steps = job["steps"]
    fm = next(s for s in steps if s.get("id") == "finmind_refresh")
    cond = str(fm.get("if") or "")

    def runs(schedule, broker_window_open="true", *, broker_window=False):
        event_name = "workflow_dispatch" if schedule in (None, "") else "schedule"
        slot = _eval_gha_expr(slot_expr, event_name=event_name, schedule=schedule, broker_window=broker_window)
        return bool(
            _eval_gha_expr(
                cond,
                event_name=event_name,
                schedule=schedule,
                broker_window=broker_window,
                refresh_slot=slot,
                broker_window_open=broker_window_open,
            )
        )

    for schedule in ("0 7 * * 1-5", "0 8 * * 1-5", "30 10 * * 1-5", "30 12 * * 1-5"):
        assert not runs(schedule, "true")
        assert not runs(schedule, "false")
    assert runs("", "true", broker_window=True)
    assert not runs("", "false", broker_window=True)
    assert runs("", "true", broker_window=False)  # ordinary dispatch keeps the short profile when window allows
    assert not runs("", "false", broker_window=False)  # suppressed in quiet/market windows without blocking normal refresh


def test_workflow_strict_absence_of_hardcoded_ips_and_fallbacks():
    content = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "34.81.52.222" not in content, "Workflow must not contain hardcoded IP 34.81.52.222"
    assert "35.201.239.38" not in content, "Workflow must not contain legacy dev IP"
    assert "35.201.204.12" not in content, "Workflow must not contain legacy dev IP"
    assert "34.81.75.241" not in content, "Workflow must not contain legacy dev IP"
    assert not re.search(r"vars\.DEV_DEPLOY_SSH_HOST\s*\|\|", content), "Workflow must fail closed without IP fallback"
    assert not re.search(r"vars\.DEV_REMOTE_DIR\s*\|\|", content), "Workflow must fail closed without directory fallback"
    assert not re.search(r"/home/lupin", content), "Workflow must not reference legacy /home/lupin"


def test_workflow_variables_and_remote_execution():
    content = WORKFLOW_PATH.read_text(encoding="utf-8")
    required_vars = [
        "DEV_DEPLOY_SSH_HOST",
        "NONPROD_REMOTE_USER",
        "DEV_DEPLOY_SSH_KNOWN_HOSTS",
        "DEV_DEPLOY_SSH_PRIVATE_KEY",
    ]
    for var in required_vars:
        assert var in content, f"Workflow must reference § 3.1 variable/secret: {var}"

    assert "scripts/dev_vm_ssh.sh prepare" in content, "Workflow must prepare SSH credentials via dev_vm_ssh.sh"
    assert "./scripts/deploy_nonprod_vm.sh --refresh-only" in content, (
        "Workflow must invoke deploy_nonprod_vm.sh with --refresh-only"
    )
    assert "--force" in content, "Workflow must propagate force argument to deploy_nonprod_vm.sh"


def test_no_second_script_created():
    second_script = ROOT / "scripts" / "run_dev_bounded_source_refresh.sh"
    assert not second_script.exists(), (
        f"Design requires reusing deploy_nonprod_vm.sh --refresh-only; {second_script} must not exist"
    )


def test_deploy_script_help_includes_refresh_only_options():
    content = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "--refresh-only" in content, "deploy_nonprod_vm.sh must expose --refresh-only"
    assert "--force" in content, "deploy_nonprod_vm.sh must expose --force"
    assert "--output" in content, "deploy_nonprod_vm.sh must expose --output"


def test_deploy_script_refresh_only_argument_parsing():
    content = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "--refresh-only) REFRESH_ONLY=true" in content or "--refresh-only)" in content
    assert 'execute_bounded_source_refresh_entrypoint "${FORCE_REFRESH:-false}"' in content


class _MockSourceIngestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        state_file = getattr(self.server, "state_file", None)
        state = json.loads(state_file.read_text(encoding="utf-8")) if (state_file and state_file.exists()) else {}
        if self.path == "/readyz":
            failures = state.get("readiness_failures_remaining", 0)
            restore_always_fails = bool(
                state.get("readiness_fails_on_restore")
                and state.get("posture_cleared")
            )
            status = 503 if failures or state.get("readiness_always_fails") or restore_always_fails else 200
            state["readiness_failures_remaining"] = max(0, failures - 1)
            state_file.write_text(json.dumps(state), encoding="utf-8")
            with self.server.events_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"event": "readyz", "status": status}) + "\n")
            self.send_response(status)
            self.end_headers()
            # Match foundation.health: HTTP status and the JSON verdict are one contract.
            self.wfile.write(json.dumps({
                "status": "ok" if status == 200 else "degraded",
                "live": True,
                "ready": status == 200,
                "dependencies": {} if status == 200 else {"snapshot_lookup": {"status": "degraded", "warm": False}},
            }).encode())
        elif self.path.startswith("/api/source-ingest/snapshots/latest"):
            import urllib.parse
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            sym = (qs.get("symbol") or [""])[0].strip()
            snapshots = state.get("snapshots") or state.get("latest_snapshots") or {}
            snap = snapshots.get(sym) if sym in snapshots else snapshots.get(sym.upper())
            if snap is not None:
                body = json.dumps(snap).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error": "not found"}')
        elif self.path.startswith("/api/source-ingest/receipts"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            receipts = state.get("receipts")
            if receipts is None:
                receipts = [{
                    "connector_id": "tw-twse-tpex-official-market",
                    "status": "completed",
                    "typed_failure": None,
                    "source_timestamp": "2026-10-06T12:00:00Z",
                    "source_timestamp_status": "valid",
                    "created_at": "2030-01-01T00:00:00Z",
                    "finished_at": "2030-01-01T00:00:00Z",
                    "ingest_run_id": "run-1"
                }]
            self.wfile.write(json.dumps({"receipts": receipts}).encode("utf-8"))
        elif self.path.startswith("/api/source-ingest/controller/readback"):
            with self.server.events_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"event": "connector_readback"}) + "\n")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            dlq = state.get("dlq_entries") or []
            total_dlq = len(dlq)
            unresolved = sum(1 for e in dlq if e.get("status") in ("pending", "replay_failed", "schema_rejected"))
            connectors = state.get("readback_connectors")
            if connectors is None:
                connectors = [{
                    "connector_id": "tw-twse-tpex-official-market",
                    "freshness": {
                        "latest_receipt": {"ingest_run_id": "run-1"},
                        "source_timestamp_status": "valid"
                    },
                    "latest_source_record": {
                        "provenance": {"source_ingest_run_id": "run-1"},
                        "source_id": "src-1"
                    }
                }]
            self.wfile.write(json.dumps({
                "unresolved_dlq_count": unresolved,
                "dlq_count": total_dlq,
                "connectors": connectors,
            }).encode("utf-8"))
        elif self.path.startswith("/api/source-ingest/dlq"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            state_file = getattr(self.server, "state_file", None)
            entries = []
            if state_file and state_file.exists():
                state = json.loads(state_file.read_text(encoding="utf-8"))
                entries = state.get("dlq_entries") or []
            status_counts = {"pending": 0, "replayed": 0, "duplicate_skipped": 0, "replay_failed": 0, "schema_rejected": 0}
            for e in entries:
                st = e.get("status", "pending")
                status_counts[st] = status_counts.get(st, 0) + 1
            unresolved = status_counts["pending"] + status_counts["replay_failed"] + status_counts["schema_rejected"]
            self.wfile.write(json.dumps({
                "entries": entries,
                "entry_count": len(entries),
                "pending_count": status_counts["pending"],
                "unresolved_count": unresolved,
                "status_counts": status_counts,
            }).encode("utf-8"))
        elif self.path.startswith("/api/source-ingest/frontier"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            state_file = getattr(self.server, "state_file", None)
            frontiers = []
            if state_file and state_file.exists():
                state = json.loads(state_file.read_text(encoding="utf-8"))
                frontiers = state.get("frontier") or []
            self.wfile.write(json.dumps({"frontier": frontiers}).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path.startswith("/api/source-ingest/dlq/replay"):
            content_len = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
            state_file = getattr(self.server, "state_file", None)
            replayed_entries = []
            correlated_resolutions = []
            target_status = "replayed"
            if state_file and state_file.exists():
                state = json.loads(state_file.read_text(encoding="utf-8"))
                delay = state.get("mock_replay_delay_seconds")
                if delay:
                    time_mod.sleep(float(delay))
                target_status = state.get("mock_replay_target_status", "replayed")
                drop_entries = state.get("mock_replay_drop_entries", False)
                req_ids = set(body.get("entry_ids") or [])
                entries = state.get("dlq_entries") or []
                if drop_entries:
                    state["dlq_entries"] = [e for e in entries if e.get("entry_id") not in req_ids]
                else:
                    for e in entries:
                        if e.get("entry_id") in req_ids or (not req_ids and e.get("status") == "pending"):
                            prev_st = e.get("status", "pending")
                            e["status"] = target_status
                            e["replay_attempts"] = e.get("replay_attempts", 0) + 1
                            replayed_entries.append(e.get("entry_id"))
                            correlated_resolutions.append({
                                "entry_id": e.get("entry_id"),
                                "previous_status": prev_st,
                                "status": target_status,
                                "replay_attempts": e["replay_attempts"],
                            })
                for f in state.get("frontier") or []:
                    if f.get("connector_id") == "tw-twse-tpex-official-market" and f.get("status") == "failed":
                        if target_status in ("replayed", "duplicate_skipped"):
                            f["status"] = "done"
                state.setdefault("replay_calls", []).append(body)
                state.setdefault("audit_records", []).append({
                    "action_type": "source_ingestion.scheduled_run.recovered",
                    "entry_ids": replayed_entries,
                    "reason": body.get("reason"),
                    "actor_id": body.get("actor_id"),
                    "tag": body.get("tag"),
                })
                state_file.write_text(json.dumps(state), encoding="utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            applied_count = len(replayed_entries) if target_status in ("replayed", "duplicate_skipped") else 0
            failed_count = len(replayed_entries) if target_status not in ("replayed", "duplicate_skipped") else 0
            self.wfile.write(json.dumps({
                "summary": {
                    "total_replayed": len(replayed_entries),
                    "applied": applied_count,
                    "failed": failed_count,
                    "correlated_resolution_count": len(correlated_resolutions) if target_status in ("replayed", "duplicate_skipped") else 0,
                },
                "selected_entry_ids": replayed_entries[:1] if replayed_entries else [],
                "correlated_resolutions": correlated_resolutions,
            }).encode("utf-8"))
        elif self.path == "/api/source-ingest/persona-source-provisioning/reconcile":
            content_len = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
            state_file = getattr(self.server, "state_file", None)
            if state_file and state_file.exists():
                state = json.loads(state_file.read_text(encoding="utf-8"))
                state.setdefault("reconcile_requests", []).append(body)
                state_file.write_text(json.dumps(state), encoding="utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "summary": {"conflicts": 0, "unsupported": 0, "skipped": 0, "mutated": 1, "satisfied": 0},
            }).encode("utf-8"))
        elif self.path == "/api/source-ingest/connectors":
            content_len = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
            state_file = getattr(self.server, "state_file", None)
            if state_file and state_file.exists():
                state = json.loads(state_file.read_text(encoding="utf-8"))
                state.setdefault("configured_connectors", []).append(body)
                state_file.write_text(json.dumps(state), encoding="utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"connector": body.get("connector") or {}}).encode("utf-8"))
        elif self.path == "/api/source-ingest/active-universe/schedule":
            content_len = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
            state_file = getattr(self.server, "state_file", None)
            enqueued_items = []
            for rule in body.get("rules") or []:
                if not isinstance(rule, dict):
                    continue
                contracts = [
                    str(m.get("symbol", "")).strip()
                    for m in (body.get("members") or [])
                    if isinstance(m, dict) and str(m.get("symbol", "")).strip()
                ]
                enqueued_items.append({
                    "frontier_id": f"fr-{len(enqueued_items) + 1}",
                    "connector_id": rule.get("connector_id"),
                    "job_parameters": {
                        "connector_id": rule.get("connector_id"),
                        "dataset": rule.get("dataset"),
                        "contracts": contracts,
                        "symbols": contracts,
                        **({"run_date": body.get("run_date")} if body.get("run_date") else {}),
                    },
                })
            if state_file and state_file.exists():
                state = json.loads(state_file.read_text(encoding="utf-8"))
                state.setdefault("active_universe_schedules", []).append(body)
                state_file.write_text(json.dumps(state), encoding="utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "enqueued_count": len(enqueued_items),
                "enqueued_items": enqueued_items,
            }).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def do_PUT(self):
        if self.path.startswith("/api/source-ingest/connectors/") and self.path.endswith("/schedule"):
            content_len = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
            state_file = getattr(self.server, "state_file", None)
            if state_file and state_file.exists():
                state = json.loads(state_file.read_text(encoding="utf-8"))
                state.setdefault("configured_schedules", []).append({"path": self.path, **body})
                state_file.write_text(json.dumps(state), encoding="utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"schedule": body}).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass


def _handle_stub_docker_call(
    args: list[str],
    env: dict[str, str],
    stdin_text: str,
    *,
    state_file: Path,
    events_file: Path,
    compose_fixture: Path,
    real_docker: str | None,
) -> tuple[int, str, str]:
    import time

    out_buf: list[str] = []
    err_buf: list[str] = []

    def out(text: str = "") -> None:
        out_buf.append(text + "\n")

    def err(text: str = "") -> None:
        err_buf.append(text + "\n")

    def log_event(name: str, **kwargs: Any) -> None:
        with events_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"event": name, "t": time.time(), **kwargs}) + "\n")

    if not args:
        return 0, "", ""

    state = json.loads(state_file.read_text(encoding="utf-8"))

    if args[0] == "compose":
        sub = args[5:] if len(args) > 5 else []
        overrides: list[str] = []
        # The deploy script may add further compose files (-f <override>), e.g. the
        # source-ingest image pin override; skip them to reach the compose subcommand.
        while len(sub) > 1 and sub[0] == "-f":
            overrides.extend(sub[:2])
            sub = sub[2:]
        if not sub:
            return 0, "", ""
        if sub[0] == "run":
            if "runtime-manager" in sub:
                if state.get("runtime_manager_output") is not None:
                    out(str(state["runtime_manager_output"]))
                else:
                    proc = subprocess.run([sys.executable, "-c", stdin_text], capture_output=True, text=True, env=env)
                    return proc.returncode, proc.stdout, proc.stderr
            else:
                if "source-ingest-scheduler" in sub:
                    changed = False
                    if "post_run_receipts" in state:
                        state["receipts"] = state["post_run_receipts"]
                        changed = True
                    if "post_run_readback_connectors" in state:
                        state["readback_connectors"] = state["post_run_readback_connectors"]
                        changed = True
                    if changed:
                        state_file.write_text(json.dumps(state), encoding="utf-8")
                log_event(
                    "compose_run",
                    args=sub,
                    active_symbols=env.get("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"),
                    interval=env.get("SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS"),
                )
            return 0, "".join(out_buf), "".join(err_buf)
        elif sub[0] == "ps":
            target = sub[-1]
            custom_containers = state.get("compose_service_containers", {}).get(target)
            if custom_containers is not None:
                status_filter = sub[sub.index("--status") + 1] if "--status" in sub else None
                is_all = "-a" in sub or "--all" in sub
                for c in custom_containers:
                    c_status = c.get("status", "running")
                    if status_filter:
                        if c_status == status_filter:
                            out(c["id"])
                    elif is_all or c_status == "running":
                        out(c["id"])
                return 0, "".join(out_buf), "".join(err_buf)
            if target == "source-ingest":
                out(state.get("source_ingest_cid", "cid-source-ingest"))
                return 0, "".join(out_buf), "".join(err_buf)
            out(f"cid-{target}")
            return 0, "".join(out_buf), "".join(err_buf)
        elif sub[0] == "images":
            target_service = sub[-1] if len(sub) > 1 and not sub[-1].startswith("-") else ""
            if target_service == "source-ingest-agora-projector":
                projector_compose_id = state.get("projector_container_compose_image_id", "")
                if projector_compose_id:
                    out(projector_compose_id)
                return 0, "".join(out_buf), "".join(err_buf)
            out(state["compose_image_id"])
            return 0, "".join(out_buf), "".join(err_buf)
        elif sub[0] == "config":
            if "compose_environment_defaults" in state:
                model = subprocess.check_output(
                    [real_docker, "compose", "-f", str(compose_fixture), *overrides, "config", "--format", "json"],
                    env=env,
                    text=True,
                )
                return 0, model + "\n", ""
            out(json.dumps({"services": {"source-ingest": {"image": "pantheon-source-ingest"}}}))
            return 0, "".join(out_buf), "".join(err_buf)
        elif sub[0] == "up":
            services = sub[4:]
            log_event(
                "compose_up",
                services=services,
                env={k: env[k] for k in env if k.startswith("PANTHEON_") or k.startswith("SOURCE_INGEST_")},
            )
            if "source-ingest" in services:
                if state.get("mutate_image_on_up"):
                    state["image_id"] = state["mutate_image_on_up"]
                # Model Compose interpolation: the recreated container carries the
                # egress/controller-mode keys the deploy script exported for this up.
                controlled_keys = ("PANTHEON_EXTERNAL_EGRESS", "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS", "SOURCE_INGEST_CONTROLLER_MODE")
                # A restore is egress deny, or the steady collector-host allowlist with a steady
                # (non-bounded) controller mode; the bounded window is allowlist + reconcile_and_pull.
                is_restore = env.get("PANTHEON_EXTERNAL_EGRESS") == "deny" or (
                    env.get("PANTHEON_EXTERNAL_EGRESS") == "allowlist"
                    and env.get("SOURCE_INGEST_CONTROLLER_MODE") in ("reconcile_only", "collector_steady_pull")
                )
                if is_restore:
                    kept = [e for e in state["container_env"] if e.split("=", 1)[0] not in controlled_keys]
                    # Real compose passes SOURCE_INGEST_CONTROLLER_MODE only to the scheduler,
                    # so the source-ingest container carries it only if it did before.
                    had_mode = any(e.startswith("SOURCE_INGEST_CONTROLLER_MODE=") for e in state["container_env"])
                    state["container_env"] = kept + [
                        f"{k}={env[k]}" for k in controlled_keys if k in env and (k != "SOURCE_INGEST_CONTROLLER_MODE" or had_mode)
                    ]
                if env.get("PANTHEON_EXTERNAL_EGRESS") == "allowlist" and not is_restore:
                    state["source_ingest_cid"] = state.get("recreated_source_ingest_cid", "cid-source-ingest-recreated")
                elif is_restore:
                    state["source_ingest_cid"] = state.get("restored_source_ingest_cid", "cid-source-ingest-restored")
                    if "compose_environment_defaults" in state:
                        model = json.loads(
                            subprocess.check_output(
                                [real_docker, "compose", "-f", str(compose_fixture), *overrides, "config", "--format", "json"],
                                env=env,
                                text=True,
                            )
                        )
                        service = model["services"]["source-ingest"]
                        # `config` serializes dollar signs escaped for reloading;
                        # container creation consumes the resolved literal values.
                        state["container_env"] = [f"{k}={v.replace('$$', '$')}" for k, v in service["environment"].items()]
                        state["restored_image_reference"] = service["image"]
                        state["restored_volumes"] = service["volumes"]
                    if "mutate_env_on_restore" in state:
                        state["container_env"] = state["mutate_env_on_restore"]
                state_file.write_text(json.dumps(state))
            return 0, "".join(out_buf), "".join(err_buf)
        elif sub[0] == "rm":
            services = sub[4:]
            log_event("compose_rm", services=services)
            return 0, "".join(out_buf), "".join(err_buf)

    elif args[0] == "ps":
        filter_arg = next((arg.split("name=^")[-1].rstrip("$") for arg in args if "name=^" in arg), "")
        out(f"cid-{filter_arg}" if filter_arg else "bounded-container-id")
        return 0, "".join(out_buf), "".join(err_buf)

    elif args[0] == "rm":
        log_event("docker_rm", names=args[2:])
        return 0, "", ""

    elif args[0] == "stop":
        log_event("docker_stop", names=args[1:])
        return 0, "", ""

    elif args[0] == "start":
        log_event("docker_start", names=args[1:])
        return 0, "", ""

    elif args[0] == "image" and len(args) > 1 and args[1] == "inspect":
        out(state.get("resolved_compose_image_id", state.get("image_id", "sha256:" + "a" * 64)))
        return 0, "".join(out_buf), "".join(err_buf)

    elif args[0] == "inspect":
        fmt = args[2] if len(args) > 2 and args[1] == "--format" else ""
        target = args[-1]
        if len(target.splitlines()) > 1:
            err("Error: No such object: " + str(target))
            return 1, "", "".join(err_buf)
        container_map: dict[str, Any] = {}
        for svc_list in state.get("compose_service_containers", {}).values():
            for c in svc_list:
                container_map[c["id"]] = c
                if "name" in c:
                    container_map[c["name"].lstrip("/")] = c
        if target in container_map:
            c = container_map[target]
            if "{{.Image}}" in fmt:
                out(c.get("image", state.get("image_id", "sha256:" + "a" * 64)))
                return 0, "".join(out_buf), "".join(err_buf)
            elif "Config.Env" in fmt:
                if "env" in c:
                    out(json.dumps(c["env"]))
                elif c.get("status") == "running":
                    out(
                        json.dumps(
                            [
                                "PANTHEON_TENANT_ID=tenant-dev",
                                "PANTHEON_ENV=dev",
                                "GIT_SHA=abc123",
                                *state.get(
                                    "steady_lease_env",
                                    ["SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=0", "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1"],
                                ),
                            ]
                        )
                    )
                else:
                    out(json.dumps([]))
                return 0, "".join(out_buf), "".join(err_buf)
            elif "State.Status" in fmt:
                log_event("docker_inspect_status", target=target)
                out(c.get("status", "running"))
                return 0, "".join(out_buf), "".join(err_buf)
        if target == "pantheon-source-ingest-agora-projector:latest":
            if not state.get("built_projector_image_present", True):
                err("Error: No such image: " + target)
                return 1, "", "".join(err_buf)
            if "{{.Id}}" in fmt:
                out(state.get("built_projector_image_id", "sha256:" + "b" * 64))
                return 0, "".join(out_buf), "".join(err_buf)
        if not target:
            err("Error: target required")
            return 1, "", "".join(err_buf)
        if "{{.Image}}" in fmt:
            out(state["image_id"])
            return 0, "".join(out_buf), "".join(err_buf)
        elif "org.opencontainers.image.revision" in fmt:
            revisions = state.get("image_revisions", {})
            if target in revisions:
                out(revisions[target])
            else:
                out(state.get("projector_image_sha", "abc123"))
            return 0, "".join(out_buf), "".join(err_buf)
        elif "Config.Env" in fmt and target == "cid-source-ingest-scheduler":
            out(
                json.dumps(
                    [
                        "PANTHEON_TENANT_ID=tenant-dev",
                        "PANTHEON_ENV=dev",
                        "GIT_SHA=abc123",
                        *state.get(
                            "steady_lease_env",
                            ["SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=0", "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1"],
                        ),
                    ]
                )
            )
            return 0, "".join(out_buf), "".join(err_buf)
        elif "Config.Env" in fmt:
            out(json.dumps(state["container_env"]))
            return 0, "".join(out_buf), "".join(err_buf)
        elif "State.Status" in fmt:
            log_event("docker_inspect_status", target=target)
            out("exited")
            return 0, "".join(out_buf), "".join(err_buf)
        elif "State.ExitCode" in fmt:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            dlq = state.get("dlq_entries") or []
            unresolved = sum(1 for e in dlq if e.get("status") in ("pending", "replay_failed", "schema_rejected"))
            if ("source-ingest-scheduler" in target or target == "bounded-container-id") and unresolved > 0:
                out("1")
            else:
                out("0")
            return 0, "".join(out_buf), "".join(err_buf)

    elif args[0] == "cp":
        dest = Path(args[2])
        projection_data = state.get(
            "agora_projection",
            {
                "row1": {
                    "connectorId": "tw-twse-tpex-official-market",
                    "ingestRunId": "run-1",
                    "sourceId": "src-1",
                    "asOf": "2026-10-06T12:00:00Z",
                    "freshness": {
                        "sourceTimestamp": "2026-10-06T12:00:00Z",
                        "sourceTimeStatus": "valid",
                        "status": "fresh",
                        "stale": False,
                    },
                }
            },
        )
        dest.write_text(json.dumps(projection_data))
        return 0, "", ""

    elif args[0] == "exec":
        target_cid = args[2] if len(args) > 2 and args[1] == "-i" else args[1]
        cmd_args = args[3:] if len(args) > 2 and args[1] == "-i" else args[2:]
        cmd_str = " ".join(cmd_args)
        if "posture" in cmd_args:
            operation = cmd_args[-1]
            payload = json.loads(stdin_text) if operation == "apply" else None
            log_event("posture_" + operation, cid=target_cid, env=payload)
            state["posture_cleared"] = operation == "clear"
            state_file.write_text(json.dumps(state), encoding="utf-8")
            return 0, "", ""
        if "chip_stored_contract_error" in cmd_str:
            # The data volume behind source-ingest: these fixtures hold what their receipts claim unless told not to.
            log_event("stored_probe", cid=target_cid)
            return 0, json.dumps(state.get("stored_contract_error")) + "\n", ""
        log_event("docker_exec", cid=target_cid, cmd=cmd_args)
        live_source_cid = state.get("source_ingest_cid", "cid-source-ingest")
        if target_cid != live_source_cid:
            err(f"Error response from daemon: No such container: {target_cid}")
            return 1, "", "".join(err_buf)
        if "controller_token" in cmd_str:
            if state.get("fail_token_exec"):
                err("failed reading controller_token")
                return 1, "", "".join(err_buf)
            if state.get("empty_token_exec"):
                return 0, "", ""
            out(state.get("controller_token", "stub-controller-token-12345"))
            return 0, "".join(out_buf), "".join(err_buf)
        if "desired_state.json" in cmd_str:
            if state.get("fail_desired_state_exec"):
                err("failed writing desired_state.json")
                return 1, "", "".join(err_buf)
            if not stdin_text.strip():
                return 1, "", ""
            state["written_desired_state"] = json.loads(stdin_text)
            state["written_desired_state_cid"] = target_cid
            state_file.write_text(json.dumps(state))
            return 0, "", ""
        if cmd_args[:2] == ["python3", "-"] and state.get("monitored_snapshot_path"):
            run_env = dict(env)
            run_env["SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH"] = str(state["monitored_snapshot_path"])
            if state.get("monitored_snapshot_store_mode"):
                run_env["SOURCE_INGEST_MARKET_SNAPSHOT_STORE_MODE"] = str(state["monitored_snapshot_store_mode"])
            if "load_monitored_close_snapshots" in stdin_text:
                state["monitored_close_exec_count"] = int(state.get("monitored_close_exec_count") or 0) + 1
                state_file.write_text(json.dumps(state))
                proc = subprocess.run([sys.executable, "-"], input=stdin_text, text=True, capture_output=True, env=run_env)
                return proc.returncode, proc.stdout, proc.stderr
        return 0, "", ""

    elif args[0] == "logs":
        if state.get("container_logs"):
            return 0, str(state["container_logs"]), ""
        return 0, "", ""

    return 0, "", ""


_STUB_TEARDOWNS: list[Any] = []


@pytest.fixture(autouse=True)
def _stored_data_boundary(monkeypatch):
    """The stored-data check reads the source-ingest volume, which these tests do not have.

    Synthetic receipts stand for data that is stored; a test that writes a real store gets the real check."""
    from services.source_ingestion import chip_publication_schedule as cps

    real = cps.chip_stored_contract_error

    def boundary(**args):
        root = cps._margin_store_root()
        return real(**args) if any((root / tree).is_dir() for tree in ("keyed", "normalized")) else None

    monkeypatch.setattr(cps, "chip_stored_contract_error", boundary)


def _child_store_env(tmp_path: Path) -> dict[str, str]:
    """For a verifier run as a child process: a ``docker`` whose stored-data probe finds the claimed rows."""
    bin_dir = tmp_path / "fixture-docker"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(
        '#!/bin/sh\n[ "$1" = compose ] && { echo cid-source-ingest; exit 0; }\n[ "$1 $2" = "exec -i" ] || exit 127\necho null\n'
    )
    (bin_dir / "docker").chmod(0o755)
    return {"TW_CHIP_STORE_SERVICE": "source-ingest", "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


@pytest.fixture(autouse=True)
def _close_refresh_stubs():
    yield
    while _STUB_TEARDOWNS:
        _STUB_TEARDOWNS.pop()()


def _stub_state_with_ssf_evidence(state: dict) -> dict:
    """Give the stub API's stored SSF runs the storage evidence a real run persists."""
    state = dict(state)
    for records_key, receipts_key in (("readback_connectors", "receipts"), ("post_run_readback_connectors", "post_run_receipts")):
        if not state.get(records_key):
            continue
        readback, derived = _ssf_readback_evidence({"connectors": state[records_key]})
        state[records_key] = readback["connectors"]
        refs = {r["ingest_run_id"]: r["storage_refs"] for r in derived if "storage_refs" in r}
        given = state.get(receipts_key) or derived
        counts = {r["ingest_run_id"]: r["normalized_count"] for r in derived}
        state[receipts_key] = [{**_RECEIPT_TIME, "status": "completed", "normalized_count": counts.get(r.get("ingest_run_id")), **r, **({"storage_refs": refs[r["ingest_run_id"]]} if r.get("ingest_run_id") in refs else {})} for r in given]
    return state


def _setup_refresh_stub_docker(
    tmp_path: Path, initial_state: dict[str, Any], *, start_server: bool = True
) -> tuple[Path, Path, Path, Path, int]:
    import socket

    port = 0
    server = None
    if start_server:
        server = HTTPServer(("127.0.0.1", 0), _MockSourceIngestHandler)
        port = server.server_address[1]
        api_thread = threading.Thread(target=server.serve_forever, daemon=True)
        api_thread.start()

        def _stop_api(server=server, thread=api_thread):
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        _STUB_TEARDOWNS.append(_stop_api)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    state_file = tmp_path / "docker_state.json"
    events_file = tmp_path / "docker_events.jsonl"
    if server is not None:
        server.state_file = state_file
        server.events_file = events_file
    output_file = tmp_path / "refresh_output.json"

    state_file.write_text(json.dumps(_stub_state_with_ssf_evidence(initial_state)))
    # Optional real Compose config interpolation/merge, without a Docker daemon.
    # This catches a new default that a no-op mock of compose would silently miss.
    compose_fixture = tmp_path / "compose.json"
    compose_fixture.write_text(json.dumps({"services": {"source-ingest": {
        "image": "pantheon-source-ingest",
        "environment": initial_state.get("compose_environment_defaults", {}),
        "volumes": ["source-ingest-data:/data/source-ingest"],
    }}, "volumes": {"source-ingest-data": {}}}))
    real_docker = shutil.which("docker")
    calls_dir = tmp_path / ".docker_calls"
    calls_dir.mkdir(exist_ok=True)

    docker_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    docker_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    docker_sock.bind(("127.0.0.1", 0))
    docker_port = docker_sock.getsockname()[1]
    docker_sock.listen(64)

    def _serve_docker_stub() -> None:
        while True:
            try:
                conn, _ = docker_sock.accept()
            except OSError:
                break
            try:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                prefix = data.split(b"\n", 1)[0].decode("utf-8")
                if not prefix:
                    conn.sendall(b"1\n")
                    continue
                args_raw = Path(f"{prefix}.args").read_bytes()
                parts = args_raw.split(b"\x00")
                if parts and parts[-1] == b"":
                    parts.pop()
                args = [a.decode("utf-8", "replace") for a in parts]
                env_path = Path(f"{prefix}.env")
                if env_path.exists():
                    call_env: dict[str, str] = {}
                    for entry in env_path.read_bytes().split(b"\x00"):
                        if b"=" in entry:
                            k, v = entry.split(b"=", 1)
                            call_env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
                else:
                    call_env = dict(os.environ)
                in_path = Path(f"{prefix}.in")
                stdin_text = in_path.read_text(encoding="utf-8", errors="replace") if in_path.exists() else ""
                rc, stdout_text, stderr_text = _handle_stub_docker_call(
                    args,
                    call_env,
                    stdin_text,
                    state_file=state_file,
                    events_file=events_file,
                    compose_fixture=compose_fixture,
                    real_docker=real_docker,
                )
                if stdout_text:
                    Path(f"{prefix}.out").write_text(stdout_text, encoding="utf-8")
                if stderr_text:
                    Path(f"{prefix}.err").write_text(stderr_text, encoding="utf-8")
                conn.sendall(f"{rc}\n".encode("ascii"))
            except Exception as exc:  # pragma: no cover - defensive stub guard
                try:
                    Path(f"{prefix}.err").write_text(f"docker stub error: {exc}\n", encoding="utf-8")
                except Exception:
                    pass
                try:
                    conn.sendall(b"1\n")
                except OSError:
                    pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    docker_thread = threading.Thread(target=_serve_docker_stub, daemon=True)
    docker_thread.start()

    def _stop_docker_stub():
        docker_sock.shutdown(socket.SHUT_RDWR)  # wakes the blocked accept()
        docker_sock.close()
        docker_thread.join(timeout=5)
        shutil.rmtree(calls_dir, ignore_errors=True)

    _STUB_TEARDOWNS.append(_stop_docker_stub)

    calls_dir_sh = str(calls_dir).replace("'", "'\"'\"'")
    docker_script = f"""#!/usr/bin/env bash
p='{calls_dir_sh}'"/c.${{BASHPID}}.${{RANDOM}}.${{EPOCHREALTIME}}"
if (( $# )); then printf '%s\\0' "$@" > "$p.args"; else : > "$p.args"; fi
case "${{1:-}}" in
  compose|exec)
    for v in $(compgen -e); do
      case "$v" in
        PANTHEON_*|SOURCE_INGEST_*|COMPOSE_*|DOCKER_*|BOUNDED_*|FINMIND_*|TW_*|PYTHON*|PATH|HOME|GIT_SHA|BUILD_TIME)
          printf '%s=%s\\0' "$v" "${{!v}}" ;;
      esac
    done > "$p.env" ;;
esac
if [[ "${{1:-}}" == "exec" && " $* " == *" -i "* ]] || [[ "${{1:-}}" == "compose" && " $* " == *" runtime-manager "* ]]; then
  cat > "$p.in"
fi
exec 3<>/dev/tcp/127.0.0.1/{docker_port}
printf '%s\\n' "$p" >&3
IFS= read -r rc <&3 || rc=1
exec 3<&- 3>&-
[[ -s "$p.out" ]] && cat "$p.out"
[[ -s "$p.err" ]] && cat "$p.err" >&2
rm -f "$p".*
exit "${{rc:-0}}"
"""
    (bin_dir / "docker").write_text(docker_script)
    (bin_dir / "docker").chmod(0o755)

    return bin_dir, state_file, events_file, output_file, port


def _deploy_script_without_readback(tmp_path: Path) -> Path:
    """Copy of the deploy script with the HTTP/Agora readback stubbed out; these tests cover restore, not readback."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for entry in DEPLOY_SCRIPT.parent.iterdir():
        if entry != DEPLOY_SCRIPT:
            (scripts / entry.name).symlink_to(entry)
    content = _deploy_script_text()
    needle = '  verify_bounded_source_refresh_readback "${refresh_started_at}" || refresh_rc=$?\n'
    assert needle in content
    content = content.replace(needle, "")
    preflight_needle = '  preflight_output="$(check_taiwan_refresh_preflight "${force}")"'
    assert preflight_needle in content
    content = content.replace(preflight_needle, '  preflight_output=\'{"status": "proceed"}\'')
    patched = scripts / DEPLOY_SCRIPT.name
    patched.write_text(content, encoding="utf-8")
    return patched


def _deploy_script_with_readback(tmp_path: Path) -> Path:
    """Copy of the deploy script with real readback preserved and only preflight bypassed."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for entry in DEPLOY_SCRIPT.parent.iterdir():
        if entry != DEPLOY_SCRIPT:
            (scripts / entry.name).symlink_to(entry)
    content = _deploy_script_text()
    preflight_needle = '  preflight_output="$(check_taiwan_refresh_preflight "${force}")"'
    assert preflight_needle in content
    content = content.replace(preflight_needle, '  preflight_output=\'{"status": "proceed"}\'')
    patched = scripts / DEPLOY_SCRIPT.name
    patched.write_text(content, encoding="utf-8")
    return patched


def test_refresh_entrypoint_restores_egress_deny_and_preserves_env(tmp_path: Path):
    initial_env = [
        "PANTHEON_EXTERNAL_EGRESS=deny",
        "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
        "PORT=8097",
        "DATABASE_URL=postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon",
        "CUSTOM_SECRET=foo$bar",
    ]
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,  # bare 64-hex to verify Compose images -q normalization
        "container_env": initial_env,
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    assert output_file.exists()
    out_data = json.loads(output_file.read_text(encoding="utf-8"))
    assert out_data.get("status") == "completed"

    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    bounded_up = next(e for e in events if e.get("event") == "posture_apply")
    assert bounded_up["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert not any(e.get("event") == "compose_up" for e in events), "source-ingest must not be recreated"
    assert bounded_up["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == "openapi.twse.com.tw,www.tpex.org.tw"

    assert any(e.get("event") == "posture_clear" for e in events)
    assert not any(e.get("event") == "compose_up" for e in events)

    steady = {"source-ingest-scheduler", "source-ingest-agora-projector"}
    assert not [e for e in events if e.get("event") in ("compose_rm", "compose_up") and steady & set(e.get("services", []))]
    assert len([e for e in events if e.get("event") == "compose_run"]) == 2
    assert any(
        n.startswith("pantheon-bounded-refresh-") for e in events if e.get("event") == "docker_rm" for n in e["names"]
    )


def test_refresh_entrypoint_image_id_guard_pre_recreate_mismatch(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "1" * 64,
        "compose_image_id": "sha256:" + "2" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(DEPLOY_SCRIPT), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0
    assert "running image ID" in proc.stderr
    assert "!= compose image ID" in proc.stderr
    assert not events_file.exists() or not any(
        e.get("event") == "compose_up"
        for e in [json.loads(line) for line in events_file.read_text().splitlines() if line]
    )


def test_refresh_entrypoint_image_id_guard_post_recreate_mismatch(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "1" * 64,
        "compose_image_id": "sha256:" + "1" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "mutate_image_on_up": "sha256:" + "3" * 64,
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(DEPLOY_SCRIPT), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0
    assert "source-ingest container image ID" in proc.stderr
    assert "!= expected" in proc.stderr


def test_refresh_entrypoint_env_equality_fails_closed_on_mismatch(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "1" * 64,
        "compose_image_id": "sha256:" + "1" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny", "PORT=8097"],
        "mutate_env_on_restore": ["PANTHEON_EXTERNAL_EGRESS=deny", "PORT=8097", "LEAKED_VAR=leaked"],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0
    assert "restored container env mismatch" in proc.stderr



def _install_restore_test_clock(bin_dir: Path) -> str:
    """Advance the restore clock by requested sleeps; no wall-clock readiness deadline."""
    clock = bin_dir / "restore-clock"
    clock.write_text("0")
    (bin_dir / "sleep").write_text(
        f'#!/bin/sh\necho $(( $(cat "{clock}") + $1 )) > "{clock}"\n'
    )
    (bin_dir / "sleep").chmod(0o755)
    return f'source_ingest_restore_clock() {{ cat "{clock}"; }}\n'

def _run_exact_restore_helper(tmp_path: Path, *, root_value=None, compose_defaults_match_capture=False, **state_changes):
    """Execute maintained shell + Python + retry helper against real Compose config.

    Only Docker runtime operations and sleep are stubbed. The next readback uses
    the same HTTP fixture as connector preflight, after a successful restore.
    """
    if not shutil.which("docker"):
        pytest.skip("Docker Compose config is required for environment merge regression")
    captured = [
        "PANTHEON_EXTERNAL_EGRESS=deny", "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
        "PORT=8097", "CUSTOM_SECRET=old$token${UNSET_SECRET}\nquoted=\"value\"",
        "FINMIND_API_TOKEN=prior$secret", "SOURCE_INGEST_DATA_DIR=/data/source-ingest",
        "SOURCE_INGEST_CONTROLLER_TOKEN_FILE=/data/source-ingest/controller_token",
    ]
    if root_value is not None:
        captured.append(f"INTRADAY_STORE_ROOT={root_value}")
    defaults = dict(item.split("=", 1) for item in captured) if compose_defaults_match_capture else {
        "INTRADAY_STORE_ROOT": "/data/source-ingest", "NEW_DEFAULT": "must-not-appear",
        "FINMIND_API_TOKEN": "wrong-default", "PORT": "8097",
    }
    initial = {
        # The running container is not the captured one, so restore has to recreate it.
        "image_id": "sha256:" + "a" * 64, "container_env": [*captured, "DRIFTED=1"],
        "compose_environment_defaults": {k: v.replace("$", "$$") for k, v in defaults.items()},
        **state_changes,
    }
    bin_dir, state_file, events_file, _, port = _setup_refresh_stub_docker(tmp_path, initial)
    injected_clock = _install_restore_test_clock(bin_dir)
    captured_file = tmp_path / "captured.json"
    captured_file.write_text(json.dumps(captured))
    text = DEPLOY_SCRIPT.read_text()
    def function(name):
        return text.split(name + "() {", 1)[1].split("\n}\n", 1)[0]
    script = tmp_path / "restore.sh"
    script.write_text(
        "set -euo pipefail\n"
        + "info() { echo \"[remote-deploy] $*\"; }\n"
        + injected_clock
        + "source_ingest_readyz_failure_summary() {" + function("source_ingest_readyz_failure_summary") + "\n}\n"
        + "wait_for_source_ingest_restore_readiness() {" + function("wait_for_source_ingest_restore_readiness") + "\n}\n"
        + "manage_source_ingest_refresh_runtime() {" + function("manage_source_ingest_refresh_runtime") + "\n}\n"
        + 'manage_source_ingest_refresh_runtime "$1" restore "$2" || exit $?\n'
        + 'curl -fsS "$SOURCE_INGEST_API_URL/api/source-ingest/controller/readback" >/dev/null\n'
    )
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
               SOURCE_INGEST_API_URL=f"http://127.0.0.1:{port}",
               FINMIND_API_TOKEN="bounded-secret-must-not-survive", PANTHEON_COLLECTOR_HOST="",
               SOURCE_INGEST_RESTORE_CONTROLLER_MODE="reconcile_only")
    proc = subprocess.run(["bash", str(script), str(captured_file), initial["image_id"]],
                          env=env, cwd=ROOT, capture_output=True, text=True, timeout=15)
    events = [json.loads(line) for line in events_file.read_text().splitlines()] if events_file.exists() else []
    return proc, json.loads(state_file.read_text()), events, captured


@pytest.mark.parametrize("root_value", [None, "", "/captured/custom-root"])
def test_exact_restore_replaces_new_compose_defaults_and_preserves_secrets(tmp_path, root_value):
    proc, state, events, captured = _run_exact_restore_helper(tmp_path, root_value=root_value)
    assert proc.returncode == 0, proc.stderr
    assert set(state["container_env"]) == set(captured)
    assert state["restored_image_reference"] == state["image_id"]
    assert state["restored_volumes"][0]["source"] == "source-ingest-data"
    assert state["restored_volumes"][0]["target"] == "/data/source-ingest"
    assert [e["status"] for e in events if e["event"] == "readyz"] == [200]


def test_exact_restore_waits_for_api_before_next_connector_readback(tmp_path):
    proc, _, events, _ = _run_exact_restore_helper(tmp_path, compose_defaults_match_capture=True, readiness_failures_remaining=2)
    assert proc.returncode == 0, proc.stderr
    http = [e for e in events if e["event"] in {"readyz", "connector_readback"}]
    assert http == [{"event": "readyz", "status": 503}, {"event": "readyz", "status": 503},
                    {"event": "readyz", "status": 200}, {"event": "connector_readback"}]


def test_exact_restore_readiness_timeout_prevents_success_and_next_connector(tmp_path):
    proc, _, events, _ = _run_exact_restore_helper(tmp_path, compose_defaults_match_capture=True, readiness_always_fails=True)
    assert proc.returncode != 0
    assert len([e for e in events if e["event"] == "readyz"]) == 85  # 420s deadline / 5s polling + one diagnostic read
    assert not any(e["event"] == "connector_readback" for e in events)


@pytest.mark.parametrize("mutation,expected_keys", [
    (["PORT=wrong-sensitive-value"], ["PORT", "CUSTOM_SECRET", "FINMIND_API_TOKEN"]),
    (["LEAKED_VAR=secret-added-value"], ["LEAKED_VAR", "CUSTOM_SECRET"]),
])
def test_exact_restore_environment_drift_fails_without_disclosing_values(tmp_path, mutation, expected_keys):
    proc, _, events, _ = _run_exact_restore_helper(tmp_path, mutate_env_on_restore=mutation)
    assert proc.returncode != 0
    assert "restored container env mismatch" in proc.stderr
    assert all(key in proc.stderr for key in expected_keys)
    assert not any(secret in proc.stderr + proc.stdout for secret in
                   ["wrong-sensitive-value", "secret-added-value", "old$token", "prior$secret"])
    assert not any(e["event"] in {"readyz", "connector_readback"} for e in events)


@pytest.mark.parametrize("changes", [
    {"resolved_compose_image_id": "sha256:" + "b" * 64},
    {"mutate_image_on_up": "sha256:" + "c" * 64},
])
def test_exact_restore_wrong_image_stays_failed_before_readiness(tmp_path, changes):
    proc, _, events, _ = _run_exact_restore_helper(tmp_path, **changes)
    assert proc.returncode != 0
    assert "image" in proc.stderr
    assert not any(e["event"] in {"readyz", "connector_readback"} for e in events)


def test_exact_restore_readiness_failure_is_not_nonblocking_connector_success(tmp_path):
    initial = {
        "image_id": "sha256:" + "a" * 64, "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny", "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="],
        "readiness_fails_on_restore": True,
    }
    bin_dir, _, events_file, output, port = _setup_refresh_stub_docker(tmp_path, initial)
    injected_clock = _install_restore_test_clock(bin_dir)
    script = _deploy_script_without_readback(tmp_path)
    text = script.read_text()
    start = text.index("source_ingest_restore_clock() {")
    end = text.index("\n}\n", start) + 3
    script.write_text(text[:start] + injected_clock + text[end:])
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
               SOURCE_INGEST_API_URL=f"http://127.0.0.1:{port}",
               SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS="30", PANTHEON_REMOTE_DIR=str(ROOT))
    # Default force=false, through the normal caller and its non-blocking cleanup.
    proc = subprocess.run([
        "bash", str(script), "--refresh-only", "--non-blocking",
        "--connector-id", "tw-taifex-futures-options-chip", "--allowed-hosts",
        "openapi.taifex.com.tw,www.taifex.com.tw", "--dataset", "taifex_ssf_contracts",
        "--output", str(output),
    ], env=env, cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert json.loads(output.read_text())["status"] == "failed"
    events = [json.loads(line) for line in events_file.read_text().splitlines()]
    # 420s restore deadline / 5s polling plus one diagnostic read after it.
    assert [e["status"] for e in events if e["event"] == "readyz"] == [200, 200] + [503] * 85
    assert any(e["event"] == "docker_start" for e in events)  # steady scheduler restored


CHIP_PROFILES = [
    ("tw-taifex-futures-options-chip", "taifex_ssf_contracts"),
    ("tw-finmind-broker-daily-report", "tw_broker_top"),
]


def _shared_tw_refresh_helpers_py(script: str | None = None) -> str:
    text = script if script is not None else _deploy_script_text()
    if "<<'SHARED_TW_REFRESH_HELPERS_PY'\n" not in text:
        return ""
    return text.split("<<'SHARED_TW_REFRESH_HELPERS_PY'\n", 1)[1].split("\nSHARED_TW_REFRESH_HELPERS_PY", 1)[0]


def _storage_refs(dataset: str, run_id: str, count, day: str) -> dict:
    """The storage manifest a real stored run puts in its receipt (dual mode: run files and keyed proof)."""
    def _ref(tree: str) -> dict:
        return {"ref_type": f"{tree}_rows", "dataset": dataset, "date": day, "row_count": count,
                "uri": f"/data/{tree}/{dataset}/date={day}/{run_id}.jsonl"}

    return {"ingest_run_id": run_id, "raw_refs": [_ref("raw")], "normalized_refs": [_ref("normalized")],
            "keyed_receipts": [{"dataset": dataset, "ingest_run_id": run_id, "status": "written",
                                "partition": day, "run_key_count": count, "stored_row_count": count,
                                "generation": 1, "content_digest": "sha256:fixture"}]}


# Every persisted receipt states its provider time.
_RECEIPT_TIME = {"source_timestamp": "2026-11-01T00:00:00Z", "source_timestamp_status": "valid"}


def _ssf_evidence(meta: dict, run_id: str, count) -> tuple[dict, dict]:
    """Add what a real stored SSF run carries (only where the fixture is silent); return (meta, storage_refs)."""
    meta = dict(meta)
    nr = dict(meta.get("normalized_row") or {})
    day = str(nr.get("date") or meta.get("date") or nr.get("snapshot_market_date") or "")[:10]
    scope = nr.get("snapshot_scope") or meta.get("snapshot_scope")
    job = dict(meta.get("ingest_job") or {"run_date": day})
    if scope:
        job.setdefault("symbols", list(scope))  # the fanout job names its whole scope
    meta["ingest_job"] = job
    ids = nr.get("snapshot_contract_ids") or []
    cid = str(nr.get("contract_id") or meta.get("contract_id") or (ids[0] if ids else ""))
    if not (nr.get("tombstone") or meta.get("tombstone")) and cid.count(":") == 2:
        _, contract, month = cid.split(":")
        nr.setdefault("contract", str(meta.get("contract") or contract))
        nr.setdefault("contract_month", month)
        nr["raw_market_row"] = {"Date": day.replace("-", ""), "Contract": nr["contract"], "ContractMonth(Week)": month,
                                "TradingSession": "一般",
                                **(nr.get("raw_market_row") or {})}
        nr.setdefault("raw_margin_row", {"Contract": nr["contract"], "UnderlyingSecurityCode": str(
            nr.get("underlying_code") or meta.get("underlying_code") or "")})
    # The adapter stores which underlying each contract of the snapshot is written on.
    def stated(key):
        return nr[key] if key in nr else meta.get(key)

    if stated("snapshot_contract_underlyings") is None and stated("snapshot_contracts"):
        own = str(nr.get("underlying_code") or meta.get("underlying_code") or "")
        others = sorted(set(stated("snapshot_scope") or []) - set(stated("snapshot_empty_underlyings") or []) - {own})
        own_family = cid.split(":")[1] if cid.count(":") == 2 else ""
        nr["snapshot_contract_underlyings"] = {
            family: own if family == own_family or not others else others.pop(0)
            for family in sorted(stated("snapshot_contracts"), key=lambda f: f != own_family)}
    nr.setdefault("date", day)
    meta.setdefault("date", day)
    # The keys the keyed writer files the row under.
    if nr.get("tombstone") or meta.get("tombstone"):
        if scope:
            nr.setdefault("snapshot_scope", list(scope))
            nr.setdefault("symbol", "ssf-empty:" + hashlib.sha256(",".join(nr["snapshot_scope"]).encode()).hexdigest()[:16])
    elif cid:
        nr.setdefault("contract_id", cid)
    meta["normalized_row"] = nr

    refs = _storage_refs("taifex_ssf_contracts", run_id, count, day)
    meta.setdefault("raw_storage_refs", [dict(refs["raw_refs"][0])])
    return meta, refs


def _ssf_readback_evidence(readback: dict) -> tuple[dict, list[dict]]:
    """Complete a readback fixture and build the matching /receipts body."""
    readback = json.loads(json.dumps(readback))
    receipts = []
    items = readback.get("connectors")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("freshness") or {}, dict):
            continue
        freshness = item.get("freshness") or {}
        latest = freshness.get("latest_receipt") or {}
        run_id, count = latest.get("ingest_run_id"), latest.get("normalized_count")
        receipt = {**_RECEIPT_TIME, "connector_id": item.get("connector_id"), "ingest_run_id": run_id,
                   "normalized_count": count}
        record = item.get("latest_source_record") or {}
        if item.get("connector_id") == "tw-taifex-futures-options-chip" and record.get("metadata"):
            record["metadata"], receipt["storage_refs"] = _ssf_evidence(record["metadata"], run_id, count)
            receipt.update(status="completed", typed_failure=None)
            freshness.setdefault("latest_run", {"ingest_run_id": run_id, "normalized_count": count, "status": "completed"})
        elif record.get("metadata") and item.get("connector_id") != "tw-finmind-broker-daily-report":
            meta, provenance = record["metadata"], record.get("provenance") or {}
            nrow = meta.get("normalized_row") or {}
            day = str(nrow.get("date") or meta.get("date") or provenance.get("trade_date")
                      or next(iter(re.findall(r"\d{4}-\d{2}-\d{2}$", str(record.get("source_id") or ""))), "")
                      or meta.get("available_time") or latest.get("source_timestamp") or "")[:10]
            fetched = str(meta.get("available_time") or "")
            if (not (nrow.get("date") or meta.get("date") or provenance.get("trade_date"))
                    and item.get("connector_id") == "tw-official-twse-margin-balances" and fetched.endswith("Z")):
                from services.source_ingestion.chip_publication_schedule import latest_published_chip_session

                day = latest_published_chip_session(
                    item["connector_id"], datetime.fromisoformat(fetched.replace("Z", "+00:00"))).isoformat()
            receipt.update(status="completed", typed_failure=None,
                           storage_refs=_storage_refs(meta.get("dataset"), run_id, count, day))
            # A dated source keeps the provider's own date in its raw row.
            if (item.get("connector_id") != "tw-official-twse-margin-balances"
                    and not any(k in holder for holder in (meta, nrow) for k in ("raw_row", "payload_raw_dates"))):
                meta["normalized_row"] = {**nrow, "raw_row": {"Date": day.replace("-", "")}}
            # A dateless TWSE margin row is stored with the balance chain that dated it.
            elif (item.get("connector_id") == "tw-official-twse-margin-balances" and not any(
                    k in holder for holder in (meta, nrow) for k in ("session_chain", "raw_row", "payload_raw_dates"))):
                meta["normalized_row"] = {**nrow, "session_chain": {
                    "connector_id": item["connector_id"], "session": day, "status": "chain_verified",
                    "matched_count": 1, "mismatched_count": 0}}
            freshness.setdefault("latest_run", {"ingest_run_id": run_id, "normalized_count": count, "status": "completed"})
            stored = meta.get("normalized_row") or {}
            named = str(record.get("source_id") or "").split(":")
            if meta.get("dataset") == "taifex_tx_daily" and len(named) == 6:
                meta["normalized_row"] = stored = {"contract_id": f"taifex:{':'.join(named[2:5])}", **stored}
            # A chain that matched a row compared that row's previous balance.
            if (stored.get("session_chain") or {}).get("status") == "chain_verified" and not stored.get("raw_row"):
                meta["normalized_row"] = stored = {"margin_previous_balance": 1, "margin_balance": 1, **stored}
            if day and (stored.get("session_chain") or meta.get("session_chain")) and not (stored.get("raw_row") or meta.get("raw_row")):
                # A stored row without a provider date states when it was acquired: the morning after its session.
                after = datetime.fromisoformat(f"{day}T00:00:00+00:00") + timedelta(days=1)
                meta.setdefault("ingest_time", after.strftime("%Y-%m-%dT%H:%M:%SZ"))
        stamp = latest.get("finished_at") or freshness.get("last_success_at") or latest.get("source_timestamp")
        if stamp:
            receipt.setdefault("finished_at", stamp)
        receipts.append(receipt)
    return readback, receipts


def _with_run_evidence(readback: dict, receipts: dict) -> tuple[dict, dict]:
    """Add the run's storage manifest and latest_run to a hand-written readback and /receipts body."""
    readback, derived = _ssf_readback_evidence(readback)
    refs = {r["ingest_run_id"]: r["storage_refs"] for r in derived if "storage_refs" in r}
    return readback, {"receipts": [
        {**_RECEIPT_TIME, **r, **({"storage_refs": refs[r["ingest_run_id"]]} if r.get("ingest_run_id") in refs else {})}
        for r in receipts["receipts"]]}


def _finmind_batch_evidence(receipts: list[dict], records: list) -> list[dict]:
    """What each stored broker batch receipt carries: its record count and the write of its session."""
    days: dict[str, list[str]] = {}
    for record in records:
        meta, provenance = record.get("metadata") or {}, record.get("provenance") or {}
        run_id = str(provenance.get("source_ingest_run_id") or meta.get("source_ingest_run_id") or "")
        days.setdefault(run_id, []).append(
            str(meta.get("trade_date") or str(record.get("source_id") or "::").split(":")[2])[:10])
    return [
        {**_RECEIPT_TIME, **r, "normalized_count": len(mine),
         "storage_refs": _storage_refs("tw_broker_top", r["ingest_run_id"], len(mine), max(mine))}
        if (mine := days.get(r.get("ingest_run_id"))) else r
        for r in receipts
    ]


def _with_latest_batch_state(readback: dict, receipts: list[dict]) -> dict:
    """The real readback states the latest batch's count and run; fill them where a fixture is silent."""
    readback = json.loads(json.dumps(readback))
    counts = {r.get("ingest_run_id"): r.get("normalized_count") for r in receipts}
    items = readback.get("connectors")
    for item in items if isinstance(items, list) else []:
        freshness = item.get("freshness") if isinstance(item, dict) else None
        latest = freshness.get("latest_receipt") if isinstance(freshness, dict) else None
        if not isinstance(latest, dict) or counts.get(latest.get("ingest_run_id")) is None:
            continue
        run_id = latest["ingest_run_id"]
        latest.setdefault("normalized_count", counts[run_id])
        freshness.setdefault("latest_run", {"ingest_run_id": run_id, "status": "completed",
                                            "normalized_count": counts[run_id]})
    return readback


def _run_preflight_script(
    force: bool,
    now_dt: datetime,
    snapshot_json: dict[str, Any] | None,
    http_status: int = 200,
    *,
    profile=("tw-twse-tpex-official-market", "tw_price_daily"),
    readback=None,
    readback_http_status=200,
    frontier=None,
    frontier_http_status=200,
    source_records=None,
    readback_error=None,
    script_text=None,
    seen_paths=None,
    active_symbols="2330.TW,2317.TW",
    receipts=None,
) -> dict[str, Any]:
    """Execute the maintained shell heredoc; only I/O and the test clock are injected.

    script_text permits a local old/new comparison against a git blob, without
    copying or rewriting the preflight decision logic.
    """
    content = script_text if script_text is not None else _deploy_script_text()
    code = content.split("<<'PREFLIGHT_PY'\n", 1)[1].split("\nPREFLIGHT_PY", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(content)
    connector, dataset = profile
    stored_receipts = receipts
    if receipts is None and readback is not None:
        readback, stored_receipts = _ssf_readback_evidence(readback)
    if receipts is None and connector == "tw-finmind-broker-daily-report" and source_records:
        # A stored broker record always names its batch run; fixtures silent about it get one.
        source_records = json.loads(json.dumps(source_records))
        connectors = (readback or {}).get("connectors")
        freshness = connectors[0].get("freshness") if isinstance(connectors, list) and connectors else None
        silent_run = ((freshness or {}).get("latest_receipt") or {}).get("ingest_run_id") or "run-pf-fm"
        for record in source_records:
            holders = (record.get("provenance") or {}, record.get("metadata") or {})
            if not any(h.get("source_ingest_run_id") for h in holders):
                record["provenance"] = {**holders[0], "source_ingest_run_id": silent_run}
        run_ids = {str(h.get("source_ingest_run_id")) for r in source_records
                   for h in (r.get("provenance") or {}, r.get("metadata") or {}) if h.get("source_ingest_run_id")}
        stored_receipts = _finmind_batch_evidence([
            {"connector_id": connector, "ingest_run_id": run_id, "status": "completed", "typed_failure": None,
             "finished_at": now_dt.isoformat()} for run_id in sorted(run_ids)], source_records)
        if readback is not None:
            readback = _with_latest_batch_state(readback, stored_receipts)

    def urlopen(request, *, timeout):
        parsed = urllib.parse.urlparse(request.full_url)
        assert parsed.hostname == "preflight.test", "tests must never reach a service/provider"
        assert 3 <= timeout <= 10  # Bounded per call; the preflight retries a warming-up source-ingest.
        assert request.get_method() == "GET"
        if seen_paths is not None:
            seen_paths.append(f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path)
        if parsed.path.endswith("/snapshots/latest"):
            status, payload = (404, {}) if snapshot_json is None and http_status == 200 else (http_status, snapshot_json)
        elif parsed.path == "/api/source-ingest/frontier":
            if frontier_http_status != 200:
                status, payload = frontier_http_status, frontier if frontier is not None else {"frontier": []}
            else:
                qs = urllib.parse.parse_qs(parsed.query)
                all_items = list((frontier or {}).get("frontier") or [])
                if "status" in qs:
                    wanted_status = qs["status"][0]
                    if wanted_status not in {"queued", "running", "done", "failed", "retry"}:
                        status, payload = 422, {"detail": "invalid status"}
                    else:
                        status = 200
                        payload = {"frontier": [it for it in all_items if isinstance(it, dict) and it.get("status") == wanted_status]}
                else:
                    status, payload = 200, {"frontier": all_items}
        elif parsed.path == "/api/source-ingest/receipts":
            assert urllib.parse.parse_qs(parsed.query) == {"connector_id": [connector]}
            status, payload = 200, {"receipts": stored_receipts or []}
        else:
            assert parsed.path == "/api/source-ingest/controller/readback"
            assert urllib.parse.parse_qs(parsed.query) == {"connector_id": [connector], "dataset": [dataset]}
            if readback_error:
                raise readback_error
            status, payload = readback_http_status, readback or {"connectors": []}
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "test response", {}, None)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        return response

    with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8") as records_file:
        json.dump({"source_records": source_records or []}, records_file)
        records_file.flush()
        env = {
            "SOURCE_INGEST_API_URL": "http://preflight.test",
            "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS": active_symbols,
            "SOURCE_INGEST_BOUNDED_CONNECTOR_ID": connector,
            "SOURCE_INGEST_BOUNDED_DATASET": dataset,
            "PANTHEON_REFRESH_PREFLIGHT_NOW": now_dt.isoformat(),
            "FINMIND_SOURCE_RECORDS_PATH": records_file.name if source_records is not None else "",
            "TW_REFRESH_SHARED_HELPERS_PY": shared_helpers,
            "PANTHEON_PREFLIGHT_API_PAUSE_SECONDS": "0",
        }
        output = io.StringIO()
        with patch.dict(os.environ, env), patch.object(sys, "argv", ["-", str(force)]), \
             patch("urllib.request.urlopen", side_effect=urlopen), redirect_stdout(output), \
             pytest.raises(SystemExit) as stopped:
            exec(compile(code, str(DEPLOY_SCRIPT) + ":PREFLIGHT_PY", "exec"), {"__name__": "__main__"})
        assert stopped.value.code is None
        return json.loads(output.getvalue())


def _preflight_snapshot(session="2026-11-12", *, calendar_day="2026-11-13"):
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
    cal = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=calendar_day)
    assert cal is not None
    return {
        "snapshot_id": "test-official-close",
        "event_time": f"{session}T05:30:00Z",
        "observed_at": f"{session}T11:00:00Z",
        "calendar_evidence": cal,
        "lineage": {"connector_ids": ["tw-twse-tpex-official-market"], "calendar_evidence": cal},
    }


def _preflight_readback(profile, session="2026-11-12", *, observed_at=None):
    connector, dataset = profile
    ssf_meta = (
        {
            "underlying_code": "2330",
            "contract_id": "ssf:CDF:202611",
            "normalized_row": {
                "date": session, "underlying_code": "2330", "contract_id": "ssf:CDF:202611",
                "snapshot_scope_mode": "scoped", "snapshot_scope": ["2317", "2330"],
                "snapshot_observed_underlyings": ["2317", "2330"], "snapshot_empty_underlyings": [],
                "snapshot_contract_ids": ["ssf:CDF:202611", "ssf:DHF:202611"],
                "snapshot_contracts": ["CDF", "DHF"],
                "snapshot_contract_underlyings": {"CDF": "2330", "DHF": "2317"},
                "snapshot_record_count": 2, "snapshot_market_date": session,
            },
        }
        if profile == CHIP_PROFILES[0]
        else {}
    )
    return {"connectors": [{
        "connector_id": connector,
        "latest_source_record": {
            "source_id": (f"tw-taifex:{dataset}:CDF:202611:test" if profile == CHIP_PROFILES[0]
                          else f"finmind-broker-top:2330:{session}:buy:pf"),
            "status": "normalized",
            "provenance": {"source_ingest_run_id": "run-pf-1", "dataset": dataset, "trade_date": session,
                           **({"schema_hash": "tw_taifex_ssf_contracts.v1"} if profile == CHIP_PROFILES[0] else {})},
            "metadata": {"date": session, **ssf_meta},
        },
        "freshness": {
            "last_success_at": observed_at or f"{session}T11:00:00Z",
            "latest_receipt": {"ingest_run_id": "run-pf-1", "normalized_count": 2},
            "source_timestamp_status": "valid",
        },
    }]}


def _preflight_broker_coverage(session="2026-11-12", covered=("2330", "2317"), missing=()):
    return [
        {
            "connector_id": CHIP_PROFILES[1][0],
            "source_id": f"finmind-broker-top:{sym}:{session}:buy:pf",
            "metadata": {
                "symbol": sym,
                "trade_date": session,
                "refresh_coverage": {
                    "trade_date": session, "covered_symbols": list(covered), "missing_symbols": list(missing),
                },
            },
        }
        for sym in covered
    ]


@pytest.mark.parametrize("profile", CHIP_PROFILES)
@pytest.mark.parametrize("state,reason", [("missing", "dataset_missing"), ("stale", "closed_session_missing"), ("fresh", "already_fresh")])
def test_preflight_morning_previous_session(profile, state, reason):
    # Official run's ordinary next-morning time. Fixtures describe controlled
    # missing/stale/fresh alternatives, never asserted historical database state.
    readback = None if state == "missing" else _preflight_readback(profile, "2026-11-11" if state == "stale" else "2026-11-12")
    res = _run_preflight_script(
        False, datetime.fromisoformat("2026-11-13T00:39:00+00:00"), _preflight_snapshot(),
        profile=profile, readback=readback, source_records=_preflight_broker_coverage(),
    )
    assert res["status"] == ("noop" if state == "fresh" else "proceed")
    assert res["reason"] == reason
    assert res["session_date"] == "2026-11-12"
    assert res["taipei_date"] == "2026-11-13"
    assert (res["connector_id"], res["dataset"]) == profile


@pytest.mark.parametrize("profile", CHIP_PROFILES)
def test_preflight_chip_without_equity_snapshot(profile):
    res = _run_preflight_script(False, datetime.fromisoformat("2026-11-13T00:39:00+00:00"), None, profile=profile)
    assert (res["status"], res["reason"], res["session_date"]) == ("proceed", "dataset_missing", "2026-11-12")


@pytest.mark.parametrize("profile", CHIP_PROFILES)
@pytest.mark.parametrize("now,session", [
    ("2026-11-16T00:30:00+00:00", "2026-11-13"),  # Monday walks over weekend.
    ("2026-10-27T00:30:00+00:00", "2026-10-22"),  # Governed emergency Friday + Monday holiday.
    ("2026-11-12T22:50:00+00:00", "2026-11-12"),  # Taipei date already Friday (06:50 Taipei).
])
def test_preflight_morning_calendar_boundaries(profile, now, session):
    dt = datetime.fromisoformat(now)
    cal_day = dt.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    res = _run_preflight_script(False, dt, _preflight_snapshot(session, calendar_day=cal_day), profile=profile)
    assert (res["status"], res["session_date"]) == ("proceed", session)


@pytest.mark.parametrize("profile", CHIP_PROFILES)
@pytest.mark.parametrize("now,session,reason", [
    ("2026-11-14T00:30:00+00:00", "2026-11-13", "weekend"),
    ("2026-10-26T00:30:00+00:00", "2026-10-22", "holiday"),
])
def test_preflight_chip_nontrading_day_safety(profile, now, session, reason):
    dt = datetime.fromisoformat(now)
    cal_day = dt.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    # When already complete for the latest published session -> skipped with zero external fetches.
    complete_res = _run_preflight_script(
        False,
        dt,
        _preflight_snapshot(session, calendar_day=cal_day),
        profile=profile,
        readback=_preflight_readback(profile, session),
        source_records=_preflight_broker_coverage(session),
    )
    assert (complete_res["status"], complete_res["reason"]) == ("skipped", reason)
    # When missing -> proceeds to catch up that published session.
    missing_res = _run_preflight_script(
        False,
        dt,
        _preflight_snapshot(session, calendar_day=cal_day),
        profile=profile,
        readback=None,
    )
    assert (missing_res["status"], missing_res["reason"], missing_res["session_date"]) == (
        "proceed",
        "dataset_missing",
        session,
    )


@pytest.mark.parametrize("now,taifex_session,broker_session", [
    ("2026-11-12T16:30:00+00:00", "2026-11-11", "2026-11-12"),
    ("2026-11-13T05:30:00+00:00", "2026-11-12", "2026-11-12"),
    ("2026-11-13T09:59:59+00:00", "2026-11-12", "2026-11-12"),
    ("2026-11-13T10:00:00+00:00", "2026-11-12", "2026-11-13"),
])
def test_preflight_distinct_close_and_publication_cutoffs(now, taifex_session, broker_session):
    for profile, expected in zip(CHIP_PROFILES, (taifex_session, broker_session)):
        res = _run_preflight_script(False, datetime.fromisoformat(now), _preflight_snapshot(), profile=profile)
        assert (res["status"], res["session_date"]) == ("proceed", expected)


@pytest.mark.parametrize("records,reason", [
    (None, "coverage_readback_unavailable"),
    ([], "coverage_incomplete"),
    (_preflight_broker_coverage(covered=("2330",), missing=("2317",)), "coverage_incomplete"),
    (_preflight_broker_coverage(session="2026-11-11"), "coverage_incomplete"),
    (_preflight_broker_coverage(covered=("2330.TW",)) + _preflight_broker_coverage(covered=("2317.TWSE",)), "already_fresh"),
])
def test_preflight_morning_broker_coverage(records, reason):
    res = _run_preflight_script(
        False, datetime.fromisoformat("2026-11-13T00:39:00+00:00"), _preflight_snapshot(),
        profile=CHIP_PROFILES[1], readback=_preflight_readback(CHIP_PROFILES[1]), source_records=records,
    )
    assert res["reason"] == reason
    assert res["status"] == ("noop" if reason == "already_fresh" else "proceed")


@pytest.mark.parametrize("profile", CHIP_PROFILES)
@pytest.mark.parametrize("mutation", ["wrong_dataset", "invalid_status", "prepublication_receipt", "unpublished_date"])
def test_preflight_chip_invalid_record_cannot_noop(profile, mutation):
    readback = _preflight_readback(profile)
    conn = readback["connectors"][0]
    if mutation == "wrong_dataset":
        conn["latest_source_record"]["provenance"]["dataset"] = "tw_price_daily"
    elif mutation == "invalid_status":
        conn["latest_source_record"]["status"] = "invalid"
    elif mutation == "unpublished_date":
        conn["latest_source_record"]["metadata"]["date"] = "2026-11-13"
    else:
        conn["freshness"]["last_success_at"] = "2026-11-12T05:00:00Z"
    res = _run_preflight_script(
        False, datetime.fromisoformat("2026-11-13T00:39:00+00:00"), _preflight_snapshot(),
        profile=profile, readback=readback, source_records=_preflight_broker_coverage(),
    )
    assert res["status"] == "proceed"
    assert res["session_date"] == "2026-11-12"


@pytest.mark.parametrize("profile", CHIP_PROFILES)
def test_preflight_morning_real_http_errors_remain_errors(profile):
    now = datetime.fromisoformat("2026-11-13T00:39:00+00:00")
    snapshot_error = _run_preflight_script(False, now, _preflight_snapshot(), 503, profile=profile)
    assert (snapshot_error["status"], snapshot_error["reason"]) == ("error", "snapshot_lookup_failed")
    readback_error = _run_preflight_script(False, now, _preflight_snapshot(), profile=profile, readback_http_status=503)
    assert (readback_error["status"], readback_error["reason"]) == ("error", "readback_lookup_failed")
    missing = _run_preflight_script(False, now, _preflight_snapshot(), profile=profile, readback_http_status=404)
    assert (missing["status"], missing["reason"]) == ("proceed", "dataset_missing")


def test_preflight_calendar_pin_and_equity_admission_stay_enforced():
    now = datetime.fromisoformat("2026-11-13T00:39:00+00:00")
    snap = _preflight_snapshot()
    snap["calendar_evidence"]["checksum"] = "0" * 64
    # An unusable snapshot calendar is never a pass: the pinned governed calendar decides instead.
    res = _run_preflight_script(False, now, snap, profile=CHIP_PROFILES[0])
    assert (res["status"], res["reason"], res["session_date"]) == ("proceed", "dataset_missing", "2026-11-12")
    # The refresh-needed contract still applies where no published-session catch-up exists (the official market).
    res = _run_preflight_script(False, now, snap)
    assert (res["status"], res["reason"]) == ("proceed", "calendar_evidence_refresh_needed")
    uncovered = datetime.fromisoformat("2028-06-15T08:25:00+08:00")
    for forced in (False, True):
        for evidence in (snap, None):
            res = _run_preflight_script(forced, uncovered, evidence, profile=CHIP_PROFILES[0])
            assert (res["status"], res["reason"]) == ("error", "calendar_evidence_missing")
    snap = _preflight_snapshot()
    snap["lineage"] = {"connector_ids": ["unofficial"]}
    res = _run_preflight_script(False, now, snap)
    assert (res["status"], res["reason"]) == ("error", "existing_snapshot_admission_failed")


def test_preflight_equity_missing_and_fresh_are_distinct():
    now = datetime.fromisoformat("2026-11-13T00:39:00+00:00")
    stale = _run_preflight_script(False, now, _preflight_snapshot("2026-11-11"))
    assert (stale["status"], stale["reason"], stale["session_date"]) == ("proceed", "closed_session_missing", "2026-11-12")
    missing = _run_preflight_script(False, now, None)
    assert (missing["status"], missing["reason"]) == ("proceed", "snapshot_missing")
    fresh = _run_preflight_script(False, now, _preflight_snapshot())
    # Preserve equity's existing skip semantics: this is NOT stale-data evidence.
    assert (fresh["status"], fresh["reason"]) == ("skipped", "session_not_closed")
    after_close = _run_preflight_script(False, datetime.fromisoformat("2026-11-13T11:00:00+00:00"), _preflight_snapshot("2026-11-13"))
    assert (after_close["status"], after_close["reason"]) == ("noop", "already_fresh")
    forced = _run_preflight_script(True, now, _preflight_snapshot())
    assert forced["status"] == "proceed"


@pytest.mark.parametrize("now,session,reason", [
    ("2026-11-28T07:30:00+08:00", "2026-11-27", "weekend"),
    ("2026-10-26T07:30:00+08:00", "2026-10-22", "holiday"),
])
@pytest.mark.parametrize("collector_only", [True, False])
def test_preflight_pending_official_precedes_nontrading_day_skip(now, session, reason, collector_only):
    dt = datetime.fromisoformat(now)
    snapshot = _preflight_snapshot(session, calendar_day=dt.date().isoformat())
    if collector_only:
        snapshot["lineage"]["collector_close"] = [{
            "trade_date": session,
            "collector_source_id": "collector-tw-twse-price-history",
            "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
            "bundle_sha256": "a" * 64,
            "provisional": True,
            "official": False,
        }]
    result = _run_preflight_script(False, dt, snapshot)
    if collector_only:
        assert (result["status"], result["reason"]) == ("proceed", "official_rows_missing_collector_only")
        assert result["session_date"] == session
        assert result["pending_trade_dates"] == [session]
        assert result["symbols"] == ["2317.TW", "2330.TW"]
    else:
        assert (result["status"], result["reason"]) == ("skipped", reason)


@pytest.mark.parametrize("pending_session,expected", [
    ("2026-11-27", "weekend"),  # Friday's next-morning 07:00 publication is still ahead.
    ("2026-11-26", "official_rows_missing_collector_only"),  # Earlier pending session is due.
])
def test_preflight_saturday_0540_preserves_official_publication_cutoff(pending_session, expected):
    snapshot = _preflight_snapshot("2026-11-27", calendar_day="2026-11-28")
    snapshot["lineage"]["collector_close"] = [{
        "trade_date": pending_session,
        "collector_source_id": "collector-tw-twse-price-history",
        "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
        "bundle_sha256": "a" * 64,
        "provisional": True,
        "official": False,
    }]
    result = _run_preflight_script(False, datetime.fromisoformat("2026-11-28T05:40:00+08:00"), snapshot)
    assert result["reason"] == expected
    assert result["status"] == ("skipped" if expected == "weekend" else "proceed")


def test_refresh_only_with_no_bindings_runs_bounded_pull_for_baseline_symbol(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    assert output_file.exists()
    out_data = json.loads(output_file.read_text(encoding="utf-8"))
    assert out_data.get("status") == "completed"

    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    compose_run_events = [e for e in events if e.get("event") == "compose_run"]
    assert len(compose_run_events) == 2
    assert all(e.get("active_symbols") == "2330.TW" for e in compose_run_events)


def test_refresh_only_with_no_bindings_skips_when_no_baseline_declared(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    test_env["PANTHEON_DEV_PAPER_BASELINE_SYMBOL"] = ""

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    assert output_file.exists()
    out_data = json.loads(output_file.read_text(encoding="utf-8"))
    assert out_data.get("status") == "skipped"
    assert out_data.get("reason") == "no_active_taiwan_symbols"


def _run_refresh_with_steady_lease_env(tmp_path: Path, steady_lease_env: list[str]) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny", "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS="],
        "steady_lease_env": steady_lease_env,
    }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)
    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    return proc, events


def _steady_stop_to_bounded_run_seconds(events: list[dict[str, Any]]) -> float:
    stop = next(e for e in events if e["event"] == "docker_stop")
    first_run = next(e for e in events if e["event"] == "compose_run")
    return first_run["t"] - stop["t"]


def test_refresh_waits_for_stopped_steady_lease_before_bounded_run(tmp_path: Path):
    proc, events = _run_refresh_with_steady_lease_env(
        tmp_path, ["SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1", "SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=3"]
    )
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    assert _steady_stop_to_bounded_run_seconds(events) >= 3
    assert "for the stopped steady source controller lease to expire" in proc.stdout + proc.stderr


def test_refresh_lease_wait_defaults_to_twice_steady_interval(tmp_path: Path):
    proc, events = _run_refresh_with_steady_lease_env(tmp_path, ["SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=2"])
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    assert _steady_stop_to_bounded_run_seconds(events) >= 4


def test_bounded_refresh_one_shot_uses_ten_second_controller_interval(tmp_path: Path):
    proc, events = _run_refresh_with_steady_lease_env(
        tmp_path, ["SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=0", "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1"]
    )
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    runs = [e for e in events if e["event"] == "compose_run"]
    assert len(runs) == 2
    assert {e["interval"] for e in runs} == {"10"}


def _bounded_run_env(compose: dict, run_args: list[str], data_root: Path) -> dict[str, str]:
    """Environment a bounded controller container would see: compose service env plus `-e` overrides."""
    service = next(a for a in run_args if a in compose["services"] and a.startswith("source-ingest-"))
    env = {k: str(v) for k, v in compose["services"][service]["environment"].items() if "${" not in str(v)}
    flags = [run_args[i + 1] for i, a in enumerate(run_args[:-1]) if a == "-e"]
    env.update(dict(f.split("=", 1) for f in flags))
    return {k: v.replace("/data/source-ingest", str(data_root)) if v.startswith("/data/source-ingest") else v for k, v in env.items()}


def _writer_then_authoritative_readback(compose: dict, writer_env: dict[str, str], data_root: Path):
    from services.source_ingestion.controller_state import ControllerStateStore
    from services.source_ingestion.controller_worker import config_from_env, _new_state
    from services.source_ingestion.runtime import SourceIngestionRuntime

    api_env = {
        k: str(v).replace("/data/source-ingest", str(data_root))
        for k, v in compose["services"]["source-ingest"]["environment"].items()
        if "${" not in str(v)
    }
    with patch.dict(os.environ, {**writer_env, "DATABASE_URL": "postgresql://x/x", "SOURCE_INGEST_CONTROLLER_TOKEN": "t" * 48}, clear=False):
        config = config_from_env()
    # Authoritative state previously written by the steady controller: retained history, old identity.
    authoritative = ControllerStateStore(api_env["SOURCE_INGEST_CONTROLLER_STATE_PATH"])
    prior = _new_state()
    prior.controller_id = "steady-old"
    prior.sequence_no = 41
    prior.recent_operations = {"op-1": {"status": "succeeded"}}
    authoritative.save(prior)
    # The bounded controller loads its own configured path, advances a fresh identity/sequence, and saves.
    writer = ControllerStateStore(config.state_path)
    state = writer.load() or _new_state()
    state.controller_id = "bounded-fresh"
    state.sequence_no = 42
    writer.save(state)
    with patch.dict(os.environ, api_env, clear=False):
        runtime = SourceIngestionRuntime(data_dir=data_root)
        return runtime, runtime.CONTROLLER_STATE_PATH, config


def test_bounded_refresh_controller_writes_the_authoritative_readback_state(tmp_path: Path):
    from services.source_ingestion.controller_state import read_controller_state

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    proc, events = _run_refresh_with_steady_lease_env(
        tmp_path, ["SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=0", "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1"]
    )
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    all_runs = [e for e in events if e["event"] == "compose_run"]
    assert len(all_runs) == 2
    # Only the scheduler is a state-writing controller; the Agora projector never writes controller state.
    runs = [e for e in all_runs if "source-ingest-scheduler" in e["args"]]
    assert len(runs) == 1

    def readback(run_args: list[str], root: Path) -> dict:
        _, api_path, config = _writer_then_authoritative_readback(
            compose, _bounded_run_env(compose, run_args, root), root
        )
        # bounded liveness stays separate from the authoritative state
        assert str(config.alive_path).endswith("bounded-refresh/controller_alive")
        return read_controller_state(api_path)

    # Original defect: a separate writer STATE_PATH leaves the API reading the stale identity/sequence.
    for i, run in enumerate(runs):
        split_args = list(run["args"])
        split_args[split_args.index("--name"):split_args.index("--name")] = [
            "-e", "SOURCE_INGEST_CONTROLLER_STATE_PATH=/data/source-ingest/bounded-refresh/controller_state.json",
        ]
        stale = readback(split_args, tmp_path / f"split{i}")
        assert (stale["controller_id"], stale["sequence_no"]) == ("steady-old", 41)

    # Fixed path: the shared native journal carries the fresh identity/sequence and retained history.
    for i, run in enumerate(runs):
        fresh = readback(run["args"], tmp_path / f"shared{i}")
        assert (fresh["controller_id"], fresh["sequence_no"]) == ("bounded-fresh", 42)
        assert fresh["recent_operations"] == {"op-1": {"status": "succeeded"}}


CANONICAL_TW_FAILED_FRONTIER = {
    "frontier_id": "frontier-94a821378db3",
    "connector_id": "tw-twse-tpex-official-market",
    "status": "failed",
    "attempts": 2,
    "max_attempts": 2,
    "ingest_run_id": "ingest-3b2dc4570fc4",
    "last_error": "external egress denied: code=host_not_allowlisted host='openapi.twse.com.tw' mode=deny caller=source_ingest.taiwan_official detail=set PANTHEON_EXTERNAL_EGRESS=allowlist and add the exact host to PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS url=https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
    "created_at": "2026-10-07T03:12:13Z",
    "updated_at": "2026-10-07T08:45:12Z",
}

CANONICAL_TW_PENDING_DLQ_ENTRIES = [
    {
        "entry_id": "dlq-264e0aeb6bf7459fa069f50723f02066",
        "status": "pending",
        "reason": "external egress denied: code=host_not_allowlisted host='openapi.twse.com.tw' mode=deny caller=source_ingest.taiwan_official detail=set PANTHEON_EXTERNAL_EGRESS=allowlist and add the exact host to PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS url=https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
        "rejected_at": "2026-10-07T03:12:13Z",
        "replay_attempts": 0,
        "source_ref": "source_ingest_run:ingest-81f516962093",
        "event": {
            "event_type": "source_ingestion.scheduled_run_failed",
            "aggregate_id": "ingest-81f516962093",
            "payload": {
                "connector_id": "tw-twse-tpex-official-market",
                "frontier_id": "frontier-94a821378db3",
                "ingest_run_id": "ingest-81f516962093",
                "error": "external egress denied: code=host_not_allowlisted host='openapi.twse.com.tw' mode=deny caller=source_ingest.taiwan_official detail=set PANTHEON_EXTERNAL_EGRESS=allowlist and add the exact host to PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS url=https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
                "attempts": 2,
                "trigger_type": "scheduled",
            },
        },
    },
    {
        "entry_id": "dlq-ab7005f4703c448ab7bc22e8cfc48331",
        "status": "pending",
        "reason": "external egress denied: code=host_not_allowlisted host='openapi.twse.com.tw' mode=deny caller=source_ingest.taiwan_official detail=set PANTHEON_EXTERNAL_EGRESS=allowlist and add the exact host to PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS url=https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
        "rejected_at": "2026-10-07T08:45:12Z",
        "replay_attempts": 0,
        "source_ref": "source_ingest_run:ingest-3b2dc4570fc4",
        "event": {
            "event_type": "source_ingestion.scheduled_run_failed",
            "aggregate_id": "ingest-3b2dc4570fc4",
            "payload": {
                "connector_id": "tw-twse-tpex-official-market",
                "frontier_id": "frontier-94a821378db3",
                "ingest_run_id": "ingest-3b2dc4570fc4",
                "error": "external egress denied: code=host_not_allowlisted host='openapi.twse.com.tw' mode=deny caller=source_ingest.taiwan_official detail=set PANTHEON_EXTERNAL_EGRESS=allowlist and add the exact host to PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS url=https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
                "attempts": 2,
                "trigger_type": "scheduled",
            },
        },
    },
]


def test_bounded_refresh_reproduces_2_entry_dlq_blocking_terminal_readback(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [dict(e) for e in CANONICAL_TW_PENDING_DLQ_ENTRIES],
        "frontier": [dict(CANONICAL_TW_FAILED_FRONTIER)],
    }
    bin_dir, state_file, _events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    # Unforced run: DLQ recovery must not run, so the 2 pending DLQ entries block terminal readback
    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected unforced refresh to fail closed on unresolved DLQ, got 0:\n{proc.stdout}"
    assert "bounded source refresh service source-ingest-scheduler exited with code 1" in proc.stderr
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert not state.get("replay_calls"), "Unforced run must not invoke DLQ replay API"
    unresolved = [e for e in state.get("dlq_entries", []) if e.get("status") == "pending"]
    assert len(unresolved) == 2, f"Both DLQ entries must remain pending: {unresolved}"


def test_bounded_refresh_force_recovers_canonical_dlq_entries_via_native_api(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [dict(e) for e in CANONICAL_TW_PENDING_DLQ_ENTRIES],
        "frontier": [dict(CANONICAL_TW_FAILED_FRONTIER)],
    }
    bin_dir, state_file, _events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    assert output_file.exists()
    out_data = json.loads(output_file.read_text(encoding="utf-8"))
    assert out_data.get("status") == "completed"

    state = json.loads(state_file.read_text(encoding="utf-8"))
    replay_calls = state.get("replay_calls", [])
    assert len(replay_calls) == 1, f"Expected exactly 1 DLQ replay call, got: {replay_calls}"
    assert set(replay_calls[0].get("entry_ids", [])) == {
        "dlq-264e0aeb6bf7459fa069f50723f02066",
        "dlq-ab7005f4703c448ab7bc22e8cfc48331",
    }
    assert replay_calls[0].get("actor_id") == "bounded-source-refresh"
    assert replay_calls[0].get("tag") == "retry_exhausted"

    audits = state.get("audit_records", [])
    assert len(audits) >= 1
    assert audits[0]["action_type"] == "source_ingestion.scheduled_run.recovered"

    post_entries = state.get("dlq_entries", [])
    assert all(e.get("status") == "replayed" for e in post_entries)
    frontier = (state.get("frontier") or [])[0]
    assert frontier.get("status") == "done"


def test_bounded_refresh_different_connector_dlq_refused_or_left_for_strict_failure(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [
            {
                "entry_id": "dlq-other-conn-12345",
                "status": "pending",
                "reason": "external egress denied: code=host_not_allowlisted host='api.polygon.io'",
                "event": {
                    "event_type": "source_ingestion.scheduled_run_failed",
                    "payload": {
                        "connector_id": "us-polygon-market",
                        "frontier_id": "frontier-us-12345",
                        "error": "external egress denied: code=host_not_allowlisted host='api.polygon.io'",
                    },
                },
            }
        ],
        "frontier": [
            {
                "frontier_id": "frontier-us-12345",
                "connector_id": "us-polygon-market",
                "status": "failed",
                "last_error": "external egress denied: code=host_not_allowlisted host='api.polygon.io'",
            }
        ],
    }
    bin_dir, state_file, _events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, "Refresh must fail closed when DLQ has different connector failures"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert not state.get("replay_calls"), "Must not replay DLQ entries for different connectors"
    unresolved = [e for e in state.get("dlq_entries", []) if e.get("status") == "pending"]
    assert len(unresolved) == 1


def test_bounded_refresh_different_failure_reason_dlq_refused_or_left_for_strict_failure(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [
            {
                "entry_id": "dlq-schema-fail-12345",
                "status": "pending",
                "reason": "schema validation error: unexpected null close in daily series",
                "event": {
                    "event_type": "source_ingestion.scheduled_run_failed",
                    "payload": {
                        "connector_id": "tw-twse-tpex-official-market",
                        "frontier_id": "frontier-94a821378db3",
                        "error": "schema validation error: unexpected null close in daily series",
                    },
                },
            }
        ],
        "frontier": [
            {
                "frontier_id": "frontier-94a821378db3",
                "connector_id": "tw-twse-tpex-official-market",
                "status": "failed",
                "last_error": "schema validation error: unexpected null close in daily series",
            }
        ],
    }
    bin_dir, state_file, _events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, "Refresh must fail closed when DLQ has non-egress failure reasons"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert not state.get("replay_calls"), "Must not replay DLQ entries with non-egress failure reasons"


def test_bounded_refresh_running_frontier_dlq_refused_or_left_for_strict_failure(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [dict(CANONICAL_TW_PENDING_DLQ_ENTRIES[0])],
        "frontier": [
            {
                "frontier_id": "frontier-94a821378db3",
                "connector_id": "tw-twse-tpex-official-market",
                "status": "running",
                "last_error": CANONICAL_TW_FAILED_FRONTIER["last_error"],
            }
        ],
    }
    bin_dir, state_file, _events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, "Refresh must fail closed when frontier is in running state"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert not state.get("replay_calls"), "Must not replay DLQ entries for running frontiers"


def test_recover_bounded_source_refresh_dlq_http_contract(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [dict(e) for e in CANONICAL_TW_PENDING_DLQ_ENTRIES],
        "frontier": [dict(CANONICAL_TW_FAILED_FRONTIER)],
    }
    bin_dir, state_file, _events_file, _output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"

    # Extract recover_bounded_source_refresh_dlq function from deploy_nonprod_vm.sh and run it directly
    code = f"""
eval "$(sed -n '/^recover_bounded_source_refresh_dlq()/,/^execute_bounded_source_refresh_entrypoint()/p' "{DEPLOY_SCRIPT}" | sed '$d')"
recover_bounded_source_refresh_dlq "true" "tw-twse-tpex-official-market"
"""
    proc = subprocess.run(
        ["bash", "-c", code],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Direct recover_bounded_source_refresh_dlq call failed: {proc.stderr}\n{proc.stdout}"
    assert "recovering 2 eligible egress-denied DLQ entries" in proc.stdout
    assert "DLQ recovery completed: all 2 entries terminalized" in proc.stdout

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(state.get("replay_calls", [])) == 1
    call = state["replay_calls"][0]
    assert call["tag"] == "retry_exhausted"
    assert call["actor_id"] == "bounded-source-refresh"
    assert set(call["entry_ids"]) == {
        "dlq-264e0aeb6bf7459fa069f50723f02066",
        "dlq-ab7005f4703c448ab7bc22e8cfc48331",
    }


def test_recover_bounded_source_refresh_dlq_overlimit_refused_before_post(tmp_path: Path):
    # 21 eligible DLQ entries (> 20 limit)
    dlq_entries = []
    for i in range(21):
        dlq_entries.append({
            "entry_id": f"dlq-entry-{i:03d}",
            "status": "pending",
            "reason": CANONICAL_TW_PENDING_DLQ_ENTRIES[0]["reason"],
            "event": {
                "event_type": "source_ingestion.scheduled_run_failed",
                "payload": {
                    "connector_id": "tw-twse-tpex-official-market",
                    "frontier_id": "frontier-94a821378db3",
                    "error": CANONICAL_TW_PENDING_DLQ_ENTRIES[0]["event"]["payload"]["error"],
                },
            },
        })
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": dlq_entries,
        "frontier": [dict(CANONICAL_TW_FAILED_FRONTIER)],
    }
    bin_dir, state_file, _events_file, _output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"

    code = f"""
eval "$(sed -n '/^recover_bounded_source_refresh_dlq()/,/^execute_bounded_source_refresh_entrypoint()/p' "{DEPLOY_SCRIPT}" | sed '$d')"
recover_bounded_source_refresh_dlq "true" "tw-twse-tpex-official-market"
"""
    proc = subprocess.run(
        ["bash", "-c", code],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected overlimit to fail closed, got returncode 0:\n{proc.stdout}"
    assert "exceeds maximum limit 20; refusing replay before mutation" in proc.stderr
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert not state.get("replay_calls"), "Must not execute any DLQ replay POST mutation when count exceeds limit"
    unresolved = [e for e in state.get("dlq_entries", []) if e.get("status") == "pending"]
    assert len(unresolved) == 21


def test_recover_bounded_source_refresh_dlq_fails_closed_on_non_success_readback(tmp_path: Path):
    # (a) Replay returns replay_failed (reproducing counterexample source-dlq-6407-replay-failed-counterexample.json)
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [dict(e) for e in CANONICAL_TW_PENDING_DLQ_ENTRIES],
        "frontier": [dict(CANONICAL_TW_FAILED_FRONTIER)],
        "mock_replay_target_status": "replay_failed",
    }
    bin_dir, state_file, _events_file, _output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"

    code = f"""
eval "$(sed -n '/^recover_bounded_source_refresh_dlq()/,/^execute_bounded_source_refresh_entrypoint()/p' "{DEPLOY_SCRIPT}" | sed '$d')"
recover_bounded_source_refresh_dlq "true" "tw-twse-tpex-official-market"
"""
    proc = subprocess.run(
        ["bash", "-c", code],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected non-success status to fail closed, got 0:\n{proc.stdout}"
    assert "DLQ recovery failed: selected entries not successfully terminalized" in proc.stderr
    assert "non-success status 'replay_failed'" in proc.stderr
    assert "all 2 entries terminalized" not in proc.stdout

    # (b) Selected entry is dropped / missing from post-replay readback
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["mock_replay_target_status"] = "replayed"
    state["mock_replay_drop_entries"] = True
    for e in state["dlq_entries"]:
        e["status"] = "pending"
    state_file.write_text(json.dumps(state), encoding="utf-8")

    proc_missing = subprocess.run(
        ["bash", "-c", code],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc_missing.returncode != 0, f"Expected missing entry in readback to fail closed, got 0:\n{proc_missing.stdout}"
    assert "missing from post-replay DLQ readback" in proc_missing.stderr
    assert "all 2 entries terminalized" not in proc_missing.stdout


def test_recover_bounded_source_refresh_dlq_fails_closed_on_timeout_budget(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [dict(e) for e in CANONICAL_TW_PENDING_DLQ_ENTRIES],
        "frontier": [dict(CANONICAL_TW_FAILED_FRONTIER)],
        "mock_replay_delay_seconds": 1.0,
    }
    bin_dir, _state_file, _events_file, _output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"

    code = f"""
eval "$(sed -n '/^recover_bounded_source_refresh_dlq()/,/^execute_bounded_source_refresh_entrypoint()/p' "{DEPLOY_SCRIPT}" | sed '$d')"
recover_bounded_source_refresh_dlq "true" "tw-twse-tpex-official-market" "0.2"
"""
    proc = subprocess.run(
        ["bash", "-c", code],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected timeout budget exhaustion to fail closed, got 0:\n{proc.stdout}"
    assert ("DLQ replay API request failed:" in proc.stderr or "timeout budget exhausted" in proc.stderr)
    assert "all 2 entries terminalized" not in proc.stdout


def test_recover_bounded_source_refresh_dlq_refuses_flat_legacy_api_shape(tmp_path: Path):
    flat_dlq_entries = [
        {
            "entry_id": "dlq-flat-legacy-1",
            "status": "pending",
            "reason": "external egress denied: code=host_not_allowlisted host='openapi.twse.com.tw'",
            "event_type": "source_ingestion.scheduled_run_failed",
            "payload": {
                "connector_id": "tw-twse-tpex-official-market",
                "frontier_id": "frontier-94a821378db3",
                "error": "external egress denied: code=host_not_allowlisted host='openapi.twse.com.tw'",
            },
        }
    ]
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": flat_dlq_entries,
        "frontier": [dict(CANONICAL_TW_FAILED_FRONTIER)],
    }
    bin_dir, state_file, _events_file, _output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"

    code = f"""
eval "$(sed -n '/^recover_bounded_source_refresh_dlq()/,/^execute_bounded_source_refresh_entrypoint()/p' "{DEPLOY_SCRIPT}" | sed '$d')"
recover_bounded_source_refresh_dlq "true" "tw-twse-tpex-official-market"
"""
    proc = subprocess.run(
        ["bash", "-c", code],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert "missing nested event structure in DLQ entry" in proc.stdout
    assert "no eligible egress-denied DLQ entries found for recovery" in proc.stdout
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert not state.get("replay_calls"), "Must not call replay API for entries with missing nested event structure"


def test_bounded_refresh_stale_projector_image_guard_fails_closed(tmp_path: Path):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "projector_image_sha": "stale-sha-2026-10-05",
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected refresh to fail closed on stale projector image, got 0:\n{proc.stdout}"
    assert "stale_projector_image" in proc.stderr
    assert "source-ingest-agora-projector image revision stale-sha-2026-10-05 != expected abc123" in proc.stderr
    events = [json.loads(line) for line in events_file.read_text().splitlines() if line]
    assert not any(e.get("event") == "compose_run" for e in events), "One-shot containers must not start on stale projector image"


def test_bounded_refresh_accepts_valid_built_projector_image_when_container_absent(tmp_path: Path):
    # Regression for run 38212356787: genuine projector image was built with matching revision,
    # but no projector container was created, so compose images -q returns empty.
    # The post-build lookup must inspect the built image and proceed.
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "projector_container_compose_image_id": "",  # absent projector container
        "built_projector_image_id": "sha256:0fedd6c77271dc29bf6425461cac284df85a6454d656e363d67646ec9ee24b2e",
        "projector_image_sha": "abc123",  # matching GIT_SHA
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Expected refresh to succeed with absent projector container, failed:\n{proc.stderr}"
    assert "stale_projector_image" not in proc.stderr
    events = [json.loads(line) for line in events_file.read_text().splitlines() if line]
    assert any(e.get("event") == "compose_run" and "source-ingest-agora-projector" in e.get("args", []) for e in events)


def test_bounded_refresh_built_projector_image_used_over_old_container_image(tmp_path: Path):
    # An old projector container image exists with a stale OCI revision,
    # but the newly built projector image has the valid matching revision.
    # The lookup must inspect the built image, not the old container image.
    old_container_img_id = "sha256:" + "9" * 64
    new_built_img_id = "sha256:" + "b" * 64
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "projector_container_compose_image_id": old_container_img_id,
        "built_projector_image_id": new_built_img_id,
        "image_revisions": {
            old_container_img_id: "stale-container-rev-20261001",
            new_built_img_id: "abc123",
        },
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Expected refresh to succeed using built image, failed:\n{proc.stderr}"
    assert "stale_projector_image" not in proc.stderr
    events = [json.loads(line) for line in events_file.read_text().splitlines() if line]
    assert any(e.get("event") == "compose_run" and "source-ingest-agora-projector" in e.get("args", []) for e in events)


def test_bounded_refresh_missing_built_projector_image_fails_closed(tmp_path: Path):
    # Built projector image is missing (e.g. build failure or prune).
    # The lookup must fail closed before one-shot start.
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "built_projector_image_present": False,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected refresh to fail closed on missing built image, got 0:\n{proc.stdout}"
    assert "stale_projector_image" in proc.stderr
    assert "source-ingest-agora-projector image revision missing != expected abc123" in proc.stderr
    events = [json.loads(line) for line in events_file.read_text().splitlines() if line]
    assert not any(e.get("event") == "compose_run" for e in events), "One-shot containers must not start when image is missing"


def test_bounded_refresh_phase_ordering_waits_for_scheduler_before_projector_launch(tmp_path: Path):
    # Regression for run 38240659167: scheduler and projector were launched concurrently;
    # Agora projector finished before new source was persisted.
    # The phase loop must sequentially wait for source-ingest-scheduler before launching source-ingest-agora-projector.
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "built_projector_image_id": "sha256:0fedd6c77271dc29bf6425461cac284df85a6454d656e363d67646ec9ee24b2e",
        "projector_image_sha": "abc123",
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Refresh failed: {proc.stderr}\n{proc.stdout}"
    events = [json.loads(line) for line in events_file.read_text().splitlines() if line]
    runs = [e for e in events if e.get("event") == "compose_run"]
    assert len(runs) == 2, f"Expected 2 compose_run events, got {len(runs)}"
    assert "source-ingest-scheduler" in runs[0]["args"], "First run must be source-ingest-scheduler"
    assert "source-ingest-agora-projector" in runs[1]["args"], "Second run must be source-ingest-agora-projector"

    # Verify that inspects (waiting for scheduler completion) happened before projector was launched
    inspect_events = [e for e in events if e.get("event") == "docker_inspect_status"]
    scheduler_inspects = [e for e in inspect_events if "source-ingest-scheduler" in str(e.get("target", ""))]
    assert scheduler_inspects, "Must inspect scheduler status during bounded wait"
    assert scheduler_inspects[0]["t"] < runs[1]["t"], "Scheduler must be waited on before projector is launched"


def test_bounded_refresh_reproduces_run38240659167_causal_defect_concurrent_projector_rejected_by_readback(tmp_path: Path):
    # Causal defect reproduction from actual run 38240659167:
    # Projector completed at 11:11:11 before new source persisted at 11:11:22, so Agora projection
    # carried older run ingest-e53a86463995, rejecting the binding gate at 11:11:46.
    # The readback gate must strictly reject when Agora projection does not bind new receipt/run/source.
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "built_projector_image_id": "sha256:0fedd6c77271dc29bf6425461cac284df85a6454d656e363d67646ec9ee24b2e",
        "projector_image_sha": "abc123",
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "agora_projection": {
            "row1": {
                "connectorId": "tw-twse-tpex-official-market",
                "ingestRunId": "ingest-e53a86463995",  # older run id from run 38240659167
                "sourceId": "tw-official:tw_price_daily:TWSE:2330:90e323e6754e2e9e",
                "asOf": "2026-10-08T14:30:00+08:00",
                "freshness": {
                    "sourceTimestamp": "2026-10-08T14:30:00+08:00",
                    "sourceTimeStatus": "valid",
                    "status": "stale",
                    "stale": True,
                },
            }
        },
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_with_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected readback to reject stale Agora projection, got 0:\n{proc.stdout}"
    assert "Agora projection does not bind the new receipt/run/source" in proc.stderr
    assert not output_file.exists() or json.loads(output_file.read_text()).get("status") != "completed"


def test_bounded_refresh_failed_readback_restores_steady_scheduler_and_removes_bounded_containers(tmp_path: Path):
    # Regression for run 38240659167 line 1035: when readback validation failed under set -euo pipefail,
    # returning from execute_bounded_source_refresh_entrypoint destroyed function-local steady_ids,
    # causing an unbound variable crash in the outer EXIT trap and leaving steady scheduler stopped (exited 137).
    # Fix: local-scope cleanup executes restore_bounded_source_refresh before return, cleanly restarting
    # steady scheduler, removing named bounded containers, restoring egress to deny, and preserving failing exit.
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "built_projector_image_id": "sha256:0fedd6c77271dc29bf6425461cac284df85a6454d656e363d67646ec9ee24b2e",
        "projector_image_sha": "abc123",
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "agora_projection": {
            "row1": {
                "connectorId": "tw-twse-tpex-official-market",
                "ingestRunId": "ingest-e53a86463995",  # mismatched run to trigger readback failure
                "sourceId": "tw-official:tw_price_daily:TWSE:2330:90e323e6754e2e9e",
            }
        },
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_with_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected refresh to fail closed on readback failure, got 0:\n{proc.stdout}"
    assert "steady_ids: unbound variable" not in proc.stderr
    assert "Agora projection does not bind the new receipt/run/source" in proc.stderr
    assert not output_file.exists() or json.loads(output_file.read_text()).get("status") != "completed"

    events = [json.loads(line) for line in events_file.read_text().splitlines() if line]

    # Verify bounded containers were removed
    rm_events = [e for e in events if e.get("event") == "docker_rm"]
    assert rm_events, "Named bounded containers must be removed on failure cleanup"
    removed_names = [name for e in rm_events for name in e.get("names", [])]
    assert "pantheon-bounded-refresh-source-ingest-scheduler" in removed_names
    assert "pantheon-bounded-refresh-source-ingest-agora-projector" in removed_names

    # Verify steady scheduler was restarted
    start_events = [e for e in events if e.get("event") == "docker_start"]
    assert start_events, "Steady scheduler container must be restarted on failure cleanup"
    started_names = [name for e in start_events for name in e.get("names", [])]
    assert "cid-source-ingest-scheduler" in started_names

    # Verify external egress and controller mode were restored to deny / reconcile_only
    assert any(e.get("event") == "posture_clear" for e in events), "the bounded posture must be dropped"


def test_bounded_refresh_failed_one_shot_restores_steady_scheduler(tmp_path: Path):
    # When a bounded one-shot container fails during execution, failure cleanup
    # must restart steady scheduler and remove bounded containers without unbound variable errors.
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "built_projector_image_id": "sha256:0fedd6c77271dc29bf6425461cac284df85a6454d656e363d67646ec9ee24b2e",
        "projector_image_sha": "abc123",
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [dict(CANONICAL_TW_PENDING_DLQ_ENTRIES[0])],  # forces exit code 1 for scheduler
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected one-shot failure to fail closed, got 0:\n{proc.stdout}"
    assert "steady_ids: unbound variable" not in proc.stderr

    events = [json.loads(line) for line in events_file.read_text().splitlines() if line]
    start_events = [e for e in events if e.get("event") == "docker_start"]
    assert start_events, "Steady scheduler container must be restarted on one-shot failure"
    started_names = [name for e in start_events for name in e.get("names", [])]
    assert "cid-source-ingest-scheduler" in started_names


def test_bounded_refresh_launch_failure_restores_steady_scheduler_and_removes_bounded_containers(tmp_path: Path):
    # Regression for launch failure / raw errexit (exit code 42) before container starts:
    # When docker compose run fails during launch, script-scoped variables ensure
    # failure cleanup executes completely, restarts steady scheduler, removes named bounded containers,
    # and preserves the failing return code without unbound variable errors.
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "built_projector_image_id": "sha256:0fedd6c77271dc29bf6425461cac284df85a6454d656e363d67646ec9ee24b2e",
        "projector_image_sha": "abc123",
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "dlq_entries": [],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    docker = bin_dir / "docker"
    delegate = bin_dir / "original-owned-docker-stub"
    docker.rename(delegate)
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import os,sys,json\n"
        "from pathlib import Path\n"
        "a=sys.argv[1:]\n"
        'if "run" in a and "--name" in a and "pantheon-bounded-refresh-source-ingest-scheduler" in a:\n'
        f"    p=Path({repr(str(events_file))})\n"
        '    p.open("a").write(json.dumps({"event":"QA_owned_scheduler_launch_failed","args":a})+"\\n")\n'
        "    sys.exit(42)\n"
        f"os.execv({repr(str(delegate))}, [{repr(str(delegate))}]+a)\n"
    )
    docker.chmod(0o755)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 42, f"Expected launch failure return code 42, got {proc.returncode}:\n{proc.stdout}\n{proc.stderr}"
    assert "steady_ids: unbound variable" not in proc.stderr
    assert not output_file.exists() or json.loads(output_file.read_text()).get("status") != "completed"

    events = [json.loads(line) for line in events_file.read_text().splitlines() if line]

    # Verify launch failure occurred
    assert any(e.get("event") == "QA_owned_scheduler_launch_failed" for e in events)

    # Verify bounded containers were removed on cleanup
    rm_events = [e for e in events if e.get("event") == "docker_rm"]
    assert rm_events, "Named bounded containers must be removed on failure cleanup"
    removed_names = [name for e in rm_events for name in e.get("names", [])]
    assert "pantheon-bounded-refresh-source-ingest-scheduler" in removed_names
    assert "pantheon-bounded-refresh-source-ingest-agora-projector" in removed_names

    # Verify steady scheduler was restarted on cleanup
    start_events = [e for e in events if e.get("event") == "docker_start"]
    assert start_events, "Steady scheduler container must be restarted on launch failure"
    started_names = [name for e in start_events for name in e.get("names", [])]
    assert "cid-source-ingest-scheduler" in started_names

    # Verify runtime restored to egress deny
    assert any(e.get("event") == "posture_clear" for e in events), "the bounded posture must be dropped"


def _steady_containers_for_case(case: str) -> list[dict[str, Any]]:
    if case == "positive":
        return [
            {
                "id": "0d124a6305c2800d280fcb5751c95bfa25eb695d138d26a21bd343b6e62542c5",
                "name": "/pantheon-bounded-refresh-source-ingest-scheduler",
                "status": "exited",
            },
            {
                "id": "847ed9fb5e7ab6722f7bf65d0525a0e27dd90437deddd496c5965904f666b565",
                "name": "/pantheon-source-ingest-scheduler-1",
                "status": "running",
                "env": [
                    "PANTHEON_TENANT_ID=tenant-dev",
                    "PANTHEON_ENV=dev",
                    "GIT_SHA=abc123",
                    "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1",
                ],
            },
        ]
    if case == "stopped_only":
        return [
            {
                "id": "0d124a6305c2800d280fcb5751c95bfa25eb695d138d26a21bd343b6e62542c5",
                "name": "/pantheon-bounded-refresh-source-ingest-scheduler",
                "status": "exited",
            }
        ]
    if case == "ambiguous_live":
        return [
            {
                "id": "847ed9fb5e7ab6722f7bf65d0525a0e27dd90437deddd496c5965904f666b565",
                "status": "running",
                "env": [
                    "PANTHEON_TENANT_ID=tenant-dev",
                    "PANTHEON_ENV=dev",
                    "GIT_SHA=abc123",
                ],
            },
            {
                "id": "1111111111111111111111111111111111111111111111111111111111111111",
                "status": "running",
                "env": [
                    "PANTHEON_TENANT_ID=tenant-dev",
                    "PANTHEON_ENV=dev",
                    "GIT_SHA=abc123",
                ],
            },
        ]
    raise ValueError(f"Unknown case: {case}")


@pytest.mark.parametrize(
    "case",
    ["positive", "stopped_only", "ambiguous_live"],
)
def test_bounded_refresh_steady_container_selection(tmp_path: Path, case: str):
    # Parameterized tests sharing duplicate setup across steady selection cases:
    # - positive: running steady scheduler alongside stopped bounded containers; running status filter
    #   selects only steady container, reads steady env, runs sequentially, validates real readback,
    #   restarts steady scheduler, and leaves old one-shots stopped.
    # - stopped_only: only stopped bounded containers exist; running query returns empty, deploy-time
    #   values fail closed before mutation, and old one-shots are not started.
    # - ambiguous_live: multiple running steady containers exist; running query returns multiline IDs,
    #   deploy-time lookup fails closed before mutation without first-ID fallback, and no containers mutate.
    scheduler_containers = _steady_containers_for_case(case)
    initial_state: dict[str, Any] = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "built_projector_image_id": "sha256:0fedd6c77271dc29bf6425461cac284df85a6454d656e363d67646ec9ee24b2e",
        "projector_image_sha": "abc123",
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "compose_service_containers": {
            "source-ingest-scheduler": scheduler_containers,
            "source-ingest-agora-projector": [
                {
                    "id": "f9e6c68db2cc6202b23878fa3c6615fa873ff3c49f446bfdeb523d6c078387cd",
                    "name": "/pantheon-bounded-refresh-source-ingest-agora-projector",
                    "status": "exited",
                }
            ],
        },
    }
    if case == "positive":
        # Positive steady selection reaches real bounded execution and exercises
        # actual original receipt/run/source readback validation via _deploy_script_with_readback.
        # Testing real binding rejection where Agora projection does not bind new receipt/run/source
        # proves entry reaches source, waits Source before Agora, validates readback rejection,
        # cleanly restarts only steady scheduler, and leaves old one-shots stopped.
        initial_state["agora_projection"] = {
            "row1": {
                "connectorId": "tw-twse-tpex-official-market",
                "ingestRunId": "ingest-e53a86463995",
                "sourceId": "tw-official:tw_price_daily:TWSE:2330:90e323e6754e2e9e",
            }
        }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        ["bash", str(_deploy_script_with_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    events = [json.loads(line) for line in events_file.read_text().splitlines() if line] if events_file.exists() else []

    if case == "positive":
        assert proc.returncode != 0, f"Expected readback binding rejection to fail closed, got 0:\n{proc.stdout}"
        assert "steady_scheduler_deploy_values_missing" not in proc.stderr
        assert "Agora projection does not bind the new receipt/run/source" in proc.stderr
        assert not output_file.exists() or json.loads(output_file.read_text()).get("status") != "completed"

        # Verify stopped containers: only steady scheduler 847ed9... was stopped, NOT 0d124a...
        stop_events = [e for e in events if e.get("event") == "docker_stop"]
        assert stop_events, "Steady scheduler must be stopped before bounded run"
        stopped_ids = [cid for e in stop_events for cid in e.get("names", [])]
        assert "847ed9fb5e7ab6722f7bf65d0525a0e27dd90437deddd496c5965904f666b565" in stopped_ids
        assert "0d124a6305c2800d280fcb5751c95bfa25eb695d138d26a21bd343b6e62542c5" not in stopped_ids
        assert "f9e6c68db2cc6202b23878fa3c6615fa873ff3c49f446bfdeb523d6c078387cd" not in stopped_ids

        # Verify sequential runs: scheduler ran before projector
        runs = [e for e in events if e.get("event") == "compose_run"]
        assert len(runs) == 2
        assert "source-ingest-scheduler" in runs[0]["args"]
        assert "source-ingest-agora-projector" in runs[1]["args"]

        # Verify restarted containers: ONLY steady scheduler 847ed9... was restarted, NOT 0d124a...
        start_events = [e for e in events if e.get("event") == "docker_start"]
        assert start_events, "Steady scheduler must be restarted on completion"
        started_ids = [cid for e in start_events for cid in e.get("names", [])]
        assert "847ed9fb5e7ab6722f7bf65d0525a0e27dd90437deddd496c5965904f666b565" in started_ids
        assert "0d124a6305c2800d280fcb5751c95bfa25eb695d138d26a21bd343b6e62542c5" not in started_ids
        assert "f9e6c68db2cc6202b23878fa3c6615fa873ff3c49f446bfdeb523d6c078387cd" not in started_ids

        # Verify egress restored to deny
        assert any(e.get("event") == "posture_clear" for e in events), "the bounded posture must be dropped"

    elif case == "stopped_only":
        assert proc.returncode != 0, f"Expected stopped-only steady scheduler to fail closed, got 0:\n{proc.stdout}"
        assert "steady_scheduler_deploy_values_missing" in proc.stderr
        assert not output_file.exists() or json.loads(output_file.read_text()).get("status") != "completed"

        # Old stopped container must NOT be started
        start_events = [e for e in events if e.get("event") == "docker_start"]
        started_ids = [cid for e in start_events for cid in e.get("names", [])]
        assert "0d124a6305c2800d280fcb5751c95bfa25eb695d138d26a21bd343b6e62542c5" not in started_ids
        # No containers stopped
        assert not any(e.get("event") == "docker_stop" for e in events)
        # No compose run
        assert not any(e.get("event") == "compose_run" for e in events)

    elif case == "ambiguous_live":
        assert proc.returncode != 0, f"Expected ambiguous live identity to fail closed, got 0:\n{proc.stdout}"
        assert "steady_scheduler_deploy_values_missing" in proc.stderr
        assert not output_file.exists() or json.loads(output_file.read_text()).get("status") != "completed"

        # No containers stopped
        assert not any(e.get("event") == "docker_stop" for e in events)
        # No containers started
        assert not any(e.get("event") == "docker_start" for e in events)
        # No compose run
        assert not any(e.get("event") == "compose_run" for e in events)


def test_workflow_dispatches_taifex_ssf_contracts_after_twse_with_separate_connector_and_hosts():
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = data["jobs"]["refresh"]["steps"]
    by_id = {step.get("id"): (idx, step) for idx, step in enumerate(steps) if step.get("id")}

    assert "refresh" in by_id, "Missing TWSE refresh step id=refresh"
    assert "taifex_refresh" in by_id, "Missing TAIFEX refresh step id=taifex_refresh"
    twse_idx, twse_step = by_id["refresh"]
    taifex_idx, taifex_step = by_id["taifex_refresh"]
    assert twse_idx < taifex_idx, "Official market refresh must run first to deliver opens before the guard"
    twse_if = twse_step.get("if") or ""
    # Only the post-publication FinMind polling crons or dedicated broker window may skip TWSE; never a prior-step outcome.
    assert "steps." not in twse_if and "failure()" not in twse_if, "TWSE market refresh must never be prevented by a TAIFEX failure"
    assert not twse_if or "env.REFRESH_SLOT" in twse_if

    assert twse_step["env"]["SOURCE_INGEST_BOUNDED_CONNECTOR_ID"] == "tw-twse-tpex-official-market"
    assert twse_step["env"]["SOURCE_INGEST_BOUNDED_DATASET"] == "tw_price_daily"
    assert twse_step["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == "openapi.twse.com.tw,www.tpex.org.tw"

    assert taifex_step["env"]["SOURCE_INGEST_BOUNDED_CONNECTOR_ID"] == "tw-taifex-futures-options-chip"
    assert taifex_step["env"]["SOURCE_INGEST_BOUNDED_DATASET"] == "taifex_ssf_contracts"
    assert taifex_step["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == "openapi.taifex.com.tw,www.taifex.com.tw"
    assert taifex_step.get("continue-on-error") is True
    assert "--non-blocking" in taifex_step["run"]
    assert "--connector-id tw-taifex-futures-options-chip" in taifex_step["run"]
    assert "--allowed-hosts openapi.taifex.com.tw,www.taifex.com.tw" in taifex_step["run"]
    assert "--dataset taifex_ssf_contracts" in taifex_step["run"]

    stop_step = next(s for s in steps if s.get("name") == "Stop heartbeat and release lease")
    assert stop_step["env"]["REFRESH_OUTCOME"] == "${{ steps.refresh.outcome }}"
    assert stop_step["env"]["TAIFEX_REFRESH_OUTCOME"] == "${{ steps.taifex_refresh.outcome }}"
    assert '"${REFRESH_OUTCOME}" =~ ^(success|skipped)$ && "${TAIFEX_REFRESH_OUTCOME}" =~ ^(success|skipped)$' in stop_step["run"]


def test_refresh_entrypoint_taifex_connector_runs_bounded_pull_and_restores_egress_deny(tmp_path: Path):
    initial_env = [
        "PANTHEON_EXTERNAL_EGRESS=deny",
        "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
        "PORT=8097",
        "DATABASE_URL=postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon",
    ]
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": initial_env,
    }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        [
            "bash",
            str(_deploy_script_without_readback(tmp_path)),
            "--refresh-only",
            "--force",
            "--connector-id",
            "tw-taifex-futures-options-chip",
            "--allowed-hosts",
            "openapi.taifex.com.tw,www.taifex.com.tw",
            "--dataset",
            "taifex_ssf_contracts",
            "--output",
            str(output_file),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"TAIFEX refresh failed: {proc.stderr}\n{proc.stdout}"
    assert output_file.exists()
    out_data = json.loads(output_file.read_text(encoding="utf-8"))
    assert out_data.get("status") == "completed"

    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    bounded_up = next(e for e in events if e.get("event") == "posture_apply")
    assert bounded_up["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert not any(e.get("event") == "compose_up" for e in events), "source-ingest must not be recreated"
    assert bounded_up["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == "openapi.taifex.com.tw,www.taifex.com.tw"

    runs = [e for e in events if e.get("event") == "compose_run"]
    assert len(runs) == 2
    scheduler_run = next(r for r in runs if "source-ingest-scheduler" in r["args"])
    assert "SOURCE_INGEST_BOUNDED_DATASET=taifex_ssf_contracts" in scheduler_run["args"]

    recorded_state = json.loads(_state_file.read_text(encoding="utf-8"))
    configured_conns = recorded_state.get("configured_connectors") or []
    assert len(configured_conns) == 1
    conn_payload = configured_conns[0]["connector"]
    fetch_payload = configured_conns[0]["fetch"]
    assert conn_payload["connector_id"] == "tw-taifex-futures-options-chip"
    assert fetch_payload["adapter_config"]["dataset"] == "taifex_ssf_contracts"
    assert fetch_payload["request"]["dataset"] == "taifex_ssf_contracts"
    assert fetch_payload["adapter_config"]["contracts"] == ["2330"]

    active_schedules = recorded_state.get("active_universe_schedules") or []
    assert len(active_schedules) == 1
    assert active_schedules[0]["enqueue"] is True
    assert active_schedules[0]["rules"][0]["connector_id"] == "tw-taifex-futures-options-chip"
    assert active_schedules[0]["rules"][0]["dataset"] == "taifex_ssf_contracts"
    assert [m["symbol"] for m in active_schedules[0]["members"]] == ["2330"]

    # The serving container keeps its ID: desired_state.json is written into it
    assert recorded_state.get("written_desired_state_cid") == "cid-source-ingest"
    written_desired = recorded_state.get("written_desired_state") or {}
    assert any(
        r.get("dataset") == "taifex_ssf_contracts"
        and r.get("connector_candidates") == ["tw-taifex-futures-options-chip"]
        for r in (written_desired.get("personas") or [{}])[0].get("required_data_sources", [])
    )
    exec_events = [e for e in events if e.get("event") == "docker_exec"]
    assert len(exec_events) == 2
    assert all(e.get("cid") == "cid-source-ingest" for e in exec_events)

    assert any(e.get("event") == "posture_clear" for e in events)
    assert not any(e.get("event") == "compose_up" for e in events)


@pytest.mark.parametrize(
    ("failure_flag", "expected_error"),
    [
        ("fail_token_exec", "failed to read controller_token from running source-ingest container cid-source-ingest"),
        ("empty_token_exec", "empty controller_token for running source-ingest container cid-source-ingest"),
        ("fail_desired_state_exec", "failed to write bounded desired_state.json into source-ingest container cid-source-ingest"),
    ],
)
def test_refresh_entrypoint_taifex_fails_closed_on_token_or_desired_state_exec_failure(
    tmp_path: Path, failure_flag: str, expected_error: str
):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": [
            "PANTHEON_EXTERNAL_EGRESS=deny",
            "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
            "PORT=8097",
        ],
        failure_flag: True,
    }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    test_env.pop("SOURCE_INGEST_CONTROLLER_TOKEN", None)
    test_env.pop("SOURCE_INGEST_CONTROLLER_TOKEN_FILE", None)

    proc = subprocess.run(
        [
            "bash",
            str(_deploy_script_without_readback(tmp_path)),
            "--refresh-only",
            "--force",
            "--connector-id",
            "tw-taifex-futures-options-chip",
            "--allowed-hosts",
            "openapi.taifex.com.tw,www.taifex.com.tw",
            "--dataset",
            "taifex_ssf_contracts",
            "--output",
            str(output_file),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected failure for {failure_flag}, got 0:\n{proc.stdout}"
    assert expected_error in proc.stderr
    assert "prepared bounded source refresh dataset" not in proc.stdout
    assert not output_file.exists() or json.loads(output_file.read_text(encoding="utf-8")).get("status") != "completed"
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    assert not any(e.get("event") == "compose_run" for e in events)
    assert any(e.get("event") == "posture_clear" for e in events)


def test_refresh_entrypoint_taifex_non_force_proceeds_when_twse_fresh_and_enforces_ssf_readback(tmp_path: Path):
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

    fresh_twse_snapshot = {
        "snapshot_id": "snap-2026-11-06",
        "event_time": "2026-11-06T06:30:00Z",
        "observed_at": "2026-11-06T07:05:00Z",
        "calendar_evidence": governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-11-06"),
        "lineage": {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:receipt-2026-11-06"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        },
    }
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": [
            "PANTHEON_EXTERNAL_EGRESS=deny",
            "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
            "PORT=8097",
            "DATABASE_URL=postgresql://pantheon_app:pantheon_app@postgres:5432/pantheon",
        ],
        "snapshots": {"2330.TW": fresh_twse_snapshot},
        "receipts": [],
        "readback_connectors": [],
        "container_logs": json.dumps({"tick": 1, "ran_frontier_runs": [{
            "connector_id": "tw-taifex-futures-options-chip", "frontier_id": "fr-1",
            "run_date": "2026-11-05", "ingest_run_id": "run-taifex-ssf-1"}]}),
        "post_run_receipts": [{
            "connector_id": "tw-taifex-futures-options-chip",
            "status": "completed",
            "typed_failure": None,
            "source_timestamp": "2026-11-06T07:15:00Z",
            "source_timestamp_status": "valid",
            "created_at": "2030-01-01T00:00:00Z",
            "finished_at": "2030-01-01T00:00:00Z",
            "ingest_run_id": "run-taifex-ssf-1",
            "normalized_count": 1,
        }],
        "post_run_readback_connectors": [{
            "connector_id": "tw-taifex-futures-options-chip",
            "desired_state": {"dataset": "taifex_ssf_contracts"},
            "freshness": {
                "latest_receipt": {"ingest_run_id": "run-taifex-ssf-1", "normalized_count": 1},
                "source_timestamp_status": "valid",
                "last_success_at": "2030-01-01T00:00:00Z",
            },
            "latest_source_record": {
                "source_id": "tw-taifex:taifex_ssf_contracts:QFF:202611:abc123",
                "status": "normalized",
                "metadata": {
                    # Verifier binds to the same pinned preflight clock (2026-11-06T08:00:00Z -> published 2026-11-05).
                    "date": (ssf_day := "2026-11-05"),
                    "price_date": ssf_day,
                    "underlying_code": "2330",
                    "contract": "QFF",
                    "contract_month": "202611",
                    "contract_id": "ssf:QFF:202611",
                    "dataset": "taifex_ssf_contracts",
                    "schema_hash": "tw_taifex_ssf_contracts.v1",
                    "normalized_row": {
                        "date": ssf_day, "price_date": ssf_day, "underlying_code": "2330",
                        "contract": "QFF", "contract_month": "202611", "contract_id": "ssf:QFF:202611",
                        "snapshot_scope_mode": "scoped", "snapshot_scope": ["2330"],
                        "snapshot_observed_underlyings": ["2330"], "snapshot_empty_underlyings": [],
                        "snapshot_contract_ids": ["ssf:QFF:202611"],
                        "snapshot_contracts": ["QFF"],
                        "snapshot_contract_underlyings": {"QFF": "2330"},
                        "snapshot_record_count": 1, "snapshot_market_date": ssf_day,
                        "raw_market_row": {"Date": ssf_day.replace("-", "")},
                    },
                },
                "provenance": {
                    "source_ingest_run_id": "run-taifex-ssf-1",
                    "dataset": "taifex_ssf_contracts",
                    "schema_hash": "tw_taifex_ssf_contracts.v1",
                },
            },
        }],
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    test_env["PANTHEON_REFRESH_PREFLIGHT_NOW"] = "2026-11-06T08:00:00Z"

    # Run WITHOUT --force and WITH real verify_bounded_source_refresh_readback
    proc = subprocess.run(
        [
            "bash",
            str(DEPLOY_SCRIPT),
            "--refresh-only",
            "--connector-id",
            "tw-taifex-futures-options-chip",
            "--allowed-hosts",
            "openapi.taifex.com.tw,www.taifex.com.tw",
            "--dataset",
            "taifex_ssf_contracts",
            "--output",
            str(output_file),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Non-force TAIFEX refresh with real readback failed: {proc.stderr}\n{proc.stdout}"
    out_data = json.loads(output_file.read_text(encoding="utf-8"))
    assert out_data.get("status") == "completed"

    # Now verify that if post-run readback returns taifex_futures_chip instead of taifex_ssf_contracts, readback verification fails closed
    bad_state = json.loads(state_file.read_text(encoding="utf-8"))
    bad_state["receipts"] = []
    bad_state["readback_connectors"] = []
    bad_state["post_run_readback_connectors"] = [{
        "connector_id": "tw-taifex-futures-options-chip",
        "desired_state": {"dataset": "taifex_futures_chip"},
        "freshness": {
            "latest_receipt": {"ingest_run_id": "run-taifex-ssf-1"},
            "source_timestamp_status": "valid",
        },
        "latest_source_record": {
            "source_id": "tw-taifex:taifex_futures_chip:TX:foreign_investors:abc123",
            "status": "normalized",
            "metadata": {
                "date": "2026-11-06",
                "dataset": "taifex_futures_chip",
                "schema_hash": "tw_taifex_futures_chip.v1",
            },
            "provenance": {
                "source_ingest_run_id": "run-taifex-ssf-1",
                "dataset": "taifex_futures_chip",
                "schema_hash": "tw_taifex_futures_chip.v1",
            },
        },
    }]
    state_file.write_text(json.dumps(bad_state), encoding="utf-8")
    bad_output = tmp_path / "bad_output.json"
    proc_bad = subprocess.run(
        [
            "bash",
            str(DEPLOY_SCRIPT),
            "--refresh-only",
            "--connector-id",
            "tw-taifex-futures-options-chip",
            "--allowed-hosts",
            "openapi.taifex.com.tw,www.taifex.com.tw",
            "--dataset",
            "taifex_ssf_contracts",
            "--output",
            str(bad_output),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc_bad.returncode != 0, "Expected TAIFEX refresh to fail closed when readback dataset is taifex_futures_chip"
    assert "taifex_ssf_contracts" in proc_bad.stderr



@pytest.mark.parametrize(
    "bad_hosts",
    [
        "openapi.taifex.com.tw",
        "www.taifex.com.tw",
        "openapi.twse.com.tw,www.twse.com.tw,www.tpex.org.tw,openapi.taifex.com.tw,www.taifex.com.tw",
        "*.taifex.com.tw,www.taifex.com.tw",
    ],
)
def test_refresh_entrypoint_taifex_rejects_merged_or_wrong_hosts(tmp_path: Path, bad_hosts: str):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    proc = subprocess.run(
        [
            "bash",
            str(_deploy_script_without_readback(tmp_path)),
            "--refresh-only",
            "--force",
            "--connector-id",
            "tw-taifex-futures-options-chip",
            "--allowed-hosts",
            bad_hosts,
            "--dataset",
            "taifex_ssf_contracts",
            "--output",
            str(output_file),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0, f"Expected TAIFEX refresh to reject hosts {bad_hosts}"
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line] if events_file.exists() else []
    assert not any(
        e.get("event") == "posture_apply"
        for e in events
    )


def test_refresh_entrypoint_taifex_weekend_skip_records_outcome_without_container_mutation(tmp_path: Path):
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

    fresh_twse_snapshot = {
        "snapshot_id": "snap-2026-11-06",
        "event_time": "2026-11-06T06:30:00Z",
        "observed_at": "2026-11-06T07:05:00Z",
        "calendar_evidence": governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-11-06"),
        "lineage": {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:receipt-2026-11-06"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        },
    }
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "snapshots": {"2330.TW": fresh_twse_snapshot},
        "readback_connectors": [
            {
                "connector_id": "tw-taifex-futures-options-chip",
                "freshness": {
                    "last_success_at": "2026-11-07T00:30:00Z",
                    "latest_receipt": {"ingest_run_id": "run-ssf-20261106", "normalized_count": 1},
                    "source_timestamp_status": "valid",
                    "status": "fresh",
                },
                "latest_source_record": {
                    "source_id": "tw-taifex:taifex_ssf_contracts:CDF:202611:20261106",
                    "status": "normalized",
                    "metadata": {
                        "dataset": "taifex_ssf_contracts",
                        "schema_hash": "tw_taifex_ssf_contracts.v1",
                        "date": "2026-11-06",
                        "underlying_code": "2330",
                        "normalized_row": {
                            "date": "2026-11-06", "underlying_code": "2330",
                            "snapshot_scope_mode": "scoped", "snapshot_scope": ["2330"],
                            "snapshot_observed_underlyings": ["2330"], "snapshot_empty_underlyings": [],
                            "snapshot_contract_ids": ["ssf:CDF:202611"], "snapshot_contracts": ["CDF"],
                            "snapshot_contract_underlyings": {"CDF": "2330"}, "snapshot_record_count": 1,
                            "snapshot_market_date": "2026-11-06",
                        },
                    },
                    "provenance": {
                        "source_ingest_run_id": "run-ssf-20261106",
                        "dataset": "taifex_ssf_contracts",
                        "schema_hash": "tw_taifex_ssf_contracts.v1",
                        "trade_date": "2026-11-06",
                    },
                },
            }
        ],
    }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    # Sunday 2026-11-08 22:21:20 Asia/Taipei (run 42488948670)
    test_env["PANTHEON_REFRESH_PREFLIGHT_NOW"] = "2026-11-08T14:21:20Z"

    proc = subprocess.run(
        [
            "bash",
            str(DEPLOY_SCRIPT),
            "--refresh-only",
            "--non-blocking",
            "--connector-id",
            "tw-taifex-futures-options-chip",
            "--allowed-hosts",
            "openapi.taifex.com.tw,www.taifex.com.tw",
            "--dataset",
            "taifex_ssf_contracts",
            "--output",
            str(output_file),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Expected weekend TAIFEX skip to exit 0, got:\n{proc.stderr}"
    assert output_file.exists()
    out_data = json.loads(output_file.read_text(encoding="utf-8"))
    assert out_data["status"] == "skipped"
    assert out_data["reason"] == "weekend"
    assert out_data["log"] == ""
    assert out_data["connector_id"] == "tw-taifex-futures-options-chip"
    assert out_data["dataset"] == "taifex_ssf_contracts"

    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line] if events_file.exists() else []
    assert not any(e.get("event") in ("compose_up", "compose_run", "docker_stop") for e in events)


def test_refresh_entrypoint_taifex_non_blocking_failure_continues_and_records_redacted_log_while_twse_fails_closed(
    tmp_path: Path,
):
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkZXYifQ.c2lnbmF0dXJlLXZhbHVl"
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": [
            "PANTHEON_EXTERNAL_EGRESS=deny",
            "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
            "PORT=8097",
        ],
        "dlq_entries": [dict(CANONICAL_TW_PENDING_DLQ_ENTRIES[0])],
        "container_logs": (
            "ControllerTickError: desired-state reconcile failed closed: conflicts=1 unsupported=0\n"
            f"Authorization: Bearer secret-taifex-token-999 jwt={jwt}\n"
        ),
    }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)

    patched_script = _deploy_script_without_readback(tmp_path)

    # 1. TAIFEX with --non-blocking continues (exit 0), records status/reason/redacted log, and restores egress=deny
    proc_taifex = subprocess.run(
        [
            "bash",
            str(patched_script),
            "--refresh-only",
            "--non-blocking",
            "--connector-id",
            "tw-taifex-futures-options-chip",
            "--allowed-hosts",
            "openapi.taifex.com.tw,www.taifex.com.tw",
            "--dataset",
            "taifex_ssf_contracts",
            "--output",
            str(output_file),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc_taifex.returncode == 0, f"Expected non-blocking TAIFEX failure to exit 0, got {proc_taifex.returncode}:\n{proc_taifex.stderr}"
    assert output_file.exists()
    taifex_outcome = json.loads(output_file.read_text(encoding="utf-8"))
    assert taifex_outcome["status"] == "failed"
    assert "bounded source refresh service source-ingest-scheduler exited with code 1" in taifex_outcome["reason"]
    assert "ControllerTickError: desired-state reconcile failed closed: conflicts=1 unsupported=0" in taifex_outcome["log"]
    assert "Bearer [REDACTED]" in taifex_outcome["log"]
    assert "[REDACTED_JWT]" in taifex_outcome["log"]
    assert "secret-taifex-token-999" not in taifex_outcome["log"]
    assert "eyJhbGciOiJIUzI1NiJ9" not in taifex_outcome["log"]

    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    bounded_up = next(e for e in events if e.get("event") == "posture_apply")
    assert bounded_up["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert not any(e.get("event") == "compose_up" for e in events), "source-ingest must not be recreated"
    assert bounded_up["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == "openapi.taifex.com.tw,www.taifex.com.tw"
    assert any(e.get("event") == "posture_clear" for e in events), "the bounded posture must be dropped"
    assert not any(e.get("event") == "compose_up" for e in events)

    # 2. TWSE refresh failure on the same state keeps today's fail-closed behaviour (returncode != 0)
    twse_output = tmp_path / "twse_output.json"
    proc_twse = subprocess.run(
        [
            "bash",
            str(patched_script),
            "--refresh-only",
            "--output",
            str(twse_output),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc_twse.returncode != 0, "TWSE refresh failure must remain fail-closed"


def test_workflow_finmind_broker_refresh_is_bounded_nonblocking_and_secret_safe():
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = data["jobs"]["refresh"]["steps"]
    step = next(s for s in steps if s.get("id") == "finmind_refresh")
    assert step.get("continue-on-error") is True
    assert step["env"]["SOURCE_INGEST_BOUNDED_CONNECTOR_ID"] == "tw-finmind-broker-daily-report"
    assert step["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == "api.finmindtrade.com,storage.googleapis.com"
    assert step["env"]["FINMIND_API_TOKEN"] == "${{ secrets.FINMIND_API_TOKEN }}"
    assert "--allowed-hosts api.finmindtrade.com,storage.googleapis.com" in step["run"]
    assert "missing_credential" in step["run"]
    assert "${#FINMIND_API_TOKEN}" in step["run"]
    assert 'echo "${FINMIND_API_TOKEN}"' not in step["run"]
    twse_idx = next(i for i, s in enumerate(steps) if s.get("id") == "refresh")
    assert twse_idx < steps.index(step)


def test_finmind_token_flows_through_compose_and_deploy_script():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert compose.count("FINMIND_API_TOKEN: ${FINMIND_API_TOKEN:-}") == 2
    script = (ROOT / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    assert 'FINMIND_API_TOKEN=$(shell_quote "${FINMIND_API_TOKEN:-}")' in script
    deploy_wf = (ROOT / ".github/workflows/nonprod-deploy.yml").read_text(encoding="utf-8")
    assert "FINMIND_API_TOKEN: ${{ secrets.FINMIND_API_TOKEN }}" in deploy_wf


@pytest.mark.parametrize(
    "bad_hosts",
    ["api.finmindtrade.com", "storage.googleapis.com", "api.finmindtrade.com,storage.googleapis.com,openapi.twse.com.tw"],
)
def test_refresh_entrypoint_finmind_rejects_wrong_hosts(tmp_path: Path, bad_hosts: str):
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
    }
    bin_dir, _s, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)
    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force",
         "--connector-id", "tw-finmind-broker-daily-report", "--allowed-hosts", bad_hosts,
         "--dataset", "tw_broker_top", "--output", str(output_file)],
        env=test_env, capture_output=True, text=True, cwd=str(ROOT),
    )
    assert proc.returncode != 0
    assert "unsupported bounded source refresh connector" not in proc.stderr + proc.stdout
    events = [json.loads(l) for l in events_file.read_text().splitlines() if l] if events_file.exists() else []
    assert not any(e.get("event") == "posture_apply" for e in events)


def test_finmind_token_reaches_both_remote_prefixes_and_bounded_compose_env():
    script = (ROOT / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    refresh_part, normal_part = script.split('    command_prefix+=" bash -s"\n  else\n', 1)
    assert 'FINMIND_API_TOKEN=$(shell_quote "${FINMIND_API_TOKEN:-}")' in refresh_part
    assert 'FINMIND_API_TOKEN=$(shell_quote "${FINMIND_API_TOKEN:-}")' in normal_part.split("assert_", 1)[0][:6000]
    # The supplied secret overrides a stale/empty recorded container value for the bounded window.
    assert 'env["FINMIND_API_TOKEN"] = finmind_token' in script


def test_finmind_dataset_is_tw_broker_top_everywhere():
    script = (ROOT / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    wf = (ROOT / ".github/workflows/dev-tw-market-refresh.yml").read_text(encoding="utf-8")
    assert "tw_broker_daily_report" not in script + wf
    assert 'dataset != "tw_broker_top"' in script
    assert "SOURCE_INGEST_BOUNDED_DATASET: tw_broker_top" in wf


def test_finmind_prepare_and_missing_secret_paths_exist():
    script = (ROOT / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")
    assert "FinMindTaiwanBrokerDailyReportAdapter(connector_id=connector_id)" in script
    assert '=~ ^(tw-taifex-futures-options-chip|tw-finmind-broker-daily-report)$ ]]; then\n    extra_bounded_env_args' in script
    guard = script.index(
        '=~ ^(tw-finmind-broker-daily-report|tw-finmind-kbar-1m|tw-finmind-monthly-revenue|tw-finmind-quarterly-statements|tw-finmind-valuation)$ && -z "${FINMIND_API_TOKEN:-}"'
    )
    resolve = script.index("  resolve_bounded_source_refresh_active_symbols\n  local broker_whole_market=false")
    assert guard < resolve
    assert '"skipped" "missing_credential"' in script[guard:guard + 600]
    # The default collector bypasses active-symbol freshness, then enters the bounded runtime before I/O.
    hook = script.index("    run_finmind_broker_whole_market || true\n", resolve)
    assert resolve < script.index('preflight_output="$(check_taiwan_refresh_preflight', resolve) < hook
    assert script.index('manage_source_ingest_refresh_runtime "${steady_env}" "bounded"', resolve) < hook


# --- COLLECTOR-STEADY-PULL-RESTORE-20261112: restore keeps the steady Collector pull ---

_COLLECTOR_TEST_HOST = "collector.example.test"


def _run_refresh_with_steady_mode(
    tmp_path: Path, steady_mode_env: list[str], *, fail_readback: bool, collector_host: str | None = _COLLECTOR_TEST_HOST
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    initial_state: dict[str, Any] = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "steady_lease_env": steady_mode_env,
    }
    if fail_readback:
        initial_state["built_projector_image_id"] = "sha256:0fedd6c77271dc29bf6425461cac284df85a6454d656e363d67646ec9ee24b2e"
        initial_state["projector_image_sha"] = "abc123"
        initial_state["agora_projection"] = {
            "row1": {
                "connectorId": "tw-twse-tpex-official-market",
                "ingestRunId": "ingest-e53a86463995",
                "sourceId": "tw-official:tw_price_daily:TWSE:2330:90e323e6754e2e9e",
            }
        }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)
    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    if collector_host:
        test_env["PANTHEON_COLLECTOR_HOST"] = collector_host
    else:
        test_env.pop("PANTHEON_COLLECTOR_HOST", None)
    script = _deploy_script_with_readback(tmp_path) if fail_readback else _deploy_script_without_readback(tmp_path)
    proc = subprocess.run(
        ["bash", str(script), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env, capture_output=True, text=True, cwd=str(ROOT),
    )
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    return proc, events


def _last_restore_up(events: list[dict[str, Any]], egress: str) -> dict[str, Any]:
    ups = [
        e for e in events
        if e.get("event") == "compose_up"
        and "source-ingest" in e.get("services", [])
        and e["env"].get("PANTHEON_EXTERNAL_EGRESS") == egress
    ]
    assert ups, "no restore compose up observed"
    return ups[-1]


@pytest.mark.parametrize("fail_readback", [False, True])
def test_bounded_refresh_restore_keeps_configured_steady_collector_pull(tmp_path: Path, fail_readback: bool):
    proc, events = _run_refresh_with_steady_mode(
        tmp_path, ["SOURCE_INGEST_CONTROLLER_MODE=collector_steady_pull", "SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=1", "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1"], fail_readback=fail_readback
    )
    assert (proc.returncode != 0) is fail_readback, f"{proc.stdout}\n{proc.stderr}"
    restore = _last_restore_up(events, "allowlist")
    assert restore["env"]["PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS"] == _COLLECTOR_TEST_HOST
    assert restore["env"]["SOURCE_INGEST_CONTROLLER_MODE"] == "collector_steady_pull"
    assert "to collector_steady_pull" in proc.stdout + proc.stderr


@pytest.mark.parametrize("fail_readback", [False, True])
def test_bounded_refresh_restore_never_invents_steady_pull(tmp_path: Path, fail_readback: bool):
    # Prior steady posture was reconcile_only: restore must not widen it.
    proc, events = _run_refresh_with_steady_mode(
        tmp_path, ["SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1", "SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=1"], fail_readback=fail_readback
    )
    restore = _last_restore_up(events, "allowlist")
    assert restore["env"]["SOURCE_INGEST_CONTROLLER_MODE"] == "reconcile_only"


def test_bounded_refresh_restore_drops_steady_pull_without_collector_host(tmp_path: Path):
    proc, events = _run_refresh_with_steady_mode(
        tmp_path, ["SOURCE_INGEST_CONTROLLER_MODE=collector_steady_pull", "SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=1", "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1"], fail_readback=False, collector_host=None
    )
    restore = _last_restore_up(events, "deny")
    assert restore["env"]["SOURCE_INGEST_CONTROLLER_MODE"] == "reconcile_only"


@pytest.mark.parametrize(("sig_name", "expected_rc"), [("INT", 130), ("TERM", 143)])
def test_bounded_refresh_terminating_signal_restores_and_exits_nonzero(tmp_path: Path, sig_name: str, expected_rc: int):
    # COLLECTOR-STEADY-PULL-RESTORE-20261112 (Codex2 P1): a terminating INT/TERM must
    # restore the steady Collector pull, exit with 128+signal, and never go on to
    # launch the projector or write a completed outcome.
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "sha256:" + "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "steady_lease_env": [
            "SOURCE_INGEST_CONTROLLER_MODE=collector_steady_pull",
            "SOURCE_INGEST_CONTROLLER_LEASE_SECONDS=0",
            "SOURCE_INGEST_CONTROLLER_INTERVAL_SECONDS=1",
        ],
    }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)
    docker = bin_dir / "docker"
    delegate = bin_dir / "original-owned-docker-stub"
    docker.rename(delegate)
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import os,sys,json,signal\n"
        "from pathlib import Path\n"
        "a=sys.argv[1:]\n"
        'if "run" in a and "--name" in a and "pantheon-bounded-refresh-source-ingest-scheduler" in a:\n'
        f"    Path({repr(str(events_file))}).open('a').write(json.dumps({{'event':'QA_signal_sent'}})+'\\n')\n"
        f"    os.kill(os.getppid(), signal.SIG{sig_name})\n"
        "    sys.exit(0)\n"
        f"os.execv({repr(str(delegate))}, [{repr(str(delegate))}]+a)\n"
    )
    docker.chmod(0o755)
    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    test_env["PANTHEON_COLLECTOR_HOST"] = _COLLECTOR_TEST_HOST
    proc = subprocess.run(
        ["bash", str(_deploy_script_without_readback(tmp_path)), "--refresh-only", "--force", "--output", str(output_file)],
        env=test_env, capture_output=True, text=True, cwd=str(ROOT),
    )
    assert proc.returncode == expected_rc, f"{proc.returncode}\n{proc.stdout}\n{proc.stderr}"
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    assert any(e.get("event") == "QA_signal_sent" for e in events)
    restore = _last_restore_up(events, "allowlist")
    assert restore["env"]["SOURCE_INGEST_CONTROLLER_MODE"] == "collector_steady_pull"
    sent = next(i for i, e in enumerate(events) if e.get("event") == "QA_signal_sent")
    assert not any("projector" in json.dumps(e) and e.get("event") in {"docker_run", "run"} for e in events[sent + 1:])
    assert not output_file.exists() or json.loads(output_file.read_text()).get("status") != "completed"


@pytest.mark.parametrize(
    "now,expected",
    [
        ("2026-11-13T05:30:00Z", "2026-11-12"),  # 13:30 Taipei Nov13: SSF publishes 06:50 T+1
        ("2026-11-13T22:49:59Z", "2026-11-12"),  # 06:49:59 Taipei Nov14: still unpublished
        ("2026-11-13T22:50:00Z", "2026-11-13"),  # 06:50:00 Taipei Nov14: published
        ("2026-11-16T02:00:00Z", "2026-11-13"),  # Monday morning -> Friday
    ],
)
def test_taifex_bounded_prepare_targets_latest_closed_session(now: str, expected: str) -> None:
    _run_taifex_prepare(now, None, expected)


def test_taifex_bounded_prepare_keeps_session_selected_at_refresh_start_across_cutoff() -> None:
    # Started 06:49:59 Taipei Nov14 (Nov13 unpublished -> Nov12); preparation runs after 06:50.
    _run_taifex_prepare("2026-11-13T22:51:00Z", "2026-11-13T22:49:59Z", "2026-11-12")
    # Without the carried selection the later wall clock selects Nov13.
    _run_taifex_prepare("2026-11-13T22:51:00Z", None, "2026-11-13")


def _run_taifex_prepare(now: str, selected_at: str | None, expected: str) -> None:
    import http.server
    import threading

    script = _deploy_script_text()
    body = script.split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]
    posted: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posted.append({"path": self.path, **body})
            if self.path.endswith("/active-universe/schedule"):
                raw = json.dumps({
                    "enqueued_items": [{
                        "frontier_id": f"fr-{body.get('run_date', '')}",
                        "connector_id": "tw-taifex-futures-options-chip",
                        "job_parameters": {
                            "dataset": "taifex_ssf_contracts",
                            "contracts": [m["symbol"] for m in (body.get("members") or [])],
                            "run_date": body.get("run_date"),
                        },
                    }]
                }).encode("utf-8")
            else:
                raw = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_PUT = do_POST

        def do_GET(self) -> None:
            raw = b'{"frontier": []}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        proc = _exec_embedded_python(
            body,
            ["tw-taifex-futures-options-chip", "taifex_ssf_contracts", "2330.TW,0050.TW,2317.TW"],
            env={
                "SOURCE_INGEST_API_URL": f"http://127.0.0.1:{server.server_port}",
                "SOURCE_INGEST_CONTROLLER_TOKEN": "t",
                **({"SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT": selected_at} if selected_at else {}),
            },
            label="prepare",
            fixed_now=now,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert proc.returncode == 0, proc.stderr
    schedule = next(item for item in posted if item["path"].endswith("/active-universe/schedule"))
    assert schedule["run_date"] == expected


def _latest_closed_taipei_session(now: datetime) -> str:
    from services.source_ingestion.controller_worker import _latest_eligible_session

    return _latest_eligible_session("tw-taifex-futures-options-chip", now).isoformat()


def _run_embedded_readback_verifier(
    tmp_path: Path,
    *,
    started: str,
    record_meta: dict,
    symbols: str = "2330.TW",
    freshness_payload: dict | None = None,
    normalized_count: int | None = None,
    selected_at: str | None = None,
    receipt_at_override: str | None = None,
    source_id: str | None = None,
    extra_env: dict[str, str] | None = None,
    storage_refs: dict | None = None,
) -> Any:
    script = _deploy_script_text()
    start = script.index("<<'PY'\nimport json\nimport math\n", script.index("verify_bounded_source_refresh_readback() {"))
    body = script[start + len("<<'PY'\n"):].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script)
    run = "run-ssf-1"
    meta = dict(record_meta)
    nr = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), dict) else {}
    has_snap = any(k.startswith("snapshot_") for k in (*meta.keys(), *nr.keys()))
    if not has_snap:
        u = str(meta.get("underlying_code") or nr.get("underlying_code") or "").strip()
        d = str(meta.get("date") or nr.get("date") or "").strip()[:10]
        meta["normalized_row"] = {
            **nr,
            **({"date": d} if d else {}),
            **({"underlying_code": u} if u else {}),
            **({"contract_id": "ssf:QFF:202611"} if u else {}),
            "snapshot_scope_mode": "scoped",
            "snapshot_scope": [u] if u else [],
            "snapshot_observed_underlyings": [u] if u else [],
            "snapshot_empty_underlyings": [],
            "snapshot_contract_ids": ["ssf:QFF:202611"] if u else [],
            "snapshot_contracts": ["QFF"] if u else [],
            "snapshot_contract_underlyings": {"QFF": u} if u else {},
            "snapshot_record_count": 1,
            "snapshot_market_date": d,
        }
    rec_count = normalized_count if normalized_count is not None else (
        int(nr["snapshot_record_count"]) if isinstance(nr.get("snapshot_record_count"), int) else 1
    )
    receipt_at = receipt_at_override or (datetime.fromisoformat(started.replace("Z", "+00:00")) + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta, fixture_refs = _ssf_evidence(meta, run, rec_count)
    if storage_refs is None:
        storage_refs = fixture_refs
    else:
        meta["raw_storage_refs"] = list(storage_refs["raw_refs"])  # the writer's own refs, nothing filled in
    receipts = {"receipts": [{
        "connector_id": "tw-taifex-futures-options-chip", "status": "completed", "typed_failure": None,
        "source_timestamp": "2026-11-12T07:15:00Z", "source_timestamp_status": "valid",
        "created_at": receipt_at, "finished_at": receipt_at, "ingest_run_id": run,
        "normalized_count": rec_count, "storage_refs": storage_refs,
    }]}
    eff_sid = source_id or ("tw-taifex:taifex_ssf_contracts:QFF:202611:abc" if not has_snap else "tw-taifex:taifex_ssf_contracts:AAF:202701:abc")
    readback = {"connectors": [{
        "connector_id": "tw-taifex-futures-options-chip",
        "freshness": {**(freshness_payload or {}), "latest_receipt": {"ingest_run_id": run, "normalized_count": rec_count}, "source_timestamp_status": "valid",
                      "latest_run": {"ingest_run_id": run, "normalized_count": rec_count, "status": "completed"}},
        "latest_source_record": {
            "source_id": eff_sid, "status": "normalized",
            "metadata": {"dataset": "taifex_ssf_contracts", "schema_hash": "tw_taifex_ssf_contracts.v1", **meta},
            "provenance": {"source_ingest_run_id": run, "dataset": "taifex_ssf_contracts", "schema_hash": "tw_taifex_ssf_contracts.v1"},
        },
    }]}
    for name, payload in (("receipts", receipts), ("readback", readback), ("projection", {})):
        tmp_path.mkdir(parents=True, exist_ok=True)
        (tmp_path / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    env = {"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers, **(extra_env or {})}
    if selected_at is not None:
        env["SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT"] = selected_at
    return _exec_embedded_python(
        body,
        [
            "tw-taifex-futures-options-chip",
            started,
            str(tmp_path / "receipts.json"),
            str(tmp_path / "readback.json"),
            str(tmp_path / "projection.json"),
            symbols,
            "taifex_ssf_contracts",
        ],
        env=env,
        label="verify",
    )


@pytest.mark.parametrize(
    "started,meta,message",
    [
        ("2026-11-13T02:48:00Z", {"date": "2026-11-12", "underlying_code": "2330"}, None),
        ("2026-11-13T02:48:00Z", {"date": "2026-11-11", "underlying_code": "2330"}, "requested session"),
        ("2026-11-13T02:48:00Z", {"date": "2026-11-13", "underlying_code": "2330"}, "requested session"),
        ("2026-11-13T02:48:00Z", {"date": "2026-11-12", "underlying_code": "9999", "contract": "ZZF"}, "outside active scope"),
        ("2026-11-13T05:30:00Z", {"date": "2026-11-13", "underlying_code": "2330"}, None),
        # Started before the 13:30 close, receipt finished after it: still the Nov12 session.
        ("2026-11-13T05:29:59Z", {"date": "2026-11-12", "underlying_code": "2330"}, None),
        ("2026-11-13T05:29:59Z", {"date": "2026-11-13", "underlying_code": "2330"}, "requested session"),
    ],
)
def test_taifex_terminal_verifier_binds_requested_session_and_scope(tmp_path: Path, started: str, meta: dict, message: str | None) -> None:
    proc = _run_embedded_readback_verifier(tmp_path, started=started, record_meta=meta)
    if message is None:
        assert proc.returncode == 0, proc.stderr
    else:
        assert proc.returncode != 0 and message in proc.stderr, proc.stderr


def test_chip_terminal_verifier_binds_dataset_schema_venue_run_and_source_session(tmp_path):
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
    script_text = _deploy_script_text()
    body = script_text.split('verify_bounded_source_refresh_readback() {', 1)[1].split("<<'PY'\n", 1)[1].split('\nPY\n', 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script_text)
    for cid, profile in TW_CHIP_REFRESH_PROFILES.items():
        if profile.get('company_profile'):
            continue  # not a trading session: test_company_profile_* below
        dataset = profile['dataset']
        is_fund = profile['base'] == 'tw-finmind-fundamentals'
        prefix = 'finmind' if is_fund else ('tw-taifex' if profile['base'] == 'tw-taifex-futures-options-chip' else 'tw-official')
        default_date = (
            '2026-10-31' if dataset == 'tw_monthly_revenue'
            else '2026-09-30' if dataset == 'tw_financial_statement'
            else '2026-11-12' if cid == 'tw-official-twse-margin-balances'
            else '2026-11-13'
        )
        stale_date = (
            '2026-09-30' if dataset == 'tw_monthly_revenue'
            else '2026-03-31' if dataset == 'tw_financial_statement'
            else '2026-11-12' if dataset == 'tw_valuation_bwibbu'
            else '2026-11-11'
        )
        venue = profile.get('venues', ['TAIFEX'])[0]
        identity = ('TX:202701:regular' if dataset == 'taifex_tx_daily'
                    else 'MARKET:ALL' if prefix == 'tw-taifex' else f'{venue}:market')
        record = {'source_id': f'{prefix}:{dataset}:{identity}:recorded',
                  'metadata': {'dataset': dataset, 'schema_hash': profile['schema_hash'],
                               'date': default_date, 'venue': profile.get('venues', ['TAIFEX'])[0],
                               'provider_listed_count': 1000, 'ingest_time': '2026-11-13T11:00:30Z'},
                  'provenance': {'dataset': dataset, 'source_ingest_run_id': 'chip-run'}}
        receipts = {'receipts': [{'connector_id': cid, 'status': 'completed', 'typed_failure': None,
                                 'source_timestamp': '2026-11-13T10:00:00Z', 'source_timestamp_status': 'valid',
                                 'finished_at': '2026-11-13T11:01:00Z', 'ingest_run_id': 'chip-run',
                                 'normalized_count': 1000}]}
        (tmp_path / 'receipts.json').write_text(json.dumps(receipts))
        (tmp_path / 'projection.json').write_text('{}')
        cases = [({}, {}, True), ({'dataset': 'other'}, {}, False), ({'schema_hash': 'wrong'}, {}, False),
                 ({'date': ''}, {}, False), ({'date': stale_date}, {}, False),
                 ({}, {'source_ingest_run_id': 'old-run'}, False)]
        if is_fund:
            cases.append(({'as_of_date': '2026-11-13'}, {}, True))
            cases.append(({'as_of_date': '2026-11-12'}, {}, False))
            if dataset in ('tw_monthly_revenue', 'tw_financial_statement'):
                # Session date in period_end field must fail same-kind comparison.
                cases.append(({'date': '2026-11-13'}, {}, False))
        else:
            # Scheduled session (2026-11-12) is published; unclosed future day (2026-11-14) fails.
            cases.append(({'date': '2026-11-12'}, {}, True))
            cases.append(({'date': '2026-11-14'}, {}, False))
        if 'venues' in profile:
            cases.append(({'venue': 'TAIFEX'}, {}, False))
        for meta_patch, provenance_patch, accepted in cases:
            latest = {**record, 'metadata': {**record['metadata'], **meta_patch},
                      'provenance': {**record['provenance'], **provenance_patch}}
            # A record's dataset must agree across provenance and metadata.
            if 'dataset' in meta_patch:
                latest['provenance']['dataset'] = meta_patch['dataset']
            readback = {'connectors': [{'connector_id': cid, 'freshness': {
                'latest_receipt': {'ingest_run_id': 'chip-run', 'normalized_count': 1000},
                'source_timestamp_status': 'valid', 'status': 'fresh'},
                'latest_source_record': latest}]}
            day = str(latest['metadata'].get('date') or default_date)
            if cid not in ('tw-official-twse-margin-balances', 'tw-taifex-futures-options-chip'):
                latest['metadata'] = {**latest['metadata'],
                                      'normalized_row': {'raw_row': {'Date': day.replace('-', '')}}}
                if dataset == 'taifex_tx_daily':
                    latest['metadata']['normalized_row']['contract_id'] = f'taifex:{identity}'
            elif cid == 'tw-official-twse-margin-balances':
                # A dateless TWSE margin row is stored with the balance chain that dated it.
                latest['metadata'] = {**latest['metadata'], 'normalized_row': {'session_chain': _r10_chain(cid, day),
                                                                              'margin_previous_balance': 1}}
            readback['connectors'][0]['freshness']['latest_run'] = {
                'ingest_run_id': 'chip-run', 'normalized_count': 1000, 'status': 'completed'}
            receipts['receipts'][0]['storage_refs'] = _storage_refs(dataset, 'chip-run', 1000, day)
            (tmp_path / 'receipts.json').write_text(json.dumps(receipts))
            (tmp_path / 'readback.json').write_text(json.dumps(readback))
            proc = _exec_embedded_python(
                body,
                [cid, '2026-11-13T11:00:00Z', str(tmp_path / 'receipts.json'),
                 str(tmp_path / 'readback.json'), str(tmp_path / 'projection.json'), '', dataset],
                env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
                label="verify_chip",
            )
            assert (proc.returncode == 0) is accepted, (cid, meta_patch, proc.stderr)


def _company_profile_readback(cid, last_success_at, venue):
    return {"connectors": [{
        "connector_id": cid,
        "freshness": {"last_success_at": last_success_at,
                      "latest_receipt": {"ingest_run_id": "ingest-old", "finished_at": last_success_at}},
        "latest_source_record": {
            "source_id": "tw-official:tw_industry_classification:%s:2330:abc" % venue, "status": "normalized",
            "metadata": {"dataset": "tw_industry_classification", "schema_hash": "tw_industry_classification.v1",
                         "venue": venue, "date": "2026-12-01"},
            "provenance": {"dataset": "tw_industry_classification", "schema_hash": "tw_industry_classification.v1",
                           "source_ingest_run_id": "ingest-old"}}}]}


@pytest.mark.parametrize("cid,venue", [("tw-official-twse-industry-classification", "TWSE"),
                                       ("tw-official-tpex-industry-classification", "TPEx")])
def test_company_profile_preflight_is_one_fetch_per_venue_and_taipei_day(cid, venue):
    """TW-INDUSTRY-CLASSIFICATION-HOSTED-REFRESH-20261210 criterion 3: noop is decided from the observation time
    of the last successful fetch, before any container change; the stored record may be many days old."""
    profile = (cid, "tw_industry_classification")
    # Thu 2026-12-10 10:00 Taipei = 02:00Z; collected 2026-12-10 07:30 Taipei -> noop although the stored record is of 12-01.
    fresh = _run_preflight_script(False, datetime.fromisoformat("2026-12-10T08:00:00+00:00"), None, profile=profile,
                                  readback=_company_profile_readback(cid, "2026-12-09T23:30:00Z", venue))
    assert (fresh["status"], fresh["reason"]) == ("noop", "already_fresh"), fresh
    # The Taipei day, not the UTC day: 15:59Z on 12-10 is 23:59 Taipei 12-10, collected 12-10 08:00 Taipei is the same day.
    late = _run_preflight_script(False, datetime.fromisoformat("2026-12-10T15:59:00+00:00"), None, profile=profile,
                                 readback=_company_profile_readback(cid, "2026-12-10T00:00:00Z", venue))
    assert late["status"] == "noop", late
    # Collected on the previous Taipei day -> proceed.
    yesterday = _run_preflight_script(False, datetime.fromisoformat("2026-12-10T08:00:00+00:00"), None, profile=profile,
                                      readback=_company_profile_readback(cid, "2026-12-09T15:59:00Z", venue))
    assert (yesterday["status"], yesterday["reason"]) == ("proceed", "company_profile_not_collected_today"), yesterday
    # Never collected -> proceed.
    missing = _run_preflight_script(False, datetime.fromisoformat("2026-12-10T08:00:00+00:00"), None, profile=profile,
                                    readback={"connectors": []})
    assert (missing["status"], missing["reason"]) == ("proceed", "dataset_missing"), missing


def test_company_profile_terminal_verifier_accepts_unchanged_venue_and_binds_the_run(tmp_path):
    script_text = _deploy_script_text()
    body = script_text.split('verify_bounded_source_refresh_readback() {', 1)[1].split("<<'PY'\n", 1)[1].split('\nPY\n', 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script_text)
    cid, ds = "tw-official-tpex-industry-classification", "tw_industry_classification"
    (tmp_path / 'receipts.json').write_text(json.dumps({'receipts': [{
        'connector_id': cid, 'status': 'completed', 'typed_failure': None, 'source_timestamp': '2026-12-10T02:00:00Z',
        'source_timestamp_status': 'valid', 'finished_at': '2026-12-10T02:01:00Z', 'ingest_run_id': 'run-new',
        'normalized_count': 900}]}))
    (tmp_path / 'projection.json').write_text('{}')

    def verify(record_run, receipt_run, **meta):
        record = {'source_id': 'tw-official:%s:TPEx:6488:abc' % ds,
                  'metadata': {'dataset': ds, 'schema_hash': 'tw_industry_classification.v1', 'date': '2026-12-01',
                               'venue': 'TPEx', **meta},
                  'provenance': {'dataset': ds, 'schema_hash': meta.get('schema_hash', 'tw_industry_classification.v1'),
                                 'source_ingest_run_id': record_run}}
        (tmp_path / 'readback.json').write_text(json.dumps({'connectors': [{'connector_id': cid, 'freshness': {
            'latest_receipt': {'ingest_run_id': receipt_run}, 'source_timestamp_status': 'valid', 'status': 'fresh'},
            'latest_source_record': record}]}))
        return _exec_embedded_python(
            body,
            [cid, '2026-12-10T02:00:00Z', str(tmp_path / 'receipts.json'),
             str(tmp_path / 'readback.json'), str(tmp_path / 'projection.json'), '', ds],
            env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
            label="verify_company_profile",
        ).returncode

    assert verify('run-new', 'run-new') == 0                 # a changed venue: the record of this run
    assert verify('run-old', 'run-new') == 0                 # unchanged venue: stored record of an earlier run, session date is not judged
    assert verify('run-old', 'run-other') != 0               # the receipt must still bind the new run
    assert verify('run-new', 'run-new', venue='TWSE') != 0   # venue outside the profile
    assert verify('run-new', 'run-new', schema_hash='wrong') != 0


def test_finmind_fundamentals_preflight_uses_1800_taipei_rule_and_same_kind_dates():
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES

    for cid, expected_period, stale_period in (
        ("tw-finmind-monthly-revenue", "2026-10-31", "2026-09-30"),
        ("tw-finmind-quarterly-statements", "2026-09-30", "2026-06-30"),
        ("tw-finmind-valuation", "2026-11-17", "2026-11-16"),
    ):
        prof = TW_CHIP_REFRESH_PROFILES[cid]
        ds = prof["dataset"]
        # 1. Before 18:00 Taipei on 2026-11-17 (09:59:59Z -> 17:59:59 Taipei), expected session is 2026-11-16.
        before_1800 = _run_preflight_script(
            False,
            datetime.fromisoformat("2026-11-17T09:59:59+00:00"),
            None,
            profile=(cid, ds),
            readback={"connectors": []},
        )
        assert (before_1800["status"], before_1800["session_date"]) == ("proceed", "2026-11-16")

        # 2. At/after 18:00 Taipei on 2026-11-17 (19:26:06Z -> 2026-11-18 03:26:06 Taipei),
        # expected session is 2026-11-17; hosted record with finmind: prefix and period-end date noops.
        fresh_readback = {
            "connectors": [
                {
                    "connector_id": cid,
                    "freshness": {
                        "last_success_at": "2026-11-17T19:26:06Z",
                        "latest_receipt": {"ingest_run_id": "ingest-6950e836ee63", "finished_at": "2026-11-17T19:26:06Z"},
                    },
                    "latest_source_record": {
                        "source_id": f"finmind:{ds}:TWSE:2330:3cc25dbbec5d8679",
                        "status": "normalized",
                        "metadata": {
                            "dataset": ds,
                            "schema_hash": prof["schema_hash"],
                            "venue": "TWSE",
                            "date": expected_period,
                            "as_of_date": "2026-11-17",
                        },
                        "provenance": {
                            "dataset": ds,
                            "schema_hash": prof["schema_hash"],
                            "source_ingest_run_id": "ingest-6950e836ee63",
                        },
                    },
                }
            ]
        }
        fresh = _run_preflight_script(
            False,
            datetime.fromisoformat("2026-11-17T19:30:00+00:00"),
            None,
            profile=(cid, ds),
            readback=fresh_readback,
        )
        assert (fresh["status"], fresh["reason"], fresh["session_date"]) == (
            "noop",
            "already_fresh",
            "2026-11-17",
        ), (cid, fresh)

        # 3. Stale period-end or stale as_of_date proceeds with closed_session_missing.
        stale_readback = json.loads(json.dumps(fresh_readback))
        stale_readback["connectors"][0]["latest_source_record"]["metadata"]["date"] = stale_period
        stale = _run_preflight_script(
            False,
            datetime.fromisoformat("2026-11-17T19:30:00+00:00"),
            None,
            profile=(cid, ds),
            readback=stale_readback,
        )
        assert (stale["status"], stale["reason"], stale["session_date"]) == (
            "proceed",
            "closed_session_missing",
            "2026-11-17",
        ), (cid, stale)


def test_chip_preflight_does_not_require_equity_price_snapshots():
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
    for cid, profile in TW_CHIP_REFRESH_PROFILES.items():
        result = _run_preflight_script(False, datetime(2026, 11, 13, 11, tzinfo=timezone.utc), None,
                                       profile=(cid, profile['dataset']), readback={'connectors': []})
        assert result['status'] == 'proceed', (cid, result)
        assert result['reason'] != 'snapshot_missing'


def test_twse_margin_stored_empty_date_and_finmind_broker_stored_shape_readback(tmp_path: Path):
    """Acceptance 1, 2, 3, 4: hosted TWSE margin empty-date record and FinMind broker SourceRecord.to_dict() without
    top-level provenance both pass terminal readback and fail when date+event_time or symbol coverage are missing,
    including from a working directory whose scripts/deploy_nonprod_vm.sh lacks the shared-helper markers or is absent.
    """
    script_text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    body = script_text.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script_text)

    # 1. Hosted TWSE margin shape (2026-11-18T23:53:58Z, ingest-2f56b4efe47f)
    twse_receipts = {
        "receipts": [
            {
                "connector_id": "tw-official-twse-margin-balances",
                "status": "completed",
                "typed_failure": None,
                "source_timestamp": "2026-11-18T23:53:58Z",
                "source_timestamp_status": "valid",
                "started_at": "2026-11-18T23:53:58Z",
                "finished_at": "2026-11-18T23:53:58Z",
                "created_at": "2026-11-18T23:57:32Z",
                "ingest_run_id": "ingest-2f56b4efe47f",
                "normalized_count": 1310,
            }
        ]
    }
    twse_readback = {
        "connectors": [
            {
                "connector_id": "tw-official-twse-margin-balances",
                "freshness": {
                    "last_success_at": "2026-11-18T23:53:58Z",
                    "source_timestamp": "2026-11-18T23:53:58Z",
                    "source_timestamp_status": "valid",
                    "status": "fresh",
                    "latest_receipt": {
                        "ingest_run_id": "ingest-2f56b4efe47f",
                        "source_timestamp": "2026-11-18T23:53:58Z",
                        "source_timestamp_status": "valid",
                        "finished_at": "2026-11-18T23:53:58Z",
                        "normalized_count": 1310,
                    },
                },
                "latest_source_record": {
                    "source_id": "tw-official:tw_margin_short_balance:TWSE:2330:868572793d1b6354",
                    "connector_id": "tw-official-twse-margin-balances",
                    "status": "normalized",
                    "metadata": {
                        "date": "",
                        "venue": "TWSE",
                        "symbol": "2330",
                        "dataset": "tw_margin_short_balance",
                        "event_time": "",
                        "schema_hash": "tw_margin_short_balance.v1",
                        "available_time": "2026-11-18T23:53:58Z",
                        "normalized_row": {
                            "date": "",
                            "venue": "TWSE",
                            "symbol": "2330",
                            "dataset": "tw_margin_short_balance",
                            "available_time": "",
                        },
                        "provider_listed_count": 1310,
                        "source_ingest_run_id": "ingest-2f56b4efe47f",
                    },
                    "provenance": {
                        "dataset": "tw_margin_short_balance",
                        "venue": "TWSE",
                        "symbol": "2330",
                        "event_time": "",
                        "available_time": "2026-11-18T23:53:58Z",
                        "schema_hash": "tw_margin_short_balance.v1",
                        "source_ingest_run_id": "ingest-2f56b4efe47f",
                    },
                },
            }
        ]
    }
    twse_receipts["receipts"][0]["storage_refs"] = _storage_refs(
        "tw_margin_short_balance", "ingest-2f56b4efe47f", 1310, "2026-11-18")
    twse_readback["connectors"][0]["freshness"]["latest_run"] = {
        "ingest_run_id": "ingest-2f56b4efe47f", "normalized_count": 1310, "status": "completed"}
    (tmp_path / "twse_receipts.json").write_text(json.dumps(twse_receipts), encoding="utf-8")
    (tmp_path / "twse_readback.json").write_text(json.dumps(twse_readback), encoding="utf-8")
    (tmp_path / "projection.json").write_text("{}", encoding="utf-8")

    preflight_res = _run_preflight_script(
        False,
        datetime.fromisoformat("2026-11-19T00:40:00+00:00"),
        None,
        profile=("tw-official-twse-margin-balances", "tw_margin_short_balance"),
        readback=twse_readback,
    )
    assert (preflight_res["status"], preflight_res["reason"], preflight_res["session_date"]) == (
        "noop",
        "already_fresh",
        "2026-11-18",
    )

    proc_twse = _exec_embedded_python(
        body,
        [
            "tw-official-twse-margin-balances",
            "2026-11-18T23:53:00Z",
            str(tmp_path / "twse_receipts.json"),
            str(tmp_path / "twse_readback.json"),
            str(tmp_path / "projection.json"),
            "2330.TW,2317.TWSE,0050.TWSE",
            "tw_margin_short_balance",
        ],
        env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
        label="verify_twse_margin",
    )
    assert proc_twse.returncode == 0, proc_twse.stderr

    # Missing both date and event_time fails naming the missing fields.
    missing_twse = json.loads(json.dumps(twse_readback))
    missing_twse["connectors"][0]["latest_source_record"]["metadata"]["available_time"] = ""
    missing_twse["connectors"][0]["latest_source_record"]["provenance"]["available_time"] = ""
    missing_twse["connectors"][0]["freshness"]["source_timestamp"] = ""
    missing_twse["connectors"][0]["freshness"]["latest_receipt"]["source_timestamp"] = ""
    (tmp_path / "twse_missing.json").write_text(json.dumps(missing_twse), encoding="utf-8")
    proc_missing = _exec_embedded_python(
        body,
        [
            "tw-official-twse-margin-balances",
            "2026-11-18T23:53:00Z",
            str(tmp_path / "twse_receipts.json"),
            str(tmp_path / "twse_missing.json"),
            str(tmp_path / "projection.json"),
            "2330.TW,2317.TWSE,0050.TWSE",
            "tw_margin_short_balance",
        ],
        env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
        label="verify_twse_missing",
    )
    assert proc_missing.returncode != 0
    assert "metadata.date" in proc_missing.stderr and "provenance.event_time" in proc_missing.stderr

    # 2. Hosted FinMind broker SourceRecord.to_dict() shape (2026-11-18T23:41:43Z, ingest-78b81ff0f04d, no provenance key)
    fm_receipts = {
        "receipts": [
            {
                "connector_id": "tw-finmind-broker-daily-report",
                "status": "completed",
                "typed_failure": None,
                "source_timestamp": "2026-11-18T23:41:43Z",
                "source_timestamp_status": "valid",
                "finished_at": "2026-11-18T23:41:43Z",
                "ingest_run_id": "ingest-78b81ff0f04d",
            }
        ]
    }
    fm_readback = {
        "connectors": [
            {
                "connector_id": "tw-finmind-broker-daily-report",
                "freshness": {
                    "last_success_at": "2026-11-18T23:41:43Z",
                    "source_timestamp": "2026-11-18T23:41:43Z",
                    "source_timestamp_status": "valid",
                    "status": "fresh",
                    "latest_receipt": {"ingest_run_id": "ingest-78b81ff0f04d"},
                },
                "latest_source_record": {
                    "source_id": "finmind-broker-top:0050:2026-11-18:sell:f2fb94ce10285c6c",
                    "connector_id": "tw-finmind-broker-daily-report",
                    "status": "normalized",
                    "metadata": {
                        "dataset": "tw_broker_top",
                        "trade_date": "2026-11-18",
                        "source_ingest_run_id": "ingest-78b81ff0f04d",
                    },
                    "provenance": {
                        "dataset": "tw_broker_top",
                        "trade_date": "2026-11-18",
                        "source_ingest_run_id": "ingest-78b81ff0f04d",
                    },
                },
            }
        ]
    }
    fm_records = {
        "source_records": [
            {
                "source_id": f"finmind-broker-top:{sym}:2026-11-18:sell:f2fb94ce10285c6c",
                "connector_id": "tw-finmind-broker-daily-report",
                "source_type": "market",
                "title": f"FinMind broker top sell {sym} 2026-11-18 #3 群益",
                "content_ref": f"finmind://broker-top/{sym}/2026-11-18/sell/3",
                "status": "normalized",
                "trace_id": "active-universe-tw-finmind-broker-daily-report-2026-11-18",
                "created_at": "2026-11-18T23:41:43Z",
                "metadata": {
                    "dataset": "tw_broker_top",
                    "symbol": sym,
                    "trade_date": "2026-11-18",
                    "source_ingest_run_id": "ingest-78b81ff0f04d",
                    "refresh_coverage": {
                        "status": "complete",
                        "trade_date": "2026-11-18",
                        "covered_symbols": ["2330", "2317", "0050"],
                        "missing_symbols": [],
                        "requested_symbols": ["2330", "2317", "0050"],
                    },
                },
            }
            for sym in ("2330", "2317", "0050")
        ]
    }
    fm_receipts = {"receipts": _finmind_batch_evidence(fm_receipts["receipts"], fm_records["source_records"])}
    fm_readback = _with_latest_batch_state(fm_readback, fm_receipts["receipts"])
    (tmp_path / "fm_receipts.json").write_text(json.dumps(fm_receipts), encoding="utf-8")
    (tmp_path / "fm_readback.json").write_text(json.dumps(fm_readback), encoding="utf-8")
    (tmp_path / "fm_records.json").write_text(json.dumps(fm_records), encoding="utf-8")

    proc_fm = _exec_embedded_python(
        body,
        [
            "tw-finmind-broker-daily-report",
            "2026-11-18T23:38:00Z",
            str(tmp_path / "fm_receipts.json"),
            str(tmp_path / "fm_readback.json"),
            str(tmp_path / "projection.json"),
            "2330.TW,2317.TWSE,0050.TWSE",
            "tw_broker_top",
        ],
        env={
            "FINMIND_SOURCE_RECORDS_PATH": str(tmp_path / "fm_records.json"),
            "TW_REFRESH_SHARED_HELPERS_PY": shared_helpers,
        },
        label="verify_fm_broker",
    )
    assert proc_fm.returncode == 0, proc_fm.stderr

    # 3. Hosted working directory whose scripts/deploy_nonprod_vm.sh lacks markers (08d748790 copy) or is absent.
    workdir = tmp_path / "hosted_workdir"
    (workdir / "services" / "execution").mkdir(parents=True)
    for item in (ROOT / "services").iterdir():
        if item.name != "execution":
            (workdir / "services" / item.name).symlink_to(item)
    for item in (ROOT / "services" / "execution").iterdir():
        if item.name == "market_snapshot_admission.py":
            shutil.copyfile(item, workdir / "services" / "execution" / item.name)
        else:
            (workdir / "services" / "execution" / item.name).symlink_to(item)
    (workdir / "scripts").mkdir(parents=True)
    old_copy_proc = subprocess.run(
        ["git", "show", "08d748790551534411a2e168b2b3fa8bb579a391:scripts/deploy_nonprod_vm.sh"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    markerless_copy = old_copy_proc.stdout if old_copy_proc.returncode == 0 and old_copy_proc.stdout else "#!/usr/bin/env bash\n"
    assert "BEGIN_SHARED_TW_REFRESH_HELPERS" not in markerless_copy

    for mode in ("lacks_markers", "absent"):
        hosted_script = workdir / "scripts" / "deploy_nonprod_vm.sh"
        if mode == "lacks_markers":
            hosted_script.write_text(markerless_copy, encoding="utf-8")
        else:
            hosted_script.unlink(missing_ok=True)
        prev_cwd = Path.cwd()
        try:
            os.chdir(workdir)
            twse_pf = _run_preflight_script(
                False,
                datetime.fromisoformat("2026-11-19T00:40:00+00:00"),
                None,
                profile=("tw-official-twse-margin-balances", "tw_margin_short_balance"),
                readback=twse_readback,
            )
            assert (twse_pf["status"], twse_pf["reason"], twse_pf["session_date"]) == ("noop", "already_fresh", "2026-11-18")
            fm_pf = _run_preflight_script(
                False,
                datetime.fromisoformat("2026-11-19T00:40:00+00:00"),
                None,
                profile=("tw-finmind-broker-daily-report", "tw_broker_top"),
                readback=fm_readback,
                source_records=fm_records["source_records"],
            )
            assert (fm_pf["status"], fm_pf["reason"], fm_pf["session_date"]) == ("noop", "already_fresh", "2026-11-18")
        finally:
            os.chdir(prev_cwd)
        for cid, ds, started, rec_path, rb_path, extra_env in (
            (
                "tw-official-twse-margin-balances",
                "tw_margin_short_balance",
                "2026-11-18T23:53:00Z",
                tmp_path / "twse_receipts.json",
                tmp_path / "twse_readback.json",
                {},
            ),
            (
                "tw-finmind-broker-daily-report",
                "tw_broker_top",
                "2026-11-18T23:38:00Z",
                tmp_path / "fm_receipts.json",
                tmp_path / "fm_readback.json",
                {"FINMIND_SOURCE_RECORDS_PATH": str(tmp_path / "fm_records.json")},
            ),
        ):
            proc_hosted = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    f"import sys\nsys.path.insert(0, {str(workdir)!r})\nexec(compile({body!r}, 'verify', 'exec'))\n",
                    cid,
                    started,
                    str(rec_path),
                    str(rb_path),
                    str(tmp_path / "projection.json"),
                    "2330.TW,2317.TWSE,0050.TWSE",
                    ds,
                ],
                cwd=workdir,
                env={**os.environ, **_child_store_env(tmp_path), "TW_REFRESH_SHARED_HELPERS_PY": shared_helpers, **extra_env},
                text=True,
                capture_output=True,
                timeout=20,
            )
            assert proc_hosted.returncode == 0, (mode, cid, proc_hosted.stderr)



# Read-only post-merge proof must reject the historical restore failure and unrelated runs.
@pytest.mark.parametrize("case", [
    "restored", "retired", "kept", "stale_failed", "step_failed", "wrong_head",
    "wrong_workflow", "no_outcome", "noop", "zero_entry", "zero_restore",
    "echoed_counters", "echoed_receipt", "split_counters", "missing_job",
])
def test_restore_acceptance_probe_requires_the_merged_refresh_and_healthy_posture(monkeypatch, capsys, case):
    import sys
    from scripts import probe_tw_refresh_restore as probe

    run = {"head_branch": "dev", "path": ".github/workflows/dev-tw-market-refresh.yml", "status": "completed", "head_sha": "a" * 40}
    comparison = {"status": "ahead"}
    job = {"name": "Taiwan Market Daily Refresh", "id": 123, "steps": [{"name": "Verify and restore steady source-ingest posture", "conclusion": "success"}]}
    logs = "2026-11-28T06:24Z [remote-deploy] steady posture check: status=healthy reason=bounded_runtime_restored_once\n"
    counters = "2026-11-28T06:24:20.1234567Z bounded runtime: recreates=1+1 memory.peak=6364991488 limit=6442450944 oom_killed=False\n"
    logs += counters
    if case == "retired":
        logs += "[remote-deploy] bounded runtime record retired: run=1 phase=entered reason=restored_in_place recorded_image=x\n"
    elif case == "kept":
        logs += "[remote-deploy] bounded runtime record /tmp/record kept: restore failed at source_ingest_restore\n"
    elif case == "stale_failed":
        logs = "[remote-deploy] steady posture check: status=blocked reason=bounded_runtime_stale_restore_failed\n"
    elif case == "step_failed":
        job["steps"][0]["conclusion"] = "failure"
    elif case == "wrong_head":
        comparison["status"] = "diverged"
    elif case == "wrong_workflow":
        run["path"] = ".github/workflows/nonprod-deploy.yml"
    elif case == "no_outcome":
        logs = counters
    elif case == "noop":
        logs = '2026-11-28T06:24:20Z preflight: {"status":"noop","reason":"already_fresh"}\n[remote-deploy] steady posture check: status=healthy reason=already_steady\n'
    elif case in ("zero_entry", "zero_restore"):
        logs = logs.replace("recreates=1+1", "recreates=0+1" if case == "zero_entry" else "recreates=1+0")
    elif case in ("echoed_counters", "echoed_receipt"):
        # Even literal counts/reasons in echoed workflow source are not runtime evidence.
        logs = '[remote-deploy] steady posture check: status=healthy reason=already_steady\n'
        logs += '2026-11-28T06:24:20Z \x1b[36;1mprint("bounded runtime: recreates=1+1")\x1b[0m\n'
        logs += "2026-11-28T06:24:20Z print(f\"bounded runtime: recreates={br.get('enter_recreates')}+{br.get('restore_recreates')}\")\n"
        if case == "echoed_receipt":
            logs += '2026-11-28T06:24:20Z echo "[remote-deploy] bounded runtime record retired: run=1 reason=restored_in_place"\n'
    elif case == "split_counters":
        logs = logs.replace("recreates=1+1", "recreates=1+0") + counters.replace("recreates=1+1", "recreates=0+1")
    if case == "retired":
        # Retirement of an already restored record requires no new recreate.
        logs = logs.replace(counters, "")

    def fake_gh(*args, raw=False):
        path = args[1]
        if path.endswith("/logs"):
            return logs
        if "/compare/" in path:
            return comparison
        if "/jobs?" in path:
            return {"jobs": [] if case == "missing_job" else [job]}
        return run

    monkeypatch.setattr(probe, "gh", fake_gh)
    monkeypatch.setattr(sys, "argv", ["probe", "--run-id", "1", "--merged-commit", "b" * 40])
    expected = case in ("restored", "retired")
    not_exercised = case in ("noop", "zero_entry", "zero_restore", "echoed_counters", "echoed_receipt", "split_counters")
    assert probe.main() == (0 if expected else 2 if not_exercised else 1)
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["passed"] is expected
    assert verdict["status"] == ("passed" if expected else "not_exercised" if not_exercised else "failed")
    assert "removed" not in verdict["record_disposition"]
    if not_exercised:
        assert verdict["failures"] == []
    if not expected:
        assert verdict["record_disposition"] == "unproven"
    if case == "retired":
        assert verdict["restored_in_place_receipts"] == 1


@pytest.mark.parametrize("started,expected_status", [
    ("2026-11-29T23:40:00Z", "completed"),  # Monday 07:40, provider has Friday
    ("2026-11-30T23:40:00Z", "not_yet_published"),  # Tuesday 07:40, still Friday
    ("2026-12-01T01:30:00Z", "provider_publication_late"),  # Tuesday 09:30
])
def test_chip_session_scheduler_proof_and_run_summary(tmp_path, monkeypatch, capsys, started, expected_status):
    from services.source_ingestion.tests.test_chip_readback_published_session_freshness import freshness, terminal
    from services.source_ingestion.controller_worker import ControllerTickError
    from scripts.tw_refresh_outcome_summary import main as summary_main

    connector = "tw-taifex-futures-options-chip"
    now = datetime.fromisoformat(started.replace("Z", "+00:00"))
    result, _ = freshness(connector, now, "2026-11-27")
    if expected_status == "provider_publication_late":
        with pytest.raises(ControllerTickError, match="provider_publication_late"):
            terminal(connector, now, "2026-11-27", result)
    else:
        terminal(connector, now, "2026-11-27", result)
    verdict_path = tmp_path / "verdict.json"
    monkeypatch.setenv("BOUNDED_REFRESH_VERDICT_PATH", str(verdict_path))
    proof = _run_embedded_readback_verifier(
        tmp_path, started=started,
        record_meta={"date": "2026-11-27", "underlying_code": "2330"},
        freshness_payload=result,
    )
    assert (proof.returncode == 0) == (expected_status != "provider_publication_late"), proof.stderr
    if expected_status != "completed":
        verdict = json.loads(verdict_path.read_text())
        assert verdict["status"] == expected_status
        assert verdict["expected_session"] == "2026-11-30"
    else:
        verdict = {}
    if expected_status == "not_yet_published":
        assert "::notice::not_yet_published" in proof.stdout

    # Execute the real bounded outcome writer (no Docker/SSH or hosted mutation).
    script = DEPLOY_SCRIPT.read_text()
    writer = script.split("  write_bounded_refresh_outcome() {", 1)[1].split("  handle_pre_mutation_refresh_exit() {", 1)[0]
    writer = "write_bounded_refresh_outcome() {" + writer
    outcome = tmp_path / "taifex-ssf-refresh-outcome.json"
    writer_script = tmp_path / "outcome-writer.sh"
    writer_script.write_text(writer + '\noutput_path="$1"\nwrite_bounded_refresh_outcome "$2" "$2" "$3"\n')
    write = subprocess.run(
        ["bash", str(writer_script), str(outcome), expected_status, json.dumps(verdict)],
        env={**os.environ, "SOURCE_INGEST_BOUNDED_CONNECTOR_ID": connector,
             "SOURCE_INGEST_BOUNDED_DATASET": "taifex_ssf_contracts"},
        capture_output=True, text=True, timeout=20,
    )
    assert write.returncode == 0, write.stderr
    (tmp_path / "steady-restore-check.json").write_text('{"status": "healthy"}')
    summary_rc = summary_main(["--outcomes-dir", str(tmp_path), "--step", "steady_check=success",
                              "--step", "taifex_refresh=" + ("success" if proof.returncode == 0 else "failure")])
    summary = capsys.readouterr().out
    assert summary_rc == (1 if expected_status == "provider_publication_late" else 0)
    assert connector in summary
    if expected_status == "not_yet_published":
        assert "::notice::Taiwan refresh" in summary
        assert "**Result: all statuses passing**" in summary


# SOURCE-BROKER-WHOLE-MARKET-PER-SYMBOL-20261201: collection progress is not fresh and has a deadline.
@pytest.mark.parametrize("hours,status,expected_ok", [
    (1, "partial", True), (1, "provider_refused", True), (-1, "partial", False),
    (-1, "provider_refused", False), (1, "failed", False),
])
def test_broker_progress_summary_fails_only_when_overdue(tmp_path, hours, status, expected_ok):
    from scripts import tw_refresh_outcome_summary as summary
    wm = {"collection_mode": "per_symbol", "status": status, "trade_date": "2026-11-30",
          "symbols_done": 700, "symbols_total": 2000, "requests_made": 300,
          "completion_due_at": (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()}
    (tmp_path / "finmind-broker-refresh-outcome.json").write_text(json.dumps({
        "status": "collecting", "reason": "window_exhausted", "broker_whole_market": wm}))
    (tmp_path / "steady-restore-check.json").write_text(json.dumps({"status": "healthy"}))
    rows, failures = summary.evaluate({"finmind_refresh": "success", "steady_check": "success"}, tmp_path)
    assert (not failures) is expected_ok
    row = next(r for r in rows if r["name"] == "tw_broker_top whole market")
    assert "progress=700/2000" in row["reason"] and "due=" in row["reason"]
    assert row["status"] == status


def test_broker_only_resume_schedules_match_workflow_and_preserve_other_profile_budgets():
    from scripts.tw_refresh_outcome_summary import BROKER_RESUME_SCHEDULES, BROKER_WINDOW_SLOT, plan_run
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    job = workflow["jobs"]["refresh"]
    steps = job["steps"]
    schedules = {s["cron"] for s in (workflow.get("on") or workflow[True])["schedule"]}
    # AC 4: broker cron 30 11,13 * * 1-5 is removed; the other four crons are unchanged.
    assert "30 11,13 * * 1-5" not in schedules
    assert schedules == {"0 7 * * 1-5", "0 8 * * 1-5", "30 10 * * 1-5", "30 12 * * 1-5"}
    # AC 2: github.event.schedule is read in exactly one place (jobs.refresh.env.REFRESH_SLOT);
    # every step branch reads env.REFRESH_SLOT so no branch is missed.
    assert workflow_text.count("github.event.schedule") == 1
    assert "github.event.schedule" in str(job["env"]["REFRESH_SLOT"])
    assert "inputs.broker_window" in str(job["env"]["REFRESH_SLOT"])

    allowed_now = datetime(2026, 12, 8, 11, 30, tzinfo=timezone.utc)
    assert BROKER_RESUME_SCHEDULES == frozenset({BROKER_WINDOW_SLOT})
    for slot in BROKER_RESUME_SCHEDULES:
        plan = plan_run(slot, True, now=allowed_now)
        assert plan["profiles"] == ["tw-finmind-broker-daily-report"]
        assert plan["broker_window_open"] is True
        assert plan["max_records"] == 500
        for step in steps:
            if step.get("id") in {"refresh", "taifex_refresh", "chip_refresh", "finmind_fundamentals_refresh"}:
                assert f"env.REFRESH_SLOT != '{slot}'" in step["if"]
                assert "github.event.schedule" not in step["if"]
    fm = next(s for s in steps if s.get("id") == "finmind_refresh")
    assert "env.REFRESH_SLOT == 'broker_window' && 48 || 15" in fm["timeout-minutes"]
    assert "env.REFRESH_SLOT == 'broker_window' && 2820 || 900" in fm["env"]["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"]
    assert "env.REFRESH_SLOT == 'broker_window' && 2820 || 840" in fm["env"]["DEV_DEPLOY_DEADLINE_SECONDS"]
    assert "env.REFRESH_SLOT == 'broker_window' && 300 || 600" in fm["env"]["SOURCE_INGEST_BOUNDED_READY_SECONDS"]
    assert "env.REFRESH_SLOT == 'broker_window' && 2400 || 480" in fm["env"]["BROKER_WHOLE_MARKET_MAX_WALL_SECONDS"]
    assert fm["env"]["SCHEDULE"] == "${{ env.REFRESH_SLOT }}"
    assert "steps.plan.outputs.broker_window_open == 'true'" in fm["if"]
    assert "env.REFRESH_SLOT == 'broker_window'" in fm["if"]
    assert "--broker-step-window" in fm["run"]
    for cron in ("30 10 * * 1-5", "30 12 * * 1-5"):
        assert "tw-finmind-broker-daily-report" not in plan_run(cron, True, now=allowed_now)["profiles"]
    acquire = next(s for s in steps if s.get("id") == "lease")
    assert acquire["env"]["SCHEDULE"] == "${{ env.REFRESH_SLOT }}"
    assert acquire["run"].index("--broker-lease-window") < acquire["run"].index("--lease-ttl-seconds")
    assert "--acquire-refresh-lease" in acquire["run"]
    assert "--lease-cli" in acquire["run"]
    assert workflow["jobs"]["refresh"]["timeout-minutes"] == 210


def test_delayed_broker_run_refuses_lease_before_quiet_window(monkeypatch, capsys):
    from scripts import tw_refresh_outcome_summary as summary
    class Delayed(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 8, 0, 43, tzinfo=timezone.utc)
    monkeypatch.setattr(summary, "datetime", Delayed)
    assert summary.main(["--broker-lease-window", summary.BROKER_WINDOW_SLOT]) == 75
    assert "not acquired" in capsys.readouterr().out


@pytest.mark.parametrize("stamp,allowed", [("2026-12-01T22:19:59+00:00", True),
                                           ("2026-12-01T22:20:00+00:00", False)])
def test_dedicated_broker_lease_admission_reserves_3900_seconds(monkeypatch, stamp, allowed):
    from scripts import tw_refresh_outcome_summary as summary
    class Delayed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(stamp)
    monkeypatch.setattr(summary, "datetime", Delayed)
    assert summary.main(["--broker-lease-window", summary.BROKER_WINDOW_SLOT]) == (0 if allowed else 75)


def test_completed_broker_preflight_skips_lease_and_runtime(tmp_path):
    import subprocess
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text())
    steps = workflow["jobs"]["refresh"]["steps"]
    preflight = next(s for s in steps if s.get("id") == "broker_preflight")
    assert preflight["if"] == "${{ env.REFRESH_SLOT == 'broker_window' }}"
    assert steps.index(preflight) < next(i for i,s in enumerate(steps) if s.get("id") == "lease")
    for step_id in ("lease", "finmind_refresh"):
        assert "steps.broker_preflight.outputs.complete != 'true'" in next(s for s in steps if s.get("id") == step_id)["if"]
    # Execute the actual workflow step, replacing only the remote transport. Both success and
    # unknown/old-image/SSH-error outcomes must map to the right lease admission decision.
    for rc, expected in ((0, "true"), (1, "false"), (124, "false")):
        output, summary = tmp_path / f"out-{rc}", tmp_path / f"summary-{rc}"
        shell = preflight["run"].replace("timeout 90 scripts/dev_vm_ssh.sh exec", "remote_probe")
        shell = f"remote_probe() {{ cat >/dev/null; return {rc}; }}\n" + shell
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", shell], cwd=ROOT,
            env={**os.environ, "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)},
            capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        assert output.read_text().strip() == f"complete={expected}"


# SOURCE-BROKER-REFRESH-DISPATCH-WINDOW-20261202: run 46770364252 regression (07:30/08:30 Taipei workflow_dispatch).
@pytest.mark.parametrize(
    "stamp",
    [
        "2026-12-01T23:30:35+00:00",  # Taipei Wed 07:30:35 (exact official run 46770364252 pre-lease timestamp)
        "2026-12-02T00:30:00+00:00",  # Taipei Wed 08:30:00 (pre-open backup window)
    ],
)
def test_workflow_dispatch_at_taipei_0730_and_0830_admits_normal_lease_and_suppresses_broker(
    monkeypatch, capsys, stamp
):
    from scripts import tw_refresh_outcome_summary as summary

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(stamp)

    monkeypatch.setattr(summary, "datetime", Fixed)

    # Empty schedule (workflow_dispatch) must NOT be blocked at pre-lease; normal refresh stays eligible.
    assert summary.main(["--broker-lease-window", ""]) == 0
    # Dedicated broker window at the same protected time still refuses lease acquisition before acquire.
    assert summary.main(["--broker-lease-window", summary.BROKER_WINDOW_SLOT]) == 75
    assert "Broker collection lease not acquired" in capsys.readouterr().out

    # Planner suppresses the broker leg while preserving ordinary market, TAIFEX, chip, and fundamentals.
    plan = summary.plan_run("", True)
    assert plan["broker_window_open"] is False
    assert "tw-finmind-broker-daily-report" not in plan["profiles"]
    assert "storage.googleapis.com" not in str(plan["hosts"]).split(",")
    for required in (
        "tw-twse-tpex-official-market",
        "tw-taifex-futures-options-chip",
        "tw-official-twse-margin-balances",
        "tw-official-tpex-margin-balances",
        "tw-official-tpex-institutional-flow",
        "tw-official-twse-industry-classification",
        "tw-official-tpex-industry-classification",
        "tw-taifex-institutional-positions",
        "tw-taifex-put-call",
        "tw-taifex-tx-daily",
    ):
        assert required in plan["profiles"]
    assert int(plan["max_records"]) >= 3000

    # Broker phase boundary rejects execution in the protected window.
    assert summary.main(["--broker-step-window", ""]) == 75


@pytest.mark.parametrize(
    ("stamp", "schedule", "expected_lease_rc", "expected_broker_open"),
    [
        # Dedicated broker window at permitted times (11:30Z, 13:30Z, 22:19:59Z) keeps full 3900s admission.
        ("2026-12-01T11:30:00+00:00", "broker_window", 0, True),
        ("2026-12-01T13:30:00+00:00", "broker_window", 0, True),
        ("2026-12-01T22:19:59+00:00", "broker_window", 0, True),
        # Dedicated broker window too late / protected refuses lease before acquire (exit 75).
        ("2026-12-01T22:20:00+00:00", "broker_window", 75, True),  # 22:20Z fails 3900s lease, still >600s before 23:25Z
        ("2026-12-01T23:15:00+00:00", "broker_window", 75, False),
        ("2026-12-08T00:43:00+00:00", "broker_window", 75, False),  # 2026-12-08 late run inside quiet/market window
        ("2026-12-02T01:00:00+00:00", "broker_window", 75, False),
        # Ordinary workflow_dispatch allows bounded short broker leg when 1500s (900s step + 600s restore) fits.
        ("2026-12-01T11:30:00+00:00", "", 0, True),
        ("2026-12-01T22:59:59+00:00", "", 0, True),
        ("2026-12-01T23:00:00+00:00", "", 0, False),  # 23:00Z + 1500s crosses 23:25Z quiet window
        ("2026-12-02T05:29:59+00:00", "", 0, False),  # weekday market window
        ("2026-12-02T05:30:00+00:00", "", 0, True),   # weekday after close
        # Non-broker close and fundamentals crons remain unaffected at all times.
        ("2026-12-01T23:30:35+00:00", "0 7 * * 1-5", 0, False),
        ("2026-12-01T23:30:35+00:00", "0 8 * * 1-5", 0, False),
        ("2026-12-01T23:30:35+00:00", "30 10 * * 1-5", 0, False),
        ("2026-12-01T23:30:35+00:00", "30 12 * * 1-5", 0, False),
    ],
)
def test_broker_lease_and_step_window_boundaries_across_schedules(
    monkeypatch, stamp, schedule, expected_lease_rc, expected_broker_open
):
    from scripts import tw_refresh_outcome_summary as summary

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(stamp)

    monkeypatch.setattr(summary, "datetime", Fixed)
    assert summary.main(["--broker-lease-window", schedule]) == expected_lease_rc
    assert summary.main(["--broker-step-window", schedule]) == (0 if expected_broker_open else 75)
    plan = summary.plan_run(schedule, True)
    assert plan["broker_window_open"] is expected_broker_open
    assert ("tw-finmind-broker-daily-report" in plan["profiles"]) is expected_broker_open
    if schedule in {"0 7 * * 1-5", "0 8 * * 1-5"}:
        assert plan["finmind"] is False
        assert int(plan["max_records"]) >= 3000
    elif schedule in {"30 10 * * 1-5", "30 12 * * 1-5"}:
        assert plan["finmind"] is True
        assert int(plan["max_records"]) == 500


@pytest.mark.parametrize(
    "env_value",
    [
        "2026-12-01T11:30:00Z",      # stale/allowed timestamp must not bypass protected actual time
        "2026-12-01T13:30:00+00:00", # second dedicated slot timestamp must not bypass protected actual time
        "2026-12-01T11:30:00",       # naive timestamp must not raise or alter admission
        "not-a-timestamp",           # malformed value must not raise or alter admission
    ],
)
def test_production_broker_window_ignores_pantheon_refresh_now_env(monkeypatch, env_value):
    from scripts import tw_refresh_outcome_summary as summary

    class FixedProtected(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, 23, 30, 35, tzinfo=timezone.utc)  # Taipei 07:30:35

    monkeypatch.setattr(summary, "datetime", FixedProtected)
    monkeypatch.setenv("PANTHEON_REFRESH_NOW", env_value)

    assert summary.main(["--broker-lease-window", summary.BROKER_WINDOW_SLOT]) == 75
    assert summary.main(["--broker-lease-window", ""]) == 0
    assert summary.main(["--broker-step-window", summary.BROKER_WINDOW_SLOT]) == 75
    assert summary.main(["--broker-step-window", ""]) == 75
    plan = summary.plan_run("", True)
    assert plan["broker_window_open"] is False
    assert "tw-finmind-broker-daily-report" not in plan["profiles"]

    class FixedAllowed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 1, 11, 30, 0, tzinfo=timezone.utc)  # Taipei 19:30:00

    monkeypatch.setattr(summary, "datetime", FixedAllowed)
    monkeypatch.setenv("PANTHEON_REFRESH_NOW", "2026-12-01T23:30:35Z" if "11:30" in env_value else env_value)
    assert summary.main(["--broker-lease-window", summary.BROKER_WINDOW_SLOT]) == 0
    assert summary.main(["--broker-step-window", ""]) == 0
    assert summary.plan_run("", True)["broker_window_open"] is True


# TW-REFRESH-DISPATCH-BROKER-WINDOW-SKIPS-BROKER-ONLY-20261202 & TW-REFRESH-BROKER-WINDOW-DEV-HOST-DISPATCH-20261208:
# Exact dev-host timer slots (06:40Z, 07:40Z, 10:50Z, 23:30Z, 00:25Z) and job-summary reason surfacing.
@pytest.mark.parametrize(
    ("stamp", "broker_open"),
    [
        ("2026-12-08T06:40:00+00:00", True),
        ("2026-12-08T07:40:00+00:00", True),
        ("2026-12-08T10:50:00+00:00", True),
        ("2026-12-07T23:30:00+00:00", False),
        ("2026-12-08T00:25:00+00:00", False),
    ],
)
def test_dispatch_timer_slots_never_block_lease_and_gate_broker_only(monkeypatch, capsys, stamp, broker_open):
    from scripts import tw_refresh_outcome_summary as summary

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(stamp)

    monkeypatch.setattr(summary, "datetime", Clock)
    assert summary.main(["--broker-lease-window", "", "--print-wait-seconds"]) == 0
    lease_out = capsys.readouterr().out
    assert "wait_seconds=1800\n" in lease_out and "poll_seconds=60\n" in lease_out
    step_rc = summary.main(["--broker-step-window", ""])
    assert step_rc == (0 if broker_open else 75)
    out = capsys.readouterr().out
    if not broker_open:
        assert "broker window closed: quiet or market window" in out
    plan = summary.plan_run("", True)
    assert plan["broker_window_open"] is broker_open
    assert ("tw-finmind-broker-daily-report" in plan["profiles"]) is broker_open
    assert len(plan["profiles"]) == (14 if broker_open else 13)
    assert "tw-twse-tpex-official-market" in plan["profiles"]
    assert "tw-taifex-futures-options-chip" in plan["profiles"]


@pytest.mark.parametrize(
    ("stamp", "schedule", "expected"),
    [
        ("2026-12-08T11:30:00+00:00", "broker_window", (3600, 60)),
        ("2026-12-08T13:30:00+00:00", "broker_window", (3600, 60)),
        ("2026-12-04T19:52:00+00:00", "broker_window", (3600, 60)),
        ("2026-12-08T22:00:00+00:00", "broker_window", (1139, 60)),
        ("2026-12-08T22:10:00+00:00", "broker_window", (539, 60)),
        ("2026-12-08T22:19:00+00:00", "broker_window", (0, 60)),
        ("2026-12-08T22:19:59+00:00", "broker_window", (0, 60)),
        ("2026-12-08T22:20:00+00:00", "broker_window", None),
        ("2026-12-08T00:43:00+00:00", "broker_window", None),
        ("2026-12-08T11:30:00+00:00", "", (1800, 60)),
        ("2026-12-08T06:40:00+00:00", "", (1800, 60)),
        ("2026-12-08T00:25:00+00:00", "", (1800, 60)),
        ("2026-12-08T07:00:00+00:00", "0 7 * * 1-5", (1800, 60)),
    ],
)
def test_broker_lease_wait_seconds_respects_admission_cutoff(stamp, schedule, expected):
    from scripts import tw_refresh_outcome_summary as summary
    from services.source_ingestion.finmind_broker_backfill import broker_collection_window_open

    now = datetime.fromisoformat(stamp)
    got = summary.broker_lease_wait_seconds(schedule, now=now)
    assert got == expected
    if schedule == summary.BROKER_WINDOW_SLOT and got is not None:
        wait_s, poll_s = got
        assert poll_s >= 60
        # Worst-case wakeup after one poll sleep must still satisfy the 3900s admission window.
        worst_case_acquire = now + timedelta(seconds=wait_s + (poll_s if wait_s > 0 else 0))
        assert broker_collection_window_open(worst_case_acquire, summary.DEDICATED_BROKER_LEASE_BUDGET_SECONDS)


# TW-REFRESH-BROKER-WINDOW-ROOT-LEASE-GAP-20261208: unit tests for deploy-run-aware broker lease polling.
@pytest.mark.parametrize("active_status", ["queued", "waiting", "in_progress"])
def test_acquire_dedicated_broker_lease_waits_for_active_deploy_then_acquires_with_zero_cli_wait(
    tmp_path, active_status
):
    from scripts import tw_refresh_outcome_summary as summary

    clock = [datetime(2026, 12, 8, 11, 30, 0, tzinfo=timezone.utc)]
    mono = [0.0]
    sleeps: list[float] = []
    deploy_checks: list[datetime] = []
    acquire_cmds: list[list[str]] = []

    def now_fn():
        return clock[0]

    def mono_fn():
        return mono[0]

    def sleep_fn(seconds: float):
        sleeps.append(seconds)
        mono[0] += seconds
        clock[0] += timedelta(seconds=seconds)

    def check_deploy():
        deploy_checks.append(clock[0])
        if len(deploy_checks) <= 2:
            return {
                "id": "48039381445",
                "status": active_status,
                "html_url": "https://github.com/ajoe734/pantheon/actions/runs/48039381445",
            }
        return None

    def run_acquire(cmd: list[str]) -> tuple[int, str]:
        acquire_cmds.append(cmd)
        return 0, ""

    rc, summary_line = summary.acquire_dedicated_broker_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner="pantheon:ajoe734/pantheon:48049000001:1",
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/48049000001",
        deploy_repository="ajoe734/pantheon",
        now_fn=now_fn,
        monotonic_fn=mono_fn,
        sleep_fn=sleep_fn,
        check_deploy_fn=check_deploy,
        acquire_cli_fn=run_acquire,
    )
    assert rc == 0 and summary_line == ""
    assert sleeps == [60.0, 60.0]
    assert len(deploy_checks) == 3
    # Never called acquire while deploy run was active; called once after completion with --wait-seconds 0.
    assert len(acquire_cmds) == 1
    cmd = acquire_cmds[0]
    assert cmd[cmd.index("--wait-seconds") + 1] == "0"


def test_acquire_dedicated_broker_lease_handles_non_deploy_holder_release_and_clamp_exhaustion(tmp_path):
    from scripts import tw_refresh_outcome_summary as summary

    # 1. Non-deploy lease holder holds for 2 polls then releases on poll 3.
    clock = [datetime(2026, 12, 8, 13, 30, 0, tzinfo=timezone.utc)]
    mono = [0.0]
    sleeps: list[float] = []
    acquire_attempts: list[list[str]] = []

    def sleep_fn(s: float):
        sleeps.append(s)
        mono[0] += s
        clock[0] += timedelta(seconds=s)

    def run_acquire_release(cmd: list[str]) -> tuple[int, str]:
        acquire_attempts.append(cmd)
        if len(acquire_attempts) <= 2:
            return (
                75,
                "environment lease busy: dev environment is leased by "
                "pantheon:ajoe734/pantheon:99900001:1 (deployment) until 2026-12-08T13:35:00Z\n",
            )
        return 0, ""

    rc, line = summary.acquire_dedicated_broker_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner="pantheon:ajoe734/pantheon:48049000002:1",
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/48049000002",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock[0],
        monotonic_fn=lambda: mono[0],
        sleep_fn=sleep_fn,
        check_deploy_fn=lambda: None,
        acquire_cli_fn=run_acquire_release,
    )
    assert rc == 0 and line == ""
    assert sleeps == [60.0, 60.0]
    assert len(acquire_attempts) == 3
    assert all(cmd[cmd.index("--wait-seconds") + 1] == "0" for cmd in acquire_attempts)

    # 2. Clamp exhaustion while deploy run stays active names the blocking deploy run URL.
    clock2 = [datetime(2026, 12, 8, 22, 10, 0, tzinfo=timezone.utc)]
    mono2 = [0.0]
    sleeps2: list[float] = []
    acquires2: list[list[str]] = []

    def sleep_fn2(s: float):
        sleeps2.append(s)
        mono2[0] += s
        clock2[0] += timedelta(seconds=s)

    rc2, line2 = summary.acquire_dedicated_broker_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner="pantheon:ajoe734/pantheon:48049000003:1",
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/48049000003",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock2[0],
        monotonic_fn=lambda: mono2[0],
        sleep_fn=sleep_fn2,
        check_deploy_fn=lambda: {
            "id": "48039381445",
            "status": "in_progress",
            "html_url": "https://github.com/ajoe734/pantheon/actions/runs/48039381445",
        },
        acquire_cli_fn=lambda cmd: (acquires2.append(cmd) or (0, "")),
    )
    assert rc2 == 75
    assert acquires2 == []
    assert sum(sleeps2) <= 539 and all(s == 60.0 for s in sleeps2)
    assert "https://github.com/ajoe734/pantheon/actions/runs/48039381445" in line2
    assert "exit 75" in line2 and "durable cursor" in line2


@pytest.mark.parametrize(
    ("bad_payload", "expected_fragment"),
    [
        ("not-a-dict", "expected JSON object"),
        ({}, "missing workflow_runs list"),
        ({"workflow_runs": ["bad-entry"]}, "not an object"),
        ({"workflow_runs": [{"id": 1}]}, "missing status"),
        ({"workflow_runs": [{"id": 1, "status": "bogus"}]}, "unrecognized status"),
        ({"workflow_runs": [{"status": "in_progress"}]}, "missing html_url"),
    ],
)
def test_parse_active_dev_deploy_run_rejects_malformed_replies(bad_payload, expected_fragment):
    from scripts import tw_refresh_outcome_summary as summary

    with pytest.raises(summary.DeployRunReadError, match=expected_fragment):
        summary.parse_active_dev_deploy_run(bad_payload, repository="ajoe734/pantheon")


def test_fetch_active_dev_deploy_run_handles_http_rate_limit_and_malformed_json():
    from scripts import tw_refresh_outcome_summary as summary

    with pytest.raises(summary.DeployRunReadError, match="missing GITHUB_TOKEN"):
        summary.fetch_active_dev_deploy_run(repository="ajoe734/pantheon", token="")

    def _rate_limit_opener(req, timeout=30):
        raise urllib.error.HTTPError(
            req.full_url,
            403,
            "Forbidden",
            {"X-RateLimit-Remaining": "0", "Retry-After": "120"},
            io.BytesIO(b'{"message":"API rate limit exceeded"}'),
        )

    with pytest.raises(summary.DeployRunReadError, match="HTTP 403 rate limit"):
        summary.fetch_active_dev_deploy_run(
            repository="ajoe734/pantheon",
            token="ghs_test",
            opener=_rate_limit_opener,
        )

    class _BadJsonResp:
        status = 200
        def read(self):
            return b"{not-json"
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    with pytest.raises(summary.DeployRunReadError, match="malformed JSON"):
        summary.fetch_active_dev_deploy_run(
            repository="ajoe734/pantheon",
            token="ghs_test",
            opener=lambda req, timeout=30: _BadJsonResp(),
        )


def test_format_lease_busy_summary_names_holder_and_cursor_resume(tmp_path, capsys):
    from scripts import tw_refresh_outcome_summary as summary

    stderr_file = tmp_path / "acquire.stderr"
    stderr_file.write_text(
        "environment lease busy: dev environment is leased by "
        "pantheon:ajoe734/pantheon:48039381445:1 (deployment) until 2026-12-08T11:06:00Z\n",
        encoding="utf-8",
    )
    rc = summary.main([
        "--lease-busy-summary", str(stderr_file),
        "--schedule", summary.BROKER_WINDOW_SLOT,
        "--wait-seconds", "3600",
    ])
    assert rc == 0
    line = capsys.readouterr().out.strip()
    assert "pantheon:ajoe734/pantheon:48039381445:1" in line
    assert "2026-12-08T11:06:00Z" in line
    assert "exit 75" in line
    assert "3600s" in line
    assert "durable cursor" in line


# TW-MARKET-REFRESH-LEASE-HARDENING-L09-20261221: controllable-clock non-broker lease hardening tests.
@pytest.mark.parametrize("slot", ["", "0 7 * * 1-5", "30 10 * * 1-5"])
@pytest.mark.parametrize("active_status", ["queued", "waiting", "in_progress"])
def test_acquire_refresh_lease_non_broker_waits_for_active_deploy_gap_then_acquires_once(
    tmp_path, slot, active_status
):
    from scripts import tw_refresh_outcome_summary as summary

    clock = [datetime(2026, 12, 18, 13, 44, 50, tzinfo=timezone.utc)]
    mono = [0.0]
    sleeps: list[float] = []
    deploy_checks: list[datetime] = []
    acquire_cmds: list[list[str]] = []

    def sleep_fn(seconds: float) -> None:
        sleeps.append(seconds)
        mono[0] += seconds
        clock[0] += timedelta(seconds=seconds)

    def check_deploy():
        deploy_checks.append(clock[0])
        if len(deploy_checks) <= 2:
            return {
                "id": "50303849844",
                "status": active_status,
                "html_url": "https://github.com/ajoe734/pantheon/actions/runs/50303849844",
            }
        return None

    def run_acquire(cmd: list[str]) -> tuple[int, str]:
        acquire_cmds.append(cmd)
        return 0, ""

    rc, summary_line = summary.acquire_refresh_lease(
        schedule=slot,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner="pantheon:ajoe734/pantheon:50307769605:1",
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/50307769605",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock[0],
        monotonic_fn=lambda: mono[0],
        sleep_fn=sleep_fn,
        check_deploy_fn=check_deploy,
        acquire_cli_fn=run_acquire,
    )
    assert rc == 0 and summary_line == ""
    assert sleeps == [60.0, 60.0]
    assert len(deploy_checks) == 3
    assert len(acquire_cmds) == 1
    cmd = acquire_cmds[0]
    assert cmd[cmd.index("--wait-seconds") + 1] == "0"
    assert cmd[cmd.index("--poll-seconds") + 1] == "5"


def test_acquire_refresh_lease_non_broker_waits_for_busy_holder_release_and_times_out_with_unverified_freshness(
    tmp_path,
):
    from scripts import tw_refresh_outcome_summary as summary

    def _run(schedule: str, *, now_iso: str, check_fn, acquire_fn):
        clock = [datetime.fromisoformat(now_iso.replace("Z", "+00:00"))]
        mono = [0.0]
        sleeps: list[float] = []

        def sleep_fn(seconds: float) -> None:
            sleeps.append(seconds)
            mono[0] += seconds
            clock[0] += timedelta(seconds=seconds)

        rc, line = summary.acquire_refresh_lease(
            schedule=schedule,
            lease_cli=tmp_path / "dev_environment_lease.py",
            lease_repository="ajoe734/execute-plans",
            lease_branch="environment-coordination",
            lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
            lease_resource="pantheon-dev-environment",
            lease_mode="deployment",
            lease_owner="pantheon:ajoe734/pantheon:50315706379:1",
            lease_ttl_seconds=300,
            lease_state_file=tmp_path / "state.json",
            lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/50315706379",
            deploy_repository="ajoe734/pantheon",
            now_fn=lambda: clock[0],
            monotonic_fn=lambda: mono[0],
            sleep_fn=sleep_fn,
            check_deploy_fn=check_fn,
            acquire_cli_fn=acquire_fn,
        )
        return rc, line, sleeps

    # 1. Non-deploy lease holder busy for 2 polls, then released on poll 3.
    attempts_1: list[list[str]] = []
    holder_stderr = (
        "environment lease busy: dev environment is leased by "
        "pantheon:ajoe734/pantheon:50305375311:1 (deployment) until 2026-12-18T14:34:23Z\n"
    )
    rc1, line1, sleeps1 = _run(
        "0 8 * * 1-5",
        now_iso="2026-12-18T14:29:33Z",
        check_fn=lambda: None,
        acquire_fn=lambda cmd: (attempts_1.append(cmd) or ((75, holder_stderr) if len(attempts_1) <= 2 else (0, ""))),
    )
    assert rc1 == 0 and line1 == ""
    assert sleeps1 == [60.0, 60.0]
    assert len(attempts_1) == 3

    # 2. Non-deploy lease holder stays busy for full 1800s budget.
    attempts_2: list[list[str]] = []
    rc2, line2, sleeps2 = _run(
        "0 8 * * 1-5",
        now_iso="2026-12-18T14:29:33Z",
        check_fn=lambda: None,
        acquire_fn=lambda cmd: (attempts_2.append(cmd) or (75, holder_stderr)),
    )
    assert rc2 == 75
    assert len(sleeps2) == 30 and sum(sleeps2) == 1800.0
    assert len(attempts_2) == 31
    assert "pantheon:ajoe734/pantheon:50305375311:1" in line2
    assert "waited up to 1800s" in line2
    assert "no data written, source freshness unverified" in line2
    assert "will retry" in line2

    # 3. Active deploy stays in_progress for full 1800s budget.
    attempts_3: list[list[str]] = []
    root_url = "https://github.com/ajoe734/pantheon/actions/runs/50303849844"
    rc3, line3, sleeps3 = _run(
        "0 7 * * 1-5",
        now_iso="2026-12-18T13:44:50Z",
        check_fn=lambda: {"id": "50303849844", "status": "in_progress", "html_url": root_url},
        acquire_fn=lambda cmd: (attempts_3.append(cmd) or (0, "")),
    )
    assert rc3 == 75
    assert attempts_3 == []
    assert len(sleeps3) == 30 and sum(sleeps3) == 1800.0
    assert root_url in line3 and "(in_progress)" in line3
    assert "waited up to 1800s" in line3
    assert "no data written, source freshness unverified" in line3

    # 4. Subsequent continuation after blocker clears acquires immediately with no sleep.
    attempts_4: list[list[str]] = []
    rc4, line4, sleeps4 = _run(
        "0 7 * * 1-5",
        now_iso="2026-12-18T14:20:00Z",
        check_fn=lambda: None,
        acquire_fn=lambda cmd: (attempts_4.append(cmd) or (0, "")),
    )
    assert rc4 == 0 and line4 == ""
    assert sleeps4 == [] and len(attempts_4) == 1


def test_acquire_refresh_lease_non_broker_fails_closed_on_deploy_read_error(tmp_path):
    from scripts import tw_refresh_outcome_summary as summary

    sleeps: list[float] = []
    acquires: list[list[str]] = []

    def fail_check():
        raise summary.DeployRunReadError("HTTP 500 reading nonprod-deploy.yml runs")

    rc, line = summary.acquire_refresh_lease(
        schedule="0 7 * * 1-5",
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner="pantheon:ajoe734/pantheon:50307769605:1",
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/50307769605",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: datetime(2026, 12, 18, 13, 44, 50, tzinfo=timezone.utc),
        monotonic_fn=lambda: 0.0,
        sleep_fn=sleeps.append,
        check_deploy_fn=fail_check,
        acquire_cli_fn=lambda cmd: (acquires.append(cmd) or (0, "")),
    )
    assert rc == 75
    assert acquires == []
    assert sleeps == []
    assert "deploy run-state read failed" in line
    assert "HTTP 500" in line
    assert "no data written, source freshness unverified" in line


def test_evaluate_rejects_failed_lease_and_all_skipped_runs_and_supports_controllable_clock(tmp_path):
    from scripts import tw_refresh_outcome_summary as summary

    # 1. Failed lease with skipped downstream steps must fail and never claim all statuses passing.
    rows1, failures1 = summary.evaluate(
        {"lease": "failure", "refresh": "skipped", "steady_check": "skipped"},
        tmp_path,
    )
    assert failures1
    rendered1 = summary.render(rows1, failures1)
    assert "**Result: FAILED**" in rendered1
    assert "**Result: all statuses passing**" not in rendered1
    assert "source freshness unverified" in rendered1

    # 2. All profile steps + steady check skipped without verified preflight skip must fail.
    rows2, failures2 = summary.evaluate(
        {"refresh": "skipped", "taifex_refresh": "skipped", "steady_check": "skipped"},
        tmp_path,
    )
    assert any("refresh_execution" in f and "not_run" in f for f in failures2)
    rendered2 = summary.render(rows2, failures2)
    assert "**Result: FAILED**" in rendered2
    assert "**Result: all statuses passing**" not in rendered2

    # 3. Legitimate broker preflight skip requires broker_preflight=success and an explicit read-only proof.
    valid_proof = {
        "passed": True,
        "status": "pass",
        "read_only": True,
        "trade_date": "2026-12-18",
        "collection_mode": "per_symbol",
        "receipt": {"status": "complete", "collection_mode": "per_symbol"},
        "coverage": {"partition_verified": True, "expected_symbols": 1820, "missing_count": 0},
    }
    rows3, failures3 = summary.evaluate(
        {"broker_preflight": "success", "lease": "skipped", "finmind_refresh": "skipped", "steady_check": "skipped"},
        tmp_path,
        broker_preflight_proof=valid_proof,
    )
    assert failures3 == []
    assert "**Result: all statuses passing**" in summary.render(rows3, failures3)
    assert "trade_date=2026-12-18" in summary.render(rows3, failures3)

    # 4. Controllable clock governs per-symbol broker completion deadline.
    due = datetime(2026, 12, 19, 9, 45, 0, tzinfo=timezone.utc)
    wm = {
        "collection_mode": "per_symbol",
        "status": "partial",
        "trade_date": "2026-12-18",
        "symbols_done": 700,
        "symbols_total": 2000,
        "requests_made": 300,
        "completion_due_at": due.isoformat(),
    }
    (tmp_path / "finmind-broker-refresh-outcome.json").write_text(
        json.dumps({"status": "collecting", "reason": "window_exhausted", "broker_whole_market": wm}),
        encoding="utf-8",
    )
    (tmp_path / "steady-restore-check.json").write_text(json.dumps({"status": "healthy"}), encoding="utf-8")
    _, failures_before = summary.evaluate(
        {"finmind_refresh": "success", "steady_check": "success"},
        tmp_path,
        now=due - timedelta(seconds=1),
    )
    _, failures_at_due = summary.evaluate(
        {"finmind_refresh": "success", "steady_check": "success"},
        tmp_path,
        now=due,
    )
    assert failures_before == []
    assert failures_at_due


def test_summary_step_reason_surfaces_closed_broker_window_and_passes(tmp_path):
    from scripts import tw_refresh_outcome_summary as summary

    (tmp_path / "tw-refresh-outcome.json").write_text(
        json.dumps({"status": "completed", "reason": "refreshed", "steady_restore_check": {"status": "healthy", "reason": ""}}),
        encoding="utf-8",
    )
    summary_file = tmp_path / "summary.md"
    rc = summary.main(
        [
            "--outcomes-dir",
            str(tmp_path),
            "--summary-file",
            str(summary_file),
            "--step",
            "refresh=success",
            "--step",
            "finmind_refresh=skipped",
            "--step-reason",
            f"finmind_refresh={summary.BROKER_WINDOW_CLOSED_REASON}",
            "--step",
            "steady_check=success",
        ]
    )
    assert rc == 0
    table = summary_file.read_text(encoding="utf-8")
    assert "| Execute bounded FinMind broker branch refresh | step | skipped | broker window closed: quiet or market window | yes |" in table
    assert "**Result: all statuses passing**" in table


def test_broker_lease_wait_seconds_caps_requested_wait_and_preserves_zero_wait():
    from scripts import tw_refresh_outcome_summary as summary

    assert summary.broker_lease_wait_seconds("", max_wait_seconds=7200) == (1800, 60)
    assert summary.broker_lease_wait_seconds("0 7 * * 1-5", max_wait_seconds=7200) == (1800, 60)
    assert summary.broker_lease_wait_seconds("", max_wait_seconds=300, poll_seconds=10) == (300, 60)
    assert summary.broker_lease_wait_seconds("", max_wait_seconds=0) == (0, 60)
    assert summary.broker_lease_wait_seconds(
        summary.BROKER_WINDOW_SLOT,
        now=datetime(2026, 12, 8, 11, 30, 0, tzinfo=timezone.utc),
        max_wait_seconds=7200,
    ) == (3600, 60)


@pytest.mark.parametrize("slot", ["", "0 7 * * 1-5"])
def test_acquire_refresh_lease_rechecks_deadline_after_io_non_broker_latency_overshoot(tmp_path, slot):
    from scripts import tw_refresh_outcome_summary as summary

    clock = [datetime(2026, 12, 18, 13, 44, 50, tzinfo=timezone.utc)]
    mono = [0.0]
    sleeps: list[float] = []
    deploy_calls = [0]
    acquire_cmds: list[list[str]] = []
    root_url = "https://github.com/ajoe734/pantheon/actions/runs/50303849844"

    def sleep_fn(seconds: float) -> None:
        sleeps.append(seconds)
        mono[0] += seconds
        clock[0] += timedelta(seconds=seconds)

    def check_deploy():
        deploy_calls[0] += 1
        if deploy_calls[0] <= 29:
            mono[0] += 2.0
            clock[0] += timedelta(seconds=2.0)
            return {"id": "50303849844", "status": "in_progress", "html_url": root_url}
        # Final clear read starts at t=1798 and takes 6s -> finishes at t=1804 > 1800.
        assert mono[0] == 1798.0
        mono[0] += 6.0
        clock[0] += timedelta(seconds=6.0)
        return None

    rc, line = summary.acquire_refresh_lease(
        schedule=slot,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner="pantheon:ajoe734/pantheon:50307769605:1",
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/50307769605",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock[0],
        monotonic_fn=lambda: mono[0],
        sleep_fn=sleep_fn,
        check_deploy_fn=check_deploy,
        acquire_cli_fn=lambda cmd: (acquire_cmds.append(cmd) or (0, "")),
    )
    assert rc == 75
    assert acquire_cmds == []
    assert sleeps == [60.0] * 29
    assert deploy_calls[0] == 30
    assert mono[0] == 1804.0
    assert root_url in line
    assert "no data written, source freshness unverified" in line


def test_acquire_refresh_lease_rechecks_deadline_and_broker_cutoff_after_io(tmp_path):
    from scripts import tw_refresh_outcome_summary as summary

    def _base_kwargs(**overrides):
        kwargs = {
            "lease_cli": tmp_path / "dev_environment_lease.py",
            "lease_repository": "ajoe734/execute-plans",
            "lease_branch": "environment-coordination",
            "lease_path": ".pantheon/environment-leases/pantheon-dev-environment.json",
            "lease_resource": "pantheon-dev-environment",
            "lease_mode": "deployment",
            "lease_owner": "pantheon:ajoe734/pantheon:50307769605:1",
            "lease_ttl_seconds": 300,
            "lease_state_file": tmp_path / "state.json",
            "lease_run_url": "https://github.com/ajoe734/pantheon/actions/runs/50307769605",
            "deploy_repository": "ajoe734/pantheon",
        }
        kwargs.update(overrides)
        return kwargs

    # 1. First-read latency overshoot with no prior blocker exits 75 with no acquire.
    mono1 = [0.0]
    clock1 = [datetime(2026, 12, 18, 13, 44, 50, tzinfo=timezone.utc)]
    acquires1: list[list[str]] = []

    def slow_clear_read():
        mono1[0] += 6.0
        clock1[0] += timedelta(seconds=6.0)
        return None

    rc1, line1 = summary.acquire_refresh_lease(
        **_base_kwargs(
            schedule="",
            max_wait_seconds=5,
            now_fn=lambda: clock1[0],
            monotonic_fn=lambda: mono1[0],
            sleep_fn=lambda _s: pytest.fail("should not sleep"),
            check_deploy_fn=slow_clear_read,
            acquire_cli_fn=lambda cmd: (acquires1.append(cmd) or (0, "")),
        )
    )
    assert rc1 == 75
    assert acquires1 == []
    assert "wait budget exceeded" in line1
    assert "no data written, source freshness unverified" in line1

    # 2. Intentional zero-wait attempt is preserved even when deploy read takes > 0s.
    mono2 = [0.0]
    clock2 = [datetime(2026, 12, 18, 13, 44, 50, tzinfo=timezone.utc)]
    acquires2: list[list[str]] = []

    def clear_read_2s():
        mono2[0] += 2.0
        clock2[0] += timedelta(seconds=2.0)
        return None

    rc2, line2 = summary.acquire_refresh_lease(
        **_base_kwargs(
            schedule="",
            max_wait_seconds=0,
            now_fn=lambda: clock2[0],
            monotonic_fn=lambda: mono2[0],
            sleep_fn=lambda _s: pytest.fail("zero-wait must not sleep"),
            check_deploy_fn=clear_read_2s,
            acquire_cli_fn=lambda cmd: (acquires2.append(cmd) or (0, "")),
        )
    )
    assert rc2 == 0 and line2 == ""
    assert len(acquires2) == 1

    # Zero-wait busy acquire calls run_acquire once, never sleeps, returns 75.
    mono2b = [0.0]
    clock2b = [datetime(2026, 12, 18, 13, 44, 50, tzinfo=timezone.utc)]
    acquires2b: list[list[str]] = []
    sleeps2b: list[float] = []
    rc2b, line2b = summary.acquire_refresh_lease(
        **_base_kwargs(
            schedule="",
            max_wait_seconds=0,
            now_fn=lambda: clock2b[0],
            monotonic_fn=lambda: mono2b[0],
            sleep_fn=sleeps2b.append,
            check_deploy_fn=lambda: (mono2b.__setitem__(0, mono2b[0] + 2.0) or None),
            acquire_cli_fn=lambda cmd: (acquires2b.append(cmd) or (75, "environment lease busy\n")),
        )
    )
    assert rc2b == 75
    assert sleeps2b == []
    assert len(acquires2b) == 1
    assert "no data written, source freshness unverified" in line2b

    # 3. Dedicated broker post-I/O cutoff: 22:19:56Z + 6s clear read -> 22:20:02Z exits 75 with no acquire.
    clock3 = [datetime(2026, 12, 8, 22, 19, 56, tzinfo=timezone.utc)]
    mono3 = [0.0]
    acquires3: list[list[str]] = []

    def broker_slow_clear():
        mono3[0] += 6.0
        clock3[0] += timedelta(seconds=6.0)
        return None

    rc3, line3 = summary.acquire_refresh_lease(
        **_base_kwargs(
            schedule=summary.BROKER_WINDOW_SLOT,
            now_fn=lambda: clock3[0],
            monotonic_fn=lambda: mono3[0],
            sleep_fn=lambda _s: pytest.fail("should not sleep"),
            check_deploy_fn=broker_slow_clear,
            acquire_cli_fn=lambda cmd: (acquires3.append(cmd) or (0, "")),
        )
    )
    assert rc3 == 75
    assert acquires3 == []
    assert "quiet or market window" in line3

    # 4. Dedicated broker post-I/O control before cutoff: 22:19:56Z + 2s -> 22:19:58Z acquires once.
    clock4 = [datetime(2026, 12, 8, 22, 19, 56, tzinfo=timezone.utc)]
    mono4 = [0.0]
    acquires4: list[list[str]] = []

    def broker_fast_clear():
        mono4[0] += 2.0
        clock4[0] += timedelta(seconds=2.0)
        return None

    rc4, line4 = summary.acquire_refresh_lease(
        **_base_kwargs(
            schedule=summary.BROKER_WINDOW_SLOT,
            now_fn=lambda: clock4[0],
            monotonic_fn=lambda: mono4[0],
            sleep_fn=lambda _s: pytest.fail("should not sleep"),
            check_deploy_fn=broker_fast_clear,
            acquire_cli_fn=lambda cmd: (acquires4.append(cmd) or (0, "")),
        )
    )
    assert rc4 == 0 and line4 == ""
    assert len(acquires4) == 1


def _valid_broker_preflight_proof() -> dict[str, object]:
    return {
        "passed": True,
        "status": "pass",
        "read_only": True,
        "trade_date": "2026-12-18",
        "collection_mode": "per_symbol",
        "receipt": {"status": "complete", "collection_mode": "per_symbol"},
        "coverage": {"partition_verified": True, "expected_symbols": 1820, "missing_count": 0},
    }


@pytest.mark.parametrize(
    ("case_name", "broker_preflight_step", "lease_reason", "proof_override"),
    [
        ("busy_reason_no_proof", None, "lease busy, source freshness unverified", None),
        ("forged_preflight_reason_no_proof", None, "broker preflight already complete", None),
        ("valid_proof_without_preflight_step", None, "", _valid_broker_preflight_proof()),
        ("valid_proof_preflight_skipped", "skipped", "", _valid_broker_preflight_proof()),
        ("missing_proof_file", "success", "", "missing"),
        ("proof_passed_false", "success", "", {**_valid_broker_preflight_proof(), "passed": False}),
        ("proof_not_read_only", "success", "", {**_valid_broker_preflight_proof(), "read_only": False}),
        (
            "proof_receipt_partial",
            "success",
            "",
            {**_valid_broker_preflight_proof(), "receipt": {"status": "partial", "collection_mode": "per_symbol"}},
        ),
        (
            "proof_partition_unverified",
            "success",
            "",
            {**_valid_broker_preflight_proof(), "coverage": {"partition_verified": False, "expected_symbols": 1820}},
        ),
    ],
)
def test_summary_cli_requires_explicit_broker_completion_proof_for_skipped_lease(
    tmp_path, case_name, broker_preflight_step, lease_reason, proof_override
):
    from scripts import tw_refresh_outcome_summary as summary

    summary_file = tmp_path / f"{case_name}.md"
    args = [
        "--outcomes-dir", str(tmp_path),
        "--summary-file", str(summary_file),
        "--step", "lease=skipped",
        "--step", "taifex_refresh=skipped",
        "--step", "finmind_refresh=skipped",
        "--step", "refresh=skipped",
        "--step", "chip_refresh=skipped",
        "--step", "finmind_fundamentals_refresh=skipped",
        "--step", "steady_check=skipped",
    ]
    if broker_preflight_step is not None:
        args.extend(["--step", f"broker_preflight={broker_preflight_step}"])
    if lease_reason:
        args.extend(["--step-reason", f"lease={lease_reason}"])
    if proof_override == "missing":
        args.extend(["--broker-preflight-proof", str(tmp_path / "missing-proof.json")])
    elif isinstance(proof_override, dict):
        proof_path = tmp_path / f"{case_name}-proof.json"
        proof_path.write_text(json.dumps(proof_override), encoding="utf-8")
        args.extend(["--broker-preflight-proof", str(proof_path)])

    rc = summary.main(args)
    assert rc == 1
    rendered = summary_file.read_text(encoding="utf-8")
    assert "**Result: FAILED**" in rendered
    assert "**Result: all statuses passing**" not in rendered

    # Positive control: genuine verified read-only broker preflight proof with broker_preflight=success passes.
    if case_name == "busy_reason_no_proof":
        valid_path = tmp_path / "valid-proof.json"
        valid_path.write_text(json.dumps(_valid_broker_preflight_proof()), encoding="utf-8")
        ok_summary = tmp_path / "valid.md"
        ok_rc = summary.main([
            "--outcomes-dir", str(tmp_path),
            "--summary-file", str(ok_summary),
            "--broker-preflight-proof", str(valid_path),
            "--step", "broker_preflight=success",
            "--step", "lease=skipped",
            "--step", "finmind_refresh=skipped",
            "--step", "steady_check=skipped",
        ])
        assert ok_rc == 0
        ok_rendered = ok_summary.read_text(encoding="utf-8")
        assert "**Result: all statuses passing**" in ok_rendered
        assert "trade_date=2026-12-18" in ok_rendered


def test_lease_outcome_receipt_schema_sanitization_cap_and_evaluate(tmp_path: Path):
    from scripts import tw_refresh_outcome_summary as summary

    sentinel = "secret_token_sentinel_xyz"
    now = datetime(2026, 12, 30, 16, 7, 56, tzinfo=timezone.utc)
    base_run = summary._build_current_run_identity(
        repository="ajoe734/pantheon",
        run_id="52782647346",
        run_attempt="1",
        run_url="https://github.com/ajoe734/pantheon/actions/runs/52782647346",
        lease_owner="pantheon:ajoe734/pantheon:52782647346:1",
    )

    # 1. All 6 closed-schema receipt variants validate and stay well within LEASE_OUTCOME_MAX_BYTES (4096).
    variants = [
        (
            "active_deploy",
            "not_run",
            "lease_blocked_by_active_deploy",
            75,
            summary._build_active_deploy_blocker(
                {
                    "id": "52780879579",
                    "status": "in_progress",
                    "html_url": "https://github.com/ajoe734/pantheon/actions/runs/52780879579",
                },
                repository="ajoe734/pantheon",
                workflow="nonprod-deploy.yml",
            ),
        ),
        (
            "busy_verified",
            "not_run",
            "lease_busy",
            75,
            summary._parse_lease_busy_holder(
                "environment lease busy: dev environment is leased by "
                "pantheon:ajoe734/pantheon:52780879579:1 (deployment) until 2026-12-30T16:30:00Z"
            ),
        ),
        (
            "busy_cas_owner",
            "not_run",
            "lease_busy",
            75,
            summary._parse_lease_busy_holder(
                "environment lease busy: dev environment lease CAS remained contended; "
                "last owner=pantheon:ajoe734/pantheon:52780879579:2"
            ),
        ),
        (
            "busy_cas_no_owner",
            "not_run",
            "lease_busy",
            75,
            summary._parse_lease_busy_holder(
                f"dev environment lease CAS remained contended {sentinel}"
            ),
        ),
        (
            "busy_unparsed_redacted",
            "not_run",
            "lease_busy",
            75,
            summary._parse_lease_busy_holder(
                f"weird stderr FINMIND_API_TOKEN={sentinel}"
            ),
        ),
        (
            "wait_budget",
            "not_run",
            "lease_wait_budget_exceeded",
            75,
            {"kind": "wait_budget_exceeded"},
        ),
        (
            "broker_window_closed",
            "not_run",
            "broker_window_closed",
            75,
            {"kind": "broker_window_closed"},
        ),
        (
            "deploy_read_error",
            "failed",
            "deploy_run_state_read_failed",
            75,
            {"kind": "deploy_run_state_read_error", "error_kind": "http_status", "http_status": 500, "deploy_workflow": "nonprod-deploy.yml"},
        ),
        (
            "lease_cli_error",
            "failed",
            "lease_cli_error",
            2,
            {"kind": "lease_cli_error", "cli_exit_code": 2},
        ),
    ]
    for name, status, reason, exit_code, blocker in variants:
        payload = summary.build_lease_outcome_payload(
            status=status,
            reason=reason,
            exit_code=exit_code,
            recorded_at=now,
            schedule="0 8 * * 1-5",
            wait_seconds_budget=1800,
            poll_seconds=60,
            elapsed_wait_seconds=1800 if status == "not_run" else 0,
            poll_count=31 if status == "not_run" else 1,
            sleep_count=30 if status == "not_run" else 0,
            acquire_attempts=31 if name.startswith("busy") else 0,
            current_run=base_run,
            blocker=blocker,
        )
        out_path = tmp_path / f"{name}.json"
        written = summary.write_lease_outcome(out_path, payload)
        assert written <= summary.LEASE_OUTCOME_MAX_BYTES
        text = out_path.read_text(encoding="utf-8")
        assert sentinel not in text
        validated = summary.validate_lease_outcome_payload(json.loads(text))
        assert validated is not None
        assert validated["status"] == status
        assert validated["reason"] == reason
        if name == "busy_cas_owner":
            assert validated["blocker"]["holder_verified"] is True
            assert validated["blocker"]["cas_contended"] is True
            assert validated["blocker"]["holder_run_id"] == "52780879579"
        if name in ("busy_cas_no_owner", "busy_unparsed_redacted"):
            assert validated["blocker"]["holder_verified"] is False

    # 2. Oversized receipt is rejected by write_lease_outcome.
    oversized = summary.build_lease_outcome_payload(
        status="not_run",
        reason="lease_wait_budget_exceeded",
        exit_code=75,
        recorded_at=now,
        schedule="",
        wait_seconds_budget=1800,
        poll_seconds=60,
        elapsed_wait_seconds=1800,
        poll_count=31,
        sleep_count=30,
        acquire_attempts=0,
        current_run=base_run,
        blocker={"kind": "wait_budget_exceeded", "pad": "x" * 5000},
    )
    with pytest.raises(ValueError, match="lease_outcome_exceeds_max_bytes"):
        summary.write_lease_outcome(tmp_path / "too-big.json", oversized)

    # 3. evaluate() honors valid not_run/failed lease receipts and rejects forged completed receipts.
    eval_dir = tmp_path / "eval_not_run"
    eval_dir.mkdir()
    not_run_payload = json.loads((tmp_path / "active_deploy.json").read_text(encoding="utf-8"))
    summary.write_lease_outcome(eval_dir / "tw-refresh-outcome.json", not_run_payload)
    rows_nr, fail_nr = summary.evaluate(
        {"lease": "failure", "refresh": "skipped", "steady_check": "skipped"},
        eval_dir,
    )
    assert fail_nr
    assert any(
        r["name"] == "Acquire shared dev environment lease"
        and r["reason"] == "lease not acquired (exit 75)"
        for r in rows_nr
    )
    assert any(r["name"] == "refresh_execution" and r["status"] == "not_run" and "52780879579" in r["reason"] for r in rows_nr)
    rendered_nr = summary.render(rows_nr, fail_nr)
    assert rendered_nr.count("lease_blocked_by_active_deploy") == 2

    eval_fail_dir = tmp_path / "eval_failed"
    eval_fail_dir.mkdir()
    read_fail_payload = json.loads((tmp_path / "deploy_read_error.json").read_text(encoding="utf-8"))
    summary.write_lease_outcome(eval_fail_dir / "tw-refresh-outcome.json", read_fail_payload)
    rows_rf, fail_rf = summary.evaluate(
        {"lease": "failure", "refresh": "skipped", "steady_check": "skipped"},
        eval_fail_dir,
    )
    assert fail_rf
    assert any(
        r["name"] == "Acquire shared dev environment lease"
        and r["reason"] == "lease not acquired (exit 75)"
        for r in rows_rf
    )
    assert any(r["name"] == "refresh_execution" and r["status"] == "failed" and "http_status=500" in r["reason"] for r in rows_rf)
    rendered_rf = summary.render(rows_rf, fail_rf)
    assert rendered_rf.count("deploy_run_state_read_failed") == 2

    eval_forged_dir = tmp_path / "eval_forged"
    eval_forged_dir.mkdir()
    (eval_forged_dir / "tw-refresh-outcome.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    rows_fg, fail_fg = summary.evaluate(
        {"lease": "failure", "refresh": "skipped", "steady_check": "skipped"},
        eval_forged_dir,
    )
    assert fail_fg
    assert any(r["name"] == "Acquire shared dev environment lease" and "lease not acquired" in r["reason"] for r in rows_fg)
    assert any(r["name"] == "refresh_execution" and r["status"] == "not_run" for r in rows_fg)


def test_lease_identity_verification_and_redacted_formatters(tmp_path: Path):
    from scripts import tw_refresh_outcome_summary as summary

    sentinel = "review_leak_sentinel_20261231"
    allowed = {"ajoe734/pantheon", "ajoe734/execute-plans"}

    # 1. Known lease owners and valid modes verify; arbitrary owners/modes/repos stay unverified and un-echoed.
    for owner, mode in (
        ("pantheon:ajoe734/pantheon:52780879579:1", "deployment"),
        ("pantheon:ajoe734/pantheon:52780879579:2:rollback", "deployment"),
        ("execute-plans:ajoe734/execute-plans:99001:1", "qualification"),
    ):
        parsed = summary._parse_lease_busy_holder(
            f"dev environment is leased by {owner} ({mode}) until 2026-12-30T16:30:00Z",
            allowed_repositories=allowed,
        )
        assert parsed["holder_verified"] is True
        assert parsed["holder_owner"] == owner
        assert parsed["holder_mode"] == mode

    for bad_stderr in (
        "dev environment is leased by review_fixture_20261231 (deployment) until 2026-12-30T16:30:00Z",
        "dev environment is leased by execute-plans:ajoe734/pantheon:123:1 (deployment) until 2026-12-30T16:30:00Z",
        "dev environment is leased by pantheon:ajoe734/execute-plans:123:1 (deployment) until 2026-12-30T16:30:00Z",
        "dev environment is leased by pantheon:unrelated/pantheon:123:1 (deployment) until 2026-12-30T16:30:00Z",
        "dev environment is leased by pantheon:ajoe734/pantheon:52780879579:1 (bogus_mode) until 2026-12-30T16:30:00Z",
        "dev environment is leased by pantheon:evil/other:123:1 (deployment) until 2026-12-30T16:30:00Z",
        f"dev environment lease CAS remained contended; last owner=unknown_{sentinel}",
        f"unexpected cli error {sentinel}",
    ):
        parsed = summary._parse_lease_busy_holder(bad_stderr, allowed_repositories=allowed)
        assert parsed["holder_verified"] is False
        assert "holder_owner" not in parsed
        rendered = summary.format_lease_busy_summary(bad_stderr, schedule="0 8 * * 1-5", wait_seconds=1800)
        assert "review_fixture_20261231" not in rendered
        assert "execute-plans:ajoe734/pantheon:123:1" not in rendered
        assert "pantheon:ajoe734/execute-plans:123:1" not in rendered
        assert "unrelated/pantheon" not in rendered
        assert "evil/other" not in rendered
        assert "bogus_mode" not in rendered
        assert sentinel not in rendered
        assert "holder unverified" in rendered
        # Default allowlist (allowed_repositories=None) must reject the same untrusted/mismatched owners.
        assert summary._parse_lease_busy_holder(bad_stderr)["holder_verified"] is False

    # 2. Deploy run parser & blocker reject contradictory id/url, wrong repo, and wrong origin; rebuild canonical URL.
    with pytest.raises(summary.DeployRunReadError, match="contradictory"):
        summary.parse_active_dev_deploy_run(
            {"workflow_runs": [{"id": 123, "status": "in_progress", "html_url": "https://github.com/ajoe734/pantheon/actions/runs/456"}]},
            repository="ajoe734/pantheon",
        )
    with pytest.raises(summary.DeployRunReadError, match="invalid deploy run identity"):
        summary.parse_active_dev_deploy_run(
            {"workflow_runs": [{"id": 123, "status": "in_progress", "html_url": "https://github.com/evil/other/actions/runs/123"}]},
            repository="ajoe734/pantheon",
        )
    with pytest.raises(summary.DeployRunReadError, match="invalid deploy run identity"):
        summary.parse_active_dev_deploy_run(
            {"workflow_runs": [{"id": 123, "status": "in_progress", "html_url": "https://evil.example/ajoe734/pantheon/actions/runs/123"}]},
            repository="ajoe734/pantheon",
        )
    rebuilt = summary.parse_active_dev_deploy_run(
        {"workflow_runs": [{"id": 123, "status": "in_progress"}]},
        repository="ajoe734/pantheon",
    )
    assert rebuilt == {"id": "123", "status": "in_progress", "html_url": "https://github.com/ajoe734/pantheon/actions/runs/123"}
    with pytest.raises(summary.DeployRunReadError, match="contradictory"):
        summary._build_active_deploy_blocker(
            {"id": "123", "status": "in_progress", "html_url": "https://github.com/ajoe734/pantheon/actions/runs/456"},
            repository="ajoe734/pantheon",
            workflow="nonprod-deploy.yml",
        )

    # 3. fetch_active_dev_deploy_run and format_deploy_read_failure_summary never echo HTTP body or network exception text.
    def _http_500_opener(req, timeout=30):
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            {},
            io.BytesIO(f'{{"message":"leak {sentinel}"}}'.encode("utf-8")),
        )

    with pytest.raises(summary.DeployRunReadError) as exc_http:
        summary.fetch_active_dev_deploy_run(repository="ajoe734/pantheon", token="ghs_test", opener=_http_500_opener)
    assert sentinel not in str(exc_http.value)
    assert sentinel not in summary.format_deploy_read_failure_summary(str(exc_http.value), schedule="0 7 * * 1-5")

    def _net_err_opener(req, timeout=30):
        raise urllib.error.URLError(f"boom {sentinel}")

    with pytest.raises(summary.DeployRunReadError) as exc_net:
        summary.fetch_active_dev_deploy_run(repository="ajoe734/pantheon", token="ghs_test", opener=_net_err_opener)
    assert sentinel not in str(exc_net.value)
    assert "network error" in summary.format_deploy_read_failure_summary(str(exc_net.value), schedule="0 7 * * 1-5")
    assert sentinel not in summary.format_deploy_read_failure_summary(f"raw error {sentinel}", schedule="0 7 * * 1-5")

    # 4. validate_lease_outcome_payload rejects contradictory identities and unverified holders with owner strings.
    now = datetime(2026, 12, 30, 16, 7, 56, tzinfo=timezone.utc)
    base_run = summary._build_current_run_identity(
        repository="ajoe734/pantheon",
        run_id="52782647346",
        run_attempt="1",
        run_url="https://github.com/ajoe734/pantheon/actions/runs/52782647346",
        lease_owner="pantheon:ajoe734/pantheon:52782647346:1",
    )
    for bad_blocker in (
        {"kind": "active_deploy", "deploy_run_id": "123", "deploy_run_status": "in_progress", "deploy_run_url": "https://github.com/ajoe734/pantheon/actions/runs/456"},
        {"kind": "active_deploy", "deploy_run_id": "123", "deploy_run_status": "in_progress", "deploy_run_url": "https://github.com/evil/other/actions/runs/123"},
        {"kind": "active_deploy", "deploy_run_id": "123", "deploy_run_status": "in_progress", "deploy_run_url": "https://example.invalid/ajoe734/pantheon/actions/runs/123"},
        {"kind": "active_deploy", "deploy_run_id": "123", "deploy_run_status": "in_progress", "deploy_run_url": "https://github.com/unrelated/pantheon/actions/runs/123"},
    ):
        payload = summary.build_lease_outcome_payload(
            status="not_run", reason="lease_blocked_by_active_deploy", exit_code=75, recorded_at=now,
            schedule="0 8 * * 1-5", wait_seconds_budget=1800, poll_seconds=60, elapsed_wait_seconds=1800,
            poll_count=31, sleep_count=30, acquire_attempts=0, current_run=base_run, blocker=bad_blocker,
        )
        assert summary.validate_lease_outcome_payload(payload) is None
        # Even with empty current_run, untrusted origin or untrusted repo must fail validation.
        empty_run_payload = {**payload, "current_run": {}}
        assert summary.validate_lease_outcome_payload(empty_run_payload) is None
        eval_dir = tmp_path / f"tamper_deploy_{hash(bad_blocker['deploy_run_url']) & 0xffff}"
        eval_dir.mkdir(exist_ok=True)
        summary.write_lease_outcome(eval_dir / "tw-refresh-outcome.json", payload)
        rows_t, fails_t = summary.evaluate({"lease": "failure", "refresh": "skipped", "steady_check": "skipped"}, eval_dir)
        assert fails_t
        rendered_t = summary.render(rows_t, fails_t)
        assert "example.invalid" not in rendered_t
        assert "unrelated/pantheon" not in rendered_t
        assert "evil/other" not in rendered_t

    bad_url_run_payload = summary.build_lease_outcome_payload(
        status="not_run", reason="lease_wait_budget_exceeded", exit_code=75, recorded_at=now,
        schedule="0 8 * * 1-5", wait_seconds_budget=1800, poll_seconds=60, elapsed_wait_seconds=1800,
        poll_count=31, sleep_count=30, acquire_attempts=0,
        current_run={**base_run, "run_url": "https://example.invalid/ajoe734/pantheon/actions/runs/52782647346"},
        blocker={"kind": "wait_budget_exceeded"},
    )
    assert summary.validate_lease_outcome_payload(bad_url_run_payload) is None

    for bad_holder in (
        {"kind": "lease_holder", "holder_verified": True, "holder_owner": "review_fixture_20261231", "holder_mode": "deployment", "holder_expires_at": "2026-12-30T16:30:00Z"},
        {"kind": "lease_holder", "holder_verified": True, "holder_owner": "execute-plans:ajoe734/pantheon:123:1", "holder_mode": "deployment", "holder_expires_at": "2026-12-30T16:30:00Z"},
        {"kind": "lease_holder", "holder_verified": True, "holder_owner": "pantheon:ajoe734/execute-plans:123:1", "holder_mode": "deployment", "holder_expires_at": "2026-12-30T16:30:00Z"},
        {"kind": "lease_holder", "holder_verified": True, "holder_owner": "pantheon:unrelated/pantheon:123:1", "holder_mode": "deployment", "holder_expires_at": "2026-12-30T16:30:00Z"},
        {"kind": "lease_holder", "holder_verified": True, "holder_owner": "pantheon:ajoe734/pantheon:52780879579:1", "holder_mode": "bogus", "holder_expires_at": "2026-12-30T16:30:00Z"},
        {"kind": "lease_holder", "holder_verified": True, "holder_owner": "pantheon:ajoe734/pantheon:52780879579:1", "holder_run_id": "999999", "holder_mode": "deployment", "holder_expires_at": "2026-12-30T16:30:00Z"},
    ):
        payload = summary.build_lease_outcome_payload(
            status="not_run", reason="lease_busy", exit_code=75, recorded_at=now,
            schedule="0 8 * * 1-5", wait_seconds_budget=1800, poll_seconds=60, elapsed_wait_seconds=1800,
            poll_count=31, sleep_count=30, acquire_attempts=31, current_run=base_run, blocker=bad_holder,
        )
        assert summary.validate_lease_outcome_payload(payload) is None
        eval_dir = tmp_path / f"tamper_holder_{hash(bad_holder['holder_owner']) & 0xffff}"
        eval_dir.mkdir(exist_ok=True)
        summary.write_lease_outcome(eval_dir / "tw-refresh-outcome.json", payload)
        rows_h, fails_h = summary.evaluate({"lease": "failure", "refresh": "skipped", "steady_check": "skipped"}, eval_dir)
        assert fails_h
        rendered_h = summary.render(rows_h, fails_h)
        assert bad_holder["holder_owner"] not in rendered_h
        assert "holder_verified" not in rendered_h

    # HTTP protocol errors (IncompleteRead / BadStatusLine) map to restricted DeployRunReadError in both layers.
    import http.client

    for proto_name, proto_exc in (
        ("incomplete_read", http.client.IncompleteRead(b'{"workflow_runs":offline_marker', 83)),
        ("bad_status_line", http.client.BadStatusLine("offline_marker")),
    ):
        def _proto_opener(req, timeout=30, exc=proto_exc):
            raise exc

        with pytest.raises(summary.DeployRunReadError) as exc_proto:
            summary.fetch_active_dev_deploy_run(repository="ajoe734/pantheon", token="ghs_test", opener=_proto_opener)
        assert exc_proto.value.error_kind == "network_error"
        assert "offline_marker" not in str(exc_proto.value)
        assert '{"workflow_runs":' not in str(exc_proto.value)

        proto_out = tmp_path / f"proto_{proto_name}.json"
        proto_acquires: list[list[str]] = []
        p_rc, p_line = summary.acquire_refresh_lease(
            schedule="0 7 * * 1-5",
            lease_cli=tmp_path / "dev_environment_lease.py",
            lease_repository="ajoe734/execute-plans",
            lease_branch="environment-coordination",
            lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
            lease_resource="pantheon-dev-environment",
            lease_mode="deployment",
            lease_owner="pantheon:ajoe734/pantheon:52782647346:1",
            lease_ttl_seconds=300,
            lease_state_file=tmp_path / "state.json",
            lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52782647346",
            deploy_repository="ajoe734/pantheon",
            now_fn=lambda: now,
            monotonic_fn=lambda: 0.0,
            sleep_fn=lambda _s: pytest.fail("must not sleep"),
            check_deploy_fn=lambda exc=proto_exc: (_ for _ in ()).throw(exc),
            acquire_cli_fn=lambda cmd: (proto_acquires.append(cmd) or (0, "")),
            outcome_out=proto_out,
            run_id="52782647346",
            run_attempt="1",
        )
        assert p_rc == 75
        assert proto_acquires == []
        assert "offline_marker" not in p_line
        assert '{"workflow_runs":' not in p_line
        assert "network error" in p_line
        proto_raw = proto_out.read_text(encoding="utf-8")
        assert "offline_marker" not in proto_raw
        assert '{"workflow_runs":' not in proto_raw
        proto_rec = json.loads(proto_raw)
        assert proto_rec["status"] == "failed"
        assert proto_rec["reason"] == "deploy_run_state_read_failed"
        assert proto_rec["blocker"]["error_kind"] == "network_error"
        eval_proto_dir = tmp_path / f"eval_proto_{proto_name}"
        eval_proto_dir.mkdir()
        summary.write_lease_outcome(eval_proto_dir / "tw-refresh-outcome.json", proto_rec)
        p_rows, p_fails = summary.evaluate({"lease": "failure", "refresh": "skipped", "steady_check": "skipped"}, eval_proto_dir)
        assert p_fails
        p_rendered = summary.render(p_rows, p_fails)
        assert "offline_marker" not in p_rendered
        assert '{"workflow_runs":' not in p_rendered
        assert "error_kind=network_error" in p_rendered

    stripped_payload = summary.build_lease_outcome_payload(
        status="not_run", reason="lease_busy", exit_code=75, recorded_at=now,
        schedule="0 8 * * 1-5", wait_seconds_budget=1800, poll_seconds=60, elapsed_wait_seconds=1800,
        poll_count=31, sleep_count=30, acquire_attempts=31, current_run=base_run,
        blocker={"kind": "lease_holder", "holder_verified": False, "holder_owner": "review_fixture_20261231"},
    )
    validated_stripped = summary.validate_lease_outcome_payload(stripped_payload)
    assert validated_stripped is not None
    assert validated_stripped["blocker"] == {"kind": "lease_holder", "holder_verified": False}

    # 5. acquire_refresh_lease rejects contradictory injected check_deploy_fn identity as read failure (rc=75, 0 acquires).
    out_file = tmp_path / "contradictory.json"
    acquires: list[list[str]] = []
    rc, line = summary.acquire_refresh_lease(
        schedule="0 7 * * 1-5",
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner="pantheon:ajoe734/pantheon:52782647346:1",
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52782647346",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: now,
        monotonic_fn=lambda: 0.0,
        sleep_fn=lambda _s: pytest.fail("must not sleep"),
        check_deploy_fn=lambda: {"id": "123", "status": "in_progress", "html_url": "https://github.com/ajoe734/pantheon/actions/runs/456"},
        acquire_cli_fn=lambda cmd: (acquires.append(cmd) or (0, "")),
        outcome_out=out_file,
        run_id="52782647346",
        run_attempt="1",
    )
    assert rc == 75
    assert acquires == []
    assert "456" not in line
    assert "invalid deploy run identity" in line
    rec = json.loads(out_file.read_text(encoding="utf-8"))
    assert rec["status"] == "failed"
    assert rec["reason"] == "deploy_run_state_read_failed"
    assert rec["blocker"]["error_kind"] == "malformed_response"
    assert rec["blocker"]["detail_code"] == "invalid_deploy_identity"


def _rate_limit_79_stderr(
    *,
    owner: str,
    reset_desc: str = "2026-12-31T11:56:56Z",
    wait_seconds: str = "42.7",
    remaining_budget: str = "0.0",
    phase: str = "acquire",
    http_status: str = "403",
    message: str = "API rate limit exceeded",
) -> str:
    return (
        "environment lease rate_limited_rollback_pending: "
        "rate_limited_rollback_pending: "
        f"GitHub API rate limit reset ({reset_desc}, wait {wait_seconds}s) "
        f"exceeds remaining lease budget ({remaining_budget}s) "
        f"during {phase} for {owner}: "
        f"GitHub API {http_status}: {message}\n"
    )


def test_acquire_refresh_lease_rate_limit_79_recovers_52956638799_in_broker_window(tmp_path: Path, capsys):
    from scripts import tw_refresh_outcome_summary as summary

    owner = "pantheon:ajoe734/pantheon:52956638799:1"
    clock = [datetime(2026, 12, 31, 11, 30, 0, tzinfo=timezone.utc)]
    mono = [0.0]
    sleeps: list[float] = []
    events: list[str] = []
    deploys = [0]
    acquire_cmds: list[list[str]] = []
    out_file = tmp_path / "tw-refresh-outcome.json"

    def sleep_fn(sec: float) -> None:
        sleeps.append(sec)
        events.append(f"sleep:{sec:.1f}")
        mono[0] += sec
        clock[0] += timedelta(seconds=sec)

    def check_deploy():
        events.append("deploy")
        deploys[0] += 1
        if deploys[0] <= 25:
            return {
                "id": "52950934142",
                "status": "in_progress",
                "html_url": "https://github.com/ajoe734/pantheon/actions/runs/52950934142",
            }
        return None

    def run_acquire(cmd: list[str]) -> tuple[int, str]:
        events.append("acquire")
        acquire_cmds.append(cmd)
        if len(acquire_cmds) == 1:
            reset_iso = (clock[0] + timedelta(seconds=42)).strftime("%Y-%m-%dT%H:%M:%SZ")
            return 79, _rate_limit_79_stderr(owner=owner, reset_desc=reset_iso, wait_seconds="42.7")
        return 0, ""

    rc, line = summary.acquire_refresh_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52956638799",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock[0],
        monotonic_fn=lambda: mono[0],
        sleep_fn=sleep_fn,
        check_deploy_fn=check_deploy,
        acquire_cli_fn=run_acquire,
        outcome_out=out_file,
        run_id="52956638799",
        run_attempt="1",
    )
    assert rc == 0 and line == ""
    assert not out_file.exists()
    assert deploys[0] == 27
    assert sleeps == [60.0] * 26
    assert len(acquire_cmds) == 2
    assert all(cmd[cmd.index("--wait-seconds") + 1] == "0" for cmd in acquire_cmds)
    assert events[-5:] == ["deploy", "acquire", "sleep:60.0", "deploy", "acquire"]
    err = capsys.readouterr().err
    assert "rate-limited" in err and "HTTP 403" in err and "next poll 60.0s" in err
    assert "rollback" not in err.lower()


@pytest.mark.parametrize("slot", ["", "0 7 * * 1-5"])
@pytest.mark.parametrize(
    ("http_status", "wait_seconds", "expected_sleep"),
    [
        ("403", "42.7", 60.0),
        ("429", "95.3", 95.3),
    ],
)
def test_acquire_refresh_lease_rate_limit_79_non_broker_recovers_respecting_wait_and_poll(
    tmp_path: Path, slot: str, http_status: str, wait_seconds: str, expected_sleep: float
):
    from scripts import tw_refresh_outcome_summary as summary

    owner = "pantheon:ajoe734/pantheon:52960000001:1"
    clock = [datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)]
    mono = [0.0]
    sleeps: list[float] = []
    events: list[str] = []
    acquires: list[list[str]] = []
    out_file = tmp_path / "tw-refresh-outcome.json"

    def sleep_fn(sec: float) -> None:
        sleeps.append(sec)
        events.append(f"sleep:{sec:.1f}")
        mono[0] += sec
        clock[0] += timedelta(seconds=sec)

    def check_deploy():
        events.append("deploy")
        return None

    def run_acquire(cmd: list[str]) -> tuple[int, str]:
        events.append("acquire")
        acquires.append(cmd)
        if len(acquires) == 1:
            if http_status == "429":
                reset_desc = f"{wait_seconds}s"
            else:
                reset_desc = (clock[0] + timedelta(seconds=42)).strftime("%Y-%m-%dT%H:%M:%SZ")
            return 79, _rate_limit_79_stderr(
                owner=owner,
                reset_desc=reset_desc,
                wait_seconds=wait_seconds,
                http_status=http_status,
            )
        return 0, ""

    rc, line = summary.acquire_refresh_lease(
        schedule=slot,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000001",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock[0],
        monotonic_fn=lambda: mono[0],
        sleep_fn=sleep_fn,
        check_deploy_fn=check_deploy,
        acquire_cli_fn=run_acquire,
        outcome_out=out_file,
        run_id="52960000001",
        run_attempt="1",
    )
    assert rc == 0 and line == ""
    assert not out_file.exists()
    assert sleeps == [expected_sleep]
    assert events == ["deploy", "acquire", f"sleep:{expected_sleep:.1f}", "deploy", "acquire"]
    assert all(cmd[cmd.index("--wait-seconds") + 1] == "0" for cmd in acquires)


def test_acquire_refresh_lease_rate_limit_79_enforces_wait_ceilings_and_poll_caps(tmp_path: Path):
    from scripts import tw_refresh_outcome_summary as summary

    def _run_case(
        name: str,
        *,
        schedule: str,
        start_iso: str,
        max_wait_seconds: int | None,
        wait_seq: list[str],
    ) -> tuple[int, str, list[float], int, dict[str, Any]]:
        owner = "pantheon:ajoe734/pantheon:52960000002:1"
        clock = [datetime.fromisoformat(start_iso.replace("Z", "+00:00"))]
        mono = [0.0]
        sleeps: list[float] = []
        acquires = [0]
        out_file = tmp_path / f"{name}.json"

        def sleep_fn(sec: float) -> None:
            sleeps.append(sec)
            mono[0] += sec
            clock[0] += timedelta(seconds=sec)

        def run_acquire(_cmd: list[str]) -> tuple[int, str]:
            acquires[0] += 1
            idx = min(acquires[0] - 1, len(wait_seq) - 1)
            w = wait_seq[idx]
            return 79, _rate_limit_79_stderr(owner=owner, reset_desc=f"{w}s", wait_seconds=w, http_status="429")

        rc, line = summary.acquire_refresh_lease(
            schedule=schedule,
            lease_cli=tmp_path / "dev_environment_lease.py",
            lease_repository="ajoe734/execute-plans",
            lease_branch="environment-coordination",
            lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
            lease_resource="pantheon-dev-environment",
            lease_mode="deployment",
            lease_owner=owner,
            lease_ttl_seconds=300,
            lease_state_file=tmp_path / f"missing-{name}.json",
            lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000002",
            deploy_repository="ajoe734/pantheon",
            max_wait_seconds=max_wait_seconds,
            now_fn=lambda: clock[0],
            monotonic_fn=lambda: mono[0],
            sleep_fn=sleep_fn,
            check_deploy_fn=lambda: None,
            acquire_cli_fn=run_acquire,
            outcome_out=out_file,
            run_id="52960000002",
            run_attempt="1",
        )
        raw = out_file.read_text(encoding="utf-8")
        assert len(raw.encode("utf-8")) <= summary.LEASE_OUTCOME_MAX_BYTES
        rec = json.loads(raw)
        assert rec["status"] == "failed"
        assert rec["reason"] == "lease_cli_error"
        assert rec["exit_code"] == 79
        assert rec["lease_acquired"] is False
        assert rec["data_written"] is False
        assert rec["source_freshness_verified"] is False
        assert rec["blocker"] == {"kind": "lease_cli_error", "cli_exit_code": 79}
        assert "rollback" not in line.lower()
        return rc, line, sleeps, acquires[0], rec

    # 1. After 29 sleeps (1740s), wait 90.0s would cross 1800s -> no sleep past ceiling.
    rc1, _, sleeps1, acq1, rec1 = _run_case(
        "non_broker_tail_overflow",
        schedule="",
        start_iso="2026-12-31T07:00:00Z",
        max_wait_seconds=None,
        wait_seq=["42.7"] * 29 + ["90.0"],
    )
    assert rc1 == 79 and acq1 == 30 and sleeps1 == [60.0] * 29 and rec1["poll_count"] == 30

    # 2. Wait 1801.0s at t=0 exceeds 1800s -> zero sleeps, immediate 79 receipt.
    rc2, _, sleeps2, acq2, _ = _run_case(
        "non_broker_immediate_overflow",
        schedule="0 7 * * 1-5",
        start_iso="2026-12-31T07:00:00Z",
        max_wait_seconds=None,
        wait_seq=["1801.0"],
    )
    assert rc2 == 79 and acq2 == 1 and sleeps2 == []

    # 3. Huge wait value must not trigger timedelta OverflowError.
    rc3, _, sleeps3, acq3, _ = _run_case(
        "non_broker_huge_wait",
        schedule="",
        start_iso="2026-12-31T07:00:00Z",
        max_wait_seconds=None,
        wait_seq=["99999999999999999999.0"],
    )
    assert rc3 == 79 and acq3 == 1 and sleeps3 == []

    # 4. Explicit zero-wait budget refuses sleep and returns 79 receipt.
    rc4, _, sleeps4, acq4, _ = _run_case(
        "non_broker_zero_wait",
        schedule="",
        start_iso="2026-12-31T07:00:00Z",
        max_wait_seconds=0,
        wait_seq=["42.7"],
    )
    assert rc4 == 79 and acq4 == 1 and sleeps4 == []

    # 5. Repeated 79s to exhaustion respect poll caps: non-broker <= 31 polls / 30 sleeps.
    rc5, _, sleeps5, acq5, rec5 = _run_case(
        "non_broker_repeated_79",
        schedule="",
        start_iso="2026-12-31T07:00:00Z",
        max_wait_seconds=None,
        wait_seq=["42.7"],
    )
    assert rc5 == 79 and acq5 == 31 and sleeps5 == [60.0] * 30 and rec5["poll_count"] == 31

    # 6. Repeated 79s to exhaustion in broker window: <= 61 polls / 60 sleeps.
    rc6, _, sleeps6, acq6, rec6 = _run_case(
        "broker_repeated_79",
        schedule=summary.BROKER_WINDOW_SLOT,
        start_iso="2026-12-31T11:30:00Z",
        max_wait_seconds=None,
        wait_seq=["42.7"],
    )
    assert rc6 == 79 and acq6 == 61 and sleeps6 == [60.0] * 60 and rec6["poll_count"] == 61

    # 7. Dedicated broker quiet cutoff refuses sleep when next poll or reset wait crosses 22:20:00Z.
    rc7, _, sleeps7, acq7, _ = _run_case(
        "broker_quiet_cutoff_60s",
        schedule=summary.BROKER_WINDOW_SLOT,
        start_iso="2026-12-31T22:19:10Z",
        max_wait_seconds=None,
        wait_seq=["42.7"],
    )
    assert rc7 == 79 and acq7 == 1 and sleeps7 == []

    rc8, _, sleeps8, acq8, _ = _run_case(
        "broker_quiet_cutoff_150s",
        schedule=summary.BROKER_WINDOW_SLOT,
        start_iso="2026-12-31T22:18:00Z",
        max_wait_seconds=None,
        wait_seq=["150.0"],
    )
    assert rc8 == 79 and acq8 == 1 and sleeps8 == []


def test_acquire_refresh_lease_rate_limit_79_new_active_deploy_blocks_retry_and_oversleep(tmp_path: Path):
    from scripts import tw_refresh_outcome_summary as summary

    owner = "pantheon:ajoe734/pantheon:52960000003:1"
    new_deploy = {
        "id": "52960000999",
        "status": "in_progress",
        "html_url": "https://github.com/ajoe734/pantheon/actions/runs/52960000999",
    }

    # Subcase A: after 79 wait, poll #2 sees a new deploy (must NOT acquire); poll #3 clears -> acquires.
    clock_a = [datetime(2026, 12, 31, 11, 30, 0, tzinfo=timezone.utc)]
    mono_a = [0.0]
    sleeps_a: list[float] = []
    events_a: list[str] = []
    deploys_a = [0]
    acquires_a = [0]

    def sleep_a(sec: float) -> None:
        sleeps_a.append(sec)
        events_a.append(f"sleep:{sec:.1f}")
        mono_a[0] += sec
        clock_a[0] += timedelta(seconds=sec)

    def check_a():
        events_a.append("deploy")
        deploys_a[0] += 1
        return new_deploy if deploys_a[0] == 2 else None

    def acq_a(_cmd: list[str]) -> tuple[int, str]:
        events_a.append("acquire")
        acquires_a[0] += 1
        if acquires_a[0] == 1:
            return 79, _rate_limit_79_stderr(owner=owner, reset_desc="42.7s", wait_seconds="42.7", http_status="429")
        return 0, ""

    rc_a, line_a = summary.acquire_refresh_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state-a.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000003",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock_a[0],
        monotonic_fn=lambda: mono_a[0],
        sleep_fn=sleep_a,
        check_deploy_fn=check_a,
        acquire_cli_fn=acq_a,
        run_id="52960000003",
        run_attempt="1",
    )
    assert rc_a == 0 and line_a == ""
    assert sleeps_a == [60.0, 60.0]
    assert acquires_a[0] == 2
    assert events_a == ["deploy", "acquire", "sleep:60.0", "deploy", "sleep:60.0", "deploy", "acquire"]

    # Subcase B: new deploy stays active until budget expires -> exit 75 not_run/active_deploy, no retry acquire.
    clock_b = [datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)]
    mono_b = [0.0]
    sleeps_b: list[float] = []
    deploys_b = [0]
    acquires_b = [0]
    out_b = tmp_path / "b.json"

    def sleep_b(sec: float) -> None:
        sleeps_b.append(sec)
        mono_b[0] += sec
        clock_b[0] += timedelta(seconds=sec)

    def check_b():
        deploys_b[0] += 1
        return None if deploys_b[0] == 1 else new_deploy

    def acq_b(_cmd: list[str]) -> tuple[int, str]:
        acquires_b[0] += 1
        return 79, _rate_limit_79_stderr(owner=owner, reset_desc="42.7s", wait_seconds="42.7", http_status="429")

    rc_b, line_b = summary.acquire_refresh_lease(
        schedule="",
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state-b.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000003",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock_b[0],
        monotonic_fn=lambda: mono_b[0],
        sleep_fn=sleep_b,
        check_deploy_fn=check_b,
        acquire_cli_fn=acq_b,
        outcome_out=out_b,
        run_id="52960000003",
        run_attempt="1",
    )
    assert rc_b == 75 and acquires_b[0] == 1 and sleeps_b == [60.0] * 30
    assert "52960000999" in line_b
    rec_b = json.loads(out_b.read_text(encoding="utf-8"))
    assert rec_b["status"] == "not_run" and rec_b["reason"] == "lease_blocked_by_active_deploy"

    # Subcase C: slow check_deploy I/O overshoot after a 79 wait still returns exit 79 failed/lease_cli_error.
    clock_c = [datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)]
    mono_c = [0.0]
    sleeps_c: list[float] = []
    deploys_c = [0]
    acquires_c = [0]
    out_c = tmp_path / "c.json"

    def sleep_c(sec: float) -> None:
        sleeps_c.append(sec)
        mono_c[0] += sec
        clock_c[0] += timedelta(seconds=sec)

    def check_c():
        deploys_c[0] += 1
        if deploys_c[0] == 2:
            mono_c[0] += 120.0
            clock_c[0] += timedelta(seconds=120.0)
        return None

    rc_c, _ = summary.acquire_refresh_lease(
        schedule="",
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state-c.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000003",
        deploy_repository="ajoe734/pantheon",
        max_wait_seconds=120,
        now_fn=lambda: clock_c[0],
        monotonic_fn=lambda: mono_c[0],
        sleep_fn=sleep_c,
        check_deploy_fn=check_c,
        acquire_cli_fn=lambda _cmd: (
            acquires_c.__setitem__(0, acquires_c[0] + 1)
            or (79, _rate_limit_79_stderr(owner=owner, reset_desc="42.7s", wait_seconds="42.7", http_status="429"))
        ),
        outcome_out=out_c,
        run_id="52960000003",
        run_attempt="1",
    )
    assert rc_c == 79 and acquires_c[0] == 1 and sleeps_c == [60.0]
    rec_c = json.loads(out_c.read_text(encoding="utf-8"))
    assert rec_c["status"] == "failed" and rec_c["reason"] == "lease_cli_error" and rec_c["exit_code"] == 79


@pytest.mark.parametrize(
    "state_kind",
    ["regular_file", "empty_file", "dangling_symlink"],
)
def test_acquire_refresh_lease_rate_limit_79_refuses_preexisting_state_file(tmp_path: Path, state_kind: str):
    from scripts import tw_refresh_outcome_summary as summary

    owner = "pantheon:ajoe734/pantheon:52960000004:1"
    state_file = tmp_path / f"state-{state_kind}.json"
    if state_kind == "regular_file":
        state_file.write_text('{"leaseId":"existing"}\n', encoding="utf-8")
    elif state_kind == "empty_file":
        state_file.write_text("", encoding="utf-8")
    else:
        state_file.symlink_to(tmp_path / "does-not-exist.json")

    sleeps: list[float] = []
    acquires = [0]
    out_file = tmp_path / f"{state_kind}.json"
    rc, line = summary.acquire_refresh_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=state_file,
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000004",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: datetime(2026, 12, 31, 11, 30, 0, tzinfo=timezone.utc),
        monotonic_fn=lambda: 0.0,
        sleep_fn=sleeps.append,
        check_deploy_fn=lambda: None,
        acquire_cli_fn=lambda _cmd: (
            acquires.__setitem__(0, acquires[0] + 1)
            or (79, _rate_limit_79_stderr(owner=owner, reset_desc="42.7s", wait_seconds="42.7", http_status="429"))
        ),
        outcome_out=out_file,
        run_id="52960000004",
        run_attempt="1",
    )
    assert rc == 79 and acquires[0] == 1 and sleeps == []
    assert "rollback" not in line.lower()
    rec = json.loads(out_file.read_text(encoding="utf-8"))
    assert rec["status"] == "failed" and rec["reason"] == "lease_cli_error" and rec["blocker"]["cli_exit_code"] == 79


@pytest.mark.parametrize(
    "scenario",
    [
        "created_during_sleep",
        "created_during_second_deploy_check",
        "intermediate_deploy_then_created_during_sleep",
        "intermediate_deploy_then_created_during_third_deploy_check",
        "unverifiable_stat_not_a_dir_on_first_79",
        "unverifiable_stat_permission_error_before_retry",
    ],
)
def test_acquire_refresh_lease_rate_limit_79_refuses_post_79_or_unverifiable_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
):
    from scripts import tw_refresh_outcome_summary as summary

    owner = "pantheon:ajoe734/pantheon:52960000008:1"
    active_deploy = {
        "id": "52960000888",
        "status": "in_progress",
        "html_url": "https://github.com/ajoe734/pantheon/actions/runs/52960000888",
    }
    if scenario == "unverifiable_stat_not_a_dir_on_first_79":
        blocker_file = tmp_path / "not-a-dir"
        blocker_file.write_text("file\n", encoding="utf-8")
        state_file = blocker_file / "state.json"
    else:
        state_file = tmp_path / f"state-{scenario}.json"

    clock = [datetime(2026, 12, 31, 11, 56, 15, tzinfo=timezone.utc)]
    mono = [0.0]
    sleeps: list[float] = []
    deploys = [0]
    acquires = [0]
    out_file = tmp_path / f"outcome-{scenario}.json"

    if scenario == "unverifiable_stat_permission_error_before_retry":
        real_lstat = os.lstat

        def _fake_lstat(path, *args, **kwargs):
            if str(path) == str(state_file):
                if sleeps:
                    raise PermissionError(13, "Permission denied", str(path))
                raise FileNotFoundError(2, "No such file or directory", str(path))
            return real_lstat(path, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", _fake_lstat)

    def sleep_fn(sec: float) -> None:
        sleeps.append(sec)
        mono[0] += sec
        clock[0] += timedelta(seconds=sec)
        if scenario == "created_during_sleep" and len(sleeps) == 1:
            state_file.write_text('{"leaseId":"late"}\n', encoding="utf-8")
        elif scenario == "intermediate_deploy_then_created_during_sleep" and len(sleeps) == 2:
            state_file.write_text('{"leaseId":"late-after-deploy"}\n', encoding="utf-8")

    def check_deploy():
        deploys[0] += 1
        if scenario == "created_during_second_deploy_check" and deploys[0] == 2:
            state_file.write_text('{"leaseId":"created-in-deploy-2"}\n', encoding="utf-8")
            return None
        if scenario in {
            "intermediate_deploy_then_created_during_sleep",
            "intermediate_deploy_then_created_during_third_deploy_check",
        }:
            if deploys[0] == 2:
                return active_deploy
            if scenario == "intermediate_deploy_then_created_during_third_deploy_check" and deploys[0] == 3:
                state_file.write_text('{"leaseId":"created-in-deploy-3"}\n', encoding="utf-8")
                return None
        return None

    def run_acquire(_cmd: list[str]) -> tuple[int, str]:
        acquires[0] += 1
        return 79, _rate_limit_79_stderr(owner=owner, reset_desc="42.7s", wait_seconds="42.7", http_status="429")

    rc, line = summary.acquire_refresh_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=state_file,
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000008",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: clock[0],
        monotonic_fn=lambda: mono[0],
        sleep_fn=sleep_fn,
        check_deploy_fn=check_deploy,
        acquire_cli_fn=run_acquire,
        outcome_out=out_file,
        run_id="52960000008",
        run_attempt="1",
    )
    assert rc == 79
    assert acquires[0] == 1
    assert "rollback" not in line.lower()
    if scenario == "unverifiable_stat_not_a_dir_on_first_79":
        assert sleeps == []
    elif scenario in {
        "created_during_sleep",
        "created_during_second_deploy_check",
        "unverifiable_stat_permission_error_before_retry",
    }:
        assert len(sleeps) == 1
    else:
        assert len(sleeps) == 2
    raw = out_file.read_bytes()
    assert len(raw) <= summary.LEASE_OUTCOME_MAX_BYTES
    rec = json.loads(raw.decode("utf-8"))
    assert rec["status"] == "failed"
    assert rec["reason"] == "lease_cli_error"
    assert rec["exit_code"] == 79
    assert rec["lease_acquired"] is False
    assert rec["data_written"] is False
    assert rec["source_freshness_verified"] is False
    assert rec["blocker"] == {"kind": "lease_cli_error", "cli_exit_code": 79}


@pytest.mark.parametrize(
    ("case_name", "bad_stderr"),
    [
        ("empty", ""),
        ("wrong_phase_verify", _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", phase="verify")),
        (
            "predecessor_handoff",
            "environment lease rate_limited_rollback_pending: rate_limited_rollback_pending: "
            "predecessor heartbeat lost due to rate_limited and reset (2026-12-31T11:56:56Z, wait 42.7s) "
            "exceeds remaining rollback lease budget (0.0s) for pantheon:ajoe734/pantheon:52960000005:1\n",
        ),
        (
            "no_budget_rollback",
            "environment lease rate_limited_rollback_pending: rate_limited_rollback_pending: "
            "no budget for fresh rollback lease\n",
        ),
        ("owner_rollback_suffix", _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1:rollback")),
        ("owner_wrong_run", _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:99999999999:1")),
        ("nonzero_inner_budget", _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", remaining_budget="5.0")),
        ("http_500", _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", http_status="500")),
        ("malformed_reset_desc", _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", reset_desc="soon")),
        (
            "contradictory_duration",
            _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", reset_desc="10.0s", wait_seconds="42.7"),
        ),
        (
            "stale_reset_year",
            _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", reset_desc="2020-01-01T00:00:00Z"),
        ),
        (
            "multiline_second_lease",
            _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", reset_desc="42.7s", http_status="429")
            + "environment lease failed: ambiguous\n",
        ),
        (
            "multiline_traceback",
            _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", reset_desc="42.7s", http_status="429")
            + "Traceback (most recent call last):\n",
        ),
        (
            "multiline_json_leaseid",
            _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", reset_desc="42.7s", http_status="429")
            + '{"leaseId": "abc"}\n',
        ),
        (
            "epoch_min_year_0001",
            _rate_limit_79_stderr(
                owner="pantheon:ajoe734/pantheon:52960000005:1",
                reset_desc="0001-01-01T00:00:00Z",
                wait_seconds="42.7",
                http_status="429",
            ),
        ),
        (
            "overflow_year_9999_offset",
            _rate_limit_79_stderr(
                owner="pantheon:ajoe734/pantheon:52960000005:1",
                reset_desc="9999-12-31T23:59:59-01:00",
                wait_seconds="42.7",
                http_status="429",
            ),
        ),
        (
            "underflow_year_0001_offset",
            _rate_limit_79_stderr(
                owner="pantheon:ajoe734/pantheon:52960000005:1",
                reset_desc="0001-01-01T00:00:00+01:00",
                wait_seconds="42.7",
                http_status="429",
            ),
        ),
        (
            "far_future_contradiction",
            _rate_limit_79_stderr(
                owner="pantheon:ajoe734/pantheon:52960000005:1",
                reset_desc="9999-12-31T23:59:59Z",
                wait_seconds="42.7",
                http_status="403",
            ),
        ),
        (
            "invalid_calendar_date",
            _rate_limit_79_stderr(
                owner="pantheon:ajoe734/pantheon:52960000005:1",
                reset_desc="2026-02-30T00:00:00Z",
                wait_seconds="42.7",
                http_status="403",
            ),
        ),
        (
            "multiline_leased_by_other",
            _rate_limit_79_stderr(owner="pantheon:ajoe734/pantheon:52960000005:1", reset_desc="42.7s", http_status="429")
            + "dev environment is leased by other (deployment) until 2026-12-31T12:05:00Z\n",
        ),
    ],
)
def test_acquire_refresh_lease_rate_limit_79_refuses_ambiguous_stderr(tmp_path: Path, case_name: str, bad_stderr: str):
    from scripts import tw_refresh_outcome_summary as summary

    assert summary._sanitize_utc_iso("0001-01-01T00:00:00Z") == "0001-01-01T00:00:00Z"
    assert summary._sanitize_utc_iso("9999-12-31T23:59:59-01:00") is None
    assert summary._sanitize_utc_iso("0001-01-01T00:00:00+01:00") is None

    owner = "pantheon:ajoe734/pantheon:52960000005:1"
    sleeps: list[float] = []
    acquires = [0]
    out_file = tmp_path / f"{case_name}.json"
    rc, line = summary.acquire_refresh_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / f"missing-{case_name}.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000005",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: datetime(2026, 12, 31, 11, 56, 15, tzinfo=timezone.utc),
        monotonic_fn=lambda: 0.0,
        sleep_fn=sleeps.append,
        check_deploy_fn=lambda: None,
        acquire_cli_fn=lambda _cmd: (acquires.__setitem__(0, acquires[0] + 1) or (79, bad_stderr)),
        outcome_out=out_file,
        run_id="52960000005",
        run_attempt="1",
    )
    assert rc == 79 and acquires[0] == 1 and sleeps == []
    assert "rollback" not in line.lower()
    raw = out_file.read_bytes()
    assert len(raw) <= summary.LEASE_OUTCOME_MAX_BYTES
    rec = json.loads(raw.decode("utf-8"))
    assert rec["status"] == "failed"
    assert rec["reason"] == "lease_cli_error"
    assert rec["exit_code"] == 79
    assert rec["lease_acquired"] is False
    assert rec["data_written"] is False
    assert rec["source_freshness_verified"] is False
    assert rec["blocker"] == {"kind": "lease_cli_error", "cli_exit_code": 79}


def test_acquire_refresh_lease_rate_limit_79_redacts_secrets_and_preserves_other_errors(tmp_path: Path, capsys):
    from scripts import tw_refresh_outcome_summary as summary

    sentinel = "FINMIND_API_TOKEN=secret_rl79_sentinel"
    owner = "pantheon:ajoe734/pantheon:52960000006:1"

    # 1. Recoverable 79 with sentinel in trailing message never leaks sentinel anywhere.
    rec_attempts = [0]
    rc_ok, line_ok = summary.acquire_refresh_lease(
        schedule=summary.BROKER_WINDOW_SLOT,
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state-ok.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000006",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: datetime(2026, 12, 31, 11, 30, 0, tzinfo=timezone.utc),
        monotonic_fn=lambda: 0.0,
        sleep_fn=lambda _s: None,
        check_deploy_fn=lambda: None,
        acquire_cli_fn=lambda _cmd: (
            rec_attempts.__setitem__(0, rec_attempts[0] + 1)
            or (
                (79, _rate_limit_79_stderr(owner=owner, reset_desc="42.7s", http_status="429", message=sentinel))
                if rec_attempts[0] == 1
                else (0, "")
            )
        ),
        run_id="52960000006",
        run_attempt="1",
    )
    err_ok = capsys.readouterr().err
    assert rc_ok == 0 and line_ok == ""
    assert sentinel not in err_ok and "secret_rl79_sentinel" not in err_ok

    # 2. Unrecoverable 79 with sentinel keeps receipt <= 4096 B, redacts everywhere, and evaluate() fails cleanly.
    eval_dir = tmp_path / "eval_rl79"
    eval_dir.mkdir()
    out_fail = eval_dir / "tw-refresh-outcome.json"
    rc_fail, line_fail = summary.acquire_refresh_lease(
        schedule="",
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state-fail.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000006",
        deploy_repository="ajoe734/pantheon",
        max_wait_seconds=0,
        now_fn=lambda: datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc),
        monotonic_fn=lambda: 0.0,
        sleep_fn=lambda _s: pytest.fail("zero wait must not sleep"),
        check_deploy_fn=lambda: None,
        acquire_cli_fn=lambda _cmd: (
            79,
            _rate_limit_79_stderr(owner=owner, reset_desc="42.7s", http_status="429", message=sentinel),
        ),
        outcome_out=out_fail,
        run_id="52960000006",
        run_attempt="1",
    )
    err_fail = capsys.readouterr().err
    raw_fail = out_fail.read_text(encoding="utf-8")
    assert rc_fail == 79
    assert len(raw_fail.encode("utf-8")) <= summary.LEASE_OUTCOME_MAX_BYTES
    rows, failures = summary.evaluate(
        {"lease": "failure", "refresh": "skipped", "steady_check": "skipped"},
        eval_dir,
    )
    rendered = summary.render(rows, failures)
    for text in (err_fail, line_fail, raw_fail, rendered):
        assert sentinel not in text and "secret_rl79_sentinel" not in text
        assert "rollback" not in text.lower()
    assert failures
    assert "**Result: all statuses passing**" not in rendered
    assert "| refresh_execution | check | failed | lease_cli_error: cli_exit_code=79" in rendered

    # 3. Other non-75/non-79 CLI errors (exit 2, 78) still fail immediately with 0 sleeps.
    for other_rc in (2, 78):
        sleeps_other: list[float] = []
        acquires_other = [0]
        out_other = tmp_path / f"other-{other_rc}.json"
        rc_o, _ = summary.acquire_refresh_lease(
            schedule="",
            lease_cli=tmp_path / "dev_environment_lease.py",
            lease_repository="ajoe734/execute-plans",
            lease_branch="environment-coordination",
            lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
            lease_resource="pantheon-dev-environment",
            lease_mode="deployment",
            lease_owner=owner,
            lease_ttl_seconds=300,
            lease_state_file=tmp_path / f"state-{other_rc}.json",
            lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000006",
            deploy_repository="ajoe734/pantheon",
            now_fn=lambda: datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc),
            monotonic_fn=lambda: 0.0,
            sleep_fn=sleeps_other.append,
            check_deploy_fn=lambda: None,
            acquire_cli_fn=lambda _cmd, r=other_rc: (acquires_other.__setitem__(0, acquires_other[0] + 1) or (r, "boom\n")),
            outcome_out=out_other,
            run_id="52960000006",
            run_attempt="1",
        )
        assert rc_o == other_rc and acquires_other[0] == 1 and sleeps_other == []
        rec_o = json.loads(out_other.read_text(encoding="utf-8"))
        assert rec_o["status"] == "failed" and rec_o["reason"] == "lease_cli_error"
        assert rec_o["blocker"] == {"kind": "lease_cli_error", "cli_exit_code": other_rc}

    # 4. Standard exit-75 busy holder still waits on 60s cadence and acquires once cleared.
    busy_attempts = [0]
    busy_sleeps: list[float] = []
    busy_mono = [0.0]
    rc_b, line_b = summary.acquire_refresh_lease(
        schedule="",
        lease_cli=tmp_path / "dev_environment_lease.py",
        lease_repository="ajoe734/execute-plans",
        lease_branch="environment-coordination",
        lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
        lease_resource="pantheon-dev-environment",
        lease_mode="deployment",
        lease_owner=owner,
        lease_ttl_seconds=300,
        lease_state_file=tmp_path / "state-busy.json",
        lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000006",
        deploy_repository="ajoe734/pantheon",
        now_fn=lambda: datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc),
        monotonic_fn=lambda: busy_mono[0],
        sleep_fn=lambda s: (busy_sleeps.append(s) or busy_mono.__setitem__(0, busy_mono[0] + s)),
        check_deploy_fn=lambda: None,
        acquire_cli_fn=lambda _cmd: (
            busy_attempts.__setitem__(0, busy_attempts[0] + 1)
            or (
                (75, "environment lease busy: dev environment is leased by pantheon:ajoe734/pantheon:52960000009:1 (deployment) until 2026-12-31T07:05:00Z\n")
                if busy_attempts[0] == 1
                else (0, "")
            )
        ),
        run_id="52960000006",
        run_attempt="1",
    )
    assert rc_b == 0 and line_b == "" and busy_attempts[0] == 2 and busy_sleeps == [60.0]


@pytest.mark.parametrize("limit_kind", ["primary_403", "secondary_429"])
def test_acquire_refresh_lease_rate_limit_79_real_pinned_cli_loopback(tmp_path: Path, limit_kind: str):
    """Exercise the real scripts/dev_environment_lease.py CLI against an offline loopback GitHub stub."""
    import email.utils
    from scripts import tw_refresh_outcome_summary as summary

    pinned_cli = ROOT / "scripts" / "dev_environment_lease.py"
    owner = "pantheon:ajoe734/pantheon:52960000007:1"
    state_file = tmp_path / f"real-state-{limit_kind}.json"
    out_file = tmp_path / f"real-outcome-{limit_kind}.json"
    base_now = datetime(2026, 12, 31, 11, 56, 15, tzinfo=timezone.utc)
    clock = [base_now]
    mono = [0.0]
    sleeps: list[float] = []
    events: list[str] = []
    state = {"contents_calls": 0}

    class _StubGitHub(BaseHTTPRequestHandler):
        def _send(self, code: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Date", email.utils.format_datetime(clock[0], usegmt=True))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if "/git/ref/" in self.path:
                self._send(200, {"object": {"sha": "a" * 40}})
                return
            if "/contents/" in self.path:
                state["contents_calls"] += 1
                if state["contents_calls"] == 1:
                    if limit_kind == "primary_403":
                        reset_epoch = int((clock[0] + timedelta(seconds=41)).timestamp())
                        self._send(
                            403,
                            {"message": "API rate limit exceeded"},
                            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset_epoch)},
                        )
                    else:
                        self._send(
                            429,
                            {"message": "You have exceeded a secondary rate limit"},
                            {"Retry-After": "90"},
                        )
                    return
                self._send(404, {"message": "Not Found"})
                return
            self._send(404, {"message": "Not Found"})

        def do_PUT(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            self._send(201, {"content": {"sha": "b" * 40}})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    server = HTTPServer(("127.0.0.1", 0), _StubGitHub)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def sleep_fn(sec: float) -> None:
            sleeps.append(sec)
            events.append(f"sleep:{sec:.1f}")
            mono[0] += sec
            clock[0] += timedelta(seconds=sec)

        def check_deploy():
            events.append("deploy")
            return None

        def run_real_cli(cmd: list[str]) -> tuple[int, str]:
            events.append("acquire")
            assert cmd[cmd.index("--wait-seconds") + 1] == "0"
            child_env = dict(os.environ)
            child_env.pop("GITHUB_TOKEN", None)
            child_env["PANTHEON_ENVIRONMENT_LEASE_TOKEN"] = "offline-dummy-lease-token"
            proc = subprocess.run(
                [*cmd, "--api-url", f"http://127.0.0.1:{port}"],
                capture_output=True,
                text=True,
                check=False,
                env=child_env,
                timeout=20,
            )
            return proc.returncode, proc.stderr

        rc, line = summary.acquire_refresh_lease(
            schedule=summary.BROKER_WINDOW_SLOT,
            lease_cli=pinned_cli,
            lease_repository="ajoe734/execute-plans",
            lease_branch="environment-coordination",
            lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
            lease_resource="pantheon-dev-environment",
            lease_mode="deployment",
            lease_owner=owner,
            lease_ttl_seconds=300,
            lease_state_file=state_file,
            lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000007",
            deploy_repository="ajoe734/pantheon",
            now_fn=lambda: clock[0],
            monotonic_fn=lambda: mono[0],
            sleep_fn=sleep_fn,
            check_deploy_fn=check_deploy,
            acquire_cli_fn=run_real_cli,
            outcome_out=out_file,
            run_id="52960000007",
            run_attempt="1",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert rc == 0 and line == ""
    assert not out_file.exists()
    assert state_file.is_file()
    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted["owner"] == owner
    assert len(sleeps) == 1
    if limit_kind == "primary_403":
        assert sleeps[0] == 60.0
    else:
        assert 90.0 <= sleeps[0] <= 93.0
    assert events[0:2] == ["deploy", "acquire"]
    assert events[2].startswith("sleep:")
    assert events[3:] == ["deploy", "acquire"]


def test_acquire_refresh_lease_rate_limit_79_real_pinned_cli_loopback_min_year_reset(tmp_path: Path):
    """Real pinned CLI 429 with X-RateLimit-Reset=-62135596800 and Retry-After=42 fails closed with exit-79 receipt."""
    import email.utils
    from scripts import tw_refresh_outcome_summary as summary

    pinned_cli = ROOT / "scripts" / "dev_environment_lease.py"
    owner = "pantheon:ajoe734/pantheon:52960000009:1"
    state_file = tmp_path / "real-state-min-year.json"
    out_file = tmp_path / "real-outcome-min-year.json"
    base_now = datetime(2026, 12, 31, 11, 56, 15, tzinfo=timezone.utc)
    sleeps: list[float] = []
    acquires = [0]
    captured_stderr: list[str] = []

    class _StubGitHubMinYear(BaseHTTPRequestHandler):
        def _send(self, code: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Date", email.utils.format_datetime(base_now, usegmt=True))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if "/git/ref/" in self.path:
                self._send(200, {"object": {"sha": "a" * 40}})
                return
            if "/contents/" in self.path:
                self._send(
                    429,
                    {"message": "You have exceeded a secondary rate limit"},
                    {"X-RateLimit-Reset": "-62135596800", "Retry-After": "42"},
                )
                return
            self._send(404, {"message": "Not Found"})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    server = HTTPServer(("127.0.0.1", 0), _StubGitHubMinYear)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def run_real_cli(cmd: list[str]) -> tuple[int, str]:
            acquires[0] += 1
            assert cmd[cmd.index("--wait-seconds") + 1] == "0"
            child_env = dict(os.environ)
            child_env.pop("GITHUB_TOKEN", None)
            child_env["PANTHEON_ENVIRONMENT_LEASE_TOKEN"] = "offline-dummy-lease-token"
            proc = subprocess.run(
                [*cmd, "--api-url", f"http://127.0.0.1:{port}"],
                capture_output=True,
                text=True,
                check=False,
                env=child_env,
                timeout=20,
            )
            captured_stderr.append(proc.stderr)
            return proc.returncode, proc.stderr

        rc, line = summary.acquire_refresh_lease(
            schedule=summary.BROKER_WINDOW_SLOT,
            lease_cli=pinned_cli,
            lease_repository="ajoe734/execute-plans",
            lease_branch="environment-coordination",
            lease_path=".pantheon/environment-leases/pantheon-dev-environment.json",
            lease_resource="pantheon-dev-environment",
            lease_mode="deployment",
            lease_owner=owner,
            lease_ttl_seconds=300,
            lease_state_file=state_file,
            lease_run_url="https://github.com/ajoe734/pantheon/actions/runs/52960000009",
            deploy_repository="ajoe734/pantheon",
            now_fn=lambda: base_now,
            monotonic_fn=lambda: 0.0,
            sleep_fn=sleeps.append,
            check_deploy_fn=lambda: None,
            acquire_cli_fn=run_real_cli,
            outcome_out=out_file,
            run_id="52960000009",
            run_attempt="1",
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert len(captured_stderr) == 1
    assert "0001-01-01T00:00:00Z" in captured_stderr[0]
    assert rc == 79
    assert acquires[0] == 1
    assert sleeps == []
    assert not state_file.exists()
    assert "rollback" not in line.lower()
    raw = out_file.read_bytes()
    assert len(raw) <= summary.LEASE_OUTCOME_MAX_BYTES
    rec = json.loads(raw.decode("utf-8"))
    assert rec["status"] == "failed"
    assert rec["reason"] == "lease_cli_error"
    assert rec["exit_code"] == 79
    assert rec["lease_acquired"] is False
    assert rec["data_written"] is False
    assert rec["source_freshness_verified"] is False
    assert rec["blocker"] == {"kind": "lease_cli_error", "cli_exit_code": 79}


def _deploy_script_real_preflight_without_readback(tmp_path: Path) -> Path:
    """Copy of deploy_nonprod_vm.sh keeping REAL preflight & binding, skipping only post-run readback."""
    scripts = tmp_path / "scripts-real-preflight"
    scripts.mkdir()
    for entry in DEPLOY_SCRIPT.parent.iterdir():
        if entry != DEPLOY_SCRIPT:
            (scripts / entry.name).symlink_to(entry)
    content = _deploy_script_text()
    needle = '  verify_bounded_source_refresh_readback "${refresh_started_at}" || refresh_rc=$?\n'
    assert needle in content
    content = content.replace(needle, "")
    patched = scripts / DEPLOY_SCRIPT.name
    patched.write_text(content, encoding="utf-8")
    return patched


def test_ordinary_official_cash_refresh_binds_monitored_pending_symbols_unbound_vs_bound_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """TW-OFFICIAL-PENDING-CASH-REQUEST-BINDING-20261204: real caller capture + unbound vs bound controls."""
    from services.source_ingestion.active_universe import build_active_universe_job_fanout
    from services.source_ingestion.connectors.taiwan_official import (
        TaiwanOfficialMarketDatasetAdapter,
        governed_taiwan_calendar_evidence,
    )
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
    from services.source_ingestion.snapshot_universe import STATE_SCHEMA_VERSION
    from services.source_ingestion.tests.test_taiwan_official_connectors import _two_venue_cash_request
    from services.source_ingestion.tests.test_tw_close_reconcile import (
        DAILY_QUOTES_URL,
        MI_INDEX_URL,
        _collector_records,
        _row,
    )

    session = "2026-06-23"
    active_paper = ("2330.TWSE", "2317.TWSE", "0050.TWSE")
    monitored_tpex = ("4563.TPEX", "6488.TPEX", "8069.TPEX")
    older_monitored = "8299.TPEX"

    # Build real snapshot store + governed SnapshotUniverse: active Paper already official for 2026-06-23;
    # 3 monitored TPEx symbols hold provisional collector closes for 2026-06-23; 8299.TPEX holds an older
    # provisional close for 2026-06-21 (must NOT be bound as a 2026-06-23 symbol).
    snap_path = tmp_path / "latest_market_snapshots.jsonl"
    store = LatestMarketSnapshotStore(snap_path)
    seed_req = _two_venue_cash_request(("TWSE", "TPEx"), tpex_codes=("3105",), max_records=100)
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", ",".join(active_paper))
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)

    def forbidden_fetch(*args, **kwargs):
        raise AssertionError("live provider fetch must never be called in offline binding control")

    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_payload", forbidden_fetch)
    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_price_history_records", forbidden_fetch)

    initial_official = execute_provider_owned_adapter(
        connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
        fetch={
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": seed_req,
            "max_records": 100,
        },
        trace_id="seed-active-official",
    )
    store.append_normalized_records(initial_official, ingest_run_id="official-active", observed_at="2026-06-23T11:00:00Z")
    for sym in monitored_tpex:
        code = sym.rsplit(".", 1)[0]
        store.append_normalized_records(
            _collector_records(
                tmp_path,
                [{**_row(session, 999.0, url=DAILY_QUOTES_URL), "symbol": code, "exchange": "TPEX"}],
                source_id="collector-tw-tpex-price-history",
            ),
            ingest_run_id=f"collector-{code}",
            observed_at="2026-06-23T07:00:00Z",
        )
    store.append_normalized_records(
        _collector_records(
            tmp_path,
            [{**_row("2026-06-21", 888.0, url=DAILY_QUOTES_URL), "symbol": "8299", "exchange": "TPEX"}],
            source_id="collector-tw-tpex-price-history",
        ),
        ingest_run_id="collector-8299",
        observed_at="2026-06-21T07:00:00Z",
    )

    universe_path = snap_path.with_name(snap_path.name + ".universe.json")
    universe_payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "updated_at": "2026-06-23T07:05:00Z",
        "members": {
            "2330": {"symbol": "2330.TWSE", "last_requested_date": session, "origin": "static"},
            "2317": {"symbol": "2317.TWSE", "last_requested_date": session, "origin": "static"},
            "0050": {"symbol": "0050.TWSE", "last_requested_date": session, "origin": "static"},
            "4563": {"symbol": "4563.TPEX", "last_requested_date": session, "origin": "request"},
            "6488": {"symbol": "6488.TPEX", "last_requested_date": session, "origin": "request"},
            "8069": {"symbol": "8069.TPEX", "last_requested_date": session, "origin": "request"},
            "8299": {"symbol": older_monitored, "last_requested_date": "2026-06-21", "origin": "request"},
        },
        "transitions": [],
        "transitions_total": 0,
    }
    universe_bytes = json.dumps(universe_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    universe_path.write_bytes(universe_bytes)
    universe_mtime_before = universe_path.stat().st_mtime_ns

    cal_ev = {
        **governed_taiwan_calendar_evidence(venue="TWSE", trade_date=session),
        "fetched_at": "2026-06-01T00:00:00Z",
    }
    latest_snapshots = {}
    for sym in active_paper:
        pub = store.get(sym).to_public_dict()
        pub["calendar_evidence"] = cal_ev
        latest_snapshots[sym] = pub

    image_id = "sha256:" + "a" * 64
    initial_state = {
        "image_id": image_id,
        "compose_image_id": image_id,
        "container_env": [
            "PANTHEON_EXTERNAL_EGRESS=deny",
            "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
            "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS=" + ",".join(active_paper),
        ],
        "latest_snapshots": latest_snapshots,
        "monitored_snapshot_path": str(snap_path),
        "runtime_manager_output": ",".join(active_paper),
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)
    patched_script = _deploy_script_real_preflight_without_readback(tmp_path)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"] = ",".join(active_paper)
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    test_env["PYTHONPATH"] = str(ROOT)
    # 2026-06-24 07:30 Taipei: past official 07:00 publication cutoff for 2026-06-23.
    test_env["PANTHEON_REFRESH_PREFLIGHT_NOW"] = "2026-06-23T23:30:00Z"

    preflight_out = tmp_path / "preflight_only_valid.json"
    pre_proc = subprocess.run(
        ["bash", str(patched_script), "--refresh-only", "--preflight-only", "--output", str(preflight_out)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert pre_proc.returncode == 0, f"stderr:\n{pre_proc.stderr}\nstdout:\n{pre_proc.stdout}"
    pre_json = json.loads(preflight_out.read_text(encoding="utf-8"))
    assert (pre_json["status"], pre_json["reason"], pre_json["session_date"]) == (
        "proceed",
        "official_rows_missing_collector_only",
        session,
    )
    assert pre_json["pending_session_symbols"] == list(monitored_tpex)

    proc = subprocess.run(
        ["bash", str(patched_script), "--refresh-only", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"

    # Verify read-only SnapshotUniverse inspection and exact caller request capture.
    assert universe_path.read_bytes() == universe_bytes
    assert universe_path.stat().st_mtime_ns == universe_mtime_before

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state.get("monitored_close_exec_count") == 2
    schedules = state.get("active_universe_schedules") or []
    assert len(schedules) == 1
    captured_schedule = schedules[0]
    assert captured_schedule["run_date"] == session
    assert captured_schedule["enqueue"] is True
    assert captured_schedule["default_max_symbols_per_job"] == 100
    assert [m["symbol"] for m in captured_schedule["members"]] == list(monitored_tpex)
    assert older_monitored not in [m["symbol"] for m in captured_schedule["members"]]
    assert len(captured_schedule["rules"]) == 1
    assert captured_schedule["rules"][0]["connector_id"] == "tw-twse-tpex-official-market"
    assert captured_schedule["rules"][0]["dataset"] == "tw_price_daily"
    # Official cash pending binding never re-registers connectors or writes desired_state.json.
    assert not state.get("configured_connectors")
    assert "written_desired_state" not in state

    # Active Paper priority set passed into bounded runtime stays strictly active_paper (never widened!).
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    bounded_up = next(e for e in events if e.get("event") == "posture_apply")
    assert bounded_up["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert not any(e.get("event") == "compose_up" for e in events), "source-ingest must not be recreated"
    assert bounded_up["env"]["SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"] == ",".join(active_paper)

    # Convert the REAL captured active-universe/schedule request into frontier job_parameters.
    fanout = build_active_universe_job_fanout(
        members=captured_schedule["members"],
        rules=captured_schedule["rules"],
        run_date=captured_schedule["run_date"],
        default_max_symbols_per_job=captured_schedule["default_max_symbols_per_job"],
    )
    assert len(fanout["jobs"]) == 1
    captured_job_parameters = fanout["jobs"][0]
    assert captured_job_parameters["symbols"] == list(monitored_tpex)
    assert captured_job_parameters["run_date"] == session

    # Unbound vs bound controls across BOTH venue orders, cap 100, >100 preceding TPEx rows.
    for venues in (("TWSE", "TPEx"), ("TPEx", "TWSE")):
        cash_request = _two_venue_cash_request(
            venues,
            tpex_codes=(*map(str, range(4001, 4105)), "4563", "6488", "8069"),
            max_records=100,
        )
        fetch_cfg = {
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": cash_request,
            "max_records": 100,
        }
        # UNBOUND CONTROL (job_parameters=None): misses all 3 monitored pending TPEx symbols!
        unbound_records = execute_provider_owned_adapter(
            connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
            fetch=fetch_cfg,
            job_parameters=None,
            trace_id=f"unbound-{'-'.join(venues)}",
        )
        assert len(unbound_records) == 100
        unbound_symbols = {r.metadata["symbol_canonical"] for r in unbound_records}
        assert set(monitored_tpex).isdisjoint(unbound_symbols)

        # BOUND CONTROL (job_parameters=captured_job_parameters): keeps all 3 TPEx + 32 closes/active Paper.
        bound_records = execute_provider_owned_adapter(
            connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
            fetch=fetch_cfg,
            job_parameters=captured_job_parameters,
            trace_id=f"bound-{'-'.join(venues)}",
        )
        assert len(bound_records) == 100
        bound_symbols = {r.metadata["symbol_canonical"] for r in bound_records}
        assert set(monitored_tpex) <= bound_symbols
        for sym in active_paper:
            dates = [r.metadata["normalized_row"]["date"] for r in bound_records if r.metadata["symbol_canonical"] == sym]
            assert len(dates) == 32 and dates[-1] == session

        # Persist bound records onto an isolated copy of the provisional store and verify official readback!
        order_store = LatestMarketSnapshotStore(tmp_path / f"reconcile-{'-'.join(venues)}.jsonl")
        for sym in (*active_paper, *monitored_tpex):
            venue = sym.rsplit(".", 1)[1]
            order_store.append_normalized_records(
                _collector_records(
                    tmp_path,
                    [
                        {
                            **_row(session, 999.0, url=MI_INDEX_URL if venue == "TWSE" else DAILY_QUOTES_URL),
                            "symbol": sym.rsplit(".", 1)[0],
                            "exchange": venue,
                        }
                    ],
                    source_id=f"collector-tw-{'twse' if venue == 'TWSE' else 'tpex'}-price-history",
                ),
                ingest_run_id=f"collector-{sym}",
                observed_at="2026-06-23T07:00:00Z",
            )
        order_store.append_normalized_records(
            _collector_records(
                tmp_path,
                [{**_row("2026-06-21", 888.0, url=DAILY_QUOTES_URL), "symbol": "8299", "exchange": "TPEX"}],
                source_id="collector-tw-tpex-price-history",
            ),
            ingest_run_id="collector-8299",
            observed_at="2026-06-21T07:00:00Z",
        )
        order_store.append_normalized_records(
            bound_records,
            ingest_run_id=f"official-bound-{'-'.join(venues)}",
            observed_at="2026-06-24T01:00:00Z",
        )
        reloaded = LatestMarketSnapshotStore(order_store.path)
        for sym in monitored_tpex:
            snap = reloaded.get(sym)
            assert snap.closes[-1] == 118.5
            assert not snap.lineage.get("collector_close")
            comp = snap.to_public_dict()["close_reconciliation"]
            assert comp["compared"] == 1 and comp["agreed"] == 0 and comp["mismatched"] == 1
            mismatch = comp["mismatches"][0]
            assert mismatch["trade_date"] == session
            assert mismatch["kept"] == "official"
            assert mismatch["reason_code"] == "collector_close_mismatch"
            assert (mismatch["collector_close"], mismatch["official_close"]) == (999.0, 118.5)
        # Older prior-session 8299.TPEX row was never rewritten as 2026-06-23.
        older_snap = reloaded.get(older_monitored)
        assert older_snap.closes[-1] == 888.0
        assert any(e.get("trade_date") == "2026-06-21" for e in (older_snap.lineage.get("collector_close") or []))


def test_non_cash_profile_does_not_read_monitored_cash_snapshots_or_bind_cash_symbols(tmp_path: Path):
    """Unrelated non-cash profiles (e.g. TAIFEX SSF) never invoke cash SnapshotUniverse binding."""
    snap_path = tmp_path / "latest_market_snapshots.jsonl"
    snap_path.write_text("", encoding="utf-8")
    image_id = "sha256:" + "c" * 64
    initial_state = {
        "image_id": image_id,
        "compose_image_id": image_id,
        "container_env": [
            "PANTHEON_EXTERNAL_EGRESS=deny",
            "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
            "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS=2330.TWSE",
        ],
        "monitored_snapshot_path": str(snap_path),
    }
    bin_dir, state_file, _events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)
    patched_script = _deploy_script_real_preflight_without_readback(tmp_path)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["SOURCE_INGEST_BOUNDED_CONNECTOR_ID"] = "tw-taifex-futures-options-chip"
    test_env["SOURCE_INGEST_BOUNDED_DATASET"] = "taifex_ssf_contracts"
    test_env["SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"] = "2330.TWSE"
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    test_env["PYTHONPATH"] = str(ROOT)
    # After the pinned governed calendar was fetched; catch-up connectors refuse an unattested day.
    test_env["PANTHEON_REFRESH_PREFLIGHT_NOW"] = "2026-11-12T23:30:00Z"

    proc = subprocess.run(
        ["bash", str(patched_script), "--refresh-only", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert int(state.get("monitored_close_exec_count") or 0) == 0
    schedules = state.get("active_universe_schedules") or []
    assert len(schedules) == 1
    assert schedules[0]["rules"][0]["connector_id"] == "tw-taifex-futures-options-chip"
    assert schedules[0]["rules"][0]["dataset"] == "taifex_ssf_contracts"


@pytest.mark.parametrize("calendar_mode", ["missing", "corrupt_checksum"])
def test_ordinary_official_refresh_caller_binds_pending_symbols_on_unusable_calendar_evidence(
    tmp_path: Path, monkeypatch, calendar_mode: str
):
    """Real ordinary caller preserves governed session + pending TPEx binding during calendar recovery."""
    from services.source_ingestion.active_universe import build_active_universe_job_fanout
    from services.source_ingestion.connectors.taiwan_official import (
        TaiwanOfficialMarketDatasetAdapter,
        governed_taiwan_calendar_evidence,
    )
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.requirement_state import LatestMarketSnapshotStore
    from services.source_ingestion.snapshot_universe import STATE_SCHEMA_VERSION
    from services.source_ingestion.tests.test_taiwan_official_connectors import _two_venue_cash_request
    from services.source_ingestion.tests.test_tw_close_reconcile import DAILY_QUOTES_URL, _collector_records, _row

    session = "2026-06-23"
    active_paper = ("2330.TWSE", "2317.TWSE", "0050.TWSE")
    monitored_tpex = ("4563.TPEX", "6488.TPEX", "8069.TPEX")
    older_monitored = "8299.TPEX"

    snap_path = tmp_path / "latest_market_snapshots.jsonl"
    store = LatestMarketSnapshotStore(snap_path)
    monkeypatch.setenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", ",".join(active_paper))
    monkeypatch.delenv("SOURCE_INGEST_TW_HISTORY_SYMBOLS", raising=False)

    def forbidden_fetch(*args, **kwargs):
        raise AssertionError("live provider fetch must never be called in offline calendar-recovery control")

    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_payload", forbidden_fetch)
    monkeypatch.setattr(TaiwanOfficialMarketDatasetAdapter, "fetch_price_history_records", forbidden_fetch)

    initial_official = execute_provider_owned_adapter(
        connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
        fetch={
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": _two_venue_cash_request(("TWSE", "TPEx"), tpex_codes=("3105",), max_records=100),
            "max_records": 100,
        },
        trace_id=f"seed-active-{calendar_mode}",
    )
    store.append_normalized_records(initial_official, ingest_run_id="official-active", observed_at="2026-06-23T11:00:00Z")
    for sym in monitored_tpex:
        code = sym.rsplit(".", 1)[0]
        store.append_normalized_records(
            _collector_records(
                tmp_path,
                [{**_row(session, 999.0, url=DAILY_QUOTES_URL), "symbol": code, "exchange": "TPEX"}],
                source_id="collector-tw-tpex-price-history",
            ),
            ingest_run_id=f"collector-{code}",
            observed_at="2026-06-23T07:00:00Z",
        )
    store.append_normalized_records(
        _collector_records(
            tmp_path,
            [{**_row("2026-06-21", 888.0, url=DAILY_QUOTES_URL), "symbol": "8299", "exchange": "TPEX"}],
            source_id="collector-tw-tpex-price-history",
        ),
        ingest_run_id="collector-8299",
        observed_at="2026-06-21T07:00:00Z",
    )

    universe_path = snap_path.with_name(snap_path.name + ".universe.json")
    universe_payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "updated_at": "2026-06-23T07:05:00Z",
        "members": {
            "2330": {"symbol": "2330.TWSE", "last_requested_date": session, "origin": "static"},
            "2317": {"symbol": "2317.TWSE", "last_requested_date": session, "origin": "static"},
            "0050": {"symbol": "0050.TWSE", "last_requested_date": session, "origin": "static"},
            "4563": {"symbol": "4563.TPEX", "last_requested_date": session, "origin": "request"},
            "6488": {"symbol": "6488.TPEX", "last_requested_date": session, "origin": "request"},
            "8069": {"symbol": "8069.TPEX", "last_requested_date": session, "origin": "request"},
            "8299": {"symbol": older_monitored, "last_requested_date": "2026-06-21", "origin": "request"},
        },
        "transitions": [],
        "transitions_total": 0,
    }
    universe_bytes = json.dumps(universe_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    universe_path.write_bytes(universe_bytes)
    universe_mtime_before = universe_path.stat().st_mtime_ns

    valid_cal = {
        **governed_taiwan_calendar_evidence(venue="TWSE", trade_date=session),
        "fetched_at": "2026-06-01T00:00:00Z",
    }
    latest_snapshots = {}
    for sym in active_paper:
        pub = store.get(sym).to_public_dict()
        if sym == active_paper[0]:
            if calendar_mode == "missing":
                pub.pop("calendar_evidence", None)
                if isinstance(pub.get("lineage"), dict):
                    pub["lineage"].pop("calendar_evidence", None)
            else:
                pub["calendar_evidence"] = {**valid_cal, "checksum": "0" * 64}
        else:
            pub["calendar_evidence"] = valid_cal
        latest_snapshots[sym] = pub

    image_id = "sha256:" + "d" * 64
    initial_state = {
        "image_id": image_id,
        "compose_image_id": image_id,
        "container_env": [
            "PANTHEON_EXTERNAL_EGRESS=deny",
            "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
            "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS=" + ",".join(active_paper),
        ],
        "latest_snapshots": latest_snapshots,
        "monitored_snapshot_path": str(snap_path),
        "runtime_manager_output": ",".join(active_paper),
    }
    bin_dir, state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)
    patched_script = _deploy_script_real_preflight_without_readback(tmp_path)

    test_env = dict(os.environ)
    test_env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    test_env["SOURCE_INGEST_API_URL"] = f"http://127.0.0.1:{port}"
    test_env["SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS"] = "30"
    test_env["SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"] = ",".join(active_paper)
    test_env["PANTHEON_REMOTE_DIR"] = str(ROOT)
    test_env["PYTHONPATH"] = str(ROOT)
    test_env["PANTHEON_REFRESH_PREFLIGHT_NOW"] = "2026-06-23T23:30:00Z"

    preflight_out = tmp_path / f"preflight_only_{calendar_mode}.json"
    pre_proc = subprocess.run(
        ["bash", str(patched_script), "--refresh-only", "--preflight-only", "--output", str(preflight_out)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert pre_proc.returncode == 0, f"stderr:\n{pre_proc.stderr}\nstdout:\n{pre_proc.stdout}"
    pre_json = json.loads(preflight_out.read_text(encoding="utf-8"))
    assert (pre_json["status"], pre_json["reason"], pre_json["session_date"]) == (
        "proceed",
        "calendar_evidence_refresh_needed",
        session,
    )
    assert pre_json["pending_session_symbols"] == list(monitored_tpex)

    proc = subprocess.run(
        ["bash", str(patched_script), "--refresh-only", "--output", str(output_file)],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    # Calendar validation still ran and triggered calendar-evidence recovery.
    assert "refresh needed: existing snapshot calendar evidence unusable" in proc.stderr

    # Read-only SnapshotUniverse inspection preserved.
    assert universe_path.read_bytes() == universe_bytes
    assert universe_path.stat().st_mtime_ns == universe_mtime_before

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state.get("monitored_close_exec_count") == 2
    schedules = state.get("active_universe_schedules") or []
    assert len(schedules) == 1
    captured_schedule = schedules[0]
    assert captured_schedule["run_date"] == session
    assert captured_schedule["enqueue"] is True
    assert captured_schedule["default_max_symbols_per_job"] == 100
    assert [m["symbol"] for m in captured_schedule["members"]] == list(monitored_tpex)
    assert older_monitored not in [m["symbol"] for m in captured_schedule["members"]]
    assert captured_schedule["rules"][0]["connector_id"] == "tw-twse-tpex-official-market"
    assert captured_schedule["rules"][0]["dataset"] == "tw_price_daily"
    assert not state.get("configured_connectors")
    assert "written_desired_state" not in state

    # Active Paper priority set stays strictly unwidened.
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    bounded_up = next(e for e in events if e.get("event") == "posture_apply")
    assert bounded_up["env"]["PANTHEON_EXTERNAL_EGRESS"] == "allowlist"
    assert not any(e.get("event") == "compose_up" for e in events), "source-ingest must not be recreated"
    assert bounded_up["env"]["SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS"] == ",".join(active_paper)

    # Real captured schedule binds all 3 monitored pending TPEx rows across both venue orders within cap 100.
    fanout = build_active_universe_job_fanout(
        members=captured_schedule["members"],
        rules=captured_schedule["rules"],
        run_date=captured_schedule["run_date"],
        default_max_symbols_per_job=captured_schedule["default_max_symbols_per_job"],
    )
    assert len(fanout["jobs"]) == 1
    captured_job_parameters = fanout["jobs"][0]
    assert captured_job_parameters["symbols"] == list(monitored_tpex)
    assert captured_job_parameters["run_date"] == session

    for venues in (("TWSE", "TPEx"), ("TPEx", "TWSE")):
        fetch_cfg = {
            "adapter": "TaiwanOfficialMarketDatasetAdapter",
            "adapter_config": {"max_records": 100},
            "request": _two_venue_cash_request(
                venues,
                tpex_codes=(*map(str, range(4001, 4105)), "4563", "6488", "8069"),
                max_records=100,
            ),
            "max_records": 100,
        }
        unbound = execute_provider_owned_adapter(
            connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
            fetch=fetch_cfg,
            job_parameters=None,
            trace_id=f"cal-recovery-unbound-{calendar_mode}-{'-'.join(venues)}",
        )
        assert len(unbound) == 100
        assert set(monitored_tpex).isdisjoint({r.metadata["symbol_canonical"] for r in unbound})

        bound = execute_provider_owned_adapter(
            connector=TaiwanOfficialMarketDatasetAdapter(max_records=100).connector(),
            fetch=fetch_cfg,
            job_parameters=captured_job_parameters,
            trace_id=f"cal-recovery-bound-{calendar_mode}-{'-'.join(venues)}",
        )
        assert len(bound) == 100
        assert set(monitored_tpex) <= {r.metadata["symbol_canonical"] for r in bound}
        for sym in active_paper:
            dates = [r.metadata["normalized_row"]["date"] for r in bound if r.metadata["symbol_canonical"] == sym]
            assert len(dates) == 32 and dates[-1] == session


# --- TW-REFRESH-FINMIND-KBAR-1M-ENABLE-20261209 -------------------------------------------------
def _kbar_deploy_script() -> str:
    return (ROOT / "scripts/deploy_nonprod_vm.sh").read_text(encoding="utf-8")


def test_kbar_1m_profile_maps_dataset_and_exact_finmind_host():
    script = _kbar_deploy_script()
    assert 'elif sys.argv[2] == "tw-finmind-kbar-1m":\n    required = {"api.finmindtrade.com"}' in script
    assert 'dataset != "tw_price_1m"' in script
    assert 'default_allowed_hosts="api.finmindtrade.com"\n    default_bounded_dataset="tw_price_1m"' in script
    # the dataset/connector pair is the registered owner definition, not a new one
    from services.source_ingestion.active_universe import INTRADAY_MINUTE_CONNECTOR_ID, INTRADAY_MINUTE_DATASET
    assert (INTRADAY_MINUTE_CONNECTOR_ID, INTRADAY_MINUTE_DATASET) == ("tw-finmind-kbar-1m", "tw_price_1m")


def test_kbar_1m_is_non_blocking_in_every_failure_exit_and_reuses_owner_path():
    script = _kbar_deploy_script()
    nb = "tw-taifex-futures-options-chip|tw-finmind-broker-daily-report|tw-finmind-kbar-1m)$"
    assert script.count(nb) >= 6
    # missing token: skipped, stack untouched
    assert "tw-finmind-kbar-1m|tw-finmind-monthly-revenue" in script and "tw-finmind-valuation)$ && -z" in script
    body = script[script.index("run_finmind_kbar_1m_session() {"):script.index("# Records the call id of this invocation")]
    body += (ROOT / "scripts/finmind_kbar_1m_run.py").read_text(encoding="utf-8")
    for needle in (
        "FinMindTaiwanKBarAdapter()",
        "/api/source-ingest/connectors",
        "/api/source-ingest/active-universe/schedule",
        "/api/source-ingest/run-scheduled",
        '"exclusive_connector_ids": [cid]',
        "INTRADAY_MINUTE_MAX_SYMBOLS_PER_SESSION",
        "provider_402_quota_stop",
    ):
        assert needle in body, needle
    # no new schedules, daemons, tables or writers
    for forbidden in ("crontab", "systemctl", "CREATE TABLE", "nohup", "tw_price_daily"):
        assert forbidden not in body
    assert "write_bounded_refresh_outcome" not in body  # receipt only; outcome written by the entrypoint


def test_kbar_1m_runs_inside_bounded_runtime_before_generic_prepare_and_never_reaches_daily_readback():
    script = _kbar_deploy_script()
    entry = script[script.index("execute_bounded_source_refresh_entrypoint() {"):]
    runtime = entry.index('manage_source_ingest_refresh_runtime "${steady_env}" "bounded"')
    hook = entry.index('if [[ "${SOURCE_INGEST_BOUNDED_CONNECTOR_ID}" == "tw-finmind-kbar-1m" ]]; then')
    prepare = entry.index("  recover_bounded_source_refresh_dlq")
    assert runtime < hook < prepare
    assert "restore_bounded_source_refresh 0" in entry[hook:prepare]
    assert "check_finmind_kbar_1m_preflight" in entry[:runtime]


@pytest.mark.parametrize(
    ("now", "status", "reason"),
    [
        ("2026-12-09T07:49:00Z", "skipped", "not_yet_published_before_1550_taipei"),  # 15:49 Taipei (Wed)
        ("2026-12-09T07:50:00Z", "proceed", None),  # 15:50 Taipei
        ("2026-12-09T12:30:00Z", "proceed", None),  # 20:30 Taipei
        ("2026-12-12T08:00:00Z", "skipped", "weekend"),  # Saturday
        ("2026-12-09T11:05:00Z", "skipped", "broker_window_imminent"),  # 25 min before 11:30Z
        ("2026-12-09T11:04:00Z", "proceed", None),
        ("2026-12-09T13:10:00Z", "skipped", "broker_window_imminent"),
        ("2026-12-09T11:30:00Z", "proceed", None),  # window itself is dispatched separately
        ("2028-01-05T08:00:00Z", "skipped", "calendar_unavailable"),  # no governed calendar evidence
    ],
)
def test_kbar_1m_post_close_gate_is_1550_taipei(now, status, reason):
    import json as _json
    import subprocess as _sp
    import sys as _sys

    script = _kbar_deploy_script()
    code = (ROOT / "scripts/finmind_kbar_1m_preflight.py").read_text(encoding="utf-8")
    proc = _sp.run(
        [_sys.executable, "-c", code], capture_output=True, text=True, cwd=str(ROOT),
        env={**os.environ, "PYTHONPATH": str(ROOT), "PANTHEON_REFRESH_PREFLIGHT_NOW": now},
    )
    assert proc.returncode == 0, proc.stderr
    out = _json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["status"] == status and out["connector_id"] == "tw-finmind-kbar-1m" and out["dataset"] == "tw_price_1m"
    if reason:
        assert out["reason"] == reason


def _run_kbar_py_against_runtime(code, client, token, symbols="2330,2317", run_scheduled=None, session_date="2026-12-09"):
    """Executes KBAR_RUN_PY verbatim; HTTP is routed into the real SourceIngestionRuntime app.

    Only /run-scheduled is stubbed (it would call the live FinMind provider); every connector,
    lifecycle, schedule and active-universe call hits the real runtime and its real auth fences.
    """
    import contextlib as _cl
    import io as _io
    import json as _json
    import urllib.error as _ue
    from unittest import mock as _mock

    class _Resp:
        def __init__(self, raw):
            self._raw = raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._raw

    def fake_urlopen(req, timeout=None):
        path = req.full_url.split("://", 1)[1].split("/", 1)[1]
        path = "/" + path
        if path == "/api/source-ingest/run-scheduled" and run_scheduled is not None:
            return _Resp(_json.dumps(run_scheduled).encode())
        resp = client.request(req.get_method(), path, content=req.data, headers=dict(req.header_items()))
        if resp.status_code >= 400:
            raise _ue.HTTPError(req.full_url, resp.status_code, "err", {}, _io.BytesIO(resp.content))
        return _Resp(resp.content)

    env = {"SOURCE_INGEST_API_URL": "http://runtime.test", "SOURCE_INGEST_CONTROLLER_TOKEN": token,
           "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS": symbols, "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS": "5",
           "KBAR_SESSION_DATE": session_date}
    out = _io.StringIO()
    with _mock.patch.dict(os.environ, env), _mock.patch("urllib.request.urlopen", fake_urlopen), _cl.redirect_stdout(out):
        with pytest.raises(SystemExit) as ei:
            exec(compile(code, "KBAR_RUN_PY", "exec"), {"__name__": "__kbar__"})
        assert ei.value.code == 0
    return _json.loads(out.getvalue().strip().splitlines()[-1])


def test_kbar_1m_run_py_real_runtime_day1_steady_reconcile_day2(tmp_path, monkeypatch):
    import importlib
    import sys as _sys
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", "source-test-secret")
    monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
    monkeypatch.delitem(_sys.modules, "services.source_ingestion.main", raising=False)
    module = importlib.reload(importlib.import_module("services.source_ingestion.main"))
    client = TestClient(module.app)
    runtime = module.runtime
    token = runtime.controller_token
    auth = {"Authorization": f"Bearer {token}"}
    script = _kbar_deploy_script()
    code = (ROOT / "scripts/finmind_kbar_1m_run.py").read_text(encoding="utf-8")
    cid = "tw-finmind-kbar-1m"
    ran_ok = {"ran": [{"connector_id": cid, "status": "completed"}], "failed": []}

    day1 = _run_kbar_py_against_runtime(code, client, token, run_scheduled=ran_ok)
    assert day1["status"] == "completed", day1
    got = client.get(f"/api/source-ingest/connectors/{cid}").json()["connector"]
    assert got["status"] == "enabled"
    # the bounded run must not leave the 86400s connector schedule enabled on exit
    assert client.get(f"/api/source-ingest/connectors/{cid}/schedule").json()["schedule"]["enabled"] is False

    # steady authoritative reconcile retires the controller-owned connector (not in desired state)
    runtime._retire_removed_requirement_bindings(current_bindings={})
    got = client.get(f"/api/source-ingest/connectors/{cid}").json()["connector"]
    assert got["status"] == "disabled"
    assert got["metadata"]["persona_source_reconciliation"]["retired_by_authoritative_snapshot"] is True
    sched = client.get(f"/api/source-ingest/connectors/{cid}/schedule")
    assert sched.status_code == 404 or sched.json()["schedule"]["enabled"] is False

    day2 = _run_kbar_py_against_runtime(code, client, token, run_scheduled=ran_ok)
    assert day2["status"] == "completed", day2
    assert client.get(f"/api/source-ingest/connectors/{cid}").json()["connector"]["status"] == "enabled"

    # run-scheduled ran nothing (e.g. cooling) must not look refreshed
    day3 = _run_kbar_py_against_runtime(code, client, token, run_scheduled={"ran": [], "failed": []})
    assert day3["status"] == "skipped" and day3["reason"] != "refreshed"

    # explicit operator stop is respected
    client.put(f"/api/source-ingest/connectors/{cid}/lifecycle", headers=auth,
               json={"status": "disabled", "reason": "operator", "actor_id": "op"})
    runtime._retire_removed_requirement_bindings(current_bindings={})
    stored = runtime.connector_store.get_config(cid)
    meta = dict(stored.connector.metadata)
    meta["operator_stop"] = True
    from services.source_ingestion.runtime import SourceConnector
    payload = stored.connector.to_dict()
    payload["metadata"] = meta
    runtime.connector_store.upsert_config(SourceConnector.from_dict(payload), stored.fetch)
    day4 = _run_kbar_py_against_runtime(code, client, token, run_scheduled=ran_ok)
    assert day4["status"] == "skipped" and day4["reason"] == "operator_stopped"


def test_kbar_1m_workflow_fallback_preserves_real_exit_code():
    wf = (ROOT / ".github/workflows/dev-tw-market-refresh.yml").read_text(encoding="utf-8")
    line = next(l for l in wf.splitlines() if "--dataset tw_price_1m --output" in l)
    assert "|| exit 0" not in line


def test_kbar_1m_review_items_session_date_skip_reason_and_receipt_detail():
    script = _kbar_deploy_script()
    # session_date from preflight is passed through instead of recomputing datetime.now()
    assert 'KBAR_SESSION_DATE="${KBAR_SESSION_DATE:-}"' in script
    run_py = (ROOT / "scripts/finmind_kbar_1m_run.py").read_text(encoding="utf-8")
    assert "datetime.now" not in run_py
    assert 'done("failed", "session_date_missing"' in run_py
    # error strings and intraday reason come before the (truncated) JSON dump
    assert 'errors + " | "' in run_py and 'ireason + " | "' in run_py


def test_kbar_1m_run_py_receipt_detail_surfaces_error_before_truncation(tmp_path):
    from services.source_ingestion.active_universe import INTRADAY_MINUTE_CONNECTOR_ID as cid  # noqa: F401
    script = _kbar_deploy_script()
    code = (ROOT / "scripts/finmind_kbar_1m_run.py").read_text(encoding="utf-8")
    assert code.index('errors = "; ".join') < code.index("detail=detail[:300]")


def test_kbar_1m_run_py_truncates_frontier_error_detail_to_300_chars(tmp_path, monkeypatch):
    import importlib
    import sys as _sys
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PANTHEON_RUNTIME_JWT_SECRET", "source-test-secret")
    monkeypatch.setenv("SEARCH_INGEST_NOTIFY_URL", "")
    monkeypatch.delitem(_sys.modules, "services.source_ingestion.main", raising=False)
    module = importlib.reload(importlib.import_module("services.source_ingestion.main"))
    client = TestClient(module.app)
    script = _kbar_deploy_script()
    code = (ROOT / "scripts/finmind_kbar_1m_run.py").read_text(encoding="utf-8")
    cid = "tw-finmind-kbar-1m"
    long_error = "frontier_boom " + "x" * 600
    failed = {"ran": [], "failed": [{"connector_id": cid, "error": long_error}]}
    out = _run_kbar_py_against_runtime(code, client, module.runtime.controller_token, run_scheduled=failed)
    assert out["status"] == "failed" and out["reason"] == "kbar_run_failed"
    assert len(out["detail"]) == 300 and out["detail"].startswith("frontier_boom ")
    # schedule is still disabled on a failed run
    assert client.get(f"/api/source-ingest/connectors/{cid}/schedule").json()["schedule"]["enabled"] is False


def test_calendar_coverage_notice_names_last_date_and_never_fails(tmp_path, capsys):
    from datetime import date
    from scripts import tw_refresh_outcome_summary as summary

    assert summary.calendar_coverage_notice(date(2027, 1, 1)) is None  # 364 days left
    assert summary.calendar_coverage_notice(date(2027, 11, 16)) is None  # exactly 45 days
    notice = summary.calendar_coverage_notice(date(2027, 11, 17))
    assert notice and notice.startswith("::notice::") and "2027-12-31" in notice
    before = summary.main(["--outcomes-dir", str(tmp_path)], run_date=date(2027, 1, 1))
    out_before = capsys.readouterr().out
    after = summary.main(["--outcomes-dir", str(tmp_path)], run_date=date(2027, 12, 1))
    out_after = capsys.readouterr().out
    assert before == after  # the notice never changes the run result
    assert "Governed TWSE calendar coverage" not in out_before
    assert out_after.count("Governed TWSE calendar coverage ends 2027-12-31") == 1


# --- FINMIND-GATE-PENDING-PAGE-20261226 --------------------------------------------------------
def _finmind_gate_fresh_readback(cid: str, ds: str, session_date: str, period_end: str, *, backlog: dict[str, int] | None = None) -> dict[str, Any]:
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES

    prof = TW_CHIP_REFRESH_PROFILES[cid]
    obs = f"{session_date}T19:00:00Z"
    payload: dict[str, Any] = {
        "connectors": [
            {
                "connector_id": cid,
                "freshness": {
                    "last_success_at": obs,
                    "latest_receipt": {"ingest_run_id": "ingest-fresh-1", "finished_at": obs},
                },
                "latest_source_record": {
                    "source_id": f"finmind:{ds}:TWSE:2330:abc123",
                    "status": "normalized",
                    "metadata": {
                        "dataset": ds,
                        "schema_hash": prof["schema_hash"],
                        "venue": "TWSE",
                        "date": period_end,
                        "as_of_date": session_date,
                    },
                    "provenance": {
                        "dataset": ds,
                        "schema_hash": prof["schema_hash"],
                        "source_ingest_run_id": "ingest-fresh-1",
                    },
                },
            }
        ]
    }
    if backlog is not None:
        payload["frontier_backlog_by_connector"] = backlog
    return payload


@pytest.mark.parametrize(
    ("cid", "ds", "period_end"),
    [
        ("tw-finmind-monthly-revenue", "tw_monthly_revenue", "2026-11-30"),
        ("tw-finmind-quarterly-statements", "tw_financial_statement", "2026-09-30"),
    ],
)
def test_finmind_gate_preflight_does_not_mask_due_pending_page_as_already_fresh(
    cid: str, ds: str, period_end: str
) -> None:
    now_dt = datetime.fromisoformat("2026-12-23T12:00:00+00:00")  # Wed 20:00 Taipei
    due_item = {
        "frontier_id": "fr-9ca2b2173",
        "connector_id": cid,
        "status": "queued",
        "attempts": 0,
        "available_at": "2026-12-23T10:30:00Z",
        "last_error": None,
        "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-23", "symbols": ["2330.TW"]},
    }
    # Fresh + due queued page -> proceed (never masked as already_fresh) using filtered /frontier?status=...
    seen_due_paths: list[str] = []
    proceed = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=_finmind_gate_fresh_readback(cid, ds, "2026-12-23", period_end, backlog={cid: 1}),
        frontier={"frontier": [due_item]},
        seen_paths=seen_due_paths,
    )
    assert (proceed["status"], proceed["reason"]) == ("proceed", "pending_frontier_page"), proceed
    assert proceed["pending_frontier_ids"] == ["fr-9ca2b2173"]
    assert [p for p in seen_due_paths if p.startswith("/api/source-ingest/frontier")] == [
        "/api/source-ingest/frontier?status=queued",
        "/api/source-ingest/frontier?status=retry",
        "/api/source-ingest/frontier?status=running",
    ]

    # Fresh + no backlog -> noop/already_fresh without calling /frontier.
    seen_paths: list[str] = []
    noop = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=_finmind_gate_fresh_readback(cid, ds, "2026-12-23", period_end, backlog={}),
        seen_paths=seen_paths,
    )
    assert (noop["status"], noop["reason"]) == ("noop", "already_fresh"), noop
    assert not any(p.startswith("/api/source-ingest/frontier") for p in seen_paths)

    # Market closed (weekend & holiday) with due pending page -> skipped.
    weekend = _run_preflight_script(
        False,
        datetime.fromisoformat("2026-12-26T12:00:00+00:00"),
        None,
        profile=(cid, ds),
        readback=_finmind_gate_fresh_readback(cid, ds, "2026-12-23", period_end, backlog={cid: 1}),
        frontier={"frontier": [due_item]},
    )
    assert (weekend["status"], weekend["reason"]) == ("skipped", "weekend"), weekend

    holiday_day = "2026-12-25"  # Friday, TWSE holiday in governed 2026 schedule
    holiday = _run_preflight_script(
        False,
        datetime.fromisoformat(f"{holiday_day}T12:00:00+00:00"),
        _preflight_snapshot("2026-12-24", calendar_day=holiday_day),
        profile=(cid, ds),
        readback=_finmind_gate_fresh_readback(cid, ds, "2026-12-24", period_end, backlog={cid: 1}),
        frontier={"frontier": [due_item]},
    )
    assert (holiday["status"], holiday["reason"]) == ("skipped", "holiday"), holiday


def test_finmind_gate_preflight_handles_future_failed_retry_running_and_contradiction() -> None:
    cid, ds, period_end = "tw-finmind-monthly-revenue", "tw_monthly_revenue", "2026-11-30"
    now_dt = datetime.fromisoformat("2026-12-23T12:00:00+00:00")
    rb_backlog = _finmind_gate_fresh_readback(cid, ds, "2026-12-23", period_end, backlog={cid: 1})

    # Future available_at (unattempted, no error) -> noop with deferred_future_frontier_ids.
    future_avail = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=rb_backlog,
        frontier={
            "frontier": [
                {
                    "frontier_id": "fr-future-time",
                    "connector_id": cid,
                    "status": "queued",
                    "attempts": 0,
                    "available_at": "2026-12-24T12:00:00Z",
                    "last_error": None,
                    "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-23"},
                }
            ]
        },
    )
    assert (future_avail["status"], future_avail["reason"]) == ("noop", "already_fresh")
    assert future_avail["deferred_future_frontier_ids"] == ["fr-future-time"]

    # Future run_date (unattempted, no error) -> noop with deferred_future_frontier_ids.
    future_rd = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=rb_backlog,
        frontier={
            "frontier": [
                {
                    "frontier_id": "fr-future-rd",
                    "connector_id": cid,
                    "status": "queued",
                    "attempts": 0,
                    "available_at": "2026-12-23T10:00:00Z",
                    "last_error": None,
                    "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-24"},
                }
            ]
        },
    )
    assert (future_rd["status"], future_rd["reason"]) == ("noop", "already_fresh")
    assert future_rd["deferred_future_frontier_ids"] == ["fr-future-rd"]

    # Retry in backoff (available_at > now) -> fails closed.
    retry_backoff = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=rb_backlog,
        frontier={
            "frontier": [
                {
                    "frontier_id": "fr-retry-later",
                    "connector_id": cid,
                    "status": "retry",
                    "attempts": 1,
                    "available_at": "2026-12-23T13:00:00Z",
                    "last_error": "boom",
                    "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-23"},
                }
            ]
        },
    )
    assert (retry_backoff["status"], retry_backoff["reason"]) == ("error", "unresolved_frontier_not_runnable")

    # Due retry (available_at <= now) -> proceeds.
    retry_due = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=rb_backlog,
        frontier={
            "frontier": [
                {
                    "frontier_id": "fr-retry-due",
                    "connector_id": cid,
                    "status": "retry",
                    "attempts": 1,
                    "available_at": "2026-12-23T11:00:00Z",
                    "last_error": "boom",
                    "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-23"},
                }
            ]
        },
    )
    assert (retry_due["status"], retry_due["reason"]) == ("proceed", "pending_frontier_page")
    assert retry_due["pending_frontier_ids"] == ["fr-retry-due"]

    # Running item -> fails closed.
    running = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=rb_backlog,
        frontier={
            "frontier": [
                {
                    "frontier_id": "fr-running",
                    "connector_id": cid,
                    "status": "running",
                    "attempts": 1,
                    "available_at": "2026-12-23T10:00:00Z",
                    "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-23"},
                }
            ]
        },
    )
    assert (running["status"], running["reason"]) == ("error", "unresolved_frontier_not_runnable")

    # Due queued item coexisting with a running item -> running is never masked; fails closed.
    mixed_running = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=_finmind_gate_fresh_readback(cid, ds, "2026-12-23", period_end, backlog={cid: 2}),
        frontier={
            "frontier": [
                {
                    "frontier_id": "fr-queued-due",
                    "connector_id": cid,
                    "status": "queued",
                    "attempts": 0,
                    "available_at": "2026-12-23T10:00:00Z",
                    "last_error": None,
                    "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-23"},
                },
                {
                    "frontier_id": "fr-running-too",
                    "connector_id": cid,
                    "status": "running",
                    "attempts": 1,
                    "available_at": "2026-12-23T10:00:00Z",
                    "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-23"},
                },
            ]
        },
    )
    assert (mixed_running["status"], mixed_running["reason"]) == ("error", "unresolved_frontier_not_runnable")
    assert mixed_running["unresolved_frontier_ids"] == ["fr-running-too"]

    # Frontier lookup HTTP 503 -> fails closed.
    lookup_err = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=rb_backlog,
        frontier_http_status=503,
    )
    assert (lookup_err["status"], lookup_err["reason"]) == ("error", "frontier_lookup_failed")

    # Readback contradiction (backlog=1, empty /frontier) -> fails closed.
    contradict = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=rb_backlog,
        frontier={"frontier": []},
    )
    assert (contradict["status"], contradict["reason"]) == ("error", "unresolved_frontier_not_runnable")

    # Failed item (backlog=0) -> not treated as runnable, noop/already_fresh.
    failed_only = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(cid, ds),
        readback=_finmind_gate_fresh_readback(cid, ds, "2026-12-23", period_end, backlog={}),
        frontier={
            "frontier": [
                {
                    "frontier_id": "fr-failed",
                    "connector_id": cid,
                    "status": "failed",
                    "attempts": 2,
                    "last_error": "hard failure",
                    "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": "2026-12-23"},
                }
            ]
        },
    )
    assert (failed_only["status"], failed_only["reason"]) == ("noop", "already_fresh")


def test_finmind_gate_preflight_coexisting_connector_backlog_isolated() -> None:
    now_dt = datetime.fromisoformat("2026-12-23T12:00:00+00:00")
    q_cid, q_ds = "tw-finmind-quarterly-statements", "tw_financial_statement"
    m_cid, m_ds = "tw-finmind-monthly-revenue", "tw_monthly_revenue"
    v_cid, v_ds = "tw-finmind-valuation", "tw_valuation_bwibbu"

    # Backlog on quarterly does not trigger monthly or valuation.
    m_res = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(m_cid, m_ds),
        readback=_finmind_gate_fresh_readback(m_cid, m_ds, "2026-12-23", "2026-11-30", backlog={q_cid: 1}),
    )
    assert (m_res["status"], m_res["reason"]) == ("noop", "already_fresh")

    v_res = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(v_cid, v_ds),
        readback=_finmind_gate_fresh_readback(v_cid, v_ds, "2026-12-23", "2026-12-23", backlog={q_cid: 1, m_cid: 1}),
    )
    assert (v_res["status"], v_res["reason"]) == ("noop", "already_fresh")

    q_res = _run_preflight_script(
        False,
        now_dt,
        None,
        profile=(q_cid, q_ds),
        readback=_finmind_gate_fresh_readback(q_cid, q_ds, "2026-12-23", "2026-09-30", backlog={m_cid: 1}),
    )
    assert (q_res["status"], q_res["reason"]) == ("noop", "already_fresh")


@pytest.mark.parametrize(
    ("existing_status", "existing_run_date", "avail_at", "expect_rc", "expect_deferred"),
    [
        ("queued", "2026-12-23", "2026-12-23T10:00:00Z", 0, False),
        ("queued", "2026-12-22", "2026-12-22T10:00:00Z", 0, True),
        ("retry", "2026-12-23", "2026-12-23T13:00:00Z", 1, None),
        ("running", "2026-12-23", "2026-12-23T10:00:00Z", 1, None),
        ("queued", "2026-12-24", "2026-12-23T10:00:00Z", 1, None),
        ("queued", "", "2026-12-23T10:00:00Z", 1, None),
    ],
)
def test_finmind_prepare_handles_pending_frontier_exists_safely(
    tmp_path: Path,
    existing_status: str,
    existing_run_date: str,
    avail_at: str,
    expect_rc: int,
    expect_deferred: bool | None,
) -> None:
    import http.server

    script = _deploy_script_text()
    body = script.split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]
    cid, ds = "tw-finmind-monthly-revenue", "tw_monthly_revenue"
    meta_file = tmp_path / "schedule_meta.json"
    now = "2026-12-23T12:00:00Z"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.endswith("/active-universe/schedule"):
                resp = {
                    "enqueue_status": "pending_frontier_exists",
                    "enqueued": [],
                    "pending_frontier": [
                        {
                            "frontier_id": "fr-existing",
                            "connector_id": cid,
                            "status": existing_status,
                            "available_at": avail_at,
                            "job_parameters": {"connector_id": cid, "dataset": ds, "run_date": existing_run_date},
                        }
                    ],
                }
            else:
                resp = {}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_PUT = do_POST

        def log_message(self, *args) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        proc = _exec_embedded_python(
            body,
            [cid, ds, "2330.TW"],
            env={
                "SOURCE_INGEST_API_URL": f"http://127.0.0.1:{server.server_port}",
                "SOURCE_INGEST_CONTROLLER_TOKEN": "t",
                "BOUNDED_PREPARE_SCHEDULE_META_PATH": str(meta_file),
                "SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT": "",
            },
            label="prepare",
            fixed_now=now,
        )
    finally:
        server.shutdown()
        server.server_close()

    if expect_rc == 0:
        assert proc.returncode == 0, proc.stderr
        # stdout must stay pure desired_state JSON.
        desired = json.loads(proc.stdout)
        assert desired["schema_version"] == "source_ingest_desired_state.v1"
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        assert meta["enqueue_status"] == "pending_frontier_exists"
        assert meta["deferred_older_session"] is expect_deferred
    else:
        assert proc.returncode != 0, f"expected failure, got stdout={proc.stdout}"


@pytest.mark.parametrize(
    ("cid", "ds"),
    [
        ("tw-finmind-monthly-revenue", "tw_monthly_revenue"),
        ("tw-finmind-quarterly-statements", "tw_financial_statement"),
    ],
)
@pytest.mark.parametrize(
    "case",
    [
        "older_session_already_fresh_backlog_zero",
        "older_session_current_not_fresh",
        "older_session_already_fresh_backlog_remaining",
        "older_session_already_fresh_prior_period",
        "older_session_already_fresh_backlog_missing",
        "older_session_preflight_missing_source_id",
        "older_session_wrong_readback_session",
        "same_session",
        "same_session_backlog_remaining",
    ],
)
def test_execute_bounded_refresh_drains_pending_page_within_single_tick_cap(
    tmp_path: Path, cid: str, ds: str, case: str
) -> None:
    from scripts import tw_refresh_outcome_summary
    from services.source_ingestion.chip_publication_schedule import expected_finmind_fundamental_period_ends
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
    from services.source_ingestion.connectors.finmind_taiwan import latest_published_broker_session
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

    assert "collecting" not in tw_refresh_outcome_summary.OK_CONNECTOR_STATUSES
    schema_hash = TW_CHIP_REFRESH_PROFILES[cid]["schema_hash"]
    now_utc = datetime.now(timezone.utc)

    def _is_sess(day):
        ev = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=day.isoformat())
        return day.weekday() < 5 and not (ev and day.isoformat() in (ev.get("holidays") or {}))

    expected_session = latest_published_broker_session(now_utc, is_session_day=_is_sess)
    current_period_ends = tuple(d.isoformat() for d in expected_finmind_fundamental_period_ends(ds, expected_session))
    period_end = current_period_ends[0]
    if case == "older_session_already_fresh_prior_period":
        probe_day = expected_session - timedelta(days=5)
        current_set = set(current_period_ends)
        while {d.isoformat() for d in expected_finmind_fundamental_period_ends(ds, probe_day)} & current_set:
            probe_day -= timedelta(days=7)
        older_day = probe_day
    else:
        older_day = expected_session - timedelta(days=1)
        # Keep the drained period end overlapping current_period_ends unless testing prior period.
        for delta in range(1, 15):
            cand = expected_session - timedelta(days=delta)
            if expected_finmind_fundamental_period_ends(ds, cand)[0].isoformat() in current_period_ends:
                older_day = cand
                break
    older_session = older_day.isoformat()
    older_period_end = expected_finmind_fundamental_period_ends(ds, older_day)[0].isoformat()
    is_older = case.startswith("older_session")
    existing_run_date = older_session if is_older else expected_session.isoformat()
    readback_as_of = (
        (older_day - timedelta(days=2)).isoformat()
        if case == "older_session_wrong_readback_session"
        else existing_run_date
    )
    readback_period_end = older_period_end if is_older else period_end
    run_id = "run-finmind-drain-single"
    finished_at = (now_utc + timedelta(minutes=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    preflight_obs = f"{expected_session.isoformat()}T10:00:00Z"

    post_backlog_map: dict[str, int] | None
    if case == "older_session_already_fresh_backlog_missing":
        post_backlog_map = None
    elif case in ("older_session_already_fresh_backlog_remaining", "same_session_backlog_remaining"):
        post_backlog_map = {cid: 1}
    else:
        post_backlog_map = {cid: 0}

    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": [
            "PANTHEON_EXTERNAL_EGRESS=deny",
            "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS=",
            "PORT=8097",
        ],
        "readback_connectors": [
            {
                "connector_id": cid,
                "freshness": {
                    "last_success_at": preflight_obs,
                    "latest_receipt": {"ingest_run_id": "ingest-fresh-pre", "finished_at": preflight_obs},
                    "source_timestamp_status": "valid",
                    "status": "fresh",
                },
                "latest_source_record": {
                    "source_id": f"finmind:{ds}:TWSE:2330:pre",
                    "status": "normalized",
                    "metadata": {
                        "dataset": ds,
                        "schema_hash": schema_hash,
                        "venue": "TWSE",
                        "date": period_end,
                        "as_of_date": expected_session.isoformat(),
                    },
                    "provenance": {
                        "dataset": ds,
                        "schema_hash": schema_hash,
                        "source_ingest_run_id": "ingest-fresh-pre",
                    },
                },
            }
        ],
        "frontier_backlog_by_connector": {cid: 1},
        "frontier": [
            {
                "frontier_id": "fr-pending-1",
                "connector_id": cid,
                "status": "queued",
                "attempts": 0,
                "available_at": f"{existing_run_date}T10:00:00Z",
                "last_error": None,
                "job_parameters": {
                    "connector_id": cid,
                    "dataset": ds,
                    "run_date": existing_run_date,
                    "symbols": ["2330.TW"],
                },
            }
        ],
        "post_run_receipts": [
            {
                "connector_id": cid,
                "frontier_id": "fr-pending-1",
                "status": "completed",
                "typed_failure": None,
                "source_timestamp": f"{readback_as_of}T10:00:00Z",
                "source_timestamp_status": "valid",
                "created_at": finished_at,
                "finished_at": finished_at,
                "ingest_run_id": run_id,
            }
        ],
        "post_run_readback_connectors": [
            {
                "connector_id": cid,
                "freshness": {
                    "last_success_at": finished_at,
                    "latest_receipt": {"ingest_run_id": run_id, "finished_at": finished_at},
                    "source_timestamp_status": "valid",
                    "status": "fresh",
                },
                "latest_source_record": {
                    "source_id": f"finmind:{ds}:TWSE:2330:drain1",
                    "status": "normalized",
                    "metadata": {
                        "dataset": ds,
                        "schema_hash": schema_hash,
                        "venue": "TWSE",
                        "date": readback_period_end,
                        "as_of_date": readback_as_of,
                    },
                    "provenance": {
                        "dataset": ds,
                        "schema_hash": schema_hash,
                        "source_ingest_run_id": run_id,
                    },
                },
            }
        ],
        "post_run_frontier_backlog_by_connector": post_backlog_map,
        # The scheduler's own tick line: the run evidence for the selected frontier.
        "container_logs": json.dumps({"tick": 1, "ran_frontier_runs": [{
            "connector_id": cid, "frontier_id": "fr-pending-1", "run_date": existing_run_date,
            "ingest_run_id": run_id}], "ran_ingest_run_ids": [run_id]}),
    }
    bin_dir, state_file, events_file, output_file, _old_port = _setup_refresh_stub_docker(
        tmp_path, initial_state, start_server=False
    )
    sched_calls = {"n": 0}

    class DrainMockHandler(_MockSourceIngestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/source-ingest/frontier":
                state = json.loads(state_file.read_text(encoding="utf-8"))
                qs = urllib.parse.parse_qs(parsed.query)
                items = list(state.get("frontier") or [])
                if "status" in qs:
                    wanted = qs["status"][0]
                    items = [it for it in items if isinstance(it, dict) and it.get("status") == wanted]
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"frontier": items}).encode("utf-8"))
                return
            if parsed.path == "/api/source-ingest/controller/readback":
                state = json.loads(state_file.read_text(encoding="utf-8"))
                post_run = bool(state.get("receipts"))
                if post_run:
                    payload = {"connectors": state.get("post_run_readback_connectors") or []}
                    if state.get("post_run_frontier_backlog_by_connector") is not None:
                        payload["frontier_backlog_by_connector"] = state["post_run_frontier_backlog_by_connector"]
                else:
                    payload = {
                        "connectors": state.get("readback_connectors") or [],
                        "frontier_backlog_by_connector": state.get("frontier_backlog_by_connector") or {},
                    }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))
                return
            super().do_GET()

        def do_POST(self):
            if self.path == "/api/source-ingest/active-universe/schedule":
                content_len = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
                sched_calls["n"] += 1
                state = json.loads(state_file.read_text(encoding="utf-8"))
                state.setdefault("active_universe_schedules", []).append(body)
                state_file.write_text(json.dumps(state), encoding="utf-8")
                payload = {
                    "enqueue_status": "pending_frontier_exists",
                    "enqueued": [],
                    "pending_frontier": [
                        {
                            "frontier_id": "fr-pending-1",
                            "connector_id": cid,
                            "status": "queued",
                            "available_at": f"{existing_run_date}T10:00:00Z",
                            "job_parameters": {
                                "connector_id": cid,
                                "dataset": ds,
                                "run_date": existing_run_date,
                                "symbols": ["2330.TW"],
                            },
                        }
                    ],
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))
                return
            super().do_POST()

    if case == "older_session_current_not_fresh":
        preflight_stub = {
            "status": "proceed",
            "reason": "closed_session_missing",
            "session_date": expected_session.isoformat(),
            "source_id": f"finmind:{ds}:TWSE:2330:pre",
        }
    elif case == "older_session_preflight_missing_source_id":
        preflight_stub = {
            "status": "proceed",
            "reason": "pending_frontier_page",
            "session_date": expected_session.isoformat(),
        }
    else:
        preflight_stub = {
            "status": "proceed",
            "reason": "pending_frontier_page",
            "session_date": expected_session.isoformat(),
            "source_id": f"finmind:{ds}:TWSE:2330:pre",
        }

    script_path = _deploy_script_with_readback(tmp_path)
    script_path.write_text(
        script_path.read_text(encoding="utf-8").replace(
            '  preflight_output=\'{"status": "proceed"}\'',
            f"  preflight_output='{json.dumps(preflight_stub)}'",
        ),
        encoding="utf-8",
    )
    server = HTTPServer(("127.0.0.1", 0), DrainMockHandler)
    server.state_file = state_file
    server.events_file = events_file
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        test_env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "SOURCE_INGEST_API_URL": f"http://127.0.0.1:{server.server_address[1]}",
            "SOURCE_INGEST_BOUNDED_CONNECTOR_ID": cid,
            "SOURCE_INGEST_BOUNDED_DATASET": ds,
            "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS": "2330.TW",
            "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS": "30",
            "FINMIND_API_TOKEN": "test-token",
            "PANTHEON_REMOTE_DIR": str(ROOT),
        }
        proc = subprocess.run(
            [
                "bash",
                str(script_path),
                "--refresh-only",
                "--connector-id",
                cid,
                "--dataset",
                ds,
                "--allowed-hosts",
                "api.finmindtrade.com",
                "--output",
                str(output_file),
            ],
            env=test_env,
            capture_output=True,
            text=True,
            cwd=str(ROOT),
        )
    finally:
        server.shutdown()

    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    sched_runs = [e for e in events if e.get("event") == "compose_run" and "source-ingest-scheduler" in e.get("args", [])]
    proj_runs = [e for e in events if e.get("event") == "compose_run" and "source-ingest-agora-projector" in e.get("args", [])]
    assert sched_calls["n"] == 1
    assert len(sched_runs) == 1
    assert len(proj_runs) == 1

    outcome = json.loads(output_file.read_text(encoding="utf-8"))
    outcomes_dir = tmp_path / "summary_outcomes"
    outcomes_dir.mkdir(exist_ok=True)
    for prof_cid in ("tw-finmind-monthly-revenue", "tw-finmind-quarterly-statements", "tw-finmind-valuation"):
        target = outcomes_dir / f"{prof_cid}-refresh-outcome.json"
        if prof_cid == cid:
            target.write_text(json.dumps(outcome), encoding="utf-8")
        else:
            target.write_text(json.dumps({"connector_id": prof_cid, "status": "completed", "reason": "refreshed"}), encoding="utf-8")
    (outcomes_dir / "steady-restore-check.json").write_text(
        json.dumps({"status": "healthy", "reason": ""}), encoding="utf-8"
    )
    rows, failures = tw_refresh_outcome_summary.evaluate(
        {
            "finmind_fundamentals_refresh": "success" if proc.returncode == 0 else "failed",
            "steady_check": "success",
        },
        outcomes_dir,
    )
    conn_row = next(r for r in rows if r["kind"] == "connector" and r["name"] == cid)

    if case == "older_session_already_fresh_backlog_zero":
        assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        assert outcome["status"] == "completed", outcome
        assert outcome["reason"] == "older_pending_page_drained_current_period_already_fresh", outcome
        assert outcome["drained_run_date"] == older_session, outcome
        assert outcome["expected_session"] == expected_session.isoformat(), outcome
        assert outcome["current_period_already_fresh"] is True, outcome
        assert outcome["pending_page_drained"] is True, outcome
        assert outcome["remaining_frontier_backlog"] == 0, outcome
        assert conn_row["status"] == "completed" and conn_row["ok"] == "yes", conn_row
        assert failures == [], failures
    elif case == "same_session":
        assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        assert outcome["status"] == "completed", outcome
        assert outcome["reason"] == "refreshed", outcome
        assert conn_row["status"] == "completed" and conn_row["ok"] == "yes", conn_row
        assert failures == [], failures
    else:
        assert proc.returncode != 0, f"case={case} unexpectedly succeeded: {outcome}"
        assert outcome["status"] == "failed", outcome
        assert conn_row["status"] == "failed" and conn_row["ok"] == "no", conn_row
        assert any(cid in f for f in failures), failures
        if case == "older_session_current_not_fresh":
            assert outcome["pending_page_drained"] is True, outcome
            assert outcome["current_period_already_fresh"] is False, outcome
        elif case == "older_session_already_fresh_backlog_remaining":
            assert outcome["pending_page_drained"] is True, outcome
            assert outcome["remaining_frontier_backlog"] == 1, outcome
        elif case == "older_session_already_fresh_prior_period":
            assert outcome["pending_page_drained"] is True, outcome
            assert outcome["current_period_already_fresh"] is False, outcome
        elif case == "older_session_already_fresh_backlog_missing":
            assert outcome["pending_page_drained"] is True, outcome
            assert outcome["remaining_frontier_backlog"] is None, outcome
        elif case == "older_session_preflight_missing_source_id":
            assert outcome["pending_page_drained"] is True, outcome
            assert outcome["current_period_already_fresh"] is False, outcome


# --- TW-CHIP-REFRESH-NONTRADING-DAY-CATCHUP-20261227 -------------------------------------------

_ALL_CATCHUP_CHIP_PROFILES = (
    ("tw-official-twse-margin-balances", "tw_margin_short_balance", "tw-official", "tw_margin_short_balance.v1", "TWSE"),
    ("tw-official-tpex-margin-balances", "tw_margin_short_balance", "tw-official", "tw_margin_short_balance.v1", "TPEx"),
    ("tw-official-tpex-institutional-flow", "tw_institutional_flow", "tw-official", "tw_institutional_flow.v1", "TPEx"),
    ("tw-taifex-institutional-positions", "taifex_futures_chip", "tw-taifex", "tw_taifex_futures_chip.v1", "TAIFEX"),
    ("tw-taifex-put-call", "taifex_options_chip", "tw-taifex", "tw_taifex_options_chip.v1", "TAIFEX"),
    ("tw-taifex-tx-daily", "taifex_tx_daily", "tw-taifex", "tw_taifex_tx_daily.v1", "TAIFEX"),
    ("tw-taifex-futures-options-chip", "taifex_ssf_contracts", "tw-taifex", "tw_taifex_ssf_contracts.v1", "TAIFEX"),
    ("tw-finmind-broker-daily-report", "tw_broker_top", "finmind", "", "TWSE"),
)


def _chip_readback_record(
    cid: str,
    ds: str,
    prefix: str,
    schema_hash: str,
    venue: str,
    session: str,
    *,
    observed_at: str,
    meta_extra: dict[str, Any] | None = None,
    prov_extra: dict[str, Any] | None = None,
    freshness_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "dataset": ds,
        "schema_hash": schema_hash,
        "venue": venue,
        "date": session,
        "provider_listed_count": 1321 if cid == "tw-official-twse-margin-balances" else 931,
    }
    if cid == "tw-taifex-futures-options-chip":
        is_tomb = bool((meta_extra or {}).get("tombstone"))
        meta["provider_listed_count"] = 1 if is_tomb else 2
        meta["underlying_code"] = "" if is_tomb else "2330"
        if not is_tomb:
            meta["contract_id"] = "ssf:CDF:202611"
        meta["snapshot_scope_mode"] = "scoped"
        meta["snapshot_scope"] = ["2317", "2330"]
        meta["snapshot_observed_underlyings"] = [] if is_tomb else ["2317", "2330"]
        meta["snapshot_empty_underlyings"] = ["2317", "2330"] if is_tomb else []
        meta["snapshot_contract_ids"] = [] if is_tomb else ["ssf:CDF:202611", "ssf:DHF:202611"]
        meta["snapshot_contracts"] = [] if is_tomb else ["CDF", "DHF"]
        meta["snapshot_contract_underlyings"] = {} if is_tomb else {"CDF": "2330", "DHF": "2317"}
        meta["snapshot_record_count"] = 1 if is_tomb else 2
        meta["snapshot_market_date"] = session
    if meta_extra:
        meta.update(meta_extra)
    prov: dict[str, Any] = {
        "dataset": ds,
        "schema_hash": schema_hash,
        "trade_date": session,
        "source_ingest_run_id": f"run-{session}",
    }
    if prov_extra:
        prov.update(prov_extra)
    freshness: dict[str, Any] = {
        "last_success_at": observed_at,
        "latest_receipt": {"ingest_run_id": f"run-{session}", "finished_at": observed_at,
                           # The broker batch stores one record per covered symbol of _preflight_broker_coverage.
                           "normalized_count": 2 if cid == "tw-finmind-broker-daily-report" else meta["provider_listed_count"]},
        "source_timestamp_status": "valid",
        "status": "fresh",
    }
    if freshness_extra:
        freshness.update(freshness_extra)
    sid = (
        f"{prefix}:{ds}:::{session}" if cid == "tw-taifex-futures-options-chip" and (meta_extra or {}).get("tombstone")
        else f"{prefix}:{ds}:CDF:202611:{session}" if cid == "tw-taifex-futures-options-chip"
        else f"finmind-broker-top:2330:{session}:buy:rb" if cid == "tw-finmind-broker-daily-report"
        else f"{prefix}:{ds}:TX:202701:regular:{session}" if ds == "taifex_tx_daily"
        else f"{prefix}:{ds}:TX:ALL:{session}" if ds in ("taifex_futures_chip", "taifex_options_chip")
        else f"{prefix}:{ds}:{venue}:{meta.get('symbol') or '2330'}:{session}"
    )
    return {
        "connectors": [
            {
                "connector_id": cid,
                "freshness": freshness,
                "latest_source_record": {
                    "source_id": sid,
                    "status": "normalized",
                    "metadata": meta,
                    "provenance": prov,
                },
            }
        ]
    }


def _make_synthetic_calendar_snapshot(
    session: str,
    *,
    coverage_start: str,
    coverage_end: str,
    holidays: dict[str, dict[str, str]],
    trading_days: list[str],
) -> tuple[dict[str, Any], str]:
    import hashlib

    payload = {
        "authority": "Taiwan Stock Exchange synthetic test calendar",
        "coverage_end": coverage_end,
        "coverage_start": coverage_start,
        "holidays": holidays,
        "market": "TW",
        "source_url": "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule",
        "timezone": "Asia/Taipei",
        "trading_days": trading_days,
        "venue": "TWSE",
        "version": "twse-synthetic-makeup-v1",
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    cal = {**payload, "fetched_at": f"{coverage_start}T00:00:00Z", "checksum": digest}
    snap = {
        "snapshot_id": "snap-synth-makeup",
        "event_time": f"{session}T05:30:00Z",
        "observed_at": f"{session}T11:00:00Z",
        "calendar_evidence": cal,
        "lineage": {"connector_ids": ["tw-twse-tpex-official-market"], "calendar_evidence": cal},
    }
    return snap, digest


@pytest.mark.parametrize("cid,ds,prefix,schema_hash,venue", _ALL_CATCHUP_CHIP_PROFILES)
@pytest.mark.parametrize(
    ("now_taipei", "expected_skip"),
    [
        ("2026-12-25T07:30:00+08:00", "holiday"),  # run 51686593317 shape
        ("2026-12-25T08:25:00+08:00", "holiday"),  # run 51693663095 shape
        ("2026-12-26T07:30:00+08:00", "weekend"),  # run 51864458333 shape
        ("2026-12-26T08:25:00+08:00", "weekend"),  # run 51870530754 shape
        ("2026-12-27T08:25:00+08:00", "weekend"),
    ],
)
def test_chip_nontrading_day_catchup_dec24_through_weekend_all_profiles(
    cid: str, ds: str, prefix: str, schema_hash: str, venue: str, now_taipei: str, expected_skip: str
) -> None:
    dt = datetime.fromisoformat(now_taipei)
    snap = _preflight_snapshot("2026-12-24", calendar_day=dt.date().isoformat())
    profile = (cid, ds)
    broker_cov = _preflight_broker_coverage("2026-12-24") if cid == "tw-finmind-broker-daily-report" else None

    # 1. Missing dataset -> proceed for 2026-12-24 catchup.
    missing = _run_preflight_script(False, dt, snap, profile=profile, readback=None, source_records=broker_cov)
    assert (missing["status"], missing["reason"], missing["session_date"]) == ("proceed", "dataset_missing", "2026-12-24")

    # 2. Stale 2026-12-23 record -> proceed for 2026-12-24 catchup.
    stale_rb = _chip_readback_record(cid, ds, prefix, schema_hash, venue, "2026-12-23", observed_at="2026-12-24T00:25:00Z")
    stale = _run_preflight_script(False, dt, snap, profile=profile, readback=stale_rb, source_records=broker_cov)
    assert (stale["status"], stale["reason"], stale["session_date"]) == ("proceed", "closed_session_missing", "2026-12-24")

    # 3. Complete 2026-12-24 record -> skip with exact holiday/weekend reason (zero external calls).
    fresh_rb = _chip_readback_record(cid, ds, prefix, schema_hash, venue, "2026-12-24", observed_at="2026-12-25T00:25:00Z")
    complete = _run_preflight_script(False, dt, snap, profile=profile, readback=fresh_rb, source_records=broker_cov)
    assert (complete["status"], complete["reason"], complete["session_date"]) == ("skipped", expected_skip, "2026-12-24")


@pytest.mark.parametrize(
    ("cid", "ds", "prefix", "schema_hash", "venue", "now_taipei"),
    [
        ("tw-official-twse-margin-balances", "tw_margin_short_balance", "tw-official", "tw_margin_short_balance.v1", "TWSE", "2026-12-25T05:00:00+08:00"),
        ("tw-taifex-tx-daily", "taifex_tx_daily", "tw-taifex", "tw_taifex_tx_daily.v1", "TAIFEX", "2026-12-25T06:40:00+08:00"),
        ("tw-taifex-futures-options-chip", "taifex_ssf_contracts", "tw-taifex", "tw_taifex_ssf_contracts.v1", "TAIFEX", "2026-12-25T06:49:00+08:00"),
    ],
)
def test_chip_nontrading_day_prepublication_cutoff_skips_without_fetch(
    cid: str, ds: str, prefix: str, schema_hash: str, venue: str, now_taipei: str
) -> None:
    dt = datetime.fromisoformat(now_taipei)
    snap = _preflight_snapshot("2026-12-24", calendar_day="2026-12-25")
    rb_1223 = _chip_readback_record(cid, ds, prefix, schema_hash, venue, "2026-12-23", observed_at="2026-12-24T00:25:00Z")
    res = _run_preflight_script(False, dt, snap, profile=(cid, ds), readback=rb_1223)
    assert (res["status"], res["reason"], res["session_date"]) == ("skipped", "holiday", "2026-12-23")


_FULL_MARKET_PROFILES = [p for p in _ALL_CATCHUP_CHIP_PROFILES if p[0] in {
    "tw-official-twse-margin-balances", "tw-official-tpex-margin-balances", "tw-official-tpex-institutional-flow"}]


@pytest.mark.parametrize("cid,ds,prefix,schema_hash,venue", _FULL_MARKET_PROFILES)
@pytest.mark.parametrize(
    ("receipt_extra", "listed", "complete"),
    [
        ({"normalized_count": 1}, 1321, False),
        ({"normalized_count": 1320}, 1321, False),
        ({"normalized_count": 1321}, 1321, True),
        ({"normalized_count": None}, 1321, False),
        ({"normalized_count": 1321}, None, False),
        ({"normalized_count": 1321, "ingest_run_id": "run-other"}, 1321, False),
    ],
)
def test_full_market_skip_requires_same_run_complete_coverage(
    cid: str, ds: str, prefix: str, schema_hash: str, venue: str,
    receipt_extra: dict[str, Any], listed: int | None, complete: bool,
) -> None:
    observed = "2026-12-25T00:25:00Z"
    receipt = {"ingest_run_id": "run-2026-12-24", "finished_at": observed, **receipt_extra}
    rb = _chip_readback_record(
        cid, ds, prefix, schema_hash, venue, "2026-12-24", observed_at=observed,
        meta_extra={"provider_listed_count": listed}, freshness_extra={"latest_receipt": receipt},
    )
    res = _run_preflight_script(
        False, datetime.fromisoformat("2026-12-25T08:25:00+08:00"),
        _preflight_snapshot("2026-12-24", calendar_day="2026-12-25"), profile=(cid, ds), readback=rb,
    )
    expected = ("skipped", "holiday") if complete else ("proceed", "coverage_incomplete")
    assert (res["status"], res["reason"], res["session_date"]) == (*expected, "2026-12-24")


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize(("clock", "outcome"), [
    ("05:23:15", ("proceed", "2026-12-23")),
    ("05:23:16", ("skipped", None)),
    ("05:30:00", ("skipped", None)),
    ("05:39:59", ("skipped", None)),
    ("05:40:00", ("proceed", "2026-12-24")),
])
def test_dateless_margin_rebuild_window_never_fetches(force: bool, clock: str, outcome: tuple[str, str | None]) -> None:
    res = _run_preflight_script(
        force, datetime.fromisoformat(f"2026-12-25T{clock}+08:00"),
        _preflight_snapshot("2026-12-24", calendar_day="2026-12-25"),
        profile=("tw-official-twse-margin-balances", "tw_margin_short_balance"),
    )
    assert (res["status"], res.get("session_date")) == outcome
    if outcome[0] == "skipped":
        assert res["reason"] == "provider_rebuild_window"


def test_chip_multiday_holiday_and_makeup_workday_preflight() -> None:
    from services.execution import market_snapshot_admission as msa

    profile = ("tw-official-twse-margin-balances", "tw_margin_short_balance")
    # 1. Multi-day holidays: 2026-10-23..26 (fetched_at 2026-10-23) and 2027 Lunar New Year (fetched_at 2026-12-10).
    for now_taipei, expected_session in (
        ("2026-10-26T08:25:00+08:00", "2026-10-22"),
        ("2027-02-05T08:25:00+08:00", "2027-02-01"),
    ):
        dt = datetime.fromisoformat(now_taipei)
        snap = _preflight_snapshot(expected_session, calendar_day=dt.date().isoformat())
        res_missing = _run_preflight_script(False, dt, snap, profile=profile, readback=None)
        assert (res_missing["status"], res_missing["session_date"]) == ("proceed", expected_session)
        rb_ok = _chip_readback_record(
            profile[0], profile[1], "tw-official", "tw_margin_short_balance.v1", "TWSE",
            expected_session, observed_at=f"{expected_session}T23:50:00Z",
        )
        res_ok = _run_preflight_script(False, dt, snap, profile=profile, readback=rb_ok)
        assert (res_ok["status"], res_ok["reason"], res_ok["session_date"]) == ("skipped", "holiday", expected_session)

    # 2/3. 10/03 makeup Saturday: the governed calendar alone decides, identically for preflight, scheduler and writer.
    from datetime import date

    from services.source_ingestion import controller_worker
    from services.source_ingestion.chip_publication_schedule import governed_chip_session_day
    from services.source_ingestion.connectors import taiwan_official
    from services.source_ingestion.connectors.finmind_taiwan import latest_published_broker_session

    sunday = datetime.fromisoformat("2026-10-04T08:25:00+08:00")
    original = taiwan_official.governed_taiwan_calendar_evidence
    for trading_days, expected in (
        (["2026-10-01", "2026-10-02", "2026-10-05"], "2026-10-02"),
        (["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-05"], "2026-10-03"),
    ):
        snap, digest = _make_synthetic_calendar_snapshot(
            "2026-10-02", coverage_start="2026-10-01", coverage_end="2026-10-05", holidays={}, trading_days=trading_days
        )

        def calendar(*, venue: str, trade_date: str, _cal=snap["calendar_evidence"]):
            covered = "2026-10-01" <= trade_date <= "2026-10-05"
            return _cal if covered else original(venue=venue, trade_date=trade_date)

        rb_fri = _chip_readback_record(
            profile[0], profile[1], "tw-official", "tw_margin_short_balance.v1", "TWSE",
            "2026-10-02", observed_at="2026-10-03T00:25:00Z",
        )
        with patch.dict(msa.TW_GOVERNED_CALENDAR_PINS, {"twse-synthetic-makeup-v1": digest}), \
             patch.object(taiwan_official, "governed_taiwan_calendar_evidence", calendar):
            res = _run_preflight_script(False, sunday, snap, profile=profile, readback=rb_fri)
            assert res["session_date"] == expected
            assert res["status"] == ("skipped" if expected == "2026-10-02" else "proceed")
            assert controller_worker._latest_eligible_session("tw-taifex-futures-options-chip", sunday) == date.fromisoformat(expected)
            assert latest_published_broker_session(sunday, is_session_day=governed_chip_session_day) == date.fromisoformat(expected)
            rows = taiwan_official.TaiwanOfficialMarketDatasetAdapter(
                connector_id=profile[0]
            )._stamp_full_market_sessions(profile[1], [{"symbol": "2330"}], sunday)
            assert [row["date"] for row in rows] == [expected]


@pytest.mark.parametrize("cid,ds,prefix,schema_hash,venue", _ALL_CATCHUP_CHIP_PROFILES[:1])
def test_emergency_closure_is_not_shadowed_by_older_snapshot_calendar(
    cid: str, ds: str, prefix: str, schema_hash: str, venue: str
) -> None:
    # 10/26 08:25 with a 10/21 year-calendar snapshot: the 10/23 typhoon closure still applies.
    snap = _preflight_snapshot("2026-10-21", calendar_day="2026-10-21")
    for target in ((cid, ds), ("tw-official-twse-margin-balances", "tw_margin_short_balance")):
        res = _run_preflight_script(False, datetime.fromisoformat("2026-10-26T08:25:00+08:00"), snap, profile=target)
        assert (res["status"], res["session_date"]) == ("proceed", "2026-10-22")


@pytest.mark.parametrize(
    ("meta", "remove_keys", "complete"),
    [
        ({"snapshot_scope": ["2317", "2330"]}, (), True),
        ({"tombstone": True, "underlying_code": "", "snapshot_scope_mode": "scoped", "snapshot_scope": ["2317", "2330"]}, (), True),
        ({"underlying_code": "2330"}, ("snapshot_scope", "snapshot_scope_mode"), False),
        ({"snapshot_scope_mode": "scoped"}, ("snapshot_scope",), False),
        ({"snapshot_scope_mode": "scoped", "snapshot_scope": []}, (), False),
        ({"snapshot_scope": []}, ("snapshot_scope_mode",), False),
        ({"snapshot_scope": ["9999"]}, (), False),
        ({"snapshot_scope": ["2330"]}, (), False),
        ({"underlying_code": "9999"}, (), False),
        ({"normalized_row": {"date": "2026-12-23"}}, (), False),
    ],
)
def test_ssf_skip_requires_active_scope_and_consistent_dates(
    meta: dict[str, Any], remove_keys: tuple[str, ...], complete: bool
) -> None:
    cid, ds, prefix, schema_hash, venue = next(p for p in _ALL_CATCHUP_CHIP_PROFILES if p[0] == "tw-taifex-futures-options-chip")
    rb = _chip_readback_record(
        cid, ds, prefix, schema_hash, venue, "2026-12-24", observed_at="2026-12-25T00:25:00Z", meta_extra=meta
    )
    for key in remove_keys:
        rb["connectors"][0]["latest_source_record"]["metadata"].pop(key, None)
    res = _run_preflight_script(
        False, datetime.fromisoformat("2026-12-25T08:25:00+08:00"),
        _preflight_snapshot("2026-12-24", calendar_day="2026-12-25"), profile=(cid, ds), readback=rb,
    )
    assert (res["status"], res["session_date"]) == ("skipped" if complete else "proceed", "2026-12-24")


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("readback timed out"), urllib.error.URLError("reset"), {"connectors": "garbled"}],
    ids=["timeout", "connection", "unparseable"],
)
def test_unknown_readback_state_is_an_error_not_a_missing_dataset(failure: Any) -> None:
    res = _run_preflight_script(
        False, datetime.fromisoformat("2026-12-25T08:25:00+08:00"),
        _preflight_snapshot("2026-12-24", calendar_day="2026-12-25"), profile=CHIP_PROFILES[0],
        **({"readback": failure} if isinstance(failure, dict) else {"readback_error": failure}),
    )
    assert (res["status"], res["reason"]) == ("error", "readback_lookup_failed")


@pytest.mark.parametrize(
    ("meta", "complete"),
    [
        ({"ingest_time": "2026-12-25T00:25:00Z"}, True),
        ({"ingest_time": "2026-12-24T12:00:00Z"}, False),  # 12/24 20:00 Taipei: 12/24 not yet published
        ({"ingest_time": "2026-12-24T21:30:00Z"}, False),  # 12/25 05:30 Taipei: provider rebuilding
        ({"ingest_time": "2026-12-24T12:00:00Z", "raw_row": {"Date": "1151224"}}, True),  # provider-dated early release
        ({"ingest_time": "2026-12-24T12:00:00Z", "raw_row": {"Date": "1151223"}}, False),  # mismatched raw ROC date
        ({"ingest_time": "2026-12-24T12:00:00Z", "raw_row": {"Date": "invalid"}}, False),  # invalid raw date
        ({"ingest_time": "2026-12-24T12:00:00Z", "raw_row": {"Date": "1151232"}}, False),  # invalid calendar date
        ({"ingest_time": "2026-12-24T12:00:00Z", "raw_row": {"Date": "1151223"},
          "normalized_row": {"date": "2026-12-24", "raw_row": {"Date": "1151224"}}}, False),  # conflicting raw dates
        ({"session_chain": {"connector_id": "tw-official-twse-margin-balances", "session": "2026-12-24",
                            "status": "chain_verified", "matched_count": 1321, "mismatched_count": 0},
          "normalized_row": {"margin_previous_balance": 10, "margin_balance": 10}}, True),
        ({"session_chain": {"connector_id": "tw-official-tpex-margin-balances", "session": "2026-12-24",
                            "status": "chain_verified", "matched_count": 1321, "mismatched_count": 0}}, False),
        ({"session_chain": {"connector_id": "tw-official-twse-margin-balances", "session": "2026-12-24",
                            "status": "chain_verified", "matched_count": 0, "mismatched_count": 1321}}, False),
    ],
)
def test_dateless_margin_date_needs_matching_acquisition_time_and_chain(meta: dict[str, Any], complete: bool) -> None:
    cid, ds = "tw-official-twse-margin-balances", "tw_margin_short_balance"
    rb = _chip_readback_record(
        cid, ds, "tw-official", "tw_margin_short_balance.v1", "TWSE", "2026-12-24",
        observed_at="2026-12-25T00:25:00Z", meta_extra=meta,
    )
    res = _run_preflight_script(
        False, datetime.fromisoformat("2026-12-25T08:25:00+08:00"),
        _preflight_snapshot("2026-12-24", calendar_day="2026-12-25"), profile=(cid, ds), readback=rb,
    )
    assert (res["status"], res["session_date"]) == ("skipped" if complete else "proceed", "2026-12-24")


@pytest.mark.parametrize(
    ("cid", "ds"),
    [
        ("tw-official-twse-industry-classification", "tw_industry_classification"),
        ("tw-official-tpex-industry-classification", "tw_industry_classification"),
        ("tw-finmind-valuation", "tw_valuation_bwibbu"),
    ],
)
def test_non_chip_profiles_keep_nontrading_day_skip(cid: str, ds: str) -> None:
    for now_taipei, expected_reason in (
        ("2026-12-25T08:25:00+08:00", "holiday"),
        ("2026-12-26T08:25:00+08:00", "weekend"),
    ):
        dt = datetime.fromisoformat(now_taipei)
        snap = _preflight_snapshot("2026-12-24", calendar_day=dt.date().isoformat())
        res = _run_preflight_script(False, dt, snap, profile=(cid, ds), readback=None)
        assert (res["status"], res["reason"]) == ("skipped", expected_reason)


def test_dateless_twse_margin_rejects_unreliable_session_basis(tmp_path: Path) -> None:
    cid, ds = "tw-official-twse-margin-balances", "tw_margin_short_balance"
    script_text = _deploy_script_text()
    body = script_text.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script_text)

    bad_cases = [
        ("date_only", {"date": "", "available_time": "2026-12-25", "normalized_row": {"date": ""}}, {"trade_date": "", "event_time": "", "available_time": "2026-12-25"}, {"source_timestamp": "2026-12-25"}, "date-only"),
        ("naive_ts", {"date": "", "available_time": "2026-12-25T07:30:00", "normalized_row": {"date": ""}}, {"trade_date": "", "event_time": "", "available_time": "2026-12-25T07:30:00"}, {"source_timestamp": "2026-12-25T07:30:00"}, "timezone-naive"),
        ("rebuild_window", {"date": "", "available_time": "2026-12-24T21:30:00Z", "normalized_row": {"date": ""}}, {"trade_date": "", "event_time": "", "available_time": "2026-12-24T21:30:00Z"}, {"source_timestamp": "2026-12-24T21:30:00Z"}, "ambiguous provider rebuild window"),
        ("holiday_date", {"date": "2026-12-25"}, {"trade_date": "2026-12-25"}, {}, "non-session date"),
        ("weekend_date", {"date": "2026-12-26"}, {"trade_date": "2026-12-26"}, {}, "non-session date"),
        ("bad_chain_status", {"date": "2026-12-24", "session_chain": {"status": "unverified", "session": "2026-12-24"}}, {"trade_date": "2026-12-24"}, {}, "invalid session_chain"),
        ("mismatched_chain_session", {"date": "2026-12-24", "session_chain": {"status": "chain_verified", "session": "2026-12-23"}}, {"trade_date": "2026-12-24"}, {}, "invalid session_chain"),
        ("inferred_bad_chain", {"date": "", "normalized_row": {"date": "", "session_chain": {"status": "unverified", "session": "2026-12-23"}}}, {"trade_date": "", "event_time": "2026-12-25T00:25:00Z"}, {}, "invalid session_chain"),
        ("inferred_mismatched_chain", {"date": "", "session_chain": {"status": "chain_verified", "session": "2026-12-23"}}, {"trade_date": "", "event_time": "2026-12-25T00:25:00Z"}, {}, "invalid session_chain"),
        ("contradictory_dates", {"date": "2026-12-24", "normalized_row": {"date": "2026-12-23"}}, {"trade_date": "2026-12-23"}, {}, "conflicting explicit dates"),
        ("contradictory_provenance", {"date": "2026-12-24"}, {"trade_date": "2026-12-23"}, {}, "conflicting explicit dates"),
        ("raw_date_mismatch", {"date": "2026-12-24", "ingest_time": "2026-12-24T12:00:00Z", "raw_row": {"Date": "1151223"}}, {"trade_date": "2026-12-24"}, {}, "conflicts with session"),
        ("raw_date_invalid", {"date": "2026-12-24", "ingest_time": "2026-12-24T12:00:00Z", "raw_row": {"Date": "invalid"}}, {"trade_date": "2026-12-24"}, {}, "invalid raw date"),
        ("inferred_rebuild_ingest_time", {"date": "", "normalized_row": {"date": ""}, "ingest_time": "2026-12-24T21:30:00Z"}, {"trade_date": "", "event_time": "2026-12-25T00:25:00Z"}, {}, "acquisition time"),
        ("inferred_prepub_ingest_time", {"date": "", "normalized_row": {"date": ""}, "ingest_time": "2026-12-24T12:00:00Z"}, {"trade_date": "", "event_time": "2026-12-25T00:25:00Z"}, {}, "acquisition time"),
        ("inferred_naive_ingest_time", {"date": "", "normalized_row": {"date": ""}, "ingest_time": "2026-12-25T08:25:00"}, {"trade_date": "", "event_time": "2026-12-25T00:25:00Z"}, {}, "acquisition time"),
    ]
    snap_1224 = _preflight_snapshot("2026-12-24", calendar_day="2026-12-25")
    dt_1225 = datetime.fromisoformat("2026-12-25T08:25:00+08:00")
    receipts = {
        "receipts": [
            {
                "connector_id": cid,
                "status": "completed",
                "typed_failure": None,
                "source_timestamp": "2026-12-25T00:25:00Z",
                "source_timestamp_status": "valid",
                "finished_at": "2026-12-25T00:26:00Z",
                "ingest_run_id": "run-2026-12-24",
                "normalized_count": 1321,
            }
        ]
    }
    (tmp_path / "receipts.json").write_text(json.dumps(receipts), encoding="utf-8")
    (tmp_path / "projection.json").write_text("{}", encoding="utf-8")

    for label, meta_extra, prov_extra, fresh_extra, expected_err in bad_cases:
        rb = _chip_readback_record(
            cid, ds, "tw-official", "tw_margin_short_balance.v1", "TWSE", "2026-12-24",
            observed_at="2026-12-25T00:25:00Z", meta_extra=meta_extra, prov_extra=prov_extra, freshness_extra=fresh_extra,
        )
        # Preflight must never noop/skip on unreliable session basis.
        pf = _run_preflight_script(False, dt_1225, snap_1224, profile=(cid, ds), readback=rb)
        assert pf["status"] == "proceed", (label, pf)
        # Readback verifier must reject with specific error message.
        (tmp_path / "readback.json").write_text(json.dumps(rb), encoding="utf-8")
        proc = _exec_embedded_python(
            body,
            [cid, "2026-12-25T00:25:00Z", str(tmp_path / "receipts.json"),
             str(tmp_path / "readback.json"), str(tmp_path / "projection.json"), "", ds],
            env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
            label=f"verify_dateless_{label}",
        )
        assert proc.returncode != 0 and expected_err in proc.stderr, (label, proc.returncode, proc.stderr)

    # Legitimate positives must pass both preflight (skipped/holiday) and terminal verifier (rc=0).
    for label, meta_extra, prov_extra in (
        ("early_release_valid_raw_date", {"date": "2026-12-24", "ingest_time": "2026-12-24T12:00:00Z", "raw_row": {"Date": "1151224"}}, {"trade_date": "2026-12-24"}),
        ("inferred_consistent_ingest_time", {"date": "", "normalized_row": {"date": ""}, "ingest_time": "2026-12-25T00:25:00Z"}, {"trade_date": "", "event_time": "2026-12-25T00:25:00Z"}),
    ):
        rb_ok = _chip_readback_record(
            cid, ds, "tw-official", "tw_margin_short_balance.v1", "TWSE", "2026-12-24",
            observed_at="2026-12-25T00:25:00Z", meta_extra=meta_extra, prov_extra=prov_extra,
        )
        pf_ok = _run_preflight_script(False, dt_1225, snap_1224, profile=(cid, ds), readback=rb_ok)
        assert (pf_ok["status"], pf_ok["reason"], pf_ok["session_date"]) == ("skipped", "holiday", "2026-12-24"), (label, pf_ok)
        rb_stored, rc_stored = _with_run_evidence(rb_ok, receipts)
        (tmp_path / "receipts.json").write_text(json.dumps(rc_stored), encoding="utf-8")
        (tmp_path / "readback.json").write_text(json.dumps(rb_stored), encoding="utf-8")
        proc_ok = _exec_embedded_python(
            body,
            [cid, "2026-12-25T00:25:00Z", str(tmp_path / "receipts.json"),
             str(tmp_path / "readback.json"), str(tmp_path / "projection.json"), "", ds],
            env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
            label=f"verify_dateless_{label}",
        )
        assert proc_ok.returncode == 0, (label, proc_ok.returncode, proc_ok.stderr)

    # Outside governed calendar coverage (2028-06-15): both preflight and readback fail closed.
    pf_uncov = _run_preflight_script(False, datetime.fromisoformat("2028-06-15T08:25:00+08:00"), None, profile=(cid, ds))
    assert (pf_uncov["status"], pf_uncov["reason"]) == ("error", "calendar_evidence_missing_for_dateless_chip")
    rb_uncov = _chip_readback_record(
        cid, ds, "tw-official", "tw_margin_short_balance.v1", "TWSE", "2028-06-14", observed_at="2028-06-15T00:25:00Z"
    )
    receipts_uncov = {
        "receipts": [
            {
                **receipts["receipts"][0],
                "source_timestamp": "2028-06-15T00:25:00Z",
                "finished_at": "2028-06-15T00:26:00Z",
                "ingest_run_id": "run-2028-06-14",
            }
        ]
    }
    (tmp_path / "receipts_uncov.json").write_text(json.dumps(receipts_uncov), encoding="utf-8")
    (tmp_path / "readback.json").write_text(json.dumps(rb_uncov), encoding="utf-8")
    proc_uncov = _exec_embedded_python(
        body,
        [cid, "2028-06-15T00:25:00Z", str(tmp_path / "receipts_uncov.json"),
         str(tmp_path / "readback.json"), str(tmp_path / "projection.json"), "", ds],
        env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
        label="verify_dateless_uncovered",
    )
    assert proc_uncov.returncode != 0 and "lacks governed calendar evidence" in proc_uncov.stderr


def test_refresh_entrypoint_taifex_weekend_missing_session_proceeds_to_catchup(tmp_path: Path) -> None:
    from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence

    fresh_twse_snapshot = {
        "snapshot_id": "snap-2026-11-06",
        "event_time": "2026-11-06T06:30:00Z",
        "observed_at": "2026-11-06T07:05:00Z",
        "calendar_evidence": governed_taiwan_calendar_evidence(venue="TWSE", trade_date="2026-11-06"),
        "lineage": {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:receipt-2026-11-06"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        },
    }
    initial_state = {
        "image_id": "sha256:" + "a" * 64,
        "compose_image_id": "a" * 64,
        "container_env": ["PANTHEON_EXTERNAL_EGRESS=deny"],
        "snapshots": {"2330.TW": fresh_twse_snapshot},
        "readback_connectors": [],
    }
    bin_dir, _state_file, events_file, output_file, port = _setup_refresh_stub_docker(tmp_path, initial_state)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for entry in DEPLOY_SCRIPT.parent.iterdir():
        if entry != DEPLOY_SCRIPT:
            (scripts / entry.name).symlink_to(entry)
    content = _deploy_script_text()
    needle = '  verify_bounded_source_refresh_readback "${refresh_started_at}" || refresh_rc=$?\n'
    assert needle in content
    patched = scripts / DEPLOY_SCRIPT.name
    patched.write_text(content.replace(needle, ""), encoding="utf-8")

    test_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "SOURCE_INGEST_API_URL": f"http://127.0.0.1:{port}",
        "SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS": "30",
        "PANTHEON_REMOTE_DIR": str(ROOT),
        "PANTHEON_REFRESH_PREFLIGHT_NOW": "2026-11-08T14:21:20Z",  # Sunday 22:21 Taipei
    }
    proc = subprocess.run(
        [
            "bash",
            str(patched),
            "--refresh-only",
            "--non-blocking",
            "--connector-id",
            "tw-taifex-futures-options-chip",
            "--allowed-hosts",
            "openapi.taifex.com.tw,www.taifex.com.tw",
            "--dataset",
            "taifex_ssf_contracts",
            "--output",
            str(output_file),
        ],
        env=test_env,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"Expected weekend TAIFEX catchup to succeed, got:\n{proc.stderr}\n{proc.stdout}"
    out_data = json.loads(output_file.read_text(encoding="utf-8"))
    assert out_data["status"] == "completed"
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line]
    assert any(e.get("event") == "compose_run" for e in events)
    assert any(e.get("event") == "posture_clear" for e in events)


def test_full_market_batch_falsy_and_payload_date_end_to_end_roundtrip(tmp_path: Path) -> None:
    from services.source_ingestion.connectors import SourceEvidenceError
    from services.source_ingestion.connectors.taiwan_official import TaiwanOfficialMarketDatasetAdapter
    from services.source_ingestion.runtime import SourceIngestionRuntime

    script_text = _deploy_script_text()
    body = script_text.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script_text)
    snap_1224 = _preflight_snapshot("2026-12-24", calendar_day="2026-12-25")
    dt_1225 = datetime.fromisoformat("2026-12-25T08:25:00+08:00")
    dt_1224_early = datetime.fromisoformat("2026-12-24T20:00:00+08:00")
    (tmp_path / "projection.json").write_text("{}", encoding="utf-8")

    def _wrap_readback(cid: str, rec_rb: dict[str, Any], *, run_id: str, observed_at: str, count: int) -> tuple[dict[str, Any], dict[str, Any]]:
        rb = {
            "connectors": [
                {
                    "connector_id": cid,
                    "freshness": {
                        "last_success_at": observed_at,
                        "latest_receipt": {
                            "ingest_run_id": run_id,
                            "finished_at": observed_at,
                            "normalized_count": count,
                        },
                        "source_timestamp_status": "valid",
                        "status": "fresh",
                    },
                    "latest_source_record": rec_rb,
                }
            ]
        }
        receipts = {
            "receipts": [
                {
                    "connector_id": cid,
                    "status": "completed",
                    "typed_failure": None,
                    "source_timestamp": observed_at,
                    "source_timestamp_status": "valid",
                    "finished_at": observed_at,
                    "ingest_run_id": run_id,
                    "normalized_count": count,
                }
            ]
        }
        return rb, receipts

    # 1. All 3 full-market connectors: same-day 2-row batch passes preflight skip + terminal complete 2/2;
    #    cross-session 2-row batch fails closed before producing records.
    specs = (
        ("tw-official-twse-margin-balances", "tw_margin_short_balance", "TWSE"),
        ("tw-official-tpex-margin-balances", "tw_margin_short_balance", "TPEx"),
        ("tw-official-tpex-institutional-flow", "tw_institutional_flow", "TPEx"),
    )
    for cid, ds, venue in specs:
        adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=cid)
        with pytest.raises(SourceEvidenceError, match="mixed session dates"):
            adapter.records_from_payload(
                ds, venue, [{"Code": "2330", "Date": "1151224"}, {"Code": "2317", "Date": "1151223"}],
                fetch_time=dt_1225, trace_id="t",
            )
        recs = adapter.records_from_payload(
            ds, venue, [{"Code": "2330", "Date": "1151224"}, {"Code": "2317", "Date": "1151224"}],
            fetch_time=dt_1225, trace_id="t",
        )
        run_id = f"run-1224-{cid}"
        for rec in recs:
            rec.metadata["source_ingest_run_id"] = run_id
        winner = max(recs, key=lambda r: SourceIngestionRuntime._source_record_rank_key(r, run_id, {"2330", "2317"}))
        rec_rb = SourceIngestionRuntime._source_record_readback(None, winner)
        assert rec_rb is not None
        rb, receipts = _wrap_readback(cid, rec_rb, run_id=run_id, observed_at="2026-12-25T00:25:00Z", count=2)
        pf = _run_preflight_script(False, dt_1225, snap_1224, profile=(cid, ds), readback=rb)
        assert (pf["status"], pf["reason"], pf["session_date"]) == ("skipped", "holiday", "2026-12-24"), (cid, pf)
        rb_path, rc_path = tmp_path / f"rb_{cid}.json", tmp_path / f"rc_{cid}.json"
        rb_stored, rc_stored = _with_run_evidence(rb, receipts)
        rb_path.write_text(json.dumps(rb_stored), encoding="utf-8")
        rc_path.write_text(json.dumps(rc_stored), encoding="utf-8")
        proc = _exec_embedded_python(
            body,
            [cid, "2026-12-25T00:25:00Z", str(rc_path), str(rb_path), str(tmp_path / "projection.json"), "", ds],
            env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
            label=f"verify_same_day_{cid}",
        )
        assert proc.returncode == 0, (cid, proc.stderr, proc.stdout)
        cov_line = next(line for line in proc.stdout.splitlines() if line.startswith("chip_coverage "))
        cov = json.loads(cov_line.removeprefix("chip_coverage "))
        assert (cov["status"], cov["stored_count"], cov["provider_listed_count"]) == ("complete", 2, 2), (cid, cov)

        # 2. Falsy non-absent Date=0 / False in readback makes preflight proceed and verifier reject.
        for bad_date in (0, False):
            for meta_patch in ({"raw_row": {"Date": bad_date}}, {"date": bad_date}):
                bad_rb = _chip_readback_record(
                    cid, ds, "tw-official", f"{ds}.v1", venue, "2026-12-24",
                    observed_at="2026-12-25T00:25:00Z",
                    meta_extra={"provider_listed_count": 2, "ingest_time": "2026-12-25T00:25:00Z", **meta_patch},
                    freshness_extra={"latest_receipt": {"ingest_run_id": "run-2026-12-24", "finished_at": "2026-12-25T00:25:00Z", "normalized_count": 2}},
                )
                pf_bad = _run_preflight_script(False, dt_1225, snap_1224, profile=(cid, ds), readback=bad_rb)
                assert pf_bad["status"] == "proceed", (cid, bad_date, meta_patch, pf_bad)
                rb_path.write_text(json.dumps(bad_rb), encoding="utf-8")
                bad_rc = {
                    "receipts": [
                        {
                            "connector_id": cid, "status": "completed", "typed_failure": None,
                            "source_timestamp": "2026-12-25T00:25:00Z", "source_timestamp_status": "valid",
                            "finished_at": "2026-12-25T00:25:00Z", "ingest_run_id": "run-2026-12-24", "normalized_count": 2,
                        }
                    ]
                }
                rc_path.write_text(json.dumps(bad_rc), encoding="utf-8")
                proc_bad = _exec_embedded_python(
                    body,
                    [cid, "2026-12-25T00:25:00Z", str(rc_path), str(rb_path), str(tmp_path / "projection.json"), "", ds],
                    env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
                    label=f"verify_falsy_{cid}_{bad_date}",
                )
                assert proc_bad.returncode != 0, (cid, bad_date, meta_patch, proc_bad.stdout)

    # 3. TWSE_MARGIN top-level payload Date round-trips through readback, terminal verifier, and 12/25 preflight.
    twse_cid, twse_ds = "tw-official-twse-margin-balances", "tw_margin_short_balance"
    early_recs = TaiwanOfficialMarketDatasetAdapter(connector_id=twse_cid).records_from_payload(
        twse_ds, "TWSE", {"Date": "1151224", "data": [{"Code": "2330"}]},
        fetch_time=dt_1224_early, trace_id="t",
    )
    early_run_id = "run-1224-early"
    early_recs[0].metadata["source_ingest_run_id"] = early_run_id
    early_rb_rec = SourceIngestionRuntime._source_record_readback(None, early_recs[0])
    assert early_rb_rec is not None
    assert early_rb_rec["metadata"]["payload_raw_dates"] == {"Date": "1151224"}
    early_rb, early_rc = _with_run_evidence(*_wrap_readback(
        twse_cid, early_rb_rec, run_id=early_run_id, observed_at="2026-12-24T12:00:00Z", count=1))
    rb_e, rc_e = tmp_path / "rb_early.json", tmp_path / "rc_early.json"
    rb_e.write_text(json.dumps(early_rb), encoding="utf-8")
    rc_e.write_text(json.dumps(early_rc), encoding="utf-8")
    proc_e = _exec_embedded_python(
        body,
        [twse_cid, "2026-12-24T12:00:00Z", str(rc_e), str(rb_e), str(tmp_path / "projection.json"), "", twse_ds],
        env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
        label="verify_top_level_date_2026-12-24T12:00:00Z",
    )
    assert proc_e.returncode == 0, (proc_e.stderr, proc_e.stdout)
    pf_e = _run_preflight_script(False, dt_1225, snap_1224, profile=(twse_cid, twse_ds), readback=early_rb)
    assert (pf_e["status"], pf_e["reason"], pf_e["session_date"]) == ("skipped", "holiday", "2026-12-24"), pf_e

    for tampered in ({"Date": "1151223"}, {"Date": 0}, {"Date": False}, "1151224"):
        bad_early = json.loads(json.dumps(early_rb))
        bad_early["connectors"][0]["latest_source_record"]["metadata"]["payload_raw_dates"] = tampered
        pf_t = _run_preflight_script(False, dt_1225, snap_1224, profile=(twse_cid, twse_ds), readback=bad_early)
        assert pf_t["status"] == "proceed", (tampered, pf_t)
        rb_e.write_text(json.dumps(bad_early), encoding="utf-8")
        proc_t = _exec_embedded_python(
            body,
            [twse_cid, "2026-12-24T12:00:00Z", str(rc_e), str(rb_e), str(tmp_path / "projection.json"), "", twse_ds],
            env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers},
            label="verify_top_level_tampered",
        )
        assert proc_t.returncode != 0, (tampered, proc_t.stdout)


def test_margin_chain_none_replay_keeps_weekend_preflight_proceeding(tmp_path: Path) -> None:
    from services.source_ingestion.chip_publication_schedule import TAIPEI_TZ, margin_chain_wiring
    from services.source_ingestion.connectors import SourceEvidenceError
    from services.source_ingestion.connectors.taiwan_official import TaiwanOfficialMarketDatasetAdapter

    cid, ds = "tw-official-twse-margin-balances", "tw_margin_short_balance"
    dt_1224 = datetime(2026, 12, 24, 8, 25, tzinfo=TAIPEI_TZ)
    dt_1225 = datetime(2026, 12, 25, 8, 25, tzinfo=TAIPEI_TZ)
    dt_1226 = datetime(2026, 12, 26, 8, 25, tzinfo=TAIPEI_TZ)

    def _write_part(root: Path, session: str, records: Any) -> None:
        part = root / "normalized" / ds / f"date={session}"
        part.mkdir(parents=True, exist_ok=True)
        with (part / "run.jsonl").open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps({"connector_id": rec.connector_id, "metadata": rec.metadata}) + "\n")

    # 1. Replaying 9 missing-balance + 1 numeric rows on 12/25 must be refused; stored latest stays 12/23,
    #    so the 12/26 weekend preflight must proceed for 2026-12-24 instead of skipping as weekend.
    root_bad = tmp_path / "missing"
    payload_bad = [{"股票代號": f"{1000 + i}", "股票名稱": f"S{i}"} for i in range(10)]
    payload_bad[0].update({"融資前日餘額": "50", "融資今日餘額": "100", "融券前日餘額": "10", "融券今日餘額": "20"})
    adapter_bad = TaiwanOfficialMarketDatasetAdapter(connector_id=cid, **margin_chain_wiring(cid, root=root_bad))
    with pytest.raises(SourceEvidenceError, match="balances on only 1 of 10"):
        adapter_bad.records_from_payload(ds, "TWSE", payload_bad, fetch_time=dt_1224, trace_id="r0")
    payload_first = [{**row, "融資前日餘額": "50", "融資今日餘額": "100", "融券前日餘額": "10", "融券今日餘額": "20"}
                     for row in payload_bad]
    recs_1223 = adapter_bad.records_from_payload(ds, "TWSE", payload_first, fetch_time=dt_1224, trace_id="r1")
    assert {r.metadata["date"] for r in recs_1223} == {"2026-12-23"}
    _write_part(root_bad, "2026-12-23", recs_1223)
    with pytest.raises(SourceEvidenceError, match="uncomparable 9"):
        adapter_bad.records_from_payload(ds, "TWSE", payload_bad, fetch_time=dt_1225, trace_id="r2")
    rb_1223 = _chip_readback_record(
        cid, ds, "tw-official", f"{ds}.v1", "TWSE", "2026-12-23",
        observed_at="2026-12-24T00:25:00Z", meta_extra=dict(recs_1223[0].metadata),
    )
    snap_1224 = _preflight_snapshot("2026-12-24", calendar_day="2026-12-26")
    pf_bad = _run_preflight_script(False, dt_1226, snap_1224, profile=(cid, ds), readback=rb_1223)
    assert (pf_bad["status"], pf_bad["session_date"]) == ("proceed", "2026-12-24"), pf_bad

    # 2. Valid 12/24 batch (9/10 matched including legitimate zeros + 1 mismatched) passes chain_verified
    #    and lets the 12/26 weekend preflight return skipped/weekend for 2026-12-24.
    root_ok = tmp_path / "valid_zeros"
    payload_1223_ok = [
        {"股票代號": f"{1000 + i}", "股票名稱": f"S{i}",
         "融資前日餘額": "0", "融資今日餘額": "0" if i < 4 else str(100 + i),
         "融券前日餘額": "0", "融券今日餘額": "0" if i < 6 else str(10 + i)}
        for i in range(10)
    ]
    adapter_ok = TaiwanOfficialMarketDatasetAdapter(connector_id=cid, **margin_chain_wiring(cid, root=root_ok))
    ok_1223 = adapter_ok.records_from_payload(ds, "TWSE", payload_1223_ok, fetch_time=dt_1224, trace_id="v1")
    _write_part(root_ok, "2026-12-23", ok_1223)
    payload_1224_ok = [
        {"股票代號": f"{1000 + i}", "股票名稱": f"S{i}",
         "融資前日餘額": "999" if i == 9 else ("0" if i < 4 else str(100 + i)),
         "融資今日餘額": str(200 + i),
         "融券前日餘額": "0" if i < 6 else str(10 + i),
         "融券今日餘額": str(20 + i)}
        for i in range(10)
    ]
    ok_1224 = adapter_ok.records_from_payload(ds, "TWSE", payload_1224_ok, fetch_time=dt_1225, trace_id="v2")
    chain_ok = ok_1224[0].metadata["normalized_row"]["session_chain"]
    assert chain_ok["status"] == "chain_verified" and chain_ok["matched_count"] == 9 and chain_ok["mismatched_count"] == 1
    rb_1224 = _chip_readback_record(
        cid, ds, "tw-official", f"{ds}.v1", "TWSE", "2026-12-24",
        observed_at="2026-12-25T00:25:00Z", meta_extra=dict(ok_1224[0].metadata),
        freshness_extra={"latest_receipt": {"ingest_run_id": "run-2026-12-24", "finished_at": "2026-12-25T00:25:00Z", "normalized_count": 10}},
    )
    pf_ok = _run_preflight_script(False, dt_1226, snap_1224, profile=(cid, ds), readback=rb_1224)
    assert (pf_ok["status"], pf_ok["reason"], pf_ok["session_date"]) == ("skipped", "weekend", "2026-12-24"), pf_ok


def test_ssf_roundtrip_full_scope_single_job_and_no_truncation(tmp_path: Path) -> None:
    """Offline 2026-12-26 08:25 Taipei (trading day 12/24): PREPARE -> adapter -> verifier -> PREFLIGHT."""
    from services.source_ingestion.active_universe import (
        ActiveUniverseMember,
        SourceUpdateRule,
        build_active_universe_job_fanout,
    )
    from services.source_ingestion.connectors.base import SourceConnector, SourceEvidenceError
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    cid, ds = "tw-taifex-futures-options-chip", "taifex_ssf_contracts"
    now_tpe = datetime.fromisoformat("2026-12-26T08:25:00+08:00")
    started_iso = now_tpe.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    finished_iso = (now_tpe + timedelta(minutes=2)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    snap_1224 = _preflight_snapshot("2026-12-24", calendar_day="2026-12-26")
    prepare_body = _deploy_script_text().split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]

    def _ssf_payload(underlyings: list[str], months: list[str], *, include_contracts: bool = True) -> dict[str, Any]:
        margins, market, units = [], [], {}
        for idx, u in enumerate(underlyings):
            code = f"{chr(65 + idx // 26)}{chr(65 + idx % 26)}F"
            units[code[:2]] = {"underlying_code": u, "unit": 2000, "is_etf": False}
            if not include_contracts:
                continue
            margins.append({
                "Date": "20261224", "Contract": code, "ContractName": f"S-{u}",
                "UnderlyingSecurityCode": u, "GroupLevel": "級距1",
                "ClearingMarginRate": "10.00%", "MaintenanceMarginRate": "10.35%", "InitialMarginRate": "13.50%",
            })
            for month in months:
                market.append({
                    "Date": "20261224", "Contract": code, "ContractMonth(Week)": month,
                    "TradingSession": "一般", "SettlementPrice": str(100 + idx), "Volume": "10", "OpenInterest": "5",
                })
        return {
            "SingleStockFuturesMargining": margins,
            "SingleStockFuturesETFMargining": [],
            "DailyMarketReportFut": market or [{"Date": "20261224", "Contract": "AAF", "ContractMonth(Week)": months[0], "TradingSession": "一般", "SettlementPrice": "100", "Volume": "1", "OpenInterest": "1"}],
            "FinalSettlementPriceSSF": [],
            "stockLists": units,
        }

    def _prepare(symbols_csv: str) -> tuple[dict[str, Any], dict[str, Any]]:
        posted: list[dict[str, Any]] = []

        def _urlopen(req, *, timeout=30.0):
            body = json.loads(req.data.decode("utf-8")) if req.data else {}
            posted.append({"path": urllib.parse.urlparse(req.full_url).path, "body": body})
            resp = MagicMock()
            if req.full_url.endswith("/frontier"):
                resp.__enter__.return_value.read.return_value = b'{"frontier":[]}'
            elif req.full_url.endswith("/active-universe/schedule"):
                cs = [str(m["symbol"]) for m in (body.get("members") or [])]
                resp.__enter__.return_value.read.return_value = json.dumps({"enqueued_items": [{"frontier_id": "fr-ssf-1", "connector_id": cid, "job_parameters": {"dataset": ds, "contracts": cs, "run_date": body.get("run_date")}}]}).encode("utf-8")
            else:
                resp.__enter__.return_value.read.return_value = b"{}"
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            proc = _exec_embedded_python(
                prepare_body, [cid, ds, symbols_csv],
                env={"SOURCE_INGEST_API_URL": "http://prepare.test", "SOURCE_INGEST_CONTROLLER_TOKEN": "t"},
                label="ssf-prepare", fixed_now=started_iso,
            )
        assert proc.returncode == 0, proc.stderr
        conn_post = next(p["body"] for p in posted if p["path"].endswith("/connectors"))
        sched_post = next(p["body"] for p in posted if p["path"].endswith("/active-universe/schedule"))
        return conn_post, sched_post

    def _verify_and_preflight(label: str, symbols_csv: str, rec_meta: dict[str, Any], *, expect_ok: bool, normalized_count: int = 1, source_id: str | None = None) -> None:
        case_dir = tmp_path / label
        case_dir.mkdir()
        eff_sid = source_id or (
            f"tw-taifex:{ds}:::tomb"
            if (rec_meta.get("normalized_row") or {}).get("tombstone")
            else f"tw-taifex:{ds}:AAF:202701:abc"
        )
        proc = _run_embedded_readback_verifier(
            case_dir, started=started_iso, record_meta=rec_meta, symbols=symbols_csv,
            freshness_payload={"last_success_at": finished_iso},
            normalized_count=normalized_count,
            source_id=eff_sid,
        )
        rb = {"connectors": [{
            "connector_id": cid,
            "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-ssf-1", "finished_at": finished_iso, "normalized_count": normalized_count}, "source_timestamp_status": "valid", "status": "fresh"},
            "latest_source_record": {
                "source_id": eff_sid, "status": "normalized",
                "metadata": {"dataset": ds, "schema_hash": "tw_taifex_ssf_contracts.v1", **rec_meta},
                "provenance": {"source_ingest_run_id": "run-ssf-1", "dataset": ds, "schema_hash": "tw_taifex_ssf_contracts.v1"},
            },
        }]}
        pf = _run_preflight_script(False, now_tpe, snap_1224, profile=(cid, ds), readback=rb, active_symbols=symbols_csv)
        if expect_ok:
            assert proc.returncode == 0, proc.stderr
            assert (pf["status"], pf["reason"], pf["session_date"]) == ("skipped", "weekend", "2026-12-24"), pf
        else:
            assert proc.returncode != 0 and "outside active scope" in proc.stderr, proc.stderr
            assert (pf["status"], pf["reason"], pf["session_date"]) == ("proceed", "coverage_incomplete", "2026-12-24"), pf

    def _check_case(label: str, count: int, months: list[str], *, include_contracts: bool = True) -> list[Any]:
        syms = [f"{2300 + i}.TW" for i in range(count)]
        bare = [f"{2300 + i}" for i in range(count)]
        symbols_csv = ",".join(syms)
        conn_post, sched_post = _prepare(symbols_csv)
        assert conn_post["fetch"]["max_records"] == 5000
        assert conn_post["fetch"]["adapter_config"]["contracts"] == bare
        assert [m["symbol"] for m in sched_post["members"]] == bare
        fanout = build_active_universe_job_fanout(
            [ActiveUniverseMember(**{k: v for k, v in m.items() if k != "venue"}) for m in sched_post["members"]],
            rules=[SourceUpdateRule(**r) for r in sched_post["rules"]],
            run_date=sched_post["run_date"],
            default_max_symbols_per_job=sched_post["default_max_symbols_per_job"],
        )
        assert len(fanout["jobs"]) == 1 and fanout["jobs"][0]["batch_count"] == 1
        assert fanout["jobs"][0]["contracts"] == bare
        payload = _ssf_payload(bare, months, include_contracts=include_contracts)
        fetch = {**conn_post["fetch"], "request": {**conn_post["fetch"]["request"], "payload": payload}}
        recs = execute_provider_owned_adapter(
            connector=SourceConnector.from_dict(conn_post["connector"]),
            fetch=fetch, trace_id=f"ssf-{label}",
            job_parameters=fanout["jobs"][0],
        )
        _verify_and_preflight(label, symbols_csv, dict(recs[0].metadata), expect_ok=True, normalized_count=len(recs))
        return list(recs)

    # Case 1: 21 underlyings x 5 months = 105 rows (plus 20x5=100 control & capped refusal).
    recs_105 = _check_case("ssf_21x5", 21, ["202701", "202702", "202703", "202704", "202705"])
    assert len(recs_105) == 105 and {r.metadata["underlying_code"] for r in recs_105} == {f"{2300 + i}" for i in range(21)}
    recs_100 = _check_case("ssf_20x5", 20, ["202701", "202702", "202703", "202704", "202705"])
    assert len(recs_100) == 100
    conn_21, _ = _prepare(",".join(f"{2300 + i}.TW" for i in range(21)))
    with pytest.raises(SourceEvidenceError, match="refusing to truncate"):
        execute_provider_owned_adapter(
            connector=SourceConnector.from_dict(conn_21["connector"]),
            fetch={
                **conn_21["fetch"],
                "max_records": 100,
                "adapter_config": {**conn_21["fetch"]["adapter_config"], "max_records": 100},
                "request": {**conn_21["fetch"]["request"], "payload": _ssf_payload([f"{2300 + i}" for i in range(21)], ["202701", "202702", "202703", "202704", "202705"])},
            },
            trace_id="ssf-21x5-capped",
        )

    # Case 2: 51 underlyings x 1 month = 51 rows in 1 single job (never split 50+1).
    recs_51 = _check_case("ssf_51x1", 51, ["202701"])
    assert len(recs_51) == 51 and {r.metadata["underlying_code"] for r in recs_51} == {f"{2300 + i}" for i in range(51)}

    # Case 3: Legitimate 2-underlying no-contract tombstone.
    recs_tomb = _check_case("ssf_tombstone", 2, ["202701"], include_contracts=False)
    assert len(recs_tomb) == 1 and recs_tomb[0].metadata["normalized_row"]["tombstone"] is True

    # Case 4: Multi-symbol negative proofs (no snapshot_scope, missing/empty scoped snapshot_scope).
    for neg_label, neg_meta in (
        ("neg_single_no_scope", {"date": "2026-12-24", "underlying_code": "2330"}),
        ("neg_scoped_missing", {"date": "2026-12-24", "underlying_code": "2330", "snapshot_scope_mode": "scoped"}),
        ("neg_scoped_empty", {"date": "2026-12-24", "underlying_code": "2330", "snapshot_scope_mode": "scoped", "snapshot_scope": []}),
    ):
        _verify_and_preflight(neg_label, "2330.TW,2317.TW", neg_meta, expect_ok=False)


def test_ssf_full_job_1225_0649_delayed_and_catchup_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Full-job replay across 12/25 06:49 pre-pub, delayed (in/past tolerance), and 12/26 catchup."""
    from types import SimpleNamespace
    from services.source_ingestion.active_universe import build_active_universe_job_fanout
    from services.source_ingestion.api_models import ActiveUniverseScheduleRequest
    from services.source_ingestion.connectors import taiwan_official
    from services.source_ingestion.connectors.base import SourceConnector
    from services.source_ingestion.daily_bars_store import keyed_dataset_store
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter, _iter_normalized_rows
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    cid, ds = "tw-taifex-futures-options-chip", "taifex_ssf_contracts"
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    monkeypatch.setattr(taiwan_official, "open_external_url", lambda *a, **kw: pytest.fail("unexpected external fetch"))
    prepare_body = _deploy_script_text().split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]

    def _payload(trade_date: str) -> dict[str, Any]:
        d = trade_date.replace("-", "")
        return {
            "SingleStockFuturesMargining": [{"Contract": "AAF", "UnderlyingSecurityCode": "2330", "Date": d}],
            "SingleStockFuturesETFMargining": [],
            "DailyMarketReportFut": [{
                "Date": d, "Contract": "AAF", "ContractMonth(Week)": "202701",
                "TradingSession": "一般", "SettlementPrice": "1000", "Volume": "10", "OpenInterest": "5",
            }],
            "FinalSettlementPriceSSF": [],
            "stockLists": {"AA": {"unit": 2000, "underlying_code": "2330"}},
        }

    def _prepare(now_utc_iso: str) -> tuple[dict[str, Any], dict[str, Any]]:
        posted: list[dict[str, Any]] = []

        def _urlopen(req, *, timeout=30.0):
            body = json.loads(req.data.decode("utf-8")) if req.data else {}
            posted.append({"path": urllib.parse.urlparse(req.full_url).path, "body": body})
            resp = MagicMock()
            if req.full_url.endswith("/frontier"):
                resp.__enter__.return_value.read.return_value = b'{"frontier":[]}'
            elif req.full_url.endswith("/active-universe/schedule"):
                cs = [str(m["symbol"]) for m in (body.get("members") or [])]
                resp.__enter__.return_value.read.return_value = json.dumps({"enqueued_items": [{"frontier_id": "fr-ssf-1", "connector_id": cid, "job_parameters": {"dataset": ds, "contracts": cs, "run_date": body.get("run_date")}}]}).encode("utf-8")
            else:
                resp.__enter__.return_value.read.return_value = b"{}"
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            proc = _exec_embedded_python(
                prepare_body, [cid, ds, "2330.TW"],
                env={"SOURCE_INGEST_API_URL": "http://prepare.test", "SOURCE_INGEST_CONTROLLER_TOKEN": "t"},
                label="ssf-full-job-prepare", fixed_now=now_utc_iso,
            )
        assert proc.returncode == 0, proc.stderr
        return (
            next(p["body"] for p in posted if p["path"].endswith("/connectors")),
            next(p["body"] for p in posted if p["path"].endswith("/active-universe/schedule")),
        )

    cases = [
        ("prepub_1225_0649", "2026-12-25T06:49:00+08:00", "2026-12-23", "2026-12-23", True, ("skipped", "holiday")),
        ("delayed_in_tol_1225_0655", "2026-12-25T06:55:00+08:00", "2026-12-24", "2026-12-23", True, None),
        ("delayed_late_1226_0825", "2026-12-26T08:25:00+08:00", "2026-12-24", "2026-12-23", False, None),
        ("catchup_1226_0825", "2026-12-26T08:25:00+08:00", "2026-12-24", "2026-12-24", True, ("skipped", "weekend")),
    ]
    for label, now_str, expected_req, prov_date, verify_ok, second_pf in cases:
        case_dir = tmp_path / label
        store_root = case_dir / "store"
        store_root.mkdir(parents=True)
        monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(store_root))
        now_tpe = datetime.fromisoformat(now_str)
        started_iso = now_tpe.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        finished_iso = (now_tpe + timedelta(minutes=2)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        snap = _preflight_snapshot("2026-12-24", calendar_day=now_tpe.date().isoformat())

        pf1 = _run_preflight_script(False, now_tpe, snap, profile=(cid, ds), readback={"connectors": []}, active_symbols="2330.TW")
        assert (pf1["status"], pf1["reason"], pf1["session_date"]) == ("proceed", "dataset_missing", expected_req), (label, pf1)

        conn_post, sched_post = _prepare(started_iso)
        assert sched_post["run_date"] == expected_req, (label, sched_post["run_date"])
        req = ActiveUniverseScheduleRequest(
            members=sched_post["members"], rules=sched_post["rules"],
            run_date=sched_post["run_date"], default_max_symbols_per_job=sched_post["default_max_symbols_per_job"],
            enqueue=True,
        )
        job, = build_active_universe_job_fanout(
            [m.to_domain() for m in req.members], rules=[r.to_domain() for r in req.rules],
            run_date=req.run_date, default_max_symbols_per_job=req.default_max_symbols_per_job,
        )["jobs"]
        assert job["run_date"] == expected_req

        connector = SourceConnector.from_dict(conn_post["connector"])
        fetch = {**conn_post["fetch"], "request": {**conn_post["fetch"]["request"], "payload": _payload(prov_date)}}
        recs = execute_provider_owned_adapter(connector=connector, fetch=fetch, trace_id=label, job_parameters=job)
        manifest = MarketDataStorageWriter(store_root).write_run(
            result=SimpleNamespace(records=recs, run=SimpleNamespace(ingest_run_id="run-ssf-1")),
            connector=connector,
        )
        for refs in (manifest.raw_refs, manifest.normalized_refs):
            ref, = refs
            assert ref["date"] == prov_date and Path(ref["uri"]).parent.name == f"date={prov_date}"
            row, = list(_iter_normalized_rows(Path(ref["uri"])))
            assert row["metadata"]["ingest_job"]["run_date"] == expected_req
            assert row["metadata"]["date"] == row["metadata"]["normalized_row"]["date"] == prov_date
            assert "as_of_date" not in row["metadata"]
        kstore = keyed_dataset_store(store_root, ds)
        assert kstore is not None and kstore.read_manifest(prov_date) is not None
        if prov_date != expected_req:
            assert kstore.read_manifest(expected_req) is None

        vdir = case_dir / "verify"
        vdir.mkdir()
        verdict_path = case_dir / "verdict.json"
        monkeypatch.setenv("BOUNDED_REFRESH_VERDICT_PATH", str(verdict_path))
        proc = _run_embedded_readback_verifier(
            vdir, started=started_iso, record_meta=dict(recs[0].metadata), symbols="2330.TW",
            freshness_payload={"last_success_at": finished_iso}, normalized_count=len(recs),
            storage_refs=manifest.to_dict(),
        )
        assert (proc.returncode == 0) is verify_ok, (label, proc.stderr, proc.stdout)
        if label == "delayed_in_tol_1225_0655":
            assert json.loads(verdict_path.read_text(encoding="utf-8"))["status"] == "not_yet_published"
        elif label == "delayed_late_1226_0825":
            assert "provider_publication_late" in proc.stderr
        if second_pf is not None:
            rb = {"connectors": [{
                "connector_id": cid,
                "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-ssf-1", "finished_at": finished_iso, "normalized_count": len(recs)}, "source_timestamp_status": "valid", "status": "fresh"},
                "latest_source_record": {
                    "source_id": f"tw-taifex:{ds}:AAF:202701:abc", "status": "normalized",
                    "metadata": {"dataset": ds, "schema_hash": "tw_taifex_ssf_contracts.v1",
                                 "raw_storage_refs": list(manifest.raw_refs), **dict(recs[0].metadata)},
                    "provenance": {"source_ingest_run_id": "run-ssf-1", "dataset": ds, "schema_hash": "tw_taifex_ssf_contracts.v1"},
                },
            }]}
            rb["connectors"][0]["freshness"]["latest_run"] = {
                "ingest_run_id": "run-ssf-1", "normalized_count": len(recs), "status": "completed"}
            stored_receipts = [{"connector_id": cid, "ingest_run_id": "run-ssf-1", "status": "completed",
                                "typed_failure": None, "normalized_count": len(recs), "storage_refs": manifest.to_dict(),
                                **_RECEIPT_TIME, "finished_at": finished_iso}]
            pf2 = _run_preflight_script(False, now_tpe, snap, profile=(cid, ds), readback=rb, receipts=stored_receipts,
                                        active_symbols="2330.TW")
            assert (pf2["status"], pf2["reason"], pf2["session_date"]) == (*second_pf, expected_req), (label, pf2)


def test_ssf_completeness_truncation_tombstone_and_date_conflicts(tmp_path: Path) -> None:
    """Reject frozen-base 100/105, sliced counts, invalid tombstones, and date conflicts; accept valid shapes."""
    cid, ds = "tw-taifex-futures-options-chip", "taifex_ssf_contracts"
    now_tpe = datetime.fromisoformat("2026-12-26T08:25:00+08:00")
    started_iso = now_tpe.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    finished_iso = (now_tpe + timedelta(minutes=2)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap_1224 = _preflight_snapshot("2026-12-24", calendar_day="2026-12-26")

    def _check(label: str, symbols_csv: str, nr: dict[str, Any], stored: int, *, expect_ok: bool, top_date: str = "2026-12-24", sid_override: str | None = None) -> None:
        meta = {"date": top_date, "underlying_code": nr.get("underlying_code", ""), "normalized_row": nr}
        vdir = tmp_path / label
        vdir.mkdir()
        sid = sid_override if sid_override is not None else (
            f"tw-taifex:{ds}:::tomb" if nr.get("tombstone") else f"tw-taifex:{ds}:QFF:202701:abc"
        )
        proc = _run_embedded_readback_verifier(
            vdir, started=started_iso, record_meta=meta, symbols=symbols_csv,
            freshness_payload={"last_success_at": finished_iso}, normalized_count=stored, source_id=sid,
        )
        rb = {"connectors": [{
            "connector_id": cid,
            "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-ssf-1", "finished_at": finished_iso, "normalized_count": stored}, "source_timestamp_status": "valid", "status": "fresh"},
            "latest_source_record": {
                "source_id": sid, "status": "normalized",
                "metadata": {"dataset": ds, "schema_hash": "tw_taifex_ssf_contracts.v1", **meta},
                "provenance": {"source_ingest_run_id": "run-ssf-1", "dataset": ds, "schema_hash": "tw_taifex_ssf_contracts.v1"},
            },
        }]}
        pf = _run_preflight_script(False, now_tpe, snap_1224, profile=(cid, ds), readback=rb, active_symbols=symbols_csv)
        if expect_ok:
            assert proc.returncode == 0, (label, proc.stderr)
            assert (pf["status"], pf["reason"], pf["session_date"]) == ("skipped", "weekend", "2026-12-24"), (label, pf)
        else:
            assert proc.returncode != 0, (label, proc.stdout, proc.stderr)
            assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), (label, pf)

    s21 = [f"{2300 + i}" for i in range(21)]
    csv21 = ",".join(f"{s}.TW" for s in s21)
    # Frozen-base 100/105 (scope=21, cids=100, missing observed/record_count) must proceed & fail verifier.
    _check("frozen_100_of_105", csv21, {
        "date": "2026-12-24", "underlying_code": "2300", "snapshot_scope_mode": "scoped",
        "snapshot_scope": s21, "snapshot_contract_ids": [f"ssf:A{i}:202701" for i in range(100)],
    }, 100, expect_ok=False)
    # Sliced 100/105 (record_count=105, cids=105, stored=100) must proceed & fail verifier.
    _check("sliced_100_of_105", csv21, {
        "date": "2026-12-24", "underlying_code": "2300", "snapshot_scope_mode": "scoped",
        "snapshot_scope": s21, "snapshot_observed_underlyings": s21, "snapshot_empty_underlyings": [],
        "snapshot_contract_ids": [f"ssf:A{i}:202701" for i in range(105)],
        "snapshot_record_count": 105, "snapshot_market_date": "2026-12-24",
    }, 100, expect_ok=False)
    # Valid mixed coverage (2330 has 1 contract, 2317 legitimately empty).
    _check("mixed_ok", "2330.TW,2317.TW", {
        "date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701",
        "snapshot_scope_mode": "scoped",
        "snapshot_scope": ["2317", "2330"], "snapshot_observed_underlyings": ["2330"],
        "snapshot_empty_underlyings": ["2317"], "snapshot_contract_ids": ["ssf:QFF:202701"],
        "snapshot_contracts": ["QFF"], "snapshot_contract_underlyings": {"QFF": "2330"},
        "snapshot_record_count": 1, "snapshot_market_date": "2026-12-24",
    }, 1, expect_ok=True)
    # Valid 2-symbol tombstone.
    valid_tomb = {
        "date": "2026-12-24", "underlying_code": "", "tombstone": True, "kind": "stock_future_tombstone",
        "snapshot_scope_mode": "scoped", "snapshot_scope": ["2317", "2330"],
        "snapshot_observed_underlyings": [], "snapshot_empty_underlyings": ["2317", "2330"],
        "snapshot_contract_ids": [], "snapshot_contracts": [], "snapshot_contract_underlyings": {},
        "snapshot_record_count": 1, "snapshot_market_date": "2026-12-24",
    }
    _check("tomb_ok", "2330.TW,2317.TW", valid_tomb, 1, expect_ok=True)
    # Invalid tombstones & date conflict.
    for label, patch_nr, stored in (
        ("tomb_no_mdate", {k: v for k, v in valid_tomb.items() if k != "snapshot_market_date"}, 1),
        ("tomb_bad_mdate", {**valid_tomb, "snapshot_market_date": "2026-12-23"}, 1),
        ("tomb_nonempty_cids", {**valid_tomb, "snapshot_contract_ids": ["ssf:QFF:202701"]}, 1),
        ("tomb_wrong_count", valid_tomb, 2),
        ("tomb_missing_emp", {**valid_tomb, "snapshot_empty_underlyings": ["2330"]}, 1),
        ("tomb_bad_kind", {**valid_tomb, "kind": "stock_future"}, 1),
    ):
        _check(label, "2330.TW,2317.TW", patch_nr, stored, expect_ok=False)
    _check("mdate_conflict", "2330.TW,2317.TW", {
        "date": "2026-12-24", "underlying_code": "2330", "snapshot_scope_mode": "scoped",
        "snapshot_scope": ["2317", "2330"], "snapshot_observed_underlyings": ["2330"],
        "snapshot_empty_underlyings": ["2317"], "snapshot_contract_ids": ["ssf:QFF:202701"],
        "snapshot_record_count": 1, "snapshot_market_date": "2026-12-23",
    }, 1, expect_ok=False)


def test_offline_worst_case_external_request_ceilings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Count exact worst-case external requests routed through SourceProvisioningReconciler._fetch_for_requirement."""
    from collections import Counter
    from types import SimpleNamespace
    from services.foundation import DeadLetterQueue
    from services.source_ingestion import finmind_broker_backfill as fbb
    from services.source_ingestion.configured import ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore, JsonlConnectorScheduleStore
    from services.source_ingestion.connectors import finmind_taiwan, taiwan_official
    from services.source_ingestion.ingest_manager import IngestManager
    from services.source_ingestion.persona_source_reconciler import SourceProvisioningReconciler, chip_profile_provider
    from services.source_ingestion.scheduler import IngestionScheduler, JsonlIngestScheduleStore

    monkeypatch.setattr(taiwan_official.time, "sleep", lambda _: None)

    def _run_scheduler_count(label: str, connector, fetch_cfg: dict[str, Any], job_params: dict[str, Any]) -> None:
        sdir = tmp_path / label
        sdir.mkdir()
        manager = IngestManager()
        manager.register_connector(connector)
        sched_store = JsonlIngestScheduleStore(sdir / "sched.jsonl")
        conn_store = JsonlConfiguredConnectorStore(sdir / "connectors.jsonl")
        conn_store.upsert_config(connector, fetch_cfg)
        scheduler = IngestionScheduler(
            manager=manager, store=sched_store, dead_letter_queue=DeadLetterQueue(sdir / "dlq.jsonl"),
        )
        assert scheduler.max_attempts == 2
        fetcher = ConfiguredConnectorFetcher(conn_store)
        res = scheduler.run_once(
            connector_id=connector.connector_id,
            fetch_batch=lambda wm: fetcher.fetch_batch(connector.connector_id, wm, trace_id=label, job_parameters=job_params),
            trace_id=label,
        )
        assert res.run.status == "failed", (label, res.run.status)

    rec_dir = tmp_path / "reconciler"
    rec_dir.mkdir()
    reconciler = SourceProvisioningReconciler(
        manager=IngestManager(),
        connector_store=JsonlConfiguredConnectorStore(rec_dir / "c.jsonl"),
        schedule_store=JsonlConnectorScheduleStore(rec_dir / "s.jsonl"),
    )

    # 1. All 6 single-endpoint catch-up profiles routed through _fetch_for_requirement: 6 x (1 x 3 x 2) = 36.
    single_profiles = (
        ("tw-official-twse-margin-balances", "tw_margin_short_balance"),
        ("tw-official-tpex-margin-balances", "tw_margin_short_balance"),
        ("tw-official-tpex-institutional-flow", "tw_institutional_flow"),
        ("tw-taifex-institutional-positions", "taifex_futures_chip"),
        ("tw-taifex-put-call", "taifex_options_chip"),
        ("tw-taifex-tx-daily", "taifex_tx_daily"),
    )
    single_total = 0
    for cid, ds in single_profiles:
        calls = Counter()

        def _timeout(req, **kw):
            calls[req.full_url.rsplit("/", 1)[-1]] += 1
            raise TimeoutError("offline timeout")

        monkeypatch.setattr(taiwan_official, "open_external_url", _timeout)
        prov = chip_profile_provider(cid)
        routed_fetch = reconciler._fetch_for_requirement(
            prov.fetch_config(), connector_id=cid, requirement=SimpleNamespace(dataset=ds),
        )
        _run_scheduler_count(cid, prov.connector(), routed_fetch, {"dataset": ds})
        assert sum(calls.values()) == 6 and len(calls) == 1, (cid, dict(calls))
        single_total += sum(calls.values())
    assert single_total == 36

    # 2. TAIFEX SSF routed through _fetch_for_requirement: 5 endpoints x 3 official x 2 scheduler = 30 (combined 66).
    ssf_calls = Counter()
    ok_ssf_body = {
        "SingleStockFuturesMargining": b'[{"Contract":"AAF","UnderlyingSecurityCode":"2330","Date":"20261224"}]',
        "SingleStockFuturesETFMargining": b"[]",
        "DailyMarketReportFut": b'[{"Date":"20261224","Contract":"AAF","ContractMonth(Week)":"202701","TradingSession":"\\u4e00\\u822c","SettlementPrice":"1000"}]',
        "FinalSettlementPriceSSF": b"[]",
    }

    def _ssf_net(req, **kw):
        import io
        name = req.full_url.rsplit("/", 1)[-1]
        ssf_calls[name] += 1
        if name == "stockLists" or ssf_calls[name] % 3:
            raise TimeoutError("offline timeout")
        return io.BytesIO(ok_ssf_body[name])

    monkeypatch.setattr(taiwan_official, "open_external_url", _ssf_net)
    ssf_prov = taiwan_official.TaifexDerivativesChipAdapter(
        connector_id="tw-taifex-futures-options-chip", dataset="taifex_ssf_contracts", contracts=("2330",), max_records=5000,
    )
    ssf_fetch = reconciler._fetch_for_requirement(
        ssf_prov.fetch_config(), connector_id="tw-taifex-futures-options-chip",
        requirement=SimpleNamespace(dataset="taifex_ssf_contracts"),
    )
    _run_scheduler_count("ssf", ssf_prov.connector(), ssf_fetch, {"dataset": "taifex_ssf_contracts", "contracts": ["2330"]})
    assert len(ssf_calls) == 5 and set(ssf_calls.values()) == {6} and sum(ssf_calls.values()) == 30, dict(ssf_calls)
    assert single_total + sum(ssf_calls.values()) == 66

    # 3. FinMind broker general scheduler path: 25 symbols x 1 x 2 scheduler attempts = 50.
    fm_calls: list[str] = []

    def _empty_broker(self, symbol: str, date: str):
        fm_calls.append(symbol)
        return {"msg": "success", "status": 200, "data": []}, {}

    monkeypatch.setenv("FINMIND_API_TOKEN", "offline-test-token")
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "finmind_data"))
    monkeypatch.setattr(finmind_taiwan.FinMindLiveFetcher, "fetch_broker_report", _empty_broker)
    fm_prov = finmind_taiwan.FinMindTaiwanBrokerDailyReportAdapter(connector_id="tw-finmind-broker-daily-report")
    fm_syms = [f"{2300 + i}" for i in range(25)]
    _run_scheduler_count(
        "finmind_25", fm_prov.connector(),
        {**fm_prov.fetch_config(), "max_records": 500, "request": {"dataset": "tw_broker_top", "symbols": fm_syms}},
        {"dataset": "tw_broker_top", "symbols": fm_syms, "run_date": "2026-12-24"},
    )
    assert len(fm_calls) == 50, len(fm_calls)

    # 4. FinMind broker whole-market per-symbol offline simulation (fake clock): 480s->297<=320, 2400s->1577<=1600.
    class _FakeClock:
        def __init__(self):
            self.t = 0.0
        def now(self):
            return datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc) + timedelta(seconds=self.t)
        def monotonic(self):
            return self.t
        def sleep(self, s):
            self.t += s

    class _CountingFetcher(finmind_taiwan.FinMindLiveFetcher):
        def __init__(self):
            super().__init__()
            self.count = 0
        def resolve_token(self):
            return "offline-test-token"
        def fetch_broker_report(self, symbol: str, day: str):
            self.count += 1
            return {"status": 200, "data": [
                {"stock_id": symbol, "date": day, "securities_trader": "甲", "buy": 1000, "sell": 0},
                {"stock_id": symbol, "date": day, "securities_trader": "乙", "buy": 0, "sell": 1000},
            ]}, {"http_status": 200}

    universe = {f"{1101 + i}" for i in range(2000)}
    for wall, ceiling in ((480.0, 320), (2400.0, 1600)):
        clk = _FakeClock()
        f = _CountingFetcher()
        monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / f"wm_budget_{int(wall)}"))
        res = fbb.run_whole_market_session(
            market_data_root=tmp_path / f"wm_{int(wall)}", trade_date="2026-12-24", fetcher=f,
            expected_symbols=universe, now=clk.now, monotonic=clk.monotonic, sleep=clk.sleep,
            max_wall_seconds=wall,
        )
        assert res["requests_made"] == f.count <= ceiling, (wall, res["requests_made"], ceiling)


def test_r1_cross_boundary_session_selection_clock_propagation(tmp_path: Path) -> None:
    """Codex2 R1 Finding 1: preflight at 12/25 06:49:59 vs refresh_started_at 06:50:00 keeps 2026-12-23."""
    script = _deploy_script_text()
    prepare_body = script.split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]
    selected_at = "2026-12-24T22:49:59Z"  # 2026-12-25 06:49:59+08:00
    started_at = "2026-12-24T22:50:00Z"   # 2026-12-25 06:50:00+08:00 (past 06:50 boundary!)
    snap = _preflight_snapshot("2026-12-24", calendar_day="2026-12-25")
    pf = _run_preflight_script(
        False, datetime.fromisoformat(selected_at), snap,
        profile=("tw-taifex-futures-options-chip", "taifex_ssf_contracts"), readback={"connectors": []}, active_symbols="2330.TW",
    )
    assert (pf["status"], pf["session_date"]) == ("proceed", "2026-12-23"), pf

    for server_run_date, expect_ok in (("2026-12-23", True), ("2026-12-24", False)):
        posted = []
        def _urlopen(req, *, timeout=30.0, _rd=server_run_date):
            body = json.loads(req.data.decode("utf-8")) if req.data else {}
            posted.append({"path": urllib.parse.urlparse(req.full_url).path, "body": body})
            resp = MagicMock()
            if req.full_url.endswith("/frontier"):
                resp.__enter__.return_value.read.return_value = b'{"frontier":[]}'
            elif req.full_url.endswith("/active-universe/schedule"):
                payload = {"enqueued_items": [{"frontier_id": "fr-ssf-cross", "connector_id": "tw-taifex-futures-options-chip", "job_parameters": {"dataset": "taifex_ssf_contracts", "contracts": ["2330"], "run_date": _rd}}]}
                resp.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
            else:
                resp.__enter__.return_value.read.return_value = b"{}"
            return resp
        with patch("urllib.request.urlopen", side_effect=_urlopen):
            proc = _exec_embedded_python(
                prepare_body, ["tw-taifex-futures-options-chip", "taifex_ssf_contracts", "2330.TW"],
                env={"SOURCE_INGEST_API_URL": "http://prepare.test", "SOURCE_INGEST_CONTROLLER_TOKEN": "t", "SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT": selected_at},
                label="r1-prepare-cross", fixed_now=started_at,
            )
        sched_post = next(p["body"] for p in posted if p["path"].endswith("/active-universe/schedule"))
        assert sched_post["run_date"] == "2026-12-23"
        assert (proc.returncode == 0) is expect_ok, (server_run_date, proc.stderr)

    # Shell wiring check: run extracted bounded-refresh clock flow with stub date advancing 06:49:59 -> 06:50:00.
    assert 'local bounded_session_selected_at="${SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT:-${PANTHEON_REFRESH_PREFLIGHT_NOW:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}}"' in script
    assert '-e SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT="${bounded_session_selected_at}"' in script
    fn_start = script.index("execute_bounded_source_refresh_entrypoint() {")
    fn_end = script.index("\nassert_bff_source_sha() {", fn_start)
    shell_log = tmp_path / "clock_trace.log"
    clock_state = tmp_path / "clock_count"
    clock_state.write_text("0", encoding="utf-8")
    harness = f"""set -euo pipefail
export SOURCE_INGEST_BOUNDED_CONNECTOR_ID="tw-taifex-futures-options-chip"
export SOURCE_INGEST_BOUNDED_DATASET="taifex_ssf_contracts"
export SOURCE_INGEST_BOUNDED_RUN_TIMEOUT_SECONDS="30"
export SOURCE_INGEST_API_URL="http://127.0.0.1:18097"
export PANTHEON_DEV_COMPOSE_PROFILES="source-ingest-scheduler"
export GIT_SHA="gitsha1"
LOG="{shell_log}"
CFILE="{clock_state}"
date() {{
  if [[ "${{1:-}}" == "-u" ]]; then
    n="$(cat "$CFILE")"; echo $((n + 1)) > "$CFILE"
    if (( n == 0 )); then echo "{selected_at}"; else echo "{started_at}"; fi
  else command date "$@"; fi
}}
info() {{ :; }}
error() {{ echo "$*" >&2; exit 1; }}
sleep() {{ :; }}
validate_source_refresh_profile() {{ :; }}
curl_with_retry() {{ :; }}
resolve_bounded_source_refresh_active_symbols() {{ SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS="2330.TW"; }}
check_taiwan_refresh_preflight() {{ echo "PREFLIGHT=$bounded_session_selected_at" >> "$LOG"; echo '{{"status":"proceed","reason":"dataset_missing","session_date":"2026-12-23"}}'; }}
recover_bounded_source_refresh_dlq() {{ :; }}
prepare_bounded_source_refresh_dataset() {{ echo "PREPARE=$bounded_session_selected_at" >> "$LOG"; }}
manage_source_ingest_refresh_runtime() {{ :; }}
remove_source_ingest_compose_leftovers() {{ :; }}
verify_source_ingest_container_counts() {{ :; }}
wait_for_bounded_source_refresh_service() {{ :; }}
verify_bounded_source_refresh_readback() {{ echo "VERIFY_ARG=$1 SELECTED=$bounded_session_selected_at" >> "$LOG"; }}
docker() {{
  case "$*" in
    "compose -p pantheon -f docker-compose.yml ps -q source-ingest") echo cid-src ;;
    "inspect --format {{{{.Image}}}} cid-src") echo sha256:{'a' * 64} ;;
    "compose -p pantheon -f docker-compose.yml images -q source-ingest") echo {'a' * 64} ;;
    "inspect --format {{{{json .Config.Env}}}} cid-src") echo '["A=1"]' ;;
    "compose -p pantheon -f docker-compose.yml ps --status running -q "*) echo steady-1 ;;
    "inspect --format {{{{json .Config.Env}}}} steady-1") echo '["PANTHEON_TENANT_ID=t","PANTHEON_ENV=dev","GIT_SHA=gitsha1","SOURCE_INGEST_CONTROLLER_MODE=reconcile_only"]' ;;
    "compose -p pantheon -f docker-compose.yml build "*) : ;;
    "inspect --format {{{{.Id}}}} pantheon-source-ingest-agora-projector:latest") echo img-p ;;
    "inspect --format "*image.revision*" img-p") echo gitsha1 ;;
    *" run -d --no-deps "*) echo "CONTROLLER=$*" >> "$LOG" ;;
  esac
}}
{script[fn_start:fn_end]}
execute_bounded_source_refresh_entrypoint "false" "" "false"
"""
    sh_proc = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30, check=False)
    assert sh_proc.returncode == 0, sh_proc.stderr + sh_proc.stdout
    trace = shell_log.read_text(encoding="utf-8")
    assert f"PREFLIGHT={selected_at}" in trace, trace
    assert f"PREPARE={selected_at}" in trace, trace
    assert f"SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT={selected_at}" in trace, trace
    assert f"VERIFY_ARG={started_at} SELECTED={selected_at}" in trace, trace

    # Terminal verifier accepts 12/23 with fresh receipt (>=06:50:00) and rejects stale receipt (<06:50:00).
    meta_1223 = {"date": "2026-12-23", "underlying_code": "2330", "contract_id": "ssf:QFF:202701", "normalized_row": {
        "date": "2026-12-23", "price_date": "2026-12-23", "underlying_code": "2330", "contract_id": "ssf:QFF:202701",
        "snapshot_scope_mode": "scoped", "snapshot_scope": ["2330"], "snapshot_observed_underlyings": ["2330"],
        "snapshot_empty_underlyings": [], "snapshot_contract_ids": ["ssf:QFF:202701"],
        "snapshot_contracts": ["QFF"], "snapshot_contract_underlyings": {"QFF": "2330"},
        "snapshot_record_count": 1, "snapshot_market_date": "2026-12-23", "raw_market_row": {"Date": "20261223"},
    }}
    ok = _run_embedded_readback_verifier(
        tmp_path / "ok", started=started_at, selected_at=selected_at, record_meta=meta_1223,
        receipt_at_override="2026-12-24T22:50:05Z", source_id="tw-taifex:taifex_ssf_contracts:QFF:202701:abc",
    )
    assert ok.returncode == 0, ok.stderr
    stale = _run_embedded_readback_verifier(
        tmp_path / "stale", started=started_at, selected_at=selected_at, record_meta=meta_1223,
        receipt_at_override="2026-12-24T22:49:59Z", source_id="tw-taifex:taifex_ssf_contracts:QFF:202701:abc",
    )
    assert stale.returncode != 0


def test_r1_ssf_and_taifex_readback_tampering_rejected(tmp_path: Path) -> None:
    """Codex2 R1 Finding 3: raw/price/as_of date mismatch, replaced contract_id, inflated obs, and 3 TAIFEX profiles."""
    script = _deploy_script_text()
    body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script)
    now_tpe = datetime.fromisoformat("2026-12-26T08:25:00+08:00")
    started_iso = "2026-12-26T00:25:00Z"
    finished_iso = "2026-12-26T00:27:00Z"
    snap = _preflight_snapshot("2026-12-24", calendar_day="2026-12-26")

    base_nr = {
        "date": "2026-12-24", "price_date": "2026-12-24", "underlying_code": "2330",
        "contract_id": "ssf:QFF:202701", "snapshot_scope_mode": "scoped",
        "snapshot_scope": ["2330"], "snapshot_observed_underlyings": ["2330"],
        "snapshot_empty_underlyings": [], "snapshot_contract_ids": ["ssf:QFF:202701"],
        "snapshot_contracts": ["QFF"], "snapshot_contract_underlyings": {"QFF": "2330"},
        "snapshot_record_count": 1, "snapshot_market_date": "2026-12-24",
        "raw_market_row": {"Date": "20261224"},
    }
    cases = [
        ("raw_date_stale", "2330.TW", {"date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701", "normalized_row": {**base_nr, "raw_market_row": {"Date": "20261223"}}}, 1),
        ("price_date_stale", "2330.TW", {"date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701", "price_date": "2026-12-23", "normalized_row": {**base_nr, "price_date": "2026-12-23"}}, 1),
        ("as_of_date_stale", "2330.TW", {"date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701", "as_of_date": "2026-12-23", "normalized_row": base_nr}, 1),
        ("replaced_cid", "2330.TW", {"date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701", "normalized_row": {**base_nr, "snapshot_contract_ids": ["ssf:OTHER:202701"]}}, 1),
        ("one_cid_two_obs", "2330.TW,2317.TW", {"date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701", "normalized_row": {**base_nr, "snapshot_scope": ["2317", "2330"], "snapshot_observed_underlyings": ["2317", "2330"]}}, 1),
        ("two_months_one_contract_two_obs", "2330.TW,2317.TW", {"date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701", "normalized_row": {**base_nr, "snapshot_scope": ["2317", "2330"], "snapshot_observed_underlyings": ["2317", "2330"], "snapshot_contract_ids": ["ssf:QFF:202701", "ssf:QFF:202702"], "snapshot_record_count": 2}}, 2),
    ]
    for label, syms, meta, cnt in cases:
        vdir = tmp_path / label
        vdir.mkdir()
        proc = _run_embedded_readback_verifier(
            vdir, started=started_iso, record_meta=meta, symbols=syms, normalized_count=cnt,
            source_id="tw-taifex:taifex_ssf_contracts:QFF:202701:abc",
        )
        assert proc.returncode != 0, (label, proc.stdout)
        rb = {"connectors": [{
            "connector_id": "tw-taifex-futures-options-chip",
            "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-ssf-1", "finished_at": finished_iso, "normalized_count": cnt}, "source_timestamp_status": "valid", "status": "fresh"},
            "latest_source_record": {
                "source_id": "tw-taifex:taifex_ssf_contracts:QFF:202701:abc", "status": "normalized",
                "metadata": {"dataset": "taifex_ssf_contracts", "schema_hash": "tw_taifex_ssf_contracts.v1", **meta},
                "provenance": {"source_ingest_run_id": "run-ssf-1", "dataset": "taifex_ssf_contracts", "schema_hash": "tw_taifex_ssf_contracts.v1"},
            },
        }]}
        pf = _run_preflight_script(False, now_tpe, snap, profile=("tw-taifex-futures-options-chip", "taifex_ssf_contracts"), readback=rb, active_symbols=syms)
        assert pf["status"] == "proceed", (label, pf)

    # Independent ingest_job.run_date=2026-12-24 with stored/raw 2026-12-23 stays accepted for 2026-12-23.
    ok_indep = _run_embedded_readback_verifier(
        tmp_path / "indep_run_date", started="2026-12-24T22:49:59Z", selected_at="2026-12-24T22:49:59Z",
        record_meta={"date": "2026-12-23", "underlying_code": "2330", "contract_id": "ssf:QFF:202701", "ingest_job": {"run_date": "2026-12-24"}, "normalized_row": {
            **base_nr, "date": "2026-12-23", "price_date": "2026-12-23", "snapshot_market_date": "2026-12-23", "raw_market_row": {"Date": "20261223"},
        }},
        source_id="tw-taifex:taifex_ssf_contracts:QFF:202701:abc",
    )
    assert ok_indep.returncode == 0, ok_indep.stderr

    # Other 3 TAIFEX profiles: raw_row.Date mismatch, mismatched run, normalized_count=0 must all be rejected.
    for cid, ds, sh in (
        ("tw-taifex-institutional-positions", "taifex_futures_chip", "tw_taifex_futures_chip.v1"),
        ("tw-taifex-put-call", "taifex_options_chip", "tw_taifex_options_chip.v1"),
        ("tw-taifex-tx-daily", "taifex_tx_daily", "tw_taifex_tx_daily.v1"),
    ):
        for mut, meta_ov, prov_ov, cnt in (
            ("raw_stale", {"normalized_row": {"date": "2026-12-24", "raw_row": {"Date": "20261223"}}}, {}, 1),
            ("diff_run", {"normalized_row": {"date": "2026-12-24", "raw_row": {"Date": "20261224"}}}, {"source_ingest_run_id": "other-run"}, 1),
            ("zero_cnt", {"normalized_row": {"date": "2026-12-24", "raw_row": {"Date": "20261224"}}}, {}, 0),
        ):
            rb = _chip_readback_record(cid, ds, "tw-taifex", sh, "TAIFEX", "2026-12-24", observed_at=finished_iso,
                                       meta_extra=meta_ov, prov_extra=prov_ov,
                                       freshness_extra={"latest_receipt": {"ingest_run_id": "run-2026-12-24", "finished_at": finished_iso, "normalized_count": cnt}})
            pf = _run_preflight_script(False, now_tpe, snap, profile=(cid, ds), readback=rb)
            assert pf["status"] == "proceed", (cid, mut, pf)
            tdir = tmp_path / f"{cid}_{mut}"
            tdir.mkdir()
            (tdir / "receipts.json").write_text(json.dumps({"receipts": [{
                "connector_id": cid, "status": "completed", "typed_failure": None,
                "source_timestamp": finished_iso, "source_timestamp_status": "valid",
                "finished_at": finished_iso, "ingest_run_id": "run-2026-12-24", "normalized_count": cnt,
            }]}))
            (tdir / "readback.json").write_text(json.dumps(rb))
            (tdir / "projection.json").write_text("{}")
            proc = _exec_embedded_python(
                body, [cid, started_iso, str(tdir / "receipts.json"), str(tdir / "readback.json"), str(tdir / "projection.json"), "2330.TW", ds],
                env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers}, label=f"v_{cid}_{mut}",
            )
            assert proc.returncode != 0, (cid, mut, proc.stdout)


def test_r1_full_market_published_early_and_missing_listed_coverage(tmp_path: Path) -> None:
    """Codex2 R1 Finding 4: published_early 1/1321 and missing provider_listed_count must fail closed."""
    script = _deploy_script_text()
    body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script)
    cid, ds = "tw-official-twse-margin-balances", "tw_margin_short_balance"
    early_now = datetime.fromisoformat("2026-12-24T20:00:00+08:00")
    started_iso = early_now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    finished_iso = (early_now + timedelta(minutes=1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap = _preflight_snapshot("2026-12-24", calendar_day="2026-12-24")

    for label, listed, stored, expect_ok in (
        ("early_1_of_1321", 1321, 1, False),
        ("early_no_listed", None, 1321, False),
        ("early_1321_of_1321", 1321, 1321, True),
    ):
        meta: dict[str, Any] = {"dataset": ds, "schema_hash": "tw_margin_short_balance.v1", "venue": "TWSE", "date": "2026-12-24",
                                "normalized_row": {"date": "2026-12-24", "payload_raw_dates": {"Date": "1151224"}}}
        if listed is not None:
            meta["provider_listed_count"] = listed
        rb = {"connectors": [{"connector_id": cid,
            "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-e", "finished_at": finished_iso, "normalized_count": stored}, "source_timestamp_status": "valid", "status": "fresh"},
            "latest_source_record": {"source_id": f"tw-official:{ds}:TWSE:2330:1", "status": "normalized", "metadata": meta,
                                     "provenance": {"source_ingest_run_id": "run-e", "dataset": ds, "schema_hash": "tw_margin_short_balance.v1"}}}]}
        tdir = tmp_path / label
        tdir.mkdir()
        rb, rc = _with_run_evidence(rb, {"receipts": [{
            "connector_id": cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso,
            "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "run-e", "normalized_count": stored,
        }]})
        (tdir / "receipts.json").write_text(json.dumps(rc))
        (tdir / "readback.json").write_text(json.dumps(rb))
        (tdir / "projection.json").write_text("{}")
        proc = _exec_embedded_python(
            body, [cid, started_iso, str(tdir / "receipts.json"), str(tdir / "readback.json"), str(tdir / "projection.json"), "2330.TW", ds],
            env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers}, label=label,
        )
        assert (proc.returncode == 0) is expect_ok, (label, proc.stdout, proc.stderr)
        pf = _run_preflight_script(False, early_now, snap, profile=(cid, ds), readback=rb)
        assert (pf["status"] == "noop") is expect_ok, (label, pf)


def test_r1_finmind_broker_per_record_symbol_and_date_validation(tmp_path: Path) -> None:
    """Codex2 R1 Finding 5: stale 2317 record cannot pass via tampered batch refresh_coverage claiming both 12/24."""
    script = _deploy_script_text()
    body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script)
    cid, ds = "tw-finmind-broker-daily-report", "tw_broker_top"
    now_tpe = datetime.fromisoformat("2026-12-26T08:25:00+08:00")
    started_iso = "2026-12-26T00:25:00Z"
    finished_iso = "2026-12-26T00:26:00Z"
    tampered_cov = {"status": "complete", "trade_date": "2026-12-24", "covered_symbols": ["2330", "2317"], "missing_symbols": []}
    records = [
        {"connector_id": cid, "source_id": "finmind-broker-top:2330:2026-12-24:buy:a",
         "metadata": {"symbol": "2330", "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm", "refresh_coverage": tampered_cov}},
        {"connector_id": cid, "source_id": "finmind-broker-top:2317:2026-12-23:buy:b",
         "metadata": {"symbol": "2317", "trade_date": "2026-12-23", "source_ingest_run_id": "run-fm", "refresh_coverage": tampered_cov}},
    ]
    rb = {"connectors": [{"connector_id": cid,
        "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-fm", "finished_at": finished_iso}, "source_timestamp_status": "valid", "status": "fresh"},
        "latest_source_record": {"source_id": "finmind-broker-top:2330:2026-12-24:buy:a", "status": "normalized",
            "metadata": {"dataset": ds, "date": "2026-12-24", "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm"},
            "provenance": {"dataset": ds, "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm"}}}]}
    pf = _run_preflight_script(
        False, now_tpe, _preflight_snapshot("2026-12-24", calendar_day="2026-12-26"),
        profile=(cid, ds), readback=rb, source_records=records, active_symbols="2330.TW,2317.TW",
    )
    assert (pf["status"], pf["reason"], pf["missing_symbols"]) == ("proceed", "coverage_incomplete", ["2317"]), pf

    (tmp_path / "receipts.json").write_text(json.dumps({"receipts": [{
        "connector_id": cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso,
        "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "run-fm",
    }]} | {"receipts": _finmind_batch_evidence([{
        "connector_id": cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso,
        "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "run-fm",
    }], records)}))
    (tmp_path / "readback.json").write_text(json.dumps(_with_latest_batch_state(
        rb, json.loads((tmp_path / "receipts.json").read_text())["receipts"])))
    (tmp_path / "projection.json").write_text("{}")
    (tmp_path / "records.json").write_text(json.dumps({"source_records": records}))
    proc = _exec_embedded_python(
        body, [cid, started_iso, str(tmp_path / "receipts.json"), str(tmp_path / "readback.json"), str(tmp_path / "projection.json"), "2330.TW,2317.TW", ds],
        env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers, "FINMIND_SOURCE_RECORDS_PATH": str(tmp_path / "records.json")},
        label="r1-fm-verify",
    )
    assert proc.returncode != 0 and "2317" in proc.stderr, proc.stderr


def test_r2_tombstone_contract_evidence_non_ssf_missing_date_event_conflict_and_failed_receipt(tmp_path: Path) -> None:
    """Codex2 R2 Finding 2: reject tombstone contract evidence, available_time-only body-dated profiles, event_time conflicts, and failed latest_receipt."""
    from services.source_ingestion.chip_publication_schedule import CHIP_PUBLICATION_SCHEDULES

    script = _deploy_script_text()
    body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script)
    now_tpe = datetime.fromisoformat("2026-12-26T08:25:00+08:00")
    started_iso = "2026-12-26T00:25:00Z"
    finished_iso = "2026-12-26T00:26:00Z"
    snap = _preflight_snapshot("2026-12-24", calendar_day="2026-12-26")

    # 1. Real tombstone mutated with AAF:202701 contract evidence must fail both verifier and preflight.
    tomb_bad = {
        "date": "2026-12-24", "underlying_code": "", "contract_id": "ssf:AAF:202701",
        "normalized_row": {
            "date": "2026-12-24", "underlying_code": "", "tombstone": True, "kind": "stock_future_tombstone",
            "contract_id": "ssf:AAF:202701", "snapshot_scope_mode": "scoped", "snapshot_scope": ["2330"],
            "snapshot_observed_underlyings": [], "snapshot_empty_underlyings": ["2330"],
            "snapshot_contract_ids": [], "snapshot_contracts": ["AAF"],
            "snapshot_contract_underlyings": {"AAF": "2330"},
            "snapshot_record_count": 1, "snapshot_market_date": "2026-12-24",
        },
    }
    v_tomb = tmp_path / "tomb_bad"
    v_tomb.mkdir()
    sid_bad = "tw-taifex:taifex_ssf_contracts:AAF:202701:abc"
    p_tomb = _run_embedded_readback_verifier(
        v_tomb, started=started_iso, record_meta=tomb_bad, symbols="2330.TW",
        freshness_payload={"last_success_at": finished_iso}, normalized_count=1, source_id=sid_bad,
    )
    assert p_tomb.returncode != 0, p_tomb.stdout
    rb_tomb = {"connectors": [{
        "connector_id": "tw-taifex-futures-options-chip",
        "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-t", "finished_at": finished_iso, "normalized_count": 1}, "source_timestamp_status": "valid", "status": "fresh"},
        "latest_source_record": {
            "source_id": sid_bad, "status": "normalized",
            "metadata": {"dataset": "taifex_ssf_contracts", "schema_hash": "tw_taifex_ssf_contracts.v1", **tomb_bad},
            "provenance": {"source_ingest_run_id": "run-t", "dataset": "taifex_ssf_contracts", "schema_hash": "tw_taifex_ssf_contracts.v1"},
        },
    }]}
    pf_tomb = _run_preflight_script(False, now_tpe, snap, profile=("tw-taifex-futures-options-chip", "taifex_ssf_contracts"), readback=rb_tomb, active_symbols="2330.TW")
    assert pf_tomb["status"] == "proceed", pf_tomb

    # 2. Body-dated non-SSF profiles (2 TPEx + 3 TAIFEX) with ONLY available_time=2026-12-26T00:26Z must fail both.
    body_dated_non_ssf = [cid for cid, sch in CHIP_PUBLICATION_SCHEDULES.items() if sch.body_date_field is not None and cid != "tw-taifex-futures-options-chip"]
    assert len(body_dated_non_ssf) == 5
    for cid in body_dated_non_ssf:
        sch = CHIP_PUBLICATION_SCHEDULES[cid]
        ds = sch.dataset
        prof = __import__("services.source_ingestion.connector_definitions", fromlist=["TW_CHIP_REFRESH_PROFILES"]).TW_CHIP_REFRESH_PROFILES[cid]
        prefix = "tw-taifex" if prof["base"] == "tw-taifex-futures-options-chip" else "tw-official"
        venue = (prof.get("venues") or ["TAIFEX"])[0]
        rb_only_at = {"connectors": [{
            "connector_id": cid,
            "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-at", "finished_at": finished_iso, "normalized_count": 10}, "source_timestamp_status": "valid", "status": "fresh"},
            "latest_source_record": {
                "source_id": f"{prefix}:{ds}:{venue}:2330:h1", "status": "normalized",
                "metadata": {"dataset": ds, "schema_hash": prof["schema_hash"], "venue": venue, "available_time": finished_iso, "provider_listed_count": 10, "normalized_row": {}},
                "provenance": {"dataset": ds, "schema_hash": prof["schema_hash"], "source_ingest_run_id": "run-at", "available_time": finished_iso},
            },
        }]}
        pf_at = _run_preflight_script(False, now_tpe, snap, profile=(cid, ds), readback=rb_only_at, active_symbols="2330.TW")
        assert pf_at["status"] == "proceed", (cid, pf_at)
        vd = tmp_path / f"only_at_{cid}"
        vd.mkdir()
        (vd / "receipts.json").write_text(json.dumps({"receipts": [{"connector_id": cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso, "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "run-at", "normalized_count": 10}]}))
        (vd / "readback.json").write_text(json.dumps(rb_only_at))
        (vd / "projection.json").write_text("{}")
        pr_at = _exec_embedded_python(body, [cid, started_iso, str(vd / "receipts.json"), str(vd / "readback.json"), str(vd / "projection.json"), "2330.TW", ds], env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers}, label=f"r2-at-{cid}")
        assert pr_at.returncode != 0, (cid, pr_at.stdout)

    # 3. All 7 chip profiles with 2026-12-24 date + conflicting event_time=2026-12-23 must fail both.
    profiles = __import__("services.source_ingestion.chip_publication_schedule", fromlist=["OFFICIAL_CHIP_REFRESH_PROFILES"]).OFFICIAL_CHIP_REFRESH_PROFILES
    for cid, sch in CHIP_PUBLICATION_SCHEDULES.items():
        ds = sch.dataset
        prof = profiles[cid]
        prefix = "tw-taifex" if prof["base"] == "tw-taifex-futures-options-chip" else "tw-official"
        venue = (prof.get("venues") or ["TAIFEX"])[0]
        extra_meta = (
            {"underlying_code": "2330", "contract_id": "ssf:QFF:202701", "normalized_row": {
                "date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701",
                "snapshot_scope_mode": "scoped", "snapshot_scope": ["2330"], "snapshot_observed_underlyings": ["2330"],
                "snapshot_empty_underlyings": [], "snapshot_contract_ids": ["ssf:QFF:202701"],
                "snapshot_contracts": ["QFF"], "snapshot_contract_underlyings": {"QFF": "2330"},
                "snapshot_record_count": 1, "snapshot_market_date": "2026-12-24",
            }}
            if cid == "tw-taifex-futures-options-chip"
            else {"normalized_row": {"date": "2026-12-24"}}
        )
        sid = f"{prefix}:{ds}:QFF:202701:h1" if cid == "tw-taifex-futures-options-chip" else f"{prefix}:{ds}:{venue}:2330:h1"
        rb_ev = {"connectors": [{
            "connector_id": cid,
            "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-ev", "finished_at": finished_iso, "normalized_count": 1}, "source_timestamp_status": "valid", "status": "fresh"},
            "latest_source_record": {
                "source_id": sid, "status": "normalized",
                "metadata": {"dataset": ds, "schema_hash": prof["schema_hash"], "venue": venue, "date": "2026-12-24", "event_time": "2026-12-23T00:00:00Z", "provider_listed_count": 1, **extra_meta},
                "provenance": {"dataset": ds, "schema_hash": prof["schema_hash"], "source_ingest_run_id": "run-ev", "trade_date": "2026-12-24", "event_time": "2026-12-23T00:00:00Z"},
            },
        }]}
        pf_ev = _run_preflight_script(False, now_tpe, snap, profile=(cid, ds), readback=rb_ev, active_symbols="2330.TW")
        assert pf_ev["status"] == "proceed", (cid, pf_ev)
        vd = tmp_path / f"ev_conflict_{cid}"
        vd.mkdir()
        (vd / "receipts.json").write_text(json.dumps({"receipts": [{"connector_id": cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso, "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "run-ev", "normalized_count": 1}]}))
        (vd / "readback.json").write_text(json.dumps(rb_ev))
        (vd / "projection.json").write_text("{}")
        pr_ev = _exec_embedded_python(body, [cid, started_iso, str(vd / "receipts.json"), str(vd / "readback.json"), str(vd / "projection.json"), "2330.TW", ds], env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers}, label=f"r2-ev-{cid}")
        assert pr_ev.returncode != 0, (cid, pr_ev.stdout)

    # 4. latest_receipt.status="failed" with positive same-run normalized_count must proceed in preflight.
    rb_failed = {"connectors": [{
        "connector_id": "tw-taifex-put-call",
        "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-f", "status": "failed", "finished_at": finished_iso, "normalized_count": 5}, "source_timestamp_status": "valid", "status": "fresh"},
        "latest_source_record": {
            "source_id": "tw-taifex:taifex_options_chip:TXO:ALL:h1", "status": "normalized",
            "metadata": {"dataset": "taifex_options_chip", "schema_hash": "tw_taifex_options_chip.v1", "date": "2026-12-24"},
            "provenance": {"dataset": "taifex_options_chip", "schema_hash": "tw_taifex_options_chip.v1", "source_ingest_run_id": "run-f", "trade_date": "2026-12-24"},
        },
    }]}
    pf_failed = _run_preflight_script(False, now_tpe, snap, profile=("tw-taifex-put-call", "taifex_options_chip"), readback=rb_failed, active_symbols="2330.TW")
    assert (pf_failed["status"], pf_failed["reason"]) == ("proceed", "coverage_incomplete"), pf_failed


def test_r2_prepare_rejects_empty_enqueued_and_real_queue_claim_order(tmp_path: Path) -> None:
    """Codex2 R2 Finding 3: empty enqueued+skipped fails; real JsonlIngestScheduleStore 12/24-before-12/23 blocked."""
    from services.source_ingestion.scheduler import JsonlIngestScheduleStore
    from services.source_ingestion import controller_worker as cw

    prepare_body = _deploy_script_text().split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]
    cid, ds = "tw-taifex-futures-options-chip", "taifex_ssf_contracts"

    # Empty enqueued + skipped connector-disabled must fail closed.
    def _urlopen_disabled(req, *, timeout=30.0):
        resp = MagicMock()
        if req.full_url.endswith("/active-universe/schedule"):
            resp.__enter__.return_value.read.return_value = json.dumps({"enqueued": [], "skipped": [{"connector_id": cid, "reason": "connector-disabled"}]}).encode("utf-8")
        else:
            resp.__enter__.return_value.read.return_value = b"{}"
        return resp

    with patch("urllib.request.urlopen", side_effect=_urlopen_disabled):
        proc = _exec_embedded_python(
            prepare_body, [cid, ds, "2330.TW"],
            env={"SOURCE_INGEST_API_URL": "http://prepare.test", "SOURCE_INGEST_CONTROLLER_TOKEN": "t", "SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT": "2026-12-24T22:49:30Z"},
            label="r2-prepare-disabled", fixed_now="2026-12-24T22:49:30Z",
        )
    assert proc.returncode != 0 and "skipped" in proc.stderr, proc.stderr

    # Real JsonlIngestScheduleStore: enqueue 12/24 (strictly earlier available_at) then 12/23 at 06:49:30 Taipei.
    store = JsonlIngestScheduleStore(tmp_path / "sched.jsonl")
    f24 = store.enqueue_frontier(connector_id=cid, available_at="2026-12-24T22:49:29Z", job_parameters={"dataset": ds, "contracts": ["2330"], "run_date": "2026-12-24"})
    f23 = store.enqueue_frontier(connector_id=cid, available_at="2026-12-24T22:49:30Z", job_parameters={"dataset": ds, "contracts": ["2330"], "run_date": "2026-12-23"})
    frontier_payload = {"frontier": [f.to_dict() for f in store.list_frontier()]}
    assert [f.frontier_id for f in store.list_frontier()][0] == f24.frontier_id

    # Pre-schedule frontier guard blocks wrong-day queue head before run_schedule_tick claims anything.
    with pytest.raises(cw.ControllerTickError, match="next claimable"):
        cw._validate_expected_frontier_queue_head(
            frontier_items=frontier_payload["frontier"],
            exclusive_connector_ids=[cid],
            expected_frontier_ids=[f23.frontier_id],
            expected_run_date="2026-12-23",
            max_concurrency=1,
            now_dt=datetime.fromisoformat("2026-12-24T22:49:35+00:00"),
        )
    assert f24.frontier_id != f23.frontier_id

    # Clean real store with only 2026-12-23 claims the exact selected job.
    clean_store = JsonlIngestScheduleStore(tmp_path / "clean_sched.jsonl")
    sel = clean_store.enqueue_frontier(connector_id=cid, available_at="2026-12-24T22:49:30Z", job_parameters={"dataset": ds, "contracts": ["2330"], "run_date": "2026-12-23"})
    cw._validate_expected_frontier_queue_head(
        frontier_items=[f.to_dict() for f in clean_store.list_frontier()],
        exclusive_connector_ids=[cid],
        expected_frontier_ids=[sel.frontier_id],
        expected_run_date="2026-12-23",
        max_concurrency=1,
        now_dt=datetime.fromisoformat("2026-12-24T22:49:35+00:00"),
    )
    claimed = clean_store.claim_due_frontier(limit=1, now="2026-12-24T22:49:35Z", connector_ids=[cid])
    assert [c.frontier_id for c in claimed] == [sel.frontier_id]


def test_r2_force_dlq_replay_exact_request_count_and_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex2 R2 Finding 5: offline RECOVER_DLQ_PY + replay_source_event + real scheduler counts 6 replay + 6 scheduled = 12."""
    import http.server
    import threading
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.foundation import EnvironmentScope, EventEnvelope, TraceContext
    from services.source_ingestion.connectors import taiwan_official
    from services.source_ingestion.routers.ingest_operations import create_ingest_operations_router
    from services.source_ingestion.runtime import SourceIngestionRuntime

    script = _deploy_script_text()
    recover_body = script.split("<<'RECOVER_DLQ_PY'\n", 1)[1].split("\nRECOVER_DLQ_PY", 1)[0]

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "rt"))
    monkeypatch.setattr(taiwan_official.time, "sleep", lambda _s: None)
    runtime = SourceIngestionRuntime()
    cid = "tw-taifex-put-call"
    provider = taiwan_official.TaifexDerivativesChipAdapter(connector_id=cid, dataset="taifex_options_chip")
    fetch_cfg = {**provider.fetch_config(), "request": {"dataset": "taifex_options_chip"}}
    runtime.connector_store.upsert_config(provider.connector(), fetch_cfg)
    runtime.schedule_config_store.upsert_schedule(cid, interval_seconds=86400, enabled=True)

    attempts: list[str] = []

    def _always_fail(req, *, caller="", timeout=20.0):
        attempts.append(req.full_url)
        raise TimeoutError("offline_test_error")

    monkeypatch.setattr(taiwan_official, "open_external_url", _always_fail)
    fr = runtime.store.enqueue_frontier(connector_id=cid, available_at="2026-12-24T22:00:00Z", max_attempts=2)
    runtime.store.claim_frontier(fr.frontier_id)
    runtime.store.fail_frontier(fr.frontier_id, error="external egress denied: host_not_allowlisted", backoff_seconds=0)
    runtime.store.claim_frontier(fr.frontier_id)
    runtime.store.fail_frontier(fr.frontier_id, error="external egress denied: host_not_allowlisted", backoff_seconds=0)
    assert runtime.store.get_frontier(fr.frontier_id).status == "failed"

    ev = EventEnvelope.new(
        event_type="source_ingestion.scheduled_run_failed",
        aggregate_type="source_ingest_run",
        aggregate_id=f"run-{cid}-1",
        sequence_no=1,
        trace=TraceContext.new(environment=EnvironmentScope(name="dev")),
        producer_service="source-ingestion",
        payload={"connector_id": cid, "frontier_id": fr.frontier_id, "error": "external egress denied: host_not_allowlisted"},
    )
    runtime.dead_letter_queue.reject(
        ev, reason="external egress denied: host_not_allowlisted",
        tags=("source_ingestion", "scheduled_ingest", "retry_exhausted"),
    )

    app = FastAPI()
    app.include_router(create_ingest_operations_router(runtime))
    client = TestClient(app)

    # First: 1 eligible DLQ replay -> 3 transport attempts x 2 scheduler attempts = 6 external requests.
    attempts.clear()
    class _BridgeHandler(http.server.BaseHTTPRequestHandler):
        def _proxy(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            r = client.request(method, self.path, content=body, headers={"Content-Type": "application/json"})
            raw = r.content
            self.send_response(r.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            self._proxy("GET")

        def do_POST(self) -> None:
            self._proxy("POST")

        def log_message(self, *args: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _BridgeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 1. Replay 1 eligible DLQ entry: 5 TimeoutErrors + 1 valid PutCallRatio response = 6 external requests, rc=0.
        import io as _io
        class _OkResp:
            status = 200
            headers = {"Content-Type": "application/json"}
            def __init__(self, body: bytes): self._b = _io.BytesIO(body)
            def read(self, n=-1): return self._b.read(n)
            def __enter__(self): return self
            def __exit__(self, *a): return False
        ok_body = (ROOT / "services/source_ingestion/tests/fixtures/taifex_openapi_forms/put_call_ratio_json_recorded.json").read_bytes()
        def _fail_5_then_ok_then_fail(req, *, caller="", timeout=20.0):
            attempts.append(req.full_url)
            if len(attempts) == 6:
                return _OkResp(ok_body)
            raise TimeoutError("offline_transient")

        monkeypatch.setattr(taiwan_official, "open_external_url", _fail_5_then_ok_then_fail)
        proc = subprocess.run(
            [sys.executable, "-c", recover_body, f"http://127.0.0.1:{srv.server_port}", cid, "30"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        replay_count = len(attempts)
        assert replay_count == 6 and proc.returncode == 0, (replay_count, proc.stdout, proc.stderr)

        # Next ordinary scheduled run with force_connector_ids=[cid] makes 6 more attempts = 12 total.
        runtime.pipeline.run_scheduled_connectors(
            __import__("services.source_ingestion.api_models", fromlist=["RunScheduledRequest"]).RunScheduledRequest(
                max_concurrency=1, force_connector_ids=[cid], exclusive_connector_ids=[cid],
            )
        )
        assert len(attempts) == 12, len(attempts)

        # 2. 21 eligible DLQ entries must be refused by MAX_REPLAY_COUNT=20 before any replay mutation.
        for i in range(21):
            fi = runtime.store.enqueue_frontier(connector_id=cid, available_at="2026-12-24T22:00:00Z", max_attempts=2, job_parameters={"k": i})
            runtime.store.claim_frontier(fi.frontier_id)
            runtime.store.fail_frontier(fi.frontier_id, error="external egress denied: host_not_allowlisted", backoff_seconds=0)
            runtime.store.claim_frontier(fi.frontier_id)
            runtime.store.fail_frontier(fi.frontier_id, error="external egress denied: host_not_allowlisted", backoff_seconds=0)
            runtime.dead_letter_queue.reject(
                EventEnvelope.new(
                    event_type="source_ingestion.scheduled_run_failed",
                    aggregate_type="source_ingest_run",
                    aggregate_id=f"run-cap-{i}",
                    sequence_no=1,
                    trace=TraceContext.new(environment=EnvironmentScope(name="dev")),
                    producer_service="source-ingestion",
                    payload={"connector_id": cid, "frontier_id": fi.frontier_id, "error": "external egress denied: host_not_allowlisted"},
                ),
                reason="external egress denied: host_not_allowlisted",
                tags=("source_ingestion", "scheduled_ingest", "retry_exhausted"),
            )
        before_cap = len(attempts)
        proc_cap = subprocess.run(
            [sys.executable, "-c", recover_body, f"http://127.0.0.1:{srv.server_port}", cid, "30"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert proc_cap.returncode != 0 and "exceeds maximum limit 20" in proc_cap.stderr, proc_cap.stderr
        assert len(attempts) == before_cap
    finally:
        srv.shutdown()


def test_r3_redirect_transport_external_request_ceilings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex2 R3 Finding 6: count logical open_external_url vs wire HTTP hops with real max_redirects=3."""
    import email.message
    import io as _io
    import socket as _socket
    import urllib.response as _uresp
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import http.server
    import threading
    from services import external_egress as ee
    from services.foundation import DeadLetterQueue, EnvironmentScope, EventEnvelope, TraceContext
    from services.source_ingestion.configured import ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore, JsonlConnectorScheduleStore
    from services.source_ingestion.connectors import finmind_taiwan, taiwan_official
    from services.source_ingestion.ingest_manager import IngestManager
    from services.source_ingestion.persona_source_reconciler import SourceProvisioningReconciler, chip_profile_provider
    from services.source_ingestion.routers.ingest_operations import create_ingest_operations_router
    from services.source_ingestion.runtime import SourceIngestionRuntime
    from services.source_ingestion.scheduler import IngestionScheduler, JsonlIngestScheduleStore

    monkeypatch.setenv("PANTHEON_EXTERNAL_EGRESS", "allowlist")
    monkeypatch.setenv("PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS", "openapi.taifex.com.tw,www.taifex.com.tw,api.finmindtrade.com")
    monkeypatch.setattr(taiwan_official.time, "sleep", lambda _s: None)
    fake_addr = [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    def _offline_resolver(*_a, **_kw):
        return fake_addr

    # ``open_external_url`` bound its default resolver at import: every wrapper passes this one explicitly.

    counts = {"logical": 0, "wire": 0}
    hop_state: dict[int, int] = {}
    real_open = ee.open_external_url

    def _counting_open(req, **kw):
        hop_state.clear()
        counts["logical"] += 1
        return real_open(req, resolver=_offline_resolver, **kw)

    def _fake_https_open(self, req):
        counts["wire"] += 1
        key = id(self.policy)
        hop = hop_state.get(key, 0) + 1
        hop_state[key] = hop
        if hop <= 3:
            hdrs = email.message.Message()
            base = req.full_url.split("?", 1)[0]
            hdrs["Location"] = f"{base}?hop={hop}"
            resp = _uresp.addinfourl(_io.BytesIO(b""), hdrs, req.full_url, code=302)
            resp.msg = "Found"
            return resp
        raise TimeoutError("offline_redirect_terminal_timeout")

    monkeypatch.setattr(ee._PinnedHTTPSHandler, "https_open", _fake_https_open)
    monkeypatch.setattr(taiwan_official, "open_external_url", _counting_open)
    monkeypatch.setattr(finmind_taiwan, "open_external_url", _counting_open)

    rec_dir = tmp_path / "rec"
    rec_dir.mkdir()
    reconciler = SourceProvisioningReconciler(
        manager=IngestManager(),
        connector_store=JsonlConfiguredConnectorStore(rec_dir / "c.jsonl"),
        schedule_store=JsonlConnectorScheduleStore(rec_dir / "s.jsonl"),
    )

    def _run_sched(label: str, connector, fetch_cfg: dict[str, Any], job_params: dict[str, Any]) -> None:
        sdir = tmp_path / label
        sdir.mkdir()
        mgr = IngestManager()
        mgr.register_connector(connector)
        cs = JsonlConfiguredConnectorStore(sdir / "conn.jsonl")
        cs.upsert_config(connector, fetch_cfg)
        sched = IngestionScheduler(manager=mgr, store=JsonlIngestScheduleStore(sdir / "sch.jsonl"), dead_letter_queue=DeadLetterQueue(sdir / "dlq.jsonl"))
        ft = ConfiguredConnectorFetcher(cs)
        sched.run_once(connector_id=connector.connector_id, fetch_batch=lambda wm: ft.fetch_batch(connector.connector_id, wm, trace_id=label, job_parameters=job_params), trace_id=label)

    # 1. Put-call: 6 logical open_external_url -> 24 wire HTTP requests (3 redirects + terminal timeout per call).
    counts["logical"] = counts["wire"] = 0
    pc = chip_profile_provider("tw-taifex-put-call")
    pc_fetch = reconciler._fetch_for_requirement(pc.fetch_config(), connector_id="tw-taifex-put-call", requirement=type("R", (), {"dataset": "taifex_options_chip"})())
    _run_sched("pc_redir", pc.connector(), pc_fetch, {"dataset": "taifex_options_chip"})
    assert (counts["logical"], counts["wire"]) == (6, 24), counts

    # 2. SSF (with first 4 endpoints succeeding on attempt 3 hop 4, 5th failing all attempts): 30 logical / 120 wire.
    ok_ssf_body = {
        "SingleStockFuturesMargining": b'[{"Contract":"AAF","UnderlyingSecurityCode":"2330","Date":"20261224"}]',
        "SingleStockFuturesETFMargining": b"[]",
        "DailyMarketReportFut": b'[{"Date":"20261224","Contract":"AAF","ContractMonth(Week)":"202701","TradingSession":"\\u4e00\\u822c","SettlementPrice":"1000"}]',
        "FinalSettlementPriceSSF": b"[]",
    }
    ssf_logical_by_name: dict[str, int] = {}

    def _ssf_open(req, **kw):
        hop_state.clear()
        name = req.full_url.rsplit("/", 1)[-1].split("?", 1)[0]
        ssf_logical_by_name[name] = ssf_logical_by_name.get(name, 0) + 1
        counts["logical"] += 1
        return real_open(req, resolver=_offline_resolver, **kw)

    def _ssf_https_open(self, req):
        counts["wire"] += 1
        key = id(self.policy)
        hop = hop_state.get(key, 0) + 1
        hop_state[key] = hop
        base = req.full_url.split("?", 1)[0]
        if hop <= 3:
            hdrs = email.message.Message()
            hdrs["Location"] = f"{base}?hop={hop}"
            resp = _uresp.addinfourl(_io.BytesIO(b""), hdrs, req.full_url, code=302)
            resp.msg = "Found"
            return resp
        name = base.rsplit("/", 1)[-1]
        if name != "stockLists" and ssf_logical_by_name.get(name, 0) % 3 == 0:
            hdrs = email.message.Message()
            hdrs["Content-Type"] = "application/json"
            resp = _uresp.addinfourl(_io.BytesIO(ok_ssf_body[name]), hdrs, req.full_url, code=200)
            resp.msg = "OK"
            return resp
        raise TimeoutError("offline_ssf_redirect_timeout")

    monkeypatch.setattr(ee._PinnedHTTPSHandler, "https_open", _ssf_https_open)
    monkeypatch.setattr(taiwan_official, "open_external_url", _ssf_open)
    counts["logical"] = counts["wire"] = 0
    ssf_prov = taiwan_official.TaifexDerivativesChipAdapter(connector_id="tw-taifex-futures-options-chip", dataset="taifex_ssf_contracts", contracts=("2330",), max_records=5000)
    ssf_fetch = reconciler._fetch_for_requirement(ssf_prov.fetch_config(), connector_id="tw-taifex-futures-options-chip", requirement=type("R", (), {"dataset": "taifex_ssf_contracts"})())
    _run_sched("ssf_redir", ssf_prov.connector(), ssf_fetch, {"dataset": "taifex_ssf_contracts", "contracts": ["2330"]})
    assert (counts["logical"], counts["wire"]) == (30, 120), (counts, ssf_logical_by_name)

    # 3. Force/DLQ replay (k=1 put-call): 12 logical / 48 wire HTTP.
    monkeypatch.setattr(ee._PinnedHTTPSHandler, "https_open", _fake_https_open)
    monkeypatch.setattr(taiwan_official, "open_external_url", _counting_open)
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "dlq_redir_rt"))
    recover_body = _deploy_script_text().split("<<'RECOVER_DLQ_PY'\n", 1)[1].split("\nRECOVER_DLQ_PY", 1)[0]
    rt = SourceIngestionRuntime()
    rt.connector_store.upsert_config(pc.connector(), {**pc.fetch_config(), "request": {"dataset": "taifex_options_chip"}})
    rt.schedule_config_store.upsert_schedule("tw-taifex-put-call", interval_seconds=86400, enabled=True)
    fr = rt.store.enqueue_frontier(connector_id="tw-taifex-put-call", available_at="2026-12-24T22:00:00Z", max_attempts=2)
    for _ in range(2):
        rt.store.claim_frontier(fr.frontier_id)
        rt.store.fail_frontier(fr.frontier_id, error="external egress denied: host_not_allowlisted", backoff_seconds=0)
    rt.dead_letter_queue.reject(
        EventEnvelope.new(
            event_type="source_ingestion.scheduled_run_failed", aggregate_type="source_ingest_run",
            aggregate_id="run-redir-1", sequence_no=1, trace=TraceContext.new(environment=EnvironmentScope(name="dev")),
            producer_service="source-ingestion",
            payload={"connector_id": "tw-taifex-put-call", "frontier_id": fr.frontier_id, "error": "external egress denied: host_not_allowlisted"},
        ),
        reason="external egress denied: host_not_allowlisted",
        tags=("source_ingestion", "scheduled_ingest", "retry_exhausted"),
    )
    app = FastAPI()
    app.include_router(create_ingest_operations_router(rt))
    client = TestClient(app)
    class _BH(http.server.BaseHTTPRequestHandler):
        def _p(self, m):
            ln = int(self.headers.get("Content-Length") or 0)
            b = self.rfile.read(ln) if ln else None
            r = client.request(m, self.path, content=b, headers={"Content-Type": "application/json"})
            self.send_response(r.status_code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(r.content))); self.end_headers(); self.wfile.write(r.content)
        def do_GET(self): self._p("GET")
        def do_POST(self): self._p("POST")
        def log_message(self, *a): pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), _BH)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        counts["logical"] = counts["wire"] = 0
        ok_pc = (ROOT / "services/source_ingestion/tests/fixtures/taifex_openapi_forms/put_call_ratio_json_recorded.json").read_bytes()
        pc_log = {"n": 0}
        def _pc_replay_open(req, **kw):
            hop_state.clear(); pc_log["n"] += 1; counts["logical"] += 1
            return real_open(req, resolver=_offline_resolver, **kw)
        def _pc_replay_https(self, req):
            counts["wire"] += 1; key = id(self.policy); hop = hop_state.get(key, 0) + 1; hop_state[key] = hop
            if hop <= 3:
                hdrs = email.message.Message(); hdrs["Location"] = req.full_url.split("?", 1)[0] + f"?hop={hop}"
                resp = _uresp.addinfourl(_io.BytesIO(b""), hdrs, req.full_url, code=302); resp.msg = "Found"; return resp
            if pc_log["n"] == 6:
                hdrs = email.message.Message(); hdrs["Content-Type"] = "application/json"
                resp = _uresp.addinfourl(_io.BytesIO(ok_pc), hdrs, req.full_url, code=200); resp.msg = "OK"; return resp
            raise TimeoutError("offline_replay_timeout")
        monkeypatch.setattr(ee._PinnedHTTPSHandler, "https_open", _pc_replay_https)
        monkeypatch.setattr(taiwan_official, "open_external_url", _pc_replay_open)
        proc = subprocess.run([sys.executable, "-c", recover_body, f"http://127.0.0.1:{srv.server_port}", "tw-taifex-put-call", "30"], capture_output=True, text=True, timeout=30, check=False)
        assert proc.returncode == 0, proc.stderr
        rt.pipeline.run_scheduled_connectors(
            __import__("services.source_ingestion.api_models", fromlist=["RunScheduledRequest"]).RunScheduledRequest(
                max_concurrency=1, force_connector_ids=["tw-taifex-put-call"], exclusive_connector_ids=["tw-taifex-put-call"],
            )
        )
        assert (counts["logical"], counts["wire"]) == (12, 48), counts
    finally:
        srv.shutdown()

    # 4. FinMind broker general 25-symbol job through real open_external_url: 50 logical / 200 wire HTTP.
    fm_ok = b'{"msg":"success","status":200,"data":[]}'
    def _fm_https(self, req):
        counts["wire"] += 1; key = id(self.policy); hop = hop_state.get(key, 0) + 1; hop_state[key] = hop
        if hop <= 3:
            hdrs = email.message.Message(); hdrs["Location"] = req.full_url.split("?", 1)[0] + f"?hop={hop}"
            resp = _uresp.addinfourl(_io.BytesIO(b""), hdrs, req.full_url, code=302); resp.msg = "Found"; return resp
        hdrs = email.message.Message(); hdrs["Content-Type"] = "application/json"
        resp = _uresp.addinfourl(_io.BytesIO(fm_ok), hdrs, req.full_url, code=200); resp.msg = "OK"; return resp
    monkeypatch.setattr(ee._PinnedHTTPSHandler, "https_open", _fm_https)
    monkeypatch.setattr(finmind_taiwan, "open_external_url", _counting_open)
    monkeypatch.setenv("FINMIND_API_TOKEN", "offline-test-token")
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "fm_redir_data"))
    counts["logical"] = counts["wire"] = 0
    fm_prov = finmind_taiwan.FinMindTaiwanBrokerDailyReportAdapter(connector_id="tw-finmind-broker-daily-report")
    fm_syms = [f"{2300 + i}" for i in range(25)]
    _run_sched("fm_redir", fm_prov.connector(), {**fm_prov.fetch_config(), "max_records": 500, "request": {"dataset": "tw_broker_top", "symbols": fm_syms}}, {"dataset": "tw_broker_top", "symbols": fm_syms, "run_date": "2026-12-24"})
    assert (counts["logical"], counts["wire"]) == (50, 200), counts


def test_r3_pending_frontier_prepare_ssf_guards_and_raw_market_row_and_finmind_conflicts(tmp_path: Path) -> None:
    """Codex2 R3 Findings 1, 4, 5: end-to-end pending_frontier_exists, SSF prepare guards, metadata.raw_market_row, and FinMind conflicts."""
    from services.source_ingestion import controller_worker as cw
    script = _deploy_script_text()
    prepare_body = script.split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]
    verify_body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    shared_helpers = _shared_tw_refresh_helpers_py(script)
    now_tpe = datetime.fromisoformat("2026-12-26T08:25:00+08:00")
    started_iso, finished_iso = "2026-12-26T00:25:00Z", "2026-12-26T00:26:00Z"
    snap = _preflight_snapshot("2026-12-24", calendar_day="2026-12-26")

    # 1. metadata.raw_market_row.Date=20261223 conflicts with 2026-12-24 -> rejected in BOTH preflight & verifier.
    meta_rmr_bad = {
        "date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701",
        "raw_market_row": {"Date": "20261223"},
        "normalized_row": {
            "date": "2026-12-24", "price_date": "2026-12-24", "underlying_code": "2330",
            "contract_id": "ssf:QFF:202701", "snapshot_scope_mode": "scoped", "snapshot_scope": ["2330"],
            "snapshot_observed_underlyings": ["2330"], "snapshot_empty_underlyings": [],
            "snapshot_contract_ids": ["ssf:QFF:202701"], "snapshot_contracts": ["QFF"],
            "snapshot_contract_underlyings": {"QFF": "2330"}, "snapshot_record_count": 1,
            "snapshot_market_date": "2026-12-24",
        },
    }
    vd_rmr = tmp_path / "rmr_bad"; vd_rmr.mkdir()
    assert _run_embedded_readback_verifier(
        vd_rmr, started=started_iso, record_meta=meta_rmr_bad, symbols="2330.TW",
        source_id="tw-taifex:taifex_ssf_contracts:QFF:202701:abc",
    ).returncode != 0
    rb_rmr = {"connectors": [{
        "connector_id": "tw-taifex-futures-options-chip",
        "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "r1", "finished_at": finished_iso, "normalized_count": 1}, "source_timestamp_status": "valid", "status": "fresh"},
        "latest_source_record": {
            "source_id": "tw-taifex:taifex_ssf_contracts:QFF:202701:abc", "status": "normalized",
            "metadata": {"dataset": "taifex_ssf_contracts", "schema_hash": "tw_taifex_ssf_contracts.v1", **meta_rmr_bad},
            "provenance": {"source_ingest_run_id": "r1", "dataset": "taifex_ssf_contracts", "schema_hash": "tw_taifex_ssf_contracts.v1"},
        },
    }]}
    assert _run_preflight_script(False, now_tpe, snap, profile=("tw-taifex-futures-options-chip", "taifex_ssf_contracts"), readback=rb_rmr, active_symbols="2330.TW")["status"] == "proceed"

    # 2. Monthly revenue & quarterly statements pending_frontier_exists (requested 12/23, existing 12/22) bind existing ID/date.
    for cid, ds in (("tw-finmind-monthly-revenue", "tw_monthly_revenue"), ("tw-finmind-quarterly-statements", "tw_financial_statement")):
        mf = tmp_path / f"meta_{ds}.json"
        def _urlopen_pf(req, *, timeout=30.0, _cid=cid, _ds=ds):
            r = MagicMock()
            if req.full_url.endswith("/active-universe/schedule"):
                payload = {"enqueue_status": "pending_frontier_exists", "enqueued": [], "pending_frontier": [
                    {"frontier_id": "fr-old-1222", "connector_id": _cid, "status": "queued", "available_at": "2026-12-22T10:00:00Z", "job_parameters": {"dataset": _ds, "run_date": "2026-12-22"}}
                ]}
                r.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
            else:
                r.__enter__.return_value.read.return_value = b"{}"
            return r
        with patch("urllib.request.urlopen", side_effect=_urlopen_pf):
            proc = _exec_embedded_python(
                prepare_body, [cid, ds, "2330.TW"],
                env={"SOURCE_INGEST_API_URL": "http://prepare.test", "SOURCE_INGEST_CONTROLLER_TOKEN": "t", "BOUNDED_PREPARE_SCHEDULE_META_PATH": str(mf)},
                label=f"r3-pending-{ds}", fixed_now="2026-12-23T12:00:00Z",
            )
        assert proc.returncode == 0, proc.stderr
        meta = json.loads(mf.read_text(encoding="utf-8"))
        assert meta["selected_frontier_ids"] == ["fr-old-1222"]
        assert meta["selected_run_date"] == meta["existing_run_date"] == "2026-12-22"
        assert meta["requested_run_date"] == "2026-12-23"
        assert meta["deferred_older_session"] is True
        # Pre-schedule head guard now accepts the real 12/22 pending frontier!
        cw._validate_expected_frontier_queue_head(
            frontier_items=[{"frontier_id": "fr-old-1222", "connector_id": cid, "status": "queued", "available_at": "2026-12-22T10:00:00Z", "job_parameters": {"run_date": "2026-12-22"}}],
            exclusive_connector_ids=[cid], expected_frontier_ids=meta["selected_frontier_ids"],
            expected_run_date=meta["selected_run_date"], max_concurrency=1,
            now_dt=datetime.fromisoformat("2026-12-23T12:00:00+00:00"),
        )

    # 3. SSF prepare rejects missing frontier_id and run_date="2026-12-24garbage".
    for label, item in (
        ("missing_fid", {"connector_id": "tw-taifex-futures-options-chip", "job_parameters": {"dataset": "taifex_ssf_contracts", "contracts": ["2330"], "run_date": "2026-12-24"}}),
        ("garbage_rd", {"frontier_id": "fr-1", "connector_id": "tw-taifex-futures-options-chip", "job_parameters": {"dataset": "taifex_ssf_contracts", "contracts": ["2330"], "run_date": "2026-12-24garbage"}}),
    ):
        def _urlopen_bad(req, *, timeout=30.0, _it=item):
            r = MagicMock()
            if req.full_url.endswith("/active-universe/schedule"):
                r.__enter__.return_value.read.return_value = json.dumps({"enqueued_items": [_it]}).encode("utf-8")
            else:
                r.__enter__.return_value.read.return_value = b"{}"
            return r
        with patch("urllib.request.urlopen", side_effect=_urlopen_bad):
            proc = _exec_embedded_python(
                prepare_body, ["tw-taifex-futures-options-chip", "taifex_ssf_contracts", "2330.TW"],
                env={"SOURCE_INGEST_API_URL": "http://prepare.test", "SOURCE_INGEST_CONTROLLER_TOKEN": "t", "SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT": "2026-12-26T00:25:00Z"},
                label=f"r3-ssf-{label}", fixed_now="2026-12-26T00:25:00Z",
            )
        assert proc.returncode != 0, (label, proc.stdout)

    # 4. Verifier chains scheduler.log ran_frontier_runs ingest_run_id (rejects wrong receipt run_id).
    slog_bad = tmp_path / "sched_mismatch.log"
    slog_bad.write_text(json.dumps({"ran_frontier_runs": [{"connector_id": "tw-taifex-futures-options-chip", "frontier_id": "fr-ssf-1", "run_date": "2026-12-24", "ingest_run_id": "ran-actual-1"}], "ran_ingest_run_ids": ["ran-actual-1"]}) + "\n", encoding="utf-8")
    meta_ok = {
        "date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701",
        "ingest_job": {"run_date": "2026-12-24"},
        "normalized_row": {**meta_rmr_bad["normalized_row"], "raw_market_row": {"Date": "20261224"}},
    }
    vd_sl = tmp_path / "sl_bad"; vd_sl.mkdir()
    assert _run_embedded_readback_verifier(
        vd_sl, started=started_iso, record_meta=meta_ok, symbols="2330.TW",
        source_id="tw-taifex:taifex_ssf_contracts:QFF:202701:abc",
        extra_env={"BOUNDED_REFRESH_SELECTED_FRONTIER_IDS": "fr-ssf-1", "BOUNDED_REFRESH_SELECTED_RUN_DATE": "2026-12-24", "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(slog_bad)},
    ).returncode != 0

    # 5. FinMind 2317 on 12/24 with normalized_row.event_time/as_of_date, provenance.event_time=12/23, or source_id 2026-12-23junk -> rejected in BOTH preflight and verifier.
    fm_cid, fm_ds = "tw-finmind-broker-daily-report", "tw_broker_top"
    fm_rb = {"connectors": [{
        "connector_id": fm_cid,
        "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "run-fm", "finished_at": finished_iso}, "source_timestamp_status": "valid", "status": "fresh"},
        "latest_source_record": {"source_id": "finmind-broker-top:2330:2026-12-24:buy:a", "status": "normalized",
            "metadata": {"dataset": fm_ds, "date": "2026-12-24", "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm"},
            "provenance": {"dataset": fm_ds, "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm"}}}]}
    base_2330 = {"connector_id": fm_cid, "source_id": "finmind-broker-top:2330:2026-12-24:buy:a", "metadata": {"symbol": "2330", "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm"}}
    fm_bad_cases = (
        ("nrow_event_time", {"connector_id": fm_cid, "source_id": "finmind-broker-top:2317:2026-12-24:buy:b", "metadata": {"symbol": "2317", "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm", "normalized_row": {"symbol": "2317", "event_time": "2026-12-23T00:00:00Z"}}}),
        ("nrow_as_of_date", {"connector_id": fm_cid, "source_id": "finmind-broker-top:2317:2026-12-24:buy:b", "metadata": {"symbol": "2317", "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm", "normalized_row": {"symbol": "2317", "as_of_date": "2026-12-23"}}}),
        ("prov_event_time", {"connector_id": fm_cid, "source_id": "finmind-broker-top:2317:2026-12-24:buy:b", "metadata": {"symbol": "2317", "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm"}, "provenance": {"event_time": "2026-12-23T00:00:00Z"}}),
        ("sid_junk_date", {"connector_id": fm_cid, "source_id": "finmind-broker-top:2317:2026-12-23junk:buy:b", "metadata": {"symbol": "2317", "trade_date": "2026-12-24", "source_ingest_run_id": "run-fm"}}),
    )
    for label, bad_2317 in fm_bad_cases:
        recs = [base_2330, bad_2317]
        pf = _run_preflight_script(False, now_tpe, snap, profile=(fm_cid, fm_ds), readback=fm_rb, source_records=recs, active_symbols="2330.TW,2317.TW")
        assert (pf["status"], pf["missing_symbols"]) == ("proceed", ["2317"]), (label, pf)
        fdir = tmp_path / f"fm_{label}"; fdir.mkdir()
        (fdir / "receipts.json").write_text(json.dumps({"receipts": [{"connector_id": fm_cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso, "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "run-fm"}]} | {"receipts": _finmind_batch_evidence([{"connector_id": fm_cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso, "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "run-fm"}], recs)}))
        (fdir / "readback.json").write_text(json.dumps(_with_latest_batch_state(fm_rb, json.loads((fdir / "receipts.json").read_text())["receipts"])))
        (fdir / "projection.json").write_text("{}")
        (fdir / "records.json").write_text(json.dumps({"source_records": recs}))
        vp = _exec_embedded_python(verify_body, [fm_cid, started_iso, str(fdir / "receipts.json"), str(fdir / "readback.json"), str(fdir / "projection.json"), "2330.TW,2317.TW", fm_ds], env={"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers, "FINMIND_SOURCE_RECORDS_PATH": str(fdir / "records.json")}, label=f"r3-fm-{label}")
        assert vp.returncode != 0 and "2317" in vp.stderr, (label, vp.stderr)

    # 6. Multi-batch 2-tick FinMind scheduler.log chaining (fr-b1 -> ran-b1, fr-b2 -> ran-b2).
    mb_dir = tmp_path / "fm_multibatch"; mb_dir.mkdir()
    mb_recs = [
        {"connector_id": fm_cid, "source_id": "finmind-broker-top:2330:2026-12-24:buy:1", "metadata": {"symbol": "2330", "trade_date": "2026-12-24", "source_ingest_run_id": "ran-b1"}},
        {"connector_id": fm_cid, "source_id": "finmind-broker-top:2317:2026-12-24:buy:2", "metadata": {"symbol": "2317", "trade_date": "2026-12-24", "source_ingest_run_id": "ran-b2"}},
    ]
    mb_rb = {"connectors": [{
        "connector_id": fm_cid,
        "freshness": {"last_success_at": finished_iso, "latest_receipt": {"ingest_run_id": "ran-b2", "finished_at": finished_iso}, "source_timestamp_status": "valid", "status": "fresh"},
        "latest_source_record": {"source_id": "finmind-broker-top:2317:2026-12-24:buy:2", "status": "normalized",
            "metadata": {"dataset": fm_ds, "date": "2026-12-24", "trade_date": "2026-12-24", "source_ingest_run_id": "ran-b2"},
            "provenance": {"dataset": fm_ds, "trade_date": "2026-12-24", "source_ingest_run_id": "ran-b2"}}}]}
    mb_rcpts = {"receipts": [
        {"connector_id": fm_cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso, "source_timestamp_status": "valid", "finished_at": started_iso, "ingest_run_id": "ran-b1"},
        {"connector_id": fm_cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso, "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "ran-b2"},
    ]}
    mb_log_ok = mb_dir / "sched_ok.log"
    mb_log_ok.write_text(
        json.dumps({"tick": 1, "ran_frontier_runs": [{"connector_id": fm_cid, "frontier_id": "fr-b1", "run_date": "2026-12-24", "ingest_run_id": "ran-b1"}], "ran_ingest_run_ids": ["ran-b1"]}) + "\n"
        + json.dumps({"tick": 2, "ran_frontier_runs": [{"connector_id": fm_cid, "frontier_id": "fr-b2", "run_date": "2026-12-24", "ingest_run_id": "ran-b2"}], "ran_ingest_run_ids": ["ran-b2"]}) + "\n",
        encoding="utf-8",
    )
    mb_log_miss = mb_dir / "sched_miss.log"
    mb_log_miss.write_text(
        json.dumps({"tick": 1, "ran_frontier_runs": [{"connector_id": fm_cid, "frontier_id": "fr-b1", "run_date": "2026-12-24", "ingest_run_id": "ran-b1"}], "ran_ingest_run_ids": ["ran-b1"]}) + "\n",
        encoding="utf-8",
    )
    mb_rcpts = {"receipts": _finmind_batch_evidence(mb_rcpts["receipts"], mb_recs)}
    (mb_dir / "receipts.json").write_text(json.dumps(mb_rcpts))
    (mb_dir / "readback.json").write_text(json.dumps(_with_latest_batch_state(mb_rb, mb_rcpts["receipts"])))
    (mb_dir / "projection.json").write_text("{}")
    (mb_dir / "records.json").write_text(json.dumps({"source_records": mb_recs}))
    mb_env = {"TW_REFRESH_SHARED_HELPERS_PY": shared_helpers, "FINMIND_SOURCE_RECORDS_PATH": str(mb_dir / "records.json"), "BOUNDED_REFRESH_SELECTED_FRONTIER_IDS": "fr-b1,fr-b2", "BOUNDED_REFRESH_SELECTED_RUN_DATE": "2026-12-24"}
    p_mb_ok = _exec_embedded_python(verify_body, [fm_cid, started_iso, str(mb_dir / "receipts.json"), str(mb_dir / "readback.json"), str(mb_dir / "projection.json"), "2330.TW,2317.TW", fm_ds], env={**mb_env, "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(mb_log_ok)}, label="r3-mb-ok")
    assert p_mb_ok.returncode == 0, p_mb_ok.stderr
    p_mb_miss = _exec_embedded_python(verify_body, [fm_cid, started_iso, str(mb_dir / "receipts.json"), str(mb_dir / "readback.json"), str(mb_dir / "projection.json"), "2330.TW,2317.TW", fm_ds], env={**mb_env, "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(mb_log_miss)}, label="r3-mb-miss")
    assert p_mb_miss.returncode != 0 and "fr-b2" in p_mb_miss.stderr, p_mb_miss.stderr
    # 2317 present only under unscheduled run-stale must fail closed even if run-stale is in receipts.json.
    mb_recs_stale = [mb_recs[0], {**mb_recs[1], "metadata": {**mb_recs[1]["metadata"], "source_ingest_run_id": "run-stale"}}]
    mb_rcpts_stale = {"receipts": [*mb_rcpts["receipts"], {"connector_id": fm_cid, "status": "completed", "typed_failure": None, "source_timestamp": finished_iso, "source_timestamp_status": "valid", "finished_at": finished_iso, "ingest_run_id": "run-stale"}]}
    (mb_dir / "records_stale.json").write_text(json.dumps({"source_records": mb_recs_stale}))
    mb_rcpts_stale = {"receipts": _finmind_batch_evidence(mb_rcpts_stale["receipts"], mb_recs_stale)}
    (mb_dir / "receipts_stale.json").write_text(json.dumps(mb_rcpts_stale))
    p_mb_stale = _exec_embedded_python(verify_body, [fm_cid, started_iso, str(mb_dir / "receipts_stale.json"), str(mb_dir / "readback.json"), str(mb_dir / "projection.json"), "2330.TW,2317.TW", fm_ds], env={**mb_env, "FINMIND_SOURCE_RECORDS_PATH": str(mb_dir / "records_stale.json"), "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(mb_log_ok)}, label="r3-mb-stale")
    assert p_mb_stale.returncode != 0 and "2317" in p_mb_stale.stderr, p_mb_stale.stderr

    # R5: each selected frontier is bound to its own run; borrowed or merely listed run ids are no evidence.
    for label, second_run in (("shared", "ran-b1"), ("unbound", "ran-other")):
        log = mb_dir / f"sched_{label}.log"
        log.write_text(json.dumps({"ran_frontier_runs": [
            {"connector_id": fm_cid, "frontier_id": fid, "run_date": "2026-12-24", "ingest_run_id": rid}
            for fid, rid in (("fr-b1", "ran-b1"), ("fr-b2", second_run))], "ran_ingest_run_ids": ["ran-b1", "ran-b2"]}) + "\n")
        proc = _exec_embedded_python(verify_body, [fm_cid, started_iso, str(mb_dir / "receipts.json"), str(mb_dir / "readback.json"), str(mb_dir / "projection.json"), "2330.TW,2317.TW", fm_ds], env={**mb_env, "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(log)}, label=f"r5-{label}")
        assert proc.returncode != 0, (label, proc.stdout)

    # R4: a selected frontier needs run evidence; a blank, corrupt or startup-only log is refused.
    stale_args = [fm_cid, started_iso, str(mb_dir / "receipts_stale.json"), str(mb_dir / "readback.json"), str(mb_dir / "projection.json"), "2330.TW,2317.TW", fm_ds]
    for label, text in (("empty", ""), ("corrupt", "{not json}\n"), ("startup", '{"status": "starting"}\n')):
        log = mb_dir / f"sched_{label}.log"; log.write_text(text)
        proc = _exec_embedded_python(verify_body, stale_args, env={**mb_env, "FINMIND_SOURCE_RECORDS_PATH": str(mb_dir / "records_stale.json"), "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(log)}, label=f"r4-log-{label}")
        assert proc.returncode != 0 and "ran_frontier_runs" in proc.stderr, (label, proc.stderr)

    # R4: conflicting symbol, date or run aliases are refused by preflight and verifier alike.
    for label, meta_extra, extra in (
        ("stock_id", {"stock_id": "9999"}, {}),
        ("mdate", {"mdate": "2026-12-23"}, {}),
        ("run_id", {"source_ingest_run_id": "stale"}, {"provenance": {"source_ingest_run_id": "ran-b1"}}),
    ):
        recs = [{**mb_recs[0], **extra, "metadata": {**mb_recs[0]["metadata"], **meta_extra}}, mb_recs[1]]
        path = mb_dir / f"records_{label}.json"; path.write_text(json.dumps({"source_records": recs}))
        proc = _exec_embedded_python(verify_body, [fm_cid, started_iso, str(mb_dir / "receipts.json"), *stale_args[3:]], env={**mb_env, "FINMIND_SOURCE_RECORDS_PATH": str(path), "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(mb_log_ok)}, label=f"r4-alias-{label}")
        assert proc.returncode != 0 and "2330" in proc.stderr, (label, proc.stderr)
        pf = _run_preflight_script(False, now_tpe, snap, profile=(fm_cid, fm_ds), readback=fm_rb, source_records=recs, active_symbols="2330.TW,2317.TW")
        assert (pf["status"], pf["missing_symbols"]) == ("proceed", ["2330"]), (label, pf)


@pytest.mark.parametrize("mode", ["dual", "keyed_only"])
def test_r7_preserved_keyed_partition_is_not_proof_of_this_run(tmp_path: Path, monkeypatch, mode: str) -> None:
    """A partition under another key version keeps its old rows: no refusal, but nothing of this run is stored."""
    from datetime import date
    from types import SimpleNamespace

    from services.source_ingestion.connectors.taiwan_official import TaiwanOfficialMarketDatasetAdapter
    from services.source_ingestion.chip_publication_schedule import chip_receipt_storage_error
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    cid, ds = "tw-official-twse-margin-balances", "tw_margin_short_balance"
    adapter = TaiwanOfficialMarketDatasetAdapter(connector_id=cid)

    def write(run_id: str, symbols: int) -> dict:
        rows = [{"Code": str(1101 + i), "Date": "1151224", "MarginPurchaseBalance": "10"} for i in range(symbols)]
        records = adapter.records_from_payload(ds, "TWSE", rows, trace_id=run_id,
                                               fetch_time=datetime.fromisoformat("2026-12-25T08:25:00+08:00"))
        manifest = MarketDataStorageWriter(tmp_path).write_run(
            result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=run_id)),
            connector=adapter.connector()).to_dict()
        receipt = {**_RECEIPT_TIME, "connector_id": cid, "ingest_run_id": run_id, "status": "completed",
                   "typed_failure": None, "finished_at": "2026-12-25T00:27:00Z", "normalized_count": symbols, "storage_refs": manifest}
        meta = {"ingest_job": {"run_date": "2026-12-24"}, "raw_row": {"Date": "1151224"}}
        latest_run = {"ingest_run_id": run_id, "normalized_count": symbols, "status": "completed"}
        return chip_receipt_storage_error(cid, ds, [receipt], run_id, date(2026, 12, 24), symbols, meta, latest_run)

    assert write("run-1", 2) is None
    for manifest_path in (tmp_path / "keyed" / ds).rglob("*.json"):
        stored = json.loads(manifest_path.read_text(encoding="utf-8"))
        if "key_version" in stored:
            manifest_path.write_text(json.dumps({**stored, "key_version": "test-prior-version"}), encoding="utf-8")
    assert "keyed store does not prove 3 rows" in write("run-2", 3)


@pytest.mark.parametrize("tamper", [
    "none", "keyed_rejection", "raw_count", "raw_date", "normalized_count", "normalized_date", "record_raw_ref",
    "latest_run_count", "record_run_id", "no_ingest_job", "raw_contract", "no_manifest",
    "no_keyed_proof", "keyed_error", "short_raw_row", "margin_underlying", "snapshot_underlyings",
    "other_dataset_uri", "failed_receipt",
])
def test_r6_ssf_success_and_skip_need_matching_storage_evidence(tmp_path: Path, tamper: str) -> None:
    cid, ds = "tw-taifex-futures-options-chip", "taifex_ssf_contracts"
    now = datetime.fromisoformat("2026-12-26T08:25:00+08:00")
    started = "2026-12-26T00:25:00Z"
    meta = {"dataset": ds, "schema_hash": "tw_taifex_ssf_contracts.v1", "date": "2026-12-24",
            "underlying_code": "2330", "normalized_row": {
                "date": "2026-12-24", "underlying_code": "2330", "contract_id": "ssf:QFF:202701",
                "snapshot_scope_mode": "scoped", "snapshot_scope": ["2330"], "snapshot_empty_underlyings": [],
                "snapshot_contract_ids": ["ssf:QFF:202701"], "snapshot_contracts": ["QFF"],
                "snapshot_record_count": 1, "snapshot_market_date": "2026-12-24"}}
    meta, refs = _ssf_evidence(meta, "run-ssf-1", 1)
    latest_run = {"ingest_run_id": "run-ssf-1", "normalized_count": 1, "status": "completed"}
    if tamper == "keyed_rejection":
        refs["keyed_rejections"] = [{"dataset": ds, "partition": "2026-12-24", "bytes": 102720, "day_budget_bytes": 100000}]
    elif tamper in {"raw_count", "normalized_count"}:
        refs[f"{tamper.split('_')[0]}_refs"][0]["row_count"] = 100
    elif tamper in {"raw_date", "normalized_date"}:
        refs[f"{tamper.split('_')[0]}_refs"][0]["date"] = "2026-12-23"
    elif tamper == "record_raw_ref":
        meta["raw_storage_refs"] = [{**meta["raw_storage_refs"][0], "row_count": 100}]
    elif tamper == "latest_run_count":
        latest_run["normalized_count"] = 100
    elif tamper == "record_run_id":
        meta["source_ingest_run_id"] = "run-other"
    elif tamper == "no_ingest_job":
        del meta["ingest_job"]
    elif tamper == "raw_contract":
        meta["normalized_row"]["raw_market_row"]["Contract"] = "ZZF"
    elif tamper == "no_manifest":
        refs = {}
    elif tamper == "no_keyed_proof":
        del refs["keyed_receipts"]
    elif tamper == "keyed_error":
        refs["keyed_receipts"].append({"dataset": ds, "ingest_run_id": "run-ssf-1", "status": "error", "partition": None})
    elif tamper == "short_raw_row":
        meta["normalized_row"]["raw_market_row"] = {"Contract": "QFF"}
    elif tamper == "margin_underlying":
        meta["normalized_row"]["raw_margin_row"] = {"Contract": "QFF", "UnderlyingSecurityCode": "9999"}
    elif tamper == "snapshot_underlyings":
        meta["normalized_row"]["snapshot_underlyings"] = ["2317"]
    elif tamper == "other_dataset_uri":
        refs["normalized_refs"][0]["uri"] = "/data/raw/other_dataset/date=2026-12-24/run-ssf-1.jsonl"
    finished = "2026-12-26T00:27:00Z"
    receipt = {"connector_id": cid, "ingest_run_id": "run-ssf-1", "normalized_count": 1, "status": "completed",
               "typed_failure": None, "source_timestamp": finished, "source_timestamp_status": "valid",
               "created_at": finished, "finished_at": finished, "storage_refs": refs}
    if tamper == "failed_receipt":
        receipt.update(status="failed", typed_failure={"code": "storage_write_failed"})
    readback = {"connectors": [{
        "connector_id": cid,
        "freshness": {"last_success_at": finished, "source_timestamp_status": "valid", "status": "fresh",
                      "latest_run": latest_run,
                      "latest_receipt": {"ingest_run_id": "run-ssf-1", "finished_at": finished, "normalized_count": 1}},
        "latest_source_record": {
            "source_id": f"tw-taifex:{ds}:QFF:202701:abc", "status": "normalized", "metadata": meta,
            "provenance": {"source_ingest_run_id": "run-ssf-1", "dataset": ds,
                           "schema_hash": "tw_taifex_ssf_contracts.v1"}}}]}
    snap = _preflight_snapshot("2026-12-24", calendar_day="2026-12-26")
    pf = _run_preflight_script(False, now, snap, profile=(cid, ds), readback=readback, receipts=[receipt],
                               active_symbols="2330.TW")
    script = _deploy_script_text()
    body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    for name, payload in (("receipts", {"receipts": [receipt]}), ("readback", readback), ("projection", {})):
        (tmp_path / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    proc = _exec_embedded_python(
        body, [cid, started, str(tmp_path / "receipts.json"), str(tmp_path / "readback.json"),
               str(tmp_path / "projection.json"), "2330.TW", ds],
        env={"TW_REFRESH_SHARED_HELPERS_PY": _shared_tw_refresh_helpers_py(script)}, label="verify-r6")
    if tamper == "none":
        assert proc.returncode == 0, proc.stderr
        assert (pf["status"], pf["reason"]) == ("skipped", "weekend"), pf
    else:
        # A scope contradiction is refused by the scope check; a failed receipt by the verifier's receipt selection.
        needle = {"snapshot_underlyings": "snapshot_underlyings", "failed_receipt": "receipt"}.get(tamper, "storage evidence")
        assert proc.returncode != 0 and needle in proc.stderr, (proc.stderr, proc.stdout)
        assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


def _r8_store_and_replay(tmp_path: Path, call: dict, *, record_date: str, now: str, symbols: str, tamper=None, tamper_state=None):
    """Official adapter -> isolated writer -> real manifest -> terminal verifier -> second preflight."""
    from types import SimpleNamespace

    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.pipeline import compact_bulk_market_record
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.scheduler import compact_receipt_storage_refs

    connector, run_id = call["connector"], "run-r8-1"
    records = execute_provider_owned_adapter(**call)
    manifest = MarketDataStorageWriter(tmp_path / "store").write_run(
        result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=run_id)), connector=connector,
    ).to_dict()
    record = next(r for r in records if r.metadata["date"] == record_date)
    meta = json.loads(json.dumps(dict(compact_bulk_market_record(record, manifest).metadata)))
    stored = json.loads(json.dumps(compact_receipt_storage_refs(manifest)[0]))
    if tamper is not None:
        tamper(meta, stored)
    cid, ds, count = connector.connector_id, call["fetch"]["request"]["dataset"], len(records)
    now_tpe = datetime.fromisoformat(now)
    started = now_tpe.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    finished = (now_tpe + timedelta(minutes=2)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt = {"connector_id": cid, "ingest_run_id": run_id, "normalized_count": count, "status": "completed",
               "typed_failure": None, "source_timestamp": finished, "source_timestamp_status": "valid",
               "created_at": finished, "finished_at": finished, "storage_refs": stored}
    provenance = {"source_ingest_run_id": run_id, "dataset": ds, "schema_hash": meta.get("schema_hash")}
    readback = {"connectors": [{
        "connector_id": cid,
        "freshness": {"last_success_at": finished, "source_timestamp_status": "valid", "status": "fresh",
                      "latest_run": {"ingest_run_id": run_id, "normalized_count": count, "status": "completed"},
                      "latest_receipt": {"ingest_run_id": run_id, "finished_at": finished, "normalized_count": count}},
        "latest_source_record": {"source_id": record.source_id, "status": "normalized", "metadata": meta,
                                 "provenance": provenance}}]}
    receipts = [receipt]
    if tamper_state is not None:
        tamper_state(readback["connectors"][0], receipts)
    for name, payload in (("receipts", {"receipts": receipts}), ("readback", readback), ("projection", {})):
        (tmp_path / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    script = _deploy_script_text()
    body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    proc = _exec_embedded_python(
        body, [cid, started, str(tmp_path / "receipts.json"), str(tmp_path / "readback.json"),
               str(tmp_path / "projection.json"), symbols, ds],
        env={"TW_REFRESH_SHARED_HELPERS_PY": _shared_tw_refresh_helpers_py(script)}, label="verify-r8",
        fixed_now=finished)
    later = datetime.fromisoformat(now) if record_date == "2026-11-17" else datetime.fromisoformat("2026-12-26T08:25:00+08:00")
    snap = _preflight_snapshot(record_date, calendar_day=later.date().isoformat())
    preflight = _run_preflight_script(False, later, snap, profile=(cid, ds), readback=readback, receipts=receipts,
                                      active_symbols=symbols)
    return proc, preflight, meta


def _r8_plain_call(cid: str, payload: list) -> dict:
    """The ordinary scheduled run of a single-endpoint profile: provisioned fetch config, no job parameters."""
    from services.source_ingestion.persona_source_reconciler import SourceProvisioningReconciler, chip_profile_provider

    provider = chip_profile_provider(cid)
    fetch = SourceProvisioningReconciler._fetch_for_requirement(
        None, dict(provider.fetch_config()), connector_id=cid, requirement=None)
    fetch["request"] = {**fetch["request"], "payload": payload}
    return dict(connector=provider.connector(), fetch=fetch, trace_id="r8", job_parameters={})


_R8_TAIFEX = ROOT / "services/source_ingestion/tests/fixtures/taifex_openapi_forms"
_R8_TX_ROW = {"Date": "20261224", "Contract": "TX", "ContractMonth(Week)": "202701", "TradingSession": "一般",
              "Open": "1", "High": "1", "Low": "1", "Last": "1", "Volume": "1", "SettlementPrice": "1",
              "OpenInterest": "1"}


def _r8_plain_payload(cid: str) -> list:
    if cid.endswith("margin-balances"):
        key = "SecuritiesCompanyCode" if "tpex" in cid else "Code"
        return [{key: "2330", "Date": "1151224", "MarginPurchaseBalancePreviousDay": "9",
                 "MarginPurchaseBalance": "10", "ShortSaleBalancePreviousDay": "1", "ShortSaleBalance": "1"}]
    if cid == "tw-official-tpex-institutional-flow":
        return [{"Date": "20261224", "SecuritiesCompanyCode": "6488"}]
    if cid == "tw-taifex-tx-daily":
        return [dict(_R8_TX_ROW)]
    name = "institutional_json_derived.json" if "institutional" in cid else "put_call_ratio_json_recorded.json"
    row = json.loads((_R8_TAIFEX / name).read_text(encoding="utf-8-sig"))[0]
    return [{**row, ("日期" if "日期" in row else "Date"): "20261224"}]


@pytest.mark.parametrize("cid", [
    "tw-official-twse-margin-balances", "tw-official-tpex-margin-balances", "tw-official-tpex-institutional-flow",
    "tw-taifex-institutional-positions", "tw-taifex-put-call", "tw-taifex-tx-daily",
])
def test_r8_plain_scheduled_run_is_complete_and_needs_no_second_fetch(tmp_path: Path, monkeypatch, cid: str) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    proc, pf, meta = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW")
    assert set(meta["ingest_job"]) == {"dataset"}
    assert proc.returncode == 0, proc.stderr
    assert (pf["status"], pf["reason"]) == ("skipped", "weekend"), pf


@pytest.mark.parametrize("mode", ["dual", "keyed_only"])
@pytest.mark.parametrize("tamper", ["none", "no_refs", "target_partition_missing", "row_short"])
def test_r8_put_call_multi_session_partitions(tmp_path: Path, monkeypatch, mode: str, tamper: str) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    payload = json.loads((_R8_TAIFEX / "put_call_ratio_json_recorded.json").read_text(encoding="utf-8-sig"))
    call = _r8_plain_call("tw-taifex-put-call", payload)
    call["job_parameters"] = {"dataset": "taifex_options_chip", "run_date": "2026-11-17"}

    def change(meta: dict, stored: dict) -> None:
        if tamper == "no_refs":
            for key in ("stores", "inline_refs"):
                stored.pop(key, None)
        elif tamper == "target_partition_missing":
            meta["raw_storage_refs"] = [r for r in meta["raw_storage_refs"] if r["date"] != "2026-11-17"]
        elif tamper == "row_short":
            meta["raw_storage_refs"] = meta["raw_storage_refs"][1:]

    proc, pf, _ = _r8_store_and_replay(tmp_path, call, record_date="2026-11-17", now="2026-11-18T08:25:00+08:00",
                                       symbols="2330.TW", tamper=change)
    if tamper == "none":
        assert proc.returncode == 0, proc.stderr
        assert pf["status"] != "proceed", pf
    else:
        assert proc.returncode != 0 and "storage evidence" in proc.stderr, (proc.stderr, proc.stdout)
        assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


@pytest.mark.parametrize("mode,tamper", [
    ("dual", "none"), ("keyed_only", "none"), ("dual", "stored_short"), ("keyed_only", "stored_short"),
    ("keyed_only", "stored_missing"), ("keyed_only", "other_run"), ("keyed_only", "stored_more"),
    ("dual", "market_alias"), ("dual", "margin_no_underlying"),
    ("dual", "repeated_partition"), ("keyed_only", "repeated_partition"),
])
def test_r8_ssf_early_publication_and_stored_evidence(tmp_path: Path, monkeypatch, mode: str, tamper: str) -> None:
    """12/25 06:49 the job is scheduled for 12/23 while the provider already serves 12/24."""
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    call = ssf_call(21, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-23"

    def change(meta: dict, stored: dict) -> None:
        proof = (stored.get("keyed_receipts") or [{}])[0]
        nrow = meta["normalized_row"]
        if tamper == "stored_short":
            proof["stored_row_count"] = 100
        elif tamper == "stored_missing":
            del proof["stored_row_count"]
        elif tamper == "stored_more":
            proof["stored_row_count"] = 200
        elif tamper == "other_run":
            stored["keyed_receipts"].append({**proof, "ingest_run_id": "run-other"})
        elif tamper == "repeated_partition":
            stored["keyed_receipts"].append(
                {**proof, "generation": "g-other", "content_digest": "sha256:" + "0" * 64})
        elif tamper == "market_alias":
            nrow["raw_market_row"]["contract"] = "ZZF"
        elif tamper == "margin_no_underlying":
            del nrow["raw_margin_row"]["UnderlyingSecurityCode"]

    proc, pf, meta = _r8_store_and_replay(
        tmp_path, call, record_date="2026-12-24", now="2026-12-25T06:49:00+08:00",
        symbols=",".join(f"{2000 + i}.TW" for i in range(21)), tamper=change)
    assert meta["ingest_job"]["run_date"] == "2026-12-23"
    if tamper in {"none", "stored_more"}:
        assert proc.returncode == 0, proc.stderr
        assert (pf["status"], pf["reason"]) == ("skipped", "weekend"), pf
    else:
        assert proc.returncode != 0 and "storage evidence" in proc.stderr, (proc.stderr, proc.stdout)
        assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


@pytest.mark.parametrize("body,needle", [
    ("日期,契約代號,到期月份(週別),開盤價,最高價,最低價,最後成交價,合計成交量,結算價,未沖銷契約數,交易時段,Date\n"
     "20261223,TX,202701,1,1,1,1,1,1,1,一般,20261224\n", "states Date twice"),
    ('[{"Date":"20261223","Date":"20261224","Contract":"TX"}]', "duplicate keys"),
    ("Date,Date,Contract\n20261223,20261224,TX\n", "duplicate column"),
])
def test_r9_conflicting_tx_dates_are_refused_at_the_formal_fetch(monkeypatch, body: str, needle: str) -> None:
    from services.source_ingestion.connectors import taiwan_official
    from services.source_ingestion.connectors.base import SourceEvidenceError
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    response = MagicMock()
    response.__enter__.return_value = response
    response.read.side_effect = io.BytesIO(body.encode("utf-8")).read
    response.headers, response.status = {}, 200
    monkeypatch.setattr(taiwan_official, "open_external_url", lambda *a, **kw: response)
    call = _r8_plain_call("tw-taifex-tx-daily", [])
    del call["fetch"]["request"]["payload"]
    with pytest.raises(SourceEvidenceError, match=needle):
        execute_provider_owned_adapter(**call)


@pytest.mark.parametrize("payload,needle", [
    ({"fields": ["Code", "Date", "Date"], "data": [["6488", "20261223", "20261224"]]}, "duplicate column"),
    ([{"Code": "0050", "symbol": "50", "Date": "20261224"}], "conflicting"),
])
def test_r9_duplicate_fields_and_leading_zero_codes_are_refused(payload, needle: str) -> None:
    from services.source_ingestion.connectors.base import SourceEvidenceError
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

    with pytest.raises(SourceEvidenceError, match=needle):
        execute_provider_owned_adapter(**_r8_plain_call("tw-official-tpex-institutional-flow", payload))


@pytest.mark.parametrize("tamper", ["no_raw_date", "conflicting_raw_date", "extra_partition", "future_run_date"])
def test_r9_tx_readback_needs_raw_date_and_single_session(tmp_path: Path, monkeypatch, tamper: str) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    call = _r8_plain_call("tw-taifex-tx-daily", [dict(_R8_TX_ROW)])
    call["job_parameters"] = {"dataset": "taifex_tx_daily", "run_date": "2026-12-24"}

    def change(meta: dict, stored: dict) -> None:
        raw = meta["normalized_row"]["raw_row"]
        if tamper == "no_raw_date":
            del raw["Date"]
        elif tamper == "conflicting_raw_date":
            raw["日期"] = "20261223"
        elif tamper == "extra_partition":
            stored["keyed_receipts"].append({**stored["keyed_receipts"][0], "partition": "2026-12-30"})
        else:
            meta["ingest_job"]["run_date"] = "2027-01-10"

    proc, pf, _ = _r8_store_and_replay(tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
                                       symbols="2330.TW", tamper=change)
    # A second date is already refused by the record-date check that precedes the storage check.
    needle = "conflicts with session" if tamper == "conflicting_raw_date" else "storage evidence"
    assert proc.returncode != 0 and needle in proc.stderr, (proc.stderr, proc.stdout)
    assert pf["status"] == "proceed", pf


def test_r9_ssf_scope_cannot_claim_an_underlying_without_contracts(tmp_path: Path, monkeypatch) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    call = ssf_call(2, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-24"

    def change(meta: dict, stored: dict) -> None:
        meta["normalized_row"]["snapshot_scope"] = meta["normalized_row"]["snapshot_underlyings"] = ["2000", "2330"]

    proc, pf, _ = _r8_store_and_replay(tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
                                       symbols="2000.TW,2330.TW", tamper=change)
    assert proc.returncode != 0 and "outside active scope" in proc.stderr, (proc.stderr, proc.stdout)
    assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


@pytest.mark.parametrize("mode,failing_batch,fault", [
    ("dual", None, None), ("keyed_only", None, None), ("run_files", None, None), ("dual", "run-b1", None),
    ("dual", "run-b2", None), ("dual", None, "latest_receipt_count"), ("dual", None, "latest_receipt_status"),
    ("dual", None, "latest_run_status"), ("dual", None, "record_status"), ("dual", None, "record_trade_date"),
    ("dual", None, "freshness_time"), ("dual", None, "receipt_rejected"),
    *((mode, None, fault) for mode in ("dual", "keyed_only") for fault in (
        "latest_state_missing", "latest_state_other_batch", "job_symbols", "declared_missing",
        "latest_source_date", "older_batch_rejected", "older_batch_run_date", "wrong_day_batch_empty",
        "wrong_day_batch_preserved")),
    *(("dual", None, fault) for fault in (
        "more_stocks_than_rows", "batch_job_mismatch", "stock_code_false", "stock_code_zero", "raw_row_date",
        "raw_row_price_date", "raw_row_trading_date", "payload_raw_date")),
])
def test_r9_finmind_broker_every_batch_needs_its_write(
    tmp_path: Path, monkeypatch, mode: str, failing_batch, fault
) -> None:
    """Formal adapter -> isolated writer -> compact receipts -> terminal verifier -> second preflight."""
    from types import SimpleNamespace

    from services.source_ingestion.connectors import finmind_taiwan
    from services.source_ingestion.daily_bars_store import DailyBudgetError, KeyedDatasetStore
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter
    from services.source_ingestion.provider_adapters import execute_provider_owned_adapter
    from services.source_ingestion.scheduler import compact_receipt_storage_refs

    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    cid, ds, day = "tw-finmind-broker-daily-report", "tw_broker_top", "2026-12-24"
    finished = "2026-12-26T00:27:00Z"
    adapter = finmind_taiwan.FinMindTaiwanBrokerDailyReportAdapter(connector_id=cid)
    write_records = KeyedDatasetStore.write_records
    receipts, records, ran = [], [], []
    for run_id, symbol in (("run-b1", "2330"), ("run-b2", "2317")):
        rows = [{"date": day, "stock_id": symbol, "securities_trader": name, "securities_trader_id": bid,
                 "price": 100, "buy": buy, "sell": sell}
                for name, bid, buy, sell in (("A", "1001", 500, 0), ("B", "1002", 0, 300))]
        batch = execute_provider_owned_adapter(
            connector=adapter.connector(), trace_id=run_id,
            fetch={**adapter.fetch_config(), "request": {"dataset": ds, "symbols": [symbol], "payload": rows}},
            job_parameters={"dataset": ds, "symbols": [symbol], "run_date": day})

        def refuse(self, *args, **kwargs):
            raise DailyBudgetError(ds, day, 2, 1)

        monkeypatch.setattr(KeyedDatasetStore, "write_records", refuse if run_id == failing_batch else write_records)
        manifest = MarketDataStorageWriter(tmp_path / "store").write_run(
            result=SimpleNamespace(records=batch, run=SimpleNamespace(ingest_run_id=run_id)),
            connector=adapter.connector()).to_dict()
        receipts.append({"connector_id": cid, "ingest_run_id": run_id, "status": "completed", "typed_failure": None,
                         "normalized_count": len(batch), "source_timestamp": finished,
                         "source_timestamp_status": "valid",
                         "finished_at": finished if run_id == "run-b2" else "2026-12-26T00:26:00Z",
                         "storage_refs": json.loads(json.dumps(compact_receipt_storage_refs(manifest)[0]))})
        for record in batch[:1]:  # the production readback returns one row per stock
            stored = json.loads(json.dumps(record.to_dict()))
            stored["metadata"]["source_ingest_run_id"] = run_id
            records.append(stored)
        ran.append({"connector_id": cid, "frontier_id": f"fr-{run_id}", "run_date": day, "ingest_run_id": run_id})
    last = records[-1]
    readback = {"connectors": [{
        "connector_id": cid,
        "freshness": {"last_success_at": finished, "source_timestamp_status": "valid", "status": "fresh",
                      "latest_run": {"ingest_run_id": "run-b2", "status": "completed",
                                     "normalized_count": receipts[-1]["normalized_count"]},
                      "latest_receipt": {"ingest_run_id": "run-b2", "finished_at": finished,
                                         "normalized_count": receipts[-1]["normalized_count"]}},
        "latest_source_record": {"source_id": last["source_id"], "status": "normalized",
                                 "metadata": last["metadata"],
                                 "provenance": {"source_ingest_run_id": "run-b2", "dataset": ds, "trade_date": day}}}]}
    state, latest_record = readback["connectors"][0]["freshness"], readback["connectors"][0]["latest_source_record"]
    active = "2330.TW,2317.TW"
    if fault == "latest_receipt_count":
        state["latest_receipt"]["normalized_count"] = 0
    elif fault in {"latest_receipt_status", "latest_run_status"}:
        state[fault.removesuffix("_status")]["status"] = "failed"
    elif fault == "record_status":
        latest_record["status"] = "failed"
    elif fault == "record_trade_date":
        latest_record["metadata"] = {**latest_record["metadata"], "trade_date": "2026-12-23"}
    elif fault == "freshness_time":
        state["source_timestamp_status"] = "invalid"
    elif fault == "receipt_rejected":
        receipts[-1].update(raw_count=receipts[-1]["normalized_count"] + 1, rejected_count=1)
    elif fault == "latest_state_missing":
        del state["latest_receipt"], state["latest_run"]
    elif fault == "latest_state_other_batch":
        state["latest_receipt"]["ingest_run_id"] = "run-b3"
        state["latest_run"]["rejected_count"] = 5
    elif fault == "job_symbols":
        records[0]["metadata"]["ingest_job"]["symbols"] = ["2317"]
    elif fault in {"more_stocks_than_rows", "batch_job_mismatch"}:
        # run-b1 stored two rows; copies of its record claim more stocks, or the copy names another job.
        copies = ["2331", "2332"] if fault == "more_stocks_than_rows" else ["2331"]
        for symbol in copies:
            copy = json.loads(json.dumps(records[0]).replace("2330", symbol))
            records.insert(1, copy)
        if fault == "more_stocks_than_rows":
            for record in records[:3]:
                record["metadata"]["ingest_job"]["symbols"] = ["2330", "2331", "2332"]
        active = ",".join(f"{x}.TW" for x in ["2330", *copies, "2317"])
    elif fault in {"stock_code_false", "stock_code_zero"}:
        records[0]["metadata"]["stock_code"] = False if fault == "stock_code_false" else 0
    elif fault == "raw_row_date":
        records[0]["metadata"]["raw_row"] = {"date": "2026-12-23"}
    elif fault in {"raw_row_price_date", "raw_row_trading_date"}:
        records[0]["metadata"]["raw_row"] = {fault.removeprefix("raw_row_"): "2026-12-23"}
    elif fault == "payload_raw_date":
        records[0]["metadata"]["payload_raw_dates"] = {"Date": "20261223"}
    elif fault == "declared_missing":
        records[0]["metadata"]["refresh_coverage"] = {"covered_symbols": [], "missing_symbols": ["2330"]}
    elif fault == "latest_source_date":
        latest_record["source_id"] = latest_record["source_id"].replace(day, "2026-12-23")
    elif fault == "older_batch_rejected":
        receipts[0].update(raw_count=receipts[0]["normalized_count"] + 1, rejected_count=1)
        records[0]["metadata"]["source_ingest_run_id"] = "run-b2"
    elif fault == "older_batch_run_date":
        records[0]["metadata"]["ingest_job"]["run_date"] = "2026-12-23"
    elif fault and fault.startswith("wrong_day_batch"):
        extra = json.loads(json.dumps(receipts[0]))
        extra["ingest_run_id"] = extra["storage_refs"]["ingest_run_id"] = "run-b3"
        if fault == "wrong_day_batch_empty":
            extra["storage_refs"] = {}
        else:
            for proof in extra["storage_refs"]["keyed_receipts"]:
                proof.update(status="preserved", ingest_run_id="run-b3")
        receipts.append(extra)
        other = json.loads(json.dumps(records[0]).replace(day, "2026-12-23"))
        other["metadata"]["source_ingest_run_id"] = "run-b3"
        records.append(other)
        ran.append({"connector_id": cid, "frontier_id": "fr-run-b3", "run_date": day, "ingest_run_id": "run-b3"})
    for name, payload in (("receipts", {"receipts": receipts}), ("readback", readback), ("projection", {}),
                          ("records", {"source_records": records})):
        (tmp_path / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "scheduler.log").write_text(json.dumps({"ran_frontier_runs": ran}) + "\n", encoding="utf-8")
    script = _deploy_script_text()
    body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    proc = _exec_embedded_python(
        body, [cid, "2026-12-26T00:25:00Z", str(tmp_path / "receipts.json"), str(tmp_path / "readback.json"),
               str(tmp_path / "projection.json"), active, ds],
        env={"TW_REFRESH_SHARED_HELPERS_PY": _shared_tw_refresh_helpers_py(script),
             "FINMIND_SOURCE_RECORDS_PATH": str(tmp_path / "records.json"),
             "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(tmp_path / "scheduler.log"),
             "BOUNDED_REFRESH_SELECTED_FRONTIER_IDS": ",".join(x["frontier_id"] for x in ran)},
        label="verify-r9-broker", fixed_now=finished)
    pf = _run_preflight_script(
        False, datetime.fromisoformat("2026-12-26T08:28:00+08:00"),
        _preflight_snapshot(day, calendar_day="2026-12-26"), profile=(cid, ds), readback=readback,
        receipts=receipts, source_records=records, active_symbols=active)
    if fault and fault.startswith("wrong_day_batch"):  # the two good batches already cover every stock
        assert proc.returncode != 0 and "run-b3" in proc.stderr, (proc.stderr, proc.stdout)
    elif fault:
        assert proc.returncode != 0 and pf["status"] == "proceed", (proc.stderr, proc.stdout, pf)
    elif failing_batch is None:
        assert proc.returncode == 0, proc.stderr
        assert (pf["status"], pf["reason"]) == ("skipped", "weekend"), pf
    else:
        assert proc.returncode != 0 and "storage evidence" in proc.stderr, (proc.stderr, proc.stdout)
        missing = {"run-b1": "2330", "run-b2": "2317"}[failing_batch]
        assert (pf["status"], pf["reason"], pf["missing_symbols"]) == ("proceed", "coverage_incomplete", [missing]), pf


@pytest.mark.parametrize("field,value", [
    ("contract", False), ("underlying_code", 0), ("contract_month", 0), ("contract_id", 0), ("underlying_code", "0.TW"),
])
def test_r18_ssf_broken_normalized_identity_is_not_masked_by_the_outer_layer(
    tmp_path: Path, monkeypatch, field: str, value
) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    call = ssf_call(2, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-24"
    proc, pf, _ = _r8_store_and_replay(
        tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00", symbols="2000.TW,2001.TW",
        tamper=lambda meta, stored: meta["normalized_row"].update({field: value}))
    assert proc.returncode != 0, proc.stdout
    assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


@pytest.mark.parametrize("extra", [{"payload_raw_dates": {"Date": "20261223"}}, {"as_of_date": "2026-12-23"}])
def test_r18_a_date_on_any_layer_is_judged_alike_on_readback(tmp_path: Path, monkeypatch, extra: dict) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    cid = "tw-official-twse-margin-balances"
    proc, pf, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW",
        tamper=lambda meta, stored: meta["normalized_row"]["raw_row"].update(extra))
    assert proc.returncode != 0, proc.stdout
    assert pf["status"] == "proceed", pf


def _r10_chain(connector: str, session: str = "2026-12-24", status: str = "chain_verified", matched: int = 1) -> dict:
    return {"connector_id": connector, "session": session, "status": status, "matched_count": matched,
            "mismatched_count": 0, "first_load_accepted": status == "first_load_accepted"}


@pytest.mark.parametrize("cid,dated,chain,complete", [
    ("tw-official-tpex-margin-balances", False, {}, True),
    ("tw-official-twse-margin-balances", False, {}, True),
    ("tw-official-twse-margin-balances", False, {"status": "first_load_accepted", "matched": 0}, True),
    ("tw-official-tpex-margin-balances", False, {"session": "2026-12-23", "matched": 0}, False),
    ("tw-official-tpex-margin-balances", False, {"matched": 0}, False),
    ("tw-official-tpex-margin-balances", False, {"status": "invalid"}, False),
    ("tw-official-twse-margin-balances", False, None, False),
    ("tw-taifex-tx-daily", False, {"status": "invalid"}, False),
    ("tw-taifex-tx-daily", True, {}, False),
])
def test_r10_only_a_valid_margin_chain_replaces_the_raw_date(
    tmp_path: Path, monkeypatch, cid: str, dated: bool, chain: dict | None, complete: bool
) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")

    def change(meta: dict, stored: dict) -> None:
        for holder in (meta, meta["normalized_row"]):
            holder.pop("session_chain", None)
            if "ingest_time" in holder:  # the adapter stamped the real clock; the replay is on 12/25 08:00 Taipei
                holder["ingest_time"] = "2026-12-25T00:00:00Z"
            if not dated:
                for key in ("Date", "payload_raw_dates"):
                    (holder.get("raw_row") or {}).pop(key, None)
                    holder.pop("payload_raw_dates", None)
        if chain is not None:
            meta["normalized_row"]["session_chain"] = _r10_chain(cid, **chain)

    proc, pf, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW", tamper=change)
    if complete:
        assert proc.returncode == 0, proc.stderr
        assert (pf["status"], pf["reason"]) == ("skipped", "weekend"), pf
    else:
        assert proc.returncode != 0 and "session_chain" in proc.stderr or "storage evidence" in proc.stderr, proc.stderr
        assert pf["status"] == "proceed", pf


@pytest.mark.parametrize("cid", ["tw-official-tpex-margin-balances", "tw-official-twse-margin-balances"])
@pytest.mark.parametrize("mode", ["dual", "keyed_only"])
def test_r16_chained_undated_margin_row_needs_its_session_acquisition_time(
    tmp_path: Path, monkeypatch, cid: str, mode: str
) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)

    def change(meta: dict, stored: dict) -> None:
        for holder in (meta, meta["normalized_row"]):
            for key in ("Date", "payload_raw_dates"):
                (holder.get("raw_row") or {}).pop(key, None)
                holder.pop("payload_raw_dates", None)
            holder.pop("session_chain", None)
            holder["ingest_time"] = "2026-12-23T00:00:00Z"
        meta["normalized_row"]["session_chain"] = _r10_chain(cid)

    proc, pf, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW", tamper=change)
    assert proc.returncode != 0 and "acquisition time" in proc.stderr, (proc.stderr, proc.stdout)
    assert pf["status"] == "proceed", pf


@pytest.mark.parametrize("mode,tamper", [
    ("dual", "none"), ("dual", "no_job_symbols"), ("dual", "closed_run_date"), ("dual", "after_hours_row"),
    ("dual", "zero_ref_count"), ("keyed_only", "no_job_symbols"), ("keyed_only", "closed_run_date"),
    ("keyed_only", "after_hours_row"),
])
def test_r10_ssf_scope_session_and_partition_evidence_is_mandatory(
    tmp_path: Path, monkeypatch, mode: str, tamper: str
) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    call = ssf_call(2, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-24"

    def change(meta: dict, stored: dict) -> None:
        if tamper == "no_job_symbols":
            del meta["ingest_job"]["symbols"]
        elif tamper == "closed_run_date":
            meta["ingest_job"]["run_date"] = "2026-12-25"
        elif tamper == "after_hours_row":
            meta["normalized_row"]["raw_market_row"]["TradingSession"] = "盤後"
        elif tamper == "zero_ref_count":
            stored["stores"]["normalized"][0]["count"] = 0

    proc, pf, _ = _r8_store_and_replay(tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
                                       symbols="2000.TW,2001.TW", tamper=change)
    if tamper == "none":
        assert proc.returncode == 0, proc.stderr
        assert (pf["status"], pf["reason"]) == ("skipped", "weekend"), pf
    else:
        assert proc.returncode != 0, proc.stdout
        assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


@pytest.mark.parametrize("tamper", [
    "none", "relisted_group", "relisted_record_raw", "summary_rows", "ref_counts", "present_and_absent", "no_date",
    "no_record_date",
])
def test_r11_ssf_contradicting_evidence_is_not_complete(tmp_path: Path, monkeypatch, tamper: str) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    call = ssf_call(21, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-24"

    def split(entries: list) -> None:
        first = entries[0]
        entries[:] = [{**first, "row_count": 100}, {**first, "row_count": 5}]

    def change(meta: dict, stored: dict) -> None:
        nrow = meta["normalized_row"]
        if tamper == "relisted_group":
            split(stored["stores"]["normalized"])
        elif tamper == "relisted_record_raw":
            split(meta["raw_storage_refs"])
        elif tamper == "summary_rows":
            stored["summary"]["normalized_row_count"] = 100
        elif tamper == "ref_counts":
            stored["ref_counts"]["normalized"] = 0
        elif tamper == "present_and_absent":
            for holder in (meta, nrow):
                if "snapshot_absent_contracts" in holder or holder is nrow:
                    holder["snapshot_absent_contracts"] = [nrow["contract"]]
        elif tamper == "no_date":
            meta.pop("date")
            nrow.pop("date")
        elif tamper == "no_record_date":
            meta.pop("date")

    proc, pf, _ = _r8_store_and_replay(
        tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
        symbols=",".join(f"{2000 + i}.TW" for i in range(21)), tamper=change)
    if tamper == "none":
        assert proc.returncode == 0, proc.stderr
        assert (pf["status"], pf["reason"]) == ("skipped", "weekend"), pf
    else:
        assert proc.returncode != 0, proc.stdout
        assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


@pytest.mark.parametrize("target", ["ssf_market", "ssf_margin", "ssf_envelope", "tx_row", "tx_envelope"])
def test_r11_outer_and_inner_taifex_dates_must_agree(target: str) -> None:
    from services.source_ingestion.connectors.taiwan_official import (
        taifex_ssf_normalized_rows, taifex_tx_daily_normalized_rows,
    )
    from services.source_ingestion.connectors import SourceEvidenceError
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    payload = ssf_call(1, 5000)["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    tx = {"DailyMarketReportFut": [dict(_R8_TX_ROW)]}

    def run():
        return taifex_tx_daily_normalized_rows(tx) if target.startswith("tx") else taifex_ssf_normalized_rows(payload)

    def nest(day: str) -> None:
        if target.endswith("envelope"):
            (tx if target.startswith("tx") else payload)["Date"] = day
            return
        rows = {"ssf_market": payload["DailyMarketReportFut"], "ssf_margin": payload["SingleStockFuturesMargining"],
                "tx_row": tx["DailyMarketReportFut"]}[target]
        rows[0]["raw_row"] = {"Date": day}

    nest("20261224")
    assert run()
    nest("20261223")
    with pytest.raises(SourceEvidenceError):
        run()


@pytest.mark.parametrize("fault", [
    "none", "schema_hash", "freshness_time", "receipt_time", "latest_failed", "earlier_failed", "no_generation",
    "no_digest", "omitted_failure", "latest_no_count", "latest_time", "record_failed", "earlier_keyed_counts",
    "earlier_keyed_partition", "earlier_keyed_preserved", "earlier_keyed_no_digest", "earlier_keyed_disagrees",
])
def test_r13_terminal_and_preflight_judge_stored_evidence_alike(tmp_path: Path, monkeypatch, fault: str) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    cid = "tw-taifex-tx-daily"

    def tamper(connector: dict, receipts: list) -> None:
        freshness, stored = connector["freshness"], receipts[0]["storage_refs"]
        if fault == "schema_hash":
            connector["latest_source_record"]["provenance"].pop("schema_hash")
            connector["latest_source_record"]["metadata"].pop("schema_hash", None)
        elif fault == "freshness_time":
            freshness["source_timestamp_status"] = "invalid"
        elif fault == "receipt_time":
            receipts[0]["source_timestamp_status"] = "invalid"
        elif fault == "latest_failed":
            freshness["latest_receipt"]["status"] = "failed"
        elif fault == "earlier_failed":
            receipts.insert(0, {**receipts[0], "status": "failed"})
        elif fault == "no_generation":
            stored["keyed_receipts"][0].pop("generation")
        elif fault == "no_digest":
            stored["keyed_receipts"][0].pop("content_digest")
        elif fault == "omitted_failure":
            stored["keyed_receipts_omitted"] = {"preserved": 1}
        elif fault == "latest_no_count":
            freshness["latest_receipt"].pop("normalized_count")
        elif fault == "latest_time":
            freshness["latest_receipt"]["source_timestamp_status"] = "invalid"
        elif fault == "record_failed":
            connector["latest_source_record"]["status"] = "failed"
        elif fault.startswith("earlier_keyed"):
            earlier = json.loads(json.dumps(receipts[0]))
            said = earlier["storage_refs"]["keyed_receipts"][0]
            if fault == "earlier_keyed_counts":
                said.update(stored_row_count=0, run_key_count=0)
            elif fault == "earlier_keyed_partition":
                said["partition"] = "2026-12-23"
            elif fault == "earlier_keyed_preserved":
                said["status"] = "preserved"
            elif fault == "earlier_keyed_no_digest":
                said.pop("content_digest")
            else:
                said["content_digest"] = "another-content"
            receipts.insert(0, earlier)

    proc, preflight, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW", tamper_state=tamper)
    accepted = fault == "none"
    assert (proc.returncode == 0) is accepted, proc.stderr
    assert (preflight["status"] == "skipped") is accepted, preflight


@pytest.mark.parametrize("fault", [
    "none", "trading_session", "tradingsession", "market_nested_date", "margin_nested_identity",
])
def test_r14_ssf_readback_reads_raw_columns_like_the_writer(tmp_path: Path, monkeypatch, fault: str) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    call = ssf_call(21, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    if fault in ("trading_session", "tradingsession"):
        payload["DailyMarketReportFut"] = [
            {(fault if key == "TradingSession" else key): value for key, value in row.items()}
            for row in payload["DailyMarketReportFut"]]

    def change(meta: dict, stored: dict) -> None:
        for holder in (meta, meta["normalized_row"]):
            if fault == "market_nested_date" and "raw_market_row" in holder:
                holder["raw_market_row"]["raw_row"] = {"Date": "20261223"}
            elif fault == "margin_nested_identity" and "raw_margin_row" in holder:
                holder["raw_margin_row"]["raw_row"] = {"Contract": "CCF", "UnderlyingSecurityCode": "2330"}

    proc, preflight, _ = _r8_store_and_replay(
        tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
        symbols=",".join(f"{2000 + i}.TW" for i in range(21)), tamper=change)
    accepted = fault in ("none", "trading_session", "tradingsession")
    assert (proc.returncode == 0) is accepted, proc.stderr
    assert (preflight["status"] == "skipped") is accepted, preflight


@pytest.mark.parametrize("cid", [
    "tw-official-tpex-margin-balances", "tw-official-tpex-institutional-flow", "tw-taifex-tx-daily",
])
def test_r14_nested_raw_row_date_must_be_the_stored_session(tmp_path: Path, monkeypatch, cid: str) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")

    def change(meta: dict, stored: dict) -> None:
        raw = meta["normalized_row"]["raw_row"]
        raw["raw_row"] = {**(raw.get("raw_row") or {}), "raw_row": {"Date": "20261223"}}

    proc, preflight, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW", tamper=change)
    assert proc.returncode != 0 and "storage evidence" in proc.stderr, (proc.stderr, proc.stdout)
    assert (preflight["status"], preflight["reason"]) == ("proceed", "coverage_incomplete"), preflight


@pytest.mark.parametrize("fault", ["partial_rejection", "latest_run_rejected", "bad_contract_id"])
def test_r15_refused_rows_or_impossible_contracts_are_not_complete(tmp_path: Path, monkeypatch, fault: str) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")

    def tamper_state(connector: dict, receipts: list) -> None:
        state = connector["freshness"]
        holders = (receipts[0], state["latest_receipt"], state["latest_run"])
        if fault == "bad_contract_id":
            return
        for holder in holders if fault == "partial_rejection" else holders[2:]:
            holder.update(raw_count=holder["normalized_count"] + 5, rejected_count=5)

    def tamper(meta: dict, stored: dict) -> None:
        if fault == "bad_contract_id":
            for holder in (meta, meta["normalized_row"]):
                ids = holder.get("snapshot_contract_ids")
                if ids:
                    other = next(i for i, value in enumerate(ids) if value != meta["normalized_row"]["contract_id"])
                    ids[other] = ids[other].rsplit(":", 1)[0] + ":INVALID"

    call = ssf_call(2, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-24"
    proc, preflight, _ = _r8_store_and_replay(
        tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
        symbols=",".join(call["job_parameters"]["symbols"]), tamper=tamper, tamper_state=tamper_state)
    needle = "outside active scope" if fault == "bad_contract_id" else "storage evidence"
    assert proc.returncode != 0 and needle in proc.stderr, (proc.stderr, proc.stdout)
    assert preflight["status"] == "proceed", preflight


@pytest.mark.parametrize("tamper", ["contract_family", "dataset", "as_of_date", "payload_raw_dates"])
def test_r19_ssf_stored_identity_and_date_layers_are_refused_by_both_gates(tmp_path: Path, monkeypatch, tamper) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    call = ssf_call(2, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-24"

    def change(meta: dict, stored: dict) -> None:
        nrow = meta["normalized_row"]
        if tamper == "contract_family":
            nrow["contract_family"] = "ZZ"
        elif tamper == "dataset":
            nrow["dataset"] = "tw_broker_top"
        elif tamper == "as_of_date":
            nrow["raw_market_row"]["as_of_date"] = "2026-12-23"
        else:
            nrow["raw_market_row"]["payload_raw_dates"] = {"Date": "20261223"}

    proc, pf, _ = _r8_store_and_replay(tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
                                       symbols="2000.TWSE,2001.TWSE", tamper=change)
    # The identity rule is part of the scope check, which reports before the storage proof does.
    needle = "contract_family" if tamper == "contract_family" else "storage evidence"
    assert proc.returncode != 0 and needle in proc.stderr, (proc.stderr, proc.stdout)
    assert pf["status"] == "proceed", pf


@pytest.mark.parametrize("field,value", [("MarginPurchaseBalance", "999"), ("Code", "9999"), ("margin_balance", 1.5)])
def test_r19_margin_raw_and_normalized_values_must_agree(tmp_path: Path, monkeypatch, field, value) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    cid = "tw-official-twse-margin-balances"

    def change(meta: dict, stored: dict) -> None:
        nrow = meta["normalized_row"]
        (nrow if field == "margin_balance" else nrow["raw_row"])[field] = value

    proc, pf, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW", tamper=change)
    assert proc.returncode != 0 and "storage evidence" in proc.stderr, (proc.stderr, proc.stdout)
    assert pf["status"] == "proceed", pf


def test_r20_ssf_job_dataset_must_match_the_stored_dataset(tmp_path: Path, monkeypatch) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    call = ssf_call(2, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-24"
    proc, pf, _ = _r8_store_and_replay(
        tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00", symbols="2000.TW,2001.TW",
        tamper=lambda meta, stored: meta["ingest_job"].update(dataset="tw_broker_top"))
    assert proc.returncode != 0 and "declares dataset" in proc.stderr, (proc.stderr, proc.stdout)
    assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


def test_r21_ssf_record_schema_hash_must_be_the_declared_one(tmp_path: Path, monkeypatch) -> None:
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import _dated_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    call, _ = _dated_call("ssf", "2026-12-24")
    proc, pf, _ = _r8_store_and_replay(
        tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00", symbols="2000.TW,2001.TW",
        tamper=lambda meta, stored: meta.update(schema_hash="other"))
    assert proc.returncode != 0 and "schema_hash" in proc.stderr, (proc.stderr, proc.stdout)
    assert pf["status"] == "proceed", pf


@pytest.mark.parametrize("now,snapshot_day,force,expected", [
    ("2026-10-04T08:25:00+08:00", "2026-10-02", False, "2026-10-03"),
    ("2026-10-04T08:25:00+08:00", None, False, "2026-10-03"),
    ("2026-10-04T08:25:00+08:00", "2026-10-02", True, "2026-10-03"),
    ("2026-10-26T08:25:00+08:00", "2026-10-21", False, "2026-10-22"),
])
def test_r20_cash_preflight_uses_the_governed_calendar(now, snapshot_day, force, expected) -> None:
    from services.execution import market_snapshot_admission as msa
    from services.source_ingestion import controller_worker
    from services.source_ingestion.connectors import taiwan_official

    when = datetime.fromisoformat(now)
    original = taiwan_official.governed_taiwan_calendar_evidence
    calendar, digest = _make_synthetic_calendar_snapshot(
        "2026-10-02", coverage_start="2026-10-01", coverage_end="2026-10-05", holidays={},
        trading_days=["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-05"])

    def governed(*, venue: str, trade_date: str):
        if "2026-10-01" <= trade_date <= "2026-10-05":
            return calendar["calendar_evidence"]
        return original(venue=venue, trade_date=trade_date)

    snap = None
    if snapshot_day:
        snap = _preflight_snapshot(snapshot_day, calendar_day=snapshot_day)
    with patch.dict(msa.TW_GOVERNED_CALENDAR_PINS, {"twse-synthetic-makeup-v1": digest}), \
         patch.object(taiwan_official, "governed_taiwan_calendar_evidence", governed):
        res = _run_preflight_script(force, when, snap)
        assert (res["status"], res["session_date"]) == ("proceed", expected), res
        assert str(controller_worker._latest_eligible_session("tw-taifex-futures-options-chip", when)) == expected


@pytest.mark.parametrize("explicit,stored,expected", [
    ("2026-12-23", "2026-12-23", ("skipped", "weekend", "2026-12-23")),
    ("2026-12-23", "2026-12-24", ("proceed", None, "2026-12-23")),
    ("2026-12-25", "2026-12-24", ("error", "bounded_trade_date_refused", None)),
    ("2026-12-28", "2026-12-24", ("error", "bounded_trade_date_refused", None)),
    ("2026-12-23T00:00:00", "2026-12-23", ("error", "bounded_trade_date_refused", None)),
])
def test_r22_preflight_honours_the_explicit_broker_date(monkeypatch, explicit, stored, expected) -> None:
    profile = ("tw-finmind-broker-daily-report", "tw_broker_top")
    monkeypatch.setenv("SOURCE_INGEST_BOUNDED_TRADE_DATE", explicit)
    result = _run_preflight_script(
        False, datetime.fromisoformat("2026-12-26T08:25:00+08:00"),
        _preflight_snapshot("2026-12-24", calendar_day="2026-12-26"), profile=profile,
        readback=_preflight_readback(profile, stored), source_records=_preflight_broker_coverage(stored))
    status, reason, session = expected
    assert result["status"] == status, result
    assert reason is None or result["reason"] == reason, result
    assert session is None or result["session_date"] == session, result


@pytest.mark.parametrize("cid,source_id", [
    ("tw-official-twse-margin-balances", None),
    ("tw-official-twse-margin-balances", "tw-official:tw_margin_short_balance:TPEx:9999:abc"),
    ("tw-official-twse-margin-balances", "tw-official:tw_margin_short_balance:TWSE:9999:abc"),
    ("ssf", None),
    ("ssf", "tw-taifex:taifex_ssf_contracts:ZZF"),
    ("ssf", "tw-taifex:taifex_ssf_contracts:::abc"),
    ("ssf", "tw-taifex:taifex_ssf_contracts:ZZF:202701:abc"),
])
def test_r22_record_source_id_must_name_the_stored_row(tmp_path: Path, monkeypatch, cid, source_id) -> None:
    """The writer's own id passes both gates; an id naming another market, stock or contract passes neither."""
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import _dated_call

    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    if cid == "ssf":
        call, symbols = _dated_call("ssf", "2026-12-24")[0], "2000.TW,2001.TW"
    else:
        call, symbols = _r8_plain_call(cid, _r8_plain_payload(cid)), "2330.TW"

    def tamper_state(state, _receipts):
        if source_id is not None:
            state["latest_source_record"]["source_id"] = source_id

    proc, preflight, _ = _r8_store_and_replay(
        tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00", symbols=symbols,
        tamper_state=tamper_state)
    if source_id is None:
        assert (proc.returncode, preflight["status"]) == (0, "skipped"), (proc.stderr, preflight)
    else:
        assert proc.returncode != 0 and preflight["status"] == "proceed", (proc.stdout, preflight)


@pytest.mark.parametrize("day,written", [
    ("2026-12-24", True), ("2026-12-25", False), ("2026-12-26", False), ("2099-01-05", False),
])
def test_r22_broker_dlq_replay_cannot_fetch_or_write_a_closed_or_unpublished_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: str, written: bool,
) -> None:
    """A failed frontier keeps the date it was enqueued with; its replay answers to the same gate as a new run."""
    from services.foundation import EnvironmentScope, EventEnvelope, TraceContext
    from services.source_ingestion.connectors import finmind_taiwan
    from services.source_ingestion.runtime import SourceIngestionRuntime

    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "rt"))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("FINMIND_API_TOKEN", "offline-token")
    requests: list[str] = []

    def transport(self, url, *, token, max_bytes=0):
        requests.append(url)
        row = {"stock_id": "2330", "date": day, "securities_trader": "A", "securities_trader_id": "1",
               "price": 1, "buy": 10, "sell": 0}
        return json.dumps({"status": 200, "msg": "success", "data": [row]}).encode(), {"request_url": url}

    monkeypatch.setattr(finmind_taiwan.FinMindLiveFetcher, "_get_raw", transport)
    runtime = SourceIngestionRuntime()
    cid = "tw-finmind-broker-daily-report"
    adapter = finmind_taiwan.FinMindTaiwanBrokerDailyReportAdapter()
    fetch = {**adapter.fetch_config(), "request": {"symbols": ["2330"], "run_date": day}}
    runtime.connector_store.upsert_config(adapter.connector(), fetch)
    frontier = runtime.store.enqueue_frontier(connector_id=cid, available_at="2026-12-24T11:00:00Z", max_attempts=1)
    runtime.store.claim_frontier(frontier.frontier_id)
    runtime.store.fail_frontier(frontier.frontier_id, error="external egress denied", backoff_seconds=0)
    event = EventEnvelope.new(
        event_type="source_ingestion.scheduled_run_failed", aggregate_type="source_ingest_run",
        aggregate_id="run-r22", sequence_no=1, trace=TraceContext.new(environment=EnvironmentScope(name="dev")),
        producer_service="source-ingestion", payload={"connector_id": cid, "frontier_id": frontier.frontier_id},
    )
    if written:
        runtime.pipeline.replay_source_event(event)
    else:
        with pytest.raises(Exception, match="did not complete"):
            runtime.pipeline.replay_source_event(event)
    assert len(requests) == (1 if written else 0), requests
    assert bool(list((tmp_path / "store").rglob(f"date={day}*"))) is written


@pytest.mark.parametrize("cid", ["tw-official-twse-margin-balances", "tw-official-tpex-margin-balances"])
def test_r23_chain_claim_without_any_comparable_balance_is_not_complete(tmp_path: Path, monkeypatch, cid: str) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    key = "SecuritiesCompanyCode" if "tpex" in cid else "Code"

    def change(meta: dict, stored: dict) -> None:
        for holder in (meta, meta["normalized_row"]):
            holder["raw_row"] = {key: "2330"}
            holder["ingest_time"] = "2026-12-25T00:25:00Z"
            holder.pop("payload_raw_dates", None)
        for name in ("margin_previous_balance", "margin_balance", "short_previous_balance", "short_balance"):
            meta["normalized_row"][name] = None
        meta["normalized_row"]["session_chain"] = _r10_chain(cid)

    proc, pf, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW", tamper=change)
    assert proc.returncode != 0 and "session_chain" in proc.stderr, (proc.stderr, proc.stdout)
    assert pf["status"] == "proceed", pf


@pytest.mark.parametrize("cid,field,value", [
    ("tw-taifex-tx-daily", "source_id", (":regular:", ":after_hours:")),
    ("tw-taifex-tx-daily", "raw", ("Contract", "MTX")),
    ("tw-taifex-institutional-positions", "source_id", None),
    ("tw-taifex-put-call", "source_id", (":ALL:", ":OTHER:")),
    ("tw-official-tpex-institutional-flow", "raw", ("SecuritiesCompanyCode", "9999")),
])
def test_r23_record_identity_must_match_its_id_and_raw_row(tmp_path: Path, monkeypatch, cid, field, value) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")

    def change(meta: dict, stored: dict) -> None:
        if field == "raw":
            raws = [h["raw_row"] for h in (meta, meta["normalized_row"]) if h.get("raw_row")]
            assert raws
            for raw in raws:
                raw[value[0]] = value[1]

    def rename(connector: dict, receipts: list) -> None:
        if field == "source_id":
            record = connector["latest_source_record"]
            if value is None:
                parts = record["source_id"].split(":")
                parts[3] = "OTHER"
                record["source_id"] = ":".join(parts)
            else:
                assert value[0] in record["source_id"]
                record["source_id"] = record["source_id"].replace(*value)

    day = "2026-11-17" if cid == "tw-taifex-put-call" else "2026-12-24"
    call = _r8_plain_call(cid, _r8_plain_payload(cid))
    if day == "2026-11-17":
        call = _r8_plain_call(cid, json.loads(
            (_R8_TAIFEX / "put_call_ratio_json_recorded.json").read_text(encoding="utf-8-sig")))
    proc, pf, _ = _r8_store_and_replay(
        tmp_path, call, record_date=day,
        now="2026-11-18T08:25:00+08:00" if day == "2026-11-17" else "2026-12-25T08:25:00+08:00",
        symbols="2330.TW", tamper=change, tamper_state=rename)
    assert proc.returncode != 0 and "storage evidence" in proc.stderr, (proc.stderr, proc.stdout)
    assert pf["status"] == "proceed", pf


@pytest.mark.parametrize("first,second", [("06:49", "06:50"), ("06:50", "06:49"), ("06:50", "06:50")])
def test_r23_preflight_and_prepare_pick_one_session_from_two_clocks(monkeypatch, first: str, second: str) -> None:
    preflight_now, selected = (f"2026-12-25T{clock}:00+08:00" for clock in (first, second))
    monkeypatch.setenv("SOURCE_INGEST_BOUNDED_SESSION_SELECTED_AT", selected)
    cid, ds = "tw-taifex-futures-options-chip", "taifex_ssf_contracts"
    pinned = _run_preflight_script(
        False, datetime.fromisoformat(preflight_now), _preflight_snapshot("2026-12-24", calendar_day="2026-12-25"),
        profile=(cid, ds), readback=None)
    expected = "2026-12-24" if second >= "06:50" else "2026-12-23"
    assert pinned["session_date"] == expected, pinned


@pytest.mark.parametrize("cid,change", [
    ("tw-taifex-tx-daily", lambda m, r: m["normalized_row"].update(contract_id="taifex:MTX:202701:regular")),
    ("tw-official-tpex-institutional-flow", lambda m, r: m["normalized_row"].update(symbol_canonical="9999.TPEX")),
    ("tw-official-twse-margin-balances", lambda m, r: r.update(connector_id="tw-official-tpex-margin-balances")),
    ("tw-official-twse-margin-balances", lambda m, r: r.update(trade_date="2026-12-23")),
])
def test_r24_keyed_and_outer_identity_of_the_record(tmp_path: Path, monkeypatch, cid: str, change) -> None:
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")

    def tamper(connector: dict, receipts: list) -> None:
        record = connector["latest_source_record"]
        change(record["metadata"], record)

    proc, pf, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, _r8_plain_payload(cid)), record_date="2026-12-24",
        now="2026-12-25T08:25:00+08:00", symbols="2330.TW", tamper_state=tamper)
    assert proc.returncode != 0 and "storage evidence" in proc.stderr, (proc.stderr, proc.stdout)
    assert pf["status"] == "proceed", pf


@pytest.mark.parametrize("matched,refused", [(1, True), (2, False)])
def test_r24_readback_judges_the_whole_stored_margin_batch(tmp_path: Path, monkeypatch, matched, refused) -> None:
    cid = "tw-official-twse-margin-balances"
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(tmp_path / "store"))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "run_files")
    payload = _r8_plain_payload(cid)
    payload.append({**payload[0], "Code": "2317"})
    if refused:
        payload[1].update(MarginPurchaseBalancePreviousDay="", ShortSaleBalancePreviousDay="")
    chain = {**_r10_chain(cid), "matched_count": matched, "mismatched_count": 0}

    def change(meta: dict, stored: dict) -> None:
        meta["normalized_row"]["session_chain"] = chain
        for path in (tmp_path / "store" / "normalized").rglob("*.jsonl*"):
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle if line.strip()]
            for row in rows:
                row["metadata"]["normalized_row"]["session_chain"] = chain
            with opener(path, "wt", encoding="utf-8") as handle:
                handle.write("".join(json.dumps(row) + "\n" for row in rows))

    proc, pf, _ = _r8_store_and_replay(
        tmp_path, _r8_plain_call(cid, payload), record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
        symbols="2330.TW", tamper=change)
    if refused:
        assert proc.returncode != 0 and "stored batch" in proc.stderr, (proc.stderr, proc.stdout)
        assert pf["status"] == "proceed", pf
    else:
        assert proc.returncode == 0, proc.stderr
        assert pf["status"] == "skipped", pf


@pytest.mark.parametrize("mode", ["dual", "keyed_only", "run_files"])
@pytest.mark.parametrize("damage", ["none", "first_100", "removed"])
def test_r25_receipt_history_does_not_prove_the_rows_are_still_stored(
    tmp_path: Path, monkeypatch, mode: str, damage: str,
) -> None:
    """The run wrote 105 SSF rows and kept its receipt; the stores then lost rows. A shared extra row stays legal."""
    import gzip

    from services.source_ingestion.daily_bars_store import keyed_dataset_store
    from services.source_ingestion.tests.test_provider_adapter_chip_session_and_bounds import ssf_call

    root = tmp_path / "store"
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(root))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", mode)
    call = ssf_call(21, 5000)
    payload = call["fetch"]["request"]["payload"]
    for table in ("SingleStockFuturesMargining", "DailyMarketReportFut"):
        payload[table] = [{**row, "Date": "20261224"} for row in payload[table]]
    call["job_parameters"]["run_date"] = "2026-12-24"

    def damage_stores(meta: dict, stored: dict) -> None:
        if damage == "none":
            return
        if mode != "run_files":
            store = keyed_dataset_store(root, "taifex_ssf_contracts")
            records = store.records("2026-12-24")
            store.delete_partition("2026-12-24")
            if damage == "first_100":
                store.write_records(records[:100], ingest_run_id="rebuilt")
        if mode != "keyed_only":
            path, = (root / "normalized" / "taifex_ssf_contracts" / "date=2026-12-24").glob("run-r8-1.*")
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8") as handle:
                lines = handle.readlines()
            if damage == "removed":
                path.rename(tmp_path / "isolated")
            else:
                with opener(path, "wt", encoding="utf-8") as handle:
                    handle.writelines(lines[:100])

    proc, pf, _ = _r8_store_and_replay(tmp_path, call, record_date="2026-12-24", now="2026-12-25T08:25:00+08:00",
                                       symbols=",".join(call["job_parameters"]["symbols"]), tamper=damage_stores)
    if damage == "none":
        assert proc.returncode == 0, proc.stderr
        assert pf["status"] != "proceed", pf
    else:
        assert proc.returncode != 0 and "stored" in proc.stderr, (proc.stderr, proc.stdout)
        assert (pf["status"], pf["reason"]) == ("proceed", "coverage_incomplete"), pf


@pytest.mark.parametrize("cid,dataset,framing", [
    ("tw-taifex-tx-daily", "taifex_tx_daily", "chunked"),
    ("tw-official-tpex-institutional-flow", "tw_institutional_flow", "content-length"),
])
def test_r27_cut_http_response_stores_nothing_and_date_stays_due(
        tmp_path: Path, monkeypatch, cid: str, dataset: str, framing: str) -> None:
    """A real HTTP/1.1 body cut after row 93 of 105 goes through the reader on the scheduled path."""
    import http.server
    import threading
    import urllib.request

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.source_ingestion import pipeline
    from services.source_ingestion.api_models import RunScheduledRequest
    from services.source_ingestion.connectors import taiwan_official
    from services.source_ingestion.persona_source_reconciler import chip_profile_provider
    from services.source_ingestion.routers.catalog_controller import create_catalog_controller_router
    from services.source_ingestion.routers.ingest_operations import create_ingest_operations_router
    from services.source_ingestion.runtime import SourceIngestionRuntime

    if dataset == "taifex_tx_daily":
        rows = [{**_R8_TX_ROW, "Contract": contract, "ContractMonth(Week)": str(202701 + i)}
                for contract, count in (("TX", 93), ("MTX", 12)) for i in range(count)]
    else:
        rows = [{"Date": "20261224", "SecuritiesCompanyCode": str(3000 + i)} for i in range(105)]
    body = json.dumps(rows).encode()
    cut_at = len(json.dumps(rows[:93]).encode()) - 1
    server_state = {"cut": True, "requests": 0}

    class _AfterBackoff(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=5)

    class _Official(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            server_state["requests"] += 1
            sent = body[:cut_at] if server_state["cut"] else body
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            if framing == "chunked":
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(sent), sent))
                if not server_state["cut"]:
                    self.wfile.write(b"0\r\n\r\n")
            else:
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(sent)
            self.close_connection = True

        def log_message(self, *args) -> None:
            pass

    store = tmp_path / "store"
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(store))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    monkeypatch.setattr(taiwan_official.time, "sleep", lambda _seconds: None)
    server = http.server.HTTPServer(("127.0.0.1", 0), _Official)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    monkeypatch.setattr(taiwan_official, "open_external_url", lambda request, **kw: opener.open(
        f"http://127.0.0.1:{server.server_port}/", timeout=kw["timeout"]))

    provider = chip_profile_provider(cid)
    runtime = SourceIngestionRuntime()
    fetch = _r8_plain_call(cid, [])["fetch"]
    del fetch["request"]["payload"]
    runtime.connector_store.upsert_config(provider.connector(), fetch)
    runtime.schedule_config_store.upsert_schedule(cid, interval_seconds=86400, enabled=True)
    app = FastAPI()
    app.include_router(create_ingest_operations_router(runtime))
    app.include_router(create_catalog_controller_router(runtime))
    client = TestClient(app)

    def scheduled_run() -> tuple[dict, list, dict]:
        outcome = runtime.pipeline.run_scheduled_connectors(RunScheduledRequest(
            max_concurrency=1, force_connector_ids=[cid], exclusive_connector_ids=[cid]))
        receipts = client.get("/api/source-ingest/receipts", params={"connector_id": cid}).json()["receipts"]
        readback = client.get("/api/source-ingest/controller/readback",
                              params={"connector_id": cid, "dataset": dataset}).json()
        preflight = _run_preflight_script(
            False, datetime.fromisoformat("2026-12-26T08:25:00+08:00"),
            _preflight_snapshot("2026-12-24", calendar_day="2026-12-26"),
            profile=(cid, dataset), readback=readback, receipts=receipts, active_symbols="2330.TW")
        return outcome, receipts, preflight

    try:
        outcome, receipts, preflight = scheduled_run()
        assert server_state["requests"] >= taiwan_official.OFFICIAL_FETCH_ATTEMPTS
        assert receipts and all(r["status"] != "completed" for r in receipts), receipts
        failure = outcome["failed"][0]["frontier"]["last_error"]
        assert ("IncompleteRead" if framing == "chunked" else "ResponseTruncated") in failure, failure
        assert [p for p in store.rglob("*") if p.is_file()] == []
        assert preflight["status"] == "proceed", preflight

        server_state["cut"] = False
        # The scheduler retries the failed item after its backoff; move only the scheduler clock past it.
        monkeypatch.setattr(pipeline, "datetime", _AfterBackoff)
        _, receipts, preflight = scheduled_run()
        assert any(r["status"] == "completed" and r["normalized_count"] == 105 for r in receipts), receipts
        assert [p for p in store.rglob("*") if p.is_file()]
        assert (preflight["status"], preflight["reason"]) == ("skipped", "weekend"), preflight
    finally:
        server.shutdown()
        server.server_close()


def _r28_harness(tmp_path: Path, monkeypatch, cid: str, ds: str) -> SimpleNamespace:
    """Real prepare, active-universe API, guard, run-scheduled and verifier; only source calls are stubbed."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from services.source_ingestion import controller_worker as cw
    from services.source_ingestion import pipeline, scheduler
    from services.source_ingestion.connectors import finmind_taiwan, taiwan_official
    from services.source_ingestion.connectors.base import SourceConnector
    from services.source_ingestion.routers import catalog_controller
    from services.source_ingestion.routers.ingest_operations import create_ingest_operations_router
    from services.source_ingestion.runtime import SourceIngestionRuntime

    clock = {"now": datetime.fromisoformat("2026-12-24T16:00:00+08:00"), "served": "20261223", "fetches": 0,
             "down": False}

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"].astimezone(tz) if tz else clock["now"].astimezone(timezone.utc).replace(tzinfo=None)

    def _stamp(delta: int = 0) -> str:
        return (clock["now"].astimezone(timezone.utc) + timedelta(seconds=delta)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _fetch(self, **_kwargs) -> dict[str, Any]:
        clock["fetches"] += 1
        if clock["down"]:
            raise TimeoutError("source timeout")
        day = clock["served"]
        pairs = (("AAF", "2330"), ("ABF", "2317"))
        return {
            "SingleStockFuturesMargining": [{"Contract": c, "UnderlyingSecurityCode": u, "Date": day} for c, u in pairs],
            "SingleStockFuturesETFMargining": [],
            "DailyMarketReportFut": [{
                "Date": day, "Contract": c, "ContractMonth(Week)": "202701", "TradingSession": "一般",
                "SettlementPrice": "100", "Volume": "1", "OpenInterest": "1"} for c, _ in pairs],
            "FinalSettlementPriceSSF": [],
            "stockLists": {c[:2]: {"unit": 2000, "underlying_code": u} for c, u in pairs},
        }

    def _finmind(request, **_kwargs):
        clock["fetches"] += 1
        if clock["down"]:
            raise TimeoutError("source timeout")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)
        rows = [{"date": query["date"][0], "stock_id": query["data_id"][0], "securities_trader": "A",
                 "securities_trader_id": "1000", "price": 100, "buy": 2000, "sell": 1000}]
        response = MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.headers = {}
        response.__enter__.return_value.read.return_value = json.dumps(
            {"status": 200, "msg": "success", "data": rows}).encode()
        return response

    store = tmp_path / "store"
    token = "r28-offline-controller-token-000000"
    auth = {"Authorization": f"Bearer {token}"}
    monkeypatch.setenv("SOURCE_INGEST_CONTROLLER_TOKEN", token)
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(store))
    monkeypatch.setenv("PANTHEON_KEYED_DATASETS_WRITE", "dual")
    monkeypatch.setattr(taiwan_official.TaifexDerivativesChipAdapter, "_fetch_ssf_payload", _fetch)
    monkeypatch.setenv("FINMIND_API_TOKEN", "r28-offline-token")
    monkeypatch.setenv("BROKER_WHOLE_MARKET_DISABLED", "true")
    monkeypatch.setattr(finmind_taiwan, "open_external_url", _finmind)
    monkeypatch.setattr(finmind_taiwan, "datetime", _Clock)
    monkeypatch.setattr(scheduler, "_utc_now", _stamp)
    monkeypatch.setattr(scheduler, "_utc_after", _stamp)
    monkeypatch.setattr(pipeline, "datetime", _Clock)
    monkeypatch.setattr(catalog_controller, "datetime", _Clock)

    api: dict[str, Any] = {}

    def _restart() -> None:
        api["runtime"] = SourceIngestionRuntime()
        app = FastAPI()
        app.include_router(create_ingest_operations_router(api["runtime"]))
        app.include_router(catalog_controller.create_catalog_controller_router(api["runtime"]))
        api["client"] = TestClient(app)

    _restart()

    def _run_scheduled() -> Any:
        return api["client"].post("/api/source-ingest/run-scheduled", headers=auth, json={
            "max_concurrency": 1, "force_connector_ids": [cid], "exclusive_connector_ids": [cid]})

    def _urlopen(req, *, timeout=30.0):
        path = urllib.parse.urlparse(req.full_url).path
        # Provisioning writes (tenant-JWT fenced) go straight to the runtime stores; scheduling is the real API.
        if path.endswith("/reconcile"):
            payload: Any = {}
        elif path == "/api/source-ingest/connectors":
            body = json.loads(req.data)
            api["runtime"].connector_store.upsert_config(SourceConnector.from_dict(body["connector"]), body["fetch"])
            payload = {}
        elif req.get_method() == "PUT":
            api["runtime"].schedule_config_store.upsert_schedule(cid, **json.loads(req.data))
            payload = {}
        else:
            answer = api["client"].request(req.get_method(), path, content=req.data,
                                    headers={"Content-Type": "application/json", **auth})
            assert answer.status_code < 300, (path, answer.text)
            payload = answer.json()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        return response

    script = _deploy_script_text()
    prepare_body = script.split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]
    verify_body = script.split("verify_bounded_source_refresh_readback() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]

    records_body = script.split("<<'FINMIND_RECORDS_PY' || return 1\n", 1)[1].split("\nFINMIND_RECORDS_PY", 1)[0]

    def _records(since: str = "") -> Path | None:
        """The deploy script's own authenticated source-records fetch (broker profile only)."""
        if cid != "tw-finmind-broker-daily-report":
            return None

        def _get(req, *, timeout=30.0):
            parsed = urllib.parse.urlsplit(req.full_url)
            repository = api["runtime"].evidence_repository
            kind, key = parsed.path.rsplit("/", 2)[-2:]
            key = urllib.parse.unquote(key)
            # Connectors are written to the store without tenant provisioning, so the two tenant-owned
            # evidence reads are answered from the same repository.
            if kind == "bundles":
                payload: Any = {"bundle": repository.get_bundle(key).to_dict()}
            elif kind == "source-records":
                payload = {"source_record": repository.get_source_record(key).to_dict()}
            else:
                payload = api["client"].get(f"{parsed.path}?{parsed.query}").json()
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps(payload).encode()
            return response

        with patch("urllib.request.urlopen", side_effect=_get):
            proc = _exec_embedded_python(
                records_body, [since], label="r28-records", fixed_now=clock["now"].isoformat(),
                env={"PANTHEON_RUNTIME_JWT_SECRET": "r28-offline-jwt-secret-000000000000",
                     "SOURCE_INGEST_DEFAULT_TENANT_ID": "tenant-r28"})
        assert proc.returncode == 0, proc.stderr
        path = tmp_path / "records.json"
        path.write_text(proc.stdout, encoding="utf-8")
        return path

    def _readback() -> tuple[dict, list]:
        return (api["client"].get("/api/source-ingest/controller/readback",
                           params={"connector_id": cid, "dataset": ds}).json(),
                api["client"].get("/api/source-ingest/receipts", params={"connector_id": cid}).json()["receipts"])

    def _preflight(active: str) -> dict[str, Any]:
        readback, receipts = _readback()
        today = clock["now"].date().isoformat()
        records = _records()
        return _run_preflight_script(
            False, clock["now"], _preflight_snapshot("2026-12-24", calendar_day=today), profile=(cid, ds),
            readback=readback, receipts=receipts, active_symbols=active,
            source_records=json.loads(records.read_text())["source_records"] if records else None)

    def _prepare(active: str) -> dict[str, Any]:
        meta_path = tmp_path / "meta.json"
        with patch("urllib.request.urlopen", side_effect=_urlopen):
            proc = _exec_embedded_python(
                prepare_body, [cid, ds, active], label="r28-prepare", fixed_now=clock["now"].isoformat(),
                env={"SOURCE_INGEST_API_URL": "http://prepare.test", "SOURCE_INGEST_CONTROLLER_TOKEN": token,
                     "BOUNDED_PREPARE_SCHEDULE_META_PATH": str(meta_path)})
        assert proc.returncode == 0, proc.stderr
        return json.loads(meta_path.read_text(encoding="utf-8"))

    def _tick_and_verify(active: str, meta: dict[str, Any]) -> Any:
        cw._validate_expected_frontier_queue_head(
            frontier_items=api["client"].get("/api/source-ingest/frontier").json()["frontier"],
            exclusive_connector_ids=[cid], expected_frontier_ids=meta["selected_frontier_ids"],
            expected_run_date=meta["selected_run_date"], max_concurrency=1, now_dt=clock["now"])
        started = _stamp()
        answer = _run_scheduled()
        assert answer.status_code == 200, answer.text
        (tmp_path / "scheduler.log").write_text(
            json.dumps({"ran_frontier_runs": cw._extract_ran_frontier_runs(answer.json(), [cid])}) + "\n")
        readback, receipts = _readback()
        for name, payload in (("receipts", {"receipts": receipts}), ("readback", readback), ("projection", {})):
            (tmp_path / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
        records = _records(started)
        return _exec_embedded_python(
            verify_body, [cid, started, str(tmp_path / "receipts.json"), str(tmp_path / "readback.json"),
                          str(tmp_path / "projection.json"), active, ds],
            label="r28-verify", fixed_now=_stamp(),
            env={"TW_REFRESH_SHARED_HELPERS_PY": _shared_tw_refresh_helpers_py(script),
                 "BOUNDED_REFRESH_SCHEDULER_LOG_PATH": str(tmp_path / "scheduler.log"),
                 "BOUNDED_REFRESH_SELECTED_FRONTIER_IDS": ",".join(meta["selected_frontier_ids"]),
                 "BOUNDED_REFRESH_SELECTED_RUN_DATE": meta["selected_run_date"],
                 "FINMIND_SOURCE_RECORDS_PATH": str(records or "")})

    return SimpleNamespace(
        api=api, clock=clock, store=store, stamp=_stamp, restart=_restart, run_scheduled=_run_scheduled,
        preflight=_preflight, prepare=_prepare, tick_and_verify=_tick_and_verify,
        frontier=lambda: api["client"].get("/api/source-ingest/frontier").json()["frontier"])


@pytest.mark.parametrize("cut,again,symbols", [
    ("before_claim", "2026-12-25T15:00:00+08:00", "2330.TW"),
    ("source_timeout", "2026-12-25T15:00:00+08:00", "2330.TW"),
    ("after_claim", "2026-12-25T15:00:00+08:00", "2330.TW"),
    ("before_claim", "2026-12-25T15:00:00+08:00", "2330.TW,2317.TW"),
    ("before_claim", "2026-12-24T16:30:00+08:00", "2330.TW"),
    ("after_claim", "2026-12-24T16:30:00+08:00", "2330.TW"),
    ("source_timeout", "2026-12-24T16:30:00+08:00", "2330.TW"),
])
def test_r28_left_over_ssf_job_never_blocks_the_published_session(
        tmp_path: Path, monkeypatch, cut: str, again: str, symbols: str) -> None:
    """A run cut off part-way leaves its job; later runs finish it and store the published session."""
    cid, ds = "tw-taifex-futures-options-chip", "taifex_ssf_contracts"
    h = _r28_harness(tmp_path, monkeypatch, cid, ds)
    clock, store, _stamp, _prepare, _preflight, _tick_and_verify = (
        h.clock, h.store, h.stamp, h.prepare, h.preflight, h.tick_and_verify)
    runtime = h.api["runtime"]

    # Run 1 is cut off: before the claim, after it, or by a source timeout that leaves a retry.
    left = _prepare("2330.TW")["selected_frontier_ids"]
    if cut == "after_claim":
        assert [f.frontier_id for f in runtime.store.claim_due_frontier(limit=1, now=_stamp())] == left
    elif cut == "source_timeout":
        clock["down"] = True
        h.run_scheduled()
        assert runtime.store.get_frontier(left[0]).status == "retry"
        clock["down"] = False

    clock["now"] = datetime.fromisoformat(again)
    next_day = clock["now"].day == 25
    clock["served"] = "20261224" if next_day else "20261223"
    wanted = "2026-12-24" if next_day else "2026-12-23"
    runs = 0
    while _preflight(symbols)["status"] == "proceed":
        runs += 1
        assert runs <= 2, "the published session must be stored one run later at most"
        meta = _prepare(symbols)
        if runs == 1:
            assert meta["selected_frontier_ids"] == left, meta
        before = clock["fetches"]
        proc = _tick_and_verify(symbols, meta)
        assert clock["fetches"] - before == 1, proc.stderr
        if runs == 1 and "," in symbols:  # The left-over job lacks the added symbol: never reported as covered.
            assert proc.returncode != 0 and "outside active scope" in proc.stderr, proc.stderr
        else:
            assert proc.returncode == 0, proc.stderr
        clock["now"] += timedelta(minutes=10)
        time_mod.sleep(1.1)  # Receipt finish times are real, whole-second clock readings.
    assert runs == (2 if "," in symbols else 1)
    assert runtime.store.get_frontier(left[0]).status == "done"
    partition = store / "normalized" / ds / f"date={wanted}"
    assert list(partition.iterdir()), proc.stderr
    final = _preflight(symbols)
    assert final["status"] in {"skipped", "noop"}, final


@pytest.mark.parametrize("cid,ds", CHIP_PROFILES)
@pytest.mark.parametrize("case", ["third_run_stores", "third_run_times_out", "undated_retry_at_start"])
def test_r30_exhausted_or_undated_job_never_stops_the_catch_up(
        tmp_path: Path, monkeypatch, case: str, cid: str, ds: str) -> None:
    """Restarts and source timeouts only: a later scheduled run stores the published session by itself."""
    from services.source_ingestion import controller_worker as cw

    h = _r28_harness(tmp_path, monkeypatch, cid, ds)
    clock = h.clock
    clock["served"] = "20261224"
    log: list[tuple[str, int, str]] = []

    def scheduled(at: str, *, down: bool = False) -> None:
        clock["now"], clock["down"] = datetime.fromisoformat(at), down
        before = clock["fetches"]
        if h.preflight("2330.TW")["status"] != "proceed":
            log.append((at, clock["fetches"] - before, "nothing_due"))
            return
        meta = h.prepare("2330.TW")
        try:
            proc = h.tick_and_verify("2330.TW", meta)
        except cw.ControllerTickError as exc:
            log.append((at, clock["fetches"] - before, f"guard: {exc}"))
            return
        log.append((at, clock["fetches"] - before, "fresh" if proc.returncode == 0 else proc.stderr))
        time_mod.sleep(1.1)  # Receipt finish times are real, whole-second clock readings.

    if case == "undated_retry_at_start":
        clock["now"] = datetime.fromisoformat("2026-12-25T07:00:00+08:00")
        scheduler_store = h.api["runtime"].store
        job = scheduler_store.enqueue_frontier(
            connector_id=cid, trace_id="scheduled-r30", trigger_type="scheduled", max_attempts=2,
            available_at=h.stamp())
        scheduler_store.claim_frontier(job.frontier_id, now=h.stamp())
        scheduler_store.fail_frontier(job.frontier_id, error="source timeout", backoff_seconds=60)
    else:
        clock["now"], clock["down"] = datetime.fromisoformat("2026-12-25T07:30:00+08:00"), True
        h.prepare("2330.TW")
        h.run_scheduled()
        clock["now"] = datetime.fromisoformat("2026-12-25T08:30:00+08:00")
        assert len(h.api["runtime"].store.claim_due_frontier(limit=1, now=h.stamp())) == 1  # Cut off here.
        h.restart()
        scheduled("2026-12-25T15:00:00+08:00", down=case == "third_run_times_out")

    for at in ("2026-12-26T07:30:00+08:00", "2026-12-26T15:00:00+08:00",
               "2026-12-27T15:00:00+08:00", "2026-12-28T07:30:00+08:00"):
        scheduled(at)

    assert not [entry for entry in log if entry[2].startswith("guard")], log
    assert list((h.store / "normalized" / ds / "date=2026-12-24").iterdir()), log
    stored = next(i for i, entry in enumerate(log) if entry[2] == "fresh")
    assert [entry[1:] for entry in log[stored + 1:]] == [(0, "nothing_due")] * (len(log) - stored - 1), log
    assert len(log) - stored - 1 >= 2, log
    assert all(n <= 1 for at, n, _ in log if not (case == "third_run_times_out" and at.startswith("2026-12-25"))), log
    assert not [item for item in h.frontier() if item["status"] in {"queued", "running", "retry"}], h.frontier()


def test_r28_guard_keeps_a_live_running_job_exclusive() -> None:
    from services.source_ingestion import controller_worker as cw

    now = datetime.fromisoformat("2026-12-25T07:00:00+00:00")
    item = {"frontier_id": "old", "connector_id": "c", "status": "running", "attempts": 1, "max_attempts": 2,
            "updated_at": "2026-12-25T06:56:00Z", "job_parameters": {"run_date": "2026-12-23"}}
    new = {"frontier_id": "new", "connector_id": "c", "status": "queued",
           "available_at": "2026-12-25T06:59:00Z", "job_parameters": {"run_date": "2026-12-24"}}
    kwargs = dict(exclusive_connector_ids=["c"], expected_frontier_ids=["new"], expected_run_date="2026-12-24",
                  max_concurrency=1, now_dt=now)
    with pytest.raises(cw.ControllerTickError, match="running"):
        cw._validate_expected_frontier_queue_head(frontier_items=[item, new], **kwargs)
    for attempts in (1, 2):
        expired = {**item, "updated_at": "2026-12-25T06:55:00Z", "attempts": attempts}
        cw._validate_expected_frontier_queue_head(frontier_items=[expired, new], **kwargs)
    with pytest.raises(cw.ControllerTickError, match="running"):  # The same without a run_date.
        cw._validate_expected_frontier_queue_head(frontier_items=[{**item, "job_parameters": {}}, new], **kwargs)


@pytest.mark.parametrize("change,drained", [
    ({}, True),
    ({"status": "retry", "available_at": "2026-12-25T06:00:00Z"}, True),
    ({"status": "running", "updated_at": "2026-12-25T06:00:00Z", "attempts": 1, "max_attempts": 2}, True),
    ({"status": "retry", "available_at": "2026-12-25T08:00:00Z"}, False),
    ({"status": "running", "updated_at": "2026-12-25T06:58:00Z", "attempts": 1, "max_attempts": 2}, False),
    ({"status": "running", "updated_at": "2026-12-25T06:00:00Z", "attempts": 2, "max_attempts": 2}, False),
    ({"status": "done"}, False),
])
def test_r28_prepare_finishes_left_over_broker_batches_before_enqueueing(
        tmp_path: Path, change: dict, drained: bool) -> None:
    cid, ds = "tw-finmind-broker-daily-report", "tw_broker_top"
    left = [{"frontier_id": f"old-{i}", "connector_id": cid, "status": "queued", "available_at": "2026-12-25T05:00:00Z",
             "job_parameters": {"dataset": ds, "symbols": [f"{2300 + i}.TW"], "run_date": "2026-12-23"}, **change}
            for i in range(2)]
    posted: list[str] = []

    def _urlopen(req, *, timeout=30.0):
        path = urllib.parse.urlparse(req.full_url).path
        posted.append(path)
        payload: dict[str, Any] = {}
        if path.endswith("/frontier"):
            payload = {"frontier": left}
        elif path.endswith("/active-universe/schedule"):
            body = json.loads(req.data)
            payload = {"enqueued": [{"frontier_id": "new", "connector_id": cid, "job_parameters": {
                "dataset": ds, "symbols": [m["symbol"] for m in body["members"]], "run_date": body["run_date"]}}]}
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        return response

    meta_path = tmp_path / "meta.json"
    body = _deploy_script_text().split("<<'PREPARE_DATASET_PY'\n", 1)[1].split("\nPREPARE_DATASET_PY", 1)[0]
    with patch("urllib.request.urlopen", side_effect=_urlopen):
        proc = _exec_embedded_python(
            body, [cid, ds, "2330.TW"], label="r28-broker", fixed_now="2026-12-25T07:00:00Z",
            env={"SOURCE_INGEST_API_URL": "http://prepare.test", "SOURCE_INGEST_CONTROLLER_TOKEN": "t",
                 "SOURCE_INGEST_BOUNDED_TRADE_DATE": "", "BOUNDED_PREPARE_SCHEDULE_META_PATH": str(meta_path)})
    assert proc.returncode == 0, proc.stderr
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert any(p.endswith("/active-universe/schedule") for p in posted) is not drained
    assert meta["selected_frontier_ids"] == (["old-0", "old-1"] if drained else ["new"]), meta
    assert meta["deferred_older_session"] is drained
