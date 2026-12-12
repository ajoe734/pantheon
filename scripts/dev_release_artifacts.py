"""Dev artifact primitives, deliberately not a standalone deployment command.

The controller must authenticate the outer admission, validate the environment
and Compose configuration, and keep these calls inside the pinned lease guard.
``check_lease`` is required at mutation boundaries; it is not a substitute for
that guard. No lease acquisition, FE switch, principal handling or DB code is
provided here; the only command line is ``remove-restore-env`` (host file cleanup,
no Docker, no secrets read out). Docker diagnostics are not copied into public evidence.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable, Mapping


SERVICES = ("operator-bff", "agora-interaction-worker", "loop-run-projector-scheduler")
SCHEMA = "pantheon.dev-bff-image-bundle.v1"
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
PINNED_REF = re.compile(r"[^\s@:-][^\s@]*@sha256:[0-9a-f]{64}")
IMAGE_FORMAT = '{"id":{{json .Id}},"revision":{{with index .Config "Labels"}}{{json (index . "org.opencontainers.image.revision")}}{{else}}null{{end}},"repo_digests":{{json .RepoDigests}}}'
CONTAINER_FORMAT = '{"image_id":{{json .Image}},"status":{{json .State.Status}},"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}}}'
BASELINE_PRINCIPAL_CONFIG = {
    "PANTHEON_PERSONA_GOVERNANCE_SERVICE_TOKEN_FILE": "/run/pantheon-principals/PANTHEON_PERSONA_GOVERNANCE_SERVICE_TOKEN",
    "PANTHEON_PERSONA_GOVERNANCE_ACTOR_ID": "pantheon-dev-paper-provisioner",
    "PERSONA_EVALUATOR_BFF_TOKEN_FILE": "/run/pantheon-principals/PERSONA_EVALUATOR_BFF_TOKEN",
    "PERSONA_EVALUATOR_GOVERNANCE_TOKEN_FILE": "/run/pantheon-principals/PERSONA_EVALUATOR_GOVERNANCE_TOKEN",
}
# Historical auth configuration, not defaults for new candidate token issuance.
# Keep the exact strings (including absence/empty) in the existing sealed manifest.
BASELINE_AUTH_FLAGS = ("PANTHEON_BFF_MFA_REQUIRED", *(
    f"PANTHEON_BFF_DEV_LOGIN_{identity}_MFA_VERIFIED"
    for identity in ("OPERATOR", "VIEWER", "APPROVER", "RISK_OWNER", "OPERATOR_A", "OPERATOR_B")
))
BASELINE_CONFIG_KEYS = (*BASELINE_PRINCIPAL_CONFIG, *BASELINE_AUTH_FLAGS)

# Whole-stack compensation. The sealed three-image bundle above is unchanged;
# every other service is restored from the image the host already holds (its
# pantheon-protect/<service>:<id12> tag), so no archive is ever written for it.
# v2: every service row keeps one env hash (env_sha256), never a value or a name list.
STACK_SCHEMA = "pantheon.dev-stack-image-baseline.v2"
SERVICE_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")
STACK_MAX_SERVICES = 128
# Whole-stack rollback retains these images and the Compose named volume.
# Candidate-only containers are stopped, never removed with their volumes.
MEMORY_INDEX_SERVICES = frozenset({"hindsight", "memory-index-postgres"})
# Readback budget: recreated services start together, the slowest (source-ingest,
# ~110 s) must fit with room for a second attempt. Far inside the 60 minute step.
STACK_READBACK_SECONDS = 900
STACK_POLL_SECONDS = 5
STACK_FORMAT = (
    '{"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    '"oneoff":{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '"container_number":{{json (index .Config.Labels "com.docker.compose.container-number")}},'
    '"name":{{json .Name}},"image":{{json .Config.Image}},'
    '"image_id":{{json .Image}},"status":{{json .State.Status}},"exit_code":{{json .State.ExitCode}},'
    '"started_at":{{json .State.StartedAt}},'
    '"health_test":{{if .Config.Healthcheck}}{{json .Config.Healthcheck.Test}}{{else}}null{{end}},'
    '"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}}}'
)


def _env_format(keys) -> str:
    # Filtering happens in Docker's formatter: only the named nonsecret keys leave it.
    return ('{{range .Config.Env}}{{$v := split . "="}}{{if or ' + ' '.join(
        '(eq (index $v 0) "' + key + '")' for key in keys
    ) + '}}{{json .}}{{"\\n"}}{{end}}{{end}}')


# The whole Config.Env of a container, read only into memory. It is hashed into the
# uploaded baseline (one env_sha256 per service) and written to ONE private host file
# (restore-env.json, mode 0600) that is never uploaded, printed or put into evidence.
ENV_FORMAT = "{{json .Config.Env}}"
CONTROL_SERVICE = "source-ingest-scheduler"
API_SERVICE = "source-ingest"
PAPER_SERVICE = "paper-signal-producer"
ISSUER_SERVICE = "dev-paper-principal-issuer"
# Compose derives the restart policy of these services from the restoring caller's
# variables (a bounded refresh would otherwise leave the scheduler exiting after one
# tick). It is not part of Config.Env, so it is recorded beside the env hash.
RESTART_SERVICES = (CONTROL_SERVICE, ISSUER_SERVICE, API_SERVICE, PAPER_SERVICE)
RESTART_FORMAT = "{{json .HostConfig.RestartPolicy.Name}}"
RESTART_POLICIES = ("no", "always", "unless-stopped", "on-failure")


class ArtifactError(RuntimeError):
    pass


class DockerOperationError(ArtifactError):
    """A failed CLI dispatch, distinct from guard/admission cancellation."""

    def __init__(self, message, args, elapsed, deadline):
        super().__init__(message)
        operation, services = docker_call_identity(args)
        self.docker_call = {"operation": operation, "services": services,
                            "elapsed_seconds": round(max(0, elapsed), 3),
                            "deadline_seconds": deadline}


class StackError(ArtifactError):
    """A whole-stack failure that may name services (never exception text)."""

    def __init__(self, message: str, services=()):
        super().__init__(message)
        self.services = tuple(sorted(set(services)))


class StackImageMissing(StackError):
    pass


class StackMixedError(StackError):
    """A stack that is not the baseline. ``env_keys`` names (never values) the environment
    keys that differ, per service, when the baseline values are at hand."""

    def __init__(self, message: str, services=(), env_keys: Mapping[str, list] | None = None):
        super().__init__(message, services)
        self.env_keys = {service: sorted(names) for service, names in (env_keys or {}).items() if names}


SOURCE_FAILURE_REASONS = frozenset({"point_schema", "checksum", "lineage", "snapshot_identity",
                                    "schema", "journal_changed", "journal_too_large", "reader_rejected",
                                    "unavailable", "lock_wait_timeout", "line_too_long",
                                    "probe_timeout", "probe_killed", "probe_no_output"})


class SourceCompatibilityError(StackError):
    def __init__(self, reason, line=None):
        self.reason = reason if reason in SOURCE_FAILURE_REASONS else "reader_rejected"
        self.line = line if type(line) is int and 0 < line < 100000000 else None
        super().__init__("Source codec incompatible: " + self.reason + (
            f" at journal line {self.line}" if self.line else ""), [API_SERVICE])


FAILURE_CODE = "DEV_ARTIFACT_OPERATION_FAILED"
FAILURE_STAGES = frozenset({"initialize", "install", "transport", "capture", "verify",
                            "seal-candidate", "restore", "restore-final", "seal-result", "publish-evidence"})
FAILURE_KINDS = frozenset({"contract", "timeout", "subprocess", "filesystem", "invalid-data", "unexpected"})
FAILURE_SOURCE = re.compile(r"(?:capture_dev_artifact_baseline|dev_release_artifact_driver|dev_release_artifacts|dev_remote_guarded_exec)\.py:[1-9][0-9]{0,5}")


def failure_record(error: Exception, stage: str) -> dict:
    """Public failure metadata, never exception text, locals, argv or stderr.

    The last checked-in source line and the innermost explicit cause locate
    contract errors AND unexpected bugs without maintaining per-function stage
    enums or mutating the CLI namespace. This record is diagnostic, not proof.
    """
    location = "unknown"
    cause = error
    seen = set()
    docker_call = None
    compose_failures = None
    while id(cause) not in seen:
        seen.add(id(cause))
        docker_call = getattr(cause, "docker_call", docker_call)
        compose_failures = getattr(cause, "compose_failures", compose_failures)
        trace = cause.__traceback__
        while trace is not None:
            candidate = f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}"
            if FAILURE_SOURCE.fullmatch(candidate):
                location = candidate
            trace = trace.tb_next
        if cause.__cause__ is None:
            break
        cause = cause.__cause__
    kind, code = "unexpected", 75
    if isinstance(cause, (TimeoutError, subprocess.TimeoutExpired)):
        kind, code = "timeout", 124
    elif isinstance(cause, subprocess.CalledProcessError):
        kind = "subprocess"
        status = cause.returncode
        if type(status) is int and 0 < abs(status) < 128:
            code = status if status > 0 else 128 - status
        elif type(status) is int and 128 <= status <= 255:
            code = status
    elif isinstance(cause, OSError):
        kind = "filesystem"
    elif isinstance(cause, ArtifactError):
        kind = "contract"
    elif isinstance(cause, (ValueError, TypeError, KeyError, AttributeError)):
        kind = "invalid-data"
    record = {"status": "error", "error_code": FAILURE_CODE,
            "failure_stage": stage if isinstance(stage, str) and stage in FAILURE_STAGES else "initialize",
            "failure_kind": kind, "failure_location": location, "exit_code": code}
    docker_detail = docker_failure_detail(cause)
    if docker_detail:
        record["docker"] = docker_detail
    if docker_call:
        record["docker_call"] = docker_call
    if compose_failures:
        record["restore_compose_failures"] = [failure_record(e, stage) for e in compose_failures]
    if isinstance(error, SourceCompatibilityError):
        record["source_compatibility"] = {"reason": error.reason, "line": error.line}
    if isinstance(error, StackError) and error.services:
        record["services"] = [name for name in error.services if SERVICE_NAME.fullmatch(name)]
    env_keys = getattr(error, "env_keys", None)
    if isinstance(error, StackMixedError) and env_keys:
        record["env_keys"] = {service: [n for n in names if ENV_NAME.fullmatch(n)][:ENV_KEYS_PER_SERVICE]
                              for service, names in sorted(env_keys.items())
                              if SERVICE_NAME.fullmatch(service)}
    return record


def remote_failure_record(raw: bytes) -> dict | None:
    """Accept only bounded, fixed-shape diagnostics; malformed stderr is ignored."""
    if not isinstance(raw, bytes) or len(raw) > 1024 * 1024:
        return None
    for line in reversed(raw.splitlines()):
        try:
            value = _json(line)
        except (ArtifactError, ValueError, TypeError, RecursionError):
            continue
        if not isinstance(value, dict) or set(value) - {"source_compatibility", "services", "docker", "docker_call", "restore_compose_failures", "env_keys"} != {
            "status", "error_code", "failure_stage", "failure_kind", "failure_location", "exit_code"
        }:
            continue
        if "docker_call" in value and not valid_docker_call(value["docker_call"]):
            continue
        if "restore_compose_failures" in value:
            failures = value["restore_compose_failures"]
            if (not isinstance(failures, list) or not 1 <= len(failures) <= 3 or
                    any(not isinstance(row, dict) or "restore_compose_failures" in row or
                        remote_failure_record(manifest_bytes(row)) != row for row in failures)):
                continue
        if "source_compatibility" in value:
            detail = value["source_compatibility"]
            if not isinstance(detail, dict) or set(detail) != {"reason", "line"} or \
                    not isinstance(detail["reason"], str) or detail["reason"] not in SOURCE_FAILURE_REASONS or \
                    (detail["line"] is not None and (type(detail["line"]) is not int or not 0 < detail["line"] < 100000000)):
                continue
        if "docker" in value:
            detail = value["docker"]
            if not isinstance(detail, dict) or set(detail) != {"operation", "image", "stderr"} or \
                    not isinstance(detail["operation"], str) or len(detail["operation"]) > 64 or \
                    not (detail["image"] is None or (isinstance(detail["image"], str) and len(detail["image"]) <= 160)) or \
                    not isinstance(detail["stderr"], str) or len(detail["stderr"]) > DOCKER_STDERR_LIMIT:
                continue
        if "env_keys" in value:
            detail = value["env_keys"]
            if (not isinstance(detail, dict) or len(detail) > 64 or
                    any(not isinstance(service, str) or not SERVICE_NAME.fullmatch(service) or
                        not isinstance(names, list) or len(names) > ENV_KEYS_PER_SERVICE or
                        any(not isinstance(n, str) or len(n) > 128 or not ENV_NAME.fullmatch(n) for n in names)
                        for service, names in detail.items())):
                continue
        if "services" in value and (not isinstance(value["services"], list) or len(value["services"]) > 64 or
                                    not all(isinstance(n, str) and SERVICE_NAME.fullmatch(n) for n in value["services"])):
            continue
        stage, kind, location = (value[key] for key in ("failure_stage", "failure_kind", "failure_location"))
        if (value["status"] == "error" and value["error_code"] == FAILURE_CODE
                and isinstance(stage, str) and stage in FAILURE_STAGES
                and isinstance(kind, str) and kind in FAILURE_KINDS
                and isinstance(location, str) and (location == "unknown" or FAILURE_SOURCE.fullmatch(location))
                and type(value["exit_code"]) is int and 1 <= value["exit_code"] <= 255):
            return value
    return None


class Docker:
    def call(self, *args: str, timeout_seconds=300) -> str:
        # The eventual runner selects the approved VM. Never let an ambient
        # workstation Docker context redirect this primitive to another daemon.
        environment = {key: value for key, value in os.environ.items()
                       if key not in {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}}
        timeout_seconds = docker_deadline(args, timeout_seconds)
        started = time.monotonic()
        try:
            result = subprocess.run(
                ["docker", "--host", "unix:///var/run/docker.sock", *args],
                capture_output=True, text=True, timeout=timeout_seconds, check=True,
                env=environment,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DockerOperationError("Docker artifact operation failed", args,
                                       time.monotonic() - started, timeout_seconds) from exc
        return result.stdout


DOCKER_STDERR_LIMIT = 4096
_DOCKER_VERBS = frozenset({"image", "compose", "inspect", "tag", "stop", "start", "rm", "ps", "load", "run"})
_DOCKER_SUBVERBS = frozenset({"load", "save", "inspect", "up", "config"})
_DOCKER_REF = re.compile(r"(?:sha256:[0-9a-f]{64}|[A-Za-z0-9][A-Za-z0-9_.\-/]{0,127}(?::[A-Za-z0-9_.\-]{1,128})?(?:@sha256:[0-9a-f]{64})?)")
_SECRET_ASSIGN = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*=\S+")
_SECRET_TOKEN = re.compile(r"(?i)\b(?:bearer|basic)\s+\S+|\b(?:gh[pousr]_|github_pat_|sk-|xox[a-z]-|AKIA)[A-Za-z0-9_\-]{8,}")
_LONG_BLOB = re.compile(r"(?<![0-9a-f:])[A-Za-z0-9+/_\-]{40,}={0,2}")


def docker_call_identity(args):
    """Allowlisted verbs and service names only; never arbitrary argv or paths."""
    verb = args[0] if args and args[0] in _DOCKER_VERBS else "unknown"
    subcommand, services = None, []
    if verb == "image" and len(args) > 1 and args[1] in _DOCKER_SUBVERBS:
        subcommand = args[1]
    if verb == "compose":
        index = 1
        while index < len(args):
            word = args[index]
            if word in ("-f", "-p", "--profile", "--env-file", "--project-directory"):
                index += 2
                continue
            if word in ("up", "config"):
                subcommand = word
                break
            index += 1
        if subcommand in ("up", "config"):
            index += 1
            while index < len(args):
                word = args[index]
                if word in ("--pull", "--wait-timeout", "--timeout", "--scale", "--format"):
                    index += 2
                    continue
                if not word.startswith("-") and SERVICE_NAME.fullmatch(word):
                    services.append(word)
                index += 1
    return " ".join(filter(None, (verb, subcommand))), sorted(set(services))


def valid_docker_call(value):
    return (isinstance(value, dict) and set(value) == {
        "operation", "services", "elapsed_seconds", "deadline_seconds"} and
        isinstance(value["operation"], str) and value["operation"] in (_DOCKER_VERBS | {"unknown"} |
                               {"image " + s for s in _DOCKER_SUBVERBS} | {"compose up", "compose config"}) and
        isinstance(value["services"], list) and len(value["services"]) <= 64 and
        all(isinstance(s, str) and SERVICE_NAME.fullmatch(s) for s in value["services"]) and
        type(value["elapsed_seconds"]) in (int, float) and 0 <= value["elapsed_seconds"] <= 86400 and
        type(value["deadline_seconds"]) in (int, float) and
        0 < value["deadline_seconds"] <= 900)


def docker_deadline(args, seconds):
    # Only restore compose up callers may extend the fixed Docker budget.
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 300 <= seconds <= 900:
        raise ArtifactError("invalid Docker deadline")
    return seconds if docker_call_identity(args)[0] == "compose up" else 300


def _duration_seconds(value):
    # Compose's rendered JSON uses Go duration strings (including compounds).
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return value
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?(?:ns|us|µs|ms|s|m|h))+", value):
        raise ArtifactError("invalid Compose healthcheck duration")
    units = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": .001, "s": 1, "m": 60, "h": 3600}
    return sum(float(n) * units[u] for n, u in re.findall(r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|ms|s|m|h)", value))


def restore_up_deadline(model, names):
    """Largest selected-service health budget + 120 s margin, 300..900 s."""
    # Compose omits "services" when no profile selects any: the services asked for are then absent.
    declared = model.get("services", {}) if isinstance(model, dict) else None
    if not isinstance(declared, dict):
        raise ArtifactError("Compose configuration has no services")
    absent = sorted(set(names) - set(declared))
    if absent:
        raise StackError("Compose configuration omits services to start: " + ", ".join(absent), absent)
    budgets = [0]
    for name in names:
        row = declared[name]
        health = row.get("healthcheck", {})
        if not health or health.get("disable") or health.get("test") == ["NONE"]:
            continue
        retries = health.get("retries", 3)
        if type(retries) is not int or retries < 0:
            raise ArtifactError("invalid Compose healthcheck retries")
        budgets.append(_duration_seconds(health.get("start_period", "0s")) +
                       _duration_seconds(health.get("interval", "30s")) * retries +
                       _duration_seconds(health.get("timeout", "30s")))
    return max(300, math.ceil(min(900, max(budgets) + 120)))


def redact_docker_stderr(raw, limit: int = DOCKER_STDERR_LIMIT) -> str:
    """Bounded, redacted Docker CLI stderr: no NAME=value, tokens or long blobs."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = "".join(c if c == "\n" or c == "\t" or c.isprintable() else "?" for c in raw[-limit * 4:])
    text = _SECRET_TOKEN.sub("<redacted>", text)
    text = _SECRET_ASSIGN.sub(lambda m: m.group(0).split("=", 1)[0] + "=<redacted>", text)
    text = _LONG_BLOB.sub("<redacted>", text)
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


