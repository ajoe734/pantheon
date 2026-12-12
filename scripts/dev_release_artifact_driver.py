"""VM-side dev artifact driver. Only invoke inside the existing pinned guard.

The inherited private heartbeat FD is a cancellation channel, NOT a lease or
credential. The runner owns lease verification and must keep that channel open
and pulsing for the complete SSH command. Parent PID checks alone are not proof
of containment. No GitHub token, lease acquisition or FE switching lives here.

Compose secrets come only from the caller's approved process environment. Capture
reads each running container's whole Config.Env once into memory: the uploaded baseline
keeps one env hash per service, and the values go only to one private (0600) host file
at a fixed path, which the restore applies as an exact Compose override and the workflow
removes when the switch job ends. Historical auth flags are restored only from the seal;
they never configure new candidate token issuance.
No environment dump or expanded Compose configuration is retained or emitted.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Stable sibling transport: importing does not depend on a source checkout or
# PYTHONPATH. The runner authenticates BOTH files' bytes before invoking us.
_spec = importlib.util.spec_from_file_location("_dev_artifact_primitive", Path(__file__).with_name("dev_release_artifacts.py"))
a = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(a)

ROOT = Path("/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts")
PROJECT = "pantheon-dev-20260902"
VM = "pantheon-dev-deploy"
FE_STORE = Path("/var/www/pantheon-dev-fe-releases")
FE_LINK = Path("/var/www/pantheon-dev-fe")
OUTER_SCHEMA = "pantheon.dev-release-artifact-baseline.v1"
# v2 adds ONLY stack_baseline (whole-stack image ids); the sealed three-image bundle is unchanged.
OUTER_SCHEMA_V2 = "pantheon.dev-release-artifact-baseline.v2"
OUTER_KEYS = ("schema_version", "environment", "project_id", "vm", "identity", "capture_lease_id", "captured_at", "image_bundle", "image_bundle_sha256", "frontend", "compose_sha256", "baseline_nonsecret_config")
MIXED_MARKER = "PANTHEON_ARTIFACT_STACK_MIXED_V1 "
CAPTURED_FE = "candidate-frontend-captured.json"
ROUNDTRIP_CANDIDATE_STACK = "roundtrip-candidate-stack.json"
CANDIDATE_SCHEMA = "pantheon.dev-candidate-image-admission.v2"
DOCKERFILES = dict(zip(a.SERVICES, ("services/control-plane/bff/Dockerfile", "services/control-plane/bff/Dockerfile", "services/telemetry/Dockerfile")))
OWNERS = ("governance", "registry", "deployment", "runtime-manager", "deployment-outbox-consumer", "capital", "dev-paper-principal-issuer")
IDENTITY_FIELDS = ("candidate_id", "run_id", "attempt", "controller_sha", "candidate_backend_sha",
                   "candidate_frontend_sha", "previous_backend_sha", "previous_frontend_sha")
OWNER_FORMAT = '{"container_id":{{json .Id}},"image_id":{{json .Image}},"started_at":{{json .State.StartedAt}},"restart_count":{{json .RestartCount}}}'
BASELINE_CONFIG = a.BASELINE_CONFIG_KEYS
# Nonsecret token-file paths of the evaluator live on its own container/service.
CONFIG_SERVICES = {"operator-bff": tuple(key for key in BASELINE_CONFIG if not key.startswith("PERSONA_EVALUATOR_")),
                   "persona-evaluator-agent": tuple(key for key in BASELINE_CONFIG if key.startswith("PERSONA_EVALUATOR_"))}
# Filtering happens inside Docker's formatter. No unrelated entry crosses the
# subprocess boundary; unexpected values in these fields fail without echo.
CONFIG_FORMAT = '{{range .Config.Env}}{{$v := split . "="}}{{if or ' + ' '.join(
    '(eq (index $v 0) "' + key + '")' for key in BASELINE_CONFIG
) + '}}{{json .}}{{"\\n"}}{{end}}{{end}}'
BUILT_IMAGE_FORMAT = ('{"image_id":{{json .Id}},"oci_revision":{{if index .Config "Labels"}}'
                      '{{json (index (index .Config "Labels") "org.opencontainers.image.revision")}}{{else}}null{{end}}}'
                      '{{"\\n"}}{{range (index .Config "Env")}}{{$v := split . "="}}{{if eq (index $v 0) "GIT_SHA"}}{{json .}}{{"\\n"}}{{end}}{{end}}')


def _parent_identity(pid):
    # comm may contain spaces and parentheses; fields after its final ')' have
    # stable offsets (starttime is field 22, index 19 after comm).
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        raise a.ArtifactError("guarded parent unavailable") from None


class CancellationBarrier:
    def __init__(self, channel_fd: int, *, max_silence: float = 10):
        if channel_fd < 3 or not 1 <= max_silence <= 30:
            raise a.ArtifactError("invalid private guard channel")
        info = os.fstat(channel_fd)
        if not (stat.S_ISFIFO(info.st_mode) or stat.S_ISSOCK(info.st_mode)):
            raise a.ArtifactError("guard channel must be an inherited pipe or socket")
        self.fd = channel_fd
        os.set_blocking(channel_fd, False)
        self.parent = os.getppid()
        self.parent_start = _parent_identity(self.parent)
        self.max_silence = max_silence
        self.last_pulse = None
        self.started = time.monotonic()

    def check(self):
        while True:
            if os.getppid() != self.parent or _parent_identity(self.parent) != self.parent_start:
                raise a.ArtifactError("guarded parent changed")
            # Bound draining so a flooding channel cannot starve cancellation.
            for _ in range(16):
                readable, _, _ = select.select([self.fd], [], [], 0)
                if not readable:
                    break
                chunk = os.read(self.fd, 4096)
                if not chunk:
                    raise a.ArtifactError("guard cancellation channel closed")
                self.last_pulse = time.monotonic()
            else:
                if select.select([self.fd], [], [], 0)[0]:
                    raise a.ArtifactError("guard channel exceeded heartbeat bound")
            now = time.monotonic()
            if self.last_pulse is not None:
                if now - self.last_pulse > self.max_silence:
                    raise a.ArtifactError("guard cancellation channel stale")
                return
            # No artifact mutation before the first runner-held pulse.
            if now - self.started >= self.max_silence:
                raise a.ArtifactError("guard channel never became ready")
            select.select([self.fd], [], [], .1)


class GuardedDocker(a.Docker):
    def __init__(self, barrier, *, executable="docker"):
        self.barrier = barrier
        self.executable = executable

    def call(self, *args, timeout_seconds=300):
        self.barrier.check()
        timeout_seconds = a.docker_deadline(args, timeout_seconds)
        operation, services = a.docker_call_identity(args)
        if operation == "compose up":
            # Keep stdout a single readback document. No rendered config/argv.
            print(json.dumps({"operation": "restore-compose-up", "services": services,
                              "deadline_seconds": timeout_seconds}, sort_keys=True),
                  file=__import__("sys").stderr, flush=True)
        environment = {k: v for k, v in os.environ.items() if k not in
                       {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}}
        command = [self.executable, "--host", "unix:///var/run/docker.sock", *args]
        started = time.monotonic()
        try:
            child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, env=environment)
        except OSError as error:
            raise a.DockerOperationError("Docker artifact operation failed", args,
                                         time.monotonic() - started, timeout_seconds) from error
        with child as process:
            deadline = started + timeout_seconds
            try:
                while True:
                    self.barrier.check()
                    if time.monotonic() > deadline:
                        raise a.DockerOperationError("Docker artifact operation timed out", args,
                                                     time.monotonic() - started, timeout_seconds)
                    try:
                        output, stderr = process.communicate(timeout=.1)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                self.barrier.check()
                if process.returncode:
                    raise a.DockerOperationError("Docker artifact operation failed", args,
                                                 time.monotonic() - started, timeout_seconds) from subprocess.CalledProcessError(process.returncode, command, output=None, stderr=a.redact_docker_stderr(stderr))
                return output
            except BaseException as error:
                # Stay in the remote watchdog's PGID so its STOP/TERM contains
                # the Docker CLI too. Locally terminate only our exact child;
                # the outer watchdog owns cleanup of remaining descendants.
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.communicate(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
                if isinstance(error, OSError):
                    raise a.DockerOperationError("Docker artifact operation failed", args,
                                                 time.monotonic() - started, timeout_seconds) from error
                raise


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise a.ArtifactError("public probe redirect is forbidden")


class HTTP:
    def request(self, method, url, *, headers=None, body=None):
        request = urllib.request.Request(url, method=method,
                                        data=None if body is None else json.dumps(body).encode(),
                                        headers={"Accept-Encoding": "identity", "Content-Type": "application/json", **(headers or {})})
        try:
            response = urllib.request.build_opener(_NoRedirect()).open(request, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise a.ArtifactError("public probe response exceeds bound")
            return response.code, raw


def _url(value, kind):
    parsed = urllib.parse.urlsplit(value)
    allowed = {"127.0.0.1", "localhost", "35.194.154.62", "api.dev.mvl-cap.tw" if kind == "bff" else "app.dev.mvl-cap.tw"}
    if (parsed.hostname not in allowed or parsed.scheme not in {"http", "https"} or
        parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/")):
        raise a.ArtifactError("public probe endpoint is outside the fixed dev boundary")
    if parsed.hostname.endswith("mvl-cap.tw") and parsed.scheme != "https":
        raise a.ArtifactError("public dev hostname requires TLS")
    return value.rstrip("/")


def _previous_fe_manifest_backend_sha(args) -> str:
    value = getattr(args, "previous_fe_manifest_backend_sha", None)
    if value is None or value == "":
        return args.previous_backend_sha
    return a._match(value, a.SHA, "previous_fe_manifest_backend_sha")


def _identity(args):
    for name in ("controller_sha", "candidate_backend_sha", "candidate_frontend_sha", "previous_backend_sha", "previous_frontend_sha"):
        a._match(getattr(args, name), a.SHA, name)
    _previous_fe_manifest_backend_sha(args)
    a._match(args.candidate_id, a.DIGEST, "candidate ID")
    if not re.fullmatch(r"[0-9]{1,20}", args.run_id) or not re.fullmatch(r"[0-9]{1,10}", args.attempt):
        raise a.ArtifactError("invalid run/attempt")
    # GCE reports either the short VM name or its project-qualified hostname.
    # Accept only these two identities, not a prefix match in another project.
    hostnames = {VM, f"{VM}.c.{PROJECT}.internal"}
    if args.environment != "dev" or args.project_id != PROJECT or args.vm != VM or socket.gethostname() not in hostnames:
        raise a.ArtifactError("artifact driver is restricted to the approved dev VM")
    if args.artifact_root != ROOT:
        raise a.ArtifactError("artifact root differs from fixed private dev store")
    a._directory(ROOT, private=True)
    _url(args.bff_url, "bff"); _url(args.fe_url, "fe")
    if args.fe_release_store != FE_STORE or args.fe_live_link != FE_LINK:
        raise a.ArtifactError("FE paths differ from the managed dev paths")
    try:
        lease_id = str(uuid.UUID(os.environ["PANTHEON_DEV_ENVIRONMENT_LEASE_GUARD_LEASE_ID"]))
    except (ValueError, KeyError):
        raise a.ArtifactError("missing guard context ID") from None
    return {name: getattr(args, name) for name in IDENTITY_FIELDS}, lease_id


def _publish(path, raw):
    a._directory(path.parent, private=True)
    with tempfile.TemporaryDirectory(prefix=".seal-", dir=path.parent) as stage:
        temporary = Path(stage) / "document"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        try:
            os.link(temporary, path, follow_symlinks=False)
        except FileExistsError:
            if a._document_bytes(path) != raw:
                raise a.ArtifactError("retained file already exists with different bytes")
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def _compose_bytes(path, source_sha):
    if path.name != "docker-compose.yml":
        raise a.ArtifactError("restore requires the baseline root Compose file")
    a._directory(path.parent)
    try:
        head = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, timeout=15).stdout.strip()
        blob = subprocess.run(["git", "-C", str(path.parent), "show", f"{source_sha}:docker-compose.yml"], check=True, capture_output=True, timeout=15).stdout
    except subprocess.SubprocessError:
        raise a.ArtifactError("baseline Compose source is unavailable") from None
    raw = a._document_bytes(path)
    if head != source_sha or raw != blob:
        raise a.ArtifactError("Compose is not the exact baseline source blob")
    return raw


def _owners(docker):
    result = {}
    for service in OWNERS:
        ids = docker.call("ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=pantheon", "--filter", f"label=com.docker.compose.service={service}").split()
        if not ids and service == "dev-paper-principal-issuer":
            result[service] = None
            continue
        if len(ids) != 1:
            raise a.ArtifactError("protected owner identity is missing or ambiguous")
        a._match(ids[0], re.compile(r"[0-9a-f]{12,64}"), "owner container ID")
        row = a._json(docker.call("inspect", "--format", OWNER_FORMAT, ids[0]))
        a._keys(row, ("container_id", "image_id", "started_at", "restart_count"), "protected owner")
        a._match(row["image_id"], a.IMAGE, "owner image ID")
        a._match(row["container_id"], a.DIGEST, "owner full container ID")
        if (not isinstance(row["started_at"], str) or not row["started_at"] or
            type(row["restart_count"]) is not int or row["restart_count"] < 0):
            raise a.ArtifactError("invalid protected owner runtime identity")
        result[service] = row
    return result


def _validate_stack_owners(stack, owners=None):
    services = stack.get("services") if isinstance(stack, dict) else None
    if not isinstance(services, dict):
        raise a.ArtifactError("invalid stack baseline services")
    for service in OWNERS:
        row = services.get(service)
        if row is None:
            if service != "dev-paper-principal-issuer":
                raise a.ArtifactError("protected owner missing from stack baseline")
            if owners is not None and owners.get(service) is not None:
                raise a.ArtifactError("protected owner baseline disagrees with observed owners")
            continue
        if not isinstance(row, dict) or row.get("state") != "running":
            raise a.ArtifactError("protected owner baseline state must be running")
        if owners is not None:
            observed = owners.get(service)
            if not isinstance(observed, dict) or observed.get("image_id") != row.get("image_id"):
                raise a.ArtifactError("protected owner baseline disagrees with observed owners")


def _validate_owners(owners_before, owners_after, *, scope, outer, restored=None, cas=None):
    if scope != "stack":
        if owners_before != owners_after:
            raise a.ArtifactError("protected owners changed during artifact restore/verify")
        return
    stack_readback = restored.get("stack") if isinstance(restored, dict) else None
    recreated = set(restored.get("recreated_services", ())) if isinstance(restored, dict) else None
    started = set(restored.get("started_services", ())) if isinstance(restored, dict) else None
    if (cas is None or not isinstance(outer, dict) or outer.get("schema_version") != OUTER_SCHEMA_V2 or
        not isinstance(stack_readback, dict) or stack_readback.get("scope") != "stack" or
        not isinstance(stack_readback.get("services"), dict) or
        recreated is None or started is None or recreated != cas.recreated_services):
        raise a.ArtifactError("whole-stack owner validation requires a verified v2 stack restore")
    stack = outer.get("stack_baseline")
    _validate_stack_owners(stack, owners_after)
    baseline_services = stack["services"]
    readback_services = stack_readback["services"]
    for service in OWNERS:
        before, after = owners_before.get(service), owners_after.get(service)
        if service not in baseline_services:
            if service in readback_services or before is not None or after is not None:
                raise a.ArtifactError("protected owners changed during artifact restore/verify")
            continue
        expected_image = baseline_services[service]["image_id"]
        readback_row = readback_services.get(service)
        if (not isinstance(readback_row, dict) or
            readback_row.get("baseline_image_id") != expected_image or
            readback_row.get("observed_image_id") != expected_image):
            raise a.ArtifactError("protected owner stack readback mismatch")
        if service in cas.recreated_services:
            if before is not None and before["image_id"] == expected_image:
                raise a.ArtifactError("protected owners changed during artifact restore/verify")
            if after["restart_count"] != 0 or (before is not None and after["container_id"] == before["container_id"]):
                raise a.ArtifactError("protected owners changed during artifact restore/verify")
        elif service in started:
            if (before is None or before["container_id"] not in cas.started_containers or
                before["image_id"] != expected_image or after["container_id"] != before["container_id"] or
                after["image_id"] != expected_image or after["restart_count"] != before["restart_count"] or
                after["restart_count"] != 0):
                raise a.ArtifactError("protected owners changed during artifact restore/verify")
        elif after != before:
            raise a.ArtifactError("protected owners changed during artifact restore/verify")


def _validate_config(value):
    return a.validate_baseline_config(value)


def _config(docker):
    result = dict.fromkeys(BASELINE_CONFIG)
    for service, keys in CONFIG_SERVICES.items():
        ids = docker.call("ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=pantheon",
                          "--filter", f"label=com.docker.compose.service={service}").split()
        if len(ids) != 1 or not re.fullmatch(r"[0-9a-f]{12,64}", ids[0]):
            raise a.ArtifactError("baseline config container identity is missing or ambiguous")
        seen = set()
        for raw in docker.call("inspect", "--format", CONFIG_FORMAT, ids[0]).strip().splitlines():
            entry = a._json(raw)
            if not isinstance(entry, str) or "=" not in entry:
                raise a.ArtifactError("invalid filtered configuration")
            key, value = entry.split("=", 1)
            if key not in keys or key in seen:
                raise a.ArtifactError("unexpected or duplicate filtered configuration")
            seen.add(key)
            result[key] = value
    return _validate_config(result)


def _check_compose_config(compose_file, expected, docker):
    """Prove the sealed nonsecret values are representable before any switch.

    Inspect an unexpanded model first. Only the allowlisted environment fields
    enter a transient minimal Compose render; full expanded configuration and
    unrelated secrets are never requested, retained or included in errors.
    """
    model = a._json(docker.call("compose", "-p", "pantheon", "-f", str(compose_file),
                               "config", "--no-interpolate", "--no-env-resolution", "--format", "json"))
    try:
        selected = {service: {key: fields[key] for key in keys if key in fields}
                    for service, keys in CONFIG_SERVICES.items()
                    for fields in [model["services"][service].get("environment", {})]}
    except (KeyError, TypeError, AttributeError):
        raise a.ArtifactError("baseline Compose configuration is unavailable") from None
    del model
    if not all(value is None or isinstance(value, str) for fields in selected.values() for value in fields.values()):
        raise a.ArtifactError("baseline Compose configuration fields are invalid")
    before = {key: os.environ.get(key) for key in BASELINE_CONFIG}
    try:
        os.environ.update({key: value or "" for key, value in expected.items()})
        # This private, nonsecret renderer input is removed on success/failure;
        # it is not another release artifact, manifest or configuration store.
        with tempfile.TemporaryDirectory(prefix=".config-render-", dir=ROOT) as temporary:
            path = Path(temporary) / "compose.json"
            path.write_bytes(a.manifest_bytes({"services": {service: {
                "image": "pantheon-config-render-only", "environment": fields} for service, fields in selected.items()}}))
            rendered = a._json(docker.call("compose", "-p", "pantheon", "--env-file", "/dev/null",
                                           "-f", str(path), "config", "--format", "json"))
    finally:
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    try:
        observed = {key: rendered["services"][service].get("environment", {}).get(key)
                    for service, keys in CONFIG_SERVICES.items() for key in keys}
    except (KeyError, TypeError, AttributeError):
        raise a.ArtifactError("rendered baseline configuration is unavailable") from None
    del rendered
    if observed != expected:
        raise a.ArtifactError("baseline configuration cannot be represented by prior Compose")


def _public(args, expected_fe, http, barrier, *, expected_backend_sha=None):
    expected_backend = expected_backend_sha or args.previous_backend_sha
    def request(method, path, *, fe=False, **kwargs):
        url = _url(args.fe_url if fe else args.bff_url, "fe" if fe else "bff") + path
        for attempt in range(3 if method == "GET" else 1):
            barrier.check()
            try:
                response = http.request(method, url, **kwargs)
                barrier.check()
                return response
            except (TimeoutError, urllib.error.URLError) as error:
                reason = getattr(error, "reason", error)
                if method != "GET" or not isinstance(reason, TimeoutError) or attempt == 2:
                    if error.__cause__ is None and isinstance(reason, BaseException):
                        error.__cause__ = reason
                    raise
    status, _ = request("GET", "/health")
    if status != 200: raise a.ArtifactError("BFF health readback failed")
    status, raw = request("GET", "/bff/version")
    version = a._json(raw) if status == 200 else None
    if not isinstance(version, dict):
        raise a.ArtifactError("public BFF source readback mismatch")
    source_sha = version.get("source_commit_sha")
    if source_sha != expected_backend:
        raise a.ArtifactError("public BFF source readback mismatch")
    posture = version.get("config_posture", version)
    if not isinstance(posture, dict) or posture.get("auth_stub") is not False or posture.get("auth_mode") != "strict":
        raise a.ArtifactError("public BFF strict auth posture mismatch")
    status, raw = request("GET", "/deployment.json", fe=True)
    if status != 200 or hashlib.sha256(raw).hexdigest() != expected_fe["manifest_sha256"]:
        raise a.ArtifactError("public FE manifest bytes mismatch")
    for headers in ({}, {"Authorization": "Bearer artifact-driver-invalid-token"}):
        status, _ = request("GET", "/bff/me", headers=headers)
        if status not in (401, 403): raise a.ArtifactError("BFF strict auth negative probe failed")
    # The served image is the authority on whether dedicated dev-login
    # identities exist at all: an empty registry is reported as an explicit
    # false, and no credential can then resolve a viewer. capture,
    # seal-candidate and verify record a declared absence; restore always
    # proves the viewer round trip. Only a literal false skips the probe;
    # a missing or non-boolean field still demands the full proof, and
    # the strict-auth denials above are proven either way.
    if args.command not in ("restore", "restore-final") and posture.get("dev_login_enabled") is False:
        return {"source_sha": source_sha, "fe_manifest_bytes_verified": True,
                "strict_auth_denials_verified": True, "dev_login_enabled": False,
                "authenticated_viewer_readback_verified": False}
    client_id = os.environ.get("PANTHEON_BFF_DEV_LOGIN_VIEWER_CLIENT_ID", "")
    secret = os.environ.get("PANTHEON_BFF_DEV_LOGIN_VIEWER_CLIENT_SECRET", "")
    if not client_id or not secret:
        raise a.ArtifactError("approved viewer probe credentials are unavailable")
    status, raw = request("POST", "/bff/auth/dev-login", body={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret})
    login = a._json(raw) if status == 200 else None
    if (not isinstance(login, dict) or not isinstance(login.get("meta"), dict) or
        login["meta"].get("identity") != "viewer" or login.get("scope") != "viewer"):
        raise a.ArtifactError("login did not resolve the dedicated viewer identity")
    token = login.get("access_token")
    if not isinstance(token, str) or not token: raise a.ArtifactError("viewer authentication probe failed")
    status, raw = request("GET", "/bff/me", headers={"Authorization": "Bearer " + token})
    if status != 200: raise a.ArtifactError("authenticated viewer readback failed")
    envelope = a._json(raw)
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(data, dict): raise a.ArtifactError("authenticated viewer envelope is invalid")
    user, tenant, environment, session = (data.get(name) for name in ("user", "tenant", "environment", "session"))
    if (not all(isinstance(value, dict) for value in (user, tenant, environment, session)) or
        data.get("roles") != ["viewer"] or user.get("roles") != ["viewer"] or
        data.get("operator_id") != "pantheon-dev-viewer" or user.get("operator_id") != "pantheon-dev-viewer" or
        data.get("tenant_id") != "tenant-dev" or tenant.get("id") != "tenant-dev" or
        environment.get("name") != "dev" or environment.get("auth_mode") != "strict" or environment.get("strict_auth") is not True or
        session.get("authenticated") is not True or session.get("session_kind") != "bearer" or session.get("fresh") is not True):
        raise a.ArtifactError("server-bound viewer identity/tenant/auth readback mismatch")
    return {"source_sha": source_sha, "fe_manifest_bytes_verified": True,
            "strict_auth_denials_verified": True, "dev_login_enabled": True,
            "authenticated_viewer_readback_verified": True}


def _layout(args):
    folder = ROOT / f"baseline-{args.run_id}-{args.attempt}-{args.candidate_id}"
    return folder, ROOT / "images", folder / "manifest.json"


def _candidate_paths(folder):
    return folder / "candidate-images.json", folder / "candidate-images.override.json"


def _candidate_override(receipt):
    override = {"services": {service: {"image": row["image_id"], "pull_policy": "never"}
                             for service, row in receipt["services"].items()}}
    # This is the observed OCI image/config digest, not a made-up build value
    # or registry manifest digest. Inject it only after the image is built.
    bff = override["services"]["operator-bff"]
    bff["environment"] = {"BFF_IMAGE_DIGEST": bff["image"]}
    return a.manifest_bytes(override)


def _built_image(docker, service, candidate_sha):
    tag = "pantheon-" + service
    lines = docker.call("image", "inspect", "--format", BUILT_IMAGE_FORMAT, tag).strip().splitlines()
    if not lines: raise a.ArtifactError("built candidate image is unavailable")
    row = a._json(lines[0])
    a._keys(row, ("image_id", "oci_revision"), "built candidate image")
    a._match(row["image_id"], a.IMAGE, "built candidate image ID")
    if row["oci_revision"] != candidate_sha:
        raise a.ArtifactError("built candidate image lacks the exact source revision")
    git_sha = None
    if len(lines) > 2: raise a.ArtifactError("duplicate built source environment")
    if len(lines) == 2:
        value = a._json(lines[1])
        if value != "GIT_SHA=" + candidate_sha:
            raise a.ArtifactError("built image source environment differs from candidate")
        git_sha = candidate_sha
    if service != "loop-run-projector-scheduler" and git_sha != candidate_sha:
        raise a.ArtifactError("BFF-built candidate lacks its baked source environment")
    return {**row, "git_sha": git_sha, "compose_image": tag}


def _candidate_images(args, docker):
    # Never request expanded environment output. This no-interpolation model
    # remains only in memory; extract the three build/image fields, then drop it.
    model = a._json(docker.call("compose", "-p", "pantheon", "-f", str(args.compose_file),
                               "config", "--no-interpolate", "--no-env-resolution", "--format", "json"))
    services = model.get("services") if isinstance(model, dict) else None
    if not isinstance(services, dict): raise a.ArtifactError("candidate Compose model is invalid")
    contract = {service: {key: services.get(service, {}).get(key) for key in ("build", "image")}
                for service in a.SERVICES if isinstance(services.get(service), dict)}
    del model, services
    a._keys(contract, a.SERVICES, "candidate Compose services")
    result = {}
    for service in a.SERVICES:
        row = contract[service]
        build = row["build"]
        if (row["image"] is not None or not isinstance(build, dict) or
            build.get("context") != str(args.compose_file.parent) or build.get("dockerfile") != DOCKERFILES[service]):
            raise a.ArtifactError("candidate Compose no longer owns the fixed local image tag")
        names = docker.call("compose", "-p", "pantheon", "-f", str(args.compose_file), "config", "--images", service).splitlines()
        if "pantheon-" + service not in names:
            raise a.ArtifactError("candidate Compose did not resolve the expected service image")
        result[service] = _built_image(docker, service, args.candidate_backend_sha)
    return result


def _validate_candidate(raw, args, identity, *, expected_hash):
    a._match(expected_hash, a.DIGEST, "externally sealed candidate image digest")
    if hashlib.sha256(raw).hexdigest() != expected_hash:
        raise a.ArtifactError("candidate image receipt differs from the external seal")
    receipt = a._json(raw)
    schema = receipt.get("schema_version") if isinstance(receipt, dict) else None
    if schema not in ("pantheon.dev-candidate-image-admission.v1", CANDIDATE_SCHEMA):
        raise a.ArtifactError("candidate image receipt schema mismatch")
    keys = ("schema_version", "environment", "project_id", "vm", "identity", "seal_lease_id", "sealed_at",
            "baseline_manifest_sha256", "candidate_compose_sha256", "image_override_sha256", "services")
    a._keys(receipt, keys if schema != CANDIDATE_SCHEMA else keys + ("candidate_bundle_sha256",), "candidate image receipt")
    if schema == CANDIDATE_SCHEMA: a._match(receipt["candidate_bundle_sha256"], a.DIGEST, "candidate_bundle_sha256")
    if (receipt["environment"] != "dev" or receipt["project_id"] != PROJECT or receipt["vm"] != VM or
        receipt["identity"] != identity or receipt["baseline_manifest_sha256"] != args.manifest_sha256):
        raise a.ArtifactError("candidate image receipt is not bound to this admitted transition")
    for name in ("candidate_compose_sha256", "image_override_sha256"):
        a._match(receipt[name], a.DIGEST, name)
    try:
        uuid.UUID(receipt["seal_lease_id"])
        time.strptime(receipt["sealed_at"], "%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError, AttributeError):
        raise a.ArtifactError("invalid candidate seal provenance") from None
    a._keys(receipt["services"], a.SERVICES, "candidate image services")
    for service, row in receipt["services"].items():
        a._keys(row, ("image_id", "oci_revision", "git_sha", "compose_image"), "candidate image service")
        a._match(row["image_id"], a.IMAGE, "candidate image ID")
        if (row["oci_revision"] != args.candidate_backend_sha or row["compose_image"] != "pantheon-" + service or
            row["git_sha"] not in (None, args.candidate_backend_sha) or
            (service != "loop-run-projector-scheduler" and row["git_sha"] != args.candidate_backend_sha)):
            raise a.ArtifactError("candidate image service/source binding is invalid")
    if hashlib.sha256(_candidate_override(receipt)).hexdigest() != receipt["image_override_sha256"]:
        raise a.ArtifactError("candidate image override identity differs from receipt")
    return receipt


def _load_candidate(args, identity, folder, *, require_bundle=False):
    path, override_path = _candidate_paths(folder)
    if args.candidate_image_manifest != path:
        raise a.ArtifactError("candidate receipt is not the fixed transition path")
    raw = a._document_bytes(path)
    receipt = _validate_candidate(raw, args, identity, expected_hash=args.candidate_image_manifest_sha256)
    if a._document_bytes(override_path) != _candidate_override(receipt):
        raise a.ArtifactError("retained candidate image override differs from admission")
    bundle_path = folder / "candidate-bundle.json"
    if require_bundle and (not bundle_path.exists() or "candidate_bundle_sha256" not in receipt):
        raise a.ArtifactError("candidate bundle is missing or receipt is unsealed v1")
    if "candidate_bundle_sha256" in receipt:
        bundle_raw, expected_bundle_sha = a._document_bytes(bundle_path), receipt["candidate_bundle_sha256"]
        if hashlib.sha256(bundle_raw).hexdigest() != expected_bundle_sha: raise a.ArtifactError("candidate bundle bytes mismatch")
        bundle = a.validate_images(bundle_raw, expected_sha256=expected_bundle_sha,
                                  expected_source_sha=args.candidate_backend_sha, archive_root=ROOT / "images")
        if any(bundle["services"][s]["image_id"] != receipt["services"][s]["image_id"] for s in a.SERVICES):
            raise a.ArtifactError("candidate bundle image differs from admitted candidate receipt")
    return receipt


def _service_snapshot(docker):
    result = {}
    for service in a.SERVICES:
        ids = docker.call("ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=pantheon",
                          "--filter", f"label=com.docker.compose.service={service}").split()
        if len(ids) != 1 or not re.fullmatch(r"[0-9a-f]{12,64}", ids[0]):
            raise a.ArtifactError("transition container identity is missing or ambiguous")
        row = a._json(docker.call("inspect", "--format", OWNER_FORMAT, ids[0]))
        a._keys(row, ("container_id", "image_id", "started_at", "restart_count"), "transition container")
        a._match(row["container_id"], a.DIGEST, "transition container ID")
        a._match(row["image_id"], a.IMAGE, "transition image ID")
        result[service] = row
    return result


class RestoreCAS:
    """Snapshot preconditions inside the exclusive outer guard, not a lock.

    The earlier externally sealed build receipt grants the candidate map;
    restore-time observations only compare against it and the admitted prior.
    Docker has no atomic conditional Compose-up API. The pinned outer guard
    serializes governed mutations; these checks detect drift before dispatch.
    """
    def __init__(self, args, baseline, candidate, docker, http, barrier):
        self.args, self.baseline, self.candidate = args, baseline, candidate
        self.docker, self.http, self.barrier = docker, http, barrier
        self.before = _service_snapshot(docker)
        self.replaced = False
        self.source_observations = set()
        self.recreated_services = set()
        self.started_containers = set()
        self.check()

    def check(self):
        self.barrier.check()
        if self.replaced: return
        current = _service_snapshot(self.docker)
        if current != self.before:
            raise a.ArtifactError("current containers changed before artifact replacement")
        for service, row in current.items():
            allowed = {self.baseline["image_bundle"]["services"][service]["image_id"], self.candidate["services"][service]["image_id"]}
            if row["image_id"] not in allowed:
                raise a.ArtifactError("current image is neither admitted prior nor admitted candidate")
        observation = self._public_source(current)
        self.source_observations.add(observation)
        self.barrier.check()

    def _public_source(self, current):
        # A failed candidate may not serve HTTP. Its privately observed exact
        # image IDs still have the PRE-ROLLOUT externally sealed provenance.
        # Only these typed availability failures may omit the extra source
        # observation; TLS/certificate errors and known identity conflicts do
        # not qualify. Post-restore public/auth checks remain unconditional.
        unavailable = ((ConnectionRefusedError, "unavailable_connection_refused"),
                       (ConnectionResetError, "unavailable_connection_reset"),
                       (TimeoutError, "unavailable_timeout"),
                       (http.client.RemoteDisconnected, "unavailable_disconnect"))
        try:
            status, raw = self.http.request("GET", _url(self.args.bff_url, "bff") + "/bff/version")
        except (urllib.error.URLError, ConnectionRefusedError, ConnectionResetError, TimeoutError, http.client.RemoteDisconnected) as error:
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            for kind, code in unavailable:
                if isinstance(reason, kind):
                    return code
            raise a.ArtifactError("current public BFF source failed outside the allowed availability boundary") from None
        if status in (502, 503, 504):
            return "unavailable_http_" + str(status)
        version = a._json(raw) if status == 200 else None
        source = version.get("source_commit_sha") if isinstance(version, dict) else None
        image = current["operator-bff"]["image_id"]
        allowed_sources = set()
        if image == self.baseline["image_bundle"]["services"]["operator-bff"]["image_id"]:
            allowed_sources.add(self.args.previous_backend_sha)
        if image == self.candidate["services"]["operator-bff"]["image_id"]:
            allowed_sources.add(self.args.candidate_backend_sha)
        if source not in allowed_sources:
            raise a.ArtifactError("current public BFF source is not bound to its admitted image")
        return "available_matching_source"

    def call(self, *args, **kwargs):
        mutating = args[:2] == ("image", "load") or (args[0] == "compose" and "up" in args)
        if mutating: self.check()
        if args[0] == "compose" and "up" in args:
            # A failed/timed-out CLI can already have replaced containers.
            # Preserve cancellation checks without reapplying pre-mutation CAS.
            self.replaced = True
            tail_index = args.index("--wait-timeout") + 2 if "--wait-timeout" in args else args.index("--force-recreate") + 1
            self.recreated_services.update(args[tail_index:])
        elif args[:1] == ("start",) and len(args) == 2:
            self.started_containers.add(args[1])
        return self.docker.call(*args, **kwargs)


def _seal_candidate(args, identity, lease_id, outer, folder, compose, docker, http, barrier):
    path, override_path = _candidate_paths(folder)
    bundle_path = folder / "candidate-bundle.json"
    if path.exists() or path.is_symlink() or bundle_path.exists() or bundle_path.is_symlink():
        raise a.ArtifactError("candidate images already sealed; refusing re-admission")
    if a._file_digest(folder / "baseline-compose.yml")[0] != outer["compose_sha256"]:
        raise a.ArtifactError("retained baseline Compose has drifted")
    _check_compose_config(folder / "baseline-compose.yml", outer["baseline_nonsecret_config"], docker)
    a.validate_images(a.manifest_bytes(outer["image_bundle"]), expected_sha256=outer["image_bundle_sha256"],
                      expected_source_sha=args.previous_backend_sha, archive_root=ROOT / "images")
    a.verify_frontend(outer["frontend"], release_store=args.fe_release_store, live_link=args.fe_live_link)
    _public(args, outer["frontend"], http, barrier)
    before = _service_snapshot(docker)
    if any(row["image_id"] != outer["image_bundle"]["services"][service]["image_id"] for service, row in before.items()):
        raise a.ArtifactError("candidate admission must precede replacement of all three baseline images")
    owners = _owners(docker)
    os.environ.update(GIT_SHA=args.candidate_backend_sha, PANTHEON_ENV="dev")
    services = _candidate_images(args, docker)
    source_qualification = _qualify_source_candidate(args, outer, docker, barrier)
    if _service_snapshot(docker) != before or _owners(docker) != owners:
        raise a.ArtifactError("running identities changed during candidate admission")
    if _compose_bytes(args.compose_file, args.candidate_backend_sha) != compose:
        raise a.ArtifactError("candidate Compose changed during image admission")
    if any(_built_image(docker, service, args.candidate_backend_sha) != services[service] for service in a.SERVICES):
        raise a.ArtifactError("built candidate image tags changed during admission")
    if source_qualification and a._resolved_image_id(docker, "pantheon-source-ingest") != source_qualification["writer_image"]:
        raise a.ArtifactError("Source writer image changed during admission")
    barrier.check()
    archives = {image_id: a.save_image(docker=docker, archive_root=ROOT / "images", image_id=image_id,
                                        check_lease=barrier.check)
                for image_id in sorted({row["image_id"] for row in services.values()})}
    candidate_bundle = {"schema_version": a.SCHEMA, "source_sha": args.candidate_backend_sha,
                        "services": {s: {"image_id": r["image_id"], "oci_revision": r["oci_revision"],
                                         "repo_digests": None} for s, r in services.items()}, "archives": archives}
    bundle_raw = a.manifest_bytes(candidate_bundle)
    bundle_sha = hashlib.sha256(bundle_raw).hexdigest()
    a.validate_images(bundle_raw, expected_sha256=bundle_sha,
                      expected_source_sha=args.candidate_backend_sha, archive_root=ROOT / "images")
    receipt = {"schema_version": CANDIDATE_SCHEMA, "environment": "dev", "project_id": PROJECT, "vm": VM,
               "identity": identity, "seal_lease_id": lease_id, "sealed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "baseline_manifest_sha256": args.manifest_sha256, "candidate_compose_sha256": hashlib.sha256(compose).hexdigest(),
               "candidate_bundle_sha256": bundle_sha, "services": services}
    override = _candidate_override(receipt)
    receipt["image_override_sha256"] = hashlib.sha256(override).hexdigest()
    raw = a.manifest_bytes(receipt)
    digest = hashlib.sha256(raw).hexdigest()
    _validate_candidate(raw, args, identity, expected_hash=digest)
    _publish(bundle_path, bundle_raw)
    _publish(override_path, override); _publish(path, raw)
    barrier.check()
    return {"candidate_image_manifest_path": str(path), "candidate_image_manifest_sha256": digest,
            "candidate_image_manifest": receipt, "candidate_image_override_path": str(override_path),
            "candidate_image_override_sha256": receipt["image_override_sha256"]}


def _qualify_source_candidate(args, outer, docker, barrier):
    """Existing pre-rollout seal must admit the Source writer too.

    Source is not one of the three BFF archive images. Its existing local
    Compose build tag and held baseline image are the bounded component inputs;
    do not widen the generic image bundle or invent a second Source authority.
    """
    current = a._stack_rows(docker).get(a.API_SERVICE, [])
    baseline = outer.get("stack_baseline", {}).get("services", {}).get(a.API_SERVICE)
    if not current and baseline is None:
        return None
    if len(current) != 1 or baseline is None or current[0]["image_id"] != baseline["image_id"]:
        raise a.StackError("Source baseline reader is not retained before writer admission", [a.API_SERVICE])
    model = a._json(docker.call("compose", "-p", "pantheon", "-f", str(args.compose_file),
                               "config", "--no-interpolate", "--no-env-resolution", "--format", "json"))
    row = model.get("services", {}).get(a.API_SERVICE, {})
    build = row.get("build")
    if row.get("image") is not None or not isinstance(build, dict) or build.get("context") != str(args.compose_file.parent) or \
            build.get("dockerfile") != "services/source_ingestion/Dockerfile":
        raise a.StackError("Source candidate does not own the fixed Compose build tag", [a.API_SERVICE])
    image = a._resolved_image_id(docker, "pantheon-source-ingest")
    a._match(image, a.IMAGE, "built Source image")
    if image == baseline["image_id"]:
        # A BFF-only build leaves the Source image untouched. Still validate
        # its journal, but do not demand that an unchanged Source use BFF's SHA.
        return a.qualify_source_writer(docker=docker, retained_image=image,
                                       writer_image=image, check_lease=barrier.check)
    codec = a.source_probe(docker=docker, image_id=image, mode="codec", check_lease=barrier.check)
    try:
        raw = subprocess.run(["git", "-C", str(args.compose_file.parent), "show",
                              args.candidate_backend_sha + ":services/source_ingestion/requirement_state.py"],
                             check=True, capture_output=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        raise a.ArtifactError("candidate Source codec source is unavailable") from None
    if hashlib.sha256(raw).hexdigest() != codec["codec_sha256"]:
        raise a.StackError("built Source codec is not the admitted candidate source", [a.API_SERVICE])
    return a.qualify_source_writer(docker=docker, retained_image=baseline["image_id"],
                                    writer_image=image, check_lease=barrier.check)


def _load(args, identity, manifest_path):
    if args.manifest != manifest_path:
        raise a.ArtifactError("manifest is outside the fixed run/candidate path")
    a._match(args.manifest_sha256, a.DIGEST, "trusted outer manifest digest")
    raw = a._document_bytes(manifest_path)
    if hashlib.sha256(raw).hexdigest() != args.manifest_sha256:
        raise a.ArtifactError("outer manifest bytes mismatch")
    outer = a._json(raw)
    if isinstance(outer, dict) and outer.get("schema_version") == OUTER_SCHEMA_V2:
        a._keys(outer, (*OUTER_KEYS, "stack_baseline"), "outer manifest")
        a.validate_stack(outer["stack_baseline"], bundle=outer["image_bundle"], source_sha=args.previous_backend_sha)
        _validate_stack_owners(outer["stack_baseline"])
    else:
        a._keys(outer, OUTER_KEYS, "outer manifest")
    if (outer["schema_version"] not in (OUTER_SCHEMA, OUTER_SCHEMA_V2) or outer["environment"] != "dev" or
        outer["project_id"] != PROJECT or outer["vm"] != VM or outer["identity"] != identity):
        raise a.ArtifactError("outer manifest scope mismatch")
    a._match(outer["compose_sha256"], a.DIGEST, "baseline Compose digest")
    a._match(outer["image_bundle_sha256"], a.DIGEST, "image bundle digest")
    expected_fe_backend = _previous_fe_manifest_backend_sha(args)
    if (not isinstance(outer["frontend"], dict) or outer["frontend"].get("frontend_sha") != args.previous_frontend_sha or
        outer["frontend"].get("backend_sha") != expected_fe_backend):
        raise a.ArtifactError("FE source pair is not the admitted baseline")
    _validate_config(outer["baseline_nonsecret_config"])
    try:
        uuid.UUID(outer["capture_lease_id"])
        time.strptime(outer["captured_at"], "%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError, AttributeError):
        raise a.ArtifactError("invalid capture provenance") from None
    return outer, raw


def _declared_services(compose_file, docker):
    """Service names the exact Compose file declares (the existing steady-set authority input)."""
    model = a._json(docker.call("compose", "-p", "pantheon", "--profile", "*", "-f", str(compose_file),
                                "config", "--no-interpolate", "--no-env-resolution", "--format", "json"))
    services = model.get("services") if isinstance(model, dict) else None
    if not isinstance(services, dict) or not all(isinstance(name, str) for name in services):
        raise a.ArtifactError("Compose service inventory is unavailable")
    return set(services)


class _ScopedDocker:
    """Hide containers of retired, undeclared services from the shared stack readback.

    Only the listing is filtered; every other call passes through unchanged, so the
    shared checker (and whole-stack compensation) keeps its exact semantics.
    """

    def __init__(self, docker, ignored):
        self._docker, self._ignored = docker, frozenset(ignored)

    def call(self, *args, **kwargs):
        out = self._docker.call(*args, **kwargs)
        if self._ignored and args and args[0] == "ps":
            hidden = {c["container_id"] for service, rows in a._stack_rows(self._docker).items()
                      if service in self._ignored for c in rows}
            out = "".join(line + "\n" for line in out.split() if line not in hidden)
        return out


def _baseline_running(outer):
    return {s: r for s, r in outer["stack_baseline"]["services"].items() if r["state"] == "running"}


def _roundtrip_stack(services, sha):
    return a.validate_stack({"schema_version": a.STACK_SCHEMA, "source_sha": sha, "services": services},
                            source_sha=sha, env_required=False)


def _sealed_entry(image_id):
    # The roundtrip candidate expectation is never captured from a baseline: no env hash.
    return {"image_id": image_id, "state": "running", "has_healthcheck": True, "healthy_at_capture": True,
            "env_sha256": None}


def _seal_roundtrip_stack(outer, candidate_images, candidate_sha, compose_file, docker, barrier, seal_path):
    """Seal and verify the candidate steady expectation at the final verify step (opt-in).

    Non-sealed services must be declared by the candidate Compose, single, running
    and healthy where a healthcheck exists. Retired baseline-only containers that
    the exact Compose no longer declares are outside the steady set (never touched).
    """
    declared = _declared_services(compose_file, docker)
    base = _baseline_running(outer)
    barrier.check()
    live = a._stack_rows(docker)
    legacy = set(base) - declared
    services = {}
    for service in sorted((set(base) | {s for s, rows in live.items() if any(c["status"] in ("running", "restarting", "paused") for c in rows)}) & declared - set(a.SERVICES)):
        rows, base_row = live.get(service, []), base.get(service)
        single = rows[0] if len(rows) == 1 else None
        has_hc = bool((base_row and base_row["has_healthcheck"]) or (single and a._has_healthcheck(single)))
        entry = {"image_id": single["image_id"] if single else base_row["image_id"] if base_row else rows[0]["image_id"],
                 "state": "running", "has_healthcheck": has_hc, "healthy_at_capture": has_hc,
                 "env_sha256": None}
        if service in a.RESTART_SERVICES:
            if single:
                entry["restart"] = a._stack_restart(docker, single["container_id"])
            elif base_row and "restart" in base_row:
                entry["restart"] = base_row["restart"]
        services[service] = entry
    services.update({service: _sealed_entry(candidate_images[service]) for service in a.SERVICES})
    stack = _roundtrip_stack(services, candidate_sha)
    a.readback_stack(stack, docker=_ScopedDocker(docker, legacy), check_lease=barrier.check, budget_seconds=0,
                     tolerate_residual=False)
    _publish(seal_path, a.manifest_bytes(stack))
    barrier.check()


def _roundtrip_leg_readback(outer, seal_path, target_images, target_sha, candidate_sha, compose_file, docker, barrier):
    """Strict steady readback after a component-only leg against the sealed candidate expectation."""
    if not (seal_path.exists() or seal_path.is_symlink()):
        raise a.ArtifactError("roundtrip steady seal is missing; the final verify must seal it with scope images")
    sealed = a.validate_stack(a._json(a._document_bytes(seal_path)), source_sha=candidate_sha, env_required=False)
    declared = _declared_services(compose_file, docker)
    base = _baseline_running(outer)
    # Baseline services the candidate Compose retired are absent from the seal by design. They are
    # outside the steady set when undeclared by this Compose or no longer running; a still-running
    # declared service missing from the seal is a truncated seal and fails closed.
    live = a._stack_rows(docker)
    omitted = set(base) - set(sealed["services"])
    running = {s for s in omitted if any(c["status"] in ("running", "restarting", "paused") for c in live.get(s, []))}
    if running & declared:
        raise a.ArtifactError("roundtrip steady stack omits baseline steady services")
    legacy = omitted
    services = {s: dict(r) for s, r in sealed["services"].items()}
    services.update({service: _sealed_entry(target_images[service]) for service in a.SERVICES})
    a.readback_stack(_roundtrip_stack(services, target_sha), docker=_ScopedDocker(docker, legacy), check_lease=barrier.check,
                     budget_seconds=0, tolerate_residual=False)


def resolve_scope(requested, command, return_final, outer):
    """Whole-stack scope applies only to baseline compensation, never roundtrip/final."""
    if requested not in ("auto", "images", "stack"):
        raise a.ArtifactError("invalid restore scope")
    has_stack = outer["schema_version"] == OUTER_SCHEMA_V2
    if requested == "stack" and not (command == "restore" and not return_final and has_stack):
        raise a.ArtifactError("whole-stack scope requires a baseline restore and a v2 baseline")
    if requested == "auto":
        return "stack" if command == "restore" and not return_final and has_stack else "images"
    return requested


def run(args, *, docker, http, barrier):
    identity, lease_id = _identity(args)
    barrier.check()
    folder, images, manifest_path = _layout(args)
    return_final = args.command == "restore-final" or getattr(args, "target", None) in ("final", "candidate")
    target_sha = args.candidate_backend_sha if (args.command == "seal-candidate" or return_final) else args.previous_backend_sha
    compose = _compose_bytes(args.compose_file, target_sha)
    compose_digest = hashlib.sha256(compose).hexdigest()
    if args.command == "capture":
        expected_fe_backend = _previous_fe_manifest_backend_sha(args)
        frontend = a.capture_frontend(release_store=args.fe_release_store, live_link=args.fe_live_link,
                                      frontend_sha=args.previous_frontend_sha, backend_sha=expected_fe_backend)
        _public(args, frontend, http, barrier)
        owners_before = _owners(docker)
        config_before = _config(docker)
        _check_compose_config(args.compose_file, config_before, docker)
        for directory in (folder, images):
            directory.mkdir(mode=0o700, exist_ok=True)
            a._directory(directory, private=True)
        if manifest_path.exists():
            raise a.ArtifactError("capture already sealed; use verify with its trusted digest")
        # A dead runner may have left an override stage or a temporary env file: this capture owns them now.
        a.sweep_restore_stage(ROOT)
        bundle = a.capture_images(docker=docker, archive_root=images, source_sha=args.previous_backend_sha,
                                  check_lease=barrier.check)
        captured_env = {}
        stack = a.capture_stack(docker=docker, source_sha=args.previous_backend_sha, check_lease=barrier.check,
                                env_out=captured_env)
        a.validate_stack(stack, bundle=bundle, source_sha=args.previous_backend_sha)
        _validate_stack_owners(stack, owners_before)
        a.verify_frontend(frontend, release_store=args.fe_release_store, live_link=args.fe_live_link)
        if _owners(docker) != owners_before: raise a.ArtifactError("protected owners changed during capture")
        if _config(docker) != config_before: raise a.ArtifactError("baseline configuration changed during capture")
        if _compose_bytes(args.compose_file, args.previous_backend_sha) != compose:
            raise a.ArtifactError("Compose changed during capture")
        bundle_raw = a.manifest_bytes(bundle)
        # The whole env of every running container goes to ONE private host file (fixed path,
        # 0600, replaced whole) before the manifest exists; the manifest keeps hashes only.
        a.write_restore_env(ROOT, captured_env, identity=identity)
        del captured_env
        outer = {"schema_version": OUTER_SCHEMA_V2, "environment": "dev", "project_id": PROJECT, "vm": VM,
                 "identity": identity, "capture_lease_id": lease_id, "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "image_bundle": bundle, "image_bundle_sha256": hashlib.sha256(bundle_raw).hexdigest(),
                 "frontend": frontend, "compose_sha256": compose_digest, "baseline_nonsecret_config": config_before,
                 "stack_baseline": stack}
        raw = a.manifest_bytes(outer)
        barrier.check()
        _publish(folder / "baseline-compose.yml", compose)
        _publish(manifest_path, raw)
        barrier.check()
        return {"manifest_path": str(manifest_path), "manifest_sha256": hashlib.sha256(raw).hexdigest(), "manifest": outer}

    outer, raw = _load(args, identity, manifest_path)
    if args.command == "seal-candidate":
        return _seal_candidate(args, identity, lease_id, outer, folder, compose, docker, http, barrier)
    is_restore = args.command in ("restore", "restore-final")
    scope = resolve_scope(getattr(args, "scope", "auto"), args.command, return_final, outer)
    if not return_final:
        if compose_digest != outer["compose_sha256"] or a._file_digest(folder / "baseline-compose.yml")[0] != compose_digest:
            raise a.ArtifactError("baseline Compose bytes mismatch")
        bundle_raw, bundle_sha = a.manifest_bytes(outer["image_bundle"]), outer["image_bundle_sha256"]
        a.validate_images(bundle_raw, expected_sha256=bundle_sha, expected_source_sha=target_sha, archive_root=images)
        target_frontend, target_images = outer["frontend"], {s: outer["image_bundle"]["services"][s]["image_id"] for s in a.SERVICES}
        compose_files = ((args.compose_file, compose_digest),)
    else:
        candidate = _load_candidate(args, identity, folder, require_bundle=True)
        if compose_digest != candidate["candidate_compose_sha256"]: raise a.ArtifactError("candidate Compose bytes mismatch")
        bundle_raw, bundle_sha = a._document_bytes(folder / "candidate-bundle.json"), candidate["candidate_bundle_sha256"]
        fe_seal = folder / "candidate-frontend.json"
        if is_restore:
            if not fe_seal.exists(): raise a.ArtifactError("candidate frontend seal is missing")
            target_frontend = a._json(a._document_bytes(fe_seal))
            if a.capture_frontend(release_store=args.fe_release_store, live_link=args.fe_live_link,
                                  frontend_sha=args.candidate_frontend_sha, backend_sha=target_sha) != target_frontend:
                raise a.ArtifactError("FE dist digest mismatch; candidate frontend differs from sealed FE")
        else:
            target_frontend = a.capture_frontend(release_store=args.fe_release_store, live_link=args.fe_live_link,
                                                frontend_sha=args.candidate_frontend_sha, backend_sha=target_sha)
        fe_m, fe_d = getattr(args, "fe_manifest_sha256", None), getattr(args, "fe_dist_sha256", None)
        if (is_restore and not fe_m) or (fe_m and target_frontend["manifest_sha256"] != fe_m): raise a.ArtifactError("candidate FE manifest digest mismatch")
        if (is_restore and not fe_d) or (fe_d and target_frontend["dist_sha256"] != fe_d): raise a.ArtifactError("candidate FE dist digest mismatch")
        if getattr(args, "fe_target", None) and target_frontend["target"] != args.fe_target: raise a.ArtifactError("candidate FE target mismatch")
        # Unqualified bytes survive a failed public gate solely as the FROM
        # side of baseline compensation; the qualified seal is published only
        # after every gate below passes.
        if not is_restore: _publish(folder / CAPTURED_FE, a.manifest_bytes(target_frontend))
        target_images = {s: candidate["services"][s]["image_id"] for s in a.SERVICES}
        compose_files = ((args.compose_file, compose_digest), (_candidate_paths(folder)[1], candidate["image_override_sha256"]))
    a.verify_frontend(target_frontend, release_store=args.fe_release_store, live_link=args.fe_live_link)
    owners_before = _owners(docker)
    roundtrip_stack_seal = folder / ROUNDTRIP_CANDIDATE_STACK
    # Opt-in drill: explicit --scope images, or a restore leg following a verify that sealed the
    # steady expectation. Ordinary auto-scope restore-final without a seal keeps frozen behaviour.
    roundtrip_images = (outer["schema_version"] == OUTER_SCHEMA_V2 and scope == "images" and
                        (getattr(args, "roundtrip_steady", False) or
                         roundtrip_stack_seal.exists() or roundtrip_stack_seal.is_symlink()))
    restored = cas = stack_readback = None
    if is_restore:
        if os.environ.get("PANTHEON_BFF_AUTH_STUB") != "false" or os.environ.get("PANTHEON_BFF_AUTH_MODE") != "strict":
            raise a.ArtifactError("restore caller did not inject the approved strict runtime environment")
        if not return_final: candidate = _load_candidate(args, identity, folder)
        _check_compose_config(args.compose_file, outer["baseline_nonsecret_config"], docker)
        cas = RestoreCAS(args, outer, candidate, docker, http, barrier)
        os.environ.update(GIT_SHA=target_sha, PANTHEON_ENV="dev", COMPOSE_PROFILES="")
        # Only sealed non-secret baseline values override the caller, including
        # historical MFA flags needed by the exact OLD Compose/image pair. Empty
        # injection prevents ambient values from filling a baseline absence;
        # exact post-recreate equality remains mandatory, never inferred.
        os.environ.update({key: value or "" for key, value in outer["baseline_nonsecret_config"].items()})
        restored = a.restore_images(bundle_raw, expected_sha256=bundle_sha, expected_source_sha=target_sha,
                         archive_root=images, compose_files=compose_files, docker=cas,
                         check_lease=cas.check, environment="dev",
                         stack=outer["stack_baseline"] if scope == "stack" else None,
                         restore_env=a.load_restore_env(ROOT) if scope == "stack" else None)
        stack_readback = restored.get("stack")
    observed = {service: a._current(docker, service)["image_id"] for service in a.SERVICES}
    if any(observed[service] != target_images[service] for service in a.SERVICES):
        raise a.ArtifactError("image readback differs despite any equal source SHA")
    if _config(docker) != outer["baseline_nonsecret_config"]:
        raise a.ArtifactError("restored nonsecret configuration differs from baseline")
    public = _public(args, target_frontend, http, barrier, expected_backend_sha=target_sha)
    a.verify_frontend(target_frontend, release_store=args.fe_release_store, live_link=args.fe_live_link)
    owners_after = _owners(docker)
    _validate_owners(owners_before, owners_after, scope=scope, outer=outer, restored=restored, cas=cas)
    barrier.check()
    if args.command == "verify" and return_final:
        if roundtrip_images and getattr(args, "roundtrip_steady", False):
            _seal_roundtrip_stack(outer, target_images, args.candidate_backend_sha, args.compose_file, docker,
                                  barrier, roundtrip_stack_seal)
        _publish(fe_seal, a.manifest_bytes(target_frontend))
        barrier.check()
    elif is_restore and roundtrip_images:
        _roundtrip_leg_readback(outer, roundtrip_stack_seal, target_images, target_sha, args.candidate_backend_sha,
                                args.compose_file, docker, barrier)
        barrier.check()
    result = {"schema_version": "pantheon.dev-artifact-readback.v1", "operation": args.command,
            "manifest_sha256": hashlib.sha256(raw).hexdigest(), "identity": identity,
            "pre_restore_source_observations": sorted(cas.source_observations) if is_restore else [],
            "image_readback_verified": True, "images": observed, "frontend": target_frontend,
            "baseline_nonsecret_config_verified": True,
            "protected_owners_unchanged": True, "owners": owners_after, "public": public}
    if scope == "stack":
        result["stack"] = stack_readback
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("capture", "seal-candidate", "verify", "restore", "restore-final"))
    parser.add_argument("--target", choices=("baseline", "final", "candidate"), default="baseline")
    parser.add_argument("--scope", choices=("auto", "images", "stack"), default="auto")
    # Explicit opt-in for the exact-artifact roundtrip steady readback; scope alone cannot signal it
    # because compensation prepare() rewrites auto to images for every final verify.
    parser.add_argument("--roundtrip-steady", action="store_true")
    for name in ("environment", "project-id", "vm", "candidate-id", "run-id", "attempt", "controller-sha",
                 "candidate-backend-sha", "candidate-frontend-sha", "previous-backend-sha", "previous-frontend-sha", "bff-url", "fe-url"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--previous-fe-manifest-backend-sha", default=None)
    parser.add_argument("--artifact-root", type=Path, default=ROOT)
    parser.add_argument("--compose-file", type=Path, required=True)
    parser.add_argument("--fe-release-store", type=Path, default=FE_STORE)
    parser.add_argument("--fe-live-link", type=Path, default=FE_LINK)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--candidate-image-manifest", type=Path)
    parser.add_argument("--candidate-image-manifest-sha256")
    for name in ("fe-manifest-sha256", "fe-dist-sha256", "fe-target"): parser.add_argument("--" + name)
    parser.add_argument("--guard-channel-fd", type=int, required=True)
    parser.add_argument("--guard-max-silence-seconds", type=float, default=10)
    return parser.parse_args(argv)


def main(argv=None):
    def cancelled(_signal, _frame): raise a.ArtifactError("guarded operation cancelled")
    for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP): signal.signal(name, cancelled)
    stage = "initialize"
    try:
        args = parse_args(argv)
        stage = args.command
        barrier = CancellationBarrier(args.guard_channel_fd, max_silence=args.guard_max_silence_seconds)
        result = run(args, docker=GuardedDocker(barrier), http=HTTP(), barrier=barrier)
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as error:
        # HTTP bodies, credentials and subprocess stderr are not diagnostics.
        record = a.failure_record(error, stage)
        if isinstance(error, a.StackError) and error.services:
            # Service names only (validated), never exception text or diagnostics.
            kind = "mixed" if isinstance(error, a.StackMixedError) else "missing-image" if isinstance(error, a.StackImageMissing) else "stack"
            print(MIXED_MARKER + json.dumps({"kind": kind, "services": list(error.services)}, sort_keys=True), flush=True)
        print(json.dumps(record, sort_keys=True), file=__import__("sys").stderr)
        return record["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
