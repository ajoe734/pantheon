#!/usr/bin/env python3
"""Post-deploy acceptance stage for the dev pair (RC1 step 5).

The stage runs AFTER a deploy has been switched and verified.  It never rolls
anything back and never fails the run: every outcome, including an internal
error, becomes the ``acceptance`` verdict (pending / passed / failed) and the
process exits 0.  ``deploymentState`` of the hosted manifest is not touched.

Inputs
  * feature probes    executable files directly inside ``acceptance/probes/``
    (contract: ``acceptance/README.md``)
  * built-in read-only deployed pair identity and Management cross-page checks
  * after the probes, the existing execute-plans management page crawl
    (``scripts/accept-management-hosted-production.mjs`` at the deployed
    frontend commit) as ``check:management-crawl``, read-only, as the viewer

Growth bound: the verdict is ONE small JSON document that the caller replaces
(one verdict per release run, kept as a workflow artifact).  Per-check output is truncated and the number of
checks is capped, so nothing here can grow without bound.
"""

from __future__ import annotations

import argparse
import ast
import base64
import functools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "pantheon.dev-acceptance-verdict.v1"
SELF_OWNER = "DEV-DEPLOY-ACCEPTANCE-STAGE-20261117"
SKIP_EXIT = 77
DETAIL_LIMIT = 2000
MAX_CHECKS = 200
DEFAULT_TIMEOUT = 300
OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
OWNER_HEADER_RE = re.compile(r"^\s*(?:#|//)\s*acceptance-owner:\s*(\S+)\s*$")
COMPOSE_PROJECT = "pantheon"
COMPOSE_SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
COMPOSE_SERVICE_HEADER_RE = re.compile(r"^\s*(?:#|//)\s*acceptance-compose-service:\s*(.*?)\s*$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HEADER_LINES = 20
SSH_TRANSPORT = Path(__file__).resolve().parent / "dev_vm_ssh.sh"
CONTAINER_UNAVAILABLE_MARKER = "__PANTHEON_STAGE_CONTAINER_UNAVAILABLE__:"
CONTAINER_TRANSPORT_MARKER = "__PANTHEON_STAGE_TRANSPORT_FAILED__:"
CONTAINER_UNAVAILABLE_EXIT = 253
CONTAINER_TRANSPORT_EXIT = 254
CONTAINER_KILL_GRACE_SECONDS = 2
CONTAINER_VM_TIMEOUT_BUFFER_SECONDS = 10
CONTAINER_LOCAL_TIMEOUT_BUFFER_SECONDS = 15
MAX_BUNDLE_MODULES = 32
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
SSH_TRANSPORT_ENV_KEYS = (
    "PATH", "HOME", "LANG",
    "RUNNER_TEMP", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT",
    "DEV_DEPLOY_SSH_HOST", "DEV_DEPLOY_SSH_USER", "REMOTE_USER",
    "DEV_DEPLOY_SSH_PORT", "DEV_DEPLOY_SSH_TIMEOUT",
    "DEV_DEPLOY_SSH_KEY_FILE", "DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE",
)

# In-container POSIX sh watchdog: enforces per-probe timeout inside the container without
# writing any file to the container filesystem. Runs the probe in its own session/process
# group (setsid when available), streams stdin intact on fd 3, terminates the entire probe
# process group (SIGTERM -> grace -> SIGKILL) and exits 124 on timeout, and kills its own
# timer process group immediately when the probe finishes early.
CONTAINER_TIMEOUT_WATCHDOG = (
    "T=\"$1\"; shift; "
    "timed_out=0; child=''; timer=''; pg=''; "
    "cleanup() { "
    "if [ -n \"$child\" ]; then "
    "kill -TERM \"${pg}${child}\" 2>/dev/null || kill -TERM \"$child\" 2>/dev/null || true; "
    "kill -KILL \"${pg}${child}\" 2>/dev/null || kill -KILL \"$child\" 2>/dev/null || true; "
    "fi; "
    "if [ -n \"$timer\" ]; then "
    "kill -TERM \"${pg}${timer}\" 2>/dev/null || kill -TERM \"$timer\" 2>/dev/null || true; "
    "kill -KILL \"${pg}${timer}\" 2>/dev/null || kill -KILL \"$timer\" 2>/dev/null || true; "
    "fi; "
    "}; "
    "trap 'timed_out=1' ALRM; "
    "trap 'cleanup; exit 143' TERM INT HUP; "
    "exec 3<&0; "
    "if command -v setsid >/dev/null 2>&1; then "
    "pg='-'; "
    "setsid \"$@\" <&3 3<&- & "
    "child=$!; "
    "exec 3<&-; "
    "setsid sh -c 'sleep \"$1\" && kill -ALRM \"$2\" 2>/dev/null' _ \"$T\" \"$$\" </dev/null >/dev/null 2>&1 & "
    "timer=$!; "
    "else "
    "\"$@\" <&3 3<&- & "
    "child=$!; "
    "exec 3<&-; "
    "sh -c 'sleep \"$1\" & s=$!; trap \"kill -KILL $s 2>/dev/null; exit 0\" TERM; "
    "wait \"$s\" && kill -ALRM \"$2\" 2>/dev/null' _ \"$T\" \"$$\" </dev/null >/dev/null 2>&1 & "
    "timer=$!; "
    "fi; "
    "if [ \"$timed_out\" -eq 0 ]; then wait \"$child\"; rc=$?; fi; "
    "if [ \"$timed_out\" -eq 1 ]; then "
    "kill -TERM \"${pg}${child}\" 2>/dev/null || kill -TERM \"$child\" 2>/dev/null || true; "
    "i=0; "
    "while [ \"$i\" -lt 20 ]; do "
    "kill -0 \"${pg}${child}\" 2>/dev/null || break; "
    "if sleep 0.1 2>/dev/null; then i=$((i + 1)); else sleep 1; i=$((i + 10)); fi; "
    "done; "
    "kill -KILL \"${pg}${child}\" 2>/dev/null || kill -KILL \"$child\" 2>/dev/null || true; "
    "wait \"$child\" 2>/dev/null || true; "
    "kill -TERM \"${pg}${timer}\" 2>/dev/null || kill -TERM \"$timer\" 2>/dev/null || true; "
    "kill -KILL \"${pg}${timer}\" 2>/dev/null || kill -KILL \"$timer\" 2>/dev/null || true; "
    "wait \"$timer\" 2>/dev/null || true; "
    "exit 124; "
    "fi; "
    "trap '' ALRM; "
    "kill -TERM \"${pg}${timer}\" 2>/dev/null || kill -TERM \"$timer\" 2>/dev/null || true; "
    "kill -KILL \"${pg}${timer}\" 2>/dev/null || kill -KILL \"$timer\" 2>/dev/null || true; "
    "wait \"$timer\" 2>/dev/null || true; "
    "if [ -n \"$pg\" ]; then "
    "kill -TERM \"${pg}${child}\" 2>/dev/null || true; "
    "kill -KILL \"${pg}${child}\" 2>/dev/null || true; "
    "fi; "
    "exit \"$rc\""
)

# Runs a streamed Python probe in memory inside its owning container:
# - acceptance.* helpers come from the streamed stdin payload (nothing written to container disk)
# - services.* modules come from the deployed image at container WORKDIR
# - container env values ending in _SECRET/_TOKEN/_PASSWORD are redacted before leaving the container
CONTAINER_PYTHON_BOOTSTRAP = (
    "import importlib.abc,importlib.util,io,json,os,sys,traceback\n"
    "p=json.load(sys.stdin)\n"
    "mods=p.get('modules') or {}\n"
    "class L(importlib.abc.MetaPathFinder,importlib.abc.Loader):\n"
    " def find_spec(self,n,path,target=None):\n"
    "  if n=='acceptance' and mods:\n"
    "   s=importlib.util.spec_from_loader(n,self,is_package=True);s.submodule_search_locations=[];return s\n"
    "  if n in mods:return importlib.util.spec_from_loader(n,self,origin='<stdin>:'+n)\n"
    "  return None\n"
    " def create_module(self,s):return None\n"
    " def exec_module(self,m):\n"
    "  if m.__name__=='acceptance':m.__path__=[];return\n"
    "  exec(compile(mods[m.__name__],'<stdin>:'+m.__name__,'exec',dont_inherit=True),m.__dict__)\n"
    "if mods:sys.meta_path.insert(0,L())\n"
    "cwd=os.getcwd()\n"
    "if cwd and cwd not in sys.path:sys.path.insert(0,cwd)\n"
    "pf=os.path.abspath(p['probe_rel_path'])\n"
    "sys.argv=[pf]\n"
    "out,err=io.StringIO(),io.StringIO()\n"
    "o0,e0=sys.stdout,sys.stderr\n"
    "rc=0\n"
    "try:\n"
    " sys.stdout,sys.stderr=out,err\n"
    " exec(compile(p['probe_source'],pf,'exec',dont_inherit=True),"
    "{'__name__':'__main__','__file__':pf,'__package__':None})\n"
    "except SystemExit as ex:\n"
    " c=ex.code\n"
    " if c is None:rc=0\n"
    " elif isinstance(c,int):rc=c\n"
    " else:err.write(str(c)+'\\n');rc=1\n"
    "except BaseException:\n"
    " traceback.print_exc(file=err);rc=1\n"
    "finally:\n"
    " sys.stdout,sys.stderr=o0,e0\n"
    " vals=sorted({v for k,v in os.environ.items() "
    "if v and k.endswith(('_SECRET','_TOKEN','_PASSWORD'))},key=len,reverse=True)\n"
    " def rd(t):\n"
    "  for v in vals:t=t.replace(v,'[redacted]')\n"
    "  return t\n"
    " o0.write(rd(out.getvalue()));o0.flush()\n"
    " e0.write(rd(err.getvalue()));e0.flush()\n"
    "sys.exit(rc)\n"
)

# Post-switch management page crawl (ACCEPTANCE-STAGE-POST-SWITCH-CRAWL-20261126).
CRAWL_ID = "check:management-crawl"
CROSS_PAGE_ID = "check:management-cross-page-invariants"
CROSS_PAGE_OWNER = "OPS-MGMT-CROSS-PAGE-INVARIANT-PROBE-20261226"
CRAWL_OWNER = "ACCEPTANCE-STAGE-POST-SWITCH-CRAWL-20261126"
CRAWL_SCRIPT = "scripts/accept-management-hosted-production.mjs"
CRAWL_SCHEMA = "pantheon.dev-acceptance-crawl.v1"
# The pre-switch crawl step (execute-plans Pantheon FE-BFF Integration Gate, "Management hosted
# production acceptance") took 328-421 s in the six gate runs of 2026-11-24 that minted a credential
# (45364275324 421 s, 45401183199 361 s, 45428583657 373 s, 45453849299 328 s, 45472712064 334 s,
# 45500113085 374 s). Limit: the longest plus about 70 % margin.
CRAWL_DEADLINE_SECONDS = 720
CRAWL_ROUTE_TIMEOUT_MS = "45000"   # same per-route limits as the pre-switch gate step
CRAWL_SETTLE_TIMEOUT_MS = "20000"
MAX_CRAWL_ROUTES = 300
MAX_FAILED_ROUTES = 50
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
FAILING_MOCK_FINDINGS = {"seed_fallback_armed", "mock_write_success"}
# Failed-read detail per failed route (ACCEPTANCE-CRAWL-CARRY-FAILED-READS-20261126). execute-plans
# #1108 records routes[].failedReads (counted first, capped 12/route and 300/run upstream); the release
# artifact keeps an allowlisted copy capped at 12 per failed route and 100 per run, so a bad release
# adds at most ~100 small entries. Ok routes carry nothing extra.
FAILED_READ_CAP_PER_ROUTE = 12
FAILED_READ_CAP_PER_RUN = 100
FAILED_READ_REASONS = {"http_status", "network_error", "pending_response", "pending_body",
                       "unexpected_status", "invalid_body"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


REDACTED = "[redacted]"
SECRET_NAME_SUFFIXES = ("_SECRET", "_TOKEN", "_PASSWORD")
OWNER_PROBE = "probe:evolution-research-owner-readback"
PROFILE_PROBE = "probe:persona-risk-profile-change"
PERSONA_IDS = "ACCEPTANCE_EXPECTED_PERSONA_IDS"
OWNER_INPUTS = ("RESEARCH_ALPHA_OWNER_EXPORT", "EVOLUTION_RECOUNT_OWNER_URL",
                "EVOLUTION_RECOUNT_OWNER_TOKEN", "EVOLUTION_RECOUNT_POSTMORTEMS_URL",
                "EVOLUTION_RECOUNT_POSTMORTEMS_TOKEN")
OWNER_CAPTURE = "RESEARCH_ALPHA_OWNER_CAPTURE"
# Repo-controlled capture: the served builder reads the Research owner API itself with this dedicated,
# Research-only, tenant-bound read-only credential (never another service's token). No capture file exists.
OWNER_READ_URL = "RESEARCH_OWNER_READ_URL"
OWNER_READ_TOKEN = "RESEARCH_OWNER_READ_TOKEN"
OWNER_TENANT = "RESEARCH_ALPHA_OWNER_TENANT_ID"
PRIVATE_INPUTS = {*OWNER_INPUTS, PERSONA_IDS, OWNER_CAPTURE, OWNER_TENANT, OWNER_READ_URL, OWNER_READ_TOKEN}
OWNER_ORIGINS = {
    OWNER_READ_URL: "http://research-orchestrator-svc:8101",
    "EVOLUTION_RECOUNT_OWNER_URL": "http://evolution:8093",
    "EVOLUTION_RECOUNT_POSTMORTEMS_URL": "http://postmortems:8091",
}

# Run the image's own probe and sibling verifiers. Give main() an explicit mapping, never
# the BFF's environment. The existing file reader can open the export via an anonymous fd.
OWNER_BOOTSTRAP = """
import json, os, runpy, sys
if os.environ.get("GIT_SHA") != sys.argv[1]:
    sys.exit(2)
os.environ.clear()
inputs, export = json.load(sys.stdin)
with os.fdopen(os.memfd_create("owner"), "wb") as stream:
    stream.write(export.encode())
    stream.flush()
    inputs["RESEARCH_ALPHA_OWNER_EXPORT"] = f"/proc/self/fd/{stream.fileno()}"
    probe = runpy.run_path("/workspace/scripts/acceptance/evolution-research-owner-readback")
    sys.exit(probe["main"](inputs))
"""


def redact(text: str, env: dict) -> str:
    """Replace every non-empty secret-like environment value (and the viewer secret) with [redacted]."""
    names = {"ACCEPTANCE_VIEWER_CLIENT_SECRET", *PRIVATE_INPUTS}
    names.update(name for name in env if name.endswith(SECRET_NAME_SUFFIXES))
    values = {env[name] for name in names if env.get(name)}
    values.update(pid.strip() for pid in env.get(PERSONA_IDS, "").split(",") if pid.strip())
    for value in sorted(values, key=len, reverse=True):
        text = (text or "").replace(value, REDACTED)
    return text or ""


def _clip(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= DETAIL_LIMIT else text[-DETAIL_LIMIT:]


def read_owner(path: Path) -> str | None:
    """Owning task or chain id declared in the first lines of a probe file."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for _ in range(HEADER_LINES):
                match = OWNER_HEADER_RE.match(handle.readline())
                if match and OWNER_RE.match(match.group(1)):
                    return match.group(1)
    except OSError:
        pass
    return None


def _parse_compose_service(path: Path) -> tuple[str | None, str | None]:
    """Return (service, error) for an optional '# acceptance-compose-service: <svc>' header."""
    found: str | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for _ in range(HEADER_LINES):
                line = handle.readline()
                if not line:
                    break
                match = COMPOSE_SERVICE_HEADER_RE.match(line)
                if not match:
                    continue
                candidate = match.group(1).strip()
                if not candidate or not COMPOSE_SERVICE_RE.match(candidate):
                    return None, f"invalid '# acceptance-compose-service' header: {candidate!r}"
                if found is not None and found != candidate:
                    return None, "conflicting '# acceptance-compose-service' headers"
                found = candidate
    except OSError:
        pass
    return found, None


def discover_probes(directory: Path) -> list[dict]:
    """Executable regular files directly inside ``directory`` (no recursion, no dotfiles)."""
    if not directory.is_dir():
        return []
    found = []
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        if path.name.startswith(".") or path.name.endswith((".md", ".json")):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        compose_service, compose_error = _parse_compose_service(path)
        entry = {"id": f"probe:{path.name}", "kind": "probe", "path": path,
                 "owner": read_owner(path), "executable": os.access(path, os.X_OK),
                 "compose_service": compose_service}
        if compose_error:
            entry["compose_service_error"] = compose_error
        found.append(entry)
    return found


DEFAULT_PROBE_DIRS = (Path("acceptance/probes"), Path("scripts/acceptance"))


def discover_probes_in(directories) -> list[dict]:
    """Union of probes across directories; the first directory wins on duplicate ids."""
    found: dict[str, dict] = {}
    for directory in directories:
        for entry in discover_probes(directory):
            found.setdefault(entry["id"], entry)
    return sorted(found.values(), key=lambda e: e["id"])


STATE_PROBES_PATH = Path("acceptance/state_probes.json")
STATE_SCHEMA = "pantheon.dev-acceptance-state-verdict.v1"
STATE_PROBES_SCHEMA = "pantheon.acceptance-state-probes.v1"


def load_state_probes(path: Path = STATE_PROBES_PATH) -> dict[str, dict]:
    """Classification of state probes by probe id (without the ``probe:`` prefix)."""
    if not path.is_file():
        return {}
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schemaVersion") != STATE_PROBES_SCHEMA:
        raise ValueError(f"{path}: unexpected schemaVersion")
    found: dict[str, dict] = {}
    for item in document.get("probes", []):
        if not (isinstance(item, dict) and isinstance(item.get("id"), str) and COMPOSE_SERVICE_RE.match(item["id"])
                and isinstance(item.get("owner"), str) and OWNER_RE.match(item["owner"])
                and isinstance(item.get("reason"), str) and item["reason"].strip()):
            raise ValueError(f"invalid state probe declaration: {item!r}")
        if item["id"] in found:
            raise ValueError(f"duplicate state probe: {item['id']}")
        found[item["id"]] = {"id": item["id"], "owner": item["owner"], "reason": item["reason"]}
    return found


def split_probes(probes: list[dict], state: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """(release probes, state probes) by the classification file."""
    release = [p for p in probes if p["id"].removeprefix("probe:") not in state]
    listed = [p for p in probes if p["id"].removeprefix("probe:") in state]
    return release, listed


def state_probes_field(state: dict[str, dict]) -> list[dict]:
    return [dict(state[key]) for key in sorted(state)]


def _fetch_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def identity_check(*, fe_url: str, bff_url: str, backend_sha: str, frontend_sha: str, fetch=_fetch_json) -> dict:
    """Read-only: the hosted pair still serves exactly the pair that was deployed."""
    manifest = fetch(f"{fe_url.rstrip('/')}/deployment.json")
    version = fetch(f"{bff_url.rstrip('/')}/bff/version")
    problems = []
    if manifest.get("deploymentState") not in {"accepted", "functional-accepted"}:
        problems.append(f"deploymentState={manifest.get('deploymentState')!r}")
    if manifest.get("bffCommit") != backend_sha:
        problems.append("hosted manifest backend SHA differs from the deployed pair")
    if manifest.get("frontendSha") != frontend_sha:
        problems.append("hosted manifest frontend SHA differs from the deployed pair")
    if version.get("source_commit_sha") != backend_sha:
        problems.append("/bff/version source_commit_sha differs from the deployed backend")
    return {"status": "failed" if problems else "passed", "detail": "; ".join(problems)}


def _run_probe(argv: list[str], env: dict, timeout: int) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except OSError as exc:
        return 126, f"could not execute: {exc}"
    # The first line can carry the only structured findings. The caller sanitizes before clipping.
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _run(argv: list[str], env: dict, timeout: int) -> tuple[int, str]:
    code, output = _run_probe(argv, env, timeout)
    return code, _clip(redact(output, env))


def _acceptance_imports(source: str) -> list[str]:
    """Top-level ``acceptance.<module>`` names referenced by import statements in ``source``."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if len(parts) >= 2 and parts[0] == "acceptance" and parts[1].isidentifier():
                    names.append(parts[1])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            parts = node.module.split(".")
            if parts[0] == "acceptance":
                if len(parts) >= 2 and parts[1].isidentifier():
                    names.append(parts[1])
                elif len(parts) == 1:
                    for alias in node.names:
                        if alias.name != "*" and alias.name.isidentifier():
                            names.append(alias.name)
    return sorted(set(names))


def collect_acceptance_modules(probe_path: Path, probe_source: str) -> dict[str, str]:
    """Bundle any ``acceptance/*.py`` helpers transitively imported by ``probe_source``."""
    acceptance_dir = probe_path.parent.parent if probe_path.parent.name == "probes" else probe_path.parent
    pending = _acceptance_imports(probe_source)
    modules: dict[str, str] = {}
    total_bytes = 0
    while pending:
        name = pending.pop(0)
        dotted = f"acceptance.{name}"
        if dotted in modules or name.startswith(("test_", "_")) or name == "conftest":
            continue
        candidate = acceptance_dir / f"{name}.py"
        if candidate.is_symlink() or not candidate.is_file():
            continue
        if len(modules) >= MAX_BUNDLE_MODULES:
            raise ValueError("probe_bundle_module_limit_exceeded")
        text = candidate.read_text(encoding="utf-8")
        total_bytes += len(text.encode("utf-8"))
        if total_bytes > MAX_BUNDLE_BYTES:
            raise ValueError("probe_bundle_size_limit_exceeded")
        modules[dotted] = text
        for child in _acceptance_imports(text):
            if f"acceptance.{child}" not in modules:
                pending.append(child)
    return dict(sorted(modules.items()))


def _probe_exec_plan(probe_path: Path, probe_source: str) -> tuple[list[str], str]:
    """Build (in-container argv, stdin payload) for streaming a probe without container disk writes."""
    first_line = probe_source.splitlines()[0] if probe_source else ""
    shebang = first_line[2:].strip() if first_line.startswith("#!") else ""
    tokens = shebang.split()
    interp = Path(tokens[0]).name if tokens else ""
    if interp == "env" and len(tokens) >= 2:
        interp = Path(tokens[1]).name
    if interp in {"python", "python3"} or interp.startswith("python3."):
        payload = {
            "probe_rel_path": f"acceptance/probes/{probe_path.name}",
            "probe_source": probe_source,
            "modules": collect_acceptance_modules(probe_path, probe_source),
        }
        return ["python3", "-c", CONTAINER_PYTHON_BOOTSTRAP], json.dumps(payload)
    if interp in {"bash", "sh"}:
        return [interp, "-s"], probe_source
    raise ValueError(f"unsupported container probe interpreter: {interp or 'none'}")


def _ssh_transport_env(base_env: dict) -> dict:
    """Strictly allowlist SSH transport variables; never forward runner secrets or tokens."""
    return {key: base_env[key] for key in SSH_TRANSPORT_ENV_KEYS if key in base_env}


def _ssh_transport_missing(env: dict) -> str | None:
    if not (env.get("DEV_DEPLOY_SSH_HOST") or "").strip():
        return "DEV_DEPLOY_SSH_HOST is not set"
    if not ((env.get("DEV_DEPLOY_SSH_USER") or "").strip() or (env.get("REMOTE_USER") or "").strip()):
        return "DEV_DEPLOY_SSH_USER is not set"
    has_default_dir = all((env.get(k) or "").strip() for k in ("RUNNER_TEMP", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    if not (env.get("DEV_DEPLOY_SSH_KEY_FILE") or "").strip() and not has_default_dir:
        return "DEV_DEPLOY_SSH_KEY_FILE is not set"
    if not (env.get("DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE") or "").strip() and not has_default_dir:
        return "DEV_DEPLOY_SSH_KNOWN_HOSTS_FILE is not set"
    return None


def build_container_remote_command(service: str, *, exec_argv: list[str], timeout: int) -> str:
    """Remote POSIX sh command to locate the running compose container in project pantheon and exec."""
    if not COMPOSE_SERVICE_RE.match(service):
        raise ValueError(f"invalid compose service: {service!r}")
    if not exec_argv:
        raise ValueError("exec_argv must not be empty")
    if timeout < 1:
        raise ValueError("timeout must be positive")
    svc_q = shlex.quote(service)
    proj_q = shlex.quote(COMPOSE_PROJECT)
    inner_timeout = int(timeout)
    outer_timeout = inner_timeout + CONTAINER_KILL_GRACE_SECONDS + CONTAINER_VM_TIMEOUT_BUFFER_SECONDS
    watchdog_q = shlex.quote(CONTAINER_TIMEOUT_WATCHDOG)
    exec_cmd = " ".join(shlex.quote(part) for part in exec_argv)
    return (
        f"lines=\"$(docker ps --filter label=com.docker.compose.project={proj_q} "
        f"--filter label=com.docker.compose.service={svc_q} "
        f"--filter status=running "
        f"--format '{{{{.ID}}}}|{{{{.Label \"com.docker.compose.oneoff\"}}}}' 2>&1)\" "
        f"|| {{ printf '%s%s\\n' {shlex.quote(CONTAINER_TRANSPORT_MARKER)} \"docker_ps_failed\" >&2; "
        f"exit {CONTAINER_TRANSPORT_EXIT}; }}; "
        "cid=\"\"; "
        "while IFS= read -r row; do "
        "case \"$row\" in \"\"|*\"|True\") continue ;; *) cid=\"${row%%|*}\"; break ;; esac; "
        "done <<__PANTHEON_PS_EOF__\n"
        "$lines\n"
        "__PANTHEON_PS_EOF__\n"
        f"if [ -z \"$cid\" ]; then printf '%s%s\\n' {shlex.quote(CONTAINER_UNAVAILABLE_MARKER)} {svc_q} >&2; "
        f"exit {CONTAINER_UNAVAILABLE_EXIT}; fi; "
        f"exec timeout {outer_timeout}s docker exec -i \"$cid\" sh -c {watchdog_q} _ {inner_timeout} {exec_cmd}"
    )


def _ssh_exec(remote_command: str, *, stdin_text: str, env: dict, timeout: int,
              ssh_script: Path = SSH_TRANSPORT) -> tuple[int, str, str]:
    """Run one remote command over the existing scripts/dev_vm_ssh.sh transport."""
    missing = _ssh_transport_missing(env)
    if missing:
        return CONTAINER_TRANSPORT_EXIT, "", f"{CONTAINER_TRANSPORT_MARKER}{missing}\n"
    if not (ssh_script.is_file() and os.access(ssh_script, os.X_OK)):
        return CONTAINER_TRANSPORT_EXIT, "", f"{CONTAINER_TRANSPORT_MARKER}ssh helper unavailable\n"
    try:
        done = subprocess.run(
            [str(ssh_script), "exec", remote_command],
            input=stdin_text, env=env, capture_output=True, text=True,
            timeout=timeout + CONTAINER_KILL_GRACE_SECONDS + CONTAINER_LOCAL_TIMEOUT_BUFFER_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as exc:
        return CONTAINER_TRANSPORT_EXIT, "", f"{CONTAINER_TRANSPORT_MARKER}{type(exc).__name__}: {exc}\n"
    return done.returncode, done.stdout or "", done.stderr or ""


def _marker_detail(text: str, marker: str) -> str | None:
    for line in (text or "").splitlines():
        if marker in line:
            return line.split(marker, 1)[1].strip()
    return None


def _run_container_probe(probe: dict, *, base_env: dict, probe_env: dict, timeout: int,
                         transport=_ssh_exec) -> tuple[str, int | None, str, str]:
    """Stream and execute a probe inside its declared hosted compose container.

    Returns (status, exit_code, detail, reason).
    """
    service = probe["compose_service"]
    try:
        probe_source = Path(probe["path"]).read_text(encoding="utf-8")
        exec_argv, stdin_text = _probe_exec_plan(Path(probe["path"]), probe_source)
        remote_command = build_container_remote_command(service, exec_argv=exec_argv, timeout=timeout)
    except (OSError, ValueError) as exc:
        return "failed", None, f"probe_transport_failed: {exc}", "probe_transport_failed"
    transport_env = _ssh_transport_env(base_env)
    try:
        code, stdout, stderr = transport(remote_command, stdin_text=stdin_text, env=transport_env, timeout=timeout)
    except Exception as exc:  # advisory stage: transport exception is a failed probe, never a crash
        return ("failed", None, f"probe_transport_failed: {type(exc).__name__}: {exc}", "probe_transport_failed")
    combined_raw = (stdout or "") + (stderr or "")
    unavail = _marker_detail(stderr, CONTAINER_UNAVAILABLE_MARKER)
    if code == CONTAINER_UNAVAILABLE_EXIT and unavail is not None:
        return ("failed", code,
                f"probe_container_unavailable: no running container for compose service {service!r} "
                f"in project {COMPOSE_PROJECT}", "probe_container_unavailable")
    trans = _marker_detail(stderr, CONTAINER_TRANSPORT_MARKER)
    if code == CONTAINER_TRANSPORT_EXIT and trans is not None:
        return "failed", code, f"probe_transport_failed: {trans}", "probe_transport_failed"
    if code == 2 and "[dev-vm-ssh] ERROR:" in (stderr or ""):
        return "failed", code, f"probe_transport_failed: {(stderr or '').strip()}", "probe_transport_failed"
    if code == 255:
        suffix = f" ({(stderr or '').strip()})" if (stderr or "").strip() else ""
        return "failed", code, f"probe_transport_failed: ssh exited 255{suffix}", "probe_transport_failed"
    if code == 125:
        err_text = (stderr or "").strip()
        if any(token in err_text for token in ("not running", "No such container", "is restarting")):
            return ("failed", code, f"probe_container_unavailable: {err_text}", "probe_container_unavailable")
        return "failed", code, f"probe_transport_failed: docker exec failed ({err_text})", "probe_transport_failed"
    if code == 124:
        redacted = redact(combined_raw, probe_env).strip()
        detail = f"timed out after {timeout}s" if not redacted else _clip(f"timed out after {timeout}s; {redacted}")
        return "failed", 124, detail, ""
    status = "passed" if code == 0 else "skipped" if code == SKIP_EXIT else "failed"
    return status, code, _clip(redact(combined_raw, probe_env)), ""


def _result(item: dict, status: str, *, exit_code: int | None = None, detail: str = "", seconds: float = 0.0) -> dict:
    return {"id": item["id"], "kind": item["kind"], "owner": item.get("owner") or "UNDECLARED",
            "status": status, "exit_code": exit_code, "detail": _clip(detail), "seconds": round(seconds, 2)}


# Only probe-owned labels can enter the summary. Suffixes often contain record IDs,
# exception messages or arbitrary owner text. Even an identifier-shaped string can be private.
DISCOVERY_STAGES = frozenset("""
    external_records hypothesis_cards no_fallback_drafts governed_market_dataset template_search
    templates_evaluated gate_attempts distillation_dead_letters
""".split())
DISCOVERY_CODES = frozenset("""
    unreadable surface_missing count_missing alpha_factory_payload_invalid no_external_records_last_24h
    llm_call_cap_missing llm_calls_over_cap llm_calls_per_source_over_limit ritual_marked_events_since_switch
    no_verified_hypothesis_card_last_24h external_text_drafts_without_verified_card drafts_not_verifiable
    no_governed_snapshot_recorded snapshot_not_governed_market governed_snapshot_future governed_snapshot_stale
    open_demands_never_searched last_search_attempted_nothing last_search_unavailable last_search_stale
    no_template_evaluated evaluation_without_governed_context evaluation_future evaluation_stale
    no_gate_result_in_window gate_attempts_without_result loop_health_payload_invalid
    distillation_state_unobserved distillation_state_stale dead_letter_count_not_reported unresolved_dead_letters
""".split())
DISCOVERY_DETAILS = frozenset("""
    alpha_factory loop_health ritual_events_since_switch collected_text_records llm_calls_today
    alpha_factory_llm_calls alpha_factory_hypothesis_cards alpha_factory_templates alpha_factory_demands
    alpha_factory_runs templates_evaluated passes observation_truncated observation_missing
    observation_missing_for_switch_override ledger_event_timestamp_invalid release_switch_time_missing
    release_switch_time_invalid count_invalid mandate_universe_missing dataset_unavailable
    survivorship_limited below_threshold no_passing_gate_result reason_not_recorded
""".split())
RISK_CODES = frozenset("""
    no_fresh_governed_decision no_fresh_pre_broker_rejection_with_amounts
    no_fresh_broker_position_cash_reconciled_fill served_pair_mismatch deployment_cutoff_in_future
    historical_identity_mismatch historical_rejection_evidence_missing historical_unavailable_misclassified
    unexpected_persona_or_probe_row journey_active_binding_mismatch stage_active_binding_mismatch
    source_read_failed source_identity_or_freshness_invalid served_identity_changed_during_probe
    journey_page_invalid timestamp_timezone_missing persona_identity_missing expected_persona_not_trading
    binding_pool_missing binding_paused active_tenant_binding_missing active_tenant_binding_ambiguous
    pool_owner_identity_or_status_invalid policy_owner_resolution_invalid policy_tenant_mismatch
    policy_stale_or_revoked policy_expired referenced_policy_identity_mismatch required_profile_mapping_unresolved
    no_expected_personas_checked no_effective_policy malformed_policy policy_identity_or_version_missing
    policy_not_active policy_gross_limit_missing policy_limit_invalid policy_not_paper draft_provenance_missing
    draft_single_name_cap_missing_or_not_below_1 draft_cash_reserve_missing_or_not_positive draft_outside_bound
    persona_scope_invalid risk_change_contract_unavailable scoped_pool_identity_missing persisted_pool_scope_invalid
    latest_intent_not_persisted referenced_policy_owner_readback_unavailable referenced_policy_identity_invalid
    effective_tier_or_approval_not_verified effective_null_not_truthful effective_status_without_requested_binding
    pending_request_does_not_hold_risk_increase risk_change_unavailable_or_failed reload_not_authoritative_or_concurrent_edit
    dev_owner_read_failed dev_owner_transport_failed probe_budget_exceeded request_failed response_size_exceeded
    access_token_missing
""".split())
MAX_REASON_CODES = 12
MAX_REPORT_CHARS = 8 * 1024 * 1024


def _reason_codes(probe_id, output):
    """Read the first JSON line of the existing reports, never the rendered text or values."""
    end = output.find("\n", 0, MAX_REPORT_CHARS + 1)
    if end < 0 and len(output) > MAX_REPORT_CHARS:
        return ["report_too_large"]
    try:
        report = json.loads(output if end < 0 else output[:end])
    except (ValueError, RecursionError):
        return []
    if not isinstance(report, dict):
        return []
    codes = []

    def add(code):
        if len(codes) < MAX_REASON_CODES and code not in codes:
            codes.append(code)

    def rows(obj, key):
        return obj[key] if isinstance(obj, dict) and isinstance(obj.get(key), list) else []

    if probe_id == "probe:discovery-pipeline":
        for row in rows(report, "stages"):
            if not isinstance(row, dict) or row.get("status") not in ("failed", "skipped", "pending"):
                continue
            stage, reason = row.get("stage"), row.get("reason")
            if isinstance(stage, str) and stage in DISCOVERY_STAGES and isinstance(reason, str):
                code, *details = reason.split(":", 3)
                parts = [stage, code if code in DISCOVERY_CODES else "other"]
                for part in details[:2]:
                    if part not in DISCOVERY_DETAILS:
                        break
                    parts.append(part)
                add(":".join(parts))
    else:
        # Policy binding prefixes a finding with a Persona ID. Profile change instead
        # lists IDs at the top level and the actual findings inside each Persona.
        personas = report.get("personas")
        groups = personas.values() if probe_id == PROFILE_PROBE and isinstance(personas, dict) else (report,)
        for group in groups:
            for finding in rows(group, "failed") + rows(group, "pending"):
                if isinstance(finding, str):
                    for part in finding.split(":", 2)[:2]:
                        if part in RISK_CODES or re.fullmatch(r"http_[1-5][0-9]{2}", part):
                            add(part)
                            break
    return codes


def _local_owner_recount(identity, env):
    """Keep the standalone, single-origin loopback replay path separate from hosted dev."""
    base = identity["bff_url"].rstrip("/")
    if (env.get("GITHUB_ACTIONS") or not re.fullmatch(r"https?://127\.0\.0\.1(:[0-9]{1,5})?", base)
            or identity["fe_url"].rstrip("/") != base or env.get(OWNER_READ_URL)):
        return False
    return all(not env.get(key) or env[key] == base or env[key].startswith(base + "/")
               for key in OWNER_ORIGINS)


def _owner_config_error(env):
    """The dev workflow grants each bearer to just one Compose origin, never to a runner URL."""
    secrets = {env.get("ACCEPTANCE_VIEWER_CLIENT_SECRET", "").strip()}
    for key, origin in OWNER_ORIGINS.items():
        if key == OWNER_READ_URL and env.get(OWNER_CAPTURE):
            continue  # the approved capture file needs no Research HTTP credential
        url = env.get(key, "").rstrip("/")
        token = env.get(key.removesuffix("_URL") + "_TOKEN", "")
        if not url or not token.strip():
            return "owner_capture_unconfigured" if key == OWNER_READ_URL else "owner_recount_unconfigured"
        if url != origin:
            return "owner_origin_invalid"
        if token in secrets or not token.isascii() or not token.isprintable() or " " in token:
            return "owner_credential_invalid"
        secrets.add(token)
    return ""


def _run_owner_recount(inputs, export, env, identity, transport):
    """Use pinned SSH stdin for private inputs. Discard transport diagnostics and partial reports."""
    command = build_container_remote_command(
        "operator-bff", timeout=DEFAULT_TIMEOUT,
        exec_argv=["python3", "-I", "-S", "-B", "-c", OWNER_BOOTSTRAP, identity["backend_sha"]])
    private = {**inputs, "ACCEPTANCE_BFF_URL": "http://127.0.0.1:8001",
               "ACCEPTANCE_VIEWER_CLIENT_ID": env["ACCEPTANCE_VIEWER_CLIENT_ID"],
               "ACCEPTANCE_VIEWER_CLIENT_SECRET": env["ACCEPTANCE_VIEWER_CLIENT_SECRET"]}
    try:
        code, output, _ = transport(command, stdin_text=json.dumps([private, export]),
                                    env=_ssh_transport_env(env), timeout=DEFAULT_TIMEOUT)
        if code in (0, 1) and len(output.strip()) <= DETAIL_LIMIT:
            report = json.loads(output)
            items = report["items"]
            if (report["schema"] == "pantheon.evolution-research-owner-readback.v1"
                    and set(report) <= {"schema", "items", "needs", "requests"}
                    and set(items) == {"AC1", "AC2", "AC3", "AC4", "AC6"}
                    and all(item["status"] in ("passed", "failed", "missing")
                            and set(item) <= {"status", "needs", "counts", "diffs", "codes"}
                            for item in items.values())
                    and (code == 0) == all(item["status"] == "passed" for item in items.values())):
                return code, output, ""
    except Exception:
        pass  # never surface SSH exceptions, stderr or unrecognized stdout
    return 1, "", "owner_recount_unavailable"


def _research_export(env, identity, transport):
    """Reduce the protected VM capture inside the served BFF image. Never log either stream."""
    path = env.get(OWNER_CAPTURE, "")
    tenant = env.get(OWNER_TENANT, "")
    read_url = env.get(OWNER_READ_URL, "").strip()
    read_token = env.get(OWNER_READ_TOKEN, "").strip()
    collect = not path and bool(read_url and read_token)
    if not (path or collect) or not tenant:
        return None, "owner_capture_unconfigured"
    if collect:
        if not (re.fullmatch(r"https?://[A-Za-z0-9_.-]+(:[0-9]{1,5})?", read_url.rstrip("/"))
                and OWNER_RE.fullmatch(tenant)):
            return None, "owner_capture_invalid"
    elif not (re.fullmatch(r"/[A-Za-z0-9_./-]+\.json", path) and OWNER_RE.fullmatch(tenant)):
        return None, "owner_capture_invalid"
    # The existing viewer establishes only the comparison tenant. No viewer
    # token or projection goes to the builder or supplies any owner field.
    try:
        token = mint_viewer_token(identity["bff_url"], env["ACCEPTANCE_VIEWER_CLIENT_ID"],
                                  env["ACCEPTANCE_VIEWER_CLIENT_SECRET"])
        claims = token.split(".")[1]
        if json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["tenant_id"] != tenant:
            return None, "owner_tenant_mismatch"
    except Exception:
        return None, "owner_tenant_unverified"
    argv = ["python3", "-I", "-B", "/workspace/scripts/build_research_alpha_owner_export.py",
            "--authorized", "--tenant-id", tenant, "--served-pair",
            identity["backend_sha"], identity["frontend_sha"]]
    if collect:
        # The read token travels only on stdin, never in a command line or the remote environment.
        command = build_container_remote_command(
            "operator-bff", timeout=45, exec_argv=argv + ["--collect-url", read_url.rstrip("/")])
        stdin_text = read_token + "\n"
    else:
        command = build_container_remote_command("operator-bff", timeout=45, exec_argv=argv)
        # Accept only a private regular file owned by the pinned deployment user.
        # Redirect on the host so even unscoped owner rows never reach the runner.
        command = (
            'IFS= read -r file && [ -f "$file" ] && [ -O "$file" ] && '
            '[ "$(realpath -e -- "$file")" = "$file" ] || exit 1; '
            'case "$(stat -c %a -- "$file")" in 400|600) ;; *) exit 1 ;; esac; '
            + command + ' < "$file"'
        )
        stdin_text = path + "\n"
    try:
        code, output, _ = transport(command, stdin_text=stdin_text, env=_ssh_transport_env(env), timeout=45)
        if not code and 0 < len(output.encode()) <= 8 * 1024 * 1024:
            sections = json.loads(output)
            if (isinstance(sections, dict) and {"tasks", "runs", "entries"} <= sections.keys()
                    <= {"tasks", "runs", "entries", "personas"}
                    and all(section["tenant_id"] == tenant for section in sections.values())):
                return output, ""
    except Exception:
        pass  # Transport exceptions, decode errors and partial output can contain private data.
    return None, "owner_capture_unavailable"


def _state_inputs(probe, env, identity, revision, *, prepare=False):
    """Only pass operator-supplied inputs for the pair named *before* stage discovery."""
    if probe["id"] == OWNER_PROBE:
        keys, owner, directory = OWNER_INPUTS, "EVOLUTION-RESEARCH-HOSTED-ACCEPT-20261104", "scripts/acceptance"
    elif probe["id"] == PROFILE_PROBE:
        keys, owner, directory = (PERSONA_IDS,), "PAPER-PERSONA-RISK-PROFILE-CHANGE-20261123", "acceptance/probes"
    else:
        return {}, ""
    inputs = {key: env[key] for key in keys if env.get(key, "").strip()}
    if not inputs and not prepare:
        return {}, ""
    name = probe["id"].removeprefix("probe:")
    if (revision != identity["backend_sha"] or probe["owner"] != owner
            or not Path(probe["path"]).match(f"{directory}/{name}")):
        return {}, "input_source_unverified"
    if not (env.get("ACCEPTANCE_BACKEND_SHA") and env.get("ACCEPTANCE_FRONTEND_SHA")):
        return {}, "input_pair_missing"
    if (env["ACCEPTANCE_BACKEND_SHA"] != revision or env["ACCEPTANCE_FRONTEND_SHA"] != identity["frontend_sha"]):
        return {}, "input_pair_mismatch"
    if PERSONA_IDS in inputs:
        ids = [v.strip() for v in inputs[PERSONA_IDS].split(",")]
        if not all(ids) or len(set(ids)) != len(ids) or len(ids) > 3:
            return {}, "invalid_isolated_personas"
    for prefix in ("EVOLUTION_RECOUNT_OWNER", "EVOLUTION_RECOUNT_POSTMORTEMS"):
        if not inputs.get(prefix + "_URL", "").rstrip("/"):
            inputs.pop(prefix + "_TOKEN", None)
            inputs.pop(prefix + "_URL", None)
    return inputs, ""


def run_stage(*, probes: list[dict], identity: dict, base_env: dict, state_revision=None, prepare_owner=None,
              runner=_run_probe, container_transport=_ssh_exec,
              identity_fn=identity_check, clock=time.monotonic) -> dict:
    """Returns the ``checks`` list. Never raises."""
    results = []
    probe_env = {**{k: v for k, v in base_env.items() if k not in PRIVATE_INPUTS},
                 "ACCEPTANCE_BACKEND_SHA": identity["backend_sha"],
                 "ACCEPTANCE_FRONTEND_SHA": identity["frontend_sha"],
                 "ACCEPTANCE_FE_URL": identity["fe_url"], "ACCEPTANCE_BFF_URL": identity["bff_url"]}
    started = clock()
    try:
        outcome = identity_fn(fe_url=identity["fe_url"], bff_url=identity["bff_url"],
                              backend_sha=identity["backend_sha"], frontend_sha=identity["frontend_sha"])
    except Exception as exc:  # advisory stage: an unreachable host is a failed check, not a crash
        outcome = {"status": "failed", "detail": f"identity read failed: {exc}"}
    results.append(_result({"id": "check:deployed-pair-identity", "kind": "check", "owner": SELF_OWNER},
                           outcome["status"], detail=outcome["detail"], seconds=clock() - started))
    for probe in probes:
        if len(results) >= MAX_CHECKS:
            break
        if not probe["owner"]:
            results.append(_result(probe, "failed", detail="probe lacks an '# acceptance-owner: <id>' header"))
            continue
        if not probe["executable"]:
            results.append(_result(probe, "failed", detail="probe is not executable"))
            continue
        if probe.get("compose_service_error"):
            results.append(_result(probe, "failed", detail=probe["compose_service_error"]))
            continue
        if probe.get("compose_service"):
            started = clock()
            status, code, output, reason = _run_container_probe(
                probe, base_env=base_env, probe_env=probe_env, timeout=DEFAULT_TIMEOUT,
                transport=container_transport,
            )
            output = _clip(redact(output, base_env))
            entry = _result(probe, status, exit_code=code, detail=output, seconds=clock() - started)
            if reason:
                entry["reason"] = reason
            results.append(entry)
            continue
        started = clock()
        argv = [str(probe["path"])]
        prepare = probe["id"] == OWNER_PROBE and prepare_owner is not None
        if prepare:
            inputs, export, reason = prepare_owner(probe, state_revision)
        else:
            inputs, reason = _state_inputs(probe, base_env, identity, state_revision)
            export = None
        if prepare and not reason and not _local_owner_recount(identity, base_env):
            code, output, reason = _run_owner_recount(inputs, export, base_env, identity, container_transport)
        else:
            if probe.get("isolated_python") or inputs or prepare:
                # Ignore PYTHONPATH and site (including editable installs of a different checkout).
                argv = [sys.executable, "-I", "-S", "-B", *argv]
            with ExitStack() as files:
                if export:
                    file = files.enter_context(tempfile.NamedTemporaryFile(
                        mode="w", encoding="utf-8", prefix="owner-", suffix=".json", dir=base_env.get("RUNNER_TEMP")))
                    file.write(export)
                    file.flush()
                    inputs["RESEARCH_ALPHA_OWNER_EXPORT"] = file.name
                code, output = runner(argv, {**probe_env, **inputs}, DEFAULT_TIMEOUT)
        status = "passed" if code == 0 else "skipped" if code == SKIP_EXIT else "failed"
        if prepare and reason:
            # Preserve the probe's exit code and per-item diagnostics, but a
            # successful exit cannot attest to missing or unverified inputs.
            status = "failed"
        codes = []
        if code and probe["id"] in ("probe:paper-risk-journey", "probe:discovery-pipeline", PROFILE_PROBE):
            codes = [c for c in _reason_codes(probe["id"], output) if redact(c, base_env) == c]
        if PERSONA_IDS in inputs:
            # The raw profile report contains pool, approval and Persona IDs, including on success.
            # Project before redaction so distinct Persona keys never collapse to one JSON key.
            output = json.dumps({"status": status, "codes": codes})
        output = redact(output, {**base_env, **inputs})
        entry = _result(probe, status, exit_code=code, detail=output, seconds=clock() - started)
        if codes:
            entry["reasonCodes"] = codes
        if reason:
            entry["reason"] = reason
        results.append(entry)
    return results


# --- post-switch management page crawl -------------------------------------------------------------

def _crawl_result(status: str, *, detail: str = "", seconds: float = 0.0, reason: str = "",
                  failed_routes: list | None = None, exit_code: int | None = None) -> dict:
    result = _result({"id": CRAWL_ID, "kind": "check", "owner": CRAWL_OWNER}, status, exit_code=exit_code,
                     detail=detail or reason, seconds=seconds)
    result["required"] = True  # skipped keeps the verdict pending; it is never a pass
    if reason:
        result["reason"] = reason
    if failed_routes is not None:
        result["failedRoutes"] = failed_routes[:MAX_FAILED_ROUTES]
    return result


def mint_viewer_token(bff_url: str, client_id: str, client_secret: str, *, timeout=30) -> str:
    """Exchange the existing read-only viewer identity at /bff/auth/dev-login; the token stays in memory."""
    body = json.dumps({"grant_type": "client_credentials", "client_id": client_id,
                       "client_secret": client_secret}).encode()
    request = urllib.request.Request(f"{bff_url.rstrip('/')}/bff/auth/dev-login", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - pinned dev BFF URL
            token = json.loads(response.read(65537).decode("utf-8")).get("access_token")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise RuntimeError(f"http_{exc.code}") from None
    except Exception as exc:  # never echo the body or the secret
        if isinstance(exc, TimeoutError) or (
            isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)
        ):
            raise TimeoutError("viewer_timeout") from None
        raise RuntimeError(f"request_failed:{type(exc).__name__}") from None
    if not isinstance(token, str) or token.count(".") != 2:
        raise RuntimeError("no_access_token")
    return token.strip()


def run_crawl_process(argv: list[str], *, env: dict, cwd: Path, deadline: int) -> tuple[int | None, str]:
    """Run the crawl in its own process group; on the deadline kill the group (node and Chromium).

    Returns (exit code, output); exit code None means the deadline expired.
    """
    try:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, start_new_session=True)
    except OSError as exc:
        return 126, f"could not execute: {exc}"
    try:
        output, _ = process.communicate(timeout=deadline)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        output, _ = process.communicate()
        return None, output or ""
    return process.returncode, output or ""


def _route_problems(route: dict) -> list[str]:
    problems = []
    status = route.get("status")
    if status != "ok":
        problems.append(str(status))
    counts = route.get("consoleErrorCounts") or {}
    if counts.get("render_crash"):
        problems.append("render_crash_console")
    if counts.get("cors"):
        problems.append("cors_console")
    if (route.get("alias") or {}).get("directRenderFail"):
        problems.append("alias_direct_render")
    if route.get("detailHonestyViolations"):
        problems.append("detail_honesty")
    if any(isinstance(m, dict) and m.get("id") in FAILING_MOCK_FINDINGS for m in route.get("mockFindings") or []):
        problems.append("mock_finding")
    return problems


def _route_error(route: dict) -> str:
    """The render error that names the failure: first render-crash console line, else nav error or data reasons."""
    for entry in route.get("consoleErrors") or []:
        if isinstance(entry, dict) and entry.get("kind") == "render_crash":
            return str(entry.get("text") or "")[:240]
    if route.get("navError"):
        return str(route["navError"])[:240]
    reasons = (route.get("dataCheck") or {}).get("reasons") or []
    return ", ".join(str(r) for r in reasons)[:240]


def _read_path(value) -> str:
    """Pathname only: scheme, host, query (keys and values) and fragment are dropped."""
    text = str(value or "")
    path = urllib.parse.urlsplit(text).path if "://" in text else text.split("?", 1)[0].split("#", 1)[0]
    return path[:200]


def _failed_read(read: dict) -> dict:
    """Allowlisted copy of one execute-plans failedReads entry; every other field is dropped."""
    status = read.get("status")
    entry = {"method": str(read.get("method") or "GET").upper()[:10], "path": _read_path(read.get("path")),
             "status": status if isinstance(status, int) and not isinstance(status, bool) else None,
             "counted": read.get("counted") is True}
    reason = read.get("reason") if read.get("reason") in FAILED_READ_REASONS else None
    if entry["status"] is None:  # error name only: first token, no query, never the free-text message
        error = re.sub(r"\s+", " ", str(read.get("error") or "")).strip()
        entry["error"] = (error.split(" ", 1)[0].split("?", 1)[0] or reason or "request_failed")[:80]
    if reason:
        entry["reason"] = reason
    elapsed = read.get("elapsedMs")
    if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
        entry["elapsedMs"] = max(0, int(elapsed))
    return entry


def _failed_reads(route: dict, budget: int) -> tuple[list[dict], int]:
    """(kept reads, omitted count) for one failed route; counted reads first, capped per route and run."""
    reads = [r for r in route.get("failedReads") or [] if isinstance(r, dict)] \
        if isinstance(route.get("failedReads"), list) else []
    reads = [r for r in reads if r.get("counted") is True] + [r for r in reads if r.get("counted") is not True]
    keep = min(len(reads), FAILED_READ_CAP_PER_ROUTE, max(0, budget))
    upstream = route.get("failedReadsOmitted")
    upstream = upstream if isinstance(upstream, int) and not isinstance(upstream, bool) and upstream > 0 else 0
    return [_failed_read(r) for r in reads[:keep]], len(reads) - keep + upstream


def _first_counted_read(route: dict) -> str:
    read = next((r for r in route.get("failedReads") or [] if r.get("counted")), None)
    if not read:
        return ""
    outcome = read["status"] if read.get("status") is not None else read.get("error", "")
    elapsed = f" {read['elapsedMs']}ms" if "elapsedMs" in read else ""
    return f"; first failed read {read['method']} {read['path']} {outcome}{elapsed}"


def _transport_error(error: str) -> str:
    """Keep the pinned transport's METHOD pathname: message, dropping request query/fragment."""
    request, separator, message = error.partition(": ")
    method, space, path = request.partition(" ")
    if separator and space:
        error = f"{method} {_read_path(path)}: {message}"
    return error[:200]


def summarize_crawl(manifest: dict, *, redact_env: dict | None = None) -> dict:
    """Routes and statuses only: no token, no response body, no request URL query.

    Failed routes also carry a bounded, allowlisted copy of the crawl's failedReads
    (method, path, status or error name, counted, elapsedMs) and failedReadsOmitted.
    Optional pinnedTransport carries at most 20 errors and a terminated-before-send count.
    """
    routes, failed, non_get = [], [], set()
    read_budget = FAILED_READ_CAP_PER_RUN
    for route in (manifest.get("routes") or [])[:MAX_CRAWL_ROUTES]:
        if not isinstance(route, dict):
            continue
        problems = _route_problems(route)
        entry = {"path": str(route.get("path") or ""), "kind": str(route.get("kind") or ""),
                 "status": str(route.get("status") or ""),
                 "dataPass": bool((route.get("dataCheck") or {}).get("pass"))}
        if problems:
            entry["problems"] = problems
            failed_route = {"path": entry["path"], "status": entry["status"], "problems": problems,
                            "error": _route_error(route)}
            if "failedReads" in route or "failedReadsOmitted" in route:  # absent in pre-#1108 manifests
                reads, omitted = _failed_reads(route, read_budget)
                read_budget -= len(reads)
                failed_route["failedReads"] = reads
                failed_route["failedReadsOmitted"] = omitted
            failed.append(failed_route)
        routes.append(entry)
        for request in route.get("bffRequests") or []:
            method = str((request or {}).get("method") or "GET").upper()
            if method not in SAFE_METHODS:
                url = str((request or {}).get("url") or "")
                non_get.add(f"{method} {urllib.parse.urlsplit(url).path if '://' in url else url.split('?', 1)[0]}")
    result = manifest.get("result") or {}
    summary = {"pass": result.get("pass") is True, "overall": str(result.get("overall") or ""),
               "failures": [str(f)[:200] for f in (result.get("failures") or [])][:20],
               "routeCount": len(routes), "routes": routes, "failedRoutes": failed,
               "nonGetRequests": sorted(non_get)[:50]}
    if "pinnedTransport" in manifest:  # absent in older crawl manifests
        transport = manifest["pinnedTransport"]
        summary["pinnedTransport"] = {
            # Redact before clipping so a secret crossing the cap cannot leave an unredacted prefix.
            "errors": [_transport_error(redact(error, redact_env or {}))
                       for error in (transport.get("errors") or [])[:20]],
            "terminatedBeforeSendCount": len(transport.get("terminatedBeforeSend") or []),
        }
    return summary


def _find_manifest(out_dir: Path) -> dict | None:
    candidates = sorted(out_dir.glob("management-hosted-acceptance-*.json"), key=lambda p: p.stat().st_mtime)
    if not candidates:
        return None
    try:
        document = json.loads(candidates[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def crawl_check(*, frontend_dir: Path | None, prepared: str, identity: dict, identity_passed: bool,
                base_env: dict, work_dir: Path, deadline: int = CRAWL_DEADLINE_SECONDS,
                minter=mint_viewer_token, runner=run_crawl_process, clock=time.monotonic) -> tuple[dict, dict]:
    """Run the existing management crawl against the served pair. Returns (verdict check, crawl artifact).

    Never raises for an expected condition: every way the crawl cannot run is ``skipped`` with a reason.
    """
    artifact = {"schemaVersion": CRAWL_SCHEMA, "generatedAt": _now(), "deadlineSeconds": deadline,
                "frontendSha": identity["frontend_sha"], "backendSha": identity["backend_sha"],
                "feUrl": identity["fe_url"], "bffUrl": identity["bff_url"], "script": CRAWL_SCRIPT,
                "identity": "viewer", "readOnly": True}

    def skipped(reason: str, seconds: float = 0.0, detail: str = "") -> tuple[dict, dict]:
        artifact.update({"status": "skipped", "reason": reason, "seconds": round(seconds, 2)})
        return _crawl_result("skipped", reason=reason, detail=detail or f"skipped: {reason}", seconds=seconds), artifact

    if not identity_passed:
        return skipped("stack_not_verified")  # starts only once the served pair is the deployed pair
    if prepared != "success":
        return skipped("frontend_not_prepared", detail=f"skipped: frontend_not_prepared ({prepared or 'not run'})")
    if frontend_dir is None or not (frontend_dir / CRAWL_SCRIPT).is_file():
        return skipped("crawl_script_missing")
    client_id = base_env.get("ACCEPTANCE_VIEWER_CLIENT_ID", "").strip()
    client_secret = base_env.get("ACCEPTANCE_VIEWER_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        return skipped("viewer_credential_missing")
    try:
        token = minter(identity["bff_url"], client_id, client_secret)
    except Exception as exc:
        return skipped("viewer_login_failed", detail=f"skipped: viewer_login_failed ({redact(str(exc), base_env)})")
    out_dir = work_dir / "crawl-output"
    out_dir.mkdir(parents=True, exist_ok=True)
    env = {"PATH": base_env.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": base_env.get("HOME", "/tmp"),
           "LANG": "C.UTF-8", "CI": "1",
           "PANTHEON_FE_BASE_URL": identity["fe_url"], "PANTHEON_BFF_BASE_URL": identity["bff_url"],
           "PANTHEON_AUDIT_OUT_DIR": str(out_dir), "PANTHEON_LOAD_BASELINE_OUT_DIR": str(out_dir),
           "PANTHEON_ACCEPT_ROUTE_TIMEOUT_MS": CRAWL_ROUTE_TIMEOUT_MS,
           "PANTHEON_ACCEPT_SETTLE_TIMEOUT_MS": CRAWL_SETTLE_TIMEOUT_MS,
           "PANTHEON_ACCEPT_CLICK_WRITE_CTAS": "0", "BFF_AUTH_TOKEN": token}
    if base_env.get("PLAYWRIGHT_BROWSERS_PATH"):
        env["PLAYWRIGHT_BROWSERS_PATH"] = base_env["PLAYWRIGHT_BROWSERS_PATH"]
    redact_env = {**base_env, "CRAWL_BEARER_TOKEN": token}
    started = clock()
    code, output = runner(["node", CRAWL_SCRIPT, "--out-dir", str(out_dir)], env=env, cwd=frontend_dir,
                          deadline=deadline)
    seconds = clock() - started
    tail = _clip(redact(output, redact_env))
    if code is None:
        return skipped("crawl_deadline", seconds, detail=f"skipped: crawl_deadline (limit {deadline}s)")
    manifest = _find_manifest(out_dir)
    if manifest is None:
        artifact["outputTail"] = tail[-500:]
        return skipped("crawl_no_report", seconds, detail=f"skipped: crawl_no_report (exit {code}); {tail[-400:]}")
    summary = json.loads(redact(json.dumps(summarize_crawl(manifest, redact_env=redact_env)), redact_env))
    if "pinnedTransport" in summary:
        transport = summary["pinnedTransport"]
        # Redaction can expand a short secret into a longer marker; enforce the final entry cap too.
        transport["errors"] = [error[:200] for error in transport["errors"]]
        artifact["pinnedTransport"] = transport
    artifact.update({"seconds": round(seconds, 2), "exitCode": code, "crawlOverall": summary["overall"],
                     "crawlFailures": summary["failures"], "routeCount": summary["routeCount"],
                     "routes": summary["routes"], "failedRoutes": summary["failedRoutes"],
                     "nonGetRequests": summary["nonGetRequests"]})
    note = f"; non-GET BFF requests seen: {', '.join(summary['nonGetRequests'])}" if summary["nonGetRequests"] else ""
    if summary["pass"]:
        artifact["status"] = "passed"
        return _crawl_result("passed", exit_code=code, seconds=seconds, failed_routes=[],
                             detail=f"{summary['routeCount']} routes crawled; overall {summary['overall']}{note}"), artifact
    artifact["status"] = "failed"
    named = "; ".join(f"{r['path']} ({r['status']}: {r['error']}{_first_counted_read(r)})"
                      for r in summary["failedRoutes"][:10])
    detail = (f"failed routes: {named}" if named else "no failing route") + \
        f"; crawl failures: {', '.join(summary['failures']) or 'none'}{note}"
    errors = (summary.get("pinnedTransport") or {}).get("errors") or []
    if errors:
        detail += f"; pinned transport errors: {'; '.join(errors[:3])}"
    return _crawl_result("failed", exit_code=code, seconds=seconds, detail=detail,
                         failed_routes=summary["failedRoutes"]), artifact


def verdict_status(results: list[dict]) -> str:
    if any(item["status"] == "failed" for item in results):
        return "failed"
    if any(item.get("required") and item["status"] == "skipped" for item in results):
        return "pending"  # a required check (the management crawl) could not run: not a pass
    return "passed"


def state_verdict_status(results: list[dict]) -> tuple[str, str, str]:
    status = verdict_status(results)
    if status != "passed":
        return status, "", ""
    probe_rows = [item for item in results if item["id"] != "check:deployed-pair-identity"]
    if probe_rows and all(item["status"] == "skipped" for item in probe_rows):
        return "pending", "all_probes_skipped", "all state probes skipped; no probe passed"
    return status, "", ""


def build_verdict(*, status: str, results: list[dict], identity: dict, run: dict,
                  state_probes: list[dict] | None = None) -> dict:
    failed = [{"id": item["id"], "kind": item["kind"], "owner": item["owner"], "detail": item["detail"]}
              for item in results if item["status"] == "failed"]
    return {
        "schemaVersion": SCHEMA,
        "acceptance": status,
        "generatedAt": _now(),
        "deployment": {"backendSha": identity["backend_sha"], "frontendSha": identity["frontend_sha"]},
        "evidenceRun": run,
        "failed": failed,
        "checks": results,
        "stateProbes": state_probes or [],  # classified state probes: not executed by the release stage
    }


def read_served_identity(*, fe_url: str, bff_url: str, fetch=_fetch_json) -> dict:
    """The pair hosted currently serves: /bff/version and the frontend deployment.json."""
    manifest = fetch(f"{fe_url.rstrip('/')}/deployment.json")
    version = fetch(f"{bff_url.rstrip('/')}/bff/version")
    return {"backend_sha": str(version.get("source_commit_sha") or ""),
            "frontend_sha": str(manifest.get("frontendSha") or ""),
            "manifest_backend_sha": str(manifest.get("bffCommit") or "")}


# scripts/ whole: existing callers import same-revision helpers (e.g. verify_agora_viz_v22_hosted_acceptance)
PROBE_SOURCE_PATHS = ("acceptance", "scripts")
# non-code inputs the selected callers read relative to their extracted root (e.g. the Agora v2.2 helper's
# storage manifest and program evidence); optional: a revision may predate them
PROBE_CONTEXT_PATHS = ("docs/operations/storage-manifest.json",
                       "docs/deployment/evidence/AGORA-VIZ-R2-PROGRAM-HOSTED-ACCEPTANCE-20261208")
PROBE_SOURCE_BASE_REF = "dev"
PROBE_SOURCE_FETCH_DEPTH = 1000

# Only the runner-side imports exercised by these probes. hypothesis_card works standalone;
# source_ingestion/__init__.py would pull in the scheduler and ingest stack. Container-side
# imports in paper-risk-policy-binding still come from the deployed image.
_DISCOVERY_IMPORTS = ("services/__init__.py", "services/source_ingestion/hypothesis_card.py")
_RISK_IMPORTS = ("services/__init__.py", "services/capital/__init__.py", "services/capital/risk_policy.py",
                 "services/governance/__init__.py", "services/governance/write_authority.py",
                 "services/governance/paper_approval_scope.py")
PROBE_SERVICE_IMPORTS = {
    "persona-pool-refill": _DISCOVERY_IMPORTS,
    "discovery-pipeline": _DISCOVERY_IMPORTS,
    "paper-risk-journey": _RISK_IMPORTS,
    "persona-risk-profile-change": _RISK_IMPORTS,
}
MAX_PROBE_SERVICE_BYTES = 512 * 1024


class ProbeSourceUnavailable(Exception):
    """The served revision's probe source could not be read from verified repository source."""


def _git(repo: Path, argv: list[str], *, runner=_run, timeout: int = 300) -> tuple[int, str]:
    return runner(["git", "-C", str(repo), *argv], {**{k: v for k, v in os.environ.items()
                                                       if k in ("PATH", "HOME", "LANG")},
                                                     "GIT_TERMINAL_PROMPT": "0"}, timeout)


def _served_service_files(repo: Path, sha: str, runner) -> dict[str, int]:
    """Check exact regular blobs before archive. Older trees need only their own probes' imports."""
    callers = {f"acceptance/probes/{name}": paths for name, paths in PROBE_SERVICE_IMPORTS.items()}
    candidates = sorted(set().union(*callers.values()))
    code, listing = _git(repo, ["ls-tree", "-l", sha, "--", *callers, *candidates], runner=runner)
    if code:
        raise ProbeSourceUnavailable(f"could not inspect probe imports at {sha[:12]}")
    blobs = {}
    for line in listing.splitlines():
        metadata, path = line.split("\t", 1)
        mode, kind, _, size = metadata.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ProbeSourceUnavailable(f"not a regular probe source file at {sha[:12]}: {path}")
        blobs[path] = int(size)
    required = {path for caller, paths in callers.items() if caller in blobs for path in paths}
    missing = required - blobs.keys()
    if missing:
        raise ProbeSourceUnavailable(f"missing probe imports at {sha[:12]}: {', '.join(sorted(missing))}")
    if sum(blobs[path] for path in required) > MAX_PROBE_SERVICE_BYTES:
        raise ProbeSourceUnavailable(f"probe imports exceed byte limit at {sha[:12]}")
    return {path: blobs[path] for path in sorted(required)}


def materialize_probe_source(sha: str, *, repo: Path, dest: Path, runner=_run) -> dict:
    """Extract the probe manifest, probe files and acceptance imports of the served revision ``sha``.

    Only repository source is accepted: the commit must exist in (or be fetched into) the checkout and be an
    ancestor of the repository's ``dev`` line. Returns ``{"probes_dirs", "state_probes", "source"}``.
    """
    if not SHA_RE.match(sha):
        raise ProbeSourceUnavailable("served backend revision is not an exact 40-hex commit")
    code, head = _git(repo, ["rev-parse", "HEAD"], runner=runner)
    head = head.strip()
    if code == 0 and head == sha:
        return {"probes_dirs": [repo / "acceptance" / "probes", repo / "scripts" / "acceptance"],
                "state_probes": repo / STATE_PROBES_PATH, "source": "checkout"}
    code, _ = _git(repo, ["cat-file", "-e", f"{sha}^{{commit}}"], runner=runner)
    base = f"refs/remotes/origin/{PROBE_SOURCE_BASE_REF}"
    # Only the dev line is fetched. Adding the served SHA as a second want to a --depth fetch leaves a depth-one
    # checkout's tip as the shallow boundary (exit 0, history not deepened), so a genuine dev ancestor reads as
    # off-line. The served commit must be reachable from origin/dev within the bound anyway (checked below).
    fetch = ["fetch", "--no-tags", f"--depth={PROBE_SOURCE_FETCH_DEPTH}", "origin",
             f"+refs/heads/{PROBE_SOURCE_BASE_REF}:{base}"]
    fcode, fout = _git(repo, fetch, runner=runner)
    if fcode != 0:
        raise ProbeSourceUnavailable(f"could not fetch served revision {sha[:12]}: {fout.strip()[-300:]}")
    code, _ = _git(repo, ["cat-file", "-e", f"{sha}^{{commit}}"], runner=runner)
    if code != 0:
        raise ProbeSourceUnavailable(f"served revision {sha[:12]} is not a commit in the repository")
    code, _ = _git(repo, ["merge-base", "--is-ancestor", sha, base], runner=runner)
    if code != 0:
        raise ProbeSourceUnavailable(f"served revision {sha[:12]} is not on the repository {PROBE_SOURCE_BASE_REF} line")
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / "source.tar"
    present = []
    for path in PROBE_SOURCE_PATHS:  # a revision may lack a directory; only a missing acceptance/ is fatal
        code, listed = _git(repo, ["ls-tree", "--name-only", sha, "--", path], runner=runner)
        if code == 0 and listed.strip():
            present.append(path)
    for path in PROBE_CONTEXT_PATHS:
        code, listed = _git(repo, ["ls-tree", "--name-only", sha, "--", path], runner=runner)
        if code == 0 and listed.strip():
            present.append(path)
    if "acceptance" not in present:
        raise ProbeSourceUnavailable(f"served revision {sha[:12]} has no acceptance/ directory")
    imports = _served_service_files(repo, sha, runner)
    code, out = _git(repo, ["archive", "--format=tar", f"--output={archive}", sha, *present, *imports], runner=runner)
    if code != 0:
        raise ProbeSourceUnavailable(f"could not read probe source at {sha[:12]}: {out.strip()[-300:]}")
    tree = dest / "tree"
    tree.mkdir(exist_ok=True)
    code, out = runner(["tar", "-x", "-f", str(archive), "-C", str(tree)], {"PATH": os.environ.get("PATH", "")}, 120)
    if code != 0:
        raise ProbeSourceUnavailable(f"could not extract probe source at {sha[:12]}: {out.strip()[-300:]}")
    for path, size in imports.items():  # git archive can omit even a tracked file via export-ignore
        target = tree / path
        if target.resolve() != tree.resolve() / path or not target.is_file() or target.stat().st_size != size:
            raise ProbeSourceUnavailable(f"invalid extracted probe import at {sha[:12]}: {path}")
    code, gitdir = _git(repo, ["rev-parse", "--absolute-git-dir"], runner=runner)
    if code == 0 and gitdir.strip():  # repository context: callers resolve ancestry with git -C <root>
        (tree / ".git").write_text(f"gitdir: {gitdir.strip()}\n", encoding="utf-8")
    return {"probes_dirs": [tree / "acceptance" / "probes", tree / "scripts" / "acceptance"],
            "state_probes": tree / STATE_PROBES_PATH, "source": "served-revision"}


def load_served_probes(sha: str, *, repo: Path, dest: Path, runner=_run) -> tuple[list[dict], dict[str, dict], dict]:
    """(state probes, classification, source info) of the served revision; raises ProbeSourceUnavailable."""
    source = materialize_probe_source(sha, repo=repo, dest=dest, runner=runner)
    try:
        if not Path(source["state_probes"]).is_file():
            raise FileNotFoundError(f"{STATE_PROBES_PATH} absent at served revision")
        state = load_state_probes(source["state_probes"])
        probes = split_probes(discover_probes_in(source["probes_dirs"]), state)[1]
        if source["source"] == "served-revision":
            for probe in probes:
                if probe["path"].parent == source["probes_dirs"][0] and probe["path"].name in PROBE_SERVICE_IMPORTS:
                    probe["isolated_python"] = True
    except Exception as exc:
        raise ProbeSourceUnavailable(f"served revision {sha[:12]} probe manifest unreadable: {exc}") from exc
    return probes, state, {"probeRevision": sha, "probeSource": source["source"]}


def run_state(*, state_probes: list[dict], fe_url: str, bff_url: str, base_env: dict, runner=_run_probe,
              container_transport=_ssh_exec, fetch=_fetch_json, clock=time.monotonic,
              resolve_probes=None, prepare_owner_inputs=False) -> dict:
    """State mode: only the listed probes against the served pair. Returns the state verdict document.

    ``resolve_probes(backend_sha) -> (probes, state, info)`` pins the probe manifest, files and acceptance imports
    to the served backend revision; ``ProbeSourceUnavailable`` makes the run pending, never a pass."""
    started = clock()
    detail = ""
    try:
        before = read_served_identity(fe_url=fe_url, bff_url=bff_url, fetch=fetch)
    except Exception as exc:
        before, detail = None, f"served identity read failed: {redact(str(exc), base_env)}"
    if before is None or not (SHA_RE.fullmatch(before["backend_sha"]) and SHA_RE.fullmatch(before["frontend_sha"])):
        detail = detail or "served identity is not an exact backend/frontend pair"
        return {"status": "pending", "served": before, "reason": "identity_unreadable", "detail": detail, "results": []}
    if before.get("manifest_backend_sha") != before["backend_sha"]:
        # mid-switch split pair: /bff/version and deployment.json disagree, so no result can be attributed
        return {"status": "pending", "served": before, "reason": "identity_split",
                "detail": "bff/version backend and deployment.json bffCommit differ", "results": []}
    identity = {"backend_sha": before["backend_sha"], "frontend_sha": before["frontend_sha"],
                "fe_url": fe_url, "bff_url": bff_url}
    if prepare_owner_inputs:
        # Declare the pair before resolving any probes. Only new owner reads may
        # use this binding. Do not rebind inherited exports or Persona lists.
        owner_env = base_env.copy()
        owner_env.pop("RESEARCH_ALPHA_OWNER_EXPORT", None)
        if "ACCEPTANCE_BACKEND_SHA" not in owner_env and "ACCEPTANCE_FRONTEND_SHA" not in owner_env:
            owner_env.update(ACCEPTANCE_BACKEND_SHA=before["backend_sha"],
                             ACCEPTANCE_FRONTEND_SHA=before["frontend_sha"])

    pinned: dict = {}
    if resolve_probes is not None:
        try:
            state_probes, pinned_state, info = resolve_probes(before["backend_sha"])
            pinned = {"state": pinned_state, **info}
        except Exception as exc:
            return {"status": "pending", "served": before, "reason": "probe_source_unavailable",
                    "detail": f"served revision probe source unavailable: {redact(str(exc), base_env)}",
                    "results": []}

    def owner_pair_error():
        try:
            current = read_served_identity(fe_url=fe_url, bff_url=bff_url, fetch=fetch)
        except Exception:
            return "input_pair_unreadable"
        return "" if current == before else "input_pair_mismatch"

    def prepare_owner(probe, revision):
        inputs, reason = _state_inputs(probe, owner_env, identity, revision, prepare=True)
        # Pinning and earlier probes can take minutes. Verify before the read
        # and again after login/SSH, before releasing anything to the probe.
        local = _local_owner_recount(identity, owner_env)
        reason = reason or owner_pair_error()
        if not reason and not local:
            reason = _owner_config_error(owner_env)
        if reason:
            return {}, None, reason
        export, reason = _research_export(owner_env, identity, container_transport)
        if (owner_env.get(OWNER_CAPTURE) or owner_env.get(OWNER_READ_URL)) and owner_env.get(OWNER_TENANT):
            pair_error = owner_pair_error()
            if pair_error:
                return {}, None, pair_error
        if local:
            if not reason and not {"EVOLUTION_RECOUNT_OWNER_URL", "EVOLUTION_RECOUNT_POSTMORTEMS_URL"} <= inputs.keys():
                reason = "owner_url_missing"
            return inputs, export, reason
        return ({}, None, reason) if reason else (inputs, export, "")

    results = run_stage(probes=state_probes, identity=identity, base_env=base_env,
                        prepare_owner=prepare_owner if prepare_owner_inputs else None,
                        state_revision=pinned.get("probeRevision"),
                        runner=runner, container_transport=container_transport,
                        identity_fn=lambda **_: {"status": "passed", "detail": "served pair read before probes"},
                        clock=clock)
    try:
        after = read_served_identity(fe_url=fe_url, bff_url=bff_url, fetch=fetch)
    except Exception as exc:
        after, detail = None, f"served identity re-read failed: {redact(str(exc), base_env)}"
    if after is None or after != before:
        return {"status": "pending", "served": before, "after": after, "reason": "identity_changed",
                "detail": detail or "served pair changed while the state probes ran", "results": results, **pinned}
    status, reason, status_detail = state_verdict_status(results)
    return {"status": status, "served": before, "reason": reason, "detail": status_detail, "results": results,
            **pinned}


def build_state_verdict(outcome: dict, *, state: dict[str, dict], run: dict) -> dict:
    served = outcome.get("served") or {}
    state = outcome.get("state", state)
    rows = [{"id": item["id"], "owner": item["owner"], "status": item["status"],
             "exit_code": item["exit_code"], "detail": item["detail"], "seconds": item["seconds"],
             **({"reasonCodes": item["reasonCodes"]} if item.get("reasonCodes") else {}),
             **({"reason": item["reason"]} if item.get("reason") else {})}
            for item in outcome["results"] if item["id"] != "check:deployed-pair-identity"]
    passed_count = sum(1 for row in rows if row["status"] == "passed")
    failed_count = sum(1 for row in rows if row["status"] == "failed")
    skipped_count = sum(1 for row in rows if row["status"] == "skipped")
    other_count = len(rows) - passed_count - failed_count - skipped_count
    counts = {
        "passed": passed_count,
        "failed": failed_count,
        "skipped": skipped_count,
        **({"other": other_count} if other_count else {}),
        "total": len(rows),
    }
    skipped = [
        {"id": row["id"], "owner": row["owner"], "exit_code": row["exit_code"]}
        for row in rows if row["status"] == "skipped"
    ]
    acceptance = outcome["status"]
    pending_reason = outcome.get("reason", "")
    pending_detail = outcome.get("detail", "")
    if acceptance == "passed" and rows and skipped_count == len(rows):
        acceptance = "pending"
        pending_reason = pending_reason or "all_probes_skipped"
        pending_detail = pending_detail or "all state probes skipped; no probe passed"
    return {
        "schemaVersion": STATE_SCHEMA,
        "mode": "state",
        "acceptance": acceptance,
        "generatedAt": _now(),
        "servedPair": {"backendSha": served.get("backend_sha", ""), "frontendSha": served.get("frontend_sha", "")},
        "pendingReason": pending_reason,
        "pendingDetail": pending_detail,
        "probeRevision": outcome.get("probeRevision", ""),
        "probeSource": outcome.get("probeSource", ""),
        "checkoutRevision": os.environ.get("GITHUB_SHA", ""),
        "evidenceRun": run,
        "counts": counts,
        "failed": [row for row in rows if row["status"] == "failed"],
        "skipped": skipped,
        "probes": rows,
        "stateProbes": state_probes_field(state),
    }


def _identity_from(args) -> dict:
    for label, value in (("backend", args.backend_sha), ("frontend", args.frontend_sha)):
        if not SHA_RE.match(value):
            raise SystemExit(f"--{label}-sha must be an exact 40-hex commit")
    return {"backend_sha": args.backend_sha, "frontend_sha": args.frontend_sha,
            "fe_url": args.fe_url, "bff_url": args.bff_url}


def _run_info() -> dict:
    repo, run_id = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_RUN_ID", "")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    return {"runId": run_id, "runAttempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
            "url": f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else ""}


def _write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)  # replace, never append: one verdict per release


def _output(name: str, value: str) -> None:
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def summary_markdown(verdict: dict, deployed: str) -> str:
    lines = ["## Dev release result", f"- deployed: `{deployed}`", f"- acceptance: `{verdict['acceptance']}`"]
    for item in verdict["failed"]:
        lines.append(f"  - FAILED `{item['id']}` (owner `{item['owner']}`)")
    skipped = [item["id"] for item in verdict["checks"] if item["status"] == "skipped"]
    if skipped:
        lines.append(f"- skipped: {', '.join(f'`{name}`' for name in skipped)}")
    cross = next((item for item in verdict["checks"] if item["id"] == CROSS_PAGE_ID), None)
    if cross:
        lines.append(f"- management cross-page: `{cross['status']}` {cross['detail']}")
    crawl = next((item for item in verdict["checks"] if item["id"] == CRAWL_ID), None)
    if crawl:
        routes = ", ".join(f"`{r['path']}`" for r in crawl.get("failedRoutes") or [])
        lines.append(f"- management crawl: `{crawl['status']}`"
                     + (f" ({crawl['reason']})" if crawl.get("reason") else "")
                     + (f" failed routes: {routes}" if routes else ""))
    lines.append("- a release is `accepted` only when acceptance is `passed`; acceptance never rolls back a deploy")
    return "\n".join(lines) + "\n"


def state_summary_markdown(verdict: dict) -> str:
    rows = verdict.get("probes") or []
    counts = verdict.get("counts")
    if not isinstance(counts, dict):
        passed_count = sum(1 for row in rows if row.get("status") == "passed")
        failed_count = sum(1 for row in rows if row.get("status") == "failed")
        skipped_count = sum(1 for row in rows if row.get("status") == "skipped")
        counts = {"passed": passed_count, "failed": failed_count, "skipped": skipped_count, "total": len(rows)}
    served = verdict.get("servedPair") or {}
    backend_sha = served.get("backendSha") or "unknown"
    frontend_sha = served.get("frontendSha") or "unknown"
    probe_revision = verdict.get("probeRevision") or "checkout"
    probe_source = verdict.get("probeSource") or "checkout"
    checkout_revision = verdict.get("checkoutRevision") or ""
    pending_reason = verdict.get("pendingReason") or ""
    acceptance = verdict.get("acceptance") or "unknown"
    verdict_line = f"- state verdict (`acceptance`): `{acceptance}`" + (f" (`{pending_reason}`)" if pending_reason else "")
    lines = [
        "## Dev state probes result",
        verdict_line,
        f"- probe counts: passed=`{counts.get('passed', 0)}`, failed=`{counts.get('failed', 0)}`, "
        f"skipped=`{counts.get('skipped', 0)}` (total=`{counts.get('total', len(rows))}`)",
        f"- served pair: backend=`{backend_sha}`, frontend=`{frontend_sha}`",
        f"- probe source: revision=`{probe_revision}` (`{probe_source}`)",
    ]
    if checkout_revision:
        lines.append(f"- workflow checkout revision: `{checkout_revision}`")
    for item in verdict.get("failed") or []:
        lines.append(f"  - FAILED `{item['id']}` (owner `{item['owner']}`)")
    skipped_items = verdict.get("skipped")
    if skipped_items is None:
        skipped_items = [row for row in rows if row.get("status") == "skipped"]
    if skipped_items:
        names = ", ".join(f"`{item['id']}`" for item in skipped_items)
        lines.append(f"- skipped (not passed): {names}")
    lines.append(
        "- execution posture: advisory `exit 0` "
        "(workflow/upload success does not mean the state verdict passed; skipped probes are reported separately from passed)"
    )
    return "\n".join(lines) + "\n"


def _cross_page_check(identity, results, minter):
    item = {"id": CROSS_PAGE_ID, "kind": "check", "owner": CROSS_PAGE_OWNER}
    if not any(r["id"] == "check:deployed-pair-identity" and r["status"] == "passed" for r in results):
        return _result(item, "skipped", detail="stack_not_verified")
    started = time.monotonic()
    try:
        if __package__:
            from .probe_management_cross_page_invariants import run_probe
        else:
            from probe_management_cross_page_invariants import run_probe
        report = run_probe(identity["bff_url"], os.environ, minter)
        detail = ", ".join(report["failures"])
        if report["warnings"]:
            detail = (detail + " >5s warning: " + ", ".join(report["warnings"])).lstrip()
        result = _result(item, report["status"], detail=detail, seconds=time.monotonic() - started)
        result.update(required=True, endpointSeconds=report["seconds"], warnings=report["warnings"])
        return result
    except Exception:
        return _result(item, "failed", detail="probe_internal_error", seconds=time.monotonic() - started)


def _run_crawl(args, identity: dict, results: list[dict], minter) -> dict:
    """The crawl after the probes; any internal error is a skipped crawl (pending), never a pass or a crash."""
    import tempfile
    identity_passed = any(item["id"] == "check:deployed-pair-identity" and item["status"] == "passed"
                          for item in results)
    try:
        with tempfile.TemporaryDirectory(prefix="acceptance-crawl-") as work:
            check, artifact = crawl_check(frontend_dir=args.crawl_frontend_dir, prepared=args.crawl_prepared,
                                          identity=identity, identity_passed=identity_passed,
                                          base_env=dict(os.environ), work_dir=Path(work),
                                          deadline=args.crawl_deadline_seconds, minter=minter)
    except Exception as exc:
        check = _crawl_result("skipped", reason="crawl_internal_error",
                              detail=f"skipped: crawl_internal_error ({redact(str(exc), dict(os.environ))})")
        artifact = {"schemaVersion": CRAWL_SCHEMA, "status": "skipped", "reason": "crawl_internal_error"}
    try:
        _write(args.crawl_out, artifact)
    except OSError:
        pass
    return check


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "state"))
    parser.add_argument("--probes-dir", type=Path, action="append", default=None,
                        help="probe directory (repeatable); default: acceptance/probes and scripts/acceptance")
    parser.add_argument("--backend-sha", default="")
    parser.add_argument("--frontend-sha", default="")
    parser.add_argument("--fe-url", default="")
    parser.add_argument("--bff-url", default="")
    parser.add_argument("--state-probes", type=Path, default=STATE_PROBES_PATH)
    parser.add_argument("--prepare-owner-inputs", action="store_true",
                        help="pinned state only: bind configured owner reads and reduce an authorized VM capture")
    parser.add_argument("--pin-served-source", type=Path, default=None, metavar="REPO",
                        help="state mode: take the probe manifest, probes and acceptance imports from the "
                             "served backend revision in this git checkout instead of the checked-out tree")
    parser.add_argument("--verdict-out", type=Path, default=Path("acceptance-verdict.json"))
    parser.add_argument("--deployed", default="success")
    parser.add_argument("--crawl-frontend-dir", type=Path, default=None,
                        help="deployed execute-plans checkout; when given, the management crawl runs after the probes")
    parser.add_argument("--crawl-prepared", default="", help="outcome of the credential-free dependency install")
    parser.add_argument("--crawl-deadline-seconds", type=int, default=CRAWL_DEADLINE_SECONDS)
    parser.add_argument("--crawl-out", type=Path, default=Path("acceptance-crawl.json"))
    args = parser.parse_args(argv)
    if args.prepare_owner_inputs and (args.command != "state" or args.pin_served_source is None):
        parser.error("--prepare-owner-inputs requires state --pin-served-source")
    try:
        probes = discover_probes_in(args.probes_dir or DEFAULT_PROBE_DIRS)
        state = load_state_probes(args.state_probes)
        probes = split_probes(probes, state)[1 if args.command == "state" else 0]
    except Exception as exc:
        probes, state, load_error = [], {}, str(exc)
    else:
        load_error = ""
    if args.command == "state":
        if not (args.fe_url and args.bff_url):
            raise SystemExit("state mode needs --fe-url and --bff-url")
        try:
            if args.pin_served_source is not None:
                with tempfile.TemporaryDirectory(prefix="acceptance-served-source-") as work:
                    outcome = run_state(
                        state_probes=[], fe_url=args.fe_url, bff_url=args.bff_url, base_env=dict(os.environ),
                        prepare_owner_inputs=args.prepare_owner_inputs,
                        resolve_probes=lambda sha: load_served_probes(sha, repo=args.pin_served_source,
                                                                      dest=Path(work)))
            else:
                if load_error:
                    raise ValueError(load_error)
                outcome = run_state(state_probes=probes, fe_url=args.fe_url, bff_url=args.bff_url,
                                    base_env=dict(os.environ))
        except Exception as exc:
            outcome = {"status": "failed", "served": None, "reason": "", "detail": "",
                       "results": [_result({"id": "check:stage-internal", "kind": "check", "owner": SELF_OWNER},
                                           "failed", detail=f"acceptance stage error: {redact(str(exc), dict(os.environ))}")]}
        document = build_state_verdict(outcome, state=state, run=_run_info())
        _write(args.verdict_out, document)
        _output("acceptance", document["acceptance"])
        _output("pending_reason", document["pendingReason"])
        _output("passed_count", str(document["counts"]["passed"]))
        _output("failed_count", str(document["counts"]["failed"]))
        _output("skipped_count", str(document["counts"]["skipped"]))
        markdown = state_summary_markdown(document)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
                handle.write(markdown)
        print(json.dumps({"acceptance": document["acceptance"], "servedPair": document["servedPair"],
                          "probeRevision": document["probeRevision"], "counts": document["counts"],
                          "probes": {row["id"]: row["status"] for row in document["probes"]}}, indent=2))
        return 0  # advisory: the verdict artifact carries the result
    identity = _identity_from(args)
    try:
        if load_error:
            raise ValueError(load_error)
        results = run_stage(probes=probes, identity=identity, base_env=dict(os.environ))
    except Exception as exc:
        results = [_result({"id": "check:stage-internal", "kind": "check", "owner": SELF_OWNER}, "failed",
                           detail=f"acceptance stage error: {exc}")]
    # One in-memory viewer session per release invocation, independent of browser preparation.
    viewer = functools.lru_cache(maxsize=1)(functools.partial(mint_viewer_token, timeout=10))
    results.append(_cross_page_check(identity, results, viewer))
    if args.crawl_frontend_dir is not None:
        results.append(_run_crawl(args, identity, results, viewer))
    verdict = build_verdict(status=verdict_status(results), results=results, identity=identity, run=_run_info(),
                            state_probes=state_probes_field(state))
    _write(args.verdict_out, verdict)
    _output("acceptance", verdict["acceptance"])
    markdown = summary_markdown(verdict, args.deployed)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write(markdown)
    print(markdown)
    return 0  # advisory: the verdict, not the exit code, carries the result


if __name__ == "__main__":
    sys.exit(main())