def docker_failure_detail(cause) -> dict | None:
    """Operation, image reference and stderr excerpt of a failed Docker CLI call."""
    if not isinstance(cause, subprocess.CalledProcessError) or not isinstance(cause.cmd, (list, tuple)):
        return None
    args = [x for x in cause.cmd[1:] if isinstance(x, str)]
    if args[:1] == ["--host"]:
        args = args[2:]
    operation, _ = docker_call_identity(args)
    image = None
    for word in args:
        if _DOCKER_REF.fullmatch(word) and (word.startswith("sha256:") or ":" in word or "@" in word):
            image = word
            break
    if image is None and "--input" in args:
        i = args.index("--input")
        if i + 1 < len(args):
            image = Path(args[i + 1]).name[:128]
    return {"operation": operation, "image": image,
            "stderr": redact_docker_stderr(getattr(cause, "stderr", None))}


def _match(value, pattern, label):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ArtifactError(f"invalid {label}")
    return value


def _keys(value, names, label):
    if not isinstance(value, dict) or set(value) != set(names):
        raise ArtifactError(f"invalid {label} fields")


def validate_baseline_config(value):
    # Earlier two-field manifests cannot prove the prior auth settings. Refuse
    # them before candidate admission/restore; recapture while prior still runs.
    _keys(value, BASELINE_CONFIG_KEYS, "baseline nonsecret configuration (auth capture required)")
    if any(value[key] not in (None, "", expected) for key, expected in BASELINE_PRINCIPAL_CONFIG.items()):
        raise ArtifactError("baseline configuration is outside the fixed allowlist")
    for key in BASELINE_AUTH_FLAGS:
        setting = value[key]
        if setting is not None and (not isinstance(setting, str) or
                setting.lower() not in ("", "true", "false", "1", "0", "yes", "no", "on", "off")):
            raise ArtifactError("baseline auth configuration must be a bounded boolean string")
    return value


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ArtifactError("duplicate JSON key")
        result[key] = value
    return result


def _json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_no_duplicates)
    except (ValueError, UnicodeError) as exc:
        raise ArtifactError("invalid JSON") from exc


RESET = "\x00reset"


def manifest_bytes(value: dict) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _directory(path: Path, *, private=False) -> Path:
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or path.resolve() != path:
        raise ArtifactError("directory must be canonical and contain no symlinks")
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ArtifactError("directory contains a symlink")
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ArtifactError("directory is not a directory")
    if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ArtifactError("artifact directory must be private and owned by this user")
    return path


def _file_digest(path: Path) -> tuple[str, int]:
    _directory(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ArtifactError("artifact file unavailable") from exc
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ArtifactError("artifact must be a regular file")
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
        current = path.lstat()
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if identity(before) != identity(after) or identity(after) != identity(current):
            raise ArtifactError("artifact changed during read")
        return digest.hexdigest(), before.st_size


def _document_bytes(path: Path) -> bytes:
    _directory(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ArtifactError("document unavailable") from exc
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ArtifactError("document must be a regular file")
        raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ArtifactError("document exceeds size bound")
        return raw


STACK_OPTIONAL_KEYS = ("started_at", "container_number", "name", "image")


def _not_compose_created(row: dict) -> str | None:
    """Why a project-labelled container is not a Compose-created service container, else None.

    A `docker run` from a service image inherits the image's project and service
    labels, so only oneoff exactly False plus a container-number label counts.
    """
    if row.get("oneoff") == "True":
        return "compose one-off (oneoff True)"
    if row.get("oneoff") != "False":
        return "not created by Compose (oneoff label is not False)"
    # STACK_FORMAT always emits the key ("" when the label is absent); a row
    # without it comes from a pre-label inspect shape and is not judged on it.
    if "container_number" in row and not row["container_number"]:
        return "not created by Compose (no container-number label)"
    return None


def _current(docker: Docker, service: str, *, require_healthy: bool = True) -> dict:
    ids = docker.call("ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=pantheon",
                      "--filter", f"label=com.docker.compose.service={service}").split()
    if len(ids) > 1 and all(CONTAINER_ID.fullmatch(i) for i in ids):
        rows = {service: []}
        for container_id in ids:
            row = _json(docker.call("inspect", "--format", STACK_FORMAT, container_id))
            if isinstance(row, dict) and _not_compose_created(row) is None:
                rows[service].append({**row, "container_id": container_id})
        try:
            _drop_never_started(docker, rows)
        except KeyError:
            pass
        ids = [r["container_id"] for r in rows[service]]
    if len(ids) != 1 or not CONTAINER_ID.fullmatch(ids[0]):
        raise StackError(f"{service}: expected exactly one Compose container", [service])
    row = _json(docker.call("inspect", "--format", CONTAINER_FORMAT, ids[0]))
    _keys(row, ("image_id", "status", "health"), "container")
    _match(row["image_id"], IMAGE, "container image ID")
    if row["status"] != "running" or (require_healthy and row["health"] != "healthy"):
        raise ArtifactError(f"{service}: container is not running and healthy")
    return row


def _image(docker: Docker, image_id: str) -> dict:
    row = _json(docker.call("image", "inspect", "--format", IMAGE_FORMAT, image_id))
    _keys(row, ("id", "revision", "repo_digests"), "image")
    if row["id"] != image_id:
        raise ArtifactError("image inspect ID mismatch")
    return row


def save_image(*, docker: Docker, archive_root: Path, image_id: str,
               check_lease: Callable[[], None]) -> dict:
    root = _directory(archive_root, private=True)
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=root) as stage:
        temporary = Path(stage) / "image.tar"
        check_lease()
        docker.call("image", "save", "--output", str(temporary), image_id)
        digest, size = _file_digest(temporary)
        if size <= 0:
            raise ArtifactError("empty image archive")
        name = image_id.removeprefix("sha256:") + "-" + digest + ".tar"
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        target = root / name
        try:
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError:
            if _file_digest(target) != (digest, size):
                raise ArtifactError("existing image archive differs; refusing overwrite")
        return {"name": name, "sha256": digest, "size": size}


def capture_images(*, docker: Docker, archive_root: Path, source_sha: str,
                   check_lease: Callable[[], None]) -> dict:
    """Capture observed IDs and authenticated archives; never invent RepoDigests.

    ``source_sha`` must already be bound to the served baseline by the caller.
    An absent OCI revision remains absent; it is not inferred from that SHA.
    Preserve running predecessors even when unhealthy so a repair can deploy;
    artifact capture does not certify health. Restore/readback still require it.
    """
    _match(source_sha, SHA, "source SHA")
    root = _directory(archive_root, private=True)
    check_lease()
    services, archives = {}, {}
    for service in SERVICES:
        image_id = _current(docker, service, require_healthy=False)["image_id"]
        image = _image(docker, image_id)
        revision = image["revision"]
        valid_revisions = {None, "", "unknown", source_sha}
        if revision not in valid_revisions:
            raise ArtifactError("observed OCI revision conflicts with baseline")
        services[service] = {"image_id": image_id, "oci_revision": revision,
                             "repo_digests": image["repo_digests"]}
    for image_id in sorted({row["image_id"] for row in services.values()}):
        archives[image_id] = save_image(docker=docker, archive_root=root, image_id=image_id,
                                        check_lease=check_lease)
    for service in SERVICES:
        if _current(docker, service, require_healthy=False)["image_id"] != services[service]["image_id"]:
            raise ArtifactError("container changed during artifact capture")
    check_lease()
    result = {"schema_version": SCHEMA, "source_sha": source_sha,
              "services": services, "archives": archives}
    raw = manifest_bytes(result)
    validate_images(raw, expected_sha256=hashlib.sha256(raw).hexdigest(),
                    expected_source_sha=source_sha, archive_root=root)
    directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return result


def validate_images(raw: bytes, *, expected_sha256: str, expected_source_sha: str,
                    archive_root: Path) -> dict:
    """Verify a component manifest against a separately trusted outer digest."""
    _match(expected_sha256, DIGEST, "manifest digest")
    _match(expected_source_sha, SHA, "source SHA")
    if not isinstance(raw, bytes) or len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ArtifactError("manifest bytes do not match trusted digest")
    bundle = _json(raw)
    _keys(bundle, ("schema_version", "source_sha", "services", "archives"), "bundle")
    if bundle["schema_version"] != SCHEMA or bundle["source_sha"] != expected_source_sha:
        raise ArtifactError("bundle schema/source mismatch")
    _keys(bundle["services"], SERVICES, "services")
    root = _directory(archive_root, private=True)
    image_ids = set()
    for row in bundle["services"].values():
        _keys(row, ("image_id", "oci_revision", "repo_digests"), "service")
        image_ids.add(_match(row["image_id"], IMAGE, "image ID"))
        valid_revisions = {None, "", "unknown", expected_source_sha}
        if row["oci_revision"] not in valid_revisions:
            raise ArtifactError("invalid observed OCI revision")
        digests = row["repo_digests"]
        if digests is not None and (not isinstance(digests, list) or len(digests) > 32 or
                                   any(not isinstance(d, str) or not re.fullmatch(r"[a-zA-Z0-9._:/-]+@sha256:[0-9a-f]{64}", d) for d in digests)):
            raise ArtifactError("invalid observed RepoDigests")
    _keys(bundle["archives"], image_ids, "archives")
    for image_id, archive in bundle["archives"].items():
        _keys(archive, ("name", "sha256", "size"), "archive")
        _match(archive["sha256"], DIGEST, "archive digest")
        if archive["name"] != image_id.removeprefix("sha256:") + "-" + archive["sha256"] + ".tar":
            raise ArtifactError("archive must have its fixed image-ID and byte-digest basename")
        if type(archive["size"]) is not int or archive["size"] <= 0:
            raise ArtifactError("invalid archive size")
        if _file_digest(root / archive["name"]) != (archive["sha256"], archive["size"]):
            raise ArtifactError("archive bytes mismatch")
    return bundle


NEVER_STARTED = "0001-01-01T00:00:00Z"
CONTAINER_ID = re.compile(r"[0-9a-f]{12,64}")


def _never_started(row: dict) -> bool:
    return row["status"] == "created" and row.get("started_at") == NEVER_STARTED


def _settled(row: dict) -> bool:
    return row["status"] == "running" or (
        row["status"] == "exited" and row["exit_code"] == 0 and not _has_healthcheck(row))


def _drop_never_started(docker: Docker, rows: dict[str, list[dict]], check_lease=None) -> list[dict]:
    """Remove interrupted-recreate leftovers: a container that was created but
    never started, while the same service has exactly one other container that
    is running or a completed one-shot. Anything with a start time is untouched,
    and a never-started container that is alone in its service is kept."""
    removed = []
    for service, containers in sorted(rows.items()):
        fresh = [r for r in containers if _never_started(r)]
        others = [r for r in containers if not _never_started(r)]
        if not fresh or len(others) != 1 or not _settled(others[0]):
            continue
        for row in fresh:
            if check_lease is not None:
                check_lease()
            docker.call("rm", "--force", row["container_id"])
            removed.append({"service": service, "container_id": row["container_id"]})
        rows[service] = others
    return removed


def _stack_rows(docker: Docker, ignored: list | None = None) -> dict[str, list[dict]]:
    """Every Compose-created (oneoff False, numbered) container of the project, by service.

    Other project-labelled containers are left out; when `ignored` is given each
    is appended as a name/service/image/reason record (no env, config or command).
    """
    ids = docker.call("ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=pantheon").split()
    rows: dict[str, list[dict]] = {}
    for container_id in ids:
        _match(container_id, re.compile(r"[0-9a-f]{12,64}"), "container ID")
        row = _json(docker.call("inspect", "--format", STACK_FORMAT, container_id))
        # started_at is optional on input: absent means "treat as started" (never removable).
        _keys({k: v for k, v in row.items() if k not in STACK_OPTIONAL_KEYS},
              ("service", "oneoff", "image_id", "status", "exit_code", "health_test", "health"), "stack container")
        reason = _not_compose_created(row)
        if reason:
            if ignored is not None:
                ignored.append({"name": str(row.get("name") or container_id).lstrip("/"), "service": row["service"],
                                "image": str(row.get("image") or row["image_id"]), "reason": reason})
            continue
        for key in ("container_number", "name", "image"):
            row.pop(key, None)
        _match(row["service"], SERVICE_NAME, "Compose service name")
        _match(row["image_id"], IMAGE, "container image ID")
        row["container_id"] = container_id
        rows.setdefault(row["service"], []).append(row)
    return rows


def _has_healthcheck(row: dict) -> bool:
    test = row["health_test"]
    return isinstance(test, list) and bool(test) and test[0] != "NONE"


ENV_NAME = re.compile(r"[^\s=\x00]+")
RESTORE_ENV_SCHEMA = "pantheon.dev-restore-env.v1"
RESTORE_ENV_NAME = "restore-env.json"
# The one fixed host path of the whole-env file. One file, overwritten by the next capture.
RELEASE_ARTIFACT_ROOT = Path("/home/chloe_ong_dev_cctech_support_com/pantheon-ci-deploy/release-artifacts")
# Hosted measurement 2026-12-10: 58 containers, 103626 bytes of raw Config.Env (~104 KB;
# about 125 KB as the JSON file). The cap leaves room for growth and stays bounded.
RESTORE_ENV_MAX_BYTES = 512 * 1024
# The dev paper principal issuer mints JWTs valid for 24 h (scripts/issue_dev_paper_principals.py
# TTL_SECONDS) and re-issues the file copies hourly. An env copy older than this is never
# applied, so no restore relies on an env token past its lifetime.
RESTORE_ENV_MAX_AGE_SECONDS = 20 * 3600
RESTORE_IDENTITY_KEYS = ("run_id", "attempt", "candidate_id")
ENV_KEYS_PER_SERVICE = 64


def _container_env(docker: Docker, service: str, container_id: str) -> dict[str, str]:
    """Whole Config.Env of one container, in memory only. Errors name the service/key, never a value."""
    entries = _json(docker.call("inspect", "--format", ENV_FORMAT, container_id).encode())
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise StackError(f"{service}: unexpected container environment", [service])
    env: dict[str, str] = {}
    for entry in entries:
        name, separator, value = entry.partition("=") if isinstance(entry, str) else ("", "", "")
        if not separator or not ENV_NAME.fullmatch(name):
            raise StackError(f"{service}: unexpected container environment entry", [service])
        if name in env:
            raise StackError(f"{service}: duplicate environment key {name}", [service])
        env[name] = value
    return env


def env_digest(env: Mapping[str, str]) -> str:
    """Order-independent hash of a whole environment (names and values), exact bytes."""
    rows = sorted(env.items())
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _stack_env(docker: Docker, container_id: str, keys, fmt) -> dict:
    """Only the named nonsecret keys (Source journal path); filtered inside Docker's formatter."""
    found = dict.fromkeys(keys)
    for line in docker.call("inspect", "--format", fmt, container_id).splitlines():
        if not line.strip():
            continue
        entry = _json(line)
        name, separator, value = entry.partition("=") if isinstance(entry, str) else ("", "", "")
        if not separator or name not in found:
            raise ArtifactError("unexpected container environment entry")
        found[name] = value
    return found


def _stack_restart(docker: Docker, container_id: str) -> str:
    return _json(docker.call("inspect", "--format", RESTART_FORMAT, container_id).encode()) or "no"


def _protect_tag(service: str, image_id: str) -> str:
    return f"pantheon-protect/{service}:{image_id.removeprefix('sha256:')[:12]}"


# Source alone owns this journal. The probe imports the codec in the exact
# immutable image, never main/runtime (which would initialize product owners).
# No live rows or exception text leave the isolated reader. The only writer
# mode creates synthetic protocol witnesses in its private tmpfs, without a
# Source volume, credentials, provider connection or application entrypoint.
SOURCE_PATH_KEYS = ("SOURCE_INGEST_DATA_DIR", "SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH")
SOURCE_PATH_FORMAT = _env_format(SOURCE_PATH_KEYS)
SOURCE_SAMPLE_NAMES = frozenset({"official_daily", "collector_close", "close_reconciliation", *(
    name + suffix for name in ("tw_price_1m", "tw_price_5m", "tw_price_15m", "tw_price_30m", "tw_price_60m")
    for suffix in ("", "_withdrawal"))})
# Journal size bound, enforced identically by the probe, qualify_source_reader and
# baseline proof validation. 4 GiB: the probe streams, so memory does not scale with it.
# Baselines whose journal is under 256 MiB stay readable by the previous script.
SOURCE_JOURNAL_MAX_BYTES = 4 * 1024 * 1024 * 1024
SOURCE_JOURNAL_MAX_LINE_BYTES = 16 * 1024 * 1024
# The Source appends under an exclusive lock and re-reads the file each time, so a
# shared lock is briefly unavailable. Wait this long (inside the 300 s docker bound).
SOURCE_JOURNAL_LOCK_WAIT_SECONDS = 120
SOURCE_PROBE = r'''
import base64, fcntl, hashlib, json, os, re, sys, time
from pathlib import Path
from services.source_ingestion import requirement_state as m
mode, arg = sys.argv[1:3]
codec = hashlib.sha256(Path(m.__file__).read_bytes()).hexdigest()
def projection(lines):
    values = m._market_snapshots_from_lines(lines, path=Path("journal"))
    rows = sorted((s.to_dict() for s in values.values()), key=lambda s: (s["symbol"], s.get("dataset", "tw_price_daily")))
    return hashlib.sha256(m._canonical_json({"snapshots": rows}).encode()).hexdigest()
try:
    if mode == "codec":
        result = {}
    elif mode == "writer":
        samples = m.market_snapshot_writer_samples()
        result = {"samples": samples, "projections": {k: projection(v.splitlines()) for k,v in samples.items()}}
    elif mode == "samples":
        samples = json.loads(base64.b64decode(arg, validate=True))
        result = {"projections": {k: projection(v.splitlines()) for k,v in samples.items()}}
    elif mode == "journal":
        path = Path(arg)
        # Missing state is not an empty journal proof. The owner must identify
        # an existing file; do not create directories, lock files or projections.
        with path.open("rb") as f:
            deadline = time.monotonic() + __LOCK_WAIT__
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ValueError("journal lock wait timed out") from None
                    time.sleep(0.05)
            before = os.fstat(f.fileno())
            if before.st_size > __MAX_BYTES__:
                raise ValueError("journal exceeds bounded qualification")
            digest_obj, size = hashlib.sha256(), [0]
            def stream_lines():
                while True:
                    line = f.readline(__MAX_LINE__ + 1)
                    if not line:
                        return
                    if len(line) > __MAX_LINE__:
                        raise ValueError("journal line too long")
                    digest_obj.update(line)
                    size[0] += len(line)
                    # Same line boundaries as bytes.decode().splitlines(): a split
                    # never falls inside a UTF-8 sequence, so decode per segment.
                    yield from line.decode("utf-8").splitlines()
            digest = projection(stream_lines())
            after = os.fstat(f.fileno())
            if (before.st_ino,before.st_size,before.st_mtime_ns) != (after.st_ino,after.st_size,after.st_mtime_ns) or size[0] != after.st_size:
                raise ValueError("journal changed")
        result = {"journal_sha256": digest_obj.hexdigest(), "journal_size": size[0], "projection_sha256": digest}
    else:
        raise ValueError("unknown probe mode")
    print(json.dumps({"ok": True, "codec_sha256": codec, **result}, sort_keys=True))
except Exception as error:
    message = str(error)
    reason = "probe_killed" if isinstance(error, MemoryError) else next((code for text,code in (
        ("point schema", "point_schema"), ("checksum", "checksum"), ("lineage", "lineage"),
        ("id does not match", "snapshot_identity"), ("schema", "schema"),
        ("lock wait timed out", "lock_wait_timeout"), ("line too long", "line_too_long"),
        ("journal exceeds", "journal_too_large"), ("journal changed", "journal_changed")) if text in message), "reader_rejected")
    line = re.search(r"journal:(\d+)", message)
    print(json.dumps({"ok": False, "codec_sha256": codec, "reason": reason,
                      "line": int(line[1]) if line else None}))
'''.replace("__MAX_BYTES__", str(SOURCE_JOURNAL_MAX_BYTES)).replace("__MAX_LINE__", str(SOURCE_JOURNAL_MAX_LINE_BYTES)).replace(
    "__LOCK_WAIT__", str(SOURCE_JOURNAL_LOCK_WAIT_SECONDS))


def source_probe(*, docker, image_id, mode, argument="", container_id=None, check_lease):
    _match(image_id, IMAGE, "Source probe image")
    # Raised from 512m to 2048m so older retained baseline images do not OOM on 200MB-450MB journals.
    command = ["run", "--rm", "--pull", "never", "--network", "none", "--read-only",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "2048m",
               "--cpus", "1", "--pids-limit", "32", "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m",
               "--env", "PYTHONDONTWRITEBYTECODE=1"]
    if container_id is not None:
        _match(container_id, re.compile(r"[0-9a-f]{12,64}"), "Source volume owner")
        command.extend(("--volumes-from", container_id + ":ro"))
    if mode not in ("codec", "journal", "writer", "samples") or (mode == "journal") != (container_id is not None):
        raise ArtifactError("invalid Source probe scope")
    check_lease()
    try:
        raw = docker.call(*command, "--entrypoint", "python3", image_id, "-c", SOURCE_PROBE, mode, argument)
        if len(raw) > 120000:
            raise ArtifactError("Source probe output exceeds bound")
        result = _json(raw.encode()) if raw.strip() else None
    except ArtifactError as error:
        cause = error.__cause__
        if isinstance(cause, subprocess.TimeoutExpired):
            raise SourceCompatibilityError("probe_timeout") from None
        if isinstance(cause, subprocess.CalledProcessError):
            # Container killed (e.g. out of memory, 137) or crashed without a result line.
            raise SourceCompatibilityError("probe_killed" if cause.returncode in (137, -9, 139, -11) else "unavailable") from None
        raise SourceCompatibilityError("unavailable") from None
    if result is None:
        raise SourceCompatibilityError("probe_no_output")
    if not isinstance(result, dict) or result.get("ok") is not True:
        reason = result.get("reason") if isinstance(result, dict) else None
        if reason not in SOURCE_FAILURE_REASONS - {"reader_rejected", "unavailable", "probe_timeout",
                                                   "probe_no_output"}:
            reason = "reader_rejected"
        line = result.get("line") if isinstance(result, dict) else None
        raise SourceCompatibilityError(reason, line)
    _match(result.get("codec_sha256"), DIGEST, "Source codec digest")
    check_lease()
    return result


def qualify_source_reader(*, docker, image_id, check_lease):
    rows = _stack_rows(docker).get(API_SERVICE, [])
    if len(rows) != 1:
        raise StackError("Source journal requires exactly one existing owner", [API_SERVICE])
    owner = rows[0]
    env = _stack_env(docker, owner["container_id"], SOURCE_PATH_KEYS, SOURCE_PATH_FORMAT)
    path = env["SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH"] or str(
        Path(env["SOURCE_INGEST_DATA_DIR"] or "/tmp/pantheon/source-ingest") / "latest_market_snapshots.jsonl")
    if not Path(path).is_absolute() or ".." in Path(path).parts or any(c in path for c in "\r\n\0"):
        raise StackError("Source journal path is invalid", [API_SERVICE])
    result = source_probe(docker=docker, image_id=image_id, mode="journal", argument=path,
                          container_id=owner["container_id"], check_lease=check_lease)
    for key in ("journal_sha256", "projection_sha256"):
        _match(result.get(key), DIGEST, "Source " + key)
    if type(result.get("journal_size")) is not int or not 0 <= result["journal_size"] <= SOURCE_JOURNAL_MAX_BYTES:
        raise SourceCompatibilityError("journal_too_large")
    if _stack_rows(docker).get(API_SERVICE) != rows:
        raise StackError("Source owner changed during qualification", [API_SERVICE])
    return {k: result[k] for k in ("codec_sha256", "journal_sha256", "journal_size", "projection_sha256")}


def qualify_source_writer(*, docker, retained_image, writer_image, check_lease):
    """Reject a writer whose durable forms the required rollback reader loses.

    This is a bounded Source protocol contract, not a generic compatibility
    service. Equal codec bytes still require both real readers to replay the
    current complete journal. Different images additionally require every
    supported writer form through the retained decoder without projection loss.
    """
    for _ in range(3):
        retained = qualify_source_reader(docker=docker, image_id=retained_image, check_lease=check_lease)
        writer = qualify_source_reader(docker=docker, image_id=writer_image, check_lease=check_lease)
        if (retained["journal_size"], retained["journal_sha256"]) == (writer["journal_size"], writer["journal_sha256"]):
            if retained["projection_sha256"] != writer["projection_sha256"]:
                raise StackError("Source readers disagree on journal identity", [API_SERVICE])
            break
    else:
        raise StackError("Source readers disagree on journal identity", [API_SERVICE])
    # Equal module bytes alone do not cover changed codec dependencies in a
    # different image. Only an identical immutable image may omit witnesses.
    if retained_image != writer_image:
        witness = source_probe(docker=docker, image_id=writer_image, mode="writer", check_lease=check_lease)
        samples, expected = witness.get("samples"), witness.get("projections")
        _keys(samples, SOURCE_SAMPLE_NAMES, "Source writer forms")
        _keys(expected, SOURCE_SAMPLE_NAMES, "Source writer projections")
        if witness["codec_sha256"] != writer["codec_sha256"] or any(
            not isinstance(v, str) or not v or len(v) > 12000 for v in samples.values()
        ):
            raise ArtifactError("invalid Source writer protocol witnesses")
        for value in expected.values():
            _match(value, DIGEST, "Source witness projection")
        argument = base64.b64encode(manifest_bytes(samples)).decode()
        old = source_probe(docker=docker, image_id=retained_image, mode="samples", argument=argument, check_lease=check_lease)
        new = source_probe(docker=docker, image_id=writer_image, mode="samples", argument=argument, check_lease=check_lease)
        if old.get("projections") != expected or new.get("projections") != expected:
            raise StackError("Source writer forms lose snapshot/provenance identity", [API_SERVICE])
    return {"retained_image": retained_image, "writer_image": writer_image,
            "retained": retained, "writer": writer}


def capture_stack(*, docker: Docker, source_sha: str, check_lease: Callable[[], None],
                  env_out: dict | None = None) -> dict:
    """Record the image of every running (or completed one-shot) Compose service.

    Nothing is archived: the host already holds each running image, and the
    deploy's builder-cache prune tags every running image as
    pantheon-protect/<service>:<id12> before it removes anything. The same tag
    is applied here (idempotent) so the image of every recorded service is held
    from capture time, and a missing image is reported by service name.

    Each service keeps one ``env_sha256`` of its whole Config.Env. The values themselves
    go only into ``env_out`` (service -> {name: value}) when the caller passes one, so the
    driver can write the private host file; they are never part of the returned baseline.
    """
    _match(source_sha, SHA, "source SHA")
    check_lease()
    ignored: list[dict] = []
    first = _stack_rows(docker, ignored)
    for entry in ignored:
        print(f"ignored container {entry['name']} service {entry['service']} image {entry['image']}: {entry['reason']}", flush=True)
    removed = _drop_never_started(docker, first, check_lease)
    for entry in removed:
        print(f"removed never-started container {entry['container_id'][:12]} of service {entry['service']}", flush=True)
    services, missing, captured_env, captured_ids = {}, [], {}, {}
    for service, containers in sorted(first.items()):
        if len(containers) != 1:
            raise StackError(f"{service}: expected exactly one Compose container", [service])
        row = containers[0]
        completed = row["status"] == "exited" and row["exit_code"] == 0 and not _has_healthcheck(row)
        if row["status"] != "running" and not completed:
            continue
        try:
            _image(docker, row["image_id"])
        except ArtifactError:
            missing.append(service)
            continue
        captured_ids[service] = row["container_id"]
        services[service] = {"image_id": row["image_id"], "state": "running" if row["status"] == "running" else "completed",
                             "has_healthcheck": _has_healthcheck(row),
                             "healthy_at_capture": row["health"] == "healthy"}
        env = _container_env(docker, service, row["container_id"])
        services[service]["env_sha256"] = env_digest(env)
        captured_env[service] = env
        if service in RESTART_SERVICES and row["status"] == "running":
            services[service]["restart"] = _stack_restart(docker, row["container_id"])
    if missing:
        raise StackImageMissing("recorded stack image is missing", missing)
    if API_SERVICE in first:
        if API_SERVICE not in services:
            raise StackError("Source owner is not a capturable baseline", [API_SERVICE])
        services[API_SERVICE]["source_snapshot"] = qualify_source_reader(
            docker=docker, image_id=services[API_SERVICE]["image_id"], check_lease=check_lease)
    if not services or len(services) > STACK_MAX_SERVICES:
        raise ArtifactError("stack baseline service count is out of bounds")
    if env_out is not None:
        env_out.clear()
        env_out.update({service: captured_env[service] for service in services})
    for service, row in services.items():
        check_lease()
        try:
            docker.call("tag", row["image_id"], _protect_tag(service, row["image_id"]))
        except ArtifactError as error:
            raise StackError(f"{service}: failed to hold the recorded image", [service]) from error
    second = _stack_rows(docker)
    _drop_never_started(docker, second, check_lease)
    for service, row in services.items():
        again = second.get(service)
        if not again or len(again) != 1 or again[0]["image_id"] != row["image_id"] or \
                again[0]["container_id"] != captured_ids[service] or \
                (again[0]["status"] == "running") != (row["state"] == "running"):
            raise StackError(f"{service}: container changed during stack capture", [service])
    if {s for s, c in second.items() if c[0]["status"] == "running"} != {s for s, r in services.items() if r["state"] == "running"}:
        raise ArtifactError("stack membership changed during capture")
    check_lease()
    return validate_stack({"schema_version": STACK_SCHEMA, "source_sha": source_sha, "services": services})


def validate_stack(value, *, bundle: dict | None = None, source_sha: str | None = None,
                   env_required: bool = True) -> dict:
    """``env_required=False`` admits rows without a recorded env hash (None): only the
    roundtrip candidate expectation, whose env is never captured, may use it."""
    _keys(value, ("schema_version", "source_sha", "services"), "stack baseline")
    if value["schema_version"] != STACK_SCHEMA:
        raise ArtifactError("stack baseline schema mismatch")
    _match(value["source_sha"], SHA, "stack source SHA")
    if source_sha is not None and value["source_sha"] != source_sha:
        raise ArtifactError("stack baseline source mismatch")
    services = value["services"]
    if not isinstance(services, dict) or not 0 < len(services) <= STACK_MAX_SERVICES:
        raise ArtifactError("invalid stack baseline services")
    if MEMORY_INDEX_SERVICES.intersection(services) and not MEMORY_INDEX_SERVICES.issubset(services):
        raise ArtifactError("memory index baseline requires both hindsight and memory-index-postgres")
    for service, row in services.items():
        _match(service, SERVICE_NAME, "stack service name")
        # A running source controller/API must carry its recorded restart policy; nothing else may.
        controlled = service in RESTART_SERVICES and row.get("state") == "running"
        source_snapshot = service == API_SERVICE and "source_snapshot" in row
        # healthy_at_capture is additive: baselines captured before it existed omit it.
        _keys(row, ("image_id", "state", "has_healthcheck", "env_sha256") + (("restart",) if controlled else ())
              + (("source_snapshot",) if source_snapshot else ())
              + (("healthy_at_capture",) if "healthy_at_capture" in row else ()),
              "stack service")
        if source_snapshot:
            proof = row["source_snapshot"]
            _keys(proof, ("codec_sha256", "journal_sha256", "journal_size", "projection_sha256"), "Source snapshot proof")
            for key in ("codec_sha256", "journal_sha256", "projection_sha256"):
                _match(proof[key], DIGEST, "Source snapshot digest")
            if type(proof["journal_size"]) is not int or not 0 <= proof["journal_size"] <= SOURCE_JOURNAL_MAX_BYTES:
                raise ArtifactError("invalid Source snapshot proof size")
        if controlled and row["restart"] not in RESTART_POLICIES:
            raise ArtifactError("invalid stack restart policy")
        _match(row["image_id"], IMAGE, "stack image ID")
        if row["state"] not in ("running", "completed") or type(row["has_healthcheck"]) is not bool:
            raise ArtifactError("invalid stack service state")
        if "healthy_at_capture" in row and (type(row["healthy_at_capture"]) is not bool or
                                            (row["healthy_at_capture"] and not row["has_healthcheck"])):
            raise ArtifactError("invalid stack service capture health")
        if row["state"] == "completed" and row["has_healthcheck"]:
            raise ArtifactError("a completed one-shot service cannot have a healthcheck")
        if row["env_sha256"] is None:
            if env_required:
                raise ArtifactError("stack service lacks its environment hash")
        else:
            _match(row["env_sha256"], DIGEST, "stack service environment hash")
    if bundle is not None:
        for service in SERVICES:
            if service not in services or services[service]["image_id"] != bundle["services"][service]["image_id"] \
                    or services[service]["state"] != "running":
                raise ArtifactError("stack baseline disagrees with the sealed image bundle")
    return value


def _stack_problems(stack: dict, current: dict[str, list[dict]]) -> tuple[dict[str, str], dict[str, str]]:
    """(hard, soft) problems by service. Hard ones cannot heal by waiting."""
    hard, soft = {}, {}
    for service, expected in stack["services"].items():
        containers = current.get(service, [])
        if len(containers) != 1:
            hard[service] = "container-missing" if not containers else "container-ambiguous"
            continue
        row = containers[0]
        if row["image_id"] != expected["image_id"]:
            hard[service] = "image-mismatch"
        elif expected["state"] == "completed":
            if row["status"] != "exited" or row["exit_code"] != 0:
                soft[service] = "one-shot-not-completed"
        elif row["status"] != "running":
            soft[service] = "not-running"
        elif expected["has_healthcheck"] and expected.get("healthy_at_capture", True) and row["health"] != "healthy":
            # A service recorded unhealthy/starting at capture is proven by image and
            # running state only; a baseline without the field keeps requiring healthy.
            soft[service] = "not-healthy"
    for service, containers in current.items():
        if service not in stack["services"] and any(c["status"] in ("running", "restarting", "paused") for c in containers):
            hard[service] = "candidate-only-still-running"
    return hard, soft


def compose_image_refs(docker: Docker, compose_files: tuple[tuple[Path, str], ...],
                       services) -> dict[str, str]:
    """Image reference Compose resolves per service WITHOUT any restore override.

    Only the first (base) Compose file is rendered: later files are the
    candidate image override, which must not decide where the names point.
    A digest-pinned reference ("name[:tag]@sha256:...") is returned unchanged:
    it cannot be re-tagged, so the restore skips tagging it and readback
    instead proves it resolves to the recorded image. Any other shape raises.
    """
    path, digest = compose_files[0]
    if _file_digest(path)[0] != digest:
        raise ArtifactError("Compose configuration changed before restore")
    model = _json(docker.call("compose", "-p", "pantheon", "--profile", "*", "-f", str(path), "config", "--format", "json").encode())
    declared = model.get("services") if isinstance(model, dict) else None
    if not isinstance(declared, dict):
        raise ArtifactError("Compose configuration has no services")
    refs = {}
    for service in sorted(services):
        row = declared.get(service)
        if not isinstance(row, dict):
            continue  # Compose cannot start an undeclared service; no name to re-point.
        image = row.get("image") or f"pantheon-{service}"
        if not isinstance(image, str) or not image or image.startswith("-") or any(c.isspace() for c in image):
            raise StackError(f"{service}: Compose image reference cannot be re-pointed", [service])
        if "@" in image and not PINNED_REF.fullmatch(image):
            raise StackError(f"{service}: Compose image reference cannot be re-pointed", [service])
        refs[service] = image
    return refs


def _resolved_image_id(docker: Docker, ref: str) -> str | None:
    try:
        return _json(docker.call("image", "inspect", "--format", IMAGE_FORMAT, ref).encode())["id"]
    except (ArtifactError, KeyError, TypeError):
        return None


def _residual_reason(docker: Docker, row: dict, reason: str) -> str:
    """Named cause of a residual: oom_killed when Docker says so, else the observed state."""
    try:
        if _json(docker.call("inspect", "--format", "{{json .State.OOMKilled}}", row["container_id"]).encode()) is True:
            return "oom_killed"
    except Exception:  # diagnostics only; never turn a named residual into a crash
        pass
    return reason.replace("-", "_")


def _mixed(problems: dict[str, str], env_keys: Mapping[str, list] | None = None) -> StackMixedError:
    detail = "".join(f"; {service} environment keys: {', '.join(sorted(names))}"
                     for service, names in sorted((env_keys or {}).items()) if names)
    return StackMixedError("stack is mixed: " + ", ".join(sorted(problems)) + detail, problems, env_keys)


def readback_stack(stack: dict, *, docker: Docker, check_lease: Callable[[], None],
                   sleep: Callable[[float], None] = time.sleep,
                   monotonic: Callable[[], float] = time.monotonic,
                   budget_seconds: int = STACK_READBACK_SECONDS,
                   compose_refs: dict[str, str] | None = None,
                   tolerate_residual: bool = False,
                   restore_env: Mapping[str, Mapping[str, str]] | None = None) -> dict:
    """Prove each recorded service runs its recorded image, healthy within budget.

    A wrong image, missing container or surviving candidate-only service fails at
    once; run/health states may heal and are polled until ``budget_seconds``.
    With ``tolerate_residual`` a service that is on its recorded image but still not
    running/healthy at the deadline is reported by name (``residual_unhealthy``)
    instead of failing: the restore cannot change why it is unhealthy.

    Every service with a recorded env hash must show a whole Config.Env with exactly that
    hash. A mismatch names the service and, when ``restore_env`` (the baseline values) is
    given, only the differing key names; never a value.
    """
    deadline = monotonic() + budget_seconds
    residual: dict[str, str] = {}
    while True:
        check_lease()
        current = _stack_rows(docker)
        hard, soft = _stack_problems(stack, current)
        if hard:
            raise _mixed({**soft, **hard})
        if not soft:
            break
        if monotonic() >= deadline:
            if not tolerate_residual:
                raise _mixed(soft)
            residual = {service: _residual_reason(docker, current[service][0], reason)
                        for service, reason in soft.items()}
            break
        sleep(STACK_POLL_SECONDS)
    if compose_refs:
        # A later "compose up" without an override must not start a candidate.
        stale = {}
        for service, ref in sorted(compose_refs.items()):
            check_lease()
            expected = stack["services"].get(service)
            if expected and _resolved_image_id(docker, ref) != expected["image_id"]:
                stale[service] = "compose-image-mismatch"
        if stale:
            raise _mixed(stale)
    drift, env_keys = {}, {}
    for service, expected in sorted(stack["services"].items()):
        container_id = current[service][0]["container_id"]
        if expected["env_sha256"] is not None:
            check_lease()
            observed = _container_env(docker, service, container_id)
            if env_digest(observed) != expected["env_sha256"]:
                drift[service] = "environment-mismatch"
                recorded = (restore_env or {}).get(service)
                if recorded is not None:
                    env_keys[service] = [name for name in {*observed, *recorded}
                                         if observed.get(name) != recorded.get(name)]
        if "restart" in expected:
            check_lease()
            if _stack_restart(docker, container_id) != expected["restart"]:
                drift.setdefault(service, "source-control-posture-mismatch")
    if drift:
        raise _mixed(drift, env_keys)
    check_lease()
    # Health is reported, not required, for services that were not healthy at capture.
    unhealthy = {service: current[service][0]["health"] or "none"
                 for service, row in sorted(stack["services"].items())
                 if row["has_healthcheck"] and not row.get("healthy_at_capture", True)
                 and current[service][0]["health"] != "healthy"}
    return {"scope": "stack",
            "services": {service: {"baseline_image_id": row["image_id"],
                                   "observed_image_id": current[service][0]["image_id"]}
                         for service, row in sorted(stack["services"].items())},
            "candidate_only_stopped": sorted(s for s in current if s not in stack["services"]),
            **({"unhealthy_at_capture": unhealthy} if unhealthy else {}),
            **({"residual_unhealthy": residual} if residual else {})}


def check_restore_env(stack: dict, restore_env) -> None:
    """The captured whole env must be exactly the one the baseline hashed, for every service.

    Runs before the first mutation. Names services only; no value is ever compared aloud.
    """
    if not isinstance(restore_env, Mapping):
        raise ArtifactError("whole-stack restore requires the captured environment file")
    bad = []
    for service, row in sorted(stack["services"].items()):
        env = restore_env.get(service)
        if (not isinstance(env, Mapping) or row["env_sha256"] is None or
                any(not isinstance(k, str) or not ENV_NAME.fullmatch(k) or not isinstance(v, str) or "\0" in v
                    for k, v in env.items()) or env_digest(env) != row["env_sha256"]):
            bad.append(service)
    if bad:
        raise StackError("captured environment does not match the baseline hash: " + ", ".join(bad), bad)


def write_override(path: Path, services: dict) -> None:
    """Private (0600) Compose override. JSON is valid YAML; the sentinel becomes "!reset null"."""
    try:
        text = json.dumps({"services": services}, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False)
        data = text.encode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise ArtifactError("restore override is not representable") from exc
    sentinel = json.dumps(RESET).encode()
    expected = sum(1 for row in services.values() for value in row.get("environment", {}).values() if value == RESET)
    if data.count(sentinel) != expected:
        raise ArtifactError("restore override reset markers are ambiguous")
    data = data.replace(sentinel, b"!reset null") + b"\n"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)


def _env_extras(model: dict, services: dict, names) -> dict[str, list[str]]:
    """Keys Compose still renders for a service although the baseline container lacked them."""
    declared = model.get("services", {}) if isinstance(model, dict) else {}
    extra = {}
    for service in names:
        environment = services.get(service, {}).get("environment")
        if environment is None:
            continue
        rendered = declared.get(service, {}).get("environment", {}) if isinstance(declared, dict) else {}
        if isinstance(rendered, list):
            rendered = {item.partition("=")[0]: None for item in rendered if isinstance(item, str)}
        if not isinstance(rendered, dict):
            raise ArtifactError("Compose rendered an invalid service environment")
        keep = {name for name, value in environment.items() if value != RESET}
        keys = sorted(name for name in rendered if name not in keep)
        if keys:
            extra[service] = keys
    return extra


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def _restore_lock(root: Path):
    """Serialize publication and cleanup on the stable parent, never the replaced inode."""
    fd = os.open(_directory(root, private=True), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_restore_env(root: Path, env: Mapping[str, Mapping[str, str]], *, identity: Mapping[str, str],
                      now: float | None = None) -> int:
    """The ONE host file with every captured container's whole env: fixed path, mode 0600.

    Never uploaded, printed or logged. Written to a private temporary file and renamed over
    the fixed path, so a previous run's file (dead runner) is replaced whole, never merged.
    Returns the byte size only.
    """
    for key in RESTORE_IDENTITY_KEYS:
        if not isinstance(identity.get(key), str) or not identity[key] or len(identity[key]) > 80:
            raise ArtifactError("invalid restore environment identity")
    document = {"schema_version": RESTORE_ENV_SCHEMA,
                "identity": {key: identity[key] for key in RESTORE_IDENTITY_KEYS},
                "captured_at_epoch": int(time.time() if now is None else now),
                "services": {service: dict(sorted(values.items())) for service, values in sorted(env.items())}}
    try:
        raw = (json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False) + "\n").encode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise ArtifactError("restore environment is not representable") from exc
    if len(raw) > RESTORE_ENV_MAX_BYTES:
        raise ArtifactError("restore environment file exceeds its size cap")
    with _restore_lock(root):
        descriptor, temporary = tempfile.mkstemp(prefix=".restoreenv-tmp-", dir=root)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, root / RESTORE_ENV_NAME)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        _fsync_directory(root)
    return len(raw)


def _read_restore_env(path: Path, *, private: bool) -> dict:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ArtifactError("restore environment file is unavailable") from exc
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
                (private and info.st_mode & 0o077) or info.st_size > RESTORE_ENV_MAX_BYTES):
            raise ArtifactError("restore environment file is not a private regular file")
        raw = stream.read(RESTORE_ENV_MAX_BYTES + 1)
    if len(raw) > RESTORE_ENV_MAX_BYTES:
        raise ArtifactError("restore environment file exceeds its size cap")
    document = _json(raw)
    _keys(document, ("schema_version", "identity", "captured_at_epoch", "services"), "restore environment file")
    if document["schema_version"] != RESTORE_ENV_SCHEMA:
        raise ArtifactError("restore environment file schema mismatch")
    _keys(document["identity"], RESTORE_IDENTITY_KEYS, "restore environment identity")
    if any(not isinstance(value, str) for value in document["identity"].values()):
        raise ArtifactError("invalid restore environment identity")
    if type(document["captured_at_epoch"]) is not int or not isinstance(document["services"], dict):
        raise ArtifactError("invalid restore environment file")
    return document


def load_restore_env(root: Path, *, now: float | None = None) -> dict[str, dict[str, str]]:
    """Whole env of every captured service. Refused when unsafe, malformed or older than the
    token lifetime guard (RESTORE_ENV_MAX_AGE_SECONDS). The baseline hashes then bind it exactly."""
    root = _directory(root, private=True)
    document = _read_restore_env(root / RESTORE_ENV_NAME, private=True)
    age = (time.time() if now is None else now) - document["captured_at_epoch"]
    if not -300 <= age <= RESTORE_ENV_MAX_AGE_SECONDS:
        raise ArtifactError("restore environment file is outside its allowed age")
    services = document["services"]
    if not 0 < len(services) <= STACK_MAX_SERVICES:
        raise ArtifactError("invalid restore environment services")
    for service, values in services.items():
        _match(service, SERVICE_NAME, "restore environment service")
        if not isinstance(values, dict) or any(
                not ENV_NAME.fullmatch(name) or not isinstance(value, str) or "\0" in value
                for name, value in values.items()):
            raise ArtifactError(f"{service}: invalid restore environment entries")
    return services


def sweep_restore_stage(root: Path) -> int:
    """Remove override stages and temporary env files a dead runner left (never the env file)."""
    with _restore_lock(root):
        return _sweep_restore_stage_locked(root)


def _sweep_restore_stage_locked(root: Path) -> int:
    removed = 0
    # The driver passes ROOT/images to restore_images. Partial capture files
    # live beside restore-env.json in ROOT. Also cover direct archive callers.
    for directory in (root, root / "images"):
        if not directory.exists():
            continue
        for entry in _directory(directory, private=True).iterdir():
            if entry.name.startswith(".restore-"):
                info = entry.lstat()
                if info.st_uid == os.geteuid() and stat.S_ISDIR(info.st_mode):
                    shutil.rmtree(entry)
                    removed += 1
            elif directory == root and entry.name.startswith(".restoreenv-tmp-"):
                info = entry.lstat()
                if info.st_uid == os.geteuid() and stat.S_ISREG(info.st_mode):
                    entry.unlink()
                    removed += 1
    return removed


def remove_restore_env(root: Path, identity: Mapping[str, str]) -> str:
    """Delete the env file only if it belongs to this run: "removed", "absent" or "foreign".

    A file captured by another run (identity differs, or unreadable) is never touched, so
    one run's cleanup cannot take away another run's compensation access.
    """
    root = Path(root)
    path = root / RESTORE_ENV_NAME
    if not root.exists():
        return "absent"
    with _restore_lock(root):
        if not path.is_symlink() and not path.exists():
            return "absent"
        try:
            document = _read_restore_env(path, private=False)
        except ArtifactError:
            return "foreign"
        if document["identity"] != {key: identity.get(key) for key in RESTORE_IDENTITY_KEYS}:
            return "foreign"
        _sweep_restore_stage_locked(root)
        path.unlink(missing_ok=True)
        _fsync_directory(root)
        return "removed"


def main(argv=None) -> int:
    """``remove-restore-env RUN_ID ATTEMPT CANDIDATE_ID``: end-of-switch host cleanup (no Docker)."""
    args = list(sys.argv[1:] if argv is None else argv)
    patterns = (re.compile(r"[0-9]{1,20}"), re.compile(r"[0-9]{1,10}"), DIGEST)
    if (len(args) != 4 or args[0] != "remove-restore-env" or
            any(not pattern.fullmatch(value) for pattern, value in zip(patterns, args[1:]))):
        print("usage: remove-restore-env RUN_ID ATTEMPT CANDIDATE_ID", file=sys.stderr)
        return 2
    print(remove_restore_env(RELEASE_ARTIFACT_ROOT, dict(zip(RESTORE_IDENTITY_KEYS, args[1:]))))
    return 0


def restore_images(raw: bytes, *, expected_sha256: str, expected_source_sha: str,
                   archive_root: Path, compose_files: tuple[tuple[Path, str], ...],
                   docker: Docker, check_lease: Callable[[], None], environment: str,
                   stack: dict | None = None, sleep: Callable[[float], None] = time.sleep,
                   monotonic: Callable[[], float] = time.monotonic,
                   readback_seconds: int = STACK_READBACK_SECONDS,
                   restore_env: Mapping[str, Mapping[str, str]] | None = None) -> dict:
    """Restore the sealed three images; with ``stack`` also every other service.

    Caller owns authenticated admission/config/guard. No FE switch, issuer
    preparation, environment dump or fallback build/pull. Without ``stack`` this
    returns image readback for the three services only, NOT whole-release
    compensation success. With ``stack`` it returns a whole-stack proof or raises.
    The three sealed services are always recreated (their configuration is
    restored from the seal); any other recorded service already on its recorded
    image AND its recorded whole-env hash is left alone.

    With ``stack`` the caller must pass ``restore_env`` (the captured whole Config.Env per
    service, loaded from the private host file); every recreated service gets it as an
    exact Compose environment override and every key Compose would add beyond it is reset.
    """
    if environment != "dev" or not compose_files:
        raise ArtifactError("artifact restore requires dev and trusted Compose files")
    check_lease()
    bundle = validate_images(raw, expected_sha256=expected_sha256,
                             expected_source_sha=expected_source_sha, archive_root=archive_root)
    for path, digest in compose_files:
        _match(digest, DIGEST, "Compose digest")
        if _file_digest(path)[0] != digest:
            raise ArtifactError("Compose configuration digest mismatch")
    rest, held_ids = [], set(bundle["archives"])
    if stack is not None:
        validate_stack(stack, bundle=bundle, source_sha=expected_source_sha)
        check_restore_env(stack, restore_env)
        rest = sorted(service for service in stack["services"] if service not in SERVICES)
        # Prove every held image BEFORE the first mutation, naming each gap.
        missing = []
        for service in rest:
            image_id = stack["services"][service]["image_id"]
            if image_id in held_ids:
                continue
            try:
                _image(docker, image_id)
            except ArtifactError:
                missing.append(service)
        if missing:
            raise StackImageMissing("recorded stack image is missing: " + ", ".join(sorted(missing)), missing)
    for image_id, archive in bundle["archives"].items():
        try:
            _image(docker, image_id)
        except ArtifactError:
            check_lease()
            path = archive_root / archive["name"]
            if _file_digest(path) != (archive["sha256"], archive["size"]):
                raise ArtifactError("archive changed before load")
            docker.call("image", "load", "--input", str(path))
            _image(docker, image_id)

    # Always requalify the complete CURRENT journal, including historical lines
    # appended after capture. A capture-time hash cannot prove restore safety.
    # This precedes compose up, owner stop/start, and image-name re-pointing.
    if stack is not None and API_SERVICE in stack["services"]:
        writers = _stack_rows(docker).get(API_SERVICE, [])
        if len(writers) != 1:
            raise StackError("Source journal requires exactly one existing owner", [API_SERVICE])
        qualify_source_writer(docker=docker, retained_image=stack["services"][API_SERVICE]["image_id"],
                              writer_image=writers[0]["image_id"], check_lease=check_lease)

    def pinned(service: str) -> dict:
        # A recreated container must keep every value it ran with at baseline (tenant,
        # GIT_SHA, principal ids, switches, tokens): Compose defaults reset them otherwise.
        # The values are carried exactly; "$" is doubled because Compose interpolates the file.
        row = stack["services"][service]
        out = {"environment": {name: value.replace("$", "$$") for name, value in restore_env[service].items()}}
        if "restart" in row:
            out["restart"] = row["restart"]
        return out

    wait_failed: list[str] = []
    compose_failures = []
    fatal_compose_failures = []

    def compose_up(stage: str, services: dict[str, dict], tail: tuple[str, ...], names: list[str]) -> None:
        override = Path(stage) / "images.json"
        command = ["compose", "-p", "pantheon"]
        for path, digest in compose_files:
            if _file_digest(path)[0] != digest:
                raise ArtifactError("Compose configuration changed before restore")
            command.extend(("-f", str(path)))
        command.extend(("-f", str(override)))

        try:
            write_override(override, services)
            check_lease()
            # Every service is profiled and the driver empties COMPOSE_PROFILES, so
            # a render without --profile has no services and hides every health budget.
            model = _json(docker.call(*command[:3], "--profile", "*", *command[3:],
                                      "config", "--format", "json").encode())
            if stack is not None:
                # Keys Compose sets that the baseline container did not have are reset
                # ("!reset null" removes the key; a plain null would be refilled from the caller).
                # The readback below still proves it: any key left over names itself and fails.
                extra = _env_extras(model, services, names)
                for service, keys in extra.items():
                    services[service]["environment"].update(dict.fromkeys(keys, RESET))
                if extra:
                    write_override(override, services)
            seconds = restore_up_deadline(model, names)
            command.extend(("up", "-d", "--no-build", "--pull", "never", *tail, *names))
            check_lease()
            try:
                docker.call(*command, timeout_seconds=seconds)
            except ArtifactError as error:
                # "--wait" exits 1 when a recreated container is not healthy inside
                # its budget (OOM/restart churn). That does not undo the recreate:
                # keep restoring the rest. Identity and container presence are
                # proven by the readback below, which still fails hard on a wrong
                # image or missing container; health is polled and, if it stays
                # bad, reported as a named residual.
                if not isinstance(error, DockerOperationError) and not isinstance(
                        error.__cause__, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
                    # Guard cancellation, admission, and other non-CLI errors are hard.
                    raise
                compose_failures.append(error)
                if "--wait" in tail and isinstance(error.__cause__, subprocess.CalledProcessError):
                    wait_failed.extend(names)
                else:
                    fatal_compose_failures.append(error)
        finally:
            # The override carries every environment value: never left behind, on any path.
            override.unlink(missing_ok=True)

    recreated, started = [], []
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=archive_root) as stage:
        compose_up(stage, {
            service: {
                "image": row["image_id"], "pull_policy": "never",
                # Retained worker images import the application in their
                # original healthcheck (measured ~6s on dev). Keep that exact
                # check and require healthy, with a bounded execution budget.
                **({"healthcheck": {"timeout": "30s"}}
                   if service == "agora-interaction-worker" else {}),
                **(pinned(service) if stack is not None else {}),
            }
            for service, row in bundle["services"].items()
        }, ("--no-deps", "--force-recreate", "--wait", "--wait-timeout", "120"), list(SERVICES))
        if stack is not None:
            recreated.extend(SERVICES)
            current = _stack_rows(docker)
            for service, containers in sorted(current.items()):
                if service in stack["services"]:
                    continue
                for row in containers:
                    if row["status"] in ("running", "restarting", "paused"):
                        check_lease()
                        docker.call("stop", row["container_id"])
            wanted = {"running": [], "completed": []}
            for service in rest:
                expected = stack["services"][service]
                containers = current.get(service, [])
                if len(containers) == 1 and containers[0]["image_id"] == expected["image_id"] and \
                        env_digest(_container_env(docker, service, containers[0]["container_id"])) == expected["env_sha256"] and \
                        ("restart" not in expected or
                         _stack_restart(docker, containers[0]["container_id"]) == expected["restart"]):
                    if expected["state"] == "running" and containers[0]["status"] != "running":
                        check_lease()
                        docker.call("start", containers[0]["container_id"])
                        started.append(service)
                    continue
                wanted[expected["state"]].append(service)
            # One-shot init containers exit 0 by design, so no group uses
            # --wait; readback requires "running and healthy" or "exited 0".
            for state in ("running", "completed"):
                if wanted[state]:
                    compose_up(stage, {service: {"image": stack["services"][service]["image_id"],
                                                 "pull_policy": "never", **pinned(service)}
                                       for service in wanted[state]},
                               ("--no-deps", "--force-recreate"), wanted[state])
                    recreated.extend(wanted[state])
    check_lease()
    # Point each Compose image name back at the restored image so a later plain
    # "compose up" cannot start the rejected candidate. Protect tags are kept.
    restored_ids = ({service: row["image_id"] for service, row in stack["services"].items()}
                    if stack is not None else
                    {service: bundle["services"][service]["image_id"] for service in SERVICES})
    refs = compose_image_refs(docker, compose_files, restored_ids)
    for service, ref in refs.items():
        if "@" in ref:
            continue  # digest pin: cannot be re-tagged; readback verifies it resolves to the recorded image
        check_lease()
        try:
            docker.call("tag", restored_ids[service], ref)
        except ArtifactError as error:
            raise StackError(f"{service}: failed to re-point the Compose image name", [service]) from error
    # Re-point names before any container readback can fail. A timed-out up may
    # leave even the sealed trio in created, missing, or on a rejected image.
    result = {}
    if stack is not None:
        try:
            proof = readback_stack(stack, docker=docker, check_lease=check_lease,
                                   sleep=sleep, monotonic=monotonic,
                                   budget_seconds=readback_seconds, compose_refs=refs,
                                   tolerate_residual=True, restore_env=restore_env)
        except ArtifactError as error:
            if compose_failures:
                error.compose_failures = compose_failures
            raise
        if fatal_compose_failures:
            error = StackError("restore Compose up failed after stack readback",
                               proof.get("residual_unhealthy", {}))
            error.compose_failures = compose_failures
            raise error from fatal_compose_failures[0]
        # Reported beside (not inside) the strict stack proof: health is not a restore requirement here.
        unhealthy = proof.pop("unhealthy_at_capture", None)
        result["stack"] = proof
        if unhealthy:
            result["unhealthy_at_capture"] = unhealthy
        residual = proof.pop("residual_unhealthy", None)
        if residual:
            result["residual_unhealthy"] = residual
            result["verdict"] = "restored; " + "; ".join(
                f"{service} unhealthy: {reason}" for service, reason in sorted(residual.items()))
        if wait_failed:
            result["restore_wait_failed"] = sorted(wait_failed)
        result["recreated_services"] = sorted(recreated)
        result["started_services"] = sorted(started)
    elif fatal_compose_failures:
        # Image-only restores still perform readback before reporting CLI failure.
        problems = {}
        for service in SERVICES:
            try:
                if _current(docker, service)["image_id"] != restored_ids[service]:
                    problems[service] = "image-mismatch"
            except ArtifactError:
                problems[service] = "not-running"
        error = StackError("restore Compose up failed after image readback", problems)
        error.compose_failures = compose_failures
        raise error from fatal_compose_failures[0]
    observed = {service: _current(docker, service)["image_id"] for service in SERVICES}
    if any(observed[service] != bundle["services"][service]["image_id"] for service in SERVICES):
        raise ArtifactError("restored image readback mismatch")
    result.update(image_readback_verified=True, services=observed)
    check_lease()
    return result


def frontend_dist_digest(root: Path) -> str:
    """FE canonicalAssetManifestBytes v1; deployment.json has a separate hash.

    This verifies bytes, not browser-secret scanning or source admission. The
    FE producer still owns those checks. Its prepared receipt is deployment
    metadata, excluded from the asset digest. No frontend source is copied here.
    """
    root = _directory(root)
    files = []
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in dirs:
            _directory(Path(directory) / name)
        for name in names:
            path = Path(directory) / name
            digest, size = _file_digest(path)
            relative = path.relative_to(root).as_posix()
            if relative in ("deployment.json", ".prepared-receipt.json"):
                continue
            if size > 2**53 - 1:
                raise ArtifactError("FE asset size exceeds canonical integer range")
            files.append({"path": relative, "sha256": digest, "size": size})
    files.sort(key=lambda row: row["path"].encode("utf-16-be"))
    canonical = json.dumps({"schemaVersion": 1, "files": files}, ensure_ascii=False,
                           separators=(",", ":")) + "\n"
    return hashlib.sha256(canonical.encode()).hexdigest()


def capture_frontend(*, release_store: Path, live_link: Path,
                     frontend_sha: str, backend_sha: str) -> dict:
    """Read-only exact target/assets/manifest capture; never performs a switch."""
    _match(frontend_sha, SHA, "frontend source SHA")
    _match(backend_sha, SHA, "backend source SHA")
    store = _directory(release_store)
    _directory(live_link.parent)
    if not live_link.is_symlink():
        raise ArtifactError("FE live path must be a symlink")
    target_text = os.readlink(live_link)
    target = Path(target_text)
    if not target.is_absolute() or target.parent != store:
        raise ArtifactError("FE target must be an immediate managed release")
    _directory(target)
    manifest = target / "deployment.json"
    before = _file_digest(manifest)
    raw = _document_bytes(manifest)
    if hashlib.sha256(raw).hexdigest() != before[0]:
        raise ArtifactError("FE manifest changed before parse")
    data = _json(raw)
    if (not isinstance(data, dict) or data.get("schemaVersion") != 1 or
        data.get("repository") != "ajoe734/execute-plans" or
        data.get("app") != "execute-plans" or data.get("sourceBranch") != "dev" or
        data.get("bffCommitEvidence") is not True or
        data.get("deploymentState") not in ("accepted", "standby")):
        raise ArtifactError("FE manifest is not a qualified release")
    for keys, expected in ((("frontendSha", "commit"), frontend_sha),
                           (("bffCommit", "bffSourceCommitSha"), backend_sha)):
        if not any(key in data for key in keys) or any(data[key] != expected for key in keys if key in data):
            raise ArtifactError("FE manifest source pair mismatch")
    for section, key, expected in (("frontend", "commitSha", frontend_sha), ("bff", "sourceCommitSha", backend_sha)):
        if section in data and (not isinstance(data[section], dict) or data[section].get(key) != expected):
            raise ArtifactError("nested FE manifest source pair mismatch")
    digest = frontend_dist_digest(target)
    claims = [data[key] for key in ("artifactDigestSha256", "artifactDigest") if key in data]
    if not claims or any(not isinstance(claim, str) or claim.removeprefix("sha256:") != digest for claim in claims):
        raise ArtifactError("FE manifest dist digest mismatch")
    if before != _file_digest(manifest) or os.readlink(live_link) != target_text:
        raise ArtifactError("FE release changed during capture")
    return {"target": target_text, "dist_sha256": digest, "manifest_sha256": before[0],
            "frontend_sha": frontend_sha, "backend_sha": backend_sha}


def verify_frontend(expected: dict, *, release_store: Path, live_link: Path) -> None:
    _keys(expected, ("target", "dist_sha256", "manifest_sha256", "frontend_sha", "backend_sha"), "FE baseline")
    current = capture_frontend(release_store=release_store, live_link=live_link,
                               frontend_sha=expected["frontend_sha"], backend_sha=expected["backend_sha"])
    if current != expected:
        raise ArtifactError("FE exact artifact/target mismatch")


if __name__ == "__main__":
    raise SystemExit(main())
